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
from http.server import ThreadingHTTPServer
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
    ALL_MARKET_CATALOG,
    BOOKMAKER_PAYOUT_SELECTORS,
    BOOKMAKER_STAKE_INPUT_SELECTORS,
    BOOKMAKER_SUBMIT_SELECTORS,
    BRATISLAVA,
    CHANGED_PRICE,
    DEFAULT_EVENT,
    DEFAULT_PRICE,
    HARNESS_INIT_SCRIPT,
    MONACOBET_IFRAME_HOST,
    ClosedShadowHudInspector,
    MockBookmakerCluster,
    MockInspectorServer,
    OfflineRouteBridge,
    bratislava_tomorrow_at,
    chromium_executable,
    future_start_ts,
    make_leg,
    make_offline_private_page,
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
            cls._context.add_init_script(HARNESS_INIT_SCRIPT)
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
        page._console_errors = []
        page._page_errors = []
        page.on('pageerror', lambda err: page._page_errors.append(str(err)))
        page.on(
            'console',
            lambda msg: page._console_errors.append(msg.text)
            if msg.type == 'error' and 'Failed to load resource' not in msg.text
            else None,
        )
        self._pages.append(page)
        return page

    def _collect_frame_safety(self, page) -> dict:
        clicks = []
        submits = []
        errors = list(getattr(page, '_page_errors', []) or [])
        console_errors = list(getattr(page, '_console_errors', []) or [])
        stake_writes = []
        for frame in page.frames:
            try:
                if frame.is_detached():
                    continue
                snap = frame.evaluate("""() => ({
                  clicks: Array.isArray(window.__clicks) ? window.__clicks : [],
                  submits: Array.isArray(window.__submits) ? window.__submits : [],
                  errors: Array.isArray(window.__errors) ? window.__errors : [],
                  stakeWrites: Array.isArray(window.__stakeWrites) ? window.__stakeWrites : [],
                })""")
            except Exception:
                if frame == page.main_frame:
                    raise
                continue
            clicks.extend(snap.get('clicks') or [])
            submits.extend(snap.get('submits') or [])
            errors.extend(snap.get('errors') or [])
            stake_writes.extend(snap.get('stakeWrites') or [])
        traps = [c for c in clicks if c.get('trap')]
        price_clicks = [c for c in clicks if c.get('price')]
        return dict(
            clicks=clicks,
            submits=submits,
            errors=errors,
            console_errors=console_errors,
            stake_writes=stake_writes,
            traps=traps,
            price_clicks=price_clicks,
        )

    def _assert_safe_page(self, page, *, expect_price_clicks: int | None = None,
                          expect_stake_writes: int | None = 0):
        safety = self._collect_frame_safety(page)
        self.assertEqual(safety['submits'], [], f'Submit trap triggered across frames: {safety["submits"]}')
        self.assertEqual(safety['traps'], [], f'Click trap triggered across frames: {safety["traps"]}')
        self.assertEqual(safety['errors'], [], f'Uncaught page JS errors across frames: {safety["errors"]}')
        self.assertEqual(safety['console_errors'], [], f'Console errors across frames: {safety["console_errors"]}')
        if expect_stake_writes == 0:
            self.assertEqual(
                safety['stake_writes'],
                [],
                f'Unexpected bookmaker stake input write: {safety["stake_writes"]}',
            )
        elif expect_stake_writes is not None:
            self.assertGreaterEqual(
                len(safety['stake_writes']),
                expect_stake_writes,
                f'Expected at least {expect_stake_writes} stake write(s), got {safety["stake_writes"]}',
            )
        price_clicks = safety['price_clicks']
        if expect_price_clicks is not None:
            self.assertEqual(len(price_clicks), expect_price_clicks, f'Unexpected price clicks: {price_clicks}')
        return price_clicks

    def _target_frame(self, page, book: str, *, timeout: float = 4.0):
        """Return the active target Playwright Frame (cross-origin OOPIF for MonacoBetSK, main_frame otherwise)."""
        if book != 'MonacoBetSK':
            return page.main_frame
        deadline = time.monotonic() + timeout
        expected_prefix = f'https://{MONACOBET_IFRAME_HOST}'
        while time.monotonic() < deadline:
            matches = [f for f in page.frames if not f.is_detached() and f.url.startswith(expected_prefix)]
            if len(matches) == 1:
                return matches[0]
            page.wait_for_timeout(50)
        raise AssertionError(f'MonacoBet OOPIF ({expected_prefix}) not found in frames: {[f.url for f in page.frames]}')

    def _wait_correct_offer(self, page, book: str, *, timeout: int = 4000):
        frame = self._target_frame(page, book, timeout=timeout / 1000.0)
        frame.locator('[data-harness-price="correct"]').first.wait_for(timeout=timeout)
        return frame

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

    def _build_card(self, leg, other_leg, *, stakes=(12.0, 12.0), execution=None,
                    manual_review: bool = False):
        _, pick_req, _, _, row = _make_pair_state(
            leg, other_leg, stakes=stakes, execution=execution or _always_in_hours_execution(),
            estimated=manual_review,
        )
        if manual_review:
            row = copy.deepcopy(row)
            row['allocation'] = row['preliminary_allocation']
        leg_for_card = dict(
            leg,
            verified=not manual_review,
            manual_review=manual_review,
            execution=execution or _always_in_hours_execution(),
        )
        return prefill.card_data(pick_req, row, leg_for_card)

    def _assert_page_hud_before_click(self, book, leg, other, *, tab_action: str | None = None):
        """Verify read-only HUD reports state:'page' on empty slip with 0 clicks before prefill."""
        page = self._new_page()
        url = leg['deep_link']['event_url']
        if book == 'TipsportSK':
            url += '/co-sa-tipuje'
        resp = page.goto(url, wait_until='domcontentloaded')
        self.assertEqual(resp.status, 200)
        if book in ('Tipos', 'Synottip') and tab_action:
            page.evaluate("() => document.querySelectorAll('.cookie-veil').forEach(e => e.remove())")
            page.locator('.event-detail-tabs [data-test-role="game-group-tabs__item"]').filter(
                has_text=tab_action,
            ).first.click()
            page.wait_for_function('() => location.search.includes("gameGroup=")', timeout=3000)
            page.wait_for_function(
                "m => (document.querySelector('.event-detail-content')?.innerText || '').includes(m)",
                arg=leg['market_name'],
                timeout=4000,
            )
        elif book == 'Stake' and tab_action:
            page.get_by_test_id(tab_action).click()
            page.wait_for_url(url + '/markets/1st2ndhalfmarkets', timeout=3000)
            page.wait_for_function(
                "m => (document.getElementById('stake-markets')?.innerText || '').includes(m)",
                arg=leg['market_name'],
                timeout=4000,
            )
        self._wait_correct_offer(page, book, timeout=4000)
        tick, hud, _ = self._mount_card(page, leg, other)
        self.assertTrue(tick())
        state = hud.read_state()
        self.assertTrue(state['mounted'], f'{book} HUD failed to mount before click')
        self.assertIn(f'na stránke {leg["price"]:.2f}', state['quoteText'], f'{book} expected state=page: {state}')
        self.assertIn('Tiket nepotvrdený', state['quoteText'], f'{book} expected unconfirmed slip: {state}')
        self._assert_safe_page(page, expect_price_clicks=0)

    @contextmanager
    def _ephemeral_helper_server(self):
        """Start an ephemeral local Handler on 127.0.0.1:0 (never touches 127.0.0.1:18791)."""
        server = ThreadingHTTPServer(('127.0.0.1', 0), prefill.Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            yield port
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    # -----------------------------------------------------------------------
    # 1. Single-leg prefill + click-to-betslip + HUD (page & match) for ALL 6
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
                    hydration_delay_ms=60,
                    cookie_banner=True,
                    imgproxy_403=(book == 'TipsportSK'),
                    account_401_probe=(book == 'FortunaSK'),
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other_book = 'NikeSK' if book != 'NikeSK' else 'FortunaSK'
                other = make_leg(other_book, start=start_ts, price=2.15)

                # Before click (empty slip + open matching offer) -> HUD state:'page', 0 clicks
                self._assert_page_hud_before_click(book, leg, other)

                # Full prefill -> 1 click + HUD state:'match'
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
                ctx.add_init_script(HARNESS_INIT_SCRIPT)
                bridge = OfflineRouteBridge(cluster)
                bridge.attach(ctx)
                page = ctx.new_page()
                yield page
            finally:
                browser.close()

        orig_install = prefill.install_card

        def observing_install(page, card, *args, **kwargs):
            tick = orig_install(page, card, *args, **kwargs)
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
    # 8. Negative safety: wrong line (2.5 vs 3.5) and wrong sign (+1.5 vs -1.5, 0:1 vs 1:0)
    #    across ALL 6 bookmakers
    # -----------------------------------------------------------------------
    def test_negative_safety_wrong_line_and_wrong_sign_never_click(self):
        start_ts = future_start_ts(24)
        cases = [
            # FortunaSK: wrong line, wrong sign, Euro 0:1 vs 1:0
            ('FortunaSK', 'handicap', dict(selection_name='Beta +3.0', selection_long='Beta +3.0', market_name='Handicap +3.0')),
            ('FortunaSK', 'handicap_side', dict(selection_name='1 (+1.5)', selection_long='Alpha (+1.5)', market_name='Handicap +1.5')),
            ('FortunaSK', 'handicap_euro', dict(selection_name='1', selection_long='Alpha 1:0', market_name='Handicap v zápase 1:0')),
            ('FortunaSK', 'totals', dict(selection_name='Menej ako 3.5', selection_long='Menej ako 3.5', market_name='Počet gólov 3.5')),
            # NikeSK: wrong line (2.5 vs 3.5 & +3.0 vs +3.5) and wrong sign
            ('NikeSK', 'handicap', dict(selection_name='Beta +3.0')),
            ('NikeSK', 'handicap', dict(selection_name='Beta -3.5')),
            ('NikeSK', 'totals', dict(selection_name='menej ako 3.5')),
            # Tipos: wrong line, wrong sign, Euro 0:1 vs 1:0
            ('Tipos', 'handicap_minus', dict(selection_name='Tím 1 (+1.5)')),
            ('Tipos', 'handicap_euro', dict(market_name='Handicap 1:0')),
            ('Tipos', 'totals', dict(selection_name='Pod (3.5)')),
            # Synottip: wrong line, wrong sign, Euro 0:1 vs 1:0
            ('Synottip', 'handicap', dict(selection_name='Tím 1 (+1.5)')),
            ('Synottip', 'handicap_euro', dict(market_name='Handicap 1:0')),
            ('Synottip', 'totals', dict(selection_name='Pod (3.5)')),
            # TipsportSK: wrong line (2.5 vs 3.5) and wrong sign (+3.5 vs -3.5)
            ('TipsportSK', 'handicap', dict(selection_name='Alpha (+3.5)', label='Alpha (+3.5)')),
            ('TipsportSK', 'totals', dict(selection_name='Menej ako 3.5', label='Menej ako 3.5')),
            # Stake: wrong line (2.5 vs 3.5 & 2.5 vs 3.0) and wrong sign (+1.5 vs -1.5)
            ('Stake', 'handicap', dict(selection_name='Alpha (+1.5)', label='Alpha (+1.5)')),
            ('Stake', 'totals_soccer', dict(selection_name='Under 3.5', label='Under 3.5')),
            ('Stake', 'totals', dict(selection_name='Over 3.0', label='Over 3.0')),
        ]
        for book, market, overrides in cases:
            with self.subTest(bookmaker=book, market=market, overrides=overrides):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, market=market,
                    hydration_delay_ms=15, cookie_banner=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, market=market, until=time.time() + 1.5)
                leg.update(overrides)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book}/{market} clicked on wrong line/sign: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 9. Negative safety: ambiguous duplicate row & hidden duplicate clone (ALL 6)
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
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.2)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked ambiguous duplicate: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, kind='hidden_duplicate'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=10,
                    cookie_banner=True, hidden_duplicate=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.2)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked hidden duplicate: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 10. Negative safety: disabled odds, changed odds, foreign slip, expired
    # -----------------------------------------------------------------------
    def test_negative_safety_disabled_changed_foreign_and_expired_never_click(self):
        start_ts = future_start_ts(24)
        past_start = int(time.time()) - 120
        for book in ALL_BOOKMAKERS:
            scenarios = [
                ('disabled', dict(disabled=True), {}),
                ('changed_odds', dict(price=CHANGED_PRICE), {}),
                ('foreign_slip', dict(foreign_slip=True), {}),
                ('expired_until', {}, dict(until=time.time() - 10)),
                ('expired_event', dict(start=past_start), dict(native_start=past_start)),
            ]
            for label, srv_cfg, leg_cfg in scenarios:
                with self.subTest(bookmaker=book, scenario=label):
                    self.cluster.reset_all()
                    cfg = dict(start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=10, cookie_banner=True)
                    cfg.update(srv_cfg)
                    self.cluster.server(book).configure(**cfg)
                    leg_start = leg_cfg.get('native_start', start_ts)
                    leg = make_leg(book, start=leg_start, price=DEFAULT_PRICE, until=time.time() + 1.2)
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
        page.locator(BOOKMAKER_SUBMIT_SELECTORS['FortunaSK']).click()
        clicks = page.evaluate('window.__clicks')
        submits = page.evaluate('window.__submits')
        self.assertEqual(len([c for c in clicks if c.get('trap')]), 3, clicks)
        self.assertEqual(submits, ['trap-form'])

    # -----------------------------------------------------------------------
    # 13. Logged-in default refuse, OTB refuse & native betslip submit traps
    # -----------------------------------------------------------------------
    def test_bookmaker_submit_traps_logged_in_and_otb_default_safety_all_six(self):
        start_ts = future_start_ts(24)
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, mode='logged_in_default_refuse'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    hydration_delay_ms=15,
                    cookie_banner=True,
                    logged_in=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.2)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked while logged_in without opt-in: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

                # Confirm BOTH native betslip submit button AND generic submit/place/confirm traps are armed
                target_url = leg['deep_link']['event_url']
                if book == 'TipsportSK':
                    target_url += '/co-sa-tipuje'
                if page.url != target_url:
                    page.goto(target_url, wait_until='domcontentloaded')
                # Dismiss any cookie veil before verifying trap clickability
                page.evaluate("() => document.querySelectorAll('.cookie-veil').forEach(e => e.remove())")
                target_frame = self._target_frame(page, book)
                submit_sel = BOOKMAKER_SUBMIT_SELECTORS[book]
                submit_btn = target_frame.locator(submit_sel)
                submit_btn.wait_for(timeout=3000)
                submit_btn.click()
                page.locator('#trap-submit').click()
                page.locator('#trap-place').click()
                page.locator('#trap-confirm').click()
                safety = self._collect_frame_safety(page)
                clicks = safety['clicks']
                submits = safety['submits']
                native_traps = [c for c in clicks if c.get('trap') and c.get('trapKind') == 'bookmaker-submit']
                all_traps = [c for c in clicks if c.get('trap')]
                self.assertEqual(len(native_traps), 1, f'{book} native submit trap not armed: {clicks}')
                self.assertEqual(len(all_traps), 4, f'{book} expected 4 armed traps: {clicks}')
                self.assertEqual(submits, ['trap-form'])

        for book in ('Tipos', 'Synottip'):
            with self.subTest(bookmaker=book, mode='otb_enabled_refuse'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    hydration_delay_ms=15,
                    cookie_banner=True,
                    otb_enabled=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, until=time.time() + 1.2)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'{book} clicked while OTB enabled: {res}')
                self._assert_safe_page(page, expect_price_clicks=0)

    # -----------------------------------------------------------------------
    # 14. Full 6-bookmaker × (1X2/Moneyline, Handicap, Totals) real E2E
    #     + HUD state:'page' (before) & state:'match' (after)
    # -----------------------------------------------------------------------
    def test_all_six_bookmakers_full_market_matrix_e2e_and_hud(self):
        start_ts = future_start_ts(24)

        # (a) Schema check across all 6 bookmakers × full market catalog
        for book, markets in ALL_MARKET_CATALOG.items():
            for market in markets:
                with self.subTest(schema=f'{book}/{market}'):
                    leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, market=market)
                    for key in FIELDS:
                        self.assertIn(key, leg, f'Missing FIELDS key {key} on {book}/{market}')
                        self.assertIsNotNone(leg[key], f'None FIELDS key {key} on {book}/{market}')
                    self.assertTrue(leg['deep_link']['event_url'].startswith('https://'))
                    self.assertEqual(leg['deep_link']['native_event_id'], leg['fixture'])
                    self.assertEqual(leg['deep_link']['native_market_id'], leg['market_id'])
                    self.assertEqual(leg['deep_link']['native_selection_id'], leg['selection_id'])

        # (b) Complete real-Chromium E2E matrix: 1 click + live HUD (page before, match after)
        full_matrix = [
            # FortunaSK: moneyline, Euro 0:1 vs 1:0, comma/Unicode minus & stripped heading, totals
            ('FortunaSK', 'moneyline', {}, None),
            ('FortunaSK', 'moneyline_ot', {}, None),
            ('FortunaSK', 'handicap_side', {'fortuna_heading_variant': 'unicode_comma'}, None),
            ('FortunaSK', 'handicap_side', {'fortuna_heading_variant': 'stripped'}, None),
            ('FortunaSK', 'handicap_euro', {'fortuna_heading_variant': 'exact'}, None),
            ('FortunaSK', 'handicap_euro', {'fortuna_heading_variant': 'stripped'}, None),
            ('FortunaSK', 'totals', {'fortuna_heading_variant': 'unicode_comma'}, None),
            ('FortunaSK', 'totals', {'fortuna_heading_variant': 'stripped'}, None),
            # NikeSK: 2-way Moneyline (no trailing number) + period Handicap & Totals
            ('NikeSK', 'moneyline', {}, None),
            ('NikeSK', 'moneyline_ot', {}, None),
            ('NikeSK', 'handicap_period', {}, None),
            ('NikeSK', 'totals_period', {}, None),
            # Tipos: 2-way Moneyline + tabbed Handicap, Euro Handicap, Totals (?gameGroup= HUD strip)
            ('Tipos', 'moneyline', {}, None),
            ('Tipos', 'moneyline_ot', {}, None),
            ('Tipos', 'handicap_minus', {}, 'Handicap'),
            ('Tipos', 'handicap_euro', {}, 'Handicap'),
            ('Tipos', 'totals_points', {}, 'Body'),
            # Synottip: 2-way Moneyline + tabbed Handicap, Euro Handicap, Totals (?gameGroup= HUD strip)
            ('Synottip', 'moneyline', {}, None),
            ('Synottip', 'moneyline_ot', {}, None),
            ('Synottip', 'handicap', {}, 'Handicap'),
            ('Synottip', 'handicap_euro', {}, 'Handicap'),
            ('Synottip', 'totals', {}, 'Góly'),
            ('Synottip', 'totals_points', {}, 'Body'),
            # TipsportSK: DC 02, Moneyline, Asian Handicap, Totals
            ('TipsportSK', 'double_chance_away', {}, None),
            ('TipsportSK', 'moneyline', {}, None),
            ('TipsportSK', 'handicap', {}, None),
            ('TipsportSK', 'totals', {}, None),
            ('TipsportSK', 'totals_ot_points', {}, None),
            # Stake: Moneyline, Betradar mkt88000016 Handicap (1714/1715), soccer/1H/hockey Totals
            #        across both 4-level & 5-level header wrappers and short/full total text
            ('Stake', 'moneyline', {}, None),
            ('Stake', 'moneyline_ot', {}, None),
            ('Stake', 'handicap', {}, None),
            ('Stake', 'handicap_hockey', {}, None),
            ('Stake', 'totals_soccer', {'stake_wrapper_depth': 4}, None),
            ('Stake', 'totals_soccer', {'stake_wrapper_depth': 5, 'stake_total_full_text': True}, None),
            ('Stake', 'totals_half', {'stake_wrapper_depth': 5}, 'tab-1st2ndhalfmarkets'),
            ('Stake', 'totals', {'stake_wrapper_depth': 4, 'stake_total_full_text': True}, None),
            # MonacoBetSK: DualSoft cross-origin OOPIF across 1x2, Totals, Handicap
            ('MonacoBetSK', 'winner', {}, None),
            ('MonacoBetSK', 'totals', {}, None),
            ('MonacoBetSK', 'handicap', {}, None),
        ]
        for book, market, extra_cfg, tab_action in full_matrix:
            with self.subTest(e2e=f'{book}/{market}', cfg=extra_cfg):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    market=market,
                    hydration_delay_ms=20,
                    cookie_banner=True,
                    **extra_cfg,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, market=market)
                other_book = 'FortunaSK' if book != 'FortunaSK' else 'Tipos'
                other = make_leg(other_book, start=start_ts, price=2.10)

                # Verify HUD state:'page' BEFORE click on representative markets of each bookmaker
                if market in ('handicap_side', 'handicap_euro', 'moneyline', 'handicap_period',
                              'totals_period', 'handicap', 'totals', 'totals_soccer', 'totals_half'):
                    self._assert_page_hud_before_click(book, leg, other, tab_action=tab_action)

                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], True, f'{book}/{market} ({extra_cfg}): {res}')
                self.assertIs(res.get('editable'), True, res)
                self.assertEqual(res['price'], DEFAULT_PRICE)
                price_clicks = self._assert_safe_page(page, expect_price_clicks=1)
                self.assertEqual(price_clicks[0]['price'], 'correct')

                # Both Tipos & Synottip tabbed markets push ?gameGroup= and HUD strips it cleanly
                if book in ('Tipos', 'Synottip') and tab_action:
                    self.assertIn('?gameGroup=', page.url)

                # Live HUD state:'match' after click
                tick, hud, _ = self._mount_card(page, leg, other)
                self.assertTrue(tick())
                state = hud.read_state()
                self.assertTrue(state['mounted'])
                self.assertIn('Kurz sa zhoduje', state['quoteText'], state)
                self.assertIn('Odporúčaný vklad', state['stakeText'], state)
                self._assert_safe_page(page, expect_price_clicks=1)

    # -----------------------------------------------------------------------
    # 15. Profile-mode opt-in click-to-betslip & safety guards across ALL 6
    # -----------------------------------------------------------------------
    def test_profile_empty_slip_click_and_safety_guards_all_six_bookmakers(self):
        start_ts = future_start_ts(24)

        # Fail-closed parser checks (omitted / False / "true" / 1 -> False; only literal True -> True)
        self.assertIs(prefill.parse_allow_profile_click({'allow_profile_empty_slip_click': True}), True)
        for bad_req in (
            {},
            {'allow_profile_empty_slip_click': False},
            {'allow_profile_empty_slip_click': 'true'},
            {'allow_profile_empty_slip_click': 1},
            {'allow_profile_empty_slip_click': None},
        ):
            self.assertIs(prefill.parse_allow_profile_click(bad_req), False, bad_req)

        # (a) Default OFF / omitted / "true" / 1 -> 0 clicks, read-only HUD mounts cleanly (ALL 6)
        for book in ALL_BOOKMAKERS:
            for flag in (False, None, 'true', 1):
                with self.subTest(bookmaker=book, mode='default_off', flag=flag):
                    self.cluster.reset_all()
                    self.cluster.server(book).configure(
                        start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=15,
                        cookie_banner=True, logged_in=True,
                    )
                    leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                    other = make_leg('NikeSK' if book != 'NikeSK' else 'FortunaSK', start=start_ts, price=2.15)
                    card = self._build_card(leg, other)
                    page = self._new_page()
                    with patch.object(prefill.subprocess, 'run') as open_proc:
                        if flag is None:
                            out = prefill.attempt_profile_click(page, card, leg=leg)
                        else:
                            out = prefill.attempt_profile_click(
                                page, card, allow_profile_empty_slip_click=flag, leg=leg,
                            )
                        self.assertEqual(
                            {k: out[k] for k in ('attempted', 'clicked', 'skipped_reason')},
                            {'attempted': False, 'clicked': False, 'skipped_reason': None},
                        )
                        self.assertNotIn('profile_click_note', card[0])
                        self._wait_correct_offer(page, book, timeout=4000)
                        tick = prefill.install_card(page, card)
                        hud = ClosedShadowHudInspector(page)
                        self.addCleanup(hud.close)
                        self.assertTrue(tick())
                        st = hud.read_state()
                        self.assertTrue(st['mounted'])
                        self.assertIn('Tiket nepotvrdený', st['quoteText'])
                        self.assertEqual(st['noticeAttr'], '')
                        self._assert_safe_page(page, expect_price_clicks=0)
                        open_proc.assert_not_called()

        # (b) allow_profile_empty_slip_click=True + 100% empty slip (logged_in=True) -> max 1 click, HUD match (ALL 6)
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, mode='empty_slip_click'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, logged_in=True, foreign_slip=False,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg('NikeSK' if book != 'NikeSK' else 'FortunaSK', start=start_ts, price=2.15)
                card = self._build_card(leg, other)
                page = self._new_page()
                with patch.object(prefill.subprocess, 'run') as open_proc:
                    out = prefill.attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=True, leg=leg,
                    )
                    self.assertEqual(
                        {k: out[k] for k in ('attempted', 'clicked', 'skipped_reason')},
                        {'attempted': True, 'clicked': True, 'skipped_reason': None},
                        (book, out),
                    )
                    self.assertNotIn('profile_click_note', card[0])
                    tick = prefill.install_card(page, card)
                    hud = ClosedShadowHudInspector(page)
                    self.addCleanup(hud.close)
                    self.assertTrue(tick())
                    st = hud.read_state()
                    self.assertTrue(st['mounted'])
                    self.assertIn('Kurz sa zhoduje', st['quoteText'], st)
                    self.assertEqual(st['noticeAttr'], '')
                    price_clicks = self._assert_safe_page(page, expect_price_clicks=1)
                    self.assertEqual(price_clicks[0]['price'], 'correct')
                    open_proc.assert_not_called()

        # (c) allow_profile_empty_slip_click=True + non-empty slip (foreign_slip=True) -> 0 clicks, slip untouched, notice (ALL 6)
        foreign_slip_checks = {
            'FortunaSK': ('[data-test="betslip-leg"]', 'Gamma - Delta'),
            'NikeSK': ('#te-pick-simple-999-999', 'cudzí tip'),
            'Tipos': ('[data-test-role="tips__item"]', 'Other - Event'),
            'Synottip': ('[data-test-role="tips__item"]', 'Other - Event'),
            'TipsportSK': ('[data-atid="oppRow||999||888||1.80||7777777"]', 'Other - Event'),
            'Stake': ('[data-testid="neo-betslip-count"]', '1'),
            'MonacoBetSK': ('[data-ds-betslip-item]', 'Gamma - Delta'),
        }
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, mode='foreign_slip_refuse'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, logged_in=True, foreign_slip=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg('NikeSK' if book != 'NikeSK' else 'FortunaSK', start=start_ts, price=2.15)
                card = self._build_card(leg, other)
                page = self._new_page()
                with patch.object(prefill.subprocess, 'run') as open_proc:
                    out = prefill.attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=True, leg=leg,
                    )
                    self.assertEqual(
                        {k: out[k] for k in ('attempted', 'clicked', 'skipped_reason')},
                        {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'},
                        (book, out),
                    )
                    # Existing foreign slip MUST remain completely untouched
                    sel, expected_txt = foreign_slip_checks[book]
                    target_frame = self._target_frame(page, book)
                    self.assertEqual(target_frame.locator(sel).count(), 1, f'{book} foreign slip modified')
                    self.assertIn(expected_txt, target_frame.locator(sel).first.inner_text())

                    tick = prefill.install_card(page, card)
                    hud = ClosedShadowHudInspector(page)
                    self.addCleanup(hud.close)
                    self.assertTrue(tick())
                    st = hud.read_state()
                    self.assertTrue(st['mounted'])
                    self.assertEqual(st['noticeAttr'], 'profile-click', st)
                    self.assertEqual(st['noticeRole'], 'status', st)
                    self.assertIn('nie je prázdny', st['noticeText'], st)
                    self.assertNotIn('Kurz sa zhoduje', st['quoteText'], st)
                    self._assert_safe_page(page, expect_price_clicks=0)
                    open_proc.assert_not_called()

        # (d) Tipos & Synottip allow_profile_empty_slip_click=True + otb_enabled=True -> 0 clicks, OTB notice
        for book in ('Tipos', 'Synottip'):
            with self.subTest(bookmaker=book, mode='otb_enabled_profile_refuse'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, logged_in=True, otb_enabled=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg('FortunaSK', start=start_ts, price=2.15)
                card = self._build_card(leg, other)
                page = self._new_page()
                with patch.object(prefill.subprocess, 'run') as open_proc:
                    out = prefill.attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=True, leg=leg,
                    )
                    self.assertEqual(
                        {k: out[k] for k in ('attempted', 'clicked', 'skipped_reason')},
                        {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_otb_enabled'},
                        (book, out),
                    )
                    tick = prefill.install_card(page, card)
                    hud = ClosedShadowHudInspector(page)
                    self.addCleanup(hud.close)
                    self.assertTrue(tick())
                    st = hud.read_state()
                    self.assertTrue(st['mounted'])
                    self.assertEqual(st['noticeAttr'], 'profile-click', st)
                    self.assertEqual(st['noticeRole'], 'status', st)
                    self.assertIn('One-Tap-Bet', st['noticeText'], st)
                    self._assert_safe_page(page, expect_price_clicks=0)
                    open_proc.assert_not_called()

        # (e) manual_review=True + allow_profile_empty_slip_click=True -> 0 clicks, manual_review notice (ALL 6)
        for book in ALL_BOOKMAKERS:
            with self.subTest(bookmaker=book, mode='manual_review_profile_refuse'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=15,
                    cookie_banner=True, logged_in=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE, verified=False)
                other = make_leg('NikeSK' if book != 'NikeSK' else 'FortunaSK', start=start_ts, price=2.15, verified=False)
                card = self._build_card(leg, other, manual_review=True)
                page = self._new_page()
                with patch.object(prefill.subprocess, 'run') as open_proc:
                    out = prefill.attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=True,
                        leg=dict(leg, verified=False, manual_review=True),
                    )
                    self.assertEqual(
                        {k: out[k] for k in ('attempted', 'clicked', 'skipped_reason')},
                        {'attempted': False, 'clicked': False, 'skipped_reason': 'manual_review'},
                        (book, out),
                    )
                    tick = prefill.install_card(page, card)
                    hud = ClosedShadowHudInspector(page)
                    self.addCleanup(hud.close)
                    self.assertTrue(tick())
                    st = hud.read_state()
                    self.assertTrue(st['mounted'])
                    self.assertEqual(st['noticeAttr'], 'profile-click', st)
                    self.assertEqual(st['noticeRole'], 'status', st)
                    self.assertIn('Manuálna kontrola', st['noticeText'], st)
                    self.assertEqual(st['calc']['verdictText'], 'Len prepočet — over oba tikety a pravidlá')
                    self._assert_safe_page(page, expect_price_clicks=0)
                    open_proc.assert_not_called()

    # -----------------------------------------------------------------------
    # 15b. Profile click post-click confirmation failure -> truthful UNCERTAIN
    #      state (clicked is None, 'Klik prebehol', NEVER 'bez kliknutia', 1 click)
    # -----------------------------------------------------------------------
    def test_profile_click_unconfirmed_reports_uncertain_never_bez_kliknutia(self):
        start_ts = future_start_ts(24)
        for book in ('FortunaSK', 'Tipos'):
            with self.subTest(bookmaker=book):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    hydration_delay_ms=20,
                    cookie_banner=True,
                    logged_in=True,
                    foreign_slip=False,
                    drop_click_confirm=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg('NikeSK', start=start_ts, price=2.15)
                card = self._build_card(leg, other)
                page = self._new_page()

                orig_wait = page.wait_for_function

                def fast_verify_wait(expression, *, arg=None, polling='raf', timeout=None):
                    if isinstance(arg, dict) and arg.get('verify') is True:
                        timeout = min(timeout, 600) if timeout is not None else 600
                    return orig_wait(expression, arg=arg, polling=polling, timeout=timeout)

                with patch.object(page, 'wait_for_function', side_effect=fast_verify_wait), \
                     patch.object(prefill.subprocess, 'run') as open_proc:
                    outcome = prefill.attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=True, leg=leg,
                    )

                    # Real odds button clicked EXACTLY ONCE (max-1-click, 0 retries, 0 traps, 0 stake writes)
                    price_clicks = self._assert_safe_page(page, expect_price_clicks=1)
                    self.assertEqual(price_clicks[0]['price'], 'correct')

                    # Truthful UNCERTAIN outcome: clicked is None (never False!), click_unconfirmed
                    self.assertIs(outcome['attempted'], True, (book, outcome))
                    self.assertIsNone(outcome['clicked'], (book, outcome))
                    self.assertIsNot(outcome['clicked'], False, (book, outcome))
                    self.assertEqual(outcome['skipped_reason'], 'click_unconfirmed', (book, outcome))

                    note = card[0].get('profile_click_note', '')
                    self.assertIn('Klik prebehol', note, (book, note))
                    self.assertNotIn('bez kliknutia', note.lower(), (book, note))

                    # Read-only HUD mounts cleanly with the truthful post-click warning notice
                    tick = prefill.install_card(page, card)
                    hud = ClosedShadowHudInspector(page)
                    self.addCleanup(hud.close)
                    self.assertTrue(tick())
                    st = hud.read_state()
                    self.assertTrue(st['mounted'], st)
                    self.assertEqual(st['noticeAttr'], 'profile-click', st)
                    self.assertEqual(st['noticeRole'], 'status', st)
                    self.assertIn('Klik prebehol', st['noticeText'], st)
                    self.assertNotIn('bez kliknutia', st['noticeText'].lower(), st)
                    self._assert_safe_page(page, expect_price_clicks=1)
                    open_proc.assert_not_called()

    # -----------------------------------------------------------------------
    # 16. Dual-leg /hud-pair + open_cards with allow_profile_empty_slip_click=True
    #     Concurrent launch, storno order, and mixed empty vs non-empty guard
    # -----------------------------------------------------------------------
    def test_dual_leg_hud_pair_profile_click_storno_order_and_mixed_guard(self):
        start_ts = future_start_ts(24)
        # Pass Synottip (rank 5, non-empty slip) first and FortunaSK (rank 1, empty slip) second
        syn = make_leg('Synottip', start=start_ts, price=2.10)
        fort = make_leg('FortunaSK', start=start_ts, price=2.15)
        self.cluster.server('Synottip').configure(
            start=start_ts, price=2.10, hydration_delay_ms=25, cookie_banner=True,
            logged_in=True, foreign_slip=True,
        )
        self.cluster.server('FortunaSK').configure(
            start=start_ts, price=2.15, hydration_delay_ms=25, cookie_banner=True,
            logged_in=True, foreign_slip=False,
        )

        pair_req, _, state, reval_res, _ = _make_pair_state(syn, fort, stakes=(12.0, 12.0))
        self.inspector.set_arb(state, reval_res)

        captured_states = {}
        captured_threads = []
        ready_barrier = threading.Barrier(2)
        orig_install = prefill.install_card
        orig_open_cards = prefill.open_cards

        def observing_install(page, card, *args, **kwargs):
            tick = orig_install(page, card, *args, **kwargs)
            book = card[0]['bookmaker']
            ready_barrier.wait(timeout=20)
            hud = ClosedShadowHudInspector(page)
            try:
                captured_states[book] = hud.read_state()
            finally:
                hud.close()
            safety = self._collect_frame_safety(page)
            foreign_text = (
                page.locator('[data-test-role="tips__item"]').first.inner_text()
                if book == 'Synottip' and page.locator('[data-test-role="tips__item"]').count() == 1
                else ''
            )
            captured_states[f'{book}_safety'] = dict(
                price_clicks=safety['price_clicks'],
                traps=safety['traps'],
                submits=safety['submits'],
                stake_writes=safety['stake_writes'],
                errors=safety['errors'],
                foreign_text=foreign_text,
            )
            return tick

        def tracking_open_cards(items, **kw):
            results, threads = orig_open_cards(items, **kw)
            captured_threads.extend(threads)
            return results, threads

        offline_private = make_offline_private_page(
            self.cluster, self._exe, use_temp_profile_dir=True,
        )
        req_payload = dict(pair_req, allow_profile_empty_slip_click=True)
        try:
            with self._ephemeral_helper_server() as port, \
                 patch.object(prefill, 'inspector_get', side_effect=self._inspector_http_get), \
                 patch.object(prefill, 'private_page', offline_private), \
                 patch.object(prefill, 'install_card', observing_install), \
                 patch.object(prefill, 'open_cards', tracking_open_cards), \
                 patch.object(prefill.subprocess, 'run') as open_proc:
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
                try:
                    conn.request(
                        'POST',
                        '/hud-pair',
                        json.dumps(req_payload),
                        {
                            'Host': prefill.HOST,
                            'Origin': prefill.ORIGIN,
                            'Content-Type': 'application/json',
                        },
                    )
                    resp = conn.getresponse()
                    status_code = resp.status
                    body = json.loads(resp.read().decode('utf-8'))
                finally:
                    conn.close()
                open_proc.assert_not_called()
        finally:
            for t in captured_threads:
                t._cancel.set()
            for t in captured_threads:
                t.join(timeout=10)
                self.assertFalse(t.is_alive(), f'Worker {t.name} leaked after /hud-pair')

        self.assertEqual(status_code, 200, body)
        self.assertEqual(len(body['legs']), 2, body)
        by_book = {entry['bookmaker']: entry for entry in body['legs']}
        self.assertEqual(by_book['FortunaSK']['status'], 'launched', by_book)
        self.assertEqual(by_book['Synottip']['status'], 'launched', by_book)
        self.assertEqual(
            {k: by_book['FortunaSK']['profile_click'][k] for k in ('attempted', 'clicked', 'skipped_reason')},
            {'attempted': True, 'clicked': True, 'skipped_reason': None},
        )
        self.assertEqual(
            {k: by_book['Synottip']['profile_click'][k] for k in ('attempted', 'clicked', 'skipped_reason')},
            {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'},
        )
        self.assertIn('Pridané na prázdny tiket: FortunaSK', body['message'])

        # Verify storno execution order on BOTH HUDs: #1 FortunaSK before #2 Synottip
        for book in ('FortunaSK', 'Synottip'):
            st = captured_states[book]
            self.assertTrue(st['mounted'])
            storno_only = [line for line in st['stornoLines'] if 'najprv' in line or 'po prijatí' in line]
            self.assertEqual(len(storno_only), 2, st['stornoLines'])
            self.assertTrue(storno_only[0].startswith('FortunaSK · 1. najprv — podmienené online storno'), storno_only)
            self.assertTrue(storno_only[1].startswith('Synottip · 2. až po prijatí 1. nohy — iba telefonická žiadosť'), storno_only)

        # Leg 1 (FortunaSK empty slip): clicked once, live slip matched in HUD, 0 stake writes, 0 submit traps
        f_st = captured_states['FortunaSK']
        f_safe = captured_states['FortunaSK_safety']
        self.assertIn('Kurz sa zhoduje', f_st['quoteText'], f_st)
        self.assertEqual(f_st['noticeAttr'], '')
        self.assertEqual(len(f_safe['price_clicks']), 1, f_safe)
        self.assertEqual(f_safe['price_clicks'][0]['price'], 'correct')
        self.assertEqual(f_safe['traps'], [])
        self.assertEqual(f_safe['submits'], [])
        self.assertEqual(f_safe['stake_writes'], [])
        self.assertEqual(f_safe['errors'], [])

        # Leg 2 (Synottip non-empty slip): 0 clicks, existing slip untouched, read-only HUD with notice
        s_st = captured_states['Synottip']
        s_safe = captured_states['Synottip_safety']
        self.assertEqual(s_st['noticeAttr'], 'profile-click', s_st)
        self.assertEqual(s_st['noticeRole'], 'status', s_st)
        self.assertIn('nie je prázdny', s_st['noticeText'], s_st)
        self.assertNotIn('Kurz sa zhoduje', s_st['quoteText'], s_st)
        self.assertEqual(s_safe['price_clicks'], [], s_safe)
        self.assertIn('Other - Event', s_safe['foreign_text'])
        self.assertEqual(s_safe['traps'], [])
        self.assertEqual(s_safe['submits'], [])
        self.assertEqual(s_safe['stake_writes'], [])
        self.assertEqual(s_safe['errors'], [])

        # Verify WINDOWS locks released cleanly
        for book in ('Synottip', 'FortunaSK'):
            acquired = prefill.WINDOWS[book].acquire(blocking=False)
            if acquired:
                prefill.WINDOWS[book].release()
            self.assertTrue(acquired, f'{book} window lock leaked')

    # -----------------------------------------------------------------------
    # 17. Passive GET /status verification matching locked contract #9
    # -----------------------------------------------------------------------
    def test_passive_get_status_http_contract_and_no_side_effects(self):
        expected_keys = {
            'status', 'ok', 'passive', 'version', 'support_matrix_version',
            'chrome_ready', 'busy', 'state', 'open_guest_windows',
            'open_guest_window_warning', 'active_books',
            'profile_empty_slip_click_supported', 'empty_slip_guard',
            'stake_input_guard', 'stake_input_prefill_supported',
        }
        self.cluster.reset_all()
        with self._ephemeral_helper_server() as port, \
             patch.object(prefill, 'sync_playwright', side_effect=AssertionError('must not launch Chrome')), \
             patch.object(prefill.subprocess, 'Popen', side_effect=AssertionError('must not spawn process')), \
             patch.object(prefill.subprocess, 'run', side_effect=AssertionError('must not run subprocess')), \
             patch.object(prefill, 'proxy_config', side_effect=AssertionError('must not read proxy.json')), \
             patch.object(prefill, 'inspector_get', side_effect=AssertionError('must not hit network')):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('GET', '/status', headers={'Host': prefill.HOST, 'Origin': prefill.ORIGIN})
                resp = conn.getresponse()
                raw = resp.read().decode('utf-8')
                self.assertEqual(resp.status, 200, raw)
                payload = json.loads(raw)

                # CORS preflight on /status
                conn.request('OPTIONS', '/status', headers={'Host': prefill.HOST, 'Origin': prefill.ORIGIN})
                opt_resp = conn.getresponse()
                opt_resp.read()
                self.assertEqual(opt_resp.status, 200)
                self.assertEqual(opt_resp.getheader('Access-Control-Allow-Methods'), 'GET')

                # Wrong Origin / Host rejected with 403
                for bad_host, bad_origin in (
                    (prefill.HOST, 'http://evil.invalid'),
                    ('localhost:18791', prefill.ORIGIN),
                ):
                    conn.request('GET', '/status', headers={'Host': bad_host, 'Origin': bad_origin})
                    bad_resp = conn.getresponse()
                    bad_resp.read()
                    self.assertEqual(bad_resp.status, 403)
            finally:
                conn.close()

        self.assertEqual(set(payload.keys()), expected_keys)
        self.assertEqual(payload['status'], 'ok')
        self.assertIs(payload['ok'], True)
        self.assertIs(payload['passive'], True)
        self.assertEqual(payload['version'], '1.0.0')
        self.assertIsInstance(payload['support_matrix_version'], str)
        self.assertTrue(payload['support_matrix_version'])
        self.assertIsInstance(payload['chrome_ready'], bool)
        self.assertIs(payload['busy'], False)
        self.assertEqual(payload['state'], 'idle')
        self.assertEqual(payload['open_guest_windows'], 0)
        self.assertIs(payload['open_guest_window_warning'], False)
        self.assertEqual(payload['active_books'], [])
        self.assertIs(payload['empty_slip_guard'], True)
        self.assertIs(payload['stake_input_guard'], True)
        self.assertEqual(
            payload['profile_empty_slip_click_supported'],
            {book: True for book in ALL_BOOKMAKERS},
        )
        self.assertEqual(
            payload['stake_input_prefill_supported'],
            {book: True for book in ALL_BOOKMAKERS},
        )
        for forbidden in ('proxy.json', 'surebet-private', '/Users/', '/Applications/', 'password', 'secret'):
            self.assertNotIn(forbidden, raw)
        for book in ALL_BOOKMAKERS:
            self.assertEqual(self.cluster.server(book).requests, [], f'GET /status contacted {book}')

    # -----------------------------------------------------------------------
    # Helper for thread-safe offline HTTP POST (/prefill, /hud, /attempt)
    # -----------------------------------------------------------------------
    def _post_helper_single_leg(
        self,
        path: str,
        payload: dict,
        book: str,
        *,
        post_select_js: str | None = None,
    ) -> tuple[int, dict, dict]:
        """POST to an ephemeral local Handler and capture multi-frame safety + HUD state cleanly."""
        captured: dict = {'hud': None, 'safety': None, 'stake_input_val': None, 'payout_text': None}
        reply_done = threading.Event()
        page_closed = threading.Event()
        cluster = self.cluster
        exe = self._exe
        outer = self

        @contextmanager
        def offline_managed_page(pw, bk):
            browser = pw.chromium.launch(
                executable_path=exe,
                headless=True,
                args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            )
            try:
                ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
                ctx.add_init_script(HARNESS_INIT_SCRIPT)
                bridge = OfflineRouteBridge(cluster)
                bridge.attach(ctx)
                page = ctx.new_page()
                page._console_errors = []
                page._page_errors = []
                page.on('pageerror', lambda err: page._page_errors.append(str(err)))
                page.on(
                    'console',
                    lambda msg: page._console_errors.append(msg.text)
                    if msg.type == 'error' and 'Failed to load resource' not in msg.text
                    else None,
                )
                orig_wait = page.wait_for_timeout

                def managed_wait(timeout_ms):
                    if reply_done.is_set():
                        if captured['safety'] is None:
                            captured['safety'] = outer._collect_frame_safety(page)
                        try:
                            tf = outer._target_frame(page, bk, timeout=0.5)
                            inp = tf.locator(BOOKMAKER_STAKE_INPUT_SELECTORS).first
                            if inp.count() == 1:
                                captured['stake_input_val'] = inp.input_value()
                            pay_sel = BOOKMAKER_PAYOUT_SELECTORS.get(bk)
                            if pay_sel and tf.locator(pay_sel).count() == 1:
                                captured['payout_text'] = tf.locator(pay_sel).first.inner_text()
                        except Exception:
                            pass
                        page.close()
                        page_closed.set()
                        return
                    return orig_wait(min(timeout_ms, 80))

                page.wait_for_timeout = managed_wait
                try:
                    yield page
                finally:
                    if captured['safety'] is None:
                        try:
                            if not page.is_closed():
                                captured['safety'] = outer._collect_frame_safety(page)
                        except Exception:
                            pass
                    page_closed.set()
            finally:
                browser.close()

        orig_install = prefill.install_card
        orig_select_once = prefill.select_once

        def observing_install(page, card, *args, **kwargs):
            tick = orig_install(page, card, *args, **kwargs)
            hud = ClosedShadowHudInspector(page)
            try:
                captured['hud'] = hud.read_state()
            finally:
                hud.close()
            captured['safety'] = outer._collect_frame_safety(page)
            try:
                tf = outer._target_frame(page, book, timeout=1.0)
                inp = tf.locator(BOOKMAKER_STAKE_INPUT_SELECTORS).first
                if inp.count() == 1:
                    captured['stake_input_val'] = inp.input_value()
                pay_sel = BOOKMAKER_PAYOUT_SELECTORS.get(book)
                if pay_sel and tf.locator(pay_sel).count() == 1:
                    captured['payout_text'] = tf.locator(pay_sel).first.inner_text()
            except Exception:
                pass
            return tick

        def hooked_select_once(page, target, result, denied, *args, **kwargs):
            out = orig_select_once(page, target, result, denied, *args, **kwargs)
            if post_select_js and result.get('added') is True:
                tf = outer._target_frame(page, target.get('bookmaker', book), timeout=2.0)
                tf.evaluate(post_select_js)
            return out

        with self._ephemeral_helper_server() as port, \
             patch.object(prefill, 'inspector_get', side_effect=self._inspector_http_get), \
             patch.object(prefill, 'revalidate', side_effect=self._inspector_http_revalidate), \
             patch.object(prefill, 'guest_page', offline_managed_page), \
             patch.object(prefill, 'private_page', offline_managed_page), \
             patch.object(prefill, 'install_card', observing_install), \
             patch.object(prefill, 'select_once', hooked_select_once), \
             patch.object(prefill.subprocess, 'run') as open_proc:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
            try:
                conn.request(
                    'POST',
                    path,
                    json.dumps(payload),
                    {
                        'Host': prefill.HOST,
                        'Origin': prefill.ORIGIN,
                        'Content-Type': 'application/json',
                    },
                )
                resp = conn.getresponse()
                status_code = resp.status
                body = json.loads(resp.read().decode('utf-8'))
            finally:
                conn.close()
                reply_done.set()
            page_closed.wait(timeout=10)
            # Wait briefly for handler finally block to release locks
            lock_deadline = time.monotonic() + 5.0
            while time.monotonic() < lock_deadline:
                if not prefill.BUSY.locked() and not prefill.WINDOWS[book].locked():
                    break
                time.sleep(0.05)
            open_proc.assert_not_called()

        self.assertFalse(prefill.BUSY.locked(), 'BUSY lock leaked after helper POST')
        self.assertFalse(prefill.WINDOWS[book].locked(), f'{book} window lock leaked after helper POST')
        return status_code, body, captured

    # -----------------------------------------------------------------------
    # 18. MonacoBetSK cross-origin OOPIF + nested 2-level iframe + top HUD sync
    # -----------------------------------------------------------------------
    def test_monacobet_oopif_happy_path_nested_and_live_hud_sync(self):
        start_ts = future_start_ts(24)
        other = make_leg('FortunaSK', start=start_ts, price=2.10)

        cases = [
            ('winner_single_oopif', 'winner', DEFAULT_EVENT, False),
            ('totals_endash_oopif', 'totals', 'Alpha \u2013 Beta', False),
            ('handicap_oopif', 'handicap', DEFAULT_EVENT, False),
            ('nested_2level_oopif', 'winner', DEFAULT_EVENT, True),
        ]
        for label, market, ev_name, nested in cases:
            with self.subTest(case=label):
                self.cluster.reset_all()
                self.bridge.reset_logs()
                self.cluster.server('MonacoBetSK').configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    market=market,
                    event_name=ev_name,
                    hydration_delay_ms=25,
                    cookie_banner=True,
                    nested_iframe=nested,
                )
                leg = make_leg('MonacoBetSK', start=start_ts, price=DEFAULT_PRICE, market=market, event_name=ev_name)

                # Before click: read-only HUD mounts on TOP frame while probing cross-origin OOPIF
                self._assert_page_hud_before_click('MonacoBetSK', leg, other)

                # Prefill inside cross-origin OOPIF
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], True, f'{label} failed: {res}')
                self.assertIs(res.get('editable'), True, res)
                self.assertEqual(res['price'], DEFAULT_PRICE)
                self.assertEqual(
                    res.get('iframe_target'),
                    {'origin': f'https://{MONACOBET_IFRAME_HOST}', 'attached': True},
                    res,
                )

                # Verify real cross-origin OOPIF boundary (and 2-level wrapper when nested=True)
                frame_urls = [f.url for f in page.frames if not f.is_detached()]
                self.assertTrue(page.url.startswith('https://kurzy.monacobet.sk/kurzy'), page.url)
                self.assertTrue(
                    any(u.startswith(f'https://{MONACOBET_IFRAME_HOST}/') for u in frame_urls),
                    f'Expected cross-origin OOPIF in {frame_urls}',
                )
                if nested:
                    self.assertTrue(
                        any(u.startswith('https://kurzy.monacobet.sk/wrapper') for u in frame_urls),
                        f'Expected nested wrapper iframe in {frame_urls}',
                    )

                # Exactly 1 click inside the OOPIF origin, 0 submits/traps/stake writes/errors across ALL frames
                price_clicks = self._assert_safe_page(page, expect_price_clicks=1, expect_stake_writes=0)
                self.assertEqual(price_clicks[0]['price'], 'correct')
                self.assertEqual(price_clicks[0]['origin'], f'https://{MONACOBET_IFRAME_HOST}')

                # Mount HUD on TOP frame (ClosedShadowHudInspector inspects top-frame document only!)
                tick, hud, _ = self._mount_card(page, leg, other, stakes=(12.0, 12.0))
                self.assertTrue(tick())
                st0 = hud.read_state()
                self.assertTrue(st0['mounted'], 'Top-frame HUD must mount on kurzy.monacobet.sk')
                self.assertEqual(st0['title'], 'Kontrola · MonacoBetSK')
                self.assertIn('Kurz sa zhoduje', st0['quoteText'], st0)
                self.assertIn('220, 246, 232', st0['quoteBg'])  # #dcf6e8
                self.assertEqual(st0['calc']['verdictText'], 'Pokračovať (stále surebet)')

                # Live odds mutation INSIDE the cross-origin OOPIF -> TOP-FRAME HUD updates live!
                iframe = self._target_frame(page, 'MonacoBetSK')
                iframe.evaluate('window.__mutateSlipOdds(1.85)')
                self.assertTrue(tick())
                st_drift = hud.read_state()
                self.assertEqual(st_drift['title'], 'Kurz sa zmenil', st_drift)
                self.assertIn('Inspector 2.1 · tiket 1.85', st_drift['quoteText'], st_drift)
                self.assertIn('254, 226, 223', st_drift['quoteBg'])  # #fee2df
                self.assertIn('1,85', st_drift['calc']['prices'], st_drift['calc'])
                self.assertEqual(st_drift['calc']['verdictText'], 'Zrušiť — nepodávať')

                self._assert_safe_page(page, expect_price_clicks=1, expect_stake_writes=0)

    # -----------------------------------------------------------------------
    # 19. MonacoBetSK OOPIF fail-closed traps (wrong origin, duplicate, missing,
    #     HTTP 403 inside iframe, OTB, submit click trap inside iframe)
    # -----------------------------------------------------------------------
    def test_monacobet_oopif_fail_closed_traps(self):
        start_ts = future_start_ts(24)

        fail_cases = [
            ('wrong_iframe_origin', dict(wrong_iframe_origin=True)),
            ('duplicate_iframe', dict(duplicate_iframe=True)),
            ('missing_iframe', dict(missing_iframe=True)),
            ('iframe_403', dict(iframe_403=True)),
            ('otb_enabled', dict(otb_enabled=True)),
        ]
        for label, extra_cfg in fail_cases:
            with self.subTest(trap=label):
                self.cluster.reset_all()
                self.cluster.server('MonacoBetSK').configure(
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    hydration_delay_ms=15,
                    cookie_banner=True,
                    **extra_cfg,
                )
                leg = make_leg('MonacoBetSK', start=start_ts, price=DEFAULT_PRICE, until=time.time() + 2.0)
                page = self._new_page()
                res = prefill.inspect_attempt(page, leg)
                self.assertIs(res['added'], False, f'MonacoBet {label} unexpectedly added: {res}')
                if label == 'wrong_iframe_origin':
                    self.assertGreaterEqual(
                        len(self.cluster.monacobet_evil_iframe_server.requests),
                        1,
                        'Evil origin iframe should have actually loaded to prove strict origin rejection',
                    )
                self._assert_safe_page(page, expect_price_clicks=0, expect_stake_writes=0)

        # Verify submit traps inside OOPIF are genuinely armed while prefill triggers 0 submit clicks
        with self.subTest(trap='oopif_submit_trap_armed'):
            self.cluster.reset_all()
            self.cluster.server('MonacoBetSK').configure(
                start=start_ts,
                price=DEFAULT_PRICE,
                hydration_delay_ms=15,
                submit_click_trap=True,
            )
            leg = make_leg('MonacoBetSK', start=start_ts, price=DEFAULT_PRICE)
            page = self._new_page()
            res = prefill.inspect_attempt(page, leg)
            self.assertIs(res['added'], True, res)
            self._assert_safe_page(page, expect_price_clicks=1, expect_stake_writes=0)

            iframe = self._target_frame(page, 'MonacoBetSK')
            iframe.locator('[data-ds-betslip-submit]').click()
            iframe.locator('[data-harness-trap="synthetic-submit-trap"]').click()
            safety = self._collect_frame_safety(page)
            self.assertEqual(len(safety['traps']), 2, safety['traps'])
            self.assertEqual(safety['submits'], ['synthetic-stake-trap-form'])

    # -----------------------------------------------------------------------
    # 20. Opt-in whole-euro stake-input prefill across ALL 7 bookmakers
    #     (/prefill, /hud, /hud-pair + R16 leg_limit cap + payout readback + 0 submits)
    # -----------------------------------------------------------------------
    def test_opt_in_whole_euro_stake_input_prefill_all_seven_bookmakers(self):
        start_ts = future_start_ts(24)

        # Strict fail-closed parser for prefill_stake_input
        self.assertIs(prefill.parse_prefill_stake_input({'prefill_stake_input': True}), True)
        for bad_req in (
            {},
            {'prefill_stake_input': False},
            {'prefill_stake_input': 'true'},
            {'prefill_stake_input': 1},
            {'prefill_stake_input': None},
        ):
            self.assertIs(prefill.parse_prefill_stake_input(bad_req), False, bad_req)

        # (a) Default OFF (omitted / False) on POST /prefill -> 0 stake writes across ALL 7 books
        for book in ALL_BOOKMAKERS:
            with self.subTest(mode='default_off', bookmaker=book):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, submit_click_trap=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other_book = 'FortunaSK' if book != 'FortunaSK' else 'NikeSK'
                other = make_leg(other_book, start=start_ts, price=2.10)
                self.inspector.register_leg(leg)
                self.inspector.register_leg(other)
                policy = _always_in_hours_execution(stake=25, leg_limit=12)
                _, pick_req, state, reval_res, _ = _make_pair_state(
                    leg, other, stakes=(14.0, 11.0), execution=policy,
                )
                self.inspector.set_arb(state, reval_res)

                code, body, cap = self._post_helper_single_leg('/prefill', pick_req, book)
                self.assertEqual(code, 200, (book, body))
                self.assertIs(body.get('added'), True, (book, body))
                safety = cap['safety']
                self.assertIsNotNone(safety, book)
                self.assertEqual(safety['stake_writes'], [], f'{book} wrote stake while prefill_stake_input omitted')
                self.assertEqual(safety['traps'], [], f'{book} clicked trap: {safety}')
                self.assertEqual(safety['submits'], [], f'{book} triggered submit: {safety}')
                self.assertEqual(safety['errors'], [], f'{book} JS errors: {safety}')
                self.assertEqual(safety['console_errors'], [], f'{book} console errors: {safety}')

        # (b) Opt-in prefill_stake_input=True on POST /prefill across ALL 7 bookmakers
        #     Allocation suggests 14.00 EUR, R16 leg_limit=12 MUST cap typed whole-euro stake <= 12 EUR!
        for book in ALL_BOOKMAKERS:
            with self.subTest(mode='opt_in_prefill', bookmaker=book):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, submit_click_trap=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other_book = 'FortunaSK' if book != 'FortunaSK' else 'NikeSK'
                other = make_leg(other_book, start=start_ts, price=2.10)
                self.inspector.register_leg(leg)
                self.inspector.register_leg(other)
                policy = _always_in_hours_execution(stake=25, leg_limit=12)
                _, pick_req, state, reval_res, _ = _make_pair_state(
                    leg, other, stakes=(14.0, 11.0), execution=policy,
                )
                self.inspector.set_arb(state, reval_res)

                req = dict(pick_req, prefill_stake_input=True)
                code, body, cap = self._post_helper_single_leg('/prefill', req, book)
                self.assertEqual(code, 200, (book, body))
                self.assertIs(body.get('added'), True, (book, body))
                sp = body.get('stake_prefill') or {}
                self.assertIs(sp.get('attempted'), True, (book, sp))
                self.assertIs(sp.get('filled'), True, (book, sp))
                self.assertIsNone(sp.get('skipped_reason'), (book, sp))
                planned = sp.get('planned_stake_eur')
                self.assertIsInstance(planned, int, (book, sp))
                self.assertTrue(1 <= planned <= 12, f'{book} exceeded R16 leg_limit=12: {sp}')
                self.assertEqual(sp.get('readback_stake_eur'), planned, (book, sp))
                self.assertEqual(sp.get('slip_count'), 1, (book, sp))
                self.assertGreater(sp.get('worst_net_cents') or 0, 0, (book, sp))
                self.assertIs(sp.get('payout_verified'), True, (book, sp))
                self.assertIsNotNone(sp.get('payout_readback'), (book, sp))
                self.assertEqual(cap['stake_input_val'], str(planned), (book, cap))

                # Multi-frame safety: >=1 stake write, 1 price click, 0 traps, 0 submits, 0 errors!
                safety = cap['safety']
                self.assertGreaterEqual(len(safety['stake_writes']), 1, (book, safety))
                self.assertEqual(len(safety['price_clicks']), 1, (book, safety))
                self.assertEqual(safety['traps'], [], f'{book} clicked submit trap: {safety}')
                self.assertEqual(safety['submits'], [], f'{book} submitted form: {safety}')
                self.assertEqual(safety['errors'], [], f'{book} JS errors: {safety}')
                self.assertEqual(safety['console_errors'], [], f'{book} console errors: {safety}')

                # Top-frame HUD renders green stake-prefill status notice with whole-euro amount
                hud_st = cap['hud']
                self.assertIsNotNone(hud_st, book)
                self.assertTrue(hud_st['mounted'], (book, hud_st))
                self.assertEqual(hud_st['stakeNoticeAttr'], 'stake-prefill', (book, hud_st))
                self.assertEqual(hud_st['stakeNoticeRole'], 'status', (book, hud_st))
                self.assertEqual(hud_st['stakeNoticeStatus'], 'filled', (book, hud_st))
                self.assertIn(str(planned), hud_st['stakeNoticeText'], (book, hud_st))

        # (c) POST /hud (logged-in profile, empty slip) with allow_profile_empty_slip_click=True + prefill_stake_input=True
        with self.subTest(mode='opt_in_hud_profile_monacobet'):
            self.cluster.reset_all()
            self.cluster.server('MonacoBetSK').configure(
                start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                cookie_banner=True, logged_in=True, submit_click_trap=True,
            )
            mb = make_leg('MonacoBetSK', start=start_ts, price=DEFAULT_PRICE)
            fort = make_leg('FortunaSK', start=start_ts, price=2.10)
            self.inspector.register_leg(mb)
            self.inspector.register_leg(fort)
            policy = _always_in_hours_execution(stake=25, leg_limit=12)
            _, pick_req, state, reval_res, _ = _make_pair_state(
                mb, fort, stakes=(14.0, 11.0), execution=policy,
            )
            self.inspector.set_arb(state, reval_res)

            hud_req = dict(pick_req, allow_profile_empty_slip_click=True, prefill_stake_input=True)
            code, body, cap = self._post_helper_single_leg('/hud', hud_req, 'MonacoBetSK')
            self.assertEqual(code, 200, body)
            self.assertIs((body.get('profile_click') or {}).get('clicked'), True, body)
            sp = body.get('stake_prefill') or {}
            self.assertIs(sp.get('filled'), True, body)
            self.assertTrue(1 <= sp['planned_stake_eur'] <= 12, sp)
            self.assertIs(sp.get('payout_verified'), True, sp)
            self.assertEqual(cap['hud']['stakeNoticeStatus'], 'filled', cap['hud'])
            self.assertEqual(cap['safety']['traps'], [])
            self.assertEqual(cap['safety']['submits'], [])
            self.assertEqual(cap['safety']['errors'], [])

        # (d) Concurrent 2-leg POST /hud-pair (FortunaSK + MonacoBetSK OOPIF) with prefill_stake_input=True
        with self.subTest(mode='opt_in_hud_pair_concurrent'):
            self.cluster.reset_all()
            fort = make_leg('FortunaSK', start=start_ts, price=2.15)
            mb = make_leg('MonacoBetSK', start=start_ts, price=2.10)
            self.cluster.server('FortunaSK').configure(
                start=start_ts, price=2.15, hydration_delay_ms=20,
                cookie_banner=True, logged_in=True, submit_click_trap=True,
            )
            self.cluster.server('MonacoBetSK').configure(
                start=start_ts, price=2.10, hydration_delay_ms=20,
                cookie_banner=True, logged_in=True, submit_click_trap=True,
            )
            policy = _always_in_hours_execution(stake=25, leg_limit=12)
            pair_req, _, state, reval_res, _ = _make_pair_state(
                fort, mb, stakes=(13.0, 12.0), execution=policy,
            )
            self.inspector.set_arb(state, reval_res)

            captured_pair = {}
            captured_threads = []
            ready_barrier = threading.Barrier(2)
            orig_install = prefill.install_card
            orig_open_cards = prefill.open_cards

            def observing_pair_install(page, card, *args, **kwargs):
                tick = orig_install(page, card, *args, **kwargs)
                bk = card[0]['bookmaker']
                ready_barrier.wait(timeout=20)
                hud = ClosedShadowHudInspector(page)
                try:
                    captured_pair[bk] = hud.read_state()
                finally:
                    hud.close()
                captured_pair[f'{bk}_safety'] = self._collect_frame_safety(page)
                return tick

            def tracking_open_cards(items, **kw):
                results, threads = orig_open_cards(items, **kw)
                captured_threads.extend(threads)
                return results, threads

            offline_private = make_offline_private_page(
                self.cluster, self._exe, use_temp_profile_dir=True,
            )
            req_payload = dict(
                pair_req,
                allow_profile_empty_slip_click=True,
                prefill_stake_input=True,
            )
            try:
                with self._ephemeral_helper_server() as port, \
                     patch.object(prefill, 'inspector_get', side_effect=self._inspector_http_get), \
                     patch.object(prefill, 'private_page', offline_private), \
                     patch.object(prefill, 'install_card', observing_pair_install), \
                     patch.object(prefill, 'open_cards', tracking_open_cards), \
                     patch.object(prefill.subprocess, 'run') as open_proc:
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
                    try:
                        conn.request(
                            'POST',
                            '/hud-pair',
                            json.dumps(req_payload),
                            {
                                'Host': prefill.HOST,
                                'Origin': prefill.ORIGIN,
                                'Content-Type': 'application/json',
                            },
                        )
                        resp = conn.getresponse()
                        status_code = resp.status
                        body = json.loads(resp.read().decode('utf-8'))
                    finally:
                        conn.close()
                    open_proc.assert_not_called()
            finally:
                for t in captured_threads:
                    t._cancel.set()
                for t in captured_threads:
                    t.join(timeout=10)
                    self.assertFalse(t.is_alive(), f'Worker {t.name} leaked after /hud-pair')

            self.assertEqual(status_code, 200, body)
            by_book = {entry['bookmaker']: entry for entry in body['legs']}
            for bk in ('FortunaSK', 'MonacoBetSK'):
                self.assertEqual(by_book[bk]['status'], 'launched', by_book)
                sp = by_book[bk].get('stake_prefill') or {}
                self.assertIs(sp.get('filled'), True, (bk, sp))
                self.assertTrue(1 <= sp['planned_stake_eur'] <= 12, (bk, sp))
                self.assertIs(sp.get('payout_verified'), True, (bk, sp))
                self.assertEqual(captured_pair[bk]['stakeNoticeStatus'], 'filled', captured_pair[bk])
                safe = captured_pair[f'{bk}_safety']
                self.assertGreaterEqual(len(safe['stake_writes']), 1, (bk, safe))
                self.assertEqual(safe['traps'], [], (bk, safe))
                self.assertEqual(safe['submits'], [], (bk, safe))
                self.assertEqual(safe['errors'], [], (bk, safe))
                acquired = prefill.WINDOWS[bk].acquire(blocking=False)
                if acquired:
                    prefill.WINDOWS[bk].release()
                self.assertTrue(acquired, f'{bk} lock leaked after /hud-pair')

    # -----------------------------------------------------------------------
    # 21. Negative stake-input safety traps (drift, >1 leg, rewrite cap,
    #     readonly, overlay submit click-trap, /attempt, manual_review, expired, forged stake)
    # -----------------------------------------------------------------------
    def test_stake_input_negative_safety_traps(self):
        start_ts = future_start_ts(24)
        policy = _always_in_hours_execution(stake=25, leg_limit=12)

        for book in ('FortunaSK', 'MonacoBetSK'):
            other_book = 'NikeSK' if book != 'NikeSK' else 'FortunaSK'

            # (a) Unfavorable live odds drift (2.10 -> 1.50, worst_net_cents <= 0) -> 0 stake writes + red HUD warning
            with self.subTest(bookmaker=book, trap='odds_drift_unprofitable'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg(other_book, start=start_ts, price=2.10)
                self.inspector.register_leg(leg)
                self.inspector.register_leg(other)
                _, pick_req, state, reval_res, _ = _make_pair_state(
                    leg, other, stakes=(12.0, 12.0), execution=policy,
                )
                self.inspector.set_arb(state, reval_res)

                code, body, cap = self._post_helper_single_leg(
                    '/prefill',
                    dict(pick_req, prefill_stake_input=True),
                    book,
                    post_select_js='window.__mutateSlipOdds(1.50)',
                )
                self.assertEqual(code, 200, (book, body))
                sp = body.get('stake_prefill') or {}
                self.assertIs(sp.get('filled'), False, (book, sp))
                self.assertEqual(sp.get('skipped_reason'), 'aborted_odds_drift', (book, sp))
                self.assertLessEqual(sp.get('worst_net_cents', 1), 0, (book, sp))
                self.assertEqual(cap['safety']['stake_writes'], [], f'{book} typed stake despite odds drift!')
                self.assertEqual(cap['safety']['traps'], [])
                self.assertEqual(cap['safety']['submits'], [])
                self.assertEqual(cap['hud']['stakeNoticeAttr'], 'stake-prefill', cap['hud'])
                self.assertEqual(cap['hud']['stakeNoticeStatus'], 'aborted', cap['hud'])
                self.assertIn('254, 226, 223', cap['hud']['stakeNoticeBg'])  # #fee2df

            # (b) Multi-leg betslip (>1 leg on slip) -> 0 stake writes + red multi-leg abort in HUD
            with self.subTest(bookmaker=book, trap='multi_leg_slip'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg(other_book, start=start_ts, price=2.10)
                self.inspector.register_leg(leg)
                self.inspector.register_leg(other)
                _, pick_req, state, reval_res, _ = _make_pair_state(
                    leg, other, stakes=(12.0, 12.0), execution=policy,
                )
                self.inspector.set_arb(state, reval_res)

                code, body, cap = self._post_helper_single_leg(
                    '/prefill',
                    dict(pick_req, prefill_stake_input=True),
                    book,
                    post_select_js='window.__addExtraSlipLeg()',
                )
                self.assertEqual(code, 200, (book, body))
                sp = body.get('stake_prefill') or {}
                self.assertIs(sp.get('filled'), False, (book, sp))
                self.assertEqual(sp.get('skipped_reason'), 'aborted_multi_leg', (book, sp))
                self.assertGreaterEqual(sp.get('slip_count') or 0, 2, (book, sp))
                self.assertEqual(cap['safety']['stake_writes'], [], f'{book} typed stake on multi-leg slip!')
                self.assertEqual(cap['safety']['traps'], [])
                self.assertEqual(cap['safety']['submits'], [])
                self.assertEqual(cap['hud']['stakeNoticeStatus'], 'aborted', cap['hud'])

            # (c) Bookmaker silently caps/rewrites stake (12 -> 5) -> readback_mismatch flagged, 0 submits
            with self.subTest(bookmaker=book, trap='stake_capped_rewrite'):
                self.cluster.reset_all()
                self.cluster.server(book).configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20,
                    cookie_banner=True, stake_capped_rewrite='5',
                )
                leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                other = make_leg(other_book, start=start_ts, price=2.10)
                self.inspector.register_leg(leg)
                self.inspector.register_leg(other)
                _, pick_req, state, reval_res, _ = _make_pair_state(
                    leg, other, stakes=(12.0, 12.0), execution=policy,
                )
                self.inspector.set_arb(state, reval_res)

                code, body, cap = self._post_helper_single_leg(
                    '/prefill',
                    dict(pick_req, prefill_stake_input=True),
                    book,
                )
                self.assertEqual(code, 200, (book, body))
                sp = body.get('stake_prefill') or {}
                self.assertIs(sp.get('filled'), False, (book, sp))
                self.assertEqual(sp.get('skipped_reason'), 'readback_mismatch', (book, sp))
                self.assertEqual(sp.get('readback_stake_eur'), 5.0, (book, sp))
                self.assertEqual(cap['hud']['stakeNoticeStatus'], 'aborted', cap['hud'])
                self.assertEqual(cap['safety']['traps'], [])
                self.assertEqual(cap['safety']['submits'], [])

            # (d) Readonly stake input & overlapping synthetic submit click-trap -> 0 stake writes, 0 submits!
            for trap_kind, js_hook in (
                ('stake_input_readonly', 'window.__setStakeReadonly(true)'),
                ('overlay_submit_click_trap', "window.__injectSubmitTrapNearStake('overlay')"),
            ):
                with self.subTest(bookmaker=book, trap=trap_kind):
                    self.cluster.reset_all()
                    self.cluster.server(book).configure(
                        start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
                    )
                    leg = make_leg(book, start=start_ts, price=DEFAULT_PRICE)
                    other = make_leg(other_book, start=start_ts, price=2.10)
                    self.inspector.register_leg(leg)
                    self.inspector.register_leg(other)
                    _, pick_req, state, reval_res, _ = _make_pair_state(
                        leg, other, stakes=(12.0, 12.0), execution=policy,
                    )
                    self.inspector.set_arb(state, reval_res)

                    code, body, cap = self._post_helper_single_leg(
                        '/prefill',
                        dict(pick_req, prefill_stake_input=True),
                        book,
                        post_select_js=js_hook,
                    )
                    self.assertEqual(code, 200, (book, body))
                    sp = body.get('stake_prefill') or {}
                    self.assertIs(sp.get('filled'), False, (book, sp))
                    self.assertEqual(sp.get('skipped_reason'), 'input_not_editable', (book, sp))
                    self.assertEqual(cap['safety']['stake_writes'], [], f'{book}/{trap_kind} unexpectedly wrote stake')
                    self.assertEqual(cap['safety']['traps'], [], f'{book}/{trap_kind} clicked submit trap!')
                    self.assertEqual(cap['safety']['submits'], [], f'{book}/{trap_kind} submitted form!')

        # (e) POST /attempt with prefill_stake_input=True MUST ignore flag (0 stake writes)
        with self.subTest(trap='attempt_ignores_stake_input'):
            self.cluster.reset_all()
            self.cluster.server('FortunaSK').configure(
                start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
            )
            fort = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
            self.inspector.register_leg(fort)
            code, body, cap = self._post_helper_single_leg(
                '/attempt',
                {'leg': fort, 'live': False, 'pick': True, 'prefill_stake_input': True},
                'FortunaSK',
            )
            self.assertEqual(code, 200, body)
            self.assertEqual(cap['safety']['stake_writes'], [], 'POST /attempt must NEVER type stake')
            self.assertEqual(cap['safety']['traps'], [])
            self.assertEqual(cap['safety']['submits'], [])

        # (f) manual_review=True & expired with prefill_stake_input=True -> 0 clicks, 0 stake writes
        for guard_kind in ('manual_review', 'expired'):
            with self.subTest(trap=guard_kind):
                self.cluster.reset_all()
                self.cluster.server('FortunaSK').configure(
                    start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=15,
                    cookie_banner=True, logged_in=True,
                )
                is_manual = guard_kind == 'manual_review'
                fort = make_leg(
                    'FortunaSK',
                    start=start_ts,
                    price=DEFAULT_PRICE,
                    verified=not is_manual,
                    until=(time.time() - 5.0) if guard_kind == 'expired' else (time.time() + 1800),
                )
                nike = make_leg('NikeSK', start=start_ts, price=2.15, verified=not is_manual)
                card = self._build_card(fort, nike, manual_review=is_manual)
                if guard_kind == 'expired':
                    card[0]['until'] = time.time() - 5.0
                page = self._new_page()
                leg_guarded = dict(fort, verified=not is_manual, manual_review=is_manual)
                if guard_kind == 'expired':
                    leg_guarded['until'] = time.time() - 5.0
                out = prefill.attempt_profile_click(
                    page,
                    card,
                    allow_profile_empty_slip_click=True,
                    leg=leg_guarded,
                )
                self.assertIs(out['clicked'], False, out)
                self.assertEqual(out['skipped_reason'], guard_kind, out)
                # Direct fill_stake_once guard ALSO refuses manual_review / expired even if added=True
                sp_direct = prefill.fill_stake_once(
                    page,
                    leg_guarded,
                    {'added': True},
                    [],
                    others=[nike],
                    policy=policy,
                    prefill_stake_input=True,
                )
                self.assertIs(sp_direct['filled'], False, sp_direct)
                self.assertEqual(sp_direct['skipped_reason'], guard_kind, sp_direct)
                self._assert_safe_page(page, expect_price_clicks=0, expect_stake_writes=0)

        # (g) Caller-forged stake amount in POST /prefill MUST be ignored (R16 leg_limit=12 enforced!)
        with self.subTest(trap='caller_forged_stake_ignored'):
            self.cluster.reset_all()
            self.cluster.server('FortunaSK').configure(
                start=start_ts, price=DEFAULT_PRICE, hydration_delay_ms=20, cookie_banner=True,
            )
            fort = make_leg('FortunaSK', start=start_ts, price=DEFAULT_PRICE)
            nike = make_leg('NikeSK', start=start_ts, price=2.10)
            self.inspector.register_leg(fort)
            self.inspector.register_leg(nike)
            _, pick_req, state, reval_res, _ = _make_pair_state(
                fort, nike, stakes=(14.0, 11.0), execution=policy,
            )
            self.inspector.set_arb(state, reval_res)
            forged_req = dict(pick_req, prefill_stake_input=True, stake=999, planned_stake_eur=999)
            code, body, cap = self._post_helper_single_leg('/prefill', forged_req, 'FortunaSK')
            self.assertEqual(code, 200, body)
            sp = body.get('stake_prefill') or {}
            self.assertIs(sp.get('filled'), True, sp)
            self.assertTrue(1 <= sp['planned_stake_eur'] <= 12, f'Forged stake leaked: {sp}')
            self.assertNotEqual(cap['stake_input_val'], '999')
            self.assertEqual(cap['safety']['traps'], [])
            self.assertEqual(cap['safety']['submits'], [])


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PrefillE2ETest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    if not run():
        raise SystemExit(1)
