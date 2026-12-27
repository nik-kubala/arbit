"""Offline regression tests for R26f live DOM fixes (zero Playwright required)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import importlib.machinery
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    PrepareLegResult,
    SessionHealthResult,
    SessionHealthStatus,
    _LegIdentity,
    _norm_ci,
)
from surebet.execution.adapters.driver import (
    ActiveCdpElement,
    ActiveCdpPageDriver,
    BoundingBox,
    NavigationResponse,
)
from surebet.execution.adapters.nike import NIKE_ACTIVE_SELECTORS, NikeSKAdapter
from surebet.execution.adapters.tipos import (
    TIPOS_ACTIVE_SELECTORS,
    TiposDryRunAdapter,
    _norm_dash,
    _rate_parts,
)
from surebet.execution.pilot_exec_bridge import arb_opp_to_pilot_opportunity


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
        on_click=None,
        on_fill=None,
    ) -> None:
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._value = value
        self._on_click = on_click
        self._on_fill = on_fill
        self.clicks = 0
        self.fills: list[str] = []

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def inner_text(self) -> str:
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
        if self._on_click is not None:
            self._on_click()

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self._value = value
        self.fills.append(value)
        if self._on_fill is not None:
            self._on_fill(value)

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            key = part.strip()
            out.extend(self._children.get(key, ()))
        return out


class _FakeCdpEl(_FakeEl):
    """Lightweight ActiveCdpElement-compatible stub for TiposDryRunAdapter unit tests."""

    def __init__(self, *args, eval_fn=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._eval_fn = eval_fn

    def _call_on_remote(self, function_declaration: str, arguments=None, *, handle: bool = False):
        del handle
        arg = arguments[0]["value"] if arguments else None
        if self._eval_fn is None:
            return None
        return self._eval_fn(function_declaration, arg)


class _FakeDriver:
    def __init__(self, url: str, elements: dict[str, list[_FakeEl]]) -> None:
        self.url = url
        self.elements = elements

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        self.url = url
        return NavigationResponse(url=url, status=200, content_type="text/html")

    def title(self) -> str:
        return ""

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            key = part.strip()
            out.extend(self.elements.get(key, ()))
        return out

    def screenshot(self, *, full_page: bool = False) -> bytes | None:
        del full_page
        return None

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return "<div></div>"

    def wait_ms(self, ms: int) -> None:
        del ms

    def readonly_page_view(self):
        return type(
            "_ROView",
            (),
            {
                "url": self.url,
                "title": lambda _s: "",
                "locator": lambda _s, _sel: type("_Loc", (), {"count": lambda _l: 0, "first": None})(),
            },
        )()


class _MockTiposDriver(_FakeDriver):
    pass


def _make_tipos_adapter(driver: _FakeDriver) -> TiposDryRunAdapter:
    with patch.object(TiposDryRunAdapter, "__init__", lambda self, drv, **kw: None):
        ad = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
    ad._driver = driver
    ad._bookmaker = "Tipos"
    ad._selectors = TIPOS_ACTIVE_SELECTORS
    ad._action_timeout_s = 1.0
    ad._poll_interval_s = 0.01
    ad._clock = lambda: 1000.0
    ad._audit = None
    ad._default_audit = None
    ad._pilot_guard = None
    ad._audit_market = ()
    ad._last_hit_error = None
    ad._event_id = "3090040"
    ad._target = None
    return ad


def _make_nike_adapter(driver: _FakeDriver) -> NikeSKAdapter:
    return NikeSKAdapter(driver, poll_interval_s=0.01, action_timeout_s=0.2)


class TestR26fLiveDomFixes(unittest.TestCase):
    def test_tipos_wrapper_fiber_walk_and_multiticket_contract(self) -> None:
        seen_exprs: list[str] = []

        def eval_fn(expr: str, _arg):
            seen_exprs.append(expr)
            # Simulate live depth-1 fiber, tickets_len=5 (all logged in, all OTB off, all empty).
            return [True, False, []]

        wrap_el = _FakeCdpEl("TIKET\nPREDAJ (0)\nRýchla stávka\nVáš tiket neobsahuje žiadne tipy.", eval_fn=eval_fn)
        drv = _FakeDriver(
            "https://tipkurz.etipos.sk/zapas/3090040",
            {".ticket-main-wrapper": [wrap_el]},
        )
        ad = _make_tipos_adapter(drv)
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
            w = ad._wrapper()
            self.assertEqual(w, [True, False, []])
            self.assertIn("fiber.return", seen_exprs[0])
            self.assertIn("w.tickets.length < 1", seen_exprs[0])
            self.assertIn("w.tickets.every(t => t.isOTBSettingSet === false)", seen_exprs[0])
            self.assertTrue(ad.check_session_health(record_audit=False).healthy)

    def test_tipos_wrapper_fails_closed_on_otb_or_guest_or_missing_fiber(self) -> None:
        for ret, expect_status, expect_empty in (
            ([True, True, []], SessionHealthStatus.LOGGED_IN, False),
            ([False, False, []], SessionHealthStatus.LOGGED_OUT, False),
            (None, SessionHealthStatus.NEEDS_ATTENTION, False),
            ([True, False, ["foreign-key"]], SessionHealthStatus.LOGGED_IN, False),
        ):
            with self.subTest(ret=ret):
                wrap_el = _FakeCdpEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a, r=ret: r)
                drv = _FakeDriver(
                    "https://tipkurz.etipos.sk/zapas/3090040",
                    {".ticket-main-wrapper": [wrap_el]},
                )
                ad = _make_tipos_adapter(drv)
                with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
                    h = ad.check_session_health(record_audit=False)
                    self.assertEqual(h.status, expect_status)
                    self.assertEqual(ad._is_betslip_clean_empty()[0], expect_empty)

    def test_tipos_rate_parts_and_dash_norm(self) -> None:
        self.assertEqual(_rate_parts(_FakeEl("Remíza\n34,63")), ("Remíza", "34,63"))
        self.assertEqual(_rate_parts(_FakeEl("2\n10,12")), ("2", "10,12"))
        self.assertEqual(_rate_parts(_FakeEl("only-one-line")), (None, None))
        self.assertEqual(_norm_dash("CSM CSU Oradea – CSM Ploiesti"), _norm_dash("CSM CSU Oradea - CSM Ploiesti"))

    def test_tipos_find_selection_without_tooltip_and_numeric_label(self) -> None:
        # Matches live 3090040 rate 2 ("Víťaz (vrátane predĺženia)", label="2", no tooltip).
        key = "3090040-0-13d441992569-441992569_1196348674"
        rate_el = _FakeCdpEl(
            "2\n10,12",
            eval_fn=lambda expr, arg: (
                {"key": key, "bad": None, "selectable": True, "market_match": True, "odd_name": "2"}
                if isinstance(arg, dict)
                else [True, False, []]
            ),
        )
        wrap_el = _FakeCdpEl(
            "Váš tiket neobsahuje žiadne tipy.",
            eval_fn=lambda _e, _a: [True, False, []],
        )
        drv = _FakeDriver(
            "https://tipkurz.etipos.sk/zapas/3090040",
            {
                ".ticket-main-wrapper": [wrap_el],
                ".event-detail-title": [_FakeEl("CSM CSU Oradea - CSM Ploiesti")],
                '.event-detail-page .event-detail-content div.rate-btn[data-test-role="rate"]': [rate_el],
            },
        )
        ad = _make_tipos_adapter(drv)
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
            _sel, cands = ad._find_selection_candidates(
                market="Víťaz (vrátane predĺženia)",
                selection="2",
                market_id="441992569",
                selection_id="1196348674",
                event_name="CSM CSU Oradea – CSM Ploiesti",
            )
            self.assertEqual(len(cands), 1)
            self.assertEqual(ad._target[3], "2")
            self.assertEqual(ad._read_candidate_odds(cands[0]), Decimal("10.12"))
            # Wrong selection ("1") must fail closed.
            _sel2, cands_bad = ad._find_selection_candidates(
                market="Víťaz (vrátane predĺženia)",
                selection="1",
                market_id="441992569",
                selection_id="1196348674",
                event_name="CSM CSU Oradea - CSM Ploiesti",
            )
            self.assertEqual(cands_bad, [])

    def test_tipos_clear_already_empty_and_owned_leg(self) -> None:
        state = {"keys": [], "empty": True}

        def wrap_eval(_e, _a):
            return [True, False, list(state["keys"])]

        def remove_click() -> None:
            state["keys"] = []
            state["empty"] = True
            drv.elements['[data-test-role="tips__item"]'] = []
            wrap_el._text = "Váš tiket neobsahuje žiadne tipy."

        wrap_el = _FakeCdpEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=wrap_eval)
        drv = _FakeDriver("https://tipkurz.etipos.sk/zapas/3090040", {".ticket-main-wrapper": [wrap_el]})
        ad = _make_tipos_adapter(drv)
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
            self.assertTrue(ad.clear_prepared_leg(None))

            # Now simulate an owned single leg on slip.
            key = "3090040-0-13d441992569-441992569_1196348674"
            state["keys"] = [key]
            state["empty"] = False
            wrap_el._text = "CSM CSU Oradea - CSM Ploiesti"
            ad._target = (key, "CSM CSU Oradea - CSM Ploiesti", "Víťaz (vrátane predĺženia)", "2", "2", "1196348674")
            rem_btn = _FakeEl("Odstrániť", attrs={"type": "button", "data-test-role": "tips__remove"}, on_click=remove_click)
            leg_el = _FakeEl(
                "CSM CSU Oradea - CSM Ploiesti\nVíťaz (vrátane predĺženia)\nTip: 2\n10,12",
                attrs={"data-selection-id": "1196348674"},
                children={
                    ".event-name": [_FakeEl("CSM CSU Oradea - CSM Ploiesti")],
                    ".game-name": [_FakeEl("Víťaz (vrátane predĺženia)\nTip: 2")],
                    ".tip-rate": [_FakeEl("10,12")],
                    '[data-test-role="tips__remove"]': [rem_btn],
                },
            )
            drv.elements['[data-test-role="tips__item"]'] = [leg_el]
            identity = ad._leg_identity(
                leg_el,
                ad._read_betslip_leg_info(leg_el),
                market="Víťaz (vrátane predĺženia)",
                selection="2",
                market_id="441992569",
                selection_id="1196348674",
            )
            self.assertIsNotNone(identity)
            prep = PrepareLegResult(
                ready=False,
                status=AdapterPrepareStatus.ODDS_DROPPED,
                bookmaker="Tipos",
                match_url="https://tipkurz.etipos.sk/zapas/3090040",
                market="Víťaz (vrátane predĺženia)",
                selection="2",
                stake_eur=5,
                min_acceptable_odds=Decimal("10.50"),
                prepared_at=1000.0,
                market_id="441992569",
                selection_id="1196348674",
                _leg_identity=identity,
            )
            # Foreign key in wrapper must fail closed with 0 clicks.
            state["keys"] = ["other-key"]
            self.assertFalse(ad.clear_prepared_leg(prep))
            self.assertEqual(rem_btn.clicks, 0)
            # Restored owned key removes cleanly and confirms empty.
            state["keys"] = [key]
            self.assertTrue(ad.clear_prepared_leg(prep))
            self.assertEqual(rem_btn.clicks, 1)

    def test_nike_leg_labels_match_hyphen_prefix_and_rejects_mismatches(self) -> None:
        drv = _FakeDriver("https://www.nike.sk/tipovanie/zapas/1016985783", {})
        ad = _make_nike_adapter(drv)
        info = {
            "match_text": "CSM OradeavsCSM Ploiesti",
            "selection_text": "Handicap vrátane predĺženiaCSM Ploiesti +29.5",
        }
        self.assertTrue(
            ad._leg_labels_match(
                info,
                market="CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia",
                selection="CSM Ploiesti +29.5",
                event_name="CSM Oradea - CSM Ploiesti",
            )
        )
        # Also verify spaced hyphen and colon prefix forms.
        self.assertTrue(
            ad._leg_labels_match(
                info,
                market="CSM Oradea - CSM Ploiesti: Handicap vrátane predĺženia",
                selection="CSM Ploiesti +29.5",
                event_name="CSM Oradea - CSM Ploiesti",
            )
        )
        # Wrong market / wrong line / wrong teams must fail closed.
        for bad_info, bad_market, bad_sel in (
            ({**info, "selection_text": "1.polčas handicapCSM Ploiesti +29.5"}, "CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia", "CSM Ploiesti +29.5"),
            ({**info, "selection_text": "Handicap vrátane predĺženiaCSM Ploiesti +28.5"}, "CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia", "CSM Ploiesti +29.5"),
            ({**info, "match_text": "CSM PloiestivsCSM Oradea"}, "CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia", "CSM Ploiesti +29.5"),
            (info, "CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia", "CSM Oradea -29.5"),
        ):
            self.assertFalse(
                ad._leg_labels_match(bad_info, market=bad_market, selection=bad_sel, event_name="CSM Oradea - CSM Ploiesti")
            )

    def test_nike_clear_prepared_leg_and_foreign_refusal(self) -> None:
        empty_el = _FakeEl("Váš tiket je prázdny", visible=False)
        hdr = _FakeEl(
            "",
            children={'[data-atid="infobox-deposit-value"]': [_FakeEl("60,00 €")]},
        )
        drv = _FakeDriver("https://www.nike.sk/tipovanie/zapas/1016985783", {})
        ad = _make_nike_adapter(drv)

        def on_remove() -> None:
            drv.elements['[data-atid="ts-pick-view"]'] = []
            drv.elements['[data-atid="te-pick-close-button"]'] = []
            empty_el._visible = True

        rem_svg = _FakeEl("", attrs={"data-atid": "te-pick-close-button"}, on_click=on_remove)
        leg_el = _FakeEl(
            "CSM OradeavsCSM Ploiesti\nHandicap vrátane predĺženiaCSM Ploiesti +29.5\n1.87",
            attrs={"id": "te-pick-simple-974906355-50", "data-atid": "ts-pick-view"},
            children={
                '[data-atid="te-pick-odds"]': [_FakeEl("1.87")],
                '[data-atid="te-pick-close-button"]': [rem_svg],
            },
        )
        drv.elements.update({
            'header[data-atid="header-container"]': [hdr],
            '[data-atid="ts-pick-view"]': [leg_el],
            '[data-atid="te-pick-close-button"]': [rem_svg],
            ".te-empty .te-empty-text": [empty_el],
        })
        info = ad._read_betslip_leg_info(leg_el)
        self.assertEqual((info["market_id"], info["selection_id"]), ("974906355", "50"))
        identity = ad._leg_identity(
            leg_el,
            info,
            market="CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia",
            selection="CSM Ploiesti +29.5",
            market_id="974906355",
            selection_id="50",
        )
        self.assertIsNotNone(identity)
        # Pre-existing foreign slip status refuses removal even if identity happens to be present.
        foreign_prep = PrepareLegResult(
            ready=False,
            status=AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
            bookmaker="NikeSK",
            match_url="https://www.nike.sk/tipovanie/zapas/1016985783",
            market="CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia",
            selection="CSM Ploiesti +29.5",
            stake_eur=5,
            min_acceptable_odds=Decimal("1.90"),
            prepared_at=1000.0,
            market_id="974906355",
            selection_id="50",
            _leg_identity=identity,
        )
        self.assertFalse(ad.clear_prepared_leg(foreign_prep))
        self.assertEqual(rem_svg.clicks, 0)
        # Post-identity ODDS_DROPPED removes owned item and confirms empty text.
        owned_abort = replace(foreign_prep, status=AdapterPrepareStatus.ODDS_DROPPED)
        self.assertTrue(ad.clear_prepared_leg(owned_abort))
        self.assertEqual(rem_svg.clicks, 1)
        self.assertEqual(ad._confirmed_empty(), (True, "ok"))

    def test_broker_owned_cleanup_cache_never_marks_submit_ready(self) -> None:
        broker_path = Path(__file__).resolve().parents[3] / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"
        loader = importlib.machinery.SourceFileLoader("_exec_broker_r26f", str(broker_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        class _Pool:
            desired_warm = False

            def __init__(self) -> None:
                self.cleared_args = []

            def has_active_slot(self, bk: str) -> bool:
                return bk == "NikeSK"

            def acquire_slot_adapter(self, bk: str, *, pilot_guard=None):
                del bk, pilot_guard
                raise AssertionError("should not acquire")

            def clear_prepared_slot(self, bk: str, prep, *, audit=None):
                del audit
                self.cleared_args.append((bk, prep))
                return prep is not None

            def retire_slot(self, bk: str, *, reason: str) -> None:
                del bk, reason

            def close_slot(self, bk: str) -> None:
                del bk

            def warm_sync(self, *args, **kwargs):
                return {}

            def warm_status(self):
                return {"state": "off", "desired_warm": False, "browsers": {}}

        with TemporaryDirectory() as tmp:
            pool = _Pool()
            handler = mod.ExecBrokerHandler(audit_dir=tmp, browser_manager=pool, lock_file="")
            session = object()
            handler._active_attempt_id = "20261219-145000_aaaaaaaa"
            handler._active_audit_session = session
            handler._pair = ("NikeSK", "Tipos")
            handler._touched_slots.add("NikeSK")
            handler._last_activity_ts = time.monotonic()
            fake_id = _LegIdentity(("m", "s", "1", "2"), None, ((), ()), ("", "", ""))
            prep = PrepareLegResult(
                ready=False,
                status=AdapterPrepareStatus.ODDS_DROPPED,
                bookmaker="NikeSK",
                match_url="https://www.nike.sk/tipovanie/zapas/1",
                market="m",
                selection="s",
                stake_eur=5,
                min_acceptable_odds=Decimal("2.00"),
                prepared_at=1000.0,
                observed_odds=Decimal("1.90"),
                market_id="1",
                selection_id="2",
                _leg_identity=fake_id,
            )
            bad_prep = replace(prep, status=AdapterPrepareStatus.SELECTION_AMBIGUOUS, observed_odds=None)
            handler._publish_prepare("NikeSK", session, bad_prep, "warm", 0.0)
            self.assertNotIn("NikeSK", handler._prepared_cache)
            self.assertNotIn("NikeSK", handler._submit_ready)
            self.assertIs(handler._owned_cleanup_cache["NikeSK"], bad_prep)
            res = handler.handle({
                "op": "clear_betslips_and_park",
                "attempt_id": "20261219-145000_aaaaaaaa",
                "bookmakers": ["NikeSK", "Tipos"],
                "park": False,
            })
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["cleared"], ["NikeSK"])
            self.assertEqual(pool.cleared_args, [("NikeSK", bad_prep)])
            self.assertEqual(handler._owned_cleanup_cache, {})

    def test_bridge_derives_per_leg_event_name_from_home_away(self) -> None:
        raw = {
            "key": "k1",
            "sport": "basketball",
            "market": "pts_ah_-29.5",
            "home": "CSM Oradea",
            "away": "CSM Ploiesti",
            "event": {"sport": "basketball", "home": "CSM Oradea", "away": "CSM Ploiesti", "start": 2000000000},
            "legs": [
                {
                    "bookmaker": "NikeSK",
                    "fixture": "1016985783",
                    "market_id": "974906355",
                    "selection_id": "50",
                    "outcome": "away",
                    "price": "1.87",
                    "confirmed_at": 1000.0,
                    "home": "CSM Oradea",
                    "away": "CSM Ploiesti",
                    "market_name": "CSM Oradea-CSM Ploiesti Handicap vrátane predĺženia",
                    "selection_name": "CSM Ploiesti +29.5",
                },
                {
                    "bookmaker": "Tipos",
                    "fixture": "3090040",
                    "market_id": "442266824",
                    "selection_id": "1196980612",
                    "outcome": "home",
                    "price": "2.19",
                    "confirmed_at": 1000.0,
                    "home": "CSM CSU Oradea",
                    "away": "CSM Ploiesti",
                    "market_name": "Handicap (vrátane predĺženia)",
                    "selection_name": "Tím 1 (-29.5)",
                },
            ],
        }
        opp = arb_opp_to_pilot_opportunity(raw, now_ts=1000.0)
        self.assertIsNotNone(opp)
        self.assertEqual(opp.legs[0].event_name, "CSM Oradea - CSM Ploiesti")
        self.assertEqual(opp.legs[1].event_name, "CSM CSU Oradea - CSM Ploiesti")


class R26gLiveDomAndFenceTests(unittest.TestCase):
    def test_fence_js_top_frame_float32_and_concentric_focus_border(self) -> None:
        import json
        import shutil
        import subprocess
        from surebet.execution.adapters.driver import _FENCE_JS

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = r"""
const fence = (""" + _FENCE_JS + r""");
function makeCase({tag='input', type='text', box=[953, 604.5, 230.125, 38], dx=0, dy=0, shiftAt=null, shiftBox=null, form=null, parent=false, activeAfterDown=true}) {
  const listeners = new Map();
  let curBox = box.slice();
  let active = null;
  class HTMLInputElement {}
  class HTMLFormElement {}
  const doc = {
    activeElement: null,
    hasFocus: () => true,
    elementFromPoint: () => el,
    querySelector: () => null,
    createTreeWalker: () => ({nextNode: () => false}),
  };
  const win = {
    top: null,
    addEventListener: (name, fn) => { if (!listeners.has(name)) listeners.set(name, []); listeners.get(name).push(fn); },
    removeEventListener: (name, fn) => { const a = listeners.get(name) || []; listeners.set(name, a.filter(x => x !== fn)); },
  };
  win.top = win;
  const el = tag === 'input' ? new HTMLInputElement() : {};
  Object.assign(el, {
    tagName: tag.toUpperCase(),
    type,
    isConnected: true,
    readOnly: false,
    form: form ? Object.assign(new HTMLFormElement(), {isConnected: true, action: '', target: '', method: 'get', enctype: '', noValidate: false}) : null,
    parentElement: null,
    onclick: null, onpointerdown: null, onmousedown: null,
    clientLeft: 0, clientTop: 0,
    value: '',
    isContentEditable: false,
    getAttributeNames: () => ['type', 'data-test'],
    getAttribute: k => k === 'type' ? type : (k === 'data-test' ? 'betslip-payin-input' : null),
    matches: sel => {
      if (sel === ':autofill') return false;
      if (sel === 'button,input') return tag === 'button' || tag === 'input';
      if (sel === 'input,textarea,select,iframe') return tag === 'input';
      return false;
    },
    querySelector: () => null,
    contains: n => n === el,
    getBoundingClientRect: () => ({left: curBox[0], top: curBox[1], width: curBox[2], height: curBox[3]}),
    addEventListener: () => {},
    removeEventListener: () => {},
    innerText: 'OK',
    textContent: 'OK',
  });
  globalThis.window = win;
  globalThis.document = doc;
  globalThis.HTMLInputElement = HTMLInputElement;
  globalThis.HTMLFormElement = HTMLFormElement;
  globalThis.NodeFilter = {SHOW_TEXT: 4, FILTER_REJECT: 2, FILTER_ACCEPT: 1};
  globalThis.Event = {NONE: 0};
  globalThis.getComputedStyle = () => ({opacity: '1', visibility: 'visible', pointerEvents: 'auto', borderLeftWidth: '0px', borderTopWidth: '0px'});

  const cx = Math.round(box[0] + box[2] / 2);
  const cy = Math.round(box[1] + box[3] / 2);
  const proof = fence(el, [cx, cy, parent]);
  if (shiftAt === 'pre_arm') curBox = shiftBox.slice();
  const arm = proof('arm');
  if (!arm) return {armOk: false, stopOk: false};
  for (const name of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
    if (shiftAt === name) curBox = shiftBox.slice();
    if (name === 'mousedown' && activeAfterDown) doc.activeElement = el;
    const ev = {
      isTrusted: true, type: name, button: 0,
      clientX: name.startsWith('pointer') ? cx + dx : cx,
      clientY: name.startsWith('pointer') ? cy + dy : cy,
      target: el, eventPhase: 0, defaultPrevented: false,
      composedPath: () => [el],
      preventDefault() { this.defaultPrevented = true; },
      stopImmediatePropagation() {},
    };
    for (const fn of (listeners.get(name) || []).slice()) fn(ev);
  }
  return {armOk: true, stopOk: proof('stop') === true};
}
const results = {
  nike_float32_ok: makeCase({tag: 'button', type: 'button', box: [277.20703125, 265.48828125, 308.0859375, 26.50390625], dx: 0.000030517578125}),
  top_frame_1px_rejected: makeCase({tag: 'button', type: 'button', box: [277, 265, 308, 26], dx: 1.0}),
  fortuna_concentric_focus_ok: makeCase({shiftAt: 'pointerup', shiftBox: [954, 605.5, 228.125, 36]}),
  offcenter_shift_rejected: makeCase({shiftAt: 'pointerup', shiftBox: [963, 604.5, 230.125, 38]}),
  pre_mousedown_shift_rejected: makeCase({shiftAt: 'pointerdown', shiftBox: [954, 605.5, 228.125, 36], activeAfterDown: false}),
  button_shift_rejected: makeCase({tag: 'button', type: 'button', shiftAt: 'pointerup', shiftBox: [954, 605.5, 228.125, 36]}),
  submitter_shift_rejected: makeCase({tag: 'input', type: 'submit', form: true, shiftAt: 'pointerup', shiftBox: [954, 605.5, 228.125, 36]}),
};
console.log(JSON.stringify(results));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=10)
        res = json.loads(proc.stdout)
        self.assertTrue(res["nike_float32_ok"]["stopOk"], res)
        self.assertFalse(res["top_frame_1px_rejected"]["stopOk"], res)
        self.assertTrue(res["fortuna_concentric_focus_ok"]["stopOk"], res)
        self.assertFalse(res["offcenter_shift_rejected"]["stopOk"], res)
        self.assertFalse(res["pre_mousedown_shift_rejected"]["stopOk"], res)
        self.assertFalse(res["button_shift_rejected"]["stopOk"], res)
        self.assertFalse(res["submitter_shift_rejected"]["stopOk"], res)

    def test_tipos_live_wrapper_key_and_selectors_and_payout(self) -> None:
        from surebet.execution.journal import LiveExecutionForbiddenError
        from surebet.execution.readers.selectors import TIPOS_SELECTORS, UNSAFE_ACTION_SELECTORS

        # Selectors & hard safety denylist
        self.assertIn("i.remove-link", TIPOS_ACTIVE_SELECTORS.betslip_remove_marker)
        self.assertIn('button[data-test-role="ticket-submit"]', TIPOS_ACTIVE_SELECTORS.submit_button)
        self.assertIn('[data-test-role="ticket-submit"]', UNSAFE_ACTION_SELECTORS["Tipos"])
        self.assertIn('[data-test-role="ticket-submit"]', TIPOS_SELECTORS.unsafe_action_selectors)
        self.assertIn('[data-test-role="ticket-submit"]', TIPOS_ACTIVE_SELECTORS.unsafe_action_selectors)

        # Wrapper selection matching: live tuple & offline string & fail-closed negatives
        key = "3068471-0-19d437292563-437292563_1184070336"
        self.assertTrue(TiposDryRunAdapter._wrapper_selection_matches([key], key, "3068471", "1184070336"))
        self.assertTrue(TiposDryRunAdapter._wrapper_selection_matches(
            [["live", "3068471", "19d437292563", "1184070336"]], key, "3068471", "1184070336"
        ))
        for bad in (
            [],
            [None],
            [["live", "9999999", "19d437292563", "1184070336"]],
            [["live", "3068471", "othergame", "1184070336"]],
            [["live", "3068471", "19d437292563", "9999999"]],
            [["live", "3068471", "19d437292563", "1184070336"], ["live", "3068471", "19d437292563", "1184070336"]],
            ["3068471-0-19d437292563-437292563_999"],
        ):
            self.assertFalse(
                TiposDryRunAdapter._wrapper_selection_matches(bad, key, "3068471", "1184070336"),
                f"should reject {bad!r}",
            )

        # Execute actual _wrapper JS in node to verify live selections w/o .key, errors, and null
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node:
            ad_src = Path(__file__).with_name("tipos.py").read_text(encoding="utf-8")
            start = ad_src.index("def _wrapper(self):")
            block = ad_src[start:ad_src.index("def _detect_bookmaker_logged_out")]
            js_expr = block[block.index("'''") + 3:block.rindex("'''")]
            fw = ad_src[ad_src.index("_FIBER_WALK_JS = '''") + len("_FIBER_WALK_JS = '''"):]
            fw = fw[:fw.index("'''")].replace("\\\\", "\\")
            js_expr = js_expr.replace("''' + _FIBER_WALK_JS + '''", fw)
            test_js = f"""
const fn = ({js_expr});
function run(selections) {{
  const root = {{
    __reactFiber$1: {{
      return: {{
        memoizedProps: {{
          ticketWrapper: {{
            activeTicketIndex: 0,
            tickets: [{{isLoggedUser: true, isOTBSettingSet: false, selections}}]
          }}
        }}
      }}
    }}
  }};
  globalThis.document = {{ querySelectorAll: () => [root] }};
  return fn();
}}
console.log(JSON.stringify({{
  live_ok: run([{{fixtureId: 3068471, gameId: '19d437292563', id: '1184070336', errors: []}}]),
  live_err: run([{{fixtureId: 3068471, gameId: '19d437292563', id: '1184070336', errors: ['err']}}]),
  live_null: run([null]),
  offline_key: run([{{key: '555-0-19d778-778_1'}}]),
  missing_fid: run([{{gameId: '19d437292563', id: '1184070336', errors: []}}]),
}}));
"""
            res = json.loads(subprocess.run([node, "-e", test_js], capture_output=True, text=True, check=True, timeout=10).stdout)
            self.assertEqual(res["live_ok"], [True, False, [["live", "3068471", "19d437292563", "1184070336"]]])
            self.assertEqual(res["live_err"], [True, False, [None]])
            self.assertEqual(res["live_null"], [True, False, [None]])
            self.assertEqual(res["offline_key"], [True, False, ["555-0-19d778-778_1"]])
            self.assertEqual(res["missing_fid"], [True, False, [None]])

        # Payout fallback & blur-on-active-stake & submit/storno hard block
        class _El:
            def __init__(self, text="", attrs=None, children=None):
                self._text = text
                self._attrs = attrs or {}
                self._children = children or {}
            def is_visible(self):
                return True
            def is_enabled(self):
                return True
            def inner_text(self):
                return self._text
            def get_attribute(self, k):
                return self._attrs.get(k)
            def query_all(self, sel):
                return self._children.get(sel, [])

        class _Drv(ActiveCdpPageDriver):
            def __init__(self, items, stake_el=None):
                self._url = "https://tipkurz.etipos.sk/zapas/3068471"
                self._items = items
                self._stake_el = stake_el
                self.waits = []
            def _send(self, method, params):
                # DOM-only driver: exercise the selector fallback without a CDP transport.
                return {}
            @property
            def url(self):
                return self._url
            def wait_ms(self, ms):
                self.waits.append(ms)
            def query_all(self, sel):
                if sel == ".ticket-main-wrapper":
                    return [_El(children={
                        ".ticket-summary-item": self._items,
                        'input[data-test-role="summary__total-stake"]': [self._stake_el] if self._stake_el else [],
                    })]
                return []

        item_ok = _El(children={".label-text": [_El("Eventuálna výhra")], ".fake-input .value": [_El("7,05")]})
        stake = _El(attrs={"type": "text", "data-test-role": "summary__total-stake"})
        drv = _Drv([item_ok], stake)
        ad = TiposDryRunAdapter(drv)
        ad._event_id = "3068471"
        blurred = []
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda e, js, arg=None: (
            True if "activeElement" in js else (blurred.append(True) or True)
        )):
            self.assertEqual(ad._read_betslip_payout_cents(), 705)
        self.assertEqual(blurred, [True])
        self.assertEqual(sum(drv.waits), 240)

        # Unfocused stake input must NOT blur or wait
        drv2 = _Drv([item_ok], stake)
        ad2 = TiposDryRunAdapter(drv2)
        ad2._event_id = "3068471"
        with patch("surebet.execution.adapters.tipos._evaluate", return_value=False):
            self.assertEqual(ad2._read_betslip_payout_cents(), 705)
        self.assertEqual(drv2.waits, [])

        # Duplicate summary items fail closed
        drv3 = _Drv([item_ok, item_ok], stake)
        ad3 = TiposDryRunAdapter(drv3)
        ad3._event_id = "3068471"
        with patch("surebet.execution.adapters.tipos._evaluate", return_value=False):
            self.assertIsNone(ad3._read_betslip_payout_cents())

        # Hard-blocked submit & storno
        with self.assertRaises(LiveExecutionForbiddenError):
            ad.submit_leg(object())
        with self.assertRaises(LiveExecutionForbiddenError):
            ad.cancel_leg_online("T1")

    def _ambiguous_tipos_adapter(self, *, fast_scan: bool) -> TiposDryRunAdapter:
        class _Client:
            def send(self, method, params=None, *, session_id, timeout=None):
                if method in ("Page.enable", "Network.enable", "DOM.enable", "CSS.enable"):
                    return {}
                if method != "Runtime.evaluate" or params.get("returnByValue") is not True:
                    raise AssertionError(f"Unexpected CDP request: {method}")
                expr = params["expression"]
                if "!!document.querySelector(sel)" in expr:
                    return {"result": {"type": "boolean", "value": True}}
                if "arg.rate_sel" not in expr:
                    raise AssertionError("Unexpected Tipos page evaluation")
                if not fast_scan:
                    # No batch result: scan the two DOM elements individually.
                    return {"result": {"type": "undefined"}}
                matches = [
                    {"idx": idx, "key": "3068471-0-19d437292563-437292563_1184070336",
                     "bad": None, "selectable": True, "hdr_text": "Zápas", "odd_name": "Bournemouth",
                     "label_text": "Bournemouth", "odds_text": "1,41"}
                    for idx in (0, 1)
                ]
                return {"result": {"type": "object", "value": {"matches": matches}}}

        class _Drv(ActiveCdpPageDriver):
            def __init__(self):
                super().__init__(_Client(), session_id="offline", url="https://tipkurz.etipos.sk/zapas/3068471")
                self._rates = [_FakeEl("Bournemouth\n1,41"), _FakeEl("Bournemouth\n1,41")]

            @property
            def url(self):
                return self._url

            def query_all(self, sel):
                if sel == ".event-detail-title":
                    return [_FakeEl("Bournemouth - Coventry City")]
                if sel == "#CybotCookiebotDialog":
                    return []
                if 'rate-btn' in sel:
                    return self._rates
                return []

        ad = TiposDryRunAdapter(_Drv())
        ad._is_betslip_clean_empty = lambda: (True, "ok")
        return ad

    def test_tipos_ambiguous_candidates_do_not_mutate_target(self) -> None:
        ad = self._ambiguous_tipos_adapter(fast_scan=False)
        ad._event_id = "3068471"
        probes = [
            {"key": "3068471-0-19d437292563-437292563_1184070336", "bad": None, "selectable": True, "market_match": True, "odd_name": "Bournemouth"},
            {"key": "3068471-0-19d437292563-437292563_1184070336", "bad": None, "selectable": True, "market_match": True, "odd_name": "Bournemouth"},
        ]
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=probes):
            _, cands = ad._find_selection_candidates(
                market="Zápas", selection="1", market_id="437292563", selection_id="1184070336",
                event_name="Bournemouth - Coventry City",
            )
        self.assertEqual(len(cands), 2)
        self.assertEqual(cands, ad.driver._rates)
        self.assertIsNone(ad._target)

    def test_tipos_fast_scan_rejects_ambiguous_candidates_before_click(self) -> None:
        ad = self._ambiguous_tipos_adapter(fast_scan=True)
        health = SessionHealthResult("Tipos", SessionHealthStatus.LOGGED_IN, logged_in=True, healthy=True)
        with (
            patch.object(ad, "check_session_health", return_value=health),
            patch.object(ad, "_capture_dom_html", return_value=None),
            patch.object(ad.driver, "screenshot", return_value=None),
            patch.object(ad.driver, "goto", return_value=NavigationResponse(url=ad.driver.url, status=200)),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=AssertionError("unexpected fallback")),
        ):
            result = ad.prepare_leg(
                ad.driver.url, "Zápas", "1", 5, "1.41", fixture="3068471",
                market_id="437292563", selection_id="1184070336", event_name="Bournemouth - Coventry City",
            )
        self.assertFalse(result.ready)
        self.assertEqual(result.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(result.reason, "selection_ambiguous:2")
        self.assertIsNone(ad._target)
        self.assertEqual([rate.clicks for rate in ad.driver._rates], [0, 0])


if __name__ == "__main__":
    unittest.main()
