"""Synthetic DOM → broker → session → BetTracker. Never include a value in diagnostics."""
import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from string import digits
from types import SimpleNamespace
from unittest.mock import patch

from ..bookmaker_registry import PROBE_URLS
from ..inspector.pilot_routes import normalize_check_session_payload
from ..inspector.redesign.bettracker_schema import migrate
from . import tests_r31_balance_sync as fx
from .adapters import fortuna, monacobet, nike, relogin, tipos, tipsport
from .adapters.base import BaseBrowserExecutionAdapter
from .adapters.tests_adapters import FakeDriver, FakeElement
from .pilot_contracts import PilotSessionStatus, _session_verdict
from .pilot_exec_bridge import _deserialize_session_health
from .pilot_ledger import PilotLedgerBridge
from .pilot_session_keeper import _parse_balance_minor
from .pilot_store import PilotStore
from .readers.models import parse_eur_cents


_NUMBER = f"{digits[1:3]},{digits[3:5]}"
_CENTS = int(digits[1:5])
_CASH = f"{_NUMBER} €"
_OTHER = f"EUR {digits[5:7]}"
_INVALID = {
    "blank": "", "bare": _NUMBER, "foreign": f"{_NUMBER} USD",
    "currency_pair": f"USD {_CASH}", "foreign_suffix": f"{_CASH} CZK",
    "mixed": f"{_CASH} + {_NUMBER} $", "two": f"{_CASH} {_OTHER}",
    "repeated": f"{_CASH} {_CASH}", "extra": f"{_NUMBER} {_CASH}",
    "unbound": f"TestUser {_CASH}", "bonus": f"Bonus {_CASH}",
    "deposit": f"VKLAD {_CASH}",
    "demo": f"Demo balance: {_CASH}", "deposit_label": f"Vklad Zostatok: {_CASH}",
    "unknown_qualifier": f"Other balance: {_CASH}", "gift": f"Gift balance: {_CASH}",
    "separated_bonus": f"Bonus · Zostatok: {_CASH}",
    "split_group": f"{digits[1]}\r\n{digits[2:5]} €",
    "double_space": f"{digits[1]}  {digits[2:5]} €",
    "bonus_label": f"Bonus Zostatok: {_CASH}", "freebet": f"{_CASH} Freebet",
    "points": f"{_CASH} b.", "cashback": f"Cashback: {_CASH}",
    "sign": f"− {_CASH}", "negative": f"-{_CASH}", "plus": f"+{_CASH}",
    "duplicate_unit": f"EUR {_CASH}", "wrong_precision": f"{_NUMBER}{digits[5]} €",
    "grouping": f"{digits[:2]} {_CASH}", "decimal": f"{_NUMBER}.{_CASH}",
    "exponent": f"{_NUMBER}e{_CASH}", "overflow": f"{digits * 5} EUR",
}


def _adapter(book, cells, *, fallback=False):
    if book == "FortunaSK":
        elements = {"div#user-box-view": [FakeElement()], **cells}
        cls = fortuna.FortunaSKAdapter
    elif book == "NikeSK":
        cls = nike.NikeSKAdapter
        elements = ({'[data-atid="header-user"]': [FakeElement()], **cells} if fallback else {
            nike.NIKE_HEADER_CONTAINER: [FakeElement(attrs={"data-logged-in": "true"}, children=cells)]
        })
    else:
        cls = tipsport.TipsportSKAdapter
        elements = {'header[data-logged-in="true"]': [FakeElement()], **cells}
    return cls(FakeDriver(url=PROBE_URLS[book], elements=elements))


class SessionBalanceTests(unittest.TestCase):
    def test_only_explicit_cash_survives_prepare_and_manual_account_sync(self):
        now = int(time.time())
        # Seed the empty schema on disk. All observations and journal writes stay in RAM.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "empty.db"
            migrate(None, path, now=int(now * 1e6))
            empty = sqlite3.connect(path)
            self.addCleanup(empty.close)
            for book in ("FortunaSK", "NikeSK"):
                selector = _adapter(book, {}).selectors.balance_display[0]
                for case, text in {**_INVALID, "conflict": _CASH, "cash": _CASH}.items():
                    with self.subTest(book=book, case=case):
                        cells = {selector: [FakeElement(text=text)]}
                        if case == "conflict":
                            cells[_adapter(book, {}).selectors.balance_display[-1]] = [FakeElement(text=_OTHER)]
                        ad = _adapter(book, cells)
                        health = ad.check_session_health(observed_at=now, record_audit=False)
                        raw = fx.BROKER._serialize_prepare_result(SimpleNamespace(session_health=health))["session_health"]
                        self.assertEqual(_session_verdict(raw)[0], PilotSessionStatus.LOGGED_IN)
                        self.assertTrue(raw["healthy"] and not raw["needs_attention"])
                        self.assertNotIn("balance_text", raw)
                        normalized = normalize_check_session_payload(book, raw, now_ts=now)
                        store = PilotStore(":memory:", env={}, clock=lambda: now)
                        db = sqlite3.connect(":memory:")
                        try:
                            self.assertFalse(store.get_config().live_enabled)
                            # A new partial observation must also clear any earlier usable cash.
                            store.update_session_state(book, dict(raw, checked_at=now - 1, balance_minor=_CENTS))
                            self.assertTrue(store.get_session(book).balance_minor == _CENTS)
                            store.update_session_state(book, normalized)
                            session = store.get_session(book)
                            self.assertTrue(session.logged_in and not session.needs_attention)
                            db.row_factory = sqlite3.Row
                            empty.backup(db)
                            bridge = PilotLedgerBridge(SimpleNamespace(
                                locked=lambda **kw: nullcontext(db), apply=self.fail, now=lambda: int(now * 1e6),
                            ))
                            if case == "cash":
                                bridge.sync_live_account(session)
                            else:
                                with self.assertRaisesRegex(ValueError, "invalid_session"):
                                    bridge.sync_live_account(session)
                            active = db.execute("SELECT 1 FROM accounts WHERE status='active'").fetchone()
                            self.assertEqual(active is not None, case == "cash")
                            expected = _CENTS if case == "cash" else None
                            for value in (health.balance_minor, raw["balance_minor"], _parse_balance_minor(raw, now),
                                          _deserialize_session_health(book, raw, now_ts=now).balance_minor,
                                          session.balance_minor):
                                self.assertTrue(value == expected)
                        finally:
                            db.close()
                            store.close()

    def test_native_and_fallback_require_consistent_visible_evidence(self):
        for book, fallback in (("FortunaSK", False), ("NikeSK", False), ("NikeSK", True), ("TipsportSK", False)):
            primary, *others = _adapter(book, {}, fallback=fallback).selectors.balance_display
            good = FakeElement(text=_CASH)
            detached = FakeElement(text=_OTHER, visible=False)
            detached.is_proven_hidden = lambda: False
            cases = {
                "missing": ([], False), "explicit": ([good], True),
                "hidden": ([FakeElement(text=_CASH, visible=False)], False),
                "hidden_conflict": ([FakeElement(text=_OTHER, visible=False), good], True),
                "unreadable": ([detached, good], False),
                "duplicate": ([good, FakeElement(text=_OTHER)], False),
                "currency_attr": ([FakeElement(text=_CASH, attrs={"data-currency": "USD"})], False),
                "label": ([FakeElement(text=_CASH, attrs={"aria-label": "Bonus"})], False),
                "promo_class": ([FakeElement(text=_CASH, attrs={"class": "freebet-balance"})], False),
                "unknown_type": ([FakeElement(text=_CASH, attrs={"data-balance-type": "other"})], False),
                "cash_type": ([FakeElement(text=_CASH, attrs={"data-balance-type": "cash"})], True),
                "stale_view": ([FakeElement(text=_CASH, attrs={"aria-hidden": "true"})], False),
                "bare_with_attr": ([FakeElement(text=_NUMBER, attrs={"data-currency": "EUR"})], False),
            }
            for name, (nodes, valid) in cases.items():
                with self.subTest(book=book, fallback=fallback, case=name):
                    ad = _adapter(book, {primary: nodes}, fallback=fallback)
                    result = ad.check_session_health(record_audit=False)
                    self.assertTrue(result.logged_in and result.healthy)
                    self.assertTrue(result.balance_minor == (_CENTS if valid else None))
                    self.assertEqual(result.balance_text is not None, valid)
            if others:
                for invalid in (_OTHER, _INVALID["foreign"], _NUMBER, _INVALID["bonus"]):
                    for left, right in ((invalid, _CASH), (_CASH, invalid)):
                        ad = _adapter(book, {primary: [FakeElement(text=left)], others[-1]: [FakeElement(text=right)]},
                                      fallback=fallback)
                        result = ad.check_session_health(record_audit=False)
                        self.assertTrue(result.healthy and result.balance_minor is None and result.balance_text is None)

    def test_exact_formats_and_no_account_label_retained(self):
        for case, text, expected in (
            ("account", f"Účet · {_CASH}", _CENTS),
            ("named", f"TestUser · Zostatok: {_CASH}", _CENTS),
            ("prefix", f"EUR\u00a0{_NUMBER}", _CENTS),
            ("zero", f"€ {digits[0]}", int()),
            ("separate_points", f"{digits[4:7]} b. {_CASH}", _CENTS),
        ):
            with self.subTest(case=case):
                ad = _adapter("FortunaSK", {"#user-box .money": [FakeElement(text=text)]})
                health = ad.check_session_health(record_audit=False)
                self.assertTrue(health.healthy and health.balance_minor == expected)
                self.assertFalse("TestUser" in (health.balance_text or ""))
                self.assertTrue(relogin._parse_eur_balance_from_text(text)[0] == expected)

    def test_guard_dominates_and_bare_readback_stays_supported(self):
        self.assertTrue(parse_eur_cents(_NUMBER) == _CENTS)
        for book in ("FortunaSK", "NikeSK"):
            sel = _adapter(book, {}).selectors.balance_display[0]
            ad = _adapter(book, {sel: [FakeElement(text=_CASH)]})
            stopped = ad.check_session_health(response_meta={"status": 403}, record_audit=False)
            raw = fx.BROKER._serialize_session_health(stopped)
            self.assertEqual(_session_verdict(raw)[0], PilotSessionStatus.NEEDS_ATTENTION)
            self.assertTrue(not raw["logged_in"] and raw["balance_minor"] is None)

    def test_deposit_widget_is_neither_a_login_nor_cash_proof(self):
        widget = FakeElement(text=_INVALID["deposit"])
        driver = FakeDriver(elements={"#user-box-view": [widget], "#user-box .money": [widget]})
        ad = fortuna.FortunaSKAdapter(driver)
        unknown = ad.check_session_health(record_audit=False)
        self.assertTrue(unknown.needs_attention and not unknown.logged_in and unknown.balance_minor is None)
        driver.elements["div#user-box-view"] = [widget]
        authenticated = ad.check_session_health(record_audit=False)
        self.assertTrue(authenticated.logged_in and authenticated.balance_minor is None)

    def test_probe_relogin_and_shell_selectors(self):
        for book, selectors in fx.PROBE.BOOKMAKER_BALANCE_SELECTORS.items():
            groups = {"probe": selectors}
            if book in fx.BROKER._TIER23_SHELL_BALANCE_SELECTORS:
                groups["shell"] = fx.BROKER._TIER23_SHELL_BALANCE_SELECTORS[book]
            if book != "Stake":
                groups["relogin"] = getattr(relogin, book.removesuffix("SK").upper() + "_BALANCE_SELECTORS")
            for source, sels in groups.items():
                for case, text in {**_INVALID, "cash": _CASH, "stale": _CASH, "conflict": _CASH}.items():
                    with self.subTest(book=book, source=source, case=case):
                        cells = {sels[0]: [fx._El(text)]}
                        if case == "conflict":
                            cells[sels[-1]] = [fx._El(_OTHER)]
                        if case == "stale":
                            cells[sels[-1]] = [fx._El(raise_on_text=RuntimeError("detached"))]
                        driver = fx._FakeCdpDriver(PROBE_URLS[book], cells)
                        if source == "probe":
                            value = fx.PROBE._extract_balance_from_selectors(driver.readonly_page_view(), sels)[0]
                        elif source == "shell":
                            value = fx.BROKER._extract_shell_balance_minor(book, driver)
                        else:
                            value = relogin._extract_balance(driver, sels)[0]
                        self.assertTrue(value == (_CENTS if case == "cash" else None))

    def test_session_readers_preserve_login_on_conflicting_views(self):
        for valid in (False, True):
            secondary = _CASH if valid else _INVALID["foreign"]
            expected = _CENTS if valid else None
            for book, cls, sels in (
                ("Tipos", tipos.TiposDryRunAdapter, tipos.TIPOS_BALANCE_SELECTORS),
                ("TipsportSK", tipsport.TipsportDryRunAdapter, tipsport._TIPSPORT_CLIENT_BALANCE_SELECTORS),
            ):
                cells = {sels[0]: [fx._El(secondary)], sels[-1]: [fx._El(_CASH)]}
                if book == "TipsportSK":
                    cells[tipsport.TIPSPORT_ACTIVE_SELECTORS.logged_in_indicators[0]] = [fx._El()]
                    cells[tipsport.TIPSPORT_ACTIVE_SELECTORS.balance_display[0]] = [fx._El(_CASH)]
                adapter = cls(fx._FakeCdpDriver(PROBE_URLS[book], cells))
                if book == "TipsportSK":
                    adapter._checking_shell = True
                else:
                    adapter._wrapper = lambda: (True, False, [])
                health = adapter.check_session_health(record_audit=False)
                self.assertTrue(health.logged_in and health.healthy and health.balance_minor == expected, book)
            driver = fx._FakeCdpDriver(PROBE_URLS["NikeSK"], {
                nike.NIKE_HEADER_CONTAINER: [fx._El()], relogin.NIKE_POSITIVE_AUTH_SELECTORS[0]: [fx._El()],
                relogin.NIKE_BALANCE_SELECTORS[0]: [fx._El(_CASH)], relogin.NIKE_BALANCE_SELECTORS[-1]: [fx._El(secondary)],
            })
            driver.eval_json_readonly = lambda expr: {"gateKind": None, "gateReason": "ok"}
            state = relogin.inspect_session_dom(driver, "NikeSK", {"status": 200})
            self.assertTrue(state["logged_in"] and not state["guest_detected"] and state["balance_minor"] == expected)

    def test_monaco_offline_requires_portal_and_ticket_agreement_in_eur(self):
        for case, text in {**_INVALID, "cash": _CASH}.items():
            with self.subTest(case=case):
                driver = FakeDriver(elements={
                    monacobet._BALANCE: [FakeElement(text=_CASH)], "[data-ds-betslip]": [FakeElement()],
                })
                driver.raw_page = SimpleNamespace(locator=lambda sel: fx._Locator([fx._El(text)]))
                ad = object.__new__(monacobet.MonacoBetSKAdapter)
                BaseBrowserExecutionAdapter.__init__(ad, driver, selectors=monacobet._SELECTORS)
                ad._portal = driver
                logged, amount, *_ = ad._read_logged_in_and_balance()
                self.assertEqual(logged, case == "cash")
                self.assertTrue(amount == (_CENTS if logged else None))

    def test_tipos_offline_never_uses_a_different_second_observation(self):
        driver = FakeDriver(url=PROBE_URLS["Tipos"])
        ad = object.__new__(tipos.TiposAdapter)
        BaseBrowserExecutionAdapter.__init__(ad, driver, selectors=tipos.TIPOS_ACTIVE_SELECTORS)
        ad._blocked = False
        ad._page = SimpleNamespace(evaluate=lambda expr: False)
        for case, text in {**_INVALID, "cash": _CASH}.items():
            with self.subTest(case=case):
                driver.elements[tipos._BALANCE] = [FakeElement(text=text)]
                logged, amount, *_ = ad._read_logged_in_and_balance()
                self.assertEqual(logged, case == "cash")
                self.assertTrue(amount == (_CENTS if logged else None))
        with patch.object(driver, "query_all", side_effect=[[FakeElement(text=_CASH)], [FakeElement(text=_OTHER)]]):
            _, amount, *_ = ad._read_logged_in_and_balance()
            self.assertTrue(amount is None)

    def test_renderer_snapshots_do_not_filter_out_contradictions(self):
        # Run the actual read-only expressions against a tiny synthetic DOM, without a browser.
        def send(method, params):
            self.assertEqual(method, "Runtime.evaluate")
            js = """
              const cells = JSON.parse(require('fs').readFileSync(0, 'utf8'));
              const document = {querySelectorAll: sel => (cells[sel] ?? []).map(innerText => ({
                innerText, isConnected: true, getAttribute: () => null, hasAttribute: () => false,
                getBoundingClientRect: () => ({width:1, height:1}), matches: s => s === sel
              }))};
              const getComputedStyle = () => ({});
            """
            result = subprocess.run(["node", "-e", js + "process.stdout.write(JSON.stringify(" +
                                     params["expression"] + "));"], input=json.dumps(cells),
                                    text=True, capture_output=True, check=True)
            return {"result": {"value": json.loads(result.stdout)}}

        for cls, url, markers, selectors in (
            (fortuna.FortunaSKAdapter, PROBE_URLS["FortunaSK"], {"div#user-box-view": [""]},
             fortuna.FORTUNA_ACTIVE_SELECTORS.balance_display),
            (monacobet.MonacoBetDryRunAdapter, monacobet._PORTAL, {
                monacobet._MONACOBET_USER_ICON: [""], monacobet._MONACOBET_PLAYER_TOGGLE: [_CASH],
            }, monacobet.MONACOBET_BALANCE_SELECTORS),
        ):
            for case, extra in (("cash", _CASH), ("foreign", _INVALID["foreign"]), ("conflict", _OTHER)):
                with self.subTest(adapter=cls.__name__, case=case):
                    cells = {**markers, selectors[0]: [_CASH], selectors[1]: [extra]}
                    driver = fx._FakeCdpDriver(url)
                    driver._send = send
                    ad = cls(driver)
                    if cls is monacobet.MonacoBetDryRunAdapter:
                        frame = fx._FakeCdpDriver("", {"ds-ticket .ticket-wrapper": [fx._El()]})
                        with patch.object(ad._composite, "read_frame", return_value=frame):
                            logged, amount, *_ = ad._read_logged_in_and_balance()
                    else:
                        logged, amount, *_ = ad._read_logged_in_and_balance()
                    self.assertTrue(logged)
                    self.assertTrue(amount == (_CENTS if case == "cash" else None))
