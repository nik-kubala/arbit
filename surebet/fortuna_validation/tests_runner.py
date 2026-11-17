"""Regresie hranice historického replay / aktuálnej referencie a obnovy behu."""
from __future__ import annotations

import copy
import json
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from .runner import ValidationRunner
from .source import ValidationSource


class RecordedOnlineSource:
    """Deterministický transportný výsledok; test nikdy neotvorí externé spojenie."""

    def __init__(self, original, bundle):
        self.original, self.bundle = original, copy.deepcopy(bundle)
        self.capture = True
        self.ids = []
        self.all_ids = set()
        self.hold = None
        self.entered = threading.Event()
        self.finished = False
        stamp = time.time()
        self.bundle.update(source='REST', detail_at=stamp, overview_at=stamp, stale=False)
        for market in self.bundle['markets']:
            market.update(received_at=stamp, source='REST')
        outcome = next(o for m in self.bundle['markets'] for o in m['outcomes'] if o.get('odds', 0) and o['odds'] > 1)
        outcome['odds'] += 0.25
        outcome['raw_odds'] = outcome['odds']

    def run_online(self, *, stop, **kwargs):
        self.entered.set()
        while self.hold is not None and not self.hold.is_set() and not stop.wait(0.01):
            pass
        self.ids = [self.bundle['id']] if self.capture and not stop.is_set() else []
        self.all_ids.update(self.ids)

    def matches(self):
        return self.original.matches()

    def get(self, fid):
        return copy.deepcopy(self.bundle) if fid == self.bundle['id'] else self.original.get(fid)

    def metrics(self):
        return {**self.original.metrics(), 'online_fixture_ids': sorted(self.all_ids),
                'last_online_ids': self.ids}

    def reference_fetch(self, fid, stop):
        return SimpleNamespace(ok=True, data=self.bundle['reference_raw'], finished_at=self.bundle['detail_at'])

    def finish_online(self):
        self.finished = True

    def catalog(self):
        return self.original.catalog()

    def close(self):
        self.original.close()


def finish(runner, config):
    run = runner.start(config)
    runner.worker.join(timeout=30)
    assert not runner.worker.is_alive(), 'Test runner sa nezastavil'
    return runner.get_run(run['id'])


def run():
    with tempfile.TemporaryDirectory(prefix='fortuna-runner-tests-') as directory:
        source = ValidationSource()
        source.load_offline()
        big = next(m for m in source.matches() if m['market_count'] == 1706)
        bundle = source.get(big['id'])
        online = RecordedOnlineSource(source, bundle)
        runner = ValidationRunner(online, Path(directory))
        try:
            imported = runner.import_reference(big['id'], {
                'source': 'LOCAL_HAR', 'captured_at': bundle['reference_at'],
                'fixture_id': big['id'], 'markets': bundle['reference_raw']})
            config = {'test': 'parser', 'mode': 'LIVE', 'confirm_live': True,
                      'fixture_ids': [big['id']], 'max_matches': 1}
            checked = finish(runner, config)
            assert any(i['type'] == 'WRONG_ODDS' for i in checked['issues']), checked
            assert online.finished, 'LIVE spojenie zostalo otvorené po dokončení referencií'
            assert runner.references[big['id']] == imported, 'REST prepísal explicitne importovanú referenciu'
            assert runner.automatic_references[big['id']]['source'] == 'INDEPENDENT_REST'
            # Online bundle úmyselne zostáva zlý. OFFLINE musí znova prehrať pôvodný HAR.
            historical = finish(runner, {**config, 'mode': 'OFFLINE'})
            assert historical['status'] == 'INCONCLUSIVE', historical
            assert all(i['status'] == 'INCONCLUSIVE' for i in historical['issues'])
            assert not any(i['type'] == 'WRONG_ODDS' for i in historical['issues'])
            assert historical['markets'] == 1706 and historical['outcomes'] == 2796
            online.capture = False
            missing_capture = finish(runner, config)
            assert missing_capture['status'] == 'INCONCLUSIVE', missing_capture
            assert any(i['type'] == 'REFERENCE_UNAVAILABLE' for i in missing_capture['issues'])
            assert not any(i['type'] == 'MISSING_MATCH' for i in missing_capture['issues'])
            # RUNNING musí byť na disku už počas práce, aby šiel po páde obnoviť.
            online.hold = threading.Event()
            online.entered.clear()
            pending = runner.start(config)
            assert online.entered.wait(timeout=5)
            saved = json.loads((Path(directory) / ('run-' + pending['id'] + '.json')).read_text())
            assert saved['status'] == 'RUNNING'
            restored = ValidationRunner(ValidationSource(), Path(directory))
            assert restored.get_run(pending['id'])['status'] == 'INCONCLUSIVE'
            restored.close()
            runner.stop(pending['id'])
            runner.worker.join(timeout=10)
            assert not runner.worker.is_alive()
        finally:
            runner.close()
    print('Fortuna validation runner: izolovaný HAR replay, nezávislé referencie, nedostupná vzorka a obnova RUNNING OK')

if __name__ == '__main__':
    run()
