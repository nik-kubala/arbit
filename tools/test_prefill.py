import sys
import time
import unittest
from copy import deepcopy
from datetime import date, datetime, timezone
from http.client import HTTPMessage
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from prefill import Handler, checked_pick, select_once, guest_target


class PrefillTest(unittest.TestCase):
    def test_guest_requires_single_fixed_local_origin_and_host(self):
        host, origin = '127.0.0.1:18791', 'http://127.0.0.1:18790'
        for hosts, origins, allowed in (([host], [origin], True), ([], [origin], False),
                                        ([host], [], False), ([host], ['null'], False),
                                        (['localhost:18791'], [origin], False),
                                        ([host], [origin + '.invalid'], False),
                                        ([host], ['http://127.0.0.1:19876'], False),
                                        ([host, host], [origin], False),
                                        ([host], [origin, origin], False)):
            headers = HTTPMessage()
            for h in hosts:
                headers['Host'] = h
            for o in origins:
                headers['Origin'] = o
            for path in ('/prefill', '/profile', '/preview'):
                self.assertEqual(Handler.allowed(SimpleNamespace(path=path, headers=headers)), allowed)

    def test_auto_denied_before_any_revalidation_or_guest_navigation(self):
        body = b'{"mode":"AUTO","key":"demo","until":9999999999}'
        handler = object.__new__(Handler)
        handler.path, handler.headers = '/prefill', HTTPMessage()
        handler.headers['Host'] = '127.0.0.1:18791'
        handler.headers['Origin'] = 'http://127.0.0.1:18790'
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(body))
        handler.rfile, handler.connection, handler.reply = BytesIO(body), Mock(), Mock()
        with patch('prefill.revalidate') as refresh, patch('prefill.sync_playwright') as browser:
            handler.do_POST()
            refresh.assert_not_called()
            browser.assert_not_called()
        self.assertEqual(handler.reply.call_args.args[0], 409)

    def test_refuse_archive_and_ignore_client_url_for_current_attempt(self):
        from prefill import attempt_leg
        leg = dict(bookmaker='NikeSK', source='prematch', fixture='11', market_id='12',
                   selection_id='49', price=2.1, outcome='home', native_start=time.time()+3600,
                   event_name='A – B', selection_name='A', market_name='Zápas', type_id='361')
        req = dict(leg=dict(leg, event_url='https://invalid/'), live=False, pick=True)
        with patch('prefill.inspector_get') as get:
            with self.assertRaises(ValueError):
                attempt_leg(dict(req, archive=dict(id=7, last=31, index=0)))
            get.assert_not_called()
        current = dict(leg, price=1.85, event_url='https://www.nike.sk/tipovanie/zapas/11')
        for change in ({}, dict(selection_name='B'), dict(native_start=0), dict(price=None)):
            with patch('prefill.inspector_get', return_value=dict(current, **change)):
                target = attempt_leg(req)
                self.assertEqual(target['pick'], not change)
                self.assertEqual(target['deep_link']['event_url'], current['event_url'])

    def test_navigation_timeout_reports_failure_instead_of_waiting_for_ticket(self):
        from prefill import BrowserTimeout, inspect_attempt
        page = Mock(url='about:blank')
        page.goto.side_effect = BrowserTimeout('navigation')
        result = inspect_attempt(page, dict(bookmaker='Tipos', pick=True,
                                 deep_link=dict(event_url='https://tipkurz.etipos.sk/zapas/3059335cxx1350')))
        self.assertEqual(result.get('error'), 'navigation_timeout')
        self.assertIs(result['added'], False)

    def test_redirect_is_not_an_opened_event_or_an_added_pick(self):
        from prefill import inspect_attempt
        page = Mock(url='https://blog.etipos.sk/odstavka-pracujeme-na-vylepseniach/')
        result = inspect_attempt(page, dict(bookmaker='Tipos', pick=True,
                                 deep_link=dict(event_url='https://tipkurz.etipos.sk/zapas/123cxx4')))
        self.assertIs(result['event'], False)
        self.assertIs(result['added'], False)
        page.evaluate.assert_not_called()

    def test_stake_total_requires_original_line_not_just_over_id(self):
        from prefill import attempt_leg
        leg = dict(bookmaker='Stake', source='prematch', fixture='f', market_id='f:mkt412',
                   selection_id='12', price=1.98, outcome='over')
        current = dict(type_id='412', selection_name='Over 6.5', native_start=time.time()+3600,
                       price=2.1, event_url='https://stake.com/sports/ice-hockey/usa/nhl/game')
        with patch('prefill.inspector_get', return_value=current):
            for name in (None, 'Over 5.5', 'Over 6.5'):
                target = attempt_leg(dict(leg=dict(leg, selection_name=name), live=False, pick=True))
                self.assertEqual(target['pick'], name == 'Over 6.5')

    def test_stake_sets_are_not_points_or_a_different_line(self):
        fid = '1d423790-4c31-44a3-bad5-cda79f2cf867'
        leg = dict(bookmaker='Stake', fixture=fid, market_id=fid+':mkt314', type_id='314',
                   market_name='Total Sets', selection_id='13', selection_name='Under 4.5',
                   event_name='A - B', native_start=1797111000,
                   deep_link=dict(event_url='https://stake.com/sports/volleyball/brazil/superliga/1797111000000-a-b'))
        self.assertEqual(guest_target(leg), 'Under 4.5')
        for change in (dict(market_name='Total Points'), dict(selection_id='12'), dict(selection_name='Under')):
            with self.assertRaises(ValueError):
                guest_target(dict(leg, **change))

    def test_extended_market_side_and_period(self):
        fid = '975302be-281d-4249-a82f-646fc7716065'
        leg = dict(bookmaker='Stake', fixture=fid, market_id=fid+':mkt75', type_id='75',
                   market_name='1st Half - Both Teams to Score', selection_id='74',
                   event_name='A - B', selection_name='Yes', native_start=1797170400,
                   deep_link=dict(event_url='https://stake.com/sports/soccer/england/league/1797170400000-a-b'))
        self.assertEqual(guest_target(leg), 'Yes')
        for change in (dict(market_name='Both Teams to Score'), dict(selection_id='76')):
            with self.assertRaises(ValueError):
                guest_target(dict(leg, **change))
        leg.update(bookmaker='TipsportSK', fixture='11', market_id='12', selection_id='13',
                   selection_name='02', type_id='WINNER_WHOLE_MATCH',
                   deep_link=dict(event_url='https://www.tipsport.sk/kurzy/zapas/a-b/11'))
        self.assertEqual(guest_target(leg), 'Neprehra B')

    def test_guest_target_binds_market_side_and_event(self):
        fid = '30b3177a-f5dd-47cf-b769-26fd6320489d'
        url = 'https://stake.com/sports/ice-hockey/usa/nhl/1797120000000-chicago-utah'
        leg = dict(bookmaker='Stake', fixture=fid, market_id=fid+':mkt406', type_id='406',
                   market_name='Winner (Incl. Overtime and Penalties)', selection_id='4',
                   event_name='Chicago - Utah', selection_name='Chicago', native_start=1797120000,
                   deep_link=dict(event_url=url))
        self.assertEqual(guest_target(leg), 'Chicago')
        for change in (dict(selection_id='5'), dict(type_id='1'), dict(market_id=fid+':mkt1'),
                       dict(native_start=1797120001), dict(deep_link=dict(event_url=url+'?bet=1'))):
            with self.assertRaises(ValueError):
                guest_target(dict(leg, **change))
        leg.update(bookmaker='TipsportSK', fixture='8404731', market_id='2310678482',
                   selection_id='2804492286', selection_name='1', type_id='WINNER_WHOLE_MATCH',
                   deep_link=dict(event_url='https://www.tipsport.sk/kurzy/zapas/hokej-chicago-utah/8404731'))
        self.assertEqual(guest_target(leg), 'Chicago')
        with self.assertRaises(ValueError):
            guest_target(dict(leg, fixture='8404732'))

    def test_verified_quote_change_never_selects(self):
        page = Mock()
        page.wait_for_function.return_value.json_value.return_value = {'price': 1.91}
        result = {'added': False}
        select_once(page, dict(price=1.92, verified=True), result, [])
        self.assertEqual(result['price'], 1.91)
        self.assertFalse(result['added'])
        page.evaluate.assert_not_called()

    def test_private_proxy_policy(self):
        import tempfile, json
        from pathlib import Path
        from prefill import proxy_config, ProxyFailure
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'proxy.json'
            host = {'type':'https', 'host':'localhost', 'port':8080, 'username':'a', 'password':'p@ss'}
            path.write_text(json.dumps({'default':'https://a:p%40ss@localhost:8080', 'Tipos':host,
                                        'Stake':'direct', 'Synottip':None, 'TipsportSK':8899}))
            path.chmod(0o600)
            for k in ('FortunaSK','Tipos','NikeSK'):
                self.assertEqual(proxy_config(path,k), ('https','localhost',8080,'a','p@ss'))
            self.assertIsNone(proxy_config(path,'Stake'))
            self.assertIsNone(proxy_config(path,'Synottip'))
            self.assertEqual(proxy_config(path,'TipsportSK'),8899)
            path.chmod(0o644)
            with self.assertRaises(ProxyFailure):
                proxy_config(path,'Tipos')
            path.chmod(0o600)
            for bad in ('{"default":9000,"default":null}', '{"default":9000,"_default":null}',
                        '{"Tipos":"http://a:sensitive@localhost:bad"}', '{"Tipos":"socks://localhost:80"}',
                        '{"_default": 8888,"Stake":{"port":8080}}', 'null','{'):
                path.write_text(bad)
                with self.assertRaises(ProxyFailure) as exc:
                    proxy_config(path,'NikeSK')
                self.assertNotIn('sensitive',str(exc.exception))

    def test_local_proxy_must_be_explicit_loopback(self):
        import tempfile
        from pathlib import Path
        from prefill import proxy_args, proxy_config
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'proxy.json'
            self.assertEqual(proxy_args(proxy_config(path, 'Stake')), [])
            path.write_text('{"Stake": 8909}')
            path.chmod(0o600)
            self.assertIn('--proxy-server=http://127.0.0.1:8909', proxy_args(proxy_config(path, 'Stake')))
            for bad in ('{"Stake": true}', '{"stake": 9000}', '{"Stake": 0}'):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    proxy_args(proxy_config(path, 'Stake'))

    def test_exact_episode_and_all_legs(self):
        now = time.time()
        leg = dict(bookmaker='Tipos', fixture='11', market_id='12', selection_id='13', price=2.1,
                   outcome='home', source='prematch', type_id='19', market_name='Zápas', selection_name='1',
                   native_start=now+3600, event_name='A - B', native_competition='Liga',
                   deep_link=dict(event_url='https://tipkurz.etipos.sk/zapas/11cxx299', bookmaker='Tipos',
                                  native_event_id='11', native_market_id='12', native_selection_id='13'))
        other = dict(leg, bookmaker='Synottip', outcome='away', selection_id='14')
        legs = [leg, other]
        proof = dict(status='confirmed', force_fresh=True, guarantee_verified=True, quotes_fresh=True,
                     episode_since=now-20, generation=4)
        row = dict(key='k', active_since=now-20, state='active', identity_verified=True, identity_valid_until=now+20,
                   live=False, actionable=True, actionable_until=now+15, settlement_status='compatible',
                   event={'sport':'soccer'}, revalidation=proof.copy(), legs=legs,
                   allocation=dict(valid=True, guarantee_safe=True, legs=deepcopy(legs)))
        result = dict(ok=True, key='k', revalidation=proof, state=dict(
            running=True, eligibility={'ok':True}, opportunities=[row]))
        request = dict(key='k', episode=now-20, until=now+10, index=0, legs=[
            ['Tipos','prematch','11','12','13','home',2.1,'A - B','Zápas','1',now+3600,'Liga'],
            ['Synottip','prematch','11','12','14','away',2.1,'A - B','Zápas','1',now+3600,'Liga']])
        self.assertEqual(checked_pick(request, result)['selection_id'], '13')
        row['event']['sport'] = 'tennis'
        with self.assertRaises(ValueError):
            checked_pick(request, result)
        row['event']['sport'] = 'handball'
        self.assertEqual(checked_pick(request, result)['sport'], 'handball')
        for obj, change in [(row, dict(active_since=now)), (row, dict(state='ended')), (row, dict(live=True)),
                            (row, dict(pending_recheck=True)), (row, dict(actionable_until=now)),
                            (request, dict(until=now)), (other, dict(price=2.2)), (leg, dict(selection_id='14')),
                            (leg['deep_link'], dict(event_url='https://evil.test/zapas/11cxx299')),
                            (row['allocation']['legs'][1], dict(selection_id='15')),
                            (proof, dict(force_fresh=False)), (proof, dict(guarantee_verified=False)),
                            (proof, dict(episode_since=now)), (row['revalidation'], dict(generation=5)),
                            (result['revalidation'], dict(status='estimated')), (result['state'], dict(running=False))]:
            with self.subTest(change=change):
                original = obj.copy()
                obj.update(change)
                with self.assertRaises(ValueError):
                    checked_pick(request, result)
                obj.clear()
                obj.update(original)


    def _pair_state(self, estimated=False, settlement_status='compatible'):
        now = time.time()
        leg = dict(bookmaker='Tipos', fixture='11', market_id='12', selection_id='13', price=2.1,
                   outcome='home', source='prematch', type_id='19', market_name='Zápas', selection_name='1',
                   native_start=now+3600, event_name='A - B', native_competition='Liga',
                   deep_link=dict(event_url='https://tipkurz.etipos.sk/zapas/11cxx299', bookmaker='Tipos',
                                  native_event_id='11', native_market_id='12', native_selection_id='13'))
        monaco = dict(leg, bookmaker='MonacoBetSK', outcome='away', selection_id='14',
                      deep_link=dict(event_url='https://kurzy.monacobet.sk/kurzy', bookmaker='MonacoBetSK',
                                     native_event_id='11', native_market_id='12', native_selection_id='14'))
        legs = [leg, monaco]
        alloc_legs = [dict(l, stake=50.0) for l in legs]
        request = dict(key='k', episode=now-20, until=now+15, legs=[
            ['Tipos','prematch','11','12','13','home',2.1,'A - B','Zápas','1',now+3600,'Liga'],
            ['MonacoBetSK','prematch','11','12','14','away',2.1,'A - B','Zápas','1',now+3600,'Liga']])
        def proof_legs():
            # Real revalidator shape: fixture_id, no FIELDS names, timestamps.
            out = []
            for l in legs:
                out.append(dict(bookmaker=l['bookmaker'], source=l['source'], fixture_id=l['fixture'],
                                market_id=l['market_id'], selection_id=l['selection_id'], outcome=l['outcome'],
                                price=l['price'], status='refreshed', confirmed_at=now-4,
                                quote_updated_at=now-4, quote_age_sec=4.0))
            return out
        if estimated:
            alloc = dict(valid=True, preliminary=True, guarantee_safe=False, payout_basis='full_win',
                         states=['home','away'], profit_pct=12.0, legs=alloc_legs)
            proof = dict(status='estimated', force_fresh=True, guarantee_verified=False, quotes_fresh=True,
                         episode_since=now-20, generation=4, estimated_profit=12.0, completed_at=now-5,
                         requested_at=now-10, allocation=alloc, legs=proof_legs())
            row = dict(key='k', active_since=now-20, state='active', identity_verified=False,
                       identity_provisional=True, klass='provisional', settlement='verified',
                       settlement_status=settlement_status, manual_review_until=now+15,
                       identity_valid_until=None, live=False, actionable=False, actionable_until=None,
                       pending_recheck=False, event={'sport':'soccer'}, revalidation=proof, legs=legs,
                       allocation=None, preliminary_allocation=alloc)
        else:
            proof = dict(status='confirmed', force_fresh=True, guarantee_verified=True, quotes_fresh=True,
                         episode_since=now-20, generation=4, requested_at=now-10, completed_at=now-5,
                         confirmed_profit=12.0, legs=proof_legs())
            alloc = dict(valid=True, guarantee_safe=True, preliminary=False, legs=alloc_legs)
            row = dict(key='k', active_since=now-20, state='active', identity_verified=True,
                       identity_provisional=False, klass='confirmed', settlement='verified',
                       settlement_status='compatible', identity_valid_until=now+20,
                       live=False, actionable=True, actionable_until=now+15, pending_recheck=False,
                       event={'sport':'soccer'}, revalidation=proof, legs=legs, allocation=alloc)
            request['until'] = now+15
        state = dict(running=True, eligibility={'ok':True}, opportunities=[row], now=now)
        return request, state, row

    def test_manual_hud_non_winner_and_nike_no_import(self):
        from prefill import checked_pair, FIELDS
        req, state, row = self._pair_state(True, 'unknown')
        row['settlement'] = 'unverified'
        for i, (book,url) in enumerate([('Tipos','https://tipkurz.etipos.sk/zapas/11cxx299'),
                                       ('NikeSK','https://www.nike.sk/tipovanie/zapas/11')]):
            leg = row['legs'][i]
            leg.update(bookmaker=book, market_name='Počet bodov', type_id='68', hud_event_url=url)
            leg['deep_link'].update(bookmaker=book, event_url=None, capabilities=None)
            for group in (row['revalidation']['legs'], row['revalidation']['allocation']['legs']):
                group[i]['bookmaker'] = book
            req['legs'][i] = [leg.get(k) for k in FIELDS]
        pair = checked_pair(req, state)
        for item, leg in zip(pair['legs'], row['legs']):
            self.assertEqual(item['card'][0]['routes'], [leg['hud_event_url']])
            self.assertFalse(item['card'][0]['pick'])

    def test_pair_confirmed_and_manual_estimated_validate_exact_pair(self):
        from prefill import checked_pair
        for estimated, manual in ((False, False), (True, True)):
            request, state, row = self._pair_state(estimated)
            pair = checked_pair(request, state)
            self.assertEqual(pair['manual_review'], manual)
            self.assertEqual([l['status'] for l in pair['legs']], ['supported', 'unsupported'])
            self.assertEqual(pair['legs'][0]['card'][0]['stake'], 50.0)
            self.assertEqual(pair['legs'][0]['card'][1][0]['bookmaker'], 'MonacoBetSK')
            self.assertEqual(pair['legs'][0]['card'][1][0]['stake'], 50.0)
            self.assertIn('MonacoBetSK', pair['legs'][1]['notice'])
            self.assertGreater(pair['deadline'], time.time())
        # manual aj s neovereným (unknown) vyhodnotením, nie len compatible
        request, state, row = self._pair_state(True, settlement_status='unknown')
        row.update(settlement='unverified')
        self.assertTrue(checked_pair(request, state)['manual_review'])
        # druhá os: verified identita + unverified pravidlá (klass confirmed)
        request, state, row = self._pair_state(True, settlement_status='unknown')
        row.update(identity_verified=True, identity_provisional=False, klass='confirmed',
                   settlement='unverified', identity_valid_until=time.time()+600)
        self.assertTrue(checked_pair(request, state)['manual_review'])
        # obe overené bez confirmed garancie nikdy nie je manual cesta
        request, state, row = self._pair_state(True)
        row.update(identity_verified=True, identity_provisional=False, klass='confirmed',
                   settlement='verified', settlement_status='compatible',
                   identity_valid_until=time.time()+600)
        with self.assertRaises(ValueError):
            checked_pair(request, state)
        # pending_recheck prežije len s force_fresh + potvrdeniami po požiadavke
        request, state, row = self._pair_state(True)
        row.update(pending_recheck=True)
        self.assertTrue(checked_pair(request, state)['manual_review'])
        state['opportunities'][0]['revalidation']['legs'][0].update(confirmed_at=time.time()-100)
        with self.assertRaises(ValueError):
            checked_pair(request, state)
        request, state, row = self._pair_state(True)
        row.update(pending_recheck=True)
        state['opportunities'][0]['revalidation'].update(force_fresh=False)
        with self.assertRaises(ValueError):
            checked_pair(request, state)
        # confirmed bez force_fresh prejde (žiadny blanket force_fresh), ale nie s pending_recheck bez neho
        request, state, row = self._pair_state(False)
        state['opportunities'][0]['revalidation'].update(force_fresh=False)
        self.assertFalse(checked_pair(request, state)['manual_review'])
        row.update(pending_recheck=True)
        with self.assertRaises(ValueError):
            checked_pair(request, state)

    def test_pair_manual_requires_exact_manual_review_until(self):
        from prefill import checked_pair
        for change in (dict(manual_review_until=None), dict(manual_review_until=time.time()-1),
                       dict(identity_provisional=False), dict(actionable=True)):
            request, state, row = self._pair_state(True)
            row.update(change)
            with self.assertRaises(ValueError):
                checked_pair(request, state)
        request, state, row = self._pair_state(True)
        del row['manual_review_until']
        with self.assertRaises(ValueError):
            checked_pair(request, state)

    def test_pair_rejects_stale_forged_or_mixed(self):
        from prefill import checked_pair
        def fresh():
            req, st, rw = self._pair_state(True)
            return req, st, rw, st['opportunities'][0]['revalidation']
        cases = [
            lambda q, rr, rw, pf: q.update(until=time.time()-1),
            lambda q, rr, rw, pf: q['legs'][1].__setitem__(6, 2.2),
            lambda q, rr, rw, pf: q.update(episode=123.0),
            lambda q, rr, rw, pf: q.update(legs=q['legs'][:1]),
            lambda q, rr, rw, pf: q.update(index=0),
            lambda q, rr, rw, pf: rw.update(state='invalid'),
            lambda q, rr, rw, pf: (rw.update(pending_recheck=True), pf.update(force_fresh=False)),
            lambda q, rr, rw, pf: rw.update(settlement_status='incompatible'),
            lambda q, rr, rw, pf: rw.update(settlement='incompatible'),
            lambda q, rr, rw, pf: pf.update(quotes_fresh=False),
            lambda q, rr, rw, pf: pf['allocation'].update(payout_basis='legs_only'),
            lambda q, rr, rw, pf: pf['allocation'].update(valid=False),
            lambda q, rr, rw, pf: pf['allocation']['legs'][0].update(price=2.2),
            lambda q, rr, rw, pf: pf['allocation']['legs'][1].update(stake=0),
            lambda q, rr, rw, pf: rr.update(opportunities=[]),
            lambda q, rr, rw, pf: rr.update(running=False),
        ]
        for mutate in cases:
            q, rr, rw, pf = fresh()
            mutate(q, rr, rw, pf)
            with self.assertRaises(ValueError):
                checked_pair(q, rr)
        q, rr, rw, pf = fresh()
        rw['allocation'] = None
        pf.update(status='confirmed', guarantee_verified=True, allocation=None)
        rw.pop('preliminary_allocation', None)
        with self.assertRaises(ValueError):
            checked_pair(q, rr)

    def test_pair_confirmed_rejects_unactionable_or_unsafe_allocation(self):
        from prefill import checked_pair
        for mutate in (lambda rw: rw.update(actionable=False),
                       lambda rw: rw.update(identity_valid_until=time.time()-1),
                       lambda rw: rw.update(actionable_until=time.time()-1),
                       lambda rw: rw['allocation'].update(guarantee_safe=False),
                       lambda rw: rw['revalidation'].update(guarantee_verified=False),
                       lambda rw: rw['revalidation'].update(quotes_fresh=False),
                       lambda rw: rw['revalidation']['legs'][0].update(fixture_id='99'),
                       lambda rw: rw['revalidation']['legs'][0].update(price=2.2),
                       lambda rw: rw['revalidation']['legs'][0].update(confirmed_at=None)):
            request, state, row = self._pair_state(False)
            mutate(row)
            with self.assertRaises(ValueError):
                checked_pair(request, state)

    def test_open_cards_parallel_barrier_and_failures(self):
        # Barrier proof through the REAL _card_worker: each thread must reach
        # its page.goto concurrently; a sequential launcher would break the
        # barrier. Fakes sit at Playwright/private_page boundary only.
        import threading
        from contextlib import contextmanager
        from prefill import ProxyFailure, open_cards
        barrier = threading.Barrier(4)
        started = []
        class FakeResponse:
            ok = True
            request = SimpleNamespace(redirected_from=None)
        class FakePage:
            def __init__(self, book):
                self.book = book
            def goto(self, url, **kw):
                started.append(self.book)
                barrier.wait(timeout=10)
                if self.book == 'Synottip':
                    raise ProxyFailure('secret-proxy-detail-must-not-leak')
                if self.book == 'FortunaSK':
                    raise RuntimeError('secret-boom-must-not-leak')
                return FakeResponse()
        @contextmanager
        def fake_private_page(pw, book):
            yield FakePage(book)
        class FakePW:
            pass
        @contextmanager
        def fake_playwright():
            yield FakePW()
        def fake_install(page, card):
            return lambda: True  # watch forever; thread is daemon, test ends anyway
        def item(book, card=True):
            return dict(leg=dict(bookmaker=book, until=time.time()+60), card=(dict(routes=['about:blank']), [], 'x') if card else None,
                        notice=None if card else f'{book}: bez podpory')
        with patch('prefill.sync_playwright', fake_playwright), \
             patch('prefill.private_page', fake_private_page), \
             patch('prefill.install_card', fake_install), \
             patch('prefill.watch_access', return_value=[]):
            out, threads = open_cards([item('Tipos'), item('Synottip'), item('FortunaSK'),
                                       item('MonacoBetSK', False), item('Tipos'), item('NikeSK')])
            for t in threads:
                t._done.wait(timeout=15)
        self.assertEqual(len(threads), 4)
        self.assertEqual(sorted(started), ['FortunaSK', 'NikeSK', 'Synottip', 'Tipos'])
        self.assertEqual(out[0]['status'], 'launched')
        self.assertEqual(out[3]['status'], 'unsupported')
        self.assertEqual(out[4]['status'], 'unsupported')
        self.assertEqual(out[5]['status'], 'launched')
        self.assertEqual(out[1]['status'], 'failed')
        self.assertEqual(out[1]['message'],
                         'Proxy zlyhalo, skontroluj proxy.json a prihlásenie; bez priameho spojenia.')
        self.assertNotIn('secret', out[1]['message'])
        self.assertEqual(out[2]['status'], 'failed')
        self.assertNotIn('secret', out[2]['message'])
        for t in threads:
            t.join(timeout=2)

    def test_open_cards_busy_profile_is_unsupported_not_failed(self):
        from prefill import open_cards
        import prefill as P
        P.WINDOWS['Tipos'].acquire()
        try:
            out, threads = open_cards([dict(leg=dict(bookmaker='Tipos', until=time.time()+60),
                                             card=(dict(routes=['about:blank']), [], 'x'), notice=None)])
            for t in threads:
                t._done.wait(timeout=10)
            self.assertEqual(out[0]['status'], 'unsupported')
        finally:
            P.WINDOWS['Tipos'].release()

    def test_hud_pair_allowed_only_exact_host_origin(self):
        host, origin = '127.0.0.1:18791', 'http://127.0.0.1:18790'
        headers = HTTPMessage()
        headers['Host'], headers['Origin'] = host, origin
        self.assertTrue(Handler.allowed(SimpleNamespace(path='/hud-pair', headers=headers)))
        bad = HTTPMessage()
        bad['Host'], bad['Origin'] = host, 'http://evil.test'
        self.assertFalse(Handler.allowed(SimpleNamespace(path='/hud-pair', headers=bad)))

    def _handler(self, path, body):
        handler = object.__new__(Handler)
        handler.path, handler.headers = path, HTTPMessage()
        handler.headers['Host'] = '127.0.0.1:18791'
        handler.headers['Origin'] = 'http://127.0.0.1:18790'
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(body))
        handler.rfile, handler.connection, handler.reply = BytesIO(body), Mock(), Mock()
        return handler

    def test_lost_hud_context_does_not_invalidate_confirmed_slip(self):
        import json
        from contextlib import nullcontext
        from prefill import Error
        ref = dict(bookmaker='NikeSK', source='prematch', fixture='11', market_id='12',
                   selection_id='49', price=2.1, selection_name='A', market_name='Zápas')
        current = dict(event_url='https://www.nike.sk/tipovanie/zapas/11', price=2.1,
                       native_start=time.time()+3600, selection_name='A', market_name='Zápas')
        handler = self._handler('/attempt', json.dumps(dict(leg=ref, live=False, pick=True)).encode())
        page = Mock(url=current['event_url'])
        page.context.pages = []
        page.context.new_cdp_session.side_effect = Error('Target closed')
        with patch('prefill.inspector_get', return_value=current), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', return_value=nullcontext(page)), \
             patch('prefill.inspect_attempt', return_value=dict(added=True, message='Tiket', price=2.1)):
            handler.do_POST()
        status, result = handler.reply.call_args.args
        self.assertEqual(status, 200)
        self.assertIs(result['added'], True)
        self.assertEqual(result['price'], 2.1)
        self.assertIn('HUD', result['message'])


    def test_event_without_a_supported_market_keeps_manual_window(self):
        import json
        from contextlib import nullcontext
        fid = '32147a07-c264-4692-a159-4d60a5808910'
        start = int(time.time()) + 3600
        event = dict(event_name='A - B', native_start=start,
                     event_url=f'https://stake.com/sports/soccer/sk/liga/{start}000-a-b')
        ref = dict(bookmaker='Stake', source='prematch-cdp', fixture=fid,
                   market_id=f'{fid}:mkt555', selection_id='12', price=2.15)
        for current in (event, dict(event, type_id='555', market_name='Total', selection_name='Over 3.5', price=2.15)):
            with self.subTest(current=current):
                request = dict(leg=ref, live=False, pick=False)
                handler = self._handler('/attempt', json.dumps(request).encode())
                page = Mock(url=event['event_url'])
                page.context.pages = [page]
                page.wait_for_timeout.side_effect = lambda _: page.context.pages.clear()
                with patch('prefill.inspector_get', return_value=current), \
                     patch('prefill.sync_playwright', return_value=nullcontext()), \
                     patch('prefill.guest_page', return_value=nullcontext(page)), \
                     patch('prefill.open_guest', side_effect=lambda *a: a[-1].update(event=True)):
                    handler.do_POST()
                status, result = handler.reply.call_args.args
                self.assertEqual(status, 200)
                self.assertIs(result['event'], True)
                self.assertIs(result['added'], False)
                self.assertFalse(page.context.pages)


    def test_hud_pair_forged_opens_nothing_and_never_revalidates(self):
        import json as _json
        request, state, row = self._pair_state(True)
        body = _json.dumps(request).encode()
        handler = self._handler('/hud-pair', body)
        with patch('prefill.inspector_get', return_value=dict(state, opportunities=[])) as get, \
             patch('prefill.open_cards') as opened, patch('prefill.sync_playwright') as browser, \
             patch('prefill.revalidate') as refresh:
            handler.do_POST()
            self.assertEqual(get.call_args.args[0], '/api/arb')
            opened.assert_not_called()
            browser.assert_not_called()
            refresh.assert_not_called()
        self.assertEqual(handler.reply.call_args.args[0], 409)

    def test_hud_pair_valid_launches_through_open_cards(self):
        import json as _json
        request, state, row = self._pair_state(True)
        handler = self._handler('/hud-pair', _json.dumps(request).encode())
        captured = {}
        def fake_open(items):
            captured['items'] = items
            import threading as _t
            th = _t.Thread(target=lambda: None); th._done = _t.Event(); th._done.set()
            return ([dict(bookmaker=i['leg']['bookmaker'],
                          status='unsupported' if i['card'] is None else 'launched',
                          message=i.get('notice') or 'ok') for i in items], [th])
        with patch('prefill.inspector_get', return_value=state), patch('prefill.open_cards', fake_open):
            handler.do_POST()
        self.assertEqual([i['leg']['bookmaker'] for i in captured['items']], ['Tipos', 'MonacoBetSK'])
        self.assertIsNone(captured['items'][1]['card'])
        self.assertEqual(handler.reply.call_args.args[0], 200)
        payload = handler.reply.call_args.args[1]
        self.assertEqual([l['status'] for l in payload['legs']], ['launched', 'unsupported'])
        self.assertIn('MonacoBetSK', payload['message'])

    def test_preview_builds_two_demo_items(self):
        handler = self._handler('/preview', b'{}')
        captured = {}
        def fake_open(items):
            captured['items'] = items
            import threading as _t
            th = _t.Thread(target=lambda: None); th._done = _t.Event(); th._done.set()
            return ([dict(bookmaker=i['leg']['bookmaker'], status='launched', message='ok') for i in items], [th])
        with patch('prefill.open_cards', fake_open):
            handler.do_POST()
        self.assertEqual(len(captured['items']), 2)
        self.assertTrue(all(i['leg'].get('demo') for i in captured['items']))
        self.assertEqual(handler.reply.call_args.args[0], 200)

    def test_package_import_proxy_port_without_tools_on_sys_path(self):
        """Regression #8: import tools.prefill must resolve prefill_proxy without tools/ on sys.path."""
        import os, socket, subprocess, sys
        from pathlib import Path
        root = str(Path(__file__).resolve().parents[1])
        with socket.socket() as srv:
            srv.bind(('127.0.0.1', 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
            env['PYTHONPATH'] = root
            code = (
                'import tools.prefill as p\n'
                f'with p._proxy_port(("http", "127.0.0.1", {port}, None, None)) as lp:\n'
                '    assert isinstance(lp, int) and lp > 0\n'
            )
            proc = subprocess.run([sys.executable, '-c', code], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guest_prefill_and_attempt_propagate_proxy_failure(self):
        """Regression #15: /prefill and /attempt must surface ProxyFailure instead of generic 409."""
        import json as _json, socket, urllib.request
        from contextlib import nullcontext
        from prefill import Error, ProxyFailure
        with socket.socket() as dead:
            dead.bind(('127.0.0.1', 0))
            dead_port = dead.getsockname()[1]

        ref = dict(bookmaker='NikeSK', source='prematch', fixture='11', market_id='12',
                   selection_id='49', price=2.1, selection_name='A', market_name='Zápas')
        leg = dict(ref, outcome='home', type_id='361', event_name='A - B', native_competition='Liga',
                   native_start=time.time() + 3600, until=time.time() + 60, pick=True, verified=True, sport='soccer',
                   deep_link=dict(event_url='https://www.nike.sk/tipovanie/zapas/11', bookmaker='NikeSK',
                                  native_event_id='11', native_market_id='12', native_selection_id='49'))
        current = dict(leg, event_url='https://www.nike.sk/tipovanie/zapas/11', price=2.1,
                       selection_name='A', market_name='Zápas')

        class FailingProxyPage:
            def __init__(self, proxy_port):
                self.url = 'about:blank'
                self.context = SimpleNamespace(pages=[])
                self._proxy_port = proxy_port
            def on(self, *a): pass
            def goto(self, *a, **kw):
                try:
                    urllib.request.ProxyHandler({'https': f'http://127.0.0.1:{self._proxy_port}'})
                    with socket.create_connection(('127.0.0.1', self._proxy_port), timeout=2) as s:
                        s.sendall(b'CONNECT www.nike.sk:443 HTTP/1.1\r\nHost: www.nike.sk:443\r\n\r\n')
                        s.recv(4096)
                except OSError:
                    pass
                raise Error('net::ERR_TUNNEL_CONNECTION_FAILED')

        from contextlib import contextmanager
        import prefill as P

        @contextmanager
        def proxy_only_guest(pw, book):
            with P._proxy_port(('http', '127.0.0.1', dead_port, None, None)) as port:
                yield FailingProxyPage(port)

        # /attempt
        h_att = self._handler('/attempt', _json.dumps(dict(leg=ref, live=False, pick=True)).encode())
        with patch('prefill.inspector_get', return_value=current), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', proxy_only_guest):
            h_att.do_POST()
        status_a, msg_a = h_att.reply.call_args.args
        self.assertEqual(status_a, 409)
        text_a = msg_a['message'] if isinstance(msg_a, dict) else str(msg_a)
        self.assertIn('proxy', text_a.lower())

        # /prefill
        h_pre = self._handler('/prefill', _json.dumps(dict(key='k', until=time.time() + 60)).encode())
        with patch('prefill.revalidate', return_value={}), \
             patch('prefill.checked_pick', return_value=(leg, None)), \
             patch('prefill.inspector_get', return_value=current), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', proxy_only_guest):
            h_pre.do_POST()
        status_p, msg_p = h_pre.reply.call_args.args
        self.assertEqual(status_p, 409)
        text_p = msg_p['message'] if isinstance(msg_p, dict) else str(msg_p)
        self.assertIn('proxy', text_p.lower())

    def test_hud_pair_timeout_cancels_workers_and_prevents_late_mutation(self):
        """Regression #15: /hud-pair and /preview timeout must cancel slow workers cleanly."""
        import json as _json, threading
        from contextlib import contextmanager
        import prefill as P

        entered = threading.Event()
        release = threading.Event()
        closed_contexts = []

        class FakePage:
            def set_content(self, *a): pass
            class context:
                @staticmethod
                def set_offline(v): pass
                @staticmethod
                def close():
                    closed_contexts.append(True)

        class FakeContext:
            pages = [FakePage()]
            def close(self):
                closed_contexts.append(True)

        class FakePW:
            class chromium:
                @staticmethod
                def launch_persistent_context(*a, **kw):
                    entered.set()
                    release.wait(timeout=3.0)
                    return FakeContext()

        @contextmanager
        def fake_pw():
            yield FakePW()

        def slow_install(*a):
            return lambda: False

        handler = self._handler('/preview', b'{}')
        with patch('prefill._PAIR_LAUNCH_TIMEOUT', 0.15, create=True), \
             patch('prefill.sync_playwright', fake_pw), \
             patch('prefill.executable', return_value='/usr/bin/true'), \
             patch('prefill.install_card', slow_install):
            t0 = time.monotonic()
            handler.do_POST()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            status, body = handler.reply.call_args.args
            self.assertEqual(status, 409)
            release.set()
            time.sleep(0.15)
            # Returned legs must stay failed, never mutated to 'launched' post-reply
            self.assertTrue(all(l['status'] == 'failed' for l in body['legs']), body)
            self.assertEqual(len(closed_contexts), 2)

        # Also test non-demo /hud-pair worker timeout releases WINDOWS locks cleanly
        entered2 = threading.Event()
        release2 = threading.Event()

        @contextmanager
        def fake_private_page(pw, book):
            entered2.set()
            page = FakePage()
            page.goto = lambda *a, **kw: (release2.wait(timeout=3.0), SimpleNamespace(ok=True, request=SimpleNamespace(redirected_from=None)))[1]
            yield page

        items = [
            dict(leg=dict(bookmaker='Tipos', until=time.time() + 60, routes=['https://tipkurz.etipos.sk/zapas/1cxx2']),
                 card=(dict(routes=['https://tipkurz.etipos.sk/zapas/1cxx2']), [], None), notice=None),
            dict(leg=dict(bookmaker='NikeSK', until=time.time() + 60, routes=['https://www.nike.sk/tipovanie/zapas/3']),
                 card=(dict(routes=['https://www.nike.sk/tipovanie/zapas/3']), [], None), notice=None),
        ]
        pair_handler = self._handler('/hud-pair', _json.dumps(dict(key='k', until=time.time() + 60)).encode())
        with patch('prefill._PAIR_LAUNCH_TIMEOUT', 0.15, create=True), \
             patch('prefill.sync_playwright', fake_pw), \
             patch('prefill.inspector_get', return_value={}), \
             patch('prefill.checked_pair', return_value={'legs': items}), \
             patch('prefill.private_page', fake_private_page):
            t0 = time.monotonic()
            pair_handler.do_POST()
            self.assertLess(time.monotonic() - t0, 1.5)
            p_status, p_body = pair_handler.reply.call_args.args
            self.assertEqual(p_status, 409)
            release2.set()
            time.sleep(0.15)
            self.assertTrue(all(l['status'] == 'failed' for l in p_body['legs']), p_body)
            for book in ('Tipos', 'NikeSK'):
                acquired = P.WINDOWS[book].acquire(blocking=False)
                if acquired:
                    P.WINDOWS[book].release()
                self.assertTrue(acquired, f'{book} slot leaked after timeout')

    def test_endash_event_name_splitting_in_python_helpers(self):
        """Regression #15: guest_target, open_guest, inspect_attempt accept en-dash ' – '."""
        from prefill import BrowserTimeout, Error, guest_target, inspect_attempt, open_guest
        fid = '30b3177a-f5dd-47cf-b769-26fd6320489d'
        url = 'https://stake.com/sports/ice-hockey/usa/nhl/1797120000000-chicago-utah'
        leg = dict(bookmaker='Stake', fixture=fid, market_id=fid + ':mkt406', type_id='406',
                   market_name='Winner (Incl. Overtime and Penalties)', selection_id='4',
                   event_name='Chicago \u2013 Utah', selection_name='Chicago', native_start=1797120000,
                   deep_link=dict(event_url=url))
        self.assertEqual(guest_target(leg), 'Chicago')

        # open_guest splits event_name before navigation
        page = Mock(url='https://stake.com/')
        page.goto.side_effect = Error('stop-after-split')
        with self.assertRaises(Error):
            open_guest(page, dict(leg, until=time.time() + 60, pick=False), [], {})

        # inspect_attempt FortunaSK splits en-dash event_name cleanly
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer'
        f_page = Mock(url=f_url)
        resp = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        f_page.goto.return_value = resp
        f_page.locator.return_value.filter.return_value.wait_for.side_effect = BrowserTimeout('no banner')
        res = inspect_attempt(f_page, dict(
            bookmaker='FortunaSK', pick=False, event_name='Alpha \u2013 Beta',
            deep_link=dict(event_url=f_url)))
        self.assertIs(res.get('event'), True, res)
        self.assertEqual(f_page.wait_for_function.call_args.kwargs['arg'], ['Alpha', 'Beta'])

    def _tipsport_leg(self, start_dt, *, event_name='Liaoning Flying Leopards - Beijing Ducks',
                      competition='CBA', fixture='8424987'):
        return dict(
            bookmaker='TipsportSK', source='prematch-cdp', fixture=fixture,
            market_id='111', selection_id='222', event_name=event_name,
            native_start=start_dt.timestamp(), native_competition=competition,
            deep_link=dict(
                event_url=f'https://www.tipsport.sk/kurzy/zapas/basketbal-liaoning-beijing/{fixture}',
            ),
        )

    def test_tipsport_kickoff_parser_relative_explicit_and_invalid(self):
        from prefill import TIPSPORT_TZ, _parse_tipsport_kickoff
        now_dt = datetime(2026, 12, 15, 14, 0, tzinfo=TIPSPORT_TZ)
        cases = [
            ('Dnes | 12:35 | Čínska liga', (date(2026, 12, 15), 12, 35)),
            ('Zajtra | 12:35 | Čínska liga', (date(2026, 12, 16), 12, 35)),
            ('Pozajtra | 09:05 | Čínska liga', (date(2026, 12, 17), 9, 5)),
            ('zajtra | 12:35 | Čínska liga', (date(2026, 12, 16), 12, 35)),
            ('18. 12. | 12:35 | Čínska liga', (date(2026, 12, 18), 12, 35)),
            ('18.12. | 12:35 | 1. slovenská liga', (date(2026, 12, 18), 12, 35)),
            ('18. 12. 2026 | 12:35 | CBA 2026/27', (date(2026, 12, 18), 12, 35)),
            ('18.12.26 | 12:35 | Čínska liga', (date(2026, 12, 18), 12, 35)),
            ('Pi 18. 12. | 12:35 | Čínska liga', (date(2026, 12, 18), 12, 35)),
            ('Zajtra 12:35 · Čínska liga', (date(2026, 12, 16), 12, 35)),
            ('05. 01. | 9:05 | Čínska liga', (date(2027, 1, 5), 9, 5)),
            ('18. 12. | 12:35 | Liga (Liverpool)', (date(2026, 12, 18), 12, 35)),
        ]
        for subtitle, expected in cases:
            with self.subTest(subtitle=subtitle):
                self.assertEqual(_parse_tipsport_kickoff(subtitle, now_dt), expected)

        invalid = [
            '',
            'Čínska liga',
            'Zajtra | Čínska liga',
            '12:35 | Čínska liga',
            'LIVE | 12:35 | Čínska liga',
            'Práve sa hrá | Čínska liga',
            'Zajtra | 25:00 | Čínska liga',
            'Zajtra | 12:60 | Čínska liga',
            '31. 02. | 12:35 | Čínska liga',
            '18. 12. 202 | 12:35 | Čínska liga',
            'Zajtra | 12:35 | Čínska liga | 15:00',
            'Dnes | 12:35 | Zajtra | 12:35',
            'U21 | Zajtra | 12:35 | Čínska liga',
        ]
        for subtitle in invalid:
            with self.subTest(invalid=subtitle):
                self.assertIsNone(_parse_tipsport_kickoff(subtitle, now_dt))

    def test_tipsport_midnight_and_timezone_boundaries_bratislava(self):
        from prefill import TIPSPORT_TZ, _select_tipsport_candidate
        # Case 1 (CET UTC+1): 2026-12-15 23:30 UTC == 2026-12-16 00:30 CET.
        # Match on 2026-12-16 12:35 CET (11:35 UTC) is "Dnes" in Bratislava, NOT "Zajtra".
        now_utc = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc).timestamp()
        start_cet = datetime(2026, 12, 16, 12, 35, tzinfo=TIPSPORT_TZ)
        leg = self._tipsport_leg(start_cet, competition='CBA')
        row_dnes = {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Dnes | 12:35 | Čínska liga'], 'href': None}
        row_zajtra = {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': None}
        self.assertEqual(_select_tipsport_candidate([row_dnes], leg, now=now_utc), 0)
        self.assertIsNone(_select_tipsport_candidate([row_zajtra], leg, now=now_utc))

        # Case 2 (Pre-midnight CET): 2026-12-15 22:55 UTC == 2026-12-15 23:55 CET.
        # Match on 2026-12-16 00:15 CET (2026-12-15 23:15 UTC, same UTC day!) is "Zajtra | 00:15".
        now_pre = datetime(2026, 12, 15, 22, 55, tzinfo=timezone.utc).timestamp()
        start_after_midnight = datetime(2026, 12, 16, 0, 15, tzinfo=TIPSPORT_TZ)
        leg_mid = self._tipsport_leg(start_after_midnight, competition='CBA')
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 00:15 | Čínska liga'], 'href': None}],
                leg_mid, now=now_pre,
            ),
            0,
        )
        self.assertIsNone(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Dnes | 00:15 | Čínska liga'], 'href': None}],
                leg_mid, now=now_pre,
            ),
        )

        # Case 3 (Summer CEST UTC+2): 2026-07-15 22:30 UTC == 2026-07-16 00:30 CEST.
        now_cest = datetime(2026, 7, 15, 22, 30, tzinfo=timezone.utc).timestamp()
        start_cest = datetime(2026, 7, 16, 12, 35, tzinfo=TIPSPORT_TZ)
        leg_cest = self._tipsport_leg(start_cest, competition='CBA')
        self.assertEqual(_select_tipsport_candidate([row_dnes], leg_cest, now=now_cest), 0)
        self.assertIsNone(_select_tipsport_candidate([row_zajtra], leg_cest, now=now_cest))

        # Case 4 (Year rollover in Bratislava): 2026-12-31 23:30 CET -> Zajtra is 2027-01-01, explicit 02. 01. is 2027-01-02.
        now_nye = datetime(2026, 12, 31, 23, 30, tzinfo=TIPSPORT_TZ).timestamp()
        leg_nyd = self._tipsport_leg(datetime(2027, 1, 1, 12, 35, tzinfo=TIPSPORT_TZ))
        leg_jan2 = self._tipsport_leg(datetime(2027, 1, 2, 12, 35, tzinfo=TIPSPORT_TZ))
        self.assertEqual(_select_tipsport_candidate([row_zajtra], leg_nyd, now=now_nye), 0)
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', '02. 01. | 12:35 | Čínska liga'], 'href': None}],
                leg_jan2, now=now_nye,
            ),
            0,
        )

    def test_tipsport_candidate_selection_positive_and_safety_rejections(self):
        from prefill import TIPSPORT_TZ, _select_tipsport_candidate
        now_ts = datetime(2026, 12, 15, 10, 0, tzinfo=TIPSPORT_TZ).timestamp()
        start_dt = datetime(2026, 12, 16, 12, 35, tzinfo=TIPSPORT_TZ)
        leg = self._tipsport_leg(start_dt, competition='CBA')
        good_href = '/kurzy/zapas/basketbal-liaoning-beijing/8424987/co-sa-tipuje'

        # Positive: localized league, en-dash vs hyphen, inline layout, playoff series disambiguation, legacy href-only.
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}],
                leg, now=now_ts,
            ),
            0,
        )
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards \u2013 Beijing Ducks', '16. 12. | 12:35 | Čínska liga'], 'href': None}],
                leg, now=now_ts,
            ),
            0,
        )
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['🏀', 'Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': None}],
                leg, now=now_ts,
            ),
            0,
        )
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks Zajtra | 12:35 | Čínska liga'], 'href': None}],
                leg, now=now_ts,
            ),
            0,
        )
        # Playoff series: Dnes 12:35 + Zajtra 12:35 -> unambiguously picks Zajtra (index 1).
        self.assertEqual(
            _select_tipsport_candidate(
                [
                    {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Dnes | 12:35 | Čínska liga'], 'href': None},
                    {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': None},
                ],
                leg, now=now_ts,
            ),
            1,
        )
        # Legacy href-bound row with no subtitle.
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Liaoning Flying Leopards - Beijing Ducks'], 'href': good_href}],
                leg, now=now_ts,
            ),
            0,
        )
        # Hyphenated team names & prefix-overlapping team names.
        leg_hy = self._tipsport_leg(start_dt, event_name='Saint-Étienne \u2013 Paris-SG', competition='Ligue 1')
        self.assertEqual(
            _select_tipsport_candidate(
                [{'lines': ['Saint-Étienne - Paris-SG', 'Zajtra | 12:35 | Francúzska liga'], 'href': None}],
                leg_hy, now=now_ts,
            ),
            0,
        )

        # Negative safety checks: every unsafe candidate MUST return None.
        unsafe_cases = [
            ('wrong_date_dnes', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Dnes | 12:35 | Čínska liga'], 'href': good_href}]),
            ('wrong_date_pozajtra', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Pozajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('wrong_date_explicit', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', '17. 12. | 12:35 | Čínska liga'], 'href': good_href}]),
            ('wrong_minute', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:30 | Čínska liga'], 'href': good_href}]),
            ('wrong_hour', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 13:35 | Čínska liga'], 'href': good_href}]),
            ('u21_team', [{'lines': ['Liaoning Flying Leopards U21 - Beijing Ducks U21', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('u19_team', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks U19', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('women_z_dot', [{'lines': ['Liaoning Flying Leopards ž. - Beijing Ducks ž.', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('women_W', [{'lines': ['Liaoning Flying Leopards W - Beijing Ducks W', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('reserve_B', [{'lines': ['Liaoning Flying Leopards B - Beijing Ducks B', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('reserve_word', [{'lines': ['Liaoning Flying Leopards Reserves - Beijing Ducks Reserves', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('u21_in_league', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga U21'], 'href': None}]),
            ('swapped_teams', [{'lines': ['Beijing Ducks - Liaoning Flying Leopards', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('partial_home', [{'lines': ['Liaoning - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('partial_away', [{'lines': ['Liaoning Flying Leopards - Beijing', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href}]),
            ('wrong_fixture_href', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': '/kurzy/zapas/basketbal-liaoning-beijing/9999999/co-sa-tipuje'}]),
            ('live_href', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': '/live/zapas/basketbal-liaoning-beijing/8424987'}]),
            ('live_subtitle', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'LIVE | 12:35 | Čínska liga'], 'href': None}]),
            ('no_subtitle_no_href', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks'], 'href': None}]),
            ('missing_time_subtitle', [{'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | Čínska liga'], 'href': good_href}]),
            ('ambiguous_duplicate', [
                {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href},
                {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': good_href},
            ]),
            ('ambiguous_unverified_sibling', [
                {'lines': ['Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga'], 'href': None},
                {'lines': ['Liaoning Flying Leopards - Beijing Ducks'], 'href': None},
            ]),
        ]
        for name, cands in unsafe_cases:
            with self.subTest(unsafe=name):
                self.assertIsNone(_select_tipsport_candidate(cands, leg, now=now_ts))


if __name__ == '__main__':
    unittest.main()
