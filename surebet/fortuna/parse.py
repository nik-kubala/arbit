"""JSON Fortuny (REST aj WebSocket) -> model.py. Spoločné pre PRE-MATCH aj LIVE.

Zásady:
- chýbajúce/neznáme polia nespôsobia výnimku; neznáme polia sa zachovajú v `extra`,
- trh/výsledok bez ID sa nedá bezpečne sledovať -> nezaradí sa, ale započíta sa do `Issues`,
- neplatný kurz (nie číslo, <= 1.0) -> odds=None (výsledok zostane, ale nie je `available`),
- čiara/handicap z názvu sú len pomocné `params`; normalizácia si ich overuje sama.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .model import Fixture, Market, Outcome, Participant, Sport, Tournament

KNOWN_DISPLAY = {"OPEN", "SUSPENDED"}
_WS = re.compile(r"\s+")
_NUM = r"[+-]?\d+(?:[.,]\d+)?"
_TRAIL = re.compile(rf"({_NUM})\s*$")
_OVER_UNDER = re.compile(rf"^(Viac|Menej) ako ({_NUM})$", re.I)
_SIDE_HCP = re.compile(rf"^(1|2|X|0)\s*\(?\s*([+-]\d+(?:[.,]\d+)?)\s*\)?$")
_RESULT_TOTAL = re.compile(rf"^(1|2|X|0)\s*/\s*([+-])\s*({_NUM})$")
_SCORE = re.compile(r"^(\d+)\s*:\s*(\d+)$")

OUTCOME_KEYS = {"id", "marketId", "name", "longName", "odds", "previousOdds", "order", "displayType",
                "specifiers", "badges", "optionTypeId"}
MARKET_KEYS = {"id", "fixtureId", "marketTypeId", "marketTypeName", "name", "kind", "variant", "specifiers",
               "syntheticGroupKey", "outcomes", "order", "overview"}
FIXTURE_KEYS = {"id", "sportId", "categoryId", "tournamentId", "kind", "name", "participants", "startDatetime",
                "status", "hasMarkets", "totalMarketCount", "sportSeoName", "categorySeoName",
                "tournamentSeoName", "seoName", "features", "marketTypeIds", "sportradarIds"}


class ValuePool:
    """Jedna zdieľaná inštancia opakujúcich sa hodnôt (typy, názvy, chips, features, params, extra …).

    Detaily tisícov zápasov opakujú tie isté reťazce a malé zoznamy; bez zdieľania zaberal každý trh
    alebo výsledok ~1.1 KB (2 500 zápasov ≈ 1.5 GB, meranie v fortuna/README.md). Hodnoty sa po vložení
    nemenia: modely sú frozen a `extra`/`params` sa iba čítajú. Zoznamy sa ukladajú ako n-tice.
    Unikátne ID sa sem nedávajú. Veľkosť je ohraničená: pri prekročení sa pool vyprázdni (už vytvorené
    objekty ostávajú platné, len sa ďalej nezdieľajú). Súbežné volania z viacerých vlákien sú bezpečné
    (najhorší prípad = dve rovnaké inštancie)."""

    def __init__(self, limit: int = 200_000):
        self.limit = limit
        self._texts: dict[str, str] = {}
        self._containers: dict[str, Any] = {}

    def text(self, value: str) -> str:
        texts = self._texts
        found = texts.get(value)
        if found is not None:
            return found
        if len(texts) >= self.limit:
            self._texts = texts = {}
        texts[value] = value
        return value

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if not isinstance(value, (list, tuple, dict)):
            return value
        if not value:
            return _EMPTY_DICT if isinstance(value, dict) else ()
        key = self._key(value)
        if key is None:
            return value
        containers = self._containers
        found = containers.get(key)
        if found is not None:
            return found
        frozen = self._freeze(value)
        if len(containers) >= self.limit:
            self._containers = containers = {}
        containers[key] = frozen
        return frozen

    @classmethod
    def _key(cls, value: Any, _depth: int = 0) -> Any:
        """Hashovateľný kľúč pre ValuePool bez json.dumps (typy rozlíšené, aby 1 != True)."""
        if _depth > 32:
            return None
        t = type(value)
        if t is str:
            return value
        if t is int or t is float or t is bool or value is None:
            return (t, value)
        if t is list or t is tuple:
            parts = []
            for x in value:
                k = cls._key(x, _depth + 1)
                if k is None:
                    return None
                parts.append(k)
            return (tuple, tuple(parts))
        if t is dict:
            items = []
            for k, v in value.items():
                if not isinstance(k, str):
                    return None
                vk = cls._key(v, _depth + 1)
                if vk is None:
                    return None
                items.append((k, vk))
            items.sort(key=lambda kv: kv[0])
            return (dict, tuple(items))
        return None

    def _freeze(self, value: Any, _depth: int = 0) -> Any:
        if _depth > 32:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (list, tuple)):
            return tuple(self._freeze(x, _depth + 1) for x in value)
        if isinstance(value, dict):
            return {self.text(k) if isinstance(k, str) else k: self._freeze(x, _depth + 1) for k, x in value.items()}
        return value


_EMPTY_DICT: dict = {}           # zdieľaný prázdny params/extra (nikto ho nemení)
POOL = ValuePool()


def _pooled(value: Any) -> str | None:
    """Neprázdny reťazec z poolu, inak None (ako `_str`)."""
    return POOL.text(value) if isinstance(value, str) and value else None


@dataclass
class Issues:
    """Počty problémov pri parsovaní (nič sa nestratí potichu)."""
    invalid_markets: int = 0
    invalid_outcomes: int = 0
    invalid_odds: int = 0
    invalid_fixtures: int = 0
    display_types: Counter = field(default_factory=Counter)
    samples: list = field(default_factory=list)

    def note(self, what: str, raw: Any) -> None:
        if len(self.samples) < 20:
            self.samples.append(f"{what}: {str(raw)[:160]}")

    def merge(self, other: Issues) -> None:
        self.invalid_markets += other.invalid_markets
        self.invalid_outcomes += other.invalid_outcomes
        self.invalid_odds += other.invalid_odds
        self.invalid_fixtures += other.invalid_fixtures
        self.display_types.update(other.display_types)
        for s in other.samples:
            if len(self.samples) < 20:
                self.samples.append(s)

    def as_dict(self) -> dict:
        return {"invalid_markets": self.invalid_markets, "invalid_outcomes": self.invalid_outcomes,
                "invalid_odds": self.invalid_odds, "invalid_fixtures": self.invalid_fixtures,
                "display_types": dict(self.display_types), "samples": list(self.samples)}


def clean(text: Any) -> str:
    """NBSP a viacnásobné medzery -> jedna medzera, bez medzier na okrajoch (bez zmeny = pôvodný objekt)."""
    if text is None:
        return ""
    s = str(text)
    t = _WS.sub(" ", s.replace("\xa0", " ")).strip()
    return s if t == s else t


def _names(raw: Any) -> tuple[str, str]:
    """(normalizovaný názov, surový názov) zo zdieľaného poolu; rovnaké hodnoty = jeden objekt."""
    raw = raw if isinstance(raw, str) else ""
    name = POOL.text(clean(raw))
    return name, (name if raw == name else POOL.text(raw))


def number(text: str) -> float | None:
    try:
        v = float(text.replace(",", "."))
    except (AttributeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def parse_odds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) and v > 1.0 else None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _tuple(value: Any) -> tuple:
    return tuple(value) if isinstance(value, list) else ()


@lru_cache(maxsize=65536)
def market_params(name: str) -> dict:
    """Čiara na konci názvu trhu ('Počet gólov v zápase 5.5', 'Handicap v zápase -1.5').
    Výsledok je zdieľaný (cache) – nemeniť."""
    m = _TRAIL.search(name)
    return POOL.value({"line": number(m.group(1))}) if m else _EMPTY_DICT


@lru_cache(maxsize=65536)
def outcome_params(name: str) -> dict:
    """Pomocné parametre z názvu výsledku. Neznámy tvar -> {} (výsledok sa aj tak zachová).
    Výsledok je zdieľaný (cache) – nemeniť."""
    if m := _OVER_UNDER.match(name):
        out = {"direction": "over" if m.group(1).lower() == "viac" else "under", "line": number(m.group(2))}
    elif m := _SIDE_HCP.match(name):
        out = {"side": m.group(1), "handicap": number(m.group(2))}
    elif m := _RESULT_TOTAL.match(name):
        out = {"result": m.group(1), "direction": "over" if m.group(2) == "+" else "under",
               "line": number(m.group(3))}
    elif m := _SCORE.match(name):
        out = {"score": f"{m.group(1)}:{m.group(2)}"}
    else:
        return _EMPTY_DICT
    return POOL.value(out)


def parse_outcome(d: Any, market_id: str, issues: Issues) -> Outcome | None:
    if not isinstance(d, dict) or not _str(d.get("id")):
        issues.invalid_outcomes += 1
        issues.note("výsledok bez id", d)
        return None
    odds = parse_odds(d.get("odds"))
    display = _pooled(d.get("displayType"))
    issues.display_types[display or "<chýba>"] += 1
    if odds is None and display == "OPEN":
        issues.invalid_odds += 1
        issues.note("OPEN bez platného kurzu", d)
    order = d.get("order") if isinstance(d.get("order"), dict) else {}
    name, raw_name = _names(d.get("name"))
    long_name = d.get("longName")
    if isinstance(long_name, str):
        long_name = clean(long_name)
        long_name = name if long_name == name else POOL.text(long_name)
    else:
        long_name = None
    own_market = d.get("marketId")
    return Outcome(
        id=d["id"], market_id=market_id if own_market == market_id or not _str(own_market) else own_market,
        name=name, raw_name=raw_name, long_name=long_name,
        odds=odds, raw_odds=d.get("odds"), previous_odds=parse_odds(d.get("previousOdds")),
        display_type=display, option_type_id=_pooled(d.get("optionTypeId")),
        specifiers=POOL.value(d.get("specifiers")),
        row_order=_int(order.get("rowOrder")), column_order=_int(order.get("columnOrder")),
        badges=POOL.value(_tuple(d.get("badges"))), params=outcome_params(name),
        extra=POOL.value({k: v for k, v in d.items() if k not in OUTCOME_KEYS}),
    )


def parse_market(d: Any, source: str, endpoint: str, received_at: float, issues: Issues,
                 fixture_id: str | None = None) -> Market | None:
    if not isinstance(d, dict) or not _str(d.get("id")) or not (_str(d.get("fixtureId")) or fixture_id):
        issues.invalid_markets += 1
        issues.note("trh bez id/fixtureId", d)
        return None
    raw_outcomes = d.get("outcomes") if isinstance(d.get("outcomes"), list) else []
    if not isinstance(d.get("outcomes"), list):
        issues.note("trh bez zoznamu outcomes", d.get("id"))
    outcomes = tuple(o for o in (parse_outcome(x, d["id"], issues) for x in raw_outcomes) if o)
    name, raw_name = _names(d.get("name"))
    type_name = d.get("marketTypeName")
    return Market(
        id=d["id"], fixture_id=_pooled(d.get("fixtureId")) or fixture_id,
        market_type_id=_pooled(d.get("marketTypeId")),
        market_type_name=POOL.text(clean(type_name)) if isinstance(type_name, str) else None,
        name=name, raw_name=raw_name, kind=_pooled(d.get("kind")), variant=_pooled(d.get("variant")),
        specifiers=POOL.value(d.get("specifiers")), synthetic_group_key=_pooled(d.get("syntheticGroupKey")),
        outcomes=outcomes, source=source, endpoint=endpoint, received_at=received_at,
        order=_int(d.get("order")), overview=d.get("overview") if isinstance(d.get("overview"), bool) else None,
        params=market_params(name), extra=POOL.value({k: v for k, v in d.items() if k not in MARKET_KEYS}),
    )


def parse_markets(items: Any, source: str, endpoint: str, received_at: float,
                  fixture_id: str | None = None) -> tuple[list[Market], Issues]:
    issues = Issues()
    if not isinstance(items, list):
        issues.invalid_markets += 1
        issues.note("zoznam trhov nie je list", type(items).__name__)
        return [], issues
    out = [m for m in (parse_market(x, source, endpoint, received_at, issues, fixture_id) for x in items) if m]
    return out, issues


def parse_fixture(d: Any, source: str, received_at: float, issues: Issues | None = None) -> Fixture | None:
    if not isinstance(d, dict) or not _str(d.get("id")):
        if issues is not None:
            issues.invalid_fixtures += 1
            issues.note("zápas bez id", d)
        return None
    parts = []
    for p in d.get("participants") if isinstance(d.get("participants"), list) else []:
        if isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip():
            parts.append(Participant(_str(p.get("id")), clean(p["name"]), _str(p.get("type"))))
    return Fixture(
        id=d["id"], sport_id=_str(d.get("sportId")), category_id=_str(d.get("categoryId")),
        tournament_id=_str(d.get("tournamentId")), kind=_str(d.get("kind")), name=clean(d.get("name")),
        participants=tuple(parts), start_ms=_int(d.get("startDatetime")), status=_str(d.get("status")),
        has_markets=d.get("hasMarkets") if isinstance(d.get("hasMarkets"), bool) else None,
        total_market_count=_int(d.get("totalMarketCount")), sport_seo=_str(d.get("sportSeoName")),
        category_seo=_str(d.get("categorySeoName")), tournament_seo=_str(d.get("tournamentSeoName")),
        seo=_str(d.get("seoName")), features=_tuple(d.get("features")),
        market_type_ids=_tuple(d.get("marketTypeIds")), sportradar_ids=_tuple(d.get("sportradarIds")),
        received_at=received_at, source=source, extra={k: v for k, v in d.items() if k not in FIXTURE_KEYS},
    )


def parse_sport(d: Any) -> Sport | None:
    if not isinstance(d, dict) or not _str(d.get("id")):
        return None
    return Sport(d["id"], clean(d.get("name")), _str(d.get("type")), _str(d.get("seoName")),
                 _int(d.get("fixturesCount")), _tuple(d.get("features")),
                 {k: v for k, v in d.items() if k not in {"id", "name", "type", "seoName", "fixturesCount", "features"}})


def parse_tournament(d: Any) -> Tournament | None:
    if not isinstance(d, dict) or not _str(d.get("id")):
        return None
    known = {"id", "sportId", "categoryId", "name", "fixturesCount", "features", "seoName"}
    return Tournament(d["id"], _str(d.get("sportId")), _str(d.get("categoryId")), clean(d.get("name")),
                      _int(d.get("fixturesCount")), _tuple(d.get("features")), _str(d.get("seoName")),
                      {k: v for k, v in d.items() if k not in known})
