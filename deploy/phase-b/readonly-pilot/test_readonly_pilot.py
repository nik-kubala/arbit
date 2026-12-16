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
VNC_LOGIN_CLI = BIN_DIR / "vnc-login-profile"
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
        for py_cli in (PROBE_CLI, VNC_LOGIN_CLI):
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
        for py_cli in (PROBE_CLI, VNC_LOGIN_CLI):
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
            "MemoryMax=3G",
            "CPUQuota=100%",
            "8 GiB",
            "11 GiB",
            "127.0.0.1:5999",
            "ssh -L 5999:127.0.0.1:5999 proxmox2",
            "ssh -N -L 5999:127.0.0.1:5999 proxmox2",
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

    def test_slice_enforces_3g_ram_0_swap_and_100pct_cpu(self) -> None:
        unit, _ = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b.slice")
        self.assertIn("Slice", unit)
        sl = unit["Slice"]
        self.assertEqual(sl["MemoryHigh"], ["2560M"])
        self.assertEqual(sl["MemoryMax"], ["3G"])
        self.assertEqual(sl["MemorySwapMax"], ["0"])
        self.assertEqual(sl["CPUQuota"], ["100%"])
        self.assertEqual(sl["CPUWeight"], ["10"])
        self.assertEqual(sl["IOWeight"], ["10"])
        self.assertEqual(sl["TasksMax"], ["512"])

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

        exec_start = " ".join(svc.get("ExecStart", []))
        self.assertIn("/usr/bin/x11vnc", exec_start)
        self.assertIn("-listen 127.0.0.1", exec_start)
        self.assertIn("-localhost", exec_start)
        self.assertIn("-rfbport 5999", exec_start)
        self.assertIn("-rfbauth /var/lib/surebet-phase-b/vnc/phase-b-ro.passwd", exec_start)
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
        self.assertEqual(svc["CPUQuota"], ["100%"])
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
        self.assertEqual(svc["CPUQuota"], ["100%"])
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
        self.assertEqual(env["PHASE_B_RO_CPU_PSI_MAX_AVG10"], "25.0")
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
        self.assertIn("bin/vnc-login-profile", res.stdout)
        self.assertIn("/usr/local/bin/vnc-login-profile", res.stdout)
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
            psi_high = write_cpu_psi(d, 25.00, "psi_high")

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
                ["--check-only", "--meminfo", str(mem_ok), "--cpu-psi", str(psi_ok), "--max-cpu-psi-avg10", "30.0", "--skip-guard-check", "--skip-bin-check"],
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
        self.psi_at_cap = write_cpu_psi(self.tmp_dir, 25.00, "psi_25_00")
        self.psi_high = write_cpu_psi(self.tmp_dir, 28.40, "psi_28_40")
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

        # Attempting to weaken PHASE_B_RO_CPU_PSI_MAX_AVG10 above 25.0 (e.g. 30.0) -> FAIL CLOSED.
        r_weaken = run_probe(
            ["--bookmaker", "FortunaSK", "--proxy-config", str(self.proxy_file), "--dry-run-preflight"],
            dict(self.base_env, PHASE_B_RO_CPU_PSI_MAX_AVG10="30.0"),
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
                    "MonacoBetSK",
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
            "shot = args[args.index('--screenshot-out') + 1]\n"
            "pathlib.Path(rep).write_text('{\"ok\": true}\\n', encoding='utf-8')\n"
            "os.chmod(rep, 0o644)\n"
            "pathlib.Path(shot).write_bytes(b'PNGDATA')\n"
            "os.chmod(shot, 0o644)\n"
            f"pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{\n"
            "  'argv': args,\n"
            "  'PHASE_B_LIVE_EXECUTION': os.environ.get('PHASE_B_LIVE_EXECUTION'),\n"
            "  'PHASE_B_READONLY_ONLY': os.environ.get('PHASE_B_READONLY_ONLY'),\n"
            "  'SUREBET_PHASE_B_ALLOW_DIRECT': os.environ.get('SUREBET_PHASE_B_ALLOW_DIRECT'),\n"
            "  'PREFILL_PROXY_FAIL_CLOSED': os.environ.get('PREFILL_PROXY_FAIL_CLOSED'),\n"
            "}), encoding='utf-8')\n",
            encoding="utf-8",
        )

        report_out = self.tmp_dir / "delegated" / "monaco.json"
        shot_out = self.tmp_dir / "delegated" / "monaco.png"
        env = dict(self.base_env, PYTHONPATH=str(stub_root))
        r = run_probe(
            [
                "--bookmaker",
                "monacobet",
                "--proxy-config",
                str(self.proxy_file),
                "--allow-loopback-proxy-for-test",
                "--report-out",
                str(report_out),
                "--screenshot-out",
                str(shot_out),
                "--cdp-port",
                "9299",
                "--headed",
            ],
            env,
            cwd=stub_root,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        captured = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(captured["PHASE_B_LIVE_EXECUTION"], "0")
        self.assertEqual(captured["PHASE_B_READONLY_ONLY"], "1")
        self.assertEqual(captured["SUREBET_PHASE_B_ALLOW_DIRECT"], "0")
        self.assertEqual(captured["PREFILL_PROXY_FAIL_CLOSED"], "1")

        argv = captured["argv"]
        self.assertIn("--backend", argv)
        self.assertEqual(argv[argv.index("--backend") + 1], "cdp")
        self.assertEqual(argv[argv.index("--bookmaker") + 1], "MonacoBetSK")
        self.assertEqual(argv[argv.index("--url") + 1], "https://kurzy.monacobet.sk/kurzy")
        self.assertEqual(argv[argv.index("--cdp-port") + 1], "9299")
        self.assertEqual(argv[argv.index("--allowed-frame-origin") + 1], "https://ibet-monaco.dualsoft.bet")
        self.assertIn("--headed", argv)
        self.assertIn("--allow-loopback-proxy-for-test", argv)

        # Wrapper must tighten child outputs to 0600 even if child created 0644!
        self.assertEqual(stat.S_IMODE(report_out.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(shot_out.stat().st_mode), 0o600)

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
            self.assertEqual(payload["cpu_psi"]["max_avg10"], 25.0)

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
        self.psi_high = write_cpu_psi(self.tmp_dir, 25.0, "psi_high")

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
        self.assertIn("ssh -L 5999:127.0.0.1:5999 proxmox2", r_short.stdout)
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
            self.assertEqual(data["ssh_tunnel"], "ssh -L 5999:127.0.0.1:5999 proxmox2")
            self.assertNotIn(self.secret_pw, r.stdout + r.stderr)

        # stop & status dry-run.
        r_stop = run_vnc_login(["stop", "--dry-run"], self.base_env)
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertIn("surebet-phase-b-ro-login@*.service", r_stop.stdout)
        self.assertIn("surebet-phase-b-ro-vnc.service", r_stop.stdout)
        self.assertIn("surebet-phase-b-ro-xvfb.service", r_stop.stdout)

        r_st = run_vnc_login(["status", "--dry-run"], self.base_env)
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertIn("ssh -L 5999:127.0.0.1:5999 proxmox2", r_st.stdout)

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
            f"    pathlib.Path({str(stopped_marker)!r}).write_text('sigterm_flushed\\n', encoding='utf-8')\n"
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

        # 5. _stop_all_vnc_login_units preserves ro-xvfb when probe active, stops ro-xvfb when idle.
        stop_active_cmds: list[list[str]] = []
        mod._stop_all_vnc_login_units(
            bookmaker=None,
            vnc_port=5999,
            dry_run=False,
            list_login_fn=lambda: ["surebet-phase-b-ro-login@TipsportSK.service"],
            list_probe_fn=lambda: ["surebet-phase-b-ro-probe@FortunaSK.service"],
            run_fn=lambda cmd, **_kw: (stop_active_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")),
        )
        self.assertNotIn("surebet-phase-b-ro-xvfb.service", stop_active_cmds[0])
        self.assertIn("surebet-phase-b-ro-vnc.service", stop_active_cmds[0])

        stop_idle_cmds: list[list[str]] = []
        mod._stop_all_vnc_login_units(
            bookmaker=None,
            vnc_port=5999,
            dry_run=False,
            list_login_fn=lambda: ["surebet-phase-b-ro-login@TipsportSK.service"],
            list_probe_fn=lambda: [],
            run_fn=lambda cmd, **_kw: (stop_idle_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")),
        )
        self.assertIn("surebet-phase-b-ro-xvfb.service", stop_idle_cmds[0])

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

        # 2. Existing profile_dir.parent mode & ownership MUST NEVER be touched (even when running as root).
        existing_parent = self.tmp_dir / "existing_profiles_root"
        existing_parent.mkdir(mode=0o750)
        os.chmod(existing_parent, 0o750)
        leaf = existing_parent / "TipsportSK"

        chowned: list[str] = []
        orig_geteuid = mod.os.geteuid
        orig_chown = mod.os.chown
        orig_getpwnam = mod.pwd.getpwnam
        orig_getgrnam = mod.grp.getgrnam
        mod.os.geteuid = lambda: 0
        mod.os.chown = lambda p, _u, _g: chowned.append(str(p))
        mod.pwd.getpwnam = lambda _u: type("P", (), {"pw_uid": 999})()
        mod.grp.getgrnam = lambda _g: type("G", (), {"gr_gid": 999})()
        try:
            mod.ensure_profile_dir_0700(leaf, owner_user="surebet-exec", owner_group="surebet-exec")
        finally:
            mod.os.geteuid = orig_geteuid
            mod.os.chown = orig_chown
            mod.pwd.getpwnam = orig_getpwnam
            mod.grp.getgrnam = orig_getgrnam

        self.assertEqual(stat.S_IMODE(existing_parent.stat().st_mode), 0o750, "Existing parent permissions must NOT be modified!")
        self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o700, "Leaf profile dir must be 0700!")
        self.assertEqual(chowned, [str(leaf)], f"Only leaf profile dir may be chowned, got {chowned}")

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
        self.assertEqual(data["ssh_tunnel"], "ssh -L 5999:127.0.0.1:5999 proxmox2-envtest")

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


if __name__ == "__main__":
    unittest.main()
