"""B6 · interný kontrakt settlement_proof/v1 pre obe kontroly pilota.

Poradie je poradie nôh. ``market_id`` je kanonický trh, ``market_types`` sú
presné natívne typy. Na drôte sú dvojice a riziká JSON polia. Dekódujte
pôvodný JSON s kontrolou duplicít pred akoukoľvek konverziou na dict.
L8 musí zachovať dôkaz aj riziká od publikácie po žurnál a oba stisky.
Staré vrstvy, text upozornenia ani údaje z RPC nemôžu rozšíriť _APPROVED.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from types import MappingProxyType

from ..settlement_profiles import EXCEPTION_CODES, EXCEPTION_KEYS, EXCEPTION_STATES, exception_risk_codes

SCHEMA = "settlement_proof/v1"
_PAIRS = ("pair", "rules_versions", "market_types", "sides")
_RISK_CODES = frozenset({
    "settlement_scope_mismatch", "settlement_line_mismatch", "settlement_period_mismatch",
    "settlement_side_mismatch", "settlement_proof_missing", "settlement_risk_unknown",
    *EXCEPTION_CODES.values(),
})


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value.strip() == value and value.isprintable()


def _unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("schema_invalid")
    return obj


@dataclass(frozen=True, slots=True, repr=False)
class SettlementProof:
    pair: tuple[str, str]
    rules_versions: tuple[str, str]
    sport: str
    competition: str
    market_id: str
    market_types: tuple[str, str]
    period: str
    unit: str
    line: str
    sides: tuple[str, str]
    exception_status: Mapping[str, str]
    risk_codes: tuple[str, ...]
    schema: str = SCHEMA

    def __post_init__(self):
        for name in _PAIRS:
            pair = getattr(self, name)
            if type(pair) is not tuple or len(pair) != 2 or not all(map(_identifier, pair)):
                raise ValueError("schema_invalid")
        if (type(self.schema) is not str or self.schema != SCHEMA or self.pair[0] == self.pair[1]
                or not all(map(_identifier, (self.sport, self.competition, self.market_id, self.period, self.unit)))
                or type(self.line) is not str or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", self.line)
                or type(self.risk_codes) is not tuple or not all(map(_identifier, self.risk_codes))
                or len(set(self.risk_codes)) != len(self.risk_codes)
                or type(self.exception_status) not in (dict, MappingProxyType)):
            raise ValueError("schema_invalid")
        statuses = dict(self.exception_status)
        if (statuses.keys() != set(EXCEPTION_KEYS)
                or any(type(k) is not str or type(v) is not str or v not in EXCEPTION_STATES
                       for k, v in statuses.items())):
            raise ValueError("schema_invalid")
        object.__setattr__(self, "exception_status", MappingProxyType(statuses))

    @classmethod
    def from_wire(cls, raw: dict) -> SettlementProof:
        if (type(raw) is not dict or raw.keys() != {f.name for f in fields(cls)}
                or any(type(k) is not str for k in raw) or type(raw["exception_status"]) is not dict
                or any(type(raw[k]) is not list for k in (*_PAIRS, "risk_codes"))):
            raise ValueError("schema_invalid")
        values = raw.copy()
        for key in (*_PAIRS, "risk_codes"):
            values[key] = tuple(values[key])
        return cls(**values)

    def to_wire(self) -> dict:
        raw = {f.name: getattr(self, f.name) for f in fields(self)}
        for key in (*_PAIRS, "risk_codes"):
            raw[key] = list(raw[key])
        raw["exception_status"] = dict(self.exception_status)
        return raw


# A reviewed reference includes both rules versions, competition, native types
# and sides. No real pair/market has such a reference. No runtime setter.
_APPROVED: tuple[SettlementProof, ...] = ()


@dataclass(frozen=True, slots=True)
class SettlementDecision:
    risk_codes: tuple[str, ...]

    @property
    def allowed(self) -> bool:
        return not self.risk_codes

    @property
    def reason_code(self) -> str | None:
        return self.risk_codes[0] if self.risk_codes else None


def published_risks(values: object) -> tuple[str, ...]:
    """Return bounded codes only; never echo a caller's free-form strings."""
    if type(values) not in (list, tuple) or not all(map(_identifier, values)) or len(set(values)) != len(values):
        return ("schema_invalid", "settlement_risk_unknown")
    return tuple(code if code in _RISK_CODES else "settlement_risk_unknown" for code in values)


def evaluate_settlement(raw: object = None, *, current: Mapping | None = None) -> SettlementDecision:
    """Compare with independent approval and, in policy, the current ordered selection.

    Standalone validation only checks the rules. Policy also supplies the current
    scope from the native selections, independently of the submitted proof.
    """
    if raw is None:
        return SettlementDecision(("settlement_proof_missing",))
    try:
        if type(raw) is str:
            raw = json.loads(raw, object_pairs_hook=_unique_object)
        proof = raw if type(raw) is SettlementProof else SettlementProof.from_wire(raw)
    except (ValueError, RecursionError):
        codes = ["schema_invalid"]
        if type(raw) is dict:
            if type(raw.get("risk_codes")) is not list:
                codes.append("settlement_risk_unknown")
            statuses = raw.get("exception_status")
            codes.extend(exception_risk_codes(statuses if type(statuses) is dict else {}))
        return SettlementDecision(tuple(codes))

    from ..settlement_tiers import pilot_totals_risks

    codes = list(exception_risk_codes(proof.exception_status))
    codes.extend(published_risks(proof.risk_codes))
    if (proof.sport, proof.market_id, proof.unit) != ("soccer", "totals_2.5", "goals"):
        codes.append("settlement_scope_mismatch")
    if proof.period != "match":
        codes.append("settlement_period_mismatch")
    if proof.line != "2.5":
        codes.append("settlement_line_mismatch")
    if set(proof.sides) != {"over", "under"}:
        codes.append("settlement_side_mismatch")
    if current is not None and not isinstance(current, Mapping):
        codes.append("schema_invalid")
    elif current is not None:
        for key in ("pair", "rules_versions", "market_types", "sides"):
            actual = current.get(key)
            if type(actual) not in (list, tuple) or tuple(actual) != getattr(proof, key):
                codes.append("settlement_side_mismatch" if key == "sides" else "settlement_scope_mismatch")
        for key in ("sport", "competition", "market_id", "unit", "period", "line"):
            if current.get(key) != getattr(proof, key):
                kind = key if key in ("period", "line") else "scope"
                codes.append(f"settlement_{kind}_mismatch")
    if proof.sport == "soccer" and proof.market_id == "totals_2.5":
        codes.extend(pilot_totals_risks(proof.pair, proof.market_types))
    matches = [ref for ref in _APPROVED
               if ref.pair == proof.pair and ref.rules_versions == proof.rules_versions
               and ref.competition == proof.competition and ref.market_types == proof.market_types
               and ref.sport == proof.sport and ref.market_id == proof.market_id and ref.unit == proof.unit
               and not ref.risk_codes and not exception_risk_codes(ref.exception_status)]
    if len(matches) != 1:
        codes.append("settlement_scope_mismatch")
    else:
        ref = matches[0]
        if ref.period != proof.period:
            codes.append("settlement_period_mismatch")
        if ref.line != proof.line:
            codes.append("settlement_line_mismatch")
        if ref.sides != proof.sides:
            codes.append("settlement_side_mismatch")
    return SettlementDecision(tuple(dict.fromkeys(codes)))
