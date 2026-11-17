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

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from ...ingestion.contract import (CLOSED, DOUBLE_CHANCE, MATCH, NOT_APPLICABLE, OPEN, REGULATION, SUSPENDED,
                                   WINNER, Fixture, Market, Selection, Semantics)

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

_CONTACT = frozenset({"soccer", "icehockey", "basketball", "handball"})   # športy s remízou v riadnom čase
_HALF = frozenset({"soccer", "basketball", "handball"})                   # športy s doloženým polčasom
_RACKET = frozenset({"tennis", "tabletennis", "esports"})                 # dvojcestný víťaz bez remízy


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
_WINNER_3_HALF = Semantics(WINNER, 3, "half1", REGULATION)
_DOUBLE_CHANCE_3_REG = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)

_R3 = Rule(LABELS_3WAY, _WINNER_3_REG, _CONTACT, ROLES_3WAY,
           "3 výsledky 1/0/2 s remízou; v hokeji/basketbale/hádzanej existuje remíza len v riadnom čase, "
           "pre futbal je to pravidlo prevzaté z legacy providera (providers/tipsport_sk_live.py:1-10)")
_R2 = Rule(LABELS_2WAY, _WINNER_2_NA, _RACKET, ROLES_2WAY,
           "2 výsledky 1/2, remíza v týchto športoch neexistuje; rovnaké ako legacy provider")
_RDC = Rule(LABELS_DOUBLE_CHANCE, _DOUBLE_CHANCE_3_REG, _CONTACT, ROLES_DOUBLE_CHANCE,
            "labely 10/02/12 sú presne doplnky 1/X/2 a sedia v tom istom trhu/riadku ako 1X2 "
            "(eventTable t-1gp1-1 bunka 2, offer stĺpce 10/02/12 vedľa 1/0/2)")
_RHALF = Rule(LABELS_3WAY, _WINNER_3_HALF, _HALF, ROLES_3WAY,
              "natívny typ WINNER_HALFTIME / tabuľka „Výsledok 1. polčasu“ s labelom 1.pol; "
              "obdobie je v kóde trhu, nie odvodené z poradia")

# Kľúč = (rodina natívneho typu trhu, presný názov trhu alebo None). Rodina vzniká z kódu odrezaním
# čísla skupiny/tabuľky ("WINNER_3W-1/1" -> "WINNER_3W"); číslo skupiny sa v záznamoch mení rovnako pre
# celý zápas aj pre polčas, preto sa ním obdobie nedá určiť (rozhoduje názov tabuľky).
RULES: dict[tuple[str, str | None], tuple[Rule, ...]] = {
    ("WINNER_3W_2W_2W_3U", None): (_R3, _RDC),                  # LIVE eventGroupId
    ("WINNER_3W_2W_2W_2U", None): (_R2,),                       # LIVE eventGroupId
    ("WINNER_HALFTIME", None): (_RHALF,),                       # LIVE eventGroupId
    ("WINNER_WHOLE_MATCH", None): (_R3, _R2, _RDC),             # PREMATCH offer matchView
    ("WINNER_3W", "Výsledok zápasu"): (_R3, _RDC),              # PREMATCH detail eventStatId
}
# Typy, ktoré poznáme a zámerne neklasifikujeme – konkrétny dôvod namiesto všeobecného „neoverené“.
KNOWN_UNMAPPED: dict[str, str] = {
    "ASIAN_TOTAL": "počet gólov/bodov s čiarou v labeli; pravidlo 90 minút ani jednotka pre scanner "
                   "nie sú doložené (AGENTS.md: futbalové totals sa neposielajú)",
    "ASIAN_HANDICAP_2W_AWAY": "handicap s čiarou a znamienkom v mene výberu; smer a rozsah nie sú doložené",
    "TOTAL_PARTICIPANT": "počet gólov jedného tímu; tímové totaly scanner porovnáva len pri futbale, "
                         "ktorý tu nie je doložený",
    "BOTH_SHOOTS_X_GOALS": "obaja dajú aspoň X gólov (prah je v názve boxu), nie štandardné „obaja dajú“",
    "HALFTIME_VS_FULLTIME": "polčas a výsledok zápasu spolu; scanner takú rodinu nepozná",
    "HALFTIME_OR_FULLTIME": "polčas alebo výsledok zápasu; scanner takú rodinu nepozná",
    "WINNER_2W_SET": "víťaz konkrétneho setu (label 1.s…4.s); vyhodnotenie setu vrátane tajbrejku "
                     "nie je v repozitári doložené",
    "WINNER_2W_FRAME": "víťaz framu v snookri; setová rodina pre snooker neexistuje",
    "WINNER_2W_MAP": "víťaz mapy; mapy sú jednotka, ktorú scanner neporovnáva",
    "WINNER_GAME": "víťaz gamu v tenise; vyhodnotenie gamu nie je doložené",
    "WINNER_QUARTER": "víťaz štvrtiny; scanner neporovnáva štvrtiny",
    "WINNER_RACE": "víťaz turnaja (golf, 9 účastníkov), nie zápas dvoch strán",
    "XTH_GOAL": "kto dá N-tý gól zápasu; nie je víťaz zápasu",
    "ASIAN_TOTAL_QUARTER_POINTS": "počet bodov v štvrtine; scanner neporovnáva štvrtiny",
    "ASIAN_TOTAL_SET_POINTS": "počet bodov v sete; scanner porovnáva len celozápasové jednotky",
    "ASIAN_TOTAL_SET_GAMS": "počet gamov v sete; scanner porovnáva len celozápasové jednotky",
    "ASIAN_TOTAL_WHOLE_MATCH_GAMS": "počet gamov za zápas; pravidlo (setová jednotka) nie je pre scanner doložené",
    "ASIAN_TOTAL_WHOLE_MATCH_FRAMES": "počet framov za zápas; scanner framy neporovnáva",
    "ASIAN_TOTAL_WHOLE_MATCH_POINTS": "počet bodov za zápas; scanner túto jednotku neporovnáva",
    "ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS": "počet bodov vrátane predĺženia; kombinácia s predĺžením "
                                                   "nie je pre scanner doložená",
    "ASIAN_TOTAL_HALFTIME_POINTS": "počet bodov v polčase; polčasový total nie je pre scanner doložený",
    "ASIAN_TOTAL_HALFTIME_GOALS": "počet gólov v polčase; polčasový total nie je pre scanner doložený",
    "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME": "handicap vrátane predĺženia; typ to síce hovorí, ale "
                                                "znamienko ani rozsah nie sú doložené",
    "TOP_MATCHES": "TOP prehľad nemá identitu typu trhu (len bunky 1/0/2/10/02), preto sa neklasifikuje",
    "WINNER_3W": "víťaz 1. polčasu z detailu nesie v bunkách poradové čísla ponuky (10001…), nie kódy "
                 "výsledkov 1/0/2, preto sa rola nedá určiť; LIVE trh WINNER_HALFTIME kódy má",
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


def classify(sport_name: str | None, code: str, name: str | None,
             labels: Iterable[str]) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, label výsledku -> rola, dôvod chýbajúceho významu). Pri pochybnosti vždy dôvod."""
    got = [str(label) for label in labels]
    if len(set(got)) != len(got):
        return None, {}, f"nejednoznačné labely výsledkov {sorted(got)} – rola by nebola jednoznačná"
    key = (family(code), name)
    rules = RULES.get(key) or RULES.get((key[0], None), ())
    wanted = frozenset(got)
    for rule in rules:
        if rule.labels != wanted:
            continue
        if sport_name not in rule.sports:
            return None, {}, (f"typ {code!r} a sada {sorted(got)} sú doložené, ale pre šport "
                              f"{sport_name!r} pravidlo nie je overené")
        return rule.semantics, {label: rule.roles[label] for label in got}, None
    if RULES.get(key) or RULES.get((key[0], None)):
        return None, {}, f"neočakávaná sada výsledkov {sorted(got)} pre typ {code!r}"
    return None, {}, KNOWN_UNMAPPED.get(key[0]) or UNVERIFIED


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
           confirmed_at: float | None = None, max_age: float | None = None) -> Market:
    """Jeden natívny trh -> kontrakt; význam z `classify`, nič sa nezahadzuje."""
    code = str(raw.get("event_group_id") or "")
    name = str(raw.get("name") or code)
    semantics, role_by_label, note = classify(sport_name, code, raw.get("name"), _labels(raw))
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
    markets = []
    for item in match.get("markets") or ():
        at, age = market_times(item) if market_times is not None else (None, None)
        if at is None:
            at = _latest(item)
        markets.append(market(item, sport_name=sport_name, transport=transport,
                              observed_at=at or 0.0,   # bez času zmeny ostáva 0.0: token sa nesmie hýbať
                              confirmed_at=at if market_times is not None else None, max_age=age))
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
        extra={"sport_id": match.get("sport_id"), "super_sport": match.get("super_sport"),
               "competition_annual_id": match.get("competition_annual_id"),
               "not_started": match.get("not_started"), "ended": match.get("ended")})
