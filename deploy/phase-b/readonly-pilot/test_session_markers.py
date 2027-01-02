"""Focused edge tests for the five-book session-marker extension.

Covers ``_inspect_live_page_session`` in ``bin/phaseb-session-probe`` for Tipos,
TipsportSK, Synottip, Stake and MonacoBetSK: visible/hidden/mixed markers, wrong
origin, disabled or contradictory controls, decoy wallet/odds text, and MonacoBet
frame discipline (top-level proof only; challenges in any frame block).
Pure Python stdlib (Python 3.11+). Zero network, zero subprocess, zero secrets.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

PILOT_DIR = Path(__file__).resolve().parent
SESSION_PROBE_CLI = PILOT_DIR / "bin" / "phaseb-session-probe"

GUEST_LOGIN_SEL = 'a[href*="prihlas" i]'
GUEST_SIGNIN_SEL = 'a[href*="signin" i]'
LOGOUT_SEL = 'a[href*="logout" i]'
PASSWORD_SEL = 'input[type="password"]'
CAPTCHA_SEL = ".g-recaptcha"


def _load_probe_module():
    loader = importlib.machinery.SourceFileLoader("phaseb_session_probe_mod", str(SESSION_PROBE_CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = _load_probe_module()

TIPOS_URL = "https://tipkurz.etipos.sk/"
SYNOTTIP_URL = "https://sport.synottip.sk/"
TIPSPORT_URL = "https://www.tipsport.sk/"
STAKE_URL = "https://stake.com/"
MONACO_URL = "https://kurzy.monacobet.sk/kurzy"


class _Node:
    def __init__(self, *, text: str = "", visible: bool = True, disabled: bool = False, **attrs: str) -> None:
        self._attrs = attrs
        self._text = text
        self._visible = visible
        self._disabled = disabled

    def is_visible(self) -> bool:
        return self._visible

    def is_disabled(self) -> bool:
        return self._disabled

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, name: str):
        return self._attrs.get(name)


class _Locator:
    def __init__(self, nodes) -> None:
        self._nodes = list(nodes)

    def count(self) -> int:
        return len(self._nodes)

    def nth(self, index: int) -> "_Locator":
        if 0 <= index < len(self._nodes):
            return _Locator([self._nodes[index]])
        return _Locator([])

    @property
    def first(self) -> "_Locator":
        return self.nth(0)

    def is_visible(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_visible()

    def is_proven_hidden(self) -> bool:
        return bool(self._nodes) and getattr(self._nodes[0], "readable", True) and not self._nodes[0].is_visible()

    def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""

    def is_disabled(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_disabled()

    def get_attribute(self, name: str):
        return self._nodes[0].get_attribute(name) if self._nodes else None


class _OpaqueLocator:
    """Locator wrapper exposing no enabled/disabled evidence (must fail closed)."""

    def __init__(self, nodes) -> None:
        self._nodes = list(nodes)

    def count(self) -> int:
        return len(self._nodes)

    def nth(self, index: int) -> "_OpaqueLocator":
        if 0 <= index < len(self._nodes):
            return _OpaqueLocator([self._nodes[index]])
        return _OpaqueLocator([])

    @property
    def first(self) -> "_OpaqueLocator":
        return self.nth(0)

    def is_visible(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_visible()

    def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""


class _Page:
    def __init__(self, url: str, nodes: dict | None = None, *, title: str = "", body_text: str = "") -> None:
        self.url = url
        self._title = title
        self.frames: list = []
        self._nodes: dict = {"body": [_Node(text=body_text)]}
        self._nodes.update(nodes or {})

    def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _Locator:
        return _Locator(self._nodes.get(selector, ()))


def _report(page: _Page, bookmaker: str, url: str, status: int = 200) -> dict:
    return MOD._inspect_live_page_session(page, bookmaker, {"status": status, "url": url})


class TestFortunaHeaders(unittest.TestCase):
    def test_only_headers_with_login_evidence_count_towards_denial_limit(self):
        url = MOD.DEFAULT_SESSION_URLS["FortunaSK"]
        login = {"button#my-account-button": [_Node()]}
        sections = [_Node() for _ in range(MOD.MAX_SESSION_NODES + 1)]
        denied = _Node(**{"data-logged-in": " FaLSe "})
        for expected, headers, extra in (
            ("logged_in", [], login),
            ("needs_attention", [], {}),
            ("needs_attention", [denied], login),
            ("needs_attention", [_Node(**{"data-logged-in": "true"})] * len(sections), login),
            ("needs_attention", [], {**login, "button#login-btn": [_Node()]}),
            ("needs_attention", [], {**login, '[data-logged-in="false" i]': [_Node()]}),
            ("needs_attention", [], {**login, CAPTCHA_SEL: [_Node()]}),
            ("logged_out", [], {"button#login-btn": [_Node()]}),
        ):
            with self.subTest(expected=expected, flags=len(headers), selectors=list(extra)):
                page = _Page(url, {**extra, "header": sections + headers, "header[data-logged-in]": headers})
                result = _report(page, "FortunaSK", url)
                self.assertEqual(result["status"], expected)
                self.assertIsNone(result["metadata"]["balance_minor"])

    def test_unreadable_login_evidence_still_blocks(self):
        url = MOD.DEFAULT_SESSION_URLS["FortunaSK"]
        page = _Page(url, {"button#my-account-button": [_Node()]})

        def query(selector):
            if selector == "header[data-logged-in]":
                raise RuntimeError("unreadable")
            return []

        page.session_nodes = query
        self.assertEqual(_report(page, "FortunaSK", url)["status"], "needs_attention")


class TestFiveBookSessionMarkers(unittest.TestCase):
    def test_denial_foreign_origin_and_challenge_never_prove_guest(self):
        for book in ("FortunaSK", "NikeSK", "Tipos"):
            url = MOD.DEFAULT_SESSION_URLS[book]
            for dest, code in ((url, 418), (url, 302), ("https://other.invalid/login", 200),
                               (url + "/challenge", 200)):
                page = _Page(dest, {PASSWORD_SEL: [_Node()]})
                rep = _report(page, book, dest, code)
                self.assertEqual(rep["status"], "needs_attention")
                self.assertFalse(rep["guest_detected"] or rep["logged_in"])
            page = _Page(url, {PASSWORD_SEL: [_Node()]})
            rep = MOD._inspect_live_page_session(page, book, {
                "status": 200, "url": url, "redirect_chain": [{"location": "https://other.invalid/login"}],
            })
            self.assertTrue(rep["gate"]["blocked"])

    def test_logout_rg_redirect_beats_guest_markers(self) -> None:
        page = _Page(TIPOS_URL, {'input[type="password"]': [_Node()]})
        report = MOD._inspect_live_page_session(page, "Tipos", {
            "status": 200, "url": TIPOS_URL, "redirect_chain": [{"location": "/logout-rg"}],
        })
        self.assertEqual(report["gate"]["kind"], "logout_rg")
        self.assertFalse(report["guest_detected"])
        self.assertEqual(report["status"], "needs_attention")

    def test_logout_control_visible_proves_logged_in_without_balance(self) -> None:
        page = _Page(TIPOS_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertTrue(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_in")
        self.assertEqual(rep["reason"], "probe_authenticated")
        self.assertTrue(rep["metadata"]["auth_markers"])
        self.assertIsNone(rep["metadata"]["balance_minor"])

    def test_tipos_sms_navigation_is_not_a_challenge_but_otp_wins(self) -> None:
        nav = 'SMS tipovanie SMS klub Doba prihlásenia: 00h 15m Môj účet Odhlásiť sa'
        nodes = {LOGOUT_SEL: [_Node(text='Odhlásiť sa', href='/logout')]}
        def inspect_page(extra, text):
            return _report(_Page(TIPOS_URL, nodes | extra, body_text=nav + text), 'Tipos', TIPOS_URL)
        self.assertTrue(inspect_page({}, '')['logged_in'])
        otp = 'input[autocomplete="one-time-code"]'
        for report in (inspect_page({otp: [_Node()]}, ''), inspect_page({}, ' Overovací kód')):
            self.assertFalse(report['logged_in'])
            self.assertEqual(report['gate']['kind'], 'challenge_2fa')

    def test_tipos_security_menu_is_not_an_otp_prompt(self) -> None:
        label = "Dvojfaktorové overenie"
        menu = 'nav a[href], [role="navigation"] a[href]'
        nodes = {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")], menu: [_Node(text=label)]}
        def inspect(text=label, title="", extra=None):
            page = _Page(TIPOS_URL + "?private=hidden", nodes | (extra or {}), body_text=text, title=title)
            return _report(page, "Tipos", TIPOS_URL)
        self.assertTrue(inspect()["logged_in"])
        for rep in (inspect(title=label), inspect(label + "\\n" + label),
                    inspect(label + " Overovací kód"), inspect(extra={menu: [_Node(text=label, visible=False)]}),
                    inspect(extra={'input[autocomplete="one-time-code"]': [_Node()]})):
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["gate"]["kind"], "challenge_2fa")
            self.assertRegex(rep["gate"]["rule"], r"^tipkurz\.etipos\.sk:(body|title|selector):[0-9]+$")
            self.assertNotIn("hidden", str(rep["gate"]))

    def test_tipos_hidden_login_template_is_not_an_active_challenge(self) -> None:
        marker = "Zadajte overovací kód"
        form = "header.header .header__login-form .login-form#header__login-form__container"
        account = 'header.header .top-row__desktop-buttons a.header__btn--secondary[href="#"]'
        timer = 'header.header .top-row__desktop-buttons .user-information__logged-in-time'
        nodes = {account: [_Node(text="Môj účet")], timer: [_Node(text="Doba prihlásenia: 00h 15m")],
                 form: [_Node(text=marker, visible=False)], PASSWORD_SEL: [_Node(visible=False)]}

        class Page(_Page):
            def locator(self, selector):
                loc = super().locator(selector)
                if selector == form:
                    loc._resolve_single_node_id = lambda: 23
                return loc

            def _send(self, method, params):
                if method != "CSS.getComputedStyleForNode" or params != {"nodeId": 23}:
                    raise AssertionError(method)
                return {"computedStyle": [{"name": "display", "value": self.display}]}

        def check(extra=None, text=marker, title="", display="none"):
            page = Page(TIPOS_URL, nodes | (extra or {}), body_text=text, title=title)
            page.display = display
            return _report(page, "Tipos", TIPOS_URL)

        self.assertEqual(check()["status"], "logged_in")
        for extra in ({account: []}, {timer: []}, {account: [_Node(text="Môj účet", disabled=True)]},
                      {timer: [_Node(text="Doba prihlásenia:")]}, {timer: [_Node(text="Doba prihlásenia: 00h 00m", visible=False)]}):
            self.assertEqual(check(extra)["reason"], "probe_inconclusive")
        for rep in (check(display="block"), check(display=""), check(title=marker),
                    check({form: []}), check(text=marker + " " * 4100 + marker),
                    check({'input[autocomplete="one-time-code"]': [_Node()]})):
            self.assertEqual(rep["gate"]["kind"], "challenge_2fa")
            self.assertFalse(rep["logged_in"])
        self.assertEqual(check({PASSWORD_SEL: [_Node()]})["reason"], "conflicting_session")
        self.assertEqual(check({GUEST_LOGIN_SEL: [_Node(text="Prihlásiť sa")]})["reason"], "conflicting_session")
        self.assertEqual(check({CAPTCHA_SEL: [_Node()]})["gate"]["kind"], "captcha")
        page = Page(TIPOS_URL, nodes, body_text=marker)
        def detached(*args):
            raise RuntimeError("detached")
        page._send = detached
        self.assertEqual(_report(page, "Tipos", TIPOS_URL)["reason"], "probe_inconclusive")

    def test_prihlasenie_and_real_logout_conflict_but_newsletter_is_ignored(self) -> None:
        for label in ("Prihlásenie", "Prihlásenie sa"):
            for sel, href in (('a[href*="odhlas" i]', "/newsletter/odhlasenie"), (LOGOUT_SEL, "/logout")):
                with self.subTest(label=label, href=href):
                    page = _Page(TIPOS_URL, {
                        GUEST_LOGIN_SEL: [_Node(text=label, href="/prihlasenie")],
                        sel: [_Node(text="Odhlásenie", href=href)],
                    })
                    rep = _report(page, "Tipos", TIPOS_URL)
                    self.assertEqual(rep["status"], "needs_attention" if sel == LOGOUT_SEL else "logged_out")
                    self.assertEqual(rep["guest_detected"], sel != LOGOUT_SEL)
                    self.assertFalse(rep["logged_in"])

    def test_unrelated_or_ambiguous_logout_is_not_session_proof(self) -> None:
        for attrs in (
            {"href": "/newsletter/odhlasenie"}, {"href": "/newsletter/logout"},
            {"href": "/logout?type=newsletter"}, {"href": "https://other.invalid/logout"},
            {"href": "/logout", "title": "Newsletter"}, {"href": "/logout", "aria-label": "Prihlásenie"},
            {"href": "/logout", "disabled": "false"}, {"data-testid": "newsletter-logout"}, {},
        ):
            with self.subTest(attrs=attrs):
                node = _Node(text="Odhlásenie", **attrs)
                page = _Page(SYNOTTIP_URL, {LOGOUT_SEL: [node], 'a[href*="odhlas" i]': [node]})
                rep = _report(page, "Synottip", SYNOTTIP_URL)
                self.assertEqual(rep["reason"], "probe_inconclusive")
                self.assertFalse(rep["metadata"]["auth_markers"])
                self.assertFalse(rep["guest_detected"])

    def test_account_scoped_button_and_same_origin_logout(self) -> None:
        for sel, attrs in (
            ('a[data-testid*="logout" i], button[data-testid*="logout" i]', {"data-testid": "account-logout"}),
            (LOGOUT_SEL, {"href": TIPSPORT_URL + "account/logout"}),
        ):
            page = _Page(TIPSPORT_URL, {sel: [_Node(text="Odhlásiť sa", **attrs)]})
            self.assertTrue(_report(page, "TipsportSK", TIPSPORT_URL)["logged_in"])

    def test_loopback_requires_explicit_offline_mode_at_input_and_after_navigation(self) -> None:
        for url in ("http://127.0.0.1:8000/", "http://localhost/", "http://[::1]/"):
            with self.subTest(url=url):
                with self.assertRaises(MOD.SessionProbeFailure):
                    MOD._validate_target_url(url, offline_fixture=False)
                self.assertEqual(MOD._validate_target_url(url, offline_fixture=True), url)
                page = _Page(url, {LOGOUT_SEL: [_Node(text="Log out", href="/logout")]})
                for nav_url in (url, STAKE_URL):
                    self.assertEqual(_report(page, "Stake", nav_url)["gate"]["kind"], "unexpected_origin")
                rep = MOD._inspect_live_page_session(page, "Stake", {"status": 200, "url": url}, offline_fixture=True)
                self.assertTrue(rep["logged_in"])
        page = _Page(STAKE_URL, {LOGOUT_SEL: [_Node(text="Log out", href="/logout")]})
        rep = MOD._inspect_live_page_session(page, "Stake", {"status": 200, "url": STAKE_URL}, offline_fixture=True)
        self.assertEqual(rep["gate"]["kind"], "unexpected_origin")

    def test_detached_control_or_challenge_frame_never_proves_login(self) -> None:
        def detached(*args):
            raise RuntimeError("detached node: private page data")

        for what in ("guest", "logout", "frame"):
            with self.subTest(what=what):
                logout = _Node(text="Log out", href="/logout")
                page = _Page(MONACO_URL, {LOGOUT_SEL: [logout]})
                if what == "frame":
                    frame = _Page("https://ibet-monaco.dualsoft.bet/")
                    frame.locator = detached
                    page.frames = [page, frame]
                elif what == "guest":
                    guest = _Node(text="Prihlásenie")
                    guest.is_visible = detached
                    page._nodes[GUEST_LOGIN_SEL] = [guest]
                else:
                    logout.get_attribute = detached
                rep = _report(page, "MonacoBetSK", MONACO_URL)
                self.assertEqual(rep["status"], "needs_attention")
                self.assertFalse(rep["logged_in"])
                self.assertNotIn("private page data", str(rep))

    def test_challenge_outranks_login_redirect_and_guest(self) -> None:
        url = TIPSPORT_URL + "login"
        page = _Page(url, {GUEST_LOGIN_SEL: [_Node(text="Prihlásenie")]}, title="Just a moment")
        for code, kind in ((200, "cloudflare_waf"), (403, "http_403_forbidden")):
            rep = _report(page, "TipsportSK", url, code)
            self.assertEqual(rep["gate"]["kind"], kind)
            self.assertTrue(rep["gate"]["blocked"])
            self.assertFalse(rep["guest_detected"])

    def test_hidden_logout_is_inconclusive(self) -> None:
        page = _Page(SYNOTTIP_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout", visible=False)]})
        rep = _report(page, "Synottip", SYNOTTIP_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_disabled_logout_is_inconclusive(self) -> None:
        page = _Page(STAKE_URL, {LOGOUT_SEL: [_Node(text="Log out", href="/logout", disabled=True)]})
        rep = _report(page, "Stake", STAKE_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_aria_disabled_logout_is_inconclusive(self) -> None:
        node = _Node(text="Log out", href="/logout", **{"aria-disabled": "true"})
        page = _Page(STAKE_URL, {LOGOUT_SEL: [node]})
        rep = _report(page, "Stake", STAKE_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_opaque_locator_without_enabled_evidence_fails_closed(self) -> None:
        page = _Page(TIPOS_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        page.locator = lambda sel: _OpaqueLocator(page._nodes.get(sel, ()))
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_visible_login_control_is_guest(self) -> None:
        page = _Page(TIPOS_URL, {GUEST_LOGIN_SEL: [_Node(text="Prihlásiť")]})
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_out")
        self.assertTrue(rep["guest_detected"])

    def test_mixed_guest_and_positive_is_never_success(self) -> None:
        page = _Page(STAKE_URL, {
            GUEST_SIGNIN_SEL: [_Node(text="Sign In")],
            LOGOUT_SEL: [_Node(text="Sign Out", href="/logout")],
        })
        rep = _report(page, "Stake", STAKE_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertFalse(rep["guest_detected"])

    def test_visible_password_plus_logout_is_never_success(self) -> None:
        page = _Page(SYNOTTIP_URL, {
            PASSWORD_SEL: [_Node()],
            LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")],
        })
        rep = _report(page, "Synottip", SYNOTTIP_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertFalse(rep["guest_detected"])

    def test_wrong_origin_never_counts_logout(self) -> None:
        page = _Page("https://evil.example/", {LOGOUT_SEL: [_Node(text="Log out", href="/logout")]})
        rep = _report(page, "Stake", "https://evil.example/")
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertTrue(rep["gate"]["blocked"])
        self.assertEqual(rep["gate"]["kind"], "unexpected_origin")

    def test_login_text_only_in_body_is_not_proof(self) -> None:
        page = _Page(TIPOS_URL, {}, body_text="Prihlásiť Odhlásiť 12,50 €")
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertIsNone(rep["metadata"]["balance_minor"])

    def test_control_with_unexpected_label_is_not_proof(self) -> None:
        page = _Page(TIPOS_URL, {LOGOUT_SEL: [_Node(text="Nastavenia 12,50 €", href="/logout")]})
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_tipsport_login_plus_registration_is_guest(self) -> None:
        reg_sel = MOD.TIPSPORT_REGISTRATION_CONTROLS[0]
        page = _Page(TIPSPORT_URL, {
            GUEST_LOGIN_SEL: [_Node(text="Prihlásiť")],
            reg_sel: [_Node(text="Registrácia")],
        })
        rep = _report(page, "TipsportSK", TIPSPORT_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_out")
        self.assertIn(reg_sel, rep["metadata"]["guest_markers"])

    def test_tipsport_error_title_blocks(self) -> None:
        page = _Page(TIPSPORT_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]}, title="Tipsport.sk | Chyba")
        rep = _report(page, "TipsportSK", TIPSPORT_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertTrue(rep["gate"]["blocked"])

    def test_http_403_blocks(self) -> None:
        page = _Page(TIPSPORT_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        rep = _report(page, "TipsportSK", TIPSPORT_URL, status=403)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertTrue(rep["gate"]["blocked"])

    def test_monaco_top_level_logout_proves_logged_in(self) -> None:
        page = _Page(MONACO_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        frame = _Page("https://ibet-monaco.dualsoft.bet/")
        page.frames = [page, frame]
        rep = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertTrue(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_in")

    def test_monaco_logout_only_in_frame_never_counts(self) -> None:
        page = _Page(MONACO_URL, {})
        frame = _Page("https://ibet-monaco.dualsoft.bet/", {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        page.frames = [page, frame]
        rep = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_monaco_duplicate_frames_never_count(self) -> None:
        page = _Page(MONACO_URL, {})
        frame_one = _Page("https://ibet-monaco.dualsoft.bet/", {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        frame_two = _Page("https://ibet-monaco.dualsoft.bet/", {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        page.frames = [page, frame_one, frame_two]
        rep = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")

    def test_monaco_captcha_in_frame_blocks(self) -> None:
        page = _Page(MONACO_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        frame = _Page("https://ibet-monaco.dualsoft.bet/", {CAPTCHA_SEL: [_Node()]})
        page.frames = [page, frame]
        rep = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertTrue(rep["gate"]["blocked"])

    def test_no_proof_reports_needs_attention(self) -> None:
        page = _Page(SYNOTTIP_URL, {})
        rep = _report(page, "Synottip", SYNOTTIP_URL)
        self.assertFalse(rep["logged_in"])
        self.assertEqual(rep["status"], "needs_attention")
        self.assertFalse(rep["gate"]["blocked"])

    def test_probe_source_stays_zero_click_and_eval_free(self) -> None:
        src = SESSION_PROBE_CLI.read_text(encoding="utf-8")
        for token in (".click(", ".submit(", "dispatchEvent(", "javascript:", "Runtime.evaluate", "Runtime.callFunctionOn"):
            self.assertNotIn(token, src)

    def test_synottip_account_and_deposit_proves_logged_in_without_balance(self) -> None:
        acct_sel = 'a[data-test-role="menu__toggle menu__toggle--player"]'
        dep_sel = 'a[data-test-role="header--deposit"]'
        page = _Page(SYNOTTIP_URL, {
            acct_sel: [_Node(text="Môj účet")],
            dep_sel: [_Node(text="Vklad")],
        })
        rep = _report(page, "Synottip", SYNOTTIP_URL)
        self.assertTrue(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_in")
        self.assertEqual(rep["reason"], "probe_authenticated")
        self.assertIn("synottip:account_and_deposit", rep["metadata"]["auth_markers"])
        self.assertIsNone(rep["metadata"]["balance_minor"])
        self.assertIsNone(rep["metadata"]["balance_eur"])
        self.assertIsNone(rep["metadata"]["balance_display"])

    def test_synottip_missing_duplicate_wrong_label_or_disabled_fails_closed(self) -> None:
        acct_sel = 'a[data-test-role="menu__toggle menu__toggle--player"]'
        dep_sel = 'a[data-test-role="header--deposit"]'
        base = {acct_sel: [_Node(text="Môj účet")], dep_sel: [_Node(text="Vklad")]}
        cases = (
            ("missing_deposit", {dep_sel: []}),
            ("missing_account", {acct_sel: []}),
            ("duplicate_account", {acct_sel: [_Node(text="Môj účet"), _Node(text="Môj účet")]}),
            ("duplicate_deposit", {dep_sel: [_Node(text="Vklad"), _Node(text="Vklad")]}),
            ("wrong_account_label", {acct_sel: [_Node(text="Môj účet 12,50 €")]}),
            ("wrong_deposit_label", {dep_sel: [_Node(text="Bonus")]}),
            ("hidden_account", {acct_sel: [_Node(text="Môj účet", visible=False)]}),
            ("hidden_deposit", {dep_sel: [_Node(text="Vklad", visible=False)]}),
            ("disabled_account", {acct_sel: [_Node(text="Môj účet", disabled=True)]}),
            ("disabled_deposit", {dep_sel: [_Node(text="Vklad", disabled=True)]}),
            ("aria_disabled_account", {acct_sel: [_Node(text="Môj účet", **{"aria-disabled": "true"})]}),
            ("aria_disabled_deposit", {dep_sel: [_Node(text="Vklad", **{"aria-disabled": "true"})]}),
        )
        for name, override in cases:
            with self.subTest(case=name):
                rep = _report(_Page(SYNOTTIP_URL, base | override), "Synottip", SYNOTTIP_URL)
                self.assertFalse(rep["logged_in"])
                self.assertEqual(rep["status"], "needs_attention")
                self.assertEqual(rep["reason"], "probe_inconclusive")
        with self.subTest(case="opaque_locator"):
            page = _Page(SYNOTTIP_URL, dict(base))
            page.locator = lambda sel: _OpaqueLocator(page._nodes.get(sel, ()))
            rep = _report(page, "Synottip", SYNOTTIP_URL)
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["reason"], "probe_inconclusive")
        with self.subTest(case="non_sport_host"):
            rep = _report(_Page("https://www.synottip.sk/", dict(base)), "Synottip", "https://www.synottip.sk/")
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["reason"], "probe_inconclusive")

    def test_synottip_guest_and_password_conflict_with_account(self) -> None:
        acct_sel = 'a[data-test-role="menu__toggle menu__toggle--player"]'
        dep_sel = 'a[data-test-role="header--deposit"]'
        base = {acct_sel: [_Node(text="Môj účet")], dep_sel: [_Node(text="Vklad")]}
        for extra in ({GUEST_LOGIN_SEL: [_Node(text="Prihlásiť sa")]}, {PASSWORD_SEL: [_Node()]}):
            rep = _report(_Page(SYNOTTIP_URL, base | extra), "Synottip", SYNOTTIP_URL)
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["status"], "needs_attention")
            self.assertFalse(rep["guest_detected"])

    def test_monacobet_account_user_icon_proves_logged_in_without_reading_balance(self) -> None:
        acct_sel = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]'
        icon_sel = acct_sel + ' .monacobet-icon--user'

        class _NoTextNode(_Node):
            def inner_text(self) -> str:
                raise AssertionError("MonacoBetSK account/icon inner_text must never be read")

        page = _Page(MONACO_URL, {
            acct_sel: [_NoTextNode()],
            icon_sel: [_NoTextNode()],
        })
        page.frames = [page, _Page("https://ibet-monaco.dualsoft.bet/")]
        rep = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertTrue(rep["logged_in"])
        self.assertEqual(rep["status"], "logged_in")
        self.assertEqual(rep["reason"], "probe_authenticated")
        self.assertEqual(rep["metadata"]["auth_markers"], ["monacobet:account_user_icon"])
        self.assertIsNone(rep["metadata"]["balance_minor"])
        self.assertIsNone(rep["metadata"]["balance_eur"])
        self.assertIsNone(rep["metadata"]["balance_display"])

    def test_monacobet_missing_duplicate_disabled_hidden_or_iframe_only_fails_closed(self) -> None:
        acct_sel = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]'
        icon_sel = acct_sel + ' .monacobet-icon--user'
        base = {acct_sel: [_Node(text="123,45 €")], icon_sel: [_Node()]}
        cases = (
            ("missing_icon", {icon_sel: []}),
            ("missing_account", {acct_sel: []}),
            ("duplicate_account", {acct_sel: [_Node(), _Node()]}),
            ("duplicate_icon", {icon_sel: [_Node(), _Node()]}),
            ("hidden_account", {acct_sel: [_Node(visible=False)]}),
            ("hidden_icon", {icon_sel: [_Node(visible=False)]}),
            ("disabled_account", {acct_sel: [_Node(disabled=True)]}),
            ("aria_disabled_account", {acct_sel: [_Node(**{"aria-disabled": "true"})]}),
        )
        for name, override in cases:
            with self.subTest(case=name):
                rep = _report(_Page(MONACO_URL, base | override), "MonacoBetSK", MONACO_URL)
                self.assertFalse(rep["logged_in"])
                self.assertEqual(rep["reason"], "probe_inconclusive")
                self.assertNotIn("123,45", str(rep))
        with self.subTest(case="opaque_locator"):
            page = _Page(MONACO_URL, dict(base))
            page.locator = lambda sel: _OpaqueLocator(page._nodes.get(sel, ()))
            rep = _report(page, "MonacoBetSK", MONACO_URL)
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["reason"], "probe_inconclusive")
        with self.subTest(case="iframe_only"):
            page = _Page(MONACO_URL, {})
            page.frames = [page, _Page("https://ibet-monaco.dualsoft.bet/", dict(base))]
            rep = _report(page, "MonacoBetSK", MONACO_URL)
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["reason"], "probe_inconclusive")
        with self.subTest(case="wrong_origin"):
            rep = _report(_Page("https://evil.example/kurzy", dict(base)), "MonacoBetSK", "https://evil.example/kurzy")
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["gate"]["kind"], "unexpected_origin")

    def test_monacobet_guest_password_and_iframe_challenges_block(self) -> None:
        acct_sel = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]'
        icon_sel = acct_sel + ' .monacobet-icon--user'
        base = {acct_sel: [_Node()], icon_sel: [_Node()]}
        for extra in ({GUEST_LOGIN_SEL: [_Node(text="Prihlásiť sa")]}, {PASSWORD_SEL: [_Node()]}):
            rep = _report(_Page(MONACO_URL, base | extra), "MonacoBetSK", MONACO_URL)
            self.assertFalse(rep["logged_in"])
            self.assertEqual(rep["status"], "needs_attention")
            self.assertFalse(rep["guest_detected"])
        for chal_sel, kind in (("#challenge-form", "cloudflare_waf"), (CAPTCHA_SEL, "captcha"),
                               ('input[autocomplete="one-time-code"]', "challenge_2fa")):
            with self.subTest(gate=kind):
                page = _Page(MONACO_URL, dict(base))
                page.frames = [page, _Page("https://ibet-monaco.dualsoft.bet/", {chal_sel: [_Node()]})]
                rep = _report(page, "MonacoBetSK", MONACO_URL)
                self.assertFalse(rep["logged_in"])
                self.assertTrue(rep["gate"]["blocked"])
                self.assertEqual(rep["gate"]["kind"], kind)

    def test_tipsport_403_and_stake_login_link_stay_fail_closed(self) -> None:
        ts_page = _Page(TIPSPORT_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]},
                        title="Tipsport.sk | Chyba")
        rep_403 = _report(ts_page, "TipsportSK", TIPSPORT_URL, status=403)
        self.assertFalse(rep_403["logged_in"])
        self.assertTrue(rep_403["gate"]["blocked"])
        self.assertEqual(rep_403["gate"]["kind"], "http_403_forbidden")
        rep_200 = _report(ts_page, "TipsportSK", TIPSPORT_URL, status=200)
        self.assertFalse(rep_200["logged_in"])
        self.assertTrue(rep_200["gate"]["blocked"])
        # R34c: HTTP 200 without any gate is Tipsport's own error page: still blocked, but not a WAF verdict.
        self.assertEqual(rep_200["gate"]["kind"], "site_error_page")

        stake_login = 'a[data-testid*="login" i], button[data-testid*="login" i]'
        stake_page = _Page(STAKE_URL, {
            stake_login: [_Node(text="Sign In", **{"data-testid": "login-link"})],
            'button[data-testid="register-link"]': [_Node(text="Register", **{"data-testid": "register-link"})],
            LOGOUT_SEL: [_Node(text="Sign Out", href="/logout")],
        })
        stake_rep = _report(stake_page, "Stake", STAKE_URL, status=200)
        self.assertFalse(stake_rep["logged_in"])
        self.assertEqual(stake_rep["status"], "needs_attention")
        self.assertFalse(stake_rep["guest_detected"])

    def test_error_title_never_hides_a_real_gate(self) -> None:
        def body(text):
            return {"body": [_Node(text=text)]}

        cases = [({sel: [_Node()]}, "cloudflare_waf") for sel in MOD.WAF_SELECTORS]
        cases += [({sel: [_Node()]}, "captcha") for sel in MOD.CAPTCHA_SELECTORS]
        cases += [({sel: [_Node()]}, "challenge_2fa") for sel in MOD.TWOFA_SELECTORS]
        cases += [(body(m), "cloudflare_waf") for m in MOD.WAF_TEXT_MARKERS]
        cases += [(body(m), "challenge_2fa") for m in MOD.TWOFA_TEXT_MARKERS]
        cases += [(body(m), "maintenance") for m in MOD.MAINTENANCE_TEXT_MARKERS]
        cases += [(body(m), "geo_block") for m in MOD.GEOBLOCK_TEXT_MARKERS]
        for nodes, kind in cases:
            with self.subTest(kind=kind, nodes=list(nodes)):
                rep = _report(_Page(TIPSPORT_URL, nodes, title="Tipsport.sk | Chyba"), "TipsportSK", TIPSPORT_URL, status=200)
                self.assertEqual((rep["gate"]["blocked"], rep["gate"]["kind"]), (True, kind))

    def test_failed_navigation_can_prove_a_block_but_never_a_login(self):
        auth = {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]}
        self.assertTrue(_report(_Page(TIPSPORT_URL, auth), "TipsportSK", TIPSPORT_URL)["logged_in"])
        for meta in ({"status": None}, {"status": 200, "loading_failed": True},
                     {"status": 200, "error_text": "boundary_canary"}, {"status": 503}):
            for nodes, expected in (({}, None), ({CAPTCHA_SEL: [_Node()]}, "captcha"),
                                    ({MOD.TWOFA_SELECTORS[0]: [_Node()]}, "challenge_2fa"),
                                    ({MOD.WAF_SELECTORS[0]: [_Node(visible=False)]}, "cloudflare_waf"),
                                    ({"body": [_Node(text=MOD.MAINTENANCE_TEXT_MARKERS[0])]}, "maintenance"),
                                    ({"body": [_Node(text=MOD.GEOBLOCK_TEXT_MARKERS[0])]}, "geo_block")):
                with self.subTest(meta=tuple(meta), status=meta["status"], expected=expected):
                    page = _Page(TIPSPORT_URL, {**auth, **nodes})
                    result = MOD._inspect_live_page_session(page, "TipsportSK", {"url": TIPSPORT_URL, **meta})
                    self.assertFalse(result["logged_in"])
                    self.assertNotIn("boundary_canary", str(result))
                    self.assertEqual(bool(result["gate"].get("transient")), expected is None)
                    if expected:
                        self.assertEqual(result["gate"]["kind"], expected)

    def test_transient_load_failure_and_5xx_are_distinct_from_unexpected_html(self) -> None:
        page = _Page(SYNOTTIP_URL, {})
        for http_code in (500, 502, 503, 504):
            with self.subTest(http_status=http_code):
                rep = MOD._inspect_live_page_session(page, "Synottip", {"status": http_code, "url": SYNOTTIP_URL})
                self.assertFalse(rep["logged_in"])
                self.assertEqual(rep["status"], "needs_attention")
                self.assertEqual(rep["reason"], "transient_load_failure")
                self.assertTrue(rep["gate"]["blocked"])
                self.assertEqual(rep["gate"]["kind"], "http_5xx")
                self.assertEqual(rep["gate"]["reason"], f"http_{http_code}")
                self.assertTrue(rep["gate"].get("transient"))

        for nodes, title, kind in (({}, "Just a moment...", "cloudflare_waf"),
                                   ({CAPTCHA_SEL: [_Node()]}, "", "captcha")):
            with self.subTest(challenge_on_503=kind):
                rep = MOD._inspect_live_page_session(
                    _Page(SYNOTTIP_URL, nodes, title=title), "Synottip", {"status": 503, "url": SYNOTTIP_URL})
                self.assertEqual(rep["gate"]["kind"], kind)
                self.assertFalse(rep["gate"].get("transient"))
        for sel in MOD.WAF_SELECTORS:
            with self.subTest(hidden_marker_on_503=sel):
                rep = MOD._inspect_live_page_session(
                    _Page(SYNOTTIP_URL, {sel: [_Node(visible=False)]}), "Synottip", {"status": 503, "url": SYNOTTIP_URL})
                self.assertEqual(rep["gate"]["kind"], "cloudflare_waf")
        rep = MOD._inspect_live_page_session(page, "Synottip", {
            "status": 503, "url": SYNOTTIP_URL, "redirect_chain": [{"location": "/logout-rg"}]})
        self.assertEqual(rep["gate"]["kind"], "logout_rg")

        for meta in (
            {"status": None, "url": SYNOTTIP_URL},
            {"status": 200, "url": SYNOTTIP_URL, "loading_failed": True},
            {"status": 200, "url": SYNOTTIP_URL, "error_text": "net::ERR_CONNECTION_RESET"},
        ):
            with self.subTest(nav_meta=meta):
                rep = MOD._inspect_live_page_session(page, "Synottip", meta)
                self.assertFalse(rep["logged_in"])
                self.assertEqual(rep["status"], "needs_attention")
                self.assertEqual(rep["reason"], "transient_load_failure")
                self.assertTrue(rep["gate"]["blocked"])
                self.assertEqual(rep["gate"]["kind"], "main_document_load_failed")
                self.assertEqual(rep["gate"]["reason"], "main_document_load_failed")
                self.assertTrue(rep["gate"].get("transient"))

        # Auth/WAF HTTP errors stay non-transient fail-closed gates.
        for http_code, kind in (
            (401, "http_401_unauthorized"),
            (403, "http_403_forbidden"),
            (407, "http_407_proxy_auth"),
            (429, "http_429_rate_limit"),
        ):
            with self.subTest(http_status=http_code):
                rep = MOD._inspect_live_page_session(page, "TipsportSK", {"status": http_code, "url": TIPSPORT_URL})
                self.assertFalse(rep["logged_in"])
                self.assertEqual(rep["gate"]["kind"], kind)
                self.assertNotIn("transient", rep["gate"])

    def test_synottip_visible_password_and_monaco_dormant_password(self) -> None:
        syn_page = _Page(SYNOTTIP_URL, {
            PASSWORD_SEL: [_Node(visible=True)],
            'a[data-test-role*="login" i], button[data-test-role*="login" i]': [_Node(text="Prihlásiť")],
        })
        syn_rep = _report(syn_page, "Synottip", SYNOTTIP_URL, status=200)
        self.assertFalse(syn_rep["logged_in"])
        self.assertEqual(syn_rep["status"], "logged_out")
        self.assertTrue(syn_rep["gate"]["signals"]["has_login_input"])
        self.assertFalse(syn_rep["gate"]["signals"]["has_dormant_password_input"])

        mon_page = _Page(MONACO_URL, {
            PASSWORD_SEL: [_Node(visible=False)],
            'a[data-test-role*="login" i], button[data-test-role*="login" i]': [_Node(text="Prihlásiť sa")],
        })
        mon_rep = _report(mon_page, "MonacoBetSK", MONACO_URL, status=200)
        self.assertFalse(mon_rep["logged_in"])
        self.assertEqual(mon_rep["status"], "logged_out")
        self.assertFalse(mon_rep["gate"]["signals"]["has_login_input"])
        self.assertTrue(mon_rep["gate"]["signals"]["has_dormant_password_input"])

    def test_eur_balance_parsing_strict_formats_and_rejections(self) -> None:
        valid = (
            ("45,00 €", 4500, "45.00", "45.00 EUR"),
            ("45.50 EUR", 4550, "45.50", "45.50 EUR"),
            ("45,5 €", 4550, "45.50", "45.50 EUR"),
            ("100 €", 10000, "100.00", "100.00 EUR"),
            ("0,00 €", 0, "0.00", "0.00 EUR"),
            ("1 234,56 €", 123456, "1234.56", "1234.56 EUR"),
            ("1\u00a0234,56\u00a0€", 123456, "1234.56", "1234.56 EUR"),
            ("1.234,56 €", 123456, "1234.56", "1234.56 EUR"),
            ("1,234.56 EUR", 123456, "1234.56", "1234.56 EUR"),
            ("€ 12,34", 1234, "12.34", "12.34 EUR"),
            ("EUR\u00a098.76", 9876, "98.76", "98.76 EUR"),
            ("123 b. 45,67 €", 4567, "45.67", "45.67 EUR"),
        )
        for text, minor, eur, disp in valid:
            with self.subTest(valid=text):
                self.assertEqual(MOD._parse_eur_balance_from_text(text), (minor, eur, disp))
        invalid = (
            "",
            "123 b.",
            "1 234 b.",
            "EUR 123 b.",
            "2.15",
            "12,50",
            "100 euro",
            "-10,00 €",
            "\u221210,00 €",
            "- 10,00 €",
            "-€10,00",
            "€-10,00",
            "EUR -10.00",
            "Zostatok: -10,00 €",
            "12.3456 €",
            "1.234.56 €",
            "1,234,56 €",
        )
        for text in invalid:
            with self.subTest(invalid=text):
                self.assertEqual(MOD._parse_eur_balance_from_text(text), (None, None, None))

    def test_five_book_balance_extraction_only_when_logged_in_and_no_leaks(self) -> None:
        cases = (
            ("Tipos", TIPOS_URL, MOD.TIPOS_BALANCE_SELECTORS[0], "1 234,56 €", 123456, "1234.56"),
            ("Synottip", SYNOTTIP_URL, MOD.SYNOTTIP_BALANCE_SELECTORS[0], "123 b. 42,50 €", 4250, "42.50"),
            ("MonacoBetSK", MONACO_URL, MOD.MONACOBET_BALANCE_SELECTORS[0], "TestUser 88,25 €", 8825, "88.25"),
            ("TipsportSK", TIPSPORT_URL, MOD.TIPSPORT_BALANCE_SELECTORS[0], "1\u00a0050,10\u00a0€", 105010, "1050.10"),
            ("Stake", STAKE_URL, MOD.STAKE_BALANCE_SELECTORS[0], "€ 19.75", 1975, "19.75"),
        )
        for bk, url, bal_sel, bal_text, expected_minor, expected_eur in cases:
            with self.subTest(bookmaker=bk):
                logged_in_nodes = {
                    LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")],
                    bal_sel: [_Node(text=bal_text)],
                }
                if bk == "MonacoBetSK":
                    unbound = _report(_Page(url, logged_in_nodes), bk, url)
                    self.assertTrue(unbound["logged_in"])
                    for field in ("balance_minor", "balance_eur", "balance_display"):
                        self.assertTrue(unbound["metadata"][field] is None)
                    bal_text = bal_text.replace("TestUser ", "TestUser · Zostatok: ")
                    logged_in_nodes[bal_sel] = [_Node(text=bal_text)]
                    named = _report(_Page(url, logged_in_nodes), bk, url)
                    self.assertTrue(named["logged_in"])
                    for field in ("balance_minor", "balance_eur", "balance_display"):
                        self.assertTrue(named["metadata"][field] is None)
                    bal_text = bal_text.removeprefix("TestUser · ")
                    logged_in_nodes[bal_sel] = [_Node(text=bal_text)]
                rep = _report(_Page(url, logged_in_nodes), bk, url)
                self.assertTrue(rep["logged_in"])
                self.assertEqual(rep["metadata"]["balance_minor"], expected_minor)
                self.assertEqual(rep["metadata"]["balance_eur"], expected_eur)
                self.assertEqual(rep["metadata"]["balance_display"], f"{expected_eur} EUR")
                for field in (rep["reason"], rep["gate"], rep["metadata"]["auth_markers"], rep["metadata"]["guest_markers"]):
                    blob = str(field)
                    self.assertNotIn("TestUser", blob)
                    self.assertNotIn(bal_text, blob)
                    self.assertNotIn(expected_eur, blob)

                # Logged-out must never return balance even if selector text exists.
                guest_nodes = {
                    GUEST_LOGIN_SEL: [_Node(text="Prihlásiť sa")],
                    bal_sel: [_Node(text=bal_text)],
                }
                rep_out = _report(_Page(url, guest_nodes), bk, url)
                self.assertFalse(rep_out["logged_in"])
                self.assertIsNone(rep_out["metadata"]["balance_minor"])
                self.assertIsNone(rep_out["metadata"]["balance_eur"])
                self.assertIsNone(rep_out["metadata"]["balance_display"])

                # Needs-attention (inconclusive) must never return balance.
                rep_inc = _report(_Page(url, {bal_sel: [_Node(text=bal_text)]}), bk, url)
                self.assertEqual(rep_inc["status"], "needs_attention")
                self.assertIsNone(rep_inc["metadata"]["balance_minor"])

        # MonacoBetSK balance in DualSoft iframe only must never be extracted.
        page = _Page(MONACO_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")]})
        page.frames = [page, _Page("https://ibet-monaco.dualsoft.bet/", {MOD.MONACOBET_BALANCE_SELECTORS[0]: [_Node(text="99,00 €")]})]
        rep_frame = _report(page, "MonacoBetSK", MONACO_URL)
        self.assertTrue(rep_frame["logged_in"])
        self.assertIsNone(rep_frame["metadata"]["balance_minor"])

        # Locator exception during balance extraction must never fail logged_in.
        bad_node = _Node(text="10,00 €")
        def boom():
            raise RuntimeError("detached balance node")
        bad_node.inner_text = boom
        rep_err = _report(_Page(TIPOS_URL, {
            LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")],
            MOD.TIPOS_BALANCE_SELECTORS[0]: [bad_node],
        }), "Tipos", TIPOS_URL)
        self.assertTrue(rep_err["logged_in"])
        self.assertIsNone(rep_err["metadata"]["balance_minor"])
        self.assertNotIn("detached balance node", str(rep_err))

        # Synottip bonus points only -> balance_minor stays None while logged_in=True.
        rep_pts = _report(_Page(SYNOTTIP_URL, {
            LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")],
            MOD.SYNOTTIP_BALANCE_SELECTORS[0]: [_Node(text="123 b.")],
        }), "Synottip", SYNOTTIP_URL)
        self.assertTrue(rep_pts["logged_in"])
        self.assertIsNone(rep_pts["metadata"]["balance_minor"])


class TestWafMarkerDiagnostics(unittest.TestCase):
    """R35: a matched WAF selector marker is recorded by NAME and visibility.

    A visible or unknown-visibility marker stops hard; an invisible marker stays a
    stop unless the same read ends with positive login proof. Never page text or URL.
    """

    WAF_SEL = "#challenge-form"

    def test_visible_marker_stops_and_records_name_and_visibility(self) -> None:
        rep = _report(_Page(TIPOS_URL, {self.WAF_SEL: [_Node()]}), "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertTrue(rep["gate"]["blocked"])
        self.assertEqual(rep["gate"]["kind"], "cloudflare_waf")
        self.assertEqual(rep["gate"]["marker"], self.WAF_SEL)
        self.assertIs(rep["gate"]["marker_visible"], True)
        self.assertEqual(rep["gate"]["rule"], "waf:selector:0:visible")

    def test_invisible_marker_without_login_proof_stays_a_stop(self) -> None:
        page = _Page(TIPOS_URL, {
            GUEST_LOGIN_SEL: [_Node(text="Prihlásiť")],
            self.WAF_SEL: [_Node(visible=False)],
        })
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertTrue(rep["gate"]["blocked"])
        self.assertEqual(rep["gate"]["kind"], "cloudflare_waf")
        self.assertEqual(rep["gate"]["marker"], self.WAF_SEL)
        self.assertIs(rep["gate"]["marker_visible"], False)
        self.assertEqual(rep["gate"]["rule"], "waf:selector:0:hidden")
        self.assertEqual(rep["gate"]["markers"], [{"marker": self.WAF_SEL, "visible": False}])

    def test_invisible_marker_with_positive_login_proof_is_recorded_not_a_stop(self) -> None:
        page = _Page(TIPOS_URL, {
            LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")],
            self.WAF_SEL: [_Node(visible=False)],
        })
        rep = _report(page, "Tipos", TIPOS_URL)
        self.assertTrue(rep["logged_in"])
        self.assertFalse(rep["gate"]["blocked"])
        self.assertEqual(rep["gate"]["markers"], [{"marker": self.WAF_SEL, "visible": False}])
        self.assertEqual(rep["gate"]["rule"], "waf:selector:0:hidden")

    def test_hidden_marker_outranks_the_site_error_page(self) -> None:
        page = _Page(TIPSPORT_URL, {self.WAF_SEL: [_Node(visible=False)]}, title="Tipsport.sk | Chyba")
        rep = _report(page, "TipsportSK", TIPSPORT_URL)
        self.assertEqual((rep["logged_in"], rep["gate"]["kind"]), (False, "cloudflare_waf"))

    def test_login_proof_never_outweighs_an_unreadable_or_late_visible_marker(self) -> None:
        unreadable = _Node(visible=False)
        unreadable.readable = False
        for nodes in ([unreadable], [_Node(visible=False)] * 9 + [_Node()]):
            with self.subTest(nodes=len(nodes)):
                page = _Page(TIPOS_URL, {LOGOUT_SEL: [_Node(text="Odhlásiť sa", href="/logout")], self.WAF_SEL: nodes})
                rep = _report(page, "Tipos", TIPOS_URL)
                self.assertEqual((rep["logged_in"], rep["gate"]["kind"]), (False, "cloudflare_waf"))

    def test_real_locator_proves_hidden_only_on_readable_evidence(self) -> None:
        from surebet.execution.readers.cdp import CdpProtocolError, ReadOnlyCdpLocator

        def style(**kw):
            return {"computedStyle": [{"name": k, "value": v} for k, v in kw.items()]}

        for css, box, hidden in (
            (style(display="none"), CdpProtocolError("no box"), True),
            (style(display="block"), {"model": {"width": 0, "height": 0}}, True),
            (style(display="block"), {"model": {"width": 9, "height": 9}}, False),
            (style(display="block"), CdpProtocolError("no box"), False),
            (CdpProtocolError("gone"), {"model": {"width": 0, "height": 0}}, False),
            (style(display="block"), {}, False),
        ):
            with self.subTest(css=css, box=box):
                def send(method, _params, css=css, box=box):
                    reply = css if method.startswith("CSS.") else box
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                loc = ReadOnlyCdpLocator.__new__(ReadOnlyCdpLocator)
                loc._scope = type("Scope", (), {"_send": staticmethod(send)})()
                loc._resolve_single_node_id = lambda: 1
                self.assertIs(loc.is_proven_hidden(), hidden)

    def test_unknown_marker_visibility_stays_a_hard_stop(self) -> None:
        class _BoomNode(_Node):
            def is_visible(self) -> bool:
                raise RuntimeError("detached challenge node")

        rep = _report(_Page(TIPOS_URL, {self.WAF_SEL: [_BoomNode()]}), "Tipos", TIPOS_URL)
        self.assertFalse(rep["logged_in"])
        self.assertTrue(rep["gate"]["blocked"])
        self.assertEqual(rep["gate"]["kind"], "cloudflare_waf")
        self.assertEqual(rep["gate"]["marker"], self.WAF_SEL)
        self.assertIsNone(rep["gate"]["marker_visible"])
        self.assertEqual(rep["gate"]["rule"], "waf:selector:0:unknown")


if __name__ == "__main__":
    unittest.main()
