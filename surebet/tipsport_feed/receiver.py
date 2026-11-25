"""Lokálny receiver živých Tipsport dát z Chrome rozšírenia (chrome.debugger, iba čítanie).

python -m surebet.tipsport_feed.receiver [--port 8765] [--extension-id ID] [--record capture.jsonl]

Rozšírenie posiela protokol 2 s identitou karty a generácie; hub.FeedReceiver izoluje odbery.
LiveReceiver je jednosmerný interný parser jedného LIVE odberu s vlastnými seq a socketom.
Predzápasové REST snímky spracúva prematch.PrematchFeed, nie LIVE parser ani scanner.

GET /status (JSON), GET /snapshot (normalizované kurzy pre scanner), GET / (prehľad v prehliadači).
GET /odds/v1/sources a /odds/v1/changes = kontrakt zbernej vrstvy pre scanner (`ingestion/wire.py`);
ten istý stav prekladá `surebet/bookmakers/tipsport/hub_source.py`.
Počúva len na 127.0.0.1; /ingest prijme len Origin chrome-extension://, nie webové stránky.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import queue
import re
import secrets
import threading
import time
from collections import Counter, deque
from dataclasses import asdict, replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Callable, Iterator
from urllib.parse import parse_qs, urlsplit

from ..ingestion import locks
from .feed import TipsportFeed
from .models import FeedMessage, SnapshotBundle, SnapshotMessage, TransportEvent, UpdateResult
from .source import follow, parse_socketio_frame

if TYPE_CHECKING:
    from .hub import FeedReceiver

log = logging.getLogger(__name__)

PROTOCOL = 1
DEFAULT_PORT = 8765
CONTACT_TIMEOUT_SEC = 15.0           # rozšírenie posiela heartbeat každých 5 s
DEFAULT_PING_INTERVAL_SEC = 25.0     # Engine.IO handshake v zázname: pingInterval 25000, pingTimeout 20000
DEFAULT_PING_TIMEOUT_SEC = 20.0
MAX_BODY_BYTES = 32 * 1024 * 1024
_EXPERIMENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_EXPERIMENT_PREFIXES = {"prematch": "/prematch/experiments/", "live": "/live/experiments/"}
_EXPERIMENT_SUFFIX = {
    "report": ("html", "text/html; charset=utf-8"),
    "report.html": ("html_file", "text/html; charset=utf-8"),
    "report.md": ("markdown", "text/markdown; charset=utf-8"),
    "report.json": ("json", "application/json; charset=utf-8"),
    "capture.jsonl": ("record", "application/x-ndjson; charset=utf-8"),
}
REST_KINDS = ("entities", "odds", "catalog")
STREAMS = ("LE", "LMEG")
CONNECTED, STALE, DISCONNECTED = "CONNECTED", "STALE", "DISCONNECTED"
_STOP = object()


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _age(now: float, at: float | None) -> float | None:
    return None if at is None else round(now - at, 3)


class ExtensionFeedSource:
    """TipsportFeedSource nad správami z rozšírenia: HTTP vlákno vkladá, follow() číta v poradí prijatia."""

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._latest: dict[str, SnapshotMessage] = {}
        self._lock = threading.Lock()

    def put(self, item: FeedMessage | SnapshotMessage | TransportEvent) -> None:
        if isinstance(item, SnapshotMessage):
            with self._lock:
                self._latest[item.kind] = item
        self._queue.put(item)

    def close(self) -> None:
        self._queue.put(_STOP)

    def wait_idle(self) -> None:
        """Počká, kým follow() spracuje všetko vložené (testy, ukončenie)."""
        self._queue.join()

    def snapshots(self) -> SnapshotBundle:
        with self._lock:
            entities, odds, catalog = (self._latest.get(k) for k in REST_KINDS)
        if entities is None or odds is None:
            raise LookupError("stránka zatiaľ neposlala snapshot entít aj kurzov")
        return SnapshotBundle(entities.body, odds.body, catalog.body if catalog else None,
                              entities.received_at, odds.received_at)

    def messages(self) -> Iterator[FeedMessage | SnapshotMessage | TransportEvent]:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                yield item
            finally:
                self._queue.task_done()


class LiveReceiver:
    """Drží TipsportFeed, stav transportu a štatistiky; rozhoduje CONNECTED / STALE / DISCONNECTED."""

    def __init__(self, clock: Callable[[], float] = time.time, record_path: str | None = None):
        self.clock = clock
        self.receiver_id = secrets.token_hex(8)
        self.feed = TipsportFeed()
        self.source = ExtensionFeedSource()
        self._lock = threading.RLock()          # feed a stav; follow() ho drží počas spracovania položky
        self._accept_lock = threading.Lock()    # poradie dávok a seq
        self._record = open(record_path, "a", encoding="utf-8") if record_path else None
        self._thread: threading.Thread | None = None
        self.client_instance: str | None = None
        self.client_version: str | None = None
        self._last_seq: int | None = None
        self.last_contact_at: float | None = None
        self.attached = False
        self.tab_path: str | None = None
        self.socket_open = False
        self.socket_id: str | None = None
        self.namespaces: set[str] = set()
        self.ping_interval = DEFAULT_PING_INTERVAL_SEC
        self.ping_timeout = DEFAULT_PING_TIMEOUT_SEC
        self.last_frame_at: float | None = None
        self.unconfirmed: set[str] = set()      # streamy bez potvrdenej kontinuity po (opätovnom) pripojení
        self._snapshot_after: dict[str, float] = {}    # snapshot spred straty nepotvrdí novú reláciu
        self.updates_received = 0
        self.update_statuses: Counter = Counter()
        self.snapshots_received = 0
        self.ignored_events: Counter = Counter()
        self.last_snapshot_at: dict[str, float | None] = dict.fromkeys(STREAMS)
        self.last_update_at: float | None = None
        self.last_odds_change_at: float | None = None
        self.errors: deque = deque(maxlen=50)

    # ------------------------------------------------------------------ životný cyklus
    def start(self) -> None:
        self._thread = threading.Thread(target=follow,
                                        args=(self.source, self.feed, self._on_item, self._lock, self._accept_item),
                                        name="tipsport-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.source.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._record is not None:
            self._record.close()

    def wait_idle(self) -> None:
        self.source.wait_idle()

    # ------------------------------------------------------------------ príjem z rozšírenia
    def accept(self, batch: Any) -> dict:
        """Prijme dávku z rozšírenia (HTTP vlákno). Duplicitné seq preskočí, chýbajúce nahlási."""
        if not isinstance(batch, dict) or batch.get("protocol") != PROTOCOL or not isinstance(batch.get("messages"), list):
            raise ValueError("neznámy formát dávky (očakávané protocol 1 a messages[])")
        messages = batch["messages"]
        if not all(isinstance(m, dict) and _is_int(m.get("seq")) and isinstance(m.get("type"), str) for m in messages):
            raise ValueError("každá správa musí mať celočíselné seq a reťazec type")
        client = batch.get("client") if isinstance(batch.get("client"), dict) else {}
        instance = str(client.get("instance") or "")
        with self._accept_lock:
            now = self.clock()
            if instance != self.client_instance:
                if self.client_instance is not None:
                    self.source.put(TransportEvent("client_restart", now, {"instance": instance}))
                self.client_instance, self._last_seq = instance, None
            self.client_version = client.get("version")
            self.last_contact_at = now
            for msg in messages:
                seq = msg["seq"]
                if self._last_seq is not None and seq <= self._last_seq:
                    continue                      # opakované odoslanie po chýbajúcom potvrdení
                if self._last_seq is not None and seq != self._last_seq + 1:
                    self.source.put(TransportEvent("transport_gap", now, {"expected": self._last_seq + 1,
                                                                          "received": seq}))
                self._last_seq = seq
                if self._record is not None:
                    self._record.write(json.dumps({"received_at": now, "message": msg}, ensure_ascii=False) + "\n")
                for item in self._convert(msg, now):
                    self.source.put(item)
            if self._record is not None:
                self._record.flush()
            ack = self._last_seq
        state, _ = self._evaluate(now)
        return {"ok": True, "receiver_id": self.receiver_id, "ack": ack, "status": state,
                "need_snapshot": self.need_snapshot()}

    @staticmethod
    def _convert(msg: dict, now: float) -> list[FeedMessage | SnapshotMessage | TransportEvent]:
        kind, at = msg["type"], msg.get("at")
        at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else now
        if kind == "rest":
            endpoint, status = msg.get("endpoint"), msg.get("status")
            if endpoint in REST_KINDS and status == 200 and "body" in msg:
                return [SnapshotMessage(endpoint, msg["body"], at)]
            return [TransportEvent("rest_error", at, {"endpoint": endpoint, "status": status, "error": msg.get("error")})]
        if kind == "ws_event":
            try:
                message = parse_socketio_frame(str(msg.get("frame", "")), at)
            except ValueError as e:
                return [TransportEvent("frame_error", at, {"socket": msg.get("socket"), "error": str(e)})]
            return [replace(message, socket_id=msg.get("socket"))] if message is not None else []
        return [TransportEvent(kind, at, {k: v for k, v in msg.items() if k not in ("seq", "type", "at")})]

    # ------------------------------------------------------------------ spracovanie (vlákno follow)
    def _accept_item(self, item: Any) -> bool:
        """Pred parserom odfiltruje opustený socket a REST odpoveď zachytenú pred stratou dát."""
        socket = item.socket_id if isinstance(item, FeedMessage) else (
            item.detail.get("socket") if isinstance(item, TransportEvent) else None)
        opening = isinstance(item, TransportEvent) and item.kind == "ws_open"
        if socket is not None and not opening:
            if self.socket_id is not None and socket != self.socket_id:
                self.ignored_events["old_socket"] += 1
                return False
            if self.socket_id is None:
                self.socket_id = socket           # receiver začal počas už otvoreného spojenia
        if isinstance(item, SnapshotMessage):
            stream = {"entities": "LE", "odds": "LMEG"}.get(item.kind)
            after = self._snapshot_after.get(stream)
            if after is not None and (item.received_at is None or item.received_at < after):
                self.ignored_events[f"old_snapshot:{item.kind}"] += 1
                return False
        return True

    def _on_item(self, item: Any, results: list[UpdateResult]) -> None:
        if isinstance(item, TransportEvent):
            self._on_transport(item)
        elif isinstance(item, SnapshotMessage):
            self.snapshots_received += 1
        else:
            self._seen_frame(item.received_at)
            if item.event in STREAMS:
                self.updates_received += 1
                self.last_update_at = item.received_at
                self.update_statuses.update(r.status for r in results)
            else:
                self.ignored_events[item.event] += 1
        for r in results:
            if r.stream in STREAMS and r.status in ("snapshot", "applied"):
                after = self._snapshot_after.get(r.stream)
                if after is None or (item.received_at is not None and item.received_at >= after):
                    self.unconfirmed.discard(r.stream)
                if r.status == "snapshot":
                    self.last_snapshot_at[r.stream] = item.received_at
            if r.status in ("gap", "invalid"):
                if r.stream in STREAMS:
                    self._snapshot_after[r.stream] = item.received_at if item.received_at is not None else self.clock()
                self._error(item.received_at, f"{r.stream or 'katalóg'} v{r.version}: {r.detail}")
            if r.changes:
                changed = max(c.received_at or 0.0 for c in r.changes)
                self.last_odds_change_at = max(self.last_odds_change_at or 0.0, changed)

    def _on_transport(self, ev: TransportEvent) -> None:
        kind, d, at = ev.kind, ev.detail, ev.received_at
        if kind == "attached":
            self.attached, self.tab_path = True, d.get("path") or self.tab_path
        elif kind in ("page_load", "navigated"):
            self.tab_path = d.get("path") or self.tab_path
            if _is_int(d.get("status")) and d["status"] >= 400:
                self._error(at, f"stránka {self.tab_path} vrátila HTTP {d['status']}")
        elif kind == "resync_reload":
            self._error(at, f"rozšírenie obnovilo kartu kvôli chýbajúcemu snapshotu (pokus {d.get('attempt')})")
        elif kind == "detached":
            self.attached = self.socket_open = False
            self._unconfirm(at)
            self._error(at, f"rozšírenie sa odpojilo od karty ({d.get('reason') or 'neznámy dôvod'})")
        elif kind == "ws_open":
            self.socket_open, self.socket_id, self.namespaces = True, d.get("socket"), set()
            self._unconfirm(at)
            self._seen_frame(at)
        elif kind in ("ws_closed", "ws_error"):
            if d.get("socket") in (None, self.socket_id):
                self.socket_open = False
                self._unconfirm(at)
            if kind == "ws_error":
                self._error(at, f"chyba WebSocketu: {d.get('error')}")
        elif kind == "ws_handshake":
            if isinstance(d.get("ping_interval"), (int, float)) and isinstance(d.get("ping_timeout"), (int, float)):
                self.ping_interval, self.ping_timeout = d["ping_interval"] / 1000, d["ping_timeout"] / 1000
            self._seen_frame(at)
        elif kind == "ws_ping":
            self._seen_frame(at)
        elif kind == "ws_ns":
            self.namespaces.add(str(d.get("namespace")))
            self._seen_frame(at)
        elif kind == "ws_ns_closed":
            self.namespaces.discard(str(d.get("namespace")))
            self._unconfirm(at)
        elif kind == "heartbeat":
            self.attached, self.tab_path = bool(d.get("attached")), d.get("path") or self.tab_path
            if d.get("socket_open") and not self.socket_open:
                self.socket_open = True           # spojenie otvorené pred štartom receivera
                self._unconfirm(at)
            elif not d.get("socket_open"):
                self.socket_open = False
        elif kind in ("client_restart", "transport_gap"):
            reason = ("rozšírenie sa reštartovalo – správy medzitým mohli chýbať" if kind == "client_restart" else
                      f"stratené správy z rozšírenia (seq {d.get('expected')}–{d.get('received', 0) - 1})")
            self.feed.invalidate(reason)
            self._unconfirm(at)
            self._error(at, reason)
        elif kind == "rest_error":
            self._error(at, f"REST {d.get('endpoint')}: HTTP {d.get('status')} {d.get('error') or ''}".rstrip())
        elif kind == "frame_error":
            reason = f"neplatný Socket.IO rámec: {d.get('error')}"
            self.feed.invalidate(reason)
            self._unconfirm(at)
            self._error(at, reason)
        else:
            self.ignored_events[f"transport:{kind}"] += 1

    def _seen_frame(self, at: float | None) -> None:
        if at is not None:
            self.last_frame_at = max(self.last_frame_at or at, at)

    def _unconfirm(self, at: float | None) -> None:
        self.unconfirmed = set(STREAMS)
        if at is not None and (self.last_frame_at is not None or self.feed.entities.version is not None
                               or self.feed.odds.version is not None):
            for stream in STREAMS:
                self._snapshot_after[stream] = max(self._snapshot_after.get(stream, at), at)

    def _error(self, at: float | None, message: str) -> None:
        self.errors.append((at, message))
        log.warning("Tipsport live: %s", message)

    # ------------------------------------------------------------------ stav
    def need_snapshot(self) -> bool:
        with self._lock:
            return self.feed.needs_resync or bool(self.unconfirmed)

    def _evaluate(self, now: float) -> tuple[str, list[str]]:
        with self._lock:
            if self.last_contact_at is None or now - self.last_contact_at > CONTACT_TIMEOUT_SEC:
                age = "" if self.last_contact_at is None else f" {now - self.last_contact_at:.0f} s"
                return DISCONNECTED, [f"rozšírenie sa neozvalo{age}"]
            if not self.attached:
                return DISCONNECTED, ["žiadna sledovaná karta Tipsportu"]
            if not self.socket_open:
                return DISCONNECTED, ["WebSocket Tipsportu nie je otvorený"]
            reasons = [f"{s.name}: {s.stale_reason}" for s in (self.feed.entities, self.feed.odds) if s.stale]
            if self.unconfirmed:
                reasons.append("čaká na nadväzujúcu verziu po pripojení: " + ", ".join(sorted(self.unconfirmed)))
            limit = self.ping_interval + self.ping_timeout
            if self.last_frame_at is None:
                reasons.append("zo spojenia neprišli žiadne dáta")
            elif now - self.last_frame_at > limit:
                reasons.append(f"žiadne dáta zo spojenia {now - self.last_frame_at:.0f} s (limit {limit:.0f} s)")
            return (STALE, reasons) if reasons else (CONNECTED, [])

    def status(self) -> dict:
        with self._lock:
            now = self.clock()
            state, reasons = self._evaluate(now)
            snap = self.feed.snapshot()
            sels = list(snap.selections())
            usable = state == CONNECTED
            streams = {s.name: {"version": s.version, "stale": s.stale, "stale_reason": s.stale_reason,
                                "updated_at": s.updated_at, "gaps": [list(g) for g in s.gaps],
                                "last_snapshot_at": self.last_snapshot_at[s.name]} for s in (snap.entities, snap.odds)}
            snapshot_times = [t for t in self.last_snapshot_at.values() if t is not None]
            return {
                "status": state, "usable": usable, "reasons": reasons, "now": now, "receiver_id": self.receiver_id,
                "extension": {"instance": self.client_instance, "version": self.client_version,
                              "last_contact_at": self.last_contact_at, "contact_age": _age(now, self.last_contact_at)},
                "tab": {"attached": self.attached, "path": self.tab_path},
                "socket": {"open": self.socket_open, "namespaces": sorted(self.namespaces),
                           "ping_interval": self.ping_interval, "ping_timeout": self.ping_timeout,
                           "last_frame_at": self.last_frame_at, "data_age": _age(now, self.last_frame_at)},
                "matches": len(snap.matches),
                "loaded_matches": sum(any(market.selections for market in m.markets)
                                      for m in snap.matches.values()),
                "markets": sum(len(m.markets) for m in snap.matches.values()) + len(snap.orphan_markets),
                "selections": len(sels),
                "available_selections": sum(s.available for s in sels) if usable else 0,
                "updates_received": self.updates_received, "update_statuses": dict(self.update_statuses),
                "snapshots_received": self.snapshots_received, "streams": streams,
                "last_valid_snapshot_at": max(snapshot_times) if snapshot_times else None,
                "last_update_at": self.last_update_at, "update_age": _age(now, self.last_update_at),
                "last_odds_change_at": self.last_odds_change_at,
                "unconfirmed": sorted(self.unconfirmed),
                "lost_versions": [{"stream": name, "from": a, "to": b - 1}
                                  for name, st in streams.items() for a, b in st["gaps"]],
                "errors": [{"at": at, "message": msg} for at, msg in list(self.errors)[-20:]],
                "ignored_events": dict(self.ignored_events),
            }

    def snapshot_json(self) -> dict:
        """Normalizované kurzy pre scanner; mimo CONNECTED nie je dostupná žiadna príležitosť."""
        with self._lock:
            now = self.clock()
            state, reasons = self._evaluate(now)
            usable = state == CONNECTED
            snap = self.feed.snapshot()
            matches = []
            for match in snap.matches.values():
                d = asdict(match)
                d["start"] = match.start.isoformat() if match.start else None
                if not usable:
                    for market in d["markets"]:
                        for sel in market["selections"]:
                            sel["available"] = False
                matches.append(d)
            return {"status": state, "usable": usable, "reasons": reasons, "generated_at": now,
                    "confirmed_at": self.last_frame_at if usable else None,
                    "versions": {"LE": snap.entities.version, "LMEG": snap.odds.version}, "matches": matches}


# ---------------------------------------------------------------------- HTTP
def _fmt_time(t: float | None) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S") if t else "–"


def _fmt_age(a: float | None) -> str:
    return "–" if a is None else f"{a:.0f} s"


def status_line(st: dict) -> str:
    lost = ", ".join(f"{x['stream']} {x['from']}–{x['to']}" for x in st["lost_versions"]) or "žiadne"
    line = (f"{st['status']} | zápasy {st['matches']} | príležitosti {st['selections']} "
            f"(dostupné {st['available_selections']}) | aktualizácie {st['updates_received']} | "
            f"LE v{st['streams']['LE']['version']} LMEG v{st['streams']['LMEG']['version']} | "
            f"snapshot {_fmt_time(st['last_valid_snapshot_at'])} | zmena kurzu {_fmt_time(st['last_odds_change_at'])} | "
            f"vek dát {_fmt_age(st['socket']['data_age'])} | stratené verzie {lost} | chyby {len(st['errors'])}")
    line += f" | karty {len(st['sources'])} | predzápasové snímky {st['prematch']['matches']} zápasov"
    capacity = st.get("capacity") or {}
    if capacity.get("measured"):
        session = capacity.get("session", {})
        line += (f" | meranie {'zapnuté' if capacity.get('enabled') else 'vypnuté'}: odbery {session.get('join_requested', 0)}"
                 f", miestnosti s aktualizáciami {session.get('rooms_with_observed_updates', 0)}"
                 f", testovacie zápasy {session.get('test_full', 0)}/{session.get('test_matches', 0)}"
                 f", UO {session.get('uo', 0)}"
                 f", HTTP 403/429 {session.get('http', {}).get('403', 0)}/{session.get('http', {}).get('429', 0)}"
                 f", stratené merania {session.get('measure_lost', 0)}")
    return line + (" | " + "; ".join(st["reasons"]) if st["reasons"] else "")


def render_html(st: dict) -> str:
    color = {CONNECTED: "#1a7f37", STALE: "#b26a00", DISCONNECTED: "#c62828"}[st["status"]]
    lost = ", ".join(f"{x['stream']} {x['from']}–{x['to']}" for x in st["lost_versions"]) or "žiadne"
    rows = [("Stav LIVE", f'<b style="color:{color}">{st["status"]}</b>'),
            ("Dôvody", "<br>".join(map(html.escape, st["reasons"])) or "–"),
            ("Sledované LIVE zápasy", st["matches"]), ("LIVE stávkové príležitosti", st["selections"]),
            ("Dostupné na stávku (potvrdené)", st["available_selections"]),
            ("Prijaté aktualizácie LE/LMEG", st["updates_received"]),
            ("Posledná verzia LE / LMEG", f"{st['streams']['LE']['version']} / {st['streams']['LMEG']['version']}"),
            ("Posledný platný snapshot", _fmt_time(st["last_valid_snapshot_at"])),
            ("Posledná zmena kurzu", _fmt_time(st["last_odds_change_at"])),
            ("Vek posledných dát zo spojenia", _fmt_age(st["socket"]["data_age"])),
            ("Vek poslednej aktualizácie LE/LMEG", _fmt_age(st["update_age"])),
            ("Karta", html.escape(str(st["tab"]["path"] or "–")) + (" (sledovaná)" if st["tab"]["attached"] else "")),
            ("WebSocket", ("otvorený " if st["socket"]["open"] else "zatvorený ") + html.escape(", ".join(st["socket"]["namespaces"]))),
            ("Rozšírenie", f"{html.escape(str(st['extension']['version']))}, kontakt pred {_fmt_age(st['extension']['contact_age'])}"),
            ("Stratené verzie", html.escape(lost)),
            ("Chyby", "<br>".join(f"{_fmt_time(e['at'])} {html.escape(e['message'])}" for e in reversed(st["errors"])) or "–")]
    if "sources" in st:
        rows.append(("Sledované karty", "<br>".join(
            f"{html.escape(s['mode'])}: {html.escape(s['path'])} — {html.escape(s['status'])}"
            for s in st["sources"]) or "–"))
        rows.append(("Predzápasové snímky", str(st["prematch"]["matches"]) + " zápasov; nepotvrdený realtime"))
        capacity = st.get("capacity") or {}
        if capacity.get("measured"):
            session = capacity["session"]
            rows.append(("Merací režim (kapacita)", ("zapnutý" if capacity["enabled"] else "vypnutý")
                         + f"; odbery {session['join_requested']}, miestnosti s aktualizáciami {session['rooms_with_observed_updates']}"
                         + f", testovacie zápasy {session['test_full']}/{session['test_matches']} (úplná snímka/zachytené)"
                         + f", UO správ {session['uo']}, HTTP 403/429 {session['http']['403']}/{session['http']['429']}"
                         + f", stratené merania {session['measure_lost']}"))
    body = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    return ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2">'
            "<title>Tipsport live receiver</title><style>body{font:14px system-ui;margin:2em}"
            "th{text-align:left;padding:4px 16px 4px 0;vertical-align:top}td{padding:4px 0}</style>"
            f'<h1>Tipsport receiver</h1><p><a href="/odds">LIVE kurzy</a> · '
            '<a href="/prematch">Predzápasové snímky</a> · <a href="/catalog">Katalóg</a> · '
            '<a href="/status">JSON stav</a></p>'
            f"<table>{body}</table>")


# Kurzy naživo pre kontrolu očami: číta GET /snapshot každé 2 s; zmenený kurz zvýrazní, nedostupný prečiarkne.
ODDS_PAGE = """<!doctype html><meta charset="utf-8"><title>Tipsport LIVE – kurzy z receivera</title>
<style>body{font:13px system-ui;margin:1.5em}#bar{padding:8px 12px;border-radius:6px;margin-bottom:10px;font-weight:600}
.CONNECTED{background:#e6f4ea;color:#1a7f37}.STALE{background:#fff4e0;color:#b26a00}
.DISCONNECTED{background:#fdecea;color:#c62828}table{border-collapse:collapse;width:100%;margin-top:8px}
th,td{padding:3px 8px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
td.o{white-space:nowrap;font-variant-numeric:tabular-nums}.off{color:#aaa;text-decoration:line-through}
.chg{background:#fff59d}</style>
<div id="bar">načítavam…</div>
<input id="q" placeholder="hľadať zápas, súťaž alebo šport" size="40">
<label><input type="checkbox" id="all"> všetky trhy</label> · <a href="/">stav receivera</a>
<table><thead><tr><th>Šport</th><th>Súťaž</th><th>Zápas</th><th>Stav</th><th>Trh</th><th>Kurzy</th></tr></thead>
<tbody id="rows"></tbody></table>
<script>
const prev = new Map();
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const t = (x) => (x ? new Date(x * 1000).toLocaleTimeString("sk-SK") : "–");
async function tick() {
  const bar = document.getElementById("bar");
  let d;
  try { d = await (await fetch("/snapshot", {cache: "no-store"})).json(); }
  catch (e) { bar.className = "DISCONNECTED"; bar.textContent = "receiver neodpovedá"; return; }
  bar.className = d.status;
  bar.textContent = d.status + (d.usable ? " – kurzy potvrdené" : " – kurzy NEPOUŽÍVAŤ") + " | LE " + (d.versions.LE ?? "–")
    + " · LMEG " + (d.versions.LMEG ?? "–") + " | potvrdené " + t(d.confirmed_at) + " | " + t(d.generated_at)
    + (d.reasons.length ? " | " + d.reasons.join("; ") : "");
  const q = document.getElementById("q").value.toLowerCase();
  const all = document.getElementById("all").checked;
  const rows = [];
  for (const m of d.matches) {
    if (q && !(m.sport + " " + m.competition + " " + m.name).toLowerCase().includes(q)) continue;
    const markets = m.markets.filter((mk) => all || (mk.event_group_id.startsWith("WINNER_3W") && mk.label === null));
    markets.forEach((mk, i) => {
      const odds = mk.selections.map((s) => {
        const changed = prev.has(s.opp_id) && prev.get(s.opp_id) !== s.odd;
        prev.set(s.opp_id, s.odd);
        return '<span class="' + (s.available ? "" : "off ") + (changed ? "chg" : "") + '" title="' + esc(s.name)
          + " · zmena " + t(s.updated_at) + '">' + esc(s.label) + ": <b>" + s.odd + "</b></span>";
      }).join(" &nbsp; ");
      const head = i ? ["", "", "", ""] : [m.sport, m.competition, m.name, (m.score || "") + " " + (m.status || "")];
      rows.push("<tr>" + head.map((x) => "<td>" + esc(x) + "</td>").join("") + "<td>" + esc(mk.name || mk.event_group_id)
        + (mk.label ? " " + esc(mk.label) : "") + '</td><td class="o">' + odds + "</td></tr>");
    });
  }
  document.getElementById("rows").innerHTML = rows.join("");
}
tick();
setInterval(tick, 2000);
</script>"""


PREMATCH_PAGE = """<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Tipsport PRE-MATCH – snímky</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--text:#16181d;--muted:#667085;--line:#e4e7ec;--accent:#2563eb;
--ok:#15803d;--okbg:#dcfce7;--bad:#b42318;--badbg:#fee4e2;--warn:#b54708;--warnbg:#fef0c7}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--text:#e6e8ec;--muted:#98a2b3;
--line:#2a2f3a;--accent:#5b8def;--ok:#4ade80;--okbg:#12301c;--bad:#f97066;--badbg:#3a1614;--warn:#fdb022;--warnbg:#3a2a0b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1280px;margin:0 auto;padding:16px}
h1{font-size:28px;margin:8px 0 12px;line-height:1.25}
a{color:var(--accent)}
#notice{padding:12px 14px;border:1px solid var(--warn);background:var(--warnbg);border-radius:8px}
.links{margin:12px 0;color:var(--muted)}
.links a{display:inline-flex;align-items:center;min-height:44px;padding:0 6px;border-radius:8px}
main details>summary{min-height:44px;padding:10px 0;box-sizing:border-box;cursor:pointer}
.toolbar{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin:12px 0}
.toolbar label{display:flex;flex-direction:column;gap:4px;font-size:14px;color:var(--muted);min-width:170px}
.toolbar .grow{flex:1 1 260px}
input,select{width:100%;min-height:44px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--text);font:inherit}
button{min-height:44px;padding:10px 14px;border:1px solid var(--line);border-radius:8px;background:var(--card);
color:var(--text);font:inherit;cursor:pointer}
button:hover{border-color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.counts{color:var(--muted);font-size:14px;margin:6px 0}
#summary{margin:6px 0;font-weight:600}
#view-reasons{margin:6px 0;font-size:14px;color:var(--muted)}
#view-reasons.warn-text{color:var(--warn)}
#view-reasons:empty,#received-counts:empty,#coverage-summary:empty{display:none}
.rows{display:flex;flex-direction:column;gap:16px;margin-top:12px}
.match-card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.match-title{margin:0;font-size:20px;line-height:1.3;overflow-wrap:anywhere}
.match-context{margin:2px 0 0;color:var(--muted);font-size:14px;overflow-wrap:anywhere}
.match-counts{margin:6px 0 0;color:var(--muted);font-size:14px}
.match-empty{margin:12px 0 0;padding:12px 14px;border:1px dashed var(--line);border-radius:8px;color:var(--muted)}
.empty{margin:0;padding:28px 16px;border:1px dashed var(--line);border-radius:12px;background:var(--card);color:var(--muted);text-align:center}
details.market-group{border:1px solid var(--line);border-radius:8px;margin-top:12px;background:var(--bg)}
details.market-group>summary{padding:10px 12px;cursor:pointer}
.market-title{font-size:16px;font-weight:600}
.market-title,.market-sub,.market-source{overflow-wrap:anywhere}
.market-sub,.market-source{color:var(--muted);font-size:14px}
.market-source{margin-left:8px}
.variants{display:flex;flex-direction:column;gap:12px;padding:0 12px 12px}
.market-variant{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.variant-head{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline;margin-bottom:6px}
.variant-label{font-size:14px;font-weight:600;overflow-wrap:anywhere}
.variant-count{color:var(--muted);font-size:13px}
.quote-grid{display:grid;gap:8px;grid-template-columns:repeat(var(--cols,2),minmax(0,1fr))}
@media (max-width:520px){.quote-grid{grid-template-columns:repeat(auto-fill,minmax(150px,1fr))}}
.quote{display:flex;align-items:center;justify-content:space-between;gap:10px;border:1px solid var(--line);border-radius:8px;padding:7px 10px;min-width:0}
.quote-main{display:flex;flex-direction:column;gap:1px;min-width:0}
.selection-name{font-size:14px;overflow-wrap:anywhere}
.odd-value{flex:none;font-size:17px;font-weight:700;font-variant-numeric:tabular-nums}
.quote.off{border-style:dashed}
.quote.off .selection-name{color:var(--muted)}
.quote.off .odd-value{text-decoration:line-through;color:var(--muted)}
.quote-state{font-size:12px;color:var(--muted)}
details.tech{margin-top:10px;color:var(--muted);font-size:12px}
details.tech>summary{cursor:pointer}
.tech-body{margin-top:6px;display:flex;flex-direction:column;gap:8px}
.tech-block{border-top:1px solid var(--line);padding-top:6px}
.tech-title{font-weight:600;color:var(--text)}
.tech-line{margin:2px 0;overflow-wrap:anywhere}
.tech-opps{margin:2px 0 0;padding-left:18px}
.tech-opps li{overflow-wrap:anywhere}
</style></head>
<body><main>
<h1>Tipsport PRE-MATCH – zachytené snímky</h1>
<p id="notice">Iba REST snímky. Kontinuita aktualizácií nie je potvrdená.
Fáza zápasu nie je overená; odpovede môžu obsahovať aj LIVE ponuku.
Tieto kurzy sa nepoužívajú na arbitráž; pred použitím ich over priamo na Tipsporte.</p>
<p class="links"><a href="/">Stav a sledované karty</a> · <a href="/odds">LIVE</a> ·
<a href="/catalog">Dynamický katalóg (JSON)</a> · <a href="/prematch/snapshot">Snímky (JSON)</a></p>
<div class="toolbar"><label>Karta: <select id="tab"><option value="">Všetky sledované karty</option></select></label></div>
<p id="summary">načítavam…</p>
<p id="view-reasons"></p>
<p id="received-counts" class="counts"></p>
<p id="coverage-summary"></p>
<details><summary>Pozorované REST odpovede a ich pôvod</summary>
<p>Počty sú za jednotlivé odpovede, môžu sa prekrývať a nepotvrdzujú úplnosť ponuky.</p>
<ul id="coverage"></ul></details>
<div class="toolbar">
<label id="sport-filter">Šport: <select id="sport"><option value="">Všetky športy</option></select></label>
<label class="grow">Hľadať: <input id="q" placeholder="zápas, súťaž, šport, trh alebo výber"></label>
<button id="expand-all" type="button">Rozbaliť všetky trhy</button>
<button id="collapse-all" type="button">Zbaliť všetky trhy</button>
</div>
<p id="shown" class="counts"></p>
<div id="rows" class="rows"></div>
<script>
const time = (t) => t ? new Date(t * 1000).toLocaleString("sk-SK") : "–";
const isoTime = (value) => {
  if (!value) return "";
  const parsed = new Date(value);
  return isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString("sk-SK");
};
const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
};
const marketCollator = new Intl.Collator("sk", {numeric: true});
const plural = (n, one, few, many) => n === 1 ? one : (n >= 2 && n <= 4 ? few : many);
const countText = (n, one, few, many) => n + " " + plural(n, one, few, many);
const countsText = (c) => countText(c.matches, "zápas", "zápasy", "zápasov")
  + " · " + countText(c.groups, "skupina", "skupiny", "skupín")
  + " · " + countText(c.variants, "variant", "varianty", "variantov")
  + " · " + countText(c.quotes, "kurz", "kurzy", "kurzov");
const groupCountsText = (c) => countText(c.groups, "skupina", "skupiny", "skupín")
  + " · " + countText(c.variants, "variant", "varianty", "variantov")
  + " · " + countText(c.quotes, "kurz", "kurzy", "kurzov");
const endpointRank = {detail: 0, offer: 1, top: 2};
const sourceNames = {top: "TOP výber", offer: "Ponuka športu/súťaže", detail: "Detail zápasu"};
const sourceLabel = (origin) => sourceNames[origin.endpoint]
  + (origin.scope && origin.scope.content_title ? " · " + origin.scope.content_title : "");
const sportKey = (match) => match.super_sport_id !== null ? "super:" + match.super_sport_id
  : match.sport_id !== null ? "sport:" + match.sport_id : "name:" + (match.super_sport || match.sport || "");
const columnCount = (count) => count <= 3 ? Math.max(count, 1) : 2;
let snapshot;
let sportsSignature = "";
let tabsSignature = "";
let viewGeneration = 0;
let pendingGeneration = null;
let renderSignature = "";
const cardCache = new Map();
const groupOpenState = new Map();
const currentGroupNodes = new Map();
const currentTechNodes = new Map();
const techOpenState = new Map();
const nodeStateKey = new WeakMap();
function updateTabs() {
  const select = document.getElementById("tab");
  const selected = select.value;
  const signature = JSON.stringify([snapshot.tabs, selected]);
  if (signature === tabsSignature) return;
  tabsSignature = signature;
  const options = [new Option("Všetky sledované karty", ""),
    ...snapshot.tabs.map((tab) => new Option(tab.path + " · karta " + tab.tab_id, String(tab.tab_id)))];
  if (selected && !snapshot.tabs.some((tab) => String(tab.tab_id) === selected)) {
    options.push(new Option("Karta " + selected + " — už sa nesleduje", selected));
  }
  select.replaceChildren(...options);
  select.value = selected;
}
function updateSports() {
  const sports = new Map();
  for (const match of snapshot.matches) {
    const key = sportKey(match);
    const existing = sports.get(key);
    if (existing) existing.count += 1;
    else sports.set(key, {label: match.super_sport || match.sport || String(match.super_sport_id ?? match.sport_id ?? "Neurčený šport"), count: 1});
  }
  const entries = [...sports].sort((a, b) => a[1].label.localeCompare(b[1].label, "sk"));
  const signature = JSON.stringify(entries);
  if (signature === sportsSignature) return;
  sportsSignature = signature;
  const select = document.getElementById("sport");
  const selected = select.value;
  select.replaceChildren(new Option("Všetky športy", ""),
    ...entries.map(([key, sport]) => new Option(sport.label + " (" + sport.count + ")", key)));
  select.value = sports.has(selected) ? selected : "";
}
function showCoverage() {
  const observations = snapshot.coverage.filter((entry) => entry.endpoint !== "sports");
  const rows = observations.map((entry) => {
    const row = document.createElement("li");
    row.textContent = sourceLabel(entry) + " — " + entry.matches + " zápasov / " + entry.markets
      + " trhov / " + entry.selections + " kurzov · " + entry.request_path
      + " · karta " + entry.source.path + " · " + time(entry.captured_at)
      + (entry.page === null ? "" : " · strana " + entry.page);
    return row;
  });
  document.getElementById("coverage").replaceChildren(...rows);
  const hasTop = observations.some((entry) => entry.endpoint === "top");
  const hasOffer = observations.some((entry) => entry.endpoint === "offer" || entry.endpoint === "detail");
  document.getElementById("coverage-summary").textContent = !observations.length
    ? "Zatiaľ nebola zachytená žiadna kurzová REST odpoveď."
    : hasTop && hasOffer ? "TOP výber je samostatný zdroj a môže obsahovať iné športy než otvorená športová karta."
      : hasTop ? "Zachytený iba TOP výber. Samostatná ponuka športu/súťaže zatiaľ nebola zachytená."
        : "TOP výber nebol v tejto snímke zachytený.";
}
function groupSignature(group, variants) {
  return JSON.stringify([group.endpoint, group.name, group.eventGroupId,
    variants.map((market) => [market.event_id, market.label, market.source,
      market.selections.map((selection) => [selection.opp_id, selection.odd, selection.name,
        selection.label, selection.betting_enabled, selection.updated_at])])]);
}
function marketGroups(match) {
  const byKey = new Map();
  for (const market of match.markets) {
    const key = JSON.stringify([market.source.endpoint, market.event_group_id, market.name]);
    let group = byKey.get(key);
    if (!group) {
      group = {key: key, endpoint: market.source.endpoint, name: market.name,
               eventGroupId: market.event_group_id, variants: []};
      byKey.set(key, group);
    }
    group.variants.push(market);
  }
  const firstText = (market) => {
    const first = market.selections[0];
    return first ? (first.name || first.label || "") : "";
  };
  const groups = [...byKey.values()];
  for (const group of groups) {
    group.variants.sort((a, b) => marketCollator.compare(a.label || "", b.label || "")
      || marketCollator.compare(firstText(a), firstText(b)) || a.event_id - b.event_id);
    group.quotes = group.variants.reduce((sum, market) => sum + market.selections.length, 0);
    group.title = group.name || "Bez názvu trhu";
    group.sig = groupSignature(group, group.variants);
  }
  groups.sort((a, b) => endpointRank[a.endpoint] - endpointRank[b.endpoint]
    || marketCollator.compare(a.name || "", b.name || "")
    || a.eventGroupId.localeCompare(b.eventGroupId)
    || marketCollator.compare(a.variants[0].label || "", b.variants[0].label || ""));
  return groups;
}
function variantMatches(market, query) {
  if ((market.label || "").toLowerCase().includes(query)) return true;
  for (const selection of market.selections) {
    if (((selection.name || "") + " " + (selection.label || "")).toLowerCase().includes(query)) return true;
  }
  return false;
}
function subsetGroup(group, variants) {
  return {key: group.key, endpoint: group.endpoint, name: group.name,
          eventGroupId: group.eventGroupId, title: group.title, variants: variants,
          quotes: variants.reduce((sum, market) => sum + market.selections.length, 0),
          sig: groupSignature(group, variants)};
}
function buildRenderModel(query, selectedSport) {
  const cards = [];
  const totals = {matches: 0, groups: 0, variants: 0, quotes: 0};
  const shown = {matches: 0, groups: 0, variants: 0, quotes: 0};
  const allMatchIds = new Set();
  const allStateKeys = new Set();
  for (const match of snapshot.matches) {
    const groups = marketGroups(match);
    allMatchIds.add(match.match_id);
    totals.matches += 1;
    totals.groups += groups.length;
    for (const group of groups) {
      allStateKeys.add(JSON.stringify([match.match_id, group.key]));
      totals.variants += group.variants.length;
      totals.quotes += group.quotes;
    }
    if (selectedSport && sportKey(match) !== selectedSport) continue;
    const matchText = [match.name, match.competition, match.sport, match.super_sport]
      .join(" ").toLowerCase();
    const matchHit = !query || matchText.includes(query);
    let visibleGroups = groups;
    if (!matchHit) {
      visibleGroups = [];
      for (const group of groups) {
        if ((group.name || "").toLowerCase().includes(query)) {
          visibleGroups.push(group);
          continue;
        }
        const variants = group.variants.filter((market) => variantMatches(market, query));
        if (variants.length) visibleGroups.push(subsetGroup(group, variants));
      }
    }
    if (groups.length && !visibleGroups.length) continue;
    if (!groups.length && !matchHit) continue;
    const counts = {matches: 1, groups: 0, variants: 0, quotes: 0};
    for (const group of visibleGroups) {
      counts.groups += 1;
      counts.variants += group.variants.length;
      counts.quotes += group.quotes;
    }
    shown.matches += 1;
    shown.groups += counts.groups;
    shown.variants += counts.variants;
    shown.quotes += counts.quotes;
    cards.push({id: match.match_id, meta: match, groups: visibleGroups, counts: counts,
      sig: JSON.stringify([match.match_id, match.name, match.competition, match.sport,
        match.super_sport, match.date_closed,
        visibleGroups.map((group) => [group.key, group.sig])])});
  }
  return {cards: cards, totals: totals, shown: shown, allMatchIds: allMatchIds, allStateKeys: allStateKeys};
}
function buildQuoteNode(selection) {
  const node = el("div", "quote");
  node.setAttribute("data-opp-id", String(selection.opp_id));
  if (!selection.betting_enabled) node.classList.add("off");
  const main = el("div", "quote-main");
  main.append(el("div", "selection-name", selection.name || selection.label || "–"));
  if (!selection.betting_enabled) main.append(el("div", "quote-state", "vypnuté"));
  node.append(main, el("div", "odd-value", String(selection.odd)));
  return node;
}
function buildVariantNode(market) {
  const node = el("section", "market-variant");
  node.setAttribute("data-event-id", String(market.event_id));
  const head = el("div", "variant-head");
  if (market.label) head.append(el("span", "variant-label", market.label));
  head.append(el("span", "variant-count",
    countText(market.selections.length, "kurz", "kurzy", "kurzov")));
  const grid = el("div", "quote-grid");
  grid.style.setProperty("--cols", String(columnCount(market.selections.length)));
  for (const selection of market.selections) grid.append(buildQuoteNode(selection));
  node.append(head, grid);
  return node;
}
function buildGroupTech(group, stateKey) {
  const details = el("details", "tech");
  nodeStateKey.set(details, stateKey);
  currentTechNodes.set(stateKey, details);
  details.open = techOpenState.has(stateKey) ? techOpenState.get(stateKey) : false;
  details.addEventListener("toggle", () => {
    if (details.isConnected && currentTechNodes.get(stateKey) === details) {
      techOpenState.set(stateKey, details.open);
    }
  });
  details.append(el("summary", null, "Technické údaje (event, oppId, zdroj)"));
  const body = el("div", "tech-body");
  body.append(el("p", "tech-line", "skupina: " + (group.eventGroupId || "–")
    + " · trh: " + (group.name || "–") + " · zdroj: " + sourceNames[group.endpoint]));
  for (const market of group.variants) {
    const block = el("div", "tech-block");
    block.append(el("p", "tech-title", "event " + market.event_id
      + (market.label ? " · " + market.label : "")
      + " · " + countText(market.selections.length, "kurz", "kurzy", "kurzov")));
    const origin = market.source;
    block.append(el("p", "tech-line", "zdroj: " + sourceLabel(origin) + " · " + origin.request_path
      + " · karta " + origin.path + " · tab " + origin.tab_id + " · generácia " + origin.generation));
    block.append(el("p", "tech-line", "zachytené v snímke: " + time(origin.captured_at)
      + (origin.page === null || origin.page === undefined ? "" : " · strana " + origin.page)));
    block.append(el("p", "tech-line", "scope: " + JSON.stringify(origin.scope)));
    const list = el("ul", "tech-opps");
    for (const selection of market.selections) list.append(el("li", null,
      "oppId " + selection.opp_id + " · kód " + (selection.label || "–")
      + " · " + (selection.name || "–") + " · odd " + String(selection.odd)
      + " · bettingEnabled " + (selection.betting_enabled ? "áno" : "nie")
      + " · snímka " + time(selection.updated_at)));
    block.append(list);
    body.append(block);
  }
  details.append(body);
  return details;
}
function buildGroupNode(group, matchId) {
  const node = el("details", "market-group");
  node.setAttribute("data-group-key", group.key);
  const stateKey = JSON.stringify([matchId, group.key]);
  nodeStateKey.set(node, stateKey);
  currentGroupNodes.set(stateKey, node);
  node.open = groupOpenState.has(stateKey) ? groupOpenState.get(stateKey) : true;
  const summary = el("summary");
  summary.append(el("span", "market-title", group.title),
    el("span", "market-sub", " · " + countText(group.variants.length, "variant", "varianty", "variantov")
      + " · " + countText(group.quotes, "kurz", "kurzy", "kurzov")),
    el("span", "market-source", sourceNames[group.endpoint]));
  node.append(summary);
  const variants = el("div", "variants");
  for (const market of group.variants) variants.append(buildVariantNode(market));
  node.append(variants, buildGroupTech(group, stateKey));
  node.addEventListener("toggle", () => {
    if (node.isConnected && currentGroupNodes.get(stateKey) === node) {
      groupOpenState.set(stateKey, node.open);
    }
  });
  return node;
}
function buildCardNode(card) {
  const node = el("article", "match-card");
  node.setAttribute("data-match-id", String(card.id));
  const meta = card.meta;
  node.append(el("h2", "match-title", meta.name || "Zápas bez názvu"));
  const sports = [meta.super_sport, meta.sport]
    .filter((value, index, all) => value && all.indexOf(value) === index);
  const context = [sports.join(" · ")
      || (meta.super_sport_id !== null ? "Šport " + meta.super_sport_id : ""),
    meta.competition || "", meta.date_closed ? "uzávierka " + isoTime(meta.date_closed) : ""]
    .filter((part) => part.length).join(" · ");
  if (context) node.append(el("p", "match-context", context));
  node.append(el("p", "match-counts", groupCountsText(card.counts)));
  if (!card.groups.length) {
    node.append(el("p", "match-empty",
      "Bez zachytených oceňovaných kurzov – v prijatej snímke má zápas iba metadáta (natívne odpovede mohli obsahovať aj bunky bez ceny)."));
  }
  for (const group of card.groups) node.append(buildGroupNode(group, card.id));
  return node;
}
function render() {
  if (!snapshot) return;
  const query = document.getElementById("q").value.trim().toLowerCase();
  const selectedSport = document.getElementById("sport").value;
  const model = buildRenderModel(query, selectedSport);
  const signature = JSON.stringify([query, selectedSport, snapshot.status, snapshot.reasons,
    model.totals, model.shown, model.cards.map((card) => [card.id, card.sig])]);
  if (signature === renderSignature) return;
  renderSignature = signature;
  document.getElementById("received-counts").textContent =
    "Prijatá snímka (bez filtra šport/hľadanie): " + countsText(model.totals);
  document.getElementById("shown").textContent =
    "Výsledok filtra: " + countsText(model.shown);
  const rows = document.getElementById("rows");
  const seen = new Set();
  let index = 0;
  for (const card of model.cards) {
    seen.add(String(card.id));
    const cached = cardCache.get(card.id);
    let node;
    if (cached && cached.sig === card.sig) node = cached.node;
    else {
      node = buildCardNode(card);
      if (cached && cached.node.isConnected) cached.node.remove();
      cardCache.set(card.id, {sig: card.sig, node: node});
    }
    const at = rows.children[index];
    if (at !== node) rows.insertBefore(node, at || null);
    index += 1;
  }
  for (const child of [...rows.children]) {
    if (!seen.has(child.dataset.matchId)) child.remove();
  }
  for (const id of [...cardCache.keys()]) {
    if (!model.allMatchIds.has(id)) cardCache.delete(id);
  }
  for (const key of [...groupOpenState.keys()]) {
    if (!model.allStateKeys.has(key)) groupOpenState.delete(key);
  }
  for (const key of [...currentGroupNodes.keys()]) {
    if (!model.allStateKeys.has(key)) currentGroupNodes.delete(key);
  }
  for (const key of [...techOpenState.keys()]) {
    if (!model.allStateKeys.has(key)) techOpenState.delete(key);
  }
  for (const key of [...currentTechNodes.keys()]) {
    if (!model.allStateKeys.has(key)) currentTechNodes.delete(key);
  }
  if (!model.cards.length) {
    rows.replaceChildren(el("p", "empty", snapshot.matches.length
      ? "Filtru nezodpovedá žiadny zápas v prijatej snímke. Vymaž hľadanie alebo zvoľ iný šport."
      : "Zatiaľ nebola zachytená žiadna kurzová REST odpoveď"
        + (snapshot.reasons.length ? ": " + snapshot.reasons.join("; ") : ".")));
  }
}
function setAllGroups(open) {
  for (const node of document.querySelectorAll("#rows details.market-group")) {
    const stateKey = nodeStateKey.get(node);
    if (!stateKey) continue;
    node.open = open;
    groupOpenState.set(stateKey, open);
  }
}
function clearView() {
  snapshot = null;
  renderSignature = "";
  cardCache.clear();
  groupOpenState.clear();
  currentGroupNodes.clear();
  currentTechNodes.clear();
  techOpenState.clear();
  document.getElementById("rows").replaceChildren();
  document.getElementById("sport-filter").hidden = true;
  document.getElementById("received-counts").textContent = "";
  for (const id of ["coverage", "coverage-summary", "shown", "view-reasons"]) {
    document.getElementById(id).replaceChildren();
  }
}
async function tick() {
  const summary = document.getElementById("summary");
  const selectedTab = document.getElementById("tab").value;
  const generation = viewGeneration;
  if (pendingGeneration === generation) return;
  pendingGeneration = generation;
  try {
    const response = await fetch("/prematch/snapshot" + (selectedTab ? "?tab_id=" + encodeURIComponent(selectedTab) : ""),
      {cache: "no-store"});
    if (!response.ok) throw new Error("HTTP " + response.status);
    const data = await response.json();
    if (generation !== viewGeneration) return;
    snapshot = data;
    summary.textContent = snapshot.status + " · zápasy " + snapshot.matches.length
      + " · posledná snímka " + time(snapshot.captured_at);
    const reasons = document.getElementById("view-reasons");
    const showReasons = snapshot.status === "STALE" || snapshot.status === "DISCONNECTED";
    reasons.textContent = showReasons ? snapshot.reasons.join("; ") : "";
    reasons.className = showReasons ? "warn-text" : "";
    updateTabs();
    updateSports();
    document.getElementById("sport-filter").hidden = false;
    showCoverage();
    render();
  } catch (error) {
    if (generation !== viewGeneration) return;
    clearView();
    summary.textContent = "Receiver neodpovedá; zobrazenie kurzov je pozastavené.";
    document.getElementById("rows").replaceChildren(el("p", "empty",
      "Receiver neodpovedá; zobrazenie kurzov je pozastavené."));
  } finally {
    if (pendingGeneration === generation) pendingGeneration = null;
  }
}
document.getElementById("q").addEventListener("input", render);
document.getElementById("sport").addEventListener("change", render);
document.getElementById("expand-all").addEventListener("click", () => setAllGroups(true));
document.getElementById("collapse-all").addEventListener("click", () => setAllGroups(false));
document.getElementById("tab").addEventListener("change", () => {
  viewGeneration += 1;
  clearView();
  document.getElementById("sport").value = "";
  document.getElementById("q").value = "";
  document.getElementById("summary").textContent = "Načítavam vybranú kartu…";
  tick();
});
tick();
setInterval(tick, 2000);
</script>
</main></body></html>"""


def make_server(receiver: FeedReceiver, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                extension_ids: set[str] | None = None) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("receiver smie počúvať len na 127.0.0.1")
    allowed = set(extension_ids or ())
    # Kontrakt pre scanner je súčasť balíka adaptéra (docs/ingestion-architecture.md §3); receiver nemá
    # vlastný preklad stavu na kurz(y) scannera.
    from ..bookmakers.tipsport.hub_source import HubExport

    export = HubExport(receiver)

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-tipsport-receiver"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("HTTP " + fmt, *args)

        def _send(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8",
                  disposition: str | None = None) -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if disposition is not None:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            # ochrana pred DNS rebinding: stránka z cudzej domény nemôže čítať ani posielať
            p = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def _experiment_get(self, path: str, mode: str) -> None:
            parts = path[len(_EXPERIMENT_PREFIXES[mode]):].split("/")
            experiment_id, tail = parts[0], parts[1:]
            if not _EXPERIMENT_ID.fullmatch(experiment_id):
                return self._send(404, {"error": "neznáma cesta"})
            if not tail:
                result = receiver.experiment_json(experiment_id, mode)
                if result is None:
                    return self._send(404, {"error": "neznámy experiment"})
                return self._send(200, result)
            if len(tail) != 1 or tail[0] not in _EXPERIMENT_SUFFIX:
                return self._send(404, {"error": "neznáma cesta"})
            kind, content_type = _EXPERIMENT_SUFFIX[tail[0]]
            if kind == "html":
                page = receiver.experiment_report_html(experiment_id, mode)
                if page is None:
                    return self._send(404, {"error": "report nie je uložený"})
                return self._send(200, page.encode("utf-8"), content_type)
            file_path = receiver.experiment_export_file(
                experiment_id, "html" if kind == "html_file" else kind, mode)
            if file_path is None:
                return self._send(404, {"error": "súbor nie je uložený"})
            try:
                with open(file_path, "rb") as handle:
                    body = handle.read()
            except OSError:
                return self._send(404, {"error": "súbor nie je dostupný"})
            disposition = (None if kind == "html_file"
                           else f'attachment; filename="{tail[0]}"')
            return self._send(200, body, content_type, disposition)

        def _experiment_save(self, path: str, mode: str) -> None:
            parts = path[len(_EXPERIMENT_PREFIXES[mode]):].split("/")
            if len(parts) != 2 or parts[1] != "save":
                return self._send(404, {"error": "neznáma cesta"})
            experiment_id = parts[0]
            if not _EXPERIMENT_ID.fullmatch(experiment_id):
                return self._send(404, {"error": "neznáma cesta"})
            origin = self.headers.get("Origin") or ""
            ext_id = origin[len("chrome-extension://"):] if origin.startswith("chrome-extension://") else None
            if not self._host_ok() or not ext_id or (allowed and ext_id not in allowed):
                return self._send(403, {"error": "uloženie prijímam len z povoleného Chrome rozšírenia"})
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                return self._send(415, {"error": "očakávam application/json"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY_BYTES:
                return self._send(413, {"error": "neplatná veľkosť dávky"})
            try:
                payload = json.loads(self.rfile.read(length))
            except ValueError as error:
                return self._send(400, {"error": f"neplatný JSON: {error}"})
            client = payload.get("client") if isinstance(payload, dict) else None
            instance = client.get("instance") if isinstance(client, dict) else None
            if not isinstance(instance, str) or not instance:
                return self._send(400, {"error": "chýba client.instance"})
            try:
                result = receiver.save_experiment(experiment_id, instance, mode)
            except KeyError:
                return self._send(404, {"error": "neznámy experiment"})
            except PermissionError:
                return self._send(403, {"error": "experiment patrí inej inštancii rozšírenia"})
            except OSError as error:
                return self._send(500, {"error": f"uloženie zlyhalo: {error}"})
            return self._send(200, result)

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "nepovolený Host"})
            parsed = urlsplit(self.path)
            path = parsed.path
            if path.startswith("/odds/v1/"):
                query = {key: values[0] for key, values in
                         parse_qs(parsed.query, keep_blank_values=True).items() if values}
                status, body = export.respond(path, query)
                return self._send(status, body)
            if path == "/status":
                return self._send(200, receiver.status())
            if path == "/snapshot":
                return self._send(200, receiver.snapshot_json())
            if path == "/live/snapshot":
                values = parse_qs(parsed.query, keep_blank_values=True).get("tab_id")
                if (values is None or len(values) != 1 or not values[0].isascii()
                        or not values[0].isdecimal()):
                    return self._send(400, {"error": "tab_id musí byť jedno kladné celé číslo"})
                try:
                    tab_id = int(values[0])
                except ValueError:
                    return self._send(400, {"error": "tab_id je príliš veľké celé číslo"})
                if tab_id <= 0:
                    return self._send(400, {"error": "tab_id musí byť kladné"})
                return self._send(200, receiver.live_json(tab_id))
            for mode, prefix in _EXPERIMENT_PREFIXES.items():
                if path.startswith(prefix):
                    return self._experiment_get(path, mode)
            if path == "/prematch/snapshot":
                values = parse_qs(parsed.query, keep_blank_values=True).get("tab_id")
                if values is not None and (len(values) != 1 or not values[0].isascii() or not values[0].isdecimal()):
                    return self._send(400, {"error": "tab_id musí byť jedno nezáporné celé číslo"})
                try:
                    tab_id = int(values[0]) if values is not None else None
                except ValueError:
                    return self._send(400, {"error": "tab_id je príliš veľké celé číslo"})
                return self._send(200, receiver.prematch_json(tab_id=tab_id))
            if path == "/catalog":
                return self._send(200, receiver.catalog_json())
            if path == "/prematch":
                return self._send(200, PREMATCH_PAGE.encode(), "text/html; charset=utf-8")
            if path == "/":
                return self._send(200, render_html(receiver.status()).encode(), "text/html; charset=utf-8")
            if path == "/odds":
                return self._send(200, ODDS_PAGE.encode(), "text/html; charset=utf-8")
            self._send(404, {"error": "neznáma cesta"})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            for mode, prefix in _EXPERIMENT_PREFIXES.items():
                if path.startswith(prefix):
                    return self._experiment_save(path, mode)
            if path not in ("/ingest", "/ingest-measure"):
                return self._send(404, {"error": "neznáma cesta"})
            origin = self.headers.get("Origin") or ""
            ext_id = origin[len("chrome-extension://"):] if origin.startswith("chrome-extension://") else None
            if not self._host_ok() or not ext_id or (allowed and ext_id not in allowed):
                return self._send(403, {"error": "dáta prijímam len z povoleného Chrome rozšírenia"})
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                return self._send(415, {"error": "očakávam application/json"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY_BYTES:
                return self._send(413, {"error": "neplatná veľkosť dávky"})
            try:
                payload = json.loads(self.rfile.read(length))
                resp = receiver.accept(payload) if path == "/ingest" else receiver.accept_measure(payload)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            self._send(200, resp)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    from .hub import FeedReceiver

    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.receiver",
                                 description="Lokálny receiver Tipsport LIVE a predzápasových snímok.")
    ap.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost"])
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--extension-id", action="append", default=[],
                    help="povolené ID rozšírenia z chrome://extensions (odporúčané; dá sa zopakovať)")
    ap.add_argument("--record", help="zapisovať prijaté (už filtrované) správy do JSONL na analýzu")
    ap.add_argument("--status-every", type=float, default=10.0, help="ako často vypísať stav (s)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Receiver vyrába LIVE zdroj Tipsportu: druhý producent na tomto stroji skončí tu, ešte pred portom.
    locks.hold("TipsportSK", "live")
    receiver = FeedReceiver(record_path=args.record)
    receiver.start()
    server = make_server(receiver, args.host, args.port, set(args.extension_id))
    threading.Thread(target=server.serve_forever, name="receiver-http", daemon=True).start()
    log.info("Tipsport receiver: http://%s:%d/ (stav), ID %s%s", args.host, args.port, receiver.receiver_id,
             "" if args.extension_id else " – tip: --extension-id obmedzí príjem na jedno rozšírenie")
    try:
        while True:
            time.sleep(args.status_every)
            log.info(status_line(receiver.status()))
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        receiver.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
