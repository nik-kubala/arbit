"""Zdroje inšpektora: lokálne exporty `/odds/v1` (scanner s INGEST_SERVE=1, `python -m surebet.ingestion serve`,
receiver/panel rozšírenia, devsource). Inšpektor nikdy sám nezbiera ani nevolá stávkovky – číta len dávky,
ktoré už vyzbierali bežiace procesy, cez kurzor (epoch, after): delta, snapshot len pri štarte a obnove.

Každá stávkovka má vlastnú „dráhu“ (Lane): OddsStore (kontinuita a použiteľnosť ako v scanneri), Tracker
(kanál zmien), trvalú históriu (SQLite súbor), zámok a štatistiky. Každý zdroj (export × stávkovka × zdroj)
číta vlastné vlákno s vlastným kurzorom, takže záplava zmien ani výpadok jednej stávkovky nezdrží, nezmaže
ani nepokazí inú. Lokálne čítanie nemá limity stávkoviek: do FAST_HOLD_SEC od poslednej zmeny sa číta každých
FAST_SEC, potom raz za POLL_SEC. Pohľady pre API (záložky, strom, detail, diagnostika) sa skladajú tu.
"""
from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import re
import resource
import shutil
import sys
import tempfile
import threading
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import requests

from .. import config
from ..bookmaker_config import load_bookmaker_config
from ..arbitrage import BOOK_FAMILY
from ..ingestion import bridge, coverage, deeplink, registry
from ..ingestion.adapter import BookmakerInfo
from ..ingestion.contract import OPEN, SNAPSHOT, ContractError, Fixture, Health, from_json
from ..ingestion.refresh import SourceRead
from ..ingestion.store import APPLIED, DUPLICATE, REJECTED, Applied, OddsStore, SourceView, candidate_index_keys, identity_index_keys
from ..ingestion.wire import MAX_CLOCK_SKEW_SEC, TOKEN_HEADER, clock_skew, read_changes
from . import bandwidth
from . import rates as rate_metrics
from . import quality
from .quality_resources import ResourceSampler
from . import resolve
from .history import MIN_FREE_MB, RETAIN_DAYS, RETAIN_MB, History
from .tracker import Track, Tracker

log = logging.getLogger("surebet.inspector")
POLL_SEC = 1.0                  # zdroj bez zmien
FAST_SEC = 0.2                  # krátko po dávke so zmenami (lokálne, stávkovku to nezaťaží)
FAST_HOLD_SEC = 5.0             # ako dlho po poslednej zmene sa číta rýchlo (živý zdroj mení kurzy priebežne)
PUSH_ROOM_SEC = 10.0            # push: spätný tlak histórie čaká kratšie než timeout publishera (30 s)
PULL_FORGET_SEC = 3600          # krátky výpadok zachová diagnostiku; TTL použiteľnosti sa nemení
NEW_SEC = 120.0                 # „Nové“ trvá dve minúty od pozorovania (posiela sa čas, odpočet robí prehliadač)
TRANSPORT_KINDS = {"src_snapshot", "src_resync", "src_gap", "src_error", "src_unreachable", "src_reachable",
                   "src_usable", "src_unusable", "src_forgotten"}


@dataclass(slots=True)
class Endpoint:
    url: str
    origin: str                                     # odkiaľ sa adresa vzala (pre človeka)
    token: str = ""
    reachable: bool | None = None
    error: str | None = None
    last_ok: float | None = None
    listed: set = field(default_factory=set)        # (bookmaker, source) pri poslednom úspešnom čítaní
    removals: dict = field(default_factory=dict, init=False)  # odobratie aj s návratom preruší spojitosť
    list_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    cursor: dict = field(default_factory=dict)      # (bookmaker, source) -> (epoch, seq) | None
    dupes: set = field(default_factory=set)         # zdroje ponúkané aj iným exportom (duplicate_producer; číta prvý vlastník)
    workers: dict = field(default_factory=dict)     # (bookmaker, source) -> vlákno čítania
    pull_locks: dict = field(default_factory=dict)  # (bookmaker, source) -> zámok serializácie _pull
    vectors: dict = field(default_factory=dict)     # (bookmaker, source) -> (url, epoch, seq, token, basis); základ patrí kurzoru


@dataclass(slots=True)
class _Pull:
    ep: Endpoint
    pair: tuple[str, str]
    version: int
    vectors: dict = field(default_factory=dict)    # read_changes mení základ už počas dekódovania

    def commit(self, b, applied: Applied) -> None:
        if applied.resync:
            self.ep.cursor[self.pair] = None
        elif applied.status != DUPLICATE:          # kurzor nikdy dozadu
            self.ep.cursor[self.pair] = (b.epoch, b.seq)
            self.ep.vectors.update(self.vectors)


def _ident_header_sig(bookmaker: str, fx: Fixture) -> tuple:
    """Identity-relevant fields read by `identity_index_keys(bookmaker, fx)`.
    Price-only updates keep this identical, so cached buckets need zero mutations."""
    refs = fx.refs
    refs_t = () if not refs else (tuple(refs.items()) if len(refs) == 1 else tuple(sorted(refs.items())))
    sr = fx.extra.get("sportradar_ids") if (bookmaker == "FortunaSK" and fx.extra) else None
    sr_t = tuple(str(v) for v in sr) if isinstance(sr, (tuple, list)) else None
    return (fx.id, fx.sport, fx.live, fx.start, fx.home, fx.away,
            fx.identity_extra_headers, fx.participant_ids, refs_t, fx.identity_extra_refs, sr_t)


@dataclass(slots=True)
class _IndexedHeader:
    position: int
    revision: tuple | None
    signature: tuple
    keys: tuple


class _StreamIdentCache:
    """V indexe ostávajú len hlavičky. Trhy sa čítajú zo snímky podľa aktuálnej pozície."""
    __slots__ = ("revisions", "rows", "buckets")

    def __init__(self):
        self.revisions: dict | None = None
        self.rows: dict[str, _IndexedHeader] = {}
        self.buckets: dict[tuple, str | set[str]] = {}

    def _drop_keys(self, fid: str, keys: tuple) -> None:
        buckets = self.buckets
        for k in keys:
            b = buckets.get(k)
            if b is None:
                continue
            if type(b) is str:
                if b == fid:
                    del buckets[k]
            else:
                b.discard(fid)
                if len(b) == 1:
                    buckets[k] = next(iter(b))
                elif not b:
                    del buckets[k]

    def sync(self, bookmaker: str, fixtures: tuple[Fixture, ...], revisions: dict) -> None:
        if revisions is self.revisions:
            return
        self.revisions = None
        rows = self.rows
        buckets = self.buckets
        for pos, fx in enumerate(fixtures):
            fid = fx.id
            rev = revisions.get(fid)
            old = rows.get(fid)
            if old is not None:
                old.position = pos  # aj nezmenený zápas sa po odstránení iného môže posunúť
                if rev is not None and old.revision is rev:
                    continue
            sig = _ident_header_sig(bookmaker, fx)
            if old is not None and old.signature == sig:
                old.revision = rev
                continue
            keys = tuple(identity_index_keys(bookmaker, fx))
            if old is not None:
                self._drop_keys(fid, old.keys)
            rows[fid] = _IndexedHeader(pos, rev, sig, keys)
            for k in keys:
                b = buckets.get(k)
                if b is None:
                    buckets[k] = fid
                elif type(b) is str:
                    if b != fid:
                        buckets[k] = {b, fid}
                else:
                    b.add(fid)
        # V úplnom pohľade úložiska sú ID jedinečné. Po doplnení nových
        # zápasov treba hľadať odstránené iba vtedy, ak zostali riadky navyše.
        if not revisions or len(rows) != len(fixtures):
            for fid in rows.keys() - {fx.id for fx in fixtures}:
                self._drop_keys(fid, rows.pop(fid).keys)
        self.revisions = revisions


@dataclass
class Lane:
    """Všetko, čo patrí jednej stávkovke. Iné stávkovky sa jej stavu ani histórie nedotknú."""
    bookmaker: str
    store: OddsStore
    tracker: Tracker
    history: History
    batches: int = 0
    fixtures_in: int = 0
    bytes_in: int = 0
    ingest_sec: float = 0.0
    wait_sec: float = 0.0                           # spätný tlak: čakanie na zápis histórie
    last_batch: float | None = None                 # posledná dávka ktorejkoľvek zdroja (diagnostika dráhy)
    last_at: dict = field(default_factory=dict)     # source -> čas poslednej dávky práve toho zdroja
    rlock: threading.Lock = field(default_factory=threading.Lock)   # pamäť zjednoteného pohľadu
    memo: dict = field(default_factory=dict)        # resolve: zložené trhy zápasov
    static: dict = field(default_factory=dict)      # live -> {fid: bridge._Static}
    _ident_lock: threading.Lock = field(default_factory=threading.Lock)
    _ident_cache: dict[str, _StreamIdentCache] = field(default_factory=dict)
    _cache_epoch: int = 0                          # zmena po zabudnutí ktoréhokoľvek prúdu

    def stats(self) -> dict:
        h = self.history.stats()
        return {"batches": self.batches, "fixtures_in": self.fixtures_in, "bytes_in": self.bytes_in,
                "ingest_ms_avg": round(1000 * self.ingest_sec / self.batches, 2) if self.batches else None,
                "backpressure_sec": round(self.wait_sec, 2), "last_batch": self.last_batch,
                "tracked_fixtures": len(self.tracker.tracks), "seq": self.tracker.seq, "history": h}


@dataclass(slots=True)
class Snapshot:
    """Jeden konzistentný lokálny okamih: kópia všetkých dráh + katalógová autorita.

    Kópia sa robí pod čítacími zámkami všetkých dráh naraz a hneď ich pustí, takže zápis dávok nikdy nečaká
    na výpočet. Súbor producentov sa číta pred zámkami, vlastníctvo exportov spolu so snímkou.
    Stiahnutie trhu sa číta živé pod zámkom trackera:
    novší dôkaz môže bodovú kontrolu len vyradiť, nikdy schváliť."""
    now: float
    views: dict[str, tuple[SourceView, ...]]                  # stávkovka -> zdroje v okamihu snímky
    owners: dict[tuple[str, str], list[str]]                  # (stávkovka, zdroj) -> exporty, ktoré ho ponúkajú
    avail: dict[tuple[str, str], tuple[str | None, int]]      # push prúd -> (prečo nie, priorita producenta)
    lanes: dict[str, Lane]
    waiting: frozenset = field(default_factory=frozenset, kw_only=True)
    _index: dict | None = None
    _by_book: dict = field(default_factory=dict)
    _points: dict = field(default_factory=dict)
    _eligible_streams: list | None = None
    _cache_epochs: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)

    @classmethod
    def build(cls, hub: "Hub", now: float) -> "Snapshot":
        lanes = hub.lanes()
        pairs = [pair for ln in lanes for pair in ln.store.catalogue()]
        avail = hub._available(pairs, now)
        with ExitStack() as stack:
            for ln in lanes:
                stack.enter_context(ln.store.read_lock())
            epochs = {ln.bookmaker: ln._cache_epoch for ln in lanes}
            views = {ln.bookmaker: tuple(ln.store.sources(ln.bookmaker, now)) for ln in lanes}
            owners, waiting = hub._catalogue((bk, v.source) for bk, sources in views.items() for v in sources)
        snap = cls(now, views, owners, avail, {ln.bookmaker: ln for ln in lanes}, waiting=waiting)
        snap._cache_epochs = epochs
        return snap

    def streams(self, bookmaker: str) -> list[resolve.Stream]:
        if bookmaker not in self._by_book:
            self._by_book[bookmaker] = Hub._streams(bookmaker, self.views.get(bookmaker, ()), self.owners, self.avail,
                                                   self.waiting)
        return self._by_book[bookmaker]

    def _entries(self, bookmaker, fid):
        if bookmaker not in self._points:
            points = defaultdict(list)
            for st in self.streams(bookmaker):
                for fx in st.view.fixtures:
                    points[fx.id].append((st, fx))
            self._points[bookmaker] = points
        return self._points[bookmaker].get(fid, ())

    def candidates(self, sport, live, start, refs, native_ids, names=()):
        keys = tuple(candidate_index_keys(sport, live, start, refs, native_ids, names))
        if not keys:
            return
        eligible = self._eligible_streams
        if eligible is None:
            eligible = []
            for book in self.views:
                ln = self.lanes.get(book)
                for st in self.streams(book):
                    pair = book, st.id
                    if st.available and (pair in self.avail or len(self.owners.get(pair, ())) == 1):
                        # OddsStore._dirty mení mapu revízií spolu s n-ticou zápasov.
                        # Výrezy a pohľady bez revízií majú vlastnú značku len pre túto snímku.
                        revs = getattr(st.view, "fixture_revisions", None) if book in self._cache_epochs else None
                        eligible.append((book, st.id, st.view.fixtures, ln, revs or {}))
            self._eligible_streams = eligible
        seen = set()
        hits = []
        for book, sid, fixtures, ln, revisions in eligible:
            if not fixtures:
                continue
            ident_lock = getattr(ln, "_ident_lock", None)
            ident_cache = getattr(ln, "_ident_cache", None)
            if ident_lock is not None and ident_cache is not None:
                with ident_lock:
                    # Staré snímky a ručné výrezy nesmú prepísať index po návrate rovnakého mena.
                    current = self._cache_epochs.get(book) == ln._cache_epoch
                    cache = ident_cache.get(sid) if current else None
                    if cache is None:
                        cache = _StreamIdentCache()
                        if current:
                            ident_cache[sid] = cache
                    cache.sync(book, fixtures, revisions)
                    buckets = cache.buckets
                    rows = cache.rows
                    for key in keys:
                        fids = buckets.get(key)
                        if fids is None:
                            continue
                        if type(fids) is str:
                            ident = (book, sid, fids)
                            if ident not in seen:
                                seen.add(ident)
                                hits.append((book, sid, fixtures[rows[fids].position]))
                        else:
                            for fid in fids:
                                ident = (book, sid, fid)
                                if ident not in seen:
                                    seen.add(ident)
                                    hits.append((book, sid, fixtures[rows[fid].position]))
            else:
                if self._index is None:
                    self._index = defaultdict(dict)
                    for b2, s2, fxs2, _, _revisions in eligible:
                        for fx in fxs2:
                            for k2 in identity_index_keys(b2, fx):
                                self._index[k2][(b2, s2, fx.id)] = fx
                for key in keys:
                    for ident, fx in self._index.get(key, {}).items():
                        if ident[0] == book and ident[1] == sid and ident not in seen:
                            seen.add(ident)
                            hits.append((ident[0], ident[1], fx))
        yield from hits

    def current(self, bookmaker: str, source: str, fixture_id: str, market_id: str | None = None):
        """Bodový stav (`Fixture`, deadline, token) zápasu alebo trhu – len ak je `source` jeho autorita.
        Zdroj, ktorý neponúka ani jeden export (zmizol z katalógu), autorita nie je: nikto ho nepotvrdzuje."""
        streams = self.streams(bookmaker)
        st = next((s for s in streams if s.id == source), None)
        if st is None or not st.available:
            return None
        pair = (bookmaker, source)
        # pull zdroj musí mať práve jedného vlastníka v katalógu (zmiznutý zdroj nikto nepotvrdzuje);
        # push prúd vlastní producent a jeho dostupnosť už stráži Fleet (`avail`)
        if self.avail.get(pair) is None and len(self.owners.get(pair) or ()) != 1:
            return None
        auth = resolve.authority(fixture_id, self._entries(bookmaker, fixture_id), market_id,
                                 Hub._gone(self.lanes[bookmaker], bookmaker))
        if auth.stream is None or auth.stream.id != source:
            return None
        if auth.composite is not auth.fixture:
            if bridge._fixture_reason(auth.composite, self.now):
                return None
            if market_id is not None and not any(m.id == market_id and key and not why
                    for m, key, why, _ in bridge._decide(auth.composite, self.now)):
                return None
        return auth.fixture, auth.deadline, auth.token


def _split_remote(value: str) -> list[str]:
    """INGEST_REMOTE jednej stávkovky môže mať viac producentov oddelených "|" (rovnako ako scanner)."""
    return [u.strip().rstrip("/") for u in (value or "").split("|") if u.strip()]


def endpoints_from_config(extra: list[str] = ()) -> list[Endpoint]:
    """Poradie: výslovné `--export`, INGEST_REMOTE zapnutých kľúčov, lokálny export scannera. Ten istý zdroj
    vo viacerých exportoch (scanner zrkadlí INGEST_REMOTE) číta prvý export, ktorý ho ohlási."""
    out: dict[str, Endpoint] = {}
    token = config.INGEST_REMOTE_TOKEN
    for url in extra:
        out.setdefault(url.rstrip("/"), Endpoint(url.rstrip("/"), "--export", token))
    central = load_bookmaker_config()
    keys = [key for key in config.BOOKMAKERS if central.permits(key)]
    for key in keys:
        for url in _split_remote(config.INGEST_REMOTE.get(key, "")):
            out.setdefault(url, Endpoint(url, f"INGEST_REMOTE {key}", token))
    # prázdna hodnota (napr. `fortuna=`) je to isté ako chýbajúca: kľúč bez exportu nemá zmysel
    if any(not _split_remote(config.INGEST_REMOTE.get(k, "")) for k in keys):
        url = f"http://127.0.0.1:{config.INGEST_PORT}"
        out.setdefault(url, Endpoint(url, "INGEST_PORT (scanner INGEST_SERVE=1 / ingestion serve)", token))
    return list(out.values())


def enabled_from_config(*, central_only: bool = False) -> dict[str, BookmakerInfo]:
    """Centrálne povolené zdroje, alebo výber legacy z BOOKMAKERS."""
    known = registry.infos()
    central = load_bookmaker_config()
    out = {}
    keys = ([key for key in central.bookmakers if central.permits(key)]
            if central.authoritative_source == "bookmakers.json" else [] if central_only else config.BOOKMAKERS)
    for key in keys:
        # Keep the configured tab when discovery fails, without declaring
        # a collector capability for an unknown package.
        info = known.get(key) or BookmakerInfo(key, key, key, "", prematch=False, live=False)
        out[info.bookmaker] = info
    return out


def _endpoint_for(info: BookmakerInfo) -> str:
    urls = _split_remote(config.INGEST_REMOTE.get(info.key, ""))
    return urls[0] if urls else f"http://127.0.0.1:{config.INGEST_PORT}"


def _filename(bookmaker: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", bookmaker)
    if safe != bookmaker:                           # dve rôzne mená nesmú skončiť v tom istom súbore
        safe += "-" + hashlib.sha1(bookmaker.encode()).hexdigest()[:8]
    return safe + ".sqlite"


def coverage_scope(v) -> dict:
    """Úplnosť jedného prúdu len voči rozsahu, ktorý sám deklaroval objavovaním – nikdy úplnosť stávkovky."""
    cov, got = v.coverage, len(v.fixtures)
    if cov is None or cov.complete is None:
        state = "unknown"
    elif not cov.complete or any(cov.pending.values()) or cov.gaps or got < cov.declared.get("fixtures", got):
        state = "incomplete"
    elif "fixtures" not in cov.declared or not v.usable:
        state = "unverified"                        # tvrdí úplnosť bez počtu alebo prúd nie je použiteľný
    else:
        state = "matches_declared"
    return {"state": state, "declared": dict(cov.declared) if cov else None,
            "pending": dict(cov.pending) if cov else None, "gaps": list(cov.gaps) if cov else [],
            "received_fixtures": got}


def rss_mb() -> float:
    """Najvyššia pamäť procesu (ru_maxrss: macOS bajty, Linux KiB)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


class Hub:
    def __init__(self, endpoints: list[Endpoint], enabled: dict[str, BookmakerInfo], clock=time.time,
                 poll_sec: float = POLL_SEC, http=None, timeout: float = 5.0, history_dir: str | None = None,
                 retain_days: float = RETAIN_DAYS, retain_mb: float = RETAIN_MB, fast_sec: float = FAST_SEC,
                 min_free_mb: float = MIN_FREE_MB, families: dict[str, str] | None = None, ops=None,
                 ops_exports: dict[str, str] | None = None):
        self.ops = ops                                   # OpsMonitor (--ops/--host-status), ak je zapnutý
        self._ops_exports = ops_exports or {}
        self.endpoints, self.enabled, self._clock = endpoints, enabled, clock
        self._bookmaker_config = load_bookmaker_config()
        self._disabled_books = {self._bookmaker_config.get(key).bookmaker
                                for key in self._bookmaker_config.disabled_keys()}
        state_file = os.environ.get("SUREBET_SITE_STATES_FILE")
        self._site_states_file = Path(state_file) if state_file else None
        self.cli_families = dict(families or {})       # --family BK=RODINA (autoritatívne, ako register)
        self.fleet = None                               # príjem od producentov (Fleet), ak je zapnutý
        self.processing_extra = None                    # ploché metriky arbitráže A/B do quality.resources.processing
        self.poll_sec, self.fast_sec, self.timeout = poll_sec, fast_sec, timeout
        self._tmp = history_dir is None                 # testy: dočasná história, zmaže ju close()
        self.history_dir = tempfile.mkdtemp(prefix="inspector-history-") if self._tmp else history_dir
        os.makedirs(self.history_dir, exist_ok=True)
        self.retain_days, self.retain_mb, self.min_free_mb = retain_days, retain_mb, min_free_mb
        self._lanes: dict[str, Lane] = {}
        self._stores_lock = threading.RLock()           # spoločný pre všetky dráhy: snímka cez ne naraz
        self._owner: dict[tuple[str, str], Endpoint] = {}
        self._waiting: set[tuple[str, str]] = set()     # staré dáta zostávajú len pre diagnostiku a LIVE veto
        self._active: dict[str, int] = {}               # stávkovka -> počet prijatých push prúdov (strop Fleet.max_lanes)
        self._lock = threading.Lock()
        self._http = http
        self._refresh_fn = None                         # voliteľný hook pre deterministické offline testy revalidácie
        self._local = threading.local()
        self._stop = threading.Event()
        self._close_lock = threading.Lock()
        self._closed = False
        self._started = False
        self._change_lock = threading.Lock()
        self._change_listeners = []
        self._quality_history = quality.QualityHistory(self.history_dir)
        self._traffic = bandwidth.TrafficHistory(self.history_dir)
        self._quality_resources = ResourceSampler()
        self._quality_thread = None
        self._quality_sample = None
        self._quality_counters = {}
        self._quality_catalogue = {}
        self._gc_lock = threading.Lock()
        self._last_full_gc = time.monotonic()
        for bk in enabled:                              # história zapnutých stávkoviek je k dispozícii hneď
            self.lane(bk)

    # ------------------------------------------------------------------ dráhy stávkoviek

    def lane(self, bookmaker: str, create: bool = True) -> Lane | None:
        with self._lock:
            if self._stop.is_set():
                return None
            ln = self._lanes.get(bookmaker)
            if ln is None and create:
                hist = History(os.path.join(self.history_dir, _filename(bookmaker)), self.retain_days,
                               self.retain_mb, self._clock, min_free_mb=self.min_free_mb)
                ln = self._lanes[bookmaker] = Lane(bookmaker, OddsStore(self._clock, identity_index=True,
                                                                       lock=self._stores_lock),
                                                   Tracker(hist, self._clock),
                                                   hist)
                if self._started:
                    hist.start()
            return ln

    def lanes(self) -> list[Lane]:
        with self._lock:
            return list(self._lanes.values())

    def admit(self, bookmaker: str, limit: int) -> Lane | None:
        """Dráha pre nový push prúd; None = zastavenie alebo dosiahnutý `limit`. Počíta sa len to, čo práve
        prijíma dáta – zabudnutý prúd miesto uvoľní (`release`), dráha s históriou ostáva čitateľná."""
        with self._lock:
            if self._stop.is_set() or (bookmaker not in self._active and len(self._active) >= limit):
                return None
            self._active[bookmaker] = self._active.get(bookmaker, 0) + 1
        try:
            ln = self.lane(bookmaker)
            if ln is None:
                self.release(bookmaker)
            return ln
        except BaseException:               # dráha nevznikla (disk a pod.): miesto sa nesmie počítať ako obsadené
            self.release(bookmaker)
            raise

    def release(self, bookmaker: str) -> None:
        """Prúd prestal dráhu držať (zabudnutý): história sa číta ďalej, nový prúd tej istej stávkovky začína
        snímkou, lebo kurzor zabudnutého zdroja v store neexistuje."""
        with self._lock:
            left = self._active.get(bookmaker, 0) - 1
            if left > 0:
                self._active[bookmaker] = left
            else:
                self._active.pop(bookmaker, None)

    def sources(self, now: float | None = None) -> list:
        now = self._clock() if now is None else now
        return [v for ln in self.lanes() for v in ln.store.sources(ln.bookmaker, now)]

    def track(self, key: tuple[str, str, str]) -> Track | None:
        ln = self.lane(key[0], create=False)
        return None if ln is None else ln.tracker.get(key)

    def flush(self) -> None:
        for ln in self.lanes():
            ln.history.flush()

    # ------------------------------------------------------------------ čítanie exportov

    def add_change_listener(self, listener):
        """Register a callback invoked after a batch is committed, never under lane locks."""
        with self._change_lock:
            self._change_listeners.append(listener)

    def _notify_change(self) -> None:
        with self._change_lock:
            listeners = tuple(self._change_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                log.debug("Hub change listener zlyhal", exc_info=True)

    def start(self) -> None:
        with self._lock:
            if self._started or self._stop.is_set():
                return
            self._started = True
            for ln in self._lanes.values():
                ln.history.start()
            for ep in self.endpoints:
                threading.Thread(target=self._loop, args=(ep,), daemon=True, name=f"inspector-{ep.url}").start()
            threading.Thread(target=self._maintain, daemon=True, name="inspector-prune").start()
            self._quality_thread = threading.Thread(target=self._sample_quality_loop, daemon=True,
                                                    name="inspector-quality")
            self._quality_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self.stop()  # pod tým istým zámkom ako lane(); počas dobehu už nevznikne druhá History
            with self._change_lock:
                self._change_listeners.clear()
            if self._quality_thread is not None:
                self._quality_thread.join()
            with self._lock:
                lanes, self._lanes = list(self._lanes.values()), {}
                self._active.clear()
            try:
                with ExitStack() as cleanup:
                    for ln in lanes:
                        cleanup.callback(self._close_lane, ln)
            finally:
                self._closed = True
                if self._tmp:
                    shutil.rmtree(self.history_dir, ignore_errors=True)

    @staticmethod
    def _close_lane(ln: Lane) -> None:
        # Rozpracovaný apply dokončí celú dávku. Nečakáme na sieť ani nedržíme Hub._lock.
        with ln.tracker.lock:
            ln.history.close()

    def _loop(self, ep: Endpoint) -> None:
        """Zoznam zdrojov exportu; každý vlastnený zdroj číta samostatné vlákno (_work)."""
        while not self._stop.is_set():
            for pair in self._list(ep) or ():
                w = ep.workers.get(pair)
                if w is None or not w.is_alive():
                    w = ep.workers[pair] = threading.Thread(target=self._work, args=(ep, pair), daemon=True,
                                                            name=f"inspector-{pair[0]}/{pair[1]}")
                    w.start()
            self._stop.wait(self.poll_sec)

    def _work(self, ep: Endpoint, pair: tuple[str, str]) -> None:
        hot = 0.0                                       # do kedy čítať rýchlo (posledná zmena + FAST_HOLD_SEC)
        while not self._stop.is_set() and ep.reachable and pair in ep.listed:
            if self._pull(ep, pair):
                hot = time.monotonic() + FAST_HOLD_SEC
            self._stop.wait(self.fast_sec if time.monotonic() < hot else self.poll_sec)

    def maybe_full_gc(self, *, min_interval: float | None = None) -> int | None:
        """Riadený úplný GC pri potlačenom gen2 (`gc.get_threshold()[2] >= 1_000_000`).
        Volá sa medzi tickmi v `ArbSearch._loop()` (interval `GC_FULL_SEC`) a ako záchranná
        sieť v `Hub._maintain()`, keď `ArbSearch` nebeží. Na defaultnom GC (testy/bench) no-op."""
        interval = config.GC_FULL_SEC if min_interval is None else float(min_interval)
        if not interval or interval <= 0 or gc.get_threshold()[2] < 1_000_000:
            return None
        now_m = time.monotonic()
        if now_m - self._last_full_gc < interval:
            return None
        if not self._gc_lock.acquire(blocking=False):
            return None
        try:
            now_m = time.monotonic()
            if now_m - self._last_full_gc < interval:
                return None
            t0 = time.perf_counter()
            found = gc.collect()
            self._last_full_gc = time.monotonic()
            log.info("Úplný GC Inspectora: %d nedosiahnuteľných objektov, %.2f s",
                     found, time.perf_counter() - t0)
            return found
        finally:
            self._gc_lock.release()

    def _maintain(self) -> None:
        while not self._stop.wait(30):
            self._expire_pull()
            for ln in self.lanes():
                ln.tracker.prune()
            if self.fleet is not None:
                try:
                    self.fleet.maintain()
                except Exception:  # noqa: BLE001 – údržba nesmie zastaviť čistenie histórie
                    log.exception("údržba producentov zlyhala")
            if config.GC_FULL_SEC:
                # Záchranná sieť len keď ArbSearch nebeží (inak zbiera medzi tickmi po GC_FULL_SEC).
                idle_sec = max(config.GC_FULL_SEC * 1.5, config.GC_FULL_SEC + 60.0)
                self.maybe_full_gc(min_interval=idle_sec)

    def _expire_pull(self) -> None:
        now = self._clock()
        with self._lock:
            # Po odobratí už kurzor neexistuje. Staré údaje bez vlastníka tiež treba upratať.
            stale = []
            for pair in self._waiting | self._owner.keys():
                ep, version = self._ownership(pair)
                if pair[1] in ("prematch", "prematch-cdp") and (ep is None or not ep.reachable):
                    stale.append((pair, ep, version))
        for pair, ep, version in stale:
            lock = self._pull_lock(ep, pair) if ep else None
            if lock and not lock.acquire(blocking=False):
                continue                                  # počas sieťového čítania počkáme na ďalšiu údržbu
            try:
                ln = self.lane(pair[0], create=False)
                if ln is None:
                    continue
                with ln.tracker.lock:
                    view = next((v for v in ln.store.sources(pair[0], now, fixtures=False)
                                 if v.source == pair[1]), None)
                    if view is not None and view.usable:
                        continue
                    # Uchovaj aj nedostupné LIVE zápasy: môžu vetovať zápas z iného prúdu.
                    if any(tr.fx.live for (_, source, _), tr in ln.tracker.tracks.items() if source == pair[1]):
                        continue
                    why = f"PREMATCH export bez dát najmenej {PULL_FORGET_SEC} s"
                    self._forget_locked(ln, pair, why, ep, version, offline_at=now)
            finally:
                if lock:
                    lock.release()

    def _session(self):
        if self._http is not None:
            return self._http
        http = getattr(self._local, "session", None)      # requests.Session nie je bezpečná medzi vláknami
        if http is None:
            http = self._local.session = requests.Session()
        return http

    def _get(self, ep: Endpoint, path: str, **params) -> tuple[object, int]:
        headers = {TOKEN_HEADER: ep.token} if ep.token else {}
        r = self._session().get(ep.url + path, params=params, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        body = r.content
        return json.loads(body), len(body)

    def poll(self, ep: Endpoint) -> None:
        """Jedno synchrónne kolo: zoznam zdrojov a jedno čítanie každého (testy, nástroje)."""
        for pair in self._list(ep) or ():
            self._pull(ep, pair)

    def _native_owner(self, ep, pair) -> int | None:
        """Check current ownership outside any cached search snapshot or store lock."""
        if self.fleet is not None:
            try:
                available = self.fleet.available(*pair, self._clock())
                if available is not None and available[0] is not None:
                    return None
            except Exception:
                return None
        with self._lock:
            if (self._owner.get(pair) is ep and ep.reachable is not False and pair not in self._waiting
                    and pair in ep.listed and len(self._mirrored_locked(pair)) == 1):
                return ep.removals.get(pair, 0)
        return None

    def refresh_market(self, bookmaker: str, source: str, req):
        """Odošle prioritnú požiadavku na revalidáciu (`POST /odds/v1/refresh`) príslušnému exportu
        a po potvrdení okamžite stiahne delta zmeny (`/odds/v1/changes`), aby mal `Hub` čerstvé ceny."""
        from ..ingestion import refresh as refresh_mod

        if self._refresh_fn is not None:
            return self._refresh_fn(bookmaker, source, req)
        if not isinstance(bookmaker, str) or not bookmaker or bookmaker != req.bookmaker:
            return refresh_mod.unproven(req, "bookmaker_mismatch")
        with self._lock:
            ep = self._owner.get((bookmaker, source))
            pair = (bookmaker, source)
            if ep is None:
                for (bk, src), cand_ep in self._owner.items():
                    if bk.lower() == bookmaker.lower():
                        ep, pair = cand_ep, (bk, src)
                        break
        if ep is None:
            return refresh_mod.RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=bookmaker, fixture_id=req.fixture_id,
                status=refresh_mod.STATUS_SOURCE_UNAVAILABLE, error="no_owning_endpoint",
            )
        # --only-export can discover a registered owner absent from enabled. A
        # failed lookup must never select the receiptless Gateway path.
        owner = pair[0]
        info = self.enabled.get(owner)
        if owner not in self.enabled:
            info = next((i for i in registry.infos().values() if i.bookmaker == owner), None)
        mode = refresh_mod.refresh_mode(owner, info)
        if mode is None:
            return refresh_mod.unproven(req, "collector_mismatch")
        started = self._clock()
        ln = None
        if mode == "native":
            if source != "prematch" or pair != (bookmaker, source):
                return refresh_mod.unproven(req, "source_mismatch")
            owner_version = self._native_owner(ep, pair)
            ln = self.lane(bookmaker, create=False)
            if owner_version is None or ln is None:
                return refresh_mod.unproven(req, "source_mismatch")
            fx, before = refresh_mod.remote_target(ln.store, source, req)
            if fx is None:
                return refresh_mod.unproven(req, "source_mismatch")
            if error := refresh_mod.native_request_error(req, fx):
                return refresh_mod.unproven(req, error)
        remaining = max(1.0, min(30.0, float(req.deadline_ms) / 1000.0))
        headers = {TOKEN_HEADER: ep.token} if ep.token else {}
        try:
            r = self._session().post(
                ep.url + "/odds/v1/refresh",
                json=req.to_json(),
                headers=headers,
                timeout=(min(3.0, remaining), remaining + 0.5),
                allow_redirects=False,
            )
            if r.status_code == 404:
                return refresh_mod.RefreshResult(
                    request_id=req.request_id, candidate_id=req.candidate_id,
                    bookmaker=bookmaker, fixture_id=req.fixture_id,
                    status=refresh_mod.STATUS_UNSUPPORTED, error="endpoint_404",
                )
            r.raise_for_status()
            res = refresh_mod.RefreshResult.from_json(r.json())
        except requests.Timeout:
            return refresh_mod.RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=bookmaker, fixture_id=req.fixture_id,
                status=refresh_mod.STATUS_TIMEOUT, error="http_timeout",
            )
        except (requests.RequestException, ValueError, KeyError) as e:
            return refresh_mod.RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=bookmaker, fixture_id=req.fixture_id,
                status=refresh_mod.STATUS_ERROR, error=f"{type(e).__name__}: {e}",
            )
        def pull():
            try:
                _, read = self._read_source(ep, pair)
                if read is not None and ln is not None and self._native_owner(ep, pair) == owner_version:
                    return read
            except Exception:
                log.warning("pull po revalidácii %s zlyhal", pair, exc_info=True)
            return None
        if ln is not None:
            return refresh_mod.reconcile_remote(ln.store, source, req, res, started, pull, before=before)
        if res.ok or res.status == refresh_mod.STATUS_NOT_FOUND:
            pull()
        return res

    def source_state(self, bookmaker: str, source: str, now: float | None = None) -> dict | None:
        """Stav jedného prúdu pre revalidáciu: usable/state/age/deadline. Mlčiaci, ale ešte použiteľný
        prúd (age < ttl) je `usable` — ticho samo osebe neznamená neplatnosť kurzu (baseline #2/#5).
        Fleet dostupnosť (#7): ak producent prúdu nie je dostupný, prúd nie je usable ani keď
        store ešte drží čerstvý stav — inak by revalidator healthy zdroj nesprávne označil za silent."""
        ln = self.lane(bookmaker, create=False)
        if ln is None:
            return None
        now = self._clock() if now is None else now
        for v in ln.store.sources(bookmaker, now, fixtures=False):
            if v.source == source:
                fleet_ok = True
                try:
                    streams = self.streams(bookmaker, now, fixtures=False)
                    match = [s for s in streams if s.source == source]
                    if match:
                        fleet_ok = all(s.available for s in match)
                except Exception:
                    fleet_ok = True
                usable = bool(v.usable and fleet_ok)
                reasons = list(v.reasons)
                if not fleet_ok and "fleet_unavailable" not in reasons:
                    reasons.append("fleet_unavailable")
                return {"bookmaker": v.bookmaker, "source": v.source, "usable": usable,
                        "state": v.state, "reasons": reasons, "age": v.age,
                        "deadline": v.deadline, "epoch": v.epoch, "seq": v.seq,
                        "fleet_available": fleet_ok}

    def _ownership(self, pair):
        ep = self._owner.get(pair)
        return ep, ep.removals.get(pair, 0) if ep else None

    def _same_owner(self, pair, ep, version) -> bool:
        # Identita samotná nestačí: A → B → A môže prebehnúť aj počas jedného čítania.
        return self._owner.get(pair) is ep and (ep is None or ep.removals.get(pair, 0) == version)

    def _claim_locked(self, pair, ep: Endpoint) -> None:
        self._owner[pair] = ep
        ep.cursor.pop(pair, None)
        ep.vectors.pop(pair, None)

    def _release_locked(self, pair) -> None:
        """Pod tracker.lock → _lock (ak už dráha existuje). Nečaká na sieťový prenos."""
        ep = self._owner.pop(pair, None)
        if ep is None:
            return
        ln = self._lanes.get(pair[0])
        if ln and pair[1] in ln.last_at:
            self._waiting.add(pair)
        ep.removals[pair] = ep.removals.get(pair, 0) + 1
        ep.listed = ep.listed - {pair}
        ep.cursor.pop(pair, None)
        ep.vectors.pop(pair, None)
        # Po zabudnutí už niet poslednej dávky, podľa ktorej by nedostupný nástupca
        # expiroval. Jeho stará duplicita nesmie blokovať ani návrat iného exportu.
        new = None
        for other in self.endpoints:
            if pair not in other.dupes:
                continue
            if not other.reachable:
                other.dupes = other.dupes - {pair}
            elif new is None:
                new = other
        if new is not None:
            new.dupes = new.dupes - {pair}
            new.listed = new.listed | {pair}
            self._claim_locked(pair, new)

    def _list(self, ep: Endpoint) -> list[tuple[str, str]] | None:
        """Zdroje, ktoré číta tento export. Chyba prenosu = zdroje bez dávky po ttl samy prejdú do stale."""
        if self._stop.is_set():
            return None
        with ep.list_lock:
            return self._list_locked(ep)

    def _list_locked(self, ep: Endpoint) -> list[tuple[str, str]] | None:
        if self._stop.is_set():
            return None
        attached = any(other is ep for other in self.endpoints)
        try:
            listed = self._get(ep, "/odds/v1/sources")[0] if attached else []
            if not isinstance(listed, list):
                raise ValueError("sources: očakávaný zoznam")
        except (requests.RequestException, ValueError) as e:
            self._unreachable(ep, f"{type(e).__name__}: {e}")
            return None
        if attached and ep.reachable is False:
            log.info("%s: export znovu dostupný", ep.url)
            self._catalogue_event(ep, "src_reachable", f"export {ep.url} znovu dostupný")
        offered = {}
        for s in listed:
            pair = (str(s.get("bookmaker") or ""), str(s.get("source") or "")) if isinstance(s, dict) else ("", "")
            if not all(pair) or pair[0] in self._disabled_books:
                continue
            offered[pair] = None
        with self._lock:
            if self._stop.is_set():                 # katalóg dobehol po stop()
                return None
            active = {id(other) for other in self.endpoints}
            if id(ep) not in active:
                offered.clear()
            else:
                ep.reachable, ep.error, ep.last_ok = True, None, self._clock()
            mine = set()
            for pair in offered:
                if pair not in self._owner:
                    self._claim_locked(pair, ep)
                if self._owner[pair] is ep:
                    mine.add(pair)
            ep.dupes = offered.keys() - mine
            ep.listed = ep.listed | mine
            gone = [(pair, owner, owner.removals.get(pair, 0)) for pair, owner in self._owner.items()
                    if (owner is ep and pair not in offered) or id(owner) not in active]
        # Zámok dráhy je spoločný pre oba exporty. Poradie je vždy tracker → Hub;
        # dobeh starého katalógu nesmie uvoľniť novšiu inkarnáciu toho istého exportu.
        for pair, old, version in gone:
            ln = self.lane(pair[0])
            if ln is None:
                return None
            with ln.tracker.lock, self._lock:
                if self._stop.is_set():
                    return None
                if self._same_owner(pair, old, version):
                    self._release_locked(pair)
        return [pair for pair in offered if pair in ep.listed]

    def _pull_lock(self, ep: Endpoint, pair: tuple[str, str]) -> threading.Lock:
        with self._lock:
            lock = ep.pull_locks.get(pair)
            if lock is None:
                lock = ep.pull_locks[pair] = threading.Lock()
            return lock

    def _pull(self, ep: Endpoint, pair: tuple[str, str]) -> bool:
        """Jedno serializované čítanie zdroja; True ak dávka niečo menila (ďalšie čítanie hneď).
        Zámok kryje čítanie kurzora, fetch, apply aj zápis kurzora naraz — refresh vlákno a poller
        nesmú čítať ten istý kurzor súčasne, inak starší delta apply vytvorí GAP alebo kurzor
        vráti dozadu (pozri baseline-review #3)."""
        changed, _ = self._read_source(ep, pair)
        return changed

    def _read_source(self, ep, pair) -> tuple[bool, SourceRead | None]:
        with self._pull_lock(ep, pair):
            return self._pull_locked(ep, pair)

    def _current_pull(self, pull: _Pull) -> bool:
        ep, pair = pull.ep, pull.pair
        return (not self._stop.is_set() and self._same_owner(pair, ep, pull.version) and pair in ep.listed
                and any(other is ep for other in self.endpoints))

    def _pull_locked(self, ep: Endpoint, pair: tuple[str, str]) -> tuple[bool, SourceRead | None]:
        with self._lock:
            pull = _Pull(ep, pair, ep.removals.get(pair, 0))
            if not self._current_pull(pull):
                return False, None
            epoch, after = ep.cursor.get(pair) or (None, None)
            if pair in ep.vectors:
                pull.vectors[pair] = ep.vectors.pop(pair)
        ln = self.lane(pair[0])
        if ln is None:
            return False, None
        sent = self._clock()
        try:
            path = "/odds/v1/changes"
            params = {"bookmaker": pair[0], "source": pair[1], "epoch": epoch or "",
                      "after": "" if after is None else after, "mc": "1"}
            http = self._session()
            if isinstance(http, requests.Session):
                headers = {TOKEN_HEADER: ep.token} if ep.token else {}
                b, size = read_changes(http, ep.url + path, params, headers, self.timeout,
                                       reader="inspector", cache=pull.vectors)
            else:
                data, size = self._get(ep, path, **params)
                b = from_json(data)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return False, None                  # zdroj medzi dvoma volaniami zanikol
            self._source_error(pull, ln, f"{type(e).__name__}: {e}")
            return False, None
        except (requests.RequestException, ContractError, ValueError, KeyError, TypeError, AttributeError) as e:
            self._source_error(pull, ln, f"{type(e).__name__}: {e}")
            return False, None
        if (b.bookmaker, b.source) != pair:
            self._source_error(pull, ln, f"export vrátil iný zdroj {b.bookmaker}/{b.source}")
            return False, None
        if after is None and b.kind != SNAPSHOT:
            self._source_error(pull, ln, "bez kurzora sa očakáva snímka")
            return False, None
        applied = self._apply(ln, b, size, sent=sent, pull=pull)
        if applied is None or self._stop.is_set():
            return False, None
        changed = bool(b.kind == SNAPSHOT or b.fixtures or b.removed or applied.resync)
        read = SourceRead(*pair, (b.epoch, b.seq)) if applied.status == APPLIED and b.health.usable else None
        return changed, read

    def _apply(self, ln: Lane, b, size: int, room_sec: float = 30.0, sent: float | None = None,
               arrived: float | None = None, pull: _Pull | None = None) -> Applied | None:
        now = self._clock()
        if arrived is not None:                     # push: rozhoduje čas PRIJATIA obálky; čakanie vo fronte
            skew = clock_skew(b.at, arrived, arrived)   # (spätný tlak histórie) nie je rozídenie hodín
        else:                                       # čítanie: okno požiadavky [odoslanie, prijatie]
            skew = clock_skew(b.at, now if sent is None else sent, now)
        if abs(skew) > MAX_CLOCK_SKEW_SEC:
            b = replace(b, health=Health(False, "clock_skew", (f"clock_skew: {skew:+.1f}s",), b.health.ttl))
        started = time.perf_counter()
        ln.history.room(room_sec)                   # spätný tlak len pre túto stávkovku
        waited = time.perf_counter() - started
        with ln.tracker.lock:                       # dávka sa do store a trackera zapíše atomicky
            # Samostatný model spracovania dávky nemá životný cyklus vlákien Hubu.
            stop = getattr(self, "_stop", None)
            if stop is not None and stop.is_set():
                return Applied(REJECTED, "Inspector sa zastavuje")
            if pull is not None and not self._current_pull(pull):
                return None                         # odobratý aj znovu pridelený export: nič nezapíš
            validated: dict[str, Fixture | None] = {}
            applied = ln.store.apply(b, validated=validated)
            snapshot = b.kind == SNAPSHOT and applied.status == APPLIED
            if pull is not None and snapshot and pull.ep.reachable and pull.pair in self._waiting:
                # Nedostupnosť predchodcu nesmie zastaviť meranie kvality jeho nástupcu.
                ln.tracker.source_event(*pull.pair, "src_reachable", "prijatá snímka nového exportu")
            ln.tracker.ingest(b, applied.status, validated)
            if pull is not None:
                pull.commit(b, applied)
                if snapshot:
                    with self._lock:
                        self._waiting.discard(pull.pair)
            ln.batches += 1
            ln.fixtures_in += len(b.fixtures)
            ln.bytes_in += size
            ln.wait_sec += waited
            ln.ingest_sec += time.perf_counter() - started - waited
            ln.last_batch = ln.last_at[b.source] = self._clock()
        if applied.status == APPLIED and bool(b.kind == SNAPSHOT or b.fixtures or b.removed):
            self._notify_change()
        return applied

    # ------------------------------------------------------------------ príjem od producentov (push)

    def push(self, bookmaker: str, stream: str, data: dict, size: int = 0, arrived: float | None = None) -> Applied:
        """Dávka producenta pod menom prúdu `server/inštancia/zdroj`. Epoch/seq/after ostávajú natívne;
        nečitateľná dávka = odmietnutá (prúd čaká na snapshot), presne ako pri čítaní exportu."""
        if bookmaker in self._disabled_books:
            return Applied(REJECTED, "disabled (bookmakers.json)")
        ln = self.lane(bookmaker)
        if ln is None:
            return Applied(REJECTED, "Inspector sa zastavuje")
        try:
            b = from_json({**data, "bookmaker": bookmaker, "source": stream})
        except (ContractError, ValueError, KeyError, TypeError, AttributeError) as e:
            why = f"{type(e).__name__}: {e}"
            with ln.tracker.lock:
                if self._stop.is_set():
                    return Applied(REJECTED, "Inspector sa zastavuje")
                applied = ln.store.reject(bookmaker, stream, why)
                ln.tracker.source_event(bookmaker, stream, "src_error", f"dávka odmietnutá: {why}; čaká sa snapshot")
            return applied
        # prázdny heartbeat nepridá riadky histórie: nečaká za záplavou iného producenta tej istej stávkovky
        return self._apply(ln, b, size, PUSH_ROOM_SEC if b.fixtures or b.removed or b.kind != "delta" else 0.0,
                           arrived=arrived)

    def forget(self, bookmaker: str, stream: str, why: str) -> None:
        pair = bookmaker, stream
        with self._lock:
            if self._stop.is_set():
                return
            ln = self._lanes.get(bookmaker)
            if ln is None:                           # pred prvým čítaním ešte nevznikla dráha
                self._release_locked(pair)
                return
            ep, version = self._ownership(pair)
        with ln.tracker.lock:
            self._forget_locked(ln, pair, why, ep, version)

    def _forget_locked(self, ln, pair, why, ep, version, *, offline_at=None) -> None:
        with self._lock:
            if self._stop.is_set() or not self._same_owner(pair, ep, version):
                return
            if offline_at is not None:
                if ep is not None and ep.reachable is not False:
                    return
                # Po zabudnutí predchodcu až do prvej dávky chýba aj pohľad v store.
                # Posledný úspešný katalóg kontroluj spolu s dostupnosťou tesne pred odobratím.
                last = ln.last_at.get(pair[1], ep.last_ok if ep else None)
                if last is None or offline_at - last < PULL_FORGET_SEC:
                    return
            self._release_locked(pair)
        ln.store.drop_source(*pair)
        ln.last_at.pop(pair[1], None)
        with ln._ident_lock:
            # Zložené trhy môžu patriť viacerým prúdom aj v oboch fázach. Odpoj celé
            # mapy: čitateľ s rlock môže ešte zapisovať a cez _gone čakať na tracker.
            ln.memo, ln.static = {}, {}
            ln._cache_epoch += 1
            ln._ident_cache.pop(pair[1], None)
        ln.tracker.drop_source(*pair, why)
        with self._lock:
            self._waiting.discard(pair)

    # ------------------------------------------------------------------ zjednotený pohľad stávkovky

    def _mirrored(self, bookmaker: str, source: str) -> list[str]:
        """Exporty, ktoré ponúkajú ten istý (stávkovka, zdroj). Číta sa prvý, ale zdroj je nedôveryhodný:
        dve epochy toho istého zdroja by sa striedali, takže scanner ho vyradí celý – dashboard rovnako."""
        with self._lock:
            return self._mirrored_locked((bookmaker, source))

    def _mirrored_locked(self, pair) -> list[str]:
        offers = [ep for ep in self.endpoints if pair in ep.listed or pair in ep.dupes]
        # Bodové kontroly mimo Hub.snapshot tiež vyžadujú práve jedného potvrdeného vlastníka.
        if len(offers) == 1 and (pair in self._waiting or pair not in offers[0].listed):
            return []
        return [ep.url for ep in offers]

    def _catalogue(self, pairs):
        with self._lock:
            owners = {pair: self._mirrored_locked(pair) for pair in pairs}
            waiting = frozenset(pair for pair, urls in owners.items()
                                if not urls and (pair in self._waiting or pair in self._owner))
            return owners, waiting

    def _producer(self, bookmaker: str, source: str) -> str:
        """Identita producenta zdroja: export, ktorý ho ponúka, alebo server/inštancia push prúdu."""
        ep = self._owner.get((bookmaker, source))
        if ep is not None:
            return ep.url
        parts = source.split("/", 2)
        return "/".join(parts[:2]) if len(parts) == 3 else source

    def _available(self, pairs, now: float) -> dict[tuple[str, str], tuple[str | None, int]]:
        """Dostupnosť push prúdov. `Fleet.available` číta súbor producentov (I/O) – nikdy pod zámkou dráhy."""
        if self.fleet is None:
            return {}
        return {pair: self.fleet.available(*pair, now) for pair in pairs}

    @staticmethod
    def _streams(bookmaker: str, views, owners: dict, avail: dict, waiting=()) -> list[resolve.Stream]:
        out = []
        for v in views:
            pair = (bookmaker, v.source)
            av = avail.get(pair)
            why, prio = av if av is not None else (None, 0)
            mirrored = owners.get(pair) or ()
            if len(mirrored) > 1:
                why = f"duplicate_producer: {v.source} ponúka {', '.join(mirrored)}"
            elif pair in waiting:
                why = "čaká sa na snímku exportu"
            out.append(resolve.Stream(v, v.usable and why is None, v.reasons + ((why,) if why else ()), prio))
        return out

    def streams(self, bookmaker: str, now: float | None = None, *, fixtures: bool = True) -> list[resolve.Stream]:
        """Prúdy stávkovky s dostupnosťou: store (medzera, health, ttl) a producent (spojenie, bye, beh)."""
        snap = getattr(self._local, "snap", None)
        if snap is not None:                        # vnorená snímka: rovnaký okamih ako zvyšok výpočtu
            return snap.streams(bookmaker)
        ln = self.lane(bookmaker, create=False)
        if ln is None:
            return []
        now = self._clock() if now is None else now
        with ln.store.read_lock():
            views = ln.store.sources(bookmaker, now, fixtures=fixtures)
            owners, waiting = self._catalogue((bookmaker, v.source) for v in views)
        return self._streams(bookmaker, views, owners, self._available(owners, now), waiting)

    @contextmanager
    def snapshot(self, now: float | None = None, *, reuse: "Snapshot | None" = None):
        """Konzistentná lokálna snímka pre celý výpočet; vnorená dostane tú istú (jeden okamih).

        Vnorená snímka je tá istá aj vtedy, keď volajúci podá iný `now` – jeden výpočet = jeden okamih.
        `reuse` = už zostavená snímka (tieňová dráha porovnania kontroluje v tom istom okamihu ako produkčná)."""
        snap = getattr(self._local, "snap", None)
        if snap is not None:
            yield snap
            return
        self._local.snap = reuse if reuse is not None else Snapshot.build(self, self._clock() if now is None else now)
        try:
            yield self._local.snap
        finally:
            self._local.snap = None

    def current_fixture(self, bookmaker: str, source: str, fixture_id: str, now: float, *,
                        market_id: str | None = None):
        """Bodové čítanie z natívnej ponuky, s rovnakou bránou producenta ako export.

        (Fixture, deadline, token) len ak je `source` práve autorita tohto trhu (`market_id`) alebo zápasu
        (`market_id=None`) v zjednotenom pohľade – víťazná kópia, žiadne neskoršie stiahnutie, jediný
        vlastník v katalógu. Inak None: prúd, ktorý už nie je víťaz alebo zmizol z ponuky, tip neoverí."""
        with self.snapshot(now) as snap:
            return snap.current(bookmaker, source, fixture_id, market_id)

    def identity_candidates(self, sport, live, start, refs, now, *, native_ids=(), names=()):
        with self.snapshot(now) as snap:
            yield from snap.candidates(sport, live, start, refs, native_ids, names)

    @staticmethod
    def _gone(ln: Lane, bookmaker: str):
        def gone(stream: str, fid: str):
            with ln.tracker.lock:
                tr = ln.tracker.tracks.get((bookmaker, stream, fid))
                return dict(tr.gone) if tr is not None and tr.gone else None
        return gone

    def _view_caches(self, ln: Lane) -> tuple[dict, dict]:
        """Bez snímky treba zachytiť obe mapy ešte pred čítaním prúdov. Po forget
        dobehne rozpracovaný výpočet nad odpojenými mapami, stará snímka nad vlastnými."""
        snap = getattr(self._local, "snap", None)
        with ln._ident_lock:
            if snap is not None and snap._cache_epochs.get(ln.bookmaker) != ln._cache_epoch:
                return {}, {}
            return ln.memo, ln.static

    def resolved(self, bookmaker: str, now: float | None = None) -> dict[str, resolve.Resolution]:
        ln = self.lane(bookmaker, create=False)
        if ln is None:
            return {}
        memo, _ = self._view_caches(ln)
        streams = self.streams(bookmaker, now)
        with ln.rlock:
            return resolve.resolve(streams, memo, self._gone(ln, bookmaker))

    def export(self, bookmaker: str, live: bool, now: float, sports: frozenset[str] | None = None):
        """Udalosti pre arbitráž zo zjednoteného pohľadu (bridge pravidlá + pôvod každého trhu v trace)."""
        ln = self.lane(bookmaker, create=False)
        if ln is None:
            return [], bridge.Report(bookmaker, live, now)
        memo, static = self._view_caches(ln)
        streams = self.streams(bookmaker, now)
        with ln.rlock:
            res = resolve.resolve(streams, memo, self._gone(ln, bookmaker))
            return resolve.export(res, bookmaker, live, now, sports, static.setdefault(live, {}))

    def family(self, bookmaker: str) -> dict:
        """Rodina pre arbitráž len z autoritatívnych zdrojov; nejednoznačná alebo neznáma = vyradenie."""
        claims = {}
        if bookmaker in BOOK_FAMILY:
            claims["registry"] = BOOK_FAMILY[bookmaker]
        if bookmaker in self.cli_families:
            claims["cli"] = self.cli_families[bookmaker]
        pf = self.fleet.producers.families() if self.fleet is not None else {}
        if bookmaker in pf:
            claims["producers_file"] = pf[bookmaker]
        values = set(claims.values())
        fam = next(iter(values)) if len(values) == 1 else None
        declared = self.fleet.declared_families(bookmaker) if self.fleet is not None else {}
        return {"family": fam, "claims": claims,
                "problem": None if fam else ("conflict" if values else "unknown"),
                "declared": declared,                   # od producentov: neoverené, len zobrazenie
                "declared_mismatch": sorted(k for k, v in declared.items() if v != fam)}

    def arb_books(self, now: float | None = None) -> tuple[dict[str, list[str]], list[dict]]:
        """(rodina -> stávkovky s dostupným prúdom, vyradené stávkovky s dôvodom)."""
        fams: dict[str, list[str]] = {}
        excluded = []
        for ln in self.lanes():
            bk = ln.bookmaker
            if not any(s.available for s in self.streams(bk, now)):
                continue
            f = self.family(bk)
            if f["family"] is None:
                excluded.append({"bookmaker": bk, "reason": f"family_{f['problem']}", "claims": f["claims"]})
                continue
            fams.setdefault(f["family"], []).append(bk)
        return fams, excluded

    def _source_error(self, pull: _Pull, ln: Lane, why: str) -> None:
        with ln.tracker.lock:
            if not self._current_pull(pull):
                return
            pair = pull.pair
            pull.ep.cursor[pair] = None              # ďalšie čítanie začne snímkou
            log.warning("%s %s/%s: %s", pull.ep.url, pair[0], pair[1], why)
            ln.tracker.source_event(*pair, "src_error", f"čítanie zlyhalo: {why}; ďalšie čítanie = snímka")

    def _catalogue_event(self, ep: Endpoint, kind: str, message: str) -> None:
        with self._lock:
            sources = [(pair, ep.removals.get(pair, 0)) for pair in ep.listed]
        for pair, version in sources:
            ln = self.lane(pair[0])
            if ln is None:
                return
            with ln.tracker.lock:
                if not self._stop.is_set() and self._same_owner(pair, ep, version):
                    ln.tracker.source_event(*pair, kind, message)

    def _unreachable(self, ep: Endpoint, why: str) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            changed = ep.reachable is not False
            ep.reachable, ep.error = False, why
        if changed:
            log.warning("%s: export nedostupný (%s)", ep.url, why)
            self._catalogue_event(ep, "src_unreachable", f"export {ep.url} nedostupný: {why}")

    # ------------------------------------------------------------------ záložky

    def books(self) -> dict:
        now = self._clock()
        with self._lock:
            owners = dict(self._owner)
        names = list(self.enabled)
        for ep in self.endpoints:
            for bk, _src in sorted(ep.listed):
                if bk not in names:
                    names.append(bk)
        for ln in self.lanes():                     # dráhy založené príjmom od producentov
            if ln.bookmaker not in names:
                names.append(ln.bookmaker)
        by_url = {ep.url: ep for ep in self.endpoints}
        family_count: dict[str, int] = {}
        rows = []
        for bk in names:
            info = self.enabled.get(bk)
            srcs = []
            streams = sorted(self.streams(bk, now), key=lambda s: s.id)
            for st in streams:
                v = st.view
                push = self.fleet.available(bk, v.source, now) if self.fleet is not None else None
                ep = owners.get((bk, v.source))
                listed = ep is not None and (bk, v.source) in ep.listed
                if info is None and not listed and push is None:
                    continue                        # zdroj mimo BOOKMAKERS, ktorý export už neponúka
                live = sum(1 for f in v.fixtures if f.live)
                server, instance, native = v.source.split("/", 2) if push is not None else (None, None, v.source)
                srcs.append({"source": v.source, "kind": "push" if push is not None else "pull",
                             "server": server, "instance": instance, "native": native,
                             "usable": v.usable, "available": st.available, "state": v.state,
                             "reasons": list(st.why), "priority": st.priority,
                             "age": None if v.age is None else round(v.age, 1), "fixtures": len(v.fixtures),
                             "live": live, "prematch": len(v.fixtures) - live, "epoch": v.epoch, "seq": v.seq,
                             "endpoint": ep.url if ep else None, "reachable": ep.reachable if ep else None,
                             "listed": listed, "offering": coverage_scope(v)})
            if info is None and not srcs:
                continue
            ep = by_url.get(_endpoint_for(info)) if info else None
            if not srcs:
                state = "unreachable" if ep is not None and ep.reachable is False else "waiting"
            elif all(s["available"] for s in srcs):
                state = "ok"
            elif any(s["available"] for s in srcs):
                state = "partial"
            else:
                state = "unreachable" if all(s["reachable"] is False for s in srcs) else "degraded"
            fam = self.family(bk)
            family = fam["family"] or bk                # zobrazenie; arbitráž neznámu rodinu vyradí
            family_count[family] = family_count.get(family, 0) + 1
            site = (info.site if info else "") or next(
                (i.site for i in registry.infos().values() if i.bookmaker == bk), "")
            ln = self.lane(bk, create=False)
            rows.append({"bookmaker": bk, "key": info.key if info else None, "family": family, "family_info": fam,
                         "site": site, "enabled": info is not None, "state": state, "sources": srcs,
                         "endpoint": (ep.url if ep else None) or next((s["endpoint"] for s in srcs), None),
                         "endpoint_error": ep.error if ep else None,
                         "fixtures": sum(s["fixtures"] for s in srcs),
                         "usable": any(s["available"] for s in srcs),
                         "coverage": self._received(bk, now) if srcs else None,
                         "offering": {"state": "not_verified",
                                      "note": "úplnosť ponuky stávkovky sa neoveruje; pri zdrojoch je len "
                                              "zhoda s ich vlastným deklarovaným rozsahom"},
                         "feed": {"epoch": ln.tracker.epoch, "seq": ln.tracker.seq} if ln else None})
        for r in rows:                              # čitateľný názov: rodina, pri zhode rodín technická identita
            r["name"] = r["family"] if family_count[r["family"]] == 1 else r["bookmaker"]
        return {"now": now, "books": rows,
                "endpoints": [{"url": ep.url, "origin": ep.origin, "reachable": ep.reachable, "error": ep.error,
                               "last_ok": ep.last_ok, "sources": sorted(f"{b}/{s}" for b, s in ep.listed),
                               "mirrored": sorted(f"{b}/{s}" for b, s in ep.dupes)} for ep in self.endpoints],
                "configured": list(config.BOOKMAKERS), "history_dir": os.path.abspath(self.history_dir),
                "ingest": self.fleet is not None}

    # ------------------------------------------------------------------ producenti: konflikty, prevádzka

    def conflicts(self, now: float | None = None) -> list[dict]:
        """duplicate_producer (ten istý (stávkovka, zdroj) na viacerých exportoch) a multiple_producers
        (dva rôzne použiteľné zdroje tej istej stávkovky s rovnakým režimom prematch/live). Generické: žiadne
        mená stávkoviek v kóde; čítanie drží prvý vlastník (dupes), ostatné len hlásia konflikt."""
        now = self._clock() if now is None else now
        out = []
        with self._lock:
            for ep in self.endpoints:
                for bk, src in sorted(ep.dupes):
                    owner = self._owner.get((bk, src))
                    if owner is not None and (bk, src) in owner.listed and any(o is owner for o in self.endpoints):
                        out.append({"kind": "duplicate_producer", "bookmaker": bk, "source": src,
                                    "conflict": f"{bk}/{src}", "duplicate_export": ep.url, "owner_export": owner.url})
        for bk in sorted({ln.bookmaker for ln in self.lanes()}):
            for mode in ("prematch", "live"):
                usable = [st.id for st in self.streams(bk, now) if st.available
                          and any(f.live == (mode == "live") and f.markets for f in st.view.fixtures)]
                # dve vetvy toho istého producenta (jeden export, jedna inštancia) nie sú dva producenti
                producers = {self._producer(bk, sid) for sid in usable}
                if len(producers) > 1:
                    out.append({"kind": "multiple_producers", "bookmaker": bk, "mode": mode,
                                "sources": sorted(set(usable)), "producers": sorted(producers)})
        return out

    def _collect_quality(self, now, native, collectors, entries):
        modes, per_src, result, counters = {}, {}, [], {}
        seen = set()
        for ln in self.lanes():
            for st in self.streams(ln.bookmaker, now):
                v = st.view
                book, source = v.bookmaker, v.source
                groups = quality.summarize(v.fixtures, now, eligible=st.available,
                                           rejected_markets=bool(v.counters.get("rejected_markets")),
                                           passive=quality.passive_source(book, source))
                total = Counter()
                sports = set()
                market_age = Counter()
                confirmed = None        # najnovšie potvrdenie trhu ≠ príjem dávky (last_batch) ≠ čas dávky producenta
                matched = [c for c in collectors if not c.get("aux") and c.get("bookmaker") == book
                           and (c.get("source") or {}).get("name") == source]
                collector = matched[0] if len(matched) == 1 else None
                state = (collector or {}).get("state")
                if not groups:
                    live = source == "live" or source.endswith(":live")
                    groups = {live: {"coverage": None, "freshness": None}}
                for live, ag in groups.items():
                    mode = "live" if live else "prematch"
                    key = book, source, mode
                    seen.add((book, source))
                    cov, freshness = ag["coverage"], ag["freshness"]
                    owner = self._owner.get((book, source))
                    report, producer = native.get((book, mode, owner.url if owner else None), (None, None))
                    if report and (not st.available or collector or source != mode or
                                   not 0 <= now - report["at"] <= rate_metrics.STALE_SEC):
                        report = None
                    rate = quality.request_rate(entries, book, mode, source, collector, native=producer)
                    if cov is not None:
                        total.update({k: cov[k] for k in ("markets", "selections")})
                        total.update({mode: cov["received"], "priced": ag["priced"], "eligible": ag["eligible"]})
                        sports.update(ag["mapped_sports"])
                        m = freshness["market"]
                        market_age.update(m["bands"])
                        market_age.update(expired=m["expired"], unknown=m["unknown"])
                        if m["newest_at"] is not None and (confirmed is None or m["newest_at"] > confirmed):
                            confirmed = m["newest_at"]
                        fresh_collector = (collector if collector and collector["reachable"] and
                                           rate and not rate.get("stale") else None)
                        cov = quality.coverage_fields(v, cov, mode, report, fresh_collector,
                                                      mixed=len(groups) > 1)
                        if cov["catalogue_at"]:
                            self._quality_catalogue[key] = cov["catalogue_at"]
                        elif key in self._quality_catalogue:
                            cov["catalogue_at"] = cov["cycle_at"] = self._quality_catalogue[key]
                    status = quality.row_state(
                        v.state,
                        available=st.available,
                        usable=v.usable,
                        v_reasons=st.why,
                        collector_state=state,
                        freshness=freshness,
                        coverage=cov,
                        rate=rate,
                        native=report,
                        now=now,
                    )
                    stale = not st.available or status in quality.TERMINAL
                    window, measured = ln.tracker.quality_view(book, source, live, now)
                    if window and (quality.passive_source(book, source) or book == "Stake"):
                        for rates in window.values():
                            if rates is not None:
                                rates["refreshed"] = None
                    efficiency = {"bytes_per_request": report["bytes_per_request"] if report and not stale else None}
                    if report and report["requests"] is not None and measured and not stale and len(groups) == 1:
                        earlier = self._quality_counters.get(key)
                        generation, counts = measured
                        if generation is not None and abs(now - report["at"]) <= 35:
                            sample = report["at"], report["requests"], generation, counts
                            counters[key] = quality.request_yield(earlier, sample, efficiency)
                    reason = (collector or {}).get("reason") or ("; ".join(st.why) if st.why else None)
                    result.append({"bookmaker": book, "source": source, "mode": mode, "state": status,
                                   "stale": stale, "reason": reason,
                                   "coverage": cov, "freshness": freshness, "rate": rate,
                                   "throughput": None if stale else window, "efficiency": efficiency})
                key = f"{book}/{source}"
                modes[key] = {"bookmaker": book, "source": source, "usable": v.usable, "available": st.available,
                              "state": v.state, "reasons": list(st.why), "age": v.age, "fixtures": len(v.fixtures),
                              "prematch": total["prematch"], "live": total["live"], "markets": total["markets"],
                              "selections": total["selections"], "odds_freshness": dict.fromkeys(
                                  (*quality.BAND_KEYS, "expired", "unknown"), 0) | dict(market_age),
                              "ingesting": bool(st.available and total["priced"]), "eligible": total["eligible"],
                              "last_batch": ln.last_at.get(source),
                              "market_confirmed_at": confirmed}
                per_src[key] = {k: modes[key][k] for k in (
                    "bookmaker", "source", "last_batch", "fixtures", "markets", "selections")}
                per_src[key].update(sports=sorted(sports), **{
                    k: v.counters.get(k, 0) for k in ("rejected_batches", "rejected_fixtures", "rejected_markets")})
        self._quality_counters = counters
        observed = {(r["bookmaker"], r["source"], r["mode"]) for r in result}
        self._quality_catalogue = {k: at for k, at in self._quality_catalogue.items() if k in observed}
        sources = list(modes.values())
        for ln in self.lanes():
            bk = ln.bookmaker
            for mode in ("prematch", "live"):
                modes.setdefault(f"{bk}/{mode}", {"bookmaker": bk, "mode": mode,
                    "ingesting": any(m["ingesting"] and m[mode] > 0 for m in sources if m["bookmaker"] == bk)})
        for c in collectors:
            book = c.get("bookmaker")
            source = (c.get("source") or {}).get("name") or c.get("site")
            if not book or c.get("aux") or not c.get("site") or (book, source) in seen:
                continue
            result.append({"bookmaker": book, "source": (c.get("source") or {}).get("name") or c["site"],
                           "mode": "unknown", "state": c.get("state") or "unknown", "stale": not c["reachable"],
                           "reason": c.get("reason")})
            seen.add((book, source))
        for book in sorted(set(self.enabled) - {key[0] for key in seen}):
            result.append({"bookmaker": book, "source": None, "mode": "unknown", "state": "unknown", "stale": True})
        return modes, {"now": now, "per_source": per_src}, sorted(
            result, key=lambda r: (r["bookmaker"], r["source"] or "", r["mode"]))[:quality.MAX_ROWS]

    def host_view(self) -> dict:
        """Host monitor pre `GET /api/host` – len čítanie súboru, žiadne počítanie zápasov."""
        return self.ops.host() if self.ops is not None else {"configured": False, "host": None, "error": None}

    def _bookmaker_states(self, now, host, collectors, modes):
        if self._bookmaker_config.authoritative_source != "bookmakers.json":
            return {}
        saved = {}
        if self._site_states_file:
            try:
                body = json.loads(self._site_states_file.read_text(encoding="utf-8"))
                if body.get("version") == 1 and isinstance(body.get("sites"), dict):
                    saved = body["sites"]
            except (OSError, ValueError, AttributeError):
                pass  # nedostupný stav nie je dôkaz zdravia
        h = host.get("host") or {}
        units = (h.get("units") or {}) if 0 <= now - (h.get("at") or 0) <= 45 else {}
        global_stop = (units.get("surebet-server-collection-guard.service") or {}).get("active") in (
            "inactive", "failed", "deactivating")
        sites = {row["site"]: row for row in collectors if row.get("site")}
        healthy = {row["bookmaker"] for row in modes.values() if row.get("ingesting")}
        files = dict(self.ops.ops_files) if self.ops is not None else {}
        out = {}
        for key, book in self._bookmaker_config.bookmakers.items():
            site = sites.get(key) or saved.get(key) or {}
            access = site.get("state") if isinstance(site, dict) else None
            if key in files and Path(files[key]).with_name("ACCESS-STOP").is_file():
                access = "access_stop"
            blocked = access in ("access_stop", "denied", "rate_limited", "auth_required", "challenge")
            unit_key = key if book.mode == "native" else "automat@prematch"
            unit = (units.get(f"surebet-server-{unit_key}.service") or {}).get("active")
            stopped = global_stop or unit in ("inactive", "failed", "deactivating")
            state = ("disabled" if not book.enabled else "blocked" if blocked else "stopped" if stopped else
                     "healthy" if book.bookmaker in healthy else "unavailable")
            out[key] = {"bookmaker": book.bookmaker, "enabled": book.enabled, "state": state,
                        "access_state": access if blocked else None}
        return out

    def _sample_ops(self, now, record=False):
        start, cpu = time.perf_counter(), time.thread_time()
        rows = self.ops.snapshot() if self.ops is not None else []
        native = {(summ.get("bookmaker"), mode, self._ops_exports[row["name"]]): (report, row["name"])
                  for row in rows if row.get("reachable") and row["name"] in self._ops_exports
                  for summ in (row.get("summary") or {},)
                  for mode, report in (summ.get("collection") or {}).items()}
        host = self.ops.host() if self.ops is not None else {"configured": False, "host": None, "error": None}
        collectors = []
        for row in rows:
            summ = (row.get("summary") or {}) if row.get("summary") else {}
            if summ.get("schema") != "surebet-collector-status/1":
                collectors.append({"name": row.get("name"), "url": row.get("url"),
                                   "reachable": row.get("reachable"), "error": row.get("error"),
                                   "last_ok": row.get("last_ok"), "summary": summ.get("raw") if summ else None})
                continue
            for aname, a in sorted((summ.get("automats") or {}).items()):
                collectors.append({"name": row.get("name"), "url": row.get("url"), "automat": aname,
                                   "reachable": row.get("reachable"), "error": row.get("error"),
                                   "last_ok": row.get("last_ok"), "role": summ.get("role"),
                                   "last_contact_at": a.get("last_contact_at"),
                                   "last_upload_at": a.get("last_upload_at"),
                                   "uploads": a.get("uploads"), "items": a.get("items"),
                                   "heartbeat": a.get("heartbeat"), "version": a.get("version")})
            for sname, s in sorted((summ.get("sites") or {}).items()):
                collectors.append({"name": row.get("name"), "url": row.get("url"), "site": sname,
                                   "bookmaker": s.get("bookmaker"), "state": s.get("state"),
                                   "reason": s.get("reason"), "since": s.get("since"),
                                   "accepted": s.get("accepted"), "rejected": s.get("rejected"),
                                   "last_accept_at": s.get("last_accept_at"),
                                   "collector_state": s.get("collector_state"),
                                   "lifecycle": s.get("lifecycle"),
                                   "collector_state_at": s.get("collector_state_at"),
                                   "package": s.get("package"),
                                   "source": s.get("source"), "reachable": row.get("reachable"),
                                   "error": row.get("error"), "last_ok": row.get("last_ok")})
            sites = summ.get("sites") or {}
            for aname, a in sorted((summ.get("aux") or {}).items()):
                parent = sites.get(a.get("parent")) or {}
                collectors.append({"name": row.get("name"), "url": row.get("url"), "site": aname,
                                   "aux": True, "parent": a.get("parent"), "bookmaker": parent.get("bookmaker"),
                                   "state": a.get("state"), "reason": a.get("reason"), "since": a.get("since"),
                                   "accepted": a.get("items"), "rejected": a.get("rejected"),
                                   "collector_state": a.get("collector_state"),
                                   "collector_state_at": a.get("collector_state_at"),
                                   "reachable": row.get("reachable"), "error": row.get("error"),
                                   "last_ok": row.get("last_ok")})
        # Passive entries use source heartbeat diagnostics, not observation timestamps of prices.
        passive = [(v.bookmaker, v.source, ln.last_at.get(v.source))
                   for ln in self.lanes() if ln.bookmaker in ("Bet365", "TipsportSK")
                   for v in ln.store.sources(ln.bookmaker, now)
                   if quality.passive_source(v.bookmaker, v.source)]
        entries = rate_metrics.collect(rows, now, config.BOOKMAKERS, passive_sources=passive)
        modes, ingestion, quality_rows = self._collect_quality(now, native, collectors, entries["entries"])
        conflicts = self.conflicts(now)
        lanes = self.lanes()
        batches = sum(ln.batches for ln in lanes)
        processing = {"ingest_ms_avg": round(1000 * sum(ln.ingest_sec for ln in lanes) / batches, 2) if batches else None,
                      "backpressure_sec": round(sum(ln.wait_sec for ln in lanes), 2) if batches else None,
                      "sample_ms": round((time.perf_counter() - start) * 1000, 2),
                      "sample_cpu_ms": round((time.thread_time() - cpu) * 1000, 2)}
        if self.processing_extra is not None:
            try:
                processing.update(self.processing_extra())
            except Exception:  # noqa: BLE001 – metrika arbitráže nesmie zhodiť prevádzkový monitoring
                log.exception("Metriky arbitráže pre monitoring zlyhali")
        resources = self._quality_resources.sample(
            host, {ln.bookmaker: ln.history.queue_view() for ln in lanes}, processing, now)
        report = {"at": now, "rows": quality_rows, "resources": resources}
        if record:
            try:
                room = not self.min_free_mb or shutil.disk_usage(self.history_dir).free >= self.min_free_mb * 1024**2
            except OSError:
                log.exception("Nepodarilo sa zistiť voľné miesto pre históriu")
                room = False
            try:
                if room:
                    self._quality_history.add(now, quality.history_point(report))
            except (OSError, ValueError, sqlite3.Error):
                log.exception("Nepodarilo sa zapísať históriu kvality zberu")
            try:                               # bez miesta sa prírastok nestratí: ďalší zápis ho rozloží (SPREAD)
                if room:
                    t, c = time.perf_counter(), time.thread_time()
                    observations = bandwidth.observe(rows)
                    self._traffic.add(now, observations)
                    # wall čas zahŕňa čakanie na GIL/fsync; vlastná réžia je CPU vlákna
                    self._traffic.cost = {"ms": round((time.perf_counter() - t) * 1000, 2),
                                          "cpu_ms": round((time.thread_time() - c) * 1000, 2),
                                          "sources": len(observations)}
            except (OSError, ValueError, sqlite3.Error):
                log.exception("Nepodarilo sa zapísať históriu prenosu dát")
        return {"now": now, "ops": rows, "host": host, "collectors": collectors,
                "bookmaker_states": self._bookmaker_states(now, host, collectors, modes),
                "bookmakers": sorted(ln.bookmaker for ln in lanes), "modes": modes,
                "conflicts": conflicts, "ingestion": ingestion, "rates": entries, "quality": report}

    def _sample_quality_loop(self):
        while not self._stop.is_set():
            try:
                self._quality_sample = self._sample_ops(self._clock(), record=True)
            except Exception:
                log.exception("Nepodarilo sa zmerať kvalitu zberu")
            self._stop.wait(quality.SAMPLE_SEC - self._clock() % quality.SAMPLE_SEC)

    def ops_view(self, now: float | None = None) -> dict:
        now = self._clock() if now is None else now
        if not self._started:
            return self._sample_ops(now)
        if self._quality_sample is None:
            host = self.host_view()
            return {"now": now, "modes": {}, "collectors": [], "host": host, "quality": None,
                    "bookmaker_states": self._bookmaker_states(now, host, [], {}),
                    "rates": rate_metrics.collect(self.ops.snapshot() if self.ops is not None else [], now),
                    "bookmakers": [], "conflicts": [], "ops": [], "ingestion": {"now": now, "per_source": {}}}
        report = self._quality_sample
        lanes = {ln.bookmaker: ln for ln in self.lanes()}
        live = {(bk, s.view.source): s for bk in lanes
                for s in self.streams(bk, now, fixtures=False)}
        modes, active, passive = {}, set(), []
        for key, row in report["modes"].items():
            if not row.get("source"):
                continue
            pair = row["bookmaker"], row["source"]
            st = live.get(pair)
            usable, available = (st.view.usable, st.available) if st else (False, False)
            ingesting = available and row["ingesting"]
            last_batch = lanes[pair[0]].last_at.get(pair[1]) if st else None
            modes[key] = {**row, "usable": usable, "available": available, "ingesting": ingesting,
                          "last_batch": last_batch,
                          "state": st.view.state if st else "missing",
                          "reasons": list(st.why) if st else ["source_missing"],
                          "age": st.view.age if st else None}
            if ingesting:
                active.update((pair[0], phase) for phase in ("prematch", "live") if row[phase])
            if quality.passive_source(*pair):
                passive.append((*pair, last_batch))
        for key, row in report["modes"].items():
            if not row.get("source"):
                modes[key] = {**row, "ingesting": (row["bookmaker"], row["mode"]) in active}
        q = report["quality"]
        stale_sample = now - q["at"] > 2 * quality.SAMPLE_SEC
        quality_rows = [{**r, "stale": True, "throughput": None, "efficiency": None}
                        if stale_sample or not (st := live.get((r["bookmaker"], r["source"]))) or not st.available
                        else r for r in q["rows"]]
        rows = self.ops.snapshot() if self.ops is not None else []
        host = self.host_view()
        return {**report, "now": now, "host": host, "modes": modes,
                "bookmaker_states": self._bookmaker_states(now, host, report["collectors"], modes),
                "quality": {**q, "rows": quality_rows},
                "rates": rate_metrics.collect(rows, now, config.BOOKMAKERS, passive_sources=passive)}

    def quality_history(self, minutes):
        return self._quality_history.read(self._clock(), minutes)

    def bandwidth_view(self, rng: str) -> dict:
        """Prenos dát za obdobie; pokrytie = najväčší zdroj stávkovky v Inspectore (nie súčet prekrývajúcich sa)."""
        coverage: dict[str, dict] = {}
        for m in ((self._quality_sample or {}).get("modes") or {}).values():
            if m.get("source"):
                c = coverage.setdefault(m["bookmaker"], {"markets": 0, "selections": 0, "fixtures": 0})
                for k in c:
                    c[k] = max(c[k], m.get(k) or 0)
        return self._traffic.read(self._clock(), rng, coverage)

    def _received(self, bookmaker: str, now: float) -> dict:
        """Čo dashboard naozaj prijal a zložil (nie tvrdenie o úplnosti ponuky stávkovky)."""
        res = self.resolved(bookmaker, now)
        out = Counter()
        for r in res.values():
            out["fixtures"] += 1
            out["multi_stream"] += len(r.entries) > 1
            if r.fixture is None:
                out["excluded_fixtures"] += 1
                continue
            out["live" if r.fixture.live else "prematch"] += 1
            out["markets"] += len(r.fixture.markets)
            out["markets_excluded"] += sum(1 for m in r.markets.values() if m["reason"])
            out["markets_from_other_streams"] += len(r.origin)
        return dict(out)

    def usable_families(self) -> dict[str, list[str]]:
        """rodina -> stávkovky s aspoň jedným dostupným prúdom (nezávislosť pre arbitráž)."""
        return self.arb_books()[0]

    # ------------------------------------------------------------------ záložka Kurzy (zjednotený pohľad)

    def odds(self, bookmaker: str, query: str = "", limit: int = 500) -> dict:
        now = self._clock()
        res = self.resolved(bookmaker, now)
        q = query.casefold()
        rows = []
        for fid, r in res.items():
            fx = r.fixture or max((fx for _s, fx in r.entries), key=lambda f: f.confirmed_at)
            if q and q not in f"{fx.name} {fx.home} {fx.away} {fx.competition} {fid}".casefold():
                continue
            rows.append({"id": fid, "name": fx.name, "home": fx.home, "away": fx.away, "sport": fx.sport,
                         "comp": fx.competition, "start": fx.start, "live": r.live, "score": fx.score,
                         "clock": fx.clock, "header": r.header, "reason": r.reason,
                         "markets": len(r.fixture.markets) if r.fixture else 0,
                         "excluded_markets": sum(1 for m in r.markets.values() if m["reason"]),
                         "streams": [s.id for s, _f in r.entries],
                         "available_streams": sum(1 for s, _f in r.entries if s.available)})
        rows.sort(key=lambda x: (not x["live"], x["start"] or 0, x["id"]))
        return {"now": now, "bookmaker": bookmaker, "total": len(rows), "events": rows[:limit]}

    def resolution(self, bookmaker: str, fid: str) -> dict | None:
        """Ako vznikol zjednotený zápas: nosiče, hlavička, pôvod a vyradenie každého trhu."""
        now = self._clock()
        r = self.resolved(bookmaker, now).get(fid)
        if r is None:
            return None
        carriers = [{"stream": s.id, "available": s.available, "why": list(s.why), "priority": s.priority,
                     "live": fx.live, "confirmed_at": fx.confirmed_at, "complete": fx.complete,
                     "markets": len(fx.markets), "name": fx.name, "sport": fx.sport, "home": fx.home,
                     "away": fx.away, "start": fx.start} for s, fx in r.entries]
        markets = []
        if r.fixture is not None:
            origin = {m.id: r.origin.get(m.id, (r.header, r.deadline))[0] for m in r.fixture.markets}
            reason, rows = bridge.describe(r.fixture, now)
            for m, key, why, detail in rows:
                info = r.markets.get(m.id, {})
                markets.append({"id": m.id, "name": m.name, "status": m.status, "key": key, "why": why,
                                "detail": detail, "stream": origin[m.id], "copies": info.get("copies", [r.header]),
                                "confirmed_at": m.confirmed_at or r.fixture.confirmed_at,
                                "selections": [{"id": s.id, "name": s.name, "role": s.role, "price": s.price,
                                                "status": s.status, "offered": s.offered} for s in m.selections]})
        else:
            reason = None
        excluded = [{"id": mid, **row} for mid, row in sorted(r.markets.items()) if row["reason"]]
        return {"now": now, "bookmaker": bookmaker, "id": fid, "live": r.live, "header": r.header,
                "reason": r.reason, "detail": r.detail, "fixture_rejection": reason, "carriers": carriers,
                "markets": markets, "excluded_markets": excluded}

    # ------------------------------------------------------------------ strom a detail

    def tree(self, bookmaker: str) -> dict:
        now = self._clock()
        ln = self.lane(bookmaker, create=False)
        rows = []
        for (bk, src, fid), tr in ln.tracker.of(bookmaker) if ln else ():
            fx = tr.fx
            rows.append({"id": fid, "src": src, "name": fx.name, "home": fx.home, "away": fx.away,
                         "sport": fx.sport, "sport_raw": fx.sport_raw, "comp": fx.competition, "start": fx.start,
                         "live": fx.live, "status": fx.status, "score": fx.score, "clock": fx.clock,
                         "markets": len(fx.markets), "removed": tr.removed_at, "new": tr.first_seen})
        return {"now": now, "version": ln.tracker.version if ln else 0, "events": rows}

    def version(self, bookmaker: str) -> int:
        ln = self.lane(bookmaker, create=False)
        return ln.tracker.version if ln else 0

    def event(self, bookmaker: str, source: str, fid: str) -> dict | None:
        ln = self.lane(bookmaker, create=False)
        tr = ln.tracker.get((bookmaker, source, fid)) if ln else None
        if tr is None:
            return None
        now = self._clock()
        view = next((v for v in ln.store.sources(bookmaker, now) if v.source == source), None)
        with ln.tracker.lock:                       # konzistentný stav trhov, pohybov a „nových“ voči dávke
            fx = tr.fx
            reason, rows = bridge.describe(fx, now)
            decision = {m.id: (key, why, detail) for m, key, why, detail in rows}
            markets = [self._market(tr, fx, m, decision.get(m.id), now) for m in fx.markets]
            gone = [{"id": m.id, "name": m.name, "type_id": m.type_id, "status": m.status,
                     "semantics": asdict(m.semantics) if m.semantics else None, "removed_at": at,
                     "selections": [{"id": s.id, "name": s.name, "price": s.price, "status": s.status}
                                    for s in m.selections]}
                    for m, at in sorted(tr.gone.values(), key=lambda x: -x[1])]
        info = self.enabled.get(bookmaker) or next(
            (i for i in registry.infos().values() if i.bookmaker == bookmaker), None)
        if bookmaker == "Tipos" and not fx.live:
            from ..bookmakers.tipos.mapping import resolve_event_link
            event_url = resolve_event_link(fx).event_url
            link = {"url": event_url, "kind": "source" if event_url else None,
                    "note": "Odkaz na zápas od zdroja (natívne ID); otvorenie neoverené."
                            if event_url else "Zdroj nedodal cestu zhodnú s identitou zápasu."}
        else:
            # Diagnostika môže otvoriť adresu priamo zo zdroja aj bez podpory arbitrážnych odkazov.
            caps = deeplink.DEFAULT_CAPABILITIES.get(bookmaker)
            if caps and not caps.event_link:
                event_url = fx.url.strip() if deeplink.validate_bookmaker_url(fx.url, caps.allowed_domains)[0] else None
            else:
                event_url = deeplink.resolve_deep_link(fx, bookmaker).event_url
            if fx.url:
                link = {"url": fx.url, "kind": "source", "note": "odkaz na zápas dodal zdroj (Fixture.url)"}
            elif info and info.site:
                link = {"url": info.site, "kind": "site",
                        "note": "zdroj priamy odkaz na zápas nedodal; overená je len "
                                "hlavná stránka stávkovky (BookmakerInfo.site)"}
            else:
                link = {"url": None, "kind": None, "note": "zdroj nedodal odkaz na zápas a adresa stávkovky nie je známa"}
        also = [s for (bk, s, f), t in ln.tracker.of(bookmaker) if f == fid and s != source and t.removed_at is None]
        return {
            "now": now, "bookmaker": bookmaker, "source": source, "id": fid, "name": fx.name, "home": fx.home,
            "away": fx.away, "sport": fx.sport, "sport_raw": fx.sport_raw, "competition": fx.competition,
            "competition_id": fx.competition_id, "start": fx.start, "live": fx.live, "status": fx.status,
            "score": fx.score, "clock": fx.clock, "complete": fx.complete, "declared_markets": fx.declared_markets,
            "observed_at": fx.observed_at, "source_ts": fx.source_ts, "confirmed_at": fx.confirmed_at,
            "max_age": fx.max_age, "received_at": tr.raw_at, "first_seen": tr.first_seen,
            "removed_at": tr.removed_at, "removed_why": tr.removed_why, "extra": dict(fx.extra), "link": link,
            "event_url": event_url,
            "source_state": {"usable": view.usable, "state": view.state, "reasons": list(view.reasons),
                             "deadline": view.deadline} if view else None,
            "fixture_rejection": reason, "also_in": also, "markets": markets, "gone": gone,
            "history": self.feed(bookmaker, None, 200, fixture=fid, source=source), "new_sec": NEW_SEC,
        }

    def feed(self, bookmaker: str, before: int | None, limit: int, **filters) -> list[dict]:
        ln = self.lane(bookmaker, create=False)
        return [json.loads(j) for j in ln.tracker.page(before, limit, **filters)] if ln else []

    @staticmethod
    def _market(tr: Track, fx: Fixture, m, decision, now: float) -> dict:
        key, why, detail = decision or (None, None, None)
        confirmed = m.confirmed_at or fx.confirmed_at
        max_age = m.max_age or fx.max_age
        prev = tr.mstat.get(m.id)
        return {
            "id": m.id, "name": m.name, "type_id": m.type_id, "status": m.status,
            "semantics": asdict(m.semantics) if m.semantics else None, "note": m.note,
            "observed_at": m.observed_at, "source_ts": m.source_ts, "transport": m.transport,
            "confirmed_at": confirmed, "max_age": max_age, "expires": confirmed + max_age,
            "key": key, "why": why, "detail": detail, "new_at": tr.mseen.get(m.id),
            "status_change": {"from": prev[0], "at": prev[1]} if prev else None, "extra": dict(m.extra),
            "selections": [{"id": s.id, "name": s.name, "role": s.role, "price": s.price, "status": s.status,
                            "offered": s.offered, "extra": dict(s.extra),
                            "move": list(tr.moves[(m.id, s.id)]) if (m.id, s.id) in tr.moves else None,
                            "new_at": tr.sseen.get((m.id, s.id))} for s in m.selections],
            "removed_selections": [{"id": sid, "name": s.name, "price": s.price, "removed_at": at}
                                   for (mid, sid), (s, at) in tr.sgone.items() if mid == m.id],
        }

    def raw(self, bookmaker: str, source: str, fid: str) -> dict | None:
        """Zápas presne v tvare kontraktu, ako ho dodal zberač (vrátane natívnych `extra`)."""
        tr = self.track((bookmaker, source, fid))
        return None if tr is None else asdict(tr.fx)

    # ------------------------------------------------------------------ diagnostika

    def diag(self, bookmaker: str) -> dict:
        now = self._clock()
        ln = self.lane(bookmaker, create=False)
        if ln is None:
            return {"now": now, "bookmaker": bookmaker, "sources": [], "reports": {}, "transport": [],
                    "resources": None}
        sources = []
        for v in ln.store.sources(bookmaker, now):
            m = coverage.measure(v, now)
            st = ln.tracker.sources.get((bookmaker, v.source))
            stale = suspended = closed = unclassified = 0
            seen: dict[tuple, list[str]] = {}
            for fx in v.fixtures:
                seen.setdefault((fx.sport_raw, (fx.name or "").casefold(), fx.start), []).append(fx.id)
                for mk in fx.markets:
                    if now > (mk.confirmed_at or fx.confirmed_at) + (mk.max_age or fx.max_age):
                        stale += 1
                    suspended += mk.status == "suspended"
                    closed += mk.status == "closed"
                    unclassified += mk.semantics is None
            dupes = [{"key": f"{k[0]} | {k[1]} | {k[2]}", "ids": ids} for k, ids in seen.items() if len(ids) > 1]
            removed = sum(len(tr.gone) for (b, s, _f), tr in ln.tracker.of(bookmaker) if s == v.source)
            sources.append({**m, "reasons": list(v.reasons), "epoch": v.epoch, "seq": v.seq,
                            "rejects": [list(r) for r in v.rejects[-20:]],
                            "markets": {"stale": stale, "suspended": suspended, "closed": closed,
                                        "unclassified": unclassified, "removed_recent": removed},
                            "duplicate_fixtures": dupes[:20], "duplicate_fixture_count": len(dupes),
                            "transport": dict(st.counters) if st else {}})
        # zjednotený pohľad = presne to, čo vidí arbitráž dashboardu (nie globálna pamäť mosta scannera)
        reports = {"prematch": self.export(bookmaker, False, now)[1].as_dict(),
                   "live": self.export(bookmaker, True, now)[1].as_dict()}
        events = self.feed(bookmaker, None, 60, kinds=TRANSPORT_KINDS)
        return {"now": now, "bookmaker": bookmaker, "sources": sources, "reports": reports, "transport": events,
                "resources": {**ln.stats(), "process_rss_peak_mb": rss_mb()}}
