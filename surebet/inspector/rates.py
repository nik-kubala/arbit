"""Kompaktné tempo zberu pre `/api/ops`: adaptívne učenie aj pasívny režim, z reálnych hlásení zberačov.

Browserový automat posiela `collector_state.adaptive_rate` (`AdaptiveRate.snapshot()`), natívny producent
`adaptive_rate` kdesi v HTTP štatistikách svojho stavu. Záznamy majú rovnaké čísla; chýbajúce = `None`
(N/A), nikdy nula – pasívny zberač sa tempo neučí. Čerstvosť sa počíta z času pozorovania, ktorý zberač
hlási, nie z času čítania panelu. Surové telá stavov/portálov sa sem nekopírujú, len čísla a dôvody zmien.
"""
from __future__ import annotations

import math
from collections import deque
from itertools import islice

STALE_SEC = 120.0                     # rovnaké ticho ako brána (SILENT_SEC): staršie hlásenie je stale
FRESH_BUCKETS = (30.0, 120.0, 600.0)  # pevné hranice distribúcie čerstvosti
MAX_ENTRIES = 512                     # strop záznamov v jednej odpovedi
MAX_DEPTH = 8                         # strop zanorenia pri hľadaní `adaptive_rate` v natívnom stave
MAX_NODES = 4000                      # strop prejdených uzlov JSONu
MAX_HITS = 64                         # strop nálezov na jeden producent
ADJ_MAX = 8                           # AdaptiveRate drží najviac 8 zmien
# Len kódy, ktoré vydávajú regulátory (adaptive-rate.mjs + ingestion/transport/rate.py); voľný text sa nepreberá.
REASONS = frozenset(("transient_errors", "retry_after", "latency", "healthy_recovery",
                     "freshness_pressure", "access_restricted"))
# Pri `--ops-file` sa do `path` premietnu len tieto pruhy, nie ľubovoľné kľúče cudzieho stavu.
SAFE_PATH = frozenset(("prematch", "live", "http", "stats", "rates"))


def _num(v) -> float | None:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    try:
        n = float(v)
    except OverflowError:
        return None
    return n if math.isfinite(n) else None


def _int(v) -> int | None:
    n = _num(v)
    return None if n is None else int(n)


def _text(v, limit: int = 64) -> str | None:
    return "".join(c for c in v if c.isprintable())[:limit] if isinstance(v, str) and v else None


def _adjustment(a) -> dict | None:
    if not isinstance(a, dict):
        return None
    reason = a.get("reason") if isinstance(a.get("reason"), str) else None
    if reason not in REASONS:
        return None
    out = {k: _num(a.get(k)) for k in ("at", "from", "to", "ceiling")}
    out["reason"] = reason
    return out if out["at"] is not None else None


def _age(now: float, observed_at) -> tuple[float | None, bool]:
    at = _num(observed_at)
    age = round(now - at, 1) if at is not None and 0 < at <= now else None
    return age, age is None or age > STALE_SEC


def adaptive(raw: dict, now: float, observed_at) -> dict:
    """`AdaptiveRate.snapshot()` -> spoločné kľúče (len známe polia, žiadne surové telo)."""
    age, stale = _age(now, observed_at)
    latency = raw.get("latency_ms") if isinstance(raw.get("latency_ms"), dict) else {}
    timing_keys = {k: raw.get(k) if isinstance(raw.get(k), dict) else {}
                   for k in ("request_latency_ms", "queue_wait_ms")}
    alloc = raw.get("allocation") if isinstance(raw.get("allocation"), dict) else {}
    work = raw.get("workload") if isinstance(raw.get("workload"), dict) else {}
    history = raw.get("adjustments") if isinstance(raw.get("adjustments"), list) else []
    adjustments = [a for a in (_adjustment(x) for x in history[-ADJ_MAX:]) if a]
    return {
        "mode": "adaptive", "observed_at": _num(observed_at), "age": age, "stale": stale,
        "initial_rps": _num(raw.get("initial_rps")), "current_rps": _num(raw.get("current_rps")),
        "adaptive_ceiling_rps": _num(raw.get("adaptive_ceiling_rps")),
        "hard_max_rps": _num(raw.get("hard_max_rps")), "observed_rps": _num(raw.get("observed_rps")),
        "utilization": _num(raw.get("utilization")), "success_rate": _num(raw.get("success_rate")),
        "error_rate": _num(raw.get("error_rate")),
        "latency_ms": {"p50": _num(latency.get("p50")), "p95": _num(latency.get("p95"))},
        **{k: {"p50": _num(v.get("p50")), "p95": _num(v.get("p95")), "count": _int(v.get("count"))}
           for k, v in timing_keys.items()},
        "allocation": {"discovery": _int(alloc.get("discovery")), "refresh": _int(alloc.get("refresh"))},
        "workload": {"pending": _int(work.get("pending")), "overdue": _int(work.get("overdue")),
                     **{k: _int(work[k]) for k in ("overlap", "overlap_overdue", "solo_due", "started",
                                                   "fx_overdue", "solo_expired", "started_expired") if k in work},
                     "demand": _int(work.get("demand")), "requests": _int(work.get("requests")),
                     "demand_ratio": _num(work.get("demand_ratio"))},
        "backoff_until": _num(raw.get("backoff_until")),
        "last_adjustment": _adjustment(raw.get("last_adjustment")) or (adjustments[-1] if adjustments else None),
        "adjustments": adjustments,
        "sample_count": _int(raw.get("sample_count")), "sample_sec": _num(raw.get("sample_sec")),
    }


def passive(now: float, observed_at, current_rps=None) -> dict:
    """Pasívny zberač: známe je len nominálne tempo, učenie/backoff = N/A (nie nula)."""
    age, stale = _age(now, observed_at)
    return {
        "mode": "passive", "observed_at": _num(observed_at), "age": age, "stale": stale,
        "initial_rps": None, "current_rps": _num(current_rps), "adaptive_ceiling_rps": None, "hard_max_rps": None,
        "observed_rps": None, "utilization": None, "success_rate": None, "error_rate": None,
        "latency_ms": {"p50": None, "p95": None},
        "request_latency_ms": {"p50": None, "p95": None, "count": None},
        "queue_wait_ms": {"p50": None, "p95": None, "count": None},
        "allocation": None, "workload": None, "backoff_until": None,
        "last_adjustment": None, "adjustments": None, "sample_count": None, "sample_sec": None,
    }


def _at(body) -> float | None:
    for key in ("at", "updated", "now", "generated_at"):
        v = _num(body.get(key)) if isinstance(body, dict) else None
        if v:
            return v
    return None


def native(body, producer: str, now: float, seen_at=None, known_bookmakers=()) -> tuple[list[dict], bool]:
    """`adaptive_rate` zanorené v stave producenta (PoliteHTTP štatistiky) -> (záznamy, skrátené).

    Stavy producentov nie sú jedna schéma: `adaptive_rate` môže byť priamo v `http`, v `prematch.http`
    aj v `bookmakers.<bk>.adapter.http`. Preto sa hľadá kľúč, nie konkrétna cesta; hĺbka/uzly/nálezy sú
    stropované. Do `path` idú len známe pruhy, nikdy ľubovoľné kľúče cudzieho stavu."""
    known = {b.casefold(): b for b in known_bookmakers}
    fallback = known.get(str(producer).casefold())
    observed_at = _at(body) or _num(seen_at)
    out: list[dict] = []
    queue: deque = deque([((), body, fallback)])
    nodes, cut = 0, False
    while queue and len(out) < MAX_HITS and nodes < MAX_NODES:
        path, node, bookmaker = queue.popleft()
        nodes += 1
        if len(path) > MAX_DEPTH:
            continue
        if isinstance(node, dict):
            bookmaker = _text(node.get("bookmaker")) or bookmaker
            raw = node.get("adaptive_rate")
            if isinstance(raw, dict):
                entry = adaptive(raw, now, observed_at)
                parts = tuple(p for p in path if p in SAFE_PATH)
                entry.update({"bookmaker": bookmaker, "producer": _text(producer), "transport": "native",
                              "path": ".".join(parts) or None, "source": _text(producer)})
                out.append(entry)
            room = max(0, MAX_NODES - len(queue))
            kids = list(islice(((path + (str(k),), v, bookmaker) for k, v in node.items()
                                if k != "adaptive_rate" and isinstance(v, (dict, list))), room + 1))
            if len(kids) > room:                     # viac podstromov než zostáva rozpočet = orezané
                cut = True
                kids.pop()
            queue.extend(kids)
        elif isinstance(node, list):
            if len(node) > 64:                       # strop prvkov zoznamu v jednom uzle
                cut = True
            room = max(0, MAX_NODES - len(queue))
            kids = list(islice(((path + (str(i),), v, bookmaker) for i, v in enumerate(node[:64])
                                if isinstance(v, (dict, list))), room + 1))
            if len(kids) > room:
                cut = True
                kids.pop()
            queue.extend(kids)
    return out, cut or bool(queue)


def _browser(site: dict, name: str, bookmaker, now: float, source: str | None = None,
             parent: str | None = None) -> dict | None:
    state = site.get("collector_state")
    if not isinstance(state, dict) or not state:
        return None
    raw = state.get("adaptive_rate")
    observed_at = site.get("collector_state_at")
    entry = adaptive(raw, now, observed_at) if isinstance(raw, dict) else \
        passive(now, observed_at, current_rps=state.get("rps"))
    entry.update({"bookmaker": _text(bookmaker), "producer": _text(name), "transport": "browser",
                  "path": None, "source": _text(source)})
    if parent:
        entry.update({"auxiliary": True, "parent": _text(parent)})
    return entry


def freshness(entries: list[dict]) -> dict:
    """Obmedzená distribúcia veku hlásení: pevné hranice + súhrn fresh/stale/unknown."""
    counts = [0] * (len(FRESH_BUCKETS) + 1)
    fresh = stale = unknown = 0
    for e in entries:
        age = e.get("age")
        if age is None or age < 0:
            unknown += 1
            continue
        counts[next((i for i, b in enumerate(FRESH_BUCKETS) if age < b), len(FRESH_BUCKETS))] += 1
        if age <= STALE_SEC:
            fresh += 1
        else:
            stale += 1
    buckets = [{"lt": b, "n": counts[i]} for i, b in enumerate(FRESH_BUCKETS)]
    buckets.append({"gte": FRESH_BUCKETS[-1], "n": counts[-1]})
    return {"stale_after": STALE_SEC, "total": len(entries), "fresh": fresh, "stale": stale,
            "unknown": unknown, "buckets": buckets}


def collect(rows, now: float, known_bookmakers=(), passive_sources=()) -> dict:
    """Stavové endpointy `--ops` -> záznamy tempa po (stávkovka, producent, zdroj). Dva endpointy hlásiace
    ten istý zdroj = jeden záznam s čerstvejším časom pozorovania. `passive_sources` = (stávkovka, zdroj,
    čas pozorovania) zberateľov bez adaptívneho regulátora. Vek/stale sa prepočítava až tu, v čase API,
    takže starý odpočet z posledného čítania sa nikdy nezobrazí."""
    from .ops import GATEWAY_SCHEMA    # lokálne: ops.py importuje rates pre `--ops-file`
    found: dict[tuple, dict] = {}
    truncated = False
    for row in rows or []:
        summ = row.get("summary") or {}
        ready = summ.get("rates")
        if isinstance(ready, list):           # `--ops-file`: už len sanitizované záznamy, žiadne surové telo
            truncated = truncated or bool(summ.get("truncated")) or len(ready) > MAX_HITS
            entries = []
            for e in islice(ready, MAX_HITS):
                if isinstance(e, dict):
                    e.setdefault("source", _text(row.get("name")))
                    entries.append(e)
        elif summ.get("schema") == GATEWAY_SCHEMA:
            source = _text(row.get("name"))
            sites = summ.get("sites") or {}
            auxs = summ.get("aux") or {}
            truncated = truncated or len(sites) > MAX_ENTRIES or len(auxs) > MAX_ENTRIES
            entries = []
            for name, site in islice(sites.items(), MAX_ENTRIES):
                e = _browser(site, str(name), site.get("bookmaker"), now, source=source)
                if e:
                    entries.append(e)
            for name, aux in islice(auxs.items(), MAX_ENTRIES):
                if not isinstance(aux, dict):
                    continue
                parent = sites.get(aux.get("parent")) or {}
                e = _browser(aux, str(name), parent.get("bookmaker"), now, source=source, parent=aux.get("parent"))
                if e:
                    entries.append(e)
        else:
            entries, cut = native(summ.get("raw"), str(row.get("name")), now, row.get("last_ok"), known_bookmakers)
            truncated = truncated or cut
        for e in entries:
            age, stale = _age(now, e.get("observed_at"))
            e["age"], e["stale"] = age, stale
            key = (e.get("source"), e.get("bookmaker"), e.get("producer"), e.get("transport"),
                   e.get("path"), e.get("auxiliary"))
            if key not in found or (e.get("observed_at") or 0) >= (found[key].get("observed_at") or 0):
                found[key] = e
    for item in islice(passive_sources or (), MAX_ENTRIES):
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            continue
        bookmaker, source, observed_at = item
        entry = passive(now, observed_at)
        entry.update({"bookmaker": _text(bookmaker), "producer": _text(source), "transport": "passive",
                      "path": None, "source": _text(source)})
        key = (entry["source"], entry["bookmaker"], entry["producer"], "passive", None, None)
        if key not in found or (entry.get("observed_at") or 0) >= (found[key].get("observed_at") or 0):
            found[key] = entry
    ordered = sorted(found.values(), key=lambda e: ((e.get("bookmaker") or "").casefold(),
                                                   (e.get("producer") or ""), (e.get("source") or ""),
                                                   e.get("path") or "", e["mode"]))
    return {"now": now, "entries": ordered[:MAX_ENTRIES], "truncated": truncated or len(ordered) > MAX_ENTRIES,
            "freshness": freshness(ordered[:MAX_ENTRIES])}
