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


if __name__ == "__main__":
    unittest.main()
