"""Offline HTTP/dashboard regresie: python -m surebet.fortuna_validation.tests_web."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from urllib.parse import quote


def finished(client, run_id, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = client.get('/api/runs/' + run_id).get_json()
        if value['status'] != 'RUNNING':
            return value
        time.sleep(0.02)
    raise AssertionError('test runner nedokončil beh')


def run():
    from .web import create_app
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        headers = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
        state = client.get('/api/state').get_json()
        assert state['mode'] == 'OFFLINE' and len(state['matches']) > 50
        assert len(state['tests']) == 8
        # Enumerovanie každého trhu cez okná nesmie zmeniť ani zahodiť ID.
        big = next(m for m in state['matches'] if m['market_count'] == 1706)
        fid = quote(big['id'], safe='')
        detail = client.get('/api/matches/' + fid).get_json()
        assert len(detail['markets']) == 1706
        ids = []
        for offset in range(0, 1706, 80):
            page = client.get(f'/api/matches/{fid}/markets?offset={offset}&limit=80').get_json()
            assert page['total'] == 1706 and len(page['items']) <= 80
            ids.extend(m['id'] for m in page['items'])
        assert len(ids) == len(set(ids)) == 1706
        assert set(ids) == {m['id'] for m in detail['markets']}
        assert client.get(f'/api/matches/{fid}/markets?limit=999999').status_code == 400
        assert client.get('/api/state', headers={'Host': 'attacker.example'}).status_code == 403
        # Lokálny bind sám nechráni pred cudzou stránkou / DNS rebinding.
        assert client.post('/api/runs', json={'test': 'parser'}).status_code == 403
        assert client.post('/api/runs', json={'test': 'parser'}, headers={**headers, 'Origin': 'https://attacker.example'}).status_code == 403
        assert client.post('/api/runs', json={'test': 'parser', 'mode': 'LIVE'}, headers=headers).status_code == 400
        for config in ({'max_matches': 0}, {'max_requests': -1}, {'requests_per_sec': float('nan')}, {'max_matches': True}):
            assert client.post('/api/runs', json={'test': 'parser', **config}, headers=headers).status_code == 400, config
        started = client.post('/api/runs', json={'test': 'parser', 'fixture_ids': [big['id']], 'max_matches': 1}, headers=headers)
        assert started.status_code == 202, started.get_json()
        result = finished(client, started.get_json()['id'])
        assert result['status'] == 'INCONCLUSIVE', result
        assert all(i['status'] == 'INCONCLUSIVE' for i in result['issues'])
        assert result['markets'] == 1706 and result['outcomes'] == 2796
        assert result['http_requests'] == 0 and result['progress'] == 100
        exported = client.get('/api/export?format=json&run_id=' + result['id'])
        assert exported.status_code == 200 and json.loads(exported.data)['runs'][0]['id'] == result['id']
        csv = client.get('/api/export?format=csv&run_id=' + result['id'])
        assert csv.status_code == 200 and b'reference_source' in csv.data
        # Nezávislá referencia so zmeneným kurzom má konkrétny WRONG_ODDS, nie iba odlišný počet.
        raw = json.loads(json.dumps(detail['reference_raw']))
        outcome = next(o for m in raw for o in m['outcomes'] if o.get('displayType') == 'OPEN' and o.get('odds', 0) > 1)
        outcome['odds'] += 0.25
        imported = client.post('/api/reference', headers=headers, json={'fixture_id': big['id'], 'payload': {'source': 'LOCAL_HAR', 'captured_at': detail['reference_at'], 'fixture_id': big['id'], 'markets': raw}})
        assert imported.status_code == 200, imported.get_json()
        compared = client.get('/api/compare/' + fid).get_json()
        assert any(i['type'] == 'WRONG_ODDS' and i['outcome_id'] == outcome['id'] for i in compared['issues']), compared['issues'][:3]
        # Pretrvanie behov iba v oddelenom úložisku.
        app.config['VALIDATION_RUNNER'].close()
        saved_path = Path(directory) / ('run-' + result['id'] + '.json')
        saved = json.loads(saved_path.read_text())
        saved['mode'] = 'LIVE'
        saved_path.write_text(json.dumps(saved))
        app2 = create_app(storage=Path(directory))
        restored = app2.test_client().get('/api/runs/' + result['id']).get_json()
        assert restored['status'] == result['status']
        assert restored['mode'] == 'LIVE'
        assert app2.test_client().get('/api/state').get_json()['mode'] == 'OFFLINE'
        app2.config['VALIDATION_RUNNER'].close()
    print('Fortuna validation dashboard: HTTP, 1706 trhov, runner, Compare, export, bezpečnosť a persistence OK')


if __name__ == '__main__':
    run()
