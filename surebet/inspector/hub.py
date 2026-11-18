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
import time
from dataclasses import asdict, dataclass, field, replace

import requests

from .. import config
from ..arbitrage import book_family
from ..ingestion import bridge, coverage, registry
from ..ingestion.adapter import BookmakerInfo
from ..ingestion.contract import SNAPSHOT, ContractError, Fixture, Health, Market, _market_in, _pick, from_json
from ..ingestion.store import OddsStore
from ..ingestion.wire import MAX_CLOCK_SKEW_SEC, TOKEN_HEADER
from .history import MIN_FREE_MB, RETAIN_DAYS, RETAIN_MB, History
from .tracker import Track, Tracker

log = logging.getLogger("surebet.inspector")
POLL_SEC = 1.0                  # zdroj bez zmien
FAST_SEC = 0.2                  # krátko po dávke so zmenami (lokálne, stávkovku to nezaťaží)
FAST_HOLD_SEC = 5.0             # ako dlho po poslednej zmene sa číta rýchlo (živý zdroj mení kurzy priebežne)
NEW_SEC = 120.0                 # „Nové“ trvá dve minúty od pozorovania (posiela sa čas, odpočet robí prehliadač)
TRANSPORT_KINDS = {"src_snapshot", "src_resync", "src_gap", "src_error", "src_unreachable", "src_reachable",
                   "src_usable", "src_unusable"}


@dataclass(slots=True)
class Endpoint:
    url: str
    origin: str                                     # odkiaľ sa adresa vzala (pre človeka)
    token: str = ""
    reachable: bool | None = None
    error: str | None = None
    last_ok: float | None = None
    listed: set = field(default_factory=set)        # (bookmaker, source) pri poslednom úspešnom čítaní
    cursor: dict = field(default_factory=dict)      # (bookmaker, source) -> (epoch, seq) | None
    dupes: set = field(default_factory=set)         # zdroje, ktoré už číta iný export (zrkadlo)
    workers: dict = field(default_factory=dict)     # (bookmaker, source) -> vlákno čítania


@dataclass
class Lane:
    """Všetko, čo patrí jednej stávkovke. Iné stávkovky sa jej stavu ani histórie nedotknú."""
    bookmaker: str
    store: OddsStore
    tracker: Tracker
    history: History
    cache: dict = field(default_factory=dict)       # (source) -> {fid: {mid: (raw json, Market)}}
    batches: int = 0
    fixtures_in: int = 0
    bytes_in: int = 0
    ingest_sec: float = 0.0
    wait_sec: float = 0.0                           # spätný tlak: čakanie na zápis histórie
    last_batch: float | None = None

    def stats(self) -> dict:
        h = self.history.stats()
        return {"batches": self.batches, "fixtures_in": self.fixtures_in, "bytes_in": self.bytes_in,
                "ingest_ms_avg": round(1000 * self.ingest_sec / self.batches, 2) if self.batches else None,
                "backpressure_sec": round(self.wait_sec, 2), "last_batch": self.last_batch,
                "tracked_fixtures": len(self.tracker.tracks), "seq": self.tracker.seq, "history": h}


def endpoints_from_config(extra: list[str] = ()) -> list[Endpoint]:
    """Poradie: výslovné `--export`, INGEST_REMOTE zapnutých kľúčov, lokálny export scannera. Ten istý zdroj
    vo viacerých exportoch (scanner zrkadlí INGEST_REMOTE) číta prvý export, ktorý ho ohlási."""
    out: dict[str, Endpoint] = {}
    token = config.INGEST_REMOTE_TOKEN
    for url in extra:
        out.setdefault(url.rstrip("/"), Endpoint(url.rstrip("/"), "--export", token))
    for key in config.BOOKMAKERS:
        if key in config.INGEST_REMOTE:
            url = config.INGEST_REMOTE[key].rstrip("/")
            out.setdefault(url, Endpoint(url, f"INGEST_REMOTE {key}", token))
    if any(k not in config.INGEST_REMOTE for k in config.BOOKMAKERS):
        url = f"http://127.0.0.1:{config.INGEST_PORT}"
        out.setdefault(url, Endpoint(url, "INGEST_PORT (scanner INGEST_SERVE=1 / ingestion serve)", token))
    return list(out.values())


def enabled_from_config() -> dict[str, BookmakerInfo]:
    """bookmaker -> info pre kľúče z BOOKMAKERS. Neznámy kľúč (adaptér z inej vetvy) dostane identitu z názvu."""
    known = registry.infos()
    out = {}
    for key in config.BOOKMAKERS:
        info = known.get(key) or BookmakerInfo(key, key, key, "")
        out[info.bookmaker] = info
    return out


def _endpoint_for(info: BookmakerInfo) -> str:
    return (config.INGEST_REMOTE.get(info.key) or f"http://127.0.0.1:{config.INGEST_PORT}").rstrip("/")


def _filename(bookmaker: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", bookmaker)
    if safe != bookmaker:                           # dve rôzne mená nesmú skončiť v tom istom súbore
        safe += "-" + hashlib.sha1(bookmaker.encode()).hexdigest()[:8]
    return safe + ".sqlite"


def rss_mb() -> float:
    """Najvyššia pamäť procesu (ru_maxrss: macOS bajty, Linux KiB)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


class Hub:
    def __init__(self, endpoints: list[Endpoint], enabled: dict[str, BookmakerInfo], clock=time.time,
                 poll_sec: float = POLL_SEC, http=None, timeout: float = 5.0, history_dir: str | None = None,
                 retain_days: float = RETAIN_DAYS, retain_mb: float = RETAIN_MB, fast_sec: float = FAST_SEC,
                 min_free_mb: float = MIN_FREE_MB):
        self.endpoints, self.enabled, self._clock = endpoints, enabled, clock
        self.poll_sec, self.fast_sec, self.timeout = poll_sec, fast_sec, timeout
        self._tmp = history_dir is None                 # testy: dočasná história, zmaže ju close()
        self.history_dir = tempfile.mkdtemp(prefix="inspector-history-") if self._tmp else history_dir
        os.makedirs(self.history_dir, exist_ok=True)
        self.retain_days, self.retain_mb, self.min_free_mb = retain_days, retain_mb, min_free_mb
        self._lanes: dict[str, Lane] = {}
        self._owner: dict[tuple[str, str], Endpoint] = {}
        self._lock = threading.Lock()
        self._http = http
        self._local = threading.local()
        self._stop = threading.Event()
        self._started = False
        for bk in enabled:                              # história zapnutých stávkoviek je k dispozícii hneď
            self.lane(bk)

    # ------------------------------------------------------------------ dráhy stávkoviek

    def lane(self, bookmaker: str, create: bool = True) -> Lane | None:
        with self._lock:
            ln = self._lanes.get(bookmaker)
            if ln is None and create:
                hist = History(os.path.join(self.history_dir, _filename(bookmaker)), self.retain_days,
                               self.retain_mb, self._clock, min_free_mb=self.min_free_mb)
                ln = self._lanes[bookmaker] = Lane(bookmaker, OddsStore(self._clock), Tracker(hist, self._clock),
                                                   hist)
                if self._started:
                    hist.start()
            return ln

    def lanes(self) -> list[Lane]:
        with self._lock:
            return list(self._lanes.values())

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

    def start(self) -> None:
        self._started = True
        for ln in self.lanes():
            ln.history.start()
        for ep in self.endpoints:
            threading.Thread(target=self._loop, args=(ep,), daemon=True, name=f"inspector-{ep.url}").start()
        threading.Thread(target=self._maintain, daemon=True, name="inspector-prune").start()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        if self._stop.is_set() and not self._lanes:
            return
        self.stop()
        with self._lock:
            lanes, self._lanes = list(self._lanes.values()), {}
        for ln in lanes:
            ln.history.close()
        if self._tmp:
            shutil.rmtree(self.history_dir, ignore_errors=True)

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

    def _maintain(self) -> None:
        while not self._stop.wait(30):
            for ln in self.lanes():
                ln.tracker.prune()

    def _get(self, ep: Endpoint, path: str, **params) -> tuple[object, int]:
        http = self._http
        if http is None:                                # requests.Session nie je bezpečná medzi vláknami
            http = getattr(self._local, "session", None) or requests.Session()
            self._local.session = http
        headers = {TOKEN_HEADER: ep.token} if ep.token else {}
        r = http.get(ep.url + path, params=params, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        body = r.content
        return json.loads(body), len(body)

    def poll(self, ep: Endpoint) -> None:
        """Jedno synchrónne kolo: zoznam zdrojov a jedno čítanie každého (testy, nástroje)."""
        for pair in self._list(ep) or ():
            self._pull(ep, pair)

    def _list(self, ep: Endpoint) -> list[tuple[str, str]] | None:
        """Zdroje, ktoré číta tento export. Chyba prenosu = zdroje bez dávky po ttl samy prejdú do stale."""
        try:
            listed, _n = self._get(ep, "/odds/v1/sources")
            if not isinstance(listed, list):
                raise ValueError("sources: očakávaný zoznam")
        except (requests.RequestException, ValueError) as e:
            self._unreachable(ep, f"{type(e).__name__}: {e}")
            return None
        if ep.reachable is False:
            log.info("%s: export znovu dostupný", ep.url)
            for bk, src in ep.listed:
                self.lane(bk).tracker.source_event(bk, src, "src_reachable", f"export {ep.url} znovu dostupný")
        ep.reachable, ep.error, ep.last_ok = True, None, self._clock()
        mine = []
        for s in listed:
            pair = (str(s.get("bookmaker") or ""), str(s.get("source") or "")) if isinstance(s, dict) else ("", "")
            if not all(pair):
                continue
            with self._lock:
                owner = self._owner.setdefault(pair, ep)
            if owner is not ep:
                ep.dupes.add(pair)
                continue
            mine.append(pair)
        ep.listed = set(mine)
        return mine

    def _parse(self, ln: Lane, source: str, data) -> object:
        """from_json s cache trhov: nezmenený trh (rovnaký JSON) sa nevytvára znova a ostáva tým istým objektom,
        takže store aj tracker ho preskočia bez porovnávania. Výsledok je zhodný s from_json."""
        if not isinstance(data, dict) or not isinstance(data.get("fixtures", []), list):
            raise ContractError("Batch: fixtures musia byť zoznam")
        b = from_json({**data, "fixtures": []})
        if b.kind == SNAPSHOT:
            ln.cache[source] = {}
        cache = ln.cache.setdefault(source, {})
        out = []
        for f in data.get("fixtures", []):
            markets = f.get("markets", []) if isinstance(f, dict) else None
            if not isinstance(markets, list):
                raise ContractError("Fixture: chýba markets")
            old = cache.get(f.get("id"), {})
            new: dict = {}
            ms = []
            for md in markets:
                hit = old.get(md.get("id")) if isinstance(md, dict) else None
                m: Market = hit[1] if hit is not None and hit[0] == md else _market_in(md)
                new[m.id] = (md, m)
                ms.append(m)
            fx = _pick(Fixture, f, markets=tuple(ms))
            cache[fx.id] = new
            out.append(fx)
        for fid in b.removed:
            cache.pop(fid, None)
        return replace(b, fixtures=tuple(out))

    def _pull(self, ep: Endpoint, pair: tuple[str, str]) -> bool:
        """Jedno čítanie zdroja; True ak dávka niečo menila (ďalšie čítanie hneď)."""
        epoch, after = ep.cursor.get(pair) or (None, None)
        ln = self.lane(pair[0])
        try:
            data, size = self._get(ep, "/odds/v1/changes", bookmaker=pair[0], source=pair[1], epoch=epoch or "",
                                   after="" if after is None else after)
            b = self._parse(ln, pair[1], data)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return False                        # zdroj medzi dvoma volaniami zanikol
            self._source_error(ep, ln, pair, f"{type(e).__name__}: {e}")
            return False
        except (requests.RequestException, ContractError, ValueError, KeyError, TypeError, AttributeError) as e:
            self._source_error(ep, ln, pair, f"{type(e).__name__}: {e}")
            return False
        if (b.bookmaker, b.source) != pair:
            self._source_error(ep, ln, pair, f"export vrátil iný zdroj {b.bookmaker}/{b.source}")
            return False
        skew = self._clock() - b.at
        if abs(skew) > MAX_CLOCK_SKEW_SEC:
            b = replace(b, health=Health(False, "clock_skew", (f"clock_skew: {skew:+.1f}s",), b.health.ttl))
        started = time.perf_counter()
        ln.history.room()                           # spätný tlak len pre túto stávkovku
        waited = time.perf_counter() - started
        with ln.tracker.lock:                       # dávka sa do store a trackera zapíše atomicky
            applied = ln.store.apply(b)
            ln.tracker.ingest(b, applied.status)
            ln.batches += 1
            ln.fixtures_in += len(b.fixtures)
            ln.bytes_in += size
            ln.wait_sec += waited
            ln.ingest_sec += time.perf_counter() - started - waited
            ln.last_batch = self._clock()
        if applied.resync:
            ln.cache.pop(pair[1], None)
        ep.cursor[pair] = None if applied.resync else (b.epoch, b.seq)
        return bool(b.kind == SNAPSHOT or b.fixtures or b.removed or applied.resync)

    def _source_error(self, ep: Endpoint, ln: Lane, pair: tuple[str, str], why: str) -> None:
        ep.cursor[pair] = None                      # ďalšie čítanie začne snímkou
        ln.cache.pop(pair[1], None)
        log.warning("%s %s/%s: %s", ep.url, pair[0], pair[1], why)
        ln.tracker.source_event(pair[0], pair[1], "src_error", f"čítanie zlyhalo: {why}; ďalšie čítanie = snímka")

    def _unreachable(self, ep: Endpoint, why: str) -> None:
        if ep.reachable is not False:
            log.warning("%s: export nedostupný (%s)", ep.url, why)
            for bk, src in ep.listed:
                self.lane(bk).tracker.source_event(bk, src, "src_unreachable", f"export {ep.url} nedostupný: {why}")
        ep.reachable, ep.error = False, why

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
        by_url = {ep.url: ep for ep in self.endpoints}
        family_count: dict[str, int] = {}
        rows = []
        for bk in names:
            info = self.enabled.get(bk)
            ln = self.lane(bk, create=False)
            srcs = []
            for v in sorted(ln.store.sources(bk, now) if ln else [], key=lambda v: v.source):
                ep = owners.get((bk, v.source))
                listed = ep is not None and (bk, v.source) in ep.listed
                if info is None and not listed:
                    continue                        # zdroj mimo BOOKMAKERS, ktorý export už neponúka
                live = sum(1 for f in v.fixtures if f.live)
                srcs.append({"source": v.source, "usable": v.usable, "state": v.state, "reasons": list(v.reasons),
                             "age": None if v.age is None else round(v.age, 1), "fixtures": len(v.fixtures),
                             "live": live, "prematch": len(v.fixtures) - live, "epoch": v.epoch, "seq": v.seq,
                             "endpoint": ep.url if ep else None, "reachable": ep.reachable if ep else None,
                             "listed": listed})
            if info is None and not srcs:
                continue
            ep = by_url.get(_endpoint_for(info)) if info else None
            if not srcs:
                state = "unreachable" if ep is not None and ep.reachable is False else "waiting"
            elif all(s["usable"] for s in srcs):
                state = "ok"
            elif any(s["usable"] for s in srcs):
                state = "partial"
            else:
                state = "unreachable" if all(s["reachable"] is False for s in srcs) else "degraded"
            family = info.family if info else book_family(bk)
            family_count[family] = family_count.get(family, 0) + 1
            site = (info.site if info else "") or next(
                (i.site for i in registry.infos().values() if i.bookmaker == bk), "")
            rows.append({"bookmaker": bk, "key": info.key if info else None, "family": family, "site": site,
                         "enabled": info is not None, "state": state, "sources": srcs,
                         "endpoint": (ep.url if ep else None) or next((s["endpoint"] for s in srcs), None),
                         "endpoint_error": ep.error if ep else None,
                         "fixtures": sum(s["fixtures"] for s in srcs),
                         "usable": any(s["usable"] for s in srcs),
                         "feed": {"epoch": ln.tracker.epoch, "seq": ln.tracker.seq} if ln else None})
        for r in rows:                              # čitateľný názov: rodina, pri zhode rodín technická identita
            r["name"] = r["family"] if family_count[r["family"]] == 1 else r["bookmaker"]
        return {"now": now, "books": rows,
                "endpoints": [{"url": ep.url, "origin": ep.origin, "reachable": ep.reachable, "error": ep.error,
                               "last_ok": ep.last_ok, "sources": sorted(f"{b}/{s}" for b, s in ep.listed),
                               "mirrored": sorted(f"{b}/{s}" for b, s in ep.dupes)} for ep in self.endpoints],
                "configured": list(config.BOOKMAKERS), "history_dir": os.path.abspath(self.history_dir)}

    def usable_families(self) -> dict[str, list[str]]:
        """rodina -> stávkovky s aspoň jedným použiteľným zdrojom (nezávislosť pre arbitráž)."""
        out: dict[str, list[str]] = {}
        for v in self.sources():
            if v.usable:
                fam = book_family(v.bookmaker)
                if v.bookmaker not in out.setdefault(fam, []):
                    out[fam].append(v.bookmaker)
        return out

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
        if fx.url:
            link = {"url": fx.url, "kind": "source", "note": "odkaz na zápas dodal zdroj (Fixture.url)"}
        elif info and info.site:
            link = {"url": info.site, "kind": "site", "note": "zdroj priamy odkaz na zápas nedodal; overená je len "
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
        reports = {"prematch": bridge.export(ln.store, bookmaker, False, now)[1].as_dict(),
                   "live": bridge.export(ln.store, bookmaker, True, now)[1].as_dict()}
        events = self.feed(bookmaker, None, 60, kinds=TRANSPORT_KINDS)
        return {"now": now, "bookmaker": bookmaker, "sources": sources, "reports": reports, "transport": events,
                "resources": {**ln.stats(), "process_rss_peak_mb": rss_mb()}}
