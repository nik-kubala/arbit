"""Offline testy predzápasového (prematch) parsera Tipsportu: python -m surebet.tipsport_feed.tests_prematch

Dáta: očistené snímky REST odpovedí v surebet/tipsport_feed/fixtures/prematch (5. 11. 2026), žiadna sieť.
Testy sú black-box na rozhranie PrematchFeed: ingest / invalidate / snapshot_json / catalog_json.
"""
from __future__ import annotations

import copy
import json

from .prematch import PREMATCH_FIXTURE_DIR, PrematchFeed



def _load(rel: str):
    with (PREMATCH_FIXTURE_DIR / rel).open(encoding="utf-8") as fh:
        return json.load(fh)


def _deep(obj):
    return copy.deepcopy(obj)


def _raises(exc: type[Exception], fn, *args) -> bool:
    try:
        fn(*args)
    except exc:
        return True
    return False


def _match(snap: dict, match_id: int) -> dict:
    hits = [m for m in snap["matches"] if m["match_id"] == match_id]
    assert len(hits) == 1, (match_id, [m["match_id"] for m in snap["matches"]])
    return hits[0]


def _market(match: dict, event_id: int) -> dict:
    hits = [mk for mk in match["markets"] if mk["event_id"] == event_id]
    assert len(hits) == 1, (event_id, [mk["event_id"] for mk in match["markets"]])
    return hits[0]


def _node_in_tree(root: dict, pred) -> dict:
    stack = [root]
    while stack:
        node = stack.pop()
        if pred(node):
            return node
        stack.extend(node.get("children") or [])
    raise AssertionError("uzol sa nenašiel")


def _native_offer_counts(body: dict) -> dict:
    """Nezávislé spočítanie natívnych buniek ponuky priamo zo surového JSON.

    Nevyužíva parser: prechádza `offerSuperSports -> tabs -> offerCompetitionAnnuals ->
    matches -> oppRows -> oppsTab`. ``null`` slot je prázdna bunka, objekt s číselným
    ``id``/``eventId`` a číselným ``odd`` je ocenený výber, iné bunky sú poškodenie.
    """
    match_ids: set[int] = set()
    markets: set[tuple[int, int]] = set()
    counts = {"matches": 0, "markets": 0, "selections": 0, "nulls": 0, "unpriced": 0}

    def walk_tab(tab: dict) -> None:
        for annual in tab.get("offerCompetitionAnnuals", []):
            for match in annual.get("matches", []):
                match_ids.add(match["id"])
                for row in match.get("oppRows", []):
                    for cell in row.get("oppsTab", []):
                        if cell is None:
                            counts["nulls"] += 1
                            continue
                        assert isinstance(cell, dict), cell
                        odd = cell.get("odd")
                        if isinstance(odd, bool) or not isinstance(odd, (int, float)):
                            counts["unpriced"] += 1
                            continue
                        assert isinstance(cell.get("id"), int) and not isinstance(cell.get("id"), bool), cell
                        assert isinstance(cell.get("eventId"), int) and not isinstance(cell.get("eventId"), bool), cell
                        counts["selections"] += 1
                        markets.add((match["id"], cell["eventId"]))
        for sub in tab.get("subTabs", []):
            walk_tab(sub)

    for ss in body["offerSuperSports"]:
        for tab in ss.get("tabs", []):
            walk_tab(tab)
    counts["matches"] = len(match_ids)
    counts["markets"] = len(markets)
    return counts


def _test_catalog_traversal() -> None:
    feed = PrematchFeed()
    assert feed.catalog_json() == {"captured_at": None, "nodes": [], "edges": []}
    feed.ingest("sports", _load("sports_tree_snapshot.json"), 100.0, "/rest/offer/v6/sports")
    cat = feed.catalog_json()
    assert cat["captured_at"] == 100.0
    assert len(cat["nodes"]) == 385 and len(cat["edges"]) == 384
    nodes = {(n["type"], n["id"]): n for n in cat["nodes"]}
    root = nodes[("ROOT", 0)]
    assert root["parents"] == [] and root["title"] is None and root["url"] is None
    ss = nodes[("SUPERSPORT", 20)]
    assert (ss["title"], ss["url"], ss["parents"]) == ("Hádzaná", "/kurzy/hadzana-20", [{"type": "CATEGORY", "id": 1}])
    sport = nodes[("SPORT", -16)]   # podpísané (záporné) id patrí do URL aj do identity
    assert (sport["title"], sport["url"]) == ("Hádzaná - muži", "/kurzy/hadzana/hadzana-muzi--16")
    assert sport["parents"] == [{"type": "SUPERSPORT", "id": 20}]
    assert nodes[("SPORT", -1)]["url"] == "/kurzy/futbal/futbal-muzi--1"
    comp = nodes[("COMPETITION", 9703)]
    assert (comp["title"], comp["url"], comp["superSportId"], comp["competitionAnnualId"]) == (
        "Dánska liga", "/kurzy/hadzana/hadzana-zeny/danska-liga-9703", 20, 268650)
    assert comp["parents"] == [{"type": "SPORT", "id": -17}]
    # ročník (competitionAnnualId) je iné číslo než competitionId — neplieť ich
    assert nodes[("COMPETITION", 6021)]["competitionAnnualId"] == 269072
    assert nodes[("COMPETITION", 6021)]["id"] == 6021
    # rovnaké číslo, iný typ = iná identita
    assert nodes[("SUPERSPORT", 40)]["title"] == "Stolný tenis"
    assert nodes[("COMPETITION", 40)]["title"] == "1. argentínska liga"
    sel = nodes[("SELECTION", 2)]
    assert (sel["title"], sel["url"], sel["parents"]) == ("Môj výber", "/kurzy/moj-vyber", [{"type": "ROOT", "id": 0}])
    assert {"parent": {"type": "CATEGORY", "id": 1}, "child": {"type": "SUPERSPORT", "id": 20}} in cat["edges"]
    assert {"parent": {"type": "SUPERSPORT", "id": 20}, "child": {"type": "SPORT", "id": -16}} in cat["edges"]
    counts: dict[str, int] = {}
    for node in cat["nodes"]:
        counts[node["type"]] = counts.get(node["type"], 0) + 1
    assert counts == {"ROOT": 1, "SELECTION": 1, "CATEGORY": 2, "SUPERSPORT": 25, "SPORT": 55, "COMPETITION": 301}
    cov = feed.snapshot_json(101.0)["coverage"]
    assert len(cov) == 1 and cov[0]["endpoint"] == "sports"
    assert (cov[0]["nodes"], cov[0]["edges"]) == (385, 384)


def _test_catalog_unknown_types_and_repetition() -> None:
    feed = PrematchFeed()
    body = {"data": {"id": 0, "type": "ROOT", "children": [
        {"id": 7, "type": "MEGASPORT", "title": "Nový šport", "url": "/kurzy/novy-sport-7", "customFlag": True,
         "children": [
             {"id": 8, "type": "COMPETITION", "title": None, "url": None, "children": []},
             {"id": 9, "type": "COMPETITION", "title": "Opakovaná", "children": []}]},
        {"id": 7, "type": "MEGASPORT", "title": "Nový šport", "url": "/kurzy/novy-sport-7", "children": [
            {"id": 8, "type": "COMPETITION", "children": []}]}]}}
    feed.ingest("sports", body, 1.0)
    cat = feed.catalog_json()
    nodes = {(n["type"], n["id"]): n for n in cat["nodes"]}
    assert len(cat["nodes"]) == 4
    mega = nodes[("MEGASPORT", 7)]
    assert mega["title"] == "Nový šport" and mega["customFlag"] is True
    assert mega["parents"] == [{"type": "ROOT", "id": 0}]
    comp8 = nodes[("COMPETITION", 8)]
    assert comp8["title"] is None and comp8["url"] is None
    assert comp8["parents"] == [{"type": "MEGASPORT", "id": 7}]
    root_edge = {"parent": {"type": "ROOT", "id": 0}, "child": {"type": "MEGASPORT", "id": 7}}
    comp8_edge = {"parent": {"type": "MEGASPORT", "id": 7}, "child": {"type": "COMPETITION", "id": 8}}
    comp9_edge = {"parent": {"type": "MEGASPORT", "id": 7}, "child": {"type": "COMPETITION", "id": 9}}
    assert cat["edges"].count(root_edge) == 2      # zopakované entity si držia obe hrany
    assert cat["edges"].count(comp8_edge) == 2
    assert cat["edges"].count(comp9_edge) == 1


def _test_catalog_replacement_old_and_malformed() -> None:
    feed = PrematchFeed()
    body = _load("sports_tree_snapshot.json")
    feed.ingest("sports", body, 100.0)
    older = _deep(body)
    older["data"]["children"][0]["title"] = "Staršie"
    feed.ingest("sports", older, 90.0)
    assert feed.catalog_json()["captured_at"] == 100.0
    assert all(n["title"] != "Staršie" for n in feed.catalog_json()["nodes"])
    for bad in ({}, {"data": []}, {"data": {"type": "ROOT", "children": []}},
                {"data": {"id": 0, "children": []}}, {"data": {"id": 0, "type": "ROOT", "children": {}}},
                {"data": {"id": 0, "type": "ROOT", "children": ["nie uzol"]}}):
        assert _raises(ValueError, feed.ingest, "sports", bad, 200.0), bad
    assert feed.catalog_json()["captured_at"] == 100.0
    # katalóg nemá kurzový čas: nesmie posunúť captured_at v snapshot_json
    assert feed.snapshot_json(300.0)["captured_at"] is None


def _test_offer_supersport_scope() -> None:
    feed = PrematchFeed()
    feed.ingest("offer", _load("offers/supersport_20.json"), 10.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(11.0)
    assert set(snap) == {"status", "usable", "reasons", "generated_at", "captured_at", "matches", "coverage"}
    assert (snap["status"], snap["usable"], snap["reasons"]) == ("SNAPSHOT_ONLY", False, [])
    assert (snap["generated_at"], snap["captured_at"]) == (11.0, 10.0)
    assert len(snap["matches"]) == 21
    assert [m["match_id"] for m in snap["matches"]] == sorted(m["match_id"] for m in snap["matches"])
    assert sum(len(mk["selections"]) for m in snap["matches"] for mk in m["markets"]) == 105
    m = _match(snap, 8631709)
    assert m["name"] == "Srbsko - Estónsko"
    assert m["competition"] == "Kvalifikácia ME 2028"
    assert (m["competition_id"], m["competition_annual_id"]) == (136913, 237692)
    assert (m["super_sport_id"], m["super_sport"]) == (20, "Hádzaná")
    assert (m["sport"], m["sport_id"]) == ("Hádzaná - muži", -16)
    assert m["date_closed"] == "2026-11-05T16:30:00.000+01:00"
    assert m["url"] == "/kurzy/zapas/hadzana-srbsko-estonsko/8631709"
    assert [mk["event_id"] for mk in m["markets"]] == [2295118474, 2295118475]
    win = _market(m, 2295118474)
    assert (win["name"], win["label"], win["event_group_id"]) == ("Zápas", None, "WINNER_WHOLE_MATCH")
    # zakázané bunky (bettingEnabled=false, odd 1.0) ostávajú, nič nie je označené ako dostupné
    assert [(s["opp_id"], s["label"], s["name"], s["odd"], s["betting_enabled"], s["available"], s["updated_at"])
            for s in win["selections"]] == [
        (2765493760, "1", "", 1.0, False, False, 10.0),
        (2765493761, "0", "", 25.0, True, False, 10.0),
        (2765493759, "2", "", 22.0, True, False, 10.0)]
    assert all(s["event_id"] == win["event_id"] for s in win["selections"])
    dc = _market(m, 2295118475)
    assert (dc["name"], dc["event_group_id"]) == ("Zápas", "WINNER_WHOLE_MATCH")
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"]) for s in dc["selections"]] == [
        (2765493762, "10", 1.0, False), (2765493764, "02", 18.0, True)]
    cov = snap["coverage"]
    assert len(cov) == 1
    c = cov[0]
    assert (c["endpoint"], c["request_path"], c["captured_at"]) == ("offer", "/rest/offer/v2/offer", 10.0)
    assert c["scope"] == {"kind": "offer", "content_title": "Kurzy na Hádzaná", "selected_tab": "ZÁPAS",
                          "match_views": ["WINNER_WHOLE_MATCH", "WINNER_FIRST_GAME_PART", "DRAW_NO_BET",
                                          "ASIAN_HANDICAP_MOST_BALANCED", "ASIAN_TOTAL_MOST_BALANCED_WHOLE_MATCH"]}
    assert c["page"] == 1
    assert c["pagination"] == {"page": 1, "nextPage": False, "limit": 75, "offset": 0, "prevPage": False}
    assert [t["name"] for t in c["tabs"]] == ["Zápas", "1.polčas", "Stávka bez remízy", "Handicap", "Počet gólov"]
    assert c["tabs"][0] == {"name": "Zápas", "match_view": "WINNER_WHOLE_MATCH", "matches": 21, "selections": 105}
    assert (c["matches"], c["markets"], c["selections"]) == (21, 42, 105)
    assert c["competition_ids"] == [136913, 6021, 9703]
    assert c["competition_annual_ids"] == [237692, 269072, 268650]


def _test_offer_scope_replacement_and_old_ignore() -> None:
    feed = PrematchFeed()
    big = _load("offers/supersport_20.json")
    feed.ingest("offer", big, 10.0)
    assert len(feed.snapshot_json(11.0)["matches"]) == 21
    cut = _deep(big)
    cas = cut["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]
    cas[1]["matches"] = []                # scope ostáva SUPERSPORT 20 (3 súťaže), vyradené zápasy zmiznú
    cas[2]["matches"] = []
    feed.ingest("offer", cut, 20.0)
    snap = feed.snapshot_json(21.0)
    ids = [m["match_id"] for m in snap["matches"]]
    assert ids == [8631709, 8631710, 8631711, 8631712, 8631713, 8631714, 8631715, 8631717]
    cov = snap["coverage"]
    assert len(cov) == 1 and (cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (8, 16, 40)
    assert cov[0]["scope"]["kind"] == "offer" and cov[0]["scope"]["content_title"] == "Kurzy na Hádzaná"
    assert cov[0]["competition_ids"] == [136913, 6021, 9703]
    assert cov[0]["competition_annual_ids"] == [237692, 269072, 268650]
    # staršia odpoveď pre ten istý pozorovaný scope sa ignoruje (nesmie vrátiť vyradené zápasy)
    feed.ingest("offer", big, 15.0)
    snap = feed.snapshot_json(22.0)
    assert len(snap["matches"]) == 8 and snap["captured_at"] == 20.0
    # zmena súťaže v tej istej odpovedi (iné competitionId, nový zápas) nahradí staré zápasy, nie nový scope
    changed = _deep(cut)
    cas2 = changed["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]
    extra = _deep(big["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][1]["matches"][0])
    extra["id"] = 999000004
    cas2[1]["matches"] = [extra]
    cas2[1]["competitionId"] = 999999
    feed.ingest("offer", changed, 25.0)
    snap = feed.snapshot_json(26.0)
    ids = [m["match_id"] for m in snap["matches"]]
    assert 999000004 in ids and 8631709 in ids and len(ids) == 9
    assert len(snap["coverage"]) == 1 and snap["coverage"][0]["competition_ids"] == [136913, 999999, 9703]
    # poškodená (novšia) odpoveď nesmie nič prepísať
    bad = _deep(changed)
    bad["offerSuperSports"][0]["id"] = {"superSportId": "20"}
    assert _raises(ValueError, feed.ingest, "offer", bad, 30.0)
    bad2 = _deep(changed)
    del bad2["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["id"]
    assert _raises(ValueError, feed.ingest, "offer", bad2, 30.0)
    snap = feed.snapshot_json(31.0)
    assert len(snap["matches"]) == 9 and snap["captured_at"] == 25.0


def _test_offer_competition_scopes_and_empty_replacement() -> None:
    feed = PrematchFeed()
    feed.ingest("offer", _load("offers/competition_6021.json"), 10.0, "/rest/offer/v2/offer")
    feed.ingest("offer", _load("offers/competition_9703.json"), 11.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(12.0)
    assert len(snap["matches"]) == 13
    assert sorted(cov["scope"]["content_title"] for cov in snap["coverage"]) == [
        "Kurzy na Hádzaná - Dánska liga", "Kurzy na Hádzaná - Liga majstrov"]
    scopes = {cov["scope"]["content_title"]: cov for cov in snap["coverage"]}
    du = scopes["Kurzy na Hádzaná - Dánska liga"]
    lm = scopes["Kurzy na Hádzaná - Liga majstrov"]
    assert (du["matches"], du["competition_annual_ids"]) == (5, [268650])
    assert (lm["matches"], lm["competition_annual_ids"]) == (8, [269072])
    assert du["scope"]["kind"] == "offer" and du["scope"]["selected_tab"] == "ZÁPAS" and du["page"] == 1
    assert _match(snap, 8424987)["name"] == "Viborg Ž - Esbjerg Ž"
    # staršia odpoveď pre scope 9703 sa ignoruje
    feed.ingest("offer", _load("offers/competition_9703.json"), 10.5)
    snap = feed.snapshot_json(13.0)
    assert len(snap["matches"]) == 13 and snap["captured_at"] == 11.0
    # prázdna (platná) ponuka vyradí všetky zápasy svojho scope
    empty = _deep(_load("offers/competition_9703.json"))
    empty["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"] = []
    feed.ingest("offer", empty, 12.0)
    snap = feed.snapshot_json(13.0)
    assert len(snap["matches"]) == 8
    assert all(m["match_id"] != 8424987 for m in snap["matches"])
    assert len(snap["coverage"]) == 2
    assert snap["captured_at"] == 12.0


def _test_offer_subtabs_and_unpriced_cells() -> None:
    row = {"id": 7001, "nameFull": "A - B", "competition": "Test", "competitionId": 111,
           "competitionAnnualId": 222, "superSportId": 20, "sportId": -16, "sport": "Hádzaná - muži",
           "superSport": "Hádzaná", "dateClosed": "2026-11-06T18:00:00.000+01:00", "url": "/kurzy/zapas/a-b/7001",
           "oppRows": [{"oppsTab": [
               {"id": 501, "eventId": 1001, "label": "-1.5", "type": "A", "odd": 1.9, "bettingEnabled": True},
               {"id": 502, "eventId": 1001, "label": "+1.5", "type": "B", "odd": 1.85, "bettingEnabled": True},
               {"id": 503, "eventId": 1002, "label": "viac", "type": "C", "odd": 2.0, "bettingEnabled": False},
               {"id": 504, "eventId": 1002, "label": "menej", "type": "D", "odd": None, "bettingEnabled": False}]}]}
    sub = {"name": "Handicap -1.5", "matchView": "ASIAN_HANDICAP", "subTabs": [],
           "offerCompetitionAnnuals": [{"id": 222, "competitionId": 111, "name": "Test", "matches": [row]}]}
    tab = {"name": "Handicap", "matchView": "ASIAN_HANDICAP_MOST_BALANCED", "subTabs": [sub],
           "offerCompetitionAnnuals": []}
    body = {"contentTitle": "Syntetická ponuka",
            "offerSuperSports": [{"id": {"superSportId": 20}, "name": "Hádzaná", "selectedTabName": "HANDICAP",
                                  "hiddenTabs": False, "matchesTotalCount": 1, "tabs": [tab]}]}
    feed = PrematchFeed()
    feed.ingest("offer", body, 5.0)
    snap = feed.snapshot_json(6.0)
    m = _match(snap, 7001)
    assert [mk["event_id"] for mk in m["markets"]] == [1001, 1002]
    assert [mk["name"] for mk in m["markets"]] == ["Handicap -1.5", "Handicap -1.5"]
    assert [mk["event_group_id"] for mk in m["markets"]] == ["ASIAN_HANDICAP", "ASIAN_HANDICAP"]
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"]) for s in _market(m, 1001)["selections"]] == [
        (501, "-1.5", 1.9, True), (502, "+1.5", 1.85, True)]
    # bunka bez čísla kurzu sa nepredstiera, zvyšok trhu ostáva a chýbajúci kurz nie je nula
    assert [(s["opp_id"], s["odd"]) for s in _market(m, 1002)["selections"]] == [(503, 2.0)]
    cov = snap["coverage"]
    assert cov[0]["scope"] == {"kind": "offer", "content_title": "Syntetická ponuka", "selected_tab": "HANDICAP",
                               "match_views": ["ASIAN_HANDICAP_MOST_BALANCED"]}
    assert cov[0]["page"] == 1
    assert cov[0]["tabs"] == [{"name": "Handicap", "match_view": "ASIAN_HANDICAP_MOST_BALANCED",
                               "matches": 1, "selections": 3}]
    assert (cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (1, 2, 3)


def _test_offer_pages_reconcile_and_replace() -> None:
    body = _load("offers/supersport_20.json")
    feed = PrematchFeed()
    feed.ingest("offer", body, 10.0, "/rest/offer/v2/offer")
    page2 = _deep(body)
    cas = page2["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]
    extra = _deep(cas[0]["matches"][0])
    extra["id"] = 999000001
    extra["nameFull"] = "Syntetický A - B"
    cas[0]["matches"] = [extra]
    cas[1]["matches"] = []
    cas[2]["matches"] = []
    page2["pagination"] = {"page": 2, "nextPage": False, "limit": 75, "offset": 75, "prevPage": True}
    feed.ingest("offer", page2, 11.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(12.0)
    assert len(snap["matches"]) == 22
    assert _match(snap, 999000001)["name"] == "Syntetický A - B"
    pages = {cov["page"]: cov for cov in snap["coverage"]}
    assert sorted(pages) == [1, 2]
    assert pages[1]["scope"] == pages[2]["scope"]
    assert pages[1]["scope"]["kind"] == "offer" and pages[1]["scope"]["content_title"] == "Kurzy na Hádzaná"
    assert (pages[1]["matches"], pages[2]["matches"]) == (21, 1)
    assert pages[2]["pagination"] == {"page": 2, "nextPage": False, "limit": 75, "offset": 75, "prevPage": True}
    # obnovená stránka nahradí svoje vyradené zápasy, stránka 1 ostáva
    again = _deep(page2)
    again["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["id"] = 999000002
    feed.ingest("offer", again, 12.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(13.0)
    ids = [m["match_id"] for m in snap["matches"]]
    assert 999000002 in ids and 999000001 not in ids and len(ids) == 22
    # staršia odpoveď pre tú istú stránku sa ignoruje
    feed.ingest("offer", page2, 10.5, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(14.0)
    ids = [m["match_id"] for m in snap["matches"]]
    assert 999000002 in ids and 999000001 not in ids and len(ids) == 22
    assert snap["captured_at"] == 12.0


def _test_detail_tables_and_periods() -> None:
    feed = PrematchFeed()
    feed.ingest("detail", _load("match_detail_8424987.json"), 20.0, "/rest/offer/v3/matches/8424987")
    snap = feed.snapshot_json(21.0)
    assert (snap["status"], snap["captured_at"]) == ("SNAPSHOT_ONLY", 20.0)
    assert len(snap["matches"]) == 1
    m = _match(snap, 8424987)
    assert m["name"] == "Viborg Ž - Esbjerg Ž"
    assert (m["competition"], m["competition_id"], m["competition_annual_id"]) == ("Dánska liga", 9703, 268650)
    assert (m["super_sport"], m["super_sport_id"]) == ("Hádzaná", 20)
    assert (m["sport"], m["sport_id"], m["url"]) == ("Hádzaná - ženy", None, None)
    assert m["date_closed"] == "2026-11-05T20:00:00.000+01:00"
    assert sorted(mk["event_id"] for mk in m["markets"]) == [
        2295367308, 2295367309, 2295367310, 2295367311, 2295367312, 2295367313, 2295367314, 2295367315,
        2295367316, 2295367318, 2295367319, 2295367320, 2295367321, 2295756319]
    assert sum(len(mk["selections"]) for mk in m["markets"]) == 40
    w = _market(m, 2295367321)
    assert (w["name"], w["event_group_id"]) == ("Výsledok zápasu", "WINNER_3W-1/1")
    assert [(s["opp_id"], s["name"], s["label"], s["odd"], s["betting_enabled"]) for s in w["selections"]] == [
        (2766116577, "Viborg Ž", "1", 7.1, True),
        (2766116578, "Remíza", "0", 12.3, True),
        (2766116579, "Esbjerg Ž", "2", 1.15, True)]
    assert all(s["event_id"] == 2295367321 and s["available"] is False and s["updated_at"] == 20.0
               for s in w["selections"])
    # rovnaká tabuľka, druhý event (bez remízy) = samostatný trh
    assert _market(m, 2295367314)["name"] == "Výsledok zápasu"
    half = _market(m, 2295367310)
    assert (half["name"], half["event_group_id"]) == ("Výsledok 1. polčasu", "WINNER_3W-1/2")
    assert [s["opp_id"] for s in half["selections"]] == [2766116544, 2766116545, 2766116546]
    # tri boxy jedného eventu sú jeden trh s deviatimi kurzami
    htft = _market(m, 2295367313)
    assert (htft["name"], htft["event_group_id"]) == ("Výsledok 1. polčasu a výsledok zápasu",
                                                         "HALFTIME_VS_FULLTIME-1/1")
    assert len(htft["selections"]) == 9
    assert [s["label"] for s in htft["selections"]] == ["61", "62", "63", "65", "64", "66", "69", "68", "67"]
    total = _market(m, 2295367316)
    assert (total["name"], total["event_group_id"]) == ("Počet gólov v zápase", "ASIAN_TOTAL-1/1")
    assert [(s["name"], s["label"], s["odd"]) for s in total["selections"]] == [
        ("Menej ako 59.5", "90002", 2.06), ("Viac ako 59.5", "90003", 1.68)]
    # línie (59.5/60.5/61.5) sú rôzne eventId v tej istej tabuľke
    assert _market(m, 2295367308)["name"] == total["name"]
    assert _market(m, 2295367312)["label"] == "28 a viac gólov"
    assert _market(m, 2295367318)["label"] == "Viborg Ž"
    assert _market(m, 2295367320)["label"] == "Esbjerg Ž"
    cov = snap["coverage"]
    assert len(cov) == 1
    assert cov[0]["endpoint"] == "detail" and cov[0]["scope"] == {"kind": "detail", "match_id": 8424987}
    assert cov[0]["page"] is None and cov[0]["request_path"] == "/rest/offer/v3/matches/8424987"
    assert (cov[0]["tables"], cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (9, 1, 14, 40)
    # nesúlad ID v request_path a tele je chyba a stav sa nemení
    assert _raises(ValueError, feed.ingest, "detail", _load("match_detail_8424987.json"), 30.0,
                   "/rest/offer/v3/matches/999")
    assert feed.snapshot_json(31.0)["captured_at"] == 20.0


def _test_detail_inactive_and_unpriced_cells() -> None:
    body = _load("match_detail_8424987.json")
    body["match"]["eventTables"][0]["boxes"][0]["cells"][1]["active"] = False
    body["match"]["eventTables"][0]["boxes"][0]["cells"][2]["odd"] = None
    feed = PrematchFeed()
    feed.ingest("detail", body, 3.0)
    m = _match(feed.snapshot_json(4.0), 8424987)
    win = _market(m, 2295367321)
    assert [(s["opp_id"], s["odd"], s["betting_enabled"], s["available"]) for s in win["selections"]] == [
        (2766116577, 7.1, True, False), (2766116578, 12.3, False, False)]
    assert sum(len(mk["selections"]) for mk in m["markets"]) == 39


def _test_offer_and_detail_merge_by_market() -> None:
    offer = _load("offers/competition_9703.json")
    detail = _load("match_detail_8424987.json")
    feed = PrematchFeed()
    feed.ingest("offer", offer, 10.0)
    feed.ingest("detail", detail, 20.0)
    snap = feed.snapshot_json(21.0)
    assert len(snap["matches"]) == 5
    m = _match(snap, 8424987)
    assert len(m["markets"]) == 14
    assert sum(len(mk["selections"]) for mk in m["markets"]) == 40
    # pre prekryté eventId vyhráva novšie pozorovanie (detail)
    assert [s["name"] for s in _market(m, 2295367314)["selections"]] == ["Neprehra Viborg Ž", "Nebude remíza", "Neprehra Esbjerg Ž"]
    # opačné poradie: novšia ponuka vyhrá celý trh, bunky sa nemiešajú
    feed2 = PrematchFeed()
    feed2.ingest("detail", detail, 20.0)
    feed2.ingest("offer", offer, 30.0)
    m2 = _match(feed2.snapshot_json(31.0), 8424987)
    assert len(m2["markets"]) == 14
    dc = _market(m2, 2295367314)
    assert [(s["label"], s["odd"], s["name"], s["updated_at"]) for s in dc["selections"]] == [
        ("10", 4.53, "", 30.0), ("02", 1.06, "", 30.0)]
    assert all(s["updated_at"] == 30.0 for s in _market(m2, 2295367321)["selections"])
    assert all(s["updated_at"] == 20.0 for s in _market(m2, 2295367310)["selections"])
    assert sum(len(mk["selections"]) for mk in m2["markets"]) == 39


def _test_top_matches_partial_quotes() -> None:
    feed = PrematchFeed()
    feed.ingest("top", _load("top_matches_context.json"), 10.0, "/rest/offer/v1/matches/top")
    snap = feed.snapshot_json(11.0)
    # TOP je pozorovaná (čiastočná) ponuka: kurzy sa zobrazujú s vlastným časom, nič sa nedopĺňa
    assert (snap["status"], snap["captured_at"]) == ("SNAPSHOT_ONLY", 10.0)
    assert len(snap["matches"]) == 29
    assert sum(len(mk["selections"]) for m in snap["matches"] for mk in m["markets"]) == 139
    m = _match(snap, 8485649)
    assert (m["name"], m["competition"], m["competition_id"], m["competition_annual_id"]) == (
        "AC Milan - Ferencvárosi", "Európska liga", 3210, 265713)
    assert (m["super_sport"], m["super_sport_id"], m["sport"], m["sport_id"]) == ("Futbal", 16, "Futbal - muži", -1)
    win = _market(m, 2290468798)
    assert (win["name"], win["label"], win["event_group_id"]) == ("", None, "TOP_MATCHES")
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"], s["available"], s["updated_at"])
            for s in win["selections"]] == [
        (2753812723, "1", 1.32, True, False, 10.0), (2753812724, "0", 5.42, True, False, 10.0),
        (2753812725, "2", 9.47, True, False, 10.0)]
    cov = snap["coverage"]
    assert len(cov) == 1 and cov[0]["endpoint"] == "top"
    assert cov[0]["scope"] == {"kind": "top", "source": "TOP_MATCHES"} and cov[0]["page"] is None
    assert cov[0]["partial"] is True and cov[0]["request_path"] == "/rest/offer/v1/matches/top"
    assert (cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (29, 56, 139)
    # staršia snímka TOP sa ignoruje
    feed.ingest("top", _load("top_matches_context.json"), 9.0)
    assert feed.snapshot_json(12.0)["captured_at"] == 10.0
    # invalidácia + novšie TOP obnoví len vlastný scope
    feed.invalidate("reload")
    assert feed.snapshot_json(12.5)["status"] == "STALE"
    feed.ingest("top", _load("top_matches_context.json"), 11.0)
    snap = feed.snapshot_json(12.0)
    assert (snap["status"], snap["reasons"], snap["captured_at"]) == ("SNAPSHOT_ONLY", [], 11.0)
    assert _market(_match(snap, 8485649), 2290468798)["selections"][0]["updated_at"] == 11.0
    assert _raises(ValueError, feed.ingest, "top", {"matches": {}}, 13.0)
    feed.ingest("top", {"matches": []}, 14.0)
    assert feed.snapshot_json(15.0)["coverage"][0]["matches"] == 0
    # TOP nesmie obnoviť cudzí (ponukový) scope
    other = PrematchFeed()
    other.ingest("offer", _load("offers/competition_9703.json"), 10.0)
    other.ingest("top", _load("top_matches_context.json"), 11.0)
    other.invalidate("navigation")
    other.ingest("top", _load("top_matches_context.json"), 12.0)
    assert other.snapshot_json(13.0)["status"] == "STALE"


def _test_status_invalidate_and_recovery() -> None:
    feed = PrematchFeed()
    snap = feed.snapshot_json(1.0)
    assert (snap["status"], snap["usable"], snap["reasons"], snap["captured_at"]) == (
        "WAITING_SNAPSHOT", False, ["no prematch odds observed"], None)
    assert snap["matches"] == [] and snap["coverage"] == []
    offers = _load("offers/competition_9703.json")
    feed.ingest("offer", offers, 10.0)
    feed.invalidate("reload")
    snap = feed.snapshot_json(11.0)
    assert (snap["status"], snap["usable"], snap["reasons"]) == ("STALE", False, ["reload"])
    assert snap["captured_at"] == 10.0 and len(snap["matches"]) == 5
    # katalóg po invalidácii nesmie obnoviť kurzy ani ich čas
    feed.ingest("sports", _load("sports_tree_snapshot.json"), 99.0, "/rest/offer/v6/sports")
    snap = feed.snapshot_json(100.0)
    assert (snap["status"], snap["reasons"], snap["captured_at"]) == ("STALE", ["reload"], 10.0)
    assert feed.catalog_json()["captured_at"] == 99.0
    # staršia odpoveď pre rovnaký scope je ignorovaná aj v stale stave
    feed.ingest("offer", offers, 5.0)
    assert feed.snapshot_json(101.0)["captured_at"] == 10.0
    # nová validná ponuka obnoví svoj scope
    feed.ingest("offer", offers, 11.0)
    snap = feed.snapshot_json(12.0)
    assert (snap["status"], snap["reasons"], snap["captured_at"]) == ("SNAPSHOT_ONLY", [], 11.0)
    assert snap["matches"][0]["markets"][0]["selections"][0]["updated_at"] == 11.0
    # obnovuje sa len vlastný scope: kým je iný scope stale, feed je STALE
    feed.ingest("offer", _load("offers/supersport_20.json"), 20.0)
    feed.invalidate("navigation")
    feed.ingest("offer", offers, 21.0)
    snap = feed.snapshot_json(22.0)
    assert (snap["status"], snap["reasons"]) == ("STALE", ["navigation"])
    feed.ingest("offer", _load("offers/supersport_20.json"), 22.0)
    snap = feed.snapshot_json(23.0)
    assert (snap["status"], snap["reasons"]) == ("SNAPSHOT_ONLY", [])
    # invalidácia bez kurzov nemá čo obnoviť
    empty = PrematchFeed()
    empty.invalidate("nothing")
    assert empty.snapshot_json(1.0)["status"] == "WAITING_SNAPSHOT"


def _test_endpoint_resolution_and_malformed_shapes() -> None:
    offer = _load("offers/competition_9703.json")
    feed = PrematchFeed()
    for endpoint in ("prematch-stats", "community-stats", "unknown-offer-kind"):
        assert _raises(ValueError, feed.ingest, endpoint, {"matches": []}, 1.0), endpoint
    assert _raises(ValueError, feed.ingest, None, {}, 1.0)
    assert _raises(ValueError, feed.ingest, "offer", [], 1.0)
    assert _raises(ValueError, feed.ingest, "offer", {}, 1.0)
    assert _raises(ValueError, feed.ingest, "offer", {"offerSuperSports": []}, 1.0)
    assert _raises(ValueError, feed.ingest, "offer", {"offerSuperSports": [{"id": {"superSportId": "20"}}]}, 1.0)
    assert _raises(ValueError, feed.ingest, "detail", {"match": {}}, 1.0)
    assert _raises(ValueError, feed.ingest, "sports", {"data": {"id": 0, "type": "ROOT", "children": [{"id": 1}]}}, 1.0)
    assert _raises(ValueError, feed.ingest, "offer", offer, "10.0")
    assert _raises(ValueError, feed.ingest, "offer", offer, 10.0, 5)


def _test_state_does_not_alias_input_or_output() -> None:
    offer = _load("offers/supersport_20.json")
    feed = PrematchFeed()
    feed.ingest("offer", offer, 1.0, "/rest/offer/v2/offer")
    before = feed.snapshot_json(2.0)
    offer["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["nameFull"] = "ZMENA"
    offer["offerSuperSports"][0]["name"] = "ZMENA"
    assert feed.snapshot_json(2.0) == before
    out = feed.snapshot_json(2.0)
    out["matches"][0]["markets"][0]["selections"][0]["odd"] = 999.0
    out["matches"].clear()
    out["status"] = "ZMENA"
    assert feed.snapshot_json(2.0) == before
    tree = _load("sports_tree_snapshot.json")
    feed2 = PrematchFeed()
    feed2.ingest("sports", tree, 3.0)
    cat_before = feed2.catalog_json()
    tree["data"]["children"][0]["title"] = "ZMENA"
    _node_in_tree(tree["data"], lambda n: n.get("type") == "SUPERSPORT" and n.get("id") == 20)["offerIcon"]["code"] = "ZMENA"
    assert feed2.catalog_json() == cat_before
    cat_out = feed2.catalog_json()
    cat_out["nodes"][0]["parents"].append({"type": "X", "id": 1})
    cat_out["edges"].clear()
    assert feed2.catalog_json() == cat_before


def _test_malformed_rows_preserve_observed_odds() -> None:
    for endpoint, filename in (("offer", "offers/supersport_20.json"), ("top", "top_matches_context.json")):
        body = _load(filename)
        feed = PrematchFeed()
        feed.ingest(endpoint, body, 10.0)
        before = feed.snapshot_json(100.0)
        malformed = copy.deepcopy(body)
        if endpoint == "offer":
            match = malformed["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
        else:
            match = malformed["matches"][0]
        match["oppRows"] = {}
        assert _raises(ValueError, feed.ingest, endpoint, malformed, 11.0)
        assert feed.snapshot_json(100.0) == before


def _test_top_and_offer_origins_follow_winning_quotes() -> None:
    offer = _load("offers/competition_9703.json")
    native_match = next(match for annual in offer["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]
                        for match in annual["matches"] if match["id"] == 8424987)
    top = {"matches": [_deep(native_match)], "opportunitySelectionSource": {"sourceForAll": "TOP_MATCHES"}}
    top["matches"][0]["oppRows"][0]["oppsTab"][0]["odd"] = 8.0
    feed = PrematchFeed()
    feed.ingest("top", top, 10.0, "/rest/offer/v1/matches/top")
    feed.ingest("offer", offer, 20.0, "/rest/offer/v2/offer")
    market = _market(_match(feed.snapshot_json(21.0), 8424987), 2295367321)
    assert market["selections"][0]["odd"] == 7.1
    assert (market["source"]["endpoint"], market["source"]["captured_at"]) == ("offer", 20.0)
    assert market["source"]["scope"]["content_title"] == "Kurzy na Hádzaná - Dánska liga"

    # Novší TOP smie nahradiť cenu, ale musí sa zmeniť aj jej pôvod; nie pôvod celého zápasu.
    feed.ingest("top", top, 30.0, "/rest/offer/v1/matches/top")
    snapshot = feed.snapshot_json(31.0)
    market = _market(_match(snapshot, 8424987), 2295367321)
    assert market["selections"][0]["odd"] == 8.0
    assert (market["source"]["endpoint"], market["source"]["captured_at"]) == ("top", 30.0)
    assert market["source"]["request_path"] == "/rest/offer/v1/matches/top"
    other = next(match for match in snapshot["matches"] if match["match_id"] != 8424987)
    assert all(m["source"]["endpoint"] == "offer" and m["source"]["captured_at"] == 20.0
               for m in other["markets"])

    # Dobehnutá staršia ponuka nesmie preznačiť pôvod novšej TOP ceny.
    feed.ingest("offer", offer, 19.0, "/rest/offer/v2/offer")
    again = _market(_match(feed.snapshot_json(32.0), 8424987), 2295367321)
    assert again["selections"][0]["odd"] == 8.0
    assert (again["source"]["endpoint"], again["source"]["captured_at"]) == ("top", 30.0)
    market["source"]["scope"]["source"] = "ZMENA"
    assert _market(_match(feed.snapshot_json(33.0), 8424987), 2295367321)["source"]["scope"]["source"] == "TOP_MATCHES"


def _test_offer_real_floorball_tabs_and_inactive_cells() -> None:
    # Reálna snímka florbalovej ponuky (5. 11. 2026): 8 zápasov, 5 tabov (4 prázdne)
    # a jedna natívne vypnutá bunka, ktorá musí ostať v snímke.
    body = _load("offers/florbal_14.json")
    feed = PrematchFeed()
    feed.ingest("offer", body, 10.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(11.0)
    native = _native_offer_counts(body)
    assert native == {"matches": 8, "markets": 16, "selections": 40, "nulls": 0, "unpriced": 0}
    assert (snap["status"], snap["usable"], snap["reasons"]) == ("SNAPSHOT_ONLY", False, [])
    assert snap["captured_at"] == 10.0
    assert len(snap["matches"]) == 8
    assert sum(len(m["markets"]) for m in snap["matches"]) == 16
    assert sum(len(mk["selections"]) for m in snap["matches"] for mk in m["markets"]) == 40
    m = _match(snap, 8658173)
    assert (m["name"], m["competition"], m["competition_id"], m["competition_annual_id"]) == (
        "Pixbo - Mullsjo", "Švédska liga", 26287, 268666)
    assert (m["super_sport"], m["super_sport_id"], m["sport"], m["sport_id"]) == (
        "Florbal", 14, "Florbal - muži", 851)
    assert m["url"] == "/kurzy/zapas/florbal-pixbo-mullsjo/8658173"
    assert [mk["event_id"] for mk in m["markets"]] == [2296313319, 2296313320]
    assert [(mk["name"], mk["event_group_id"]) for mk in m["markets"]] == [
        ("Zápas", "WINNER_WHOLE_MATCH"), ("Zápas", "WINNER_WHOLE_MATCH")]
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"], s["available"]) for s in _market(m, 2296313319)["selections"]] == [
        (2768495333, "1", 2.1, True, False),
        (2768495331, "0", 5.0, True, False),
        (2768495332, "2", 2.43, True, False)]
    assert [(s["opp_id"], s["label"], s["odd"]) for s in _market(m, 2296313320)["selections"]] == [
        (2768495334, "10", 1.48), (2768495336, "02", 1.64)]
    # natívne vypnutá bunka (bettingEnabled=false, odd 1.0) ostáva, nič sa neoznačí ako dostupné
    inactive = _market(_match(snap, 8658178), 2296315261)["selections"]
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"], s["available"]) for s in inactive] == [
        (2768500364, "10", 7.29, True, False), (2768500363, "02", 1.0, False, False)]
    cov = snap["coverage"]
    assert len(cov) == 1
    assert cov[0]["scope"] == {"kind": "offer", "content_title": "Kurzy na Florbal", "selected_tab": "ZÁPAS",
                               "match_views": ["WINNER_WHOLE_MATCH", "WINNER_FIRST_GAME_PART",
                                               "ASIAN_HANDICAP_MOST_BALANCED", "WINNER_FINAL_DECISION",
                                               "ASIAN_TOTAL_MOST_BALANCED_WHOLE_MATCH"]}
    assert [t["name"] for t in cov[0]["tabs"]] == [
        "Zápas", "1.tretina", "Handicap", "Víťaz do rozhodnutia", "Počet gólov"]
    assert [(t["match_view"], t["matches"], t["selections"]) for t in cov[0]["tabs"]] == [
        ("WINNER_WHOLE_MATCH", 8, 40), ("WINNER_FIRST_GAME_PART", 0, 0),
        ("ASIAN_HANDICAP_MOST_BALANCED", 0, 0), ("WINNER_FINAL_DECISION", 0, 0),
        ("ASIAN_TOTAL_MOST_BALANCED_WHOLE_MATCH", 0, 0)]
    assert (cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (8, 16, 40)
    assert cov[0]["competition_ids"] == [26287, 32168]
    assert cov[0]["competition_annual_ids"] == [268666, 268664]
    assert cov[0]["request_path"] == "/rest/offer/v2/offer"


def _test_offer_real_native_null_placeholders() -> None:
    # Reálna snímka ešportov: oppsTab má pevných 5 slotov a chýbajúce bunky sú JSON null.
    # Parser ich nesmie brať ako poškodenie ani predstierať kurz; bez opravy ingest vyhodí
    # ValueError a zdroj sa zahodí.
    body = _load("offers/esporty_188.json")
    feed = PrematchFeed()
    feed.ingest("offer", body, 10.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(11.0)
    assert _native_offer_counts(body)["nulls"] == 153
    assert (snap["status"], snap["usable"], snap["reasons"]) == ("SNAPSHOT_ONLY", False, [])
    assert snap["captured_at"] == 10.0
    # null sloty sa nepredstierajú ako bunky, ale zápasy ostávajú pozorované
    assert len(snap["matches"]) == 54
    m = _match(snap, 8736755)
    assert (m["name"], m["competition"], m["competition_id"], m["competition_annual_id"]) == (
        "PariVision - Natus Vincere", "IEM Beijing", 85227, 271749)
    assert (m["super_sport"], m["super_sport_id"], m["sport"], m["sport_id"]) == (
        "Ešporty", 188, "Counter Strike", 3271)
    assert m["url"] == "/kurzy/zapas/esporty-parivision-natus-vincere/8736755"
    assert [mk["event_id"] for mk in m["markets"]] == [2295881119]
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"], s["available"]) for s in _market(m, 2295881119)["selections"]] == [
        (2767416669, "1", 3.34, True, False), (2767416670, "2", 1.31, True, False)]
    # natívny outright trh (víťaz podujatia) si drží názvy tímov ako labely
    outright = _match(snap, 8709671)
    assert outright["name"] == "IEM Beijing - celkovo"
    assert [(s["label"], s["odd"]) for s in _market(outright, 2292753855)["selections"]] == [
        ("MOUZ", 2.1), ("Natus Vincere", 4.4)]
    # zápasy bez kurzov ostávajú ako pozorované zápasy s prázdnymi trhmi
    for empty_id in (8736387, 8736782):
        assert _match(snap, empty_id)["markets"] == []
    cov = snap["coverage"]
    assert len(cov) == 1
    assert cov[0]["scope"] == {"kind": "offer", "content_title": "Kurzy na Ešporty", "selected_tab": "ZÁPAS",
                               "match_views": ["WINNER_WHOLE_MATCH"]}
    assert cov[0]["request_path"] == "/rest/offer/v2/offer"
    assert cov[0]["tabs"][0]["matches"] == 54
    assert cov[0]["matches"] == 54


def _test_offer_zero_id_padding_is_absent_cell() -> None:
    # Potvrdená výplň natívnej odpovede: tri presne nulové bunky
    # {id:0, eventId:0, label:"", odd:1, bettingEnabled:false} medzi skutočnými výbermi
    # s kladným id. Nulová identita nie je trh ani kurz (event 0 by vytvoril falošný trh),
    # ale skutočné vypnuté výbery s kladným id a odd 1.0 ostávajú.
    body = _load("offers/esporty_188.json")
    raw = _native_offer_counts(body)
    assert raw == {"matches": 54, "markets": 53, "selections": 107, "nulls": 153, "unpriced": 0}
    feed = PrematchFeed()
    feed.ingest("offer", body, 10.0, "/rest/offer/v2/offer")
    snap = feed.snapshot_json(11.0)
    genuine = 104
    padding = 3
    assert genuine + padding + raw["nulls"] == 52 * 5   # pevných 5 slotov v každom z 52 riadkov
    assert len(snap["matches"]) == 54
    assert sum(len(m["markets"]) for m in snap["matches"]) == 52
    assert sum(len(mk["selections"]) for m in snap["matches"] for mk in m["markets"]) == genuine
    assert all(s["opp_id"] != 0 and s["event_id"] != 0
               for m in snap["matches"] for mk in m["markets"] for s in mk["selections"])
    # Gremio: bez falošného trhu event_id 0, ale oba skutočné vypnuté výbery s odd 1.0 ostávajú
    gremio = _match(snap, 8739033)
    assert [mk["event_id"] for mk in gremio["markets"]] == [2296176190]
    assert [(s["opp_id"], s["label"], s["odd"], s["betting_enabled"], s["available"])
            for s in _market(gremio, 2296176190)["selections"]] == [
        (2768142997, "1", 1.0, False, False), (2768142998, "2", 1.0, False, False)]
    cov = snap["coverage"]
    assert (cov[0]["matches"], cov[0]["markets"], cov[0]["selections"]) == (54, 52, genuine)
    assert cov[0]["tabs"] == [{"name": "Zápas", "match_view": "WINNER_WHOLE_MATCH",
                               "matches": 54, "selections": genuine}]

    # Synteticky: presná nulová výplň je prázdna bunka, iná nulová bunka sa nezahadzuje potichu
    def body_with(cells: list) -> dict:
        row = {"id": 1, "nameFull": "A - B", "competitionId": 1, "competitionAnnualId": 2,
               "superSportId": 20, "superSport": "Hádzaná", "sportId": -16, "sport": "Hádzaná - muži",
               "oppRows": [{"oppsTab": cells}]}
        tab = {"name": "Zápas", "matchView": "WINNER_WHOLE_MATCH", "subTabs": [],
               "offerCompetitionAnnuals": [{"id": 2, "competitionId": 1, "matches": [row]}]}
        return {"contentTitle": "Syntetická", "offerSuperSports": [
            {"id": {"superSportId": 20}, "name": "Hádzaná", "selectedTabName": "ZÁPAS", "tabs": [tab]}]}

    padding = {"id": 0, "eventId": 0, "label": "", "odd": 1, "bettingEnabled": False}
    disabled_real = {"id": 601, "eventId": 2001, "label": "1", "odd": 1.0, "bettingEnabled": False}
    syn = PrematchFeed()
    syn.ingest("offer", body_with([padding, disabled_real, padding, None]), 1.0)
    syn_snap = syn.snapshot_json(2.0)
    assert [mk["event_id"] for mk in _match(syn_snap, 1)["markets"]] == [2001]
    assert [(s["opp_id"], s["odd"], s["betting_enabled"]) for s in _market(_match(syn_snap, 1), 2001)["selections"]] == [
        (601, 1.0, False)]
    # nulová bunka, ktorá nie je presná výplň, sa nezahadzuje potichu
    near_miss = {"id": 0, "eventId": 0, "label": "1", "odd": 1, "bettingEnabled": False}
    near_feed = PrematchFeed()
    near_feed.ingest("offer", body_with([near_miss]), 1.0)
    near_snap = near_feed.snapshot_json(2.0)
    assert [(s["opp_id"], s["label"]) for s in _market(_match(near_snap, 1), 0)["selections"]] == [(0, "1")]


def _test_offer_null_placeholder_is_not_malformed_cell() -> None:
    # Synteticky: null slot je prázdna bunka, iná neobjektová bunka je poškodenie.
    cell_a = {"id": 501, "eventId": 1001, "label": "1", "odd": 1.9, "bettingEnabled": True}
    cell_b = {"id": 502, "eventId": 1001, "label": "2", "odd": 2.1, "bettingEnabled": True}

    def body_with(cells: list) -> dict:
        row = {"id": 1, "nameFull": "A - B", "competition": "Test", "competitionId": 1,
               "competitionAnnualId": 2, "superSportId": 20, "superSport": "Hádzaná",
               "sportId": -16, "sport": "Hádzaná - muži", "oppRows": [{"oppsTab": cells}]}
        tab = {"name": "Zápas", "matchView": "WINNER_WHOLE_MATCH", "subTabs": [],
               "offerCompetitionAnnuals": [{"id": 2, "competitionId": 1, "name": "Test", "matches": [row]}]}
        return {"contentTitle": "Syntetická ponuka", "offerSuperSports": [
            {"id": {"superSportId": 20}, "name": "Hádzaná", "selectedTabName": "ZÁPAS", "tabs": [tab]}]}

    feed = PrematchFeed()
    feed.ingest("offer", body_with([cell_a, None, cell_b]), 10.0)
    snap = feed.snapshot_json(11.0)
    assert [(s["opp_id"], s["label"], s["odd"]) for s in _market(_match(snap, 1), 1001)["selections"]] == [
        (501, "1", 1.9), (502, "2", 2.1)]
    assert feed.snapshot_json(11.0)["coverage"][0]["selections"] == 2
    before = feed.snapshot_json(100.0)
    for bad_cell in ("nie bunka", 5, ["bunka"], {"id": None, "eventId": 1001, "odd": 1.9},
                     {"id": 501, "eventId": "1001", "odd": 1.9}, {"id": True, "eventId": 1001, "odd": 1.9},
                     {"id": 0.0, "eventId": 0, "label": "", "odd": 1, "bettingEnabled": False},
                     {"id": 0, "eventId": 0.0, "label": "", "odd": 1, "bettingEnabled": False}):
        malformed = body_with([cell_a, bad_cell, cell_b])
        assert _raises(ValueError, feed.ingest, "offer", malformed, 11.0), bad_cell
        assert feed.snapshot_json(100.0) == before
    # TOP parsuje tie isté oppsTab bunky: null aj nulová výplň sú prázdne, iná bunka je poškodenie
    top_body = {"matches": [{"id": 9, "nameFull": "A - B", "oppRows": [{"oppsTab": [
        cell_a, None, {"id": 0, "eventId": 0, "label": "", "odd": 1, "bettingEnabled": False}]}]}],
        "opportunitySelectionSource": {"sourceForAll": "TOP_MATCHES"}}
    top_feed = PrematchFeed()
    top_feed.ingest("top", top_body, 1.0, "/rest/offer/v1/matches/top")
    top_snap = top_feed.snapshot_json(2.0)
    assert [(s["opp_id"], s["odd"]) for s in _market(_match(top_snap, 9), 1001)["selections"]] == [(501, 1.9)]
    top_bad = _deep(top_body)
    top_bad["matches"][0]["oppRows"][0]["oppsTab"][1] = "poškodená bunka"
    assert _raises(ValueError, top_feed.ingest, "top", top_bad, 2.0)
    # skutočná snímka: poškodená bunka vedľa null slotov musí odmietnuť celú odpoveď
    real = _load("offers/esporty_188.json")
    real_feed = PrematchFeed()
    real_feed.ingest("offer", real, 10.0)
    good = real_feed.snapshot_json(11.0)
    broken = _deep(real)
    cells = broken["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["oppRows"][0]["oppsTab"]
    assert cells[1] is None
    cells[1] = "poškodená bunka"
    assert _raises(ValueError, real_feed.ingest, "offer", broken, 12.0)
    assert real_feed.snapshot_json(11.0) == good


def run() -> None:
    _test_catalog_traversal()
    _test_catalog_unknown_types_and_repetition()
    _test_catalog_replacement_old_and_malformed()
    _test_offer_supersport_scope()
    _test_offer_scope_replacement_and_old_ignore()
    _test_offer_competition_scopes_and_empty_replacement()
    _test_offer_subtabs_and_unpriced_cells()
    _test_offer_pages_reconcile_and_replace()
    _test_detail_tables_and_periods()
    _test_detail_inactive_and_unpriced_cells()
    _test_offer_and_detail_merge_by_market()
    _test_top_matches_partial_quotes()
    _test_status_invalidate_and_recovery()
    _test_endpoint_resolution_and_malformed_shapes()
    _test_state_does_not_alias_input_or_output()
    _test_malformed_rows_preserve_observed_odds()
    _test_offer_real_floorball_tabs_and_inactive_cells()
    _test_offer_real_native_null_placeholders()
    _test_offer_zero_id_padding_is_absent_cell()
    _test_offer_null_placeholder_is_not_malformed_cell()
    _test_top_and_offer_origins_follow_winning_quotes()
    print("Tipsport prematch parser: testy prešli ✅")


if __name__ == "__main__":
    run()
