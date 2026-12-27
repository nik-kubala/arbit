"""Verify screenshot policy without a browser, outbound connection or page content."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from . import cli
from .models import AccessGateKind, AccessGateVerdict, ReadOnlyProbeReport


class ProbeScreenshots(unittest.TestCase):
    def test_blocked_gate_never_calls_screenshot_for_either_backend(self):
        url = "http://localhost/fixture"
        gate = AccessGateVerdict(blocked=True, kind=AccessGateKind.LOGIN_REQUIRED)
        report = ReadOnlyProbeReport(bookmaker="FortunaSK", page_url=url, observed_at=1, gate=gate)
        for backend in ("cdp", "playwright"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp:
                page = MagicMock()
                page.screenshot.return_value = b"fixture"
                output = Path(tmp) / "probe.png"
                pw = MagicMock()
                browser = pw.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
                browser.new_context.return_value.new_page.return_value = page
                with patch.dict("sys.modules", {"playwright.sync_api": pw}), \
                        patch.object(cli, "detect_chrome_binary", return_value=None), \
                        patch.object(cli, "launch_readonly_cdp_browser", return_value=contextlib.nullcontext(page)), \
                        patch.object(cli, "probe_readonly_page", return_value=report), \
                        contextlib.redirect_stdout(io.StringIO()) as stdout:
                    rc = cli.main([
                        "--offline-fixture", "--url", url, "--bookmaker", "FortunaSK",
                        "--backend", backend, "--screenshot-out", str(output),
                    ], env={"PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1"})
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(stdout.getvalue())["gate"]["blocked"])
                self.assertFalse(page.screenshot.called)
                self.assertFalse(output.exists())

    def test_non_fixture_cannot_capture_before_relay_verdict(self):
        route = MagicMock()
        relay = MagicMock()
        relay.port = 1
        relay.failed.is_set.return_value = True
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(cli, "load_and_validate_proxy_route", return_value=route), \
                patch.object(cli, "preflight_proxy_tcp"), \
                patch.object(cli, "_load_prefill_relay", return_value=lambda *_: contextlib.nullcontext(relay)), \
                patch.object(cli, "_run_cdp_probe") as probe, \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main([
                "--bookmaker", "FortunaSK", "--proxy-config", "fixture", "--backend", "cdp",
                "--screenshot-out", str(Path(tmp) / "probe.png"),
            ], env={"PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1"})
        self.assertEqual(rc, 2)
        self.assertTrue(json.loads(stdout.getvalue())["gate"]["blocked"])
        self.assertIsNone(probe.call_args.kwargs["screenshot_out"])
