"""BetTracker v2: accounts, policies, cash, reconciliation (plan §4-7, 11).

Mutation entry: apply(tx, action, data) per shared contract. Read helper:
accounts(db, now_us, *, exclude_op=None) -> overview account rows.
No hidden defaults: a missing policy, stale statement or unverified payout
makes the account ineligible with explicit reasons.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from decimal import Decimal, InvalidOperation

from .bettracker_reports import boundaries as _boundaries, completed_weeks as _completed_weeks, verdict_metrics
from .bettracker_store import V2_BOOK_KEYS, BetError, _json


_STATUSES = ("active", "paused", "restricted", "reconcile", "closed")
_CASH_KINDS = ("opening", "deposit", "withdrawal")
_HEALTH_ACTIONS = ("report", "review", "pause")
_MONEY_POS = ("step", "preferred_step", "stake_min")
_MONEY_NONNEG = ("cash_floor", "reserve_buffer", "partial_loss_max", "profit_threshold",
                 "turnover_day", "turnover_week", "stake_max",
                 "exposure_max", "budget_day", "budget_week")
_RULE_KEYS = frozenset(_MONEY_POS + _MONEY_NONNEG + (
    "op_bankroll_bp", "odds_min", "odds_max", "max_balance_age_s", "min_roi_bp",
    "health_weeks", "health_action", "payout_verified"))
_CUR = re.compile(r"^[A-Z]{3}$")


def _invalid(msg):
    return BetError("invalid_payload", 422, msg)


def _conflict(msg):
    return BetError("external_conflict", 409, msg)


def _transition(msg):
    return BetError("invalid_transition", 409, msg)


def _is_int(v):
    return type(v) is int and abs(v) < 2**53




def _policy(db, account):
    row = db.execute("SELECT * FROM policies WHERE account=? ORDER BY rev DESC LIMIT 1",
                     (account,)).fetchone()
    if row is None:
        return None, None
    return dict(row), json.loads(row["rules"])


_EFFECTIVE = ("e.reverses IS NULL AND NOT EXISTS "
              "(SELECT 1 FROM events r WHERE r.reverses = e.seq)")


def _sums(db, account, *, since=None, until=None, op=None):
    """Entry-column sums over effective events for one account."""
    sql = (f"SELECT COALESCE(SUM(x.cash),0) cash, COALESCE(SUM(x.held),0) held,"
           f" COALESCE(SUM(x.open_cost),0) open_cost,"
           f" COALESCE(SUM(x.turnover),0) turnover,"
           f" COALESCE(SUM(x.settled_cost),0) settled_cost,"
           f" COALESCE(SUM(x.pnl),0) pnl,"
           f" COALESCE(SUM(CASE WHEN x.pnl<0 AND x.kind<>'correction_reversal'"
           f" AND NOT EXISTS (SELECT 1 FROM events rd WHERE rd.kind='decision'"
           f" AND json_extract(rd.data,'$.reopen_reversed')=1"
           f" AND CAST(json_extract(rd.data,'$.reopens_seq') AS INTEGER)=x.seq"
           f" AND rd.reverses IS NULL AND NOT EXISTS"
           f" (SELECT 1 FROM events r2 WHERE r2.reverses=rd.seq))"
           f" THEN -x.pnl ELSE 0 END),0) loss"
           f" FROM entries x JOIN events e ON e.seq=x.seq WHERE x.account=?"
           f" AND {_EFFECTIVE}")
    params = [account]
    if since is not None:
        sql += " AND e.effective_us>=?"; params.append(since)
    if until is not None:
        sql += " AND e.effective_us<?"; params.append(until)
    if op is not None:
        sql += (" AND (e.op=? OR x.ticket IN (SELECT id FROM tickets WHERE op=?))")
        params += [op, op]
    return dict(db.execute(sql, params).fetchone())

def _held_by_kind(db, account):
    rows = db.execute(
        "SELECT h.kind, COALESCE(SUM(h.amount),0) amt FROM holds h"
        " JOIN tickets t ON t.id=h.ticket WHERE t.account=? GROUP BY h.kind",
        (account,)).fetchall()
    return {r["kind"]: r["amt"] for r in rows}



def _active_us(db, account, start, end):
    """Measured recorded-active time in [start,end); None if unmeasured."""
    rows = db.execute(
        f"SELECT e.effective_us, json_extract(e.data,'$.status') st FROM events e"
        f" WHERE e.account=? AND e.kind='account_status' AND {_EFFECTIVE}"
        " ORDER BY e.effective_us, e.seq", (account,)).fetchall()
    if not rows:
        return None
    total = 0
    for i, r in enumerate(rows):
        if r["st"] != "active":
            continue
        seg_end = rows[i + 1]["effective_us"] if i + 1 < len(rows) else end
        lo, hi = max(r["effective_us"], start), min(seg_end, end)
        if hi > lo:
            total += hi - lo
    return total

def _diag(db, account, start, end):
    """§7 weekly/monthly samples (ledger-based), measured active time, changes."""
    s = _sums(db, account, since=start, until=end)
    def _cnt(sql, params):
        return db.execute(sql, params).fetchone()[0] or 0
    events = db.execute(
        f"SELECT e.kind, e.ticket, e.effective_us, e.data FROM events e WHERE e.account=?"
        f" AND e.ticket IS NOT NULL AND {_EFFECTIVE} AND e.effective_us>=? AND e.effective_us<?"
        " AND e.kind IN ('record_external','accept','legacy_confirm','reject','unknown','not_submitted')"
        " ORDER BY e.seq", (account, start, end))
    verdicts = verdict_metrics((dict(e, data=json.loads(e['data'])) for e in events), start, end)
    accepted, rejected, unknown = verdicts['accepted'], verdicts['rejected'], verdicts['unknown_count']
    pol = _cnt("SELECT COUNT(*) FROM policies WHERE account=? AND effective_us>=?"
               " AND effective_us<?", (account, start, end))
    stc = _cnt(f"SELECT COUNT(*) FROM events e WHERE e.account=? AND e.kind='account_status'"
               " AND e.effective_us>=? AND e.effective_us<?", (account, start, end))
    return {
        "from": start, "to": end, "pnl": s["pnl"],
        "settled_cost": s["settled_cost"], "turnover": s["turnover"],
        "roi_bp": (s["pnl"] * 10000 // s["settled_cost"]) if s["settled_cost"] > 0 else None,
        "samples": accepted + rejected + unknown,
        "accepted": accepted, "rejected": rejected, "unknown": unknown,
        "active_us": _active_us(db, account, start, end),
        "policy_changes": pol, "status_changes": stc,
    }


_PROFIT_LIMIT_LABEL = "Riziko obmedzenia účtu z dôvodu zisku (gubbing / profit-limit)"


def _health(db, account, rules, rev, now_us):
    """Completed-week profit-limit / gubbing risk check per §7; threshold breach triggers action."""
    empty = {
        "weeks": [], "month": None, "needs_review": False, "blocked": False,
        "action": None, "triggered": False,
        "alert_kind": "profit_limit_risk",
        "semantic_label": _PROFIT_LIMIT_LABEL,
        "profit_threshold_minor": None,
        "health_weeks": None,
    }
    if not rules:
        return empty, None
    action = rules["health_action"]
    weeks = []
    for start, end in _completed_weeks(now_us, rules["health_weeks"]):
        w = _diag(db, account, start, end)
        seqs = db.execute(
            f"SELECT x.seq, x.pnl, x.settled_cost FROM entries x JOIN events e"
            f" ON e.seq=x.seq WHERE x.account=? AND {_EFFECTIVE}"
            " AND e.effective_us>=? AND e.effective_us<? ORDER BY x.seq, x.line",
            (account, start, end)).fetchall()
        digest = hashlib.sha256(_json({
            "account": account, "week": [start, end], "rev": rev,
            "threshold": rules["profit_threshold"],
            "rows": [[r["seq"], r["pnl"], r["settled_cost"]] for r in seqs],
        }).encode()).hexdigest()[:16]
        triggered = w["pnl"] > 0 and w["pnl"] >= rules["profit_threshold"] >= 0
        w["triggered"] = triggered
        w["review"] = f"health:{rev}:{start}:{digest}" if triggered else None
        weeks.append(w)
    trig = [w for w in weeks if w["triggered"]]
    health_review = None
    needs_review = False
    for w in trig:  # each triggered week judged individually
        resolved = db.execute(
            "SELECT 1 FROM reviews WHERE account=? AND reason=? AND resolved_seq IS NOT NULL"
            " LIMIT 1", (account, w["review"])).fetchone()
        w["resolved"] = resolved is not None
        if resolved is None and health_review is None:
            health_review = w["review"]
    if action == "review":
        needs_review = any(not w.get("resolved") for w in trig)
    cur_m, _ = _boundaries(now_us, "month")
    prev_m, _ = _boundaries(cur_m - 1, "month")
    return {
        "weeks": weeks, "action": action, "triggered": bool(trig),
        "needs_review": needs_review,
        "blocked": bool(trig) if action == "pause" else False,
        "month": _diag(db, account, prev_m, cur_m),
        "alert_kind": "profit_limit_risk",
        "semantic_label": _PROFIT_LIMIT_LABEL,
        "profit_threshold_minor": rules["profit_threshold"],
        "health_weeks": rules["health_weeks"],
    }, health_review


def ensure_health_reviews(tx, account):
    """Create missing open health reviews (Main maintenance calls this)."""
    acc = tx.get("accounts", account)
    prow, rules = _policy(tx.db, account)
    if rules is None or rules["health_action"] not in ("review", "pause"):
        return []
    health, _ = _health(tx.db, account, rules, prow["rev"], tx.now)
    created = []
    for week in health["weeks"]:
        if not week["triggered"]:
            continue
        reason = week["review"]
        exists = tx.db.execute(
            "SELECT 1 FROM reviews WHERE account=? AND reason=?",
            (account, reason)).fetchone()
        if exists:  # open OR resolved: never recreate
            continue
        seq = tx.event("health_review",
                       {"account": account, "reason": reason,
                        "week": [week["from"], week["to"]]},
                       account=account)
        tx.review(reason, seq, account=account)
        created.append(reason)
    return created


def statement_fresh(reconciled_us, now_us, max_age_s=None):
    return (reconciled_us is not None and reconciled_us <= now_us
            and (max_age_s is None or now_us - reconciled_us <= max_age_s * 1_000_000))


def accounts(db, now_us, *, exclude_op=None):
    """Overview account rows per contract (all §6 constraints)."""
    rows = []
    day_s, day_e = _boundaries(now_us, "day")
    week_s, week_e = _boundaries(now_us, "week")
    for acc in db.execute("SELECT * FROM accounts ORDER BY book, alias, currency"):
        acc = dict(acc)
        prow, rules = _policy(db, acc["id"])
        rev = prow["rev"] if prow else None
        total = _sums(db, acc["id"])
        own_held = _sums(db, acc["id"], op=exclude_op)["held"] if exclude_op else 0
        held_lim = total["held"] - own_held
        today = _sums(db, acc["id"], since=day_s, until=day_e)
        week = _sums(db, acc["id"], since=week_s, until=week_e)
        reasons = []

        def add(field, required, remaining):
            reasons.append({"account": acc["id"], "field": field,
                            "required": required, "remaining": remaining})
        binding = None
        limits = []
        max_minor = 0
        if acc["status"] != "active":
            add("status", "active", acc["status"])
        open_revs = [r["reason"] for r in db.execute(
            "SELECT reason FROM reviews WHERE account=? AND resolved_seq IS NULL"
            " AND reason NOT LIKE 'health:%'", (acc["id"],))]
        for r in open_revs:
            add("review", "resolved", r)
        if db.execute(
                "SELECT 1 FROM legacy_map lm JOIN tickets t ON t.id=lm.ticket"
                " WHERE t.account=? AND lm.status='unreviewed' LIMIT 1", (acc["id"],)).fetchone():
            add("legacy_unreviewed", 0, "unreviewed")
        unknown = db.execute(
            "SELECT COUNT(*) c FROM tickets WHERE account=? AND submission='unknown'",
            (acc["id"],)).fetchone()
        if unknown and unknown["c"]:
            add("unknown", 0, unknown["c"])
        if rules is None:
            add("rules", "policy", None)
        else:
            if rules.get("payout_verified") is not True:
                add("payout_verified", True, rules.get("payout_verified"))
            if not (acc["currency"] == "EUR" and acc["scale"] == 2):
                add("currency", "EUR/2", f"{acc['currency']}/{acc['scale']}")
            max_age_us = rules["max_balance_age_s"] * 1_000_000
            if not statement_fresh(acc["reconciled_us"], now_us, rules["max_balance_age_s"]):
                add("reconciled_us", max_age_us, None if acc["reconciled_us"] is None else 0)
            limit_rows = [
                ("turnover_day", rules["turnover_day"] - today["turnover"] - held_lim),
                ("turnover_week", rules["turnover_week"] - week["turnover"] - held_lim),
                ("available_after_floor", total["cash"] - held_lim
                 - rules["cash_floor"] - rules["reserve_buffer"]),
                ("exposure_max", rules["exposure_max"] - total["open_cost"] - held_lim),
                ("budget_day", rules["budget_day"] - today["loss"]
                 - total["open_cost"] - held_lim),
                ("budget_week", rules["budget_week"] - week["loss"]
                 - total["open_cost"] - held_lim),
                ("stake_max", rules["stake_max"]),
            ]
            binding = min(limit_rows, key=lambda kv: kv[1])[0]
            max_minor = max(0, min(v for _, v in limit_rows))
            limits = [{"account": acc["id"], "field": n,
                       "required": rules["stake_min"], "remaining": max(0, v),
                       "binding": n == binding} for n, v in limit_rows]
            if max_minor < rules["stake_min"]:
                add(binding, rules["stake_min"], max_minor)
        health, health_review = _health(db, acc["id"], rules, rev, now_us)
        if health["needs_review"]:
            add("health", "review", health_review)
        if health["blocked"]:
            add("health", "pause_cleared", health["action"])
        rows.append({
            "id": acc["id"], "book": acc["book"], "alias": acc["alias"],
            "currency": acc["currency"], "scale": acc["scale"],
            "version": acc["version"], "status": acc["status"],
            "rules": rules, "rev": rev, "reconciled_us": acc["reconciled_us"],
            "cash": total["cash"], "held": total["held"],
            "held_by_kind": _held_by_kind(db, acc["id"]),
            "turnover_day": today["turnover"], "turnover_week": week["turnover"],
            "open_cost": total["open_cost"],
            "available": total["cash"] - total["held"],
            "binding": binding, "limits": limits,
            "max_minor": max_minor,
            "eligible": not reasons,
            "reasons": reasons,
            "health": health, "health_review": health_review,
        })
    return rows


# --- mutations ---------------------------------------------------------------

def _validate_rules(rules):
    if not isinstance(rules, dict):
        raise _invalid("Pravidlá musia byť objekt")
    if set(rules) != _RULE_KEYS:
        raise _invalid("Pravidlá musia obsahovať presne povinné polia §6")
    for k in _MONEY_POS:
        if not _is_int(rules[k]) or rules[k] <= 0:
            raise _invalid(f"Pole {k} musí byť kladné celé číslo")
    for k in _MONEY_NONNEG:
        if not _is_int(rules[k]) or rules[k] < 0:
            raise _invalid(f"Pole {k} musí byť nezáporné celé číslo")
    if not _is_int(rules["op_bankroll_bp"]) or not 0 <= rules["op_bankroll_bp"] <= 10000:
        raise _invalid("op_bankroll_bp musí byť v rozsahu 0…10000")
    if not _is_int(rules["min_roi_bp"]) or rules["min_roi_bp"] < 0:
        raise _invalid("min_roi_bp musí byť nezáporné celé číslo")
    if not _is_int(rules["max_balance_age_s"]) or rules["max_balance_age_s"] <= 0:
        raise _invalid("max_balance_age_s musí byť kladné celé číslo")
    if not _is_int(rules["health_weeks"]) or not 1 <= rules["health_weeks"] <= 52:
        raise _invalid("health_weeks musí byť celé číslo 1…52")
    if rules["health_action"] not in _HEALTH_ACTIONS:
        raise _invalid("Neplatná health_action")
    if type(rules["payout_verified"]) is not bool:
        raise _invalid("payout_verified musí byť boolean")
    if rules["stake_max"] > 0 and rules["stake_min"] > rules["stake_max"]:
        raise _invalid("stake_min nesmie presiahnuť stake_max")
    odds = {}
    for k in ("odds_min", "odds_max"):
        v = rules[k]
        if not isinstance(v, str) or not re.fullmatch(r"(0|[1-9]\d*)(\.\d*[1-9])?", v):
            raise _invalid(f"Kurz {k} musí byť kanonický reťazec > 1 bez trailing núl")
        try:
            odds[k] = Decimal(v)
        except InvalidOperation:
            raise _invalid(f"Neplatný kurz {k}")
        if not odds[k].is_finite() or odds[k] <= 1:
            raise _invalid(f"Kurz {k} musí byť väčší ako 1")
    if odds["odds_min"] > odds["odds_max"]:
        raise _invalid("odds_min nesmie presiahnuť odds_max")
    return rules


def _payment_existing(tx, account, reference):
    row = tx.db.execute("SELECT * FROM payments WHERE account=? AND reference=?",
                        (account, reference)).fetchone()
    if row:
        return dict(row)
    # payments contains only the current projection. Retired receipt references
    # remain reserved in the immutable journal, including pre-upgrade corrections.
    if tx.db.execute("""
        SELECT 1 FROM events WHERE account=? AND kind IN ('cash','adjust','credit')
          AND json_extract(evidence,'$.reference')=? LIMIT 1
    """, (account, reference)).fetchone():
        raise _conflict("Referencia patrí k skoršej platbe. Overte pôvodný doklad.")
    return None


def _payment_event(tx, event_seq):
    return dict(tx.db.execute("SELECT * FROM events WHERE seq=?",
                              (event_seq,)).fetchone())


def apply(tx, action, data):
    if action == "account":
        return _account(tx, data)
    if action == "policy":
        return _policy_cmd(tx, data)
    if action == "account_status":
        return _status(tx, data)
    if action == "cash":
        return _cash(tx, data)
    if action == "reconcile":
        return _reconcile(tx, data)
    if action == "adjust":
        return _adjust(tx, data)
    raise BetError("invalid_request", 400, "Neznáma akcia konta")


def _account(tx, data):
    book, alias = data.get("book"), data.get("alias")
    currency, scale = data.get("currency"), data.get("scale")
    if book not in V2_BOOK_KEYS:
        raise _invalid("Neznáma stávkovka")
    if not isinstance(alias, str) or not alias.strip():
        raise _invalid("Alias účtu je povinný")
    if not isinstance(currency, str) or not _CUR.match(currency):
        raise _invalid("Mena musí byť trojpísmenový kód")
    if not _is_int(scale) or not 0 <= scale <= 6:
        raise _invalid("Škála musí byť celé číslo 0…6")
    if currency == "EUR" and scale != 2:
        raise _invalid("EUR účet musí mať škálu 2")
    dup = tx.db.execute(
        "SELECT id FROM accounts WHERE book=? AND alias=? AND currency=?",
        (book, alias, currency)).fetchone()
    if dup:
        raise _conflict("Účet s týmto názvom už existuje")
    new_id = str(uuid.uuid4())
    tx.db.execute(
        "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us)"
        " VALUES (?,?,?,?,?,'reconcile',0,NULL)",
        (new_id, book, alias, currency, scale))
    tx.account = new_id
    tx.event("account", {"book": book, "alias": alias, "currency": currency,
                         "scale": scale}, account=new_id)
    return {"account": new_id}


def _policy_cmd(tx, data):
    acc = data.get("account") or tx.account
    tx.get("accounts", acc)
    rules = _validate_rules(data.get("rules"))
    row = tx.db.execute("SELECT COALESCE(MAX(rev),0) m FROM policies WHERE account=?",
                        (acc,)).fetchone()
    rev = row["m"] + 1
    tx.db.execute("INSERT INTO policies(account,rev,effective_us,rules) VALUES (?,?,?,?)",
                  (acc, rev, tx.now, _json(rules)))
    tx.account = acc
    tx.touch("accounts", acc)
    tx.event("policy", {"account": acc, "rev": rev, "rules": rules}, account=acc)
    return {"account": acc, "rev": rev}


_TRANSITIONS = {  # target -> allowed predecessor statuses
    "active": ("reconcile", "paused"),
    "paused": ("active", "reconcile", "restricted"),
    "restricted": ("active", "paused", "reconcile"),
    "reconcile": ("active", "paused", "restricted"),
    "closed": ("active", "paused", "restricted", "reconcile"),
}

def _status(tx, data):
    acc = data.get("account") or tx.account
    row = tx.get("accounts", acc)
    target = data.get("status")
    if target not in _STATUSES:
        raise _invalid("Neplatný stav účtu")
    if row["status"] == "closed":
        raise _transition("Uzavretý účet nemožno zmeniť")
    if target == "paused" and row["status"] == "restricted":
        raise _transition("Z restricted sa pokračuje len cez reconcile")
    if target == row["status"] or row["status"] not in _TRANSITIONS[target]:
        raise _transition(f"Prechod {row['status']} → {target} nie je dovolený")
    if row["status"] == "restricted" and target == "reconcile":
        evd = data.get("evidence") or {}
        if not evd or evd.get("type") == "operator_attestation":
            raise _invalid("Ukončenie obmedzenia vyžaduje doložený dôkaz, nie len atestáciu")
    if target == "active":
        if row["reconciled_us"] is None:
            raise BetError("not_actionable", 422,
                           "Aktivácia vyžaduje zosúladený výpis")
        _, rules = _policy(tx.db, acc)
        if not statement_fresh(row["reconciled_us"], tx.now, rules and rules["max_balance_age_s"]):
            raise BetError("not_actionable", 422, "Rekonciliácia účtu je zastaraná")
    if target == "restricted":
        tx.db.execute("UPDATE accounts SET status=?, reconciled_us=NULL WHERE id=?",
                      (target, acc))
    else:
        tx.db.execute("UPDATE accounts SET status=? WHERE id=?", (target, acc))
    tx.account = acc
    tx.touch("accounts", acc)
    tx.event("account_status",
             {"account": acc, "status": target, "reason": data.get("reason", "")},
             account=acc, evidence=data.get("evidence"))
    return {"account": acc, "status": target}


def _cash(tx, data):
    acc = data.get("account") or tx.account
    tx.get("accounts", acc)
    kind, amount = data.get("kind"), data.get("amount_minor")
    eff = data.get("effective_us", tx.now)
    if kind not in _CASH_KINDS:
        raise _invalid("Neplatný druh pohybu")
    if not _is_int(amount) or amount <= 0:
        raise _invalid("Suma pohybu musí byť kladné celé číslo")
    evidence = data.get("evidence") or {}
    ref = evidence.get("reference")
    if not ref:
        raise _invalid("Pohyb vyžaduje odkaz na doklad")
    existing = _payment_existing(tx, acc, ref)
    if existing:
        e = _payment_event(tx, existing["event_seq"])
        old = json.loads(e["data"])
        if (e["kind"] == "cash" and old.get("kind") == kind
                and old.get("amount_minor") == amount
                and e["effective_us"] == eff and e["account"] == acc):
            return {"account": acc, "duplicate": True}
        raise _conflict("Doklad už existuje s inými faktami")
    opening = tx.db.execute(
        f"SELECT 1 FROM events e WHERE e.account=?"
        f" AND {_EFFECTIVE} AND (e.kind='legacy_opening'"
        f" OR (e.kind='cash' AND json_extract(e.data,'$.kind')='opening'))"
        " LIMIT 1", (acc,)).fetchone()
    if kind == "opening":
        if opening:
            raise _conflict("Opening účet už existuje")
    elif not opening:
        raise _invalid("Prvý pohyb účtu musí byť opening")
    seq = tx.event("cash", {"account": acc, "kind": kind, "amount_minor": amount,
                            "effective_us": eff},
                   account=acc, effective_us=eff, evidence=evidence)
    delta = amount if kind in ("opening", "deposit") else -amount
    tx.entry(seq, acc, kind="cash", cash=delta)
    tx.db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
                  " VALUES (?,?,NULL,?)", (acc, ref, seq))
    tx.account = acc
    tx.touch("accounts", acc)
    return {"account": acc, "cash": _sums(tx.db, acc)["cash"]}


def _book_at(db, account, observed_us):
    row = db.execute(
        f"SELECT COALESCE(SUM(x.cash),0) c FROM entries x JOIN events e ON e.seq=x.seq"
        f" WHERE x.account=? AND {_EFFECTIVE} AND e.effective_us<=?",
        (account, observed_us)).fetchone()
    return row["c"]


def recheck_reconciliation(db, request_id, account):
    """Compare the final book, including all reversals and replacements, at the matched cutoff."""
    row = db.execute("""
        SELECT a.reconciled_us, (
          SELECT e.data FROM events e WHERE e.account=a.id AND e.kind='reconcile'
            AND e.effective_us=a.reconciled_us AND json_extract(e.data,'$.matched')=1
          ORDER BY e.seq DESC LIMIT 1
        ) AS proof FROM accounts a
        WHERE a.id=? AND a.reconciled_us IS NOT NULL AND EXISTS (
          SELECT 1 FROM events e JOIN entries x ON e.seq=x.seq
          WHERE e.request_id=? AND x.account=a.id AND x.cash<>0 AND e.effective_us<=a.reconciled_us
        )""", (account, request_id)).fetchone()
    if row is None:
        return
    observed, proof = row
    statement = json.loads(proof).get("statement_minor") if proof else None
    if not _is_int(statement) or statement != _book_at(db, account, observed):
        db.execute("UPDATE accounts SET reconciled_us=NULL WHERE id=?", (account,))


def _reconcile(tx, data):
    acc = data.get("account") or tx.account
    row = tx.get("accounts", acc)
    statement, observed = data.get("statement_minor"), data.get("observed_us")
    if not _is_int(statement):
        raise _invalid("Výpis musí byť celé číslo minor")
    if not _is_int(observed) or observed > tx.now:
        raise _invalid("Čas pozorovania výpisu je neplatný")
    last = tx.db.execute(
        "SELECT MAX(effective_us) m FROM events WHERE account=? AND kind='account_status'"
        " AND json_extract(data,'$.status')='reconcile'", (acc,)).fetchone()
    if last and last["m"] is not None and observed < last["m"]:
        raise _invalid("Výpis musí byť pozorovanejší než návrat do reconcile")
    book = _book_at(tx.db, acc, observed)
    difference = statement - book
    seq = tx.event("reconcile",
                   {"account": acc, "statement_minor": statement,
                    "observed_us": observed, "reason": data.get("reason", ""),
                    "matched": difference == 0, "difference_minor": difference,
                    "book_minor": book},
                   account=acc, effective_us=observed,
                   evidence=data.get("evidence"))
    tx.account = acc
    tx.touch("accounts", acc)
    if difference == 0:
        new_rec = max(observed, row["reconciled_us"] or 0)
        tx.db.execute("UPDATE accounts SET reconciled_us=? WHERE id=?", (new_rec, acc))
        tx.db.execute(
            "UPDATE reviews SET resolved_seq=? WHERE account=? AND reason='reconcile_mismatch'"
            " AND resolved_seq IS NULL AND opened_seq IN"
            " (SELECT seq FROM events WHERE effective_us<=?)", (seq, acc, observed))
        return {"account": acc, "matched": True, "difference_minor": 0,
                "book_minor": book, "reconciled_us": new_rec}
    tx.db.execute("UPDATE accounts SET reconciled_us=NULL WHERE id=?", (acc,))
    review = tx.review("reconcile_mismatch", seq, account=acc)
    return {"account": acc, "matched": False, "difference_minor": difference,
            "book_minor": book, "review": review}


_UNSET = object()


def _adjust(tx, data, *, effective_us=_UNSET):
    acc = data.get("account") or tx.account
    tx.get("accounts", acc)
    difference, review_id = data.get("difference_minor"), data.get("review")
    if not _is_int(difference) or difference == 0:
        raise _invalid("Rozdiel úpravy musí byť nenulové celé číslo")
    review = tx.db.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if review is None:
        raise BetError("not_found", 404, "Review nenájdené")
    review = dict(review)
    if review.get("account") != acc or review["reason"] != "reconcile_mismatch":
        raise _invalid("Review nepatrí k tomuto účtu a rekonciliácii")
    evidence = data.get("evidence") or {}
    ref = evidence.get("reference")
    if not ref:
        raise _invalid("Úprava vyžaduje odkaz na doklad")
    # Read the original JSON types: SQLite json_extract maps booleans to integers.
    row = tx.db.execute(
        f"SELECT e.effective_us, e.data FROM events e WHERE e.seq=? AND e.account=?"
        f" AND e.kind='reconcile' AND {_EFFECTIVE}", (review["opened_seq"], acc)).fetchone()
    source = json.loads(row["data"]) if row else None
    if (not isinstance(source, dict) or source.get("matched") is not False
            or not all(_is_int(source.get(k)) for k in ("observed_us", "statement_minor", "difference_minor"))
            or source["observed_us"] != row["effective_us"]):
        raise _transition("Neplatná pôvodná rekonciliácia. Overte výpis.")
    observed = source["observed_us"]
    # The sync bridge can attest the observation time, never override it, even on replay.
    if effective_us is not _UNSET and (not _is_int(effective_us) or effective_us != observed):
        raise _invalid("Čas úpravy musí byť zhodný s časom výpisu.")
    existing = _payment_existing(tx, acc, ref)
    if existing:
        e = _payment_event(tx, existing["event_seq"])
        old = json.loads(e["data"])
        if (e["kind"] == "adjust" and old.get("difference_minor") == difference
                and (effective_us is _UNSET or e["effective_us"] == observed)
                and old.get("review") == review_id and e["account"] == acc):
            return {"account": acc, "duplicate": True}
        raise _conflict("Doklad už existuje s inými faktami")
    if review["resolved_seq"] is not None:
        raise _transition("Review je už vyriešené")
    unknown = tx.db.execute(
        "SELECT 1 FROM tickets WHERE account=? AND submission='unknown' LIMIT 1",
        (acc,)).fetchone()
    if unknown:
        raise BetError("not_actionable", 422,
                       "Úprava je zakázaná, kým existujú neisté tikety účtu")
    # A fresh account version does not prove that the original discrepancy still exists.
    if (source["difference_minor"] != difference
            or source["statement_minor"] - _book_at(tx.db, acc, observed) != difference):
        raise _transition("Rozdiel už nezodpovedá výpisu. Zopakujte rekonciliáciu.")
    # At equal observation times, even a zero replacement supersedes earlier reviews.
    if tx.db.execute(
            f"SELECT 1 FROM events e WHERE e.account=? AND (e.effective_us,e.seq)>(?,?) AND {_EFFECTIVE}"
            " AND (e.kind='adjust' OR (e.kind='reconcile' AND json_extract(e.data,'$.matched')=1))"
            " LIMIT 1", (acc, observed, review["opened_seq"])).fetchone():
        raise _transition("Účet má novšiu úpravu alebo zhodný výpis. Overte aktuálny výpis.")
    seq = tx.event("adjust",
                   {"account": acc, "difference_minor": difference,
                    "review": review_id, "reason": data.get("reason", "")},
                   account=acc, evidence=evidence, effective_us=observed)
    tx.entry(seq, acc, kind="adjust", cash=difference)
    tx.db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
                  " VALUES (?,?,NULL,?)", (acc, ref, seq))
    tx.db.execute("UPDATE reviews SET resolved_seq=? WHERE id=?", (seq, review_id))
    tx.account = acc
    tx.touch("accounts", acc)
    return {"account": acc, "cash": _sums(tx.db, acc)["cash"], "review": review_id}
