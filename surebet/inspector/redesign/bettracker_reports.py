"""BetTracker read reports: report(), listing() and 30-day history() (plan SS6/8/11/12/15.3).

Pinned reads: every number derives from events with seq <= pin (filters.as_of_seq
or last seq recorded at as_of_us), excluding reversed facts and reversal rows
themselves. Current ticket/account projections are never used for contributions.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from .bettracker_store import BetError

TZ = ZoneInfo("Europe/Bratislava")
US = 1_000_000

_ACTIVE = ("e.reverses IS NULL AND NOT EXISTS "
           "(SELECT 1 FROM events r WHERE r.reverses = e.seq AND r.seq <= ?)")


def _invalid(msg: str) -> BetError:
    return BetError("invalid_request", 400, msg)


def _load(s):
    if s is None:
        return None
    return json.loads(s)


def _us(dt: datetime) -> int:
    return int(dt.timestamp() * US)


def _local_date(us_val: int) -> date:
    return datetime.fromtimestamp(us_val / US, TZ).date()


def _midnight_us(d: date) -> int:
    return _us(datetime(d.year, d.month, d.day, tzinfo=TZ))


def _next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def boundaries(now_us: int, period: str) -> tuple[int, int]:
    """Local [start,end) epoch-us bounds for day/week(Mon-Mon)/month containing now_us."""
    d = _local_date(int(now_us))
    if period == "day":
        return _midnight_us(d), _midnight_us(d + timedelta(days=1))
    if period == "week":
        start = d - timedelta(days=d.weekday())
        return _midnight_us(start), _midnight_us(start + timedelta(days=7))
    if period == "month":
        start = d.replace(day=1)
        return _midnight_us(start), _midnight_us(_next_month(start))
    raise _invalid("Neplatné obdobie výkazu")


def completed_weeks(now_us: int, n: int) -> list[tuple[int, int]]:
    """Last n completed local Mon-Mon weeks, oldest first."""
    start, _ = boundaries(now_us, "week")
    out = []
    cur = start
    for _ in range(max(0, int(n))):
        prev = _midnight_us(_local_date(cur) - timedelta(days=7))
        out.append((prev, cur))
        cur = prev
    return list(reversed(out))


def _last_seq(db) -> int:
    return int(db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])


def _safe_int(value, name="filter") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"Neplatný {name}")
    return value


def _pin_seq(db, filters: dict, as_of_us) -> int:
    if filters and filters.get("as_of_seq") is not None:
        v = _safe_int(filters["as_of_seq"], "as_of_seq")
        if not 0 <= v <= _last_seq(db):
            raise _invalid("Neplatný as_of_seq")
        return v
    last = _last_seq(db)
    if as_of_us is None:
        return last
    if isinstance(as_of_us, bool) or not isinstance(as_of_us, int):
        raise _invalid("Neplatný as_of_us")
    row = db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE recorded_us <= ?",
                     (as_of_us,)).fetchone()
    return min(last, int(row[0]))


def _parse_when(value) -> int:
    """ISO date/datetime -> epoch us. Naive datetimes are local wall time and MUST
    be unambiguous (reject ambiguous fall-back and nonexistent spring-forward)."""
    if isinstance(value, bool) or value is None:
        raise _invalid("Neplatný časový filter")
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        raise _invalid("Neplatný časový filter")
    s = value.strip()
    if not s or any(c in s for c in "<>\"'"):
        raise _invalid("Neplatný časový filter")
    try:
        return _midnight_us(date.fromisoformat(s))
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise _invalid("Neplatný časový filter") from None
    if dt.tzinfo is not None:
        return _us(dt)
    # Naive local wall time: round-trip through UTC must reproduce the wall time.
    local = dt.replace(tzinfo=TZ)
    back = local.astimezone(timezone.utc).astimezone(TZ).replace(tzinfo=None)
    if back != dt:
        raise _invalid("Nejednoznačný alebo neexistujúci lokálny čas")
    # Ambiguous fold: both fold values map to different UTC instants with same wall time.
    alt = dt.replace(tzinfo=TZ, fold=1 - dt.fold)
    if alt.utcoffset() != local.utcoffset():
        raise _invalid("Nejednoznačný lokálny čas (opakovaná hodina)")
    return _us(local)


def _range_us(filters: dict, as_of_us, period: str) -> tuple[int, int]:
    has_from = filters.get("from") is not None
    has_to = filters.get("to") is not None
    if has_from and has_to:
        start, end = _parse_when(filters["from"]), _parse_when(filters["to"])
    elif has_from:
        start = _parse_when(filters["from"])
        _, end = boundaries(start, period)
    elif has_to:
        end = _parse_when(filters["to"])
        start, _ = boundaries(end - 1, period)
    else:
        start, end = boundaries(int(as_of_us), "month")
    if end < start:
        raise _invalid("Rozsah výkazu je obrátený")
    return start, end


def _bucket_bounds(start: int, end: int, period: str) -> list[tuple[int, int, str]]:
    out = []
    cur = start
    while cur < end:
        _, nxt = boundaries(cur, period)
        out.append((cur, min(nxt, end), _local_date(cur).isoformat()))
        cur = nxt
    return out


def _cursor_encode(when: int, ident) -> str:
    raw = f"{int(when)}|{ident}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _cursor_decode(cursor) -> tuple[int, str]:
    try:
        pad = "=" * (-len(str(cursor)) % 4)
        raw = base64.urlsafe_b64decode((str(cursor) + pad).encode()).decode()
        when, _, ident = raw.partition("|")
        return int(when), ident
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise _invalid("Neplatný kurzor") from exc


def _limit(filters: dict) -> int:
    v = filters.get("limit", 50)
    if isinstance(v, bool) or not isinstance(v, int):
        raise _invalid("Neplatný limit")
    return max(1, min(200, v))


def _active_events(db, pin: int):
    """(events, entries_by_seq) active at pin; entries joined in seq order."""
    rows = db.execute(
        f"SELECT e.* FROM events e WHERE e.seq <= ? AND {_ACTIVE} ORDER BY e.seq",
        (pin, pin)).fetchall()
    events = [dict(r) for r in rows]
    for ev in events:
        ev["data"] = _load(ev["data"]) or {}
        ev["evidence"] = _load(ev["evidence"])
    by_seq: dict[int, list[dict]] = defaultdict(list)
    for r in db.execute(
            f"SELECT x.* FROM entries x JOIN events e ON e.seq=x.seq WHERE e.seq<=? AND {_ACTIVE}"
            " ORDER BY x.seq,x.line", (pin, pin)):
        by_seq[r["seq"]].append(dict(r))
    return events, by_seq


def _dec_pct(pnl: int, settled: int):
    if not settled:
        return None
    v = (Decimal(pnl) * 100 / Decimal(settled)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(v, "f")


def _scoped_accounts(db, filters: dict) -> list[dict]:
    sql, args = "SELECT * FROM accounts", []
    clauses = []
    if filters.get("account"):
        clauses.append("id = ?"); args.append(filters["account"])
    if filters.get("book"):
        clauses.append("book = ?"); args.append(filters["book"])
    if filters.get("currency"):
        clauses.append("currency = ?"); args.append(filters["currency"])
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return [dict(r) for r in db.execute(sql + " ORDER BY book, alias, id", args)]


def _empty_bucket(acc: dict) -> dict:
    return {"account": acc["id"], "book": acc["book"], "alias": acc["alias"],
            "currency": acc["currency"], "scale": acc["scale"],
            "cash": 0, "capital": 0, "turnover": 0, "settled_cost": 0, "pnl": 0,
            "roi": None, "accepted": 0, "rejected": 0, "rejected_volume_minor": 0,
            "unknown_count": 0, "unknown_volume_minor": 0,
            "refunds_count": 0, "refunds_cost_minor": 0, "voids_count": 0, "voids_cost_minor": 0,
            "cashouts_count": 0, "cashouts_cost_minor": 0, "fees_minor": 0,
            "gross_turnover": 0, "net_turnover": 0,
            "net_deposits_minor": 0, "opening_minor": 0,
            "cashout_gross_minor": 0, "cancelled_count": 0, "cancelled_cost_minor": 0,
            "avg_stake_minor": None, "credits_count": 0}


def _verdict(kind, data):
    if kind in ("accept", "legacy_confirm", "record_external"):
        if data.get("incomplete") or data.get("legacy_internal") or data.get("identity_unverified"):
            return "unknown"
        return data.get("submission") if kind == "record_external" else "accepted"
    return {"reject": "rejected", "unknown": "unknown", "not_submitted": "not_submitted"}.get(kind)


def verdict_metrics(events, start, end):
    """One effective verdict per ticket in a Bratislava period, in audit order."""
    final, attempted = {}, {}
    for ev in events:
        tid = ev["ticket"]
        if not tid:
            continue
        data = ev["data"]
        if ev["kind"] == "submitted" and data.get("attempted_minor") is not None:
            attempted[tid] = data["attempted_minor"]
        if not start <= ev["effective_us"] < end:
            continue
        status = _verdict(ev["kind"], data)
        if status == "accepted" and data.get("accepted_minor") is None:
            status = "unknown"
        if status:
            amount = attempted.get(tid, data.get("attempted_minor"))
            if status == "unknown":
                amount = data.get("upper_minor") or amount
            final[tid] = status, amount or 0
    totals = dict(accepted=0, rejected=0, rejected_volume_minor=0, unknown_count=0, unknown_volume_minor=0)
    for status, amount in final.values():
        if status == "accepted":
            totals["accepted"] += 1
        elif status == "rejected":
            totals["rejected"] += 1
            totals["rejected_volume_minor"] += amount
        elif status == "unknown":
            totals["unknown_count"] += 1
            totals["unknown_volume_minor"] += amount
    return totals


def report(db, filters: dict | None = None, as_of_us=None) -> dict:
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise _invalid("Neplatné filtre")
    _check_filters(filters, _REPORT_FILTERS)
    for _k in ("account", "book", "currency", "period"):
        if filters.get(_k) is not None and not isinstance(filters[_k], str):
            raise _invalid("Neplatný filter")
    filters = dict(filters)
    weeks = filters.get("weeks")
    if weeks is not None:
        if isinstance(weeks, bool) or not isinstance(weeks, int) or not 1 <= weeks <= 52:
            raise _invalid("Neplatný filter weeks (povolené 1…52)")
    if filters.get("period") not in (None, "day", "week", "month"):
        raise _invalid("Neplatné obdobie výkazu")
    period = filters.get("period") or ("week" if weeks is not None else "month")
    if as_of_us is None:
        as_of_us = _last_seq(db) and db.execute(
            "SELECT recorded_us FROM events ORDER BY seq DESC LIMIT 1").fetchone()[0] or 0
    pin = _pin_seq(db, filters, as_of_us)
    if weeks is not None and period == "week" and filters.get("from") is None and filters.get("to") is None:
        wk_bounds = completed_weeks(int(as_of_us), weeks)
        start, end = wk_bounds[0][0], wk_bounds[-1][1]
    else:
        start, end = _range_us(filters, as_of_us, period)
    bounds = _bucket_bounds(start, end, period)
    accounts = _scoped_accounts(db, filters)
    events, by_seq = _active_events(db, pin)

    # Per-account chronological entry stream (active facts only).
    entries_by_acc: dict[str, list[tuple[int, dict, dict]]] = defaultdict(list)
    events_by_acc = defaultdict(list)
    for ev in events:
        if ev["ticket"]:
            events_by_acc[ev["account"]].append(ev)
        for en in by_seq.get(ev["seq"], []):
            entries_by_acc[en["account"]].append((ev["effective_us"], ev, en))
    for _acc in entries_by_acc:
        entries_by_acc[_acc].sort(key=lambda x: (x[0], x[1]["seq"]))
    # Full reopen: new decision reopens_seq -> original credit + its decision superseded.
    # Receipts: bare active reopens_seq supersedes original credit's decision (pending).
    reopened_credit = {(ev["data"] or {}).get("reopens_seq") for ev in events
                       if ev["kind"] == "decision" and (ev["data"] or {}).get("reopens_seq")
                       and ((ev["data"] or {}).get("reopen_reversed")
                            or any(en["kind"] == "correction_reversal"
                                   for en in by_seq.get(ev["seq"], [])))}
    reopened_decision = ({(ev["data"] or {}).get("decision_seq") for ev in events
                          if ev["kind"] == "credit" and ev["seq"] in reopened_credit}
                         | set(reopened_credit))
    decision_result = {ev["seq"]: (ev["data"] or {}).get("result")
                       for ev in events if ev["kind"] == "decision" and ev["seq"] not in reopened_decision}

    buckets = []
    period_rows = {}
    scope = {a["id"] for a in accounts}
    resolved = {e["ticket"] for e in events if e["kind"] in ("legacy_confirm", "legacy_exclude")}
    incomplete = any(e["account"] in scope and e["kind"] == "legacy_import"
                     and e["data"].get("legacy_status") != "cancelled" and e["ticket"] not in resolved
                     for e in events)
    for bstart, bend, label in bounds:
        rows = []
        for acc in accounts:
            stream = entries_by_acc.get(acc["id"], [])
            if not stream:
                incomplete = True
                continue
            first_us = stream[0][0]
            if _local_date(first_us) > _local_date(start):
                incomplete = True
            if bend <= first_us:
                continue  # zero days only from account opening
            row = _empty_bucket(acc)
            row["from"], row["to"] = label, datetime.fromtimestamp(bend / US, TZ).date().isoformat()
            cash = capital_open = 0
            for eff, ev, en in stream:
                if eff < bend:
                    cash += en["cash"]; capital_open += en["open_cost"]
                if not (bstart <= eff < bend):
                    continue
                row["turnover"] += en["turnover"]
                row["settled_cost"] += en["settled_cost"]
                row["pnl"] += en["pnl"]
                _dk = (ev["data"] or {}).get("kind")
                if ev["kind"] == "legacy_opening" or (ev["kind"] == "cash" and _dk == "opening"):
                    row["opening_minor"] += en["cash"]
                elif ev["kind"] in ("cash", "adjust"):
                    row["net_deposits_minor"] += en["cash"]
                if ev["kind"] == "credit" and ev["seq"] not in reopened_credit or (
                        ev["kind"] == "decision" and en["kind"] == "credit"
                        and ev["seq"] not in reopened_credit):
                    row["credits_count"] += 1
                    row["fees_minor"] += int((ev["data"] or {}).get("fee_minor") or 0)
                    result = (ev["data"] or {}).get("result") or decision_result.get(
                        (ev["data"] or {}).get("decision_seq"))
                    cost = int((ev["data"] or {}).get("cost_minor") or en["settled_cost"] or 0)
                    if result == "cash_out":
                        row["cashouts_count"] += 1; row["cashouts_cost_minor"] += cost
                        row["cashout_gross_minor"] += int((ev["data"] or {}).get("gross_minor") or 0) \
                            if ev["kind"] == "credit" else 0
                    elif result == "cancelled":
                        row["cancelled_count"] += 1; row["cancelled_cost_minor"] += cost
                    elif result == "refunded":
                        row["refunds_count"] += 1; row["refunds_cost_minor"] += cost
                    elif result in ("void", "voided"):
                        row["voids_count"] += 1; row["voids_cost_minor"] += cost
            row.update(verdict_metrics(events_by_acc[acc['id']], bstart, bend))
            row["cash"], row["capital"] = cash, cash + capital_open
            row["gross_turnover"] = row["turnover"]
            row["net_turnover"] = (row["turnover"] - row["refunds_cost_minor"]
                                   - row["voids_cost_minor"] - row["cancelled_cost_minor"])
            row["roi"] = _dec_pct(row["pnl"], row["settled_cost"])
            if row["accepted"]:
                row["avg_stake_minor"] = int((Decimal(row["turnover"]) / row["accepted"])
                                             .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            rows.append(row)
            _tkey = (acc["currency"], acc["scale"])
            tot = period_rows.setdefault(_tkey, _empty_bucket(
                {"id": None, "book": "", "alias": "", "currency": acc["currency"],
                 "scale": acc["scale"]}))
            for k in ("turnover", "settled_cost", "pnl", "accepted", "rejected",
                      "rejected_volume_minor", "unknown_count", "unknown_volume_minor",
                      "refunds_count", "refunds_cost_minor", "voids_count", "voids_cost_minor",
                      "cashouts_count", "cashouts_cost_minor", "fees_minor", "credits_count",
                      "gross_turnover", "net_turnover", "net_deposits_minor", "opening_minor",
                      "cashout_gross_minor", "cancelled_count", "cancelled_cost_minor"):
                tot[k] += row[k]
            # cash/capital: sum across accounts of the FINAL bucket only (set below).
        buckets.append({"from": label,
                        "to": datetime.fromtimestamp(bend / US, TZ).date().isoformat(),
                        "accounts": rows})
    # Final bucket cash/capital per currency = sum over accounts present in last bucket.
    if buckets:
        for row in buckets[-1]["accounts"]:
            _tkey = (row["currency"], row["scale"])
            tot = period_rows.setdefault(_tkey, _empty_bucket(
                {"id": None, "book": "", "alias": "", "currency": row["currency"],
                 "scale": row["scale"]}))
            tot["cash"] += row["cash"]
            tot["capital"] += row["capital"]
    totals = []
    for _tkey in sorted(period_rows):
        tot = period_rows[_tkey]
        tot.pop("account", None)
        tot["currency"], tot["scale"] = _tkey
        tot["roi"] = _dec_pct(tot["pnl"], tot["settled_cost"])
        if tot["accepted"]:
            tot["avg_stake_minor"] = int((Decimal(tot["turnover"]) / tot["accepted"])
                                         .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        totals.append(tot)
    return {"timezone": "Europe/Bratislava", "period": period,
            "from": datetime.fromtimestamp(start / US, TZ).date().isoformat(),
            "to": datetime.fromtimestamp(end / US, TZ).date().isoformat(),
            "buckets": buckets, "totals_by_currency": totals,
            "incomplete": incomplete, "as_of_seq": pin, "as_of_us": as_of_us}


# ---------------------------------------------------------------- listing

def _ticket_state(db, pin: int, *, historical: bool = False):
    """Derived per-ticket facts from active events at pin (no row projections)."""
    events, by_seq = _active_events(db, pin)
    st: dict[str, dict] = {}
    versions: dict[str, int] = {}
    conflicts_by_op = {}
    for ev in events:
        if ev["kind"] == "versions":
            # A sibling write may observe a conflict without changing this ticket
            # or even the operation state. Only use evidence available at the pin.
            changes = ev["data"].get("changes") or {}
            for oid in changes.get("operations") or {}:
                conflicts_by_op.pop(oid, None)
            conflicts_by_op.update(ev["data"].get("submission_conflicts") or {})
            if not historical:
                continue
            # A correction can remove the original fact before its replacement.
            # Keep version history separate: it cannot establish ticket visibility.
            tickets = changes.get("tickets")
            if isinstance(tickets, dict):
                for tid, pair in tickets.items():
                    if (isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                            and pair[0] >= 0 and pair[1] == pair[0] + 1):
                        versions[tid] = pair[1]
            continue
        tid = ev.get("ticket")
        if ev["kind"] == "ready":
            for check in ev["data"]["checks"]:
                st[check["ticket"]]["lifecycle"].append(ev)
            continue
        if not tid:
            continue
        if historical and ev["kind"] == "legacy_import":
            versions.setdefault(tid, 1)  # Migration inserts version 1 without a versions event.
        s = st.setdefault(tid, {"accepts": [], "rejects": [], "unknowns": [],
                                "decisions": [], "credits": [], "not_submitted": [],
                                "holds": [], "lifecycle": []})
        if ev["kind"] in ("prepare", "prepared", "prepare_failed", "expired", "intent", "submitted"):
            s["lifecycle"].append(ev)
            continue
        if ev["kind"] in ("reserve", "legacy_import", "legacy_exclude"):
            kind = "holds"
        elif ev["kind"] in ("decision", "legacy_decision", "credit"):
            kind = "credits" if ev["kind"] == "credit" else "decisions"
        else:
            kind = {"accepted": "accepts", "rejected": "rejects", "unknown": "unknowns",
                    "not_submitted": "not_submitted"}.get(_verdict(ev["kind"], ev["data"]))
        if kind:
            s[kind].append(ev)
    for tids in conflicts_by_op.values():
        for tid in tids:
            if tid in st:
                st[tid]["submission_conflict"] = True
    if historical:
        for tid, s in st.items():
            s["version"] = versions.get(tid, 0)
    return st, by_seq


def _ticket_item(db, trow: dict, st: dict, by_seq, pin: int) -> dict:
    item = dict(trow)
    # No leak of newer row projections at a pin: clear fact fields, rebuild below.
    for _f in ("external_id", "submitted_us", "accepted_us", "accepted_minor",
               "accepted_odds", "decided_us", "prepare_id"):
        item[_f] = None
    item["submission"] = "planned"
    item["result"] = "none"
    item["native"] = _load(trow.get("native"))
    s = st.get(trow["id"], {"accepts": [], "rejects": [], "unknowns": [],
                            "decisions": [], "credits": [], "not_submitted": [], "holds": []})
    if "version" in s:
        item["version"] = s["version"]
    if s.get("submission_conflict"):
        item.setdefault("submission_conflict", True)
    s.setdefault("not_submitted", []); s.setdefault("holds", [])
    accepted_minor = accepted_us = 0
    turnover = settled = pnl = held = 0
    for ev in s["accepts"]:
        d = ev["data"]
        accepted_minor = int(d.get("accepted_minor") or 0)
        accepted_us = int(d.get("accepted_us") or ev["effective_us"])
        item["external_id"] = d.get("external_id", item.get("external_id"))
        item["accepted_odds"] = d.get("accepted_odds", item.get("accepted_odds"))
        for en in by_seq.get(ev["seq"], []):
            turnover += en["turnover"]
        if d.get("accepted_minor") is not None:
            item["accepted_us"] = accepted_us
    # Full reopen (Receipts): decision.reopens_seq -> superseded credit+decision.
    reopened_credit = {(ev["data"] or {}).get("reopens_seq") for ev in s["decisions"]
                       if (ev["data"] or {}).get("reopens_seq") is not None
                       and ((ev["data"] or {}).get("reopen_reversed")
                            or any(en["kind"] == "correction_reversal"
                                   for en in by_seq.get(ev["seq"], [])))}
    live_credits = [ev for ev in s["credits"] if ev["seq"] not in reopened_credit]
    superseded_decisions = ({(ev["data"] or {}).get("decision_seq") for ev in s["credits"]
                             if ev["seq"] in reopened_credit} | set(reopened_credit))
    credits_by_decision = {}
    settled = pnl = 0
    loss_decisions = set()
    for ev in live_credits:
        d = ev["data"]
        credits_by_decision[d.get("decision_seq")] = ev
        settled += int(d.get("cost_minor") or 0)
        for en in by_seq.get(ev["seq"], []):
            pnl += en["pnl"]
    for ev in s["decisions"]:
        for en in by_seq.get(ev["seq"], []):
            if en["kind"] == "credit":
                loss_decisions.add(ev["seq"])
                settled += en["settled_cost"]
                pnl += en["pnl"]
            elif en["kind"] == "correction_reversal":
                settled += en["settled_cost"]
                pnl += en["pnl"]
    entry_settled = sum(en["settled_cost"] for ev in s["credits"] for en in by_seq.get(ev["seq"], []))
    entry_pnl = sum(en["pnl"] for ev in s["credits"] + s["decisions"]
                    for en in by_seq.get(ev["seq"], [])
                    if en["kind"] in ("credit", "correction_reversal"))
    rev_settled = sum(en["settled_cost"] for ev in s["decisions"] for en in by_seq.get(ev["seq"], [])
                      if en["kind"] == "correction_reversal")
    if entry_settled or rev_settled:
        settled = entry_settled + rev_settled + sum(
            en["settled_cost"] for ev in s["decisions"] for en in by_seq.get(ev["seq"], [])
            if en["kind"] == "credit")
        pnl = entry_pnl
    decisions = []
    for ev in s["decisions"]:
        d = ev["data"]
        unverified = bool(d.get("unverified"))
        reopen_pending = bool(d.get("reopen_pending"))
        decisions.append({"seq": ev["seq"], "result": d.get("result"),
                          "cost_minor": d.get("cost_minor"),
                          "decided_us": d.get("decided_us", ev["effective_us"]),
                          "credited": (ev["seq"] in credits_by_decision or ev["seq"] in loss_decisions)
                                      and not unverified,
                          "credit_seq": (credits_by_decision.get(ev["seq"]) or {}).get("seq") or (ev["seq"] if ev["seq"] in loss_decisions else None),
                          "superseded": ev["seq"] in superseded_decisions,
                          "unverified": unverified, "reopen_pending": reopen_pending,
                          "reopens_seq": d.get("reopens_seq")})
    # Effective decisions: verified, non-superseded, and not reopen_pending (partial
    # reopen stays a dispute; original remains effective). Pending/open derive only from these.
    live_decisions = [d for d in decisions if not d["superseded"] and not d["unverified"]
                      and not d.get("reopen_pending")]
    pending_cost = sum(int(d["cost_minor"] or 0) for d in live_decisions if not d["credited"])
    if s["accepts"]:
        item["submission"] = "accepted"; item["accepted_minor"] = accepted_minor
        item["accepted_us"] = accepted_us
        if not turnover:
            turnover = accepted_minor
    elif s["rejects"]:
        item["submission"] = "rejected"
    elif s.get("not_submitted"):
        item["submission"] = "not_submitted"
    elif s["unknowns"]:
        item["submission"] = "unknown"
    elif s.get("lifecycle"):
        _lc = s["lifecycle"][-1]["kind"]
        item["submission"] = {"prepare": "preparing", "prepared": "prepared",
                              "prepare_failed": "prepare_failed", "ready": "awaiting_manual",
                              "intent": "intent_recorded", "submitted": "attempted",
                              "expired": "prepared"}.get(_lc, "planned")
        if _lc == "prepare":
            item["prepare_id"] = (s["lifecycle"][-1]["data"] or {}).get("prepare_id") \
                or s["lifecycle"][-1].get("request_id")
    legacy = next((e["data"].get("legacy_status") for e in s["holds"] if e["kind"] == "legacy_import"), None)
    if legacy:
        excluded = legacy == "cancelled" or any(e["kind"] == "legacy_exclude" for e in s["holds"])
        if excluded:
            item["submission"], item["legacy_status"] = "not_submitted", "excluded"
        elif s["accepts"]:
            item["legacy_status"] = "confirmed"
        else:
            item["submission"] = "unknown" if legacy == "pending" else "legacy_unverified"
            item["legacy_status"] = "unreviewed"
    if live_decisions:
        _results = {d["result"] for d in live_decisions if d.get("result")}
        item["result"] = "mixed" if len(_results) > 1 else live_decisions[-1]["result"]
        item["decided_us"] = live_decisions[-1]["decided_us"]
    elif s["accepts"]:
        item["result"] = "open"
    item["decisions"] = decisions
    item["reopen_debits"] = [{"seq": ev["seq"], "debit_minor": (ev["data"] or {}).get("debit_minor"),
                              "at_us": ev["effective_us"]}
                             for ev in s["decisions"] if (ev["data"] or {}).get("reopen_pending")]
    item["credits"] = [{"seq": ev["seq"], "decision_seq": ev["data"].get("decision_seq"),
                        "cost_minor": ev["data"].get("cost_minor"),
                        "gross_minor": ev["data"].get("gross_minor"),
                        "fee_minor": ev["data"].get("fee_minor"),
                        "credited_us": ev["data"].get("credited_us", ev["effective_us"]),
                        "superseded": ev["seq"] in reopened_credit}
                       for ev in s["credits"]]
    _live_loss = {d["seq"] for d in live_decisions if d["seq"] in loss_decisions}
    item["credited"] = bool(live_credits) or bool(_live_loss)
    item["turnover_minor"] = turnover
    item["settled_cost_minor"] = settled
    item["pnl_minor"] = pnl
    item["pnl"] = pnl
    item["open_minor"] = max(0, accepted_minor - settled - pending_cost) if s["accepts"] else 0  # Receipts: S - settled - pending
    item["pending_cost_minor"] = pending_cost
    item["credit_pending"] = pending_cost > 0 or any(not d["credited"] for d in live_decisions)
    # Attempts, holds and review resolutions are mutable. A report links to its
    # own ledger sequence, never to the current contents of those projections.
    lifecycle = s.get("lifecycle", [])
    intent = next((e for e in lifecycle if e["kind"] == "intent"), None)
    submitted = next((e for e in lifecycle if e["kind"] == "submitted"), None)
    verdicts = sorted(s["accepts"] + s["rejects"] + s["unknowns"], key=lambda e: e["seq"])
    verdict = verdicts[-1] if verdicts else None
    facts = [e["data"] for e in (submitted, verdict) if e]
    item["submitted_us"] = next((d["submitted_us"] for d in facts if d.get("submitted_us") is not None), None)
    item["upper_minor"] = max((e["data"].get("upper_minor") or 0 for e in s["unknowns"]), default=0)
    item["attempts"] = []
    if intent or submitted or verdict:
        item["attempts"].append({
            "ticket": trow["id"], "intent_us": intent and intent["recorded_us"],
            "declared_minor": intent and intent["data"].get("declared_minor"),
            "declared_odds": intent and intent["data"].get("declared_odds"),
            "submitted_us": item["submitted_us"], "upper_minor": item["upper_minor"],
            "attempted_minor": next((d["attempted_minor"] for d in facts if d.get("attempted_minor") is not None), None),
            "provider_state": verdict and item["submission"],
            "decided_us": verdict and verdict["effective_us"],
        })
    movements = [(ev, en) for kind in ("accepts", "rejects", "unknowns", "not_submitted", "holds", "credits", "decisions")
                 for ev in s[kind] for en in by_seq.get(ev["seq"], ()) if en["ticket"] == trow["id"]]
    item["_settlement_times"] = [ev["effective_us"] for ev, en in movements
                                 if en["kind"] == "credit" or en["settled_cost"] or en["pnl"]]
    item["hold_minor"] = sum(en["held"] for ev, en in movements)
    item["holds"] = []
    if item["hold_minor"]:
        kind = "unknown" if item["submission"] == "unknown" else "intent" if intent else "reserved"
        if item.get("legacy_status") == "unreviewed":
            kind = "legacy_unknown"
        item["holds"].append({"ticket": trow["id"], "kind": kind, "amount": item["hold_minor"],
                              "created_us": min(ev["effective_us"] for ev, en in movements if en["held"])})
    item["reviews"] = [dict(r) for r in db.execute(
        "SELECT * FROM reviews WHERE ticket=? AND opened_seq<=? ORDER BY opened_seq", (trow["id"], pin))]
    for review in item["reviews"]:
        if (review["resolved_seq"] or 0) > pin:
            review["resolved_seq"] = None
    last_reject = s["rejects"][-1] if s["rejects"] else None
    item["rejected_us"] = last_reject["effective_us"] if last_reject else None
    item["reject_reason"] = (last_reject["data"] or {}).get("reason") if last_reject else None
    item["attempted_minor"] = (
        item["attempts"][-1]["attempted_minor"]
        if item["attempts"] and item["attempts"][-1].get("attempted_minor") is not None
        else ((last_reject["data"] or {}).get("attempted_minor") if last_reject else None)
    )
    item["declared_minor"] = item["attempts"][-1]["declared_minor"] if item["attempts"] else None
    item["declared_odds"] = item["attempts"][-1]["declared_odds"] if item["attempts"] else None
    return item


def _basis_times(item: dict, basis: str | None) -> list[int]:
    """All movement times for a basis (any in interval counts, not just latest)."""
    if basis == "accepted":
        return [item["accepted_us"]] if item.get("accepted_us") else []
    if basis == "rejected":
        return [item["_reject_us"]] if item.get("_reject_us") else []
    if basis == "decision":
        return [d["decided_us"] for d in item["decisions"]
                if not d.get("superseded") and not d.get("unverified") and not d.get("reopen_pending")
                and d.get("decided_us") is not None]
    if basis == "credited":
        return item["_settlement_times"]
    return [item["_sort_us"]] if item.get("_sort_us") else []


def _listing_tickets(db, filters: dict, as_of_us, pin: int) -> dict:
    for _k in ("id", "op", "account", "book", "sport", "state", "result", "basis"):
        if filters.get(_k) is not None and not isinstance(filters[_k], str):
            raise _invalid("Neplatný filter")
    historical = pin < _last_seq(db)
    st, by_seq = _ticket_state(db, pin, historical=historical)
    accounts = {a["id"]: a for a in _scoped_accounts(db, {})}
    ops = {r["id"]: dict(r) for r in db.execute("SELECT * FROM operations")}
    for o in ops.values():
        o["_snapshot"] = _load(o.get("snapshot")) or {}
    rows = [dict(r) for r in db.execute("SELECT * FROM tickets ORDER BY id")]
    if historical:
        rows = [r for r in rows if r["id"] in st]
    frm = _parse_when(filters["from"]) if filters.get("from") is not None else None
    to = _parse_when(filters["to"]) if filters.get("to") is not None else None
    basis = filters.get("basis")
    if basis not in (None, "accepted", "rejected", "decision", "credited"):
        raise _invalid("Neplatný basis filter")
    items = []
    for trow in rows:
        acc = accounts.get(trow["account"]) or {}
        op = ops.get(trow["op"]) or {}
        snap = op.get("_snapshot") or {}
        if filters.get("id") and trow["id"] != filters["id"]:
            continue
        if filters.get("op") and trow["op"] != filters["op"]:
            continue
        if filters.get("account") and trow["account"] != filters["account"]:
            continue
        if filters.get("book") and acc.get("book") != filters["book"]:
            continue
        if filters.get("sport") and snap.get("sport") != filters["sport"]:
            continue
        item = _ticket_item(db, trow, st, by_seq, pin)
        item["book"] = acc.get("book")
        if item["reviews"] and as_of_us is not None:
            from .bettracker_action_center import enrich_reviews
            item["reviews"] = enrich_reviews(db, item["reviews"], int(as_of_us))
        s = st.get(trow["id"], {})
        item["_reject_us"] = s["rejects"][-1]["effective_us"] if s.get("rejects") else None
        att = item.get("attempts") or []
        attempt_us = None
        for a in att:
            attempt_us = a.get("submitted_us") or a.get("intent_us") or attempt_us
        ev_times = [ev["effective_us"] for k in ("accepts", "rejects", "unknowns", "decisions", "credits")
                    for ev in s.get(k, [])]
        item["_sort_us"] = (item.get("accepted_us") or attempt_us
                            or (min(ev_times) if ev_times else op.get("created_us") or 0))
        if filters.get("state") and item.get("submission") != filters["state"] \
                and item.get("result") != filters["state"]:
            continue
        if filters.get("result") and item.get("result") != filters["result"]:
            continue
        # Period sums from pinned entries for this ticket in [frm,to).
        _pt = _ps = _pp = 0
        for _k in ("accepts", "rejects", "unknowns", "not_submitted", "holds", "decisions", "credits"):
            for _ev in s.get(_k, []):
                if not (frm is None or _ev["effective_us"] >= frm):
                    continue
                if to is not None and _ev["effective_us"] >= to:
                    continue
                for _en in by_seq.get(_ev["seq"], []):
                    if _en.get("ticket") in (None, trow["id"]):
                        _pt += _en["turnover"]; _ps += _en["settled_cost"]; _pp += _en["pnl"]
        item["period_turnover_minor"] = _pt
        item["period_settled_minor"] = _ps
        item["period_pnl_minor"] = _pp
        _times = _basis_times(item, basis)
        if basis and not _times:
            continue
        in_range = [t for t in _times if (frm is None or t >= frm) and (to is None or t < to)]
        if not in_range and (frm is not None or to is not None):
            continue
        when = max(in_range, default=0)
        del item["_settlement_times"]
        if filters.get("credit_pending") is not None:
            want = str(filters["credit_pending"]) in ("1", "true", "True")
            if bool(item["credit_pending"]) != want:
                continue
        item["_when"] = int(when or 0)
        items.append(item)
    items.sort(key=lambda i: (i["_when"], i["id"]), reverse=True)
    if filters.get("cursor"):
        cwhen, cid = _cursor_decode(filters["cursor"])
        items = [i for i in items if (i["_when"], i["id"]) < (cwhen, cid)]
    limit = _limit(filters)
    page, rest = items[:limit], items[limit:]
    nxt = _cursor_encode(page[-1]["_when"], page[-1]["id"]) if rest and page else None
    # A sibling ticket can advance the operation without changing this ticket.
    # Replay once for the page, using the same migration defaults as /operations.
    pinned_ops = {}
    if historical and page:
        op_ids = {i["op"] for i in page}
        pinned_ops = _pinned_operation_fields(db, [ops[oid] for oid in op_ids if oid in ops], pin)
    for i in page:
        op = pinned_ops.get(i["op"]) or ops.get(i["op"]) or {}
        i["op_version"] = op.get("version")
        i.pop("_when", None); i.pop("_sort_us", None); i.pop("_reject_us", None)
    return {"items": page, "next_cursor": nxt, "as_of_seq": pin}


_OP_LIFECYCLE_KINDS = ("select", "quote", "reserve", "state", "close", "record_external", "legacy_import")


def _pinned_operation_fields(db, rows: list[dict], pin: int) -> dict[str, dict]:
    """Reconstruct pinned (state, closed_us, approved_plan, version) for operations at seq <= pin."""
    all_ev = [
        dict(r) for r in db.execute(
            "SELECT seq, kind, op, ticket, recorded_us, data FROM events ORDER BY seq")
    ]
    has_lifecycle = set()
    for ev in all_ev:
        d = _load(ev["data"]) or {}
        if ev["op"] and (
                ev["kind"] in _OP_LIFECYCLE_KINDS
                or (ev["kind"] == "expired" and not ev["ticket"] and "submission" not in d)
                or (ev["kind"] == "denied" and d.get("action") == "quote")):
            has_lifecycle.add(ev["op"])
        elif ev["kind"] == "versions":
            has_lifecycle.update((d.get("changes") or {}).get("operations") or {})

    out = {}
    pinned_ev = [ev for ev in all_ev if ev["seq"] <= pin]
    versions_at_pin = {}
    ev_by_op = {}
    for ev in pinned_ev:
        if ev["op"]:
            ev_by_op.setdefault(ev["op"], []).append(ev)
        if ev["kind"] == "versions":
            d = _load(ev["data"]) or {}
            for oid, pair in ((d.get("changes") or {}).get("operations") or {}).items():
                if isinstance(pair, list) and len(pair) == 2:
                    versions_at_pin[oid] = pair[1]

    for r in rows:
        oid = r["id"]
        if oid not in has_lifecycle:
            continue
        origin = r.get("origin")
        if origin == "scanner":
            state, approved_plan, closed_us, version = "selected", None, None, 0
        elif origin == "external":
            state, approved_plan, closed_us, version = "partially_submitted", None, None, 0
        else:
            state, approved_plan, closed_us, version = r["state"], None, None, 1
        for ev in ev_by_op.get(oid, ()):
            kind = ev["kind"]
            d = _load(ev["data"]) or {}
            if kind == "legacy_import":
                lstat = d.get("legacy_status")
                if lstat == "pending":
                    state, closed_us = "submission_unknown", None
                elif lstat == "settled":
                    state, closed_us = "recovery_required", None
                elif lstat == "cancelled":
                    state, closed_us = "abandoned", r["created_us"]
            elif kind == "select":
                state, closed_us = "selected", None
            elif kind == "quote":
                state = "allocated"
            elif kind == "denied" and d.get("action") == "quote" and approved_plan is None:
                state = "selected"
            elif kind == "reserve":
                if d.get("rev") is not None:
                    approved_plan = d["rev"]
            elif kind == "expired" and not ev.get("ticket") and "submission" not in d:
                state, closed_us = "abandoned", ev["recorded_us"]
            elif kind == "state":
                state = d.get("after", state)
                closed_us = ev["recorded_us"] if state == "abandoned" else None
            elif kind == "close":
                state, closed_us = "closed", ev["recorded_us"]
        if oid in versions_at_pin:
            version = versions_at_pin[oid]
        out[oid] = {
            "state": state,
            "approved_plan": approved_plan,
            "closed_us": closed_us,
            "version": version,
        }
    return out


def _listing_operations(db, filters: dict, as_of_us, pin: int) -> dict:
    for _k in ("id", "op", "account", "book", "sport", "state", "result"):
        if filters.get(_k) is not None and not isinstance(filters[_k], str):
            raise _invalid("Neplatný filter")
    last = _last_seq(db)
    pinned = pin < last or filters.get("as_of_seq") == 0
    rows = [dict(r) for r in db.execute("SELECT * FROM operations ORDER BY created_us DESC, id DESC")]
    frm = _parse_when(filters["from"]) if filters.get("from") is not None else None
    to = _parse_when(filters["to"]) if filters.get("to") is not None else None
    result_by_op = {}
    accounts_by_op = {}
    books_by_op = {}
    ticket_ids_by_op = {}
    if pinned:
        st, by_seq = _ticket_state(db, pin, historical=True)
        accounts = {a["id"]: a for a in _scoped_accounts(db, {})}
        for trow in db.execute("SELECT * FROM tickets ORDER BY ordinal, id"):
            tr = dict(trow)
            if tr["id"] not in st:
                continue
            oid = tr["op"]
            titem = _ticket_item(db, tr, st, by_seq, pin)
            result_by_op.setdefault(oid, set()).add(titem["result"])
            accounts_by_op.setdefault(oid, set()).add(tr["account"])
            book = (accounts.get(tr["account"]) or {}).get("book")
            if book:
                books_by_op.setdefault(oid, set()).add(book)
            ticket_ids_by_op.setdefault(oid, []).append(tr["id"])
        op_ids_at_pin = {
            r[0] for r in db.execute(
                "SELECT DISTINCT op FROM events WHERE op IS NOT NULL AND seq <= ?", (pin,))
        } | set(ticket_ids_by_op)
        rows = [r for r in rows if r["id"] in op_ids_at_pin]
        op_overrides = _pinned_operation_fields(db, rows, pin)
        for r in rows:
            if r["id"] in op_overrides:
                r.update(op_overrides[r["id"]])
    else:
        for _tr in db.execute("SELECT op, result FROM tickets"):
            result_by_op.setdefault(_tr["op"], set()).add(_tr["result"])
        for _tr in db.execute("SELECT t.id, t.op, t.account, a.book FROM tickets t JOIN accounts a ON a.id=t.account ORDER BY t.ordinal, t.id"):
            accounts_by_op.setdefault(_tr["op"], set()).add(_tr["account"])
            books_by_op.setdefault(_tr["op"], set()).add(_tr["book"])
            ticket_ids_by_op.setdefault(_tr["op"], []).append(_tr["id"])

    items = []
    for r in rows:
        snap = _load(r.get("snapshot")) or {}
        if filters.get("id") and r["id"] != filters["id"]:
            continue
        if filters.get("op") and r["id"] != filters["op"]:
            continue
        if filters.get("account") and filters["account"] not in accounts_by_op.get(r["id"], set()):
            continue
        if filters.get("result") and filters["result"] not in result_by_op.get(r["id"], set()):
            continue
        if filters.get("state") and r["state"] != filters["state"]:
            continue
        if filters.get("sport") and snap.get("sport") != filters["sport"]:
            continue
        if filters.get("book") and filters["book"] not in books_by_op.get(r["id"], set()):
            continue
        if frm is not None and r["created_us"] < frm:
            continue
        if to is not None and r["created_us"] >= to:
            continue
        item = dict(r); item["snapshot"] = snap
        items.append(item)
    if filters.get("cursor"):
        cwhen, cid = _cursor_decode(filters["cursor"])
        items = [i for i in items if (i["created_us"], i["id"]) < (cwhen, cid)]
    limit = _limit(filters)
    page, rest = items[:limit], items[limit:]
    nxt = _cursor_encode(page[-1]["created_us"], page[-1]["id"]) if rest and page else None
    for i in page:
        i["ticket_ids"] = list(ticket_ids_by_op.get(i["id"], []))
    return {"items": page, "next_cursor": nxt, "as_of_seq": pin}


def _listing_audit(db, filters: dict, as_of_us, pin: int) -> dict:
    for _k in ("op", "op_id", "ticket", "account", "book", "kind", "q"):
        if filters.get(_k) is not None and not isinstance(filters[_k], str):
            raise _invalid("Neplatný filter")
    if filters.get("q") is not None and len(filters["q"]) > 256:
        raise _invalid("Filter q je príliš dlhý (max 256 znakov)")
    offset = filters.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > 10**9:
        raise _invalid("Neplatný offset")
    frm = _parse_when(filters["from"]) if filters.get("from") is not None else None
    to = _parse_when(filters["to"]) if filters.get("to") is not None else None
    if frm is not None and to is not None and to < frm:
        raise _invalid("Rozsah auditu je obrátený")
    clauses, args = ["seq <= ?"], [pin]
    op_filter = filters.get("op") or filters.get("op_id")
    if op_filter:
        clauses.append("op = ?"); args.append(op_filter)
    if filters.get("ticket"):
        clauses.append("ticket = ?"); args.append(filters["ticket"])
    if filters.get("account"):
        clauses.append("account = ?"); args.append(filters["account"])
    if filters.get("book"):
        clauses.append("account IN (SELECT id FROM accounts WHERE book = ?)")
        args.append(filters["book"])
    if filters.get("kind"):
        clauses.append("kind = ?"); args.append(filters["kind"])
    if frm is not None:
        clauses.append("effective_us >= ?"); args.append(frm)
    if to is not None:
        clauses.append("effective_us < ?"); args.append(to)
    base_where = " AND ".join(clauses)
    limit = _limit(filters)
    acc_books = {r["id"]: r["book"] for r in db.execute("SELECT id, book FROM accounts")}
    query_text = (filters.get("q") or "").strip().casefold()

    if query_text:
        all_rows = db.execute(f"SELECT * FROM events WHERE {base_where} ORDER BY seq DESC", args).fetchall()
        matched = []
        for r in all_rows:
            bk = acc_books.get(r["account"]) or ""
            haystack = " ".join(str(x or "") for x in (
                r["seq"], r["kind"], r["actor"], r["op"], r["ticket"], r["account"], bk,
                r["data"], r["evidence"],
            )).casefold()
            if query_text in haystack:
                matched.append(r)
        total = len(matched)
        if filters.get("cursor"):
            cwhen, _ = _cursor_decode(filters["cursor"])
            matched = [r for r in matched if r["seq"] < int(cwhen)]
        window = matched[offset:offset + limit + 1]
    else:
        total = int(db.execute(f"SELECT COUNT(*) FROM events WHERE {base_where}", args).fetchone()[0])
        page_clauses, page_args = list(clauses), list(args)
        if filters.get("cursor"):
            cwhen, _ = _cursor_decode(filters["cursor"])
            page_clauses.append("seq < ?"); page_args.append(int(cwhen))
        sql = "SELECT * FROM events WHERE " + " AND ".join(page_clauses) + " ORDER BY seq DESC"
        window = db.execute(sql + " LIMIT ? OFFSET ?", (*page_args, limit + 1, offset)).fetchall()

    items = []
    for r in window[:limit]:
        item = dict(r)
        item["book"] = acc_books.get(r["account"])
        item["data"] = _load(r["data"]) or {}
        item["evidence"] = _load(r["evidence"])
        item["entries"] = [dict(e) for e in db.execute(
            "SELECT * FROM entries WHERE seq = ? ORDER BY line", (r["seq"],))]
        items.append(item)
    nxt = _cursor_encode(items[-1]["seq"], "") if len(window) > limit and items else None
    return {"items": items, "total": total, "offset": offset, "limit": limit,
            "next_cursor": nxt, "as_of_seq": pin}


_LISTING_FILTERS = {
    "tickets": {"id", "op", "account", "book", "sport", "state", "result", "from", "to",
                "cursor", "limit", "as_of_seq", "basis", "credit_pending"},
    "operations": {"id", "op", "account", "book", "sport", "state", "result", "from", "to",
                   "cursor", "limit", "as_of_seq"},
    "audit": {"op", "op_id", "ticket", "account", "book", "kind", "from", "to", "q",
              "offset", "cursor", "limit", "as_of_seq"},
}
_REPORT_FILTERS = {"period", "from", "to", "weeks", "account", "book", "currency", "as_of_seq", "limit", "cursor"}


def _check_filters(filters: dict, allowed: set) -> None:
    extra = set(filters) - allowed
    if extra:
        raise _invalid("Neznámy filter")


def listing(db, resource: str, filters: dict | None = None, as_of_us=None) -> dict:
    if resource not in _LISTING_FILTERS:
        raise _invalid("Neznámy zdroj")
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise _invalid("Neplatné filtre")
    _check_filters(filters, _LISTING_FILTERS[resource])
    filters = dict(filters)
    pin = _pin_seq(db, filters, as_of_us)
    if resource == "tickets":
        return _listing_tickets(db, filters, as_of_us, pin)
    if resource == "operations":
        return _listing_operations(db, filters, as_of_us, pin)
    if resource == "audit":
        return _listing_audit(db, filters, as_of_us, pin)
    raise _invalid("Neznámy zdroj")


# ---------------------------------------------------------------- history (SS8)

def _row_segment(row: dict) -> tuple[str | None, str | None]:
    if not isinstance(row, dict):
        return None, None
    snap = row.get("snapshot") if isinstance(row.get("snapshot"), dict) else {}
    sport = row.get("sport") or snap.get("sport")
    market = row.get("canonical_market") or snap.get("canonical_market") \
        or row.get("market_family") or snap.get("market_family")
    return sport, market


def _segment_match(snap: dict, sport_want, market_want) -> bool:
    if sport_want and snap.get("sport") != sport_want:
        return False
    if market_want:
        market = snap.get("canonical_market")
        if not market:
            return False
        if market != market_want and str(market).split("_")[0] != str(market_want).split("_")[0]:
            return False
    return True


def history(db, accounts: list[dict], row: dict, now_us: int) -> dict:
    """Last-30-local-days per-account verdict history for Allocation (SS8.3).

    Keyed by account id -> {account, book, from_us, to_us, attempts, accepted,
    rejected, unknown, verdict_samples, p95_verdict_us, failure_rate,
    price_changes, free_limit_minor, samples:[{ticket, book, sport,
    market_family, submitted_us, decided_us, verdict, attempted_minor,
    upper_minor, observed_odds, price_changed}]}.
    """
    now_us = int(now_us)
    # Window: [local today-29d 00:00, local tomorrow 00:00) covers 30 local days incl. today.
    start = _midnight_us(_local_date(now_us) - timedelta(days=29))
    end = boundaries(now_us, "day")[1]
    sport_want, market_want = _row_segment(row or {})
    pin = _pin_seq(db, {}, now_us)
    events, by_seq = _active_events(db, pin)
    unknown_by_ticket = {}
    for ev in events:
        if ev["kind"] == "unknown" and ev.get("ticket"):
            unknown_by_ticket[ev["ticket"]] = ev
    tickets = {r["id"]: dict(r) for r in db.execute("SELECT * FROM tickets")}
    ops = {}
    for r in db.execute("SELECT * FROM operations"):
        ops[r["id"]] = _load(r["snapshot"]) or {}
    attempts_by_ticket = {}
    for r in db.execute("SELECT * FROM attempts ORDER BY submitted_us"):
        attempts_by_ticket.setdefault(r["ticket"], []).append(dict(r))
    # Free limit from pinned entry sums.
    sums: dict[str, dict] = defaultdict(lambda: {"cash": 0, "held": 0})
    for ev in events:
        for en in by_seq.get(ev["seq"], []):
            sums[en["account"]]["cash"] += en["cash"]
            sums[en["account"]]["held"] += en["held"]

    out: dict[str, dict] = {}
    for acc in accounts or []:
        aid = acc.get("id") if isinstance(acc, dict) else acc
        if not aid:
            continue
        samples = []
        for tid, atts in attempts_by_ticket.items():
            t = tickets.get(tid)
            if not t or t["account"] != aid:
                continue
            snap = ops.get(t["op"]) or {}
            market = snap.get("canonical_market")
            if not _segment_match(snap, sport_want, market_want):
                continue
            for a in atts:
                sub = a.get("submitted_us")
                if sub is None:
                    continue
                dec = a.get("decided_us")
                if not (start <= sub < end) and not (dec and start <= dec < end):
                    continue
                verdict = a.get("provider_state") or ("accepted" if dec else "unknown")
                if a.get("provider_state") == "rejected":
                    verdict = "rejected"
                # not_submitted is not a provider rejection: exclude from verdict stats.
                if any(e["kind"] == "not_submitted" and e.get("ticket") == tid for e in events):
                    continue
                _tev = [e for e in events if e.get("ticket") == tid]
                _bad = _tev and all((e["data"] or {}).get("incomplete")
                                    or (e["data"] or {}).get("legacy_internal")
                                    or (e["data"] or {}).get("identity_unverified") for e in _tev)
                if _bad and verdict == "accepted":
                    verdict = "unknown"
                native = _load(t.get("native")) or {}
                samples.append({
                    "ticket": tid, "attempt": a["id"], "book": native.get("bookmaker") or acc.get("book") if isinstance(acc, dict) else None,
                    "sport": snap.get("sport"), "market_family": market,
                    "submitted_us": sub, "decided_us": dec,
                    "verdict": verdict,
                    "attempted_minor": a.get("attempted_minor"),
                    "upper_minor": a.get("upper_minor"),
                    "observed_odds": a.get("declared_odds"),
                    "price_changed": False,
                })
        # Unknowns without attempt row: segment-filtered, submitted_us stays None (no click).
        known = {s["ticket"] for s in samples}
        for tid, ev in unknown_by_ticket.items():
            t = tickets.get(tid)
            if not t or t["account"] != aid or tid in known:
                continue
            if not (start <= ev["effective_us"] < end):
                continue
            snap = ops.get(t["op"]) or {}
            market = snap.get("canonical_market")
            if not _segment_match(snap, sport_want, market_want):
                continue
            samples.append({"ticket": tid, "attempt": None,
                            "book": (acc.get("book") if isinstance(acc, dict) else None),
                            "sport": snap.get("sport"), "market_family": market,
                            "submitted_us": None, "decided_us": None,
                            "verdict": "unknown",
                            "attempted_minor": ev["data"].get("attempted_minor"),
                            "upper_minor": ev["data"].get("upper_minor"),
                            "observed_odds": ev["data"].get("observed_odds") or ev["data"].get("observed"),
                            "price_changed": False})
        samples.sort(key=lambda s: s["submitted_us"] or 0)
        # Preparations (SS8): prepare->prepared/prepare_failed pairs by prepare_id, recorded_us.
        prep_by_id = {}
        done_by_pid = {}
        for ev in events:
            _pid = (ev["data"] or {}).get("prepare_id") if ev.get("ticket") else None
            if ev["kind"] == "prepare" and ev.get("ticket"):
                pid = _pid or ev.get("request_id")
                if pid:
                    prep_by_id[pid] = ev
            elif ev["kind"] in ("prepared", "prepare_failed") and _pid and _pid not in done_by_pid:
                done_by_pid[_pid] = ev
        preparations = prepared_ok = 0
        prep_durations = []
        price_changes = None
        for pid, pev in prep_by_id.items():
            t = tickets.get(pev.get("ticket"))
            if not t or t["account"] != aid:
                continue
            snap = ops.get(t["op"]) or {}
            market = snap.get("canonical_market")
            if not _segment_match(snap, sport_want, market_want):
                continue
            if not (start <= pev["recorded_us"] < end):
                continue
            preparations += 1
            done = done_by_pid.get(pid)
            if done is not None and (done.get("ticket") != pev.get("ticket") or done["seq"] <= pev["seq"]):
                done = None
            if done is None:
                continue
            dur = done["recorded_us"] - pev["recorded_us"]
            if dur >= 0:
                prep_durations.append(dur)
            if done["kind"] == "prepared":
                prepared_ok += 1
            if True:
                obs = (done["data"] or {}).get("observed_odds")
                if obs is not None and t.get("planned_odds") is not None:
                    if price_changes is None:
                        price_changes = 0
                    if str(obs) != str(t["planned_odds"]):
                        price_changes += 1
                        for smp in samples:
                            if smp["ticket"] == pev.get("ticket"):
                                smp["price_changed"] = True
        prep_durations.sort()
        prep_p95 = prep_durations[max(0, math.ceil(0.95 * len(prep_durations)) - 1)] if prep_durations else None
        durations = sorted(s["decided_us"] - s["submitted_us"] for s in samples
                           if s["decided_us"] is not None and s["submitted_us"] is not None
                           and s["verdict"] in ("accepted", "rejected")
                           and s["decided_us"] >= s["submitted_us"])
        p95 = None
        if durations:
            idx = max(0, math.ceil(0.95 * len(durations)) - 1)
            p95 = int(durations[idx])
        clicked = [s for s in samples if s["submitted_us"] is not None]
        fails = sum(1 for s in clicked if s["verdict"] in ("rejected", "unknown"))
        sm = sums.get(aid, {"cash": 0, "held": 0})
        free = sm["cash"] - sm["held"]
        rules = (acc.get("rules") if isinstance(acc, dict) else None) or {}
        if isinstance(rules, dict):
            free -= int(rules.get("cash_floor") or 0) + int(rules.get("reserve_buffer") or 0)
        _supplied_max = (acc.get("max_minor") if isinstance(acc, dict) else None)
        out[aid] = {
            "account": aid, "book": (acc.get("book") if isinstance(acc, dict) else None),
            "from_us": start, "to_us": end,
            "attempts": len(clicked),
            "accepted": sum(1 for s in samples if s["verdict"] == "accepted"),
            "rejected": sum(1 for s in samples if s["verdict"] == "rejected"),
            "unknown": sum(1 for s in samples if s["verdict"] == "unknown"),
            "unclicked_unknown": sum(1 for s in samples if s["verdict"] == "unknown" and s["submitted_us"] is None),
            "preparations": preparations, "prepared": prepared_ok, "prep_p95_us": prep_p95,
            "verdict_samples": len(durations), "p95_verdict_us": p95,
            "failure_rate": (fails / len(clicked)) if clicked else None,
            "price_changes": price_changes,
            "free_limit_minor": (_supplied_max if isinstance(_supplied_max, int) and not isinstance(_supplied_max, bool)
                                 else (max(0, free) if (sm["cash"] or sm["held"]) else None)),
            "samples": samples,
        }
    return out
