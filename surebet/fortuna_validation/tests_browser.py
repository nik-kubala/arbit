"""Offline regresie browser režimu, autentifikácie a oddelenia zdrojov."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .web import create_app


def test_browser_pairing_and_explicit_start() -> None:
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        try:
            headers = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
            assert client.post('/api/browser/pair', json={'extension_id': 'a' * 32}).status_code == 403
            paired = client.post('/api/browser/pair', headers=headers,
                                 json={'extension_id': 'a' * 32})
            assert paired.status_code == 200, 'Dashboard musí vedieť bezpečne spárovať browser rozšírenie.'
            pair = paired.get_json()
            assert len(pair['token']) >= 32 and pair['extension_id'] == 'a' * 32
            assert pair['receiver_url'] == 'http://127.0.0.1:8768'
            assert client.post('/api/browser/start', headers=headers,
                               json={'settings': {'max_tabs': 8}}).status_code == 400
            assert client.post('/api/browser/start', headers=headers,
                               json={'confirmed': True, 'settings': {'max_tabs': 33}}).status_code == 400
            started = client.post('/api/browser/start', headers=headers,
                                  json={'confirmed': True, 'settings': {'max_tabs': 8}})
            assert started.status_code in (200, 202)
            state = client.get('/api/state').get_json()
            assert state['mode'] == 'BROWSER' and state['browser']['run_id']
            assert state['browser']['settings']['max_tabs'] == 8
            assert state['matches'] == [], 'Browser režim nesmie vydávať historické HAR za aktuálny zber.'
            assert 'token' not in state['browser']
            sources = client.get('/odds/v1/sources').get_json()
            assert {item['source'] for item in sources} == {'browser-live', 'browser-prematch'}
            changes = client.get('/odds/v1/changes', query_string={
                'bookmaker': 'FortunaSK', 'source': 'browser-live'}).get_json()
            assert changes['health']['usable'] is False, 'Diagnostický Start nesmie automaticky publikovať kurzy scanneru.'
            assert changes['health']['reasons'] and changes['fixtures'] == []
            assert client.post('/api/runs', headers=headers, json={
                'test': 'parser', 'mode': 'LIVE', 'confirm_live': True,
            }).status_code == 409, 'Browser režim nesmie skryto štartovať priamy HTTP/WS scraper.'
            stopped = client.post('/api/browser/stop', headers=headers, json={})
            assert stopped.status_code == 200
            assert client.get('/api/browser/status').get_json()['state'] == 'STOPPED'
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_extension_control_requires_exact_paired_origin() -> None:
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        try:
            headers = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
            response = client.post('/api/browser/pair', headers=headers,
                                   json={'extension_id': 'a' * 32})
            assert response.status_code == 200
            token = response.get_json()['token']
            assert client.post('/api/browser/control').status_code == 403
            assert client.post('/api/browser/control', headers={
                'X-Fortuna-Token': token, 'Origin': 'chrome-extension://' + 'b' * 32,
            }).status_code == 403
            assert client.post('/api/browser/control', headers={'X-Fortuna-Token': token}).status_code == 403
            assert client.post('/api/browser/control', headers={
                'X-Fortuna-Token': 'wrong-token', 'Origin': 'chrome-extension://' + 'a' * 32,
            }).status_code == 403
            accepted = client.post('/api/browser/control', headers={
                'X-Fortuna-Token': token, 'Origin': 'chrome-extension://' + 'a' * 32,
            })
            assert accepted.status_code == 200
            assert accepted.headers['Access-Control-Allow-Origin'] == 'chrome-extension://' + 'a' * 32
            assert accepted.get_json()['action'] == 'idle'
            preflight_headers = {
                'Origin': 'chrome-extension://' + 'a' * 32,
                'Access-Control-Request-Method': 'POST',
                'Access-Control-Request-Headers': 'Content-Type, X-Fortuna-Token',
            }
            assert client.options('/api/browser/ingest', headers=preflight_headers).status_code == 204
            assert client.options('/api/browser/control', headers=preflight_headers).status_code == 204
            assert client.options('/api/browser/ingest', headers={
                **preflight_headers, 'Origin': 'https://attacker.invalid',
            }).status_code == 403
            assert client.options('/api/browser/ingest', headers={
                **preflight_headers, 'Access-Control-Request-Headers': 'Cookie',
            }).status_code == 403
            # Párovanie nesmie oslabiť pôvodnú ochranu iných POST endpointov.
            assert client.post('/api/runs', json={'test': 'parser', 'mode': 'OFFLINE'}, headers={
                'X-Fortuna-Token': token, 'Origin': 'chrome-extension://' + 'a' * 32,
            }).status_code == 403
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_worker_restart_report_is_bound_to_current_start() -> None:
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        csrf = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
        pair = client.post('/api/browser/pair', headers=csrf, json={'extension_id': 'a' * 32}).get_json()
        extension = {'X-Fortuna-Token': pair['token'], 'Origin': 'chrome-extension://' + 'a' * 32}
        try:
            client.post('/api/browser/start', headers=csrf, json={'confirmed': True})
            controller = app.config['BROWSER_CONTROLLER']
            report = {'state': 'ERROR', 'reason': 'worker_restart',
                      'run_id': controller.run_id, 'command_id': controller.command_id}
            stale = client.post('/api/browser/control', headers=extension,
                               query_string={**report, 'command_id': 'previous-start'}).get_json()
            assert stale['action'] == 'start', 'Starý stand-down report nesmie ukončiť novší Start.'
            stopped = client.post('/api/browser/control', headers=extension, query_string=report).get_json()
            assert stopped['action'] == 'stop'
            assert controller.status()['state'] == 'ERROR'
            restarted = client.post('/api/browser/start', headers=csrf, json={'confirmed': True})
            assert restarted.status_code == 200 and controller.run_id != report['run_id']
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_idle_report_for_current_start_ends_run() -> None:
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        csrf = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
        pair = client.post('/api/browser/pair', headers=csrf, json={'extension_id': 'a' * 32}).get_json()
        extension = {'X-Fortuna-Token': pair['token'], 'Origin': 'chrome-extension://' + 'a' * 32}
        try:
            client.post('/api/browser/start', headers=csrf, json={'confirmed': True})
            controller = app.config['BROWSER_CONTROLLER']
            ids = {'run_id': controller.run_id, 'command_id': controller.command_id}
            # Prvý poll po Start ešte nesie predošlý beh; nesmie zrušiť nový Start.
            before = client.post('/api/browser/control', headers=extension, query_string={
                'state': 'READY', 'run_id': 'previous-run', 'command_id': 'previous-start'}).get_json()
            assert before['action'] == 'start'
            running = client.post('/api/browser/control', headers=extension,
                                  query_string={**ids, 'state': 'RUNNING'}).get_json()
            assert running['action'] == 'start' and controller.status()['state'] == 'STARTING'
            # Reštart Chrome vymaže storage.session: rozšírenie je READY s už spotrebovaným Start.
            idle = client.post('/api/browser/control', headers=extension,
                               query_string={**ids, 'state': 'READY', 'reason': ''}).get_json()
            assert idle['action'] == 'stop', 'Beh, ktorý rozšírenie už nevedie, nesmie ostať RUNNING.'
            status = controller.status()
            assert status['state'] == 'ERROR' and status['terminal_reason'] == 'extension_restarted'
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_acknowledged_detach_preserves_local_stop_reason() -> None:
    from .browser_source import BrowserController
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: 1000.0)
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        try:
            ack = controller.ingest({
                'protocol': 2, 'receiver_epoch': controller.epoch,
                'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
                'source': {'tab_id': 10, 'generation': 1, 'path': '/'},
                'messages': [{'seq': 1, 'type': 'attached', 'at': 1000.0},
                             {'seq': 2, 'type': 'scheduler', 'at': 1000.0,
                              'stats': {'terminal_reason': 'user_stop', 'http_requests': 7}},
                             {'seq': 3, 'type': 'detached', 'at': 1000.0}],
            })
            assert ack['status'] == 'invalidated' and ack['ack'] == 3 and ack['reason'] == 'detached'
            status = controller.status()
            assert status['state'] == 'STOPPED' and status['terminal_reason'] == 'user_stop'
            assert status['stats']['http_requests'] == 7
        finally:
            controller.close()


def test_capture_protocol_ack_binds_source_identity() -> None:
    from ..fortuna_feed.receiver import Receiver
    receiver = Receiver(clock=lambda: 1000.0)
    payload = {
        'protocol': 2, 'receiver_epoch': 'epoch',
        'client': {'instance_id': 'client-one'}, 'run_id': 'run-one',
        'source': {'tab_id': 10, 'generation': 1, 'path': '/stavkovanie/test'},
        'messages': [{'seq': 1, 'type': 'attached', 'at': 1000.0}],
    }
    try:
        ack = receiver.ingest(payload)
    except ValueError:
        ack = {}
    assert ack.get('ack') == 1, 'Receiver musí prijať verziovaný capture protokol 2.'
    assert (ack['client_instance'], ack['run_id'], ack['tab_id'], ack['generation']) == (
        'client-one', 'run-one', 10, 1)
    assert receiver.ingest(payload)['ack'] == 1


def test_unhandled_rest_keeps_ingest_and_later_detail_working() -> None:
    from ..fortuna_feed.tests import Flow, _market
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        controller = app.config['BROWSER_CONTROLLER']
        csrf = {'X-Validation-Token': app.config['VALIDATION_TOKEN']}
        pair = client.post('/api/browser/pair', headers=csrf, json={'extension_id': 'a' * 32}).get_json()
        extension = {'X-Fortuna-Token': pair['token'], 'Origin': 'chrome-extension://' + 'a' * 32}
        try:
            assert client.post('/api/browser/start', headers=csrf,
                               json={'confirmed': True}).status_code == 200
            at = controller.clock()
            flow = Flow(at=at).add('attached')
            for _ in range(2):
                flow.add('rest', url_path='/offer/structure/api/v1_0/catalog-metadata', status=200,
                         request_started_at=at, request_finished_at=at,
                         body={'native_metadata': ['not-a-fixture']})
            envelope = {'protocol': 2, 'receiver_epoch': controller.epoch,
                        'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
                        'source': {'tab_id': 10, 'generation': 1, 'path': '/'}}
            payload = {**envelope, 'messages': flow.messages}
            response = client.post('/api/browser/ingest', headers=extension, json=payload)
            assert response.status_code == 200, 'Nezaradená verejná REST cesta nesmie zablokovať ingest.'
            assert response.get_json()['ack'] == 3 and response.get_json()['status'] == 'ok'
            assert client.post('/api/browser/ingest', headers=extension, json=payload).get_json()['ack'] == 3
            rows = client.get('/api/results').get_json()['items']
            diagnostics = [row for row in rows if row['raw'].get('code') == 'rest_unhandled']
            assert len(diagnostics) == 1, 'Rovnaká cesta aj opakované doručenie majú iba jednu diagnostiku.'
            assert 'catalog-metadata' in diagnostics[0]['actual']
            assert client.get('/api/state').get_json()['matches'] == []

            following = Flow(at=at, after=flow.seq).matches(kind='PREMATCH')
            following.detail('ufo:mtch:aa', [_market('mid-after', kind='PREMATCH')], at, at)
            response = client.post('/api/browser/ingest', headers=extension,
                                   json={**envelope, 'messages': following.messages})
            assert response.status_code == 200 and response.get_json()['ack'] == 5
            detail = client.get('/api/matches/ufo:mtch:aa').get_json()
            assert detail['complete_detail'] and not detail['stale']
            assert [(market['id'], [outcome['id'] for outcome in market['outcomes']])
                    for market in detail['markets']] == [('mid-after', ['mid-after-1', 'mid-after-2'])]
            assert [outcome['odds'] for outcome in detail['markets'][0]['outcomes']] == [1.95, 2.10]
            assert controller.active
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_duplicate_capture_cannot_rewind_dashboard_metrics() -> None:
    from .browser_source import BrowserController
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: 1000.0)
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        envelope = {'protocol': 2, 'receiver_epoch': controller.epoch,
                    'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
                    'source': {'tab_id': 10, 'generation': 1, 'path': '/stavkovanie/test'}}
        initial = [{'seq': 1, 'type': 'attached', 'at': 1000.0},
                   {'seq': 2, 'type': 'scheduler', 'at': 1000.0,
                    'stats': {'http_requests': 10}, 'owned_tabs': []}]
        controller.ingest({**envelope, 'messages': initial})
        controller.ingest({**envelope, 'messages': [
            {'seq': 3, 'type': 'scheduler', 'at': 1000.0,
             'stats': {'http_requests': 20}, 'owned_tabs': []},
        ]})
        controller.ingest({**envelope, 'messages': initial})
        assert controller.status()['stats']['http_requests'] == 20, (
            'Opätovné doručenie ACK-stratenej dávky nesmie prepísať novšie metriky dashboardu.'
        )
        controller.close()


def test_sequence_gap_cannot_ack_missing_data_or_publish_scheduler_state() -> None:
    from .browser_source import BrowserController
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: 1000.0)
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        ack = controller.ingest({
            'protocol': 2, 'receiver_epoch': controller.epoch,
            'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
            'source': {'tab_id': 10, 'generation': 1, 'path': '/stavkovanie/test'},
            'messages': [{'seq': 1, 'type': 'attached', 'at': 1000.0},
                         {'seq': 3, 'type': 'scheduler', 'at': 1000.0,
                          'stats': {'http_requests': 999}, 'owned_tabs': []}],
        })
        assert ack['ack'] == 1, 'ACK nesmie predstierať prijatie chýbajúceho seq=2.'
        assert ack['status'] == 'gap'
        assert controller.status()['state'] == 'ERROR'
        assert controller.status()['stats'] == {}, 'Neprijatý scheduler nesmie obnoviť zdravý RUNNING stav.'
        controller.close()


def test_explicit_capture_loss_stops_and_exports_unverified_issue() -> None:
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        controller = app.config['BROWSER_CONTROLLER']
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        try:
            ack = controller.ingest({
                'protocol': 2, 'receiver_epoch': controller.epoch,
                'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
                'source': {'tab_id': 10, 'generation': 1, 'path': '/stavkovanie/test'},
                'messages': [{'seq': 1, 'type': 'attached', 'at': 1000.0},
                             {'seq': 2, 'type': 'capture_gap', 'at': 1000.0, 'count': 1}],
            })
            assert ack['status'] == 'invalidated'
            assert controller.status()['state'] == 'ERROR', 'Výslovná strata capture musí ukončiť plánovanie.'
            rows = app.test_client().get('/api/results').get_json()['items']
            assert any(row['type'] == 'INCOMPLETE_SNAPSHOT' and row['status'] == 'INCONCLUSIVE'
                       and row['reference_source'] == 'UNVERIFIED' and row['raw'].get('code') == 'capture_gap'
                       for row in rows), 'Strata kontinuity nie je overenie cien voči REST referencii.'
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_native_snapshot_preserves_golden_and_pair_identity() -> None:
    from .browser_source import BrowserController
    from .tests_compare import BIG, load_raw
    from .tests_source import T0, _fixture
    fid = BIG[1]
    fixture = {**_fixture(fid, 'test', 'Golden A - Golden B'), 'totalMarketCount': BIG[2]}
    raw = load_raw(BIG[0])
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: T0)
        controller.pair('a' * 32)
        controller.start({'confirmed': True, 'settings': {'max_tabs': 1}})
        messages = [
            {'type': 'attached'},
            {'type': 'rest', 'url_path': '/offer/structure/api/v1_0/tournament/test/matches',
             'body': {'tournament': {'id': fixture['tournamentId'], 'name': 'Golden liga',
                                    'sportId': fixture['sportId']}, 'fixtures': [fixture]}},
            {'type': 'rest', 'url_path': f'/offer/markets/api/v1_0/fixture/{fid}/markets', 'body': raw},
        ]
        payload = {'protocol': 2, 'receiver_epoch': controller.epoch, 'client': {'instance_id': 'golden'},
                   'run_id': controller.run_id, 'source': {'tab_id': 1, 'generation': 1, 'path': '/'},
                   'messages': [{**message, 'seq': index, 'at': T0, 'status': 200,
                                 'request_id': f'req-{index}', 'request_started_at': T0 - 0.1,
                                 'request_finished_at': T0} for index, message in enumerate(messages, 1)]}
        controller.ingest(payload)
        actual = controller.source.get(fid)
        assert len(actual['markets']) == 1706 and len(actual['raw']) == 1706
        assert sum(len(market['outcomes']) for market in actual['markets']) == 2796
        comparison = controller.source.comparison(fid)
        assert comparison['verification'] == 'BROWSER_REST'
        assert comparison['reference']['source'] == 'BROWSER_REST'
        assert comparison['actual']['issues']['parser']['invalid_odds'] == 4, (
            'Nemenné porovnanie musí zachovať aj diagnostiku štyroch chybných raw kurzov 1.0.'
        )
        # Čitateľ dostane nezávislé kópie; neskoršia mutácia raw/current bundle nepokazí dôkazový pár.
        comparison['actual']['raw'][0]['name'] = 'MUTATED'
        comparison['reference']['markets'][0]['name'] = 'MUTATED'
        again = controller.source.comparison(fid)
        assert again['actual']['raw'][0].get('name') != 'MUTATED'
        assert again['reference']['markets'][0].get('name') != 'MUTATED'
        later_fixture = {**fixture, 'name': 'Neskoršie C - Neskoršie D'}
        controller.ingest({**payload, 'messages': [{
            **payload['messages'][1], 'seq': 4, 'request_id': 'later-structure',
            'body': {'tournament': {'id': fixture['tournamentId'], 'sportId': fixture['sportId']},
                     'fixtures': [later_fixture]},
        }]})
        assert controller.source.get(fid)['fixture']['name'] == later_fixture['name']
        assert controller.source.comparison(fid)['actual']['fixture']['name'] == fixture['name'], (
            'Dôkazový pár nesmie dediť mená ani orientáciu z neskoršieho stavu zápasu.'
        )
        controller.stop()
        assert controller.source.get(fid)['stale'] is True
        controller.close()


def test_browser_compare_honors_explicit_independent_reference() -> None:
    import time
    from ..fortuna_feed.tests import Flow, _fixture, _market, _source
    fid = 'ufo:mtch:aa'
    stamp = time.time() - 1
    with TemporaryDirectory() as directory:
        app = create_app(storage=Path(directory))
        client = app.test_client()
        controller = app.config['BROWSER_CONTROLLER']
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        flow = Flow(_source(run=controller.run_id), at=stamp).add('attached').matches(kind='PREMATCH')
        flow.detail(fid, [_market('mid-1', kind='PREMATCH')], stamp + 0.1, stamp + 0.2, at=stamp + 0.3)
        try:
            flow.ingest(controller.receiver.hub)
            assert client.get(f'/api/compare/{fid}').get_json()['verification'] == 'BROWSER_REST'
            uploaded = client.post('/api/reference', headers={
                'X-Validation-Token': app.config['VALIDATION_TOKEN'],
            }, json={'fixture_id': fid, 'payload': {
                'source': 'INDEPENDENT_REST', 'fixture_id': fid, 'captured_at': stamp + 0.2,
                'fixture': _fixture(kind='PREMATCH'),
                'markets': [_market('mid-1', odds=(2.20, 2.10), kind='PREMATCH')],
            }})
            assert uploaded.status_code == 200
            comparison = client.get(f'/api/compare/{fid}').get_json()
            assert comparison['verification'] == 'INDEPENDENT_REST', (
                'Výslovne importovaná referencia nesmie byť v Compare ignorovaná v prospech natívneho capture páru.'
            )
            difference = next(item for item in comparison['issues'] if item['type'] == 'WRONG_ODDS')
            assert difference['status'] == 'FAIL' and difference['outcome_id'] == 'mid-1-1'
            assert difference['actual'] == 1.95 and difference['expected'] == 2.20
            assert difference['reference_source'] == 'INDEPENDENT_REST'
        finally:
            app.config['VALIDATION_RUNNER'].close()


def test_live_runner_does_not_compare_current_delete_to_old_rest() -> None:
    from ..fortuna_feed.tests import Clock, Flow, _market, _source
    from .browser_source import BrowserController
    from .runner import ValidationRunner
    from .tests_runner import finish
    clock = Clock(1000.0)
    fid = 'ufo:mtch:aa'
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=clock)
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        runner = ValidationRunner(controller.source, Path(directory) / 'runs')
        runner.browser = controller
        flow = Flow(_source(run=controller.run_id), at=1000.0)
        flow.add('attached').connect().matches(totalMarketCount=2).subscribe(fid, at=1000.1)
        flow.detail(fid, [_market('mid-1'), _market('mid-2')], 1000.2, 1000.3, at=1000.4)
        flow.ws_market(fid, {'operation': 'DELETE', 'id': 'mid-2'}, at=1001.0)
        clock.set(1001.1)
        try:
            controller.ingest({
                'protocol': 2, 'receiver_epoch': controller.epoch,
                'client': {'instance_id': flow.source['client_instance']}, 'run_id': controller.run_id,
                'source': {key: flow.source[key] for key in ('tab_id', 'generation', 'path')},
                'messages': flow.messages,
            })
            current = controller.source.get(fid)
            assert [market['id'] for market in current['markets']] == ['mid-1'] and not current['stale']
            config = {'mode': 'BROWSER', 'max_matches': 1, 'fixture_ids': [fid]}
            for test in ('freshness', 'websocket'):
                checked = finish(runner, {**config, 'test': test})
                assert not any(item['type'] in ('MISSING_MARKET', 'WRONG_ODDS') for item in checked['issues']), (
                    'Legitímny WS DELETE nie je chýbajúci parserový trh zo staršej REST snímky.', checked)
            # Živý socket ostáva aktuálny aj bez zmeny ceny; polling metrík nesmie ignorovať heartbeat.
            for stamp in (1010.0, 1020.0, 1030.0, 1040.0):
                flow = Flow(flow.source, at=stamp, after=flow.seq).heartbeat()
                clock.set(stamp)
                controller.ingest({
                    'protocol': 2, 'receiver_epoch': controller.epoch,
                    'client': {'instance_id': flow.source['client_instance']}, 'run_id': controller.run_id,
                    'source': {key: flow.source[key] for key in ('tab_id', 'generation', 'path')},
                    'messages': flow.messages,
                })
                controller.source.metrics()
                assert not controller.source.get(fid)['stale'], 'Heartbeat zdravého socketu nie je zmrazený kurz.'
            controller.stop()
            stopped = finish(runner, {**config, 'test': 'freshness'})
            assert stopped['status'] == 'INCONCLUSIVE'
            assert any(item['type'] == 'STALE' for item in stopped['issues']), stopped
        finally:
            runner.close()


def test_public_targets_skip_match_details() -> None:
    from .browser_source import BrowserController, public_url
    from ..fortuna_feed.tests import Flow, _source
    from .tests_source import _fixture
    origin = 'https://www.ifortuna.sk'
    for url in (origin + '/prihlasenie', origin + '/stavkovanie/hokej?sid=secret',
                origin + '/stavkovanie/hokej#secret', origin + '/stavkovanie/%2e%2e/ucet',
                'https://www.ifortuna.sk.attacker.invalid/stavkovanie/hokej',
                origin + '/stavkovanie/hokej?filter=all&filter=live',
                origin + '/stavkovanie/login', origin + '/stavkovanie/ucet',
                origin + '/stavkovanie/null/null', origin + '/stavkovanie/hokej/undefined',
                origin + '/stavkovanie/statistiky'):
        assert public_url(url) is None, url
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory))
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        fixtures = [_fixture(f'ufo:mtch:{i}', 't', f'A{i} - B{i}') for i in range(3)]
        flow = Flow(_source(run=controller.run_id), at=controller.clock()).add('attached')
        flow.add('links', hrefs=[origin + f'/stavkovanie/hokej/c/tl/a{i}-b{i}' for i in range(3)])
        flow.add('rest', url_path='/offer/structure/api/v1_0/tournament/t/matches', status=200,
                 body={'tournament': {'id': 't', 'sportId': fixtures[0]['sportId']}, 'fixtures': fixtures})
        flow.ingest(controller.receiver.hub)
        targets = controller.targets()
        assert not any(target['kind'] == 'detail' for target in targets)
        assert not any(len(target['url'].split('?', 1)[0].rstrip('/').split('/')[3:]) == 5
                       for target in targets), 'Navigácia nesmie otvárať detaily zápasov.'
        controller.close()


def test_throttle_429_keeps_run_but_403_stops() -> None:
    from .browser_source import BrowserController
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: 1000.0)
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        envelope = {'protocol': 2, 'receiver_epoch': controller.epoch,
                    'client': {'instance_id': 'client-one'}, 'run_id': controller.run_id,
                    'source': {'tab_id': 10, 'generation': 1, 'path': '/'}}
        try:
            controller.ingest({**envelope, 'messages': [
                {'seq': 1, 'type': 'attached', 'at': 1000.0},
                {'seq': 2, 'type': 'rest_error', 'at': 1000.0, 'status': 429,
                 'url_path': '/offer/markets/api/v1_0/fixture/ufo:mtch:aa/markets', 'code': 'http_status'},
                {'seq': 3, 'type': 'ws_error', 'at': 1000.0, 'code': 'throttled', 'status': 429},
            ]})
            assert controller.active, '429 je iba brzda, aj pri odmietnutom WS handshake.'
            controller.ingest({**envelope, 'messages': [
                {'seq': 4, 'type': 'rest_error', 'at': 1000.0, 'status': 403,
                 'url_path': '/offer/markets/api/v1_0/fixture/ufo:mtch:aa/markets', 'code': 'http_status'},
            ]})
            assert controller.status()['state'] == 'ERROR'
        finally:
            controller.close()


def test_control_carries_collector_plan() -> None:
    from ..fortuna_feed.tests import Flow, _source
    from .browser_source import BrowserController
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory))
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        try:
            flow = Flow(_source(run=controller.run_id), at=controller.clock()).add('attached').matches()
            flow.ingest(controller.receiver.hub)
            assert '/topic/offer/sk/market.ufo:mtch:aa' in controller.control()['collector']['topics']
        finally:
            controller.close()


def test_unseen_extension_cannot_leave_start_pending_forever() -> None:
    from .browser_source import BrowserController
    now = [1000.0]
    with TemporaryDirectory() as directory:
        controller = BrowserController(Path(directory), clock=lambda: now[0])
        controller.pair('a' * 32)
        controller.start({'confirmed': True})
        now[0] += 16
        assert controller.status()['state'] == 'ERROR'
        assert controller.control()['action'] == 'stop', 'Oneskorené spojenie nesmie potichu obnoviť starý Start.'
        controller.close()


def test_scanner_export_requires_individual_live_confirmation() -> None:
    """Bez výslovného povolenia (a mimo aktívneho behu) je zdroj pre scanner nepoužiteľný."""
    from ..bookmakers.fortuna.tests_hub import Wire
    from ..fortuna_feed.hub import FeedHub
    from ..fortuna_feed.tests import Clock, Flow, _market, _source
    clock = Clock(1000.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=1000.0).connect(at=1000.0)
    flow.matches(at=1000.0).subscribe("ufo:mtch:aa", at=999.0)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 1000.0, 1000.0, at=1000.0)
    flow.matches("ufo:mtch:p1", kind="PREMATCH", startDatetime=8200000)
    flow.detail("ufo:mtch:p1", [_market("p", "ufo:mtch:p1", kind="PREMATCH")], 1000.0, 1000.0, at=1000.0)
    flow.ingest(hub)
    closed = Wire(hub, clock, gate=lambda: ("diagnostic_only: Export pre scanner nie je výslovne zapnutý.",))
    events, report = closed.export_events(live=True, now=1000.0)
    assert events == [] and report.sources[0]["usable"] is False
    assert report.fixture_rejections["source_unusable"] >= 1
    assert not closed.export_events(live=False, now=1000.0)[0]
    # výslovne otvorená brána: LIVE aj PREMATCH idú do scannera, ale každý len vo svojom režime
    opened = Wire(hub, clock)
    assert [event.id for event in opened.export_events(live=True, now=1000.0)[0]] == ["FortunaSK:ufo:mtch:aa"]
    assert [event.id for event in opened.export_events(live=False, now=1000.0)[0]] == ["FortunaSK:ufo:mtch:p1"]
    # zneplatnený hub nesmie potvrdiť nič, ani s otvorenou bránou
    hub.invalidate("odmietnuté rozšírením")
    events, report = opened.export_events(live=True, now=1000.0)
    assert events == [] and report.fixture_rejections["source_unusable"] >= 1
    assert opened.export_events(live=False, now=1000.0)[0] == []


def test_prematch_freshness_uses_collector_tiers() -> None:
    from ..fortuna_feed.tests import Clock, Flow, _market, _source
    from .browser_source import BrowserController
    for hours, limit in ((48, 3600), (12, 1200), (3, 360), (0.5, 120)):
        clock = Clock(1794740000.0)
        captured_at = clock()
        fid = 'ufo:mtch:aa'
        with TemporaryDirectory() as directory:
            controller = BrowserController(Path(directory), clock=clock)
            controller.pair('a' * 32)
            controller.start({'confirmed': True})
            try:
                flow = Flow(_source(run=controller.run_id), at=clock()).add('attached')
                flow.matches(fid, kind='PREMATCH', startDatetime=int((captured_at + hours * 3600) * 1000))
                flow.detail(fid, [_market('m1', fid, kind='PREMATCH')], captured_at, captured_at)
                flow.ingest(controller.receiver.hub)
                assert controller.source.get(fid)['stale'] is False
                clock.set(captured_at + limit)
                assert controller.source.get(fid)['stale'] is False, (
                    f'{hours} h: detail je platný až po hranicu 2× tieru.'
                )
                clock.set(captured_at + limit + 0.01)
                assert controller.source.get(fid)['stale'] is True
                assert controller.source.matches()[0]['stale'] is True
                renewed = Flow(_source(run=controller.run_id), at=clock(), after=flow.seq)
                renewed.detail(fid, [_market('m1', fid, kind='PREMATCH')], clock(), clock())
                renewed.ingest(controller.receiver.hub)
                assert controller.source.get(fid)['stale'] is False, 'Až nový detail obnoví čerstvosť.'
            finally:
                controller.close()


def run() -> None:
    tests = [test_browser_pairing_and_explicit_start,
             test_extension_control_requires_exact_paired_origin,
             test_worker_restart_report_is_bound_to_current_start,
             test_idle_report_for_current_start_ends_run,
             test_acknowledged_detach_preserves_local_stop_reason,
             test_capture_protocol_ack_binds_source_identity,
             test_unhandled_rest_keeps_ingest_and_later_detail_working,
             test_duplicate_capture_cannot_rewind_dashboard_metrics,
             test_sequence_gap_cannot_ack_missing_data_or_publish_scheduler_state,
             test_explicit_capture_loss_stops_and_exports_unverified_issue,
             test_native_snapshot_preserves_golden_and_pair_identity,
             test_browser_compare_honors_explicit_independent_reference,
             test_live_runner_does_not_compare_current_delete_to_old_rest,
             test_public_targets_skip_match_details,
             test_throttle_429_keeps_run_but_403_stops,
             test_control_carries_collector_plan,
             test_unseen_extension_cannot_leave_start_pending_forever,
             test_prematch_freshness_uses_collector_tiers,
             test_scanner_export_requires_individual_live_confirmation]
    for test in tests:
        test()
    print(f'OK: fortuna_validation browser – {len(tests)} testov')


if __name__ == '__main__':
    run()
