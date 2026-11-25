"""Kontrakt cez HTTP: zber môže bežať v inom procese alebo na inom stroji než scanner.

Server (`serve`) vystaví store zberného procesu; `RemoteAdapter` je obyčajný adaptér, ktorý dávky
neťahá od stávkovky, ale z tohto servera. Čitateľ drží kurzor (epoch, after) a dostane deltu alebo –
ak sa nadviazať nedá (reštart, starý kurzor) – snapshot. Záruky sú rovnaké ako v procese: stratená
odpoveď = medzera = zdroj je nepoužiteľný do ďalšej snímky.

  GET /odds/v1/sources                                   -> [{bookmaker, source}]
  GET /odds/v1/changes?bookmaker=&source=&epoch=&after=  -> Batch (contract.to_json)

Predvolene počúva len na 127.0.0.1. Pre druhý stroj nastav adresu aj `token` (hlavička X-Odds-Token);
hodiny oboch strojov musia byť zosynchronizované (NTP) – dávka s časom posunutým o viac než
MAX_CLOCK_SKEW_SEC označí zdroj za nepoužiteľný.
"""
from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

from .adapter import Adapter, BookmakerInfo
from .contract import SNAPSHOT, Batch, ContractError, Health, from_json, iter_json, to_json
from .store import OddsStore

log = logging.getLogger("surebet.ingestion")
MAX_CLOCK_SKEW_SEC = 5.0


def clock_skew(at: float, sent: float, received: float) -> float:
    """Rozdiel hodín producenta voči čitateľovi (+ = čitateľ ide napred). Producent pečiatkuje dávku pri
    odpovedi, takže `at` musí ležať v okne [odoslanie, prijatie]; čas prenosu veľkej snímky (živý test
    25. 11.: Tipos 577 tis. kurzov ~34 s pri plnom CPU) nie je rozídenie hodín. Vek kurzov stráži max_age."""
    return sent - at if at < sent else received - at if at > received else 0.0


TOKEN_HEADER = "X-Odds-Token"
STREAM_MEDIA = "application/vnd.surebet.odds-stream+ndjson"


PREFIX = "/odds/v1/"


def _response(store: OddsStore, path: str, query: dict[str, str]) -> tuple[int, object]:
    if path == PREFIX + "sources":
        return 200, [{"bookmaker": v.bookmaker, "source": v.source} for v in store.sources()]
    if path != PREFIX + "changes":
        return 404, {"error": "not_found"}
    try:
        after = int(query["after"]) if query.get("after") else None
    except ValueError:
        return 400, {"error": "after"}
    batch = store.changes(query.get("bookmaker", ""), query.get("source", ""), query.get("epoch"), after)
    if batch is None:
        return 404, {"error": "unknown_source"}
    return 200, batch


def respond(store: OddsStore, path: str, query: dict[str, str]) -> tuple[int, object]:
    """Odpoveď bez väzby na HTTP knižnicu; overenie prístupu rieši volajúci."""
    code, data = _response(store, path, query)
    return code, to_json(data) if isinstance(data, Batch) else data


def _write_response(handler: BaseHTTPRequestHandler, code: int, data: object) -> None:
    stream = isinstance(data, Batch) and bool(data.fixtures)
    framed = stream and handler.headers.get("Accept") == STREAM_MEDIA
    if not stream:
        body = json.dumps(to_json(data) if isinstance(data, Batch) else data, ensure_ascii=False).encode()
    handler.send_response(code)
    media = STREAM_MEDIA if framed else "application/json"
    handler.send_header("Content-Type", f"{media}; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    if stream:
        handler.close_connection = True
        handler.send_header("Connection", "close")
    else:
        handler.send_header("Content-Length", str(len(body)))
    try:
        handler.end_headers()
        if stream:
            for chunk in iter_json(data, framed=framed):
                handler.wfile.write(chunk)
        else:
            handler.wfile.write(body)
    except ConnectionError:
        handler.close_connection = True  # čitateľ skončil skôr, ďalšie zápasy netreba serializovať


def respond_http(handler: BaseHTTPRequestHandler, store: OddsStore, path: str, query: dict[str, str]) -> None:
    """HTTP export /odds/v1; overenie prístupu rieši volajúci pred odoslaním hlavičiek."""
    _write_response(handler, *_response(store, path, query))


def decode_changes(response: requests.Response) -> tuple[Batch, int]:
    if response.headers.get("Content-Type", "").split(";", 1)[0] != STREAM_MEDIA:
        body = response.content
        return from_json(json.loads(body)), len(body)
    lines = response.iter_lines(chunk_size=64 * 1024)
    header = next(lines, b"")
    size = len(header) + 1

    def fixtures():
        nonlocal size
        for line in lines:
            size += len(line) + 1
            if line == b"null" and next(lines, None) is None:
                return
            yield json.loads(line)
        raise ContractError("Neúplná dávka /odds/v1/changes")

    batch = from_json(json.loads(header), fixture_stream=fixtures())
    return batch, size


def read_changes(http, url: str, params: dict, headers: dict, timeout) -> tuple[Batch, int]:
    with http.get(url, params=params, headers={**headers, "Accept": STREAM_MEDIA},
                  timeout=timeout, stream=True) as response:
        response.raise_for_status()
        return decode_changes(response)


def serve(store: OddsStore, host: str = "127.0.0.1", port: int = 8770, token: str = "") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/healthz":      # pripravenosť procesu pre systemd (nie dôkaz, že tečú kurzy)
                code, data = 200, {"ok": True}
            elif token and not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode(), token.encode()):
                code, data = 403, {"error": "forbidden"}
            else:
                return respond_http(self, store, url.path, {k: v[0] for k, v in parse_qs(url.query).items()})
            _write_response(self, code, data)

    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        raise SystemExit("Export kurzov mimo localhost vyžaduje token.")
    server = ThreadingHTTPServer((host, port), Handler)
    # rozbehnutá serializácia veľkej snímky pre čitateľa nesmie držať proces pri SIGINT (živý test 25. 11.:
    # Fortuna nedobehla do TimeoutStopSec a systemd ju zabil SIGKILL)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="ingest-wire").start()
    return server


class RemoteAdapter(Adapter):
    """Adaptér stávkovky bežiaci inde; tu sa len preberajú jeho dávky.

    `url` môže niesť viac producentov oddelených "|" (napr. LIVE receiver + CDP brána tej istej stávkovky).
    Každý zdroj (bookmaker, source) smie vyrábať len jeden z nich: ak ho ponúkajú dvaja, berie sa prvý
    a jeho dávky sa označia za nepoužiteľné (`duplicate_producer`) – dve epochy toho istého zdroja by
    sa inak striedali a nebolo by jasné, ktorej kurzom veriť. Vlastníctvo zdroja drží posledná úspešná
    odpoveď `/sources` každého producenta: jeho výpadok (timeout, 503) nesmie z druhého urobiť
    samostatného producenta a pustiť duplicitné kurzy do arbitráže – duplicita sa vyvráti až úspešnou
    odpoveďou, ktorá zdroj naozaj neuvádza."""

    # (spojenie, čítanie): kompatibilita aj s producentmi, ktorí posielajú celú snímku naraz.
    def __init__(self, info: BookmakerInfo, url: str, token: str = "", timeout: float | tuple[float, float] = (5.0, 60.0),
                 clock=time.time,
                 http=requests):
        self.urls = [u.strip().rstrip("/") for u in url.split("|") if u.strip()]
        self.info, self.url, self._clock, self._http, self._timeout = info, "|".join(self.urls), clock, http, timeout
        self._headers = {TOKEN_HEADER: token} if token else {}
        self._cursor: dict[str, tuple[str, int] | None] = {}
        self._known: dict[str, list[str]] = {}      # posledná úspešná ponuka /sources na endpoint
        self._error: str | None = None

    def _get(self, base: str, path: str, **params):
        r = self._http.get(base + path, params=params, headers=self._headers, timeout=self._timeout)
        r.raise_for_status()
        return r.json()

    def collect(self) -> list[Batch]:
        out, errors, owner = [], [], {}
        for base in self.urls:
            try:
                names = [s["source"] for s in self._get(base, "/odds/v1/sources")
                         if s.get("bookmaker") == self.info.bookmaker]
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                errors.append(f"{base}: {type(e).__name__}: {e}")   # bez dávky zdroj po ttl sám prejde do stale
                names = self._known.get(base, [])   # nedostupný producent si drží posledné vlastníctvo (fail closed)
            else:
                self._known[base] = names           # len úspešná odpoveď vie zdroj odobrať
            for name in names:
                owner.setdefault(name, []).append(base)
        for name, bases in owner.items():
            base = bases[0]
            dup = (f"duplicate_producer: {name} ponúka {', '.join(bases)}",) if len(bases) > 1 else ()
            epoch, after = self._cursor.get(name) or (None, None)
            sent = self._clock()
            params = {"bookmaker": self.info.bookmaker, "source": name,
                      "epoch": epoch or "", "after": "" if after is None else after}
            try:
                if self._http is requests or isinstance(self._http, requests.Session):
                    b, _ = read_changes(self._http, base + PREFIX + "changes", params, self._headers, self._timeout)
                else:
                    b = from_json(self._get(base, PREFIX + "changes", **params))
            except (requests.RequestException, ContractError, ValueError, KeyError, TypeError) as e:
                errors.append(f"{base}: {type(e).__name__}: {e}")
                if dup:     # duplicita z /sources platí hneď, aj keď /changes neodpovedá: zdroj sa vyprázdni
                    self._cursor[name] = None
                    out.append(Batch(self.info.bookmaker, name, "duplicate_producer", 0, SNAPSHOT, self._clock(),
                                     Health(False, "duplicate_producer", dup + (f"changes: {type(e).__name__}",))))
                continue
            if (b.bookmaker, b.source) != (self.info.bookmaker, name):
                why = f"{base}: export pre {self.info.bookmaker}/{name} vrátil {b.bookmaker}/{b.source}"
                errors.append(why)
                self._cursor[name] = None
                state = "duplicate_producer" if dup else "source_mismatch"
                out.append(Batch(self.info.bookmaker, name, state, 0, SNAPSHOT, self._clock(),
                                 Health(False, state, (*dup, why))))
                continue
            skew = clock_skew(b.at, sent, self._clock())
            if dup:
                b = replace(b, health=Health(False, "duplicate_producer", dup, b.health.ttl))
            elif abs(skew) > MAX_CLOCK_SKEW_SEC:
                b = replace(b, health=Health(False, "clock_skew", (f"clock_skew: {skew:+.1f}s",), b.health.ttl))
            self._cursor[name] = (b.epoch, b.seq)
            out.append(b)
        self._error = "; ".join(errors) or None
        if self._error:
            log.warning("%s: vzdialený zber nedostupný (%s)", self.info.key, self._error)
        return out

    def resync(self, source: str) -> None:
        self._cursor[source] = None

    def status(self) -> dict:
        return {"remote": self.url, "error": self._error}
