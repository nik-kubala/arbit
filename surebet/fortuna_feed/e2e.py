"""Skutočný Chrome + Fortuna rozšírenie + localhost HTTP/WS + spoločný dashboard.

python -m surebet.fortuna_feed.e2e [--headed] [--collector-only]
Voliteľné Playwright/Chromium; nikdy nenavštívi skutočnú Fortunu.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from flask import request
from waitress import create_server

from ..fortuna_validation.web import create_app
from .devmock import GOLDEN_FID, LIVE_FID, SECRET, NativeOffer

EXTENSION = Path(__file__).parent / 'chrome_extension'


def run(*, headed: bool = False, screenshot: str | None = None, collector_only: bool = False) -> None:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix='fortuna-extension-e2e-') as directory:
        root = Path(directory)
        mock = NativeOffer()
        app = create_app(storage=root / 'storage')
        app.config['BROWSER_CONTROLLER'].origin = mock.origin
        wire_leaks = []
        control_attempts = []
        ingest_failures = []

        @app.before_request
        def inspect_ingest_transport():
            if request.path == '/api/browser/ingest' and SECRET.encode() in request.get_data(cache=True):
                wire_leaks.append(True)

        @app.after_request
        def inspect_control_transport(response):
            if request.path in ('/api/browser/control', '/api/browser/ingest'):
                if request.path == '/api/browser/ingest' and response.status_code >= 500:
                    ingest_failures.append(response.status_code)
                control_attempts.append({'path': request.path, 'status': response.status_code,
                                         'origin': request.headers.get('Origin'),
                                         'token_present': bool(request.headers.get('X-Fortuna-Token'))})
                del control_attempts[:-20]
            return response

        server = create_server(app, host='127.0.0.1', port=0, threads=4)
        thread = threading.Thread(target=server.run, daemon=True, name='fortuna-e2e-dashboard')
        thread.start()
        base = f'http://127.0.0.1:{server.effective_port}'
        csrf = app.config['VALIDATION_TOKEN']
        extension = root / 'extension'
        shutil.copytree(EXTENSION, extension)
        config = {'pageOrigins': [mock.origin], 'apiOrigins': [mock.api_origin, mock.origin],
                  'wsPrefixes': [f'ws://127.0.0.1:{mock.ws.port}/stomp/'], 'receiverUrl': base}
        config_path = extension / 'config.js'
        config_path.write_text(config_path.read_text(encoding='utf-8') +
                               '\nObject.assign(CONFIG, ' + json.dumps(config) + ');\n', encoding='utf-8')
        manifest = json.loads((extension / 'manifest.json').read_text(encoding='utf-8'))
        manifest['host_permissions'] = ['http://127.0.0.1/*']
        for item in manifest.get('content_scripts', []):
            item['matches'] = ['http://127.0.0.1/*']
        (extension / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

        def api(path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            headers = {'X-Validation-Token': csrf, 'Origin': base, 'Content-Type': 'application/json'}
            request = urllib.request.Request(base + path, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)

        forbidden = []
        errors = []
        try:
            with sync_playwright() as runtime:
                context = runtime.chromium.launch_persistent_context(
                    str(root / 'profile'), executable_path=runtime.chromium.executable_path,
                    headless=not headed, viewport={'width': 1280, 'height': 900},
                    args=[f'--load-extension={extension}', f'--disable-extensions-except={extension}',
                          '--disable-background-networking', '--disable-component-update',
                          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
                )
                try:
                    def local_only(route):
                        if urlsplit(route.request.url).hostname != '127.0.0.1':
                            forbidden.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route(re.compile(r'^https?://'), local_only)
                    workers = context.service_workers
                    if not workers:
                        workers = [context.wait_for_event('serviceworker', timeout=20000)]
                    worker = next(worker for worker in workers
                                  if worker.evaluate('chrome.runtime.getManifest().name') == manifest['name'])
                    extension_id = worker.url.split('/')[2]
                    dashboard = context.new_page()
                    dashboard.on('pageerror', lambda error: errors.append(str(error)))
                    dashboard.goto(base, wait_until='domcontentloaded')
                    dashboard.locator('#nav-browser').click()
                    dashboard.locator('#browser-pair-id').fill(extension_id)
                    dashboard.locator('#browser-pair-button').click()
                    dashboard.wait_for_function("() => document.querySelector('#browser-pair-token').value.length >= 32")
                    pair = {'token': dashboard.locator('#browser-pair-token').input_value()}
                    assert base in dashboard.locator('#browser-receiver-url').inner_text()
                    popup = context.new_page()
                    popup.goto(f'chrome-extension://{extension_id}/popup.html')
                    popup.wait_for_function("() => document.querySelector('#extensionId').value.length === 32")
                    popup.locator('#token').fill(pair['token'])
                    popup.locator('#receiverUrl').fill(base)
                    popup.locator('#save').click()
                    popup.wait_for_function("() => document.querySelector('#token').value === ''")
                    foreign = context.new_page()
                    foreign.goto(mock.origin + '/foreign')
                    dashboard.locator('#browser-pair-hide').click()
                    assert dashboard.locator('#browser-pair-token').input_value() == ''

                    def wait_state(predicate, what, timeout=100):
                        deadline = time.monotonic() + timeout
                        last = {}
                        while time.monotonic() < deadline:
                            dashboard.wait_for_timeout(150)
                            last = api('/api/state')
                            if predicate(last):
                                return last
                            if last.get('browser', {}).get('state') == 'ERROR':
                                break
                        browser = last.get('browser', {})
                        debug = worker.evaluate('fortunaTestHook.state()')
                        debug = {key: debug.get(key) for key in ('state', 'paired', 'connection', 'run', 'stats', 'targets_revision')}
                        raise AssertionError(f'{what}: {browser.get("state")} {browser.get("terminal_reason")} '
                                             f'stats={browser.get("stats")} issues={browser.get("issues", [])[-3:]} '
                                             f'extension={debug} control={control_attempts} native={mock.requests[-10:]}')

                    def ui_start(settings):
                        dashboard.locator('#nav-browser').click()
                        names = {'initial_tabs': 'initial-tabs', 'max_tabs': 'max-tabs',
                                 'min_navigation_sec': 'min-navigation',
                                 'detail_timeout_sec': 'timeout', 'cycle_sec': 'cycle'}
                        for key, value in settings.items():
                            dashboard.locator('#browser-set-' + names[key]).fill(str(value))
                        dashboard.locator('#browser-start-confirm').check()
                        dashboard.locator('#browser-start').click()
                        dashboard.locator('#live-confirm-check').check()
                        dashboard.locator('#live-dialog-confirm').click()

                    def ui_stop():
                        dashboard.locator('#nav-browser').click()
                        dashboard.locator('#browser-stop').click()
                        dashboard.locator('#live-confirm-check').check()
                        dashboard.locator('#live-dialog-confirm').click()

                    settings = {'initial_tabs': 2, 'max_tabs': 3, 'min_navigation_sec': 0.25,
                                'detail_timeout_sec': 30, 'cycle_sec': 30}
                    golden_detail = f'/offer/markets/api/v1_0/fixture/{GOLDEN_FID}/markets'
                    mock.corrupt_next.add(golden_detail)
                    ui_start(settings)
                    state = wait_state(lambda state: any(match['id'] == GOLDEN_FID and match['market_count'] == 1706
                                                         for match in state['matches']), 'Golden detail sa musí získať automaticky',
                                       timeout=240)
                    golden = api(f'/api/matches/{GOLDEN_FID}')
                    assert len(golden['markets']) == 1706
                    assert sum(len(market['outcomes']) for market in golden['markets']) == 2796
                    hits = [row for row in mock.requests if row['path'] == golden_detail]
                    assert len(hits) >= 2, 'Stratené telo musí zostať neúplné a stiahnuť sa znova.'
                    assert all(row['port'] == mock.api_server.server_address[1] and row['origin'] == mock.origin
                               for row in hits), 'Cross-origin detail musí mať Origin stránky.'
                    assert any(issue['code'] == 'rest_http' and 'body_invalid' in issue['message']
                               and GOLDEN_FID in issue['message'] for issue in state['browser']['issues'])
                    assert not any(row.get('method') == 'OPTIONS' for row in mock.requests)
                    fixture_pages = {mock.fixture_path(fixture) for fixture in
                                     (mock.golden_fixture, mock.small_fixture, mock.data.live_fixture)}
                    assert not any(row['path'] in fixture_pages for row in mock.requests), (
                        'Detaily nikto nenavštívil; kurzy musí stiahnuť zberová karta.'
                    )
                    assert len(state['catalog']['sports']) == 38, 'Športy sú dynamický natívny katalóg, nie whitelist.'
                    assert any(issue['code'] == 'rest_unhandled' and 'catalog-metadata' in issue['message']
                               for issue in state['browser']['issues']), (
                        'Nezaradená natívna REST odpoveď musí zostať v diagnostike bez zablokovania navigácie.'
                    )
                    live_state = wait_state(lambda state: any(match['id'] == LIVE_FID and not match['stale']
                                                              and match['market_count'] == 41 for match in state['matches']),
                                            'Zberová karta musí odobrať LIVE trh a zosynchronizovať ho snímkou',
                                            timeout=180)

                    def collector_id():
                        return next((tab['tab_id'] for tab in worker.evaluate('fortunaTestHook.state().tabs')
                                     if tab.get('kind') == 'collector'), None)

                    def tab_sockets(state, tab_id):
                        feed = (state.get('browser') or {}).get('feed') or {}
                        sources = {key for key, source in (feed.get('sources') or {}).items()
                                   if source.get('tab_id') == tab_id}
                        return {key: socket for key, socket in (feed.get('sockets') or {}).items()
                                if socket.get('source_key') in sources}

                    worker_pattern = re.compile(r'\.w\d+\.')

                    def collector_sockets_ready(state):
                        sockets = tab_sockets(state, collector_id())
                        return (any(not worker_pattern.search(key) and socket['state'] == 'connected'
                                    and socket['fixtures'] >= 1 and socket['subscriptions'] >= 3
                                    for key, socket in sockets.items())
                                and any(worker_pattern.search(key) and socket['state'] == 'connected'
                                        and socket['subscriptions'] >= 1 for key, socket in sockets.items())
                                and any(not worker_pattern.search(key) and socket['fixtures'] == 0
                                        and socket['state'] == 'connected' and socket['subscriptions'] >= 1
                                        for key, socket in sockets.items()))

                    worker_state = wait_state(collector_sockets_ready, 'Zberový, worker aj stránkový socket musia byť živé')
                    sessions = [session for session in mock.ws.sessions if '/native/' not in session['path']]
                    assert sessions and all(session.get('origin') == mock.origin for session in sessions), (
                        'Zberový WS musí mať Origin stránky.'
                    )
                    assert live_state['browser']['stats']['active_tabs'] <= 3
                    assert api('/odds/v1/changes?bookmaker=FortunaSK&source=browser-live&after=')['health']['usable'] is False
                    api('/api/browser/scanner-export', {'confirmed': True, 'enabled': True})

                    def wire_batch(source):
                        return api(f'/odds/v1/changes?bookmaker=FortunaSK&source={source}&after=')

                    def exported_batches():
                        live, prematch = wire_batch('browser-live'), wire_batch('browser-prematch')
                        live_ids = {fixture['id'] for fixture in live.get('fixtures', [])}
                        prematch_ids = {fixture['id'] for fixture in prematch.get('fixtures', [])}
                        return (live, prematch) if (live['health']['usable'] and LIVE_FID in live_ids
                                                    and GOLDEN_FID in prematch_ids) else None

                    deadline = time.monotonic() + 30
                    exported = exported_batches()
                    while exported is None and time.monotonic() < deadline:
                        dashboard.wait_for_timeout(150)
                        exported = exported_batches()
                    assert exported is not None, 'Export musí obsahovať potvrdené LIVE aj čerstvé PREMATCH.'
                    prematch = next(entry for entry in exported[1]['fixtures'] if entry['id'] == GOLDEN_FID)
                    assert len(prematch['markets']) == 1706, 'Export nesmie orezávať trhy na allowlist.'
                    assert 'Výsledok zápasu' in {market['name'] for market in prematch['markets']}
                    from ..ingestion import bridge
                    from ..ingestion.contract import from_json
                    from ..ingestion.store import OddsStore
                    from ..bookmakers.fortuna import INFO
                    store = OddsStore()
                    for source in ('browser-live', 'browser-prematch'):
                        store.apply(from_json(wire_batch(source)))
                    assert bridge.export(store, INFO.bookmaker, True, time.time())[0]
                    assert bridge.export(store, INFO.bookmaker, False, time.time())[0]
                    api('/api/browser/scanner-export', {'confirmed': True, 'enabled': False})
                    comparison = api(f'/api/compare/{GOLDEN_FID}')
                    assert comparison['verification'] == 'BROWSER_REST'
                    assert len(comparison['reference']['markets']) == 1706
                    old_collector = collector_id()
                    worker.evaluate("async id => { await chrome.scripting.executeScript({ target: { tabId: id },"
                                    " world: 'MAIN', func: () => { window.name = 'e2e-collector'; } }); }", old_collector)
                    released = next(page for page in context.pages if not page.is_closed()
                                    and urlsplit(page.url).path == '/' and page.evaluate('window.name') == 'e2e-collector')

                    # Reálne počty v UI: trhy s dátami aj použiteľný LIVE zdroj (nie 0/0),
                    # so živými socketmi práve bežiaceho zberu.
                    dashboard.wait_for_function(
                        "() => {"
                        " const el = document.querySelector('#browser-feed-sockets');"
                        " const text = el ? el.textContent : '';"
                        " return /WS sockety [1-9]\\d*\\/\\d+ pripojené/.test(text)"
                        " && /s trhmi \\d+ z \\d+/.test(text)"
                        " && /LIVE použiteľné [1-9]\\d*/.test(text);"
                        "}", timeout=30000)

                    # Úspešná fixtures/count (200, skalár 760) ani voliteľná sport/races (404)
                    # nesmú zaplaviť chyby; neznáma catalog-metadata musí ostať diagnostikovaná.
                    noise = api('/api/state')
                    issues = noise['browser']['issues']
                    stats = noise['browser']['stats']
                    assert stats.get('http_errors') == 1 and stats.get('http_errors_by_code') == {'200:body_invalid': 1}, (
                        f'Chybu musí vykázať iba prvé poškodené telo: {stats}'
                    )
                    assert not [item for item in issues if 'fixtures/count' in item.get('message', '')], (
                        f'Známa fixtures/count sa nesmie vykazovať ako nezachytená cesta: {issues[-3:]}'
                    )
                    assert not [item for item in issues if '/races' in item.get('message', '')], (
                        f'Voliteľná sport/races 404 sa nesmie vykazovať ako chyba: {issues[-3:]}'
                    )
                    diagnostics = [item for item in issues if 'catalog-metadata' in item.get('message', '')]
                    assert len(diagnostics) == 1 and diagnostics[0]['code'] == 'rest_unhandled', (
                        f'Neznáma catalog-metadata musí ostať diagnostikovaná presne raz: {diagnostics}'
                    )
                    if collector_only:
                        assert not forbidden and not wire_leaks and not ingest_failures and not errors
                        if screenshot:
                            dashboard.screenshot(path=screenshot, full_page=True)
                        ui_stop()
                        print('Fortuna collector E2E: PASS; cross-origin detail bez preflightu, poškodené telo zahodené '
                              'a stiahnuté znova (golden1706/2796), LIVE41 zo zberového WS, Origin stránky, '
                              'PREMATCH/LIVE export; iba localhost')
                        return

                    # Oba panely musia počítať aj PRE-MATCH snímky, nie iba použiteľný LIVE.
                    feed = noise['browser']['feed']
                    assert feed['fixtures_with_markets'] > feed['fixtures_usable']
                    dashboard.wait_for_function(
                        "(count) => document.querySelector('#browser-coverage').textContent.includes("
                        "'zápasy s trhmi ' + count + ' z ')",
                        arg=feed['fixtures_with_markets'], timeout=3000)
                    if screenshot:
                        image = Path(screenshot)
                        dashboard.locator('#browser-coverage').screenshot(
                            path=str(image.with_stem(image.stem + '-coverage')))

                    # Zánik natívneho workera nesmie ukončiť stránkový ani zberový socket.
                    assert released.evaluate('window.__nativeWorker instanceof Worker'), (
                        'Domovská stránka musí otvárať natívny SockJS/STOMP v dedicated Blob workeri.'
                    )
                    worker_keys = {key for key, socket in tab_sockets(worker_state, old_collector).items()
                                   if worker_pattern.search(key) and socket['state'] == 'connected'}
                    assert worker_keys, 'Bez živej worker session sa izolácia zániku nedá overiť.'
                    released.evaluate('window.__nativeWorker.terminate()')

                    def worker_isolated(state):
                        sockets = tab_sockets(state, old_collector)
                        return (worker_keys <= {key for key, socket in sockets.items() if socket['state'] == 'closed'}
                                and any(not worker_pattern.search(key) and socket['fixtures'] == 0
                                        and socket['subscriptions'] >= 1 and socket['state'] == 'connected'
                                        for key, socket in sockets.items())
                                and any(not worker_pattern.search(key) and socket['fixtures'] >= 1
                                        and socket['state'] == 'connected' for key, socket in sockets.items()))

                    wait_state(worker_isolated, 'Zánik workera smie zavrieť iba jeho socket; stránkový musí ostať', timeout=30)
                    dashboard.wait_for_timeout(1500)
                    settled = tab_sockets(api('/api/state'), old_collector)
                    assert all(settled.get(key, {}).get('state') == 'closed' for key in worker_keys), (
                        'Starý capture nesmie po zániku workera oživiť zatvorený socket.'
                    )
                    assert not [socket for key, socket in settled.items()
                                if worker_pattern.search(key) and socket['state'] == 'connected'], (
                        'Zrušený worker nesmie mať nový živý socket z pôvodného capture.'
                    )
                    # SPA klik používateľa nemusí vyvolať status=loading; ani inú verejnú cestu nesmieme adoptovať.
                    old_sessions = [session for session in mock.ws.sessions if '/native/' not in session['path']]
                    released.evaluate("path => history.pushState({}, '', path)",
                                      '/stavkovanie/' + mock.soccer['seoName'])
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        owned_now = worker.evaluate('fortunaTestHook.state().tabs')
                        if all(tab['tab_id'] != old_collector for tab in owned_now):
                            break
                        dashboard.wait_for_timeout(100)
                    assert all(tab['tab_id'] != old_collector for tab in owned_now), (
                        'Ručná SPA navigácia na inú verejnú cestu musí okamžite odovzdať kartu používateľovi.'
                    )
                    deadline = time.monotonic() + 3
                    while not all(session['closed'].is_set() for session in old_sessions) and time.monotonic() < deadline:
                        dashboard.wait_for_timeout(100)
                    assert all(session['closed'].is_set() for session in old_sessions), (
                        'Odovzdanie SPA karty musí zavrieť iba vlastný zberový WS.'
                    )
                    assert released.evaluate('nativeSocket.readyState') == 1, (
                        'Natívny socket odovzdanej stránky musí zostať živý.'
                    )
                    wait_state(
                        lambda state: collector_id() not in (None, old_collector)
                        and any(socket['state'] == 'connected' and socket['fixtures'] >= 1
                                for socket in tab_sockets(state, collector_id()).values())
                        and any(match['id'] == LIVE_FID and not match['stale'] and match['market_count'] == 41
                                for match in state['matches']),
                        'Po odovzdaní zberovej karty musí náhrada obnoviť LIVE odber aj snímku', timeout=120)
                    released.goto(mock.origin + '/foreign', wait_until='domcontentloaded')
                    dashboard.wait_for_timeout(1200)
                    assert not released.is_closed(), 'Ručná navigácia musí odovzdať kartu používateľovi.'
                    ramped = wait_state(lambda state: state['browser']['stats'].get('ramp_count', 0) >= 1,
                                        'Zdravý backlog musí adaptívne zvýšiť súbežnosť', timeout=150)
                    assert ramped['browser']['stats']['target_tabs'] == 3
                    dashboard.locator('#nav-zapasy').click()
                    dashboard.locator('#match-search').fill('1xn-014')
                    dashboard.wait_for_function("() => document.querySelectorAll('#match-list .pick').length === 1")
                    dashboard.locator('#match-list .pick').click()
                    dashboard.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 80")
                    assert '1706' in dashboard.locator('#detail-stats').inner_text()
                    assert 'BROWSER_REST' in dashboard.locator('#detail-stats').inner_text()
                    if screenshot:
                        dashboard.screenshot(path=screenshot)
                    mock.throttle_next = True
                    throttled = wait_state(lambda state: state['browser']['stats'].get('throttles', 0) >= 1,
                                           '429 musí spustiť brzdu, nie terminálny stop', timeout=30)
                    assert throttled['browser']['state'] == 'RUNNING'
                    assert throttled['browser']['stats'].get('throttle_paused_until') is not None
                    # PREMATCH sa po 0.3.2 sťahuje až po tieri; obnovu dokáže snímka LIVE pre novú session náhrady.
                    detail_requests = lambda: sum(f'/markets/api/v1_0/fixture/{LIVE_FID}/markets' in row['path']
                                                  for row in mock.requests)
                    before_throttle_resume = detail_requests()
                    paused_collector = collector_id()
                    assert paused_collector is not None
                    worker.evaluate('async id => { await chrome.tabs.remove(id); }', paused_collector)
                    dashboard.wait_for_timeout(1800)
                    assert collector_id() is None, 'Náhrada zberovej karty nesmie obísť 429 pauzu.'
                    wait_state(lambda state: detail_requests() > before_throttle_resume
                               and collector_id() not in (None, paused_collector)
                               and state['browser']['state'] == 'RUNNING',
                               'Po Retry-After pauze musí náhrada zberu stiahnuť snímku LIVE', timeout=60)
                    exported = api('/api/export')
                    assert SECRET not in json.dumps([state, golden, comparison, exported])
                    assert pair['token'] not in json.dumps(exported)
                    assert not foreign.is_closed() and foreign.url == mock.origin + '/foreign'
                    ui_stop()
                    wait_state(lambda state: state['browser']['state'] == 'STOPPED', 'Stop')
                    # Zastavený zdroj musí byť neutrálny (mut), nie chybová pilulka pripojenia.
                    dashboard.wait_for_function(
                        "() => { const pill = document.querySelector('#conn-pill');"
                        " return !!pill && pill.textContent === 'zdroj: BROWSER · zastavené'"
                        " && pill.className === 'pill mut'; }", timeout=20000)
                    stopped_pill = dashboard.locator('#browser-state-pill')
                    assert stopped_pill.inner_text() == 'zastavené' and \
                        (stopped_pill.get_attribute('class') or '') == 'pill mut', (
                            'Zastavený zber musí ostať neutrálny (mut), nie chybový.'
                        )
                    assert 'bad' not in (dashboard.locator('#browser-banner').get_attribute('class') or ''), (
                        'Zastavený browser zber musí mať neutrálny banner, nie chybový stav.'
                    )
                    if screenshot:
                        image = Path(screenshot)
                        dashboard.locator('#conn-pill').screenshot(
                            path=str(image.with_stem(image.stem + '-stopped')))
                    dashboard.wait_for_timeout(2500)
                    assert not foreign.is_closed()
                    assert not released.is_closed() and released.url == mock.origin + '/foreign'
                    assert all(match['stale'] for match in api('/api/state')['matches'])
                    owned = [page for page in context.pages if not page.is_closed()
                             and page.url.startswith(mock.origin) and page not in (foreign, released)]
                    assert not owned, 'Stop smie zatvoriť iba vlastné karty; všetky vlastné musí ukončiť.'
                    freshness = api('/api/runs', {'test': 'freshness', 'mode': 'BROWSER',
                                                 'max_matches': 1, 'fixture_ids': [LIVE_FID]})
                    deadline = time.monotonic() + 15
                    while freshness['status'] == 'RUNNING' and time.monotonic() < deadline:
                        dashboard.wait_for_timeout(100)
                        freshness = api('/api/runs/' + freshness['id'])
                    assert freshness['status'] == 'INCONCLUSIVE'
                    assert any(issue['type'] == 'STALE' for issue in freshness['issues']), (
                        'Kontrola aktuálnosti nesmie po Stop vydať PASS na základe starej nemennej snímky.'
                    )

                    # Pomalé lokálne stránky nie sú odmietnutie: automat musí znížiť súbežnosť, nie obísť ochranu.
                    mock.slow_paths.update('/stavkovanie/' + sport['seoName'] for sport in mock.sports
                                           if sport.get('seoName'))
                    ui_start({**settings, 'initial_tabs': 3, 'detail_timeout_sec': 5})
                    reduced = wait_state(lambda state: state['browser']['stats'].get('reduce_count', 0) >= 1
                                         and 0 < state['browser']['stats']['effective_tabs'] <= state['browser']['stats']['target_tabs'],
                                         'Dva timeouty musia znížiť súbežnosť a dashboard nesmie ostať na starých metrikách',
                                         timeout=150)
                    assert reduced['browser']['stats']['target_tabs'] < 3
                    assert reduced['browser']['stats']['timeouts'] >= 2
                    ui_stop()
                    wait_state(lambda state: state['browser']['state'] == 'STOPPED', 'Stop po znížení súbežnosti')
                    mock.slow_paths.clear()

                    # Odmietnutie lokálneho API nie je vyvolané na Fortune. Automat nesmie skúsiť inú cestu.
                    mock.deny_next = True
                    ui_start(settings)
                    wait_state(lambda state: state['browser']['state'] == 'ERROR', '403 musí terminálne zastaviť zber')
                    dashboard.wait_for_timeout(2500)
                    count = len(mock.requests)
                    dashboard.wait_for_timeout(3000)
                    assert len(mock.requests) == count, 'Po 403 nesmú pribúdať natívne požiadavky ani reštarty.'
                    assert not foreign.is_closed()
                    assert not released.is_closed(), 'Nový Start nesmie znovu prevziať odovzdanú kartu.'
                    assert not forbidden, forbidden
                    assert not wire_leaks, 'Citlivé hodnoty sa musia odstrániť už pred odoslaním z rozšírenia.'
                    assert not ingest_failures, 'Príjem natívnych odpovedí nesmie spôsobiť HTTP 500 receivera.'
                    assert not errors, errors
                    print('Fortuna extension Chrome E2E: PASS; 38 športov, automatická navigácia, golden1706/2796, '
                          'LIVE41 zo zberovej karty, cross-origin detail bez preflightu, opakovanie straty tela, '
                          'PREMATCH export, 429 brzda, fixtures/count760 bez chýb, races404 očakávané, catalog-metadata diagnostika, '
                          'zánik workera iba jeho socket, dashboard80riadkov, adaptívne zvýšenie/zníženie, '
                          'Stop/freshness/403/vlastníctvo/sanitizácia; iba localhost')
                finally:
                    context.close()
        finally:
            app.config['VALIDATION_RUNNER'].close()
            server.trigger.pull_trigger(server.close)
            thread.join(timeout=5)
            server.task_dispatcher.shutdown()
            mock.close()
            assert not thread.is_alive(), 'Dashboard E2E sa nezastavil.'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headed', action='store_true')
    parser.add_argument('--collector-only', action='store_true')
    parser.add_argument('--screenshot', help='Uložiť localhost dôkaz veľkého detailu, pokrytia a zastaveného stavu.')
    args = parser.parse_args()
    run(headed=args.headed, screenshot=args.screenshot, collector_only=args.collector_only)


if __name__ == '__main__':
    main()
