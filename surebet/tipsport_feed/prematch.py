"""Pasívny predzápasový (prematch) parser Tipsportu.

Spracúva iba telá REST odpovedí, ktoré mu doručí transport rozšírenia, pre štyri krátke názvy
endpointov zo zdieľaného kontraktu: ``sports`` (navigačný strom bez kurzov), ``offer`` (ponuka
športu/súťaže s tabmi, riadkami a príležitosťami), ``detail`` (trhy vybraného zápasu) a ``top``
(pozorované TOP zápasy – čiastočná ponuka).

Feed je čistý Python bez siete, vlákien a časovačov. Drží len to, čo bolo naozaj pozorované:
nedopĺňa kontinuitu ani fázu zápasu, každú bunku označuje ``available=False`` a nikdy netvrdí,
že zachytil všetky trhy. Katalóg a kurzy majú oddelené časy a katalóg nikdy neobnovuje kurzy.
"""

from __future__ import annotations

import copy
from pathlib import Path

PREMATCH_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "prematch"

_ENDPOINTS = ("sports", "top", "offer", "detail")


class PrematchFeed:
    """Snímkový stav predzápasovej ponuky jedného zdroja (instance/tab/generácia).

    ``ingest`` je atomický: poškodená odpoveď vyhodí ``ValueError`` a stav ostane nezmenený.
    Staršia odpoveď pre ten istý pozorovaný scope sa ignoruje. ``invalidate`` označí kurzy za
    stale; obnoví ich len novšia platná kurzová odpoveď a vždy iba pre vlastný scope.
    """

    def __init__(self) -> None:
        self._catalog: dict | None = None
        self._units: dict[tuple, dict] = {}
        self._coverage: dict[tuple, dict] = {}
        self._obs_seq = 0
        self._invalidations: list[tuple[int, str]] = []

    def ingest(self, endpoint: str, body: object, received_at: float, request_path: str = "") -> None:
        if endpoint not in _ENDPOINTS:
            raise ValueError(f"nepodporovaný prematch endpoint: {endpoint!r}")
        at = _number(received_at, "received_at")
        if not isinstance(request_path, str):
            raise ValueError("request_path musí byť reťazec")
        if not isinstance(body, dict):
            raise ValueError(f"telo odpovede endpointu {endpoint} musí byť objekt")
        if endpoint == "sports":
            nodes, edges = _parse_catalogue(body)
            if self._catalog is not None and at < self._catalog["received_at"]:
                return
            self._catalog = {"received_at": at, "nodes": nodes, "edges": edges}
            self._coverage[("sports",)] = {
                "endpoint": "sports", "request_path": request_path, "captured_at": at,
                "scope": {"kind": "sports"}, "page": None, "nodes": len(nodes), "edges": len(edges)}
            return
        if endpoint == "offer":
            key, matches, coverage = _parse_offer(body, at, request_path)
        elif endpoint == "detail":
            key, matches, coverage = _parse_detail(body, at, request_path)
        else:
            key, matches, coverage = _parse_top(body, at, request_path)
        unit = self._units.get(key)
        if unit is not None and at < unit["received_at"]:
            return
        self._obs_seq += 1
        self._units[key] = {"received_at": at, "seq": self._obs_seq, "matches": matches}
        self._coverage[key] = coverage

    def invalidate(self, reason: str) -> None:
        if not isinstance(reason, str) or not reason:
            raise ValueError("dôvod invalidácie musí byť neprázdny reťazec")
        self._invalidations.append((self._obs_seq + 1, reason))

    def snapshot_json(self, now: float) -> dict:
        at = _number(now, "now")
        meta: dict[int, tuple[tuple, dict]] = {}
        markets: dict[tuple[int, int], tuple[tuple, dict, dict]] = {}
        captured_at: float | None = None
        for unit_key, unit in self._units.items():
            if captured_at is None or unit["received_at"] > captured_at:
                captured_at = unit["received_at"]
            rank = (unit["received_at"], unit["seq"])
            for match_id, record in unit["matches"].items():
                if match_id not in meta or rank > meta[match_id][0]:
                    meta[match_id] = (rank, record["meta"])
                for event_id, market in record["markets"].items():
                    key = (match_id, event_id)
                    if key not in markets or rank > markets[key][0]:
                        markets[key] = (rank, market, self._coverage[unit_key])
        reasons = self._stale_reasons()
        if not self._units:
            status, reasons = "WAITING_SNAPSHOT", ["no prematch odds observed"]
        else:
            status = "STALE" if reasons else "SNAPSHOT_ONLY"
        out_matches = []
        for match_id in sorted(meta):
            row = dict(meta[match_id][1])
            rows = []
            for mid, event_id in sorted(key for key in markets if key[0] == match_id):
                _, market, observation = markets[(mid, event_id)]
                rows.append({"event_id": market["event_id"], "name": market["name"], "label": market["label"],
                             "event_group_id": market["event_group_id"],
                             "source": {"endpoint": observation["endpoint"],
                                        "request_path": observation["request_path"],
                                        "scope": copy.deepcopy(observation["scope"]),
                                        "page": observation["page"],
                                        "captured_at": observation["captured_at"]},
                             "selections": [dict(selection) for selection in market["selections"]]})
            row["markets"] = rows
            out_matches.append(row)
        coverage = sorted((copy.deepcopy(entry) for entry in self._coverage.values()), key=_coverage_sort_key)
        return {"status": status, "usable": False, "reasons": reasons, "generated_at": at,
                "captured_at": captured_at, "matches": out_matches, "coverage": coverage}

    def listed_opportunity_ids(self, match_id: int) -> set[int]:
        """Natívne TOP/offer identity vrátane buniek bez ceny; žiadne syntetické kurzy."""
        result: set[int] = set()
        for unit in self._units.values():
            record = unit["matches"].get(match_id)
            if record is not None:
                result.update(record.get("listed_opportunity_ids", ()))
        return result

    def catalog_json(self) -> dict:
        if self._catalog is None:
            return {"captured_at": None, "nodes": [], "edges": []}
        return {"captured_at": self._catalog["received_at"],
                "nodes": copy.deepcopy(self._catalog["nodes"]),
                "edges": copy.deepcopy(self._catalog["edges"])}

    def _stale_reasons(self) -> list[str]:
        return [reason for epoch, reason in self._invalidations
                if any(unit["seq"] < epoch for unit in self._units.values())]

def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} musi byt cislo")
    return float(value)


def _int(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{what} musi byt cele cislo")
    return value


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""

def _append_once(target: list, value: int | None) -> None:
    if value is not None and value not in target:
        target.append(value)


def _coverage_sort_key(entry: dict) -> tuple:
    scope = entry["scope"]
    page = entry["page"]
    return (entry["endpoint"], scope.get("kind", ""), str(scope.get("content_title", "")),
            str(scope.get("selected_tab", "")), -1 if page is None else page)


def _request_detail_id(path: str) -> int | None:
    tail = path.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isascii() and tail.isdigit() else None

def _team(match: dict, key: str) -> tuple[str, str | None] | None:
    items = match.get(key)
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    name = _opt_str(items[0].get("name"))
    native = _opt_int(items[0].get("entityTeamId"))
    return (name.strip(), f"team:{native}" if native is not None and native > 0 else None) if name else None


def _match_meta(match: dict, match_id: int, super_sport_fallback: str | None) -> dict:
    home, away = _team(match, "homeParticipants"), _team(match, "visitingParticipants")
    return {
        "match_id": match_id,
        "name": _text(match.get("nameFull")),
        "competition": _opt_str(match.get("competition")),
        "competition_id": _opt_int(match.get("competitionId")),
        "competition_annual_id": _opt_int(match.get("competitionAnnualId")),
        "super_sport_id": _opt_int(match.get("superSportId")),
        "sport_id": _opt_int(match.get("sportId")),
        "sport": _opt_str(match.get("sport")),
        "super_sport": _opt_str(match.get("superSport")) or super_sport_fallback,
        "date_closed": _opt_str(match.get("dateClosed")),
        "url": _opt_str(match.get("url")),
        "declared_markets": _opt_int(match.get("countEventTables")),
        **({"native_teams": (home, away)} if home or away else {}),
    }


def _offer_absent_cell(opp: object) -> bool:
    """True pre potvrdenú prázdnu bunku v ``oppsTab``.

    Prázdna bunka je buď JSON ``null``, alebo presná nulová výplň natívnej odpovede
    ``{id:0, eventId:0, label:"", odd:1, bettingEnabled:false}``, ktorá nemá trh ani kurz.
    Akákoľvek iná hodnota sa posudzuje bežným spracovaním (napr. chýbajúce celé ``id`` vyhodí).
    """
    if opp is None:
        return True
    if not isinstance(opp, dict):
        return False
    return (_opt_int(opp.get("id")) == 0
            and _opt_int(opp.get("eventId")) == 0
            and opp.get("label") == ""
            and opp.get("odd") == 1 and not isinstance(opp.get("odd"), bool)
            and opp.get("bettingEnabled") is False)


def _offer_selection(opp: dict, at: float) -> dict | None:
    opp_id = _int(opp.get("id"), "oppsTab[].id")
    event_id = _int(opp.get("eventId"), "oppsTab[].eventId")
    odd = opp.get("odd")
    if isinstance(odd, bool) or not isinstance(odd, (int, float)):
        return None
    enabled = opp.get("bettingEnabled")
    return {"opp_id": opp_id, "event_id": event_id, "label": _text(opp.get("label")),
            "name": _text(opp.get("name")), "odd": float(odd),
            "betting_enabled": enabled if isinstance(enabled, bool) else False,
            "available": False, "updated_at": at}

def _parse_catalogue(body: dict) -> tuple:
    data = body.get("data")
    if not isinstance(data, dict):
        raise ValueError("katalog musi mat objekt data")
    nodes = []
    index = {}
    edges = []
    stack = [(data, None)]
    while stack:
        node, parent = stack.pop()
        if not isinstance(node, dict):
            raise ValueError("uzol katalogu musi byt objekt")
        node_type = node.get("type")
        if not isinstance(node_type, str) or not node_type:
            raise ValueError("uzol katalogu musi mat typ")
        node_id = _int(node.get("id"), "id uzla katalogu")
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError("children uzla katalogu musi byt pole")
        key = (node_type, node_id)
        record = index.get(key)
        if record is None:
            extra = {k: copy.deepcopy(v) for k, v in node.items()
                     if k not in ("children", "type", "id", "title", "url")}
            record = {**extra, "type": node_type, "id": node_id,
                      "title": node.get("title") if isinstance(node.get("title"), str) else None,
                      "url": node.get("url") if isinstance(node.get("url"), str) else None,
                      "parents": []}
            index[key] = record
            nodes.append(record)
        if parent is not None:
            reference = {"type": parent[0], "id": parent[1]}
            if reference not in record["parents"]:
                record["parents"].append(reference)
            edges.append({"parent": reference, "child": {"type": node_type, "id": node_id}})
        for child in reversed(children):
            stack.append((child, key))
    return nodes, edges

def _collect_offer_tab(tab: dict, inherited_name: str, parent_view: str, super_sport: str | None,
                       at: float, matches: dict, competition_ids: list,
                       competition_annual_ids: list) -> tuple:
    selections = 0
    match_ids = set()
    stack = [(tab, inherited_name, parent_view)]
    while stack:
        node, inherited, view_fallback = stack.pop()
        name = _text(node.get("name")) or inherited
        view = _text(node.get("matchView")) or view_fallback
        annuals = node.get("offerCompetitionAnnuals", [])
        if not isinstance(annuals, list):
            raise ValueError("offerCompetitionAnnuals musia byt pole")
        for annual in annuals:
            if not isinstance(annual, dict):
                raise ValueError("offerCompetitionAnnuals[] musia byt objekty")
            _append_once(competition_ids, _opt_int(annual.get("competitionId")))
            _append_once(competition_annual_ids, _opt_int(annual.get("id")))
            match_rows = annual.get("matches", [])
            if not isinstance(match_rows, list):
                raise ValueError("matches musia byt pole")
            for match in match_rows:
                if not isinstance(match, dict):
                    raise ValueError("matches[] musia byt objekty")
                match_id = _int(match.get("id"), "id zapasu")
                record = matches.get(match_id)
                if record is None:
                    record = {"meta": _match_meta(match, match_id, super_sport), "markets": {},
                              "listed_opportunity_ids": set()}
                    matches[match_id] = record
                match_ids.add(match_id)
                rows = match.get("oppRows", [])
                if not isinstance(rows, list):
                    raise ValueError("oppRows musi byt pole")
                for row in rows:
                    if not isinstance(row, dict):
                        raise ValueError("oppRows[] musia byt objekty")
                    opps = row.get("oppsTab", [])
                    if not isinstance(opps, list):
                        raise ValueError("oppsTab musi byt pole")
                    for opp in opps:
                        if _offer_absent_cell(opp):
                            continue
                        if not isinstance(opp, dict):
                            raise ValueError("oppsTab[] musia byt objekty")
                        selection = _offer_selection(opp, at)
                        record["listed_opportunity_ids"].add(opp["id"])
                        if selection is None:
                            continue
                        market = record["markets"].get(selection["event_id"])
                        if market is None:
                            market = {"event_id": selection["event_id"], "name": name, "label": None,
                                      "event_group_id": view, "selections": []}
                            record["markets"][selection["event_id"]] = market
                        market["selections"].append(selection)
                        selections += 1
        subs = node.get("subTabs", [])
        if not isinstance(subs, list):
            raise ValueError("subTabs musia byt pole")
        for sub in subs:
            if not isinstance(sub, dict):
                raise ValueError("subTabs[] musia byt objekty")
            stack.append((sub, name, view))
    return selections, match_ids

def _parse_offer(body: dict, at: float, path: str) -> tuple:
    supers = body.get("offerSuperSports")
    if not isinstance(supers, list) or not supers:
        raise ValueError("ponuka musi mat neprazdne offerSuperSports")
    content_title = _text(body.get("contentTitle"))
    selected_tab = None
    views = []
    matches = {}
    tabs_meta = []
    competition_ids = []
    competition_annual_ids = []
    selection_count = 0
    for ss in supers:
        if not isinstance(ss, dict):
            raise ValueError("offerSuperSports[] musia byt objekty")
        ss_ref = ss.get("id")
        ss_id = _opt_int(ss_ref.get("superSportId")) if isinstance(ss_ref, dict) else None
        if ss_id is None:
            raise ValueError("offerSuperSports[].id.superSportId musi byt cele cislo")
        ss_name = _opt_str(ss.get("name"))
        if isinstance(ss.get("selectedTabName"), str):
            selected_tab = ss["selectedTabName"]
        tabs = ss.get("tabs", [])
        if not isinstance(tabs, list):
            raise ValueError("tabs musia byt pole")
        for tab in tabs:
            if not isinstance(tab, dict):
                raise ValueError("tabs[] musia byt objekty")
            view = _text(tab.get("matchView"))
            tab_name = _text(tab.get("name"))
            views.append(view)
            tab_selections, tab_matches = _collect_offer_tab(
                tab, tab_name, view, ss_name, at, matches, competition_ids,
                competition_annual_ids)
            selection_count += tab_selections
            tabs_meta.append({"name": tab_name, "match_view": view, "matches": len(tab_matches),
                              "selections": tab_selections})

    pagination = body.get("pagination")
    if pagination is not None and not isinstance(pagination, dict):
        raise ValueError("pagination musi byt objekt")
    page = pagination.get("page") if isinstance(pagination, dict) else None
    offset = pagination.get("offset") if isinstance(pagination, dict) else None
    if page is None:
        page = 1
    if not isinstance(page, int) or isinstance(page, bool):
        raise ValueError("pagination.page musi byt cele cislo")
    if offset is not None and (not isinstance(offset, int) or isinstance(offset, bool)):
        raise ValueError("pagination.offset musi byt cele cislo")
    scope = {"kind": "offer", "content_title": content_title, "selected_tab": selected_tab,
             "match_views": list(views)}
    key = ("offer", content_title, selected_tab or "", tuple(views), page, offset)
    coverage = {"endpoint": "offer", "request_path": path, "captured_at": at, "scope": scope, "page": page,
                "pagination": copy.deepcopy(pagination), "tabs": tabs_meta, "matches": len(matches),
                "markets": sum(len(record["markets"]) for record in matches.values()),
                "selections": selection_count, "competition_ids": competition_ids,
                "competition_annual_ids": competition_annual_ids}
    return key, matches, coverage

def _parse_detail(body: dict, at: float, path: str) -> tuple:
    match = body.get("match")
    if not isinstance(match, dict):
        raise ValueError("detail musi mat objekt match")
    match_id = _int(match.get("id"), "match.id")
    path_id = _request_detail_id(path)
    if path_id is not None and path_id != match_id:
        raise ValueError("ID zapasu v request_path nezodpoveda telu odpovede")
    tables = match.get("eventTables", [])
    if not isinstance(tables, list):
        raise ValueError("eventTables musia byt pole")
    markets = {}
    selection_count = 0
    for table in tables:
        if not isinstance(table, dict):
            raise ValueError("eventTables[] musia byt objekty")
        table_id = table.get("id")
        event_stat_id = table.get("eventStatId")
        if isinstance(event_stat_id, str) and event_stat_id:
            group_id = event_stat_id
        elif isinstance(table_id, str) and table_id:
            group_id = table_id
        else:
            raise ValueError("tabulka detailu musi mat id alebo eventStatId")
        table_name = _text(table.get("name"))
        boxes = table.get("boxes", [])
        if not isinstance(boxes, list):
            raise ValueError("boxes musia byt pole")
        for box in boxes:
            if not isinstance(box, dict):
                raise ValueError("boxes[] musia byt objekty")
            cells = box.get("cells", [])
            if not isinstance(cells, list):
                raise ValueError("cells musia byt pole")
            for cell in cells:
                if not isinstance(cell, dict):
                    raise ValueError("cells[] musia byt objekty")
                opp_id = _int(cell.get("id"), "cells[].id")
                event_id = _int(cell.get("eventId"), "cells[].eventId")
                odd = cell.get("odd")
                if isinstance(odd, bool) or not isinstance(odd, (int, float)):
                    continue
                active = cell.get("active")
                selection = {"opp_id": opp_id, "event_id": event_id, "label": _text(cell.get("oppNumber")),
                             "name": _text(cell.get("name")), "odd": float(odd),
                             "betting_enabled": active if isinstance(active, bool) else False,
                             "available": False, "updated_at": at}
                market = markets.get(event_id)
                if market is None:
                    market = {"event_id": event_id, "name": table_name, "label": _text(box.get("name")) or None,
                              "event_group_id": group_id, "selections": []}
                    markets[event_id] = market
                market["selections"].append(selection)
                selection_count += 1
    scope = {"kind": "detail", "match_id": match_id}
    record = {"meta": _match_meta(match, match_id, None), "markets": markets}
    coverage = {"endpoint": "detail", "request_path": path, "captured_at": at, "scope": scope, "page": None,
                "tables": len(tables), "matches": 1, "markets": len(markets), "selections": selection_count}
    return ("detail", match_id), {match_id: record}, coverage


def _parse_top(body: dict, at: float, path: str) -> tuple:
    entries = body.get("matches")
    if not isinstance(entries, list):
        raise ValueError("TOP odpoved musi mat pole matches")
    source = body.get("opportunitySelectionSource")
    source_name = _text(source.get("sourceForAll")) if isinstance(source, dict) else ""
    matches = {}
    selection_count = 0
    for match in entries:
        if not isinstance(match, dict):
            raise ValueError("matches[] musia byt objekty")
        match_id = _int(match.get("id"), "id zapasu")
        record = matches.get(match_id)
        if record is None:
            record = {"meta": _match_meta(match, match_id, None), "markets": {},
                      "listed_opportunity_ids": set()}
            matches[match_id] = record
        rows = match.get("oppRows", [])
        if not isinstance(rows, list):
            raise ValueError("oppRows musi byt pole")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("oppRows[] musia byt objekty")
            opps = row.get("oppsTab", [])
            if not isinstance(opps, list):
                raise ValueError("oppsTab musi byt pole")
            for opp in opps:
                if _offer_absent_cell(opp):
                    continue
                if not isinstance(opp, dict):
                    raise ValueError("oppsTab[] musia byt objekty")
                selection = _offer_selection(opp, at)
                record["listed_opportunity_ids"].add(opp["id"])
                if selection is None:
                    continue
                market = record["markets"].get(selection["event_id"])
                if market is None:
                    market = {"event_id": selection["event_id"], "name": "", "label": None,
                              "event_group_id": source_name, "selections": []}
                    record["markets"][selection["event_id"]] = market
                market["selections"].append(selection)
                selection_count += 1
    coverage = {"endpoint": "top", "request_path": path, "captured_at": at,
                "scope": {"kind": "top", "source": source_name}, "page": None,
                "matches": len(matches), "markets": sum(len(r["markets"]) for r in matches.values()),
                "selections": selection_count, "partial": True}
    return ("top",), matches, coverage


__all__ = ["PREMATCH_FIXTURE_DIR", "PrematchFeed"]
