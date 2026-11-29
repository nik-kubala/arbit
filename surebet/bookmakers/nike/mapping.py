"""Natívne ID stávok a tipov sa zachovajú; nepodložený význam zostáva bez exportu do arbitráže."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Iterable

from ...ingestion.contract import (BTTS, CLOSED, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, OPEN,
                                   OVERTIME, SUSPENDED, TOTALS, WINNER, Fixture, Market, Selection,
                                   Semantics, valid_price)

PRE_MAX_AGE = 120.0
SPORTS = {
    "/futbal": "soccer", "/hokej": "icehockey", "/tenis": "tennis", "/basketbal": "basketball",
    "/hadzana": "handball", "/volejbal": "volleyball", "/stolny-tenis": "tabletennis",
    "/efutbal": "esports", "/ehokej": "esports", "/ebasketbal": "esports", "/eamericky-futbal": "esports",
    "/counter-strike": "esports", "/dota-2": "esports",
}
PLAN = "https://prod-static.nike.sk/nike/cms_uploads/HP-KS_1.7.2025.pdf"
_RESULT = {"49": "home", "88": "draw", "50": "away"}
_DOUBLE = {"52": "1X", "51": "12", "53": "X2"}
_TEAMS = {"49": "home", "50": "away"}
_TOTAL = {"49": "under", "50": "over"}
_GOAL = {"49": "yes", "50": "no"}
_TRAILING_NUMBER = re.compile(r"\s([+-]?\d+(?:[.,]\d+)?)$")


@dataclass(frozen=True, slots=True)
class Rule:
    family: str
    roles: dict[str, str]
    evidence: str
    period: str = MATCH
    side: str | None = None
    double: bool = False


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
}


def text(value) -> str:
    if isinstance(value, dict):
        value = value.get("sk") or value.get("en")
    return value.strip() if isinstance(value, str) else ""


def _start(value) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError):
            pass
    return None


def _price_status(bet: dict) -> str:
    state = str(bet.get("bettingState", "")).lower()
    if state == "running":
        return OPEN
    return CLOSED if state in ("closed", "cancelled", "finished", "resulted") else SUSPENDED


def _selection(cell: dict, code: str, status: str) -> Selection:
    price = cell.get("odds")
    if status == OPEN and (cell.get("enabled") is not True or cell.get("locked") is not False or not valid_price(price)):
        status = SUSPENDED
    return Selection(code, text(cell.get("name")), float(price) if valid_price(price) else None, status,
                     extra={"odds": price, "enabled": cell.get("enabled"), "locked": cell.get("locked")})


def _line(name: str) -> float | None:
    m = _TRAILING_NUMBER.search(name)
    return float(m[1].replace(",", ".")) if m else None


def _one_team(name: str, team: str | None, other: str | None) -> bool:
    """Trh jedného tímu menuje práve ten tím: časť popisu za posledným ':' (popis obsahuje aj súpera
    v páre 'domáci - hostia')."""
    tail = name.rsplit(":", 1)[-1]
    return bool(team) and team in tail and (not other or other not in tail)


def _semantics(rule: Rule, codes: dict[str, Selection], params, teams: tuple[str | None, str | None],
               name: str) -> Semantics | None:
    unit = side = line = None
    family = rule.family
    home, away = teams
    if family in (TOTALS, HANDICAP):
        if len(params) != 1:
            return None
        try:
            line = float(params[0])
        except (ValueError, TypeError):
            return None
        # polová alebo celá čiara (celú páruje arbitráž len cez `_line_pairs`); štvrtinová nemá záznam
        if line == 0 or (2 * line) % 1 or (family == TOTALS and line < 0):
            return None
        unit, side = "goals", rule.side
        n1, n2 = codes["49"].name, codes["50"].name
        if family == TOTALS:
            if (not n1.startswith("menej ako ") or not n2.startswith("viac ako ") or
                    _line(n1) != line or _line(n2) != line):
                return None
            if rule.side and not _one_team(name, home if rule.side == "home" else away,
                                           away if rule.side == "home" else home):
                return None
        elif n1.rsplit(" ", 1)[0].strip() != home or n2.rsplit(" ", 1)[0].strip() != away or (
                _line(n1) != line or _line(n2) != -line):
            return None
    elif params:
        return None
    elif family in (WINNER, DRAW_NO_BET) and (codes["49"].name != home or codes["50"].name != away or
                                             ("88" in rule.roles and codes["88"].name != "remíza")):
        return None
    elif family == BTTS and (codes["49"].name, codes["50"].name) != ("áno", "nie"):
        return None
    if rule.double and any(codes[k].name != role for k, role in _DOUBLE.items()):
        return None
    return Semantics(family, len(rule.roles), rule.period, unit=unit, line=line, side=side)


def well_formed(bets: Iterable[dict]) -> bool:
    """Každá stávka má identitu a pole výberov s aspoň jedným tipom; neznámy tvar nesmie vydávať
    zápas za úplný detail."""
    for b in bets:
        if not (isinstance(b, dict) and isinstance(b.get("betId"), str) and b.get("marketId") is not None
                and isinstance(b.get("selectionGrid"), list)):
            return False
        grid = b["selectionGrid"]
        if any(not isinstance(row, list) for row in grid):
            return False
        if not any(isinstance(c, dict) and c.get("type") == "selection" and "tip" in c for row in grid for c in row):
            return False
    return True


def _definition(market: Market) -> tuple:
    """Natívna identita a definícia trhu: rovnaké ID nestačí, zhodovať sa musí aj typ, sada výberov
    a odvodený význam – inak môže ísť o iný trh pod znovupoužitým `betId`."""
    return (market.type_id, frozenset((s.id, s.name) for s in market.selections),
            tuple(market.extra.get("params") or ()), bool(market.extra.get("special")))


def _consistent(previous: Market, fresh: Market) -> bool:
    """Novo dokázaný význam smie nahradiť nedokázaný, ale `semantics=None` z neúplnej odpovede
    nesmie prepísať už dokázaný význam."""
    return (_definition(previous) == _definition(fresh) and
            (fresh.semantics == previous.semantics or
             (fresh.semantics is not None and previous.semantics is None)))


def _repriced(previous: Market, fresh: Market) -> Market:
    """Cena a dostupnosť z novšieho zoznamu; dokázaný význam a čas detailu ostávajú.

    `detail_confirmed_at` drží vek detailu, aby obnova ceny katalógom neposunula termín ďalšieho
    detailu. Stav trhu sa berie zo zoznamu len keď ho zoznam naozaj nesie (orezaný zoznam ho nemá).
    """
    roles = {s.id: s.role for s in previous.selections}
    known = bool(fresh.extra.get("betting_state"))
    detail_at = previous.extra.get("detail_confirmed_at", previous.confirmed_at)
    return replace(fresh, semantics=previous.semantics, note=previous.note,
                   selections=tuple(replace(s, role=roles.get(s.id)) for s in fresh.selections),
                   status=fresh.status if known else previous.status,
                   extra={**previous.extra, "detail_confirmed_at": detail_at,
                          "promo_box": previous.extra.get("promo_box") or fresh.extra.get("promo_box")})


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
            elif ((part.confirmed_at or 0.0) < (prev.confirmed_at or 0.0)
                  or _definition(prev) != _definition(part)):
                out.append(prev)
            else:
                out.append(part if prev.transport == "CDP:list" and "detail_confirmed_at" not in prev.extra
                           else _repriced(prev, part))
            seen.add(part.id)
    out.extend(m for m in old.values() if m.id not in seen)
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
        stale = prev is not None and (m.confirmed_at or 0.0) < (prev.confirmed_at or 0.0)
        out.append(prev if prev is not None and (stale or not _consistent(prev, m)) else m)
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
        url=f"https://www.nike.sk/tipovanie{slug}" if slug else previous.url,
        extra={**fresh.extra, "sports_slug": slug},
        complete=False,
    )


def _markets(bets: Iterable[dict], *, at: float, sport: str | None,
             teams: tuple[str | None, str | None], special_bets: frozenset[str] = frozenset(),
             transport: str, classify: bool) -> Iterable[Market]:
    for b in bets:
        if not (isinstance(b, dict) and isinstance(b.get("betId"), str) and b.get("marketId") is not None
                and isinstance(b.get("selectionGrid"), list)):
            continue                      # nedá sa identifikovať; úplnosť zápasu to zruší
        bid = str(b["betId"])
        typ = str(b["marketId"])
        state, name = _price_status(b), text(b.get("header")) or typ
        cells = [c for row in b["selectionGrid"] if isinstance(row, list)
                 for c in row if isinstance(c, dict) and c.get("type") == "selection" and "tip" in c]
        pairs = [(str(c["tip"]), c) for c in cells]
        ids = [code for code, _ in pairs]
        dup = len(set(ids)) != len(ids)
        selections = tuple(_selection(c, f"{code}/{i}" if dup else code, state) for i, (code, c) in enumerate(pairs))
        params, extras = b.get("betParams", []), b.get("extras", [])
        # `special_bets` = trh prišiel cez promo box (`boxes[].special`). To je prezentácia boxu, nie
        # vlastnosť trhu: promo box záznamu nesie CELÝ zoznam trhov zápasu (92 = `betCount`) a skutočná
        # Superšanca je samostatný trh s `extras=['SUPER_CHANCE']`. Variant trhu dokazuje len jeho pole.
        special = bool(extras or b.get("special") or b.get("variant"))
        base = Market(bid, name, selections, typ, state, observed_at=at, confirmed_at=at, transport=transport,
                      extra={"bet_id": bid, "channel": b.get("channelId"), "game": b.get("game"),
                             "params": params, "flags": extras, "special": special,
                             "betting_state": b.get("bettingState"), "promo_box": bid in special_bets})
        if special:
            yield replace(base, note="špeciál/variant nemá overené pravidlá")
            continue
        if not classify:
            yield replace(base, note="neúplný natívny detail")
            continue
        rule = RULES.get(typ) if sport == "soccer" and all(teams) else None
        if rule is None:
            if sport == "soccer" and all(teams) and typ == "109" and set(ids) == _TEAMS.keys() and not dup and not params:
                yield replace(base, semantics=Semantics(WINNER, 2, scope=OVERTIME),
                              selections=tuple(replace(s, role=_TEAMS[s.id]) for s in selections),
                              extra={**base.extra, "evidence": f"{PLAN} §14 bod 6; do rozhodnutia"})
            else:
                yield replace(base, note="natívny typ pre tento šport nemá overený význam")
            continue
        expected = rule.roles.keys() | _DOUBLE.keys() if rule.double else rule.roles.keys()
        if dup or set(ids) != expected:
            yield replace(base, note="neočakávané natívne výbery")
            continue
        codes = {s.id: s for s in selections}
        sem = _semantics(rule, codes, params, teams, name) if isinstance(params, (tuple, list)) else None
        if sem is None:
            yield replace(base, note="nepodporovaná čiara alebo nesúlad parametrov a tipov")
            continue
        yield _classified(base, sem, rule.roles, rule.evidence)
        if rule.double:
            double = replace(base, id=f"{bid}/double", name=f"{name} – dvojtip")
            yield _classified(double, Semantics(DOUBLE_CHANCE, 3, sem.period), _DOUBLE, rule.evidence)


def _classified(market: Market, sem: Semantics, roles: dict[str, str], evidence: str) -> Market:
    return replace(market, semantics=sem, extra={**market.extra, "evidence": evidence},
                   selections=tuple(replace(s, role=roles[s.id]) for s in market.selections if s.id in roles))


def _unassigned_participants(event: dict, bets: tuple) -> tuple[str, ...]:
    """BetParticipants nemá rolu ani meno; poradie ID nie je doklad orientácie."""
    ids = set()
    for bet in bets:
        if str(bet.get("sportEventId")) != str(event["sportEventId"]):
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
                     max_age: float = PRE_MAX_AGE, transport: str = "REST:detail",
                     keep_markets: bool = True) -> Fixture:
    """`classify=None` = význam len pri úplnom detaile (predvolené). Zoznam a neúplný detail sa
    klasifikujú podľa toho, čo ich vlastné polia dokazujú; `complete` hovorí len o úplnosti zoznamu trhov.
    `keep_markets=False` = iba hlavička zápasu (katalóg), trhy dodá neskorší detail."""
    eid = str(event["sportEventId"])
    participants = [text(p) for p in event.get("participants", [])]
    teams = tuple(participants) if event.get("matchTemplate") == "H2H" and len(participants) == 2 else (None, None)
    home, away = teams
    sport = SPORTS.get(slug)
    bets = tuple(bets)
    refs, alternatives = _statistics_refs(event)
    markets = tuple(_markets(bets, at=at, sport=sport, teams=teams, special_bets=special_bets,
                             transport=transport,
                             classify=complete if classify is None else classify)) if keep_markets else ()
    count = event.get("betCount")
    return Fixture(eid, " – ".join(participants) or f"Niké {eid}", str(event["sportId"]), at, max_age, markets,
                   sport, text(event.get("tournamentName")), str(event["tournamentId"]) if event.get("tournamentId") is not None else None,
                   home, away, _start(event.get("expiration")), status=CLOSED if event.get("isLive") is True else OPEN,
                   complete=complete, declared_markets=count if type(count) is int else None, observed_at=at,
                   url=f"https://www.nike.sk/tipovanie{slug}" if slug else "https://www.nike.sk/tipovanie",
                   refs=refs, identity_extra_refs=tuple((sport or "", ns, rid) for ns, rid in alternatives),
                   extra={"template": event.get("matchTemplate"), "sports_slug": slug,
                          "unassigned_participant_ids": _unassigned_participants(event, bets)})
