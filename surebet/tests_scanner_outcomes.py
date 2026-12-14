"""Scanner: skutočné odpovede C4 patria presnej epizóde aj po strate kombinácie."""
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import config, main
from .ingestion import bridge, runtime
from .ingestion.refresh import RefreshResult, STATUS_REFRESHED
from .inspector.arb_history import ArbHistory, _decode
from .publication_tests import NOW, _case, _duo
from .scanner_arb_history import ScannerHistory


def _case_after_refresh(mode):
    sb = _case(_duo())[-1]
    for leg in sb.legs:
        leg.updated = NOW - 25

    def reply(req):
        alpha = req.bookmaker == 'AlphaSK'
        status = 'timeout' if alpha and mode == 'timeout' else STATUS_REFRESHED
        at = NOW - 5 if alpha and mode in ('stale', 'suspended') else NOW
        price = 1.59 if alpha and mode == 'cut' else 2.12
        return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                             status, matched_requested_markets=True, matched_requested_selections=True,
                             markets={req.market_ids[0]: {'confirmed_at': at, 'confirmation_trusted': True,
                                      'status': 'suspended' if alpha and mode == 'suspended' else 'open', 'prices': {req.selection_ids[0]: price}}})

    runner = SimpleNamespace(refresh=reply, adapter=SimpleNamespace(boost=lambda ids: None),
                             store=SimpleNamespace(now=lambda: NOW))
    with tempfile.TemporaryDirectory() as d, patch.object(config, 'BOOKMAKERS', ('AlphaSK', 'BetaSK')), \
            patch.object(config, 'INGEST_VERIFY_AGE_SEC', 15), patch.object(runtime, 'find', return_value=runner), \
            patch.object(main, '_INGEST_VERIFY_COOLDOWN', {}), patch('time.time', return_value=NOW), \
            patch.object(bridge, 'one', return_value=None), patch.object(main, '_replace_quotes'):
        h = ArbHistory(str(Path(d) / 'archive.db'), producer='scanner')
        recorder = ScannerHistory(h)
        recorder.detected(False, [sb], [], NOW - 1)
        outcomes = {}
        assert not main._verify_ingest([sb], lambda: [], outcomes=outcomes)
        active = [sb] if mode == 'kept' else []
        if active:
            for leg in sb.legs:
                leg.price, leg.updated = 2.12, NOW
        recorder.decided(False, active, [], NOW + 1, outcomes=outcomes)
        if mode in ('timeout', 'stale', 'kept'):
            recorder.detected(False, [sb], [], NOW + 1.2)
            recorder.decided(False, active, [], NOW + 1.3, outcomes={})
            assert h._con.execute('SELECT count(*) FROM episodes').fetchone() == (1,)
            assert next(iter(recorder.rows[False].values()))['state'] == 'active'
        recorder.detected(False, [], [], NOW + 2)
        cause, blob = h._con.execute('SELECT end_cause, latest_data FROM episodes').fetchone()
        h.close()
        return cause, _decode(blob)


def run():
    from .inspector.arb_history import _fingerprint
    def receipt(status):
        return _fingerprint({'revalidation': {'status': 'invalidated', 'post_refresh_legs': [{'status': status}]}})
    assert receipt('not_found') != receipt('response_mismatch')
    cause, rec = _case_after_refresh('cut')
    assert cause == 'price_moved_unprofitable', (cause, rec)
    assert rec['legs'][0]['price'] == 2.1
    refreshed = rec['revalidation']['post_refresh_legs']
    assert [(x['price'], x['updated']) for x in refreshed] == [(1.59, NOW), (2.12, NOW)]
    for mode in ('timeout', 'stale'):
        cause, row = _case_after_refresh(mode)
        assert cause == 'revalidation_' + mode, cause
        assert row['revalidation']['post_refresh_legs'][0]['price'] is None
    assert _case_after_refresh('higher')[0] == 'scan_combination_absent'
    assert _case_after_refresh('kept')[1]['revalidation']['status'] == 'confirmed'
    assert _case_after_refresh('suspended')[1]['revalidation']['post_refresh_legs'][0]['status'] == 'proof_invalid'
