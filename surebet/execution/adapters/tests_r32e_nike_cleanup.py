"""Deterministic offline unit tests for R32e Track C NikeSK fixes.

Covers:
1. ``NikeSKAdapter._leg_labels_match`` team-scoped trailing home/away suffix stripping
   (including exact live reproduction ``20261221-110640_6ea81ca7``).
2. Negative safety tests ensuring side markers are never stripped without a matching
   team prefix and wrong team / wrong side / wrong line / wrong event fail closed.
3. ``BaseBrowserExecutionAdapter.prepare_leg`` passing ``owned_identity`` on Step 5
   ``betslip_leg_selection_mismatch`` so ``clear_prepared_leg`` cleans up a verified
   owned leg while refusing unverified or event-mismatched legs.
"""
from __future__ import annotations

from decimal import Decimal
import unittest
from unittest.mock import patch
from typing import Any

from surebet.execution.adapters.base import AdapterPrepareStatus
from surebet.execution.adapters.driver import BoundingBox, BrowserDriver, NavigationResponse
from surebet.execution.adapters.nike import NikeSKAdapter


class _RecordingAudit:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def record_step(self, **kwargs: Any) -> int:
        seq = len(self.steps) + 1
        entry = dict(kwargs)
        entry["seq"] = seq
        self.steps.append(entry)
        return seq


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
    ) -> None:
        self._text = text
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._on_click = on_click
        self.clicks = 0

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def inner_text(self) -> str:
        return self._text

    def text_content(self) -> str:
        return self._text

    def input_value(self) -> str:
        return ""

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
        del value, timeout_ms

    def query_all(self, selector: str) -> list[_FakeEl]:
        if selector in self._children:
            return list(self._children[selector])
        # Support comma-separated selector queries used by clear_prepared_leg / helpers.
        found: list[_FakeEl] = []
        seen: set[int] = set()
        for part in (p.strip() for p in selector.split(",")):
            for el in self._children.get(part, ()):
                if id(el) not in seen:
                    seen.add(id(el))
                    found.append(el)
        return found


class _FakeDriver(BrowserDriver):
    def __init__(self, url: str, elements: dict[str, list[_FakeEl]] | None = None) -> None:
        self._url = url
        self.elements: dict[str, list[_FakeEl]] = {k: list(v) for k, v in (elements or {}).items()}
        self.waits_ms: list[int] = []

    @property
    def url(self) -> str:
        return self._url

    def goto(self, url: str, *, timeout_ms: int = 10000) -> NavigationResponse:
        del timeout_ms
        self._url = url
        return NavigationResponse(url=url, status=200)

    def current_url(self) -> str:
        return self._url

    def page_title(self) -> str:
        return "NikeSK"

    def body_text(self) -> str:
        return "Lusail - Al Gharafa"

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return "<div class='te-betslip'></div>"

    def query_all(self, selector: str) -> list[_FakeEl]:
        return list(self.elements.get(selector, ()))

    def wait_ms(self, ms: int) -> None:
        self.waits_ms.append(ms)


def _make_nike_adapter(driver: _FakeDriver) -> NikeSKAdapter:
    return NikeSKAdapter(driver, poll_interval_s=0.0, action_timeout_s=0.2)


def _build_nike_prepare_fixture(
    *,
    match_url: str = "https://www.nike.sk/tipovanie/zapas/12345678/lusail-al-gharafa",
    pick_event_id: str = "12345678",
    market_id: str = "975617565",
    selection_id: str = "49",
    market: str = "Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
    selection: str = "menej ako 0.5",
    event_name: str = "Lusail - Al Gharafa",
    odds_text: str = "2.15",
    leg_el_id: str | None = "te-pick-simple-975617565-49",
    leg_event_id: str | None = "12345678",
    leg_match_text: str = "LusailvsAl Gharafa",
    leg_selection_text: str = "Completely wrong market labelmenej ako 0.5",
) -> tuple[_FakeDriver, _FakeEl, _FakeEl]:
    drv = _FakeDriver(match_url)
    empty_el = _FakeEl("Váš tiket je prázdny")
    remove_btn = _FakeEl("×", attrs={"data-atid": "te-pick-close-button"})

    def _on_remove() -> None:
        drv.elements['[data-atid="ts-pick-view"]'] = []
        drv.elements[".te-empty .te-empty-text"] = [empty_el]

    remove_btn._on_click = _on_remove

    leg_attrs: dict[str, str] = {"data-atid": "ts-pick-view"}
    if leg_el_id is not None:
        leg_attrs["id"] = leg_el_id
    if leg_event_id is not None:
        leg_attrs["data-event-id"] = leg_event_id

    leg_el = _FakeEl(
        f"{leg_match_text}\n{leg_selection_text}\n{odds_text}",
        attrs=leg_attrs,
        children={
            '[data-atid="ts-pick-match"]': [_FakeEl(leg_match_text)],
            '[data-atid="ts-pick-selection"]': [_FakeEl(leg_selection_text)],
            '[data-atid="te-pick-odds"]': [_FakeEl(odds_text)],
            '[data-atid="te-pick-close-button"]': [remove_btn],
        },
    )

    bet_box = _FakeEl(
        f"{selection}\n{odds_text}",
        attrs={
            "data-atid": "n1-bet-box",
            "data-event-id": pick_event_id,
            "data-market-id": market_id,
            "data-selection-id": selection_id,
            "data-id": selection_id,
        },
        children={
            ".bet-left": [_FakeEl(selection)],
            '[data-atid="n1-bet-odd"]': [_FakeEl(odds_text)],
        },
    )

    def _on_bet_click() -> None:
        drv.elements[".te-empty .te-empty-text"] = []
        drv.elements['[data-atid="ts-pick-view"]'] = [leg_el]

    bet_box._on_click = _on_bet_click

    title = f"{market} | Bet ID: {market_id}"
    row_el = _FakeEl(
        f"{market}\n{selection} {odds_text}",
        attrs={"data-game-state": "PREMATCH", "title": title},
        children={
            '[data-atid="n1-bet-box"]': [bet_box],
        },
    )

    drv.elements = {
        '[data-atid="infobox-username"]': [_FakeEl("tester")],
        '[data-atid="infobox-deposit-value"]': [_FakeEl("100,00 €")],
        ".te-empty .te-empty-text": [empty_el],
        '[data-game-state="PREMATCH"]': [row_el],
    }
    return drv, bet_box, remove_btn


class TestR32eNikeTeamTotalAndCleanup(unittest.TestCase):
    def test_exact_live_repro_20261221_110640_6ea81ca7(self) -> None:
        ad = _make_nike_adapter(_FakeDriver("https://www.nike.sk/tipovanie/zapas/12345678"))
        leg_info = {
            "match_text": "LusailvsAl Gharafa",
            "selection_text": "Al Gharafa počet gólovmenej ako 0.5",
        }
        self.assertTrue(
            ad._leg_labels_match(
                leg_info,
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
            )
        )

    def test_matching_home_and_away_side_suffix_variants(self) -> None:
        ad = _make_nike_adapter(_FakeDriver("https://www.nike.sk/tipovanie/zapas/12345678"))
        home_leg = {
            "match_text": "LusailvsAl Gharafa",
            "selection_text": "Lusail počet gólovviac ako 1.5",
        }
        for suffix in ("domaci", "domáci", "domácich", "domacich"):
            with self.subTest(home_suffix=suffix):
                self.assertTrue(
                    ad._leg_labels_match(
                        home_leg,
                        event_name="Lusail - Al Gharafa",
                        market=f"Lusail - Al Gharafa: Lusail počet gólov {suffix}",
                        selection="viac ako 1.5",
                    )
                )
        away_leg = {
            "match_text": "LusailvsAl Gharafa",
            "selection_text": "Al Gharafa počet gólovmenej ako 0.5",
        }
        for suffix in ("hosti", "hostí", "hostia"):
            with self.subTest(away_suffix=suffix):
                self.assertTrue(
                    ad._leg_labels_match(
                        away_leg,
                        event_name="Lusail - Al Gharafa",
                        market=f"Lusail - Al Gharafa: Al Gharafa počet gólov {suffix}",
                        selection="menej ako 0.5",
                    )
                )
        # Also works when the requested market header has no event prefix.
        self.assertTrue(
            ad._leg_labels_match(
                away_leg,
                event_name="Lusail - Al Gharafa",
                market="Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
            )
        )

    def test_negative_safety_no_cross_team_or_bare_stripping(self) -> None:
        ad = _make_nike_adapter(_FakeDriver("https://www.nike.sk/tipovanie/zapas/12345678"))
        # Wrong team on betslip.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Gharafa", "selection_text": "Lusail počet gólovmenej ako 0.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
            )
        )
        # Bare "počet gólov hosti" without away team prefix MUST NOT be stripped.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Gharafa", "selection_text": "počet gólovmenej ako 0.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: počet gólov hosti",
                selection="menej ako 0.5",
            )
        )
        # Wrong side suffix on away team ("domaci") MUST NOT be stripped.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Gharafa", "selection_text": "Al Gharafa počet gólovmenej ako 0.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov domaci",
                selection="menej ako 0.5",
            )
        )
        # Wrong side suffix on home team ("hosti") MUST NOT be stripped.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Gharafa", "selection_text": "Lusail počet gólovviac ako 1.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Lusail počet gólov hosti",
                selection="viac ako 1.5",
            )
        )
        # Wrong line.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Gharafa", "selection_text": "Al Gharafa počet gólovmenej ako 1.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
            )
        )
        # Wrong event.
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsAl Sadd", "selection_text": "Al Gharafa počet gólovmenej ako 0.5"},
                event_name="Lusail - Al Gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
            )
        )
        # Home prefix of away name: away suffix still strips for away team, never for home team.
        self.assertTrue(
            ad._leg_labels_match(
                {"match_text": "LusailvsLusail U21", "selection_text": "Lusail U21 počet gólovmenej ako 0.5"},
                event_name="Lusail - Lusail U21",
                market="Lusail - Lusail U21: Lusail U21 počet gólov hosti",
                selection="menej ako 0.5",
            )
        )
        self.assertFalse(
            ad._leg_labels_match(
                {"match_text": "LusailvsLusail U21", "selection_text": "Lusail počet gólovmenej ako 0.5"},
                event_name="Lusail - Lusail U21",
                market="Lusail - Lusail U21: Lusail počet gólov hosti",
                selection="menej ako 0.5",
            )
        )

    def test_prepare_leg_label_mismatch_preserves_owned_identity_for_cleanup(self) -> None:
        drv, bet_box, remove_btn = _build_nike_prepare_fixture(
            leg_el_id="te-pick-simple-975617565-49",
            leg_event_id="12345678",
            leg_selection_text="Completely wrong market labelmenej ako 0.5",
        )
        ad = _make_nike_adapter(drv)
        audit = _RecordingAudit()
        res = ad.prepare_leg(
            match_url="https://www.nike.sk/tipovanie/zapas/12345678/lusail-al-gharafa",
            market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
            selection="menej ako 0.5",
            stake_eur=10,
            min_acceptable_odds=Decimal("2.00"),
            expected_odds=Decimal("2.15"),
            market_id="975617565",
            selection_id="49",
            event_name="Lusail - Al Gharafa",
            audit=audit,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(res.reason, "betslip_leg_selection_mismatch")
        self.assertEqual(bet_box.clicks, 1)
        self.assertIsNotNone(res._leg_identity)
        self.assertEqual(res._leg_identity.event_id, "12345678")
        self.assertEqual(res._leg_identity.request[2], "975617565")
        self.assertEqual(res._leg_identity.request[3], "49")

        cleared = ad.clear_prepared_leg(res, audit=audit)
        self.assertTrue(cleared)
        self.assertEqual(remove_btn.clicks, 1)
        self.assertTrue(ad._confirmed_empty()[0])

    def test_prepare_leg_label_mismatch_refuses_cleanup_when_identity_missing(self) -> None:
        drv, bet_box, remove_btn = _build_nike_prepare_fixture(
            leg_el_id="te-pick-simple-975617565-49",
            leg_event_id="12345678",
            leg_selection_text="Completely wrong market labelmenej ako 0.5",
        )
        ad = _make_nike_adapter(drv)
        audit = _RecordingAudit()
        with patch.object(ad, "_leg_identity", return_value=None):
            res = ad.prepare_leg(
                match_url="https://www.nike.sk/tipovanie/zapas/12345678/lusail-al-gharafa",
                market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
                selection="menej ako 0.5",
                stake_eur=10,
                min_acceptable_odds=Decimal("2.00"),
                expected_odds=Decimal("2.15"),
                market_id="975617565",
                selection_id="49",
                event_name="Lusail - Al Gharafa",
                audit=audit,
            )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(res.reason, "betslip_leg_selection_mismatch")
        self.assertEqual(bet_box.clicks, 1)
        self.assertIsNone(res._leg_identity)

        cleared = ad.clear_prepared_leg(res, audit=audit)
        self.assertFalse(cleared)
        self.assertEqual(remove_btn.clicks, 0)
        self.assertEqual(audit.steps[-1]["error"], "unverified_preparation_or_session")

    def test_prepare_leg_malformed_nike_id_refuses_cleanup(self) -> None:
        drv, bet_box, remove_btn = _build_nike_prepare_fixture(
            leg_el_id="unexpected-foreign-id",
            leg_event_id="12345678",
            leg_selection_text="Completely wrong market labelmenej ako 0.5",
        )
        ad = _make_nike_adapter(drv)
        audit = _RecordingAudit()
        res = ad.prepare_leg(
            match_url="https://www.nike.sk/tipovanie/zapas/12345678/lusail-al-gharafa",
            market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
            selection="menej ako 0.5",
            stake_eur=10,
            min_acceptable_odds=Decimal("2.00"),
            expected_odds=Decimal("2.15"),
            market_id="975617565",
            selection_id="49",
            event_name="Lusail - Al Gharafa",
            audit=audit,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_SUSPENDED)
        self.assertEqual(bet_box.clicks, 1)
        self.assertIsNone(res._leg_identity)

        cleared = ad.clear_prepared_leg(res, audit=audit)
        self.assertFalse(cleared)
        self.assertEqual(remove_btn.clicks, 0)
        self.assertEqual(audit.steps[-1]["error"], "unverified_preparation_or_session")

    def test_prepare_leg_label_mismatch_refuses_cleanup_when_event_mismatched(self) -> None:
        drv, bet_box, remove_btn = _build_nike_prepare_fixture(
            leg_el_id="te-pick-simple-975617565-49",
            leg_event_id="99999999",
            leg_selection_text="Completely wrong market labelmenej ako 0.5",
        )
        ad = _make_nike_adapter(drv)
        audit = _RecordingAudit()
        res = ad.prepare_leg(
            match_url="https://www.nike.sk/tipovanie/zapas/12345678/lusail-al-gharafa",
            market="Lusail - Al Gharafa: Al Gharafa počet gólov hosti",
            selection="menej ako 0.5",
            stake_eur=10,
            min_acceptable_odds=Decimal("2.00"),
            expected_odds=Decimal("2.15"),
            market_id="975617565",
            selection_id="49",
            event_name="Lusail - Al Gharafa",
            audit=audit,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
        self.assertEqual(res.reason, "betslip_leg_selection_mismatch")
        self.assertEqual(bet_box.clicks, 1)
        self.assertIsNone(res._leg_identity)

        cleared = ad.clear_prepared_leg(res, audit=audit)
        self.assertFalse(cleared)
        self.assertEqual(remove_btn.clicks, 0)
        self.assertEqual(audit.steps[-1]["error"], "unverified_preparation_or_session")


if __name__ == "__main__":
    unittest.main()
