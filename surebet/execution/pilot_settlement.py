"""Ordered, non-secret pilot evidence shared by dispatch, PLAN and the broker."""
from __future__ import annotations

import math
from collections.abc import Mapping
from copy import deepcopy
from fractions import Fraction

from ..settlement_profiles import EXCEPTION_CODES, exception_risk_codes
from . import settlement_gate
from .calculator import parse_price_fraction

_NATIVE = ("bookmaker", "fixture", "market_id", "selection_id", "outcome")
_SCOPE = ("period", "unit", "line")
_PLAN_FIELDS = {"sport", "competition", "market_id", "legs", "settlement_proof",
                "settlement_risk_codes", "settlement_tiers"}
_LEG_FIELDS = {*_NATIVE, *_SCOPE, "type_id", "rules_version", "stake_cents"}
_ALIASES = frozenset((*_SCOPE, "pair", "rules_versions", "market_types", "market_id", "sides",
                      "risk_codes", "exception_status", "pilot_plan"))
_LEG_ALIASES = (_ALIASES - {"market_id"}) | {"settlement_proof", "settlement_risk_codes", "settlement_tiers"}
_SEM_FIELDS = {"family", "way", "period", "scope", "unit", "line", "side", "parts"}
_V2 = "pilot_plan/v2"
_V2_FIELDS = _PLAN_FIELDS | {"schema", "identity_score", "identity_status", "identity_verified",
                             "identity_valid_until", "settlement", "settlement_completed", "settlement_status"}
_V2_LEG = {*_NATIVE, "type_id", "rules_version", "native_role", "native_orientation", "event_start_at", "semantics",
           "price", "stake_cents"}
_ADVISORY = {"settlement_proof_missing", "settlement_postponement_different",
             *(code for (_, state), code in EXCEPTION_CODES.items()
               if state in ("missing", "unverified"))}


def is_v2(plan):
    """Only a discriminator. Always verify the evidence with risks() before use."""
    return type(plan) is dict and type(plan.get("schema")) is str and plan["schema"] == _V2


def _identifier(value):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def _timestamp(value):
    return type(value) in (float, int) and 0 < value < math.inf and math.isfinite(value)


def _semantics(raw):
    """Reconstruct only the scanner's exact native contract, without supplying defaults."""
    from ..ingestion.contract import Semantics
    if (type(raw) is not dict or raw.keys() != _SEM_FIELDS or raw["parts"] not in ([], ())
            or type(raw["way"]) is not int or raw["family"] == "combo"):
        return None
    sem = Semantics(**raw)
    return None if sem.problems() else sem


def _covers(sport, market, legs):
    """Require two actual full wins covering the result space in scanner coordinates."""
    from .. import arbitrage, markets
    from ..ingestion.semantics import engine_market
    sides = [leg["outcome"] for leg in legs]
    if sides[0] == sides[1]:
        return False
    keys, sems = [], []
    for leg in legs:
        sem = _semantics(leg["semantics"])
        role = leg["native_role"]
        if sem is None or not sem.role_ok(role) or leg["native_orientation"] not in ("same", "swapped"):
            return False
        key, _ = engine_market(sport, sem)
        if not key:
            return False
        if leg["native_orientation"] == "swapped":
            role, key = markets.swapped_outcome(key, role), markets.swapped_key(key)
        if role != leg["outcome"] or key != arbitrage.leg_market(market, role):
            return False
        keys.append(key)
        sems.append(sem)
    if market.startswith("crossot_"):
        # engine_market already requires the overtime winner and regulation
        # double chance for the same sport. The draw + OT case can pay both.
        return sport == "icehockey" and any(
            market == "crossot_" + single and set(sides) == {single, double}
            for single, double in arbitrage.CROSS_OT)
    if market.startswith(("cross_", "dnb_")):
        expected = {"home": "X2", "away": "1X", "draw": "12"}
        side = market.partition("_")[2]
        return (sems[0].scope == sems[1].scope and side in expected
                and set(sides) == {side, expected[side]})
    if "~" not in market:
        needed = arbitrage.required_outcomes(market, {}, sport)
        return all(s.way == 2 for s in sems) and needed is not None and set(needed) == set(sides)
    if market.count("~") != 1 or ("=" in market and set(market.split("~")) !=
                                  {f"{k}={s}" for k, s in zip(keys, sides)}):
        return False
    dims = [arbitrage.axis_dim(sport, k) for k in keys]
    families = {markets.parse(k).family for k in keys}
    if dims[0] is None or dims[0] != dims[1] or families == {"dc"}:
        return False
    intervals = [arbitrage.leg_interval(k, s) for k, s in zip(keys, sides)]
    return None not in intervals and arbitrage.covers(intervals, count=dims[0][0] == "count")


def _v2_conflict(row):
    tiers = row.get("settlement_tiers")
    if tiers is None:
        tiers = {}
    if type(tiers) is not dict or tiers.keys() - {"completed", "postponement"}:
        return True
    completed = (None, "verified", "unverified", "unknown")
    return (any(value not in completed for value in (tiers.get("completed"), row.get("settlement"),
                                                     row.get("settlement_completed")))
            or any(value not in (*completed, "compatible") for value in
                   (row.get("settlement_status"), row.get("settlement_compatibility")))
            or any(value not in (*completed, "different") for value in
                   (tiers.get("postponement"), row.get("settlement_postponement"), row.get("postponement_tier")))
            or row.get("settlement_conflict", False) is not False
            or row.get("identity_conflict", False) is not False
            or any(row.get(k, False) is not False for k in ("operator_blocked", "identity_blocked", "is_live", "live"))
            or row.get("klass") in ("mismatch", "conflict", "revoked", "blocked", "rejected", "expired",
                                    "operator_blocked", "incompatible")
            or row.get("identity_status", "") not in
            ("verified", "unverified", "provisional", "diagnostic", "unknown", ""))


def event_conflict(event, plan):
    """Reject mixed snapshots before the journal projects away auxiliary fields."""
    header = {k: v for k, v in event.items() if k != "pilot_plan"}
    if (publication_conflict(header, pilot_v2=True)
            or any(k in header for k in ("settlement_proof", "settlement_risk_codes", "pilot"))
            or isinstance(header.get("revalidation"), Mapping) and "pilot" in header["revalidation"]
            or any(k in header and header[k] != plan.get(k) for k in _V2_FIELDS - {"schema", "legs", "market_id"})
            or "market" in header and header["market"] != plan.get("market_id")
            or "league" in header and header["league"] != plan.get("competition")):
        return True
    legs = header.get("legs")
    if not legs:
        return False
    native = plan.get("legs")
    return (len(legs) != 2 or type(native) is not list or len(native) != 2
            or any(type(leg) is not dict or any(k in row and row[k] != leg.get(k) for k in _NATIVE)
                   for row, leg in zip(legs, native)))


def _build_v2(opp, legs, stakes, event):
    if (opp.identity_conflict is not False or opp.settlement_conflict is not False
            or opp.is_live is not False or "pilot_plan" in event
            or len(legs) != 2 or len(stakes) != 2 or len(opp.legs) != 2
            or tuple(legs) not in (opp.legs, opp.legs[::-1])
            or any(l.sport != opp.sport or l.is_live is not False for l in legs)):
        return None
    native = []
    for leg, stake in zip(legs, stakes):
        price = parse_price_fraction(leg.price)
        if price is None or type(leg.semantics) is not dict:
            return None
        sem = dict(leg.semantics)
        if sem.get("parts") == ():
            sem["parts"] = []  # stable across PLAN and RPC JSON round trips
        native.append({**{k: getattr(leg, k) for k in _NATIVE}, "type_id": leg.type_id,
                       "native_orientation": leg.native_orientation,
                       "native_role": leg.native_role, "rules_version": leg.rules_version,
                       "semantics": sem, "event_start_at": leg.event_start_at, "price": str(price),
                       "stake_cents": stake})
    proof = opp.settlement_proof
    if proof is not None and tuple(legs) != opp.legs:
        original = settlement_gate.SettlementProof.from_wire(proof)
        ordered = (("pair", "bookmaker"), ("sides", "outcome"), ("market_types", "type_id"),
                   ("rules_versions", "rules_version"))
        if any(getattr(original, key) != tuple(getattr(l, field) for l in opp.legs) for key, field in ordered):
            return None
        proof = original.to_wire()
        for key, _ in ordered:
            proof[key].reverse()
    plan = dict(schema=_V2, sport=opp.sport, competition=opp.competition, market_id=opp.market,
                identity_score=opp.extra.get("identity_score"), identity_verified=opp.identity_verified,
                identity_status=opp.identity_status, identity_valid_until=opp.identity_valid_until,
                settlement=opp.settlement, settlement_completed=opp.settlement_completed,
                settlement_status=opp.settlement_status, settlement_proof=proof,
                settlement_risk_codes=opp.settlement_risk_codes, settlement_tiers=opp.settlement_tiers,
                legs=native)
    return None if event_conflict(event, plan) else deepcopy(plan)


def _quote_matches(plan, leg, quote):
    from .live_policy import axis
    sem = dict(quote.semantics)
    if "live_axis" in sem and sem.pop("live_axis") != axis(plan["market_id"], leg["semantics"]):
        return False
    if sem.get("parts") == ():
        sem["parts"] = []
    return (all(leg[k] == getattr(quote, k) for k in _NATIVE)
            and all(leg[k] == getattr(quote, k, leg[k]) for k in ("native_role", "native_orientation", "type_id", "rules_version"))
            and _timestamp(quote.event_start_at) and leg["event_start_at"] == quote.event_start_at
            and _semantics(sem) is not None and sem == leg["semantics"]
            and str(parse_price_fraction(quote.price)) == leg["price"])


def _v2_risks(plan, quotes, stakes):
    from .pilot_contracts import permits_leg
    if plan.keys() != _V2_FIELDS:
        return ("schema_invalid",)
    score, expiry = plan["identity_score"], plan["identity_valid_until"]
    if type(score) not in (int, float) or not 60 <= score <= 100:
        return ("identity_score_invalid",)
    if (type(plan["identity_verified"]) is not bool or expiry is not None and not _timestamp(expiry)
            or _v2_conflict(plan)):
        return ("pilot_evidence_conflict",)
    legs = plan["legs"]
    if (type(legs) is not list or len(legs) != 2 or not _identifier(plan["sport"])
            or not _identifier(plan["market_id"]) or type(plan["competition"]) is not str):
        return ("schema_invalid",)
    for i, leg in enumerate(legs):
        if (type(leg) is not dict or leg.keys() != _V2_LEG
                or not all(_identifier(leg[k]) for k in (*_NATIVE, "native_role", "price"))
                or leg["type_id"] != "" and not _identifier(leg["type_id"])
                or leg["rules_version"] is not None and not _identifier(leg["rules_version"])
                or not _timestamp(leg["event_start_at"]) or type(leg["stake_cents"]) is not int
                or leg["stake_cents"] <= 0 or not permits_leg(leg["bookmaker"], first=i == 0)):
            return ("schema_invalid",)
        numerator, _, denominator = leg["price"].partition("/")
        price = Fraction(int(numerator), int(denominator or "1"))
        if price <= 1 or str(price) != leg["price"]:
            return ("invalid_leg_price",)
    if abs(legs[0]["event_start_at"] - legs[1]["event_start_at"]) > 900:
        return ("event_start_mismatch",)
    if (legs[0]["bookmaker"] == legs[1]["bookmaker"]
            or not _covers(plan["sport"], plan["market_id"], legs)):
        return ("non_exhaustive_market_partition",)
    if quotes is not None and (len(quotes) != 2 or any(not _quote_matches(plan, l, q) for l, q in zip(legs, quotes))):
        return ("settlement_scope_mismatch",)
    if stakes is not None and (len(stakes) != 2 or any(type(s) is not int or s != leg["stake_cents"]
                                                        for leg, s in zip(legs, stakes))):
        return ("settlement_scope_mismatch",)
    published = plan["settlement_risk_codes"]
    if published is not None and type(published) is not list:
        return ("schema_invalid",)
    codes = list(settlement_gate.published_risks(published if published is not None else ()))
    if plan["settlement_proof"] is not None:
        # A supplied proof is evidence, never authority to alter the native scope.
        proof = settlement_gate.SettlementProof.from_wire(plan["settlement_proof"])
        if (any(getattr(proof, k) != plan[k] for k in ("sport", "competition", "market_id"))
                or any(getattr(proof, key) != tuple(l[k] for l in legs) for key, k in (
                    ("pair", "bookmaker"), ("sides", "outcome"), ("market_types", "type_id"),
                    ("rules_versions", "rules_version")))
                or any((proof.period, proof.unit, proof.line) !=
                       (s["period"], s["unit"], str(s["line"])) for s in (l["semantics"] for l in legs))):
            return ("settlement_scope_mismatch",)
        codes.extend(settlement_gate.published_risks(proof.risk_codes))
        codes.extend(exception_risk_codes(proof.exception_status))
    return tuple(dict.fromkeys(code for code in codes if code not in _ADVISORY))


def warnings(plan):
    """Bounded informational codes for an already validated v2 plan."""
    codes = list(plan["settlement_risk_codes"] or ())
    proof = plan["settlement_proof"]
    if proof is None:
        codes.append("settlement_proof_missing")
    else:
        codes.extend(proof["risk_codes"])
        codes.extend(exception_risk_codes(proof["exception_status"]))
    tiers = plan["settlement_tiers"] or {}
    if tiers.get("completed") != "verified" or plan["settlement_completed"] != "verified":
        codes.append("settlement_completion_unverified")
    if tiers.get("postponement") != "verified":
        codes.append("settlement_postponement_different" if tiers.get("postponement") == "different"
                     else "settlement_postponement_unverified")
    return tuple(dict.fromkeys(c for c in codes if c in _ADVISORY))


def _native_scope(sem):
    """Only native two-way full-match totals; the journal serializes empty tuples as lists."""
    if (not isinstance(sem, Mapping) or sem.keys() - {"live_axis"} != _SEM_FIELDS
            or sem.get("live_axis", "score:total") != "score:total"
            or sem["family"] != "totals" or type(sem["way"]) is not int or sem["way"] != 2
            or sem["period"] != "match" or sem["scope"] != "regulation" or sem["unit"] != "goals"
            or sem["side"] is not None or sem["parts"] not in ((), [])
            or type(sem["line"]) is not float or sem["line"] != 2.5):
        return None
    return {"period": sem["period"], "unit": sem["unit"], "line": "2.5"}


def selection_scope(legs):
    # Dict equality alone equates way=2 and way=2.0, although only the integer is evidence.
    if not isinstance(legs, (list, tuple)) or not all(isinstance(leg, Mapping) for leg in legs):
        return None
    return tuple((_native_scope(leg.get("semantics")), {
        k: v for k, v in leg.items() if not isinstance(k, str) or k.startswith("settlement")
        or k in _LEG_ALIASES or k in _NATIVE
         or k in ("native_role", "native_orientation", "type_id", "rules_version", "semantics", "native_competition",
                 "league", "sport", "postponement_tier")}) for leg in legs)


def publication_scope(row):
    """Fields whose addition, removal or change revokes a queued pilot publication."""
    header = {k: v for k, v in row.items() if not isinstance(k, str) or k.startswith("settlement")
              or k in _ALIASES or k in ("postponement_tier", "market", "event", "competition", "sport",
                                         "operator_blocked", "klass", "identity_score", "identity_status",
                                         "identity_verified", "identity_valid_until", "identity_conflict",
                                         "identity_blocked", "identity_provisional")}
    if isinstance(row.get("match_confidence"), Mapping):
        header["match_confidence"] = {"score": row["match_confidence"].get("score")}
    return header, selection_scope(row["legs"])


def _leg_conflict(leg):
    return (not isinstance(leg, Mapping) or not _LEG_ALIASES.isdisjoint(leg)
            or "postponement_tier" in leg
            or any(not isinstance(k, str) or k.startswith("settlement") for k in leg))


def confirmation_conflict(leg, proof, *, pilot_v2=False):
    """A revalidation may omit market metadata but must never contradict the selection."""
    return (_leg_conflict(proof)
            or pilot_v2 is True and any(k in proof and proof[k] != leg.get(k) for k in (*_NATIVE, "native_role", "native_orientation"))
            or any(k in proof and proof[k] != leg.get(k) for k in (
                "type_id", "rules_version", "native_competition", "league", "sport", "semantics"))
            or ("semantics" in proof and (_semantics if pilot_v2 is True else _native_scope)(proof["semantics"]) is None))


def publication_conflict(row, *, pilot_v2=False):
    """Keep contradictory aliases visible even when the bridge normalizes a tier."""
    legs = row.get("legs", ())
    if (not _ALIASES.isdisjoint(row) or not isinstance(legs, (list, tuple))
            or any(_leg_conflict(leg) for leg in legs)):
        return True
    if pilot_v2 is True:
        return _v2_conflict(row)
    for key in ("settlement", "settlement_completed", "settlement_postponement", "postponement_tier"):
        if key in row and row[key] != "verified":
            return True
    for key in ("settlement_status", "settlement_compatibility"):
        if key in row and row[key] not in ("compatible", "verified"):
            return True
    if "settlement_verified" in row and row["settlement_verified"] is not True:
        return True
    if "settlement_tiers" in row and row["settlement_tiers"] != {
            "completed": "verified", "postponement": "verified"}:
        return True
    return any(row.get(k) not in (None, "") for k in ("settlement_warning", "settlement_warning_reason"))


def build_plan(opp, legs, stakes, *, pilot_v2=False):
    """Never infer native scope or either risk list from the offered proof."""
    event = opp.event if isinstance(opp.event, Mapping) else {}
    if pilot_v2 is True:
        try:
            return _build_v2(opp, legs, stakes, event)
        except (AttributeError, TypeError, ValueError, OverflowError, RecursionError):
            return None
    invalid = (opp.settlement_conflict is not False or publication_conflict(event)
                or any(k in event for k in ("settlement_proof", "settlement_risk_codes"))
                or event.get("sport", opp.sport) != opp.sport
                or event.get("league", opp.competition) != opp.competition
                or event.get("competition", opp.competition) != opp.competition
                or event.get("market", opp.market) != opp.market
                or opp.settlement != "verified" or opp.settlement_completed != "verified"
                or opp.settlement_status not in ("compatible", "verified"))
    native = []
    for leg, stake in zip(legs, stakes, strict=True):
        scope = _native_scope(leg.semantics)
        if (leg.sport != opp.sport or leg.league != opp.competition
                or leg.native_role != leg.outcome or scope is None):
            invalid = True
        native.append({**{k: getattr(leg, k) for k in _NATIVE}, **(scope or {}),
                       "stake_cents": stake, "type_id": leg.type_id, "rules_version": leg.rules_version})
    try:
        return deepcopy(dict(sport=opp.sport, competition=opp.competition, market_id=opp.market,
                             legs=native, settlement_proof=opp.settlement_proof,
                             settlement_risk_codes=opp.settlement_risk_codes,
                             settlement_tiers=None if invalid else opp.settlement_tiers))
    except (TypeError, ValueError, RecursionError):
        return None


def risks(plan, *, quotes=None, stakes=None):
    if is_v2(plan):
        try:
            return _v2_risks(plan, quotes, stakes)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
            return ("schema_invalid",)
    if type(plan) is not dict:
        return ("settlement_proof_missing",)
    if plan.keys() != _PLAN_FIELDS or type(plan["settlement_proof"]) is not dict:
        return ("settlement_proof_missing",) if plan.get("settlement_proof") is None else ("schema_invalid",)
    legs = plan["legs"]
    if (type(legs) is not list or len(legs) != 2 or type(plan["settlement_risk_codes"]) is not list
            or any(type(leg) is not dict or leg.keys() != _LEG_FIELDS
                   or type(leg["stake_cents"]) is not int or leg["stake_cents"] <= 0
                   or any(type(leg[k]) is not str or not leg[k] or leg[k] != leg[k].strip()
                          or not leg[k].isprintable() for k in _LEG_FIELDS - {"stake_cents"}) for leg in legs)):
        return ("schema_invalid",)
    codes = list(settlement_gate.published_risks(plan["settlement_risk_codes"]))
    if publication_conflict({"settlement_tiers": plan["settlement_tiers"]}):
        codes.append("settlement_risk_unknown")
    if quotes is not None:
        for leg, quote in zip(legs, quotes, strict=True):
            if any(leg[k] != getattr(quote, k) for k in _NATIVE):
                codes.append("settlement_scope_mismatch")
            if _native_scope(quote.semantics) != {k: leg[k] for k in _SCOPE}:
                codes.append("settlement_scope_mismatch")
    if stakes is not None and tuple(l["stake_cents"] for l in legs) != tuple(stakes):
        codes.append("settlement_scope_mismatch")
    scope = policy_fields(plan)
    if any(legs[0][k] != legs[1][k] for k in _SCOPE):
        codes.append("settlement_scope_mismatch")
    codes.extend(settlement_gate.evaluate_settlement(plan["settlement_proof"], current=scope).risk_codes)
    return tuple(dict.fromkeys(codes))


def policy_fields(plan):
    """Project only a validated plan; current scope comes from the ordered legs."""
    if is_v2(plan):
        return {"pilot_plan": plan, "sport": plan["sport"]}
    legs = plan["legs"]
    return {**{k: plan[k] for k in _PLAN_FIELDS - {"legs"}}, **{k: legs[0][k] for k in _SCOPE},
            **{name: [leg[k] for leg in legs] for name, k in (
                ("pair", "bookmaker"), ("sides", "outcome"), ("market_types", "type_id"),
                ("rules_versions", "rules_version"))}}
