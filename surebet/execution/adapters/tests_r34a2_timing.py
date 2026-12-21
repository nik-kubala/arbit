import json
import sys
import time
import unittest
from types import SimpleNamespace

from .base import _profile_prepare
from .driver import ActiveCdpClient


class TimingTests(unittest.TestCase):
    def test_only_bounded_numeric_events_survive_prepare(self):
        client = ActiveCdpClient.__new__(ActiveCdpClient)
        client._events = []
        client._broken = False
        client._next_id = 1
        client._default_timeout = 1
        stamp = time.monotonic() + .01
        replies = iter([{'method': 'Network.requestWillBeSent', 'params': {
            'type': 'XHR', 'requestId': 'private-marker', 'timestamp': stamp}},
            {'method': 'Network.responseReceived', 'params': {
            'type': 'XHR', 'requestId': 'private-marker',
            'response': {'url': 'private-marker'}, 'timestamp': stamp + .001}},
            {'method': 'Network.loadingFinished', 'params': {
            'requestId': 'private-marker', 'timestamp': stamp + .002}},
            {'id': 1, 'result': {'value': 'private-marker'}}])
        client._ws = SimpleNamespace(send_text=lambda _: None, recv_text=lambda timeout: json.dumps(next(replies)))
        adapter = SimpleNamespace(_bookmaker='FortunaSK', _driver=SimpleNamespace(_client=client))

        @_profile_prepare
        def run(self, **kw):
            client.send('Runtime.evaluate', {'expression': 'private-marker'})
            return SimpleNamespace(metadata={'timings': {}})

        result = run(adapter, allow_balance_below_stake=True, audit=SimpleNamespace(attempt_id='profile-1'))
        trace = result.metadata['timings']['trace_us']
        self.assertIn('Runtime.evaluate', {name for name, _, _ in trace})
        start, end = next((a, b) for name, a, b in trace if name == 'XHRDone')
        self.assertAlmostEqual(end - start, 2000, delta=1)
        self.assertNotIn('private-marker', json.dumps(result.metadata))
        self.assertEqual(len(client.drain_events()), 3)

    def test_request_flood_cannot_grow_trace_and_failed_ids_are_released(self):
        stamp = time.monotonic() + 1
        def event(kind, i):
            return {'method': 'Network.' + kind, 'params': {'timestamp': stamp, 'type': 'XHR', 'requestId': str(i)}}
        client = ActiveCdpClient.__new__(ActiveCdpClient)
        client._events = [event('requestWillBeSent', i) for i in range(3000)]
        client._events += [event('loadingFinished', 2999), event('loadingFailed', 0),
                           event('requestWillBeSent', 3000), event('loadingFinished', 3000)]
        adapter = SimpleNamespace(_bookmaker='FortunaSK', _driver=SimpleNamespace(_client=client))

        @_profile_prepare
        def run(self, **kw):
            return SimpleNamespace(metadata={'timings': {}})

        result = run(adapter, allow_balance_below_stake=True, audit=SimpleNamespace(attempt_id='profile-1'))
        self.assertEqual([k for k, _, _ in result.metadata['timings']['trace_us']], ['XHRDone'])

    def test_no_tracer_leak_or_profiling_unrelated_prepares(self):
        before = sys.getprofile()

        @_profile_prepare
        def run(self, **kw):
            raise RuntimeError('aborted' if sys.getprofile() is not before else 'normal')

        for book, dry, attempt, outcome in [('MonacoBetSK', True, 'profile-2', 'aborted'),
                                             ('FortunaSK', True, 'regular', 'normal'),
                                             ('FortunaSK', False, 'profile-3', 'normal'),
                                             ('NikeSK', True, 'profile-4', 'normal')]:
            with self.assertRaisesRegex(RuntimeError, outcome):
                run(SimpleNamespace(_bookmaker=book, _driver=None), allow_balance_below_stake=dry,
                    audit=SimpleNamespace(attempt_id=attempt))
            self.assertIs(sys.getprofile(), before)
