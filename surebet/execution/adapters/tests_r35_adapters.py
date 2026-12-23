"""R35 adapter regressions: Fortuna odds-scroll retry + cover diagnostics, MonacoBet Script-403 frame rule and warm account poll."""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.execution.adapters import FortunaSKAdapter
from surebet.execution.adapters import tests_r34a2_monacobet as shell
from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.driver import (
    ActiveCdpClient,
    ActiveCdpElement,
    BoundingBox,
    BrowserDriverError,
    ElementClickInterceptedError,
)
from surebet.execution.adapters.fortuna import _dismiss_context
from surebet.execution.adapters.monacobet import (
    MonacoBetDryRunAdapter,
    _MonacoFrame,
    _MONACOBET_LOGIN_TOGGLE,
    _MONACOBET_PLAYER_TOGGLE,
    _MONACOBET_USER_ICON,
)
from surebet.execution.adapters.nike import NikeSKAdapter
from surebet.execution.adapters.synottip import SynottipDryRunAdapter
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter
from surebet.execution.adapters.tipos import TiposDryRunAdapter
from surebet.execution.adapters.tipos import _JS_UNSUPPORTED
from surebet.execution.adapters.tests_adapters import _build_fortuna_match_driver
from surebet.execution.adapters.tests_r27_dryrun_adapters import _FakeCdpClient, _FakeCdpDriver, _FakeEl

MATCH_URL = "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav"
PORTAL = "https://kurzy.monacobet.sk/kurzy"
OOPIF_URL = "https://ibet-monaco.dualsoft.bet/sport-betting/highlights"
DETAIL_URL = "https://ibet-monaco.dualsoft.bet/sport-betting/match?matchCode=123"


def _occluded(cx=100, cy=50):
    return ElementClickInterceptedError(
        f"Hit-target validation failed at center ({cx},{cy}): occluded",
        reason="occluded", cx=cx, cy=cy,
        occluder={"tag": "div", "class_tokens": []},
        portal={"present": False},
        close={"present": False},
    )


class _FakeCdpPage:
    """Minimal CDP page behind a real ActiveCdpElement; dispatches on the JS body."""

    def __init__(self, reply=None, on_scroll=None):
        self._document = object()
        self.reply = reply
        self.on_scroll = on_scroll
        self.calls = []

    def _send(self, method, params=None, *, timeout=None):
        self.calls.append(method)
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "obj-1"}}
        if method == "Runtime.callFunctionOn":
            fn = (params or {}).get("functionDeclaration") or ""
            if "elementFromPoint" in fn:
                return {"result": {"value": self.reply}}
            if "scrollBy" in fn and self.on_scroll is not None:
                self.on_scroll()
            return {"result": {"value": None}}
        return {}


def _cdp_element(page, attrs=None):
    el = ActiveCdpElement(page, 1)
    el.get_attribute = lambda name: (attrs or {}).get(name)
    el.is_visible = lambda: True
    el.is_enabled = lambda: True
    el.bounding_box = lambda: BoundingBox(20.0, 20.0, 40.0, 20.0)
    el.scroll_into_view = lambda: None
    el.dispose_hit_proof = lambda: None
    return el


class TestFortunaOddsScrollRetry(unittest.TestCase):
    def _prepare(self, adapter):
        return adapter.prepare_leg(
            MATCH_URL, "Zápas", "Slovan", 5, Decimal("2.10"),
            selection_id="ufo:opt:m1-k1-1", market_id="ufo:mkt:m1-k1", leg="LEG1")

    def test_covered_odds_button_clicked_exactly_once_after_one_scroll(self):
        drv, state = _build_fortuna_match_driver()
        btn = state["pick_btn"]
        btn.attrs["class"] = "odds-button"
        moved = {"n": 0}

        def hit():
            if not moved["n"]:
                raise _occluded()

        btn.assert_hit_target = hit
        btn.scroll_into_view = lambda: moved.__setitem__("n", moved["n"] + 1)
        adapter = FortunaSKAdapter(drv)
        scrolls = []
        original = adapter._scroll_odds_button
        adapter._scroll_odds_button = lambda el: (scrolls.append(1), original(el))[1]
        result = self._prepare(adapter)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(len(scrolls), 1)
        self.assertEqual(state["selection_clicks"], 1)
        self.assertEqual(btn.click_count, 1)

    def test_odds_button_that_stays_covered_is_never_clicked(self):
        drv, state = _build_fortuna_match_driver()
        btn = state["pick_btn"]
        btn.attrs["class"] = "odds-button"

        def hit():
            raise _occluded()

        btn.assert_hit_target = hit
        adapter = FortunaSKAdapter(drv)
        scrolls = []
        original = adapter._scroll_odds_button
        adapter._scroll_odds_button = lambda el: (scrolls.append(1), original(el))[1]
        result = self._prepare(adapter)
        self.assertFalse(result.ready)
        self.assertEqual(len(scrolls), 1)
        self.assertEqual(state["selection_clicks"], 0)
        self.assertEqual(btn.click_count, 0)

    def test_stake_and_submit_paths_do_not_scroll_odds(self):
        drv, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(drv)
        scrolls = []
        original = adapter._scroll_odds_button
        adapter._scroll_odds_button = lambda el: (scrolls.append(1), original(el))[1]
        result = self._prepare(adapter)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(scrolls, [])


class TestCoverReadMeta(unittest.TestCase):
    def _adapter(self):
        drv, _ = _build_fortuna_match_driver()
        return FortunaSKAdapter(drv)

    def _meta(self, adapter, page, el=None):
        adapter._last_hit_refused_el = el if el is not None else _cdp_element(page)
        adapter._last_hit_error = _occluded()
        return adapter._occlusion_meta(selector=None)

    def test_cover_named_by_tag_position_zindex(self):
        page = _FakeCdpPage({
            "cover": {"tag": "div", "classes": ["sticky-cover", "promo"], "position": "fixed", "z_index": "5"},
            "anchor": {"tag": "header", "classes": ["top-bar"], "position": "sticky", "z_index": "10"},
            "is_target": False,
        })
        meta = self._meta(self._adapter(), page)
        self.assertEqual(meta["cover"], {"tag": "div", "position": "fixed", "z_index": "5"})
        self.assertEqual(meta["cover_anchor"], {"tag": "header", "position": "sticky", "z_index": "10"})
        self.assertIs(meta["cover_is_target"], False)
        self.assertEqual(meta["hit_reason"], "occluded")

    def test_cover_read_never_leaks_classes_text_ids_or_attribute_values(self):
        page = _FakeCdpPage({
            "cover": {"tag": "div", "classes": ["ok-token", "bad token!", "x" * 100, 123, None],
                      "position": "fixed", "z_index": "5",
                      "text": "secret balance 100 EUR", "id": "private-id", "data_test": "private",
                      "innerText": "user@example.com", "url": "https://evil.example/"},
            "anchor": {"tag": "div", "classes": ["anchor"], "position": "fixed", "z_index": "1",
                       "text": "another secret"},
            "is_target": False,
        })
        meta = self._meta(self._adapter(), page)
        self.assertEqual(meta["cover"], {"tag": "div", "position": "fixed", "z_index": "5"})
        self.assertEqual(meta["cover_anchor"], {"tag": "div", "position": "fixed", "z_index": "1"})
        blob = repr(meta)
        for secret in ("ok-token", "sticky-cover", "bad token", "secret balance", "private-id",
                       "user@example.com", "evil.example", "another secret"):
            self.assertNotIn(secret, blob)

    def test_cover_read_failure_records_nulls_and_keeps_refusal(self):
        class BrokenPage(_FakeCdpPage):
            def _send(self, method, params=None, *, timeout=None):
                raise BrowserDriverError("transport down")

        adapter = self._adapter()
        meta = self._meta(adapter, BrokenPage())
        self.assertIsNone(meta["cover"])
        self.assertIsNone(meta["cover_anchor"])
        self.assertIsNone(meta["cover_is_target"])
        self.assertEqual(meta["hit_reason"], "occluded")
        self.assertEqual((meta["cx"], meta["cy"]), (100, 50))

    def test_point_now_hitting_target_records_cover_is_target(self):
        page = _FakeCdpPage({"cover": None, "anchor": None, "is_target": True})
        meta = self._meta(self._adapter(), page)
        self.assertIsNone(meta["cover"])
        self.assertIsNone(meta["cover_anchor"])
        self.assertIs(meta["cover_is_target"], True)

    def test_non_cdp_refused_element_records_null_cover(self):
        drv, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(drv)
        adapter._last_hit_refused_el = state["pick_btn"]
        adapter._last_hit_error = _occluded()
        meta = adapter._occlusion_meta(selector=None)
        self.assertIsNone(meta["cover"])
        self.assertIsNone(meta["cover_is_target"])

    def test_blocked_odds_flow_names_cover_in_audit_meta(self):
        drv, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(drv)
        page = _FakeCdpPage({
            "cover": {"tag": "div", "classes": ["unnamed-cover"], "position": "fixed", "z_index": "3"},
            "anchor": {"tag": "div", "classes": ["unnamed-cover"], "position": "fixed", "z_index": "3"},
            "is_target": False,
        })
        el = _cdp_element(page, attrs={"class": "odds-button", "data-id": "ufo:opt:m1-k1-1"})

        def hit():
            raise _occluded()

        el.assert_hit_target = hit
        token = _dismiss_context.set((adapter, None, "LEG1", "PREPARE", []))
        try:
            xy, err = adapter._prepare_click_target(el)
        finally:
            _dismiss_context.reset(token)
        self.assertIsNone(xy)
        self.assertIsNotNone(err)
        meta = adapter._occlusion_meta(selector="button.odds-button")
        self.assertEqual(meta["cover"], {"tag": "div", "position": "fixed", "z_index": "3"})
        self.assertIs(meta["cover_is_target"], False)
        self.assertNotIn("unnamed-cover", repr(meta))

    def test_odds_flow_scroll_retry_success_returns_coordinates(self):
        drv, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(drv)
        moved = {"n": 0}
        page = _FakeCdpPage(on_scroll=lambda: moved.__setitem__("n", 1))
        el = _cdp_element(page, attrs={"class": "odds-button", "data-id": "ufo:opt:m1-k1-1"})

        def hit():
            if not moved["n"]:
                raise _occluded()

        el.assert_hit_target = hit
        token = _dismiss_context.set((adapter, None, "LEG1", "PREPARE", []))
        try:
            xy, err = adapter._prepare_click_target(el)
        finally:
            _dismiss_context.reset(token)
        self.assertIsNone(err)
        self.assertEqual(xy, (40, 30))
        self.assertEqual(moved["n"], 1)


class TestMonacoScript403Rule(unittest.TestCase):
    def _frame(self, events, *, doc_url=DETAIL_URL, proof=True, driver_self=True, frame_url=None, bound=True):
        frame = _MonacoFrame.__new__(_MonacoFrame)
        portal = SimpleNamespace(
            _oopif_driver=frame if driver_self else object(),
            _oopif_target_url=doc_url,
            _oopif_target_id="frame",
            bound_frame=frame if bound else None,
            binding=not bound,
            header_proof=(lambda: proof) if proof is not None else None,
            frame_diagnostics=[],
            frame_loss=None,
            top_driver=SimpleNamespace(_session_id="top"),
        )
        frame.portal = portal
        frame._client = SimpleNamespace(_events=list(events), is_broken=False)
        frame._session_id = "frame"
        frame._cursor = 0
        frame._invalid = False
        frame._children = set()
        frame._anchor = frame._client._events[0] if events else None
        shown = frame_url if frame_url is not None else doc_url
        frame._send = lambda method, params=None, **kw: {"frameTree": {"frame": {"url": shown}}}
        return frame, portal

    @staticmethod
    def _denial(rtype, status, url="https://ibet-monaco.dualsoft.bet/x.js"):
        return {"sessionId": "frame", "method": "Network.responseReceived",
                "params": {"type": rtype, "response": {"status": status, "url": url}}}

    def test_script_403_keeps_frame_when_all_proofs_hold(self):
        frame, portal = self._frame([self._denial("Script", 403)])
        self.assertTrue(frame.current())
        self.assertFalse(frame._invalid)
        self.assertIsNone(portal.frame_loss)
        self.assertEqual(portal.frame_diagnostics,
                         [{"type": "Script", "status": 403, "same_origin": True, "bound": True}])

    def test_script_403_cross_origin_flagged_but_tolerated(self):
        frame, portal = self._frame([self._denial("Script", 403, url="https://cdn.example.net/x.js")])
        self.assertTrue(frame.current())
        self.assertEqual(portal.frame_diagnostics[0]["same_origin"], False)

    def test_script_403_before_binding_is_noted_and_tolerated(self):
        frame, portal = self._frame([self._denial("Script", 403)], proof=None, bound=False)
        self.assertTrue(frame.current())
        self.assertFalse(frame._invalid)
        self.assertIsNone(portal.frame_loss)
        self.assertEqual(portal.frame_diagnostics,
                         [{"type": "Script", "status": 403, "same_origin": True, "bound": False}])

    def test_script_403_outside_a_provable_search_or_on_a_broken_read_invalidates(self):
        frame, portal = self._frame([self._denial("Script", 403)], bound=False)
        portal.binding = False
        self.assertFalse(frame.current())
        frame, portal = self._frame([self._denial("Script", 403)])

        def broken(*_a, **_k):
            raise BrowserDriverError("CDP closed")

        frame._send = broken
        self.assertFalse(frame.current())
        self.assertFalse(frame.current())  # The consumed event must not be forgotten.

    def test_script_403_in_the_portal_page_still_invalidates(self):
        for bound in (False, True):
            with self.subTest(bound=bound):
                frame, portal = self._frame([{**self._denial("Script", 403), "sessionId": "top"}], bound=bound)
                self.assertFalse(frame.current())
                self.assertEqual(portal.frame_diagnostics, [])

    def test_script_403_before_binding_then_bound_without_proof_invalidates(self):
        frame, portal = self._frame([self._denial("Script", 403)], proof=None, bound=False)
        self.assertTrue(frame.current())
        portal.bound_frame = frame
        frame._client._events.append(self._denial("Script", 403))
        self.assertFalse(frame.current())
        self.assertIn(":bound", portal.frame_loss)
        self.assertEqual(len(portal.frame_diagnostics), 1)

    def test_script_403_without_header_proof_invalidates_when_bound(self):
        frame, portal = self._frame([self._denial("Script", 403)], proof=None)
        self.assertFalse(frame.current())
        self.assertEqual(portal.frame_diagnostics, [])
        self.assertTrue(portal.frame_loss.startswith("Network.responseReceived:frame:Script:403"))

    def test_script_403_with_changed_header_invalidates(self):
        frame, portal = self._frame([self._denial("Script", 403)], proof=False)
        self.assertFalse(frame.current())
        self.assertEqual(portal.frame_diagnostics, [])

    def test_script_403_with_changed_document_invalidates(self):
        frame, portal = self._frame([self._denial("Script", 403)],
                                    frame_url="https://ibet-monaco.dualsoft.bet/other")
        self.assertFalse(frame.current())

    def test_script_403_when_frame_not_oopif_driver_invalidates(self):
        frame, portal = self._frame([self._denial("Script", 403)], driver_self=False)
        self.assertFalse(frame.current())

    def test_every_other_denial_still_invalidates_before_and_after_binding(self):
        for bound in (False, True):
            for rtype, status in (("Document", 403), ("XHR", 403), ("Fetch", 403), (None, 403),
                                  ("Stylesheet", 403), ("Image", 403), ("Font", 403), ("Media", 403),
                                  ("Ping", 403), ("Script", 401), ("Script", 407), ("Script", 429),
                                  ("Document", 500), ("XHR", 429)):
                with self.subTest(bound=bound, rtype=rtype, status=status):
                    frame, portal = self._frame([self._denial(rtype, status)], bound=bound)
                    self.assertFalse(frame.current())
                    self.assertEqual(portal.frame_diagnostics, [])

    def test_script_403_then_changed_frame_still_rejected(self):
        nav = {"sessionId": "frame", "method": "Page.frameNavigated",
               "params": {"frame": {"id": "frame", "url": DETAIL_URL}}}
        frame, portal = self._frame([self._denial("Script", 403), nav])
        self.assertFalse(frame.current())
        self.assertTrue(portal.frame_loss.startswith("Page.frameNavigated"))

    def test_script_403_then_changed_header_still_rejected(self):
        state = {"ok": True}
        frame, portal = self._frame([self._denial("Script", 403)])
        portal.header_proof = lambda: state["ok"]
        self.assertTrue(frame.current())
        state["ok"] = False
        frame._client._events.append(self._denial("Script", 403))
        self.assertFalse(frame.current())
        self.assertEqual(len(portal.frame_diagnostics), 1)


class TestMonacoPreBind403RealPath(unittest.TestCase):
    """Script 403 before binding through the real _find_selection_candidates path (offline Chromium)."""

    setUpClass = classmethod(shell.TestH2H.setUpClass.__func__)

    def setUp(self):
        shell.TestH2H.setUp(self)
        self.client._events = []
        self.client.drain_events = lambda: ActiveCdpClient.drain_events(self.client)

        def pump_events(**kwargs):
            self.client._events.extend(self.client.events)
            self.client.events.clear()
            return self.client.drain_events()

        self.client.pump_events = pump_events
        for sid, session in self.client.sessions.items():
            for event in ('Page.lifecycleEvent', 'Page.frameNavigated', 'Page.navigatedWithinDocument',
                          'Page.frameDetached', 'Page.frameStartedLoading', 'DOM.documentUpdated',
                          'Network.responseReceived'):
                session.on(event, lambda params, sid=sid, event=event: self.client._events.append(
                    {'sessionId': sid, 'method': event, 'params': params}))

    def prepare(self):
        return shell.TestH2H.prepare(self)

    def _inject_denial(self, rtype='Script', status=403, before_send=None, fail_frame_navigation=False):
        original = self.client.send
        state = {'attached': False, 'done': False}

        def send(method, params=None, *, session_id=None, timeout=None):
            if method == 'Target.attachToTarget':
                state['attached'] = True
            if fail_frame_navigation and method == 'Page.navigate' and session_id == 'frame':
                return {'errorText': 'net::ERR_ABORTED'}
            if state['attached'] and not state['done'] and session_id == 'frame':
                state['done'] = True
                if before_send is not None:
                    before_send()
                self.client._events.append({
                    'sessionId': 'frame', 'method': 'Network.responseReceived',
                    'params': {'type': rtype, 'response': {'status': status,
                               'url': 'https://ibet-monaco.dualsoft.bet/x.js'}}})
            return original(method, params, session_id=session_id, timeout=timeout)

        return patch.object(self.client, 'send', send)

    def _notes(self):
        return self.ad._composite.frame_diagnostics

    def _assert_no_selection_click(self):
        self.assertEqual(self.page.locator('.ticket-header--matches-nmb').inner_text(), '0')
        self.assertIsNone(self.page.locator('body').get_attribute('data-forbidden'))

    def test_script_403_before_binding_with_good_proofs_prepares(self):
        with self._inject_denial():
            result = self.prepare()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self._notes(),
                         [{'type': 'Script', 'status': 403, 'same_origin': True, 'bound': False}])
        self.assertIsNone(self.ad._composite.frame_loss)

    def test_script_403_before_binding_with_wrong_header_fails_without_click(self):
        def break_header():
            self.page.evaluate("() => {document.querySelector('ds-match-special-header .home').innerText='Gamma'}")
        with self._inject_denial(before_send=break_header):
            result = self.prepare()
        self.assertFalse(result.ready)
        self.assertNotIn('oo_frame_invalidated', result.reason)
        self._assert_no_selection_click()
        self.assertEqual(self._notes(),
                         [{'type': 'Script', 'status': 403, 'same_origin': True, 'bound': False}])

    def test_script_403_before_binding_with_account_gone_fails_without_click(self):
        def remove_account():
            self.top.evaluate("() => document.querySelector('a.shf-button').remove()")
        with self._inject_denial(before_send=remove_account):
            result = self.prepare()
        self.assertFalse(result.ready)
        self._assert_no_selection_click()
        self.assertEqual(self._notes(),
                         [{'type': 'Script', 'status': 403, 'same_origin': True, 'bound': False}])

    def test_script_403_before_binding_with_owner_iframe_gone_fails_without_click(self):
        def remove_owner():
            self.top.evaluate("() => document.querySelector('iframe#dynamicIframe').remove()")
        with self._inject_denial(before_send=remove_owner):
            result = self.prepare()
        self.assertFalse(result.ready)
        self._assert_no_selection_click()
        self.assertEqual(self._notes(),
                         [{'type': 'Script', 'status': 403, 'same_origin': True, 'bound': False}])

    def test_script_403_before_binding_with_unprovable_match_code_fails_without_click(self):
        def wrong_route():
            self.client.urls['frame'] = OOPIF_URL
        with self._inject_denial(before_send=wrong_route, fail_frame_navigation=True):
            result = self.prepare()
        self.assertFalse(result.ready)
        self._assert_no_selection_click()
        self.assertEqual(self._notes(),
                         [{'type': 'Script', 'status': 403, 'same_origin': True, 'bound': False}])

    def test_other_denials_before_binding_still_fail_closed(self):
        for rtype, status in (('Document', 403), ('XHR', 403), ('Fetch', 403), ('Script', 429)):
            with self.subTest(rtype=rtype, status=status):
                self.setUp()
                with self._inject_denial(rtype=rtype, status=status):
                    result = self.prepare()
                self.assertFalse(result.ready)
                self._assert_no_selection_click()
                self.assertEqual(self._notes(), [])
                self.assertTrue(self.ad._composite.frame_loss.startswith('Network.responseReceived'))


class TestMonacoWarmAccountPoll(unittest.TestCase):
    def _adapter(self, *, account=False):
        top_els = {"iframe#dynamicIframe": [_FakeEl("")]}
        if account:
            top_els[_MONACOBET_PLAYER_TOGGLE] = [_FakeEl("999.99 EUR")]
            top_els[_MONACOBET_USER_ICON] = [_FakeEl("")]
        client = _FakeCdpClient(targets=[{"targetId": "t-1", "type": "iframe", "url": OOPIF_URL}])
        top = _FakeCdpDriver(PORTAL, top_els, client=client)
        oopif = _FakeCdpDriver(OOPIF_URL, {
            "ds-ticket .ticket-wrapper": [_FakeEl("")],
            "span.ticket-header--matches-nmb": [_FakeEl("0")],
            "div.empty-ticket--wrapper": [_FakeEl("empty")],
        }, client=client)
        return top, oopif, MonacoBetDryRunAdapter(top)

    def test_late_account_header_with_bound_frame_still_proves_login(self):
        top, oopif, ad = self._adapter(account=True)
        ad._composite.bound_frame = oopif
        looks = {"n": 0}

        def visible():
            looks["n"] += 1
            return looks["n"] > 3

        with patch.object(ad, "_top_account_snapshot", return_value=_JS_UNSUPPORTED),                 patch.object(ad, "_top_account_visible", side_effect=visible),                 patch.object(ad._composite, "read_frame", return_value=oopif):
            ok, cents, _txt, sel = ad._read_logged_in_and_balance()
        self.assertTrue(ok)
        self.assertEqual(cents, 99999)
        self.assertEqual(sel, _MONACOBET_USER_ICON)
        self.assertGreaterEqual(looks["n"], 4)

    def test_missing_header_with_bound_frame_polls_bounded_then_stays_unproven(self):
        top, oopif, ad = self._adapter(account=False)
        ad._composite.bound_frame = oopif
        with patch.object(ad, "_top_account_snapshot", return_value=_JS_UNSUPPORTED),                 patch.object(ad, "_top_account_visible", return_value=False),                 patch.object(ad._composite, "read_frame", return_value=oopif):
            ok, cents, _txt, _sel = ad._read_logged_in_and_balance()
        self.assertFalse(ok)
        self.assertIsNone(cents)
        self.assertEqual(len(top.waits), 69)

    def test_account_proved_but_bound_frame_gone_still_fails_fast(self):
        top, oopif, ad = self._adapter(account=True)
        ad._composite.bound_frame = oopif
        with patch.object(ad, "_top_account_snapshot", return_value=_JS_UNSUPPORTED),                 patch.object(ad, "_top_account_visible", return_value=True),                 patch.object(ad._composite, "read_frame", return_value=None):
            ok, _cents, _txt, _sel = ad._read_logged_in_and_balance()
        self.assertFalse(ok)
        self.assertEqual(top.waits, [])

    def test_warm_check_reports_logged_in_when_header_hydrates_late(self):
        top, oopif, ad = self._adapter(account=False)
        calls = {"n": 0}

        def wait(_ms):
            calls["n"] += 1
            if calls["n"] >= 3:
                top.elements[_MONACOBET_PLAYER_TOGGLE] = [_FakeEl("999.99 EUR")]
                top.elements[_MONACOBET_USER_ICON] = [_FakeEl("")]

        top.wait_ms = wait
        oopif.wait_ms = wait
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            res = ad.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_IN)
        self.assertTrue(res.healthy)
        self.assertEqual(res.balance_minor, 99999)

    def test_never_appearing_header_stays_needs_attention(self):
        top, oopif, ad = self._adapter(account=False)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            res = ad.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res.detail, "logged_in_indicator_missing")
        self.assertEqual(res.metadata.get("missing"), "account")

    def test_visible_login_link_stays_logged_out(self):
        top, oopif, ad = self._adapter(account=False)
        top.elements[_MONACOBET_LOGIN_TOGGLE] = [_FakeEl("Prihlásiť sa")]
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            res = ad.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
        self.assertFalse(res.logged_in)


class _BreakableClient(_FakeCdpClient):
    """Fake CDP client that latches broken or fails only the empty proof's live read."""

    def __init__(self, targets=None):
        super().__init__(targets)
        self.is_broken = False
        self.fail_live_read = False

    def send(self, method, params=None, *, session_id=None, timeout=None):
        if self.is_broken:
            raise BrowserDriverError("CDP transport broken")
        if self.fail_live_read and method == "Runtime.evaluate" and (params or {}).get("expression") == "1":
            raise BrowserDriverError("CDP transport lost before the live read")
        return super().send(method, params, session_id=session_id, timeout=timeout)


class TestBrokenClientEmptyProof(unittest.TestCase):
    """A broken transport must never read as an empty betslip, for any SK adapter."""

    ADAPTERS = (
        ("FortunaSK", FortunaSKAdapter),
        ("NikeSK", NikeSKAdapter),
        ("Tipos", TiposDryRunAdapter),
        ("TipsportSK", TipsportDryRunAdapter),
        ("Synottip", SynottipDryRunAdapter),
    )

    def _adapter(self, cls, client):
        drv = _FakeCdpDriver("https://example.invalid/", {}, client=client)
        ad = cls(drv)
        # Model the swallowed-query_all bug: the empty reads report an empty slip.
        ad._read_betslip_empty = lambda: (True, "ok")
        if cls in (TiposDryRunAdapter, SynottipDryRunAdapter):
            # Satisfy the Tipos wrapper gate so the flow reaches the shared empty proof.
            ad._wrapper = lambda: (True, False, False)
        return ad

    def _monaco(self, client):
        top = _FakeCdpDriver(PORTAL, {"iframe#dynamicIframe": [_FakeEl("")]}, client=client)
        oopif = _FakeCdpDriver(OOPIF_URL, {
            "span.ticket-header--matches-nmb": [_FakeEl("0")],
            "div.empty-ticket--wrapper": [_FakeEl("empty")],
        }, client=client)
        ad = MonacoBetDryRunAdapter(top)
        ad._composite.oopif = lambda: oopif
        return ad

    def test_empty_proof_vetoes_broken_client_for_every_adapter(self):
        for name, cls in self.ADAPTERS:
            for mode in ("broken_before", "break_at_live_read"):
                with self.subTest(adapter=name, mode=mode):
                    client = _BreakableClient()
                    ad = self._adapter(cls, client)
                    if mode == "broken_before":
                        client.is_broken = True
                    else:
                        client.fail_live_read = True
                    empty, reason = ad._is_betslip_clean_empty()
                    self.assertFalse(empty)
                    self.assertEqual(reason, "driver_connection_lost")
                    self.assertFalse(ad._confirmed_empty()[0])
                    self.assertFalse(ad.clear_betslip())
                    self.assertFalse(ad.clear_prepared_leg(None))
                    sent = [m for m, _p, _s in client.sent]
                    self.assertNotIn("Input.dispatchMouseEvent", sent)

    def test_monaco_empty_proof_vetoes_broken_client(self):
        # The renderer-side eval is unavailable, so the fallback element reads decide;
        # on a real broken client query_all swallows and the live read must veto.
        with patch("surebet.execution.adapters.monacobet._eval_page_js", return_value=_JS_UNSUPPORTED):
            for mode in ("broken_before", "break_at_live_read"):
                with self.subTest(mode=mode):
                    client = _BreakableClient()
                    ad = self._monaco(client)
                    if mode == "broken_before":
                        client.is_broken = True
                    else:
                        client.fail_live_read = True
                    empty, reason = ad._is_betslip_clean_empty()
                    self.assertFalse(empty)
                    self.assertEqual(reason, "driver_connection_lost")
                    self.assertFalse(ad._confirmed_empty()[0])
                    self.assertFalse(ad.clear_betslip())
                    sent = [m for m, _p, _s in client.sent]
                    self.assertNotIn("Input.dispatchMouseEvent", sent)

    def test_healthy_empty_page_still_proves_empty(self):
        for name, cls in self.ADAPTERS:
            with self.subTest(adapter=name):
                ad = self._adapter(cls, _BreakableClient())
                self.assertEqual(ad._is_betslip_clean_empty(), (True, "ok"))
        with patch("surebet.execution.adapters.monacobet._eval_page_js", return_value=_JS_UNSUPPORTED):
            ad = self._monaco(_BreakableClient())
            self.assertEqual(ad._is_betslip_clean_empty(), (True, None))

    def test_non_cdp_driver_keeps_current_proof(self):
        drv, _state = _build_fortuna_match_driver()
        ad = FortunaSKAdapter(drv)
        ad._read_betslip_empty = lambda: (True, "ok")
        self.assertEqual(ad._is_betslip_clean_empty(), (True, "ok"))


if __name__ == "__main__":
    unittest.main()
