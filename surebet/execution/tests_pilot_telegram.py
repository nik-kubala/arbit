"""Offline test suite for `surebet.execution.pilot_telegram.PilotTelegramNotifier`.

100% mocked transport (`opener`, `sender`, `transport`), ZERO real network calls,
ZERO access to `/etc/surebet-server/inspector-telegram.env`.
"""
from __future__ import annotations

import json
import logging
import os
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ..inspector.telegram_alerts import BETTRACKER_URL, TelegramAlerter
from .pilot_telegram import (
    UNVERIFIED_OVERRIDE_WARNING_SK,
    PilotTelegramNotifier,
    format_eur_exact,
    format_odds_display,
    sanitize_telegram_text,
)

FAKE_TOKEN = "123456789:" + ("a" * 35)
FAKE_CHAT = "424242"
TZ = ZoneInfo("Europe/Bratislava")
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=TZ).timestamp()


class _FakeHTTPResp:
    def __init__(self, ok: bool = True) -> None:
        self._payload = json.dumps({"ok": ok, "result": {"message_id": 101}}).encode("utf-8")

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


class _FakeOpener:
    def __init__(self, *, ok: bool = True, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.ok = ok
        self.fail = fail

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        if self.fail:
            raise RuntimeError(f"mock transport failure {FAKE_TOKEN} cookie=secret123")
        return _FakeHTTPResp(ok=self.ok)


class PilotTelegramNotifierTests(unittest.TestCase):
    def test_exact_formatting_helpers(self) -> None:
        self.assertEqual(format_eur_exact(700), "7 €")
        self.assertEqual(format_eur_exact(413), "4.13 €")
        self.assertEqual(format_eur_exact(45, signed=True), "+0.45 €")
        self.assertEqual(format_eur_exact(-120, signed=True), "-1.20 €")
        self.assertEqual(format_eur_exact(0, signed=True), "+0.00 €")
        self.assertEqual(format_odds_display(Decimal("2.2")), "2.20")
        self.assertEqual(format_odds_display(Decimal("2")), "2.00")
        self.assertEqual(format_odds_display(Decimal("2.125")), "2.125")
        with self.assertRaises(TypeError):
            format_eur_exact(7.0)  # type: ignore[arg-type]

    def test_alert1_leg1_placed_with_and_without_unverified_override(self) -> None:
        sent: list[str] = []
        notifier = PilotTelegramNotifier(transport=lambda txt: (sent.append(txt), True)[1], clock=lambda: NOW)

        # Case 1: unverified_pilot_override=True -> MUST include exact Slovak warning
        r1 = notifier.notify_leg1_placed(
            match="Slovan Bratislava – Spartak Trnava",
            market="Počet gólov 2.5",
            selection="Viac ako 2.5",
            odds=Decimal("2.20"),
            stake_eur=7,
            ticket_id="FT-2026-0001",
            unverified_pilot_override=True,
            audit_attempt_id="20261216-120000_abcd1234",
        )
        self.assertTrue(r1.ok)
        self.assertEqual(r1.alert_type, "leg1_placed")
        self.assertEqual(len(sent), 1)
        msg1 = sent[0]
        for must in (
            "Slovan Bratislava – Spartak Trnava",
            "Počet gólov 2.5",
            "Viac ako 2.5",
            "2.20",
            "7 €",
            "FT-2026-0001",
            UNVERIFIED_OVERRIDE_WARNING_SK,
            "20261216-120000_abcd1234",
            BETTRACKER_URL,
        ):
            self.assertIn(must, msg1)

        # Case 2: unverified_pilot_override=False + capped fractional cents (413c = 4.13 €)
        r2 = notifier.notify_leg1_placed(
            match="Alcaraz – Sinner",
            market="Víťaz zápasu",
            selection="Alcaraz",
            odds=Decimal("2.15"),
            stake_cents=413,
            ticket_id="FT-CAP-413",
            unverified_pilot_override=False,
            capped=True,
        )
        self.assertTrue(r2.ok)
        msg2 = sent[1]
        self.assertIn("4.13 €", msg2)
        self.assertIn("krátený vklad", msg2)
        self.assertIn("FT-CAP-413", msg2)
        self.assertNotIn(UNVERIFIED_OVERRIDE_WARNING_SK, msg2)

    def test_alert2_leg2_complete(self) -> None:
        sent: list[str] = []
        notifier = PilotTelegramNotifier(transport=lambda txt: (sent.append(txt), True)[1], clock=lambda: NOW)
        res = notifier.notify_leg2_complete(
            match="Slovan Bratislava – Spartak Trnava",
            leg1_ticket_id="FT-2026-0001",
            leg2_ticket_id="NK-2026-0001",
            leg1_stake_eur=7,
            leg2_stake_eur=8,
            leg1_odds=Decimal("2.20"),
            leg2_odds=Decimal("1.98"),
            guaranteed_net_profit_cents=40,
            daily_count=2,
            daily_limit=3,
            roi_pct_str="2.66",
            audit_attempt_id="20261216-120000_abcd1234",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.alert_type, "leg2_complete")
        msg = sent[0]
        for must in (
            "FT-2026-0001",
            "NK-2026-0001",
            "7 €",
            "8 €",
            "+0.40 €",
            "+2.66 %",
            "2 / 3",
            "20261216-120000_abcd1234",
        ):
            self.assertIn(must, msg)

    def test_storno_starting_confirmed_and_failed_alerts(self) -> None:
        sent: list[str] = []
        notifier = PilotTelegramNotifier(transport=lambda txt: (sent.append(txt), True)[1], clock=lambda: NOW)

        # Storno starting
        r_start = notifier.notify_storno_starting(
            match="Slovan – Trnava",
            leg1_ticket_id="FT-ST-1",
            reason="Niké 2. noha zamietnutá (zmena kurzu)",
            audit_attempt_id="att-st-1",
        )
        self.assertTrue(r_start.ok)
        self.assertIn("Spúšťam online storno 1. nohy Fortuna...", sent[0])
        self.assertIn("FT-ST-1", sent[0])

        # Storno confirmed (fractional cents supported too!)
        r_ok = notifier.notify_storno_confirmed(
            match="Slovan – Trnava",
            leg1_ticket_id="FT-ST-1",
            refunded_cents=413,
            cancellation_ref="FT-CANCEL-1",
            ledger_refund_ref="FT-CREDIT-1",
            audit_attempt_id="att-st-1",
        )
        self.assertTrue(r_ok.ok)
        self.assertIn("✅ <b>Storno 1. nohy potvrdené</b>", sent[1])
        self.assertIn("FT-ST-1", sent[1])
        self.assertIn("4.13 €", sent[1])
        self.assertIn("FT-CANCEL-1", sent[1])
        self.assertIn("FT-CREDIT-1", sent[1])

        # Storno failed / UNCERTAIN urgent STOP alert
        r_fail = notifier.notify_storno_failed(
            match="Slovan – Trnava",
            leg1_ticket_id="FT-ST-FAIL-99",
            remaining_storno_minutes=Decimal("7.5"),
            audit_attempt_id="20261216-121500_fail99",
            reason="Chýba ledger credit proof (balance delta nestačí)",
            status="UNCERTAIN",
            stake_eur=7,
        )
        self.assertTrue(r_fail.ok)
        self.assertEqual(r_fail.alert_type, "storno_failed")
        msg_fail = sent[2]
        for must in (
            "🚨 <b>STOP — storno 1. nohy ZLYHALO, nutný okamžitý ručný zásah!</b>",
            "FT-ST-FAIL-99",
            "7.5 min",
            "20261216-121500_fail99",
            "UNCERTAIN",
            "7 €",
        ):
            self.assertIn(must, msg_fail)

    def test_anomaly_stop_alerts_all_classes(self) -> None:
        sent: list[str] = []
        notifier = PilotTelegramNotifier(transport=lambda txt: (sent.append(txt), True)[1], clock=lambda: NOW)
        cases = [
            ("LOGGED_OUT", "FortunaSK", None, "Neočakávané odhlásenie"),
            ("CHALLENGE_2FA_CAPTCHA", "NikeSK", None, "2FA / CAPTCHA"),
            ("LEG1_SUBMIT_UNCERTAIN", "FortunaSK", "FT-UNK-1", "UNCERTAIN"),
            ("UNHANDLED_EXCEPTION", "NikeSK", "FT-OK-1", "interná výnimka"),
            ("OPERATOR_EMERGENCY_STOP", None, None, "Emergency STOP"),
        ]
        for code, bk, tid, expected_phrase in cases:
            res = notifier.notify_anomaly_stop(
                code,
                f"detail for {code}",
                bookmaker=bk,
                ticket_id=tid,
                audit_attempt_id=f"att-{code.lower()}",
                remaining_storno_minutes=8.0 if tid else None,
            )
            self.assertTrue(res.ok)
            self.assertIn("🚨 <b>STOP", res.text)
            self.assertIn(expected_phrase, res.text)
            self.assertIn(code, res.text)
            self.assertIn(f"att-{code.lower()}", res.text)
            if tid:
                self.assertIn(tid, res.text)
                self.assertIn("8.0 min", res.text)

    def test_from_env_mocked_opener_and_disabled_noop_zero_network(self) -> None:
        # Missing env -> disabled no-op, 0 HTTP calls
        opener = _FakeOpener()
        with patch.dict(os.environ, {}, clear=True):
            n_off = PilotTelegramNotifier.from_env(opener=opener, clock=lambda: NOW)
            self.assertFalse(n_off.enabled)
            res = n_off.notify_storno_starting("A – B", "FT-1", "test")
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "disabled")
        self.assertEqual(opener.calls, [])

        # Env configured -> sends via mocked opener (0 real network), bypasses quiet hours!
        night_ts = datetime(2026, 12, 16, 3, 15, 0, tzinfo=TZ).timestamp()
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": FAKE_TOKEN, "TELEGRAM_CHAT_ID": FAKE_CHAT}):
            alerter = TelegramAlerter.from_env(
                opener=opener,
                clock=lambda: night_ts,
                background=False,
                config={"quiet_hours_enabled": True, "active_hours_start": "08:00", "active_hours_end": "22:00"},
                daily_limit_provider=lambda: {"status": "unlocked", "daily_limit_reached": True, "tickets_placed": 3, "daily_limit": 3},
            )
            n_on = PilotTelegramNotifier(sender=alerter, clock=lambda: night_ts)
            self.assertTrue(n_on.enabled)
            # Even at 03:15 Bratislava with daily_limit_reached=True, urgent pilot alerts MUST deliver!
            res1 = n_on.notify_storno_failed("A – B", "FT-NIGHT-1", 6.0, "att-night", "button missing")
            res2 = n_on.notify_storno_failed("A – B", "FT-NIGHT-1", 5.5, "att-night", "repeat check")
            self.assertTrue(res1.ok)
            self.assertTrue(res2.ok)
        self.assertEqual(len(opener.calls), 2)
        url, body = opener.calls[0]
        self.assertTrue(url.endswith("/sendMessage"))
        self.assertEqual(body["chat_id"], FAKE_CHAT)
        self.assertEqual(body["parse_mode"], "HTML")
        self.assertTrue(body["disable_web_page_preview"])
        self.assertNotIn(FAKE_TOKEN, body["text"])

    def test_html_escaping_secret_redaction_and_non_raising_transport_errors(self) -> None:
        sent: list[str] = []
        notifier = PilotTelegramNotifier(transport=lambda txt: (sent.append(txt), True)[1], clock=lambda: NOW)
        dirty_reason = (
            f"<script>alert(1)</script> Bearer supersecret12345 "
            f"cookie=JSESSIONID=abc token={FAKE_TOKEN} "
            f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage "
            f"{'a' * 64}"
        )
        res = notifier.notify_anomaly_stop("UNHANDLED_EXCEPTION", dirty_reason, audit_attempt_id="att-sec")
        self.assertTrue(res.ok)
        text = sent[0]
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertNotIn("supersecret12345", text)
        self.assertNotIn("JSESSIONID=abc", text)
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertNotIn("a" * 64, text)
        self.assertIn("[REDACTED]", text)
        self.assertEqual(sanitize_telegram_text("<b>&\"</b>"), "&lt;b&gt;&amp;&quot;&lt;/b&gt;")

        # Transport exception NEVER raises & NEVER leaks secret in logs
        records: list[str] = []

        class _CapHandler(logging.Handler):
            def emit(self, r):
                records.append(r.getMessage())

        logger = logging.getLogger("surebet.execution.pilot_telegram")
        handler = _CapHandler()
        logger.addHandler(handler)
        try:
            def _boom(_txt: str):
                raise RuntimeError(f"boom {FAKE_TOKEN} password=mysecret")

            failing = PilotTelegramNotifier(transport=_boom, clock=lambda: NOW)
            out = failing.notify_anomaly_stop("LOGGED_OUT", "session expired")
            self.assertFalse(out.ok)
            self.assertEqual(out.kind, "errors")
            stats = failing.stats_snapshot()
            self.assertEqual(stats["attempted"], 1)
            self.assertEqual(stats["errors"], 1)
            self.assertEqual(stats["by_type"]["anomaly_stop"], 1)
        finally:
            logger.removeHandler(handler)

        self.assertTrue(all(FAKE_TOKEN not in m and "mysecret" not in m for m in records), records)

    def test_edge_cases_validation_http_errors_and_clipping(self) -> None:
        # Both sender & transport rejected
        with self.assertRaises(ValueError):
            PilotTelegramNotifier(sender=object(), transport=lambda _t: True)

        # Mismatched stake_eur vs stake_cents rejected
        n = PilotTelegramNotifier(transport=lambda _t: True, clock=lambda: NOW)
        with self.assertRaises(ValueError):
            n.notify_leg1_placed("A – B", "1X2", "1", Decimal("2.10"), stake_eur=7, stake_cents=750, ticket_id="FT-1")

        # HTTP error response from mocked opener -> ok=False, kind='http_errors', never raises
        err_opener = _FakeOpener(ok=False)
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": FAKE_TOKEN, "TELEGRAM_CHAT_ID": FAKE_CHAT}):
            n_err = PilotTelegramNotifier.from_env(opener=err_opener, clock=lambda: NOW)
            res = n_err.notify_storno_failed("A – B", "FT-1", 0, "att-0", "window expired")
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "http_errors")
            self.assertIn("0.0 min", res.text)
            res_none = n_err.notify_storno_failed("A – B", "FT-1", None, "att-none", "unknown window")
            self.assertIn("neznámy", res_none.text)
            self.assertEqual(res_none["ok"], False)
            self.assertEqual(res_none.get("alert_type"), "storno_failed")
            self.assertEqual(n_err.stats_snapshot()["http_errors"], 2)

    def test_verifier_p1_p2_secret_redaction_html_truncation_and_formatting(self) -> None:
        """Regression tests for verifier #18 P1-4, P1-5, P2-2."""
        from html.parser import HTMLParser
        from .pilot_telegram import MAX_TELEGRAM_CHARS, _safe_truncate_html

        # P1-4: Every counterexample secret MUST be completely redacted
        bot_token_dash = "123456789:aaaaaaaaaaaaaaaaaaa-"
        payload = (
            "Proxy http://user:TopSecretPass99@10.20.30.40:8080 "
            "socks5://user:MySocksPass123@1.2.3.4:1080 "
            "Authorization: Basic dXNlcjpzZWNyZXRwYXNz "
            "Proxy-Authorization: Basic cHJveHl1c2VyOnByb3h5cGFzcw== "
            "X-API-Key: supersecretapikey99 "
            f"bot={bot_token_dash} "
            "Cookie: sid=abc; auth=mySecretCookieVal"
        )
        sanitized = sanitize_telegram_text(payload, max_len=500)
        for secret in (
            "TopSecretPass99",
            "MySocksPass123",
            "dXNlcjpzZWNyZXRwYXNz",
            "cHJveHl1c2VyOnByb3h5cGFzcw",
            "supersecretapikey99",
            bot_token_dash,
            "aaaaaaaaaaaaaaaaaaa-",
            "mySecretCookieVal",
        ):
            self.assertNotIn(secret, sanitized, f"Leaked {secret!r} in {sanitized!r}")

        # P1-5: Quote-heavy max-len fields + _safe_truncate_html must NEVER split tags/entities or leave unclosed tags
        class _TagChecker(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=False)
                self.stack: list[str] = []

            def handle_starttag(self, tag, attrs):
                self.stack.append(tag)

            def handle_endtag(self, tag):
                assert self.stack and self.stack[-1] == tag, (self.stack, tag)
                self.stack.pop()

        sent: list[str] = []
        n = PilotTelegramNotifier(transport=lambda t: (sent.append(t), True)[1], clock=lambda: NOW)
        quotes = '"' * 500
        res = n.notify_leg1_placed(
            match=quotes,
            market=quotes,
            selection=quotes,
            odds=Decimal("2.20"),
            stake_eur=7,
            ticket_id=quotes,
            unverified_pilot_override=True,
            audit_attempt_id=quotes,
        )
        self.assertTrue(res.ok)
        self.assertLessEqual(len(res.text), MAX_TELEGRAM_CHARS)
        chk = _TagChecker()
        chk.feed(res.text)
        self.assertEqual(chk.stack, [])

        # Direct stress test on _safe_truncate_html cutting inside <code> and &quot;
        huge_html = "<b>Header</b>\n<code>" + ("&quot;abc&amp;" * 400) + "</code>\n<a href=\"http://127.0.0.1\">Link</a>"
        trunc = _safe_truncate_html(huge_html, 120)
        self.assertLessEqual(len(trunc), 120)
        self.assertTrue(trunc.endswith("…</code>"))
        self.assertNotRegex(trunc, r"&[A-Za-z0-9#]*…")
        chk2 = _TagChecker()
        chk2.feed(trunc)
        self.assertEqual(chk2.stack, [])

        # P2-2a: Huge exponent odds must NOT allocate 50,000 chars
        self.assertEqual(format_odds_display("1e50000"), "?")
        self.assertEqual(format_odds_display("1e-50"), "?")
        self.assertEqual(format_odds_display("-2.5"), "?")

        # P2-2b: roi_pct_str normalization (+2.66%, 2.66, -0.50%)
        sent.clear()
        n.notify_leg2_complete("A – B", "FT-1", "NK-1", 40, 1, 3, roi_pct_str="+2.66%")
        self.assertIn("(+2.66 %)", sent[-1])
        self.assertNotIn("++", sent[-1])
        self.assertNotIn("% %", sent[-1])

        n.notify_leg2_complete("A – B", "FT-1", "NK-1", -10, 1, 3, roi_pct_str="-0.50%")
        self.assertIn("(-0.50 %)", sent[-1])
        self.assertNotIn("+-", sent[-1])

        # Python 3.15 (str, Enum) values + vnc:// credential redaction
        from enum import Enum

        class _AnomEnum(str, Enum):
            LOGGED_OUT = "LOGGED_OUT"

        class _StornoEnum(str, Enum):
            UNCERTAIN = "UNCERTAIN"

        res_enum = n.notify_anomaly_stop(
            _AnomEnum.LOGGED_OUT,
            "vnc://admin:SecretVnc99@127.0.0.1:5999 expired",
            bookmaker="FortunaSK",
        )
        self.assertIn("Neočakávané odhlásenie", res_enum.text)
        self.assertIn("<code>LOGGED_OUT</code>", res_enum.text)
        self.assertNotIn("_AnomEnum", res_enum.text)
        self.assertNotIn("SecretVnc99", res_enum.text)

        res_st = n.notify_storno_failed("A – B", "FT-1", 5.0, "att-e", "err", status=_StornoEnum.UNCERTAIN)
        self.assertIn("<code>UNCERTAIN</code>", res_st.text)
        self.assertNotIn("_StornoEnum", res_st.text)

    def test_ag_review_p1_3_dual_ticket_stop_and_p1_4_jwt_html_input_redaction(self) -> None:
        """AG-REVIEW (#41) P1-3 (both Ticket IDs + bookmaker labels) & P1-4 (raw JWT + HTML data-test/data-atid inputs)."""
        sent: list[str] = []
        n = PilotTelegramNotifier(transport=lambda t: (sent.append(t), True)[1], clock=lambda: NOW)

        # P1-3a: LEG2_UNHEDGED_PARTIAL with BOTH FortunaSK and NikeSK Ticket IDs clearly labeled
        r_unh = n.notify_anomaly_stop(
            "LEG2_UNHEDGED_PARTIAL",
            "Niké skrátila vklad na 3 € — otvorená nezaistená pozícia",
            bookmaker="FortunaSK",
            ticket_id="FT-UNH-101",
            secondary_bookmaker="NikeSK",
            secondary_ticket_id="NK-UNH-202",
            match="Slovan – Trnava",
            audit_attempt_id="att-unh-1",
            remaining_storno_minutes=Decimal("8.5"),
        )
        self.assertTrue(r_unh.ok)
        for must in (
            "Fortuna × Niké",
            "Tiket ID (Fortuna):</b> <code>FT-UNH-101</code>",
            "Tiket ID (Niké):</b> <code>NK-UNH-202</code>",
            "8.5 min",
            "att-unh-1",
        ):
            self.assertIn(must, r_unh.text)

        # P1-3b: LEG2_UNCERTAIN with Fortuna Ticket ID known and NikeSK Ticket ID unknown
        r_unc = n.notify_anomaly_stop(
            "LEG2_SUBMIT_UNCERTAIN",
            "Timeout po kliknutí na Niké",
            bookmaker="FortunaSK",
            ticket_id="FT-UNC-303",
            secondary_bookmaker="NikeSK",
            secondary_ticket_id=None,
            audit_attempt_id="att-unc-2",
        )
        self.assertTrue(r_unc.ok)
        self.assertIn("Tiket ID (Fortuna):</b> <code>FT-UNC-303</code>", r_unc.text)
        self.assertIn("Tiket ID (Niké):</b> neznáme", r_unc.text)

        # P1-4: Raw JWT + HTML data-test / data-atid secret <input> values MUST be redacted
        fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwidXNlciI6ImFsaWNlIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        dirty = (
            f"Raw JWT {fake_jwt} "
            '<input data-test="password-input" value="MyTopSecret123"> '
            '<input data-atid="login-token" value="LoginTok999"> '
            "<input value='CsrfSecret777' data-testid='csrf-field'> "
            '<input type="password" value="Hunter2Pass">'
        )
        san = sanitize_telegram_text(dirty, max_len=600)
        for leaked in (fake_jwt, "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "MyTopSecret123", "LoginTok999", "CsrfSecret777", "Hunter2Pass"):
            self.assertNotIn(leaked, san, f"Leaked {leaked!r} in {san!r}")
        self.assertIn("[REDACTED]", san)

    def test_r21_4_diagnostic_identity_warning_in_leg1_and_leg2_alerts(self) -> None:
        from .pilot_telegram import DIAGNOSTIC_IDENTITY_WARNING_SK, UNVERIFIED_OVERRIDE_WARNING_SK

        sent: list[str] = []
        n = PilotTelegramNotifier(transport=lambda t: (sent.append(t) or True))

        # 1. Diagnostic identity ONLY (settlement verified) -> diagnostic warning only
        r1 = n.notify_leg1_placed(
            "GKS Katowice - Kedzierzyn Kozle",
            "h2h",
            "1",
            Decimal("2.40"),
            stake_cents=600,
            ticket_id="FT-DIAG-1",
            unverified_pilot_override=True,
            diagnostic_identity_override=True,
            unverified_override_reasons=("diagnostic_identity",),
            audit_attempt_id="att-diag-1",
        )
        self.assertTrue(r1.ok)
        self.assertIn(DIAGNOSTIC_IDENTITY_WARNING_SK, r1.text)
        self.assertNotIn(UNVERIFIED_OVERRIDE_WARNING_SK, r1.text)

        # 2. Both diagnostic identity AND unverified settlement -> BOTH warnings on Leg 1 and Leg 2
        r2 = n.notify_leg2_complete(
            "GKS Katowice - Kedzierzyn Kozle",
            "FT-DIAG-1",
            "NK-DIAG-2",
            26,
            1,
            3,
            leg1_stake_cents=600,
            leg2_stake_cents=800,
            leg1_odds=Decimal("2.40"),
            leg2_odds=Decimal("1.78"),
            unverified_pilot_override=True,
            diagnostic_identity_override=True,
            unverified_override_reasons=("diagnostic_identity", "settlement_unverified"),
            audit_attempt_id="att-diag-1",
        )
        self.assertTrue(r2.ok)
        self.assertIn(DIAGNOSTIC_IDENTITY_WARNING_SK, r2.text)
        self.assertIn(UNVERIFIED_OVERRIDE_WARNING_SK, r2.text)

    def test_waf_on_read_only_check_is_not_a_failed_login(self) -> None:
        notifier = PilotTelegramNotifier(transport=lambda _: True)
        alert = notifier.notify_session_vnc_required(
            "TipsportSK", "cloudflare_waf", auto_relogin_attempted=False, pilot_halted=False,
        )
        self.assertIn("Odhlásenie sa nepotvrdilo", alert.text)
        self.assertIn("Automatické prihlásenie sa neodoslalo", alert.text)
        self.assertNotIn("pokus zlyhal", alert.text)
        self.assertIn("Hotovo / Skontrolovať", alert.text)

    def test_r22_notify_session_vnc_required_formatting_and_redaction(self) -> None:
        sent: list[str] = []
        n = PilotTelegramNotifier(transport=lambda t: (sent.append(t) or True))

        r1 = n.notify_session_vnc_required(
            "NikeSK",
            "challenge_2fa",
            auto_relogin_attempted=True,
            pilot_halted=True,
            cooldown_minutes=20,
        )
        self.assertTrue(r1.ok)
        self.assertEqual(r1.alert_type, "session_vnc_required")
        self.assertIn("Niké", r1.text)
        self.assertIn("VNC", r1.text)
        self.assertIn("2FA", r1.text)
        self.assertIn("20 min", r1.text)
        self.assertIn("HALTED", r1.text)

        # Ensure secrets in custom reason text are always redacted
        r2 = n.notify_session_vnc_required(
            "FortunaSK",
            "login_failed password=TopSecret999 cookie=sid=abc123",
            auto_relogin_attempted=True,
            pilot_halted=False,
        )
        self.assertTrue(r2.ok)
        self.assertNotIn("TopSecret999", r2.text)
        self.assertNotIn("abc123", r2.text)
        self.assertIn("[REDACTED]", r2.text)


if __name__ == "__main__":
    unittest.main()
