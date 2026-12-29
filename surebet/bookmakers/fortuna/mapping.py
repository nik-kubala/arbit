"""Fortuna -> kontrakt zbernej vrstvy: každý zápas, trh a výsledok, význam len tam, kde je doložený.

Do kontraktu ide VŠETKO, čo parser Fortuny pozná (aj trhy, ktoré scanner nepočíta). `Semantics` dostane
trh iba vtedy, keď sedí overené pravidlo, presná sada výsledkov a kontrolné polia; inak ostane bez významu
s dôvodom v `note` a most ho vykáže ako `unclassified`. Radšej žiadny kurz ako falošný surebet.

Pravidlá sú tu zapísané významom (rodina, počet ciest, riadny čas vs. predĺženie), nie kľúčom scannera.
Dva nezávislé orákulá strážia v `tests.py` nad všetkými záznamami, že každý ich kurz dáva nová cesta
rovnako: `surebet/fortuna/normalize.py` (pravidlá referenčnej vetvy, používa ich aj validačný panel) a
`surebet/providers/fortuna.py` (produkčný provider). Nová cesta smie mať navyše len čiastočne ponúkané trhy.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import Callable, Iterable

from ...fortuna import model as fm
from ...ingestion import deeplink, semantics
from ...ingestion.contract import (BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH, NOT_APPLICABLE,
                                   ODD_EVEN, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS, WINNER, Fixture,
                                   Market, Selection, Semantics, interval_role)

# ID športu Fortuny -> šport scannera. Podľa ID, nie podľa `type` (Kriket má type "baseball", eHokej
# "unknown"). Virtuálne/e-varianty klasických športov tu zámerne nie sú: ostanú `sport_unmapped`,
# aby sa nespárovali s reálnymi zápasmi.
SPORTS = {
    "ufo:sprt:00": "soccer", "ufo:sprt:0x": "tennis", "ufo:sprt:0i": "basketball", "ufo:sprt:0j": "tabletennis",
    "ufo:sprt:0w": "icehockey", "ufo:sprt:0m": "volleyball", "ufo:sprt:0y": "handball",
    "ufo:sprt:02": "esports", "ufo:sprt:03": "esports", "ufo:sprt:04": "esports",
    "ufo:sprt:08": "esports", "ufo:sprt:23": "esports",
}
# Kanonické označenie e-športovej hry podľa SHARED_CONTRACTS.md C1 (`extra["esport_game"]`).
ESPORT_GAMES: dict[str, str] = {
    "ufo:sprt:02": "cs",
    "ufo:sprt:03": "lol",
    "ufo:sprt:04": "dota",
    "ufo:sprt:08": "ow",
    "ufo:sprt:23": "valorant",
}
FORTUNA_DEEP_LINK = deeplink.DEFAULT_CAPABILITIES["FortunaSK"]
SCORE_SPORTS = {"soccer"}      # skóre posielame len tam, kde je jeho tvar overený proti iným zdrojom
ACTIVE, LIVE_KIND = "ACTIVE", "LIVE"   # natívne hodnoty `status` a `kind` (zápas aj trh)

NAMES, OVER_UNDER, TEAM_HANDICAP, TEAM_NAMES, TEAM_NAMES_3WAY = (
    "names", "over_under", "team_handicap", "team_names", "team_names_3way")
PERIOD_NAMES, PERIOD_OVER_UNDER, PERIOD_TEAM = "period_names", "period_over_under", "period_team"
EURO_HANDICAP = "euro_handicap"
SIDE_HANDICAP = "side_handicap"
PERIOD_HANDICAP = "period_handicap"   # handicap jednej tretiny: čiara z výsledkov, obdobie z group
INTERVAL = "interval"              # roly sú intervaly „od:do“ z názvov výsledkov (multigóly, presné/náskok)
COMBO_NAMES = "combo_names"        # kombinovaný trh: roly z názvov výsledkov, čiara totálov z názvu trhu/výberov

# Obdobie z `syntheticGroupKey` („1st_half…“, „2nd_period…“): pri typoch, ktoré majú jeden typ pre všetky
# polčasy/tretiny, je to jediné pole, ktoré obdobie nesie.
PERIODS = {"1st_half": "half1", "2nd_half": "half2", "1st_period": "period1", "2nd_period": "period2",
          "3rd_period": "period3"}
_EURO_NAME = re.compile(r"(\d+)\s*:\s*(\d+)\s*$")


@dataclass(frozen=True)
class Rule:
    semantics: Semantics             # bez čiary; over/under a handicap ju doplnia z výsledkov
    roles: dict[str, str] | None     # NAMES: presný názov výsledku -> rola; inak None
    group: str | None                # očakávaný syntheticGroupKey (None = nekontroluje sa)
    evidence: str
    shape: str = NAMES               # ako sa určia roly: NAMES / OVER_UNDER / TEAM_HANDICAP / PERIOD_* / EURO
    team: str | None = None          # home/away: názov typu trhu musí byť „<tím> počet gólov“
    prefix: str | None = None        # požadovaný začiatok názvu TYPU trhu („1. polčas:“)
    suffix: str = "počet gólov"      # požadovaný koniec názvu TYPU trhu (za menom tímu)


_WIN3_REG = Semantics(WINNER, 3, MATCH, REGULATION)
_WIN2_OT = Semantics(WINNER, 2, MATCH, OVERTIME)
_WIN2_NA = Semantics(WINNER, 2, MATCH, NOT_APPLICABLE)
_DC_REG = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)
_GOALS_REG = Semantics(TOTALS, 2, MATCH, REGULATION, "goals")
_1X2 = {"1": "home", "0": "draw", "2": "away"}
_1X2_X = {"1": "home", "X": "draw", "2": "away"}
_12 = {"1": "home", "2": "away"}
_DC = {"10": "1X", "02": "X2", "12": "12"}
_ODD_EVEN = {"Nepárny": "odd", "Párny": "even"}
_MORE_CORNERS = {"1": "home", "Rovnako": "draw", "2": "away"}

_RANGE_REG = Semantics(RANGE, 1, MATCH, REGULATION, "goals")
_MARGIN_REG = Semantics(MARGIN, 1, MATCH, REGULATION, "goals")
# Herný plán FORTUNA SK (rozhodnutie ÚRHH 000884/2025, schválený 23. 12. 2025, účinný 3. 1. 2026):
# § 15.2 oficiálny výsledok zápasu = výsledok v základnom hracom čase (nie po predĺžení/rozstrele);
# § 14.11 pomenovanie „v zápase“ znamená len základný hrací čas; § 14.14 handicap = náskok pripočítaný
# k výsledku v predom stanovenom čase; § 13.1.k stávky „víťaz zápasu do rozhodnutia“ sú void pri remíze.
# OT-inclusive trhy Fortuna vždy výslovne pomenováva „do rozhodnutia“.
_RULES_EVIDENCE = ("herný plán FORTUNA SK (ÚRHH 000884/2025): § 15.2 výsledok = základný hrací čas, "
                   "§ 14.11 „v zápase“ = len základný hrací čas")
_COUNT_INT = re.compile(r"^(\d+)(?:\s*-\s*(\d+)|\s*\+)?$")
_MARGIN_INT = re.compile(r"^(1\.tím|2\.tím|[12])\s+o\s+(\d+)\s*(\+|a viac)?$")

# Kombinované trhy (jedna stávka = výsledok v súčine častí; časti v kanonickom poradí kontraktu).
# Dôkaz: normalizované implikované pravdepodobnosti kombinovaného trhu marginalizované cez druhú časť
# sedia na samostatné trhy toho istého zápasu (detail_1xn-014/022/027/0bo, 24. 11. 2026): výsledok×počet
# gólov max |ΔP| 0,0149 oproti 1X2 a 0,0164 oproti počtu gólov; polčas/zápas max 0,0114 oproti 1X2
# a 1X2 1. polčasu; oba tímy dajú gól max 0,0244 oproti BTTS a polčasovým BTTS.
_COMBO_W = {"1": "home", "0": "draw", "2": "away", "X": "draw"}
_COMBO_B = {"Áno": "yes", "Ano": "yes", "Nie": "no"}
_WIN3 = Semantics(WINNER, 3, MATCH, REGULATION)
_H1WIN3 = Semantics(WINNER, 3, "half1", REGULATION)
_H2WIN3 = Semantics(WINNER, 3, "half2", REGULATION)
_Q1WIN3 = Semantics(WINNER, 3, "quarter1", REGULATION)
_GOALS_T = Semantics(TOTALS, 2, MATCH, REGULATION, "goals")
_H1GOALS = Semantics(TOTALS, 2, "half1", REGULATION, "goals")
_H2GOALS = Semantics(TOTALS, 2, "half2", REGULATION, "goals")
_PTS_M_REG = Semantics(TOTALS, 2, MATCH, REGULATION, "points")
_PTS_H1_REG = Semantics(TOTALS, 2, "half1", REGULATION, "points")
_PTS_Q1_REG = Semantics(TOTALS, 2, "quarter1", REGULATION, "points")
_BTTS_M = Semantics(BTTS, 2, MATCH, REGULATION)
_BTTS_H1 = Semantics(BTTS, 2, "half1", REGULATION)
_BTTS_H2 = Semantics(BTTS, 2, "half2", REGULATION)
_LINE = r"(\d+(?:[.,]\d+)?)"
_SNAP_EVIDENCE = "produkčné snímky Fortuny 30. 11. 2026 (export_before + after-2314); " + _RULES_EVIDENCE


def _count_interval(name: str) -> str | None:
    """Názov výsledku multigólov/presných gólov -> intervalová rola počtu gólov; neznámy tvar = None."""
    s = _norm(name)
    if s == "bez gólu":
        return interval_role(0, 0)
    if (m := _COUNT_INT.match(s)) is not None:
        g1, g2 = m.group(1), m.group(2)
        if len(g1) > 9 or (g2 is not None and len(g2) > 9):
            return None
        lo = int(g1)
        hi = int(g2) if g2 else (math.inf if m.group(0).endswith("+") else lo)
        if lo > hi:
            return None
        return interval_role(lo, hi)
    return None


def _margin_interval(name: str) -> str | None:
    """Názov výsledku víťazného náskoku -> intervalová rola rozdielu domáci − hostia; neznámy tvar = None."""
    s = _norm(name)
    if s == "0":
        return interval_role(0, 0)
    if (m := _MARGIN_INT.match(s)) is None:
        return None
    g2 = m.group(2)
    if len(g2) > 9:
        return None
    n, plus = int(g2), m.group(3) is not None
    lo, hi = (n, math.inf) if plus else (n, n)
    if m.group(1).startswith("2"):           # „2.tím“/„2“ = hostia, longName dokazuje mená tímov
        lo, hi = -hi, -lo
    return interval_role(lo, hi)


def _interval(m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """Roly výberov intervalového trhu z ich názvov; presná sada, žiadne duplicitné roly (fail closed)."""
    parse = _margin_interval if rule.semantics.family == MARGIN else _count_interval
    roles: dict[str, str] = {}
    for o in m.outcomes:
        role = parse(o.name)
        if role is None or role in roles.values():
            return None, {}, "neočakávaná sada výsledkov"
        roles[o.id] = role
    return rule.semantics, roles, None


def _prod(line: int, shape: str) -> str:
    """Dôkaz pravidiel prevzatých z produkčného zdroja: význam (riadny čas, strany) potvrdzuje len jeho
    doterajšia prevádzka, pravidlá vyhodnotenia na webe overené neboli; tvar dát je zo záznamov."""
    return f"legacy: surebet/providers/fortuna.py:{line}, vyhodnotenie neoverené; tvar: {shape}"


_SOCCER_REC = "detail_1xn-014, detail_1xn-027, detail_live_1xn-28z"
_HOCKEY_REC = "detail_1xn-022, detail_1xn-0bo"
_H1 = "detail_1xn-014, detail_1xn-027"
_H2 = "detail_1xn-014, detail_1xn-027"
_P = "detail_1xn-022, detail_1xn-0bo"
TYPE_RULES: dict[str, Rule] = {
    # hokej ufo:sprt:0w – overené na HAR (live#896, live#1371, 59 PRE-MATCH prehľadov)
    "ufo:mtyp:0w-00": Rule(_WIN3_REG, _1X2, "match", "Výsledok zápasu – riadny čas, 1/0/2"),
    "ufo:mtyp:0w-0d": Rule(_WIN2_OT, _12, "winner(incl._ot_and_decisive_so)",
                           "Víťaz zápasu do rozhodnutia – vrátane predĺženia a nájazdov"),
    "ufo:mtyp:0w-01": Rule(_DC_REG, _DC, "match_-_double_chance", "Výsledok zápasu - dvojtip – riadny čas"),
    "ufo:mtyp:0w-0f": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "goals"), None,
                           "total_goals(incl._ot_and_decisive_so)",
                           "Počet gólov do rozhodnutia – vrátane predĺženia a rozhodujúceho nájazdu", OVER_UNDER),
    # hokej – prevzaté z produkčného zdroja; riadny čas vs. predĺženie rozlišuje aj syntheticGroupKey
    # (`total_goals` ≠ `total_goals(incl._ot_and_decisive_so)`)
    "ufo:mtyp:0w-05": Rule(_GOALS_REG, None, "total_goals", _prod(213, _HOCKEY_REC), OVER_UNDER),
    # futbal ufo:sprt:00 – prevzaté z produkčného zdroja (ten ich mapoval podľa názvu typu)
    "ufo:mtyp:00-00": Rule(_WIN3_REG, _1X2, "match", "futbal 1X2 riadny čas; " + _SNAP_EVIDENCE),
    "ufo:mtyp:00-2d": Rule(Semantics(WINNER, 3, "half1", REGULATION), _1X2, "1st_half",
                           _prod(191, "detail_1xn-014, detail_1xn-027")),
    "ufo:mtyp:00-03": Rule(Semantics(DRAW_NO_BET, 2, MATCH, REGULATION), _12, "draw_no_bet",
                           _prod(194, _SOCCER_REC)),
    "ufo:mtyp:00-01": Rule(_DC_REG, _DC, "match_-_double_chance", _prod(203, _SOCCER_REC)),
    "ufo:mtyp:00-0u": Rule(_GOALS_REG, None, "total_goals_/_asian_total_goals", _prod(260, _SOCCER_REC),
                           OVER_UNDER),
    "ufo:mtyp:00-2i": Rule(Semantics(TOTALS, 2, "half1", REGULATION, "goals"), None, "1st_half_total_goals",
                           _prod(260, "detail_1xn-014, detail_1xn-027"), OVER_UNDER),
    "ufo:mtyp:00-10": Rule(replace(_GOALS_REG, side="home"), None, None, _prod(196, _SOCCER_REC), OVER_UNDER,
                           "home"),
    "ufo:mtyp:00-13": Rule(replace(_GOALS_REG, side="away"), None, None, _prod(196, _SOCCER_REC), OVER_UNDER,
                           "away"),
    "ufo:mtyp:00-1c": Rule(Semantics(BTTS, 2, MATCH, REGULATION), {"Áno": "yes", "Nie": "no"},
                           "both_teams_to_score", _prod(272, _SOCCER_REC)),
    "ufo:mtyp:00-0b": Rule(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals"), None, "handicap_/_asian_handicap",
                           _prod(275, _SOCCER_REC), TEAM_HANDICAP),
    # --- futbal, polčasové typy (dôkaz: názov typu + syntheticGroupKey, detail_1xn-014/027) ---
    "ufo:mtyp:00-2w": Rule(Semantics(WINNER, 3, "half2", REGULATION), _1X2, "2nd_half",
                           f"Výsledok 2. polčasu – group „2nd_half“, výsledky 1/0/2 ({_H2})"),
    "ufo:mtyp:00-3b": Rule(Semantics(TOTALS, 2, "half2", REGULATION, "goals"), None,
                           "2nd_half_total_goals/2nd_half_asian_total_goals",
                           f"Počet gólov v 2. polčase – group „2nd_half_total_goals/…“, or/under v názvoch ({_H2})",
                           OVER_UNDER),
    "ufo:mtyp:00-2h": Rule(Semantics(HANDICAP, 2, "half1", REGULATION, "goals"), None, "1st_half_handicap",
                           f"1. polčas: handicap – group „1st_half_handicap“, výsledky 1/2 (±x) ({_H1})",
                           SIDE_HANDICAP),
    "ufo:mtyp:00-37": Rule(Semantics(HANDICAP, 2, "half2", REGULATION, "goals"), None, "2nd_half_handicap",
                           f"2. polčas: handicap – group „2nd_half_handicap“, výsledky 1/2 (±x) ({_H2})",
                           SIDE_HANDICAP),
    "ufo:mtyp:00-61": Rule(Semantics(HANDICAP, 3, MATCH, REGULATION, "goals"), _1X2, None,
                           "Európsky handicap v zápase „H:A“ – 3 výsledky 1/0/2, čiara domácich = H−A "
                           "(orientácia: „0:1“ má cenu „2“ rovnakú ako dvojtip X2 v riadnom čase; "
                           "detail_1xn-014 obe 1,32; detail_1xn-027 obe 1,72)", EURO_HANDICAP),
    "ufo:mtyp:00-2j": Rule(replace(_GOALS_REG, period="half1", side="home"), None, None,
                           f"Tím počet gólov v 1. polčase – názov typu „1. polčas: <tím> počet gólov“ ({_H1})",
                           OVER_UNDER, "home", prefix="1. polčas:"),
    "ufo:mtyp:00-2k": Rule(replace(_GOALS_REG, period="half1", side="away"), None, None,
                           f"Tím počet gólov v 1. polčase – názov typu „1. polčas: <tím> počet gólov“ ({_H1})",
                           OVER_UNDER, "away", prefix="1. polčas:"),
    "ufo:mtyp:00-3c": Rule(replace(_GOALS_REG, period="half2", side="home"), None, None,
                           f"Tím počet gólov v 2. polčase – názov typu „2. polčas: <tím> počet gólov“ ({_H2})",
                           OVER_UNDER, "home", prefix="2. polčas:"),
    "ufo:mtyp:00-3d": Rule(replace(_GOALS_REG, period="half2", side="away"), None, None,
                           f"Tím počet gólov v 2. polčase – názov typu „2. polčas: <tím> počet gólov“ ({_H2})",
                           OVER_UNDER, "away", prefix="2. polčas:"),
    "ufo:mtyp:00-2n": Rule(Semantics(BTTS, 2, "half1", REGULATION), {"Áno": "yes", "Nie": "no"},
                           "both_teams_to_score_in_1st_half",
                           f"1. polčas: oba tímy dajú gól – group „both_teams_to_score_in_1st_half“ ({_H1})"),
    "ufo:mtyp:00-3g": Rule(Semantics(BTTS, 2, "half2", REGULATION), {"Áno": "yes", "Nie": "no"},
                           "both_teams_to_score_in_2nd_half",
                           f"2. polčas: oba tímy dajú gól – group „both_teams_to_score_in_2nd_half“ ({_H2})"),
    # futbal – európske handicapy polčasov (tvar ako 00-61, group „<n>nd_half:_handicap_<H:A>“)
    "ufo:mtyp:00-5z": Rule(Semantics(HANDICAP, 3, "half1", REGULATION, "goals"), _1X2, None,
                           "Európsky handicap v 1. polčase „H:A“ – group „1st_half:_handicap_H:A“ "
                           f"(orientácia ako 00-61; {_H1})", EURO_HANDICAP),
    "ufo:mtyp:00-60": Rule(Semantics(HANDICAP, 3, "half2", REGULATION, "goals"), _1X2, None,
                           "Európsky handicap v 2. polčase „H:A“ – group „2nd_half:_handicap_H:A“ "
                           f"(orientácia ako 00-61; {_H2})", EURO_HANDICAP),
    # --- hokej, tretinové typy (dôkaz: názov typu + group, detail_1xn-022/0bo) ---
    "ufo:mtyp:0w-0j": Rule(Semantics(WINNER, 3, MATCH, REGULATION), _1X2, None,
                           f"Výsledok tretiny – group „1st_period“/„2nd_period“/„3rd_period“, výsledky 1/0/2 ({_P})",
                           PERIOD_NAMES),
    "ufo:mtyp:0w-0o": Rule(Semantics(BTTS, 2, MATCH, REGULATION), {"Áno": "yes", "Nie": "no"}, None,
                          f"Každý z tímov dá gól v tretine – group „<n>th_period_-_both_teams_to_score“ ({_P})",
                          PERIOD_NAMES),
    "ufo:mtyp:0w-0l": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "goals"), None, None,
                          f"Počet gólov v tretine – group „<n>th_period_-_total_goals“ ({_P})", PERIOD_OVER_UNDER),
    "ufo:mtyp:0w-0m": Rule(replace(_GOALS_REG, side="home"), None, None,
                           f"Tím počet gólov v tretine – názov typu „<tím> počet gólov v <n>. tretine“ ({_P})",
                           PERIOD_TEAM, "home", suffix="počet gólov v tretine"),
    "ufo:mtyp:0w-0n": Rule(replace(_GOALS_REG, side="away"), None, None,
                           f"Tím počet gólov v tretine – názov typu „<tím> počet gólov v <n>. tretine“ ({_P})",
                           PERIOD_TEAM, "away", suffix="počet gólov v tretine"),
    "ufo:mtyp:0w-0r": Rule(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals"), None, None,
                          f"Handicap v tretine – group „<n>th_period_-_handicap“ ({_P})", PERIOD_HANDICAP),
    # --- hokej, oba tímy dajú gól v zápase (riadny čas; trhy s predĺžením Fortuna vždy pomenúva „do
    # rozhodnutia“ – 0w-0d/0e/0f/0g/0h) ---
    "ufo:mtyp:0w-0b": Rule(Semantics(BTTS, 2, MATCH, REGULATION), {"Áno": "yes", "Nie": "no"},
                           "both_teams_to_score",
                           "Každý z tímov dá gól v zápase – group „both_teams_to_score“ bez prípony "
                           f"„(incl._ot…)“; výsledky Áno/Nie ({_P}); {_RULES_EVIDENCE}"),
    # --- hokej, zápasové tímové góly (riadny čas vs. do rozhodnutia = vrátane predĺženia/nájazdov) ---
    "ufo:mtyp:0w-06": Rule(replace(_GOALS_REG, side="home"), None, None,
                           f"Tím počet gólov v zápase – názov typu „<tím> počet gólov v zápase“ ({_P})",
                           OVER_UNDER, "home", suffix="počet gólov v zápase"),
    "ufo:mtyp:0w-08": Rule(replace(_GOALS_REG, side="away"), None, None,
                           f"Tím počet gólov v zápase – názov typu „<tím> počet gólov v zápase“ ({_P})",
                           OVER_UNDER, "away", suffix="počet gólov v zápase"),
    "ufo:mtyp:0w-0g": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", None, "home"), None, None,
                           f"Tím počet gólov do rozhodnutia – názov typu „<tím> počet gólov do rozhodnutia“ ({_P})",
                           OVER_UNDER, "home", suffix="počet gólov do rozhodnutia"),
    "ufo:mtyp:0w-0h": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", None, "away"), None, None,
                           f"Tím počet gólov do rozhodnutia – názov typu „<tím> počet gólov do rozhodnutia“ ({_P})",
                           OVER_UNDER, "away", suffix="počet gólov do rozhodnutia"),
    # --- hokej, handicapy (rozsah = dôkaz zo skupiny; ceny na rovnakých čiarach sa zhodujú, skupina rozhoduje) ---
    "ufo:mtyp:0w-04": Rule(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals"), None, "match:_handicap",
                           "Handicap v zápase – group „match:_handicap“ bez prípony „(incl._ot…)“ = riadny čas "
                           f"({_P})", SIDE_HANDICAP),
    "ufo:mtyp:0w-0e": Rule(Semantics(HANDICAP, 2, MATCH, OVERTIME, "goals"), None,
                           "handicap(incl._ot_and_decisive_so)",
                           "Handicap do rozhodnutia – group „handicap(incl._ot_and_decisive_so)“ = vrátane "
                           f"predĺženia a nájazdov ({_P})", SIDE_HANDICAP),
    # --- hokej: stávka bez remízy a víťazný náskok v riadnom čase (§ 15.2/§ 14.11 herného plánu) ---
    "ufo:mtyp:0w-02": Rule(Semantics(DRAW_NO_BET, 2, MATCH, REGULATION), _12, "draw_no_bet",
                           "Výsledok zápasu bez remízy – názov bez „do rozhodnutia“ (tak pomenúva Fortuna "
                           "trhy vrátane predĺženia: 0w-0d/0e/0f/0g/0h), group „draw_no_bet“ bez "
                           "„(incl._ot…)“; ceny sa líšia od 0w-0d Víťaz zápasu do rozhodnutia "
                           f"(detail_1xn-022: 3,75/1,28 vs. 3,30/1,34 → iný trh); remíza v riadnom čase "
                           f"= vrátenie vkladu (§ 13.1.k sa vzťahuje na „do rozhodnutia“); {_RULES_EVIDENCE}"),
    "ufo:mtyp:0w-03": Rule(_MARGIN_REG, None, "winning_margin",
                           "Víťazný náskok v zápase – výsledky „0“/„1 o 2“/„2 o 3 a viac“; longName = mená "
                           "tímov zápasu a „Remíza“ (1. tím = domáci, 2. tím = hostia; detail_1xn-022); "
                           f"{_RULES_EVIDENCE}", INTERVAL),
    "ufo:mtyp:0w-0t": Rule(Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION), _DC, None,
                           f"Výsledok tretiny - dvojtip – group „<n>th_period_-_double_chance“, výsledky "
                           f"10/02/12; tretina nemá predĺženie ({_P})", PERIOD_NAMES),
    "ufo:mtyp:0w-0q": Rule(Semantics(DRAW_NO_BET, 2, MATCH, REGULATION), _12, None,
                           f"Výsledok tretiny bez remízy – group „<n>th_period_-_draw_no_bet“, výsledky 1/2; "
                           f"remíza tretiny = vrátenie vkladu ({_P})", PERIOD_NAMES),
    "ufo:mtyp:0w-0a": Rule(Semantics(ODD_EVEN, 2, MATCH, REGULATION, "goals"), _ODD_EVEN, "odd/even_goals",
                           "Súčet gólov v zápase (párny/nepárny) – riadny hrací čas (60 min, Párny < Nepárny "
                           "pretože remíza má párny súčet; detail_1xn-022); " + _RULES_EVIDENCE),
    # --- futbal: párny/nepárny súčet gólov a rohové kopy (len futbal, riadny hrací čas) ---
    "ufo:mtyp:00-19": Rule(Semantics(ODD_EVEN, 2, MATCH, REGULATION, "goals"), _ODD_EVEN, "odd/even_goals",
                           "Súčet gólov (párny/nepárny) – Nepárny=odd, Párny=even; "
                           f"detail_1xn-014, detail_live_1xn-28z; {_RULES_EVIDENCE}"),
    "ufo:mtyp:00-1a": Rule(Semantics(ODD_EVEN, 2, MATCH, REGULATION, "goals", side="home"), _ODD_EVEN, None,
                           "Domáci tím súčet gólov (párny/nepárny) – názov typu „<tím> súčet gólov“ "
                           f"(detail_1xn-014); {_RULES_EVIDENCE}", team="home", suffix="súčet gólov"),
    "ufo:mtyp:00-1b": Rule(Semantics(ODD_EVEN, 2, MATCH, REGULATION, "goals", side="away"), _ODD_EVEN, None,
                           "Hostia súčet gólov (párny/nepárny) – názov typu „<tím> súčet gólov“ "
                           f"(detail_1xn-014); {_RULES_EVIDENCE}", team="away", suffix="súčet gólov"),
    "ufo:mtyp:00-2m": Rule(Semantics(ODD_EVEN, 2, "half1", REGULATION, "goals"), _ODD_EVEN,
                           "1st_half:_odd/even_goals",
                           "1. polčas: súčet gólov (párny/nepárny) – group „1st_half:_odd/even_goals“ "
                           f"(detail_1xn-014); {_RULES_EVIDENCE}"),
    "ufo:mtyp:00-0i": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "corners"), None, "corners_total",
                           f"Počet rohových kopov v zápase – group „corners_total“, riadny hrací čas ({_H1}); "
                           + _RULES_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:00-0t": Rule(Semantics(TOTALS, 2, "half1", REGULATION, "corners"), None, "1st_half:_corners_total",
                           f"1. polčas: počet rohových kopov – group „1st_half:_corners_total“ ({_H1}); "
                           + _RULES_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:00-0j": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "corners", side="home"), None, None,
                           "Domáci tím počet rohových kopov v zápase – názov typu „<tím> počet rohových kopov "
                           f"v zápase“, specifiers.teamId (detail_1xn-014); {_RULES_EVIDENCE}",
                           OVER_UNDER, team="home", suffix="počet rohových kopov v zápase"),
    "ufo:mtyp:00-0k": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "corners", side="away"), None, None,
                           "Hostia počet rohových kopov v zápase – názov typu „<tím> počet rohových kopov "
                           f"v zápase“, specifiers.teamId (detail_1xn-014); {_RULES_EVIDENCE}",
                           OVER_UNDER, team="away", suffix="počet rohových kopov v zápase"),
    "ufo:mtyp:00-0h": Rule(Semantics(HANDICAP, 2, MATCH, REGULATION, "corners"), None, "corner_handicap",
                           "Rohové kopy - handicap – group „corner_handicap“, 1 (+x) / 2 (-x), čiara patrí "
                           "domácim (overené voči 00-0e: detail_1xn-014 2 (-0.5) 1,90 ~ 00-0e '2' 1,88); "
                           + _RULES_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:00-0e": Rule(Semantics(HANDICAP, 3, MATCH, REGULATION, "corners", line=0.0), _MORE_CORNERS,
                           "more_corners",
                           "Viac rohových kopov v zápase – 3-cestný rozdiel rohov (1/Rovnako/2, čiara 0); "
                           f"({_H1}); {_RULES_EVIDENCE}"),
    "ufo:mtyp:00-0p": Rule(Semantics(HANDICAP, 3, "half1", REGULATION, "corners", line=0.0), {"Rovnako": "draw"},
                           "1st_half:_more_corners",
                           "1. polčas: viac rohových kopov – mená tímov a Rovnako (3-cestný rozdiel rohov, "
                           f"čiara 0; {_H1}); {_RULES_EVIDENCE}", TEAM_NAMES_3WAY),
    "ufo:mtyp:00-0l": Rule(Semantics(RANGE, 1, MATCH, REGULATION, "corners"), None, "corner_range",
                           "Rozmedzie rohových kopov v zápase – intervaly 0-8/9-11/12+ sedia s 00-0i "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL),
    "ufo:mtyp:00-0m": Rule(Semantics(RANGE, 1, MATCH, REGULATION, "corners", side="home"), None, None,
                           f"Domáci tím rozmedzie rohových kopov – názov typu „<tím> rozmedzie rohových kopov“ "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL, team="home", suffix="rozmedzie rohových kopov"),
    "ufo:mtyp:00-0n": Rule(Semantics(RANGE, 1, MATCH, REGULATION, "corners", side="away"), None, None,
                           f"Hostia rozmedzie rohových kopov – názov typu „<tím> rozmedzie rohových kopov“ "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL, team="away", suffix="rozmedzie rohových kopov"),
    "ufo:mtyp:00-0x": Rule(Semantics(RANGE, 1, "half1", REGULATION, "corners"), None, "1st_half:_corner_range",
                           "1. polčas: rozmedzie rohových kopov – intervaly 0-4/5-6/7+ sedia s 00-0t "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL),
    "ufo:mtyp:00-0v": Rule(Semantics(RANGE, 1, "half1", REGULATION, "corners", side="home"), None, None,
                           "1. polčas: domáci tím presný počet rohových kopov – intervaly 0-1/2/3/4+ "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL, team="home", prefix="1. polčas:",
                           suffix="presný počet rohových kopov"),
    "ufo:mtyp:00-0w": Rule(Semantics(RANGE, 1, "half1", REGULATION, "corners", side="away"), None, None,
                           "1. polčas: hostia presný počet rohových kopov – intervaly 0-1/2/3/4+ "
                           f"({_H1}); {_RULES_EVIDENCE}", INTERVAL, team="away", prefix="1. polčas:",
                           suffix="presný počet rohových kopov"),
    # --- futbal: multigóly, presné góly, víťazný náskok, polčasové dvojtipy/bez remízy ---
    "ufo:mtyp:00-24": Rule(_RANGE_REG, None, "multigoals",
                           "Multigóly – group „multigoals“, výsledky „Bez gólu“/„1-3“/„7+“ = počty gólov "
                           "v zápase (detail_1xn-014, detail_1xn-027)", INTERVAL),
    "ufo:mtyp:00-29": Rule(replace(_RANGE_REG, period="half1"), None, "1st_half:_multigoals",
                           f"1. poločas: multigóly – group „1st_half:_multigoals“ ({_H1})", INTERVAL),
    "ufo:mtyp:00-2a": Rule(replace(_RANGE_REG, period="half2"), None, "2nd_half:_multigoals",
                           f"2. poločas: multigóly – group „2nd_half:_multigoals“ ({_H2})", INTERVAL),
    "ufo:mtyp:00-25": Rule(replace(_RANGE_REG, side="home"), None, None,
                           f"Tím multigóly – názov typu „<tím> multigóly“ musí presne sedieť s domácim ({_H1})",
                           INTERVAL, "home", suffix="multigóly"),
    "ufo:mtyp:00-27": Rule(replace(_RANGE_REG, side="away"), None, None,
                           f"Tím multigóly – názov typu „<tím> multigóly“ musí presne sedieť s hosťom ({_H2})",
                           INTERVAL, "away", suffix="multigóly"),
    "ufo:mtyp:00-16": Rule(replace(_RANGE_REG, side="home"), None, None,
                           f"Tím presne gólov – názov typu „<tím> presne gólov“ musí presne sedieť s domácim ({_H1})",
                           INTERVAL, "home", suffix="presne gólov"),
    "ufo:mtyp:00-17": Rule(replace(_RANGE_REG, side="away"), None, None,
                           f"Tím presne gólov – názov typu „<tím> presne gólov“ musí presne sedieť s hosťom ({_H2})",
                           INTERVAL, "away", suffix="presne gólov"),
    "ufo:mtyp:00-3e": Rule(replace(_RANGE_REG, period="half2"), None, "2nd_half:_exact_goals",
                           f"2. polčas: presne gólov – group „2nd_half:_exact_goals“, výsledky 0/1/2+ ({_H1})",
                           INTERVAL),
    "ufo:mtyp:00-09": Rule(_MARGIN_REG, None, "winning_margin",
                           "Víťazný náskok – výsledky „0“/„1.tím o 2“/„2.tím o 3+“; longName = mená tímov "
                           "zápasu a „Remíza“ (1. tím = domáci, 2. tím = hostia; detail_1xn-014/027); "
                           f"bez „do rozhodnutia“ = futbal, celý zápas = 90 min; {_RULES_EVIDENCE}", INTERVAL),
    "ufo:mtyp:00-2f": Rule(Semantics(DOUBLE_CHANCE, 3, "half1", REGULATION), _DC,
                           "1st_half_-_double_chance",
                           "Výsledok 1. polčasu - dvojtip – group „1st_half_-_double_chance“, výsledky "
                           f"10/02/12, polčas nemá predĺženie ({_H1})"),
    "ufo:mtyp:00-2y": Rule(Semantics(DOUBLE_CHANCE, 3, "half2", REGULATION), _DC,
                           "2nd_half_-_double_chance",
                           f"Výsledok 2. polčasu - dvojtip – group „2nd_half_-_double_chance“ ({_H2})"),
    "ufo:mtyp:00-2g": Rule(Semantics(DRAW_NO_BET, 2, "half1", REGULATION), _12, "1st_half:_draw_no_bet",
                           "1. polčas bez remízy – group „1st_half:_draw_no_bet“, výsledky 1/2, remíza "
                           f"polčasu = vrátenie vkladu ({_H1})"),
    "ufo:mtyp:00-2z": Rule(Semantics(DRAW_NO_BET, 2, "half2", REGULATION), _12, "2nd_half:_draw_no_bet",
                           f"2.polčas bez remízy – group „2nd_half:_draw_no_bet“ ({_H2})"),
    # --- kombinované trhy (dôkaz: mená častí v názve typu aj výsledkov; § 15.2/§ 14.11 základný
    # hrací čas; cenová konzistencia detail_1xn-014/027/022/0bo 24. 11. 2026, komentár pri _COMBO_W) ---
    "ufo:mtyp:00-1l": Rule(Semantics(COMBO, 6, parts=(_WIN3, _GOALS_T)), None, "match_result/total_goals",
                          "Výsledok zápasu a počet gólov v zápase – výsledky „1|0|2 / +|- <čiara>“: "
                          "výsledok zápasu × počet gólov; „v zápase“ = len základný hrací čas (§ 14.11); "
                          "P(výsledok combo) ~ 1X2 max |ΔP| 0,0149, P(totály combo) ~ počet gólov max |ΔP| "
                          "0,0164 (10 trhov: 014 čiary 2,5/3,5/4,5, 027 čiary 1,5/2,5/3,5/4,5; 24. 11. 2026)",
                          COMBO_NAMES),
    "ufo:mtyp:0w-0c": Rule(Semantics(COMBO, 6, parts=(_WIN3, _GOALS_T)), None, "match_result/total_goals",
                          "Výsledok zápasu a počet gólov v zápase – výsledky „1|X|2 / +|- <čiara>“: "
                          "výsledok zápasu (X = remíza, riadny čas – predĺženie nekončí remízou) × počet "
                          "gólov v zápase (§ 14.11, § 15.2); P(výsledok combo) ~ 1X2 max |ΔP| 0,0149, "
                          "P(totály combo) ~ počet gólov v zápase max |ΔP| 0,0148 (číry 5,5/7,5 v "
                          "detail_1xn-022/0bo a WS replays; 0bo 3,5 má chýbajúce kurzy – do cenovej "
                          "kontroly nevstupuje; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-20": Rule(Semantics(COMBO, 6, parts=(_H2WIN3, _H2GOALS)), None, None,
                          "2. polčas: výsledok/počet gólov – výsledky „1|0|2 / +|-“, čiara z názvu trhu "
                          "(group nesie čiaru, preto sa nekontroluje): výsledok 2. polčasu × počet gólov "
                          "v 2. polčase; P(2H výsledok combo) ~ 1X2 2. polčasu max |ΔP| 0,0035, "
                          "P(2H totály combo) ~ počet gólov v 2. polčase max |ΔP| 0,0044 (1 trh, čiara "
                          "1,5, detail_1xn-014; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-1j": Rule(Semantics(COMBO, 6, parts=(_WIN3, _BTTS_M)), None, "match/both_teams_to_score",
                          "Zápas/oba tímy dajú gól – výsledky „1|0|2 / Áno|Ano|Nie“: výsledok zápasu × "
                          "oba tímy dajú gól (obe hláskovania Áno/Ano = áno; záznamy detail_1xn-014/027); "
                          "P(výsledok combo) ~ 1X2 max |ΔP| 0,0102, P(btts combo) ~ BTTS max |ΔP| 0,0080 "
                          "(2 trhy; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-2q": Rule(Semantics(COMBO, 6, parts=(_H1WIN3, _BTTS_H1)), None,
                          "1st_half_result/both_teams_to_score_in_1st_half",
                          "1.polčas: výsledok/oba tímy dajú gól – výsledky „1|0|2 / Áno|Ano|Nie“: výsledok "
                          "1. polčasu × oba tímy dajú gól v 1. polčase; P(výsledok combo) ~ 1X2 1. polčasu "
                          "max |ΔP| 0,0038, P(btts combo) ~ polčasové BTTS max |ΔP| 0,0244 (2 trhy, "
                          "detail_1xn-014/027; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-1k": Rule(Semantics(COMBO, 4, parts=(_GOALS_T, _BTTS_M)), None,
                          "both_teams_to_score_&_total_goals",
                          "Oba tímy dajú gól/počet gólov – výsledky „Áno|Nie / +|- <čiara>“: počet gólov × "
                          "oba tímy dajú gól (kanonické poradie: totály pred BTTS, rola „over+yes“); "
                          "P(btts combo) ~ BTTS max |ΔP| 0,0095, P(totály combo) ~ počet gólov max |ΔP| "
                          "0,0078 (2 trhy, čiara 2,5, detail_1xn-014/027; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-26": Rule(Semantics(COMBO, 4, parts=(_BTTS_H1, _BTTS_H2)), None,
                          "1st_half/2nd_half_both_teams_to_score",
                          "1.polčas/2.polčas Oba tímy dajú gól – výsledky „Áno|Ano|Nie / Áno|Ano|Nie“: oba "
                          "tímy dajú gól v 1. polčase × v 2. polčase (rola „no+yes“ = 1. polčas nie); "
                          "P(1H combo) ~ BTTS 1. polčasu max |ΔP| 0,0050, P(2H combo) ~ BTTS 2. polčasu "
                          "max |ΔP| 0,0039 (2 trhy, detail_1xn-014/027; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-1n": Rule(Semantics(COMBO, 9, parts=(_H1WIN3, _WIN3)), None, "1st_half/match",
                          "Výsledok 1. polčasu a výsledok zápasu – výsledky „<1. polčas>/<zápas>“ z 1/0/2: "
                          "výsledok 1. polčasu × výsledok zápasu (rola „away+draw“ = hosťia v polčase, "
                          "remíza v zápase); P(HT combo) ~ 1X2 1. polčasu max |ΔP| 0,0038, P(FT combo) "
                          "~ 1X2 max |ΔP| 0,0114 (2 trhy, detail_1xn-014/027; 24. 11. 2026)", COMBO_NAMES),
    "ufo:mtyp:00-2v": Rule(Semantics(COMBO, 18, parts=(_H1WIN3, _WIN3, _H1GOALS)), None,
                          "1st_half/match_&_1st_half_total_goals",
                          "Polčas/zápas a 1.polčas počet gólov 0.5 – výsledky „<1. polčas>/<zápas> a "
                          "+|-0.5“: výsledok 1. polčasu × výsledok zápasu × počet gólov v 1. polčase "
                          "(0,5); ponuka smie vynechať nemožné kombinácie (záznam 12 z 18: chýba "
                          "„1/* a -0.5“ – keď domáci vyhrali 1. polčas, aspoň jeden gól padol, takže pod "
                          "0,5 je nemožné); celý súčin sa vyhodnocuje len pri úplnej ponuke; P(HT combo) "
                          "~ 1X2 1. polčasu max |ΔP| 0,0102, P(FT combo) ~ 1X2 max |ΔP| 0,0153, "
                          "P(totály combo) ~ počet gólov v 1. polčase 0,5 max |ΔP| 0,0154 (1 trh, "
                          "detail_1xn-014; 24. 11. 2026)", COMBO_NAMES),
    # basketbal ufo:sprt:0i – overené naprieč produkčnými snímkami (0 nezhôd čiar, 0 neštandardných variantov).
    # Celozápasové OT trhy nesú výslovné „(vrátane predĺženia)“; štvrtinové/polčasové/1X2 trhy sú riadny čas.
    "ufo:mtyp:0i-00": Rule(_WIN3_REG, _1X2, "match", _SNAP_EVIDENCE),
    "ufo:mtyp:0i-04": Rule(_WIN2_OT, _12, "winner_(including_overtime)",
                           "basketbal víťaz vrátane predĺženia; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0i-06": Rule(Semantics(HANDICAP, 2, MATCH, OVERTIME, "points"), None,
                           "handicap_(including_overtime)",
                           "basketbal handicap bodov vrátane predĺženia; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0i-07": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "points"), None,
                           "total_points_(including_overtime)",
                           "basketbal počet bodov vrátane predĺženia; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0i-08": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "points", side="home"), None, None,
                           "basketbal domáci počet bodov vrátane predĺženia; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet bodov (vrátane predĺženia)"),
    "ufo:mtyp:0i-09": Rule(Semantics(TOTALS, 2, MATCH, OVERTIME, "points", side="away"), None, None,
                           "basketbal hostia počet bodov vrátane predĺženia; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet bodov (vrátane predĺženia)"),
    "ufo:mtyp:0i-0h": Rule(_H1WIN3, _1X2, "1st_half", "basketbal 1. polčas 1X2; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0i-0i": Rule(Semantics(DRAW_NO_BET, 2, "half1", REGULATION), _12, "1st_half:_draw_no_bet",
                           "basketbal 1. polčas stávka bez remízy; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0i-0j": Rule(Semantics(HANDICAP, 2, "half1", REGULATION, "points"), None, "1st_half:_handicap",
                           "basketbal 1. polčas handicap bodov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0i-0k": Rule(_PTS_H1_REG, None, "1st_half:_total_points",
                           "basketbal 1. polčas počet bodov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0i-0l": Rule(Semantics(TOTALS, 2, "half1", REGULATION, "points", side="home"), None, None,
                           "basketbal 1. polčas domáci počet bodov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet bodov v 1. polčase"),
    "ufo:mtyp:0i-0m": Rule(Semantics(TOTALS, 2, "half1", REGULATION, "points", side="away"), None, None,
                           "basketbal 1. polčas hostia počet bodov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet bodov v 1. polčase"),
    "ufo:mtyp:0i-0b": Rule(_Q1WIN3, _1X2, "1st_quarter", "basketbal 1. štvrtina 1X2; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0i-0c": Rule(_PTS_Q1_REG, None, "1st_quarter:_total_points",
                           "basketbal 1. štvrtina počet bodov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0i-1b": Rule(Semantics(HANDICAP, 2, "quarter1", REGULATION, "points"), None, "quarter_1:_handicap",
                           "basketbal 1. štvrtina handicap bodov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0i-0o": Rule(Semantics(TOTALS, 2, "quarter1", REGULATION, "points", side="home"), None, None,
                           "basketbal 1. štvrtina domáci počet bodov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet bodov v 1. štvrtine"),
    "ufo:mtyp:0i-0p": Rule(Semantics(TOTALS, 2, "quarter1", REGULATION, "points", side="away"), None, None,
                           "basketbal 1. štvrtina hostia počet bodov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet bodov v 1. štvrtine"),
    "ufo:mtyp:0i-0g": Rule(Semantics(COMBO, 9, parts=(_H1WIN3, _WIN3)), None, "half_time/full_time",
                           "basketbal polčas/zápas (riadny čas, 1/0/2); " + _SNAP_EVIDENCE, COMBO_NAMES),
    "ufo:mtyp:0i-0f": Rule(Semantics(COMBO, 6, parts=(_WIN3, _PTS_M_REG)), None, None,
                           "basketbal výsledok zápasu a počet bodov v zápase (riadny čas); " + _SNAP_EVIDENCE,
                           COMBO_NAMES),
    "ufo:mtyp:0i-02": Rule(Semantics(COMBO, 6, parts=(_H1WIN3, _PTS_H1_REG)), None, None,
                           "basketbal 1. polčas výsledok a počet bodov; " + _SNAP_EVIDENCE, COMBO_NAMES),
    "ufo:mtyp:0i-01": Rule(Semantics(COMBO, 6, parts=(_Q1WIN3, _PTS_Q1_REG)), None, None,
                           "basketbal 1. štvrtina výsledok a počet bodov; " + _SNAP_EVIDENCE, COMBO_NAMES),
    # hádzaná ufo:sprt:0y – všetko „v zápase“ = 60 min riadny čas (Herný plán § 15.2, § 14.11)
    "ufo:mtyp:0y-00": Rule(_WIN3_REG, _1X2, "match", "hádzaná 1X2 riadny čas; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-01": Rule(_DC_REG, _DC, "match_-_double_chance", "hádzaná dvojtip riadny čas; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-02": Rule(Semantics(DRAW_NO_BET, 2, MATCH, REGULATION), _12, "draw_no_bet",
                           "hádzaná stávka bez remízy riadny čas; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-04": Rule(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals"), None, "match:_handicap",
                           "hádzaná handicap gólov riadny čas; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0y-05": Rule(_GOALS_REG, None, "total_goals",
                           "hádzaná počet gólov v zápase riadny čas; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0y-06": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "goals", side="home"), None, None,
                           "hádzaná domáci počet gólov v zápase; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet gólov v zápase"),
    "ufo:mtyp:0y-07": Rule(Semantics(TOTALS, 2, MATCH, REGULATION, "goals", side="away"), None, None,
                           "hádzaná hostia počet gólov v zápase; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet gólov v zápase"),
    "ufo:mtyp:0y-0a": Rule(Semantics(COMBO, 9, parts=(_H1WIN3, _WIN3)), None, "half_time/full_time",
                           "hádzaná polčas/zápas (riadny čas); " + _SNAP_EVIDENCE, COMBO_NAMES),
    "ufo:mtyp:0y-09": Rule(Semantics(COMBO, 6, parts=(_WIN3, _GOALS_T)), None, None,
                           "hádzaná výsledok zápasu a počet gólov (riadny čas); " + _SNAP_EVIDENCE, COMBO_NAMES),
    "ufo:mtyp:0y-0c": Rule(_H1WIN3, _1X2, "1st_half", "hádzaná 1. polčas 1X2; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-0d": Rule(Semantics(DOUBLE_CHANCE, 3, "half1", REGULATION), _DC, "1st_half_-_double_chance",
                           "hádzaná 1. polčas dvojtip; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-0e": Rule(Semantics(DRAW_NO_BET, 2, "half1", REGULATION), _12, "1st_half:_draw_no_bet",
                           "hádzaná 1. polčas stávka bez remízy; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-0f": Rule(Semantics(HANDICAP, 2, "half1", REGULATION, "goals"), None, "1st_half:_handicap",
                           "hádzaná 1. polčas handicap gólov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0y-0g": Rule(_H1GOALS, None, "1st_half_total_goals",
                           "hádzaná 1. polčas počet gólov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0y-0i": Rule(_H2WIN3, _1X2, "2nd_half", "hádzaná 2. polčas 1X2; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0y-0j": Rule(Semantics(DRAW_NO_BET, 2, "half2", REGULATION), _12, "2nd_half:_draw_no_bet",
                           "hádzaná 2. polčas stávka bez remízy; " + _SNAP_EVIDENCE),
    # tenis ufo:sprt:0x – kanonická klasifikácia oddelená od cross-bookmaker pravidiel skreču (settlement.py)
    "ufo:mtyp:0x-01": Rule(_WIN2_NA, _12, "match", "tenis víťaz zápasu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0x-02": Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "games"), None, "handicap_games",
                           "tenis handicap gemov v zápase; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0x-03": Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "sets"), None, "handicap_sets",
                           "tenis handicap setov v zápase; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0x-04": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "games"), None, "total_games",
                           "tenis počet gemov v zápase; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0x-05": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "games", side="home"), None, None,
                           "tenis hráč 1 počet gemov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet gemov"),
    "ufo:mtyp:0x-06": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "games", side="away"), None, None,
                           "tenis hráč 2 počet gemov; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet gemov"),
    "ufo:mtyp:0x-0e": Rule(Semantics(WINNER, 2, "set1", NOT_APPLICABLE), _12, "1st_set",
                           "tenis víťaz 1. setu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0x-3o": Rule(Semantics(WINNER, 2, "set1", NOT_APPLICABLE), _12, "1st_set",
                           "tenis víťaz 1. setu (alternatívny typ ITF/WTA, 0 súvýskyt s 0x-0e); " + _SNAP_EVIDENCE),
    "ufo:mtyp:0x-0f": Rule(Semantics(HANDICAP, 2, "set1", NOT_APPLICABLE, "games"), None, "1stset:_handicap_games",
                           "tenis 1. set handicap gemov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0x-0g": Rule(Semantics(TOTALS, 2, "set1", NOT_APPLICABLE, "games"), None, "1st_set:_games_total",
                           "tenis 1. set počet gemov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0x-0i": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets"), None, "total_sets_in_match",
                           "tenis počet setov v zápase; " + _SNAP_EVIDENCE, OVER_UNDER),
    # volejbal ufo:sprt:0m – overené na produkčných snímkach (pôvodne len TYPE_NAME_RULES bez typových ID)
    "ufo:mtyp:0m-00": Rule(_WIN2_NA, _12, "match", "volejbal víťaz zápasu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0m-01": Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "sets"), None, "sets_handicap",
                           "volejbal handicap setov v zápase; " + _SNAP_EVIDENCE, TEAM_HANDICAP),
    "ufo:mtyp:0m-02": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points", side="home"), None, None,
                           "volejbal domáci počet bodov v zápase; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="home", suffix="počet bodov v zápase"),
    "ufo:mtyp:0m-07": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points", side="away"), None, None,
                           "volejbal hostia počet bodov v zápase; " + _SNAP_EVIDENCE,
                           OVER_UNDER, team="away", suffix="počet bodov v zápase"),
    "ufo:mtyp:0m-09": Rule(Semantics(WINNER, 2, "set1", NOT_APPLICABLE), _12, "1st_set",
                           "volejbal víťaz 1. setu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0m-0a": Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "points"), None, "points_handicap",
                           "volejbal handicap bodov v zápase; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0m-0b": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points"), None, "total_points",
                           "volejbal počet bodov v zápase; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0m-0c": Rule(Semantics(HANDICAP, 2, "set1", NOT_APPLICABLE, "points"), None, "1st_set_handicap_points",
                           "volejbal 1. set handicap bodov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0m-0d": Rule(Semantics(TOTALS, 2, "set1", NOT_APPLICABLE, "points"), None, "1st_set_total_points",
                           "volejbal 1. set počet bodov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0m-0f": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets"), None, "total_sets",
                           "volejbal počet setov v zápase; " + _SNAP_EVIDENCE, OVER_UNDER),
    # stolný tenis ufo:sprt:0j
    "ufo:mtyp:0j-00": Rule(_WIN2_NA, _12, "match", "stolný tenis víťaz zápasu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0j-02": Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "points"), None, "points_handicap",
                           "stolný tenis handicap bodov v zápase; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    "ufo:mtyp:0j-03": Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points"), None, "total_points",
                           "stolný tenis počet bodov v zápase; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0j-0a": Rule(Semantics(WINNER, 2, "set1", NOT_APPLICABLE), _12, "1st_set",
                           "stolný tenis víťaz 1. setu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:0j-0b": Rule(Semantics(TOTALS, 2, "set1", NOT_APPLICABLE, "points"), None, "1st_set_total_points",
                           "stolný tenis 1. set počet bodov; " + _SNAP_EVIDENCE, OVER_UNDER),
    "ufo:mtyp:0j-0c": Rule(Semantics(HANDICAP, 2, "set1", NOT_APPLICABLE, "points"), None, "1st_set:_handicap",
                           "stolný tenis 1. set handicap bodov; " + _SNAP_EVIDENCE, SIDE_HANDICAP),
    # e-športy (CS2 02, LoL 03, Overwatch 08, Valorant 23) – engine podporuje iba 2-cestného víťaza zápasu;
    # mapové/kolové trhy ostávajú v natívnej vrstve, kým Shared Core nerozšíri semantics.SPORTS["esports"].
    "ufo:mtyp:02-00": Rule(_WIN2_NA, None, "match",
                           "CS2 víťaz zápasu (výsledky = mená tímov); " + _SNAP_EVIDENCE, TEAM_NAMES),
    "ufo:mtyp:03-01": Rule(_WIN2_NA, _12, "match_winner", "LoL víťaz zápasu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:08-00": Rule(_WIN2_NA, _12, "match", "Overwatch víťaz zápasu; " + _SNAP_EVIDENCE),
    "ufo:mtyp:23-01": Rule(_WIN2_NA, _12, "match_winner", "Valorant víťaz zápasu; " + _SNAP_EVIDENCE),
}
# Známe, zámerne neklasifikované typy: špeciálne pravidlá alebo neoverené vyhodnotenie -> bez Semantics.
KNOWN_UNMAPPED: dict[str, str] = {
    "ufo:mtyp:0x-3t": "špeciálne pravidlo (vrátenie vkladu pri prehre 1:2) – nie je štandardný víťaz zápasu",
}
# Mapovanie podľa presného názvu (overené 3. 11. 2026 na webe, nie v HAR) – len pre tieto športy.
# Futbalový 2-cestný „Víťaz zápasu“ tu zámerne nie je (postup/predĺženie ≠ 1X2).
NAME_RULES: dict[str, dict[str, tuple[Rule, ...]]] = {
    "ufo:sprt:00": {"Výsledok zápasu": (Rule(_WIN3_REG, _1X2, None, "názov"), Rule(_WIN3_REG, _1X2_X, None, "názov"))},
    "ufo:sprt:0x": {"Víťaz zápasu": (Rule(_WIN2_NA, _12, None, "názov"),)},
    "ufo:sprt:0j": {"Víťaz zápasu": (Rule(_WIN2_NA, _12, None, "názov"),)},
    "ufo:sprt:0i": {
        "Výsledok zápasu": (Rule(_WIN3_REG, _1X2, None, "názov"), Rule(_WIN3_REG, _1X2_X, None, "názov")),
        "Víťaz zápasu": (Rule(_WIN2_OT, _12, None, "názov"),),
        "Víťaz zápasu (vrátane predĺženia)": (Rule(_WIN2_OT, _12, None, "názov"),),
    },
}
# Mapovanie podľa názvu TYPU trhu (názov trhu nesie aj čiaru): volejbal z produkčného zdroja. Žiadny
# volejbalový záznam nemáme, preto typové ID ani tvar výsledkov nie sú doložené – pri inom tvare, než
# čakáme, trh ostane bez významu. (názov typu, stačí začiatok?, pravidlo)
_VOLLEY = "žiadny volejbalový záznam"
TYPE_NAME_RULES: dict[str, tuple[tuple[str, bool, Rule], ...]] = {
    "ufo:sprt:0m": (
        ("Víťaz zápasu", False, Rule(_WIN2_NA, _12, None, _prod(208, _VOLLEY))),
        ("Víťaz 1. setu", False, Rule(Semantics(WINNER, 2, "set1", NOT_APPLICABLE), _12, None, _prod(220, _VOLLEY))),
        ("Počet bodov v zápase", False, Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points"), None, None,
                                             _prod(222, _VOLLEY), OVER_UNDER)),
        ("Počet setov v zápase", True, Rule(Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets"), None, None,
                                            _prod(226, _VOLLEY), OVER_UNDER)),
        ("Handicap setov v zápase", True, Rule(Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "sets"), None, None,
                                               _prod(243, _VOLLEY), TEAM_HANDICAP)),
    ),
}
UNVERIFIED = "typ trhu nie je overený"
_TEAM_LINE = re.compile(r"^(.+?)\s*\(?\s*([+-]?\d+(?:[.,]\d+)?)\s*\)?$")


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip().casefold()


def _rules(fx: fm.Fixture, m: fm.Market) -> tuple[tuple[Rule, ...] | None, str | None]:
    """-> (pravidlá, dôvod odmietnutia)."""
    rule = TYPE_RULES.get(m.market_type_id or "")
    if rule is not None:
        if rule.group and m.synthetic_group_key and m.synthetic_group_key != rule.group:
            return None, f"syntheticGroupKey {m.synthetic_group_key!r} ≠ {rule.group!r}"
        return (rule,), None
    rules = NAME_RULES.get(fx.sport_id or "", {}).get(m.name)
    if rules:
        return rules, None
    type_name = (m.market_type_name or "").replace("\xa0", " ").strip()
    for name, prefix, rule in TYPE_NAME_RULES.get(fx.sport_id or "", ()):
        if type_name == name or (prefix and type_name.startswith(name)):
            return (rule,), None
    return None, KNOWN_UNMAPPED.get(m.market_type_id or "", UNVERIFIED)


def _specifiers_ok(fx: fm.Fixture, m: fm.Market, rule: Rule) -> bool:
    """Povolené sú buď žiadne specifiers, alebo pri tímovom pravidle výhradne `{"teamId": <id>}` bez rozporu s účastníkmi."""
    if m.specifiers is None:
        return True
    if rule.team is None or not isinstance(m.specifiers, dict) or set(m.specifiers) != {"teamId"}:
        return False
    tid = m.specifiers.get("teamId")
    if not isinstance(tid, str) or not tid.strip():
        return False
    want_type = "HOME" if rule.team == "home" else "AWAY"
    other_type = "AWAY" if rule.team == "home" else "HOME"
    by_type = {p.type: p.id for p in fx.participants if p.type in ("HOME", "AWAY") and p.id}
    if want_type in by_type and by_type[want_type] != tid:
        return False
    if other_type in by_type and by_type[other_type] == tid:
        return False
    return True


def classify(fx: fm.Fixture, m: fm.Market) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, id výsledku -> rola, dôvod chýbajúceho významu)."""
    rules, why = _rules(fx, m)
    if not rules:
        return None, {}, why
    first = rules[0]
    if not _specifiers_ok(fx, m, first) or m.variant not in (None, "STANDARD"):
        return None, {}, "neznáme specifiers/variant"
    if first.semantics.unit == "corners" and fx.sport_id and SPORTS.get(fx.sport_id) != "soccer":
        return None, {}, "rohy podporované len pre futbal"
    if first.team:
        team = _norm(fx.home if first.team == "home" else fx.away)
        type_name = _norm(m.market_type_name).replace(": počet", " počet")
        prefix = _norm(first.prefix) if first.prefix else None
        suffix = _norm(first.suffix)
        if prefix:
            ok = type_name.startswith(f"{prefix} {team} ") and type_name.endswith(f" {suffix}")
        elif suffix == "počet gólov v tretine":
            # hokejové tretinové tímové góly: „<tím> počet gólov v <n>. tretine“ (obdobie z group)
            ok = re.match(rf"{re.escape(team)} počet gólov v \d\. tretine", type_name) is not None
        else:
            ok = type_name == f"{team} {suffix}"
        if not team or _norm(fx.home) == _norm(fx.away) or not ok:
            return None, {}, "názov typu trhu nesedí s tímom zápasu"
    if first.shape in (PERIOD_NAMES, PERIOD_OVER_UNDER, PERIOD_TEAM, PERIOD_HANDICAP):
        period = _period(m)
        if period is None:
            return None, {}, "obdobie v syntheticGroupKey nie je známe"
        if first.shape == PERIOD_HANDICAP:
            return _side_handicap(m, replace(first, semantics=replace(first.semantics, period=period)))
        if first.shape in (PERIOD_OVER_UNDER, PERIOD_TEAM):
            return _over_under(m, replace(first, semantics=replace(first.semantics, period=period)))
        names = [o.name for o in m.outcomes]
        rule = next((r for r in rules if set(names) == set(r.roles)), None)
        if rule is None or len(set(names)) != len(names):
            return None, {}, "neočakávaná sada výsledkov"
        return replace(rule.semantics, period=period), {o.id: rule.roles[o.name] for o in m.outcomes}, None
    if first.shape == OVER_UNDER:
        return _over_under(m, first)
    if first.shape == SIDE_HANDICAP:
        return _side_handicap(m, first)
    if first.shape == TEAM_HANDICAP:
        return _team_handicap(fx, m, first)
    if first.shape == TEAM_NAMES:
        return _team_names(fx, m, first)
    if first.shape == TEAM_NAMES_3WAY:
        return _team_names_3way(fx, m, first)
    if first.shape == EURO_HANDICAP:
        return _euro_handicap(m, first)
    if first.shape == COMBO_NAMES:
        return _combo(m, first)
    if first.shape == INTERVAL:
        return _interval(m, first)
    names = [o.name for o in m.outcomes]
    if len(set(names)) != len(names):
        return None, {}, "neočakávaná sada výsledkov"
    name_set = set(names)
    for r in rules:
        role_maps = (r.roles, _1X2_X) if r.roles is _1X2 else (r.roles,)
        for rmap in role_maps:
            if rmap is not None and name_set == set(rmap):
                return r.semantics, {o.id: rmap[o.name] for o in m.outcomes}, None
    return None, {}, "neočakávaná sada výsledkov"

def _period(m: fm.Market) -> str | None:
    """Obdobie z prvého slova syntheticGroupKey („1st_period_-_total_goals“ -> period1)."""
    parts = (m.synthetic_group_key or "").split("_")
    return PERIODS.get(parts[0] + "_" + parts[1]) if len(parts) > 1 else None


def _euro_handicap(m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """„Handicap v zápase H:A“ (00-61): 3 výsledky 1/0/2, čiara domácich = H−A.
    Orientácia: „0:1“ má cenu „2“ rovnakú ako dvojtip X2 v riadnom čase (detail_1xn-014 obe 1,32)."""
    hit = _EURO_NAME.search(_norm(m.market_type_name))
    if hit is None or len(hit.group(1)) > 9 or len(hit.group(2)) > 9:
        return None, {}, "európsky handicap: rozmer nie je v názve typu"
    names = [o.name for o in m.outcomes]
    if set(names) != set(rule.roles) or len(names) != len(set(names)):
        return None, {}, "neočakávaná sada výsledkov"
    line = float(int(hit.group(1)) - int(hit.group(2)))
    if not math.isfinite(line):
        return None, {}, "európsky handicap: neplatný rozmer"
    return replace(rule.semantics, line=line), {o.id: rule.roles[o.name] for o in m.outcomes}, None


# Tvar názvu výsledku kombinovaného trhu: (regex s skupinami, index časti pravidla pre každú skupinu;
# None = skupina nesie čiaru totálov). „Áno|Ano|Nie“ prijímame v oboch hláskovaniach (záznamy
# detail_1xn-014/027 obsahujú obe podoby tých istých typov). Skupiny sú v poradí stávkovky;
# roly sa skladajú v kanonickom poradí častí pravidla (00-1k: „Áno/+ 2.5“ -> „over+yes“;
# 00-1n: „2/0“ -> „away+draw“ = hosťia v polčase, remíza v zápase).
_W = r"([012X])"
_B = r"(Áno|Ano|Nie)"
_SGN = r"([+-])"
COMBO_SHAPES: dict[str, tuple[str, tuple[int | None, ...]]] = {
    "ufo:mtyp:00-1l": (rf"^{_W}/{_SGN} {_LINE}$", (0, 1, None)),
    "ufo:mtyp:0w-0c": (rf"^{_W}/{_SGN} {_LINE}$", (0, 1, None)),
    "ufo:mtyp:00-20": (rf"^{_W}/{_SGN}$", (0, 1)),
    "ufo:mtyp:00-1j": (rf"^{_W}/{_B}$", (0, 1)),
    "ufo:mtyp:00-2q": (rf"^{_W}/{_B}$", (0, 1)),
    "ufo:mtyp:00-1k": (rf"^{_B}/{_SGN} {_LINE}$", (1, 0, None)),     # názov: btts, totály, čiara
    "ufo:mtyp:00-26": (rf"^{_B}/{_B}$", (0, 1)),
    "ufo:mtyp:00-1n": (rf"^{_W}/{_W}$", (0, 1)),
    "ufo:mtyp:00-2v": (rf"^{_W}/{_W} a {_SGN}{_LINE}$", (0, 1, 2, None)),
    "ufo:mtyp:0i-0g": (rf"^{_W}/{_W}$", (0, 1)),
    "ufo:mtyp:0i-0f": (rf"^{_W}/{_SGN}$", (0, 1)),
    "ufo:mtyp:0i-02": (rf"^{_W}/{_SGN}$", (0, 1)),
    "ufo:mtyp:0i-01": (rf"^{_W}/{_SGN}$", (0, 1)),
    "ufo:mtyp:0y-0a": (rf"^{_W}/{_W}$", (0, 1)),
    "ufo:mtyp:0y-09": (rf"^{_W}/{_SGN}$", (0, 1)),
}

def _role_of(part: Semantics, token: str) -> str | None:
    """Role jednej časti z tokenu názvu výsledku (1/0/2/X, Áno/Ano/Nie, +/−); neznámy token = None."""
    if part.family == WINNER:
        return _COMBO_W.get(token)
    if part.family == BTTS:
        return _COMBO_B.get(token)
    if part.family == TOTALS:
        return {"+": "over", "-": "under"}.get(token)
    return None


def _combo(m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """Význam a roly kombinovaného trhu z názvov výsledkov; fail closed pri neznámom tvare.

    Každý názov výsledku musí presne sedieť na tvar typu. Roly sa skladajú v kanonickom poradí
    častí (ďalšia skupina = čiara totálov). Celá čiara = odmietnutie: skončila by vrátením
    vkladu a kontrakt kombinovaného trhu polovičnú čiaru vyžaduje. Neúplná ponuka (00-2v
    vynecháva nemožné kombinácie) neznamená chybu: roly sú podmnožinou súčinu a arbitráž
    taký trh nevyhodnotí, kým nie je ponuka celá."""
    shape = COMBO_SHAPES.get(m.market_type_id or "")
    if shape is None:
        return None, {}, UNVERIFIED
    pattern, group_parts = shape
    parts = rule.semantics.parts
    roles: dict[str, str] = {}
    lines: set[float] = set()
    for o in m.outcomes:
        hit = re.match(pattern, o.name.replace("\xa0", " "))
        if hit is None or len(hit.groups()) != len(group_parts):
            return None, {}, "neočakávaná sada výsledkov"
        by_part: dict[int, str | None] = {}
        line: float | None = None
        for g, index in zip(hit.groups(), group_parts):
            if index is None:
                line = float(g.replace(",", "."))
                if not math.isfinite(line) or line < 0:
                    return None, {}, "neplatná čiara výsledku"
            else:
                by_part[index] = _role_of(parts[index], g)
        if line is not None:
            lines.add(line)
        if len(by_part) != len(parts) or None in by_part.values():
            return None, {}, "neočakávaná sada výsledkov"
        role = "+".join(by_part[i] for i in range(len(parts)))
        if role in roles.values():
            return None, {}, "duplicitné roly"
        roles[o.id] = role
    if any(p.family == TOTALS for p in parts):
        if not lines and len(group_parts) < len(parts) + 1:
            # 00-20: čiara totálov je len v názve trhu („…počet gólov 1.5“)
            hit = re.search(rf" {_LINE}$", (m.name or "").replace("\xa0", " "))
            if hit is None:
                return None, {}, "čiara nie je v názve trhu"
            title_line = float(hit.group(1).replace(",", "."))
            if not math.isfinite(title_line) or title_line < 0:
                return None, {}, "neplatná čiara v názve trhu"
            lines.add(title_line)
        if len(lines) != 1:
            return None, {}, "výsledky nesú rôzne alebo nepolové čiary"
        sole = next(iter(lines))
        if not math.isfinite(sole) or sole < 0 or (2 * sole) % 2 != 1:
            return None, {}, "výsledky nesú rôzne alebo nepolové čiary"
        if not set(roles.values()) <= set(rule.semantics.roles()):
            return None, {}, "roly nezodpovedajú častiam"
        parts = tuple(replace(p, line=sole) if p.family == TOTALS else p for p in parts)
    return replace(rule.semantics, parts=parts), roles, None


def _side_handicap(m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """Výsledky „1 (+1.5)“ / „2 (-1.5)“: strana podľa čísla, čiara z params.handicap."""
    roles: dict[str, str] = {}
    lines: dict[str, float] = {}
    for o in m.outcomes:
        side_num, hc = o.params.get("side"), o.params.get("handicap")
        who = {"1": "home", "2": "away"}.get(side_num or "")
        if who is None or hc is None or who in lines:
            return None, {}, "neočakávané výsledky handicapu"
        roles[o.id], lines[who] = who, float(hc)
    return _handicap(m, rule, roles, lines)


def _team_handicap(fx: fm.Fixture, m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """Výsledky „Tím (-1.5)“ / „Tím +1.5“: stranu určí presná zhoda názvu tímu so zápasom."""
    teams = {_norm(fx.home): "home", _norm(fx.away): "away"}
    if len(teams) != 2 or "" in teams:
        return None, {}, "tímy zápasu sa nedajú rozlíšiť"
    roles: dict[str, str] = {}
    lines: dict[str, float] = {}
    for o in m.outcomes:
        hit = _TEAM_LINE.match(_norm(o.name))
        who = teams.get(hit.group(1)) if hit else None
        if who is None or who in lines:
            return None, {}, "neočakávané výsledky handicapu"
        roles[o.id], lines[who] = who, float(hit.group(2).replace(",", "."))
    return _handicap(m, rule, roles, lines)


def _team_names(fx: fm.Fixture, m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """2-cestný víťaz s názvami tímov namiesto „1“/„2“ (napr. CS2 02-00): presná zhoda mien, fail closed."""
    teams = {_norm(fx.home): "home", _norm(fx.away): "away"}
    if len(teams) != 2 or "" in teams or len(m.outcomes) != 2:
        return None, {}, "tímy zápasu sa nedajú rozlíšiť"
    roles: dict[str, str] = {}
    for o in m.outcomes:
        who = teams.get(_norm(o.name))
        if who is None or who in roles.values():
            return None, {}, "neočakávaná sada výsledkov"
        roles[o.id] = who
    if set(roles.values()) != {"home", "away"}:
        return None, {}, "neočakávaná sada výsledkov"
    return rule.semantics, roles, None


def _team_names_3way(fx: fm.Fixture, m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    """3-cestný trh s menami tímov a pevným označením remízy (napr. 00-0p: domáci/Rovnako/hostia)."""
    draw_map = {_norm(k): v for k, v in (rule.roles or {}).items()}
    teams = {_norm(fx.home): "home", _norm(fx.away): "away"}
    if len(teams) != 2 or "" in teams or len(m.outcomes) != 3 or set(teams) & set(draw_map):
        return None, {}, "tímy zápasu sa nedajú rozlíšiť"
    lookup = {**teams, **draw_map}
    roles: dict[str, str] = {}
    for o in m.outcomes:
        who = lookup.get(_norm(o.name))
        if who is None or who in roles.values():
            return None, {}, "neočakávaná sada výsledkov"
        roles[o.id] = who
    if set(roles.values()) != {"home", "draw", "away"}:
        return None, {}, "neočakávaná sada výsledkov"
    return rule.semantics, roles, None

def _handicap(m: fm.Market, rule: Rule, roles: dict[str, str],
              lines: dict[str, float]) -> tuple[Semantics | None, dict[str, str], str | None]:
    if (set(lines) != {"home", "away"}
            or not (math.isfinite(lines["home"]) and math.isfinite(lines["away"]))
            or lines["home"] != -lines["away"]):
        return None, {}, "handicap strán nie je zrkadlový"
    if m.params.get("line") is not None and m.params["line"] != lines["home"]:
        return None, {}, "čiara v názve trhu ≠ handicap domácich"
    return replace(rule.semantics, line=lines["home"] + 0.0), roles, None


def _over_under(m: fm.Market, rule: Rule) -> tuple[Semantics | None, dict[str, str], str | None]:
    roles: dict[str, str] = {}
    lines = set()
    for o in m.outcomes:
        side, line = o.params.get("direction"), o.params.get("line")
        if (side not in ("over", "under") or line is None
                or not math.isfinite(line) or line < 0 or side in roles.values()):
            return None, {}, "neočakávané výsledky over/under"
        roles[o.id] = side
        lines.add(line)
    if set(roles.values()) != {"over", "under"} or len(lines) != 1:
        return None, {}, "chýba strana alebo rôzne čiary"
    line = lines.pop()
    if m.params.get("line") is not None and m.params["line"] != line:
        return None, {}, "čiara v názve trhu ≠ čiara výsledkov"
    return replace(rule.semantics, line=float(line)), roles, None


def _selection(o: fm.Outcome, role: str | None, confirmed_at: float | None = None) -> Selection:
    extra = {k: v for k, v in (("display_type", o.display_type), ("raw_odds", o.raw_odds if o.odds is None else None),
                               ("option_type_id", o.option_type_id), ("long_name", o.long_name)) if v is not None}
    # všetko okrem OPEN sa nedá staviť; neznámy stav sa zachová v extra a správa sa ako pozastavený
    if confirmed_at is not None and o.available:
        # Dôkaz pozorovania: čas prijatia surovej odpovede nesúcej tento OPEN kurz+ID (pred merge).
        extra["confirmed_at"] = confirmed_at
    return Selection(o.id, o.name, o.odds, OPEN if o.display_type == fm.OPEN else SUSPENDED, role, extra)


def prematch_priority(fx: fm.Fixture, markets: tuple[fm.Market, ...]) -> tuple[str, float | None]:
    """Potenciál trhu bez ohľadu na stav kurzu, vek, identitu či ponuku druhej stávkovky."""
    sport = SPORTS.get(fx.sport_id or "")
    if sport not in semantics.SPORTS:
        return "unsupported_sport", None
    relevant = False
    oldest_detail = None
    for m in markets:
        sem, _, _ = _market_classification(fx, m)
        if sem is not None and semantics.engine_market(sport, sem)[0] is not None:
            relevant = True
            if m.endpoint == "detail" and (oldest_detail is None or m.received_at < oldest_detail):
                oldest_detail = m.received_at
    return ("relevant" if relevant else "unsupported_markets"), oldest_detail

def _sample_semantics_for_rule(rule: Rule) -> Semantics:
    """Doplní reprezentatívnu polovičnú čiaru / obdobie do šablóny pravidla pre test engine_market."""
    sem = rule.semantics
    if rule.shape in (PERIOD_NAMES, PERIOD_OVER_UNDER, PERIOD_TEAM, PERIOD_HANDICAP) and sem.period == MATCH:
        sem = replace(sem, period="half1")
    if sem.family in (HANDICAP, TOTALS) and sem.line is None:
        sem = replace(sem, line=0.5)
    elif sem.family == COMBO and sem.parts:
        parts = tuple(replace(p, line=0.5) if (p.family in (HANDICAP, TOTALS) and p.line is None) else p
                      for p in sem.parts)
        sem = replace(sem, parts=parts)
    return sem


def _rule_engine_eligible(sport_id: str, type_id: str) -> bool:
    """True, ak `type_id` má overené pravidlo v `TYPE_RULES` a pre daný šport prejde `semantics.engine_market`."""
    sport = SPORTS.get(sport_id or "")
    if sport not in semantics.SPORTS:
        return False
    rule = TYPE_RULES.get(type_id)
    if rule is None:
        return False
    sample = _sample_semantics_for_rule(rule)
    if rule.shape in (PERIOD_NAMES, PERIOD_OVER_UNDER, PERIOD_TEAM, PERIOD_HANDICAP):
        spec = semantics.SPORTS[sport]
        if not spec.periods:
            return False
        sample = replace(sample, period=next(iter(spec.periods)))
    return semantics.engine_market(sport, sample)[0] is not None


def useful_overview_types(sport_id: str, codebook_types: Iterable[str]) -> tuple[str, ...]:
    """Dynamicky odvodí užitočné `marketTypeIds` pre typovaný prehľad z aktívnych `TYPE_RULES` a športu.

    Zachová poradie z codebooku; neudržiava samostatný ručne kopírovaný zoznam.
    """
    return tuple(tid for tid in codebook_types if _rule_engine_eligible(sport_id, tid))


def review_evidence(entries: Iterable[tuple[fm.Fixture, str | None, Iterable[fm.Market]]], *,
                    limit: int = 200) -> list[dict]:
    """Zoskupené, ohraničené natívne dôkazy pre neklasifikované / sporné trhy (C12 Review Queue).

    Zoskupuje podľa `(sport_id, market_type_id, period_hint, reason)` – nevytvára položku na každý zápas.
    """
    groups: dict[tuple[str, str, str, str], dict] = {}
    for entry in entries:
        if hasattr(entry, "fixture"):
            fx, markets = entry.fixture, entry.markets
        else:
            fx, _league, markets = entry
        sport_id = fx.sport_id or ""
        sport = SPORTS.get(sport_id)
        if sport not in semantics.SPORTS:
            continue
        for m in markets:
            sem, _, note = _market_classification(fx, m)
            if sem is not None:
                continue
            tid = m.market_type_id or ""
            period = _period(m) or (m.synthetic_group_key or "match")
            reason = note or UNVERIFIED
            key = (sport_id, tid, period, reason)
            item = groups.get(key)
            if item is None:
                raw_labels = [o.name for o in m.outcomes[:6]]
                rep_odds = {o.name: o.odds for o in m.outcomes[:6] if o.odds is not None}
                item = {
                    "category": "market_classification",
                    "dedup_key": f"market_classification:FortunaSK:{sport}:{tid}:{period}:{reason}",
                    "bookmaker": "FortunaSK",
                    "sport_id": sport_id,
                    "sport": sport,
                    "type_id": tid,
                    "type_name": m.market_type_name,
                    "period": period,
                    "raw_labels": raw_labels,
                    "representative_odds": rep_odds,
                    "reason": reason,
                    "occurrences": 0,
                    "_fixtures": set(),
                }
                groups[key] = item
            item["occurrences"] += 1
            item["_fixtures"].add(fx.id)
    ordered = sorted(groups.values(), key=lambda r: (-r["occurrences"], r["sport"], r["type_id"]))[:max(1, limit)]
    out = []
    for item in ordered:
        row = dict(item)
        row["fixtures_seen"] = len(row.pop("_fixtures"))
        out.append(row)
    return out


def _market_classification(fx: fm.Fixture, m: fm.Market) -> tuple[Semantics | None, dict[str, str], str | None]:
    if m.fixture_id != fx.id:
        return None, {}, "trh iného zápasu"
    if fx.id.startswith(("ufo:otrt:", "ufo:race:")):
        return None, {}, "vyhodnotenie nezápasovej ponuky neoverené"
    if len({o.id for o in m.outcomes}) != len(m.outcomes):
        return None, {}, "duplicitné ID výsledkov"
    return classify(fx, m)


def market(fixture: fm.Fixture, m: fm.Market, confirmed_at: float | None = None,
           max_age: float | None = None, *, live: bool = False) -> Market:
    sem, roles, note = _market_classification(fixture, m)
    extra = {k: v for k, v in (("type_name", m.market_type_name), ("kind", m.kind), ("variant", m.variant),
                               ("specifiers", m.specifiers), ("group", m.synthetic_group_key),
                               ("overview", m.overview)) if v is not None}
    seen_sids: set[str] = set()
    unique_outcomes = []
    for o in m.outcomes:
        if o.id in seen_sids:
            continue
        seen_sids.add(o.id)
        unique_outcomes.append(o)
    stamp = _selection_time(m, live)
    return Market(m.id, m.name, tuple(_selection(o, roles.get(o.id) if sem else None, stamp)
                                      for o in unique_outcomes),
                  type_id=m.market_type_id, semantics=sem, note=note, observed_at=m.received_at,
                  transport=f"{m.source}:{m.endpoint}", confirmed_at=confirmed_at, max_age=max_age, extra=extra)


def _closed_reason(fx: fm.Fixture, markets: tuple[fm.Market, ...], live: bool) -> str | None:
    """Prečo sa na zápas nedá staviť, hoci ho zdroj ešte drží. Neznámy stav (None) sa berie ako otvorený –
    rovnako ako v `fortuna.live.LiveSync`; všetko iné než ACTIVE zatvára."""
    if fx.status is not None and fx.status != ACTIVE:
        return f"status_{fx.status}"
    if fx.has_markets is False:
        return "has_markets_false"
    if not live and (fx.kind == LIVE_KIND or any(m.kind == LIVE_KIND for m in markets)):
        return "kind_live"                  # predzápasový zdroj drží zápas, ktorý Fortuna už vedie ako LIVE
    return None


def _safe_start_sec(start_ms: int | None) -> float | None:
    if start_ms is None or isinstance(start_ms, bool) or not isinstance(start_ms, int):
        return None
    try:
        sec = start_ms / 1000
    except OverflowError:
        return None
    return sec if math.isfinite(sec) else None


def _sportradar_ref(ids: tuple) -> dict[str, str]:
    for val in ids:
        if type(val) is int and 0 < val < 10**18:
            return {"sportradar": str(val)}
        if isinstance(val, str) and val.strip():
            return {"sportradar": val.strip()}
    return {}


def _selection_time(m: fm.Market, live: bool) -> float | None:
    """Dôkazom je iba čas prijatia surovej PREMATCH odpovede, ktorá niesla výbery."""
    live = live or m.kind == LIVE_KIND or m.source == fm.WS or m.endpoint.startswith("ws")
    at = m.received_at
    return at if not live and type(at) in (int, float) and math.isfinite(at) and at > 0 else None


def fixture(fx: fm.Fixture, league: str | None, markets: Iterable[fm.Market], *, live: bool, confirmed_at: float,
            max_age: float, complete: bool = True, source: str = fm.REST,
            market_time: Callable[[fm.Market], tuple[float | None, float | None]] | None = None,
            score: str | None = None, clock: str | None = None,
            previous: tuple[tuple[fm.Market, ...], tuple[Market, ...]] | None = None) -> Fixture:
    """`market_time(trh) -> (confirmed_at, max_age)` pre zdroje, ktoré trhy potvrdzujú v inom rytme než
    zápas (PREMATCH prehľad vs. detail); None = platí potvrdenie zápasu.
    `previous` je dvojica pôvodných a namapovaných trhov v rovnakom poradí pre tú istú hlavičku PREMATCH."""
    seen_mids: set[str] = set()
    dedup_markets: list[fm.Market] = []
    for m in markets:
        if m.id in seen_mids:
            continue
        seen_mids.add(m.id)
        dedup_markets.append(m)
    markets = tuple(dedup_markets)

    def mapped_markets():
        native, mapped = previous or ((), ())
        for i, m in enumerate(markets):
            at, age = market_time(m) if market_time else (None, None)
            # Prehľad ponecháva nezmenené objekty detailu. ID, cena ani zhodný čas samy nestačia.
            if i < len(native) and native[i] is m:
                old = mapped[i]
                if old.confirmed_at == at and old.max_age == age:
                    yield old
                    continue
            yield market(fx, m, at, age, live=live)

    sport = SPORTS.get(fx.sport_id or "")
    closed = _closed_reason(fx, markets, live)
    esport_game = ESPORT_GAMES.get(fx.sport_id or "")
    srl = fm.is_srl_fixture(fx, league=league)
    # `totalMarketCount` je v záznamoch iba 0/1 (príznak ponuky), nie počet trhov – nesie sa len ako provenance
    extra = {k: v for k, v in (("category_id", fx.category_id), ("kind", fx.kind), ("status", fx.status),
                               ("has_markets", fx.has_markets), ("closed_reason", closed),
                               ("total_market_count", fx.total_market_count),
                               ("sportradar_ids", list(fx.sportradar_ids) or None),
                               ("esport_game", esport_game),
                               ("srl", True if srl else None)) if v is not None}
    roles = {p.type: p.id for p in fx.participants if p.type in ("HOME", "AWAY")}
    pair = (roles.get("HOME"), roles.get("AWAY"))
    ambiguous_roles = bool(fx.home and fx.away and (len(fx.participants) != 2 or (pair[0] and pair[0] == pair[1])))
    ok_url, _url_err = deeplink.validate_bookmaker_url(fx.link, FORTUNA_DEEP_LINK.allowed_domains)
    validated_url = fx.link if ok_url else None
    return Fixture(
        id=fx.id, name=fx.name, sport_raw=fx.sport_id or fx.sport_seo or "unknown", confirmed_at=confirmed_at,
        max_age=max_age,
        markets=tuple(mapped_markets()),
        sport=sport, competition=league or fx.tournament_seo or "", competition_id=fx.tournament_id,
        home=fx.home, away=fx.away, start=_safe_start_sec(fx.start_ms), live=live,
        status=SUSPENDED if closed else OPEN,
        complete=complete, observed_at=fx.received_at, url=validated_url,
        participant_ids=pair if any(pair) and not ambiguous_roles else None, identity_conflict=ambiguous_roles,
        score=score if sport in SCORE_SPORTS else None, clock=clock, extra=extra,
        # Menný priestor `sportradar` je overený reálnym zberom 23. 11. 2026 (docs/matching-learning-
        # validation.md §2): každé spoločné ID s Tipos StatisticsExternalId malo rovnaký šport aj presný
        # začiatok a zhodných účastníkov. Kotvy aj tak prechádzajú sanity vetom (anchors._decide).
        # V záznamoch nesie každý zápas práve jedno ID (72/80, žiadne s viacerými – recorded()).
        refs=_sportradar_ref(fx.sportradar_ids))
