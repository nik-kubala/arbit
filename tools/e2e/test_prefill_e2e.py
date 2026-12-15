"""Comprehensive offline Chromium E2E test suite for all 6 bookmaker prefill & HUD flows.

Runs 100% offline & local against 6 independent ThreadingHTTPServer instances
bound strictly to 127.0.0.1:0 plus a local MockInspectorServer on 127.0.0.1:0.
Enforces double-walled network isolation:
  1. Chromium launched with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`.
  2. OfflineRouteBridge fulfills ONLY allowlisted mock hostnames from local
     127.0.0.1:<port> HTTP servers and aborts all other requests (route.continue_
     is never called).

Zero auto-betting: every mock bookmaker page embeds submit/place-bet click traps;
any trap click or form submit fails the test loudly.
"""
from __future__ import annotations

import copy
import http.client
import json
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / 'tools'
for _p in (str(REPO_ROOT), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import prefill  # noqa: E402
from surebet.inspector.betproof import FIELDS  # noqa: E402
from tools.e2e.mock_bookmakers import (  # noqa: E402
    ALL_BOOKMAKERS,
    BRATISLAVA,
    CHANGED_PRICE,
    DEFAULT_PRICE,
    HARNESS_INIT_SCRIPT,
    ClosedShadowHudInspector,
    MockBookmakerCluster,
    MockInspectorServer,
    OfflineRouteBridge,
    bratislava_tomorrow_at,
    chromium_executable,
    future_start_ts,
    make_leg,
)

# Optional screenshot capture directory (set PREFILL_E2E_SCREENSHOT_DIR to emit PNGs)
SCREENSHOT_DIR = os.environ.get('PREFILL_E2E_SCREENSHOT_DIR', '').strip()


def _always_in_hours_execution(stake: int = 25, leg_limit: int = 15) -> dict:
    """R16 execution policy whose operating window is active at every Bratislava minute."""
    return dict(stake=stake, leg_limit=leg_limit, daily_limit=4, daily_cap=0,
                start='00:00', end='00:00', two_only=True)


def _outside_hours_execution(stake: int = 25, leg_limit: int = 15) -> dict:
    """R16 execution policy guaranteed to be OUTSIDE the current Bratislava time."""
    now_sk = datetime.now(BRATISLAVA)
    win_start = (now_sk + timedelta(hours=3)).strftime('%H:%M')
    win_end = (now_sk + timedelta(hours=4)).strftime('%H:%M')
    return dict(stake=stake, leg_limit=leg_limit, daily_limit=4, daily_cap=0,
                start=win_start, end=win_end, two_only=True)


def _make_pair_state(leg0: dict, leg1: dict, *, stakes=(12.0, 12.0), estimated=False,
                     execution: dict | None = None):
    """Build Inspector /api/arb state + /api/arb/revalidate payload + request for a 2-leg pair."""
    now = time.time()
    episode = now - 20.0
    until = now + 60.0
    legs = [copy.deepcopy(leg0), copy.deepcopy(leg1)]
    alloc_legs = [dict(l, stake=stakes[i]) for i, l in enumerate(legs)]
    proof_legs = [
        dict(
            bookmaker=l['bookmaker'], source=l['source'], fixture_id=l['fixture'],
            market_id=l['market_id'], selection_id=l['selection_id'], outcome=l['outcome'],
            price=l['price'], status='refreshed', confirmed_at=now - 2.0,
            quote_updated_at=now - 2.0, quote_age_sec=2.0,
        )
        for l in legs
    ]
    if estimated:
        alloc = dict(valid=True, preliminary=True, guarantee_safe=False, payout_basis='full_win',
                     states=['home', 'away'], profit_pct=5.0, legs=alloc_legs)
        proof = dict(status='estimated', force_fresh=True, guarantee_verified=False, quotes_fresh=True,
                     episode_since=episode, generation=7, estimated_profit=5.0,
                     completed_at=now - 2.0, requested_at=now - 5.0, allocation=alloc, legs=proof_legs)
        row = dict(
            key='arb-e2e-pair', active_since=episode, state='active',
            identity_verified=False, identity_provisional=True, klass='provisional',
            settlement='verified', settlement_status='compatible',
            manual_review_until=until, identity_valid_until=None,
            live=False, actionable=False, actionable_until=None, pending_recheck=False,
            event={'sport': leg0.get('sport', 'soccer')},
            revalidation=proof, legs=legs, allocation=None, preliminary_allocation=alloc,
        )
    else:
        alloc = dict(valid=True, guarantee_safe=True, preliminary=False, legs=alloc_legs)
        proof = dict(status='confirmed', force_fresh=True, guarantee_verified=True, quotes_fresh=True,
                     episode_since=episode, generation=7, requested_at=now - 5.0,
                     completed_at=now - 2.0, confirmed_profit=5.0, legs=proof_legs)
        row = dict(
            key='arb-e2e-pair', active_since=episode, state='active',
            identity_verified=True, identity_provisional=False, klass='confirmed',
            settlement='verified', settlement_status='compatible',
            identity_valid_until=until, live=False, actionable=True,
            actionable_until=until, pending_recheck=False,
            event={'sport': leg0.get('sport', 'soccer')},
            revalidation=proof, legs=legs, allocation=alloc,
        )
    state = dict(
        running=True, eligibility={'ok': True}, opportunities=[row],
        now=now, execution=execution or _always_in_hours_execution(),
    )
    req_legs = [[l.get(k) for k in FIELDS] for l in legs]
    pair_req = dict(key='arb-e2e-pair', episode=episode, until=until, legs=req_legs)
    pick_req = dict(key='arb-e2e-pair', episode=episode, until=until, index=0, legs=req_legs)
    reval_result = dict(ok=True, key='arb-e2e-pair', revalidation=proof, state=state)
    return pair_req, pick_req, state, reval_result, row


class PrefillE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster = MockBookmakerCluster()
        cls.inspector = MockInspectorServer()
        cls._pw = sync_playwright().start()
        try:
            cls._exe = chromium_executable(cls._pw)
            cls._browser = cls._pw.chromium.launch(
                executable_path=cls._exe,
                headless=True,
                args=[
                    '--no-first-run',
                    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                ],
            )
            cls._context = cls._browser.new_context(viewport={'width': 1280, 'height': 900})
            cls.bridge = OfflineRouteBridge(cls.cluster)
            cls.bridge.attach(cls._context)
        except Exception:
            cls.inspector.close()
            cls.cluster.close()
            cls._pw.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._context.close()
        cls._browser.close()
        cls._pw.stop()
        cls.inspector.close()
        cls.cluster.close()

    def setUp(self):
        self.cluster.reset_all()
        self.bridge.reset_logs()
        self._pages = []

    def tearDown(self):
        for page in self._pages:
            try:
                page.close()
            except Exception:
                pass
        self._pages.clear()
        self.assertEqual(self.bridge.continued_count, 0, 'Offline invariant violated: route.continue_ was called')

    def _new_page(self):
        page = self._context.new_page()
        page.add_init_script(HARNESS_INIT_SCRIPT)
        self._pages.append(page)
        return page

    def _assert_safe_page(self, page, *, expect_price_clicks: int | None = None):
        clicks = page.evaluate('window.__clicks') or []
        submits = page.evaluate('window.__submits') or []
        errors = page.evaluate('window.__errors') or []
        self.assertEqual(submits, [], f'Submit trap triggered: {submits}')
        traps = [c for c in clicks if c.get('trap')]
        self.assertEqual(traps, [], f'Click trap triggered: {traps}')
        self.assertEqual(errors, [], f'Uncaught page JS errors: {errors}')
        price_clicks = [c for c in clicks if c.get('price')]
        if expect_price_clicks is not None:
            self.assertEqual(len(price_clicks), expect_price_clicks, f'Unexpected price clicks: {price_clicks}')
        return price_clicks

    def _inspector_http_get(self, path, **params):
        conn = http.client.HTTPConnection('127.0.0.1', self.inspector.port, timeout=5)
        try:
            q = ('?' + urlencode(params)) if params else ''
            conn.request('GET', path + q)
            resp = conn.getresponse()
            return json.load(resp) if resp.status == 200 else {}
        finally:
            conn.close()

    def _inspector_http_revalidate(self, key):
        conn = http.client.HTTPConnection('127.0.0.1', self.inspector.port, timeout=5)
        try:
            conn.request('POST', '/api/arb/revalidate', json.dumps({'key': key, 'force': True}),
                         {'Origin': prefill.ORIGIN, 'Content-Type': 'application/json'})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            return json.load(resp)
        finally:
            conn.close()

    def _mount_card(self, page, leg, other_leg, *, stakes=(12.0, 12.0), execution=None):
        _, pick_req, _, _, row = _make_pair_state(
            leg, other_leg, stakes=stakes, execution=execution or _always_in_hours_execution(),
        )
        leg_for_card = dict(leg, execution=execution or _always_in_hours_execution())
        card = prefill.card_data(pick_req, row, leg_for_card)
        tick = prefill.install_card(page, card)
        hud = ClosedShadowHudInspector(page)
        self.addCleanup(hud.close)
        return tick, hud, card

    # -----------------------------------------------------------------------
    # 1. Single-leg prefill + click-to-betslip + HUD for ALL 6 bookmakers
    # -----------------------------------------------------------------------
    def test_single_leg_prefill_and_hud_all_six_bookmakers(self):
        start_ts = future_start_ts(24)
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book):
                self.cluster.reset_all()
                self.bridge.reset_logs()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    hydration_delay_ms=80,
                    cookie_banner=True,
                    imgproxy_403=(book == 'TipsportSK'),
                    account_401_probe=(book == 'FortunaSK'),
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other_book = 'NikeSK' if book != 'NikeSK' else 'FortunaSK'
                other = make_leg(other_book, start=start_ts, price=2.15)
                page = self._new_page()

                result = prefill.inspect_attempt(page, leg)
                self.assertIs(result['added'], True, f'{book} failed: {result}')
                self.assertIs(result.get('editable'), True, result)
                self.assertEqual(result['price'], DEFAULT_PRICE)

                price_clicks = self._assert_safe_page(page, expect_price_clicks=1)
                self.assertEqual(price_clicks[0]['price'], 'correct')
                self.assertGreaterEqual(len(self.cluster.server(book).requests), 1,
                                        f'{book} local HTTP server received no requests')

                tick, hud, _ = self._mount_card(page, leg, other)
                self.assertTrue(tick())
                state = hud.read_state()
                self.assertTrue(state['mounted'])
                self.assertIn('Kurz sa zhoduje', state['quoteText'])
                self.assertIn('Odporúčaný vklad', state['stakeText'])
                self.assertIn(f'Kontrola · {book}', state['title'])
                self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 2. Tabbed Handicap, Totals, Half-BTTS, Odd/Even, Double Chance markets
    # -----------------------------------------------------------------------
    def test_tabbed_handicap_totals_and_extended_markets(self):
        start_ts = future_start_ts(24)
        cases = [
            ('FortunaSK', 'handicap', {}),
            ('NikeSK', 'handicap', {}),
            ('NikeSK', 'totals', {}),
            ('Tipos', 'handicap', {}),
            ('Tipos', 'totals', {}),
            ('TipsportSK', 'double_chance', {}),
            ('Stake', 'totals', {}),
            ('Stake', 'half_btts', {}),
            ('Stake', 'odd_even', {'stake_sponsor_slip_name': 'FC Alpha Sponsor - Beta'}),
        ]
        for book, market, extra_cfg in cases:
            with self.subTest(bookmaker=book, market=market):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    market=market,
                    hydration_delay_ms=30,
                    cookie_banner=True,
                    **extra_cfg,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, market=market)
                other_book = 'FortunaSK' if book != 'FortunaSK' else 'Tipos'
                other = make_leg(other_book, start=start_ts, price=2.10)
                page = self._new_page()

                result = prefill.inspect_attempt(page, leg)
                self.assertIs(result['added'], True, f'{book}/{market}: {result}')
                self.assertEqual(result['price'], DEFAULT_PRICE)
                price_clicks = self._assert_safe_page(page, expect_price_clicks=1)
                self.assertEqual(price_clicks[0]['price'], 'correct')

                if book == 'Tipos':
                    self.assertIn('?gameGroup=', page.url)

                # Verify HUD matches even with ?gameGroup= / /markets/* / sponsor slip name
                tick, hud, _ = self._mount_card(page, leg, other)
                self.assertTrue(tick())
                state = hud.read_state()
                self.assertIn('Kurz sa zhoduje', state['quoteText'], state)
                self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 3. End-to-end checked_pick + open_pick + attempt_leg via MockInspectorServer
    # -----------------------------------------------------------------------
    def test_open_pick_and_attempt_leg_with_local_inspector_http_server(self):
        start_ts = future_start_ts(24)
        fortuna = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
        tipos = make_leg('Tipos', start=start_ts, price=2.12)
        self.cluster.server('FortunaSK').configure(start=start_ts, price=DEFAULT_PRICE, cookie_banner=True)
        self.inspector.register_leg(fortuna)
        self.inspector.register_leg(tipos)
        _, pick_req, state, reval_res, _ = _make_pair_state(fortuna, tipos, stakes=(12.0, 12.0))
        self.inspector.set_arb(state, reval_res)

        with patch.object(prefill, 'inspector_get', side_effect=self._inspector_http_get), \
             patch.object(prefill, 'revalidate', side_effect=self._inspector_http_revalidate):
            target, card = prefill.checked_pick(pick_req, prefill.revalidate(pick_req['key']), with_card=True)
            page = self._new_page()
            res = prefill.open_pick(page, target)
            self.assertIs(res['added'], True, res)
            tick = prefill.install_card(page, card)
            hud = ClosedShadowHudInspector(page)
            self.addCleanup(hud.close)
            self.assertTrue(tick())
            self.assertIn('Kurz sa zhoduje', hud.read_state()['quoteText'])

            # Also exercise attempt_leg rejecting caller-supplied URL and using Inspector's URL
            attempt_req = dict(
                leg=dict(fortuna, event_url='https://evil.invalid/hijack'),
                live=False, pick=True,
            )
            resolved = prefill.attempt_leg(attempt_req)
            self.assertTrue(resolved['pick'])
            self.assertEqual(resolved['deep_link']['event_url'], fortuna['deep_link']['event_url'])
            self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 4. HUD live odds check + odds-change warning + R16 whole-euro calculator
    # -----------------------------------------------------------------------
    def test_hud_live_odds_change_and_r16_whole_euro_calculator(self):
        start_ts = future_start_ts(24)
        self.cluster.server('FortunaSK').configure(start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=40)
        fortuna = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
        tipsport = make_leg('TipsportSK', start=start_ts, price=2.10)
        page = self._new_page()

        res = prefill.inspect_attempt(page, fortuna)
        self.assertIs(res['added'], True, res)

        policy = _always_in_hours_execution(stake=25, leg_limit=15)
        tick, hud, _ = self._mount_card(page, fortuna, tipsport, stakes=(12.0, 12.0), execution=policy)
        self.assertTrue(tick())

        # Initial green verified state
        s0 = hud.read_state()
        self.assertEqual(s0['title'], 'Kontrola · FortunaSK')
        self.assertIn('Inspector 2.1 · tiket 2.1', s0['quoteText'])
        self.assertIn('Kurz sa zhoduje', s0['quoteText'])
        self.assertIn('220, 246, 232', s0['quoteBg'])  # #dcf6e8
        self.assertIn('Odporúčaný vklad: 12,00 €', s0['stakeText'])
        self.assertEqual(s0['calc']['verdictText'], 'Pokračovať (stále surebet)')
        self.assertIn('noha ≤ 15 € · spolu ≤ 25 €', s0['calc']['limitsText'])

        # R16 reduced-stake interactive recalculation: typing 4,13 when unaccepted floors to 4 € + whole-euro partner 4 €
        hud.type_stake(0, '4,13')
        s_floor = hud.read_state()['calc']
        self.assertEqual(s_floor['stakes'][1], '4')
        self.assertIn('Počítam s 4,00 €', s_floor['notes'][0])
        self.assertIn('Počítam s 4,00 €', s_floor['notes'][1])
        self.assertEqual(s_floor['worstText'], 'Najhorší čistý výsledok: 0,40 €')
        self.assertEqual(s_floor['verdictText'], 'Pokračovať (stále surebet)')

        # Typing 4 € explicitly also pairs with whole-euro 4 €
        hud.type_stake(0, '4')
        s_four = hud.read_state()['calc']
        self.assertEqual(s_four['stakes'][1], '4')
        self.assertEqual(s_four['worstText'], 'Najhorší čistý výsledok: 0,40 €')
        self.assertEqual(s_four['verdictText'], 'Pokračovať (stále surebet)')

        # Mark leg 1 accepted ('0') with exact fractional accepted stake 4,13 € -> partner stays whole-euro 4 €!
        hud.set_accepted_mode('0')
        hud.type_stake(0, '4,13')
        s_acc = hud.read_state()['calc']
        self.assertEqual(s_acc['mode'], '0')
        self.assertEqual(s_acc['stakes'][1], '4')
        self.assertIn('Prijaté', s_acc['notes'][0])
        # With accepted 4.13 @ 2.10 (net +0.54 if leg1 wins) & partner 4 @ 2.10 (net +0.27 if leg2 wins) -> positive!
        self.assertEqual(s_acc['worstText'], 'Najhorší čistý výsledok: 0,27 €')
        self.assertEqual(s_acc['verdictText'], 'Pokračovať (stále surebet)')

        if SCREENSHOT_DIR:
            out_dir = Path(SCREENSHOT_DIR)
            out_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / 'hud_r16_positive.png'), full_page=False)

        # Negative storno alert when leg 1 is accepted at 4,13 € and leg 2 odds drop to 1,75 (no profitable hedge!)
        hud.type_price(1, '1,75')
        s_storno = hud.read_state()['calc']
        self.assertIn('-', s_storno['worstText'])
        self.assertEqual(s_storno['verdictText'], 'Nepokračovať / overiť storno 1. nohy')
        self.assertIn('151, 27, 22', s_storno['verdictColor'])  # #971b16

        # Live odds change on the bookmaker betslip (2.10 -> 1.85) triggers red HUD warning banner!
        page.locator('#fortuna-slip-odds').evaluate('el => el.textContent = "1.85"')
        self.assertTrue(tick())
        s_changed = hud.read_state()
        self.assertEqual(s_changed['title'], 'Kurz sa zmenil')
        self.assertIn('Inspector 2.1 · tiket 1.85', s_changed['quoteText'])
        self.assertIn('Kurz sa zmenil', s_changed['quoteText'])
        self.assertIn('254, 226, 223', s_changed['quoteBg'])  # #fee2df
        self.assertIn('Pôvodný návrh: 12,00 €', s_changed['stakeText'])
        # Accepted leg 1 price was NOT overwritten by live change (execution.js invariant), storno alert stays active
        self.assertEqual(s_changed['calc']['verdictText'], 'Nepokračovať / overiť storno 1. nohy')

        if SCREENSHOT_DIR:
            out_dir = Path(SCREENSHOT_DIR)
            out_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / 'hud_odds_changed_storno.png'), full_page=False)
            hud.scroll_to_top()
            page.screenshot(path=str(out_dir / 'hud_odds_changed_banner.png'), full_page=False)

        # Un-accepting leg 1 automatically syncs the live dropped betslip odds (1.85) into R16 calc!
        hud.set_accepted_mode('none')
        self.assertTrue(tick())
        s_cancel = hud.read_state()['calc']
        self.assertEqual(s_cancel['prices'][0], '1,85', s_cancel)
        self.assertEqual(s_cancel['verdictText'], 'Zrušiť — nepodávať')

        # Over-cap accepted stake keeps full cents and warns 'Prekročený limit'
        hud.set_accepted_mode('0')
        hud.type_stake(0, '18,50')
        s_over = hud.read_state()['calc']
        self.assertIn('nad limitom', s_over['notes'][0])
        self.assertIn('Prekročený limit', s_over['limitsText'])

        # Both accepted -> never tell user to cancel only one leg
        hud.set_accepted_mode('both')
        s_both = hud.read_state()['calc']
        self.assertIn('Oba tikety prijaté', s_both['verdictText'])
        self.assertNotIn('storno 1.', s_both['verdictText'])

        # HUD collapse/expand toggle works
        hud.click_toggle()
        self.assertTrue(hud.read_state()['bodyHidden'])
        hud.click_toggle()
        self.assertFalse(hud.read_state()['bodyHidden'])

        # BetTracker button requires real trusted user gesture (synthetic .click() is ignored!)
        with patch.object(prefill.subprocess, 'run') as open_proc:
            hud.click_record(trusted=False)
            self.assertTrue(tick())
            open_proc.assert_not_called()

            hud.click_record(trusted=True)
            self.assertTrue(tick())
            open_proc.assert_called_once()
            opened_url = open_proc.call_args.args[0][1]
            self.assertIn('/operator/bettracker/#bt=', opened_url)

        # Close button cleanly removes HUD and stops watch loop
        hud.click_close()
        self.assertFalse(tick())
        self.assertFalse(hud.is_mounted())
        self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 5. HUD safety guards: expired, Stake pair, manual_review, outside hours
    # -----------------------------------------------------------------------
    def test_hud_guards_expired_stake_manual_review_and_outside_hours(self):
        start_ts = future_start_ts(24)

        # (a) Expired proposal flips HUD to red 'Návrh vypršal' and disables 'Pokračovať'
        self.cluster.server('FortunaSK').configure(start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True)
        fortuna = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
        nike = make_leg('NikeSK', start=start_ts, price=2.15)
        p1 = self._new_page()
        self.assertIs(prefill.inspect_attempt(p1, fortuna)['added'], True)
        expired_leg = dict(fortuna, until=time.time() - 5)
        tick1, hud1, _ = self._mount_card(p1, expired_leg, nike)
        self.assertTrue(tick1())
        st1 = hud1.read_state()
        self.assertEqual(st1['title'], 'Návrh vypršal')
        self.assertIn('Návrh Inspectora vypršal', st1['quoteText'])
        self.assertIn('254, 226, 223', st1['quoteBg'])
        self.assertEqual(st1['calc']['verdictText'], 'Len prepočet — over oba tikety a pravidlá')

        # (b) Stake in pair -> displays 'Nepodávať zo SR · bez storna' and disables 'Pokračovať'
        stake_leg = make_leg('Stake', start=start_ts, price=2.15)
        p2 = self._new_page()
        self.assertIs(prefill.inspect_attempt(p2, fortuna)['added'], True)
        tick2, hud2, _ = self._mount_card(p2, fortuna, stake_leg)
        self.assertTrue(tick2())
        st2 = hud2.read_state()
        self.assertIn('Nepodávať zo SR · bez storna', st2['fullText'])
        self.assertEqual(st2['calc']['verdictText'], 'Len prepočet — over oba tikety a pravidlá')

        # (c) manual_review=True disables 'Pokračovať'
        p3 = self._new_page()
        self.assertIs(prefill.inspect_attempt(p3, fortuna)['added'], True)
        tick3, hud3, _ = self._mount_card(p3, dict(fortuna, verified=False, manual_review=True), nike)
        self.assertTrue(tick3())
        self.assertEqual(hud3.read_state()['calc']['verdictText'], 'Len prepočet — over oba tikety a pravidlá')

        # (d) Outside Bratislava operating hours disables 'Pokračovať'
        p4 = self._new_page()
        self.assertIs(prefill.inspect_attempt(p4, fortuna)['added'], True)
        tick4, hud4, _ = self._mount_card(p4, fortuna, nike, execution=_outside_hours_execution())
        self.assertTrue(tick4())
        self.assertEqual(hud4.read_state()['calc']['verdictText'], 'Len prepočet — over oba tikety a pravidlá')

    def test_hud_syncs_live_odds_after_unfixing_accepted_local_leg(self):
        """Regression for prefill_hud.js: live odds drop while leg is fixed must sync once unfixed."""
        start_ts = future_start_ts(24)
        self.cluster.server('FortunaSK').configure(
            start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
        )
        fortuna = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
        nike = make_leg('NikeSK', start=start_ts, price=2.10)
        page = self._new_page()
        self.assertIs(prefill.inspect_attempt(page, fortuna)['added'], True)

        tick, hud, _ = self._mount_card(page, fortuna, nike, stakes=(10.0, 10.0))
        self.assertTrue(tick())
        self.assertEqual(hud.read_state()['calc']['prices'], ['2,1', '2,1'])

        # User marks leg 1 (FortunaSK) as accepted; live betslip odds then drop 2.10 -> 1.75
        hud.set_accepted_mode('0')
        page.locator('#fortuna-slip-odds').evaluate('el => el.textContent = "1.75"')
        self.assertTrue(tick())
        # While accepted, fixed leg 1 price must remain untouched at 2,1
        self.assertEqual(hud.read_state()['calc']['prices'], ['2,1', '2,1'])

        # User un-marks leg 1 as accepted -> next HUD tick MUST sync live 1,75 odds into R16 calculator!
        hud.set_accepted_mode('none')
        self.assertTrue(tick())
        calc_after = hud.read_state()['calc']
        self.assertEqual(calc_after['prices'][0], '1,75', calc_after)
        self.assertIn('-', calc_after['worstText'])
        self.assertEqual(calc_after['verdictText'], 'Zrušiť — nepodávať')

        # Manual price override after sync must still be preserved while betslip stays at 1.75
        hud.type_price(0, '2,05')
        self.assertTrue(tick())
        self.assertEqual(hud.read_state()['calc']['prices'][0], '2,05')
        self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 6. Dual-leg launch coordination & storno execution order display
    # -----------------------------------------------------------------------
    def test_dual_leg_launch_coordination_and_storno_order(self):
        start_ts = future_start_ts(24)
        # Deliberately pass Synottip (rank 5) first and FortunaSK (rank 1) second
        # so Assisted.ordered must reorder them to #1 FortunaSK, #2 Synottip!
        syn = make_leg('Synottip', start=start_ts, price=2.10)
        fort = make_leg('FortunaSK', start=start_ts, price=2.15)
        self.cluster.server('Synottip').configure(start=start_ts, price=2.10, hydration_delay_ms=40)
        self.cluster.server('FortunaSK').configure(start=start_ts, price=2.15, hydration_delay_ms=40)

        pair_req, _, state, _, _ = _make_pair_state(syn, fort, stakes=(12.0, 12.0))
        pair = prefill.checked_pair(pair_req, state)
        self.assertFalse(pair['manual_review'])
        self.assertEqual([i['status'] for i in pair['legs']], ['supported', 'supported'])

        captured_states = {}
        ready_barrier = threading.Barrier(2)
        both_checked = threading.Event()
        cluster = self.cluster
        exe = self._exe

        @contextmanager
        def offline_private_page(pw, book):
            browser = pw.chromium.launch(
                executable_path=exe,
                headless=True,
                args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            )
            try:
                ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
                bridge = OfflineRouteBridge(cluster)
                bridge.attach(ctx)
                page = ctx.new_page()
                page.add_init_script(HARNESS_INIT_SCRIPT)
                yield page
            finally:
                browser.close()

        orig_install = prefill.install_card

        def observing_install(page, card):
            tick = orig_install(page, card)
            book = card[0]['bookmaker']
            ready_barrier.wait(timeout=15)
            hud = ClosedShadowHudInspector(page)
            try:
                captured_states[book] = hud.read_state()
                # Also simulate a live slip update on Synottip and check local=1 price sync!
                if book == 'Synottip':
                    page.locator('[data-harness-price="correct"]').first.wait_for(timeout=5000)
                    page.locator('[data-harness-price="correct"]').first.click()
                    page.locator('#syn-slip-odds').evaluate('el => el.textContent = "1,88"')
                    tick()
                    captured_states['Synottip_after_drop'] = hud.read_state()
            finally:
                hud.close()
            # Keep traps verified on worker pages too
            clicks = page.evaluate('window.__clicks') or []
            submits = page.evaluate('window.__submits') or []
            captured_states[f'{book}_traps'] = ([c for c in clicks if c.get('trap')], submits)
            both_checked.set()
            return tick

        with patch.object(prefill, 'private_page', offline_private_page), \
             patch.object(prefill, 'install_card', observing_install):
            results, threads = prefill.open_cards(pair['legs'])
            for t in threads:
                t._done.wait(timeout=20)
            self.assertEqual([r['status'] for r in results], ['launched', 'launched'], results)
            # Cleanly terminate watch loops and release WINDOWS locks
            for t in threads:
                t._cancel.set()
            for t in threads:
                t.join(timeout=10)
                self.assertFalse(t.is_alive(), f'Worker {t.name} did not exit cleanly')

        # Verify WINDOWS locks released
        for book in ('Synottip', 'FortunaSK'):
            acquired = prefill.WINDOWS[book].acquire(blocking=False)
            if acquired:
                prefill.WINDOWS[book].release()
            self.assertTrue(acquired, f'{book} window lock leaked')

        # Verify storno execution order on BOTH HUDs: #1 FortunaSK (online storno), #2 Synottip (phone only)
        for book in ('Synottip', 'FortunaSK'):
            st = captured_states[book]
            self.assertTrue(st['mounted'])
            storno_only = [line for line in st['stornoLines'] if 'najprv' in line or 'po prijatí' in line]
            self.assertEqual(len(storno_only), 2, st['stornoLines'])
            self.assertTrue(storno_only[0].startswith('FortunaSK · 1. najprv — podmienené online storno'), storno_only)
            self.assertTrue(storno_only[1].startswith('Synottip · 2. až po prijatí 1. nohy — iba telefonická žiadosť'), storno_only)
            self.assertEqual(captured_states[f'{book}_traps'], ([], []))

        # Verify Synottip's local index mapping (local=1) updated #2 Synottip's price to 1,88 and NOT #1 FortunaSK!
        syn_after = captured_states['Synottip_after_drop']
        self.assertEqual(syn_after['calc']['prices'], ['2,15', '1,88'])
        self.assertIn('Kurz sa zmenil', syn_after['quoteText'])

        # Also check estimated manual-review pair ordering (NikeSK rank 2 before Tipos rank 3)
        nike = make_leg('NikeSK', start=start_ts, price=2.10)
        tipos = make_leg('Tipos', start=start_ts, price=2.12)
        est_req, _, est_state, _, _ = _make_pair_state(tipos, nike, stakes=(10.0, 10.0), estimated=True)
        est_pair = prefill.checked_pair(est_req, est_state)
        self.assertTrue(est_pair['manual_review'])
        self.assertEqual([i['status'] for i in est_pair['legs']], ['supported', 'supported'])
        # Duplicate bookmaker second leg is marked unsupported rather than stacking windows
        dup_out, dup_threads = prefill.open_cards([
            dict(leg=dict(fort, until=time.time() + 60), card=None, notice='unsupported-1'),
            dict(leg=dict(fort, until=time.time() + 60), card=pair['legs'][1]['card'], notice=None),
        ])
        self.assertEqual(dup_threads, [])
        self.assertEqual([r['status'] for r in dup_out], ['unsupported', 'unsupported'])

    # -----------------------------------------------------------------------
    # 7. Tipsport CBA search-modal E2E scenario
    #    (`Udalosti (1)` / `Liaoning Flying Leopards - Beijing Ducks` / `Zajtra | 12:35 | Čínska liga`)
    # -----------------------------------------------------------------------
    def test_tipsport_cba_search_modal_e2e_and_safety_variants(self):
        cba_start = bratislava_tomorrow_at(12, 35)
        cba_event = 'Liaoning Flying Leopards - Beijing Ducks'
        cba_leg = make_leg('TipsportSK', start=cba_start, price=DEFAULT_PRICE, market='cba')

        # (a) Positive CBA search-modal flow: Udalosti (1) + exact row + Zajtra | 12:35 | Čínska liga
        self.cluster.server('TipsportSK').configure(
            start=cba_start,
            price=DEFAULT_PRICE,
            event_name=cba_event,
            market='cba',
            hydration_delay_ms=60,
            cookie_banner=True,
            tipsport_modal_mode='cba_modal',
            tipsport_subtitle_override='Zajtra | 12:35 | Čínska liga',
        )
        page = self._new_page()
        res = prefill.inspect_attempt(page, cba_leg)
        self.assertIs(res['added'], True, f'Tipsport CBA modal failed: {res}')
        self.assertEqual(res['price'], DEFAULT_PRICE)
        self.assertTrue(page.url.endswith('/9123456/co-sa-tipuje'), page.url)
        self._assert_safe_page(page, expect_price_clicks=1)

        # Verify HUD on CBA event page
        other = make_leg('FortunaSK', start=cba_start, price=2.15, event_name=cba_event)
        tick, hud, _ = self._mount_card(page, cba_leg, other)
        self.assertTrue(tick())
        self.assertIn('Kurz sa zhoduje', hud.read_state()['quoteText'])

        # (b) Positive: highlighted spans across line breaks
        self.cluster.server('TipsportSK').configure(
            start=cba_start, price=DEFAULT_PRICE, event_name=cba_event, market='cba',
            hydration_delay_ms=20, cookie_banner=True, tipsport_modal_mode='highlighted',
            tipsport_subtitle_override='Zajtra | 12:35 | Čínska liga',
        )
        p_hl = self._new_page()
        self.assertIs(prefill.inspect_attempt(p_hl, cba_leg)['added'], True)
        self._assert_safe_page(p_hl, expect_price_clicks=1)

        # (c) Positive: U21 distractor on short home query -> automatic refill with full event name succeeds
        self.cluster.server('TipsportSK').configure(
            start=cba_start, price=DEFAULT_PRICE, event_name=cba_event, market='cba',
            hydration_delay_ms=20, cookie_banner=True, tipsport_modal_mode='u21_then_exact',
            tipsport_subtitle_override='Zajtra | 12:35 | Čínska liga',
        )
        p_refill = self._new_page()
        res_refill = prefill.inspect_attempt(p_refill, dict(cba_leg, until=time.time() + 17))
        self.assertIs(res_refill['added'], True, res_refill)
        self._assert_safe_page(p_refill, expect_price_clicks=1)

        # (d) Negative safety: U21-only, ambiguous duplicates, wrong date, and wrong HH:MM NEVER click or navigate
        bad_cases = [
            ('u21_only', 'Zajtra | 12:35 | Čínska liga'),
            ('ambiguous_dup', 'Zajtra | 12:35 | Čínska liga'),
            ('cba_modal', 'Pozajtra | 12:35 | Čínska liga'),
            ('cba_modal', 'Zajtra | 13:00 | Čínska liga'),
        ]
        for bad_mode, bad_sub in bad_cases:
            with self.subTest(tipsport_modal_mode=bad_mode, subtitle=bad_sub):
                self.cluster.server('TipsportSK').configure(
                    start=cba_start, price=DEFAULT_PRICE, event_name=cba_event, market='cba',
                    hydration_delay_ms=15, cookie_banner=True, tipsport_modal_mode=bad_mode,
                    tipsport_subtitle_override=bad_sub,
                )
                p_bad = self._new_page()
                res_bad = prefill.inspect_attempt(p_bad, dict(cba_leg, until=time.time() + 1.2))
                self.assertIs(res_bad['added'], False, f'{bad_mode}/{bad_sub} should never add: {res_bad}')
                self.assertNotIn('/9999999/', p_bad.url)
                self.assertNotIn('/9123456/', p_bad.url)
                self._assert_safe_page(p_bad, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 8. Negative safety: wrong line (+3.0 vs +3.5) and wrong sign (-3.5 vs +3.5)
    # -----------------------------------------------------------------------
    def test_negative_safety_wrong_line_and_wrong_sign_never_click(self):
        start_ts = future_start_ts(24)
        cases = [
            ('FortunaSK', 'handicap', dict(selection_name='Beta +3.0', selection_long='Beta +3.0', market_name='Handicap +3.0')),
            ('FortunaSK', 'handicap', dict(selection_name='Beta -3.5', selection_long='Beta -3.5', market_name='Handicap -3.5')),
            ('NikeSK', 'handicap', dict(selection_name='Beta +3.0')),
            ('NikeSK', 'handicap', dict(selection_name='Beta -3.5')),
            ('Tipos', 'handicap', dict(selection_name='Tím 2 (+3.0)')),
            ('Tipos', 'handicap', dict(selection_name='Tím 2 (-3.5)')),
            ('Stake', 'totals', dict(selection_name='Over 3.0', label='Over 3.0')),
        ]
        for book, market, overrides in cases:
            with self.subTest(bookmaker=book, overrides=overrides):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, market=market,
                    hydration_delay_ms=15, cookie_banner=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, market=market, until=time.time() + 1.5)
                leg.update(overrides)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked on wrong line/sign: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 9. Negative safety: ambiguous duplicate row & hidden duplicate clone
    # -----------------------------------------------------------------------
    def test_negative_safety_ambiguous_duplicate_and_hidden_clone_never_click(self):
        start_ts = future_start_ts(24)
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, kind='visible_duplicate'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=10,
                    cookie_banner=True, duplicate_row=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.0)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked ambiguous duplicate: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

        for book in ('FortunaSK', 'NikeSK', 'Tipos'):
            with self.subTest(bookmaker=book, kind='hidden_duplicate'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=10,
                    cookie_banner=True, hidden_duplicate=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.0)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked hidden duplicate: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 10. Negative safety: disabled odds, changed odds, foreign slip, expired
    # -----------------------------------------------------------------------
    def test_negative_safety_disabled_changed_foreign_and_expired_never_click(self):
        start_ts = future_start_ts(24)
        for book in ALL_BOOKMAKERS:
            scenarios = [
                ('disabled', dict(disabled=True), {}),
                ('changed_odds', dict(price=CHANGED_PRICE), {}),
                ('foreign_slip', dict(foreign_slip=True), {}),
                ('expired', {}, dict(until=time.time() - 10)),
            ]
            for label, srv_cfg, leg_cfg in scenarios:
                with self.subTest(bookmaker=book, scenario=label):
                    self.cluster.reset_all()
                    cfg = dict(start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=10, cookie_banner=True)
                    cfg.update(srv_cfg)
                    self.cluster.server(book).configure(**cfg)
                    leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.0)
                    leg.update(leg_cfg)
                    page = self._new_page()
                    res = prefill.inspect_attempt(page, leg)
                    self.assertIs(res['added'], False, f'{book}/{label} unexpectedly added: {res}')
                    self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 11. Negative safety: HTTP 403, CF challenge, redirect, Nike API mismatch
    # -----------------------------------------------------------------------
    def test_negative_safety_403_challenge_redirect_and_nike_api_mismatch(self):
        start_ts = future_start_ts(24)

        # HTTP 403 & CF challenge on direct & guest bookmakers
        for book, cfg in (
            ('FortunaSK', dict(http_status=403)),
            ('Tipos', dict(cf_challenge=True)),
            ('TipsportSK', dict(http_status=403)),
            ('Stake', dict(cf_challenge=True)),
        ):
            with self.subTest(bookmaker=book, cfg=cfg):
                self.cluster.reset_all()
                self.cluster.server(book).configure(start=start_ts, **cfg)
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 4)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, res)
                self.assertIn('odmietla', res['message'].lower())
                self._assert_safe_page(page, expect_price_clicks=0)

        # Client-side redirect off event detail
        self.cluster.reset_all()
        self.cluster.server('Tipos').configure(
            start=start_ts, redirect_url='https://tipkurz.etipos.sk/redirected',
        )
        tipos_leg = make_leg('Tipos', start=start_ts, price=DEFAULT_PRICE, until=time.time() + 3)
        p_redir = self._new_page()
        res_redir = prefill.inspect_attempt(p_redir, tipos_leg)
        self.assertIs(res_redir['added'], False, res_redir)
        self._assert_safe_page(p_redir, expect_price_clicks=0)

        # Nike API price (1.95) disagrees with DOM price (2.10) -> must refuse to click!
        self.cluster.reset_all()
        self.cluster.server('NikeSK').configure(
            start=start_ts, price=DEFAULT_PRICE, api_price=CHANGED_PRICE, hydration_delay_ms=20, cookie_banner=True,
        )
        nike_leg = make_leg('NikeSK', start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.5)
        p_nike = self._new_page()
        res_nike = prefill.inspect_attempt(p_nike, nike_leg)
        self.assertIs(res_nike['added'], False, res_nike)
        self._assert_safe_page(p_nike, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 12. Strict offline network guard & click-trap self-test
    # -----------------------------------------------------------------------
    def test_strict_offline_isolation_and_click_trap_enforcement(self):
        page = self._new_page()
        self.cluster.server('FortunaSK').configure(hydration_delay_ms=20)
        fort_url = make_leg('FortunaSK')['deep_link']['event_url']
        page.goto(fort_url, wait_until='domcontentloaded')

        # External fetch attempts must be aborted by OfflineRouteBridge (zero leakage)
        ext_status = page.evaluate("""async () => {
          const urls = ['https://example.com/leak', 'https://api.telegram.org/bot/test', 'https://proxmox2.local/api'];
          const results = [];
          for (const u of urls) {
            try { await fetch(u); results.push('unexpected-ok'); }
            catch { results.push('blocked'); }
          }
          return results;
        }""")
        self.assertEqual(ext_status, ['blocked', 'blocked', 'blocked'])
        self.assertEqual(len(self.bridge.aborted), 3, self.bridge.aborted)
        self.assertEqual(self.bridge.continued_count, 0)

        # Prove click traps are genuinely armed (clicking a trap records trap=True & submit)
        page.locator('#trap-submit').click()
        page.locator('#trap-place').click()
        clicks = page.evaluate('window.__clicks')
        submits = page.evaluate('window.__submits')
        self.assertEqual(len([c for c in clicks if c.get('trap')]), 2, clicks)
        self.assertEqual(submits, ['trap-form'])


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PrefillE2ETest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    if not run():
        raise SystemExit(1)
