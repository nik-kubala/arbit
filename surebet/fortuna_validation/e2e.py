"""Skutočný localhost HTTP dashboard + HAR/porovnávanie/runner; bez reálnej Fortuny.

    python -m surebet.fortuna_validation.e2e

Súčasťou plného behu sú existujúce Fortuna mock HTTP a SockJS/STOMP scenáre.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from waitress import create_server

from .web import create_app


class TokenParser(HTMLParser):
    token = ''

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'meta' and values.get('name') == 'validation-token':
            self.token = values.get('content', '')


def live_source() -> None:
    """Ten istý ValidationSource aj skutočný FortunaLive, všetky sockety len na localhost."""
    import requests
    import websocket
    from urllib.parse import urlsplit
    from ..fortuna.api import BASE
    from ..fortuna.devmock import LIVE_FID, MockData, MockHTTP, MockWS
    from .source import ValidationSource

    data = MockData()
    http = MockHTTP(data)
    ws = MockWS(data)

    class LocalSession(requests.Session):
        def get(self, url, **kwargs):
            if url.startswith(BASE + '/'):
                local = http.base + url[len(BASE):]
            else:
                assert url.startswith('https://ws-offer.ifortuna.sk/stomp/info?'), url
                local = http.base.removesuffix('/offer') + '/stomp/info'
            return super().get(local, **kwargs)

    source = ValidationSource(session=LocalSession(), ws_factory=lambda url:
                              websocket.create_connection(
                                  f'ws://127.0.0.1:{ws.port}' + urlsplit(url).path, timeout=5))
    try:
        source.run_online(live=True, max_matches=10, max_requests=30, requests_per_sec=1,
                          reference_reserve=0, live_seconds=14)
        bundle = source.get(LIVE_FID)
        assert bundle and bundle['complete_detail'], source.metrics()
        assert bundle['source'] == 'WS' and bundle['raw']
        assert all('raw_odds' in o for m in bundle['raw'] for o in m['outcomes'])
        identity = bundle['fixture']
        link = bundle['link']
        source.finish_online()
        after = source.get(LIVE_FID)
        assert after['stale'] and after['fixture'] == identity and after['link'] == link
        assert source.metrics()['ws']['state'] == 'DISCONNECTED'
        assert data.requests and ws.sessions
        print(f'ValidationSource HTTP/WS E2E: PASS; {len(bundle["raw"])} raw trhov; '
              f'{len(data.requests)} lokálnych HTTP požiadaviek; identita aj ceny zachované po stop')
    finally:
        source.close()
        ws.stop()
        http.stop()


def run() -> None:
    live_source()
    with tempfile.TemporaryDirectory(prefix='fortuna-dashboard-e2e-') as directory:
        app = create_app(storage=Path(directory))
        server = create_server(app, host='127.0.0.1', port=0, threads=4)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.effective_port}'
        token = ''

        def fetch(path, payload=None):
            body = json.dumps(payload).encode() if payload is not None else None
            request = Request(base + path, data=body, headers={
                'Content-Type': 'application/json', 'X-Validation-Token': token})
            with urlopen(request, timeout=15) as response:
                data = response.read()
                return json.loads(data) if response.headers.get_content_type() == 'application/json' else data.decode()

        try:
            html = fetch('/')
            parser = TokenParser()
            parser.feed(html)
            token = parser.token
            assert token and '/static/dashboard.js' in html
            assert 'Fortuna' in fetch('/static/dashboard.js')
            state = fetch('/api/state')
            assert state['mode'] == 'OFFLINE'
            big = next(m for m in state['matches'] if m['market_count'] == 1706)
            fid = quote(big['id'], safe='')
            t0 = time.monotonic()
            first = fetch('/api/matches/' + fid + '/markets?offset=0&limit=80')
            last = fetch('/api/matches/' + fid + '/markets?offset=1680&limit=80')
            latency = time.monotonic() - t0
            assert first['total'] == last['total'] == 1706 and len(last['items']) == 26
            compared = fetch('/api/compare/' + fid)
            assert compared['verification'] == 'LOCAL_HAR'
            started = fetch('/api/runs', {'test': 'e2e', 'max_matches': 1, 'fixture_ids': [big['id']]})
            deadline = time.monotonic() + 100
            while True:
                result = fetch('/api/runs/' + started['id'])
                if result['status'] != 'RUNNING':
                    break
                assert time.monotonic() < deadline, result
                time.sleep(0.05)
            assert result['status'] == 'INCONCLUSIVE', result
            assert all(i['status'] == 'INCONCLUSIVE' for i in result['issues'])
            assert result['markets'] == 1706 and result['outcomes'] == 2796 and result['http_requests'] == 0
            assert all(c['status'] == 'PASS' for c in result['checks'])
            exported = fetch('/api/export?format=json&run_id=' + result['id'])
            assert exported['runs'][0]['id'] == result['id']
            assert 'reference_source' in fetch('/api/export?format=csv&run_id=' + result['id'])
            # Reálny dlhotrvajúci child-process sa dá zastaviť bez zanechania WS runtime.
            running = fetch('/api/runs', {'test': 'websocket'})
            fetch('/api/runs/' + running['id'] + '/stop', {})
            deadline = time.monotonic() + 10
            while True:
                stopped = fetch('/api/runs/' + running['id'])
                if stopped['status'] != 'RUNNING':
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert stopped['status'] == 'INCONCLUSIVE' and stopped['stopped']
            run_comparison = fetch('/api/runs/compare?ids=' + result['id'] + ',' + running['id'])
            assert len(run_comparison['runs']) == 2
            print(f'Dashboard HTTP E2E: PASS; 1706 trhov / {result["outcomes"]} outcomes; '
                  f'2 okná po HTTP {latency:.3f} s; {len(result["checks"])} offline/mock suites; Stop/export/porovnanie behov OK')
        finally:
            app.config['VALIDATION_RUNNER'].close()
            server.trigger.pull_trigger(server.close)
            thread.join(timeout=5)
            assert not thread.is_alive(), "Waitress sa po ukončení testu nezastavil"
            server.task_dispatcher.shutdown()


if __name__ == '__main__':
    run()
