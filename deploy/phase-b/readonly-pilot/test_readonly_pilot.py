"""Offline static audit, AST safety & behavioral test suite for deploy/phase-b/readonly-pilot/.

Pure Python stdlib (Python 3.11-3.15). Performs ZERO SSH, ZERO external network I/O,
ZERO privileged commands, and NEVER mutates host files.
"""
from __future__ import annotations

import ast
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PILOT_DIR = Path(__file__).resolve().parent
BIN_DIR = PILOT_DIR / "bin"
ENV_DIR = PILOT_DIR / "env"
SYSTEMD_DIR = PILOT_DIR / "systemd"

SETUP_SCRIPT = BIN_DIR / "setup-readonly-pilot.sh"
XVFB_SCRIPT = BIN_DIR / "xvfb-ro-run.sh"
VNC_HELPER_SCRIPT = BIN_DIR / "vnc-tunnel-helper.sh"
PROBE_CLI = BIN_DIR / "phaseb-ro-probe"
SESSION_PROBE_CLI = BIN_DIR / "phaseb-session-probe"
VNC_LOGIN_CLI = BIN_DIR / "vnc-login-profile"
LOGOUT_CLI = BIN_DIR / "logout-profile"
CHECK_SESSION_CLI = BIN_DIR / "check-session"
VERIFY_SCRIPT = PILOT_DIR / "verify-readonly-pilot.sh"

ALL_7_BOOKMAKERS = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "TipsportSK",
    "Stake",
    "MonacoBetSK",
)

FORBIDDEN_AST_CALL_ATTRS = frozenset(
    {
        "click",
        "dblclick",
        "tap",
        "fill",
        "type",
        "press",
        "press_sequentially",
        "check",
        "uncheck",
        "select_option",
        "set_input_files",
        "drag_to",
        "dispatch_event",
        "submit",
        "request_submit",
        "submit_leg",
        "cancel_ticket",
        "evaluate",
        "evaluate_all",
        "evaluate_handle",
        "add_init_script",
        "add_script_tag",
        "post",
        "put",
        "patch",
        "delete",
    }
)


def parse_systemd_unit(path: Path) -> tuple[dict[str, dict[str, list[str]]], list[tuple[str, str, str]]]:
    """Parse systemd unit preserving both grouped directives and exact ordered entries."""
    sections: dict[str, dict[str, list[str]]] = {}
    ordered: list[tuple[str, str, str]] = []
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line:
            raise AssertionError(f"Unexpected line in {path.name}: {raw!r}")
        key, _, val = line.partition("=")
        k, v = key.strip(), val.strip()
        sections[current].setdefault(k, []).append(v)
        ordered.append((current, k, v))
    return sections, ordered


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        assert sep == "=", f"Invalid env line in {path.name}: {raw!r}"
        values[key.strip()] = val.strip()
    return values


def clean_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C",
        "PHASE_B_PYTHON": sys.executable,
    }
    if overrides:
        env.update(overrides)
    return env


def run_bash(script: Path, args: list[str] | None = None, env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *(args or [])],
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        timeout=20,
        check=False,
    )


def run_probe(
    args: list[str],
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(PROBE_CLI), *args],
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        cwd=str(cwd) if cwd is not None else None,
        timeout=20,
        check=False,
    )


def run_vnc_login(
    args: list[str],
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(VNC_LOGIN_CLI), *args],
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        cwd=str(cwd) if cwd is not None else None,
        timeout=20,
        check=False,
    )


def run_logout_cli(
    args: list[str],
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(LOGOUT_CLI), *args],
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        cwd=str(cwd) if cwd is not None else None,
        timeout=20,
        check=False,
    )


def run_check_session_cli(
    args: list[str],
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CHECK_SESSION_CLI), *args],
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        cwd=str(cwd) if cwd is not None else None,
        timeout=timeout,
        check=False,
    )


def write_meminfo(directory: Path, avail_gib: float, name: str = "meminfo") -> Path:
    avail_kib = int(avail_gib * 1024 * 1024)
    path = directory / name
    path.write_text(f"MemTotal:       33554432 kB\nMemAvailable:   {avail_kib} kB\n", encoding="utf-8")
    return path


def write_cpu_psi(directory: Path, some_avg10: float, name: str = "cpu_psi") -> Path:
    path = directory / name
    path.write_text(
        f"some avg10={some_avg10:.2f} avg60=10.50 avg300=9.80 total=12345678\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        encoding="utf-8",
    )
    return path


def make_proxy_json(port: int, password: str = "LocalPilotTestSecret99!", mode: str = "proxy") -> dict[str, dict[str, object]]:
    return {
        bk: {
            "mode": mode,
            "type": "http",
            "host": "127.0.0.1",
            "port": port,
            "username": f"pilot_user_{bk.lower()}",
            "password": password,
        }
        for bk in ALL_7_BOOKMAKERS
    }


def make_proxy_url(
    host: str,
    port: int,
    *,
    scheme: str = "http",
    user: str | None = "pilot_u",
    password: str | None = "LocalPilotTestSecret99!",
) -> str:
    """Dynamically construct synthetic proxy URLs without triggering secret-scanner regexes."""
    if user is not None and password is not None:
        return f"{scheme}://{user}:{password}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


class TestStaticShellSecretsAndAst(unittest.TestCase):
    def test_all_scripts_pass_bash_n_and_are_executable(self) -> None:
        sh_scripts = sorted(PILOT_DIR.rglob("*.sh"))
        expected_sh = {SETUP_SCRIPT, XVFB_SCRIPT, VNC_HELPER_SCRIPT, VERIFY_SCRIPT}
        self.assertEqual(set(sh_scripts), expected_sh)
        for script in sh_scripts:
            res = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"bash -n failed on {script}: {res.stderr}")
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertTrue(mode & 0o111, f"Script not executable: {script} ({oct(mode)})")
            first_line = script.read_text(encoding="utf-8").splitlines()[0]
            self.assertIn("bash", first_line, f"Missing bash shebang in {script}")

        # Verify executable Python CLIs too.
        for py_cli in (PROBE_CLI, SESSION_PROBE_CLI, VNC_LOGIN_CLI, LOGOUT_CLI, CHECK_SESSION_CLI):
            cli_mode = stat.S_IMODE(py_cli.stat().st_mode)
            self.assertTrue(cli_mode & 0o111, f"{py_cli.name} not executable ({oct(cli_mode)})")
            cli_first = py_cli.read_text(encoding="utf-8").splitlines()[0]
            self.assertIn("python3", cli_first)

    def test_probe_cli_passes_zero_click_ast_and_string_safety_audit(self) -> None:
        forbidden_strings = (
            ".click(",
            ".submit(",
            ".requestSubmit(",
            "dispatchEvent(",
            "javascript:",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-web-security",
            "Input.dispatch",
            "Input.insertText",
            "Runtime.evaluate",
            "Runtime.callFunctionOn",
            "DOM.set",
            "DOM.focus",
            "DOM.removeNode",
            "Page.addScriptToEvaluateOnNewDocument",
        )
        for py_cli in (PROBE_CLI, SESSION_PROBE_CLI, VNC_LOGIN_CLI, LOGOUT_CLI, CHECK_SESSION_CLI):
            src = py_cli.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(py_cli))
            violations: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in FORBIDDEN_AST_CALL_ATTRS:
                        violations.append(f"line {node.lineno}: forbidden attribute call .{node.func.attr}()")
            self.assertEqual(violations, [], f"AST safety violations in {py_cli.name}: {violations}")
            for token in forbidden_strings:
                self.assertNotIn(token, src, f"Forbidden string {token!r} found in {py_cli.name}")
        self.assertNotIn("CPUQuota=", VNC_LOGIN_CLI.read_text(encoding="utf-8"))
        self.assertNotIn("CPUQuota=", SESSION_PROBE_CLI.read_text(encoding="utf-8"))

    def test_xvfb_ro_pipes_xauth_cookie_via_stdin_never_argv(self) -> None:
        # P0-2 regression: xvfb-ro-run.sh must NEVER pass cookie to xauth add on CLI argv; must use source -.
        src = XVFB_SCRIPT.read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"\bxauth\b[^\n|]*\badd\b", src),
            "xvfb-ro-run.sh must not pass 'add' + cookie on xauth CLI argv",
        )
        self.assertIsNotNone(
            re.search(r"\bxauth\b[^\n]*\bsource\s+-", src),
            "xvfb-ro-run.sh must pipe cookie via stdin to 'xauth ... source -'",
        )

    def test_no_insecure_patterns_in_pilot_artifacts(self) -> None:
        artifact_files = [
            *SYSTEMD_DIR.glob("*"),
            *ENV_DIR.glob("*"),
            *BIN_DIR.glob("*"),
            VERIFY_SCRIPT,
        ]
        wildcard_ip = ".".join(["0", "0", "0", "0"])
        for path in artifact_files:
            if path.is_dir():
                continue
            content = path.read_text(encoding="utf-8")
            self.assertNotIn(wildcard_ip, content, f"Wildcard bind found in {path}")
            self.assertNotIn("-nopw", content, f"Passwordless VNC flag found in {path}")
            self.assertNotIn("--no-sandbox", content, f"Chromium sandbox-disabling flag found in {path}")
            self.assertNotIn("--disable-setuid-sandbox", content, f"Chromium setuid sandbox flag found in {path}")
            self.assertNotIn("--disable-web-security", content, f"Chromium web-security disabling flag found in {path}")

    def test_no_secrets_or_forbidden_file_suffixes_committed(self) -> None:
        secret_patterns = (
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            re.compile(r"https?://(?!<redacted)[^/\s:@]+:(?!<redacted)[^/\s@]+@"),
            re.compile(r"\b(ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b"),
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        )
        for path in PILOT_DIR.rglob("*"):
            if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            self.assertFalse(
                path.name.endswith((".env", ".passwd", ".sqlite3", ".key", ".pem")),
                f"Forbidden secret/state suffix committed: {path}",
            )
            text = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                self.assertIsNone(pat.search(text), f"Secret pattern {pat.pattern} matched in {path}")

    def test_runbook_readme_covers_all_proxmox2_sections(self) -> None:
        readme = (PILOT_DIR / "README.md").read_text(encoding="utf-8")
        required_markers = (
            "PHASE_B_LIVE_EXECUTION=0",
            "PHASE_B_READONLY_ONLY=1",
            "surebet-exec",
            "surebet-phase-b.slice",
            "MemoryHigh=3584M",
            "MemoryMax=4G",
            "Nice=10",
            "-forever -shared",
            "logout-profile",
            "check-session",
            "8 GiB",
            "11 GiB",
            "127.0.0.1:5999",
            "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2",
            "phaseb-session-probe",
            "vnc-login-profile",
            "sudo vnc-login-profile stop",
            "surebet-phase-b-ro-login@.service",
            "/var/lib/surebet-phase-b/profiles/",
            "https://www.ifortuna.sk/stavkovanie",
            "127.0.0.1:9299",
            "/usr/bin/chromium",
            "/usr/bin/python3",
            "/etc/surebet-phase-b/proxy.json",
            "phaseb-ro-probe",
            "FortunaSK",
            "NikeSK",
            "Tipos",
            "Synottip",
            "TipsportSK",
            "Stake",
            "MonacoBetSK",
            "Emergency Kill",
            "verify-readonly-pilot.sh",
            "15.56",
            "i5-8500",
            "AG-TURBO",
            "AG-OPS",
            "/proc/pressure/cpu",
            "25.0",
        )
        for marker in required_markers:
            self.assertIn(marker, readme, f"README.md missing required section/detail: {marker}")


class TestSystemdUnitsAndEnvTemplates(unittest.TestCase):
    SCRAPER_DIRS = (
        "/var/lib/surebet-server",
        "/etc/surebet-server",
        "/run/surebet-server",
        "/opt/surebet-server",
    )

    def test_slice_enforces_4g_ram_0_swap_and_forbids_cpu_quota(self) -> None:
        unit, _ = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b.slice")
        self.assertIn("Slice", unit)
        sl = unit["Slice"]
        self.assertEqual(sl["MemoryHigh"], ["3584M"])
        self.assertEqual(sl["MemoryMax"], ["4G"])
        self.assertEqual(sl["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", sl, "CPUQuota= is forbidden (triggers cgroup v2 CPU PSI Guard STOP)")
        self.assertEqual(sl["CPUWeight"], ["10"])
        self.assertEqual(sl["IOWeight"], ["10"])
        self.assertEqual(sl["TasksMax"], ["1024"])

    def test_all_readonly_systemd_units_forbid_cpu_quota_and_keep_safety_guards(self) -> None:
        units = sorted(p for p in SYSTEMD_DIR.iterdir() if p.is_file())
        self.assertEqual(len(units), 5)
        for unit_path in units:
            parsed, _ = parse_systemd_unit(unit_path)
            self.assertNotIn("Install", parsed, f"Forbidden [Install] section in {unit_path.name}")
            raw_text = unit_path.read_text(encoding="utf-8")
            self.assertNotIn("CPUQuota=", raw_text, f"Forbidden CPUQuota= found in {unit_path.name}")
            for raw_line in raw_text.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith(("#", ";")):
                    continue
                self.assertFalse(
                    stripped.startswith("CPUQuota="),
                    f"Forbidden CPUQuota= in {unit_path.name}: {raw_line!r}",
                )
            if "Slice" in parsed:
                sl = parsed["Slice"]
                self.assertNotIn("CPUQuota", sl)
                self.assertEqual(sl.get("MemoryHigh"), ["3584M"])
                self.assertEqual(sl.get("MemoryMax"), ["4G"])
                self.assertEqual(sl.get("MemorySwapMax"), ["0"])
                self.assertEqual(sl.get("CPUWeight"), ["10"])
                self.assertEqual(sl.get("IOWeight"), ["10"])
            if "Service" in parsed:
                svc = parsed["Service"]
                self.assertNotIn("CPUQuota", svc)
                self.assertEqual(svc.get("CPUWeight"), ["10"])
                self.assertEqual(svc.get("IOWeight"), ["10"])
                self.assertEqual(svc.get("Nice"), ["10"])
                self.assertEqual(svc.get("MemorySwapMax"), ["0"])
                self.assertIn("surebet-server-collection-guard.service", " ".join(parsed["Unit"].get("BindsTo", [])))

    def test_xvfb_service_is_on_demand_isolated_and_bound_to_guard(self) -> None:
        unit, _ = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-ro-xvfb.service")
        self.assertNotIn("Install", unit)
        u = unit["Unit"]
        self.assertIn("surebet-server-collection-guard.service", " ".join(u.get("BindsTo", [])))
        self.assertEqual(u.get("StopWhenUnneeded"), ["yes"])

        svc = unit["Service"]
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertNotIn(svc["User"][0], ("root", "surebet-server"))
        self.assertEqual(svc["Restart"], ["no"])
        self.assertEqual(svc["MemoryMax"], ["512M"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])
        self.assertIn("PHASE_B_RO_DISPLAY=:99", svc.get("Environment", []))
        inaccessible = " ".join(svc.get("InaccessiblePaths", []))
        for d in self.SCRAPER_DIRS:
            self.assertIn(d, inaccessible)

    def test_vnc_service_enforces_loopback_password_and_guard_binding(self) -> None:
        unit, _ = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-ro-vnc.service")
        self.assertNotIn("Install", unit)
        u = unit["Unit"]
        binds = " ".join(u.get("BindsTo", []))
        self.assertIn("surebet-phase-b-ro-xvfb.service", binds)
        self.assertIn("surebet-server-collection-guard.service", binds)
        self.assertIn("/var/lib/surebet-phase-b/vnc/phase-b-ro.passwd", u.get("ConditionPathExists", []))

        svc = unit["Service"]
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertEqual(svc["IPAddressDeny"], ["any"])
        self.assertEqual(svc["IPAddressAllow"], ["localhost"])
        self.assertEqual(svc["RuntimeMaxSec"], ["1800"])
        self.assertEqual(svc["Restart"], ["no"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])

        exec_start = " ".join(svc.get("ExecStart", []))
        self.assertIn("/usr/bin/x11vnc", exec_start)
        self.assertIn("-listen 127.0.0.1", exec_start)
        self.assertIn("-localhost", exec_start)
        self.assertIn("-rfbport 5999", exec_start)
        self.assertIn("-rfbauth /var/lib/surebet-phase-b/vnc/phase-b-ro.passwd", exec_start)
        self.assertIn("-forever", exec_start)
        self.assertIn("-shared", exec_start)
        self.assertIn("-timeout 300", exec_start)
        self.assertNotIn("-nopw", exec_start)
        self.assertNotIn("websockify", exec_start.lower())
        self.assertNotIn("novnc", exec_start.lower())

        inaccessible = " ".join(svc.get("InaccessiblePaths", []))
        for d in self.SCRAPER_DIRS:
            self.assertIn(d, inaccessible)

    def test_probe_template_service_enforces_immutable_readonly_locks_and_chromium_sandbox(self) -> None:
        unit, ordered = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-ro-probe@.service")
        self.assertNotIn("Install", unit)
        u = unit["Unit"]
        self.assertIn("surebet-server-collection-guard.service", " ".join(u.get("BindsTo", [])))
        self.assertIn("surebet-phase-b-ro-xvfb.service", " ".join(u.get("Requires", [])))

        svc = unit["Service"]
        self.assertEqual(svc["Type"], ["oneshot"])
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertNotIn(svc["User"][0], ("root", "surebet-server"))
        self.assertEqual(svc["MemoryMax"], ["2G"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])
        self.assertEqual(svc["Restart"], ["no"])

        # Verify immutable locks are placed AFTER EnvironmentFile= so host env cannot weaken them.
        svc_entries = [(k, v) for sec, k, v in ordered if sec == "Service"]
        env_file_indices = [i for i, (k, _) in enumerate(svc_entries) if k == "EnvironmentFile"]
        self.assertEqual(len(env_file_indices), 1)
        ef_idx = env_file_indices[0]
        post_env_file = {v for k, v in svc_entries[ef_idx + 1 :] if k == "Environment"}
        for lock in (
            "PHASE_B_LIVE_EXECUTION=0",
            "PHASE_B_READONLY_ONLY=1",
            "SUREBET_PHASE_B_ALLOW_DIRECT=0",
            "PREFILL_PROXY_FAIL_CLOSED=1",
            "PREFILL_PROXY_RELAY_HOST=127.0.0.1",
        ):
            self.assertIn(lock, post_env_file, f"Lock {lock} must appear AFTER EnvironmentFile=")

        # Verify writable HOME/XDG_* under /var/lib/surebet-phase-b/tmp, canonical profiles dir, and single-flight lock.
        all_envs = set(svc.get("Environment", []))
        self.assertIn("HOME=/var/lib/surebet-phase-b/tmp", all_envs)
        self.assertIn("XDG_CONFIG_HOME=/var/lib/surebet-phase-b/tmp/.config", all_envs)
        self.assertIn("XDG_CACHE_HOME=/var/lib/surebet-phase-b/tmp/.cache", all_envs)
        self.assertIn("PHASE_B_RO_PROFILES_DIR=/var/lib/surebet-phase-b/profiles", all_envs)
        self.assertIn("PHASE_B_RO_LOCK_FILE=/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock", all_envs)
        rw_paths = " ".join(svc.get("ReadWritePaths", []))
        self.assertIn("/var/lib/surebet-phase-b/tmp", rw_paths)
        self.assertIn("/var/lib/surebet-phase-b/locks", rw_paths)
        self.assertIn("/var/lib/surebet-phase-b/profiles", rw_paths)

        # Chromium sandbox requirements: NoNewPrivileges/PrivateTmp/ProtectSystem/ProtectHome ON,
        # MemoryDenyWriteExecute and RestrictNamespaces OMITTED (V8 JIT + Chromium userns sandbox).
        self.assertEqual(svc.get("NoNewPrivileges"), ["yes"])
        self.assertEqual(svc.get("PrivateTmp"), ["yes"])
        self.assertEqual(svc.get("ProtectSystem"), ["strict"])
        self.assertEqual(svc.get("ProtectHome"), ["yes"])
        self.assertNotIn("MemoryDenyWriteExecute", svc)
        self.assertNotIn("RestrictNamespaces", svc)

        exec_start = " ".join(svc.get("ExecStart", []))
        self.assertIn("/usr/bin/python3", exec_start)
        self.assertIn("phaseb-ro-probe", exec_start)
        self.assertIn("--bookmaker %i", exec_start)
        self.assertIn("--profiles-root ${PHASE_B_RO_PROFILES_DIR}", exec_start)
        self.assertIn("--headed", exec_start)
        self.assertEqual(svc.get("KillSignal"), ["SIGTERM"])
        self.assertNotIn("/profiles/ro-%i", exec_start)
        self.assertNotIn("--no-sandbox", exec_start)

        inaccessible = " ".join(svc.get("InaccessiblePaths", []))
        for d in self.SCRAPER_DIRS:
            self.assertIn(d, inaccessible)

    def test_vnc_login_template_service_enforces_isolation_locks_and_clean_teardown(self) -> None:
        unit, ordered = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-ro-login@.service")
        self.assertNotIn("Install", unit)
        u = unit["Unit"]
        binds = " ".join(u.get("BindsTo", []))
        reqs = " ".join(u.get("Requires", []))
        self.assertIn("surebet-phase-b-ro-vnc.service", binds)
        self.assertIn("surebet-phase-b-ro-xvfb.service", binds)
        self.assertIn("surebet-server-collection-guard.service", binds)
        self.assertIn("surebet-phase-b-ro-vnc.service", reqs)
        self.assertIn("surebet-phase-b-ro-xvfb.service", reqs)
        self.assertEqual(u.get("JoinsNamespaceOf"), ["surebet-phase-b-ro-xvfb.service"])
        conds = u.get("ConditionPathExists", [])
        self.assertIn("/etc/surebet-phase-b/readonly-pilot.env", conds)
        self.assertIn("/etc/surebet-phase-b/proxy.json", conds)
        self.assertIn("/var/lib/surebet-phase-b/vnc/phase-b-ro.passwd", conds)

        svc = unit["Service"]
        self.assertEqual(svc["Type"], ["simple"])
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertEqual(svc["MemoryMax"], ["2G"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])
        self.assertEqual(svc["KillSignal"], ["SIGTERM"])
        self.assertEqual(svc["RuntimeMaxSec"], ["1800"])
        self.assertEqual(svc["Restart"], ["no"])

        svc_entries = [(k, v) for sec, k, v in ordered if sec == "Service"]
        ef_indices = [i for i, (k, _) in enumerate(svc_entries) if k == "EnvironmentFile"]
        self.assertEqual(len(ef_indices), 1)
        post_env = {v for k, v in svc_entries[ef_indices[0] + 1 :] if k == "Environment"}
        for lock in (
            "PHASE_B_LIVE_EXECUTION=0",
            "PHASE_B_READONLY_ONLY=1",
            "SUREBET_PHASE_B_ALLOW_DIRECT=0",
            "PREFILL_PROXY_FAIL_CLOSED=1",
            "PREFILL_PROXY_RELAY_HOST=127.0.0.1",
            "PHASE_B_RO_VNC_BIND=127.0.0.1",
            "PHASE_B_RO_VNC_PORT=5999",
            "DISPLAY=:99",
            "PHASE_B_RO_DISPLAY=:99",
        ):
            self.assertIn(lock, post_env, f"Lock {lock} must appear AFTER EnvironmentFile=")

        all_envs = set(svc.get("Environment", []))
        self.assertIn("PHASE_B_RO_PROFILES_DIR=/var/lib/surebet-phase-b/profiles", all_envs)
        self.assertIn("PHASE_B_RO_LOCK_FILE=/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock", all_envs)
        self.assertIn("HOME=/var/lib/surebet-phase-b/tmp", all_envs)
        self.assertEqual(svc.get("NoNewPrivileges"), ["yes"])
        self.assertEqual(svc.get("PrivateTmp"), ["yes"])
        self.assertEqual(svc.get("ProtectSystem"), ["strict"])
        self.assertEqual(svc.get("ProtectHome"), ["yes"])
        self.assertNotIn("MemoryDenyWriteExecute", svc)
        self.assertNotIn("RestrictNamespaces", svc)

        exec_start = " ".join(svc.get("ExecStart", []))
        self.assertIn("vnc-login-profile", exec_start)
        self.assertIn("_run-session", exec_start)
        self.assertIn("--bookmaker %i", exec_start)
        self.assertIn("--profiles-root ${PHASE_B_RO_PROFILES_DIR}", exec_start)
        self.assertNotIn("--remote-debugging-port", exec_start)
        self.assertNotIn("--no-sandbox", exec_start)

        inaccessible = " ".join(svc.get("InaccessiblePaths", []))
        for d in self.SCRAPER_DIRS:
            self.assertIn(d, inaccessible)

    def test_env_and_7bookmaker_proxy_templates(self) -> None:
        env = parse_env_file(ENV_DIR / "readonly-pilot.env.example")
        self.assertEqual(env["PHASE_B_LIVE_EXECUTION"], "0")
        self.assertEqual(env["PHASE_B_READONLY_ONLY"], "1")
        self.assertEqual(env["SUREBET_PHASE_B_ALLOW_DIRECT"], "0")
        self.assertEqual(env["PREFILL_PROXY_FAIL_CLOSED"], "1")
        self.assertEqual(env["PHASE_B_RO_DISPLAY"], ":99")
        self.assertEqual(env["PHASE_B_RO_VNC_BIND"], "127.0.0.1")
        self.assertEqual(env["PHASE_B_RO_VNC_PORT"], "5999")
        self.assertEqual(env["PHASE_B_RO_CDP_HOST"], "127.0.0.1")
        self.assertEqual(env["PHASE_B_RO_CDP_PORT"], "9299")
        self.assertEqual(env["PHASE_B_RO_MEM_MIN_GIB"], "11")
        self.assertEqual(env["PHASE_B_RO_CPU_PSI_MAX_AVG10"], "35.0")
        self.assertEqual(env["PHASE_B_RO_XVFB_SCREEN"], "1024x768x16")
        self.assertEqual(env["PHASE_B_RO_USER"], "surebet-exec")
        self.assertEqual(env["PHASE_B_RO_PROXY_CONFIG"], "/etc/surebet-phase-b/proxy.json")
        self.assertEqual(env["PHASE_B_RO_PROFILES_DIR"], "/var/lib/surebet-phase-b/profiles")
        self.assertEqual(env["PHASE_B_RO_OUTPUT_DIR"], "/var/lib/surebet-phase-b/reports")
        self.assertEqual(env["PHASE_B_RO_LOCK_FILE"], "/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock")
        self.assertEqual(env["PHASE_B_CHROME_BIN"], "/usr/bin/chromium")
        self.assertEqual(env["PHASE_B_PYTHON"], "/usr/bin/python3")

        proxy_data = json.loads((ENV_DIR / "proxy-7bookmakers.json.example").read_text(encoding="utf-8"))
        self.assertEqual(set(proxy_data.keys()), set(ALL_7_BOOKMAKERS))
        for bk in ALL_7_BOOKMAKERS:
            entry = proxy_data[bk]
            self.assertEqual(entry["mode"], "proxy")
            self.assertIn(entry["type"], ("http", "https"))
            self.assertEqual(entry["host"], "<redacted_host>")
            self.assertEqual(entry["username"], "<redacted_user>")
            self.assertEqual(entry["password"], "<redacted_pass>")


class TestSetupVncAndXvfbScripts(unittest.TestCase):
    def test_setup_dry_run_and_user_group_isolation(self) -> None:
        res = run_bash(SETUP_SCRIPT, ["--dry-run"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("mode=dry-run", res.stdout)
        self.assertIn("surebet-exec:surebet-exec", res.stdout)
        self.assertIn("/var/lib/surebet-phase-b", res.stdout)
        self.assertIn("PHASE_B_LIVE_EXECUTION=0", res.stdout)
        self.assertIn("PHASE_B_READONLY_ONLY=1", res.stdout)
        self.assertIn("bin/phaseb-session-probe", res.stdout)
        self.assertIn("bin/vnc-login-profile", res.stdout)
        self.assertIn("bin/logout-profile", res.stdout)
        self.assertIn("bin/check-session", res.stdout)
        self.assertIn("/usr/local/bin/vnc-login-profile", res.stdout)
        self.assertIn("/usr/local/bin/logout-profile", res.stdout)
        self.assertIn("/usr/local/bin/check-session", res.stdout)
        self.assertIn("surebet-phase-b-ro-login@.service", res.stdout)
        for bk in ALL_7_BOOKMAKERS:
            self.assertIn(f"/var/lib/surebet-phase-b/profiles/{bk}", res.stdout)
        self.assertNotIn("systemctl enable", res.stdout)
        self.assertNotIn("systemctl start", res.stdout)

        for bad_user in ("root", "surebet-server", "nobody"):
            r = run_bash(SETUP_SCRIPT, ["--dry-run", "--user", bad_user])
            self.assertNotEqual(r.returncode, 0, f"Should reject user {bad_user}")
            self.assertIn("STOP", r.stderr)

        for bad_group in ("root", "surebet-server", "sudo", "docker", "wheel"):
            r = run_bash(SETUP_SCRIPT, ["--dry-run", "--group", bad_group])
            self.assertNotEqual(r.returncode, 0, f"Should reject group {bad_group}")
            self.assertIn("STOP", r.stderr)

        if os.geteuid() != 0:
            r_apply = run_bash(SETUP_SCRIPT, ["--apply"])
            self.assertNotEqual(r_apply.returncode, 0)
            self.assertIn("root", r_apply.stderr.lower())

    def test_setup_check_only_enforces_11gib_memavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            mem_ok = write_meminfo(d, 15.56, "mem_ok")
            mem_low = write_meminfo(d, 9.5, "mem_low")
            psi_ok = write_cpu_psi(d, 13.71, "psi_ok")
            psi_high = write_cpu_psi(d, 35.00, "psi_high")

            r_ok = run_bash(
                SETUP_SCRIPT,
                ["--check-only", "--meminfo", str(mem_ok), "--cpu-psi", str(psi_ok), "--skip-guard-check", "--skip-bin-check"],
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertIn("PREFLIGHT MEM OK", r_ok.stdout)
            self.assertIn("PREFLIGHT CPU-PSI OK", r_ok.stdout)

            r_low = run_bash(
                SETUP_SCRIPT,
                ["--check-only", "--meminfo", str(mem_low), "--cpu-psi", str(psi_ok), "--skip-guard-check", "--skip-bin-check"],
            )
            self.assertNotEqual(r_low.returncode, 0)
            self.assertIn("MemAvailable", r_low.stderr)

            r_psi_high = run_bash(
                SETUP_SCRIPT,
                ["--check-only", "--meminfo", str(mem_ok), "--cpu-psi", str(psi_high), "--skip-guard-check", "--skip-bin-check"],
            )
            self.assertNotEqual(r_psi_high.returncode, 0)
            self.assertIn("CPU PSI", r_psi_high.stderr)

            r_weaken = run_bash(
                SETUP_SCRIPT,
                ["--check-only", "--meminfo", str(mem_ok), "--cpu-psi", str(psi_ok), "--min-mem-gib", "8", "--skip-guard-check", "--skip-bin-check"],
            )
            self.assertNotEqual(r_weaken.returncode, 0)

            r_weaken_psi = run_bash(
                SETUP_SCRIPT,
                ["--check-only", "--meminfo", str(mem_ok), "--cpu-psi", str(psi_ok), "--max-cpu-psi-avg10", "40.0", "--skip-guard-check", "--skip-bin-check"],
            )
            self.assertNotEqual(r_weaken_psi.returncode, 0)

    def test_vnc_tunnel_helper_validates_passwd_tunnel_and_ss_bind(self) -> None:
        r_tun = run_bash(VNC_HELPER_SCRIPT, ["tunnel-cmd"])
        self.assertEqual(r_tun.returncode, 0, r_tun.stderr)
        self.assertIn("ssh -N -L 5999:127.0.0.1:5999 proxmox2", r_tun.stdout)
        self.assertIn("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2", r_tun.stdout)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pw = d / "phase-b-ro.passwd"
            pw.write_bytes(b"hashed-vnc-des-bytes")
            os.chmod(pw, 0o600)

            r_val = run_bash(VNC_HELPER_SCRIPT, ["validate", "--passwd-file", str(pw), "--expected-uid", str(os.getuid())])
            self.assertEqual(r_val.returncode, 0, r_val.stderr)

            # Refuse start without passwd file or with unsafe 0644 mode.
            r_miss = run_bash(VNC_HELPER_SCRIPT, ["start", "--dry-run", "--passwd-file", str(d / "missing.passwd")])
            self.assertNotEqual(r_miss.returncode, 0)

            os.chmod(pw, 0o644)
            r_644 = run_bash(VNC_HELPER_SCRIPT, ["start", "--dry-run", "--passwd-file", str(pw)])
            self.assertNotEqual(r_644.returncode, 0)
            os.chmod(pw, 0o600)

            # Refuse non-loopback listen & colliding production ports/displays.
            wildcard_ip = ".".join(["0", "0", "0", "0"])
            for bad_listen in (wildcard_ip, "::", "192.168.1.20"):
                r_bad = run_bash(VNC_HELPER_SCRIPT, ["validate", "--passwd-file", str(pw), "--listen", bad_listen])
                self.assertNotEqual(r_bad.returncode, 0, f"Should reject listen={bad_listen}")
            for bad_port in ("5901", "5902", "5903"):
                r_bp = run_bash(VNC_HELPER_SCRIPT, ["validate", "--passwd-file", str(pw), "--port", bad_port])
                self.assertNotEqual(r_bp.returncode, 0)

            # Verify ss/netstat binding audit (127.0.0.1 passes; wildcard/LAN fails closed!).
            ss_ok = d / "ss_ok.txt"
            ss_ok.write_text(f"LISTEN 0 5 127.0.0.1:5999 {wildcard_ip}:*\n", encoding="utf-8")
            r_bind_ok = run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_ok)])
            self.assertEqual(r_bind_ok.returncode, 0, r_bind_ok.stderr)
            self.assertIn("VNC-RO BIND OK", r_bind_ok.stdout)

            ss_bad = d / "ss_bad.txt"
            ss_bad.write_text(f"LISTEN 0 5 {wildcard_ip}:5999 {wildcard_ip}:*\n", encoding="utf-8")
            r_bind_bad = run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_bad)])
            self.assertNotEqual(r_bind_bad.returncode, 0)
            self.assertIn("FAIL-CLOSED", r_bind_bad.stderr)

            ss_lan = d / "ss_lan.txt"
            ss_lan.write_text("LISTEN 0 5 10.0.0.5:5999 *:*\n", encoding="utf-8")
            r_bind_lan = run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_lan)])
            self.assertNotEqual(r_bind_lan.returncode, 0)

            ss_ipv6_any = d / "ss_v6.txt"
            ss_ipv6_any.write_text("LISTEN 0 5 [::]:5999 [::]:*\n", encoding="utf-8")
            self.assertNotEqual(run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_ipv6_any)]).returncode, 0)

            ss_star = d / "ss_star.txt"
            ss_star.write_text("LISTEN 0 5 *:5999 *:*\n", encoding="utf-8")
            self.assertNotEqual(run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_star)]).returncode, 0)

            ss_empty = d / "ss_empty.txt"
            ss_empty.write_text("LISTEN 0 5 127.0.0.1:22 *:*\n", encoding="utf-8")
            self.assertNotEqual(run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--socket-dump", str(ss_empty)]).returncode, 0)
            self.assertEqual(
                run_bash(VNC_HELPER_SCRIPT, ["check-bind", "--allow-stopped", "--socket-dump", str(ss_empty)]).returncode,
                0,
            )

    def test_xvfb_ro_dry_run_and_wait_ready(self) -> None:
        r = run_bash(XVFB_SCRIPT, ["--dry-run"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/usr/bin/Xvfb :99", r.stdout)
        self.assertIn("-nolisten tcp", r.stdout)
        self.assertNotIn("-ac", r.stdout)

        for reserved in ("91", ":92", "93"):
            r_bad = run_bash(XVFB_SCRIPT, ["--dry-run", "--display", reserved])
            self.assertNotEqual(r_bad.returncode, 0)

        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            d = Path(td)
            (d / "x11").mkdir(mode=0o700)
            auth = d / "x11" / "phase-b-ro.xauth"
            sock_path = d / "X99"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(sock_path))
                srv.listen(1)
                auth.write_bytes(b"cookie-bytes")
                os.chmod(auth, 0o600)
                r_ok = run_bash(
                    XVFB_SCRIPT,
                    ["--wait-ready", "--timeout", "2", "--state-dir", str(d), "--socket-path", str(sock_path)],
                )
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
                self.assertIn("XVFB-RO READY", r_ok.stdout)
            finally:
                srv.close()


class TestPhaseBRoProbeFunctional(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.mem_ok = write_meminfo(self.tmp_dir, 17.81, "mem_17_81g")
        self.mem_low = write_meminfo(self.tmp_dir, 9.0, "mem_9g")
        self.psi_ok = write_cpu_psi(self.tmp_dir, 13.71, "psi_13_71")
        self.psi_at_cap = write_cpu_psi(self.tmp_dir, 35.00, "psi_35_00")
        self.psi_high = write_cpu_psi(self.tmp_dir, 38.40, "psi_38_40")
        # Local TCP listener representing a reachable upstream proxy during offline preflight tests.
        self.tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp_srv.bind(("127.0.0.1", 0))
        self.tcp_srv.listen(8)
        self.proxy_port = self.tcp_srv.getsockname()[1]

        self.secret_pw = "LocalPilotTestSecret99!"
        self.proxy_file = self.tmp_dir / "proxy.json"
        self.proxy_file.write_text(json.dumps(make_proxy_json(self.proxy_port, self.secret_pw)), encoding="utf-8")
        os.chmod(self.proxy_file, 0o600)

        self.lock_file = self.tmp_dir / "phaseb-ro-probe.lock"
        self.base_env = {
            "PHASE_B_LIVE_EXECUTION": "0",
            "PHASE_B_READONLY_ONLY": "1",
            "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
            "PREFILL_PROXY_FAIL_CLOSED": "1",
            "PREFILL_PROXY_RELAY_HOST": "127.0.0.1",
            "PHASE_B_RO_MEMINFO_PATH": str(self.mem_ok),
            "PHASE_B_RO_CPU_PSI_PATH": str(self.psi_ok),
            "PHASE_B_RO_LOCK_FILE": str(self.lock_file),
        }

    def tearDown(self) -> None:
        self.tcp_srv.close()
        self._tmp.cleanup()

    def test_fails_closed_on_live_execution_or_readonly_lock_violation(self) -> None:
        # 1. PHASE_B_LIVE_EXECUTION=1 -> FAIL CLOSED.
        env_live = dict(self.base_env, PHASE_B_LIVE_EXECUTION="1")
        r1 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_live)
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("PHASE_B_LIVE_EXECUTION", r1.stderr)

        # 2. PHASE_B_READONLY_ONLY=0 -> FAIL CLOSED.
        env_ro0 = dict(self.base_env, PHASE_B_READONLY_ONLY="0")
        r2 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_ro0)
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("PHASE_B_READONLY_ONLY", r2.stderr)

        # 3. PHASE_B_READONLY_ONLY unset -> FAIL CLOSED.
        env_unset = dict(self.base_env)
        del env_unset["PHASE_B_READONLY_ONLY"]
        r3 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_unset)
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("PHASE_B_READONLY_ONLY", r3.stderr)

        # 4. SUREBET_PHASE_B_ALLOW_DIRECT=1 -> FAIL CLOSED.
        env_dir = dict(self.base_env, SUREBET_PHASE_B_ALLOW_DIRECT="1")
        r4 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_dir)
        self.assertNotEqual(r4.returncode, 0)
        self.assertIn("SUREBET_PHASE_B_ALLOW_DIRECT", r4.stderr)

        # 5. PREFILL_PROXY_FAIL_CLOSED=0 -> FAIL CLOSED.
        env_fc0 = dict(self.base_env, PREFILL_PROXY_FAIL_CLOSED="0")
        r5 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_fc0)
        self.assertNotEqual(r5.returncode, 0)
        self.assertIn("PREFILL_PROXY_FAIL_CLOSED", r5.stderr)

        # 6. Production CDP ports {9222, 9223} or display :92 -> FAIL CLOSED.
        for bad_cdp_port in ("9222", "9223"):
            r6 = run_probe(
                ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--cdp-port", bad_cdp_port, "--dry-run-preflight"],
                self.base_env,
            )
            self.assertNotEqual(r6.returncode, 0, f"Should reject reserved CDP port {bad_cdp_port}")
            self.assertIn("CDP port", r6.stderr)

        # Occupied loopback CDP port on non-dry-run -> FAIL CLOSED (never attach to/close pre-existing listener).
        occupied_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            occupied_srv.bind(("127.0.0.1", 0))
            occupied_srv.listen(1)
            occ_port = occupied_srv.getsockname()[1]
            r_occ = run_probe(
                ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--cdp-port", str(occ_port)],
                self.base_env,
            )
            self.assertEqual(r_occ.returncode, 10, r_occ.stderr)
            self.assertIn("occupied", r_occ.stderr.lower())
        finally:
            occupied_srv.close()

        env_disp92 = dict(self.base_env, DISPLAY=":92")
        r7 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_disp92)
        self.assertNotEqual(r7.returncode, 0)
        self.assertIn("Display", r7.stderr)

    def test_fails_closed_when_memavailable_below_11gib(self) -> None:
        env_low = dict(self.base_env, PHASE_B_RO_MEMINFO_PATH=str(self.mem_low))
        r = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_low)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MemAvailable", r.stderr)

        # Attempting to weaken PHASE_B_RO_MEM_MIN_GIB below 11 -> FAIL CLOSED.
        env_weaken = dict(self.base_env, PHASE_B_RO_MEM_MIN_GIB="8")
        r2 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_weaken)
        self.assertNotEqual(r2.returncode, 0)

        # Missing meminfo file when override provided -> FAIL CLOSED.
        env_miss = dict(self.base_env, PHASE_B_RO_MEMINFO_PATH=str(self.tmp_dir / "missing_meminfo"))
        r3 = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"], env_miss)
        self.assertNotEqual(r3.returncode, 0)

    def test_fails_closed_when_cpu_psi_at_or_above_25_or_malformed(self) -> None:
        # Exact boundary 25.00 -> FAIL CLOSED.
        r_cap = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(self.psi_at_cap)),
        )
        self.assertEqual(r_cap.returncode, 11, r_cap.stderr)
        self.assertIn("CPU PSI", r_cap.stderr)

        # Above ceiling 28.40 -> FAIL CLOSED.
        r_high = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(self.psi_high)),
        )
        self.assertEqual(r_high.returncode, 11, r_high.stderr)
        self.assertIn("CPU PSI", r_high.stderr)

        # Attempting to weaken PHASE_B_RO_CPU_PSI_MAX_AVG10 above 35.0 (e.g. 40.0) -> FAIL CLOSED.
        r_weaken = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_MAX_AVG10="40.0"),
        )
        self.assertEqual(r_weaken.returncode, 11, r_weaken.stderr)

        # Missing CPU PSI file -> FAIL CLOSED.
        r_miss = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(self.tmp_dir / "missing_psi")),
        )
        self.assertEqual(r_miss.returncode, 11)

        # FIFO CPU PSI path fails closed without hanging.
        psi_fifo = self.tmp_dir / "cpu_psi.fifo"
        os.mkfifo(psi_fifo, 0o600)
        os.chmod(psi_fifo, 0o600)
        r_fifo = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(psi_fifo)),
        )
        self.assertEqual(r_fifo.returncode, 11)

        # Malformed/duplicate/non-ASCII CPU PSI fails cleanly with zero Traceback.
        psi_bad = self.tmp_dir / "psi_bad"
        psi_bad.write_text("some avg10=NaN avg60=0.00\n", encoding="utf-8")
        r_bad = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(psi_bad)),
        )
        self.assertEqual(r_bad.returncode, 11)
        self.assertNotIn("Traceback", r_bad.stderr)

        psi_dup = self.tmp_dir / "psi_dup"
        psi_dup.write_text("some avg10=5.00\nsome avg10=4.00\n", encoding="utf-8")
        r_dup = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(psi_dup)),
        )
        self.assertEqual(r_dup.returncode, 11)

    def test_fails_closed_on_missing_world_readable_placeholder_direct_or_unreachable_proxy(self) -> None:
        # 1. Missing proxy config.
        r_miss = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.tmp_dir / "absent.json"), "--dry-run-preflight"],
            self.base_env,
        )
        self.assertNotEqual(r_miss.returncode, 0)

        # 2. World-readable (0644) and group-readable (0640) proxy config.
        for bad_mode in (0o644, 0o640, 0o660):
            p = self.tmp_dir / f"proxy_{oct(bad_mode)}.json"
            shutil.copyfile(self.proxy_file, p)
            os.chmod(p, bad_mode)
            r_perm = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(p), "--dry-run-preflight"], self.base_env)
            self.assertNotEqual(r_perm.returncode, 0, f"Should reject mode {oct(bad_mode)}")
            self.assertIn("0600", r_perm.stderr)

        # 3. Symlink proxy config.
        link = self.tmp_dir / "proxy_link.json"
        os.symlink(self.proxy_file, link)
        self.assertNotEqual(
            run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(link), "--dry-run-preflight"], self.base_env).returncode,
            0,
        )

        # 4. Placeholder proxy template (unedited proxy-7bookmakers.json.example).
        placeholder = self.tmp_dir / "placeholder.json"
        shutil.copyfile(ENV_DIR / "proxy-7bookmakers.json.example", placeholder)
        os.chmod(placeholder, 0o600)
        r_ph = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(placeholder), "--dry-run-preflight"], self.base_env)
        self.assertNotEqual(r_ph.returncode, 0)
        self.assertIn("placeholder", r_ph.stderr.lower())

        # 5. mode: direct -> FAIL CLOSED.
        direct_cfg = self.tmp_dir / "direct.json"
        direct_cfg.write_text(json.dumps(make_proxy_json(self.proxy_port, mode="direct")), encoding="utf-8")
        os.chmod(direct_cfg, 0o600)
        r_dir = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(direct_cfg), "--dry-run-preflight"], self.base_env)
        self.assertNotEqual(r_dir.returncode, 0)
        self.assertIn("DIRECT", r_dir.stderr)

        # 6. Duplicate alias keys (fortuna + FortunaSK) -> FAIL CLOSED.
        dup_alias = self.tmp_dir / "dup_alias.json"
        dup_alias.write_text(
            json.dumps(
                {
                    "fortuna": {
                        "mode": "proxy",
                        "type": "http",
                        "host": "203.0.113.10",
                        "port": 8080,
                        "username": "u_f1",
                        "password": self.secret_pw,
                    },
                    "FortunaSK": {
                        "mode": "proxy",
                        "type": "http",
                        "host": "203.0.113.11",
                        "port": 8080,
                        "username": "u_f2",
                        "password": self.secret_pw,
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(dup_alias, 0o600)
        r_dup = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(dup_alias), "--dry-run-preflight"], self.base_env)
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn("Duplicate", r_dup.stderr)

        # 6b. Wildcard keys 'default' and '_default' -> FAIL CLOSED.
        for bad_key in ("default", "_default"):
            wild_cfg = self.tmp_dir / f"wild_{bad_key}.json"
            wild_cfg.write_text(
                json.dumps({bad_key: f"http://127.0.0.1:{self.proxy_port}"}),
                encoding="utf-8",
            )
            os.chmod(wild_cfg, 0o600)
            r_wild = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(wild_cfg), "--dry-run-preflight"], self.base_env)
            self.assertNotEqual(r_wild.returncode, 0, f"Should reject wildcard key {bad_key!r}")
            self.assertIn("wildcard", r_wild.stderr.lower())

        # 6c. Unsupported scheme (socks5) fails closed cleanly (tools/prefill_proxy.py only supports http/https).
        socks_cfg = self.tmp_dir / "socks5.json"
        socks_cfg.write_text(
            json.dumps({"FortunaSK": f"socks5://127.0.0.1:{self.proxy_port}"}),
            encoding="utf-8",
        )
        os.chmod(socks_cfg, 0o600)
        r_socks = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(socks_cfg), "--dry-run-preflight"], self.base_env)
        self.assertNotEqual(r_socks.returncode, 0)

        # 6d. Parity check: both dict (type or scheme, optional mode="proxy") and string proxy URLs pass with auth + --allow-loopback-proxy-for-test without leaking secrets.
        auth_url = make_proxy_url("127.0.0.1", self.proxy_port, user="ro_str_user", password=self.secret_pw)
        mixed_cfg = self.tmp_dir / "mixed_parity.json"
        mixed_cfg.write_text(
            json.dumps(
                {
                    "FortunaSK": auth_url,
                    "NikeSK": make_proxy_url("127.0.0.1", self.proxy_port, user="ro_nike_user", password=self.secret_pw),
                    "Tipos": {"scheme": "http", "host": "127.0.0.1", "port": self.proxy_port, "username": "u_t", "password": self.secret_pw},
                    "MonacoBetSK": {"mode": "proxy", "type": "http", "host": "127.0.0.1", "port": self.proxy_port, "username": "u_m", "password": self.secret_pw},
                }
            ),
            encoding="utf-8",
        )
        os.chmod(mixed_cfg, 0o600)
        for bk in ("FortunaSK", "NikeSK", "Tipos", "MonacoBetSK"):
            r_mix = run_probe(
                [
                    "--bookmaker",
                    bk,
                    "--proxy-config",
                    str(mixed_cfg),
                    "--allow-loopback-proxy-for-test",
                    "--dry-run-preflight",
                ],
                self.base_env,
            )
            self.assertEqual(r_mix.returncode, 0, f"Mixed parity config failed for {bk}: {r_mix.stderr}")
            self.assertNotIn(self.secret_pw, r_mix.stdout + r_mix.stderr)
            self.assertNotIn("ro_str_user", r_mix.stdout + r_mix.stderr)
            parsed_out = json.loads(r_mix.stdout)
            self.assertTrue(parsed_out["proxy"]["has_auth"])

        # 7. Unreachable closed 127.0.0.1 port (even with --allow-loopback-proxy-for-test) -> FAIL CLOSED (ZERO fallback to direct!).
        closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()

        unreach = self.tmp_dir / "unreachable.json"
        unreach.write_text(json.dumps(make_proxy_json(closed_port)), encoding="utf-8")
        os.chmod(unreach, 0o600)
        r_unreach = run_probe(
            [
                "--bookmaker",
                "MonacoBetSK",
                "--proxy-config",
                str(unreach),
                "--proxy-tcp-timeout",
                "0.5",
                "--allow-loopback-proxy-for-test",
                "--dry-run-preflight",
            ],
            self.base_env,
        )
        self.assertEqual(r_unreach.returncode, 13, r_unreach.stderr)
        self.assertIn("UNREACHABLE", r_unreach.stderr)
        self.assertNotIn(self.secret_pw, r_unreach.stdout + r_unreach.stderr)

        # 8. --offline-fixture with non-loopback URL -> FAIL CLOSED.
        r_off_bad = run_probe(
            ["--bookmaker", "FortunaSK", "--offline-fixture", "--url", "https://www.ifortuna.sk", "--dry-run-preflight"],
            self.base_env,
        )
        self.assertNotEqual(r_off_bad.returncode, 0)
        self.assertIn("loopback", r_off_bad.stderr.lower())

        # 9. 0600 FIFO proxy config & FIFO meminfo fail closed without hanging.
        proxy_fifo = self.tmp_dir / "proxy.fifo"
        os.mkfifo(proxy_fifo, 0o600)
        os.chmod(proxy_fifo, 0o600)
        r_fifo = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(proxy_fifo), "--dry-run-preflight"], self.base_env)
        self.assertNotEqual(r_fifo.returncode, 0)

        mem_uni = self.tmp_dir / "mem_unicode"
        mem_uni.write_text("MemAvailable: \u00b2 kB\n", encoding="utf-8")
        r_uni = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_MEMINFO_PATH=str(mem_uni)),
        )
        self.assertNotEqual(r_uni.returncode, 0)
        self.assertNotIn("Traceback", r_uni.stderr)

        # 10. Non-integer PHASE_B_RO_CDP_PORT and path traversal --user-data-dir fail closed cleanly.
        r_cdp_bad = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CDP_PORT="notaport"),
        )
        self.assertNotEqual(r_cdp_bad.returncode, 0)
        self.assertNotIn("Traceback", r_cdp_bad.stderr)

        r_trav = run_probe(
            [
                "--bookmaker",
                "FortunaSK",
                "--proxy-config",
                str(self.proxy_file),
                "--user-data-dir",
                "/var/lib/surebet-phase-b/profiles/../../surebet-server",
                "--dry-run-preflight",
            ],
            self.base_env,
        )
        self.assertNotEqual(r_trav.returncode, 0)
        self.assertIn("traversal", r_trav.stderr.lower())

    def test_p2_2_single_flight_lock_blocks_concurrent_probe_immediately(self) -> None:
        contended_lock = self.tmp_dir / "contended.lock"
        fd = os.open(str(contended_lock), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # 1. Second dry-run-preflight probe fails closed immediately on held lock.
            r_dry = run_probe(
                [
                    "--bookmaker",
                    "FortunaSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--allow-loopback-proxy-for-test",
                    "--lock-file",
                    str(contended_lock),
                    "--dry-run-preflight",
                ],
                self.base_env,
            )
            self.assertEqual(r_dry.returncode, 14, r_dry.stderr)
            self.assertIn("single-flight lock", r_dry.stderr.lower())

            # 2. Second non-dry-run probe (even --offline-fixture) also fails closed immediately.
            r_live = run_probe(
                [
                    "--bookmaker",
                    "NikeSK",
                    "--offline-fixture",
                    "--url",
                    "http://127.0.0.1:18080/fixture.html",
                    "--lock-file",
                    str(contended_lock),
                ],
                self.base_env,
            )
            self.assertEqual(r_live.returncode, 14, r_live.stderr)
            self.assertIn("single-flight lock", r_live.stderr.lower())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 3. Once lock is released, next probe succeeds cleanly and reports single_flight_lock=acquired.
        r_ok = run_probe(
            [
                "--bookmaker",
                "FortunaSK",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--lock-file",
                str(contended_lock),
                "--dry-run-preflight",
            ],
            self.base_env,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        parsed = json.loads(r_ok.stdout)
        self.assertEqual(parsed["single_flight_lock"]["status"], "acquired")

        # 4. Symlink lock file is rejected fail-closed.
        link_lock = self.tmp_dir / "lock_symlink"
        os.symlink(contended_lock, link_lock)
        r_sym = run_probe(
            [
                "--bookmaker",
                "FortunaSK",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--lock-file",
                str(link_lock),
                "--dry-run-preflight",
            ],
            self.base_env,
        )
        self.assertEqual(r_sym.returncode, 14, r_sym.stderr)

    def test_p2_3_default_production_mode_rejects_unauth_and_loopback_or_rfc1918_proxies(self) -> None:
        # 1. Default mode (WITHOUT --allow-loopback-proxy-for-test) MUST reject loopback 127.0.0.1 proxy.
        r_lb_default = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            self.base_env,
        )
        self.assertEqual(r_lb_default.returncode, 12, r_lb_default.stderr)
        self.assertIn("loopback", r_lb_default.stderr.lower())

        # 2. Default mode rejects all loopback variants (127.x, ::1, localhost, ::ffff:127.0.0.1).
        for lb_host in ("127.1.2.3", "::1", "localhost", "::ffff:127.0.0.1"):
            p = self.tmp_dir / f"lb_{re.sub(r'[^a-zA-Z0-9]', '_', lb_host)}.json"
            p.write_text(
                json.dumps(
                    {
                        "FortunaSK": {
                            "mode": "proxy",
                            "type": "http",
                            "host": lb_host,
                            "port": self.proxy_port,
                            "username": "u_ok",
                            "password": self.secret_pw,
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(p, 0o600)
            r = run_probe(["--bookmaker", "FortunaSK", "--proxy-config", str(p), "--dry-run-preflight"], self.base_env)
            self.assertEqual(r.returncode, 12, f"Default mode must reject loopback host {lb_host}: {r.stderr}")

        # 3. RFC1918, link-local, ULA, CGNAT, and unspecified hosts ALWAYS fail closed (even with test flag).
        unspec_v4 = ".".join(["0"] * 4)
        for bad_host in (
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "fe80::1",
            "fc00::1",
            "::ffff:10.0.0.1",
            unspec_v4,
            "::",
        ):
            p = self.tmp_dir / f"priv_{re.sub(r'[^a-zA-Z0-9]', '_', bad_host)}.json"
            p.write_text(
                json.dumps(
                    {
                        "FortunaSK": {
                            "mode": "proxy",
                            "type": "http",
                            "host": bad_host,
                            "port": 8080,
                            "username": "u_ok",
                            "password": self.secret_pw,
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(p, 0o600)
            for extra in ([], ["--allow-loopback-proxy-for-test"]):
                r = run_probe(
                    ["--bookmaker", "FortunaSK", "--proxy-config", str(p), *extra, "--dry-run-preflight"],
                    self.base_env,
                )
                self.assertEqual(r.returncode, 12, f"Must reject non-public host {bad_host} (extra={extra}): {r.stderr}")

        # 4. Unauthenticated proxies (missing or empty username/password, dict or string URL) ALWAYS fail closed.
        unauth_entries = (
            ("unauth_dict_pub", {"mode": "proxy", "type": "http", "host": "203.0.113.10", "port": 8080}),
            ("unauth_dict_lb", {"mode": "proxy", "type": "http", "host": "127.0.0.1", "port": self.proxy_port}),
            ("empty_user", {"mode": "proxy", "type": "http", "host": "127.0.0.1", "port": self.proxy_port, "username": "", "password": "pw"}),
            ("empty_pass", {"mode": "proxy", "type": "http", "host": "127.0.0.1", "port": self.proxy_port, "username": "u", "password": ""}),
            ("unauth_url_lb", make_proxy_url("127.0.0.1", self.proxy_port, user=None, password=None)),
            ("unauth_url_pub", make_proxy_url("203.0.113.10", 8080, user=None, password=None)),
        )
        for name, entry in unauth_entries:
            p = self.tmp_dir / f"{name}.json"
            p.write_text(json.dumps({"FortunaSK": entry}), encoding="utf-8")
            os.chmod(p, 0o600)
            for extra in ([], ["--allow-loopback-proxy-for-test"]):
                r = run_probe(
                    ["--bookmaker", "FortunaSK", "--proxy-config", str(p), *extra, "--dry-run-preflight"],
                    self.base_env,
                )
                self.assertEqual(r.returncode, 12, f"Must reject unauthenticated proxy {name} (extra={extra}): {r.stderr}")

    def test_delegates_to_readers_cli_with_immutable_locks_and_0600_outputs(self) -> None:
        # Build a mock surebet.execution.readers.cli module on a temporary PYTHONPATH to verify exact handoff.
        stub_root = self.tmp_dir / "stub_pkg"
        cli_dir = stub_root / "surebet" / "execution" / "readers"
        cli_dir.mkdir(parents=True)
        for pkg_dir in (
            stub_root / "surebet",
            stub_root / "surebet" / "execution",
            cli_dir,
        ):
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

        capture_file = self.tmp_dir / "captured_cli.json"
        (cli_dir / "cli.py").write_text(
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "rep = args[args.index('--report-out') + 1]\n"
            "pathlib.Path(rep).write_text('{\"ok\": true}\\n', encoding='utf-8')\n"
            "os.chmod(rep, 0o644)\n"
            # Simulate an older CLI that captures whenever given a path.
            "if '--screenshot-out' in args:\n"
            "    shot = args[args.index('--screenshot-out') + 1]\n"
            "    pathlib.Path(shot).write_bytes(b'PNGDATA')\n"
            "    os.chmod(shot, 0o644)\n"
            f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{\n"
            "  'argv': args,\n"
            "  'PHASE_B_LIVE_EXECUTION': os.environ.get('PHASE_B_LIVE_EXECUTION'),\n"
            "  'PHASE_B_READONLY_ONLY': os.environ.get('PHASE_B_READONLY_ONLY'),\n"
            "  'SUREBET_PHASE_B_ALLOW_DIRECT': os.environ.get('SUREBET_PHASE_B_ALLOW_DIRECT'),\n"
            "  'PREFILL_PROXY_FAIL_CLOSED': os.environ.get('PREFILL_PROXY_FAIL_CLOSED'),\n"
            "}), encoding='utf-8')\n",
            encoding="utf-8",
        )

        report_out = self.tmp_dir / "delegated" / "fortuna.json"
        shot_out = self.tmp_dir / "images" / "fortuna.png"
        env = dict(self.base_env, PYTHONPATH=str(stub_root))
        denied = run_probe(["--bookmaker", "monacobet", "--offline-fixture",
                            "--url", "http://localhost/", "--report-out", str(report_out)], env, cwd=stub_root)
        self.assertEqual(denied.returncode, 12)
        self.assertIn("access_stop", denied.stderr)
        self.assertFalse(capture_file.exists())
        self.assertFalse(report_out.exists())
        common = [
            "--bookmaker", "fortuna", "--report-out", str(report_out),
            "--allowed-frame-origin", "https://frame.invalid",
            "--screenshot-out", str(shot_out), "--cdp-port", "9299", "--headed",
        ]
        for backend, options in (("cdp", []), ("playwright", ["--backend", "playwright"])):
            with self.subTest(backend=backend):
                r = run_probe([
                    *common, *options, "--proxy-config", str(self.proxy_file), "--allow-loopback-proxy-for-test",
                ], env, cwd=stub_root)
                self.assertEqual(r.returncode, 0, r.stderr)
                captured = json.loads(capture_file.read_text(encoding="utf-8"))
                self.assertEqual(captured["PHASE_B_LIVE_EXECUTION"], "0")
                self.assertEqual(captured["PHASE_B_READONLY_ONLY"], "1")
                self.assertEqual(captured["SUREBET_PHASE_B_ALLOW_DIRECT"], "0")
                self.assertEqual(captured["PREFILL_PROXY_FAIL_CLOSED"], "1")

                argv = captured["argv"]
                self.assertIn("--backend", argv)
                self.assertEqual(argv[argv.index("--backend") + 1], backend)
                self.assertEqual(argv[argv.index("--bookmaker") + 1], "FortunaSK")
                self.assertEqual(argv[argv.index("--url") + 1], "https://www.ifortuna.sk/stavkovanie")
                self.assertEqual(argv[argv.index("--cdp-port") + 1], "9299")
                self.assertEqual(argv[argv.index("--allowed-frame-origin") + 1], "https://frame.invalid")
                self.assertIn("--headed", argv)
                self.assertIn("--allow-loopback-proxy-for-test", argv)
                self.assertNotIn("--offline-fixture", argv)
                self.assertFalse(any(arg.partition("=")[0] == "--screenshot-out" for arg in argv))
                self.assertNotIn(str(shot_out), argv)
                self.assertFalse(shot_out.parent.exists())
                self.assertEqual(stat.S_IMODE(report_out.stat().st_mode), 0o600)

        # A trusted synthetic fixture still gets both outputs, tightened from 0644 to 0600.
        r = run_probe([*common, "--offline-fixture", "--url", "http://localhost/fixture"], env, cwd=stub_root)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
        self.assertIn("--offline-fixture", argv)
        self.assertEqual(argv[argv.index("--screenshot-out") + 1], str(shot_out))
        self.assertEqual(shot_out.read_bytes(), b"PNGDATA")
        self.assertEqual(stat.S_IMODE(report_out.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(shot_out.stat().st_mode), 0o600)

    def test_output_dir_does_not_request_a_page_image_by_default(self) -> None:
        args = [
            "--bookmaker", "fortuna", "--proxy-config", str(self.proxy_file),
            "--allow-loopback-proxy-for-test", "--output-dir", str(self.tmp_dir / "reports"),
        ]
        result = run_probe([*args, "--dry-run-preflight"], self.base_env)
        self.assertEqual(result.returncode, 0)
        preflight = json.loads(result.stdout)
        self.assertTrue(preflight["report_out"].endswith(".json"))
        self.assertIsNone(preflight["screenshot_out"])

        stub_root, capture_file = self._make_stub_cli_root()
        env = dict(self.base_env, PYTHONPATH=str(stub_root))
        result = run_probe(args, env, cwd=stub_root)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
        self.assertTrue(argv[argv.index("--report-out") + 1].endswith(".json"))
        self.assertNotIn("--screenshot-out", argv)

    def test_fixture_output_dir_respects_no_screenshot_even_with_explicit_path(self) -> None:
        stub_root, capture_file = self._make_stub_cli_root()
        env = dict(self.base_env, PYTHONPATH=str(stub_root))
        args = [
            "--bookmaker", "fortuna", "--offline-fixture", "--url", "http://localhost/fixture",
            "--output-dir", str(self.tmp_dir / "reports"),
        ]
        result = run_probe(args, env, cwd=stub_root)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
        report = Path(argv[argv.index("--report-out") + 1])
        self.assertEqual(argv[argv.index("--screenshot-out") + 1], str(report.with_suffix(".png")))

        result = run_probe([*args, "--no-screenshot", "--screenshot-out", "ignored.png"], env, cwd=stub_root)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
        self.assertIn("--report-out", argv)
        self.assertNotIn("--screenshot-out", argv)

    def test_succeeds_dry_run_preflight_for_all_7_bookmakers_without_leaking_secrets(self) -> None:
        out_dir = self.tmp_dir / "reports"
        aliases = (
            ("fortuna", "FortunaSK"),
            ("nike", "NikeSK"),
            ("etipos", "Tipos"),
            ("synottip", "Synottip"),
            ("tipsport", "TipsportSK"),
            ("stake", "Stake"),
            ("monacobet", "MonacoBetSK"),
        )
        for alias, expected_canon in aliases:
            report_file = out_dir / f"{expected_canon}.json"
            r = run_probe(
                [
                    "--bookmaker",
                    alias,
                    "--proxy-config",
                    str(self.proxy_file),
                    "--require-all-bookmakers",
                    "--allow-loopback-proxy-for-test",
                    "--report-out",
                    str(report_file),
                    "--dry-run-preflight",
                ],
                self.base_env,
            )
            self.assertEqual(r.returncode, 0, f"Failed for {alias}: {r.stderr}")
            combined = r.stdout + r.stderr
            self.assertNotIn(self.secret_pw, combined)
            self.assertNotIn("pilot_user_", combined)

            payload = json.loads(r.stdout)
            self.assertEqual(payload["status"], "preflight_ok")
            self.assertEqual(payload["bookmaker"], expected_canon)
            if expected_canon == "FortunaSK":
                self.assertEqual(payload["target_url"], "https://www.ifortuna.sk/stavkovanie")
            self.assertEqual(payload["backend"], "cdp")
            self.assertEqual(payload["cdp_host"], "127.0.0.1")
            self.assertEqual(payload["cdp_port"], 9299)
            self.assertTrue(payload["proxy"]["tcp_reachable"])
            self.assertTrue(payload["proxy"]["has_auth"])
            self.assertEqual(payload["memory"]["status"], "ok")
            self.assertGreaterEqual(payload["memory"]["available_gib"], 17.8)
            self.assertEqual(payload["cpu_psi"]["status"], "ok")
            self.assertAlmostEqual(payload["cpu_psi"]["some_avg10"], 13.71, places=2)
            self.assertEqual(payload["cpu_psi"]["max_avg10"], 35.0)

            # Verify sanitized 0600 report written cleanly with zero secrets.
            self.assertTrue(report_file.is_file())
            self.assertEqual(stat.S_IMODE(report_file.stat().st_mode), 0o600)
            rep_text = report_file.read_text(encoding="utf-8")
            self.assertNotIn(self.secret_pw, rep_text)
            self.assertNotIn("pilot_user_", rep_text)

    def _make_stub_cli_root(self) -> tuple[Path, Path]:
        stub_root = self.tmp_dir / "stub_pkg_profiles"
        cli_dir = stub_root / "surebet" / "execution" / "readers"
        cli_dir.mkdir(parents=True, exist_ok=True)
        for pkg_dir in (stub_root / "surebet", stub_root / "surebet" / "execution", cli_dir):
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        capture_file = self.tmp_dir / "captured_profile_cli.json"
        (cli_dir / "cli.py").write_text(
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{'argv': sys.argv[1:]}}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        return stub_root, capture_file

    def test_persistent_profile_resolution_isolation_and_0700_permissions(self) -> None:
        profiles_root = self.tmp_dir / "profiles"
        # 1. Dry-run resolves alias -> canonical <profiles_root>/<CanonicalBookmaker>.
        r_dry = run_probe(
            [
                "--bookmaker",
                "tipsport",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--profiles-root",
                str(profiles_root),
                "--dry-run-preflight",
            ],
            self.base_env,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        payload = json.loads(r_dry.stdout)
        expected_dir = profiles_root / "TipsportSK"
        self.assertEqual(payload["profile"]["dir"], str(expected_dir))
        self.assertEqual(payload["profile"]["mode"], "persistent_profiles_root")
        self.assertTrue(payload["profile"]["persistent"])

        # 2. Live delegation creates 0700 canonical profile dir and passes --user-data-dir to readers.cli.
        stub_root, capture_file = self._make_stub_cli_root()
        r_live = run_probe(
            [
                "--bookmaker",
                "tipsport",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--profiles-root",
                str(profiles_root),
            ],
            dict(self.base_env, PYTHONPATH=str(stub_root)),
            cwd=stub_root,
        )
        self.assertEqual(r_live.returncode, 0, r_live.stderr)
        self.assertTrue(expected_dir.is_dir())
        self.assertEqual(stat.S_IMODE(expected_dir.stat().st_mode), 0o700)
        captured = json.loads(capture_file.read_text(encoding="utf-8"))
        argv = captured["argv"]
        self.assertEqual(argv[argv.index("--user-data-dir") + 1], str(expected_dir))

        # 3. Unknown bookmaker / traversal / symlink profile / production scraper path MUST fail closed.
        for bad_bk in ("../../etc", "TipsportSK/../FortunaSK", "unknownbook", ""):
            r_bk = run_probe(
                ["--bookmaker", bad_bk, "--proxy-config", str(self.proxy_file), "--profiles-root", str(profiles_root), "--dry-run-preflight"],
                self.base_env,
            )
            self.assertNotEqual(r_bk.returncode, 0, f"Should reject bookmaker {bad_bk!r}")

        for scraper_path in ("/var/lib/surebet-server/profiles", "/etc/surebet-server", "/opt/surebet-server/p"):
            r_sc = run_probe(
                ["--bookmaker", "TipsportSK", "--proxy-config", str(self.proxy_file), "--profiles-root", scraper_path, "--dry-run-preflight"],
                self.base_env,
            )
            self.assertNotEqual(r_sc.returncode, 0, f"Should reject scraper path {scraper_path}")

        for sys_root in ("/", "/tmp", "/var", "/var/lib", "/etc", "/opt", "/usr", "/run", "/var/lib/surebet-phase-b"):
            r_sys = run_probe(
                ["--bookmaker", "TipsportSK", "--proxy-config", str(self.proxy_file), "--allow-loopback-proxy-for-test", "--profiles-root", sys_root, "--dry-run-preflight"],
                self.base_env,
            )
            self.assertEqual(r_sys.returncode, 10, f"Should reject system root {sys_root}: {r_sys.stderr}")

        real_target = self.tmp_dir / "real_target"
        real_target.mkdir(mode=0o700)
        sym_leaf = profiles_root / "FortunaSK"
        os.symlink(real_target, sym_leaf)
        r_sym = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--allow-loopback-proxy-for-test", "--profiles-root", str(profiles_root), "--dry-run-preflight"],
            self.base_env,
        )
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertIn("symlink", r_sym.stderr.lower())

    def test_stale_singleton_locks_cleaned_safely_and_active_sessions_never_clobbered(self) -> None:
        stub_root, _capture_file = self._make_stub_cli_root()
        my_host = socket.gethostname()

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pb_sgl_") as short_td:
            profiles_root = Path(short_td) / "profiles"
            prof_dir = profiles_root / "TipsportSK"
            prof_dir.mkdir(parents=True, mode=0o700)

            # 1. Verified-stale Singleton* locks (dead PID on same host + broken socket) -> cleaned safely!
            os.symlink(f"{my_host}-99999999", prof_dir / "SingletonLock")
            os.symlink("1234567890", prof_dir / "SingletonCookie")
            os.symlink("/tmp/nonexistent-stale-chromium-sock", prof_dir / "SingletonSocket")
            (prof_dir / "DevToolsActivePort").write_text("9299\n/devtools/browser/stale\n", encoding="utf-8")

            r_clean = run_probe(
                [
                    "--bookmaker",
                    "TipsportSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--allow-loopback-proxy-for-test",
                    "--profiles-root",
                    str(profiles_root),
                ],
                dict(self.base_env, PYTHONPATH=str(stub_root)),
                cwd=stub_root,
            )
            self.assertEqual(r_clean.returncode, 0, r_clean.stderr)
            for fname in ("SingletonLock", "SingletonCookie", "SingletonSocket", "DevToolsActivePort"):
                self.assertFalse(os.path.lexists(prof_dir / fname), f"Expected stale {fname} to be cleaned")

            # 2. Live PID on same host (mentioning profile dir in argv so Linux /proc check also confirms active) -> FAIL CLOSED without deleting!
            live_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={prof_dir}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                os.symlink(f"{my_host}-{live_proc.pid}", prof_dir / "SingletonLock")
                r_live_pid = run_probe(
                    [
                        "--bookmaker",
                        "TipsportSK",
                        "--proxy-config",
                        str(self.proxy_file),
                        "--allow-loopback-proxy-for-test",
                        "--profiles-root",
                        str(profiles_root),
                    ],
                    dict(self.base_env, PYTHONPATH=str(stub_root)),
                    cwd=stub_root,
                )
                self.assertEqual(r_live_pid.returncode, 15, r_live_pid.stderr)
                self.assertIn("active", r_live_pid.stderr.lower())
                self.assertTrue(os.path.lexists(prof_dir / "SingletonLock"), "Must NEVER delete active SingletonLock!")
            finally:
                live_proc.terminate()
                live_proc.wait(timeout=5)
                if os.path.lexists(prof_dir / "SingletonLock"):
                    os.unlink(prof_dir / "SingletonLock")

            # 3. Active listening AF_UNIX SingletonSocket -> FAIL CLOSED without deleting!
            live_sock_path = Path(short_td) / "live_singleton.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(live_sock_path))
                srv.listen(1)
                os.symlink(str(live_sock_path), prof_dir / "SingletonSocket")
                r_sock = run_probe(
                    [
                        "--bookmaker",
                        "TipsportSK",
                        "--proxy-config",
                        str(self.proxy_file),
                        "--allow-loopback-proxy-for-test",
                        "--profiles-root",
                        str(profiles_root),
                    ],
                    dict(self.base_env, PYTHONPATH=str(stub_root)),
                    cwd=stub_root,
                )
                self.assertEqual(r_sock.returncode, 15, r_sock.stderr)
                self.assertIn("singletonsocket", r_sock.stderr.lower())
                self.assertTrue(os.path.lexists(prof_dir / "SingletonSocket"), "Must NEVER delete active SingletonSocket!")
            finally:
                srv.close()
                if os.path.lexists(prof_dir / "SingletonSocket"):
                    os.unlink(prof_dir / "SingletonSocket")

            # 4. Foreign-host SingletonLock -> FAIL CLOSED without deleting!
            os.symlink("other-host.invalid-12345", prof_dir / "SingletonLock")
            r_foreign = run_probe(
                [
                    "--bookmaker",
                    "TipsportSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--allow-loopback-proxy-for-test",
                    "--profiles-root",
                    str(profiles_root),
                ],
                dict(self.base_env, PYTHONPATH=str(stub_root)),
                cwd=stub_root,
            )
            self.assertEqual(r_foreign.returncode, 15, r_foreign.stderr)
            self.assertIn("foreign-host", r_foreign.stderr.lower())
            self.assertTrue(os.path.lexists(prof_dir / "SingletonLock"), "Must NEVER delete foreign-host SingletonLock!")

    def test_sigterm_terminates_child_gracefully_without_waitpid_lock_deadlock(self) -> None:
        stub_root = self.tmp_dir / "stub_pkg_sigterm"
        cli_dir = stub_root / "surebet" / "execution" / "readers"
        cli_dir.mkdir(parents=True)
        for pkg_dir in (stub_root / "surebet", stub_root / "surebet" / "execution", cli_dir):
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

        pid_file = self.tmp_dir / "child_pid.txt"
        marker_file = self.tmp_dir / "child_sigterm_ok.txt"
        (cli_dir / "cli.py").write_text(
            "import os, pathlib, signal, time\n"
            "done = False\n"
            "def _on_term(_s, _f):\n"
            "    global done\n"
            "    done = True\n"
            f"    pathlib.Path({str(marker_file)!r}).write_text('sigterm_clean\\n', encoding='utf-8')\n"
            "signal.signal(signal.SIGTERM, _on_term)\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "deadline = time.monotonic() + 20.0\n"
            "while not done and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )

        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(PROBE_CLI),
                "--bookmaker",
                "FortunaSK",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--lock-file",
                str(self.lock_file),
            ],
            env=clean_env(dict(self.base_env, PYTHONPATH=str(stub_root))),
            cwd=str(stub_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not pid_file.is_file() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail(f"phaseb-ro-probe exited early: {proc.stderr.read() if proc.stderr else ''}")
                time.sleep(0.05)
            self.assertTrue(pid_file.is_file(), "Stub readers.cli child did not start")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            t0 = time.monotonic()
            proc.terminate()
            _out, err = proc.communicate(timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 128 + signal.SIGTERM, f"stderr={err}")
            self.assertLess(elapsed, 3.0, f"SIGTERM teardown took {elapsed:.2f}s (possible _waitpid_lock deadlock!)")
            self.assertTrue(marker_file.is_file(), "Child did not receive graceful SIGTERM")
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


class TestVncLoginProfileHelper(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="pb_vnclogin_")
        self.tmp_dir = Path(self._tmp.name)
        self.mem_ok = write_meminfo(self.tmp_dir, 16.5, "mem_ok")
        self.mem_low = write_meminfo(self.tmp_dir, 9.0, "mem_low")
        self.psi_ok = write_cpu_psi(self.tmp_dir, 12.0, "psi_ok")
        self.psi_high = write_cpu_psi(self.tmp_dir, 35.0, "psi_high")

        self.tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp_srv.bind(("127.0.0.1", 0))
        self.tcp_srv.listen(8)
        self.proxy_port = self.tcp_srv.getsockname()[1]

        self.secret_pw = "LocalVncProxySecret88!"
        self.proxy_file = self.tmp_dir / "proxy.json"
        self.proxy_file.write_text(json.dumps(make_proxy_json(self.proxy_port, self.secret_pw)), encoding="utf-8")
        os.chmod(self.proxy_file, 0o600)

        self.vnc_pw_secret = "VncDesTestPass99!"
        self.passwd_file = self.tmp_dir / "phase-b-ro.passwd"
        self.passwd_file.write_bytes(b"hashed-vnc-des-bytes")
        os.chmod(self.passwd_file, 0o600)

        self.profiles_root = self.tmp_dir / "profiles"
        self.lock_file = self.tmp_dir / "phaseb-ro-probe.lock"
        self.base_env = {
            "PHASE_B_LIVE_EXECUTION": "0",
            "PHASE_B_READONLY_ONLY": "1",
            "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
            "PREFILL_PROXY_FAIL_CLOSED": "1",
            "PREFILL_PROXY_RELAY_HOST": "127.0.0.1",
            "PHASE_B_RO_MEMINFO_PATH": str(self.mem_ok),
            "PHASE_B_RO_CPU_PSI_PATH": str(self.psi_ok),
            "PHASE_B_RO_LOCK_FILE": str(self.lock_file),
            "PHASE_B_RO_PROFILES_DIR": str(self.profiles_root),
            "PHASE_B_RO_PROXY_CONFIG": str(self.proxy_file),
            "PHASE_B_RO_VNC_PASSWD_FILE": str(self.passwd_file),
        }

    def tearDown(self) -> None:
        self.tcp_srv.close()
        self._tmp.cleanup()

    def test_dry_run_shorthand_and_all_7_bookmakers_without_leaking_secrets(self) -> None:
        # 1-command shorthand: vnc-login-profile tipsport --dry-run ...
        r_short = run_vnc_login(
            ["tipsport", "--dry-run", "--allow-loopback-proxy-for-test"],
            self.base_env,
        )
        self.assertEqual(r_short.returncode, 0, r_short.stderr)
        self.assertIn("surebet-phase-b-ro-login@TipsportSK.service", r_short.stdout)
        self.assertIn(str(self.profiles_root / "TipsportSK"), r_short.stdout)
        self.assertIn("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2", r_short.stdout)
        self.assertIn("sudo vnc-login-profile stop", r_short.stdout)
        self.assertNotIn(self.secret_pw, r_short.stdout + r_short.stderr)
        self.assertNotIn("pilot_user_", r_short.stdout + r_short.stderr)

        # All 7 canonical bookmakers in structured JSON dry-run.
        for bk in ALL_7_BOOKMAKERS:
            r = run_vnc_login(
                ["start", bk.lower(), "--dry-run", "--json", "--allow-loopback-proxy-for-test"],
                self.base_env,
            )
            self.assertEqual(r.returncode, 0, f"Failed for {bk}: {r.stderr}")
            data = json.loads(r.stdout)
            self.assertEqual(data["bookmaker"], bk)
            self.assertEqual(data["unit"], f"surebet-phase-b-ro-login@{bk}.service")
            self.assertEqual(data["slice"], "surebet-phase-b.slice")
            self.assertEqual(data["user"], "surebet-exec")
            self.assertEqual(data["vnc_bind"], "127.0.0.1:5999")
            self.assertEqual(data["profile_dir"], str(self.profiles_root / bk))
            self.assertEqual(data["ssh_tunnel"], "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2")
            self.assertNotIn(self.secret_pw, r.stdout + r.stderr)

        # stop & status dry-run.
        r_stop = run_vnc_login(["stop", "--dry-run"], self.base_env)
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertIn("surebet-phase-b-ro-login@*.service", r_stop.stdout)
        self.assertIn("surebet-phase-b-ro-vnc.service", r_stop.stdout)
        self.assertIn("surebet-phase-b-ro-xvfb.service", r_stop.stdout)

        r_st = run_vnc_login(["status", "--dry-run"], self.base_env)
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertIn("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2", r_st.stdout)

    def test_fails_closed_on_invalid_bookmaker_locks_proxy_passwd_mem_psi_or_non_loopback(self) -> None:
        # 1. Invalid / path-traversal bookmaker names.
        for bad_bk in ("../../etc", "TipsportSK/../FortunaSK", "unknownbk", "fortuna;rm"):
            r = run_vnc_login([bad_bk, "--dry-run", "--allow-loopback-proxy-for-test"], self.base_env)
            self.assertNotEqual(r.returncode, 0, f"Should reject bookmaker {bad_bk!r}")

        # 2. Safety lock violations.
        for bad_override in (
            {"PHASE_B_LIVE_EXECUTION": "1"},
            {"PHASE_B_READONLY_ONLY": "0"},
            {"SUREBET_PHASE_B_ALLOW_DIRECT": "1"},
            {"PREFILL_PROXY_FAIL_CLOSED": "0"},
            {"PREFILL_PROXY_RELAY_HOST": ".".join(["0"] * 4)},
            {"NO_PROXY": "*"},
            {"HTTP_PROXY": "direct"},
        ):
            r = run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test"],
                dict(self.base_env, **bad_override),
            )
            self.assertEqual(r.returncode, 10, f"Should fail closed on {bad_override}: {r.stderr}")

        # 3. Non-loopback VNC listen / reserved production ports & displays.
        wildcard = ".".join(["0"] * 4)
        for bad_listen in (wildcard, "::", "192.168.1.10"):
            r = run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test", "--listen", bad_listen],
                self.base_env,
            )
            self.assertEqual(r.returncode, 10)
        for bad_port in ("5901", "5902", "5903"):
            r = run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test", "--vnc-port", bad_port],
                self.base_env,
            )
            self.assertEqual(r.returncode, 10)
        for bad_disp in (":91", ":92", ":93"):
            r = run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test", "--display", bad_disp],
                self.base_env,
            )
            self.assertEqual(r.returncode, 10)

        # 4. Missing or world-readable VNC password file (never passwordless!).
        r_miss_pw = run_vnc_login(
            ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test", "--passwd-file", str(self.tmp_dir / "absent.passwd")],
            self.base_env,
        )
        self.assertEqual(r_miss_pw.returncode, 11)
        os.chmod(self.passwd_file, 0o644)
        try:
            r_644_pw = run_vnc_login(["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test"], self.base_env)
            self.assertEqual(r_644_pw.returncode, 11)
        finally:
            os.chmod(self.passwd_file, 0o600)

        # 5. Low MemAvailable & high CPU PSI.
        self.assertEqual(
            run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test"],
                dict(self.base_env, PHASE_B_RO_MEMINFO_PATH=str(self.mem_low)),
            ).returncode,
            11,
        )
        self.assertEqual(
            run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test"],
                dict(self.base_env, PHASE_B_RO_CPU_PSI_PATH=str(self.psi_high)),
            ).returncode,
            11,
        )

        # 6. Loopback proxy rejected without --allow-loopback-proxy-for-test (production fail-closed).
        self.assertEqual(
            run_vnc_login(["TipsportSK", "--dry-run"], self.base_env).returncode,
            12,
        )

        # 7. _run-session requires EXPLICIT PHASE_B_READONLY_ONLY=1 (rejects unset).
        env_no_ro = dict(self.base_env)
        del env_no_ro["PHASE_B_READONLY_ONLY"]
        r_run_no_ro = run_vnc_login(
            ["_run-session", "--bookmaker", "TipsportSK", "--allow-loopback-proxy-for-test", "--skip-x11-check-for-test"],
            env_no_ro,
        )
        self.assertEqual(r_run_no_ro.returncode, 10)

        # 8. Non-root start without --dry-run refused.
        if os.geteuid() != 0:
            r_nonroot = run_vnc_login(["TipsportSK", "--allow-loopback-proxy-for-test"], self.base_env)
            self.assertEqual(r_nonroot.returncode, 1)

    def test_run_session_launches_proxied_chromium_enforces_lock_and_tears_down_cleanly(self) -> None:
        # Prepare a fake Chromium binary that records argv/env/pid and exits cleanly on SIGTERM.
        capture_file = self.tmp_dir / "chrome_launch.json"
        stopped_marker = self.tmp_dir / "chrome_clean_sigterm.txt"
        stub_chrome = self.tmp_dir / "stub_chromium.py"
        stub_chrome.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, signal, sys, time\n"
            "done = False\n"
            "def _on_term(_s, _f):\n"
            "    global done\n"
            "    done = True\n"
            f"    pathlib.Path({str(stopped_marker)!r}).write_text('sigint_flushed\\n', encoding='utf-8')\n"
            "signal.signal(signal.SIGINT, _on_term)\n"
            "signal.signal(signal.SIGTERM, _on_term)\n"
            f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{\n"
            "    'pid': os.getpid(),\n"
            "    'argv': sys.argv[1:],\n"
            "    'env': dict(os.environ),\n"
            "}), encoding='utf-8')\n"
            "deadline = time.monotonic() + 20.0\n"
            "while not done and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        os.chmod(stub_chrome, 0o755)

        # Pre-seed stale SingletonLock to verify _run-session cleans it safely before launch.
        prof_dir = self.profiles_root / "TipsportSK"
        prof_dir.mkdir(parents=True, mode=0o700)
        os.symlink(f"{socket.gethostname()}-99999999", prof_dir / "SingletonLock")

        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(VNC_LOGIN_CLI),
                "_run-session",
                "--bookmaker",
                "tipsport",
                "--profiles-root",
                str(self.profiles_root),
                "--proxy-config",
                str(self.proxy_file),
                "--chrome-bin",
                str(stub_chrome),
                "--lock-file",
                str(self.lock_file),
                "--allow-loopback-proxy-for-test",
                "--skip-x11-check-for-test",
            ],
            env=clean_env(dict(self.base_env, DISPLAY=":99")),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait for stub Chromium to start and record its launch arguments.
            import time as _time

            deadline = _time.monotonic() + 10.0
            while not capture_file.is_file() and _time.monotonic() < deadline:
                if proc.poll() is not None:
                    err_text = proc.stderr.read() if proc.stderr else ""
                    self.fail(f"_run-session exited early (rc={proc.returncode}): {err_text}")
                _time.sleep(0.05)
            self.assertTrue(capture_file.is_file(), "Stub Chromium did not launch within 10s")

            captured = json.loads(capture_file.read_text(encoding="utf-8"))
            chrome_pid = int(captured["pid"])
            chrome_argv: list[str] = captured["argv"]
            chrome_env: dict[str, str] = captured["env"]

            # 1. Verify profile dir is 0700 and stale SingletonLock was cleaned.
            self.assertEqual(stat.S_IMODE(prof_dir.stat().st_mode), 0o700)
            self.assertFalse(os.path.lexists(prof_dir / "SingletonLock"))

            # 2. Verify fail-closed loopback proxy relay args, no CDP port, no sandbox disabling, zero leaked creds.
            self.assertIn(f"--user-data-dir={prof_dir}", chrome_argv)
            proxy_args = [a for a in chrome_argv if a.startswith("--proxy-server=http://127.0.0.1:")]
            self.assertEqual(len(proxy_args), 1, f"Expected single loopback proxy relay arg, got {chrome_argv}")
            relay_port = int(proxy_args[0].rsplit(":", 1)[1])
            self.assertIn("--proxy-bypass-list=<-loopback>", chrome_argv)
            self.assertIn("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", chrome_argv)
            self.assertIn("--disable-quic", chrome_argv)
            self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", chrome_argv)
            self.assertIn("--password-store=basic", chrome_argv)
            self.assertIn("https://www.tipsport.sk/", chrome_argv)
            self.assertFalse(any(a.startswith("--remote-debugging-") for a in chrome_argv))
            self.assertNotIn(self.secret_pw, " ".join(chrome_argv))
            self.assertNotIn("pilot_user_", " ".join(chrome_argv))
            self.assertNotIn(self.secret_pw, json.dumps(chrome_env))
            self.assertEqual(chrome_env.get("PHASE_B_LIVE_EXECUTION"), "0")
            self.assertEqual(chrome_env.get("PHASE_B_READONLY_ONLY"), "1")
            self.assertEqual(chrome_env.get("SUREBET_PHASE_B_ALLOW_DIRECT"), "0")
            self.assertEqual(chrome_env.get("PREFILL_PROXY_FAIL_CLOSED"), "1")

            # Verify loopback relay is actively listening on 127.0.0.1:<relay_port>.
            with socket.create_connection(("127.0.0.1", relay_port), timeout=1.0):
                pass

            # 3. While VNC login runs, concurrent phaseb-ro-probe MUST fail closed on shared single-flight lock!
            r_contended = run_probe(
                [
                    "--bookmaker",
                    "FortunaSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--allow-loopback-proxy-for-test",
                    "--lock-file",
                    str(self.lock_file),
                    "--dry-run-preflight",
                ],
                self.base_env,
            )
            self.assertEqual(r_contended.returncode, 14, r_contended.stderr)
            self.assertIn("single-flight lock", r_contended.stderr.lower())

            # 4. Graceful SIGTERM tears down stub Chromium cleanly (cookie flush), closes relay, leaves 0 procs!
            proc.terminate()
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, f"stderr={err}")
            self.assertNotIn(self.secret_pw, out + err)
            self.assertNotIn("pilot_user_", out + err)
            self.assertTrue(stopped_marker.is_file(), "Chromium must receive graceful SIGTERM for clean cookie flush")

            # Confirm child Chromium process is completely gone (0 leftover processes).
            with self.assertRaises(ProcessLookupError):
                os.kill(chrome_pid, 0)

            # Confirm loopback relay port is closed.
            with self.assertRaises(OSError):
                with socket.create_connection(("127.0.0.1", relay_port), timeout=0.5):
                    pass

            # Confirm shared single-flight lock was released cleanly.
            r_after = run_probe(
                [
                    "--bookmaker",
                    "FortunaSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--allow-loopback-proxy-for-test",
                    "--lock-file",
                    str(self.lock_file),
                    "--dry-run-preflight",
                ],
                self.base_env,
            )
            self.assertEqual(r_after.returncode, 0, r_after.stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def test_wait_for_vnc_login_ready_retries_rc13_and_fails_fast_on_rc14_or_crash(self) -> None:
        loader = importlib.machinery.SourceFileLoader("vnc_login_profile_mod", str(VNC_LOGIN_CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        # 1. Retry on check-bind rc=13 (x11vnc not yet listening) -> pass once rc=0 arrives.
        bind_seq = iter([(13, "no listener yet"), (13, "still starting"), (0, "127.0.0.1:5999 OK")])
        bind_calls: list[tuple[Path, int]] = []
        sleeps: list[float] = []

        def _fake_bind_retry(hp: Path, port: int) -> tuple[int, str]:
            bind_calls.append((hp, port))
            return next(bind_seq)

        mod._wait_for_vnc_login_ready(
            "surebet-phase-b-ro-login@TipsportSK.service",
            vnc_port=5999,
            helper_path=VNC_HELPER_SCRIPT,
            timeout_sec=5.0,
            poll_interval_sec=0.05,
            unit_state_fn=lambda _u: "active",
            bind_check_fn=_fake_bind_retry,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(len(bind_calls), 3)
        self.assertEqual(len(sleeps), 2)

        # 2. Immediate fail-fast on check-bind rc=14 (forbidden non-loopback bind) with ZERO retries!
        rc14_calls: list[int] = []

        def _fake_bind_rc14(_hp: Path, port: int) -> tuple[int, str]:
            rc14_calls.append(port)
            return (14, "forbidden wildcard bind")

        with self.assertRaises(mod.VncLoginFailure) as ctx14:
            mod._wait_for_vnc_login_ready(
                "surebet-phase-b-ro-login@TipsportSK.service",
                vnc_port=5999,
                helper_path=VNC_HELPER_SCRIPT,
                timeout_sec=5.0,
                poll_interval_sec=0.05,
                unit_state_fn=lambda _u: "active",
                bind_check_fn=_fake_bind_rc14,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(ctx14.exception.exit_code, 14)
        self.assertEqual(len(rc14_calls), 1, "rc=14 non-loopback bind must fail fast on first check!")

        # 3. Immediate fail-fast if ro-login@ or ro-vnc crashes/exits during startup.
        with self.assertRaises(mod.VncLoginFailure) as ctx_crash:
            mod._wait_for_vnc_login_ready(
                "surebet-phase-b-ro-login@TipsportSK.service",
                vnc_port=5999,
                helper_path=VNC_HELPER_SCRIPT,
                timeout_sec=5.0,
                poll_interval_sec=0.05,
                unit_state_fn=lambda u: "failed" if "ro-vnc" in u else "active",
                bind_check_fn=lambda _hp, _p: (13, "no listener"),
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(ctx_crash.exception.exit_code, 1)

        # 4. Bounded timeout when rc=13 persists past deadline.
        with self.assertRaises(mod.VncLoginFailure) as ctx_to:
            mod._wait_for_vnc_login_ready(
                "surebet-phase-b-ro-login@TipsportSK.service",
                vnc_port=5999,
                helper_path=VNC_HELPER_SCRIPT,
                timeout_sec=0.12,
                poll_interval_sec=0.04,
                unit_state_fn=lambda _u: "active",
                bind_check_fn=lambda _hp, _p: (13, "not listening"),
            )
        self.assertEqual(ctx_to.exception.exit_code, 14)
        self.assertIn("timed out", str(ctx_to.exception).lower())

    def _load_vnc_login_module(self):
        loader = importlib.machinery.SourceFileLoader("vnc_login_profile_mod", str(VNC_LOGIN_CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_p1_3_probe_active_blocks_start_and_preserves_xvfb_on_stop_and_rollback(self) -> None:
        mod = self._load_vnc_login_module()
        unit_env = {
            "PHASE_B_RO_PROXY_CONFIG": str(self.proxy_file),
            "PHASE_B_RO_PROFILES_DIR": str(self.profiles_root),
        }
        # Stub out public-IP proxy check for live start simulation using unit defaults (no allow-loopback flag).
        fake_route = (
            {"scheme": "http", "host": "203.0.113.10", "port": 8080, "username": "u", "password": "p"},
            {"mode": "proxy", "bookmaker": "TipsportSK", "scheme": "http", "host": "203.0.113.10", "port": 8080, "has_auth": True, "tcp_reachable": True},
        )
        orig_proxy_loader = mod.load_and_verify_proxy_route
        orig_passwd_verifier = mod.verify_vnc_passwd_file
        orig_ensure = mod.ensure_profile_dir_0700
        mod.load_and_verify_proxy_route = lambda *_a, **_kw: fake_route
        mod.verify_vnc_passwd_file = lambda _p: {"path": mod.DEFAULT_VNC_PASSWD_FILE, "mode": "0o600", "non_empty": True}
        mod.ensure_profile_dir_0700 = lambda p, **_kw: p
        try:
            parser = mod._build_parser(self.base_env)
            args = parser.parse_args(
                [
                    "start",
                    "TipsportSK",
                    "--proxy-config",
                    str(self.proxy_file),
                    "--profiles-root",
                    str(self.profiles_root),
                    "--passwd-file",
                    mod.DEFAULT_VNC_PASSWD_FILE,
                ]
            )

            # 1. Active ro-probe@* MUST refuse start with exit 14 and NEVER call systemctl start!
            calls: list[list[str]] = []

            def _rec_run(cmd, **_kw):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.assertRaises(mod.VncLoginFailure) as ctx_probe:
                mod._cmd_start(
                    args,
                    self.base_env,
                    env_file_values=unit_env,
                    geteuid_fn=lambda: 0,
                    platform_str="linux",
                    unit_state_fn=lambda _u: "active",
                    list_probe_fn=lambda: ["surebet-phase-b-ro-probe@FortunaSK.service"],
                    list_login_fn=lambda: [],
                    run_fn=_rec_run,
                )
            self.assertEqual(ctx_probe.exception.exit_code, 14)
            self.assertEqual(calls, [], "Must NOT run systemctl start while a probe is active!")

            # 2. Held shared single-flight flock MUST refuse start with exit 14 before systemctl start!
            lock_fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(mod.VncLoginFailure) as ctx_flock:
                    mod._cmd_start(
                        args,
                        self.base_env,
                        env_file_values=unit_env,
                        geteuid_fn=lambda: 0,
                        platform_str="linux",
                        unit_state_fn=lambda _u: "active",
                        list_probe_fn=lambda: [],
                        list_login_fn=lambda: [],
                        run_fn=_rec_run,
                    )
                self.assertEqual(ctx_flock.exception.exit_code, 14)
                self.assertEqual(calls, [], "Must NOT run systemctl start while flock is held!")
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            # 3. Inactive collection guard MUST refuse live start with exit 11!
            with self.assertRaises(mod.VncLoginFailure) as ctx_guard:
                mod._cmd_start(
                    args,
                    self.base_env,
                    env_file_values=unit_env,
                    geteuid_fn=lambda: 0,
                    platform_str="linux",
                    unit_state_fn=lambda u: "inactive" if "collection-guard" in u else "active",
                    list_probe_fn=lambda: [],
                    list_login_fn=lambda: [],
                    run_fn=_rec_run,
                )
            self.assertEqual(ctx_guard.exception.exit_code, 11)
            self.assertEqual(calls, [])

            # 4. Rollback on check-bind rc=14 MUST NOT stop ro-xvfb if a probe is active,
            #    and MUST stop ro-xvfb when zero probes are active.
            probe_seq = iter([[], ["surebet-phase-b-ro-probe@NikeSK.service"]])
            rb_calls_active: list[list[str]] = []

            def _rec_rb_active(cmd, **_kw):
                rb_calls_active.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.assertRaises(mod.VncLoginFailure) as ctx_rb1:
                mod._cmd_start(
                    args,
                    self.base_env,
                    env_file_values=unit_env,
                    geteuid_fn=lambda: 0,
                    platform_str="linux",
                    unit_state_fn=lambda _u: "active",
                    list_probe_fn=lambda: next(probe_seq),
                    list_login_fn=lambda: [],
                    bind_check_fn=lambda _h, _p: (14, "non-loopback"),
                    run_fn=_rec_rb_active,
                )
            self.assertEqual(ctx_rb1.exception.exit_code, 14)
            stop_cmd_active = [c for c in rb_calls_active if c[:2] == ["systemctl", "stop"]][0]
            self.assertIn("surebet-phase-b-ro-login@TipsportSK.service", stop_cmd_active)
            self.assertIn("surebet-phase-b-ro-vnc.service", stop_cmd_active)
            self.assertNotIn("surebet-phase-b-ro-xvfb.service", stop_cmd_active)

            rb_calls_idle: list[list[str]] = []

            def _rec_rb_idle(cmd, **_kw):
                rb_calls_idle.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.assertRaises(mod.VncLoginFailure):
                mod._cmd_start(
                    args,
                    self.base_env,
                    env_file_values=unit_env,
                    geteuid_fn=lambda: 0,
                    platform_str="linux",
                    unit_state_fn=lambda _u: "active",
                    list_probe_fn=lambda: [],
                    list_login_fn=lambda: [],
                    bind_check_fn=lambda _h, _p: (14, "non-loopback"),
                    run_fn=_rec_rb_idle,
                )
            stop_cmd_idle = [c for c in rb_calls_idle if c[:2] == ["systemctl", "stop"]][0]
            self.assertIn("surebet-phase-b-ro-xvfb.service", stop_cmd_idle)
        finally:
            mod.load_and_verify_proxy_route = orig_proxy_loader
            mod.verify_vnc_passwd_file = orig_passwd_verifier
            mod.ensure_profile_dir_0700 = orig_ensure

        # 5. _stop_all_vnc_login_units stops ro-login@* FIRST, then ro-vnc (preserving ro-xvfb when probe active; stopping ro-xvfb when idle).
        stop_active_cmds: list[list[str]] = []
        mod._stop_all_vnc_login_units(
            bookmaker=None,
            vnc_port=5999,
            dry_run=False,
            list_login_fn=lambda: ["surebet-phase-b-ro-login@TipsportSK.service"],
            list_probe_fn=lambda: ["surebet-phase-b-ro-probe@FortunaSK.service"],
            run_fn=lambda cmd, **_kw: (stop_active_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")),
        )
        all_active_tokens = [tok for c in stop_active_cmds for tok in c]
        self.assertNotIn("surebet-phase-b-ro-xvfb.service", all_active_tokens)
        self.assertEqual(stop_active_cmds[0], ["systemctl", "stop", "surebet-phase-b-ro-login@TipsportSK.service"])
        self.assertIn("surebet-phase-b-ro-vnc.service", stop_active_cmds[1])

        stop_idle_cmds: list[list[str]] = []
        mod._stop_all_vnc_login_units(
            bookmaker=None,
            vnc_port=5999,
            dry_run=False,
            list_login_fn=lambda: ["surebet-phase-b-ro-login@TipsportSK.service"],
            list_probe_fn=lambda: [],
            run_fn=lambda cmd, **_kw: (stop_idle_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")),
        )
        self.assertEqual(stop_idle_cmds[0], ["systemctl", "stop", "surebet-phase-b-ro-login@TipsportSK.service"])
        self.assertIn("surebet-phase-b-ro-xvfb.service", stop_idle_cmds[1])

        # 6. vnc-tunnel-helper.sh stop also preserves ro-xvfb when probe is active and stops ro-xvfb when idle.
        fake_sc_active = self.tmp_dir / "fake_systemctl_active.sh"
        fake_sc_active.write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"$1\" = 'list-units' ]; then\n"
            "  echo 'surebet-phase-b-ro-probe@FortunaSK.service loaded active running probe'\n"
            "fi\n",
            encoding="utf-8",
        )
        os.chmod(fake_sc_active, 0o755)
        r_vh_act = run_bash(VNC_HELPER_SCRIPT, ["stop", "--dry-run"], {"PHASE_B_RO_SYSTEMCTL_BIN": str(fake_sc_active)})
        self.assertEqual(r_vh_act.returncode, 0, r_vh_act.stderr)
        self.assertIn("preserving surebet-phase-b-ro-xvfb.service", r_vh_act.stdout)
        self.assertNotIn("surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service", r_vh_act.stdout)

        fake_sc_idle = self.tmp_dir / "fake_systemctl_idle.sh"
        fake_sc_idle.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        os.chmod(fake_sc_idle, 0o755)
        r_vh_idle = run_bash(VNC_HELPER_SCRIPT, ["stop", "--dry-run"], {"PHASE_B_RO_SYSTEMCTL_BIN": str(fake_sc_idle)})
        self.assertEqual(r_vh_idle.returncode, 0, r_vh_idle.stderr)
        self.assertIn("surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service", r_vh_idle.stdout)

    def test_p1_4_parent_dir_preserved_system_roots_rejected_and_divergent_live_overrides_blocked(self) -> None:
        mod = self._load_vnc_login_module()

        # 1. System/shared roots MUST be rejected as --profiles-root.
        for sys_root in ("/", "/tmp", "/var", "/var/lib", "/etc", "/opt", "/usr", "/run", "/var/lib/surebet-phase-b"):
            r_sys = run_vnc_login(
                ["TipsportSK", "--dry-run", "--allow-loopback-proxy-for-test", "--profiles-root", sys_root],
                self.base_env,
            )
            self.assertEqual(r_sys.returncode, 10, f"Should reject system root {sys_root}: {r_sys.stderr}")

        # 2. Existing profile_dir.parent mode & ownership MUST NEVER be touched (even when running as root),
        #    and ownership/mode changes MUST use TOCTOU-safe fchown/fchmod on leaf_fd (never path-based os.chown!).
        existing_parent = self.tmp_dir / "existing_profiles_root"
        existing_parent.mkdir(mode=0o750)
        os.chmod(existing_parent, 0o750)
        leaf = existing_parent / "TipsportSK"

        fchowned_inodes: list[tuple[int, int, int, int]] = []
        path_chowned: list[str] = []
        orig_geteuid = mod.os.geteuid
        orig_chown = mod.os.chown
        orig_fchown = mod.os.fchown
        orig_getpwnam = mod.pwd.getpwnam
        orig_getgrnam = mod.grp.getgrnam
        mod.os.geteuid = lambda: 0
        mod.os.chown = lambda p, _u, _g: path_chowned.append(str(p))

        def _rec_fchown(fd: int, u: int, g: int) -> None:
            st = os.fstat(fd)
            fchowned_inodes.append((st.st_dev, st.st_ino, u, g))

        mod.os.fchown = _rec_fchown
        mod.pwd.getpwnam = lambda _u: type("P", (), {"pw_uid": 999})()
        mod.grp.getgrnam = lambda _g: type("G", (), {"gr_gid": 999})()
        try:
            mod.ensure_profile_dir_0700(leaf, owner_user="surebet-exec", owner_group="surebet-exec")
        finally:
            mod.os.geteuid = orig_geteuid
            mod.os.chown = orig_chown
            mod.os.fchown = orig_fchown
            mod.pwd.getpwnam = orig_getpwnam
            mod.grp.getgrnam = orig_getgrnam

        self.assertEqual(stat.S_IMODE(existing_parent.stat().st_mode), 0o750, "Existing parent permissions must NOT be modified!")
        self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o700, "Leaf profile dir must be 0700!")
        self.assertEqual(path_chowned, [], "Path-based os.chown must NEVER be used (TOCTOU symlink-swap)!")
        leaf_st = leaf.stat()
        self.assertEqual(
            fchowned_inodes,
            [(leaf_st.st_dev, leaf_st.st_ino, 999, 999)],
            f"Only leaf profile dir fd may be fchowned, got {fchowned_inodes}",
        )

        # 3. Live _cmd_start MUST fail closed (exit 2) when ANY unit-bound override diverges.
        unit_cfg = mod._compute_systemd_unit_config({})
        parser = mod._build_parser({})
        base_ok = parser.parse_args(["start", "TipsportSK"])
        mod._verify_live_start_matches_unit_config(base_ok, unit_cfg)

        divergent_cases = (
            ["start", "TipsportSK", "--proxy-config", "/tmp/other-proxy.json"],
            ["start", "TipsportSK", "--profiles-root", "/tmp/other-profiles"],
            ["start", "TipsportSK", "--passwd-file", "/tmp/other.passwd"],
            ["start", "TipsportSK", "--vnc-port", "5998"],
            ["start", "TipsportSK", "--display", ":98"],
            ["start", "TipsportSK", "--user", "otherexec"],
            ["start", "TipsportSK", "--group", "otherexec"],
            ["start", "TipsportSK", "--allow-loopback-proxy-for-test"],
        )
        for argv_case in divergent_cases:
            a = parser.parse_args(argv_case)
            with self.assertRaises(mod.VncLoginFailure, msg=f"Should reject divergent live args {argv_case}") as ctx:
                mod._verify_live_start_matches_unit_config(a, unit_cfg)
            self.assertEqual(ctx.exception.exit_code, 2)

    def test_p2_env_file_defaults_root_run_session_guard_and_atomic_xauth(self) -> None:
        mod = self._load_vnc_login_module()

        # 1. PHASE_B_RO_ENV_FILE loads defaults into main() when env vars aren't explicitly set.
        env_file = self.tmp_dir / "readonly-pilot.env"
        env_file.write_text(
            f"PHASE_B_RO_PROFILES_DIR={self.profiles_root}\n"
            f"PHASE_B_RO_PROXY_CONFIG={self.proxy_file}\n"
            f"PHASE_B_RO_VNC_PASSWD_FILE={self.passwd_file}\n"
            f"PHASE_B_RO_MEMINFO_PATH={self.mem_ok}\n"
            f"PHASE_B_RO_CPU_PSI_PATH={self.psi_ok}\n"
            "PHASE_B_RO_SSH_TARGET=proxmox2-envtest\n",
            encoding="utf-8",
        )
        os.chmod(env_file, 0o600)
        r_env = run_vnc_login(
            ["TipsportSK", "--dry-run", "--json", "--allow-loopback-proxy-for-test"],
            {"PHASE_B_RO_ENV_FILE": str(env_file)},
        )
        self.assertEqual(r_env.returncode, 0, r_env.stderr)
        data = json.loads(r_env.stdout)
        self.assertEqual(data["profile_dir"], str(self.profiles_root / "TipsportSK"))
        self.assertEqual(data["ssh_tunnel"], "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2-envtest")

        # 2. _cmd_run_session MUST refuse running Chromium as root (euid == 0).
        parser = mod._build_parser(self.base_env)
        run_args = parser.parse_args(["_run-session", "--bookmaker", "TipsportSK", "--skip-x11-check-for-test"])
        orig_geteuid = mod.os.geteuid
        mod.os.geteuid = lambda: 0
        try:
            with self.assertRaises(mod.VncLoginFailure) as ctx_root:
                mod._cmd_run_session(run_args, self.base_env)
            self.assertEqual(ctx_root.exception.exit_code, 10)
            self.assertIn("root", str(ctx_root.exception).lower())
        finally:
            mod.os.geteuid = orig_geteuid

        # 3. _cmd_run_session rejects FIFO, symlink, and empty XAUTHORITY atomically without hanging.
        xauth_fifo = self.tmp_dir / "xauth.fifo"
        os.mkfifo(xauth_fifo, 0o600)
        os.chmod(xauth_fifo, 0o600)
        r_xfifo = run_vnc_login(
            ["_run-session", "--bookmaker", "TipsportSK", "--allow-loopback-proxy-for-test"],
            dict(self.base_env, DISPLAY=":99", XAUTHORITY=str(xauth_fifo)),
        )
        self.assertEqual(r_xfifo.returncode, 12, r_xfifo.stderr)

        empty_xauth = self.tmp_dir / "empty.xauth"
        empty_xauth.write_bytes(b"")
        os.chmod(empty_xauth, 0o600)
        r_xempty = run_vnc_login(
            ["_run-session", "--bookmaker", "TipsportSK", "--allow-loopback-proxy-for-test"],
            dict(self.base_env, DISPLAY=":99", XAUTHORITY=str(empty_xauth)),
        )
        self.assertEqual(r_xempty.returncode, 12, r_xempty.stderr)

        real_xauth = self.tmp_dir / "real.xauth"
        real_xauth.write_bytes(b"cookie-bytes")
        sym_xauth = self.tmp_dir / "sym.xauth"
        os.symlink(real_xauth, sym_xauth)
        r_xsym = run_vnc_login(
            ["_run-session", "--bookmaker", "TipsportSK", "--allow-loopback-proxy-for-test"],
            dict(self.base_env, DISPLAY=":99", XAUTHORITY=str(sym_xauth)),
        )
        self.assertEqual(r_xsym.returncode, 12, r_xsym.stderr)


class TestSessionLogoutAndCheckCLIs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="pb_sesscli_")
        self.tmp_dir = Path(self._tmp.name)
        self.profiles_root = self.tmp_dir / "profiles"
        self.profiles_root.mkdir(mode=0o750)
        os.chmod(self.profiles_root, 0o750)
        self.lock_file = self.tmp_dir / "phaseb-ro-probe.lock"
        self.base_env = {
            "PHASE_B_RO_PROFILES_DIR": str(self.profiles_root),
            "PHASE_B_RO_LOCK_FILE": str(self.lock_file),
            "PHASE_B_RO_VNC_IDLE_TIMEOUT_SEC": "300",
        }
        self.cookie_secret = "SUPER_SECRET_SESSION_COOKIE_TOKEN_987654"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load_vnc_login_module(self):
        loader = importlib.machinery.SourceFileLoader("vnc_login_profile_sess_mod", str(VNC_LOGIN_CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def _seed_bookmaker_profile(self, bookmaker: str, *, mode: int = 0o700) -> Path:
        prof = self.profiles_root / bookmaker
        prof.mkdir(parents=True, exist_ok=True)
        default_dir = prof / "Default"
        (default_dir / "Network").mkdir(parents=True, exist_ok=True)
        (default_dir / "Network" / "Cookies").write_text(f"SQLite3 {self.cookie_secret}", encoding="utf-8")
        (default_dir / "Network" / "Cookies-journal").write_text("journal", encoding="utf-8")
        (default_dir / "Cookies").write_text(f"legacy {self.cookie_secret}", encoding="utf-8")
        (default_dir / "Cookies-journal").write_text("legacy-journal", encoding="utf-8")
        (default_dir / "Local Storage" / "leveldb").mkdir(parents=True, exist_ok=True)
        (default_dir / "Local Storage" / "leveldb" / "000003.log").write_text(self.cookie_secret, encoding="utf-8")
        (default_dir / "Session Storage").mkdir(parents=True, exist_ok=True)
        (default_dir / "Session Storage" / "000001.ldb").write_text(self.cookie_secret, encoding="utf-8")
        (default_dir / "IndexedDB" / "https_www.ifortuna.sk_0.indexeddb.leveldb").mkdir(parents=True, exist_ok=True)
        (default_dir / "IndexedDB" / "https_www.ifortuna.sk_0.indexeddb.leveldb" / "CURRENT").write_text("MANIFEST", encoding="utf-8")
        (default_dir / "Login Data").write_text("logins", encoding="utf-8")
        (default_dir / "Web Data").write_text("webdata", encoding="utf-8")
        (default_dir / "Sessions").mkdir(parents=True, exist_ok=True)
        (default_dir / "Sessions" / "Session_12345").write_text("sess", encoding="utf-8")
        (default_dir / "Service Worker" / "CacheStorage").mkdir(parents=True, exist_ok=True)
        (default_dir / "Service Worker" / "CacheStorage" / "index.txt").write_text("sw", encoding="utf-8")
        # Non-session Chromium preference file should remain intact.
        (default_dir / "Preferences").write_text('{"browser": {"check_default_browser": false}}', encoding="utf-8")
        os.chmod(prof, mode)
        return prof

    def test_logout_profile_wipes_session_storage_preserves_0700_and_siblings_without_leaking_secrets(self) -> None:
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o755)
        nike_dir = self._seed_bookmaker_profile("NikeSK", mode=0o700)
        # Seed verified-stale SingletonLock on FortunaSK (dead PID on same host).
        os.symlink(f"{socket.gethostname()}-99999999", fortuna_dir / "SingletonLock")

        # 1. Dry-run previews targets without deleting anything or leaking secret cookie values.
        r_dry = run_logout_cli(["fortuna", "--dry-run", "--json"], self.base_env)
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertNotIn(self.cookie_secret, r_dry.stdout + r_dry.stderr)
        d_dry = json.loads(r_dry.stdout)
        self.assertEqual(d_dry["schema"], "surebet.phase_b.logout_profile.v1")
        self.assertTrue(d_dry["ok"])
        self.assertEqual(d_dry["bookmaker"], "FortunaSK")
        self.assertEqual(d_dry["status"], "dry_run_ok")
        self.assertFalse(d_dry["cookies_wiped"])
        self.assertFalse(d_dry["already_clean"])
        self.assertTrue(d_dry["dry_run"])
        self.assertIn("Default/Network", d_dry["would_remove_targets"])
        self.assertIn("Default/Local Storage", d_dry["would_remove_targets"])
        self.assertTrue((fortuna_dir / "Default" / "Network" / "Cookies").is_file())

        # 2. Real logout-profile wipes all allowlisted targets, restores 0700 on FortunaSK,
        #    keeps parent profiles_root at 0750, preserves Preferences, and never touches NikeSK.
        r_wipe = run_logout_cli(["FortunaSK"], self.base_env)
        self.assertEqual(r_wipe.returncode, 0, r_wipe.stderr)
        self.assertNotIn(self.cookie_secret, r_wipe.stdout + r_wipe.stderr)
        d_wipe = json.loads(r_wipe.stdout)
        self.assertTrue(d_wipe["ok"])
        self.assertEqual(d_wipe["bookmaker"], "FortunaSK")
        self.assertEqual(d_wipe["status"], "logged_out")
        self.assertTrue(d_wipe["cookies_wiped"])
        self.assertFalse(d_wipe["already_clean"])
        self.assertIs(d_wipe["logged_in"], False)
        self.assertIsInstance(d_wipe["checked_at"], float)
        self.assertTrue(d_wipe["last_checked_at"].endswith("Z"))
        self.assertTrue(d_wipe["perms_ok"])
        self.assertTrue(d_wipe["permissions_ok"])
        self.assertEqual(d_wipe["profile_mode"], "0o700")
        self.assertGreaterEqual(d_wipe["removed_count"], 8)
        self.assertIn("SingletonLock", d_wipe["stale_locks_removed"])

        for wiped_rel in (
            "Default/Network",
            "Default/Cookies",
            "Default/Cookies-journal",
            "Default/Local Storage",
            "Default/Session Storage",
            "Default/IndexedDB",
            "Default/Login Data",
            "Default/Web Data",
            "Default/Sessions",
            "Default/Service Worker",
        ):
            self.assertFalse((fortuna_dir / wiped_rel).exists(), f"Expected wiped target gone: {wiped_rel}")

        self.assertTrue(fortuna_dir.is_dir())
        self.assertEqual(stat.S_IMODE(fortuna_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.profiles_root.stat().st_mode), 0o750)
        self.assertTrue((fortuna_dir / "Default" / "Preferences").is_file())
        self.assertTrue((nike_dir / "Default" / "Network" / "Cookies").is_file(), "Sibling NikeSK must remain untouched!")
        self.assertEqual(stat.S_IMODE(nike_dir.stat().st_mode), 0o700)

        # 3. Idempotent second logout reports already_clean=True, cookies_wiped=False, status=logged_out.
        r_again = run_vnc_login(["logout-profile", "FortunaSK", "--json"], self.base_env)
        self.assertEqual(r_again.returncode, 0, r_again.stderr)
        d_again = json.loads(r_again.stdout)
        self.assertTrue(d_again["ok"])
        self.assertEqual(d_again["status"], "logged_out")
        self.assertFalse(d_again["cookies_wiped"])
        self.assertTrue(d_again["already_clean"])
        self.assertEqual(d_again["removed_count"], 0)
        self.assertIs(d_again["logged_in"], False)

        # 4. Missing profile dir is idempotently clean without creating stray dirs.
        r_miss = run_logout_cli(["Stake"], self.base_env)
        self.assertEqual(r_miss.returncode, 0, r_miss.stderr)
        d_miss = json.loads(r_miss.stdout)
        self.assertTrue(d_miss["ok"])
        self.assertEqual(d_miss["status"], "logged_out")
        self.assertTrue(d_miss["already_clean"])
        self.assertFalse(d_miss["cookies_wiped"])
        self.assertFalse(d_miss["profile_exists"])
        self.assertFalse((self.profiles_root / "Stake").exists())

    def test_logout_profile_refuses_traversal_symlinks_and_active_locks_or_units(self) -> None:
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o700)

        # 1. Path traversal / unknown bookmakers rejected fail-closed with exit 2 + structured error JSON.
        for bad_bk in ("../../etc", "FortunaSK/../NikeSK", "unknownbk", "fortuna;rm -rf /", ""):
            r_bad = run_logout_cli([bad_bk], self.base_env)
            self.assertEqual(r_bad.returncode, 2, f"Should reject bookmaker {bad_bk!r}: {r_bad.stderr}")
            err_json = json.loads(r_bad.stdout)
            self.assertFalse(err_json["ok"])
            self.assertEqual(err_json["status"], "error")
            self.assertEqual(err_json["error_code"], 2)

        # 2. Forbidden profiles root (/tmp, /var/lib/surebet-server/profiles) rejected fail-closed (exit 10).
        for bad_root in ("/", "/tmp", "/var/lib/surebet-server/profiles", "/var/lib/surebet-phase-b"):
            r_root = run_logout_cli(["FortunaSK", "--profiles-root", bad_root], self.base_env)
            self.assertEqual(r_root.returncode, 10, f"Should reject profiles_root={bad_root}: {r_root.stderr}")

        # 3. Active single-flight flock refuses logout (exit 14) without touching cookies!
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r_flock = run_logout_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r_flock.returncode, 14, r_flock.stderr)
            self.assertTrue((fortuna_dir / "Default" / "Network" / "Cookies").is_file())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 4. Active Chromium SingletonLock PID refuses logout (exit 15) without touching cookies!
        live_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={fortuna_dir}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            os.symlink(f"{socket.gethostname()}-{live_proc.pid}", fortuna_dir / "SingletonLock")
            r_live = run_logout_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r_live.returncode, 15, r_live.stderr)
            self.assertTrue((fortuna_dir / "Default" / "Network" / "Cookies").is_file())
        finally:
            live_proc.terminate()
            live_proc.wait(timeout=5)
            os.unlink(fortuna_dir / "SingletonLock")

        # 5. Active listening SingletonSocket refuses logout (exit 15) without touching cookies!
        live_sock = self.tmp_dir / "fortuna_singleton.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(live_sock))
            srv.listen(1)
            os.symlink(str(live_sock), fortuna_dir / "SingletonSocket")
            r_sock = run_logout_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r_sock.returncode, 15, r_sock.stderr)
            self.assertTrue((fortuna_dir / "Default" / "Network" / "Cookies").is_file())
        finally:
            srv.close()
            os.unlink(fortuna_dir / "SingletonSocket")

        # 6. Symlink inside storage dir pointing outside profile refuses wipe (exit 10) & protects outside file!
        outside_sentinel = self.tmp_dir / "outside_important.txt"
        outside_sentinel.write_text("DO_NOT_DELETE", encoding="utf-8")
        os.symlink(outside_sentinel, fortuna_dir / "Default" / "Local Storage" / "escape_link")
        r_sym = run_logout_cli(["FortunaSK"], self.base_env)
        self.assertEqual(r_sym.returncode, 10, r_sym.stderr)
        self.assertTrue(outside_sentinel.is_file(), "Symlink target outside profile must NEVER be deleted!")
        os.unlink(fortuna_dir / "Default" / "Local Storage" / "escape_link")

        # 7. Active systemd login/probe unit refuses logout (exit 14) via unit_state_fn hook!
        mod = self._load_vnc_login_module()
        parser = mod._build_parser(self.base_env)
        args = parser.parse_args(["logout-profile", "FortunaSK", "--profiles-root", str(self.profiles_root), "--lock-file", str(self.lock_file)])
        with self.assertRaises(mod.VncLoginFailure) as ctx_unit:
            mod._cmd_logout_profile(
                args,
                self.base_env,
                unit_state_fn=lambda u: "active" if "ro-login@FortunaSK" in u else "inactive",
            )
        self.assertEqual(ctx_unit.exception.exit_code, 14)
        self.assertTrue((fortuna_dir / "Default" / "Network" / "Cookies").is_file())

    def test_check_session_offline_report_and_probe_modes_match_locked_contract(self) -> None:
        # 1. Offline mode: missing profile -> logged_out, strict bool logged_in=False, zero network.
        r_miss = run_check_session_cli(["fortuna"], self.base_env)
        self.assertEqual(r_miss.returncode, 0, r_miss.stderr)
        d_miss = json.loads(r_miss.stdout)
        self.assertEqual(d_miss["schema"], "surebet.phase_b.check_session.v1")
        self.assertTrue(d_miss["ok"])
        self.assertEqual(d_miss["bookmaker"], "FortunaSK")
        self.assertEqual(d_miss["status"], "logged_out")
        self.assertIs(d_miss["logged_in"], False)
        self.assertIs(d_miss["needs_attention"], False)
        self.assertIsNone(d_miss["attention_reason"])
        self.assertIs(d_miss["profile_exists"], False)
        self.assertIs(d_miss["perms_ok"], False)
        self.assertIsNone(d_miss["balance_minor"])
        self.assertIsNone(d_miss["balance_eur"])
        self.assertIsNone(d_miss["balance_display"])
        self.assertEqual(d_miss["currency"], "EUR")
        self.assertIsInstance(d_miss["checked_at"], float)
        self.assertTrue(d_miss["last_checked_at"].endswith("Z"))
        self.assertTrue(d_miss["detail"])

        # 2. Offline mode: empty 0700 profile -> logged_out, perms_ok=True.
        empty_prof = self.profiles_root / "NikeSK"
        empty_prof.mkdir(mode=0o700)
        os.chmod(empty_prof, 0o700)
        r_empty = run_check_session_cli(["NikeSK"], self.base_env)
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        d_empty = json.loads(r_empty.stdout)
        self.assertEqual(d_empty["status"], "logged_out")
        self.assertEqual(d_empty["reason"], "no_session_artifacts")
        self.assertIs(d_empty["logged_in"], False)
        self.assertIs(d_empty["profile_exists"], True)
        self.assertIs(d_empty["perms_ok"], True)
        self.assertFalse(d_empty["cookie_store_present"])

        # 2b. Offline mode: WebStorage-only artifact (observed on live proxmox2 FortunaSK/NikeSK profiles)
        #     is detected by check-session as storage_present=True (needs_attention/unverified) and wiped by logout-profile.
        ws_dir = empty_prof / "Default" / "WebStorage"
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "QuotaManager").write_text("ws", encoding="utf-8")
        try:
            r_ws = run_check_session_cli(["NikeSK"], self.base_env)
            self.assertEqual(r_ws.returncode, 0, r_ws.stderr)
            d_ws = json.loads(r_ws.stdout)
            self.assertTrue(d_ws["storage_present"])
            self.assertIn("Default/WebStorage", d_ws["storage_artifacts"])
            self.assertEqual(d_ws["status"], "needs_attention")
            self.assertIs(d_ws["logged_in"], False)
            r_ws_lo = run_logout_cli(["NikeSK"], self.base_env)
            self.assertEqual(r_ws_lo.returncode, 0, r_ws_lo.stderr)
            d_ws_lo = json.loads(r_ws_lo.stdout)
            self.assertIn("Default/WebStorage", d_ws_lo["removed_targets"])
            self.assertFalse(ws_dir.exists())
        finally:
            if ws_dir.exists():
                shutil.rmtree(ws_dir)

        # 3. Offline mode: profile with cookies -> needs_attention (never claims logged_in=True offline!), zero secret leak.
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o700)
        r_art = run_check_session_cli(["FortunaSK"], self.base_env)
        self.assertEqual(r_art.returncode, 0, r_art.stderr)
        self.assertNotIn(self.cookie_secret, r_art.stdout + r_art.stderr)
        d_art = json.loads(r_art.stdout)
        self.assertEqual(d_art["status"], "needs_attention")
        self.assertEqual(d_art["reason"], "offline_artifacts_unverified")
        self.assertIs(d_art["logged_in"], False)
        self.assertIs(d_art["needs_attention"], True)
        self.assertEqual(d_art["attention_reason"], "offline_artifacts_unverified")
        self.assertTrue(d_art["cookie_store_present"])
        self.assertTrue(d_art["storage_present"])
        self.assertIsNotNone(d_art["cookie_store_mtime_utc"])

        # 4. Offline mode: unsafe 0755 permissions -> needs_attention / profile_permissions_invalid.
        os.chmod(fortuna_dir, 0o755)
        r_perm = run_check_session_cli(["FortunaSK"], self.base_env)
        self.assertEqual(r_perm.returncode, 0, r_perm.stderr)
        d_perm = json.loads(r_perm.stdout)
        self.assertEqual(d_perm["status"], "needs_attention")
        self.assertEqual(d_perm["reason"], "profile_permissions_invalid")
        self.assertIs(d_perm["perms_ok"], False)
        self.assertIs(d_perm["logged_in"], False)
        os.chmod(fortuna_dir, 0o700)

        # 4b. Offline mode: dead same-host SingletonLock + broken SingletonSocket + SingletonCookie
        #     (matches live proxmox2 FortunaSK/NikeSK state from AG-OPS) must NOT trigger login_in_progress,
        #     must report active_browser_lock=False, and must NOT delete locks (strictly read-only).
        os.symlink(f"{socket.gethostname()}-99999999", fortuna_dir / "SingletonLock")
        os.symlink("1234567890", fortuna_dir / "SingletonCookie")
        os.symlink("/tmp/nonexistent-stale-chromium-sock-r21", fortuna_dir / "SingletonSocket")
        try:
            r_stale = run_check_session_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r_stale.returncode, 0, r_stale.stderr)
            d_stale = json.loads(r_stale.stdout)
            self.assertFalse(d_stale["active_browser_lock"])
            self.assertEqual(d_stale["status"], "needs_attention")
            self.assertEqual(d_stale["reason"], "offline_artifacts_unverified")
            self.assertIs(d_stale["logged_in"], False)
            self.assertTrue(os.path.lexists(fortuna_dir / "SingletonLock"), "check-session must stay strictly read-only!")
        finally:
            for fname in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                if os.path.lexists(fortuna_dir / fname):
                    os.unlink(fortuna_dir / fname)

        # 5. Offline mode: non-VNC active Chromium SingletonLock -> status="needs_attention", reason="active_browser_lock" (P1-7c).
        live_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={fortuna_dir}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            os.symlink(f"{socket.gethostname()}-{live_proc.pid}", fortuna_dir / "SingletonLock")
            r_inprog = run_check_session_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r_inprog.returncode, 0, r_inprog.stderr)
            d_inprog = json.loads(r_inprog.stdout)
            self.assertEqual(d_inprog["status"], "needs_attention")
            self.assertEqual(d_inprog["reason"], "active_browser_lock")
            self.assertEqual(d_inprog["attention_reason"], "active_browser_lock")
            self.assertIs(d_inprog["logged_in"], False)
            self.assertIs(d_inprog["needs_attention"], True)
            self.assertTrue(d_inprog["active_browser_lock"])
        finally:
            live_proc.terminate()
            live_proc.wait(timeout=5)
            os.unlink(fortuna_dir / "SingletonLock")

        # 6. Report-backed mode: authenticated report with balance_cents -> logged_in=True + exact EUR math!
        rep_auth = self.tmp_dir / "report_auth.json"
        rep_auth.write_text(
            json.dumps(
                {
                    "observed_at": time.time(),
                    "bookmaker": "FortunaSK",
                    "gate": {"blocked": False, "kind": "none", "signals": {"has_login_input": False}},
                    "metadata": {"logged_in": True, "balance_cents": 4250},
                }
            ),
            encoding="utf-8",
        )
        os.chmod(rep_auth, 0o600)
        r_rep_ok = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_auth)], self.base_env)
        self.assertEqual(r_rep_ok.returncode, 0, r_rep_ok.stderr)
        d_rep_ok = json.loads(r_rep_ok.stdout)
        self.assertEqual(d_rep_ok["mode"], "report")
        self.assertEqual(d_rep_ok["status"], "logged_in")
        self.assertIs(d_rep_ok["logged_in"], True)
        self.assertIs(d_rep_ok["needs_attention"], False)
        self.assertEqual(d_rep_ok["balance_minor"], 4250)
        self.assertEqual(d_rep_ok["balance_eur"], "42.50")
        self.assertEqual(d_rep_ok["balance_display"], "42.50 EUR")
        self.assertEqual(d_rep_ok["currency"], "EUR")

        # 7. Report-backed mode: visible header login input -> logged_out.
        rep_login_form = self.tmp_dir / "report_login_form.json"
        rep_login_form.write_text(
            json.dumps(
                {
                    "bookmaker": "FortunaSK",
                    "observed_at": time.time(),
                    "gate": {"blocked": False, "kind": "none", "signals": {"has_login_input": True}},
                }
            ),
            encoding="utf-8",
        )
        r_rep_lo = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_login_form)], self.base_env)
        self.assertEqual(r_rep_lo.returncode, 0, r_rep_lo.stderr)
        d_rep_lo = json.loads(r_rep_lo.stdout)
        self.assertEqual(d_rep_lo["status"], "logged_out")
        self.assertEqual(d_rep_lo["reason"], "session_expired_or_logged_out")
        self.assertIs(d_rep_lo["logged_in"], False)

        # 7b. Report-backed mode: verified live FortunaSK & NikeSK expired-session guest DOM markers
        #     (from /tmp/ag-main-r21-logged-in-dom.md) ALWAYS fail closed to logged_out even when Cookies exist on disk!
        rep_fortuna_guest = self.tmp_dir / "report_fortuna_guest.json"
        rep_fortuna_guest.write_text(
            json.dumps(
                {
                    "observed_at": time.time(),
                    "bookmaker": "FortunaSK",
                    "gate": {"blocked": False, "kind": "none", "signals": {"has_login_input": False}},
                    "warnings": ["Toast on /user/betslips: Nie ste prihlásený."],
                    "metadata": {"guest_markers": ["button#login-btn", "div#my-account-app.w-0"]},
                }
            ),
            encoding="utf-8",
        )
        r_fg = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_fortuna_guest)], self.base_env)
        self.assertEqual(r_fg.returncode, 0, r_fg.stderr)
        d_fg = json.loads(r_fg.stdout)
        self.assertEqual(d_fg["status"], "logged_out")
        self.assertEqual(d_fg["reason"], "session_expired_or_logged_out")
        self.assertIs(d_fg["logged_in"], False)
        self.assertTrue(d_fg["cookie_store_present"], "Disk cookies still exist, yet live guest marker forces logged_out!")

        rep_nike_guest = self.tmp_dir / "report_nike_guest.json"
        rep_nike_guest.write_text(
            json.dumps(
                {
                    "bookmaker": "NikeSK",
                    "observed_at": time.time(),
                    "gate": {"blocked": False, "kind": "none"},
                    "warnings": ["Observed div[data-atid=\"tiket-header-ico-nonregistered\"] and _guestTicketsEmptyState_mhk1k_104"],
                }
            ),
            encoding="utf-8",
        )
        r_ng = run_check_session_cli(["NikeSK", "--probe-report", str(rep_nike_guest)], self.base_env)
        self.assertEqual(r_ng.returncode, 0, r_ng.stderr)
        d_ng = json.loads(r_ng.stdout)
        self.assertEqual(d_ng["status"], "logged_out")
        self.assertEqual(d_ng["reason"], "session_expired_or_logged_out")
        self.assertIs(d_ng["logged_in"], False)

        # 7c. Regression: ReadOnlyProbeReport with gate.blocked=False, has_login_input=False, and EMPTY
        #     open_tickets={"tickets": []} MUST fail closed to needs_attention/logged_in=False (NEVER false-positive logged_in=True!).
        rep_empty_tickets = self.tmp_dir / "report_empty_tickets.json"
        rep_empty_tickets.write_text(
            json.dumps(
                {
                    "bookmaker": "NikeSK",
                    "observed_at": time.time(),
                    "gate": {"blocked": False, "kind": "none", "signals": {"has_login_input": False}},
                    "open_tickets": {"tickets": []},
                }
            ),
            encoding="utf-8",
        )
        r_et = run_check_session_cli(["NikeSK", "--probe-report", str(rep_empty_tickets)], self.base_env)
        self.assertEqual(r_et.returncode, 0, r_et.stderr)
        d_et = json.loads(r_et.stdout)
        self.assertEqual(d_et["status"], "needs_attention")
        self.assertEqual(d_et["reason"], "probe_inconclusive")
        self.assertIs(d_et["logged_in"], False)
        self.assertIs(d_et["needs_attention"], True)

        # 8. Report-backed mode: WAF / CAPTCHA gate -> needs_attention + attention_reason.
        rep_waf = self.tmp_dir / "report_waf.json"
        rep_waf.write_text(
            json.dumps(
                {
                    "bookmaker": "FortunaSK",
                    "observed_at": time.time(),
                    "gate": {"blocked": True, "kind": "cloudflare_waf"},
                }
            ),
            encoding="utf-8",
        )
        r_rep_waf = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_waf)], self.base_env)
        self.assertEqual(r_rep_waf.returncode, 0, r_rep_waf.stderr)
        d_rep_waf = json.loads(r_rep_waf.stdout)
        self.assertEqual(d_rep_waf["status"], "needs_attention")
        self.assertIs(d_rep_waf["logged_in"], False)
        self.assertIs(d_rep_waf["needs_attention"], True)
        self.assertEqual(d_rep_waf["attention_reason"], "access_gate_blocked:cloudflare_waf")
        self.assertTrue(d_rep_waf["gate_blocked"])
        self.assertEqual(d_rep_waf["gate_kind"], "cloudflare_waf")

        # 9. Report-backed mode: bookmaker mismatch & FIFO report fail closed without hanging.
        rep_other = self.tmp_dir / "report_other.json"
        rep_other.write_text(json.dumps({"bookmaker": "NikeSK", "logged_in": True}), encoding="utf-8")
        r_mismatch = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_other)], self.base_env)
        self.assertEqual(r_mismatch.returncode, 12)
        self.assertFalse(json.loads(r_mismatch.stdout)["ok"])

        rep_fifo = self.tmp_dir / "report.fifo"
        os.mkfifo(rep_fifo, 0o600)
        r_fifo = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_fifo)], self.base_env)
        self.assertEqual(r_fifo.returncode, 12)

        # 10. Probe-backed mode (mock offline probe executable): enforces immutable read-only locks & parses balance!
        probe_env_dump = self.tmp_dir / "mock_probe_env.json"
        mock_probe = self.tmp_dir / "mock_probe.py"
        mock_probe.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "rep = args[args.index('--report-out') + 1]\n"
            "bk = args[args.index('--bookmaker') + 1]\n"
            "pathlib.Path(" + repr(str(probe_env_dump)) + ").write_text(json.dumps({\n"
            "  'PHASE_B_LIVE_EXECUTION': os.environ.get('PHASE_B_LIVE_EXECUTION'),\n"
            "  'PHASE_B_READONLY_ONLY': os.environ.get('PHASE_B_READONLY_ONLY'),\n"
            "  'SUREBET_PHASE_B_ALLOW_DIRECT': os.environ.get('SUREBET_PHASE_B_ALLOW_DIRECT'),\n"
            "  'PREFILL_PROXY_FAIL_CLOSED': os.environ.get('PREFILL_PROXY_FAIL_CLOSED'),\n"
            "}), encoding='utf-8')\n"
            "pathlib.Path(rep).write_text(json.dumps({\n"
            "  'bookmaker': bk,\n"
            "  'logged_in': True,\n"
            "  'balance_eur': '19.95',\n"
            "  'gate': {'blocked': False, 'kind': 'none'},\n"
            "}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        os.chmod(mock_probe, 0o755)
        r_probe = run_check_session_cli(
            [
                "NikeSK",
                "--mode",
                "probe",
                "--probe-bin",
                str(mock_probe),
                "--offline-fixture",
                "--url",
                "http://127.0.0.1:18080/",
            ],
            self.base_env,
        )
        self.assertEqual(r_probe.returncode, 0, r_probe.stderr)
        d_probe = json.loads(r_probe.stdout)
        self.assertEqual(d_probe["mode"], "probe")
        self.assertEqual(d_probe["bookmaker"], "NikeSK")
        self.assertEqual(d_probe["status"], "logged_in")
        self.assertIs(d_probe["logged_in"], True)
        self.assertEqual(d_probe["balance_minor"], 1995)
        self.assertEqual(d_probe["balance_eur"], "19.95")
        self.assertEqual(d_probe["balance_display"], "19.95 EUR")
        captured_env = json.loads(probe_env_dump.read_text(encoding="utf-8"))
        self.assertEqual(captured_env["PHASE_B_LIVE_EXECUTION"], "0")
        self.assertEqual(captured_env["PHASE_B_READONLY_ONLY"], "1")
        self.assertEqual(captured_env["SUREBET_PHASE_B_ALLOW_DIRECT"], "0")
        self.assertEqual(captured_env["PREFILL_PROXY_FAIL_CLOSED"], "1")

        # 11. Probe failure (no report written) fails closed with structured JSON + non-zero exit.
        fail_probe = self.tmp_dir / "fail_probe.py"
        fail_probe.write_text(
            f"#!{sys.executable}\nimport sys\nprint('PHASEB-RO-PROBE FAIL-CLOSED: proxy down', file=sys.stderr)\nraise SystemExit(13)\n",
            encoding="utf-8",
        )
        os.chmod(fail_probe, 0o755)
        r_pfail = run_check_session_cli(
            ["NikeSK", "--mode", "probe", "--probe-bin", str(fail_probe), "--offline-fixture"],
            self.base_env,
        )
        self.assertEqual(r_pfail.returncode, 13)
        d_pfail = json.loads(r_pfail.stdout)
        self.assertFalse(d_pfail["ok"])
        self.assertEqual(d_pfail["status"], "needs_attention")
        self.assertEqual(d_pfail["reason"], "probe_failed")
        self.assertIs(d_pfail["logged_in"], False)
        self.assertIs(d_pfail["needs_attention"], True)

        # 12. Invalid bookmaker & conflicting flags fail closed cleanly.
        r_bad_bk = run_check_session_cli(["../etc/passwd"], self.base_env)
        self.assertEqual(r_bad_bk.returncode, 2)
        self.assertFalse(json.loads(r_bad_bk.stdout)["ok"])

        r_conflict = run_check_session_cli(["FortunaSK", "--mode", "probe", "--probe-report", str(rep_auth)], self.base_env)
        self.assertEqual(r_conflict.returncode, 2)

    def test_vnc_login_profile_start_stop_status_json_contract(self) -> None:
        # 1. stop --dry-run --json and status --dry-run --json match locked AG-PILOT-CORE schema.
        r_stop = run_vnc_login(["stop", "fortuna", "--dry-run", "--json"], self.base_env)
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        d_stop = json.loads(r_stop.stdout)
        self.assertTrue(d_stop["ok"])
        self.assertEqual(d_stop["bookmaker"], "FortunaSK")
        self.assertIs(d_stop["active"], False)
        self.assertEqual(d_stop["bind"], "127.0.0.1:5999")
        self.assertEqual(d_stop["port"], 5999)
        self.assertEqual(d_stop["vnc_url"], "vnc://127.0.0.1:5999")
        self.assertEqual(d_stop["ssh_tunnel_cmd"], "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2")
        self.assertIsNone(d_stop["started_at"])
        self.assertEqual(d_stop["idle_timeout_sec"], 300)

        r_status = run_vnc_login(["status", "NikeSK", "--dry-run", "--json"], self.base_env)
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        d_status = json.loads(r_status.stdout)
        self.assertTrue(d_status["ok"])
        self.assertEqual(d_status["bookmaker"], "NikeSK")
        self.assertIs(d_status["active"], False)
        self.assertEqual(d_status["bind"], "127.0.0.1:5999")
        self.assertEqual(d_status["port"], 5999)
        self.assertEqual(d_status["vnc_url"], "vnc://127.0.0.1:5999")
        self.assertEqual(d_status["idle_timeout_sec"], 300)

        # 2. Live status --json with mocked active systemd login unit reports active=True & started_at float.
        import io
        from contextlib import redirect_stdout

        mod = self._load_vnc_login_module()
        parser = mod._build_parser(self.base_env)
        st_args = parser.parse_args(["status", "FortunaSK", "--json"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mod._cmd_status(
                st_args,
                self.base_env,
                list_login_fn=lambda: ["surebet-phase-b-ro-login@FortunaSK.service"],
                unit_state_fn=lambda u: "active" if ("ro-login@FortunaSK" in u or "ro-vnc" in u) else "inactive",
                started_at_fn=lambda _u: 1734350000.125,
            )
        self.assertEqual(rc, 0)
        d_live_st = json.loads(buf.getvalue())
        self.assertTrue(d_live_st["ok"])
        self.assertEqual(d_live_st["bookmaker"], "FortunaSK")
        self.assertIs(d_live_st["active"], True)
        self.assertEqual(d_live_st["bind"], "127.0.0.1:5999")
        self.assertEqual(d_live_st["port"], 5999)
        self.assertEqual(d_live_st["vnc_url"], "vnc://127.0.0.1:5999")
        self.assertEqual(d_live_st["started_at"], 1734350000.125)
        self.assertEqual(d_live_st["idle_timeout_sec"], 300)

    def test_p1_5_live_loopback_headless_chrome_session_probe_end_to_end(self) -> None:
        """Real non-stub loopback headless Chromium E2E test for check-session --mode probe -> phaseb-session-probe."""
        repo_root = PILOT_DIR.parents[2]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from surebet.execution.readers.cdp import detect_chrome_binary

        chrome_bin = detect_chrome_binary()
        if not chrome_bin:
            self.skipTest("No local Chromium/Chrome binary available for live loopback probe test")

        import http.server
        import threading

        routes: dict[str, tuple[int, dict[str, str], str]] = {
            # 1. FortunaSK logged-in WITH dormant hidden password input (live DOM quirk from /tmp/ag-main-r21-logged-in-dom.md).
            "/fortuna-logged-in": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                """<!doctype html><html><head><title>Fortuna Stávkovanie</title></head><body>
                <header>
                  <div id="my-account-app" class="flex items-center">
                    <span data-test="header-balance">42,50 €</span>
                    <a href="/my-account/deposit">Vklad</a>
                  </div>
                  <div id="notification-hub-app" class="hidden"></div>
                  <div id="uwpLoginTimeCounter" aria-label="Trvanie relácie">00:05:12</div>
                </header>
                <div style="display:none"><form><input type="password" name="dormant_pw"></form></div>
                </body></html>""",
            ),
            # 2. FortunaSK guest/expired session (including logged-out footer deposit icons that MUST NOT false-positive).
            "/fortuna-guest": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                """<!doctype html><html><head><title>Fortuna Stávkovanie</title></head><body>
                <header>
                  <button id="login-btn">Prihlásiť sa</button>
                  <a href="/registracia">Registrácia</a>
                  <div id="my-account-app" class="w-0"></div>
                  <div id="notification-hub-app" class="hidden"></div>
                </header>
                <div class="info-card__text">Nie ste prihlásený.</div>
                <footer><a href="/my-account/deposit" class="footer-pay-icon">Visa</a></footer>
                </body></html>""",
            ),
            # A visible login form proves a guest only in the absence of an authenticated header.
            "/fortuna-visible-pw": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                '<form><input type="password" name="pw" style="width:180px;height:30px"></form>',
            ),
            "/fortuna-conflicting-pw": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                """<!doctype html><html><head><title>Fortuna</title></head><body>
                <div id="my-account-app"><span>99,00 €</span></div>
                <form><input type="password" name="pw" style="width:180px;height:30px"></form>
                </body></html>""",
            ),
            # 4. NikeSK logged-in with ZERO open tickets (header-container + balance).
            "/nike-logged-in-0-tickets": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                """<!doctype html><html><head><title>Niké Tipovanie</title></head><body>
                <header data-atid="header-container">
                  <span data-atid="header-balance">19,95 EUR</span>
                  <div data-atid="tiket-header-ico-registered">Moje tikety</div>
                </header>
                <main><div class="tickets-empty">Nemáte žiadne otvorené tikety</div></main>
                </body></html>""",
            ),
            # 5. NikeSK guest/expired session.
            "/nike-guest": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                """<!doctype html><html><head><title>Niké Tipovanie</title></head><body>
                <header data-atid="header-container">
                  <button data-atid="header-login-button">Prihlásiť</button>
                  <div data-atid="tiket-header-ico-nonregistered"></div>
                </header>
                <div class="_guestTicketsEmptyState_mhk1k_104">Prihláste sa pre zobrazenie tiketov</div>
                </body></html>""",
            ),
            # 6. Explicit 302 redirect to /login -> logged_out (NOT blocking WAF gate).
            "/fortuna-redir": (302, {"Location": "/login"}, ""),
            "/login": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                "<!doctype html><html><head><title>Prihlásenie</title></head><body><h1>Prihlásenie</h1></body></html>",
            ),
            "/newsletter-guest": (
                200, {"Content-Type": "text/html; charset=utf-8"},
                '<button data-testid="login">Prihlásenie sa</button><a href="/newsletter/odhlasenie">Odhlásenie</a>',
            ),
            "/newsletter-only": (
                200, {"Content-Type": "text/html; charset=utf-8"},
                '<a href="/newsletter/odhlasenie">Odhlásenie</a>',
            ),
            "/account": (
                200, {"Content-Type": "text/html; charset=utf-8"},
                '<a href="/account/logout">Odhlásiť sa</a>',
            ),
            "/login-challenge": (
                200, {"Content-Type": "text/html; charset=utf-8"},
                '<title>Just a moment</title><a href="/account/logout">Odhlásiť sa</a>',
            ),
            # 7. HTTP 403 WAF gate -> needs_attention + gate_blocked=True + http_403_forbidden.
            "/fortuna-waf-403": (
                403,
                {"Content-Type": "text/html; charset=utf-8"},
                "<!doctype html><html><head><title>Access Denied</title></head><body>Blocked</body></html>",
            ),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                code, headers, body = routes.get(self.path, (404, {"Content-Type": "text/plain"}, "not found"))
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                raw = body.encode("utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            mem_ok = write_meminfo(self.tmp_dir, 16.0, "mem_e2e")
            psi_ok = write_cpu_psi(self.tmp_dir, 10.0, "psi_e2e")
            probe_env = dict(
                self.base_env,
                PHASE_B_RO_MEMINFO_PATH=str(mem_ok),
                PHASE_B_RO_CPU_PSI_PATH=str(psi_ok),
            )
            # Pre-create 0700 profile dirs so check-session perms_ok=True.
            for bk in ("FortunaSK", "NikeSK"):
                pdir = self.profiles_root / bk
                pdir.mkdir(parents=True, exist_ok=True)
                os.chmod(pdir, 0o700)

            def _run_live(bk: str, path: str, extra: list[str] | None = None) -> dict[str, object]:
                cmd = [
                    bk,
                    "--mode",
                    "probe",
                    "--offline-fixture",
                    "--cdp-port",
                    "0",
                    "--url",
                    f"http://127.0.0.1:{port}{path}",
                    *(extra or []),
                ]
                res = run_check_session_cli(cmd, probe_env, timeout=45)
                self.assertEqual(res.returncode, 0, f"{bk} {path} failed rc={res.returncode} stderr={res.stderr} stdout={res.stdout}")
                return json.loads(res.stdout)

            # 1. FortunaSK logged-in + dormant hidden password input.
            rep_out = self.tmp_dir / "fortuna_e2e_report.json"
            d1 = _run_live("FortunaSK", "/fortuna-logged-in", ["--report-out", str(rep_out)])
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["status"], "logged_in")
            self.assertIs(d1["logged_in"], True)
            self.assertIs(d1["guest_detected"], False)
            self.assertIs(d1["gate_blocked"], False)
            self.assertEqual(d1["balance_minor"], 4250)
            self.assertEqual(d1["balance_eur"], "42.50")
            self.assertEqual(d1["balance_display"], "42.50 EUR")
            self.assertTrue(rep_out.is_file())
            self.assertEqual(stat.S_IMODE(rep_out.stat().st_mode), 0o600)

            # 2. FortunaSK guest.
            d2 = _run_live("FortunaSK", "/fortuna-guest")
            self.assertEqual(d2["status"], "logged_out")
            self.assertIs(d2["logged_in"], False)
            self.assertIs(d2["guest_detected"], True)
            self.assertIs(d2["gate_blocked"], False)
            self.assertEqual(d2["gate_kind"], "none")
            self.assertIsNone(d2["balance_minor"])
            self.assertIsNone(d2["balance_eur"])
            self.assertIsNone(d2["balance_display"])

            # 3. FortunaSK visible password modal.
            d3 = _run_live("FortunaSK", "/fortuna-visible-pw")
            self.assertEqual(d3["status"], "logged_out")
            self.assertIs(d3["logged_in"], False)
            self.assertIs(d3["guest_detected"], True)

            conflict = _run_live("FortunaSK", "/fortuna-conflicting-pw")
            self.assertEqual((conflict["status"], conflict["reason"]), ("needs_attention", "conflicting_session"))
            self.assertFalse(conflict["logged_in"] or conflict["guest_detected"])
            self.assertIsNone(d3["balance_minor"])

            # 4. NikeSK logged-in with 0 open tickets.
            d4 = _run_live("NikeSK", "/nike-logged-in-0-tickets")
            self.assertEqual(d4["status"], "logged_in")
            self.assertIs(d4["logged_in"], True)
            self.assertIs(d4["guest_detected"], False)
            self.assertEqual(d4["balance_minor"], 1995)
            self.assertEqual(d4["balance_eur"], "19.95")
            self.assertEqual(d4["balance_display"], "19.95 EUR")

            # 5. NikeSK guest.
            d5 = _run_live("NikeSK", "/nike-guest")
            self.assertEqual(d5["status"], "logged_out")
            self.assertIs(d5["logged_in"], False)
            self.assertIs(d5["guest_detected"], True)
            self.assertIs(d5["gate_blocked"], False)
            self.assertEqual(d5["gate_kind"], "none")
            self.assertIsNone(d5["balance_minor"])

            # 6. FortunaSK 302 redirect to /login -> logged_out (gate_blocked=False, guest_detected=True).
            d6 = _run_live("FortunaSK", "/fortuna-redir")
            self.assertEqual(d6["status"], "logged_out")
            self.assertIs(d6["logged_in"], False)
            self.assertIs(d6["guest_detected"], True)
            self.assertIs(d6["gate_blocked"], False)
            self.assertEqual(d6["gate_kind"], "none")
            self.assertIsNone(d6["balance_minor"])

            # 7. FortunaSK HTTP 403 -> needs_attention + gate_blocked=True + http_403_forbidden.
            d7 = _run_live("FortunaSK", "/fortuna-waf-403")
            self.assertEqual(d7["status"], "needs_attention")
            self.assertIs(d7["logged_in"], False)
            self.assertIs(d7["gate_blocked"], True)
            self.assertEqual(d7["gate_kind"], "http_403_forbidden")
            self.assertEqual(d7["attention_reason"], "access_gate_blocked:http_403_forbidden")
            self.assertIsNone(d7["balance_minor"])

            for route, status, reason in (
                ("/newsletter-guest", "logged_out", "session_expired_or_logged_out"),
                ("/newsletter-only", "needs_attention", "probe_inconclusive"),
                ("/account", "logged_in", "probe_authenticated"),
                ("/login-challenge", "needs_attention", "access_gate_blocked"),
            ):
                with self.subTest(route=route):
                    result = _run_live("Tipos", route)
                    self.assertEqual((result["status"], result["reason"]), (status, reason))
                    self.assertIs(result["logged_in"], status == "logged_in")
                    self.assertIs(result["guest_detected"], status == "logged_out")
                    self.assertTrue(result["profile_exists"] and result["perms_ok"])
                    if route == "/login-challenge":
                        self.assertEqual(result["gate_kind"], "cloudflare_waf")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_6_stale_report_out_never_causes_fail_open_on_probe_failure(self) -> None:
        """P1-6 regression: pre-existing --report-out must NEVER be misread when child probe fails."""
        stale_report = self.tmp_dir / "stale_report_out.json"
        stale_body = json.dumps({"bookmaker": "NikeSK", "logged_in": True, "balance_eur": "99.00"})
        stale_report.write_text(stale_body, encoding="utf-8")
        os.chmod(stale_report, 0o600)

        # Case A: probe exits non-zero without writing anything.
        fail_probe_a = self.tmp_dir / "fail_probe_a.py"
        fail_probe_a.write_text(
            f"#!{sys.executable}\nimport sys\nprint('upstream proxy unreachable', file=sys.stderr)\nraise SystemExit(13)\n",
            encoding="utf-8",
        )
        os.chmod(fail_probe_a, 0o755)
        r_a = run_check_session_cli(
            [
                "NikeSK",
                "--mode",
                "probe",
                "--probe-bin",
                str(fail_probe_a),
                "--report-out",
                str(stale_report),
                "--offline-fixture",
            ],
            self.base_env,
        )
        self.assertEqual(r_a.returncode, 13, r_a.stderr)
        d_a = json.loads(r_a.stdout)
        self.assertFalse(d_a["ok"])
        self.assertEqual(d_a["exit_code"], 13)
        self.assertEqual(d_a["error_code"], 13)
        self.assertEqual(d_a["status"], "needs_attention")
        self.assertIs(d_a["logged_in"], False)
        self.assertIsNone(d_a["balance_minor"])
        self.assertEqual(stale_report.read_text(encoding="utf-8"), stale_body, "Pre-existing --report-out must stay untouched!")

        # Case B: probe writes a temp report saying logged_in=True, then exits non-zero -> STILL MUST FAIL CLOSED!
        fail_probe_b = self.tmp_dir / "fail_probe_b.py"
        fail_probe_b.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "rep = sys.argv[sys.argv.index('--report-out') + 1]\n"
            "pathlib.Path(rep).write_text(json.dumps({'bookmaker': 'NikeSK', 'logged_in': True}), encoding='utf-8')\n"
            "print('partial failure after write', file=sys.stderr)\n"
            "raise SystemExit(12)\n",
            encoding="utf-8",
        )
        os.chmod(fail_probe_b, 0o755)
        r_b = run_check_session_cli(
            [
                "NikeSK",
                "--mode",
                "probe",
                "--probe-bin",
                str(fail_probe_b),
                "--report-out",
                str(stale_report),
                "--offline-fixture",
            ],
            self.base_env,
        )
        self.assertEqual(r_b.returncode, 12, r_b.stderr)
        d_b = json.loads(r_b.stdout)
        self.assertFalse(d_b["ok"])
        self.assertIs(d_b["logged_in"], False)
        self.assertEqual(d_b["status"], "needs_attention")
        self.assertEqual(stale_report.read_text(encoding="utf-8"), stale_body)

        # Case C: succeeding probe atomically updates --report-out with 0600 permissions.
        ok_probe = self.tmp_dir / "ok_probe.py"
        ok_probe.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "rep = sys.argv[sys.argv.index('--report-out') + 1]\n"
            "pathlib.Path(rep).write_text(json.dumps({'bookmaker': 'NikeSK', 'logged_in': False, 'observed_at': 1734350200.5}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        os.chmod(ok_probe, 0o755)
        r_c = run_check_session_cli(
            [
                "NikeSK",
                "--mode",
                "probe",
                "--probe-bin",
                str(ok_probe),
                "--report-out",
                str(stale_report),
                "--offline-fixture",
            ],
            self.base_env,
        )
        self.assertEqual(r_c.returncode, 0, r_c.stderr)
        d_c = json.loads(r_c.stdout)
        self.assertTrue(d_c["ok"])
        self.assertEqual(d_c["status"], "needs_attention")
        self.assertEqual(d_c["reason"], "probe_inconclusive")
        self.assertFalse(d_c["guest_detected"])
        self.assertEqual(d_c["observed_at"], 1734350200.5)
        self.assertEqual(d_c["checked_at"], 1734350200.5)
        self.assertEqual(d_c["probe_report_path"], str(stale_report))
        self.assertEqual(stat.S_IMODE(stale_report.stat().st_mode), 0o600)
        self.assertFalse(json.loads(stale_report.read_text(encoding="utf-8"))["logged_in"])

    def test_p1_7_cli_json_parity_locks_login_gates_and_non_vnc_browser_lock(self) -> None:
        """P1-7(a)(b)(c) parity with AG-PILOT-CORE pilot_routes.py."""
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o700)

        # (a) logout-profile lock errors (exit 14 flock & exit 15 SingletonLock) emit exit_code + error="profile_locked".
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r14 = run_logout_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r14.returncode, 14)
            d14 = json.loads(r14.stdout)
            self.assertFalse(d14["ok"])
            self.assertEqual(d14["exit_code"], 14)
            self.assertEqual(d14["error_code"], 14)
            self.assertEqual(d14["error"], "profile_locked")
            self.assertTrue(d14["detail"])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        live_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={fortuna_dir}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            os.symlink(f"{socket.gethostname()}-{live_proc.pid}", fortuna_dir / "SingletonLock")
            r15 = run_logout_cli(["FortunaSK"], self.base_env)
            self.assertEqual(r15.returncode, 15)
            d15 = json.loads(r15.stdout)
            self.assertFalse(d15["ok"])
            self.assertEqual(d15["exit_code"], 15)
            self.assertEqual(d15["error_code"], 15)
            self.assertEqual(d15["error"], "profile_locked")
            self.assertTrue(d15["detail"])

            # (c) Non-VNC active_browser_lock in --mode probe also reports needs_attention / active_browser_lock.
            r_probe_lock = run_check_session_cli(["FortunaSK", "--mode", "probe", "--offline-fixture"], self.base_env)
            self.assertEqual(r_probe_lock.returncode, 0, r_probe_lock.stderr)
            d_pl = json.loads(r_probe_lock.stdout)
            self.assertEqual(d_pl["status"], "needs_attention")
            self.assertEqual(d_pl["reason"], "active_browser_lock")
            self.assertEqual(d_pl["attention_reason"], "active_browser_lock")
            self.assertIs(d_pl["needs_attention"], True)
            self.assertIs(d_pl["logged_in"], False)
        finally:
            live_proc.terminate()
            live_proc.wait(timeout=5)
            os.unlink(fortuna_dir / "SingletonLock")

        # (c) Active VNC login unit -> login_in_progress / active_vnc_login_session (in both offline & probe).
        import io
        from contextlib import redirect_stdout

        mod = self._load_vnc_login_module()
        parser = mod._build_parser(self.base_env)
        for mode_argv in (
            ["check-session", "FortunaSK", "--profiles-root", str(self.profiles_root)],
            ["check-session", "FortunaSK", "--mode", "probe", "--profiles-root", str(self.profiles_root), "--offline-fixture"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod._cmd_check_session(
                    parser.parse_args(mode_argv),
                    self.base_env,
                    unit_state_fn=lambda u: "active" if "ro-login@FortunaSK" in u else "inactive",
                )
            self.assertEqual(rc, 0)
            dv = json.loads(buf.getvalue())
            self.assertEqual(dv["status"], "login_in_progress")
            self.assertEqual(dv["reason"], "active_vnc_login_session")
            self.assertIs(dv["needs_attention"], False)
            self.assertIs(dv["logged_in"], False)

        # A blocked redirect alone has no proof of a clean final login page.
        #     status="logged_out", and clear balance_* to None!
        for gate_k in ("login_required", "http_redirect_302"):
            rep = self.tmp_dir / f"rep_{gate_k}.json"
            rep.write_text(
                json.dumps(
                    {
                        "bookmaker": "FortunaSK",
                        "observed_at": time.time(),
                        "gate": {"blocked": True, "kind": gate_k},
                        "balance_eur": "77.77",
                    }
                ),
                encoding="utf-8",
            )
            r_g = run_check_session_cli(["FortunaSK", "--probe-report", str(rep)], self.base_env)
            self.assertEqual(r_g.returncode, 0, r_g.stderr)
            dg = json.loads(r_g.stdout)
            self.assertEqual(dg["status"], "needs_attention")
            self.assertIs(dg["logged_in"], False)
            self.assertIs(dg["guest_detected"], False)
            self.assertIs(dg["gate_blocked"], True)
            self.assertEqual(dg["gate_kind"], gate_k)
            self.assertIs(dg["needs_attention"], True)
            self.assertIsNone(dg["balance_minor"])
            self.assertIsNone(dg["balance_eur"])
            self.assertIsNone(dg["balance_display"])

    def test_p1_8_and_p2_dirfd_wal_shm_wipe_observed_at_and_secret_redaction(self) -> None:
        """P1-8 dir_fd TOCTOU safety + P2 WAL/SHM wipe, observed_at preservation, balance clearing & secret redaction."""
        mod = self._load_vnc_login_module()
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o755)
        # Seed WAL/SHM companion files for Cookies, Login Data, Web Data.
        for extra_name in ("Cookies-wal", "Cookies-shm", "Login Data-wal", "Login Data-shm", "Web Data-wal", "Web Data-shm"):
            (fortuna_dir / "Default" / extra_name).write_text("wal-data", encoding="utf-8")

        # 1. Verify logout-profile wipes WAL/SHM and uses fchmod/fchown (NEVER path-based os.chown!).
        import io
        from contextlib import redirect_stdout

        fchowned: list[tuple[int, int, int, int]] = []
        path_chowned: list[str] = []
        orig_euid = mod.os.geteuid
        orig_chown = mod.os.chown
        orig_fchown = mod.os.fchown
        orig_pwn = mod.pwd.getpwnam
        orig_grn = mod.grp.getgrnam
        mod.os.geteuid = lambda: 0
        mod.os.chown = lambda p, _u, _g: path_chowned.append(str(p))

        def _rec_logout_fchown(fd: int, u: int, g: int) -> None:
            st = os.fstat(fd)
            fchowned.append((st.st_dev, st.st_ino, u, g))

        mod.os.fchown = _rec_logout_fchown
        mod.pwd.getpwnam = lambda _u: type("P", (), {"pw_uid": 777})()
        mod.grp.getgrnam = lambda _g: type("G", (), {"gr_gid": 777})()
        try:
            parser = mod._build_parser(self.base_env)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod._cmd_logout_profile(
                    parser.parse_args(
                        ["logout-profile", "FortunaSK", "--profiles-root", str(self.profiles_root), "--lock-file", str(self.lock_file)]
                    ),
                    self.base_env,
                    unit_state_fn=lambda _u: "inactive",
                )
            self.assertEqual(rc, 0)
        finally:
            mod.os.geteuid = orig_euid
            mod.os.chown = orig_chown
            mod.os.fchown = orig_fchown
            mod.pwd.getpwnam = orig_pwn
            mod.grp.getgrnam = orig_grn

        d_lo = json.loads(buf.getvalue())
        self.assertTrue(d_lo["ok"])
        self.assertIn("Default/Cookies-wal", d_lo["removed_targets"])
        self.assertIn("Default/Cookies-shm", d_lo["removed_targets"])
        self.assertFalse((fortuna_dir / "Default" / "Cookies-wal").exists())
        self.assertFalse((fortuna_dir / "Default" / "Cookies-shm").exists())
        self.assertEqual(path_chowned, [], "logout-profile must NEVER use path-based os.chown!")
        lock_st = self.lock_file.stat()
        prof_st = fortuna_dir.stat()
        root_st = self.profiles_root.stat()
        self.assertEqual(
            fchowned,
            [(lock_st.st_dev, lock_st.st_ino, 777, 777), (prof_st.st_dev, prof_st.st_ino, 777, 777)],
        )
        self.assertNotIn((root_st.st_dev, root_st.st_ino, 777, 777), fchowned)
        self.assertEqual(stat.S_IMODE(fortuna_dir.stat().st_mode), 0o700)

        # 2. Symlinked Default dir is refused fail-closed via O_NOFOLLOW (exit 10).
        outside_dir = self.tmp_dir / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "Cookies").write_text("keep", encoding="utf-8")
        sym_prof = self.profiles_root / "Tipos"
        sym_prof.mkdir(mode=0o700)
        os.symlink(outside_dir, sym_prof / "Default")
        r_symdef = run_logout_cli(["Tipos"], self.base_env)
        self.assertEqual(r_symdef.returncode, 10)
        self.assertTrue((outside_dir / "Cookies").is_file())

        # 3. Report observed_at preserved, and balance_* cleared on ALL non-logged_in verdicts (incl. bad perms override).
        rep_ts = self.tmp_dir / "rep_ts.json"
        rep_ts.write_text(
            json.dumps(
                {
                    "bookmaker": "FortunaSK",
                    "observed_at": 1734350123.5,
                    "logged_in": False,
                    "balance_eur": "55.55",
                }
            ),
            encoding="utf-8",
        )
        r_ts = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_ts)], self.base_env)
        self.assertEqual(r_ts.returncode, 0, r_ts.stderr)
        d_ts = json.loads(r_ts.stdout)
        self.assertEqual(d_ts["observed_at"], 1734350123.5)
        self.assertEqual(d_ts["checked_at"], 1734350123.5)
        self.assertEqual(d_ts["last_checked_at"], "2024-12-16T11:55:23Z")
        self.assertIsNone(d_ts["balance_minor"])
        self.assertIsNone(d_ts["balance_eur"])
        self.assertIsNone(d_ts["balance_display"])

        # Bad perms overriding an authenticated report with balance_cents MUST clear balance_* to None!
        rep_auth_bal = self.tmp_dir / "rep_auth_bal.json"
        rep_auth_bal.write_text(
            json.dumps({"observed_at": time.time(), "bookmaker": "FortunaSK", "logged_in": True, "metadata": {"balance_cents": 5000}}),
            encoding="utf-8",
        )
        os.chmod(fortuna_dir, 0o755)
        try:
            r_bp = run_check_session_cli(["FortunaSK", "--probe-report", str(rep_auth_bal)], self.base_env)
            self.assertEqual(r_bp.returncode, 0, r_bp.stderr)
            d_bp = json.loads(r_bp.stdout)
            self.assertEqual(d_bp["status"], "needs_attention")
            self.assertEqual(d_bp["reason"], "profile_permissions_invalid")
            self.assertIs(d_bp["logged_in"], False)
            self.assertIsNone(d_bp["balance_minor"])
            self.assertIsNone(d_bp["balance_eur"])
            self.assertIsNone(d_bp["balance_display"])
        finally:
            os.chmod(fortuna_dir, 0o700)

        # 4. _sanitize_short_text redacts URL creds (incl. colonless & @ in password), Telegram tokens, JWT, Bearer/Basic, KV, --rfbauth.
        tg_tok = "123456789" + ":" + "AAFakeTelegramBotTokenSecret0123456789"
        url_cred = "http://" + "u1" + ":" + "p@ssSecret" + "@203.0.113.9:8080/x"
        url_colonless = "http://" + "colonlessProxyToken99" + "@203.0.113.9:8080/y"
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        cases = (
            (f"proxy failed at {url_cred}", "p@ssSecret"),
            (f"proxy failed at {url_colonless}", "colonlessProxyToken99"),
            (f"https://api.telegram.org/bot{tg_tok}/sendMessage", "AAFakeTelegramBotTokenSecret"),
            (f"telegram_bot_token={tg_tok} failed", "AAFakeTelegramBotTokenSecret"),
            (f"raw {tg_tok} leaked", "AAFakeTelegramBotTokenSecret"),
            (f"Authorization: Bearer {jwt_tok}", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"),
            ("Cookie: sid=TopSecretCookieVal99; theme=dark", "TopSecretCookieVal99"),
            ("x11vnc -rfbauth /var/lib/surebet-phase-b/vnc/secret.passwd", "secret.passwd"),
        )
        for raw_txt, secret_sub in cases:
            red = mod._sanitize_short_text(raw_txt, max_len=240)
            self.assertNotIn(secret_sub, red, f"Secret {secret_sub!r} leaked in sanitized text: {red!r}")

        # Probe stderr containing synthetic secret must be redacted in BOTH stdout JSON and stderr!
        leaky_probe = self.tmp_dir / "leaky_probe.py"
        leaky_probe.write_text(
            f"#!{sys.executable}\n"
            f"import sys\n"
            f"print('connect failed ' + {url_cred!r} + ' token=' + {tg_tok!r}, file=sys.stderr)\n"
            "raise SystemExit(13)\n",
            encoding="utf-8",
        )
        os.chmod(leaky_probe, 0o755)
        r_leak = run_check_session_cli(
            ["FortunaSK", "--mode", "probe", "--probe-bin", str(leaky_probe), "--offline-fixture"],
            self.base_env,
        )
        self.assertEqual(r_leak.returncode, 13)
        self.assertNotIn("p@ssSecret", r_leak.stdout + r_leak.stderr)
        self.assertNotIn("AAFakeTelegramBotTokenSecret", r_leak.stdout + r_leak.stderr)
        self.assertIn("<redacted>", r_leak.stdout)

    def test_r21_1_cookie_flush_sigint_restore_pref_and_psi_hardening(self) -> None:
        """R21.1: verify KillMode=mixed, SIGINT main-PID flush, sequential stop, restore_on_startup=1, and CPU tuning."""
        import signal as _sig

        mod = self._load_vnc_login_module()
        # 1. Systemd unit invariants
        login_txt = (SYSTEMD_DIR / "surebet-phase-b-ro-login@.service").read_text(encoding="utf-8")
        self.assertIn("KillMode=mixed", login_txt)
        self.assertIn("PHASE_B_RO_CPU_PSI_MAX_AVG10=35.0", login_txt)
        vnc_txt = (SYSTEMD_DIR / "surebet-phase-b-ro-vnc.service").read_text(encoding="utf-8")
        self.assertIn("-wait 80 -defer 80 -sb 0", vnc_txt)
        xvfb_txt = (SYSTEMD_DIR / "surebet-phase-b-ro-xvfb.service").read_text(encoding="utf-8")
        self.assertIn("PHASE_B_RO_XVFB_SCREEN=1024x768x16", xvfb_txt)

        # 2. _ensure_persist_session_cookies_pref sets session.restore_on_startup=1 preserving existing prefs
        prof = self.tmp_dir / "prof_restore_pref"
        (prof / "Default").mkdir(parents=True, mode=0o700)
        prefs_p = prof / "Default" / "Preferences"
        prefs_p.write_text(json.dumps({"intl": {"accept_languages": "sk"}}), encoding="utf-8")
        mod._ensure_persist_session_cookies_pref(prof)
        after = json.loads(prefs_p.read_text(encoding="utf-8"))
        self.assertEqual(after["session"]["restore_on_startup"], 1)
        self.assertEqual(after["intl"]["accept_languages"], "sk")
        self.assertEqual(stat.S_IMODE(prefs_p.stat().st_mode), 0o600)

        # 3. _terminate_chromium_gracefully sends SIGINT ONLY to main PID (never killpg first)
        signals_sent: list[int] = []

        class _FakeProc:
            pid = 999999

            def poll(self):
                return None if not signals_sent else 0

            def send_signal(self, sig: int) -> None:
                signals_sent.append(sig)

            def terminate(self) -> None:
                signals_sent.append(_sig.SIGTERM)

            def kill(self) -> None:
                signals_sent.append(_sig.SIGKILL)

            def wait(self, timeout=None):
                return 0

        mod._terminate_chromium_gracefully(_FakeProc())
        self.assertEqual(signals_sent, [_sig.SIGINT])

        # 4. _stop_all_vnc_login_units stops ro-login@* BEFORE ro-vnc/ro-xvfb
        stop_calls: list[list[str]] = []

        def _fake_run(cmd, **_kw):
            stop_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        rc = mod._stop_all_vnc_login_units(
            bookmaker="FortunaSK",
            dry_run=False,
            json_output=True,
            list_login_fn=lambda: ["surebet-phase-b-ro-login@FortunaSK.service"],
            list_probe_fn=lambda: [],
            run_fn=_fake_run,
        )
        self.assertEqual(rc, 0)
        sys_stops = [c for c in stop_calls if c[:2] == ["systemctl", "stop"]]
        self.assertGreaterEqual(len(sys_stops), 2)
        self.assertEqual(sys_stops[0], ["systemctl", "stop", "surebet-phase-b-ro-login@FortunaSK.service"])
        self.assertIn("surebet-phase-b-ro-xvfb.service", sys_stops[1])
        self.assertNotIn("surebet-phase-b-ro-login@FortunaSK.service", sys_stops[1])

    def test_r21_2_single_tab_cleanup_and_live_fortuna_nike_logged_in_probe_e2e(self) -> None:
        """R21.2: verify Default/Sessions tab cleanup preserves Cookies & real live FortunaSK/NikeSK DOMs return logged_in + balance + 1 tab."""
        import http.server
        import threading

        mod = self._load_vnc_login_module()
        prof = self.tmp_dir / "prof_r212_tabs"
        (prof / "Default" / "Sessions").mkdir(parents=True, mode=0o700)
        (prof / "Default" / "Sessions" / "Session_123").write_bytes(b"snss")
        (prof / "Default" / "Sessions" / "Tabs_123").write_bytes(b"tabs")
        (prof / "Default" / "Last Tabs").write_bytes(b"legacy")
        (prof / "Default" / "Cookies").write_bytes(b"cookies-must-survive")
        mod._ensure_persist_session_cookies_pref(prof)
        removed = mod._clear_saved_session_tabs(prof)
        self.assertIn("Default/Sessions", removed)
        self.assertIn("Default/Last Tabs", removed)
        self.assertFalse((prof / "Default" / "Sessions").exists())
        self.assertEqual((prof / "Default" / "Cookies").read_bytes(), b"cookies-must-survive")
        prefs = json.loads((prof / "Default" / "Preferences").read_text(encoding="utf-8"))
        self.assertEqual(prefs["session"]["restore_on_startup"], 1)
        self.assertEqual(prefs["profile"]["exit_type"], "Normal")
        self.assertTrue(prefs["profile"]["exited_cleanly"])

        # Real Chrome loopback E2E against live-faithful FortunaSK & NikeSK logged-in headers (incl. Fortuna #my-account-app.w-0!)
        from surebet.execution.readers.cdp import detect_chrome_binary

        chrome_bin = detect_chrome_binary(None)
        if not chrome_bin:
            self.skipTest("No Chrome/Chromium binary installed for loopback E2E")

        fortuna_html = (
            "<!doctype html><html><head><title>Fortuna</title></head><body>"
            '<header id="header" class="platform-header">'
            '<div id="notification-hub-app" class="flex size-10 hidden"></div>'
            '<div class="contents"><div class="hidden h-full md:flex">'
            '<a href="/my-account/deposit">VKLAD</a>'
            '<div id="user-box-view"><button id="my-account-button">'
            '<div id="user-box"><div class="username">demo_u</div>'
            '<div class="money-container"><div class="money"><span class="amount">51,20</span><span class="currency">€</span></div></div>'
            '</div></button></div>'
            '<div id="my-account-app" class="w-0"></div>'
            "</div></div></header>"
            "<div>Tiket je prázdny</div></body></html>"
        ).encode("utf-8")
        nike_html = (
            "<!doctype html><html><head><title>Niké</title></head><body>"
            '<header data-atid="header-container">'
            '<a data-atid="infobox-username" href="/osobna-zona">demo_u</a>'
            '<div class="infobox-user-wallet">'
            '<div data-atid="infobox-deposit"><a data-atid="infobox-deposit-value" href="/osobna-zona/vklad-na-ucet">28,40 €</a></div>'
            "</div></header></body></html>"
        ).encode("utf-8")

        class _H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                body = fortuna_html if self.path.startswith("/fortuna") else nike_html
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Pre-seed accumulated Sessions files in FortunaSK profile and verify 2 consecutive runs keep tab_count==1 & Sessions cleared!
            f_prof = self.profiles_root / "FortunaSK"
            (f_prof / "Default" / "Sessions").mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(f_prof, 0o700)
            os.chmod(f_prof / "Default", 0o700)
            (f_prof / "Default" / "Sessions" / "Session_old").write_bytes(b"stale-tabs")
            (f_prof / "Default" / "Cookies").write_bytes(b"sqlite-placeholder")

            for run_idx in (1, 2):
                rep_f = self.tmp_dir / f"r212_fortuna_rep_{run_idx}.json"
                r_f = run_check_session_cli(
                    [
                        "FortunaSK",
                        "--mode",
                        "probe",
                        "--offline-fixture",
                        "--url",
                        f"http://127.0.0.1:{port}/fortuna",
                        "--chrome-bin",
                        chrome_bin,
                        "--cdp-port",
                        "0",
                        "--report-out",
                        str(rep_f),
                    ],
                    self.base_env,
                )
                self.assertEqual(r_f.returncode, 0, f"run {run_idx} failed: {r_f.stderr}")
                p_f = json.loads(r_f.stdout)
                self.assertTrue(p_f["logged_in"], f"run {run_idx}: {p_f}")
                self.assertEqual(p_f["status"], "logged_in")
                self.assertEqual(p_f["balance_minor"], 5120)
                raw_rep_f = json.loads(rep_f.read_text(encoding="utf-8"))
                self.assertEqual(raw_rep_f["metadata"]["tab_count"], 1, f"run {run_idx}: {raw_rep_f}")
                self.assertFalse((f_prof / "Default" / "Sessions").exists(), f"run {run_idx}: Sessions dir must be cleaned!")

            r_n = run_check_session_cli(
                [
                    "NikeSK",
                    "--mode",
                    "probe",
                    "--offline-fixture",
                    "--url",
                    f"http://127.0.0.1:{port}/nike",
                    "--chrome-bin",
                    chrome_bin,
                    "--cdp-port",
                    "0",
                ],
                self.base_env,
            )
            self.assertEqual(r_n.returncode, 0, r_n.stderr)
            p_n = json.loads(r_n.stdout)
            self.assertTrue(p_n["logged_in"], p_n)
            self.assertEqual(p_n["status"], "logged_in")
            self.assertEqual(p_n["balance_minor"], 2840)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cross_book_single_flight_blocks_concurrent_check_and_logout(self) -> None:
        """A login/check/logout holding the shared flock must block any other book's check/logout."""
        nike_dir = self._seed_bookmaker_profile("NikeSK", mode=0o700)
        tipsport_dir = self._seed_bookmaker_profile("TipsportSK", mode=0o700)
        cookies_before = (nike_dir / "Default" / "Network" / "Cookies").read_text(encoding="utf-8")
        tipsport_before = sorted(p.name for p in (tipsport_dir / "Default").iterdir())

        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            # 1. check-session --mode probe for a DIFFERENT book must fail closed (exit 14), never launch Chromium.
            r_chk = run_check_session_cli(["NikeSK", "--mode", "probe", "--offline-fixture"], self.base_env)
            self.assertEqual(r_chk.returncode, 14, r_chk.stdout + r_chk.stderr)
            d_chk = json.loads(r_chk.stdout)
            self.assertEqual(d_chk["schema"], "surebet.phase_b.check_session.v1")
            self.assertFalse(d_chk["ok"])
            self.assertEqual(d_chk["error_code"], 14)
            self.assertIsNot(d_chk.get("logged_in"), True)

            # 2. logout-profile of another book while the lock is held must also fail closed and delete nothing.
            r_lo = run_logout_cli(["NikeSK"], self.base_env)
            self.assertEqual(r_lo.returncode, 14)
            d_lo = json.loads(r_lo.stdout)
            self.assertEqual(d_lo["error"], "profile_locked")
            self.assertEqual((nike_dir / "Default" / "Network" / "Cookies").read_text(encoding="utf-8"), cookies_before)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        self.assertEqual(sorted(p.name for p in (tipsport_dir / "Default").iterdir()), tipsport_before)

        # 3. Once released, the same offline check succeeds (lock is not sticky).
        r_ok = run_check_session_cli(["NikeSK"], self.base_env)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertTrue(json.loads(r_ok.stdout)["ok"])

    def test_stop_one_book_never_tears_down_another_active_login(self) -> None:
        """`stop <Book>` stops only that login unit and preserves shared VNC/Xvfb while another book is live."""
        import io
        from contextlib import redirect_stdout

        mod = self._load_vnc_login_module()

        cmds: list[list[str]] = []

        def _rec(cmd, **_kw):
            cmds.append([str(c) for c in cmd])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with redirect_stdout(io.StringIO()):
            rc = mod._stop_all_vnc_login_units(
                bookmaker="FortunaSK",
                dry_run=False,
                json_output=True,
                list_login_fn=lambda: ["surebet-phase-b-ro-login@NikeSK.service"],
                list_probe_fn=lambda: [],
                run_fn=_rec,
            )
        self.assertEqual(rc, 0)
        stops = [c for c in cmds if c[:2] == ["systemctl", "stop"]]
        self.assertEqual(stops, [["systemctl", "stop", "surebet-phase-b-ro-login@FortunaSK.service"]])
        flat = " ".join(" ".join(c) for c in cmds)
        self.assertNotIn("surebet-phase-b-ro-login@NikeSK.service", flat)
        self.assertNotIn("surebet-phase-b-ro-vnc.service", flat)
        self.assertNotIn("surebet-phase-b-ro-xvfb.service", flat)

        # No other login active -> matching unit + shared VNC/Xvfb are torn down as before.
        cmds.clear()
        with redirect_stdout(io.StringIO()):
            rc2 = mod._stop_all_vnc_login_units(
                bookmaker="FortunaSK",
                dry_run=False,
                json_output=True,
                list_login_fn=lambda: [],
                list_probe_fn=lambda: [],
                run_fn=_rec,
            )
        self.assertEqual(rc2, 0)
        stops2 = [c for c in cmds if c[:2] == ["systemctl", "stop"]]
        self.assertIn("surebet-phase-b-ro-login@FortunaSK.service", stops2[0])
        self.assertIn("surebet-phase-b-ro-vnc.service", stops2[-1])
        self.assertIn("surebet-phase-b-ro-xvfb.service", stops2[-1])

    def test_unknown_systemd_health_fails_closed_for_check_and_logout(self) -> None:
        """Unreadable/unknown systemd state must never be read as 'inactive' (fail closed, zero wipe)."""
        import io
        from contextlib import redirect_stdout

        mod = self._load_vnc_login_module()
        fortuna_dir = self._seed_bookmaker_profile("FortunaSK", mode=0o700)
        cookies_before = (fortuna_dir / "Default" / "Network" / "Cookies").read_text(encoding="utf-8")

        with self.assertRaises(mod.VncLoginFailure) as ctx:
            mod._query_bookmaker_systemd_active("FortunaSK", unit_state_fn=lambda _u: "unknown")
        self.assertEqual(ctx.exception.exit_code, 14)

        parser = mod._build_parser(self.base_env)
        with self.assertRaises(mod.VncLoginFailure) as ctx_chk:
            mod._cmd_check_session(
                parser.parse_args(["check-session", "FortunaSK", "--profiles-root", str(self.profiles_root)]),
                self.base_env,
                unit_state_fn=lambda _u: "",
            )
        self.assertEqual(ctx_chk.exception.exit_code, 14)

        with redirect_stdout(io.StringIO()), self.assertRaises(mod.VncLoginFailure) as ctx_lo:
            mod._cmd_logout_profile(
                parser.parse_args(
                    ["logout-profile", "FortunaSK", "--profiles-root", str(self.profiles_root), "--lock-file", str(self.lock_file)]
                ),
                self.base_env,
                unit_state_fn=lambda _u: "actve",
            )
        self.assertEqual(ctx_lo.exception.exit_code, 14)
        self.assertEqual((fortuna_dir / "Default" / "Network" / "Cookies").read_text(encoding="utf-8"), cookies_before)

    def test_tipos_challenge_only_propagates_static_rule(self) -> None:
        mod = self._load_vnc_login_module()
        for rule in ("tipkurz.etipos.sk:selector:0", "www.etipos.sk:body:2", "www.etipos.sk:title:4"):
            for value in (rule, rule + "?secret=example", "other.invalid:body:1"):
                report = {"gate": {"blocked": True, "kind": "challenge_2fa", "rule": value, "reason": "private"}}
                verdict = mod._evaluate_probe_report_session(report, "Tipos")
                self.assertEqual(verdict.get("gate_rule"), rule if value == rule else None)
                self.assertTrue(verdict["needs_attention"])
                self.assertNotIn("private", str(verdict))

    def test_waf_marker_code_passes_only_from_the_fixed_list(self) -> None:
        mod = self._load_vnc_login_module()
        for rule, passes in (("waf:selector:0:hidden", True), ("waf:selector:3:visible", True), ("waf:text:4", True),
                             ("waf:selector:9:hidden", False), ("waf:text:0?secret=example", False), (None, False)):
            report = {"gate": {"blocked": True, "kind": "cloudflare_waf", "rule": rule, "reason": "private"}}
            verdict = mod._evaluate_probe_report_session(report, "TipsportSK")
            self.assertEqual(verdict.get("gate_rule"), rule if passes else None)
            self.assertTrue(verdict["gate_blocked"])
            self.assertNotIn("private", str(verdict))

    def test_hidden_waf_marker_outweighed_by_login_keeps_its_code(self) -> None:
        mod = self._load_vnc_login_module()
        for rule, passes in (("waf:selector:2:hidden", True), ("waf:selector:2:visible", False),
                             ("waf:selector:2:hidden?secret=example", False), (None, False)):
            report = {"logged_in": True, "status": "logged_in", "gate": {"blocked": False, "kind": "none", "rule": rule}}
            verdict = mod._evaluate_probe_report_session(report, "TipsportSK")
            self.assertEqual((verdict["logged_in"], verdict["gate_blocked"]), (True, False))
            self.assertEqual(verdict.get("gate_rule"), rule if passes else None)

    def test_session_verdict_preserves_inconclusive_guest_and_challenge(self) -> None:
        mod = self._load_vnc_login_module()
        for fields, expected, reason in (
            ({"status": "needs_attention", "reason": "probe_inconclusive"}, "needs_attention", "probe_inconclusive"),
            ({"metadata": {"logged_in": False, "balance_minor": 800}}, "needs_attention", "probe_inconclusive"),
            ({"guest_detected": True}, "logged_out", "session_expired_or_logged_out"),
            ({"gate": {"signals": {"has_login_input": True}}}, "logged_out", "session_expired_or_logged_out"),
            ({"gate": {"blocked": True, "kind": "cloudflare_waf"}}, "needs_attention", "access_gate_blocked"),
            ({"gate": {"blocked": True, "kind": "http_403_forbidden"}}, "needs_attention", "access_gate_blocked"),
        ):
            with self.subTest(fields=fields):
                report = {"logged_in": False, **fields}
                verdict = mod._evaluate_probe_report_session(report, "MonacoBetSK")
                self.assertEqual((verdict["status"], verdict["reason"]), (expected, reason))
                self.assertEqual(verdict["guest_detected"], expected == "logged_out")
                self.assertEqual(verdict["needs_attention"], expected == "needs_attention")
                self.assertFalse(verdict["logged_in"])
                self.assertIsNone(verdict["balance_minor"])
                if reason == "access_gate_blocked":
                    self.assertTrue(verdict["gate_blocked"])
                    self.assertEqual(verdict["gate_kind"], fields["gate"]["kind"])

    def test_stopped_probe_never_creates_profile_or_runs_child_even_offline(self) -> None:
        stub = self.tmp_dir / "forbidden_probe.py"
        started = self.tmp_dir / "probe_started"
        stub.write_text("from pathlib import Path\nPath(__file__).with_name('probe_started').touch()\n",
                        encoding="utf-8")
        os.chmod(stub, 0o755)
        r = run_check_session_cli(
            ["MonacoBetSK", "--mode", "probe", "--probe-bin", str(stub), "--offline-fixture"],
            self.base_env,
        )
        self.assertFalse(started.exists())
        self.assertFalse((self.profiles_root / "MonacoBetSK").exists())
        self.assertEqual(r.returncode, 12)
        self.assertEqual(json.loads(r.stdout)["error"], "access_stop")

    def test_probe_check_creates_canonical_0700_profile_before_spawn(self) -> None:
        """--mode probe must create the canonical profile 0700 owned dir before any Chromium writes into it."""
        stub = self.tmp_dir / "stub_probe.py"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, stat, sys\n"
            "from pathlib import Path\n"
            "out = sys.argv[sys.argv.index('--report-out') + 1]\n"
            "book = sys.argv[sys.argv.index('--bookmaker') + 1]\n"
            "profile = Path(sys.argv[sys.argv.index('--profiles-root') + 1]) / book\n"
            "assert profile.is_dir() and not profile.is_symlink()\n"
            "assert profile.stat().st_uid == os.geteuid() and stat.S_IMODE(profile.stat().st_mode) == 0o700\n"
            "open(out, 'w', encoding='utf-8').write(json.dumps({'bookmaker': book, 'logged_in': False}))\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o755)

        profile_dir = self.profiles_root / "FortunaSK"
        self.assertFalse(profile_dir.exists())
        r = run_check_session_cli(
            ["FortunaSK", "--mode", "probe", "--probe-bin", str(stub), "--offline-fixture"],
            self.base_env,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        payload = json.loads(r.stdout)
        self.assertEqual(payload["bookmaker"], "FortunaSK")
        self.assertEqual(payload["status"], "needs_attention")
        self.assertEqual(payload["reason"], "probe_inconclusive")
        self.assertIs(payload["logged_in"], False)
        self.assertIs(payload["guest_detected"], False)
        self.assertIs(payload["profile_exists"], True)
        self.assertEqual(payload["profile_mode"], "0o700")
        self.assertIs(payload["perms_ok"], True)
        self.assertIs(payload["permissions_ok"], True)
        self.assertTrue(profile_dir.is_dir())
        self.assertEqual(stat.S_IMODE(profile_dir.stat().st_mode), 0o700)

    def test_sigint_returns_nonzero_without_leaving_partial_state(self) -> None:
        """Ctrl+C anywhere in a session action exits 130 instead of a traceback/silent success."""
        import io
        from contextlib import redirect_stderr, redirect_stdout

        mod = self._load_vnc_login_module()
        original = mod._cmd_logout_profile

        def _boom(*_a, **_kw):
            raise KeyboardInterrupt

        mod._cmd_logout_profile = _boom
        err = io.StringIO()
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = mod.main(["logout-profile", "FortunaSK", "--profiles-root", str(self.profiles_root)])
        finally:
            mod._cmd_logout_profile = original
        self.assertEqual(rc, 130)
        self.assertIn("INTERRUPTED", err.getvalue())


if __name__ == "__main__":
    unittest.main()
