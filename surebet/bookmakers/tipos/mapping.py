"""Tipos -> kontrakt zbernej vrstvy: každý zápas, trh a výsledok; význam len tam, kde je doložený.

Čisté funkcie bez siete a hodín. Do kontraktu ide VŠETKO, čo stávkovka poslala. `Semantics` dostane trh
iba vtedy, keď sedí overené pravidlo (natívny typ + presný názov typu) aj presná sada výsledkov; inak
`semantics=None` + dôvod v `note`. Kľúče scannera vznikajú až v surebet/ingestion/semantics.py.

Jeden trh kontraktu = jeden `Detail` Tiposu (jedna čiara typu, ID detailu je unikátne naprieč ponukou);
natívny typ je číslo pred „d“ v `Game.ID` („19d429529976“ -> 19, viacčiarové typy majú holé „25“).
Pravidlá vyhodnotenia: herný plán kurzových stávok (https://hp.etipos.sk/kurzove-stavky), čl. 11 a 14.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Mapping

from ...ingestion.contract import (BTTS, CLOSED, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE,
                                   OPEN, OVERTIME, REGULATION, SUSPENDED, TOTALS, WINNER, Fixture, Market,
                                   Selection, Semantics)

# ID športu z katalógu GetWebStandardCategories (= DisciplineID v LIVE). 164 Elektronický futbal zámerne nie.
SPORTS: dict[str, str] = {"28": "soccer", "31": "icehockey", "2": "tennis", "5": "basketball", "41": "volleyball",
                          "43": "tabletennis", "54": "handball"}
SCORE_SPORTS = {"soccer"}       # skóre „1:2“ -> „1-2“ len tam, kde sa porovnáva s inými zdrojmi (matcher)
URL = "https://tipkurz.etipos.sk/zapas/{}"
NAMES, OVER_UNDER, LINES = "names", "over_under", "handicap"
# OfferItemState z app.min.js: 0 None, 1 Created, 2 Opened, 3 Suspended, 4 Closed (zápas, typ, detail aj kurz)
_OPEN_STATES, _CLOSED_STATE = (0, 2), 4

_HP = "herný plán KS (hp.etipos.sk/kurzove-stavky)"
E_3WAY = f"{_HP} čl. 11: 1/X/2 platí pre riadny hrací čas, ak ponuka neuvádza inak; čl. 14 písm. a"
E_DC = f"{_HP} čl. 11: dvojtip 1X/X2/12 k stávke s troma výsledkami (riadny čas)"
E_2WAY = f"{_HP} čl. 11: dva výsledky, tip 1/2 = víťazstvo prvého/druhého; čl. 14 písm. b (body/sety)"
E_COUNT = f"{_HP} čl. 14: góly/body len v riadnom čase, ak ponuka výslovne neuvádza inak"
E_HANDICAP = f"{_HP} čl. 11 písm. c/d: handicap (čiara domácich so znamienkom); čl. 14: riadny čas"
E_PART = f"{_HP} čl. 11 písm. e: výsledok časti zápasu (1. polčas, 1. set)"
E_BTTS = f"{_HP} čl. 11 písm. h: gól oboch súperov; čl. 14: riadny čas"
E_OT = (f"názov typu výslovne „vrátane predĺženia (a nájazdov)“ = výnimka podľa {_HP} čl. 11/14; "
        f"z nájazdov sa počíta len rozhodujúci gól (čl. 14 písm. g)")
E_SETS = f"{_HP} čl. 14 písm. b: šport bez pevného času – po predpísanom počte setov/bodov"
E_DNB = "legacy: surebet/providers/tipos.py:299, vyhodnotenie neoverené (herný plán stávku bez remízy nedefinuje)"
E_TEAM = f"{E_COUNT}; názov typu = presné meno tímu zo zápasu (legacy surebet/providers/tipos.py:312)"

_1X2 = {"1": "home", "x": "draw", "2": "away"}
_12 = {"1": "home", "2": "away"}
_DC = {"1x": "1X", "x2": "X2", "12": "12"}
_YN = {"áno": "yes", "nie": "no"}
_OU_RE = re.compile(r"^(pod|nad) \(([+-]?\d+(?:\.\d+)?)\)$")      # „Pod (5.5)“ / „Nad (5.5)“
_HC_RE = re.compile(r"^tím ([12]) \(([+-]?\d+(?:\.\d+)?)\)$")    # „Tím 1 (-1.5)“ / „Tím 2 (+1.5)“
_SIDE = {"pod": "under", "nad": "over", "1": "home", "2": "away"}


@dataclass(frozen=True)
class Rule:
    semantics: Semantics             # bez čiary; pri totals/handicape ju doplní classify() z výsledkov
    name: str                        # presný názov typu (casefold); „{home}“/„{away}“ = meno tímu zo zápasu
    evidence: str                    # KDE je doložené vyhodnotenie
    roles: Mapping[str, str] | None = None   # NAMES: názov výsledku (casefold) -> rola
    shape: str = NAMES


def _r(family: str, way: int, evidence: str, name: str, roles: Mapping[str, str] | None = None, shape: str = NAMES,
       period: str = MATCH, scope: str = REGULATION, unit: str | None = None, side: str | None = None) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, side=side), name, evidence, roles, shape)


# (ID športu, natívny typ) -> pravidlo. Len kombinácie, ktoré scanner porovnáva a majú doložené vyhodnotenie.
RULES: dict[tuple[str, str], Rule] = {
    ("28", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("28", "20"): _r(DOUBLE_CHANCE, 3, E_DC, "dvojtip", _DC),
    ("28", "21"): _r(DRAW_NO_BET, 2, E_DNB, "stávka bez remízy", _12),
    ("28", "24"): _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="goals"),
    ("28", "25"): _r(TOTALS, 2, E_COUNT, "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("28", "27"): _r(TOTALS, 2, E_TEAM, "{home} celkový počet gólov", shape=OVER_UNDER, unit="goals", side="home"),
    ("28", "28"): _r(TOTALS, 2, E_TEAM, "{away} celkový počet gólov", shape=OVER_UNDER, unit="goals", side="away"),
    ("28", "36"): _r(BTTS, 2, E_BTTS, "obaja dajú gól", _YN),
    ("28", "64"): _r(WINNER, 3, E_PART, "1. polčas", _1X2, period="half1"),
    ("28", "69"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. polčas - počet gólov", shape=OVER_UNDER,
                     period="half1", unit="goals"),
    ("31", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("31", "20"): _r(DOUBLE_CHANCE, 3, E_DC, "dvojtip", _DC),
    ("31", "24"): _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="goals"),
    ("31", "25"): _r(TOTALS, 2, E_COUNT, "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("31", "100"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia a nájazdov)", _12, scope=OVERTIME),
    ("31", "101"): _r(HANDICAP, 2, E_OT, "handicap (vrátane predĺženia a nájazdov)", shape=LINES, scope=OVERTIME,
                      unit="goals"),
    ("31", "102"): _r(TOTALS, 2, E_OT, "počet gólov (vrátane predĺženia a nájazdov)", shape=OVER_UNDER,
                      scope=OVERTIME, unit="goals"),
    ("5", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("5", "13"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia)", _12, scope=OVERTIME),
    ("54", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("2", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("2", "6"): _r(WINNER, 2, E_PART, "1. set - víťaz", _12, period="set1", scope=NOT_APPLICABLE),
    ("43", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("41", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("41", "6"): _r(WINNER, 2, E_PART, "1. set - víťaz", _12, period="set1", scope=NOT_APPLICABLE),
    ("41", "9"): _r(HANDICAP, 2, f"{E_HANDICAP}; {E_SETS}", "sety - handicap", shape=LINES, scope=NOT_APPLICABLE,
                    unit="sets"),
    ("41", "197"): _r(TOTALS, 2, E_SETS, "celkový počet bodov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                      unit="points"),
    ("41", "350"): _r(TOTALS, 2, E_SETS, "počet setov", shape=OVER_UNDER, scope=NOT_APPLICABLE, unit="sets"),
}
# Typy, ktoré poznáme, ale zámerne neklasifikujeme – dôvod sa objaví v prehľade pokrytia.
KNOWN_UNMAPPED: dict[str, str] = {
    "21": "stávka bez remízy: herný plán ju nedefinuje, legacy pravidlo existuje len pre futbal",
    "27": "góly/body jedného tímu: scanner ich porovnáva len vo futbale",
    "28": "góly/body jedného tímu: scanner ich porovnáva len vo futbale",
}
UNVERIFIED = "typ trhu nie je overený"


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip().casefold()


def type_of(game: Mapping[str, Any]) -> str:
    """Natívny typ trhu: „19d429529976“ -> „19“, „25“ -> „25“."""
    return str(game.get("ID") or "").split("d", 1)[0]


def classify(sport_id: str, type_id: str, name: str, odds: list[Mapping[str, Any]], home: str | None,
             away: str | None) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, TipID -> rola, dôvod chýbajúceho významu). Pri každej pochybnosti vráť dôvod."""
    rule = RULES.get((sport_id, type_id))
    if rule is None:
        return None, {}, KNOWN_UNMAPPED.get(type_id, UNVERIFIED)
    want = rule.name
    if "{" in want:
        teams = _norm(home), _norm(away)
        if not all(teams) or teams[0] == teams[1]:
            return None, {}, "tímy zápasu sa nedajú rozlíšiť"
        want = want.format(home=teams[0], away=teams[1])
    if _norm(name) != want:
        return None, {}, "názov typu trhu nesedí s pravidlom"
    ids = [str(o.get("TipID")) for o in odds]
    names = [_norm(o.get("Name")) for o in odds]
    if len(set(ids)) != len(ids) or len(set(names)) != len(names):
        return None, {}, "duplicitné výsledky"
    if rule.shape == NAMES:
        if set(names) != set(rule.roles or ()):
            return None, {}, "neočakávaná sada výsledkov"
        return rule.semantics, {i: rule.roles[n] for i, n in zip(ids, names)}, None
    pattern = _OU_RE if rule.shape == OVER_UNDER else _HC_RE
    roles: dict[str, str] = {}
    lines: dict[str, float] = {}
    for tip, text in zip(ids, names):
        hit = pattern.match(text)
        if hit is None or _SIDE[hit.group(1)] in lines:
            return None, {}, "neočakávané výsledky"
        roles[tip] = _SIDE[hit.group(1)]
        lines[roles[tip]] = float(hit.group(2))
    if rule.shape == OVER_UNDER:
        if set(lines) != {"over", "under"} or lines["over"] != lines["under"]:
            return None, {}, "chýba strana alebo rôzne čiary"
        return replace(rule.semantics, line=lines["over"]), roles, None
    if set(lines) != {"home", "away"} or lines["home"] != -lines["away"]:
        return None, {}, "handicap strán nie je zrkadlový"
    return replace(rule.semantics, line=lines["home"] + 0.0), roles, None      # + 0.0: -0.0 -> 0.0


def _status(*states: Any) -> str:
    """Najhorší zo stavov OfferItemState; neznámy stav sa správa ako pozastavený."""
    out = OPEN
    for s in states:
        s = s or 0
        if s == _CLOSED_STATE:
            return CLOSED
        if s not in _OPEN_STATES:
            out = SUSPENDED
    return out


def selection(raw: Mapping[str, Any], role: str | None) -> Selection:
    """Kurz 0/1 (LIVE „State 3, Rate 0“) = mimo ponuky: price None, pôvodná hodnota v `extra`."""
    rate, state = raw.get("Rate"), raw.get("State") or 0
    ok = isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 1
    price = round(float(rate), 3) if ok else None          # protobuf float32: 1.940000057 -> 1.94
    extra = {k: v for k, v in (("state", None if state in _OPEN_STATES else state),
                               ("rate", None if ok else rate)) if v is not None}
    return Selection(str(raw.get("TipID")), str(raw.get("Name") or ""), price, _status(state), role, extra)


def market(sport_id: str, group: Mapping[str, Any], game: Mapping[str, Any], detail: Mapping[str, Any],
           home: str | None, away: str | None, observed_at: float, transport: str) -> Market:
    type_id, name = type_of(game), str(game.get("Name") or detail.get("Name") or "")
    odds = list(detail.get("OddsList") or ())
    sem, roles, note = classify(sport_id, type_id, name, odds, home, away)
    states = {"game_state": game.get("State"), "detail_state": detail.get("State")}
    extra = {k: v for k, v in (("game", game.get("ID")), ("group", group.get("Name")),
                               ("line_number", detail.get("LineNumber")), ("suspended", detail.get("Suspended")),
                               *((k, s) for k, s in states.items() if (s or 0) not in _OPEN_STATES)) if v}
    status = _status(game.get("State"), detail.get("State"), 3 if detail.get("Suspended") else 0)
    return Market(str(detail.get("ID")), name, tuple(selection(o, roles.get(str(o.get("TipID")))) for o in odds),
                  type_id=type_id, status=status, semantics=sem, note=note, observed_at=observed_at,
                  transport=transport, extra=extra)


def _markets(sport_id: str, event: Mapping[str, Any], home: str | None, away: str | None, observed_at: float,
             transport: str) -> tuple[Market, ...]:
    """Všetky detaily zápasu. Skupina „NOVÉ“ opakuje detaily z iných skupín s rovnakým ID -> berie sa prvý."""
    seen: set = set()
    out = []
    for group in event.get("GameGroups") or ():
        for game in group.get("Games") or ():
            for detail in game.get("Details") or ():
                if detail.get("ID") is None or detail["ID"] in seen:
                    continue
                seen.add(detail["ID"])
                out.append(market(sport_id, group, game, detail, home, away, observed_at, transport))
    return tuple(out)


def _teams(name: str) -> tuple[str | None, str | None]:
    """„Domáci - Hostia“; dlhodobé stávky (bez „ - “) a nejednoznačné názvy účastníkov nemajú."""
    parts = name.split(" - ")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        return None, None
    return parts[0].strip(), parts[1].strip()


def _start(raw: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except ValueError:
        return None


def prematch(sport_id: str, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], *, confirmed_at: float,
             max_age: float, observed_at: float, transport: str = "rest:events") -> Fixture:
    """Zápas z protobuf stromu (zoznam alebo detail). `path` = kategórie [šport, krajina, súťaž …]; zoznam so
    všetkými GameIds nesie celú ponuku zápasu (počet detailov sedí s DetailCount) -> complete=True."""
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    league = path[1:]
    date = (event.get("Date") or {}).get("Value")
    extra = {k: v for k, v in (("category_id", event.get("CategoryId")), ("is_live", event.get("IsLive")),
                               ("statistics_id", event.get("StatisticsExternalId"))) if v}
    return Fixture(
        id=str(event.get("Id")), name=name, sport_raw=sport_id, confirmed_at=confirmed_at, max_age=max_age,
        markets=_markets(sport_id, event, home, away, observed_at, transport), sport=SPORTS.get(sport_id),
        competition=" / ".join(str(b.get("Name")) for b in league if b.get("Name")),
        competition_id=str(league[-1]["Id"]) if league and league[-1].get("Id") else None,
        home=home, away=away, start=date / 1000 if isinstance(date, int) else None, live=False,
        complete=True, declared_markets=event.get("DetailCount"), observed_at=observed_at,
        # StatisticsExternalId = Sportradar match id (evidencia: events_*.json.gz, 119/155 zápasov)
        url=URL.format(event.get("Id")), extra=extra,
        refs={"sportradar": str(event["StatisticsExternalId"])} if event.get("StatisticsExternalId") else {})


# Polia LIVE zápasu, z ktorých fixture vzniká; StateTime/Stats/MatchTracker sa menia stále a nepoužívajú sa.
LIVE_KEYS = ("Name", "Date", "State", "StateName", "CategoryPath", "DetailsCount", "Results", "GameGroups", "ExternalID")


def live_key(event: Mapping[str, Any]) -> tuple:
    return tuple(event.get(k) for k in LIVE_KEYS)


def live_declared(event: Mapping[str, Any], detail: bool = False) -> int | None:
    """Deklarovaný počet trhov LIVE zápasu. DetailsCount SignalR detailu počíta aj opakovania toho istého detailu
    v skupine „NOVÉ“ (overené 62/62 zápasov 17. 11. 2026) -> pri detaile DetailsCount − opakovania."""
    declared = event.get("DetailsCount")
    if not detail or not isinstance(declared, int):
        return declared
    ids = [d.get("ID") for group in event.get("GameGroups") or () for game in group.get("Games") or ()
           for d in game.get("Details") or ()]
    return declared - (len(ids) - len(set(ids) - {None}))


def live(sport_id: str, event: Mapping[str, Any], *, confirmed_at: float, max_age: float,
         observed_at: float, detail: bool = False) -> Fixture:
    """Zápas z LIVE zoznamu (JSON; len hlavné trhy, DetailsCount je viac -> complete=False) alebo zo SignalR
    detailu (`detail`: celá ponuka zápasu v rovnakom tvare -> complete=True)."""
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    sport = SPORTS.get(sport_id)
    markets = _markets(sport_id, event, home, away, observed_at, "signalr" if detail else "rest:live")
    declared = live_declared(event, detail)
    main = next((r for r in event.get("Results") or () if isinstance(r, dict) and r.get("MainResult")), {})
    score = main.get("Score")
    score = score.replace(":", "-", 1) if sport in SCORE_SPORTS and isinstance(score, str) and ":" in score else None
    extra = {k: v for k, v in (("state", event.get("State")), ("state_name", event.get("StateName")),
                               ("score", main.get("Score")), ("external_id", event.get("ExternalID")),
                               ("sport_ext_id", event.get("SportExtId"))) if v is not None}
    return Fixture(
        id=str(event.get("ID")), name=name, sport_raw=sport_id, confirmed_at=confirmed_at, max_age=max_age,
        markets=markets, sport=sport,
        competition=str(event.get("CategoryPath") or ""), home=home, away=away, start=_start(event.get("Date")),
        live=True, status=_status(event.get("State")), complete=detail, declared_markets=declared,
        observed_at=observed_at, url=URL.format(event.get("ID")), score=score,
        # ExternalID v LIVE = Sportradar; pozri docs/matching-baseline.md §1.
        clock=str(event.get("StateName") or "") or None, extra=extra,
        refs={"sportradar": str(event["ExternalID"])} if event.get("ExternalID") else {})
