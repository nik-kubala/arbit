"""Wave 2B — Fokusované krížové integračné testy (100 % offline, 0 živých dopytov na stávkovky).

Overuje všetky novo dopojené časti Wave 2B:
1. End-to-end revalidácia kurzov (Inspector + Gateway/export + zberač + Scanner Runner.refresh + deduplikácia + ochrana pred slučkami).
2. Manuálne hlásenie "Incorrect match" v Inspectore (UI/API + Review Queue + blokovanie auto-učenia len pre daný pár + XLSX export/import).
3. Zosúladenie dôkazov z Fortuny, Niké a Tiposu do Review Queue.
4. 3-stavová kompatibilita vyhodnotenia (compatible / unknown s upozornením / incompatible) a ROI >= 20 % review + vynútená revalidácia.
5. Stupňovaná 1X2/DC konzistencia Niké (varovanie + revalidácia bez potlačenia vs. prísne pozastavenie pri hrubom rozpore).
6. Nezávislá per-bookmaker fail-closed proxy konfigurácia (Python PoliteHTTP, Inspector API, Tipos oprávnenie + ACCESS-STOP).
7. Centralizované notifikácie výpadkov iba v Inspectore (10-min prah, deduplikácia, ACCESS-STOP, obnova, bez Telegramu).
8. Oprava publikovania overlap snapshotu (Wave 1 `comp.sbs`/`p.groups` defekt) a výkonnostný benchmark Inspectora.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from . import config, consistency, match_store, matcher, review_xlsx, settlement
from .bookmakers.nike import mapping as nike_mapping
from .bookmakers.tipos import adapter as tipos_adapter
from .ingestion import contract, freshness, overlap, refresh as refresh_mod, wire
from .ingestion.contract import Batch, Fixture, Health, Market, Selection, Semantics
from .ingestion.runtime import Runner
from .ingestion.store import OddsStore, SourceView
from .ingestion.transport import http as http_mod
from .ingestion.transport import proxy as proxy_mod
from .inspector import arb as arb_mod
from .inspector import hub as hub_mod
from .inspector import outages as outages_mod
from .inspector.ops import OpsMonitor, summarize as summarize_ops
from .inspector import overlap_export
from .inspector import revalidator as reval_mod
from .inspector import server as server_mod
from .models import Event, Leg, Quote, Surebet
from .review_queue import ReviewQueue, register_review_routes, sync_ops_review_evidence


def _http_json(url: str, *, method: str = "GET", payload=None, headers: dict | None = None,
               raw_bytes: bytes | None = None) -> tuple[int, bytes, dict]:
    from urllib.parse import urlparse
    u = urlparse(url)
    data = raw_bytes if raw_bytes is not None else (json.dumps(payload).encode("utf-8") if payload is not None else None)
    hdrs = {"Origin": f"{u.scheme}://{u.netloc}"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def _make_fixture(fid: str, home: str, away: str, *, now: float, start_at: float,
                  price_h: float, price_a: float, market_id: str = "m1",
                  sport: str = "tennis", comp: str = "ATP Test",
                  refs: dict | None = None, confirmed_at: float | None = None,
                  status: str = "open", extra: dict | None = None) -> Fixture:
    cat = now if confirmed_at is None else confirmed_at
    m = Market(
        id=market_id,
        name="Winner",
        type_id="winner",
        status=status,
        selections=(
            Selection(id=f"{market_id}:h", name=home, price=price_h, role="home", status=status),
            Selection(id=f"{market_id}:a", name=away, price=price_a, role="away", status=status),
        ),
        semantics=Semantics(family="winner", period="match", scope="na", way=2),
        observed_at=cat,
        confirmed_at=cat,
        extra=dict(extra or {}),
    )
    return Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw=sport,
        confirmed_at=cat,
        max_age=300.0,
        markets=(m,),
        sport=sport,
        competition=comp,
        home=home,
        away=away,
        start=start_at,
        live=False,
        status="open",
        refs=dict(refs or {}),
        url=f"https://example.test/match/{fid}",
    )


_SEQ = [0]


def _snap(bookmaker: str, source: str, fixtures: tuple[Fixture, ...], at: float) -> Batch:
    _SEQ[0] += 1
    return Batch(
        bookmaker=bookmaker,
        source=source,
        epoch="ep1",
        seq=_SEQ[0],
        kind=contract.SNAPSHOT,
        at=at,
        health=Health(True, "ok", (), 60.0),
        fixtures=fixtures,
    )


def _start_mock_export(stores: dict[tuple[str, str], OddsStore],
                       on_refresh) -> tuple[ThreadingHTTPServer, str]:
    """Lokálny HTTP export `/odds/v1/sources`, `/odds/v1/changes`, `/odds/v1/refresh`."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/odds/v1/sources":
                out = [{"bookmaker": bk, "source": src} for bk, src in stores]
                return self._send(200, out)
            if self.path.startswith("/odds/v1/changes"):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                bk, src = q["bookmaker"][0], q["source"][0]
                epoch = q.get("epoch", [None])[0]
                after_raw = q.get("after", [None])[0]
                after = int(after_raw) if after_raw is not None else None
                st = stores[(bk, src)]
                batch = st.changes(bk, src, epoch=epoch, after=after)
                if batch is None:
                    return self._send(404, {"error": "unknown_source"})
                return self._send(200, contract.to_json(batch))
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path == "/odds/v1/refresh":
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                req = refresh_mod.RefreshRequest.from_json(body)
                res = on_refresh(req)
                return self._send(200, res.to_json())
            return self._send(404, {"error": "not_found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_1_end_to_end_revalidation_and_settlement_and_high_roi():
    """Overenie: detekcia -> prioritný refresh -> prepočet -> confirmed/invalidated,
    deduplikácia, ochrana pred slučkou, 3-stavové vyhodnotenie a ROI >= 20 % review."""
    now = 1_760_000_000.0
    start = now + 3600.0
    t_box = [now]

    with tempfile.TemporaryDirectory() as td:
        reg_path = os.path.join(td, "reg.sqlite3")
        ms = match_store.MatchStore(reg_path)
        ms.close()
        rq = ReviewQueue(os.path.join(td, "review.sqlite3"), registry_path=reg_path)

        st_fortuna = OddsStore(clock=lambda: t_box[0])
        st_nike = OddsStore(clock=lambda: t_box[0])
        # Obe stávkovky majú zhodnú Sportradar kotvu -> overená identita
        # Ceny 40s staré (> 15s fresh_without_reval_sec) -> vyžadujú revalidáciu
        fx_f = _make_fixture("f1", "Novak Djokovic", "Jannik Sinner", now=now - 40.0, start_at=start,
                             price_h=2.20, price_a=1.70, refs={"sportradar": "9001"})
        fx_n = _make_fixture("n1", "Novak Djokovic", "Jannik Sinner", now=now - 40.0, start_at=start,
                             price_h=1.70, price_a=2.15, refs={"sportradar": "9001"})
        st_fortuna.apply(_snap("FortunaSK", "prematch", (fx_f,), now - 40.0))
        st_nike.apply(_snap("NikeSK", "prematch", (fx_n,), now - 40.0))

        refresh_calls: list[refresh_mod.RefreshRequest] = []
        mode = ["confirm"]

        def handle_refresh(req: refresh_mod.RefreshRequest) -> refresh_mod.RefreshResult:
            refresh_calls.append(req)
            t_cur = t_box[0]
            if mode[0] == "ack_only":
                return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                                 req.fixture_id, refresh_mod.STATUS_REFRESHED)
            if req.bookmaker == "FortunaSK":
                p_h = 2.18 if mode[0] == "confirm" else 1.50
                upd = _make_fixture("f1", "Novak Djokovic", "Jannik Sinner", now=t_cur, start_at=start,
                                    price_h=p_h, price_a=1.70, refs={"sportradar": "9001"})
                st_fortuna.apply(_snap("FortunaSK", "prematch", (upd,), t_cur))
                return refresh_mod.RefreshResult(
                    request_id=req.request_id, candidate_id=req.candidate_id,
                    bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                    status=refresh_mod.STATUS_REFRESHED, fixture_confirmed_at=t_cur,
                    markets={"m1": {"confirmed_at": t_cur}}, matched_requested_markets=True, matched_requested_selections=True,
                )
            p_a = 2.12 if mode[0] == "confirm" else 1.50
            upd = _make_fixture("n1", "Novak Djokovic", "Jannik Sinner", now=t_cur, start_at=start,
                                price_h=1.70, price_a=p_a, refs={"sportradar": "9001"})
            st_nike.apply(_snap("NikeSK", "prematch", (upd,), t_cur))
            return refresh_mod.RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=refresh_mod.STATUS_REFRESHED, fixture_confirmed_at=t_cur,
                markets={"m1": {"confirmed_at": t_cur}}, matched_requested_markets=True, matched_requested_selections=True,
            )

        export_srv, export_url = _start_mock_export(
            {("FortunaSK", "prematch"): st_fortuna, ("NikeSK", "prematch"): st_nike},
            handle_refresh,
        )
        _en = {"FortunaSK": hub_mod.BookmakerInfo("fortuna", "FortunaSK", "Fortuna", ""),
               "NikeSK": hub_mod.BookmakerInfo("nike", "NikeSK", "Niké", "")}
        try:
            hub = hub_mod.Hub([hub_mod.Endpoint(export_url, "test")], _en, clock=lambda: t_box[0],
                              history_dir=os.path.join(td, "hist"))
            hub.poll(hub.endpoints[0])
            ov_prod = overlap_export.OverlapProducer(output_path=os.path.join(td, "overlap.json"))
            reval = reval_mod.ArbRevalidator(hub, clock=lambda: t_box[0], review_queue=rq, auto_enabled=False)

            with patch.object(config, "MATCH_STORE_FILE", reg_path):
                arb = arb_mod.ArbSearch(hub, clock=lambda: t_box[0], overlap_producer=ov_prod,
                                        revalidator=reval, review_queue=rq, registry_path=reg_path)
                arb.running = True
                arb.run_once()

                # Overenie opravy Wave 1 bugu: OverlapProducer skutočne publikoval snapshot!
                snap = ov_prod.latest()
                assert snap is not None and snap["schema"] == overlap.SCHEMA
                assert len(snap["books"]) >= 1

                opps = arb.lanes["A"].view(True)
                assert len(opps) == 1, f"expected 1 opp, got {len(opps)}"
                opp = opps[0]
                assert opp["revalidation"]["status"] == "detected"

                # 3-stavová kompatibilita vyhodnotenia: tenis H2H medzi FortunaSK+NikeSK je neoverený ->
                # nesmie byť skrytý, musí mať jasné upozornenie a actionable=False!
                assert opp["settlement_status"] == "unknown"
                assert opp["settlement_warning"] == "Potentially incompatible settlement rules"
                assert opp["settlement_warning_reason"]
                assert opp["actionable"] is False

                # 1A: Plná E2E revalidácia. Táto detekcia je provisional (prov: kľúč, unknown
                # settlement) -> čerstvé exact-repriced ceny sú odhad, nikdy garancia
                # (MathVerify #6): estimated, observed ROI 6.82 %, bez confirmed stakes.
                res = arb.revalidate_opportunity(opp["key"], force=True)["revalidation"]
                assert res["status"] == "estimated" and res["reason"] == "fresh_estimate_not_guaranteed", res
                assert res.get("confirmed_profit") is None and res.get("guarantee_verified") is False, res
                observed = res.get("estimated_profit") if res.get("estimated_profit") is not None else res.get("observed_profit")
                assert observed is not None and abs(observed - 6.82) < 0.1, res
                assert len(refresh_calls) == 2

                # 1B: Ochrana pred slučkami + fresh_enough: druhé trigger() s rovnakými cenami v cooldown NEVOLÁ refresh
                before_calls = len(refresh_calls)
                reval.revalidate_sync(opp, None, now=t_box[0] + 2.0, force=False)
                assert len(refresh_calls) == before_calls, "fresh_enough/cooldown must avoid redundant refresh"

                # Čerstvý trh nestačí: iný výber s identickou cenou nesmie potvrdiť túto nohu.
                other = {**opp, "key": "missing-exact-leg",
                         "legs": [{**opp["legs"][0], "selection_id": "missing"}, *opp["legs"][1:]]}
                failed = reval.revalidate_sync(other, arb.lanes["A"]._active[opp["key"]][0], now=t_box[0])
                assert failed["status"] == "invalidated" and "selection_removed" in failed["reason"], failed
                # HTTP ACK bez nového pozorovania nesmie potvrdiť včerajšiu (hoci stále mladú) cenu.
                mode[0] = "ack_only"
                t_box[0] += 1
                ack_only = arb.revalidate_opportunity(opp["key"], force=True)["revalidation"]
                assert ack_only["status"] == "invalidated", ack_only

                # 1C: Pokles kurzu pri force revalidácii -> invalidated!
                mode[0] = "drop"
                t_box[0] += 30.0
                res2 = arb.revalidate_opportunity(opp["key"], force=True)["revalidation"]
                assert res2["status"] == "invalidated", res2
                assert (res2["reason"] or "").startswith("profit_dropped"), res2

                # 1D: High-ROI (>= 20 %) -> automaticky do Review Queue + vynútená revalidácia aj pri čerstvých nohách
                mode[0] = "confirm"
                t_box[0] += 30.0
                fx_f_hi = _make_fixture("f1", "Novak Djokovic", "Jannik Sinner", now=t_box[0], start_at=start,
                                        price_h=2.45, price_a=1.68, refs={"sportradar": "9001"})
                fx_n_hi = _make_fixture("n1", "Novak Djokovic", "Jannik Sinner", now=t_box[0], start_at=start,
                                        price_h=1.68, price_a=2.45, refs={"sportradar": "9001"})
                st_fortuna.apply(_snap("FortunaSK", "prematch", (fx_f_hi,), t_box[0]))
                st_nike.apply(_snap("NikeSK", "prematch", (fx_n_hi,), t_box[0]))
                hub.poll(hub.endpoints[0])
                arb.run_once()
                hi_opp = arb.lanes["A"].view(True)[0]
                assert hi_opp["high_roi_review"] is True
                assert "high_roi_review" in hi_opp["anomalies"]["reasons"]
                calls_before = len(refresh_calls)
                # Hoci sú ceny 0s staré, ROI = 50% >= 20% MUSÍ vynútiť refresh a zapísať do Review Queue!
                reval.revalidate_sync(hi_opp, arb.lanes["A"]._active[hi_opp["key"]][0], now=t_box[0], force=False)
                assert len(refresh_calls) == calls_before + 2
                anoms = rq.list_proposals(category="odds_anomaly")
                assert len(anoms) == 1 and "high_roi_review" in anoms[0]["reason"]

                reval.close()
                hub.close()
        finally:
            export_srv.shutdown()

        # 1E: Scanner Runner.refresh(req) jednovolanie
        from types import SimpleNamespace
        class _DummyAdapter:
            info = SimpleNamespace(bookmaker="FortunaSK", sources=("prematch",), family="fortuna")
            def __init__(self):
                self.calls = 0
            def start(self): pass
            def stop(self): pass
            def collect(self): return []
            def refresh(self, fid, *, market_ids=None, deadline_ms=None, force_fresh=False):
                self.calls += 1
                return refresh_mod.RefreshResult(
                    request_id="", candidate_id=None, bookmaker="FortunaSK", fixture_id=fid,
                    status=refresh_mod.STATUS_REFRESHED, fixture_confirmed_at=now,
                    markets={"m1": {"confirmed_at": now}},
                )

        da = _DummyAdapter()
        st_r = OddsStore(clock=lambda: now)
        st_r.apply(_snap("FortunaSK", "prematch", (fx_f,), now - 40.0))
        runner = Runner(da, st_r)
        rr = runner.refresh(refresh_mod.RefreshRequest(bookmaker="FortunaSK", fixture_id="f1", market_ids=("m1",)))
        assert rr.ok and da.calls == 1


def test_2_incorrect_match_and_review_queue_and_xlsx_roundtrip():
    """Overenie: klik 'Incorrect match' cez HTTP API -> pair override -> blokovanie auto-učenia
    len pre tento pár -> XLSX export -> úprava -> preview -> apply + sync dôkazov všetkých šiestich
    zdrojov (FortunaSK, NikeSK, Stake, Tipos, Synottip, TipsportSK) do Review Queue."""
    now = 1_760_000_000.0
    start = now + 7200.0

    with tempfile.TemporaryDirectory() as td:
        reg_path = os.path.join(td, "reg.sqlite3")
        ms = match_store.MatchStore(reg_path)
        ms.close()
        rq = ReviewQueue(os.path.join(td, "review.sqlite3"), registry_path=reg_path)

        st_f = OddsStore(clock=lambda: now)
        st_n = OddsStore(clock=lambda: now)
        fx_f1 = _make_fixture("f_bad", "Slovan Bratislava", "Spartak Trnava", now=now, start_at=start,
                              price_h=2.20, price_a=1.70, sport="tennis", comp="ATP Test",
                              refs={"sportradar": "7001"})
        fx_n1 = _make_fixture("n_bad", "Slovan Bratislava", "Spartak Trnava", now=now, start_at=start,
                              price_h=1.70, price_a=2.20, sport="tennis", comp="ATP Test",
                              refs={"sportradar": "7001"})
        fx_f2 = _make_fixture("f_ok", "Zilina", "Kosice", now=now, start_at=start + 600,
                              price_h=2.20, price_a=1.70, sport="tennis", comp="ATP Test",
                              refs={"sportradar": "7002"})
        fx_n2 = _make_fixture("n_ok", "Zilina", "Kosice", now=now, start_at=start + 600,
                              price_h=1.70, price_a=2.20, sport="tennis", comp="ATP Test",
                              refs={"sportradar": "7002"})
        st_f.apply(_snap("FortunaSK", "prematch", (fx_f1, fx_f2), now))
        st_n.apply(_snap("NikeSK", "prematch", (fx_n1, fx_n2), now))

        export_srv, export_url = _start_mock_export(
            {("FortunaSK", "prematch"): st_f, ("NikeSK", "prematch"): st_n},
            lambda req: refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                                  refresh_mod.STATUS_FRESH_ENOUGH, fixture_confirmed_at=now),
        )
        _en = {"FortunaSK": hub_mod.BookmakerInfo("fortuna", "FortunaSK", "Fortuna", ""),
               "NikeSK": hub_mod.BookmakerInfo("nike", "NikeSK", "Niké", "")}
        try:
            hub = hub_mod.Hub([hub_mod.Endpoint(export_url, "test")], _en, clock=lambda: now,
                              history_dir=os.path.join(td, "hist"))
            hub.poll(hub.endpoints[0])
            routes = server_mod.RouteRegistry()
            register_review_routes(routes, rq, registry_path=reg_path)
            with patch.object(config, "MATCH_STORE_FILE", reg_path):
                arb = arb_mod.ArbSearch(hub, clock=lambda: now, review_queue=rq, registry_path=reg_path)
                arb.revalidator.auto_enabled = False
                arb.running = True
                arb.run_once()
                opps = arb.lanes["A"].view(True)
                assert len(opps) == 2

                srv = server_mod.make_server(hub, arb, "127.0.0.1", 0, routes=routes)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    bad_opp = next(o for o in opps if any(l["fixture"] == "f_bad" for l in o["legs"]))
                    code, body, _ = _http_json(
                        f"{base}/api/arb/incorrect-match", method="POST",
                        payload={"key": bad_opp["key"], "reason": "B-team vs A-team"},
                    )
                    assert code == 200, (code, body)
                    res = json.loads(body)
                    assert res["ok"] is True and res["override_recorded"] is True and res["review_id"]

                    # 2A: Prípad je v Review Queue so všetkými natívnymi detailmi
                    props = rq.list_proposals(category="identity")
                    assert len(props) == 1
                    assert props[0]["native_identifiers"]["pair_key"] == "FortunaSK:f_bad|NikeSK:n_bad"

                    # 2B: Znova spusti arb -> zlý pár zmizol, ale nesúvisiaci pár (Zilina vs Kosice) OSTÁVA!
                    arb.run_once()
                    active_after = [o for o in arb.lanes["A"].view(True) if o["state"] == "active"]
                    assert len(active_after) == 1
                    assert all(l["fixture"] in ("f_ok", "n_ok") for l in active_after[0]["legs"])

                    # 2C: Automatické učenie (`observe_cross_book_events`) NESMIE znova vytvoriť zamietnutý pár!
                    evs_f, _ = hub.export("FortunaSK", False, now)
                    evs_n, _ = hub.export("NikeSK", False, now)
                    bad_f = [e for e in evs_f if e.id == "FortunaSK:f_bad"]
                    bad_n = [e for e in evs_n if e.id == "NikeSK:n_bad"]
                    learned = match_store.observe_cross_book_events(reg_path, [bad_f, bad_n], now=now)
                    assert learned["observations"] == 0, f"denied pair must not be re-learned: {learned}"

                    # 2D: Sync market_review dôkazov všetkých šiestich zdrojov do Review Queue.
                    # Tvary zodpovedajú produkcii: fortuna/tipos = ops-file ingest_status.json
                    # (reálny OpsMonitor._status_file -> summary.adapter_review -> sync),
                    # nike/stake/synottip/tipsport = stránky brány (sites.<site>.package.market_review
                    # po summarize). Riadok `raw` simuluje generický HTTP status vzdialeného
                    # runtime kolektora a zároveň overí dedup cez kanonické meno v rámci prechodu.
                    def _ingest_file(key: str, review_rows: list) -> str:
                        path = os.path.join(td, f"ingest_status_{key}.json")
                        with open(path, "w", encoding="utf-8") as fh:
                            json.dump({"updated": now, "bookmakers": {key: {
                                "adapter": {"market_review": review_rows},
                                "coverage": [], "export": {}, "collect_errors": 0}}}, fh)
                        return path

                    fortuna_rows = [
                        {"sport_raw": "1", "sport": "football", "type_id": "ufo:mtyp:00-lq", "period": "match",
                         "raw_name": "Hráč dá gól", "raw_labels": ["Hráč dá gól – áno", "Hráč dá gól – nie"],
                         "occurrences": 12, "reason": "unclassified"}]
                    tipos_rows = [
                        {"sport_raw": "Tenis", "sport": "tennis", "game_id": "999", "period_hint": "set",
                         "raw_name": "Špeciál", "occurrences": 5, "reason": "unclassified"}]
                    monitor = OpsMonitor([], ops_files=[
                        ("fortuna", _ingest_file("fortuna", fortuna_rows)),
                        ("tipos", _ingest_file("tipos", tipos_rows))], clock=lambda: now)
                    monitor.poll_once()
                    ops_file_rows = [r for r in monitor.snapshot() if r.get("reachable")]
                    assert len(ops_file_rows) == 2, ops_file_rows
                    assert all(r["summary"].get("adapter_review") for r in ops_file_rows), ops_file_rows

                    ops_snap = {"ops": ops_file_rows + [
                        {"name": "gateway", "reachable": True, "summary": summarize_ops({
                            "schema": "surebet-collector-status/1", "sites": {
                                "nike": {"bookmaker": "NikeSK", "package": {"market_review": [
                                    {"sport_raw": "ice-hockey", "sport": "hockey", "type_id": "2510",
                                     "sample_names": ["SO Total"], "count": 7, "reason": "ambiguous"}
                                ]}},
                                "stake": {"bookmaker": "Stake", "package": {"market_review": [
                                    {"sport_raw": "soccer", "sport": "soccer", "type_id": "extra",
                                     "sample_names": ["Strely"], "count": 2}
                                ]}},
                                "synottip": {"bookmaker": "Synottip", "package": {"market_review": [
                                    {"sport_raw": "Hokej", "sport": "hockey", "type_id": "102",
                                     "period_hint": "tretina", "sample_names": ["Strely na bránu"],
                                     "count": 3, "reason": "shootout_settlement_unknown",
                                     "examples": [{"fixture_id": "771", "market_id": "102-1"}]}
                                ]}},
                                "tipsport": {"bookmaker": "TipsportSK", "package": {"market_review": [
                                    {"sport_raw": "tenis", "sport": "tennis", "type_id": "es-88",
                                     "native_type_id": "es-88", "native_event_id": "9201", "native_market_id": "m-5",
                                     "sample_names": ["Počet es"], "occurrences": 4, "reason": "unclassified",
                                     "dedup_key": "market_classification:TipsportSK:tenis:es-88:unclassified"}
                                ]}},
                            }})},
                        # Generický HTTP status vzdialeného runtime kolektora (`summary.raw`,
                        # vnorené bookmakers.<key>.adapter): producent tipos je už syncnutý z ops-file,
                        # takže sa v tomto prechodu nezapočíta – overuje dedup cez kanonické meno.
                        {"name": "tipos-remote", "reachable": True, "summary": {"schema": None, "raw": {
                            "updated": now, "bookmakers": {"tipos": {"adapter": {
                                "market_review": [
                                    {"sport_raw": "Tenis", "sport": "tennis", "game_id": "999", "period_hint": "set",
                                     "raw_name": "Špeciál", "occurrences": 5, "reason": "unclassified"}
                                ]}},
                        }}}},
                    ]}
                    n_synced = sync_ops_review_evidence(ops_snap, rq, now=now)
                    assert n_synced == 6, n_synced   # 6 zdrojov; duplicitný tipos z `raw` sa v prechodu nezapočíta
                    mc = rq.list_proposals(category="market_classification")
                    assert {r["bookmaker"] for r in mc} == {
                        "FortunaSK", "NikeSK", "Stake", "Tipos", "Synottip", "TipsportSK"}, mc

                    # 2D2: Natívne identifikátory a označenia prešli do fronty aj do XLSX exportu
                    by_book = {r["bookmaker"]: r for r in mc}
                    assert by_book["Synottip"]["native_identifiers"]["period"] == "tretina"
                    assert by_book["Synottip"]["native_identifiers"]["sport_raw"] == "Hokej"
                    assert by_book["TipsportSK"]["native_identifiers"]["native_event_id"] == "9201"
                    assert by_book["TipsportSK"]["native_identifiers"]["sport_raw"] == "tenis"
                    assert "Počet es" in (by_book["TipsportSK"]["raw_labels"].get("sample_names") or [])
                    assert "labels" in by_book["FortunaSK"]["raw_labels"], by_book["FortunaSK"]["raw_labels"]
                    assert by_book["NikeSK"]["raw_labels"]["sample_names"] == ["SO Total"]
                    assert by_book["Synottip"]["fixture_examples"] and \
                        by_book["Synottip"]["fixture_examples"][0]["fixture_id"] == "771"

                    # 2D3: Opakovaný sync = zoskupenie podľa stabilného dedup_key (žiadne nové riadky)
                    n_again = sync_ops_review_evidence(ops_snap, rq, now=now + 30)
                    assert n_again == 6
                    mc2 = rq.list_proposals(category="market_classification")
                    assert len(mc2) == len(mc)
                    tip_row = {r["bookmaker"]: r for r in mc2}["TipsportSK"]
                    assert tip_row["observation_count"] == 2, tip_row   # dedup cez adaptérom dodaný dedup_key

                    # 2E: XLSX export -> rozhodnutie operátora -> preview -> apply (idempotentné + audit)
                    code, xlsx_bytes, _ = _http_json(f"{base}/api/review/export.xlsx?status=pending")
                    assert code == 200 and xlsx_bytes[:2] == b"PK"
                    rows = review_xlsx.parse_proposals_xlsx(xlsx_bytes)
                    assert len(rows) >= 1

                    # XLSX nesie natívne doklady (reviewer rozhoduje podľa nich), nie len preložené mená
                    nat_xlsx = {json.loads(r["native_identifiers"]).get("type_id"): r
                                for r in rows if r.get("category") == "market_classification"}
                    assert "es-88" in nat_xlsx and "102" in nat_xlsx, list(nat_xlsx)
                    assert json.loads(nat_xlsx["es-88"]["native_identifiers"]).get("sport_raw") == "tenis"
                    rows[0]["decision"] = "reject"
                    rows[0]["reviewer_notes"] = "Overene operatorom"
                    edited_xlsx = review_xlsx.export_proposals_xlsx(rows)

                    code_p, body_p, _ = _http_json(
                        f"{base}/api/review/import/preview", method="POST", raw_bytes=edited_xlsx,
                    )
                    assert code_p == 200, body_p
                    prev = json.loads(body_p)
                    assert prev["summary"]["valid"] >= 1
                    fhash = prev["import_hash"]
                    def db_contents():
                        snapshots = []
                        for path in (os.path.join(td, "review.sqlite3"), reg_path):
                            with closing(sqlite3.connect(path)) as con:
                                snapshots.append(tuple(con.iterdump()))
                        return snapshots

                    apply_url = f"{base}/api/review/import/apply"
                    before = db_contents()
                    for query, workbook, reason in (
                        ("confirm=1", edited_xlsx, "expected_hash_required"),
                        ("confirm=1&expected_hash=", edited_xlsx, "expected_hash_required"),
                        (f"expected_hash={fhash}", edited_xlsx, "confirm"),
                        (f"confirm=0&expected_hash={fhash}", edited_xlsx, "confirm"),
                        ("confirm=1&expected_hash=" + "0" * 64, edited_xlsx, "import_hash_mismatch"),
                        (f"confirm=1&expected_hash={fhash}", xlsx_bytes, "import_hash_mismatch"),
                    ):
                        status, body, _ = _http_json(f"{apply_url}?{query}", method="POST", raw_bytes=workbook)
                        assert status == 400 and reason in json.loads(body)["error"], (status, body)
                        assert db_contents() == before, query

                    code_a, body_a, _ = _http_json(
                        f"{base}/api/review/import/apply?confirm=1&author=operator&expected_hash={fhash}",
                        method="POST", raw_bytes=edited_xlsx,
                    )
                    assert code_a == 200, body_a
                    applied = json.loads(body_a)
                    assert applied["applied"] >= 1
                    assert len(rq.audit_log(limit=10)) >= 1
                    after = db_contents()
                    status, body, _ = _http_json(
                        f"{apply_url}?confirm=1&expected_hash={fhash}", method="POST", raw_bytes=edited_xlsx)
                    replay = json.loads(body)
                    assert status == 200 and replay["idempotent_replay"] and replay["applied"] == 0, replay
                    assert db_contents() == after
                finally:
                    srv.shutdown()
                    hub.close()
        finally:
            export_srv.shutdown()


def test_3_nike_dc_1x2_graded_consistency():
    """Overenie: mierna odchýlka 1X2/DC (4–8 pp) dáva varovanie + needs_revalidation bez potlačenia;
    hrubý rozpor (>8 pp alebo self-arb) pozastaví staršiu polovicu."""
    now = 1_760_000_000.0
    m_1x2_old = Market(
        id="b1", name="Zápas", type_id="1", status="open",
        selections=(
            Selection(id="s1", name="1", price=2.20, role="home", status="open"),
            Selection(id="sx", name="X", price=3.40, role="draw", status="open"),
            Selection(id="s2", name="2", price=3.10, role="away", status="open"),
        ),
        semantics=Semantics(family="winner", period="match", scope="regulation", way=3),
        observed_at=now - 60.0, confirmed_at=now - 60.0,
    )
    # 3A: Mierna odchýlka (~5.9 pp: P(1+X)=0.7486 vs 1/1.45=0.6897 -> 5.89 pp, bez self-arb)
    m_dc_mod = Market(
        id="b1/double", name="Dvojitá šanca", type_id="2", status="open",
        selections=(
            Selection(id="s1x", name="1X", price=1.22, role="1X", status="open"),
            Selection(id="s12", name="12", price=1.32, role="12", status="open"),
            Selection(id="sx2", name="X2", price=1.65, role="X2", status="open"),
        ),
        semantics=Semantics(family="double_chance", period="match", scope="regulation", way=3),
        observed_at=now - 60.0, confirmed_at=now - 60.0,
    )
    # Nový zoznam obnoví 1X2 v t=now -> DC je staršie (t=now-60)
    m_1x2_new = Market(
        id="b1", name="Zápas", type_id="1", status="open",
        selections=(
            Selection(id="s1", name="1", price=2.15, role="home", status="open"),
            Selection(id="sx", name="X", price=3.40, role="draw", status="open"),
            Selection(id="s2", name="2", price=3.10, role="away", status="open"),
        ),
        semantics=m_1x2_old.semantics,
        observed_at=now, confirmed_at=now,
    )
    mkts = nike_mapping.merge_catalogue((m_1x2_old, m_dc_mod), (m_1x2_new,))
    assert all(m.status == "open" for m in mkts), [(m.id, m.status, m.extra) for m in mkts]
    assert any(m.extra.get("dc_1x2_warning") and m.extra.get("needs_revalidation") for m in mkts)

    # 3B: Hrubý vnútorný rozpor / self-arb (1=2.20 + X2=2.10 -> 1/2.2+1/2.1 = 0.93 < 0.99) -> pozastaví staršiu polovicu
    m_dc_sev = Market(
        id="b1/double", name="Dvojitá šanca", type_id="2", status="open",
        selections=(
            Selection(id="s1x", name="1X", price=1.45, role="1X", status="open"),
            Selection(id="s12", name="12", price=1.32, role="12", status="open"),
            Selection(id="sx2", name="X2", price=2.10, role="X2", status="open"),
        ),
        semantics=Semantics(family="double_chance", period="match", scope="regulation", way=3),
        observed_at=now - 60.0, confirmed_at=now - 60.0,
    )
    mkts_sev = nike_mapping.merge_catalogue((m_1x2_old, m_dc_sev), (m_1x2_new,))
    assert any(m.status == "suspended" and m.extra.get("dc_1x2_contradiction") for m in mkts_sev)
def test_4_per_bookmaker_proxy_fail_closed_and_tipos_access_stop():
    """Overenie: nezávislá proxy konfigurácia pre Fortunu/Niké/Tipos, redigovanie hesiel,
    fail-closed bez fallbacku na direct, Tipos oprávnenie a zachovaný ACCESS-STOP."""
    with tempfile.TemporaryDirectory() as td:
        pfile = os.path.join(td, "proxies.json")
        store = proxy_mod.ProxyConfigStore(pfile)

        # Lokálny dummy TCP listener simulujúci proxy server (žiadne volania na stávkovky)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        proxy_port = sock.getsockname()[1]

        def _accept_once():
            try:
                conn, _ = sock.accept()
                conn.recv(1024)
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                conn.close()
            except OSError:
                pass

        # Uloženie konfigurácie iba pre Fortunu (s heslom) -> Niké ostáva direct
        saved = store.save("fortuna", {
            "enabled": True, "protocol": "http", "host": "127.0.0.1",
            "port": proxy_port, "username": "u_fortuna", "password": "secret_password_123",
        })
        assert saved["enabled"] is True and saved["has_credentials"] is True
        assert "secret_password_123" not in json.dumps(saved)
        assert store.view_one("nike")["effective_route"] == "direct"
        assert store.view_one("fortuna")["effective_route"] == f"http://127.0.0.1:{proxy_port}"

        # Tipos má zaznamenané operator-provided e-mailové oprávnenie; statické ACCESS-STOP bolo zrušené.
        # Runtime marker a fail-closed transport ostávajú (proxy-only trasa a marker test nižšie).
        tipos_pub = store.view_one("tipos")
        assert tipos_pub["active_restriction"] is None
        assert tipos_pub["proxy_authorization_kind"] == "operator_attested_proxy_authorized"
        # Stake (Wave 2B): registrovaný v per-bookmaker proxy katalógu, nezávisle od Fortuny/Niké/Tiposu
        assert "stake" in proxy_mod.DEFAULT_BOOKMAKERS
        assert any(b["bookmaker"] == "stake" for b in store.view_all()["bookmakers"])
        assert store.view_one("stake")["effective_route"] == "direct"  # bez uloženej konfigurácie ostáva direct
        assert store.view_one("stake")["active_restriction"] is None
        assert store.view_one("stake")["proxy_authorization_kind"] is None  # žiadne doložené proxy oprávnenie
        saved_stake = store.save("stake", {
            "enabled": True, "protocol": "http", "host": "proxy.local",
            "port": 3128, "credentials_ref": "env:SUREBET_STAKE_TEST_MISSING",
        })
        assert saved_stake["enabled"] is True
        # Neexistujúce tajomstvo -> fail-closed blocked, nikdy nie tichý fallback na direct
        spec_stake = store.resolve("stake")
        assert spec_stake.enabled is True
        assert spec_stake.effective_route.startswith("blocked:missing_proxy_secret:")
        # Nezávislosť trasy: konfigurácia Stake nemení Fortunu/Niké a opačne
        assert store.view_one("fortuna")["effective_route"] == f"http://127.0.0.1:{proxy_port}"
        assert store.view_one("nike")["effective_route"] == "direct"
        assert "secret_password_123" not in json.dumps(store.view_all())
        store.save("stake", {"enabled": False})
        assert store.resolve("stake").enabled is False
        # DIRECT is explicit. Editing the inactive alternative must not erase the route or credentials.
        alternative = {"enabled": True, "protocol": "https", "host": "proxy.test", "port": 3129,
                       "username": "sample-user", "password": "sample-password"}
        store.save("tipsport", alternative)
        store.save("tipsport", {"enabled": False, "mode": "direct"})
        inactive = store.save("tipsport", {"enabled": False})
        assert inactive["effective_route"] == "explicit-direct"
        assert (inactive["protocol"], inactive["host"], inactive["port"]) == ("https", "proxy.test", 3129)
        assert inactive["has_credentials"] and "sample-password" not in json.dumps(inactive)
        assert store.resolve("tipsport").proxy_url() is None
        store.save("tipsport", {k: v for k, v in alternative.items() if k not in ("username", "password")})
        assert store.resolve("tipsport").password == "sample-password"
        assert store.save("tipsport", {"enabled": False})["effective_route"] != "explicit-direct"


        # Test pripojenia proti lokálnemu TCP portu
        t = threading.Thread(target=_accept_once, daemon=True)
        t.start()
        test_res = proxy_mod.test_proxy_connection(store.resolve("fortuna"), timeout=2.0)
        assert test_res["ok"] is True and test_res["latency_ms"] is not None
        sock.close()

        # Fail-closed test 1: nedostupná proxy (uzavretý port) -> PoliteHTTP vráti proxy_error, 0 priamych volaní
        dead_port = proxy_port
        p_dead = proxy_mod.ResolvedProxy(
            bookmaker="fortuna", enabled=True, protocol="http",
            host="127.0.0.1", port=dead_port, username="u", password="secret_password_123",
        )
        client = http_mod.PoliteHTTP("http://127.0.0.1:9", {}, name="fortuna", min_interval=0.0,
                                     timeout=(0.5, 0.5), proxy=p_dead)
        assert client.session.trust_env is False
        res = client.get("/test")
        assert res.ok is False and res.error == "proxy_error"
        assert "secret_password_123" not in (client.last_error or "")
        assert "secret_password_123" not in json.dumps(client.stats())

        # Fail-closed test 2: chýbajúci PySocks pri socks5h -> proxy_config_error bez akéhokoľvek socketu
        with patch.object(proxy_mod, "socks_available", return_value=False):
            p_socks = proxy_mod.ResolvedProxy(
                bookmaker="tipos", enabled=True, protocol="socks5h",
                host="127.0.0.1", port=1080,
            )
            c_socks = http_mod.PoliteHTTP("http://127.0.0.1:9", {}, name="tipos", min_interval=0.0, proxy=p_socks)
            rs = c_socks.get("/test")
            assert rs.ok is False and rs.error == "proxy_config_error"

        # Fail-closed test 3: Tipos ACCESS-STOP ostáva zachovaný aj pri nakonfigurovanej proxy
        stop_file = os.path.join(td, "ACCESS-STOP")
        Path(stop_file).write_text("302 offline.etipos.sk", encoding="utf-8")
        c_tipos = http_mod.PoliteHTTP("http://127.0.0.1:9", {}, name="tipos", min_interval=0.0,
                                      proxy=p_dead, redirects=False)
        c_tipos._stop_file = Path(stop_file)
        rt = c_tipos.get("/test")
        assert rt.ok is False and rt.error == "blocked"

        # Redigovanie textu
        red = proxy_mod.redact_proxy_text("ProxyError http://user:my_secret@10.0.0.1:8080 failed")
        assert "my_secret" not in red and "***@" in red

        # Strata výslovne určenej konfigurácie nie je povolenie na priame spojenie.
        registry = Path(td, "routes.json")
        for damaged in (None, "{", '{"bookmakers":[]}', '{"schema":"surebet-proxies/1","bookmakers":{"tipos":{}}}'):
            if damaged is not None:
                registry.write_text(damaged)
            route = proxy_mod.resolve_proxy_for_bookmaker("tipos", proxies_file=registry)
            client = http_mod.PoliteHTTP("http://127.0.0.1:9", {}, name="tipos", proxy=route)
            with patch.object(client.session, "request", side_effect=AssertionError("direct connection")):
                assert client.get("/").error == "proxy_config_error"
            if damaged is not None:
                try:
                    proxy_mod.ProxyConfigStore(registry).save("fortuna", {"enabled": False})
                except proxy_mod.ProxyConfigError:
                    pass
                else:
                    raise AssertionError("zápis cez chybný register zmenil cudzie trasy")
                assert registry.read_text() == damaged

        # Platný register bez zapnutého záznamu Tiposu (chýba alebo enabled=false) nesmie skončiť
        # priamym spojením – autorizácia je výhradne cez proxy.
        missing_registry = Path(td, "proxies-missing.json")
        missing_registry.write_text('{"schema":"surebet-proxies/1","bookmakers":{}}', encoding="utf-8")
        disabled_registry = Path(td, "proxies-disabled.json")
        disabled_registry.write_text('{"schema":"surebet-proxies/1","bookmakers":{"tipos":{"enabled":false}}}',
                                     encoding="utf-8")
        for registry in (missing_registry, disabled_registry):
            route = proxy_mod.resolve_proxy_for_bookmaker("tipos", proxies_file=registry)
            assert route.enabled is True and route.effective_route.startswith("blocked:"), route
            client = http_mod.PoliteHTTP("http://127.0.0.1:9", {}, name="tipos", proxy=route, redirects=False)
            with patch.object(client.session, "request", side_effect=AssertionError("direct connection")):
                assert client.get("/").error == "proxy_config_error"

        # Bez akejkoľvek trasy je proxy-only zdroj vždy blocked – bez env heuristiky a bez direct fallbacku.
        with patch.dict(os.environ, {"SUREBET_PROXIES_FILE": ""}, clear=False):
            route = proxy_mod.resolve_proxy_for_bookmaker("tipos")
        assert route.enabled is True and route.error == "proxy_required", route
        assert route.effective_route == "blocked:proxy_required"

        with patch.object(proxy_mod.bookmaker_config, "load_source_budgets", side_effect=ValueError("schema")):
            route = proxy_mod.resolve_proxy_for_bookmaker("tipos", proxies_file=missing_registry)
        assert route.effective_route == "blocked:source_policy_unavailable"


def test_5_outage_notifications_threshold_dedup_access_stop_and_recovery():
    """Overenie: 10-min prah, deduplikácia incidentov, trvalý ACCESS-STOP bez spamu,
    obnova s trvaním, bez Telegramu."""
    now = 1_760_000_000.0
    t_box = [now]

    def stream(book, *, usable=True, state="ok", reasons=()):
        return SourceView(book, "prematch", usable, state, reasons, 0, (), None, {}, (), "epoch", 1)

    class _FakeHub:
        def __init__(self):
            self.srcs = []
            self.ops = {"ops": []}
        def sources(self, now=None):
            return list(self.srcs)
        def ops_view(self):
            return dict(self.ops)

    with tempfile.TemporaryDirectory() as td:
        fh = _FakeHub()
        mon = outages_mod.OutageMonitor(fh, clock=lambda: t_box[0],
                                        state_path=os.path.join(td, "outages.json"),
                                        threshold_sec=600.0)
        # 5A: Tipos má trvalý ACCESS-STOP -> viditeľný okamžite, 1 incident, bez opakovania
        fh.srcs = [
            stream("FortunaSK"),
            stream("Tipos", usable=False, state="stopped", reasons=("ACCESS-STOP",)),
        ]
        fh.ops = {"ops": [{"name": "tipos", "ok": True, "data": {"access_stop": True, "operational_reason": "ACCESS-STOP"}}]}
        # Zámerne vypnutý zberač nemusí mať žiadnu dráhu: brána ho pozná skôr než príde prvá cena.
        fh.ops["collectors"] = [{"site": "stake", "bookmaker": "Stake", "reachable": True,
                                 "state": "disabled", "reason": "operator"}]
        s1 = mon.evaluate()
        tipos_act = [i for i in s1["active_incidents"] if i["bookmaker"] == "Tipos"]
        tipos_notifs = [n for n in s1["notifications"] if n["bookmaker"] == "Tipos"]
        assert any(i["bookmaker"] == "Stake" and i["state"] == "DISABLED"
                   for i in s1["active_incidents"])
        assert len(tipos_act) == 1 and tipos_act[0]["state"] == "ACCESS_STOP"
        assert len(tipos_notifs) == 1 and tipos_notifs[0]["persistent"] is True

        # Opakované volanie nesmie generovať duplicitný alert
        t_box[0] += 120.0
        s2 = mon.evaluate()
        assert len([n for n in s2["notifications"] if n["bookmaker"] == "Tipos"]) == 1

        # 5B: Fortuna spadne do STALE -> pod 600s je aktívny incident, ale alerted=False (žiadny predčasný alert)
        fh.srcs[0] = stream("FortunaSK", usable=False, state="stale", reasons=("timeout",))
        s3 = mon.evaluate()
        f_act3 = [i for i in s3["active_incidents"] if i["bookmaker"] == "FortunaSK"][0]
        assert f_act3["alerted"] is False
        assert len([n for n in s3["notifications"] if n["bookmaker"] == "FortunaSK"]) == 0

        # Po 605s -> vystaví sa presne 1 outage notifikácia
        t_box[0] += 605.0
        s4 = mon.evaluate()
        f_act4 = [i for i in s4["active_incidents"] if i["bookmaker"] == "FortunaSK"][0]
        f_notifs4 = [n for n in s4["notifications"] if n["bookmaker"] == "FortunaSK"]
        assert f_act4["alerted"] is True and f_act4["duration_sec"] >= 605.0
        assert not any(n["bookmaker"] == "Stake" for n in s4["notifications"])
        assert len(f_notifs4) == 1 and f_notifs4[0]["kind"] == "outage"

        # Po ďalších 300s -> stále presne 1 outage notifikácia (deduplikácia)
        t_box[0] += 300.0
        s5 = mon.evaluate()
        assert len([n for n in s5["notifications"] if n["bookmaker"] == "FortunaSK"]) == 1

        # 5C: Obnova Fortuny -> incident zmizne z active_incidents, pribudne recovery notifikácia s duration_sec a ack funguje
        fh.srcs[0] = stream("FortunaSK")
        t_box[0] += 60.0
        s6 = mon.evaluate()
        assert not any(i["bookmaker"] == "FortunaSK" for i in s6["active_incidents"])
        rec_notifs = [n for n in s6["notifications"] if n["bookmaker"] == "FortunaSK" and n["kind"] == "recovery"]
        assert len(rec_notifs) == 1 and rec_notifs[0]["recovered_at"] == t_box[0]
        assert rec_notifs[0]["duration_sec"] >= 965.0
        assert mon.acknowledge(rec_notifs[0]["id"]) is True

        # Zakázanie plánu je okamžité; neúspešné zatvorenie vlastníkových zdrojov je stále porucha.
        fh.ops["collectors"][0]["lifecycle"] = {"phase": "incomplete", "detail": "context still open"}
        after = mon.evaluate()
        incident = next(i for i in after["active_incidents"] if i["bookmaker"] == "Stake")
        assert incident["state"] != "DISABLED" and "STOP" in incident["reason"], incident


def test_6_inspector_pipeline_performance_benchmark():
    """Zmeria kompletný pipeline Inspectora po Wave 2B nad 200 syntetickými dvojicami zápasov."""
    now = 1_760_000_000.0
    start = now + 7200.0
    with tempfile.TemporaryDirectory() as td:
        reg_path = os.path.join(td, "reg.sqlite3")
        ms = match_store.MatchStore(reg_path)
        ms.close()
        rq = ReviewQueue(os.path.join(td, "review.sqlite3"), registry_path=reg_path)
        st_f = OddsStore(clock=lambda: now)
        st_n = OddsStore(clock=lambda: now)
        fxs_f, fxs_n = [], []
        for i in range(200):
            p_h = 2.15 if i < 10 else 1.85
            p_a = 2.15 if i < 10 else 1.85
            fxs_f.append(_make_fixture(f"f{i}", f"PlayerA{i}", f"PlayerB{i}", now=now, start_at=start + i * 60,
                                       price_h=p_h, price_a=1.80, refs={"sportradar": str(50000 + i)}))
            fxs_n.append(_make_fixture(f"n{i}", f"PlayerA{i}", f"PlayerB{i}", now=now, start_at=start + i * 60,
                                       price_h=1.80, price_a=p_a, refs={"sportradar": str(50000 + i)}))
        st_f.apply(_snap("FortunaSK", "prematch", tuple(fxs_f), now))
        st_n.apply(_snap("NikeSK", "prematch", tuple(fxs_n), now))
        export_srv, export_url = _start_mock_export(
            {("FortunaSK", "prematch"): st_f, ("NikeSK", "prematch"): st_n},
            lambda req: refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                                  refresh_mod.STATUS_FRESH_ENOUGH, fixture_confirmed_at=now),
        )
        _en = {"FortunaSK": hub_mod.BookmakerInfo("fortuna", "FortunaSK", "Fortuna", ""),
               "NikeSK": hub_mod.BookmakerInfo("nike", "NikeSK", "Niké", "")}
        try:
            hub = hub_mod.Hub([hub_mod.Endpoint(export_url, "bench")], _en, clock=lambda: now,
                              history_dir=os.path.join(td, "hist"))
            t_ingest0 = time.perf_counter()
            hub.poll(hub.endpoints[0])
            ingest_ms = (time.perf_counter() - t_ingest0) * 1000.0
            ov = overlap_export.OverlapProducer(output_path=os.path.join(td, "overlap.json"))
            reval = reval_mod.ArbRevalidator(hub, clock=lambda: now, review_queue=rq, auto_enabled=False)
            with patch.object(config, "MATCH_STORE_FILE", reg_path):
                arb = arb_mod.ArbSearch(hub, clock=lambda: now, overlap_producer=ov,
                                        revalidator=reval, review_queue=rq, registry_path=reg_path)
                arb.running = True
                t0 = time.perf_counter()
                cpu0 = time.thread_time()
                arb.run_once()
                cold_ms = (time.perf_counter() - t0) * 1000.0
                cold_cpu_ms = (time.thread_time() - cpu0) * 1000.0
                t1 = time.perf_counter()
                cpu1 = time.thread_time()
                arb.run_once()
                warm_ms = (time.perf_counter() - t1) * 1000.0
                warm_cpu_ms = (time.thread_time() - cpu1) * 1000.0
                assert len(arb.lanes["A"].view(True)) == 10
                assert cold_ms < 2500.0 and warm_ms < 1500.0, (cold_ms, warm_ms)
                print(
                    f"[bench] 200 pairs (400 fixtures, 10 arbs): ingest={ingest_ms:.1f}ms, "
                    f"cold={cold_ms:.1f}ms (cpu {cold_cpu_ms:.1f}ms), "
                    f"warm={warm_ms:.1f}ms (cpu {warm_cpu_ms:.1f}ms)"
                )
            reval.close()
            hub.close()
        finally:
            export_srv.shutdown()


def run() -> None:
    test_1_end_to_end_revalidation_and_settlement_and_high_roi()
    test_2_incorrect_match_and_review_queue_and_xlsx_roundtrip()
    test_3_nike_dc_1x2_graded_consistency()
    test_4_per_bookmaker_proxy_fail_closed_and_tipos_access_stop()
    test_5_outage_notifications_threshold_dedup_access_stop_and_recovery()
    test_6_inspector_pipeline_performance_benchmark()
    print("wave2b_integration_tests: OK (6 scenarios)")


if __name__ == "__main__":
    run()
