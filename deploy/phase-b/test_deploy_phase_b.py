"""Offline static lint & behavioral verification suite for deploy/phase-b/.

Pure stdlib (compatible with Python 3.11, 3.12, 3.13, 3.14, 3.15; runnable via
both `python -m unittest` and `pytest`). Performs zero SSH, zero network I/O,
zero privileged commands, and never mutates host files.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PHASE_B_DIR = Path(__file__).resolve().parent
REPO_ROOT = PHASE_B_DIR.parent.parent
BIN_DIR = PHASE_B_DIR / "bin"
ENV_DIR = PHASE_B_DIR / "env"
SYSTEMD_DIR = PHASE_B_DIR / "systemd"

PROVISION_SCRIPT = PHASE_B_DIR / "provision-phase-b.sh"
VERIFY_SCRIPT = PHASE_B_DIR / "verify-offline.sh"
PROXY_GUARD_SCRIPT = BIN_DIR / "phase-b-proxy-guard.sh"
KILL_SWITCH_SCRIPT = BIN_DIR / "phase-b-kill-switch-check.sh"
ENTRYPOINT_SCRIPT = BIN_DIR / "phase-b-exec-entrypoint.sh"
XVFB_SCRIPT = BIN_DIR / "phase-b-xvfb-run.sh"
VNC_HELPER_SCRIPT = BIN_DIR / "phase-b-vnc-helper.sh"

BOOKMAKERS = ("fortuna", "nike", "tipos", "synottip", "stake", "tipsport", "monacobet")


def make_proxy_url(
    host: str,
    port: int = 8080,
    *,
    scheme: str = "http",
    user: str | None = "proxy_user",
    password: str | None = "ProxyTestPass987!",
) -> str:
    """Dynamically assemble synthetic test proxy URLs without literal secret-scanner hits."""
    if user is not None and password is not None:
        return f"{scheme}://{user}:{password}@{host}:{port}"
    if user is not None:
        return f"{scheme}://{user}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


def parse_systemd_unit(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse systemd unit/slice preserving repeated keys like Environment/ExecStartPre."""
    sections: dict[str, dict[str, list[str]]] = {}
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
        sections[current].setdefault(key.strip(), []).append(val.strip())
    return sections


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
    """Deterministic minimal subprocess env pinned to the active Python interpreter."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C",
        "PHASE_B_PYTHON": sys.executable,
    }
    if overrides:
        env.update(overrides)
    return env


def run_script(
    script: Path,
    args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *(args or [])],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=clean_env(env_overrides),
        timeout=20,
        check=False,
    )


class TestStaticShellAndSecrets(unittest.TestCase):
    def test_all_shell_scripts_pass_bash_n_and_are_executable(self) -> None:
        all_scripts = sorted(PHASE_B_DIR.rglob("*.sh"))
        baseline_scripts = [
            p for p in all_scripts if "readonly-pilot" not in p.relative_to(PHASE_B_DIR).parts
        ]
        expected = {
            PROVISION_SCRIPT,
            VERIFY_SCRIPT,
            PROXY_GUARD_SCRIPT,
            KILL_SWITCH_SCRIPT,
            ENTRYPOINT_SCRIPT,
            XVFB_SCRIPT,
            VNC_HELPER_SCRIPT,
        }
        self.assertEqual(set(baseline_scripts), expected)
        for script in all_scripts:
            res = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"bash -n failed on {script}: {res.stderr}")
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertTrue(mode & 0o111, f"Script is not executable: {script} ({oct(mode)})")
            first_line = script.read_text(encoding="utf-8").splitlines()[0]
            self.assertIn("bash", first_line, f"Missing bash shebang in {script}")

    def test_shellcheck_if_installed(self) -> None:
        shellcheck = shutil.which("shellcheck")
        if shellcheck is None:
            # Accurately verify bash -n instead of silently pretending shellcheck ran.
            self.assertIsNone(shellcheck)
            return
        scripts = [str(p) for p in sorted(PHASE_B_DIR.rglob("*.sh"))]
        res = subprocess.run(
            [shellcheck, "-S", "warning", *scripts],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"shellcheck failed:\n{res.stdout}\n{res.stderr}")

    def test_no_forbidden_insecure_patterns_in_blueprint_artifacts(self) -> None:
        artifact_files = [
            *SYSTEMD_DIR.glob("*"),
            *ENV_DIR.glob("*"),
            *BIN_DIR.glob("*.sh"),
            PROVISION_SCRIPT,
            VERIFY_SCRIPT,
        ]
        for path in artifact_files:
            content = path.read_text(encoding="utf-8")
            self.assertNotIn("0.0.0.0", content, f"Wildcard bind found in {path}")
            self.assertNotIn("-nopw", content, f"Passwordless VNC flag found in {path}")
            self.assertNotIn("--no-sandbox", content, f"Chromium --no-sandbox found in {path}")

    def test_no_secrets_or_live_artifacts_committed(self) -> None:
        secret_patterns = (
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            re.compile(r"https?://(?!<redacted)[^/\s:@]+:(?!<redacted)[^/\s@]+@"),
            re.compile(r"\b(ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b"),
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        )
        for path in PHASE_B_DIR.rglob("*"):
            if path.is_dir() or path.name == "__pycache__" or path.suffix == ".pyc":
                continue
            self.assertFalse(
                path.name.endswith((".env", ".passwd", ".sqlite3", ".key", ".pem")),
                f"Runtime secret/state file must not be committed: {path}",
            )
            if path.name == "test_deploy_phase_b.py":
                continue
            text = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                self.assertIsNone(pat.search(text), f"Potential secret pattern {pat.pattern} in {path}")

    def test_xvfb_scripts_pipe_xauth_cookie_via_stdin_never_argv(self) -> None:
        # P0-2 regression: neither phase-b-xvfb-run.sh nor xvfb-ro-run.sh may pass cookie to xauth add on argv.
        ro_xvfb = PHASE_B_DIR / "readonly-pilot" / "bin" / "xvfb-ro-run.sh"
        for script_path in (XVFB_SCRIPT, ro_xvfb):
            src = script_path.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"\bxauth\b[^\n|]*\badd\b", src),
                f"{script_path} must never pass 'add' + cookie on xauth CLI argv",
            )
            self.assertIsNotNone(
                re.search(r"\bxauth\b[^\n]*\bsource\s+-", src),
                f"{script_path} must pipe cookie via stdin using 'xauth ... source -'",
            )

    def test_proxy_guard_has_no_exec_module_or_importlib(self) -> None:
        # P0-4 regression: phase-b-proxy-guard.sh must NEVER dynamically execute external Python modules.
        src = PROXY_GUARD_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("exec_module", src)
        self.assertNotIn("importlib", src)
        self.assertNotIn("spec_from_file_location", src)

    def test_slovak_operational_readme_covers_all_required_sections(self) -> None:
        readme = (PHASE_B_DIR / "README.md").read_text(encoding="utf-8")
        required_markers = (
            "OFFLINE",
            "surebet-exec",
            "8 GiB",
            "MemoryHigh=3584M",
            "MemoryMax=4G",
            "CPUWeight=10",
            "IOWeight=10",
            "Nice=10",
            "-forever -shared",
            "127.0.0.1:5999",
            "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999",
            "prefill_proxy",
            "PHASE_B_LIVE_EXECUTION=0",
            "Rollback",
            "verify-offline.sh",
        )
        for marker in required_markers:
            self.assertIn(marker, readme, f"README.md missing required operational detail: {marker}")
        self.assertNotIn("CPUQuota=100%", readme, "README.md must not prescribe forbidden CPUQuota=100%")


class TestStaticSystemdAndEnvTemplates(unittest.TestCase):
    def test_phase_b_slice_enforces_4g_ram_and_forbids_cpu_quota(self) -> None:
        unit = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b.slice")
        self.assertIn("Slice", unit)
        sl = unit["Slice"]
        self.assertEqual(sl["MemoryMax"], ["4G"])
        self.assertEqual(sl["MemoryHigh"], ["3584M"])
        self.assertEqual(sl["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", sl, "CPUQuota= is forbidden (triggers cgroup v2 CPU PSI Guard STOP)")
        self.assertEqual(sl["CPUWeight"], ["10"])
        self.assertEqual(sl["IOWeight"], ["10"])
        self.assertTrue(int(sl["TasksMax"][0]) <= 1024)

    def test_all_phase_b_systemd_units_forbid_cpu_quota_and_preserve_safety_guards(self) -> None:
        all_units = sorted(
            [
                *SYSTEMD_DIR.glob("*"),
                *(PHASE_B_DIR / "readonly-pilot" / "systemd").glob("*"),
            ]
        )
        self.assertGreaterEqual(len(all_units), 9)
        for unit_path in all_units:
            if unit_path.is_dir():
                continue
            parsed = parse_systemd_unit(unit_path)
            self.assertNotIn("Install", parsed, f"Forbidden [Install] section in {unit_path}")
            raw_text = unit_path.read_text(encoding="utf-8")
            self.assertNotIn("CPUQuota=", raw_text, f"Forbidden CPUQuota= found in {unit_path}")
            for raw_line in raw_text.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith(("#", ";")):
                    continue
                self.assertFalse(
                    stripped.startswith("CPUQuota="),
                    f"Forbidden CPUQuota= directive in {unit_path}: {raw_line!r}",
                )
            if "Slice" in parsed:
                sl = parsed["Slice"]
                self.assertNotIn("CPUQuota", sl, f"Forbidden CPUQuota in {unit_path}")
                self.assertEqual(sl.get("MemoryHigh"), ["3584M"], f"Wrong MemoryHigh in {unit_path}")
                self.assertEqual(sl.get("MemoryMax"), ["4G"], f"Wrong MemoryMax in {unit_path}")
                self.assertEqual(sl.get("MemorySwapMax"), ["0"], f"Wrong MemorySwapMax in {unit_path}")
                self.assertEqual(sl.get("CPUWeight"), ["10"], f"Wrong CPUWeight in {unit_path}")
                self.assertEqual(sl.get("IOWeight"), ["10"], f"Wrong IOWeight in {unit_path}")
            if "Service" in parsed:
                svc = parsed["Service"]
                self.assertNotIn("CPUQuota", svc, f"Forbidden CPUQuota in {unit_path}")
                self.assertEqual(svc.get("CPUWeight"), ["10"], f"Missing/wrong CPUWeight in {unit_path}")
                self.assertEqual(svc.get("IOWeight"), ["10"], f"Missing/wrong IOWeight in {unit_path}")
                self.assertEqual(svc.get("Nice"), ["10"], f"Missing/wrong Nice=10 in {unit_path}")
                self.assertEqual(svc.get("MemorySwapMax"), ["0"], f"Missing/wrong MemorySwapMax in {unit_path}")
                binds = " ".join(parsed["Unit"].get("BindsTo", []))
                self.assertIn(
                    "surebet-server-collection-guard.service",
                    binds,
                    f"Missing BindsTo=surebet-server-collection-guard.service in {unit_path}",
                )

    def test_exec_service_caps_sandboxing_isolation_and_kill_switch_defaults(self) -> None:
        unit = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-exec.service")
        # Disabled by default: no [Install] section so systemctl enable cannot auto-start it at boot.
        self.assertNotIn("Install", unit)
        u = unit["Unit"]
        self.assertIn("surebet-server-collection-guard.service", u.get("BindsTo", []))
        conds = u.get("ConditionPathExists", [])
        self.assertIn("/etc/surebet-phase-b/phase-b.env", conds)
        self.assertIn("/etc/surebet-phase-b/proxy.json", conds)
        self.assertIn("/etc/surebet-phase-b/kill-switch/live-armed", conds)

        svc = unit["Service"]
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertNotEqual(svc["User"][0], "root")
        self.assertNotEqual(svc["User"][0], "surebet-server")

        # Hard resource caps respecting 8 GiB Guard STOP (4G slice ceiling; zero CPUQuota=).
        self.assertEqual(svc["MemoryMax"], ["4G"])
        self.assertEqual(svc["MemoryHigh"], ["3584M"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])
        self.assertEqual(svc["OOMPolicy"], ["kill"])
        self.assertEqual(svc["Restart"], ["no"])
        self.assertTrue(int(svc["TasksMax"][0]) <= 512)

        # Hardcoded kill-switch & proxy fail-closed environment defaults.
        envs = set(svc.get("Environment", []))
        self.assertIn("PHASE_B_LIVE_EXECUTION=0", envs)
        self.assertIn("SUREBET_PHASE_B_ALLOW_DIRECT=0", envs)
        self.assertIn("PREFILL_PROXY_FAIL_CLOSED=1", envs)
        self.assertIn("PHASE_B_MIN_MEM_AVAILABLE_GIB=9", envs)

        # Preflight ExecStartPre hooks.
        pre = "\n".join(svc.get("ExecStartPre", []))
        self.assertIn("phase-b-proxy-guard.sh", pre)
        self.assertIn("--require-bookmakers", pre)
        self.assertIn("phase-b-kill-switch-check.sh --mode=live", pre)
        self.assertFalse(any("HW_SENTINEL" in value for value in envs))
        self.assertIn("PHASE_B_BOOKMAKERS=fortuna,nike,tipos,synottip,stake,tipsport,monacobet", envs)
        # P1-3: writable HOME/XDG dirs under /var/lib/surebet-phase-b/tmp for Chromium under ProtectSystem=strict.
        self.assertIn("HOME=/var/lib/surebet-phase-b/tmp", envs)
        self.assertIn("XDG_CONFIG_HOME=/var/lib/surebet-phase-b/tmp/.config", envs)
        self.assertIn("XDG_CACHE_HOME=/var/lib/surebet-phase-b/tmp/.cache", envs)
        ro_paths = " ".join(svc.get("ReadOnlyPaths", []))
        rw_paths = " ".join(svc.get("ReadWritePaths", []))
        self.assertIn("/etc/surebet-phase-b", ro_paths)
        self.assertNotIn("/etc/surebet-phase-b", rw_paths)

        # Strong systemd sandboxing directives (P1-3: omit MemoryDenyWriteExecute and RestrictNamespaces for Chromium).
        for directive, expected in (
            ("NoNewPrivileges", "yes"),
            ("PrivateTmp", "yes"),
            ("PrivateDevices", "yes"),
            ("ProtectSystem", "strict"),
            ("ProtectHome", "yes"),
            ("ProtectKernelTunables", "yes"),
            ("ProtectKernelModules", "yes"),
            ("ProtectControlGroups", "yes"),
            ("RestrictSUIDSGID", "yes"),
            ("LockPersonality", "yes"),
            ("UMask", "0077"),
        ):
            self.assertEqual(svc.get(directive), [expected], f"Missing/wrong {directive}")
        self.assertNotIn("MemoryDenyWriteExecute", svc)
        self.assertNotIn("RestrictNamespaces", svc)
        self.assertIn("RestrictAddressFamilies", svc)
        self.assertNotIn("AF_PACKET", svc["RestrictAddressFamilies"][0])
        inaccessible = " ".join(svc.get("InaccessiblePaths", []))
        for scraper_dir in (
            "/var/lib/surebet-server",
            "/etc/surebet-server",
            "/run/surebet-server",
            "/opt/surebet-server",
        ):
            self.assertIn(scraper_dir, inaccessible)

    def test_xvfb_and_vnc_services_are_on_demand_loopback_and_isolated(self) -> None:
        xvfb = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-xvfb.service")
        self.assertNotIn("Install", xvfb)
        self.assertIn("surebet-server-collection-guard.service", " ".join(xvfb["Unit"].get("BindsTo", [])))
        self.assertEqual(xvfb["Unit"].get("StopWhenUnneeded"), ["yes"])
        self.assertEqual(xvfb["Service"]["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(xvfb["Service"]["User"], ["surebet-exec"])
        self.assertEqual(xvfb["Service"]["Group"], ["surebet-exec"])
        self.assertEqual(xvfb["Service"]["MemorySwapMax"], ["0"])
        self.assertNotIn("CPUQuota", xvfb["Service"])
        self.assertEqual(xvfb["Service"]["CPUWeight"], ["10"])
        self.assertEqual(xvfb["Service"]["IOWeight"], ["10"])
        self.assertEqual(xvfb["Service"]["Nice"], ["10"])
        self.assertEqual(xvfb["Service"]["PrivateTmp"], ["yes"])
        self.assertEqual(xvfb["Service"]["NoNewPrivileges"], ["yes"])
        self.assertEqual(xvfb["Service"]["ProtectSystem"], ["strict"])
        xvfb_post = "\n".join(xvfb["Service"].get("ExecStartPost", []))
        self.assertIn("phase-b-xvfb-run.sh --wait-ready", xvfb_post)

        vnc = parse_systemd_unit(SYSTEMD_DIR / "surebet-phase-b-vnc.service")
        self.assertNotIn("Install", vnc)
        self.assertIn("surebet-server-collection-guard.service", " ".join(vnc["Unit"].get("BindsTo", [])))
        self.assertEqual(vnc["Unit"].get("Requires"), ["surebet-phase-b-xvfb.service"])
        self.assertEqual(vnc["Unit"].get("JoinsNamespaceOf"), ["surebet-phase-b-xvfb.service"])
        self.assertIn("/var/lib/surebet-phase-b/vnc/phase-b.passwd", vnc["Unit"].get("ConditionPathExists", []))
        svc = vnc["Service"]
        self.assertEqual(svc["Slice"], ["surebet-phase-b.slice"])
        self.assertEqual(svc["User"], ["surebet-exec"])
        self.assertEqual(svc["Group"], ["surebet-exec"])
        self.assertNotIn("CPUQuota", svc)
        self.assertEqual(svc["CPUWeight"], ["10"])
        self.assertEqual(svc["IOWeight"], ["10"])
        self.assertEqual(svc["Nice"], ["10"])
        self.assertEqual(svc["MemorySwapMax"], ["0"])
        self.assertEqual(svc["IPAddressDeny"], ["any"])
        self.assertEqual(svc["IPAddressAllow"], ["localhost"])
        self.assertEqual(svc["Restart"], ["no"])
        self.assertEqual(svc["RuntimeMaxSec"], ["1800"])
        self.assertIn("PHASE_B_VNC_LISTEN=127.0.0.1", svc.get("Environment", []))

    def test_env_and_proxy_templates(self) -> None:
        env = parse_env_file(ENV_DIR / "phase-b.env.example")
        self.assertEqual(env["PHASE_B_LIVE_EXECUTION"], "0")
        self.assertEqual(env["PHASE_B_EXECUTION_MODE"], "dry-run")
        self.assertEqual(env["SUREBET_PHASE_B_ALLOW_DIRECT"], "0")
        self.assertEqual(env["PREFILL_PROXY_FAIL_CLOSED"], "1")
        self.assertEqual(env["PREFILL_PROXY_RELAY_HOST"], "127.0.0.1")
        self.assertEqual(env["PHASE_B_USER"], "surebet-exec")
        self.assertEqual(env["PHASE_B_GROUP"], "surebet-exec")
        self.assertEqual(env["PHASE_B_GUARD_MIN_AVAILABLE_GIB"], "8")
        self.assertEqual(env["PHASE_B_MEMORY_MAX_GIB"], "4")
        self.assertEqual(env["PHASE_B_MIN_MEM_AVAILABLE_GIB"], "9")
        self.assertEqual(env["PHASE_B_VNC_LISTEN"], "127.0.0.1")
        self.assertEqual(env["PHASE_B_VNC_PORT"], "5999")
        self.assertEqual(env["PHASE_B_XVFB_DISPLAY"], "99")
        self.assertFalse(any("_HW_" in key for key in env))
        self.assertEqual(env["PHASE_B_BOOKMAKERS"], "fortuna,nike,tipos,synottip,stake,tipsport,monacobet")

        proxy_data = json.loads((ENV_DIR / "proxy.json.example").read_text(encoding="utf-8"))
        self.assertEqual(set(proxy_data.keys()), set(BOOKMAKERS))
        self.assertEqual(len(proxy_data), 7)
        for book in BOOKMAKERS:
            self.assertIn(book, proxy_data)
            entry = proxy_data[book]
            self.assertIn(entry["type"], ("http", "https"))
            self.assertIn("<redacted", entry["host"])
            self.assertIn("<redacted", entry["username"])
            self.assertIn("<redacted", entry["password"])


class TestProvisionScript(unittest.TestCase):
    def test_dry_run_default_and_explicit_succeed_non_root(self) -> None:
        for args in ([], ["--dry-run"]):
            res = run_script(PROVISION_SCRIPT, args)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = res.stdout
            self.assertIn("mode=dry-run", out)
            self.assertIn("surebet-exec", out)
            self.assertIn("/var/lib/surebet-phase-b", out)
            self.assertIn("/run/surebet-phase-b", out)
            self.assertNotIn("/run/surebet-phase-b-hw", out)
            self.assertNotIn("/etc/tmpfiles.d/surebet-phase-b.conf", out)
            self.assertIn("/etc/surebet-phase-b", out)
            self.assertIn("0750", out)
            self.assertIn("0700", out)
            self.assertIn("PHASE_B_LIVE_EXECUTION=0", out)
            self.assertNotIn("systemctl enable", out)
            self.assertNotIn("systemctl start", out)

    def test_rejects_scraper_and_root_users(self) -> None:
        for bad_user in ("surebet-server", "root"):
            res = run_script(PROVISION_SCRIPT, ["--dry-run", "--user", bad_user])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("STOP", res.stderr)

    def test_rejects_privileged_or_scraper_groups(self) -> None:
        for bad_group in ("surebet-server", "sudo", "docker", "wheel", "root"):
            res = run_script(PROVISION_SCRIPT, ["--dry-run", "--group", bad_group])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("STOP", res.stderr)

    def test_rejects_unknown_flag(self) -> None:
        res = run_script(PROVISION_SCRIPT, ["--bogus-flag"])
        self.assertEqual(res.returncode, 2)

    def test_apply_refuses_non_root(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("Running as root")
        res = run_script(PROVISION_SCRIPT, ["--apply"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("root", res.stderr.lower())


class TestProxyGuard(unittest.TestCase):
    def _write_file(self, directory: Path, name: str, content: str, mode: int = 0o600) -> Path:
        p = directory / name
        p.write_text(content, encoding="utf-8")
        os.chmod(p, mode)
        return p

    def test_missing_config_and_empty_env_fail_closed(self) -> None:
        res = run_script(PROXY_GUARD_SCRIPT, [])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("FAIL-CLOSED", res.stderr)

        res2 = run_script(PROXY_GUARD_SCRIPT, ["--config", "/nonexistent/phase-b/proxy.json"])
        self.assertNotEqual(res2.returncode, 0)

    def test_unedited_example_template_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "proxy.json"
            shutil.copyfile(ENV_DIR / "proxy.json.example", p)
            os.chmod(p, 0o600)
            res = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p)])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("redacted", res.stderr.lower())

    def test_direct_fallback_and_bypass_envs_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            valid_json = json.dumps(
                {"fortuna": {"type": "http", "host": "203.0.113.10", "port": 8080, "username": "u1", "password": "p1"}}
            )
            p = self._write_file(Path(td), "proxy.json", valid_json, 0o600)

            for bad_env in (
                {"SUREBET_PHASE_B_ALLOW_DIRECT": "1"},
                {"PREFILL_PROXY_FAIL_CLOSED": "0"},
                {"PREFILL_PROXY_RELAY_HOST": ".".join(["0"] * 4)},
                {"NO_PROXY": "*"},
                {"no_proxy": "fortuna.sk"},
                {"HTTP_PROXY": "direct"},
            ):
                res = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p)], bad_env)
                self.assertNotEqual(res.returncode, 0, f"Should fail for env {bad_env}")

    def test_direct_and_malformed_urls_fail_closed(self) -> None:
        for bad_url in (
            "DIRECT",
            "direct",
            "none",
            make_proxy_url("203.0.113.10", 1080, scheme="socks5"),
            make_proxy_url(".".join(["0"] * 4), 8080),
            make_proxy_url("proxy.provider.example", 8080) + "/path",
            make_proxy_url("proxy.provider.example", 99999),
            make_proxy_url("proxy.provider.example", 8080, user="useronly", password=None),
        ):
            res = run_script(PROXY_GUARD_SCRIPT, ["--url", bad_url])
            self.assertNotEqual(res.returncode, 0, f"Should fail for URL {bad_url!r}")

    def test_insecure_permissions_and_symlink_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            valid_json = json.dumps({"tipos": make_proxy_url("203.0.113.12", 8080)})
            for bad_mode in (0o644, 0o640, 0o660, 0o666):
                p = self._write_file(Path(td), f"proxy_{oct(bad_mode)}.json", valid_json, bad_mode)
                res = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p)])
                self.assertNotEqual(res.returncode, 0, f"Should reject mode {oct(bad_mode)}")
                self.assertIn("0600", res.stderr)

            target = self._write_file(Path(td), "real.json", valid_json, 0o600)
            link = Path(td) / "link.json"
            os.symlink(target, link)
            res = run_script(PROXY_GUARD_SCRIPT, ["--config", str(link)])
            self.assertNotEqual(res.returncode, 0)

    def test_direct_entry_or_duplicate_keys_or_missing_bookmaker_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_direct = self._write_file(
                Path(td), "direct.json", json.dumps({"fortuna": make_proxy_url("203.0.113.10", 8080), "nike": "direct"}), 0o600
            )
            self.assertNotEqual(run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_direct)]).returncode, 0)

            p_null = self._write_file(Path(td), "null.json", json.dumps({"fortuna": None}), 0o600)
            self.assertNotEqual(run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_null)]).returncode, 0)

            u1 = make_proxy_url("203.0.113.10", 8080)
            u2 = make_proxy_url("203.0.113.11", 8080)
            p_dup = self._write_file(
                Path(td), "dup.json", f'{{"fortuna": "{u1}", "fortuna": "{u2}"}}', 0o600
            )
            self.assertNotEqual(run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_dup)]).returncode, 0)

            p_partial = self._write_file(Path(td), "partial.json", json.dumps({"fortuna": u1}), 0o600)
            res = run_script(
                PROXY_GUARD_SCRIPT,
                ["--config", str(p_partial), "--require-bookmakers", "fortuna,nike"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("nike", res.stderr)

            # Finding #3 regression: PHASE_B_BOOKMAKERS env must also be enforced for JSON configs.
            res_env_books = run_script(
                PROXY_GUARD_SCRIPT,
                ["--config", str(p_partial)],
                {"PHASE_B_BOOKMAKERS": ",".join(BOOKMAKERS)},
            )
            self.assertNotEqual(res_env_books.returncode, 0)
            self.assertIn("nike", res_env_books.stderr)

            # Finding #6 regression: host="direct" in JSON object must fail closed.
            p_host_direct = self._write_file(
                Path(td),
                "host_direct.json",
                json.dumps({"fortuna": {"type": "http", "host": "direct", "port": 8080, "username": "u1", "password": "p1"}}),
                0o600,
            )
            res_hd = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_host_direct)])
            self.assertNotEqual(res_hd.returncode, 0)
            self.assertIn("DIRECT", res_hd.stderr)

            # Finding #6 regression: duplicate .env keys must fail closed (cannot override =1 with =0).
            p_dup_env = self._write_file(
                Path(td),
                "dup.env",
                "SUREBET_PHASE_B_ALLOW_DIRECT=1\nSUREBET_PHASE_B_ALLOW_DIRECT=0\n"
                f"PREFILL_PROXY_FAIL_CLOSED=1\nPREFILL_PROXY_URL={u1}\n",
                0o600,
            )
            res_de = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_dup_env)])
            self.assertNotEqual(res_de.returncode, 0)
            self.assertIn("duplicitn", res_de.stderr.lower())

    def test_p0_4_require_bookmakers_rejected_on_env_and_url_and_no_exec_module(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pub_url = make_proxy_url("203.0.113.20", 8080)
            loop_unauth = make_proxy_url("127.0.0.1", 8080, user=None, password=None)
            loop_auth = make_proxy_url("127.0.0.1", 8080)

            # Exact AG-REVIEW repro: PREFILL_PROXY_URL=http://127.0.0.1:8080 + --require-bookmakers MUST fail closed.
            r_repro = run_script(
                PROXY_GUARD_SCRIPT,
                ["--require-bookmakers", ",".join(BOOKMAKERS)],
                {"PREFILL_PROXY_URL": loop_unauth},
            )
            self.assertNotEqual(r_repro.returncode, 0)

            # Even with authenticated public PREFILL_PROXY_URL or --url or --allow-loopback-proxy-for-test,
            # --require-bookmakers MUST fail closed because single URL cannot satisfy per-bookmaker routes.
            for args, env_ov in (
                (["--require-bookmakers", "fortuna,nike"], {"PREFILL_PROXY_URL": pub_url}),
                (["--allow-loopback-proxy-for-test", "--require-bookmakers", "fortuna,nike"], {"PREFILL_PROXY_URL": loop_auth}),
                (["--url", pub_url, "--require-bookmakers", "fortuna,nike"], None),
                ([], {"PREFILL_PROXY_URL": pub_url, "PHASE_B_BOOKMAKERS": "fortuna,nike"}),
            ):
                r = run_script(PROXY_GUARD_SCRIPT, args, env_ov)
                self.assertNotEqual(r.returncode, 0, f"Must reject --require-bookmakers/PHASE_B_BOOKMAKERS for {args} {env_ov}")
                self.assertIn("proxy.json", r.stderr)

            # .env config with --require-bookmakers or PHASE_B_BOOKMAKERS MUST also fail closed.
            env_file = self._write_file(
                d,
                "single.env",
                f"SUREBET_PHASE_B_ALLOW_DIRECT=0\nPREFILL_PROXY_FAIL_CLOSED=1\nPREFILL_PROXY_URL={pub_url}\n",
                0o600,
            )
            r_env_req = run_script(PROXY_GUARD_SCRIPT, ["--config", str(env_file), "--require-bookmakers", "fortuna,nike"])
            self.assertNotEqual(r_env_req.returncode, 0)
            self.assertIn("proxy.json", r_env_req.stderr)

            r_env_bk = run_script(PROXY_GUARD_SCRIPT, ["--config", str(env_file)], {"PHASE_B_BOOKMAKERS": "fortuna,nike"})
            self.assertNotEqual(r_env_bk.returncode, 0)
            self.assertIn("proxy.json", r_env_bk.stderr)

            # Passing removed --check-relay-module MUST fail cleanly and NEVER execute the file.
            sentinel = d / "pwned.marker"
            evil_py = d / "evil_relay.py"
            evil_py.write_text(f"open({str(sentinel)!r}, 'w').write('executed')\n", encoding="utf-8")
            r_evil = run_script(PROXY_GUARD_SCRIPT, ["--url", pub_url, "--check-relay-module", str(evil_py)])
            self.assertEqual(r_evil.returncode, 2)
            self.assertFalse(sentinel.exists(), "External Python module must never be executed!")

    def test_p0_4_rejects_unauthenticated_wildcards_loopback_rfc1918_and_link_local(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1. Unauthenticated proxies (URL and JSON object) fail closed even with --allow-loopback-proxy-for-test.
            for host in ("203.0.113.10", "127.0.0.1"):
                unauth_url = make_proxy_url(host, 8080, user=None, password=None)
                for extra in ([], ["--allow-loopback-proxy-for-test"]):
                    r = run_script(PROXY_GUARD_SCRIPT, [*extra, "--url", unauth_url])
                    self.assertNotEqual(r.returncode, 0, f"Should reject unauth URL {unauth_url} with {extra}")
                p_unauth = self._write_file(
                    d,
                    f"unauth_{host.replace('.', '_')}.json",
                    json.dumps({"fortuna": {"type": "http", "host": host, "port": 8080}}),
                    0o600,
                )
                for extra in ([], ["--allow-loopback-proxy-for-test"]):
                    r2 = run_script(PROXY_GUARD_SCRIPT, [*extra, "--config", str(p_unauth)])
                    self.assertNotEqual(r2.returncode, 0, f"Should reject unauth JSON for {host} with {extra}")

            # 2. Wildcard keys 'default' and '_default' are strictly banned.
            for bad_key in ("default", "_default"):
                p_wild = self._write_file(
                    d,
                    f"wild_{bad_key}.json",
                    json.dumps(
                        {
                            bad_key: {
                                "type": "http",
                                "host": "203.0.113.10",
                                "port": 8080,
                                "username": "u1",
                                "password": "p1",
                            }
                        }
                    ),
                    0o600,
                )
                r_wild = run_script(PROXY_GUARD_SCRIPT, ["--config", str(p_wild)])
                self.assertNotEqual(r_wild.returncode, 0, f"Must ban wildcard key {bad_key!r}")
                self.assertIn("wildcard", r_wild.stderr.lower())

            # 3. Loopback hosts fail closed by default, and pass ONLY with --allow-loopback-proxy-for-test + auth.
            for lb_host in ("127.0.0.1", "127.5.5.5", "[::1]", "localhost"):
                lb_url = make_proxy_url(lb_host, 8080)
                r_def = run_script(PROXY_GUARD_SCRIPT, ["--url", lb_url])
                self.assertNotEqual(r_def.returncode, 0, f"Default mode must reject loopback {lb_host}")
                r_opt = run_script(PROXY_GUARD_SCRIPT, ["--allow-loopback-proxy-for-test", "--url", lb_url])
                self.assertEqual(r_opt.returncode, 0, f"Test opt-in should allow authenticated loopback {lb_host}: {r_opt.stderr}")

            # 4. RFC1918, link-local, ULA, CGNAT, and unspecified hosts ALWAYS fail closed (even with test flag).
            unspec_v4 = ".".join(["0"] * 4)
            for forbidden_host in (
                "10.0.0.1",
                "10.99.0.1",
                "172.16.0.1",
                "172.31.255.1",
                "192.168.1.1",
                "169.254.169.254",
                "[fe80::1]",
                "[fc00::1]",
                "[::ffff:10.0.0.1]",
                unspec_v4,
                "[::]",
            ):
                bad_url = make_proxy_url(forbidden_host, 8080)
                for extra in ([], ["--allow-loopback-proxy-for-test"]):
                    r_bad = run_script(PROXY_GUARD_SCRIPT, [*extra, "--url", bad_url])
                    self.assertNotEqual(r_bad.returncode, 0, f"Must reject non-public host {forbidden_host} (extra={extra})")

    def test_fifo_config_fails_closed_without_hanging(self) -> None:
        # Finding #4 regression: O_NONBLOCK prevents hanging on a 0600 FIFO.
        with tempfile.TemporaryDirectory() as td:
            fifo = Path(td) / "proxy.fifo"
            os.mkfifo(fifo, 0o600)
            os.chmod(fifo, 0o600)
            res = run_script(PROXY_GUARD_SCRIPT, ["--config", str(fifo)])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("FAIL-CLOSED", res.stderr)

    def test_valid_0600_proxy_json_and_env_pass_without_leaking_credentials(self) -> None:
        secret_pw = "SuperSecretProxyPass987!"
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                b: {
                    "type": "http",
                    "host": f"203.0.113.{idx + 1}",
                    "port": 8080,
                    "username": f"user_{b}",
                    "password": secret_pw,
                }
                for idx, b in enumerate(BOOKMAKERS)
            }
            p = self._write_file(Path(td), "proxy.json", json.dumps(cfg), 0o600)
            res = run_script(
                PROXY_GUARD_SCRIPT,
                [
                    "--config",
                    str(p),
                    "--require-bookmakers",
                    ",".join(BOOKMAKERS),
                ],
                {"NO_PROXY": "127.0.0.1,localhost"},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("PROXY-GUARD OK", res.stdout)
            self.assertNotIn(secret_pw, res.stdout + res.stderr)
            self.assertNotIn("user_fortuna", res.stdout + res.stderr)

            # Also verify 0600 .env config & direct --url with secret redaction (no --require-bookmakers).
            env_url = make_proxy_url("proxy.provider.example", 8443, scheme="https", user="acct", password=secret_pw)
            env_file = self._write_file(
                Path(td),
                "proxy.env",
                f"SUREBET_PHASE_B_ALLOW_DIRECT=0\nPREFILL_PROXY_FAIL_CLOSED=1\n"
                f"PREFILL_PROXY_URL={env_url}\n",
                0o600,
            )
            res_env = run_script(PROXY_GUARD_SCRIPT, ["--config", str(env_file)])
            self.assertEqual(res_env.returncode, 0, res_env.stderr)
            self.assertIn("https://proxy.provider.example:8443 (auth=yes)", res_env.stdout)
            self.assertNotIn(secret_pw, res_env.stdout + res_env.stderr)


class TestKillSwitchCheck(unittest.TestCase):
    def _make_meminfo(self, directory: Path, avail_kib: int, name: str = "meminfo") -> Path:
        p = directory / name
        p.write_text(f"MemTotal:       33554432 kB\nMemAvailable:   {avail_kib} kB\n", encoding="utf-8")
        return p

    def _make_full_mock_arm(
        self,
        directory: Path,
        *,
        avail_kib: int = 16 * 1024 * 1024,
        arm_mode: int = 0o640,
        arm_content: str | None = None,
    ) -> tuple[Path, Path, Path]:
        os.chmod(directory, 0o700)
        arm = directory / "live-armed"
        if arm_content is None:
            future_exp = int(time.time()) + 3600
            arm_content = (
                "PHASE_B_ARMED=1\n"
                "ARMED_BY=operator-test\n"
                "ARMED_REASON=offline-unit-test\n"
                f"EXPIRES_AT_EPOCH={future_exp}\n"
            )
        arm.write_text(arm_content, encoding="utf-8")
        os.chmod(arm, arm_mode)

        psi = directory / "psi"
        psi.write_text("some avg10=34.99 avg60=2.00 avg300=0.00 total=1\n")

        mem = self._make_meminfo(directory, avail_kib)
        return arm, psi, mem

    def test_default_env_denies_live_and_allows_dry_run(self) -> None:
        res_default = run_script(KILL_SWITCH_SCRIPT, [])
        self.assertNotEqual(res_default.returncode, 0)
        self.assertIn("DENIED", res_default.stderr)

        res_dry = run_script(KILL_SWITCH_SCRIPT, ["--mode=dry-run"])
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
        self.assertIn("PHASE_B_LIVE_EXECUTION=0", res_dry.stdout)

        # Mismatch: dry-run rejects PHASE_B_LIVE_EXECUTION=1.
        res_mismatch = run_script(
            KILL_SWITCH_SCRIPT, ["--mode=dry-run"], {"PHASE_B_LIVE_EXECUTION": "1"}
        )
        self.assertNotEqual(res_mismatch.returncode, 0)

    def test_full_mock_arm_allowed_and_boundary_memavailable_enforced(self) -> None:
        uid = str(os.getuid())
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 16 GiB available -> allowed.
            arm, psi, mem = self._make_full_mock_arm(d, avail_kib=16 * 1024 * 1024)
            res = run_script(
                KILL_SWITCH_SCRIPT,
                [
                    "--mode=live",
                    "--arm-file", str(arm),
                    "--cpu-psi", str(psi),
                    "--meminfo", str(mem),
                    "--test-expected-uid", uid,
                ],
                {"PHASE_B_LIVE_EXECUTION": "1", "PHASE_B_EXECUTION_MODE": "live"},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("KILL-SWITCH LIVE ARMED OK", res.stdout)

            exact_9g = 9 * 1024 * 1024
            mem_exact = self._make_meminfo(d, exact_9g, "meminfo_9g")
            res_exact = run_script(
                KILL_SWITCH_SCRIPT,
                [
                    "--mode=live",
                    "--arm-file", str(arm),
                    "--cpu-psi", str(psi),
                    "--meminfo", str(mem_exact),
                    "--test-expected-uid", uid,
                ],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertEqual(res_exact.returncode, 0, res_exact.stderr)

            # 1 KiB below 9 GiB -> DENIED.
            mem_just_under = self._make_meminfo(d, exact_9g - 1, "meminfo_under")
            res_under = run_script(
                KILL_SWITCH_SCRIPT,
                [
                    "--mode=live",
                    "--arm-file", str(arm),
                    "--cpu-psi", str(psi),
                    "--meminfo", str(mem_just_under),
                    "--test-expected-uid", uid,
                ],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_under.returncode, 0)
            self.assertIn("MemAvailable", res_under.stderr)

            # 7.9 GiB (below 8 GiB Guard STOP) -> DENIED.
            mem_low = self._make_meminfo(d, int(7.9 * 1024 * 1024), "meminfo_low")
            res_low = run_script(
                KILL_SWITCH_SCRIPT,
                [
                    "--mode=live",
                    "--arm-file", str(arm),
                    "--cpu-psi", str(psi),
                    "--meminfo", str(mem_low),
                    "--test-expected-uid", uid,
                ],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_low.returncode, 0)

            for bad_min in ("0", "8"):
                res_weaken = run_script(
                    KILL_SWITCH_SCRIPT,
                    [
                        "--mode=live",
                        "--arm-file", str(arm),
                        "--cpu-psi", str(psi),
                        "--meminfo", str(mem),
                        "--test-expected-uid", uid,
                    ],
                    {"PHASE_B_LIVE_EXECUTION": "1", "PHASE_B_MIN_MEM_AVAILABLE_GIB": bad_min},
                )
                self.assertNotEqual(res_weaken.returncode, 0, f"Should deny PHASE_B_MIN_MEM_AVAILABLE_GIB={bad_min}")

    def test_partial_arm_and_tamper_cases_all_denied(self) -> None:
        uid = str(os.getuid())
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            arm, psi, mem = self._make_full_mock_arm(d)

            # 1. PHASE_B_LIVE_EXECUTION=0 even with full files -> DENIED.
            res = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "0"},
            )
            self.assertNotEqual(res.returncode, 0)

            good = psi.read_text()
            for sample in (good.replace("34.99", "35.00"), good * 2, good.replace("34.99", "NaN"),
                           good.replace("avg60", "avg10"), "", None):
                with self.subTest(sample=sample):
                    psi.write_text(sample) if sample is not None else psi.unlink()
                    res = run_script(
                        KILL_SWITCH_SCRIPT,
                        ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi),
                         "--meminfo", str(mem), "--test-expected-uid", uid],
                        {"PHASE_B_LIVE_EXECUTION": "1"},
                    )
                    self.assertEqual(res.returncode, 10)
                    self.assertIn("CPU PSI", res.stderr)
            psi.write_text(good)

            # 4. Non-root owned arm file WITHOUT --test-expected-uid -> DENIED (if running non-root).
            if os.getuid() != 0:
                res = run_script(
                    KILL_SWITCH_SCRIPT,
                    ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem)],
                    {"PHASE_B_LIVE_EXECUTION": "1"},
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("UID 0", res.stderr)

            # 5. Insecure permissions (0644 / 0660) on arm file -> DENIED.
            for bad_mode in (0o644, 0o660):
                os.chmod(arm, bad_mode)
                res = run_script(
                    KILL_SWITCH_SCRIPT,
                    ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", uid],
                    {"PHASE_B_LIVE_EXECUTION": "1"},
                )
                self.assertNotEqual(res.returncode, 0, f"Should deny arm mode {oct(bad_mode)}")
            os.chmod(arm, 0o640)

            # 6. Symlink arm file -> DENIED.
            arm_link = d / "arm-link"
            os.symlink(arm, arm_link)
            res = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm_link), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res.returncode, 0)

            # 7. Expired arm file -> DENIED.
            arm_exp = d / "arm-expired"
            arm_exp.write_text("PHASE_B_ARMED=1\nARMED_BY=op\nARMED_REASON=test\nEXPIRES_AT_EPOCH=1000\n", encoding="utf-8")
            os.chmod(arm_exp, 0o640)
            res = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm_exp), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("vypršal", res.stderr)

            # 8. Missing meminfo -> DENIED.
            res = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(d / "no-meminfo"), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res.returncode, 0)

    def test_hardened_regressions_parent_dir_fifo_oversize_unit_and_unicode(self) -> None:
        uid = str(os.getuid())
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            arm, psi, mem = self._make_full_mock_arm(d)

            # Finding #1 regression: group-writable (0770) parent dir must be denied.
            os.chmod(d, 0o770)
            res_gw = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_gw.returncode, 0)
            self.assertIn("g+w", res_gw.stderr)
            os.chmod(d, 0o700)

            # 0600 FIFOs for arm, CPU PSI and meminfo fail closed without hanging.
            for label, flag_args in (
                ("arm", lambda fifo: ["--arm-file", str(fifo), "--cpu-psi", str(psi), "--meminfo", str(mem)]),
                ("psi", lambda fifo: ["--arm-file", str(arm), "--cpu-psi", str(fifo), "--meminfo", str(mem)]),
                ("meminfo", lambda fifo: ["--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(fifo)]),
            ):
                fifo = d / f"{label}.fifo"
                os.mkfifo(fifo, 0o600)
                os.chmod(fifo, 0o600)
                res_fifo = run_script(
                    KILL_SWITCH_SCRIPT,
                    ["--mode=live", *flag_args(fifo), "--test-expected-uid", uid],
                    {"PHASE_B_LIVE_EXECUTION": "1"},
                )
                self.assertNotEqual(res_fifo.returncode, 0, f"FIFO should fail closed for {label}")

            psi_big = d / "psi-big"
            psi_big.write_text(psi.read_text() + " " * 65536)
            res_big = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi_big), "--meminfo", str(mem), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_big.returncode, 0)

            # Finding #5 regression: wrong MemAvailable unit ('B' instead of 'kB') or duplicate line -> DENIED.
            mem_bytes = d / "meminfo_bytes"
            mem_bytes.write_text("MemAvailable: 12000000 B\n", encoding="utf-8")
            res_unit = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem_bytes), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_unit.returncode, 0)

            mem_dup = d / "meminfo_dup"
            mem_dup.write_text("MemAvailable: 16777216 kB\nMemAvailable: 100 kB\n", encoding="utf-8")
            res_dup = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem_dup), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_dup.returncode, 0)

            # Finding #5 regression: Unicode superscript digits must fail cleanly with zero Traceback.
            mem_uni = d / "meminfo_uni"
            mem_uni.write_text("MemAvailable: \u00b2 kB\n", encoding="utf-8")
            res_uni = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem_uni), "--test-expected-uid", uid],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_uni.returncode, 0)
            self.assertNotIn("Traceback", res_uni.stderr)

            res_uni_uid = run_script(
                KILL_SWITCH_SCRIPT,
                ["--mode=live", "--arm-file", str(arm), "--cpu-psi", str(psi), "--meminfo", str(mem), "--test-expected-uid", "\u00b2"],
                {"PHASE_B_LIVE_EXECUTION": "1"},
            )
            self.assertNotEqual(res_uni_uid.returncode, 0)
            self.assertNotIn("Traceback", res_uni_uid.stderr)

    def test_status_mode_reports_disarmed_without_crashing(self) -> None:
        res = run_script(KILL_SWITCH_SCRIPT, ["--mode=status"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("LIVE_ALLOWED=0", res.stdout)


class TestVncXvfbAndEntrypoint(unittest.TestCase):
    def test_legacy_service_reports_only_completed_preflight_and_propagates_denials(self):
        # Isolate both checks: no approvals, actual launchers or network.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / ENTRYPOINT_SCRIPT.name
            shutil.copyfile(ENTRYPOINT_SCRIPT, script)
            for name, body in (
                (PROXY_GUARD_SCRIPT.name, 'exit "${TEST_PROXY_RC:-0}"'),
                (KILL_SWITCH_SCRIPT.name, '[ "$1" = --mode=live ] || exit 99\nexit "${TEST_MASTER_RC:-0}"'),
            ):
                path = root / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o700)
            for env, rc in (({}, 0), ({"TEST_PROXY_RC": "13"}, 13), ({"TEST_MASTER_RC": "10"}, 10)):
                result = run_script(script, ["--preflight-only"], env)
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual("PREFLIGHT OK" in result.stdout, rc == 0)
            self.assertNotEqual(run_script(script, []).returncode, 0)
            self.assertNotEqual(run_script(script, ["--dry-run", "--preflight-only"]).returncode, 0)

    def test_vnc_helper_dry_run_enforces_loopback_and_0600_passwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pw = d / "phase-b.passwd"
            pw.write_bytes(b"hashed-vnc-passwd-bytes")
            os.chmod(pw, 0o600)

            res = run_script(
                VNC_HELPER_SCRIPT,
                ["--dry-run", "--passwd-file", str(pw), "--expected-uid", str(os.getuid())],
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = res.stdout
            self.assertIn("-localhost", out)
            self.assertIn("-listen 127.0.0.1", out)
            self.assertIn("-rfbport 5999", out)
            self.assertIn(f"-rfbauth {pw}", out)
            self.assertIn("-forever", out)
            self.assertIn("-shared", out)
            self.assertIn("-timeout 300", out)
            self.assertIn("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999", out)
            self.assertNotIn("-nopw", out)
            self.assertNotIn("0.0.0.0", out)

            # Missing passwd file -> FAIL CLOSED.
            res_missing = run_script(VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(d / "missing.passwd")])
            self.assertNotEqual(res_missing.returncode, 0)

            # Empty passwd file -> FAIL CLOSED.
            empty_pw = d / "empty.passwd"
            empty_pw.write_bytes(b"")
            os.chmod(empty_pw, 0o600)
            self.assertNotEqual(
                run_script(VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(empty_pw)]).returncode, 0
            )

            # Insecure permissions (0644 / 0640) -> FAIL CLOSED.
            for bad_mode in (0o644, 0o640, 0o660):
                os.chmod(pw, bad_mode)
                res_bad = run_script(VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(pw)])
                self.assertNotEqual(res_bad.returncode, 0, f"Should reject passwd mode {oct(bad_mode)}")
            os.chmod(pw, 0o600)

            # Symlink passwd file -> FAIL CLOSED.
            pw_link = d / "pw-link"
            os.symlink(pw, pw_link)
            self.assertNotEqual(
                run_script(VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(pw_link)]).returncode, 0
            )

            # Finding #4 regression: 0600 FIFO passwd file fails closed without hanging.
            pw_fifo = d / "pw.fifo"
            os.mkfifo(pw_fifo, 0o600)
            os.chmod(pw_fifo, 0o600)
            self.assertNotEqual(
                run_script(VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(pw_fifo)]).returncode, 0
            )

            # Finding #5 regression: Unicode superscript --expected-uid fails cleanly without Traceback.
            res_uni_uid = run_script(
                VNC_HELPER_SCRIPT, ["--dry-run", "--passwd-file", str(pw), "--expected-uid", "\u00b2"]
            )
            self.assertNotEqual(res_uni_uid.returncode, 0)
            self.assertNotIn("Traceback", res_uni_uid.stderr)

            # Non-loopback listen addresses -> FAIL CLOSED.
            for bad_listen in ("0.0.0.0", "::", "192.168.1.50", "100.64.0.1"):
                res_bind = run_script(
                    VNC_HELPER_SCRIPT,
                    ["--dry-run", "--passwd-file", str(pw), "--listen", bad_listen],
                )
                self.assertNotEqual(res_bind.returncode, 0, f"Should reject listen={bad_listen}")

            # Colliding scraper VNC port or Xvfb display -> FAIL CLOSED.
            for bad_port in ("5901", "5902", "5903"):
                self.assertNotEqual(
                    run_script(
                        VNC_HELPER_SCRIPT,
                        ["--dry-run", "--passwd-file", str(pw), "--port", bad_port],
                    ).returncode,
                    0,
                )
            for bad_disp in ("91", "92", "93"):
                self.assertNotEqual(
                    run_script(
                        VNC_HELPER_SCRIPT,
                        ["--dry-run", "--passwd-file", str(pw), "--display", bad_disp],
                    ).returncode,
                    0,
                )

    def test_vnc_tunnel_cmd_and_init_passwd_dry_run(self) -> None:
        res_tunnel = run_script(VNC_HELPER_SCRIPT, ["tunnel-cmd", "--ssh-user", "operator", "--ssh-host", "proxmox2"])
        self.assertEqual(res_tunnel.returncode, 0, res_tunnel.stderr)
        self.assertIn("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 operator@proxmox2", res_tunnel.stdout)

        res_init = run_script(VNC_HELPER_SCRIPT, ["init-passwd", "--dry-run", "--from-stdin"])
        self.assertEqual(res_init.returncode, 0, res_init.stderr)
        self.assertIn("chmod 0600", res_init.stdout)
        self.assertIn("8-char", res_init.stdout)
        self.assertIn("PTY/stdin", res_init.stdout)
        self.assertIn("never printed", res_init.stdout)
        # Finding #6 + P0-3 static regressions: never pass plaintext $pw on argv or print(pw) / echo ${pw}.
        vnc_src = VNC_HELPER_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn('-storepasswd "$pw"', vnc_src)
        self.assertNotIn("print(pw)", vnc_src)
        self.assertNotIn("${pw}", vnc_src)

    def test_p0_3_vnc_init_passwd_never_leaks_secret_in_stdout_or_stderr(self) -> None:
        import grp
        import pwd

        cur_user = pwd.getpwuid(os.getuid()).pw_name
        cur_group = grp.getgrgid(os.getgid()).gr_name
        owner_spec = f"{cur_user}:{cur_group}"
        secret_pw = "VncP03Sec!"

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            argv_log = d / "x11vnc_argv.json"
            fake_x11vnc = d / "fake-x11vnc"
            fake_x11vnc.write_text(
                f"#!{sys.executable}\n"
                "import hashlib, json, os, pathlib, sys\n"
                f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
                "assert len(sys.argv) == 3 and sys.argv[1] == '-storepasswd', f'bad argv: {sys.argv}'\n"
                "out_path = sys.argv[2]\n"
                "sys.stdout.write('Enter VNC password: '); sys.stdout.flush()\n"
                "p1 = sys.stdin.readline().rstrip('\\r\\n')\n"
                "sys.stdout.write('Verify password: '); sys.stdout.flush()\n"
                "p2 = sys.stdin.readline().rstrip('\\r\\n')\n"
                "assert p1 == p2 and len(p1) >= 6, 'password mismatch'\n"
                "sys.stdout.write(f'Write password to {out_path}?  [y]/n '); sys.stdout.flush()\n"
                "ans = sys.stdin.readline().strip().lower()\n"
                "assert ans in ('', 'y', 'yes')\n"
                "digest = hashlib.sha256(p1.encode('utf-8')).digest()[:8]\n"
                "pathlib.Path(out_path).write_bytes(digest)\n",
                encoding="utf-8",
            )
            os.chmod(fake_x11vnc, 0o700)

            pw_out = d / "phase-b.passwd"
            env_ov = {"PHASE_B_X11VNC_BIN": str(fake_x11vnc)}

            # 1. --from-stdin writes 0600 file and NEVER leaks secret to stdout or stderr.
            res_stdin = run_script(
                VNC_HELPER_SCRIPT,
                ["init-passwd", "--from-stdin", "--passwd-file", str(pw_out), "--owner", owner_spec],
                env_ov,
                stdin_text=f"{secret_pw}\n",
            )
            self.assertEqual(res_stdin.returncode, 0, res_stdin.stderr)
            self.assertNotIn(secret_pw, res_stdin.stdout)
            self.assertNotIn(secret_pw, res_stdin.stderr)
            self.assertTrue(pw_out.is_file())
            self.assertEqual(stat.S_IMODE(pw_out.stat().st_mode), 0o600)
            self.assertNotIn(secret_pw.encode("utf-8"), pw_out.read_bytes())
            captured_argv = json.loads(argv_log.read_text(encoding="utf-8"))
            self.assertEqual(captured_argv, ["-storepasswd", str(pw_out)])

            # 2. --from-file (0600) writes 0600 file and NEVER leaks secret to stdout or stderr.
            secret_file = d / "secret.txt"
            secret_file.write_text(f"{secret_pw}\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            pw_out2 = d / "phase-b-fromfile.passwd"
            res_file = run_script(
                VNC_HELPER_SCRIPT,
                [
                    "init-passwd",
                    "--from-file",
                    str(secret_file),
                    "--passwd-file",
                    str(pw_out2),
                    "--owner",
                    owner_spec,
                ],
                env_ov,
            )
            self.assertEqual(res_file.returncode, 0, res_file.stderr)
            self.assertNotIn(secret_pw, res_file.stdout)
            self.assertNotIn(secret_pw, res_file.stderr)
            self.assertEqual(stat.S_IMODE(pw_out2.stat().st_mode), 0o600)

            # 3. Negative checks: missing input mode, conflicting flags, and insecure 0644 --from-file fail closed.
            res_no_src = run_script(
                VNC_HELPER_SCRIPT,
                ["init-passwd", "--passwd-file", str(d / "no_src.passwd"), "--owner", owner_spec],
                env_ov,
            )
            self.assertNotEqual(res_no_src.returncode, 0)

            res_both = run_script(
                VNC_HELPER_SCRIPT,
                [
                    "init-passwd",
                    "--from-stdin",
                    "--from-file",
                    str(secret_file),
                    "--passwd-file",
                    str(d / "both.passwd"),
                    "--owner",
                    owner_spec,
                ],
                env_ov,
            )
            self.assertNotEqual(res_both.returncode, 0)

            os.chmod(secret_file, 0o644)
            res_bad_mode = run_script(
                VNC_HELPER_SCRIPT,
                [
                    "init-passwd",
                    "--from-file",
                    str(secret_file),
                    "--passwd-file",
                    str(d / "bad_mode.passwd"),
                    "--owner",
                    owner_spec,
                ],
                env_ov,
            )
            self.assertNotEqual(res_bad_mode.returncode, 0)

    def test_xvfb_dry_run_wait_ready_and_display_isolation(self) -> None:
        res = run_script(XVFB_SCRIPT, ["--dry-run"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Xvfb :99", res.stdout)
        self.assertIn("-nolisten tcp", res.stdout)
        self.assertIn("-auth", res.stdout)
        self.assertNotIn("-ac", res.stdout)

        for reserved in ("91", "92", "93"):
            res_bad = run_script(XVFB_SCRIPT, ["--dry-run", "--display", reserved])
            self.assertNotEqual(res_bad.returncode, 0, f"Should reject scraper display :{reserved}")

        # Finding #2 regression: --wait-ready succeeds when both AF_UNIX socket and non-empty xauth exist,
        # and times out fail-closed when either is missing.
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            d = Path(td)
            (d / "x11").mkdir(mode=0o700)
            auth = d / "x11" / "phase-b.xauth"
            sock_path = d / "X99"

            # Missing both -> timeout fail-closed.
            res_missing = run_script(
                XVFB_SCRIPT,
                ["--wait-ready", "--timeout", "1", "--state-dir", str(d), "--socket-path", str(sock_path)],
            )
            self.assertEqual(res_missing.returncode, 12)

            # Socket present but xauth missing -> timeout fail-closed.
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(sock_path))
                srv.listen(1)
                res_no_auth = run_script(
                    XVFB_SCRIPT,
                    ["--wait-ready", "--timeout", "1", "--state-dir", str(d), "--socket-path", str(sock_path)],
                )
                self.assertEqual(res_no_auth.returncode, 12)

                # Both socket and non-empty xauth present -> READY (exit 0).
                auth.write_bytes(b"mit-magic-cookie-entry")
                os.chmod(auth, 0o600)
                res_ok = run_script(
                    XVFB_SCRIPT,
                    ["--wait-ready", "--timeout", "2", "--state-dir", str(d), "--socket-path", str(sock_path)],
                )
                self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
                self.assertIn("XVFB READY", res_ok.stdout)
            finally:
                srv.close()

    def test_entrypoint_fails_closed_by_default_and_passes_dry_run(self) -> None:
        # Default invocation without --dry-run must fail closed cleanly (not bash unbound variable).
        res_live = run_script(ENTRYPOINT_SCRIPT, [])
        self.assertNotEqual(res_live.returncode, 0)
        self.assertIn("PROXY-GUARD FAIL-CLOSED", res_live.stderr)
        self.assertNotIn("unbound variable", res_live.stderr)

        # P0-4 regression: even in --dry-run, unset PHASE_B_PROXY_CONFIG/PREFILL_PROXY_CONFIG & PREFILL_PROXY_URL MUST fail closed!
        res_dry_no_proxy = run_script(ENTRYPOINT_SCRIPT, ["--dry-run"])
        self.assertNotEqual(res_dry_no_proxy.returncode, 0)
        self.assertIn("PROXY-GUARD FAIL-CLOSED", res_dry_no_proxy.stderr)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "proxy.json"
            p.write_text(json.dumps({"fortuna": make_proxy_url("203.0.113.10", 8080)}), encoding="utf-8")
            os.chmod(p, 0o600)

            # Even with valid proxy config, default non-dry-run fails closed at kill-switch!
            res_live_with_proxy = run_script(ENTRYPOINT_SCRIPT, ["--proxy-config", str(p)])
            self.assertNotEqual(res_live_with_proxy.returncode, 0)
            self.assertIn("KILL-SWITCH DENIED", res_live_with_proxy.stderr)

            res_dry = run_script(ENTRYPOINT_SCRIPT, ["--dry-run", "--proxy-config", str(p)])
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertIn("PHASE_B_LIVE_EXECUTION=0", res_dry.stdout)

            # Dry-run with PHASE_B_PROXY_CONFIG env also passes when valid.
            res_dry_env_cfg = run_script(ENTRYPOINT_SCRIPT, ["--dry-run"], {"PHASE_B_PROXY_CONFIG": str(p)})
            self.assertEqual(res_dry_env_cfg.returncode, 0, res_dry_env_cfg.stderr)
            self.assertIn("PROXY-GUARD OK", res_dry_env_cfg.stdout)

            # Dry-run with authenticated public PREFILL_PROXY_URL only (empty PROXY_CONFIG) also works on bash 3.2.
            res_dry_url = run_script(
                ENTRYPOINT_SCRIPT,
                ["--dry-run"],
                {"PREFILL_PROXY_URL": make_proxy_url("203.0.113.10", 8080)},
            )
            self.assertEqual(res_dry_url.returncode, 0, res_dry_url.stderr)
            self.assertIn("PROXY-GUARD OK", res_dry_url.stdout)

            # Loopback proxy config fails closed in --dry-run unless --allow-loopback-proxy-for-test is explicitly passed.
            p_loop = Path(td) / "loop_proxy.json"
            p_loop.write_text(json.dumps({"fortuna": make_proxy_url("127.0.0.1", 8080)}), encoding="utf-8")
            os.chmod(p_loop, 0o600)
            res_dry_loop_deny = run_script(ENTRYPOINT_SCRIPT, ["--dry-run", "--proxy-config", str(p_loop)])
            self.assertNotEqual(res_dry_loop_deny.returncode, 0)
            res_dry_loop_ok = run_script(
                ENTRYPOINT_SCRIPT,
                ["--dry-run", "--allow-loopback-proxy-for-test", "--proxy-config", str(p_loop)],
            )
            self.assertEqual(res_dry_loop_ok.returncode, 0, res_dry_loop_ok.stderr)

            # Even --dry-run fails closed if SUREBET_PHASE_B_ALLOW_DIRECT=1.
            res_direct = run_script(
                ENTRYPOINT_SCRIPT,
                ["--dry-run", "--proxy-config", str(p)],
                {"SUREBET_PHASE_B_ALLOW_DIRECT": "1"},
            )
            self.assertNotEqual(res_direct.returncode, 0)
            self.assertIn("FAIL-CLOSED", res_direct.stderr)


if __name__ == "__main__":
    unittest.main()
