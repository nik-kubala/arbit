"""Ohraničené diagnostické behy; bez importu scannera, .env alebo notifikátora."""
from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .compare import compare_snapshot
from .reference import import_reference, reference_snapshot, sanitize

TESTS = (
    ('discovery', 'Discovery Validation'),
    ('snapshot', 'Full Market Snapshot'),
    ('batching', 'REST Overview Batching'),
    ('parser', 'REST vs Parser Comparison'),
    ('websocket', 'Live WebSocket Validation'),
    ('freshness', 'PRE-MATCH Freshness'),
    ('browser', 'Browser/UI Comparison'),
    ('e2e', 'Full End-to-End Validation'),
)


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(sanitize(value), handle, ensure_ascii=False, allow_nan=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_config(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError('Nastavenie musí byť objekt JSON.')
    test = value.get('test', 'parser')
    if test not in dict(TESTS):
        raise ValueError('Neznámy test.')
    mode = value.get('mode', 'OFFLINE')
    if mode not in ('OFFLINE', 'LIVE', 'BROWSER'):
        raise ValueError('Režim musí byť OFFLINE, LIVE alebo BROWSER.')
    if mode == 'LIVE' and value.get('confirm_live') is not True:
        raise ValueError('LIVE vyžaduje výslovné confirm_live=true; rešpektujte podmienky Fortuny.')
    result = {'test': test, 'mode': mode}
    for name, default, upper in (('max_matches', 5, 20), ('max_requests', 100, 200)):
        number = value.get(name, default)
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= upper:
            raise ValueError(f'{name}: celé číslo 1–{upper}.')
        result[name] = number
    rate = value.get('requests_per_sec', 1)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or not 0 < rate <= 1:
        raise ValueError('requests_per_sec: konečné číslo > 0 a ≤ 1 (predvolene 1).')
    result['requests_per_sec'] = float(rate)
    ids = value.get('fixture_ids', [])
    if not isinstance(ids, list) or any(not isinstance(fid, str) or not fid or len(fid) > 200 for fid in ids):
        raise ValueError('fixture_ids: zoznam ID zápasov.')
    if len(ids) > result['max_matches']:
        raise ValueError('Počet vybraných ID presahuje max_matches.')
    result['fixture_ids'] = list(dict.fromkeys(ids))
    if test == 'websocket' and result['max_matches'] > 10:
        raise ValueError('LIVE WebSocket vzorka: najviac 10 zápasov.')
    return result


def issue(bundle: dict | None, kind: str, expected, actual, *, status='INCONCLUSIVE', raw=None) -> dict:
    bundle = bundle or {}
    return {'type': kind, 'severity': 'error' if status == 'FAIL' else 'warning', 'status': status,
            'fixture_id': bundle.get('id'), 'sport': bundle.get('sport_name'),
            'tournament': bundle.get('league'), 'match': bundle.get('fixture', {}).get('name'),
            'market_id': None, 'outcome_id': None, 'expected': expected, 'actual': actual,
            'absolute_difference': None, 'actual_at': bundle.get('detail_at'), 'reference_at': None,
            'reference_source': None, 'link': bundle.get('link'), 'raw': raw}


class ValidationRunner:
    def __init__(self, source, storage: Path):
        self.source, self.storage = source, storage
        self.lock = threading.RLock()
        self.browser = None
        self.runs: dict[str, dict] = {}
        self.references: dict[str, dict] = {}
        self.automatic_references: dict[str, dict] = {}
        self.stops: dict[str, threading.Event] = {}
        self.worker: threading.Thread | None = None
        self.revision = 0
        self.storage.mkdir(parents=True, exist_ok=True)
        for path in self.storage.glob('run-*.json'):
            try:
                run = json.loads(path.read_text(encoding='utf-8'))
                if run.get('status') == 'RUNNING':
                    run.update(status='INCONCLUSIVE', stopped=True, message='Proces skončil pred dokončením behu.')
                if isinstance(run.get('id'), str):
                    self.runs[run['id']] = run
            except (OSError, ValueError, TypeError):
                continue
        path = self.storage / 'references.json'
        if path.exists():
            try:
                self.references = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                self.references = {}

    def list_runs(self) -> list[dict]:
        with self.lock:
            values = sorted(self.runs.values(), key=lambda r: r['started_at'], reverse=True)
            return [copy.deepcopy({k: v for k, v in r.items() if k != 'issues'}) for r in values]

    def get_run(self, run_id: str) -> dict | None:
        with self.lock:
            return copy.deepcopy(self.runs.get(run_id))

    def results(self, run_id=None, errors_only=False) -> list[dict]:
        with self.lock:
            return [copy.deepcopy({**item, 'run_id': run['id']}) for run in self.runs.values()
                    if not run_id or run_id == run['id'] for item in run.get('issues', [])
                    if not errors_only or item.get('status') == 'FAIL']

    def import_reference(self, fixture_id: str, payload) -> dict:
        reference = import_reference(payload, fixture_id)
        with self.lock:
            self.references[fixture_id] = reference
            atomic_json(self.storage / 'references.json', self.references)
            self.revision += 1
        return copy.deepcopy(reference)

    def reference_for(self, bundle: dict, *, imported=True, automatic=True) -> dict | None:
        with self.lock:
            reference = self.references.get(bundle['id']) if imported else None
            if reference is None and automatic:
                reference = self.automatic_references.get(bundle['id'])
            if reference is not None:
                return copy.deepcopy(reference)
        if bundle.get('reference_raw') is not None:
            return reference_snapshot(bundle['reference_raw'], source=bundle.get('reference_source') or 'LOCAL_HAR',
                                      captured_at=bundle['reference_at'], fixture_id=bundle['id'],
                                      fixture=bundle.get('reference_fixture'))
        return None

    def compare(self, fixture_id: str) -> dict:
        browser = self.browser is not None and self.browser.selected
        source = self.browser.source if browser else self.source
        bundle = source.get(fixture_id)
        if bundle is None:
            raise KeyError(fixture_id)
        if browser:
            with self.lock:
                reference = copy.deepcopy(self.references.get(fixture_id))
            if reference is None:
                return source.comparison(fixture_id)
        else:
            reference = self.reference_for(bundle)
        return {'actual': bundle, 'reference': reference, 'issues': compare_snapshot(bundle, reference),
                'verification': reference['source'] if reference else 'UNVERIFIED'}

    def start(self, value: dict) -> dict:
        config = validate_config(value)
        if self.browser is not None:
            if config['mode'] == 'LIVE' and self.browser.selected:
                raise RuntimeError('V browser režime sa priamy LIVE klient nespúšťa; použite BROWSER alebo reštart do OFFLINE.')
            if config['mode'] == 'BROWSER' and not self.browser.selected:
                raise ValueError('Najprv spustite browser zber; BROWSER nečíta historický HAR.')
        with self.lock:
            if self.worker is not None and self.worker.is_alive():
                raise RuntimeError('Už beží jeden test; najprv ho bezpečne zastavte.')
            run_id = uuid.uuid4().hex
            run = {'id': run_id, **config, 'name': dict(TESTS)[config['test']], 'status': 'RUNNING',
                   'started_at': time.time(), 'finished_at': None, 'duration': 0, 'progress': 0,
                   'matches': 0, 'markets': 0, 'outcomes': 0, 'discrepancies': 0, 'http_requests': 0,
                   'requests_per_sec_actual': 0, 'failures': 0, 'retries': 0, 'issues': [], 'checks': [],
                   'message': 'Čaká na spracovanie', 'stopped': False}
            self.runs[run_id] = run
            atomic_json(self.storage / ('run-' + run_id + '.json'), run)
            stop = self.stops[run_id] = threading.Event()
            self.worker = threading.Thread(target=self._execute, args=(run_id, config, stop), daemon=True,
                                           name='fortuna-validation')
            self.worker.start()
            self.revision += 1
            return copy.deepcopy(run)

    def stop(self, run_id: str) -> bool:
        with self.lock:
            event = self.stops.get(run_id)
            if event is None:
                return False
            event.set()
            self.runs[run_id]['message'] = 'Zastavuje sa; dokončí sa už rozbehnutý HTTP request.'
            self.revision += 1
            return True

    def _update(self, run_id: str, **values) -> None:
        with self.lock:
            run = self.runs[run_id]
            run.update(values)
            run['duration'] = round(time.time() - run['started_at'], 3)
            run['discrepancies'] = len(run['issues'])
            self.revision += 1

    def _checks(self, run_id: str, stop: threading.Event, modules: list[str]) -> list[dict]:
        """Samostatný lokálny proces umožní bezpečný Stop aj počas mock WS scenára."""
        checks = []
        root = Path(__file__).resolve().parents[2]
        environment = {**os.environ, 'PYTHONPATH': str(root), 'TELEGRAM_TOKEN': '', 'TELEGRAM_CHAT_ID': '',
                       'TELEGRAM_LIVE_TOKEN': '', 'TELEGRAM_LIVE_CHAT_ID': ''}
        for module in modules:
            if stop.is_set():
                break
            self._update(run_id, message='Lokálny mock/regresia: ' + module)
            with tempfile.TemporaryFile() as log, tempfile.TemporaryDirectory(prefix='fortuna-check-') as cwd:
                child = subprocess.Popen([sys.executable, '-m', module], stdout=log, stderr=subprocess.STDOUT,
                                         cwd=cwd, env=environment)
                try:
                    while child.poll() is None:
                        if stop.wait(0.05):
                            child.terminate()
                            try:
                                child.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                child.kill()
                                child.wait()
                            break
                    log.seek(0)
                    text = log.read(64 * 1024).decode('utf-8', errors='replace')
                    checks.append({'name': module, 'status': 'INCONCLUSIVE' if stop.is_set() else
                                   ('PASS' if child.returncode == 0 else 'FAIL'), 'output': text})
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
            self._update(run_id, checks=checks)
        return checks

    def _execute(self, run_id: str, config: dict, stop: threading.Event) -> None:
        issues, checks, captured_references = [], [], {}
        run_source = self.browser.source if config['mode'] == 'BROWSER' and self.browser is not None else self.source
        historical_source = None
        try:
            if config['mode'] == 'OFFLINE':
                from .source import ValidationSource
                historical_source = run_source = ValidationSource()
                run_source.load_offline()
            if config['mode'] == 'LIVE':
                if config['test'] == 'browser':
                    issues.append(issue(None, 'REFERENCE_UNAVAILABLE', 'Import WEB_UI po povolenej browser kontrole',
                                        'Automatický prístup k Fortune sa nespúšťa bez overených selektorov a podmienok.'))
                else:
                    self.source.run_online(max_matches=config['max_matches'], max_requests=config['max_requests'],
                                           requests_per_sec=config['requests_per_sec'], stop=stop,
                                           fixture_ids=config['fixture_ids'] or None,
                                           live=config['test'] == 'websocket',
                                           overview_batching=config['test'] == 'batching',
                                           reference_reserve=min(config['max_matches'], config['max_requests'] - 1),
                                           progress=lambda progress: self._update(run_id, **progress))
            elif config['mode'] == 'OFFLINE' and config['test'] in ('batching', 'websocket', 'e2e'):
                modules = {'batching': ['surebet.fortuna.tests_prematch'],
                           'websocket': ['surebet.fortuna.tests_live', 'surebet.fortuna.e2e'],
                           'e2e': ['surebet.fortuna_validation.tests', 'surebet.fortuna.tests',
                                   'surebet.fortuna.tests_prematch', 'surebet.fortuna.tests_live',
                                   'surebet.fortuna.e2e']}[config['test']]
                checks = self._checks(run_id, stop, modules)
                for check in checks:
                    if check['status'] == 'FAIL':
                        issues.append(issue(None, 'PARSE_ERROR', 'Lokálny scenár PASS', check['name'],
                                            status='FAIL', raw=check['output']))
            summaries = run_source.matches()
            if config['mode'] == 'LIVE' and config['test'] != 'browser':
                captured = set(self.source.metrics().get('last_online_ids', []))
                summaries = [s for s in summaries if s['id'] in captured]
            if config['fixture_ids']:
                wanted = set(config['fixture_ids'])
                selected = [s for s in summaries if s['id'] in wanted]
                for fid in wanted - {s['id'] for s in selected}:
                    issues.append(issue({'id': fid}, 'REFERENCE_UNAVAILABLE', 'Zachytený zápas v tomto behu',
                                        'Snapshot nebol získaný; nejde o dôkaz odstránenia zápasu.'))
            elif config['test'] in ('parser', 'snapshot', 'e2e', 'browser'):
                selected = [s for s in summaries if s.get('complete_detail')]
            else:
                selected = summaries
            selected = selected[:config['max_matches']]
            count_markets = count_outcomes = processed = 0
            for summary in selected:
                if stop.is_set():
                    break
                bundle = run_source.get(summary['id'])
                if bundle is None:
                    continue
                current_bundle = comparison_bundle = bundle
                reference = self.reference_for(bundle, imported=config['test'] == 'browser',
                                               automatic=config['mode'] == 'LIVE')
                if config['mode'] == 'BROWSER' and config['test'] != 'browser':
                    pair = run_source.capture_pair(bundle['id'])
                    if pair is not None:
                        reference = pair[1]
                        comparison_bundle = pair[0]
                        if config['test'] in ('parser', 'snapshot', 'e2e', 'batching'):
                            bundle = pair[0]
                if config['mode'] == 'LIVE' and config['test'] != 'browser':
                    fetched = self.source.reference_fetch(bundle['id'], stop)
                    if fetched is not None and fetched.ok:
                        reference = reference_snapshot(fetched.data, source='INDEPENDENT_REST',
                                                       captured_at=fetched.finished_at,
                                                       fixture_id=bundle['id'])
                        with self.lock:
                            self.automatic_references[bundle['id']] = reference
                            captured_references[bundle['id']] = reference
                    else:
                        reference = None
                if config['test'] == 'browser' and (not reference or reference['source'] != 'WEB_UI'):
                    issues.append(issue(bundle, 'REFERENCE_UNAVAILABLE', 'Nezávislá WEB_UI snímka',
                                        'Importujte DOM záznam z povolenej kontroly; HAR nie je UI dôkaz.'))
                elif config['test'] != 'discovery':
                    # Parser replay hodnotí stav v čase snímky, nie dnešnú aktuálnosť historického HAR.
                    replay = (config['mode'] == 'OFFLINE' and config['test'] in ('parser', 'snapshot', 'e2e', 'batching', 'websocket')
                              or config['mode'] == 'BROWSER' and reference and reference['source'] == 'BROWSER_REST')
                    now = reference['captured_at'] if replay and reference else None
                    issues.extend(compare_snapshot(comparison_bundle, reference, now=now))
                if config['mode'] == 'BROWSER' and config['test'] in ('freshness', 'websocket', 'e2e'):
                    # Cena/DELETE po REST capture nie je chyba parsera; aktuálna kontinuita sa hodnotí oddelene.
                    if current_bundle.get('stale'):
                        issues.append(issue(current_bundle, 'STALE', 'Aktuálny potvrdený browser detail',
                                            current_bundle.get('stale_reason') or 'STALE'))
                    if not current_bundle.get('complete_detail'):
                        issues.append(issue(current_bundle, 'INCOMPLETE_SNAPSHOT', 'Úplný detail', 'Len overview'))
                    if config['test'] == 'websocket' and current_bundle.get('fixture', {}).get('kind') != 'LIVE':
                        issues.append(issue(current_bundle, 'REFERENCE_UNAVAILABLE', 'Potvrdený LIVE WebSocket',
                                            'PREMATCH snímka nie je dôkaz LIVE kontinuity.'))
                if config['mode'] != 'BROWSER' and config['test'] == 'freshness' and not bundle.get('stale') and not bundle.get('detail_at'):
                    issues.append(issue(bundle, 'INCOMPLETE_SNAPSHOT', 'Úplný čerstvý detail', 'Len overview'))
                processed += 1
                count_markets += len(bundle['markets'])
                count_outcomes += sum(len(m['outcomes']) for m in bundle['markets'])
                self._update(run_id, matches=processed, markets=count_markets, outcomes=count_outcomes,
                             progress=round(processed / max(1, len(selected)) * 95, 1), issues=issues,
                             message=f'Overený zápas {processed}/{len(selected)}')
            if not selected:
                issues.append(issue(None, 'REFERENCE_UNAVAILABLE', 'Aspoň jeden zápas v testovacej vzorke', 'Žiadne dáta'))
            if config['test'] == 'discovery':
                catalog = run_source.catalog()
                issues.append(issue(None, 'REFERENCE_UNAVAILABLE', 'Nezávislý úplný katalóg aktuálnej ponuky',
                                    'Úplný nezávislý katalóg nie je k dispozícii; objavenie, overview a detail sú samostatné dôkazy.', raw=catalog))
            stopped = stop.is_set()
            status = 'INCONCLUSIVE' if stopped else ('FAIL' if any(i['status'] == 'FAIL' for i in issues) else
                     ('INCONCLUSIVE' if issues else 'PASS'))
            metrics = run_source.metrics()
            http = metrics.get('http') or {}
            self._update(run_id, status=status, progress=100 if not stopped else self.runs[run_id]['progress'],
                         issues=issues, checks=checks, stopped=stopped, finished_at=time.time(),
                         failures=sum(i['status'] == 'FAIL' for i in issues),
                         metrics=metrics, http_requests=(http.get('requests') or {}).get('used', 0),
                         requests_per_sec_actual=http.get('requests_per_sec_actual') or 0,
                         retries=http.get('retries', 0), message='Zastavené používateľom' if stopped else
                         ('Dokončené; OFFLINE je historická kontrola, nie dôkaz aktuálnej ponuky.' if config['mode'] == 'OFFLINE' else
                          'Dokončená kontrola zachytených browser dát bez priamych požiadaviek.' if config['mode'] == 'BROWSER' else
                          'Dokončená ohraničená online vzorka.'))
        except Exception as exc:
            issues.append(issue(None, 'PARSE_ERROR', 'Úspešné vykonanie diagnostiky', str(exc), status='FAIL'))
            self._update(run_id, status='FAIL', issues=issues, finished_at=time.time(), failures=1, message=str(exc))
        finally:
            if config['mode'] == 'LIVE':
                try:
                    self.source.finish_online()
                except Exception as exc:
                    issues.append(issue(None, 'PARSE_ERROR', 'Ukončené LIVE spojenie', str(exc), status='FAIL'))
                    self._update(run_id, status='FAIL', issues=issues, finished_at=time.time(), message=str(exc))
            if historical_source is not None:
                historical_source.close()
            with self.lock:
                atomic_json(self.storage / ('run-' + run_id + '.json'), self.runs[run_id])
                atomic_json(self.storage / 'references.json', self.references)
                if captured_references:
                    atomic_json(self.storage / ('reference-' + run_id + '.json'), captured_references)

    def close(self) -> None:
        with self.lock:
            for stop in self.stops.values():
                stop.set()
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join()
        self.source.close()
        if self.browser is not None:
            self.browser.close()
