"""Stake (stake.com) -> kontrakt zbernej vrstvy: natívny GraphQL obsah bez straty identity a dôkazov;
význam len tam, kde je doložený legacy tabuľkou (NEOVERENÉ u stávkovky).

Vstup = natívny wire tvar zberača `tools/bet365-cdp/stake.mjs` (`native=true`): sledované GraphQL
objekty zápasu `{id, slug, name, status, provider, extId, data{__typename,startTime,isOutright,teams,competitors},
group:[{name, templates:[{extId,name,markets:[{extId,status,specifiers,outcomes:[{extId,name,odds,active}]}]}]}]}`.
Identita je bezstratová natívna: zápas = natívne `id` (naživo opaque UUID, pozorované 7. 12. 2026;
slug je len referencia, obsahuje kickoff ms a mení sa pri preložení), súťaž = natívne `tournament.id`
v scope zdroja (rovnako opaque UUID; slugová cesta je navigačný dôkaz v `extra["tournament_path"]`),
trh = natívne `extId` inštancie (inak kompozit šablóna+špecifikátory), výber = natívne `extId` výberu
(inak natívne meno). Mená šablón, trhov a výberov sa zachovávajú v `extra`.
Účastníci nemajú natívne ID v žiadnom doloženom tvare odpovede – držia sa mená s qualifier orientáciou.

Dôkaz klasifikácie: legacy provider `surebet/providers/stake.py` (`market_of`, tabuľky rolí) – ten istý
Betradar význam čísel šablón a výberov. Vlastné pravidlá vyhodnotenia stake.com sú **NEOVERENÉ**;
mapujeme len doložené dvojice (šport, šablóna) a každý iný trh ostáva bez významu s dôvodom.
Celá čiara (push) a štvrťová čiara (delený vklad) nemajú settlement dôkaz nikde v repozitári –
zostávajú bez významu (QUARTER_LINE/PUSH_LINE), hoci engine by ich číselne prijal.
"""
from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Iterable, Mapping, Sequence

from ...ingestion.contract import (BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, INTERVAL, MARGIN, MATCH,
                                   NOT_APPLICABLE, ODD_EVEN, OVERTIME, RANGE, REGULATION, TOTALS, WINNER,
                                   ContractError, Fixture, Market, Selection, Semantics, valid_price)
from ...ingestion.deeplink import validate_bookmaker_url
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy

# Natívny slug športu v GraphQL -> šport scannera. Šport mimo tabuľky sa zozbiera surovo
# (Fixture.sport=None, trhy bez významu) – zber sa nezužuje, len arbitráž ich neporovná.
SPORTS: dict[str, str] = {
    "soccer": "soccer", "ice-hockey": "icehockey", "tennis": "tennis", "volleyball": "volleyball",
    "basketball": "basketball", "handball": "handball", "table-tennis": "tabletennis",
}
# Esportové slugy (jeden šport na hru, `sportList(sportType:esport)`) -> scanner `esports`
# + kanonický herný titul pre `extra["esport_game"]` (tvrdá dimenzia identity, identity.py).
ESPORT_GAMES: dict[str, str] = {
    "counter-strike": "cs", "csgo": "cs", "dota-2": "dota", "league-of-legends": "lol",
    "valorant": "valorant", "overwatch": "ow", "rainbow-six": "r6", "rocket-league": "rl",
    "call-of-duty": "cod", "fifa": "efoot", "nba2k": "ebasket", "starcraft-2": "starcraft",
}
ALLOWED_DOMAINS = ("stake.com", "www.stake.com")
LINK = "https://stake.com/sports/{sport}/{path}/{slug}"
# Platnosť kurzu (legacy základ): legacy STAKE_MAX_AGE_SEC=120; smerodajná je zdieľaná politika C2
# (`effective_max_age` – režim unified_300s dáva spoločných 300 s).
MAX_AGE = 120.0


def effective_max_age(policy: PrematchFreshnessPolicy | None = None) -> float:
    """Kandidátske PREMATCH TTL podľa zdieľanej politiky (legacy 120 s / unified_300s 300 s)."""
    return (policy or DEFAULT_PREMATCH_POLICY).effective_candidate_max_age(MAX_AGE)


# Tabuľky rolí z legacy `_map()` a pasívnych živých vzoriek (Betradar): extId výberu -> rola.
_X12: dict[int | str, str] = {1: "home", 2: "draw", 3: "away"}
_DC: dict[int | str, str] = {9: "1X", 10: "12", 11: "X2"}
_HA: dict[int | str, str] = {4: "home", 5: "away"}
_E_HA: dict[int | str, str] = {1: "home", 2: "away"}            # esport 2-way víťaz / map handicap
_E_OU: dict[int | str, str] = {4: "under", 5: "over"}           # esport Total Maps (4=Under, 5=Over)
_E_OE: dict[int | str, str] = {60: "odd", 61: "even"}           # esport Total Maps Odd/Even (60=Odd, 61=Even)
_OU: dict[int | str, str] = {12: "over", 13: "under"}
_AH: dict[int | str, str] = {1714: "home", 1715: "away"}
_EH: dict[int | str, str] = {1711: "home", 1712: "draw", 1713: "away"}
_YN: dict[int | str, str] = {74: "yes", 76: "no"}
_OE: dict[int | str, str] = {70: "odd", 72: "even"}             # Betradar Odd/Even (70=Odd, 72=Even)
_C_1X2_BTTS: dict[int | str, str] = {
    78: "home+yes", 80: "home+no", 82: "draw+yes", 84: "draw+no", 86: "away+yes", 88: "away+no",
}
_C_OU_BTTS: dict[int | str, str] = {
    90: "over+yes", 92: "under+yes", 94: "over+no", 96: "under+no",
}
_C_1X2_OU: dict[int | str, str] = {
    794: "home+under", 796: "home+over", 798: "draw+under",
    800: "draw+over", 802: "away+under", 804: "away+over",
}
_C_HTFT: dict[int | str, str] = {
    418: "home+home", 420: "home+draw", 422: "home+away",
    424: "draw+home", 426: "draw+draw", 428: "draw+away",
    430: "away+home", 432: "away+draw", 434: "away+away",
}
_EXACT_GOALS_3P: dict[int | str, str] = {
    "sr:exact_goals:3+:88": "0:0", "sr:exact_goals:3+:89": "1:1",
    "sr:exact_goals:3+:90": "2:2", "sr:exact_goals:3+:91": "3:",
}
_GOAL_RANGE_6P: dict[int | str, str] = {
    "sr:point_range:6+:1121": "0:1", "sr:point_range:6+:1122": "2:3",
    "sr:point_range:6+:1123": "4:5", "sr:point_range:6+:1124": "6:",
}
_MULTIGOALS: dict[int | str, str] = {
    1746: "1:2", 1747: "1:3", 1748: "2:3", 1749: "4:", 1805: "0:0",
}
_MARGIN_NO_DRAW_11P: dict[int | str, str] = {
    "sr:winning_margin_no_draw:11+:137": "11:", "sr:winning_margin_no_draw:11+:138": "6:10",
    "sr:winning_margin_no_draw:11+:139": "1:5", "sr:winning_margin_no_draw:11+:140": "-5:-1",
    "sr:winning_margin_no_draw:11+:141": "-10:-6", "sr:winning_margin_no_draw:11+:142": ":-11",
}
_MARGIN_11P: dict[int | str, str] = {
    "sr:winning_margin:11+:123": "11:", "sr:winning_margin:11+:124": "6:10",
    "sr:winning_margin:11+:125": "1:5", "sr:winning_margin:11+:126": "0:0",
    "sr:winning_margin:11+:127": "-5:-1", "sr:winning_margin:11+:128": "-10:-6",
    "sr:winning_margin:11+:129": ":-11",
}
_EH_SPEC_RE = re.compile(r"^([0-9]+):([0-9]+)$")
_SET_NRS = frozenset({"1", "2", "3", "4", "5"})
_MAP_NRS = frozenset({"1", "2", "3", "4", "5"})
_Q1_Q3_NRS = frozenset({"1", "2", "3"})          # Q4 ostáva bez významu (OT/reg nejednoznačnosť)
_PERIOD_NRS = frozenset({"1", "2", "3"})

_E = ("legacy: surebet/providers/stake.py:89-142 (market_of, tabuľky rolí) a pasívne živé vzorky Betradar, "
      "unverified – pravidlá vyhodnotenia stake.com nie sú v repozitári")


@dataclass(frozen=True)
class Rule:
    semantics: Semantics                  # bez čiary – tú dopĺňa classify() zo špecifikátorov
    name: str                             # ľudské meno trhu (Betradar / legacy)
    roles: Mapping[int | str, str]        # extId výberu -> rola
    line: str | None = None               # kľúč špecifikátora s čiarou ("total"/"hcp")
    spec: Mapping[str, str] | None = None  # požadované hodnoty špecifikátorov (napr. variant)
    period_spec: tuple[str, str, frozenset[str]] | None = None  # (spec kľúč, predpona obdobia, povolené čísla)
    euro_hcp: bool = False                # 3-cestný európsky handicap „H:A“ -> celočíselná čiara H - A


def _r(family: str, way: int, name: str, roles: Mapping[int | str, str], *, period: str = MATCH,
       scope: str = REGULATION, unit: str | None = None, side: str | None = None,
       line: str | None = None, spec: Mapping[str, str] | None = None,
       period_spec: tuple[str, str, frozenset[str]] | None = None, euro_hcp: bool = False) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, side=side), name, roles, line, spec,
                period_spec, euro_hcp)


def _c(name: str, roles: Mapping[int | str, str], parts: tuple[Semantics, ...], *,
       line: str | None = None) -> Rule:
    way = math.prod(p.way for p in parts)
    return Rule(Semantics(COMBO, way, parts=parts), name, roles, line)


def _combo_possible_roles(parts: tuple[Semantics, ...]) -> set[str]:
    """Dosiahnuteľné kombinácie rolí pre kombinovaný trh (bez nemožných gólových buniek pri malých čiarach)."""
    full = {"+".join(c) for c in itertools.product(*(p.roles() for p in parts))}
    score_periods = {MATCH, "half1", "half2"}
    if any(p.period not in score_periods or (p.unit not in (None, "goals")) or (p.line or 0) > 10 for p in parts):
        return full
    top = int(max((p.line or 0) for p in parts)) + 4

    def _tok(p: Semantics, h1: int, a1: int, h2: int, a2: int) -> str:
        hs, as_ = (h1, a1) if p.period == "half1" else (h2, a2) if p.period == "half2" else (h1 + h2, a1 + a2)
        if p.family == WINNER:
            return "home" if hs > as_ else "away" if as_ > hs else "draw"
        if p.family == TOTALS:
            return "over" if hs + as_ > float(p.line or 0) else "under"
        return "yes" if hs > 0 and as_ > 0 else "no"

    seen = {"+".join(_tok(p, h1, a1, h2, a2) for p in parts)
            for h1, a1, h2, a2 in itertools.product(range(top), repeat=4)}
    return {r for r in full if r in seen}


# (šport scannera, číslo šablóny) -> pravidlo. Zdroj: legacy `market_of` + pasívne živé vzorky Betradar.
# Nejednoznačné trhy (basketbal 2H/Q4, skorá výplata 1601, hráčske rekvizity, hokej nájazdy) ostávajú raw.
RULES: dict[tuple[str, int], Rule] = {}
for _sport, _tpl, _rule in (
        # --- Futbal ---
        ("soccer", 1, _r(WINNER, 3, "Víťaz zápasu (1X2)", _X12)),
        ("soccer", 60, _r(WINNER, 3, "Víťaz 1. polčasu (1X2)", _X12, period="half1")),
        ("soccer", 83, _r(WINNER, 3, "Víťaz 2. polčasu (1X2)", _X12, period="half2")),
        ("soccer", 10, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca", _DC)),
        ("soccer", 85, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca 2. polčas", _DC, period="half2")),
        ("soccer", 11, _r(DRAW_NO_BET, 2, "Stávka bez remízy", _HA)),
        ("soccer", 64, _r(DRAW_NO_BET, 2, "Stávka bez remízy 1. polčas", _HA, period="half1")),
        ("soccer", 86, _r(DRAW_NO_BET, 2, "Stávka bez remízy 2. polčas", _HA, period="half2")),
        ("soccer", 29, _r(BTTS, 2, "Oba tímy skórujú", _YN)),
        ("soccer", 18, _r(TOTALS, 2, "Počet gólov", _OU, unit="goals", line="total")),
        ("soccer", 68, _r(TOTALS, 2, "Počet gólov 1. polčasu", _OU, period="half1", unit="goals",
                          line="total")),
        ("soccer", 90, _r(TOTALS, 2, "Počet gólov 2. polčasu", _OU, period="half2", unit="goals",
                          line="total")),
        ("soccer", 19, _r(TOTALS, 2, "Počet gólov domácich", _OU, unit="goals", side="home",
                          line="total")),
        ("soccer", 20, _r(TOTALS, 2, "Počet gólov hostí", _OU, unit="goals", side="away",
                          line="total")),
        ("soccer", 16, _r(HANDICAP, 2, "Handicap", _AH, unit="goals", line="hcp")),
        ("soccer", 66, _r(HANDICAP, 2, "Handicap 1. polčas", _AH, period="half1", unit="goals", line="hcp")),
        ("soccer", 88, _r(HANDICAP, 2, "Handicap 2. polčas", _AH, period="half2", unit="goals", line="hcp")),
        ("soccer", 14, _r(HANDICAP, 3, "Európsky handicap", _EH, unit="goals", line="hcp", euro_hcp=True)),
        ("soccer", 35, _c("1X2 a oba tímy skórujú", _C_1X2_BTTS, (
            Semantics(WINNER, 3, MATCH, REGULATION), Semantics(BTTS, 2, MATCH, REGULATION),
        ))),
        ("soccer", 36, _c("Počet gólov a oba tímy skórujú", _C_OU_BTTS, (
            Semantics(TOTALS, 2, MATCH, REGULATION, "goals"), Semantics(BTTS, 2, MATCH, REGULATION),
        ), line="total")),
        ("soccer", 37, _c("1X2 a počet gólov", _C_1X2_OU, (
            Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals"),
        ), line="total")),
        ("soccer", 47, _c("Polčas / Zápas", _C_HTFT, (
            Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION),
        ))),
        ("soccer", 78, _c("1. polčas 1X2 a oba tímy skórujú", _C_1X2_BTTS, (
            Semantics(WINNER, 3, "half1", REGULATION), Semantics(BTTS, 2, "half1", REGULATION),
        ))),
        ("soccer", 79, _c("1. polčas 1X2 a počet gólov", _C_1X2_OU, (
            Semantics(WINNER, 3, "half1", REGULATION), Semantics(TOTALS, 2, "half1", REGULATION, "goals"),
        ), line="total")),
        ("soccer", 23, _r(RANGE, 1, "Presný počet gólov domácich (3+)", _EXACT_GOALS_3P,
                          unit="goals", side="home", spec={"variant": "sr:exact_goals:3+"})),
        ("soccer", 24, _r(RANGE, 1, "Presný počet gólov hostí (3+)", _EXACT_GOALS_3P,
                          unit="goals", side="away", spec={"variant": "sr:exact_goals:3+"})),
        ("soccer", 25, _r(RANGE, 1, "Rozpätie gólov (6+)", _GOAL_RANGE_6P,
                          unit="goals", spec={"variant": "sr:point_range:6+"})),
        ("soccer", 549, _r(RANGE, 1, "Multigóly domácich", _MULTIGOALS, unit="goals", side="home")),
        ("soccer", 550, _r(RANGE, 1, "Multigóly hostí", _MULTIGOALS, unit="goals", side="away")),
        ("soccer", 26, _r(ODD_EVEN, 2, "Pár/Nepár gólov", _OE, unit="goals")),
        ("soccer", 27, _r(ODD_EVEN, 2, "Pár/Nepár gólov domácich", _OE, unit="goals", side="home")),
        ("soccer", 28, _r(ODD_EVEN, 2, "Pár/Nepár gólov hostí", _OE, unit="goals", side="away")),
        ("soccer", 74, _r(ODD_EVEN, 2, "Pár/Nepár gólov 1. polčas", _OE, period="half1", unit="goals")),
        ("soccer", 94, _r(ODD_EVEN, 2, "Pár/Nepár gólov 2. polčas", _OE, period="half2", unit="goals")),
        # --- Basketbal (OT zápas + 1H + Q1..Q3 riadny čas; 2H a Q4 zámerne neklasifikované) ---
        ("basketball", 219, _r(WINNER, 2, "Víťaz zápasu (vrátane predĺženia)", _HA, scope=OVERTIME)),
        ("basketball", 223, _r(HANDICAP, 2, "Handicap (vrátane predĺženia)", _AH, scope=OVERTIME,
                               unit="points", line="hcp")),
        ("basketball", 225, _r(TOTALS, 2, "Počet bodov (vrátane predĺženia)", _OU, scope=OVERTIME,
                               unit="points", line="total")),
        ("basketball", 227, _r(TOTALS, 2, "Počet bodov domácich (vrátane predĺženia)", _OU, scope=OVERTIME,
                               unit="points", side="home", line="total")),
        ("basketball", 228, _r(TOTALS, 2, "Počet bodov hostí (vrátane predĺženia)", _OU, scope=OVERTIME,
                               unit="points", side="away", line="total")),
        ("basketball", 290, _r(MARGIN, 1, "Rozdiel víťazstva (vrátane predĺženia)", _MARGIN_NO_DRAW_11P,
                               scope=OVERTIME, unit="points",
                               spec={"variant": "sr:winning_margin_no_draw:11+"})),
        ("basketball", 37, _c("1X2 a počet bodov (riadny čas)", _C_1X2_OU, (
            Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "points"),
        ), line="total")),
        ("basketball", 47, _c("Polčas / Zápas (riadny čas)", _C_HTFT, (
            Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION),
        ))),
        ("basketball", 1177, _c("1. polčas 1X2 a počet bodov", _C_1X2_OU, (
            Semantics(WINNER, 3, "half1", REGULATION), Semantics(TOTALS, 2, "half1", REGULATION, "points"),
        ), line="total")),
        ("basketball", 1175, _c("1. štvrtina 1X2 a počet bodov", _C_1X2_OU, (
            Semantics(WINNER, 3, "quarter1", REGULATION),
            Semantics(TOTALS, 2, "quarter1", REGULATION, "points"),
        ), line="total")),
        ("basketball", 60, _r(WINNER, 3, "Víťaz 1. polčasu (1X2)", _X12, period="half1")),
        ("basketball", 64, _r(DRAW_NO_BET, 2, "Stávka bez remízy 1. polčas", _HA, period="half1")),
        ("basketball", 66, _r(HANDICAP, 2, "Handicap 1. polčas", _AH, period="half1",
                              unit="points", line="hcp")),
        ("basketball", 68, _r(TOTALS, 2, "Počet bodov 1. polčasu", _OU, period="half1",
                              unit="points", line="total")),
        ("basketball", 69, _r(TOTALS, 2, "Počet bodov domácich 1. polčas", _OU, period="half1",
                              unit="points", side="home", line="total")),
        ("basketball", 70, _r(TOTALS, 2, "Počet bodov hostí 1. polčas", _OU, period="half1",
                              unit="points", side="away", line="total")),
        ("basketball", 235, _r(WINNER, 3, "Víťaz štvrtiny (1X2)", _X12, period="quarter1",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 302, _r(DRAW_NO_BET, 2, "Stávka bez remízy štvrtina", _HA, period="quarter1",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 303, _r(HANDICAP, 2, "Handicap štvrtina", _AH, period="quarter1",
                               unit="points", line="hcp",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 236, _r(TOTALS, 2, "Počet bodov štvrtiny", _OU, period="quarter1",
                               unit="points", line="total",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 756, _r(TOTALS, 2, "Počet bodov domácich štvrtina", _OU, period="quarter1",
                               unit="points", side="home", line="total",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 757, _r(TOTALS, 2, "Počet bodov hostí štvrtina", _OU, period="quarter1",
                               unit="points", side="away", line="total",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        ("basketball", 229, _r(ODD_EVEN, 2, "Pár/Nepár bodov (vrátane predĺženia)", _OE, scope=OVERTIME,
                               unit="points")),
        ("basketball", 74, _r(ODD_EVEN, 2, "Pár/Nepár bodov 1. polčas", _OE, period="half1", unit="points")),
        ("basketball", 304, _r(ODD_EVEN, 2, "Pár/Nepár bodov štvrtina", _OE, period="quarter1", unit="points",
                               period_spec=("quarternr", "quarter", _Q1_Q3_NRS))),
        # --- Hádzaná (riadny čas) ---
        ("handball", 1, _r(WINNER, 3, "Víťaz zápasu (1X2)", _X12)),
        ("handball", 10, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca", _DC)),
        ("handball", 15, _r(MARGIN, 1, "Rozdiel víťazstva (11+)", _MARGIN_11P,
                            unit="goals", spec={"variant": "sr:winning_margin:11+"})),
        ("handball", 16, _r(HANDICAP, 2, "Handicap", _AH, unit="goals", line="hcp")),
        ("handball", 18, _r(TOTALS, 2, "Počet gólov", _OU, unit="goals", line="total")),
        ("handball", 19, _r(TOTALS, 2, "Počet gólov domácich", _OU, unit="goals", side="home", line="total")),
        ("handball", 20, _r(TOTALS, 2, "Počet gólov hostí", _OU, unit="goals", side="away", line="total")),
        ("handball", 37, _c("1X2 a počet gólov", _C_1X2_OU, (
            Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals"),
        ), line="total")),
        ("handball", 60, _r(WINNER, 3, "Víťaz 1. polčasu (1X2)", _X12, period="half1")),
        ("handball", 63, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca 1. polčas", _DC, period="half1")),
        ("handball", 64, _r(DRAW_NO_BET, 2, "Stávka bez remízy 1. polčas", _HA, period="half1")),
        ("handball", 66, _r(HANDICAP, 2, "Handicap 1. polčas", _AH, period="half1", unit="goals", line="hcp")),
        ("handball", 68, _r(TOTALS, 2, "Počet gólov 1. polčasu", _OU, period="half1",
                            unit="goals", line="total")),
        ("handball", 83, _r(WINNER, 3, "Víťaz 2. polčasu (1X2)", _X12, period="half2")),
        ("handball", 26, _r(ODD_EVEN, 2, "Pár/Nepár gólov", _OE, unit="goals")),
        ("handball", 74, _r(ODD_EVEN, 2, "Pár/Nepár gólov 1. polčas", _OE, period="half1", unit="goals")),
        # --- Ľadový hokej ---
        ("icehockey", 406, _r(WINNER, 2, "Víťaz zápasu (vrátane predĺženia)", _HA, scope=OVERTIME)),
        ("icehockey", 1, _r(WINNER, 3, "Víťaz zápasu (1X2, riadny čas)", _X12)),
        ("icehockey", 10, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca", _DC)),
        ("icehockey", 29, _r(BTTS, 2, "Oba tímy skórujú (riadny čas)", _YN)),
        ("icehockey", 37, _c("1X2 a počet gólov (riadny čas)", _C_1X2_OU, (
            Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals"),
        ), line="total")),
        ("icehockey", 443, _r(WINNER, 3, "Víťaz tretiny (1X2)", _X12, period="period1",
                              period_spec=("periodnr", "period", _PERIOD_NRS))),
        ("icehockey", 446, _r(TOTALS, 2, "Počet gólov tretiny", _OU, period="period1",
                              unit="goals", line="total",
                              period_spec=("periodnr", "period", _PERIOD_NRS))),
        ("icehockey", 412, _r(TOTALS, 2, "Počet gólov (vrátane predĺženia)", _OU, scope=OVERTIME,
                              unit="goals", line="total")),
        ("icehockey", 410, _r(HANDICAP, 2, "Handicap (vrátane predĺženia)", _AH, scope=OVERTIME,
                              unit="goals", line="hcp")),
        ("icehockey", 419, _r(ODD_EVEN, 2, "Pár/Nepár gólov (vrátane predĺženia)", _OE, scope=OVERTIME,
                              unit="goals")),
        ("icehockey", 462, _r(ODD_EVEN, 2, "Pár/Nepár gólov tretiny", _OE, period="period1", unit="goals",
                              period_spec=("periodnr", "period", _PERIOD_NRS))),
        # --- Tenis & Volejbal ---
        ("tennis", 186, _r(WINNER, 2, "Víťaz zápasu", _HA, scope=NOT_APPLICABLE)),
        ("tennis", 202, _r(WINNER, 2, "Víťaz setu", _HA, period="set1", scope=NOT_APPLICABLE,
                           period_spec=("setnr", "set", _SET_NRS))),
        ("volleyball", 186, _r(WINNER, 2, "Víťaz zápasu", _HA, scope=NOT_APPLICABLE)),
        ("volleyball", 202, _r(WINNER, 2, "Víťaz setu", _HA, period="set1", scope=NOT_APPLICABLE,
                               period_spec=("setnr", "set", _SET_NRS))),
        ("volleyball", 314, _r(TOTALS, 2, "Počet setov", _OU, scope=NOT_APPLICABLE, unit="sets",
                               line="total")),
        ("volleyball", 188, _r(HANDICAP, 2, "Handicap setov", _AH, scope=NOT_APPLICABLE, unit="sets",
                               line="hcp")),
        ("volleyball", 238, _r(TOTALS, 2, "Počet bodov", _OU, scope=NOT_APPLICABLE, unit="points",
                               line="total")),
        # --- Esporty (2-cestný víťaz zápasu/mapy a trhy máp; kolové/kill rekvizity ostávajú raw) ---
        ("esports", 1, _r(WINNER, 2, "Víťaz zápasu", _E_HA, scope=NOT_APPLICABLE,
                          spec={"variant": "way:two", "way": "two"})),
        ("esports", 2, _r(HANDICAP, 2, "Handicap máp", _E_HA, scope=NOT_APPLICABLE,
                          unit="maps", line="handicap")),
        ("esports", 3, _r(TOTALS, 2, "Počet máp", _E_OU, scope=NOT_APPLICABLE,
                          unit="maps", line="threshold")),
        ("esports", 6, _r(WINNER, 2, "Víťaz mapy", _E_HA, period="map1", scope=NOT_APPLICABLE,
                          spec={"variant": "way:two", "way": "two"},
                          period_spec=("map", "map", _MAP_NRS))),
        ("esports", 101, _r(ODD_EVEN, 2, "Pár/Nepár máp", _E_OE, scope=NOT_APPLICABLE, unit="maps")),
):
    RULES[(_sport, _tpl)] = _rule
_KNOWN_SPORTS = frozenset(SPORTS.values()) | {"esports"}

UNKNOWN_TPL = "šablóna trhu nie je doložená v legacy providerovi"
UNKNOWN_SPORT = "šport nemá doložené pravidlá trhov"
BAD_OUTCOMES = "neočakávaná sada výberov pre túto šablónu"
MISSING_LINE = "chýba čiara (total/hcp) v špecifikátoroch"
BAD_SPEC = "špecifikátory nezodpovedajú doloženému tvaru trhu"
UNKNOWN_SPEC = "neznámy špecifikátor – varianta trhu nie je doložená:"
QUARTER_LINE = "štvrťová čiara (delený vklad) nemá settlement dôkaz"
PUSH_LINE = "celá čiara (push) nemá settlement dôkaz"
CONFLICTING_INSTANCE = "rovnaká natívna inštancia trhu v skupinách nesie rozporné ceny – žiadna nie je dôkaz"

def specifiers(text: Any) -> dict[str, str]:
    """`"total=2.5|setnr=1"` -> {"total": "2.5", "setnr": "1"} (legacy `_spec`)."""
    parts = str(text or "").split("|") if text else []
    pairs = [p.partition("=") for p in parts]
    if any(not k or not sep or not v for k, sep, v in pairs) or len({k for k, _, _ in pairs}) != len(pairs):
        return {"invalid": str(text)}
    return {k: v for k, _, v in pairs}


def _num(value: str | None) -> float | None:
    """Čiara ako konečné číslo; `+0.0` prevedie -0.0 na 0.0 (inak by kľúč trhu nebol stabilný)."""
    try:
        x = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return x + 0.0 if math.isfinite(x) else None


def ext_id(v: Any) -> int | str | None:
    """Natívne extId: číslo → int; text → text (bez „|“, oddeľovač v trace); chýbajúce → None.
    Pravidlá poznajú len čísla, takže nečíselná šablóna/výber ostane bez významu, nie zahodený."""
    if isinstance(v, bool) or not isinstance(v, (int, str)) or v == "":
        return None
    if isinstance(v, int):
        return v if abs(v) < 10**30 else None
    if v.isascii() and v.isdecimal() and len(v) < 19 and str(int(v)) == v:
        return int(v)
    return v if v.strip() else None


def classify(sport: str, tpl: int, spec: Mapping[str, str],
             outcomes: Iterable[int | str]) -> tuple[Semantics | None, dict[Any, str], str | None]:
    """-> (význam, extId výberu -> rola, dôvod chýbajúceho významu). Pri akejkoľvek pochybnosti dôvod.
    `outcomes` = extId výberov trhu. Celé a štvrťové čiary (okrem 3-cestného EH) nemajú settlement dôkaz."""
    rule = RULES.get((sport, tpl))
    if rule is None:
        return None, {}, UNKNOWN_TPL if sport in _KNOWN_SPORTS else UNKNOWN_SPORT
    for key, want in (rule.spec or {}).items():
        if spec.get(key) != want:
            return None, {}, BAD_SPEC
    period = rule.semantics.period
    documented = set(rule.spec or ()) | ({rule.line} if rule.line else set())
    if rule.period_spec is not None:
        pkey, prefix, allowed = rule.period_spec
        pval = spec.get(pkey)
        if pval not in allowed:
            return None, {}, BAD_SPEC
        period = f"{prefix}{pval}"
        documented.add(pkey)
    extra = sorted(set(spec) - documented)
    if extra:
        # Neznámy špecifikátor = možná iná varianta trhu (boost, hráč, presné poradie) – bez významu.
        return None, {}, f"{UNKNOWN_SPEC} {', '.join(extra)}"
    ids = list(outcomes)
    if not ids or len(set(ids)) != len(ids) or any(oid not in rule.roles for oid in ids):
        return None, {}, BAD_OUTCOMES
    line: float | None = None
    if rule.line is not None:
        raw_line = spec.get(rule.line)
        if rule.euro_hcp:
            m_eh = _EH_SPEC_RE.match(str(raw_line or ""))
            if not m_eh:
                return None, {}, MISSING_LINE
            h_val, a_val = int(m_eh.group(1)), int(m_eh.group(2))
            if h_val == a_val:
                return None, {}, BAD_SPEC
            line = float(h_val - a_val) + 0.0
        else:
            line = _num(raw_line)
            is_totals = (rule.semantics.family == TOTALS or
                         (rule.semantics.family == COMBO and any(p.family == TOTALS for p in rule.semantics.parts)))
            if line is None or (is_totals and line < 0):
                return None, {}, MISSING_LINE
            if float(line).is_integer():
                # Celá čiara = možný push (vrátenie vkladu); bez settlement dôkazu neporovnateľná.
                return None, {}, PUSH_LINE
            if not (line * 2).is_integer():
                # x.25 / x.75 = delený vklad medzi dve čiary; bez settlement dôkazu neporovnateľná.
                # (Polová čiara x.5 má 2*line celé nepárne; celá je chytená vyššie.)
                return None, {}, QUARTER_LINE
    if rule.semantics.family == COMBO:
        parts = tuple(replace(p, line=line) if p.family == TOTALS else p for p in rule.semantics.parts)
        got_roles = {rule.roles[oid] for oid in ids}
        if got_roles != _combo_possible_roles(parts):
            return None, {}, BAD_OUTCOMES
        sem = Semantics(COMBO, rule.semantics.way, parts=parts)
    else:
        if rule.semantics.family not in INTERVAL and set(ids) != set(rule.roles):
            return None, {}, BAD_OUTCOMES
        sem = replace(rule.semantics, period=period, line=line)
    return sem, {oid: rule.roles[oid] for oid in ids}, None


# --------------------------------------------------------------------------- natívne stavy
# Zberač posiela skupiny aj trhy v stavoch active/suspended/deactivated. Neznámy stav je fail-closed:
# nikdy nevznikne ako OPEN (zobrazí sa ako SUSPENDED s raw hodnotou v extra).
def market_status(native: Any) -> tuple[str, str | None]:
    s = str(native or "").strip().lower()
    if s == "active":
        return "open", None
    if s == "suspended":
        return "suspended", None
    if s == "deactivated":
        return "closed", None
    return "suspended", f"neznámy natívny stav trhu {native!r}"


def fixture_status(native: Any) -> tuple[str, bool]:
    """-> (status kontraktu, live). Neznámy stav = closed (fail-closed: nepatrí do prematch arbitráže)."""
    s = str(native or "").strip().lower()
    if s == "active":
        return "open", False
    if s == "live":
        return "open", True
    if s in ("suspended",):
        return "suspended", False
    return "closed", False


_SRL_RE = re.compile(r"(?:\bsrl\b|simulated[\s-]*reality)", re.IGNORECASE)


def is_srl(sport: str, path: str, tournament: Mapping[str, Any] | None, fixture_name: str = "") -> bool:
    """Druhá línia za filtrom zberača: SRL/simulated podľa natívnych názvov športu/kategórie/turnaja."""
    parts = [sport, path, fixture_name]
    if isinstance(tournament, Mapping):
        parts += [str(tournament.get("slug") or ""), str(tournament.get("name") or "")]
        cat = tournament.get("category")
        if isinstance(cat, Mapping):
            parts += [str(cat.get("slug") or ""), str(cat.get("name") or "")]
    return any(_SRL_RE.search(p) for p in parts if p)


def event_url(sport: str, path: str, slug: str) -> str | None:
    """Deeplink úrovne 1 (C13): presný zápas; nevalidný tvar sa nevystaví."""
    url = LINK.format(sport=sport, path=path, slug=slug)
    ok, _why = validate_bookmaker_url(url, ALLOWED_DOMAINS)
    return url if ok else None


# --------------------------------------------------------------------------- natívne riadky -> trhy
def market_key(tpl: Any, spec_text: str, mkt: Any) -> str:
    """Kľúč inštancie trhu v rámci zápasu: natívne extId trhu + špecifikátory (Betradar extId je
    identita šablóny, naživo zhodná s tpl.extId pre rôzne čiary), inak kompozit šablóny a špecifikátorov.
    „|“ je oddeľovač v trace „zdroj|trh|výber“, preto sa v ID nahrádza."""
    clean = str(spec_text or "").strip().replace("|", "/")
    mid = ext_id(mkt)
    if mid is not None:
        return f"mkt{mid}:{clean}" if clean else f"mkt{mid}"
    t = ext_id(tpl)
    return f"tpl{t if t is not None else 'na'}:{clean}"


def _seq(value: Any) -> Sequence[Any]:
    return value if isinstance(value, (list, tuple)) else ()


def _selection(outcome: Mapping[str, Any], roles: Mapping[Any, str], conflicted: bool,
               *, request_at: float | None = None) -> Selection:
    oid = ext_id(outcome.get("extId"))
    name = str(outcome.get("name") or "")
    sid = str(oid) if oid is not None else (name.strip() or "?")
    active = outcome.get("active") is True
    raw_odds = outcome.get("odds")
    price: float | None = None
    if isinstance(raw_odds, (int, float)) and not isinstance(raw_odds, bool):
        try:
            f = float(raw_odds)
        except OverflowError:
            f = math.nan
        if valid_price(f):
            price = f
    extra: dict[str, Any] = {}
    if oid is None:
        extra["missing_native_id"] = True
    if not active:
        extra["native_active"] = False
    if raw_odds is not None and price is None:
        extra["native_odds"] = str(raw_odds)
    if conflicted:
        price = None                                    # rozporné inštancie: žiadna cena nie je dôkaz
    stamp = outcome.get("coop_observed_at")
    if (active and price is not None and oid is not None and type(stamp) in (float, int)
            and stamp == request_at and stamp > 0):
        extra["confirmed_at"] = stamp
    status = "open" if active else "suspended"
    return Selection(sid, name or sid, price, status=status,
                     role=(roles.get(oid) if roles else None), extra=extra)


def fixture_markets(fid: str, sport_scanner: str | None, fx_raw: Mapping[str, Any], *,
                    confirmed_at: float, observed_at: float, transport: str,
                    max_age: float, cooperative: bool = False) -> tuple[Market, ...]:
    """Natívne trhy zápasu -> kontraktové trhy. Rovnaká natívna inštancia (extId) v viacerých skupinách
    sa zlúči do jedného trhu (členstvá v extra["groups"]); rozporné ceny inštancií = žiadna nie je
    dôkaz (výbery bez kurzu, trh bez významu). Poradie trhov = poradie skupín/šablón v odpovedi."""
    if not isinstance(fx_raw, Mapping):
        return ()
    scanner = sport_scanner or ""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for group in _seq(fx_raw.get("group")):
        if not isinstance(group, Mapping):
            continue
        gname = str(group.get("name") or "")
        for tpl in _seq(group.get("templates")):
            if not isinstance(tpl, Mapping):
                continue
            for mk in _seq(tpl.get("markets")):
                if not isinstance(mk, Mapping):
                    continue
                spec_text = str(mk.get("specifiers") or "")
                key = market_key(tpl.get("extId"), spec_text, mk.get("extId"))
                outcomes = [o for o in _seq(mk.get("outcomes")) if isinstance(o, Mapping)]
                entry = merged.get(key)
                if entry is None:
                    entry = {"tpl": tpl, "spec": spec_text, "market": mk, "groups": [],
                             "instances": [], "outcomes": outcomes}
                    merged[key] = entry
                    order.append(key)
                if gname and gname not in entry["groups"]:
                    entry["groups"].append(gname)
                entry["instances"].append((mk, ext_id(tpl.get("extId"))))
    out: list[Market] = []
    for key in order:
        entry = merged[key]
        tpl, mk = entry["tpl"], entry["market"]
        tpl_id = ext_id(tpl.get("extId"))
        spec_text = entry["spec"]
        instances = entry["instances"]
        # Konflikt medzi inštanciami tej istej natívnej identity naprieč skupinami: cena, dostupnosť
        # (`active`), stav trhu aj taxonómia (šablóna/špecifikátory). Akákoľvek odchýlka = žiadna
        # inštancia nie je dôkaz – inak by sa mohla potvrdiť pozastavená cena alebo iná varianta trhu.
        def _inst_shape(inst: Mapping[str, Any]) -> tuple:
            raw_outs = inst.get("outcomes")
            if not isinstance(raw_outs, (list, tuple)):
                return (("?bad_outcomes", None, None),)
            shape = []
            for o in raw_outs:
                if not isinstance(o, Mapping):
                    shape.append(("?", None, None))          # deformovaný výber = rozdielny tvar
                    continue
                oid = ext_id(o.get("extId"))
                okey = str(oid) if oid is not None else str(o.get("name") or "")
                odds = o.get("odds")
                if isinstance(odds, bool) or not isinstance(odds, (int, float)):
                    odds = None
                else:
                    try:
                        f_odd = float(odds)
                        odds = f_odd if math.isfinite(f_odd) else None
                    except OverflowError:
                        odds = None
                shape.append((okey, odds, o.get("active") is True))
            return tuple(sorted(shape, key=lambda t: (t[0], repr(t[1]), repr(t[2]))))

        conflicted = False
        if len(instances) > 1:
            base, base_tpl_id = instances[0]
            base_spec = str(base.get("specifiers") or "")
            for other, other_tpl_id in instances[1:]:
                if str(other.get("status") or "") != str(base.get("status") or ""):
                    conflicted = True
                    break
                if other_tpl_id != base_tpl_id or str(other.get("specifiers") or "") != base_spec:
                    conflicted = True                       # iná šablóna/čiara/varianta pri rovnakom extId
                    break
                if _inst_shape(other) != _inst_shape(base):
                    conflicted = True
                    break
        outcomes_ext = [ext_id(o.get("extId")) for o in entry["outcomes"]]
        roles: dict[Any, str] = {}
        sem = None
        note = None
        if conflicted:
            note = CONFLICTING_INSTANCE
        elif ext_id(mk.get("extId")) is None or any(o is None for o in outcomes_ext):
            note = "chýba natívne ID trhu alebo výberu"
        elif isinstance(tpl_id, int) and scanner:
            sem, roles, note = classify(scanner, tpl_id, specifiers(spec_text), outcomes_ext)
        else:
            note = UNKNOWN_TPL if scanner else UNKNOWN_SPORT
        status, status_note = market_status(mk.get("status"))
        name = str(tpl.get("name") or f"šablóna {tpl_id}")
        # Only the actual outcome in this response can carry a receipt. A
        # header, held market or ambiguous native ID cannot supply its time.
        request_at = (confirmed_at if cooperative and status == "open" and ext_id(mk.get("extId")) is not None
                      and None not in outcomes_ext and len(set(outcomes_ext)) == len(outcomes_ext)
                      and type(confirmed_at) in (float, int) and type(observed_at) in (float, int)
                      and 0 < confirmed_at <= observed_at < math.inf else None)
        selections = tuple(_selection(o, roles if sem else {}, conflicted, request_at=request_at)
                           for o in entry["outcomes"])
        if len({s.id for s in selections}) != len(selections):
            note = note or BAD_OUTCOMES
            sem = None
            roles = {}
            selections = tuple(replace(s, id=f"{s.id}/{i}", role=None) for i, s in enumerate(selections))
        extra: dict[str, Any] = {
            "specifiers": spec_text,
            "evidence": _E,
            "native_market_id": ext_id(mk.get("extId")),
            "native_status": str(mk.get("status") or ""),
            "template_name": str(tpl.get("name") or ""),
            "groups": entry["groups"],
            "instances": len(instances),
        }
        if conflicted:
            extra["conflicting_instances"] = True
        if status_note:
            extra["status_note"] = status_note
        out.append(Market(f"{fid}:{key}", name, selections, type_id=str(tpl_id),
                          status=status, semantics=sem, note=note, observed_at=observed_at,
                          transport=transport, confirmed_at=confirmed_at, max_age=max_age, extra=extra))
    return tuple(out)


def betradar_id(sport: str, row: Mapping[str, Any]) -> str | None:
    """Pozorovaná kotva aj pri pozastavení; na pozitívnu identitu treba navyše aktívne strany."""
    data, ref = row.get("data"), row.get("extId")
    if (sport not in ("soccer", "basketball")
            or row.get("provider") != "betradar" or not isinstance(ref, str)
            or not re.fullmatch(r"sr:match:[1-9][0-9]*", ref)
            or not isinstance(data, Mapping) or data.get("__typename") != "SportFixtureDataMatch"
            or data.get("isOutright") is not False):
        return None
    return ref.removeprefix("sr:match:")


def fixture_header(fid: str, sport: str, path: str, fx_raw: Mapping[str, Any], *,
                   tournament: Mapping[str, Any] | None, confirmed_at: float, max_age: float,
                   transport: str) -> Fixture:
    """Hlavička zápasu z natívneho riadku. Tímy podľa `teams{qualifier}`; pozičný fallback je
    evidenčne označený (`orientation=positional`) a hlavička v konflikte (orientácia nedoložená)."""
    if not isinstance(fid, str) or not fid.strip():
        raise ContractError("Stake fixture bez platného ID")
    if not isinstance(fx_raw, Mapping):
        raise ContractError("Stake fixture musí byť objekt")
    data = fx_raw.get("data") if isinstance(fx_raw.get("data"), Mapping) else {}
    teams = [t for t in _seq(data.get("teams")) if isinstance(t, Mapping)]
    comps = [c for c in _seq(data.get("competitors")) if isinstance(c, Mapping)]
    orientation = "qualifier"
    home = next((str(t.get("name") or "") for t in teams if t.get("qualifier") == "home"), "")
    away = next((str(t.get("name") or "") for t in teams if t.get("qualifier") == "away"), "")
    if not home or not away:
        orientation = "positional"
        pool = teams if len(teams) >= 2 else comps
        home = home or (str(pool[0].get("name") or "") if len(pool) >= 1 else "")
        away = away or (str(pool[1].get("name") or "") if len(pool) >= 2 else "")
    status, live = fixture_status(fx_raw.get("status"))
    start = None
    start_ms = fx_raw.get("start")
    if isinstance(start_ms, (int, float)) and not isinstance(start_ms, bool):
        try:
            f_start = float(start_ms)
        except OverflowError:
            f_start = math.nan
        if math.isfinite(f_start):
            start = f_start / 1000.0 if f_start > 1e12 else f_start
    if start is None:
        st = data.get("startTime")
        if isinstance(st, str):
            try:
                dt = (parsedate_to_datetime(st) if st.endswith(" GMT") else
                      datetime.fromisoformat(st.replace("Z", "+00:00")))
                if dt.tzinfo is not None:
                    ts = dt.timestamp()
                    if math.isfinite(ts):
                        start = ts
            except (TypeError, ValueError, OverflowError, OSError, IndexError):
                pass
    scanner = SPORTS.get(sport)
    esport_game = None
    if scanner is None and sport in ESPORT_GAMES:
        scanner = "esports"
        esport_game = ESPORT_GAMES[sport]
    slug = str(fx_raw.get("slug") or "")
    tour = tournament if isinstance(tournament, Mapping) else {}
    cat = tour.get("category") if isinstance(tour.get("category"), Mapping) else {}
    competition = " ".join(x for x in (str(cat.get("name") or ""), str(tour.get("name") or "")) if x).strip() or path
    # Súťažná identita v scope zdroja = natívne id turnaja (opaque UUID; zlučovanie stránkových
    # odpovedí kľúčom t.id v dvoch nezávislých zberačoch M/A koroboruje konzistenciu v rámci
    # inventára, nie dlhodobú stabilitu – pozri INTEGRATION.md „Identita“). Slugová cesta je
    # navigačný údaj pre dotaz aj Level 1 odkaz, nie identita: bez natívneho id ostáva competition_id
    # prázdne a nič sa neodvodzuje z textu cesty (žiadne miešanie menných priestorov v registri).
    tour_id = ext_id(tour.get("id"))
    extra: dict[str, Any] = {
        "orientation": orientation,
        "native_status": str(fx_raw.get("status") or ""),
        "native_name": str(fx_raw.get("name") or ""),
        "tournament_path": path,
    }
    outright = data.get("isOutright") is True or data.get("__typename") != "SportFixtureDataMatch"
    if outright:
        extra["outright"] = True
        scanner = None
    if tour.get("id") is not None:
        extra["tournament_id"] = str(tour.get("id"))
    if tour.get("name"):
        extra["tournament_name"] = str(tour.get("name"))
    if cat.get("name"):
        extra["category_name"] = str(cat.get("name"))
    if tour.get("fixtureCount") is not None:
        extra["tournament_fixture_count"] = tour.get("fixtureCount")
    if esport_game:
        extra["esport_game"] = esport_game
    refs = {"stake-slug": slug} if slug else {}
    if (fx_raw.get("status") == "active" and orientation == "qualifier" and len(teams) == 2
            and (ref := betradar_id(sport, fx_raw))):
        refs["stake-betradar"] = ref
    return Fixture(id=fid, name=str(fx_raw.get("name") or f"{home} - {away}"), sport_raw=sport,
                   confirmed_at=confirmed_at, max_age=max_age, sport=scanner, competition=competition,
                   competition_id=str(tour_id) if tour_id is not None else None,
                   home=home or None, away=away or None, start=start, live=live,
                   status=status, complete=False, observed_at=confirmed_at, refs=refs,
                   url=event_url(sport, path, slug) if slug else None,
                   identity_conflict=outright or orientation == "positional", extra=extra)


# --------------------------------------------------------------------------- Review Queue dôkazy
def market_review_evidence(fixtures: Iterable[Fixture], *, limit: int = 40) -> list[dict]:
    """Zoskupená natívna evidencia neklasifikovaných trhov pre spoločnú Review Queue (C10):
    (šport, šablóna, dôvod) – nie položka na zápas. Špecifikátory, mená šablón/výberov a kurzy
    sú natívne z wire."""
    groups: dict[tuple[str, str, str, str], dict] = {}
    for fx in fixtures:
        for m in fx.markets:
            if m.semantics is not None:
                continue
            reason = m.note or "unclassified"
            key = (fx.sport_raw, fx.sport or "", m.type_id or "", reason)
            g = groups.get(key)
            if g is None:
                g = {"sport_raw": fx.sport_raw, "sport": fx.sport, "type_id": m.type_id,
                     "reason": reason, "count": 0, "fixtures": set(), "sample_names": [],
                     "sample_selections": [], "sample_odds": [], "specifiers_sample": []}
                groups[key] = g
            g["count"] += 1
            g["fixtures"].add(fx.id)
            for cand in (m.extra.get("template_name"), m.name):
                if cand and cand not in g["sample_names"] and len(g["sample_names"]) < 3:
                    g["sample_names"].append(cand)
            spec = m.extra.get("specifiers")
            if spec and spec not in g["specifiers_sample"] and len(g["specifiers_sample"]) < 3:
                g["specifiers_sample"].append(spec)
            if not g["sample_selections"] and m.selections:
                g["sample_selections"] = [f"{s.id}:{s.name}" for s in m.selections[:6]]
                g["sample_odds"] = [s.price for s in m.selections[:6] if s.price is not None]
    ranked = sorted(groups.values(), key=lambda x: (-x["count"], str(x["sport_raw"]), str(x["type_id"])))[:limit]
    return [{"sport_raw": g["sport_raw"], "sport": g["sport"], "type_id": g["type_id"],
             "reason": g["reason"], "count": g["count"], "fixture_count": len(g["fixtures"]),
             "sample_names": g["sample_names"], "sample_selections": g["sample_selections"],
             "sample_odds": g["sample_odds"], "specifiers_sample": g["specifiers_sample"]}
            for g in ranked]
