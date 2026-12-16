"""Offline static audit, AST safety & behavioral test suite for deploy/phase-b/readonly-pilot/.

Pure Python stdlib (Python 3.11-3.15). Performs ZERO SSH, ZERO external network I/O,
ZERO privileged commands, and NEVER mutates host files.
"""
from __future__ import annotations

import ast
import fcntl
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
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

        # Verify executable Python CLI too.
        probe_mode = stat.S_IMODE(PROBE_CLI.stat().st_mode)
        self.assertTrue(probe_mode & 0o111, f"phaseb-ro-probe not executable ({oct(probe_mode)})")
        probe_first = PROBE_CLI.read_text(encoding="utf-8").splitlines()[0]
        self.assertIn("python3", probe_first)

    def test_probe_cli_passes_zero_click_ast_and_string_safety_audit(self) -> None:
        src = PROBE_CLI.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(PROBE_CLI))
        violations: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in FORBIDDEN_AST_CALL_ATTRS:
                    violations.append(f"line {node.lineno}: forbidden attribute call .{node.func.attr}()")
        self.assertEqual(violations, [], f"AST safety violations in phaseb-ro-probe: {violations}")

        forbidden_strings = (
            ".click(",
            ".submit(",
            ".requestSubmit(",
            "dispatchEvent(",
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
        for token in forbidden_strings:
            self.assertNotIn(token, src, f"Forbidden string {token!r} found in phaseb-ro-probe")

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
            "ssh -N -L 5999:127.0.0.1:5999 proxmox2",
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

        # Verify writable HOME/XDG_* under /var/lib/surebet-phase-b/tmp and single-flight lock path/dir.
        all_envs = set(svc.get("Environment", []))
        self.assertIn("HOME=/var/lib/surebet-phase-b/tmp", all_envs)
        self.assertIn("XDG_CONFIG_HOME=/var/lib/surebet-phase-b/tmp/.config", all_envs)
        self.assertIn("XDG_CACHE_HOME=/var/lib/surebet-phase-b/tmp/.cache", all_envs)
        self.assertIn("PHASE_B_RO_LOCK_FILE=/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock", all_envs)
        rw_paths = " ".join(svc.get("ReadWritePaths", []))
        self.assertIn("/var/lib/surebet-phase-b/tmp", rw_paths)
        self.assertIn("/var/lib/surebet-phase-b/locks", rw_paths)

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


if __name__ == "__main__":
    unittest.main()
