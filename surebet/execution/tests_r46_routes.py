"""Local-only route transaction tests. No DNS, sockets, Chrome or operator settings."""
import json
import base64
import os
import runpy
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from . import chrome_routes as cr

DEPLOY = Path(__file__).resolve().parents[2] / 'deploy/phase-b/pilot-broker'


class RoutesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / 'proxy.json'
        self.old = dict(scheme='https', host='original.invalid', port=9000, username='example', password='synthetic')
        self.new = dict(self.old, host='updated.invalid')
        self.path.write_text(json.dumps(dict(FortunaSK=self.old, NikeSK=self.old, TipsportSK=dict(mode='direct'))))
        self.path.chmod(0o600)
        self.commit = runpy.run_path(str(DEPLOY / 'phaseb-route-write'))['commit']
        handler = runpy.run_path(str(DEPLOY / 'phaseb-exec-broker'))['ExecBrokerHandler']
        self.handler = handler(audit_dir=root / 'audit', proxy_config=str(self.path),
                               profiles_dir=root, lock_file=str(root / 'test.lock'), env={})
        self.routes = self.handler._routes
        self.events = []
        self.pool = SimpleNamespace(_slots={b:SimpleNamespace(state='off') for b in self.handler._browsers._slots},
            close_slot=lambda b,reason:self.events.append(('close',b)))

    def _seal(self, data, revision, book):
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes, serialization
        key = serialization.load_der_public_key(base64.b64decode(self.routes._public()))
        return base64.b64encode(key.encrypt(json.dumps(data).encode(), padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
            label=(revision + ':' + book).encode()))).decode()

    def test_all_books_including_unconfigured_and_sealed_edit(self):
        status = self.routes.status(self.pool)
        expected = {'NikeSK','Tipos','Synottip','MonacoBetSK','TipsportSK','FortunaSK'}
        self.assertTrue(expected <= status['routes'].keys())
        self.assertTrue(status['routes']['Synottip']['stopped'])
        self.assertEqual(status['routes']['Synottip']['protocol'], 'unconfigured')
        rev = status['revision']
        for scheme in ('http', 'https', 'socks5'):
            candidate = dict(self.new, scheme=scheme)
            data = dict(book='Synottip', affected=['Synottip'], revision=rev,
                        sealed=self._seal(candidate, rev, 'Synottip'))
            with patch('surebet.proxy_probe.probe', return_value=dict(ok=True)) as verify, \
                    patch.object(cr, 'write') as write:
                reply = self.routes.change(self.pool, 'validate', data, lambda _: False)
                self.assertEqual(verify.call_args.args[0], candidate)
                self.assertEqual(reply['validated'], ['Synottip'])
                self.assertFalse(any(x in json.dumps(reply) for x in ('synthetic','invalid','username','password')))
                write.assert_not_called()
        with patch.object(cr, 'validate'), patch.object(cr, 'write', side_effect=lambda stamp, changes:
                self.commit(self.path, os.getuid(), stamp, changes)):
            reply = self.routes.change(self.pool, 'save', data, lambda _: True)
            self.assertEqual(reply['routes']['Synottip']['protocol'], 'socks5')

    def test_blank_credentials_only_on_unchanged_route(self):
        rev = self.routes.revision(['NikeSK'])
        def validate(fields):
            data = dict(book='NikeSK', affected=['NikeSK'], revision=rev,
                        sealed=self._seal(fields, rev, 'NikeSK'))
            self.routes.change(self.pool, 'validate', data, lambda _: False)
        with patch.object(cr, 'validate') as check:
            validate(dict(scheme='https', host='', port=None, username='', password=''))
            self.assertEqual(check.call_args.args[0], self.old)
            validate(dict(self.old, password=''))
            self.assertEqual(check.call_args.args[0], self.old)
            for change in (dict(host='changed.invalid'), dict(port=9999), dict(scheme='http'),
                           dict(username='different')):
                with self.assertRaises(ValueError):
                    validate(dict(self.old, password='', **change))
            self.assertEqual(check.call_count, 2)

    def test_broker_keeps_only_safe_error_code(self):
        req = dict(op='chrome_proxy',action='validate',data=dict(book='NikeSK',
                   revision=self.routes.revision(['NikeSK']),affected=['NikeSK']))
        with patch('surebet.proxy_probe.probe', return_value=dict(ok=False, error='proxy_auth_required_407',
                                                               detail='secret.invalid')):
            result = self.handler.handle(req)
        self.assertEqual(result['error'], 'proxy_auth_required_407')
        self.assertNotIn('secret',json.dumps(result))

    def test_warm_status_never_echoes_invalid_proxy_config(self):
        pool = self.handler._browsers
        (self.path.parent / 'NikeSK').mkdir()
        entry = json.dumps(self.old).encode()
        cases = {
            'unknown key': b'{"secret.invalid": null}',
            'empty JSON': b'',
            'malformed JSON': b'{"secret.invalid":',
            'invalid UTF-8': b'{"secret.invalid": "\xff"}',
            'non-object': b'["secret.invalid"]',
            'duplicate key': b'{"NikeSK":"secret.invalid","NikeSK":' + entry + b'}',
            'duplicate field': b'{"NikeSK":{"host":"secret.invalid",' + entry[1:] + b'}',
            'duplicate alias': b'{"nike":' + entry + b',"NikeSK":' + entry + b'}',
            'invalid alias entry': b'{"nike":null}',
        }

        def unexpected_preflight(config, book):
            self.fail('Invalid proxy configuration reached network preflight')

        broker = pool._launch_slot_locked.__globals__
        with patch.object(pool, 'eligible_warm_bookmakers', return_value=('NikeSK',)), \
                patch.object(pool, '_warm_stagger_sec', 0), \
                patch.object(pool, 'check_host_guard', return_value=(True, '', '')), \
                patch.dict(broker, _load_proxy_route_fail_closed=unexpected_preflight):
            for case, raw in cases.items():
                with self.subTest(case=case):
                    self.path.write_bytes(raw)
                    pool.warm_sync(True, blocking=True)
                    status = self.handler.handle({'op': 'warm_status'})
                    slot = status['warm_pool']['browsers']['NikeSK']
                    self.assertEqual(slot['state'], 'error')
                    self.assertNotIn('secret.invalid', json.dumps(status))
                    self.assertEqual(slot['last_error'], 'ProbeError: proxy_config_error')

    def test_snapshot_uses_canonical_parser_label_and_preserves_writer_alias(self):
        self.path.write_text(json.dumps({'Niké': self.old}))
        probe = self.routes.probe
        with patch.object(probe, '_parse_proxy_entry', wraps=probe._parse_proxy_entry) as parse:
            _, _, routes, names = self.routes._snapshot()
        self.assertEqual(routes['NikeSK'], self.old)
        self.assertEqual(names['NikeSK'], 'Niké')
        self.assertEqual(parse.call_args.args[1], 'NikeSK')

    def test_direct_is_not_a_validated_proxy(self):
        req = dict(op='chrome_proxy', action='validate', data=dict(book='TipsportSK',
                   revision=self.routes.revision(['TipsportSK']), affected=['TipsportSK']))
        result = self.handler.handle(req)
        self.assertNotIn('validated', result)
        self.assertEqual(result['http_status'], 409)

    def test_unknown_journal_fields_fail_closed_without_echo(self):
        rev = self.routes.revision(['NikeSK'])
        self.routes._record(rev, ['NikeSK'], 'legacy.invalid')
        self.routes._record('legacy.invalid', ['FortunaSK'], 'approved')
        self.routes._record(rev, ['legacy.invalid'], 'failed')
        self.routes._record(rev, ['TipsportSK'], 'approved')
        with patch.object(self.routes, '_public', return_value='key'):
            status = self.routes.status(self.pool)
        self.assertTrue(status['routes']['NikeSK']['stopped'])
        self.assertNotIn('legacy.invalid', json.dumps(status))
        self.assertEqual([r['book'] for r in status['history']], ['TipsportSK'])

    def test_registered_config_does_not_require_a_browser_adapter(self):
        config = json.loads(self.path.read_text())
        config['DemoSK'] = self.new
        self.path.write_text(json.dumps(config))
        with patch.object(cr, 'SESSION_BOOKMAKERS', (*cr.SESSION_BOOKMAKERS, 'DemoSK')), \
                patch.object(self.routes, '_public', return_value='key'):
            rows = self.routes.status(self.pool)['routes']
            self.assertEqual(rows['DemoSK']['slot'], 'offline')
            self.assertEqual(rows['NikeSK']['protocol'], 'https')

    def test_slow_dns_during_recycle_stops_slot_within_preflight_budget(self):
        release = threading.Event()
        def delayed(*args, **kwargs):
            release.wait(1.5)
            return []
        def reopen(book):
            return self.routes.probe._load_and_verify_proxy_route(str(self.path), book, tcp_timeout_sec=.05)
        data = dict(book='NikeSK', affected=['NikeSK'], revision=self.routes.revision(['NikeSK']))
        try:
            with patch('socket.getaddrinfo', side_effect=delayed), patch.object(cr, 'validate'), \
                    patch.object(self.routes, '_public', return_value='key'):
                start = time.monotonic()
                status = self.routes.change(self.pool, 'recycle', data, reopen)
                self.assertLess(time.monotonic() - start, .8)
                self.assertTrue(status['partial_failure'])
                self.assertTrue(status['routes']['NikeSK']['stopped'])
        finally:
            release.set()

    def test_compare_swap_and_permissions(self):
        rev, stamp, _, _ = self.routes._snapshot()
        self.commit(self.path,os.getuid(),stamp,{'NikeSK':self.new})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)
        self.assertNotEqual(rev, self.routes.revision(['NikeSK']))
        with self.assertRaises(ValueError):
            self.commit(self.path,os.getuid(),stamp,{'NikeSK':self.old})
        with self.assertRaises(ValueError):
            self.commit(self.path,os.getuid(),self.routes._snapshot()[1],{'NikeSK':dict(mode='direct')})
        self.assertTrue(self.routes._snapshot()[2]['NikeSK']==self.new)

    def test_sequential_recycle_stops_on_failure(self):
        rev = self.routes.revision(['NikeSK'])
        data = dict(book='NikeSK', affected=['FortunaSK','NikeSK'], shared=True, revision=rev,sealed='sealed')
        def reopen(b):
            self.events.append(('reopen',b))
            return b != 'NikeSK'
        def save(expected, changes):
            self.commit(self.path,os.getuid(),expected,changes)
        with patch.object(cr,'validate'), patch.object(cr,'write',save), patch.object(self.routes,'_open',return_value=self.new), patch.object(self.routes,'_public',return_value='key'):
            with self.assertRaises(ValueError):
                self.routes.change(self.pool,'save',dict(data,affected=['NikeSK']),reopen)
            status=self.routes.change(self.pool,'save',data,reopen)
            self.assertEqual(self.events,[('close','FortunaSK'),('reopen','FortunaSK'),('close','NikeSK'),('reopen','NikeSK'),('close','NikeSK')])
            self.assertTrue(status['routes']['NikeSK']['stopped'])
            self.assertFalse(any(x in json.dumps(status) for x in ('synthetic','invalid','9000','username','password')))
            with self.assertRaises(ValueError):
                self.routes.revision(['NikeSK'])
            self.assertEqual(self.routes.revision(['FortunaSK']),status['revision'])
            self.assertEqual(self.routes._snapshot()[2]['NikeSK']['scheme'],'https')

    def test_invalid_route_or_attempt_never_writes(self):
        req = dict(op='chrome_proxy',action='recycle',data=dict(book='NikeSK',revision=self.routes.revision(['NikeSK']),affected=['NikeSK']))
        with patch.object(cr,'validate',side_effect=ValueError('synthetic')), patch.object(cr,'write') as write:
            self.assertNotIn('synthetic',json.dumps(self.handler.handle(req)))
            self.handler._active_attempt_id='busy'
            self.assertEqual(self.handler.handle(req)['http_status'],409)
            write.assert_not_called()
            again = cr.Routes(self.path, self.routes.journal, self.routes.probe)
            self.assertEqual(again._states()[0], {'NikeSK':'failed'})
            with self.assertRaises(ValueError):
                again.revision(['NikeSK'])

    def test_first_failure_stops_group(self):
        books = ['FortunaSK','NikeSK']
        data = dict(book=books[0], affected=books, shared=True, revision=self.routes.revision(books))
        calls = []
        with patch.object(cr, 'validate'), patch.object(self.routes,'_public',return_value='key'):
            status = self.routes.change(self.pool,'recycle',data,calls.append)
        self.assertEqual(calls,books[:1])
        self.assertTrue(status['partial_failure'])
        for book in books:
            self.assertIn(('close',book),self.events)
            with self.assertRaises(ValueError):
                self.routes.revision([book])
