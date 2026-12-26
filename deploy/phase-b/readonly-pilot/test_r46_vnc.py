"""R46 regression tests: vnc-login-profile must never disclose the upstream proxy
host/IP/port/auth in any output channel (branch errors, JSON payloads, relay logs,
owner summaries). Redaction is output-only: the in-memory route keeps its working
credentials so the fail-closed loopback relay still connects upstream."""
from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PILOT_DIR = Path(__file__).resolve().parent
VNC_LOGIN_PATH = PILOT_DIR / "bin" / "vnc-login-profile"

BOOKMAKER = "FortunaSK"
DIRECT_BOOKMAKER = "TipsportSK"
UPSTREAM_HOST = "198.51.100.77"  # TEST-NET-2: public, passes production host validation
UPSTREAM_PORT = 8080
UPSTREAM_USER = "r46_upstream_user"
UPSTREAM_PASSWORD = "r46_upstream_secret_value"
RELAY_SENTINEL = "203.0.113.99"  # TEST-NET-3 sentinel for a misconfigured relay host

LOCK_ENV = {
    "PHASE_B_LIVE_EXECUTION": "0",
    "PHASE_B_READONLY_ONLY": "1",
    "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
    "PREFILL_PROXY_FAIL_CLOSED": "1",
    "PREFILL_PROXY_RELAY_HOST": "127.0.0.1",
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
    meminfo.write_text(
        """MemTotal:       32768000 kB
MemAvailable:   20971520 kB
""",
        encoding="utf-8",
    )
    cpu_psi = td / "cpu.pressure"
    cpu_psi.write_text(
        """some avg10=1.20 avg60=1.10 avg300=1.00 total=100
""",
        encoding="utf-8",
    )
    return meminfo, cpu_psi


def _write_fake_chrome(path: Path, capture_file: Path) -> Path:
    lines = [
        f"#!{sys.executable}",
        "import json, pathlib, sys",
        f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{'argv': sys.argv[1:]}}), encoding='utf-8')",
    ]
    path.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _clean_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C",
        **LOCK_ENV,
    }
    if overrides:
        env.update(overrides)
    return env


def _run_cli(args: list[str], env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(VNC_LOGIN_PATH), *args],
        capture_output=True,
        text=True,
        env=env if env is not None else _clean_env(),
        timeout=timeout,
        check=False,
    )


def _proxy_entry(host: str, port: int) -> dict[str, object]:
    return {
        "mode": "proxy",
        "type": "http",
        "host": host,
        "port": port,
        "username": UPSTREAM_USER,
        "password": UPSTREAM_PASSWORD,
    }


class R46VncUpstreamRedactionTests(unittest.TestCase):
    def _import_report(self, fields):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / BOOKMAKER).mkdir(mode=0o700)
            path = root / "report.json"
            _write_0600_json(path, {"bookmaker": BOOKMAKER, **fields})
            args = self.mod._build_parser({}).parse_args([
                "check-session", BOOKMAKER, "--profiles-root", str(root), "--probe-report", str(path),
            ])
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = self.mod._cmd_check_session(args, {}, unit_state_fn=lambda _: "inactive")
            self.assertNotIn("boundary_canary", out.getvalue() + err.getvalue())
            return rc, json.loads(out.getvalue())

    def test_r1_import_requires_consistent_reasons_at_every_level(self):
        proof = {"observed_at": self.mod.time.time() - 1, "logged_in": True}
        for key in ("root", "metadata", "session"):
            for bad in ({"reason": "access_gate_blocked:captcha"}, {"reason": "captcha"},
                        {"reason": "boundary_canary"}, {"reason": []}, {"reason": "probe_inconclusive"},
                        {"reason": "session_expired_or_logged_out"}, {"account_authenticated": False},
                        {"status": "logged_out"}, {"guest_detected": True}, {"ok": False},
                        {"healthy": False}, {"deferred": True}, {"guest_markers": "invalid"},
                        {"gate": {"kind": "captcha"}}, {"http_status": 403}):
                with self.subTest(key=key, bad=bad):
                    rc, result = self._import_report({**proof, **(bad if key == "root" else {key: bad})})
                    self.assertEqual((rc, result["ok"], result["logged_in"]), (12, False, False))
                    self.assertEqual(result["status"], "needs_attention")
        for bad in ({"guest_detected": True, "reason": "probe_authenticated"},
                    {"guest_detected": True, "metadata": {"auth_markers": ["account"]}},
                    {"session": {"guest_markers": [False]}},
                    {"guest_markers": [""]},
                    {"gate": {"kind": "captcha", "reason": "probe_authenticated"}},
                    {"gate": {"signals": {"reason": "captcha"}}, "logged_in": True},
                    {"gate": {"kind": "captcha", "blocked": False}},
                    {"gate": {"kind": "none", "reason": "access_gate_blocked:captcha"}, "logged_in": True},
                    {"gate": {"kind": "captcha"}, "reason": "probe_authenticated"},
                    {"metadata": {"session": {"logged_in": False}}, "logged_in": True}):
            with self.subTest(evidence=bad):
                self.assertEqual(self._import_report({"observed_at": proof["observed_at"], **bad})[0], 12)
        for fields, expected in (
            ({"logged_in": True, "reason": "probe_authenticated", "gate": {"kind": "none", "reason": "ok"},
              "metadata": {"account_authenticated": True}}, "logged_in"),
            ({"guest_detected": True, "reason": "session_expired_or_logged_out"}, "logged_out"),
            ({"logged_in": False, "reason": "access_gate_blocked", "gate": {"kind": "captcha",
              "blocked": True}}, "needs_attention"),
            ({"logged_in": False, "reason": "ambiguous_header", "status": "needs_attention"}, "needs_attention"),
            ({"status": "needs_attention", "reason": "probe_inconclusive",
              "gate": {"kind": "none", "reason": "dom_unavailable"}}, "needs_attention"),
            ({"status": "needs_attention", "reason": "javascript_dialog_blocking",
              "gate": {"kind": "none", "reason": "javascript_dialog"}}, "needs_attention"),
        ):
            rc, result = self._import_report({"observed_at": proof["observed_at"], **fields})
            self.assertEqual((rc, result["status"]), (0, expected))

    def test_import_checks_each_diagnostic_before_rewriting_session_evidence(self):
        proof = {"observed_at": self.mod.time.time() - 1, "logged_in": True, "reason": "probe_authenticated"}
        for path in ("root", "metadata", "session", "gate", "gate.signals"):
            for bad in ({"detail": "captcha"}, {"detail": "session_expired_or_logged_out"},
                        {"detail": "boundary_canary"}, {"detail": False}, {"gate_reason": "http_403"},
                        {"attention_reason": "challenge_2fa"}, {"error": "transport_error"},
                        {"transient": True}, {"session_state": "logged_out"}, {"anomaly_code": "waf_blocked"},
                        {"loading_failed": True}, {"needs_attention": True}, {"healthy": False}):
                with self.subTest(path=path, field=tuple(bad)):
                    fields = bad
                    if path != "root":
                        for key in reversed(path.split(".")):
                            fields = {key: fields}
                    rc, result = self._import_report({**proof, **fields})
                    self.assertEqual((rc, result["status"], result["logged_in"]), (12, "needs_attention", False))
        rc, result = self._import_report({**proof, "detail": "probe_authenticated", "gate_reason": "ok",
                                          "metadata": {"account_authenticated": True}})
        self.assertEqual((rc, result["logged_in"]), (0, True))

    def test_r1_import_never_dates_historical_evidence_at_import_time(self):
        now = self.mod.time.time()
        observed = round(now - 10, 3)
        for bad in ({}, {"observed_at": 0}, {"checked_at": None}, {"checked_at": True},
                    {"observed_at": float("inf")}, {"observed_at": "bad", "checked_at": observed},
                    {"observed_at": now - 1000}, {"checked_at": now + 90},
                    {"observed_at": observed, "checked_at": observed - 1},
                    {"observed_at": observed, "last_checked_at": "bad"},
                    {"observed_at": observed, "metadata": {"checked_at": 0}},
                    {"observed_at": observed, "session": {"observed_at": observed - 1}}):
            with self.subTest(case=bad):
                rc, result = self._import_report({"logged_in": True, **bad})
                self.assertEqual((rc, result["ok"], result["logged_in"]), (12, False, False))
                self.assertIsNone(result["checked_at"])
        for times in ({"observed_at": observed}, {"checked_at": observed},
                      {"observed_at": observed, "checked_at": observed}):
            rc, result = self._import_report({"logged_in": True, **times})
            self.assertEqual((rc, result["logged_in"], result["checked_at"]), (0, True, observed))
        with patch.object(self.mod.time, "time", return_value=now):
            parse = self.mod._extract_report_observed_at
            self.assertEqual(parse({}, synchronous=True), round(now, 3))
            self.assertIsNone(parse({"observed_at": None}, synchronous=True))

    def test_report_import_rejects_duplicate_evidence_and_unrecognized_book_without_echo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / BOOKMAKER).mkdir(mode=0o700)
            path = root / "report.json"
            args = ["check-session", BOOKMAKER, "--profiles-root", str(root), "--probe-report", str(path)]
            for raw in ('{"logged_in":true,"gate":{"kind":"boundary_canary","kind":"none"}}',
                        '{"logged_in":true,"bookmaker":"boundary_canary"}', '{"logged_in":true,"bookmaker":false}'):
                path.write_text(raw, encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(report=raw), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                        patch.object(self.mod, "_query_bookmaker_systemd_active", return_value={"login_active": False}), \
                        patch.object(self.mod, "_load_env_file_defaults", return_value={}):
                    rc = self.mod.main(args)
                    self.assertFalse("boundary_canary" in out.getvalue() + err.getvalue())
                    self.assertEqual(rc, 12)
                    self.assertFalse(json.loads(out.getvalue())["ok"])

    def test_report_import_rejects_invalid_diagnostics_without_echo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / BOOKMAKER).mkdir(mode=0o700)
            path = root / "report.json"
            args = self.mod._build_parser({}).parse_args([
                "check-session", BOOKMAKER, "--profiles-root", str(root), "--probe-report", str(path),
            ])
            for case, extra in enumerate((
                {"gate_kind": "boundary_canary"}, {"gate": {"kind": "boundary_canary"}},
                {"gate": {"kind": False}}, {"gate_kind": []}, {"gate_blocked": 0},
                {"gate": None}, {"gate": {"signals": []}}, {"gate": {"blocked": 0}},
                {"gate_kind": "none", "gate": {"kind": ""}},
                {"gate": {"signals": {"has_login_input": "boundary_canary"}}},
                {"gate": {"signals": {"has_captcha": True}}}, {"gate": {"signals": {"has_challenge": 0}}},
                {"gate": {"kind": "none"}, "gate_kind": "captcha"},
                {"http_status": 99}, {"http_status": 600}, {"http_status": True},
                {"http_status": "boundary_canary"}, {"http_status": None},
                {"http_status": 200.0}, {"upstream_http_status": 600},
                {"http_status": 200, "upstream_http_status": 403},
                {"gate": {"http_status": 600}}, {"gate": {"kind": "http_600"}},
                {"metadata": {"logged_in": "boundary_canary"}}, {"guest_detected": 0},
                {"session": {"logged_in": False}}, {"metadata": {"account_authenticated": False}},
                {"gate": {"kind": "captcha"}, "http_status": 600},
                {"gate": {"kind": "captcha", "blocked": 1}},
                {"gate": {"kind": "captcha"}, "gate_blocked": "boundary_canary"},
                {"status": "error"}, {"status": []}, {"session": {"needs_attention": True}},
                {"metadata": {"status": "needs_attention"}}, {"attention_reason": "boundary_canary"},
                {"gate": {"signals": {"guest_detected": "boundary_canary"}}},
            )):
                with self.subTest(case=case):
                    _write_0600_json(path, {"bookmaker": BOOKMAKER, "logged_in": True,
                                            "observed_at": self.mod.time.time() - 1, **extra})
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = self.mod._cmd_check_session(args, {}, unit_state_fn=lambda _: "inactive")
                    self.assertFalse("boundary_canary" in out.getvalue() + err.getvalue())
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["status"], "needs_attention")
                    self.assertFalse(result["logged_in"] or result["guest_detected"])
                    self.assertFalse("upstream_http_status" in result)
                    self.assertNotEqual(result.get("gate_kind"), "http_600")
                    self.assertFalse(result["ok"])
                    self.assertEqual(rc, 12)

            for fields, expected in (
                ({"logged_in": True, "gate": {"kind": "none"}, "http_status": 200}, "logged_in"),
                ({"logged_in": False, "guest_detected": True}, "logged_out"),
                ({"gate": {"kind": "captcha", "blocked": True}, "http_status": 403}, "needs_attention"),
            ):
                _write_0600_json(path, {"bookmaker": BOOKMAKER, "observed_at": self.mod.time.time() - 1, **fields})
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = self.mod._cmd_check_session(args, {}, unit_state_fn=lambda _: "inactive")
                result = json.loads(out.getvalue())
                self.assertEqual((rc, result["ok"], result["status"]), (0, True, expected))

    def test_import_only_accepts_proven_success_with_valid_http_evidence(self):
        for status in (100, 199, 200, 299, 300, 599):
            result = self.mod._evaluate_probe_report_session(
                {"logged_in": True, "http_status": status}, BOOKMAKER)
            self.assertEqual(result["logged_in"], 200 <= status < 300)
            self.assertEqual(result["upstream_http_status"], status)

    def test_helper_preserves_gate_and_http_without_inventing_login_or_guest(self):
        for fields in ({"logged_in": True, "guest_detected": True},
                       {"gate": {"kind": "http_redirect_302", "blocked": True}},
                       {"logged_in": True, "gate": {"kind": "captcha"}},
                       {"logged_in": True, "http_status": 418},
                       {"logged_in": True, "status": "logged_out"},
                       {"logged_in": True, "needs_attention": True},
                       {"open_tickets": {"tickets": [{}]}}):
            res = self.mod._evaluate_probe_report_session(fields, "NikeSK")
            self.assertEqual(res["status"], "needs_attention")
            self.assertFalse(res["logged_in"] or res["guest_detected"])
            self.assertNotIn("http_status", res)
            if "http_status" in fields:
                self.assertEqual(res["upstream_http_status"], 418)

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_script_module(VNC_LOGIN_PATH, "_r46_vnc_login_profile")

    def _assert_no_upstream_disclosure(self, text: str, host: str, port: int) -> None:
        self.assertNotIn(f"{host}:{port}", text)
        self.assertNotIn(f":{port}", text)
        self.assertNotIn(UPSTREAM_USER, text)
        self.assertNotIn(UPSTREAM_PASSWORD, text)
        self.assertNotIn("auth=yes", text)
        self.assertNotIn("has_auth", text)

    def _assert_unreachable_redacted(self, exc: Exception) -> None:
        self.assertEqual(getattr(exc, "exit_code", None), 13)
        msg = str(exc)
        self.assertIn("UNREACHABLE", msg)
        self.assertIn(BOOKMAKER, msg)
        self.assertNotIn(UPSTREAM_HOST, msg)
        self.assertNotIn(str(UPSTREAM_PORT), msg)
        self.assertNotIn("://", msg)
        self.assertNotIn(UPSTREAM_USER, msg)
        self.assertNotIn(UPSTREAM_PASSWORD, msg)

    def test_unreachable_branch_errors_redact_upstream_endpoint(self) -> None:
        mod = self.mod
        with tempfile.TemporaryDirectory() as td:
            cfg = _write_0600_json(Path(td) / "proxy.json", {BOOKMAKER: _proxy_entry(UPSTREAM_HOST, UPSTREAM_PORT)})

            # (a) getaddrinfo/DNS failure branch.
            with patch.object(mod.socket, "getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")):
                with self.assertRaises(mod.VncLoginFailure) as ctx:
                    mod.load_and_verify_proxy_route(str(cfg), BOOKMAKER)
            self._assert_unreachable_redacted(ctx.exception)

            # (b) empty addrinfo branch.
            with patch.object(mod.socket, "getaddrinfo", return_value=[]):
                with self.assertRaises(mod.VncLoginFailure) as ctx:
                    mod.load_and_verify_proxy_route(str(cfg), BOOKMAKER)
            self._assert_unreachable_redacted(ctx.exception)

            # (c) TCP connect failure branch.
            class _RefusingSock:
                def settimeout(self, _timeout: float) -> None:
                    pass

                def connect(self, _addr: object) -> None:
                    raise OSError(errno.ECONNREFUSED, "Connection refused")

                def close(self) -> None:
                    pass

            fake_addrinfos = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (UPSTREAM_HOST, UPSTREAM_PORT))]
            with patch.object(mod.socket, "getaddrinfo", return_value=fake_addrinfos):
                with patch.object(mod.socket, "socket", new=lambda *a, **k: _RefusingSock()):
                    with self.assertRaises(mod.VncLoginFailure) as ctx:
                        mod.load_and_verify_proxy_route(str(cfg), BOOKMAKER)
            self._assert_unreachable_redacted(ctx.exception)

    def test_route_summary_dict_carries_no_upstream_fields(self) -> None:
        mod = self.mod
        with tempfile.TemporaryDirectory() as td:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]
                cfg = _write_0600_json(Path(td) / "proxy.json", {BOOKMAKER: _proxy_entry("127.0.0.1", port)})
                route, summary = mod.load_and_verify_proxy_route(str(cfg), BOOKMAKER, allow_loopback_proxy=True)
                # Emitted summary: exact key set, zero upstream endpoint/auth fields.
                self.assertEqual(summary, {"mode": "proxy", "bookmaker": BOOKMAKER, "tcp_reachable": True})
                # In-memory route keeps working credentials (redaction is output-only).
                self.assertEqual(route["host"], "127.0.0.1")
                self.assertEqual(route["port"], port)
                self.assertEqual(route["username"], UPSTREAM_USER)
                self.assertEqual(route["password"], UPSTREAM_PASSWORD)
            finally:
                srv.close()

            cfg_direct = _write_0600_json(Path(td) / "direct.json", {DIRECT_BOOKMAKER: {"mode": "direct"}})
            route_d, summary_d = mod.load_and_verify_proxy_route(str(cfg_direct), DIRECT_BOOKMAKER)
            self.assertEqual(route_d, {"mode": "direct", "bookmaker": DIRECT_BOOKMAKER})
            self.assertEqual(summary_d, {"mode": "direct", "bookmaker": DIRECT_BOOKMAKER, "tcp_reachable": True})

    def test_dry_run_cli_json_and_summary_redact_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            profiles = td_p / "profiles"
            profiles.mkdir(mode=0o700)
            passwd = td_p / "vnc.passwd"
            passwd.write_bytes(b"12345678")
            os.chmod(passwd, 0o600)
            meminfo, cpu_psi = _write_healthy_proc_files(td_p)
            lock_file = td_p / "ro.lock"
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]
                cfg = _write_0600_json(td_p / "proxy.json", {BOOKMAKER: _proxy_entry("127.0.0.1", port)})
                base_args = [
                    BOOKMAKER, "--dry-run", "--allow-loopback-proxy-for-test",
                    "--proxy-config", str(cfg),
                    "--profiles-root", str(profiles),
                    "--passwd-file", str(passwd),
                    "--meminfo", str(meminfo),
                    "--cpu-psi", str(cpu_psi),
                    "--lock-file", str(lock_file),
                ]
                # JSON channel (dry-run preflight payload).
                r_json = _run_cli([*base_args, "--json"])
                self.assertEqual(r_json.returncode, 0, r_json.stderr)
                payload = json.loads(r_json.stdout)
                self.assertEqual(payload["proxy"], {"mode": "proxy", "bookmaker": BOOKMAKER, "tcp_reachable": True})
                self._assert_no_upstream_disclosure(r_json.stdout + r_json.stderr, "127.0.0.1", port)
                # Human summary channel.
                r_txt = _run_cli(base_args)
                self.assertEqual(r_txt.returncode, 0, r_txt.stderr)
                self.assertIn("Fail-closed proxy", r_txt.stdout)
                self.assertIn("REDACTED", r_txt.stdout)
                self._assert_no_upstream_disclosure(r_txt.stdout + r_txt.stderr, "127.0.0.1", port)
            finally:
                srv.close()

    def test_run_session_proxy_log_redacts_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            profiles = td_p / "profiles"
            profiles.mkdir(mode=0o700)
            lock_file = td_p / "ro.lock"
            capture_file = td_p / "chrome_argv.json"
            fake_chrome = _write_fake_chrome(td_p / "fake-chrome", capture_file)
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]
                cfg = _write_0600_json(td_p / "proxy.json", {BOOKMAKER: _proxy_entry("127.0.0.1", port)})
                r = _run_cli(
                    [
                        "_run-session",
                        "--bookmaker", BOOKMAKER,
                        "--proxy-config", str(cfg),
                        "--profiles-root", str(profiles),
                        "--chrome-bin", str(fake_chrome),
                        "--lock-file", str(lock_file),
                        "--allow-loopback-proxy-for-test",
                        "--skip-x11-check-for-test",
                    ],
                    env=_clean_env({"DISPLAY": ":99"}),
                    timeout=30,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("VNC-LOGIN SESSION STARTED", r.stdout)
                self.assertIn("REDACTED", r.stdout)
                self._assert_no_upstream_disclosure(r.stdout + r.stderr, "127.0.0.1", port)
                # Fail-closed relay wiring is preserved (loopback relay only).
                argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
                self.assertTrue(any(a.startswith("--proxy-server=http://127.0.0.1:") for a in argv))
                self.assertIn("--proxy-bypass-list=<-loopback>", argv)
            finally:
                srv.close()

    def test_relay_host_lock_errors_withhold_configured_value(self) -> None:
        mod = self.mod
        bad_env = dict(LOCK_ENV, PREFILL_PROXY_RELAY_HOST=RELAY_SENTINEL)

        # Site 1: verify_safety_locks (start/status/stop preflight).
        with self.assertRaises(mod.VncLoginFailure) as ctx:
            mod.verify_safety_locks(bad_env, require_explicit_readonly=False)
        self.assertEqual(ctx.exception.exit_code, 10)
        self.assertIn("PREFILL_PROXY_RELAY_HOST", str(ctx.exception))
        self.assertNotIn(RELAY_SENTINEL, str(ctx.exception))

        # Site 1 via the real CLI (fails closed before any network access).
        r = _run_cli(
            [BOOKMAKER, "--dry-run", "--allow-loopback-proxy-for-test"],
            env=_clean_env({"PREFILL_PROXY_RELAY_HOST": RELAY_SENTINEL}),
        )
        self.assertEqual(r.returncode, 10, r.stderr)
        self.assertIn("PREFILL_PROXY_RELAY_HOST", r.stderr)
        self.assertNotIn(RELAY_SENTINEL, r.stdout + r.stderr)

        # Site 2: _cmd_check_session probe-mode lock re-verification.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "profiles"
            root.mkdir()
            args = argparse.Namespace(bookmaker=BOOKMAKER, profiles_root=str(root), probe_report=None, mode="probe")
            with self.assertRaises(mod.VncLoginFailure) as ctx2:
                mod._cmd_check_session(args, bad_env, unit_state_fn=lambda _u: "inactive", local_hostname="r46-test")
            self.assertEqual(ctx2.exception.exit_code, 10)
            self.assertIn("PREFILL_PROXY_RELAY_HOST", str(ctx2.exception))
            self.assertNotIn(RELAY_SENTINEL, str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
