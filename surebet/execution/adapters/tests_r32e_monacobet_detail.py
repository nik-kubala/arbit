"""Offline unit tests for R32e Track B MonacoBetSK guest logout and DualSoft matchCode detail adapter."""
from __future__ import annotations

from decimal import Decimal
import unittest
from unittest.mock import patch

from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.monacobet import (
    _MONACOBET_DETAIL_BTN_SELECTOR,
    _MONACOBET_HIGHLIGHTS_BTN_SELECTOR,
    _MONACOBET_LOGIN_TOGGLE,
    _MONACOBET_PLAYER_TOGGLE,
    _MONACOBET_USER_ICON,
    MonacoBetDryRunAdapter,
    _oopif_has_match_code,
    _parse_monaco_tip_detail,
    _parse_monaco_tip_parts,
    _resolve_monaco_market_spec,
)
from surebet.execution.adapters.tests_r27_dryrun_adapters import (
    _FakeCdpClient,
    _FakeCdpDriver,
    _FakeEl,
)
from surebet.execution.journal import LiveExecutionForbiddenError
from surebet.execution.pilot_audit import AuditAttemptSession
from surebet.execution.readers.models import (
    AccessGateKind,
    AccessGateSignals,
    AccessGateVerdict,
)


class _RecordingAudit(AuditAttemptSession):
    def __init__(self) -> None:
        self.steps: list[dict] = []
        self.dom_snapshots: list[str] = []

    def save_dom_snapshot(
        self,
        *,
        step_seq: int,
        action: str,
        dom_html: str | bytes | None = None,
        html: str | bytes | None = None,
        already_sanitized: bool = False,
    ) -> str:
        del already_sanitized
        payload = dom_html if dom_html is not None else html
        self.dom_snapshots.append(payload.decode("utf-8") if isinstance(payload, bytes) else (payload or ""))
        return f"{step_seq:04d}_{action}_dom.html"

    def record_step(self, **kwargs) -> int:
        self.steps.append(dict(kwargs))
        return len(self.steps)


class _ExpandableGroupEl(_FakeEl):
    """Fake DualSoft ds-bet-group whose header expands collapsed .odds-row nodes after one click."""

    def __init__(
        self,
        label: str,
        rows: list[_FakeEl],
        *,
        expanded: bool = False,
        header_attrs: dict[str, str] | None = None,
        header_enabled: bool = True,
        header_text: str | None = None,
        expand_on_click: bool = True,
    ) -> None:
        self.expanded = expanded
        self._all_rows = list(rows)
        label_el = _FakeEl(label, attrs={"class": "match-special-bet-pick-group--label"})
        cls = "match-special-bet-pick-group selected" if expanded else "match-special-bet-pick-group"
        attrs = {"class": cls}
        if header_attrs:
            attrs.update(header_attrs)
        self.header = _FakeEl(
            header_text if header_text is not None else label,
            attrs=attrs,
            children={".match-special-bet-pick-group--label": [label_el]},
            enabled=header_enabled,
        )
        self.header_clicks = 0

        def _click(timeout_ms: int = 5000) -> None:
            del timeout_ms
            self.header_clicks += 1
            self.header.clicks += 1
            if expand_on_click:
                self.expanded = True
                self.header._attrs["class"] = "match-special-bet-pick-group selected"
                for row in self._all_rows:
                    row._visible = True

        self.header.click = _click
        if not expanded:
            for row in self._all_rows:
                row._visible = False
        super().__init__(
            label,
            children={
                ".match-special-bet-pick-group": [self.header],
                ".odds-row": self._all_rows,
            },
        )


def _odd_btn(label: str, odd: str, *, visible: bool = True, enabled: bool = True, attrs: dict[str, str] | None = None) -> _FakeEl:
    return _FakeEl(
        f"{label} {odd}",
        attrs=attrs,
        children={"span.odd-btn--odd": [_FakeEl(odd, visible=visible)]},
        visible=visible,
        enabled=enabled,
    )


def _line_row(line: str | None, buttons: list[_FakeEl], *, visible: bool = True) -> _FakeEl:
    children: dict[str, list[_FakeEl]] = {"ds-odd button.odd-btn": buttons}
    if line is not None:
        children["ds-special-value-column"] = [_FakeEl(line, visible=visible)]
    return _FakeEl(f"{line or ''}", children=children, visible=visible)


def _display_contents_line_row(line: str, buttons: list[_FakeEl], *, visible: bool = True) -> _FakeEl:
    """Model live DualSoft <ds-special-value-column> with display: contents (0x0 host rect)."""
    inner_btn = _FakeEl(line, attrs={"class": "odd-btn special-odd-btn"}, visible=visible)
    inner_col = _FakeEl(
        line,
        attrs={"class": "odd-col oddColCount3"},
        children={".special-odd-btn": [inner_btn]},
        visible=visible,
    )
    sv_host = _FakeEl(
        line,
        children={
            ".special-odd-btn": [inner_btn],
            ".odd-col": [inner_col],
        },
        visible=False,
    )
    return _FakeEl(
        line,
        children={
            "ds-special-value-column": [sv_host],
            "ds-odd button.odd-btn": buttons,
        },
        visible=visible,
    )


class TestR32eTopFrameLogoutAndFailClosed(unittest.TestCase):
    PORTAL = "https://kurzy.monacobet.sk/kurzy"
    OOPIF_URL = "https://ibet-monaco.dualsoft.bet/sport-betting/highlights"

    def _make_harness(self, *, guest: bool = False, account: bool = False, with_oopif: bool = True):
        top_els: dict[str, list[_FakeEl]] = {}
        if guest:
            top_els[_MONACOBET_LOGIN_TOGGLE] = [_FakeEl("Prihlásiť sa")]
        if account:
            top_els[_MONACOBET_PLAYER_TOGGLE] = [_FakeEl("999.99 EUR")]
            top_els[_MONACOBET_USER_ICON] = [_FakeEl("")]
        if with_oopif:
            top_els["iframe#dynamicIframe"] = [_FakeEl("")]
        targets = [{"targetId": "t-1", "type": "iframe", "url": self.OOPIF_URL}] if with_oopif else []
        client = _FakeCdpClient(targets)
        top = _FakeCdpDriver(self.PORTAL, top_els, client=client)
        oopif = _FakeCdpDriver(
            self.OOPIF_URL,
            {
                "ds-ticket .ticket-wrapper": [_FakeEl("")],
                "span.ticket-header--matches-nmb": [_FakeEl("0")],
                "div.empty-ticket--wrapper": [_FakeEl("Kliknutím na kurz začnete stávkovať")],
            },
            client=client,
        )
        ad = MonacoBetDryRunAdapter(top)
        return client, top, oopif, ad

    def test_guest_login_toggle_returns_logged_out_with_redacted_audit(self) -> None:
        _, top, oopif, ad = self._make_harness(guest=True, account=False, with_oopif=False)
        top.outer_html = lambda sel=None: (
            '<a data-test-role="menu__toggle menu__toggle--login">Prihlásiť sa user@example.com 123.45 EUR</a>'
            if sel == _MONACOBET_LOGIN_TOGGLE
            else ""
        )
        audit = _RecordingAudit()
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            res = ad.check_session_health(record_audit=True, audit=audit)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
        self.assertFalse(res.logged_in)
        self.assertFalse(res.healthy)
        self.assertFalse(res.needs_attention)
        self.assertIsNone(res.attention_reason)
        self.assertEqual(res.detail, "monacobet_guest_detected")
        self.assertIsNone(res.balance_minor)
        self.assertEqual(len(audit.steps), 1)
        self.assertEqual(len(audit.dom_snapshots), 1)
        snap = audit.dom_snapshots[0]
        self.assertIn("menu__toggle--login", snap)
        self.assertIn("[redacted]", snap)
        self.assertNotIn("123.45", snap)
        self.assertNotIn("user@example.com", snap)
        self.assertFalse(audit.steps[0]["meta"]["balance_present"])

    def test_login_link_rendered_after_the_first_look_still_means_logged_out(self) -> None:
        for appears in (True, False):
            with self.subTest(appears=appears):
                _, top, oopif, ad = self._make_harness()

                def wait(_ms):
                    if appears:
                        top.elements[_MONACOBET_LOGIN_TOGGLE] = [_FakeEl("Prihlásiť sa")]

                top.wait_ms = oopif.wait_ms = wait
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
                    res = ad.check_session_health(record_audit=False)
                self.assertEqual((res.status, res.detail), (
                    (SessionHealthStatus.LOGGED_OUT, "monacobet_guest_detected") if appears
                    else (SessionHealthStatus.NEEDS_ATTENTION, "logged_in_indicator_missing")))

    def test_unclear_page_names_the_missing_part(self) -> None:
        for account, missing in ((False, "account"), (True, "ticket")):
            with self.subTest(missing=missing):
                _, _, oopif, ad = self._make_harness(account=account)
                if account:
                    oopif.elements["ds-ticket .ticket-wrapper"] = []
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
                    res = ad.check_session_health(record_audit=False)
                self.assertEqual((res.detail, res.metadata.get("missing")), ("logged_in_indicator_missing", missing))

    def test_conflicting_guest_and_account_fails_closed(self) -> None:
        _, _, oopif, ad = self._make_harness(guest=True, account=True, with_oopif=True)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            res = ad.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(res.logged_in)
        self.assertFalse(res.healthy)
        self.assertTrue(res.needs_attention)
        self.assertEqual(res.attention_reason, "conflicting_session")

    def test_fail_closed_gates_precede_guest_toggle(self) -> None:
        # unexpected_frame_chain without guest toggle
        _, _, oopif_no, ad_no = self._make_harness(guest=False, account=True, with_oopif=False)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_no):
            res_chain = ad_no.check_session_health(record_audit=False)
        self.assertEqual(res_chain.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_chain.attention_reason, "unexpected_frame_chain")

        # HTTP 403 / 401 / 407 / 429 stay fail-closed even when guest toggle is visible
        _, _, oopif, ad = self._make_harness(guest=True, account=False, with_oopif=True)
        for status in (401, 403, 407, 429):
            with self.subTest(status=status):
                with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
                    res = ad.check_session_health(record_audit=False, response_meta={"status": status})
                self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertTrue(res.needs_attention)
                self.assertIn(str(status), res.detail)

        # CAPTCHA / WAF / login_input / 2FA stay NEEDS_ATTENTION
        for label, verdict in (
            ("captcha", AccessGateVerdict(True, AccessGateKind.CAPTCHA, "captcha")),
            ("waf", AccessGateVerdict(True, AccessGateKind.CLOUDFLARE_WAF, "cf")),
            ("login_input", AccessGateVerdict(False, AccessGateKind.NONE, "", signals=AccessGateSignals(has_login_input=True))),
        ):
            with self.subTest(gate=label):
                with (
                    patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif),
                    patch("surebet.execution.adapters.monacobet.detect_access_gate", return_value=verdict),
                ):
                    res = ad.check_session_health(record_audit=False)
                self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertTrue(res.needs_attention)

        # 2FA visible stays NEEDS_ATTENTION
        _, top_2fa, oopif_2fa, ad_2fa = self._make_harness(guest=True, account=False, with_oopif=True)
        top_2fa.elements[ad_2fa.selectors.two_fa_selectors[0]] = [_FakeEl("OTP", visible=True)]
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_2fa):
            res_2fa = ad_2fa.check_session_health(record_audit=False)
        self.assertEqual(res_2fa.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_2fa.attention_reason, "two_factor_challenge")

        # transport_error stays NEEDS_ATTENTION
        client_err, _, oopif_err, ad_err = self._make_harness(guest=True, account=False, with_oopif=True)
        client_err.is_broken = True
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_err):
            res_err = ad_err.check_session_health(record_audit=False)
        self.assertEqual(res_err.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_err.attention_reason, "transport_error")

        # unexpected_portal_url stays NEEDS_ATTENTION
        _, top_url, oopif_url, ad_url = self._make_harness(guest=True, account=False, with_oopif=True)
        top_url._url = "https://kurzy.monacobet.sk/other"
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_url):
            res_url = ad_url.check_session_health(record_audit=False)
        self.assertEqual(res_url.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_url.attention_reason, "unexpected_portal_url")


class TestR32eMatchCodeDetailAndMultiMarket(unittest.TestCase):
    PORTAL = "https://kurzy.monacobet.sk/kurzy"
    OOPIF_HIGHLIGHTS = "https://ibet-monaco.dualsoft.bet/sport-betting/highlights"
    FIXTURE = "513835456"
    OOPIF_DETAIL = f"https://ibet-monaco.dualsoft.bet/sport-betting/highlights?specialWord=special&matchCode={FIXTURE}"

    def _make_detail_harness(
        self,
        *,
        groups: list[_FakeEl],
        header_text: str = "Safa - Qarabag",
        oopif_url: str | None = None,
        fixture: str | None = FIXTURE,
    ):
        url = oopif_url if oopif_url is not None else self.OOPIF_HIGHLIGHTS
        client = _FakeCdpClient([{"targetId": "t-1", "type": "iframe", "url": url}])
        top = _FakeCdpDriver(
            self.PORTAL,
            {
                "iframe#dynamicIframe": [_FakeEl("")],
                _MONACOBET_PLAYER_TOGGLE: [_FakeEl("")],
                _MONACOBET_USER_ICON: [_FakeEl("")],
            },
            client=client,
        )
        cnt_el = _FakeEl("0")
        emp_el = _FakeEl("Kliknutím na kurz začnete stávkovať")
        oopif = _FakeCdpDriver(
            url,
            {
                "ds-ticket .ticket-wrapper": [_FakeEl("")],
                "span.ticket-header--matches-nmb": [cnt_el],
                "div.empty-ticket--wrapper": [emp_el],
                "ds-match-special-header": [_FakeEl(header_text)],
                "ds-match-special ds-bet-group": groups,
            },
            client=client,
        )
        ad = MonacoBetDryRunAdapter(top)
        ad._event_id = fixture
        return client, top, oopif, ad, cnt_el, emp_el

    def _make_slip_leg(self, home: str, away: str, tip_text: str, *, odd_text: str = "") -> _FakeEl:
        del odd_text
        home_el = _FakeEl(home, attrs={"class": "ticket-match-teams--team"})
        away_el = _FakeEl(away, attrs={"class": "ticket-match-teams--team away"})
        tip_el = _FakeEl(tip_text)
        return _FakeEl(
            f"{home} {away} {tip_text}",
            children={
                ".ticket-match-teams--team": [home_el, away_el],
                ".ticket-match-teams--team.away": [away_el],
                ".ticket-match-tip": [tip_el],
            },
        )

    def test_tip_parser_legacy_and_multiline_non_1x2(self) -> None:
        self.assertEqual(
            _parse_monaco_tip_detail("Výsledok zápasu • 1 8.70"),
            ("Výsledok zápasu", "1", None, Decimal("8.70")),
        )
        self.assertEqual(
            _parse_monaco_tip_parts("Výsledok zápasu • 1 8.70"),
            ("Výsledok zápasu", "1", Decimal("8.70")),
        )
        self.assertEqual(
            _parse_monaco_tip_detail("Počet gólov hostí v zápase\n•\nMenej\n0.5\n  6.88  "),
            ("Počet gólov hostí v zápase", "Menej", Decimal("0.5"), Decimal("6.88")),
        )
        self.assertEqual(
            _parse_monaco_tip_detail("Počet gólov hostí v zápase\n•\nViac\n0.5\n  1.87  "),
            ("Počet gólov hostí v zápase", "Viac", Decimal("0.5"), Decimal("1.87")),
        )
        self.assertEqual(
            _parse_monaco_tip_detail("Handicap\n•\n1\n-1.5\n  2.10  "),
            ("Handicap", "1", Decimal("-1.5"), Decimal("2.10")),
        )
        self.assertEqual(
            _parse_monaco_tip_detail("Handicap\n•\n2\n+1.5\n  1.72  "),
            ("Handicap", "2", Decimal("1.5"), Decimal("1.72")),
        )
        self.assertEqual(
            _parse_monaco_tip_detail("Výsledok zápasu • Schalke 04 2.30"),
            ("Výsledok zápasu", "Schalke 04", None, Decimal("2.30")),
        )

    def test_matchcode_query_param_exact_matching(self) -> None:
        self.assertTrue(_oopif_has_match_code(self.OOPIF_DETAIL, self.FIXTURE))
        self.assertFalse(_oopif_has_match_code(self.OOPIF_DETAIL + "0", self.FIXTURE))
        self.assertFalse(_oopif_has_match_code("https://evil.invalid/x?matchCode=" + self.FIXTURE, self.FIXTURE))

    def test_away_total_expand_collapsed_exact_line_slip_verify_and_clear(self) -> None:
        btn_under_05 = _odd_btn("Menej", "6.88")
        btn_over_05 = _odd_btn("Viac", "1.87")
        btn_under_15 = _odd_btn("Menej", "2.40")
        btn_over_15 = _odd_btn("Viac", "1.50")
        away_group = _ExpandableGroupEl(
            "Počet gólov hostí v zápase\xa0",
            [
                _line_row("0.5", [btn_under_05, btn_over_05]),
                _line_row("1.5", [btn_under_15, btn_over_15]),
            ],
            expanded=False,
        )
        # Distractor 1st-half away total group must NOT match full match.
        h1_away_group = _ExpandableGroupEl(
            "1. polčas - počet gólov hostí",
            [_line_row("0.5", [_odd_btn("Menej", "2.10"), _odd_btn("Viac", "1.65")])],
            expanded=True,
        )
        _client, top, oopif, ad, cnt_el, emp_el = self._make_detail_harness(
            groups=[h1_away_group, away_group],
            header_text="Safa - Qarabag",
        )
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            sel, cands = ad._find_selection_candidates(
                market="Away total",
                selection="Hosť dá viac gólov ako ponuknutý limit",
                market_id="621:total=0.5",
                selection_id="358",
                event_name="Safa - Qarabag",
            )
            self.assertEqual(sel, _MONACOBET_DETAIL_BTN_SELECTOR)
            self.assertEqual(cands, [btn_over_05])
            # Navigated OOPIF directly; top frame NEVER navigated!
            self.assertEqual(oopif.goto_calls, [self.OOPIF_DETAIL])
            self.assertEqual(top.goto_calls, [])
            self.assertEqual(top.url, self.PORTAL)
            # Collapsed group clicked exactly ONCE.
            self.assertEqual(away_group.header_clicks, 1)

            # Second lookup on same matchCode skips navigation!
            oopif.goto_calls.clear()
            cnt_el._text = "0"
            emp_el._visible = True
            _, cands2 = ad._find_selection_candidates(
                market="away_totals_0.5",
                selection="Hosť dá menej gólov ako ponuknutý limit",
                market_id="621:total=0.5",
                selection_id="357",
                event_name="Safa - Qarabag",
            )
            self.assertEqual(oopif.goto_calls, [])
            self.assertEqual(cands2, [btn_under_05])

            # Verify live multi-line betslip format for Menej 0.5 (6.88).
            cnt_el._text = "1"
            emp_el._visible = False
            leg_ok = self._make_slip_leg(
                "Safa",
                "Qarabag",
                "Počet gólov hostí v zápase\n•\nMenej\n0.5\n  6.88  ",
            )
            info = ad._read_betslip_leg_info(leg_ok)
            self.assertFalse(info["suspended"])
            self.assertEqual(info["live_odds"], Decimal("6.88"))
            self.assertEqual(info["selection_id"], "357")
            self.assertTrue(ad._verify_betslip_leg_matches(info, selection="Hosť dá menej gólov ako ponuknutý limit", selection_id="357"))
            self.assertTrue(ad._leg_labels_match(info, market="away_totals_0.5", selection="Hosť dá menej gólov ako ponuknutý limit", event_name="Safa - Qarabag"))

            # Reject wrong line on slip (1.5 vs 0.5)!
            leg_wrong_line = self._make_slip_leg(
                "Safa",
                "Qarabag",
                "Počet gólov hostí v zápase\n•\nMenej\n1.5\n  2.40  ",
            )
            self.assertTrue(ad._read_betslip_leg_info(leg_wrong_line)["suspended"])

            # Reject 1st-half label on slip for full-match target!
            leg_wrong_period = self._make_slip_leg(
                "Safa",
                "Qarabag",
                "1. polčas - počet gólov hostí\n•\nMenej\n0.5\n  2.10  ",
            )
            self.assertTrue(ad._read_betslip_leg_info(leg_wrong_period)["suspended"])

            # Reject wrong outcome on slip (Viac vs Menej)!
            leg_wrong_tip = self._make_slip_leg(
                "Safa",
                "Qarabag",
                "Počet gólov hostí v zápase\n•\nViac\n0.5\n  1.87  ",
            )
            self.assertTrue(ad._read_betslip_leg_info(leg_wrong_tip)["suspended"])

            # Reject reversed teams on slip!
            leg_reversed = self._make_slip_leg(
                "Qarabag",
                "Safa",
                "Počet gólov hostí v zápase\n•\nMenej\n0.5\n  6.88  ",
            )
            self.assertTrue(ad._read_betslip_leg_info(leg_reversed)["suspended"])

            # clear_betslip closes leg and confirms empty.
            closed = []
            close_btn = _FakeEl("", attrs={"class": "ticket-match-close-btn"})

            def _do_close() -> None:
                closed.append(True)
                cnt_el._text = "0"
                emp_el._visible = True
                oopif.elements["ds-ticket-match .ticket-match--wrapper"] = []

            close_btn.click = _do_close
            oopif.elements["ds-ticket-match .ticket-match--wrapper"] = [leg_ok]
            oopif.elements["ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn"] = [close_btn]
            self.assertTrue(ad.clear_betslip())
            self.assertEqual(closed, [True])

            # Reject missing line in detail DOM (only 1.5 exists, requested 0.5).
            cnt_el._text = "0"
            emp_el._visible = True
            away_group._all_rows = [_line_row("1.5", [btn_under_15, btn_over_15])]
            away_group._children[".odds-row"] = away_group._all_rows
            _, cands_missing = ad._find_selection_candidates(
                market="Away total",
                selection="Viac",
                market_id="621:total=0.5",
                selection_id="358",
                event_name="Safa - Qarabag",
            )
            self.assertEqual(cands_missing, [])

    def test_totals_handicap_sign_h2h_and_1x2_markets(self) -> None:
        btn_t_u = _odd_btn("Menej", "1.95")
        btn_t_o = _odd_btn("Viac", "1.85")
        total_group = _ExpandableGroupEl(
            "Počet gólov v zápase",
            [_line_row("2.5", [btn_t_u, btn_t_o]), _line_row("3.5", [_odd_btn("Menej", "1.30"), _odd_btn("Viac", "3.20")])],
            expanded=True,
        )
        btn_hcp_neg_1 = _odd_btn("1", "2.15")
        btn_hcp_neg_2 = _odd_btn("2", "1.68")
        btn_hcp_pos_1 = _odd_btn("1", "1.20")
        btn_hcp_pos_2 = _odd_btn("2", "4.10")
        hcp_group = _ExpandableGroupEl(
            "Handicap",
            [
                _line_row("-1.5", [btn_hcp_neg_1, btn_hcp_neg_2]),
                _line_row("+1.5", [btn_hcp_pos_1, btn_hcp_pos_2]),
            ],
            expanded=True,
        )
        btn_w1 = _odd_btn("1", "1.55")
        btn_w2 = _odd_btn("2", "2.35")
        winner_group = _ExpandableGroupEl(
            "Víťaz zápasu",
            [_line_row(None, [btn_w1, btn_w2])],
            expanded=True,
        )
        btn_btts_yes = _odd_btn("Áno", "1.90")
        btn_btts_no = _odd_btn("Nie", "1.82")
        btts_group = _ExpandableGroupEl(
            "Oba tímy dajú gól",
            [_line_row(None, [btn_btts_yes, btn_btts_no])],
            expanded=True,
        )
        btn_dc_1x = _odd_btn("1X", "1.25")
        dc_group = _ExpandableGroupEl(
            "Dvojitá šanca",
            [_line_row(None, [btn_dc_1x, _odd_btn("12", "1.18"), _odd_btn("X2", "2.40")])],
            expanded=True,
        )
        btn_dnb_1 = _odd_btn("1", "1.32")
        dnb_group = _ExpandableGroupEl(
            "Stávka bez remízy",
            [_line_row(None, [btn_dnb_1, _odd_btn("2", "3.10")])],
            expanded=True,
        )
        _client, _top, oopif, ad, cnt_el, emp_el = self._make_detail_harness(
            groups=[total_group, hcp_group, winner_group, btts_group, dc_group, dnb_group],
            oopif_url=self.OOPIF_DETAIL,
        )
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            # Totals 610:total=2.5 (canonical suffix form)
            _, c = ad._find_selection_candidates(
                market="totals_2.5", selection="Viac", market_id="610:total=2.5", selection_id="227", event_name="Safa - Qarabag"
            )
            self.assertEqual(c, [btn_t_o])

            # Handicap 604:hcp=-1.5 matches -1.5 row (NOT +1.5!)
            _, c = ad._find_selection_candidates(
                market="ah_-1.5", selection="1", market_id="604:hcp=-1.5", selection_id="53877", event_name="Safa - Qarabag"
            )
            self.assertEqual(c, [btn_hcp_neg_1])
            cnt_el._text = "1"
            emp_el._visible = False
            self.assertFalse(ad._read_betslip_leg_info(self._make_slip_leg("Safa", "Qarabag", "Handicap\n•\n1\n-1.5\n  2.15  "))["suspended"])
            self.assertTrue(ad._read_betslip_leg_info(self._make_slip_leg("Safa", "Qarabag", "Handicap\n•\n1\n+1.5\n  1.20  "))["suspended"])
            cnt_el._text = "0"
            emp_el._visible = True

            # Handicap 604:hcp=+1.5 matches +1.5 row (NOT -1.5!)
            _, c = ad._find_selection_candidates(
                market="Handicap", selection="2", market_id="604:hcp=+1.5", selection_id="53878", event_name="Safa - Qarabag"
            )
            self.assertEqual(c, [btn_hcp_pos_2])

            # 2-way H2H winner (rejects draw X!)
            _, c = ad._find_selection_candidates(
                market="h2h", selection="2", market_id="1213:NULL", selection_id="3", event_name="Safa - Qarabag"
            )
            self.assertEqual(c, [btn_w2])
            _, c_draw = ad._find_selection_candidates(
                market="h2h", selection="X", market_id="1213:NULL", selection_id="2", event_name="Safa - Qarabag"
            )
            self.assertEqual(c_draw, [])

            # DNB, DC, BTTS
            self.assertEqual(
                ad._find_selection_candidates(market="Draw no bet", selection="1", market_id="587:NULL", selection_id="264", event_name="Safa - Qarabag")[1],
                [btn_dnb_1],
            )
            self.assertEqual(
                ad._find_selection_candidates(market="Double chance", selection="1X", market_id="581:NULL", selection_id="7", event_name="Safa - Qarabag")[1],
                [btn_dc_1x],
            )
            self.assertEqual(
                ad._find_selection_candidates(market="Both teams to score", selection="Áno", market_id="636:NULL", selection_id="272", event_name="Safa - Qarabag")[1],
                [btn_btts_yes],
            )

    def test_1x2_highlights_fallback_only_when_detail_not_mounted(self) -> None:
        b0 = _FakeEl("1.43", children={"span.odd-btn--odd": [_FakeEl("1.43")]})
        b1 = _FakeEl("9.59", children={"span.odd-btn--odd": [_FakeEl("9.59")]})
        b2 = _FakeEl("3.63", children={"span.odd-btn--odd": [_FakeEl("3.63")]})
        odd_row = _FakeEl(
            "",
            children={
                ".odd-col.oddColCount3": [
                    _FakeEl("", children={"ds-odd button.odd-btn": [b0]}),
                    _FakeEl("", children={"ds-odd button.odd-btn": [b1]}),
                    _FakeEl("", children={"ds-odd button.odd-btn": [b2]}),
                ]
            },
        )
        match_row = _FakeEl(
            "",
            children={
                ".es-match-top--teams.home": [_FakeEl("Kiel")],
                ".es-match-top--teams.away": [_FakeEl("Melsungen")],
                ".odds-row": [odd_row],
            },
        )
        _, _, oopif, ad, _, _ = self._make_detail_harness(groups=[], header_text="", fixture="non-numeric")
        oopif.elements["ds-es-match-desk .es-match-desk--wrapper"] = [match_row]
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            sel, cands = ad._find_selection_candidates(
                market="1x2", selection="1", market_id="552:NULL", selection_id="1", event_name="Kiel - Melsungen"
            )
            self.assertEqual(sel, _MONACOBET_HIGHLIGHTS_BTN_SELECTOR)
            self.assertEqual(cands, [b0])
            # Non-1X2 market MUST NOT fall back to highlights!
            _, c_ou = ad._find_selection_candidates(
                market="totals_2.5", selection="Viac", market_id="610:total=2.5", selection_id="227", event_name="Kiel - Melsungen"
            )
            self.assertEqual(c_ou, [])

    def test_fail_closed_ambiguity_unsafe_header_conflicts_and_compact_dom(self) -> None:
        # Ambiguous duplicate market groups -> []
        g1 = _ExpandableGroupEl("Počet gólov v zápase", [_line_row("2.5", [_odd_btn("Menej", "1.90"), _odd_btn("Viac", "1.90")])], expanded=True)
        g2 = _ExpandableGroupEl("Počet gólov v zápase", [_line_row("2.5", [_odd_btn("Menej", "1.95"), _odd_btn("Viac", "1.85")])], expanded=True)
        _, _, oopif_dup, ad_dup, _, _ = self._make_detail_harness(groups=[g1, g2], oopif_url=self.OOPIF_DETAIL)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_dup):
            self.assertEqual(
                ad_dup._find_selection_candidates(
                    market="Total", selection="Viac", market_id="610:total=2.5", selection_id="227", event_name="Safa - Qarabag"
                )[1],
                [],
            )

        # Unsafe collapsed header (submit label / data-unsafe-action) MUST NOT be clicked!
        unsafe_g = _ExpandableGroupEl(
            "Počet gólov hostí v zápase",
            [_line_row("0.5", [_odd_btn("Viac", "1.87")])],
            expanded=False,
            header_attrs={"data-unsafe-action": "true"},
        )
        submit_g = _ExpandableGroupEl(
            "Počet gólov v zápase",
            [_line_row("2.5", [_odd_btn("Viac", "1.87")])],
            expanded=False,
            header_text="Podať tiket",
        )
        _, _, oopif_u, ad_u, _, _ = self._make_detail_harness(groups=[unsafe_g, submit_g], oopif_url=self.OOPIF_DETAIL)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_u):
            self.assertEqual(
                ad_u._find_selection_candidates(
                    market="Away total", selection="Viac", market_id="621:total=0.5", selection_id="358", event_name="Safa - Qarabag"
                )[1],
                [],
            )
            self.assertEqual(unsafe_g.header_clicks, 0)
            self.assertEqual(
                ad_u._find_selection_candidates(
                    market="Total", selection="Viac", market_id="610:total=2.5", selection_id="227", event_name="Safa - Qarabag"
                )[1],
                [],
            )
            self.assertEqual(submit_g.header_clicks, 0)

        # Unsafe button rejected, 1st-half vs full-match conflict rejected, selection/id conflict rejected
        bad_btn = _odd_btn("Viac", "1.87", attrs={"data-dualsoft-role": "betslip-submit"})
        g_bad_btn = _ExpandableGroupEl("Počet gólov hostí v zápase", [_line_row("0.5", [bad_btn])], expanded=True)
        _, _, oopif_b, ad_b, _, _ = self._make_detail_harness(groups=[g_bad_btn], oopif_url=self.OOPIF_DETAIL)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif_b):
            self.assertEqual(
                ad_b._find_selection_candidates(
                    market="Away total", selection="Viac", market_id="621:total=0.5", selection_id="358", event_name="Safa - Qarabag"
                )[1],
                [],
            )
            # 1st half label vs full-match betCode 621 -> None
            self.assertIsNone(_resolve_monaco_market_spec("1st half - Away total", "621:total=0.5"))
            # Home total vs Away total betCode 621 -> None
            self.assertIsNone(_resolve_monaco_market_spec("Home total", "621:total=0.5"))
            # Conflicting line in market suffix vs market_id -> None
            self.assertIsNone(_resolve_monaco_market_spec("away_totals_1.5", "621:total=0.5"))
            # Conflicting selection text vs selection_id (Menej vs 358=Viac)
            g_ok = _ExpandableGroupEl("Počet gólov hostí v zápase", [_line_row("0.5", [_odd_btn("Viac", "1.87"), _odd_btn("Menej", "1.95")])], expanded=True)
            oopif_b.elements["ds-match-special ds-bet-group"] = [g_ok]
            self.assertEqual(
                ad_b._find_selection_candidates(
                    market="Away total", selection="Menej", market_id="621:total=0.5", selection_id="358", event_name="Safa - Qarabag"
                )[1],
                [],
            )

            # _capture_dom_html never dumps full OOPIF (outer_html(None))!
            calls: list[str | None] = []

            def _oopif_outer(sel=None):
                calls.append(sel)
                if sel == "ds-match-special-header":
                    return "<ds-match-special-header>Safa - Qarabag</ds-match-special-header>"
                if sel == "ds-ticket .ticket-wrapper":
                    return "<div class='ticket-wrapper'>0</div>"
                return ""

            oopif_b.outer_html = _oopif_outer
            compact = ad_b._capture_dom_html(("nonexistent-selector",))
            self.assertIsNotNone(compact)
            self.assertIn("Safa - Qarabag", compact)
            self.assertIn("ticket-wrapper", compact)
            self.assertNotIn(None, calls)

        # Safety guards: submit/cancel forbidden, allow_balance_below_stake=False
        with self.assertRaises(LiveExecutionForbiddenError):
            ad_b.submit_leg(object(), dry_run=True)
        with self.assertRaises(LiveExecutionForbiddenError):
            ad_b.cancel_leg_online("T-1", dry_run=True)

    def test_display_contents_special_value_column_selects_exact_line_and_clears(self) -> None:
        btn_under_05 = _odd_btn("Menej", "1.84")
        btn_over_05 = _odd_btn("Viac", "1.87")
        btn_under_15 = _odd_btn("Menej", "1.13")
        btn_over_15 = _odd_btn("Viac", "5.11")
        away_group = _ExpandableGroupEl(
            "Počet gólov hostí v zápase",
            [
                _display_contents_line_row("0.5", [btn_under_05, btn_over_05]),
                _display_contents_line_row("1.5", [btn_under_15, btn_over_15]),
            ],
            expanded=False,
        )
        # Ensure rows are hidden while collapsed, then their row becomes visible on click
        # while the <ds-special-value-column> host remains visible=False (display: contents).
        fixture = "513835507"
        detail_url = f"https://ibet-monaco.dualsoft.bet/sport-betting/highlights?specialWord=special&matchCode={fixture}"
        _client, _top, oopif, ad, cnt_el, emp_el = self._make_detail_harness(
            groups=[away_group],
            header_text="Lusail - Al Gharafa",
            oopif_url=detail_url,
            fixture=fixture,
        )
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            sel, cands = ad._find_selection_candidates(
                market="Away total",
                selection="Hosť dá viac gólov ako ponuknutý limit",
                market_id="621:total=0.5",
                selection_id="358",
                event_name="Lusail - Al Gharafa",
            )
            self.assertEqual(sel, _MONACOBET_DETAIL_BTN_SELECTOR)
            self.assertEqual(cands, [btn_over_05])
            self.assertEqual(away_group.header_clicks, 1)

            # Verify betslip matching for Viac 0.5 @ 1.87 and clean clear.
            cnt_el._text = "1"
            emp_el._visible = False
            leg_ok = self._make_slip_leg(
                "Lusail",
                "Al Gharafa",
                "Počet gólov hostí v zápase\n•\nViac\n0.5\n  1.87  ",
            )
            info = ad._read_betslip_leg_info(leg_ok)
            self.assertFalse(info["suspended"])
            self.assertEqual(info["live_odds"], Decimal("1.87"))
            self.assertEqual(info["selection_id"], "358")
            self.assertTrue(
                ad._verify_betslip_leg_matches(
                    info,
                    selection="Hosť dá viac gólov ako ponuknutý limit",
                    selection_id="358",
                )
            )
            closed = []
            close_btn = _FakeEl("", attrs={"class": "ticket-match-close-btn"})

            def _do_close() -> None:
                closed.append(True)
                cnt_el._text = "0"
                emp_el._visible = True
                oopif.elements["ds-ticket-match .ticket-match--wrapper"] = []

            close_btn.click = _do_close
            oopif.elements["ds-ticket-match .ticket-match--wrapper"] = [leg_ok]
            oopif.elements["ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn"] = [close_btn]
            self.assertTrue(ad.clear_betslip())
            self.assertEqual(closed, [True])

    def test_display_contents_special_value_column_excluded_for_non_line_market(self) -> None:
        line_btn_1 = _odd_btn("1", "1.45")
        line_btn_2 = _odd_btn("2", "2.60")
        # Non-line market (h2h / winner): a row with a display: contents <ds-special-value-column>
        # host (visible=False) whose inner .special-odd-btn is visible MUST be excluded!
        mixed_group = _ExpandableGroupEl(
            "Víťaz zápasu",
            [_display_contents_line_row("0.5", [line_btn_1, line_btn_2])],
            expanded=True,
        )
        _client, _top, oopif, ad, _cnt_el, _emp_el = self._make_detail_harness(
            groups=[mixed_group],
            oopif_url=self.OOPIF_DETAIL,
        )
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            sel, cands = ad._find_selection_candidates(
                market="h2h",
                selection="1",
                market_id="1213:NULL",
                selection_id="1",
                event_name="Safa - Qarabag",
            )
            self.assertEqual(sel, _MONACOBET_DETAIL_BTN_SELECTOR)
            self.assertEqual(cands, [])


if __name__ == "__main__":
    unittest.main()
