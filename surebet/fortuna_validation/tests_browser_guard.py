"""Offline regresie read-only browser guardu (bez Playwrightu, siete aj prehliadača).

    python -m surebet.fortuna_validation.tests_browser_guard

Pokrýva: host allowlist na každej požiadavke (nielen na úvodnej navigácii), len GET/HEAD, cap
requestov, stop na HTTP 403/429, blokovanie WebSocket pred navigáciou (handler spojenie zavrie a
nikdy sa nepripojí k serveru; bez route_web_socket sa zachytenie nespustí), neznámy čas zachytenia
zostáva None a výstupy (provenance URL, CLI) neobsahujú tokeny ani credentials.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
from pathlib import Path

from . import browser_compare

T = 1794481466.231
SECRET = 'SECRET-TOKEN-1234'
SELECTORS = {'market': 'div.market', 'market_name': '.market-name', 'outcome': 'div.outcome',
             'outcome_name': '.oname', 'outcome_odds': '.odds'}
DEMO_HTML = ('<div class="market" data-market-id="ufo:mkt:x"><span class="market-name">Víťaz</span>'
             '<div class="outcome" data-outcome-id="ufo:opt:x"><span class="oname">1</span>'
             '<span class="odds">1,50</span></div></div>')
DEMO_ROWS = [{'market_id': 'ufo:mkt:x', 'market_type_id': None, 'market_kind': None, 'market_name': 'Víťaz',
              'outcomes': [{'id': 'ufo:opt:x', 'name': '1', 'odds': '1,50', 'display': None, 'status_text': None}]}]


def safe(call, exception=ValueError):
    try:
        call()
    except exception:
        return True
    return False


class _FakeRequest:
    def __init__(self, method, url):
        self.method, self.url = method, url


class _FakeRoute:
    def __init__(self, method, url):
        self.request = _FakeRequest(method, url)
        self.aborted = False
        self.continued = False

    def abort(self):
        self.aborted = True

    def continue_(self):
        self.continued = True


class _FakeContext:
    """Dvojník Playwright kontextu: zaznamená registrácie a vystaví guard handlery."""

    def __init__(self, *, websocket_support: bool = True):
        self.route_calls: list = []
        self.event_calls: list = []
        self.websocket_calls: list = []
        if websocket_support:
            self.route_web_socket = self._register_websocket

    def _register_websocket(self, pattern, handler):
        self.websocket_calls.append((pattern, handler))

    def route(self, pattern, handler):
        self.route_calls.append((pattern, handler))

    def on(self, event, handler):
        self.event_calls.append((event, handler))


class _FakeWebSocket:
    def __init__(self, url='wss://www.ifortuna.sk/ws/feed', *, closable=True):
        self.url = url
        self.closable = closable
        self.closed = False
        self.connected = False
        self.messages: list = []

    def connect_to_server(self):
        self.connected = True
        raise AssertionError('read-only guard sa nesmie pripojiť k WS serveru')

    def send(self, message):
        self.messages.append(message)

    def close(self, **kwargs):
        if not self.closable:
            raise OSError('close zlyhalo')
        self.closed = True


class _BareWebSocket:
    """WS bez close(): guard sa nesmie tváriť, že blokovanie prebehlo."""

    url = 'wss://www.ifortuna.sk/ws/feed'


def test_guard_host_allowlist_applies_to_every_request():
    guard = browser_compare.CaptureGuard(max_requests=10)
    for url in ('https://www.ifortuna.sk/stavkovanie/hokej', 'https://api.ifortuna.sk/offer/markets',
                'http://ifortuna.sk/', 'http://127.0.0.1:8769/', 'http://localhost:8769/x',
                'http://[::1]:8769/x', 'http://0.0.0.0:9/x', 'HTTPS://WWW.IFORTUNA.SK/x'):
        assert guard.check_request('GET', url) is None, url
    assert guard.requests == 8

    for url in ('https://cdn.example.com/x', 'https://ifortuna.sk.attacker.example/live', 'https://evilifortuna.sk/x',
                'https://tracking.example.net/p.gif', 'wss://cdn.example.com/ws'):
        blocked = browser_compare.CaptureGuard(max_requests=10)
        reason = blocked.check_request('GET', url)
        assert reason and 'nie je povolený' in reason, (url, reason)
        assert blocked.requests == 0
        assert blocked.check_request('GET', 'https://www.ifortuna.sk/ok') == reason
        assert safe(blocked.ensure_running, RuntimeError)

    missing = browser_compare.CaptureGuard()
    assert missing.check_request('GET', None)
    assert missing.check_request('GET', '') == missing.stopped

    extra = browser_compare.CaptureGuard(allow_hosts=('mock.test',))
    assert extra.check_request('GET', 'https://betting.mock.test/markets') is None
    assert extra.check_request('GET', 'https://mock.test.evil.example/markets')
    assert browser_compare.host_allowed('https://mock.test/x', allow_hosts=('mock.test',))
    assert not browser_compare.host_allowed('https://mock.test.evil.example/x', allow_hosts=('mock.test',))


def test_guard_stop_reasons_do_not_leak_query_secrets():
    guard = browser_compare.CaptureGuard()
    reason = guard.check_request('GET', 'https://cdn.evil.example/x?token=' + SECRET)
    assert reason and 'cdn.evil.example' in reason and SECRET not in reason
    method = browser_compare.CaptureGuard()
    assert SECRET not in str(method.check_request('POST', 'https://www.ifortuna.sk/api/bet?token=' + SECRET))


def test_guard_methods_cap_and_stop_statuses():
    guard = browser_compare.CaptureGuard(max_requests=2)
    assert guard.check_request('GET', 'https://www.ifortuna.sk/a') is None
    assert guard.check_request('HEAD', 'https://www.ifortuna.sk/b') is None
    assert 'max_requests' in str(guard.check_request('GET', 'https://www.ifortuna.sk/c'))
    assert safe(guard.ensure_running, RuntimeError)

    for verb in ('POST', 'PUT', 'DELETE', 'PATCH', 'TRACE'):
        blocked = browser_compare.CaptureGuard()
        reason = blocked.check_request(verb, 'https://www.ifortuna.sk/x')
        assert reason and 'read-only' in reason, verb
        assert blocked.requests == 0
    lowered = browser_compare.CaptureGuard()
    assert lowered.check_request('get', 'https://www.ifortuna.sk/a') is None
    assert lowered.requests == 1

    for status in (403, 429):
        stopped = browser_compare.CaptureGuard()
        assert stopped.check_response(status) and str(status) in stopped.stopped
        assert stopped.check_request('GET', 'https://www.ifortuna.sk/a') == stopped.stopped
        assert stopped.check_websocket('wss://www.ifortuna.sk/ws') == stopped.stopped
        assert safe(stopped.ensure_running, RuntimeError)
    healthy = browser_compare.CaptureGuard()
    assert healthy.check_response(200) is None and healthy.check_response(None) is None
    assert healthy.check_response(True) is None and healthy.check_response(500) is None

    assert browser_compare.DEFAULT_MAX_REQUESTS <= browser_compare.MAX_REQUEST_CEILING == 200
    assert browser_compare.CaptureGuard(max_requests=1).max_requests == 1
    assert browser_compare.CaptureGuard(max_requests=200).max_requests == 200
    for bad in (0, 201, True, 1.5, '5'):
        assert safe(lambda: browser_compare.CaptureGuard(max_requests=bad), ValueError), bad


def test_install_guard_blocks_websockets_before_navigation():
    context = _FakeContext()
    guard = browser_compare.CaptureGuard(max_requests=3)
    browser_compare.install_guard(context, guard)
    assert [pattern for pattern, _ in context.route_calls] == ['**/*']
    assert [event for event, _ in context.event_calls] == ['response']
    assert [pattern for pattern, _ in context.websocket_calls] == ['**/*']

    route_handler = context.route_calls[0][1]
    allowed = _FakeRoute('GET', 'https://www.ifortuna.sk/a')
    route_handler(allowed)
    assert allowed.continued and not allowed.aborted and guard.requests == 1

    host_context = _FakeContext()
    host_guard = browser_compare.CaptureGuard()
    browser_compare.install_guard(host_context, host_guard)
    forbidden = _FakeRoute('GET', 'https://cdn.example.com/track.gif')
    host_context.route_calls[0][1](forbidden)
    assert forbidden.aborted and not forbidden.continued and 'nie je povolený' in host_guard.stopped

    method_context = _FakeContext()
    method_guard = browser_compare.CaptureGuard()
    browser_compare.install_guard(method_context, method_guard)
    posting = _FakeRoute('POST', 'https://www.ifortuna.sk/api/bet')
    method_context.route_calls[0][1](posting)
    assert posting.aborted and not posting.continued and 'read-only' in method_guard.stopped

    response_context = _FakeContext()
    response_guard = browser_compare.CaptureGuard()
    browser_compare.install_guard(response_context, response_guard)
    guard_responder = response_context.event_calls[0][1]

    class _Response:
        status = 429

    guard_responder(_Response())
    assert response_guard.stopped and '429' in response_guard.stopped

    websocket_context = _FakeContext()
    websocket_guard = browser_compare.CaptureGuard()
    browser_compare.install_guard(websocket_context, websocket_guard)
    websocket_handler = websocket_context.websocket_calls[0][1]
    socket = _FakeWebSocket('wss://www.ifortuna.sk/ws/feed?token=' + SECRET)
    websocket_handler(socket)
    assert socket.closed and not socket.connected and not socket.messages
    assert websocket_guard.blocked_websockets == 1
    assert websocket_guard.blocked_websocket_hosts == ['www.ifortuna.sk']
    assert SECRET not in repr(websocket_guard.blocked_websocket_hosts)
    assert websocket_guard.stopped is None
    websocket_guard.ensure_running()

    stuck = _FakeWebSocket(closable=False)
    websocket_handler(stuck)
    assert websocket_guard.stopped and 'WebSocket' in websocket_guard.stopped
    assert safe(websocket_guard.ensure_running, RuntimeError)

    bare_context = _FakeContext()
    bare_guard = browser_compare.CaptureGuard()
    browser_compare.install_guard(bare_context, bare_guard)
    bare_context.websocket_calls[0][1](_BareWebSocket())
    assert bare_guard.stopped and 'WebSocket' in bare_guard.stopped

    old_context = _FakeContext(websocket_support=False)
    old_guard = browser_compare.CaptureGuard()
    message = ''
    try:
        browser_compare.install_guard(old_context, old_guard)
    except RuntimeError as error:
        message = str(error)
    assert 'route_web_socket' in message and 'WebSocket' in message
    assert not old_context.route_calls and not old_context.event_calls and not old_context.websocket_calls
    assert old_guard.stopped is None


def test_unknown_capture_time_stays_unknown_for_offline_dom():
    selectors = browser_compare.BrowserSelectors.from_mapping(SELECTORS)
    snapshot = browser_compare.capture_dom(DEMO_HTML, selectors, fixture_id='ufo:mtch:demo')
    assert snapshot['source'] == 'WEB_UI' and snapshot['captured_at'] is None
    assert snapshot['provenance']['captured_at'] is None
    assert browser_compare.snapshot_from_rows(DEMO_ROWS, fixture_id='ufo:mtch:demo')['captured_at'] is None

    stamped = browser_compare.capture_dom(DEMO_HTML, selectors, fixture_id='ufo:mtch:demo', captured_at=T)
    assert stamped['captured_at'] == T and stamped['provenance']['captured_at'] == T
    assert browser_compare.snapshot_from_rows(DEMO_ROWS, fixture_id='ufo:mtch:demo', captured_at=T)['captured_at'] == T


def test_cli_offline_html_keeps_unknown_capture_time():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        selectors_file = base / 'selectors.json'
        selectors_file.write_text(json.dumps(SELECTORS), encoding='utf-8')
        html_file = base / 'dom.html'
        html_file.write_text(DEMO_HTML, encoding='utf-8')
        out = base / 'reference.json'
        assert browser_compare.main(['--html', str(html_file), '--selectors', str(selectors_file),
                                     '--fixture-id', 'ufo:mtch:demo', '--out', str(out)]) == 0
        captured = json.loads(out.read_text(encoding='utf-8'))
        assert captured['captured_at'] is None and captured['provenance']['captured_at'] is None
        stamped = base / 'stamped.json'
        assert browser_compare.main(['--html', str(html_file), '--selectors', str(selectors_file),
                                     '--fixture-id', 'ufo:mtch:demo', '--captured-at', str(T),
                                     '--out', str(stamped)]) == 0
        assert json.loads(stamped.read_text(encoding='utf-8'))['captured_at'] == T


def test_provenance_url_and_cli_output_hide_tokens_and_credentials():
    snapshot = browser_compare.snapshot_from_rows(
        DEMO_ROWS, fixture_id='ufo:mtch:demo',
        url='https://api.ifortuna.sk/offer/markets?fixtureId=ufo%3Amtch%3Ademo&token=' + SECRET
            + '&apikey=SECRET-KEY-2')
    blob = json.dumps(snapshot, ensure_ascii=False)
    assert SECRET not in blob and 'SECRET-KEY-2' not in blob
    assert snapshot['provenance']['url'].startswith('https://api.ifortuna.sk/offer/markets?')
    assert 'token=<removed>' in snapshot['provenance']['url'] and 'fixtureId=ufo%3Amtch%3Ademo' in snapshot['provenance']['url']

    credentials = browser_compare.snapshot_from_rows(
        DEMO_ROWS, fixture_id='ufo:mtch:demo',
        url='https://user:SECRET-PW@www.ifortuna.sk/stavkovanie?session=SECRET-SESSION')
    blob = json.dumps(credentials, ensure_ascii=False)
    assert 'SECRET-PW' not in blob and 'SECRET-SESSION' not in blob
    assert credentials['provenance']['url'].startswith('https://www.ifortuna.sk/stavkovanie')

    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        selectors_file = base / 'selectors.json'
        selectors_file.write_text(json.dumps(SELECTORS), encoding='utf-8')
        dry_run = io.StringIO()
        with contextlib.redirect_stdout(dry_run):
            code = browser_compare.main(['--dry-run', '--selectors', str(selectors_file),
                                         '--fixture-id', 'ufo:mtch:demo', '--allow-online',
                                         '--url', 'http://127.0.0.1:8769/?token=' + SECRET])
        text = dry_run.getvalue()
        assert code == 0 and SECRET not in text and '<removed>' in text

        envelope = {'source': 'WEB_UI', 'captured_at': T, 'fixture_id': 'ufo:mtch:demo',
                    'provenance': {'capture': 'html', 'url': 'https://api.ifortuna.sk/x?token=' + SECRET},
                    'markets': [{'id': 'ufo:mkt:x', 'name': 'Víťaz',
                                 'outcomes': [{'id': 'ufo:opt:x', 'name': '1', 'odds': 1.5}]}]}
        import_file = base / 'manual.json'
        import_file.write_text(json.dumps(envelope), encoding='utf-8')
        imported_out = base / 'imported.json'
        assert browser_compare.main(['--import', str(import_file), '--fixture-id', 'ufo:mtch:demo',
                                     '--out', str(imported_out)]) == 0
        text = imported_out.read_text(encoding='utf-8')
        assert SECRET not in text and '<removed>' in text


def test_capture_url_refuses_before_any_browser():
    selectors = browser_compare.BrowserSelectors.from_mapping(SELECTORS)
    assert safe(lambda: browser_compare.capture_url('https://evil.example/x', selectors=selectors,
                                                    fixture_id='ufo:mtch:demo', allow_online=True), ValueError)
    refused = False
    try:
        browser_compare.capture_url('http://127.0.0.1:8769/live', selectors=selectors, fixture_id='ufo:mtch:demo')
    except RuntimeError as error:
        refused = 'allow_online' in str(error)
    assert refused


def run() -> None:
    test_guard_host_allowlist_applies_to_every_request()
    test_guard_stop_reasons_do_not_leak_query_secrets()
    test_guard_methods_cap_and_stop_statuses()
    test_install_guard_blocks_websockets_before_navigation()
    test_unknown_capture_time_stays_unknown_for_offline_dom()
    test_cli_offline_html_keeps_unknown_capture_time()
    test_provenance_url_and_cli_output_hide_tokens_and_credentials()
    test_capture_url_refuses_before_any_browser()
    print('Fortuna validation browser guard: host/method/cap/403/429/WS, časy a sanitizácia výstupov OK')


if __name__ == '__main__':
    run()
