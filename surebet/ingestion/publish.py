"""Publisher: preposiela dávky lokálneho exportu /odds/v1 do zjednoteného dashboardu (protokol surebet-ingest/1).

Beží ako samostatný proces vedľa zberača (scanner s INGEST_SERVE=1 alebo `python -m surebet.ingestion serve`),
produkčný scanner sa nemení. Dávky sa posielajú bez zmeny (rovnaké epoch/seq/after ako v exporte), dashboard
ich zapisuje rovnakými pravidlami ako lokálny export. Publisher nemá frontu: po každej odpovedi prevezme
kurzory dashboardu (tie sú pravda) a ďalšiu dávku si od exportu vypýta presne od nich. Neistý výsledok
(timeout, prerušené spojenie) = prázdna synchronizačná obálka, ktorá vráti aktuálne kurzory – žiadne
hádanie, či dávka prišla. Spojenie s dashboardom (obálka aspoň raz za sekundu, `bye` pri ukončení) je
oddelené od poradia kurzov: prázdna obálka nikdy nie je dávka kurzov.
"""
from __future__ import annotations

import gzip
import json
import logging
import math
import socket
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

from .wire import TOKEN_HEADER

log = logging.getLogger("surebet.publish")
PROTOCOL = "surebet-ingest/1"
GZIP_MIN = 16384
MAX_ENVELOPE = 8 * 1024 * 1024
MAX_BATCHES = 512
MUTE_SEC = 60.0
BACKOFF = (0.5, 1.0, 2.0, 5.0)
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


class SinkError(Exception):
    """Odpoveď dashboardu, ktorú nemožno spracovať ako výsledok obálky."""

    def __init__(self, status: int, code: str, detail: str = "", retry_after: float | None = None):
        super().__init__(f"{status} {code}: {detail}")
        self.status, self.code, self.detail, self.retry_after = status, code, detail, retry_after


class ExportFeed:
    """Lokálny export /odds/v1 (scanner s INGEST_SERVE=1, `python -m surebet.ingestion serve`)."""

    def __init__(self, url: str, token: str = "", timeout: float = 10.0, http=requests):
        self.url, self._http, self._timeout = url.rstrip("/"), http, timeout
        self._headers = {TOKEN_HEADER: token} if token else {}

    def _get(self, path: str, **params):
        r = self._http.get(self.url + path, params=params, headers=self._headers, timeout=self._timeout)
        r.raise_for_status()
        return r.json()

    def sources(self) -> list[tuple[str, str]]:
        return [(s["bookmaker"], s["source"]) for s in self._get("/odds/v1/sources")]

    def changes(self, bookmaker: str, source: str, cursor: tuple[str, int] | None) -> dict:
        epoch, after = cursor or ("", "")
        return self._get("/odds/v1/changes", bookmaker=bookmaker, source=source, epoch=epoch, after=after)


class HttpSink:
    """POST /ingest/v1/batches s Bearer tokenom; mimo loopbacku iba https."""

    def __init__(self, url: str, token: str, ca_file: str | None = None, timeout: float = 30.0, http=requests):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"neplatná adresa dashboardu {url!r}")
        if u.scheme == "http" and u.hostname not in LOOPBACK:
            raise ValueError("http:// je povolené len na loopback (SSH tunel); inak https:// s --ca-file")
        if not token:
            raise ValueError("chýba token producenta (PUBLISH_TOKEN)")
        self.url = url.rstrip("/") + "/ingest/v1/batches"
        self._token, self._verify, self._timeout, self._http = token, ca_file or True, timeout, http

    def send(self, envelope: dict) -> dict:
        """-> telo odpovede 200. Chyba siete = requests.RequestException (výsledok neznámy)."""
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}
        if len(body) >= GZIP_MIN:
            body, headers["Content-Encoding"] = gzip.compress(body, 5), "gzip"
        r = self._http.post(self.url, data=body, headers=headers, timeout=self._timeout, verify=self._verify)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if r.status_code != 200:
            ra = r.headers.get("Retry-After")
            ra_val: float | None = None
            if isinstance(ra, str) and ra.isascii() and ra.replace(".", "", 1).isdigit():
                try:
                    parsed_ra = float(ra)
                    if math.isfinite(parsed_ra):
                        ra_val = parsed_ra
                except ValueError:
                    pass
            raise SinkError(r.status_code, str(data.get("error", "http_error")), str(data.get("detail", ""))[:300],
                            ra_val)
        return data


@dataclass
class _Stream:
    cursor: tuple[str, int] | None = None   # kurzor dashboardu (nie exportu)
    sent_at: float = 0.0                    # posledná preposlaná dávka (aj prázdna)
    health: object = None
    muted_until: float = 0.0
    mute_why: str = ""                      # prečo je prúd v pauze (hlási sa v problems obálky)
    counters: dict = field(default_factory=dict)


class Publisher:
    def __init__(self, feed: ExportFeed, sink: HttpSink, instance: str = "main", bookmakers: list[str] | None = None,
                 families: dict[str, str] | None = None, interval: float = 0.2, heartbeat: float = 1.0,
                 max_envelope: int = MAX_ENVELOPE, clock=time.time, sleep=time.sleep, agent: str = ""):
        self.feed, self.sink, self.instance = feed, sink, instance
        self.bookmakers = set(bookmakers or [])
        self.families = dict(families or {})
        self.interval, self.heartbeat, self.max_envelope = interval, heartbeat, max_envelope
        self._clock, self._sleep = clock, sleep
        self.run = uuid.uuid4().hex[:16]
        self.agent = (agent or f"surebet-publish {socket.gethostname()}")[:120]
        self.streams: dict[tuple[str, str], _Stream] = {}
        self.unsure = True                  # na štarte kurzory dashboardu nepoznáme
        self.problems: list[str] = []
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.failures = 0
        self.envelopes = 0
        self.stopped = False

    # ------------------------------------------------------------------ obálky

    def _envelope(self, batches: list[dict], bye: bool = False) -> dict:
        return {"protocol": PROTOCOL, "instance": self.instance, "run": self.run, "sent_at": self._clock(),
                "agent": self.agent, "families": self.families, "problems": self.problems[:10],
                "bye": bye, "batches": batches}

    def _send(self, batches: list[dict], bye: bool = False) -> dict:
        data = self.sink.send(self._envelope(batches, bye))
        self.envelopes += 1
        self._adopt(data)
        return data

    def _adopt(self, data: dict) -> None:
        now = self._clock()
        if not isinstance(data, dict):
            data = {}
        results = data.get("results")
        for r in results if isinstance(results, list) else ():
            if not isinstance(r, dict):
                continue
            st = self.streams.setdefault((r.get("bookmaker"), r.get("source")), _Stream())
            st.counters[r.get("status")] = st.counters.get(r.get("status"), 0) + 1
            if r.get("permanent"):
                st.muted_until = now + MUTE_SEC
                st.mute_why = f"{r.get('bookmaker')}/{r.get('source')}: odmietnuté natrvalo ({r.get('detail')})"[:300]
                log.warning("%s/%s: dashboard odmietol natrvalo (%s) – %0.fs pauza", r.get("bookmaker"),
                            r.get("source"), r.get("detail"), MUTE_SEC)
            elif r.get("status") in ("gap", "rejected"):
                log.info("%s/%s: %s (%s) – pošle sa snímka", r.get("bookmaker"), r.get("source"), r.get("status"),
                         r.get("detail"))
        cursors = data.get("cursors")
        for c in cursors if isinstance(cursors, list) else ():
            if not isinstance(c, dict):
                continue
            st = self.streams.setdefault((c.get("bookmaker"), c.get("source")), _Stream())
            seq = c.get("seq")
            ok = (not c.get("resync") and isinstance(c.get("epoch"), str)
                  and type(seq) is int and seq >= 0)
            st.cursor = (c["epoch"], seq) if ok else None
        self.unsure = False
        self.last_ok, self.last_error, self.failures = now, None, 0

    # ------------------------------------------------------------------ jeden krok

    def _due(self, key: tuple[str, str], st: _Stream, batch: dict, now: float) -> bool:
        if not isinstance(batch, dict):
            return False
        if st.cursor is None or batch.get("kind") != "delta":
            return True
        raw_health = batch.get("health")
        health = {k: v for k, v in raw_health.items() if k != "ttl"} if isinstance(raw_health, dict) else {}
        changed = batch.get("fixtures") or batch.get("removed") or batch.get("confirmed") or health != st.health
        return bool(changed) or now - st.sent_at >= self.heartbeat

    def step(self) -> int:
        """Jedna synchronizácia; -> počet preposlaných dávok. Výnimky siete/dashboardu idú volajúcemu."""
        if self.unsure:
            self._send([])                  # zistí kurzory, nič nezapisuje
        now = self._clock()
        try:
            keys = [k for k in self.feed.sources() if not self.bookmakers or k[0] in self.bookmakers]
            self.problems = []
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            self.problems = [f"export {getattr(self.feed, 'url', '')} nedostupný: {type(e).__name__}"[:300]]
            keys = []
        pending: list[tuple[tuple[str, str], dict, int]] = []
        for key in sorted(keys):
            st = self.streams.setdefault(key, _Stream())
            if st.muted_until > now:
                if st.mute_why:
                    self.problems.append(st.mute_why)
                continue
            st.mute_why = ""
            try:
                b = self.feed.changes(key[0], key[1], st.cursor)
                if not isinstance(b, dict):
                    raise ValueError("neplatná odpoveď /changes")
            except (requests.RequestException, ValueError, TypeError) as e:
                self.problems.append(f"{key[0]}/{key[1]}: export {type(e).__name__}"[:300])
                continue
            if self._due(key, st, b, now):
                pending.append((key, b, len(json.dumps(b, separators=(",", ":")))))
        sent, single = 0, False
        while pending or (not sent and now - (self.last_ok or 0) >= self.heartbeat):
            chunk, size = [], 0
            limit = 1 if single else MAX_BATCHES
            while pending and len(chunk) < limit and (not chunk or size + pending[0][2] <= self.max_envelope):
                item = pending.pop(0)
                chunk.append(item)
                size += item[2]
            try:
                self._send([b for _k, b, _s in chunk])  # prázdna obálka = spojenie, nie dávka kurzov
            except SinkError as e:
                if e.status != 413 or not chunk:
                    raise
                if len(chunk) > 1:          # obálka nad limit dashboardu: znova po jednej dávke
                    pending[:0], single = chunk, True
                    continue
                # jedna dávka (snímka sa deliť nesmie) je nad limitom: len tento prúd do pauzy, ostatné idú ďalej
                (key, _b, n), = chunk
                st = self.streams[key]
                st.muted_until = now + MUTE_SEC
                st.mute_why = f"{key[0]}/{key[1]}: dávka {n} B je nad limitom dashboardu ({e.detail})"[:300]
                st.counters["too_large"] = st.counters.get("too_large", 0) + 1
                log.error("%s – zvýš --max-body-mb dashboardu; prúd stojí %.0fs", st.mute_why, MUTE_SEC)
                continue
            for key, b, _s in chunk:
                st = self.streams[key]
                st.sent_at = now
                raw_h = b.get("health")
                st.health = {k: v for k, v in raw_h.items() if k != "ttl"} if isinstance(raw_h, dict) else {}
            sent += len(chunk)
            if not chunk:
                break
        return sent

    def run_forever(self) -> None:
        log.info("Publisher %s (beh %s) -> %s", self.instance, self.run, self.sink.url)
        while not self.stopped:
            t0 = self._clock()
            try:
                self.step()
            except SinkError as e:
                self._failed(e, e.retry_after)
                continue
            except requests.RequestException as e:
                self.unsure = True          # dávka mohla prísť aj nemusela – overí sa synchronizáciou
                self._failed(e, None)
                continue
            self._sleep(max(0.0, self.interval - (self._clock() - t0)))

    def _failed(self, e: Exception, retry_after: float | None) -> None:
        self.failures += 1
        self.last_error = f"{type(e).__name__}: {e}"[:300]
        if isinstance(e, SinkError) and e.status in (400, 401, 403):
            self.unsure = True
            wait = 30.0                     # konfiguračná chyba: nezahlcovať dashboard
        else:
            wait = BACKOFF[min(self.failures, len(BACKOFF)) - 1]
        wait = max(wait, retry_after or 0)
        log.warning("dashboard: %s – ďalší pokus o %.1fs", self.last_error, wait)
        self._sleep(wait)

    def stop(self) -> None:
        self.stopped = True
        try:
            self.sink.send(self._envelope([], bye=True))
        except (requests.RequestException, SinkError) as e:
            log.info("bye sa nepodarilo doručiť (%s) – dashboard prúdy uzná za nedostupné po tichu", e)

    def status(self) -> dict:
        return {"instance": self.instance, "run": self.run, "unsure": self.unsure, "last_ok": self.last_ok,
                "last_error": self.last_error, "envelopes": self.envelopes, "problems": self.problems,
                "streams": {f"{k[0]}/{k[1]}": {"cursor": s.cursor, "muted": s.muted_until > self._clock(),
                                               "counters": s.counters} for k, s in self.streams.items()}}
