import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from . import scraper_status as diag, web
from .providers import extension as ext


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)/'ingest'
        self.p = patch.object(ext, 'ROOT', self.root); self.p.start()
        self.env = patch.object(web.envfile, 'read', return_value={'WEB_PASSWORD_HASH':'test-only','WEB_SECRET':'test-only','INGEST_TOKEN':'test-only'}); self.env.start()
        self.client = web.create_app().test_client()

    def tearDown(self):
        self.env.stop(); self.p.stop(); self.tmp.cleanup()

    def login(self):
        with self.client.session_transaction() as s:s['ok']=True

    def test_authentication_and_csrf_are_preserved(self):
        self.assertEqual(self.client.get('/api/scraper-status').status_code,401)
        self.assertEqual(self.client.post('/api/extension-heartbeat',json={}).status_code,403)
        self.login()
        self.assertEqual(self.client.post('/api/scraper-check').status_code,403)
        self.assertEqual(self.client.get('/scrapers').status_code,200)
        self.assertEqual(self.client.post('/api/extension-heartbeat',json={},headers={'X-Ingest-Token':'test-only'}).status_code,200)

    def test_whitelist_never_persists_credentials_or_arbitrary_fields(self):
        diag.heartbeat({'version':'1.20.0','collect':True,'queue':3,'token':'never-save',
            'url':'never-save','upload_error':'private secret URL',
            'runner':{'active':True,'url':'never-save','cookie':'never-save','done':4,
                      'target':{'home':'A','away':'B','event_id':'123','account':'never-save'}}},now=1000)
        stored=(self.root/'diagnostics/extension.json').read_text()
        self.assertNotIn('never-save',stored);self.assertNotIn('private secret',stored)
        self.assertTrue(diag.report(now=1010)['connected'])
        self.assertFalse(diag.report(now=1031)['connected'])

    def test_probe_requires_matching_new_reply_and_times_out(self):
        diag.request_probe(now=1000)
        self.assertEqual(diag.report(now=1005)['probe']['status'],'pending')
        diag.heartbeat({'probe_id':'wrong'},now=1005)
        self.assertEqual(diag.report(now=1006)['probe']['status'],'pending')
        p=diag.pending_probe(now=1006)
        diag.heartbeat({'probe_id':p['id']},now=1007)
        self.assertEqual(diag.report(now=1008)['probe']['status'],'passed')
        self.assertIsNone(diag.pending_probe(now=1008))
        diag.request_probe(now=2000)
        diag.heartbeat({'probe_id':p['id']},now=2001)
        self.assertEqual(diag.report(now=2031)['probe']['status'],'expired')

    def test_http_probe_is_carried_by_existing_wanted_without_changing_targets(self):
        self.login();self.root.mkdir()
        original={'at':123,'wanted':{'nike':['42']},'bet365':{'enabled':True,'version':2,'targets':[]}}
        (self.root/'wanted.json').write_text(json.dumps(original))
        self.assertEqual(self.client.post('/api/scraper-check',headers={'X-Panel':'1'}).status_code,200)
        wanted=self.client.get('/api/ingest-wanted',headers={'X-Ingest-Token':'test-only'}).json
        self.assertEqual(wanted['wanted'],original['wanted']);self.assertEqual(wanted['bet365'],original['bet365'])
        self.assertTrue(wanted['probe']['id'])
        result=self.client.post('/api/extension-heartbeat',json={'probe_id':wanted['probe']['id']},headers={'X-Ingest-Token':'test-only'})
        self.assertEqual(result.status_code,200)
        self.assertEqual(self.client.get('/api/scraper-status').json['probe']['status'],'passed')

    def test_missing_heartbeat_cannot_claim_connection_even_with_recent_odds(self):
        path=self.root/'bet365';path.mkdir(parents=True)
        (path/'a.json').write_text(json.dumps({'received_at':999,'ts':990,'data':{'home':'A','away':'B','event_id':'1','markets':[{}]}}))
        r=diag.report(now=1000)
        self.assertFalse(r['connected'])
        b=next(s for s in r['sources'] if s['book']=='bet365')
        self.assertEqual(b['status'],'fresh');self.assertEqual(b['sample']['markets'],1)
        self.assertEqual(b['last_received'],999)
        self.assertEqual(next(s for s in r['sources'] if s['book']=='nike')['status'],'missing')

    def test_bad_payload_and_untrusted_numbers(self):
        self.assertFalse(diag.heartbeat([],now=1000))
        diag.heartbeat({'queue':float('inf'),'upload_errors':True,'upload_last':999999,'runner':{'total':-4,'last_page_at':999999}},now=1000)
        hb=diag.report(now=1000)['extension']
        self.assertEqual(hb['queue'],0);self.assertEqual(hb['upload_errors'],0);self.assertEqual(hb['runner']['total'],0);self.assertEqual(hb['upload_last'],0);self.assertEqual(hb['runner']['last_page_at'],0)


if __name__=='__main__':unittest.main()


class CdpRunnerTests(DiagnosticsTests):
    """Samostatný Bet365 automat (tools/bet365-cdp): vlastné hlásenie, automat v rozšírení vtedy stojí."""
    H = {'X-Ingest-Token': 'test-only'}

    def test_cdp_heartbeat_is_separate_and_pauses_extension_runner(self):
        from . import bet365_chrome as bc
        (self.root).mkdir(parents=True, exist_ok=True)
        (self.root/'wanted.json').write_text(json.dumps({'at': 1, 'wanted': {}, 'bet365': {'enabled': True, 'version': 2}}))
        self.client.post('/api/extension-heartbeat', json={'runner': {'active': False, 'reason': 'x'}}, headers=self.H)
        self.assertFalse(bc.runner_alive())
        self.assertTrue(self.client.get('/api/ingest-wanted', headers=self.H).get_json()['bet365']['enabled'])
        self.client.post('/api/extension-heartbeat', json={'source': 'cdp', 'version': 'cdp-1.0.0', 'runner': {'active': True}}, headers=self.H)
        self.assertTrue(bc.runner_alive())
        self.assertFalse(diag._read(diag._dir()/'extension.json')['runner']['active'], 'hlásenie rozšírenia ostalo nedotknuté')
        self.assertFalse(self.client.get('/api/ingest-wanted', headers=self.H).get_json()['bet365']['enabled'])
        self.assertTrue(self.client.get('/api/ingest-wanted?source=cdp', headers=self.H).get_json()['bet365']['enabled'])
        self.login()
        rep = self.client.get('/api/scraper-status').get_json()
        self.assertTrue(rep['cdp_connected']); self.assertEqual(rep['cdp']['version'], 'cdp-1.0.0')
        # automat zastavený (napr. blokácia) -> rozšírenie plán dostane späť
        self.client.post('/api/extension-heartbeat', json={'source': 'cdp', 'runner': {'active': False}}, headers=self.H)
        self.assertTrue(self.client.get('/api/ingest-wanted', headers=self.H).get_json()['bet365']['enabled'])
