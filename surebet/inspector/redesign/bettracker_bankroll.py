"""BetTracker Pro: Bankroll, true drawdown (net of cashflows), concentration & unlock schedule.

Read-only module using exact integer minor units and Decimal/Fraction arithmetic
(zero float drift). Strictly separates owner cashflows (opening, deposit, withdrawal,
transfer, non-betting adjust) from realized betting P/L so withdrawals NEVER look
like betting losses or drawdown.

Also aligns worst-case open exposure with R17 bounded-unknown single-leg void math.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from .bettracker_accounts import accounts as _accounts_view
from .bettracker_reports import (
    TZ,
    US,
    _active_events,
    _check_filters,
    _invalid,
    _last_seq,
    _load,
    _parse_when,
    _pin_seq,
    _scoped_accounts,
    _ticket_item,
    _ticket_state,
)

PROFIT_LIMIT_SEMANTIC_LABEL = (
    "Riziko obmedzenia účtu z dôvodu zisku (gubbing / profit-limit)"
)

_BANKROLL_FILTERS = {"currency", "from", "to", "as_of_seq"}

_COMPLEMENT = {
    "home": "away",
    "away": "home",
    "over": "under",
    "under": "over",
    "yes": "no",
    "no": "yes",
    "1X": "away",
    "X2": "home",
}

_UNLOCK_WINDOWS = (
    ("overdue_or_live", "Prebieha / čaká na vyhodnotenie"),
    ("within_2h", "Do 2 hodín"),
    ("within_24h", "Do 24 hodín"),
    ("within_72h", "1 až 3 dni"),
    ("later", "Viac ako 3 dni"),
    ("unscheduled", "Bez známeho času štartu"),
)


def _bps(numerator: int, denominator: int) -> int | None:
    if denominator <= 0:
        return None
    val = (Decimal(numerator) * 10000 / Decimal(denominator)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(val)


def _drawdown_bps(drawdown_minor: int, peak_capital_ref: int, peak_equity: int) -> int | None:
    if drawdown_minor <= 0:
        return 0
    if peak_capital_ref > 0:
        return _bps(drawdown_minor, peak_capital_ref)
    if peak_equity > 0:
        return _bps(drawdown_minor, peak_equity)
    return None


def _bps_to_pct_str(bps: int | None) -> str | None:
    if bps is None:
        return None
    val = (Decimal(bps) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(val, "f")


def _frac_price(value) -> Fraction | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    if not dec.is_finite() or dec <= 1:
        return None
    return Fraction(dec)


def _int_or_none(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _start_to_us(value) -> int | None:
    """Parse event start timestamp (epoch sec, epoch ms/us, or ISO string) -> epoch us."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        # Epoch seconds (~1.7e9) vs ms (~1.7e12) vs us (~1.7e15)
        if value >= 10**14:
            return int(value)
        if value >= 10**11:
            return int(round(value * 1000))
        return int(round(value * US))
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            num = float(s)
            return _start_to_us(num)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            return int(dt.timestamp() * US)
        except ValueError:
            return None
    return None


def _ticket_outcome(t: dict, idx: int) -> str:
    native = t.get("native")
    if isinstance(native, dict) and native.get("outcome"):
        return str(native["outcome"])
    if t.get("outcome"):
        return str(t["outcome"])
    return f"leg{idx}"


def _ticket_price_frac(t: dict) -> Fraction | None:
    for k in ("accepted_odds", "planned_odds", "observed_odds", "price"):
        fr = _frac_price(t.get(k))
        if fr is not None:
            return fr
    return None


def op_worst_case_exposure(tickets: list[dict], outcomes: list[str] | None = None) -> dict:
    """Compute bounded worst-case open & single-leg-void exposure for one operation.

    Aligned with R17 `allocation.exposure()` (commit 452fcd5): bounded unknown
    tickets are included in both normal worst-case and single-leg void worst-case.
    Unbounded unknown tickets (missing `upper_minor`) mark `bounded=False`.
    """
    ordered = sorted(
        enumerate(tickets or []),
        key=lambda pair: (
            pair[1].get("ordinal")
            if isinstance(pair[1], dict) and isinstance(pair[1].get("ordinal"), int)
            else pair[0]
        ),
    )
    realized = 0
    open_legs: list[tuple[str, int, Fraction]] = []
    unknowns: list[tuple[str, int | None, int | None, Fraction | None, Fraction | None]] = []
    in_flight_hold = 0
    locked_total = 0

    for idx, t in ordered:
        if not isinstance(t, dict):
            continue
        hold = _int_or_none(t.get("hold_minor")) or 0
        open_m = _int_or_none(t.get("open_minor")) or 0
        pending = _int_or_none(t.get("pending_cost_minor")) or 0
        locked_total += open_m + pending + hold
        pnl = _int_or_none(t.get("pnl_minor"))
        if pnl is None:
            pnl = _int_or_none(t.get("pnl"))
        if pnl is not None:
            realized += pnl
        sub = str(t.get("submission") or "")
        attempts = t.get("attempts") if isinstance(t.get("attempts"), list) else []
        srcs = [t, *attempts]

        def _first(keys):
            for d in srcs:
                if isinstance(d, dict):
                    for k in keys:
                        v = d.get(k)
                        if v is not None and not isinstance(v, bool):
                            return v
            return None

        if sub in ("unknown", "legacy_unverified"):
            upper = _int_or_none(_first(("upper_minor", "confirmed_upper_minor", "upper_bound_minor")))
            if upper is not None and upper <= 0:
                upper = None
            obs_stake = _int_or_none(
                _first(("observed_minor", "attempted_minor", "declared_minor", "planned_minor"))
            )
            planned_price = _frac_price(_first(("planned_odds", "declared_odds")))
            observed_price = _frac_price(_first(("observed_odds",)))
            if planned_price is None and observed_price is None:
                obs_stake = max(obs_stake or 0, _int_or_none(_first(("attempted_minor",))) or 0)
            unknowns.append((_ticket_outcome(t, idx), obs_stake, upper, planned_price, observed_price))
            continue

        if sub in ("intent_recorded", "attempted"):
            # Possibly submitted to bookmaker: treat held/declared amount as bounded unknown.
            upper = _int_or_none(_first(("attempted_minor", "declared_minor", "hold_minor", "planned_minor")))
            if upper is None or upper <= 0:
                upper = hold if hold > 0 else None
            planned_price = _frac_price(_first(("declared_odds", "planned_odds")))
            unknowns.append((_ticket_outcome(t, idx), upper, upper, planned_price, None))
            in_flight_hold += hold
            continue

        if sub == "accepted":
            open_stake = open_m + pending
            if open_stake > 0:
                fr = _ticket_price_frac(t)
                if fr is not None:
                    open_legs.append((_ticket_outcome(t, idx), open_stake, fr))
                else:
                    # Accepted without valid odds: conservative full-stake loss
                    unknowns.append((_ticket_outcome(t, idx), open_stake, open_stake, None, None))
            continue

        # preparing/prepared/awaiting_manual/planned holds: not submitted yet (zero live market risk)
        if hold > 0:
            in_flight_hold += hold

    all_outcomes = [str(o) for o in (outcomes or [])]
    for idx, t in ordered:
        if isinstance(t, dict):
            oc = _ticket_outcome(t, idx)
            if oc not in all_outcomes:
                all_outcomes.append(oc)
    if outcomes is None and len(all_outcomes) == 1 and (open_legs or unknowns):
        all_outcomes.append(_COMPLEMENT.get(all_outcomes[0]) or "__other__")

    unbounded = any(u[2] is None for u in unknowns)
    if not open_legs and not unknowns:
        return {
            "bounded": True,
            "locked_minor": locked_total,
            "worst_case_loss_minor": 0,
            "normal_worst_loss_minor": 0,
            "void_worst_loss_minor": 0,
            "known_floor_loss_minor": 0,
        }

    def _unk_worst_contrib(u, oc):
        uoc, obs_stake, upper, pfr, ofr = u
        opts = [0]
        prices = [p for p in (pfr, ofr) if p is not None]
        if upper is not None and not prices:
            opts.append(-max(upper, obs_stake or 0))
        elif upper is not None:
            for fr in prices:
                for st in {obs_stake, upper} - {None}:
                    opts.append(((fr.numerator * st) // fr.denominator if uoc == oc else 0) - st)
        return min(opts)

    total_open = sum(s for _, s, _ in open_legs)

    # Known-only floor (even when unbounded, tells operator at least how much open risk exists)
    known_worst_delta = 0
    if open_legs and all_outcomes:
        known_worst_delta = min(
            sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
            - total_open
            for oc in all_outcomes
        )
    known_floor_loss = max(0, -known_worst_delta)

    if unbounded:
        return {
            "bounded": False,
            "locked_minor": locked_total,
            "worst_case_loss_minor": None,
            "normal_worst_loss_minor": None,
            "void_worst_loss_minor": None,
            "known_floor_loss_minor": known_floor_loss,
        }

    normal_worst_delta = None
    for oc in all_outcomes:
        gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
        unk_w = sum(_unk_worst_contrib(u, oc) for u in unknowns)
        delta = gross - total_open + unk_w
        normal_worst_delta = delta if normal_worst_delta is None else min(normal_worst_delta, delta)

    void_worst_delta = None
    # Single-leg void on any open accepted leg
    for k, (koc, ks, kfr) in enumerate(open_legs):
        for oc in all_outcomes:
            gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
            void_gross_k = (kfr.numerator * ks) // kfr.denominator if koc == oc else 0
            unk_w = sum(_unk_worst_contrib(u, oc) for u in unknowns)
            delta = gross - void_gross_k + ks - total_open + unk_w
            void_worst_delta = delta if void_worst_delta is None else min(void_worst_delta, delta)
    # Single-leg void on any bounded unknown ticket (R17 452fcd5 parity)
    for u_idx in range(len(unknowns)):
        for oc in all_outcomes:
            gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
            unk_w = sum(_unk_worst_contrib(u, oc) for j, u in enumerate(unknowns) if j != u_idx)
            delta = gross - total_open + unk_w
            void_worst_delta = delta if void_worst_delta is None else min(void_worst_delta, delta)

    normal_loss = max(0, -(normal_worst_delta or 0))
    void_loss = max(0, -(void_worst_delta if void_worst_delta is not None else (normal_worst_delta or 0)))
    worst_loss = max(normal_loss, void_loss)
    return {
        "bounded": True,
        "locked_minor": locked_total,
        "worst_case_loss_minor": worst_loss,
        "normal_worst_loss_minor": normal_loss,
        "void_worst_loss_minor": void_loss,
        "known_floor_loss_minor": max(known_floor_loss, worst_loss),
    }


def _unlock_window_key(start_us: int | None, now_us: int) -> str:
    if start_us is None:
        return "unscheduled"
    delta_s = (start_us - now_us) / US
    if delta_s <= 0:
        return "overdue_or_live"
    if delta_s <= 2 * 3600:
        return "within_2h"
    if delta_s <= 24 * 3600:
        return "within_24h"
    if delta_s <= 72 * 3600:
        return "within_72h"
    return "later"


def _match_identity(op_id: str, snap: dict, op_tickets: list[dict]) -> tuple[str, str, str | None, int | None]:
    sport = snap.get("sport")
    home = snap.get("home")
    away = snap.get("away")
    start_us = _start_to_us(snap.get("start"))
    if start_us is None:
        for t in op_tickets:
            nat = t.get("native") if isinstance(t.get("native"), dict) else {}
            st = _start_to_us(nat.get("native_start") or nat.get("start_at") or nat.get("start"))
            if st is not None:
                start_us = st
                break
    if snap.get("event_id"):
        key = f"event:{snap['event_id']}"
    elif snap.get("canonical_id"):
        key = f"canon:{snap['canonical_id']}"
    elif sport and home and away:
        key = f"match:{sport}:{home}:{away}:{start_us or 0}"
    else:
        key = f"op:{op_id}"
    label = snap.get("label")
    if not label and home and away:
        label = f"{home} – {away}"
    if not label:
        for t in op_tickets:
            nat = t.get("native") if isinstance(t.get("native"), dict) else {}
            if nat.get("event_name"):
                label = str(nat["event_name"])
                break
    return key, str(label or op_id), (str(sport) if sport else None), start_us


def _classify_cashflow(ev: dict, en: dict) -> tuple[str | None, int]:
    """Return (cashflow_bucket, signed_cash_delta) if entry is an external cashflow."""
    ek = ev.get("kind")
    nk = en.get("kind")
    data = ev.get("data") or {}
    dk = data.get("kind")
    cash = int(en.get("cash") or 0)
    if ek == "legacy_opening" or nk == "legacy_opening" or (ek == "cash" and dk == "opening"):
        return "opening", cash
    if ek == "transfer" or nk == "transfer" or (ek == "cash" and dk == "transfer"):
        return "transfer", cash
    if ek == "cash" and dk == "deposit":
        return "deposit", cash
    if ek == "cash" and dk == "withdrawal":
        return "withdrawal", cash
    if ek == "adjust" or nk == "adjust":
        return "adjust", cash
    return None, 0


def bankroll_panel(db, filters: dict | None = None, now_us: int | None = None) -> dict:
    """Compute Bankroll & True Drawdown Control Panel (Idea #8)."""
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise _invalid("Neplatné filtre")
    _check_filters(filters, _BANKROLL_FILTERS)
    if filters.get("currency") is not None and not isinstance(filters["currency"], str):
        raise _invalid("Neplatný filter currency")
    if now_us is None:
        last = _last_seq(db)
        now_us = (
            db.execute("SELECT recorded_us FROM events ORDER BY seq DESC LIMIT 1").fetchone()[0]
            if last
            else 0
        )
    now_us = int(now_us)
    pin = _pin_seq(db, filters, now_us)
    frm = _parse_when(filters["from"]) if filters.get("from") is not None else None
    to = _parse_when(filters["to"]) if filters.get("to") is not None else None
    if frm is not None and to is not None and to < frm:
        raise _invalid("Rozsah bankroll výkazu je obrátený")

    acc_filter = {"currency": filters["currency"]} if filters.get("currency") else {}
    scoped = _scoped_accounts(db, acc_filter)
    acc_by_id = {a["id"]: a for a in scoped}
    scoped_ids = set(acc_by_id)

    events, by_seq = _active_events(db, pin)

    # Chronological event stream per (currency, scale)
    events_by_cur: dict[tuple[str, int], list[tuple[int, int, dict, list[dict]]]] = defaultdict(list)
    acc_totals: dict[str, dict[str, int]] = {
        aid: {"cash": 0, "held": 0, "open_cost": 0, "pnl": 0, "reopen_debits": 0}
        for aid in scoped_ids
    }
    for ev in events:
        seq_entries = by_seq.get(ev["seq"], [])
        grouped: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for en in seq_entries:
            aid = en["account"]
            if aid not in scoped_ids:
                continue
            acc = acc_by_id[aid]
            tkey = (acc["currency"], acc["scale"])
            grouped[tkey].append(en)
            at = acc_totals[aid]
            at["cash"] += en["cash"]
            at["held"] += en["held"]
            at["open_cost"] += en["open_cost"]
            at["pnl"] += en["pnl"]
            if en["kind"] == "reopen_debit":
                at["reopen_debits"] += -en["cash"]
        for tkey, ens in grouped.items():
            events_by_cur[tkey].append((ev["effective_us"], ev["seq"], ev, ens))

    for tkey in events_by_cur:
        events_by_cur[tkey].sort(key=lambda x: (x[0], x[1]))

    # Live account overview (for remaining loss budgets & profit-limit / gubbing risk)
    live_accounts = _accounts_view(db, now_us)
    live_by_id = {a["id"]: a for a in live_accounts if a["id"] in scoped_ids}

    # Pinned open operations for worst-case exposure, match concentration & unlock schedule
    st, _ = _ticket_state(db, pin)
    ops_raw = {r["id"]: dict(r) for r in db.execute("SELECT * FROM operations")}
    tickets_by_op: dict[str, list[dict]] = defaultdict(list)
    all_ticket_rows = [dict(r) for r in db.execute("SELECT * FROM tickets ORDER BY op, ordinal, id")]
    last_seq_now = _last_seq(db)
    for trow in all_ticket_rows:
        if trow["account"] not in scoped_ids:
            continue
        if pin < last_seq_now and trow["id"] not in st:
            continue
        item = _ticket_item(db, trow, st, by_seq, pin)
        # Attach observed_minor/odds for pinned unknown tickets (mirrors bettracker_views)
        if item.get("submission") == "unknown":
            unk_evs = st.get(trow["id"], {}).get("unknowns") or []
            if unk_evs:
                obs = (unk_evs[-1].get("data") or {}).get("observed") or {}
                if isinstance(obs, dict):
                    item["observed_minor"] = obs.get("accepted_minor")
                    item["observed_odds"] = obs.get("accepted_odds")
        item["currency"] = acc_by_id[trow["account"]]["currency"]
        item["scale"] = acc_by_id[trow["account"]]["scale"]
        item["book"] = acc_by_id[trow["account"]]["book"]
        tickets_by_op[trow["op"]].append(item)

    # Exposure & concentration across open operations per currency
    exp_by_cur: dict[tuple[str, int], dict] = {}
    match_agg: dict[tuple[str, str, int], dict] = {}
    unlock_agg: dict[tuple[str, str, int], dict] = {}

    for op_id, op_tickets in tickets_by_op.items():
        # Group tickets inside an operation by (currency, scale) so currencies never mix
        by_cur_tks: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for t in op_tickets:
            by_cur_tks[(t["currency"], t["scale"])].append(t)
        op_row = ops_raw.get(op_id) or {}
        snap = _load(op_row.get("snapshot")) or {}
        outcomes = (
            [leg["outcome"] for leg in snap["legs"] if isinstance(leg, dict) and leg.get("outcome")]
            if op_row.get("origin") == "scanner" and isinstance(snap.get("legs"), list)
            else None
        )
        mkey, mlabel, msport, mstart = _match_identity(op_id, snap, op_tickets)

        for tkey, ctks in by_cur_tks.items():
            has_open = any(
                (t.get("open_minor") or 0) > 0
                or (t.get("pending_cost_minor") or 0) > 0
                or (t.get("hold_minor") or 0) > 0
                or t.get("submission") in ("unknown", "legacy_unverified", "intent_recorded", "attempted")
                for t in ctks
            )
            if not has_open:
                continue
            exp = op_worst_case_exposure(ctks, outcomes)
            cur_exp = exp_by_cur.setdefault(
                tkey,
                {
                    "bounded": True,
                    "worst_case_loss_minor": 0,
                    "normal_worst_loss_minor": 0,
                    "void_worst_loss_minor": 0,
                    "known_floor_loss_minor": 0,
                },
            )
            if not exp["bounded"]:
                cur_exp["bounded"] = False
            else:
                cur_exp["worst_case_loss_minor"] += exp["worst_case_loss_minor"]
                cur_exp["normal_worst_loss_minor"] += exp["normal_worst_loss_minor"]
                cur_exp["void_worst_loss_minor"] += exp["void_worst_loss_minor"]
            cur_exp["known_floor_loss_minor"] += exp["known_floor_loss_minor"]

            # Match concentration
            if exp["locked_minor"] > 0 or not exp["bounded"] or (exp["worst_case_loss_minor"] or 0) > 0:
                mk = (mkey, tkey[0], tkey[1])
                ma = match_agg.get(mk)
                if ma is None:
                    ma = {
                        "match_key": mkey,
                        "label": mlabel,
                        "sport": msport,
                        "start_us": mstart,
                        "currency": tkey[0],
                        "scale": tkey[1],
                        "locked_minor": 0,
                        "worst_case_loss_minor": 0,
                        "bounded": True,
                        "op_ids": [],
                    }
                    match_agg[mk] = ma
                ma["locked_minor"] += exp["locked_minor"]
                if not exp["bounded"]:
                    ma["bounded"] = False
                else:
                    ma["worst_case_loss_minor"] += exp["worst_case_loss_minor"]
                if op_id not in ma["op_ids"]:
                    ma["op_ids"].append(op_id)

            # Unlock schedule (per locked ticket)
            for t in ctks:
                t_locked = (t.get("open_minor") or 0) + (t.get("pending_cost_minor") or 0) + (t.get("hold_minor") or 0)
                if t_locked <= 0:
                    continue
                nat = t.get("native") if isinstance(t.get("native"), dict) else {}
                t_start = _start_to_us(nat.get("native_start") or nat.get("start_at") or nat.get("start")) or mstart
                wkey = _unlock_window_key(t_start, now_us)
                uk = (wkey, tkey[0], tkey[1])
                ua = unlock_agg.get(uk)
                if ua is None:
                    ua = {
                        "window": wkey,
                        "label": dict(_UNLOCK_WINDOWS)[wkey],
                        "currency": tkey[0],
                        "scale": tkey[1],
                        "locked_minor": 0,
                        "ticket_count": 0,
                        "op_ids": [],
                        "earliest_start_us": t_start,
                    }
                    unlock_agg[uk] = ua
                ua["locked_minor"] += t_locked
                ua["ticket_count"] += 1
                if op_id not in ua["op_ids"]:
                    ua["op_ids"].append(op_id)
                if t_start is not None and (
                    ua["earliest_start_us"] is None or t_start < ua["earliest_start_us"]
                ):
                    ua["earliest_start_us"] = t_start

    # Build per-currency bankroll & drawdown metrics
    currency_keys = sorted({(a["currency"], a["scale"]) for a in scoped})
    by_currency = []
    capital_by_cur: dict[tuple[str, int], int] = {}

    for tkey in currency_keys:
        cur, scale = tkey
        stream = events_by_cur.get(tkey, [])

        cash = held = open_cost = 0
        opening_m = deposits_m = withdrawals_m = transfers_m = adjustments_m = 0
        realized_pnl = reopen_debits = 0

        # Windowed drawdown state
        win_started = frm is None
        win_base_equity = 0
        betting_equity = 0
        peak_equity = 0
        peak_us = None
        peak_cap_ref = 0
        max_dd = 0
        max_dd_bps: int | None = 0
        max_dd_peak_us = None
        max_dd_trough_us = None
        equity_curve = []

        for eff_us, seq, ev, ens in stream:
            ev_cash = ev_held = ev_open = ev_pnl = ev_reopen = 0
            ev_open_cf = ev_dep_cf = ev_wd_cf = ev_tr_cf = ev_adj_cf = 0
            for en in ens:
                ev_cash += en["cash"]
                ev_held += en["held"]
                ev_open += en["open_cost"]
                ev_pnl += en["pnl"]
                if en["kind"] == "reopen_debit":
                    ev_reopen += -en["cash"]
                cf_kind, cf_delta = _classify_cashflow(ev, en)
                if cf_kind == "opening":
                    ev_open_cf += cf_delta
                elif cf_kind == "deposit":
                    ev_dep_cf += cf_delta
                elif cf_kind == "withdrawal":
                    ev_wd_cf += -cf_delta
                elif cf_kind == "transfer":
                    ev_tr_cf += cf_delta
                elif cf_kind == "adjust":
                    ev_adj_cf += cf_delta

            if not win_started and frm is not None and eff_us >= frm:
                win_started = True
                win_base_equity = realized_pnl - reopen_debits
                betting_equity = 0
                peak_equity = 0
                peak_us = None
                peak_cap_ref = max(0, cash + open_cost)

            cash += ev_cash
            held += ev_held
            open_cost += ev_open
            opening_m += ev_open_cf
            deposits_m += ev_dep_cf
            withdrawals_m += ev_wd_cf
            transfers_m += ev_tr_cf
            adjustments_m += ev_adj_cf
            realized_pnl += ev_pnl
            reopen_debits += ev_reopen

            in_window = (frm is None or eff_us >= frm) and (to is None or eff_us < to)
            if not in_window:
                continue

            running_capital = cash + open_cost
            betting_delta = ev_pnl - ev_reopen
            if betting_delta == 0:
                # External cashflow (deposit/withdrawal/transfer/adjust) or hold/accept:
                # NEVER alters betting_equity or creates drawdown!
                if betting_equity == peak_equity and running_capital > 0:
                    peak_cap_ref = running_capital
                continue

            betting_equity = (realized_pnl - reopen_debits) - win_base_equity
            if betting_equity >= peak_equity:
                peak_equity = betting_equity
                peak_us = eff_us
                if running_capital > 0:
                    peak_cap_ref = running_capital
            dd = max(0, peak_equity - betting_equity)
            dd_bps = _drawdown_bps(dd, peak_cap_ref, peak_equity)
            if dd > max_dd:
                max_dd = dd
                max_dd_bps = dd_bps
                max_dd_peak_us = peak_us
                max_dd_trough_us = eff_us
            equity_curve.append({
                "at_us": eff_us,
                "seq": seq,
                "betting_equity_minor": betting_equity,
                "drawdown_minor": dd,
                "drawdown_bps": dd_bps,
            })

        if frm is not None and not win_started:
            betting_equity = 0
            peak_equity = 0
            peak_cap_ref = max(0, cash + open_cost)
        current_dd = max(0, peak_equity - betting_equity)
        current_dd_bps = _drawdown_bps(current_dd, peak_cap_ref, peak_equity)
        capital = cash + open_cost
        capital_by_cur[tkey] = capital
        net_cashflows = opening_m + deposits_m - withdrawals_m + transfers_m + adjustments_m

        # Remaining loss budget across active accounts of this currency
        rem_day = 0
        rem_week = 0
        has_budget_rule = False
        for aid, acc in acc_by_id.items():
            if (acc["currency"], acc["scale"]) != tkey:
                continue
            la = live_by_id.get(aid)
            if not la or not la.get("rules") or la.get("status") == "closed":
                continue
            has_budget_rule = True
            for lim in la.get("limits") or []:
                if lim["field"] == "budget_day":
                    rem_day += int(lim["remaining"])
                elif lim["field"] == "budget_week":
                    rem_week += int(lim["remaining"])

        cur_exp = exp_by_cur.get(tkey) or {
            "bounded": True,
            "worst_case_loss_minor": 0,
            "normal_worst_loss_minor": 0,
            "void_worst_loss_minor": 0,
            "known_floor_loss_minor": 0,
        }
        exp_bounded = bool(cur_exp["bounded"])

        by_currency.append({
            "currency": cur,
            "scale": scale,
            "cash_minor": cash,
            "held_minor": held,
            "open_cost_minor": open_cost,
            "available_minor": cash - held,
            "locked_open_bets_minor": open_cost + held,
            "capital_minor": capital,
            "worst_case_open_exposure_minor": (
                cur_exp["worst_case_loss_minor"] if exp_bounded else None
            ),
            "normal_worst_case_exposure_minor": (
                cur_exp["normal_worst_loss_minor"] if exp_bounded else None
            ),
            "void_worst_case_exposure_minor": (
                cur_exp["void_worst_loss_minor"] if exp_bounded else None
            ),
            "known_open_exposure_floor_minor": cur_exp["known_floor_loss_minor"],
            "exposure_bounded": exp_bounded,
            "net_cashflows_minor": net_cashflows,
            "opening_minor": opening_m,
            "deposits_minor": deposits_m,
            "withdrawals_minor": withdrawals_m,
            "transfers_minor": transfers_m,
            "adjustments_minor": adjustments_m,
            "realized_betting_pnl_minor": realized_pnl,
            "reopen_debits_minor": reopen_debits,
            "betting_equity_minor": betting_equity,
            "peak_betting_equity_minor": peak_equity,
            "current_drawdown_minor": current_dd,
            "current_drawdown_bps": current_dd_bps,
            "current_drawdown_pct": _bps_to_pct_str(current_dd_bps),
            "max_drawdown_minor": max_dd,
            "max_drawdown_bps": max_dd_bps,
            "max_drawdown_pct": _bps_to_pct_str(max_dd_bps),
            "max_drawdown_peak_us": max_dd_peak_us,
            "max_drawdown_trough_us": max_dd_trough_us,
            "remaining_loss_budget_day_minor": rem_day if has_budget_rule else None,
            "remaining_loss_budget_week_minor": rem_week if has_budget_rule else None,
            "equity_curve": equity_curve,
        })

    # Profit-limit / gubbing risk section (explicitly separated from loss & drawdown)
    profit_limit_risk = []
    for a in live_accounts:
        if a["id"] not in scoped_ids:
            continue
        h = a.get("health") or {}
        r = a.get("rules") or {}
        profit_limit_risk.append({
            "account": a["id"],
            "book": a["book"],
            "alias": a["alias"],
            "currency": a["currency"],
            "scale": a["scale"],
            "alert_kind": "profit_limit_risk",
            "semantic_label": PROFIT_LIMIT_SEMANTIC_LABEL,
            "profit_threshold_minor": r.get("profit_threshold") if r else None,
            "health_weeks": r.get("health_weeks") if r else None,
            "action": h.get("action"),
            "triggered": bool(h.get("triggered")),
            "needs_review": bool(h.get("needs_review")),
            "blocked": bool(h.get("blocked")),
            "weeks": h.get("weeks") or [],
            "month": h.get("month"),
        })

    # Per-bookmaker concentration
    bk_agg: dict[tuple[str, str, int], dict] = {}
    for aid, acc in acc_by_id.items():
        at = acc_totals[aid]
        bk_key = (acc["book"], acc["currency"], acc["scale"])
        row = bk_agg.setdefault(
            bk_key,
            {
                "book": acc["book"],
                "currency": acc["currency"],
                "scale": acc["scale"],
                "cash_minor": 0,
                "held_minor": 0,
                "open_cost_minor": 0,
                "capital_minor": 0,
                "locked_minor": 0,
                "available_minor": 0,
            },
        )
        row["cash_minor"] += at["cash"]
        row["held_minor"] += at["held"]
        row["open_cost_minor"] += at["open_cost"]
        row["capital_minor"] += at["cash"] + at["open_cost"]
        row["locked_minor"] += at["open_cost"] + at["held"]
        row["available_minor"] += at["cash"] - at["held"]

    bookmaker_concentration = []
    for bk_key in sorted(bk_agg):
        row = bk_agg[bk_key]
        tkey = (row["currency"], row["scale"])
        tot_cap = capital_by_cur.get(tkey, 0)
        row["share_bps"] = _bps(max(0, row["capital_minor"]), tot_cap) if tot_cap > 0 else 0
        bookmaker_concentration.append(row)
    bookmaker_concentration.sort(key=lambda r: (-r["capital_minor"], r["book"]))

    # Match concentration with share_bps against currency capital
    match_concentration = []
    for ma in match_agg.values():
        tkey = (ma["currency"], ma["scale"])
        tot_cap = capital_by_cur.get(tkey, 0)
        ma["share_bps"] = _bps(ma["locked_minor"], tot_cap) if tot_cap > 0 else None
        if not ma["bounded"]:
            ma["worst_case_loss_minor"] = None
        match_concentration.append(ma)
    match_concentration.sort(key=lambda m: (-m["locked_minor"], m["match_key"]))

    # Expected capital unlock schedule in canonical window order
    order_idx = {w: i for i, (w, _) in enumerate(_UNLOCK_WINDOWS)}
    unlock_schedule = sorted(
        unlock_agg.values(),
        key=lambda u: (u["currency"], order_idx.get(u["window"], 99)),
    )

    return {
        "as_of_us": now_us,
        "as_of_seq": pin,
        "timezone": "Europe/Bratislava",
        "by_currency": by_currency,
        "profit_limit_risk": profit_limit_risk,
        "bookmaker_concentration": bookmaker_concentration,
        "match_concentration": match_concentration,
        "unlock_schedule": unlock_schedule,
    }
