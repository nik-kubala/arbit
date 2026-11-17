"""Receiver Fortuna feedu: jediný bezpečný ingest protokolu 2 (rozšírenie -> hub).

Spúšťa ho priamo validačná Flask aplikácia (surebet/fortuna_validation): tá vlastní token,
presný chrome-extension Origin, receiver epoch aj jediný localhost frontend na 127.0.0.1:8768.
Tento modul je jadro: sanitizuje dávky, drží hub, vydáva ACK a voliteľne zapisuje sanitizovaný
JSONL záznam pre offline prehratie (``python -m surebet.fortuna_feed --record ...``).
Standalone HTML server na 8769 už neexistuje – nič druhé sa neobsluhuje.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .hub import PROTOCOL, FeedHub

_SENSITIVE_HEADERS = frozenset({"login", "passcode", "authorization", "cookie", "set-cookie",
                                "token", "session", "jsessionid", "user-name", "heart-beat"})

# Polia, ktoré sa z jednotlivých typov správ ukladajú (všetko ostatné sa zahodí – žiadne
# citlivé hlavičky, telá chýb ani neznáme polia sa neprenášajú do stavu ani do záznamu).
_FIELDS = {
    "attached": ("path",),
    "detached": ("path",),
    "rest": ("url_path", "request_id", "request_started_at", "request_finished_at", "status",
             "body", "fixture_ids"),
    "links": ("hrefs",),
    "ws_open": ("socket",),
    "ws_connected": ("socket",),
    "ws_subscribe": ("socket", "subscription_id", "destination"),
    "ws_unsubscribe": ("socket", "subscription_id", "destination"),
    "ws_frame": ("socket", "direction", "data"),
    "ws_heartbeat": ("socket",),
    "ws_closed": ("socket", "code"),
    "ws_error": ("socket", "code", "status"),
    "rest_error": ("url_path", "request_id", "status", "code"),
    "capture_error": ("url_path", "request_id", "status", "code", "socket"),
    "capture_gap": ("code", "count"),
    "overflow": ("code", "count"),
    "scheduler": ("stats", "owned_tabs"),
}


def _time(value: Any) -> float | None:
    """UNIX čas z JSON hodnoty; čokoľvek iné -> None (nič sa nevymýšľa)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _scrub_frame(text: str) -> str:
    """Odstráni citlivé STOMP hlavičky z jedného rámca; MESSAGE telá ostávajú celé.

    CONNECT/STOMP rám nesie login/passcode, preto sa neukladá vôbec; ERROR rám stratí telo.
    """
    if not isinstance(text, str) or not text:
        return text
    if not text.strip("\x00\r\n"):
        return text                              # heartbeat
    head, separator, body = text.partition("\n\n")
    lines = head.split("\n")
    command = lines[0].strip() if lines else ""
    if command in ("CONNECT", "STOMP"):
        return ""
    kept = []
    for line in lines:
        name = line.split(":", 1)[0].strip().lower() if ":" in line else line.strip().lower()
        if name in _SENSITIVE_HEADERS:
            continue
        kept.append(line)
    if command == "ERROR":
        return "\n".join(kept) + "\n\n\x00"
    return "\n".join(kept) + (("\n\n" + body) if separator else "")


def _scrub_stomp(data: Any) -> Any:
    """SockJS/STOMP obálka -> tá istá obálka bez citlivých hlavičiek (alebo pôvodná hodnota)."""
    if not isinstance(data, str) or not data:
        return data
    prefix = ""
    payload = data
    if data[0] in ("a", "m"):
        prefix, payload = data[0], data[1:]
    if not payload.startswith("["):
        return data
    try:
        frames = json.loads(payload)
    except ValueError:
        return data
    if not isinstance(frames, list) or not all(isinstance(item, str) for item in frames):
        return data
    cleaned = [_scrub_frame(item) for item in frames]
    if cleaned == frames:
        return data
    return prefix + json.dumps(cleaned, ensure_ascii=False)


class Receiver:
    """Jadro receivera: hub + sanitizovaný záznam; RLock chráni ingest aj čítanie stavu."""

    def __init__(self, clock: Callable[[], float] = time.time, stale_after: float = 25.0,
                 record: Path | None = None):
        self.hub = FeedHub(clock=clock, stale_after=stale_after)
        self.record = Path(record) if record is not None else None
        self._lock = threading.RLock()
        self.started = clock()
        self.ingests = 0
        self.receiver_epoch: str | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ ingest
    def ingest(self, payload: Any) -> dict:
        """Prijme dávku protokolu 2; vráti ACK s väzbou na presnú identitu zdroja."""
        with self._lock:
            envelope = self._envelope(payload)
            ack = self.hub.ingest(envelope["source"], envelope["messages"])
            self.ingests += 1
            batch = self.hub.last_batch or {}
            if self.record is not None:
                self._append(envelope)
            source = envelope["source"]
            return {"protocol": PROTOCOL, "receiver_epoch": self.receiver_epoch,
                    "client_instance": source["client_instance"], "run_id": source["run_id"],
                    "tab_id": source["tab_id"], "generation": source["generation"],
                    "ack": ack, "contiguous": batch.get("contiguous", ack),
                    "received": batch.get("received", ack),
                    "status": batch.get("status", "ok"), "reason": batch.get("reason"),
                    "ended": bool(batch.get("ended")), "revision": self.hub.revision}

    def _envelope(self, payload: Any) -> dict:
        if not isinstance(payload, dict) or payload.get("protocol") != PROTOCOL:
            given = payload.get("protocol") if isinstance(payload, dict) else None
            self.last_error = f"nepodporovaný protokol {given!r}"
            raise ValueError(f"nepodporovaný protokol {given!r} (očakávam {PROTOCOL})")
        epoch = payload.get("receiver_epoch")
        if not isinstance(epoch, str) or not epoch:
            self.last_error = "chýba receiver_epoch"
            raise ValueError("receiver_epoch musí byť neprázdny reťazec")
        if self.receiver_epoch is None:
            self.receiver_epoch = epoch
        elif epoch != self.receiver_epoch:
            self.last_error = "zmena receiver epoch"
            raise ValueError("receiver epoch sa v tomto receiveri nesmie zmeniť")
        client = payload.get("client")
        instance = client.get("instance_id") if isinstance(client, dict) else None
        if not isinstance(instance, str) or not instance:
            raise ValueError("client.instance_id musí byť neprázdny reťazec")
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id musí byť neprázdny reťazec")
        source = payload.get("source")
        if not isinstance(source, dict):
            raise ValueError("source musí byť objekt")
        tab = source.get("tab_id")
        generation = source.get("generation")
        if isinstance(tab, bool) or not isinstance(tab, int):
            raise ValueError("source.tab_id musí byť int")
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise ValueError("source.generation musí byť int")
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise ValueError("messages musí byť zoznam")
        path = source.get("path")
        clean_source = {"client_instance": instance, "run_id": run_id, "tab_id": tab,
                        "generation": generation,
                        "path": path if isinstance(path, str) and path else None}
        return {"protocol": PROTOCOL, "receiver_epoch": epoch,
                "client": {"instance_id": instance}, "run_id": run_id, "source": clean_source,
                "messages": [self._message(item) for item in messages]}

    def _message(self, message: Any) -> dict:
        if not isinstance(message, dict):
            raise ValueError("správa musí byť objekt")
        seq = message.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ValueError("message.seq musí byť celé číslo")
        kind = message.get("type")
        if not isinstance(kind, str) or not kind or len(kind) > 40:
            raise ValueError("message.type musí byť krátky neprázdny reťazec")
        clean: dict = {"seq": seq, "type": kind, "at": _time(message.get("at"))}
        for field in _FIELDS.get(kind, ()):
            if field in message:
                clean[field] = self._field(field, message[field])
        return clean

    @staticmethod
    def _field(field: str, value: Any) -> Any:
        if field == "data":
            return _scrub_stomp(value)
        if field == "body":
            return value                       # telo verejnej odpovede sa nesmie skracovať
        if field == "hrefs":
            items = value if isinstance(value, list) else []
            return [item for item in items if isinstance(item, str)][:2000]
        if field == "fixture_ids":
            items = value if isinstance(value, list) else []
            return [item for item in items if isinstance(item, str)][:200]
        if field == "owned_tabs":
            items = value if isinstance(value, list) else []
            return [item for item in items if isinstance(item, dict)][:64]
        if field == "stats":
            return dict(value) if isinstance(value, dict) else {}
        if field == "socket":
            if isinstance(value, bool):
                return None
            return value if isinstance(value, (str, int)) else None
        if field == "direction":
            return value if value in ("sent", "received") else "received"
        if field == "status":
            return value if isinstance(value, int) and not isinstance(value, bool) else None
        if field in ("request_started_at", "request_finished_at"):
            return _time(value)
        if field == "count":
            return value if isinstance(value, int) and not isinstance(value, bool) else None
        if field in ("path", "url_path", "request_id", "subscription_id", "destination", "code"):
            return value if isinstance(value, str) else None
        return value if isinstance(value, (str, int, float, bool)) else None

    def _append(self, envelope: dict) -> None:
        """JSONL záznam: pripája sa (predošlé riadky ostávajú); ukladá sa sanitizovaná obálka."""
        path = self.record
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(envelope, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ čítanie
    def state(self) -> tuple[dict, list[dict]]:
        with self._lock:
            return self.hub.status(), self.hub.errors()
