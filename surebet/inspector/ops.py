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
import os
import threading
import time
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import requests

from .quality import native_inputs
from . import bandwidth
from . import rates as rate_metrics

log = logging.getLogger("surebet.inspector")
GATEWAY_SCHEMA = "surebet-collector-status/1"
HOST_SCHEMA = "surebet-host-status/1"
POLL_SEC = 15.0
MAX_STATUS_BYTES = 8 * 2**20        # strop čítania lokálneho stavu producenta; väčší súbor = čitateľná chyba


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


def parse_ops_files(pairs: list[str]) -> list[tuple[str, str]]:
    """`--ops-file NAME=PATH` (opakovateľné) -> [(name, path)]; lokálny JSON stav producenta."""
    out = []
    for p in pairs or []:
        name, sep, path = p.partition("=")
        name, path = name.strip(), path.strip()
        if not sep or not name or not path:
            raise SystemExit(f"--ops-file {p!r}: očakávané MENO=SÚBOR")
        out.append((name, path))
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
    aux = {}
    for name, a in (body.get("aux") or {}).items():
        if not isinstance(a, dict):
            continue
        aux[str(name)] = {"parent": a.get("parent"), "state": a.get("state"), "reason": a.get("reason"),
                          "since": _num(a.get("since")), "contact_at": _num(a.get("contact_at")),
                          "items": a.get("items"), "rejected": a.get("rejected") or {},
                          "collector_state": a.get("collector_state") or {},
                          "collector_state_at": _num(a.get("collector_state_at")),
                          "traffic": a.get("traffic") or {}}
    for name, s in (body.get("sites") or {}).items():
        if not isinstance(s, dict):
            continue
        src = s.get("source") or {}
        sites[str(name)] = {"bookmaker": s.get("bookmaker"), "state": s.get("state"),
                            "reason": s.get("reason"), "since": _num(s.get("since")),
                            "accepted": s.get("accepted"), "rejected": s.get("rejected") or {},
                            "last_accept_at": _num(s.get("last_accept_at")),
                            "collector_state": s.get("collector_state") or {},
                            "lifecycle": s.get("lifecycle"),
                            "collector_state_at": _num(s.get("collector_state_at")),
                            "source": {"name": src.get("name"), "usable": bool(src.get("usable")),
                                       "state": src.get("state"), "reasons": list(src.get("reasons") or []),
                                       "age": _num(src.get("age")), "fixtures": src.get("fixtures"),
                                       "markets": src.get("markets"), "selections": src.get("selections")},
                            "package": s.get("package") or {}, "traffic": s.get("traffic") or {}}
    bp = body.get("broken_pipe")
    if bp is None:
        bp = body.get("refresh_disconnects")
    out.update({"automats": automats, "sites": sites, "aux": aux,
                "telemetry": body.get("telemetry") or {}, "unrouted": body.get("unrouted") or {},
                "broken_pipe": int(bp) if isinstance(bp, int) and not isinstance(bp, bool) and bp >= 0 else None})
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


def _adapter_review_rows(body: dict, name: str) -> list:
    """`market_review`/`review_evidence` adaptéra z `ingest_status.json` (runtime kontajner
    `bookmakers.<key>.adapter` alebo priamy status adaptéra). Ohraničené na 25 riadkov – sync
    do Review Queue ich číta z `summary.adapter_review`; bez tohto výberu by sanitizácia
    stavového súboru dôkazy potichu zahodila."""
    def pick(container) -> list:
        if not isinstance(container, dict):
            return []
        rows = container.get("market_review") or container.get("review_evidence")
        return [r for r in rows[:25] if isinstance(r, dict)] if isinstance(rows, list) else []

    books = body.get("bookmakers")
    if isinstance(books, dict):
        data = books.get(name)
        if not isinstance(data, dict) and len(books) == 1:
            data = next(iter(books.values()))
        if isinstance(data, dict):
            rows = pick(data.get("adapter")) or pick(data)
            if rows:
                return rows
    return pick(body.get("adapter")) or pick(body)


class OpsMonitor:
    """Poller stavových endpointov a lokálnych stavových súborov v pozadí (HTTP volania nikdy na vlakne UI;
    súbory majú vlastné vlákno, takže pomalý HTTP status neposúva ich čerstvosť)."""

    def __init__(self, ops: list[tuple[str, str]], host_status: str | None = None, clock: Callable = time.time,
                 timeout: float = 5.0, poll_sec: float = POLL_SEC, http_get=None,
                 ops_files: list[tuple[str, str]] | None = None):
        self.ops = list(ops)
        self.ops_files = list(ops_files or [])
        names = [n for n, _ in self.ops] + [n for n, _ in self.ops_files]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"ops a ops-file majú rovnaké meno: {', '.join(dupes)}")
        self.host_status = host_status
        self._clock, self.timeout, self.poll_sec = clock, timeout, poll_sec
        self._http_get = http_get
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._files_thread: threading.Thread | None = None

    def start(self) -> None:
        # prvé čítanie až vo vlákne: nedostupný status endpoint nesmie zdržať štart inšpektora.
        # Súbory majú vlastné vlákno, takže pomalé/visiace HTTP statusy neposúvajú ich čerstvosť.
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop_http, daemon=True, name="inspector-ops")
            self._thread.start()
        if self._files_thread is None or not self._files_thread.is_alive():
            self._files_thread = threading.Thread(target=self._loop_files, daemon=True, name="inspector-ops-files")
            self._files_thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _fetch(self, url: str):
        if self._http_get is not None:
            return self._http_get(url, self.timeout)
        r = requests.get(url, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _canonical(name: str) -> str | None:
        """Technické meno producenta (`fortuna`) alebo kanonická stávkovka -> kanonické ID z registra."""
        try:
            from ..ingestion import registry
            for key, info in registry.infos().items():
                if str(name).casefold() in (key.casefold(), info.bookmaker.casefold()):
                    return info.bookmaker
        except Exception:  # noqa: BLE001 – chýbajúci register nesmie zhodiť monitoring
            log.exception("ops-file %s: register stávkoviek sa nedá načítať", name)
        return None


    def _status_file(self, name: str, path: str, at: float) -> None:
        """Lokálny stav producenta: do API idú len sanitizované metriky, nie surové telo."""
        try:
            mtime = os.stat(path).st_mtime        # pred čítaním: čas pozorovania nikdy nepreskočí obsah
            with open(path, "rb") as f:
                raw = f.read(MAX_STATUS_BYTES + 1)
            if len(raw) > MAX_STATUS_BYTES:
                raise ValueError(f"súbor je väčší než {MAX_STATUS_BYTES} B")
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("očakávaný JSON objekt")
            entries, cut = rate_metrics.native(body, name, at, mtime)
            canonical = self._canonical(name)
            for e in entries:                     # chýbajúce ID v stave -> kanonické z registra, nič sa nevymýšľa
                if not e.get("bookmaker"):
                    e["bookmaker"] = canonical
            collection = native_inputs(body, name, _num(body.get("updated")) or mtime)
            summary = {"rates": entries, "truncated": cut}
            if collection:
                summary.update(collection=collection, bookmaker=canonical)
            if lanes := bandwidth.native(body, name):
                summary["traffic"] = {"bookmaker": canonical, "lanes": lanes}
            review = _adapter_review_rows(body, name)
            if review:
                summary["adapter_review"] = review     # dôkazy neklasifikovaných trhov pre Review Queue
            row = {"name": name, "url": path, "reachable": True, "error": None, "last_ok": at,
                   "last_fetch_at": at, "summary": summary}
        except FileNotFoundError as e:          # zámerne zastavený/nespustený producent: očakávaný stav, bez varovania
            row = {"name": name, "url": path, "reachable": False, "error": f"FileNotFoundError: {e}",
                   "last_ok": self._rows.get(name, {}).get("last_ok"), "last_fetch_at": at, "summary": None}
        except Exception as e:  # noqa: BLE001 – chýbajúci stav nesmie zastaviť inšpektora
            err = f"{type(e).__name__}: {e}"
            log.warning("ops-file %s (%s): %s", name, path, err)
            row = {"name": name, "url": path, "reachable": False, "error": err,
                   "last_ok": self._rows.get(name, {}).get("last_ok"), "last_fetch_at": at, "summary": None}
        with self._lock:
            self._rows[name] = row

    def poll_once(self) -> None:
        self._poll_files()                     # lokálne súbory nikdy nečakajú na (možno pomalé) HTTP statusy
        self._poll_http()

    def _poll_http(self) -> None:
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

    def _poll_files(self) -> None:
        for name, path in self.ops_files:
            self._status_file(name, path, self._clock())

    def _loop_http(self) -> None:
        self._poll_http()                      # prvý stav hneď, ale na pozadí (štart inšpektora nečaká)
        while not self._stop.wait(self.poll_sec):
            self._poll_http()

    def _loop_files(self) -> None:
        self._poll_files()
        while not self._stop.wait(self.poll_sec):
            self._poll_files()

    def snapshot(self) -> list[dict]:
        with self._lock:
            rows = [self._rows.get(name) or {"name": name, "url": redact_url(url), "reachable": None,
                                             "error": None, "last_ok": None,
                                             "last_fetch_at": None, "summary": None}
                    for name, url in self.ops]
            rows += [self._rows.get(name) or {"name": name, "url": path, "reachable": None,
                                              "error": None, "last_ok": None,
                                              "last_fetch_at": None, "summary": None}
                     for name, path in self.ops_files]
            return rows

    def host(self) -> dict:
        return read_host(self.host_status)
