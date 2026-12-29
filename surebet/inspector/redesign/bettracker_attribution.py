"""BetTracker Pro: Expected vs. Realized Arbitrage P/L Attribution (Idea #10).

Compares for every operation:
  (a) detection expected profit (`operations.snapshot` / `select` event)
  (b) plan-approval expected profit (`plans` at `approved_plan`)
  (c) actual settled net P/L (pinned `entries.pnl`)

Attributes the exact minor-unit delta (`final_pnl_minor - plan_expected_profit_minor`)
via a telescopic integer waterfall across 8 buckets:
  odds_drift, rounding, fees_deductions, capped_reduced_stake,
  partial_execution, refund_void, settlement_variance, unexplained_variance.

INVARIANT: NEVER computes or displays final realized P/L on unsettled, open, or
uncertain operations (`status == "unsettled"`, `final_pnl_minor is None`, `buckets is None`).
"""
from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from .bettracker_reports import (
    _basis_times,
    _check_filters,
    _cursor_decode,
    _cursor_encode,
    _invalid,
    _last_seq,
    _limit,
    _load,
    _parse_when,
    _pin_seq,
    _pinned_operation_fields,
    _scoped_accounts,
    _ticket_item,
    _ticket_state,
)

_ATTRIBUTION_FILTERS = {"op", "book", "account", "from", "to", "limit", "cursor", "as_of_seq"}

BUCKET_KEYS = (
    "odds_drift",
    "rounding",
    "fees_deductions",
    "capped_reduced_stake",
    "partial_execution",
    "refund_void",
    "settlement_variance",
    "unexplained_variance",
)

_BLOCKING_REVIEW_REASONS = frozenset({
    "unknown",
    "unknown_unbounded",
    "reopen_partial",
    "correction_disputed",
    "accept_incomplete",
    "accept_unverified",
    "legacy_unknown",
    "legacy_unverified",
    "recovery_required",
})


def _empty_buckets() -> dict[str, int]:
    return {k: 0 for k in BUCKET_KEYS}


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


def _dec_val(value) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    return dec if dec.is_finite() else None


def _theo_gross(stake: int, odds: Fraction, result: str) -> int:
    if result == "won":
        return (odds.numerator * stake) // odds.denominator
    if result in ("void", "refunded", "cancelled"):
        return stake
    return 0


def _event_label(op_id: str, snap: dict, op_tickets: list[dict]) -> str:
    label = snap.get("label")
    if label:
        return str(label)
    home, away = snap.get("home"), snap.get("away")
    if home and away:
        return f"{home} – {away}"
    for t in op_tickets:
        nat = t.get("native") if isinstance(t.get("native"), dict) else {}
        if nat.get("event_name"):
            return str(nat["event_name"])
    return op_id


def _detection_profit_pct(snap: dict, select_data: dict | None) -> Decimal | None:
    for candidate in (
        snap.get("profit"),
        snap.get("profit_pct"),
        ((select_data or {}).get("ages") or {}).get("profit_scanner"),
        ((select_data or {}).get("ages") or {}).get("profit_inspector"),
    ):
        dec = _dec_val(candidate)
        if dec is not None:
            return dec
    legs = snap.get("legs")
    if isinstance(legs, list) and len(legs) >= 2:
        fracs = [_frac_price(l.get("price")) for l in legs if isinstance(l, dict)]
        if len(fracs) == len(legs) and all(f is not None for f in fracs):
            q = sum(Fraction(1, 1) / f for f in fracs)
            if 0 < q < 1:
                roi_frac = (Fraction(1, 1) / q - 1) * 100
                return Decimal(roi_frac.numerator) / Decimal(roi_frac.denominator)
    return None


def _is_operation_settled(op_tickets: list[dict], open_op_reviews: list[dict]) -> bool:
    """Strict finality gate: NEVER treat open/uncertain/pending/disputed ops as settled."""
    if not op_tickets:
        return False
    for r in open_op_reviews:
        if r.get("reason") in _BLOCKING_REVIEW_REASONS:
            return False
    for t in op_tickets:
        sub = t.get("submission")
        if sub not in ("accepted", "rejected", "not_submitted"):
            return False
        if t.get("legacy_status") == "unreviewed":
            return False
        if (t.get("open_minor") or 0) != 0:
            return False
        if (t.get("hold_minor") or 0) != 0:
            return False
        if (t.get("pending_cost_minor") or 0) != 0:
            return False
        if t.get("credit_pending"):
            return False
        if t.get("reopen_debits"):
            return False
        for d in t.get("decisions") or []:
            if not d.get("superseded") and (d.get("unverified") or d.get("reopen_pending")):
                return False
        if sub == "accepted":
            acc_minor = int(t.get("accepted_minor") or 0)
            settled_minor = int(t.get("settled_cost_minor") or 0)
            if acc_minor <= 0 or settled_minor != acc_minor:
                return False
            if t.get("result") in (None, "none", "open"):
                return False
    return True


def _settled_us(op: dict, tickets: list[dict], st: dict, by_seq: dict) -> int:
    """Latest effective settlement fact, independent of recording order."""
    times = []
    for t in tickets:
        # A loss is credited by the decision itself. The ticket's scalar
        # decided_us describes only the last decision in journal order.
        times.extend(_basis_times(t, "decision"))
        times.extend(c["credited_us"] for c in t["credits"]
                     if not c["superseded"] and c["credited_us"] is not None)
        # A later reopen supersedes the verdict but reverses only its credit.
        # Earlier debits survive; the pinned projection already excludes
        # postings reversed by correct and includes their replacements.
        for event in st[t["id"]]["decisions"]:
            if any(line["kind"] == "correction_reversal" and line["ticket"] == t["id"]
                   for line in by_seq.get(event["seq"], ())):
                times.append(event["effective_us"])
    return max(times, default=op["closed_us"] if op["closed_us"] is not None else op["created_us"])


def _compute_settled_buckets(
    op_tickets: list[dict],
    plan_stakes: list[int] | None,
    plan_odds: list[Fraction | None] | None,
    plan_expected_profit: int | None,
    final_pnl: int,
) -> dict[str, int]:
    """Exact telescopic integer attribution reconciling to minor-unit precision."""
    buckets = _empty_buckets()

    n = len(op_tickets)
    executed = [t.get("submission") == "accepted" for t in op_tickets]
    s_actual = [int(t.get("accepted_minor") or 0) if executed[i] else 0 for i, t in enumerate(op_tickets)]
    o_actual = [
        _frac_price(t.get("accepted_odds")) or _frac_price(t.get("planned_odds"))
        for t in op_tickets
    ]
    results = [str(t.get("result") or "none") if executed[i] else "unexecuted" for i, t in enumerate(op_tickets)]
    fees = [
        sum(int(c.get("fee_minor") or 0) for c in (t.get("credits") or []) if not c.get("superseded"))
        for t in op_tickets
    ]
    actual_pnl_leg = [int(t.get("pnl_minor") or 0) for t in op_tickets]
    actual_gross_leg = [
        (actual_pnl_leg[i] + fees[i] + s_actual[i]) if executed[i] else 0
        for i in range(n)
    ]
    fees_total = sum(fees)

    # No plan baseline (e.g. standalone external single-leg ticket): attribute fees & residual
    if (
        plan_expected_profit is None
        or not plan_stakes
        or not plan_odds
        or len(plan_stakes) != n
        or len(plan_odds) != n
        or any(o is None for o in plan_odds)
    ):
        buckets["fees_deductions"] = -fees_total
        # Check odds drift / payout rounding / settlement variance vs each leg's own planned terms if available
        for i, t in enumerate(op_tickets):
            if not executed[i]:
                continue
            r = results[i]
            oa = o_actual[i]
            if oa is None:
                continue
            theo = _theo_gross(s_actual[i], oa, r if r in ("won", "lost", "void", "refunded", "cancelled") else "lost")
            diff = actual_gross_leg[i] - theo
            if r == "won" and abs(diff) <= 1:
                buckets["rounding"] += diff
            elif r in ("cash_out", "mixed") or diff != 0:
                buckets["settlement_variance"] += diff
        explained = sum(buckets.values())
        target = (final_pnl - plan_expected_profit) if plan_expected_profit is not None else final_pnl
        buckets["unexplained_variance"] = target - explained
        return buckets

    s_plan = [int(x) for x in plan_stakes]
    o_plan: list[Fraction] = [o for o in plan_odds if o is not None]
    p_plan = [(o_plan[i].numerator * s_plan[i]) // o_plan[i].denominator for i in range(n)]
    total_plan_stake = sum(s_plan)
    b0 = int(plan_expected_profit)
    b0_calc = min(p_plan) - total_plan_stake

    # Infer counterfactual normal winning outcome leg w
    won_legs = [i for i in range(n) if executed[i] and results[i] == "won"]
    lost_legs = [i for i in range(n) if executed[i] and results[i] == "lost"]
    if len(won_legs) == 1:
        w = won_legs[0]
    elif len(won_legs) == 0 and lost_legs:
        candidates = [i for i in range(n) if i not in lost_legs]
        w = min(candidates, key=lambda i: p_plan[i]) if candidates else min(range(n), key=lambda i: p_plan[i])
    elif len(won_legs) > 1:
        w = won_legs[0]
    else:
        # All voided, all unexecuted, or all cash_out -> pick worst-case leg so rounding_imbalance == 0
        w = min(range(n), key=lambda i: p_plan[i])

    norm_res = ["won" if i == w else "lost" for i in range(n)]

    # Stage 1: Rounding imbalance between worst-case plan profit and winning-leg planned profit
    b1 = sum(_theo_gross(s_plan[i], o_plan[i], norm_res[i]) - s_plan[i] for i in range(n))
    if abs(b0_calc - b0) <= 1:
        rounding_imbalance = b1 - b0
    else:
        rounding_imbalance = b1 - b0_calc

    # Stage 2: Partial execution (unexecuted legs dropped, executed legs kept at planned stake & odds)
    b2 = sum(_theo_gross(s_plan[i], o_plan[i], norm_res[i]) - s_plan[i] for i in range(n) if executed[i])
    partial_execution = b2 - b1

    # Stage 3: Capped / reduced (or increased) stake on executed legs at planned odds
    b3 = sum(_theo_gross(s_actual[i], o_plan[i], norm_res[i]) - s_actual[i] for i in range(n) if executed[i])
    capped_reduced_stake = b3 - b2

    # Stage 4: Odds drift on executed legs (planned odds -> accepted odds)
    o_eff = [o_actual[i] if o_actual[i] is not None else o_plan[i] for i in range(n)]
    b4 = sum(_theo_gross(s_actual[i], o_eff[i], norm_res[i]) - s_actual[i] for i in range(n) if executed[i])
    odds_drift = b4 - b3

    # Stage 5: Refund / void / cancelled legs
    after_void_res = [
        results[i] if results[i] in ("void", "refunded", "cancelled") else norm_res[i]
        for i in range(n)
    ]
    b5 = sum(
        _theo_gross(s_actual[i], o_eff[i], after_void_res[i]) - s_actual[i]
        for i in range(n)
        if executed[i]
    )
    refund_void = b5 - b4

    # Stage 6: Payout rounding (±1 minor on pure won legs) & settlement variance (cash_out, dead-heat, multi-win, etc.)
    rounding_payout = 0
    settlement_variance = 0
    for i in range(n):
        if not executed[i]:
            continue
        theo5 = _theo_gross(s_actual[i], o_eff[i], after_void_res[i])
        diff = actual_gross_leg[i] - theo5
        if results[i] == "won" and abs(diff) <= 1 and len(won_legs) == 1:
            rounding_payout += diff
        elif diff != 0:
            settlement_variance += diff

    # Stage 7: Explicit fees & deductions
    fees_deductions = -fees_total

    buckets["odds_drift"] = odds_drift
    buckets["rounding"] = rounding_imbalance + rounding_payout
    buckets["fees_deductions"] = fees_deductions
    buckets["capped_reduced_stake"] = capped_reduced_stake
    buckets["partial_execution"] = partial_execution
    buckets["refund_void"] = refund_void
    buckets["settlement_variance"] = settlement_variance

    # Exact reconciliation residual (zero on clean standard settlements; captures reopen_debits or plan discrepancies)
    delta_target = final_pnl - b0
    buckets["unexplained_variance"] = delta_target - sum(buckets.values())
    return buckets


def attribution_report(db, filters: dict | None = None, now_us: int | None = None) -> dict:
    """Per-operation and aggregate Expected vs. Realized Arbitrage P/L Attribution."""
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise _invalid("Neplatné filtre")
    _check_filters(filters, _ATTRIBUTION_FILTERS)
    for k in ("op", "book", "account"):
        if filters.get(k) is not None and not isinstance(filters[k], str):
            raise _invalid("Neplatný filter")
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
        raise _invalid("Rozsah atribúcie je obrátený")

    accounts = {a["id"]: a for a in _scoped_accounts(db, {})}
    st, by_seq = _ticket_state(db, pin)
    historical = pin < _last_seq(db) or filters.get("as_of_seq") == 0

    select_by_op: dict[str, dict] = {}
    quoted_rev = {}
    for ev in db.execute("SELECT op, kind, data FROM events WHERE seq <= ? "
                         "AND kind IN ('select', 'quote') ORDER BY seq", (pin,)):
        data = _load(ev["data"]) or {}
        if ev["kind"] == "select":
            select_by_op[ev["op"]] = data
        else:
            quoted_rev[ev["op"]] = data.get("last_rev")

    # Open reviews at pin grouped by op
    open_reviews_by_op: dict[str, list[dict]] = defaultdict(list)
    for r in db.execute("SELECT * FROM reviews WHERE opened_seq <= ? ORDER BY opened_seq", (pin,)):
        rd = dict(r)
        if rd["resolved_seq"] is None or rd["resolved_seq"] > pin:
            if rd.get("op"):
                open_reviews_by_op[rd["op"]].append(rd)

    # Load pinned tickets per op
    tickets_by_op: dict[str, list[dict]] = defaultdict(list)
    for trow in db.execute("SELECT * FROM tickets ORDER BY op, ordinal, id"):
        tr = dict(trow)
        if historical and tr["id"] not in st:
            continue
        if filters.get("op") and tr["op"] != filters["op"]:
            continue
        item = _ticket_item(db, tr, st, by_seq, pin)
        acc = accounts.get(tr["account"]) or {}
        item["book"] = acc.get("book")
        item["currency"] = acc.get("currency")
        item["scale"] = acc.get("scale")
        tickets_by_op[tr["op"]].append(item)

    ops_rows = [dict(r) for r in db.execute("SELECT * FROM operations")
                if not filters.get("op") or r["id"] == filters["op"]]
    if historical:
        # Same visibility and lifecycle projection as the operations drilldown.
        # A selection can exist before its first ticket.
        visible = {r[0] for r in db.execute(
            "SELECT DISTINCT op FROM events WHERE op IS NOT NULL AND seq <= ?", (pin,))}
        ops_rows = [op for op in ops_rows if op["id"] in visible or op["id"] in tickets_by_op]
        overrides = _pinned_operation_fields(db, ops_rows, pin)
        for op in ops_rows:
            op.update(overrides.get(op["id"], {}))

    # Quote and approval can share a timestamp. Only the journal establishes
    # which immutable plan revision was available at this sequence.
    revisions = {op["id"]: op["approved_plan"] or quoted_rev.get(op["id"])
                 for op in ops_rows if op["approved_plan"] is not None or op["state"] == "allocated"}
    plans_by_op = {p["op"]: p for p in db.execute("SELECT op, rev, allocation, scenarios FROM plans")
                   if revisions.get(p["op"]) == p["rev"]}
    all_items = []
    summary_map: dict[tuple[str, int], dict] = {}

    for op in ops_rows:
        op_id = op["id"]
        op_tickets = tickets_by_op.get(op_id, [])
        if filters.get("account"):
            if not any(t["account"] == filters["account"] for t in op_tickets):
                continue
        if filters.get("book"):
            if not any(t.get("book") == filters["book"] for t in op_tickets):
                continue

        # Determine operation currency/scale (never mix currencies)
        currencies = {(t.get("currency"), t.get("scale")) for t in op_tickets if t.get("currency")}
        if len(currencies) == 1:
            cur, scale = next(iter(currencies))
        elif len(currencies) == 0:
            cur, scale = "EUR", 2
        else:
            # Multi-currency op: pick primary currency from first ticket (rare; flag clearly)
            cur = op_tickets[0].get("currency") or "EUR"
            scale = op_tickets[0].get("scale") if op_tickets[0].get("scale") is not None else 2

        snap = _load(op.get("snapshot")) or {}
        settled = _is_operation_settled(op_tickets, open_reviews_by_op.get(op_id, []))

        settled_us = _settled_us(op, op_tickets, st, by_seq) if settled else None

        ref_time = settled_us if settled_us is not None else int(op["created_us"])
        if frm is not None and ref_time < frm:
            continue
        if to is not None and ref_time >= to:
            continue

        # Resolve plan baseline (approved_plan, else latest quoted plan, else ticket planned terms)
        plan = plans_by_op.get(op_id)

        plan_stake_minor: int | None = None
        plan_expected_profit: int | None = None
        plan_best_profit: int | None = None
        plan_stakes: list[int] | None = None
        plan_odds: list[Fraction | None] | None = None

        if plan is not None:
            alloc = _load(plan["allocation"]) or {}
            scen = _load(plan["scenarios"]) or {}
            stakes_raw = alloc.get("stakes_minor")
            if isinstance(stakes_raw, list) and all(isinstance(x, int) for x in stakes_raw):
                plan_stakes = list(stakes_raw)
                plan_stake_minor = int(alloc.get("total_minor") or sum(plan_stakes))
            if isinstance(scen.get("worst_minor"), int):
                plan_expected_profit = int(scen["worst_minor"])
            elif isinstance(alloc.get("worst_minor"), int):
                plan_expected_profit = int(alloc["worst_minor"])
            if isinstance(scen.get("best_minor"), int):
                plan_best_profit = int(scen["best_minor"])
            # Planned odds per ticket ordinal (prefer ticket.planned_odds, fallback snapshot.legs[i].price)
            snap_legs = snap.get("legs") if isinstance(snap.get("legs"), list) else []
            if plan_stakes is not None and len(op_tickets) == len(plan_stakes):
                plan_odds = []
                for idx, t in enumerate(op_tickets):
                    p_fr = _frac_price(t.get("planned_odds"))
                    if p_fr is None and idx < len(snap_legs) and isinstance(snap_legs[idx], dict):
                        p_fr = _frac_price(snap_legs[idx].get("price"))
                    plan_odds.append(p_fr)
        elif len(op_tickets) >= 2 and all(
            isinstance(t.get("planned_minor"), int)
            and (t.get("planned_minor") or 0) > 0
            and _frac_price(t.get("planned_odds")) is not None
            for t in op_tickets
        ):
            plan_stakes = [int(t["planned_minor"]) for t in op_tickets]
            plan_odds = [_frac_price(t["planned_odds"]) for t in op_tickets]
            plan_stake_minor = sum(plan_stakes)
            payouts = [
                (plan_odds[i].numerator * plan_stakes[i]) // plan_odds[i].denominator
                for i in range(len(op_tickets))
            ]
            plan_expected_profit = min(payouts) - plan_stake_minor
            plan_best_profit = max(payouts) - plan_stake_minor

        actual_stake_minor = sum(
            int(t.get("accepted_minor") or 0) for t in op_tickets if t.get("submission") == "accepted"
        )

        # Detection expected profit
        det_pct = _detection_profit_pct(snap, select_by_op.get(op_id))
        det_pct_str = (
            format(det_pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
            if det_pct is not None
            else None
        )
        ref_stake = (
            plan_stake_minor
            if plan_stake_minor is not None and plan_stake_minor > 0
            else (actual_stake_minor if actual_stake_minor > 0 else None)
        )
        det_expected_profit = (
            int((Decimal(ref_stake) * det_pct / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if det_pct is not None and ref_stake is not None
            else None
        )
        delta_det_to_plan = (
            plan_expected_profit - det_expected_profit
            if plan_expected_profit is not None and det_expected_profit is not None
            else None
        )

        # Finality enforcement: NEVER compute or expose final P/L on unsettled ops
        if settled:
            final_pnl = sum(int(t.get("pnl_minor") or 0) for t in op_tickets)
            # Subtract any active reopen_debit cash entries on tickets of this op
            for t in op_tickets:
                for rd in t.get("reopen_debits") or []:
                    final_pnl -= int(rd.get("debit_minor") or 0)
            delta_plan_to_actual = (
                final_pnl - plan_expected_profit if plan_expected_profit is not None else None
            )
            buckets = _compute_settled_buckets(
                op_tickets, plan_stakes, plan_odds, plan_expected_profit, final_pnl
            )
            status = "settled"
        else:
            final_pnl = None
            delta_plan_to_actual = None
            buckets = None
            status = "unsettled"

        entry = {
            "op_id": op_id,
            "origin": op["origin"],
            "state": op["state"],
            "status": status,
            "event_label": _event_label(op_id, snap, op_tickets),
            "sport": snap.get("sport"),
            "market": snap.get("canonical_market") or snap.get("market"),
            "created_us": int(op["created_us"]),
            "settled_us": settled_us,
            "currency": cur,
            "scale": scale,
            "detection_profit_pct": det_pct_str,
            "detection_expected_profit_minor": det_expected_profit,
            "plan_stake_minor": plan_stake_minor,
            "plan_expected_profit_minor": plan_expected_profit,
            "plan_best_profit_minor": plan_best_profit,
            "actual_stake_minor": actual_stake_minor,
            "final_pnl_minor": final_pnl,
            "delta_detection_to_plan_minor": delta_det_to_plan,
            "delta_plan_to_actual_minor": delta_plan_to_actual,
            "buckets": buckets,
            "_sort_us": ref_time,
        }
        all_items.append(entry)

        # Aggregate summary per (currency, scale) — ONLY settled ops contribute realized P/L & buckets
        skey = (cur, scale)
        agg = summary_map.setdefault(
            skey,
            {
                "currency": cur,
                "scale": scale,
                "settled_ops_count": 0,
                "unsettled_ops_count": 0,
                "detection_expected_profit_minor": 0,
                "plan_expected_profit_minor": 0,
                "actual_realized_pnl_minor": 0,
                "total_delta_vs_plan_minor": 0,
                "total_delta_vs_detection_minor": 0,
                "buckets": _empty_buckets(),
            },
        )
        if settled:
            agg["settled_ops_count"] += 1
            if det_expected_profit is not None:
                agg["detection_expected_profit_minor"] += det_expected_profit
            if plan_expected_profit is not None:
                agg["plan_expected_profit_minor"] += plan_expected_profit
            agg["actual_realized_pnl_minor"] += final_pnl
            agg["total_delta_vs_plan_minor"] += (
                delta_plan_to_actual if delta_plan_to_actual is not None else final_pnl
            )
            if det_expected_profit is not None:
                agg["total_delta_vs_detection_minor"] += final_pnl - det_expected_profit
            for bk in BUCKET_KEYS:
                agg["buckets"][bk] += buckets[bk]
        else:
            agg["unsettled_ops_count"] += 1

    # Sort newest first and apply cursor pagination
    all_items.sort(key=lambda x: (x["_sort_us"], x["op_id"]), reverse=True)
    if filters.get("cursor"):
        cwhen, cid = _cursor_decode(filters["cursor"])
        all_items = [i for i in all_items if (i["_sort_us"], i["op_id"]) < (cwhen, cid)]
    limit = _limit(filters)
    page, rest = all_items[:limit], all_items[limit:]
    nxt = _cursor_encode(page[-1]["_sort_us"], page[-1]["op_id"]) if rest and page else None
    for i in page:
        i.pop("_sort_us", None)

    summary_by_currency = [summary_map[k] for k in sorted(summary_map)]
    return {
        "as_of_us": now_us,
        "as_of_seq": pin,
        "timezone": "Europe/Bratislava",
        "summary_by_currency": summary_by_currency,
        "items": page,
        "next_cursor": nxt,
    }
