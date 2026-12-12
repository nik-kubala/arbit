import time
import unittest
from copy import deepcopy
from unittest.mock import Mock, patch
from prefill import checked_pick, open_pick, guest_target


class PrefillTest(unittest.TestCase):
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

    def test_import_must_land_on_event_before_expiry(self):
        event = 'https://www.nike.sk/tipovanie/zapas/11'
        leg = dict(bookmaker='NikeSK', until=100,
                   deep_link=dict(event_url=event, betslip_url=event+'?betId=12&selectionCode=49'))
        page = Mock()
        page.goto.return_value.status = 200
        for page.url, arrival in [(event, 100), (event + '1', 99)]:
            with patch('prefill.time.time', side_effect=[98, arrival]), self.assertRaises(ValueError):
                open_pick(page, leg)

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
