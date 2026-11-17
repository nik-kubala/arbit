"""Fortuna browser zber: hub protokolu 2 (rozšírenie -> Receiver -> dashboard).

Hub prijíma už bezpečnostne vyčistené dávky (Receiver ich sanitizuje) a drží jediný stav
zachytávajúci natívne dáta kariet. Nič sa nedopytuje Fortuny: spracúvajú sa len správy,
ktoré poslalo rozšírenie. Bezpečná LIVE základňa sa odvodzuje výhradne z existujúceho
LiveSync (surebet/fortuna/live.py), a to jeden LiveSync na fyzický socket:

- seq je súvislé pre (client_instance, run_id, tab_id, generation); ACK potvrdzuje najdlhší
  SÚVISLÝ prefix, diera kontinuitu zneplatní a obnova vyžaduje novú úplnú snímku,
- REST telá sa ukladajú ako nemenné capture dvojice (raw + parsované existujúcim parserom),
  oneskorené telo nesmie prepísať novší stav (porovnávajú sa časy požiadavky a WS pozorovaní),
- kvalifikovaná LIVE snímka je len taká, ktorej požiadavka ZAČALA až po pozorovanom SUBSCRIBE
  na tom istom fyzickom sockete; snímka pred odberom zostáva diagnostická,
- nový socket ani nová generácia nesmie potvrdiť dáta iného socketu/generácie,
- UNSUBSCRIBE iba s id zneplatní presne príslušnú detailovú základňu, heartbeaty ju neoživia,
- overview je iba diagnostický kanál: nikdy nezmaže detailný trh,
- nič sa nestícha: neznáme typy správ, topiky a poškodené rámce idú do errors().

Väzba na interné polia LiveSync je držaná v jednej pomocnej funkcii ``_live_fixture``
(LiveSync nemá verejný getter jedného zápasu).
"""
from __future__ import annotations

import copy
import json
import math
import re
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, parse_qsl, urlsplit

from ..ingestion.transport import stomp
from ..fortuna.live import GLOBAL_TOPICS, PREFIX_MARKET, TOPIC_FIXTURES, LiveSync
from ..fortuna.model import REST, WS
from ..fortuna.prematch import _tier
from ..fortuna.parse import (Issues, parse_fixture, parse_market, parse_markets, parse_sport,
                             parse_tournament)

PROTOCOL = 2
TOPIC_TOURNAMENTS = "/topic/offer/sk/tournaments"

STATUS_CONNECTED = "CONNECTED"
STATUS_NO_SESSION = "NO_SESSION"
STATUS_STALE = "STALE"
STATUS_NO_EXTENSION = "NO_EXTENSION"

# Povolené verejné originy odkazov: kanonický web + loopback pre lokálny mock (E2E).
DEFAULT_PUBLIC_ORIGINS = ("https://www.ifortuna.sk", "http://127.0.0.1", "http://localhost")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

MAX_SOURCES = 200
MAX_SOCKETS = 400
MAX_LINKS = 4000
MAX_UNHANDLED = 64
MAX_PENDING = 100_000
MAX_TEXT = 500
PREMATCH_TIERS = ((1, 60), (6, 180), (24, 600), (None, 1800))
PLAN_MAX_TOPICS = 2000
PLAN_MAX_FETCH = 600
PLAN_RECENT_SEC = 15.0
PLAN_STARTED_GRACE_SEC = 3600.0


_MESSAGE_TYPES = frozenset({
    "attached", "detached", "rest", "links", "ws_open", "ws_connected", "ws_subscribe",
    "ws_unsubscribe", "ws_frame", "ws_heartbeat", "ws_closed", "ws_error", "rest_error",
    "capture_error", "capture_gap", "overflow", "scheduler"})

_LINK_CHARSET = re.compile(r"[A-Za-z0-9_-]+\Z")
_LINK_FORBIDDEN = frozenset({
    "login", "logout", "prihlasenie", "odhlasenie", "registracia", "registration",
    "account", "ucet", "deposit", "vklad", "withdrawal", "vyber", "bet", "bets", "tiket", "casino", "livecasino",
    "auth", "oauth", "session", "profil", "tikety", "kupon", "kupony", "stavka", "stavky", "kasa", "platba",
    "platby", "prenos", "null", "undefined", "statistiky"})
_LINK_QUERY = {"tab": {"matches", "offer"}, "filter": {"all", "live"}}

_REST_SPORTS = re.compile(r"^/structure/api/v1_0(/live)?/sports$")
_REST_TOURNAMENTS = re.compile(r"^/structure/api/v1_0(/live)?/sport/([^/]+)/tournaments$")
_REST_MATCHES = re.compile(r"^/structure/api/v1_0(/live)?/tournament/([^/]+)/matches$")
_REST_DETAIL = re.compile(r"^/markets/api/v1_0/fixture/([^/]+)/markets$")
_REST_OVERVIEW = "/markets/api/v1_0/fixtures/markets/overview"

# Neprítomné štruktúrne metadáta nie sú výpadok; iba ``.../matches`` označuje turnaj ako not_found.
_REST_OPTIONAL_404 = re.compile(
    r"^/structure/api/v1_0(/live)?/(sport/[^/]+/(races|tournaments)|(tournament|category)/[^/]+)$")

# Známe metadáta a nezápasové ponuky mimo rozsahu hubu: iba ``rest_ignored`` bez hlásenia.
_REST_IGNORED = (
    re.compile(r"^/structure/api/v1_0(/live)?/fixtures$"),
    re.compile(r"^/structure/api/v1_0(/live)?/fixtures/count$"),
    re.compile(r"^/structure/api/v1_0(/live)?/tournaments$"),
    re.compile(r"^/structure/api/v1_0(/live)?/(sport|tournament|category|fixture)/([^/]+)$"),
    re.compile(r"^/structure/api/v1_0(/live)?/(sport|tournament)/([^/]+)/races$"),
    re.compile(r"^/structure/api/v1_0(/live)?/sport/([^/]+)/categories$"),
    re.compile(r"^/structure/api/v1_0(/live)?/widget(/.*)?$"),
    re.compile(r"^/structure/api/v1_0/codebook/timeFilters$"),
    re.compile(r"^/structure/api/v1_0/tournament/[^/]+/outrights$"),
)

# Segment ID v offer ceste (``ufo:sprt:0w``, holé číslo alebo zoznam takých ID) pre dedup vzoru.
_ID_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?::[A-Za-z0-9_-]+)*\Z")


def _id_atom(value: str) -> bool:
    """Jedno ID: menný priestor s dvojbodkou alebo holé číslo (nikdy bežné slovo cesty)."""
    return bool(value) and _ID_SEGMENT.fullmatch(value) is not None \
        and (":" in value or value.isdigit())


def _path_template(path: str) -> str:
    """Cesta s ID nahradenými ``{id}``: hlásenie raz za vzor, nie za každé konkrétne ID."""
    template = []
    for segment in path.split("/"):
        if segment and all(_id_atom(piece) for piece in segment.split(",")):
            template.append("{id}")
        else:
            template.append(segment)
    return "/".join(template)


def _is_ignored_structure(relative: str) -> bool:
    """Známa metadatová cesta, ktorú hub zámerne neparsuje a nehlási."""
    return any(pattern.match(relative) for pattern in _REST_IGNORED)


def _time(value: Any) -> float | None:
    """UNIX čas z JSON hodnoty; nečíselné/nekončené hodnoty -> None (nič sa nevymýšľa)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _plain(value: Any, limit: int = MAX_TEXT) -> str:
    """Bezpečný krátky text do chýb (nikdy nie celé telá odpovedí)."""
    text = value if isinstance(value, str) else str(value)
    return text[:limit]


def _nonempty(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _relative_api_path(value: str) -> str:
    """Cesta API bez originu a bez náhodného ``/offer`` prefixu."""
    path = value
    if "://" in path:
        path = urlsplit(path).path
    path = path.split("?", 1)[0]
    if path.startswith("/offer/"):
        path = path[len("/offer"):]
    if not path.startswith("/"):
        path = "/" + path
    return path


def _is_offer_topic(destination: str) -> bool:
    """Verejný offer topic (allowlist) – nikdy osobné/účtové topiky."""
    return (isinstance(destination, str) and destination.startswith("/topic/offer/")
            and len(destination) > len("/topic/offer/"))


def _market_fixture(destination: str) -> str | None:
    if isinstance(destination, str) and destination.startswith(PREFIX_MARKET):
        return destination[len(PREFIX_MARKET):] or None
    return None


def _socket_id(message: dict) -> str | None:
    value = message.get("socket")
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and value >= 0:
        return str(value)
    return None


def _json_frames(data: Any) -> list[str] | None:
    """JSON pole STOMP rámcov (tvar odchádzajúcich správ z prehliadača); inak None."""
    text = data
    if isinstance(text, str) and text[:1] in ("a", "m"):
        text = text[1:]
    if not isinstance(text, str) or not text.startswith("["):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def _live_fixture(sync: LiveSync, fid: str) -> dict | None:
    """Stav jedného zápasu v LiveSync (použiteľnosť + nejednoznačné trhy).

    LiveSync nemá verejný per-zápas getter, preto je väzba na jeho interné polia držaná iba tu;
    pri zmene LiveSyncu sa upravuje tento jediný bod.
    """
    with sync._lock:
        fx = sync._fx.get(fid)
        if fx is None:
            return None
        reasons = sync._reasons(fx, sync.clock())
        return {"usable": not reasons, "reasons": list(reasons), "ambiguous": sorted(fx.ambiguous),
                "confirmed_at": sync._last_frame_at or None, "synced_at": fx.synced_at or None,
                "synced": fx.synced_session == sync._session_no}


def _query_fixture_ids(path: Any) -> list[str]:
    if not isinstance(path, str) or "?" not in path:
        return []
    values = parse_qs(path.split("?", 1)[1], keep_blank_values=False).get("fixtureIds") or []
    return [fid for value in values for fid in value.split(",") if fid]


def _public_link(value: Any, origins: Iterable[str]) -> str | None:
    """Pozitívna politika verejných odkazov ponuky (rovnaká ako vo validačnej vrstve).

    Povolený je kanonický web a loopback mock; účty, stávky, session a neznáme query sú zakázané.
    """
    if not isinstance(value, str) or not value or len(value) > 1500:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.fragment or parts.username or parts.password:
        return None
    if "%" in parts.path or "\\" in parts.path:
        return None
    host = (parts.hostname or "").lower()
    canonical = host == "www.ifortuna.sk" and parts.scheme == "https" and parts.port in (None, 443)
    loopback = host in LOOPBACK_HOSTS and parts.scheme in ("http", "https")
    allowed = set(origins)
    if canonical:
        if "https://www.ifortuna.sk" not in allowed:
            return None
    elif loopback:
        if not any(item in allowed for item in ("http://127.0.0.1", "http://localhost")):
            return None
    else:
        return None
    segments = parts.path.strip("/").split("/") if parts.path not in ("", "/") else []
    if segments and (segments[0] != "stavkovanie" or len(segments) > 5):
        return None
    if any(_LINK_CHARSET.fullmatch(segment) is None for segment in segments):
        return None
    if any(segment.lower() in _LINK_FORBIDDEN for segment in segments):
        return None
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if len({key for key, _ in pairs}) != len(pairs):
        return None
    if any(key not in _LINK_QUERY or val not in _LINK_QUERY[key] for key, val in pairs):
        return None
    return value


class _Rate:
    """Počty správ za poslednú minútu (sekundové buckety, pamäť O(1) na sekundu)."""

    def __init__(self, window: float = 60.0):
        self.window = float(window)
        self._buckets: dict[int, int] = {}
        self._total = 0

    def add(self, count: int, at: float) -> None:
        bucket = int(at // 1.0)
        self._buckets[bucket] = self._buckets.get(bucket, 0) + count
        self._total += count
        self._prune(at)

    def _prune(self, at: float) -> None:
        cut = int((at - self.window) // 1.0)
        for key in [key for key in self._buckets if key <= cut]:
            self._total -= self._buckets.pop(key)
        if len(self._buckets) > 600:                      # skoky hodín nesmú neobmedzene rásť
            for key in sorted(self._buckets)[:len(self._buckets) - 120]:
                self._total -= self._buckets.pop(key)

    def total(self, at: float) -> int:
        self._prune(at)
        return max(0, self._total)


class FeedHub:
    """Stav zachytených natívnych dát: katalóg, nemenné capture dvojice, diagnostika.

    Metódy verejného rozhrania podľa zmluvy: ingest, status, errors, catalog, records,
    snapshot_captures, invalidate, close. Zámok RLock chráni celý stav.
    """

    def __init__(self, clock: Callable[[], float] = time.time, stale_after: float = 25.0,
                 max_errors: int = 500, max_fixtures: int = 20000,
                 public_origins: Iterable[str] | None = None):
        self.clock = clock
        self.stale_after = float(stale_after)
        self.max_errors = max(1, int(max_errors))
        self.max_fixtures = max(1, int(max_fixtures))
        self.public_origins = tuple(public_origins) if public_origins else DEFAULT_PUBLIC_ORIGINS
        self._lock = threading.RLock()
        self._sources: dict[str, dict] = {}      # source_key -> zdroj (identita + seq stav)
        self._current: dict[tuple, str] = {}     # (client, run, tab) -> aktuálny source_key
        self._sockets: dict[str, dict] = {}      # socket_key -> fyzický socket
        self._fixtures: dict[str, dict] = {}     # fid -> zápas (raw, trhy, capture)
        self._sports: dict[str, dict] = {}
        self._tournaments: dict[str, dict] = {}
        self._categories: dict[str, dict] = {}
        self._links: dict[str, dict] = {}
        self._unhandled: dict[str, float] = {}   # šablóna nezaradenej cesty -> posledný čas
        self._scheduler: dict = {}
        self._owned_tabs: list = []
        self._errors: list[dict] = []
        self._stats: dict[str, int] = {}
        self._rate = _Rate(60.0)
        self._revision = 0
        self._sequence = 0
        self._invalid_reason: str | None = None
        self._closed = False
        self.last_batch: dict | None = None

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    # ------------------------------------------------------------------ ingest
    def ingest(self, source: dict, messages: list[dict]) -> int:
        """Prijme dávku jedného zdroja; vráti najdlhší SÚVISLÝ potvrdený seq (contiguous)."""
        if self._closed:
            raise RuntimeError("hub je zatvorený")
        if not isinstance(source, dict):
            raise ValueError("source musí byť objekt")
        if not isinstance(messages, list):
            raise ValueError("messages musí byť zoznam")
        with self._lock:
            record = self._source(source)
            gap = False
            for message in messages:
                if not isinstance(message, dict):
                    raise ValueError("správa musí byť objekt")
                seq = message.get("seq")
                if isinstance(seq, bool) or not isinstance(seq, int):
                    raise ValueError("message.seq musí byť celé číslo")
                if seq <= record["contiguous"] or seq in record["pending"]:
                    self._count("messages_duplicate")
                    continue
                if seq > record["contiguous"] + 1:
                    gap = True
                    record["gaps"] += 1
                    self._issue("gap", "seq_gap",
                                f"chýbajúce seq {record['contiguous'] + 1}..{seq - 1}",
                                source_key=record["key"], at=_time(message.get("at")))
                    self._invalidate(record, "gap")
                if record["ended"]:
                    self._count("messages_after_end")
                else:
                    self._apply(record, message)
                    self._count("messages")
                record["pending"].add(seq)
                if seq > record["received"]:
                    record["received"] = seq
                if len(record["pending"]) > 4 * MAX_PENDING:
                    record["pending"] = {value for value in record["pending"]
                                         if value <= record["contiguous"] + MAX_PENDING}
                while record["contiguous"] + 1 in record["pending"]:
                    record["pending"].discard(record["contiguous"] + 1)
                    record["contiguous"] += 1
                record["at"] = self.clock()
            status = "ok"
            reason = None
            if gap:
                status, reason = "gap", "gap"
            elif record["invalidated"]:
                status, reason = "invalidated", record["reason"]
            self.last_batch = {"status": status, "ack": record["contiguous"],
                               "contiguous": record["contiguous"], "received": record["received"],
                               "reason": reason, "ended": record["ended"],
                               "source_key": record["key"], "at": self.clock()}
            return record["contiguous"]

    def _source(self, source: dict) -> dict:
        client = _nonempty(source.get("client_instance"))
        run = _nonempty(source.get("run_id"))
        tab = source.get("tab_id")
        generation = source.get("generation")
        if client is None:
            raise ValueError("source.client_instance musí byť neprázdny reťazec")
        if run is None:
            raise ValueError("source.run_id musí byť neprázdny reťazec")
        if isinstance(tab, bool) or not isinstance(tab, int):
            raise ValueError("source.tab_id musí byť int")
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise ValueError("source.generation musí byť int")
        path = _nonempty(source.get("path"))
        current_key = self._current.get((client, run, tab))
        if current_key is not None:
            record = self._sources[current_key]
            if generation < record["generation"]:
                raise ValueError(f"staršia generácia {generation} < {record['generation']}")
            if generation == record["generation"]:
                if path is not None:
                    record["path"] = path[:1000]
                record["at"] = self.clock()
                return record
            self._invalidate(record, "new_generation", ended=True)   # stará generácia nikdy neožije
        key = f"{client}|{run}|{tab}|{generation}"
        record = {"key": key, "client_instance": client, "run_id": run, "tab_id": tab,
                  "generation": generation, "path": path, "contiguous": 0, "received": 0,
                  "pending": set(), "messages": 0, "gaps": 0, "invalidated": False,
                  "reason": None, "invalid_at": None, "ended": False, "at": self.clock()}
        self._sources[key] = record
        self._current[(client, run, tab)] = key
        if len(self._sources) > MAX_SOURCES:
            for old in sorted(self._sources, key=lambda item: self._sources[item]["at"])[:len(self._sources) - MAX_SOURCES]:
                if old not in self._current.values():
                    del self._sources[old]
        return record

    def _source_sockets(self, record: dict) -> list[dict]:
        return [sock for sock in self._sockets.values()
                if sock["client_instance"] == record["client_instance"]
                and sock["run_id"] == record["run_id"] and sock["tab_id"] == record["tab_id"]
                and sock["generation"] == record["generation"]]

    def _socket(self, record: dict, sid: str) -> dict:
        key = f"{record['key']}|{sid}"
        sock = self._sockets.get(key)
        if sock is None:
            sock = {"key": key, "socket": sid, "source_key": record["key"],
                    "client_instance": record["client_instance"], "run_id": record["run_id"],
                    "tab_id": record["tab_id"], "generation": record["generation"],
                    "state": "open", "connected_at": None, "closed_at": None, "at": None,
                    "last_frame": None, "distrust_at": None,
                    "sync": LiveSync(clock=lambda: self.clock(), stale_after=self.stale_after),
                    "subs": {}, "subs_by_dest": {}, "fixture_subs": {}, "snapshots": {}}
            self._sockets[key] = sock
            if len(self._sockets) > MAX_SOCKETS:
                for old in sorted(self._sockets, key=lambda item: self._sockets[item]["at"] or 0.0
                                  )[:len(self._sockets) - MAX_SOCKETS]:
                    if self._sockets[old]["state"] == "closed":
                        del self._sockets[old]
        return sock

    def _known_socket(self, record: dict, sid: str) -> dict | None:
        """Existujúci socket podľa id (nič sa nevytvára – capture správy nesmú fabrikovať session)."""
        return self._sockets.get(f"{record['key']}|{sid}")

    def _socket_for(self, record: dict, message: dict, kind: str) -> dict | None:
        sid = _socket_id(message)
        if sid is None:
            self._issue("protocol", "invalid_message", f"{kind} bez socket id",
                        source_key=record["key"], at=_time(message.get("at")))
            return None
        return self._socket(record, sid)

    # ------------------------------------------------------------------ zneplatnenie
    def _invalidate(self, record: dict, reason: str, ended: bool = False) -> None:
        now = self.clock()
        record["invalidated"] = True
        record["reason"] = reason
        record["invalid_at"] = now
        if ended:
            record["ended"] = True
        for sock in self._source_sockets(record):
            sock["distrust_at"] = now
            if ended:
                if sock["state"] != "closed":
                    sock["state"] = "closed"
                    sock["closed_at"] = now
                    self._count("sockets_closed")
                sock["sync"].on_session_end(now, reason)
            else:
                self._distrust(sock["sync"])
        self._touch_source_fixtures(record)

    def _distrust(self, sync: LiveSync) -> None:
        """Zneplatní dôveru WS patchov: obnova vyžaduje novú úplnú snímku."""
        with sync._lock:
            for fixture in sync._fx.values():
                fixture.synced_session = None
                fixture.synced_at = 0.0
                fixture.window_until = 0.0
                fixture.in_flight_at = 0.0
                fixture.ambiguous.clear()

    # ------------------------------------------------------------------ smerovanie správ
    def _apply(self, record: dict, message: dict) -> None:
        kind = message.get("type")
        at = _time(message.get("at"))
        if at is None:
            at = self.clock()
        self._rate.add(1, at)
        if kind not in _MESSAGE_TYPES:
            self._count("msg_unknown")
            self._issue("protocol", "unknown_message", f"neznámy typ správy {_plain(kind, 60)}",
                        source_key=record["key"], at=at)
            self._invalidate(record, "unknown_message")
            return
        self._count("msg_" + kind)
        if kind == "attached":
            path = _nonempty(message.get("path"))
            if path is not None:
                record["path"] = path[:1000]
            return
        if kind == "detached":
            self._invalidate(record, "detached", ended=True)
            return
        if kind == "rest":
            self._do_rest(record, message, at)
            return
        if kind == "links":
            self._do_links(record, message, at)
            return
        if kind == "ws_open":
            sock = self._socket_for(record, message, "ws_open")
            if sock is not None:
                sock["at"] = at
            return
        if kind == "ws_connected":
            sock = self._socket_for(record, message, "ws_connected")
            if sock is not None:
                self._start_session(sock, at)
            return
        if kind == "ws_subscribe":
            self._do_subscribe(record, message, at)
            return
        if kind == "ws_unsubscribe":
            self._do_unsubscribe(record, message, at)
            return
        if kind == "ws_frame":
            self._do_frame(record, message, at)
            return
        if kind == "ws_heartbeat":
            sock = self._socket_for(record, message, "ws_heartbeat")
            if sock is not None:
                sock["at"] = at
                sock["last_frame"] = at
                sock["sync"].on_frame(at)
                self._count("heartbeats")
            return
        if kind == "ws_closed":
            sock = self._socket_for(record, message, "ws_closed")
            if sock is not None:
                self._drop_socket(sock, "ws_closed", at)
            return
        if kind == "ws_error":
            sock = self._socket_for(record, message, "ws_error")
            if sock is not None:
                code = _nonempty(message.get("code")) or ""
                status = message.get("status")
                detail = f" {status}" if isinstance(status, int) and not isinstance(status, bool) else ""
                self._issue("ws", "ws_error", f"WebSocket chyba {code}{detail}".strip(),
                            source_key=sock["key"], at=at)
                self._count("ws_errors")
                self._drop_socket(sock, "ws_error", at)
            return
        if kind == "rest_error":
            status = message.get("status")
            path = _nonempty(message.get("url_path"))
            relative = _relative_api_path(path) if path is not None else None
            self._rest_failed(record, relative, status, _nonempty(message.get("code")), at)
            return
        if kind == "capture_error":
            # Kontrakt: capture_error zneplatní PRÍSLUŠNÚ kontinuitu (so socketom len ten socket).
            code = _nonempty(message.get("code")) or "capture"
            sid = _socket_id(message)
            if sid is None:
                self._issue("capture", "capture_error",
                            f"zber hlási chybu ({_plain(code, 60)})",
                            source_key=record["key"], at=at)
                self._count(kind)
                self._invalidate(record, "capture_error")
                return
            sock = self._known_socket(record, sid)
            if sock is None:
                self._count(kind)
                self._issue("capture", "capture_error",
                            f"zber hlási chybu pre neznámy socket ({_plain(code, 60)})",
                            source_key=record["key"], at=at)
                return
            self._issue("capture", "capture_error",
                        f"zber hlási chybu ({_plain(code, 60)})",
                        source_key=sock["key"], at=at)
            self._count(kind)
            self._drop_socket(sock, "capture_error", at)
            return
        if kind in ("capture_gap", "overflow"):
            count = message.get("count")
            suffix = f" ({count} správ)" if isinstance(count, int) and not isinstance(count, bool) else ""
            self._issue("capture", kind, kind + suffix, source_key=record["key"], at=at)
            self._count(kind)
            self._invalidate(record, kind)
            return
        if kind == "scheduler":
            stats = message.get("stats")
            if isinstance(stats, dict):
                self._scheduler = dict(stats)
            tabs = message.get("owned_tabs")
            if isinstance(tabs, list):
                self._owned_tabs = [item for item in tabs if isinstance(item, dict)][:64]
            self._count("scheduler")
            return

    # ------------------------------------------------------------------ životný cyklus socketu
    def _start_session(self, sock: dict, at: float) -> None:
        first = sock["connected_at"] is None
        if not first:
            sock["subs"] = {}
            sock["subs_by_dest"] = {}
            sock["fixture_subs"] = {}
            sock["snapshots"] = {}
        sock["state"] = "connected"
        sock["connected_at"] = at
        sock["closed_at"] = None
        sock["at"] = at
        sock["last_frame"] = max(sock["last_frame"] or 0.0, at)
        sock["sync"].on_session_start(sock["socket"], at)
        self._count("sessions")
        for fid, subscribed_at in list(sock["fixture_subs"].items()):
            self._sync_register(sock, fid, subscribed_at)

    def _drop_socket(self, sock: dict, reason: str, at: float) -> None:
        sock["state"] = "closed"
        sock["closed_at"] = at
        sock["at"] = at
        sock["distrust_at"] = at
        sock["sync"].on_session_end(at, reason)
        self._touch_socket_fixtures(sock)          # STALE prechody musia vidieť aj delta adaptéru
        self._count("sockets_closed")

    def _touch_socket_fixtures(self, sock: dict) -> None:
        """Zdvihne revíziu zápasom, ktorých čerstvosť závisí od tohto socketu."""
        for fid in list(sock["fixture_subs"]):
            fixture = self._fixtures.get(fid)
            if fixture is not None:
                self._touch(fixture)

    def _touch_source_fixtures(self, record: dict) -> None:
        """Zdvihne revíziu zápasom všetkých socketov zdroja (generácia/zrušenie/odchod)."""
        seen: set[str] = set()
        for sock in self._source_sockets(record):
            for fid in sock["fixture_subs"]:
                if fid in seen:
                    continue
                seen.add(fid)
                fixture = self._fixtures.get(fid)
                if fixture is not None:
                    self._touch(fixture)

    # ------------------------------------------------------------------ odbery
    def _do_subscribe(self, record: dict, message: dict, at: float) -> None:
        sock = self._socket_for(record, message, "ws_subscribe")
        if sock is None:
            return
        sub_id = _nonempty(message.get("subscription_id"))
        destination = _nonempty(message.get("destination"))
        if sub_id is None or destination is None:
            self._issue("protocol", "invalid_message", "ws_subscribe bez id/destination",
                        source_key=sock["key"], at=at)
            return
        self._apply_subscribe(sock, sub_id, destination, at)

    def _do_unsubscribe(self, record: dict, message: dict, at: float) -> None:
        sock = self._socket_for(record, message, "ws_unsubscribe")
        if sock is None:
            return
        self._apply_unsubscribe(sock, message.get("subscription_id"), message.get("destination"), at)

    def _sync_register(self, sock: dict, fid: str, at: float) -> None:
        """Zaregistruje zápas do LiveSync socketu a prehrá už pozorovaný odber."""
        if sock["state"] != "connected":
            return
        sync = sock["sync"]
        if not self._sync_knows(sync, fid):
            fixture = self._fixtures.get(fid)
            model = fixture.get("model") if fixture is not None else None
            if model is None or model.kind == "PREMATCH":
                return
            sync.apply_fixtures([model], at, complete=False)
        subscribed_at = sock["fixture_subs"].get(fid)
        if subscribed_at is not None:
            sync.on_subscribed(fid, subscribed_at)

    @staticmethod
    def _sync_knows(sync: LiveSync, fid: str) -> bool:
        with sync._lock:
            return fid in sync._fx

    @staticmethod
    def _sync_applied(sync: LiveSync, fid: str) -> bool:
        with sync._lock:
            fixture = sync._fx.get(fid)
            return fixture is not None and fixture.synced_session == sync._session_no

    def _sync_unsubscribe(self, sock: dict, fid: str) -> None:
        """UNSUBSCRIBE iba s id: zneplatní práve túto detailovú základňu (nie celý socket)."""
        with sock["sync"]._lock:
            fixture = sock["sync"]._fx.get(fid)
            if fixture is None:
                return
            fixture.subscribed = False
            fixture.subscribed_at = 0.0
            fixture.synced_session = None
            fixture.synced_at = 0.0
            fixture.window_until = 0.0
            fixture.in_flight_at = 0.0

    # ------------------------------------------------------------------ WS rámce
    def _do_frame(self, record: dict, message: dict, at: float) -> None:
        sock = self._socket_for(record, message, "ws_frame")
        if sock is None:
            return
        direction = message.get("direction") or "received"
        data = message.get("data")
        sock["at"] = at
        if direction == "sent":
            self._sent_data(sock, data, at)
            return
        if direction != "received":
            self._issue("protocol", "ws_protocol", f"neznámy smer rámca {_plain(direction, 40)}",
                        source_key=sock["key"], at=at)
            self._drop_socket(sock, "ws_protocol", at)
            return
        sock["last_frame"] = at
        sock["sync"].on_frame(at)
        self._count("frames")
        decoded = stomp.decode_sockjs(data) if isinstance(data, str) else ("?", None)
        kind, payload = decoded
        if kind in ("o", "h"):
            return
        if kind == "?":
            frames = _json_frames(data)
            if frames is None:
                self._issue("protocol", "ws_protocol", "nerozpoznaný SockJS/STOMP rám",
                            source_key=sock["key"], at=at)
                self._drop_socket(sock, "ws_protocol", at)
                return
        elif kind == "c":
            self._drop_socket(sock, "ws_closed", at)
            return
        else:
            frames = list(payload)
        for item in frames:
            try:
                parsed = stomp.parse_stomp(item)
            except ValueError as exc:
                self._issue("protocol", "ws_protocol", f"poškodený STOMP rám ({_plain(exc, 120)})",
                            source_key=sock["key"], at=at)
                self._drop_socket(sock, "ws_protocol", at)
                return
            for frame in parsed:
                self._frame(sock, frame, at)

    def _sent_data(self, sock: dict, data: Any, at: float) -> None:
        """Odchádzajúce riadiace rámce (SUBSCRIBE/UNSUBSCRIBE); CONNECT sa nikdy neukladá.

        JSON pole rámcov (tvar prehliadača) sa spracuje ako pole; obyčajný text bez obálky sa
        parsuje priamo. Nečitateľný JSON ('[' na začiatku) sa vykáže, nie ticho pretypuje.
        """
        texts = _json_frames(data)
        if texts is None:
            payload = data[1:] if isinstance(data, str) and data[:1] in ("a", "m") else data
            if not isinstance(payload, str) or payload.startswith("["):
                self._count("bad_sent_frame")
                return
            texts = [payload]
        for item in texts:
            try:
                frames = stomp.parse_stomp(item)
            except ValueError:
                self._count("bad_sent_frame")
                continue
            for frame in frames:
                command = frame.command
                if command == "SUBSCRIBE":
                    self._apply_subscribe(sock, frame.headers.get("id"),
                                          frame.headers.get("destination"), at)
                elif command == "UNSUBSCRIBE":
                    self._apply_unsubscribe(sock, frame.headers.get("id"),
                                            frame.headers.get("destination"), at)
                elif command in ("CONNECT", "STOMP", "DISCONNECT"):
                    self._count("control_frames")
                else:
                    self._count("other_sent_frames")

    def _apply_subscribe(self, sock: dict, sub_id: Any, destination: Any, at: float) -> bool:
        if not isinstance(sub_id, str) or not sub_id or not isinstance(destination, str) or not destination:
            return False
        if not _is_offer_topic(destination):
            self._count("topic_unknown")
            self._issue("protocol", "unknown_topic", f"neverejný topic {_plain(destination, 80)}",
                        source_key=sock["key"], at=at)
            return False
        fid = _market_fixture(destination)
        sock["at"] = at
        sock["subs"][sub_id] = {"destination": destination, "fid": fid, "at": at}
        sock["subs_by_dest"][destination] = sub_id
        if fid is not None:
            sock["fixture_subs"][fid] = at
            self._sync_register(sock, fid, at)
        self._count("subscriptions")
        return True

    def _apply_unsubscribe(self, sock: dict, sub_id: Any, destination: Any, at: float) -> bool:
        entry = sock["subs"].pop(sub_id, None) if isinstance(sub_id, str) and sub_id else None
        if entry is None and isinstance(destination, str) and destination:
            other = sock["subs_by_dest"].get(destination)
            if other is not None and other in sock["subs"]:
                entry = sock["subs"].pop(other)
        sock["at"] = at
        if entry is None:
            self._count("unsubscribe_unknown")
            self._issue("protocol", "unsubscribe_unknown",
                        "UNSUBSCRIBE bez známeho id/destination – ďalšie snímky musia byť čerstvé",
                        source_key=sock["key"], at=at)
            sock["distrust_at"] = at
            self._touch_socket_fixtures(sock)
            return False
        taken = entry["destination"]
        if sock["subs_by_dest"].get(taken) in (sub_id, None):
            sock["subs_by_dest"].pop(taken, None)
        fid = entry["fid"]
        if fid is not None and not any(item["fid"] == fid for item in sock["subs"].values()):
            sock["fixture_subs"].pop(fid, None)
            sock["snapshots"].pop(fid, None)      # zrušená základňa: nový odber musí prijať čerstvú snímku
            self._sync_unsubscribe(sock, fid)
            fixture = self._fixtures.get(fid)
            if fixture is not None:
                self._touch(fixture)
        self._count("unsubscriptions")
        return True

    def _frame(self, sock: dict, frame: stomp.StompFrame, at: float) -> None:
        command = frame.command
        if command == "CONNECTED":
            if sock["state"] != "connected" or sock["connected_at"] is None:
                self._start_session(sock, at)
            return
        if command == "MESSAGE":
            self._message(sock, frame, at)
            return
        if command == "ERROR":
            self._count("stomp_errors")
            self._issue("ws", "stomp_error",
                        f"STOMP ERROR {_plain(frame.headers.get('message') or '', 120)}".strip(),
                        source_key=sock["key"], at=at)
            return
        if command == "RECEIPT":
            self._count("receipts")
            return
        self._issue("protocol", "ws_protocol", f"neznámy STOMP príkaz {_plain(command, 40)}",
                    source_key=sock["key"], at=at)
        self._drop_socket(sock, "ws_protocol", at)

    def _message(self, sock: dict, frame: stomp.StompFrame, at: float) -> None:
        destination = frame.headers.get("destination")
        if not destination:
            self._count("message_without_destination")
            return
        body: Any = None
        if frame.body.strip():
            try:
                body = json.loads(frame.body)
            except ValueError:
                self._issue("ws", "bad_json", f"neplatné JSON telo na {_plain(destination, 60)}",
                            source_key=sock["key"], at=at)
                return
        if destination == TOPIC_FIXTURES:
            self._ws_fixture(sock, body, at)
        elif destination == TOPIC_TOURNAMENTS:
            self._ws_tournament(sock, body, at)
        elif destination.startswith(PREFIX_MARKET):
            self._ws_market(sock, destination[len(PREFIX_MARKET):], body, at)
        if not _is_offer_topic(destination):
            self._count("topic_unknown")
            self._issue("protocol", "unknown_topic", f"neverejný topic {_plain(destination, 80)}",
                        source_key=sock["key"], at=at)
            return
        sock["sync"].on_message(destination, body, at)

    def _ws_tournament(self, sock: dict, body: Any, at: float) -> None:
        if not isinstance(body, dict):
            self._count("ws_tournament_invalid")
            return
        tid = _nonempty(body.get("id"))
        data = body.get("data")
        if tid is None or not isinstance(data, dict):
            self._count("ws_tournament_invalid")
            return
        name = _nonempty(data.get("name"))
        if name is None:
            return
        record = self._tournaments.get(tid)
        if record is None:
            record = {"id": tid, "sport_id": _nonempty(data.get("sportId")), "category_id": None,
                      "name": name, "raw": {}, "declared_fixtures": None, "seo": None,
                      "matches_captured": False, "not_found": False, "live": False, "at": at}
            self._tournaments[tid] = record
        record["name"] = name
        record["at"] = at
        self._count("ws_tournaments")

    def _league(self, fixture: dict) -> str | None:
        model = fixture.get("model")
        tid = model.tournament_id if model is not None else None
        raw = fixture.get("raw")
        if tid is None and isinstance(raw, dict):
            tid = _nonempty(raw.get("tournamentId"))
        record = self._tournaments.get(tid) if tid else None
        if record is not None:
            return _nonempty(record.get("name"))
        return None

    # ------------------------------------------------------------------ zápasy a trhy
    def _ws_fixture(self, sock: dict, body: Any, at: float) -> None:
        if not isinstance(body, dict):
            self._count("ws_fixture_invalid")
            return
        fid = _nonempty(body.get("id"))
        operation = body.get("operation")
        if fid is None:
            self._count("ws_fixture_invalid")
            return
        fixture = self._fixtures.get(fid)
        if operation == "DELETE":
            if fixture is None:
                self._count("ws_fixture_unknown")
                return
            fixture["deleted"] = True
            fixture["ws_at"] = at
            fixture["source_key"] = sock["source_key"]
            for mid, entry in fixture["markets"].items():
                fixture["tombstones"][mid] = entry["at"]
            fixture["markets"] = {}
            self._touch(fixture)
            return
        if operation not in ("UPDATE", "CREATE"):
            self._count("ws_fixture_operation")
            return
        data = body.get("data")
        if not isinstance(data, dict) or data.get("id") not in (None, fid):
            self._count("ws_fixture_invalid")
            return
        if fixture is None:
            fixture = self._new_fixture(fid)
            if fixture is None:
                return
        model = parse_fixture(data, WS, at)
        if model is None:
            self._count("ws_fixture_invalid")
            return
        self._identity(fixture, data, model, at, sock["source_key"], origin="ws")
        fixture["ws_at"] = at
        if fixture["deleted"]:
            fixture["deleted"] = False
            self._count("ws_fixture_revived")
        self._touch(fixture)
        for other in self._sockets.values():
            subscribed_at = other["fixture_subs"].get(fid)
            if subscribed_at is not None:
                self._sync_register(other, fid, subscribed_at)

    def _ws_market(self, sock: dict, fid: str, body: Any, at: float) -> None:
        if not isinstance(body, dict):
            self._count("ws_market_invalid")
            return
        operation = body.get("operation")
        fixture = self._fixtures.get(fid)
        if operation == "DELETE":
            mid = body.get("id")
            if not isinstance(mid, str) or not mid:
                data = body.get("data")
                mid = data.get("id") if isinstance(data, dict) else None
            if not isinstance(mid, str) or not mid:
                self._count("ws_market_invalid")
                return
            if fixture is not None:
                entry = fixture["markets"].get(mid)
                if entry is not None and entry["at"] > at:
                    fixture["race"][mid] = at      # staršie pozorovanie nesmie zmazať novší stav
                else:
                    fixture["markets"].pop(mid, None)
                    fixture["tombstones"][mid] = at
                fixture["ws_at"] = at
                fixture["source_key"] = sock["source_key"]
                self._touch(fixture)
            return
        if operation not in ("UPDATE", "CREATE"):
            self._count("ws_market_operation")
            return
        data = body.get("data")
        if not isinstance(data, dict) or data.get("id") not in (None, body.get("id")):
            self._count("ws_market_invalid")
            return
        dfid = data.get("fixtureId")
        if isinstance(dfid, str) and dfid != fid:
            self._issue("ws", "market_fixture_mismatch",
                        f"trh patrí inému zápasu ({_plain(dfid, 60)} != {_plain(fid, 60)})",
                        fixture_id=fid, source_key=sock["key"], at=at)
            return
        mid = _nonempty(data.get("id")) or _nonempty(body.get("id"))
        if mid is None:
            self._count("ws_market_invalid")
            return
        if fixture is None:
            fixture = self._new_fixture(fid)
            if fixture is None:
                return
        issues = Issues()
        market = parse_market(data, WS, "ws-market", at, issues, fixture_id=fid)
        fixture["issues"].merge(issues)
        entry = fixture["markets"].get(mid)
        if entry is not None and entry["at"] > at:
            if entry["raw"] != data:
                fixture["race"][mid] = at
        else:
            fixture["markets"][mid] = {"id": mid, "raw": data, "at": at, "source": "ws",
                                        "socket": sock["key"], "parsed": market}
            fixture["tombstones"].pop(mid, None)
        fixture["ws_at"] = at
        fixture["source_key"] = sock["source_key"]
        if fixture["deleted"]:
            fixture["deleted"] = False
        self._touch(fixture)

    def _new_fixture(self, fid: str) -> dict | None:
        if len(self._fixtures) >= self.max_fixtures:
            self._count("fixture_limit")
            if self._stats["fixture_limit"] % 100 == 1:
                self._issue("limit", "limit",
                            f"strop {self.max_fixtures} zápasov – nové sa neprijímajú")
            return None
        fixture = {"id": fid, "raw": None, "raw_at": None, "model": None,
                   "identity_origin": None, "markets": {}, "tombstones": {}, "race": {},
                   "issues": Issues(), "detail": None, "overview": None, "detail_at": None,
                   "detail_failed_at": None,
                   "overview_at": None, "ws_at": None, "deleted": False, "detail_order": None,
                   "from_structure": False, "source_key": None, "revision": 0, "live_state": None}
        self._fixtures[fid] = fixture
        self._touch(fixture)
        return fixture

    def _identity(self, fixture: dict, raw: dict, model, at: float, source_key: str,
                  origin: str) -> None:
        fixture["raw"] = raw
        fixture["raw_at"] = at
        fixture["model"] = model
        fixture["identity_origin"] = origin
        fixture["source_key"] = source_key
        if origin == "structure":
            fixture["from_structure"] = True
        self._touch(fixture)

    def _touch(self, fixture: dict) -> None:
        self._revision += 1
        fixture["revision"] = self._revision

    def _count(self, key: str, value: int = 1) -> None:
        self._stats[key] = self._stats.get(key, 0) + value

    def _issue(self, kind: str, code: str, message: str, *, fixture_id: str | None = None,
               market_id: str | None = None, outcome_id: str | None = None,
               source_key: str | None = None, at: float | None = None) -> None:
        entry: dict = {"at": self.clock() if at is None else float(at), "kind": kind,
                       "code": code, "message": _plain(message)}
        if fixture_id is not None:
            entry["fixture_id"] = fixture_id
        if market_id is not None:
            entry["market_id"] = market_id
        if outcome_id is not None:
            entry["outcome_id"] = outcome_id
        if source_key is not None:
            entry["source_key"] = source_key
        self._errors.append(entry)
        if len(self._errors) > self.max_errors:
            del self._errors[:len(self._errors) - self.max_errors]
        self._count("errors")

    def _record_unhandled(self, path: str, at: float) -> None:
        """Neznáma offer cesta: hlásenie raz za VZOR (ID -> ``{id}``), nie za každé konkrétne ID."""
        template = _path_template(path)
        self._count("rest_other")
        if template not in self._unhandled:
            if len(self._unhandled) >= MAX_UNHANDLED:
                oldest = min(self._unhandled, key=lambda item: self._unhandled[item])
                del self._unhandled[oldest]
            self._issue("capture", "rest_unhandled",
                        f"nezachytená offer cesta {_plain(template)}", at=at)
        self._unhandled[template] = at

    def _rest_failed(self, record: dict, relative: str | None, status: Any,
                     code: str | None, at: float) -> None:
        """Spoločná klasifikácia neúspešnej REST odpovede (``rest`` aj ``rest_error``).

        Presne očakávané štruktúrne 404 sú katalógová neprítomnosť: iba ``rest_404``
        bez hlásenia; len ``.../matches`` navyše nastaví ``not_found`` známeho turnaja.
        Všetko ostatné ostáva viditeľná chyba so sanitizovaným kódom rozšírenia – napr.
        ``REST 200 body_invalid …`` nesmie vyzerať ako výpadok siete.
        """
        detail = _REST_DETAIL.match(relative or "")
        if detail is not None and detail.group(1) in self._fixtures:
            self._fixtures[detail.group(1)]["detail_failed_at"] = at
        if status == 404 and isinstance(relative, str):
            if _REST_OPTIONAL_404.match(relative) is not None:
                self._count("rest_404")
                return
            matches = _REST_MATCHES.match(relative)
            if matches is not None:
                tournament = self._tournaments.get(matches.group(2))
                if tournament is not None:
                    tournament["not_found"] = True
                self._count("rest_404")
                return
        parts = ["REST", "?" if status is None else _plain(status, 20),
                 _plain(code, 60) if code else "", _plain(relative) if relative else ""]
        self._count("rest_error")
        self._issue("rest", "rest_http", " ".join(part for part in parts if part),
                    source_key=record["key"], at=at)

    # ------------------------------------------------------------------ REST
    def _do_rest(self, record: dict, message: dict, at: float) -> None:
        path = _nonempty(message.get("url_path"))
        if path is None:
            self._count("rest_invalid")
            self._issue("capture", "capture_error", "rest bez url_path", source_key=record["key"], at=at)
            return
        relative = _relative_api_path(path)
        status = message.get("status")
        started = _time(message.get("request_started_at"))
        finished = _time(message.get("request_finished_at"))
        t_resp = finished if finished is not None else at
        if status is not None and status != 200:
            self._rest_failed(record, relative, status, None, t_resp)
            return
        body = message.get("body")
        if body is None:
            return
        self._count("rest_ok")
        match = _REST_SPORTS.match(relative)
        if match:
            self._catalog_sports(body, t_resp, live=bool(match.group(1)))
            return
        match = _REST_TOURNAMENTS.match(relative)
        if match:
            self._catalog_tournaments(body, t_resp, match.group(2), live=bool(match.group(1)))
            return
        match = _REST_MATCHES.match(relative)
        if match:
            self._catalog_matches(record, body, t_resp, match.group(2), live=bool(match.group(1)))
            return
        match = _REST_DETAIL.match(relative)
        if match:
            self._capture_detail(record, message, match.group(1), body, started, t_resp)
            return
        if relative == _REST_OVERVIEW:
            self._capture_overview(record, message, body, started, t_resp)
            return
        if _is_ignored_structure(relative):
            self._count("rest_ignored")
            return
        self._record_unhandled(relative, t_resp)

    def _catalog_sports(self, body: Any, at: float, live: bool) -> None:
        items = body if isinstance(body, list) else (
            body.get("sports") if isinstance(body, dict) else None)
        if not isinstance(items, list):
            self._count("catalog_invalid")
            self._issue("capture", "capture_error", "katalóg športov nie je zoznam", at=at)
            return
        for item in items:
            model = parse_sport(item)
            if model is None:
                self._count("invalid_sports")
                continue
            record = self._sports.get(model.id)
            if record is None:
                record = {"id": model.id, "raw": None, "at": at, "prematch": False, "live": False,
                          "fixtures_count_prematch": None, "fixtures_count_live": None}
                self._sports[model.id] = record
            if isinstance(item, dict):
                record["raw"] = item
            record["at"] = at
            record["prematch" if not live else "live"] = True
            if model.fixtures_count is not None:
                record["fixtures_count_live" if live else "fixtures_count_prematch"] = model.fixtures_count
        self._count("catalog_sports")

    def _catalog_tournaments(self, body: Any, at: float, sid: str, live: bool) -> None:
        if not isinstance(body, dict):
            self._count("catalog_invalid")
            self._issue("capture", "capture_error",
                        f"turnaje športu {_plain(sid, 60)} nie sú objekt", at=at)
            return
        sport_item = body.get("sport")
        if isinstance(sport_item, dict):
            model = parse_sport(sport_item)
            if model is not None:
                record = self._sports.get(model.id)
                if record is None:
                    record = {"id": model.id, "raw": sport_item, "at": at, "prematch": False,
                              "live": False, "fixtures_count_prematch": None,
                              "fixtures_count_live": None}
                    self._sports[model.id] = record
                record["at"] = at
                record["prematch" if not live else "live"] = True
        for category in body.get("categories") or []:
            if isinstance(category, dict):
                cid = _nonempty(category.get("id"))
                if cid is not None:
                    self._categories[cid] = {"id": cid, "name": _nonempty(category.get("name")),
                                              "sport_id": _nonempty(category.get("sportId")) or sid,
                                              "raw": category, "at": at}
        for item in body.get("tournaments") or []:
            model = parse_tournament(item)
            if model is None:
                self._count("invalid_tournaments")
                continue
            self._tournament_item(item, model, sid, at, live)
        self._count("catalog_tournaments")

    def _tournament_item(self, item: Any, model, sid: str | None, at: float, live: bool) -> None:
        record = self._tournaments.get(model.id)
        if record is None:
            record = {"id": model.id, "sport_id": None, "category_id": None, "name": None,
                      "raw": None, "declared_fixtures": None, "seo": None,
                      "matches_captured": False, "not_found": False, "live": False, "at": at}
            self._tournaments[model.id] = record
        if isinstance(item, dict):
            record["raw"] = item
            record["seo"] = _nonempty(item.get("seoName")) or record["seo"]
        record["name"] = model.name or record["name"]
        record["sport_id"] = model.sport_id or sid or record["sport_id"]
        record["category_id"] = model.category_id or record["category_id"]
        if model.fixtures_count is not None:
            record["declared_fixtures"] = model.fixtures_count
        record["live"] = record["live"] or live
        record["at"] = at

    def _catalog_matches(self, source: dict, body: Any, at: float, tid: str, live: bool) -> None:
        if not isinstance(body, dict):
            self._count("catalog_invalid")
            self._issue("capture", "capture_error",
                        f"zápasy turnaja {_plain(tid, 60)} nie sú objekt", at=at)
            return
        raw_tournament = body.get("tournament")
        if isinstance(raw_tournament, dict):
            model = parse_tournament(raw_tournament)
            if model is not None:
                self._tournament_item(raw_tournament, model, None, at, live)
        fixtures = body.get("fixtures")
        if fixtures is None:
            self._count("catalog_no_fixtures")
            return
        if not isinstance(fixtures, list):
            self._count("catalog_invalid")
            self._issue("capture", "capture_error",
                        f"zápasy turnaja {_plain(tid, 60)} nie sú zoznam", at=at)
            return
        found: list[tuple[dict, str]] = []
        for item in fixtures:
            model = parse_fixture(item, REST, at)
            if model is None:
                self._count("invalid_fixtures")
                continue
            fixture = self._fixtures.get(model.id)
            if fixture is None:
                fixture = self._new_fixture(model.id)
            if fixture is None:
                continue
            self._identity(fixture, item, model, at, source["key"], origin="structure")
            found.append((fixture, model.id))
        tournament = self._tournaments.get(tid)
        if tournament is not None:
            tournament["matches_captured"] = True
            tournament["not_found"] = False
        self._count("catalog_matches")
        for _fixture, fid in found:
            for sock in self._sockets.values():
                subscribed_at = sock["fixture_subs"].get(fid)
                if subscribed_at is not None:
                    self._sync_register(sock, fid, subscribed_at)

    def _capture_detail(self, source: dict, message: dict, fid: str, body: Any,
                        started: float | None, finished: float) -> None:
        if not isinstance(body, list):
            if self._fixtures.get(fid) is not None:
                self._fixtures[fid]["detail_failed_at"] = finished
            self._count("capture_invalid")
            self._issue("capture", "capture_error",
                        f"detail {_plain(fid, 60)}: telo nie je zoznam ({type(body).__name__})",
                        fixture_id=fid, source_key=source["key"], at=finished)
            return
        fixture = self._fixtures.get(fid)
        if fixture is None:
            fixture = self._new_fixture(fid)
        if fixture is None:
            return
        parsed, issues = parse_markets(body, REST, "detail", finished, fid)
        fixture["issues"].merge(issues)
        self._sequence += 1
        token = f"cap-{self._sequence}"
        capture = {"capture_id": token, "fixture_id": fid, "at": finished,
                   "request_started_at": started, "request_finished_at": finished,
                   "request_id": _nonempty(message.get("request_id")),
                   "raw": list(body), "parsed": parsed, "source_key": source["key"],
                   "fixture": copy.deepcopy(fixture["raw"]) if fixture["raw"] is not None else None,
                   "parser_issues": issues.as_dict()}
        order = (finished, started if started is not None else finished)
        if fixture["detail_order"] is None or order > fixture["detail_order"]:
            fixture["detail"] = capture
            fixture["detail_at"] = finished
            fixture["detail_order"] = order
        fixture["source_key"] = source["key"]
        self._apply_set(fixture, body, parsed, started, finished, "detail", token)
        self._parser_problem(fid, issues, "detail", finished)
        self._count("snapshots")
        self._qualify(source, fid, body, started, finished)
        self._touch(fixture)

    def _capture_overview(self, source: dict, message: dict, body: Any,
                          started: float | None, finished: float) -> None:
        if isinstance(body, list):            # tolerantný tvar: zoznam obálok s fixtureId/markets
            pairs: dict[str, Any] = {}
            for item in body:
                if isinstance(item, dict):
                    fid = _nonempty(item.get("fixtureId"))
                    if fid is not None and isinstance(item.get("markets"), list):
                        pairs[fid] = item["markets"]
            body = pairs
        if not isinstance(body, dict):
            self._count("capture_invalid")
            self._issue("capture", "capture_error", "overview: telo nie je objekt",
                        source_key=source["key"], at=finished)
            return
        request_start = started if started is not None else finished
        advertised = message.get("fixture_ids")
        if not isinstance(advertised, list):
            advertised = _query_fixture_ids(message.get("url_path"))
        missing = [fid for fid in advertised if fid not in body]
        if missing:
            self._issue("capture", "capture_incomplete",
                        f"overview bez odpovede pre {len(missing)} zápasov z požiadavky",
                        source_key=source["key"], at=finished)
        for fid, items in body.items():
            if not isinstance(fid, str) or not fid or not isinstance(items, list):
                self._count("overview_invalid")
                continue
            fixture = self._fixtures.get(fid)
            if fixture is None:
                fixture = self._new_fixture(fid)
            if fixture is None:
                continue
            parsed, issues = parse_markets(items, REST, "overview", finished, fid)
            fixture["issues"].merge(issues)
            self._sequence += 1
            token = f"overview-{self._sequence}"
            fixture["overview"] = {"capture_id": token, "fixture_id": fid, "at": finished,
                                   "request_started_at": started, "request_finished_at": finished,
                                   "request_id": _nonempty(message.get("request_id")),
                                   "raw": list(items), "parsed": parsed, "source_key": source["key"],
                                   "fixture": (copy.deepcopy(fixture["raw"])
                                               if fixture["raw"] is not None else None),
                                   "parser_issues": issues.as_dict()}
            fixture["overview_at"] = finished
            fixture["source_key"] = source["key"]
            self._apply_merge(fixture, items, parsed, request_start, finished, "overview", token)
            self._parser_problem(fid, issues, "overview", finished)
            self._touch(fixture)
        self._count("overviews")

    def _parser_problem(self, fid: str, issues: Issues, channel: str, at: float) -> None:
        dropped = issues.invalid_markets + issues.invalid_outcomes + issues.invalid_fixtures
        if dropped <= 0:
            return
        message = (f"parser {channel} {_plain(fid, 60)}: zahodené trhy/výsledky/zápasy="
                   f"{issues.invalid_markets}/{issues.invalid_outcomes}/{issues.invalid_fixtures}")
        if issues.samples:
            message += f"; {_plain(issues.samples[0], 120)}"
        self._issue("PARSE_ERROR", "parser", message, fixture_id=fid, at=at)

    def _apply_set(self, fixture: dict, items: list, parsed: list, started: float | None,
                   finished: float, channel: str, token: str) -> None:
        """Celá nová sada trhov (detail); novšie pozorovania sa neprepisujú."""
        parsed_by_id = {market.id: market for market in parsed}
        incoming: dict[str, Any] = {}
        for index, item in enumerate(items):
            mid = _nonempty(item.get("id")) if isinstance(item, dict) else None
            incoming[mid or f"~{token}:{index}"] = item
        markets: dict[str, dict] = {}
        if started is not None:
            for mid, entry in fixture["markets"].items():
                if entry["at"] > started:
                    markets[mid] = entry
        for mid, item in incoming.items():
            kept = markets.get(mid)
            if kept is not None:
                if kept["raw"] != item:
                    fixture["race"][mid] = finished
                continue
            deleted_at = fixture["tombstones"].get(mid)
            if deleted_at is not None and started is not None and deleted_at >= started:
                continue                          # WS zmazanie je novšie než začiatok REST -> nezmŕtviť
            markets[mid] = {"id": None if mid.startswith("~") else mid, "raw": item,
                            "at": finished, "source": channel, "socket": None,
                            "parsed": parsed_by_id.get(mid)}
        fixture["markets"] = markets
        for mid in list(fixture["tombstones"]):
            if mid in markets:
                fixture["tombstones"].pop(mid, None)

    def _apply_merge(self, fixture: dict, items: list, parsed: list, started: float,
                     finished: float, channel: str, token: str) -> None:
        """Čiastočná sada (overview): pridá/aktualizuje, nikdy nemazne detailné trhy."""
        parsed_by_id = {market.id: market for market in parsed}
        for index, item in enumerate(items):
            mid = _nonempty(item.get("id")) if isinstance(item, dict) else None
            key = mid or f"~{token}:{index}"
            entry = fixture["markets"].get(key)
            if entry is not None and entry["at"] > started:
                if entry["raw"] != item:
                    fixture["race"][key] = finished
                continue
            deleted_at = fixture["tombstones"].get(key)
            if deleted_at is not None and deleted_at >= started:
                continue                          # WS zmazanie je novšie než začiatok REST -> nezmŕtviť
            fixture["markets"][key] = {"id": None if key.startswith("~") else key, "raw": item,
                                       "at": finished, "source": channel, "socket": None,
                                       "parsed": parsed_by_id.get(key)}
            fixture["tombstones"].pop(key, None)

    def _qualify(self, source: dict, fid: str, body: Any, started: float | None,
                 finished: float) -> None:
        """Aplikuje snímku do LiveSync socketu len ak požiadavka začala až po SUBSCRIBE."""
        if started is None or started > finished:
            self._count("snapshots_unqualified")
            return
        for sock in self._source_sockets(source):
            subscribed_at = sock["fixture_subs"].get(fid)
            if subscribed_at is None or subscribed_at > started:
                continue
            if sock["state"] != "connected":
                continue
            distrust = sock["distrust_at"]
            if distrust is not None and started < distrust:
                continue
            sync = sock["sync"]
            if not self._sync_knows(sync, fid):
                continue
            order = (finished, started)
            previous = sock["snapshots"].get(fid)
            if previous is not None and order <= previous:
                self._count("snapshots_ordered_out")
                continue                          # asynchrónne doručená staršia odpoveď nesmie prevalcovať novšiu
            sock["snapshots"][fid] = order
            sync.apply_snapshot(fid, body, started, finished)
            if self._sync_applied(sync, fid):
                self._count("snapshots_qualified")
                source["resynced_at"] = self.clock()
                if source["invalidated"] and not source["ended"]:
                    source["invalidated"] = False
                    source["reason"] = None

    def _do_links(self, source: dict, message: dict, at: float) -> None:
        hrefs = message.get("hrefs")
        if not isinstance(hrefs, list):
            self._count("links_invalid")
            self._issue("capture", "capture_error", "links bez zoznamu hrefov",
                        source_key=source["key"], at=at)
            return
        rejected = 0
        accepted = 0
        for value in hrefs[:2000]:
            url = _public_link(value, self.public_origins)
            if url is None:
                rejected += 1
                continue
            known = self._links.get(url)
            if known is None:
                if len(self._links) >= MAX_LINKS:
                    oldest = min(self._links, key=lambda item: self._links[item]["at"])
                    del self._links[oldest]
                accepted += 1
            self._links[url] = {"url": url, "at": at, "source_key": source["key"]}
        self._count("links", accepted)
        if rejected:
            self._count("links_rejected", rejected)
            self._issue("link", "link_rejected", f"odmietnuté odkazy mimo verejnej ponuky: {rejected}",
                        source_key=source["key"], at=at)

    # ------------------------------------------------------------------ výstup
    def status(self) -> dict:
        with self._lock:
            now = self.clock()
            sockets = list(self._sockets.values())
            connected = [sock for sock in sockets if sock["state"] == "connected"]
            fresh = [sock for sock in connected if sock["last_frame"] is not None
                     and now - sock["last_frame"] <= self.stale_after]
            if fresh:
                status = STATUS_CONNECTED
                reasons: list[str] = []
                confirmed_at = max(sock["last_frame"] for sock in fresh)
            elif connected:
                status = STATUS_STALE
                reasons = ["CONNECTED spojenie je tichšie než stale_after"]
                confirmed_at = None
            elif sockets or self._sources:
                status = STATUS_STALE
                reasons = ["rozšírenie sa prihlásilo, ale nemá živé spojenie"]
                confirmed_at = None
            else:
                status = STATUS_NO_EXTENSION
                reasons = ["žiadne rozšírenie sa neprihlásilo"]
                confirmed_at = None
            stats = dict(self._stats)
            stats["messages_per_minute"] = self._rate.total(now)
            stats["fixtures"] = len(self._fixtures)
            stats["sources"] = len(self._sources)
            stats["sockets"] = len(sockets)
            usable = self._usable(now)
            # Rozlíšenie metrík: ``fixtures`` si drží pôvodný význam (LIVE použiteľné cez
            # pripojený socket); menovateľ aj pokrytie počítajú len neukončené zápasy s modelom.
            total = with_markets = deleted = detail_only = 0
            for fixture in self._fixtures.values():
                if fixture["deleted"]:
                    deleted += 1
                if fixture["model"] is None:
                    detail_only += 1
                elif not fixture["deleted"]:
                    total += 1
                    with_markets += bool(fixture["markets"])
            return {"status": status, "usable": bool(fresh), "reasons": reasons,
                    "confirmed_at": confirmed_at, "now": now, "stale_after": self.stale_after,
                    "revision": self._revision, "protocol": PROTOCOL,
                    "invalidated": self._invalid_reason, "closed": self._closed,
                    "fixtures": len(usable), "fixtures_usable": len(usable),
                    "fixtures_total": total, "fixtures_with_markets": with_markets,
                    "fixtures_deleted": deleted, "fixtures_detail_only": detail_only,
                    "fixture_limit": self._stats.get("fixture_limit", 0),
                    "fixture_limit_reached": bool(self._stats.get("fixture_limit")),
                    "sources": {key: self._source_status(source)
                                for key, source in sorted(self._sources.items())},
                    "sockets": {key: self._socket_status(sock, now)
                                for key, sock in sorted(self._sockets.items())},
                    "stats": stats, "errors": len(self._errors),
                    "scheduler": dict(self._scheduler), "owned_tabs": list(self._owned_tabs)}

    def _usable(self, now: float) -> set[str]:
        out: set[str] = set()
        for sock in self._sockets.values():
            if sock["state"] != "connected":
                continue
            sync = sock["sync"]
            with sync._lock:
                if sync._phase != "active" or sync._stale(now):
                    continue
                for fid, fixture in sync._fx.items():
                    if not sync._reasons(fixture, now):
                        out.add(fid)
        return out

    @staticmethod
    def _source_status(source: dict) -> dict:
        return {"client_instance": source["client_instance"], "run_id": source["run_id"],
                "tab_id": source["tab_id"], "generation": source["generation"],
                "path": source["path"], "contiguous": source["contiguous"],
                "received": source["received"], "messages": source["messages"],
                "gaps": source["gaps"], "invalidated": source["invalidated"],
                "reason": source["reason"], "ended": source["ended"], "at": source["at"]}

    @staticmethod
    def _socket_status(sock: dict, now: float) -> dict:
        return {"source_key": sock["source_key"], "state": sock["state"],
                "connected_at": sock["connected_at"], "closed_at": sock["closed_at"],
                "last_frame": sock["last_frame"], "at": sock["at"],
                "age": (round(now - sock["last_frame"], 3) if sock["last_frame"] else None),
                "subscriptions": len(sock["subs"]), "fixtures": len(sock["fixture_subs"]),
                "distrust_at": sock["distrust_at"]}

    def errors(self) -> list[dict]:
        with self._lock:
            return [dict(error) for error in reversed(self._errors)]

    def catalog(self) -> dict:
        with self._lock:
            sports = []
            for sid in sorted(self._sports):
                record = self._sports[sid]
                raw = dict(record.get("raw") or {})
                sports.append({**raw, "id": sid, "name": raw.get("name"),
                               "type": raw.get("type"), "seo": raw.get("seoName"),
                               "seoName": raw.get("seoName"),
                               "fixtures_count_prematch": record["fixtures_count_prematch"],
                               "fixtures_count_live": record["fixtures_count_live"],
                               "prematch": record["prematch"], "live": record["live"],
                               "at": record["at"]})
            categories = []
            for cid in sorted(self._categories):
                record = self._categories[cid]
                categories.append({**dict(record.get("raw") or {}), "id": cid,
                                   "name": record["name"], "sport_id": record["sport_id"],
                                   "at": record["at"]})
            tournaments = []
            for tid in sorted(self._tournaments):
                record = self._tournaments[tid]
                raw = dict(record.get("raw") or {})
                tournaments.append({**raw, "id": tid, "name": record["name"],
                                    "sport_id": record["sport_id"],
                                    "category_id": record["category_id"],
                                    "seo": record["seo"], "seoName": record["seo"],
                                    "declared_fixtures": record["declared_fixtures"],
                                    "matches_captured": record["matches_captured"],
                                    "not_found": record["not_found"], "live": record["live"],
                                    "at": record["at"]})
            links = [{"url": url, "at": self._links[url]["at"]}
                     for url in sorted(self._links)]
            return {"sports": sports, "categories": categories, "tournaments": tournaments,
                    "links": links, "at": self.clock(),
                    "counts": {"sports": len(sports), "categories": len(categories),
                                "tournaments": len(tournaments), "links": len(links),
                                "fixtures": len(self._fixtures)}}

    def records(self, *, since_revision: int = 0) -> list[dict]:
        if isinstance(since_revision, bool) or not isinstance(since_revision, int):
            raise ValueError("since_revision musí byť celé číslo")
        with self._lock:
            now = self.clock()
            out = [self._record(fixture, now) for fixture in self._fixtures.values()
                   if self._publish_live(fixture, now) or fixture["revision"] > since_revision]
            out.sort(key=lambda item: item["revision"])
            return out

    def _publish_live(self, fixture: dict, now: float) -> bool:
        """Zmena LIVE čerstvosti (usable/reasons/ambiguous) sa musí prejaviť v delta revízii.

        Čas plynie aj bez nových správ (socket stíchne), preto sa stav prepočíta pri každom čítaní;
        bez zdvihnutej revízie by adaptér taký prechod v ``records(since_revision)`` nevidel.
        """
        if self._kind_of(fixture) != "LIVE":
            return False
        vouch = self._vouch(fixture["id"], now)
        state = (bool(vouch and vouch["usable"]), tuple(vouch["reasons"]) if vouch else (),
                 tuple(vouch["ambiguous"]) if vouch else ())
        if fixture.get("live_state") == state:
            return False
        fixture["live_state"] = state
        self._touch(fixture)
        return True

    def snapshot_captures(self) -> list[dict]:
        with self._lock:
            out = []
            for fid in sorted(self._fixtures):
                capture = self._fixtures[fid]["detail"]
                if capture is None:
                    continue
                out.append({"capture_id": capture["capture_id"], "fixture_id": fid,
                            "at": capture["at"], "request_started_at": capture["request_started_at"],
                            "request_finished_at": capture["request_finished_at"],
                            "request_id": capture["request_id"], "raw": capture["raw"],
                            "parsed": capture["parsed"], "source_key": capture["source_key"],
                            "fixture": capture["fixture"],
                            "parser_issues": capture["parser_issues"]})
            return out

    def collector_plan(self) -> dict:
        with self._lock:
            now = self.clock()
            collector_tabs = {item.get("tab_id") for item in self._owned_tabs
                              if item.get("kind") == "collector"}
            live = sorted(fid for fid, fx in self._fixtures.items()
                          if fx["model"] is not None and fx["model"].kind == "LIVE" and not fx["deleted"])
            topics = list(GLOBAL_TOPICS) + [PREFIX_MARKET + fid for fid in live[:PLAN_MAX_TOPICS]]

            def last(fx):
                values = [fx[key] for key in ("detail_at", "detail_failed_at") if fx[key] is not None]
                return max(values) if values else None

            def recent(fx):
                at = last(fx)
                return at is not None and now - at < PLAN_RECENT_SEC

            fetch = []
            selected = set()
            for sock in self._sockets.values():
                source = self._sources.get(sock["source_key"])
                if (sock["tab_id"] not in collector_tabs or sock["state"] != "connected"
                        or source is None or source["ended"]):
                    continue
                for fid in sock["sync"].snapshot_due(now):
                    if fid in self._fixtures and fid not in selected and not recent(self._fixtures[fid]):
                        fetch.append(fid)
                        selected.add(fid)
            candidates = []
            for fid, fx in self._fixtures.items():
                model = fx["model"]
                if (model is None or model.kind == "LIVE" or fx["deleted"] or recent(fx)
                        or fid in selected
                        or (model.start_ms is not None and model.start_ms / 1000 <= now - PLAN_STARTED_GRACE_SEC)):
                    continue
                tier = _tier(PREMATCH_TIERS, model, now)
                # Iba zápas po uplynutí tieru; inak zberač sťahuje dokola všetko a AIMD tempo nemá strop.
                if fx["detail_at"] is not None and now - fx["detail_at"] < tier:
                    continue
                at = last(fx)
                key = ((0, model.start_ms or math.inf, fid) if at is None else
                       (1, -((now - at) / tier), fid))
                candidates.append((key, fid))
            fetch.extend(fid for _, fid in sorted(candidates))
            return {"topics": topics, "fetch": fetch[:PLAN_MAX_FETCH]}

    def _vouch(self, fid: str, now: float) -> dict | None:
        best: dict | None = None
        for sock in self._sockets.values():
            info = _live_fixture(sock["sync"], fid)
            if info is None:
                continue
            info["socket"] = sock["key"]
            if info["usable"]:
                return info
            if best is None or (info["synced_at"] or 0.0) > (best["synced_at"] or 0.0):
                best = info
        return best

    def _record(self, fixture: dict, now: float) -> dict:
        fid = fixture["id"]
        vouch = self._vouch(fid, now)
        markets = [entry["parsed"] for entry in fixture["markets"].values()
                   if entry["parsed"] is not None]
        raw = [entry["raw"] for entry in fixture["markets"].values()]
        detail = fixture["detail"]
        overview = fixture["overview"]
        stale, reason = self._stale_state(fixture, vouch, bool(markets))
        identity = fixture["raw"] if fixture["raw"] is not None else {
            "id": fid, "kind": self._kind_of(fixture)}
        return {"revision": fixture["revision"], "fixture_id": fid, "fixture": identity,
                "league": self._league(fixture), "markets": markets, "raw": raw,
                "raw_source": ("detail" if detail is not None else
                               ("overview" if overview is not None else None)),
                "complete_detail": detail is not None, "stale": stale, "stale_reason": reason,
                "ambiguous": list(vouch["ambiguous"]) if vouch is not None else [],
                "from_structure": fixture["from_structure"],
                "discovery": fixture["identity_origin"] or (
                    "detail" if detail is not None else ("overview" if overview is not None else None)),
                "deleted": fixture["deleted"], "detail_at": fixture["detail_at"],
                "overview_at": fixture["overview_at"], "ws_at": fixture["ws_at"],
                "reference_source": "BROWSER_REST" if detail is not None else None,
                "reference_at": detail["at"] if detail is not None else None,
                "source_key": fixture["source_key"],
                "parser_issues": fixture["issues"].as_dict(),
                "race": sorted(fixture["race"]), "tombstones": sorted(fixture["tombstones"])}

    def _stale_state(self, fixture: dict, vouch: dict | None,
                     has_markets: bool) -> tuple[bool, str | None]:
        if fixture["deleted"]:
            return True, "deleted"
        if vouch is not None:
            if vouch["usable"]:
                return False, None
            return True, ", ".join(vouch["reasons"]) or "unusable"
        if self._kind_of(fixture) == "LIVE":
            return True, "no_session"
        if self._invalid_reason is not None:
            return True, self._invalid_reason
        if has_markets:
            return False, None
        return True, "bez zachytených trhov"

    @staticmethod
    def _kind_of(fixture: dict) -> str | None:
        model = fixture.get("model")
        if model is not None and model.kind:
            return model.kind
        raw = fixture.get("raw")
        if isinstance(raw, dict) and isinstance(raw.get("kind"), str) and raw["kind"]:
            return raw["kind"]
        for entry in fixture["markets"].values():
            parsed = entry["parsed"]
            if parsed is not None and parsed.kind:
                return parsed.kind
        return None

    def invalidate(self, reason: str) -> None:
        with self._lock:
            text = _plain(reason, 120) or "invalidated"
            self._invalid_reason = text
            for source in self._sources.values():
                self._invalidate(source, text, ended=True)
            for fixture in self._fixtures.values():
                self._touch(fixture)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self.invalidate("receiver zatvorený")
                self._closed = True

