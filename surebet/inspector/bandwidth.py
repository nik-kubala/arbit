"""Prenos dát zberačov (Kvalita zberu → Prenos dát): kumulatívne počítadlá `surebet-traffic/1` -> prírastky -> história.

Každú odpoveď počíta práve jeden proces – ten, ktorý ju zo siete prijal:
- natívni zberači (Fortuna, Tipos): `PoliteHTTP` počíta bajty prečítané zo socketu (`socket-read`), t. j. hlavičky
  a telo pred dekompresiou; stav ide cez ingest_status.json do ops-file riadku,
- prehliadačoví zberači (automat): CDP Network vlastných kariet (`cdp-network`), `/__surebet_traffic` -> brána -> ops.
Brána ani Inspector nič nepočítajú druhýkrát; interný prenos automat -> brána je samostatná metrika (`internal_*`).

Inspector ukladá iba prírastky: minútové riadky 2 dni, 15-minútové 35 dní, a posledné počítadlá každého zdroja
(reštart Inspectora prírastok nestratí, len ho rozloží – príznak SPREAD). Chýbajúce obdobie nemá riadok (nie nulu),
reštart zberača je príznak RESET (prenos od posledného hlásenia po reštart sa stratil).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
from collections import defaultdict
from contextlib import closing

SCHEMA = "surebet-traffic/1"
GATEWAY_SCHEMA = "surebet-collector-status/1"
METRICS = ("rx", "tx", "body_wire", "body", "requests", "failed", "failed_rx", "unread", "unmeasured",
           "ws_rx", "ws_tx", "ws_frames", "page_rx", "page_requests", "cached",
           "internal_items", "internal_bytes", "internal_wire")
METHODS = {
    "socket-read": "bajty HTTP odpovedí prečítané zo socketu (hlavičky + telo pred dekompresiou); "
                   "bez TLS/TCP réžie, neprečítané telá chybových odpovedí sú v „unread“ podľa Content-Length",
    "cdp-network": "Chrome DevTools Network vlastných kariet (encodedDataLength: hlavičky + telo pred dekompresiou, "
                   "WebSocket správy); bez TLS/QUIC réžie, service workerov a iframe v samostatnom procese",
}
MAX_ENDPOINTS, MAX_KEY = 32, 80
FRESH_SEC = 180          # prvé hlásenie nového procesu: prenos od jeho štartu sa započíta, len ak je čerstvý
SPREAD_SEC = 300         # dlhší interval medzi hláseniami sa rozloží rovnomerne (príznak SPREAD)
FUTURE_SEC = 5
F_RESET, F_SPREAD = 1, 2
STATES = {"active": 0, "paused": 1, "stopped": 2}
MINUTE, QUARTER = 60, 900
KEEP = {"traffic_min": 2 * 86400, "traffic_q": 35 * 86400}
RANGES = {"1h": (3600, 60), "6h": (21600, 300), "24h": (86400, 900), "7d": (7 * 86400, 3600), "30d": (30 * 86400, 3 * 3600)}
RATE_SEC = 300


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _metrics(raw) -> dict:
    return {k: v for k in METRICS if (v := _num((raw or {}).get(k))) is not None and v >= 0} if isinstance(raw, dict) else {}


def counters(t) -> dict | None:
    """Sanitizované počítadlá (nič iné z hlásenia neprejde do API ani databázy)."""
    if not isinstance(t, dict) or t.get("schema") != SCHEMA or t.get("method") not in METHODS:
        return None
    epoch, since, at = t.get("epoch"), _num(t.get("since")), _num(t.get("at"))
    if not isinstance(epoch, str) or not 0 < len(epoch) <= 32 or since is None or at is None or at < since:
        return None
    eps = t.get("endpoints") if isinstance(t.get("endpoints"), dict) else {}
    endpoints = {str(k)[:MAX_KEY]: _metrics(v) for k, v in list(eps.items())[:MAX_ENDPOINTS]}
    return {"method": t["method"], "epoch": epoch, "since": since, "at": at, "c": _metrics(t.get("c")),
            "endpoints": endpoints}


def native(body, name) -> dict:
    """Počítadlá natívneho producenta z ingest_status.json (rovnaká cesta ako `quality.native_inputs`)."""
    adapter = (((body.get("bookmakers") or {}).get(name) or {}).get("adapter") or {}) if isinstance(body, dict) else {}
    out = {}
    for mode in ("prematch", "live"):
        lane = adapter.get(mode) or {}
        http = lane.get("http") or (adapter.get("http") or {}).get(mode) or {}
        if c := counters(http.get("traffic")):
            state = "stopped" if http.get("terminal") else "paused" if http.get("paused_until") else "active"
            out[mode] = {**c, "schema": SCHEMA, "state": state}      # sanitizované; observe() ho overí znovu
    return out


def observe(rows) -> list[dict]:
    """Ops riadky (brána + natívne súbory) -> jedno pozorovanie na zdroj prenosu."""
    out = []

    def emit(src, bookmaker, site, kind, state, t):
        if c := counters(t):
            out.append({**c, "src": src, "bookmaker": bookmaker or site, "site": site, "kind": kind, "state": state})

    def gw_state(state):    # odmietnutia brány (denied, rate_limited, …) drží zberač zastavený až do `sites resume`
        return "active" if state in (None, "enabled") else "paused" if state == "silent" else "stopped"

    for row in rows:
        summ = row.get("summary") or {}
        if summ.get("schema") == GATEWAY_SCHEMA:
            sites = summ.get("sites") or {}
            for name, s in sorted(sites.items()):
                for automat, t in sorted((s.get("traffic") or {}).items()):
                    emit(f"browser:{name}:{automat}", s.get("bookmaker"), name, "browser",
                         gw_state(s.get("state")), t)
            for name, a in sorted((summ.get("aux") or {}).items()):
                parent = sites.get(a.get("parent")) or {}
                for automat, t in sorted((a.get("traffic") or {}).items()):
                    emit(f"browser:{name}:{automat}", parent.get("bookmaker"), name, "browser",
                         gw_state(a.get("state")), t)
            for key, tel in sorted((summ.get("telemetry") or {}).items()):
                for automat, t in sorted(((tel or {}).get("traffic") or {}).items()):
                    emit(f"browser:bet365:{automat}", "Bet365", "bet365", "browser",
                         gw_state((tel or {}).get("state")), t)
        elif isinstance(summ.get("traffic"), dict):
            tr = summ["traffic"]
            for mode, t in sorted((tr.get("lanes") or {}).items()):
                emit(f"native:{row.get('name')}:{mode}", tr.get("bookmaker"), row.get("name"), "native",
                     t.get("state", "active"), t)
    return out


def _delta(prev, o):
    """(začiatok, koniec, prírastok, príznaky) alebo None (nič nové)."""
    at, since = o["at"], o["since"]
    if prev is None or prev["epoch"] != o["epoch"]:
        if prev is None and at - since > FRESH_SEC:
            return None                      # prvé pozorovanie bežiaceho procesu: len východiskový stav
        start = since if prev is None else max(since, prev["at"])
        return start, at, o["c"], F_RESET if prev else 0
    if at <= prev["at"]:
        return None
    d = {k: o["c"].get(k, 0) - prev["c"].get(k, 0) for k in METRICS}
    if any(v < 0 for v in d.values()):       # rovnaká epocha, menšie počítadlo: chybné hlásenie -> nový začiatok
        return max(since, prev["at"]), at, o["c"], F_RESET
    return prev["at"], at, d, 0


def _split(a, b, step, floor):
    """(slot, podiel, sekundy) prekrytia intervalu [a, b] so slotmi `step` od `floor`."""
    if b <= a:
        yield int(b // step) * step, 1.0, 0.0
        return
    t = max(a, floor)
    while t < b:
        slot = int(t // step) * step
        end = min(b, slot + step)
        yield slot, (end - t) / (b - a), end - t
        t = end


class TrafficHistory:
    """Prírastky prenosu v collection-quality.sqlite (vedľa histórie kvality zberu)."""

    COLS = ("sec", "flags", "st") + METRICS

    def __init__(self, directory: str):
        self.path = os.path.join(directory, "collection-quality.sqlite")
        self._lock = threading.Lock()
        self._live: dict[str, dict] = {}
        self._pruned = 0.0
        self.cost = {"ms": None, "sources": 0}
        cols = ", ".join(f"{m} REAL NOT NULL DEFAULT 0" for m in METRICS)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            for table in KEEP:
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} (slot INTEGER NOT NULL, src TEXT NOT NULL, "
                           f"sec REAL NOT NULL DEFAULT 0, flags INTEGER NOT NULL DEFAULT 0, "
                           f"st INTEGER NOT NULL DEFAULT 0, {cols}, PRIMARY KEY (slot, src)) WITHOUT ROWID")
            db.execute("CREATE TABLE IF NOT EXISTS traffic_src (src TEXT PRIMARY KEY, bookmaker TEXT, site TEXT, "
                       "kind TEXT, method TEXT, state TEXT, first REAL, epoch TEXT, since REAL, at REAL, c TEXT)")
            self._last = {r[0]: {"bookmaker": r[1], "site": r[2], "kind": r[3], "method": r[4], "state": r[5],
                                 "first": r[6], "epoch": r[7], "since": r[8], "at": r[9], "c": json.loads(r[10] or "{}")}
                          for r in db.execute("SELECT * FROM traffic_src")}

    def add(self, now: float, observations: list[dict]) -> None:
        acc = {t: defaultdict(lambda: dict.fromkeys(self.COLS, 0)) for t in KEEP}
        changed = []
        with self._lock:
            for o in observations:
                if o["at"] > now + FUTURE_SEC:       # hodiny zdroja vpredu: nepriradí sa a neposunie východisko
                    continue
                src, prev = o["src"], self._last.get(o["src"])
                self._live[src] = o
                d = _delta(prev, o)
                if prev is None or prev["epoch"] != o["epoch"] or o["at"] > prev["at"]:
                    first = prev["first"] if prev else (o["since"] if d else o["at"])
                    self._last[src] = {k: o[k] for k in ("bookmaker", "site", "kind", "method", "state",
                                                         "epoch", "since", "at", "c")} | {"first": first}
                    changed.append(src)
                if d is None:
                    continue
                a, b, delta, flags = d
                if b - a > SPREAD_SEC:
                    flags |= F_SPREAD
                st = STATES.get(o["state"], 0)
                for table, keep in KEEP.items():
                    step = MINUTE if table == "traffic_min" else QUARTER
                    for slot, share, sec in _split(a, b, step, now - keep):
                        row = acc[table][(slot, src)]
                        row["sec"] += sec
                        row["flags"] |= flags
                        row["st"] = max(row["st"], st)
                        for k in METRICS:
                            row[k] += delta.get(k, 0) * share
            last = [(s, *(self._last[s][k] for k in ("bookmaker", "site", "kind", "method", "state", "first",
                                                     "epoch", "since", "at")), json.dumps(self._last[s]["c"]))
                    for s in changed]
        sets = ", ".join(["sec = sec + excluded.sec", "flags = flags | excluded.flags", "st = MAX(st, excluded.st)"]
                         + [f"{m} = {m} + excluded.{m}" for m in METRICS])
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            for table, rows in acc.items():
                db.executemany(f"INSERT INTO {table} (slot, src, {', '.join(self.COLS)}) VALUES "
                               f"({', '.join('?' * (len(self.COLS) + 2))}) ON CONFLICT (slot, src) DO UPDATE SET {sets}",
                               [(slot, src, *(r[c] for c in self.COLS)) for (slot, src), r in rows.items()])
            db.executemany("INSERT OR REPLACE INTO traffic_src VALUES (?,?,?,?,?,?,?,?,?,?,?)", last)
            if now - self._pruned >= 3600:
                self._pruned = now
                for table, keep in KEEP.items():
                    db.execute(f"DELETE FROM {table} WHERE slot < ?", (now - keep,))

    def read(self, now: float, rng: str, coverage: dict | None = None) -> dict:
        span, step = RANGES[rng]
        table = "traffic_min" if span <= 86400 else "traffic_q"
        end = (int(now // step) + 1) * step
        t0 = end - span
        n = span // step
        # Súčty po intervaloch robí SQLite a vráti ich ako jeden JSON riadok: sqlite3 pustí GIL pri každom
        # riadku a pri vyťaženom Inspectore (výpočet arbitráží) by 24 h po minútach trvalo desiatky sekúnd.
        agg = ", ".join("MAX(flags & 1) | MAX(flags & 2)" if k == "flags" else f"MAX({k})" if k == "st"
                        else f"SUM({k})" for k in self.COLS)
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            packed = db.execute(f"SELECT json_group_array(json(r)) FROM (SELECT json_array((slot - ?) / ?, src, {agg}) AS r "
                                f"FROM {table} WHERE slot >= ? AND slot < ? GROUP BY (slot - ?) / ?, src)",
                                (t0, step, t0, end, t0, step)).fetchone()[0]
            recent = db.execute(f"SELECT src, SUM(sec), SUM(rx + ws_rx) FROM traffic_min WHERE slot >= ? GROUP BY src",
                                (int((now - RATE_SEC) // MINUTE) * MINUTE,)).fetchall()
        with self._lock:
            last = {s: dict(v) for s, v in self._last.items()}
            live = {s: v for s, v in self._live.items()}
        sources, buckets = {}, defaultdict(dict)
        for i, src, *vals in json.loads(packed or "[]"):
            b = buckets[i][src] = dict(zip(self.COLS, vals))
            tot = sources.setdefault(src, dict.fromkeys(self.COLS, 0))
            for k in self.COLS:
                tot[k] = tot[k] | b[k] if k == "flags" else max(tot[k], b[k]) if k == "st" else tot[k] + b[k]
        rate = {src: (net / sec if sec >= MINUTE else None) for src, sec, net in recent}
        books: dict[str, dict] = {}
        out_sources = []
        for src in sorted(set(sources) | set(last)):
            meta = last.get(src) or {}
            tot = sources.get(src)
            o = live.get(src) or {}
            stale = not meta or now - (meta.get("at") or 0) > FRESH_SEC
            entry = {"id": src, "bookmaker": meta.get("bookmaker"), "site": meta.get("site"), "kind": meta.get("kind"),
                     "method": meta.get("method"), "state": "missing" if stale else meta.get("state"),
                     "first": meta.get("first"), "last_at": meta.get("at"), "rate": None if stale else rate.get(src),
                     "totals": {k: round(v, 1) for k, v in tot.items()} if tot else None,
                     "coverage": round(min(1.0, tot["sec"] / span), 4) if tot else 0.0,
                     "epoch_since": o.get("since"), "since_epoch": o.get("c"), "endpoints": o.get("endpoints") or {}}
            out_sources.append(entry)
            bk = books.setdefault(entry["bookmaker"] or src, {"bookmaker": entry["bookmaker"] or src, "sources": [],
                                                              "totals": dict.fromkeys(METRICS, 0), "rate": None,
                                                              "states": [], "methods": [], "coverage": 0.0})
            bk["sources"].append(src)
            bk["states"].append(entry["state"])
            if entry["method"] not in bk["methods"]:
                bk["methods"].append(entry["method"])
            if tot:
                for k in METRICS:
                    bk["totals"][k] += tot[k]
            if entry["rate"] is not None:
                bk["rate"] = (bk["rate"] or 0) + entry["rate"]
        for bk in books.values():
            srcs = [s for s in bk["sources"] if s in sources]
            bk["coverage"] = round(min(1.0, sum(sources[s]["sec"] for s in srcs) / (span * max(1, len(srcs)))), 4)
            bk["totals"] = {k: round(v, 1) for k, v in bk["totals"].items()}
            bk.update((coverage or {}).get(bk["bookmaker"]) or {})
        series = []
        # Interval je úplný až keď ho pokryjú hlásenia všetkých živých zdrojov (zberač ~30 s, vzorka 60 s);
        # zdroj bez hlásenia dlhšie než FRESH_SEC graf nebrzdí (je "missing").
        fresh = [m["at"] for m in last.values() if m.get("at") and now - m["at"] <= FRESH_SEC]
        upto = min(now, min(fresh)) if fresh else now
        for i in range(n):
            start = t0 + i * step
            dur = min(step, max(0.0, upto - start))
            per = {}
            for src, b in buckets.get(i, {}).items():
                name = (last.get(src) or {}).get("bookmaker") or src
                p = per.setdefault(name, {"net": 0.0, "body": 0.0, "tx": 0.0, "requests": 0.0, "failed": 0.0,
                                          "internal": 0.0, "sec": 0.0, "n": 0, "flags": 0, "st": 0})
                p["net"] += b["rx"] + b["ws_rx"]
                p["body"] += b["body"]
                p["tx"] += b["tx"] + b["ws_tx"]
                p["requests"] += b["requests"]
                p["failed"] += b["failed"]
                p["internal"] += b["internal_wire"]
                p["sec"] += b["sec"]
                p["n"] += 1
                p["flags"] |= b["flags"]
                p["st"] = max(p["st"], b["st"])
            for p in per.values():
                p["cov"] = round(min(1.0, p.pop("sec") / (max(dur, 1.0) * p.pop("n"))), 3)
                for k in ("net", "body", "tx", "requests", "failed", "internal"):
                    p[k] = round(p[k], 1)
            series.append({"t": start, "dur": dur, "books": per})
        first = min((m["first"] for m in last.values() if m.get("first")), default=None)
        return {"range": rng, "now": now, "start": t0, "step": step, "span": span, "monitoring_since": first,
                "methods": METHODS, "flags": {"reset": F_RESET, "spread": F_SPREAD}, "states": STATES,
                "sources": out_sources, "books": sorted(books.values(), key=lambda b: -(b["totals"]["rx"] + b["totals"]["ws_rx"])),
                "series": series, "cost": dict(self.cost)}
