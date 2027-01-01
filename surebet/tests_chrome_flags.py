"""Exercise the actual launch paths with synthetic profiles, stopping before process creation."""
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from .execution.readers import cdp, cli


FLAG = "--use-mock-keychain"
PLATFORMS = ("darwin", "linux", "win32")
ROOT = Path(__file__).resolve().parents[1]


class _Launch(BaseException):
    """Stop at Popen even for CLIs that handle Exception and return a status."""


class ChromeFlags(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.root / "profile"
        self.profile.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {
            "PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1", "DISPLAY": ":test",
        }, clear=True))
        self.enterContext(patch.object(cdp, "detect_chrome_binary", return_value="synthetic"))
        # The Popen sentinel exits before CDP can take ownership of its temporary profile.
        temporary = tempfile.TemporaryDirectory

        def owned_directory(*args, **kwargs):
            directory = temporary(*args, **kwargs)
            self.addCleanup(directory.cleanup)
            return directory

        self.enterContext(patch.object(tempfile, "TemporaryDirectory", owned_directory))

    def test_explicit_and_default_platform(self):
        from .chrome_flags import chrome_keychain_args
        for platform in PLATFORMS:
            with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                expected = [FLAG] if platform == "darwin" else []
                self.assertEqual(chrome_keychain_args(), expected)
                self.assertEqual(chrome_keychain_args(platform), expected)

    @contextmanager
    def launch(self, platform, *, isolated=True):
        with patch.object(sys, "platform", platform), patch("subprocess.Popen", side_effect=_Launch) as start:
            with self.assertRaises(_Launch):
                yield
        self.assertEqual(start.call_count, 1)
        args = start.call_args.args[0]
        self.assertTrue(args[0] == "synthetic")
        self.assertEqual(args.count(FLAG), int(platform == "darwin" and isolated))

    def test_ephemeral_cdp_and_explicit_private_profile(self):
        for platform in PLATFORMS:
            for profile in (None, self.profile):
                with self.subTest(platform=platform, temporary=profile is None):
                    with self.launch(platform, isolated=profile is None):
                        with cdp.launch_readonly_cdp_browser(cdp_port=0, user_data_dir=profile):
                            self.fail("unexpected browser")

    def test_offline_cli_ephemeral_and_reused_profile(self):
        for platform in PLATFORMS:
            for n in range(3):
                with self.subTest(platform=platform, run=n), self.launch(platform):
                    cli.main(["--backend", "cdp", "--bookmaker", "TipsportSK", "--cdp-port", "0",
                              "--offline-fixture", "--url", "http://127.0.0.1/",
                              *(["--profiles-root", str(self.root)] if n else [])])

    def test_playwright_keeps_defaults_without_extra_switch(self):
        for platform in PLATFORMS:
            for persistent in (False, True):
                with self.subTest(platform=platform, persistent=persistent), patch.object(sys, "platform", platform), \
                        patch("playwright.sync_api.sync_playwright") as driver, \
                        patch.object(cli, "detect_chrome_binary", return_value="synthetic"):
                    chromium = driver.return_value.__enter__.return_value.chromium
                    start = chromium.launch_persistent_context if persistent else chromium.launch
                    start.side_effect = _Launch
                    with self.assertRaises(_Launch):
                        cli.main(["--backend", "playwright", "--bookmaker", "TipsportSK",
                                  "--offline-fixture", "--url", "http://127.0.0.1/",
                                  *(["--user-data-dir", str(self.profile)] if persistent else [])])
                    self.assertFalse(start.call_args.kwargs.get("ignore_default_args"))
                    self.assertEqual(start.call_args.kwargs["args"].count(FLAG), 0)

    def test_session_probe_and_relogin_only_in_offline_mode(self):
        for script, loader, extra in (
            ("readonly-pilot/bin/phaseb-session-probe", "_load_and_verify_proxy_route", []),
            ("pilot-broker/phaseb-session-relogin", "_load_proxy_route_fail_closed", ["--action", "keepalive"]),
        ):
            main = runpy.run_path(str(ROOT / "deploy/phase-b" / script))["main"]
            with patch.dict(main.__globals__, {
                loader: Mock(return_value={"mode": "direct"}),
                "_detect_chrome_binary": Mock(return_value="synthetic"),
                "_verify_cpu_psi": Mock(), "_verify_meminfo": Mock(),
            }):
                for platform in PLATFORMS:
                    for offline in (False, True):
                        url = "http://127.0.0.1/" if offline else "https://fixture.invalid/"
                        with self.subTest(script=script, platform=platform, offline=offline), \
                                self.launch(platform, isolated=offline):
                            main(["--bookmaker", "TipsportSK", "--url", url, "--cdp-port", "0",
                                  "--user-data-dir", str(self.profile), "--lock-file", str(self.root / "lock"),
                                  *extra, *(["--offline-fixture"] if offline else [])])

    def test_direct_temporary_chromium_fixtures(self):
        from .execution import tests_pilot_session_resilience as sessions
        from .execution.adapters import tests_adapters as adapters
        for platform in PLATFORMS:
            fixture = sessions.TestOfflineChromiumSessionResilienceE2E()
            fixture.tmp = self.root / platform
            fixture.state = Mock()
            fixture.chrome_bin = "synthetic"
            with self.subTest(platform=platform, fixture="audit"), self.launch(platform):
                fixture.test_e2e_autofill_relogin_wire_audit_never_receives_password_over_cdp()
            with self.subTest(platform=platform, fixture="target"), self.launch(platform), \
                    patch.object(adapters, "_find_chrome", return_value="synthetic"), \
                    patch.object(tempfile, "mkdtemp", return_value=str(self.profile)):
                adapters.TestRealChromiumHitTarget()._launch()


if __name__ == "__main__":
    unittest.main()
