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

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from ...ingestion.contract import (BTTS, CLOSED, DOUBLE_CHANCE, HANDICAP, MATCH, NOT_APPLICABLE, OPEN, OVERTIME,
                                   REGULATION, SUSPENDED, TOTALS, WINNER, Fixture, Market, Selection, Semantics)

SITE = "https://www.tipsport.sk"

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
}
# Tabuľky bez kódov výsledkov: kľúč = (rodina natívneho typu, presný názov tabuľky). Obdobie je v názve
# tabuľky, roly sa čítajú z mien výberov, ktoré v tom istom zápase doložil trh s kódmi (`known`).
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
    "ASIAN_TOTAL": "detail hádzanej: počet gólov s čiarou v mene bunky; rozsah (riadny čas vs. predĺženie) "
                   "nie je doložený",
    "ASIAN_HANDICAP_2W_AWAY": "detail hádzanej: handicap s čiarou v mene výberu; rozsah riadny čas vs. "
                              "predĺženie nie je doložený",
    "TOTAL_PARTICIPANT": "detail hádzanej: počet gólov jedného tímu; rozsah riadny čas vs. predĺženie nie je "
                         "doložený",
    "BOTH_SHOOTS_X_GOALS": "obaja dajú aspoň X gólov (prah je v názve boxu), nie štandardné „obaja dajú“",
    "BOTH_SHOOT_GOALS": "každý tím dá aspoň 1 gól (= „obaja dajú“); pre futbal to kriticky závisí od "
                        "nepotvrdeného 90-minútového pravidla (AGENTS.md), pre hokej taký trh v záznamoch nie je",
    "HALFTIME_VS_FULLTIME": "polčas a výsledok zápasu spolu; scanner takú rodinu nepozná",
    "HALFTIME_OR_FULLTIME": "polčas alebo výsledok zápasu; scanner takú rodinu nepozná",
    "WINNER_2W_FRAME": "víťaz framu v snookri; snooker nie je šport scannera",
    "WINNER_2W_MAP": "víťaz mapy; mapy sú jednotka, ktorú scanner neporovnáva",
    "WINNER_GAME": "víťaz gamu v tenise; vyhodnotenie gamu nie je doložené",
    "WINNER_RACE": "víťaz turnaja (golf, 9 účastníkov), nie zápas dvoch strán",
    "XTH_GOAL": "kto dá N-tý gól zápasu; nie je víťaz zápasu",
    "ASIAN_TOTAL_WHOLE_MATCH_FRAMES": "počet framov za zápas (snooker); scanner framy neporovnáva",
    "ASIAN_TOTAL_WHOLE_MATCH_POINTS": "počet bodov za zápas; jednotka bodov pre tento typ nie je pre scanner doložená",
    "TOTAL_ROUNDS_MAP_ROUNDS": "počet kôl v mape (ešporty); esporty spájajú hry s rôznymi pravidlami a mapy "
                               "scanner neporovnáva",
    "ASIAN_TOTAL_HALFTIME_GOALS": "futbalový polčasový total gólov; spadá pod AGENTS.md pravidlo o futbalových "
                                  "totaloch (90-minútové pravidlo nepotvrdené), preto sa neposiela",
    "ASIAN_TOTAL_WHOLE_MATCH_GOALS": "futbal: zakázané AGENTS.md (90-minútové pravidlo); hokej: rozsah riadny "
                                     "čas vs. predĺženie nie je doložený; ešporty: bez jednotky",
    "WINNER_WHOLE_MATCH_DOUBLE_CHANCE_INCOMPLETE": "hádzaná z ponuky nesie len 2 z 3 výberov dvojitej šance "
                                                   "(10/02, chýba 12); neúplná sada sa neklasifikuje",
    "TOP_MATCHES": "TOP prehľad nemá identitu typu trhu (len bunky 1/0/2/10/02), preto sa neklasifikuje",
    "WINNER_3W": "víťaz 1. polčasu z detailu nesie v bunkách poradové čísla ponuky (10001...), nie kódy "
                 "výsledkov 1/0/2; rola sa čítá z mien, ktoré v tom istom zápase doložil trh s kódmi, "
                 "bez nich sa trh neklasifikuje",
    "DRAW_NO_BET": "výsledok zápasu bez remízy: nie je doložené, či sa pri remíze vklad vracia (draw no bet) "
                   "alebo prepadá (dvojcestný víťaz); legacy providers/extension.py:984 ho mapuje len pre futbal",
    "WINNER_FIRST_GAME_PART": "ponuka 1. časti hry (polčas/tretina) je v záznamoch prázdna, sadu výsledkov "
                              "preto nepoznáme",
}
UNVERIFIED = "typ trhu nie je overený"


def sport(super_sport_id: Any) -> tuple[str | None, str]:
    """-> (šport scannera alebo None, natívne ID športu ako `sport_raw`)."""
    raw = "" if super_sport_id is None else str(super_sport_id)
    try:
        key = int(super_sport_id)
    except (TypeError, ValueError):
        return None, raw
    return SPORTS.get(key), raw


def family(code: str) -> str:
    """Natívny typ trhu -> rodina bez čísla skupiny/tabuľky: `WINNER_3W-1/1` -> `WINNER_3W`."""
    return code.split("-", 1)[0].strip()


def _labels(raw_market: Mapping[str, Any]) -> list[str]:
    return [str(sel.get("label") or "") for sel in raw_market.get("selections") or ()]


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
        values[match.group(1)] = float(match.group(2))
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
        sides[match.group(1)] = -value if match.group(2) == "-" else value
        roles[label] = "home" if match.group(1) == "1" else "away"
    if set(sides) != {"1", "2"} or sides["1"] != -sides["2"]:
        return None
    return sides["1"], roles


def _lined(rule: LinedRule, sport_name: str | None, labels: list[str],
           segment: Any) -> tuple[Semantics | None, dict[str, str], str | None]:
    if sport_name not in rule.sports:
        return None, {}, (f"čiarový typ pre šport {sport_name!r} nie je doložený")
    period = _period(rule.period_from, segment)
    if period is None:
        return None, {}, f"obdobie {segment!r} nie je doložené pre čiarový trh"
    parsed = _totals_labels(labels) if rule.family == TOTALS else _handicap_labels(labels)
    if parsed is None:
        return None, {}, f"neočakávané bunky {sorted(labels)} pre čiarový trh ({rule.family})"
    line, roles = parsed
    return Semantics(rule.family, 2, period, rule.scope, rule.unit, line), roles, None


def _segment_winner(rule: WinnerSetRule, sport_name: str | None, labels: list[str],
                    segment: Any) -> tuple[Semantics | None, dict[str, str], str | None]:
    if frozenset(labels) != rule.labels:
        return None, {}, f"neočakávaná sada výsledkov {sorted(labels)} pre typ víťaza segmentu"
    if sport_name not in rule.sports:
        return None, {}, f"víťaz segmentu pre šport {sport_name!r} nie je doložený"
    period = _period(rule.period_from, segment)
    if period is None:
        return None, {}, f"obdobie {segment!r} nie je doložené pre víťaza segmentu"
    roles = ROLES_2WAY if rule.way == 2 else ROLES_3WAY
    return Semantics(WINNER, rule.way, period, rule.scope), {label: roles[label] for label in labels}, None


def _named(rules: tuple[NamedRule, ...], sport_name: str | None, labels: list[str], names: list[str],
           known: Mapping[str, str] | None) -> tuple[Semantics | None, dict[str, str], str | None]:
    """Roly z mien výberov: meno musí mať v tom istom zápase doloženú rolu a sada rolí musí sedieť presne."""
    if known is None or len(names) != len(labels):
        return None, {}, "bunky nemajú kódy výsledkov a mená výberov nie sú doložené v tom istom zápase"
    roles = {label: known.get(selection_name) for label, selection_name in zip(labels, names)}
    unknown = [selection_name for label, selection_name in zip(labels, names) if roles[label] is None]
    if unknown:
        return None, {}, f"neznáme mená výberov {sorted(unknown)} – rola sa nedá určiť"
    if sport_name not in {sport for rule in rules for sport in rule.sports}:
        return None, {}, f"tabuľka bez kódov pre šport {sport_name!r} nie je doložená"
    for rule in rules:
        if sport_name in rule.sports and len(roles) == len(rule.roles) and set(roles.values()) == rule.roles:
            return rule.semantics, roles, None
    return None, {}, f"mená výberov {sorted(names)} nedávajú doloženú sadu rolí"


def classify(sport_name: str | None, code: str, name: str | None, labels: Iterable[str],
             *, segment: Any = None, names: Iterable[str] | None = None,
             known: Mapping[str, str] | None = None) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, label výsledku -> rola, dôvod chýbajúceho významu). Pri pochybnosti vždy dôvod.

    `segment` = natívny `label` trhu ("1.s", "2.št", "1.pol"); obdobie segmentových trhov sa číta len
    z neho, nikdy z čísla skupiny v kóde. Čiarové a segmentové trhy majú vlastné pravidlá (LINED,
    WINNER_SEGMENTS) – aj tie fail-closed pri akejkoľvek nezhode, s konkrétnym dôvodom. Tabuľky bez
    kódov výsledkov (NAMED) dostanú roly len z `names` + `known` (mená doložené iným trhom toho zápasu).
    """
    got = [str(label) for label in labels]
    if len(set(got)) != len(got):
        return None, {}, f"nejednoznačné labely výsledkov {sorted(got)} – rola by nebola jednoznačná"
    fam = family(code)
    rules = RULES.get((fam, name)) or RULES.get((fam, None), ())
    wanted = frozenset(got)
    for rule in rules:
        if rule.labels != wanted:
            continue
        if sport_name not in rule.sports:
            return None, {}, (f"typ {code!r} a sada {sorted(got)} sú doložené, ale pre šport "
                              f"{sport_name!r} pravidlo nie je overené")
        return rule.semantics, {label: rule.roles[label] for label in got}, None
    if rules:
        for rule in rules:
            if wanted and wanted < rule.labels:      # napr. neúplná dvojitá šanca z ponuky
                return None, {}, (f"neúplná sada výsledkov {sorted(got)} pre typ {code!r} – "
                                  f"chýba {sorted(rule.labels - wanted)}")
        return None, {}, f"neočakávaná sada výsledkov {sorted(got)} pre typ {code!r}"
    if fam in LINED:
        return _lined(LINED[fam], sport_name, got, segment)
    if fam in WINNER_SEGMENTS:
        return _segment_winner(WINNER_SEGMENTS[fam], sport_name, got, segment)
    named = NAMED.get((fam, name or ""))
    if named:
        return _named(named, sport_name, got, [str(selection_name) for selection_name in names or ()], known)
    return None, {}, KNOWN_UNMAPPED.get(fam) or UNVERIFIED


def _timestamp(value: Any) -> float | None:
    """ISO čas stávkovky -> unix; chýbajúci alebo neplatný čas ostane None (nevymýšľa sa)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _latest(raw_market: Mapping[str, Any]) -> float | None:
    times = [sel.get("updated_at") for sel in raw_market.get("selections") or ()]
    return max((float(time) for time in times if isinstance(time, (int, float)) and not isinstance(time, bool)),
               default=None)


def _latest_of(markets: Iterable[Market]) -> float | None:
    return max((market.observed_at for market in markets if market.observed_at), default=None)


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
    price = float(odd) if isinstance(odd, (int, float)) and not isinstance(odd, bool) and odd > 1 else None
    enabled = raw.get("betting_enabled") is True
    extra = {"raw_odds": odd, "betting_enabled": enabled, "event_id": raw.get("event_id"),
             "date_closed": raw.get("date_closed")}
    for key in ("version", "odd_change"):
        if raw.get(key) is not None:
            extra[key] = raw[key]
    return Selection(str(raw.get("opp_id")), str(raw.get("name") or raw.get("label") or ""), price,
                     OPEN if enabled else SUSPENDED, role, extra)


def market(raw: Mapping[str, Any], *, sport_name: str | None, transport: str, observed_at: float,
           confirmed_at: float | None = None, max_age: float | None = None,
           known: Mapping[str, str] | None = None) -> Market:
    """Jeden natívny trh -> kontrakt; význam z `classify`, nič sa nezahadzuje.

    `known` = meno výberu -> doložená rola v tom istom zápase (z trhov, ktoré majú kódy výsledkov);
    používa ho iba tabuľka bez kódov (NAMED), inak sa ignoruje.
    """
    code = str(raw.get("event_group_id") or "")
    name = str(raw.get("name") or code)
    semantics, role_by_label, note = classify(sport_name, code, raw.get("name"), _labels(raw),
                                              segment=raw.get("label"),
                                              names=[str(sel.get("name") or "") for sel in raw.get("selections") or ()],
                                              known=known)
    selections = tuple(selection(sel, role_by_label.get(str(sel.get("label") or "")))
                       for sel in raw.get("selections") or ())
    endpoint = (raw.get("source") or {}).get("endpoint")
    offered_roles = {sel.role for sel in selections if sel.offered and sel.role}
    if semantics is not None and offered_roles != set(semantics.roles()):
        # Chýbajúci ponúknutý výsledok (napr. pozastavená remíza) robí trh neporovnateľným: engine by
        # inak prečítal 3-cestný trh ako 2-cestný a mohol dať surebet s nekrytou remízou.
        status = SUSPENDED
    else:
        status = OPEN if any(sel.status == OPEN for sel in selections) else SUSPENDED
    return Market(str(raw.get("event_id")), name, selections, type_id=code or None, status=status,
                  semantics=semantics, note=note, observed_at=observed_at,
                  transport=f"{transport}:{endpoint}" if isinstance(endpoint, str) else transport,
                  confirmed_at=confirmed_at, max_age=max_age,
                  extra={"label": raw.get("label"), "long_label": raw.get("long_label")})


def fixture(match: Mapping[str, Any], *, live: bool, confirmed_at: float, max_age: float, complete: bool,
            transport: str, declared_markets: int | None = None,
            market_times: Callable[[Mapping[str, Any]], tuple[float | None, float | None]] | None = None
            ) -> Fixture:
    """`confirmed_at` = kedy zdroj naposledy potvrdil stav (čas rámca/snímky, nie čas mapovania).

    `complete=False`, ak trhy nie sú úplný zoznam zápasu (LIVE prehľad, ponuka, TOP);
    `declared_markets` = počet event tables, ktorý stávkovka pri zápase sama uvádza (`countEventTables`).
    Predzápasové trhy majú vlastný čas snímky (`market_times`); LIVE trh berie čas poslednej zmeny
    výberu, takže nezmenený obsah nemení `observed_at` a dávka ostáva potvrdením, nie celým zápasom.
    """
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

    def mapped(item: Mapping[str, Any], known: Mapping[str, str] | None = None) -> Market:
        at, age = market_times(item) if market_times is not None else (None, None)
        if at is None:
            at = _latest(item)
        return market(item, sport_name=sport_name, transport=transport,
                      observed_at=at or 0.0,   # bez času zmeny ostáva 0.0: token sa nesmie hýbať
                      confirmed_at=at if market_times is not None else None, max_age=age, known=known)

    # Tabuľky bez kódov výsledkov (NAMED) dostanú roly z mien, ktoré v tom istom zápase doložil trh
    # s kódmi; rozpor medzi dvoma trhmi meno zneplatní (None), nikdy sa nehádá.
    markets = [mapped(item) for item in match.get("markets") or ()]
    known: dict[str, str | None] = {}
    for item in markets:
        for sel in item.selections if item.semantics is not None else ():
            if sel.role:
                known[sel.name] = sel.role if known.get(sel.name, sel.role) == sel.role else None
    if known:
        markets = [m if m.semantics is not None else mapped(raw, known)
                   for raw, m in zip(match.get("markets") or (), markets)]
    score = match.get("score")
    if sport_name in SCORE_SPORTS and isinstance(score, str) and ":" in score:
        score = score.replace(":", "-", 1)
    else:
        score = None
    url = match.get("url")
    return Fixture(
        id=str(match.get("match_id")), name=str(match.get("name") or ""), sport_raw=sport_raw,
        confirmed_at=confirmed_at, max_age=max_age, markets=tuple(markets), sport=sport_name,
        competition=str(match.get("competition") or ""), competition_id=(
            str(match["competition_id"]) if match.get("competition_id") is not None else None),
        home=home, away=away, start=_timestamp(match.get("start") or match.get("date_closed")),
        live=live, status=CLOSED if live and match.get("ended") else OPEN, complete=complete,
        declared_markets=declared_markets,
        observed_at=_latest_of(markets) or 0.0,   # čas obsahu, nie čas potvrdenia (token)
        url=f"{SITE}{url}" if isinstance(url, str) and url.startswith("/") else None,
        score=score, clock=match.get("status") if live else None,
        participant_ids=side_ids, identity_conflict=conflict,
        extra={"sport_id": match.get("sport_id"), "super_sport": match.get("super_sport"),
               "competition_annual_id": match.get("competition_annual_id"),
               "not_started": match.get("not_started"), "ended": match.get("ended")})
