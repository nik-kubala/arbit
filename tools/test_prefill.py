import time
import unittest
from copy import deepcopy
from http.client import HTTPMessage
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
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
            self.assertEqual(Handler.allowed(SimpleNamespace(path='/prefill', headers=headers)), allowed)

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

    def test_archive_uses_exact_snapshot_not_new_episode_or_client_url(self):
        from prefill import attempt_leg
        saved = dict(bookmaker='NikeSK', source='prematch', fixture='11', market_id='12',
                     selection_id='49', price=2.1, outcome='home', native_start=time.time()+3600,
                     event_name='A – B', selection_name='A', market_name='Zápas', type_id='361')
        ep = dict(id=7, last_seen=31, latest=dict(legs=[saved]), live=False)
        req = dict(leg=dict(bookmaker='NikeSK', outcome='home', price=2.1, event_url='https://invalid/'),
                   archive=dict(id=7, last=31, index=0), live=False, pick=True)
        current = dict(saved, price=1.85, event_url='https://www.nike.sk/tipovanie/zapas/11')
        with patch('prefill.inspector_get', side_effect=[ep, current]):
            leg = attempt_leg(req)
            self.assertEqual(leg['price'], 1.85)
            self.assertTrue(leg['pick'])
            self.assertEqual(leg['deep_link']['event_url'], current['event_url'])
        for change in (dict(selection_name='B'), dict(native_start=0), dict(price=None)):
            with patch('prefill.inspector_get', side_effect=[ep, dict(current, **change)]):
                target = attempt_leg(req)
                self.assertFalse(target['pick'])
                self.assertEqual(target['deep_link']['event_url'], current['event_url'])
        with patch('prefill.inspector_get', return_value=dict(ep, last_seen=32)):
            self.assertFalse(attempt_leg(req)['pick'])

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

    def test_local_proxy_must_be_explicit_loopback(self):
        import tempfile
        from pathlib import Path
        from prefill import proxy_args
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'proxy.json'
            self.assertEqual(proxy_args(path, 'Stake'), [])
            path.write_text('{"Stake": 8909}')
            path.chmod(0o600)
            self.assertIn('--proxy-server=http://127.0.0.1:8909', proxy_args(path, 'Stake'))
            for bad in ('{"Stake": true}', '{"stake": 9000}', '{"Stake": 0}'):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    proxy_args(path, 'Stake')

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


if __name__ == '__main__':
    unittest.main()
