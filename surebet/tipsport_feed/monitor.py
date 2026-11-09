"""Monitoring meracieho režimu kapacity: vzorky z /status a ps, dashboard s grafmi.

Spúšťa sa vedľa receivera počas merania:

    python -m surebet.tipsport_feed.monitor --phase "hadzaná, 50 hier" --out /tmp/meranie.jsonl

Každých --interval sekúnd (default 2 s) zapíše jednu vzorku: stav receivera (GET /status),
odvodené počítadlá merania a pamäť/CPU Chrome procesov (jeden `ps`). Vzorky idú do JSONL
(--out) a do ring bufferu (max 2000); na http://127.0.0.1:8767/ beží dashboard s canvas
grafmi (čistý JS, auto-refresh každé 2 s), dáta pre ne z GET /series.json.

Vzorkovanie pokračuje aj keď receiver neodpovedá (vzorka má null-hodnoty) a končí až
Ctrl+C. Monitor je iba na čítanie: okrem GET /status receiver nič neposiela a Tipsportu
sa sám nedotýka.
"""
from __future__ import annotations

import argparse
import collections
import http.client
import json
import logging
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_RECEIVER = "http://127.0.0.1:8765"
DEFAULT_PORT = 8767
DEFAULT_INTERVAL = 2.0
STATUS_TIMEOUT_SEC = 3.0
PS_TIMEOUT_SEC = 10.0
DEFAULT_CHROME_MATCH = ("Google Chrome",)
RECEIVER_PATTERN = "tipsport_feed.receiver"
MAX_SAMPLES = 2000
DEFAULT_SERIES_LIMIT = 600

BANNER_TEXT = ("POZASTAV TEST: zaznamenaj okolnosti (HTTP 403/429 / odmietnuté pripojenie) "
               "a zníž záťaž.")


# ---------------------------------------------------------------- čisté funkcie
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _int(value: Any, default: int | None = None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _num(value: Any, default: float | None = None) -> float | None:
    return float(value) if _is_number(value) else default


def _get(obj: Any, path: str) -> Any:
    """Hodnota na bodkovej ceste (napr. "socket.data_age"); None ak cesta neexistuje."""
    value = obj
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def parse_ps(text: str) -> list[dict]:
    """Riadky z `ps -axo pid=,rss=,pcpu=,command=` na slovníky; pokazené riadky sa preskakujú."""
    rows = []
    for line in text.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4:
            continue
        pid, rss, pcpu, command = fields
        try:
            pid_value, rss_value, pcpu_value = int(pid), int(rss), float(pcpu)
        except ValueError:
            continue
        command = command.strip()
        if not command:
            continue
        rows.append({"pid": pid_value, "rss_kb": rss_value, "pcpu": pcpu_value, "command": command})
    return rows


def chrome_totals(rows: list[dict], patterns) -> tuple[float | None, float | None]:
    """Súčty RSS (MB) a CPU (%) procesov, ktorých command obsahuje niektorý vzor; None bez zhody."""
    wanted = [pattern for pattern in (patterns or ()) if pattern]
    matched = [row for row in rows if any(pattern in (row.get("command") or "") for pattern in wanted)]
    if not matched:
        return None, None
    rss_kb = sum(row.get("rss_kb") or 0 for row in matched)
    cpu = sum(row.get("pcpu") or 0.0 for row in matched)
    return round(rss_kb / 1024, 1), round(cpu, 1)


def receiver_totals(rows: list[dict], pid: int | None = None) -> tuple[float | None, float | None, int | None]:
    """Súčty procesu receivera: podľa explicitného pid alebo podľa `tipsport_feed.receiver` v commande."""
    found = []
    for row in rows:
        if pid is not None:
            match = row.get("pid") == pid
        else:
            match = RECEIVER_PATTERN in (row.get("command") or "")
        if match:
            found.append(row)
    if not found:
        return None, None, None
    rss_kb = sum(row.get("rss_kb") or 0 for row in found)
    cpu = sum(row.get("pcpu") or 0.0 for row in found)
    return round(rss_kb / 1024, 1), round(cpu, 1), found[0].get("pid")


def collect_procs(rows: list[dict], patterns, receiver_pid: int | None) -> dict:
    """Prostriedky pre vzorku: Chrome súčty a receiver podľa pid alebo commandu."""
    chrome_ram, chrome_cpu = chrome_totals(rows, patterns)
    receiver_ram, receiver_cpu, _ = receiver_totals(rows, receiver_pid)
    return {"chrome_ram_mb": chrome_ram, "chrome_cpu_percent": chrome_cpu,
            "receiver_ram_mb": receiver_ram, "receiver_cpu_percent": receiver_cpu}


def sample_from_status(status: dict | None, error: str | None, phase: str,
                       procs: dict | None, t: float) -> dict:
    """Vzorka presne podľa JSONL schémy; `status` None = receiver nedostupný (null-hodnoty)."""
    procs_out = {key: None for key in
                 ("chrome_ram_mb", "chrome_cpu_percent", "receiver_ram_mb", "receiver_cpu_percent")}
    if isinstance(procs, dict):
        for key in procs_out:
            value = _num(procs.get(key))
            procs_out[key] = None if value is None else round(value, 1)
    if not isinstance(status, dict):
        message = error if isinstance(error, str) and error else "receiver nedostupný"
        return {"t": float(t), "phase": phase or "", "receiver": {"ok": False, "status": None},
                "metrics": None, "counters": None, "procs": procs_out, "receiver_error": message}

    state = status.get("status") if isinstance(status.get("status"), str) else None
    matches = _int(status.get("matches"), 0)
    loaded = _int(status.get("loaded_matches"))
    capacity = status.get("capacity")
    session = capacity.get("session") if isinstance(capacity, dict) else None
    if not isinstance(session, dict):
        session = None  # starý receiver bez meracieho režimu

    def session_int(path: str, default: int | None = None) -> int | None:
        value = _int(_get(session, path))
        return value if value is not None else default

    metrics = {
        "matches": matches,
        "loaded_matches": loaded,
        "selections": _int(status.get("selections"), 0),
        "available": _int(status.get("available_selections"), 0),
        "test_full": session_int("test_full"),
        "test_current": session_int("test_current"),
        "test_drift_missed": session_int("test_drift_missed"),
        "test_unknown_opps": session_int("test_unknown_opps"),
        "namespaces": session_int("namespaces_active", None),
        "rooms_with_observed_updates": session_int("rooms_with_observed_updates"),
        "update_age": _num(status.get("update_age")),
        "data_age": _num(_get(status, "socket.data_age")),
        "lost_versions": sum(max(0, gap["to"] - gap["from"] + 1)
                             for gap in status.get("lost_versions", [])
                             if isinstance(gap, dict) and isinstance(gap.get("from"), int)
                             and isinstance(gap.get("to"), int)),
        "errors": len(status["errors"]) if isinstance(status.get("errors"), list) else 0,
    }
    counters = {
        "updates_received": _int(status.get("updates_received"), 0),
        "joins": session_int("join_requested"),
        "uo": session_int("uo"),
        "lm": session_int("lm"),
        "frames_rx": session_int("frames_rx"),
        "ws_open": session_int("ws.open"),
        "ws_closed": session_int("ws.closed"),
        "ws_errors": session_int("ws.errors"),
        "ws_refused": session_int("ws.refused"),
        "http_403": session_int("http.403"),
        "http_429": session_int("http.429"),
        "measure_lost": session_int("measure_lost"),
    }
    return {"t": float(t), "phase": phase or "", "receiver": {"ok": True, "status": state},
            "metrics": metrics, "counters": counters, "procs": procs_out, "receiver_error": None}


def accel(base: dict | None, cur: dict | None, key: str, seconds: float | None = None) -> tuple[float | None, bool]:
    """Rýchlosť kumulatívneho počítadla medzi dvoma po sebe idúcimi vzorkami.

    `key` je bodková cesta k počítadlu vo vzorke (napr. "counters.uo"); čas sa berie
    z `t` oboch vzoriek alebo z explicitných `seconds`. Vráti (rýchlosť za sekundu,
    príznak resetu): pri poklese počítadla (reštart receivera) je rýchlosť 0.0
    a príznak True, pri chýbajúcich dátach (None, False).
    """
    if not isinstance(base, dict) or not isinstance(cur, dict):
        return None, False
    before, after = _get(base, key), _get(cur, key)
    if not _is_number(before) or not _is_number(after):
        return None, False
    if seconds is None:
        t0, t1 = base.get("t"), cur.get("t")
        if not _is_number(t0) or not _is_number(t1):
            return None, False
        seconds = t1 - t0
    if not _is_number(seconds) or seconds <= 0:
        return None, False
    delta = after - before
    if delta < 0:
        return 0.0, True
    return round(delta / seconds, 3), False


# ---------------------------------------------------------------- vzorkovanie
def fetch_status(receiver: str, timeout: float = STATUS_TIMEOUT_SEC) -> tuple[dict | None, str | None]:
    """GET {receiver}/status; vráti (JSON objekt, None) alebo (None, text chyby)."""
    url = receiver.rstrip("/") + "/status"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        return None, f"nedostupný ({exc})"
    try:
        status = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, f"neplatná odpoveď ({exc})"
    if not isinstance(status, dict):
        return None, "neplatná odpoveď (očakávam JSON objekt)"
    return status, None


def read_processes() -> list[dict]:
    """Jeden `ps -axo pid=,rss=,pcpu=,command=` (macOS/Linux); pri chybe prázdny zoznam."""
    try:
        result = subprocess.run(("ps", "-axo", "pid=,rss=,pcpu=,command="),
                                capture_output=True, text=True, timeout=PS_TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("ps sa nepodaril: %s", exc)
        return []
    return parse_ps(result.stdout or "")


class SeriesStore:
    """Ring buffer vzoriek pre dashboard; plní ho vzorkovacia slučka, číta HTTP server."""

    def __init__(self, maxlen: int = MAX_SAMPLES, phase: str = "") -> None:
        self._lock = threading.Lock()
        self._samples: collections.deque[dict] = collections.deque(maxlen=maxlen)
        self._phase = phase
        self._total = 0
        self._measure: bool | None = None
        self._down_streak = 0

    def add(self, sample: dict, measure_enabled: bool | None = None) -> None:
        with self._lock:
            self._samples.append(sample)
            self._total += 1
            if isinstance(measure_enabled, bool):
                self._measure = measure_enabled
            self._down_streak = 0 if sample["receiver"]["ok"] else self._down_streak + 1

    def total(self) -> int:
        with self._lock:
            return self._total

    def json(self, limit: int) -> dict:
        """Posledných `limit` vzoriek + stav pre hlavičku dashboardu."""
        with self._lock:
            samples = list(self._samples)[-limit:]
            measure = {True: "zapnutý", False: "vypnutý"}.get(self._measure, "neznámy")
            return {"phase": self._phase, "now": time.time(), "measure": measure,
                    "count": len(self._samples), "total": self._total,
                    "receiver_error_streak": self._down_streak, "samples": samples}


class Monitor:
    """Vzorkovacia slučka: receiver /status + ps procesy → vzorka → JSONL a ring buffer."""

    def __init__(self, receiver: str = DEFAULT_RECEIVER, phase: str = "", out: str | None = None,
                 patterns=None, receiver_pid: int | None = None, interval: float = DEFAULT_INTERVAL,
                 store: SeriesStore | None = None, clock=time.time) -> None:
        self.receiver = receiver
        self.phase = phase
        self.out = Path(out) if out else None
        self.patterns = list(patterns) if patterns else list(DEFAULT_CHROME_MATCH)
        self.receiver_pid = receiver_pid
        self.interval = max(0.2, float(interval))
        self.store = store if store is not None else SeriesStore(phase=phase)
        self.clock = clock
        self._prev: dict | None = None

    def collect(self) -> dict:
        """Jedna vzorka: /status, ps procesy, uloženie do bufferu a JSONL."""
        t = self.clock()
        status, error = fetch_status(self.receiver)
        procs = collect_procs(read_processes(), self.patterns, self.receiver_pid)
        sample = sample_from_status(status, error, self.phase, procs, t)
        enabled = _get(status, "capacity.enabled")
        self.store.add(sample, enabled if isinstance(enabled, bool) else None)
        self.write_sample(sample)
        self.log_sample(sample)
        self._prev = sample
        return sample

    def write_sample(self, sample: dict) -> None:
        if self.out is None:
            return
        parent = self.out.parent
        if parent and not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        with self.out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def log_sample(self, sample: dict) -> None:
        procs = sample["procs"]
        resources = (f"chrome {procs['chrome_ram_mb']} MB / {procs['chrome_cpu_percent']} %"
                     f" | receiver {procs['receiver_ram_mb']} MB / {procs['receiver_cpu_percent']} %")
        if not sample["receiver"]["ok"]:
            log.info("vzorka %d | receiver nedostupný: %s | %s",
                     self.store.total(), sample["receiver_error"], resources)
            return
        updates, updates_reset = accel(self._prev, sample, "counters.updates_received")
        uo, uo_reset = accel(self._prev, sample, "counters.uo")
        log.info("vzorka %d | %s | zápasy %s | updates/s %s%s | UO/s %s%s | %s",
                 self.store.total(), sample["receiver"]["status"], (sample["metrics"] or {}).get("matches"),
                 _fmt_speed(updates), " (reset)" if updates_reset else "",
                 _fmt_speed(uo), " (reset)" if uo_reset else "", resources)

    def run(self, port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> int:
        """Server s dashboardom + vzorkovanie, kým receiver beží; končí Ctrl+C."""
        server = make_server(self.store, host, port)
        threading.Thread(target=server.serve_forever, name="monitor-http", daemon=True).start()
        log.info("Monitoring kapacity: http://%s:%d/ | receiver %s | interval %.1f s",
                 host, port, self.receiver, self.interval)
        try:
            while True:
                try:
                    self.collect()
                except Exception:  # jedna zlá vzorka nesmie ukončiť meranie
                    log.exception("vzorkovanie zlyhalo")
                time.sleep(self.interval)
        except KeyboardInterrupt:
            log.info("Monitoring končí.")
        finally:
            server.shutdown()
            server.server_close()
        return 0


def _fmt_speed(value: float | None) -> str:
    return "–" if value is None else f"{value:.2f}"


# ---------------------------------------------------------------- HTTP server
def make_server(store: SeriesStore, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Dashboard a /series.json; počúva len na 127.0.0.1 a kontroluje Host (proti DNS rebindingu)."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("monitor smie počúvať len na 127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-tipsport-monitor"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("HTTP " + fmt, *args)

        def _send(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            # rovnaká ochrana ako v receiveri: stránka z cudzej domény nesmie čítať vzorky
            p = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "nepovolený Host"})
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/":
                return self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if parsed.path == "/series.json":
                limit = DEFAULT_SERIES_LIMIT
                values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("limit")
                if values is not None:
                    if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
                        return self._send(400, {"error": "limit musí byť jedno nezáporné celé číslo"})
                    try:
                        limit = int(values[0])
                    except ValueError:
                        return self._send(400, {"error": "limit je príliš veľké celé číslo"})
                limit = max(1, min(limit, MAX_SAMPLES))
                return self._send(200, store.json(limit))
            self._send(404, {"error": "neznáma cesta"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


# ---------------------------------------------------------------- dashboard
DASHBOARD_HTML = """<!doctype html><html lang="sk"><head><meta charset="utf-8">
<title>Monitoring kapacity Tipsport</title>
<style>
body { font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 16px; background: #f6f7f9; color: #202124; }
h1 { font-size: 18px; margin: 0 0 10px; }
h2 { font-size: 13px; margin: 0 0 6px; color: #3c4043; }
.bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
.pill { background: #fff; border: 1px solid #dadce0; border-radius: 999px; padding: 4px 12px; font-size: 12px; }
#status-pill.ok { background: #e6f4ea; border-color: #1a7f37; color: #1a7f37; font-weight: 600; }
#status-pill.stale { background: #fef7e0; border-color: #b26a00; color: #b26a00; font-weight: 600; }
#status-pill.bad { background: #fce8e6; border-color: #c62828; color: #c62828; font-weight: 600; }
#banner { display: none; background: #c62828; color: #fff; font-weight: 700; padding: 10px 14px; border-radius: 6px; margin: 0 0 10px; }
#banner.on { display: block; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(430px, 1fr)); gap: 12px; }
section { background: #fff; border: 1px solid #dadce0; border-radius: 8px; padding: 10px 12px; }
canvas { width: 100%; height: 170px; display: block; }
</style></head><body>
<h1>Monitoring kapacity Tipsport LIVE</h1>
<div class="bar">
  <span class="pill">fáza: <b id="phase">–</b></span>
  <span class="pill" id="status-pill">receiver: <b id="status">–</b></span>
  <span class="pill">merací režim: <b id="mode">neznámy</b></span>
  <span class="pill">vzorky: <b id="count">0</b> z <b id="total">0</b></span>
  <span class="pill">posledná vzorka: <b id="last">–</b></span>
</div>
<div id="banner">%%BANNER%%</div>
<div class="grid">
  <section><h2>LIVE zápasy a testovacie detaily</h2><canvas id="g-zapasy"></canvas></section>
  <section><h2>Odbery a miestnosti</h2><canvas id="g-odbery"></canvas></section>
  <section><h2>Rýchlosť (zmena počítadiel za sekundu)</h2><canvas id="g-rychlost"></canvas></section>
  <section><h2>Chyby (kumulatívne)</h2><canvas id="g-chyby"></canvas></section>
  <section><h2>Prostriedky – pamäť (MB)</h2><canvas id="g-prostriedky"></canvas></section>
  <section><h2>Prostriedky – CPU (%)</h2><canvas id="g-cpu"></canvas></section>
  <section><h2>Aktuálnosť (s)</h2><canvas id="g-aktualnost"></canvas></section>
</div>
<script>
"use strict";
const DEFS = {
  "g-zapasy": [["metrics.matches", "LIVE zápasy", "#2f6fed"], ["metrics.loaded_matches", "s cenovým trhom", "#1a7f37"],
               ["metrics.test_full", "test snímky", "#b26a00"], ["metrics.test_current", "test overené intervaly", "#c62828"]],
  "g-odbery": [["metrics.namespaces", "namespaces", "#2f6fed"],
               ["metrics.rooms_with_observed_updates", "miestnosti s aktualizáciami", "#1a7f37"],
               ["counters.joins", "joins (kumulatívne)", "#6a1b9a"]],
  "g-rychlost": [["@updates", "updates/s", "#2f6fed"], ["@uo", "UO/s", "#1a7f37"]],
  "g-chyby": [["counters.http_403", "HTTP 403", "#c62828"], ["counters.http_429", "HTTP 429", "#6a1b9a"],
              ["counters.ws_errors", "chyby WS", "#b26a00"], ["counters.ws_refused", "odmietnuté WS", "#00838f"],
              ["counters.measure_lost", "stratené merania", "#455a64"]],
  "g-prostriedky": [["procs.chrome_ram_mb", "Chrome RAM (MB)", "#2f6fed"],
                    ["procs.receiver_ram_mb", "receiver RAM (MB)", "#1a7f37"]],
  "g-cpu": [["procs.receiver_cpu_percent", "receiver CPU (%)", "#b26a00"], ["procs.chrome_cpu_percent", "Chrome CPU (%)", "#2f6fed"]],
  "g-aktualnost": [["metrics.update_age", "vek aktualizácie", "#2f6fed"],
                   ["metrics.data_age", "vek dát", "#1a7f37"]]
};
const SPEED_KEYS = { "@updates": "updates_received", "@uo": "uo" };
let lastSamples = [];

function get(sample, path) {
  let value = sample;
  for (const part of path.split(".")) {
    if (value === null || typeof value !== "object") return null;
    value = value[part];
  }
  return typeof value === "number" && isFinite(value) ? value : null;
}

function fmt(value) {
  if (!isFinite(value)) return "–";
  const a = Math.abs(value);
  return a >= 100 ? value.toFixed(0) : a >= 10 ? value.toFixed(1) : value.toFixed(2);
}

function point(samples, i, path, resets) {
  const key = SPEED_KEYS[path];
  if (!key) return get(samples[i], path);
  if (i === 0) return null;
  const a = get(samples[i - 1], "counters." + key);
  const b = get(samples[i], "counters." + key);
  const dt = samples[i].t - samples[i - 1].t;
  if (a === null || b === null || dt <= 0) return null;
  if (b < a) { resets.push(samples[i].t); return 0; }
  return (b - a) / dt;
}

function drawChart(canvas, defs, samples) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 400;
  const h = canvas.clientHeight || 170;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const padL = 44, padR = 8, padT = 26, padB = 18;
  if (!samples.length) {
    ctx.fillStyle = "#5f6368";
    ctx.font = "12px sans-serif";
    ctx.fillText("žiadne dáta", padL, h / 2);
    return;
  }
  const resets = [];
  const series = defs.map(([path, name, color]) => ({
    name, color, points: samples.map((_, i) => ({ t: samples[i].t, v: point(samples, i, path, resets) }))
  }));
  let vmin = Infinity, vmax = -Infinity;
  for (const s of series) {
    for (const p of s.points) {
      if (p.v !== null) { if (p.v < vmin) vmin = p.v; if (p.v > vmax) vmax = p.v; }
    }
  }
  if (vmin === Infinity) { vmin = 0; vmax = 1; }
  if (vmax - vmin < 1e-9) { vmin -= 1; vmax += 1; }
  else { const pad = (vmax - vmin) * 0.05; vmin -= pad; vmax += pad; }
  const t0 = samples[0].t, t1 = samples[samples.length - 1].t;
  const x = (t) => padL + (t1 > t0 ? (t - t0) / (t1 - t0) : 0.5) * (w - padL - padR);
  const y = (v) => padT + (1 - (v - vmin) / (vmax - vmin)) * (h - padT - padB);
  ctx.lineWidth = 1;
  ctx.strokeStyle = "#e8eaed";
  ctx.fillStyle = "#5f6368";
  ctx.font = "10px sans-serif";
  for (let g = 0; g <= 3; g++) {
    const yy = y(vmin + (vmax - vmin) * g / 3);
    ctx.beginPath();
    ctx.moveTo(padL, yy);
    ctx.lineTo(w - padR, yy);
    ctx.stroke();
    ctx.fillText(fmt(vmin + (vmax - vmin) * g / 3), 2, yy + 3);
  }
  const time = (t) => new Date(t * 1000).toLocaleTimeString("sk-SK");
  ctx.fillText(time(t0), padL, h - 4);
  ctx.fillText(time(t1), Math.max(padL + 50, w - padR - 52), h - 4);
  ctx.lineWidth = 1.6;
  for (const s of series) {
    ctx.strokeStyle = s.color;
    ctx.beginPath();
    let started = false;
    for (const p of s.points) {
      if (p.v === null) { started = false; continue; }
      const px = x(p.t), py = y(p.v);
      if (started) ctx.lineTo(px, py); else { ctx.moveTo(px, py); started = true; }
    }
    ctx.stroke();
  }
  const uniqueResets = Array.from(new Set(resets));
  ctx.fillStyle = "#c62828";
  for (const t of uniqueResets) {
    ctx.beginPath();
    ctx.arc(x(t), y(0), 2.5, 0, 2 * Math.PI);
    ctx.fill();
  }
  let lx = padL + 4, ly = 12;
  for (const s of series) {
    let last = null;
    for (let i = s.points.length - 1; i >= 0; i--) if (s.points[i].v !== null) { last = s.points[i].v; break; }
    const label = s.name + (last === null ? " –" : " " + fmt(last));
    ctx.fillStyle = s.color;
    ctx.fillRect(lx - 5, ly - 6, 5, 5);
    ctx.fillStyle = "#202124";
    ctx.fillText(label, lx, ly + 1);
    lx += ctx.measureText(label).width + 16;
    if (lx > w - 130) { lx = padL + 4; ly += 12; }
  }
  if (uniqueResets.length) {
    ctx.fillStyle = "#c62828";
    ctx.fillText("• reset počítadla (" + uniqueResets.length + ")", padL + 64, h - 4);
  }
}

function render(samples) {
  for (const id of Object.keys(DEFS)) drawChart(document.getElementById(id), DEFS[id], samples);
}

async function load() {
  let data;
  try {
    const response = await fetch("/series.json?limit=600", { cache: "no-store" });
    if (!response.ok) throw new Error("monitor HTTP " + response.status);
    data = await response.json();
  } catch (error) {
    document.getElementById("status").textContent = "nedostupný";
    document.getElementById("mode").textContent = "neznámy";
    const pill = document.getElementById("status-pill");
    pill.classList.remove("ok", "stale");
    pill.classList.add("bad");
    document.getElementById("banner").classList.add("on");
    return;
  }
  lastSamples = Array.isArray(data.samples) ? data.samples : [];
  const samples = lastSamples;
  const last = samples.length ? samples[samples.length - 1] : null;
  document.getElementById("phase").textContent = data.phase || "–";
  document.getElementById("mode").textContent = data.measure || "neznámy";
  document.getElementById("count").textContent = String(data.count || 0);
  document.getElementById("total").textContent = String(data.total || 0);
  const pill = document.getElementById("status-pill");
  pill.classList.remove("ok", "stale", "bad");
  if (last && last.receiver && last.receiver.ok) {
    const state = last.receiver.status || "?";
    document.getElementById("status").textContent = state;
    pill.classList.add(state === "CONNECTED" ? "ok" : state === "STALE" ? "stale" : "bad");
  } else {
    document.getElementById("status").textContent = "nedostupný";
    pill.classList.add("bad");
  }
  document.getElementById("last").textContent = last ? new Date(last.t * 1000).toLocaleTimeString("sk-SK") : "–";
  const counters = last && last.counters;
  const danger = !!counters && (counters.http_403 > 0 || counters.http_429 > 0 || counters.ws_refused > 0);
  const streak = typeof data.receiver_error_streak === "number" ? data.receiver_error_streak : 0;
  document.getElementById("banner").classList.toggle("on", danger || streak >= 3);
  render(samples);
}

setInterval(load, 2000);
load();
window.addEventListener("resize", () => render(lastSamples));
</script>
</body></html>"""
DASHBOARD_HTML = DASHBOARD_HTML.replace("%%BANNER%%", BANNER_TEXT)


# ---------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.monitor",
                                 description="Monitoring meracieho režimu kapacity: vzorky a grafy na localhoste.")
    ap.add_argument("--receiver", default=DEFAULT_RECEIVER, help="adresa receivera (default %(default)s)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="port dashboardu na 127.0.0.1 (default %(default)s)")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="vzorkovanie v sekundách (default %(default)s)")
    ap.add_argument("--phase", default="", help="názov fázy merania, zapíše sa do vzoriek")
    ap.add_argument("--out", help="JSONL súbor pre vzorky (default: len ring buffer)")
    ap.add_argument("--chrome-match", action="append", default=[],
                    help="podreťazec commandu Chrome procesov (default: Google Chrome; dá sa zopakovať)")
    ap.add_argument("--receiver-pid", type=int, help="PID receivera; bez neho sa hľadá podľa commandu")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    monitor = Monitor(receiver=args.receiver, phase=args.phase, out=args.out,
                      patterns=args.chrome_match or None, receiver_pid=args.receiver_pid,
                      interval=args.interval)
    return monitor.run(port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
