"""Regresie skutočného LIVE konštruktora, spoločného HTTP limitu a úplných raw dôkazov."""
from __future__ import annotations

import threading
from urllib.parse import urlsplit

from requests import Timeout

from .source import RunTransport, ValidationSource
from .tests_source import Clock, FakeLive, FakeSession, FID, T0, _fake_sleep, _h2h_market, _routes
from ..fortuna.live import PREFIX_MARKET
from ..fortuna.prematch import DETAIL_PATH, OVERVIEW_PATH
from ..fortuna.tests_live import _FakeConn, _FakeTime

INFO = 'https://ws-offer.ifortuna.sk/stomp/info'


def transport(source, clock, cap=1):
    t = RunTransport(run_id='regression', max_requests=20, reserve=0, requests_per_sec=1,
                     stop=threading.Event(), clock=clock, sleep=_fake_sleep(clock),
                     sample_cap=cap, structure_cap=20)
    source._transport = t
    source._new_http(t, lane='validation-test')
    return t


def test_real_runtime_blocked_handshake_never_opens_socket():
    for status in (403, 429):
        clock = Clock()
        session = FakeSession({INFO + '?t=' + str(int(T0 * 1000)): status}, clock=clock)
        source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
        t = transport(source, clock)
        opened = []
        source._ws_factory = lambda url: opened.append(url)
        runtime = source._new_live(t.http, t, 1)
        runtime._ws_session()
        assert not opened, 'Terminálne odmietnutie info GET nesmie otvoriť WebSocket'
        assert runtime.status()['ws']['counters']['info_failed'] == 1
        assert runtime._session_end_reason, 'Odmietnutie musí mať dôvod, nie anonymný WS výpadok'
        assert t.budget.blocked and t.blocked_status == status
        before = len(session.calls)
        assert t.reference_fetch(FID) is None
        assert len(session.calls) == before
        assert t.failures == 1 and t.retries == 0
        runtime._ws_session()
        assert not opened and len(session.calls) == before, 'Blokovaný rozpočet nesmie skúsiť HTTP ani WS'
        source.close()


def test_real_runtime_handshake_refusal_blocks_references():
    from websocket import WebSocketBadStatusException

    for status in (403, 429):
        clock = Clock()
        session = FakeSession({INFO + '?t=' + str(int(T0 * 1000)): {'websocket': True}}, clock=clock)
        source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
        t = transport(source, clock)

        def refused(_url):
            raise WebSocketBadStatusException('local handshake refusal', status_code=status)

        source._ws_factory = refused
        runtime = source._new_live(t.http, t, 1)
        try:
            runtime._ws_loop()
            assert t.budget.blocked and t.blocked_status == status, 'WS odmietnutie musí blokovať celý online beh.'
            before = len(session.calls)
            assert t.reference_fetch(FID) is None
            assert len(session.calls) == before, 'Po odmietnutí WS nesmie nezávislá referencia skúsiť ďalší REST.'
            assert t.failures == 1 and t.retries == 0
        finally:
            runtime.stop()
            source.close()


def test_transient_info_failure_preserves_websocket_handshake():
    def timeout(_params):
        raise Timeout('offline info GET timeout')

    for failure in (timeout, 500, 503):
        clock = Clock()
        session = FakeSession({INFO + '?t=' + str(int(T0 * 1000)): failure}, clock=clock)
        source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
        t = transport(source, clock)
        conn = _FakeConn(_FakeTime(T0), script=['o', 'c[1000,"offline end"]'])
        source._ws_factory = lambda _url: conn
        runtime = source._new_live(t.http, t, 1)
        runtime._ws_session()
        counters = runtime.status()['ws']['counters']
        assert counters.get('ws_opens', 0) == 1, 'Prechodná chyba info GET nesmie potlačiť WS handshake'
        assert counters['info_failed'] == 1 and conn.closed
        assert t.budget.blocked is None and t.failures == 1 and t.retries == 0
        source.close()


def test_info_and_detail_share_spacing_and_retry_accounting():
    class TimedSession(FakeSession):
        def get(self, url, **kwargs):
            starts.append(clock())
            return super().get(url, **kwargs)

    clock = Clock()
    starts = []
    path = DETAIL_PATH.format(fid=FID)
    session = TimedSession({INFO: {'websocket': True}, path: 503}, clock=clock)
    source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
    t = transport(source, clock)
    t.info_fetch(INFO)
    failed = t.http.get(path, endpoint='detail')
    assert failed.status == 503 and t.budget.blocked is None
    assert t.failures == 1 and t.retries == 0
    assert starts[1] - starts[0] >= 1
    clock.tick(1000)
    session.routes[path] = [_h2h_market(FID, 'm1')]
    assert t.http.get(path, endpoint='detail').ok
    assert t.retries == 1, 'Retry je až ďalší pokus po chybe, nie pôvodná chyba'
    assert t.budget.used == 3
    source.close()


def test_sample_cap_allows_existing_fixture_resnapshot():
    clock = Clock()
    path = DETAIL_PATH.format(fid=FID)
    other = DETAIL_PATH.format(fid='ufo:mtch:other')
    session = FakeSession({path: [_h2h_market(FID, 'm1')], other: []}, clock=clock)
    source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
    t = transport(source, clock)
    assert t.http.get(path, endpoint='detail').ok
    session.routes[path] = [_h2h_market(FID, 'replacement')]
    assert t.http.get(path, endpoint='detail').data[0]['id'] == 'replacement'
    assert t.http.get(other, endpoint='detail').error == 'sample_limit'
    assert len(session.calls) == 2 and t.samples == {FID}
    source.close()


def test_live_raw_retains_fields_empty_deletion_and_fixture_identity():
    clock = Clock()
    source = ValidationSource(clock=clock, sleep=_fake_sleep(clock))
    t = transport(source, clock)
    live = FakeLive(clock)
    live.start()
    market = _h2h_market(FID, 'raw-all')
    market.update(kind='LIVE', syntheticGroupKey='synthetic-1', overview=False,
                  unknownMarketField={'kept': True})
    market['outcomes'][0].update(odds=1.0, name='  A\u00a0 ', specifiers={'line': 2.5},
                                 badges=['badge-1'], unknownOutcomeField=7)
    clock.tick(2)
    live.sync.apply_snapshot(FID, [market], t_req=clock() - .01, t_resp=clock())
    source._capture_live(live, t, stopped=False)
    bundle = source.get(FID)
    raw = next(m for m in bundle['raw'] if m['id'] == 'raw-all')
    outcome = raw['outcomes'][0]
    assert raw['synthetic_group_key'] == 'synthetic-1' and raw['overview'] is False
    assert raw['extra']['unknownMarketField'] == {'kept': True}
    assert outcome['raw_odds'] == 1.0 and outcome['odds'] is None
    assert outcome['raw_name'] == '  A\u00a0 ' and outcome['specifiers'] == {'line': 2.5}
    assert list(outcome['badges']) == ['badge-1'] and outcome['extra']['unknownOutcomeField'] == 7
    identity = bundle['fixture']
    link = bundle['link']
    live.drop()
    source._capture_live(live, t, stopped=True)
    after = source.get(FID)
    assert after['stale'] and after['fixture'] == identity and after['link'] == link
    assert after['fixture']['participants'][0]['id'] == 'p1'
    live.sync.on_session_start('new-session', clock())
    live.sync.on_subscribed(FID, clock())
    clock.tick(2)
    live.sync.apply_snapshot(FID, [], t_req=clock() - .01, t_resp=clock())
    source._capture_live(live, t, stopped=False)
    empty = source.get(FID)
    assert empty['complete_detail'] and empty['markets'] == [] and empty['raw'] == []
    source.close()


def test_elapsed_detail_becomes_stale_without_network():
    clock = Clock()
    session = FakeSession({DETAIL_PATH.format(fid=FID): [_h2h_market(FID, 'm1')]}, clock=clock)
    source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
    source.run_online(fixture_ids=[FID], max_matches=1, max_requests=4, reference_reserve=0)
    assert source.get(FID)['stale'] is False
    before = len(session.calls)
    clock.tick(901)
    assert source.get(FID)['stale'] is True, 'Čerstvosť musí starnúť aj bez ďalšej HTTP odpovede'
    metrics = source.metrics()
    assert metrics['coverage_rates']['fresh_detail_coverage']['numerator'] == 0
    assert metrics['coverage_rates']['discovery_coverage']['percent'] is None
    assert metrics['data_age_sec']['p99'] >= 901
    assert metrics['http']['latency_ms']['p95'] > 0
    assert len(session.calls) == before
    source.close()


def test_batched_overview_is_not_promoted_to_full_detail():
    clock = Clock()
    routes = _routes(8)
    routes[OVERVIEW_PATH] = lambda params: {
        fid: [_h2h_market(fid, fid + '-overview')] for fid in params['fixtureIds'].split(',')}
    session = FakeSession(routes, clock=clock)
    source = ValidationSource(clock=clock, sleep=_fake_sleep(clock), session=session)
    source.run_online(max_matches=3, max_requests=20, reference_reserve=0, overview_batching=True)
    requests = [params['fixtureIds'] for path, params in session.calls if path == OVERVIEW_PATH]
    assert any(',' in ids for ids in requests), 'Tento režim musí naozaj vykonať dávkový overview'
    assert not any('/fixture/' in path for path, _ in session.calls)
    ids = source.metrics()['last_online_ids']
    assert len(ids) == 3
    for fid in ids:
        bundle = source.get(fid)
        assert not bundle['complete_detail'] and bundle['overview_at'] and not bundle['detail_at']
        assert bundle['markets'] and bundle['raw']
    source.close()


def run():
    test_real_runtime_blocked_handshake_never_opens_socket()
    test_real_runtime_handshake_refusal_blocks_references()
    test_transient_info_failure_preserves_websocket_handshake()
    test_info_and_detail_share_spacing_and_retry_accounting()
    test_sample_cap_allows_existing_fixture_resnapshot()
    test_live_raw_retains_fields_empty_deletion_and_fixture_identity()
    test_elapsed_detail_becomes_stale_without_network()
    test_batched_overview_is_not_promoted_to_full_detail()
    print('Fortuna validation transport: 8 bezpečnostných, LIVE, batching a freshness regresií PASS')


if __name__ == '__main__':
    run()
