"""HTTP integration & safety tests for read-only Inspector analytics & policy routes.

Proves:
- All 4 new read-only endpoints enforce `_operator_ok()` (403 on non-operator/foreign Origin).
- Strict query validation rejects client-supplied filesystem paths & malformed parameters (400).
- Strictly read-only SQLite (`?mode=ro`, chmod 0444 DB inside 0555 dir, byte-identical SHA-256,
  zero `-wal`/`-shm`/`-journal` files created).
- Zero side effects on `/api/arb` (none of the read-only endpoints call `arb.state()`).
- Graceful HTTP 200 `{available: False}` on missing/empty DB or missing report files.
- BetTracker realized metrics included ONLY when already unlocked; locked degrades cleanly.
- "Collect all, classify few" preserved (`arbitrage_eligible: False`, zero Hub mutations).
- Persisted `25 EUR` default owner stake untouched across reads and legacy policy loads;
  `POST /api/arb/start` round-trips the 5 new editable policy fields cleanly.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from ..ingestion.contract import Batch, Fixture, Health, Market, OPEN, SNAPSHOT, Selection
from ..owner_stake import owner_record
from .arb import ArbSearch
from .arb_history import ArbHistory
from .hub import Hub
from .server import make_server
from .tests_arb_analytics import _seed as _seed_history


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _http(addr: tuple[str, int], method: str, path: str, *, headers: dict | None = None,
          body: dict | None = None) -> tuple[int, dict]:
    raw = None
    hdrs = dict(headers or {})
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    with closing(http.client.HTTPConnection(*addr, timeout=15)) as conn:
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, json.loads(data.decode("utf-8"))


class _SpyArb(ArbSearch):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.state_calls = 0

    def state(self) -> dict:
        self.state_calls += 1
        return super().state()


def _seed_unclassified_hub(hub: Hub, now: float) -> None:
    """Populate Hub with two bookmakers sharing an event with unclassified corners markets."""
    for book, fid, mname in (
        ("FortunaSK", "f-101", "Počet rohov"),
        ("NikeSK", "n-202", "Total Corners"),
    ):
        fx = Fixture(
            id=fid,
            name="Slovan Bratislava - Spartak Trnava",
            sport_raw="Futbal",
            sport="soccer",
            competition="Niké liga",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            start=now + 7200.0,
            live=False,
            status=OPEN,
            complete=True,
            confirmed_at=now - 5.0,
            max_age=120.0,
            markets=(
                Market(
                    id="raw-corners",
                    name=mname,
                    type_id="corners_raw",
                    semantics=None,
                    status=OPEN,
                    confirmed_at=now - 5.0,
                    max_age=120.0,
                    selections=(
                        Selection(id="s1", name="Over 9.5", price=1.90, status=OPEN),
                        Selection(id="s2", name="Under 9.5", price=1.90, status=OPEN),
                    ),
                ),
            ),
        )
        batch = Batch(
            bookmaker=book,
            source="prematch",
            epoch="ep1",
            seq=1,
            kind=SNAPSHOT,
            at=now - 4.0,
            fixtures=(fx,),
            health=Health(True, "connected", (), 120.0),
        )
        ln = hub.lane(book)
        assert ln is not None
        res = ln.store.apply(batch)
        assert res.status == "applied", res


class AnalyticsRoutesTest(unittest.TestCase):
    def test_operator_origin_guard_and_strict_query_params(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub([], {}, clock=lambda: now, history_dir=str(Path(tmp) / "hist"))
            try:
                arb = _SpyArb(hub, clock=lambda: now)
                # 1. operator_origin=None -> all 4 routes return 403
                with make_server(hub, arb, port=0, operator_origin=None) as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        host = f"127.0.0.1:{srv.server_address[1]}"
                        for ep in (
                            "/api/analytics/scorecard",
                            "/api/analytics/market-prioritizer",
                            "/api/execution-policy/presets",
                            "/api/analytics/shadow-report",
                        ):
                            code, body = _http(srv.server_address, "GET", ep, headers={"Host": host})
                            self.assertEqual(code, 403, ep)
                            self.assertEqual(body["error"], "operator_origin")
                        self.assertEqual(arb.state_calls, 0)
                    finally:
                        srv.shutdown()

                # 2. configured operator_origin -> foreign Origin rejected; invalid/path params rejected
                with make_server(hub, arb, port=0, operator_origin="http://127.0.0.1:18799") as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        op_hdr = {"Host": "127.0.0.1:18799"}
                        bad_origin = {"Host": "127.0.0.1:18799", "Origin": "http://127.0.0.1:18800"}
                        for ep in (
                            "/api/analytics/scorecard",
                            "/api/analytics/market-prioritizer",
                            "/api/execution-policy/presets",
                            "/api/analytics/shadow-report",
                        ):
                            code, _ = _http(srv.server_address, "GET", ep, headers=bad_origin)
                            self.assertEqual(code, 403, ep)

                        # Reject arbitrary client paths, bad ints, unknown params, duplicates
                        for bad_ep in (
                            "/api/analytics/shadow-report?report_path=/etc/passwd",
                            "/api/analytics/shadow-report?snapshot_db_path=/tmp/x.db",
                            "/api/analytics/shadow-report?source=evil",
                            "/api/analytics/shadow-report?source=file&source=snapshot",
                            "/api/analytics/scorecard?low_sample_n=0",
                            "/api/analytics/scorecard?low_sample_n=abc",
                            "/api/analytics/scorecard?extra=1",
                            "/api/analytics/market-prioritizer?limit=999",
                            "/api/analytics/market-prioritizer?low_sample_n=-5",
                            "/api/execution-policy/presets?foo=bar",
                        ):
                            code, _ = _http(srv.server_address, "GET", bad_ep, headers=op_hdr)
                            self.assertEqual(code, 400, bad_ep)
                        self.assertEqual(arb.state_calls, 0)
                    finally:
                        srv.shutdown()
            finally:
                hub.close()

    def test_readonly_snapshot_routes_and_zero_arb_side_effects(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_dir = root / "ro_hist"
            db_dir.mkdir()
            db_path = db_dir / "arb_history.sqlite3"
            _seed_history(str(db_path))
            # Remove any WAL/SHM left by seeding, then freeze file & directory read-only
            for sidecar in (db_dir / "arb_history.sqlite3-wal", db_dir / "arb_history.sqlite3-shm",
                            db_dir / "arb_history.sqlite3-journal"):
                sidecar.unlink(missing_ok=True)
            before_sha = _sha256(db_path)
            before_mtime = db_path.stat().st_mtime_ns
            before_entries = sorted(os.listdir(db_dir))

            class _HistoryRef:
                path = str(db_path)

            hub = Hub([], {}, clock=lambda: now, history_dir=str(root / "lane_hist"))
            _seed_unclassified_hub(hub, now)
            arb = _SpyArb(hub, clock=lambda: now)
            arb.history = _HistoryRef()

            os.chmod(db_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # 0444
            os.chmod(db_dir, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)  # 0555
            try:
                with make_server(
                    hub,
                    arb,
                    port=0,
                    operator_origin="http://127.0.0.1:18799",
                    bettracker_enabled=True,
                ) as srv:
                    self.assertGreaterEqual(srv.request_queue_size, 128)
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        hdr = {"Host": "127.0.0.1:18799"}

                        # 1. Scorecard (locked BetTracker by default) + cached repeat hit (strictly RO)
                        code, sc = _http(srv.server_address, "GET", "/api/analytics/scorecard?low_sample_n=20", headers=hdr)
                        self.assertEqual(code, 200)
                        self.assertTrue(sc["available"])
                        self.assertEqual(sc["bettracker"], {"included": False, "status": "locked"})
                        self.assertEqual(sc["episodes_total"], 5)
                        self.assertTrue(sc["summary"]["low_sample_warning"])
                        self.assertTrue(len(sc["bookmakers"]) >= 2)
                        self.assertTrue(all(b["realized"] is None for b in sc["bookmakers"]))
                        code_c, sc_c = _http(srv.server_address, "GET", "/api/analytics/scorecard?low_sample_n=20", headers=hdr)
                        self.assertEqual(code_c, 200)
                        self.assertEqual(sc_c, sc)
                        self.assertGreaterEqual(srv._scorecard_cache.hits, 1)

                        # 2. Unclassified Market Prioritizer ("Collect all, classify few")
                        code, mp = _http(srv.server_address, "GET", "/api/analytics/market-prioritizer?limit=20&low_sample_n=10", headers=hdr)
                        self.assertEqual(code, 200)
                        self.assertTrue(mp["available"])
                        self.assertEqual(mp["policy"], "collect_all_classify_few")
                        self.assertFalse(mp["arbitrage_eligible"])
                        self.assertGreaterEqual(len(mp["candidates"]), 1)
                        top = mp["candidates"][0]
                        self.assertFalse(top["arbitrage_eligible"])
                        self.assertEqual(top["bookmaker_count"], 2)
                        self.assertTrue(top["low_sample_warning"])
                        # Confirm Hub raw market was NOT classified/mutated
                        for bk, fid in (("FortunaSK", "f-101"), ("NikeSK", "n-202")):
                            ln = hub.lane(bk, create=False)
                            self.assertIsNotNone(ln)
                            srcs = ln.store.sources(bk, now)
                            self.assertEqual(len(srcs), 1)
                            fx = next(f for f in srcs[0].fixtures if f.id == fid)
                            self.assertIsNone(fx.markets[0].semantics)

                        # 3. Shadow Report (file mode from committed repo summary.json)
                        code, sr = _http(srv.server_address, "GET", "/api/analytics/shadow-report?source=auto", headers=hdr)
                        self.assertEqual(code, 200)
                        self.assertTrue(sr["available"])
                        self.assertEqual(sr["source_kind"], "report_file")
                        self.assertTrue(sr["is_simulated"])
                        self.assertIn("SIMULATION", sr["calibrated_simulation_disclaimer"].upper())
                        lats = {row["latency_sec"] for row in sr["latency_sweep"]}
                        self.assertTrue({2.0, 5.0, 10.0, 15.0}.issubset(lats))
                        self.assertTrue(any(p["pair"] == "Stake × Synottip" and p["double_no_online_storno"]
                                            for p in sr["pair_realizable_pl"]))

                        # 4. Shadow Report (strictly read-only in-memory snapshot replay of chmod 0444 DB)
                        code, snap = _http(srv.server_address, "GET", "/api/analytics/shadow-report?source=snapshot&low_sample_n=20", headers=hdr)
                        self.assertEqual(code, 200)
                        self.assertEqual(snap["source_kind"], "snapshot_replay")
                        self.assertTrue(snap["is_simulated"])
                        self.assertTrue(snap["anonymized"])
                        self.assertIn("SIMULATION", snap["calibrated_simulation_disclaimer"].upper())

                        # 5. Policy Presets (read-only)
                        code, pr = _http(srv.server_address, "GET", "/api/execution-policy/presets", headers=hdr)
                        self.assertEqual(code, 200)
                        preset_ids = [p["id"] for p in pr["presets"]]
                        self.assertEqual(preset_ids, ["default", "conservative", "balanced"])
                        self.assertIn("Stake × Synottip", pr["double_no_storno_pairs"])

                        # ZERO /api/arb side effects!
                        self.assertEqual(arb.state_calls, 0)
                    finally:
                        srv.shutdown()

                # Prove DB file is byte-identical with zero WAL/SHM/journal sidecars created
                self.assertEqual(_sha256(db_path), before_sha)
                self.assertEqual(db_path.stat().st_mtime_ns, before_mtime)
                self.assertEqual(sorted(os.listdir(db_dir)), before_entries)
            finally:
                os.chmod(db_dir, stat.S_IRWXU)
                os.chmod(db_path, stat.S_IRUSR | stat.S_IWUSR)
                hub.close()

    def test_missing_db_missing_report_and_unlocked_bettracker(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = Hub([], {}, clock=lambda: now, history_dir=str(root / "hist"))
            arb = _SpyArb(hub, clock=lambda: now)
            arb.history = None
            missing_report = root / "does-not-exist.json"
            with make_server(
                hub,
                arb,
                port=0,
                operator_origin="http://127.0.0.1:18799",
                shadow_report_path=missing_report,
            ) as srv:
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    hdr = {"Host": "127.0.0.1:18799"}
                    code, sc = _http(srv.server_address, "GET", "/api/analytics/scorecard", headers=hdr)
                    self.assertEqual(code, 200)
                    self.assertFalse(sc["available"])
                    self.assertEqual(sc["bookmakers"], [])

                    code, sr = _http(srv.server_address, "GET", "/api/analytics/shadow-report?source=file", headers=hdr)
                    self.assertEqual(code, 200)
                    self.assertFalse(sr["available"])
                    self.assertIn("SIMULATION", sr["calibrated_simulation_disclaimer"].upper())

                    code, snap = _http(srv.server_address, "GET", "/api/analytics/shadow-report?source=snapshot", headers=hdr)
                    self.assertEqual(code, 200)
                    self.assertFalse(snap["available"])
                finally:
                    srv.shutdown()

            # Unlocked BetTracker metrics passed explicitly -> realized populated cleanly
            db_path = root / "arb_history.sqlite3"
            _seed_history(str(db_path))

            class _HistRef:
                path = str(db_path)

            arb.history = _HistRef()
            unlocked_bt = {
                "status": "unlocked",
                "by_bookmaker": {
                    "FortunaSK": {
                        "n": 25,
                        "accepted": 22,
                        "rejected": 3,
                        "cancelled": 0,
                        "unknown": 0,
                        "turnover_eur": 300.0,
                        "pnl_eur": 8.40,
                        "roi_pct": 2.8,
                    }
                },
            }
            try:
                # Raw Coordinator-like object without explicit unlock attestation MUST fail closed as locked
                class _RawCoord:
                    def __init__(self):
                        self.store = type("_S", (), {"path": str(db_path)})()
                        self.path = str(root / "scanner_state.json")

                with make_server(
                    hub,
                    arb,
                    port=0,
                    operator_origin="http://127.0.0.1:18799",
                    bettracker_enabled=True,
                    bettracker_reader=_RawCoord(),
                ) as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        code, sc_raw = _http(
                            srv.server_address,
                            "GET",
                            "/api/analytics/scorecard",
                            headers={"Host": "127.0.0.1:18799"},
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(sc_raw["bettracker"], {"included": False, "status": "locked"})
                        self.assertTrue(all(b["realized"] is None for b in sc_raw["bookmakers"]))
                    finally:
                        srv.shutdown()

                with make_server(
                    hub,
                    arb,
                    port=0,
                    operator_origin="http://127.0.0.1:18799",
                    bettracker_enabled=True,
                    bettracker_reader=unlocked_bt,
                ) as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        code, sc = _http(
                            srv.server_address,
                            "GET",
                            "/api/analytics/scorecard",
                            headers={"Host": "127.0.0.1:18799"},
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(sc["bettracker"], {"included": True, "status": "unlocked"})
                        fortuna = next(b for b in sc["bookmakers"] if b["bookmaker"] == "FortunaSK")
                        self.assertIsNotNone(fortuna["realized"])
                        self.assertEqual(fortuna["realized"]["n"], 25)
                        self.assertEqual(fortuna["realized"]["pnl_eur"], 8.4)
                    finally:
                        srv.shutdown()
            finally:
                hub.close()

    def test_owner_stake_25_preserved_and_policy_roundtrip(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stake_file = root / "owner_stake.json"
            # Legacy 7-key policy file with default 25 EUR stake
            legacy = {
                "total_stake": 25,
                "execution": {
                    "leg_limit": 15,
                    "daily_limit": 4,
                    "daily_cap": 0,
                    "start": "08:00",
                    "end": "22:00",
                    "spacing": 0,
                    "two_only": True,
                },
            }
            stake_file.write_text(json.dumps(legacy), encoding="utf-8")
            before_text = stake_file.read_text(encoding="utf-8")

            hub = Hub([], {}, clock=lambda: now, history_dir=str(root / "hist"))
            _seed_unclassified_hub(hub, now)
            arb = ArbSearch(hub, clock=lambda: now)
            # Keep arb.start fast without spawning background loop issues; eligibility is true with 2 books
            with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(stake_file)}):
                with make_server(hub, arb, port=0, operator_origin="http://127.0.0.1:18799") as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        hdr = {"Host": "127.0.0.1:18799"}
                        # Reading presets & /api/arb must NEVER modify owner_stake.json or 25 EUR stake
                        code, _ = _http(srv.server_address, "GET", "/api/execution-policy/presets", headers=hdr)
                        self.assertEqual(code, 200)
                        code, arb_state = _http(srv.server_address, "GET", "/api/arb", headers=hdr)
                        self.assertEqual(code, 200)
                        self.assertEqual(arb_state["execution"]["stake"], 25)
                        self.assertEqual(arb_state["execution"]["double_no_storno_action"], "warn")
                        self.assertEqual(arb_state["execution"]["latency_warn_soft_sec"], 10.0)
                        self.assertEqual(arb_state["execution"]["latency_warn_hard_sec"], 15.0)
                        self.assertEqual(stake_file.read_text(encoding="utf-8"), before_text)

                        # Explicitly saving updated rules via POST /api/arb/start with 25 EUR stake
                        post_hdr = {"Host": "127.0.0.1:18799", "Origin": "http://127.0.0.1:18799"}
                        updated_exec = {
                            "leg_limit": 15,
                            "daily_limit": 8,
                            "daily_cap": 0,
                            "start": "08:00",
                            "end": "22:00",
                            "spacing": 45,
                            "two_only": True,
                            "double_no_storno_action": "block",
                            "blocked_pairs": ["Stake × Synottip"],
                            "pair_risk_overrides": {"FortunaSK × Stake": "warn"},
                            "latency_warn_soft_sec": 10.0,
                            "latency_warn_hard_sec": 15.0,
                        }
                        with patch.object(arb, "start", wraps=arb.start):
                            code, res = _http(
                                srv.server_address,
                                "POST",
                                "/api/arb/start",
                                headers=post_hdr,
                                body={"min_profit": 1.0, "stake": 25, "execution": updated_exec},
                            )
                        self.assertEqual(code, 200, res)
                        self.assertTrue(res["ok"])
                        self.assertEqual(res["state"]["execution"]["daily_limit"], 8)
                        self.assertEqual(res["state"]["execution"]["spacing"], 45)
                        self.assertEqual(res["state"]["execution"]["double_no_storno_action"], "block")
                        self.assertEqual(res["state"]["execution"]["blocked_pairs"], ["Stake × Synottip"])
                        self.assertEqual(res["state"]["execution"]["stake"], 25)
                        # Verify persisted file retained 25 EUR stake and saved new policy fields
                        saved = owner_record()
                        self.assertEqual(saved["total_stake"], 25)
                        self.assertEqual(saved["execution"]["double_no_storno_action"], "block")
                        self.assertEqual(saved["execution"]["blocked_pairs"], ["Stake × Synottip"])

                        # Invalid latency cutoff (hard < soft) rejected with 400
                        bad_exec = {**updated_exec, "latency_warn_soft_sec": 20.0, "latency_warn_hard_sec": 10.0}
                        code, err = _http(
                            srv.server_address,
                            "POST",
                            "/api/arb/start",
                            headers=post_hdr,
                            body={"min_profit": 1.0, "stake": 25, "execution": bad_exec},
                        )
                        self.assertEqual(code, 400)
                        self.assertIn("error", err)
                    finally:
                        arb.stop()
                        srv.shutdown()
                        hub.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
