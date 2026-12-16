"""Offline unit & real loopback AF_UNIX tests for deploy/phase-b/pilot-broker/phaseb-pilot-broker."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKER_DIR = Path(__file__).resolve().parent
BROKER_BIN = BROKER_DIR / "phaseb-pilot-broker"
SYSTEMD_DIR = BROKER_DIR / "systemd"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.inspector.pilot_routes import (  # noqa: E402
    PilotApiError,
    UnixSocketAuditReader,
    UnixSocketSessionBridge,
)


def _load_broker_module():
    loader = importlib.machinery.SourceFileLoader("phaseb_pilot_broker_mod", str(BROKER_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


BROKER = _load_broker_module()

MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01\xe2!\xbc3"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _BrokerServerThread:
    def __init__(self, sock_path: Path, handler, *, allowed_uids: set[int]) -> None:
        self._sock_path = sock_path
        self._handler = handler
        self._allowed = allowed_uids
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Path:
        if self._sock_path.exists():
            self._sock_path.unlink()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self._sock_path))
        os.chmod(str(self._sock_path), 0o600)
        self._listener.listen(8)
        self._thread = threading.Thread(
            target=BROKER.serve_forever,
            args=(self._listener, self._handler),
            kwargs={"allowed_uids": self._allowed, "stop_flag": self._stop.is_set},
            daemon=True,
        )
        self._thread.start()
        return self._sock_path

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        try:
            if self._sock_path.exists():
                self._sock_path.unlink()
        except OSError:
            pass


class TestPilotBroker(unittest.TestCase):
    def test_empty_allowlist_fails_closed(self) -> None:
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            ok, reason = BROKER._check_peer_cred(s1, set())
            self.assertFalse(ok)
            self.assertEqual(reason, "empty_allowlist")
        finally:
            s1.close()
            s2.close()

    def test_audit_broker_roundtrip_with_unix_socket_audit_reader(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_broker_audit_") as td:
            root = Path(td)
            audit_dir = root / "audit"
            aid = "20261216T140000Z_dryrun_fn01"
            adir = audit_dir / aid
            adir.mkdir(parents=True, mode=0o700)
            (adir / "attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": aid,
                        "mode": "DRY_RUN",
                        "status": "DRY_RUN_COMPLETE",
                        "started_at": 1797430000.0,
                        "date_bratislava": "2026-12-16",
                        "event_name": "Slovan vs Kosice",
                        "leg1_bookmaker": "FortunaSK",
                        "leg2_bookmaker": "NikeSK",
                    }
                ),
                encoding="utf-8",
            )
            (adir / "timeline.jsonl").write_text(
                json.dumps(
                    {
                        "step_seq": 1,
                        "ts_utc": "2026-12-16T14:00:01.000Z",
                        "bookmaker": "FortunaSK",
                        "leg": "LEG1",
                        "action": "dry_run_stop_before_submit",
                        "outcome": "ok",
                        "before_screenshot": "0001_before.png",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (adir / "0001_before.png").write_bytes(MINIMAL_PNG)
            (adir / "not_a_png.png").write_bytes(b"NOT_PNG_DATA")

            sock_path = Path("/tmp") / f"sb_audit_test_{os.getpid()}.sock"
            handler = BROKER.AuditBrokerHandler(audit_dir)
            with _BrokerServerThread(sock_path, handler, allowed_uids={os.geteuid()}):
                reader = UnixSocketAuditReader(sock_path)
                self.assertEqual(reader.count_attempts(), 1)
                listed = reader.list_attempts(limit=10, offset=0)
                self.assertEqual(listed["total"], 1)
                self.assertEqual(listed["items"][0]["attempt_id"], aid)
                detail = reader.read_attempt(aid)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["attempt_id"], aid)
                self.assertEqual(len(detail["timeline"]), 1)
                self.assertEqual(
                    detail["timeline"][0]["before_screenshot_url"],
                    f"/api/pilot/audits/{aid}/screenshot/0001_before.png",
                )
                self.assertEqual(reader.read_screenshot_bytes(aid, "0001_before.png"), MINIMAL_PNG)
                self.assertIsNone(reader.read_screenshot_bytes(aid, "not_a_png.png"))
                self.assertIsNone(reader.read_attempt("20261216T000000Z_missing"))

                with self.assertRaises(PilotApiError) as cm:
                    reader.read_screenshot_bytes(aid, "../attempt.json")
                self.assertEqual(cm.exception.status, 400)

    def test_session_broker_roundtrip_with_unix_socket_session_bridge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_broker_sess_") as td:
            helper = Path(td) / "fake_vnc_login_profile.py"
            helper.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "sub = args[0] if args else ''\n"
                "if sub == 'start' and args[1] == 'FortunaSK':\n"
                "    print(json.dumps({'ok': True, 'status': 'started', 'bookmaker': 'FortunaSK', 'vnc_port': 5999, 'vnc_bind': '127.0.0.1:5999'}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'start' and args[1] == 'NikeSK':\n"
                "    print(json.dumps({'ok': False, 'error': 'conflict', 'detail': 'FortunaSK active', 'active_bookmaker': 'FortunaSK'}))\n"
                "    raise SystemExit(14)\n"
                "if sub == 'stop':\n"
                "    print(json.dumps({'ok': True, 'status': 'stopped'}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'check-session':\n"
                "    print(json.dumps({'ok': True, 'bookmaker': args[1], 'status': 'logged_out', 'logged_in': False, 'guest_detected': True, 'checked_at': 1797430000.0}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'logout-profile':\n"
                "    print(json.dumps({'ok': True, 'bookmaker': args[1], 'status': 'logged_out', 'cookies_wiped': True}))\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            os.chmod(str(helper), 0o700)

            sock_path = Path("/tmp") / f"sb_sess_test_{os.getpid()}.sock"
            handler = BROKER.SessionBrokerHandler(helper, use_systemd_run_for_probe=False)
            with _BrokerServerThread(sock_path, handler, allowed_uids={os.geteuid()}):
                bridge = UnixSocketSessionBridge(sock_path)
                res_start = bridge.login_start("FortunaSK")
                self.assertTrue(res_start["ok"])
                self.assertEqual(res_start["vnc_port"], 5999)

                with self.assertRaises(PilotApiError) as cm_conflict:
                    bridge.login_start("NikeSK")
                self.assertEqual(cm_conflict.exception.status, 409)
                self.assertEqual(cm_conflict.exception.code, "session_conflict")
                self.assertEqual(cm_conflict.exception.extra.get("active_bookmaker"), "FortunaSK")

                res_chk = bridge.check("FortunaSK")
                self.assertEqual(res_chk["status"], "logged_out")
                self.assertFalse(res_chk["logged_in"])

                res_out = bridge.logout("FortunaSK")
                self.assertTrue(res_out["cookies_wiped"])

                res_stop = bridge.login_stop("FortunaSK")
                self.assertEqual(res_stop["status"], "stopped")

                with self.assertRaises(PilotApiError) as cm_bk:
                    bridge.check("TipsportSK")
                self.assertEqual(cm_bk.exception.status, 400)

    def test_session_broker_systemd_run_wrapping_for_root_probe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_broker_sd_") as td:
            helper = Path(td) / "vnc-login-profile"
            helper.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(helper), 0o700)
            captured: list[list[str]] = []

            def _fake_run(cmd, **_kw):
                captured.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "bookmaker": "FortunaSK", "status": "logged_out", "logged_in": False}),
                    stderr="",
                )

            orig_which = BROKER.shutil.which
            BROKER.shutil.which = lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else orig_which(name)
            try:
                handler = BROKER.SessionBrokerHandler(helper, run_fn=_fake_run, use_systemd_run_for_probe=True)
                res = handler.handle({"action": "check", "bookmaker": "FortunaSK", "mode": "probe"})
                self.assertEqual(res["http_status"], 200)
                self.assertEqual(len(captured), 1)
                cmd = captured[0]
                self.assertEqual(cmd[0], "/usr/bin/systemd-run")
                self.assertIn("Slice=surebet-phase-b.slice", cmd)
                self.assertIn("User=surebet-exec", cmd)
                self.assertIn("MemoryMax=2G", cmd)
                self.assertIn("MemorySwapMax=0", cmd)
                self.assertIn("Nice=10", cmd)
                self.assertNotIn("CPUQuota=", " ".join(cmd))
            finally:
                BROKER.shutil.which = orig_which

    def test_systemd_units_hardening_invariants(self) -> None:
        units = sorted(SYSTEMD_DIR.glob("surebet-phase-b-*-broker.*"))
        self.assertEqual(len(units), 4)
        for u in units:
            txt = u.read_text(encoding="utf-8")
            self.assertNotIn("CPUQuota=", txt, f"CPUQuota= forbidden in {u.name}")
        audit_svc = (SYSTEMD_DIR / "surebet-phase-b-audit-broker.service").read_text(encoding="utf-8")
        self.assertIn("User=surebet-exec", audit_svc)
        self.assertIn("MemorySwapMax=0", audit_svc)
        self.assertIn("Nice=10", audit_svc)
        self.assertIn("/var/lib/surebet-phase-b/profiles", audit_svc)
        self.assertIn("/etc/surebet-phase-b", audit_svc)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", audit_svc)
        sess_svc = (SYSTEMD_DIR / "surebet-phase-b-session-broker.service").read_text(encoding="utf-8")
        self.assertIn("User=root", sess_svc)
        self.assertIn("MemorySwapMax=0", sess_svc)
        self.assertIn("Nice=10", sess_svc)
        self.assertIn("InaccessiblePaths=/var/lib/surebet-server", sess_svc)
        self.assertTrue(os.access(str(BROKER_BIN), os.X_OK), "phaseb-pilot-broker must be executable")
        mode = stat.S_IMODE(BROKER_BIN.stat().st_mode)
        self.assertEqual(mode & 0o100, 0o100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
