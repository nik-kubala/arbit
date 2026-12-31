"""Threaded/E2E focused tests (Main follow-up): real concurrent Hub._pull+refresh
against a localhost collector export, button POST -> recalculation with actual
quote.updated ages, wrong-selection/timeout stamp preservation, stop-race
generation fencing, invalid-timestamp handling. Offline, localhost only.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from .. import config, match_store
from ..ingestion import contract, refresh as refresh_mod
from ..ingestion.contract import Batch, Fixture, Health, Market, Selection, Semantics
from ..ingestion.registry import infos
from ..ingestion.store import OddsStore
from ..ingestion.tests import native_producer
from ..review_queue import ReviewQueue
from . import arb as arb_mod
from . import hub as hub_mod
from . import revalidator as reval_mod
from .hub import Endpoint, Hub


class _Clock:
    def __init__(self, t=1_760_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _fx(fid, home, away, *, now, start_at, price_h, price_a, refs=None):
    cat = now
    m = Market(id="m1", name="Winner", type_id="winner", status="open",
               selections=(Selection(id="m1:h", name=home, price=price_h, role="home", extra={"confirmed_at": cat}),
                           Selection(id="m1:a", name=away, price=price_a, role="away", extra={"confirmed_at": cat})),
               semantics=Semantics(family="winner", period="match", scope="na", way=2),
               observed_at=cat, confirmed_at=cat)
    return Fixture(id=fid, name=f"{home} - {away}", sport_raw="tennis", confirmed_at=cat,
                   max_age=300.0, markets=(m,), sport="tennis", competition="ATP Test",
                   home=home, away=away, start=start_at, live=False, status="open",
                   refs=dict(refs or {}), url=f"https://example.test/{fid}")


_SEQ = [100]


def _snap(bk, src, fixtures, at):
    _SEQ[0] += 1
    return Batch(bookmaker=bk, source=src, epoch="ep1", seq=_SEQ[0], kind=contract.SNAPSHOT,
                 at=at, health=Health(True, "ok", (), 60.0), fixtures=fixtures)


def _start_export(stores, on_refresh, *, slow_changes=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/odds/v1/sources":
                return self._send(200, [{"bookmaker": bk, "source": src} for bk, src in stores])
            if self.path.startswith("/odds/v1/changes"):
                if slow_changes:
                    time.sleep(0.05)
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                bk, src = q["bookmaker"][0], q["source"][0]
                epoch = q.get("epoch", [None])[0]
                after = q.get("after", [None])[0]
                after_i = int(after) if after not in (None, "") else None
                st = stores[(bk, src)]
                batch = st.changes(bk, src, epoch=epoch, after=after_i, market_level=True)
                if batch is None:
                    return self._send(404, {"error": "unknown_source"})
                return self._send(200, contract.to_json(batch))
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path == "/odds/v1/refresh":
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode()) if n else {}
                req = refresh_mod.RefreshRequest.from_json(body)
                return self._send(200, on_refresh(req).to_json())
            return self._send(404, {"error": "not_found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Origin": url.rsplit("/", 2)[0]})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def test_threaded_pull_and_refresh_concurrent_cursor_monotonic():
    """Baseline #3 actual: background poller threads _pull concurrently with
    refresh_market (which also _pulls). Store must never GAP; cursor monotonic."""
    clock = _Clock()
    now = clock.t
    start = now + 3600
    with tempfile.TemporaryDirectory() as td:
        st_a = OddsStore(clock=clock)
        st_b = OddsStore(clock=clock)
        st_a.apply(_snap("BookA", "prematch", (_fx("f1", "Home A", "Away A", now=now, start_at=start,
                                                   price_h=2.20, price_a=1.70, refs={"sportradar": "1"}),), now))
        st_b.apply(_snap("BookB", "prematch", (_fx("f2", "Home A", "Away A", now=now, start_at=start,
                                                   price_h=1.70, price_a=2.15, refs={"sportradar": "1"}),), now))
        store_by_fid = {"f1": (st_a, "BookA"), "f2": (st_b, "BookB")}

        def on_refresh(req):
            t = clock.t
            st, bk = store_by_fid[req.fixture_id]
            # collector produces a NEW observation for exactly the requested leg
            fx = _fx(req.fixture_id, "Home A", "Away A", now=t, start_at=start,
                     price_h=2.20, price_a=2.15, refs={"sportradar": "1"})
            st.apply(_snap(bk, "prematch", (fx,), t))
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                             refresh_mod.STATUS_REFRESHED, fixture_confirmed_at=t,
                                             markets={"m1": {"confirmed_at": t}},
                                             matched_requested_markets=True, matched_requested_selections=True)
        srv, url = _start_export({("BookA", "prematch"): st_a, ("BookB", "prematch"): st_b},
                                 on_refresh, slow_changes=True)
        en = {"BookA": hub_mod.BookmakerInfo("booka", "BookA", "BookA", ""),
              "BookB": hub_mod.BookmakerInfo("bookb", "BookB", "BookB", "")}
        hub = Hub([Endpoint(url, "test")], en, clock=clock, history_dir=os.path.join(td, "hist"))
        ep = hub.endpoints[0]
        try:
            hub.poll(ep)
            cursors_before = dict(ep.cursor)
            assert cursors_before.get(("BookA", "prematch")), cursors_before
            stop = threading.Event()
            errors = []

            def poller():
                while not stop.is_set():
                    try:
                        hub._pull(ep, ("BookA", "prematch"))
                        hub._pull(ep, ("BookB", "prematch"))
                    except BaseException as e:  # noqa: BLE001
                        errors.append(e)
                    time.sleep(0.01)

            threads = [threading.Thread(target=poller, daemon=True) for _ in range(3)]
            for th in threads:
                th.start()
            # concurrent refreshes (each pulls after ok) while pollers run
            for fid, bk in (("f1", "BookA"), ("f2", "BookB"), ("f1", "BookA")):
                req = refresh_mod.RefreshRequest(bookmaker=bk, fixture_id=fid,
                                                 market_ids=("m1",), selection_ids=("m1:h",),
                                                 force_fresh=True)
                res = hub.refresh_market(bk, "prematch", req)
                assert res.ok, (bk, res)
            stop.set()
            for th in threads:
                th.join(timeout=5)
            assert not errors, errors
            for pair in (("BookA", "prematch"), ("BookB", "prematch")):
                views = hub.lane(pair[0]).store.sources(pair[0], clock.t)
                view = next(v for v in views if v.source == pair[1])
                assert view.usable and view.state != "gap", (pair, view.state, view.reasons)
                assert view.counters.get("gaps", 0) == 0, (pair, view.counters)
                cur = ep.cursor.get(pair)
                assert cur is not None and cur[1] >= cursors_before[pair][1], (pair, cur, cursors_before)
        finally:
            srv.shutdown()
            hub.close()


def test_e2e_button_post_recalculation_actual_quote_age():
    """Collector (mock export) -> Hub poll -> ArbSearch detection -> POST
    /api/arb/revalidate (button) -> recalculation; quote_age_sec derives from
    actual Quote.updated (leg.updated), not a constant."""
    clock = _Clock()
    now = clock.t
    start = now + 3600
    with tempfile.TemporaryDirectory() as td:
        reg = os.path.join(td, "reg.sqlite3")
        ms = match_store.MatchStore(reg)
        ms.close()
        rq = ReviewQueue(os.path.join(td, "rq.sqlite3"), registry_path=reg)
        st_a = OddsStore(clock=clock)
        st_b = OddsStore(clock=clock)
        en = {"FortunaSK": infos()["fortuna"], "NikeSK": infos()["nike"]}
        producer = native_producer(en["FortunaSK"], st_a, _fx(
            "f1", "Novak Djokovic", "Jannik Sinner", now=now - 40, start_at=start,
            price_h=2.20, price_a=1.70, refs={"sportradar": "9001"}))
        st_b.apply(_snap("NikeSK", "prematch", (_fx("f2", "Novak Djokovic", "Jannik Sinner", now=now - 40,
                                                   start_at=start, price_h=1.70, price_a=2.15,
                                                   refs={"sportradar": "9001"}),), now - 40))
        mode = ["confirm"]

        def on_refresh(req):
            t = clock.t
            if mode[0] == "timeout":
                return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                                 req.fixture_id, refresh_mod.STATUS_TIMEOUT, error="slow")
            fid = req.fixture_id
            if fid == "f1":
                producer.adapter.fresh[fid] = _fx("f1", "Novak Djokovic", "Jannik Sinner", now=t, start_at=start,
                                                  price_h=2.18, price_a=1.70, refs={"sportradar": "9001"})
                res = producer.refresh(req)
                if mode[0] == "no_receipt":
                    return replace(res, receipt=None)
                if mode[0] == "foreign_receipt":
                    # Same cell and time, but a digest that does not match the delivered price.
                    (mid, sid, _), = res.receipt.cells
                    return replace(res, receipt=replace(res.receipt, cells=((mid, sid, "0" * 64),)))
                return res
            fx = _fx("f2", "Novak Djokovic", "Jannik Sinner", now=t, start_at=start,
                     price_h=1.70, price_a=2.12, refs={"sportradar": "9001"})
            st_b.apply(_snap(req.bookmaker, "prematch", (fx,), t))
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, fid,
                                             refresh_mod.STATUS_REFRESHED, fixture_confirmed_at=t,
                                             markets={"m1": {"confirmed_at": t}},
                                             matched_requested_markets=True, matched_requested_selections=True)
        srv, url = _start_export({("FortunaSK", "prematch"): st_a, ("NikeSK", "prematch"): st_b}, on_refresh)
        hub = Hub([Endpoint(url, "test")], en, clock=clock, history_dir=os.path.join(td, "hist"))
        try:
            hub.poll(hub.endpoints[0])
            rev = reval_mod.ArbRevalidator(hub, clock=clock, review_queue=rq, auto_enabled=False)
            from .server import make_server
            with patch.object(config, "MATCH_STORE_FILE", reg):
                arb = arb_mod.ArbSearch(hub, clock=clock, revalidator=rev, review_queue=rq, registry_path=reg)
                arb.running = True
                arb.run_once()
                opps = arb.state()["opportunities"]
                assert len(opps) == 1, opps
                key = opps[0]["key"]
                base_url = None
                server = make_server(hub, arb, "127.0.0.1", 0)
                th = threading.Thread(target=server.serve_forever, daemon=True)
                th.start()
                base_url = f"http://127.0.0.1:{server.server_address[1]}"
                try:
                    # The refresh repriced both legs. The attached scan still has
                    # the old prices, so only diagnostic prices and ages survive.
                    clock.t = now + 5
                    out = _post(base_url + "/api/arb/revalidate", {"key": key, "force": True})
                    proof = out["revalidation"]
                    assert out["ok"] and proof["status"] == "invalidated" and proof["reason"]
                    assert not proof["quotes_fresh"] and not proof["guarantee_verified"]
                    assert all(proof[k] is None for k in ("allocation", "confirmed_profit", "estimated_profit"))
                    legs = proof["legs"]
                    assert sorted(l["price"] for l in legs) == [2.12, 2.18]
                    assert all(l["quote_updated_at"] is not None for l in legs), legs
                    assert all(l["quote_age_sec"] is not None and l["quote_age_sec"] <= 10 for l in legs), legs
                    prior_stamp = legs[0]["confirmed_at"]
                    row = next(o for o in out["state"]["opportunities"] if o["key"] == key)
                    assert row["state"] == "invalid" and row["end_cause"] == "price_changed"
                    # Once the scan catches up, unknown settlement permits a fresh estimate.
                    arb.run_once()
                    out = _post(base_url + "/api/arb/revalidate", {"key": key, "force": False})
                    proof = out["revalidation"]
                    row = next(o for o in out["state"]["opportunities"] if o["key"] == key)
                    assert proof == row["revalidation"] and proof["status"] == "estimated"
                    assert proof["quotes_fresh"] and proof["allocation"]["preliminary"]
                    assert not row["actionable"] and not proof["guarantee_verified"]
                    # Wrong selection: exact leg missing -> invalidated, other leg untouched.
                    clock.t = now + 10
                    # A CDP ACK is caught by the store lookup; the native producer itself reports the absence.
                    native, cdp = opps[0]["legs"]
                    assert (native["bookmaker"], cdp["bookmaker"]) == ("FortunaSK", "NikeSK")
                    for wrong_legs, reason in (([native, {**cdp, "selection_id": "m1:missing"}], "selection_removed"),
                                               ([{**native, "selection_id": "m1:missing"}, cdp], "not_found")):
                        wrong = {"key": f"wrong-sel-{reason}", "live": False, "profit": 3.0, "legs": wrong_legs}
                        res = rev.revalidate_sync(wrong, None, now=clock.t, force=True)
                        assert res["status"] == "invalidated" and reason in res["reason"], res
                        assert res["allocation"] is None, res
                    # Timeout must preserve prior proof stamp on the record.
                    mode[0] = "timeout"
                    clock.t = now + 15
                    timed = rev.revalidate_sync(opps[0], None, now=clock.t, force=True)
                    assert timed["status"] == "invalidated" and "timeout" in timed["reason"], timed
                    preserved = next((l for l in timed["legs"] if l["selection_id"] == legs[0]["selection_id"]), None)
                    assert preserved is not None and preserved.get("confirmed_at") == prior_stamp, (preserved, prior_stamp)
                    assert preserved["quote_updated_at"] == legs[0]["quote_updated_at"]
                    assert preserved["quote_age_sec"] == round(clock.t - legs[0]["quote_updated_at"], 3), preserved
                    # Restore: provisional lane (unknown settlement) -> fresh estimate,
                    # never guarantee; verified path is covered by wave2b E2E.
                    mode[0] = "confirm"
                    clock.t = now + 20
                    again = rev.revalidate_sync(opps[0], None, now=clock.t, force=True)
                    assert again["status"] == "estimated" and again["quotes_fresh"], again
                    assert again.get("allocation") is None or again["allocation"].get("guarantee_safe") is True \
                        or again["status"] == "estimated", again
                    assert again.get("confirmed_profit") is None or again["status"] == "confirmed", again
                    # The same producer without its own exact evidence can never confirm the native leg.
                    for fault, error in (("no_receipt", "missing_native_receipt"),
                                         ("foreign_receipt", "native_receipt_not_applied")):
                        mode[0] = fault
                        clock.t += 5
                        bad = rev.revalidate_sync(opps[0], None, now=clock.t, force=True)
                        assert bad["status"] == "invalidated" and bad["allocation"] is None, (fault, bad)
                        leg = next(l for l in bad["legs"] if l["bookmaker"] == "FortunaSK")
                        assert (leg["status"], leg["error"]) == ("error", error), (fault, leg)
                    mode[0] = "confirm"
                    clock.t += 5
                    healed = rev.revalidate_sync(opps[0], None, now=clock.t, force=True)
                    assert healed["status"] == "estimated" and healed["quotes_fresh"] is True, healed
                finally:
                    server.shutdown()
                    rev.close(wait=False)
        finally:
            srv.shutdown()
            hub.close()
            producer.stop()


def test_stop_race_generation_and_fail_closed():
    """Async completion under stop race: a job finishing after stop() began must
    not publish a stale generation; stop() fail-closed (False) when worker alive."""
    clock = _Clock()
    now = clock.t
    start = now + 3600

    class SlowHub:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.fixtures = {}

        def current_fixture(self, bk, src, fid, now_, *, market_id=None):
            fx = self.fixtures.get((bk, src, fid))
            return (fx, None, None) if fx else None

        def source_state(self, bk, src, now_=None):
            return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                    "reasons": [], "age": 1.0, "deadline": None, "epoch": "e", "seq": 1}

        def refresh_market(self, bk, src, req):
            self.entered.set()
            self.release.wait(timeout=5)
            t = clock.t
            mid = (req.market_ids or ("m1",))[0]
            sid = (req.selection_ids or ("s1",))[0]
            m = Market(id=mid, name=mid, selections=(Selection(sid, sid, 2.20),),
                       confirmed_at=t, observed_at=t)
            fx = Fixture(req.fixture_id, "ev", "soccer", t, 3600.0, (m,), sport="soccer",
                         home="H", away="A", start=start, complete=True)
            self.fixtures[(bk, src, req.fixture_id)] = fx
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                             refresh_mod.STATUS_REFRESHED,
                                             matched_requested_markets=True, matched_requested_selections=True)
    hub = SlowHub()
    for fid, mid, sid in (("f1", "m1", "s1"), ("f2", "m2", "s2")):
        m = Market(id=mid, name=mid, selections=(Selection(sid, sid, 2.20),),
                   confirmed_at=now, observed_at=now)
        hub.fixtures[("BookA" if fid == "f1" else "BookB", "prematch", fid)] = Fixture(
            fid, "ev", "soccer", now, 3600.0, (m,), sport="soccer", home="H", away="A", start=start, complete=True)
    rev = reval_mod.ArbRevalidator(hub, clock=clock, auto_enabled=True)
    completed = []
    rev.set_transition_hook(completed.append)
    opp = {"key": "opp-stop", "live": False, "profit": 3.0, "market": "h2h", "settlement": "verified", "klass": "confirmed", "stake": 100.0, "event": {"sport": "tennis"}, "legs": [
        {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
         "selection_id": "s1", "price": 2.20, "outcome": "home", "updated": now},
        {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
         "selection_id": "s2", "price": 2.20, "outcome": "away", "updated": now}]}
    rev.trigger(opp, None, now=now, force=True)
    assert hub.entered.wait(timeout=5)
    # Newer manual generation supersedes the in-flight background job.
    manual_result = {}
    th = threading.Thread(target=lambda: manual_result.update(rev.revalidate_sync(opp, None, now=now, force=True)))
    manual_started = threading.Event()
    run_job = rev._run_job

    def run_manual(*args):
        manual_started.set()  # revalidate_sync has already installed generation 2
        return run_job(*args)

    with patch.object(rev, "_run_job", run_manual):
        th.start()
        try:
            assert manual_started.wait(5)
        finally:
            hub.release.set()
            th.join(timeout=10)
    assert manual_result.get("status") == "confirmed", manual_result
    rev.close(wait=True, timeout=5)
    final = rev.state_for("opp-stop")
    assert final["status"] == "confirmed" and final["generation"] >= 2, final
    assert sorted((r["generation"], r["status"]) for r in completed) == [(1, "superseded"), (2, "confirmed")]
    assert all(r["timings"]["total_ms"] >= 0 for r in completed)

    # Fail-closed stop: worker thread that ignores stop -> False, no history close.
    class FakeThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None
    arb = arb_mod.ArbSearch.__new__(arb_mod.ArbSearch)
    arb._lock = threading.Lock()
    arb._wake = threading.Event()
    arb.running = True
    arb.stopped_at = None
    arb._thread = FakeThread()
    arb._clock = clock
    calls = []
    arb._end_run = lambda now_: calls.append(now_)
    ok = arb.stop(join_timeout=0.01)
    assert ok is False, "stop must fail closed when worker does not join"
    assert calls, "run ended recorded before join attempt"


def test_invalid_timestamps_no_partial_publication():
    """Future/invalid quote.updated falls back to confirmed_at; NaN/negative ages
    never publish. A leg with untrusted (None) confirmation invalidates all."""
    clock = _Clock()
    now = clock.t
    start = now + 3600

    class H:
        def __init__(self):
            self.fixtures = {}

        def current_fixture(self, bk, src, fid, now_, *, market_id=None):
            fx = self.fixtures.get((bk, src, fid))
            return (fx, None, None) if fx else None

        def source_state(self, bk, src, now_=None):
            return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                    "reasons": [], "age": 1.0, "deadline": None, "epoch": "e", "seq": 1}

        def refresh_market(self, bk, src, req):
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                             refresh_mod.STATUS_FRESH_ENOUGH,
                                             matched_requested_markets=True, matched_requested_selections=True)
    hub = H()
    for bk, fid, mid, sid in (("BookA", "f1", "m1", "s1"), ("BookB", "f2", "m2", "s2")):
        m = Market(id=mid, name=mid, selections=(Selection(sid, sid, 2.20),),
                   confirmed_at=now - 5, observed_at=now - 5)
        hub.fixtures[(bk, "prematch", fid)] = Fixture(fid, "ev", "soccer", now - 5, 3600.0, (m,),
                                                      sport="soccer", home="H", away="A", start=start, complete=True)
    rev = reval_mod.ArbRevalidator(hub, clock=clock, auto_enabled=False)
    opp = {"key": "opp-ts", "live": False, "profit": 3.0, "market": "h2h", "settlement": "verified", "klass": "confirmed", "stake": 100.0, "event": {"sport": "tennis"}, "legs": [
        {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
         "selection_id": "s1", "price": 2.20, "outcome": "home", "updated": float("inf")},
        {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
         "selection_id": "s2", "price": 2.20, "outcome": "away", "updated": now - 5}]}
    res = rev.revalidate_sync(opp, None, now=now, force=False)
    assert res["status"] == "confirmed", res
    ages = [l["quote_age_sec"] for l in res["legs"]]
    assert all(a is not None and a >= 0 for a in ages), res["legs"]
    assert res["allocation"] and res["allocation"]["valid"], res["allocation"]
    # Invalid timestamp leg (untrusted confirmation) -> whole opp invalidated, no allocation.
    hub.fixtures[("BookA", "prematch", "f1")] = Fixture(
        "f1", "ev", "soccer", now, 3600.0,
        (Market(id="m1", name="m1", selections=(Selection("s1", "s1", 2.20),), confirmed_at=None,
                observed_at=now, extra={"unconfirmed": True}),),
        sport="soccer", home="H", away="A", start=start, complete=False)
    res2 = rev.revalidate_sync({**opp, "key": "opp-ts2"}, None, now=now, force=True)
    assert res2["status"] == "invalidated" and res2["allocation"] is None, res2
    rev.close(wait=False)


def test_clock_ahead_within_policy_allowed_and_beyond_rejected():
    """Clock-ahead within policy.clock_ahead_sec (<=5s) must confirm even at >=10%,
    beyond clock_ahead_sec must fail closed, and future leg.updated > clock_ahead falls back."""
    t0 = 1_760_000_000.0
    clock = _Clock(t0)
    start = t0 + 3600

    class H:
        def __init__(self):
            self.fixtures = {}

        def current_fixture(self, bk, src, fid, now_, *, market_id=None):
            fx = self.fixtures.get((bk, src, fid))
            return (fx, None, None) if fx else None

        def source_state(self, bk, src, now_=None):
            return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                    "reasons": [], "age": 1.0, "deadline": None, "epoch": "e", "seq": 1}

        def refresh_market(self, bk, src, req):
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                             refresh_mod.STATUS_REFRESHED,
                                             matched_requested_markets=True, matched_requested_selections=True)

    def _mk_fx(fid, price, cat):
        m = Market(id="m1", name="Totals 2.5", type_id="totals", status="open",
                   selections=(Selection("s1", "Over", price, role="over", status="open"),
                               Selection("s2", "Under", price, role="under", status="open")),
                   semantics=Semantics(family="totals", way=2, period="match", scope="na", unit="goals", line=2.5),
                   observed_at=cat, confirmed_at=cat)
        return Fixture(fid, "H - A", "soccer", cat, 3600.0, (m,), sport="soccer",
                       home="H", away="A", start=start, complete=True)

    hub = H()
    hub.fixtures[("BookA", "prematch", "f1")] = _mk_fx("f1", 2.25, t0 + 1.0)
    hub.fixtures[("BookB", "prematch", "f2")] = _mk_fx("f2", 2.25, t0)
    rev = reval_mod.ArbRevalidator(hub, clock=clock, auto_enabled=False)
    opp = {"key": "opp-ca", "live": False, "profit": 12.5, "market": "totals_2.5",
           "settlement": "verified", "klass": "confirmed", "stake": 100.0, "event": {"sport": "soccer"},
           "legs": [
               {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                "selection_id": "s1", "price": 2.25, "outcome": "over", "updated": t0 + 1.0},
               {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m1",
                "selection_id": "s2", "price": 2.25, "outcome": "under", "updated": t0}]}
    for force in (False, True):
        res = rev.revalidate_sync({**opp, "key": f"opp-ca-{force}"}, None, now=t0, force=force)
        assert res["status"] == "confirmed", (force, res)
        assert res["allocation"] and res["allocation"]["guarantee_safe"] is True, res
        assert res["legs"][0]["quote_age_sec"] is not None and res["legs"][0]["quote_age_sec"] >= 0, res["legs"]
    est = rev.revalidate_sync({**opp, "key": "opp-ca-est", "settlement": "unverified"}, None, now=t0, force=True)
    assert est["status"] == "estimated" and est["quotes_fresh"] is True, est
    assert est["legs"][0]["quote_age_sec"] is not None and est["legs"][0]["quote_age_sec"] >= 0, est["legs"]

    # Beyond clock_ahead_sec (6s > 5s) must fail closed
    hub.fixtures[("BookA", "prematch", "f1")] = _mk_fx("f1", 2.25, t0 + 6.0)
    bad = rev.revalidate_sync({**opp, "key": "opp-ca-bad"}, None, now=t0, force=True)
    assert bad["status"] == "invalidated" and "stale_after_refresh" in bad["reason"], bad
    assert bad["allocation"] is None, bad

    # Future leg.updated > clock_ahead_sec (e.g. +20s < +60s) must fall back to store confirmed_at
    hub.fixtures[("BookA", "prematch", "f1")] = _mk_fx("f1", 2.08, t0 - 2.0)
    hub.fixtures[("BookB", "prematch", "f2")] = _mk_fx("f2", 2.08, t0 - 2.0)
    opp_fut = {**opp, "key": "opp-ca-fut", "profit": 4.0, "legs": [
        {**opp["legs"][0], "price": 2.08, "updated": t0 + 20.0},
        {**opp["legs"][1], "price": 2.08, "updated": t0 - 2.0}]}
    fut = rev.revalidate_sync(opp_fut, None, now=t0, force=False)
    assert fut["status"] == "confirmed", fut
    assert fut["legs"][0]["quote_updated_at"] == t0 - 2.0 and fut["legs"][0]["quote_age_sec"] == 2.0, fut["legs"]
    rev.close(wait=False)


def test_repriced_high_profit_enforces_confirmed_at_not_leg_updated():
    """<10% candidate repriced to >=10% by refreshed peer must enforce 15s limit against
    actual confirmed_at age (now_done - cat), never masked by newer leg.updated."""
    t0 = 1_760_000_000.0
    clock = _Clock(t0 - 4.0)
    start = t0 + 3600

    class H:
        def __init__(self):
            self.fixtures = {}

        def current_fixture(self, bk, src, fid, now_, *, market_id=None):
            fx = self.fixtures.get((bk, src, fid))
            return (fx, None, None) if fx else None

        def source_state(self, bk, src, now_=None):
            return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                    "reasons": [], "age": 1.0, "deadline": None, "epoch": "e", "seq": 1}

        def refresh_market(self, bk, src, req):
            clock.t = t0
            m = Market(id="m1", name="Totals 2.5", type_id="totals", status="open",
                       selections=(Selection("s2", "Under", 2.60, role="under", status="open"),),
                       semantics=Semantics(family="totals", way=2, period="match", scope="na", unit="goals", line=2.5),
                       observed_at=t0, confirmed_at=t0)
            self.fixtures[("BookB", "prematch", "f2")] = Fixture(
                "f2", "H - A", "soccer", t0, 3600.0, (m,), sport="soccer",
                home="H", away="A", start=start, complete=True)
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                             refresh_mod.STATUS_REFRESHED,
                                             matched_requested_markets=True, matched_requested_selections=True)

    hub = H()
    # BookA confirmed_at = t0 - 18s (14s at started_at=t0-4 -> non-mandatory; 18s > 15s at now_done=t0),
    # while candidate leg.updated = t0 - 6s.
    m_a = Market(id="m1", name="Totals 2.5", type_id="totals", status="open",
                 selections=(Selection("s1", "Over", 2.05, role="over", status="open"),),
                 semantics=Semantics(family="totals", way=2, period="match", scope="na", unit="goals", line=2.5),
                 observed_at=t0 - 18.0, confirmed_at=t0 - 18.0)
    hub.fixtures[("BookA", "prematch", "f1")] = Fixture(
        "f1", "H - A", "soccer", t0 - 18.0, 3600.0, (m_a,), sport="soccer",
        home="H", away="A", start=start, complete=True)
    m_b0 = Market(id="m1", name="Totals 2.5", type_id="totals", status="open",
                  selections=(Selection("s2", "Under", 2.28, role="under", status="open"),),
                  semantics=Semantics(family="totals", way=2, period="match", scope="na", unit="goals", line=2.5),
                  observed_at=t0 - 20.0, confirmed_at=t0 - 20.0)

    for settlement in ("verified", "unverified"):
        hub.fixtures[("BookB", "prematch", "f2")] = Fixture(
            "f2", "H - A", "soccer", t0 - 20.0, 3600.0, (m_b0,), sport="soccer",
            home="H", away="A", start=start, complete=True)
        clock.t = t0 - 4.0
        rev = reval_mod.ArbRevalidator(hub, clock=clock, auto_enabled=False)
        opp = {"key": f"opp-reprice-{settlement}", "live": False, "profit": 8.0, "market": "totals_2.5",
               "settlement": settlement, "klass": "confirmed", "stake": 100.0, "event": {"sport": "soccer"},
               "legs": [
                   {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                    "selection_id": "s1", "price": 2.05, "outcome": "over", "updated": t0 - 6.0},
                   {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m1",
                    "selection_id": "s2", "price": 2.28, "outcome": "under", "updated": t0 - 20.0}]}
        res = rev.revalidate_sync(opp, None, now=t0 - 4.0, force=False)
        assert res["status"] == "invalidated", (settlement, res)
        assert "stale_after_refresh" in (res["reason"] or ""), res
        assert res["allocation"] is None, res
        rev.close(wait=False)


def run() -> None:
    test_threaded_pull_and_refresh_concurrent_cursor_monotonic()
    test_e2e_button_post_recalculation_actual_quote_age()
    test_stop_race_generation_and_fail_closed()
    test_invalid_timestamps_no_partial_publication()
    test_clock_ahead_within_policy_allowed_and_beyond_rejected()
    test_repriced_high_profit_enforces_confirmed_at_not_leg_updated()
    print("inspector revalidation2 (threaded/E2E): OK")


if __name__ == "__main__":
    run()
