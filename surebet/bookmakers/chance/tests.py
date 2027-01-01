"""Testy adaptéra Chance – offline nad zaznamenanými odpoveďami vo `fixtures/`.

Spúšťa ich `python -m surebet.tests` (registry nájde tests.py aj tests_*.py) a samostatne
`python -m surebet.bookmakers.chance.tests`. Štýl repozitára: obyčajné `assert`, žiadna sieť,
žiadne tajné údaje, injektovaný čas. Záznamy sú skutočné odpovede chance.sk z 25. 12. 2026
(VERIFICATION.md); arb testy čítajú reálne hodiny, preto si start posúvajú do budúcnosti.
"""
from __future__ import annotations

import copy
import functools
import gzip
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ...ingestion import bridge, testkit, wire
from ...ingestion.contract import Fixture, bad_markets
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import CaptureSource, MAX_AGE, SOURCE

FIX = Path(__file__).parent / "fixtures"
AT = 1_766_950_000.0          # pevný čas testov zodpovedajúci capture (25. 12. 2026); nie time.time()
LIST_PATH = "/rest/offer/v2/offer?limit=3000"
DETAIL_PATH = "/rest/offer/v3/matches/8834443?fromResults=false"
DETAIL_PATH_45 = "/rest/offer/v3/matches/8834445?fromResults=false"


@functools.lru_cache(maxsize=None)
def _load(name: str):
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def load(name: str):
    return copy.deepcopy(_load(name))


@functools.lru_cache(maxsize=1)
def _recorded_cached() -> tuple[tuple[str, tuple[Fixture, ...]], ...]:
    return (
        ("overview-prematch", tuple(mapping.overview(load("overview-prematch"), AT, MAX_AGE))),
        ("detail-8834443", (mapping.detail(load("detail-8834443"), AT, MAX_AGE),)),
        ("detail-8834445", (mapping.detail(load("detail-8834445"), AT, MAX_AGE),)),
    )


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre každý záznam – vstup `evidence` do COVERAGE.md."""
    return [(label, list(fixtures)) for label, fixtures in _recorded_cached()]


def _item(url_path: str, data, host: str = "www.chance.sk", at: float = AT, via=None,
          started_at: float | None = None, body=None) -> dict:
    item = {"url": "https://www.chance.sk" + url_path, "host": host, "body": body,
            "data": data, "captured_at": at, "via": via}
    if started_at is not None:
        item["started_at"] = started_at
    return item


def _raw_cells(data: dict) -> int:
    """Počet buniek v surovom detaile (kontrola, že mapovanie nič nestratilo)."""
    return sum(len(b.get("cells") or []) for t in data["match"]["eventTables"]
               for b in (t.get("boxes") or []))


def _walk_matches(raw: dict):
    """Všetky výskyty zápasov v surovom zozname (cez záložky aj podzáložky; rovnaký zápas sa
    môže vyskytnúť viackrát – mapovanie ich deduplikuje)."""
    for ss in raw.get("offerSuperSports") or []:
        for t in ss.get("tabs") or []:
            for node in [t] + (t.get("subTabs") or []):
                for ca in node.get("offerCompetitionAnnuals") or []:
                    for m in ca.get("matches") or []:
                        yield m


def _overview_one():
    match = copy.deepcopy(next(m for m in _walk_matches(_load("overview-prematch")) if m["id"] == 8834443))
    tab = {"offerCompetitionAnnuals": [{"matches": [match]}]}
    return {"offerSuperSports": [{"id": 23, "tabs": [tab]}]}, match


def _source_with(detail: dict, at: float, clock=None) -> CaptureSource:
    src = CaptureSource(clock=clock or (lambda: at))
    assert src.accept(_item(DETAIL_PATH, detail, at=at)) is None
    return src


def _export(src: CaptureSource, now: float):
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    return bridge.export(store, INFO.bookmaker, False, now)


# ------------------------------------------------------------------------------------------ mapovanie

def test_recorded_counts_match_raw():
    """Počty zápasov/trhov/výberov sedia na surové záznamy – mapovanie nič nestratilo."""
    rows = dict(recorded())
    over = rows["overview-prematch"]
    raw_over = _load("overview-prematch")
    n_raw = sum(len(ca.get("matches") or [])
                for ss in raw_over["offerSuperSports"] for t in ss.get("tabs") or []
                for node in [t] + (t.get("subTabs") or [])
                for ca in node.get("offerCompetitionAnnuals") or [])
    assert len(over) == 1043, len(over)          # unikátne ID zápasov (nraw >= 1043 – záložky sa deduplikujú)
    assert n_raw >= len(over)
    for name, path in (("detail-8834443", DETAIL_PATH), ("detail-8834445", DETAIL_PATH_45)):
        fx = rows[name][0]
        raw = _load(name)
        assert sum(len(m.selections) for m in fx.markets) == _raw_cells(raw), name
        assert fx.id == str(raw["match"]["id"])


def test_recorded_valid_contract():
    rows = recorded()
    problems = testkit.recorded_problems(rows)
    assert not problems, problems[:10]
    # Zmrazený výstup aadd8eda pred migráciou.
    assert testkit.recorded_digest(INFO.bookmaker, rows) == (
        "a54d1cffe51d8183518b81f107c2d7a1cd6de96e3f8b6c28e88c733a7cb9c68c")


def test_cell_rejects_placeholder_and_invalid_ids():
    overview = mapping.overview(_load("overview-prematch"), AT, MAX_AGE)
    fx = next(f for f in overview if f.id == "8673877")
    assert all(m.id != "0" and all(s.id != "0" for s in m.selections) for m in fx.markets)
    assert sum(len(f.markets) for f in overview) == 1802
    assert sum(len(m.selections) for f in overview for m in f.markets) == 4204
    data, match = _overview_one()
    match["oppRows"] = [{"oppsTab": [dict({"id": 1, "eventId": 2}, **{key: bad})
                                    for key in ("id", "eventId") for bad in (0, -1, True, 2.5, "1")]}]
    assert not mapping.overview(data, AT, MAX_AGE)[0].markets


def test_cell_detail_excludes_zero_and_does_not_confirm_completeness():
    raw = load("detail-8834443")
    for t in raw["match"]["eventTables"]:
        t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    cells = raw["match"]["eventTables"][0]["boxes"][0]["cells"]
    cells.extend([{"id": 0, "eventId": 0}, {"id": 0, "eventId": cells[0]["eventId"]}])
    fx = mapping.detail(raw, AT, MAX_AGE)
    assert all(m.id != "0" and all(s.id != "0" for s in m.selections) for m in fx.markets)
    assert not fx.complete


def test_list_markets_unclassified_detail_classified():
    """Zoznam nesie bunky bez eventStatId: trhy ostanú bez významu, ale s dôvodom. Detail klasifikuje."""
    over = dict(recorded())["overview-prematch"]
    fx = next(f for f in over if f.id == "8834443")
    assert fx.markets, "záznam zoznamu musí niesť trhy"
    for m in fx.markets:
        assert m.semantics is None and m.note, (m.id, m.note)
    detail = dict(recorded())["detail-8834443"][0]
    winner = next(m for m in detail.markets if m.name == "Výsledok zápasu" and m.semantics is not None
                  and m.semantics.way == 3)
    assert [s.role for s in winner.selections] == ["home", "draw", "away"]
    assert all(m.note for m in detail.markets if m.semantics is None)


def test_complete_flag_group_all_rule():
    """complete=True len s dôkazom GROUP_ALL; prázdny layout box dôkaz ruší (fail closed)."""
    raw = load("detail-8834443")
    fx = mapping.detail(raw, AT, MAX_AGE)
    assert fx.complete is False               # capture má tabuľku s prázdnym boxom
    fixed = load("detail-8834443")
    for t in fixed["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(fixed, AT, MAX_AGE).complete is True
    no_group = load("detail-8834443")
    no_group["match"]["eventTableGroups"] = []
    assert mapping.detail(no_group, AT, MAX_AGE).complete is False


# ------------------------------------------------------------------------------------------ routing

def test_routing_rejections():
    src = CaptureSource(clock=lambda: AT)
    detail = load("detail-8834443")
    assert src.accept(_item(DETAIL_PATH, detail, host="www.tipsport.sk")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, host="evil-chance.sk")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, host="chance.sk.evil.com")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, via="tipsport")) == "third_party_origin"
    assert src.accept(_item(DETAIL_PATH, detail, at=0.0)) == "bad_capture_time"
    assert src.accept(_item(DETAIL_PATH, detail, at=AT + 10 ** 6)) == "bad_capture_time"
    assert src.accept(_item("/rest/offer/v3/offer?limit=3000", {"offerSuperSports": []})) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, "nie json")) == "not_json"
    other = load("detail-8834445")
    assert src.accept(_item(DETAIL_PATH, other)) == "id_mismatch"   # cesta 8834443, telo 8834445
    assert src.accept(_item(DETAIL_PATH, detail, host="chance.sk")) is None   # holá doména prejde
    assert src.accept(_item(DETAIL_PATH, detail, host="www.chance.sk")) is None
    assert src.status()["rejected"]["unknown_url"] >= 3


def test_started_at_is_confirmation_anchor():
    """Potvrdenie sa kotví na začiatok požiadavky (started_at), nie na prijatie odpovede;
    observed_at ostáva lokálny čas prijatia (oddelený od kotvy)."""
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT, started_at=AT - 5)) is None
    fx = src._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT - 5 for m in fx.markets)
    assert all(m.observed_at == AT for m in fx.markets), "observed_at = lokálny príjem, nie kotva"
    src2 = CaptureSource(clock=lambda: AT)
    assert src2.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None
    fx2 = src2._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT for m in fx2.markets)


def test_started_at_validation_and_observed_at():
    """started_at musí byť konzistentné s captured_at; prítomné a chybné sa ODMIETA (nie tichý
    fallback) – inak by requeue s ľubovoľným started_at falošne obnovil čerstvosť (review PR #13).
    Časy nesmú predbehnúť lokálne hodiny o viac než CLOCK_AHEAD_SEC."""
    src = CaptureSource(clock=lambda: AT)
    # started_at PO captured_at (pozorovaný prípad +559 s) -> odmietnutie
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT, started_at=AT + 559)) == "bad_capture_time"
    # neplatné started_at (nie číslo) -> odmietnutie
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT, started_at="abc")) == "bad_capture_time"
    # captured_at predbieha hodiny o viac než CLOCK_AHEAD_SEC (5 s) -> odmietnutie
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 6)) == "bad_capture_time"
    assert "8834443" not in src._fixtures, "odmietnuté záznamy nič nevytvoria"
    # platné started_at <= captured_at prejde; observed_at = lokálny clock, nie kotva
    src2 = CaptureSource(clock=lambda: AT + 100)
    assert src2.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 90, started_at=AT + 80)) is None
    fx = src2._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT + 80 for m in fx.markets), "kotva = started_at"
    assert all(m.observed_at == AT + 100 for m in fx.markets), "observed_at = lokálny čas prijatia"
    assert fx.confirmed_at == AT + 80 and fx.observed_at == AT + 100


# ------------------------------------------------------------------------------------------ zlučovanie

def _replay(*observations):
    """Jeden zdroj a store aj medzi zmenami štruktúry; kontrolujeme dávku aj skutočný export."""
    now = AT
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)
    for offset, path, body in observations:
        now = max(now, AT + offset)
        assert src.accept(_item(path, body, at=AT + offset)) is None
        batch, = src.collect()
        for fx in batch.fixtures:
            assert not fx.complete
            assert bad_markets(fx) == {}
        assert store.apply(batch).status == "applied"
        view, = store.sources()
        assert view.usable and not view.rejects and not view.counters.get("rejected_markets")
        fx, = view.fixtures
        events, _ = bridge.export(store, INFO.bookmaker, False, now)
        quotes = {}
        for event in events:
            for outcomes in event.markets.values():
                for role, prices in outcomes.items():
                    for q in prices:
                        _, mid, sid = q.trace.split("|")
                        quotes.setdefault(mid, []).append((role, sid, q.price, q.updated))
        yield {m.id: m for m in fx.markets}, quotes


def _detail_box(raw, mid):
    return next(b for t in raw["match"]["eventTables"] for b in t["boxes"]
                if any(c["eventId"] == mid for c in b["cells"]))


def test_merge_detail_missing_draw_clears_dependent_roles():
    first = _future_detail(now=AT)
    partial = copy.deepcopy(first)
    box = _detail_box(partial, 2312818146)
    box["cells"] = [c for c in box["cells"] if c["oppNumber"] != "0"]
    (before, exported), (after, quotes) = _replay((0, DETAIL_PATH, first), (10, DETAIL_PATH, partial))
    assert len(before) == 446 and before.keys() == after.keys()
    lost = {mid for mid, m in before.items() if m.semantics and after[mid].semantics is None}
    assert len(lost) == 25 and "2312818146" in lost and "2312818146" in exported
    assert lost.isdisjoint(quotes)
    for mid in lost:
        assert after[mid].note and all(s.role is None for s in after[mid].selections)
        assert {s.id for s in after[mid].selections} == {s.id for s in before[mid].selections}
    win = after["2312818146"]
    assert win.confirmed_at == AT
    draw = next(s for s in before[win.id].selections if s.id == "2809794484")
    assert replace(draw, role=None) in win.selections


def test_merge_detail_quarter_line_clears_roles_on_same_ids():
    first = _future_detail(now=AT)
    quarter = copy.deepcopy(first)
    _detail_box(quarter, 2314779501)["quarterLine"] = True
    (before, exported), (after, quotes), (late, later_quotes) = _replay(
        (0, DETAIL_PATH, first), (10, DETAIL_PATH, quarter), (5, DETAIL_PATH, first))
    total = after["2314779501"]
    assert total.id in exported and total.id not in quotes and total.id not in later_quotes
    assert total.semantics is None and total.note and total.confirmed_at == AT + 10
    assert total.selections == tuple(replace(s, role=None) for s in before[total.id].selections)
    assert late[total.id] == total


def test_merge_detail_replaced_id_refresh_and_suspension():
    first = _future_detail(now=AT)
    changed = copy.deepcopy(first)
    over = next(c for c in _detail_box(changed, 2314779501)["cells"] if c["id"] == 2814641876)
    over.update(id=2814649999, odd=1.91)
    suspended = copy.deepcopy(changed)
    next(c for c in _detail_box(suspended, 2314779501)["cells"] if c["id"] == 2814649999)["active"] = False
    overview, match = _overview_one()
    match["dateClosed"] = first["match"]["dateClosed"]
    # Zoznam vie aktualizovať cenu pôvodného ID, nemôže mu vrátiť rolu ani otvoriť trh.
    match["oppRows"] = [{"oppsTab": [{"eventId": 2314779501, "id": 2814641876,
                                      "odd": 2.01, "bettingEnabled": True}]}]
    (before, exported), swapped, refreshed, stopped, listed, late, reopened = _replay(
        (0, DETAIL_PATH, first), (10, DETAIL_PATH, changed), (15, DETAIL_PATH, changed),
        (20, DETAIL_PATH, suspended), (25, LIST_PATH, overview), (5, DETAIL_PATH, first),
        (30, DETAIL_PATH, changed))
    mid = "2314779501"
    old = next(s for s in before[mid].selections if s.id == "2814641876")
    assert old.role == "over" and old.price == 1.63 and mid in exported
    for markets, _ in (swapped, refreshed, stopped, listed, late, reopened):
        total = markets[mid]
        assert total.semantics and total.confirmed_at == AT
        sels = {s.id: s for s in total.selections}
        assert len(markets) == 446 and len(sels) == 3
        assert sels[old.id].role is None and sels["2814649999"].role == "over"
    for markets, _ in (swapped, refreshed, stopped):
        assert replace(old, role=None) in markets[mid].selections
    for markets, _ in (listed, late, reopened):
        assert next(s.price for s in markets[mid].selections if s.id == old.id) == 2.01
    for markets, quotes in (stopped, listed, late):
        assert markets[mid].status == "suspended" and mid not in quotes
    for markets, quotes in (swapped, refreshed, reopened):
        assert markets[mid].status == "open"
        assert sorted(quotes[mid]) == [("over", "2814649999", 1.91, AT), ("under", "2814641875", 2.15, AT)]


def test_merge_suspended_draw_never_exports_two_way():
    """Výsledok s neponúkanou remízou neprejde do bridge ani po prehľade s troma bunkami."""
    for partial in (False, True):
        for detail_first, suspend_detail in ((True, True), (True, False), (False, True)):
            data, match = _overview_one()
            detail = _future_detail(now=AT)
            match["dateClosed"] = detail["match"]["dateClosed"]
            for row in match["oppRows"]:
                if partial:
                    row["oppsTab"] = [c for c in row["oppsTab"] if c and c["id"] != 2809794483]
                for c in row["oppsTab"]:
                    if c and c["id"] == 2809794484:
                        c.update(bettingEnabled=False, odd=None)
            if suspend_detail:
                for table in detail["match"]["eventTables"]:
                    for box in table["boxes"]:
                        for cell in box["cells"]:
                            if cell["id"] == 2809794484:
                                cell["active"] = False
            src = CaptureSource(clock=lambda: AT + 10)
            pair = [(DETAIL_PATH, detail), (LIST_PATH, data)]
            for i, (path, body) in enumerate(pair if detail_first else reversed(pair)):
                assert src.accept(_item(path, body, at=AT + 10*i)) is None
            events, _ = _export(src, AT + 10)
            assert events and "h2h_regtime" not in events[0].markets
            win = next(m for m in src._fixtures["8834443"][1].markets if m.id == "2312818146")
            assert win.status == "suspended"
            assert {s.role for s in win.selections if s.offered} == {"home", "away"}
            assert win.confirmed_at == (AT if partial and detail_first else AT + 10)


def test_merge_structural_evidence_and_note_both_orders():
    detail = _future_detail(now=AT)
    data, match = _overview_one()
    match["dateClosed"] = detail["match"]["dateClosed"]
    pair = ((LIST_PATH, data), (DETAIL_PATH, detail))
    for first, second in (pair, reversed(pair)):
        _, (markets, quotes) = _replay((0, *first), (10, *second))
        win = markets["2312818146"]
        assert win.semantics and win.note is None
        assert win.extra["event_stat_id"] == "WINNER_3W-1/1"
        assert win.extra["table_id"] and win.extra["box_id"]
        assert win.status == "open"
        assert sorted((role, sid) for role, sid, _, _ in quotes[win.id]) == [
            ("away", "2809794483"), ("draw", "2809794484"), ("home", "2809794482")]


def test_url_preserved_both_orders_and_complete_detail():
    data, match = _overview_one()
    url = mapping.ORIGIN + match["url"]
    detail = load("detail-8834443")
    for complete in (False, True):
        if complete:
            for t in detail["match"]["eventTables"]:
                t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
        for detail_first in (True, False):
            src = CaptureSource(clock=lambda: AT + 60)
            pair = [(DETAIL_PATH, detail), (LIST_PATH, data)]
            for i, (path, body) in enumerate(pair if detail_first else reversed(pair)):
                assert src.accept(_item(path, body, at=AT + i*10)) is None
            assert src.collect()[0].fixtures[0].url == url
            missing, m = _overview_one()
            m["url"] = "//unrelated.invalid/"
            assert src.accept(_item(LIST_PATH, missing, at=AT + 20)) is None
            assert src._fixtures["8834443"][1].url == url
            m["url"] = "/kurzy/aktualne"
            assert src.accept(_item(LIST_PATH, missing, at=AT + 30)) is None
            assert src._fixtures["8834443"][1].url == mapping.ORIGIN + m["url"]


def test_phase_stops_open_export_in_both_paths():
    for path in (LIST_PATH, DETAIL_PATH):
        for flag in ("ended", "postponed", "canceled", "cancelled", "abandoned"):
            src = _source_with(_future_detail(now=AT), AT, clock=lambda: AT + 10)
            store = OddsStore(clock=lambda: AT + 10)
            testkit.pump(src, store)
            assert testkit.prices(store, INFO.bookmaker, False, AT + 10)
            data, match = _overview_one()
            if path == DETAIL_PATH:
                data = _future_detail(now=AT)
                match = data["match"]
            match[flag] = True
            assert src.accept(_item(path, data, at=AT + 10)) is None
            testkit.pump(src, store)
            assert not testkit.prices(store, INFO.bookmaker, False, AT + 10), (path, flag)
            assert src._fixtures["8834443"][1].status == ("closed" if flag == "ended" else "suspended")
            assert src.plan(AT + 200) == {"hot": [], "wanted": []}


def test_phase_missing_flag_is_not_a_reopening():
    src = _source_with(_future_detail(now=AT), AT, clock=lambda: AT + 40)
    data, match = _overview_one()
    match["postponed"] = True
    assert src.accept(_item(LIST_PATH, data, at=AT + 10)) is None
    assert src.accept(_item(DETAIL_PATH, _future_detail(now=AT), at=AT + 20)) is None
    assert not _export(src, AT + 40)[0]
    match["postponed"] = False
    assert src.accept(_item(LIST_PATH, data, at=AT + 30)) is None
    assert src._fixtures["8834443"][1].status == "open"


def test_srl_filtered_and_previous_fixture_removed():
    for path in (LIST_PATH, DETAIL_PATH):
        for field, value in (("competition", "Simulated Reality League"), ("nameFull", "A SRL - B SRL")):
            src = _source_with(_future_detail(now=AT), AT, clock=lambda: AT + 20)
            store = OddsStore(clock=lambda: AT + 20)
            testkit.pump(src, store)
            assert testkit.prices(store, INFO.bookmaker, False, AT + 20)
            data, match = _overview_one()
            if path == DETAIL_PATH:
                data = _future_detail(now=AT)
                match = data["match"]
            match[field] = value
            assert src.accept(_item(path, data, at=AT + 20)) is None
            delta, = src.collect()
            assert not delta.fixtures and delta.removed == ("8834443",)
            store.apply(delta)
            assert not testkit.prices(store, INFO.bookmaker, False, AT + 20)
            assert src.status()["filtered_srl_events"] == 1
            assert src.status()["sports"] == {}
            assert src.accept(_item(DETAIL_PATH, _future_detail(now=AT), at=AT + 10)) is None
            assert not src.collect()[0].fixtures
            assert src.plan(AT + 20) == {"wanted": [], "hot": []}


def test_overview_then_detail_then_overview():
    """Obe poradia: overview→detail doplní štruktúru; detail→overview nesmie stratiť sémantiku,
    role, mená ani výbery a neprítomný výber nepotvrdzuje (čas je na trhu – pri čiastočnom
    pokrytí zostáva starší). Regression test k review vláknu PR #13 (cdp_source.py merge)."""
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT)) is None
    assert len(src._fixtures["8834443"][1].markets) == 2, "zoznam nesie 2 trhy (eventId 2312818146/47)"
    # overview -> neúplný detail: štruktúra z detailu, nič sa nemaže
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None
    fx = src._fixtures["8834443"][1]
    assert len(fx.markets) == 446, len(fx.markets)
    win = next(m for m in fx.markets if m.id == "2312818146")
    assert win.semantics is not None and win.semantics.family == "winner"
    assert win.name == "Výsledok zápasu"
    assert [s.role for s in win.selections] == ["home", "draw", "away"]
    assert win.confirmed_at == AT + 10, "detail pokryl všetky výbery zoznamu -> novší čas trhu"
    dc = next(m for m in fx.markets if m.id == "2312818147")
    assert len(dc.selections) == 3 and dc.semantics is not None
    assert dc.semantics.family == "double_chance" and dc.confirmed_at == AT + 10
    # detail -> novší overview: len ceny nesených výberov; štruktúra a chýbajúce výbery ostávajú
    assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT + 20)) is None
    fx2 = src._fixtures["8834443"][1]
    assert len(fx2.markets) == 446, "zoznam nesmie odobrať trhy detailu"
    win2 = next(m for m in fx2.markets if m.id == "2312818146")
    assert win2.confirmed_at == AT + 20, "zoznam pokryl všetky 3 výbery -> plné pokrytie potvrdzuje"
    assert win2.semantics is not None and win2.semantics.family == "winner", "sémantika sa nesmie stratiť"
    assert win2.name == "Výsledok zápasu", "názov z detailu sa nesmie stratiť"
    assert [s.role for s in win2.selections] == ["home", "draw", "away"], "role sa nesmú stratiť"
    assert [s.name for s in win2.selections] == ["Česko U20", "Remíza", "Nórsko U20"]
    dc2 = next(m for m in fx2.markets if m.id == "2312818147")
    assert len(dc2.selections) == 3, "výber chýbajúci v zozname (2809794486) sa nesmie stratiť"
    assert dc2.confirmed_at == AT + 10, "čiastočné pokrytie (2/3 výbery) necháva starší čas trhu"
    assert dc2.semantics is not None and dc2.semantics.family == "double_chance"
    assert {s.role for s in dc2.selections} == {"1X", "12", "X2"}
    absent = next(s for s in dc2.selections if s.id == "2809794486")
    assert absent.price is None and absent.name == "Nebude remíza", "neprítomný výber ostáva nedotknutý"
    others = [m for m in fx2.markets if m.id not in ("2312818146", "2312818147")]
    assert all(m.confirmed_at == AT + 10 for m in others), "cudzie trhy sa zoznamom nepotvrdzujú"


def test_overview_updates_only_carried_selection_prices():
    """Novší zoznam prepíše cenu len výberom, ktoré skutočne nesie (rovnaké natívne ID);
    neprítomný výber nemení cenu ani čas."""
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None
    before = {m.id: {s.id: s.price for s in m.selections}
              for m in src._fixtures["8834443"][1].markets}
    raw = load("overview-prematch")
    changed = {}
    for m in _walk_matches(raw):
        if m.get("id") != 8834443:
            continue
        for r in m.get("oppRows") or []:
            for c in r.get("oppsTab") or []:
                sid = str(c.get("id"))
                if sid not in changed and isinstance(c.get("odd"), (int, float)):
                    c["odd"] = round(float(c["odd"]) * 1.5, 3)
                    changed[sid] = c["odd"]
    assert changed, "zoznam musí niesť meniteľné kurzy zápasu 8834443"
    assert src.accept(_item(LIST_PATH, raw, at=AT + 20)) is None
    fx = src._fixtures["8834443"][1]
    win = next(m for m in fx.markets if m.id == "2312818146")
    assert win.confirmed_at == AT + 20
    for s in win.selections:
        assert s.price == changed[s.id] == round(before["2312818146"][s.id] * 1.5, 3), s.id
    dc = next(m for m in fx.markets if m.id == "2312818147")
    assert dc.confirmed_at == AT, "čiastočné pokrytie necháva starší čas"
    carried = next(s for s in dc.selections if s.id == "2809794485")
    assert carried.price == changed["2809794485"], "nesený výber dostane novšiu cenu"
    absent = next(s for s in dc.selections if s.id == "2809794486")
    assert absent.price == before["2312818147"]["2809794486"], "neprítomný výber nemení cenu"


def test_incomplete_detail_keeps_list_only_markets():
    """Neúplný detail nič nemaže: trh známy len zo zoznamu ostáva aj so starým časom;
    až úplný detail (GROUP_ALL) je autorita rozsahu a môže ho odstrániť."""
    raw = load("overview-prematch")
    synthetic = {"id": 9999999998, "eventId": 9999999999, "odd": 2.5, "label": "X",
                 "bettingEnabled": True}
    for m in _walk_matches(raw):
        if m.get("id") == 8834443:
            m.setdefault("oppRows", []).append({"oppsTab": [dict(synthetic)]})
            break
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(LIST_PATH, raw, at=AT)) is None
    assert any(m.id == "9999999999" for m in src._fixtures["8834443"][1].markets)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None   # neúplný
    fx = src._fixtures["8834443"][1]
    kept = next(m for m in fx.markets if m.id == "9999999999")
    assert kept.confirmed_at == AT, "trh len zo zoznamu sa neúplným detailom nepotvrdzuje ani nemaže"
    assert kept.semantics is None and kept.selections[0].price == 2.5
    complete = load("detail-8834443")
    for t in complete["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(complete, AT, MAX_AGE).complete is True
    assert src.accept(_item(DETAIL_PATH, complete, at=AT + 20)) is None
    assert not any(m.id == "9999999999" for m in src._fixtures["8834443"][1].markets), \
        "úplný detail je autorita rozsahu – trh mimo neho sa odstráni"


def test_late_complete_detail_does_not_roll_back_newer_price():
    """P1 out-of-order regresia (review PR #13): oneskorený ÚPLNÝ detail s kotvou staršou než
    posledné pozorovanie nesmie vrátiť späť novšiu cenu/stav výberu ani obnoviť chýbajúci výber.
    Reprodukcia: detail AT -> overview AT+20 (odd 3.55 pre 2809794485, trh 2312818147, 2/3
    pokrytie, čas trhu konzervatívne AT) -> oneskorený úplný detail AT+10. Cena 8.54 -> 3.55 -> 8.54."""
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None
    raw = load("overview-prematch")
    for m in _walk_matches(raw):
        if m.get("id") != 8834443:
            continue
        for r in m.get("oppRows") or []:
            for c in r.get("oppsTab") or []:
                if str(c.get("id")) == "2809794485":
                    c["odd"] = 3.55
    assert src.accept(_item(LIST_PATH, raw, at=AT + 20)) is None
    dc = next(m for m in src._fixtures["8834443"][1].markets if m.id == "2312818147")
    assert dc.confirmed_at == AT, "čiastočné pokrytie (2/3) necháva starší čas trhu"
    sel = next(s for s in dc.selections if s.id == "2809794485")
    assert sel.price == 3.55, "novšia cena z overview platí"
    n_markets = len(src._fixtures["8834443"][1].markets)
    # oneskorený úplný detail s kotvou AT+10 (staršou než seen_at AT+20)
    complete = load("detail-8834443")
    for t in complete["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(complete, AT, MAX_AGE).complete is True
    assert src.accept(_item(DETAIL_PATH, complete, at=AT + 10)) is None   # spotrebovaný, ale ignorovaný
    fx = src._fixtures["8834443"][1]
    assert len(fx.markets) == n_markets, "ignorovaný detail nemení ani rozsah trhov"
    dc2 = next(m for m in fx.markets if m.id == "2312818147")
    sel2 = next(s for s in dc2.selections if s.id == "2809794485")
    assert sel2.price == 3.55, "starý detail nesmie vrátiť späť novšiu cenu (3.55 -> 8.54)"
    assert dc2.confirmed_at == AT, "starý detail neobnovuje čas trhu"
    absent = next(s for s in dc2.selections if s.id == "2809794486")
    assert absent.price is None, "chýbajúci výber ostáva nedotknutý"
    # detail s NOVŠOU kotvou už prejde normálne (aj autorita rozsahu)
    assert src.accept(_item(DETAIL_PATH, complete, at=AT + 30)) is None
    _seen3, fx3, detail_at3, complete3 = src._fixtures["8834443"]
    assert detail_at3 == AT + 30 and complete3 is True, "novší úplný detail sa prijal ako autorita"
    dc3 = next(m for m in fx3.markets if m.id == "2312818147")
    sel3 = next(s for s in dc3.selections if s.id == "2809794485")
    assert sel3.price == 8.54, "novší detail už cenu aktualizuje"


def test_replaces_pulsescore_policy():
    """Nahradenie pulsescore:chance len podľa existujúcej politiky registrov; kanonická identita
    ChanceSK (source_budgets.json) a rodina Tipsport."""
    from ...ingestion import registry
    assert INFO.bookmaker == "ChanceSK", "kanonické meno identity zo source_budgets.json"
    assert registry.replaced(["chance"]) == {"pulsescore:chance"}
    assert registry.families()["ChanceSK"] == "Tipsport"


def test_detail_requeue_older_ignored():
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None
    before = src._fixtures["8834443"][1]
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 5)) is None
    after = src._fixtures["8834443"][1]
    assert before is after or before == after
    assert all(m.confirmed_at == AT + 10 for m in after.markets)


def test_complete_detail_authoritative_for_market_set():
    """Úplný detail (GROUP_ALL) je autorita rozsahu: odchod trhu z ponuky sa aplikuje."""
    complete = load("detail-8834443")
    for t in complete["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(complete, AT, MAX_AGE).complete is True
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None   # neúplný: 446 trhov
    assert len(src._fixtures["8834443"][1].markets) == 446
    # úplná verzia bez jednej tabuľky (aj z GROUP_ALL) -> trhy tej tabuľky sa odstránia
    smaller = copy.deepcopy(complete)
    dropped = smaller["match"]["eventTables"].pop()
    dropped_id = str(dropped["id"])
    for g in smaller["match"]["eventTableGroups"]:
        if g.get("groupId") == "GROUP_ALL":
            g["tableIds"] = [t for t in g["tableIds"] if str(t) != dropped_id]
    assert mapping.detail(smaller, AT, MAX_AGE).complete is True
    assert src.accept(_item(DETAIL_PATH, smaller, at=AT + 10)) is None
    fx = src._fixtures["8834443"][1]
    dropped_events = {str(c["eventId"]) for b in dropped["boxes"] for c in b["cells"]}
    assert dropped_events, "odstránená tabuľka musí mať bunky"
    assert not (dropped_events & {m.id for m in fx.markets}), "úplný detail má odstrániť svoje trhy"
    assert len(fx.markets) < 446
    # oneskorený requeue staršieho úplného detailu sa zahodí
    assert src.accept(_item(DETAIL_PATH, complete, at=AT + 5)) is None
    assert src._fixtures["8834443"][1] == fx


def test_duplicate_accept_idempotent():
    src = CaptureSource(clock=lambda: AT)
    item = _item(DETAIL_PATH, load("detail-8834443"))
    assert src.accept(copy.deepcopy(item)) is None
    snap = src._fixtures["8834443"][1]
    assert src.accept(copy.deepcopy(item)) is None
    assert src._fixtures["8834443"][1] == snap
    assert src.status()["accepted"] == 2 and not src.status()["rejected"]


# ------------------------------------------------------------------------------------------ výstup

def test_health_fail_closed_and_coverage():
    src = CaptureSource(clock=lambda: AT)
    batch = src.collect()[0]
    assert batch.health.usable is False and batch.health.state == "syncing"
    assert src.accept(_item(LIST_PATH, load("overview-prematch"))) is None
    batch = src.collect()[0]
    assert batch.health.usable is True
    assert batch.coverage.declared.get("fixtures", 0) >= 1043
    assert batch.coverage.gaps, "medzery musia byť pomenované"
    assert any("challenge" in g for g in batch.coverage.gaps)


def test_plan_due_and_started_excluded():
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT)) is None
    plan_now = src.plan(AT)
    assert plan_now["hot"] and plan_now["wanted"], "bez detailu je wanted aj pri čerstvom prehľade"
    assert "8834443" in plan_now["wanted"], "prvé stiahnutie detailu (sémantika/štruktúra)"
    # čerstvý detail wanted nepotrebuje; až exspirácia (max_age 300 + lead 120) ho zaradí späť
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None
    assert "8834443" not in src.plan(AT + 100)["wanted"]
    plan = src.plan(AT + 200)                           # oldest AT+10 + 300 <= AT+200+120 -> due
    assert plan["wanted"] and plan["hot"]
    assert "8834443" in plan["wanted"]
    # začatý zápas sa neplánuje
    raw = load("overview-prematch")
    for ss in raw["offerSuperSports"]:
        for t in ss.get("tabs") or []:
            for ca in t.get("offerCompetitionAnnuals") or []:
                for m in ca.get("matches") or []:
                    if m.get("id") == 8834443:
                        m["dateClosed"] = datetime.fromtimestamp(AT - 3600, timezone.utc).isoformat()
    src2 = CaptureSource(clock=lambda: AT)
    assert src2.accept(_item(LIST_PATH, raw)) is None
    assert "8834443" not in src2.plan(AT + 200)["wanted"]
    assert "8834443" not in src2.plan(AT + 200)["hot"]


def test_plan_wants_first_detail_despite_fresh_overview():
    """Regresia (review PR #13): 10× overview po 60 s -> ceny prehľadu sú čerstvé (každých 60 s
    < TTL 300 s), ale zápasy bez detailu musia ostať vo wanted (prvé stiahnutie pre sémantiku) –
    inak by wanted zostal trvalo 0 a detaily mimo top 60 hot by sa nikdy nestiahli. Časy kurzov
    sa plánovaním nezvyšujú."""
    src = CaptureSource(clock=lambda: AT + 600)
    for i in range(10):
        assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT + i * 60)) is None
    plan = src.plan(AT + 600)
    assert len(plan["hot"]) == 60
    assert plan["wanted"], "zápasy bez detailu musia byť wanted aj pri čerstvom prehľade"
    assert "8834443" in plan["wanted"]
    fx = src._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT + 540 for m in fx.markets), "posledný overview AT+540; plan čas nemení"
    # po prvom detaile sa wanted riadi už len exspiráciou
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 600)) is None
    assert "8834443" not in src.plan(AT + 600)["wanted"], "čerstvý detail wanted nepotrebuje"


def test_parse_error_status_has_no_input_data():
    """parse_error do statusu exportuje len stabilný TYP chyby, nie str(exc) – správa výnimky
    môže obsahovať vstupné dáta (review PR #13)."""
    src = CaptureSource(clock=lambda: AT)
    bad = load("detail-8834443")
    bad["match"]["eventTables"] = "nie-pole-CANARY-7f3a9"
    code = src.accept(_item(DETAIL_PATH, bad, at=AT))
    assert code == "parse_error", code
    err = src.status()["last_error"] or ""
    assert err and " " not in err and ":" not in err and "CANARY" not in err, \
        f"v statuse len typ chyby, nie správa so vstupom: {err!r}"


def test_prune_old_started():
    src = CaptureSource(clock=lambda: AT)
    raw = load("overview-prematch")
    for ss in raw["offerSuperSports"]:
        for t in ss.get("tabs") or []:
            for ca in t.get("offerCompetitionAnnuals") or []:
                for m in ca.get("matches") or []:
                    if m.get("id") == 8834443:
                        m["dateClosed"] = datetime.fromtimestamp(AT - 7 * 3600, timezone.utc).isoformat()
    assert src.accept(_item(LIST_PATH, raw, at=AT)) is None
    assert "8834443" in src._fixtures
    src.collect()                             # prune beží v collect
    assert "8834443" not in src._fixtures
    assert sum(src.status()["sports"].values()) == src.status()["fixtures"]


def test_wire_roundtrip():
    """Predvolená brána aj explicitný export musia čítať rovnaký detail aj po resyncu."""
    from unittest.mock import patch
    from ... import config
    from ...ingestion import registry

    now = AT
    src = _source_with(load("detail-8834443"), now)
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    status, payload = wire.respond(store, "/odds/v1/sources", {})
    assert status == 200 and payload and payload[0]["bookmaker"] == INFO.bookmaker
    status, payload = wire.respond(store, "/odds/v1/changes",
                                   {"bookmaker": INFO.bookmaker, "source": SOURCE, "epoch": "", "after": ""})
    assert status == 200 and any(f["id"] == "8834443" for f in payload["fixtures"])
    with patch.object(config, "CDP_GATEWAY_URL", "https://gateway.invalid"), \
            patch.object(config, "INGEST_REMOTE", {}):
        gateway = registry.build(INFO.key)
    remote = registry.build_remote(INFO.key, "https://remote.invalid", "")
    assert (gateway.url, remote.url) == ("https://gateway.invalid", "https://remote.invalid")
    batches = [b for reader in (gateway, remote) for b in testkit.reader_replay(reader, store, SOURCE)]
    assert testkit.batch_digest(batches) == "e59da17d4a286c84ec879b16b1c9583a229422379184ca529582b7911a35db92"
    assert all(isinstance(reader, wire.BaseChromeAdapter) for reader in (gateway, remote))


def test_denied_403_blocks_runner():
    testkit.assert_runner_blocked(INFO.key, restriction="denied_403")


# ------------------------------------------------------------------------------------------ arbitráž

def _future_detail(name: str = "detail-8834443", now: float | None = None) -> dict:
    """Detail so startom v budúcnosti voči reálnym hodinám (arb číta time.time())."""
    now = time.time() if now is None else now
    raw = load(name)
    raw["match"]["dateClosed"] = datetime.fromtimestamp(now + 7200, timezone.utc).isoformat()
    return raw


def test_valid_arbitrage_and_false_lookalikes():
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_item(DETAIL_PATH, _future_detail(now=now), at=now)) is None
    events, _ = _export(src, now)
    assert len(events) == 1
    ev = events[0]
    keys = set(ev.markets)
    assert "h2h_regtime" in keys             # hokejový víťaz riadneho času sa preklasifikuje
    total_key = next(k for k in keys if k.startswith("rt_totals_"))
    # platná arbitráž: Chance under + rival over na tom istom totale
    under = ev.markets[total_key]["under"][0].price
    rival_over = 1.0 / (1.0 - 1.0 / under) * 1.05 if under > 1.0 else None
    assert rival_over and rival_over > 1.0
    rival = testkit.rival(ev, "RivalBook", {total_key: {"over": rival_over}}, updated=now)
    found = testkit.surebets(events, [rival])
    assert any(s.market == total_key and s.profit_pct > 0 for s in found), found
    # rovnaká rodina (TipsportSK) sa nikdy nespári s Chance – žiadna „arbitráž“ medzi kanálmi
    same_family = testkit.rival(ev, "TipsportSK", {total_key: {"over": rival_over}}, updated=now)
    assert not testkit.surebets(events, [same_family])
    # expirovaná snímka (confirmed_at starší než max_age) sa do arbitráže nedostane
    old_src = CaptureSource(clock=lambda: now - 700)
    assert old_src.accept(_item(DETAIL_PATH, _future_detail(now=now - 700), at=now - 700)) is None
    old_events, _ = _export(old_src, now)
    assert not testkit.surebets(old_events, [testkit.rival(ev, "RivalBook",
                                                           {total_key: {"over": rival_over}}, updated=now)])
    # pozastavené trhy sa neposielajú do arbitráže
    suspended = _future_detail(now=now)
    for t in suspended["match"]["eventTables"]:
        for b in t.get("boxes") or []:
            for c in b.get("cells") or []:
                c["active"] = False
    src2 = CaptureSource(clock=lambda: now)
    assert src2.accept(_item(DETAIL_PATH, suspended, at=now)) is None
    ev2, _ = _export(src2, now)
    assert not ev2 or not testkit.surebets(ev2, [testkit.rival(ev2[0], "RivalBook",
                                                               {total_key: {"over": rival_over}},
                                                               updated=now)])


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} kontrakt a arbitráž: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
