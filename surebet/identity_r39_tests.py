"""Offline pilot: the same XLSX reader, queue writer, WAL and backup as R39."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from . import identity_r39 as batch
from .review_queue import ReviewQueue
from .review_xlsx import export_proposals_xlsx


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Pilot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.db = self.base / 'queue.sqlite'
        self.registry = self.base / 'registry.sqlite'
        self.backup = self.base / 'before.sqlite'
        self.queue = ReviewQueue(self.db, registry_path=self.registry)
        reg = sqlite3.connect(self.registry)
        for table in ('override', 'pair_decision', 'review_item', 'fixture_link'):
            reg.execute(f'CREATE TABLE {table}(id INTEGER)')
        reg.execute('CREATE TABLE verified_binding(bookmaker, native)')
        reg.close()
        self.original_registry = self.registry.read_bytes()
        self.c = self.queue._connect()
        self.addCleanup(self.c.close)
        self.rows = []
        self.pins = {}
        for i in ('1', '2'):
            utc = '2024-12-01T10:00:00+00:00'
            members = [dict(member=f'{book}:{i}', source=[book, src], fixture_id=i,
                            home='Oak '+i+' HK', away='Elm '+i+' HK', competition='2. česká liga', start=utc, refs={})
                       for book, src in [('TipsportSK', 'prematch-cdp'), ('NikeSK', 'prematch')]]
            args = dict(category='identity', entity_type='event_match', bookmaker='TipsportSK',
                        source='prematch-cdp', sport='icehockey', competition='2. česká liga')
            result = self.queue.submit(**args, dedup_key=batch.PREFIX+i,
                native_identifiers=dict(tipsport_fixture_id=i, members=members,
                    pairs=[dict(peer='NikeSK:'+i, orientation='same', kickoff_delta_seconds=0)]),
                existing_evidence=dict(provenance='inspector_lane_a_candidates', verified=False),
                alternative_candidates=['NikeSK:'+i])
            pid = result['proposal_id']
            row = self.c.execute('SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone()
            evidence = dict(competition='2. liga', category='men senior', round='12. kolo', home='Oak '+i+' HK',
                            away='Elm '+i+' HK', sport='icehockey', utc=utc, status='finished', score='2:0',
                            source_url='https://www.czehockey.cz/game/detail/'+i, source_sha256='1'*64,
                            secondary=dict(source_url='https://www.czehockey.cz/competition/games/18?gameListWidget-page=4',
                                           source_sha256='3'*64),
                            timezone='Europe/Bratislava', local='2024-12-01T11:00:00')
            self.pins[pid] = dict(row_sha256=batch._hash_row(row), official=evidence.copy(),
                                  projection_sha256=digest(batch._json_compact(evidence).encode()),
                                  bindings={field: {evidence[field]: [members[0][field]]}
                                            for field in ('home', 'away', 'competition')})
            self.rows.append(dict(**args, proposal_id=pid, decision_revision=1, decision='approve',
                                  current_status='pending', research_evidence=json.dumps(evidence),
                                  reviewer_notes='Event only; no aliases'))
        self.queue.submit(category='odds_anomaly', entity_type='price', bookmaker='X', source='Y')
        self.xlsx = export_proposals_xlsx(self.rows)

    def run_batch(self, apply=True, pin=None, expected=None, quiescent=True):
        manifest = json.dumps(dict(snapshot_sha256='2'*64, xlsx_sha256=digest(self.xlsx),
                                   rows=self.pins)).encode()
        with patch.object(batch, 'RELEASE', digest(manifest)):
            return batch.run(self.db, self.registry, self.xlsx, manifest, pin or digest(manifest),
                             backup=self.backup if apply else None, author='test',
                             expect_state=expected or batch._state(self.c), quiescent=quiescent)

    def test_scheduled_release_requires_verified_future_before_commit(self):
        for i, cell in enumerate(self.rows, 1):
            pid = cell['proposal_id']
            row = self.c.execute('SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone()
            native = json.loads(row['native_identifiers_json'])
            utc = '2035-01-03T11:30:00+00:00'
            for m in native['members']:
                m['start'] = utc
            self.c.execute('UPDATE review_proposal SET sport=?,native_identifiers_json=? WHERE proposal_id=?',
                           ('soccer', json.dumps(native), pid))
            self.pins[pid]['row_sha256'] = batch._hash_row(self.c.execute(
                'SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone())
            proof = self.pins[pid]['official']
            del proof['score'], proof['secondary']
            proof.update(utc=utc, local='2035-01-03T12:30:00', sport='soccer', event_id=str(i),
                         status='scheduled', source_url='https://www.bbc.com/sport/football/scores-fixtures/2035-01-03')
            self.pins[pid]['projection_sha256'] = digest(batch._json_compact(proof).encode())
            cell.update(research_evidence=json.dumps(proof), sport='soccer')
        xlsx = export_proposals_xlsx(self.rows)
        manifest = json.dumps(dict(snapshot_sha256='2'*64, xlsx_sha256=digest(xlsx), rows=self.pins)).encode()
        with patch.object(batch, 'SCHEDULED_RELEASE', digest(manifest)):
            args = self.db, self.registry, xlsx, manifest, digest(manifest)
            with patch.object(batch.time, 'time', return_value=1900000000):
                dry = batch.run(*args)
            with patch.object(batch.time, 'time', return_value=2100000000):
                with self.assertRaisesRegex(ValueError, 'kickoff'):
                    batch.run(*args, author='test', backup=self.backup, quiescent=True,
                              expect_state=dry['state_sha256'])
            self.assertFalse(self.backup.exists())
            with patch.object(batch.time, 'time', return_value=1900000000):
                self.assertEqual(batch.run(*args, author='test', backup=self.backup, quiescent=True,
                                           expect_state=dry['state_sha256'])['applied'], 2)
            with patch.object(batch.time, 'time', return_value=2100000000):
                self.assertTrue(batch.run(*args)['replay'])

    def test_self_signed_manifest_is_not_release(self):
        manifest = json.dumps(dict(snapshot_sha256='2'*64, xlsx_sha256=digest(self.xlsx),
                                   rows=self.pins)).encode()
        with self.assertRaisesRegex(ValueError, 'Unaudited'):
            batch.run(self.db, self.registry, self.xlsx, manifest, digest(manifest),
                      backup=self.backup, author='test')
        self.assertFalse(self.backup.exists())

    def test_pilot_restore_and_replay(self):
        dry = self.run_batch(False)
        self.assertEqual((dry['before'], dry['projected'], dry['applied']), (3, 1, 0))
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.queue.stats()['pending'], 3)
        applied = self.run_batch()
        self.assertEqual((applied['before'], applied['after'], applied['applied']), (3, 1, 2))
        self.assertEqual(ReviewQueue(self.db).stats()['pending'], 1)
        self.assertEqual(self.backup.stat().st_mode & 0o777, 0o600)
        restored = self.base / 'restored.sqlite'
        restored.write_bytes(self.backup.read_bytes())
        self.assertEqual(ReviewQueue(restored).stats()['pending'], 3)
        replay = self.run_batch()
        self.assertEqual(replay['applied'], 0)
        self.assertEqual(replay['state_sha256'], applied['state_sha256'])
        self.assertNotEqual(dry['state_sha256'], replay['state_sha256'])
        with batch.closing(batch._open(restored)) as check:
            self.assertEqual(batch._state(check), dry['state_sha256'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM review_audit').fetchone()[0], 2)
        self.assertEqual(self.registry.read_bytes(), self.original_registry)
        self.c.execute("DELETE FROM review_audit")
        with self.assertRaises(ValueError):
            self.run_batch()

    def test_same_revision_drift_and_existing_backup(self):
        self.backup.write_bytes(b'protected')
        with self.assertRaises(FileExistsError):
            self.run_batch()
        self.assertEqual(self.backup.read_bytes(), b'protected')
        self.c.execute('UPDATE review_proposal SET observation_count=2 WHERE proposal_id=?',
                       (self.rows[-1]['proposal_id'],))
        with self.assertRaises(ValueError):
            self.run_batch()
        self.assertEqual(self.queue.stats()['pending'], 3)

    def test_stale_read_or_backup_sidecar_cannot_apply(self):
        old = self.run_batch(False)['state_sha256']
        with self.assertRaisesRegex(ValueError, 'quiescence'):
            self.run_batch(quiescent=False)
        self.c.execute("UPDATE review_proposal SET observation_count=2 WHERE category='odds_anomaly'")
        with self.assertRaisesRegex(ValueError, 'dry-run state'):
            self.run_batch(expected=old)
        Path(str(self.backup) + '-wal').touch()
        with self.assertRaisesRegex(ValueError, 'sidecar'):
            self.run_batch()
        self.assertFalse(self.backup.exists())

    def test_partial_writer_aborts_entire_batch(self):
        apply = ReviewQueue.apply_import
        def partial(queue, *args, **kwargs):
            result = apply(queue, *args, **kwargs)
            result['applied'] -= 1
            return result
        with patch.object(ReviewQueue, 'apply_import', partial), self.assertRaises(ValueError):
            self.run_batch()
        self.assertEqual(self.queue.stats()['pending'], 3)
        self.assertEqual(self.c.execute('SELECT count(*) FROM review_audit').fetchone()[0], 0)
        self.assertEqual(self.c.execute('SELECT count(*) FROM review_import_log').fetchone()[0], 0)

    def test_pin_scope_and_contradiction(self):
        with self.assertRaises(ValueError):
            self.run_batch(pin='0'*64)
        for change in (dict(decision='revoke'), dict(category='odds_anomaly'),
                       dict(research_evidence='guess'), dict(decision_revision=2)):
            self.xlsx = export_proposals_xlsx([self.rows[0], self.rows[1] | change])
            with self.assertRaises(ValueError):
                self.run_batch()
        self.xlsx = export_proposals_xlsx(self.rows)
        self.queue.submit(category='identity', entity_type='event_match', bookmaker='Legacy',
                          source='legacy', native_identifiers={'tipsport_fixture_id': '9',
                           'peer_candidates': [{'bookmaker': 'NikeSK', 'bookmaker_fixture_id': '2'}]})
        with self.assertRaises(ValueError):
            self.run_batch()
        self.assertFalse(self.backup.exists())

    def test_different_official_match_at_same_time(self):
        first = self.rows[0]
        proof = json.loads(first['research_evidence'])
        for change in (dict(home='Spruce'), dict(away='Ash'), dict(competition='Other'),
                       dict(home=proof['away'], away=proof['home']), dict(round='13'),
                       dict(category='women senior'), dict(sport='soccer')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.xlsx = export_proposals_xlsx([first | dict(research_evidence=json.dumps(proof | change)),
                                                  self.rows[1]])
                self.run_batch()
        self.assertFalse(self.backup.exists())

    def test_cross_cohort_even_if_listed_as_an_alias(self):
        pid = self.rows[0]['proposal_id']
        n = json.loads(self.c.execute('SELECT native_identifiers_json FROM review_proposal '
                                     'WHERE proposal_id=?', (pid,)).fetchone()[0])
        home = n['members'][0]['home']
        for variant in ('Women', 'Ž', 'Féminines', '(F)', 'Dorast', 'U-19', 'U21', '23', 'Youth',
                        'Reserves', 'B team', 'II', 'Beach', 'Futsal', 'eSports', 'Virtual'):
            other = home + ' ' + variant
            n['members'][1]['home'] = other
            self.c.execute('UPDATE review_proposal SET native_identifiers_json=? WHERE proposal_id=?',
                           (json.dumps(n), pid))
            row = self.c.execute('SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone()
            self.pins[pid].update(row_sha256=batch._hash_row(row))
            self.pins[pid]['bindings']['home'][home] = [home, other]
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                self.run_batch()
        self.assertFalse(self.backup.exists())

    def test_scheduled_in_past_and_nonofficial_or_secret_url(self):
        proof = json.loads(self.rows[0]['research_evidence'])
        for url in ('https://www.bbc.com/sport/1', 'https://x:y@www.czehockey.cz/game/detail/1',
                    proof['source_url']+'?token=forbidden', proof['source_url']+'#secret',
                    'https://www.czehockey.cz.evil.example/game/detail/1'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                batch._evidence(json.dumps(proof | dict(source_url=url)))
        with self.assertRaises(ValueError):
            batch._evidence(json.dumps(proof | dict(status='scheduled', score='')))

    def test_no_scheduled_or_unpinned_secondary(self):
        proof = json.loads(self.rows[0]['research_evidence'])
        for change in (dict(secondary=proof['secondary'] | dict(source_url='https://example.org/stage')),
                       dict(secondary=proof['secondary'] | dict(source_sha256='')),
                       dict(secondary=proof['secondary'] | dict(source_url=proof['secondary']['source_url']+'#secret')),
                       dict(status='scheduled', score='', local='2099-12-01T11:00:00', utc='2099-12-01T10:00:00+00:00')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                batch._evidence(json.dumps(proof | change))

    def test_counters_cannot_hide_audit_or_log_tampering(self):
        applied = self.run_batch()
        for statement in (
            "UPDATE review_import_log SET summary_json='{}'",
            "UPDATE review_audit SET detail_json='{}'",
            "UPDATE review_audit SET proposal_id=(SELECT proposal_id FROM review_audit LIMIT 1)",
            "UPDATE review_proposal SET reviewer_notes='new' WHERE status='approved'",
            "UPDATE review_proposal SET research_evidence='new' WHERE status='approved'",
            "UPDATE review_proposal SET examples_json='[1]' WHERE status='approved'",
        ):
            with self.subTest(statement=statement):
                self.c.execute('BEGIN IMMEDIATE')
                self.c.execute(statement)
                self.assertNotEqual(batch._state(self.c), applied['state_sha256'])
                self.c.execute('ROLLBACK')
                self.c.execute(statement)
                with self.assertRaises(ValueError):
                    self.run_batch(False)
                with batch.closing(batch._open(self.backup)) as src:
                    src.backup(self.c)
                self.backup.unlink()
                applied = self.run_batch()

    def test_extra_mutation_aborts_import(self):
        write = ReviewQueue.apply_import
        def unexpected(queue, *args, **kwargs):
            result = write(queue, *args, **kwargs)
            queue.db.execute("UPDATE review_proposal SET examples_json='[1]' WHERE category='odds_anomaly'")
            return result
        with patch.object(ReviewQueue, 'apply_import', unexpected), self.assertRaises(ValueError):
            self.run_batch()
        self.assertEqual(self.queue.stats()['pending'], 3)
        self.assertEqual(self.c.execute("SELECT examples_json FROM review_proposal WHERE category='odds_anomaly'").fetchone()[0], '[]')

    def test_disjoint_or_opposing_side_even_if_listed(self):
        pid = self.rows[0]['proposal_id']
        n = json.loads(self.c.execute('SELECT native_identifiers_json FROM review_proposal '
                                     'WHERE proposal_id=?', (pid,)).fetchone()[0])
        home = n['members'][0]['home']
        for other in ('Unrelated Club', 'Elm 1 HK City', 'Oak Elm 1 HK', 'Oak Elm 1'):
            n['members'][1]['home'] = other
            self.c.execute('UPDATE review_proposal SET native_identifiers_json=? WHERE proposal_id=?',
                           (json.dumps(n), pid))
            self.pins[pid]['row_sha256'] = batch._hash_row(self.c.execute(
                'SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone())
            self.pins[pid]['bindings']['home'][home] = sorted([home, other])
            with self.subTest(other=other), self.assertRaises(ValueError):
                self.run_batch()

    def test_resolved_legacy_alternative_and_operator_report(self):
        r = self.queue.submit(category='identity', entity_type='event_match', bookmaker='Legacy', source='prematch-cdp',
            native_identifiers=dict(tipsport_fixture_id='9', tipsport={}, peer_candidates=[]),
            alternative_candidates=['NikeSK#2'])
        self.c.execute("UPDATE review_proposal SET status='corrected' WHERE proposal_id=?", (r['proposal_id'],))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.run_batch()
        self.c.execute("UPDATE review_proposal SET source='inspector_incorrect_match', "
                       "alternative_candidates_json='[]' WHERE proposal_id=?", (r['proposal_id'],))
        with self.assertRaisesRegex(ValueError, 'operator'):
            self.run_batch()
        self.assertFalse(self.backup.exists())

    def test_failed_backup_is_not_left_as_a_restore_point(self):
        with self.assertRaises(sqlite3.OperationalError):
            batch._backup(self.base, self.backup, {})
        self.assertFalse(self.backup.exists())

    def test_sibling_collision_on_tipsport_fid(self):
        self.queue.submit(category='identity', entity_type='event_match', bookmaker='TipsportSK',
            source='prematch-cdp', dedup_key=batch.PREFIX+'1|alternatives:other',
            native_identifiers=dict(tipsport_fixture_id='1', members=[], pairs=[]),
            existing_evidence=dict(collision=True))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.run_batch()

    def test_independent_veto_and_unexpected_trigger(self):
        journal = Path(str(self.registry) + '.incorrect-match-journal.sqlite3')
        journal.touch()
        with self.assertRaises(ValueError):
            self.run_batch()
        journal.unlink()
        self.c.execute('CREATE TRIGGER foreign_writer AFTER UPDATE ON review_proposal '
                       'BEGIN DELETE FROM review_audit; END')
        with self.assertRaises(ValueError):
            self.run_batch()
        self.assertFalse(self.backup.exists())


if __name__ == '__main__':
    unittest.main()
