"""Natívne ID stávok a tipov sa zachovajú; nepodložený význam zostáva bez exportu do arbitráže."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Iterable

from ...ingestion.contract import (BTTS, CLOSED, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH,
                                   NOT_APPLICABLE, ODD_EVEN, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS,
                                   WINNER, ContractError, Fixture, Market, Selection, Semantics, interval_role,
                                   valid_price)
from ...ingestion.deeplink import validate_bookmaker_url
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy

PRE_MAX_AGE = 120.0                          # historický/legacy základ; smerodajná je PrematchFreshnessPolicy (C2)
ALLOWED_DOMAINS = ("www.nike.sk", "nike.sk")
SPORTS = {
    "/futbal": "soccer", "/hokej": "icehockey", "/tenis": "tennis", "/basketbal": "basketball",
    "/hadzana": "handball", "/volejbal": "volleyball", "/stolny-tenis": "tabletennis",
    "/efutbal": "esports", "/ehokej": "esports", "/ebasketbal": "esports", "/eamericky-futbal": "esports",
    "/counter-strike": "esports", "/dota-2": "esports", "/league-of-legends": "esports", "/valorant": "esports",
}
ESPORT_GAMES = {
    "/counter-strike": "cs2",
    "/dota-2": "dota2",
    "/league-of-legends": "lol",
    "/valorant": "valorant",
    "/efutbal": "efootball",
    "/ehokej": "ehockey",
    "/ebasketbal": "ebasketball",
    "/eamericky-futbal": "eamerican_football",
}
_SRL_RE = re.compile(r"(?:\bSRL\b|simulated\s+reality|\bSR\s+League\b)", re.IGNORECASE)
PLAN = "https://prod-static.nike.sk/nike/cms_uploads/HP-KS_1.7.2025.pdf"
# Herný plán Niké 000836/2026, účinnosť 1. 12. 2026 – autoritatívny zdroj pravidiel pre nové športy
# (odkaz overený v evidence NIKE-MARKET-CLASSIFICATION; futbalové RULES vyššie citujú staršiu v1.7.2025).
PLAN2026 = "https://prod-static.nike.sk/nike/cms_uploads/7cf15d42_herny_plan_nike_2026.pdf"
_RESULT = {"49": "home", "88": "draw", "50": "away"}
_DOUBLE = {"52": "1X", "51": "12", "53": "X2"}
_TEAMS = {"49": "home", "50": "away"}
_TOTAL = {"49": "under", "50": "over"}
_GOAL = {"49": "yes", "50": "no"}
_ODD_EVEN = {"49": "even", "50": "odd"}    # 49='pár' (vrátane 0:0) -> even, 50='nepár' -> odd
_HTFT_ROLES = {
    "49": "home+home", "50": "home+draw", "51": "home+away",
    "52": "draw+home", "53": "draw+draw", "54": "draw+away",
    "55": "away+home", "56": "away+draw", "57": "away+away",
}
_W3_TOT_ROLES = {
    "49": "home+under", "50": "home+over",
    "51": "draw+under", "52": "draw+over",
    "53": "away+under", "54": "away+over",
}
_W3_BTTS_ROLES = {
    "49": "home+yes", "50": "home+no",
    "51": "draw+yes", "52": "draw+no",
    "53": "away+yes", "54": "away+no",
}
_TOT_BTTS_ROLES = {
    "49": "under+yes", "50": "over+yes",
    "51": "under+no", "52": "over+no",
}
_MARGIN_ROLES = {
    "88": "0:0",
    "49": "1:1", "50": "2:2", "51": "3:",
    "52": "-1:-1", "53": "-2:-2", "54": ":-3",
}
_W3_PART = Semantics(WINNER, 3, MATCH, REGULATION)
_H1_W3_PART = Semantics(WINNER, 3, "half1", REGULATION)
_GOALS_PART = Semantics(TOTALS, 2, MATCH, REGULATION, "goals")
_BTTS_PART = Semantics(BTTS, 2, MATCH, REGULATION)
_TRAILING_NUMBER = re.compile(r"\s([+-]?\d+(?:[.,]\d+)?)$")
_RANGE_INT = re.compile(r"^(\d+)(?:\s*-\s*(\d+)|\+)?$")
# Príznaky v `extras`, ktoré nemenia vyhodnotenie trhu (len zakazujú cashout) – nie sú špeciál/variant.
_BENIGN_EXTRAS = frozenset({"CASH_IN_FORBIDDEN"})


@dataclass(frozen=True, slots=True)
class Rule:
    family: str
    roles: dict[str, str]
    evidence: str
    period: str = MATCH
    side: str | None = None
    double: bool | str = False             # True = kompletný dvojtip 51/52/53; "partial" = neúplná sada (bez 51)
    scope: str = REGULATION
    unit: str | None = None                # TOTALS/HANDICAP/RANGE/MARGIN bez unit v pravidle = goals (futbal)
    half_only: bool = False                # True: len polové čiary – celá čiara nemá dôkaz vrátenia (push)
    parts: tuple[Semantics, ...] = ()      # COMBO: kanonické poradie častí (čiaru totálov doplní _semantics)
    exact_header: str | None = None        # voliteľná kontrola presnej hlavičky (casefold)


_OUTCOME = f"{PLAN} §8.2.1–2, §15.1; natívne kódy tipov"
_OUTCOME_H2 = f"{_OUTCOME}; `markets[].name` záznamu: 374 = '2.polčas'"
_DNB = f"{PLAN} §14 bod 10: pri remíze je výherný kurz 1,00"
_DNB_H1 = f"{_DNB}; `markets[].name` záznamu: 657 = 'Bez remízy 1.pol.'"
_DNB_H2 = f"{_DNB}; `markets[].name` záznamu: 658 = 'Bez remízy 2.pol.'"
_GOALS = f"{PLAN} §15.1; betParams a popis tipov dokazujú čiaru a rozsah"
_GOALS_H1 = f"{_GOALS}; `markets[].name` záznamu: 507 = 'Počet gólov 1.polčas'"
_GOALS_H2 = f"{_GOALS}; `markets[].name` záznamu: 508 = 'Počet gólov 2. polčas'"
_TEAM_HOME = f"{_GOALS}; `markets[].name` záznamu: 623 = 'Počet gólov dom.'"
_TEAM_AWAY = f"{_GOALS}; `markets[].name` záznamu: 624 = 'Počet gólov hos.'"
_TEAM_H1 = f"{_GOALS}; `markets[].name` záznamu: 4393/4396 = '1.polčas počet gólov prvý/druhý tím'"
_TEAM_H2 = f"{_GOALS}; `markets[].name` záznamu: 4395/4397 = '2.polčas počet gólov prvý/druhý tím'"
_AH = f"{PLAN} §14.3; betParams a opačné čiary účastníkov"
RULES = {
    "361": Rule(WINNER, _RESULT, _OUTCOME, double=True),
    "374": Rule(WINNER, _RESULT, _OUTCOME_H2, "half2", double=True),
    "223": Rule(WINNER, _RESULT, _OUTCOME, "half1", double=True),
    "627": Rule(DRAW_NO_BET, _TEAMS, _DNB),
    "657": Rule(DRAW_NO_BET, _TEAMS, _DNB_H1, "half1"),
    "658": Rule(DRAW_NO_BET, _TEAMS, _DNB_H2, "half2"),
    "122": Rule(BTTS, _GOAL, _GOALS),
    "168": Rule(BTTS, _GOAL, f"{PLAN2026} §15.1; hlavička záznamu „Obaja dajú gól 1.pol.“; 1. polčas, riadny hrací čas", "half1"),
    "169": Rule(BTTS, _GOAL, f"{PLAN2026} §15.1; hlavička záznamu „Obaja dajú gól 2.pol.“; 2. polčas, riadny hrací čas", "half2"),
    "3675": Rule(TOTALS, _TOTAL, _GOALS),
    "507": Rule(TOTALS, _TOTAL, _GOALS_H1, "half1"),
    "508": Rule(TOTALS, _TOTAL, _GOALS_H2, "half2"),
    "623": Rule(TOTALS, _TOTAL, _TEAM_HOME, side="home"),
    "624": Rule(TOTALS, _TOTAL, _TEAM_AWAY, side="away"),
    "4393": Rule(TOTALS, _TOTAL, _TEAM_H1, "half1", side="home"),
    "4396": Rule(TOTALS, _TOTAL, _TEAM_H1, "half1", side="away"),
    "4395": Rule(TOTALS, _TOTAL, _TEAM_H2, "half2", side="home"),
    "4397": Rule(TOTALS, _TOTAL, _TEAM_H2, "half2", side="away"),
    "458": Rule(HANDICAP, _TEAMS, _AH),
    # Futbalové kombinované, rozpätia a víťazný rozdiel: overené na prematch.json.gz (max |ΔP| <= 0,041
    # voči samostatným 361/223/122/3675; natívne kódy tipov aj text výberov sedia 1:1).
    "115": Rule(COMBO, _HTFT_ROLES,
                f"{PLAN2026} §15.1; prematch.json.gz (4/4 zápasy, max |ΔP| <= 0,041 proti 223/361); 1. polčas a zápas",
                parts=(_H1_W3_PART, _W3_PART)),
    "3128": Rule(COMBO, _W3_TOT_ROLES,
                 f"{PLAN2026} §15.1; prematch.json.gz (4 čiary 1.5..4.5, max |ΔP| <= 0,017 proti 361/3675); výsledok a počet gólov",
                 parts=(_W3_PART, _GOALS_PART), half_only=True),
    "810": Rule(COMBO, _W3_BTTS_ROLES,
                f"{PLAN2026} §15.1; prematch.json.gz (max |ΔP| <= 0,021 proti 361/122); výsledok a obaja dajú gól",
                parts=(_W3_PART, _BTTS_PART)),
    "3731": Rule(COMBO, _TOT_BTTS_ROLES,
                 f"{PLAN2026} §15.1; prematch.json.gz (max |ΔP| <= 0,009 proti 122/3675); obaja dajú gól a počet gólov",
                 parts=(_GOALS_PART, _BTTS_PART), half_only=True),
    "3727": Rule(RANGE, {},
                 f"{PLAN2026} §15.1; prematch.json.gz (P(0-1) vs 3675 1.5 Δ=0,025); rozpätie gólov",
                 unit="goals"),
    "3728": Rule(RANGE, {},
                 f"{PLAN2026} §15.1; prematch.json.gz (P(0+1) vs 3675 1.5 Δ=0,024); presný počet gólov v zápase",
                 unit="goals"),
    "3732": Rule(MARGIN, _MARGIN_ROLES,
                 f"{PLAN2026} §15.1; prematch.json.gz (max |ΔP| = 0,017 proti 361); víťazný rozdiel v zápase",
                 unit="goals"),
    # Párny/nepárny súčet gólov: overené na prematch.json.gz (4/4 zápasy, 49='pár' vrátane 0:0, 50='nepár').
    "127": Rule(ODD_EVEN, _ODD_EVEN,
                f"{PLAN2026} §15.1; prematch.json.gz (4/4 zápasy, 49='pár', 50='nepár'); súčet gólov v zápase",
                unit="goals"),
    "170": Rule(ODD_EVEN, _ODD_EVEN,
                f"{PLAN2026} §15.1; prematch.json.gz (4/4 zápasy, 49='pár', 50='nepár'); 1. polčas súčet gólov",
                "half1", unit="goals"),
    "171": Rule(ODD_EVEN, _ODD_EVEN,
                f"{PLAN2026} §15.1; prematch.json.gz (4/4 zápasy, 49='pár', 50='nepár'); 2. polčas súčet gólov",
                "half2", unit="goals"),
}

# Pravidlo pre iný šport než futbal: kľúč (scanner šport, natívny typ). Dôkaz vždy láme pravidlá
# Herného plánu 000836/2026 (PLAN2026, účinnosť 1. 12. 2026) a natívne pole záznamu (header, betParams,
# tipy) z replay záznamu 1. 12. 2026. §15.1: predvolený výsledok = riadny hrací čas, len ak podmienky
# ponuky nehovoria inak; §14 bod 6: „do rozhodnutia“ = vrátane víťazného gólu v predĺžení a rozstrele
# (nájazdoch); „vrátane predĺženia“ rozstrel nezahŕňa; §14.3: čiara handicapu patrí domácim; §14 bod 10:
# DNB pri remíze kurz 1,00. Riadok „bez klauzuly“: typ nemá klauzulu „do rozhodnutia“ ani „vrátane
# predĺženia“ a existuje vedľa neho výslovne označený OT typ, takže ponuka nehovorí „inak“.
def _ev(sec: str, title: str, desc: str) -> str:
    """Dôkaz: paragraf plánu + presne pozorovaný natívny názov hlavičky záznamu + obdobie/rozsah/jednotka."""
    return f"{PLAN2026} {sec}; hlavička záznamu „{title}“; {desc}"


# Vzorky z replay záznamu 1. 12. 2026 (prematch-extra): hokej 1016360821/1020279407, basketbal
# 1016706016/1016350972, hádzaná 1019850826, tenis 1020573446/1020560951/1020560986, volejbal
# 1020457236/1020230236/1016351392, stolný tenis 1020563095.
_S_WIN = "§15.1 (bez klauzuly): riadny hrací čas"
_S_TOT = "§15.1 (bez klauzuly): riadny hrací čas; betParams a tipy „menej/viac ako“ dokazujú čiaru"
_S_BTTS = "§15.1 (bez klauzuly): riadny hrací čas; tipy „áno“/„nie“"
_NA_WIN = "§15.1: víťaz zápasu; predĺženie/rozstrel šport nemá"
_NA_SET = "§15.1: víťaz uvedeného setu; predĺženie/rozstrel šport nemá"
# Volejbal: §14.1 (skrátený vs. predčasne ukončený zápas) je známy, ale či sa zlatý set počíta do
# celozápasových bodových/setových trhov (228/229/4289/5492) nemá dôkaz → tie ostávajú neklasifikované.
# Trhy výlučne 1. setu (230, 3140) zlatý set nikdy nemôže ovplyvniť, preto sú v SPORT_RULES.
_GOLDEN_AMBIGUOUS = {("volleyball", tid) for tid in ("229", "5492", "228", "4289")}
# Basketbal 2. polčas / 4. štvrtina: či sa do nich ráta predĺženie, záznam ani plán nedokazuje.
_OT_AMBIGUOUS = {("basketball", tid) for tid in ("174", "178", "183", "422", "10320")}
# Hokej totál „do rozhodnutia“ (2510): zahŕňa rozhodujúci gól nájazdov (§14 bod 6), ktorý kanonický OT nerozlíši.
_SO_AMBIGUOUS = {("icehockey", "2510")}
SPORT_RULES: dict[tuple[str, str], Rule] = {
    # Hokej (sportId 3): dvojtip 51/52/53 beží kompletne („12“ v zázname je). 4135 vs 2510 sú dva
    # rôzne typy (bez klauzuly vs „do rozhodnutia“) – koexistencia dokazuje, že 4135 je riadny čas.
    # 2510 (totál do rozhodnutia) sa neklasifikuje – rozhodujúci gól nájazdov kanonický OT nerozlíši.
    ("icehockey", "363"): Rule(WINNER, _RESULT, _ev(_S_WIN, "Zápas", "zápas, riadny hrací čas"), double=True, half_only=True),
    ("icehockey", "324"): Rule(WINNER, _TEAMS, _ev("§14 bod 6", "Víťaz zápasu do rozhodnutia", "do rozhodnutia = vrátane predĺženia aj rozhodujúceho nájazdu (SO)"), scope=OVERTIME, half_only=True),
    ("icehockey", "4135"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders - Florida Počet gólov", "zápas, riadny hrací čas; jednotka góly"), unit="goals", half_only=True),
    ("icehockey", "459"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Handicap", "zápas, riadny hrací čas; betParams a opačné čiary účastníkov; jednotka góly"), unit="goals", half_only=True),
    ("icehockey", "621"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders - Florida: NY Islanders počet gólov", "zápas, riadny hrací čas; hlavička menuje práve domácich; jednotka góly"), side="home", unit="goals", half_only=True),
    ("icehockey", "622"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders - Florida: Florida počet gólov", "zápas, riadny hrací čas; hlavička menuje práve hostí; jednotka góly"), side="away", unit="goals", half_only=True),
    ("icehockey", "383"): Rule(WINNER, _RESULT, _ev(_S_WIN, "1.tretina", "1. tretina"), "period1", double=True, half_only=True),
    ("icehockey", "384"): Rule(WINNER, _RESULT, _ev(_S_WIN, "2.tretina", "2. tretina"), "period2", double=True, half_only=True),
    ("icehockey", "385"): Rule(WINNER, _RESULT, _ev(_S_WIN, "3.tretina", "3. tretina"), "period3", double=True, half_only=True),
    ("icehockey", "389"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders-Florida Góly 1.tretina", "1. tretina; jednotka góly"), "period1", unit="goals", half_only=True),
    ("icehockey", "390"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "Počet gólov v 2.tretine", "2. tretina; jednotka góly"), "period2", unit="goals", half_only=True),
    ("icehockey", "391"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "Počet gólov v 3.tretine", "3. tretina; jednotka góly"), "period3", unit="goals", half_only=True),
    ("icehockey", "10548"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders počet gólov 1.tretina", "1. tretina; hlavička menuje práve domácich; jednotka góly"), "period1", side="home", unit="goals", half_only=True),
    ("icehockey", "10549"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "Florida počet gólov 1.tretina", "1. tretina; hlavička menuje práve hostí; jednotka góly"), "period1", side="away", unit="goals", half_only=True),
    ("icehockey", "10550"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders počet gólov 2.tretina", "2. tretina; hlavička menuje práve domácich; jednotka góly"), "period2", side="home", unit="goals", half_only=True),
    ("icehockey", "10551"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "Florida počet gólov 2.tretina", "2. tretina; hlavička menuje práve hostí; jednotka góly"), "period2", side="away", unit="goals", half_only=True),
    ("icehockey", "10552"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "NY Islanders počet gólov 3.tretina", "3. tretina; hlavička menuje práve domácich; jednotka góly"), "period3", side="home", unit="goals", half_only=True),
    ("icehockey", "10553"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "Florida počet gólov 3.tretina", "3. tretina; hlavička menuje práve hostí; jednotka góly"), "period3", side="away", unit="goals", half_only=True),
    ("icehockey", "3142"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Handicap - 1.tretina", "1. tretina; betParams a opačné čiary účastníkov; jednotka góly"), "period1", unit="goals", half_only=True),
    ("icehockey", "636"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Stávka bez remízy", "zápas, riadny hrací čas; pri remíze výherný kurz 1,00"), half_only=True),
    ("icehockey", "659"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Stávka bez remízy 1.tretina", "1. tretina"), "period1", half_only=True),
    ("icehockey", "660"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Stávka bez remízy 2.tretina", "2. tretina"), "period2", half_only=True),
    ("icehockey", "661"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Stávka bez remízy 3.tretina", "3. tretina"), "period3", half_only=True),
    ("icehockey", "654"): Rule(BTTS, _GOAL, _ev(_S_BTTS, "NY Islanders - Florida: Kaźdý z tímov strelí aspoň jeden gól", "zápas, riadny hrací čas"), half_only=True),
    ("icehockey", "3184"): Rule(BTTS, _GOAL, _ev(_S_BTTS, "Obaja dajú gól v 1.tretine", "1. tretina"), "period1", half_only=True),
    ("icehockey", "4131"): Rule(BTTS, _GOAL, _ev(_S_BTTS, "Obaja dajú gól v 2.tretine", "2. tretina"), "period2", half_only=True),
    ("icehockey", "4132"): Rule(BTTS, _GOAL, _ev(_S_BTTS, "Obaja dajú gól v 3.tretine", "3. tretina"), "period3", half_only=True),
    ("icehockey", "3185"): Rule(MARGIN, _MARGIN_ROLES, _ev(_S_WIN, "Víťazný rozdiel v zápase", "zápas, riadny hrací čas (88 = rovnako = remíza po 60 min); jednotka góly"), unit="goals", half_only=True),
    # Tenis (7): body nemajú vlastný typ – totály/handicapy sú gemy alebo sety, nie body; tie-break
    # a super tie-break sú jeden gem (§14 bod 5).
    ("tennis", "367"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "zápas"), scope=NOT_APPLICABLE, half_only=True),
    ("tennis", "235"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "1.set", "1. set"), "set1", scope=NOT_APPLICABLE, half_only=True),
    ("tennis", "236"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "2.set", "2. set"), "set2", scope=NOT_APPLICABLE, half_only=True),
    ("tennis", "243"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Lepchenko V. - Rencheli A.: Počet gemov", "zápas; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka gemy"), scope=NOT_APPLICABLE, unit="games", half_only=True),
    ("tennis", "3914"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Lepchenko V. - Rencheli A. Počet setov", "zápas; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka sety"), scope=NOT_APPLICABLE, unit="sets", half_only=True),
    ("tennis", "241"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Lepchenko V. - Rencheli A. Handicap gemy", "zápas; betParams a opačné čiary účastníkov; jednotka gemy"), scope=NOT_APPLICABLE, unit="games", half_only=True),
    ("tennis", "242"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Gentili A. - Zaar L. Handicap sety", "zápas; betParams a opačné čiary účastníkov; jednotka sety"), scope=NOT_APPLICABLE, unit="sets", half_only=True),
    ("tennis", "580"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Lepchenko V. - Rencheli A.: Poč.gemov 1.set", "1. set; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka gemy"), "set1", scope=NOT_APPLICABLE, unit="games", half_only=True),
    ("tennis", "3141"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Lepchenko V. - Rencheli A. Prvý set - handicap gemy", "1. set; betParams a opačné čiary účastníkov; jednotka gemy"), "set1", scope=NOT_APPLICABLE, unit="games", half_only=True),
    ("tennis", "1989"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Lepchenko V. - Rencheli A.: Lepchenko V. Počet gemov v zápase", "zápas; hlavička menuje práve domácich; jednotka gemy"), side="home", scope=NOT_APPLICABLE, unit="games", half_only=True),
    ("tennis", "1990"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Lepchenko V. - Rencheli A.: Rencheli A. Počet gemov v zápase", "zápas; hlavička menuje práve hostí; jednotka gemy"), side="away", scope=NOT_APPLICABLE, unit="games", half_only=True),
    # Basketbal (5): 365/173/175–177 = riadny hrací čas (bez klauzuly; vedľa výslovne označeného 172).
    # Dvojitá sada beží bez tipu 51 („12“ nechodí v žiadnom pozorovanom vzorke) = "partial": výsledok
    # sa klasifikuje, dvojtipové tipy 52/53 idú ako surový neklasifikovaný trh `/double` (nič sa
    # nezahodí); plná trojica (ak 51 pribudne) dvojtip klasifikuje. 174/178/183/422 (2. polčas /
    # 4. štvrtina) sa neklasifikujú – započítanie predĺženia je neisté (`_OT_AMBIGUOUS`).
    ("basketball", "365"): Rule(WINNER, _RESULT, _ev(_S_WIN, "Zápas", "zápas, riadny hrací čas (vedľa výslovne označeného „do rozhodnutia“)"), double="partial", half_only=True),
    ("basketball", "172"): Rule(WINNER, _TEAMS, _ev("§14 bod 6", "Víťaz zápasu do rozhodnutia", "do rozhodnutia = vrátane predĺženia (basketbal nemá rozstrel)"), scope=OVERTIME, half_only=True),
    ("basketball", "3126"): Rule(TOTALS, _TOTAL, _ev("§15.1", "LSU Tigers-Wake Forest: Počet bodov vrátane predĺženia", "názov výslovne „vrátane predĺženia“; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), scope=OVERTIME, unit="points", half_only=True),
    ("basketball", "3127"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "LSU Tigers-Wake Forest Handicap vrátane predĺženia", "názov výslovne „vrátane predĺženia“; betParams a opačné čiary účastníkov; jednotka body"), scope=OVERTIME, unit="points", half_only=True),
    ("basketball", "3124"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Phoenix-LA Clippers: Phoenix poč.bodov vrátane predl.", "názov výslovne „vrátane predĺženia“; hlavička menuje práve domácich; jednotka body"), side="home", scope=OVERTIME, unit="points", half_only=True),
    ("basketball", "3125"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Phoenix-LA Clippers:LA Clippers počet bodov vrátane predĺ.", "názov výslovne „vrátane predĺženia“; hlavička menuje práve hostí; jednotka body"), side="away", scope=OVERTIME, unit="points", half_only=True),
    ("basketball", "173"): Rule(WINNER, _RESULT, _ev(_S_WIN, "1.polčas", "1. polčas"), "half1", double="partial", half_only=True),
    ("basketball", "175"): Rule(WINNER, _RESULT, _ev(_S_WIN, "1.štvrtina", "1. štvrtina"), "quarter1", double="partial", half_only=True),
    ("basketball", "176"): Rule(WINNER, _RESULT, _ev(_S_WIN, "2.štvrtina", "2. štvrtina"), "quarter2", double="partial", half_only=True),
    ("basketball", "177"): Rule(WINNER, _RESULT, _ev(_S_WIN, "3.štvrtina", "3. štvrtina"), "quarter3", double="partial", half_only=True),
    ("basketball", "182"): Rule(TOTALS, _TOTAL, _ev("§15.1", "1.polčas počet bodov", "1. polčas; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), "half1", unit="points", half_only=True),
    ("basketball", "419"): Rule(TOTALS, _TOTAL, _ev("§15.1", "1.štvrtina počet bodov", "1. štvrtina; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), "quarter1", unit="points", half_only=True),
    ("basketball", "420"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Body v 2.štvrt.", "2. štvrtina; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), "quarter2", unit="points", half_only=True),
    ("basketball", "421"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Body v 3.štvrt.", "3. štvrtina; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), "quarter3", unit="points", half_only=True),
    ("basketball", "10322"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "1.polčas handicap", "1. polčas; betParams a opačné čiary účastníkov; jednotka body"), "half1", unit="points", half_only=True),
    ("basketball", "10325"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "1.štvrtina handicap", "1. štvrtina; betParams a opačné čiary účastníkov; jednotka body"), "quarter1", unit="points", half_only=True),
    ("basketball", "10326"): Rule(TOTALS, _TOTAL, _ev("§15.1", "1. štvrtina Phoenix počet bodov", "1. štvrtina; hlavička menuje práve domácich; jednotka body"), "quarter1", side="home", unit="points", half_only=True),
    ("basketball", "10327"): Rule(TOTALS, _TOTAL, _ev("§15.1", "1. štvrtina LA Clippers počet bodov", "1. štvrtina; hlavička menuje práve hostí; jednotka body"), "quarter1", side="away", unit="points", half_only=True),
    ("basketball", "10321"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Stávka bez remízy", "zápas, riadny hrací čas; pri remíze výherný kurz 1,00"), half_only=True),
    ("basketball", "656"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Bez remízy 1.polčas", "1. polčas; pri remíze výherný kurz 1,00"), "half1", half_only=True),
    ("basketball", "10324"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "1.štvrtina stávka bez remízy", "1. štvrtina; pri remíze výherný kurz 1,00"), "quarter1", half_only=True),
    # Hádzaná (11): bez klauzuly „do rozhodnutia“ = riadny hrací čas (§15.1); žiadny OT variant
    # v inventári nie je.
    ("handball", "364"): Rule(WINNER, _RESULT, _ev(_S_WIN, "Zápas", "zápas, riadny hrací čas"), double=True, half_only=True),
    ("handball", "205"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "HCB Karviná - BM Torrelavega: Počet gólov", "zápas, riadny hrací čas; jednotka góly"), unit="goals", half_only=True),
    ("handball", "409"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Handicap", "zápas, riadny hrací čas; betParams a opačné čiary účastníkov; jednotka góly"), unit="goals", half_only=True),
    ("handball", "209"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "HCB Karviná - BM Torrelavega: HCB Karviná počet gólov", "zápas, riadny hrací čas; hlavička menuje práve domácich; jednotka góly"), side="home", unit="goals", half_only=True),
    ("handball", "210"): Rule(TOTALS, _TOTAL, _ev(_S_TOT, "HCB Karviná - BM Torrelavega: BM Torrelavega počet gólov hosti", "zápas, riadny hrací čas; hlavička menuje práve hostí; jednotka góly"), side="away", unit="goals", half_only=True),
    ("handball", "200"): Rule(WINNER, _RESULT, _ev(_S_WIN, "1.polčas", "1. polčas"), "half1", double=True, half_only=True),
    ("handball", "201"): Rule(WINNER, _RESULT, _ev(_S_WIN, "2.polčas", "2. polčas"), "half2", double=True, half_only=True),
    ("handball", "206"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Počet gólov 1.p.", "1. polčas; betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka góly"), "half1", unit="goals", half_only=True),
    ("handball", "10318"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "1. polčas handicap", "1. polčas; betParams a opačné čiary účastníkov; jednotka góly"), "half1", unit="goals", half_only=True),
    ("handball", "10317"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "1. polčas stávka bez remízy", "1. polčas"), "half1", half_only=True),
    ("handball", "10319"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "2. polčas stávka bez remízy", "2. polčas"), "half2", half_only=True),
    ("handball", "5241"): Rule(DRAW_NO_BET, _TEAMS, _ev("§14 bod 10", "Bez remízy", "zápas, riadny hrací čas; pri remíze výherný kurz 1,00"), half_only=True),
    # Volejbal (13): víťazi zápasu/setov sa klasifikujú (zápas sa hrá do rozhodnutia vrátane zlatého
    # setu). Počtové rodiny (229/5492/228/230/3140/4289) sú v `_GOLDEN_AMBIGUOUS` – bez dôkazu,
    # či zlatý set ráta body/sety, sa neklasifikujú.
    ("volleyball", "366"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "zápas"), scope=NOT_APPLICABLE, half_only=True),
    ("volleyball", "217"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "1.set", "1. set"), "set1", scope=NOT_APPLICABLE, half_only=True),
    ("volleyball", "218"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "2.set", "2. set"), "set2", scope=NOT_APPLICABLE, half_only=True),
    ("volleyball", "219"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "3.set", "3. set"), "set3", scope=NOT_APPLICABLE, half_only=True),
    ("volleyball", "230"): Rule(TOTALS, _TOTAL, _ev("§15.1", "počet bodov 1.set", "1. set (bez vplyvu zlatého setu); betParams a tipy „menej/viac ako“ dokazujú čiaru; jednotka body"), "set1", scope=NOT_APPLICABLE, unit="points", half_only=True),
    ("volleyball", "3140"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Prvý set - handicap body", "1. set (bez vplyvu zlatého setu); betParams a opačné čiary účastníkov; jednotka body"), "set1", scope=NOT_APPLICABLE, unit="points", half_only=True),
    # Stolný tenis (61).
    ("tabletennis", "2782"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "zápas"), scope=NOT_APPLICABLE, half_only=True),
    # E-športy (174 CS2, 175 Dota 2, 176 LoL/Valorant): víťaz zápasu, víťaz 1.–3. mapy, počet máp a handicap máp
    # (overené na pasívnych vzorkách; presné skóre máp 11494/11505 a kolá/killy ostávajú bez sémantiky).
    ("esports", "11486"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "CS2 zápas (sportId 174)"), scope=NOT_APPLICABLE, half_only=True, exact_header="víťaz zápasu"),
    ("esports", "11493"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Počet máp", "CS2 počet máp v zápase (sportId 174); polová čiara"), scope=NOT_APPLICABLE, unit="maps", half_only=True, exact_header="počet máp"),
    ("esports", "11495"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "1.mapa - Víťaz", "CS2 1. mapa víťaz (sportId 174)"), "map1", scope=NOT_APPLICABLE, half_only=True, exact_header="1.mapa - víťaz"),
    ("esports", "11496"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "2.mapa - Víťaz", "CS2 2. mapa víťaz (sportId 174)"), "map2", scope=NOT_APPLICABLE, half_only=True, exact_header="2.mapa - víťaz"),
    ("esports", "11497"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "3.mapa - Víťaz", "CS2 3. mapa víťaz (sportId 174)"), "map3", scope=NOT_APPLICABLE, half_only=True, exact_header="3.mapa - víťaz"),
    ("esports", "11502"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "Dota 2 zápas (sportId 175)"), scope=NOT_APPLICABLE, half_only=True, exact_header="víťaz zápasu"),
    ("esports", "11503"): Rule(HANDICAP, _TEAMS, _ev("§14.3", "Handicap mapy", "Dota 2 handicap máp v zápase (sportId 175); polová čiara, opačné čiary účastníkov"), scope=NOT_APPLICABLE, unit="maps", half_only=True, exact_header="handicap mapy"),
    ("esports", "11504"): Rule(TOTALS, _TOTAL, _ev("§15.1", "Počet máp", "Dota 2 počet máp v zápase (sportId 175); polová čiara"), scope=NOT_APPLICABLE, unit="maps", half_only=True, exact_header="počet máp"),
    ("esports", "12024"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "1.mapa - Víťaz", "Dota 2 1. mapa víťaz (sportId 175)"), "map1", scope=NOT_APPLICABLE, half_only=True, exact_header="1.mapa - víťaz"),
    ("esports", "12025"): Rule(WINNER, _TEAMS, _ev(_NA_SET, "2.mapa - Víťaz", "Dota 2 2. mapa víťaz (sportId 175)"), "map2", scope=NOT_APPLICABLE, half_only=True, exact_header="2.mapa - víťaz"),
    ("esports", "11506"): Rule(WINNER, _TEAMS, _ev(_NA_WIN, "Víťaz zápasu", "e-šport zápas (sportId 176)"), scope=NOT_APPLICABLE, half_only=True, exact_header="víťaz zápasu"),
}
_TEAM_TOTAL_TYPES = {tid for (_, tid), rule in SPORT_RULES.items() if rule.side}



def effective_max_age(policy: PrematchFreshnessPolicy | None = None) -> float:
    """Kandidátske PREMATCH TTL podľa zdieľanej politiky (legacy 120 s / unified_300s 300 s)."""
    return (policy or DEFAULT_PREMATCH_POLICY).effective_candidate_max_age(PRE_MAX_AGE)


def is_srl_event(event: dict) -> bool:
    """Spoľahlivo rozpozná Simulated Reality League / virtuálne udalosti bez zásahu do reálnych športov ani esportov."""
    if not isinstance(event, dict):
        return False
    if event.get("isVirtual") is True or event.get("virtual") is True:
        return True
    parts = [text(event.get("tournamentName")), text(event.get("eventName")), text(event.get("name"))]
    participants = event.get("participants")
    if isinstance(participants, list):
        parts.extend(text(p) for p in participants)
    return any(_SRL_RE.search(p) for p in parts if p)


def _event_url(slug: str) -> str | None:
    """Validný Level 1 odkaz z potvrdeného `slug`; bez `slug` vráti None (nikdy generický root)."""
    if not isinstance(slug, str) or not slug.startswith("/") or len(slug) < 2:
        return None
    candidate = f"https://www.nike.sk/tipovanie{slug}"
    ok, _ = validate_bookmaker_url(candidate, ALLOWED_DOMAINS)
    return candidate if ok else None


def _min_multiple(bet: dict) -> int | None:
    """Význam nuly nie je doložený: rovnako ako chýbajúce pravidlo nič nezakazuje ani neuvoľňuje."""
    vr = bet.get("validationRules")
    if isinstance(vr, dict):
        mm = vr.get("minMultiple")
        if type(mm) is int and mm >= 1:
            return mm
    return None


def _safe_price(price) -> float | None:
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    try:
        v = float(price)
    except OverflowError:
        return None
    return v if valid_price(v) else None


def _dc_recalc_locked(cells_by_code: dict[str, dict]) -> bool:
    """Prítomná bunka dvojtipu zamknutá/vypnutá s kurzom > 1 signalizuje prepočet (uzavretý favorit má kurz <= 1)."""
    for code in _DOUBLE:
        cell = cells_by_code.get(code)
        if not isinstance(cell, dict):
            continue
        is_open = cell.get("enabled") is True and cell.get("locked") is False
        if not is_open and _safe_price(cell.get("odds")) is not None:
            return True
    return False


def _dc_1x2_divergence(main: Market, double: Market, *, max_skew_sec: float = 30.0) -> tuple[float, bool]:
    """Meria vnútornú odchýlku medzi 1X2 a dvojtipom jednej stávkovky pri časovom posune > `max_skew_sec`.

    Vráti `(max_prob_diff, intra_book_self_arb)`:
    - `max_prob_diff`: maximálny rozdiel normalizovaných pravdepodobností `|p(1) - (1-p(X2))|` a pod.
    - `intra_book_self_arb`: True, ak vlastné 1X2 a DC tej istej stávkovky vytvárajú nemožnú samo-arbitráž
      (`1/single + 1/opposite_dc < 0.99`), čo je silný dôkaz neplatnej/zastarannej polovice.
    """
    if main.status != OPEN or double.status != OPEN:
        return 0.0, False
    if main.semantics is None or double.semantics is None:
        return 0.0, False
    if main.semantics.family != WINNER or main.semantics.way != 3 or double.semantics.family != DOUBLE_CHANCE:
        return 0.0, False
    if main.semantics.period != double.semantics.period:
        return 0.0, False
    t1, t2 = main.confirmed_at or 0.0, double.confirmed_at or 0.0
    if abs(t1 - t2) <= max_skew_sec:
        return 0.0, False
    r1 = {s.role: s.price for s in main.selections if s.offered and s.role and s.price}
    r2 = {s.role: s.price for s in double.selections if s.offered and s.role and s.price}
    if not ({"home", "draw", "away"} <= r1.keys() and {"1X", "12", "X2"} <= r2.keys()):
        return 0.0, False
    s1 = (1.0 / r1["home"]) + (1.0 / r1["draw"]) + (1.0 / r1["away"])
    s2 = ((1.0 / r2["1X"]) + (1.0 / r2["12"]) + (1.0 / r2["X2"])) / 2.0
    if s1 <= 0 or s2 <= 0:
        return 0.0, False
    p_h, p_d, p_a = (1.0 / r1["home"]) / s1, (1.0 / r1["draw"]) / s1, (1.0 / r1["away"]) / s1
    p_1x, p_12, p_x2 = (1.0 / r2["1X"]) / s2, (1.0 / r2["12"]) / s2, (1.0 / r2["X2"]) / s2
    diff = max(abs(p_h - (1.0 - p_x2)), abs(p_d - (1.0 - p_12)), abs(p_a - (1.0 - p_1x)))
    self_arb = (
        (1.0 / r1["home"] + 1.0 / r2["X2"]) < 0.99
        or (1.0 / r1["draw"] + 1.0 / r2["12"]) < 0.99
        or (1.0 / r1["away"] + 1.0 / r2["1X"]) < 0.99
    )
    return diff, self_arb


def _dc_1x2_contradicts(main: Market, double: Market, *, max_skew_sec: float = 30.0,
                        tol: float = 0.08) -> bool:
    """Jasný vnútorný rozpor 1X2 vs DC (zastaraná polovica): odchýlka > 8 p.b. alebo samo-arbitráž."""
    diff, self_arb = _dc_1x2_divergence(main, double, max_skew_sec=max_skew_sec)
    return self_arb or diff > tol
def text(value) -> str:
    if isinstance(value, dict):
        value = value.get("sk") or value.get("en")
    return value.strip() if isinstance(value, str) else ""


def _start(value) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                ts = parsed.timestamp()
                return ts if math.isfinite(ts) else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _price_status(bet: dict) -> str:
    state = str(bet.get("bettingState", "")).lower()
    if state == "running":
        return OPEN
    return CLOSED if state in ("closed", "cancelled", "finished", "resulted") else SUSPENDED


def _selection(cell: dict, code: str, status: str, evidence_at: float | None = None) -> Selection:
    raw_price = cell.get("odds")
    price = _safe_price(raw_price)
    if status == OPEN and (cell.get("enabled") is not True or cell.get("locked") is not False or price is None):
        status = SUSPENDED
    extra = {"odds": raw_price, "enabled": cell.get("enabled"), "locked": cell.get("locked")}
    if evidence_at is not None and status == OPEN:
        # Dôkaz publikácie: presný natívny OPEN výber s cenou z tohto capture (čas prijatia, nie mapovania).
        extra["confirmed_at"] = evidence_at
    return Selection(code, text(cell.get("name")), price, status, extra=extra)


def _line(name: str) -> float | None:
    m = _TRAILING_NUMBER.search(name)
    if not m:
        return None
    try:
        v = float(m[1].replace(",", "."))
    except (ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def _ws(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def _one_team(name: str, team: str | None, other: str | None) -> bool:
    """Trh jedného tímu menuje práve ten tím: časť popisu za posledným ':' (popis obsahuje aj súpera
    v páre 'domáci - hostia')."""
    tail = _ws(name.rsplit(":", 1)[-1])
    t = _ws(team) if team else ""
    o = _ws(other) if other else ""
    return bool(t) and t in tail and (not o or o not in tail)


def _parse_range_roles(codes: dict[str, Selection]) -> dict[str, str] | None:
    """Roly výberov pre rozpätia/presné počty gólov: každý výber musí byť platný interval a pásma nesmú mať prienik."""
    if len(codes) < 2:
        return None
    roles: dict[str, str] = {}
    bounds: list[tuple[int, float]] = []
    for tip, sel in codes.items():
        txt = _ws(sel.name)
        m = _RANGE_INT.match(txt)
        if not m:
            return None
        g1, g2 = m.group(1), m.group(2)
        if len(g1) > 9 or (g2 is not None and len(g2) > 9):
            return None
        lo = int(g1)
        hi: float = int(g2) if g2 is not None else (math.inf if txt.endswith("+") else lo)
        if lo > hi:
            return None
        role = interval_role(lo, hi)
        if role in roles.values():
            return None
        roles[tip] = role
        bounds.append((lo, hi))
    bounds.sort()
    for (_, prev_hi), (next_lo, _) in zip(bounds, bounds[1:]):
        if not (prev_hi < next_lo):
            return None
    return roles


def _check_margin(codes: dict[str, Selection], home_n: str, away_n: str, sport: str | None) -> bool:
    """Overí všetkých 7 tipov víťazného rozdielu (88 remíza/rovnako, 49..51 domáci o 1/2/>2, 52..54 hostia)."""
    if not home_n or not away_n or home_n == away_n:
        return False
    draw_labels = ("remíza",) if sport == "soccer" else ("rovnako", "remíza")
    if _ws(codes["88"].name).casefold() not in draw_labels:
        return False
    expected = {
        "49": f"{home_n} o 1 gól",
        "50": f"{home_n} o 2 góly",
        "51": f"{home_n} o viac ako 2 góly",
        "52": f"{away_n} o 1 gól",
        "53": f"{away_n} o 2 góly",
        "54": f"{away_n} o viac ako 2 góly",
    }
    return all(_ws(codes[tip].name) == label for tip, label in expected.items())


def _parse_combo_semantics(rule: Rule, codes: dict[str, Selection], params, home_n: str, away_n: str) -> Semantics | None:
    """Overí parametre a text všetkých výberov kombinovaného trhu (115, 3128, 810, 3731)."""
    has_totals = any(p.family == TOTALS for p in rule.parts)
    line: float | None = None
    if has_totals:
        if len(params) != 1 or isinstance(params[0], bool):
            return None
        try:
            line = float(params[0])
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(line) or line <= 0 or (2 * line) % 2 != 1:
            return None
    elif params:
        return None
    needs_teams = any(p.family == WINNER for p in rule.parts)
    if needs_teams and (not home_n or not away_n or home_n == away_n):
        return None
    team_tok = {"home": home_n, "draw": "remíza", "away": away_n}
    btts_tok = {"yes": "áno", "no": "nie"}
    for tip, role in rule.roles.items():
        chunks = [c.strip() for c in _ws(codes[tip].name).split("/")]
        parts_roles = role.split("+")
        if len(chunks) != len(rule.parts) or len(parts_roles) != len(rule.parts):
            return None
        # 3731 nesie v natívnom texte BTTS pred totálmi („áno / menej ako 2.5“), hoci kanonické poradie častí
        # je (TOTALS, BTTS) -> rola „under+yes“.
        if len(rule.parts) == 2 and rule.parts[0].family == TOTALS and rule.parts[1].family == BTTS:
            btts_txt, tot_txt = chunks
            tot_role, btts_role = parts_roles
            if btts_txt != btts_tok.get(btts_role):
                return None
            prefix = "menej ako " if tot_role == "under" else "viac ako "
            if not tot_txt.startswith(prefix) or _line(tot_txt) != line:
                return None
            continue
        for chunk, part, pr in zip(chunks, rule.parts, parts_roles):
            if part.family == WINNER:
                if chunk != team_tok.get(pr):
                    return None
            elif part.family == BTTS:
                if chunk != btts_tok.get(pr):
                    return None
            elif part.family == TOTALS:
                prefix = "menej ako " if pr == "under" else "viac ako "
                if not chunk.startswith(prefix) or _line(chunk) != line:
                    return None
            else:
                return None
    parts = tuple(replace(p, line=line) if p.family == TOTALS else p for p in rule.parts)
    return Semantics(COMBO, len(rule.roles), parts=parts)


def _semantics(rule: Rule, codes: dict[str, Selection], params, teams: tuple[str | None, str | None],
               name: str, sport: str | None) -> tuple[Semantics | None, dict[str, str]]:
    unit = side = line = None
    family = rule.family
    home, away = teams
    home_n, away_n = _ws(home or ""), _ws(away or "")
    if rule.exact_header is not None and _ws(name).casefold() != rule.exact_header:
        return None, {}
    if sport != "soccer":
        scope = _ot_scope(name)
        if rule.scope == OVERTIME and (not scope or (sport == "icehockey" and scope != "decision")):
            return None, {}
        if rule.scope == REGULATION and scope:
            return None, {}
    if family == COMBO:
        sem = _parse_combo_semantics(rule, codes, params, home_n, away_n)
        return (sem, rule.roles) if sem is not None else (None, {})
    if family == RANGE:
        if params:
            return None, {}
        roles = _parse_range_roles(codes)
        if roles is None:
            return None, {}
        return Semantics(RANGE, 1, rule.period, scope=rule.scope, unit=(rule.unit or "goals")), roles
    if family == MARGIN:
        if params or not _check_margin(codes, home_n, away_n, sport):
            return None, {}
        return Semantics(MARGIN, 1, rule.period, scope=rule.scope, unit=(rule.unit or "goals")), rule.roles
    if family in (TOTALS, HANDICAP):
        if len(params) != 1 or isinstance(params[0], bool):
            return None, {}
        try:
            line = float(params[0])
        except (ValueError, TypeError, OverflowError):
            return None, {}
        if not math.isfinite(line):
            return None, {}
        # futbal (dôkaz z replay): polová aj celá čiara (celú páruje arbitráž len cez `_line_pairs`);
        # nové športy (half_only): len polová – celá nemá dôkaz vrátenia pri zásahu čiary. Štvrtinová
        # nemá dôkaz rozdelenia vôbec.
        if line == 0 or (2 * line) % 1 or (family == TOTALS and line < 0) or \
                (rule.half_only and not line % 1):
            return None, {}
        unit, side = (rule.unit or "goals"), rule.side        # futbal = goals; ostatné športy hovoria jednotku sami
        n1, n2 = _ws(codes["49"].name), _ws(codes["50"].name)
        if family == TOTALS:
            if (not n1.startswith("menej ako ") or not n2.startswith("viac ako ") or
                    _line(n1) != line or _line(n2) != line):
                return None, {}
            if rule.side and not _one_team(name, home if rule.side == "home" else away,
                                           away if rule.side == "home" else home):
                return None, {}
        elif _ws(n1.rsplit(" ", 1)[0]) != home_n or _ws(n2.rsplit(" ", 1)[0]) != away_n or (
                _line(n1) != line or _line(n2) != -line):
            return None, {}
    elif params:
        return None, {}
    elif family in (WINNER, DRAW_NO_BET) and (_ws(codes["49"].name) != home_n or _ws(codes["50"].name) != away_n or
                                             ("88" in rule.roles and _ws(codes["88"].name) != "remíza")):
        return None, {}
    elif family == BTTS and (_ws(codes["49"].name), _ws(codes["50"].name)) != ("áno", "nie"):
        return None, {}
    elif family == ODD_EVEN:
        if (_ws(codes["49"].name).casefold(), _ws(codes["50"].name).casefold()) != ("pár", "nepár"):
            return None, {}
        unit, side = (rule.unit or "goals"), rule.side
    # Mená dvojtipov sa dokazujú len pri klasifikovanom dvojtipe: kompletná sada vždy,
    # „partial“ len ak je trojica plná (inak idú ako surové neklasifikované výbery, meno je ich vlastné).
    if rule.double is True or (rule.double == "partial" and set(_DOUBLE) <= codes.keys()):
        if any(_ws(codes[k].name) != role for k, role in _DOUBLE.items()):
            return None, {}
    return Semantics(family, len(rule.roles), rule.period, scope=rule.scope, unit=unit, line=line, side=side), rule.roles


def _valid_tip(tip) -> str | None:
    if isinstance(tip, bool) or not isinstance(tip, (str, int)):
        return None
    s = str(tip).strip()
    return s or None


def well_formed(bets: Iterable[dict]) -> bool:
    """Každá stávka má identitu a pole výberov s aspoň jedným tipom; neznámy tvar nesmie vydávať
    zápas za úplný detail."""
    for b in bets:
        if not (isinstance(b, dict) and isinstance(b.get("betId"), str) and b["betId"].strip()
                and b.get("marketId") is not None and isinstance(b.get("selectionGrid"), list)):
            return False
        grid = b["selectionGrid"]
        if any(not isinstance(row, list) for row in grid):
            return False
        if not any(isinstance(c, dict) and c.get("type") == "selection" and _valid_tip(c.get("tip")) is not None
                   for row in grid for c in row):
            return False
    return True


def _ot_scope(name: str) -> str:
    """V hokeji samotné „vrátane predĺženia“ nezahŕňa nájazdy (§14 bod 6)."""
    low = name.lower()
    if "do rozhodnutia" in low:
        return "decision"
    return "extra_time" if "vrátane predl" in low or "vrátane predĺ" in low else ""


def _bet_definition(market: Market) -> tuple:
    """Rozlíš aj opätovné použitie betId pre iný typ, čiaru, variant či rozsah."""
    raw_params = market.extra.get("params")
    params = tuple(raw_params) if isinstance(raw_params, (list, tuple)) else ()
    return (market.type_id, params, bool(market.extra.get("special")),
            market.name if market.type_id in _TEAM_TOTAL_TYPES else _ot_scope(market.name))


def _tips(market: Market) -> frozenset:
    return frozenset((s.id, s.name) for s in market.selections)


def _definition(market: Market) -> tuple:
    return _bet_definition(market), _tips(market)


def _merge_price(previous: Market, fresh: Market) -> Market:
    """Pri zhodnom čase a definícii má blokácia tipu prednosť v oboch poradiach."""
    at, prior = fresh.confirmed_at or 0.0, previous.confirmed_at or 0.0
    if at != prior:
        return previous if at < prior else fresh
    # Pri spore o minimum ostáva prvá cena. Zákaz sólo však nesmie zakryť uzamknutie.
    keep = previous.extra.get("min_multiple", 1) > 1 or fresh.extra.get("min_multiple", 1) > 1
    chosen, other = (previous, fresh) if keep else (fresh, previous)
    blocked = {s.id: s for s in other.selections if not s.offered}
    if not blocked:
        return chosen
    return replace(chosen, selections=tuple(
        replace(blocked[s.id], role=s.role) if s.offered and s.id in blocked else s
        for s in chosen.selections))


def _parts(markets: Iterable[Market], bids=None) -> dict[str, list[Market]]:
    parts = {}
    for m in markets:
        bid = m.extra.get("bet_id")
        if bids is None or bid in bids:
            parts.setdefault(bid, []).append(m)
    return parts


def _bet_tips(parts: Iterable[Market], definition: tuple) -> frozenset:
    return frozenset(tip for part in parts if _bet_definition(part) == definition for tip in _tips(part))


@dataclass(slots=True)
class _Rule:
    bans: dict[int, float]
    # Aj jednotku mimo okna súpisov môže dodatočne spochybniť súčasný detail.
    released: float = 0.0
    pending: set[float] = field(default_factory=set)

    def restrict(self, minimum: int, at: float) -> None:
        # Novší aspoň taký silný zákaz prekryje starší pre každý možný čas uvoľnenia.
        if any(n >= minimum and t >= at for n, t in self.bans.items()):
            return
        self.bans = {n: t for n, t in self.bans.items() if n > minimum or t > at}
        self.bans[minimum] = at

    def effective(self, tips: frozenset, releases) -> tuple[int, float]:
        """Zrušenie pokrýva všetky obmedzené tipy. Remízu vyhráva zákaz."""
        released = 0.0
        for grid, proof in releases:
            if tips <= grid:
                released = max(released, proof.released, max(proof.pending, default=0.0))
        minimum, stamp = 1, 0.0
        for limit, at in self.bans.items():
            if at >= released:
                minimum, stamp = max(minimum, limit), max(stamp, at)
        return minimum, stamp


_ROSTER_TIMES = 64
_DISTINCT_ROSTERS = 4


@dataclass(slots=True)
class NativeLimits:
    """Časy natívnych miním podľa stávky a mriežky. Bez trhov, kurzov či času ich potvrdenia."""
    event: tuple
    rules: dict[tuple, _Rule] | None
    rosters: dict[float, frozenset] = field(default_factory=dict)
    evicted_through: float = 0.0
    lost_start: float | None = None
    active: dict[str, tuple[int, float]] = field(default_factory=dict)

    def project(self, fixture: Fixture) -> Fixture:
        """Maskuj až výstup. Ďalšie zlúčenie potrebuje pôvodné minimum pri cene vrátane výslovnej 1."""
        if not self.active:
            return fixture
        markets = tuple(_apply_limit(m, *self.active[m.id]) if m.id in self.active else m
                        for m in fixture.markets)
        if any(a is not b for a, b in zip(markets, fixture.markets)):
            return replace(fixture, markets=markets)
        return fixture

    def observe_complete(self, at: float, grids: set[tuple], ones: set[tuple]) -> None:
        """V rovnakom čase musí mriežku potvrdiť každý úplný súpis, aj oneskorený."""
        previous = self.rosters.pop(at, None)
        if previous is None and at <= self.evicted_through:
            # Nevieme vylúčiť skorší rozpor. Opakovanie už nesmie založiť nový dôkaz,
            # ale neprítomnosť mriežky vyvracia aj poslednú uchovanú jednotku.
            for key, rule in self.rules.items():
                if rule.released == at and key not in grids:
                    rule.released = 0.0
            return
        if previous is not None:
            grids.intersection_update(previous)
            for key, rule in self.rules.items():
                if key not in grids:
                    rule.pending.discard(at)
        for key in ones & grids:
            self.rules.setdefault(key, _Rule({})).pending.add(at)

        # Zhodné súpisy zdieľajú jedinú množinu identít. Poradie doručenia chráni aj
        # práve doručený starší dôkaz pred okamžitým vyradením z okna.
        unique = {roster: roster for roster in self.rosters.values()}
        common = frozenset(grids)
        self.rosters[at] = unique.get(common, common)
        while len(self.rosters) > _ROSTER_TIMES or len(set(self.rosters.values())) > _DISTINCT_ROSTERS:
            oldest = next(iter(self.rosters))
            del self.rosters[oldest]
            self.evicted_through = max(self.evicted_through, oldest)
            for rule in self.rules.values():
                if oldest in rule.pending:
                    rule.pending.remove(oldest)
                    rule.released = max(rule.released, oldest)

    def suspended(self, start: float | None) -> bool:
        return self.rules is None or (self.lost_start is not None and start in (None, self.lost_start))

    def overflow(self, start: float | None) -> None:
        # Jeden stratený termín vieme označiť aj pri návrate naň. Ak stratu nemožno
        # ohraničiť naň, bez pravidiel nemôžeme overiť žiadny termín tohto zápasu.
        if start is None or self.lost_start not in (None, start):
            self.rules = None
            self.rosters.clear()
        else:
            self.lost_start = start
            self.rules = {key: rule for key, rule in self.rules.items() if key[0] != start}


def _event_key(fx: Fixture) -> tuple:
    return fx.id, fx.sport_raw, fx.home, fx.away, fx.start


def _bounded_key(bid: str, definition: tuple, tips: frozenset) -> bool:
    typ, params, _, scope = definition
    return (len(params) <= 16 and len(tips) <= 32
            and all(isinstance(v, (int, float, str, type(None))) and (not isinstance(v, str) or len(v) <= 256)
                    for v in (bid, typ, scope, *params))
            and all(len(code) <= 256 and len(name or "") <= 256 for code, name in tips))


def _apply_limit(market: Market, minimum: int, stamp: float) -> Market:
    extra = dict(market.extra)
    if minimum > 1:
        extra["min_multiple"] = minimum
    elif extra.get("min_multiple", 1) > 1:
        extra.pop("min_multiple")
    if minimum > 1 and stamp != market.confirmed_at:
        extra["min_multiple_at"] = stamp
    else:
        extra.pop("min_multiple_at", None)
    return market if extra == market.extra else replace(market, extra=extra)


def retain_limits(held: NativeLimits | None, fixture: Fixture, source: Fixture, *,
                  proof: bool = False, known_start: float | None = None) -> tuple[NativeLimits | None, Fixture]:
    """`source` je pôvodná odpoveď aj pri oneskorení, `fixture` už má vybrané ceny.

    Jednotku dokazujú iba úplné detaily s overenou identitou a všetkými časťami stávky.
    Jej čas potrebujeme aj po výpadku trhu: starší zákaz môže ešte len prísť.
    """
    if held and held.rules is None:
        return held, fixture
    event = _event_key(fixture)
    proof = proof and all(event) and event == _event_key(source) and not fixture.identity_conflict
    # Aj súpis bez pravidiel alebo bez jedinej stávky môže neskôr rozhodnúť o zhode.
    observed = _parts(m for m in source.markets if source.complete or m.extra.get("min_multiple", 0) > 1)
    if not held and not source.complete and not observed:
        return None, fixture
    if held is None:
        held = NativeLimits(event, {})
    rules = held.rules
    # Chýbajúci štart nie je zmena termínu ani dôkaz uvoľnenia. Pred prvým známym
    # termínom mohli pribudnúť iba zákazy; naviaž ich naň práve raz.
    active_start = fixture.start if fixture.start is not None else held.event[-1]
    if active_start is None:
        active_start = known_start
    if active_start is not None and held.event[-1] is None:
        for key in tuple(rules):
            if key[0] is None:
                target = rules.setdefault((active_start, *key[1:]), _Rule({}))
                for minimum, at in rules.pop(key).bans.items():
                    target.restrict(minimum, at)
    if active_start is not None and (not rules or active_start != held.event[-1]):
        held.event = (*event[:-1], active_start)
    start = source.start if source.start is not None else active_start
    # Pri presune môže iba čakajúca odpoveď niesť ID súťaže či zápasu.
    # Nezlúč jej zákaz s iným dôkazom, kým hlavička nového termínu tieto ID neoverí.
    pending_id = None
    oversized_id = False
    if start != active_start:
        competition = source.competition_id if not fixture.competition_id else None
        refs = frozenset(source.refs.values()) if not fixture.refs else frozenset()
        if competition or refs:
            pending_id = competition, refs
            oversized_id = len(competition or "") > 256 or any(len(ref) > 256 for ref in refs)
    grids = set()
    ones = set()
    if held.suspended(start):
        observed.clear()
    for bid, parts in observed.items():
        # V jednej natívnej odpovedi vzniknú obe časti z tej istej stávky.
        definition = _bet_definition(parts[0])
        tips = _bet_tips(parts, definition)
        if not tips:
            continue
        limit = parts[0].extra.get("min_multiple", 0)
        release = limit == 1 and proof and held.event == event and all(p.semantics for p in parts)
        if oversized_id or not _bounded_key(bid, definition, tips):
            if limit > 1 or release:
                held.overflow(start)
                fixture = replace(fixture)
                # Po zmene štartu treba spočítať aj práve skryté pôvodné mriežky.
                rules = held.rules
                if rules is None:
                    return held, fixture
                break
            continue
        key = start, bid, definition, tips, None
        if source.complete:
            grids.add(key)
        if limit > 1:
            rule = rules.setdefault((start, bid, definition, tips, pending_id), _Rule({}))
            rule.restrict(limit, source.confirmed_at)
        elif release:
            ones.add(key)
    if source.complete and not held.suspended(start):
        held.observe_complete(source.confirmed_at, grids, ones)
    if not rules and not held.active:
        return held, fixture

    # Časy rôznych miním nezlievaj: po 3@t2, 1@t3, 2@t4 má zostať iba 2@t4.
    current = _parts(fixture.markets, {key[1] for key in rules})
    releases = {}
    for (term, bid, definition, tips, _), rule in rules.items():
        if term == active_start and (rule.released or rule.pending):
            releases.setdefault((bid, definition), []).append((tips, rule))
    history = {}
    active = {}
    for key, rule in tuple(rules.items()):
        term, bid, definition, tips, pending = key
        if pending and term == active_start:
            competition, refs = pending
            if ((competition and fixture.competition_id and competition != fixture.competition_id)
                    or (refs and fixture.refs and refs != set(fixture.refs.values()))):
                del rules[key]
                continue
        if not (rule.bans or rule.released or rule.pending):
            del rules[key]
            continue
        parts = current.get(bid, ()) if term == active_start else ()
        seen = _bet_tips(parts, definition)
        # Jeden záznam na aktuálnu mriežku, navyše najviac 64 historických dôkazov na zápas.
        history[term] = history.get(term, 0) + max(1, len(rule.bans)) - int(not pending and seen == tips)
        if not rule.bans or not seen or not (seen <= tips or tips <= seen):
            continue
        minimum, stamp = rule.effective(tips, releases.get((bid, definition), ()))
        for part in parts:
            if _bet_definition(part) == definition and (minimum > 1 or part.extra.get("min_multiple", 1) > 1):
                old, at = active.get(part.id, (1, 0.0))
                active[part.id] = max(minimum, old), max(stamp, at)

    total = sum(history.values())
    if total > 64:
        lost = next((term for term, n in history.items() if n > 64 and total - n <= 64), None)
        held.overflow(lost)
        fixture = replace(fixture)  # Zneplatni cache aj bez zmeny cien.
    if held.active != active:
        held.active = active
        fixture = replace(fixture)  # Aj oneskorené pravidlo zneplatní cache výstupu.
    return held, fixture


def _consistent(previous: Market, fresh: Market) -> bool:
    """Novo dokázaný význam smie nahradiť nedokázaný, ale `semantics=None` z neúplnej odpovede
    nesmie prepísať už dokázaný význam."""
    return (_definition(previous) == _definition(fresh) and
            (fresh.semantics == previous.semantics or
             (fresh.semantics is not None and previous.semantics is None)))


def merge_detail(fresh: Fixture, prior: tuple[Market, ...], listed: tuple[Market, ...]) -> tuple[Market, ...]:
    """Úplný detail určuje súpis k svojmu času. Ceny vyberáme tu, pravidlá v `retain_limits`."""
    at = fresh.confirmed_at
    markets = fresh.markets
    tied = {m.id: m for m in prior if m.confirmed_at == at and m.semantics is not None}
    if tied:
        # Konflikt pri rovnakom čase smie zablokovať sólo, nie prepísať už dokázanú cenu.
        markets = tuple(
            _merge_price(tied[m.id], m) if m.id in tied and _consistent(tied[m.id], m) else m
            for m in markets)
    for catalogue in (prior, listed):
        newer = {m.id: m for m in catalogue if (m.confirmed_at or 0) > at}
        if newer:
            markets = merge_catalogue(markets, newer.values())
            # Pri rozdielnej mriežke sa nedajú preniesť roly. Ponechaj celý novší záznam.
            markets = tuple(newer[m.id] if m.id in newer and newer[m.id].confirmed_at > m.confirmed_at
                            else m for m in markets)
    return markets


def _repriced(previous: Market, fresh: Market) -> Market:
    """Cena a dostupnosť z novšieho zoznamu; dokázaný význam a čas detailu ostávajú.

    `detail_confirmed_at` drží vek detailu, aby obnova ceny katalógom neposunula termín ďalšieho
    detailu. Stav trhu sa berie zo zoznamu len keď ho zoznam naozaj nesie (orezaný zoznam ho nemá).
    """
    roles = {s.id: s.role for s in previous.selections}
    known = bool(fresh.extra.get("betting_state"))
    detail_at = previous.extra.get("detail_confirmed_at", previous.confirmed_at)
    extra = {**previous.extra, "detail_confirmed_at": detail_at,
             "promo_box": previous.extra.get("promo_box") or fresh.extra.get("promo_box")}
    for key in ("min_multiple", "min_multiple_at"):
        if key in fresh.extra:
            extra[key] = fresh.extra[key]
        else:
            extra.pop(key, None)
    return replace(fresh, semantics=previous.semantics, note=previous.note,
                   selections=tuple(replace(s, role=roles.get(s.id)) for s in fresh.selections),
                   status=fresh.status if known else previous.status, extra=extra)


def merge_catalogue(previous: Iterable[Market], fresh: Iterable[Market]) -> tuple[Market, ...]:
    """Zoznam obnoví cenu a dostupnosť trhu s rovnakou definíciou; dokázaná rola a vek detailu ostávajú.

    Trh s inou definíciou (iný typ, iné tipy, iné parametre čiary) sa neaktualizuje – zoznam nemá
    overený význam, takže jeho názov nesmie prepísať rolu, ktorú dokázal detail. Trh bez dokázanej
    roly sa obnoví celý (nemá čo stratiť), nový trh sa pridá. Starší capture nič neprepíše.
    """
    old = {m.id: m for m in previous}
    out: list[Market] = []
    seen: set[str] = set()
    for m in fresh:
        prev = old.get(m.id)
        double = old.get(f"{m.id}/double")
        parts = (m,)
        if prev is not None and double is not None and _definition(m) == _definition(
                replace(prev, selections=prev.selections + double.selections)):
            parts = tuple(replace(m, id=p.id, selections=tuple(
                s for s in m.selections if any(old_s.id == s.id for old_s in p.selections)))
                          for p in (prev, double))
        for part in parts:
            prev = old.get(part.id)
            if prev is None:
                out.append(part)
            elif (part.confirmed_at or 0) < (prev.confirmed_at or 0) or _definition(prev) != _definition(part):
                out.append(prev)
            elif prev.transport == "CDP:list" and "detail_confirmed_at" not in prev.extra:
                out.append(_merge_price(prev, part))
            else:
                out.append(_merge_price(prev, _repriced(prev, part)))
            seen.add(part.id)
    out.extend(m for m in old.values() if m.id not in seen)
    # Krížová kontrola 1X2 <-> dvojtip len pri rôznych časových pečiatkach (>30 s): staršiu časť pozastaví,
    # natívne dáta sa zachovajú (žiadne svojvoľné filtrovanie cien z rovnakej snímky).
    by_id = {m.id: i for i, m in enumerate(out)}
    for mid, idx in list(by_id.items()):
        d_idx = by_id.get(f"{mid}/double")
        if d_idx is None:
            continue
        m1, m2 = out[idx], out[d_idx]
        diff, self_arb = _dc_1x2_divergence(m1, m2)
        if self_arb or diff > 0.08:
            # Silný dôkaz vnútornej nekonzistencie (>8 p.b. alebo nemožná samo-arbitráž): staršiu polovicu pozastav
            target = idx if (m1.confirmed_at or 0.0) <= (m2.confirmed_at or 0.0) else d_idx
            tm = out[target]
            out[target] = replace(
                tm, status=SUSPENDED,
                extra={**tm.extra, "dc_1x2_contradiction": True, "dc_1x2_diff": round(diff, 4),
                       "needs_revalidation": True},
            )
        elif diff > 0.04:
            # Nejednoznačný posun (4–8 p.b.): nezahadzuj kurz, iba označ na varovanie a cielenú revalidáciu
            target = idx if (m1.confirmed_at or 0.0) <= (m2.confirmed_at or 0.0) else d_idx
            tm = out[target]
            out[target] = replace(
                tm,
                extra={**tm.extra, "dc_1x2_warning": True, "dc_1x2_diff": round(diff, 4),
                       "needs_revalidation": True},
            )
    return tuple(out)


def same_matchup(previous: Fixture, fresh: Fixture) -> bool:
    """Rovnaká dvojica účastníkov (alebo ju jeden záznam neuvádza) – inak ide o iný zápas pod tým
    istým ID a trhy sa nesmú miešať."""
    return not (previous.home and previous.away and fresh.home and fresh.away) or \
        (previous.home, previous.away) == (fresh.home, fresh.away)


def merge_markets(previous: Iterable[Market], fresh: Iterable[Market]) -> tuple[Market, ...]:
    """Neúplná odpoveď obnoví len trh s rovnakou natívnou identitou, definíciou a novším capture.

    Trh, ktorý v odpovedi nie je, ostáva naposledy potvrdený (`confirmed_at` sa nemení → po `max_age`
    prestane byť použiteľný sám); trh s inou definíciou alebo so starším capture sa neaktualizuje.
    Čiastočná množina výberov (chýbajúci tip) nemá vlastný čas, preto nikdy neposúva potvrdenie celého
    trhu – platí starý, dokázaný záznam.
    """
    old = {m.id: m for m in previous}
    out: list[Market] = []
    seen: set[str] = set()
    for m in fresh:
        prev = old.get(m.id)
        if prev is not None:
            m = _merge_price(prev, m) if _consistent(prev, m) else prev
        out.append(m)
        seen.add(m.id)
    out.extend(m for m in old.values() if m.id not in seen)
    return tuple(out)


def merge_incomplete(previous: Fixture, fresh: Fixture) -> Fixture:
    """Neúplná odpoveď nesmie zmazať, čo už bolo potvrdené: trhy sa obnovujú po jednom a chýbajúce
    polia zápasu ostávajú z predošlého záznamu. `fresh` je záznam, ktorý sa práve prijíma (môže byť
    aj starší capture – vtedy sa ním dopĺňajú len trhy, ktoré novší záznam nemá)."""
    slug = fresh.extra.get("sports_slug") or previous.extra.get("sports_slug") or ""
    teams = (fresh.home, fresh.away) if fresh.home and fresh.away else (previous.home, previous.away)
    return replace(
        fresh,
        name=fresh.name if fresh.home and fresh.away else previous.name,
        sport=fresh.sport or previous.sport,
        competition=fresh.competition or previous.competition,
        competition_id=fresh.competition_id or previous.competition_id,
        home=teams[0], away=teams[1],
        start=fresh.start if fresh.start is not None else previous.start,
        declared_markets=(fresh.declared_markets if fresh.declared_markets is not None
                          else previous.declared_markets),
        markets=merge_markets(previous.markets, fresh.markets),
        url=_event_url(slug) if slug else previous.url,
        extra={**fresh.extra, "sports_slug": slug,
               **({"esport_game": ESPORT_GAMES[slug]} if slug in ESPORT_GAMES else {})},
        complete=False,
    )


def _markets(bets: Iterable[dict], *, at: float, sport: str | None,
             teams: tuple[str | None, str | None], special_bets: frozenset[str] = frozenset(),
             transport: str, classify: bool, evidence_at: float | None = None) -> Iterable[Market]:
    seen_ids: set[str] = set()
    for b in bets:
        if not (isinstance(b, dict) and isinstance(b.get("betId"), str) and b["betId"].strip()
                and b.get("marketId") is not None and not isinstance(b.get("marketId"), (bool, list, dict))
                and isinstance(b.get("selectionGrid"), list)):
            continue                      # nedá sa identifikovať; úplnosť zápasu to zruší
        bid = str(b["betId"])
        if bid in seen_ids:
            continue
        typ = str(b["marketId"])
        state, name = _price_status(b), text(b.get("header")) or typ
        pairs: list[tuple[str, dict]] = []
        for row in b["selectionGrid"]:
            if not isinstance(row, list):
                continue
            for c in row:
                if isinstance(c, dict) and c.get("type") == "selection":
                    tip = _valid_tip(c.get("tip"))
                    if tip is not None:
                        pairs.append((tip, c))
        ids = [code for code, _ in pairs]
        dup = len(set(ids)) != len(ids)
        # Duplikát tipu dostáva syntetické ID (code/i) – nie presný natívny výber, dôkaz nedávame.
        selections = tuple(_selection(c, f"{code}/{i}" if dup else code, state, None if dup else evidence_at)
                           for i, (code, c) in enumerate(pairs))
        params, extras = b.get("betParams", []), b.get("extras", [])
        # `special_bets` = trh prišiel cez promo box (`boxes[].special`). To je prezentácia boxu, nie
        # vlastnosť trhu: promo box záznamu nesie CELÝ zoznam trhov zápasu (92 = `betCount`) a skutočná
        # Superšanca je samostatný trh s `extras=['SUPER_CHANCE']`. `CASH_IN_FORBIDDEN` iba zakazuje cashout
        # (bežný príznak na DNB) a nemení vyhodnotenie trhu. Variant trhu dokazuje len iný príznak/pole.
        if isinstance(extras, (list, tuple)):
            special_extras = any(f not in _BENIGN_EXTRAS for f in extras)
        else:
            special_extras = bool(extras)
        special = bool(special_extras or b.get("special") or b.get("variant"))
        mm = _min_multiple(b)
        bet_num = b.get("betNumber")
        base_extra = {"bet_id": bid, "channel": b.get("channelId"), "game": b.get("game"),
                      "params": params, "flags": extras, "special": special,
                      "betting_state": b.get("bettingState"), "promo_box": bid in special_bets}
        if mm is not None:
            base_extra["min_multiple"] = mm
        if bet_num is not None:
            base_extra["bet_number"] = str(bet_num)
        base = Market(bid, name, selections, typ, state, observed_at=at, confirmed_at=at, transport=transport,
                      extra=base_extra)
        seen_ids.add(bid)
        if special:
            yield replace(base, note="špeciál/variant nemá overené pravidlá")
            continue
        if not classify:
            yield replace(base, note="neúplný natívny detail")
            continue
        rule = RULES.get(typ) if sport == "soccer" and all(teams) else None
        if rule is None and sport and all(teams):
            rule = SPORT_RULES.get((sport, typ))
        if rule is None:
            if sport == "soccer" and typ == "109":
                yield replace(base, note="víťaz do rozhodnutia / postup (pohár) – scanner neporovnáva")
            elif (sport, typ) in _OT_AMBIGUOUS:
                yield replace(base, note="započítanie predĺženia do 2. polčasu/4. štvrtiny nemá dôkaz – neklasifikované")
            elif (sport, typ) in _GOLDEN_AMBIGUOUS:
                yield replace(base, note="započítanie zlatého setu do celozápasového počtu nemá dôkaz – neklasifikované")
            elif (sport, typ) in _SO_AMBIGUOUS:
                yield replace(base, note="totál do rozhodnutia (vrátane nájazdov) nemá jednoznačné vyhodnotenie – neklasifikované")
            else:
                yield replace(base, note="natívny typ pre tento šport nemá overený význam")
            continue
        if rule.family == RANGE:
            if dup or len(ids) < 2:
                yield replace(base, note="neočakávané natívne výbery")
                continue
        else:
            if rule.double is True:
                expected = rule.roles.keys() | _DOUBLE.keys()
            elif rule.double == "partial":
                id_set = set(ids)
                expected = rule.roles.keys() | (_DOUBLE.keys() if id_set >= _DOUBLE.keys() else {"52", "53"})
                if not (rule.roles.keys() <= id_set <= expected):
                    yield replace(base, note="neočakávané natívne výbery")
                    continue
            else:
                expected = rule.roles.keys()
            if dup or set(ids) != expected:
                yield replace(base, note="neočakávané natívne výbery")
                continue
        codes = {s.id: s for s in selections}
        cells_by_code = {code: c for code, c in pairs} if not dup else {}
        dc_recalc = bool(rule.double) and _dc_recalc_locked(cells_by_code)
        sem, roles_map = _semantics(rule, codes, params, teams, name, sport) if isinstance(params, (tuple, list)) else (None, {})
        if sem is None:
            yield replace(base, note="nepodporovaná čiara alebo nesúlad parametrov a tipov")
            continue
        emitted = replace(base, status=SUSPENDED, extra={**base.extra, "dc_recalc_locked": True}) if dc_recalc else base
        yield _classified(emitted, sem, roles_map, rule.evidence)
        full_double = set(ids) >= _DOUBLE.keys()
        double_id = f"{bid}/double"
        if double_id in seen_ids:
            continue
        if rule.double is True or (rule.double == "partial" and full_double):
            seen_ids.add(double_id)
            double = replace(emitted, id=double_id, name=f"{name} – dvojtip")
            yield _classified(double, Semantics(DOUBLE_CHANCE, 3, sem.period), _DOUBLE, rule.evidence)
        elif rule.double == "partial" and not full_double:
            # Neúplná dvojtipová sada (bežne bez „12“): výbery sa nesmú zahodiť – idú ako surový
            # neklasifikovaný trh `<id>/double` (nič neexportuje; zber ostáva celý).
            seen_ids.add(double_id)
            yield replace(emitted, id=double_id, name=f"{name} – dvojtip",
                          selections=tuple(replace(s, role=None) for s in base.selections if s.id in _DOUBLE),
                          note="neúplná dvojtipová sada (bez „12“) – surové výbery bez overeného významu")

def _classified(market: Market, sem: Semantics, roles: dict[str, str], evidence: str) -> Market:
    return replace(market, semantics=sem, extra={**market.extra, "evidence": evidence},
                   selections=tuple(replace(s, role=roles[s.id]) for s in market.selections if s.id in roles))


def _unassigned_participants(event: dict, bets: tuple) -> tuple[str, ...]:
    """BetParticipants nemá rolu ani meno; poradie ID nie je doklad orientácie."""
    ids = set()
    for bet in bets:
        if not isinstance(bet, dict) or str(bet.get("sportEventId")) != str(event["sportEventId"]):
            continue
        participants = bet.get("betParticipants")
        if not isinstance(participants, list):
            continue
        for p in participants:
            if isinstance(p, dict) and p.get("participantType") in ("team", "player"):
                native = p.get("participantId")
                if type(native) is int and native > 0:
                    ids.add(f"{p['participantType']}:{native}")
    return tuple(sorted(ids))


def _statistics_refs(event: dict) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    raw = event.get("statisticsId")
    stats = {"nike-statistics": raw} if isinstance(raw, str) and raw.isascii() and raw.isdecimal() else {}
    streams = event.get("streams")
    found = {s["streamId"] for s in streams
             if isinstance(s, dict) and s.get("providerName") == "Betradar"
             and s.get("streamType") == "LIVE_MATCH_TRACKER" and isinstance(s.get("streamId"), str)
             and s["streamId"].isascii() and s["streamId"].isdecimal()
             and s.get("id") == s.get("streamParamId") == s["streamId"]} if isinstance(streams, list) else set()
    if len(found) > 1 or (stats and found and raw not in found):
        return stats, tuple(sorted(("nike-betradar", ref) for ref in found))
    return ({"nike-betradar": next(iter(found))} if found else stats), ()


def prematch_fixture(event: dict, bets: Iterable[dict], at: float, slug: str = "", *, complete: bool = True,
                     classify: bool | None = None, special_bets: frozenset[str] = frozenset(),
                     max_age: float | None = None, freshness_policy: PrematchFreshnessPolicy | None = None,
                     transport: str = "REST:detail", keep_markets: bool = True) -> Fixture:
    """`classify=None` = význam len pri úplnom detaile (predvolené). Zoznam a neúplný detail sa
    klasifikujú podľa toho, čo ich vlastné polia dokazujú; `complete` hovorí len o úplnosti zoznamu trhov.
    `keep_markets=False` = iba hlavička zápasu (katalóg), trhy dodá neskorší detail."""
    if not isinstance(event, dict):
        raise ContractError("Niké event musí byť objekt")
    raw_eid = event.get("sportEventId")
    if isinstance(raw_eid, bool) or not isinstance(raw_eid, (str, int)) or not str(raw_eid).strip():
        raise ContractError("Niké event bez platného sportEventId")
    eid = str(raw_eid).strip()
    raw_sid = event.get("sportId")
    if isinstance(raw_sid, bool) or not isinstance(raw_sid, (str, int)) or not str(raw_sid).strip():
        raise ContractError("Niké event bez platného sportId")
    raw_parts = event.get("participants")
    participants = [text(p) for p in raw_parts] if isinstance(raw_parts, list) else []
    teams = tuple(participants) if event.get("matchTemplate") == "H2H" and len(participants) == 2 else (None, None)
    home, away = teams
    sport = SPORTS.get(slug)
    bets = tuple(bets) if isinstance(bets, Iterable) and not isinstance(bets, (str, bytes, dict)) else ()
    refs, alternatives = _statistics_refs(event)
    ttl = effective_max_age(freshness_policy) if max_age is None else float(max_age)
    # Dôkaz publikácie len pre PREMATCH: živý zápas má PREMATCH kópiu neplatnú okamžite (status CLOSED).
    evidence_at = None if event.get("isLive") is True else at
    markets = tuple(_markets(bets, at=at, sport=sport, teams=teams, special_bets=special_bets,
                             transport=transport, evidence_at=evidence_at,
                             classify=complete if classify is None else classify)) if keep_markets else ()
    count = event.get("betCount")
    tid = event.get("tournamentId")
    comp_id = (str(tid).strip() or None) if isinstance(tid, (str, int)) and not isinstance(tid, bool) else None
    extra = {"template": event.get("matchTemplate"), "sports_slug": slug,
             "unassigned_participant_ids": _unassigned_participants(event, bets)}
    if slug in ESPORT_GAMES:
        extra["esport_game"] = ESPORT_GAMES[slug]
    if is_srl_event(event):
        extra["srl"] = True
    return Fixture(eid, " – ".join(participants) or f"Niké {eid}", str(raw_sid), at, ttl, markets,
                   sport, text(event.get("tournamentName")), comp_id,
                   home, away, _start(event.get("expiration")), status=CLOSED if event.get("isLive") is True else OPEN,
                   complete=complete, declared_markets=count if type(count) is int and count >= 0 else None, observed_at=at,
                   url=_event_url(slug),
                   refs=refs, identity_extra_refs=tuple((sport or "", ns, rid) for ns, rid in alternatives),
                   extra=extra)


def market_review_evidence(fixtures: Iterable[Fixture], *, limit: int = 40) -> list[dict]:
    """Zoskupená natívna evidencia neklasifikovaných/sporných trhov pre spoločnú Review Queue (C10)."""
    groups: dict[tuple[str, str | None, str, str], dict] = {}
    for fx in fixtures:
        for m in fx.markets:
            if m.semantics is not None:
                continue
            reason = m.note or "unclassified"
            key = (fx.sport_raw, fx.sport, m.type_id or "", reason)
            g = groups.get(key)
            if g is None:
                g = {
                    "sport_raw": fx.sport_raw,
                    "sport": fx.sport,
                    "type_id": m.type_id,
                    "reason": reason,
                    "count": 0,
                    "fixtures": set(),
                    "sample_names": [],
                    "sample_selections": [],
                    "sample_odds": [],
                    "params_sample": [],
                }
                groups[key] = g
            g["count"] += 1
            g["fixtures"].add(fx.id)
            if m.name and m.name not in g["sample_names"] and len(g["sample_names"]) < 3:
                g["sample_names"].append(m.name)
            params = m.extra.get("params")
            if params and params not in g["params_sample"] and len(g["params_sample"]) < 3:
                g["params_sample"].append(list(params) if isinstance(params, (list, tuple)) else params)
            if not g["sample_selections"] and m.selections:
                g["sample_selections"] = [f"{s.id}:{s.name}" for s in m.selections[:6]]
                g["sample_odds"] = [s.price for s in m.selections[:6] if s.price is not None]
    ranked = sorted(groups.values(), key=lambda x: (-x["count"], str(x["sport_raw"]), str(x["type_id"])))[:limit]
    return [
        {
            "sport_raw": g["sport_raw"],
            "sport": g["sport"],
            "type_id": g["type_id"],
            "reason": g["reason"],
            "count": g["count"],
            "fixture_count": len(g["fixtures"]),
            "sample_names": g["sample_names"],
            "sample_selections": g["sample_selections"],
            "sample_odds": g["sample_odds"],
            "params_sample": g["params_sample"],
        }
        for g in ranked
    ]
