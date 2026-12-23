import json
import sqlite3
import unittest
from datetime import datetime, timezone

from .identity_r38 import classify, senior, triage


class ReviewTests(unittest.TestCase):
    def test_squad_and_sport(self):
        for suffix in ('U19', 'U21 B', 'U23 II', 'B', 'II', 'Reserves', 'Women', 'Ženy',
                       'Futsal', 'Beach Soccer', 'plážový volejbal', 'U–19', 'plazovy futbal'):
            with self.subTest(suffix=suffix):
                self.assertFalse(senior('Example ' + suffix))
        self.assertTrue(senior('Everton'))

    def test_operator_and_queue_are_not_interchangeable(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE review_proposal(proposal_id, decision_revision, status, sport, '
                   'native_identifiers_json, existing_evidence_json, category, entity_type)')
        start = '2026-12-24T00:00:00Z'
        member = dict(source=['TipsportSK', 'prematch-cdp'], start=start, competition_id='55')
        inputs = [{'events': [dict(bookmaker='TipsportSK', source='prematch-cdp', start_at=start)]},
                  {}, {'members': [member]}]
        for ids in ('12', ['team:1', 'team:1'], ['team:1', 'team:2']):
            inputs.append({'members': [dict(member, participant_ids=ids)]})
        for i, native in enumerate(inputs):
            db.execute("INSERT INTO review_proposal VALUES (?,1,'pending','soccer',?,'{}',"
                       "'identity','event_match')", (i, json.dumps(native)))
        rows = list(triage(db, datetime(2026, 12, 23, tzinfo=timezone.utc)))
        self.assertTrue(rows[0]['collision'] and rows[0]['tipsport'])
        self.assertEqual(rows[0]['timing'], 'upcoming')
        self.assertEqual(rows[1]['timing'], 'hold')
        self.assertEqual([r['complete_ids'] for r in rows], [False] * 5 + [True])

    def test_cutoff_and_missing_evidence(self):
        now = datetime(2026, 12, 23, tzinfo=timezone.utc)
        old = '2026-12-21T23:59:59+00:00'
        self.assertEqual(classify([old, old], now), 'past_24h')
        self.assertEqual(classify(['2026-12-22T00:00:00Z'], now), 'recent')
        self.assertEqual(classify(['2026-12-24T00:00:00Z'], now), 'upcoming')
        for starts in ([], [None], ['bad'], ['2026-12-20'], [old, '2026-12-24T00:00:00Z']):
            self.assertEqual(classify(starts, now), 'hold')


if __name__ == '__main__':
    unittest.main()
