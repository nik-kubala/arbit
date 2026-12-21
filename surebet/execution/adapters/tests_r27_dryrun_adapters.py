"""Offline regression tests for R27 pure-CDP dry-only adapters (zero network, zero Playwright)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    SessionHealthStatus,
)
from surebet.execution.adapters.driver import (
    ActiveCdpPageDriver,
    BoundingBox,
    NavigationResponse,
)
from surebet.execution.adapters.monacobet import (
    MONACOBET_DRY_RUN_SELECTORS,
    MonacoBetDryRunAdapter,
    MonacoBetSKAdapter,
    _is_dualsoft_origin_url,
)
from surebet.execution.adapters.stake import (
    STAKE_DRY_RUN_SELECTORS,
    StakeAdapter,
    StakeDryRunAdapter,
)
from surebet.execution.adapters.synottip import (
    SYNOTTIP_DRY_RUN_SELECTORS,
    SynottipAdapter,
    SynottipDryRunAdapter,
)
from surebet.execution.adapters.tipsport import (
    TIPSPORT_ACTIVE_SELECTORS,
    TipsportDryRunAdapter,
    TipsportSKAdapter,
)
from surebet.execution.journal import LiveExecutionForbiddenError
from surebet.execution.readers.selectors import (
    MONACOBET_SELECTORS,
    STAKE_SELECTORS,
    SYNOTTIP_SELECTORS,
    TIPSPORT_SELECTORS,
    UNSAFE_ACTION_SELECTORS,
)


class _FakeEl:
    def __init__(
        self,
        text: str = "",
        *,
        attrs: dict[str, str] | None = None,
        children: dict[str, list[_FakeEl]] | None = None,
        visible: bool = True,
        enabled: bool = True,
        value: str = "",
        on_inner_text=None,
    ) -> None:
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._value = value
        self._on_inner_text = on_inner_text
        self.clicks = 0

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def inner_text(self) -> str:
        if self._on_inner_text is not None:
            return self._on_inner_text()
        return self._text

    def text_content(self) -> str:
        return self._text

    def input_value(self) -> str:
        return self._value

    def outer_html(self) -> str:
        return "<div></div>"

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def bounding_box(self) -> BoundingBox:
        return BoundingBox(10.0, 10.0, 100.0, 32.0)

    def scroll_into_view(self) -> None:
        return None

    def assert_hit_target(self) -> None:
        return None

    def dispose_hit_proof(self) -> None:
        return None

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.clicks += 1

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            key = part.strip()
            out.extend(self._children.get(key, ()))
        return out


class _FakeCdpClient:
    def __init__(self, targets: list[dict] | None = None) -> None:
        self.targets = list(targets or [])
        self.sent: list[tuple[str, dict | None, str | None]] = []
        self._seq = 0

    def send(self, method: str, params=None, *, session_id=None, timeout=None):
        del timeout
        self.sent.append((method, dict(params) if params else None, session_id))
        if method == "Target.getTargets":
            return {"targetInfos": list(self.targets)}
        if method == "Target.attachToTarget":
            self._seq += 1
            return {"sessionId": f"oopif-sess-{self._seq}"}
        return {}


class _FakeCdpDriver(ActiveCdpPageDriver):
    """Minimal ActiveCdpPageDriver subclass without sockets for offline unit tests."""

    def __init__(
        self,
        url: str,
        elements: dict[str, list[_FakeEl]] | None = None,
        *,
        client: _FakeCdpClient | None = None,
        title_text: str = "",
        html: str = "<html><body></body></html>",
        goto_status: int = 200,
    ) -> None:
        self._url = url
        self._client = client or _FakeCdpClient()
        self._session_id = "top-sess"
        self._document = object()
        self._cached_root_id = None
        self.elements = dict(elements or {})
        self._title_text = title_text
        self._html = html
        self._goto_status = goto_status
        self.waits: list[int] = []
        self.goto_calls: list[str] = []

    @property
    def url(self) -> str:
        return self._url

    def title(self) -> str:
        return self._title_text

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        self.goto_calls.append(url)
        self._url = url
        return NavigationResponse(url=url, status=self._goto_status, content_type="text/html")

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            key = part.strip()
            out.extend(self.elements.get(key, ()))
        return out

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return self._html

    def wait_ms(self, ms: int) -> None:
        self.waits.append(ms)

    def park_blank(self, *, timeout_ms: int = 5000) -> str:
        del timeout_ms
        self._url = "about:blank"
        return self._url

    def readonly_page_view(self):
        drv = self

        class _Loc:
            def __init__(self, items: list[_FakeEl]) -> None:
                self._items = items

            def count(self) -> int:
                return len(self._items)

            @property
            def first(self):
                return self._items[0] if self._items else None

        class _View:
            url = drv._url

            def title(self) -> str:
                return drv._title_text

            def content(self) -> str:
                return drv._html

            def locator(self, sel: str):
                return _Loc(drv.query_all(sel))

        return _View()


def _make_adapters_map():
    return (
        ("Synottip", SynottipDryRunAdapter),
        ("TipsportSK", TipsportDryRunAdapter),
        ("Stake", StakeDryRunAdapter),
        ("MonacoBetSK", MonacoBetDryRunAdapter),
    )


class TestR27DryRunSafetyContracts(unittest.TestCase):
    def test_legacy_classes_still_importable(self) -> None:
        for cls in (SynottipAdapter, TipsportSKAdapter, StakeAdapter, MonacoBetSKAdapter):
            self.assertTrue(callable(cls))

    def test_non_cdp_driver_rejected_with_type_error(self) -> None:
        for name, cls in _make_adapters_map():
            for bad in (None, object(), "not-a-driver"):
                with self.subTest(bookmaker=name, bad=type(bad).__name__):
                    with self.assertRaises(TypeError):
                        cls(bad)

    def test_submit_and_cancel_unconditionally_forbidden(self) -> None:
        drv = _FakeCdpDriver("about:blank")
        for name, cls in _make_adapters_map():
            ad = cls(drv)
            for flag in (True, False, None, 1):
                with self.subTest(bookmaker=name, flag=flag):
                    with self.assertRaises(LiveExecutionForbiddenError):
                        ad.submit_leg(object(), dry_run=flag)
                    with self.assertRaises(LiveExecutionForbiddenError):
                        ad.cancel_leg_online("T-1", dry_run=flag)

    def test_unsafe_action_selectors_registered_without_duplicates(self) -> None:
        self.assertIn('[data-test-role="ticket-submit"]', UNSAFE_ACTION_SELECTORS["Synottip"])
        self.assertIn('[data-test-role="summary__submit"]', UNSAFE_ACTION_SELECTORS["Synottip"])
        self.assertIn('[data-test-role="ticket-submit"]', SYNOTTIP_SELECTORS.unsafe_action_selectors)
        self.assertEqual(
            SYNOTTIP_DRY_RUN_SELECTORS.unsafe_action_selectors.count('[data-test-role="ticket-submit"]'),
            1,
        )
        self.assertIn('[data-atid="btnSubmit"]', UNSAFE_ACTION_SELECTORS["TipsportSK"])
        self.assertIn('[data-atid="btnSubmit"]', TIPSPORT_ACTIVE_SELECTORS.unsafe_action_selectors)
        self.assertIn('[data-testid="betslip-place-bet"]', UNSAFE_ACTION_SELECTORS["Stake"])
        self.assertIn('[data-testid="betslip-place-bet"]', STAKE_DRY_RUN_SELECTORS.unsafe_action_selectors)
        self.assertIn('[data-dualsoft-role="betslip-submit"]', UNSAFE_ACTION_SELECTORS["MonacoBetSK"])
        self.assertIn('[data-dualsoft-role="betslip-submit"]', MONACOBET_DRY_RUN_SELECTORS.unsafe_action_selectors)
        self.assertEqual(
            TIPSPORT_SELECTORS.unsafe_action_selectors,
            UNSAFE_ACTION_SELECTORS["TipsportSK"],
        )
        self.assertEqual(
            STAKE_SELECTORS.unsafe_action_selectors,
            UNSAFE_ACTION_SELECTORS["Stake"],
        )
        self.assertEqual(
            MONACOBET_SELECTORS.unsafe_action_selectors,
            UNSAFE_ACTION_SELECTORS["MonacoBetSK"],
        )


class TestSynottipDryRunAdapter(unittest.TestCase):
    def test_wrapper_js_mobx_observable_array_and_fail_closed(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        syn_src = Path(__file__).with_name("synottip.py").read_text(encoding="utf-8")
        tipos_src = Path(__file__).with_name("tipos.py").read_text(encoding="utf-8")
        start = syn_src.index("def _wrapper(self):")
        block = syn_src[start:syn_src.index("def _detect_bookmaker_logged_out")]
        js_expr = block[block.index("'''") + 3:block.rindex("'''")]
        fw = tipos_src[tipos_src.index("_FIBER_WALK_JS = '''") + len("_FIBER_WALK_JS = '''"):]
        fw = fw[:fw.index("'''")].replace("\\\\", "\\")
        js_expr = js_expr.replace("''' + _FIBER_WALK_JS + '''", fw)
        script = f"""
const fn = ({js_expr});
function obs(items) {{
  return {{
    length: items.length,
    [Symbol.iterator]: function* () {{ for (const x of items) yield x; }},
  }};
}}
function run(wrapper) {{
  const root = {{
    __reactFiber$1: {{
      return: {{ memoizedProps: {{ ticketWrapper: wrapper }} }}
    }}
  }};
  globalThis.document = {{ querySelectorAll: () => [root] }};
  return fn();
}}
const mkTicket = (sels, opts={{}}) => ({{
  isLoggedUser: opts.logged ?? true,
  isOTBSettingSet: opts.otb ?? false,
  selections: sels,
}});
console.log(JSON.stringify({{
  mobx_empty: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: obs([mkTicket(obs([])), mkTicket(obs([])), mkTicket(obs([])), mkTicket(obs([])), mkTicket(obs([]))]),
  }}),
  mobx_live_sel: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: obs([mkTicket(obs([{{fixtureId: 4015890, gameId: '19d490279126', id: '1076743700', errors: []}}]))]),
  }}),
  mobx_top_otb_true: run({{
    activeTicketIndex: 0,
    isOTB: true,
    tickets: obs([mkTicket(obs([]))]),
  }}),
  mobx_top_otb_bad_type: run({{
    activeTicketIndex: 0,
    isOTB: 'no',
    tickets: obs([mkTicket(obs([]))]),
  }}),
  key_with_errors_rejected: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: [mkTicket([{{key: '4015890-0-g-1_2', errors: ['suspended']}}])],
  }}),
  mixed_auth_rejected: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: obs([mkTicket(obs([]), {{logged: true}}), mkTicket(obs([]), {{logged: false}})]),
  }}),
  guest_mobx: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: obs([mkTicket(obs([]), {{logged: false}})]),
  }}),
  non_iterable_rejected: run({{
    activeTicketIndex: 0,
    isOTB: false,
    tickets: {{length: 1}},
  }}),
}}));
"""
        res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=10).stdout)
        self.assertEqual(res["mobx_empty"], [True, False, []])
        self.assertEqual(res["mobx_live_sel"], [True, False, [["live", "4015890", "19d490279126", "1076743700"]]])
        self.assertEqual(res["mobx_top_otb_true"], [True, True, []])
        self.assertIsNone(res["mobx_top_otb_bad_type"])
        self.assertEqual(res["key_with_errors_rejected"], [True, False, [None]])
        self.assertIsNone(res["mixed_auth_rejected"])
        self.assertEqual(res["guest_mobx"], [False, False, []])
        self.assertIsNone(res["non_iterable_rejected"])

    def test_prepare_leg_binds_fixture_and_forces_no_clear(self) -> None:
        url = "https://sport.synottip.sk/zapas/4015890cxx89"
        drv = _FakeCdpDriver(url)
        ad = SynottipDryRunAdapter(drv)
        for bad_url, fix in (
            ("https://tipkurz.etipos.sk/zapas/4015890cxx89", "4015890"),
            (url, "9999999"),
            (url, "abc"),
            (url, 4015890),
        ):
            with self.assertRaises(LiveExecutionForbiddenError):
                ad.prepare_leg(bad_url, "Zápas", "1", 5, "2.00", fixture=fix)
        captured = {}
        with patch.object(
            SynottipDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured.update(kw) or "ok",
        ):
            self.assertEqual(
                ad.prepare_leg(url, "Zápas", "1", 5, "2.00", fixture="4015890", clear_betslip_if_non_empty=True),
                "ok",
            )
        self.assertFalse(captured["clear_betslip_if_non_empty"])
        self.assertFalse(captured["allow_balance_below_stake"])
        with self.assertRaises(LiveExecutionForbiddenError):
            ad.prepare_leg(url, "Zápas", "1", 5, "2.00", fixture="4015890")

        # Explicit allow_balance_below_stake=True is forwarded for both Synottip adapters.
        captured_true = {}
        ad_true = SynottipDryRunAdapter(drv)
        with patch.object(
            SynottipDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured_true.update(kw) or "ok",
        ):
            self.assertEqual(
                ad_true.prepare_leg(
                    url,
                    "Zápas",
                    "1",
                    5,
                    "2.00",
                    fixture="4015890",
                    clear_betslip_if_non_empty=True,
                    allow_balance_below_stake=True,
                ),
                "ok",
            )
        self.assertFalse(captured_true["clear_betslip_if_non_empty"])
        self.assertTrue(captured_true["allow_balance_below_stake"])

        leg_default = {}
        leg_true = {}
        leg_ad = SynottipAdapter(drv)
        with patch.object(
            SynottipAdapter.__mro__[1],
            "prepare_leg",
            lambda self, *a, **kw: leg_default.update(kw) or "ok",
        ):
            self.assertEqual(
                leg_ad.prepare_leg(url, "Zápas", "1", 5, "2.00", clear_betslip_if_non_empty=True),
                "ok",
            )
        self.assertFalse(leg_default["clear_betslip_if_non_empty"])
        self.assertFalse(leg_default["allow_balance_below_stake"])
        with patch.object(
            SynottipAdapter.__mro__[1],
            "prepare_leg",
            lambda self, *a, **kw: leg_true.update(kw) or "ok",
        ):
            self.assertEqual(
                leg_ad.prepare_leg(
                    url,
                    "Zápas",
                    "1",
                    5,
                    "2.00",
                    clear_betslip_if_non_empty=True,
                    allow_balance_below_stake=True,
                ),
                "ok",
            )
        self.assertFalse(leg_true["clear_betslip_if_non_empty"])
        self.assertTrue(leg_true["allow_balance_below_stake"])

    def test_guest_reason_stale_target_reset_and_atomic_blur_and_duplicate_payout(self) -> None:
        item_ok = _FakeEl(children={".label-text": [_FakeEl("Eventuálna výhra")], ".fake-input .value": [_FakeEl("9,75 €")]})
        item_bad = _FakeEl(children={".label-text": [_FakeEl("Eventuálna výhra")], ".fake-input .value": [_FakeEl("???")]})
        stake = _FakeEl(attrs={"type": "text", "data-test-role": "summary__total-stake"})
        wrap = _FakeEl(children={
            ".ticket-summary-item": [item_ok],
            'input[data-test-role="summary__total-stake"]': [stake],
        })
        drv = _FakeCdpDriver("https://sport.synottip.sk/zapas/4015890cxx89", {".ticket-main-wrapper": [wrap]})
        ad = SynottipDryRunAdapter(drv)
        ad._event_id = "4015890"
        ad._target = ("stale",)
        with patch("surebet.execution.adapters.synottip._evaluate", return_value=[False, False, []]):
            self.assertEqual(ad._detect_bookmaker_logged_out(""), "synottip_guest")
        _, cands = ad._find_selection_candidates(
            market="Zápas", selection="1", market_id="1", selection_id="2", event_name="A - B"
        )
        self.assertEqual(cands, [])
        self.assertIsNone(ad._target)

        seen_js: list[str] = []

        def atomic_eval(_el, js, arg=None):
            del arg
            seen_js.append(js)
            return True

        with patch("surebet.execution.adapters.synottip._evaluate", side_effect=atomic_eval):
            self.assertEqual(ad._read_betslip_payout_cents(), 975)
        self.assertEqual(len(seen_js), 1)
        self.assertIn("activeElement === e", seen_js[0])
        self.assertIn("e.blur()", seen_js[0])
        self.assertEqual(sum(drv.waits), 240)

        # Unparseable duplicate matching-label item must fail closed (P2 #3 fix).
        wrap._children[".ticket-summary-item"] = [item_ok, item_bad]
        with patch("surebet.execution.adapters.synottip._evaluate", return_value=False):
            self.assertIsNone(ad._read_betslip_payout_cents())


class TestTipsportDryRunAdapter(unittest.TestCase):
    URL = "https://www.tipsport.sk/kurzy/zapas/futbal-a-b/123/co-sa-tipuje"

    def test_prepare_leg_binding_and_http_403_guard(self) -> None:
        drv = _FakeCdpDriver(self.URL, title_text="Tipsport.sk | Chyba", html="<html>Tipsport.sk | Chyba</html>", goto_status=403)
        ad = TipsportDryRunAdapter(drv)
        for bad_url, fix in (
            ("https://example.invalid/kurzy/zapas/futbal-a-b/123", "123"),
            (self.URL, "999"),
            (self.URL, "abc"),
        ):
            with self.assertRaises(LiveExecutionForbiddenError):
                ad.prepare_leg(bad_url, "Výsledok", "Alpha", 5, "2.00", fixture=fix)
        res = ad.prepare_leg(
            self.URL,
            "Výsledok",
            "Alpha",
            5,
            "2.00",
            fixture="123",
            selection_id="789",
            market_id="456",
            event_name="Alpha - Beta",
            clear_betslip_if_non_empty=True,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SESSION_UNHEALTHY)
        with self.assertRaises(LiveExecutionForbiddenError):
            ad.prepare_leg(self.URL, "Výsledok", "Alpha", 5, "2.00", fixture="123")

        captured_default = {}
        ad_def = TipsportDryRunAdapter(drv)
        with patch.object(
            TipsportDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured_default.update(kw) or "ok",
        ):
            self.assertEqual(
                ad_def.prepare_leg(self.URL, "Výsledok", "Alpha", 5, "2.00", fixture="123", clear_betslip_if_non_empty=True),
                "ok",
            )
        self.assertFalse(captured_default["clear_betslip_if_non_empty"])
        self.assertFalse(captured_default["allow_balance_below_stake"])

        captured_true = {}
        ad_true = TipsportDryRunAdapter(drv)
        with patch.object(
            TipsportDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured_true.update(kw) or "ok",
        ):
            self.assertEqual(
                ad_true.prepare_leg(
                    self.URL,
                    "Výsledok",
                    "Alpha",
                    5,
                    "2.00",
                    fixture="123",
                    clear_betslip_if_non_empty=True,
                    allow_balance_below_stake=True,
                ),
                "ok",
            )
        self.assertFalse(captured_true["clear_betslip_if_non_empty"])
        self.assertTrue(captured_true["allow_balance_below_stake"])

    def test_selection_identity_overlay_refusal_and_leg_verification(self) -> None:
        key = "789||456||2.10||123"
        cand = _FakeEl("Alpha\n2.10", attrs={"data-id": "789", "data-event-id": "456", "data-atid": "content||ODD||" + key})
        empty = _FakeEl("Tiket je prázdny.")
        cookie = _FakeEl("Cookie", visible=False)
        drv = _FakeCdpDriver(
            self.URL,
            {
                '[data-id="789"][data-event-id="456"]': [cand],
                '[data-atid="emptyTicket"]': [empty],
                "#tp-cookie": [cookie],
                '[data-atid="ticket"]': [_FakeEl("Tiket je prázdny.", children={'[data-atid="txtPossibleWin"]': [_FakeEl("10.50 EUR")]})],
            },
        )
        ad = TipsportDryRunAdapter(drv)
        ad._event_id = "123"
        _, cands = ad._find_selection_candidates(
            market="Výsledok", selection="Alpha", selection_id="789", market_id="456", event_name="Alpha - Beta"
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(ad._read_candidate_odds(cand), Decimal("2.10"))
        self.assertEqual(ad._read_betslip_payout_cents(), 1050)

        good_leg = _FakeEl("Alpha - Beta\nVýsledok: Alpha\n2.10", attrs={"data-atid": "oppRow||" + key})
        info = ad._read_betslip_leg_info(good_leg)
        self.assertFalse(info["suspended"])
        self.assertEqual(info["live_odds"], Decimal("2.10"))
        self.assertTrue(ad._verify_betslip_leg_matches(info, selection="Alpha", selection_id="789"))
        self.assertFalse(ad._verify_betslip_leg_matches(info, selection="Beta", selection_id="789"))
        self.assertFalse(ad._verify_betslip_leg_matches(info, selection="Alpha", selection_id="999"))

        bad_leg = _FakeEl("Alpha - Beta\nVýsledok: Alpha\n2.10", attrs={"data-atid": "oppRow||789||555||2.10||123"})
        self.assertTrue(ad._read_betslip_leg_info(bad_leg)["suspended"])

        # Visible overlay fails closed with zero clicks and clears stale _pick.
        cookie._visible = True
        _, blocked = ad._find_selection_candidates(
            market="Výsledok", selection="Alpha", selection_id="789", market_id="456", event_name="Alpha - Beta"
        )
        self.assertEqual(blocked, [])
        self.assertIsNone(ad._pick)
        self.assertEqual(cookie.clicks, 0)

    def test_r32b_live_tipsport_ticket_builder_payout_unsafe_and_clear(self) -> None:
        self.assertIn('button[data-atid="btn-betTicket"]', UNSAFE_ACTION_SELECTORS["TipsportSK"])
        self.assertIn('[data-atid="btn-betTicket"]', UNSAFE_ACTION_SELECTORS["TipsportSK"])
        self.assertIn("#js-ticketBuilder", TIPSPORT_ACTIVE_SELECTORS.betslip_wrapper)
        self.assertIn('button[data-atid="btn-betTicket"]', TIPSPORT_ACTIVE_SELECTORS.submit_button)

        key = "2795780685||2307175587||2.56||123"
        empty_p = _FakeEl("Tiket je prázdny.")
        wrapper_empty = _FakeEl(
            "Tiket\n\nTiket je prázdny.",
            attrs={"id": "js-ticketBuilder"},
            children={'#js-ticketBuilder p[class*="TicketBuilderEmpty-styled__Text"]': [empty_p]},
        )
        drv_empty = _FakeCdpDriver(self.URL, {"#js-ticketBuilder": [wrapper_empty]})
        ad_empty = TipsportDryRunAdapter(drv_empty)
        ad_empty._event_id = "123"
        ok_empty, _ = ad_empty._is_betslip_clean_empty()
        self.assertTrue(ok_empty)
        self.assertTrue(ad_empty.clear_betslip())

        # Live selection whitespace, live oppRow format (date + event + market: selection + price), and Možná výhra fallback.
        cand = _FakeEl(
            "  Belgicko \n 2.56 \n",
            attrs={"data-id": "2795780685", "data-event-id": "2307175587", "data-atid": "content||ODD||" + key},
        )
        remove_btn = _FakeEl("", attrs={"data-atid": "ticketBuilderRemoveOppButton"})
        wrapper_filled = _FakeEl(
            "Tiket\nBelgicko - Nemecko\nMožná výhra\n25,60\n €\nStaviť 10 €",
            attrs={"id": "js-ticketBuilder"},
            children={'[data-atid="ticketBuilderRemoveOppButton"]': [remove_btn]},
        )
        drv_filled = _FakeCdpDriver(
            self.URL,
            {
                '[data-id="2795780685"][data-event-id="2307175587"]': [cand],
                "#js-ticketBuilder": [wrapper_filled],
                '#js-ticketBuilder p[class*="TicketBuilderEmpty-styled__Text"]': [empty_p],
            },
        )
        ad = TipsportDryRunAdapter(drv_filled)
        ad._event_id = "123"
        _, cands = ad._find_selection_candidates(
            market="Výsledok",
            selection="Belgicko",
            selection_id="2795780685",
            market_id="2307175587",
            event_name="Belgicko - Nemecko",
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(ad._read_betslip_payout_cents(), 2560)

        live_leg = _FakeEl(
            "25. 3. 2027 | 20:45\nBelgicko - Nemecko\nVýsledok zápasu: Belgicko\n2.56",
            attrs={"data-atid": "oppRow||" + key},
        )
        info = ad._read_betslip_leg_info(live_leg)
        self.assertFalse(info["suspended"])
        self.assertEqual(info["live_odds"], Decimal("2.56"))
        self.assertTrue(ad._verify_betslip_leg_matches(info, selection="Belgicko", selection_id="2795780685"))

        bad_sel_leg = _FakeEl(
            "25. 3. 2027 | 20:45\nBelgicko - Nemecko\nVýsledok zápasu: Nemecko\n2.56",
            attrs={"data-atid": "oppRow||" + key},
        )
        self.assertTrue(ad._read_betslip_leg_info(bad_sel_leg)["suspended"])

        # Ambiguous duplicate Možná výhra fails closed.
        wrapper_dup = _FakeEl("Možná výhra 10,00 € Možná výhra 25,60 €", attrs={"id": "js-ticketBuilder"})
        drv_dup = _FakeCdpDriver(self.URL, {"#js-ticketBuilder": [wrapper_dup]})
        ad_dup = TipsportDryRunAdapter(drv_dup)
        ad_dup._event_id = "123"
        self.assertIsNone(ad_dup._read_betslip_payout_cents())

        # clear_betslip clicks ticketBuilderRemoveOppButton and verifies clean empty.
        state = {"empty": False}

        def _orig_click(timeout_ms=None):
            remove_btn.clicks += 1
            state["empty"] = True

        remove_btn.click = _orig_click
        ad._is_betslip_clean_empty = lambda: (state["empty"], "ok" if state["empty"] else "legs_present")
        ad._prepare_click_target = lambda _el: ((10, 20), None)
        self.assertTrue(ad.clear_betslip())
        self.assertEqual(remove_btn.clicks, 1)

        # Stuck non-empty betslip fails closed (returns False).
        state["empty"] = False
        remove_btn.click = lambda timeout_ms=None: setattr(remove_btn, "clicks", remove_btn.clicks + 1)
        self.assertFalse(ad.clear_betslip())

    def test_r32c_tipsport_payout_blurs_focused_stake_input_and_waits(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpElement
        wrapper = _FakeEl("Možná výhra\n0,12\n €", attrs={"id": "js-ticketBuilder"})
        drv = _FakeCdpDriver(self.URL, {"#js-ticketBuilder": [wrapper]})
        ad = TipsportDryRunAdapter(drv)
        ad._event_id = "123"
        fake_stake = Mock(spec=ActiveCdpElement)
        calls = []

        def call_on_remote(js, *_a, **_kw):
            calls.append(js)
            if "activeElement" in js:
                return True
            if "blur()" in js:
                # Simulate React updating Možná výhra after 2nd poll step (60 ms)
                state["polls_before_update"] = 2
                return True
            return None

        state = {"polls_before_update": -1, "reads": 0}
        fake_stake._call_on_remote.side_effect = call_on_remote

        def wait_ms(ms):
            drv.waits.append(ms)
            if state["polls_before_update"] > 0:
                state["polls_before_update"] -= 1
                if state["polls_before_update"] == 0:
                    wrapper._text = "Možná výhra\n2,46\n €"

        drv.wait_ms = wait_ms
        ad._locate_stake_input = lambda: ('input[data-atid="txtAmountPaid"]', fake_stake, None)
        ad._stake_field_matches = lambda _el, _sel: True
        self.assertEqual(ad._read_betslip_payout_cents(), 246)
        self.assertTrue(any("blur()" in c for c in calls))
        self.assertEqual(sum(drv.waits), 60)


class TestStakeDryRunAdapter(unittest.TestCase):
    URL = "https://stake.com/sports/soccer/england/premier-league/1795542300000-alpha-beta"

    def test_logged_out_markers_win_and_odds_payout_excluded(self) -> None:
        self.assertNotIn('[data-testid="betslip-odds-payout"]', STAKE_DRY_RUN_SELECTORS.betslip_leg)
        self.assertNotIn('[data-testid="betslip-odds-payout"]', STAKE_DRY_RUN_SELECTORS.betslip_payout)
        drv = _FakeCdpDriver(
            self.URL,
            {
                '[data-testid="login-link"]': [_FakeEl("Sign In")],
                '[data-testid="register-link"]': [_FakeEl("Register")],
                '[data-testid="user-dropdown-toggle"]': [_FakeEl("Account")],
            },
        )
        ad = StakeDryRunAdapter(drv)
        ad._event_id = "fx-1"
        ad._match_url = self.URL
        health = ad.check_session_health(record_audit=False)
        self.assertEqual(health.status, SessionHealthStatus.LOGGED_OUT)
        self.assertFalse(health.healthy)

    def test_prepare_binding_selection_identity_and_eur_payout_only(self) -> None:
        cand = _FakeEl(
            "",
            attrs={
                "data-fixture-id": "fx-1",
                "data-market-id": "m-1",
                "data-selection-id": "s-1",
                "data-phase": "prematch",
                "data-status": "open",
            },
            children={
                '[data-testid="outcome-button-name"]': [_FakeEl("Liverpool")],
                '[data-testid="fixture-odds"]': [_FakeEl("1.95")],
            },
        )
        payout_el = _FakeEl("9.75 EUR")
        odds_only_el = _FakeEl("1.95")
        wrapper = _FakeEl(
            "Your Bet Slip is Empty",
            children={
                '[data-testid="betslip-potential-payout"]': [payout_el],
                '[data-testid="betslip-odds-payout"]': [odds_only_el],
            },
        )
        drv = _FakeCdpDriver(
            self.URL,
            {
                '[data-testid="fixture-outcome"]': [cand],
                '[data-testid="betslip-container"]': [wrapper],
                '[data-testid="betslip-empty"]': [_FakeEl("Your Bet Slip is Empty")],
            },
        )
        ad = StakeDryRunAdapter(drv)
        for bad_url, fix in (
            ("https://stake.com/casino", "fx-1"),
            (self.URL + "?x=1", "fx-1"),
            (self.URL, ""),
        ):
            with self.assertRaises(LiveExecutionForbiddenError):
                ad.prepare_leg(bad_url, "1x2", "Liverpool", 5, "1.90", fixture=fix)
        ad._event_id = "fx-1"
        ad._match_url = self.URL
        with self.assertRaises(LiveExecutionForbiddenError):
            ad.prepare_leg(self.URL, "1x2", "Liverpool", 5, "1.90", fixture="fx-1")
        captured = {}
        ad_fresh = StakeDryRunAdapter(drv)
        with patch.object(
            StakeDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured.update(kw) or "ok",
        ):
            self.assertEqual(
                ad_fresh.prepare_leg(self.URL, "1x2", "Liverpool", 5, "1.90", fixture="fx-1", clear_betslip_if_non_empty=True),
                "ok",
            )
        self.assertFalse(captured["clear_betslip_if_non_empty"])
        self.assertFalse(captured["allow_balance_below_stake"])
        captured_true = {}
        ad_true = StakeDryRunAdapter(drv)
        with patch.object(
            StakeDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured_true.update(kw) or "ok",
        ):
            self.assertEqual(
                ad_true.prepare_leg(
                    self.URL,
                    "1x2",
                    "Liverpool",
                    5,
                    "1.90",
                    fixture="fx-1",
                    clear_betslip_if_non_empty=True,
                    allow_balance_below_stake=True,
                ),
                "ok",
            )
        self.assertFalse(captured_true["clear_betslip_if_non_empty"])
        self.assertTrue(captured_true["allow_balance_below_stake"])
        _, cands = ad._find_selection_candidates(
            market="1x2", selection="Liverpool", market_id="m-1", selection_id="s-1", event_name="Liverpool - Tottenham"
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(ad._read_candidate_odds(cand), Decimal("1.95"))
        self.assertEqual(ad._read_betslip_payout_cents(), 975)

        # Bare crypto payout without EUR fails closed.
        payout_el._text = "0.00021000"
        self.assertIsNone(ad._read_betslip_payout_cents())

        # Wrong selection label or betslip leg ID fails closed.
        bad_leg = _FakeEl(
            "",
            attrs={"data-fixture-id": "fx-9", "data-market-id": "m-1", "data-selection-id": "s-1"},
            children={
                '[data-testid="betslip-bet-event"]': [_FakeEl("Liverpool - Tottenham")],
                '[data-testid="betslip-bet-selection"]': [_FakeEl("Liverpool")],
                '[data-testid="betslip-odds-payout"]': [_FakeEl("1.95")],
            },
        )
        self.assertTrue(ad._read_betslip_leg_info(bad_leg)["suspended"])
        good_leg = _FakeEl(
            "",
            attrs={"data-fixture-id": "fx-1", "data-market-id": "m-1", "data-selection-id": "s-1"},
            children={
                '[data-testid="betslip-bet-event"]': [_FakeEl("Liverpool - Tottenham")],
                '[data-testid="betslip-bet-selection"]': [_FakeEl("Liverpool")],
                '[data-testid="betslip-odds-payout"]': [_FakeEl("1.95")],
            },
        )
        info = ad._read_betslip_leg_info(good_leg)
        self.assertFalse(info["suspended"])
        self.assertEqual(info["live_odds"], Decimal("1.95"))
        self.assertTrue(ad._verify_betslip_leg_matches(info, selection="Liverpool", selection_id="s-1"))
        self.assertFalse(ad._verify_betslip_leg_matches(info, selection="Draw", selection_id="s-1"))


class TestMonacoBetDryRunAdapter(unittest.TestCase):
    PORTAL = "https://kurzy.monacobet.sk/kurzy"
    OOPIF_URL = "https://ibet-monaco.dualsoft.bet/sport-betting/highlights"

    def test_origin_validation_strict(self) -> None:
        self.assertTrue(_is_dualsoft_origin_url(self.OOPIF_URL))
        for bad in (
            "http://ibet-monaco.dualsoft.bet/sport-betting/highlights",
            "https://ibet-monaco.dualsoft.bet.evil/x",
            "https://user@ibet-monaco.dualsoft.bet/x",
            "https://evil.invalid/",
            "",
        ):
            self.assertFalse(_is_dualsoft_origin_url(bad), bad)

    def test_oopif_attach_health_no_balance_pii_and_fail_closed_betslip(self) -> None:
        def forbid_balance_read():
            raise AssertionError("Must NEVER read player toggle text/balance!")

        toggle = _FakeEl("", on_inner_text=forbid_balance_read)
        user_icon = _FakeEl("")
        iframe_el = _FakeEl("")
        ticket_el = _FakeEl(
            "Kliknutím na kurz začnete stávkovať",
            children={
                "span.ticket-header--matches-nmb": [_FakeEl("0")],
                "div.empty-ticket--wrapper": [_FakeEl("Kliknutím na kurz začnete stávkovať")],
            },
        )
        match_row = _FakeEl(
            "19:00\n19.12.26\nKiel\nMelsungen",
            children={
                "ds-odd button.odd-btn": [
                    _FakeEl("", children={"span.odd-btn--odd": [_FakeEl("1.43")]}),
                    _FakeEl("", children={"span.odd-btn--odd": [_FakeEl("9.59")]}),
                ]
            },
        )
        client = _FakeCdpClient([{"targetId": "t-1", "type": "iframe", "url": self.OOPIF_URL}])
        top = _FakeCdpDriver(
            self.PORTAL,
            {
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]': [toggle],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user': [user_icon],
                "iframe#dynamicIframe": [iframe_el],
            },
            client=client,
        )
        oopif_drv = _FakeCdpDriver(
            self.OOPIF_URL,
            {
                "ds-ticket": [_FakeEl("", visible=False)],  # inline 0x0 Angular custom element
                "ds-ticket .ticket-wrapper": [ticket_el],
                "span.ticket-header--matches-nmb": [_FakeEl("0")],
                "div.empty-ticket--wrapper": [_FakeEl("Kliknutím na kurz začnete stávkovať")],
                "ds-es-match-desk": [_FakeEl("", visible=False)],
                "ds-es-match-desk .es-match-desk--wrapper": [match_row],
            },
            client=client,
        )
        ad = MonacoBetDryRunAdapter(top)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            health = ad.check_session_health(record_audit=False)
            self.assertEqual(health.status, SessionHealthStatus.LOGGED_IN)
            self.assertTrue(health.healthy)
            self.assertIsNone(health.balance_cents)
            self.assertTrue(ad.clear_betslip())
            rows = ad._parse_live_match_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["odds"], [Decimal("1.43"), Decimal("9.59")])
            # Unmatched event/selection fails closed; unsupported market fails closed.
            self.assertEqual(
                ad._find_selection_candidates(market="Asian Handicap", selection="1", market_id="999:", selection_id="s-1", event_name="Kiel - Melsungen")[1],
                [],
            )
            self.assertIsNone(ad._read_betslip_payout_cents())
            self.assertIsNone(ad._locate_stake_input()[1])
            self.assertFalse(ad._verify_betslip_leg_matches({}, selection="Kiel", selection_id="1"))
            self.assertTrue(any(m == "Target.attachToTarget" and p == {"targetId": "t-1", "flatten": True} for m, p, _ in client.sent))

            # Hidden dormant 2FA node must NOT trigger false needs_attention (QA P2 #4).
            hidden_2fa = _FakeEl("", visible=False)
            oopif_drv.elements[",".join(ad.selectors.two_fa_selectors)] = [hidden_2fa]
            h_vis = ad.check_session_health(record_audit=False)
            self.assertEqual(h_vis.status, SessionHealthStatus.LOGGED_IN)
            oopif_drv.elements.pop(",".join(ad.selectors.two_fa_selectors), None)

            # Duplicate DualSoft iframe target must fail closed and detach previous session.
            client.targets.append({"targetId": "t-2", "type": "iframe", "url": self.OOPIF_URL})
            h2 = ad.check_session_health(record_audit=False)
            self.assertEqual(h2.status, SessionHealthStatus.NEEDS_ATTENTION)
            self.assertEqual(h2.attention_reason, "unexpected_frame_chain")
            self.assertTrue(any(m == "Target.detachFromTarget" for m, _, _ in client.sent))

        # Strict portal URL & fixture binding.
        ad2 = MonacoBetDryRunAdapter(top)
        for bad_url, fix in (
            ("https://kurzy.monacobet.sk/other", "m-1"),
            (self.PORTAL, ""),
        ):
            with self.assertRaises(LiveExecutionForbiddenError):
                ad2.prepare_leg(bad_url, "1x2", "Kiel", 5, "1.40", fixture=fix)
        captured = {}
        with patch.object(
            MonacoBetDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured.update(kw) or "ok",
        ):
            self.assertEqual(
                ad2.prepare_leg(self.PORTAL, "1x2", "Kiel", 5, "1.40", fixture="m-1", clear_betslip_if_non_empty=True),
                "ok",
            )
        self.assertFalse(captured["clear_betslip_if_non_empty"])
        self.assertFalse(captured["allow_balance_below_stake"])
        captured_true = {}
        ad3 = MonacoBetDryRunAdapter(top)
        with patch.object(
            MonacoBetDryRunAdapter.__mro__[1],
            "prepare_leg",
            lambda self, m_url, *a, **kw: captured_true.update(kw) or "ok",
        ):
            self.assertEqual(
                ad3.prepare_leg(
                    self.PORTAL,
                    "1x2",
                    "Kiel",
                    5,
                    "1.40",
                    fixture="m-1",
                    clear_betslip_if_non_empty=True,
                    allow_balance_below_stake=True,
                ),
                "ok",
            )
        self.assertFalse(captured_true["clear_betslip_if_non_empty"])
        self.assertTrue(captured_true["allow_balance_below_stake"])

    def test_r27b_dualsoft_1x2_match_betslip_payout_clear_and_unsafe_submit(self) -> None:
        from surebet.execution.adapters.fortuna import _leg_labels
        from surebet.execution.readers.selectors import UNSAFE_ACTION_SELECTORS

        # 1. Submit selectors registered as unsafe (locate-only).
        self.assertIn("button.ticket-payin-btn", UNSAFE_ACTION_SELECTORS["MonacoBetSK"])
        self.assertIn("button.ticket-express-btn", UNSAFE_ACTION_SELECTORS["MonacoBetSK"])

        # 2. Fortuna _leg_labels handles trailing 90:00 regulation badge cleanly.
        raw_90 = "dnes 18:30\nLiverpool - Tottenham\nVýsledok zápasu: 1\n1.87\nFutbal / 1. Anglicko\n90:00"
        self.assertEqual(_leg_labels(raw_90), ("Liverpool - Tottenham", "Výsledok zápasu", "1"))
        raw_bad = "dnes 18:30\nLiverpool - Tottenham\nVýsledok zápasu: 1\n1.87\nFutbal / 1. Anglicko\n99:00"
        self.assertIsNone(_leg_labels(raw_bad))

        # 3. MonacoBetSK DualSoft 1X2 matching, non-empty slip, payout, and close-btn clear.
        client = _FakeCdpClient([{"targetId": "t-1", "type": "iframe", "url": self.OOPIF_URL}])
        top = _FakeCdpDriver(
            self.PORTAL,
            {
                'iframe#dynamicIframe': [_FakeEl()],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]': [_FakeEl("")],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user': [_FakeEl("")],
            },
            client=client,
        )
        b0 = _FakeEl("1.43", children={"span.odd-btn--odd": [_FakeEl("1.43")]})
        b1 = _FakeEl("9.59", children={"span.odd-btn--odd": [_FakeEl("9.59")]})
        b2 = _FakeEl("3.63", children={"span.odd-btn--odd": [_FakeEl("3.63")]})
        col0 = _FakeEl("1.43", children={"ds-odd button.odd-btn": [b0]})
        col1 = _FakeEl("9.59", children={"ds-odd button.odd-btn": [b1]})
        col2 = _FakeEl("3.63", children={"ds-odd button.odd-btn": [b2]})
        odd_row = _FakeEl("1.43 9.59 3.63", children={".odd-col.oddColCount3": [col0, col1, col2]})
        match_row = _FakeEl(
            "Kiel\nMelsungen\n1.43",
            children={
                ".es-match-top--teams.home": [_FakeEl("Kiel")],
                ".es-match-top--teams.away": [_FakeEl("Melsungen")],
                ".odds-row": [odd_row],
            },
        )
        cnt_el = _FakeEl("0")
        emp_el = _FakeEl("Kliknutím na kurz začnete stávkovať")
        oopif_drv = _FakeCdpDriver(
            self.OOPIF_URL,
            {
                "ds-ticket": [_FakeEl("", visible=False)],
                "ds-ticket .ticket-wrapper": [_FakeEl("")],
                "span.ticket-header--matches-nmb": [cnt_el],
                "div.empty-ticket--wrapper": [emp_el],
                "ds-es-match-desk": [_FakeEl("", visible=False)],
                "ds-es-match-desk .es-match-desk--wrapper": [match_row],
            },
            client=client,
        )
        ad = MonacoBetDryRunAdapter(top)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            # Reject ambiguous 2x 3-column .odds-row (QA R27b P2 #1).
            orig_odd_rows = match_row._children[".odds-row"]
            match_row._children[".odds-row"] = [odd_row, odd_row]
            self.assertEqual(
                ad._find_selection_candidates(
                    market="Výsledok zápasu", selection="1", market_id="552:NULL",
                    selection_id="1", event_name="Kiel - Melsungen",
                )[1],
                [],
            )
            match_row._children[".odds-row"] = orig_odd_rows
            # Real DualSoft rows carry a 2nd Over/Under row with ds-special-value-column (line + 2 odds).
            ou_col0 = _FakeEl("57.5", children={"ds-special-value-column": [_FakeEl("57.5")]})
            ou_col1 = _FakeEl("1.85", children={"ds-odd button.odd-btn": [_FakeEl("1.85")]})
            ou_col2 = _FakeEl("1.89", children={"ds-odd button.odd-btn": [_FakeEl("1.89")]})
            ou_row = _FakeEl(
                "57.5 1.85 1.89",
                children={
                    "ds-special-value-column": [_FakeEl("57.5")],
                    ".odd-col.oddColCount3": [ou_col0, ou_col1, ou_col2],
                },
            )
            match_row._children[".odds-row"] = [odd_row, ou_row]
            _sel, cands = ad._find_selection_candidates(
                market="Výsledok zápasu",
                selection="1",
                market_id="552:NULL",
                selection_id="1",
                event_name="Kiel - Melsungen",
            )
            self.assertEqual(cands, [b0])
            self.assertEqual(ad._read_candidate_odds(b0), Decimal("1.43"))

            # Non-empty slip verification + payout readback + close_btn clear.
            cnt_el._text = "1"
            emp_el._visible = False
            home_el = _FakeEl("Kiel", attrs={"class": "ticket-match-teams--team"})
            away_el = _FakeEl("Melsungen", attrs={"class": "ticket-match-teams--team away"})
            tip_el = _FakeEl("Výsledok zápasu • 1\n1.43")
            closed = []
            close_btn = _FakeEl("", attrs={"class": "ticket-match-close-btn"})
            def _do_close():
                closed.append(True)
                cnt_el._text = "0"
                emp_el._visible = True
                oopif_drv.elements["ds-ticket-match .ticket-match--wrapper"] = []
            close_btn.click = _do_close
            leg_el = _FakeEl(
                "Kiel Melsungen Výsledok zápasu • 1 1.43",
                children={
                    ".ticket-match-teams--team": [home_el, away_el],
                    ".ticket-match-teams--team.away": [away_el],
                    ".ticket-match-tip": [tip_el],
                },
            )
            stake_el = _FakeEl("", attrs={"type": "number", "id": "change", "class": "ticket-payin-input-field"})
            stake_sel = 'input.ticket-payin-input-field[type="number"][id="change"]'
            oopif_drv.elements["ds-ticket-match"] = [_FakeEl("", visible=False)]
            oopif_drv.elements["ds-ticket-match .ticket-match--wrapper"] = [leg_el]
            oopif_drv.elements["ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn"] = [close_btn]
            oopif_drv.elements[stake_sel] = [stake_el]
            oopif_drv.elements[".ticket-details-max-win"] = [_FakeEl("MAX VÝHRA:\n7.15 €")]
            self.assertTrue(ad._stake_field_matches(stake_el, stake_sel))

            # Reject missing market_label inside .ticket-match-tip (QA R27b P2 #2).
            tip_el._text = "1\n1.43"
            self.assertTrue(ad._read_betslip_leg_info(leg_el)["suspended"])
            tip_el._text = "Výsledok zápasu • 1\n1.43"

            info = ad._read_betslip_leg_info(leg_el)
            self.assertFalse(info["suspended"])
            self.assertEqual(info["selection_id"], "1")
            self.assertEqual(info["live_odds"], Decimal("1.43"))
            self.assertTrue(ad._verify_betslip_leg_matches(info, selection="1", selection_id="1"))
            self.assertTrue(ad._leg_labels_match(info, market="Výsledok zápasu", selection="1", event_name="Kiel - Melsungen"))
            with patch("surebet.execution.adapters.monacobet._evaluate", return_value=False):
                self.assertEqual(ad._read_betslip_payout_cents(), 715)
            self.assertTrue(ad.clear_betslip())
            self.assertEqual(closed, [True])

    def test_r27b_synottip_mobx_errors_and_span_value_payout(self) -> None:
        from pathlib import Path
        src = Path("surebet/execution/adapters/synottip.py").read_text(encoding="utf-8")
        self.assertIn("const errs = toArr(s.errors);", src)
        self.assertIn("_text(matching[0], 'span.value')", src)
        # Verify Synottip _wrapper JS handles MobX-like iterable errors (empty vs non-empty) cleanly.
        self.assertNotIn("Array.isArray(s.errors) ? s.errors.length === 0", src)

    def _make_monaco_health_harness(self):
        toggle = _FakeEl("", on_inner_text=lambda: "")
        user_icon = _FakeEl("")
        iframe_el = _FakeEl("")
        ticket_el = _FakeEl(
            "Kliknutím na kurz začnete stávkovať",
            children={
                "span.ticket-header--matches-nmb": [_FakeEl("0")],
                "div.empty-ticket--wrapper": [_FakeEl("Kliknutím na kurz začnete stávkovať")],
            },
        )
        client = _FakeCdpClient([{"targetId": "t-1", "type": "iframe", "url": self.OOPIF_URL}])
        top = _FakeCdpDriver(
            self.PORTAL,
            {
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]': [toggle],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user': [user_icon],
                "iframe#dynamicIframe": [iframe_el],
            },
            client=client,
        )
        oopif_drv = _FakeCdpDriver(
            self.OOPIF_URL,
            {
                "ds-ticket": [_FakeEl("", visible=False)],
                "ds-ticket .ticket-wrapper": [ticket_el],
                "span.ticket-header--matches-nmb": [_FakeEl("0")],
                "div.empty-ticket--wrapper": [_FakeEl("Kliknutím na kurz začnete stávkovať")],
            },
            client=client,
        )
        ad = MonacoBetDryRunAdapter(top)
        return client, top, oopif_drv, ad

    def test_r32_monacobet_transport_error_and_http_5xx_short_circuit_without_oopif(self) -> None:
        from surebet.execution.pilot_audit import AuditAttemptSession

        client, top, oopif_drv, ad = self._make_monaco_health_harness()
        oopif_calls = 0
        shot_calls = 0
        orig_oopif = ad._composite.oopif

        def _counting_oopif():
            nonlocal oopif_calls
            oopif_calls += 1
            return orig_oopif()

        def _counting_shot(*, full_page: bool = False):
            nonlocal shot_calls
            del full_page
            shot_calls += 1
            return b"png"

        ad._composite.oopif = _counting_oopif
        top.screenshot = _counting_shot

        class _FakePilotAudit(AuditAttemptSession):
            def __init__(self):
                self.steps = []

            def record_step(self, **kwargs):
                self.steps.append(kwargs)
                return len(self.steps)

        audit = _FakePilotAudit()
        # 1. is_broken=True with record_audit=True must NOT touch oopif() or screenshot() or emit unexpected_frame_chain.
        client.is_broken = True
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            res_broken = ad.check_session_health(record_audit=True, audit=audit)
        self.assertEqual(res_broken.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(res_broken.logged_in)
        self.assertFalse(res_broken.healthy)
        self.assertTrue(res_broken.needs_attention)
        self.assertEqual(res_broken.attention_reason, "transport_error")
        self.assertEqual(res_broken.detail, "transport_error")
        self.assertNotEqual(res_broken.attention_reason, "unexpected_frame_chain")
        self.assertEqual(res_broken.audit_step_seq, 1)
        self.assertEqual(oopif_calls, 0)
        self.assertEqual(shot_calls, 0)
        client.is_broken = False

        # 2. Non-empty response_meta.error_text -> transport_error without oopif().
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            res_err = ad.check_session_health(
                record_audit=True,
                audit=audit,
                response_meta={"error_text": "net::ERR_CONNECTION_RESET"},
            )
        self.assertEqual(res_err.attention_reason, "transport_error")
        self.assertEqual(res_err.detail, "transport_error")
        self.assertEqual(oopif_calls, 0)
        self.assertEqual(shot_calls, 0)

        # 3. HTTP 502 and 503 -> http_502 / http_503 (never unexpected_frame_chain, never oopif()).
        for code in (502, 503):
            with self.subTest(status=code):
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
                    res_5xx = ad.check_session_health(
                        record_audit=True,
                        audit=audit,
                        response_meta={"status": code},
                    )
                self.assertEqual(res_5xx.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertTrue(res_5xx.needs_attention)
                self.assertEqual(res_5xx.attention_reason, f"http_{code}")
                self.assertEqual(res_5xx.detail, f"http_{code}")
                self.assertEqual(oopif_calls, 0)

        # 4. HTTP 401/403/407/429 remain strictly fail-closed via normal super() gate path (both with & without OOPIF).
        for code in (401, 403, 407, 429):
            with self.subTest(fail_closed_status=code, with_oopif=True):
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
                    res_4xx = ad.check_session_health(
                        record_audit=False,
                        response_meta={"status": code},
                    )
                self.assertFalse(res_4xx.healthy)
                self.assertFalse(res_4xx.logged_in)
                self.assertNotIn("unexpected_frame_chain", res_4xx.detail)
                self.assertIn(str(code), res_4xx.detail)

        client.targets.clear()
        for code in (401, 403, 407, 429):
            with self.subTest(fail_closed_status=code, with_oopif=False):
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
                    res_4xx = ad.check_session_health(
                        record_audit=False,
                        response_meta={"status": code},
                    )
                self.assertFalse(res_4xx.healthy)
                self.assertFalse(res_4xx.logged_in)
                self.assertNotIn("unexpected_frame_chain", res_4xx.detail)
                self.assertIn(str(code), res_4xx.detail)

    def test_r32_monacobet_check_login_2x_gate_slim_dom_and_fail_closed_gates(self) -> None:
        from surebet.execution.adapters.monacobet import _MONACOBET_PLAYER_TOGGLE, _MONACOBET_USER_ICON
        from surebet.execution.readers.models import AccessGateKind, AccessGateSignals, AccessGateVerdict
        from surebet.execution.readers.waf import detect_access_gate as real_detect

        client, top, oopif_drv, ad = self._make_monaco_health_harness()
        seen_views = []

        def _counting_gate(page, bookmaker, response_meta=None, **kw):
            seen_views.append(page.url)
            return real_detect(page, bookmaker, response_meta=response_meta, **kw)

        with (
            patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv),
            patch("surebet.execution.adapters.monacobet.detect_access_gate", side_effect=_counting_gate),
            patch("surebet.execution.adapters.base.detect_access_gate", side_effect=_counting_gate),
        ):
            res = ad.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_IN)
        self.assertTrue(res.healthy)
        # Exactly 2x total: 1x top frame + 1x OOPIF (NOT 3x).
        self.assertEqual(seen_views, [self.PORTAL, self.OOPIF_URL])

        # _capture_dom_html on auth/header selectors captures top-frame snippet (never full OOPIF outer_html(None)).
        top_calls = []
        oopif_calls = []

        def _top_outer(sel=None):
            top_calls.append(sel)
            if sel == _MONACOBET_PLAYER_TOGGLE:
                return '<a data-test-role="menu__toggle menu__toggle--player"><span>123.45 EUR</span><input type="password" value="secret">ok</a>'
            return ""

        def _oopif_outer(sel=None):
            oopif_calls.append(sel)
            return f"<div>oopif:{sel}</div>"

        top.outer_html = _top_outer
        oopif_drv.outer_html = _oopif_outer
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            auth_html = ad._capture_dom_html((*ad.selectors.logged_in_indicators, "header"))
            self.assertIsNotNone(auth_html)
            self.assertIn("menu__toggle", auth_html)
            self.assertNotIn("secret", auth_html)
            self.assertNotIn("123.45", auth_html)
            self.assertIn("[redacted]", auth_html)
            self.assertEqual(top_calls[0], _MONACOBET_USER_ICON)
            self.assertEqual(top_calls[1], _MONACOBET_PLAYER_TOGGLE)
            self.assertEqual(oopif_calls, [])
            self.assertNotIn(None, top_calls)

            # When no auth/header selector matches, return None (never fall back to full OOPIF outer_html(None)).
            top.outer_html = lambda sel=None: (top_calls.append(sel) or "")
            top_calls.clear()
            oopif_calls.clear()
            self.assertIsNone(ad._capture_dom_html((*ad.selectors.logged_in_indicators, "header")))
            self.assertEqual(oopif_calls, [])
            self.assertNotIn(None, top_calls)

            # Betslip selectors still delegate to OOPIF via super()._capture_dom_html.
            oopif_calls.clear()
            slip_html = ad._capture_dom_html(ad.selectors.betslip_wrapper)
            self.assertEqual(slip_html, "<div>oopif:ds-ticket .ticket-wrapper</div>")
            self.assertEqual(oopif_calls, ["ds-ticket .ticket-wrapper"])

        # Top-frame WAF / CAPTCHA / login_input / 2FA still fail closed.
        for label, verdict in (
            ("top_waf", AccessGateVerdict(True, AccessGateKind.CLOUDFLARE_WAF, "cf")),
            ("top_captcha", AccessGateVerdict(True, AccessGateKind.CAPTCHA, "captcha")),
            ("top_login", AccessGateVerdict(False, AccessGateKind.NONE, "", signals=AccessGateSignals(has_login_input=True))),
        ):
            with self.subTest(case=label):
                with (
                    patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv),
                    patch("surebet.execution.adapters.monacobet.detect_access_gate", return_value=verdict),
                ):
                    r = ad.check_session_health(record_audit=False)
                    self.assertFalse(r.healthy)
                    self.assertEqual(r.status, SessionHealthStatus.NEEDS_ATTENTION)

        top.elements[ad.selectors.two_fa_selectors[0]] = [_FakeEl("2FA", visible=True)]
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            r_2fa_top = ad.check_session_health(record_audit=False)
        self.assertFalse(r_2fa_top.healthy)
        self.assertEqual(r_2fa_top.attention_reason, "two_factor_challenge")
        top.elements.pop(ad.selectors.two_fa_selectors[0], None)

        # OOPIF WAF / CAPTCHA / login_input / 2FA still fail closed via super().
        for label, verdict in (
            ("oopif_waf", AccessGateVerdict(True, AccessGateKind.CLOUDFLARE_WAF, "cf")),
            ("oopif_captcha", AccessGateVerdict(True, AccessGateKind.CAPTCHA, "captcha")),
            ("oopif_login", AccessGateVerdict(False, AccessGateKind.NONE, "", signals=AccessGateSignals(has_login_input=True))),
        ):
            with self.subTest(case=label):
                with (
                    patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv),
                    patch("surebet.execution.adapters.base.detect_access_gate", return_value=verdict),
                ):
                    r = ad.check_session_health(record_audit=False)
                    self.assertFalse(r.healthy)
                    self.assertFalse(r.logged_in)

        oopif_drv.elements[ad.selectors.two_fa_selectors[0]] = [_FakeEl("2FA", visible=True)]
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_drv):
            r_2fa_oopif = ad.check_session_health(record_audit=False)
        self.assertFalse(r_2fa_oopif.healthy)
        self.assertEqual(r_2fa_oopif.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertIn("2fa_selector:", r_2fa_oopif.attention_reason)


if __name__ == "__main__":
    unittest.main()
