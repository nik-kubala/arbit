"""Ohľaduplný HTTP klient pre verejné REST API stávkovky (pôvodne `surebet/fortuna/api.py`).

Adaptér ho dedí alebo vytvorí s vlastnou základnou adresou, hlavičkami a menom (`name` je kľúč limitera
a označenie v logu). Nepridáva cookies, tokeny ani falošné hlavičky.

- jeden `requests.Session` na pruh s poolom keep-alive spojení (`pool_maxsize = max_in_flight`, gzip/deflate),
- najviac `max_in_flight` súbežných požiadaviek (semafor) a centrálny odstup štartov cez providers.RateLimiter
  (kľúč podľa pruhu: PRE-MATCH a LIVE majú vlastný pruh),
- adaptívny odstup: pri 429/503/5xx/timeoute sa interval zdvojnásobí (najviac `max_interval`), po sérii úspechov
  sa postupne vracia k `min_interval` – nikdy nie pod neho (nakonfigurovaný limit je strop rýchlosti),
- výsledok vždy `Result`: úspech s dátami (aj prázdny zoznam) je iné než zlyhanie,
- 429/503: rešpektuje Retry-After (sekundy aj HTTP dátum), inak exponenciálny backoff s jitterom,
- 401/403/407 a explicitná HTTP výzva (`CF-Mitigated: challenge`): fail closed, zdroj sa do reštartu nepýta,
- `redirects=False` (API, ktoré nikdy legitímne nepresmerováva): 3xx je brána prístupu (napr. presmerovanie
  na offline/údržbu len pre našu IP) a správa sa ako 401/403 – fail closed, presmerovanie sa nesleduje,
- natívna serverová jednotka s `SUREBET_NATIVE_STOP_FILE`: 401/403/407/429/výzva (aj 3xx pri `redirects=False`)
  zastavia zdroj aj po reštarte,
- adaptívne tempo (`transport/rate.py`): bez explicitného envelope sa nezvyšuje (latencia ho môže spomaliť);
  s ním rastie len pri zdravých tlakových oknách a spomaľuje pri chybách/latencii, stav a backoff ukladá podľa zdroja a pruhu,
- pauza sa kontroluje aj po čakaní v limiteri (požiadavky čakajúce vo fronte po 429 už neodídu),
- opakované 5xx/timeouty: krátka pauza s backoffom; jednotlivá požiadavka sa hneď neopakuje,
- strop dekódovaného tela `max_bytes` (Result.error "too_large") a metriky: latencie p50/p95/p99, req/s,
  MB/s (prenos aj telo), statusy, rozpracované požiadavky; časovanie požiadavky je dvojité – čakanie vo
  fronte (slot + rozpočet) ide do `queue_wait_ms` a odozva zdroja dispatch -> prijaté hlavičky (TTFB, bez
  prenosu/parsovania tela) do `ttfb_ms` a latenčného signálu regulátora (učenie len z úspešných 2xx bez
  presmerovaného reťazca, zmluva s CDP) – rovnaké kľúče `queue_wait_ms`/`request_latency_ms` ako browserový
  regulátor v `tools/bet365-cdp/adaptive-rate.mjs`,
- dekódovanie tela (`orjson_ok`): orjson len pre telá do `ORJSON_MAX` bez 19+ číslic za sebou a len na
  runtime s doloženou paritou (`ORJSON_DEPTH_PARITY`, 3.13); inak `_ok` volá `json.loads` sám, takže
  typy hodnôt, hĺbkový limit, výsledok aj chybová správa sú so stdlib zhodné,
- `traffic()`: kumulatívne počítadlá prenosu (`TRAFFIC_SCHEMA`) od vzniku inštancie – bajty tela tak, ako ich
  http.client číta zo socketu (pred dekompresiou, vrátane chunked rámcov), rekonštruované hlavičky odpovede,
  odhad odoslanej požiadavky; neúspešné požiadavky zvlášť. TLS/TCP réžia ani neprečítané telá chýb sa nerátajú.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError, NewConnectionError

try:                                    # orjson dekóduje bežné telá 1,8–2× rýchlejšie (viď orjson_ok)
    import orjson
except ImportError:                     # voliteľná závislosť: bez nej sa správa nemení
    orjson = None

from ...providers import RateLimiter
from . import proxy as _proxy
from .rate import AdaptiveRate
log = logging.getLogger(__name__)
CHUNK = 64 * 1024
RECOVER_AFTER = 20            # po koľkých úspechoch po sebe sa adaptívny interval zmenší
RECOVER_FACTOR = 0.8          # ... a o koľko (postupný návrat, nie skok)
BACKOFF_FLOOR = 0.1           # najmenší interval po spomalení, aj keď je min_interval 0
METRIC_SAMPLES = 8192         # posledné požiadavky pre metriky (ohraničená pamäť)
DISCOVERY_ENDPOINTS = frozenset(("categories", "events", "sports", "tournaments", "session", "discovery",
                                 "sports_tree"))
_TOKENISH = re.compile(rb"[A-Za-z0-9+/=_-]{24,}")    # tokeny/base64 sa do logu nedostanú
TRAFFIC_SCHEMA = "surebet-traffic/1"   # spoločný tvar počítadiel prenosu (natívne zberače aj CDP automat)
TRAFFIC_METHOD = "socket-read"         # bajty čítané zo socketového čítača odpovede, nie zo siete jadra
_TITLE = re.compile(rb"<title[^>]*>([^<]{0,120})", re.I)
ORJSON_MAX = 512 * 1024       # orjson alokuje prechodne ~12× telo; väčšie telá necháme stdlib
# orjson prijme vnorenie do 1024, ale stdlib na 3.11 pri default recursion limite zvládne len ~995 a sám
# by telo odmietol `RecursionError` – fast path preto beží len na runtime, kde je parita doložená (3.13).
# Iný runtime (3.11, 3.12, 3.14, 3.15) dekóduje pôvodný `json.loads`; doplnenie verzie vyžaduje dôkaz.
ORJSON_DEPTH_PARITY = ((3, 13),)
_ORJSON_GATE = sys.version_info[:2] in ORJSON_DEPTH_PARITY
_DIGITS = bytes.maketrans(b"0123456789", b"0" * 10)   # 19+ číslic = celé číslo mimo 64 bitov
_MISSING = object()           # "orjson nič nevrátil" – `null` je platná hodnota, preto sentinel


def orjson_ok(body: bytes | bytearray) -> bool:
    """Smie telo dekódovať orjson? Vracia True len pre bezpečnú triedu vstupov.

    orjson sa od stdlib líši pri celých číslach mimo 64 bitov (ticho float) a pri NaN/Infinity/1e999,
    UTF-16/32 BOM, osamotených surrogátoch a vnorení >1024 (výnimka namiesto hodnoty). Preto:

    - telá nad `ORJSON_MAX` necháme stdlib (orjson alokuje prechodne ~12× telo),
    - tela s 19+ číslicami za sebou (aj v texte) necháme stdlib – uint64+1 by orjson zmenil na float,
    - runtime bez doloženej parity (`ORJSON_DEPTH_PARITY`) necháme stdlib: orjson prijme 1024 úrovní,
      ale stdlib na 3.11 pri default recursion limite zvládne len ~995 a hlbšie telo by odmietol
      `RecursionError`; inde by `_ok` vrátil dáta, ktoré baseline odmieta.

    Volajúci (`PoliteHTTP._ok`) pri True skúsi `orjson.loads` a pri `orjson.JSONDecodeError` volá
    `json.loads` **vo svojom rámci** – hĺbkový aj chybový prejav stdlib tak ostáva presne ako baseline.
    """
    return (orjson is not None and _ORJSON_GATE and isinstance(body, (bytes, bytearray))
            and len(body) <= ORJSON_MAX and b"0" * 19 not in body.translate(_DIGITS))


def _where(url: str | None) -> str:
    """Host a cesta bez dotazu (query môže niesť tajné hodnoty)."""
    u = urlsplit(url or "")
    return f"{u.netloc}{u.path}" or "-"


def body_hint(r, body: bytes | bytearray, e: Exception) -> str:
    """Krátky bezpečný popis tela, ktoré nie je JSON: typ, kódovanie, presmerovanie, titulok, začiatok tela."""
    headers = getattr(r, "headers", None) or {}
    head = _TOKENISH.sub(b"~", body[:120])
    hops = " ".join(f"{h.status_code}" for h in getattr(r, "history", None) or ())
    title = _TITLE.search(body[:65536])
    return (f"({headers.get('Content-Type') or '-'}, {headers.get('Content-Encoding') or 'identity'}, "
            f"{type(e).__name__}: {str(e)[:80]}, "
            + (f"presmerovanie {hops} -> {_where(getattr(r, 'url', None))}, " if hops else "")
            + (f"titulok {_TOKENISH.sub(b'~', title.group(1).strip())!r}, " if title else "")
            + f"začiatok {head!r})")


@dataclass(frozen=True, slots=True, repr=False)
class PaidStart:
    """at is local admission time; granted_at preserves the authority clock on RPC."""
    id: str
    book: str
    node: str
    instance: str
    fence: str
    purpose: str
    ticket: str | None
    at: float
    granted_at: float | None = None


@dataclass(frozen=True, slots=True, repr=False)
class PaidResponse:
    start: PaidStart
    started_at: float
    finished_at: float
    payload_hash: str | None = None
    outcome: str = "ok"


@dataclass(frozen=True)
class Result:
    ok: bool
    status: int | None = None
    data: Any = None
    error: str | None = None        # not_found / rate_limited / blocked / paused / timeout / connection /
    elapsed: float = 0.0            # server_error / http_<kód> / invalid_json / too_large
    started_at: float = 0.0         # kedy sa požiadavka odoslala (pre poradie odpovedí)
    finished_at: float = 0.0
    bytes_wire: int = 0             # prenesené bajty (po kompresii), 0 = neznáme
    bytes_body: int = 0             # dekódované telo
    challenge: bool = False         # explicitná HTTP výzva (bez tela/hlavičiek v diagnostike)
    coop_refused: bool = False      # miestna strata prenájmu; žiadny signál o zdraví poskytovateľa
    paid: PaidResponse | None = field(default=None, repr=False, compare=False)
    payload_hash: str | None = field(default=None, repr=False, compare=False)

    @property
    def not_found(self) -> bool:
        return self.status == 404


def _connection_failure(exc: requests.RequestException) -> bool:
    """Require the direct requests → urllib3 → OS connect chain, never message text."""
    if type(exc) is not requests.ConnectionError or exc.response is not None or len(exc.args) != 1:
        return False
    # requests chains the retry error implicitly; any explicit cause must agree.
    retry = exc.args[0]
    if (type(retry) is not MaxRetryError or exc.__context__ is not retry
            or (exc.__cause__ is not None and exc.__cause__ is not retry)):
        return False
    reason = retry.reason
    if type(reason) is not NewConnectionError:
        return False
    cause = reason.__cause__
    if not ((type(cause) is ConnectionRefusedError and cause.errno == errno.ECONNREFUSED)
            or (type(cause) is OSError and cause.errno == errno.ENETUNREACH)):
        return False
    # urllib3 raises explicitly from each underlying error. The OS error must be terminal.
    for outer, inner in ((retry, reason), (reason, cause), (cause, None)):
        if (outer.__context__ is not inner or outer.__cause__ is not inner
                or getattr(outer, "response", None) is not None):
            return False
    conn = getattr(reason, "conn", None)
    return getattr(retry.pool, "proxy", True) is None and getattr(conn, "proxy", True) is None


def retry_after(value: str | None, now: float) -> float | None:
    """Retry-After v sekundách alebo HTTP dátume -> počet sekúnd čakania."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - now)
    except (TypeError, ValueError, IndexError):
        return None


def percentile(values: list[float], q: float) -> float | None:
    """Percentil metódou najbližšieho poradia; `values` musia byť zoradené."""
    if not values:
        return None
    k = max(0, min(len(values) - 1, int(round(q / 100 * len(values) + 0.5)) - 1))
    return values[k]


def percentiles(values: Iterable[float], qs: tuple[float, ...] = (50, 95, 99), digits: int = 1) -> dict:
    data = sorted(values)
    out = {}
    for q in qs:
        v = percentile(data, q)
        out[f"p{q:g}"] = None if v is None else round(v, digits)
    return out


class _CountingReader:
    """Obal socketového čítača odpovede: počíta bajty, ktoré http.client/urllib3 skutočne prečítali (telo pred
    dekompresiou vrátane chunked rámcov). Stav pripojenia ani dáta nemení."""
    __slots__ = ("_fp", "n")

    def __init__(self, fp):
        self._fp, self.n = fp, 0

    def read(self, *a):
        b = self._fp.read(*a)
        self.n += len(b)
        return b

    def read1(self, *a):
        b = self._fp.read1(*a)
        self.n += len(b)
        return b

    def readline(self, *a):
        b = self._fp.readline(*a)
        self.n += len(b)
        return b

    def readinto(self, buf):
        k = self._fp.readinto(buf)
        self.n += k or 0
        return k

    def __getattr__(self, name):
        return getattr(self._fp, name)


def _meter(r) -> _CountingReader | None:
    """Napojí počítadlo na socket odpovede (stream=True: telo ešte nie je prečítané). None = nemerateľné."""
    inner = getattr(getattr(r, "raw", None), "_fp", None)
    fp = getattr(inner, "fp", None)
    if fp is None:
        return None
    meter = _CountingReader(fp)
    inner.fp = meter
    try:
        r._sb_meter = meter
    except AttributeError:
        pass
    return meter


def _head_bytes(r) -> int:
    """Veľkosť stavového riadku a hlavičiek odpovede (HTTP/1.1, rekonštrukcia z prijatých hodnôt)."""
    orig = getattr(getattr(r, "raw", None), "_original_response", None)
    msg = getattr(orig, "msg", None)
    if orig is None or msg is None:
        return 0
    return len(f"HTTP/1.1 {orig.status} {orig.reason}\r\n") + 2 + sum(len(k) + len(v) + 4 for k, v in msg.items())


def _request_bytes(req) -> int:
    """Odhad odoslaných bajtov požiadavky: riadok, Host, hlavičky a telo (bez TLS/TCP réžie)."""
    if req is None or not getattr(req, "url", None):
        return 0
    headers = getattr(req, "headers", None) or {}
    n = len(f"{req.method} {req.path_url} HTTP/1.1\r\n") + 2 + sum(len(k) + len(str(v)) + 4 for k, v in headers.items())
    if not any(k.lower() == "host" for k in headers):
        n += len(f"Host: {urlsplit(req.url).netloc}\r\n")
    body = getattr(req, "body", None)
    return n + (len(body.encode()) if isinstance(body, str) else len(body) if isinstance(body, bytes) else 0)


class PoliteHTTP:
    def __init__(self, base: str, headers: dict[str, str], name: str, min_interval: float = 0.5,
                 lane: str = "prematch", timeout: float = 15,
                 block_pause: float = 900, session: requests.Session | None = None,
                 clock: Callable[[], float] = time.time, rate_wait: Callable[[str, float], None] | None = None,
                 max_in_flight: int = 4, max_bytes: int = 16 * 2**20, max_interval: float = 8.0,
                 adaptive: bool = True, rate_initial_rps: float | None = None,
                 rate_adaptive_ceiling_rps: float | None = None, rate_hard_max_rps: float | None = None,
                 rate_window_sec: float | None = None, rate_state: str | Path | None = None,
                 redirects: bool = True,
                 rate_authorization_kind: str | None = None,
                 rate_operator_desired_max_rps: float | None = None,
                 rate_technical_max_rps: float | None = None,
                 proxy: _proxy.ResolvedProxy | None = None):
        self.base, self.name = base.rstrip("/"), name
        self.min_interval, self.lane, self.timeout, self.block_pause = min_interval, lane, timeout, block_pause
        self._redirects = {} if redirects else {"allow_redirects": False}   # False: 3xx = brána prístupu, fail closed
        self._coop = os.environ.get("SUREBET_COOP_SOCKET") if lane == "prematch" else None
        if self._coop is not None:
            self._redirects = {"allow_redirects": False}  # one permit cannot authorize a redirect chain
        self.max_in_flight = max(1, int(max_in_flight))
        self.max_bytes, self.adaptive = max_bytes, adaptive
        self.max_interval = max(max_interval, min_interval)
        private = name.strip().lower() in ("monacobet", "monacobetsk")
        if proxy is None and (private or os.environ.get(_proxy.ENV_PROXIES_FILE)):
            proxy = _proxy.resolve_proxy_for_bookmaker("monacobet" if private else name)
        if private and (not proxy.private_route or not proxy.enabled):
            proxy = _proxy.ResolvedProxy("monacobet", True, error="proxy_required")
        self._proxy: _proxy.ResolvedProxy = proxy if proxy is not None else _proxy.ResolvedProxy(bookmaker=name)
        self._private_proxy = self._proxy.enabled and self._proxy.private_route
        self._proxy_error: str | None = None
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=2, pool_maxsize=self.max_in_flight, pool_block=True)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            try:
                _proxy.apply_proxy_to_session(session, self._proxy)
            except _proxy.ProxyConfigError as e:
                self._proxy_error = (self._proxy._error_code or "proxy_config_error") if self._private_proxy else str(e)
                session.trust_env = False
                session.proxies = {}
        elif self._proxy.enabled:
            try:
                _proxy.apply_proxy_to_session(session, self._proxy)
            except _proxy.ProxyConfigError as e:
                self._proxy_error = (self._proxy._error_code or "proxy_config_error") if self._private_proxy else str(e)
        if private and not self._proxy_error:
            # Pin the proxy per request, independently of mutable Session defaults.
            self._redirects = dict(allow_redirects=False, verify=True, proxies=session.proxies.copy())
        self.session = session
        self.session.headers.update(headers)
        self.clock = clock
        self._rate_wait = rate_wait or RateLimiter.wait
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.max_in_flight)
        legacy_rps = 1.0 / min_interval if min_interval > 0 else 1.0 / 0.05
        self.rate = AdaptiveRate(name, lane, legacy_rps, initial_rps=rate_initial_rps,
                                 adaptive_ceiling_rps=rate_adaptive_ceiling_rps,
                                 hard_max_rps=rate_hard_max_rps, window_sec=rate_window_sec,
                                 state=rate_state, clock=clock,
                                 authorization_kind=rate_authorization_kind,
                                 operator_desired_max_rps=rate_operator_desired_max_rps,
                                 technical_max_rps=rate_technical_max_rps)
        # Najkratší povolený odstup (1/hard) musí platiť aj vtedy, keď je menší než pôvodný max_interval.
        self.max_interval = max(self.max_interval, 1.0 / self.rate.hard)
        self.rate.use_transport_timing()     # latenciu pre regulátor meria transport (dispatch -> hlavičky)
        self.interval = min_interval         # aktuálny (adaptívny) odstup štartov
        explicit = any(v is not None for v in (rate_initial_rps, rate_adaptive_ceiling_rps, rate_hard_max_rps))
        if min_interval > 0 or explicit:     # uložené tempo prežije reštart, ale nikdy nie pod hard strop
            self.interval = min(self.max_interval, max(1.0 / self.rate.hard, self.rate.interval()))
        if self._coop is not None:
            self.rate.identify_pause()
        self.paused_until = self.rate.backoff if self.rate.paused() else 0.0
        self._pause_proof = None  # a restored deadline has no proof of the failure class
        self._connect_failures = 0
        self.pause_reason: str | None = "uložený backoff" if self.paused_until else None
        self._demand = False
        self._pending = self._overdue = 0
        stop_file = os.environ.get("SUREBET_NATIVE_STOP_FILE")
        self._stop_file = Path(stop_file) if stop_file else None
        self._terminal = False
        self._fails = 0                      # po sebe idúce zlyhania servera/siete
        self._rate_hits = 0                  # po sebe idúce 429
        self._ok_streak = 0
        self.counts: Counter = Counter()     # (endpoint, výsledok) -> počet
        self.total = 0
        self.in_flight = 0
        self.bytes_wire = 0
        self.bytes_body = 0
        self.last_ok_at = 0.0
        self.last_error: str | None = None
        self._since = clock()
        # (finished_at, latencia s, wire, body, endpoint, výsledok, status)
        self._samples: deque = deque(maxlen=METRIC_SAMPLES)
        self._evicted_until = -math.inf
        self._epoch = os.urandom(6).hex()      # nová inštancia = nové počítadlá prenosu (Inspector vidí reset)
        self._traffic: Counter = Counter()
        self._traffic_ep: dict[str, Counter] = {}

    # ------------------------------------------------------------------ stav
    def paused(self) -> bool:
        return self._access_stopped() or self.clock() < self.paused_until or self.rate.paused()

    def set_demand(self, flag: bool, *, pending: int | None = None, overdue: int | None = None) -> None:
        """Plánovač oznámi tlak na čerstvosť a existujúce počty (pending/overdue) pre Inspector."""
        self._demand = bool(flag)
        if pending is not None:
            self._pending = max(0, int(pending))
        if overdue is not None:
            self._overdue = max(0, int(overdue))

    def _access_stopped(self) -> bool:
        if not self._terminal and self._stop_file is not None:
            try:
                self._stop_file.stat()
            except FileNotFoundError:
                return False
            except OSError:
                log.exception("%s: stav STOP nie je čitateľný", self.name)
            self.pause_reason = f"Trvalý STOP: {self._stop_file}"
            self._terminal = True
        return self._terminal

    def _stop_access(self, label: str) -> None:
        self.pause_reason = self.last_error = f"Trvalý STOP: {label}"
        self._terminal = True
        if self._stop_file is None:
            log.warning("%s %s: %s (STOP bez marker súboru)", self.name, self.lane, self.pause_reason)
            return
        try:
            # Už samotná existencia súboru blokuje štart, aj pri neúplnom zápise.
            with self._stop_file.open("x") as f:
                f.write(f"{label}\n")
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            pass
        except OSError:
            log.exception("%s: stav STOP sa nepodarilo uložiť", self.name)
        log.warning("%s %s: %s (%s)", self.name, self.lane, self.pause_reason, self._stop_file)

    def coop_pause(self, reported_until=None):
        return self.coop_pause_snapshot(reported_until)[0]

    def coop_pause_snapshot(self, reported_until=None, *, observed_at=None):
        """Read scope and generation together, even if AdaptiveRate has yet to be mirrored.

        For a missing HTTP reason, only a pause overlapping this collection is evidence.
        """
        with self._lock:
            until, generation = self.rate.pause()
            if self._terminal or until < self.paused_until or (observed_at is not None and until <= observed_at):
                return None, None
            proof = self._pause_proof
            if (generation and proof and self.paused_until == until == proof[2]
                    and (self.clock() < until or reported_until == until)):
                return proof, generation
            return None, generation

    def coop_unpaused(self, http_stat=None, now=None):
        """Positive proof that a pause known to this coop transport has ended.

        Returns the time from which the proof holds and the identity of that
        pause. Absence of a pause is not proof: lost AdaptiveRate state also
        looks like zero pause. Neither is a deadline without its identity.
        """
        if (self._coop is None or self._stop_file is None or self._proxy_error is not None
                or self._access_stopped()):
            return None
        with self._lock:
            t = self.clock() if now is None else now
            until, pause = self.rate.pause()
            if (type(t) not in (int, float) or not math.isfinite(t) or t <= 0
                    or self._terminal or not pause or until <= 0 or until < self.paused_until
                    or t < until or self.clock() < until):
                return None
            if not isinstance(http_stat, dict):
                return None
            if http_stat.get("terminal") is not False or http_stat.get("paused_until") is not None:
                return None
            ar = http_stat.get("adaptive_rate")
            if not isinstance(ar, dict) or ar.get("backoff_until") is not None:
                return None
            proxy = http_stat.get("proxy")
            if isinstance(proxy, dict) and proxy.get("error"):
                return None
            if self.paused_until > 0:
                return float(t), pause
            # Ended before this start: date it by its own deadline, so that the
            # sidecar rejects a record older than the pause it has seen.
            return until, pause

    def _pause(self, seconds: float, reason: str, *, scope=None) -> None:
        with self._lock:
            now = self.clock()
            until = now + seconds
            if self._coop is not None:
                # An overlapping provider wait must never become host-local,
                # even if it is shorter than a late connection failure's wait.
                prior = self._pause_proof
                if scope == "local" and self._connect_failures != self._fails:
                    scope = None
                if self.paused_until > now:
                    if not prior or prior[2] != self.paused_until:
                        scope = None
                    elif scope and prior[0] == "pair":
                        scope = "pair"
                self._pause_proof = (scope, now, max(until, self.paused_until)) if scope else None
            if until > self.paused_until:
                self.paused_until, self.pause_reason = until, reason
                log.warning("%s %s: pauza %.0f s (%s)", self.name, self.lane, seconds, reason)
            # Pod zámkom: hlásenie nesmie spojiť nový termín s identitou predchádzajúcej pauzy.
            self.rate.note_pause(until)

    def _slow_down(self) -> None:
        """Volať pod zámkom: dočasné zlyhanie servera -> väčší odstup štartov.
        S explicitne povoleným adaptívnym rozsahom rozhoduje o znížení `AdaptiveRate` (3× transient / 5 % okna)."""
        self._ok_streak = 0
        if self.rate.authorized:
            return
        if self.adaptive:
            self.interval = max(1.0 / self.rate.hard, BACKOFF_FLOOR, min(self.max_interval, self.interval * 2))
            self.rate.note_interval(1.0 / self.interval)

    def _sync_rate(self, *, scope=None) -> None:
        """Premietne rozhodnutie regulátora do odstupu; bez explicitného povolenia len spomaľuje."""
        rate = self.rate
        with self._lock:                     # súbežné _slow_down nesmie byť prepísané starým odstupom
            target = rate.interval()
            if rate.authorized or target > self.interval:
                self.interval = min(self.max_interval, max(1.0 / rate.hard, target))
            until = rate.backoff
            if rate.paused() and until > self.paused_until:
                if self._coop is not None:
                    now = self.clock()
                    snapshot = rate.snapshot()
                    change = snapshot["last_adjustment"] or {}
                    if change.get("reason") == "latency" and self._since <= change["at"] <= now:
                        scope, now = "pair", change["at"]
                    if scope == "local" and (change.get("reason") != "transient_errors"
                                             or self._connect_failures != self._fails):
                        scope = None
                    if self.paused_until > now or snapshot["backoff_until"] != until:
                        scope = None  # concurrent, unclassified extension
                    self._pause_proof = (scope, now, until) if scope else None
                self.paused_until, self.pause_reason = until, "adaptívne spomalenie"

    def metrics(self, window: float = 60.0) -> dict:
        with self._lock:
            now = self.clock()
            samples = [s for s in self._samples if s[0] >= now - window]
            complete = self._evicted_until < now - window
            in_flight, interval = self.in_flight, self.interval
        span = max(1e-6, min(window, now - self._since))
        lat = [s[1] * 1000 for s in samples]
        by_ep: dict[str, list] = {}
        status: Counter = Counter()
        outcomes: Counter = Counter()
        for s in samples:
            by_ep.setdefault(s[4], []).append(s)
            status[str(s[6]) if s[6] is not None else "none"] += 1
            outcomes[s[5]] += 1
        wire = sum(s[2] for s in samples)
        body = sum(s[3] for s in samples)
        # A snapshot of actual completed responses from this transport only.
        # No proxy exceptions, local pauses, persisted errors or outcome-based inference.
        responses = [s[6] for s in samples if type(s[6]) is int and 200 <= s[6] <= 599]
        http_window = None
        if responses and complete and window == 60 and all(self._since <= s[0] <= now for s in samples):
            http_window = dict(pid=os.getpid(), since=max(self._since, now - window), at=now,
                               responses=len(responses), http_403=responses.count(403), http_429=responses.count(429))
        return {
            "window": window,
            "http_window": http_window,
            "requests": len(samples),
            "requests_per_sec": round(len(samples) / span, 3),
            "mb_per_sec_wire": round(wire / span / 2**20, 4),
            "mb_per_sec_body": round(body / span / 2**20, 4),
            "latency_ms": percentiles(lat),
            "latency_ok_ms": percentiles(s[1] * 1000 for s in samples if s[5] == "ok"),
            "ttfb_ms": percentiles((s[8] * 1000 for s in samples if s[8] is not None)),
            "queue_wait_ms": percentiles(s[7] * 1000 for s in samples),
            "by_endpoint": {ep: {"count": len(v), **percentiles((x[1] * 1000 for x in v), (50, 95)),
                                 "bytes_wire": sum(x[2] for x in v), "bytes_body": sum(x[3] for x in v)}
                            for ep, v in sorted(by_ep.items())},
            "status": dict(status),
            "outcomes": dict(outcomes),
            "in_flight": in_flight,
            "max_in_flight": self.max_in_flight,
            "interval": round(interval, 4),
            "min_interval": self.min_interval,
        }

    def stats(self) -> dict:
        by_endpoint: dict[str, dict[str, int]] = {}
        with self._lock:
            counts = list(self.counts.items())
        for (endpoint, outcome), n in counts:
            by_endpoint.setdefault(endpoint, {})[outcome] = n
        return {"lane": self.lane, "requests": self.total, "by_endpoint": by_endpoint,
                "paused_until": self.paused_until if self.clock() < self.paused_until else None,
                "pause_reason": self.pause_reason, "terminal": self._terminal,
                "last_ok_at": self.last_ok_at or None, "last_error": self.last_error,
                "consecutive_failures": self._fails, "bytes_wire": self.bytes_wire, "bytes_body": self.bytes_body,
                "proxy": {**self._proxy.public_dict(), **({"error": self._proxy_error} if self._proxy_error else {})},
                "adaptive_rate": self.rate.snapshot({"pending": self._pending, "overdue": self._overdue}),
                "metrics": self.metrics(), "traffic": self.traffic()}
    def traffic(self) -> dict:
        """Kumulatívne počítadlá prenosu od vzniku inštancie (`epoch`); Inspector z nich počíta prírastky."""
        with self._lock:
            c = dict(self._traffic)
            endpoints = {ep: dict(v) for ep, v in self._traffic_ep.items()}
        return {"schema": TRAFFIC_SCHEMA, "method": TRAFFIC_METHOD, "epoch": self._epoch, "since": self._since,
                "at": self.clock(), "c": c, "endpoints": endpoints}

    def _count_traffic(self, endpoint: str, r, meter: _CountingReader | None, ok: bool, body: int) -> None:
        """Jedna požiadavka do počítadiel prenosu (aj neúspešná). Každá odpoveď sa započíta práve raz."""
        c = Counter(requests=1)
        if r is None:                        # timeout/spojenie: odpoveď neprišla, odoslané bajty nevieme
            c.update(failed=1, unmeasured=1)
        else:
            for hop in getattr(r, "history", None) or ():   # presmerovania prečítal requests ešte pred `send()`
                c["requests"] += 1
                c["tx"] += _request_bytes(getattr(hop, "request", None))
                c["rx"] += _head_bytes(hop) + self._wire(hop, 0)
            head, wire = _head_bytes(r), (meter.n if meter is not None else 0)
            c["tx"] += _request_bytes(getattr(r, "request", None))
            c["rx"] += head + wire
            if meter is None and not head:
                c["unmeasured"] += 1
            if wire:
                c.update(body_wire=wire, body=body)
            if not ok:
                c.update(failed=1, failed_rx=head + wire)
                declared = str((getattr(r, "headers", None) or {}).get("Content-Length") or "")
                if not wire and declared.isdigit():   # telo chyby sa nečíta; server ho poslal aj tak
                    c["unread"] += int(declared)
        with self._lock:
            self._traffic.update(c)
            self._traffic_ep.setdefault(endpoint, Counter()).update(c)

    # ------------------------------------------------------------------ požiadavka
    def get(self, path: str, params: dict | list | None = None, endpoint: str = "other", *, ticket=None) -> Result:
        return self._request(endpoint, lambda: self.session.get(self.base + path, params=params,
                                                                timeout=self.timeout, stream=True, **self._redirects),
                             ticket=ticket)

    def post(self, path: str, body: Any, endpoint: str = "other", headers: dict | None = None, *, ticket=None) -> Result:
        """POST s JSON telom (API, ktoré čítanie ponuky robí POSTom); rovnaké limity, pauzy a stropy ako get()."""
        return self._request(endpoint, lambda: self.session.post(self.base + path, json=body, headers=headers,
                                                                 timeout=self.timeout, stream=True,
                                                                 **self._redirects), ticket=ticket)

    def _request(self, endpoint: str, send, *, ticket=None) -> Result:
        now = self.clock()
        if ticket is not None and self._coop is None:
            return self._standby(endpoint)
        if self._proxy_error is not None:
            self.last_error = f"proxy_config_error: {_proxy.redact_proxy_text(self._proxy_error)}"
            return Result(False, error="proxy_config_error", started_at=now, finished_at=now)
        if self._access_stopped():
            return Result(False, error="blocked", started_at=now, finished_at=now)
        if now < self.paused_until or self.rate.paused():
            return self._paused(endpoint, now)
        kind, demand = ("discovery" if endpoint in DISCOVERY_ENDPOINTS else "refresh"), self._demand
        with self._slots:
            self._rate_wait(f"{self.name}-{self.lane}", self.interval)
            grant = None
            if self._coop is not None:
                from ...coop.authority import BACKSTOP, PRIMARY, SEND_WINDOW
                from ...coop.protocol import local_permit
                from ...coop.schema import identifier, native, number
                if self._stop_file is None:
                    return self._paused(endpoint, self.clock())
                began = time.monotonic()
                admission = local_permit(self._coop, self.name, op="begin",
                                         **({"ticket": ticket} if ticket is not None else {}))
                if native(self.name) and isinstance(admission, PaidStart):
                    grant = admission
                    fence = grant.fence
                    if (grant.book != self.name or grant.ticket != ticket or not identifier(grant.id)
                            or not identifier(grant.instance) or grant.node not in (PRIMARY, BACKSTOP)
                            or not number(grant.at) or not number(grant.granted_at)
                            or abs(grant.at - grant.granted_at) > .5
                            or grant.node == BACKSTOP and not 0 <= grant.at - grant.granted_at < SEND_WINDOW
                            or grant.purpose != ("collect" if ticket is None else "verify")):
                        return self._standby(endpoint)
                elif not native(self.name) and ticket is None:
                    fence = admission
                else:
                    return self._standby(endpoint)
                if not identifier(fence):
                    return self._standby(endpoint)
            started = self.clock()
            if self._access_stopped():
                return Result(False, error="blocked", started_at=started, finished_at=started)
            if started < self.paused_until or self.rate.paused():   # pauza počas čakania v limiteri
                return self._paused(endpoint, started)
            if self._coop is not None and time.monotonic() - began >= SEND_WINDOW:
                return self._standby(endpoint)
            if grant is not None and not 0 <= started - grant.at < SEND_WINDOW:
                return self._standby(endpoint)
            with self._lock:
                self.total += 1
                self.in_flight += 1
            try:
                result = self._send(send, endpoint, started, kind, demand, enqueued=now)
                # Preserve actual denial/backoff handling, but never let a late response
                # create or retire a fixture after another collector took ownership.
                paid = None
                if self._coop is not None and (result.ok or result.not_found):
                    if grant is not None:
                        if not grant.at <= started == result.started_at <= result.finished_at <= self.clock():
                            return self._standby(endpoint)
                        if result.ok and result.status == 200 and result.error is None:
                            paid = PaidResponse(grant, started, result.finished_at, result.payload_hash)
                        elif result.not_found and not result.ok and result.error == "not_found":
                            paid = PaidResponse(grant, started, result.finished_at, outcome="not_found")
                        else:
                            return self._standby(endpoint)
                    if (self._access_stopped() or local_permit(self._coop, self.name, op="valid", fence=fence,
                                                              **({"paid": paid} if paid else {})) is not True):
                        return self._standby(endpoint)
                    if result.not_found:
                        paid = None
                return replace(result, paid=paid) if paid or result.paid else result
            finally:
                with self._lock:
                    self.in_flight -= 1

    def _standby(self, endpoint: str) -> Result:
        now = self.clock()
        if self.paused():
            return self._paused(endpoint, now)
        with self._lock:
            self.counts[(endpoint, "standby")] += 1
        return Result(False, error="paused", started_at=now, finished_at=now, coop_refused=True)

    def _paused(self, endpoint: str, now: float) -> Result:
        with self._lock:
            self.counts[(endpoint, "paused")] += 1
        return Result(False, None, None, "paused", 0.0, now, now)

    def _send(self, send, endpoint: str, started: float, kind: str, demand: bool, enqueued: float) -> Result:
        queue_wait = max(0.0, started - enqueued)     # slot + čakanie na rozpočet; nie latencia zdroja
        try:
            r = send()
        except requests.exceptions.ProxyError as e:
            self._count_traffic(endpoint, None, None, False, 0)
            # Fail-closed: zlyhaná proxy NIKDY nespadne na priame spojenie; prihlasovacie údaje redigujeme.
            if self._private_proxy:
                tunnel = re.search(r"Tunnel connection failed: (403|407)\b", str(e))
                error = "proxy_connect_" + tunnel[1] if tunnel else "proxy_error"
                self._stop_access(error)
                return self._fail(endpoint, None, error, started, kind=kind, demand=demand,
                                  timing=(queue_wait, None))
            detail = "" if self._proxy.private_route else _proxy.redact_proxy_text(f"{type(e).__name__}: {e}")
            return self._fail(endpoint, None, "proxy_error", started, detail, kind=kind, demand=demand,
                              timing=(queue_wait, None))
        except requests.Timeout:
            self._count_traffic(endpoint, None, None, False, 0)
            return self._fail(endpoint, None, "timeout", started, kind=kind, demand=demand,
                              timing=(queue_wait, None))
        except requests.RequestException as e:
            self._count_traffic(endpoint, None, None, False, 0)
            name = type(e).__name__
            detail = name if getattr(requests.exceptions, name, None) is type(e) else "RequestException"
            direct = (not self._proxy.enabled and getattr(self.session, "trust_env", None) is False
                      and getattr(self.session, "proxies", None) == {})
            return self._fail(endpoint, None, "connection", started, detail, kind=kind, demand=demand,
                              connect_failure=direct and _connection_failure(e),
                              timing=(queue_wait, None))
        # stream=True (aj interne pri POST): send() sa vráti až po prijatí hlavičiek odpovede, pred čítaním
        # tela – bez ohľadu na to, či sa telo použije ako JSON alebo text. Latencia zdroja pre regulátor
        # je dispatch -> hlavičky, nikdy nie prenos/parsovanie tela.
        headers_at = self.clock()
        timing = (queue_wait, max(0.0, headers_at - started))
        # Latenčné učenie len z reálnych úspešných 2xx bez redirect reťazca (zmluva s CDP): chybové
        # (4xx/5xx/timeout/spojenie) aj presmerované odpovede majú plnú diagnostiku a stavovú spätnú
        # väzbu (`observe`), ale do latenčných ani frontových vzoriek nepatria.
        if 200 <= r.status_code < 300 and not getattr(r, "history", None):
            self.rate.record_transport_timing(timing[0] * 1000.0, timing[1] * 1000.0)
        meter, res = _meter(r), None
        try:
            res = self._handle(r, endpoint, started, kind, demand, timing)
            return res
        finally:
            self._count_traffic(endpoint, r, meter, bool(res and res.ok), res.bytes_body if res else 0)
            close = getattr(r, "close", None)
            if close is not None:
                close()

    def _handle(self, r, endpoint: str, started: float, kind: str, demand: bool, timing) -> Result:
        status = r.status_code
        headers = getattr(r, "headers", None) or {}
        challenge = next((v for k, v in headers.items() if str(k).lower() == "cf-mitigated"), "")
        if isinstance(challenge, str) and challenge.strip().lower() == "challenge":
            finished = self.clock()
            self.last_error = "challenge"
            self._record(endpoint, "challenge", started, finished, 0, 0, status, timing)
            self.rate.observe(started, "restricted", kind, demand)
            if self._stop_file is not None:
                self._stop_access("challenge")
            else:                            # výslovná výzva je fail closed aj bez marker súboru
                self.pause_reason = "challenge – zastavené"
                self._terminal = True
            return Result(False, status, None, "blocked", finished - started, started, finished, challenge=True)
        if status == 200:
            return self._ok(r, endpoint, started, kind, demand, timing)
        finished = self.clock()
        if status == 404:
            with self._lock:
                self._fails = self._connect_failures = 0
            self._record(endpoint, "not_found", started, finished, 0, 0, status, timing)
            self.rate.observe(started, "other", kind, demand)
            return Result(False, status, None, "not_found", finished - started, started, finished)
        # API s redirects=False legitímne nepresmerováva: 3xx (offline/údržba len pre túto IP) = brána prístupu
        gate = bool(self._redirects) and 300 <= status < 400
        where = (f" presmerovanie -> {_where(headers.get('Location'))}"
                 if gate and not self._private_proxy and self._coop is None else "")
        if (gate or status in (401, 403, 407, 429)) and self._stop_file is not None:
            self._stop_access(f"HTTP {status}{where}")
            self._record(endpoint, "blocked", started, finished, 0, 0, status, timing)
            self.rate.observe(started, "restricted", kind, demand)
            return Result(False, status, None, "blocked", finished - started, started, finished)
        if gate or status in (401, 403, 407):  # odmietnutie prístupu = fail closed, žiadne ďalšie pokusy
            self.last_error = f"blocked {status}{where}"
            self.pause_reason = f"HTTP {status}{where} – zastavené"
            self._terminal = True
            self._record(endpoint, "blocked", started, finished, 0, 0, status, timing)
            self.rate.observe(started, "restricted", kind, demand)
            log.warning("%s %s %s: %s", self.name, self.lane, endpoint, self.pause_reason)
            return Result(False, status, None, "blocked", finished - started, started, finished)
        if status in (429, 503):
            with self._lock:
                self._connect_failures = 0
                self._rate_hits += 1
                hits = self._rate_hits
                self._slow_down()
            wait = retry_after(r.headers.get("Retry-After"), finished)
            retry = wait
            if wait is None:
                wait = min(900.0, 30.0 * 2 ** (hits - 1)) * random.uniform(1.0, 1.25)
            self.last_error = f"HTTP {status}"
            self._record(endpoint, "rate_limited", started, finished, 0, 0, status, timing)
            self.rate.observe(started, "transient", kind, demand, retry=retry or 0.0)
            scope = "pair" if status == 503 else None
            self._sync_rate(scope=scope)
            reason = (f"HTTP {status}" if self._private_proxy or self._coop is not None
                      else f"HTTP {status}, Retry-After {r.headers.get('Retry-After')!r}")
            self._pause(max(wait, 1.0), reason, scope=scope)
            return Result(False, status, None, "rate_limited", finished - started, started, finished)
        return self._fail(endpoint, status, "server_error" if status >= 500 else f"http_{status}", started,
                          kind=kind, demand=demand, timing=timing)

    def _ok(self, r, endpoint: str, started: float, kind: str, demand: bool, timing) -> Result:
        wire = body_len = 0
        payload_hash = None
        if hasattr(r, "iter_content"):
            try:
                body, wire, body_len = self._read_body(r)
            except requests.RequestException as e:
                return self._fail(endpoint, 200, "connection", started, type(e).__name__, kind=kind, demand=demand,
                                  timing=timing)
            if body is None:
                finished = self.clock()
                self.last_error = f"too_large > {self.max_bytes} B"
                self._record(endpoint, "too_large", started, finished, wire, body_len, 200, timing)
                self.rate.observe(started, "invalid", kind, demand)
                log.warning("%s %s %s: odpoveď väčšia než %d B – zahodená", self.name, self.lane, endpoint,
                            self.max_bytes)
                return Result(False, 200, None, "too_large", finished - started, started, finished, wire, body_len)
            if self._coop is not None:
                payload_hash = hashlib.sha256(body).hexdigest()
            data = _MISSING
            if orjson_ok(body):
                try:
                    data = orjson.loads(body)
                except ValueError:      # orjson.JSONDecodeError (NaN/BOM/surrogáty/hĺbka >1024)
                    pass
            try:
                if data is _MISSING:    # stdlib v tomto rámci: rovnaký hĺbkový aj chybový prejav
                    data = json.loads(body)
            except ValueError as e:
                detail = "" if self._private_proxy else body_hint(r, body, e)
                return self._fail(endpoint, 200, "invalid_json", started, detail, wire=wire,
                                  body=body_len, kind=kind, demand=demand, timing=timing)
        else:                                       # injektovaná testovacia session bez streamovania
            try:
                data = r.json()
            except ValueError:
                return self._fail(endpoint, 200, "invalid_json", started, kind=kind, demand=demand, timing=timing)
        finished = self.clock()
        with self._lock:
            self._fails = self._connect_failures = self._rate_hits = 0
            self._ok_streak += 1
            if not self.rate.authorized and self.adaptive and self.interval > self.min_interval \
                    and self._ok_streak >= RECOVER_AFTER:
                self.interval = max(self.min_interval, self.interval * RECOVER_FACTOR)
                self._ok_streak = 0
                self.rate.note_interval(1.0 / self.interval, "healthy_recovery")
            self.last_ok_at = finished
        self._record(endpoint, "ok", started, finished, wire, body_len, 200, timing)
        self.rate.observe(started, "ok", kind, demand)
        self._sync_rate()
        return Result(True, 200, data, None, finished - started, started, finished, wire, body_len,
                      payload_hash=payload_hash)

    def _read_body(self, r) -> tuple[bytearray | None, int, int]:
        """Streamované čítanie so stropom veľkosti -> (telo alebo None pri prekročení, prenos, telo).

        Jediný rastúci buffer (bytearray) namiesto zoznamu častí a `b"".join`: `json.loads` aj `body_hint`
        prijímajú bajty aj bytearray, takže sa telo na konci nekopíruje a v pamäti nie sú časti aj zlepené telo.
        """
        body = bytearray()
        size = 0
        for chunk in r.iter_content(CHUNK):
            size += len(chunk)
            if size > self.max_bytes:
                return None, self._wire(r, size), size
            body += chunk
        return body, self._wire(r, size), size

    @staticmethod
    def _wire(r, fallback: int) -> int:
        meter = getattr(r, "_sb_meter", None)
        if isinstance(meter, _CountingReader):   # urllib3 tell() pri chunked odpovedi vracia 0
            return meter.n
        tell = getattr(getattr(r, "raw", None), "tell", None)
        try:
            return int(tell()) if tell is not None else fallback
        except (TypeError, ValueError, OSError):
            return fallback

    def _record(self, endpoint: str, outcome: str, started: float, finished: float, wire: int, body: int,
                status: int | None, timing: tuple[float, float | None] = (0.0, None)) -> None:
        with self._lock:
            self.counts[(endpoint, outcome)] += 1
            self.bytes_wire += wire
            self.bytes_body += body
            if len(self._samples) == self._samples.maxlen:
                self._evicted_until = max(self._evicted_until, self._samples[0][0])
            self._samples.append((finished, max(0.0, finished - started), wire, body, endpoint, outcome, status,
                                  timing[0], timing[1]))

    def _fail(self, endpoint: str, status: int | None, error: str, started: float, detail: str = "",
              wire: int = 0, body: int = 0, *, kind: str, demand: bool, connect_failure: bool = False,
              timing: tuple[float, float | None] = (0.0, None)) -> Result:
        finished = self.clock()
        with self._lock:
            self._fails += 1
            fails = self._fails
            self._connect_failures = self._connect_failures + 1 if connect_failure else 0
            scope = "local" if self._connect_failures == fails and fails >= 3 else None
            if error in ("timeout", "connection", "server_error"):
                self._slow_down()
        self.last_error = f"{error} {detail}".strip()
        self._record(endpoint, error, started, finished, wire, body, status, timing)
        outcome = "transient" if error in ("timeout", "connection", "server_error") else "invalid"
        self.rate.observe(started, outcome, kind, demand)
        legacy_pause = min(300.0, 5.0 * 2 ** (fails - 5)) * random.uniform(1.0, 1.3) if fails >= 5 else 0.0
        self._sync_rate(scope=scope)
        adaptive_pause = max(0.0, self.rate.backoff - finished)
        pause = max(legacy_pause, adaptive_pause)
        if fails in (1, 5) or fails % 50 == 0:
            log.warning("%s %s %s: %s (%d. zlyhanie po sebe)", self.name, self.lane, endpoint, self.last_error,
                        fails)
        if pause > 0:
            self._pause(pause, f"{fails} zlyhaní po sebe"
                        if self._coop is None and fails >= 5 and legacy_pause >= adaptive_pause
                        else "adaptívne spomalenie", scope=scope)
        return Result(False, status, None, error, finished - started, started, finished, wire, body)
