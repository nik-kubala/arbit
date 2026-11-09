"""Offline regresie pilotu. Reálna DOM vzorka; vek PS je simulovaný."""
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from . import bet365_chrome as bc
from .models import Event, Quote
from .providers import extension as ext

FIXTURE = json.loads((Path(__file__).parent/'fixtures/bet365-dom-football.json').read_text())
NOW = FIXTURE['data']['markets'][0]['observed_at'] + 10


def event(ps_age=200):
    d=FIXTURE['data']
    e=Event('b365:'+d['event_id'],'soccer','Georgia',d['home'],d['away'],datetime(2026,11,9,16,tzinfo=timezone.utc))
    for row in d['markets']:
        for side in row['outcomes']:
            e.add_quote(row['key'],side,Quote('Bet365',9,link=FIXTURE['url'],updated=NOW-ps_age,
                        ref=d['event_id'],slip='old-ticket'))
    return e


def cap(data=None):
    return dict(url=FIXTURE['url'],ts=NOW-5,data=deepcopy(data or FIXTURE['data']))


def apply(e,c=None,now=NOW):
    with patch.object(ext,'_load',return_value=[c or cap()]):bc.apply([e],now=now)
    return e


class Bet365ChromeTests(unittest.TestCase):
    def test_real_sample_and_exact_route(self):
        d=bc.validate(FIXTURE['data'],FIXTURE['url'],NOW)
        self.assertEqual(d['markets'][0]['outcomes'],{'home':1.45,'draw':4.2,'away':5.75})
        self.assertEqual(d['markets'][1]['outcomes'],{'over':1.7,'under':2.1})
        self.assertEqual(bc.route_id(FIXTURE['url']),'204071639')

    def test_stale_ps_replaced_whole_market_even_by_lower_price_and_ticket_removed(self):
        e=apply(event())
        self.assertEqual({side:qs[0].price for side,qs in e.markets['h2h'].items()},
                         {'home':1.45,'draw':4.2,'away':5.75})
        self.assertTrue(all(q.origin=='chrome' and q.slip is None for outs in e.markets.values() for qs in outs.values() for q in qs))

    def test_fresh_ps_has_priority(self):
        e=apply(event(30))
        self.assertEqual(e.markets['h2h']['home'][0].price,9)

    def test_old_duplicate_does_not_make_fresh_ps_stale(self):
        e=event(30)
        e.add_quote('h2h','home',Quote('Bet365',10,updated=NOW-1000))
        apply(e)
        self.assertEqual(e.markets['h2h']['away'][0].price,9)

    def test_older_or_expired_dom_is_not_used(self):
        for delta in (121,1000):
            e=apply(event(),now=NOW+delta)
            self.assertEqual(e.markets['h2h']['home'][0].price,9)
        c=cap()
        for row in c['data']['markets']:row['observed_at']=NOW-250
        self.assertEqual(apply(event(),c).markets['h2h']['home'][0].price,9)

    def test_wrong_id_name_date_sport_live_are_rejected(self):
        for mutate in ('id','name','date','sport','live'):
            e=event();c=cap()
            if mutate=='id':c['data']['event_id']='999'
            if mutate=='name':c['data']['home']='Completely Different Club'
            if mutate=='date':c['data']['date_label']='10 nov 17:00'
            if mutate=='sport':e.sport='icehockey'
            if mutate=='live':e.live=True
            self.assertEqual(apply(e,c).markets['h2h']['home'][0].price,9,mutate)

    def test_bad_price_incomplete_market_quarter_line_and_future_stamp(self):
        for value in (float('inf'),float('nan'),0,1,'2.5',True):
            c=cap();c['data']['markets'][0]['outcomes']['home']=value
            self.assertEqual(apply(event(),c).markets['h2h']['home'][0].price,9)
        for change in ('incomplete','future','quarter','duplicate'):
            c=cap()
            if change=='incomplete':del c['data']['markets'][0]['outcomes']['draw']
            if change=='future':c['data']['markets'][0]['observed_at']=NOW+3600
            if change=='quarter':c['data']['markets'][0]['key']='totals_2.25'
            if change=='duplicate':c['data']['markets'].append(deepcopy(c['data']['markets'][0]))
            self.assertEqual(apply(event(),c).markets['h2h']['home'][0].price,9,change)

    def test_different_domain_and_live_route_rejected(self):
        for u in (FIXTURE['url'].replace('365365104.com','365365104.com.evil.test'),
                  FIXTURE['url'].replace('/AC/','/IP/'),FIXTURE['url'].replace('https:','http:')):
            self.assertIsNone(bc.validate(FIXTURE['data'],u,NOW))

    def test_other_books_and_input_cache_unchanged(self):
        source=event();e=deepcopy(source)
        e.add_quote('h2h','home',Quote('Other',2,updated=NOW))
        apply(e)
        self.assertEqual(source.markets['h2h']['home'][0].price,9)
        self.assertEqual(e.markets['h2h']['home'][0].bookmaker,'Other')
        self.assertEqual(len([q for q in e.markets['h2h']['home'] if q.bookmaker=='Bet365']),1)

    def test_ingest_whitelist_and_monotonic_time(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(ext,'ROOT',Path(tmp)),patch.object(ext.time,'time',return_value=NOW):
            c=cap();c['data']['unwanted_secret']='must-not-save'
            item=dict(url=c['url'],data=c['data'],captured_at=c['ts'])
            self.assertTrue(ext.save_capture(item))
            stored=json.loads(next((Path(tmp)/'bet365').glob('*.json')).read_text())
            self.assertNotIn('unwanted_secret',stored['data'])
            self.assertFalse(ext.save_capture(dict(item,captured_at=NOW-20)))

    def test_empty_new_snapshot_removes_old_chrome_overlay(self):
        c=cap();c['data']['markets']=[]
        self.assertEqual(apply(event(),c).markets['h2h']['home'][0].price,9)

    def test_does_not_introduce_unknown_market_or_other_book(self):
        e=event();del e.markets['totals_2.5']
        apply(e)
        self.assertNotIn('totals_2.5',e.markets)
        self.assertEqual({q.bookmaker for qs in e.markets['h2h'].values() for q in qs},{'Bet365'})

    def test_gzip_http_ingest_through_disk_to_overlay(self):
        import gzip
        from . import web
        env={'WEB_PASSWORD_HASH':'test-only','WEB_SECRET':'test-only','INGEST_TOKEN':'test-only'}
        with tempfile.TemporaryDirectory() as tmp,patch.object(ext,'ROOT',Path(tmp)), \
                patch.object(ext.time,'time',return_value=NOW),patch.object(web.envfile,'read',return_value=env):
            client=web.create_app().test_client()
            item=dict(url=FIXTURE['url'].replace('/#','/?ignored=test-only#'),data=FIXTURE['data'],
                      captured_at=NOW-5,body={'never-store':'test-only'})
            payload=gzip.compress(json.dumps({'items':[item]}).encode())
            self.assertEqual(client.post('/api/ingest',data=payload).status_code,403)
            res=client.post('/api/ingest',data=payload,headers={'X-Ingest-Token':'test-only','X-Gzip':'1'})
            self.assertEqual(res.json,{'ok':True,'saved':1})
            stored=json.loads(next((Path(tmp)/'bet365').glob('*.json')).read_text())
            self.assertIsNone(stored['body']);self.assertNotIn('ignored',stored['url'])
            e=event();bc.apply([e],now=NOW)
            self.assertEqual(e.markets['h2h']['home'][0].price,1.45)

    def test_settings_boolean_defaults_can_be_saved_as_numbers(self):
        from . import web,config
        env={'WEB_PASSWORD_HASH':'test-only','WEB_SECRET':'test-only'}
        with patch.object(web.envfile,'read',return_value=env),patch.object(web.envfile,'write') as write, \
                patch.object(web,'service_state',return_value='active'), \
                patch.object(config,'BET365_CHROME_HYBRID',False):
            client=web.create_app().test_client()
            with client.session_transaction() as session:session['ok']=True
            settings={s['key']:s['value'] for s in client.get('/api/settings').json['settings']}
            self.assertEqual(settings['BET365_CHROME_HYBRID'],'0')
            result=client.post('/api/settings',json={'settings':settings,'restart':False},headers={'X-Panel':'1'})
            self.assertEqual(result.status_code,200,result.json)
            self.assertEqual(write.call_args.args[0]['BET365_CHROME_HYBRID'],'0')


if __name__=='__main__':unittest.main()
