"""Bezpečný prevod trhov Fortuny na kľúče scannera (h2h, h2h_regtime, dc, totals_X.5).

Zásady:
- primárne podľa `marketTypeId` (stabilné ID), kontrola `syntheticGroupKey`, presná sada výsledkov,
- čiara sa overuje dvakrát (výsledky aj názov trhu), len .5 čiary (bez push/refund),
- čo nie je overené, sa NENORMALIZUJE (zostáva v surovej vrstve s dôvodom) – radšej žiadny kurz
  ako falošný surebet. Typové ID máme overené len pre hokej (HAR 12. 11. 2026).
- futbal/tenis/basketbal/stolný tenis: pôvodné mapovanie podľa názvu (produkcia od 3. 11. 2026,
  nie je v HAR) – presný názov + presná sada výsledkov; futbalový 2-cestný „Víťaz zápasu“ sa už
  nepoužíva (postup/predĺženie ≠ 1X2).
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable

from ..markets import half_line, totals_key
from ..models import Event, Quote
from .model import BOOKMAKER, Fixture, Market

log = logging.getLogger(__name__)

# ID športu Fortuny -> šport scannera. Mapuje sa podľa ID, nie podľa `type` (Kriket má type "baseball",
# eHokej "unknown"). Virtuálne/e-varianty klasických športov (eHokej, eFutbal, eBasketbal) dostanú vlastné
# meno, aby sa nespárovali s reálnymi zápasmi.
SPORTS = {
    "ufo:sprt:00": "soccer", "ufo:sprt:0x": "tennis", "ufo:sprt:0i": "basketball", "ufo:sprt:0j": "tabletennis",
    "ufo:sprt:0w": "icehockey", "ufo:sprt:0m": "volleyball", "ufo:sprt:0y": "handball",
    "ufo:sprt:02": "esports", "ufo:sprt:03": "esports", "ufo:sprt:04": "esports",
}
OVER_UNDER = "over_under"


@dataclass(frozen=True)
class Rule:
    key: str                         # h2h / h2h_regtime / dc / totals
    outcomes: dict[str, str] | None  # presný názov výsledku -> výsledok scannera; None = over/under s čiarou
    group: str | None                # očakávaný syntheticGroupKey (None = nekontroluje sa)
    evidence: str


# Overené na HAR (live#896, live#1371, 59 PRE-MATCH prehľadov): hokej ufo:sprt:0w
TYPE_RULES: dict[str, Rule] = {
    "ufo:mtyp:0w-00": Rule("h2h_regtime", {"1": "home", "0": "draw", "2": "away"}, "match",
                           "Výsledok zápasu – riadny čas, 1/0/2"),
    "ufo:mtyp:0w-0d": Rule("h2h", {"1": "home", "2": "away"}, "winner(incl._ot_and_decisive_so)",
                           "Víťaz zápasu do rozhodnutia – vrátane predĺženia a nájazdov"),
    "ufo:mtyp:0w-01": Rule("dc", {"10": "1X", "02": "X2", "12": "12"}, "match_-_double_chance",
                           "Výsledok zápasu - dvojtip – riadny čas"),
    "ufo:mtyp:0w-0f": Rule("totals", None, "total_goals(incl._ot_and_decisive_so)",
                           "Počet gólov do rozhodnutia – vrátane predĺženia a rozhodujúceho nájazdu"),
}
# Známe, zámerne nenormalizované typy (dôvod do diagnostiky)
KNOWN_UNMAPPED: dict[str, str] = {
    "ufo:mtyp:0w-05": "góly v riadnom čase – hokejové totals_* v scanneri sú vrátane predĺženia",
    "ufo:mtyp:0w-04": "handicap – neoverené, či platí len riadny čas",
    "ufo:mtyp:0w-02": "stávka bez remízy – scanner nemá kľúč",
}
_H2H_2WAY = {"1": "home", "2": "away"}
_1X2 = {"1": "home", "0": "draw", "2": "away"}
_1X2_X = {"1": "home", "X": "draw", "2": "away"}
# Pôvodné mapovanie podľa názvu (overené 3. 11. 2026 na webe, nie v HAR) – len pre tieto športy
LEGACY_NAME_RULES: dict[str, dict[str, tuple[Rule, ...]]] = {
    "ufo:sprt:00": {"Výsledok zápasu": (Rule("h2h", _1X2, None, "legacy názov"), Rule("h2h", _1X2_X, None, "legacy názov"))},
    "ufo:sprt:0x": {"Víťaz zápasu": (Rule("h2h", _H2H_2WAY, None, "legacy názov"),)},
    "ufo:sprt:0j": {"Víťaz zápasu": (Rule("h2h", _H2H_2WAY, None, "legacy názov"),)},
    "ufo:sprt:0i": {
        "Výsledok zápasu": (Rule("h2h_regtime", _1X2, None, "legacy názov"),
                            Rule("h2h_regtime", _1X2_X, None, "legacy názov")),
        "Víťaz zápasu": (Rule("h2h", _H2H_2WAY, None, "legacy názov"),),
        "Víťaz zápasu (vrátane predĺženia)": (Rule("h2h", _H2H_2WAY, None, "legacy názov"),),
    },
}


def sport_name(sport_id: str | None, sport_seo: str | None = None) -> str:
    if sport_id in SPORTS:
        return SPORTS[sport_id]
    return f"fortuna-{sport_seo or sport_id or 'unknown'}"


class Diagnostics:
    """Počty normalizovaných a nenormalizovaných trhov (ohraničená pamäť, žiadne zahlcovanie logov)."""

    def __init__(self, max_types: int = 2000):
        self.normalized: Counter = Counter()      # kľúč scannera (bez čiary) -> počet trhov
        self.unmapped: Counter = Counter()        # (sportId, marketTypeId) -> počet trhov
        self.rejected: Counter = Counter()        # (marketTypeId, dôvod) -> počet
        self.samples: dict[tuple, str] = {}       # (sportId, marketTypeId) -> ukážkový názov
        self.reasons: dict[tuple, str] = {}
        self.max_types = max_types

    def skip(self, market: Market, sport_id: str | None, reason: str) -> None:
        k = (sport_id, market.market_type_id)
        if k not in self.samples and len(self.samples) >= self.max_types:
            k = (sport_id, "<iné>")
        if k not in self.samples:
            self.samples[k] = market.market_type_name or market.name
            self.reasons[k] = reason
            log.debug("Fortuna: nenormalizovaný trh %s %s (%s)", k, self.samples[k], reason)
        self.unmapped[k] += 1

    def reject(self, market: Market, reason: str) -> None:
        self.rejected[(market.market_type_id, reason)] += 1

    def as_dict(self, top: int = 40) -> dict:
        return {
            "normalized_markets": dict(self.normalized),
            "unmapped_types": len(self.unmapped),
            "unmapped_markets": sum(self.unmapped.values()),
            "unmapped_top": [{"sport": s, "market_type": t, "name": self.samples.get((s, t)),
                              "reason": self.reasons.get((s, t)), "markets": n}
                             for (s, t), n in self.unmapped.most_common(top)],
            "rejected": [{"market_type": t, "reason": r, "markets": n} for (t, r), n in self.rejected.most_common(top)],
        }


def _rule_for(market: Market, sport_id: str | None, diag: Diagnostics) -> tuple[Rule, ...] | None:
    if market.market_type_id in TYPE_RULES:
        rule = TYPE_RULES[market.market_type_id]
        if rule.group and market.synthetic_group_key and market.synthetic_group_key != rule.group:
            diag.reject(market, f"syntheticGroupKey {market.synthetic_group_key!r} ≠ {rule.group!r}")
            return None
        return (rule,)
    legacy = LEGACY_NAME_RULES.get(sport_id or "", {}).get(market.name)
    if legacy:
        return legacy
    diag.skip(market, sport_id, KNOWN_UNMAPPED.get(market.market_type_id or "", "typ trhu nie je overený"))
    return None


def _fixed(market: Market, rules: tuple[Rule, ...]) -> tuple[str, dict[str, tuple[str, float]]] | None:
    names = {o.name for o in market.outcomes}
    rule = next((r for r in rules if r.outcomes is not None and names == set(r.outcomes)), None)
    if rule is None or len(names) != len(market.outcomes):
        return None
    return rule.key, {rule.outcomes[o.name]: (o.id, o.odds) for o in market.outcomes if o.available}


def _totals(market: Market) -> tuple[str, dict[str, tuple[str, float]]] | str:
    sides: dict[str, tuple[str, float | None, bool]] = {}
    lines = set()
    for o in market.outcomes:
        d, line = o.params.get("direction"), o.params.get("line")
        if d not in ("over", "under") or line is None or d in sides:
            return "neočakávané výsledky over/under"
        sides[d] = (o.id, o.odds, o.available)
        lines.add(line)
    if set(sides) != {"over", "under"} or len(lines) != 1:
        return "chýba strana alebo rôzne čiary"
    line = lines.pop()
    if market.params.get("line") is not None and market.params["line"] != line:
        return "čiara v názve trhu ≠ čiara výsledkov"
    if half_line(line) is None:
        return "celá alebo príliš vysoká čiara (push/refund)"
    return totals_key(line), {d: (oid, odds) for d, (oid, odds, ok) in sides.items() if ok}


def normalize(fixture: Fixture, markets: Iterable[Market], diag: Diagnostics | None = None
              ) -> dict[str, dict[str, tuple[float, Market, str]]]:
    """-> {kľúč: {výsledok: (kurz, trh, id výsledku)}} len z overených pravidiel a dostupných výsledkov."""
    diag = diag or Diagnostics()
    out: dict[str, dict[str, tuple[float, Market, str]]] = {}
    owner: dict[str, str] = {}
    conflicts: set[str] = set()
    for m in markets:
        if m.fixture_id != fixture.id:
            diag.reject(m, "trh iného zápasu")
            continue
        rules = _rule_for(m, fixture.sport_id, diag)
        if not rules:
            continue
        if m.specifiers is not None or m.variant not in (None, "STANDARD"):
            diag.reject(m, "neznáme specifiers/variant")
            continue
        res = _totals(m) if rules[0].outcomes is None else _fixed(m, rules)
        if res is None or isinstance(res, str):
            diag.reject(m, res or "neočakávaná sada výsledkov")
            continue
        key, prices = res
        if key in owner and owner[key] != m.id:
            conflicts.add(key)                # dva rôzne trhy s rovnakým významom -> nevieme, ktorý platí
            continue
        owner[key] = m.id
        diag.normalized[rules[0].key] += 1
        out[key] = {side: (odds, m, oid) for side, (oid, odds) in prices.items()}
    for key in conflicts:
        diag.rejected[(owner[key], f"konflikt dvoch trhov pre {key}")] += 1
        out.pop(key, None)
    return out


def build_event(fixture: Fixture, league: str | None, markets: Iterable[Market],
                updated: Callable[[Market], float | None], live: bool, diag: Diagnostics | None = None,
                score: str | None = None, clock: str | None = None) -> Event | None:
    """Event scannera z overených trhov. None = zápas nemá mená tímov, začiatok alebo žiadny použiteľný kurz."""
    if not fixture.home or not fixture.away or fixture.start_ms is None:
        return None
    try:
        start_dt = datetime.fromtimestamp(fixture.start_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    norm = normalize(fixture, markets, diag)
    if not norm:
        return None
    ev = Event(id=f"fortuna:{fixture.id}", sport=sport_name(fixture.sport_id, fixture.sport_seo),
               league=league or fixture.tournament_seo or "", home=fixture.home, away=fixture.away,
               start=start_dt, live=live,
               score=score, clock=clock)
    link = fixture.link
    for key, sides in norm.items():
        for side, (price, market, _oid) in sides.items():
            ts = updated(market)
            if ts is None:
                continue
            ev.add_quote(key, side, Quote(BOOKMAKER, price, link, ts, ref=fixture.id))
    return ev if ev.markets else None
