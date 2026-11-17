"""Zdroje inšpektora: lokálne exporty `/odds/v1` (scanner s INGEST_SERVE=1, `python -m surebet.ingestion serve`,
receiver/panel rozšírenia, devsource). Inšpektor nikdy sám nezbiera ani nevolá stávkovky – číta len dávky,
ktoré už vyzbierali bežiace procesy, cez kurzor (epoch, after): delta, snapshot len pri štarte a obnove.

Prijaté dávky idú do vlastného OddsStore (rovnaké pravidlá kontinuity a použiteľnosti ako v scanneri)
a do Trackera (kanál zmien, história). Pohľady pre API (záložky, strom, detail, diagnostika) sa skladajú tu.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass, field, replace

import requests

from .. import config
from ..arbitrage import book_family
from ..ingestion import bridge, coverage, registry
from ..ingestion.adapter import BookmakerInfo
from ..ingestion.contract import ContractError, Fixture, Health, from_json
from ..ingestion.store import OddsStore
from ..ingestion.wire import MAX_CLOCK_SKEW_SEC, TOKEN_HEADER
from .tracker import Track, Tracker

log = logging.getLogger("surebet.inspector")
POLL_SEC = 1.0
NEW_SEC = 120.0                 # „Nové“ trvá dve minúty od pozorovania (posiela sa čas, odpočet robí prehliadač)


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


class Hub:
    def __init__(self, endpoints: list[Endpoint], enabled: dict[str, BookmakerInfo], clock=time.time,
                 poll_sec: float = POLL_SEC, http=None, timeout: float = 5.0):
        self.endpoints, self.enabled, self._clock = endpoints, enabled, clock
        self.poll_sec, self.timeout = poll_sec, timeout
        self.store = OddsStore(clock)
        self.tracker = Tracker(clock)
        self._owner: dict[tuple[str, str], Endpoint] = {}
        self._lock = threading.Lock()
        self._http = http or requests.Session()
        self._stop = threading.Event()

    # ------------------------------------------------------------------ čítanie exportov

    def start(self) -> None:
        for ep in self.endpoints:
            threading.Thread(target=self._loop, args=(ep,), daemon=True, name=f"inspector-{ep.url}").start()
        threading.Thread(target=self._maintain, daemon=True, name="inspector-prune").start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, ep: Endpoint) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            self.poll(ep)
            self._stop.wait(max(0.05, self.poll_sec - (time.monotonic() - started)))

    def _maintain(self) -> None:
        while not self._stop.wait(30):
            self.tracker.prune()

    def _get(self, ep: Endpoint, path: str, **params):
        headers = {TOKEN_HEADER: ep.token} if ep.token else {}
        r = self._http.get(ep.url + path, params=params, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def poll(self, ep: Endpoint) -> None:
        """Jedno kolo čítania exportu. Chyba prenosu = zdroje bez dávky po ttl samy prejdú do stale."""
        try:
            listed = self._get(ep, "/odds/v1/sources")
            if not isinstance(listed, list):
                raise ValueError("sources: očakávaný zoznam")
        except (requests.RequestException, ValueError) as e:
            self._unreachable(ep, f"{type(e).__name__}: {e}")
            return
        if ep.reachable is False:
            log.info("%s: export znovu dostupný", ep.url)
            for bk, src in ep.listed:
                self.tracker.source_event(bk, src, "src_reachable", f"export {ep.url} znovu dostupný")
        ep.reachable, ep.error, ep.last_ok = True, None, self._clock()
        now_listed = set()
        for s in listed:
            pair = (str(s.get("bookmaker") or ""), str(s.get("source") or ""))
            if not all(pair):
                continue
            with self._lock:
                owner = self._owner.setdefault(pair, ep)
            if owner is not ep:
                ep.dupes.add(pair)
                continue
            now_listed.add(pair)
            self._pull(ep, pair)
        ep.listed = now_listed

    def _pull(self, ep: Endpoint, pair: tuple[str, str]) -> None:
        epoch, after = ep.cursor.get(pair) or (None, None)
        try:
            data = self._get(ep, "/odds/v1/changes", bookmaker=pair[0], source=pair[1], epoch=epoch or "",
                             after="" if after is None else after)
            b = from_json(data)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return                              # zdroj medzi dvoma volaniami zanikol
            self._source_error(ep, pair, f"{type(e).__name__}: {e}")
            return
        except (requests.RequestException, ContractError, ValueError, KeyError, TypeError) as e:
            self._source_error(ep, pair, f"{type(e).__name__}: {e}")
            return
        if (b.bookmaker, b.source) != pair:
            self._source_error(ep, pair, f"export vrátil iný zdroj {b.bookmaker}/{b.source}")
            return
        skew = self._clock() - b.at
        if abs(skew) > MAX_CLOCK_SKEW_SEC:
            b = replace(b, health=Health(False, "clock_skew", (f"clock_skew: {skew:+.1f}s",), b.health.ttl))
        with self.tracker.lock:                     # dávka sa do store a trackera zapíše atomicky
            applied = self.store.apply(b)
            self.tracker.ingest(b, applied.status)
        ep.cursor[pair] = None if applied.resync else (b.epoch, b.seq)

    def _source_error(self, ep: Endpoint, pair: tuple[str, str], why: str) -> None:
        ep.cursor[pair] = None                      # ďalšie čítanie začne snímkou
        log.warning("%s %s/%s: %s", ep.url, pair[0], pair[1], why)
        self.tracker.source_event(pair[0], pair[1], "src_error", f"čítanie zlyhalo: {why}; ďalšie čítanie = snímka")

    def _unreachable(self, ep: Endpoint, why: str) -> None:
        if ep.reachable is not False:
            log.warning("%s: export nedostupný (%s)", ep.url, why)
            for bk, src in ep.listed:
                self.tracker.source_event(bk, src, "src_unreachable", f"export {ep.url} nedostupný: {why}")
        ep.reachable, ep.error = False, why

    # ------------------------------------------------------------------ záložky

    def _views(self, now: float) -> dict[str, list]:
        out: dict[str, list] = {}
        for v in self.store.sources(None, now):
            out.setdefault(v.bookmaker, []).append(v)
        return out

    def books(self) -> dict:
        now = self._clock()
        views = self._views(now)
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
            srcs = []
            for v in sorted(views.get(bk, []), key=lambda v: v.source):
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
                         "usable": any(s["usable"] for s in srcs)})
        for r in rows:                              # čitateľný názov: rodina, pri zhode rodín technická identita
            r["name"] = r["family"] if family_count[r["family"]] == 1 else r["bookmaker"]
        return {"now": now, "books": rows,
                "endpoints": [{"url": ep.url, "origin": ep.origin, "reachable": ep.reachable, "error": ep.error,
                               "last_ok": ep.last_ok, "sources": sorted(f"{b}/{s}" for b, s in ep.listed),
                               "mirrored": sorted(f"{b}/{s}" for b, s in ep.dupes)} for ep in self.endpoints],
                "configured": list(config.BOOKMAKERS), "feed_epoch": self.tracker.epoch}

    def usable_families(self) -> dict[str, list[str]]:
        """rodina -> stávkovky s aspoň jedným použiteľným zdrojom (nezávislosť pre arbitráž)."""
        out: dict[str, list[str]] = {}
        for v in self.store.sources(None, self._clock()):
            if v.usable:
                fam = book_family(v.bookmaker)
                if v.bookmaker not in out.setdefault(fam, []):
                    out[fam].append(v.bookmaker)
        return out

    # ------------------------------------------------------------------ strom a detail

    def tree(self, bookmaker: str) -> dict:
        now = self._clock()
        rows = []
        for (bk, src, fid), tr in self.tracker.of(bookmaker):
            fx = tr.fx
            rows.append({"id": fid, "src": src, "name": fx.name, "home": fx.home, "away": fx.away,
                         "sport": fx.sport, "sport_raw": fx.sport_raw, "comp": fx.competition, "start": fx.start,
                         "live": fx.live, "status": fx.status, "score": fx.score, "clock": fx.clock,
                         "markets": len(fx.markets), "removed": tr.removed_at, "new": tr.first_seen})
        return {"now": now, "version": self.tracker.version, "events": rows}

    def _view(self, bookmaker: str, source: str, now: float):
        return next((v for v in self.store.sources(bookmaker, now) if v.source == source), None)

    def event(self, bookmaker: str, source: str, fid: str) -> dict | None:
        tr = self.tracker.get((bookmaker, source, fid))
        if tr is None:
            return None
        now = self._clock()
        fx = tr.fx
        view = self._view(bookmaker, source, now)
        with self.tracker.lock:                     # konzistentný stav trhov, pohybov a „nových“ voči dávke
            reason, rows = bridge.describe(fx, now)
            decision = {m.id: (key, why, detail) for m, key, why, detail in rows}
            markets = [self._market(tr, fx, m, decision.get(m.id), now) for m in fx.markets]
            gone = [{"id": m.id, "name": m.name, "type_id": m.type_id, "status": m.status,
                     "semantics": asdict(m.semantics) if m.semantics else None, "removed_at": at,
                     "selections": [{"id": s.id, "name": s.name, "price": s.price, "status": s.status}
                                    for s in m.selections]}
                    for m, at in sorted(tr.gone.values(), key=lambda x: -x[1])]
            hist = list(reversed(tr.hist))
        info = self.enabled.get(bookmaker) or next(
            (i for i in registry.infos().values() if i.bookmaker == bookmaker), None)
        if fx.url:
            link = {"url": fx.url, "kind": "source", "note": "odkaz na zápas dodal zdroj (Fixture.url)"}
        elif info and info.site:
            link = {"url": info.site, "kind": "site", "note": "zdroj priamy odkaz na zápas nedodal; overená je len "
                                                              "hlavná stránka stávkovky (BookmakerInfo.site)"}
        else:
            link = {"url": None, "kind": None, "note": "zdroj nedodal odkaz na zápas a adresa stávkovky nie je známa"}
        also = [s for (bk, s, f), t in self.tracker.of(bookmaker) if f == fid and s != source and t.removed_at is None]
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
            "fixture_rejection": reason, "also_in": also, "markets": markets, "gone": gone, "history": hist,
            "new_sec": NEW_SEC,
        }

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
        tr = self.tracker.get((bookmaker, source, fid))
        return None if tr is None else asdict(tr.fx)

    # ------------------------------------------------------------------ diagnostika

    def diag(self, bookmaker: str) -> dict:
        now = self._clock()
        sources = []
        for v in self.store.sources(bookmaker, now):
            m = coverage.measure(v, now)
            st = self.tracker.sources.get((bookmaker, v.source))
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
            removed = sum(len(tr.gone) for (b, s, _f), tr in self.tracker.of(bookmaker) if s == v.source)
            sources.append({**m, "reasons": list(v.reasons), "epoch": v.epoch, "seq": v.seq,
                            "rejects": [list(r) for r in v.rejects[-20:]],
                            "markets": {"stale": stale, "suspended": suspended, "closed": closed,
                                        "unclassified": unclassified, "removed_recent": removed},
                            "duplicate_fixtures": dupes[:20], "duplicate_fixture_count": len(dupes),
                            "transport": dict(st.counters) if st else {}})
        reports = {"prematch": bridge.export(self.store, bookmaker, False, now)[1].as_dict(),
                   "live": bridge.export(self.store, bookmaker, True, now)[1].as_dict()}
        events = self.tracker.page(bookmaker, None, 60, {"src_snapshot", "src_resync", "src_gap", "src_error",
                                                         "src_unreachable", "src_reachable", "src_usable",
                                                         "src_unusable"})
        return {"now": now, "bookmaker": bookmaker, "sources": sources, "reports": reports, "transport": events}
