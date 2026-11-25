"""Generická prevádzková kontrola inšpektora: JSON statusové koncové body (--ops) a host monitor (--host-status).

Inšpektor sám nič nezbera – len číta stavové JSONy, ktoré už hlásia bežiace procesy (napr. brána
`surebet-collector-status/1` na `GET /api/status`), v pozadí s časovým limitom, takže UI nikdy neblokuje.
Iný JSON endpoint sa zobrazí genericky (celé telo + dosiahnuteľnosť), bez znalosti jeho schémy.
Súbor host monitora (`surebet-host-status/1`) sa číta pri každom pohľade: malý, pomaly sa mení a čerstvý
súbor je vždy lepší než vyrovnávacia pamäť.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import requests

log = logging.getLogger("surebet.inspector")
GATEWAY_SCHEMA = "surebet-collector-status/1"
HOST_SCHEMA = "surebet-host-status/1"
POLL_SEC = 15.0


def parse_ops(pairs: list[str]) -> list[tuple[str, str]]:
    """`--ops NAME=URL` (opakovateľné) -> [(name, url)]."""
    out = []
    for p in pairs or []:
        name, sep, url = p.partition("=")
        name, url = name.strip(), url.strip()
        if not sep or not name or not url:
            raise SystemExit(f"--ops {p!r}: očakávané MENO=URL")
        out.append((name, url))
    return out


def redact_url(url: str) -> str:
    """Bez prihlasovacích údajov a query: tie môžu niesť token a idú do API aj logov. Cesta ostáva."""
    try:
        p = urlsplit(url)
    except ValueError:
        return "?"
    return urlunsplit((p.scheme, p.netloc.rsplit("@", 1)[-1], p.path, "", ""))


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def summarize(body) -> dict:
    """Generický súhrn tela statusového JSONu; schému `surebet-collector-status/1` rozoberie do
    automatov a stránok, iný JSON vráti len ako celok (bez znalosti schémy)."""
    out: dict = {"schema": body.get("schema") if isinstance(body, dict) else None, "raw": body}
    if not isinstance(body, dict) or body.get("schema") != GATEWAY_SCHEMA:
        return out
    out.update({"role": body.get("role"), "at": body.get("at"), "started_at": body.get("started_at")})
    automats = {}
    for name, a in (body.get("automats") or {}).items():
        if not isinstance(a, dict):
            continue
        automats[str(name)] = {"last_contact_at": _num(a.get("last_contact_at")),
                               "last_upload_at": _num(a.get("last_upload_at")),
                               "uploads": a.get("uploads"), "items": a.get("items"),
                               "heartbeat": a.get("heartbeat") or {}, "version": a.get("version")}
    sites = {}
    for name, s in (body.get("sites") or {}).items():
        if not isinstance(s, dict):
            continue
        src = s.get("source") or {}
        sites[str(name)] = {"bookmaker": s.get("bookmaker"), "state": s.get("state"),
                            "reason": s.get("reason"), "since": _num(s.get("since")),
                            "accepted": s.get("accepted"), "rejected": s.get("rejected") or {},
                            "last_accept_at": _num(s.get("last_accept_at")),
                            "collector_state": s.get("collector_state") or {},
                            "collector_state_at": _num(s.get("collector_state_at")),
                            "source": {"name": src.get("name"), "usable": bool(src.get("usable")),
                                       "state": src.get("state"), "reasons": list(src.get("reasons") or []),
                                       "age": _num(src.get("age")), "fixtures": src.get("fixtures") or 0,
                                       "markets": src.get("markets") or 0, "selections": src.get("selections") or 0},
                            "package": s.get("package") or {}}
    out.update({"automats": automats, "sites": sites,
                "telemetry": body.get("telemetry") or {}, "unrouted": body.get("unrouted") or {}})
    return out


def read_host(path: str | None, now: float | None = None) -> dict:
    """Súbor host monitora. Chýbajúci/poškodený súbor = čitateľná chyba, nie výnimka."""
    if not path:
        return {"configured": False, "path": None, "host": None, "error": None}
    try:
        with open(path, encoding="utf-8") as f:
            body = json.load(f)
    except (OSError, ValueError) as e:
        return {"configured": True, "path": path, "host": None, "error": f"{type(e).__name__}: {e}"}
    if not isinstance(body, dict) or body.get("schema") != HOST_SCHEMA:
        return {"configured": True, "path": path, "host": None,
                "error": f"očakávaná schéma {HOST_SCHEMA}"}
    return {"configured": True, "path": path, "host": body, "error": None}


class OpsMonitor:
    """Poller stavových endpointov v pozadí (HTTP volania nikdy na vlakne UI)."""

    def __init__(self, ops: list[tuple[str, str]], host_status: str | None = None, clock: Callable = time.time,
                 timeout: float = 5.0, poll_sec: float = POLL_SEC, http_get=None):
        self.ops = list(ops)
        self.host_status = host_status
        self._clock, self.timeout, self.poll_sec = clock, timeout, poll_sec
        self._http_get = http_get
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        # prvé čítanie až vo vlákne: nedostupný status endpoint nesmie zdržať štart inšpektora
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, daemon=True, name="inspector-ops")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _fetch(self, url: str):
        if self._http_get is not None:
            return self._http_get(url, self.timeout)
        r = requests.get(url, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def poll_once(self) -> None:
        for name, url in self.ops:
            at = self._clock()
            shown = redact_url(url)         # token v URL sa nesmie dostať do API ani logov
            try:
                body = self._fetch(url)
                if not isinstance(body, dict):
                    raise ValueError("status: očakávaný JSON objekt")
                row = {"name": name, "url": shown, "reachable": True, "error": None,
                       "last_ok": at, "last_fetch_at": at, "summary": summarize(body)}
            except Exception as e:  # noqa: BLE001 – výpadok statusu nikdy nesmie zastaviť inšpektora
                err = f"{type(e).__name__}: {e}".replace(url, shown)   # knižnica URL často zopakuje v chybe
                log.warning("ops %s (%s): %s", name, shown, err)
                row = {"name": name, "url": shown, "reachable": False, "error": err,
                       "last_ok": self._rows.get(name, {}).get("last_ok"),
                       "last_fetch_at": at, "summary": None}
            with self._lock:
                self._rows[name] = row

    def _loop(self) -> None:
        self.poll_once()                       # prvý stav hneď, ale na pozadí (štart inšpektora nečaká)
        while not self._stop.wait(self.poll_sec):
            self.poll_once()

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [self._rows.get(name) or {"name": name, "url": redact_url(url), "reachable": None,
                                             "error": None, "last_ok": None,
                                             "last_fetch_at": None, "summary": None}
                    for name, url in self.ops]

    def host(self) -> dict:
        return read_host(self.host_status)
