"""Kontrakt cez HTTP: zber môže bežať v inom procese alebo na inom stroji než scanner.

Server (`serve`) vystaví store zberného procesu; `RemoteAdapter` je obyčajný adaptér, ktorý dávky
neťahá od stávkovky, ale z tohto servera. Čitateľ drží kurzor (epoch, after) a dostane deltu alebo –
ak sa nadviazať nedá (reštart, starý kurzor) – snapshot. Záruky sú rovnaké ako v procese: stratená
odpoveď = medzera = zdroj je nepoužiteľný do ďalšej snímky.

  GET /odds/v1/sources                                   -> [{bookmaker, source}]
  GET /odds/v1/changes?bookmaker=&source=&epoch=&after=  -> Batch (contract.to_json)
  POST /odds/v1/boost {bookmaker, fixtures: [id]}        -> {ok} (len pri serve(boost=…); inak 404)

`boost` je nepovinná spätná väzba scannera (zápasy so surebetom): producent ich môže chvíľu obnovovať
častejšie, v rámci vlastného rozpočtu požiadaviek. Na kurzy ani ich časy nemá vplyv.

Predvolene počúva len na 127.0.0.1. Pre druhý stroj nastav adresu aj `token` (hlavička X-Odds-Token);
hodiny oboch strojov musia byť zosynchronizované (NTP) – dávka s časom posunutým o viac než
MAX_CLOCK_SKEW_SEC označí zdroj za nepoužiteľný.
"""
from __future__ import annotations

import hmac
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from collections import deque
from concurrent.futures import Future, as_completed
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

try:
    import orjson
except ImportError:
    orjson = None

from . import am01, vectors
from .adapter import Adapter, BookmakerInfo
from .contract import CLOCK_AHEAD_SEC, SNAPSHOT, Batch, ContractError, Health, from_json, iter_json, to_json
from .refresh import (RefreshRequest, RefreshResult, STATUS_ERROR, STATUS_SOURCE_UNAVAILABLE,
                      STATUS_TIMEOUT, STATUS_UNSUPPORTED, parse_boost_payload, unproven)
from .store import OddsStore

log = logging.getLogger("surebet.ingestion")
MAX_CLOCK_SKEW_SEC = CLOCK_AHEAD_SEC
MAX_PARALLEL = 8        # súbežne čítaných prúdov jedného adaptéra; zvyšok čaká, nie sčíta sa s timeoutom
MAX_BOOST_IDS = 200     # zápasov v jednej spätnej väzbe boost (zvyšok sa zahodí)
MAX_BOOST_BODY = 64 * 1024
BOOST_TIMEOUT = (1.0, 2.0)     # spätná väzba je best-effort: visiaci producent nesmie zdržať sken
BOOST_READ_SEC = 5.0           # celé telo POST do tohto času, inak 400 (pomalý klient nedrží vlákno)


def _with_health(b: Batch, health: Health) -> Batch:
    if type(b) is Batch:
        return Batch(b.bookmaker, b.source, b.epoch, b.seq, b.kind, b.at, health, b.after, b.fixtures,
                     b.removed, b.confirmed, b.coverage, b.schema, b.market_confirmed, b.selection_confirmed)
    return replace(b, health=health)


def _read_body(handler: BaseHTTPRequestHandler, size: int, limit: float) -> bytes | None:
    """Presne `size` bajtov do celkového limitu `limit` s; inak None (neúplné/pomalé telo)."""
    deadline, chunks, left = time.monotonic() + limit, [], size
    try:
        while left > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            handler.connection.settimeout(remaining)    # každé čítanie len so zvyškom času
            try:
                chunk = handler.rfile.read1(min(left, 1 << 16))
            except OSError:                             # vrátane socket timeoutu
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    finally:
        handler.connection.settimeout(handler.timeout)


def _spawn(calls: list, workers: int) -> list[Future]:
    """`fn(*args)` v najviac `workers` démonických vláknach. Visiaci prúd tak nezdrží ostatné prúdy ani
    ukončenie procesu (vlákna ThreadPoolExecutor proces pri ukončení čaká až do timeoutu čítania)."""
    jobs = deque((Future(), fn, args) for fn, args in calls)
    futures = [f for f, _, _ in jobs]

    def work() -> None:
        while True:
            try:
                fut, fn, args = jobs.popleft()
            except IndexError:
                return
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn(*args))
                except BaseException as e:      # ako ThreadPoolExecutor: chyba patrí výsledku, nie vláknu
                    fut.set_exception(e)

    for _ in range(min(len(futures), workers)):
        threading.Thread(target=work, daemon=True, name="odds-read").start()
    return futures


def clock_skew(at: float, sent: float, received: float) -> float:
    """Rozdiel hodín producenta voči čitateľovi (+ = čitateľ ide napred). Producent pečiatkuje dávku pri
    odpovedi, takže `at` musí ležať v okne [odoslanie, prijatie]; čas prenosu veľkej snímky (živý test
    25. 11.: Tipos 577 tis. kurzov ~34 s pri plnom CPU) nie je rozídenie hodín. Vek kurzov stráži max_age."""
    try:
        if not (math.isfinite(at) and math.isfinite(sent) and math.isfinite(received)):
            return math.nan
    except (TypeError, OverflowError):
        return math.nan
    return sent - at if at < sent else received - at if at > received else 0.0


TOKEN_HEADER = "X-Odds-Token"
STREAM_MEDIA = "application/vnd.surebet.odds-stream+ndjson"


PREFIX = "/odds/v1/"
COOP_INFO = PREFIX + "coop/info"


def coop_info(bookmaker: str) -> dict:
    """Exact local protocol descriptor. Does not grant work or prove an observation."""
    return {"schema": "surebet-coop-local/3", "bookmaker": bookmaker, "source": "prematch",
            "collector_mode": "native", "endpoints": ["changes", "refresh"]}


def _response(store: OddsStore, path: str, query: dict[str, str]) -> tuple[int, object]:
    if path == COOP_INFO:
        from .registry import infos

        if query.keys() == {"bookmaker"} and any(
            i.bookmaker == query["bookmaker"] and i.prematch and i.collector_mode == "native"
            for i in infos().values()
        ):
            return 200, coop_info(query["bookmaker"])
        return 404, {"error": "not_found"}
    if path == PREFIX + "sources":
        # Export číta aj objekt, ktorý má len `sources()`/`changes()` (napr. brána skillu bookmaker-integration);
        # `catalogue()` je rýchla cesta OddsStore bez tuplovania zápasov.
        catalogue = getattr(store, "catalogue", None)
        pairs = catalogue() if catalogue else [(v.bookmaker, v.source) for v in store.sources()]
        return 200, [{"bookmaker": b, "source": s} for b, s in pairs]
    if path != PREFIX + "changes":
        return 404, {"error": "not_found"}
    try:
        after = int(query["after"]) if query.get("after") else None
    except ValueError:
        return 400, {"error": "after"}
    # `mc=1`: čitateľ rozumie `market_confirmed` (starý export parameter ignoruje a pošle celé zápasy)
    bk, src_name, ep = query.get("bookmaker", ""), query.get("source", ""), query.get("epoch")
    if query.get("coop_health") == "1" and isinstance(store, OddsStore):
        batch = store.changes(bk, src_name, ep, after, market_level=query.get("mc") == "1", coop_health=True,
                              coop_pause={"1": 1, "2": 2}.get(query.get("coop_pause"), 0))
    elif query.get("mc") == "1":
        batch = store.changes(bk, src_name, ep, after, market_level=True)
    else:
        batch = store.changes(bk, src_name, ep, after)
    if batch is None:
        return 404, {"error": "unknown_source"}
    return 200, batch


def respond(store: OddsStore, path: str, query: dict[str, str]) -> tuple[int, object]:
    """Odpoveď bez väzby na HTTP knižnicu; overenie prístupu rieši volajúci."""
    if path == COOP_INFO:
        return 404, {"error": "not_found"}
    code, data = _response(store, path, query)
    return code, to_json(data) if isinstance(data, Batch) else data


def _write_response(handler: BaseHTTPRequestHandler, code: int, data: object,
                    extra_headers: Mapping[str, str] | None = None) -> int:
    """`extra_headers` = hlavičky producenta (CORS, nosniff): prúdová odpoveď ich potrebuje rovnako
    ako celotelová, inak by receiver po prechode na prúd stratil `Access-Control-Allow-Origin`/`Vary`."""
    stream = isinstance(data, Batch) and bool(data.fixtures)
    framed = stream and handler.headers.get("Accept") == STREAM_MEDIA
    if not stream:
        body = json.dumps(to_json(data) if isinstance(data, Batch) else data,
                          ensure_ascii=False, allow_nan=False).encode()
    handler.send_response(code)
    media = STREAM_MEDIA if framed else "application/json"
    handler.send_header("Content-Type", f"{media}; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    for name, value in (extra_headers or {}).items():
        handler.send_header(name, value)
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
    except (OSError, ValueError, TypeError):
        # Vrátane socket.timeout/TimeoutError a strict JSON: neúplná dávka nesmie mať platný koniec.
        handler.close_connection = True  # čitateľ skončil skôr, ďalšie zápasy netreba serializovať
    return code


def respond_http(handler: BaseHTTPRequestHandler, store: OddsStore, path: str, query: dict[str, str],
                 extra_headers: Mapping[str, str] | None = None, *, vector_slots=None,
                 vector_lock=None, vector_store=None) -> int:
    """HTTP export /odds/v1; overenie prístupu rieši volajúci pred odoslaním hlavičiek.

    Vráti stavový kód odpovede (volajúci podľa neho loguje chyby); telo sa pri dávke so zápasmi
    posiela po prúde, takže sa celý `Batch` nikdy nematerializuje."""
    if path == COOP_INFO:  # CDP gateways and shared exports cannot advertise local native readiness.
        return _write_response(handler, 404, {"error": "not_found"}, extra_headers)
    code, data = _response(store, path, query)
    if isinstance(data, Batch) and handler.headers.get("Accept") == STREAM_MEDIA:
        reader, _, ack = handler.headers.get(vectors.HEADER, "").partition(":")
        if reader in ("inspector", "scanner"):
            vectors.send(handler, data, reader, ack, extra_headers,
                         slots=vector_slots, lock=vector_lock, store=vector_store)
            return code
    return _write_response(handler, code, data, extra_headers)


def _lines(chunks) -> Iterator[bytes]:
    """Riadky po prúde bez opakovaného kopírovania: `requests.iter_lines` skladá `pending + chunk`,
    takže jeden viac-MiB riadok (veľký zápas s `extra`) stojí kvadraticky (16 MiB ~1,2 s CPU).
    Tu sa nedokončený riadok dopĺňa do `bytearray` a hotový sa odovzdá raz."""
    pending = bytearray()
    for chunk in chunks:
        pos = 0
        while (end := chunk.find(b"\n", pos)) >= 0:
            line = bytes(pending) + chunk[pos:end] if pending else chunk[pos:end]
            pending.clear()
            yield line.removesuffix(b"\r")     # ako `iter_lines`: CRLF zvlášť neposielame
            pos = end + 1
        pending += chunk[pos:]


# orjson môže celé číslo mimo 64 bitov zmeniť na float. Pri 19+ čísliciach
# za sebou (aj v texte) použijeme pôvodný dekodér vrátane jeho limitu dĺžky.
_DIGITS = bytes.maketrans(b"0123456789", b"0" * 10)


def _load_fixture(line: bytes):
    # orjson 3.13 si dočasne alokuje ~12× veľkosť riadka navyše; veľké detaily necháme stdlib.
    if len(line) <= 512 * 1024 and b"0" * 19 not in line.translate(_DIGITS):
        try:
            return orjson.loads(line)
        except orjson.JSONDecodeError:
            pass
    return json.loads(line)


def decode_changes(response: requests.Response, *, basis=None) -> tuple[Batch, int]:
    media = response.headers.get("Content-Type", "").split(";", 1)[0]
    if media == vectors.MEDIA and basis is None:
        raise ContractError("Neočakávaný vektor trhov")
    if media not in (STREAM_MEDIA, vectors.MEDIA):
        body = response.content
        return from_json(json.loads(body), _consume_header=True), len(body)
    lines = _lines(response.iter_content(chunk_size=64 * 1024))
    header = next(lines, b"")
    size = len(header) + 1

    def fixtures():
        nonlocal size
        # Na 3.11 vie orjson prijať aj vnorenie, ktoré pôvodný čitateľ ani export nezvládnu.
        load = _load_fixture if orjson is not None and sys.version_info >= (3, 12) else json.loads
        for line in lines:
            size += len(line) + 1
            if line == b"null" and next(lines, None) is None:
                return
            yield load(line)
        raise ContractError("Neúplná dávka /odds/v1/changes")

    if media == vectors.MEDIA:
        batch = vectors.decode(json.loads(header), fixtures(), basis)
    else:
        batch = from_json(json.loads(header), fixture_stream=fixtures(), _consume_header=True)
    return batch, size


def read_changes(http, url: str, params: dict, headers: dict, timeout, *, reader="", cache=None) -> tuple[Batch, int]:
    request_headers = {**headers, "Accept": STREAM_MEDIA}
    if cache is not None:
        pair = params["bookmaker"], params["source"]
        last = cache.pop(pair, None)
        if last and last[:3] != (url, params["epoch"], params["after"]):
            last = None
        request_headers[vectors.HEADER] = reader + ":" + (last[3] if last else "-")
    with http.get(url, params=params, headers=request_headers,
                  timeout=timeout, stream=True) as response:
        response.raise_for_status()
        if cache is None or response.headers.get("Content-Type") != vectors.MEDIA:
            return decode_changes(response)
        base, _, token = response.headers.get(vectors.HEADER, "").partition(":")
        if (len(token) != 32 or not all(ch in "0123456789abcdef" for ch in token)
                or (base != "-" and (not last or last[3] != base))):
            raise ContractError("Chýba základ vektora trhov")
        basis = {} if base == "-" else last[4]
        b, size = decode_changes(response, basis=basis)
        if ((b.bookmaker, b.source) != pair or (b.kind == SNAPSHOT and base != "-")
                or (b.kind != SNAPSHOT and (b.epoch, b.after) != (params["epoch"], params["after"]))):
            raise ContractError("Nesúhlasí kurzor vektora trhov")
        cache[pair] = (url, b.epoch, b.seq, token, basis)
        return b, size


def serve(store: OddsStore, host: str = "127.0.0.1", port: int = 8770, token: str = "",
          boost=None, refresh=None) -> ThreadingHTTPServer:
    """`boost(bookmaker, ids)` = spätná väzba scannera na POST /odds/v1/boost (None = 404).
    `refresh(req: RefreshRequest) -> RefreshResult` = cielená revalidácia na POST /odds/v1/refresh (None = 404)."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _parse_url(self):
            try:
                return urlparse(self.path)
            except ValueError:
                _write_response(self, 400, {"error": "bad_request"})
                return None

        @staticmethod
        def _strict_loads(raw: bytes):
            def _reject(val: str):
                raise ValueError(f"bad_constant:{val}")
            return json.loads(raw, parse_constant=_reject)

        def do_GET(self):
            url = self._parse_url()
            if url is None:
                return
            if url.path == "/healthz":      # pripravenosť procesu pre systemd (nie dôkaz, že tečú kurzy)
                code, data = 200, {"ok": True}
            elif token and not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode(), token.encode()):
                code, data = 403, {"error": "forbidden"}
            elif url.path == COOP_INFO:
                from ..bookmaker_config import cooperative_socket_configured

                if (not token or len(self.headers.get_all(TOKEN_HEADER, [])) != 1
                        or host != "127.0.0.1" or self.client_address[0] != "127.0.0.1"
                        or not cooperative_socket_configured()):
                    return _write_response(self, 403, {"error": "forbidden"})
                params = parse_qs(url.query, keep_blank_values=True)
                if params.keys() != {"bookmaker"} or len(params["bookmaker"]) != 1:
                    return _write_response(self, 400, {"error": "bad_request"})
                code, data = _response(store, url.path, {"bookmaker": params["bookmaker"][0]})
                if code == 200:
                    # The normal changes/refresh routes cannot attest native v3
                    # evidence. Do not advertise absent coop routes as mounted.
                    code, data = 503, {"error": "unavailable"}
            else:
                return respond_http(self, store, url.path, {k: v[0] for k, v in parse_qs(url.query).items()})
            _write_response(self, code, data)

        def do_POST(self):
            url = self._parse_url()
            if url is None:
                return
            if not token or not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode(), token.encode()):
                return _write_response(self, 403, {"error": "forbidden"})
            if url.path == PREFIX + "boost":
                if boost is None:
                    return _write_response(self, 404, {"error": "not_found"})
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                    if not 0 < size <= MAX_BOOST_BODY:
                        raise ValueError("size")
                    raw = _read_body(self, size, BOOST_READ_SEC)
                    if raw is None:
                        raise ValueError("body")
                    book, ids, _items = parse_boost_payload(self._strict_loads(raw), max_ids=MAX_BOOST_IDS)
                except (ValueError, KeyError, TypeError, RecursionError):
                    return _write_response(self, 400, {"error": "bad_request"})
                boost(book, ids)
                return _write_response(self, 200, {"ok": True, "accepted": len(ids)})
            if url.path == PREFIX + "refresh":
                if refresh is None:
                    return _write_response(self, 404, {"error": "not_found"})
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                    if not 0 < size <= MAX_BOOST_BODY:
                        raise ValueError("size")
                    raw = _read_body(self, size, BOOST_READ_SEC)
                    if raw is None:
                        raise ValueError("body")
                    req = RefreshRequest.from_json(self._strict_loads(raw))
                except (ValueError, KeyError, TypeError, RecursionError):
                    return _write_response(self, 400, {"error": "bad_request"})
                res = refresh(req)
                return _write_response(self, 200, res.to_json() if isinstance(res, RefreshResult) else res)
            return _write_response(self, 404, {"error": "not_found"})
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
        self._vectors = {}                            # základ vektorov patrí kurzoru – maže sa spolu s ním
        self._known: dict[str, list[str]] = {}      # posledná úspešná ponuka /sources na endpoint
        self._owners: dict[str, tuple[str, ...]] = {}
        self._error: str | None = None
        self._rounds = 0                            # dokončených prechodov prúdmi (pre `ready`)
        self._boost_lock = threading.Lock()
        # na producenta: posledná čakajúca množina (novšia prepíše staršiu) a budík jeho vlákna
        self._boost_next: dict[str, list[str]] = {}
        self._boost_wake: dict[str, threading.Event] = {}
        self._boost_stopped = False                 # po stop() boost nič nespúšťa až do ďalšieho start()

    def _get(self, base: str, path: str, **params):
        r = self._http.get(base + path, params=params, headers=self._headers, timeout=self._timeout)
        r.raise_for_status()
        return r.json()

    def _names(self, base: str) -> tuple[str, list[str] | None, str | None]:
        """Ponuka jedného producenta; chyba sa vráti, nevyhadzuje – ostatní producenti idú ďalej."""
        try:
            raw = self._get(base, "/odds/v1/sources")
            if not isinstance(raw, list):
                raise TypeError("sources musí byť zoznam")
            names: list[str] = []
            for s in raw:
                if not isinstance(s, dict):
                    raise TypeError("položka sources musí byť objekt")
                if s.get("bookmaker") == self.info.bookmaker:
                    src_name = s["source"]
                    if not isinstance(src_name, str) or not src_name:
                        raise TypeError("source musí byť neprázdny reťazec")
                    names.append(src_name)
            return base, names, None
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
            return base, None, f"{base}: {type(e).__name__}: {e}"

    def _batch(self, base: str, name: str, params: dict) -> Batch:
        if self._http is requests or isinstance(self._http, requests.Session):
            trace = am01.active(self.info.bookmaker, name)
            if trace:
                start = time.time()
                am01.emit('begin', params['epoch'], None if params['after'] == '' else params['after'],
                          None, start=start)
            try:
                b, size = read_changes(self._http, base + PREFIX + "changes", params, self._headers, self._timeout,
                                       reader="scanner", cache=self._vectors)
            except Exception as exc:
                if trace:
                    error = ('timeout' if isinstance(exc, requests.Timeout) else
                             'transport' if isinstance(exc, requests.RequestException) else
                             'decode' if isinstance(exc, (ValueError, ContractError)) else 'other')
                    am01.emit('read', params['epoch'], None, None, start=start, end=time.time(), error=error)
                raise
            if trace:
                am01.emit('read', b.epoch, b.seq, b.at, start=start, end=time.time(), after=b.after,
                          size=size, ttl=b.health.ttl, usable=b.health.usable)
            return b
        return from_json(self._get(base, PREFIX + "changes", **params))

    def _parallel(self, fn, items) -> list:
        """Výsledky vo vlastných vláknach (spojenie je HTTP klient, nie zdieľaný stav)."""
        if len(items) < 2:
            return [fn(i) for i in items]
        return [f.result() for f in as_completed(_spawn([(fn, (i,)) for i in items], MAX_PARALLEL))]

    def collect(self) -> list[Batch]:
        return list(self.stream())

    def ready(self, live: bool) -> bool:
        """Prvý úplný prechod prúdmi (pri jednorazovom skene sa naň čaká)."""
        return self._rounds > 0

    def stream(self) -> Iterator[Batch]:
        """Dávky postupne, ako jednotlivé prúdy (producent, zdroj) dorazia.

        Každý prúd sa číta vlastným vláknom: visiaci producent zdrží len vlastné dáta (tie po `ttl`
        stárnou a scanner ich prestane používať), nie aplikáciu zdravých prúdov ani LIVE sken.
        Kurzor (`_cursor`) a vlastníctvo (`_known`) mení len toto vlákno, keď výsledok preberá."""
        offers = {base: (names, error) for base, names, error in self._parallel(self._names, self.urls)}
        errors, owner = [], {}
        for base in self.urls:                  # poradie producentov drží `url`, nie poradie odpovedí
            names, error = offers[base]
            if error:
                errors.append(error)            # bez dávky zdroj po ttl sám prejde do stale
                names = self._known.get(base, [])   # nedostupný producent si drží posledné vlastníctvo (fail closed)
            else:
                self._known[base] = names       # len úspešná odpoveď vie zdroj odobrať
            for name in names:
                owner.setdefault(name, []).append(base)
        before, self._owners = self._owners, {name: tuple(bases) for name, bases in owner.items()}
        for name, old in before.items():
            new = self._owners.get(name, ())
            if old == new:
                continue
            self._cursor.pop(name, None)
            self._vectors.pop((self.info.bookmaker, name), None)
            reason = ("duplicate_producer" if len(new) > 1 else
                      "producer_changed" if new else "source_removed")
            yield Batch(self.info.bookmaker, name, "remote:" + reason, 0, SNAPSHOT, self._clock(),
                        Health(False, reason))
        tasks = {}
        for name, bases in owner.items():
            epoch, after = self._cursor.get(name) or (None, None)
            dup = (f"duplicate_producer: {name} ponúka {', '.join(bases)}",) if len(bases) > 1 else ()
            params = {"bookmaker": self.info.bookmaker, "source": name,
                      "epoch": epoch or "", "after": "" if after is None else after, "mc": "1"}
            tasks[name] = (bases[0], params, dup, self._clock())
        calls = list(tasks.items())
        futures = dict(zip(_spawn([(self._batch, (base, name, params)) for name, (base, params, _, _) in calls],
                                  MAX_PARALLEL),
                           [(name, base, dup, sent) for name, (base, _, dup, sent) in calls]))
        for fut in as_completed(futures):
            name, base, dup, sent = futures[fut]
            batch = self._accept(fut, base, name, dup, sent, errors)
            if batch is not None:
                yield batch
        self._rounds += 1
        self._error = "; ".join(errors) or None
        if self._error:
            log.warning("%s: vzdialený zber nedostupný (%s)", self.info.key, self._error)

    def _accept(self, fut, base: str, name: str, dup: tuple, sent: float, errors: list) -> Batch | None:
        """Výsledok prúdu -> dávka pre store (alebo None): duplicita, cudzia identita a hodiny sa
        rozhodujú tu, aby čitateľ nikdy nedostal dávku, ktorej nemá veriť."""
        try:
            b = fut.result()
        except (requests.RequestException, ContractError, ValueError, KeyError, TypeError, RecursionError) as e:
            errors.append(f"{base}: {type(e).__name__}: {e}")
            if isinstance(e, ContractError):
                self._cursor[name] = None
                self._vectors.pop((self.info.bookmaker, name), None)
            if dup:     # duplicita z /sources platí hneď, aj keď /changes neodpovedá: zdroj sa vyprázdni
                self._cursor[name] = None
                self._vectors.pop((self.info.bookmaker, name), None)
                return Batch(self.info.bookmaker, name, "duplicate_producer", 0, SNAPSHOT, self._clock(),
                             Health(False, "duplicate_producer", dup + (f"changes: {type(e).__name__}",)))
            return None
        if (b.bookmaker, b.source) != (self.info.bookmaker, name):
            why = f"{base}: export pre {self.info.bookmaker}/{name} vrátil {b.bookmaker}/{b.source}"
            errors.append(why)
            self._cursor[name] = None
            self._vectors.pop((self.info.bookmaker, name), None)
            state = "duplicate_producer" if dup else "source_mismatch"
            return Batch(self.info.bookmaker, name, state, 0, SNAPSHOT, self._clock(),
                         Health(False, state, (*dup, why)))
        skew = clock_skew(b.at, sent, self._clock())
        if dup:
            b = _with_health(b, Health(False, "duplicate_producer", dup, b.health.ttl))
        elif not math.isfinite(skew) or abs(skew) > MAX_CLOCK_SKEW_SEC:
            b = _with_health(b, Health(False, "clock_skew", (f"clock_skew: {skew:+.1f}s",), b.health.ttl))
        self._cursor[name] = (b.epoch, b.seq)
        return b

    def resync(self, source: str) -> None:
        self._cursor[source] = None
        self._vectors.pop((self.info.bookmaker, source), None)   # základ vektorov patrí kurzoru

    def boost(self, fixture_ids) -> None:
        """Spätná väzba producentom (best-effort, na pozadí – sken na doručenie nečaká): chyba, visiaci producent
        ani chýbajúci endpoint (brána, receiver) nič nemenia a nič sa nehromadí. Každý producent má vlastné vlákno:
        requests aj pri allow_redirects=False číta telo 3xx, takže pomalý producent by inak zdržal ostatných."""
        if not self._headers or getattr(self._http, "post", None) is None:
            return
        ids = sorted(fixture_ids)[:MAX_BOOST_IDS]
        if not ids:
            return
        with self._boost_lock:
            if self._boost_stopped:   # boost súbežný so stop() by inak znovu spustil vlákno
                return
            for base in self.urls:
                self._boost_next[base] = ids
                wake = self._boost_wake.get(base)
                if wake is None:
                    wake = self._boost_wake[base] = threading.Event()
                    threading.Thread(target=self._boost_loop, args=(base, wake), daemon=True,
                                     name=f"boost-{self.info.key}").start()
                wake.set()

    def start(self) -> None:
        with self._boost_lock:
            self._boost_stopped = False

    def stop(self) -> None:
        """Zahodí čakajúce požiadavky. Rozpracované vlákno drží svoj slot aj pri okamžitom start()."""
        with self._boost_lock:
            self._boost_stopped = True
            wakes = tuple(self._boost_wake.values())
            self._boost_next.clear()
        for wake in wakes:
            wake.set()

    def _boost_loop(self, base: str, wake: threading.Event) -> None:
        while True:
            wake.wait()
            wake.clear()
            with self._boost_lock:
                if self._boost_stopped:
                    del self._boost_wake[base]
                    return
                ids = self._boost_next.pop(base, None)
            if not ids:
                continue
            try:
                # telo odpovede sa nečíta (stream + close); bez presmerovaní: token ani ID zápasov nesmú odísť inam
                self._http.post(base + PREFIX + "boost", json={"bookmaker": self.info.bookmaker, "fixtures": ids},
                                headers=self._headers, timeout=BOOST_TIMEOUT, allow_redirects=False,
                                stream=True).close()
            except Exception as e:  # noqa: BLE001 – best-effort; vlákno nesmie skončiť, inak boost nemá konzumenta
                log.debug("%s: boost %s zlyhal: %s", self.info.key, base, e)

    def status(self) -> dict:
        return {"remote": self.url, "error": self._error}

    def refresh_request(self, req: RefreshRequest, *, ticket=None) -> RefreshResult:
        """Ohraničená vzdialená revalidácia cez `POST /odds/v1/refresh` (C4)."""
        if ticket is not None:
            # refresh/1 cannot bind a local dispatch to a paid response.
            return unproven(req, "unsupported_native_ticket")
        if not self.urls:
            return RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=STATUS_SOURCE_UNAVAILABLE, source_state="DISABLED", error="no_remote_urls",
            )
        t0 = self._clock()
        sec = max(0.5, req.deadline_ms / 1000.0)
        timeout = (min(5.0, sec), sec + 1.0)
        last_err: str | None = None
        saw_unsupported = False
        for base in self.urls:
            try:
                resp = self._http.post(
                    base + PREFIX + "refresh", json=req.to_json(),
                    headers=self._headers, timeout=timeout, allow_redirects=False,
                )
                if resp.status_code == 404:
                    saw_unsupported = True
                    continue
                if resp.status_code == 403:
                    last_err = "forbidden"
                    continue
                if resp.status_code != 200:
                    last_err = f"http_{resp.status_code}"
                    continue
                return RefreshResult.from_json(resp.json())
            except requests.Timeout:
                return RefreshResult(
                    request_id=req.request_id, candidate_id=req.candidate_id,
                    bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                    status=STATUS_TIMEOUT, source_state="UNKNOWN",
                    elapsed_ms=int((self._clock() - t0) * 1000), error="http_timeout",
                )
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {e}"
        return RefreshResult(
            request_id=req.request_id, candidate_id=req.candidate_id,
            bookmaker=req.bookmaker, fixture_id=req.fixture_id,
            status=STATUS_UNSUPPORTED if saw_unsupported and not last_err else STATUS_ERROR,
            source_state="UNKNOWN", elapsed_ms=int((self._clock() - t0) * 1000),
            error=last_err or "refresh_endpoint_not_mounted",
        )

    def refresh(self, fixture_id: str, *, market_ids=None, deadline_ms: int | None = None,
                force_fresh: bool = False) -> bool:
        req = RefreshRequest(
            bookmaker=self.info.bookmaker,
            fixture_id=fixture_id,
            market_ids=tuple(market_ids or ()),
            deadline_ms=deadline_ms or 4000,
            force_fresh=force_fresh,
        )
        return self.refresh_request(req).ok


class BaseChromeAdapter(RemoteAdapter):
    """Consumer of a browser collector's Gateway export. No browser ownership here."""

    @classmethod
    def from_config(cls, info: BookmakerInfo):
        from .. import config
        url = config.INGEST_REMOTE.get(info.key) or config.CDP_GATEWAY_URL
        return cls(info, url, config.INGEST_REMOTE_TOKEN)
