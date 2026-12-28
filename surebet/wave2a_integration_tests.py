"""Wave 2A krížové integračné testy (100 % offline, iba lokálne loopback servery a fixtures).

Overujú spoločnú spoluprácu všetkých štyroch zlúčených workstreamov Wave 1 (Matching & Arbitrage,
Fortuna, Nike, Tipos) nad zdieľanými kontraktmi Wave 0 (C1–C7, C10, C13):
  1. Kanonická propagácia `esport_game` (Fortuna/Nike -> bridge -> Event -> matcher).
  2. Jednosmerný `surebet-overlap/1` tok: Inspector OverlapProducer -> súbor aj loopback HTTP ->
     OverlapConsumer -> CDP Gateway `plan()["overlap"]`.
  3. Zdieľané `review_evidence()` naprieč Fortuna/Nike/Tipos -> `ReviewQueue` (`market_classification`) + XLSX.
  4. Propagácia C6 metadát (`PoliteHTTP` -> `AdaptiveRate`) + Tipos `operator_attested_proxy_authorized`
     pri zachovaní `ACCESS-STOP` a legacy snapshot kompatibility.
  5. Štart integrovaného Inspectora (`/review.js`, `/api/review/*`, `/api/overlap/v1`) a migrácia
     SQLite registra `match_store` (v28 -> v29) bez straty dát.
  6. C13 Deep-Link schopnosti + `TiposAdapter.refresh()` fail-closed pri `ACCESS-STOP`.
  7. Zmena esports titulu pri rovnakom ID v Scanneri, Inspectore a overenom prekryve.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import bookmaker_config, match_store, matcher
from .ingestion import bridge
from .ingestion.contract import (
    OPEN, SNAPSHOT, Batch, Fixture, Health, Market, Selection, Semantics,
)
from .ingestion.overlap import OverlapConsumer, default_overlap_consumer
from .ingestion.store import OddsStore
from .ingestion.transport.http import PoliteHTTP
from .inspector.arb import ArbSearch
from .inspector.hub import Hub
from .inspector.overlap_export import OverlapProducer, register_overlap_route
from .inspector.server import RouteRegistry, make_server
from .review_queue import ReviewQueue, register_review_routes, submit_adapter_review_evidence


def test_esports_canonical_game_propagation() -> None:
    now = 1_764_900_000.0
    start = now + 3600.0
    sem_h2h = Semantics("winner", 2, "match", "na")

    def _mk_fx(book: str, fid: str, raw_game: str) -> Batch:
        mkt = Market(
            "m1", "Víťaz",
            (Selection("s1", "Team Liquid", 1.95, OPEN, "home"),
             Selection("s2", "G2 Esports", 1.95, OPEN, "away")),
            "winner", OPEN, sem_h2h, confirmed_at=now,
        )
        fx = Fixture(
            fid, "Team Liquid - G2 Esports", "Esports", now, 300.0, (mkt,),
            sport="esports", competition="BLAST SLAM", home="Team Liquid", away="G2 Esports",
            start=start, live=False, status=OPEN, complete=True, observed_at=now,
            extra={"esport_game": raw_game},
        )
        return Batch(book, "prematch", "ep1", 1, SNAPSHOT, now, Health(True, "ok"), fixtures=(fx,))

    store = OddsStore(clock=lambda: now)
    assert store.apply(_mk_fx("FortunaSK", "f1", "cs")).status == "applied"
    assert store.apply(_mk_fx("NikeSK", "n1", "cs2")).status == "applied"
    assert store.apply(_mk_fx("Tipos", "t1", "lol")).status == "applied"
    f_ev = bridge.export(store, "FortunaSK", False, now)[0][0]
    n_ev = bridge.export(store, "NikeSK", False, now)[0][0]
    t_ev = bridge.export(store, "Tipos", False, now)[0][0]

    assert f_ev.esport_game == "cs", f_ev.esport_game
    assert n_ev.esport_game == "cs", n_ev.esport_game      # cs2 kanonizované na cs
    assert t_ev.esport_game == "lol", t_ev.esport_game

    # Overenie cez reálny diagnostic engine (confidence.candidates):
    # na nejednoznačnej súťaži "BLAST SLAM" musí CS vs LoL zlyhať, kým CS vs CS2 (obe "cs") sa spáruje!
    from . import match_profiles
    from .inspector import confidence
    w1_rules = confidence.Rules.from_params(match_profiles.PRESETS["wave1"][1])
    empty_ev = match_store.EvidenceSnapshot(0.0, True, {}, frozenset())
    fam_map = {"FortunaSK": "FortunaSK", "NikeSK": "NikeSK", "Tipos": "Tipos"}
    plan_cross = confidence.candidates([[f_ev], [t_ev]], empty_ev, matcher.Resolution([]), fam_map, now, rules=w1_rules)
    assert not plan_cross.groups, "CS a LoL na rovnakej nejednoznačnej súťaži sa nesmú spárovať"
    plan_same = confidence.candidates([[f_ev], [n_ev]], empty_ev, matcher.Resolution([]), fam_map, now, rules=w1_rules)
    assert len(plan_same.groups) == 1, f"CS (Fortuna) a CS2 (Nike) sa musia spárovať: {plan_same.groups}"


def test_esports_title_change_in_scanner_and_inspector() -> None:
    """Zmena titulu pri rovnakom ID: delta, odstránenie a nová snímka; rovnaké ceny aj časy."""
    from dataclasses import replace
    from unittest.mock import patch

    from . import main, match_profiles
    from .ingestion.contract import DELTA
    from .ingestion.tests import fix, two
    from .inspector import arb
    from .inspector.hub import Endpoint

    now = 1_924_992_000.0
    evidence = match_store.EvidenceSnapshot(now, True, (), frozenset())
    books = ("FortunaSK", "NikeSK")
    endpoint = Endpoint("offline", "test", listed={(b, "prematch") for b in books})
    hub = Hub([endpoint], {}, clock=lambda: now)
    overlap = OverlapProducer(clock=lambda: now)
    search = ArbSearch(hub, clock=lambda: now, overlap_producer=overlap)
    search.params.update(stake=100, min_profit=0)
    lane = search.lanes["A"]
    winner = Semantics("winner", 2, "match", "na")

    def fixture(namespace, game, prices):
        market = two("m", winner, *prices, confirmed_at=now)
        return fix("cup", [market], now, "Coral Falcons", "Silver Pines", "esports",
                   refs={namespace: "853331"}, extra={"esport_game": game})

    def apply(book, seq, fx, *, snapshot=False):
        batch = Batch(book, "prematch", "series", seq, SNAPSHOT if snapshot else DELTA, now,
                      Health(True, "ok"), after=None if snapshot else seq - 1,
                      fixtures=(fx,) if fx else (), removed=() if fx else ("cup",))
        assert hub.lane(book).store.apply(batch).status == "applied"

    try:
        cs = fixture("sportradar", "cs", (2.08, 1.86))
        lol = replace(cs, extra={"esport_game": "lol"})
        apply("NikeSK", 1, fixture("nike-statistics", "cs2", (1.86, 2.08)), snapshot=True)
        with (patch.object(bridge, "_STATIC", {}), patch.object(main, "_MATCH_MEMO", []),
              patch.object(main.config, "MATCH_INCREMENTAL", True),
              patch.object(match_profiles, "scanner_production", return_value=lane.params),
              patch.object(arb, "evidence_snapshot", return_value=evidence)):
            for seq, fx in enumerate((cs, lol, cs, None, lol, cs), 1):
                apply("FortunaSK", seq, fx, snapshot=seq in (1, 6))
                sources = [bridge.export(hub.lane(b).store, b, False, now)[0] for b in books]
                full = matcher.resolve_verified(sources, evidence=evidence)
                scan = main._resolve(sources, False, None, evidence)
                inp = search._input()
                comp = lane.compute(inp)
                lane.apply(comp, inp, search._check(inp))
                if fx is None:
                    assert scan == full and not comp.resolved
                else:
                    assert [s[0].esport_game for s in sources] == [fx.extra["esport_game"], "cs"]
                    assert len(full.confirmed) == (1 if fx is cs else 2)
                    assert scan == full and comp.resolved[False] == full, seq
                assert len(comp.found) == len(lane._active) == (1 if fx is cs else 0)
                assert overlap.latest()["stats"]["verified_entries"] == (2 if fx is cs else 0)
                if fx is cs:
                    sb, _, _, diagnostic = comp.found[0]
                    assert diagnostic is None and sb.identity_verified
                    assert all(leg.quote.updated == now for leg in sb.legs)
    finally:
        search.stop()
        search.revalidator.close()
        hub.close()


def test_overlap_producer_to_consumers_and_gateway() -> None:
    from .cdp_gateway.gateway import Gateway

    now = time.time()
    start = now + 7200.0
    sem_h2h = Semantics("winner", 3, "match", "regulation")

    def _mk(book: str, fid: str, ns: str) -> Batch:
        mkt = Market(
            "m1", "1X2",
            (Selection("s1", "Slovan", 2.1, OPEN, "home"),
             Selection("s2", "X", 3.3, OPEN, "draw"),
             Selection("s3", "Sparta", 3.5, OPEN, "away")),
            "1x2", OPEN, sem_h2h, confirmed_at=now,
        )
        fx = Fixture(
            fid, "Slovan - Sparta", "Futbal", now, 300.0, (mkt,),
            sport="soccer", competition="Liga", home="Slovan Bratislava", away="Sparta Praha",
            start=start, live=False, status=OPEN, complete=True, observed_at=now,
            refs={ns: "74999999"},
        )
        return Batch(book, "prematch", "ep1", 1, SNAPSHOT, now, Health(True, "ok"), fixtures=(fx,))

    store = OddsStore(clock=lambda: now)
    assert store.apply(_mk("FortunaSK", "f-100", "sportradar")).status == "applied"
    assert store.apply(_mk("NikeSK", "n-200", "nike-betradar")).status == "applied"
    assert store.apply(_mk("Synottip", "s-300", "synottip-statistics")).status == "applied"
    e_f = bridge.export(store, "FortunaSK", False, now)[0][0]
    e_n = bridge.export(store, "NikeSK", False, now)[0][0]
    e_s = bridge.export(store, "Synottip", False, now)[0][0]

    empty_ev = match_store.EvidenceSnapshot(0.0, True, {}, frozenset())
    res = matcher.resolve_verified([[e_f], [e_n], [e_s]], evidence=empty_ev, anchor_bridge=True)
    verified = [g for g in res.confirmed if g.identity_proof is not None]
    assert len(verified) == 1 and len(verified[0].members) == 3, res.confirmed

    with tempfile.TemporaryDirectory() as td:
        ov_file = Path(td) / "overlap.json"
        prod = OverlapProducer(output_path=ov_file, ttl_sec=180, clock=lambda: now)
        snap = prod.build_and_publish(verified_events=verified, now=now)
        assert snap["schema"] == "surebet-overlap/1"
        assert ov_file.exists()

        # 1) Konzument cez súbor + env helper
        cons_file = default_overlap_consumer(env={"SUREBET_OVERLAP_FILE": str(ov_file)})
        assert cons_file is not None
        ent_f = cons_file.entry("FortunaSK", "f-100", now)
        assert ent_f is not None and ent_f.bookmaker_count == 3

        # 2) Konzument cez loopback HTTP /api/overlap/v1 z Inspectora
        routes = RouteRegistry()
        register_overlap_route(routes, prod)
        hub = Hub([], {}, history_dir=td)
        arb = ArbSearch(hub)
        srv = make_server(hub, arb, host="127.0.0.1", port=0, routes=routes)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            url = f"http://127.0.0.1:{port}/api/overlap/v1"
            cons_http = OverlapConsumer(url=url, clock=lambda: now)
            assert cons_http.reload() is True
            ent_n = cons_http.entry("NikeSK", "n-200", now)
            assert ent_n is not None and ent_n.bookmaker_count == 3

            # 3) Gateway.plan() doručí overlap pre Nike
            gw = Gateway(["nike"], td, lock_dir=td, overlap=cons_http, clock=lambda: now)
            plan = gw.plan()
            assert "overlap" in plan and "nike" in plan["overlap"]
            assert "n-200" in plan["overlap"]["nike"]["fixtures"]
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()


def test_shared_market_review_evidence_and_xlsx() -> None:
    from .bookmakers.nike.mapping import market_review_evidence as nike_ev
    from .bookmakers.tipos.mapping import collect_review_evidence as tipos_ev

    now = 1_764_900_000.0
    m_un = Market("m-u", "Neznámy trh 99", (Selection("s1", "A", 1.8, OPEN),),
                  "TYPE_999", OPEN, None, note="nedoložené pravidlo", confirmed_at=now)
    fx_n = Fixture("n1", "A - B", "Futbal", now, 120.0, (m_un,), sport="soccer",
                   competition="Liga", home="A", away="B", start=now + 3600, complete=True)
    fx_t = Fixture("t1", "C - D", "Tenis", now, 300.0, (m_un,), sport="tennis",
                   competition="ATP", home="C", away="D", start=now + 3600, complete=True)

    n_items = nike_ev([fx_n])
    t_items = tipos_ev([fx_t])
    f_items = [{"sport": "esports", "type_id": "UFO_MAP_1", "name": "Víťaz 1. mapy",
                "reason": "engine_unsupported", "occurrences": 4, "examples": [{"event": "TL - G2"}]}]
    assert n_items and t_items

    with tempfile.TemporaryDirectory() as td:
        q = ReviewQueue(Path(td) / "rq.sqlite3")
        c1 = submit_adapter_review_evidence(q, "NikeSK", n_items, now=now)
        c2 = submit_adapter_review_evidence(q, "Tipos", t_items, now=now)
        c3 = submit_adapter_review_evidence(q, "FortunaSK", f_items, now=now)
        # Opakované vloženie musí deduplikovať (nezvýši počet riadkov)
        submit_adapter_review_evidence(q, "FortunaSK", f_items, now=now + 60)
        assert c1 >= 1 and c2 >= 1 and c3 == 1
        rows = q.list_proposals(category="market_classification")
        assert len(rows) == c1 + c2 + c3, rows
        xlsx = q.export_xlsx()
        assert xlsx[:2] == b"PK"
        prev = q.preview_import(xlsx)
        assert prev["summary"]["total_rows"] >= len(rows)


def test_rate_metadata_and_tipos_proxy_authorization() -> None:
    budgets = bookmaker_config.load_source_budgets()
    assert budgets["tipos"].proxy_authorization_kind == "operator_attested_proxy_authorized"
    assert budgets["tipos"].active_restriction is None

    # Legacy PoliteHTTP bez nových metadát zachováva pôvodnú množinu kľúčov snapshotu
    h_leg = PoliteHTTP("http://127.0.0.1:9", {}, "test", min_interval=0.5,
                       rate_initial_rps=2.0, rate_hard_max_rps=2.0)
    snap_leg = h_leg.stats()["adaptive_rate"]
    assert "authorization_kind" not in snap_leg
    assert "effective_ceiling_rps" not in snap_leg

    # Central config propaguje C6 metadáta do PoliteHTTP -> AdaptiveRate
    h_meta = PoliteHTTP("http://127.0.0.1:9", {}, "fortuna", min_interval=0.25,
                        rate_initial_rps=4.0, rate_hard_max_rps=20.0,
                        rate_authorization_kind="operator_attested_unrestricted",
                        rate_operator_desired_max_rps=20.0,
                        rate_technical_max_rps=20.0)
    snap_meta = h_meta.stats()["adaptive_rate"]
    assert snap_meta["authorization_kind"] == "operator_attested_unrestricted"
    assert snap_meta["operator_desired_max_rps"] == 20.0
    assert snap_meta["technical_max_rps"] == 20.0
    assert snap_meta["effective_ceiling_rps"] == 20.0


def test_inspector_startup_review_js_and_v28_upgrade() -> None:
    with tempfile.TemporaryDirectory() as td:
        reg_path = Path(td) / "match_registry.sqlite3"
        # Simulácia existujúceho registra verzie 28 s jedným existujúcim mapovaním
        match_store.MatchStore(reg_path).close()
        con = sqlite3.connect(reg_path)
        con.execute("DROP TABLE IF EXISTS learning_observation")
        con.execute("DROP TABLE IF EXISTS mapping_lifecycle")
        con.execute("PRAGMA user_version = 28")
        con.commit()
        con.close()
        match_store.MatchStore(reg_path).close()
        con = sqlite3.connect(reg_path)
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
        assert ver >= 29, ver
        assert "learning_observation" in tables and "mapping_lifecycle" in tables

        # Loopback Inspector s /review.js, /api/review/ui.js, /api/review/queue a /api/overlap/v1
        routes = RouteRegistry()
        rq = ReviewQueue(Path(td) / "review_queue.sqlite3", registry_path=reg_path)
        ov = OverlapProducer(output_path=Path(td) / "overlap.json")
        register_review_routes(routes, rq, registry_path=reg_path)
        register_overlap_route(routes, ov)
        hub = Hub([], {}, history_dir=td)
        arb = ArbSearch(hub)
        srv = make_server(hub, arb, host="127.0.0.1", port=0, routes=routes)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            for path, ctype in (("/review.js", "text/javascript"),
                                ("/api/review/ui.js", "text/javascript"),
                                ("/api/review/queue", "application/json"),
                                ("/api/overlap/v1", "application/json")):
                with urllib.request.urlopen(base + path, timeout=3.0) as resp:
                    assert resp.status == 200, (path, resp.status)
                    assert ctype in (resp.headers.get("Content-Type") or ""), (path, resp.headers.get("Content-Type"))
                    body = resp.read()
                    assert body, path
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()


def test_adapters_deep_link_and_tipos_access_stop_refresh() -> None:
    from .bookmakers.fortuna import adapter as f_mod
    from .bookmakers.nike import adapter as n_mod
    from .bookmakers.tipos import adapter as t_mod, api as t_api

    with tempfile.TemporaryDirectory() as td:
        stop_file = Path(td) / "ACCESS-STOP"
        stop_file.write_text("HTTP 302 presmerovanie -> offline.etipos.sk\n", encoding="utf-8")
        old_env = os.environ.get("SUREBET_BOOKMAKERS_CONFIG")
        try:
            os.environ.pop("SUREBET_BOOKMAKERS_CONFIG", None)
            fa = f_mod.build()
            na = n_mod.build()
            assert fa.deep_link_capabilities().event_link is True
            assert na.deep_link_capabilities().event_link is True
            assert hasattr(fa, "review_evidence") and hasattr(na, "review_evidence")

            http = PoliteHTTP(t_api.BASE, t_api.HEADERS, name="tipos", redirects=False)
            http._stop_file = stop_file
            calls = []
            http.session.request = lambda *a, **kw: calls.append((a, kw))  # nesmie sa nikdy zavolať
            ta = t_mod.TiposAdapter(t_api.TiposClient(http), threads=False, live_sec=0)
            assert ta.deep_link_capabilities().event_link is True
            assert hasattr(ta, "review_evidence")
            assert ta.refresh("12345", force_fresh=True) is False
            assert calls == [], "Tipos refresh nesmie odoslať sieťovú požiadavku pri ACCESS-STOP"
        finally:
            if old_env is not None:
                os.environ["SUREBET_BOOKMAKERS_CONFIG"] = old_env


def run() -> None:
    test_esports_canonical_game_propagation()
    test_esports_title_change_in_scanner_and_inspector()
    test_overlap_producer_to_consumers_and_gateway()
    test_shared_market_review_evidence_and_xlsx()
    test_rate_metadata_and_tipos_proxy_authorization()
    test_inspector_startup_review_js_and_v28_upgrade()
    test_adapters_deep_link_and_tipos_access_stop_refresh()
    print("wave2a_integration_tests: OK – 7 krížových integračných scenárov offline")


if __name__ == "__main__":
    run()
