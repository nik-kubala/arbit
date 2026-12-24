"""R31 offline unit tests: TipsportSK-only direct egress + exec-broker retire-on-timeout."""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
PILOT_DIR = Path(__file__).resolve().parent
BIN_DIR = PILOT_DIR / "bin"
SESSION_PROBE_PATH = BIN_DIR / "phaseb-session-probe"
VNC_LOGIN_PATH = BIN_DIR / "vnc-login-profile"
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"

NON_DIRECT_BOOKMAKERS: tuple[str, ...] = (
    "Tipos",
    "FortunaSK",
    "NikeSK",
    "Synottip",
    "MonacoBetSK",
    "Stake",
)
VALID_PROXY_ENTRY: dict[str, object] = {
    "type": "http",
    "host": "127.0.0.1",
    "port": 1,
    "username": "unit_user",
    "password": "unit_value_not_real",
}


def _load_script_module(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_0600_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _write_healthy_proc_files(td: Path) -> tuple[Path, Path]:
    meminfo = td / "meminfo"
    meminfo.write_text("MemTotal:       32768000 kB\nMemAvailable:   20971520 kB\n", encoding="utf-8")
    cpu_psi = td / "cpu.pressure"
    cpu_psi.write_text("some avg10=1.20 avg60=1.10 avg300=1.00 total=100\n", encoding="utf-8")
    return meminfo, cpu_psi


def _write_fake_chrome(path: Path, capture_file: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{'argv': sys.argv[1:]}}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o755)
    return path


def _clean_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PHASE_B_LIVE_EXECUTION": "0",
        "PHASE_B_READONLY_ONLY": "1",
        "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
        "PREFILL_PROXY_FAIL_CLOSED": "1",
        "PREFILL_PROXY_RELAY_HOST": "127.0.0.1",
    }
    if overrides:
        env.update(overrides)
    return env


class _FakePage:
    def __init__(self, url: str = "https://www.tipsport.sk/") -> None:
        self.url = url
        self.target_count = 1

    def goto(self, url: str, timeout_ms: int = 30000):
        del timeout_ms
        self.url = url
        return {"status": 200, "url": url, "content_type": "text/html"}

    def list_page_targets(self):
        return [{"targetId": "t1", "type": "page", "url": self.url}]


class R31TipsportDirectEgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.probe = _load_script_module(SESSION_PROBE_PATH, "_r31_phaseb_session_probe")
        cls.vnc = _load_script_module(VNC_LOGIN_PATH, "_r31_vnc_login_profile")
        cls.broker = _load_script_module(BROKER_PATH, "_r31_phaseb_exec_broker")

    def test_allowlist_constant_matches_across_scripts(self) -> None:
        expected = frozenset({"TipsportSK"})
        self.assertEqual(self.probe.DIRECT_EGRESS_ALLOWED_BOOKMAKERS, expected)
        self.assertEqual(self.vnc.DIRECT_EGRESS_ALLOWED_BOOKMAKERS, expected)
        self.assertEqual(self.broker.DIRECT_EGRESS_ALLOWED_BOOKMAKERS, expected)

    def test_tipsport_direct_allowed_in_all_three_validators(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _write_0600_json(Path(td) / "proxy.json", {"TipsportSK": {"mode": "direct"}})

            # 1. phaseb-session-probe validator (no DNS/TCP required).
            route = self.probe._load_and_verify_proxy_route(str(cfg), "TipsportSK", allow_loopback=False)
            self.assertEqual(route, {"mode": "direct", "bookmaker": "TipsportSK"})

            # Case/whitespace normalization via alias.
            cfg_upper = _write_0600_json(Path(td) / "proxy_upper.json", {"tipsport": {"mode": " DIRECT "}})
            route_upper = self.probe._load_and_verify_proxy_route(str(cfg_upper), "TipsportSK", allow_loopback=False)
            self.assertEqual(route_upper, {"mode": "direct", "bookmaker": "TipsportSK"})

            # 2. vnc-login-profile validator.
            v_route, v_summary = self.vnc.load_and_verify_proxy_route(
                str(cfg), "TipsportSK", allow_loopback_proxy=False
            )
            self.assertEqual(v_route, {"mode": "direct", "bookmaker": "TipsportSK"})
            self.assertEqual(
                v_summary,
                {"mode": "direct", "bookmaker": "TipsportSK", "tcp_reachable": True},
            )

            # 3. phaseb-exec-broker validator.
            b_route = self.broker._load_proxy_route_fail_closed(str(cfg), "TipsportSK")
            self.assertEqual(b_route, {"mode": "direct", "bookmaker": "TipsportSK"})

    def test_non_allowlisted_and_malformed_entries_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # Non-allowlisted bookmakers with {"mode": "direct"}.
            for bk in NON_DIRECT_BOOKMAKERS:
                cfg = _write_0600_json(td_p / f"direct_{bk}.json", {bk: {"mode": "direct"}})
                with self.assertRaises(self.probe.SessionProbeFailure) as p_cm:
                    self.probe._load_and_verify_proxy_route(str(cfg), bk)
                self.assertEqual(p_cm.exception.exit_code, 12, bk)
                self.assertIn("DIRECT forbidden", str(p_cm.exception), bk)

                with self.assertRaises(self.vnc.VncLoginFailure) as v_cm:
                    self.vnc.load_and_verify_proxy_route(str(cfg), bk)
                self.assertEqual(v_cm.exception.exit_code, 12, bk)
                self.assertIn("DIRECT forbidden", str(v_cm.exception), bk)

                with self.assertRaises(Exception) as b_cm:
                    self.broker._load_proxy_route_fail_closed(str(cfg), bk)
                self.assertIn("DIRECT forbidden", str(b_cm.exception), bk)

            # Unknown bookmaker directly in _parse_proxy_entry (plus omitted canon_bookmaker).
            for canon in ("UnknownBook", None):
                with self.assertRaises(self.probe.SessionProbeFailure) as p_cm:
                    self.probe._parse_proxy_entry({"mode": "direct"}, "x", allow_loopback=False, canon_bookmaker=canon)
                self.assertEqual(p_cm.exception.exit_code, 12)
                self.assertIn("DIRECT forbidden", str(p_cm.exception))

                with self.assertRaises(self.vnc.VncLoginFailure) as v_cm:
                    self.vnc._parse_proxy_entry({"mode": "direct"}, "x", allow_loopback=False, canon_bookmaker=canon)
                self.assertEqual(v_cm.exception.exit_code, 12)
                self.assertIn("DIRECT forbidden", str(v_cm.exception))

            # Malformed direct shapes fail closed EVEN for TipsportSK.
            bad_entries: list[tuple[str, object]] = [
                ("null", None),
                ("bare_direct", "direct"),
                ("extra_host", {"mode": "direct", "host": "x"}),
                ("extra_bogus", {"mode": "direct", "extra": 1}),
            ]
            for label, bad_val in bad_entries:
                cfg = _write_0600_json(td_p / f"bad_{label}.json", {"TipsportSK": bad_val})
                with self.assertRaises(self.probe.SessionProbeFailure) as p_cm:
                    self.probe._load_and_verify_proxy_route(str(cfg), "TipsportSK")
                self.assertEqual(p_cm.exception.exit_code, 12, label)
                self.assertIn("DIRECT forbidden", str(p_cm.exception), label)

                with self.assertRaises(self.vnc.VncLoginFailure) as v_cm:
                    self.vnc.load_and_verify_proxy_route(str(cfg), "TipsportSK")
                self.assertEqual(v_cm.exception.exit_code, 12, label)
                self.assertIn("DIRECT forbidden", str(v_cm.exception), label)

                with self.assertRaises(Exception) as b_cm:
                    self.broker._load_proxy_route_fail_closed(str(cfg), "TipsportSK")
                self.assertIn("DIRECT forbidden", str(b_cm.exception), label)

            # Missing key fails closed.
            cfg_missing = _write_0600_json(td_p / "missing.json", {"FortunaSK": VALID_PROXY_ENTRY})
            with self.assertRaises(self.probe.SessionProbeFailure) as p_cm:
                self.probe._load_and_verify_proxy_route(str(cfg_missing), "TipsportSK", allow_loopback=True)
            self.assertEqual(p_cm.exception.exit_code, 12)
            self.assertIn("DIRECT forbidden", str(p_cm.exception))

            with self.assertRaises(self.vnc.VncLoginFailure) as v_cm:
                self.vnc.load_and_verify_proxy_route(str(cfg_missing), "TipsportSK", allow_loopback_proxy=True)
            self.assertEqual(v_cm.exception.exit_code, 12)
            self.assertIn("DIRECT forbidden", str(v_cm.exception))

            # Mixed config with disallowed direct sibling fails closed even when querying TipsportSK.
            cfg_mixed = _write_0600_json(
                td_p / "mixed.json",
                {"TipsportSK": {"mode": "direct"}, "Tipos": {"mode": "direct"}},
            )
            with self.assertRaises(self.probe.SessionProbeFailure) as p_cm:
                self.probe._load_and_verify_proxy_route(str(cfg_mixed), "TipsportSK")
            self.assertEqual(p_cm.exception.exit_code, 12)
            self.assertIn("DIRECT forbidden", str(p_cm.exception))

            with self.assertRaises(self.vnc.VncLoginFailure) as v_cm:
                self.vnc.load_and_verify_proxy_route(str(cfg_mixed), "TipsportSK")
            self.assertEqual(v_cm.exception.exit_code, 12)
            self.assertIn("DIRECT forbidden", str(v_cm.exception))

    def test_allow_direct_env_1_still_fails_closed_for_tipsport(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg = _write_0600_json(td_p / "proxy.json", {"TipsportSK": {"mode": "direct"}})
            profiles = td_p / "profiles"
            profiles.mkdir(mode=0o700)
            passwd = td_p / "vnc.passwd"
            passwd.write_bytes(b"12345678")
            os.chmod(passwd, 0o600)
            meminfo, cpu_psi = _write_healthy_proc_files(td_p)
            lock_file = td_p / "ro.lock"
            bad_env = _clean_env({"SUREBET_PHASE_B_ALLOW_DIRECT": "1"})

            # phaseb-session-probe CLI exit_code=10.
            r_probe = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SESSION_PROBE_PATH),
                    "--bookmaker",
                    "TipsportSK",
                    "--proxy-config",
                    str(cfg),
                    "--profiles-root",
                    str(profiles),
                    "--meminfo",
                    str(meminfo),
                    "--cpu-psi",
                    str(cpu_psi),
                    "--lock-file",
                    str(lock_file),
                ],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_probe.returncode, 10, r_probe.stderr)
            self.assertIn("SUREBET_PHASE_B_ALLOW_DIRECT", r_probe.stderr)

            # vnc-login-profile dry-run exit_code=10.
            r_vnc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VNC_LOGIN_PATH),
                    "TipsportSK",
                    "--dry-run",
                    "--proxy-config",
                    str(cfg),
                    "--profiles-root",
                    str(profiles),
                    "--passwd-file",
                    str(passwd),
                    "--meminfo",
                    str(meminfo),
                    "--cpu-psi",
                    str(cpu_psi),
                    "--lock-file",
                    str(lock_file),
                ],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_vnc.returncode, 10, r_vnc.stderr)
            self.assertIn("SUREBET_PHASE_B_ALLOW_DIRECT", r_vnc.stderr)

    def test_session_probe_main_direct_proxy_and_offline_egress_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            profiles = td_p / "profiles"
            profiles.mkdir(mode=0o700)
            meminfo, cpu_psi = _write_healthy_proc_files(td_p)
            lock_file = td_p / "ro.lock"
            cfg_direct = _write_0600_json(td_p / "direct.json", {"TipsportSK": {"mode": "direct"}})
            cfg_proxy = _write_0600_json(td_p / "proxy.json", {"FortunaSK": VALID_PROXY_ENTRY})

            captured_extra_args: list[list[str]] = []
            relay_calls: list[tuple[object, ...]] = []

            @contextlib.contextmanager
            def _fake_browser(**kwargs):
                captured_extra_args.append(list(kwargs.get("extra_args") or []))
                yield _FakePage()

            @contextlib.contextmanager
            def _fake_relay(*args):
                relay_calls.append(args)
                yield MagicMock(port=43210)

            base_env = _clean_env()
            fake_report = {"metadata": {}, "status": "logged_in"}

            import surebet.execution.readers.cdp as cdp_mod
            import tools.prefill_proxy as proxy_mod

            # Direct mode for TipsportSK.
            out_direct = io.StringIO()
            with (
                patch.object(cdp_mod, "launch_readonly_cdp_browser", side_effect=_fake_browser),
                patch.object(proxy_mod, "relay", side_effect=_fake_relay),
                patch.object(self.probe, "_enforce_single_page_target", return_value=1),
                patch.object(self.probe, "_wait_for_session_header_hydration"),
                patch.object(self.probe, "_inspect_live_page_session", return_value=json.loads(json.dumps(fake_report))),
                patch.object(self.probe, "_ephemeral_xvfb_display", return_value=contextlib.nullcontext(None)),
                patch.dict(os.environ, base_env, clear=True),
                contextlib.redirect_stdout(out_direct),
            ):
                rc = self.probe.main(
                    [
                        "--bookmaker",
                        "TipsportSK",
                        "--proxy-config",
                        str(cfg_direct),
                        "--profiles-root",
                        str(profiles),
                        "--meminfo",
                        str(meminfo),
                        "--cpu-psi",
                        str(cpu_psi),
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(relay_calls, [])
            direct_args = captured_extra_args[-1]
            self.assertFalse(any(a.startswith("--proxy-server") for a in direct_args))
            self.assertNotIn("--proxy-bypass-list=<-loopback>", direct_args)
            self.assertFalse(any(a.startswith("--host-resolver-rules") for a in direct_args))
            self.assertIn("--disable-quic", direct_args)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", direct_args)
            rep_direct = json.loads(out_direct.getvalue())
            self.assertEqual(rep_direct["metadata"]["egress_mode"], "direct")

            # Proxy mode still uses relay and proxy flags.
            out_proxy = io.StringIO()
            with (
                patch.object(cdp_mod, "launch_readonly_cdp_browser", side_effect=_fake_browser),
                patch.object(proxy_mod, "relay", side_effect=_fake_relay),
                patch.object(self.probe, "_load_and_verify_proxy_route", return_value=dict(VALID_PROXY_ENTRY, scheme="http")),
                patch.object(self.probe, "_enforce_single_page_target", return_value=1),
                patch.object(self.probe, "_wait_for_session_header_hydration"),
                patch.object(self.probe, "_inspect_live_page_session", return_value=json.loads(json.dumps(fake_report))),
                patch.object(self.probe, "_ephemeral_xvfb_display", return_value=contextlib.nullcontext(None)),
                patch.dict(os.environ, base_env, clear=True),
                contextlib.redirect_stdout(out_proxy),
            ):
                rc = self.probe.main(
                    [
                        "--bookmaker",
                        "FortunaSK",
                        "--proxy-config",
                        str(cfg_proxy),
                        "--profiles-root",
                        str(profiles),
                        "--meminfo",
                        str(meminfo),
                        "--cpu-psi",
                        str(cpu_psi),
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(relay_calls), 1)
            proxy_args = captured_extra_args[-1]
            self.assertIn("--proxy-server=http://127.0.0.1:43210", proxy_args)
            self.assertIn("--proxy-bypass-list=<-loopback>", proxy_args)
            self.assertIn("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", proxy_args)
            self.assertIn("--disable-quic", proxy_args)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", proxy_args)
            rep_proxy = json.loads(out_proxy.getvalue())
            self.assertEqual(rep_proxy["metadata"]["egress_mode"], "proxy")

            # Offline fixture mode sets egress_mode="offline_fixture" and keeps QUIC/WebRTC guards.
            out_off = io.StringIO()
            with (
                patch.object(cdp_mod, "launch_readonly_cdp_browser", side_effect=_fake_browser),
                patch.object(proxy_mod, "relay", side_effect=_fake_relay),
                patch.object(self.probe, "_enforce_single_page_target", return_value=1),
                patch.object(self.probe, "_inspect_live_page_session", return_value=json.loads(json.dumps(fake_report))),
                patch.dict(os.environ, base_env, clear=True),
                contextlib.redirect_stdout(out_off),
            ):
                rc = self.probe.main(
                    [
                        "--bookmaker",
                        "TipsportSK",
                        "--offline-fixture",
                        "--url",
                        "http://127.0.0.1:18080/fixture.html",
                        "--profiles-root",
                        str(profiles),
                        "--meminfo",
                        str(meminfo),
                        "--cpu-psi",
                        str(cpu_psi),
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc, 0)
            off_args = captured_extra_args[-1]
            self.assertFalse(any(a.startswith("--proxy-server") for a in off_args))
            self.assertIn("--disable-quic", off_args)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", off_args)
            rep_off = json.loads(out_off.getvalue())
            self.assertEqual(rep_off["metadata"]["egress_mode"], "offline_fixture")

    def test_vnc_login_profile_dry_run_and_run_session_direct_and_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            profiles = td_p / "profiles"
            profiles.mkdir(mode=0o700)
            passwd = td_p / "vnc.passwd"
            passwd.write_bytes(b"12345678")
            os.chmod(passwd, 0o600)
            meminfo, cpu_psi = _write_healthy_proc_files(td_p)
            lock_file = td_p / "ro.lock"
            cfg_direct = _write_0600_json(td_p / "direct.json", {"TipsportSK": {"mode": "direct"}})
            capture_file = td_p / "chrome_argv.json"
            fake_chrome = _write_fake_chrome(td_p / "fake-chrome", capture_file)
            base_env = _clean_env({"DISPLAY": ":99"})

            # Dry-run plain text & JSON (no KeyError on scheme/host/port).
            r_dry_txt = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VNC_LOGIN_PATH),
                    "TipsportSK",
                    "--dry-run",
                    "--proxy-config",
                    str(cfg_direct),
                    "--profiles-root",
                    str(profiles),
                    "--passwd-file",
                    str(passwd),
                    "--meminfo",
                    str(meminfo),
                    "--cpu-psi",
                    str(cpu_psi),
                    "--lock-file",
                    str(lock_file),
                ],
                env=base_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_dry_txt.returncode, 0, r_dry_txt.stderr)
            self.assertIn("direct", r_dry_txt.stdout)

            r_dry_json = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VNC_LOGIN_PATH),
                    "TipsportSK",
                    "--dry-run",
                    "--json",
                    "--proxy-config",
                    str(cfg_direct),
                    "--profiles-root",
                    str(profiles),
                    "--passwd-file",
                    str(passwd),
                    "--meminfo",
                    str(meminfo),
                    "--cpu-psi",
                    str(cpu_psi),
                    "--lock-file",
                    str(lock_file),
                ],
                env=base_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_dry_json.returncode, 0, r_dry_json.stderr)
            dry_payload = json.loads(r_dry_json.stdout)
            self.assertEqual(
                dry_payload["proxy"],
                {"mode": "direct", "bookmaker": "TipsportSK", "tcp_reachable": True},
            )

            # _run-session direct mode with fake chrome.
            r_run_direct = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VNC_LOGIN_PATH),
                    "_run-session",
                    "--bookmaker",
                    "TipsportSK",
                    "--proxy-config",
                    str(cfg_direct),
                    "--profiles-root",
                    str(profiles),
                    "--chrome-bin",
                    str(fake_chrome),
                    "--lock-file",
                    str(lock_file),
                    "--skip-x11-check-for-test",
                ],
                env=base_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_run_direct.returncode, 0, r_run_direct.stderr)
            self.assertIn("egress=direct (allowlisted=TipsportSK, cdp=DISABLED)", r_run_direct.stdout)
            direct_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
            self.assertFalse(any(a.startswith("--proxy-server") for a in direct_argv))
            self.assertFalse(any(a.startswith("--proxy-bypass-list") for a in direct_argv))
            self.assertFalse(any(a.startswith("--host-resolver-rules") for a in direct_argv))
            self.assertIn("--disable-quic", direct_argv)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", direct_argv)
            self.assertFalse(any(a.startswith("--remote-debugging-") for a in direct_argv))
            self.assertFalse(any("sandbox" in a for a in direct_argv))

            # Proxy mode log line redacts the upstream endpoint (R46); loopback relay wiring unchanged.
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]
                cfg_proxy = _write_0600_json(
                    td_p / "proxy.json",
                    {
                        "TipsportSK": {
                            "type": "http",
                            "host": "127.0.0.1",
                            "port": port,
                            "username": "unit_user",
                            "password": "unit_value_not_real",
                        }
                    },
                )
                capture_file.unlink()
                r_run_proxy = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(VNC_LOGIN_PATH),
                        "_run-session",
                        "--bookmaker",
                        "TipsportSK",
                        "--proxy-config",
                        str(cfg_proxy),
                        "--profiles-root",
                        str(profiles),
                        "--chrome-bin",
                        str(fake_chrome),
                        "--lock-file",
                        str(lock_file),
                        "--allow-loopback-proxy-for-test",
                        "--skip-x11-check-for-test",
                    ],
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(r_run_proxy.returncode, 0, r_run_proxy.stderr)
                self.assertIn(
                    "proxy=REDACTED (relay=127.0.0.1, cdp=DISABLED)",
                    r_run_proxy.stdout,
                )
                self.assertNotIn(f"127.0.0.1:{port}", r_run_proxy.stdout + r_run_proxy.stderr)
                self.assertNotIn("auth=yes", r_run_proxy.stdout + r_run_proxy.stderr)
                proxy_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
                self.assertTrue(any(a.startswith("--proxy-server=http://127.0.0.1:") for a in proxy_argv))
                self.assertIn("--proxy-bypass-list=<-loopback>", proxy_argv)
                self.assertIn("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", proxy_argv)
            finally:
                srv.close()

    def test_exec_broker_launch_slot_direct_and_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            profiles = td_p / "profiles"
            (profiles / "TipsportSK").mkdir(parents=True, mode=0o700)
            (profiles / "Tipos").mkdir(parents=True, mode=0o700)
            cfg_direct = _write_0600_json(td_p / "direct.json", {"TipsportSK": {"mode": "direct"}})
            meminfo, cpu_psi = _write_healthy_proc_files(td_p)

            pool = self.broker._WarmBrowserPoolManager(
                chrome_bin="/usr/bin/chromium",
                profiles_dir=profiles,
                proxy_config=str(cfg_direct),
                meminfo_path=str(meminfo),
                cpu_psi_path=str(cpu_psi),
            )

            launched_cmds: list[list[str]] = []
            relay_mock = MagicMock()

            class _FakeClient:
                def __init__(self, ws_url: str, timeout: float = 18.0) -> None:
                    del ws_url, timeout

                def send(self, method: str, params=None, **kwargs):
                    del params, kwargs
                    if method == "Target.getTargets":
                        return {"targetInfos": [{"targetId": "t1", "type": "page"}]}
                    if method == "Target.attachToTarget":
                        return {"sessionId": "s1"}
                    return {}

                def close(self) -> None:
                    pass

            class _FakeProc:
                pid = 12345

                def poll(self):
                    return None

            def _fake_popen(cmd, **kwargs):
                del kwargs
                launched_cmds.append(list(cmd))
                return _FakeProc()

            import surebet.execution.adapters.driver as drv_mod
            import tools.prefill_proxy as proxy_mod

            slot = self.broker._ManagedBrowserSlot("TipsportSK")
            with (
                patch.object(proxy_mod, "relay", relay_mock),
                patch.object(drv_mod, "ActiveCdpClient", _FakeClient),
                patch.object(drv_mod, "enforce_single_cdp_tab", return_value=1),
                patch.object(self.broker, "_wait_cdp_ws", return_value="ws://127.0.0.1:9999/devtools/browser/1"),
                patch.object(self.broker, "_pick_free_port", return_value=19999),
                patch.object(self.broker, "_apply_nonfunctional_asset_blocks"),
                patch.object(self.broker.subprocess, "Popen", side_effect=_fake_popen),
            ):
                pool._launch_slot_locked(slot, pilot_guard=None)

            self.assertIsNone(slot.relay_cm)
            relay_mock.assert_not_called()
            self.assertEqual(len(launched_cmds), 1)
            cmd = launched_cmds[0]
            self.assertFalse(any(a.startswith("--proxy-server") for a in cmd))
            self.assertFalse(any(a.startswith("--proxy-bypass-list") for a in cmd))
            self.assertFalse(any(a.startswith("--host-resolver-rules") for a in cmd))
            self.assertIn("--disable-quic", cmd)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", cmd)

            # Even if route loader were bypassed, non-allowlisted direct launch MUST raise.
            tipos_slot = self.broker._ManagedBrowserSlot("Tipos")
            with patch.object(self.broker, "_load_proxy_route_fail_closed", return_value={"mode": "direct"}):
                with self.assertRaises(RuntimeError) as cm:
                    pool._launch_slot_locked(tipos_slot, pilot_guard=None)
            self.assertEqual(str(cm.exception), "direct_egress_forbidden")

    def _make_check_health_handler(self, td_p: Path, *, with_slots: bool, is_broken: bool = False, goto_mode: str = "ok"):
        events: list[tuple[object, ...]] = []

        class _FakeNav:
            def to_response_meta(self):
                if goto_mode == "error_text":
                    return {"url": "https://www.tipsport.sk/", "status": 0, "error_text": "net::ERR_TIMED_OUT"}
                return {"url": "https://www.tipsport.sk/", "status": 200, "content_type": "text/html"}

        class _FakeDrv:
            url = "https://www.tipsport.sk/"

            def goto(self, url: str, *, timeout_ms: int = 25000, force_full: bool = False):
                del url, timeout_ms, force_full
                if goto_mode == "timeout":
                    raise TimeoutError("Active CDP command 'Page.navigate' timed out")
                return _FakeNav()

        class _FakeAdapter:
            def check_session_health(self, *, response_meta=None, audit=None, leg=None):
                del response_meta, audit, leg
                return MagicMock(
                    bookmaker="TipsportSK",
                    status=self.status_cls.LOGGED_IN,
                    logged_in=True,
                    healthy=True,
                    checked_at=1.0,
                    balance_minor=None,
                    currency="EUR",
                    needs_attention=False,
                    attention_reason=None,
                    gate=self.gate_cls.NONE,
                    anomaly_code="none",
                    detail="ok",
                )

        from surebet.execution.adapters.base import SessionHealthStatus
        from surebet.execution.readers.models import AccessGateKind

        _FakeAdapter.status_cls = SessionHealthStatus
        _FakeAdapter.gate_cls = AccessGateKind

        class _FakeWarmBrowsers:
            desired_warm = True
            mode = "warm_pool"

            def __init__(self) -> None:
                if with_slots:
                    fake_slot = MagicMock()
                    fake_slot.client = MagicMock(is_broken=is_broken)
                    self._slots = {"TipsportSK": fake_slot}

            def pause_background_warmup(self) -> None:
                pass

            def has_active_slot(self, bookmaker: str) -> bool:
                return bookmaker == "TipsportSK"

            def acquire_slot_adapter(self, bookmaker: str, pilot_guard=None):
                del pilot_guard
                return _FakeAdapter(), _FakeDrv(), "warm", 1.0

            def park_slot(self, bookmaker: str, *, clear_betslip: bool = False) -> None:
                events.append(("park", bookmaker, clear_betslip))

            def retire_slot(self, bookmaker: str, *, reason: str) -> None:
                events.append(("retire", bookmaker, reason))

            def close_slot(self, bookmaker: str) -> None:
                events.append(("close", bookmaker))

            def close_browser(self) -> None:
                events.append(("close_browser",))

            def stop_warm_pool(self, reason: str = "stop") -> None:
                events.append(("stop", reason))

            def warm_status(self) -> dict[str, object]:
                return {"desired_warm": True, "slots": {}}

            def eligible_warm_bookmakers(self) -> tuple[str, ...]:
                return ("FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "Stake", "TipsportSK")

            def slot_tab_count(self, bookmaker: str) -> int:
                del bookmaker
                return 1

        audit_dir = td_p / "audit"
        audit_dir.mkdir(parents=True, exist_ok=True)
        lock_file = td_p / "broker.lock"
        handler = self.broker.ExecBrokerHandler(
            audit_dir=audit_dir,
            browser_manager=_FakeWarmBrowsers(),
            lock_file=str(lock_file),
            env={"PHASE_B_LIVE_EXECUTION": "0"},
        )
        return handler, events

    def test_check_session_health_retires_broken_or_errored_slot_and_releases_lock(self) -> None:
        cases = (
            ("timeout_with_slots", True, False, "timeout", False, "retire"),
            ("error_text_with_slots", True, False, "error_text", True, "retire"),
            ("is_broken_client", True, True, "ok", True, "retire"),
            ("healthy_with_slots", True, False, "ok", True, "park"),
            ("timeout_without_slots_mock", False, False, "timeout", False, "retire"),
            ("healthy_without_slots_mock", False, False, "ok", True, "park"),
        )
        for name, with_slots, is_broken, goto_mode, expect_ok, expect_action in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                handler, events = self._make_check_health_handler(
                    Path(td),
                    with_slots=with_slots,
                    is_broken=is_broken,
                    goto_mode=goto_mode,
                )
                with patch.object(self.broker, "_should_use_tier23_shell_health", return_value=False):
                    res = handler.handle({"op": "check_session_health", "bookmaker": "TipsportSK"})
                self.assertEqual(bool(res.get("ok")), expect_ok, res)
                if expect_action == "retire":
                    self.assertEqual(events, [("retire", "TipsportSK", "session_check_timeout_or_error")])
                else:
                    self.assertEqual(events, [("park", "TipsportSK", False)])
                # Single-flight lock MUST be released cleanly so next acquire succeeds.
                self.assertTrue(handler._acquire_lock("verify-unlocked"))
                handler._release_lock()


if __name__ == "__main__":
    unittest.main()
