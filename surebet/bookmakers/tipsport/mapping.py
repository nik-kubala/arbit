"""Tipsport SK -> kontrakt zbernej vrstvy: každý zápas, trh a výber; význam len tam, kde je doložený.

Čisté funkcie bez siete a hodín. Vstupom je normalizovaný tvar, ktorý drží `surebet/tipsport_feed`:
LIVE zápas z `feed.TipsportMatch` (`/snapshot` receivera) a predzápasovú snímku z
`prematch.PrematchFeed` (`/prematch/snapshot`). Oba tvary majú rovnaké kľúče trhu a výberu
(`event_id`, `event_group_id`, `name`, `label`, `selections[].opp_id/label/name/odd/betting_enabled`),
preto ich mapuje jedna dvojica funkcií.

Do kontraktu ide VŠETKO, čo stávkovka poslala. `Semantics` dostane trh iba pri presnej zhode
natívneho typu, presnej sady výsledkov a športu s doloženým pravidlom (`RULES`); inak `semantics=None`
a dôvod v `note`. Kľúče scannera (h2h, totals_2.5 …) sem nepatria – vznikajú v
`surebet/ingestion/semantics.py` z `Semantics`, nikdy z názvu trhu.
"""
from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable, Iterable, Mapping

from ...ingestion.contract import (BTTS, CLOSED, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, INTERVAL, MARGIN,
                                   MATCH, NOT_APPLICABLE, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS,
                                   WINNER, ContractError, Fixture, Market, Selection, Semantics, valid_price)
from . import INFO

SITE = "https://www.tipsport.sk"

# Natívne polia trhu, ktoré sa prenesú do `Market.extra`, keď ich riadok obsahuje. Sú to doklady
# pôvodu (tabuľka, box, podmienka, príznak split-stake) – význam trhu z nich mapping neodvodzuje.
_NATIVE_MARKET_KEYS = ("table_id", "table_name", "box_id", "box_name", "box_name_position",
                       "box_name_visible", "quarter_line", "count_active_opp", "event_note_id",
                       "event_stat_id")

# SUPERSPORT id -> šport scannera. Zdroj: katalóg `GET /rest/offer/v6/sports` (25 SUPERSPORT uzlov,
# snímka 5. 11. 2026) a `superSports` v LE snímke. Mapuje sa podľa ID, nie podľa názvu.
SPORTS: dict[int, str] = {16: "soccer", 23: "icehockey", 43: "tennis", 7: "basketball",
                          47: "volleyball", 40: "tabletennis", 20: "handball", 188: "esports"}
# Zbierané, ale zámerne bez športu scannera (iný šport, nie variant overeného): ostanú `sport_unmapped`,
# aby sa nespárovali s iným športom. Virtuálne/e-varianty sa na reálne športy nemapujú.
UNMAPPED_SPORTS: dict[int, str] = {
    2: "Americký futbal", 6: "Baseball", 11: "Box", 14: "Florbal", 17: "Futsal", 18: "Golf",
    25: "Spoločenské stávky", 26: "Motošport", 31: "Rugby", 35: "Alpské lyžovanie", 37: "Snooker",
    39: "Squash", 41: "Šachy", 42: "Šípky", 45: "Vodné pólo", 49: "Dostihy", 58: "Penalty Aréna",
    88: "Bedminton", 208: "Bojové športy"}
# Skóre posielame len tam, kde je jeho tvar ("1:0" -> "1-0") overený proti iným zdrojom.
SCORE_SPORTS = {"soccer", "esports"}

# Presné sady natívnych labelov výsledkov. `1`/`0`/`2` = domáci/remíza/hostia, `10`/`02`/`12` = dvojitá šanca.
LABELS_3WAY = frozenset({"1", "0", "2"})
LABELS_2WAY = frozenset({"1", "2"})
LABELS_DOUBLE_CHANCE = frozenset({"10", "12", "02"})
ROLES_3WAY = {"1": "home", "0": "draw", "2": "away"}
ROLES_2WAY = {"1": "home", "2": "away"}
ROLES_DOUBLE_CHANCE = {"10": "1X", "12": "12", "02": "X2"}

# Bunky čiarových trhov LIVE nesú rolu v labeli, nie v mene tímu:
# `- 2.5` / `+ 2.5` = under/over, `1 (+ 15.5)` / `2 (- 15.5)` = domáci/hostia + čiara domácich.
# Obe bunky musia po prečítaní dať tú istú čiaru so zrkadlovým znamienkom, inak trh nemá význam.
_TOTALS_LABEL = re.compile(r"^([+-])\s*([0-9]+(?:\.[0-9]+)?)$")
_HANDICAP_LABEL = re.compile(r"^([12])\s*\(\s*([+-])\s*([0-9]+(?:\.[0-9]+)?)\s*\)$")
# Segment trhu je v `label` ("2.s" -> set2, "1.št" -> quarter1, "1.pol" -> half1); nezachytený tvar =
# bez významu.
_SEGMENT = {"set": re.compile(r"^([1-7])\.s$"), "quarter": re.compile(r"^([1-4])\.št$"),
            "half": re.compile(r"^([12])\.pol$")}

_CONTACT = frozenset({"soccer", "icehockey", "basketball", "handball"})   # športy s remízou v riadnom čase
_HALF = frozenset({"soccer", "basketball", "handball"})                   # športy s doloženým polčasom
_NO_DRAW = frozenset({"tennis", "tabletennis", "volleyball", "esports"})  # dvojcestný víťaz bez remízy


@dataclass(frozen=True)
class Verdict:
    """Výsledok klasifikácie: význam, roly, dôvod a dôkaz pravidla (text pre Review Queue).

    `evidence` je naplnené len pri klasifikovanom trhu a kopíruje odôvodnenie konkrétneho
    pravidla (RULES/LINED/WINNER_SEGMENTS/NAMED) – mapping žiadne vyhodnotenie stávok
    nevymýšľa ani nepotvrdzuje, len odkazuje, odkiaľ význam pochádza.
    """
    semantics: Semantics | None
    roles: dict[str, str]
    note: str | None
    evidence: str | None = None


@dataclass(frozen=True)
class Rule:
    """Jedno pravidlo: presná sada labelov -> význam, pre ktoré športy a s akým dôkazom."""
    labels: frozenset[str]
    semantics: Semantics
    sports: frozenset[str]
    roles: Mapping[str, str]
    evidence: str


_WINNER_3_REG = Semantics(WINNER, 3, MATCH, REGULATION)
_WINNER_2_NA = Semantics(WINNER, 2, MATCH, NOT_APPLICABLE)
_DOUBLE_CHANCE_3_REG = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)

_R3 = Rule(LABELS_3WAY, _WINNER_3_REG, _CONTACT, ROLES_3WAY,
           "3 výsledky 1/0/2 s remízou; v hokeji/basketbale/hádzanej existuje remíza len v riadnom čase, "
           "pre futbal je to pravidlo prevzaté z legacy providera (providers/tipsport_sk_live.py:1-10)")
_R2 = Rule(LABELS_2WAY, _WINNER_2_NA, _NO_DRAW, ROLES_2WAY,
           "2 výsledky 1/2 a remíza v týchto športoch neexistuje; volejbal je doložený záznamom LIVE "
           "(`live_capture_2026-11-05.jsonl`: trh „Zápas“ s labelmi 1/2 bez segmentu), ostatné ako legacy provider")
_RDC = Rule(LABELS_DOUBLE_CHANCE, _DOUBLE_CHANCE_3_REG, _CONTACT, ROLES_DOUBLE_CHANCE,
            "labely 10/02/12 sú presne doplnky 1/X/2 a sedia v tom istom trhu/riadku ako 1X2 "
            "(eventTable t-1gp1-1 bunka 2, offer stĺpce 10/02/12 vedľa 1/0/2)")


@dataclass(frozen=True)
class LinedRule:
    """Čiarový trh (totaly/handicap): rodina natívneho typu -> jednotka, šport, rozsah a obdobie."""
    family: str              # TOTALS / HANDICAP
    unit: str                # games / points
    sports: frozenset[str]
    scope: str               # REGULATION / OVERTIME / NOT_APPLICABLE
    period_from: str         # "match" (bez segmentu) / "set" / "quarter" (z `label`)
    evidence: str


@dataclass(frozen=True)
class WinnerSetRule:
    """Víťaz segmentu (set/štvrtina/polčas): presná sada labelov -> význam s obdobím zo segmentu."""
    labels: frozenset[str]
    way: int
    sports: frozenset[str]
    period_from: str
    scope: str
    evidence: str


@dataclass(frozen=True)
class NamedRule:
    """Trh bez kódov výsledkov: roly sa čítajú z mien výberov, ktoré v tom istom zápase nesú doloženú rolu.

    Používa sa len tam, kde bunky nenesú kódy výsledkov (prematch detail ich má ako poradové čísla
    ponuky) a meno účastníka je jediný dôkaz o role. Množina rolí musí sedieť presne; neznáme alebo
    nejednoznačné meno = trh bez významu.
    """
    semantics: Semantics
    roles: frozenset[str]
    sports: frozenset[str]
    evidence: str


# Čiarové trhy: kľúč = rodina natívneho typu (`family(code)`). Dôkaz je v type, názve trhu a bunkách;
# jednotka a rozsah sa neodhadujú. Predĺženie sa klasifikuje len tam, kde ho typ/názov výslovne uvádza.
LINED: dict[str, LinedRule] = {
    "ASIAN_TOTAL_WHOLE_MATCH_GAMS": LinedRule(
        TOTALS, "games", frozenset({"tennis"}), NOT_APPLICABLE, "match",
        "typ …WHOLE_MATCH_GAMS a názov „Počet gamov v zápase“; bunky „- N“/„+ N“ (Menej/Viac), tenis "
        "nemá predĺženie → rozsah na"),
    "ASIAN_TOTAL_SET_GAMS": LinedRule(
        TOTALS, "games", frozenset({"tennis"}), NOT_APPLICABLE, "set",
        "typ …SET_GAMS, bunky „- N“/„+ N“; obdobie z `label` „N.s“ (long_label „Počet gamov v N. sete“)"),
    "ASIAN_TOTAL_SET_POINTS": LinedRule(
        TOTALS, "points", frozenset({"tabletennis", "volleyball"}), NOT_APPLICABLE, "set",
        "typ …SET_POINTS, bunky „- N“/„+ N“; obdobie z `label` „N.s“ (long_label „Počet bodov v N. sete“)"),
    "ASIAN_TOTAL_QUARTER_POINTS": LinedRule(
        TOTALS, "points", frozenset({"basketball"}), REGULATION, "quarter",
        "typ …QUARTER_POINTS, bunky „- N“/„+ N“; obdobie z `label` „N.št“ (long_label „Počet bodov v N. "
        "štvrtine“); štvrtina je vždy riadny čas (segment nemôže obsahovať predĺženie)"),
    "ASIAN_TOTAL_HALFTIME_POINTS": LinedRule(
        TOTALS, "points", frozenset({"basketball"}), REGULATION, "half",
        "typ …HALFTIME_POINTS, bunky „- N“/„+ N“; obdobie z `label` „N.pol“ (long_label „Počet bodov v N. "
        "polčase“); polčas je vždy riadny čas (segment nemôže obsahovať predĺženie)"),
    "ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS": LinedRule(
        TOTALS, "points", frozenset({"basketball"}), OVERTIME, "match",
        "typ aj názov „Počet bodov vrátane predĺženia“ → rozsah predĺženie (OVERTIME); bunky „- N“/„+ N“"),
    "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME": LinedRule(
        HANDICAP, "points", frozenset({"basketball"}), OVERTIME, "match",
        "typ …HANDICAP_WHOLE_MATCH_WITH_OVERTIME, názov „Handicap vrátane predĺženia“; bunky "
        "„1 (+ N)“/„2 (- N)“ = domáci/hostia so zrkadlovou čiarou → rozsah predĺženie"),
}

# Víťaz segmentu: kľúč = rodina natívneho typu; obdobie zo segmentu, nie z čísla skupiny.
WINNER_SEGMENTS: dict[str, WinnerSetRule] = {
    "WINNER_2W_SET": WinnerSetRule(
        LABELS_2WAY, 2, frozenset({"tennis", "tabletennis", "volleyball"}), "set", NOT_APPLICABLE,
        "typ WINNER_2W_SET a bunky 1/2 (bez remízy); obdobie z `label` „N.s“ (long_label „Víťaz N. setu“)"),
    "WINNER_QUARTER": WinnerSetRule(
        LABELS_3WAY, 3, frozenset({"basketball"}), "quarter", REGULATION,
        "typ WINNER_QUARTER, bunky 1/0/2 vrátane „Remíza“; obdobie z `label` „N.št“ (long_label „Výsledok "
        "N. štvrtiny“); remíza v štvrtine existuje len v riadnom čase, preto 3-cestný"),
    # Ten istý typ nesie oba polčasy: v zázname `live_capture_2026-11-05.jsonl` má basketbalový trh
    # `label` „2.pol“ a futbalový „1.pol“, preto sa obdobie čítá z `label`, nie z kódu trhu.
    "WINNER_HALFTIME": WinnerSetRule(
        LABELS_3WAY, 3, _HALF, "half", REGULATION,
        "typ WINNER_HALFTIME, bunky 1/0/2 vrátane „Remíza“; obdobie z `label` „N.pol“ (long_label „Výsledok "
        "N. polčasu“) – kód trhu majú oba polčasy rovnaký; remíza v polčase je len riadny čas"),
}

# Kľúč = (rodina natívneho typu trhu, presný názov trhu alebo None). Rodina vzniká z kódu odrezaním
# čísla skupiny/tabuľky ("WINNER_3W-1/1" -> "WINNER_3W"); číslo skupiny sa v záznamoch mení rovnako pre
# celý zápas aj pre polčas, preto sa ním obdobie nedá určiť (rozhoduje názov tabuľky).
RULES: dict[tuple[str, str | None], tuple[Rule, ...]] = {
    ("WINNER_3W_2W_2W_3U", None): (_R3, _RDC),                  # LIVE eventGroupId
    ("WINNER_3W_2W_2W_2U", None): (_R2,),                       # LIVE eventGroupId
    ("WINNER_WHOLE_MATCH", None): (_R3, _R2, _RDC),             # PREMATCH offer matchView
    ("WINNER_3W", "Výsledok zápasu"): (_R3, _RDC),              # PREMATCH detail eventStatId
    # Tenis detail: `WINNER_2W-1/1` „Víťaz zápasu“ s kódmi 1/2 (archív kozlov: bunky 1=S.Kozlov,
    # 2=De Jonge) – tie isté roly ako LIVE `WINNER_3W_2W_2W_2U`. Kľúč je na názve tabuľky, nie na
    # prípone: `WINNER_2W-1/0` „…do rozhodnutia“ je iný trh (viditeľne iné vyhodnotenie) a nesmie
    # sa ňou zasiahnuť; `WINNER_2W-1/s` nemá kódy výsledkov vôbec.
    ("WINNER_2W", "Víťaz zápasu"): (_R2,),
}
# Tabuľky bez kódov výsledkov: kľúč = (rodina natívneho typu, presný názov tabuľky). Obdobie je v názve
# tabuľky, roly sa čítajú z mien výberov, ktoré v tom istom zápase doložil trh s kódmi (`known`).
# Periodické názvy („Výsledok 2. polčasu“, „Víťaz 1. setu“) pokrýva `_named_period` – tento slovník
# ostáva len pre archivovaný presný názov, ktorý si zaslúži vlastný dôkaz.
NAMED: dict[tuple[str, str], tuple[NamedRule, ...]] = {
    ("WINNER_3W", "Výsledok 1. polčasu"): (
        NamedRule(Semantics(WINNER, 3, "half1", REGULATION), frozenset({"home", "draw", "away"}), _HALF,
                  "tabuľka `eventStatId` WINNER_3W-1/2 s názvom „Výsledok 1. polčasu“ v zázname "
                  "`prematch/match_detail_8424987.json` (bunky 10001/10003/10005): meno domáceho/hostia/"
                  "„Remíza“ je v tom istom zápase doložené kódmi 1/0/2; legacy providers/extension.py:985-990 "
                  "mapuje poradové čísla, ale iba pre futbal"),
        NamedRule(Semantics(DOUBLE_CHANCE, 3, "half1", REGULATION), frozenset({"1X", "X2", "12"}), _HALF,
                  "druhá tabuľka „Výsledok 1. polčasu“ (eventId 2295367311) nesie mená „Neprehra Viborg Ž“, "
                  "„Nebude remíza“, „Neprehra Esbjerg Ž“, ktoré v tom istom zápase doložili kódy 10/12/02 "
                  "(tabuľka „Výsledok zápasu“, eventId 2295367314)"),
    ),
}
# Typy, ktoré poznáme a zámerne neklasifikujeme – konkrétny dôvod namiesto všeobecného „neoverené“.
# Typy s pravidlom (RULES/LINED/WINNER_SEGMENTS) tu nie sú: keby dáta mali inú sadu výsledkov, classify
# vráti konkrétny dôvod sám (neočakávaná/neúplná sada), nikdy tichý preklep.
KNOWN_UNMAPPED: dict[str, str] = {
    "ASIAN_TOTAL": "detailový počet gólov/gamov: nepodporovaný šport, prípona (napr. -1/0 do rozhodnutia), "
                   "celá alebo štvrťová čiara",
    "ASIAN_HANDICAP_2W_AWAY": "detailový handicap: nepodporovaný šport, prípona, nepolovičná čiara alebo "
                              "nedoložené mená tímov",
    "ASIAN_HANDICAP_2W_HOME": "detailový handicap: nepodporovaný šport, prípona, nepolovičná čiara alebo "
                              "nedoložené mená tímov",
    "TOTAL_PARTICIPANT": "počet gólov jedného tímu: chýba doložená strana v mene boxu, nepodporovaná prípona "
                         "alebo nepolovičná čiara",
    "BOTH_SHOOTS_X_GOALS": "obaja dajú aspoň X gólov (prah je v názve boxu), klasifikuje sa len „1 a viac gólov“ "
                           "pre futbal/hokej",
    "BOTH_SHOOT_GOALS": "každý tím dá aspoň 1 gól (= „obaja dajú“); pre LIVE futbal nie je doložený, "
                        "pre ponuku sa klasifikuje len BOTH_SHOOT_GOALS_1",
    "HALFTIME_VS_FULLTIME": "polčas a výsledok zápasu spolu: nepodporovaný šport alebo neúplná 9-cestná sada mien",
    "HALFTIME_OR_FULLTIME": "polčas alebo výsledok zápasu; scanner takú rodinu nepozná",
    "WINNER_2W_FRAME": "víťaz framu v snookri; snooker nie je šport scannera",
    "WINNER_2W_MAP": "víťaz mapy; mapy sú jednotka, ktorú scanner neporovnáva",
    "WINNER_GAME": "víťaz gamu v tenise; vyhodnotenie gamu nie je doložené",
    "WINNER_RACE": "víťaz turnaja (golf, 9 účastníkov), nie zápas dvoch strán",
    "XTH_GOAL": "kto dá N-tý gól zápasu; nie je víťaz zápasu",
    "ASIAN_TOTAL_WHOLE_MATCH_FRAMES": "počet framov za zápas (snooker); scanner framy neporovnáva",
    "TOTAL_ROUNDS_MAP_ROUNDS": "počet kôl v mape (ešporty); esporty spájajú hry s rôznymi pravidlami a mapy "
                               "scanner neporovnáva",
    "ASIAN_TOTAL_HALFTIME_GOALS": "futbalový LIVE polčasový total gólov nie je doložený pre LIVE vetvu",
    "ASIAN_TOTAL_WHOLE_MATCH_GOALS": "LIVE total gólov celého zápasu (futbal/hokej/ešporty) nie je doložený",
    "TOP_MATCHES": "TOP prehľad nemá identitu typu trhu (len bunky 1/0/2/10/02), preto sa neklasifikuje",
    "WINNER_3W": "víťaz úseku z detailu nesie v bunkách poradové čísla ponuky (10001...), nie kódy "
                 "výsledkov 1/0/2; rola sa čítá z mien, ktoré v tom istom zápase doložil trh s kódmi, "
                 "bez nich sa trh neklasifikuje",
    "WINNER_OR_LEAD": "víťaz alebo vedúci tím (tenis/futbal detail „Víťaz alebo vedúci…“); takú rodinu "
                      "scanner nepozná",
    "MATCH_BET_AND_TOTALS": "kombinácia výsledku a počtu gólov: vyžaduje úplnú sadu kombinácií, polovičnú čiaru "
                            "a doložené mená tímov (čiastočné riadky sa neklasifikujú)",
    "EXACT_RESULT": "presný výsledok (futbal 1:0/1:1/…); scanner presné skóre neporovnáva",
    "HIGHEST_SCORING_PERIOD": "v ktorom polčase padne najviac gólov; scanner takú rodinu nepozná",
    "WINS_AT_LEAST_X_GAMEPARTS": "tím vyhrá aspoň jeden polčas alebo N. polčas vyhrá obidva polčasy; "
                                 "scanner takú rodinu nepozná",
    "WINNER_2W": "víťaz setu z detailu („Víťaz 1. setu“, WINNER_2W-1/s) nesie v bunkách poradové čísla "
                 "ponuky; rola sa číta z mien doložených zápasovým víťazom toho istého zápasu, bez nich "
                 "sa trh neklasifikuje; prípona -1/0 („Víťaz zápasu do rozhodnutia“) má neznáme "
                 "vyhodnotenie a neklasifikuje sa nikdy",
    "DRAW_NO_BET": "výsledok zápasu bez remízy: vyžaduje podporovaný šport a doložené mená oboch tímov",
    "WINNER_FIRST_GAME_PART": "ponuka 1. časti hry: nepodporovaný šport (napr. basketbal je nejednoznačný "
                              "1. štvrtina vs. 1. polčas) alebo nedoložené mená tímov",
}
UNVERIFIED = "typ trhu nie je overený"


def _clean_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, int) and abs(value) >= 10**30:
        return None
    s = str(value).strip()
    return s or None


def _seq(value: Any) -> list[Any] | tuple[Any, ...]:
    return value if isinstance(value, (list, tuple)) else ()


def sport(super_sport_id: Any) -> tuple[str | None, str]:
    """-> (šport scannera alebo None, natívne ID športu ako `sport_raw`)."""
    raw = "" if super_sport_id is None else str(super_sport_id)
    if isinstance(super_sport_id, bool):
        return None, raw
    try:
        key = int(super_sport_id)
    except (TypeError, ValueError, OverflowError):
        return None, raw
    return SPORTS.get(key), raw


def family(code: str) -> str:
    """Natívny typ trhu -> rodina bez čísla skupiny/tabuľky: `WINNER_3W-1/1` -> `WINNER_3W`.

    Zlučuje aj rozdiely veľkosti písmen medzi endpointmi: detail nesie `Xth_GOAL-1/1` (archív
    probe-19/20), LIVE `XTH_GOAL` – tabuľka „Kto dá v zápase“ s bunkami 1/Nikto/2 je ten istý
    typ trhu. Skupinové číslo za pomlčkou sa zahadzuje, pretože ho archív používa protichodne
    (`WINNER_3W-1/2` = 1. polčas, ale `TOTAL_PARTICIPANT-1/0` = celý zápas a `ASIAN_TOTAL-1/0` =
    vrátane predĺženia): obdobie ani rozsah z neho nevyplýva, rozhoduje názov tabuľky alebo `label`.
    """
    return code.split("-", 1)[0].strip().upper()


def _labels(raw_market: Mapping[str, Any]) -> list[str]:
    return [str(sel.get("label") or "") for sel in _seq(raw_market.get("selections")) if isinstance(sel, Mapping)]


def _period(period_from: str, segment: Any) -> str | None:
    """Obdobie trhu: "match" vyžaduje segment None; "set"/"quarter" čítajú číslo z `label`."""
    if period_from == "match":
        return MATCH if segment in (None, "") else None
    match = _SEGMENT[period_from].match(str(segment or ""))
    return f"{period_from}{match.group(1)}" if match else None


def _totals_labels(labels: list[str]) -> tuple[float, dict[str, str]] | None:
    """Dve bunky „- N“/„+ N“ s rovnakým N -> (čiara, roly). Iný tvar alebo nezhoda = None."""
    values: dict[str, float] = {}
    roles: dict[str, str] = {}
    for label in labels:
        match = _TOTALS_LABEL.match(label)
        if match is None or match.group(1) in values:
            return None
        val = float(match.group(2))
        if not math.isfinite(val) or val < 0:
            return None
        values[match.group(1)] = val
        roles[label] = "over" if match.group(1) == "+" else "under"
    if set(values) != {"+", "-"} or values["+"] != values["-"]:
        return None
    return values["+"], roles


def _handicap_labels(labels: list[str]) -> tuple[float, dict[str, str]] | None:
    """Dve bunky „1 (+ N)“/„2 (- N)“ -> (čiara domácich, roly). Čiara hostí musí byť zrkadlo."""
    sides: dict[str, float] = {}
    roles: dict[str, str] = {}
    for label in labels:
        match = _HANDICAP_LABEL.match(label)
        if match is None or match.group(1) in sides:
            return None
        value = float(match.group(3))
        if not math.isfinite(value):
            return None
        sides[match.group(1)] = -value if match.group(2) == "-" else value
        roles[label] = "home" if match.group(1) == "1" else "away"
    if set(sides) != {"1", "2"} or sides["1"] != -sides["2"]:
        return None
    return sides["1"], roles


def _half_step(line: float) -> bool:
    """Binárna klasifikácia čiarových trhov je definovaná len pre čiaru `.5` (archivovaný tvar).

    Celá čiara (napr. 2.0) vracia vklad pri presnom výsledku (push) a štvrťová (2.25/2.75)
    delí vklad na dve čiary (split-stake; v detaile ju označuje `box.quarterLine=True`, archív
    probe-19). Ani jedna nie je binárna noha, ktorú scanner porovnáva.
    """
    return math.isfinite(line) and math.isfinite(line * 2) and abs((line * 2) % 2 - 1) < 1e-9


def _lined(rule: LinedRule, sport_name: str | None, labels: list[str],
           segment: Any) -> Verdict:
    if sport_name not in rule.sports:
        return Verdict(None, {}, f"čiarový typ pre šport {sport_name!r} nie je doložený")
    period = _period(rule.period_from, segment)
    if period is None:
        return Verdict(None, {}, f"obdobie {segment!r} nie je doložené pre čiarový trh")
    parsed = _totals_labels(labels) if rule.family == TOTALS else _handicap_labels(labels)
    if parsed is None:
        return Verdict(None, {}, f"neočakávané bunky {sorted(labels)} pre čiarový trh ({rule.family})")
    line, roles = parsed
    if not _half_step(line):
        return Verdict(None, {}, (f"čiara {line} nie je polovičná (.5): celá čiara má push a štvrťová "
                                  f"delený vklad – binárny význam je doložený len pre .5"))
    return Verdict(Semantics(rule.family, 2, period, rule.scope, rule.unit, line), roles, None, rule.evidence)


def _segment_winner(rule: WinnerSetRule, sport_name: str | None, labels: list[str],
                    segment: Any) -> Verdict:
    if frozenset(labels) != rule.labels:
        return Verdict(None, {}, f"neočakávaná sada výsledkov {sorted(labels)} pre typ víťaza segmentu")
    if sport_name not in rule.sports:
        return Verdict(None, {}, f"víťaz segmentu pre šport {sport_name!r} nie je doložený")
    period = _period(rule.period_from, segment)
    if period is None:
        return Verdict(None, {}, f"obdobie {segment!r} nie je doložené pre víťaza segmentu")
    roles = ROLES_2WAY if rule.way == 2 else ROLES_3WAY
    return Verdict(Semantics(WINNER, rule.way, period, rule.scope),
                   {label: roles[label] for label in labels}, None, rule.evidence)


def _norm_known(known: Mapping[str, str | None] | None) -> dict[str, str | None]:
    """Očistenie medzier v kľúčoch `known` (živá ponuka vie niesť medzeru na konci mena tímu)."""
    if not known:
        return {}
    out: dict[str, str | None] = {}
    for raw_k, role in known.items():
        k = str(raw_k).strip()
        if not k:
            continue
        if k not in out:
            out[k] = role
        elif out[k] != role:
            out[k] = None
    return out


def _named(rules: tuple[NamedRule, ...], sport_name: str | None, labels: list[str], names: list[str],
           known: Mapping[str, str | None] | None) -> Verdict:
    """Roly z mien výberov: meno musí mať v tom istom zápase doloženú rolu a sada rolí musí sedieť presne."""
    kn = _norm_known(known)
    if not kn or len(names) != len(labels):
        return Verdict(None, {}, "bunky nemajú kódy výsledkov a mená výberov nie sú doložené v tom istom zápase")
    roles = {label: kn.get(selection_name.strip()) for label, selection_name in zip(labels, names)}
    unknown = [selection_name for label, selection_name in zip(labels, names) if roles[label] is None]
    if unknown:
        return Verdict(None, {}, f"neznáme mená výberov {sorted(unknown)} – rola sa nedá určiť")
    if sport_name not in {sport for rule in rules for sport in rule.sports}:
        return Verdict(None, {}, f"tabuľka bez kódov pre šport {sport_name!r} nie je doložená")
    for rule in rules:
        if sport_name in rule.sports and len(roles) == len(rule.roles) and set(roles.values()) == rule.roles:
            return Verdict(rule.semantics, roles, None, rule.evidence)
    return Verdict(None, {}, f"mená výberov {sorted(names)} nedávajú doloženú sadu rolí")


# Periodické tabuľky detailu bez kódov výsledkov: obdobie je doslovne v názve tabuľky („Výsledok
# 2. polčasu“, „Výsledok 1..4. štvrtiny“, „Výsledok 1..3. tretiny“, „Víťaz 1..7. setu“), roly z mien
# doložených trhom s kódmi.
_PERIOD_HALF = re.compile(r"^Výsledok ([12])\. polčasu$")
_PERIOD_QUARTER = re.compile(r"^Výsledok ([1-4])\. štvrtiny$")
_PERIOD_THIRD = re.compile(r"^Výsledok ([1-3])\. tretiny$")
_PERIOD_SET_WINNER = re.compile(r"^Víťaz ([1-7])\. setu$")

_WINNER_NAMED = NamedRule(Semantics(WINNER, 3, "half1", REGULATION), frozenset({"home", "draw", "away"}), _HALF,
                          "mená domáci/remíza/hostia doložené kódmi 1/0/2 v tom istom zápase")
_DC_NAMED = NamedRule(Semantics(DOUBLE_CHANCE, 3, "half1", REGULATION), frozenset({"1X", "X2", "12"}), _HALF,
                      "mená „Neprehra…“/„Nebude remíza“ doložené kódmi 10/12/02 v tom istom zápase")
_BASKETBALL = frozenset({"basketball"})
_ICEHOCKEY = frozenset({"icehockey"})
_SOCCER = frozenset({"soccer"})
_TENNIS = frozenset({"tennis"})
_SOCCER_HANDBALL = frozenset({"soccer", "handball"})
_SOCCER_HANDBALL_HOCKEY = frozenset({"soccer", "handball", "icehockey"})
_SOCCER_HOCKEY = frozenset({"soccer", "icehockey"})
_SET_SPORTS = frozenset({"tennis", "tabletennis", "volleyball"})


@lru_cache(maxsize=512)
def _named_period(fam: str, table_name: str, sport_name: str | None) -> tuple[NamedRule, ...] | None:
    """Pravidlá tabuľky bez kódov odvodené z obdobia v názve; neznámy tvar alebo šport bez obdobia = None."""
    tname = table_name or ""
    if fam == "WINNER_3W":
        for pat, prefix, allowed in (
            (_PERIOD_HALF, "half", _HALF),
            (_PERIOD_QUARTER, "quarter", _BASKETBALL),
            (_PERIOD_THIRD, "period", _ICEHOCKEY),
        ):
            m = pat.match(tname)
            if not m:
                continue
            period = f"{prefix}{m.group(1)}"
            if sport_name in allowed:
                return tuple(
                    NamedRule(replace(rule.semantics, period=period, scope=REGULATION), rule.roles, allowed,
                              f"{rule.evidence}; obdobie {period} je doslovne v názve tabuľky „{tname}“")
                    for rule in (_WINNER_NAMED, _DC_NAMED))
            return ()
    if fam == "WINNER_2W":
        set_match = _PERIOD_SET_WINNER.match(tname)
        if set_match:
            if sport_name in _SET_SPORTS:
                period = f"set{set_match.group(1)}"
                return (NamedRule(Semantics(WINNER, 2, period, NOT_APPLICABLE), frozenset({"home", "away"}),
                                  _SET_SPORTS,
                                  f"tabuľka „{tname}“ nesie mená hráčov doložené kódmi 1/2 víťaza zápasu; "
                                  f"remíza v sete neexistuje (zodpovedá LIVE typu WINNER_2W_SET)"),)
            return ()
    return None


# ------------------------------------------------------------------ PREMATCH detail & ponuka (v3/matches, v2/offer)
_OU_NAME_RE = re.compile(r"^(Menej|Viac) ako ([0-9]+(?:\.[0-9]+)?)$")
_AH_NAME_RE = re.compile(r"^(.+?)\s+([+-])([0-9]+(?:\.[0-9]+)?)$")
_COMBO_OU_NAME_RE = re.compile(r"^(.+?)\s+a\s+(Menej|Viac) ako ([0-9]+(?:\.[0-9]+)?)$")
_OU_BTTS_NAME_RE = re.compile(r"^(Menej|Viac) ako ([0-9]+(?:\.[0-9]+)?)\s+a každý tím dá gól - (áno|nie)$")
_EXACT_INT_RE = re.compile(r"^([0-9]+)$")
_RANGE_INT_RE = re.compile(r"^([0-9]+)-([0-9]+)$")
_PLUS_INT_RE = re.compile(r"^([0-9]+)(?:\+| a viac)$")
_MARGIN_NAME_RE = re.compile(r"^(.+?)\s+o\s+([1-9][0-9]*)\s+(presne|a viac)$")

_DETAIL_TOTALS: dict[tuple[str, str], tuple[str, str, str, frozenset[str], str]] = {
    ("ASIAN_TOTAL-1/1", "Počet gólov v zápase"): (
        MATCH, REGULATION, "goals", _SOCCER_HANDBALL_HOCKEY,
        "detail ASIAN_TOTAL-1/1 „Počet gólov v zápase“ (Menej/Viac ako x.5, riadny čas)"),
    ("ASIAN_TOTAL-1/1", "Počet gamov v zápase"): (
        MATCH, NOT_APPLICABLE, "games", _TENNIS,
        "detail ASIAN_TOTAL-1/1 „Počet gamov v zápase“ (Menej/Viac ako x.5, tenis)"),
    ("ASIAN_TOTAL-1/2", "Počet gólov v 1. polčase"): (
        "half1", REGULATION, "goals", _SOCCER_HANDBALL,
        "detail ASIAN_TOTAL-1/2 „Počet gólov v 1. polčase“ (Menej/Viac ako x.5, riadny čas)"),
    ("ASIAN_TOTAL-2/2", "Počet gólov v 2. polčase"): (
        "half2", REGULATION, "goals", _SOCCER_HANDBALL,
        "detail ASIAN_TOTAL-2/2 „Počet gólov v 2. polčase“ (Menej/Viac ako x.5, riadny čas)"),
}
_DETAIL_TEAM_TOTALS: dict[tuple[str, str], tuple[str, frozenset[str], str]] = {
    ("TOTAL_PARTICIPANT-1/1", "Počet gólov tímu v zápase"): (
        MATCH, _SOCCER_HANDBALL_HOCKEY,
        "detail TOTAL_PARTICIPANT-1/1 „Počet gólov tímu v zápase“ (strana z mena boxu v known, riadny čas)"),
    ("TOTAL_PARTICIPANT-1/2", "Počet gólov tímu v 1. polčase"): (
        "half1", _SOCCER_HANDBALL,
        "detail TOTAL_PARTICIPANT-1/2 „Počet gólov tímu v 1. polčase“ (strana z mena boxu v known)"),
    ("TOTAL_PARTICIPANT-2/2", "Počet gólov tímu v 2. polčase"): (
        "half2", _SOCCER_HANDBALL,
        "detail TOTAL_PARTICIPANT-2/2 „Počet gólov tímu v 2. polčase“ (strana z mena boxu v known)"),
    ("TOTAL_PARTICIPANT-1/3", "Počet gólov tímu v 1. tretine"): (
        "period1", _ICEHOCKEY,
        "detail TOTAL_PARTICIPANT-1/3 „Počet gólov tímu v 1. tretine“ (strana z mena boxu v known)"),
    ("TOTAL_PARTICIPANT-2/3", "Počet gólov tímu v 2. tretine"): (
        "period2", _ICEHOCKEY,
        "detail TOTAL_PARTICIPANT-2/3 „Počet gólov tímu v 2. tretine“ (strana z mena boxu v known)"),
    ("TOTAL_PARTICIPANT-3/3", "Počet gólov tímu v 3. tretine"): (
        "period3", _ICEHOCKEY,
        "detail TOTAL_PARTICIPANT-3/3 „Počet gólov tímu v 3. tretine“ (strana z mena boxu v known)"),
}
_DETAIL_AH: dict[tuple[str, str], tuple[str, str, str, frozenset[str], str]] = {
    ("1/1", "Handicap v zápase"): (
        MATCH, REGULATION, "goals", _SOCCER_HANDBALL,
        "detail ASIAN_HANDICAP_2W_*-1/1 „Handicap v zápase“ (zrkadlová .5 čiara domácich z known, riadny čas)"),
    ("1/2", "Handicap 1. polčas"): (
        "half1", REGULATION, "goals", _SOCCER_HANDBALL,
        "detail ASIAN_HANDICAP_2W_*-1/2 „Handicap 1. polčas“ (zrkadlová .5 čiara domácich z known)"),
    ("2/2", "Handicap 2. polčas"): (
        "half2", REGULATION, "goals", _SOCCER_HANDBALL,
        "detail ASIAN_HANDICAP_2W_*-2/2 „Handicap 2. polčas“ (zrkadlová .5 čiara domácich z known)"),
    ("1/0", "Handicap v zápase vrátane predĺženia"): (
        MATCH, OVERTIME, "points", _BASKETBALL,
        "detail ASIAN_HANDICAP_2W_*-1/0 „Handicap v zápase vrátane predĺženia“ (zrkadlová .5 čiara domácich)"),
}
_DETAIL_BTTS: dict[tuple[str, str], tuple[str, frozenset[str], str]] = {
    ("BOTH_SHOOTS_X_GOALS-1/1", "Každý tím dá v zápase"): (
        MATCH, _SOCCER_HOCKEY,
        "detail BOTH_SHOOTS_X_GOALS-1/1 „Každý tím dá v zápase“ s boxom „1 a viac gólov“ (Áno/Nie)"),
    ("BOTH_SHOOTS_X_GOALS-1/2", "Každý tím dá v 1. polčase"): (
        "half1", _SOCCER,
        "detail BOTH_SHOOTS_X_GOALS-1/2 „Každý tím dá v 1. polčase“ s boxom „1 a viac gólov“ (Áno/Nie)"),
    ("BOTH_SHOOTS_X_GOALS-2/2", "Každý tím dá v 2. polčase"): (
        "half2", _SOCCER,
        "detail BOTH_SHOOTS_X_GOALS-2/2 „Každý tím dá v 2. polčase“ s boxom „1 a viac gólov“ (Áno/Nie)"),
}
_DETAIL_DNB: dict[tuple[str, str], tuple[str, frozenset[str], str]] = {
    ("DRAW_NO_BET-1/1", "Výsledok zápasu bez remízy"): (
        MATCH, _SOCCER_HANDBALL_HOCKEY,
        "detail DRAW_NO_BET-1/1 „Výsledok zápasu bez remízy“ (mená tímov z known, riadny čas)"),
    ("DRAW_NO_BET-1/2", "Výsledok 1. polčasu bez remízy"): (
        "half1", _SOCCER_HANDBALL,
        "detail DRAW_NO_BET-1/2 „Výsledok 1. polčasu bez remízy“ (mená tímov z known)"),
    ("DRAW_NO_BET-2/2", "Výsledok 2. polčasu bez remízy"): (
        "half2", _SOCCER_HANDBALL,
        "detail DRAW_NO_BET-2/2 „Výsledok 2. polčasu bez remízy“ (mená tímov z known)"),
}
_OFFER_TOTAL_VIEWS: dict[str, tuple[str, float, frozenset[str], str]] = {
    "ASIAN_TOTAL_15": (MATCH, 1.5, _SOCCER_HANDBALL, "ponuka ASIAN_TOTAL_15 (Menej/Viac ako 1.5, riadny čas)"),
    "ASIAN_TOTAL_25": (MATCH, 2.5, _SOCCER_HANDBALL, "ponuka ASIAN_TOTAL_25 (Menej/Viac ako 2.5, riadny čas)"),
    "ASIAN_TOTAL_35": (MATCH, 3.5, _SOCCER_HANDBALL, "ponuka ASIAN_TOTAL_35 (Menej/Viac ako 3.5, riadny čas)"),
    "ASIAN_TOTAL_05_FIRST_GAME_PART": ("half1", 0.5, _SOCCER_HANDBALL,
                                       "ponuka ASIAN_TOTAL_05_FIRST_GAME_PART (1. polčas 0.5, riadny čas)"),
    "ASIAN_TOTAL_15_FIRST_GAME_PART": ("half1", 1.5, _SOCCER_HANDBALL,
                                       "ponuka ASIAN_TOTAL_15_FIRST_GAME_PART (1. polčas 1.5, riadny čas)"),
}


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


def _ou_names(labels: list[str], names: list[str]) -> tuple[float, dict[str, str]] | None:
    """Dve bunky „Menej ako N“ / „Viac ako N“ s rovnakou konečnou čiarou > 0 -> (čiara, label -> rola)."""
    if len(labels) != 2 or len(names) != 2:
        return None
    seen: dict[str, float] = {}
    roles: dict[str, str] = {}
    for label, sel_name in zip(labels, names):
        m = _OU_NAME_RE.match(sel_name.strip())
        if m is None:
            return None
        role = "under" if m.group(1) == "Menej" else "over"
        if role in seen:
            return None
        val = float(m.group(2))
        if not math.isfinite(val) or val <= 0:
            return None
        seen[role] = val
        roles[label] = role
    if set(seen) != {"under", "over"} or abs(seen["under"] - seen["over"]) > 1e-9:
        return None
    return seen["over"] + 0.0, roles


def _yn_names(labels: list[str], names: list[str]) -> dict[str, str] | None:
    if len(labels) != 2 or len(names) != 2:
        return None
    roles: dict[str, str] = {}
    for label, sel_name in zip(labels, names):
        s = sel_name.strip()
        if s == "Áno":
            roles[label] = "yes"
        elif s == "Nie":
            roles[label] = "no"
        else:
            return None
    return roles if set(roles.values()) == {"yes", "no"} else None


def _offer_name_roles(known: Mapping[str, str | None], teams: tuple[str | None, str | None] | None,
                      *, allow_draw: bool) -> dict[str, str]:
    """Roly pre ponukové pohľady bez detailu: prednosť má `known` z 1/0/2, inak `teams` z hlavičky zápasu.

    Ak `known` obsahuje rozpor (`None`) alebo už doložilo roly z `want` či meno jedného z tímov
    bez úplnej sady `want`, zlyhá uzavreto (vráti `{}`) a nikdy ticho nespadne na `teams`.
    """
    want = {"home", "away", "draw"} if allow_draw else {"home", "away"}
    if any(v is None for v in known.values()):
        return {}
    from_known = {k: v for k, v in known.items() if v in want}
    if want <= set(from_known.values()):
        return from_known
    if from_known or teams is None:
        return {}
    h, a = (teams[0].strip() if teams[0] else None), (teams[1].strip() if teams[1] else None)
    if not h or not a or h == a:
        return {}
    if h in known or a in known:
        return {}
    if allow_draw and (h == "Remíza" or a == "Remíza"):
        return {}
    out = {h: "home", a: "away"}
    if allow_draw:
        out["Remíza"] = "draw"
    return out


def _unique_role_names(kn: Mapping[str, str | None], want: set[str]) -> dict[str, str] | None:
    """rola -> jednoznačné meno z `known` pre každú rolu z `want` (napr. home/draw/away)."""
    by_role: dict[str, list[str]] = {r: [] for r in want}
    for name, role in kn.items():
        if role in by_role:
            by_role[role].append(name)
    if any(len(vals) != 1 for vals in by_role.values()):
        return None
    return {role: vals[0] for role, vals in by_role.items()}


def _classify_prematch_named(sport_name: str | None, code: str, table_name: str, got: list[str],
                             names: list[str] | None, segment: Any, known: Mapping[str, str | None] | None,
                             quarter_line: Any, teams: tuple[str | None, str | None] | None,
                             event_note_id: Any, box_name_visible: Any) -> Verdict | None:
    """PREMATCH detail a ponukové pohľady (v3/matches, v2/offer). Vráti None, ak pravidlo nesedí na rodinu."""
    code_up = code.strip().upper()
    fam = family(code)
    kn = _norm_known(known)
    is_view_only = "-" not in code and table_name in ("", code)

    # 1. Ponukové pohľady ASIAN_TOTAL_15 / 25 / 35 a FIRST_GAME_PART (v2/offer)
    if is_view_only and code_up in _OFFER_TOTAL_VIEWS:
        if quarter_line is True:
            return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
        period, want_line, sports, ev = _OFFER_TOTAL_VIEWS[code_up]
        if sport_name not in sports:
            return Verdict(None, {}, f"ponukový total {code_up!r} pre šport {sport_name!r} nie je doložený")
        eff_names = names if names is not None else got
        parsed = _ou_names(got, eff_names)
        if parsed is None:
            return Verdict(None, {}, f"neočakávané bunky {sorted(eff_names)} pre ponukový total {code_up!r}")
        line, roles = parsed
        if not _half_step(line) or abs(line - want_line) > 1e-9:
            return Verdict(None, {}, f"čiara {line} nezodpovedá pohľadu {code_up!r} ({want_line})")
        return Verdict(Semantics(TOTALS, 2, period, REGULATION, "goals", line), roles, None, ev)

    # 2. Ponukový pohľad BOTH_SHOOT_GOALS_1 (futbal riadny čas)
    if is_view_only and code_up == "BOTH_SHOOT_GOALS_1":
        if sport_name not in _SOCCER:
            return Verdict(None, {}, f"ponuka BOTH_SHOOT_GOALS_1 pre šport {sport_name!r} nie je doložená")
        eff_names = names if names is not None else got
        roles = _yn_names(got, eff_names)
        if roles is None:
            return Verdict(None, {}, f"neočakávané bunky {sorted(eff_names)} pre BOTH_SHOOT_GOALS_1")
        return Verdict(Semantics(BTTS, 2, MATCH, REGULATION), roles, None,
                       "ponuka BOTH_SHOOT_GOALS_1 (futbal riadny čas, bunky Áno/Nie)")

    # 3. Ponukový pohľad DRAW_NO_BET (v2/offer bez prípony)
    if is_view_only and code_up == "DRAW_NO_BET":
        if sport_name not in _SOCCER_HANDBALL:
            return Verdict(None, {}, f"ponuka DRAW_NO_BET pre šport {sport_name!r} nie je doložená")
        eff_names = names if names is not None else got
        if len(eff_names) != 2:
            return Verdict(None, {}, f"neočakávaný počet buniek {len(eff_names)} pre ponuku DRAW_NO_BET")
        cmap = _offer_name_roles(kn, teams, allow_draw=False)
        if not cmap:
            return Verdict(None, {}, "mená tímov pre ponuku DRAW_NO_BET nie sú doložené")
        roles = {label: cmap.get(sn.strip()) for label, sn in zip(got, eff_names)}
        if set(roles.values()) != {"home", "away"}:
            return Verdict(None, {}, f"mená výberov {sorted(eff_names)} nedávajú dvojicu home/away pre DRAW_NO_BET")
        return Verdict(Semantics(DRAW_NO_BET, 2, MATCH, REGULATION),
                       {k: v for k, v in roles.items() if v is not None}, None,
                       "ponuka DRAW_NO_BET (futbal/hádzaná riadny čas, mená tímov)")

    # 4. Ponukový pohľad WINNER_FIRST_GAME_PART (basketbal zámerne vylúčený: 1. štvrtina vs. 1. polčas)
    if is_view_only and code_up == "WINNER_FIRST_GAME_PART":
        eff_names = names if names is not None else got
        if sport_name in _SOCCER_HANDBALL:
            sem = Semantics(WINNER, 3, "half1", REGULATION)
            allow_draw, want = True, {"home", "draw", "away"}
        elif sport_name in _ICEHOCKEY:
            sem = Semantics(WINNER, 3, "period1", REGULATION)
            allow_draw, want = True, {"home", "draw", "away"}
        elif sport_name in _TENNIS:
            sem = Semantics(WINNER, 2, "set1", NOT_APPLICABLE)
            allow_draw, want = False, {"home", "away"}
        else:
            return Verdict(None, {}, KNOWN_UNMAPPED["WINNER_FIRST_GAME_PART"])
        if len(eff_names) != len(want):
            return Verdict(None, {}, f"neočakávaný počet buniek {len(eff_names)} pre WINNER_FIRST_GAME_PART")
        cmap = _offer_name_roles(kn, teams, allow_draw=allow_draw)
        if not cmap:
            return Verdict(None, {}, "mená výberov pre WINNER_FIRST_GAME_PART nie sú doložené")
        roles = {label: cmap.get(sn.strip()) for label, sn in zip(got, eff_names)}
        if set(roles.values()) != want:
            return Verdict(None, {}, f"mená výberov {sorted(eff_names)} nedávajú sadu {sorted(want)}")
        return Verdict(sem, {k: v for k, v in roles.items() if v is not None}, None,
                       f"ponuka WINNER_FIRST_GAME_PART ({sport_name}, obdobie {sem.period})")

    # --- Detailové tabuľky (v3/matches): vyžadujú mená výberov ---
    if names is None or len(names) != len(got):
        return None

    # 5. Detail ASIAN_TOTAL-1/1, -1/2, -2/2
    dt = _DETAIL_TOTALS.get((code_up, table_name))
    if dt is not None:
        if code_up == "ASIAN_TOTAL-1/1" and sport_name == "soccer" and (
                segment not in (None, "") or box_name_visible is True or event_note_id not in (None, "")):
            return Verdict(None, {}, "podmienka boxu alebo poznámka pri celkovom počte gólov")
        if quarter_line is True:
            return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
        period, scope, unit, sports, ev = dt
        if sport_name not in sports:
            return Verdict(None, {}, f"detail {code_up!r} „{table_name}“ pre šport {sport_name!r} nie je doložený")
        parsed = _ou_names(got, names)
        if parsed is None:
            return Verdict(None, {}, f"neočakávané mená buniek {sorted(names)} pre {code_up!r}")
        line, roles = parsed
        if not _half_step(line):
            return Verdict(None, {}, (f"čiara {line} nie je polovičná (.5): celá čiara má push a štvrťová "
                                      f"delený vklad – binárny význam je doložený len pre .5"))
        return Verdict(Semantics(TOTALS, 2, period, scope, unit, line), roles, None, ev)

    # 6. Detail TOTAL_PARTICIPANT-1/1, -1/2, -2/2, -1/3..3/3
    dtt = _DETAIL_TEAM_TOTALS.get((code_up, table_name))
    if dtt is not None:
        if quarter_line is True:
            return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
        period, sports, ev = dtt
        if sport_name not in sports:
            return Verdict(None, {}, f"detail {code_up!r} pre šport {sport_name!r} nie je doložený")
        side = kn.get(str(segment or "").strip())
        if side not in ("home", "away"):
            return Verdict(None, {}, f"strana tímu z boxu {segment!r} nie je doložená v known")
        parsed = _ou_names(got, names)
        if parsed is None:
            return Verdict(None, {}, f"neočakávané mená buniek {sorted(names)} pre {code_up!r}")
        line, roles = parsed
        if not _half_step(line):
            return Verdict(None, {}, (f"čiara {line} nie je polovičná (.5): celá čiara má push a štvrťová "
                                      f"delený vklad – binárny význam je doložený len pre .5"))
        return Verdict(Semantics(TOTALS, 2, period, REGULATION, "goals", line, side=side), roles, None, ev)

    # 7. Detail ASIAN_HANDICAP_2W_HOME / _AWAY (-1/1, -1/2, -2/2, -1/0 basketbal OT)
    if fam in ("ASIAN_HANDICAP_2W_HOME", "ASIAN_HANDICAP_2W_AWAY") and "-" in code_up:
        suffix = code_up.split("-", 1)[1]
        dah = _DETAIL_AH.get((suffix, table_name))
        if dah is not None:
            if quarter_line is True:
                return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
            period, scope, unit, sports, ev = dah
            if sport_name not in sports:
                return Verdict(None, {}, f"detail {code_up!r} pre šport {sport_name!r} nie je doložený")
            if len(got) != 2:
                return Verdict(None, {}, f"neočakávaný počet buniek {len(got)} pre handicap {code_up!r}")
            vals: dict[str, float] = {}
            roles: dict[str, str] = {}
            for label, sel_name in zip(got, names):
                m = _AH_NAME_RE.match(sel_name.strip())
                if m is None:
                    return Verdict(None, {}, f"neplatný tvar bunky handicapu {sel_name!r}")
                side = kn.get(m.group(1).strip())
                if side not in ("home", "away") or side in vals:
                    return Verdict(None, {}, f"tím {m.group(1).strip()!r} v handicape nie je jednoznačne v known")
                mag = float(m.group(3))
                if not math.isfinite(mag):
                    return Verdict(None, {}, f"neplatná čiara v handicape {sel_name!r}")
                vals[side] = (-mag if m.group(2) == "-" else mag) + 0.0
                roles[label] = side
            if set(vals) != {"home", "away"} or abs(vals["home"] + vals["away"]) > 1e-9:
                return Verdict(None, {}, f"nezrkadlová dvojica handicapu {vals!r}")
            home_line = vals["home"]
            if not _half_step(home_line):
                return Verdict(None, {}, (f"čiara {home_line} nie je polovičná (.5): celá čiara má push a štvrťová "
                                          f"delený vklad – binárny význam je doložený len pre .5"))
            return Verdict(Semantics(HANDICAP, 2, period, scope, unit, home_line), roles, None, ev)

    # 8. Detail BOTH_SHOOTS_X_GOALS (-1/1, -1/2, -2/2) – PRÍSNE len box „1 a viac gólov“
    dbtts = _DETAIL_BTTS.get((code_up, table_name))
    if dbtts is not None:
        period, sports, ev = dbtts
        if sport_name not in sports:
            return Verdict(None, {}, f"detail {code_up!r} pre šport {sport_name!r} nie je doložený")
        if str(segment or "").strip() != "1 a viac gólov":
            return Verdict(None, {}, f"prah boxu {segment!r} nie je „1 a viac gólov“ – nie je štandardné obaja dajú")
        roles = _yn_names(got, names)
        if roles is None:
            return Verdict(None, {}, f"neočakávané mená buniek {sorted(names)} pre {code_up!r}")
        return Verdict(Semantics(BTTS, 2, period, REGULATION), roles, None, ev)

    # 9. Detail DRAW_NO_BET (-1/1, -1/2, -2/2)
    ddnb = _DETAIL_DNB.get((code_up, table_name))
    if ddnb is not None:
        period, sports, ev = ddnb
        if sport_name not in sports:
            return Verdict(None, {}, f"detail {code_up!r} pre šport {sport_name!r} nie je doložený")
        if len(got) != 2:
            return Verdict(None, {}, f"neočakávaný počet buniek {len(got)} pre {code_up!r}")
        roles_opt = {label: kn.get(sn.strip()) for label, sn in zip(got, names)}
        if set(roles_opt.values()) != {"home", "away"}:
            return Verdict(None, {}, f"mená výberov {sorted(names)} nedávajú dvojicu home/away z known")
        return Verdict(Semantics(DRAW_NO_BET, 2, period, REGULATION),
                       {k: v for k, v in roles_opt.items() if v is not None}, None, ev)

    # 10. Detail MATCH_BET_AND_TOTALS-1/1 (len úplná sada kombinácií + .5 čiara)
    if code_up == "MATCH_BET_AND_TOTALS-1/1" and table_name == "Výsledok zápasu a počet gólov v zápase":
        if quarter_line is True:
            return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
        if sport_name not in _SOCCER_HANDBALL:
            return Verdict(None, {}, f"detail MATCH_BET_AND_TOTALS-1/1 pre šport {sport_name!r} nie je doložený")
        lines: set[float] = set()
        roles: dict[str, str] = {}
        for label, sel_name in zip(got, names):
            m = _COMBO_OU_NAME_RE.match(sel_name.strip())
            if m is None:
                return Verdict(None, {}, f"neplatný tvar bunky kombinácie {sel_name!r}")
            w_role = kn.get(m.group(1).strip())
            if w_role not in ("home", "draw", "away"):
                return Verdict(None, {}, f"strana {m.group(1).strip()!r} v kombinácii nie je v known")
            ou_role = "under" if m.group(2) == "Menej" else "over"
            val = float(m.group(3))
            if not math.isfinite(val) or val <= 0:
                return Verdict(None, {}, f"neplatná čiara v kombinácii {sel_name!r}")
            lines.add(val + 0.0)
            roles[label] = f"{w_role}+{ou_role}"
        if len(lines) != 1 or len(set(roles.values())) != len(roles):
            return Verdict(None, {}, "kombinácia neobsahuje jednu jednoznačnú čiaru")
        sole = next(iter(lines))
        if not _half_step(sole):
            return Verdict(None, {}, f"čiara {sole} v kombinácii nie je polovičná (.5)")
        parts = (Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals", sole))
        if set(roles.values()) != _combo_possible_roles(parts):
            return Verdict(None, {}, f"neúplná sada kombinácií ({len(roles)}) pre čiaru {sole}")
        return Verdict(Semantics(COMBO, 6, parts=parts), roles, None,
                       "detail MATCH_BET_AND_TOTALS-1/1 (úplná 6-cestná kombinácia 1X2 + počet gólov .5)")

    # 11. Detail HALFTIME_VS_FULLTIME-1/1 (Polčas / Zápas, 9 kombinácií)
    if code_up == "HALFTIME_VS_FULLTIME-1/1" and table_name == "Výsledok 1. polčasu a výsledok zápasu":
        if sport_name not in _HALF:
            return Verdict(None, {}, f"detail HALFTIME_VS_FULLTIME-1/1 pre šport {sport_name!r} nie je doložený")
        rnames = _unique_role_names(kn, {"home", "draw", "away"})
        if rnames is None:
            return Verdict(None, {}, "mená domáci/remíza/hostia pre polčas/zápas nie sú jednoznačné v known")
        expected = {f"{rnames[r1]} a {rnames[r2]}": f"{r1}+{r2}"
                    for r1 in ("home", "draw", "away") for r2 in ("home", "draw", "away")}
        roles_opt = {label: expected.get(sn.strip()) for label, sn in zip(got, names)}
        if any(v is None for v in roles_opt.values()) or len(roles_opt) != 9 or len(set(roles_opt.values())) != 9:
            return Verdict(None, {}, f"neúplná alebo neznáma sada polčas/zápas ({len(got)} buniek)")
        parts = (Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION))
        return Verdict(Semantics(COMBO, 9, parts=parts),
                       {k: v for k, v in roles_opt.items() if v is not None}, None,
                       "detail HALFTIME_VS_FULLTIME-1/1 (úplná 9-cestná kombinácia 1. polčas / výsledok zápasu)")

    # 12. Detail WINNER_AND_BOTH_SHOOT_GOAL-1/1 (futbal 1X2 & oba tímy dajú gól)
    if code_up == "WINNER_AND_BOTH_SHOOT_GOAL-1/1" and table_name == "Výsledok zápasu a góly tímov":
        if sport_name not in _SOCCER:
            return Verdict(None, {}, f"detail WINNER_AND_BOTH_SHOOT_GOAL-1/1 pre šport {sport_name!r} nie je doložený")
        rnames = _unique_role_names(kn, {"home", "away"})
        if rnames is None:
            return Verdict(None, {}, "mená tímov pre 1X2 a góly tímov nie sú jednoznačné v known")
        expected = {
            f"{rnames['home']} vyhrá ale dostane gól": "home+yes",
            f"{rnames['home']} vyhrá s čistým kontom": "home+no",
            "Remíza a každý tím dá gól": "draw+yes",
            "Remíza bez gólov": "draw+no",
            f"{rnames['away']} vyhrá ale dostane gól": "away+yes",
            f"{rnames['away']} vyhrá s čistým kontom": "away+no",
        }
        roles_opt = {label: expected.get(sn.strip()) for label, sn in zip(got, names)}
        if any(v is None for v in roles_opt.values()) or len(roles_opt) != 6 or len(set(roles_opt.values())) != 6:
            return Verdict(None, {}, f"neúplná alebo neznáma sada 1X2 a góly tímov ({len(got)} buniek)")
        parts = (Semantics(WINNER, 3, MATCH, REGULATION), Semantics(BTTS, 2, MATCH, REGULATION))
        return Verdict(Semantics(COMBO, 6, parts=parts),
                       {k: v for k, v in roles_opt.items() if v is not None}, None,
                       "detail WINNER_AND_BOTH_SHOOT_GOAL-1/1 (úplná 6-cestná kombinácia 1X2 + obaja dajú)")

    # 13. Detail TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1 (futbal počet gólov .5 & oba tímy dajú gól)
    if code_up == "TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1" and table_name == "Počet gólov v zápase a góly tímov":
        if quarter_line is True:
            return Verdict(None, {}, "štvrťová čiara (quarterLine=True) – delený vklad nie je binárny trh")
        if sport_name not in _SOCCER:
            return Verdict(None, {}, f"detail TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1 pre šport {sport_name!r} nie je doložený")
        lines = set()
        roles = {}
        for label, sel_name in zip(got, names):
            m = _OU_BTTS_NAME_RE.match(sel_name.strip())
            if m is None:
                return Verdict(None, {}, f"neplatný tvar bunky počet gólov + obaja dajú {sel_name!r}")
            ou_role = "under" if m.group(1) == "Menej" else "over"
            val = float(m.group(2))
            if not math.isfinite(val) or val <= 0:
                return Verdict(None, {}, f"neplatná čiara {sel_name!r}")
            yn_role = "yes" if m.group(3) == "áno" else "no"
            lines.add(val + 0.0)
            roles[label] = f"{ou_role}+{yn_role}"
        if len(lines) != 1 or len(set(roles.values())) != len(roles):
            return Verdict(None, {}, "kombinácia počet gólov + obaja dajú nemá jednu jednoznačnú čiaru")
        sole = next(iter(lines))
        if not _half_step(sole):
            return Verdict(None, {}, f"čiara {sole} nie je polovičná (.5)")
        parts = (Semantics(TOTALS, 2, MATCH, REGULATION, "goals", sole), Semantics(BTTS, 2, MATCH, REGULATION))
        if set(roles.values()) != _combo_possible_roles(parts):
            return Verdict(None, {}, f"neúplná sada počet gólov + obaja dajú pre čiaru {sole}")
        return Verdict(Semantics(COMBO, 4, parts=parts), roles, None,
                       "detail TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1 (počet gólov .5 + obaja dajú)")

    # 14. Detail TOTAL_INTERVAL-1/1, -1/2 (futbal presný počet / rozpätie gólov)
    if (code_up, table_name) in (
        ("TOTAL_INTERVAL-1/1", "Počet gólov v zápase (presne)"),
        ("TOTAL_INTERVAL-1/2", "Počet gólov v 1. polčase (presne)"),
    ):
        if sport_name not in _SOCCER:
            return Verdict(None, {}, f"detail {code_up!r} pre šport {sport_name!r} nie je doložený")
        if not got:
            return Verdict(None, {}, f"prázdna tabuľka {code_up!r}")
        period = MATCH if code_up.endswith("-1/1") else "half1"
        roles = {}
        for label, sel_name in zip(got, names):
            s = sel_name.strip()
            if (m1 := _EXACT_INT_RE.match(s)):
                n = int(m1.group(1))
                role = f"{n}:{n}"
            elif (m2 := _RANGE_INT_RE.match(s)):
                lo, hi = int(m2.group(1)), int(m2.group(2))
                if lo >= hi:
                    return Verdict(None, {}, f"neplatné rozpätie gólov {s!r}")
                role = f"{lo}:{hi}"
            elif (m3 := _PLUS_INT_RE.match(s)):
                role = f"{int(m3.group(1))}:"
            else:
                return Verdict(None, {}, f"neznámy interval gólov {s!r}")
            roles[label] = role
        if len(set(roles.values())) != len(roles):
            return Verdict(None, {}, f"duplicitné intervaly v {code_up!r}")
        return Verdict(Semantics(RANGE, 1, period, REGULATION, "goals"), roles, None,
                       f"detail {code_up!r} „{table_name}“ (intervaly počtu gólov, futbal riadny čas)")

    # 15. Detail WINNING_MARGIN_INTERVAL-1/1 (futbal gólový náskok víťaza)
    if code_up == "WINNING_MARGIN_INTERVAL-1/1" and table_name == "Aký bude gólový náskok víťaza zápasu":
        if sport_name not in _SOCCER:
            return Verdict(None, {}, f"detail WINNING_MARGIN_INTERVAL-1/1 pre šport {sport_name!r} nie je doložený")
        if not got:
            return Verdict(None, {}, "prázdna tabuľka WINNING_MARGIN_INTERVAL-1/1")
        roles = {}
        for label, sel_name in zip(got, names):
            m = _MARGIN_NAME_RE.match(sel_name.strip())
            if m is None:
                return Verdict(None, {}, f"neznámy náskok víťaza {sel_name!r}")
            side = kn.get(m.group(1).strip())
            if side not in ("home", "away"):
                return Verdict(None, {}, f"tím {m.group(1).strip()!r} v náskoku víťaza nie je v known")
            n = int(m.group(2))
            exact = m.group(3) == "presne"
            if side == "home":
                role = f"{n}:{n}" if exact else f"{n}:"
            else:
                role = f"{-n}:{-n}" if exact else f":{-n}"
            roles[label] = role
        if len(set(roles.values())) != len(roles):
            return Verdict(None, {}, "duplicitné intervaly náskoku víťaza")
        return Verdict(Semantics(MARGIN, 1, MATCH, REGULATION, "goals"), roles, None,
                       "detail WINNING_MARGIN_INTERVAL-1/1 (gólový náskok víťaza, futbal riadny čas)")

    return None


def classify_verdict(sport_name: str | None, code: str, name: str | None, labels: Iterable[str],
                     *, segment: Any = None, names: Iterable[str] | None = None,
                     known: Mapping[str, str | None] | None = None,
                     quarter_line: Any = None, event_note_id: Any = None, box_name_visible: Any = None,
                     teams: tuple[str | None, str | None] | None = None) -> Verdict:
    """Úplný verdikt klasifikácie: význam, roly, dôvod a (pri význame) dôkaz pravidla.

    `segment` = natívny `label` trhu ("1.s", "2.št", "1.pol") alebo `box_name` detailu; obdobie segmentových
    trhov sa číta len z neho, nikdy z čísla skupiny v kóde. Čiarové a segmentové trhy majú vlastné pravidlá
    (LINED, WINNER_SEGMENTS) – aj tie fail-closed pri akejkoľvek nezhode, s konkrétnym dôvodom. Tabuľky bez
    kódov výsledkov (NAMED, `_named_period` a PREMATCH detail/ponuka) dostanú roly len z `names` + `known`
    (mená doložené iným trhom toho zápasu; pri ponukovom pohľade bez detailu aj z `teams`).
    """
    got = [str(label) for label in labels]
    if len(set(got)) != len(got):
        return Verdict(None, {}, f"nejednoznačné labely výsledkov {sorted(got)} – rola by nebola jednoznačná")
    fam = family(code)
    rules = RULES.get((fam, name)) or RULES.get((fam, None), ())
    wanted = frozenset(got)
    for rule in rules:
        if rule.labels != wanted:
            continue
        if sport_name not in rule.sports:
            return Verdict(None, {}, (f"typ {code!r} a sada {sorted(got)} sú doložené, ale pre šport "
                                      f"{sport_name!r} pravidlo nie je overené"))
        return Verdict(rule.semantics, {label: rule.roles[label] for label in got}, None, rule.evidence)
    if rules:
        for rule in rules:
            if wanted and wanted < rule.labels:      # napr. neúplná dvojitá šanca z ponuky
                return Verdict(None, {}, (f"neúplná sada výsledkov {sorted(got)} pre typ {code!r} – "
                                          f"chýba {sorted(rule.labels - wanted)}"))
        return Verdict(None, {}, f"neočakávaná sada výsledkov {sorted(got)} pre typ {code!r}")
    if fam in LINED:
        return _lined(LINED[fam], sport_name, got, segment)
    if fam in WINNER_SEGMENTS:
        return _segment_winner(WINNER_SEGMENTS[fam], sport_name, got, segment)
    table_name = name or ""
    named = NAMED.get((fam, table_name))
    if named is None:
        named = _named_period(fam, table_name, sport_name)
    if named is None:
        named = ()                              # tvar tabuľky nepoznáme – rodinový dôvod nižšie
    if named:
        return _named(named, sport_name, got, [str(selection_name) for selection_name in names or ()], known)
    sel_names = [str(selection_name) for selection_name in names] if names is not None else None
    prematch_verdict = _classify_prematch_named(
        sport_name, code, table_name, got, sel_names, segment, known, quarter_line, teams,
        event_note_id, box_name_visible
    )
    if prematch_verdict is not None:
        return prematch_verdict
    return Verdict(None, {}, KNOWN_UNMAPPED.get(fam) or UNVERIFIED)


def classify(sport_name: str | None, code: str, name: str | None, labels: Iterable[str],
             *, segment: Any = None, names: Iterable[str] | None = None,
             known: Mapping[str, str | None] | None = None,
             quarter_line: Any = None,
             teams: tuple[str | None, str | None] | None = None) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, label výsledku -> rola, dôvod chýbajúceho významu). Pri pochybnosti vždy dôvod.

    Tenké zabalenie `classify_verdict` pre doterajších volajúcich; dôkaz pravidla je v `Verdict`.
    """
    verdict = classify_verdict(sport_name, code, name, labels, segment=segment, names=names, known=known,
                               quarter_line=quarter_line, teams=teams)
    return verdict.semantics, verdict.roles, verdict.note


def _timestamp(value: Any) -> float | None:
    """ISO čas stávkovky -> unix; chýbajúci alebo neplatný čas ostane None (nevymýšľa sa)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if math.isfinite(ts) else None


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    return f if math.isfinite(f) else None


def _latest(raw_market: Mapping[str, Any]) -> float | None:
    times = [_safe_float(sel.get("updated_at")) for sel in _seq(raw_market.get("selections")) if isinstance(sel, Mapping)]
    return max((t for t in times if t is not None), default=None)


def _latest_of(markets: Iterable[Market]) -> float | None:
    return max((market.observed_at for market in markets if _safe_float(market.observed_at)), default=None)


def _teams(name: Any) -> tuple[str | None, str | None]:
    """`nameFull` je „domáci - hostia“; iný tvar nechá účastníkov prázdnych (most to vykáže)."""
    if not isinstance(name, str) or " - " not in name:
        return None, None
    home, away = name.split(" - ", 1)
    return home.strip() or None, away.strip() or None


def selection(raw: Mapping[str, Any], role: str | None) -> Selection:
    """Kurz mimo ponuky: `price=None` alebo `SUSPENDED`; pôvodné hodnoty ostávajú v `extra`.

    `betting_enabled` je príznak servera; `available` je stav odberu receivera, nie stav stávkovky,
    preto sa do stavu výberu nepremieta – ten nesie `Health` zdroja.
    """
    odd = raw.get("odd")
    f_odd = _safe_float(odd)
    price = f_odd if f_odd is not None and valid_price(f_odd) else None
    enabled = raw.get("betting_enabled") is True
    extra = {"raw_odds": odd, "betting_enabled": enabled, "event_id": raw.get("event_id"),
             "date_closed": raw.get("date_closed")}
    for key in ("version", "odd_change", "opp_number", "winning"):
        if raw.get(key) is not None:
            extra[key] = raw[key]
    sid = _clean_id(raw.get("opp_id")) or str(raw.get("opp_id"))
    return Selection(sid, str(raw.get("name") or raw.get("label") or ""), price,
                     OPEN if enabled else SUSPENDED, role, extra)


def market_status(semantics: Semantics | None, selections: tuple[Selection, ...]) -> str:
    """Rovnaké pravidlo pre natívny detail aj zmeny jednotlivých výberov z prehľadu."""
    if semantics is not None and semantics.family not in INTERVAL:
        offered_roles = {sel.role for sel in selections if sel.offered and sel.role}
        expected_roles = (_combo_possible_roles(semantics.parts)
                          if semantics.family == COMBO else set(semantics.roles()))
        if offered_roles != expected_roles:
            # Bez ponúkanej remízy sa trojcestný trh nesmie javiť ako dvojcestný.
            return SUSPENDED
    return OPEN if any(sel.status == OPEN for sel in selections) else SUSPENDED


def market(raw: Mapping[str, Any], *, sport_name: str | None, transport: str, observed_at: float,
           confirmed_at: float | None = None, max_age: float | None = None,
           known: Mapping[str, str | None] | None = None,
           teams: tuple[str | None, str | None] | None = None) -> Market:
    """Jeden natívny trh -> kontrakt; význam z `classify`, nič sa nezahadzuje.

    `known` = meno výberu -> doložená rola v tom istom zápase (z trhov, ktoré majú kódy výsledkov);
    používa ho iba tabuľka bez kódov (NAMED/detail), inak sa ignoruje.
    """
    code = str(raw.get("event_group_id") or "")
    name = str(raw.get("name") or code)
    raw_sels = [sel for sel in _seq(raw.get("selections")) if isinstance(sel, Mapping)]
    sels_with_id: list[tuple[str, Mapping[str, Any]]] = []
    seen_sids: set[str] = set()
    dup_or_missing = False
    for sel in raw_sels:
        sid = _clean_id(sel.get("opp_id"))
        if sid is None or sid in seen_sids:
            dup_or_missing = True
            continue
        seen_sids.add(sid)
        sels_with_id.append((sid, sel))
    if raw.get("identity_issue"):
        verdict = Verdict(None, {}, raw["identity_issue"])
    elif dup_or_missing:
        verdict = Verdict(None, {}, "neplatné alebo duplicitné ID výberov")
    else:
        seg = raw.get("box_name") if raw.get("box_name") is not None else raw.get("label")
        verdict = classify_verdict(sport_name, code, raw.get("name"),
                                   [str(sel.get("label") or "") for _, sel in sels_with_id],
                                   segment=seg,
                                   names=[str(sel.get("name") or "") for _, sel in sels_with_id],
                                   known=known,
                                   quarter_line=raw.get("quarter_line"),
                                   event_note_id=raw.get("event_note_id"),
                                   box_name_visible=raw.get("box_name_visible"),
                                   teams=teams)
    soccer_total = sport_name == "soccer" and code == "ASIAN_TOTAL-1/1"
    if soccer_total and verdict.semantics is not None:
        line = verdict.semantics.line
        if (raw.get("detail_total_pair") is not True or len(sels_with_id) != 2 or
                {sel.get("name") for _, sel in sels_with_id} != {f"Menej ako {line}", f"Viac ako {line}"}):
            verdict = Verdict(None, {}, "chýba presná dvojica Menej/Viac z jedného detailového boxu")
    semantics, role_by_label, note = verdict.semantics, verdict.roles, verdict.note
    selections = tuple(selection(sel, role_by_label.get(str(sel.get("label") or "")) if semantics else None)
                       for _, sel in sels_with_id)
    raw_src = raw.get("source")
    endpoint = raw_src.get("endpoint") if isinstance(raw_src, Mapping) else None
    status = market_status(semantics, selections)
    extra = {"label": raw.get("label"), "long_label": raw.get("long_label")}
    extra.update({key: raw[key] for key in _NATIVE_MARKET_KEYS if key in raw})
    if soccer_total and semantics is not None:
        extra["tipsport_total_pair"] = True
    if verdict.evidence is not None:
        extra["classification_evidence"] = verdict.evidence
    mid = _clean_id(raw.get("event_id")) or str(raw.get("event_id"))
    obs = _safe_float(observed_at) or 0.0
    conf = _safe_float(confirmed_at)
    if conf is not None and conf <= 0:
        conf = None
    return Market(mid, name, selections, type_id=code or None, status=status,
                  semantics=semantics, note=note, observed_at=obs,
                  transport=f"{transport}:{endpoint}" if isinstance(endpoint, str) else transport,
                  confirmed_at=conf, max_age=max_age, extra=extra)


def detail_side_conflict(meta: Mapping[str, Any], markets: Iterable[Mapping[str, Any]],
                         match: Mapping[str, Any]) -> bool:
    """Len Tipsport PREMATCH: over kódy pôvodného detailu ešte pred zlúčením s pohľadmi."""
    home, away = _teams(meta.get("name"))

    def names(field: str, side: str | None) -> set[str]:
        if not side:
            return set()
        result = {side}
        participants = _seq(match.get(field))
        if len(participants) == 1 and isinstance(person := participants[0], Mapping):
            name = person.get("name")
            if isinstance(name, str) and name.strip() == side:
                # Len výslovný alias jediného účastníka na preukázanej strane.
                for key in ("abbreviation", "nameAbbr"):
                    alias = person.get(key)
                    if isinstance(alias, str) and alias.strip():
                        result.add(alias.strip())
        return result

    hosts, guests = names("homeParticipants", home), names("visitingParticipants", away)
    expected = {"1": hosts, "2": guests, "0": {"Remíza"}, "12": {"Nebude remíza"},
                "10": {f"Neprehra {name}" for name in hosts}, "02": {f"Neprehra {name}" for name in guests}}
    for market in markets:
        fam = family(market["event_group_id"])
        if fam not in ("WINNER_3W", "WINNER_2W") or (fam, market["name"]) not in RULES:
            continue
        for cell in market["selections"]:
            number = cell["opp_number"]
            if number in expected and (not hosts or not guests or not hosts.isdisjoint(guests)
                                       or cell["name"].strip() not in expected[number]):
                return True
    return False


def fixture(match: Mapping[str, Any], *, live: bool, confirmed_at: float, max_age: float, complete: bool,
            transport: str, declared_markets: int | None = None, verify_detail_sides: bool = False,
            market_times: Callable[[Mapping[str, Any]], tuple[float | None, float | None]] | None = None
            ) -> Fixture:
    """`confirmed_at` = kedy zdroj naposledy potvrdil stav (čas rámca/snímky, nie čas mapovania).

    `complete=False`, ak trhy nie sú úplný zoznam zápasu (LIVE prehľad, ponuka, TOP);
    `declared_markets` = počet event tables, ktorý stávkovka pri zápase sama uvádza (`countEventTables`).
    Predzápasové trhy majú vlastný čas snímky (`market_times`); LIVE trh berie čas poslednej zmeny
    výberu, takže nezmenený obsah nemení `observed_at` a dávka ostáva potvrdením, nie celým zápasom.
    """
    if not isinstance(match, Mapping):
        raise ContractError("Tipsport match musí byť objekt")
    fid = _clean_id(match.get("match_id"))
    if fid is None:
        raise ContractError("Tipsport match bez platného match_id")
    sport_name, sport_raw = sport(match.get("super_sport_id"))
    home, away = _teams(match.get("name"))
    teams = match.get("native_teams")
    side_ids = None
    conflict = False
    if not live and teams is not None:
        if (isinstance(teams, (list, tuple)) and len(teams) == 2
                and all(t is None or (isinstance(t, (list, tuple)) and len(t) == 2) for t in teams)):
            conflict = any(t is not None and t[0] != side for t, side in zip(teams, (home, away)))
            ids = tuple(t[1] if t else None for t in teams)
            if not conflict and any(ids):
                side_ids = ids
        else:
            conflict = True

    def mapped(item: Mapping[str, Any], known: Mapping[str, str | None] | None = None,
               teams_arg: tuple[str | None, str | None] | None = None) -> Market:
        at, age = market_times(item) if market_times is not None else (None, None)
        if at is None:
            at = _latest(item)
        return market(item, sport_name=sport_name, transport=transport,
                      observed_at=at or 0.0,   # bez času zmeny ostáva 0.0: token sa nesmie hýbať
                      confirmed_at=at if market_times is not None else None, max_age=age,
                      known=known, teams=teams_arg)

    raw_markets: list[Mapping[str, Any]] = []
    seen_mids: set[str] = set()
    for item in _seq(match.get("markets")):
        if not isinstance(item, Mapping):
            continue
        mid = _clean_id(item.get("event_id"))
        if mid is None or mid in seen_mids:
            continue
        seen_mids.add(mid)
        raw_markets.append(item)

    if verify_detail_sides and not live and (
            conflict or match.get("identity_conflict") or (side_ids and side_ids[0] == side_ids[1])):
        # Rozpor je na úrovni zápasu. Nepreniesť ho cez known ani cez záložnú hlavičku.
        conflict, side_ids = True, None
        raw_markets = [dict(raw, identity_issue="rozpor identity účastníkov alebo kódov detailu")
                       for raw in raw_markets]
    teams_pair = None if conflict else (home, away)

    # 1. priechod: iba trhy s natívnymi kódmi výsledkov (`known=None, teams_arg=None`), z ktorých sa
    # vyťaží `known` (WINNER/DOUBLE_CHANCE); rozpor medzi dvoma trhmi meno zneplatní (`None`), nikdy sa nehádá.
    # 2. priechod: detailové/ponukové trhy bez kódov (NAMED, DRAW_NO_BET, WINNER_FIRST_GAME_PART) dostanú
    # `known` (s prednosťou pred hlavičkovým `teams_pair`), aby nikdy nevznikla opačná orientácia strán.
    markets = [mapped(item) for item in raw_markets]
    known: dict[str, str | None] = {}
    for item in markets:
        if item.semantics is None or item.semantics.family not in (WINNER, DOUBLE_CHANCE):
            continue
        if (item.type_id or "").strip().upper() == "WINNER_FIRST_GAME_PART":
            continue
        for sel in item.selections:
            sname = sel.name.strip()
            if sel.role and sname:
                known[sname] = sel.role if known.get(sname, sel.role) == sel.role else None
    if verify_detail_sides and not live and any(
            side in known and known[side] != role for side, role in ((home, "home"), (away, "away"))):
        conflict, side_ids = True, None
        markets = [mapped(dict(raw, identity_issue="rozpor roly s účastníkom zápasu")) for raw in raw_markets]
    elif known or (teams_pair is not None and home and away):
        markets = [m if m.semantics is not None else mapped(raw, known, teams_pair)
                   for raw, m in zip(raw_markets, markets)]
    score = match.get("score")
    if sport_name in SCORE_SPORTS and isinstance(score, str) and ":" in score:
        score = score.replace(":", "-", 1)
    else:
        score = None
    url = match.get("url")
    extra = {"sport_id": match.get("sport_id"), "super_sport": match.get("super_sport"),
             "competition_annual_id": match.get("competition_annual_id"),
             "not_started": match.get("not_started"), "ended": match.get("ended")}
    for key in ("event_stat_ids", "event_table_groups"):
        if key in match and isinstance(match[key], (list, tuple)):
            extra[key] = list(match[key])
    comp_id = _clean_id(match.get("competition_id"))
    decl = declared_markets if type(declared_markets) is int and declared_markets >= 0 else None
    return Fixture(
        id=fid, name=str(match.get("name") or ""), sport_raw=sport_raw,
        confirmed_at=confirmed_at, max_age=max_age, markets=tuple(markets), sport=sport_name,
        competition=str(match.get("competition") or ""), competition_id=comp_id,
        home=home, away=away, start=_timestamp(match.get("start") or match.get("date_closed")),
        live=live, status=CLOSED if live and match.get("ended") else OPEN, complete=complete,
        declared_markets=decl,
        observed_at=_latest_of(markets) or 0.0,   # čas obsahu, nie čas potvrdenia (token)
        url=f"{SITE}{url}" if isinstance(url, str) and url.startswith("/") else None,
        score=score, clock=match.get("status") if live else None,
        participant_ids=side_ids, identity_conflict=conflict, extra=extra)


REVIEW_SOURCE = "prematch-cdp"


def collect_review_evidence(fixtures: Iterable[Fixture], *, max_groups: int = 200) -> list[dict[str, Any]]:
    """Zoskupí neklasifikované trhy do ohraničených C10 záznamov (nie 1 riadok/zápas).

    Skupina = (natívny šport, šport, typ trhu, dôvod). Vzorka `representative` nesie natívne doklady
    trhu (tabuľka, box a podmienka v `box_name`, `quarter_line`, `eventStatId`, `partial_source`),
    aby recenzent videl, prečo trh nemá význam. `sport`/`type_id`/`reason` sú presne tie z mapovania;
    nič sa nevymýšľa. `type_id` je alias `native_type_id` pre `submit_adapter_review_evidence`.
    """
    groups: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
    for fx in fixtures:
        for market in fx.markets:
            if market.semantics is not None:
                continue
            type_id = str(market.type_id or "")
            reason = str(market.note or UNVERIFIED)
            key = (fx.sport_raw, fx.sport, type_id, reason)
            group = groups.get(key)
            if group is None:
                native = dict(market.extra)
                group = {
                    "category": "market_classification", "bookmaker": INFO.bookmaker,
                    "source": REVIEW_SOURCE, "sport_raw": fx.sport_raw, "sport": fx.sport,
                    "native_type_id": market.type_id, "type_id": market.type_id, "reason": reason,
                    "occurrences": 0, "native_event_id": fx.id, "native_market_id": market.id,
                    "sample_names": [], "sample_selections": [], "sample_odds": [],
                    "fixtures": [], "sample_event_ids": [], "representative": [{
                        "event_id": fx.id, "market_id": market.id, "type_id": type_id,
                        "event_stat_id": type_id, "name": market.name,
                        "partial_source": native.get("partial_source"), "native": native,
                        "selections": [{"id": s.id, "name": s.name, "role": s.role,
                                        "price": s.price, "status": s.status}
                                       for s in market.selections[:12]]}],
                }
                groups[key] = group
            group["occurrences"] += 1
            if market.name and market.name not in group["sample_names"] and len(group["sample_names"]) < 3:
                group["sample_names"].append(market.name)
            if not group["sample_selections"] and market.selections:
                group["sample_selections"] = [f"{s.id}:{s.name}" for s in market.selections[:6]]
                group["sample_odds"] = [s.price for s in market.selections[:6] if s.price is not None]
            if fx.id not in group["fixtures"]:
                group["fixtures"].append(fx.id)
    ordered = sorted(groups.values(), key=lambda g: (-g["occurrences"], str(g["sport_raw"]),
                                                     str(g["native_type_id"])))
    result: list[dict[str, Any]] = []
    for group in ordered[:max(0, int(max_groups))]:
        result.append({**group, "fixture_count": len(group["fixtures"]),
                       "sample_event_ids": group["fixtures"][:5],
                       "fixtures": sorted(group["fixtures"])[:10],
                       "dedup_key": (f"market_classification:{INFO.bookmaker}:{group['sport_raw']}:"
                                     f"{group['native_type_id']}:{group['reason']}")})
    return result
