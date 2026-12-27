"""Offline: skutočný launcher, náhrady iba pre systémové príkazy a binárky prehliadačov."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parent / "bin" / "surebet-browser"
SHELL = "chromium-headless-shell"


class BrowserLauncher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stub("mkdir", "exit 0")  # žiadny prístup k profilom
        self.stub("unshare", 'test "$*" = "-U true" && exit "${USERNS_RC:-0}"')
        self.stub("systemctl", """
            case "$*" in *surebet-server-vnc@prematch.service) echo "${VNC_STATE:-inactive}";; *) exit 1;; esac
        """)
        for binary in ("chromium", SHELL):
            self.stub(binary, """
                echo "${0##*/}"
                for arg do
                    case "$arg" in
                        --user-data-dir=*|--remote-debugging-port=*|--window-size=*|--disk-cache-size=*|about:blank)
                            echo "$arg";;
                        --no-sandbox*|--disable-*-sandbox*|--load-extension=*) exit 7;;
                    esac
                done
            """)

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    def launch(self, instance="prematch", **overrides):
        env = dict(PATH=f"{self.root}:{os.environ['PATH']}", XVFB_DISPLAY="42",
                   BROWSER_CDP_PORT="9223", BROWSER_BIN=str(self.root / "chromium"),
                   PREMATCH_HEADLESS_SHELL_BIN=str(self.root / SHELL))
        return subprocess.run([LAUNCHER, instance], env={**env, **overrides}, cwd=self.root,
                              text=True, capture_output=True, timeout=5)

    def browser(self, result, name, profile):
        self.assertEqual(result.returncode, 0)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], name)
        self.assertIn(f"--user-data-dir=/var/lib/surebet-server/profiles/{profile}/chromium", lines)
        self.assertEqual(lines[-1], "about:blank")

    def test_prematch_default_and_explicit_full(self):
        for config in ({}, {"PREMATCH_BROWSER": "chromium"}):
            self.browser(self.launch(**config), "chromium", "prematch/controlled")

    def test_shell_gets_separate_profile_and_same_cdp_and_cache_arguments(self):
        result = self.launch(PREMATCH_BROWSER=SHELL, BROWSER_CACHE_BYTES="65536")
        self.browser(result, SHELL, "prematch/controlled-shell")
        self.assertIn("--remote-debugging-port=9223", result.stdout)
        self.assertIn("--disk-cache-size=65536", result.stdout)
        self.assertIn("--window-size=1280,1000", result.stdout)

    def test_other_profiles_ignore_prematch_choice(self):
        for instance in ("bet365", "tipsport-live", "phase-b", "prematch-manual"):
            with self.subTest(instance=instance):
                self.browser(self.launch(instance, PREMATCH_BROWSER=SHELL), "chromium", instance)

    def test_generic_bin_cannot_select_shell_for_another_profile(self):
        alias = self.root / "browser"
        alias.symlink_to(self.root / SHELL)
        for path in (self.root / SHELL, alias):
            result = self.launch("bet365", BROWSER_BIN=str(path))
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)

    def test_unavailable_binary_or_unknown_mode_falls_back_visibly(self):
        (self.root / SHELL).chmod(0o600)
        self.stub("other", "exit 17")
        for config in ({"PREMATCH_BROWSER": "unknown"}, {"PREMATCH_BROWSER": SHELL},
                       {"PREMATCH_BROWSER": SHELL, "PREMATCH_HEADLESS_SHELL_BIN": str(self.root / "other")},
                       {"PREMATCH_BROWSER": SHELL, "PREMATCH_HEADLESS_SHELL_BIN": "/missing/chromium-headless-shell"}):
            result = self.launch(**config)
            self.browser(result, "chromium", "prematch/controlled")
            self.assertIn("fallback", result.stderr)

    def test_vnc_or_missing_cdp_requires_full_browser(self):
        for config in ({"VNC_STATE": "active"}, {"VNC_STATE": "activating"},
                       {"VNC_STATE": "unknown"}, {"BROWSER_CDP_PORT": "0"}):
            result = self.launch(PREMATCH_BROWSER=SHELL, **config)
            self.browser(result, "chromium", "prematch/controlled")
            self.assertIn("fallback", result.stderr)

    def test_prematch_restrictions_apply_to_both_modes(self):
        for mode in ("chromium", SHELL):
            for config in ({"BROWSER_START_URL": "about:version"}, {"BROWSER_EXTRA_FLAGS": "--debug"},
                           {"BROWSER_EXTENSION": "extension"}, {"USERNS_RC": "1"}):
                with self.subTest(mode=mode, config=config):
                    result = self.launch(PREMATCH_BROWSER=mode, **config)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout)

    def test_existing_extra_flag_checks_remain_in_force(self):
        result = self.launch("tipsport-live", BROWSER_EXTRA_FLAGS="--debug --no-sandbox")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)


if __name__ == "__main__":
    unittest.main()
