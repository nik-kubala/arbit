"""Offline regression tests for R27f Track A: Tipos/Synottip tab switching, label variants, and pre-press target-changed retry."""
from __future__ import annotations

from decimal import Decimal
import json
import shutil
import subprocess
from pathlib import Path
import unittest
from unittest.mock import patch

from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    PilotArmGuard,
)
from surebet.execution.adapters.driver import (
    BoundingBox,
    BrowserDriverError,
    ElementClickInterceptedError,
    NavigationResponse,
    PlaywrightPageDriver,
)
from surebet.execution.adapters.fortuna import FortunaSKAdapter, _dismiss_context
from surebet.execution.adapters.synottip import SYNOTTIP_DRY_RUN_SELECTORS, SynottipDryRunAdapter
from surebet.execution.adapters.tests_adapters import FakeElement, _build_fortuna_match_driver
from surebet.execution.adapters.tipos import (
    TIPOS_ACTIVE_SELECTORS,
    TiposAdapter,
    TiposDryRunAdapter,
    _build_allowed_labels,
    _tab_click_target,
    _tab_is_safe,
    _tab_rank,
)

RATE_SEL = '.event-detail-page .event-detail-content div.rate-btn[data-test-role="rate"]'
TAB_SEL = '.event-detail-tabs [data-test-role="game-group-tabs__item"]'
TAB_FALLBACK_SEL = '[data-test-role="game-group-tabs__item"]'


class _FakeEl:
    def __init__(
        self,
        text: str = "",
        *,
        attrs: dict[str, str] | None = None,
        children: dict[str, list[_FakeEl]] | None = None,
        visible: bool = True,
        enabled: bool = True,
        on_click=None,
        eval_fn=None,
        hit_error: BaseException | None = None,
    ) -> None:
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._on_click = on_click
        self._eval_fn = eval_fn
        self._hit_error = hit_error
        self.clicks = 0
        self.disposed = 0

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def inner_text(self) -> str:
        return self._text

    def text_content(self) -> str:
        return self._text

    def outer_html(self) -> str:
        return "<div></div>"

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def bounding_box(self) -> BoundingBox:
        return BoundingBox(10.0, 10.0, 120.0, 34.0)

    def scroll_into_view(self) -> None:
        return None

    def assert_hit_target(self) -> None:
        if self._hit_error is not None:
            raise self._hit_error

    def dispose_hit_proof(self) -> None:
        self.disposed += 1

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            out.extend(self._children.get(part.strip(), ()))
        return out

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
        self.waits: list[int] = []

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        self.url = url
        return NavigationResponse(url=url, status=200, content_type="text/html")

    def title(self) -> str:
        return ""

    def query_all(self, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        for part in selector.split(","):
            out.extend(self.elements.get(part.strip(), ()))
        return out

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return "<div></div>"

    def wait_ms(self, ms: int) -> None:
        self.waits.append(ms)

    def readonly_page_view(self):
        drv = self
        return type(
            "_ROView",
            (),
            {
                "url": drv.url,
                "title": lambda _s: "",
                "locator": lambda _s, _sel: type("_Loc", (), {"count": lambda _l: 0, "first": None})(),
            },
        )()


def _eval_stub(el, expr, arg=None):
    return el._call_on_remote(expr, [{"value": arg}])


def _make_tipos_dry(drv: _FakeDriver, event_id: str) -> TiposDryRunAdapter:
    with patch.object(TiposDryRunAdapter, "__init__", lambda self, d, **kw: None):
        ad = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
    ad._driver = drv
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
    ad._event_id = event_id
    ad._target = None
    return ad


def _make_synottip_dry(drv: _FakeDriver, event_id: str) -> SynottipDryRunAdapter:
    with patch.object(SynottipDryRunAdapter, "__init__", lambda self, d, **kw: None):
        ad = SynottipDryRunAdapter.__new__(SynottipDryRunAdapter)
    ad._driver = drv
    ad._bookmaker = "Synottip"
    ad._selectors = SYNOTTIP_DRY_RUN_SELECTORS
    ad._action_timeout_s = 1.0
    ad._poll_interval_s = 0.01
    ad._clock = lambda: 1000.0
    ad._audit = None
    ad._default_audit = None
    ad._pilot_guard = None
    ad._audit_market = ()
    ad._last_hit_error = None
    ad._event_id = event_id
    ad._target = None
    return ad


def _make_rate(text: str, *, key: str, market_match: bool = True, odd_name: str | None = None,
               bad: str | None = None, selectable: bool = True) -> _FakeEl:
    return _FakeEl(
        text,
        eval_fn=lambda _expr, arg: (
            {
                "key": key,
                "bad": bad,
                "selectable": selectable,
                "market_match": market_match,
                "odd_name": odd_name,
            }
            if isinstance(arg, dict)
            else None
        ),
    )


def _make_tabs(drv: _FakeDriver, specs: list[tuple[str, str, bool]], tab_rates: dict[str, list[_FakeEl]],
               *, use_fallback_sel: bool = False, extra_attrs: dict[str, dict[str, str]] | None = None,
               hit_errors: dict[str, BaseException] | None = None) -> dict[str, _FakeEl]:
    tabs: list[_FakeEl] = []
    by_id: dict[str, _FakeEl] = {}
    extra_attrs = extra_attrs or {}
    hit_errors = hit_errors or {}

    def _activate(tid: str) -> None:
        for t in tabs:
            if t.get_attribute("data-id") == tid:
                t._attrs["class"] = "text-truncate selected col"
            else:
                t._attrs["class"] = "text-truncate col"
        drv.elements[RATE_SEL] = list(tab_rates.get(tid, []))

    for tid, label, selected in specs:
        attrs = {
            "data-test-role": "game-group-tabs__item",
            "data-id": tid,
            "class": "text-truncate selected col" if selected else "text-truncate col",
        }
        attrs.update(extra_attrs.get(tid, {}))
        el = _FakeEl(
            label,
            attrs=attrs,
            on_click=lambda _tid=tid: _activate(_tid),
            hit_error=hit_errors.get(tid),
        )
        tabs.append(el)
        by_id[tid] = el
        if selected:
            drv.elements[RATE_SEL] = list(tab_rates.get(tid, []))
    drv.elements[TAB_FALLBACK_SEL if use_fallback_sel else TAB_SEL] = tabs
    return by_id


class TestTiposAllowedLabelsAndRanking(unittest.TestCase):
    def test_decimal_and_team_line_variants_preserve_sign_and_non_decimal_dots(self) -> None:
        labels = _build_allowed_labels("Tím 1 (+5.5)", "FC Saint-Paul en Jarez - AS Monaco")
        for expected in (
            "tím 1 (+5.5)",
            "tím 1 (+5,5)",
            "tím 1 +5.5",
            "tím 1 +5,5",
            "fc saint-paul en jarez (+5.5)",
            "fc saint-paul en jarez (+5,5)",
            "fc saint-paul en jarez +5.5",
            "fc saint-paul en jarez +5,5",
        ):
            self.assertIn(expected, labels)
        self.assertNotIn("fc saint-paul en jarez (-5.5)", labels)
        self.assertNotIn("as monaco (+5.5)", labels)

        # Reverse direction: team name with line maps back to Tím 2 variants.
        rev = _build_allowed_labels("AS Monaco (-2,5)", "FC Saint-Paul en Jarez – AS Monaco")
        self.assertIn("tím 2 (-2.5)", rev)
        self.assertIn("tím 2 -2.5", rev)
        self.assertIn("tím 2 (-2,5)", rev)
        self.assertIn("as monaco -2.5", rev)

        # Non-decimal dot inside club name must stay untouched.
        koln = _build_allowed_labels("1. FC Köln (-2.5)", "1. FC Köln - RB Leipzig")
        self.assertIn("1. fc köln (-2,5)", koln)
        self.assertIn("tím 1 (-2,5)", koln)
        self.assertNotIn("1, fc köln (-2,5)", koln)

        # Missing/ambiguous team split only adds decimal variants.
        single = _build_allowed_labels("Tím 1 (+5.5)", "StandaloneEvent")
        self.assertEqual(single, {"tím 1 (+5.5)", "tím 1 (+5,5)"})

    def test_tab_ranking_and_safety_filters(self) -> None:
        self.assertLess(_tab_rank("handicap", "handicap", 2), _tab_rank("handicap", "góly", 0))
        self.assertLess(_tab_rank("1. set - víťaz", "set", 1), _tab_rank("1. set - víťaz", "počet bodov", 0))
        self.assertLess(_tab_rank("počet gólov v zápase", "góly", 3), _tab_rank("počet gólov v zápase", "všetky", 0))
        self.assertLess(_tab_rank("ázijský handicap", "handicap", 3), _tab_rank("ázijský handicap", "polčas", 0))
        self.assertLess(_tab_rank("neznámy trh", "všetky", 5), _tab_rank("neznámy trh", "rohy", 0))

        for bad_text in (
            "Prihlásiť sa",
            "Odhlásiť",
            "Tiket (1)",
            "Vklad",
            "Podať tiket",
            "Storno",
            "Logout",
            "Login",
            "Submit bet",
        ):
            self.assertFalse(_tab_is_safe(_FakeEl(bad_text)), bad_text)
        self.assertFalse(_tab_is_safe(_FakeEl("Handicap", attrs={"type": "submit"})))
        self.assertFalse(_tab_is_safe(_FakeEl("Handicap", attrs={"data-unsafe-action": "1"})))
        self.assertFalse(_tab_is_safe(_FakeEl("Handicap", attrs={"aria-label": "Odhlásiť sa"})))
        self.assertTrue(_tab_is_safe(_FakeEl("Hlavné stávky")))
        self.assertTrue(_tab_is_safe(_FakeEl("Set")))


class TestTiposTabSwitching(unittest.TestCase):
    def test_repro_161707_finds_set_winner_on_set_tab(self) -> None:
        event_id = "161707"
        key = f"{event_id}-0-13d441000-441000_991"
        main_rate = _make_rate("1\n1,40", key=f"{event_id}-0-13d111-111_1", odd_name="1")
        set_rate = _make_rate("1\n1,75", key=key, odd_name="1")
        wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
        drv = _FakeDriver(
            f"https://tipkurz.etipos.sk/zapas/{event_id}c123",
            {
                ".ticket-main-wrapper": [wrap],
                ".event-detail-title": [_FakeEl("Alpha - Beta")],
            },
        )
        tabs = _make_tabs(
            drv,
            [("73", "Hlavné stávky", True), ("74", "Set", False), ("72", "Handicap", False), ("75", "Počet bodov", False)],
            {"73": [main_rate], "74": [set_rate], "72": [], "75": []},
        )
        ad = _make_tipos_dry(drv, event_id)
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub):
            sel, cands = ad._find_selection_candidates(
                market="1. set - Víťaz",
                selection="1",
                market_id="441000",
                selection_id="991",
                event_name="Alpha - Beta",
            )
        self.assertEqual(sel, RATE_SEL)
        self.assertEqual(cands, [set_rate])
        self.assertEqual(tabs["74"].clicks, 1)
        self.assertEqual(tabs["72"].clicks, 0)
        self.assertEqual(tabs["75"].clicks, 0)
        self.assertEqual(ad._target[0], key)
        self.assertEqual(ad._read_candidate_odds(cands[0]), Decimal("1.75"))

    def test_repro_152943_handicap_comma_team_variants_and_strict_rejects(self) -> None:
        event_id = "152943"
        event_name = "FC Saint-Paul en Jarez - AS Monaco"
        key = f"{event_id}-0-13d552000-552000_882"
        main_rate = _make_rate("1\n2,10", key=f"{event_id}-0-13d111-111_1", odd_name="1")

        for dom_label, odd_name in (
            ("Tím 1 (+5.5)", "Tím 1 (+5.5)"),
            ("Tím 1 (+5,5)", "Tím 1 (+5,5)"),
            ("FC Saint-Paul en Jarez (+5.5)", "FC Saint-Paul en Jarez (+5.5)"),
            ("FC Saint-Paul en Jarez +5,5", "FC Saint-Paul en Jarez +5,5"),
        ):
            with self.subTest(dom_label=dom_label):
                hcp_rate = _make_rate(f"{dom_label}\n1,91", key=key, odd_name=odd_name)
                wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
                drv = _FakeDriver(
                    f"https://tipkurz.etipos.sk/zapas/{event_id}c999",
                    {
                        ".ticket-main-wrapper": [wrap],
                        ".event-detail-title": [_FakeEl(event_name)],
                    },
                )
                tabs = _make_tabs(
                    drv,
                    [("62", "Hlavné stávky", True), ("59", "Góly", False), ("61", "Handicap", False), ("60", "Polčas", False)],
                    {"62": [main_rate], "59": [], "61": [hcp_rate], "60": []},
                )
                ad = _make_tipos_dry(drv, event_id)
                with patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub):
                    _sel, cands = ad._find_selection_candidates(
                        market="Handicap",
                        selection="Tím 1 (+5.5)",
                        market_id="552000",
                        selection_id="882",
                        event_name=event_name,
                    )
                self.assertEqual(cands, [hcp_rate])
                self.assertEqual(tabs["61"].clicks, 1)
                self.assertEqual(tabs["59"].clicks, 0)
                self.assertEqual(tabs["60"].clicks, 0)
                self.assertEqual(ad._target[3], dom_label)

        # Strict rejections: mismatched oddKey, mismatched oddObj.name (even if another valid variant!),
        # market_match=False, and wrong sign/team label.
        cases = (
            ("wrong_key", _make_rate("Tím 1 (+5,5)\n1,91", key=f"{event_id}-0-13d552000-552000_999", odd_name="Tím 1 (+5,5)"), True),
            ("odd_name_differs", _make_rate("FC Saint-Paul en Jarez +5,5\n1,91", key=key, odd_name="Tím 1 (+5.5)"), False),
            ("market_match_false", _make_rate("Tím 1 (+5,5)\n1,91", key=key, odd_name="Tím 1 (+5,5)", market_match=False), False),
            ("wrong_sign", _make_rate("FC Saint-Paul en Jarez -5,5\n1,91", key=key, odd_name="FC Saint-Paul en Jarez -5,5"), False),
        )
        for name, bad_rate, should_continue_to_other_tab in cases:
            with self.subTest(case=name):
                wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
                drv = _FakeDriver(
                    f"https://tipkurz.etipos.sk/zapas/{event_id}c999",
                    {
                        ".ticket-main-wrapper": [wrap],
                        ".event-detail-title": [_FakeEl(event_name)],
                    },
                )
                tabs = _make_tabs(
                    drv,
                    [("62", "Hlavné stávky", True), ("61", "Handicap", False), ("60", "Polčas", False)],
                    {"62": [main_rate], "61": [bad_rate], "60": []},
                )
                ad = _make_tipos_dry(drv, event_id)
                with patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub):
                    _sel, cands = ad._find_selection_candidates(
                        market="Handicap",
                        selection="Tím 1 (+5.5)",
                        market_id="552000",
                        selection_id="882",
                        event_name=event_name,
                    )
                self.assertEqual(cands, [])
                self.assertIsNone(ad._target)
                self.assertEqual(tabs["60"].clicks, 1 if should_continue_to_other_tab else 0)

        # Strict rejection on active tab must NOT click any unselected tabs.
        bad_active = _make_rate("Tím 1 (+5,5)\n1,91", key=key, odd_name="WRONG")
        wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
        drv = _FakeDriver(
            f"https://tipkurz.etipos.sk/zapas/{event_id}c999",
            {
                ".ticket-main-wrapper": [wrap],
                ".event-detail-title": [_FakeEl(event_name)],
            },
        )
        tabs = _make_tabs(
            drv,
            [("62", "Hlavné stávky", True), ("61", "Handicap", False)],
            {"62": [bad_active], "61": [_make_rate("Tím 1 (+5,5)\n1,91", key=key, odd_name="Tím 1 (+5,5)")]},
        )
        ad = _make_tipos_dry(drv, event_id)
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub):
            sel, cands = ad._find_selection_candidates(
                market="Handicap",
                selection="Tím 1 (+5.5)",
                market_id="552000",
                selection_id="882",
                event_name=event_name,
            )
        self.assertIsNone(sel)
        self.assertEqual(cands, [])
        self.assertIsNone(ad._target)
        self.assertEqual(tabs["61"].clicks, 0)


class TestSynottipDryRunTabSwitching(unittest.TestCase):
    def _mobx_wrapper_check(self) -> list:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node required for MobX wrapper check")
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
const obs = items => ({{ length: items.length, [Symbol.iterator]: function* () {{ yield* items; }} }});
const root = {{ __reactFiber$1: {{ return: {{ memoizedProps: {{ ticketWrapper: {{
  activeTicketIndex: 0, isOTB: false,
  tickets: obs([{{ isLoggedUser: true, isOTBSettingSet: false, selections: obs([]) }}])
}} }} }} }} }};
globalThis.document = {{ querySelectorAll: () => [root] }};
console.log(JSON.stringify(fn()));
"""
        return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=10).stdout)

    def test_mobx_tab_switch_fallback_selector_and_blocked_tab_skip(self) -> None:
        wrapper_val = self._mobx_wrapper_check()
        self.assertEqual(wrapper_val, [True, False, []])
        event_id = "4015890"
        key = f"{event_id}-0-19d771-771_222"
        main_rate = _make_rate("1\n1,60", key=f"{event_id}-0-19d1-1_1", odd_name="1")
        goal_rate = _make_rate("Viac ako 2,5\n1,95", key=key, odd_name="Viac ako 2,5")
        wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: wrapper_val)
        drv = _FakeDriver(
            f"https://sport.synottip.sk/zapas/{event_id}cxx89",
            {
                ".ticket-main-wrapper": [wrap],
                ".event-detail-title": [_FakeEl("Home - Away")],
            },
        )
        tabs = _make_tabs(
            drv,
            [
                ("1", "Hlavné stávky", True),
                ("2", "Odhlásiť sa", False),
                ("3", "Tiket", False),
                ("4", "Góly", False),
                ("5", "Podať", False),
                ("6", "Polčas", False),
            ],
            {"1": [main_rate], "4": [goal_rate]},
            use_fallback_sel=True,
            extra_attrs={"5": {"type": "submit"}},
        )
        ad = _make_synottip_dry(drv, event_id)
        with (
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub),
            patch("surebet.execution.adapters.synottip._evaluate", side_effect=_eval_stub),
        ):
            sel, cands = ad._find_selection_candidates(
                market="Počet gólov v zápase",
                selection="Viac ako 2.5",
                market_id="771",
                selection_id="222",
                event_name="Home - Away",
            )
        self.assertEqual(sel, RATE_SEL)
        self.assertEqual(cands, [goal_rate])
        for unsafe_id in ("2", "3", "5"):
            self.assertEqual(tabs[unsafe_id].clicks, 0)
        self.assertEqual(tabs["4"].clicks, 1)
        self.assertEqual(tabs["6"].clicks, 0)

    def test_fail_closed_absent_on_all_tabs_and_caps_switches_at_6(self) -> None:
        event_id = "4015890"
        main_rate = _make_rate("1\n1,60", key=f"{event_id}-0-19d1-1_1", odd_name="1")
        wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
        drv = _FakeDriver(
            f"https://sport.synottip.sk/zapas/{event_id}cxx89",
            {
                ".ticket-main-wrapper": [wrap],
                ".event-detail-title": [_FakeEl("Home - Away")],
            },
        )
        specs = [("0", "Hlavné stávky", True)] + [(str(i), f"Sekcia {i}", False) for i in range(1, 9)]
        tabs = _make_tabs(
            drv,
            specs,
            {tid: [main_rate] for tid, _, _ in specs},
            hit_errors={"1": BrowserDriverError("blocked")},
        )
        ad = _make_synottip_dry(drv, event_id)
        ad._target = ("stale", "t", "m", "l", "s", "sid")
        with (
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub),
            patch("surebet.execution.adapters.synottip._evaluate", side_effect=_eval_stub),
        ):
            sel, cands = ad._find_selection_candidates(
                market="Unrelated Market",
                selection="1",
                market_id="999",
                selection_id="888",
                event_name="Home - Away",
            )
        self.assertEqual(sel, RATE_SEL)
        self.assertEqual(cands, [])
        self.assertIsNone(ad._target)
        # Tab 1 hit-proof error is skipped cleanly; total actual switches capped at 6 (tabs 2..7).
        self.assertEqual(tabs["1"].clicks, 0)
        self.assertEqual(tabs["1"].disposed, 1)
        total_clicks = sum(t.clicks for t in tabs.values())
        self.assertEqual(total_clicks, 6)
        self.assertEqual(tabs["8"].clicks, 0)

    def test_stops_tab_switching_when_betslip_becomes_dirty(self) -> None:
        event_id = "4015890"
        main_rate = _make_rate("1\n1,60", key=f"{event_id}-0-19d1-1_1", odd_name="1")
        wstate = {"keys": []}
        wrap = _FakeEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, list(wstate["keys"])])
        drv = _FakeDriver(
            f"https://sport.synottip.sk/zapas/{event_id}cxx89",
            {
                ".ticket-main-wrapper": [wrap],
                ".event-detail-title": [_FakeEl("Home - Away")],
            },
        )
        tabs = _make_tabs(
            drv,
            [("0", "Hlavné stávky", True), ("1", "Rohy", False), ("2", "Karty", False)],
            {"0": [main_rate], "1": [main_rate], "2": [main_rate]},
        )
        orig_click = tabs["1"]._on_click

        def dirty_on_click():
            orig_click()
            wstate["keys"] = ["foreign-key"]

        tabs["1"]._on_click = dirty_on_click
        ad = _make_synottip_dry(drv, event_id)
        with (
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=_eval_stub),
            patch("surebet.execution.adapters.synottip._evaluate", side_effect=_eval_stub),
        ):
            sel, cands = ad._find_selection_candidates(
                market="Rohy",
                selection="1",
                market_id="999",
                selection_id="888",
                event_name="Home - Away",
            )
        self.assertIsNone(sel)
        self.assertEqual(cands, [])
        self.assertEqual(tabs["1"].clicks, 1)
        self.assertEqual(tabs["2"].clicks, 0)


class TestFortunaPrePressTargetChangedRetry(unittest.TestCase):
    def _prepare(self, driver, adapter, *, min_odds: str = "2.10"):
        return adapter.prepare_leg(
            driver.url,
            "Zápas",
            "Slovan",
            5,
            min_odds,
            selection_id="ufo:opt:m1-k1-1",
            market_id="ufo:mkt:m1-k1",
            event_name="Slovan - Trnava",
        )

    def _clone_fresh_pick(self, state, *, text: str = "Slovan\n2.15", enabled: bool = True,
                          attrs: dict | None = None) -> FakeElement:
        old = state["pick_btn"]
        fresh_attrs = dict(old.attrs)
        if attrs:
            fresh_attrs.update(attrs)
        return FakeElement(
            text=text,
            attrs=fresh_attrs,
            enabled=enabled,
            on_click=old.on_click,
        )

    def test_repro_152943_target_changed_disposes_waits_150_and_clicks_fresh_button(self) -> None:
        driver, state = _build_fortuna_match_driver()
        waits: list[int] = []
        events: list[str] = []
        fresh_btn = self._clone_fresh_pick(state)
        old_btn = state["pick_btn"]
        old_btn.assert_hit_target = lambda: (
            events.append("hit_old"),
            (_ for _ in ()).throw(
                ElementClickInterceptedError("Click target changed", reason="target-changed", cx=50, cy=20)
            ),
        )
        old_btn.dispose_hit_proof = lambda: events.append("dispose_old")
        fresh_clicks = {"count": 0}
        orig_on_click = fresh_btn.on_click

        def on_fresh_click(el):
            events.append("click_fresh")
            fresh_clicks["count"] += 1
            orig_on_click(el)

        fresh_btn.on_click = on_fresh_click
        driver.wait_ms = lambda ms: (
            waits.append(ms),
            events.append(f"wait_{ms}"),
            driver.elements.__setitem__('button.odds-button[data-id="ufo:opt:m1-k1-1"]', [fresh_btn]),
        )
        ad = FortunaSKAdapter(driver)
        res = self._prepare(driver, ad)
        self.assertTrue(res.ready, res.reason)
        self.assertIn(150, waits)
        self.assertLess(events.index("dispose_old"), events.index("wait_150"))
        self.assertLess(events.index("wait_150"), events.index("click_fresh"))
        self.assertEqual(old_btn.click_count, 0)
        self.assertEqual(fresh_clicks["count"], 1)
        self.assertEqual(state["selection_clicks"], 1)

    def test_target_changed_fresh_odds_dropped_fails_closed(self) -> None:
        driver, state = _build_fortuna_match_driver()
        old_btn = state["pick_btn"]
        fresh_attrs = dict(old_btn.attrs)
        if "data-outcome" in fresh_attrs:
            outcome = json.loads(fresh_attrs["data-outcome"])
            outcome["odds"] = "1.90"
            fresh_attrs["data-outcome"] = json.dumps(outcome)
        if "data-odds" in fresh_attrs:
            fresh_attrs["data-odds"] = "1.90"
        fresh_btn = FakeElement(
            text="Slovan\n1.90",
            attrs=fresh_attrs,
            children={"span.odds-button__value-current": [FakeElement(text="1.90")]},
            on_click=old_btn.on_click,
        )
        old_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Click target changed", reason="target-changed")
        )
        driver.wait_ms = lambda _ms: driver.elements.__setitem__(
            'button.odds-button[data-id="ufo:opt:m1-k1-1"]', [fresh_btn]
        )
        ad = FortunaSKAdapter(driver)
        res = self._prepare(driver, ad, min_odds="2.10")
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.ODDS_DROPPED)
        self.assertIn("odds_dropped_before_click:1.90<2.10", res.reason)
        self.assertEqual(state["selection_clicks"], 0)
        self.assertEqual(fresh_btn.click_count, 0)

    def test_target_changed_fresh_disabled_fails_closed(self) -> None:
        driver, state = _build_fortuna_match_driver()
        fresh_btn = self._clone_fresh_pick(state, enabled=False)
        old_btn = state["pick_btn"]
        old_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Click target changed", reason="target-changed")
        )
        driver.wait_ms = lambda _ms: driver.elements.__setitem__(
            'button.odds-button[data-id="ufo:opt:m1-k1-1"]', [fresh_btn]
        )
        ad = FortunaSKAdapter(driver)
        res = self._prepare(driver, ad)
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_SUSPENDED)
        self.assertEqual(res.reason, "selection_suspended")
        self.assertEqual(state["selection_clicks"], 0)

    def test_target_changed_fresh_identity_changed_fails_closed(self) -> None:
        driver, state = _build_fortuna_match_driver()
        fresh_btn = self._clone_fresh_pick(
            state,
            attrs={
                "data-id": "ufo:opt:m1-k1-1",
                "data-market-id": "ufo:mkt:m2-WRONG",
            },
        )
        old_btn = state["pick_btn"]
        old_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Click target changed", reason="target-changed")
        )
        ad = FortunaSKAdapter(driver)
        calls = {"n": 0}
        orig_find = ad._find_selection_candidates

        def fake_find(**kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return orig_find(**kw)
            return 'button.odds-button[data-id="ufo:opt:m1-k1-1"]', [fresh_btn]

        with patch.object(ad, "_find_selection_candidates", side_effect=fake_find):
            res = self._prepare(driver, ad)
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(res.reason, "selection_identity_mismatch")
        self.assertEqual(state["selection_clicks"], 0)

    def test_target_changed_second_failure_caps_at_one_retry(self) -> None:
        driver, state = _build_fortuna_match_driver()
        waits: list[int] = []
        fresh_btn = self._clone_fresh_pick(state)
        fresh_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Click target changed again", reason="target-changed")
        )
        old_btn = state["pick_btn"]
        old_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Click target changed", reason="target-changed")
        )
        driver.wait_ms = lambda ms: (
            waits.append(ms),
            driver.elements.__setitem__('button.odds-button[data-id="ufo:opt:m1-k1-1"]', [fresh_btn]),
        )
        ad = FortunaSKAdapter(driver)
        find_calls = {"n": 0}
        orig_find = ad._find_selection_candidates

        def count_find(**kw):
            find_calls["n"] += 1
            return orig_find(**kw)

        with patch.object(ad, "_find_selection_candidates", side_effect=count_find):
            res = self._prepare(driver, ad)
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)
        self.assertIn("selection_unclickable:", res.reason)
        self.assertEqual(find_calls["n"], 2)
        self.assertEqual(waits.count(150), 1)
        self.assertEqual(state["selection_clicks"], 0)

    def test_occluded_and_submit_leg_never_retry_on_target_changed(self) -> None:
        # 1. Occluded pre-press must never dispose/wait(150)/re-query.
        driver, state = _build_fortuna_match_driver()
        waits: list[int] = []
        disposed = {"count": 0}
        old_btn = state["pick_btn"]
        old_btn.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Covered", reason="occluded", cx=50, cy=20)
        )
        old_btn.dispose_hit_proof = lambda: disposed.__setitem__("count", disposed["count"] + 1)
        driver.wait_ms = lambda ms: waits.append(ms)
        ad = FortunaSKAdapter(driver)
        find_calls = {"n": 0}
        orig_find = ad._find_selection_candidates

        def count_find(**kw):
            find_calls["n"] += 1
            return orig_find(**kw)

        with patch.object(ad, "_find_selection_candidates", side_effect=count_find):
            res = self._prepare(driver, ad)
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)
        self.assertEqual(find_calls["n"], 1)
        self.assertNotIn(150, waits)
        self.assertEqual(old_btn.click_count, 0)

        # 2. submit_leg must NEVER retry when submit button hits target-changed.
        driver2, state2 = _build_fortuna_match_driver()
        guard = PilotArmGuard.armed(arm_token="offline-test", env={"PHASE_B_LIVE_EXECUTION": "1"})
        ad2 = FortunaSKAdapter(driver2, pilot_guard=guard)
        prep = self._prepare(driver2, ad2)
        self.assertTrue(prep.ready, prep.reason)
        waits2: list[int] = []
        driver2.wait_ms = lambda ms: waits2.append(ms)
        sub_btn = state2["submit_btn"]
        sub_checks = {"n": 0}

        def sub_hit():
            sub_checks["n"] += 1
            raise ElementClickInterceptedError("Click target changed", reason="target-changed")

        sub_btn.assert_hit_target = sub_hit
        sub_res = ad2.submit_leg(prep, dry_run=False)
        self.assertEqual(sub_res.status, AdapterSubmitStatus.ABORTED)
        self.assertEqual(sub_checks["n"], 1)
        self.assertNotIn(150, waits2)
        self.assertEqual(state2["submit_clicks"], 0)

    def test_fortuna_sticky_header_scroll_retry_vs_modal_portal_block(self) -> None:
        # 1. Fixed sticky top-header occlusion (cy=18 / cy=140, portal.present=False, close_count=0)
        #    on betslip-payin-input center-scrolls and succeeds on single retry.
        for cy in (18, 140):
            with self.subTest(cy=cy):
                driver, state = _build_fortuna_match_driver()
                stake_el = state["stake_el"]
                stake_el.attrs["data-test"] = "betslip-payin-input"
                calls = {"hit": 0, "scroll": 0}

                def hit_once():
                    calls["hit"] += 1
                    if calls["hit"] <= 1:
                        err = ElementClickInterceptedError(
                            f"Hit-target validation failed at center (1068,{cy}): occluded",
                            reason="occluded",
                            cx=1068,
                            cy=cy,
                            occluder={"tag": "div"},
                            portal={"present": False},
                            close={"present": False},
                        )
                        raise err

                stake_el.assert_hit_target = hit_once
                ad = FortunaSKAdapter(driver)
                tok = _dismiss_context.set((ad, None, "LEG1", "PREPARE", []))
                try:
                    with patch.object(ad, "_scroll_element_center", side_effect=lambda _el: calls.__setitem__("scroll", calls["scroll"] + 1)):
                        xy, err = ad._prepare_click_target(stake_el)
                finally:
                    _dismiss_context.reset(tok)
                self.assertIsNone(err)
                self.assertIsNotNone(xy)
                self.assertEqual(calls["scroll"], 1)

        # 2. Modal portal occlusion (portal.present=True) MUST stay blocked without scroll bypass.
        driver_m, state_m = _build_fortuna_match_driver()
        stake_m = state_m["stake_el"]
        stake_m.attrs["data-test"] = "betslip-payin-input"
        m_calls = {"scroll": 0}

        def hit_modal():
            raise ElementClickInterceptedError(
                "Hit-target validation failed at center (1068,140): occluded",
                reason="occluded",
                cx=1068,
                cy=140,
                occluder={"tag": "div", "class_tokens": ["modal"]},
                portal={"present": True, "host_tag": "div", "host_class_tokens": ["modal"]},
                close={"present": False},
            )

        stake_m.assert_hit_target = hit_modal
        ad_m = FortunaSKAdapter(driver_m)
        tok_m = _dismiss_context.set((ad_m, None, "LEG1", "PREPARE", []))
        try:
            with patch.object(ad_m, "_scroll_element_center", side_effect=lambda _el: m_calls.__setitem__("scroll", m_calls["scroll"] + 1)):
                xy, err = ad_m._prepare_click_target(stake_m)
        finally:
            _dismiss_context.reset(tok_m)
        self.assertIsNone(xy)
        self.assertIn("hit_target_blocked", err or "")
        self.assertEqual(m_calls["scroll"], 0)

    def test_tipos_tab_trace_and_sticky_scroll_recovery(self) -> None:
        # 1. Occluded tab at cy=140 scrolls window up once, clicks tab, and emits empty trace on success.
        ev_name = "Piacenza - Tinet Prata Di Pordenone"
        tab_main = _FakeEl("Hlavné stávky", attrs={"data-id": "73", "class": "text-truncate selected col"})
        set_state = {"selected": False, "hit_n": 0, "scrolls": 0}

        def set_hit():
            set_state["hit_n"] += 1
            if set_state["hit_n"] == 1:
                raise ElementClickInterceptedError("Covered", reason="occluded", cx=400, cy=140)

        tab_set = _FakeEl(
            "Set",
            attrs={"data-id": "74", "class": "text-truncate col"},
            on_click=lambda: set_state.__setitem__("selected", True),
            hit_error=None,
        )
        tab_set.assert_hit_target = set_hit

        def eval_tab(script, arg=None):
            if "scrollBy" in script:
                set_state["scrolls"] += 1
            return True

        tab_set._eval_fn = eval_tab
        tab_set.get_attribute = lambda name: (
            "text-truncate selected col" if (name == "class" and set_state["selected"])
            else ("74" if name == "data-id" else ("text-truncate col" if name == "class" else None))
        )
        main_rate = _FakeEl("Piacenza\n1,17", attrs={"class": "rate-btn selectable"}, eval_fn=lambda s, a=None: {"key": "3066369-0-1-111_222", "bad": None, "selectable": True, "market_match": True, "odd_name": "Piacenza"})
        set_rate = _FakeEl("1\n1,29", attrs={"class": "rate-btn selectable"}, eval_fn=lambda s, a=None: {"key": "3066369-0-2d442489408-442489408_1197507319", "bad": None, "selectable": True, "market_match": True, "odd_name": "1"})

        class _Drv:
            url = "https://tipkurz.etipos.sk/zapas/3066369cxx87"
            waits = []
            def wait_ms(self, ms): self.waits.append(ms)
            def query_all(self, sel):
                if sel == ".event-detail-title": return [_FakeEl(ev_name)]
                if sel == "#CybotCookiebotDialog": return []
                if sel == ".ticket-main-wrapper": return [_FakeEl("", eval_fn=lambda s, a=None: [True, False, []])]
                if sel in (TAB_SEL, TAB_FALLBACK_SEL): return [tab_main, tab_set]
                if sel == RATE_SEL: return [set_rate] if set_state["selected"] else [main_rate]
                if "tips__empty" in sel: return [_FakeEl("Váš tiket neobsahuje žiadne tipy.")]
                return []

        def _fake_eval(el, script, arg=None):
            if getattr(el, "_eval_fn", None) is not None:
                return el._eval_fn(script, arg)
            return None

        drv = _Drv()
        with (
            patch("surebet.execution.adapters.tipos.ActiveCdpPageDriver", object),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=_fake_eval),
        ):
            ad = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
            ad._driver = drv
            ad._event_id = "3066369"
            ad._target = None
            ad._selectors = TIPOS_ACTIVE_SELECTORS
            ad._last_hit_error = None
            ad._last_tab_trace = None
            ad._last_scan_reject_reason = None
            ad._scan_rejected = False
            css, cands = ad._find_selection_candidates(
                market="1. set - Body handicap", selection="1",
                market_id="442489408", selection_id="1197507319", event_name=ev_name,
            )
            self.assertEqual(css, RATE_SEL)
            self.assertEqual(len(cands), 1)
            self.assertEqual(set_state["scrolls"], 1)

        # 2. Failed lookup emits redacted tab_trace metadata (no team names / URLs).
        tab_bad = _FakeEl("Handicap", attrs={"data-id": "72", "class": "text-truncate col"})
        tab_bad.assert_hit_target = lambda: (_ for _ in ()).throw(
            ElementClickInterceptedError("Covered", reason="occluded", cx=400, cy=160)
        )
        tab_bad._eval_fn = lambda s, a=None: True

        class _DrvFail(_Drv):
            def query_all(self, sel):
                if sel in (TAB_SEL, TAB_FALLBACK_SEL): return [tab_main, tab_bad]
                if sel == RATE_SEL: return [main_rate]
                return super().query_all(sel)

        with (
            patch("surebet.execution.adapters.tipos.ActiveCdpPageDriver", object),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=_fake_eval),
        ):
            ad2 = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
            ad2._driver = _DrvFail()
            ad2._event_id = "3066369"
            ad2._target = None
            ad2._selectors = TIPOS_ACTIVE_SELECTORS
            ad2._last_hit_error = None
            ad2._last_tab_trace = None
            ad2._last_scan_reject_reason = None
            ad2._scan_rejected = False
            _, cands2 = ad2._find_selection_candidates(
                market="1. set - Body handicap", selection="1",
                market_id="442489408", selection_id="1197507319", event_name=ev_name,
            )
            self.assertEqual(cands2, [])
            meta = ad2._selection_not_found_meta()
            self.assertIsNotNone(meta)
            assert meta is not None
            trace = meta["tab_trace"]
            self.assertTrue(any(e["tab_id"] == "72" and e["step"] == "prepare_err" and e["reason"] == "occluded" and e["cy"] == 160 for e in trace))
            self.assertNotIn("Piacenza", str(meta))

    def test_tab_click_target_fallback_rules(self) -> None:
        # 1 visible matching safe child div -> selects inner div.
        inner_ok = _FakeEl("Set")
        outer_ok = _FakeEl("Set", children={"div": [inner_ok]})
        self.assertIs(_tab_click_target(outer_ok, "set"), inner_ok)

        # 0 visible divs -> falls back to outer tab.
        outer_empty = _FakeEl("Set", children={"div": []})
        self.assertIs(_tab_click_target(outer_empty, "set"), outer_empty)
        outer_hidden = _FakeEl("Set", children={"div": [_FakeEl("Set", visible=False)]})
        self.assertIs(_tab_click_target(outer_hidden, "set"), outer_hidden)

        # >1 visible divs -> falls back to outer tab.
        outer_multi = _FakeEl("Set", children={"div": [_FakeEl("Set"), _FakeEl("Set")]})
        self.assertIs(_tab_click_target(outer_multi, "set"), outer_multi)

        # Text mismatch or unsafe inner div -> falls back to outer tab.
        outer_mismatch = _FakeEl("Set", children={"div": [_FakeEl("Handicap")]})
        self.assertIs(_tab_click_target(outer_mismatch, "set"), outer_mismatch)
        outer_unsafe_attr = _FakeEl("Set", children={"div": [_FakeEl("Set", attrs={"data-unsafe-action": "1"})]})
        self.assertIs(_tab_click_target(outer_unsafe_attr, "set"), outer_unsafe_attr)
        outer_unsafe_text = _FakeEl("Podať tiket", children={"div": [_FakeEl("Podať tiket")]})
        self.assertIs(_tab_click_target(outer_unsafe_text, "podať tiket"), outer_unsafe_text)

    def test_tipos_inner_tab_div_passes_real_chromium_fence_js(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed in this Python interpreter")

        event_id = "3066369"
        event_url = f"https://tipkurz.etipos.sk/zapas/{event_id}cxx87"
        ev_name = "Alpha - Beta"
        key = f"{event_id}-0-2d442489408-442489408_1197507319"
        html = f"""<!doctype html>
<html><head><style>
  body {{ margin: 0; font-family: sans-serif; }}
  .event-detail-tabs {{ display: flex; gap: 8px; padding: 12px; }}
  [data-test-role="game-group-tabs__item"] {{ padding: 8px 14px; border: 1px solid #999; cursor: pointer; }}
  .selected {{ background: #ddd; }}
  .rate-btn {{ padding: 8px; border: 1px solid #333; display: inline-block; margin-top: 8px; }}
</style></head>
<body>
  <div class="event-detail-page">
    <div class="event-detail-title">{ev_name}</div>
    <div class="event-detail-content">
      <div class="container-fluid">
        <div class="event-detail-tabs row">
          <div data-test-role="game-group-tabs__item" data-id="73" class="text-truncate selected col"><div class="text-truncate w-100">Hlavné stávky</div></div>
          <div data-test-role="game-group-tabs__item" data-id="74" class="text-truncate col"><div class="text-truncate w-100">Set</div></div>
        </div>
      </div>
      <div id="games">
        <div data-test-role="event-game">
          <div class="game-label-wrapper"><h6 class="game-label">Víťaz zápasu</h6></div>
          <div class="rate-btn selectable" data-test-role="rate"><div class="tip-label">Alpha</div><span class="tip-rate">1,17</span></div>
        </div>
      </div>
    </div>
  </div>
  <div class="ticket-main-wrapper"><div data-test-role="tips__empty">Váš tiket neobsahuje žiadne tipy.</div></div>
  <script>
    const wrap = document.querySelector('.ticket-main-wrapper');
    wrap.__reactFiber$1 = {{
      memoizedProps: {{
        ticketWrapper: {{
          activeTicketIndex: 0,
          tickets: [{{ isLoggedUser: true, isOTBSettingSet: false, selections: [] }}]
        }}
      }}
    }};
    const tabMain = document.querySelector('[data-id="73"]');
    const tabSet = document.querySelector('[data-id="74"]');
    const innerSet = tabSet.querySelector('div');
    innerSet.onclick = () => {{
      tabMain.className = 'text-truncate col';
      tabSet.className = 'text-truncate selected col';
      history.replaceState(null, '', '/zapas/{event_id}cxx87?gameGroup=74');
      document.getElementById('games').innerHTML = `
        <div data-test-role="event-game">
          <div class="game-label-wrapper"><h6 class="game-label">1. set - Víťaz</h6></div>
          <div class="rate-btn selectable" data-test-role="rate"><div class="tip-label">1</div><span class="tip-rate">1,29</span></div>
        </div>`;
      const btn = document.querySelector('.rate-btn');
      btn.__reactFiber$1 = {{
        memoizedProps: {{
          oddKey: '{key}',
          odd: {{ key: '{key}', name: '1', isSuspended: false }}
        }}
      }};
    }};
  </script>
</body></html>"""

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route(
                    event_url,
                    lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html),
                )
                page.goto(event_url)
                drv = PlaywrightPageDriver(page)
                outer_set = drv.query_all('.event-detail-tabs [data-test-role="game-group-tabs__item"][data-id="74"]')[0]
                with self.assertRaises(BrowserDriverError):
                    outer_set.assert_hit_target()

                ad = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
                ad._driver = drv
                ad._event_id = event_id
                ad._target = None
                ad._selectors = TIPOS_ACTIVE_SELECTORS
                ad._last_hit_error = None
                ad._last_tab_trace = None
                ad._last_scan_reject_reason = None
                ad._scan_rejected = False
                css, cands = ad._find_selection_candidates(
                    market="1. set - Víťaz",
                    selection="1",
                    market_id="442489408",
                    selection_id="1197507319",
                    event_name=ev_name,
                )
                self.assertEqual(css, RATE_SEL)
                self.assertEqual(len(cands), 1)
                self.assertIsNotNone(ad._target)
                assert ad._target is not None
                self.assertEqual(ad._target[0], key)
            finally:
                browser.close()

    def test_on_event_allows_only_strict_game_group_query_on_dry_adapters(self) -> None:
        tipos_url = "https://tipkurz.etipos.sk/zapas/3066369cxx87"
        syn_url = "https://sport.synottip.sk/zapas/4015890cxx89"

        for ad_cls, base_url, ev_id, maker in (
            (TiposDryRunAdapter, tipos_url, "3066369", _make_tipos_dry),
            (SynottipDryRunAdapter, syn_url, "4015890", _make_synottip_dry),
        ):
            with self.subTest(adapter=ad_cls.__name__):
                drv = _FakeDriver(base_url, {})
                ad = maker(drv, ev_id)
                self.assertTrue(ad._on_event())
                drv.url = f"{base_url}?gameGroup=74"
                self.assertTrue(ad._on_event())
                for bad in (
                    f"{base_url}?gameGroup=74&x=1",
                    f"{base_url}?gameGroup=abc",
                    f"{base_url}?gameGroup=74#frag",
                    f"{base_url}?gameGroup=74\n",
                    f"{base_url}?other=1",
                    f"{base_url.replace(ev_id, '9999999')}?gameGroup=74",
                ):
                    drv.url = bad
                    self.assertFalse(ad._on_event(), bad)

        # Offline TiposAdapter (_ALLOW_TAB_SWITCH = False) must still reject ?gameGroup=74.
        with patch.object(TiposAdapter, "__init__", lambda self, d, **kw: None):
            offline_ad = TiposAdapter.__new__(TiposAdapter)
        offline_drv = _FakeDriver(tipos_url, {})
        offline_ad._driver = offline_drv
        offline_ad._event_id = "3066369"
        self.assertTrue(offline_ad._on_event())
        offline_drv.url = f"{tipos_url}?gameGroup=74"
        self.assertFalse(offline_ad._on_event())


if __name__ == "__main__":
    unittest.main()
