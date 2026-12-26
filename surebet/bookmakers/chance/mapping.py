"""Chance -> kontrakt zbernej vrstvy: každý zápas, trh a výber; význam len tam, kde je doložený.

Chance.sk používa rovnakú štruktúru ponuky ako Tipsport (vzorka z 25. 12. 2026: zhoda
1043/1043 ID zápasov v zozname, 923/923 buniek kurzu v párovom detaile fetched 5 s od seba,
rovnaké ID súťaží/tabuliek/boxov/buniek – VERIFICATION.md). Parsovanie a klasifikácia významu sa
preto znovupoužívajú z balíka `surebet.bookmakers.tipsport` (`native_detail.parse_detail`,
`mapping.fixture`): natívne kódy (superSportId, eventStatId, labely výberov), na ktorých stoja
overené pravidlá významu, sú na oboch kanáloch tie isté. Jediný rozdiel je origin – URL zápasu sa
po mapovaní prepíše na `https://www.chance.sk`.

Čisté funkcie bez siete a hodín: časy potvrdenia prichádzajú parametrom (`received_at` = čas
prijatia odpovede). Do kontraktu ide VŠETKO, čo stávkovka poslala; trh bez doloženého významu
ostáva so `semantics=None` a dôvodom v `note`. Kľúče scannera sem nepatria – vznikajú v
`surebet/ingestion/semantics.py`.
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Mapping

from ...ingestion.contract import CLOSED, OPEN, SUSPENDED, Fixture
from ..tipsport import mapping as _shared
from ..tipsport.native_detail import parse_detail as _parse_detail

ORIGIN = "https://www.chance.sk"
TRANSPORT = "cdp"
_SRL = re.compile(r"\bSRL\b|simulated\s+reality", re.I)
_SUSPENSIONS = ("postponed", "canceled", "cancelled", "abandoned")


def _is_srl(match: Mapping[str, Any], competition: Any = None) -> bool:
    labels = (competition, match.get("competition"), match.get("nameFull"), match.get("superSport"),
              match.get("participantHome"), match.get("participantVisiting"))
    return match.get("srl") is True or any(isinstance(v, str) and _SRL.search(v) for v in labels)


def _flags(match: Mapping[str, Any]) -> dict[str, bool]:
    return {k: match[k] for k in ("ended", *_SUSPENSIONS) if isinstance(match.get(k), bool)}


def _phase(match: Mapping[str, Any]) -> str:
    if match.get("ended") is True:
        return CLOSED
    if any(match.get(key) is True for key in _SUSPENSIONS):
        return SUSPENDED
    return OPEN


def merge_header(old: Fixture, new: Fixture) -> Fixture:
    """Neprítomnosť príznaku v čiastočnej odpovedi neodvoláva pozastavenie."""
    flags = {**old.extra.get("phase_flags", {}), **new.extra.get("phase_flags", {})}
    if old.status == CLOSED:
        flags["ended"] = True
    extra = {**new.extra, "phase_flags": flags} if flags else new.extra
    return replace(new, url=new.url or old.url, status=_phase(flags), extra=extra)


def _relative_url(match: Mapping[str, Any]) -> str | None:
    path = match.get("url")
    if isinstance(path, str) and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return None


def _num(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _complete_detail(match: Mapping[str, Any]) -> bool:
    """Dôkaz úplnosti detailu (rovnaké pravidlo ako `tipsport.cdp_source._detail_completeness`):
    skupina GROUP_ALL, všetky jej `tableIds` prítomné v `eventTables`, každá tabuľka má neprázdne
    boxy s bunkami a `countEventTables` (ak je uvedený) neprevyšuje počet tabuliek."""
    tables = match.get("eventTables")
    if not isinstance(tables, list) or not tables:
        return False
    groups = match.get("eventTableGroups")
    group_all = None
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, Mapping) and group.get("groupId") == "GROUP_ALL":
                group_all = group
                break
    if group_all is None:
        return False
    declared = group_all.get("tableIds")
    if not isinstance(declared, list) or not declared:
        return False
    present = {str(t.get("id")) for t in tables if isinstance(t, Mapping) and t.get("id") is not None}
    if not all(str(tid) in present for tid in declared):
        return False
    for t in tables:
        if not isinstance(t, Mapping) or not isinstance(t.get("boxes"), list) or not t["boxes"]:
            return False
        for b in t["boxes"]:
            if not isinstance(b, Mapping) or not isinstance(b.get("cells"), list) or not b["cells"]:
                return False
    count = _num(match.get("countEventTables"))
    if count is not None and count > len(tables):
        return False
    return True


def _stamp(fx: Fixture, at: float, max_age: float, url: str | None,
           observed_at: float | None, flags: dict[str, bool]) -> Fixture:
    """Potvrdenie a max. vek na úrovni trhov (odpoveď ich všetky niesla v čase `at`) + URL na Chance.
    `observed_at` je LOKÁLNY čas prijatia – oddelený od `confirmed_at` (kotvy potvrdenia); default
    `at` pre priame volania mapovania mimo zdroja."""
    obs = at if observed_at is None else observed_at
    markets = tuple(replace(m, confirmed_at=at, max_age=max_age, observed_at=obs) for m in fx.markets)
    extra = {**fx.extra, "phase_flags": flags} if flags else fx.extra
    return replace(fx, markets=markets, url=ORIGIN + url if url else None, observed_at=obs,
                   status=_phase(flags), extra=extra)


def detail(data: Mapping[str, Any], received_at: float, max_age: float,
           observed_at: float | None = None) -> Fixture | None:
    """Úplný detail zápasu (`GET /rest/offer/v3/matches/<id>`) -> Fixture s plnou štruktúrou trhov.

    Parsovanie aj klasifikácia významu sú zdieľané s Tipsportom. Pre SRL vracia None.
    `complete=True` len s dôkazom GROUP_ALL (viď `_complete_detail`); inak sa trhy zbierajú,
    ale úplnosť rozsahu sa netvrdí."""
    if not isinstance(data, Mapping):
        raise ValueError("detail musi byt objekt")
    match = data.get("match")
    if not isinstance(match, Mapping):
        raise ValueError("detail musi mat objekt match")
    if _is_srl(match):
        return None
    _match_id, row = _parse_detail(data, received_at)
    complete = _complete_detail(match)
    for market in row["markets"]:
        valid = [s for s in market["selections"] if s["opp_id"] > 0 and s["event_id"] > 0]
        if len(valid) != len(market["selections"]):
            complete = False
            market["selections"] = valid
    row["markets"] = [m for m in row["markets"] if m["selections"]]
    fx = _shared.fixture(row, live=False, confirmed_at=received_at, max_age=max_age,
                         complete=complete, transport=TRANSPORT,
                         declared_markets=_num(match.get("countEventTables")))
    return _stamp(fx, received_at, max_age, _relative_url(match), observed_at, _flags(match))


def _cell(raw: Any, at: float) -> dict | None:
    """Bunka `oppsTab` zoznamu -> riadok výberu v tvare, ktorý číta zdieľané `mapping.fixture`.
    Bunka bez natívnej identity (chýba ID výberu alebo trhu) nie je dôkaz – vynechá sa."""
    if not isinstance(raw, Mapping):
        return None
    opp_id, event_id = raw.get("id"), raw.get("eventId")
    if not all(_num(v) is not None and v > 0 for v in (opp_id, event_id)):
        return None
    odd = raw.get("odd")
    price = float(odd) if isinstance(odd, (int, float)) and not isinstance(odd, bool) else None
    enabled = raw.get("bettingEnabled")
    return {"opp_id": opp_id, "event_id": event_id, "label": str(raw.get("label") or ""),
            "name": "", "odd": price,
            "betting_enabled": enabled if isinstance(enabled, bool) else None,
            "available": None, "updated_at": at, "date_closed": raw.get("dateClosed")}


def _match_row(match: Mapping[str, Any], super_sport_id: Any, at: float) -> tuple[dict, str | None]:
    """Zápas zo zoznamu -> (riadok pre zdieľané `mapping.fixture`, relatívna URL).
    Trhy sa grupujú podľa `eventId` buniek `oppRows[].oppsTab[]`; výbery sa deduplikujú podľa ID."""
    markets: dict[Any, dict] = {}
    order: list[Any] = []
    rows = match.get("oppRows")
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, Mapping):
                continue
            tab = r.get("oppsTab")
            if not isinstance(tab, list):
                continue
            for raw in tab:
                cell = _cell(raw, at)
                if cell is None:
                    continue
                ev = cell["event_id"]
                market = markets.get(ev)
                if market is None:
                    market = {"event_id": ev, "name": "", "label": "", "event_group_id": None,
                              "selections": []}
                    markets[ev] = market
                    order.append(ev)
                if all(s["opp_id"] != cell["opp_id"] for s in market["selections"]):
                    market["selections"].append(cell)
    row = {"match_id": match.get("id"), "name": match.get("nameFull") or "",
           "super_sport_id": super_sport_id if super_sport_id is not None else match.get("superSportId"),
           "sport_id": match.get("sportId"), "sport": match.get("sport"),
           "super_sport": match.get("superSport"),
           "competition": match.get("competition"), "competition_id": match.get("competitionId"),
           "competition_annual_id": match.get("competitionAnnualId"),
           "date_closed": match.get("dateClosed"),
           "declared_markets": _num(match.get("countEventTables")),
           "markets": [markets[ev] for ev in order]}
    return row, _relative_url(match)


def _merge_row(into: dict, row: dict, rel_url: str | None, home: Any, away: Any) -> None:
    """Rovnaký zápas vo viacerých záložkách: trhy sa zlúčia podľa `eventId`, výbery podľa ID;
    hlavička a URL ostanú z prvého výskytu (doplní sa len chýbajúca URL/účastníci)."""
    by_ev = {str(mk["event_id"]): mk for mk in into["row"]["markets"]}
    for mk in row["markets"]:
        ev = str(mk["event_id"])
        existing = by_ev.get(ev)
        if existing is None:
            into["row"]["markets"].append(mk)
            by_ev[ev] = mk
            continue
        known = {str(s["opp_id"]) for s in existing["selections"]}
        existing["selections"].extend(s for s in mk["selections"] if str(s["opp_id"]) not in known)
    if not into["url"] and rel_url:
        into["url"] = rel_url
    if not into["home"] and isinstance(home, str) and home.strip():
        into["home"], into["away"] = home, away


def overview(data: Mapping[str, Any], received_at: float, max_age: float,
             observed_at: float | None = None, *, filtered_srl: set[str] | None = None) -> list[Fixture]:
    """Zoznam ponuky (`POST /rest/offer/v2/offer`) -> Fixture pre každý zápas so všetkými bunkami.

    Zoznam nesie hlavičku zápasu a čiastočné ceny (bunky `oppsTab`); mená trhov ani `eventStatId`
    v ňom nie sú, preto trhy zo zoznamu ostávajú bez významu (`semantics=None` + note) – klasifikáciu
    doplní až detail. Príznak `inLive` sa ukladá do `extra`, ale NIE je dôkazom LIVE stavu (môže
    označovať budúci prenos); LIVE sa touto cestou nezbiera (INFO.live=False)."""
    if not isinstance(data, Mapping):
        raise ValueError("zoznam musi byt objekt")
    sports = data.get("offerSuperSports")
    if not isinstance(sports, list):
        raise ValueError("zoznam musi mat offerSuperSports")
    entries: dict[Any, dict] = {}
    excluded = set()
    for ss in sports:
        if not isinstance(ss, Mapping):
            continue
        ss_id = ss.get("id")
        super_sport_id = ss_id.get("superSportId") if isinstance(ss_id, Mapping) else ss_id
        tabs = ss.get("tabs")
        if not isinstance(tabs, list):
            continue
        for tab in tabs:
            if not isinstance(tab, Mapping):
                continue
            sub = tab.get("subTabs")
            nodes = [tab] + ([s for s in sub if isinstance(s, Mapping)] if isinstance(sub, list) else [])
            for node in nodes:
                annuals = node.get("offerCompetitionAnnuals")
                if not isinstance(annuals, list):
                    continue
                for ca in annuals:
                    if not isinstance(ca, Mapping):
                        continue
                    matches = ca.get("matches")
                    if not isinstance(matches, list):
                        continue
                    for m in matches:
                        if not isinstance(m, Mapping) or m.get("id") is None:
                            continue
                        if _is_srl(m, ca.get("name")):
                            excluded.add(str(m["id"]))
                            continue
                        row, rel_url = _match_row(m, super_sport_id, received_at)
                        fid = row["match_id"]
                        entry = entries.get(fid)
                        if entry is None:
                            entries[fid] = {"row": row, "url": rel_url, "flags": _flags(m),
                                            "home": m.get("participantHome"),
                                            "away": m.get("participantVisiting"),
                                            "in_live": m.get("inLive")}
                        else:
                            for key, value in _flags(m).items():
                                entry["flags"][key] = value or entry["flags"].get(key, False)
                            _merge_row(entry, row, rel_url, m.get("participantHome"),
                                       m.get("participantVisiting"))
    if filtered_srl is not None:
        filtered_srl.update(excluded)
    out = []
    for entry in entries.values():
        row = entry["row"]
        if str(row["match_id"]) in excluded:
            continue
        fx = _shared.fixture(row, live=False, confirmed_at=received_at, max_age=max_age,
                             complete=False, transport=TRANSPORT,
                             declared_markets=_num(row.get("declared_markets")))
        home, away = entry["home"], entry["away"]
        if fx.home is None and isinstance(home, str) and home.strip():
            fx = replace(fx, home=home.strip(),
                         away=away.strip() if isinstance(away, str) and away.strip() else None)
        extra = dict(fx.extra)
        extra["in_live_flag"] = entry["in_live"]
        out.append(_stamp(replace(fx, extra=extra), received_at, max_age,
                          entry["url"], observed_at, entry["flags"]))
    return out
