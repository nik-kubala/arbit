"""Deterministic regression tests for R19 Gateway yield & contention fixes.

Covers:
  1. GatewayHTTPServer listen backlog (`request_queue_size >= 128`).
  2. Targeted single-site pump on `request_refresh()` / verify completion
     (only the requested site is pumped; concurrent sites do not coalesce onto
     each other; full `pump()` releases `_data_gate + _lock` between sites).
  3. Reduced `_data_gate + _lock` contention on `/api/status` (self-locked
     CaptureSource.status() does not stall other sites' ingest/pump/verify,
     while unlocked sources remain strictly serialized with ingest).
  4. Strict preservation of R17b `generation` fencing (`claim_stake_generation`,
     `_route` stale_generation reject, `pending_verifications`, 409 on stale
     verify ACK) and `_verify_proof` (`confirmed_at >= started_at`, exact
     `market_ids` and `selection_ids`) + Nike strict watermark enforcement.

Run:
    python3 -m surebet.cdp_gateway.tests_yield
"""
from __future__ import annotations

import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

import requests

from ..ingestion import locks
from ..ingestion.adapter import BatchBuilder, BookmakerInfo, Item
from ..ingestion.contract import Fixture, Health, Market, Selection
from ..ingestion.refresh import (
    RefreshRequest,
    STATUS_ERROR,
    STATUS_NOT_FOUND,
    STATUS_REFRESHED,
    STATUS_SOURCE_UNAVAILABLE,
)
from . import gateway as gw_mod
from .gateway import (
    ENABLED,
    GATEWAY_LISTEN_BACKLOG,
    Gateway,
    GatewayHTTPServer,
    make_server,
)

CLAIM_A = "11111111-2222-4333-8444-555555555555"
CLAIM_B = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class _Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


def _make_site_mod(
    site: str,
    host: str,
    bookmaker: str,
    *,
    strict: bool = False,
    self_locked: bool = False,
) -> types.ModuleType:
    mod = types.ModuleType(f"yield_cdp_{site}")
    mod.SITE, mod.HOSTS, mod.SOURCE = site, (host,), "prematch"
    if strict:
        mod.REQUIRES_GENERATION = True
        mod.GENERATION_FENCED_MARKERS = True
    info_obj = BookmakerInfo(site, bookmaker, bookmaker, f"https://{host}/", True, False)

    class CaptureSource:
        info = info_obj

        def __init__(self, clock=None):
            self._clock = clock or time.time
            self.builder = BatchBuilder(self.info.bookmaker, "prematch", self._clock)
            self.fx: dict[str, Fixture] = {}
            self.collect_calls = 0
            self.status_calls = 0
            self.on_collect = None
            self.on_status = None
            if self_locked:
                self._lock = threading.RLock()

        def _do_accept(self, item):
            d = item.get("data")
            if not isinstance(d, dict) or "id" not in d:
                return "parse_error"
            at = d.get("capture_at", item["captured_at"])
            markets = []
            for mid, sels in (d.get("markets") or {"1x2": {"1": d.get("price", 2.1), "2": 2.0}}).items():
                markets.append(
                    Market(
                        mid,
                        mid,
                        tuple(Selection(sid, sid, price) for sid, price in sels.items()),
                        observed_at=at,
                        confirmed_at=at,
                        max_age=300.0,
                    )
                )
            self.fx[str(d["id"])] = Fixture(
                str(d["id"]),
                "A - B",
                "football",
                at,
                300.0,
                tuple(markets),
                sport="soccer",
                home="A",
                away="B",
                start=self._clock() + 3600.0,
                observed_at=at,
            )
            return None

        def accept(self, item):
            if self_locked:
                with self._lock:
                    return self._do_accept(item)
            return self._do_accept(item)

        def _do_collect(self):
            self.collect_calls += 1
            if callable(self.on_collect):
                self.on_collect()
            if not self.fx:
                return []
            return [self.builder.build([Item.of(f) for f in self.fx.values()], Health(True, "ok", (), 60.0))]

        def collect(self):
            if self_locked:
                with self._lock:
                    return self._do_collect()
            return self._do_collect()

        def resync(self, source):
            if self_locked:
                with self._lock:
                    self.builder.reset()
            else:
                self.builder.reset()

        def plan(self, now, peers):
            if self_locked:
                with self._lock:
                    return {"wanted": sorted(self.fx)}
            return {"wanted": sorted(self.fx)}

        def _do_status(self):
            self.status_calls += 1
            if callable(self.on_status):
                self.on_status()
            return {"fixtures": len(self.fx), "site": site}

        def status(self):
            if self_locked:
                with self._lock:
                    return self._do_status()
            return self._do_status()

    mod.CaptureSource = CaptureSource
    return mod


def _item(host: str, fid: str, at: float, *, generation=None, markets=None, capture_at=None, price=2.1) -> dict:
    data: dict = {"id": fid, "price": price}
    if markets is not None:
        data["markets"] = markets
    if capture_at is not None:
        data["capture_at"] = capture_at
    row: dict = {"url": f"https://{host}/api/detail/{fid}", "body": None, "data": data, "captured_at": at}
    if generation is not None:
        row["generation"] = generation
    return row


def _wait_pending(gw: Gateway, fid: str, timeout: float = 3.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = [r for r in gw.pending_verifications()["items"] if r["fixture_id"] == fid]
        if rows:
            return rows
        time.sleep(0.01)
    return []


class GatewayYieldTests(unittest.TestCase):
    def tearDown(self) -> None:
        locks.release_all()

    def test_http_server_listen_backlog_and_burst(self) -> None:
        self.assertGreaterEqual(GATEWAY_LISTEN_BACKLOG, 128)
        self.assertGreaterEqual(GatewayHTTPServer.request_queue_size, 128)
        self.assertTrue(issubclass(GatewayHTTPServer, ThreadingHTTPServer))

        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(
                ["synottip"],
                tmp,
                clock=clock,
                lock_dir="",
                modules={"synottip": _make_site_mod("synottip", "synottip.sk", "Synottip")},
            )
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odd")
            self.assertIsInstance(srv, GatewayHTTPServer)
            self.assertGreaterEqual(srv.request_queue_size, 128)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Concurrent burst above the old backlog=5 limit must succeed cleanly.
                with ThreadPoolExecutor(max_workers=16) as pool:
                    futs = [
                        pool.submit(
                            requests.get,
                            f"{base}/healthz" if i % 2 == 0 else f"{base}/api/status",
                            headers={"X-Odds-Token": "odd"},
                            timeout=5.0,
                        )
                        for i in range(16)
                    ]
                    codes = [f.result().status_code for f in futs]
                self.assertEqual(codes, [200] * 16)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_targeted_single_site_pump_on_refresh_preserves_fencing_and_verify_proof(self) -> None:
        clock = _Clock()
        mods = {
            "stake": _make_site_mod("stake", "stake.com", "Stake", strict=True, self_locked=True),
            "nike": _make_site_mod("nike", "nike.sk", "NikeSK", strict=True, self_locked=True),
            "synottip": _make_site_mod("synottip", "synottip.sk", "Synottip"),
            "tipsport": _make_site_mod("tipsport", "tipsport.sk", "TipsportSK", self_locked=True),
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["stake", "nike", "synottip", "tipsport"], tmp, clock=clock, lock_dir="", modules=mods)
            self.assertTrue(gw.states.set("stake", ENABLED, None, "operator"))
            self.assertTrue(gw.states.set("nike", ENABLED, None, "operator"))

            # Unclaimed gen 0 rejected by R17b fencing.
            r_unclaimed = gw.ingest([_item("stake.com", "s1", clock.t, generation=0)], "prematch")
            self.assertEqual(r_unclaimed["rejected"].get("stale_generation"), 1)

            claim = gw.claim_stake_generation(0, CLAIM_A)
            self.assertTrue(claim["ok"] and claim["generation"] == 1)

            # Seed initial stake fixture and pump once, then reset collect counters.
            self.assertEqual(gw.ingest([_item("stake.com", "s1", clock.t, generation=1)], "prematch")["accepted"], 1)
            gw.pump()
            for s in gw.sites.values():
                s.source.collect_calls = 0

            # 1) Positive Stake verify: ONLY stake.collect() runs; nike/synottip/tipsport stay at 0!
            out: list = []
            req = RefreshRequest(
                "Stake", "s1", market_ids=("1x2",), selection_ids=("1",), force_fresh=True, deadline_ms=3000
            )
            th = threading.Thread(target=lambda: out.append(gw.request_refresh(req)), daemon=True)
            th.start()
            rows = _wait_pending(gw, "s1")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].get("generation"), 1)
            rid = rows[0]["request_id"]

            # Stale / missing generation verify ACK must fail closed with stale_generation and keep ticket pending.
            self.assertEqual(gw.submit_verify_result(rid, ok_flag=True), "stale_generation")
            self.assertEqual(gw.submit_verify_result(rid, ok_flag=True, generation=0), "stale_generation")
            self.assertIn(rid, gw._pending_verifies)

            clock.t += 2.0
            self.assertEqual(
                gw.ingest([_item("stake.com", "s1", clock.t, generation=1, price=2.35)], "prematch")["accepted"], 1
            )
            self.assertIs(gw.submit_verify_result(rid, ok_flag=True, generation=1), True)
            th.join(timeout=5.0)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0].status, STATUS_REFRESHED, out[0])
            self.assertEqual(out[0].markets["1x2"]["prices"]["1"], 2.35)

            self.assertEqual(gw.sites["stake"].source.collect_calls, 1)
            self.assertEqual(gw.sites["nike"].source.collect_calls, 0)
            self.assertEqual(gw.sites["synottip"].source.collect_calls, 0)
            self.assertEqual(gw.sites["tipsport"].source.collect_calls, 0)

            # 2) Stale capture (confirmed_at < started_at) must still fail _verify_proof!
            out_stale: list = []
            req_stale = RefreshRequest(
                "Stake", "s2", market_ids=("1x2",), selection_ids=("1",), force_fresh=True, deadline_ms=3000
            )
            th2 = threading.Thread(target=lambda: out_stale.append(gw.request_refresh(req_stale)), daemon=True)
            th2.start()
            rows2 = _wait_pending(gw, "s2")
            self.assertEqual(len(rows2), 1)
            clock.t += 1.0
            self.assertEqual(
                gw.ingest(
                    [_item("stake.com", "s2", clock.t, generation=1, capture_at=clock.t - 50.0)], "prematch"
                )["accepted"],
                1,
            )
            self.assertIs(gw.submit_verify_result(rows2[0]["request_id"], ok_flag=True, generation=1), True)
            th2.join(timeout=5.0)
            self.assertEqual(out_stale[0].status, STATUS_ERROR)
            self.assertEqual(out_stale[0].error, "verify_proof_not_fresh")
            self.assertEqual(gw.sites["nike"].source.collect_calls, 0)
            self.assertEqual(gw.sites["synottip"].source.collect_calls, 0)
            self.assertEqual(gw.sites["tipsport"].source.collect_calls, 0)

            # 3) Missing requested selection must return STATUS_NOT_FOUND, never STATUS_REFRESHED.
            out_miss: list = []
            req_miss = RefreshRequest(
                "Stake", "s3", market_ids=("1x2",), selection_ids=("missing_sel",), force_fresh=True, deadline_ms=3000
            )
            th3 = threading.Thread(target=lambda: out_miss.append(gw.request_refresh(req_miss)), daemon=True)
            th3.start()
            rows3 = _wait_pending(gw, "s3")
            clock.t += 1.0
            self.assertEqual(
                gw.ingest(
                    [_item("stake.com", "s3", clock.t, generation=1, markets={"1x2": {"1": 2.0}})], "prematch"
                )["accepted"],
                1,
            )
            self.assertIs(gw.submit_verify_result(rows3[0]["request_id"], ok_flag=True, generation=1), True)
            th3.join(timeout=5.0)
            self.assertEqual(out_miss[0].status, STATUS_NOT_FOUND)
            self.assertEqual(out_miss[0].error, "requested_selection_missing")

            # 4) Generation change during verify must invalidate immediately (no false refresh).
            out_rot: list = []
            req_rot = RefreshRequest(
                "Stake", "s4", market_ids=("1x2",), selection_ids=("1",), force_fresh=True, deadline_ms=3000
            )
            th4 = threading.Thread(target=lambda: out_rot.append(gw.request_refresh(req_rot)), daemon=True)
            th4.start()
            rows4 = _wait_pending(gw, "s4")
            self.assertEqual(len(rows4), 1)
            revoke = gw.claim_stake_generation(1, f"revoke:{CLAIM_A}")
            self.assertTrue(revoke["ok"] and revoke["generation"] == 2)
            self.assertEqual(
                gw.submit_verify_result(rows4[0]["request_id"], ok_flag=True, generation=1),
                "stale_generation",
            )
            th4.join(timeout=5.0)
            self.assertEqual(out_rot[0].status, STATUS_ERROR)
            self.assertEqual(out_rot[0].error, "generation_changed_during_verify")

    def test_concurrent_targeted_pumps_for_different_sites_do_not_drop_either_site(self) -> None:
        clock = _Clock()
        mods = {
            "synottip": _make_site_mod("synottip", "synottip.sk", "Synottip"),
            "tipsport": _make_site_mod("tipsport", "tipsport.sk", "TipsportSK", self_locked=True),
            "nike": _make_site_mod("nike", "nike.sk", "NikeSK", strict=True, self_locked=True),
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["synottip", "tipsport", "nike"], tmp, clock=clock, lock_dir="", modules=mods)
            self.assertEqual(gw.ingest([_item("synottip.sk", "e1", clock.t)], "prematch")["accepted"], 1)
            self.assertEqual(gw.ingest([_item("tipsport.sk", "t1", clock.t)], "prematch")["accepted"], 1)
            gw.pump()
            for s in gw.sites.values():
                s.source.collect_calls = 0

            res: dict[str, object] = {}
            req_syn = RefreshRequest("Synottip", "e1", market_ids=("1x2",), selection_ids=("1",), force_fresh=True)
            req_tip = RefreshRequest("TipsportSK", "t1", market_ids=("1x2",), selection_ids=("1",), force_fresh=True)
            t1 = threading.Thread(target=lambda: res.__setitem__("syn", gw.request_refresh(req_syn)), daemon=True)
            t2 = threading.Thread(target=lambda: res.__setitem__("tip", gw.request_refresh(req_tip)), daemon=True)
            t1.start()
            t2.start()

            r_syn = _wait_pending(gw, "e1")
            r_tip = _wait_pending(gw, "t1")
            self.assertEqual((len(r_syn), len(r_tip)), (1, 1))

            clock.t += 2.0
            self.assertEqual(gw.ingest([_item("synottip.sk", "e1", clock.t, price=3.1)], "prematch")["accepted"], 1)
            self.assertEqual(gw.ingest([_item("tipsport.sk", "t1", clock.t, price=4.2)], "prematch")["accepted"], 1)

            # Hold _data_gate briefly so both targeted pumps queue simultaneously behind it.
            with gw._data_gate:
                self.assertIs(gw.submit_verify_result(r_syn[0]["request_id"], ok_flag=True), True)
                self.assertIs(gw.submit_verify_result(r_tip[0]["request_id"], ok_flag=True), True)
                time.sleep(0.05)

            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            self.assertEqual(res["syn"].status, STATUS_REFRESHED, res["syn"])
            self.assertEqual(res["tip"].status, STATUS_REFRESHED, res["tip"])
            self.assertEqual(res["syn"].markets["1x2"]["prices"]["1"], 3.1)
            self.assertEqual(res["tip"].markets["1x2"]["prices"]["1"], 4.2)
            # Nike was untouched throughout!
            self.assertEqual(gw.sites["nike"].source.collect_calls, 0)

    def test_status_on_self_locked_site_does_not_block_other_sites_ingest_or_pump(self) -> None:
        """Slow self-locked CaptureSource.status() (Nike/Stake/Tipsport) must not hold _data_gate or _lock."""
        clock = _Clock()
        mods = {
            "tipsport": _make_site_mod("tipsport", "tipsport.sk", "TipsportSK", self_locked=True),
            "synottip": _make_site_mod("synottip", "synottip.sk", "Synottip"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["tipsport", "synottip"], tmp, clock=clock, lock_dir="", modules=mods)
            entered = threading.Event()
            release = threading.Event()

            def slow_status():
                entered.set()
                release.wait(timeout=5.0)

            gw.sites["tipsport"].source.on_status = slow_status
            st_out: list = []
            st_thread = threading.Thread(target=lambda: st_out.append(gw.status()), daemon=True)
            st_thread.start()
            try:
                self.assertTrue(entered.wait(timeout=2.0), "status did not enter tipsport.source.status()")
                # While tipsport.status() is stalled, synottip ingest + targeted pump + refresh must finish immediately!
                ing_done = threading.Event()
                ing_res: list = []

                def do_synottip_work():
                    ing_res.append(gw.ingest([_item("synottip.sk", "fast1", clock.t)], "prematch"))
                    gw.pump("synottip")
                    ing_done.set()

                worker = threading.Thread(target=do_synottip_work, daemon=True)
                worker.start()
                self.assertTrue(
                    ing_done.wait(timeout=1.0),
                    "synottip ingest/pump blocked behind tipsport.status()!",
                )
                self.assertEqual(ing_res[0]["accepted"], 1)
                self.assertIsNotNone(gw.store.find_fixture("Synottip", "fast1", clock.t))
            finally:
                release.set()
                st_thread.join(timeout=5.0)
            self.assertEqual(len(st_out), 1)
            self.assertEqual(st_out[0]["sites"]["tipsport"]["package"]["site"], "tipsport")
            self.assertEqual(st_out[0]["sites"]["synottip"]["package"]["site"], "synottip")

    def test_status_on_unlocked_site_stays_serialized_with_ingest(self) -> None:
        """Unlocked CaptureSource (e.g. synottip) must still serialize status() with ingest() under _lock."""
        clock = _Clock()
        mods = {"synottip": _make_site_mod("synottip", "synottip.sk", "Synottip", self_locked=False)}
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["synottip"], tmp, clock=clock, lock_dir="", modules=mods)
            entered = threading.Event()
            release = threading.Event()

            def slow_status():
                entered.set()
                release.wait(timeout=5.0)

            gw.sites["synottip"].source.on_status = slow_status
            st_thread = threading.Thread(target=gw.status, daemon=True)
            st_thread.start()
            done = threading.Event()
            try:
                self.assertTrue(entered.wait(timeout=2.0))
                t_ing = threading.Thread(
                    target=lambda: (gw.ingest([_item("synottip.sk", "s1", clock.t)], "prematch"), done.set()),
                    daemon=True,
                )
                t_ing.start()
                self.assertFalse(done.wait(timeout=0.2), "ingest ran concurrently with unlocked source.status()!")
            finally:
                release.set()
                st_thread.join(timeout=5.0)
            self.assertTrue(done.wait(timeout=2.0))

    def test_full_pump_releases_locks_between_sites(self) -> None:
        """Full multi-site pump() releases _data_gate + _lock between sites so waiting ingest can interleave."""
        clock = _Clock()
        mods = {
            "synottip": _make_site_mod("synottip", "synottip.sk", "Synottip"),
            "tipsport": _make_site_mod("tipsport", "tipsport.sk", "TipsportSK", self_locked=True),
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["synottip", "tipsport"], tmp, clock=clock, lock_dir="", modules=mods)
            order: list[str] = []
            s1_entered = threading.Event()
            s1_release = threading.Event()

            def s1_collect():
                order.append("pump:synottip")
                s1_entered.set()
                s1_release.wait(timeout=5.0)

            def s2_collect():
                order.append("pump:tipsport")

            gw.sites["synottip"].source.on_collect = s1_collect
            gw.sites["tipsport"].source.on_collect = s2_collect

            # Queue a fast _lock operation while site 1 is running AND verify _data_gate was acquired per-site (2x).
            class _CountingGate:
                def __init__(self, inner):
                    self._inner = inner
                    self.enters = 0
                    self.exits = 0

                def __enter__(self):
                    self._inner.__enter__()
                    self.enters += 1
                    return self

                def __exit__(self, *exc):
                    self.exits += 1
                    return self._inner.__exit__(*exc)

            gate = _CountingGate(gw._data_gate)
            gw._data_gate = gate

            pump_th = threading.Thread(target=gw.pump, daemon=True)
            pump_th.start()
            self.assertTrue(s1_entered.wait(timeout=2.0))

            boost_done = threading.Event()

            def do_boost():
                gw.accept_boost("TipsportSK", ["t99"])
                order.append("boost:tipsport")
                boost_done.set()

            b_th = threading.Thread(target=do_boost, daemon=True)
            b_th.start()
            time.sleep(0.05)
            s1_release.set()
            pump_th.join(timeout=5.0)
            b_th.join(timeout=5.0)
            self.assertTrue(boost_done.is_set())
            self.assertEqual((gate.enters, gate.exits), (2, 2))
            self.assertIn("pump:synottip", order)
            self.assertIn("pump:tipsport", order)
            self.assertIn("boost:tipsport", order)

    def test_targeted_nike_pump_still_enforces_strict_freshness_watermark(self) -> None:
        clock = _Clock()
        mods = {
            "nike": _make_site_mod("nike", "nike.sk", "Niké", strict=True, self_locked=True),
            "synottip": _make_site_mod("synottip", "synottip.sk", "Synottip"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["nike", "synottip"], tmp, clock=clock, lock_dir="", modules=mods)
            self.assertTrue(gw.states.set("nike", ENABLED, None, "operator"))
            self.assertTrue(gw.claim_nike_generation(0, CLAIM_B)["ok"])
            self.assertEqual(gw.ingest([_item("nike.sk", "n1", clock.t, generation=1)], "prematch")["accepted"], 1)
            gw.pump("nike")
            self.assertEqual(gw.sites["synottip"].source.collect_calls, 0)
            (v,) = gw.store.sources("Niké", clock.t)
            self.assertTrue(v.usable)

            # Paused lifecycle must mark Nike unusable even via targeted pump("nike").
            pause_item = {
                "url": "https://nike.sk/__surebet_state",
                "body": None,
                "data": {"nike_lifecycle": "paused"},
                "captured_at": clock.t,
                "generation": 1,
            }
            self.assertEqual(gw.ingest([pause_item], "prematch")["accepted"], 1)
            gw.pump("nike")
            (v2,) = gw.store.sources("Niké", clock.t)
            self.assertFalse(v2.usable)
            self.assertEqual(v2.state, "paused")
            res = gw.request_refresh(RefreshRequest("Niké", "n1", market_ids=("1x2",), deadline_ms=500))
            self.assertEqual(res.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(res.source_state, "PAUSED")
            self.assertEqual(gw.sites["synottip"].source.collect_calls, 0)


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(GatewayYieldTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    run()
