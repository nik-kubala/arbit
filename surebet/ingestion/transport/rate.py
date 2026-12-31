"""Adaptívne tempo jedného pruhu zdroja (natívne REST zbery).

Zrkadlí kontrakt `tools/bet365-cdp/adaptive-rate.mjs` (rovnaké názvy stavu a rozhodnutí), ale čas je
v sekundách a stav sa ukladá podľa zdroja a pruhu. Latenčný signál je zhodne ohraničený ako v JS:
s transportovým meraním (`use_transport_timing` + `record_transport_timing`) ide do histogramu len dispatch
-> prijaté hlavičky a čakanie vo fronte zvlášť do `queue_wait_ms`; učenie kŕmia len reálne úspešné dokončenia
2xx bez presmerovaného reťazca (výber robí `PoliteHTTP`, zmluva s CDP). Bez transportového merania platí
spätné kompatibilné `observe` odvodené z `started_at`. Bez explicitnej
konfigurácie (`*_HARD_MAX_RPS`, `*_INITIAL_RPS`, `*_ADAPTIVE_CEILING_RPS`, `*_RATE_WINDOW_SEC`) sa tempo
**nezvyšuje** (`current == initial == hard`) a platí pôvodné spomalenie/obnova `PoliteHTTP`; skok p95
latencie ho môže spomaliť aj vtedy. Až explicitný strop povoľuje rast.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

BUCKETS = (25, 50, 100, 175, 250, 350, 500, 750, 1000, 1500, 2500, 5000, 10000, 20000, 40000, 60000)
DEFAULT_WINDOW = 900.0
MIN_WINDOW, MAX_WINDOW = 60.0, 3600.0
MIN_RATE = 0.05
HISTORY = 8
MAX_STRIKES = 8
REASONS = frozenset(("transient_errors", "retry_after", "latency", "healthy_recovery",
                     "freshness_pressure", "access_restricted"))
SCHEMA = "surebet-native-rates/1"
PAUSE_ID = re.compile(r"([0-9a-f]{32})\.([1-9][0-9]{0,14})")     # proces, ktorý pauzu vytvoril, a jej poradie
MAX_STATE_BYTES = 256 * 1024        # 8 úprav × 2 pruhy; väčší súbor je poškodený, nie stav


def _number(value, fallback: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return out if math.isfinite(out) else fallback


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def pause_covers(later, earlier) -> bool:
    """Pauza zahŕňa seba a skoršie pauzy toho istého procesu, lebo ten termín nikdy neskracuje."""
    a, b = (PAUSE_ID.fullmatch(v) if isinstance(v, str) else None for v in (later, earlier))
    return bool(a and b and a[1] == b[1] and int(a[2]) >= int(b[2]))


def _clean_history(raw) -> list[dict]:
    out = []
    for item in raw if isinstance(raw, list) else ():
        reason = item.get("reason") if isinstance(item, dict) else None
        if not isinstance(reason, str) or reason not in REASONS:
            continue
        try:
            values = {key: float(item[key]) for key in ("at", "from", "to", "ceiling")}
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if all(math.isfinite(v) for v in values.values()):
            out.append({**values, "reason": reason})
    return out[-HISTORY:]


class RateStore:
    """Malý JSON stav (`source -> lane`) s atomickým zápisom; chyba zápisu zber nezastaví."""

    _guard = threading.Lock()

    def __init__(self, path: str | os.PathLike | None):
        self.path = Path(path) if path else None
        self._failed = False

    def _read(self) -> dict | None:
        try:
            if self.path.stat().st_size > MAX_STATE_BYTES:
                log.warning("%s: stav adaptívneho tempa je príliš veľký – ignorovaný", self.path)
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RecursionError):
            log.warning("%s: stav adaptívneho tempa sa nedá prečítať", self.path)
            return None

    def load(self, source: str, lane: str) -> dict:
        if self.path is None:
            return {}
        data = self._read()
        if data is None:
            return {}
        rates = data.get("rates")
        source_data = rates.get(source) if isinstance(rates, dict) else None
        item = source_data.get(lane) if isinstance(source_data, dict) else None
        return item if isinstance(item, dict) else {}

    def save(self, source: str, lane: str, payload: dict) -> None:
        if self.path is None:
            return
        with self._guard:
            data = self._read() or {"schema": SCHEMA, "rates": {}}
            rates = data.get("rates")
            if not isinstance(rates, dict):
                data["rates"] = rates = {}
            source_data = rates.get(source)
            if not isinstance(source_data, dict):
                rates[source] = source_data = {}
            source_data[lane] = payload
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=str(self.path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, sort_keys=True)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self.path)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
            except OSError:
                if not self._failed:
                    self._failed = True
                    log.warning("%s: stav adaptívneho tempa sa nedá uložiť", self.path)


class AdaptiveRate:
    """Jeden regulátor zdroja/pruhu. Volania sú thread-safe; `authorized` = operátor povolil envelope."""

    def __init__(self, source: str, lane: str, legacy_rps: float, *,
                 initial_rps: float | None = None, adaptive_ceiling_rps: float | None = None,
                 hard_max_rps: float | None = None, window_sec: float | None = None,
                 margin: float = 1.0, state: str | os.PathLike | None = None,
                 clock=time.time, authorization_kind: str | None = None,
                 operator_desired_max_rps: float | None = None,
                 technical_max_rps: float | None = None):
        self.source, self.lane, self.margin, self.clock = source, lane, float(margin), clock
        self.authorization_kind = authorization_kind
        self.operator_desired_max_rps = operator_desired_max_rps
        self.technical_max_rps = technical_max_rps
        self.authorized = any(v is not None for v in (initial_rps, adaptive_ceiling_rps, hard_max_rps))
        for label, value in (("initial_rps", initial_rps), ("adaptive_ceiling_rps", adaptive_ceiling_rps),
                             ("hard_max_rps", hard_max_rps)):
            if value is None:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{source}/{lane}: {label} musí byť číslo, je {value!r}") from None
            if not math.isfinite(number) or number < MIN_RATE:
                raise ValueError(f"{source}/{lane}: {label}={value!r} musí byť konečné číslo >= {MIN_RATE} rps")
        self.store = RateStore(state)
        saved = self.store.load(source, lane)
        hard_value = _number(hard_max_rps if hard_max_rps is not None else legacy_rps, legacy_rps)
        self.hard = _clamp(hard_value, min(MIN_RATE, hard_value), hard_value)
        self.initial = _clamp(_number(initial_rps if initial_rps is not None else legacy_rps, legacy_rps),
                              min(MIN_RATE, self.hard), self.hard)
        self.floor = max(min(MIN_RATE, self.hard), self.initial / 4)
        configured = _clamp(_number(adaptive_ceiling_rps if adaptive_ceiling_rps is not None else self.initial,
                                    self.initial), self.initial, self.hard)
        self.ceiling = _clamp(_number(saved.get("ceiling"), configured), self.initial, self.hard)
        self.current = _clamp(_number(saved.get("current"), self.initial), self.floor, self.ceiling)
        self.window = _clamp(_number(window_sec if window_sec is not None else DEFAULT_WINDOW, DEFAULT_WINDOW),
                             MIN_WINDOW, MAX_WINDOW)
        self.backoff = max(0.0, _number(saved.get("backoff"), 0.0))
        self._process, self._pauses = secrets.token_hex(16), 0
        self._pause_id = self._saved_pause(saved.get("pause"))
        self.strikes = int(_clamp(_number(saved.get("strikes"), 0.0), 0, MAX_STRIKES))
        self.baseline = _clamp(_number(saved.get("baseline"), 0.0), 0.0, BUCKETS[-1])
        self.adjustments = _clean_history(saved.get("adjustments"))
        self.last_change = min(self.clock(), _number(saved.get("lastChange"), 0.0))
        self._lock = threading.RLock()
        self._transport_timed = False
        self._pressure_windows = 0
        self._last_window: dict | None = None
        self._reset(self.clock())

    # ---------------------------------------------------------------- stav
    def _reset(self, now: float) -> None:
        self.since = max(now, self.backoff)
        self.n = self.ok = self.transient = self.pressure = self.discovery = self.refresh = 0
        self.streak = 0
        self._latencies: list[float] = []
        self._wait_hist = [0] * len(BUCKETS)
        self.timed = self.wait_count = 0

    # Latenciu pre rozhodnutia meria transport (dispatch -> prijatie hlavičiek), nie príchod vysledku:
    # čakanie vo fronte na rozpočet ani prenos/parsovanie tela nie je latencia zdroja. Zrkadlí
    # `useTransportTiming`/`recordTransportTiming` v tools/bet365-cdp/adaptive-rate.mjs.
    def use_transport_timing(self) -> None:
        self._transport_timed = True

    def record_transport_timing(self, queue_wait_ms: float, request_latency_ms: float) -> None:
        """Jedna odoslaná požiadavka s prijatými hlavičkami: čas vo fronte zvlášť, latencia hlavičiek zvlášť."""
        with self._lock:
            if not self._transport_timed or isinstance(request_latency_ms, bool) or not isinstance(request_latency_ms, (int, float)):
                return
            try:
                lat = float(request_latency_ms)
            except OverflowError:
                return
            if not math.isfinite(lat) or lat < 0:
                return
            self._latencies.append(lat)
            self.timed += 1
            if not isinstance(queue_wait_ms, bool) and isinstance(queue_wait_ms, (int, float)):
                try:
                    qw = float(queue_wait_ms)
                except OverflowError:
                    return
                if math.isfinite(qw) and qw >= 0:
                    self._wait_hist[self._bucket(qw)] += 1
                    self.wait_count += 1

    @staticmethod
    def _bucket(ms: float) -> int:
        return next((i for i, x in enumerate(BUCKETS) if x >= ms), len(BUCKETS) - 1)

    def paused(self) -> bool:
        return self.clock() < self.backoff

    def _saved_pause(self, raw) -> str | None:
        """Identita platí iba pre termín, s ktorým bola uložená."""
        if (isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], str) and PAUSE_ID.fullmatch(raw[0])
                and type(raw[1]) in (int, float) and 0 < raw[1] == self.backoff):
            return raw[0]
        return None

    def _pause_to(self, until: float) -> None:
        self._pauses += 1
        self.backoff, self._pause_id = until, f"{self._process}.{self._pauses}"

    def pause(self) -> tuple[float, str | None]:
        """Termín poslednej pauzy a jej identita z jedného okamihu."""
        with self._lock:
            return self.backoff, self._pause_id

    def identify_pause(self) -> None:
        """Aktívna obnovená pauza bez platnej identity dostane novú, ktorá sa nezhoduje so žiadnou skoršou."""
        with self._lock:
            if self._pause_id is None and self.paused():
                self._pause_to(self.backoff)
                self._save()

    def interval(self) -> float:
        return self.margin / max(self.current, 1e-9)

    def note_interval(self, rps: float, reason: str | None = None) -> None:
        """Pôvodné spomalenie/obnova `PoliteHTTP` premietnutá do spoločného stavu.

        Spomalenie sa ukladá (po reštarte sa nezačína rýchlejšie); postupné zrýchľovanie nie, aby sa
        stavový súbor nezapisoval pri každej obnove."""
        with self._lock:
            now = self.clock()
            rps = _clamp(rps, min(MIN_RATE, self.hard), self.hard)
            if abs(rps - self.current) < 1e-9:
                return
            self._change(now, rps, self.ceiling, reason or "transient_errors", save=rps <= self.current)

    def note_pause(self, until: float) -> None:
        with self._lock:
            now = self.clock()
            if until > max(now, self.backoff):
                # Exclude only the extra idle interval; keep the 429/503 streak.
                self.since += until - max(now, self.backoff)
                self._pause_to(until)
                self._save()

    # ---------------------------------------------------------------- meranie
    def observe(self, started_at: float, outcome: str, kind: str, demand: bool = False,
                retry: float = 0.0) -> None:
        if outcome == "no_request":
            return
        with self._lock:
            now = self.clock()
            self.n += 1
            if kind == "discovery":
                self.discovery += 1
            elif kind == "refresh":
                self.refresh += 1
            if demand:
                self.pressure += 1
            if outcome == "ok":
                self.ok += 1
            if outcome == "ok" and not self._transport_timed:
                ms = max(0.0, (now - started_at) * 1000.0)
                self._latencies.append(ms)
                self.timed += 1
            if outcome == "transient":
                self.streak += 1
                self.transient += 1
            else:
                self.streak = 0
            if outcome == "restricted":
                self._pressure_windows = 0
                return
            if self.paused():
                return
            if outcome == "transient" and self.authorized and (retry > 0 or self.streak >= 3):
                self._last_window = self.stats(now)
                self.brake("retry_after" if retry > 0 else "transient_errors", retry)
            elif now - self.since >= self.window:
                m = self._last_window = self.stats(now)
                timing_ready = not self._transport_timed or self.timed >= 20
                if self.authorized and self.n >= 20 and self.transient / self.n >= 0.05:
                    self.brake("transient_errors")
                elif timing_ready and self.n >= 20 and m["latency_ms"]["p95"] is not None and (
                    (self.baseline and m["latency_ms"]["p95"] > max(self.baseline * 1.8, self.baseline + 150))
                    or (self.source == "tipos" and self.lane == "prematch" and self.current == self.floor
                        and m["latency_ms"]["p95"] * self.current > 1000)
                ):
                    p95 = m["latency_ms"]["p95"]
                    if (self.source == "tipos" and self.lane == "prematch"
                            and self.current == self.floor and self.ok == self.n and p95 * self.current <= 1000):
                        self.baseline = 0.8 * self.baseline + 0.2 * p95
                        self._save()
                        self._pressure_windows = 0
                    else:
                        self.brake("latency")
                elif timing_ready and self.n >= 20 and m["success_rate"] is not None and m["success_rate"] >= 0.98:
                    p95 = m["latency_ms"]["p95"]
                    if p95 is not None:
                        self.baseline = 0.8 * self.baseline + 0.2 * p95 if self.baseline else p95
                    self.strikes = 0
                    if not self.authorized:          # bez explicitného povolenia sa tempo nezvyšuje
                        self._pressure_windows = 0
                        self._save()                 # základňa latencie a obnova prežijú reštart (raz za okno)
                    else:
                        busy = m["utilization"] >= 0.8 and self.pressure / self.n >= 0.5
                        self._pressure_windows = self._pressure_windows + 1 if busy else 0
                        if (busy and now - self.last_change >= self.window and self.current < self.initial
                                - 1e-9):
                            self._change(now, min(self.initial, self._up()), self.ceiling, "healthy_recovery")
                        elif (self._pressure_windows >= 2 and now - self.last_change >= self.window
                              and self.current < self.hard - 1e-9):
                            nxt = self._up()
                            self._change(now, nxt, max(self.ceiling, nxt), "freshness_pressure")
                        else:
                            self._save()
                else:
                    self._pressure_windows = 0
                if not self.paused():
                    self._reset(now)

    def brake(self, reason: str, retry: float = 0.0) -> float:
        """Zníži tempo o 25 % a vráti dĺžku pauzy (s); volať pod zámkom alebo z observe."""
        with self._lock:
            now = self.clock()
            self.strikes = min(MAX_STRIKES, self.strikes + 1)
            self._pause_to(now + max(retry, min(300.0, 5.0 * 2 ** (self.strikes - 1))))
            self._pressure_windows = self.streak = 0
            self._change(now, max(self.floor, self.current * 0.75),
                         max(self.initial, min(self.ceiling, self.current * 0.75)), reason)
            self._reset(self.backoff)
            return self.backoff - now

    def _up(self) -> float:
        return min(self.hard, self.current * 1.15, self.current + 0.5)

    def _change(self, now: float, nxt: float, ceiling: float, reason: str, save: bool = True) -> None:
        nxt = _clamp(nxt, min(MIN_RATE, self.hard), self.hard)
        self.adjustments.append({"at": now, "from": self.current, "to": nxt, "ceiling": ceiling,
                                 "reason": reason})
        del self.adjustments[:-HISTORY]
        self.current, self.ceiling = nxt, _clamp(ceiling, self.initial, self.hard)
        self.last_change = now
        self._pressure_windows = 0
        if save:
            self._save()

    def _save(self) -> None:
        self.store.save(self.source, self.lane, {
            "current": self.current, "ceiling": self.ceiling, "backoff": self.backoff,
            "strikes": self.strikes, "baseline": self.baseline, "adjustments": self.adjustments[:],
            "lastChange": self.last_change,
            **({"pause": [self._pause_id, self.backoff]} if self._pause_id else {}),
        })

    # ---------------------------------------------------------------- výstup
    def stats(self, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        with self._lock:
            n, ok = self.n, self.ok
            observed = n / max(1.0, now - self.since)
            samples = self._latencies
            samples.sort()
            latency = {"p50": samples[math.ceil(len(samples) * .50) - 1] if samples else None,
                       "p95": samples[math.ceil(len(samples) * .95) - 1] if samples else None}
            return {
                "sample_count": n, "sample_sec": max(0.0, now - self.since),
                "observed_rps": round(observed, 3),
                "utilization": round(min(1.0, observed * self.margin / max(1e-9, self.current)), 3),
                "success_rate": ok / n if n else None,
                "error_rate": 1.0 - ok / n if n else None,
                "latency_ms": latency,
                "request_latency_ms": {**latency, "count": self.timed},
                "queue_wait_ms": {"p50": self._quantile(0.50, self._wait_hist, self.wait_count),
                                  "p95": self._quantile(0.95, self._wait_hist, self.wait_count),
                                  "count": self.wait_count},
                "allocation": {"discovery": self.discovery, "refresh": self.refresh},
            }

    def _quantile(self, q: float, hist: list, n: int) -> int | None:
        if not n:
            return None
        target = max(1, int(-(-n * q // 1)))           # ceil(n*q)
        for bound, count in zip(BUCKETS, hist):
            target -= count
            if target <= 0:
                return bound
        return None

    def snapshot(self, workload: dict | None = None) -> dict:
        now = self.clock()
        with self._lock:
            sample = (self._last_window if self._last_window is not None
                      and now - self.since < self.window and self.n < 20 else self.stats(now))
            merged = {"demand": self.pressure, "requests": self.n,
                      "demand_ratio": round(self.pressure / self.n, 3) if self.n else None}
            merged.update({k: v for k, v in (workload or {}).items() if v is not None})
            out = {**sample, "initial_rps": self.initial, "current_rps": self.current,
                   "adaptive_ceiling_rps": self.ceiling, "hard_max_rps": self.hard,
                   "backoff_until": self.backoff if self.paused() else None,
                   "last_adjustment": self.adjustments[-1] if self.adjustments else None,
                   "adjustments": self.adjustments[:], "workload": merged}
            if (self.authorization_kind is not None
                    or self.operator_desired_max_rps is not None
                    or self.technical_max_rps is not None):
                out["effective_ceiling_rps"] = self.hard
                if self.authorization_kind is not None:
                    out["authorization_kind"] = self.authorization_kind
                if self.operator_desired_max_rps is not None:
                    out["operator_desired_max_rps"] = self.operator_desired_max_rps
                if self.technical_max_rps is not None:
                    out["technical_max_rps"] = self.technical_max_rps
            return out
