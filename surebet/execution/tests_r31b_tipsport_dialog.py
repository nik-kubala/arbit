"""R31b focused unit tests: TipsportSK ClientMenu auth/balance + JS dialog handling."""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.execution.adapters.driver import ActiveCdpPageDriver, BrowserDriverError
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter
from surebet.execution.readers.cdp import ReadOnlyCdpPage


def _load_script(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeEl:
    def __init__(self, text: str = "", *, visible: bool = True, enabled: bool = True, attrs: dict | None = None):
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._attrs = dict(attrs or {})

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, name: str):
        return self._attrs.get(name)


class _FakeLocator:
    def __init__(self, els: list[_FakeEl]):
        self._els = els

    def count(self) -> int:
        return len(self._els)

    @property
    def first(self) -> _FakeEl:
        return self._els[0]

    def nth(self, idx: int) -> _FakeEl:
        return self._els[idx]


class _FakeProbePage:
    def __init__(self, url: str, mapping: dict[str, list[_FakeEl]]):
        self.url = url
        self._mapping = mapping

    def locator(self, sel: str) -> _FakeLocator:
        return _FakeLocator(self._mapping.get(sel, []))

    def content(self) -> str:
        return "<html><body></body></html>"

    def title(self) -> str:
        return "Tipsport"


class _FakeShellDriver:
    def __init__(self, url: str, mapping: dict[str, list[_FakeEl]]):
        self.url = url
        self._mapping = mapping

    def query_all(self, sel: str) -> list[_FakeEl]:
        return list(self._mapping.get(sel, []))

    def title(self) -> str:
        return "Tipsport"

    def readonly_page_view(self):
        class _V:
            url = self.url
            def title(self_v): return "Tipsport"
            def text(self_v): return ""
            def body_text(self_v): return ""
            def html(self_v): return "<html><body></body></html>"
            def query_all(self_v, s): return []
            def frames(self_v): return ()
            def response_meta(self_v): return {}
        return _V()


class _FakeTipsportCdpDriver(ActiveCdpPageDriver):
    def __init__(self, url: str, mapping: dict[str, list[_FakeEl]]):
        self._url = url
        self._mapping = mapping

    @property
    def url(self) -> str:
        return self._url

    def query_all(self, sel: str) -> list[_FakeEl]:
        return list(self._mapping.get(sel, []))


class _FakeCdpClient:
    def __init__(self, batches: list[list[dict]], *, fail_on_methods: set[str] | None = None, dismiss_exc: Exception | None = None):
        self._batches = list(batches)
        self._fail_on = set(fail_on_methods or ())
        self._dismiss_exc = dismiss_exc
        self.sent: list[tuple[str, dict | None]] = []

    def drain_events(self):
        return []

    def pump_events(self, duration: float = 0.1):
        if self._batches:
            return self._batches.pop(0)
        return []

    def send(self, method: str, params=None, *, session_id=None, timeout=None):
        self.sent.append((method, dict(params) if params else None))
        if method in self._fail_on:
            raise AssertionError(f"Should NOT call {method}")
        if method == "Page.navigate":
            return {"frameId": "F1"}
        if method == "Page.handleJavaScriptDialog":
            if self._dismiss_exc is not None:
                raise self._dismiss_exc
            return {}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "F1", "url": "https://tipkurz.etipos.sk/sk/top-zapasy"}}}
        return {}


class TestR31bTipsportAndJsDialogs(unittest.TestCase):
    def test_tipsport_client_menu_auth_and_balance_probe(self) -> None:
        psp = _load_script("_r31b_psp", "deploy/phase-b/readonly-pilot/bin/phaseb-session-probe")
        mapping = {
            'div[class*="ClientMenu-styled__Avatar"]': [_FakeEl("")],
            'a[href="/moj-ucet/vlozit-peniaze"]': [_FakeEl("Vložiť peniaze")],
            'span[class*="ClientMenu-styled__AccountState"]': [_FakeEl("12,34 €")],
            # Decoy body jackpot outside ClientMenu must never be read.
            "strong": [_FakeEl("99 999,00 €")],
        }
        page = _FakeProbePage("https://www.tipsport.sk/", mapping)
        self.assertTrue(psp._tipsport_account_visible(page))
        rep = psp._inspect_live_page_session(
            page,
            "TipsportSK",
            {"status": 200, "url": "https://www.tipsport.sk/"},
        )
        self.assertTrue(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_in")
        self.assertIn("tipsport:client_menu_account", rep["metadata"]["auth_markers"])
        self.assertEqual(rep["metadata"]["balance_minor"], 1234)
        self.assertNotIn("12,34", str(rep["metadata"]["auth_markers"]))
        self.assertNotIn("12.34", str(rep["reason"]))

        # Hidden avatar must not authenticate.
        mapping_hidden = dict(mapping)
        mapping_hidden['div[class*="ClientMenu-styled__Avatar"]'] = [_FakeEl("", visible=False)]
        self.assertFalse(psp._tipsport_account_visible(_FakeProbePage("https://www.tipsport.sk/", mapping_hidden)))

    def test_tipsport_client_menu_exec_broker_shell_and_adapter(self) -> None:
        eb = _load_script("_r31b_eb", "deploy/phase-b/pilot-broker/phaseb-exec-broker")
        mapping = {
            'div[class*="ClientMenu-styled__Avatar"]': [_FakeEl("")],
            'a[href="/moj-ucet/vlozit-peniaze"]': [_FakeEl("Vložiť peniaze")],
            'span[class*="ClientMenu-styled__AccountState"]': [_FakeEl("50,00 €")],
            "strong": [_FakeEl("88 888,00 €")],
        }
        drv = _FakeShellDriver("https://www.tipsport.sk/", mapping)
        res = eb._check_tier23_shell_session_health(
            "TipsportSK",
            drv,
            None,
            {"status": 200, "url": "https://www.tipsport.sk/"},
        )
        self.assertTrue(res.logged_in)
        self.assertEqual(res.balance_minor, 5000)

        ad_drv = _FakeTipsportCdpDriver("https://www.tipsport.sk/kurzy/zapas/a-b/12345", mapping)
        ad = TipsportDryRunAdapter(ad_drv)
        ad._event_id = "12345"
        logged_in, cents, bal_text, _sel = ad._read_logged_in_and_balance()
        self.assertTrue(logged_in)
        self.assertEqual(cents, 5000)
        self.assertIsNone(bal_text)

    def test_expiry_dialog_before_http_response_is_an_unconfirmed_load(self):
        client = _FakeCdpClient(batches=[[{"method": "Page.javascriptDialogOpening",
                                          "params": {"type": "alert", "message": "Session expired"}}]])
        page = ReadOnlyCdpPage(client, session_id="S1", target_id="T1")
        client._fail_on = {"Page.getFrameTree"}
        url = "https://tipkurz.etipos.sk/sk/top-zapasy"
        meta = page.goto(url, timeout_ms=3000)
        self.assertIsNone(meta["status"])
        self.assertTrue(meta["javascript_dialog"]["logged_out_alert"])
        probe = _load_script("_r31b_no_response", "deploy/phase-b/readonly-pilot/bin/phaseb-session-probe")
        result = probe._inspect_live_page_session(_FakeProbePage(url, {}), "Tipos", meta)
        self.assertEqual((result["status"], result["reason"]), ("needs_attention", "javascript_dialog_blocking"))
        self.assertFalse(result["logged_in"] or result["guest_detected"])
        self.assertEqual(result["gate"]["kind"], "session_expiry_unconfirmed")
        self.assertTrue(result["gate"]["blocked"])
        self.assertFalse(result["gate"].get("transient"))

    def test_expiry_preserves_stronger_stops_and_transient_controls(self):
        probe = _load_script("_r31b_priority", "deploy/phase-b/readonly-pilot/bin/phaseb-session-probe")
        url = "https://www.tipsport.sk/"
        meta = {"url": url, "status": None, "javascript_dialog": {"logged_out_alert": True}}
        for extra, nodes, expected in (
            ({"url": "https://other.invalid/"}, {}, "unexpected_origin"),
            ({"redirect_chain": [{"url": url, "location": "/logout-rg"}]}, {}, "logout_rg"),
            ({"headers": {"cf-mitigated": "challenge"}}, {}, "cloudflare_waf"),
            ({}, {".g-recaptcha": [_FakeEl()]}, "captcha"),
            ({"status": 403}, {}, "http_403_forbidden"),
            ({"status": 503}, {}, "http_5xx"),
            ({"javascript_dialog": {"logged_out_alert": False}}, {}, "main_document_load_failed"),
            ({"javascript_dialog": None}, {}, "main_document_load_failed"),
        ):
            with self.subTest(expected=expected):
                result = probe._inspect_live_page_session(_FakeProbePage(url, nodes), "TipsportSK", {**meta, **extra})
                self.assertFalse(result["logged_in"] or result["guest_detected"])
                self.assertEqual(result["gate"]["kind"], expected)
                self.assertEqual(bool(result["gate"].get("transient")), expected in ("main_document_load_failed", "http_5xx"))

    def test_expiry_before_response_alerts_once_without_relogin(self):
        from .pilot_session_keeper import MAX_INCONCLUSIVE_CHECKS, PilotSessionKeeper
        from .pilot_store import PilotStore
        from .tests_r34c import IN, NOW, _Bridge

        probe = _load_script("_r31b_probe", "deploy/phase-b/readonly-pilot/bin/phaseb-session-probe")
        vnc = _load_script("_r31b_vnc", "deploy/phase-b/readonly-pilot/bin/vnc-login-profile")
        url, book = "https://www.tipsport.sk/", "TipsportSK"
        client = _FakeCdpClient([[{"method": "Page.javascriptDialogOpening",
                                   "params": {"type": "alert", "message": "Session expired"}}]])
        meta = ReadOnlyCdpPage(client, session_id="S1", target_id="T1").goto(url, timeout_ms=3000)
        report = probe._inspect_live_page_session(_FakeProbePage(url, {}), book, meta)
        for via, reply in (("probe", report), ("check-session", vnc._evaluate_probe_report_session(report, book))):
            now = NOW
            with self.subTest(via=via), PilotStore(":memory:", clock=lambda: now) as store:
                store.update_config({"auto_keepalive_enabled": True, "auto_relogin_enabled": True})
                store.update_session_state(book, {**IN, "last_checked_at": now - 8000})
                self.assertTrue(store.get_session(book).logged_in)
                bridge, alerts = _Bridge(reply), []

                def notify(**kwargs):
                    alerts.append(kwargs["reason"])
                    return SimpleNamespace(ok=True)

                keeper = PilotSessionKeeper(store, bridge, clock=lambda: now, sleep_fn=lambda _: None,
                                            telegram_notifier=SimpleNamespace(notify_session_vnc_required=notify))
                for _ in range(MAX_INCONCLUSIVE_CHECKS + 2):
                    keeper.run_cycle(bookmakers=(book,))
                    session = store.get_session(book)
                    self.assertEqual((session.logged_in, len(alerts), bridge.relogins), (False, 1, 0))
                    self.assertTrue(session.needs_attention and session.manual_vnc_required)
                    self.assertEqual(session.status.value, "needs_attention")
                    self.assertEqual(session.auto_login_hold, "session_expiry_unconfirmed")
                    now += 3601
                self.assertGreaterEqual(bridge.seen, 1)
                self.assertEqual(alerts, ["session_expiry_unconfirmed"])

    def test_active_cdp_retains_only_expiry_flag_before_response(self):
        client = _FakeCdpClient([[{"method": "Page.javascriptDialogOpening",
                                   "params": {"type": "alert", "message": "Session expired: test_marker"}},
                                  {"method": "Page.loadEventFired"}]])
        meta = ActiveCdpPageDriver(client, session_id="S1").goto(
            "https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000).to_response_meta()
        self.assertIsNone(meta["status"])
        self.assertEqual(meta.get("javascript_dialog"), {"logged_out_alert": True})
        self.assertNotIn("test_marker", str(meta))

    def test_readonly_cdp_goto_detects_logout_alert_without_get_frame_tree_or_text_leak(self) -> None:
        # Case 1: alert arrives during main loop.
        secret_msg = "Došlo k automatickému odhláseniu z dôvodu vypršania limitu user=secret_tok_99"
        client = _FakeCdpClient(
            batches=[[{"method": "Network.responseReceived",
                       "params": {"type": "Document", "frameId": "F1", "response": {"status": 200}}},
                      {"method": "Page.javascriptDialogOpening", "params": {"type": "alert", "message": secret_msg}}]],
        )
        page = ReadOnlyCdpPage(client, session_id="S1", target_id="T1")
        client.sent.clear()
        client._fail_on = {"Page.getFrameTree"}
        meta = page.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(meta["javascript_dialog"], {"type": "alert", "logged_out_alert": True})
        self.assertNotIn("secret_tok_99", str(meta))

        psp = _load_script("_r31b_psp2", "deploy/phase-b/readonly-pilot/bin/phaseb-session-probe")
        rep = psp._inspect_live_page_session(_FakeProbePage("https://tipkurz.etipos.sk/", {}), "Tipos", meta)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_out")
        self.assertEqual(rep["metadata"]["guest_markers"], ["js_alert:session_expired"])
        self.assertIsNone(rep["metadata"]["balance_minor"])
        self.assertFalse(rep["gate"]["blocked"])

        # Case 2: alert arrives during post-loadEventFired settle pump (exact live Tipos timing!).
        client2 = _FakeCdpClient(
            batches=[
                [{"method": "Page.loadEventFired", "params": {}}],
                [{"method": "Page.javascriptDialogOpening", "params": {"type": "alert", "message": secret_msg}}],
            ],
        )
        page2 = ReadOnlyCdpPage(client2, session_id="S1", target_id="T1")
        client2.sent.clear()
        client2._fail_on = {"Page.getFrameTree"}
        meta2 = page2.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(meta2["javascript_dialog"], {"type": "alert", "logged_out_alert": True})
        self.assertNotIn("secret_tok_99", str(meta2))

        # Case 3: non-logout dialog -> needs_attention javascript_dialog_blocking.
        rep3 = psp._inspect_live_page_session(
            _FakeProbePage("https://tipkurz.etipos.sk/", {}),
            "Tipos",
            {"status": 200, "url": "https://tipkurz.etipos.sk/", "javascript_dialog": {"type": "confirm", "logged_out_alert": False}},
        )
        self.assertEqual(rep3["status"], "needs_attention")
        self.assertEqual(rep3["reason"], "javascript_dialog_blocking")
        self.assertFalse(rep3["logged_in"])

    def test_active_cdp_driver_dismisses_alert_and_blocks_confirm(self) -> None:
        # Alert -> dismissed via handleJavaScriptDialog(accept=False), finishes load.
        c_alert = _FakeCdpClient(
            batches=[
                [
                    {"method": "Page.javascriptDialogOpening", "params": {"type": "alert", "message": "auto logout"}},
                    {"method": "Page.loadEventFired", "params": {}},
                ]
            ]
        )
        drv = ActiveCdpPageDriver(c_alert, session_id="S1")
        resp = drv.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(resp.error_text, "")
        self.assertIn(("Page.handleJavaScriptDialog", {"accept": False}), c_alert.sent)

        # Non-alert confirm -> abort immediately, skip Page.getFrameTree.
        c_confirm = _FakeCdpClient(
            batches=[[{"method": "Page.javascriptDialogOpening", "params": {"type": "confirm", "message": "x"}}]],
            fail_on_methods={"Page.getFrameTree", "Page.handleJavaScriptDialog"},
        )
        drv2 = ActiveCdpPageDriver(c_confirm, session_id="S1")
        resp2 = drv2.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(resp2.error_text, "javascript_dialog_blocking")

        # Unexpected dismiss failure -> abort cleanly without Page.getFrameTree.
        c_err = _FakeCdpClient(
            batches=[[{"method": "Page.javascriptDialogOpening", "params": {"type": "alert", "message": "x"}}]],
            fail_on_methods={"Page.getFrameTree"},
            dismiss_exc=RuntimeError("boom"),
        )
        drv3 = ActiveCdpPageDriver(c_err, session_id="S1")
        resp3 = drv3.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(resp3.error_text, "javascript_dialog_blocking")

        # BrowserDriverError (already closed dialog) is tolerated cleanly.
        c_closed = _FakeCdpClient(
            batches=[
                [
                    {"method": "Page.javascriptDialogOpening", "params": {"type": "alert", "message": "x"}},
                    {"method": "Page.loadEventFired", "params": {}},
                ]
            ],
            dismiss_exc=BrowserDriverError("No dialog is showing"),
        )
        drv4 = ActiveCdpPageDriver(c_closed, session_id="S1")
        resp4 = drv4.goto("https://tipkurz.etipos.sk/sk/top-zapasy", timeout_ms=3000)
        self.assertEqual(resp4.error_text, "")


if __name__ == "__main__":
    unittest.main()
