"""Synthetic DOM → broker → session → BetTracker. Never include a value in diagnostics."""
import json
import runpy
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from string import digits
from types import SimpleNamespace
from unittest.mock import patch

from ..bookmaker_registry import PROBE_URLS
from ..inspector.pilot_routes import normalize_check_session_payload
from ..inspector.redesign.bettracker_schema import migrate
from ..session_balance import parse_session_eur, read_session_balance
from . import tests_r31_balance_sync as fx
from .adapters import fortuna, monacobet, nike, relogin, tipos, tipsport
from .adapters.base import BaseBrowserExecutionAdapter
from .adapters.tests_adapters import FakeDriver, FakeElement
from .pilot_contracts import PilotSessionStatus, _session_verdict
from .pilot_exec_bridge import _deserialize_session_health
from .pilot_ledger import PilotLedgerBridge
from .pilot_session_keeper import PilotSessionKeeper, _parse_balance_minor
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
        from ..inspector.redesign.bettracker_store import Ledger
        from .tests_r46_sync import verified_check

        class MemoryLedger(SimpleNamespace):
            locked = Ledger.locked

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
                        store = PilotStore(":memory:", env={}, clock=lambda: now - 2)
                        db = sqlite3.connect(":memory:", isolation_level=None)
                        try:
                            self.assertFalse(store.get_config().live_enabled)
                            store.update_config({"mode": "dry_run"})
                            # A new partial observation must also clear any earlier usable cash.
                            store.update_session_state(book, dict(raw, checked_at=now - 1, balance_minor=_CENTS))
                            self.assertTrue(store.get_session(book).balance_minor == _CENTS)
                            verified_check(store, book, raw, lambda: now)
                            session = store.get_session(book)
                            self.assertTrue(session.logged_in and not session.needs_attention)
                            db.row_factory = sqlite3.Row
                            empty.backup(db)
                            bridge = PilotLedgerBridge(MemoryLedger(
                                _db=db, _lock=threading.RLock(), apply=self.fail, now=lambda: int(now * 1e6),
                            ))
                            if case == "cash":
                                with store.session_action() as owner:
                                    bridge.sync_live_account(session, proof=store.sync_proof(session, owner, 0))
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
            ("named", f"TestUser · Zostatok: {_CASH}", None),
            ("labeled", f"Zostatok: {_CASH}", _CENTS),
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
        for case in ("conflict", "distinct", "alias"):
            valid = case == "alias"
            field = fx._El(_CASH)
            secondary = field if valid else fx._El(_CASH if case == "distinct" else _INVALID["foreign"])
            expected = _CENTS if valid else None
            for book, cls, sels in (
                ("Tipos", tipos.TiposDryRunAdapter, tipos.TIPOS_BALANCE_SELECTORS),
                ("TipsportSK", tipsport.TipsportDryRunAdapter, tipsport._TIPSPORT_CLIENT_BALANCE_SELECTORS),
            ):
                cells = {sels[0]: [secondary], sels[-1]: [field]}
                if book == "TipsportSK":
                    cells[tipsport.TIPSPORT_ACTIVE_SELECTORS.logged_in_indicators[0]] = [fx._El()]
                    cells[tipsport.TIPSPORT_ACTIVE_SELECTORS.balance_display[0]] = [field]
                adapter = cls(fx._FakeCdpDriver(PROBE_URLS[book], cells))
                if book == "TipsportSK":
                    adapter._checking_shell = True
                else:
                    adapter._wrapper = lambda: (True, False, [])
                health = adapter.check_session_health(record_audit=False)
                self.assertTrue(health.logged_in and health.healthy and health.balance_minor == expected, book)
            driver = fx._FakeCdpDriver(PROBE_URLS["NikeSK"], {
                nike.NIKE_HEADER_CONTAINER: [fx._El()], relogin.NIKE_POSITIVE_AUTH_SELECTORS[0]: [fx._El()],
                relogin.NIKE_BALANCE_SELECTORS[0]: [field], relogin.NIKE_BALANCE_SELECTORS[-1]: [secondary],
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
              const elements = new Map();
              const document = {querySelectorAll: sel => (cells[sel] ?? []).map(([id,innerText]) => {
                if (!elements.has(id)) elements.set(id, {
                innerText, isConnected: true, getAttribute: () => null, hasAttribute: () => false,
                getBoundingClientRect: () => ({width:1, height:1}), matches: s => s === sel,
                querySelectorAll: () => [], contains: () => false
                });
                return elements.get(id);
              })};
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
            for case, extra in (("cash", _CASH), ("distinct", _CASH), ("foreign", _INVALID["foreign"]), ("conflict", _OTHER)):
                with self.subTest(adapter=cls.__name__, case=case):
                    cells = {k: [[k, v[0]]] for k, v in markers.items()}
                    cells[selectors[0]] = [["cash", _CASH]]
                    cells[selectors[1]] = [[case, extra]]
                    if monacobet._MONACOBET_PLAYER_TOGGLE in cells:
                        cells[monacobet._MONACOBET_PLAYER_TOGGLE] = cells[selectors[0]]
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


class SessionEvidenceTests(unittest.TestCase):
    """No browser, account writes, or real profiles. Only categorical failures."""

    def test_unbound_qualifiers_and_control_separators(self):
        for book, cls, marker in (
            ("FortunaSK", fortuna.FortunaSKAdapter, "div#user-box"),
            ("NikeSK", nike.NikeSKAdapter, '[data-atid="header-user"]'),
        ):
            for label in ("Deposits", "Ethereum", "OWNER"):
                for independent in (False, True):
                    with self.subTest(book=book, label=label, proof=independent):
                        field = FakeElement(text=f"{label} · Balance: {_CASH}")
                        cells = {".account-balance": [field]}
                        if independent:
                            cells[marker] = [FakeElement()]
                        ad = cls(FakeDriver(url=PROBE_URLS[book], elements=cells))
                        health = ad.check_session_health(record_audit=False)
                        self.assertEqual(health.logged_in, independent)
                        self.assertTrue(health.balance_minor is None and health.balance_text is None)
            for ctrl in ("\x1c", "\u2028", "\u2029", "\x85"):
                with self.subTest(book=book, code=ord(ctrl)):
                    ad = _adapter(book, {".account-balance": [FakeElement(text=_NUMBER + ctrl + "€")]})
                    health = ad.check_session_health(record_audit=False)
                    self.assertTrue(health.logged_in and health.balance_minor is None)
            ad = _adapter(book, {".account-balance": [FakeElement(text=_CASH)]})
            health = ad.check_session_health(record_audit=False)
            self.assertTrue(health.logged_in and health.balance_minor == _CENTS)
            denied = ad.check_session_health(response_meta={"status": 403}, record_audit=False)
            self.assertTrue(denied.needs_attention and not denied.logged_in and denied.balance_minor is None)
        self.assertTrue(parse_session_eur(f"{digits[1]}\u2009{digits[2:5]} €") is None)

    def test_equal_amount_is_not_identity(self):
        field = FakeElement(text=_CASH)
        for case, left, right in (
            ("same", field, field), ("distinct", field, FakeElement(text=_CASH)),
            ("owners", FakeElement(text=f"FixtureA · Balance: {_CASH}"),
             FakeElement(text=f"FixtureB · Balance: {_CASH}")),
        ):
            with self.subTest(case=case):
                ad = _adapter("FortunaSK", {"#user-box .money": [left], ".account-balance": [right]})
                health = ad.check_session_health(record_audit=False)
                self.assertTrue(health.logged_in)
                self.assertTrue(health.balance_minor == (_CENTS if case == "same" else None))

    def test_readonly_cdp_alias_requires_the_same_document_and_node(self):
        from .readers.cdp import ReadOnlyCdpFrame

        class Client:
            def send(self, method, params, **kwargs):
                if method == "DOM.querySelectorAll":
                    field = params["selector"]
                    ids = {"first": [1], "second": [2 if distinct else 1]}
                    return {"nodeIds": ids.get(field, [])}
                if method == "DOM.getAttributes":
                    return {"attributes": []}
                if method == "DOM.getOuterHTML":
                    return {"outerHTML": _CASH}
                if method == "CSS.getComputedStyleForNode":
                    return {"computedStyle": [{"name": "display", "value": "block"}]}
                if method == "DOM.getBoxModel":
                    return {"model": {"width": 1, "height": 1}}
                raise AssertionError("unexpected method")

        frame = ReadOnlyCdpFrame(Client(), session_id="", url="", root_node_id=3)
        other = ReadOnlyCdpFrame(Client(), session_id="", url="", root_node_id=4)
        for distinct in (False, True):
            with self.subTest(distinct=distinct):
                amount, *_ = fx.PROBE._extract_balance_from_selectors(frame, ("first", "second"))
                self.assertTrue(amount == (None if distinct else _CENTS))
        distinct = False
        amount, *_ = read_session_balance(lambda s: (frame if s == "first" else other).session_nodes(s),
                                         ("first", "second"))
        self.assertTrue(amount is None)

    def test_active_cdp_identity_and_ancestor_failure(self):
        from .adapters.driver import ActiveCdpElement, BrowserDriverError

        def send(method, params):
            if method == "DOM.getAttributes":
                return {"attributes": []}
            if method == "DOM.querySelectorAll":
                raise BrowserDriverError("incomplete context")
            raise AssertionError("unexpected method")

        def element(driver):
            node = ActiveCdpElement(driver, 1)
            node.is_visible = lambda: True
            node.inner_text = lambda: _CASH
            return node

        driver = SimpleNamespace(_document=object(), _send=send)
        other = SimpleNamespace(_document=object(), _send=send)
        hits = {"first": [element(driver)], "second": [element(driver)]}
        def read():
            return read_session_balance(lambda s: hits.get(s, []), ("first", "second"))[0]
        self.assertTrue(read() == _CENTS)
        hits["second"] = [element(other)]
        self.assertTrue(read() is None)
        hits["second"] = [element(driver)]
        hits["header"] = [element(driver)]
        self.assertTrue(read() is None)
        del hits["header"]
        driver._document = object()
        self.assertTrue(read() is None)

    def test_unmatched_parent_and_unverified_metadata(self):
        for key, value in (("data-currency", "USD"), ("aria-label", "Bonus"), ("data-unit", "points"),
                           ("data-unit", "demo"), ("data-account-id", "other"), ("data-bookmaker", "other"),
                           ("data-observed-at", str(int(time.time()) - 3600))):
            for on_parent in (False, True):
                with self.subTest(key=key, parent=on_parent):
                    attrs = {key: value}
                    leaf = FakeElement(text=_CASH, attrs={} if on_parent else attrs)
                    field = {"#user-box .money": [leaf]}
                    box = FakeElement(text=_CASH, attrs=attrs if on_parent else {}, children=field)
                    cells = {**field, "div#user-box": [box]}
                    self.assert_session_reads("FortunaSK", cells, expected=None)

    def assert_session_reads(self, book, cells, *, expected, logged_in=True):
        url = PROBE_URLS[book]
        cls = fortuna.FortunaSKAdapter if book == "FortunaSK" else nike.NikeSKAdapter
        h = cls(FakeDriver(url=url, elements=cells)).check_session_health(record_audit=False)
        driver = fx._FakeCdpDriver(url, cells)
        driver.eval_json_readonly = lambda expr: {"gateKind": None, "gateReason": "ok"}
        meta = {"status": 200, "url": url}
        snap = relogin.inspect_session_dom(driver, book, meta)
        with patch.object(relogin, "_initial_session", return_value=snap):
            keepalive = relogin.run_session_keepalive(driver, book)
        probe = fx.PROBE._inspect_live_page_session(driver.readonly_page_view(), book, meta)
        for source, raw in (("adapter", fx.BROKER._serialize_session_health(h)),
                            ("keepalive", keepalive), ("probe", probe["metadata"])):
            with self.subTest(source=source):
                self.assertEqual(raw["logged_in"], logged_in)
                self.assertTrue(raw["balance_minor"] == expected)

    def test_fortuna_sports_headers_do_not_deny_login_or_prove_cash(self):
        from ..session_balance import MAX_SESSION_NODES

        cells = {"button#my-account-button": [FakeElement()], "#user-box .money": [FakeElement(text=_CASH)]}
        self.assert_session_reads("FortunaSK", cells, expected=_CENTS)
        sections = [FakeElement() for _ in range(MAX_SESSION_NODES + 1)]
        denied = FakeElement(attrs={"data-logged-in": " FaLSe "})
        flags = [FakeElement(attrs={"data-logged-in": "true"}) for _ in sections]
        for headers, authenticated in (([], True), ([denied], False), (flags, False)):
            with self.subTest(flags=len(headers)):
                self.assert_session_reads("FortunaSK", {
                    **cells, "header": sections + headers, "header[data-logged-in]": headers,
                }, expected=None, logged_in=authenticated)

    def test_nike_explicit_guest_and_header_conflicts(self):
        for case, attrs in (("valid", {}), ("guest", {"data-logged-in": "false"}),
                            ("currency", {"data-currency": "USD"})):
            with self.subTest(case=case):
                field = nike.NIKE_ACTIVE_SELECTORS.balance_display[0]
                header = nike.NIKE_HEADER_CONTAINER
                nodes = [FakeElement(text=_CASH)]
                root = FakeElement(text=_CASH, attrs={"data-logged-in": "true", **attrs}, children={field: nodes})
                cells = {header: [root], field: nodes, header + " " + field: nodes}
                self.assert_session_reads("NikeSK", cells, expected=_CENTS if case == "valid" else None,
                                          logged_in=case != "guest")

    def test_shell_negative_and_unsupported_parent(self):
        for book in ("Synottip", "TipsportSK"):
            for case, attrs in (("valid", {}), ("guest", {"data-logged-in": "false"}),
                                ("unit", {"data-unit": "points"})):
                with self.subTest(book=book, case=case):
                    sel = fx.BROKER._TIER23_SHELL_BALANCE_SELECTORS[book][0]
                    field = {sel: [FakeElement(text=_CASH)]}
                    root = FakeElement(text=_CASH, attrs=attrs, children=field)
                    cells = {**field, "header": [root], 'a[href*="odhlas" i]': [fx._El()]}
                    drv = fx._FakeCdpDriver(PROBE_URLS[book], cells)
                    h = fx.BROKER._check_tier23_shell_session_health(
                        book, drv, fx._StubWrapperAdapter((True,)), {"status": 200})
                    self.assertEqual(h.logged_in, case != "guest")
                    self.assertTrue(h.balance_minor == (_CENTS if case == "valid" else None))

    def test_excessive_hidden_nodes_abort_before_the_cash_field(self):
        reads = []
        def nodes(selector):
            for _ in range(128):
                reads.append(True)
                yield FakeElement(visible=False)
            yield FakeElement(text=_CASH)
        amount, *_ = read_session_balance(nodes, (".account-balance",))
        self.assertTrue(amount is None and len(reads) < 128)

    def test_probe_fortuna_structural_containers(self):
        # Structural equivalents of P1.5 and R21.2, without starting Chrome.
        for layout in ("drawer", "box"):
            for case in ("valid", "other_claim", "foreign", "unbound", "unrelated", "duplicate"):
                with self.subTest(layout=layout, case=case):
                    cash = FakeElement(text=_CASH)
                    if layout == "drawer":
                        sel = "#my-account-app"
                        fields = {'[data-test="header-balance"]': [cash],
                                  '#my-account-app [data-test*="balance" i]': [cash]}
                        sibling = {'a[href="/my-account/deposit"]': [FakeElement(text="Vklad")]}
                        content = f"{_CASH} Vklad"
                    else:
                        sel = "#user-box-view"
                        fields = {s: [cash] for s in ("#user-box .money", "#user-box-view .money",
                                                     "button#my-account-button .money")}
                        fields["#user-box .money-container"] = [FakeElement(text=_CASH, children=dict(fields))]
                        sibling = {"#user-box .username": [FakeElement(text="Test_User")]}
                        content = f"Test_User\n{_CASH}"
                    if case == "other_claim":
                        content += " " + _OTHER
                    if case == "unbound":
                        content = f"Deposits · Balance: {_CASH}"
                    if case == "duplicate":
                        fields['[data-test="user-balance"]'] = [FakeElement(text=_CASH)]
                    children = {**fields, **sibling} if case != "unrelated" else {}
                    parent = FakeElement(text=content, children=children,
                                         attrs={"data-currency": "USD"} if case == "foreign" else {})
                    cells = {sel: [parent], "div" + sel: [parent], **fields}
                    url = PROBE_URLS["FortunaSK"]
                    page = fx._FakeCdpDriver(url, cells).readonly_page_view()
                    report = fx.PROBE._inspect_live_page_session(page, "FortunaSK", {"status": 200, "url": url})
                    self.assertTrue(report["logged_in"])
                    self.assertTrue(report["metadata"]["balance_minor"] == (_CENTS if case == "valid" else None))

    def test_display_evidence_cannot_be_promoted_by_outer_eur(self):
        vnc = runpy.run_path(str(fx.SESSION_PROBE_PATH.parent / "vnc-login-profile"))
        book = "FortunaSK"
        now = int(time.time())
        common = dict(bookmaker=book, status="logged_in", logged_in=True, checked_at=now, currency="EUR")
        for case, fields in (
            ("cents", {"metadata": {"logged_in": True, "balance_cents": _CENTS}}),
            ("bare", {"logged_in": True, "balance_eur": _NUMBER.replace(",", ".")}),
            ("conflict", {"logged_in": True, "balance_minor": _CENTS, "currency": "USD"}),
        ):
            with self.subTest(report=case):
                report = dict(bookmaker=book, observed_at=now, gate={"blocked": False, "kind": "none"}, **fields)
                display = vnc["_evaluate_probe_report_session"](report, book)
                self.assertTrue(display["logged_in"])
                self.assertTrue(display["balance_minor"] == (None if case == "conflict" else _CENTS))
                raw = {**common, **display, "mode": "report", "balance_note": vnc["BALANCE_NOTE_DISPLAY_ONLY"]}
                result = normalize_check_session_payload(book, raw, now_ts=now)
                self.assertTrue(result["logged_in"] and result["balance_minor"] is None)
        for key, val in (("balance_eur", _NUMBER.replace(",", ".")), ("balance_eur", _CENTS),
                         ("balance_cents", _CENTS)):
            for note in ({}, {"balance_note": vnc["BALANCE_NOTE_DISPLAY_ONLY"]}):
                with self.subTest(field=key, kind=type(val).__name__, tagged=bool(note)):
                    result = normalize_check_session_payload(book, {**common, key: val, **note}, now_ts=now)
                    self.assertTrue(result["logged_in"] and result["balance_minor"] is None)
        typed = dict(common, balance_minor=_CENTS)
        self.assertTrue(normalize_check_session_payload(book, typed, now_ts=now)["balance_minor"] == _CENTS)
        for i, conflict in enumerate((
            {"balance_display": _OTHER}, {"balance_note": vnc["BALANCE_NOTE_DISPLAY_ONLY"]},
            {"mode": "report"}, {"metadata": {"currency": "USD"}}, {"bookmaker": "NikeSK"},
            {"metadata": {"mode": "report"}}, {"metadata": {"balance_cents": _CENTS}},
            {"metadata": {"observed_at": now - 3600}}, {"metadata": {"account_id": "other"}},
            {"balance_cents": _CENTS}, {"balance_eur": _NUMBER.replace(",", "."), "balance_display": _CASH},
        )):
            with self.subTest(case=i):
                result = normalize_check_session_payload(book, {**typed, **conflict}, now_ts=now)
                self.assertTrue(result["balance_minor"] is None)

    def test_current_probe_remains_display_only_after_evaluation(self):
        vnc = runpy.run_path(str(fx.SESSION_PROBE_PATH.parent / "vnc-login-profile"))
        now = int(time.time())
        book = "NikeSK"
        report = dict(bookmaker=book, observed_at=now, logged_in=True, gate={"blocked": False, "kind": "none"},
                      metadata=dict(balance_minor=_CENTS, balance_eur=_NUMBER.replace(",", "."), balance_display=_CASH))
        display = vnc["_evaluate_probe_report_session"](report, book)
        self.assertTrue(display["logged_in"] and display["balance_minor"] == _CENTS)
        raw = dict(display, bookmaker=book, currency="EUR", checked_at=now)
        result = normalize_check_session_payload(book, raw, now_ts=now)
        self.assertTrue(result["logged_in"] and result["balance_minor"] is None and result["balance_display"])

    def test_vnc_does_not_expand_legacy_decimal_wire_grammar(self):
        vnc = runpy.run_path(str(fx.SESSION_PROBE_PATH.parent / "vnc-login-profile"))
        for value in (_NUMBER, _NUMBER.replace(",", ".")):
            report = dict(bookmaker="NikeSK", logged_in=True, balance_eur=value,
                          gate={"blocked": False, "kind": "none"})
            display = vnc["_evaluate_probe_report_session"](report, "NikeSK")
            self.assertTrue(display["logged_in"])
            self.assertTrue(display["balance_minor"] == (None if value == _NUMBER else _CENTS))


class KeeperBalanceTests(unittest.TestCase):
    """Only synthetic replies and in-memory session state. Never run a login or sync."""

    book = "FortunaSK"
    paths = ("keepalive", "relogin", "check")

    def setUp(self):
        self.now = int(time.time())
        self.current = dict(ok=True, bookmaker=self.book, logged_in=True, status="logged_in",
                            currency="EUR", balance_minor=_CENTS, checked_at=self.now)

    def _observe(self, path, raw, *, elapsed=0, delay=0, seed=True):
        now = self.now + delay
        calls = []

        def answer(book):
            nonlocal now
            calls.append(book)
            now += elapsed
            return dict(raw)

        def inactive(book):
            return dict(ok=True, bookmaker=book, schema="surebet.phase_b.vnc_login_status.v1",
                        active=False, started_at=None, dry_run=False, status="inactive", active_units=[],
                        vnc_service_active=False, checked_at=now,
                        last_checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))

        bridge = SimpleNamespace(login_status=inactive, **{"check" if path == "fallback" else path: answer})
        with PilotStore(":memory:", env={}, clock=lambda: now) as store, store.session_io():
            if seed:
                store.update_session_state(self.book, dict(self.current, checked_at=now - 2))
                self.assertTrue(store.get_session(self.book).balance_minor == _CENTS)
            if path == "relogin":
                # Exercise only receipt handling. No enabled policy or actual reservation.
                receipts = SimpleNamespace(
                    reserve_auto_login=lambda *a, **kw: True, release_auto_login=lambda *a, **kw: None,
                    begin_sync_read=store.begin_sync_read, session_io_owned=store.session_io_owned,
                    max_session_age_sec=store.max_session_age_sec, update_session_state=store.update_session_state,
                    record_relogin_failure=store.record_relogin_failure, claim_session_alert=store.claim_session_alert,
                )
                keeper = PilotSessionKeeper(receipts, bridge, clock=lambda: now)
                keeper._execute_single_relogin(self.book, now=self.now, prev_sess=store.get_session(self.book))
            elif path in ("keepalive", "fallback"):
                keeper = PilotSessionKeeper(store, bridge, clock=lambda: now)
                keeper._keepalive_one(self.book, now=self.now, force=True)
            else:
                store.update_session_state(self.book, dict(status="login_in_progress", login_active=True))
                keeper = PilotSessionKeeper(store, bridge, clock=lambda: now)
                keeper.finish_vnc(self.book)
            self.assertEqual(calls, [self.book])
            self.assertFalse(store.get_config().live_enabled or store.get_config().auto_relogin_enabled)
            session = store.get_session(self.book)
            self.assertFalse(session.login_active)
            if session.balance_minor is None:
                self.assertTrue(session.balance_eur is None and session.balance_display is None)
            return session

    def test_explicit_current_adapter_amount_and_independent_login(self):
        cells = {"#user-box .money": [FakeElement(text=_CASH)]}
        health = _adapter(self.book, cells).check_session_health(observed_at=self.now, record_audit=False)
        wire = fx.BROKER._serialize_session_health(health)
        self.assertTrue(_parse_balance_minor(wire, self.now) == _CENTS)
        for path in self.paths:
            for case, raw in (("typed", self.current), ("health", dict(wire, ok=True)),
                              ("during_io", dict(self.current, checked_at=self.now + 1))):
                with self.subTest(path=path, case=case):
                    session = self._observe(path, raw, elapsed=2)
                    self.assertTrue(session.logged_in and session.balance_minor == _CENTS)
                    self.assertEqual(session.checked_at, raw["checked_at"])
            with self.subTest(path=path, case="zero"):
                empty = int(digits[0])
                session = self._observe(path, dict(self.current, balance_minor=empty))
                self.assertTrue(session.logged_in and session.balance_minor == empty)

    def test_partial_then_replay_cannot_revive_an_earlier_observation(self):
        now = self.now
        reply = self.current.copy()
        bridge = SimpleNamespace(keepalive=lambda book: reply)
        with PilotStore(":memory:", env={}, clock=lambda: now) as store, store.session_io():
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: now)
            for step, trusted in (("current", True), ("missing", False), ("replay", False),
                                  ("no_clock", False), ("fresh", True)):
                with self.subTest(step=step):
                    reply = dict(self.current, checked_at=now)
                    if step == "missing":
                        del reply["balance_minor"]
                    elif step == "replay":
                        reply = self.current
                    elif step == "no_clock":
                        del reply["checked_at"]
                    keeper._keepalive_one(self.book, now=now, force=True)
                    session = store.get_session(self.book)
                    self.assertTrue(session.logged_in)
                    self.assertTrue(session.balance_minor == (_CENTS if trusted else None))
                    self.assertEqual(session.checked_at, reply.get("checked_at", now))
                    now += 1

    def test_partial_or_uncertain_money_clears_previous_without_changing_login(self):
        variants = {
            "untyped": {"balance_minor": None}, "bool": {"balance_minor": True},
            "float": {"balance_minor": float(_CENTS)}, "negative": {"balance_minor": -_CENTS},
            "oversize": {"balance_minor": int(digits * 3)},
            "foreign": {"currency": "USD"}, "conflict": {"balance_currency": "USD"},
            "unit": {"unit": "points"}, "cents": {"balance_cents": _CENTS},
            "other_display": {"balance_display": _OTHER}, "alias": {"balance_display": _CASH},
            "bare": {"balance_eur": _NUMBER.replace(",", ".")}, "report": {"mode": "report"},
            "probe": {"mode": "probe"}, "note": {"balance_note": "display_only"},
            "probe_reason": {"reason": "probe_authenticated"},
            "untrusted_clock": {"observed_at": str(self.now)},
            "legacy": {"schema": "surebet.phase_b.check_session.v1"},
            "report_path": {"probe_report_path": "fixture"}, "unbound": {"account_id": "other"},
            "owner": {"account": {"bookmaker": "NikeSK"}}, "nested": {"session": {"currency": "USD"}},
            "metadata": {"metadata": {"balance_minor": _CENTS}},
            "nested_clock": {"metadata": {"observed_at": self.now - 1}},
            "old": {"checked_at": self.now - 2}, "future": {"checked_at": self.now + 1},
        }
        for path in self.paths:
            for case, change in variants.items():
                with self.subTest(path=path, case=case):
                    session = self._observe(path, {**self.current, **change})
                    self.assertTrue(session.logged_in and session.balance_minor is None)
            for field in ("currency", "checked_at", "balance_minor"):
                with self.subTest(path=path, absent=field):
                    raw = self.current.copy()
                    del raw[field]
                    if field == "balance_minor":
                        raw["balance_cents"] = _CENTS
                    session = self._observe(path, raw)
                    self.assertTrue(session.logged_in and session.balance_minor is None)

    def test_bad_owner_clocks_and_denials_cannot_supply_money(self):
        for path in self.paths:
            for case, change in (
                ("owner", {"bookmaker": "NikeSK"}), ("missing_owner", {}),
                ("stale", {"checked_at": self.now - 3600}), ("invalid", {"checked_at": True}),
                ("mismatch", {"observed_at": self.now - 1}), ("last", {"last_checked_at": self.now - 1}),
                ("denied", {"gate_kind": "captcha"}), ("unhealthy", {"healthy": False}),
            ):
                with self.subTest(path=path, case=case):
                    raw = {**self.current, **change}
                    if case == "missing_owner":
                        del raw["bookmaker"]
                    session = self._observe(path, raw, seed=False)
                    self.assertTrue(session.balance_minor is None)
                    self.assertEqual(session.logged_in, path == "relogin" and case == "missing_owner")
        for change in ({"checked_at": self.now - 3600}, {"checked_at": self.now + 1},
                       {"observed_at": self.now - 1}, {"checked_at": None}, {"logged_in": False}):
            with self.subTest(field=next(iter(change))):
                self.assertTrue(_parse_balance_minor({**self.current, **change}, self.now) is None)

    def test_cycle_start_cannot_substitute_for_the_current_read(self):
        for path in ("keepalive", "relogin"):
            with self.subTest(path=path):
                session = self._observe(path, self.current, delay=2)
                self.assertTrue(session.logged_in and session.balance_minor is None)
                session = self._observe(path, dict(self.current, checked_at=self.now + 2), delay=2)
                self.assertTrue(session.logged_in and session.balance_minor == _CENTS)

    def test_relogin_failure_diagnostics_are_not_cash_proof(self):
        for field, value in (("auto_relogin_status", "failed"), ("auto_relogin_reason", "login_failed")):
            with self.subTest(field=field):
                session = self._observe("relogin", dict(self.current, **{field: value}))
                self.assertTrue(session.logged_in and session.balance_minor is None)

    def test_current_helper_aliases_are_bound_to_source_action_and_observation(self):
        cells = {"#user-box .money": [FakeElement(text=_CASH)], "div#user-box": [FakeElement()]}
        url = PROBE_URLS[self.book]
        driver = fx._FakeCdpDriver(url, cells)
        driver.eval_json_readonly = lambda expr: {"gateKind": None, "gateReason": "ok"}
        with patch.object(relogin.time, "time", return_value=self.now):
            snap = relogin.inspect_session_dom(driver, self.book, {"status": 200, "url": url})
        self.assertTrue(snap["logged_in"] and snap["balance_minor"] == _CENTS)
        with patch.object(relogin, "_initial_session", return_value=snap):
            replies = {"keepalive": relogin.run_session_keepalive(driver, self.book),
                       "relogin": relogin.run_autofill_relogin(driver, self.book)}
        for source, reply in replies.items():
            for path in (*self.paths, "fallback"):
                with self.subTest(source=source, path=path):
                    session = self._observe(path, reply)
                    self.assertTrue(session.logged_in)
                    self.assertTrue(session.balance_minor == (_CENTS if source == path else None))
            for field in ("schema", "action", "observed_at", "balance_eur", "balance_display"):
                with self.subTest(source=source, absent=field):
                    raw = reply.copy()
                    del raw[field]
                    session = self._observe(source, raw)
                    self.assertTrue(session.logged_in and session.balance_minor is None)
            for field, value in (("balance_display", _OTHER), ("balance_eur", _NUMBER),
                                 ("currency", "USD"), ("balance_cents", _CENTS), ("mode", "report")):
                with self.subTest(source=source, conflict=field):
                    session = self._observe(source, dict(reply, **{field: value}))
                    self.assertTrue(session.logged_in and session.balance_minor is None)

    def test_finish_vnc_never_promotes_cli_display_even_for_a_current_probe(self):
        vnc = runpy.run_path(str(fx.SESSION_PROBE_PATH.parent / "vnc-login-profile"))
        for key, value in (("balance_eur", _NUMBER.replace(",", ".")), ("balance_cents", _CENTS),
                           ("balance_minor", _CENTS)):
            with self.subTest(source=key):
                report = dict(bookmaker=self.book, logged_in=True, gate={"blocked": False, "kind": "none"},
                              observed_at=self.now, **{key: value})
                display = vnc["_evaluate_probe_report_session"](report, self.book)
                self.assertTrue(display["logged_in"] and display["balance_minor"] == _CENTS)
                raw = dict(display, schema=vnc["CHECK_SESSION_SCHEMA"], mode="probe", bookmaker=self.book,
                           ok=True, currency="EUR", checked_at=self.now, observed_at=self.now)
                session = self._observe("check", raw)
                self.assertTrue(session.logged_in and session.balance_minor is None)
