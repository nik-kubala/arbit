"""Prematch 'current opportunities' snapshot from the Scanner's final state.

Input is the *projected* Scanner prematch state (never the raw file):
``{"updated": float, "surebets_count": int, "surebets": [row, ...]}`` where a
row is ``surebet.main._sb_dict`` output (352fcb0) and each leg additionally
carries ``publication.native_fields`` -- ``source``, ``fixture`` (native
fixture/quote ref), ``market_id``, ``selection_id``, ``trace``
(``"source|market_id|selection_id"``) and ``expires``. Rows must already
carry the Scanner-confirmed verdict (``klass == "confirmed"``,
``settlement == "verified"``, ``identity_verified is True``); this module
re-checks those publisher clocks at ``now`` but mints no confirmation --
the output preserves the Scanner verdict as of publication. A stale row is
omitted; a malformed snapshot or one with no remaining fresh rows cannot
prove that the last scan found zero opportunities.

Explicit limits mirror the Scanner prematch publication policy defaults
(``surebet/ingestion/freshness.PrematchFreshnessPolicy``; a bookmakers.json
``defaults.freshness`` override in production would change these):
publication freshness 30 s per leg, 15 s when ``profit >= 10`` %, clocks at
most 5 s ahead, and the state itself at most 30 s old. Per-row ``expires_at``
is the minimum of the publisher deadlines visible in the projection:
``identity_valid_until`` (Scanner-computed, preserved not inferred), event
start, each leg's native ``expires`` and each leg's publication deadline
``leg.updated + limit``.
"""
from __future__ import annotations

import copy
import math
from datetime import datetime


from ...arbitrage import allocation_presentation
SOURCE = "scanner.prematch"

CLOCK_AHEAD_SEC = 5.0            # ingestion.contract.CLOCK_AHEAD_SEC
PUBLISH_MAX_AGE_SEC = 30.0       # PrematchFreshnessPolicy.publish_max_age_sec
HIGH_PROFIT_PUBLISH_MAX_AGE_SEC = 15.0
HIGH_PROFIT_THRESHOLD_PCT = 10.0
MAX_STATE_AGE_SEC = PUBLISH_MAX_AGE_SEC

_MIN_LEGS = 2                    # publication.validate: native proof spans >= 2 members


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _unavailable(reason: str, as_of=None) -> dict:
    return {"source": SOURCE, "state": "unavailable", "reason": reason,
            "as_of": as_of, "expires_at": None, "opportunities": []}


def _publish_limit(profit: float) -> float:
    return HIGH_PROFIT_PUBLISH_MAX_AGE_SEC if profit >= HIGH_PROFIT_THRESHOLD_PCT else PUBLISH_MAX_AGE_SEC


def _start_ts(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    if dt.utcoffset() is None or not math.isfinite(dt.timestamp()):
        return None
    return dt.timestamp()


def _payout_basis(row) -> str | None:
    """Engine proof for the payout optimizer, ledger semantics (bettracker_store._adjusted_calc).

    Only an explicit non-empty ``canonical_market`` plus the engine verdict
    ``market_outcomes`` counts; the display ``market`` label never proves it.
    Returns None when unproven (the browser optimizer must stay fail-closed).
    """
    market = row.get("canonical_market")
    legs = row.get("legs")
    if not isinstance(market, str) or not market.strip() or not isinstance(legs, list):
        return None
    try:
        alloc = allocation_presentation(
            legs, total_stake=None, market=market, sport=row.get("sport"),
            settlement=row.get("settlement"), klass=row.get("klass"))
    except Exception:
        return None
    return alloc.get("payout_basis") if alloc.get("valid") and alloc.get("payout_basis") == "market_outcomes" else None


def _row_deadline(row, updated: float, now: float) -> tuple[float | None, str | None]:
    """Validate one projected row at ``now``; return (expires_at, None) or (None, reason)."""
    if not isinstance(row, dict):
        return None, "invalid_row"
    if row.get("live") is not False:
        return None, "live_row"
    # Scanner-final (surebets, never provisional) verdicts -- strict, no defaults.
    if row.get("klass") != "confirmed" or row.get("settlement") != "verified" \
            or row.get("identity_verified") is not True:
        return None, "unverified_row"
    profit = row.get("profit")
    if not _num(profit) or profit <= 0:
        return None, "invalid_row"
    kickoff = _start_ts(row.get("start"))
    if kickoff is None:
        return None, "invalid_row"
    deadlines = [kickoff]
    until = row.get("identity_valid_until")
    if not _num(until):
        return None, "invalid_row"
    deadlines.append(float(until))
    legs = row.get("legs")
    if not isinstance(legs, list) or len(legs) < _MIN_LEGS:
        return None, "invalid_row"
    limit = _publish_limit(float(profit))
    seen_native = set()
    for leg in legs:
        if not isinstance(leg, dict):
            return None, "invalid_leg"
        price, stake, leg_updated = leg.get("price"), leg.get("stake"), leg.get("updated")
        if not _num(price) or price <= 1 or not _num(stake) or stake <= 0 or not _num(leg_updated):
            return None, "invalid_leg"
        if not isinstance(leg.get("bookmaker"), str) or not leg["bookmaker"]:
            return None, "invalid_leg"
        if leg.get("outcome") is None or leg.get("outcome") == "":
            return None, "invalid_leg"
        native = (leg.get("source"), leg.get("fixture"), leg.get("market_id"), leg.get("selection_id"))
        if any(not isinstance(v, str) or not v for v in native):
            return None, "missing_native"
        if leg.get("trace") != f"{native[0]}|{native[2]}|{native[3]}":
            return None, "native_mismatch"
        if native in seen_native:
            return None, "duplicate_leg"
        seen_native.add(native)
        leg_updated = float(leg_updated)
        if leg_updated > now + CLOCK_AHEAD_SEC or leg_updated > updated + CLOCK_AHEAD_SEC:
            return None, "clock_ahead_leg"
        if now - leg_updated > limit:
            return None, "stale_leg"
        deadlines.append(leg_updated + limit)
        expires = leg.get("expires")
        if not _num(expires):
            return None, "invalid_leg"
        deadlines.append(float(expires))
    deadline = min(deadlines)
    if deadline <= now:
        return None, "row_expired"
    return deadline, None


# A well-formed but aged row is dropped (not fatal); malformed input is fatal.
DROPPABLE = {"row_expired", "stale_leg"}


def snapshot(data, now) -> dict:
    """Projected Scanner prematch state -> current-opportunities snapshot.

    Returns exactly ``{source, state, reason, as_of, expires_at,
    opportunities}``. ``as_of`` is the Scanner ``updated`` clock (never
    ``now``). The envelope ``expires_at`` is always
    ``updated + MAX_STATE_AGE_SEC`` for ``available``/``empty`` -- independent
    of the earliest row. Row ``expires_at`` keeps its own publisher deadline
    capped by the envelope deadline (ledger final gate: row expiry is
    re-checked after allocation, inside the transaction, and the envelope
    deadline must be visible on the row by then). A well-formed but aged
    row is dropped from the list (``ok_stale_dropped:N``); malformed input
    fails the whole snapshot closed. Unavailable stays distinct from empty.
    """
    if not _num(now):
        return _unavailable("invalid_now")
    now = float(now)
    if not isinstance(data, dict):
        return _unavailable("missing_input")
    updated = data.get("updated")
    if not _num(updated):
        return _unavailable("invalid_updated")
    updated = float(updated)
    if updated > now + CLOCK_AHEAD_SEC:
        return _unavailable("clock_ahead", updated)
    count, rows = data.get("surebets_count"), data.get("surebets")
    if type(count) is int and count > 200 and isinstance(rows, list) and len(rows) == 200:
        return _unavailable("scanner_snapshot_truncated", updated)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0 \
            or not isinstance(rows, list) or count != len(rows):
        return _unavailable("count_mismatch", updated)
    if now >= updated + MAX_STATE_AGE_SEC:
        return _unavailable("stale_state", updated)
    if count == 0:
        return {"source": SOURCE, "state": "empty", "reason": "no_opportunities",
                "count": 0, "as_of": updated, "expires_at": updated + MAX_STATE_AGE_SEC, "opportunities": []}
    opportunities, deadlines, dropped = [], [], 0
    for row in rows:
        deadline, why = _row_deadline(row, updated, now)
        if why is not None:
            if why in DROPPABLE:
                dropped += 1
                continue
            return _unavailable(why, updated)
        deadline = min(deadline, updated + MAX_STATE_AGE_SEC)  # row cap: ledger re-checks row expiry after allocation
        clean = copy.deepcopy(row)  # identity_verified preserved verbatim (strict True gate above)
        for leg in clean.get("legs") or []:
            leg.pop("slip", None)              # projection must not carry it; belt and braces
        clean["expires_at"] = deadline
        clean["payout_basis"] = _payout_basis(clean)
        opportunities.append(clean)
        deadlines.append(deadline)
    if not opportunities:
        # count > 0 but every well-formed row aged out: unavailable, never "empty".
        return _unavailable("all_rows_expired", updated)
    reason = "ok" if not dropped else f"ok_stale_dropped:{dropped}"
    return {"source": SOURCE, "state": "available", "reason": reason,
            "count": len(opportunities), "as_of": updated, "expires_at": updated + MAX_STATE_AGE_SEC, "opportunities": opportunities}
