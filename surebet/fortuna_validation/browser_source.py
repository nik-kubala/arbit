"""Trvalá diagnostika natívnych browser dát; tento modul nerobí vzdialené požiadavky."""
from __future__ import annotations

import copy
import math
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..fortuna.parse import parse_fixture
from ..fortuna.prematch import _tier
from ..bookmakers.fortuna.hub_source import HubExport
from ..fortuna_feed.hub import PREMATCH_TIERS
from ..fortuna_feed.receiver import Receiver
from .compare import compare_snapshot
from .reference import reference_snapshot, sanitize
from .source import ValidationSource

PUBLIC_ORIGIN = 'https://www.ifortuna.sk'
DEFAULT_SETTINGS = {
    'adaptive': True, 'initial_tabs': 2, 'max_tabs': 8, 'min_navigation_sec': 2,
    'detail_timeout_sec': 45, 'cycle_sec': 1800, 'http_stop_threshold': 0,
}
ACTIVE_STATES = ('STARTING', 'RUNNING', 'PAUSED')


def settings_for(value: dict | None) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - DEFAULT_SETTINGS.keys():
        raise ValueError('Neznáme nastavenie browser zberu.')
    result = {**DEFAULT_SETTINGS, **value}
    if not isinstance(result['adaptive'], bool):
        raise ValueError('adaptive musí byť true alebo false.')
    ranges = {'initial_tabs': (1, 32), 'max_tabs': (1, 32),
              'min_navigation_sec': (0.25, 60),
              'detail_timeout_sec': (5, 300), 'cycle_sec': (5, 86400),
              'http_stop_threshold': (0, 1000000)}
    integers = {'initial_tabs', 'max_tabs', 'http_stop_threshold'}
    for name, (lower, upper) in ranges.items():
        number = result[name]
        if (isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number)
                or not lower <= number <= upper or (name in integers and not isinstance(number, int))):
            raise ValueError(f'{name}: očakávam číslo {lower}–{upper}.')
    if result['initial_tabs'] > result['max_tabs']:
        # Zníženie maxima na jednu kartu je použiteľné bez druhého nastavenia.
        if 'initial_tabs' in value:
            raise ValueError('initial_tabs nesmie prevyšovať max_tabs.')
        result['initial_tabs'] = result['max_tabs']
    return result


def public_url(value: str, *, origin: str = PUBLIC_ORIGIN) -> str | None:
    """Pozitívna politika pre verejnú ponuku; žiadne účty, API ani session query."""
    if not isinstance(value, str) or len(value) > 1500:
        return None
    try:
        parts = urlsplit(value)
        expected = urlsplit(origin)
        if (parts.scheme, parts.netloc) != (expected.scheme, expected.netloc) or parts.fragment:
            return None
        if parts.username or parts.password or '%' in parts.path or '\\' in parts.path:
            return None
        segments = parts.path.strip('/').split('/') if parts.path != '/' else []
        if segments and (segments[0] != 'stavkovanie' or len(segments) > 5):
            return None
        if any(not re.fullmatch(r'[A-Za-z0-9_-]+', segment) for segment in segments):
            return None
        forbidden = {'login', 'logout', 'prihlasenie', 'odhlasenie', 'registracia', 'registration',
                     'account', 'ucet', 'deposit', 'vklad', 'withdrawal', 'vyber', 'bet', 'bets', 'tiket', 'casino', 'livecasino',
                     'auth', 'oauth', 'session', 'profil', 'tikety', 'kupon', 'kupony', 'stavka', 'stavky', 'kasa', 'platba',
                     'platby', 'prenos', 'null', 'undefined', 'statistiky'}
        if any(segment.lower() in forbidden for segment in segments):
            return None
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        allowed = {'tab': {'matches', 'offer'}, 'filter': {'all', 'live'}}
        if len({key for key, _ in pairs}) != len(pairs) or any(val not in allowed.get(key, ()) for key, val in pairs):
            return None
        return urlunsplit((parts.scheme, parts.netloc, parts.path or '/', urlencode(sorted(pairs)), ''))
    except ValueError:
        return None


class BrowserSource(ValidationSource):
    """Tenký adaptér FeedHub -> existujúci model/normalizácia/bundle dashboardu."""

    def __init__(self, storage: Path, receiver: Receiver, *, clock=time.time):
        super().__init__(storage=storage, clock=clock)
        self.receiver = receiver
        self._hub_revision = 0
        self._summary_dirty = False
        self._loaded = True
        self._capture_results: dict[str, tuple[str, list[dict]]] = {}
        self.browser_status = lambda: {}

    def reset(self, receiver: Receiver) -> None:
        with self._lock:
            self.receiver = receiver
            self._records, self._bundles, self._summaries = {}, {}, []
            self._sports, self._categories, self._tournaments = {}, {}, {}
            self._hub_revision = 0
            self._capture_results = {}
            self._summary_dirty = False

    def _rebuild(self, fid: str) -> None:
        record = self._records.get(fid)
        if record is not None:
            self._bundles[fid] = self._bundle_for(fid, record)
            self._summary_dirty = True

    def refresh(self) -> None:
        receiver = self.receiver
        with receiver._lock, self._lock:
            if receiver is not self.receiver:
                return
            catalog = self.receiver.hub.catalog()
            for item in catalog.get('sports', []):
                sid = item.get('id')
                if not sid:
                    continue
                self._sports[sid] = {
                    **item, 'id': sid, 'name': item.get('name'), 'type': item.get('type'),
                    'seo': item.get('seo', item.get('seoName')),
                    'fixtures_count_prematch': item.get('fixtures_count_prematch'),
                    'fixtures_count_live': item.get('fixtures_count_live'),
                    'prematch': item.get('prematch', True), 'live': item.get('live', False),
                }
            for item in catalog.get('categories', []):
                if item.get('id'):
                    self._categories[item['id']] = item
            for item in catalog.get('tournaments', []):
                tid = item.get('id')
                if tid:
                    self._tournaments[tid] = {
                        **item, 'id': tid, 'name': item.get('name'),
                        'sport_id': item.get('sport_id', item.get('sportId')),
                        'category_id': item.get('category_id', item.get('categoryId')),
                        'seo': item.get('seo', item.get('seoName')),
                        'declared_fixtures': item.get('declared_fixtures', item.get('fixturesCount')),
                        'matches_captured': item.get('matches_captured', False),
                        'not_found': item.get('not_found', False), 'live': item.get('live', False),
                    }
            for record in self.receiver.hub.records(since_revision=self._hub_revision):
                fixture = parse_fixture(record['fixture'], 'BROWSER', record.get('detail_at') or self._clock())
                if fixture is None:
                    continue
                self._update_record(
                    fixture.id, fixture=fixture, league_hint=record.get('league'), markets=record['markets'],
                    raw=record.get('raw'), raw_source=record.get('raw_source'),
                    detail_at=record.get('detail_at'), overview_at=record.get('overview_at'),
                    ws_at=record.get('ws_at'), source='BROWSER', complete_detail=record.get('complete_detail', False),
                    stale=record.get('stale', True), stale_reason=record.get('stale_reason'),
                    notes=['BROWSER: natívne odpovede a rámce, nie nezávislá kontrola webového UI.'],
                    run_id=record.get('source_key'), ambiguous=record.get('ambiguous', ()),
                )
                self._records[fixture.id]['parser_issues'] = record.get('parser_issues') or {}
                self._records[fixture.id]['channels']['from_structure'] = record.get('from_structure', False)
                self._records[fixture.id]['reference_source'] = record.get('reference_source')
                self._records[fixture.id]['reference_at'] = record.get('reference_at')
                self._rebuild(fixture.id)
                self._hub_revision = max(self._hub_revision, record.get('revision', 0))
            # LIVE dôveru určuje konkrétny LiveSync socket vrátane heartbeatov, nie vek poslednej zmeny ceny.
            self._expire_snapshots()
            if self._summary_dirty:
                self._summaries = sorted((self._summary_for(fid, rec) for fid, rec in self._records.items()),
                                         key=lambda s: (s['start_ms'] is None, s['start_ms'] or 0, s['id']))
                self._summary_dirty = False

    def _expire_snapshots(self) -> None:
        # LIVE dôveru určuje LiveSync; PREMATCH používa rovnakú vekovú bránu ako scanner.
        now = self._clock()
        for fid, record in self._records.items():
            fixture = record['fixture']
            if record['stale'] or not record['online'] or fixture.kind == 'LIVE':
                continue
            anchor = record['detail_at']
            if anchor is None or anchor > now + 3 or now - anchor > 2 * _tier(PREMATCH_TIERS, fixture, now):
                record['stale'] = True
                record['stale_reason'] = 'uplynulo okno čerstvosti alebo čas snímky nie je dôveryhodný'
                self._rebuild(fid)

    def matches(self) -> list[dict]:
        self.refresh()
        with self._lock:
            return copy.deepcopy(self._summaries)

    def get(self, fixture_id: str) -> dict | None:
        self.refresh()
        with self._lock:
            return copy.deepcopy(self._bundles.get(fixture_id))

    def catalog(self) -> dict:
        self.refresh()
        return super().catalog()

    def _scope(self) -> dict:
        return {'complete_universe': False, 'captured_at': 'natívny browser zber',
                'note': 'Iba natívne dosiahnuté stránky a zachytené odpovede; neznámy globálny menovateľ.',
                'limitations': ['neotvorené alebo nedostupné ligy nemajú potvrdené pokrytie',
                                'BROWSER_REST kontroluje zachovanie parserom, nie nezávislé UI ani nový REST fetch',
                                'po zatvorení detailu sa aktívny LIVE odber skončí; starý detail zostáva viditeľný']}

    def metrics(self) -> dict:
        self.refresh()
        value = super().metrics()
        status, _ = self.receiver.state()
        browser = self.browser_status()
        stats = browser.get('stats') or {}
        value['browser'] = browser
        value['connection'] = {'rest': 'BROWSER' if browser.get('state') in ACTIVE_STATES else 'STOPPED',
                               'ws': status.get('status', 'DISCONNECTED'),
                               'message': browser.get('terminal_reason') or 'Dáta poskytujú iba vlastné natívne Chrome karty.'}
        with self._lock:
            tracked = sum(not record['stale'] and record['fixture'].kind == 'LIVE' for record in self._records.values())
            record_count = len(self._records)
        value['ws'] = {**(status.get('stats') or {}), 'state': status.get('status'),
                       'tracked': tracked,
                       'messages_per_minute': (status.get('stats') or {}).get('messages_per_minute')}
        http_errors = stats.get('http_errors_by_code', stats.get('http_errors', {}))
        value['http'] = {'requests': {'used': stats.get('http_requests', 0)},
                         'requests_per_sec_actual': stats.get('requests_per_sec'),
                         'latency_ms': stats.get('latency_percentiles_ms', {}),
                         'http_errors': http_errors if isinstance(http_errors, dict) else {'total': http_errors}, 'retries': 0}
        elapsed = self._clock() - (browser.get('started_at') or self._clock())
        value['coverage_growth_per_min'] = record_count * 60 / elapsed if elapsed > 0 else None
        return value

    def capture_pair(self, fixture_id: str) -> tuple[dict, dict] | None:
        current = self.get(fixture_id)
        if current is None:
            return None
        receiver = self.receiver
        with receiver._lock:
            if receiver is not self.receiver:
                return None
            capture = next((c for c in receiver.hub.snapshot_captures() if c['fixture_id'] == fixture_id), None)
        if capture is None:
            return None
        fixture_raw = capture.get('fixture')
        fixture = parse_fixture(fixture_raw, 'BROWSER_REST', capture['at']) if isinstance(fixture_raw, dict) else None
        if fixture is None:
            # Neskoršie objavenie mien/orientácie nesmie spätne doplniť neznámy kontext snímky.
            return None
        normalization, diagnostics = self._normalization(fixture, capture['parsed'])
        actual = {**current, 'fixture': asdict(fixture), 'link': fixture.link,
                  'markets': [asdict(m) for m in capture['parsed']], 'raw': copy.deepcopy(capture['raw']),
                  'detail_at': capture['at'], 'overview_at': None, 'ws_at': None, 'stale': False,
                  'complete_detail': True, 'capture_id': capture['capture_id'], 'source': 'BROWSER_REST',
                  'normalization': normalization, 'normalization_diagnostics': diagnostics,
                  'issues': {'parser': copy.deepcopy(capture['parser_issues']),
                             'channels': {'detail': True, 'overview': False},
                             'raw_source': 'detail', 'stale_reason': None,
                             'capture_times': {'detail': True, 'overview': False, 'ws': False},
                             'notes': ['Nemenný pár tej istej natívnej REST odpovede.']}}
        reference = reference_snapshot(capture['raw'], source='BROWSER_REST', captured_at=capture['at'],
                                       fixture_id=fixture_id, fixture=fixture_raw)
        return actual, reference

    def comparison(self, fixture_id: str) -> dict:
        pair = self.capture_pair(fixture_id)
        current = self.get(fixture_id)
        if current is None:
            raise KeyError(fixture_id)
        actual, reference = pair if pair else (current, None)
        return {'actual': actual, 'reference': reference,
                'issues': compare_snapshot(actual, reference, now=reference['captured_at'] if reference else None),
                'verification': 'BROWSER_REST' if reference else 'UNVERIFIED',
                'evidence_note': 'Ten istý natívny REST capture, nezávislá surová projekcia vs existujúci parser. Nie WEB_UI ani nový nezávislý fetch.'}

    def validation_results(self) -> list[dict]:
        self.refresh()
        receiver = self.receiver
        with receiver._lock:
            captures = receiver.hub.snapshot_captures()
        for capture in captures:
            fid = capture['fixture_id']
            with self._lock:
                cached_id = self._capture_results.get(fid, (None,))[0]
            if cached_id != capture['capture_id']:
                try:
                    result = self.comparison(fid)
                except KeyError:
                    continue  # Nový explicitný Start mohol medzitým resetovať celý zdroj.
                if result['actual'].get('capture_id') != capture['capture_id']:
                    continue
                with self._lock:
                    if receiver is self.receiver:
                        self._capture_results[fid] = (capture['capture_id'], result['issues'])
        with self._lock:
            return copy.deepcopy([item for _, issues in self._capture_results.values() for item in issues])

    def close(self) -> None:
        with self.receiver._lock:
            self.receiver.hub.close()


class BrowserController:
    """Párovanie, explicitné príkazy a fail-closed životný cyklus jedného browser behu."""

    def __init__(self, storage: Path, *, clock=time.time, origin: str = PUBLIC_ORIGIN):
        self.clock, self.origin = clock, origin
        self.lock = threading.RLock()
        self.epoch = secrets.token_urlsafe(24)
        self.receiver = Receiver(clock=clock)
        self.source = BrowserSource(storage, self.receiver, clock=clock)
        self.source.browser_status = self.status
        self.export = HubExport(self.receiver.hub, clock=clock, gate=self.export_gate)
        self.receiver_url = 'http://127.0.0.1:8768'
        self.extension_id = self.token = None
        self.state = 'UNPAIRED'
        self.run_id = None
        self.selected = False
        self.settings = dict(DEFAULT_SETTINGS)
        self.command_id = uuid.uuid4().hex
        self.action = 'idle'
        self.revision = 0
        self.extension_seen_at = self.last_ingest_at = self.started_at = None
        self.terminal_reason = None
        self.stats: dict = {}
        self.owned_tabs: list[dict] = []
        self.scanner_export_enabled = False
        self._targets: list[dict] = []
        self._targets_signature = ''
        self.targets_revision = 0
        self._processed_acks: dict[tuple, int] = {}

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    def pair(self, extension_id: str) -> dict:
        if not isinstance(extension_id, str) or not re.fullmatch(r'[a-p]{32}', extension_id):
            raise ValueError('Extension ID musí mať 32 písmen a–p z chrome://extensions.')
        with self.lock:
            if self.active:
                raise RuntimeError('Najprv zastavte browser zber.')
            self.extension_id, self.token = extension_id, secrets.token_urlsafe(32)
            self.state = 'READY'
            self.revision += 1
            return {'extension_id': extension_id, 'token': self.token, 'receiver_epoch': self.epoch,
                    'receiver_url': self.receiver_url}

    def authorized(self, token: str, origin: str | None) -> bool:
        return bool(self.token and origin == f'chrome-extension://{self.extension_id}'
                    and secrets.compare_digest(token, self.token))

    def start(self, value: dict) -> dict:
        if not isinstance(value, dict) or value.get('confirmed') is not True:
            raise ValueError('Browser zber vyžaduje confirmed=true; môže otvoriť celú ponuku v Chrome.')
        settings = settings_for(value.get('settings'))
        with self.lock:
            if not self.extension_id:
                raise ValueError('Najprv spárujte rozšírenie.')
            if self.active:
                raise RuntimeError('Browser zber už beží.')
            with self.receiver._lock:
                self.receiver.hub.close()
            self.receiver = Receiver(clock=self.clock)
            self.source.reset(self.receiver)
            self.export = HubExport(self.receiver.hub, clock=self.clock, gate=self.export_gate)
            self.settings, self.run_id = settings, uuid.uuid4().hex
            self.command_id, self.action = uuid.uuid4().hex, 'start'
            self.state, self.selected = 'STARTING', True
            self.extension_seen_at = self.last_ingest_at = None
            self.started_at = self.clock()
            self.terminal_reason, self.stats, self.owned_tabs = None, {}, []
            self._targets, self._targets_signature = [], ''
            self._processed_acks.clear()
            self.scanner_export_enabled = False
            self.revision += 1
            return self.status()

    def stop(self, reason: str = 'Zastavené používateľom.', *, failed=False) -> dict:
        with self.lock:
            self.action, self.command_id = 'stop', uuid.uuid4().hex
            self.state = 'ERROR' if failed else 'STOPPED'
            self.terminal_reason = reason
            self.scanner_export_enabled = False
            with self.receiver._lock:
                self.receiver.hub.invalidate(reason)
            self.revision += 1
            return self.status()

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            anchor = self.extension_seen_at if self.extension_seen_at is not None else self.started_at
            if self.active and anchor is not None and now - anchor > 15:
                self.action, self.command_id = 'stop', uuid.uuid4().hex
                self.state, self.terminal_reason = 'ERROR', 'Rozšírenie sa neozvalo dlhšie než 15 s; nové Start je nutné.'
                self.scanner_export_enabled = False
                with self.receiver._lock:
                    self.receiver.hub.invalidate(self.terminal_reason)
                self.revision += 1
            status, errors = self.receiver.state()
            return {'paired': bool(self.extension_id), 'extension_id': self.extension_id,
                    'receiver_url': self.receiver_url, 'receiver_epoch': self.epoch,
                    'state': self.state, 'run_id': self.run_id, 'settings': dict(self.settings),
                    'extension_seen_at': self.extension_seen_at, 'last_ingest_at': self.last_ingest_at,
                    'started_at': self.started_at, 'terminal_reason': self.terminal_reason,
                    'stats': copy.deepcopy(self.stats), 'owned_tabs': copy.deepcopy(self.owned_tabs),
                    'issues': errors, 'feed': status, 'scanner_export_enabled': self.scanner_export_enabled,
                    'targets_revision': self.targets_revision}

    def targets(self) -> list[dict]:
        targets: dict[str, dict] = {'entry:home': {'id': 'entry:home', 'url': self.origin + '/',
                                               'kind': 'entry', 'live': False}}
        with self.receiver._lock:
            catalog = self.receiver.hub.catalog()
        for item in catalog.get('sports', []):
            seo = item.get('seo', item.get('seoName'))
            if isinstance(seo, str) and re.fullmatch(r'[A-Za-z0-9_-]+', seo):
                url = public_url(f'{self.origin}/stavkovanie/{seo}?tab=matches&filter=all', origin=self.origin)
                if url:
                    key = 'sport:' + item['id']
                    targets[key] = {'id': key, 'url': url, 'kind': 'sport', 'live': False}
        for value in catalog.get('links', []):
            url = public_url(value.get('url', value.get('href')) if isinstance(value, dict) else value,
                             origin=self.origin)
            if url:
                parts = urlsplit(url)
                length = len(parts.path.strip('/').split('/'))
                # detail zápasu: kurzy sťahuje zberová karta, navigácia iba hľadá zápasy
                if length == 5:
                    continue
                kind = {2: 'sport', 3: 'category', 4: 'tournament'}.get(length, 'entry')
                targets[url] = {'id': 'link:' + url, 'url': url, 'kind': kind,
                                'live': ('filter', 'live') in parse_qsl(parts.query)}
        values = list(targets.values())
        signature = repr(values)
        with self.lock:
            if signature != self._targets_signature:
                self._targets, self._targets_signature = values, signature
                self.targets_revision += 1
            return copy.deepcopy(self._targets)

    def control(self, targets_revision: str | None = None, *, report: dict | None = None) -> dict:
        with self.lock:
            report = report or {}
            # Shoda run+command = rozšírenie tento Start prijalo; ak ho už nevedie (aj READY po reštarte
            # Chrome, ktorý vymaže storage.session), beh skončil a nesmie ostať RUNNING.
            if (self.active and report.get('run_id') == self.run_id
                    and report.get('command_id') == self.command_id
                    and report.get('state') not in (None, *ACTIVE_STATES)):
                ended = report['state'] in ('ERROR', 'STOPPED')
                reason = report.get('reason') or ('extension_stopped' if ended else 'extension_restarted')
                reason = reason if re.fullmatch(r'[a-z][a-z0-9_]{0,59}', reason) else 'extension_stopped'
                self.stop(reason, failed=report['state'] != 'STOPPED')
            self.status()
            self.extension_seen_at = self.clock()
            targets = self.targets() if self.active else []
            value = {'receiver_epoch': self.epoch, 'command_id': self.command_id, 'action': self.action,
                     'run_id': self.run_id, 'settings': dict(self.settings), 'targets_revision': self.targets_revision}
            if str(self.targets_revision) != targets_revision:
                value['targets'] = targets
            if self.active:
                with self.receiver._lock:
                    value['collector'] = self.receiver.hub.collector_plan()
            return value

    def ingest(self, value: dict) -> dict:
        with self.lock:
            if (not isinstance(value, dict) or value.get('receiver_epoch') != self.epoch
                    or not self.active or value.get('run_id') != self.run_id):
                raise RuntimeError('Neplatná epoch/run identita alebo zber už nebeží.')
            ack = self.receiver.ingest(value)
            identity = tuple(ack[key] for key in ('client_instance', 'run_id', 'tab_id', 'generation'))
            previous_ack = self._processed_acks.get(identity, 0)
            if ack.get('ended'):
                self._processed_acks.pop(identity, None)
            else:
                self._processed_acks[identity] = ack['ack']
            self.last_ingest_at = self.extension_seen_at = self.clock()
            retired = ack.get('ended') and ack.get('reason') == 'detached'
            if ack.get('status') == 'gap' or (ack.get('status') == 'invalidated' and not retired):
                self.stop('Strata kontinuity capture; vyžaduje nové výslovné Start.', failed=True)
                return ack
            for message in value.get('messages', []):
                if not previous_ack < message.get('seq', 0) <= ack.get('ack', 0):
                    continue
                if message.get('type') == 'scheduler' and (ack.get('status') == 'ok' or retired):
                    self.stats = sanitize(message.get('stats') or {}, max_items=200)
                    self.owned_tabs = sanitize(message.get('owned_tabs') or [], max_items=33)
                    if self.stats.get('terminal_reason'):
                        reason = str(self.stats['terminal_reason'])
                        self.stop(reason, failed=reason not in ('user_stop', 'controller_stop', 'controller_idle'))
                    elif self.active:
                        self.state = 'RUNNING'
                elif (message.get('status') == 403
                      or (message.get('type') == 'ws_error' and message.get('code') != 'throttled')
                      or message.get('code') in ('challenge', 'denied', 'forbidden')):
                    self.stop('Odmietnutie alebo bezpečnostná výzva; automatické pokračovanie je zakázané.', failed=True)
            self.revision += 1
            return ack

    def export_gate(self) -> tuple[str, ...]:
        """Povolenie čítania pre scanner: iba aktívny beh s výslovne zapnutým exportom."""
        with self.lock:
            self.status()                      # 15 s watchdog môže beh ukončiť práve teraz
            if not self.scanner_export_enabled or not self.active:
                return ('diagnostic_only: Export pre scanner nie je výslovne zapnutý.',)
            return ()

    def odds(self, path: str, query) -> tuple[int, object]:
        """`GET /odds/v1/*` z tohto dashboardu: dávky kontraktu pre `INGEST_REMOTE` scannera."""
        return self.export.respond(path, query)

    def close(self) -> None:
        with self.receiver._lock:
            self.receiver.hub.close()
