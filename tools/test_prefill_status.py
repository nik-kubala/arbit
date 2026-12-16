"""Dedicated unit tests for passive local helper GET /status in tools/prefill.py (Idea 5.3)."""
from __future__ import annotations

import http.client
from http.client import HTTPMessage
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import prefill
from surebet.inspector.prefill_support import MATRIX_VERSION


class PrefillPassiveStatusTests(unittest.TestCase):
    def _make_get_handler(self, path='/status', host=prefill.HOST, origin=prefill.ORIGIN):
        handler = object.__new__(prefill.Handler)
        handler.path = path
        handler.headers = HTTPMessage()
        if host is not None:
            handler.headers['Host'] = host
        if origin is not None:
            handler.headers['Origin'] = origin
        handler.reply = Mock()
        return handler

    def test_status_same_origin_and_host_strictly_enforced(self):
        cases = [
            (prefill.HOST, prefill.ORIGIN, 200),
            (prefill.HOST, None, 403),
            (prefill.HOST, 'http://evil.test', 403),
            (prefill.HOST, 'http://127.0.0.1:8790', 403),
            (prefill.HOST, 'null', 403),
            ('localhost:18791', prefill.ORIGIN, 403),
            (None, prefill.ORIGIN, 403),
        ]
        for host, origin, expected in cases:
            with self.subTest(host=host, origin=origin):
                h = self._make_get_handler('/status', host=host, origin=origin)
                h.do_GET()
                self.assertEqual(h.reply.call_args.args[0], expected)

        # Neznáma GET cesta sa vždy odmietne.
        h = self._make_get_handler('/prefill', host=prefill.HOST, origin=prefill.ORIGIN)
        h.do_GET()
        self.assertEqual(h.reply.call_args.args[0], 403)

    def test_status_is_strictly_passive_zero_pings_zero_paths_zero_secrets(self):
        h = self._make_get_handler('/status')
        with patch('prefill.sync_playwright') as pw, \
             patch('prefill.subprocess.Popen') as popen, \
             patch('prefill.subprocess.run') as srun, \
             patch('prefill.http.client.HTTPConnection') as hconn:
            h.do_GET()
            pw.assert_not_called()
            popen.assert_not_called()
            srun.assert_not_called()
            hconn.assert_not_called()

        code, body = h.reply.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(body['status'], 'ok')
        self.assertIs(body['ok'], True)
        self.assertIs(body['passive'], True)
        self.assertEqual(body['version'], prefill.HELPER_VERSION)
        self.assertEqual(body['support_matrix_version'], MATRIX_VERSION)
        self.assertIsInstance(body['chrome_ready'], bool)
        self.assertIsInstance(body['busy'], bool)
        self.assertIn(body['state'], ('idle', 'busy'))
        self.assertIsInstance(body['open_guest_windows'], int)
        self.assertIsInstance(body['open_guest_window_warning'], bool)
        self.assertIsInstance(body['active_books'], list)
        self.assertEqual(
            body['profile_empty_slip_click_supported'],
            dict(prefill.PROFILE_EMPTY_SLIP_CLICK_SUPPORTED),
        )
        self.assertIs(body['empty_slip_guard'], True)
        self.assertIs(body['stake_input_guard'], True)
        self.assertEqual(
            body['stake_input_prefill_supported'],
            dict(prefill.STAKE_INPUT_PREFILL_SUPPORTED),
        )
        for book in ('FortunaSK', 'NikeSK', 'Tipos', 'Synottip', 'TipsportSK', 'Stake', 'MonacoBetSK'):
            self.assertIs(body['profile_empty_slip_click_supported'][book], True)
            self.assertIs(body['stake_input_prefill_supported'][book], True)

        # Nikdy nevracia žiadne súborové cesty ani tajomstvá.
        dumped = json.dumps(body)
        self.assertNotIn('/Users/', dumped)
        self.assertNotIn('Google Chrome', dumped)
        self.assertNotIn('proxy.json', dumped)
        self.assertNotIn('surebet-private', dumped)

    def test_status_reports_chrome_ready_busy_guest_warning_and_active_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_chrome = Path(tmp) / 'fake-cft'
            fake_chrome.write_text('bin', encoding='utf-8')
            missing_chrome = Path(tmp) / 'does-not-exist'

            with patch.dict(os.environ, {'CHROME_FOR_TESTING': str(fake_chrome)}):
                self.assertTrue(prefill.status_payload()['chrome_ready'])
            with patch.dict(os.environ, {'CHROME_FOR_TESTING': str(missing_chrome)}):
                self.assertFalse(prefill.status_payload()['chrome_ready'])

        # Busy + active_books + guest window warning (including MonacoBetSK)
        prefill.BUSY.acquire()
        prefill.WINDOWS['FortunaSK'].acquire()
        prefill.WINDOWS['MonacoBetSK'].acquire()
        try:
            with prefill._track_guest_window():
                payload = prefill.status_payload()
                self.assertTrue(payload['busy'])
                self.assertEqual(payload['state'], 'busy')
                self.assertEqual(payload['open_guest_windows'], 1)
                self.assertTrue(payload['open_guest_window_warning'])
                self.assertIn('FortunaSK', payload['active_books'])
                self.assertIn('MonacoBetSK', payload['active_books'])
        finally:
            prefill.WINDOWS['MonacoBetSK'].release()
            prefill.WINDOWS['FortunaSK'].release()
            prefill.BUSY.release()

        after = prefill.status_payload()
        self.assertFalse(after['busy'])
        self.assertEqual(after['state'], 'idle')
        self.assertEqual(after['open_guest_windows'], 0)
        self.assertFalse(after['open_guest_window_warning'])
        self.assertNotIn('FortunaSK', after['active_books'])
        self.assertNotIn('MonacoBetSK', after['active_books'])

    def test_status_live_loopback_http_and_cors_headers(self):
        srv = prefill.ThreadingHTTPServer(('127.0.0.1', 0), prefill.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('GET', '/status', headers={'Host': prefill.HOST, 'Origin': prefill.ORIGIN})
                resp = conn.getresponse()
                data = json.loads(resp.read())
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader('Access-Control-Allow-Origin'), prefill.ORIGIN)
                self.assertEqual(resp.getheader('Access-Control-Allow-Methods'), 'GET')
                self.assertEqual(resp.getheader('Cache-Control'), 'no-store')
                self.assertEqual(data['status'], 'ok')
                self.assertEqual(data['support_matrix_version'], MATRIX_VERSION)

                # Untrusted Origin -> 403
                conn.request('GET', '/status', headers={'Host': prefill.HOST, 'Origin': 'http://evil.invalid'})
                bad = conn.getresponse()
                bad.read()
                self.assertEqual(bad.status, 403)

                # OPTIONS preflight for /status
                conn.request('OPTIONS', '/status', headers={'Host': prefill.HOST, 'Origin': prefill.ORIGIN})
                opt = conn.getresponse()
                opt.read()
                self.assertEqual(opt.status, 200)
                self.assertEqual(opt.getheader('Access-Control-Allow-Methods'), 'GET')
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
