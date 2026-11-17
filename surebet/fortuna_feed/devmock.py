"""Natívna read-only ponuka pre Chrome E2E. Všetky HTTP/WS adresy sú loopback."""
from __future__ import annotations

import copy
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from ..fortuna.devmock import FIX, LIVE_FID, MockData, MockWS, _load
from ..fortuna.parse import parse_fixture

GOLDEN_FID = 'ufo:mtch:1xn-014'
SECRET = 'fortuna-mock-secret-never-forward'


class NativeOffer:
    """Lokálna ponuka pre natívne discovery stránky aj aktívnu zberovú kartu."""

    def __init__(self):
        self.data = MockData(prematch_detail=True)
        with gzip.open(FIX / 'detail_1xn-014.json.gz', 'rt', encoding='utf-8') as handle:
            self.golden = json.load(handle)
        self.sports = _load('structure_sports_all.json')
        self.soccer = next(sport for sport in self.sports if sport['type'] == 'soccer')
        small_block = next(iter(self.data.matches.values()))
        self.small_fixture = copy.deepcopy(small_block['fixtures'][0])
        self.small_fixture['startDatetime'] = int((time.time() + 7200) * 1000)
        self.small_tournament = copy.deepcopy(small_block['tournament'])
        # Golden trhy sú autentická fixture, ale jej štruktúra v HAR chýba: metadata stránky sú syntetické.
        self.golden_fixture = {
            **copy.deepcopy(self.small_fixture), 'id': GOLDEN_FID, 'sportId': self.soccer['id'],
            'categoryId': 'mock:category', 'tournamentId': 'mock:tournament', 'name': 'Golden A - Golden B',
            'sportSeoName': self.soccer['seoName'], 'categorySeoName': 'mock-category',
            'tournamentSeoName': 'mock-league', 'seoName': 'golden-a-golden-b', 'totalMarketCount': 1706,
        }
        self.golden_tournament = {
            'id': 'mock:tournament', 'sportId': self.soccer['id'], 'categoryId': 'mock:category',
            'name': 'Golden mock league', 'sportSeoName': self.soccer['seoName'],
            'categorySeoName': 'mock-category', 'seoName': 'mock-league', 'fixturesCount': 1,
        }
        self.requests: list[dict] = []
        self.deny_next = False
        self.throttle_next = False
        self.corrupt_next: set[str] = set()
        self.slow_paths: set[str] = set()
        self.ws = MockWS(self.data, delay=1.5, pace=0.015, idle_heartbeat=5.0)
        offer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)
                offer.requests.append({'path': path, 'query': parsed.query, 'method': 'GET',
                                       'port': self.server.server_address[1], 'origin': self.headers.get('Origin')})
                if path.startswith('/offer/'):
                    if offer.deny_next:
                        offer.deny_next = False
                        self.respond(403, b'local rejection', 'text/plain')
                        return
                    if offer.throttle_next:
                        offer.throttle_next = False
                        self.respond(429, b'local throttle', 'text/plain', {'Retry-After': '5'})
                        return
                    if path in offer.corrupt_next:
                        offer.corrupt_next.remove(path)
                        status, body = offer.api(path, parse_qs(parsed.query))
                        raw = json.dumps(body, ensure_ascii=False).encode()
                        self.respond(200, raw[:len(raw) // 2], 'application/json')
                        return
                    status, body = offer.api(path, parse_qs(parsed.query))
                    self.respond(status, json.dumps(body, ensure_ascii=False).encode(), 'application/json')
                elif path == '/foreign':
                    self.respond(200, b'<h1>FOREIGN TAB - DO NOT TOUCH</h1>', 'text/html')
                else:
                    if path in offer.slow_paths:
                        time.sleep(8)
                    self.respond(200, offer.page(path, parse_qs(parsed.query)).encode(), 'text/html; charset=utf-8')

            def do_OPTIONS(self):  # noqa: N802
                parsed = urlsplit(self.path)
                offer.requests.append({'path': unquote(parsed.path), 'query': parsed.query, 'method': 'OPTIONS',
                                       'port': self.server.server_address[1], 'origin': self.headers.get('Origin')})
                self.respond(405, b'preflight forbidden', 'text/plain')

            def respond(self, status, body, content_type, headers=None):
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Set-Cookie', 'mock=' + SECRET + '; HttpOnly')
                if urlsplit(self.path).path.startswith('/offer/') and self.headers.get('Origin') == offer.origin:
                    self.send_header('Access-Control-Allow-Origin', offer.origin)
                    self.send_header('Access-Control-Allow-Credentials', 'true')
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name='fortuna-native-mock')
        self.thread.start()
        self.origin = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.api_server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.api_origin = f'http://127.0.0.1:{self.api_server.server_address[1]}'
        self.api_thread = threading.Thread(target=self.api_server.serve_forever, daemon=True, name='fortuna-api-mock')
        self.api_thread.start()

    def api(self, path: str, query: dict) -> tuple[int, object]:
        clean = path.removeprefix('/offer')
        structure = '/structure/api/v1_0/'
        if clean == structure + 'catalog-metadata':
            return 200, {'native_metadata': ['not-a-fixture']}
        if clean == structure + 'fixtures/count':
            return 200, 760
        if clean == structure + 'sports':
            return 200, self.sports
        if clean == structure + 'live/sports':
            return 200, [dict(self.data.hockey, fixturesCount=1)]
        if clean.startswith(structure) and clean.endswith('/races'):
            return 404, None            # voliteľná sekcia pre športy bez dostihov
        if clean.startswith(structure) and clean.endswith('/tournaments'):
            live = '/live/' in clean
            sid = clean.split('/')[-2]
            sport = next((s for s in self.sports if s['id'] == sid), self.data.hockey)
            tournament = (self.data.live_tournament if live else
                          self.golden_tournament if sid == self.soccer['id'] else self.small_tournament)
            tournaments = [tournament] if sid in (self.soccer['id'], self.data.hockey['id']) else []
            return 200, {'sport': sport, 'categories': [], 'tournaments': tournaments}
        if clean.startswith(structure) and clean.endswith('/matches'):
            tid = clean.split('/')[-2]
            if tid == self.golden_tournament['id']:
                fixture, tournament = self.golden_fixture, self.golden_tournament
            elif tid == self.small_tournament['id']:
                fixture, tournament = self.small_fixture, self.small_tournament
            else:
                fixture, tournament = self.data.live_fixture, self.data.live_tournament
            return 200, {'tournament': tournament, 'fixtures': [fixture]}
        if clean == f'/markets/api/v1_0/fixture/{GOLDEN_FID}/markets':
            # Neznámy citlivý atribút sa odstráni, neznáme market typy a všetkých 1706 riadkov nie.
            body = copy.deepcopy(self.golden)
            if isinstance(body, list) and body:
                body[0]['accessToken'] = SECRET
            return 200, body
        return self.data.http(clean, query)

    @staticmethod
    def fixture_path(fixture: dict) -> str:
        model = parse_fixture(fixture, 'REST', 1.0)
        assert model is not None
        return urlsplit(model.link).path

    def page(self, path: str, query: dict) -> str:
        live = query.get('filter') == ['live']
        calls: list[str] = []
        links: list[str] = []
        prefix = '/offer/structure/api/v1_0/' + ('live/' if live else '')
        if path == '/':
            calls = ['/offer/structure/api/v1_0/catalog-metadata',
                     '/offer/structure/api/v1_0/sports', '/offer/structure/api/v1_0/live/sports',
                     '/offer/structure/api/v1_0/fixtures/count']
            links = [f'/stavkovanie/{sport["seoName"]}?tab=matches&filter=all' for sport in self.sports
                     if sport.get('seoName')]
            links += ['/stavkovanie/hokej?tab=matches&filter=live']
        else:
            sid = next((sport['id'] for sport in self.sports
                        if sport.get('seoName') == path.split('/')[2]), self.data.hockey['id'])
            parts = path.strip('/').split('/')
            if len(parts) <= 2:
                calls = [prefix + f'sport/{sid}/tournaments', prefix + f'sport/{sid}/races']
                if sid in (self.soccer['id'], self.data.hockey['id']):
                    selected = (self.data.live_fixture if live else
                                self.golden_fixture if sid == self.soccer['id'] else self.small_fixture)
                    native = self.fixture_path(selected)
                    links = [native.rsplit('/', 1)[0] + ('?tab=matches&filter=live' if live else '')]
            else:
                selected = (self.data.live_fixture if live else
                            self.golden_fixture if sid == self.soccer['id'] else self.small_fixture)
                calls = [prefix + f'tournament/{selected["tournamentId"]}/matches']
                links = [self.fixture_path(selected) + ('?tab=offer&filter=live' if live else '')]
        body = f'''<!doctype html><meta charset="utf-8"><title>Fortuna localhost native mock</title>
<h1>Natívna ponuka localhost</h1><div id="links"></div><pre id="state">loading</pre>
<script>
const calls = {json.dumps(calls)}, links = {json.dumps(links)};
for (const href of links) {{ const a = document.createElement('a'); a.href = href; a.textContent = href;
 document.getElementById('links').append(a, document.createElement('br')); }}
const load = async path => {{ const r = await fetch(path); const data = await r.json();
 const shown = Array.isArray(data) ? data.length : (data !== null && typeof data === 'object' ? 'object' : String(data));
 document.getElementById('state').textContent = r.status + ' ' + shown; return data; }};
for (const path of calls) load(path).catch(() => {{}});
'''
        if path == '/':
            socket_url = json.dumps(f'ws://127.0.0.1:{self.ws.port}/stomp/000/native/websocket')
            body += f'''
const nativeSocket = new WebSocket({socket_url});
nativeSocket.onmessage = event => {{
 if (event.data === 'o') nativeSocket.send(JSON.stringify(['CONNECT\\naccept-version:1.2\\n\\n\\u0000']));
 if (event.data.startsWith('a') && event.data.includes('CONNECTED')) {{
  nativeSocket.send(JSON.stringify(['SUBSCRIBE\\nid:native-page\\ndestination:/topic/offer/sk/sports\\n\\n\\u0000']));
 }}
}};
'''
            worker = (
                f"const socket = new WebSocket({socket_url});\n"
                "socket.onmessage = event => {\n"
                " if (event.data === 'o') socket.send(JSON.stringify(['CONNECT\\naccept-version:1.2\\nlogin:"
                f"{SECRET}\\n\\n\\u0000']));\n"
                " if (event.data.startsWith('a') && event.data.includes('CONNECTED')) {\n"
                "  socket.send(JSON.stringify(['SUBSCRIBE\\nid:native-worker\\ndestination:/topic/offer/sk/fixtures\\n\\n\\u0000']));\n"
                " }\n"
                "};\n"
            )
            body += f'''
const nativeWorkerSource = {json.dumps(worker)};
window.__nativeWorker = new Worker(URL.createObjectURL(new Blob([nativeWorkerSource], {{type: 'text/javascript'}})));
'''
        return body + '</script>'

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.api_server.shutdown()
        self.api_server.server_close()
        self.api_thread.join(timeout=5)
        self.ws.stop()
