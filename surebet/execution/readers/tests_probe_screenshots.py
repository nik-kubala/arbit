"""Verify screenshot policy without a browser, outbound connection or page content."""
import base64
import contextlib
import io
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from . import cli
from .cdp import ReadOnlyCdpPage
from .models import AccessGateKind, AccessGateVerdict, ReadOnlyProbeReport


class ProbeScreenshots(unittest.TestCase):
    def _run_fixture(self, backend, gate, output):
        url = "http://localhost/fixture"
        report = ReadOnlyProbeReport(bookmaker="FortunaSK", page_url=url, observed_at=1, gate=gate)
        page = MagicMock(url=url)
        if backend == "cdp":
            page.goto.return_value = {"url": url, "status": 200, "redirect_chain": []}
            # Use the real CDP screenshot writer with an in-memory protocol response.
            client = MagicMock()
            client.send.return_value = {"data": base64.b64encode(b"fixture").decode("ascii")}
            page.screenshot.side_effect = ReadOnlyCdpPage(client, target_id="test", session_id="test").screenshot
        else:
            page.goto.return_value = SimpleNamespace(url=url, status=200, headers={}, request=None)
            page.screenshot.return_value = b"fixture"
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
        self.assertEqual(json.loads(stdout.getvalue())["gate"]["blocked"], gate.blocked)
        return page

    def test_blocked_gate_never_calls_screenshot_for_either_backend(self):
        for gate in (
            AccessGateVerdict(blocked=True, kind=AccessGateKind.LOGIN_REQUIRED),
            AccessGateVerdict(blocked=True, kind=AccessGateKind.NONE),
            AccessGateVerdict(blocked=False, kind=AccessGateKind.FRAME_AMBIGUOUS),
        ):
            for backend in ("cdp", "playwright"):
                with self.subTest(backend=backend, gate=gate.kind, blocked=gate.blocked), \
                        tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "probe.png"
                    page = self._run_fixture(backend, gate, output)
                    page.screenshot.assert_not_called()
                    self.assertFalse(output.exists())

    def test_clear_synthetic_fixture_writes_private_output_for_either_backend(self):
        for backend in ("cdp", "playwright"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "probe.png"
                page = self._run_fixture(backend, AccessGateVerdict(blocked=False), output)
                page.screenshot.assert_called_once()
                self.assertEqual(output.read_bytes(), b"fixture")
                self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

    def test_non_fixture_cannot_capture_before_relay_verdict(self):
        route = MagicMock()
        relay = MagicMock()
        relay.port = 1
        clear = ReadOnlyProbeReport(
            bookmaker="FortunaSK", page_url="http://localhost/fixture",
            observed_at=1, gate=AccessGateVerdict(blocked=False),
        )
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(cli, "load_and_validate_proxy_route", return_value=route), \
                patch.object(cli, "preflight_proxy_tcp"), \
                patch.object(cli, "_load_prefill_relay", return_value=lambda *_: contextlib.nullcontext(relay)), \
                patch.object(cli, "_run_cdp_probe", return_value=clear) as cdp, \
                patch.object(cli, "_run_playwright_probe", return_value=clear) as playwright, \
                contextlib.redirect_stderr(io.StringIO()):
            for backend, probe in (("cdp", cdp), ("playwright", playwright)):
                for failed in (False, True):
                    with self.subTest(backend=backend, failed=failed), \
                            contextlib.redirect_stdout(io.StringIO()) as stdout:
                        relay.failed.is_set.return_value = failed
                        probe.reset_mock()
                        rc = cli.main([
                            "--bookmaker", "FortunaSK", "--proxy-config", "fixture", "--backend", backend,
                            "--screenshot-out", str(Path(tmp) / "probe.png"),
                        ], env={"PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1"})
                        self.assertEqual(rc, 2 if failed else 0)
                        self.assertEqual(json.loads(stdout.getvalue())["gate"]["blocked"], failed)
                        probe.assert_called_once()
                        self.assertIsNone(probe.call_args.kwargs["screenshot_out"])
