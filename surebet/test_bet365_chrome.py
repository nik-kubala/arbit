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
        from . import config
        with patch.object(config,'BET365_CHROME_MAX_AGE_SEC',120):
            for delta in (121,1000):
                e=apply(event(),now=NOW+delta)
                self.assertEqual(e.markets['h2h']['home'][0].price,9)
            c=cap()
            for row in c['data']['markets']:row['observed_at']=NOW-250
            self.assertEqual(apply(event(),c).markets['h2h']['home'][0].price,9)

    def test_chrome_price_valid_for_configured_age(self):
        # 11. 11. 2026: predvolene 300 s (kolo automatu ~5 min); staršie sa nepoužije.
        self.assertEqual(apply(event(1000),now=NOW+250).markets['h2h']['home'][0].price,1.45)
        self.assertEqual(apply(event(1000),now=NOW+301).markets['h2h']['home'][0].price,9)

    def test_wrong_id_name_date_sport_live_are_rejected(self):
        for mutate in ('id','name','date','sport','live'):
            e=event();c=cap()
            if mutate=='id':c['data']['event_id']='999'
            if mutate=='name':c['data']['home']='Completely Different Club';c['data']['away']='Another Other Club'
            if mutate=='date':c['data']['date_label']='10 nov 17:00'
            if mutate=='sport':e.sport='icehockey'
            if mutate=='live':e.live=True
            self.assertEqual(apply(e,c).markets['h2h']['home'][0].price,9,mutate)
        # 10. 11.: jedno meno preložené (Maledivy/Maldives), ID + dátum + druhá strana sedia -> prijať
        e=event();c=cap();c['data']['home']='Completely Different Club'
        self.assertNotEqual(apply(e,c).markets['h2h']['home'][0].price,9)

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
        from . import config
        e=event();del e.markets['totals_2.5']
        with patch.object(config,'BET365_CHROME_EXTRA_MARKETS',False):
            apply(e)
        self.assertNotIn('totals_2.5',e.markets)
        self.assertEqual({q.bookmaker for qs in e.markets['h2h'].values() for q in qs},{'Bet365'})

    def test_extra_market_added_when_event_matched_by_pulsescore_id(self):
        # 11. 11. 2026: zápas nájdený podľa ID z PulseScore -> trh, ktorý PS nemá, sa doplní z Chrome (len Bet365).
        e=event();del e.markets['totals_2.5']
        apply(e)
        self.assertEqual({q.bookmaker for qs in e.markets['totals_2.5'].values() for q in qs},{'Bet365'})
        self.assertTrue(all(q.origin=='chrome' for qs in e.markets['totals_2.5'].values() for q in qs))

    def test_validate_accepts_btts_dnb_and_many_totals(self):
        c=cap()
        c['data']['markets']+= [dict(key='btts',outcomes=dict(yes=1.9,no=1.8),observed_at=NOW-5),
                                dict(key='dnb',outcomes=dict(home=1.4,away=2.7),observed_at=NOW-5),
                                dict(key='dnb2',outcomes=dict(home=1.4,away=2.7),observed_at=NOW-5),
                                dict(key='btts_x',outcomes=dict(yes=1.9,no=1.8),observed_at=NOW-5)]
        c['data']['markets']+= [dict(key=f'totals_{i}.5',outcomes=dict(over=2,under=1.8),observed_at=NOW-5) for i in range(3,10)]
        keys={m['key'] for m in bc.validate(c['data'],c['url'],NOW)['markets']}
        self.assertTrue({'btts','dnb','totals_9.5'}<=keys); self.assertFalse({'dnb2','btts_x'}&keys)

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


    def test_real_handicap_sample_uses_home_line_with_away_opposite(self):
        ah=json.loads((Path(__file__).parent/'fixtures/bet365-dom-handicap.json').read_text())
        payload=deepcopy(FIXTURE['data'])
        payload.update(event_id='202806120',home='Mushuc Runa',away='Delfin SC',date_label=ah['date'],
                       markets=[dict(key='ah_-0.5',outcomes={'home':1.675,'away':2.15},observed_at=NOW-10)])
        c=dict(url=ah['url'],ts=NOW-5,data=payload)
        e=event();e.home='Mushuc Runa';e.away='Delfin SC';e.start=datetime(2026,11,9,18,tzinfo=timezone.utc)
        e.markets={}
        for side in ('home','away'):
            e.add_quote('ah_-0.5',side,Quote('Bet365',9,link=ah['url'],updated=NOW-200,ref='202806120'))
        apply(e,c)
        self.assertEqual({o:qs[0].price for o,qs in e.markets['ah_-0.5'].items()},{'home':1.675,'away':2.15})
        self.assertTrue(all(q.origin=='chrome' for qs in e.markets['ah_-0.5'].values() for q in qs))

    def test_handicap_rejects_refunds_quarters_noncanonical_and_incomplete(self):
        for key in ('ah_0.0','ah_-0.25','ah_-0.5,-1.0','ah_0.5','ah_+10.5','rt_ah_-0.5'):
            data=deepcopy(FIXTURE['data'])
            data['markets']=[dict(key=key,outcomes={'home':2,'away':2},observed_at=NOW-5)]
            self.assertEqual(bc.validate(data,FIXTURE['url'],NOW)['markets'],[],key)
        data['markets']=[dict(key='ah_-0.5',outcomes={'home':2},observed_at=NOW-5)]
        self.assertEqual(bc.validate(data,FIXTURE['url'],NOW)['markets'],[])
        data['markets']=[dict(key='ah_+0.5',outcomes={'home':2,'away':2},observed_at=NOW-5)]
        self.assertEqual(bc.validate(data,FIXTURE['url'],NOW)['markets'][0]['key'],'ah_+0.5')




class CrawlTests(unittest.TestCase):
    def test_plan_future_stale_context_and_no_input_mutation(self):
        from .bet365_crawl import plan
        e=event(); e.start=datetime.fromtimestamp(NOW+3600,timezone.utc)
        original=deepcopy(e)
        p=plan([e],NOW,True)
        self.assertEqual(len(p['targets']),1)
        self.assertEqual(p['targets'][0]['event_id'],FIXTURE['data']['event_id'])
        self.assertEqual(p['targets'][0]['markets'],['h2h','totals_2.5'])
        self.assertEqual(e,original)
        self.assertEqual(plan([e],NOW,False)['targets'],[])
        e.live=True;self.assertEqual(plan([e],NOW,True)['targets'],[])
        e.live=False;e.start=datetime.fromtimestamp(NOW+169*3600,timezone.utc)
        self.assertEqual(plan([e],NOW,True)['targets'],[])

    def test_plan_skips_fresh_ps_unsafe_link_and_past(self):
        from .bet365_crawl import plan
        for variant in ('fresh','unsafe','past'):
            e=event(10);e.start=datetime.fromtimestamp(NOW+3600,timezone.utc)
            if variant!='fresh':
                for outs in e.markets.values():
                    for qs in outs.values():
                        for q in qs:q.updated=NOW-200
            if variant=='unsafe':
                for outs in e.markets.values():
                    for qs in outs.values():
                        for q in qs:q.link=q.link.replace('365365104.com','evil.test')
            if variant=='past':e.start=datetime.fromtimestamp(NOW-1,timezone.utc)
            self.assertEqual(plan([e],NOW,True)['targets'],[],variant)

    def test_known_ids_make_targets_when_ps_is_missing(self):
        from . import bet365_crawl as bk
        e=event(10); e.start=datetime.fromtimestamp(NOW+3600,timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/'known.json'); bk._KNOWN['data']=None; bk._KNOWN['saved']=0.0
            known=bk.update_known([e],NOW,path)
            self.assertEqual(list(known),[FIXTURE['data']['event_id']])
            self.assertTrue(Path(path).exists())
            bk._KNOWN['data']=None
            self.assertEqual(list(bk.load_known(path)),[FIXTURE['data']['event_id']])
            # PS Bet365 v zápase už nie je, ale rival áno -> cieľ zo zapamätaného ID, vyššia priorita
            rival=Event('x','soccer','Georgia',e.home,e.away,e.start)
            rival.add_quote('h2h','home',Quote('FortunaSK',2.0))
            p=bk.plan([rival],NOW,True,known=bk.load_known(path))
            self.assertEqual(len(p['targets']),1); self.assertEqual(p['targets'][0]['source'],'known')
            self.assertEqual(p['targets'][0]['priority'],1); self.assertEqual(p['diag']['from_known'],1)
            self.assertTrue(p['targets'][0]['home_key'])
            # keď PS zápas dodáva čerstvo, zo zapamätaných sa nič nepridá
            fresh=event(10); fresh.start=e.start
            self.assertEqual(bk.plan([fresh],NOW,True,known=known)['targets'],[])
            # minulý zápas sa nepridá
            known[FIXTURE['data']['event_id']]['start']=NOW-5
            self.assertEqual(bk.plan([rival],NOW,True,known=known)['targets'],[])
            bk._KNOWN['data']=None

    def test_main_and_asian_snapshots_combine_but_empty_section_invalidates(self):
        main=cap();main['data']['markets']=main['data']['markets'][:1]
        asian=deepcopy(main);asian['url']=asian['url'].replace('/I1/','/I3/')
        asian['ts']=NOW-4
        asian['data']['markets']=[dict(key='ah_-0.5',outcomes={'home':1.8,'away':2.1},observed_at=NOW-5)]
        e=event()
        for side in ('home','away'):e.add_quote('ah_-0.5',side,Quote('Bet365',9,link=main['url'],updated=NOW-200))
        with patch.object(ext,'_load',return_value=[main,asian]):bc.apply([e],now=NOW)
        self.assertEqual(e.markets['h2h']['home'][0].price,1.45)
        self.assertEqual(e.markets['ah_-0.5']['home'][0].price,1.8)
        self.assertEqual(bc.stats()['captured_events'],1)
        empty=deepcopy(main);empty['ts']=NOW-2;empty['data']['markets']=[]
        e=event()
        with patch.object(ext,'_load',return_value=[main,asian,empty]):bc.apply([e],now=NOW)
        self.assertEqual(e.markets['h2h']['home'][0].price,9)

if __name__=='__main__':unittest.main()
