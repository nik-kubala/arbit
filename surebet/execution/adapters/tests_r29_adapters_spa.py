"""Deterministic R29 Track A SPA stale-DOM & Tipos logout-rg regression tests (zero network)."""
from __future__ import annotations

from decimal import Decimal
import unittest
from unittest.mock import patch

from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    SessionHealthStatus,
)
from surebet.execution.adapters.driver import BoundingBox, NavigationResponse
from surebet.execution.adapters.fortuna import (
    FortunaSKAdapter,
    _fortuna_url_matches,
)
from surebet.execution.adapters.nike import (
    NikeSKAdapter,
    _nike_url_matches,
    _title_matches,
)
from surebet.execution.adapters.tests_adapters import (
    FakeDriver,
    FakeElement,
    _build_fortuna_match_driver,
)
from surebet.execution.adapters.tipos import (
    TIPOS_ACTIVE_SELECTORS,
    TiposAdapter,
    TiposDryRunAdapter,
)

FORTUNA_MATCH_A = "https://www.ifortuna.sk/stavkovanie/futbal/piacenza-pordenone"
FORTUNA_SHELL = "https://www.ifortuna.sk/stavkovanie/vysledky"
FORTUNA_MATCH_B = "https://www.ifortuna.sk/stavkovanie/futbal/nottingham-everton"

NIKE_MATCH_A = "https://www.nike.sk/tipovanie/zapas/1017022027"
NIKE_SHELL = "https://www.nike.sk/o-nas"
NIKE_MATCH_B = "https://www.nike.sk/tipovanie/zapas/1018299175"

TIPOS_MATCH_A = "https://tipkurz.etipos.sk/zapas/3066369cxx87"
TIPOS_SHELL = "https://tipkurz.etipos.sk/sk/top-zapasy"
TIPOS_MATCH_B = "https://tipkurz.etipos.sk/zapas/3066348"


class _SpaFakeDriver(FakeDriver):
    """FakeDriver that lets goto() simulate stale SPA URLs and records wait_ms calls."""

    def __init__(self, *, url: str, title: str = "", elements=None, update_url_on_goto: bool = True) -> None:
        super().__init__(url=url, title=title, elements=elements)
        self.update_url_on_goto = update_url_on_goto
        self.waits: list[int] = []
        self.wait_hook = None

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        self.nav_history.append(url)
        if self.update_url_on_goto:
            self._url = url
        return NavigationResponse(url=url, status=200, headers={"content-type": "text/html"})

    def wait_ms(self, ms: int) -> None:
        self.waits.append(ms)
        if self.wait_hook is not None:
            self.wait_hook(len(self.waits), ms)


class _SimpleEl:
    def __init__(
        self,
        text: str = "",
        *,
        attrs: dict[str, str] | None = None,
        children: dict[str, list[_SimpleEl]] | None = None,
        visible: bool = True,
        enabled: bool = True,
        value: str = "",
        on_click=None,
        eval_fn=None,
    ) -> None:
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._value = value
        self._on_click = on_click
        self._eval_fn = eval_fn
        self.clicks = 0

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
        return BoundingBox(10.0, 10.0, 120.0, 34.0)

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

    def query_all(self, selector: str) -> list[_SimpleEl]:
        out: list[_SimpleEl] = []
        for part in selector.split(","):
            out.extend(self._children.get(part.strip(), ()))
        return out

    def _call_on_remote(self, function_declaration: str, arguments=None, *, handle: bool = False):
        del handle
        arg = arguments[0]["value"] if arguments else None
        if self._eval_fn is None:
            return None
        return self._eval_fn(function_declaration, arg)


class _SimpleTiposDriver:
    def __init__(self, url: str, elements: dict[str, list[_SimpleEl]]) -> None:
        self.url = url
        self.elements = elements
        self.waits: list[int] = []

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        self.url = url
        return NavigationResponse(url=url, status=200, content_type="text/html")

    def title(self) -> str:
        return "Tipos"

    def query_all(self, selector: str) -> list[_SimpleEl]:
        out: list[_SimpleEl] = []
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
                "title": lambda _s: "Tipos",
                "locator": lambda _s, _sel: type("_Loc", (), {"count": lambda _l: 0, "first": None})(),
            },
        )()


def _make_tipos_dry(drv: _SimpleTiposDriver, event_id: str) -> TiposDryRunAdapter:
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


def _build_fortuna_spa_driver(*, url: str, selection_id: str, market_id: str, event_name: str, selection: str):
    base_drv, state = _build_fortuna_match_driver(selection_id=selection_id, market_id=market_id)
    orig_on_pick = state["pick_btn"].on_click

    def _on_pick(el: FakeElement) -> None:
        orig_on_pick(el)
        leg = state["betslip_wrapper"].children['[data-test="betslip-leg"]'][0]
        leg.text = f"{event_name}\nZápas : {selection}\n2.15"
        leg.children['[data-test="betslip-leg-selection"]'][0].text = selection

    state["pick_btn"].on_click = _on_pick
    state["pick_btn"].text = f"{selection}\n2.15"
    state["pick_btn"].attrs["data-selection"] = selection
    drv = _SpaFakeDriver(url=url, title=event_name, elements=base_drv.elements, update_url_on_goto=False)
    return drv, state


def _build_nike_spa_driver(
    *,
    url: str,
    market_id: str,
    selection_id: str,
    title_attr: str,
    event_slip_text: str,
    selection_text: str,
    odds: str = "1.95",
):
    state = {"clicks": 0}
    empty_el = _SimpleEl("Váš tiket je prázdny", visible=True)
    payout_el = _SimpleEl("0,00 €")
    submit_btn = _SimpleEl("Staviť", attrs={"type": "button", "data-atid": "te-submit"}, visible=False)
    stake_el = _SimpleEl("", attrs={"type": "text", "data-atid": "te-simple-stake-input"})

    def on_fill(val: str) -> None:
        payout_el._text = f"{(Decimal(val) * Decimal(odds)).quantize(Decimal('0.01')):.2f} €".replace(".", ",")
        submit_btn._text = f"Staviť {Decimal(val):.2f} €"

    stake_el.fill = lambda value, *, timeout_ms=5000: (
        setattr(stake_el, "_value", value),
        on_fill(value),
    )
    leg_el = _SimpleEl(
        f"{event_slip_text}\n{selection_text}\n{odds}",
        attrs={"id": f"te-pick-simple-{market_id}-{selection_id}", "data-atid": "ts-pick-view"},
        children={'[data-atid="te-pick-odds"]': [_SimpleEl(odds)]},
    )
    slip_el = _SimpleEl(
        "",
        children={
            ".te-empty": [empty_el],
            ".te-empty .te-empty-text": [empty_el],
            '[data-atid="ts-pick-view"]': [],
            'input[data-atid="te-simple-stake-input"]': [stake_el],
            '[data-atid="te-submit-win"]': [payout_el],
            '[data-atid="te-submit"]': [submit_btn],
        },
    )

    def on_pick() -> None:
        state["clicks"] += 1
        empty_el._visible = False
        submit_btn._visible = True
        slip_el._children['[data-atid="ts-pick-view"]'] = [leg_el]
        drv.elements['[data-atid="ts-pick-view"]'] = [leg_el]

    box = _SimpleEl(
        f"{selection_text} {odds}",
        attrs={"data-atid": "n1-bet-box", "data-selection-id": selection_id},
        children={
            ".bet-left": [_SimpleEl(selection_text)],
            '[data-atid="n1-bet-odd"]': [_SimpleEl(odds)],
        },
        on_click=on_pick,
    )
    row = _SimpleEl(
        f"{selection_text} {odds}",
        attrs={"data-game-state": "PREMATCH", "title": title_attr},
        children={'a[data-atid="n1-bet-box"]': [box], '[data-atid="n1-bet-box"]': [box]},
    )
    hdr = _SimpleEl(
        "",
        children={'[data-atid="infobox-deposit-value"]': [_SimpleEl("60,00 €")]},
    )
    drv = _SpaFakeDriver(
        url=url,
        title="Tipovanie | Niké",  # Generic unchanged SPA document.title (#71)
        elements={
            'header[data-atid="header-container"]': [hdr],
            '[data-game-state="PREMATCH"]': [row],
            '[data-atid="te-slip"]': [slip_el],
            ".te-empty": [empty_el],
            ".te-empty .te-empty-text": [empty_el],
            'input[data-atid="te-simple-stake-input"]': [stake_el],
            '[data-atid="te-submit-win"]': [payout_el],
            '[data-atid="te-submit"]': [submit_btn],
        },
        update_url_on_goto=False,
    )
    state["row"] = row
    state["box"] = box
    state["slip"] = slip_el
    return drv, state


class TestFortunaSpaStaleDomGuard(unittest.TestCase):
    def test_url_matcher_normalization_and_fail_closed_cases(self) -> None:
        self.assertTrue(_fortuna_url_matches(FORTUNA_MATCH_B, FORTUNA_MATCH_B))
        self.assertTrue(_fortuna_url_matches(FORTUNA_MATCH_B + "/", FORTUNA_MATCH_B + "?tab=all#top"))
        self.assertTrue(_fortuna_url_matches(FORTUNA_MATCH_B, "about:blank"))
        for bad_url in (
            FORTUNA_MATCH_A,
            FORTUNA_SHELL,
            "https://ifortuna.sk/stavkovanie/futbal/nottingham-everton",
            "https://evil.example/stavkovanie/futbal/nottingham-everton",
            "http://www.ifortuna.sk/stavkovanie/futbal/nottingham-everton",
            "https://www.ifortuna.sk:8443/stavkovanie/futbal/nottingham-everton",
            "https://user:pw@www.ifortuna.sk/stavkovanie/futbal/nottingham-everton",
            "",
        ):
            with self.subTest(bad_url=bad_url):
                self.assertFalse(_fortuna_url_matches(FORTUNA_MATCH_B, bad_url))

    def test_match_a_then_shell_then_match_b_rejects_stale_and_waits_for_transition(self) -> None:
        # 1. Match A succeeds on Match A URL.
        drv_a, state_a = _build_fortuna_spa_driver(
            url=FORTUNA_MATCH_A,
            selection_id="ufo:opt:1yp-095-00d-00",
            market_id="ufo:mkt:1yp-095-00d",
            event_name="Piacenza - Pordenone",
            selection="Piacenza",
        )
        ad_a = FortunaSKAdapter(drv_a, poll_interval_s=0.01)
        res_a = ad_a.prepare_leg(
            FORTUNA_MATCH_A, "Zápas", "Piacenza", 5, Decimal("2.10"),
            selection_id="ufo:opt:1yp-095-00d-00", market_id="ufo:mkt:1yp-095-00d",
            event_name="Piacenza - Pordenone",
        )
        self.assertTrue(res_a.ready, res_a.reason)
        self.assertEqual(state_a["selection_clicks"], 1)

        # 2. Lingering Match A DOM/URL or parked shell when requesting Match B -> 0 clicks, bounded <= 600ms wait.
        for stale_url in (FORTUNA_MATCH_A, FORTUNA_SHELL, "https://evil.example/stavkovanie/futbal/nottingham-everton"):
            with self.subTest(stale_url=stale_url):
                drv_stale, state_stale = _build_fortuna_spa_driver(
                    url=stale_url,
                    selection_id="ufo:opt:1yp-09l-002-00",
                    market_id="ufo:mkt:1yp-09l-002",
                    event_name="Nottingham - Everton",
                    selection="Nottingham",
                )
                res_stale = FortunaSKAdapter(drv_stale, poll_interval_s=0.01).prepare_leg(
                    FORTUNA_MATCH_B, "Zápas", "Nottingham", 5, Decimal("2.10"),
                    selection_id="ufo:opt:1yp-09l-002-00", market_id="ufo:mkt:1yp-09l-002",
                    event_name="Nottingham - Everton",
                )
                self.assertFalse(res_stale.ready)
                self.assertEqual(state_stale["selection_clicks"], 0)
                if stale_url.startswith("https://evil.example/"):
                    self.assertEqual(res_stale.status, AdapterPrepareStatus.SESSION_UNHEALTHY)
                    self.assertEqual(res_stale.session_health.attention_reason, "unexpected_origin")
                else:
                    self.assertEqual(res_stale.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)
                    self.assertEqual(sum(drv_stale.waits), 600)

        # 3. Brief SPA transition (Match A -> Shell -> Match B URL + delayed Match B button) succeeds cleanly.
        drv_b, state_b = _build_fortuna_spa_driver(
            url=FORTUNA_MATCH_A,
            selection_id="ufo:opt:1yp-09l-002-00",
            market_id="ufo:mkt:1yp-09l-002",
            event_name="Nottingham - Everton",
            selection="Nottingham",
        )
        css_b = 'button.odds-button[data-id="ufo:opt:1yp-09l-002-00"]'
        match_b_btn = drv_b.elements.pop(css_b)

        def transition(step: int, _ms: int) -> None:
            if step == 2:
                drv_b._url = FORTUNA_SHELL
            elif step == 4:
                drv_b._url = FORTUNA_MATCH_B + "/?view=all#odds"
            elif step == 6:
                drv_b.elements[css_b] = match_b_btn

        drv_b.wait_hook = transition
        res_b = FortunaSKAdapter(drv_b, poll_interval_s=0.01).prepare_leg(
            FORTUNA_MATCH_B, "Zápas", "Nottingham", 5, Decimal("2.10"),
            selection_id="ufo:opt:1yp-09l-002-00", market_id="ufo:mkt:1yp-09l-002",
            event_name="Nottingham - Everton",
        )
        self.assertTrue(res_b.ready, res_b.reason)
        self.assertEqual(state_b["selection_clicks"], 1)
        self.assertEqual(len(drv_b.waits), 6)

    def test_pick_matches_request_vetoes_url_drift_before_click(self) -> None:
        foreign = FORTUNA_MATCH_B.replace("www.ifortuna.sk", "evil.example")
        for drift in (FORTUNA_MATCH_A, foreign):
            with self.subTest(drift=drift):
                drv, state = _build_fortuna_spa_driver(
                    url=FORTUNA_MATCH_B,
                    selection_id="ufo:opt:1yp-09l-002-00",
                    market_id="ufo:mkt:1yp-09l-002",
                    event_name="Nottingham - Everton",
                    selection="Nottingham",
                )
                btn = state["pick_btn"]
                btn.assert_hit_target = lambda: setattr(drv, "_url", drift)
                res = FortunaSKAdapter(drv, poll_interval_s=0.01).prepare_leg(
                    FORTUNA_MATCH_B, "Zápas", "Nottingham", 5, Decimal("2.10"),
                    selection_id="ufo:opt:1yp-09l-002-00", market_id="ufo:mkt:1yp-09l-002",
                    event_name="Nottingham - Everton",
                )
                self.assertEqual(drv.url, drift)
                self.assertFalse(res.ready)
                self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
                self.assertEqual(state["selection_clicks"], 0)


class TestNikeSpaStaleDomGuard(unittest.TestCase):
    def test_url_matcher_and_title_team_checks(self) -> None:
        self.assertFalse(_nike_url_matches(NIKE_MATCH_B, "about:blank"))
        self.assertTrue(_nike_url_matches(NIKE_MATCH_B, NIKE_MATCH_B))
        self.assertTrue(_nike_url_matches(NIKE_MATCH_B, NIKE_MATCH_B + "/?tab=all#top"))
        self.assertTrue(_nike_url_matches(NIKE_MATCH_B, NIKE_MATCH_B + "/barcelona-real"))
        self.assertTrue(_nike_url_matches("https://nike.invalid/game", NIKE_SHELL))
        for bad_url in (
            NIKE_MATCH_A,
            NIKE_SHELL,
            NIKE_MATCH_B + "0",
            "https://nike.sk/tipovanie/zapas/1018299175",
            "https://evil.example/tipovanie/zapas/1018299175",
            "http://www.nike.sk/tipovanie/zapas/1018299175",
        ):
            with self.subTest(bad_url=bad_url):
                self.assertFalse(_nike_url_matches(NIKE_MATCH_B, bad_url))

        # 2-part & 1-part titles verify event_name team tokens when teams or "vs" are present.
        self.assertTrue(_title_matches(_SimpleEl(), "Zápas | Bet ID: 555", "555", "zápas", "Slovan – Trnava"))
        self.assertTrue(_title_matches(_SimpleEl(), "Počet gólov - 1. polčas | Bet ID: 555", "555", "počet gólov - 1. polčas", "Slovan – Trnava"))
        self.assertTrue(_title_matches(_SimpleEl(), "Slovan - Trnava Počet gólov | Bet ID: 555", "555", "slovan - trnava počet gólov", "Slovan – Trnava"))
        self.assertFalse(_title_matches(_SimpleEl(), "Trnava - Slovan Počet gólov | Bet ID: 555", "555", "trnava - slovan počet gólov", "Slovan – Trnava"))
        self.assertFalse(_title_matches(_SimpleEl(), "Piacenza vs Pordenone | Bet ID: 555", "555", "piacenza vs pordenone", "Barcelona - Real"))
        self.assertFalse(_title_matches(_SimpleEl("Piacenza vs Pordenone | 1.95"), "Bet ID: 555", "555", "piacenza vs pordenone", "Barcelona - Real"))
        self.assertTrue(_title_matches(_SimpleEl("Barcelona vs Real | 1.95"), "Bet ID: 555", "555", "barcelona vs real", "Barcelona - Real"))

    def test_match_a_then_shell_then_match_b_ignores_generic_title_and_rejects_stale(self) -> None:
        # 1. Match A succeeds with generic document.title.
        drv_a, state_a = _build_nike_spa_driver(
            url=NIKE_MATCH_A,
            market_id="974917126",
            selection_id="10",
            title_attr="Zápas | Bet ID: 974917126",
            event_slip_text="Piacenza vs Pordenone",
            selection_text="Piacenza",
        )
        res_a = NikeSKAdapter(drv_a, poll_interval_s=0.01).prepare_leg(
            NIKE_MATCH_A, "Zápas", "Piacenza", 5, Decimal("1.90"),
            market_id="974917126", selection_id="10", event_name="Piacenza - Pordenone",
        )
        self.assertTrue(res_a.ready, res_a.reason)
        self.assertEqual(state_a["clicks"], 1)

        # 2. Lingering Match A URL or /o-nas shell rejected when requesting Match B (even with matching DOM IDs).
        for stale_url in (NIKE_MATCH_A, NIKE_SHELL, "about:blank"):
            with self.subTest(stale_url=stale_url):
                drv_stale, state_stale = _build_nike_spa_driver(
                    url=stale_url,
                    market_id="969978897",
                    selection_id="20",
                    title_attr="Zápas | Bet ID: 969978897",
                    event_slip_text="Barcelona vs Real",
                    selection_text="Barcelona",
                )
                res_stale = NikeSKAdapter(drv_stale, poll_interval_s=0.01).prepare_leg(
                    NIKE_MATCH_B, "Zápas", "Barcelona", 5, Decimal("1.90"),
                    market_id="969978897", selection_id="20", event_name="Barcelona - Real",
                )
                self.assertFalse(res_stale.ready)
                self.assertEqual(state_stale["clicks"], 0)
                if stale_url == "about:blank":
                    self.assertEqual(res_stale.status, AdapterPrepareStatus.SESSION_UNHEALTHY)
                    self.assertEqual(res_stale.session_health.attention_reason, "unexpected_origin")
                else:
                    self.assertEqual(res_stale.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)

        # 3. Match B succeeds after transition to /tipovanie/zapas/1018299175/?tab=all#top with generic title.
        drv_b, state_b = _build_nike_spa_driver(
            url=NIKE_MATCH_B + "/?tab=all#top",
            market_id="969978897",
            selection_id="20",
            title_attr="Zápas | Bet ID: 969978897",
            event_slip_text="Barcelona vs Real",
            selection_text="Barcelona",
        )
        res_b = NikeSKAdapter(drv_b, poll_interval_s=0.01).prepare_leg(
            NIKE_MATCH_B, "Zápas", "Barcelona", 5, Decimal("1.90"),
            market_id="969978897", selection_id="20", event_name="Barcelona - Real",
        )
        self.assertTrue(res_b.ready, res_b.reason)
        self.assertEqual(state_b["clicks"], 1)

    def test_pick_matches_request_vetoes_url_drift_to_shell(self) -> None:
        drv, state = _build_nike_spa_driver(
            url=NIKE_MATCH_B,
            market_id="969978897",
            selection_id="20",
            title_attr="Zápas | Bet ID: 969978897",
            event_slip_text="Barcelona vs Real",
            selection_text="Barcelona",
        )
        state["box"].assert_hit_target = lambda: setattr(drv, "_url", NIKE_SHELL)
        res = NikeSKAdapter(drv, poll_interval_s=0.01).prepare_leg(
            NIKE_MATCH_B, "Zápas", "Barcelona", 5, Decimal("1.90"),
            market_id="969978897", selection_id="20", event_name="Barcelona - Real",
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(state["clicks"], 0)


class TestTiposSpaAndLogoutRgGuard(unittest.TestCase):
    def _build_tipos_dom(self, *, event_id: str, title: str, market_id: str, selection_id: str, sel_label: str):
        key = f"{event_id}-0-13d{market_id}-{market_id}_{selection_id}"
        rate_el = _SimpleEl(
            f"{sel_label}\n2,10",
            eval_fn=lambda expr, arg: (
                {"key": key, "bad": None, "selectable": True, "market_match": True, "odd_name": sel_label}
                if isinstance(arg, dict)
                else [True, False, []]
            ),
        )
        wrap_el = _SimpleEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
        elements = {
            ".ticket-main-wrapper": [wrap_el],
            ".event-detail-title": [_SimpleEl(title)],
            '.event-detail-page .event-detail-content div.rate-btn[data-test-role="rate"]': [rate_el],
        }
        return elements, rate_el

    def test_match_a_then_shell_then_match_b_and_strict_gamegroup(self) -> None:
        # Match A URL rejects Match B adapter; Shell URL rejects Match B adapter.
        els_a, rate_a = self._build_tipos_dom(
            event_id="3066369", title="Piacenza - Pordenone", market_id="100", selection_id="1", sel_label="1",
        )
        for stale_url, expected_reason in (
            (TIPOS_MATCH_A, "not_on_event"),
            (TIPOS_SHELL, "not_on_event"),
            (TIPOS_MATCH_B + "?gameGroup=12&extra=1", "not_on_event"),
        ):
            with self.subTest(stale_url=stale_url):
                drv = _SimpleTiposDriver(stale_url, els_a)
                ad = _make_tipos_dry(drv, "3066348")
                with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
                    _sel, cands = ad._find_selection_candidates(
                        market="Víťaz", selection="1", market_id="200", selection_id="2",
                        event_name="AS Rím - Juventus",
                    )
                self.assertEqual(cands, [])
                self.assertEqual(rate_a.clicks, 0)
                self.assertEqual(ad._last_tab_trace[0]["reason"], expected_reason)

        # Match B URL (including strict ?gameGroup=<digits> from R27i) finds Match B candidate cleanly.
        els_b, rate_b = self._build_tipos_dom(
            event_id="3066348", title="AS Rím - Juventus", market_id="200", selection_id="2", sel_label="1",
        )
        drv_b = _SimpleTiposDriver(TIPOS_MATCH_B + "?gameGroup=12", els_b)
        ad_b = _make_tipos_dry(drv_b, "3066348")
        with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
            self.assertTrue(ad_b._on_event())
            _sel, cands = ad_b._find_selection_candidates(
                market="Víťaz", selection="1", market_id="200", selection_id="2",
                event_name="AS Rím - Juventus",
            )
        self.assertEqual(cands, [rate_b])

    def test_logout_rg_fails_closed_even_if_wrapper_claims_logged_in(self) -> None:
        wrap_el = _SimpleEl("Váš tiket neobsahuje žiadne tipy.", eval_fn=lambda _e, _a: [True, False, []])
        for url in (
            "https://tipkurz.etipos.sk/logout-rg",
            "https://tipkurz.etipos.sk/sk/LOGOUT-RG?reason=daily_limit",
        ):
            with self.subTest(url=url):
                drv = _SimpleTiposDriver(url, {".ticket-main-wrapper": [wrap_el]})
                ad = _make_tipos_dry(drv, "3066348")
                with patch("surebet.execution.adapters.tipos._evaluate", side_effect=lambda el, expr, arg=None: el._call_on_remote(expr, [{"value": arg}])):
                    self.assertEqual(ad._detect_bookmaker_logged_out(""), "tipos_logout_rg")
                    health = ad.check_session_health(record_audit=False)
                self.assertFalse(health.healthy)
                self.assertFalse(health.logged_in)
                self.assertEqual(health.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertEqual(health.attention_reason, "logout_rg")
                self.assertEqual(health.detail, "logout_rg")

        # Also check TiposAdapter inherits the same hook.
        drv_mock = _SimpleTiposDriver("https://tipkurz.etipos.sk/logout-rg", {})
        ad_mock = object.__new__(TiposAdapter)
        ad_mock._driver = drv_mock
        self.assertEqual(ad_mock._detect_bookmaker_logged_out(""), "tipos_logout_rg")

    def test_tipos_r28b_blur_payout_poll_stays_intact(self) -> None:
        state = {"payout": "10,00 €", "blurred": False, "polls": 0}
        payout_el = _SimpleEl("10,00 €")
        stake_el = _SimpleEl("5", attrs={"type": "text", "data-test-role": "summary__total-stake"})
        summary_item = _SimpleEl(
            "",
            children={
                ".label-text": [_SimpleEl("Eventuálna výhra")],
                ".fake-input .value": [payout_el],
            },
        )
        root_el = _SimpleEl("", children={".ticket-summary-item": [summary_item]})
        drv = _SimpleTiposDriver(
            TIPOS_MATCH_B,
            {
                ".ticket-main-wrapper": [root_el],
                'input[data-test-role="summary__total-stake"]': [stake_el],
            },
        )

        def fake_wait(_ms: int) -> None:
            state["polls"] += 1
            if state["blurred"] and state["polls"] >= 2:
                payout_el._text = "21,00 €"

        drv.wait_ms = fake_wait
        ad = _make_tipos_dry(drv, "3066348")

        def fake_eval(_el, expr, _arg=None):
            if "document.activeElement" in expr:
                return True
            if "e.blur()" in expr:
                state["blurred"] = True
                return True
            return None

        with (
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=fake_eval),
            patch.object(ad, "_locate_stake_input", return_value=('input[data-test-role="summary__total-stake"]', stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch.object(ad, "_betslip_root", return_value=root_el),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 2100)
        self.assertTrue(state["blurred"])
        self.assertEqual(state["polls"], 2)


if __name__ == "__main__":
    unittest.main()
