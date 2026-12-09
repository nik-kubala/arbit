"""Backendová read-only projekcia pre event diagnostiku redesign admina.

Transport (vlastní Main) volá `project_event_read(path, payload)` s už načítaným
JSON z legacy Inspectora (hub.event / hub.resolution / hub.diag) a ďalej
posúva len výstup tejto funkcie. Pozitívna allowlist schéma odvodená z reálneho
`hub.py` a `static/event_diag.js`: prechádzajú len typované skaláre a zoznamy
uvedené nižšie. Arbitrárne `extra`, URL, cookies/tokeny/session/auth polia
a nested report payloady sa zahadzujú – celá raw sa nikdy nerozbaľuje.

Sémantika:
- neplatný envelope (nie dict, chýba povinné pole, nesprávny typ povinného
  skalára/zoznamu) -> ValueError,
- prázdny/legitímne neprítomný obsah (null voliteľné polia, prázdne zoznamy,
  prázdne zdroje pri diag) -> platný výstup, nie chyba,
- riadok vnoreného zoznamu, ktorý nespĺňa schému, sa zahodí (nie zhodí celok).
"""
from __future__ import annotations

import math
from typing import Any

# ---------------------------------------------------------------------- skaláre

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _looks_sensitive(v: str) -> bool:
    low = v.lower()
    return bool(v.strip()) and ("://" in v or "cookie" in low or "authorization" in low
                                or "jsessionid" in low or "bearer " in low)


def _str_or_none(v: Any) -> str | None:
    if not isinstance(v, str) or _looks_sensitive(v):
        return None
    return v


def _num_or_none(v: Any) -> float | None:
    return float(v) if _is_num(v) else None


def _int_or_none(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _bool_or_none(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def _str_list(v: Any, cap: int = 40) -> list[str]:
    return [x for x in v if isinstance(x, str)][:cap] if isinstance(v, list) else []


def _envelope(payload: Any, required: tuple[str, ...], path: str) -> dict:
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: payload nie je objekt")
    for k in required:
        if k not in payload:
            raise ValueError(f"{path}: chýba povinné pole {k!r}")
    return payload


def _required_str(payload: dict, key: str, path: str) -> str:
    v = payload.get(key)
    if not isinstance(v, str):
        raise ValueError(f"{path}: {key!r} musí byť text")
    return v


def _required_num(payload: dict, key: str, path: str) -> float:
    v = payload.get(key)
    if not _is_num(v):
        raise ValueError(f"{path}: {key!r} musí byť číslo")
    return float(v)


def _required_list(payload: dict, key: str, path: str) -> list:
    v = payload.get(key)
    if not isinstance(v, list):
        raise ValueError(f"{path}: {key!r} musí byť zoznam")
    return v


def _counter_dict(v: Any, cap: int = 60) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(v, dict):
        for k, n in v.items():
            if isinstance(k, str) and isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                out[k] = n
                if len(out) >= cap:
                    break
    return out


# ---------------------------------------------------------------------- /api/event

def _semantics(v: Any, depth: int = 0) -> dict | None:
    if not isinstance(v, dict) or depth > 2:
        return None
    family, way, period, scope = v.get("family"), v.get("way"), v.get("period"), v.get("scope")
    if not isinstance(family, str) or not isinstance(period, str) or not isinstance(scope, str):
        return None
    if not (isinstance(way, int) and not isinstance(way, bool)):
        return None
    parts = []
    if isinstance(v.get("parts"), list):
        parts = [p for p in (_semantics(x, depth + 1) for x in v["parts"]) if p is not None][:10]
    return {"family": family, "way": way, "period": period, "scope": scope,
            "unit": _str_or_none(v.get("unit")), "line": _num_or_none(v.get("line")),
            "side": _str_or_none(v.get("side")), "parts": parts}


def _selection_row(s: Any) -> dict | None:
    if not isinstance(s, dict):
        return None
    sid, name = s.get("id"), s.get("name")
    if not isinstance(sid, str) or not isinstance(name, str):
        return None
    move = s.get("move")
    move_out = None
    if isinstance(move, list) and len(move) == 3 and all(_is_num(x) for x in move):
        move_out = [float(move[0]), float(move[1]), float(move[2])]
    return {"id": sid, "name": name, "role": _str_or_none(s.get("role")),
            "price": _num_or_none(s.get("price")), "status": _str_or_none(s.get("status")),
            "offered": _bool_or_none(s.get("offered")), "move": move_out,
            "new_at": _num_or_none(s.get("new_at"))}


def _removed_selection_row(s: Any) -> dict | None:
    if not isinstance(s, dict):
        return None
    sid, name = s.get("id"), s.get("name")
    if not isinstance(sid, str) or not isinstance(name, str):
        return None
    return {"id": sid, "name": name, "price": _num_or_none(s.get("price")),
            "removed_at": _num_or_none(s.get("removed_at"))}


def _market_row(m: Any) -> dict | None:
    if not isinstance(m, dict):
        return None
    mid, name = m.get("id"), m.get("name")
    if not isinstance(mid, str) or not isinstance(name, str):
        return None
    sels = m.get("selections")
    removed = m.get("removed_selections")
    return {"id": mid, "name": name, "type_id": _str_or_none(m.get("type_id")),
            "status": _str_or_none(m.get("status")), "semantics": _semantics(m.get("semantics")),
            "note": _str_or_none(m.get("note")),
            "observed_at": _num_or_none(m.get("observed_at")), "source_ts": _num_or_none(m.get("source_ts")),
            "transport": _str_or_none(m.get("transport")),
            "confirmed_at": _num_or_none(m.get("confirmed_at")), "max_age": _num_or_none(m.get("max_age")),
            "expires": _num_or_none(m.get("expires")),
            "key": _str_or_none(m.get("key")), "why": _str_or_none(m.get("why")),
            "detail": _str_or_none(m.get("detail")), "new_at": _num_or_none(m.get("new_at")),
            "status_change": _status_change(m.get("status_change")),
            "selections": [x for x in (_selection_row(s) for s in sels) if x] if isinstance(sels, list) else [],
            "removed_selections": [x for x in (_removed_selection_row(s) for s in removed) if x]
            if isinstance(removed, list) else []}


def _status_change(v: Any) -> dict | None:
    if not isinstance(v, dict):
        return None
    return {"from": _str_or_none(v.get("from")), "at": _num_or_none(v.get("at"))}


def _gone_row(g: Any) -> dict | None:
    if not isinstance(g, dict):
        return None
    gid, name = g.get("id"), g.get("name")
    if not isinstance(gid, str) or not isinstance(name, str):
        return None
    sels = g.get("selections")
    return {"id": gid, "name": name, "type_id": _str_or_none(g.get("type_id")),
            "status": _str_or_none(g.get("status")), "semantics": _semantics(g.get("semantics")),
            "removed_at": _num_or_none(g.get("removed_at")),
            "selections": [{"id": s.get("id"), "name": s.get("name"),
                             "price": _num_or_none(s.get("price")), "status": _str_or_none(s.get("status"))}
                            for s in sels if isinstance(s, dict)
                            and isinstance(s.get("id"), str) and isinstance(s.get("name"), str)]
            if isinstance(sels, list) else []}


def _history_row(e: Any) -> dict | None:
    if not isinstance(e, dict):
        return None
    q, t, k = e.get("q"), e.get("t"), e.get("k")
    if not (isinstance(q, int) and not isinstance(q, bool)) or not _is_num(t) or not isinstance(k, str):
        return None
    return {"q": q, "t": float(t), "k": k,
            "event": _str_or_none(e.get("e")) or _str_or_none(e.get("f")),
            "live": bool(e.get("l")) if isinstance(e.get("l"), bool) else False,
            "market_name": _str_or_none(e.get("mn")), "selection_name": _str_or_none(e.get("sn")),
            "from": _num_or_none(e.get("o")), "to": _num_or_none(e.get("n")),
            "note": _str_or_none(e.get("x")) or ""}


def _source_state(v: Any) -> dict | None:
    if not isinstance(v, dict):
        return None
    return {"usable": bool(v.get("usable")) if isinstance(v.get("usable"), bool) else False,
            "state": _str_or_none(v.get("state")), "reasons": _str_list(v.get("reasons")),
            "deadline": _num_or_none(v.get("deadline"))}


def _project_event(payload: Any) -> dict:
    path = "/api/event"
    p = _envelope(payload, ("now", "bookmaker", "source", "id", "markets", "history"), path)
    now = _required_num(p, "now", path)
    bookmaker = _required_str(p, "bookmaker", path)
    source = _required_str(p, "source", path)
    fid = _required_str(p, "id", path)
    markets = _required_list(p, "markets", path)
    history = _required_list(p, "history", path)
    gone = p.get("gone")
    return {
        "now": now, "bookmaker": bookmaker, "source": source, "id": fid,
        "name": _str_or_none(p.get("name")), "home": _str_or_none(p.get("home")),
        "away": _str_or_none(p.get("away")), "sport": _str_or_none(p.get("sport")),
        "sport_raw": _str_or_none(p.get("sport_raw")),
        "competition": _str_or_none(p.get("competition")),
        "competition_id": _str_or_none(p.get("competition_id")),
        "start": _num_or_none(p.get("start")), "live": _bool_or_none(p.get("live")),
        "status": _str_or_none(p.get("status")), "score": _str_or_none(p.get("score")),
        "clock": _str_or_none(p.get("clock")), "complete": _bool_or_none(p.get("complete")),
        "declared_markets": _int_or_none(p.get("declared_markets")),
        "observed_at": _num_or_none(p.get("observed_at")), "source_ts": _num_or_none(p.get("source_ts")),
        "confirmed_at": _num_or_none(p.get("confirmed_at")), "max_age": _num_or_none(p.get("max_age")),
        "received_at": _num_or_none(p.get("received_at")), "first_seen": _num_or_none(p.get("first_seen")),
        "removed_at": _num_or_none(p.get("removed_at")), "removed_why": _str_or_none(p.get("removed_why")),
        "fixture_rejection": _str_or_none(p.get("fixture_rejection")),
        "source_state": _source_state(p.get("source_state")),
        "also_in": _str_list(p.get("also_in")),
        "new_sec": _num_or_none(p.get("new_sec")),
        "markets": [x for x in (_market_row(m) for m in markets) if x],
        "gone": [x for x in (_gone_row(g) for g in gone) if x] if isinstance(gone, list) else [],
        "history": [x for x in (_history_row(e) for e in history) if x],
    }


# ---------------------------------------------------------------------- /api/resolution

def _carrier_row(c: Any) -> dict | None:
    if not isinstance(c, dict):
        return None
    stream = c.get("stream")
    if not isinstance(stream, str):
        return None
    return {"stream": stream,
            "available": bool(c.get("available")) if isinstance(c.get("available"), bool) else False,
            "why": _str_list(c.get("why")), "priority": _int_or_none(c.get("priority")),
            "live": _bool_or_none(c.get("live")), "confirmed_at": _num_or_none(c.get("confirmed_at")),
            "complete": _bool_or_none(c.get("complete")), "markets": _int_or_none(c.get("markets")),
            "name": _str_or_none(c.get("name")), "sport": _str_or_none(c.get("sport")),
            "home": _str_or_none(c.get("home")), "away": _str_or_none(c.get("away")),
            "start": _num_or_none(c.get("start"))}


def _res_market_row(m: Any) -> dict | None:
    if not isinstance(m, dict):
        return None
    mid, name = m.get("id"), m.get("name")
    if not isinstance(mid, str) or not isinstance(name, str):
        return None
    sels = m.get("selections")
    return {"id": mid, "name": name, "status": _str_or_none(m.get("status")),
            "key": _str_or_none(m.get("key")), "why": _str_or_none(m.get("why")),
            "detail": _str_or_none(m.get("detail")), "stream": _str_or_none(m.get("stream")),
            "copies": _str_list(m.get("copies")), "confirmed_at": _num_or_none(m.get("confirmed_at")),
            "selections": [x for x in (_selection_row(s) for s in sels) if x] if isinstance(sels, list) else []}


def _excluded_row(x: Any) -> dict | None:
    if not isinstance(x, dict):
        return None
    xid = x.get("id")
    if not isinstance(xid, str):
        return None
    detail = x.get("detail")
    return {"id": xid, "stream": _str_or_none(x.get("stream")),
            "reason": _str_or_none(x.get("reason")),
            "detail": detail if isinstance(detail, str) else None,
            "copies": _str_list(x.get("copies"))}


def _project_resolution(payload: Any) -> dict:
    path = "/api/resolution"
    p = _envelope(payload, ("now", "bookmaker", "id", "carriers", "markets", "excluded_markets"), path)
    now = _required_num(p, "now", path)
    bookmaker = _required_str(p, "bookmaker", path)
    fid = _required_str(p, "id", path)
    carriers = _required_list(p, "carriers", path)
    markets = _required_list(p, "markets", path)
    excluded = _required_list(p, "excluded_markets", path)
    return {
        "now": now, "bookmaker": bookmaker, "id": fid,
        "live": _bool_or_none(p.get("live")), "header": _str_or_none(p.get("header")),
        "reason": _str_or_none(p.get("reason")), "detail": _str_or_none(p.get("detail")),
        "fixture_rejection": _str_or_none(p.get("fixture_rejection")),
        "carriers": [x for x in (_carrier_row(c) for c in carriers) if x],
        "markets": [x for x in (_res_market_row(m) for m in markets) if x],
        "excluded_markets": [x for x in (_excluded_row(x) for x in excluded) if x],
    }


# ---------------------------------------------------------------------- /api/diag

def _reject_row(r: Any) -> list | None:
    # (čas, čo, dôvod) – voľné texty adaptéra; prepisujeme na čas + kategóriu
    # podľa prefixu druhého poľa, dôvod sa nikdy nepreposiela.
    if not isinstance(r, (list, tuple)) or len(r) != 3:
        return None
    t, a, _b = r
    if not _is_num(t) or not isinstance(a, str):
        return None
    if a == "batch":
        kind = "batch"
    elif a.startswith("fixture "):
        kind = "fixture"
    elif a.startswith("market "):
        kind = "market"
    else:
        return None
    return [float(t), kind]


def _diag_source_row(s: Any) -> dict | None:
    if not isinstance(s, dict):
        return None
    source = s.get("source")
    if not isinstance(source, str) or not source:
        return None
    got = s.get("collected") if isinstance(s.get("collected"), dict) else {}
    mk = s.get("markets") if isinstance(s.get("markets"), dict) else {}
    tr = s.get("transport") if isinstance(s.get("transport"), dict) else {}
    age = s.get("confirmed_age") if isinstance(s.get("confirmed_age"), dict) else {}
    counters = s.get("store") if isinstance(s.get("store"), dict) else {}
    declared = s.get("declared") if isinstance(s.get("declared"), dict) else None
    pending = s.get("pending") if isinstance(s.get("pending"), dict) else None
    shortfall = s.get("market_shortfall")
    return {
        "source": source, "usable": bool(s.get("usable")) if isinstance(s.get("usable"), bool) else False,
        "state": _str_or_none(s.get("state")), "reasons": _str_list(s.get("reasons")),
        "epoch": _str_or_none(s.get("epoch")), "seq": _int_or_none(s.get("seq")),
        "collected": {"sports": _int_or_none(got.get("sports")), "competitions": _int_or_none(got.get("competitions")),
                      "fixtures": _int_or_none(got.get("fixtures")), "live": _int_or_none(got.get("live")),
                      "markets": _int_or_none(got.get("markets")), "selections": _int_or_none(got.get("selections")),
                      "offered": _int_or_none(got.get("offered"))},
        "declared": {k: v for k, v in declared.items() if isinstance(k, str) and _is_num(v)} if declared else None,
        "pending": {k: v for k, v in pending.items() if isinstance(k, str) and _is_num(v)} if pending else None,
        "discovery_complete": _bool_or_none(s.get("discovery_complete")),
        "classified_markets": _int_or_none(s.get("classified_markets")),
        "partial_fixtures": _int_or_none(s.get("partial_fixtures")),
        "expired": _int_or_none(s.get("expired")),
        "confirmed_age": {"median": _num_or_none(age.get("median")), "max": _num_or_none(age.get("max"))}
        if age else None,
        "market_shortfall": [{"fixture": x.get("fixture"), "declared": _int_or_none(x.get("declared")),
                               "collected": _int_or_none(x.get("collected"))}
                              for x in shortfall if isinstance(x, dict) and isinstance(x.get("fixture"), str)][:10]
        if isinstance(shortfall, list) else [],
        "problems": _str_list(s.get("problems")),
        "rejects": [r for r in (_reject_row(x) for x in s.get("rejects", [])) if r] if isinstance(s.get("rejects"), list) else [],
        "store": {k: v for k, v in counters.items() if isinstance(k, str) and _is_num(v)},
        "markets": {"stale": _int_or_none(mk.get("stale")), "suspended": _int_or_none(mk.get("suspended")),
                    "closed": _int_or_none(mk.get("closed")), "unclassified": _int_or_none(mk.get("unclassified")),
                    "removed_recent": _int_or_none(mk.get("removed_recent"))},
        "transport": {k: v for k, v in tr.items() if isinstance(k, str) and _is_num(v)},
        "duplicate_fixture_count": _int_or_none(s.get("duplicate_fixture_count")),
        "duplicate_fixtures": [{"key": x.get("key"), "ids": _str_list(x.get("ids"))}
                                for x in s.get("duplicate_fixtures", []) if isinstance(x, dict)
                                and isinstance(x.get("key"), str)][:20]
        if isinstance(s.get("duplicate_fixtures"), list) else [],
    }


def _report_row(r: Any) -> dict | None:
    if not isinstance(r, dict):
        return None
    return {"fixtures": _int_or_none(r.get("fixtures")), "events": _int_or_none(r.get("events")),
            "markets": _int_or_none(r.get("markets")), "markets_exported": _int_or_none(r.get("markets_exported")),
            "quotes": _int_or_none(r.get("quotes")),
            "fixture_rejections": _counter_dict(r.get("fixture_rejections")),
            "market_rejections": _counter_dict(r.get("market_rejections"))}


def _resources_row(r: Any) -> dict | None:
    if not isinstance(r, dict):
        return None
    h = r.get("history") if isinstance(r.get("history"), dict) else {}
    return {"batches": _int_or_none(r.get("batches")), "fixtures_in": _int_or_none(r.get("fixtures_in")),
            "bytes_in": _int_or_none(r.get("bytes_in")), "ingest_ms_avg": _num_or_none(r.get("ingest_ms_avg")),
            "backpressure_sec": _num_or_none(r.get("backpressure_sec")), "last_batch": _num_or_none(r.get("last_batch")),
            "tracked_fixtures": _int_or_none(r.get("tracked_fixtures")), "seq": _int_or_none(r.get("seq")),
            "process_rss_peak_mb": _num_or_none(r.get("process_rss_peak_mb")),
            "history": {"rows": _int_or_none(h.get("rows")), "bytes": _int_or_none(h.get("bytes")),
                        "pending": _int_or_none(h.get("pending")), "errors": _int_or_none(h.get("errors")),
                        "paused": _bool_or_none(h.get("paused")), "first_q": _int_or_none(h.get("first_q")),
                        "last_q": _int_or_none(h.get("last_q")), "missing": _int_or_none(h.get("missing"))}}


def _project_diag(payload: Any) -> dict:
    path = "/api/diag"
    p = _envelope(payload, ("now", "bookmaker", "sources", "reports", "transport", "resources"), path)
    now = _required_num(p, "now", path)
    bookmaker = _required_str(p, "bookmaker", path)
    sources = _required_list(p, "sources", path)
    reports = p.get("reports")
    if not isinstance(reports, dict):
        raise ValueError(f"{path}: 'reports' musí byť objekt")
    transport = _required_list(p, "transport", path)
    return {
        "now": now, "bookmaker": bookmaker,
        "sources": [x for x in (_diag_source_row(s) for s in sources) if x],
        "reports": {"prematch": _report_row(reports.get("prematch")), "live": _report_row(reports.get("live"))},
        "transport": [x for x in (_history_row(e) for e in transport) if x],
        "resources": _resources_row(p.get("resources")),
    }


_PROJECTORS = {"/api/event": _project_event, "/api/resolution": _project_resolution, "/api/diag": _project_diag}


def project_event_read(path: str, payload: Any) -> dict:
    """Premietne legacy payload podľa pozitívnej allowlist schémy.

    `path` ∈ {/api/event, /api/resolution, /api/diag}; neznáma cesta, neplatný
    envelope alebo nesprávny typ povinného poľa -> ValueError. Prázdny obsah
    (null voliteľné polia, prázdne zoznamy) nie je chyba.
    """
    fn = _PROJECTORS.get(path)
    if fn is None:
        raise ValueError(f"nepodporovaná cesta: {path!r}")
    return fn(payload)
