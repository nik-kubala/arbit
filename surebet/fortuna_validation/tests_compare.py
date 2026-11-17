"""Offline regresie pre nezávislú referenciu a porovnanie (bez siete).

    python -m surebet.fortuna_validation.tests_compare

Vstupy: lokálne fixtures Fortuny (surebet/fortuna/fixtures) + syntetické HAR/DOM vzorky.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from ..fortuna.parse import parse_fixture, parse_markets
from . import browser_compare
from .compare import ISSUE_EXTRA_KEYS, ISSUE_KEYS, compare_snapshot
from .reference import (CANONICAL_MARKET_KEYS, CANONICAL_OUTCOME_KEYS, REFERENCE_SOURCES, SNAPSHOT_KEYS,
                        import_reference, reference_snapshot, sanitize)

ROOT = Path(__file__).resolve().parents[2]
FIX = Path(__file__).resolve().parent.parent / 'fortuna' / 'fixtures'
T = 1794481466.231
BIG = ('detail_1xn-014.json.gz', 'ufo:mtch:1xn-014', 1706, 2796)
SMALL = ('detail_1xn-022.json', 'ufo:mtch:1xn-022', 166, 418)
LIVE = ('detail_live_1xn-28z.json', 'ufo:mtch:1xn-28z', 26, 57)
ISSUE_KEYS_ALL = set(ISSUE_KEYS) | set(ISSUE_EXTRA_KEYS)


def load_raw(name: str):
    path = FIX / name
    if path.suffix == '.gz':
        with gzip.open(path, 'rt', encoding='utf-8') as handle:
            return json.load(handle)
    return json.loads(path.read_text(encoding='utf-8'))


def fixture_record(fid: str) -> dict | None:
    for name in ('structure_tournament_matches.json', 'live_tournament_matches.json'):
        data = load_raw(name)
        blocks = (data.get('matches') or {}).values() if 'matches' in data else data.values()
        for block in blocks:
            for raw in (block or {}).get('fixtures', []):
                if raw.get('id') == fid:
                    return raw
    return None


def fixture_dict(fid: str, *, raw: dict | None = None) -> dict:
    record = raw or fixture_record(fid) or {
        'id': fid, 'name': 'Demo zápas', 'startDatetime': 1794480000000,
        'participants': [{'id': 'ufo:team:demo-h', 'name': 'Domáci', 'type': 'HOME'},
                         {'id': 'ufo:team:demo-a', 'name': 'Hostia', 'type': 'AWAY'}]}
    return asdict(parse_fixture(record, 'REST', T))


def bundle(fid: str, raw, *, at: float = T, markets=None, issues=None, complete_detail: bool = True,
           fixture: dict | None = None, **overrides) -> dict:
    parsed, found = parse_markets(raw, 'REST', 'detail', at, fid)
    value = {'id': fid, 'fixture': fixture if fixture is not None else fixture_dict(fid),
             'sport_name': 'Hokej', 'league': 'NHL', 'category_name': 'USA',
             'link': 'https://www.ifortuna.sk/stavkovanie/hokej/usa-2/nhl/demo',
             'markets': [asdict(m) for m in parsed] if markets is None else markets,
             'issues': issues if issues is not None else found.as_dict(),
             'detail_at': at if complete_detail else None, 'overview_at': None, 'ws_at': None,
             'source': 'HAR', 'complete_detail': complete_detail, 'stale': False, 'raw': None,
             'reference_raw': raw, 'reference_at': at, 'reference_source': 'LOCAL_HAR'}
    value.update(overrides)
    return value


def reference(raw, fid: str, *, at: float | None = T, source: str = 'LOCAL_HAR', fixture: dict | None = None) -> dict:
    return reference_snapshot(raw, source=source, captured_at=at, fixture_id=fid, fixture=fixture)


def of_type(issues, kind: str):
    return [issue for issue in issues if issue['type'] == kind]


def with_field(issues, field: str):
    return [issue for issue in issues if issue.get('field') == field]


def jsonable(value):
    return json.loads(json.dumps(value))


def market_with_line(actual: dict) -> dict:
    return next(market for market in actual['markets'] if market['params'].get('line') is not None)


def safe(call, exception=ValueError):
    try:
        call()
    except exception:
        return True
    return False


def test_sanitize_removes_sensitive_headers_queries_and_tokens():
    payload = {'Cookie': 'session=SECRET1',
               'URL': 'https://api.ifortuna.sk/offer/markets?fixtureId=ufo%3Amtch%3A1x&token=SECRET3&apikey=SECRET4&timeFilter=all',
               'Authorization': 'Bearer SECRET2',
               'headers': {'accept': 'application/json', 'X-Api-Key': 'SECRET8',
                           'user-name': '11111111-2222-3333-4444-555555555555'},
               'nested': [{'set-cookie': 'SECRET5', 'password': 'SECRET6', 'ok': 1}],
               'jwt': 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.SECRET10',
               'note': 'Authorization: Bearer SECRET9'}
    out = sanitize(payload)
    blob = json.dumps(out, ensure_ascii=False, allow_nan=False)
    for secret in ('SECRET1', 'SECRET2', 'SECRET3', 'SECRET4', 'SECRET5', 'SECRET6', 'SECRET8', 'SECRET9',
                   'SECRET10', '555555555555'):
        assert secret not in blob, (secret, blob)
    assert 'fixtureId=ufo%3Amtch%3A1x' in out['URL'] and 'timeFilter=all' in out['URL']
    assert out['headers']['accept'] == 'application/json'
    assert out['nested'][0]['ok'] == 1
    assert payload['Cookie'] == 'session=SECRET1' and payload['note'].endswith('SECRET9')


def test_sanitize_is_json_safe_bounded_and_copies():
    payload = {'bytes': b'{"note": "ok"}', 'nan': float('nan'), 'inf': float('inf'), 'none': None,
               'tuple': (1, 2), 'set': {'b', 'a'}, 'big': 'x' * 5000, 'many': list(range(300)), 'flag': True}
    out = sanitize(payload)
    blob = json.dumps(out, ensure_ascii=False, allow_nan=False)
    assert '"none": null' in blob and out['nan'] is None and out['inf'] is None
    assert out['tuple'] == [1, 2] and sorted(out['set']) == ['a', 'b'] and out['flag'] is True
    assert set(out) == set(payload) and isinstance(out['bytes'], str)
    small = sanitize(payload, max_string=100, max_items=10)
    assert len(small['big']) <= 110 and len(small['many']) <= 11
    assert payload['bytes'] == b'{"note": "ok"}' and payload['many'][-1] == 299


def test_projection_matches_documented_parser_semantics():
    for name, fid, market_count, outcome_count in (BIG, SMALL, LIVE):
        raw = load_raw(name)
        snapshot = reference(raw, fid)
        parsed, _ = parse_markets(raw, 'REST', 'detail', T, fid)
        assert set(snapshot) == set(SNAPSHOT_KEYS), name
        assert len(snapshot['markets']) == market_count == len(parsed), (name, len(snapshot['markets']))
        assert sum(len(m['outcomes']) for m in snapshot['markets']) == outcome_count, name
        assert snapshot['errors'] == [], (name, snapshot['errors'][:2])
        assert set(snapshot['markets'][0]) == set(CANONICAL_MARKET_KEYS), name
        assert set(snapshot['markets'][0]['outcomes'][0]) == set(CANONICAL_OUTCOME_KEYS), name
        by_id = {market['id']: market for market in snapshot['markets']}
        assert len(by_id) == market_count and None not in by_id, name
        for market in parsed:
            ref = by_id[market.id]
            assert ref['nameClean'] == market.name and ref['name'] == market.raw_name, (name, market.id)
            assert ref['marketTypeId'] == market.market_type_id
            assert ref['marketTypeNameClean'] == market.market_type_name
            assert ref['kind'] == market.kind and ref['variant'] == market.variant
            assert ref['syntheticGroupKey'] == market.synthetic_group_key
            assert ref['overview'] == market.overview and ref['order'] == market.order
            assert jsonable(ref['specifiers']) == jsonable(market.specifiers)
            assert ref['line'] == market.params.get('line')
            outcomes = {outcome['id']: outcome for outcome in ref['outcomes']}
            assert len(outcomes) == len(market.outcomes)
            for outcome in market.outcomes:
                ref_o = outcomes[outcome.id]
                assert ref_o['nameClean'] == outcome.name and ref_o['name'] == outcome.raw_name
                assert ref_o['longNameClean'] == outcome.long_name
                assert ref_o['oddsValue'] == outcome.odds and ref_o['odds'] == outcome.raw_odds
                assert ref_o['displayType'] == outcome.display_type
                assert ref_o['optionTypeId'] == outcome.option_type_id
                assert jsonable(ref_o['specifiers']) == jsonable(outcome.specifiers)
                assert ref_o['line'] == outcome.params.get('line')
                assert ref_o['handicap'] == outcome.params.get('handicap')
                assert ref_o['marketId'] == outcome.market_id
    raw = load_raw(BIG[0])
    snapshot = reference(raw, BIG[1])
    assert snapshot['markets'][0]['captured'] == sorted(raw[0].keys())
    assert 'name' in snapshot['markets'][0]['captured']


def test_snapshot_shapes_errors_and_idempotence():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    mapping = {fid: raw[:7], 'ufo:mtch:other': raw[7:9]}
    assert len(reference(mapping, fid, source='INDEPENDENT_REST')['markets']) == 7
    unknown = reference(mapping, 'ufo:mtch:missing', source='INDEPENDENT_REST')
    assert unknown['markets'] == [] and unknown['errors']
    foreign = [dict(raw[0], fixtureId='ufo:mtch:foreign')] + raw[1:3]
    snapshot = reference(foreign, fid)
    assert len(snapshot['markets']) == 2
    assert any(error['kind'] == 'foreign_fixture' and error['raw']['id'] == raw[0]['id'] for error in snapshot['errors'])
    idless = reference([dict(raw[0], id=None), 'nonsense', 5], fid)
    assert idless['markets'][0]['id'] is None and len(idless['markets']) == 1
    assert {error['kind'] for error in idless['errors']} == {'missing_id', 'invalid_item'}
    empty = reference([], fid)
    assert empty['markets'] == [] and {error['kind'] for error in empty['errors']} == {'empty_raw'}
    none_raw = reference(None, fid)
    assert none_raw['markets'] == [] and none_raw['errors']
    envelope = reference({'markets': raw[:5], 'fixture': {'id': fid, 'name': 'Demo'}}, fid)
    assert len(envelope['markets']) == 5 and envelope['fixture']['name'] == 'Demo'
    once = reference(raw[:12], fid, source='MANUAL')
    twice = reference(once['markets'], fid, source='MANUAL')
    assert twice['markets'] == once['markets']
    assert json.dumps(twice, ensure_ascii=False, allow_nan=False)


def test_snapshot_rejects_invalid_arguments():
    raw = load_raw(SMALL[0])[:3]
    fid = SMALL[1]
    assert safe(lambda: reference_snapshot(raw, 'REST', T, fid))
    assert safe(lambda: reference_snapshot(raw, 'LOCAL_HAR', True, fid))
    assert safe(lambda: reference_snapshot(raw, 'LOCAL_HAR', float('nan'), fid))
    assert safe(lambda: reference_snapshot(raw, 'LOCAL_HAR', T, ''))
    assert safe(lambda: reference_snapshot(raw, 'LOCAL_HAR', T, 7))


def test_reference_never_imports_fortuna_scraper():
    code = ('import sys\n'
            'import surebet.fortuna_validation.reference as reference\n'
            'import surebet.fortuna_validation.compare as compare\n'
            'import surebet.fortuna_validation.browser_compare as browser\n'
            "raw = [{'id': 'm1', 'fixtureId': 'f1', 'name': 'x', 'outcomes': [{'id': 'o1', 'name': 'n', 'odds': 2.0}]}]\n"
            "snapshot = reference.reference_snapshot(raw, 'MANUAL', 1.0, 'f1')\n"
            "assert snapshot['markets'][0]['outcomes'][0]['oddsValue'] == 2.0\n"
            "bad = [name for name in sys.modules if name.startswith('surebet.fortuna.')]\n"
            'assert not bad, bad\n')
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run([sys.executable, '-c', code], cwd=directory, capture_output=True, text=True,
                                env={**os.environ, 'PYTHONPATH': str(ROOT)})
    assert result.returncode == 0, result.stdout + result.stderr


def test_import_reference_envelope_manual_and_har():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    envelope = {'source': 'LOCAL_HAR', 'captured_at': T, 'fixture_id': fid, 'markets': raw[:40]}
    snapshot = import_reference(envelope, fid)
    assert snapshot['source'] == 'LOCAL_HAR' and snapshot['captured_at'] == T and snapshot['fixture_id'] == fid
    assert len(snapshot['markets']) == 40 and snapshot['markets'][0]['id'] == raw[0]['id']
    manual = import_reference(raw[:25], fid)
    assert manual['source'] == 'MANUAL' and manual['captured_at'] is None
    assert any(error['kind'] == 'capture_time_unknown' for error in manual['errors'])
    assert manual['errors'][-1]['kind'] == 'capture_time_unknown'
    web_ui = import_reference({'source': 'WEB_UI', 'captured_at': T, 'markets': raw[:3]}, fid)
    assert web_ui['source'] == 'WEB_UI' and any(error['kind'] == 'web_ui_unverified' for error in web_ui['errors'])
    proven = import_reference({'source': 'WEB_UI', 'captured_at': T, 'markets': raw[:3],
                               'provenance': {'capture': 'playwright-dom'}}, fid)
    assert proven['source'] == 'WEB_UI' and not any(error['kind'] == 'web_ui_unverified' for error in proven['errors'])
    assert proven['provenance'] == {'capture': 'playwright-dom'}
    body = json.dumps(raw[:10], ensure_ascii=False)
    url = 'https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/ufo%3Amtch%3A1xn-022/markets'
    entry = {'startedDateTime': '2026-11-12T13:04:26.175Z', 'time': 56.0,
             'request': {'url': url + '?token=SECRET3', 'headers': [{'name': 'Cookie', 'value': 'SECRET1'}]},
             'response': {'status': 200, 'content': {'text': body, 'mimeType': 'application/json'}}}
    har = import_reference({'log': {'entries': [entry]}}, fid)
    expected = datetime.fromisoformat('2026-11-12T13:04:26.175+00:00').timestamp() + 0.056
    assert har['source'] == 'LOCAL_HAR' and len(har['markets']) == 10
    assert abs(har['captured_at'] - expected) < 1e-6, (har['captured_at'], expected)
    blob = json.dumps(har, ensure_ascii=False)
    assert 'SECRET1' not in blob and 'SECRET3' not in blob and 'Cookie' not in blob
    encoded = base64.b64encode(body.encode('utf-8')).decode('ascii')
    entry64 = {**entry, 'response': {'status': 200, 'content': {'text': encoded, 'encoding': 'base64'}}}
    assert len(import_reference({'log': {'entries': [entry64]}}, fid)['markets']) == 10
    mapped = {**entry, 'response': {'status': 200, 'content': {'text': json.dumps({fid: raw[:4]})}}}
    assert len(import_reference({'log': {'entries': [mapped]}}, fid)['markets']) == 4


def test_import_reference_ambiguity_and_bad_inputs():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    body = json.dumps(raw[:10])
    entry = {'startedDateTime': '2026-11-12T13:04:26.175Z', 'time': 10.0, 'request': {'url': 'https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/' + fid + '/markets'},
             'response': {'status': 200, 'content': {'text': body}}}
    two = {'log': {'entries': [entry, {**entry, 'startedDateTime': '2026-11-12T13:04:27.175Z'}]}}
    none_found = {'log': {'entries': [{**entry, 'response': {'status': 403, 'content': {'text': body}}},
                                     {**entry, 'request': {'url': 'https://api.ifortuna.sk/offer/structure/api/v1_0/sports'},
                                      'response': {'status': 200, 'content': {'text': json.dumps({'sports': []})}}}]}}
    no_time = {'log': {'entries': [{key: value for key, value in entry.items() if key != 'startedDateTime'}]}}
    conflicting = {'source': 'MANUAL', 'captured_at': T, 'reference_at': T - 5, 'markets': raw[:5]}
    wrong_fixture = {'source': 'MANUAL', 'captured_at': T, 'fixture_id': 'ufo:mtch:zzz', 'markets': raw[:5]}
    no_container = {'source': 'MANUAL', 'captured_at': T, 'detail': raw[:5]}
    bad_source = {'source': 'REST', 'captured_at': T, 'markets': raw[:5]}
    empty_market_id = {'markets': {}}
    for name, value in (('two-entry HAR', two), ('har without match', none_found), ('har without time', no_time),
                        ('conflicting times', conflicting), ('declared other fixture', wrong_fixture),
                        ('no markets container', no_container), ('unknown source', bad_source),
                        ('mapping without fixture', empty_market_id), ('string value', 'nonsense'), ('int value', 7),
                        ('none value', None)):
        assert safe(lambda value=value: import_reference(value, fid)), name
    marked = import_reference({'source': 'LOCAL_HAR', 'markets': raw[:2]}, fid)
    assert marked['captured_at'] is None and any(error['kind'] == 'capture_time_unknown' for error in marked['errors'])
    preexisting = import_reference({'source': 'MANUAL', 'captured_at': T, 'markets': raw[:2],
                                    'errors': [{'kind': 'demo', 'detail': 'zachytené', 'raw': None}]}, fid)
    assert any(error['kind'] == 'demo' for error in preexisting['errors'])


def test_compare_is_strict_on_faithful_projection():
    for name, fid, market_count, outcome_count in (BIG, SMALL, LIVE):
        raw = load_raw(name)
        actual = bundle(fid, raw)
        assert len(actual['markets']) == market_count, name
        ref = reference(raw, fid)
        issues = compare_snapshot(actual, ref, now=T)
        # Jediná povolená diagnostika pri čistých dátach: OPEN bez platnej ceny (raw zostáva v raw_odds).
        assert not [issue for issue in issues if issue['status'] == 'FAIL'], (name, issues[:3])
        assert {issue['type'] for issue in issues} <= {'PARSE_ERROR'}, (name, issues[:3])
        assert all(issue['field'] == 'invalid_odds' for issue in issues), (name, issues[:2])
        later = compare_snapshot(actual, ref, now=T + 30 * 24 * 3600)
        assert later and {'STALE'} <= {issue['type'] for issue in later}, (name, later[:2])
        assert all(issue['status'] == 'INCONCLUSIVE' and issue['severity'] == 'warning' for issue in later)
        actual['stale'] = True
        assert not of_type(compare_snapshot(actual, ref, now=T), 'STALE'), name


def test_compare_issue_schema_determinism_and_bounds():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    actual = bundle(fid, raw)
    actual['markets'][0].update(name='Zmenené', raw_name='Zmenené', market_type_id='ufo:mtyp:zzz')
    actual['markets'][1]['outcomes'][0]['odds'] = 99.0
    actual['issues'] = {'invalid_markets': 1, 'invalid_outcomes': 0, 'invalid_odds': 0, 'invalid_fixtures': 0,
                        'display_types': {'OPEN': 1}, 'samples': ['trh bez id/fixtureId: token=SECRET']}
    ref = reference(raw, fid)
    issues = compare_snapshot(actual, ref, now=T - 10 ** 6)
    first = json.dumps(issues, ensure_ascii=False, allow_nan=False)
    assert first == json.dumps(compare_snapshot(actual, ref, now=T - 10 ** 6), ensure_ascii=False, allow_nan=False)
    assert issues
    for issue in issues:
        assert set(issue) == ISSUE_KEYS_ALL, set(issue) ^ ISSUE_KEYS_ALL
        assert issue['status'] in ('FAIL', 'INCONCLUSIVE') and issue['severity'] in ('error', 'warning', 'info')
        assert (issue['status'] == 'FAIL') == (issue['severity'] == 'error')
        assert isinstance(issue['type'], str) and issue['fixture_id'] == fid
        if issue['status'] == 'INCONCLUSIVE':
            assert issue['reason'], issue
        if issue['raw'] is not None:
            assert len(json.dumps(issue['raw'], ensure_ascii=False)) < 20000
            assert 'SECRET' not in json.dumps(issue['raw'], ensure_ascii=False)
        assert issue['reference_source'] in REFERENCE_SOURCES + (None,)
    assert of_type(issues, 'STALE')


def test_compare_missing_match_market_and_outcome():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    actual = bundle(fid, raw)
    ref = reference(raw, fid)
    drop = actual['markets'][5]['id']
    actual['markets'] = [market for market in actual['markets'] if market['id'] != drop]
    issues = compare_snapshot(actual, ref, now=T)
    missing = of_type(issues, 'MISSING_MARKET')
    assert len(missing) == 1 and missing[0]['market_id'] == drop and missing[0]['status'] == 'FAIL'
    outcome_id = actual['markets'][0]['outcomes'][0]['id']
    actual['markets'][0]['outcomes'] = actual['markets'][0]['outcomes'][1:]
    issues = compare_snapshot(actual, ref, now=T)
    dropped_outcome = [issue for issue in of_type(issues, 'MISSING_OUTCOME') if issue['outcome_id'] == outcome_id]
    assert len(dropped_outcome) == 1 and dropped_outcome[0]['status'] == 'FAIL'
    extra = dict(actual['markets'][0])
    extra['id'] = 'ufo:mkt:extra-demo'
    actual['markets'] = list(actual['markets']) + [extra]
    extras = [issue for issue in of_type(compare_snapshot(actual, ref, now=T), 'MISSING_MARKET')
              if issue['market_id'] == 'ufo:mkt:extra-demo']
    assert len(extras) == 1 and extras[0]['status'] == 'INCONCLUSIVE' and extras[0]['severity'] == 'info'
    other = reference(raw, fid)
    other['fixture_id'] = 'ufo:mtch:1xn-099'
    mismatched = compare_snapshot(bundle(fid, raw), other, now=T)
    assert [issue['type'] for issue in mismatched] == ['MISSING_MATCH']
    assert mismatched[0]['status'] == 'FAIL' and mismatched[0]['fixture_id'] == fid
    empty = bundle(fid, raw, markets=[])
    assert of_type(compare_snapshot(empty, ref, now=T), 'MISSING_MATCH')[0]['status'] == 'FAIL'
    incomplete = bundle(fid, raw, markets=[], complete_detail=False)
    issues = compare_snapshot(incomplete, ref, now=T)
    assert {issue['type'] for issue in issues} == {'INCOMPLETE_SNAPSHOT'}
    assert issues[0]['status'] == 'INCONCLUSIVE'
    assert safe(lambda: compare_snapshot(bundle(fid, raw), ref, tolerance_sec=-1))
    assert safe(lambda: compare_snapshot(bundle(fid, raw), ref, max_age_sec=float('nan')))


def test_compare_wrong_odds_status_names_and_lines():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    target = next(outcome for market in raw for outcome in market['outcomes']
                  if isinstance(outcome.get('odds'), (int, float)) and not isinstance(outcome['odds'], bool)
                  and outcome['odds'] > 1.5)
    original = target['odds']
    actual = bundle(fid, raw)
    target['odds'] = round(original + 0.25, 2)
    ref = reference(raw, fid)
    wrong = of_type(compare_snapshot(actual, ref, now=T), 'WRONG_ODDS')
    ours = [issue for issue in wrong if issue['outcome_id'] == target['id']]
    assert len(ours) == 1 and ours[0]['status'] == 'FAIL' and ours[0]['expected'] == target['odds']
    assert abs(ours[0]['absolute_difference'] - (target['odds'] - original)) < 1e-6, ours[0]
    assert 'reference' in ours[0]['raw'] and 'actual' in ours[0]['raw']
    actual = bundle(fid, raw)
    market = actual['markets'][0]
    outcome = market['outcomes'][0]
    outcome_id = outcome['id']
    outcome['display_type'] = 'SUSPENDED' if outcome.get('display_type') != 'SUSPENDED' else 'OPEN'
    statuses = [issue for issue in of_type(compare_snapshot(actual, reference(raw, fid), now=T), 'WRONG_STATUS')
                if issue['outcome_id'] == outcome_id]
    assert len(statuses) == 1 and statuses[0]['status'] == 'FAIL'
    assert statuses[0]['actual'] == outcome['display_type'] and statuses[0]['expected'] != outcome['display_type']
    actual = bundle(fid, raw)
    muted = actual['markets'][2]
    original_name = muted['name']
    muted['name'] = 'Zmenený názov trhu'
    muted['raw_name'] = 'Zmenený surový názov'
    issues = compare_snapshot(actual, reference(raw, fid), now=T)
    names = [issue for issue in with_field(issues, 'name') if issue['market_id'] == muted['id']]
    raws = [issue for issue in with_field(issues, 'rawName') if issue['market_id'] == muted['id']]
    assert len(names) == 1 and names[0]['status'] == 'FAIL' and names[0]['expected'] == original_name
    assert raws and raws[0]['status'] == 'FAIL'
    actual = bundle(fid, raw)
    lined = market_with_line(actual)
    before = lined['params']['line']
    target_line = float(int(before) + 1)
    lined['params']['line'] = target_line
    line_issues = [issue for issue in with_field(compare_snapshot(actual, reference(raw, fid), now=T), 'line')
                   if issue['market_id'] == lined['id']]
    assert len(line_issues) == 1 and line_issues[0]['status'] == 'FAIL'
    assert abs(line_issues[0]['absolute_difference'] - abs(target_line - before)) < 1e-6
    assert 'push' in (line_issues[0]['reason'] or '')
    # surová API referencia musí aj po opravách DOM sémantiky zostať autoritatívna pre outcome.line
    actual = bundle(fid, raw)
    with_outcome_line = next(market for market in actual['markets']
                             if any(outcome['params'].get('line') is not None for outcome in market['outcomes']))
    target_outcome = next(outcome for outcome in with_outcome_line['outcomes']
                          if outcome['params'].get('line') is not None)
    before_outcome = target_outcome['params']['line']
    target_outcome['params']['line'] = float(int(before_outcome) + 1)
    outcome_line_issues = [issue for issue in with_field(compare_snapshot(actual, reference(raw, fid), now=T),
                                                         'outcome.line')
                           if issue['outcome_id'] == target_outcome['id']]
    assert len(outcome_line_issues) == 1 and outcome_line_issues[0]['status'] == 'FAIL'
    assert abs(outcome_line_issues[0]['absolute_difference']
               - abs(target_outcome['params']['line'] - before_outcome)) < 1e-6


def test_compare_identity_mismatches_and_duplicates():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    stale_ref = reference(raw, fid, at=T - 3600)
    actual = bundle(fid, raw)
    market = actual['markets'][0]
    market['market_type_id'] = 'ufo:mtyp:zzz'
    market['synthetic_group_key'] = 'invented_group'
    issues = compare_snapshot(actual, stale_ref, now=T)
    assert with_field(issues, 'marketTypeId')[0]['status'] == 'FAIL'
    assert with_field(issues, 'syntheticGroupKey')[0]['status'] == 'FAIL'
    actual = bundle(fid, raw)
    market = actual['markets'][0]
    market['specifiers'] = {'period': '1'}
    issues = compare_snapshot(actual, stale_ref, now=T)
    assert [issue for issue in with_field(issues, 'specifiers') if issue['market_id'] == market['id']]
    actual = bundle(fid, raw)
    market = actual['markets'][0]
    outcome = market['outcomes'][0]
    outcome['option_type_id'] = 'ufo:otyp:zzz'
    issues = compare_snapshot(actual, stale_ref, now=T)
    assert [issue for issue in with_field(issues, 'outcome.optionTypeId') if issue['outcome_id'] == outcome['id']]
    actual = bundle(fid, raw)
    actual['markets'] = list(actual['markets']) + [dict(actual['markets'][0])]
    duplicates = of_type(compare_snapshot(actual, reference(raw, fid), now=T), 'DUPLICATE')
    assert duplicates and duplicates[0]['status'] == 'FAIL' and duplicates[0]['market_id'] == actual['markets'][0]['id']
    actual = bundle(fid, raw)
    donor = actual['markets'][1]['outcomes'][0]
    actual['markets'][0]['outcomes'] = list(actual['markets'][0]['outcomes']) + [dict(donor)]
    duplicates = of_type(compare_snapshot(actual, reference(raw, fid), now=T), 'DUPLICATE')
    cross = [issue for issue in duplicates if issue['outcome_id'] == donor['id']]
    assert cross and cross[0]['status'] == 'FAIL', duplicates[:2]
    doubled = reference(raw[:4], fid)
    doubled['markets'] = doubled['markets'][:2] + [dict(doubled['markets'][0])]
    issues = compare_snapshot(bundle(fid, raw), doubled, now=T)
    ref_dups = [issue for issue in of_type(issues, 'DUPLICATE') if issue.get('field') == 'reference']
    assert ref_dups and ref_dups[0]['status'] == 'INCONCLUSIVE'
    assert any(issue['reason'] for issue in ref_dups)


def test_compare_temporal_tolerance_and_reference_availability():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    target = next(outcome for market in raw for outcome in market['outcomes']
                  if isinstance(outcome.get('odds'), (int, float)) and not isinstance(outcome['odds'], bool)
                  and outcome['odds'] > 1.5)
    actual = bundle(fid, raw)
    target['odds'] = round(target['odds'] + 0.25, 2)
    sync = [issue for issue in of_type(compare_snapshot(actual, reference(raw, fid), now=T), 'WRONG_ODDS')
            if issue['outcome_id'] == target['id']]
    assert sync and sync[0]['status'] == 'FAIL', sync
    async_issues = [issue for issue in of_type(compare_snapshot(actual, reference(raw, fid, at=T - 600), now=T),
                                               'WRONG_ODDS') if issue['outcome_id'] == target['id']]
    assert async_issues and async_issues[0]['status'] == 'INCONCLUSIVE'
    assert 'asynchrón' in async_issues[0]['reason']
    unknown_ref = reference(raw, fid, at=None, source='MANUAL')
    unknown = [issue for issue in of_type(compare_snapshot(actual, unknown_ref, now=T), 'WRONG_ODDS')
               if issue['outcome_id'] == target['id']]
    assert unknown and unknown[0]['status'] == 'INCONCLUSIVE' and 'neznám' in unknown[0]['reason']
    assert all(issue['status'] != 'FAIL' for issue in compare_snapshot(actual, unknown_ref, now=T))
    assert compare_snapshot(actual, None, now=T)[0]['type'] == 'REFERENCE_UNAVAILABLE'
    actual = bundle(fid, raw)
    actual['markets'] = actual['markets'][:20]
    dropped = of_type(compare_snapshot(actual, reference(raw, fid, at=T - 600), now=T), 'MISSING_MARKET')
    assert dropped and dropped[0]['status'] == 'INCONCLUSIVE' and 'asynchrón' in dropped[0]['reason']
    assert not of_type(compare_snapshot(actual, unknown_ref, now=T), 'MISSING_MATCH')
    unavailable = compare_snapshot(bundle(fid, raw), None, now=T)
    assert [issue['type'] for issue in unavailable] == ['REFERENCE_UNAVAILABLE']
    assert unavailable[0]['status'] == 'INCONCLUSIVE'
    empty_ref = reference([], fid)
    empty_issues = of_type(compare_snapshot(bundle(fid, raw), empty_ref, now=T), 'REFERENCE_UNAVAILABLE')
    assert empty_issues and empty_issues[0]['raw']
    broken = reference(raw[:5], fid)
    broken['errors'] = [{'kind': 'invalid_item', 'detail': 'surový trh', 'raw': {'note': 'x'}}]
    broken['markets'][0]['outcomes'][0]['displayType'] = 'SUSPENDED'
    issues = compare_snapshot(bundle(fid, raw), broken, now=T)
    assert of_type(issues, 'REFERENCE_UNAVAILABLE') and of_type(issues, 'WRONG_STATUS')
    assert of_type(compare_snapshot(bundle(fid, raw), raw[:3], now=T), 'REFERENCE_UNAVAILABLE')
    stale = of_type(compare_snapshot(bundle(fid, raw), reference(raw, fid), now=T + 10 ** 6), 'STALE')
    assert stale and all(issue['reason'] for issue in stale)


def test_compare_parser_issues_policy():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    dropped = {'invalid_markets': 2, 'invalid_outcomes': 1, 'invalid_odds': 0, 'invalid_fixtures': 1,
               'display_types': {'OPEN': 100}, 'samples': ['trh bez id/fixtureId: token=SECRET']}
    actual = bundle(fid, raw, issues=dropped)
    issues = compare_snapshot(actual, reference(raw, fid), now=T)
    parse_errors = of_type(issues, 'PARSE_ERROR')
    assert len(parse_errors) == 1 and parse_errors[0]['status'] == 'FAIL' and parse_errors[0]['severity'] == 'error'
    assert parse_errors[0]['actual']['invalid_markets'] == 2 and parse_errors[0]['expected']['invalid_markets'] == 0
    assert 'SECRET' not in json.dumps(parse_errors[0]['raw'], ensure_ascii=False)
    flagged = {'invalid_markets': 0, 'invalid_outcomes': 0, 'invalid_odds': 4, 'invalid_fixtures': 0,
               'display_types': {'OPEN': 2795, 'SUSPENDED': 1}, 'samples': ['OPEN bez platného kurzu', 'raw_odds=1.0']}
    issues = compare_snapshot(bundle(fid, raw, issues=flagged), reference(raw, fid), now=T)
    warnings = of_type(issues, 'PARSE_ERROR')
    assert len(warnings) == 1 and warnings[0]['status'] == 'INCONCLUSIVE' and warnings[0]['severity'] == 'warning'
    assert warnings[0]['actual']['invalid_odds'] == 4 and warnings[0]['reason']
    assert not [issue for issue in issues if issue['status'] == 'FAIL']
    complete = bundle(fid, raw)
    incomplete = bundle(fid, raw, markets=complete['markets'][:40], complete_detail=False)
    issues = compare_snapshot(incomplete, reference(raw, fid), now=T)
    assert of_type(issues, 'INCOMPLETE_SNAPSHOT')[0]['status'] == 'INCONCLUSIVE'
    missing = of_type(issues, 'MISSING_MARKET')
    assert missing and all(issue['status'] == 'INCONCLUSIVE' for issue in missing)


def test_compare_fixture_orientation_and_metadata():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    start = 1794480000000
    ref_fixture = {'id': fid, 'name': 'Seattle Kraken - Carolina Hurricanes', 'startDatetime': start,
                   'participants': [{'id': 'ufo:team:007n', 'name': 'Seattle Kraken', 'type': 'HOME'},
                                    {'id': 'ufo:team:007o', 'name': 'Carolina Hurricanes', 'type': 'AWAY'}]}
    good = {'id': fid, 'name': 'Seattle Kraken - Carolina Hurricanes', 'start_ms': start,
            'participants': [{'id': 'ufo:team:007n', 'name': 'Seattle Kraken', 'type': 'HOME'},
                             {'id': 'ufo:team:007o', 'name': 'Carolina Hurricanes', 'type': 'AWAY'}]}
    ref = reference(raw, fid, fixture=ref_fixture)
    assert compare_snapshot(bundle(fid, raw, fixture=good), ref, now=T) == []
    swapped = jsonable(good)
    swapped['participants'][0]['type'] = 'AWAY'
    swapped['participants'][1]['type'] = 'HOME'
    issues = compare_snapshot(bundle(fid, raw, fixture=swapped), ref, now=T)
    orientation = with_field(issues, 'participant.type')
    assert len(orientation) == 2 and all(issue['status'] == 'FAIL' for issue in orientation)
    renamed = jsonable(good)
    renamed['participants'][0]['name'] = 'Carolina Hurricanes'
    issues = compare_snapshot(bundle(fid, raw, fixture=renamed), ref, now=T)
    assert with_field(issues, 'participant.name')[0]['status'] == 'FAIL'
    missing_participant = jsonable(good)
    missing_participant['participants'] = missing_participant['participants'][:1]
    issues = compare_snapshot(bundle(fid, raw, fixture=missing_participant), ref, now=T)
    assert with_field(issues, 'participants')[0]['status'] == 'INCONCLUSIVE'
    names_only = {'id': fid, 'name': 'Seattle Kraken - Carolina Hurricanes',
                  'participants': [{'name': 'Seattle Kraken', 'type': 'HOME'},
                                   {'name': 'Carolina Hurricanes', 'type': 'AWAY'}]}
    issues = compare_snapshot(bundle(fid, raw, fixture=swapped), reference(raw, fid, fixture=names_only), now=T)
    assert with_field(issues, 'participant.type')[0]['status'] == 'FAIL'
    renamed_fixture = jsonable(good)
    renamed_fixture['name'] = 'Iný zápas'
    renamed_fixture['start_ms'] = start + 3600000
    issues = compare_snapshot(bundle(fid, raw, fixture=renamed_fixture), ref, now=T)
    assert with_field(issues, 'fixture.name')[0]['status'] == 'FAIL'
    start_issue = with_field(issues, 'startDatetime')
    assert start_issue and start_issue[0]['status'] == 'INCONCLUSIVE' and start_issue[0]['severity'] == 'info'


def test_compare_dom_reference_without_metadata_is_inconclusive():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    actual = bundle(fid, raw)
    market = actual['markets'][0]
    rows = [{'market_id': None, 'market_type_id': None, 'market_kind': None, 'market_name': market['name'],
             'outcomes': [{'id': None, 'name': market['outcomes'][0]['name'],
                           'odds': str(market['outcomes'][0]['odds']), 'display': None, 'status_text': None}]}]
    dom = browser_compare.snapshot_from_rows(rows, fixture_id=fid, captured_at=T)
    assert dom['source'] == 'WEB_UI' and dom['markets'][0]['id'] is None
    issues = compare_snapshot(actual, dom, now=T)
    assert issues and all(issue['status'] == 'INCONCLUSIVE' for issue in issues)
    assert [issue for issue in with_field(issues, 'id')]
    assert not of_type(issues, 'WRONG_MAPPING')
    rows[0]['market_id'] = market['id']
    rows[0]['outcomes'][0]['id'] = market['outcomes'][0]['id']
    rows[0]['outcomes'][0]['odds'] = '9,99'
    partial = browser_compare.snapshot_from_rows(rows, fixture_id=fid, captured_at=T)
    issues = compare_snapshot(actual, partial, now=T)
    odds = of_type(issues, 'WRONG_ODDS')
    assert odds and odds[0]['status'] == 'FAIL' and odds[0]['outcome_id'] == market['outcomes'][0]['id']
    assert not of_type(issues, 'WRONG_MAPPING') and not of_type(issues, 'WRONG_STATUS')
    assert of_type(issues, 'INCOMPLETE_SNAPSHOT')


def test_compare_dom_lines_are_inconclusive_and_api_lines_stay_authoritative():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    actual = bundle(fid, raw)
    lined = next(market for market in actual['markets']
                 if market['params'].get('line') is not None
                 and any(outcome['params'].get('line') is not None for outcome in market['outcomes']))

    def parenthesized(text: str, number: float) -> str:
        number_text = f'{number:g}'
        head, _sep, tail = text.rpartition(number_text)
        return f'{head}({number_text}{tail})' if head else f'{text} ({number_text})'

    # DOM zobrazuje líniu ako 'Počet gólov (5.5)', surové API nesie 'Počet gólov 5.5'.
    rows = [{'market_id': lined['id'], 'market_type_id': lined['market_type_id'], 'market_kind': lined['kind'],
             'market_name': parenthesized(lined['name'], lined['params']['line']),
             'outcomes': [{'id': outcome['id'],
                           'name': parenthesized(outcome['name'], outcome['params']['line'])
                           if outcome['params'].get('line') is not None else outcome['name'],
                           'odds': outcome.get('odds'), 'display': outcome.get('display_type'),
                           'status_text': None}
                          for outcome in lined['outcomes']]}]
    dom = browser_compare.snapshot_from_rows(rows, fixture_id=fid, captured_at=T)
    assert dom['markets'][0]['id'] == lined['id'] and dom['markets'][0]['line'] is None
    issues = compare_snapshot(actual, dom, now=T)
    assert not [issue for issue in issues if issue['status'] == 'FAIL'], issues[:3]
    market_lines = [issue for issue in with_field(issues, 'line') if issue['market_id'] == lined['id']]
    outcome_lines = [issue for issue in with_field(issues, 'outcome.line') if issue['market_id'] == lined['id']]
    assert market_lines and all(issue['status'] == 'INCONCLUSIVE' for issue in market_lines)
    assert outcome_lines and all(issue['status'] == 'INCONCLUSIVE' for issue in outcome_lines)
    assert all('DOM' in (issue['reason'] or '') for issue in market_lines + outcome_lines)

    # handicap odvodený z DOM mena sa tiež nesmie rozhodnúť ako FAIL
    ref_rows = [{'market_id': 'ufo:mkt:dom-hcp', 'market_type_id': None, 'market_kind': None,
                 'market_name': 'Handicap (1)',
                 'outcomes': [{'id': 'ufo:opt:dom-hcp-1', 'name': '1 (-1.5)', 'odds': '1,90',
                               'display': 'OPEN', 'status_text': None}]}]
    dom_hcp = browser_compare.snapshot_from_rows(ref_rows, fixture_id='ufo:mtch:demo', captured_at=T)
    handmade = {'id': 'ufo:mkt:dom-hcp', 'fixture_id': 'ufo:mtch:demo', 'name': 'Handicap 1',
                'raw_name': 'Handicap 1', 'market_type_id': None, 'kind': None, 'variant': None,
                'synthetic_group_key': None, 'specifiers': None, 'received_at': T,
                'outcomes': [{'id': 'ufo:opt:dom-hcp-1', 'name': '1', 'raw_name': '1', 'odds': 1.9,
                              'raw_odds': 1.9, 'display_type': 'OPEN', 'market_id': 'ufo:mkt:dom-hcp',
                              'specifiers': None, 'params': {'handicap': -2.5}}]}
    clean_issues = {'invalid_markets': 0, 'invalid_outcomes': 0, 'invalid_odds': 0, 'invalid_fixtures': 0,
                    'display_types': {}, 'samples': []}
    hcp_bundle = bundle('ufo:mtch:demo', raw, markets=[handmade], issues=clean_issues)
    hcp_issues = compare_snapshot(hcp_bundle, dom_hcp, now=T)
    assert not [issue for issue in hcp_issues if issue['status'] == 'FAIL'], hcp_issues[:3]
    handicaps = with_field(hcp_issues, 'outcome.handicap')
    assert handicaps and all(issue['status'] == 'INCONCLUSIVE' for issue in handicaps)
    assert all('DOM' in (issue['reason'] or '') for issue in handicaps)


def test_compare_marketid_null_uses_documented_fallback():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    base = next(market for market in raw if len(market['outcomes']) >= 2)
    outcomes = [dict(item) for item in base['outcomes'][:2]]
    outcomes[0]['marketId'] = None
    outcomes[1].pop('marketId', None)
    nulled = dict(base, outcomes=outcomes)
    actual = bundle(fid, [nulled])
    market_ids = [outcome['market_id'] for outcome in actual['markets'][0]['outcomes']]
    assert len(market_ids) == 2 and set(market_ids) == {base['id']}, market_ids
    ref = reference([nulled], fid)
    assert ref['markets'][0]['outcomes'][0]['marketId'] is None
    issues = compare_snapshot(actual, ref, now=T)
    assert not [issue for issue in issues if issue.get('field') == 'outcome.marketId'], issues[:3]
    assert not [issue for issue in issues if issue['status'] == 'FAIL'], issues[:3]

    divergent = dict(base, outcomes=[dict(outcomes[0], marketId='ufo:mkt:iný')])
    divergent_issues = compare_snapshot(bundle(fid, [divergent]), ref, now=T)
    market_id_issues = [issue for issue in divergent_issues if issue.get('field') == 'outcome.marketId']
    assert market_id_issues and market_id_issues[0]['status'] == 'FAIL'

    explicit = dict(base, outcomes=[dict(outcomes[0], marketId='ufo:mkt:iný')])
    ref_explicit = reference([explicit], fid)
    assert not [issue for issue in compare_snapshot(bundle(fid, [explicit]), ref_explicit, now=T)
                if issue.get('field') == 'outcome.marketId']
    explicit_issues = compare_snapshot(bundle(fid, [dict(base, outcomes=[dict(outcomes[0],
                                                                            marketId=base['id'])])]),
                                       ref_explicit, now=T)
    market_id_issues = [issue for issue in explicit_issues if issue.get('field') == 'outcome.marketId']
    assert market_id_issues and market_id_issues[0]['status'] == 'FAIL'


def test_reference_unknown_outcomes_is_inconclusive_not_empty_pass():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    market = dict(raw[0])
    without = {key: value for key, value in market.items() if key != 'outcomes'}
    nulled = dict(market, outcomes=None)
    for value in (without, nulled):
        snapshot = reference([value], fid)
        assert len(snapshot['markets']) == 1 and snapshot['markets'][0]['outcomes'] == []
        assert [error['kind'] for error in snapshot['errors']] == ['missing_outcomes'], snapshot['errors']
    explicit = reference([dict(market, outcomes=[])], fid)
    assert explicit['errors'] == [] and explicit['markets'][0]['outcomes'] == []
    empty_bundle = bundle(fid, [dict(market, outcomes=[])])
    assert compare_snapshot(empty_bundle, explicit, now=T) == []
    unknown_ref = reference([nulled], fid)
    issues = compare_snapshot(bundle(fid, [dict(market, outcomes=[])]), unknown_ref, now=T)
    assert issues and all(issue['status'] == 'INCONCLUSIVE' for issue in issues), issues[:3]
    assert of_type(issues, 'REFERENCE_UNAVAILABLE')
    assert any('missing_outcomes' in json.dumps(issue['raw'], ensure_ascii=False) for issue in issues
               if issue['raw'] is not None)


def test_sanitize_redacts_serialized_secret_forms():
    cases = (("{'token': 'SECRET_REPR', 'ok': 1}", 'SECRET_REPR', "'token'", "'ok': 1"),
             ('{"access_token": "SECRET_JSON", "keep": "visible"}', 'SECRET_JSON', '"access_token"',
              '"keep": "visible"'),
             ("{'Cookie': 'session=SECRET_COOKIE; Path=/', 'name': 'x'}", 'SECRET_COOKIE', "'Cookie'",
              "'name': 'x'"),
             ("{'user-name': '11111111-2222-3333-4444-555555555555'}", '555555555555', "'user-name'", None),
             ("{'X-Api-Key': 'SECRET_KEY', 'note': 'ok'}", 'SECRET_KEY', "'X-Api-Key'", None),
             ("session='SECRET_ASSIGN'", 'SECRET_ASSIGN', 'session', None),
             ('{"jsessionid": "SECRET_SESSION"}', 'SECRET_SESSION', '"jsessionid"', None),
             ('{"Authorization": "Bearer SECRET_BEARER"}', 'SECRET_BEARER', '"Authorization"', None))
    for sample, secret, keep, preserved in cases:
        out = sanitize(sample)
        blob = json.dumps(out, ensure_ascii=False)
        assert secret not in blob, (secret, blob)
        assert keep in out, (keep, out)
        assert '<removed>' in out, out
        if preserved is not None:
            assert preserved in out, (preserved, out)
    bounded = sanitize("{'token': 'SECRET_LONG" + 'x' * 5000 + "'}", max_string=100)
    assert 'SECRET_LONG' not in bounded and len(bounded) <= 110, bounded[:120]
    deep = sanitize({'note': "výsledok bez id: {'token': 'SECRET_NESTED'}"})
    assert 'SECRET_NESTED' not in json.dumps(deep, ensure_ascii=False)
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    notes = ["výsledok bez id: {'token': 'SECRET_NOTE', 'marketId': 'ufo:mkt:x'}",
             '{"Authorization": "Bearer SECRET_AUTH"}']
    actual = bundle(fid, raw, issues={'invalid_markets': 1, 'invalid_outcomes': 0, 'invalid_odds': 0,
                                      'invalid_fixtures': 0, 'display_types': {}, 'samples': notes})
    issues = compare_snapshot(actual, reference(raw, fid), now=T)
    blob = json.dumps(issues, ensure_ascii=False)
    assert 'SECRET_NOTE' not in blob and 'SECRET_AUTH' not in blob
    parse_errors = of_type(issues, 'PARSE_ERROR')
    assert parse_errors and parse_errors[0]['raw']['samples']
    assert '<removed>' in json.dumps(parse_errors[0]['raw'], ensure_ascii=False)


def test_browser_offline_dom_capture_and_limits():
    html = ('<html><body>'
            '<div class="fixture"><span class="fixture-name">Demo Domáci - Demo Hostia</span></div>'
            '<div class="markets">'
            '<div class="market" data-market-id="ufo:mkt:demo-1" data-market-type="ufo:mtyp:00-0i" data-kind="PREMATCH">'
            '<span class="market-name">Počet gólov v zápase 5.5</span>'
            '<div class="outcome" data-outcome-id="ufo:opt:demo-1-01" data-display="OPEN">'
            '<span class="oname">Viac ako 5.5</span><span class="odds">2,50</span></div>'
            '<div class="outcome" data-outcome-id="ufo:opt:demo-1-00" data-display="SUSPENDED">'
            '<span class="oname">Menej ako 5.5</span><span class="odds">1,00</span></div></div>'
            '<div class="market" data-market-id="ufo:mkt:demo-2">'
            '<span class="market-name">Víťaz zápasu</span>'
            '<div class="outcome" data-outcome-id="ufo:opt:demo-2-01">'
            '<span class="oname">1</span><span class="odds">1,85</span></div>'
            '<div class="outcome" data-outcome-id="ufo:opt:demo-2-02">'
            '<span class="oname">2</span><span class="odds">1,95</span></div></div>'
            '</div></body></html>')
    mapping = {'market': 'div.market', 'market_name': '.market-name', 'outcome': 'div.outcome',
               'outcome_name': '.oname', 'outcome_odds': '.odds', 'market_id_attr': 'data-market-id',
               'market_type_id_attr': 'data-market-type', 'market_kind_attr': 'data-kind',
               'outcome_id_attr': 'data-outcome-id', 'outcome_display_attr': 'data-display',
               'fixture_name': '.fixture-name'}
    selectors = browser_compare.BrowserSelectors.from_mapping(mapping)
    snapshot = browser_compare.capture_dom(html, selectors, fixture_id='ufo:mtch:demo', captured_at=T)
    assert snapshot['source'] == 'WEB_UI' and snapshot['captured_at'] == T
    assert set(SNAPSHOT_KEYS) <= set(snapshot) and snapshot['provenance']['capture'] == 'html'
    assert snapshot['warnings'] and any('DOM' in warning or 'úplnosť' in warning for warning in snapshot['warnings'])
    assert snapshot['fixture']['name'] == 'Demo Domáci - Demo Hostia'
    market = snapshot['markets'][0]
    assert market['id'] == 'ufo:mkt:demo-1' and market['marketTypeId'] == 'ufo:mtyp:00-0i'
    assert market['kind'] == 'PREMATCH' and market['name'] == 'Počet gólov v zápase 5.5' and market['line'] == 5.5
    outcome = market['outcomes'][0]
    assert outcome['id'] == 'ufo:opt:demo-1-01' and outcome['name'] == 'Viac ako 5.5'
    assert outcome['odds'] == 2.5 and outcome['oddsValue'] == 2.5 and outcome['displayType'] == 'OPEN'
    assert outcome['line'] == 5.5 and outcome['extra']['oddsText'] == '2,50'
    second = snapshot['markets'][1]['outcomes'][0]
    assert second['odds'] == 1.85 and second['displayType'] is None and second['oddsValue'] == 1.85
    assert 'displayType' not in browser_compare.capture_dom(html, selectors, fixture_id='f', captured_at=T)['markets'][1]['captured']
    limited = browser_compare.capture_dom(html, selectors, fixture_id='f', captured_at=T, max_markets=1)
    assert len(limited['markets']) == 1 and any('max_markets' in warning or 'limit' in warning for warning in limited['warnings'])
    lenient = browser_compare.BrowserSelectors.from_mapping({key: value for key, value in mapping.items()
                                                             if key not in ('market_id_attr', 'outcome_id_attr',
                                                                            'market_type_id_attr', 'market_kind_attr',
                                                                            'outcome_display_attr')})
    idless = browser_compare.capture_dom(html, lenient, fixture_id='f', captured_at=T)
    assert idless['markets'][0]['id'] is None
    assert any(error['kind'] == 'missing_id' for error in idless['errors'])
    assert safe(lambda: browser_compare.capture_dom(html, browser_compare.BrowserSelectors.from_mapping(
        {**mapping, 'market': 'div > .market'}), fixture_id='f', captured_at=T))
    text_map = browser_compare.capture_dom(
        html.replace('data-display="OPEN"', '').replace('data-display="SUSPENDED"', ''),
        browser_compare.BrowserSelectors.from_mapping({**{k: v for k, v in mapping.items() if k != 'outcome_display_attr'},
                                                       'outcome_status': '.oname'}),
        fixture_id='f', captured_at=T, status_map={'Viac ako 5.5': 'OPEN'})
    assert text_map['markets'][0]['outcomes'][0]['displayType'] == 'OPEN'


def test_browser_guards_cli_and_manual_fallback():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    assert browser_compare.playwright_available() in (True, False)
    selectors = browser_compare.BrowserSelectors.from_mapping({'market': 'div.market', 'market_name': '.market-name',
                                                               'outcome': 'div.outcome', 'outcome_name': '.oname',
                                                               'outcome_odds': '.odds'})
    assert safe(lambda: browser_compare.BrowserSelectors.from_mapping({'market': 'div.m'}), ValueError)
    assert safe(lambda: browser_compare.BrowserSelectors.from_mapping({**selectors.as_dict(), 'nope': 'x'}), ValueError)
    refused = False
    try:
        browser_compare.capture_url('http://127.0.0.1:8769/live', selectors=selectors, fixture_id=fid)
    except RuntimeError as error:
        refused = 'allow_online' in str(error)
    assert refused
    assert safe(lambda: browser_compare.capture_url('file:///etc/passwd', selectors=selectors, fixture_id=fid,
                                                    allow_online=True), ValueError)
    if not browser_compare.playwright_available():
        assert safe(lambda: browser_compare.capture_url('http://127.0.0.1:9/live', selectors=selectors,
                                                        fixture_id=fid, allow_online=True), RuntimeError)
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        selectors_file = base / 'selectors.json'
        selectors_file.write_text(json.dumps(selectors.as_dict()), encoding='utf-8')
        raw_file = base / 'raw.json'
        raw_file.write_text(json.dumps(raw[:12]), encoding='utf-8')
        html_file = base / 'dom.html'
        html_file.write_text('<div class="market" data-market-id="ufo:mkt:x"><span class="market-name">Víťaz</span>'
                             '<div class="outcome" data-outcome-id="ufo:opt:x"><span class="oname">1</span>'
                             '<span class="odds">1,50</span></div></div>', encoding='utf-8')
        assert browser_compare.main(['--dry-run', '--selectors', str(selectors_file), '--fixture-id', fid]) == 0
        assert browser_compare.main(['--url', 'https://example.invalid/x', '--selectors', str(selectors_file),
                                     '--fixture-id', fid]) == 2
        assert browser_compare.main(['--fixture-id', fid, '--selectors', str(selectors_file)]) == 2
        out = base / 'reference.json'
        assert browser_compare.main(['--import', str(raw_file), '--fixture-id', fid, '--out', str(out)]) == 0
        imported = json.loads(out.read_text(encoding='utf-8'))
        assert imported['source'] == 'MANUAL' and len(imported['markets']) == 12
        body = json.dumps(raw[:6])
        har_file = base / 'capture.har'
        har_file.write_text(json.dumps({'log': {'entries': [
            {'startedDateTime': '2026-11-12T13:04:26.175Z', 'time': 12.0,
             'request': {'url': 'https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/' + fid + '/markets'},
             'response': {'status': 200, 'content': {'text': body}}}]}}), encoding='utf-8')
        har_out = base / 'har.json'
        assert browser_compare.main(['--import', str(har_file), '--fixture-id', fid, '--out', str(har_out)]) == 0
        assert json.loads(har_out.read_text(encoding='utf-8'))['source'] == 'LOCAL_HAR'
        dom_out = base / 'dom.json'
        assert browser_compare.main(['--html', str(html_file), '--selectors', str(selectors_file),
                                     '--fixture-id', 'ufo:mtch:demo', '--out', str(dom_out)]) == 0
        captured = json.loads(dom_out.read_text(encoding='utf-8'))
        assert captured['source'] == 'WEB_UI' and captured['markets'][0]['outcomes'][0]['odds'] == 1.5
        assert compare_snapshot(bundle(fid, raw), imported, now=T)


def test_browser_capture_safety_policy():
    selectors = browser_compare.BrowserSelectors.from_mapping({'market': 'div.market', 'market_name': '.market-name',
                                                              'outcome': 'div.outcome', 'outcome_name': '.oname',
                                                              'outcome_odds': '.odds'})
    assert browser_compare.host_allowed('https://www.ifortuna.sk/stavkovanie/hokej')
    assert browser_compare.host_allowed('https://api.ifortuna.sk/offer/markets')
    assert browser_compare.host_allowed('http://127.0.0.1:8769/') and browser_compare.host_allowed('http://localhost:8769/')
    assert not browser_compare.host_allowed('https://example.com/live')
    assert not browser_compare.host_allowed('https://ifortuna.sk.attacker.example/live')
    assert browser_compare.host_allowed('https://betting.mock.test/x', allow_hosts=('mock.test',))
    assert safe(lambda: browser_compare.capture_url('https://example.com/live', selectors=selectors,
                                                    fixture_id='ufo:mtch:demo', allow_online=True), ValueError)
    assert safe(lambda: browser_compare.capture_url('https://ifortuna.sk.attacker.example/live', selectors=selectors,
                                                    fixture_id='ufo:mtch:demo', allow_online=True), ValueError)
    guard = browser_compare.CaptureGuard(max_requests=2)
    assert guard.check_request('GET', 'https://www.ifortuna.sk/a') is None
    assert guard.check_request('HEAD', 'https://www.ifortuna.sk/b') is None
    assert guard.check_request('GET', 'https://www.ifortuna.sk/c') and 'max_requests' in guard.stopped
    assert safe(guard.ensure_running, RuntimeError)
    blocked = browser_compare.CaptureGuard()
    assert blocked.check_request('POST', 'https://www.ifortuna.sk/api/bet') and 'read-only' in blocked.stopped
    assert blocked.check_request('GET', 'https://www.ifortuna.sk/a') == blocked.stopped
    for status in (403, 429):
        stopped = browser_compare.CaptureGuard()
        assert stopped.check_response(status) and str(status) in stopped.stopped
        assert stopped.check_request('GET', 'https://www.ifortuna.sk/a') == stopped.stopped
    healthy = browser_compare.CaptureGuard()
    assert healthy.check_response(200) is None and healthy.check_response(None) is None
    assert browser_compare.DEFAULT_MAX_REQUESTS <= browser_compare.MAX_REQUEST_CEILING == 200
    assert safe(lambda: browser_compare.CaptureGuard(max_requests=201), ValueError)
    assert safe(lambda: browser_compare.CaptureGuard(max_requests=True), ValueError)


def test_compare_stale_flags_and_clock_anomalies():
    raw = load_raw(SMALL[0])
    fid = SMALL[1]
    ref = reference(raw, fid)
    actual = bundle(fid, raw)
    future = of_type(compare_snapshot(actual, ref, now=T - 10 ** 6), 'STALE')
    assert future and all(issue['status'] == 'INCONCLUSIVE' and issue['severity'] == 'warning' for issue in future)
    assert any('budúcnost' in (issue['reason'] or '') for issue in future), future
    assert {issue['field'] for issue in future} >= {'actual', 'reference'}
    fresh = bundle(fid, raw, stale=True,
                   issues={'parser': {'invalid_markets': 0, 'invalid_outcomes': 0, 'invalid_odds': 0,
                                      'invalid_fixtures': 0, 'display_types': {}, 'samples': []},
                           'notes': ['ws_disconnect: nepotvrdená kontinuita'], 'stale_reason': 'ws_disconnect'})
    flagged = of_type(compare_snapshot(fresh, ref), 'STALE')
    assert flagged and any('stale=True' in (issue['reason'] or '') for issue in flagged)
    assert any('ws_disconnect' in (issue['reason'] or '') for issue in flagged)
    assert all(issue['status'] == 'INCONCLUSIVE' for issue in flagged)
    assert not of_type(compare_snapshot(fresh, ref, now=T), 'STALE')


def run() -> None:
    test_sanitize_removes_sensitive_headers_queries_and_tokens()
    test_sanitize_is_json_safe_bounded_and_copies()
    test_projection_matches_documented_parser_semantics()
    test_snapshot_shapes_errors_and_idempotence()
    test_snapshot_rejects_invalid_arguments()
    test_reference_never_imports_fortuna_scraper()
    test_import_reference_envelope_manual_and_har()
    test_import_reference_ambiguity_and_bad_inputs()
    test_compare_is_strict_on_faithful_projection()
    test_compare_issue_schema_determinism_and_bounds()
    test_compare_missing_match_market_and_outcome()
    test_compare_wrong_odds_status_names_and_lines()
    test_compare_identity_mismatches_and_duplicates()
    test_compare_temporal_tolerance_and_reference_availability()
    test_compare_parser_issues_policy()
    test_compare_fixture_orientation_and_metadata()
    test_compare_dom_reference_without_metadata_is_inconclusive()
    test_compare_dom_lines_are_inconclusive_and_api_lines_stay_authoritative()
    test_compare_marketid_null_uses_documented_fallback()
    test_reference_unknown_outcomes_is_inconclusive_not_empty_pass()
    test_sanitize_redacts_serialized_secret_forms()
    test_browser_offline_dom_capture_and_limits()
    test_browser_capture_safety_policy()
    test_browser_guards_cli_and_manual_fallback()
    test_compare_stale_flags_and_clock_anomalies()
    print('Fortuna validation reference/compare: projekcia, import, porovnanie a browser fallback OK')


if __name__ == '__main__':
    run()
