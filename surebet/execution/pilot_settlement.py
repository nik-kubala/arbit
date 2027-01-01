"""Ordered, non-secret pilot evidence shared by dispatch, PLAN and the broker."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy

from . import settlement_gate

_NATIVE = ("bookmaker", "fixture", "market_id", "selection_id", "outcome")
_SCOPE = ("period", "unit", "line")
_PLAN_FIELDS = {"sport", "competition", "market_id", "legs", "settlement_proof",
                "settlement_risk_codes", "settlement_tiers"}
_LEG_FIELDS = {*_NATIVE, *_SCOPE, "type_id", "rules_version", "stake_cents"}
_ALIASES = frozenset((*_SCOPE, "pair", "rules_versions", "market_types", "market_id", "sides",
                      "risk_codes", "exception_status", "pilot_plan"))
_LEG_ALIASES = (_ALIASES - {"market_id"}) | {"settlement_proof", "settlement_risk_codes", "settlement_tiers"}
_SEM_FIELDS = {"family", "way", "period", "scope", "unit", "line", "side", "parts"}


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
        or k in ("native_role", "type_id", "rules_version", "semantics", "native_competition",
                 "league", "sport", "postponement_tier")}) for leg in legs)


def publication_scope(row):
    """Fields whose addition, removal or change revokes a queued pilot publication."""
    header = {k: v for k, v in row.items() if not isinstance(k, str) or k.startswith("settlement")
              or k in _ALIASES or k in ("postponement_tier", "market", "event", "competition", "sport")}
    return header, selection_scope(row["legs"])


def _leg_conflict(leg):
    return (not isinstance(leg, Mapping) or not _LEG_ALIASES.isdisjoint(leg)
            or "postponement_tier" in leg
            or any(not isinstance(k, str) or k.startswith("settlement") for k in leg))


def confirmation_conflict(leg, proof):
    """A revalidation may omit market metadata but must never contradict the selection."""
    return (_leg_conflict(proof)
            or any(k in proof and proof[k] != leg.get(k) for k in (
                "type_id", "rules_version", "native_competition", "league", "sport", "semantics"))
            or ("semantics" in proof and _native_scope(proof["semantics"]) is None))


def publication_conflict(row):
    """Keep contradictory aliases visible even when the bridge normalizes a tier."""
    legs = row.get("legs", ())
    if (not _ALIASES.isdisjoint(row) or not isinstance(legs, (list, tuple))
            or any(_leg_conflict(leg) for leg in legs)):
        return True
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


def build_plan(opp, legs, stakes):
    """Never infer native scope or either risk list from the offered proof."""
    event = opp.event if isinstance(opp.event, Mapping) else {}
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
    legs = plan["legs"]
    return {**{k: plan[k] for k in _PLAN_FIELDS - {"legs"}}, **{k: legs[0][k] for k in _SCOPE},
            **{name: [leg[k] for leg in legs] for name, k in (
                ("pair", "bookmaker"), ("sides", "outcome"), ("market_types", "type_id"),
                ("rules_versions", "rules_version"))}}
