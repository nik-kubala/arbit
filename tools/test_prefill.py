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
        # Betradar/lined market_id with numeric extId is valid for the same fixture UUID.
        self.assertEqual(guest_target(dict(leg, market_id=fid + ':mkt88000406')), 'Chicago')
        for change in (
            dict(selection_id='5'),
            dict(type_id='1'),
            dict(market_id='00000000-0000-0000-0000-000000000000:mkt406'),
            dict(market_id=fid + ':mkt0'),
            dict(market_id=fid + ':tpl406'),
            dict(market_id=fid + ':mkt'),
            dict(native_start=1797120001),
            dict(deep_link=dict(event_url=url + '?bet=1')),
        ):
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
            t._cancel.set()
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

        # P1-2: inspect_attempt Tipos & Synottip match en-dash event_name against hyphen DOM title
        for book, host in (('Tipos', 'tipkurz.etipos.sk'), ('Synottip', 'sport.synottip.sk')):
            with self.subTest(betsys_endash=book):
                b_url = f'https://{host}/zapas/555cxx123'
                b_page = Mock(url=b_url)
                b_page.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
                title_loc = Mock()
                title_loc.inner_text.return_value = 'Alpha - Beta'
                cookie_loc = Mock()
                cookie_loc.wait_for.side_effect = BrowserTimeout('no banner')
                cookie_loc.filter.return_value.wait_for.side_effect = BrowserTimeout('no banner')
                b_page.locator.side_effect = lambda sel, tl=title_loc, cl=cookie_loc: (
                    tl if sel == '.event-detail-title' else cl
                )
                b_res = inspect_attempt(b_page, dict(
                    bookmaker=book, pick=False, event_name='Alpha \u2013 Beta',
                    deep_link=dict(event_url=b_url),
                ))
                self.assertIs(b_res.get('event'), True, b_res)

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

    def _confirmed_pick_bundle(self, leg, *, sport='soccer'):
        from prefill import FIELDS
        now = time.time()
        other = dict(
            bookmaker='FortunaSK' if leg['bookmaker'] != 'FortunaSK' else 'NikeSK',
            source='prematch',
            fixture='ufo:mtch:other1-01' if leg['bookmaker'] != 'FortunaSK' else '99999',
            market_id='ufo:mkt:other1-01-m1' if leg['bookmaker'] != 'FortunaSK' else '88888',
            selection_id='ufo:opt:other1-01-m1-s1' if leg['bookmaker'] != 'FortunaSK' else '49',
            outcome='away',
            price=2.1,
            event_name=leg['event_name'],
            market_name=leg['market_name'],
            selection_name='Beta',
            native_start=leg['native_start'],
            native_competition=leg['native_competition'],
            type_id='00-00',
            deep_link=dict(
                bookmaker='FortunaSK' if leg['bookmaker'] != 'FortunaSK' else 'NikeSK',
                native_event_id='ufo:mtch:other1-01' if leg['bookmaker'] != 'FortunaSK' else '99999',
                native_market_id='ufo:mkt:other1-01-m1' if leg['bookmaker'] != 'FortunaSK' else '88888',
                native_selection_id='ufo:opt:other1-01-m1-s1' if leg['bookmaker'] != 'FortunaSK' else '49',
                event_url='https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer',
            ),
        )
        legs = [leg, other]
        proof = dict(
            status='confirmed', force_fresh=True, guarantee_verified=True, quotes_fresh=True,
            episode_since=now - 20, generation=4,
        )
        alloc_legs = [dict(l, stake=50.0) for l in legs]
        row = dict(
            key='k', active_since=now - 20, state='active', identity_verified=True,
            identity_valid_until=now + 60, live=False, actionable=True, actionable_until=now + 60,
            settlement_status='compatible', event={'sport': sport}, revalidation=proof.copy(),
            legs=legs, allocation=dict(valid=True, guarantee_safe=True, legs=alloc_legs),
        )
        result = dict(ok=True, key='k', revalidation=proof,
                      state=dict(running=True, eligibility={'ok': True}, opportunities=[row]))
        request = dict(
            key='k', episode=now - 20, until=now + 30, index=0,
            legs=[[l.get(k) for k in FIELDS] for l in legs],
        )
        return request, result

    def test_match_sports_and_betsys_markets_for_both_tipos_and_synottip(self):
        from prefill import MATCH_SPORTS, _betsys_tabs, attempt_leg, card_route, inspect_attempt

        for sp, label in (('soccer', 'Futbal'), ('basketball', 'Basketbal'), ('handball', 'Hádzaná'),
                          ('icehockey', 'Hokej'), ('tennis', 'Tenis'), ('volleyball', 'Volejbal'),
                          ('tabletennis', 'Stolný tenis')):
            self.assertEqual(MATCH_SPORTS.get(sp), label)

        now = time.time()
        valid_cases = [
            ('soccer', '19', 'Zápas', '1'),
            ('soccer', '64', '1. polčas', '0'),
            ('soccer', '81', '2. polčas', 'X'),
            ('tennis', '2', 'Víťaz zápasu', '1'),
            ('volleyball', '2', 'Víťaz zápasu', '2'),
            ('tabletennis', '2', 'Víťaz zápasu', '1'),
            ('basketball', '13', 'Víťaz (vrátane predĺženia)', '1'),
            ('icehockey', '100', 'Víťaz (vrátane predĺženia a nájazdov)', '2'),
            ('soccer', '24', 'Handicap', 'Tím 1 (-1.5)'),
            ('soccer', '68', '1. polčas - handicap', 'Tím 2 (+0.5)'),
            ('soccer', '85', '2. polčas - handicap', 'Tím 1 (-0.5)'),
            ('basketball', '182', 'Handicap (vrátane predĺženia)', 'Tím 2 (+4.5)'),
            ('soccer', '22', 'Handicap 0:1', 'Tím 1(0:1)'),
            ('soccer', '169', '1. polčas - handicap 0:1', 'Remíza'),
            ('soccer', '487', '2. polčas - handicap 1:0', 'Tím 2'),
            ('soccer', '25', 'Celkový počet gólov', 'Pod (2.5)'),
            ('soccer', '27', 'Alpha celkový počet gólov', 'Nad (1.5)'),
            ('soccer', '28', 'Beta celkový počet gólov', 'Pod (1.5)'),
            ('soccer', '69', '1. polčas - počet gólov', 'Nad (0.5)'),
            ('soccer', '70', '1. polčas - tím1 počet gólov', 'Nad (0.5)'),
            ('soccer', '71', '1. polčas - tím2 počet gólov', 'Pod (0.5)'),
            ('soccer', '89', '2. polčas - počet gólov', 'Pod (1.5)'),
            ('soccer', '90', '2. polčas - tím1 počet gólov', 'Nad (0.5)'),
            ('soccer', '91', '2. polčas - tím2 počet gólov', 'Pod (0.5)'),
            ('volleyball', '350', 'Počet setov', 'Nad (3.5)'),
        ]
        for book, host in (('Tipos', 'tipkurz.etipos.sk'), ('Synottip', 'sport.synottip.sk')):
            url = f'https://{host}/zapas/555cxx123'
            self.assertTrue(card_route(url + '?gameGroup=42', dict(bookmaker=book, routes=[url])))
            self.assertFalse(card_route(url + '?gameGroup=abc', dict(bookmaker=book, routes=[url])))
            for sport, tid, mname, sname in valid_cases:
                with self.subTest(book=book, sport=sport, tid=tid):
                    leg = dict(
                        bookmaker=book, source='prematch', fixture='555', market_id='777', selection_id='1',
                        outcome='home', price=2.1, event_name='Alpha - Beta', market_name=mname,
                        selection_name=sname, type_id=tid, native_start=now + 3600,
                        native_competition='Liga / Liga X',
                        deep_link=dict(bookmaker=book, native_event_id='555', native_market_id='777',
                                       native_selection_id='1', event_url=url),
                    )
                    req, res = self._confirmed_pick_bundle(leg, sport=sport)
                    picked = checked_pick(req, res)
                    self.assertEqual(picked['type_id'], tid)
                    self.assertEqual(picked['sport'], sport)

            # Fail-closed rejections for both Tipos and Synottip
            bad_cases = [
                ('tennis', '19', 'Zápas', '1'),
                ('tennis', '2', 'Víťaz zápasu', '0'),
                ('soccer', '24', 'Handicap', 'Tím 1 (1.5)'),
                ('soccer', '24', 'Handicap', 'Tím 1'),
                ('soccer', '25', 'Celkový počet gólov', 'Pod'),
                ('soccer', '45', 'Presný výsledok', '1:0'),
                ('golf', '2', 'Víťaz zápasu', '1'),
            ]
            for sport, tid, mname, sname in bad_cases:
                with self.subTest(reject_book=book, sport=sport, tid=tid, sname=sname):
                    leg = dict(
                        bookmaker=book, source='prematch', fixture='555', market_id='777', selection_id='1',
                        outcome='home', price=2.1, event_name='Alpha - Beta', market_name=mname,
                        selection_name=sname, type_id=tid, native_start=now + 3600,
                        native_competition='Liga / Liga X',
                        deep_link=dict(bookmaker=book, native_event_id='555', native_market_id='777',
                                       native_selection_id='1', event_url=url),
                    )
                    req, res = self._confirmed_pick_bundle(leg, sport=sport)
                    with self.assertRaises(ValueError):
                        checked_pick(req, res)

            # attempt_leg needs_line enforcement for both Tipos and Synottip
            cur = dict(event_url=url, price=2.1, native_start=now + 3600, type_id='24',
                       market_name='Handicap', selection_name='Tím 1 (-1.5)')
            snap = dict(bookmaker=book, source='prematch', fixture='555', market_id='777', selection_id='1')
            with patch('prefill.inspector_get', return_value=cur):
                self.assertFalse(attempt_leg(dict(leg=snap, live=False, pick=True))['pick'])
                self.assertFalse(attempt_leg(dict(
                    leg=dict(snap, market_name='Handicap', selection_name='Tím 1 (+1.5)'), live=False, pick=True,
                ))['pick'])
                self.assertTrue(attempt_leg(dict(
                    leg=dict(snap, market_name='Handicap', selection_name='Tím 1 (-1.5)'), live=False, pick=True,
                ))['pick'])

        # Generalized BetSys tab mapping
        self.assertEqual(_betsys_tabs('Handicap'), ['Handicap'])
        self.assertEqual(_betsys_tabs('1. polčas - handicap'), ['Handicap', 'Polčasy'])
        self.assertEqual(_betsys_tabs('1. polčas - počet gólov'), ['Góly', 'Polčasy'])
        self.assertEqual(_betsys_tabs('Počet bodov (vrátane predĺženia)'), ['Body'])
        self.assertEqual(_betsys_tabs('Počet setov'), ['Sety'])
        self.assertEqual(_betsys_tabs('Celkový počet gemov'), ['Gemy'])
        self.assertEqual(_betsys_tabs('1. polčas'), ['Polčasy'])

        # Synottip non-Zápas triggers tab switch + mode='page' pre-check + select_once
        syn_url = 'https://sport.synottip.sk/zapas/555cxx123'
        syn_leg = dict(
            bookmaker='Synottip', source='prematch', fixture='555', market_id='777', selection_id='1',
            outcome='home', price=2.1, event_name='Alpha - Beta', market_name='Handicap',
            selection_name='Tím 1 (-1.5)', type_id='24', sport='soccer',
            native_start=now + 3600, native_competition='Liga / Liga X', until=now + 60,
            pick=True, verified=True, deep_link=dict(event_url=syn_url),
        )
        page = Mock(url=syn_url)
        page.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        title_loc = Mock()
        title_loc.inner_text.return_value = 'Alpha - Beta'
        tab_ctrl = Mock()
        tab_ctrl.count.return_value = 1
        tab_ctrl.evaluate.return_value = False
        tabs_loc = Mock()
        tabs_loc.filter.return_value = tab_ctrl
        cookie_loc = Mock()
        cookie_loc.wait_for.side_effect = __import__('prefill').BrowserTimeout('no cookie')

        def loc_side_effect(sel):
            if sel == '.event-detail-title':
                return title_loc
            if sel == '.event-detail-tabs div[data-test-role="game-group-tabs__item"]':
                return tabs_loc
            return cookie_loc

        page.locator.side_effect = loc_side_effect
        page.evaluate.return_value = False
        page.wait_for_function.return_value.json_value.return_value = {'price': 2.1}
        with patch('prefill.select_once') as mock_sel:
            mock_sel.side_effect = lambda p, t, r, d, **kw: r.update(added=True, price=2.1)
            res = inspect_attempt(page, syn_leg)
        self.assertIs(res['added'], True, res)
        tab_ctrl.click.assert_called_once()
        mock_sel.assert_called_once()
        self.assertEqual(mock_sel.call_args.args[1]['sport_label'], 'Futbal')

    def test_nike_detail_moneyline_period_handicap_totals_and_rejections(self):
        from prefill import nike_detail

        def make_resp(header, market_id, tip, cell_name, *, enabled=True, locked=False,
                      is_live=False, state='RUNNING', odds=2.10):
            payload = dict(
                sportEvents=[dict(
                    sportEventId='12345', isLive=is_live, tournamentId='901',
                    tournamentName='Liga X', participants=['Alpha', 'Beta'],
                    expiration='2026-12-20T12:00:00+00:00',
                )],
                bets=[dict(
                    betId='678', sportEventId='12345', marketId=market_id, header=header,
                    game='Prematch', bettingState=state,
                    selectionGrid=[[dict(type='selection', tip=tip, name=cell_name,
                                         odds=odds, enabled=enabled, locked=locked)]],
                )],
            )
            r = Mock()
            r.json.return_value = payload
            return r

        def make_leg(header, type_id, tip, sel_name):
            return dict(
                fixture='12345', market_id='678', type_id=str(type_id), selection_id=str(tip),
                competition_id='901', native_competition='Liga X', event_name='Alpha – Beta',
                market_name=header, selection_name=sel_name,
            )

        # Positive: 3-way Zápas, 2-way Moneyline/DNB/OT (NO trailing number!), period Handicap & Totals
        positives = [
            ('Zápas', 361, '49', 'Alpha'),
            ('Zápas', 361, '51', '12'),
            ('Víťaz zápasu', 367, '49', 'Alpha'),
            ('Víťaz zápasu do rozhodnutia', 324, '50', 'Beta'),
            ('Stávka bez remízy', 627, '49', 'Alpha'),
            ('1.polčas', 223, '88', 'Remíza'),
            ('Handicap', 458, '50', 'Beta +3.5'),
            ('1. polčas - Handicap', 10318, '49', 'Alpha -1.5'),
            ('Alpha - Beta Handicap vrátane predĺženia', 3127, '50', 'Beta +4.5'),
            ('Handicap - 1.tretina', 3142, '49', 'Alpha -0.5'),
            ('Alpha - Beta Počet gólov', 3675, '49', 'menej ako 2.5'),
            ('Počet gólov 1.polčas', 507, '50', 'viac ako 1.5'),
            ('1.polčas počet bodov', 182, '49', 'menej ako 82.5'),
            ('Body v 2.štvrt.', 420, '50', 'viac ako 41.5'),
            ('Alpha - Beta: Poč.gemov 1.set', 580, '49', 'menej ako 9.5'),
        ]
        for header, tid, tip, sname in positives:
            with self.subTest(ok=header, tid=tid, tip=tip):
                out = nike_detail(make_resp(header, tid, tip, sname), make_leg(header, tid, tip, sname))
                self.assertEqual(out['native_price'], 2.10)

        # Negative: Handicap/Totals missing trailing line, unsigned handicap, invalid tip, locked/disabled/mismatched
        for label, resp, leg in [
            ('hcp_no_line', make_resp('Handicap', 458, '49', 'Alpha'), make_leg('Handicap', 458, '49', 'Alpha')),
            ('hcp_unsigned', make_resp('Handicap', 458, '50', 'Beta 1.5'), make_leg('Handicap', 458, '50', 'Beta 1.5')),
            ('period_hcp_unsigned', make_resp('1. polčas - Handicap', 10318, '49', 'Alpha 1.5'),
             make_leg('1. polčas - Handicap', 10318, '49', 'Alpha 1.5')),
            ('tot_no_line', make_resp('Počet gólov 1.polčas', 507, '49', 'menej ako'),
             make_leg('Počet gólov 1.polčas', 507, '49', 'menej ako')),
            ('hcp_draw_tip', make_resp('Handicap', 458, '88', 'Alpha -1.5'),
             make_leg('Handicap', 458, '88', 'Alpha -1.5')),
            ('locked_cell', make_resp('Víťaz zápasu', 367, '49', 'Alpha', locked=True),
             make_leg('Víťaz zápasu', 367, '49', 'Alpha')),
            ('disabled_cell', make_resp('Víťaz zápasu', 367, '49', 'Alpha', enabled=False),
             make_leg('Víťaz zápasu', 367, '49', 'Alpha')),
            ('wrong_type_id', make_resp('Víťaz zápasu', 367, '49', 'Alpha'),
             make_leg('Víťaz zápasu', 324, '49', 'Alpha')),
            ('wrong_header', make_resp('Víťaz zápasu', 367, '49', 'Alpha'),
             make_leg('Zápas', 367, '49', 'Alpha')),
            ('live_event', make_resp('Víťaz zápasu', 367, '49', 'Alpha', is_live=True),
             make_leg('Víťaz zápasu', 367, '49', 'Alpha')),
        ]:
            with self.subTest(reject=label):
                with self.assertRaises(ValueError):
                    nike_detail(resp, leg)

    def test_fortuna_url_regex_unified_and_hud_leg_safe_selection_long(self):
        from prefill import _FORTUNA_EVENT_URL_RE, checked_pair, hud_leg, FIELDS

        urls_ok = [
            'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta?filter=all&tab=offer',
            'https://www.ifortuna.sk/stavkovanie/futbal/slovensko/nike-liga/alpha-beta?filter=all&tab=offer',
        ]
        urls_bad = [
            'https://www.ifortuna.sk/stavkovanie/alpha-beta?filter=all&tab=offer',
            'https://www.ifortuna.sk/stavkovanie/futbal//alpha-beta?filter=all&tab=offer',
            'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta',
            'https://evil.test/stavkovanie/futbal/alpha-beta?filter=all&tab=offer',
        ]
        for u in urls_ok:
            self.assertTrue(_FORTUNA_EVENT_URL_RE.fullmatch(u), u)
        for u in urls_bad:
            self.assertIsNone(_FORTUNA_EVENT_URL_RE.fullmatch(u), u)

        # hud_leg fetches selection_long safely even if live price ticked slightly (2.10 -> 2.12)
        now = time.time()
        sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'
        url_2seg = urls_ok[0]
        f_leg = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:abcd1234-ef56',
            market_id='ufo:mkt:abcd1234-ef56-mkt9', selection_id=sid, outcome='home',
            price=2.10, event_name='Alpha - Beta', market_name='Zápas', selection_name='Alpha',
            type_id='00-00', native_start=now + 3600, native_competition='Liga X',
            deep_link=dict(
                bookmaker='FortunaSK', native_event_id='ufo:mtch:abcd1234-ef56',
                native_market_id='ufo:mkt:abcd1234-ef56-mkt9', native_selection_id=sid,
                event_url=url_2seg,
                betslip_url=url_2seg + '&productSelections=PREMATCH-' + sid.replace(':', '%3A'),
                capabilities=dict(prefill_betslip=True),
            ),
        )
        ticked = dict(f_leg, event_url=url_2seg, price=2.12, selection_long='Výhra Alpha')
        with patch('prefill.inspector_get', return_value=ticked):
            hud = hud_leg(f_leg)
        self.assertEqual(hud['selection_long'], 'Výhra Alpha')

        # Identity mismatch must NOT attach wrong selection_long
        wrong_sel = dict(ticked, selection_name='Beta', selection_long='Výhra Beta')
        with patch('prefill.inspector_get', return_value=wrong_sel):
            hud_bad = hud_leg(f_leg)
        self.assertNotIn('selection_long', hud_bad)

        # Both checked_pick AND checked_pair accept the same 2-segment Fortuna URL and ticked selection_long
        req, res = self._confirmed_pick_bundle(f_leg)
        with patch('prefill.inspector_get', return_value=ticked):
            picked, card = checked_pick(req, res, with_card=True)
        self.assertEqual(card[0]['selection_long'], 'Výhra Alpha')

        pair_req, state, row = self._pair_state(False)
        row['legs'][0] = f_leg
        row['revalidation']['legs'][0].update(
            bookmaker='FortunaSK', fixture_id=f_leg['fixture'],
            market_id=f_leg['market_id'], selection_id=f_leg['selection_id'], price=2.10,
        )
        row['allocation']['legs'][0] = dict(f_leg, stake=50.0)
        pair_req['legs'][0] = [f_leg.get(k) for k in FIELDS]
        with patch('prefill.inspector_get', return_value=ticked):
            pair = checked_pair(pair_req, state)
        self.assertEqual(pair['legs'][0]['status'], 'supported')
        self.assertEqual(pair['legs'][0]['card'][0]['selection_long'], 'Výhra Alpha')

    def test_tipsport_expanded_markets_and_needs_line_fail_closed(self):
        from prefill import attempt_leg

        url = 'https://www.tipsport.sk/kurzy/zapas/alpha-beta/8424987'
        base = dict(
            bookmaker='TipsportSK', fixture='8424987', market_id='111', selection_id='222',
            event_name='Alpha - Beta', native_start=time.time() + 3600,
            deep_link=dict(event_url=url),
        )
        for tid, sname, expected in [
            ('WINNER_WHOLE_MATCH', '1', 'Alpha'),
            ('WINNER_WHOLE_MATCH', '0', 'Remíza'),
            ('WINNER_WHOLE_MATCH', '2', 'Beta'),
            ('WINNER_WHOLE_MATCH', '10', 'Neprehra Alpha'),
            ('WINNER_WHOLE_MATCH', '02', 'Neprehra Beta'),
            ('WINNER_WHOLE_MATCH', '12', 'Nebude remíza'),
            ('WINNER_3W', '1', 'Alpha'),
            ('WINNER_3W-1/2', 'Remíza', 'Remíza'),
            ('WINNER_2W', '2', 'Beta'),
            ('WINNER_2W-1/1', 'Alpha', 'Alpha'),
            ('WINNER_FINAL_DECISION', 'Alpha', 'Alpha'),
            ('DRAW_NO_BET', '1', 'Alpha'),
            ('WINNER_FIRST_GAME_PART', '0', 'Remíza'),
            ('WINNER_2W_SET', '1', 'Alpha'),
            ('WINNER_QUARTER', '2', 'Beta'),
            ('WINNER_HALFTIME', '10', 'Neprehra Alpha'),
            ('ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME', 'Alpha (-3.5)', 'Alpha (-3.5)'),
            ('ASIAN_HANDICAP_2W', 'Beta (+1.5)', 'Beta (+1.5)'),
            ('ASIAN_TOTAL_WHOLE_MATCH_GAMS', 'Menej ako 22.5', 'Menej ako 22.5'),
            ('ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS', '+ 215.5', '+ 215.5'),
            ('ASIAN_TOTAL_55', 'Viac ako 5.5', 'Viac ako 5.5'),
        ]:
            with self.subTest(ok_tid=tid, sname=sname):
                self.assertEqual(guest_target(dict(base, type_id=tid, selection_name=sname)), expected)

        for tid, sname in [
            ('WINNER_2W', '0'),
            ('WINNER_2W_SET', '10'),
            ('ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME', 'Alpha 3.5'),
            ('ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME', 'Alpha'),
            ('ASIAN_TOTAL_WHOLE_MATCH_GAMS', 'Menej ako'),
            ('EXACT_RESULT', '1:0'),
            ('UNKNOWN_TYPE', 'Alpha'),
        ]:
            with self.subTest(reject_tid=tid, sname=sname):
                with self.assertRaises(ValueError):
                    guest_target(dict(base, type_id=tid, selection_name=sname))

        # attempt_leg needs_line enforcement on Tipsport lined markets
        cur_hcp = dict(
            event_url=url, price=2.1, native_start=time.time() + 3600,
            type_id='ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME',
            market_name='Handicap vrátane predĺženia', selection_name='Alpha (-3.5)',
        )
        snap = dict(bookmaker='TipsportSK', source='prematch-cdp', fixture='8424987', market_id='111', selection_id='222')
        with patch('prefill.inspector_get', return_value=cur_hcp):
            self.assertFalse(attempt_leg(dict(leg=snap, live=False, pick=True))['pick'])
            self.assertFalse(attempt_leg(dict(
                leg=dict(snap, market_name='Handicap vrátane predĺženia', selection_name='Alpha (+3.5)'),
                live=False, pick=True,
            ))['pick'])
            self.assertFalse(attempt_leg(dict(
                leg=dict(snap, selection_name='Alpha (-3.5)'), live=False, pick=True,
            ))['pick'])
            self.assertTrue(attempt_leg(dict(
                leg=dict(snap, market_name='Handicap vrátane predĺženia', selection_name='Alpha (-3.5)'),
                live=False, pick=True,
            ))['pick'])

        # Missing sign on current handicap selection fails closed
        with patch('prefill.inspector_get', return_value=dict(cur_hcp, selection_name='Alpha 3.5')):
            self.assertFalse(attempt_leg(dict(
                leg=dict(snap, market_name='Handicap vrátane predĺženia', selection_name='Alpha 3.5'),
                live=False, pick=True,
            ))['pick'])

    def test_stake_all_markets_betradar_mid_needs_line_and_tab_routes(self):
        from prefill import _STAKE_LINED_TYPES, attempt_leg, hud_leg

        fid = '30b3177a-f5dd-47cf-b769-26fd6320489d'
        start = 1797120000

        def s_url(sport_slug):
            return f'https://stake.com/sports/{sport_slug}/cat/league/{start * 1000}-alpha-beta'

        valid = [
            ('soccer', '1', '1x2', '1', 'Alpha', 'mkt1'),
            ('soccer', '60', '1st Half - 1x2', '2', 'Draw', 'mkt88000060'),
            ('soccer', '10', 'Double Chance', '9', 'Alpha or Draw', 'mkt10'),
            ('soccer', '11', 'Draw No Bet', '4', 'Alpha', 'mkt88000011'),
            ('ice-hockey', '406', 'Winner (Incl. Overtime and Penalties)', '5', 'Beta', 'mkt406'),
            ('tennis', '186', 'Winner', '4', 'Alpha', 'mkt88000186'),
            ('volleyball', '202', '1st Set - Winner', '5', 'Beta', 'mkt88000202'),
            ('soccer', '29', 'Both Teams to Score', '74', 'Yes', 'mkt29'),
            ('soccer', '75', '1st Half - Both Teams to Score', '76', 'No', 'mkt75'),
            ('soccer', '95', '2nd Half - Both Teams to Score', '74', 'Yes', 'mkt95'),
            ('ice-hockey', '419', 'Odd/Even (Incl. Overtime and Penalties)', '70', 'Odd', 'mkt419'),
            ('soccer', '16', 'Asian Handicap', '1714', 'Alpha (-1.5)', 'mkt88000016'),
            ('soccer', '16', 'Handicap', '1715', 'Beta +1.5', 'mkt88000017'),
            ('ice-hockey', '410', 'Handicap (Incl. Overtime and Penalties)', '1714', 'Alpha (-1.5)', 'mkt88000410'),
            ('volleyball', '188', 'Set Handicap', '1715', 'Beta (+1.5)', 'mkt88000188'),
            ('soccer', '18', 'Total', '12', 'Over 2.5', 'mkt88000018'),
            ('soccer', '68', '1st Half - Total', '13', 'Under 1.5', 'mkt88000068'),
            ('soccer', '19', 'Alpha Total', '12', 'Over 1.5', 'mkt88000019'),
            ('soccer', '20', 'Away Total', '13', 'Under 0.5', 'mkt88000020'),
            ('ice-hockey', '412', 'Total (Incl. Overtime and Penalties)', '12', 'Over 5.5', 'mkt88000412'),
            ('volleyball', '314', 'Total Sets', '13', 'Under 3.5', 'mkt88000314'),
            ('volleyball', '238', 'Total Points', '12', 'Over 179.5', 'mkt88000238'),
        ]
        for sport_slug, tid, mname, sid, sname, mkt in valid:
            with self.subTest(ok=tid, mkt=mkt):
                url = s_url(sport_slug)
                leg = dict(
                    bookmaker='Stake', fixture=fid, market_id=f'{fid}:{mkt}', type_id=tid,
                    market_name=mname, selection_id=sid, selection_name=sname,
                    event_name='Alpha - Beta', native_start=start,
                    deep_link=dict(event_url=url),
                )
                self.assertEqual(guest_target(leg), sname)
                hud = hud_leg(leg)
                if tid in ('60', '68', '75', '95'):
                    self.assertEqual(hud['routes'][-1], url + '/markets/1st2ndhalfmarkets')
                elif tid == '419':
                    self.assertEqual(hud['routes'][-1], url + '/markets/all')
                else:
                    self.assertEqual(hud['routes'][-1], url)
                    self.assertIn(url + '/markets/all', hud['routes'])

        # Reject wrong team/sign/outcome/sport/market_id
        for label, overrides in [
            ('hcp_wrong_team_for_1714', dict(type_id='16', market_name='Asian Handicap', selection_id='1714', selection_name='Beta (-1.5)')),
            ('hcp_unsigned', dict(type_id='16', market_name='Asian Handicap', selection_id='1714', selection_name='Alpha 1.5')),
            ('hcp_wrong_sid', dict(type_id='16', market_name='Asian Handicap', selection_id='12', selection_name='Alpha (-1.5)')),
            ('tot_wrong_sid', dict(type_id='18', market_name='Total', selection_id='13', selection_name='Over 2.5')),
            ('tot_wrong_sport', dict(type_id='238', market_name='Total Points', selection_id='12', selection_name='Over 179.5')),
            ('bad_mid_prefix', dict(market_id='00000000-0000-0000-0000-000000000000:mkt16')),
            ('bad_mid_zero', dict(market_id=f'{fid}:mkt0')),
        ]:
            with self.subTest(reject=label):
                base_leg = dict(
                    bookmaker='Stake', fixture=fid, market_id=f'{fid}:mkt88000016', type_id='16',
                    market_name='Asian Handicap', selection_id='1714', selection_name='Alpha (-1.5)',
                    event_name='Alpha - Beta', native_start=start,
                    deep_link=dict(event_url=s_url('soccer')),
                )
                base_leg.update(overrides)
                with self.assertRaises(ValueError):
                    guest_target(base_leg)

        # ALL 10 lined Stake types require original line in attempt_leg
        self.assertEqual(_STAKE_LINED_TYPES, frozenset({'16', '18', '19', '20', '68', '188', '238', '314', '410', '412'}))
        for tid in sorted(_STAKE_LINED_TYPES):
            is_hcp = tid in ('16', '410', '188')
            good_name = 'Alpha (-1.5)' if is_hcp else 'Over 2.5'
            bad_name = 'Alpha (+1.5)' if is_hcp else 'Over 3.5'
            cur = dict(type_id=tid, selection_name=good_name, native_start=time.time() + 3600,
                       price=2.0, event_url=s_url('soccer'))
            snap = dict(bookmaker='Stake', source='prematch', fixture=fid,
                        market_id=f'{fid}:mkt880000{tid}', selection_id='1714' if is_hcp else '12')
            with patch('prefill.inspector_get', return_value=cur):
                self.assertFalse(attempt_leg(dict(leg=snap, live=False, pick=True))['pick'], tid)
                self.assertFalse(attempt_leg(dict(leg=dict(snap, selection_name=bad_name), live=False, pick=True))['pick'], tid)
                self.assertTrue(attempt_leg(dict(leg=dict(snap, selection_name=good_name), live=False, pick=True))['pick'], tid)

    def test_passive_status_exact_schema_and_no_chrome_no_secrets(self):
        import json as _json
        import prefill as P

        expected_keys = {
            'status', 'ok', 'passive', 'version', 'support_matrix_version',
            'chrome_ready', 'busy', 'state', 'open_guest_windows',
            'open_guest_window_warning', 'active_books',
            'profile_empty_slip_click_supported', 'empty_slip_guard',
            'stake_input_guard', 'stake_input_prefill_supported',
        }
        handler = object.__new__(Handler)
        handler.path, handler.headers = '/status', HTTPMessage()
        handler.headers['Host'] = '127.0.0.1:18791'
        handler.headers['Origin'] = 'http://127.0.0.1:18790'
        handler.reply = Mock()

        with patch('prefill.sync_playwright', side_effect=AssertionError('must not launch playwright')), \
             patch('prefill.subprocess.Popen', side_effect=AssertionError('must not spawn process')), \
             patch('prefill.subprocess.run', side_effect=AssertionError('must not run subprocess')), \
             patch('prefill.proxy_config', side_effect=AssertionError('must not read proxy.json')), \
             patch('prefill.inspector_get', side_effect=AssertionError('must not contact network')):
            handler.do_GET()

        status_code, payload = handler.reply.call_args.args
        self.assertEqual(status_code, 200)
        self.assertEqual(set(payload.keys()), expected_keys)
        self.assertEqual(payload['status'], 'ok')
        self.assertIs(payload['ok'], True)
        self.assertIs(payload['passive'], True)
        self.assertEqual(payload['version'], '1.0.0')
        self.assertIsInstance(payload['support_matrix_version'], str)
        self.assertTrue(payload['support_matrix_version'])
        self.assertIsInstance(payload['chrome_ready'], bool)
        self.assertIs(payload['empty_slip_guard'], True)
        self.assertIs(payload['stake_input_guard'], True)
        expected_books = {
            'FortunaSK': True, 'NikeSK': True, 'Tipos': True,
            'Synottip': True, 'TipsportSK': True, 'Stake': True,
            'MonacoBetSK': True,
        }
        self.assertEqual(payload['profile_empty_slip_click_supported'], expected_books)
        self.assertEqual(payload['stake_input_prefill_supported'], expected_books)
        serialized = _json.dumps(payload)
        for forbidden in ('proxy.json', 'surebet-private', '/Applications/', '/Users/', 'password'):
            self.assertNotIn(forbidden, serialized)

        # Bad Host/Origin -> 403
        bad_handler = object.__new__(Handler)
        bad_handler.path, bad_handler.headers = '/status', HTTPMessage()
        bad_handler.headers['Host'] = '127.0.0.1:18791'
        bad_handler.headers['Origin'] = 'http://evil.test'
        bad_handler.reply = Mock()
        bad_handler.do_GET()
        self.assertEqual(bad_handler.reply.call_args.args[0], 403)

        # Tracks open_guest_windows, active_books, and busy state accurately under locks
        self.assertTrue(P.WINDOWS['Stake'].acquire(timeout=2))
        self.assertTrue(P.BUSY.acquire(timeout=2))
        try:
            with P._track_guest_window():
                snap = P.status_payload()
                self.assertEqual(snap['open_guest_windows'], 1)
                self.assertIs(snap['open_guest_window_warning'], True)
                self.assertIn('Stake', snap['active_books'])
                self.assertIs(snap['busy'], True)
                self.assertEqual(snap['state'], 'busy')
        finally:
            P.BUSY.release()
            P.WINDOWS['Stake'].release()
        snap_after = P.status_payload()
        self.assertEqual(snap_after['open_guest_windows'], 0)
        self.assertIs(snap_after['open_guest_window_warning'], False)
        self.assertNotIn('Stake', snap_after['active_books'])
        self.assertIs(snap_after['busy'], False)
        self.assertEqual(snap_after['state'], 'idle')

        # Explicit CHROME_FOR_TESTING override controls chrome_ready without spawning Chrome
        import os, tempfile, threading, http.client
        with tempfile.TemporaryDirectory() as tmp:
            fake_chrome = Path(tmp) / 'fake-cft'
            fake_chrome.write_text('bin', encoding='utf-8')
            missing_chrome = Path(tmp) / 'does-not-exist'
            with patch.dict(os.environ, {'CHROME_FOR_TESTING': str(fake_chrome)}):
                self.assertIs(P.status_payload()['chrome_ready'], True)
            with patch.dict(os.environ, {'CHROME_FOR_TESTING': str(missing_chrome)}):
                self.assertIs(P.status_payload()['chrome_ready'], False)

        # Live loopback GET /status emits Cache-Control: no-store and exact CORS headers
        srv = P.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('GET', '/status', headers={'Host': P.HOST, 'Origin': P.ORIGIN})
                resp = conn.getresponse()
                data = _json.loads(resp.read())
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader('Cache-Control'), 'no-store')
                self.assertEqual(resp.getheader('Access-Control-Allow-Origin'), P.ORIGIN)
                self.assertEqual(resp.getheader('Access-Control-Allow-Methods'), 'GET')
                self.assertEqual(data['status'], 'ok')
                self.assertIs(data['empty_slip_guard'], True)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_allow_profile_click_fail_closed_parsing_and_prefill_ignores_it(self):
        import json as _json
        from contextlib import nullcontext
        from prefill import parse_allow_profile_click

        self.assertIs(parse_allow_profile_click({'allow_profile_empty_slip_click': True}), True)
        for raw in (
            {},
            {'allow_profile_empty_slip_click': False},
            {'allow_profile_empty_slip_click': None},
            {'allow_profile_empty_slip_click': 'true'},
            {'allow_profile_empty_slip_click': 1},
            {'allow_profile_empty_slip_click': [True]},
            None,
        ):
            self.assertIs(parse_allow_profile_click(raw), False, repr(raw))

        # POST /prefill MUST ignore allow_profile_empty_slip_click=True and never touch private_page/profile click
        now = time.time()
        leg = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:a1-b1',
            market_id='ufo:mkt:a1-b1-m1', selection_id='ufo:opt:a1-b1-m1-s1',
            price=2.1, outcome='home', until=now + 60, pick=True, verified=True,
            deep_link=dict(event_url='https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer'),
        )
        page = Mock(url=leg['deep_link']['event_url'])
        page.context.pages = []
        req_body = _json.dumps(dict(key='k', until=now + 60, allow_profile_empty_slip_click=True)).encode()
        handler = self._handler('/prefill', req_body)
        with patch('prefill.revalidate', return_value={}), \
             patch('prefill.checked_pick', return_value=(leg, None)), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', return_value=nullcontext(page)) as mock_guest, \
             patch('prefill.private_page', side_effect=AssertionError('/prefill must never use private_page')), \
             patch('prefill.attempt_profile_click', side_effect=AssertionError('/prefill must never call attempt_profile_click')), \
             patch('prefill.open_pick', return_value=dict(added=True, message='ok')) as mock_open:
            handler.do_POST()
        self.assertEqual(handler.reply.call_args.args[0], 200)
        mock_guest.assert_called_once()
        mock_open.assert_called_once()
        self.assertNotIn('allow_logged_in', mock_open.call_args.args[1])

    def test_attempt_profile_click_guards_skip_notes_and_hud_mount(self):
        from prefill import attempt_profile_click

        now = time.time()
        url = 'https://sport.synottip.sk/zapas/555cxx123'

        def make_card(*, book='Synottip', event_url=url, verified=True, manual_review=False, until=None, **extra):
            routes = [event_url, event_url + '/co-sa-tipuje'] if book == 'TipsportSK' else [event_url]
            hud = dict(
                bookmaker=book, source='prematch', fixture='555', market_id='777', selection_id='1',
                type_id='19', market_name='Zápas', selection_name='1', event_name='Alpha - Beta',
                native_competition='Liga / Liga X', native_start=now + 3600, price=2.10,
                sport='soccer', mode='hud', routes=routes, verified=verified,
                manual_review=manual_review, until=until if until is not None else now + 60,
                deep_link=dict(event_url=event_url),
            )
            hud.update(extra)
            return hud, [dict(bookmaker='FortunaSK', price=2.1, market_name='Zápas', selection_name='Beta', stake=50.0)], 'http://127.0.0.1:18790/bt'

        def make_page(final_url=url):
            p = Mock(url=final_url)
            p.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
            return p

        # 1. Default OFF / non-True -> read-only goto, 0 clicks, never calls inspect_attempt
        for flag in (False, None, 'true', 1):
            p = make_page()
            card = make_card()
            with patch('prefill.inspect_attempt', side_effect=AssertionError('must not attempt click when OFF')):
                out = attempt_profile_click(p, card, allow_profile_empty_slip_click=flag)
            self.assertEqual(out, {'attempted': False, 'clicked': False, 'skipped_reason': None})
            p.goto.assert_called_once()
            self.assertNotIn('profile_click_note', card[0])

        # 2. manual_review=True -> NEVER clicks, mounts read-only with Slovak note
        p = make_page()
        card = make_card(verified=False, manual_review=True)
        with patch('prefill.inspect_attempt', side_effect=AssertionError('must never click manual_review')):
            out = attempt_profile_click(p, card, allow_profile_empty_slip_click=True)
        self.assertEqual(out, {'attempted': False, 'clicked': False, 'skipped_reason': 'manual_review'})
        self.assertIn('Manuálna kontrola', card[0]['profile_click_note'])
        p.goto.assert_called_once()

        # 3. Expired leg -> NEVER clicks, sets expired note
        p = make_page()
        card = make_card(until=now - 5)
        with patch('prefill.inspect_attempt', side_effect=AssertionError('must never click expired')):
            out = attempt_profile_click(p, card, allow_profile_empty_slip_click=True)
        self.assertEqual(out, {'attempted': False, 'clicked': False, 'skipped_reason': 'expired'})
        self.assertIn('vypršal', card[0]['profile_click_note'])

        # 4. Non-empty slip & OTB enabled & price changed -> 0 clicks, exact skipped_reason + Slovak note
        for reason, expected_substr in (
            ('profile_slip_not_empty', 'nie je prázdny'),
            ('profile_otb_enabled', 'One-Tap-Bet'),
            ('price_changed', 'Kurz sa zmenil'),
        ):
            with self.subTest(reason=reason):
                p = make_page()
                card = make_card()
                with patch('prefill.inspect_attempt', return_value=dict(added=False, skipped_reason=reason)) as mock_ia:
                    out = attempt_profile_click(p, card, allow_profile_empty_slip_click=True)
                self.assertEqual(out, {'attempted': True, 'clicked': False, 'skipped_reason': reason})
                self.assertIn(expected_substr, card[0]['profile_click_note'])
                self.assertIs(mock_ia.call_args.kwargs.get('allow_logged_in'), True)

        # 5. select_once immediately refuses profile_slip_not_empty & profile_otb_enabled (dict) AND boolean False cleanly
        for reason in ('profile_slip_not_empty', 'profile_otb_enabled'):
            with self.subTest(select_once_refusal=reason):
                p = Mock()
                p.wait_for_function.return_value.json_value.return_value = {'ok': False, 'reason': reason}
                res = {'added': False}
                select_once(p, dict(price=2.10, verified=True), res, [], allow_logged_in=True)
                self.assertIs(res['added'], False)
                self.assertEqual(res['skipped_reason'], reason)
                p.evaluate.assert_not_called()
                # Verify allow_logged_in=True was forwarded to PICK
                self.assertIs(p.wait_for_function.call_args.kwargs['arg'].get('allow_logged_in'), True)

        # Dict refusal at preview stage cancels before click
        p_prev = Mock()
        p_prev.wait_for_function.side_effect = [
            Mock(json_value=Mock(return_value={'price': 2.10})),
            Mock(json_value=Mock(return_value={'ok': False, 'reason': 'profile_slip_not_empty'})),
        ]
        res_prev = {'added': False}
        select_once(p_prev, dict(price=2.10, verified=True), res_prev, [], allow_logged_in=True)
        self.assertIs(res_prev['added'], False)
        self.assertEqual(res_prev['skipped_reason'], 'profile_slip_not_empty')
        p_prev.evaluate.assert_not_called()

        # Boolean False at select stage reports not_clicked cleanly without crashing
        p_bool = Mock()
        p_bool.wait_for_function.side_effect = [
            Mock(json_value=Mock(return_value={'price': 2.10})),
            Mock(json_value=Mock(return_value=True)),
        ]
        p_bool.evaluate.return_value = False
        res_bool = {'added': False}
        select_once(p_bool, dict(price=2.10, verified=True), res_bool, [], allow_logged_in=True)
        self.assertIs(res_bool['added'], False)
        self.assertEqual(res_bool['skipped_reason'], 'not_clicked')

        # Guest select_once strips any stray allow_logged_in flag
        p_guest = Mock()
        p_guest.wait_for_function.return_value.json_value.return_value = {'price': 1.90}
        select_once(p_guest, dict(price=2.10, verified=True, allow_logged_in=True), {'added': False}, [])
        self.assertNotIn('allow_logged_in', p_guest.wait_for_function.call_args.kwargs['arg'])

        # 6. NikeSK profile click attaches /boxes/extended/sport-event-id XHR listener BEFORE page.goto
        nike_url = 'https://www.nike.sk/tipovanie/zapas/12345'
        events = []
        nike_page = Mock(url=nike_url)
        nike_page.on.side_effect = lambda ev, fn: events.append(('on', ev))
        def nike_goto(u, **kw):
            events.append(('goto', u))
            return Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        nike_page.goto.side_effect = nike_goto
        nike_page.locator.return_value.first.wait_for.return_value = None
        nike_page.locator.return_value.filter.return_value.wait_for.side_effect = __import__('prefill').BrowserTimeout('no cookie')
        nike_page.locator.return_value.count.return_value = 1
        nike_card = make_card(
            book='NikeSK', event_url=nike_url, fixture='12345', market_id='678', selection_id='49',
            type_id='361', competition_id='901',
        )
        attempt_profile_click(nike_page, nike_card, allow_profile_empty_slip_click=True)
        # Response listeners (watch_access + nike observe) registered BEFORE goto
        goto_idx = next(i for i, e in enumerate(events) if e[0] == 'goto')
        on_before_goto = [e for e in events[:goto_idx] if e == ('on', 'response')]
        self.assertGreaterEqual(len(on_before_goto), 2, events)

        # 7. TipsportSK profile click routes via safe open_guest (homepage search modal), NEVER direct /co-sa-tipuje GET
        tp_base = 'https://www.tipsport.sk/kurzy/zapas/alpha-beta/8424987'
        tp_page = make_page(tp_base + '/co-sa-tipuje')
        tp_card = make_card(
            book='TipsportSK', event_url=tp_base, fixture='8424987', market_id='111',
            selection_id='222', type_id='WINNER_WHOLE_MATCH', selection_name='1',
        )
        with patch('prefill.open_guest') as mock_og:
            mock_og.side_effect = lambda p, l, d, r, **kw: r.update(event=True, added=True, price=2.10)
            out_tp = attempt_profile_click(tp_page, tp_card, allow_profile_empty_slip_click=True)
        self.assertEqual(out_tp, {'attempted': True, 'clicked': True, 'skipped_reason': None})
        mock_og.assert_called_once()
        self.assertIs(mock_og.call_args.kwargs.get('allow_logged_in'), True)
        tp_page.goto.assert_not_called()

        # 8. TipsportSK 403 denial in profile click NEVER bypasses via direct GET
        tp_denied_page = make_page('https://www.tipsport.sk/')
        tp_denied_card = make_card(
            book='TipsportSK', event_url=tp_base, fixture='8424987', market_id='111',
            selection_id='222', type_id='WINNER_WHOLE_MATCH', selection_name='1',
        )
        with patch('prefill.open_guest') as mock_og_403:
            def deny_fn(p, l, d, r, **kw):
                d.append('403 · document · www.tipsport.sk')
                raise ValueError('unconfirmed')
            mock_og_403.side_effect = deny_fn
            with self.assertRaises(ValueError):
                attempt_profile_click(tp_denied_page, tp_denied_card, allow_profile_empty_slip_click=True)
        tp_denied_page.goto.assert_not_called()

    def test_hud_and_hud_pair_opt_in_profile_click_and_concurrent_barrier(self):
        import json as _json, threading
        from contextlib import contextmanager, nullcontext
        from prefill import open_cards

        now = time.time()
        url_t = 'https://tipkurz.etipos.sk/zapas/11cxx299'
        url_s = 'https://sport.synottip.sk/zapas/11cxx299'

        # (a) POST /hud passes allow_profile_empty_slip_click and returns profile_click outcome
        leg = dict(
            bookmaker='Tipos', source='prematch', fixture='11', market_id='12', selection_id='13',
            price=2.1, outcome='home', until=now + 60, pick=True, verified=True,
            deep_link=dict(event_url=url_t),
        )
        card = (dict(leg, mode='hud', routes=[url_t]), [], 'http://127.0.0.1:18790/bt')
        page = Mock(url=url_t)
        page.context.pages = []
        handler = self._handler('/hud', _json.dumps(dict(key='k', until=now + 60, allow_profile_empty_slip_click=True)).encode())
        with patch('prefill.revalidate', return_value={}), \
             patch('prefill.checked_pick', return_value=(leg, card)), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.private_page', return_value=nullcontext(page)), \
             patch('prefill.watch_access', return_value=[]), \
             patch('prefill.attempt_profile_click',
                   return_value={'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'}) as mock_apc, \
             patch('prefill.install_card', return_value=lambda: False) as mock_ic:
            handler.do_POST()
        status, body = handler.reply.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(body['profile_click'], {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'})
        self.assertIs(mock_apc.call_args.kwargs['allow_profile_empty_slip_click'], True)
        mock_ic.assert_called_once()

        # (b) open_cards with allow_profile_empty_slip_click=True keeps concurrent barrier + per-leg profile_click
        barrier = threading.Barrier(2)
        seen_allow = {}

        def fake_apc(p, c, *, allow_profile_empty_slip_click=False, denied=None, leg=None):
            book = (leg or c[0])['bookmaker']
            seen_allow[book] = allow_profile_empty_slip_click
            barrier.wait(timeout=10)
            if book == 'Tipos':
                return {'attempted': True, 'clicked': True, 'skipped_reason': None}
            c[0]['profile_click_note'] = 'Tiket v profile nie je prázdny — len HUD náhľad bez kliknutia.'
            return {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'}

        @contextmanager
        def fake_private(pw, book):
            yield Mock(url=url_t if book == 'Tipos' else url_s)

        @contextmanager
        def fake_pw():
            yield object()

        items = [
            dict(leg=dict(bookmaker='Tipos', until=now + 60, verified=True, manual_review=False),
                 card=(dict(bookmaker='Tipos', routes=[url_t], until=now + 60), [], 'bt'), notice=None),
            dict(leg=dict(bookmaker='Synottip', until=now + 60, verified=True, manual_review=False),
                 card=(dict(bookmaker='Synottip', routes=[url_s], until=now + 60), [], 'bt'), notice=None),
        ]
        with patch('prefill.sync_playwright', fake_pw), \
             patch('prefill.private_page', fake_private), \
             patch('prefill.watch_access', return_value=[]), \
             patch('prefill.attempt_profile_click', side_effect=fake_apc), \
             patch('prefill.install_card', return_value=lambda: False):
            out, threads = open_cards(items, allow_profile_empty_slip_click=True)
            for t in threads:
                t._done.wait(timeout=10)
                t.join(timeout=2)
        self.assertEqual(seen_allow, {'Tipos': True, 'Synottip': True})
        self.assertEqual([r['status'] for r in out], ['launched', 'launched'])
        self.assertEqual(out[0]['profile_click'], {'attempted': True, 'clicked': True, 'skipped_reason': None})
        self.assertEqual(out[1]['profile_click'], {'attempted': True, 'clicked': False, 'skipped_reason': 'profile_slip_not_empty'})

    def test_profile_click_unconfirmed_uncertain_state_and_defensive_checks(self):
        """P1-1 (click_unconfirmed truthful UNCERTAIN state) + P2-1 (strict allow_logged_in & verified is False)."""
        from prefill import BrowserTimeout, PROFILE_CLICK_NOTES, attempt_profile_click, inspect_attempt, open_guest

        now = time.time()
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta?filter=all&tab=offer'
        sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'

        def fortuna_card(*, hud_verified=True, meta_verified=True):
            hud = dict(
                bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:abcd1234-ef56',
                market_id='ufo:mkt:abcd1234-ef56-mkt9', selection_id=sid, type_id='00-00',
                market_name='Zápas', selection_name='Alpha', selection_long='Výhra Alpha',
                event_name='Alpha - Beta', native_competition='Liga X', native_start=now + 3600,
                price=2.10, sport='soccer', mode='hud', routes=[f_url], verified=hud_verified,
                manual_review=False, until=now + 60, deep_link=dict(event_url=f_url),
            )
            meta = dict(hud, verified=meta_verified)
            return (hud, [dict(bookmaker='NikeSK', price=2.1, market_name='Zápas', selection_name='Beta', stake=50.0)], 'bt'), meta

        # (a) P1-1 end-to-end through attempt_profile_click -> inspect_attempt -> select_once:
        # button.click() executed ('clicked'), then post-click proof wait times out -> added stays None,
        # outcome has clicked=None (NOT False!), skipped_reason='click_unconfirmed', truthful note without 'bez kliknutia', 0 retries.
        card, meta = fortuna_card()
        page = Mock(url=f_url)
        page.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        page.locator.return_value.filter.return_value.wait_for.side_effect = BrowserTimeout('no cookie')
        page.wait_for_function.side_effect = [
            Mock(json_value=Mock(return_value={'price': 2.10})),   # quote
            Mock(json_value=Mock(return_value=True)),              # preview
            BrowserTimeout('betslip confirmation timed out'),      # post-click verify
        ]
        page.evaluate.return_value = 'clicked'
        out = attempt_profile_click(page, card, allow_profile_empty_slip_click=True, leg=meta)
        self.assertIs(out['attempted'], True)
        self.assertIsNone(out['clicked'])
        self.assertIsNot(out['clicked'], False)
        self.assertEqual(out['skipped_reason'], 'click_unconfirmed')
        self.assertEqual(card[0]['profile_click_note'], PROFILE_CLICK_NOTES['click_unconfirmed'])
        self.assertIn('Klik prebehol', card[0]['profile_click_note'])
        self.assertNotIn('bez kliknutia', card[0]['profile_click_note'])
        # Click executed at most once (zero retries)
        page.evaluate.assert_called_once()

        # (b) P1-1 direct inspect_attempt returning added=None also yields clicked=None & truthful note
        card2, meta2 = fortuna_card()
        p2 = Mock(url=f_url)
        with patch('prefill.inspect_attempt', return_value=dict(added=None, message='Obsah tiketu nepotvrdený.')):
            out2 = attempt_profile_click(p2, card2, allow_profile_empty_slip_click=True, leg=meta2)
        self.assertEqual(out2, {'attempted': True, 'clicked': None, 'skipped_reason': 'click_unconfirmed'})
        self.assertIn('Klik prebehol', card2[0]['profile_click_note'])
        self.assertNotIn('bez kliknutia', card2[0]['profile_click_note'])

        # (c) P2-1: explicit verified=False on EITHER hud OR meta rejects click with skipped_reason='unverified'
        for hv, mv in ((True, False), (False, True), (None, None)):
            with self.subTest(hud_verified=hv, meta_verified=mv):
                c_unv, m_unv = fortuna_card(hud_verified=hv, meta_verified=mv)
                p_unv = Mock(url=f_url)
                p_unv.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
                with patch('prefill.inspect_attempt', side_effect=AssertionError('must never click unverified')):
                    out_unv = attempt_profile_click(p_unv, c_unv, allow_profile_empty_slip_click=True, leg=m_unv)
                self.assertEqual(out_unv, {'attempted': False, 'clicked': False, 'skipped_reason': 'unverified'})
                self.assertEqual(c_unv[0]['profile_click_note'], PROFILE_CLICK_NOTES['unverified'])
                p_unv.goto.assert_called_once()

        # (d) P2-1: strict allow_logged_in is True (truthy 'true'/1 NEVER enables logged-in mode!)
        for bad_flag in ('true', 1, [True]):
            with self.subTest(bad_allow_logged_in=bad_flag):
                p_sel = Mock()
                p_sel.wait_for_function.return_value.json_value.return_value = {'price': 1.90}
                select_once(p_sel, dict(price=2.10, verified=True), {'added': False}, [], allow_logged_in=bad_flag)
                self.assertNotIn('allow_logged_in', p_sel.wait_for_function.call_args.kwargs['arg'])

                p_ia = Mock(url=f_url)
                p_ia.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
                p_ia.locator.return_value.filter.return_value.wait_for.side_effect = BrowserTimeout('no cookie')
                with patch('prefill.select_once') as mock_s:
                    inspect_attempt(p_ia, dict(meta, pick=True), allow_logged_in=bad_flag)
                mock_s.assert_called_once()
                self.assertNotIn('allow_logged_in', mock_s.call_args.kwargs)

                # open_guest with truthy non-True flag calls select_once WITHOUT allow_logged_in=True
                tp_url = 'https://www.tipsport.sk/kurzy/zapas/alpha-beta/8424987'
                tp_leg = dict(
                    bookmaker='TipsportSK', fixture='8424987', market_id='111', selection_id='222',
                    type_id='WINNER_WHOLE_MATCH', selection_name='1', event_name='Alpha - Beta',
                    native_start=now + 3600, until=now + 60, pick=True,
                    deep_link=dict(event_url=tp_url),
                )
                p_og = Mock(url='https://www.tipsport.sk/')
                p_og.goto.return_value = Mock(status=200, request=SimpleNamespace(redirected_from=None))
                p_og.get_by_text.return_value.first.wait_for.side_effect = BrowserTimeout('no banner')
                chosen = Mock()
                with patch('prefill._poll_tipsport_suggestion', return_value=chosen), \
                     patch('prefill.select_once') as mock_og_sel:
                    open_guest(p_og, tp_leg, [], {}, allow_logged_in=bad_flag)
                mock_og_sel.assert_called_once()
                self.assertNotIn('allow_logged_in', mock_og_sel.call_args.kwargs)

    def test_monacobet_checked_pick_pair_card_hud_leg_and_card_route(self):
        import prefill as P

        now = time.time()
        mb_url = 'https://kurzy.monacobet.sk/kurzy'
        mb_sub = 'https://kurzy.monacobet.sk/kurzy/zapas/513778331'
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/nemecko/liga/hoffenheim-bayern?filter=all&tab=offer'
        f_sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'

        mb_leg = dict(
            bookmaker='MonacoBetSK', source='prematch', fixture='513778331',
            market_id='552:NULL', selection_id='1', type_id='552', outcome='home',
            price=2.10, event_name='Hoffenheim – Bayern München',
            market_name='1x2', selection_name='1',
            native_start=now + 3600, native_competition='1. nemecká liga',
            deep_link=dict(
                bookmaker='MonacoBetSK', native_event_id='513778331',
                native_market_id='552:NULL', native_selection_id='1',
                event_url=mb_url, capabilities=dict(prefill_betslip=False),
            ),
        )
        f_leg = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:abcd1234-ef56',
            market_id='ufo:mkt:abcd1234-ef56-mkt9', selection_id=f_sid, type_id='00-00',
            outcome='away', price=2.10, event_name='Hoffenheim - Bayern München',
            market_name='Zápas', selection_name='Bayern', selection_long='Výhra Bayern',
            native_start=now + 3600, native_competition='1. nemecká liga',
            deep_link=dict(
                bookmaker='FortunaSK', native_event_id='ufo:mtch:abcd1234-ef56',
                native_market_id='ufo:mkt:abcd1234-ef56-mkt9', native_selection_id=f_sid,
                event_url=f_url,
                betslip_url=f_url + '&productSelections=PREMATCH-' + f_sid.replace(':', '%3A'),
                capabilities=dict(prefill_betslip=True),
            ),
        )
        row = dict(
            key='mb-arb-1', state='active', live=False, actionable=True,
            identity_verified=True, identity_provisional=False, pending_recheck=False,
            settlement='verified', settlement_status='compatible', klass='confirmed',
            active_since=now - 5, identity_valid_until=now + 120, actionable_until=now + 60,
            event=dict(sport='soccer'),
            legs=[mb_leg, f_leg],
            revalidation=dict(
                status='confirmed', generation=3, force_fresh=True, guarantee_verified=True,
                quotes_fresh=True, episode_since=now - 5,
                legs=[
                    dict(bookmaker='MonacoBetSK', fixture_id='513778331', market_id='552:NULL',
                         selection_id='1', price=2.10, confirmed_at=now - 1, quote_updated_at=now - 1),
                    dict(bookmaker='FortunaSK', fixture_id='ufo:mtch:abcd1234-ef56',
                         market_id='ufo:mkt:abcd1234-ef56-mkt9', selection_id=f_sid,
                         price=2.10, confirmed_at=now - 1, quote_updated_at=now - 1),
                ],
            ),
            allocation=dict(
                valid=True, guarantee_safe=True, preliminary=False,
                legs=[dict(mb_leg, stake=50.0), dict(f_leg, stake=50.0)],
            ),
        )
        state = dict(running=True, now=now, eligibility=dict(ok=True), opportunities=[row],
                     execution=dict(stake=50, leg_limit=15, start='08:00', end='22:00'))
        req = dict(
            key='mb-arb-1', episode=now - 5, until=now + 60, index=0,
            legs=[[l.get(k) for k in P.FIELDS] for l in (mb_leg, f_leg)],
        )
        target, card = P.checked_pick(req, dict(ok=True, key='mb-arb-1', revalidation=row['revalidation'], state=state), with_card=True)
        self.assertEqual(target['bookmaker'], 'MonacoBetSK')
        self.assertIs(card[0]['allow_iframe'], True)
        self.assertEqual(card[0]['expected_frame_origins'], ['https://ibet-monaco.dualsoft.bet'])
        self.assertTrue(P.card_route(mb_url, card[0]))
        self.assertTrue(P.card_route(mb_sub, card[0]))
        self.assertFalse(P.card_route('https://kurzy.monacobet.sk/konto', card[0]))
        self.assertFalse(P.card_route('https://evil.example/kurzy', card[0]))

        # checked_pair supports MonacoBetSK + FortunaSK cleanly
        pair_req = dict(key='mb-arb-1', episode=now - 5, until=now + 60, legs=req['legs'])
        pair = P.checked_pair(pair_req, state)
        self.assertEqual([it['status'] for it in pair['legs']], ['supported', 'supported'])
        self.assertIs(pair['legs'][0]['card'][0]['allow_iframe'], True)

        # Reject mismatched type_id prefix in market_id or disallowed URL
        bad_mb = dict(mb_leg, market_id='610:total=2.5')
        bad_row = dict(row, legs=[bad_mb, f_leg],
                       allocation=dict(row['allocation'], legs=[dict(bad_mb, stake=50.0), dict(f_leg, stake=50.0)]))
        bad_state = dict(state, opportunities=[bad_row])
        bad_req = dict(req, legs=[[l.get(k) for k in P.FIELDS] for l in (bad_mb, f_leg)])
        with self.assertRaises(ValueError):
            P.checked_pick(bad_req, dict(ok=True, key='mb-arb-1', revalidation=row['revalidation'], state=bad_state))

    def test_monacobet_inspect_attempt_oopif_happy_and_fail_closed(self):
        import prefill as P
        import prefill_cdp

        now = time.time()
        mb_url = 'https://kurzy.monacobet.sk/kurzy'
        leg = dict(
            bookmaker='MonacoBetSK', source='prematch', fixture='513778331',
            market_id='552:NULL', selection_id='1', type_id='552', outcome='home',
            price=2.10, event_name='Hoffenheim – Bayern München',
            market_name='1x2', selection_name='1',
            native_start=now + 3600, native_competition='1. nemecká liga',
            until=now + 60, pick=True, verified=True,
            deep_link=dict(event_url=mb_url),
        )

        # (a) Happy path attaches via FrameBridge and routes select_once to iframe target frame
        iframe_frame = Mock()
        iframe_frame.is_detached.return_value = False
        target_obj = prefill_cdp.IframeTarget(
            frame=iframe_frame, frame_id='F1', origin='https://ibet-monaco.dualsoft.bet', is_oopif=True, depth=1,
        )
        fake_bridge = Mock()
        fake_bridge.ensure_world.return_value = (Mock(), 42, target_obj)
        fake_bridge.target_info.return_value = {'origin': 'https://ibet-monaco.dualsoft.bet', 'attached': True}

        page = Mock(url=mb_url)
        page.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        with patch('prefill.prefill_cdp.FrameBridge', return_value=fake_bridge), \
             patch('prefill.select_once') as mock_sel:
            res = P.inspect_attempt(page, leg, allow_logged_in=True, denied=[])
        mock_sel.assert_called_once()
        self.assertIs(mock_sel.call_args.kwargs['eval_target'], iframe_frame)
        self.assertIs(mock_sel.call_args.args[1]['allow_iframe'], True)
        self.assertEqual(res['iframe_target'], {'origin': 'https://ibet-monaco.dualsoft.bet', 'attached': True})
        fake_bridge.close.assert_called_once()

        # (b) Fail-closed reasons: iframe_not_found, iframe_ambiguous, iframe_origin_mismatch, iframe_detached
        for reason in ('iframe_not_found', 'iframe_ambiguous', 'iframe_origin_mismatch', 'iframe_detached'):
            with self.subTest(reason=reason):
                bad_bridge = Mock()
                bad_bridge.ensure_world.side_effect = prefill_cdp.IframeTargetError(reason)
                bad_bridge.target_info.return_value = {'origin': None, 'attached': False}
                p = Mock(url=mb_url)
                p.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
                with patch('prefill.prefill_cdp.FrameBridge', return_value=bad_bridge), \
                     patch('prefill._ensure_iframe_attached', side_effect=prefill_cdp.IframeTargetError(reason)), \
                     patch('prefill.select_once', side_effect=AssertionError('must never select on iframe error')):
                    out = P.inspect_attempt(p, leg, allow_logged_in=True, denied=[])
                self.assertIs(out['added'], False)
                self.assertEqual(out['skipped_reason'], reason)
                self.assertEqual(out['iframe_target'], {'origin': None, 'attached': False})
                bad_bridge.close.assert_called_once()

        # (c) Detach AFTER click -> truthful click_unconfirmed (added stays None, never retried)
        def click_then_detach(page_arg, tgt, res_arg, denied_arg, **kw):
            res_arg['added'] = None
            raise prefill_cdp.IframeTargetError('iframe_detached')

        p_det = Mock(url=mb_url)
        p_det.goto.return_value = Mock(ok=True, request=SimpleNamespace(redirected_from=None))
        with patch('prefill.prefill_cdp.FrameBridge', return_value=fake_bridge), \
             patch('prefill.select_once', side_effect=click_then_detach):
            out_det = P.inspect_attempt(p_det, leg, allow_logged_in=True, denied=[])
        self.assertIsNone(out_det['added'])
        self.assertEqual(out_det['skipped_reason'], 'click_unconfirmed')

    def test_parse_prefill_stake_input_and_endpoint_isolation(self):
        import json as _json
        from contextlib import nullcontext
        import prefill as P

        self.assertIs(P.parse_prefill_stake_input({'prefill_stake_input': True}), True)
        for bad in ({}, {'prefill_stake_input': False}, {'prefill_stake_input': None},
                    {'prefill_stake_input': 'true'}, {'prefill_stake_input': 1},
                    {'prefill_stake_input': [True]}, None):
            self.assertIs(P.parse_prefill_stake_input(bad), False, repr(bad))

        now = time.time()
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer'
        leg = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:a1-b1',
            market_id='ufo:mkt:a1-b1-m1', selection_id='ufo:opt:a1-b1-m1-s1',
            price=2.10, outcome='home', until=now + 60, pick=True, verified=True,
            stake=50.0, execution=dict(stake=50, leg_limit=12),
            deep_link=dict(event_url=f_url),
        )
        card = (
            dict(leg, mode='hud', routes=[f_url]),
            [dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='B', stake=50.0)],
            'http://127.0.0.1:18790/bt',
        )

        # (a) POST /attempt MUST ignore prefill_stake_input=True and never call fill_stake_once
        p_att = Mock(url=f_url)
        p_att.context.pages = []
        h_att = self._handler('/attempt', _json.dumps(dict(leg=leg, live=False, pick=True, prefill_stake_input=True)).encode())
        with patch('prefill.attempt_leg', return_value=leg), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', return_value=nullcontext(p_att)), \
             patch('prefill.inspect_attempt', return_value=dict(added=True, message='ok')), \
             patch('prefill.fill_stake_once', side_effect=AssertionError('/attempt must never fill stake')), \
             patch('prefill.install_card', return_value=lambda: False):
            h_att.do_POST()
        self.assertEqual(h_att.reply.call_args.args[0], 200)

        # (b) POST /prefill with prefill_stake_input=True calls fill_stake_once & attaches stake_prefill + HUD notice
        p_pre = Mock(url=f_url)
        p_pre.context.pages = []
        stake_ok = P._stake_prefill_dict(
            attempted=True, filled=True, planned_stake_eur=12, readback_stake_eur=12.0,
            observed_odds=2.10, payout_readback=25.20, payout_verified=True, slip_count=1, worst_net_cents=120,
        )
        h_pre = self._handler('/prefill', _json.dumps(dict(key='k', until=now + 60, prefill_stake_input=True)).encode())
        with patch('prefill.revalidate', return_value={}), \
             patch('prefill.checked_pick', return_value=(leg, card)), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.guest_page', return_value=nullcontext(p_pre)), \
             patch('prefill.watch_access', return_value=[]), \
             patch('prefill.open_pick', return_value=dict(added=True, message='ok')), \
             patch('prefill.fill_stake_once', return_value=stake_ok) as mock_fs, \
             patch('prefill.install_card', return_value=lambda: False):
            h_pre.do_POST()
        code, body = h_pre.reply.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(body['stake_prefill'], stake_ok)
        mock_fs.assert_called_once()
        self.assertEqual(card[0]['stake_prefill_status'], 'filled')
        self.assertIn('12 €', card[0]['stake_prefill_note'])
        self.assertIn('25.20 €', card[0]['stake_prefill_note'])

        # (c) POST /hud with prefill_stake_input=True calls fill_stake_once and exposes stake_prefill
        card2 = (dict(leg, mode='hud', routes=[f_url]), list(card[1]), card[2])
        p_hud = Mock(url=f_url)
        p_hud.context.pages = []
        h_hud = self._handler('/hud', _json.dumps(dict(
            key='k', until=now + 60, allow_profile_empty_slip_click=True, prefill_stake_input=True,
        )).encode())
        with patch('prefill.revalidate', return_value={}), \
             patch('prefill.checked_pick', return_value=(leg, card2)), \
             patch('prefill.sync_playwright', return_value=nullcontext()), \
             patch('prefill.private_page', return_value=nullcontext(p_hud)), \
             patch('prefill.watch_access', return_value=[]), \
             patch('prefill.attempt_profile_click', return_value={'attempted': True, 'clicked': True, 'skipped_reason': None}), \
             patch('prefill.fill_stake_once', return_value=stake_ok) as mock_fs2, \
             patch('prefill.install_card', return_value=lambda: False):
            h_hud.do_POST()
        code2, body2 = h_hud.reply.call_args.args
        self.assertEqual(code2, 200)
        self.assertEqual(body2['stake_prefill'], stake_ok)
        mock_fs2.assert_called_once()

    def test_response_message_warns_when_typed_stake_is_unverified(self):
        """Hlavná karta zobrazuje iba `message`: po zápise nesmie tvrdiť, že vklad je ručný."""
        import json as _json
        from contextlib import nullcontext
        import prefill as P

        now = time.time()
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer'
        leg = dict(bookmaker='FortunaSK', until=now + 60, price=2.10, deep_link=dict(event_url=f_url))
        clicked = {'attempted': True, 'clicked': True, 'skipped_reason': None}
        base = dict(attempted=True, filled=False, planned_stake_eur=12)
        typed = P._stake_prefill_dict(**base, typing_started=True, skipped_reason='aborted_multi_leg')
        untyped = P._stake_prefill_dict(**base, skipped_reason='aborted_multi_leg')
        filled = P._stake_prefill_dict(attempted=True, typing_started=True, filled=True, planned_stake_eur=12)

        def single(path, stake):
            page = Mock(url=f_url)
            page.context.pages = []
            handler = self._handler(path, _json.dumps(dict(key='k', until=now + 60, prefill_stake_input=True)).encode())
            with patch('prefill.revalidate', return_value={}), \
                 patch('prefill.checked_pick', return_value=(leg, (dict(leg), [], None))), \
                 patch('prefill.sync_playwright', return_value=nullcontext()), \
                 patch('prefill.guest_page', return_value=nullcontext(page)), \
                 patch('prefill.private_page', return_value=nullcontext(page)), \
                 patch('prefill.watch_access', return_value=[]), \
                 patch('prefill.open_pick', return_value=dict(added=True, message='Tiket: A')), \
                 patch('prefill.attempt_profile_click', return_value=clicked), \
                 patch('prefill.fill_stake_once', return_value=stake), \
                 patch('prefill.install_card', return_value=lambda: False):
                handler.do_POST()
            code, body = handler.reply.call_args.args
            self.assertEqual(code, 200)
            return body['message']

        def pair(*stakes):
            legs = [dict(bookmaker=book, status='launched', message=book, profile_click=clicked, stake_prefill=stake)
                    for book, stake in zip(('FortunaSK', 'NikeSK'), stakes)]
            handler = self._handler('/hud-pair', _json.dumps(dict(key='k', until=now + 60)).encode())
            with patch('prefill.inspector_get', return_value={}), \
                 patch('prefill.checked_pair', return_value={'legs': []}), \
                 patch('prefill.open_cards', return_value=(legs, [])):
                handler.do_POST()
            return handler.reply.call_args.args[1]['message']

        def own_window(stake):
            page = Mock(url=f_url)
            with patch('prefill.sync_playwright', return_value=nullcontext()), \
                 patch('prefill.private_page', return_value=nullcontext(page)), \
                 patch('prefill.watch_access', return_value=[]), \
                 patch('prefill.attempt_profile_click', return_value=clicked), \
                 patch('prefill.fill_stake_once', return_value=stake), \
                 patch('prefill.install_card', return_value=lambda: False), \
                 patch('prefill._watch'):
                results, threads = P.open_cards([dict(leg=leg, card=(dict(leg), [], None), prefill_stake_input=True)])
                for thread in threads:
                    thread.join(5)
            return results[0]['message']

        routes = {'/prefill': lambda st: single('/prefill', st), '/hud': lambda st: single('/hud', st),
                  'window': own_window, 'pair': lambda st: pair(st, untyped), 'pair+filled': lambda st: pair(filled, st)}
        for name, run in routes.items():
            with self.subTest(route=name):
                message = run(typed)
                for text in ('Suma môže byť v poli', 'skontroluj vklad ručne', 'nepodávaj'):
                    self.assertIn(text, message)
                self.assertNotIn('sú ručné', message)
                self.assertNotIn('Podanie je ručné', message)
                for stake in (untyped, filled):
                    self.assertNotIn('Suma môže byť v poli', run(stake))
        self.assertIn('Neoverený vklad (NikeSK)', pair(filled, typed))
        self.assertIn('Podanie aj vklad sú ručné', single('/hud', untyped))

    def test_guest_prefill_never_types_stake_after_late_access_denial(self):
        """Odmietnutie prístupu, ktoré príde až počas kontroly tiketu, musí zastaviť zápis vkladu (S5A C084)."""
        import json as _json
        from contextlib import nullcontext

        now = time.time()
        f_url = 'https://www.ifortuna.sk/stavkovanie/futbal/a-b?filter=all&tab=offer'
        leg = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:a1-b1',
            market_id='ufo:mkt:a1-b1-m1', selection_id='ufo:opt:a1-b1-m1-s1',
            price=2.10, outcome='home', until=now + 60, native_start=now + 3600, pick=True, verified=True,
            stake=50.0, execution=dict(stake=50, leg_limit=12), deep_link=dict(event_url=f_url),
        )
        others = [dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='B', stake=50.0)]
        inspected = dict(
            slip_count=1, slip_state='match', observed_odds=2.10, stake_input_found=True,
            stake_input_editable=True, stake_input_unsafe=False, stake_value='12', payout_value='25,20 €',
        )

        for deny_at in ('inspect', 'last_dom_check', None):
            with self.subTest(deny_at=deny_at):
                page = Mock(url=f_url)
                page.context.pages = []

                def deny(step):
                    if step == deny_at:
                        observe = page.on.call_args.args[1]
                        response = Mock(status=403, headers={}, url='https://api.ifortuna.sk/slip')
                        response.request.resource_type = 'fetch'
                        observe(response)

                def inspect(*_args):
                    deny('inspect')
                    return dict(inspected)

                def safe_element(*_args):
                    deny('last_dom_check')
                    return True

                page.evaluate.side_effect = inspect
                field = page.locator.return_value
                field.count.return_value = 1
                field.evaluate.side_effect = safe_element
                handler = self._handler(
                    '/prefill', _json.dumps(dict(key='k', until=now + 60, prefill_stake_input=True)).encode())
                card = (dict(leg, mode='hud', routes=[f_url]), others, 'http://127.0.0.1:18790/bt')
                with patch('prefill.revalidate', return_value={}), \
                     patch('prefill.checked_pick', return_value=(leg, card)), \
                     patch('prefill.sync_playwright', return_value=nullcontext()), \
                     patch('prefill.guest_page', return_value=nullcontext(page)), \
                     patch('prefill.open_pick', return_value=dict(added=True, message='ok')), \
                     patch('prefill.install_card', return_value=lambda: False):
                    handler.do_POST()
                stake = handler.reply.call_args.args[1]['stake_prefill']
                if deny_at is None:
                    field.fill.assert_called_once_with('12', timeout=3000)
                    self.assertIs(stake['filled'], True)
                else:
                    field.fill.assert_not_called()
                    self.assertIs(stake['filled'], False)
                    self.assertEqual(stake['skipped_reason'], 'access_denied')

    def test_access_denial_during_fill_asks_for_manual_check(self):
        """Odmietnutie počas čakania vo fill() už zápis nezastaví: nesmie sa hlásiť ako nezadaný vklad."""
        import prefill as P

        now = time.time()
        target = dict(bookmaker='FortunaSK', price=2.10, stake=50.0, until=now + 60, native_start=now + 3600,
                      verified=True, execution=dict(stake=50, leg_limit=12))
        others = [dict(bookmaker='NikeSK', price=2.10, stake=50.0)]
        denied, page = [], Mock()
        page.evaluate.return_value = dict(
            slip_count=1, slip_state='match', observed_odds=2.10, stake_input_found=True,
            stake_input_editable=True, stake_input_unsafe=False, stake_value='12', payout_value='25,20')
        field = page.locator.return_value
        field.count.return_value = 1
        field.evaluate.return_value = True
        for error in (None, P.BrowserTimeout('fill'), P.Error('odpojené')):
            with self.subTest(error=error):
                def fill(*_args, **_kw):
                    denied.append('403')
                    if error is not None:
                        raise error                      # suma už v poli môže byť, zápis len nestihol potvrdenie

                denied.clear()
                field.fill.reset_mock()
                field.fill.side_effect = fill
                out = P.fill_stake_once(page, target, {'added': True}, denied, others=others, prefill_stake_input=True)
                field.fill.assert_called_once_with('12', timeout=3000)   # tiket sa mohol zmeniť, druhý zápis nesmie prísť
                self.assertIs(out['filled'], False)
                note, status = P._format_stake_prefill_notice(out)
                self.assertEqual(status, 'aborted')
                self.assertIn('skontroluj sumu ručne', note)
                self.assertIn('nepodávaj', note)
                self.assertNotIn('nebol zadaný', note)

    def test_stake_prefill_notice_before_and_after_typing(self):
        import prefill as P

        now = time.time()
        target = dict(bookmaker='FortunaSK', price=2.10, stake=50.0, until=now + 60,
                      native_start=now + 3600, verified=True)
        others = [dict(bookmaker='NikeSK', price=2.10, stake=50.0)]
        good = dict(slip_count=1, slip_state='match', observed_odds=2.10, stake_input_found=True,
                    stake_input_editable=True, stake_input_unsafe=False, stake_value='12', payout_value='25,20')

        def run_case(*inspections, new_limits=None):
            page = Mock()
            page.evaluate.side_effect = inspections
            field = page.locator.return_value
            field.count.return_value = 1
            field.evaluate.return_value = True
            policy = dict(stake=50, leg_limit=12)
            if new_limits:
                field.fill.side_effect = lambda *_args, **_kw: policy.update(new_limits)
            result = P.fill_stake_once(page, target, {'added': True}, [], others=others,
                                       policy=policy, prefill_stake_input=True)
            hud = {}
            P._apply_stake_notice(hud, result)
            self.assertIs(result['filled'], False)
            return field, result, hud

        changes = (
            ('aborted_multi_leg', dict(good, slip_count=2), 'Po zadaní vkladu sa tiket zmenil'),
            ('aborted_multi_leg', dict(good, slip_state='unknown'), 'Po zadaní vkladu sa tiket zmenil'),
            ('aborted_odds_drift', dict(good, observed_odds=1.85), 'Po zadaní vkladu sa kurz zmenil'),
        )
        for reason, changed, _ in changes:
            with self.subTest(before=reason, slip=changed['slip_state']):
                field, result, hud = run_case(changed)
                field.fill.assert_not_called()
                self.assertEqual(result['skipped_reason'], reason)
                self.assertEqual(hud['stake_prefill_status'], 'aborted')
                self.assertIn('vklad nebol zadaný', hud['stake_prefill_note'])
                self.assertFalse(result.get('typing_started'))

        limits = {'exceeds_leg_cap': {'leg_limit': 10}, 'exceeds_total_cap': {'stake': 20}}
        after_cases = (*changes,
                       ('invalid_price', dict(good, observed_odds=None), 'kurz'),
                       ('exceeds_leg_cap', good, 'limit na nohu'),
                       ('exceeds_total_cap', good, 'celkový limit'))
        for reason, changed, cause in after_cases:
            with self.subTest(after=reason, slip=changed['slip_state']):
                field, result, hud = run_case(good, changed, new_limits=limits.get(reason))
                field.fill.assert_called_once_with('12', timeout=3000)
                self.assertEqual(result['skipped_reason'], reason)
                note = hud['stake_prefill_note']
                self.assertIn(cause, note)
                self.assertIn('Suma môže byť v poli', note)
                self.assertIn('skontroluj vklad ručne', note)
                self.assertIn('nepodávaj', note)
                self.assertNotIn('nebol zadaný', note)
                self.assertNotIn('preskočené', note)
                self.assertEqual(hud['stake_prefill_status'], 'aborted')
                self.assertIs(result['typing_started'], True)

        # Both checks use the same validated plan. Exercise the fallback for these codes directly.
        for reason in ('invalid_stake', 'invalid_counterpart'):
            with self.subTest(reason=reason):
                note, status = P._format_stake_prefill_notice(dict(typing_started=True, skipped_reason=reason))
                self.assertEqual(status, 'aborted')
                self.assertIn('Suma môže byť v poli', note)
                self.assertIn('nepodávaj', note)

    def test_fill_stake_once_positive_and_all_negative_safety_guards(self):
        import prefill as P

        now = time.time()
        base_target = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:a1-b1',
            market_id='ufo:mkt:a1-b1-m1', selection_id='ufo:opt:a1-b1-m1-s1',
            price=2.10, stake=50.0, until=now + 60, native_start=now + 3600,
            verified=True, manual_review=False,
            execution=dict(stake=50, leg_limit=12, start='08:00', end='22:00'),
        )
        others = [dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='B', stake=50.0)]

        def make_page(pre_insp, post_insp=None, *, loc_count=1, safe_el=True):
            p = Mock()
            p.evaluate.side_effect = [pre_insp] if post_insp is None else [pre_insp, post_insp]
            loc = Mock()
            loc.count.return_value = loc_count
            loc.evaluate.return_value = safe_el
            p.locator.return_value = loc
            return p, loc

        good_pre = dict(
            slip_count=1, slip_state='match', observed_odds=2.10,
            stake_input_found=True, stake_input_editable=True, stake_input_unsafe=False,
            stake_value='10', payout_value='21.00',
        )
        good_post = dict(good_pre, stake_value='12', payout_value='25,20 €')

        # 1. Positive path: R16 leg_limit=12 caps 50€ allocation to 12€, fills once, verifies readback + payout
        p_ok, loc_ok = make_page(good_pre, good_post)
        res_ok = P.fill_stake_once(p_ok, base_target, {'added': True}, [], others=others, prefill_stake_input=True)
        self.assertIs(res_ok['attempted'], True)
        self.assertIs(res_ok['filled'], True)
        self.assertEqual(res_ok['planned_stake_eur'], 12)
        self.assertEqual(res_ok['readback_stake_eur'], 12.0)
        self.assertEqual(res_ok['payout_readback'], 25.20)
        self.assertIs(res_ok['payout_verified'], True)
        self.assertEqual(res_ok['slip_count'], 1)
        self.assertGreater(res_ok['worst_net_cents'], 0)
        self.assertIsNone(res_ok['skipped_reason'])
        loc_ok.fill.assert_called_once_with('12', timeout=3000)

        # 2. Negative pre-fill guards: ALL must never call loc.fill
        neg_cases = [
            ('disabled', base_target, {'added': True}, others, False, good_pre, True, 'disabled'),
            ('manual_review', dict(base_target, manual_review=True), {'added': True}, others, True, good_pre, True, 'manual_review'),
            ('unverified', dict(base_target, verified=False), {'added': True}, others, True, good_pre, True, 'unverified'),
            ('not_added', base_target, {'added': False}, others, True, good_pre, True, 'not_added'),
            ('expired', dict(base_target, until=now - 5), {'added': True}, others, True, good_pre, True, 'expired'),
            ('pair_blocked', dict(base_target, bookmaker='Stake', execution=dict(stake=50, leg_limit=12, double_no_storno_action='block')),
             {'added': True}, [dict(others[0], bookmaker='Synottip')], True, good_pre, True, 'pair_blocked'),
            ('multi_leg', base_target, {'added': True}, others, True, dict(good_pre, slip_count=2, slip_state='unknown'), True, 'aborted_multi_leg'),
            ('odds_drift_unprofitable', base_target, {'added': True}, others, True, dict(good_pre, observed_odds=1.80), True, 'aborted_odds_drift'),
            ('input_readonly', base_target, {'added': True}, others, True, dict(good_pre, stake_input_editable=False), True, 'input_not_editable'),
            ('input_unsafe_trap', base_target, {'added': True}, others, True, dict(good_pre, stake_input_unsafe=True), True, 'input_not_editable'),
            ('locator_unsafe_submit', base_target, {'added': True}, others, True, good_pre, False, 'input_not_editable'),
        ]
        for label, tgt, add_res, oth, optin, pre, safe_el, exp_reason in neg_cases:
            with self.subTest(case=label):
                p_neg, loc_neg = make_page(pre, safe_el=safe_el)
                out = P.fill_stake_once(p_neg, tgt, add_res, [], others=oth, prefill_stake_input=optin)
                self.assertIs(out['filled'], False)
                self.assertEqual(out['skipped_reason'], exp_reason)
                loc_neg.fill.assert_not_called()

        # 3. Post-type readback mismatch (bookmaker caps 12€ -> 5€)
        p_cap, _ = make_page(good_pre, dict(good_post, stake_value='5', payout_value='10.50'))
        out_cap = P.fill_stake_once(p_cap, base_target, {'added': True}, [], others=others, prefill_stake_input=True)
        self.assertIs(out_cap['filled'], False)
        self.assertEqual(out_cap['skipped_reason'], 'readback_mismatch')
        self.assertEqual(out_cap['readback_stake_eur'], 5.0)

        # 4. Post-type payout mismatch
        p_pay, _ = make_page(good_pre, dict(good_post, payout_value='99.00'))
        out_pay = P.fill_stake_once(p_pay, base_target, {'added': True}, [], others=others, prefill_stake_input=True)
        self.assertIs(out_pay['filled'], False)
        self.assertEqual(out_pay['skipped_reason'], 'payout_mismatch')

        # 5. Post-type live odds drift during settle
        p_dr, _ = make_page(good_pre, dict(good_post, observed_odds=1.85))
        out_dr = P.fill_stake_once(p_dr, base_target, {'added': True}, [], others=others, prefill_stake_input=True)
        self.assertIs(out_dr['filled'], False)
        self.assertEqual(out_dr['skipped_reason'], 'aborted_odds_drift')

    def test_install_card_iframe_cross_frame_hud_sync_and_detach_fallback(self):
        import prefill as P
        import prefill_cdp

        now = time.time()
        mb_url = 'https://kurzy.monacobet.sk/kurzy'
        leg = P.hud_leg(dict(
            bookmaker='MonacoBetSK', fixture='513778331', market_id='552:NULL',
            selection_id='1', type_id='552', price=2.10, stake=12.0, until=now + 60,
            event_name='Hoffenheim – Bayern München', market_name='1x2', selection_name='1',
            deep_link=dict(event_url=mb_url),
        ))
        card = (leg, [], None)
        page = Mock(url=mb_url)
        top_cdp = Mock()

        def fake_send(method, params=None):
            if method == 'Page.getFrameTree':
                return {'frameTree': {'frame': {'id': 'TOP'}}}
            if method == 'Page.createIsolatedWorld':
                return {'executionContextId': 7}
            if method == 'Runtime.evaluate':
                return {'result': {'objectId': 'hud-fn-1'}}
            if method == 'Runtime.callFunctionOn':
                return {'result': {'value': 'watch'}}
            return {}

        top_cdp.send.side_effect = fake_send
        page.context.new_cdp_session.return_value = top_cdp

        fake_bridge = Mock()
        fake_bridge.evaluate.side_effect = [
            {'state': 'match', 'price': 2.10},
            {'state': 'match', 'price': 1.92},
            prefill_cdp.IframeTargetError('iframe_detached'),
            {'state': 'unknown'},
        ]
        with patch('prefill.prefill_cdp.FrameBridge', return_value=fake_bridge):
            tick = P.install_card(page, card)
            self.assertTrue(tick())
            self.assertTrue(tick())
            # Closing returns False and closes the bridge
            top_cdp.send.side_effect = lambda m, p=None: {'result': {'value': 'closed'}}
            self.assertFalse(tick())

        call_args = [
            c.args[1]['arguments'][0]['value']
            for c in top_cdp.send.call_args_list
            if c.args[0] == 'Runtime.callFunctionOn'
        ]
        self.assertEqual(call_args[0], {'state': 'match', 'price': 1.92})
        self.assertEqual(call_args[1], {'state': 'unknown'})
        fake_bridge.close.assert_called_once()
        top_cdp.detach.assert_called_once()

        # Setup failure (exceptionDetails in Runtime.evaluate) MUST clean up BOTH bridge and top_cdp!
        top_cdp2 = Mock()
        def fail_eval(method, params=None):
            if method == 'Page.getFrameTree':
                return {'frameTree': {'frame': {'id': 'TOP'}}}
            if method == 'Page.createIsolatedWorld':
                return {'executionContextId': 8}
            if method == 'Runtime.evaluate':
                return {'exceptionDetails': {'text': 'boom'}}
            return {}
        top_cdp2.send.side_effect = fail_eval
        page2 = Mock(url=mb_url)
        page2.context.new_cdp_session.return_value = top_cdp2
        fake_bridge2 = Mock()
        fake_bridge2.evaluate.return_value = {'state': 'match', 'price': 2.10}
        with patch('prefill.prefill_cdp.FrameBridge', return_value=fake_bridge2):
            with self.assertRaises(ValueError):
                P.install_card(page2, card)
        fake_bridge2.close.assert_called_once()
        top_cdp2.detach.assert_called_once()

    def test_verifier_regressions_3way_fail_closed_and_submit_trap_locator_guard(self):
        import prefill as P
        import prefill_selectors

        now = time.time()
        target = dict(
            bookmaker='FortunaSK', source='prematch', fixture='ufo:mtch:a1-b1',
            market_id='ufo:mkt:a1-b1-m1', selection_id='ufo:opt:a1-b1-m1-s1',
            price=3.10, stake=30.0, until=now + 60, native_start=now + 3600,
            verified=True, manual_review=False,
            execution=dict(stake=50, leg_limit=15, start='08:00', end='22:00'),
        )
        three_way_others = [
            dict(bookmaker='NikeSK', price=3.20, market_name='Zápas', selection_name='X', stake=30.0),
            dict(bookmaker='Tipos', price=3.30, market_name='Zápas', selection_name='2', stake=30.0),
        ]
        # 3+ leg opportunity MUST fail closed (never fall through to single-leg fallback)
        plan3 = P._resolve_r16_stake_plan(target, three_way_others, target['execution'], None)
        self.assertIs(plan3['ok'], False)
        self.assertEqual(plan3['reason'], 'stake_unavailable')
        p3 = Mock()
        res3 = P.fill_stake_once(p3, target, {'added': True}, [], others=three_way_others, prefill_stake_input=True)
        self.assertIs(res3['filled'], False)
        self.assertEqual(res3['skipped_reason'], 'stake_unavailable')
        p3.locator.return_value.fill.assert_not_called()

        # Defense-in-depth: fill_stake_once passes all bookmaker submit trap selectors into loc.evaluate
        two_way_other = [dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='2', stake=50.0)]
        good_pre = dict(
            slip_count=1, slip_state='match', observed_odds=2.10,
            stake_input_found=True, stake_input_editable=True, stake_input_unsafe=False,
            stake_value='10', payout_value='21.00',
        )
        p_tr = Mock()
        p_tr.evaluate.return_value = good_pre
        loc_tr = Mock()
        loc_tr.count.return_value = 1
        loc_tr.evaluate.return_value = False
        p_tr.locator.return_value = loc_tr
        res_tr = P.fill_stake_once(
            p_tr, dict(target, price=2.10), {'added': True}, [], others=two_way_other, prefill_stake_input=True,
        )
        self.assertIs(res_tr['filled'], False)
        self.assertEqual(res_tr['skipped_reason'], 'input_not_editable')
        loc_tr.fill.assert_not_called()
        passed_traps = loc_tr.evaluate.call_args.args[1]
        for sel in prefill_selectors.submit_trap_selectors():
            self.assertIn(sel, passed_traps)


if __name__ == '__main__':
    unittest.main()
