"""Deterministic regression tests for Gateway, OddsStore, and Ingestion fuzz findings.

Run:
    python3 -m unittest surebet/tests/test_fuzz_gateway_regressions.py
    python3 -m surebet.tests.test_fuzz_gateway_regressions
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path

from surebet.cdp_gateway import gateway as gw_mod
from surebet.cdp_gateway.gateway import (
    ENABLED,
    Gateway,
    SiteStates,
    _bounded,
    _bounded_package,
    _lifecycle_report,
    make_server,
)
from surebet.ingestion import locks
from surebet.ingestion.adapter import BatchBuilder, BookmakerInfo, Item
from surebet.ingestion.contract import Fixture, Health, Market, Selection
from surebet.ingestion.refresh import RefreshRequest, RefreshResult, STATUS_ERROR


class _Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


def _fake_mod(site: str = "fakebook", hosts=("fake.example",), bookmaker="FakeBook", *, strict=False):
    m = types.ModuleType(f"reg_cdp_{site}")
    m.SITE, m.HOSTS, m.SOURCE = site, hosts, "prematch"
    if strict:
        m.GENERATION_FENCED_MARKERS = True
    info_obj = BookmakerInfo(site, bookmaker, bookmaker, f"https://{hosts[0]}/", True, False)

    class CaptureSource:
        info = info_obj

        def __init__(self, clock=None):
            self._clock = clock or time.time
            self.builder = BatchBuilder(self.info.bookmaker, "prematch", self._clock)
            self.fx: dict[str, Fixture] = {}

        def accept(self, item):
            d = item.get("data")
            if not isinstance(d, dict) or "id" not in d:
                return "parse_error"
            at = item["captured_at"]
            mk = Market("1x2", "1X2", (Selection("1", "A", d.get("price", 2.0)), Selection("2", "B", 2.0)),
                        observed_at=at, confirmed_at=at, max_age=300.0)
            self.fx[str(d["id"])] = Fixture(str(d["id"]), "A - B", "football", at, 300.0, (mk,),
                                            sport="soccer", home="A", away="B", start=at + 3600.0, observed_at=at)
            return None

        def collect(self):
            if not self.fx:
                return []
            return [self.builder.build([Item.of(f) for f in self.fx.values()], Health(True, "ok", (), 60.0))]

        def resync(self, source):
            self.builder.reset()

        def plan(self, now, peers):
            return {"wanted": sorted(self.fx)}

        def status(self):
            return {"fixtures": len(self.fx)}

    m.CaptureSource = CaptureSource
    return m


def _raw_http(port: int, raw_req: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
        s.settimeout(2.0)
        s.sendall(raw_req)
        chunks = []
        while part := s.recv(65536):
            chunks.append(part)
    data = b"".join(chunks)
    assert data, "server returned empty response (crashed)"
    sep = data.find(b"\r\n\r\n")
    assert sep > 0, data[:200]
    code = int(data[: data.find(b"\r\n")].split(b" ")[1])
    return code, data[sep + 4 :]


def _strict_json_loads(raw: bytes):
    def _no_nan(c):
        raise ValueError(f"non-standard JSON constant {c}")
    return json.loads(raw.decode("utf-8"), parse_constant=_no_nan)


class GatewayRegressionTests(unittest.TestCase):
    def tearDown(self):
        locks.release_all()

    def test_http_malformed_ipv6_url_returns_400(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_mod()})
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odd")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                for req in (
                    b"GET http://[::1/api/status HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Odds-Token: odd\r\nConnection: close\r\n\r\n",
                    b"POST http://[::1/api/ingest HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Ingest-Token: ing\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                ):
                    code, body = _raw_http(port, req)
                    self.assertEqual(code, 400)
                    _strict_json_loads(body)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_http_rejects_nan_infinity_and_never_emits_invalid_json(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_mod()})
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odd")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                for path, payload in (
                    ("/api/ingest", b'{"items":[{"url":"https://fake.example/__surebet_state","data":{"v":NaN},"captured_at":1800000000}]}'),
                    ("/api/extension-heartbeat", b'{"v":Infinity}'),
                ):
                    req = (
                        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Ingest-Token: ing\r\n"
                        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
                    ).encode() + payload
                    code, body = _raw_http(port, req)
                    self.assertEqual(code, 400, (path, code, body))
                    _strict_json_loads(body)
                # /api/status must emit strictly valid JSON (no NaN/Infinity)
                req_s = b"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Odds-Token: odd\r\nConnection: close\r\n\r\n"
                code, body = _raw_http(port, req_s)
                self.assertEqual(code, 200)
                _strict_json_loads(body)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_http_claim_rejects_trailing_newline_uuid_and_verify_result_strict_types(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["nike", "stake"], tmp, clock=clock, lock_dir="",
                         modules={"nike": _fake_mod("nike", ("nike.sk",), "NikeSK", strict=True),
                                  "stake": _fake_mod("stake", ("stake.com",), "Stake", strict=True)})
            gw.states.set("nike", ENABLED, None, "operator")
            gw.states.set("stake", ENABLED, None, "operator")
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odd")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Trailing newline in UUID claim MUST be rejected (400)
                for path, claim in (
                    ("/api/ingest-nike-generation", "12345678-1234-1234-1234-1234567890ab\n"),
                    ("/api/ingest-stake-generation", "revoke:12345678-1234-1234-1234-1234567890ab\n"),
                ):
                    payload = json.dumps({"previous": 0, "claim": claim}).encode()
                    req = (
                        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Ingest-Token: ing\r\n"
                        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
                    ).encode() + payload
                    code, body = _raw_http(port, req)
                    self.assertEqual(code, 400, (path, code, body))

                # /api/ingest-verify-result rejects non-str request_id and non-bool ok ("false")
                for bad_body in (
                    {"request_id": "req_1", "ok": "false"},
                    {"request_id": None, "ok": True},
                    {"request_id": ["r1"], "ok": True},
                ):
                    payload = json.dumps(bad_body).encode()
                    req = (
                        f"POST /api/ingest-verify-result HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Ingest-Token: ing\r\n"
                        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
                    ).encode() + payload
                    code, body = _raw_http(port, req)
                    self.assertEqual(code, 400, (bad_body, code, body))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_nonstrict_malformed_generation_rejected_and_negative_captured_at_rejected(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_mod()})
            for bad_gen in ("999", True, False, 1.5, float("nan"), float("inf"), [0], {"g": 0}):
                r = gw.ingest([{"url": "https://fake.example/x", "data": {"id": "e1", "price": 2.1},
                                "captured_at": clock.t, "generation": bad_gen}])
                self.assertEqual(r["accepted"], 0, (bad_gen, r))
                self.assertEqual(r["rejected"].get("stale_generation"), 1, (bad_gen, r))
            for bad_at in (0, -1, -1e12, float("nan"), float("inf"), True):
                r = gw.ingest([{"url": "https://fake.example/x", "data": {"id": "e1", "price": 2.1},
                                "captured_at": bad_at}])
                self.assertEqual(r["accepted"], 0, (bad_at, r))
                self.assertEqual(r["rejected"].get("bad_captured_at"), 1, (bad_at, r))

    def test_strict_stripped_lifecycle_does_not_spoof_contact_or_accept_bogus_lifecycle(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["stake"], tmp, clock=clock, lock_dir="",
                         modules={"stake": _fake_mod("stake", ("stake.com",), "Stake", strict=True)})
            gw.states.set("stake", ENABLED, None, "operator")
            assert gw.claim_stake_generation(0, str(uuid.uuid4()))["ok"]
            # Bogus lifecycle dict from stale gen 0 must be rejected
            r_bogus = gw.ingest([{
                "url": "https://stake.com/__surebet_state",
                "data": {"lifecycle": {"bad": "junk"}},
                "captured_at": clock.t,
                "generation": 0,
            }])
            self.assertEqual(r_bogus["rejected"].get("stale_generation"), 1, r_bogus)
            self.assertIsNone(gw.sites["stake"].contact_at)
            # Valid stop ACK from stale gen 0 relays lifecycle but MUST NOT set contact_at
            r_valid = gw.ingest([{
                "url": "https://stake.com/__surebet_state",
                "data": {"lifecycle": {"site": "stake", "phase": "stopped", "generation": 0, "at": clock.t}},
                "captured_at": clock.t,
                "generation": 0,
            }])
            self.assertEqual(r_valid["accepted"], 1, r_valid)
            self.assertIsNotNone(gw.sites["stake"].lifecycle)
            self.assertIsNone(gw.sites["stake"].contact_at)

    def test_lifecycle_report_huge_int_and_bounded_nan_circular(self):
        self.assertIsNone(_lifecycle_report("stake", {"lifecycle": {"site": "stake", "phase": "stopped",
                                                                    "generation": 1, "at": 10**400}}, 1800000000.0))
        circ: dict = {"a": 1}
        circ["self"] = circ
        out_b = _bounded({"nan": float("nan"), "inf": float("inf")})
        out_p = _bounded_package({"market_review": [circ, {"nan": float("nan")}], "rest": circ})
        json.dumps(out_b, allow_nan=False, default=str)
        json.dumps(out_p, allow_nan=False, default=str)

    def test_accept_boost_filters_non_str_ids_and_non_finite_ttl(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_mod()})
            gw.accept_boost("FakeBook", ["fx1", 123, None, ""], ttl_sec=float("inf"))  # type: ignore[list-item]
            self.assertEqual(gw.active_boosts("fakebook", clock.t), ["fx1"])
            self.assertEqual(gw.active_boosts("fakebook", clock.t + 10_000.0), [])
            self.assertIsInstance(gw.plan(), dict)

    def test_duplicate_inflight_verify_request_id_does_not_clobber_live_ticket(self):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_mod()})
            t1_res: list[RefreshResult] = []
            def _first():
                req = RefreshRequest("FakeBook", "fx_a", request_id="dup_rid_1", deadline_ms=1500, force_fresh=True)
                t1_res.append(gw.request_refresh(req))
            t1 = threading.Thread(target=_first)
            t1.start()
            deadline = time.monotonic() + 2.0
            parked = False
            while time.monotonic() < deadline:
                if any(it["request_id"] == "dup_rid_1" for it in gw.pending_verifications()["items"]):
                    parked = True
                    break
                time.sleep(0.005)
            self.assertTrue(parked)
            r2 = gw.request_refresh(RefreshRequest("FakeBook", "fx_b", request_id="dup_rid_1", deadline_ms=500, force_fresh=True))
            self.assertEqual(r2.status, STATUS_ERROR)
            self.assertEqual(r2.error, "duplicate_request_id")
            # First ticket is still intact
            self.assertIs(gw.submit_verify_result("dup_rid_1", ok_flag=False, error="done_first"), True)
            t1.join(timeout=3.0)
            self.assertEqual(len(t1_res), 1)

    def test_clean_fixture_for_freshness_handles_non_market_items(self):
        good_m = Market("m1", "1X2", (Selection("1", "A", 2.0),), confirmed_at=1800000000.0, max_age=300.0)
        fx = Fixture("f1", "A - B", "football", 1800000000.0, 300.0, (good_m, 123),  # type: ignore[arg-type]
                     sport="soccer", home="A", away="B", start=1800003600.0)
        cleaned = Gateway._clean_fixture_for_freshness(fx)
        self.assertIsNotNone(cleaned)
        self.assertEqual([m.id for m in cleaned.markets], ["m1"])


if __name__ == "__main__":
    unittest.main()
