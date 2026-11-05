"""Lokálny receiver živých Tipsport dát z Chrome rozšírenia (chrome.debugger, iba čítanie).

python -m surebet.tipsport_feed.receiver [--port 8765] [--extension-id ID] [--record capture.jsonl]

Rozšírenie posiela POST /ingest dávky {"protocol": 1, "client": {...}, "messages": [...]}; každá správa
má poradové číslo seq, typ a čas prijatia v prehliadači (at, unix s):
  rest       REST odpoveď endpoint entities / odds / catalog (telo JSON) alebo chybový HTTP status
  ws_event   textový Socket.IO rámec 42/... s udalosťou LE, LMEG alebo LEDC (iné udalosti neposiela)
  attached, detached, page_load, ws_open, ws_closed, ws_error, ws_handshake, ws_ping, ws_ns,
  ws_ns_closed, heartbeat   stav karty a spojenia bez obsahu
Chýbajúce seq = stratené správy = celý stav stale.

GET /status (JSON), GET /snapshot (normalizované kurzy pre scanner), GET / (prehľad v prehliadači).
Počúva len na 127.0.0.1; /ingest prijme len Origin chrome-extension://, nie webové stránky.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import queue
import secrets
import threading
import time
from collections import Counter, deque
from dataclasses import asdict, replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator

from .feed import TipsportFeed
from .models import FeedMessage, SnapshotBundle, SnapshotMessage, TransportEvent, UpdateResult
from .source import follow, parse_socketio_frame

log = logging.getLogger(__name__)

PROTOCOL = 1
DEFAULT_PORT = 8765
CONTACT_TIMEOUT_SEC = 15.0           # rozšírenie posiela heartbeat každých 5 s
DEFAULT_PING_INTERVAL_SEC = 25.0     # Engine.IO handshake v zázname: pingInterval 25000, pingTimeout 20000
DEFAULT_PING_TIMEOUT_SEC = 20.0
MAX_BODY_BYTES = 32 * 1024 * 1024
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
    return line + (" | " + "; ".join(st["reasons"]) if st["reasons"] else "")


def render_html(st: dict) -> str:
    color = {CONNECTED: "#1a7f37", STALE: "#b26a00", DISCONNECTED: "#c62828"}[st["status"]]
    lost = ", ".join(f"{x['stream']} {x['from']}–{x['to']}" for x in st["lost_versions"]) or "žiadne"
    rows = [("Stav", f'<b style="color:{color}">{st["status"]}</b>'),
            ("Dôvody", "<br>".join(map(html.escape, st["reasons"])) or "–"),
            ("Sledované zápasy", st["matches"]), ("Stávkové príležitosti", st["selections"]),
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
    body = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    return ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2">'
            "<title>Tipsport live receiver</title><style>body{font:14px system-ui;margin:2em}"
            "th{text-align:left;padding:4px 16px 4px 0;vertical-align:top}td{padding:4px 0}</style>"
            f'<h1>Tipsport live receiver</h1><p><a href="/odds">Kurzy naživo</a> · <a href="/status">JSON</a></p>'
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


def make_server(receiver: LiveReceiver, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                extension_ids: set[str] | None = None) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("receiver smie počúvať len na 127.0.0.1")
    allowed = set(extension_ids or ())

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-tipsport-receiver"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("HTTP " + fmt, *args)

        def _send(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            # ochrana pred DNS rebinding: stránka z cudzej domény nemôže čítať ani posielať
            p = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "nepovolený Host"})
            path = self.path.split("?", 1)[0]
            if path == "/status":
                return self._send(200, receiver.status())
            if path == "/snapshot":
                return self._send(200, receiver.snapshot_json())
            if path == "/":
                return self._send(200, render_html(receiver.status()).encode(), "text/html; charset=utf-8")
            if path == "/odds":
                return self._send(200, ODDS_PAGE.encode(), "text/html; charset=utf-8")
            self._send(404, {"error": "neznáma cesta"})

        def do_POST(self) -> None:
            if self.path != "/ingest":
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
                resp = receiver.accept(json.loads(self.rfile.read(length)))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            self._send(200, resp)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.receiver",
                                 description="Lokálny receiver Tipsport LIVE dát z Chrome rozšírenia.")
    ap.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost"])
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--extension-id", action="append", default=[],
                    help="povolené ID rozšírenia z chrome://extensions (odporúčané; dá sa zopakovať)")
    ap.add_argument("--record", help="zapisovať prijaté (už filtrované) správy do JSONL na analýzu")
    ap.add_argument("--status-every", type=float, default=10.0, help="ako často vypísať stav (s)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    receiver = LiveReceiver(record_path=args.record)
    receiver.start()
    server = make_server(receiver, args.host, args.port, set(args.extension_id))
    threading.Thread(target=server.serve_forever, name="receiver-http", daemon=True).start()
    log.info("Tipsport live receiver: http://%s:%d/ (stav), ID %s%s", args.host, args.port, receiver.receiver_id,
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
