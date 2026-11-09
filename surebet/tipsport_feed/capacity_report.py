"""Report kapacity merania z jednotného záznamu receivera (``--record``) a série monitora.

Report číta oba kanály záznamu (živý a merací), zlúči karty aj generácie a úplnosť/drift
testovacích zápasov prepočíta nezávisle z obsahu správ cez ``capacity.py`` (nie z odvodených
capacity JSON). Všetko je offline a deterministické: žiadne siete, žiadne nové závislosti.

    python -m surebet.tipsport_feed.capacity_report --record capture.jsonl [--series series.jsonl]
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from .capacity import (MATCH_CLASSES, drift_between, namespace_class, namespace_match_id,
                       parse_frame_event, parse_lm_body, parse_uo_entries, snapshot_odds,
                       snapshot_summary, table_coverage)
from .match_experiment import analyze_record

MAX_EXAMPLES = 5
FULL_LABEL = "ÚPLNÁ – bez protidôkazu"
LOSS_LABEL = "ÚPLNÁ – strata merania"
INCOMPLETE_LABEL = "NEÚPLNÁ – UO mimo snímky"
DRIFT_LABEL = "DRIFT – nepozorované zmeny"
SNAPSHOT_ONLY_LABEL = "IBA SNÍMKA"
NO_SNAPSHOT_LABEL = "BEZ SNÍMKY"


class ReportError(ValueError):
    """Používateľská chyba vstupu; CLI ju hlási po slovensky s návratovým kódom 2."""


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _int(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _max_time(current: float | None, value: float | None) -> float | None:
    if value is None:
        return current
    return value if current is None else max(current, value)


def _stats(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "mean": None, "median": None, "p95": None, "max": None}
    return {"count": len(values), "mean": statistics.mean(values), "median": statistics.median(values),
            "p95": _percentile(values, 0.95), "max": max(values)}


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def _order_key(item: dict) -> tuple[float, float, int]:
    at = item.get("at")
    received = item.get("received_at")
    return (float(at) if _is_num(at) else float("inf"),
            float(received) if _is_num(received) else float("inf"), item["order"])


# --------------------------------------------------------------------------- vstupy

def load_record(path: Path) -> dict:
    """JSONL záznam receivera; poškodené/prázdne riadky sa tolerantne preskočia."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReportError(f"záznam sa nedá prečítať ({path}): {error}")
    rows, skipped = [], 0
    for line in text.splitlines():
        if not line.strip():
            skipped += 1
            continue
        try:
            row = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(row, dict) or not (
                isinstance(row.get("message"), dict)
                or (row.get("channel") == "measure_receipt" and isinstance(row.get("receipt"), dict))):
            skipped += 1
            continue
        rows.append(row)
    if not rows:
        raise ReportError(f"záznam neobsahuje žiadne použiteľné riadky: {path}")
    return {"rows": rows, "skipped": skipped, "path": str(path)}


def load_series(path: Path) -> list[dict]:
    """JSONL séria monitora; chýbajúce kľúče aj null hodnoty sa tolerujú."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReportError(f"sériu sa nedá prečítať ({path}): {error}")
    samples = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            samples.append(row)
    if not samples:
        raise ReportError(f"séria neobsahuje žiadne použiteľné vzorky: {path}")
    return samples


# --------------------------------------------------------------------------- agregácia záznamu

def _new_source(tab_id: int | None) -> dict:
    return {"tab_id": tab_id, "generations": set(), "paths": set(), "modes": set(),
            "ns": {}, "joins": {},
            "ws": {"open": 0, "closed": 0, "errors": 0, "refused": 0},
            "http": {"403": 0, "429": 0, "4xx": 0, "5xx": 0},
            "frames": {"rx": None, "tx": None}, "events": {},
            "uo": None, "lm": None, "uo_last_at": None, "lm_last_at": None,
            "seq": None, "seq_resets": 0, "gaps": [], "http_log": [], "refused": [], "ws_errors": [],
            "live_open": 0, "live_rest": {}, "active": None, "age_samples": []}


def _new_ns(name: str) -> dict:
    return {"class": namespace_class(name), "connects": 0, "rx": None, "tx": None,
            "events": {}, "first_at": None, "last_at": None}


def _collect_measure(source: dict, tab_id: int | None, generation: int | None, message: dict,
                     at: float | None, received: float | None, order: int,
                     lm_messages: list, uo_frames: list) -> None:
    seq = _int(message.get("seq"))
    if seq is not None:
        # Poradie je per karta: hub prenáša measure_last_seq cez navigáciu v tej istej karte.
        last = source["seq"]
        if last is not None and seq > last + 1:
            source["gaps"].append({"at": received if received is not None else at,
                                   "lost": seq - last - 1, "expected": last + 1, "received": seq,
                                   "generation": generation})
        elif last is not None and seq <= last:
            source["seq_resets"] += 1             # reštart receivera v tom istom zázname (append)
        source["seq"] = seq
    kind = message.get("type")
    if kind == "measure_start":
        source["active"] = True
    elif kind == "measure_stop":
        source["active"] = False
    elif kind == "ns_seen":
        name = message.get("namespace")
        if not isinstance(name, str) or not name:
            return
        entry = source["ns"].setdefault(name, _new_ns(name))
        entry["connects"] += 1
        if entry["first_at"] is None:
            entry["first_at"] = at
        entry["last_at"] = _max_time(entry["last_at"], at)
    elif kind == "ns_join":
        name, event = message.get("namespace"), message.get("event")
        if not isinstance(name, str) or not isinstance(event, str):
            return
        room = message.get("room") if isinstance(message.get("room"), str) else None
        entry = source["joins"].setdefault(name, {"event": event, "room": None, "count": None,
                                                  "messages": 0, "last_at": None})
        entry["event"] = event
        if room is not None:
            entry["room"] = room
        entry["messages"] += 1
        entry["last_at"] = _max_time(entry["last_at"], at)
    elif kind == "rest_status":
        source["http_log"].append({"at": at, "request_path": message.get("request_path"),
                                   "status": _int(message.get("status")), "tab_id": tab_id})
    elif kind == "ws_refused":
        source["refused"].append({"at": at, "request_path": message.get("request_path"),
                                  "error": str(message.get("error") or "neznámy dôvod"), "tab_id": tab_id})
    elif kind == "rest_measure":
        match_id = _int(message.get("match_id"))
        if match_id is None or _int(message.get("status")) != 200:
            return
        snapshot = parse_lm_body(message.get("body"))
        if snapshot is None:
            return
        lm_messages.append({"match_id": match_id, "at": at, "received_at": received, "order": order,
                            "tab_id": tab_id, "generation": generation,
                            "request_path": message.get("request_path"),
                            "snapshot": snapshot, "summary": snapshot_summary(snapshot)})
    elif kind == "ws_test":
        frame = message.get("frame")
        if not isinstance(frame, str):
            return
        match_id = _int(message.get("match_id"))
        if match_id is None:
            name = message.get("namespace")
            match_id = namespace_match_id(name) if isinstance(name, str) else None
        if match_id is None:
            return
        event = message.get("event") if isinstance(message.get("event"), str) else None
        entries = parse_uo_entries(frame) if event == "UO" else None
        uo_frames.append({"match_id": match_id, "at": at, "received_at": received, "order": order,
                          "tab_id": tab_id, "namespace": message.get("namespace"), "event": event,
                          "entries": entries})


def _merge_heartbeat(source: dict, block: dict, received: float | None) -> None:
    if "active" in block:
        source["active"] = bool(block.get("active"))
    ns_block = block.get("ns")
    if isinstance(ns_block, dict):
        for name, entry in ns_block.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            current = source["ns"].setdefault(name, _new_ns(name))
            if _is_num(entry.get("rx")):
                current["rx"] = max(current["rx"] or 0, int(entry["rx"]))
            if _is_num(entry.get("tx")):
                current["tx"] = max(current["tx"] or 0, int(entry["tx"]))
            sub = entry.get("events")
            if isinstance(sub, dict):
                for event_name, count in sub.items():
                    if isinstance(event_name, str) and _is_num(count):
                        current["events"][event_name] = max(current["events"].get(event_name, 0), int(count))
            if _is_num(entry.get("last")):
                current["last_at"] = _max_time(current["last_at"], float(entry["last"]))
    joins_block = block.get("joins")
    if isinstance(joins_block, dict):
        for name, entry in joins_block.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            current = source["joins"].setdefault(name, {"event": "JOIN_ROOM", "room": None,
                                                        "count": None, "messages": 0, "last_at": None})
            if isinstance(entry.get("event"), str):
                current["event"] = entry["event"]
            if isinstance(entry.get("room"), str):
                current["room"] = entry["room"]
            if _is_num(entry.get("count")):
                current["count"] = max(current["count"] or 0, int(entry["count"]))
            if _is_num(entry.get("last")):
                current["last_at"] = _max_time(current["last_at"], float(entry["last"]))
    for name, keys in (("ws", ("open", "closed", "errors", "refused")),
                       ("http", ("403", "429", "4xx", "5xx"))):
        wanted = block.get(name)
        if isinstance(wanted, dict):
            for key in keys:
                if _is_num(wanted.get(key)):
                    source[name][key] = max(source[name][key], int(wanted[key]))
    frames = block.get("frames")
    if isinstance(frames, dict):
        for key in ("rx", "tx"):
            if _is_num(frames.get(key)):
                source["frames"][key] = max(source["frames"][key] or 0, int(frames[key]))
    events = block.get("events")
    if isinstance(events, dict):
        for event_name, count in events.items():
            if isinstance(event_name, str) and _is_num(count):
                source["events"][event_name] = max(source["events"].get(event_name, 0), int(count))
    for key in ("uo", "lm"):
        if _is_num(block.get(key)):
            source[key] = max(source[key] or 0, int(block[key]))
    for key, target in (("uo_last", "uo_last_at"), ("lm_last", "lm_last_at")):
        if _is_num(block.get(key)):
            source[target] = _max_time(source[target], float(block[key]))
    if received is not None:
        last = _max_time(source["uo_last_at"], source["lm_last_at"])
        if last is not None and received >= last:
            source["age_samples"].append(received - last)


def _collect_live(source: dict, message: dict, at: float | None, received: float | None, order: int,
                  event_times: list[float]) -> None:
    block = message.get("measure")
    if isinstance(block, dict):
        _merge_heartbeat(source, block, received)
    kind = message.get("type")
    if kind == "rest":
        endpoint = message.get("endpoint")
        if endpoint in ("entities", "odds") and isinstance(message.get("body"), dict):
            source["live_rest"][endpoint] = {"body": message["body"], "order": order}
    elif kind == "ws_event":
        event = parse_frame_event(message.get("frame") if isinstance(message.get("frame"), str) else "")
        if event in ("LE", "LMEG") and at is not None:
            event_times.append(at)
    elif kind == "ws_open":
        source["live_open"] += 1
    elif kind == "ws_error":
        source["ws_errors"].append({"at": at, "error": str(message.get("error") or "neznáma chyba")})


def _source_view(source: dict) -> dict:
    classes: Counter = Counter()
    connects = 0
    rx = tx = None
    events: dict[str, int] = {}
    match_rooms: set[int] = set()
    observed_names: set[str] = set()
    for name, entry in source["ns"].items():
        classes[entry["class"]] += 1
        connects += entry["connects"]
        if entry["rx"] is not None:
            rx = (rx or 0) + entry["rx"]
        if entry["tx"] is not None:
            tx = (tx or 0) + entry["tx"]
        for event_name, count in entry["events"].items():
            events[event_name] = events.get(event_name, 0) + count
        if entry["class"] in MATCH_CLASSES:
            match_id = namespace_match_id(name)
            if match_id is not None:
                match_rooms.add(match_id)
            if any(entry["events"].values()):
                observed_names.add(name)
    for event_name, count in source["events"].items():
        events[event_name] = max(events.get(event_name, 0), count)
    joins_by_room: dict[str, int] = {}
    requested = 0
    join_messages = 0
    for entry in source["joins"].values():
        value = max(entry["count"], entry["messages"]) if entry["count"] is not None else entry["messages"]
        requested += value
        join_messages += entry["messages"]
        room = entry["room"] or "?"
        joins_by_room[room] = joins_by_room.get(room, 0) + value
    return {"tab_id": source["tab_id"], "generations": sorted(source["generations"]),
            "paths": sorted(source["paths"]), "modes": sorted(source["modes"]),
            "ns_classes": dict(sorted(classes.items(), key=lambda item: (-item[1], item[0]))),
            "namespaces": len(source["ns"]), "connects": connects,
            "rx": rx, "tx": tx, "frames": dict(source["frames"]),
            "ws": dict(source["ws"]), "http": dict(source["http"]), "events": events,
            "uo": source["uo"], "lm": source["lm"],
            "uo_last_at": source["uo_last_at"], "lm_last_at": source["lm_last_at"],
            "join_requested": requested, "join_messages": join_messages,
            "joins_by_room": joins_by_room, "join_namespaces": sorted(source["joins"]),
            "match_rooms": sorted(match_rooms), "observed_names": sorted(observed_names),
            "active": source["active"], "gaps": list(source["gaps"]),
            "seq_resets": source["seq_resets"],
            "age_samples": list(source["age_samples"])}


def _source_order(key: Any) -> tuple:
    return (0, key, "") if isinstance(key, int) else (1, 0, str(key))


def _collect(record: dict) -> dict:
    sources: dict[Any, dict] = {}
    lm_messages: list[dict] = []
    uo_frames: list[dict] = []
    event_times: list[float] = []
    started_at = ended_at = None
    for order, row in enumerate(record["rows"]):
        message = row["receipt"] if row.get("channel") == "measure_receipt" else row["message"]
        ident = row.get("source") if isinstance(row.get("source"), dict) else {}
        tab_id = _int(ident.get("tab_id"))
        key = tab_id if tab_id is not None else "neznámy"
        source = sources.setdefault(key, _new_source(tab_id))
        generation = _int(ident.get("generation"))
        if generation is not None:
            source["generations"].add(generation)
        if isinstance(ident.get("path"), str):
            source["paths"].add(ident["path"])
        if isinstance(ident.get("mode"), str):
            source["modes"].add(ident["mode"])
        received = row.get("received_at") if _is_num(row.get("received_at")) else None
        at = message.get("at") if _is_num(message.get("at")) else received
        if received is not None:
            started_at = received if started_at is None else min(started_at, received)
            ended_at = received if ended_at is None else max(ended_at, received)
        if row.get("channel") in ("measure", "measure_receipt"):
            _collect_measure(source, tab_id, generation, message, at, received, order,
                             lm_messages, uo_frames)
        else:
            _collect_live(source, message, at, received, order, event_times)
    views = []
    join_names: set[str] = set()
    observed_names: set[str] = set()
    match_rooms: set[int] = set()
    frames = {"rx": None, "tx": None}
    events: dict[str, int] = {}
    ws_totals = {"open": 0, "closed": 0, "errors": 0, "refused": 0}
    http_totals = {"403": 0, "429": 0, "4xx": 0, "5xx": 0}
    joins_total = 0
    joins_by_room: dict[str, int] = {}
    connects_total = 0
    ns_seen_messages = 0
    http_log: list[dict] = []
    refused: list[dict] = []
    ws_errors: list[dict] = []
    gaps: list[dict] = []
    age_samples: list[float] = []
    live_open_messages = 0
    live_rest: dict[str, dict] = {"entities": None, "odds": None}
    for key in sorted(sources, key=_source_order):
        source = sources[key]
        view = _source_view(source)
        views.append(view)
        join_names.update(source["joins"])
        observed_names.update(view["observed_names"])
        match_rooms.update(view["match_rooms"])
        joins_total += view["join_requested"]
        connects_total += view["connects"]
        ns_seen_messages += view["connects"]
        for room, count in view["joins_by_room"].items():
            joins_by_room[room] = joins_by_room.get(room, 0) + count
        for name, count in view["events"].items():
            events[name] = events.get(name, 0) + count
        for name, count in view["ws"].items():
            ws_totals[name] += count
        for name, count in view["http"].items():
            http_totals[name] += count
        for name in ("rx", "tx"):
            if view["frames"][name] is not None:
                frames[name] = (frames[name] or 0) + view["frames"][name]
        http_log.extend(source["http_log"])
        refused.extend(source["refused"])
        ws_errors.extend(source["ws_errors"])
        age_samples.extend(view["age_samples"])
        gaps.extend({**gap, "tab_id": view["tab_id"]} for gap in source["gaps"])
        live_open_messages += source["live_open"]
        for endpoint in ("entities", "odds"):
            candidate = source["live_rest"].get(endpoint)
            current = live_rest[endpoint]
            if candidate is not None and (current is None or candidate["order"] > current["order"]):
                live_rest[endpoint] = candidate
    return {"sources": views, "lm_messages": lm_messages, "uo_frames": uo_frames,
            "event_times": sorted(event_times), "started_at": started_at, "ended_at": ended_at,
            "gaps": gaps, "age_samples": age_samples, "http_log": http_log, "refused": refused,
            "ws_errors": ws_errors, "live_open_messages": live_open_messages,
            "frames": frames, "events": events, "ws": ws_totals, "http": http_totals,
            "joins_total": joins_total, "joins_by_room": joins_by_room,
            "join_namespaces": len(join_names), "connects": connects_total,
            "ns_seen_messages": ns_seen_messages,
            "test_frames": len(uo_frames),
            "match_rooms": sorted(match_rooms), "observed_names": sorted(observed_names),
            "live_rest": {name: (value["body"] if value else None) for name, value in live_rest.items()}}


# --------------------------------------------------------------------------- séria monitora

def _series_pairs(samples: list[dict], section: str, key: str) -> list[tuple[float, float]]:
    pairs = []
    for sample in samples:
        block = sample.get(section)
        if isinstance(block, dict) and _is_num(block.get(key)) and _is_num(sample.get("t")):
            pairs.append((float(sample["t"]), float(block[key])))
    return pairs


def _series_max(samples: list[dict], section: str, key: str) -> float | None:
    values = [value for _, value in _series_pairs(samples, section, key)]
    return max(values) if values else None


def _series_analysis(samples: list[dict]) -> dict:
    times = [float(sample["t"]) for sample in samples if _is_num(sample.get("t"))]
    duration = max(times) - min(times) if len(times) >= 2 else 0.0
    statuses: Counter = Counter()
    for sample in samples:
        receiver = sample.get("receiver")
        if isinstance(receiver, dict) and isinstance(receiver.get("status"), str):
            statuses[receiver["status"]] += 1
    phases: Counter = Counter()
    for sample in samples:
        if isinstance(sample.get("phase"), str) and sample["phase"]:
            phases[sample["phase"]] += 1
    rates: list[float] = []
    resets = 0
    for previous, current in zip(samples, samples[1:]):
        before = _series_max([previous], "counters", "updates_received")
        after = _series_max([current], "counters", "updates_received")
        t_before = previous.get("t") if _is_num(previous.get("t")) else None
        t_after = current.get("t") if _is_num(current.get("t")) else None
        if before is None or after is None or t_before is None or t_after is None or t_after <= t_before:
            continue
        if after < before:
            resets += 1
            continue
        rates.append((after - before) / (t_after - t_before))
    procs: dict[str, dict] = {}
    for key in ("chrome_ram_mb", "chrome_cpu_percent", "receiver_ram_mb", "receiver_cpu_percent"):
        pairs = _series_pairs(samples, "procs", key)
        values = [value for _, value in pairs]
        entry = {"peak": max(values) if values else None,
                 "median": statistics.median(values) if values else None, "count": len(values)}
        if key == "chrome_ram_mb" and len(pairs) >= 2 and pairs[-1][0] > pairs[0][0]:
            entry["growth_per_hour"] = (pairs[-1][1] - pairs[0][1]) / (pairs[-1][0] - pairs[0][0]) * 3600.0
        procs[key] = entry
    metrics_max = {key: _series_max(samples, "metrics", key) for key in
                   ("matches", "loaded_matches", "selections", "available", "test_full", "test_current",
                    "test_drift_missed", "test_unknown_opps", "namespaces", "rooms_with_observed_updates",
                    "lost_versions", "errors")}
    counters_max = {key: _series_max(samples, "counters", key) for key in
                    ("updates_received", "joins", "uo", "lm", "frames_rx", "ws_open", "ws_closed",
                     "ws_errors", "ws_refused", "http_403", "http_429", "measure_lost")}
    update_age = [value for _, value in _series_pairs(samples, "metrics", "update_age")]
    receiver_errors: Counter = Counter()
    for sample in samples:
        if isinstance(sample.get("receiver_error"), str) and sample["receiver_error"]:
            receiver_errors[sample["receiver_error"]] += 1
    return {"samples": len(samples), "duration": duration,
            "phase": phases.most_common(1)[0][0] if phases else None,
            "status_histogram": dict(statuses.most_common()),
            "rates": _stats(rates), "rate_count": len(rates), "resets": resets,
            "procs": procs, "metrics_max": metrics_max, "counters_max": counters_max,
            "update_age": _stats(update_age), "receiver_errors": dict(receiver_errors),
            "times": times}


# --------------------------------------------------------------------------- testovacie zápasy

def _new_test_match(match_id: int) -> dict:
    return {"match_id": match_id, "snapshots": [], "frames": []}


def _test_matches(lm_messages: list[dict], uo_frames: list[dict], gaps: list[dict]) -> list[dict]:
    matches: dict[int, dict] = {}
    for item in lm_messages:
        entry = matches.setdefault(item["match_id"], _new_test_match(item["match_id"]))
        entry["snapshots"].append(item)
    for item in uo_frames:
        entry = matches.setdefault(item["match_id"], _new_test_match(item["match_id"]))
        entry["frames"].append(item)
    result = []
    for match_id in sorted(matches):
        entry = matches[match_id]
        snapshots = sorted(entry["snapshots"], key=_order_key)
        frames = sorted(entry["frames"], key=_order_key)
        first = snapshots[0]["snapshot"] if snapshots else None
        known = set(snapshot_odds(first)) if first is not None else set()
        uo_odds: dict[int, float | None] = {}
        uo_messages = 0
        unparsed = 0
        for frame in frames:
            if frame["event"] != "UO":
                continue
            if frame["entries"] is None:
                unparsed += 1
                continue
            uo_messages += 1
            for item in frame["entries"]:
                if item["odd"] is not None:
                    uo_odds[item["opp_id"]] = item["odd"]
                else:
                    uo_odds.setdefault(item["opp_id"], None)
        unknown = [opp for opp in sorted(uo_odds) if opp not in known]
        coverage = table_coverage(first, set(uo_odds)) if first is not None else []
        coverage = sorted(coverage, key=lambda table: (-table["updated"], table["name"] or ""))
        drift = None
        for previous, control in zip(snapshots, snapshots[1:]):
            observed = {}
            for frame in frames:
                if not (_order_key(previous) < _order_key(frame) <= _order_key(control)):
                    continue
                for item in frame["entries"] or []:
                    if item["odd"] is not None:
                        observed[item["opp_id"]] = item["odd"]
            interval = drift_between(previous["snapshot"], control["snapshot"], observed)
            if drift is None:
                drift = interval
            else:
                for key in ("changed", "covered", "missed_count"):
                    drift[key] += interval[key]
                drift["missed"] = sorted(set(drift["missed"]) | set(interval["missed"]))[:10]
        tabs = {snapshot["tab_id"] for snapshot in snapshots} | {frame["tab_id"] for frame in frames}
        first_time = None
        if snapshots:
            first_time = (snapshots[0]["received_at"] if snapshots[0]["received_at"] is not None
                          else snapshots[0]["at"])
        loss_after = any(gap["at"] is not None and first_time is not None
                         and gap["at"] >= first_time and gap["tab_id"] in tabs for gap in gaps)
        if first is None:
            label = NO_SNAPSHOT_LABEL
        elif unknown:
            label = INCOMPLETE_LABEL
        elif len(snapshots) == 1:
            label = SNAPSHOT_ONLY_LABEL
        elif drift is not None and drift["missed_count"] > 0:
            label = DRIFT_LABEL
        elif loss_after:
            label = LOSS_LABEL
        else:
            label = FULL_LABEL
        result.append({"match_id": match_id, "label": label, "sources": sorted(tabs, key=str),
                       "snapshots": [{"at": snapshot["at"], "received_at": snapshot["received_at"],
                                      "version": snapshot["summary"]["version"],
                                      "tables": snapshot["summary"]["tables"],
                                      "cells": snapshot["summary"]["cells"],
                                      "active_cells": snapshot["summary"]["active_cells"],
                                      "tab_id": snapshot["tab_id"],
                                      "request_path": snapshot["request_path"]} for snapshot in snapshots],
                       "frames": len(frames), "uo_messages": uo_messages, "unparsed_uo_frames": unparsed,
                       "uo_opps": len(uo_odds), "unknown": unknown, "unknown_count": len(unknown),
                       "coverage": coverage, "drift": drift, "loss_after_first_snapshot": loss_after,
                       "first_snapshot_at": snapshots[0]["at"] if snapshots else None,
                       "last_frame_at": max((frame["at"] for frame in frames if frame["at"] is not None),
                                            default=None)})
    return result


def _patches_value(body: Any) -> Any:
    patches = body.get("patches") if isinstance(body, dict) else None
    if isinstance(patches, list) and patches and isinstance(patches[0], dict):
        return patches[0].get("value")
    return None


def _has_price_cell(group: dict) -> bool:
    event_groups = group.get("eventGroups")
    if not isinstance(event_groups, list):
        return False
    for event_group in event_groups:
        if not isinstance(event_group, dict):
            continue
        cells = event_group.get("cells")
        if not isinstance(cells, list):
            continue
        for cell in cells:
            if isinstance(cell, dict) and isinstance(cell.get("info"), dict):
                return True
    return False


def _record_match_counts(live_rest: dict) -> dict:
    result = {"entities": None, "odds": None}
    entities = _patches_value(live_rest.get("entities"))
    matches = entities.get("matches") if isinstance(entities, dict) else None
    if isinstance(matches, list):
        result["entities"] = len(matches)
    odds = _patches_value(live_rest.get("odds"))
    groups = odds.get("matchEventGroups") if isinstance(odds, dict) else None
    if isinstance(groups, list):
        result["odds"] = sum(1 for group in groups if isinstance(group, dict) and _has_price_cell(group))
    return result


# --------------------------------------------------------------------------- report

def build_report(record_path: str | None, series_path: str | None = None,
                 phase: str | None = None) -> dict:
    if not record_path:
        raise ReportError("chýba povinný parameter --record CESTA (záznam receivera)")
    record_file = Path(record_path)
    if not record_file.exists():
        raise ReportError(f"záznam neexistuje: {record_file}")
    record = load_record(record_file)
    samples = None
    series_file_text = None
    if series_path:
        series_file = Path(series_path)
        if not series_file.exists():
            raise ReportError(f"séria neexistuje: {series_file}")
        samples = load_series(series_file)
        series_file_text = str(series_file)
    collected = _collect(record)
    series = _series_analysis(samples) if samples is not None else None
    test_matches = _test_matches(collected["lm_messages"], collected["uo_frames"], collected["gaps"])
    experiments = analyze_record(record["rows"])
    prematch_experiments = [item for item in experiments if item.get("mode", "prematch") == "prematch"]
    live_experiments = [item for item in experiments if item.get("mode") == "live"]
    record_counts = _record_match_counts(collected["live_rest"])
    series_max = None if series is None else {"discovered": series["metrics_max"]["matches"],
                                              "loaded": series["metrics_max"]["loaded_matches"]}
    if series_max is not None and series_max["discovered"] is not None:
        discovered, discovered_source = series_max["discovered"], "séria (maximum zo vzoriek)"
    elif record_counts["entities"] is not None:
        discovered, discovered_source = record_counts["entities"], "posledná REST odpoveď entities v zázname"
    else:
        discovered, discovered_source = None, "neznáme (chýba séria aj REST telo)"
    if series_max is not None and series_max["loaded"] is not None:
        loaded, loaded_source = series_max["loaded"], "séria (maximum zo vzoriek)"
    elif record_counts["odds"] is not None:
        loaded, loaded_source = record_counts["odds"], "posledná REST odpoveď odds v zázname"
    else:
        loaded, loaded_source = None, "neznáme (chýba séria aj REST telo)"
    if phase is not None:
        phase_value, phase_source = phase, "parameter --phase"
    elif series is not None and series["phase"] is not None:
        phase_value, phase_source = series["phase"], "séria"
    else:
        phase_value, phase_source = "neurčená", "bez zdroja"
    record_duration = (collected["ended_at"] - collected["started_at"]
                       if collected["started_at"] is not None and collected["ended_at"] is not None else None)
    if series is not None:
        duration, duration_source = series["duration"], "séria"
    else:
        duration, duration_source = record_duration, "záznam"
    if series is not None and series["rates"]["count"]:
        per_second = {"source": "séria (delta counters.updates_received)", **series["rates"]}
    else:
        buckets: Counter = Counter()
        for value in collected["event_times"]:
            buckets[int(math.floor(value))] += 1
        per_second = {"source": "záznam (ws_event LE/LMEG po sekundách)", **_stats(list(buckets.values()))}
    total_updates = (series["counters_max"]["updates_received"] if series is not None
                     and series["counters_max"]["updates_received"] is not None
                     else (len(collected["event_times"]) or None))
    gap_lost = sum(gap["lost"] for gap in collected["gaps"])
    series_measure_lost = series["counters_max"]["measure_lost"] if series is not None else None
    series_lost_versions = series["metrics_max"]["lost_versions"] if series is not None else None
    # Záznam aj séria opisujú tie isté meracie seq medzery, nie dve nezávislé straty.
    missed_updates = max(gap_lost, int(series_measure_lost or 0)) + int(series_lost_versions or 0)
    if series is not None and series["update_age"]["count"]:
        age = {"source": "séria (metrics.update_age)", **series["update_age"]}
    else:
        age = {"source": "záznam (heartbeat uo_last/lm_last oproti received_at)",
               **_stats(collected["age_samples"])}
    drift_totals = {"matches_with_control": 0, "changed": 0, "covered": 0, "missed": 0}
    for match in test_matches:
        if match["drift"] is not None:
            drift_totals["matches_with_control"] += 1
            drift_totals["changed"] += match["drift"]["changed"]
            drift_totals["covered"] += match["drift"]["covered"]
            drift_totals["missed"] += match["drift"]["missed_count"]
    denominator = drift_totals["covered"] + drift_totals["missed"]
    drift_rate = drift_totals["missed"] / denominator if denominator else None
    test_summary = {"matches": len(test_matches),
                    "matches_with_full_snapshot": sum(1 for m in test_matches if m["snapshots"]),
                    "matches_with_current_full_market": sum(1 for m in test_matches if m["label"] == FULL_LABEL),
                    "labels": dict(Counter(m["label"] for m in test_matches)),
                    "unknown_opps": sum(m["unknown_count"] for m in test_matches),
                    "drift_missed": drift_totals["missed"]}
    http_report = {}
    for status in ("403", "429"):
        rows = sorted((row for row in collected["http_log"] if str(row["status"]) == status),
                      key=lambda row: (row["at"] if row["at"] is not None else float("inf")))
        http_report[status] = {"count": max(collected["http"][status], len(rows)),
                               "heartbeat_count": collected["http"][status], "rows": len(rows),
                               "first": rows[0] if rows else None}
    refused_rows = sorted((row for row in collected["refused"] if row["at"] is not None),
                          key=lambda row: row["at"])
    ws_error_rows = sorted((row for row in collected["ws_errors"] if row["at"] is not None),
                           key=lambda row: row["at"])
    heartbeat_reconnects = sum(max(0, view["ws"]["open"] - 1) for view in collected["sources"])
    if any(view["ws"]["open"] for view in collected["sources"]):
        reconnects, reconnect_source = heartbeat_reconnects, "súčet max(0, ws.open−1) per zdroj (heartbeat)"
    else:
        reconnects = max(0, collected["live_open_messages"] - len(collected["sources"]))
        reconnect_source = "počet ws_open v živom kanáli mínus zdroje"
    errors = {"http_403": http_report["403"], "http_429": http_report["429"],
              "ws_errors": {"count": max(collected["ws"]["errors"], len(collected["ws_errors"])),
                            "heartbeat_count": collected["ws"]["errors"],
                            "rows": len(collected["ws_errors"]),
                            "first": ws_error_rows[0] if ws_error_rows else None},
              "ws_refused": {"count": max(collected["ws"]["refused"], len(collected["refused"])),
                             "heartbeat_count": collected["ws"]["refused"],
                             "rows": len(collected["refused"]),
                             "first": refused_rows[0] if refused_rows else None},
              "http_4xx": collected["http"]["4xx"], "http_5xx": collected["http"]["5xx"],
              "reconnects": reconnects, "reconnect_source": reconnect_source,
              "measure_lost": {"total": max(gap_lost, int(series_measure_lost or 0)),
                               "record_seq_gaps": gap_lost, "record_gap_events": collected["gaps"],
                               "series_measure_lost": series_measure_lost},
              "skipped_lines": record["skipped"], "record_rows": len(record["rows"])}
    errors["observed"] = any((errors["http_403"]["count"], errors["http_429"]["count"],
                              errors["ws_errors"]["count"], errors["ws_refused"]["count"],
                              errors["http_4xx"], errors["http_5xx"], reconnects,
                              errors["measure_lost"]["total"]))
    websockets = {"sources": collected["sources"], "connects": collected["connects"],
                  "ns_seen_messages": collected["ns_seen_messages"],
                  "join_requested": collected["joins_total"], "joins_by_room": collected["joins_by_room"],
                  "distinct_join_namespaces": collected["join_namespaces"],
                  "duplicate_joins": max(0, collected["joins_total"] - collected["join_namespaces"]),
                  "distinct_match_rooms": len(collected["match_rooms"]),
                  "match_rooms": collected["match_rooms"],
                  "rooms_with_observed_updates": len(collected["observed_names"]),
                  "observed_namespaces": collected["observed_names"],
                  "frames": collected["frames"], "events": collected["events"],
                  "test_frames": collected["test_frames"], "ws": collected["ws"], "http": collected["http"]}
    updates = {"per_second": per_second, "total_updates": total_updates,
               "missed_updates": missed_updates,
               "missed_components": {"record_seq_gaps": gap_lost, "record_gap_events": collected["gaps"],
                                     "series_measure_lost": series_measure_lost,
                                     "series_lost_versions": series_lost_versions},
               "last_update_age": age, "drift_rate": drift_rate, "drift": drift_totals}
    if series is None:
        resources = {"series": False}
    else:
        resources = {"series": True, "samples": series["samples"], **series["procs"]}
    notes = _notes(collected, errors, series, test_matches)
    report = {"record": str(record_file), "series_path": series_file_text,
              "phase": phase_value, "phase_source": phase_source,
              "duration": duration, "duration_source": duration_source,
              "record_duration": record_duration, "samples": series["samples"] if series else 0,
              "started_at": collected["started_at"], "ended_at": collected["ended_at"],
              "matches": {"discovered": discovered, "discovered_source": discovered_source,
                          "loaded": loaded, "loaded_source": loaded_source,
                          "series_max": series_max, "record": record_counts},
              "websockets": websockets, "updates": updates, "test_matches": test_matches,
              "test_matches_summary": test_summary, "errors": errors, "resources": resources,
              "prematch_experiments": prematch_experiments,
              "live_experiments": live_experiments,
              "receiver_status_histogram": series["status_histogram"] if series else {},
              "series_max": None if series is None else {"test_full": series["metrics_max"]["test_full"],
                                                          "test_current": series["metrics_max"]["test_current"],
                                                          "test_drift_missed": series["metrics_max"]["test_drift_missed"],
                                                          "test_unknown_opps": series["metrics_max"]["test_unknown_opps"],
                                                          "namespaces": series["metrics_max"]["namespaces"],
                                                          "rooms": series["metrics_max"]["rooms_with_observed_updates"]},
              "series_counters": None if series is None else series["counters_max"],
              "series_receiver_errors": None if series is None else series["receiver_errors"],
              "notes": notes}
    return report


def _notes(collected: dict, errors: dict, series: dict | None, test_matches: list[dict]) -> list[str]:
    notes = []
    if not any(len(match["snapshots"]) > 1 for match in test_matches):
        notes.append("Žiadny testovací zápas nemá kontrolnú snímku → drift sa nedá zistiť.")
    if not errors["http_403"]["count"] and not errors["http_429"]["count"]:
        notes.append("Žiadny 403/429 záznam neznamená, že sa nevyskytli na nepozorovaných endpointoch.")
    if not collected["gaps"]:
        notes.append("Nulové medzery seq v meracích dávkach nedokazujú, že merací kanál nič nestratil.")
    resets = sum(source.get("seq_resets", 0) for source in collected["sources"])
    if resets:
        notes.append(f"Seq merania sa v zázname vrátil späť {resets}× (možný reštart receivera); "
                     "medzery sa počítajú per karta.")
    if series is None:
        notes.append("Chýba séria monitora: trendy prostriedkov, counters a stav receivera sú neznáme.")
    if collected["sources"] and not any(view["age_samples"] for view in collected["sources"]):
        notes.append("Heartbeaty nenesú uo_last/lm_last → aktuálnosť odberov sa nedá odhadnúť.")
    if errors["skipped_lines"]:
        notes.append(f"Preskočené prázdne/poškodené riadky záznamu: {errors['skipped_lines']}.")
    if collected["test_frames"] and not any(match["snapshots"] for match in test_matches):
        notes.append("Testovacie zápasy majú rámce, ale žiadnu LM snímku → úplnosť neznáma.")
    if test_matches:
        notes.append("Pripojenie LIVE kanála nie je súčasťou hodnotenia úplnosti testovacieho "
                     "zápasu; stav receivera over v sérii.")
    return notes


# --------------------------------------------------------------------------- markdown

def _n(value: Any, digits: int = 1) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.{digits}f}"


def _percent(value: float | None) -> str:
    return "nedostatok dôkazov" if value is None else f"{value * 100:.1f} %"


def _time(value: float | None, t0: float | None) -> str:
    if value is None:
        return "–"
    if t0 is None:
        return _n(value)
    return f"+{value - t0:.1f} s"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _examples(values: list, limit: int = MAX_EXAMPLES) -> str:
    if not values:
        return "žiadne"
    head = ", ".join(str(value) for value in values[:limit])
    return head + (f" … (+{len(values) - limit} ďalších)" if len(values) > limit else "")


def _source_label(view: dict) -> str:
    tab = view["tab_id"] if view["tab_id"] is not None else "?"
    path = ", ".join(view["paths"]) or "?"
    mode = "/".join(view["modes"]) or "?"
    return f"karta {tab} – {path} ({mode})"


def _sources_word(count: int) -> str:
    if count == 1:
        return "zdroj"
    return "zdroje" if count in (2, 3, 4) else "zdrojov"


# --------------------------------------------------------------------------- experiment detailu

_PREMATCH_OUTCOME = {
    "WAITING_BASELINE": "Čaká sa na počiatočnú (baseline) snímku detailu.",
    "WAITING_DETAIL_CLOSE": "Čaká sa na fyzické zavretie počiatočného detailu.",
    "SPORT_ONLY": "Beží okno bez detailu, čaká sa na kontrolnú snímku.",
    "WAITING_FINAL": "Čaká sa na kontrolnú snímku po znovuotvorení detailu.",
    "NO_SUBSCRIPTION": "Pri doloženom zbere nebol zaznamenaný požadovaný MID/ODDS odber prehľadovej karty.",
    "AMBIGUOUS_NO_CHANGES": "Chýba rozhodujúca číselná detail-only zmena → nejednoznačné, NIE dôkaz kontinuity.",
    "COVERED": "Všetky pozorované zmeny cien vrátane číselnej zmeny detail-only kurzu pokryla "
               "viazaná prehľadová karta.",
    "MISSED": "Časť pozorovaných zmien cien alebo dostupnosti ostala nepokrytá prehľadovou kartou.",
    "INVALID_EVIDENCE": "Neplatné alebo protidôkazové meranie → atribúcia prehľadu sa neuznáva.",
    "ABORTED": "Experiment bol pozastavený alebo zrušený (403/429/odmietnutie/zrušenie).",
}




def _prematch_snapshot_line(snapshot: dict | None, t0: float | None) -> str:
    if not snapshot:
        return "žiadna"
    return (f"karta {_n(snapshot.get('tab_id'))} (generácia {_n(snapshot.get('generation'))}) "
            f"o {_time(snapshot.get('at'), t0)}: tabuľky {_n(snapshot.get('table_count'))}, "
            f"boxy {_n(snapshot.get('box_count'))}, bunky {_n(snapshot.get('cell_count'))}, "
            f"s cenou {_n(snapshot.get('priced_count'))}")


def _prematch_detail_only(summary: dict) -> str:
    if summary.get("detail_only_opps") is None:
        return "neznáme (v zázname chýba zoznamová snímka prehľadovej karty)"
    return (f"príležitostí {_n(summary.get('detail_only_opps'))}, zmenených "
            f"{_n(summary.get('detail_only_changed'))}, pokrytých prehľadom "
            f"{_n(summary.get('detail_only_covered'))}")


_PREMATCH_AVAILABILITY_KEYS = ("initial_betting_enabled", "interval_initial_betting_enabled",
                               "predicted_betting_enabled", "final_betting_enabled")


def _prematch_availability(quote: dict) -> str:
    return "→".join(_n(quote.get(key)) for key in _PREMATCH_AVAILABILITY_KEYS)


def _lmjpid_section(experiments: list[dict], t0: float | None) -> list[str]:
    lines = ["", "## LIVE LMJPID – dva oddelené intervaly", "",
             "Otvorený detail a samotný prehľad sa vyhodnocujú nezávisle. Pripojenie namespace "
             "nie je prijatá cenová aktualizácia; JOIN_ROOM ODDS sa pre LMJPID nepredpokladá.",
             "Natívny cenový rámec LM má version a JSON-Patch priamo v tele udalosti LM. "
             "Tento formát bol prehraný proti skutočným kontrolným REST snímkam (zistenie 47). "
             "Neznámy obsah zostáva v evidence.records a nesmie potvrdiť pokrytie."]
    for experiment in experiments:
        lines += ["", f"### Experiment {experiment.get('experiment_id')} – zápas "
                      f"{_n(experiment.get('match_id'))}", ""]
        for name, title in (("detail_open", "Otvorený LIVE detail"),
                            ("overview_only", "Iba LIVE prehľad po fyzickom zatvorení detailu")):
            stage = (experiment.get("stages") or {}).get(name) or {}
            summary = stage.get("summary") or {}
            source = stage.get("target_source") or {}
            interval = stage.get("interval") or {}
            protocol = stage.get("protocol") or {}
            subscription = stage.get("subscription") or {}
            continuity = stage.get("continuity") or {}
            lines += [f"#### {title}: {stage.get('outcome') or 'UNKNOWN'}", "",
                      f"- Výhradný zdroj: karta {_n(source.get('tab_id'))}, generácia "
                      f"{_n(source.get('generation'))}, cesta {source.get('path') or '?'}.",
                      f"- Úvodná snímka: {_prematch_snapshot_line(stage.get('baseline'), t0)}.",
                      f"- Kontrolná snímka: {_prematch_snapshot_line(stage.get('final'), t0)}.",
                      f"- Okno: {_n(interval.get('start_at', interval.get('closed_at')))} → "
                      f"{_n(interval.get('end_at'))}; medzera ku kontrole "
                      f"{_n(interval.get('control_gap_seconds'), 3)} s.",
                      f"- Zmeny: {_n(summary.get('changed_opps'))}; pokryté "
                      f"{_n(summary.get('covered_changes'))}, nepokryté "
                      f"{_n(summary.get('uncovered_changes'))}; nezhody "
                      f"{_n(summary.get('mismatched_opps'))}.",
                      f"- Detail-only: {_n(summary.get('detail_only_opps'))}, číselne zmenené "
                      f"{_n(summary.get('detail_only_price_changed'))}, pokryté "
                      f"{_n(summary.get('detail_only_covered'))}, nepokryté "
                      f"{_n(summary.get('detail_only_missed'))}.",
                      f"- Zmeny dostupnosti: {_n(summary.get('availability_changed_opps'))}; "
                      f"zhoda všetkých stavov: {_n(summary.get('all_states_match'))}.",
                      f"- Prijaté LM: {_n(summary.get('lm_messages'))}, aplikované "
                      f"{_n(summary.get('applied_messages'))}, vylúčené z iného zdroja "
                      f"{_n(summary.get('ignored_wrong_source'))}.",
                      f"- Namespace {subscription.get('namespace') or '?'}: žiadosť "
                      f"{_n(subscription.get('namespace_requested'))}, prijaté potvrdenie "
                      f"{_n(subscription.get('namespace_connected'))}, úplný zber "
                      f"{_n(subscription.get('capture_complete'))}.",
                      f"- Verzie: baseline {_n(protocol.get('initial_version'))}, predikcia "
                      f"{_n(protocol.get('predicted_version'))}, kontrola "
                      f"{_n(protocol.get('control_version'))}; neznáme správy "
                      f"{_n(protocol.get('unsupported_messages'))}.",
                      f"- Pozorované udalosti: {protocol.get('events') or '–'}; rozpoznané obálky: "
                      f"{protocol.get('schema_profiles') or '–'}.",
                      f"- Kontinuita: {continuity.get('status') or 'UNKNOWN'}, dokázaná: False."]
            for key in ("missing_evidence", "diagnostics", "reasons"):
                values = continuity.get(key) or []
                if values:
                    lines.append(f"- {key}: " + "; ".join(str(item) for item in values))
            if protocol.get("gaps"):
                lines.append("- Medzery verzií: " + str(protocol["gaps"]))
            markets = stage.get("markets") or []
            if markets:
                lines += ["", "Pokrytie všetkých zachytených trhov:", ""]
                lines += _table(["Tabuľka", "Trh", "Bunky", "Zmenené", "Pokryté", "Nepokryté", "Nezhody"],
                                [[m.get("table_id") or "?", m.get("name") or "?",
                                  _n(m.get("cells")), _n(m.get("changed")), _n(m.get("covered")),
                                  _n(m.get("uncovered")), _n(m.get("mismatched"))] for m in markets])
            changes = [q for q in stage.get("opportunities") or []
                       if q.get("changed") or q.get("matched") is False]
            if changes:
                lines += ["", "Zmenené alebo nezhodné príležitosti (odd + dostupnosť + prítomnosť):", "",
                          "Poradie dostupnosti a prítomnosti: baseline → začiatok okna → predikcia → kontrola.", ""]
                lines += _table(["oppId", "eventId", "Trh", "Bunka", "Pôvodná", "Začiatok okna",
                                 "Predikcia", "Kontrola", "Detail-only", "Pokryté zdrojom", "Dostupnosť", "Prítomnosť"],
                                [[_n(q.get("opp_id")), _n(q.get("event_id")), q.get("table_name") or "?",
                                  q.get("box_name") or q.get("name") or "?", _n(q.get("initial_odd"), 2),
                                  _n(q.get("interval_initial_odd"), 2),
                                  _n(q.get("predicted_odd"), 2), _n(q.get("final_odd"), 2),
                                  str(q.get("detail_only")), str(q.get("covered_by_source")),
                                  _prematch_availability(q),
                                  "→".join(str(q.get(k)) for k in
                                           ("initial_present", "interval_initial_present", "predicted_present", "final_present"))]
                                 for q in changes])
            if stage.get("limitations"):
                lines += ["", "Obmedzenia:"] + [f"- {item}" for item in stage["limitations"]]
            lines.append("")
        lines += ["Zhodné ceny bez číselnej detail-only zmeny nie sú dôkazom pokrytia. "
                  "Rozdiel kontrolnej snímky po časovej medzere sám neurčuje čas straty. "
                  "Žiadny výsledok nedokazuje spoločný odber všetkých zápasov ani úplnú kontinuitu."]
    return lines


def _experiment_section(experiments: list[dict], t0: float | None) -> list[str]:
    lmjpid = [item for item in experiments if item.get("mechanism") == "lmjpid"]
    if lmjpid:
        legacy = [item for item in experiments if item.get("mechanism") != "lmjpid"]
        return (_experiment_section(legacy, t0) if legacy else []) + _lmjpid_section(lmjpid, t0)
    is_live = bool(experiments and experiments[0].get("mode") == "live")
    title = "LIVE hlavný prehľad" if is_live else "PRE-MATCH športová karta"
    lines = ["", f"## {title} (experiment)", "",
             "_Experiment: po fyzickom zavretí počiatočného detailu sa pripúšťajú iba "
             "prirodzené UO z viazanej prehľadovej karty. Nejde o dôkaz úplnej kontinuity._"]
    for experiment in experiments:
        outcome = experiment.get("outcome")
        lines += ["", f"### Experiment {experiment.get('experiment_id')} – zápas "
                      f"{_n(experiment.get('match_id'))} ({outcome})", ""]
        lines.append(f"- Stav: {_PREMATCH_OUTCOME.get(outcome, f'neznámy stav ({outcome})')}")
        overview = experiment.get("overview_source" if is_live else "sport_source") or {}
        lines.append(f"- Viazaná karta prehľadu: {_n(overview.get('tab_id'))} – "
                     f"{overview.get('path') or '?'} (generácia {_n(overview.get('generation'))})")
        lines.append(f"- Počiatočný detail: {_prematch_snapshot_line(experiment.get('baseline'), t0)}")
        lines.append(f"- Kontrolný detail: {_prematch_snapshot_line(experiment.get('final'), t0)}")
        interval = experiment.get("interval") or {}
        lines.append(f"- Okno bez detailu: zavretie {_time(interval.get('closed_at'), t0)} → koniec "
                     f"{_time(interval.get('end_at'), t0)} ({_n(interval.get('seconds'))} s, "
                     f"ukončené explicitne: {interval.get('ended_explicitly')})")
        gap = interval.get("control_gap_seconds")
        if gap is None:
            final_started = (experiment.get("final") or {}).get("started_at")
            if final_started is not None and interval.get("end_at") is not None:
                gap = final_started - interval["end_at"]
        if gap is not None:
            lines.append(f"- Medzera medzi koncom okna a kontrolnou snímkou (nevyhnutná; sama o sebe "
                         f"nie je dôkaz straty): {_n(gap, 2)} s")
        summary = experiment.get("summary") or {}
        lines.append(f"- Príležitosti: baseline {_n(summary.get('baseline_opps'))}, konečné "
                     f"{_n(summary.get('final_opps'))}, odlišné oproti začiatku okna {_n(summary.get('changed_opps'))}; "
                     f"zhoda všetkých cien: {summary.get('all_prices_match') if summary.get('all_prices_match') is not None else 'nevyhodnotené'}")
        lines.append(f"- Pokrytie zmien prehľadovou kartou: pokryté {_n(summary.get('covered_changes'))}, "
                     f"nepokryté {_n(summary.get('uncovered_changes'))}")
        lines.append(f"- Zmeny dostupnosti: {_n(summary.get('availability_changed_opps'))} príležitostí; "
                     f"číselné zmeny detail-only: {_n(summary.get('detail_only_price_changed'))}, "
                     f"nepokryté detail-only: {_n(summary.get('detail_only_missed'))}; "
                     f"zhoda stavov (cena + dostupnosť): "
                     f"{summary.get('all_states_match') if summary.get('all_states_match') is not None else 'nevyhodnotené'}")
        listing = "hlavnom LIVE prehľade" if is_live else "zozname TOP/offer"
        lines.append(f"- Detail-only príležitosti (chýbajú v {listing} na viazanej karte): "
                     f"{_prematch_detail_only(summary)}")
        lines.append(f"- UO správy: prehľad {_n(summary.get('sport_uo_messages'))} "
                     f"(vstupy {_n(summary.get('sport_uo_entries'))}), ignorované z detailu "
                     f"{_n(summary.get('ignored_detail_uo_messages'))}, z inej karty "
                     f"{_n(summary.get('ignored_other_uo_messages'))}, mimo okna "
                     f"{_n(summary.get('ignored_outside_window_uo_messages'))}")
        if is_live:
            lines.append(f"- Pozorované websocketové LM: {_n(summary.get('observed_lm_messages'))}; "
                         "iba diagnostika, nie vstup predikcie MID/UO.")
        if summary.get("warmup_uo_messages"):
            lines.append(f"- Pred zatvorením detailu: {_n(summary['warmup_uo_messages'])} UO správ, "
                         f"{_n(summary.get('warmup_uo_entries'))} položiek. Určujú iba počiatočný stav okna, "
                         "nie pokračujúci odber z prehľadovej karty.")
        subscription = experiment.get("subscription") or {}
        if subscription:
            lines.append(f"- Odber: namespace {subscription.get('namespace') or 'neurčený'}, "
                         f"stav {subscription.get('status') or 'UNKNOWN'}, namespace pripojený: "
                         f"{_n(subscription.get('namespace_connected'))}, JOIN_ROOM ODDS požiadaný: "
                         f"{_n(subscription.get('join_room_odds_requested'))}, prijaté UO: "
                         f"{_n(subscription.get('observed_uo_messages'))}, zber úplný: "
                         f"{_n(subscription.get('capture_complete'))}, aktivita v okne: "
                         f"{_n(subscription.get('window_activity'))}")
            sockets = subscription.get("sockets") or []
            if sockets:
                lines += ["", "- Sockety odberu:", ""]
                lines += _table(["Socket", "Otvorený", "Handshake", "Pripojenie MID", "JOIN ODDS",
                                 "Posledná aktivita", "Aktívny", "Pripojený", "ODDS požiadaný"],
                                [[socket.get("socket_id") or "?", _n(socket.get("opened_at")),
                                  _n(socket.get("handshake_at")), _n(socket.get("namespace_connect_at")),
                                  _n(socket.get("join_room_odds_at")), _n(socket.get("last_activity_at")),
                                  _n(socket.get("active")), _n(socket.get("namespace_connected")),
                                  _n(socket.get("join_room_odds_requested"))] for socket in sockets])
            missing_subscription = subscription.get("missing_evidence") or []
            if missing_subscription:
                lines.append("- Chýbajúce dôkazy odberu: "
                             + ", ".join(str(code) for code in missing_subscription))
            reasons = subscription.get("reasons") or []
            if reasons:
                lines.append("- Diagnostika odberu: " + "; ".join(str(reason) for reason in reasons))
        markets = experiment.get("markets") or []
        if markets:
            lines += ["", "- Pokrytie trhov:", ""]
            lines += _table(["ID tabuľky", "Tabuľka", "Bunky", "Zmenené", "Pokryté", "Nepokryté", "Nezhody"],
                            [[market.get("table_id") or "?", market.get("name") or "(bez názvu)", _n(market.get("cells")),
                              _n(market.get("changed")), _n(market.get("covered")),
                              _n(market.get("uncovered")), _n(market.get("mismatched"))]
                             for market in markets])
        notable = [quote for quote in (experiment.get("opportunities") or [])
                   if quote.get("changed") or quote.get("changed_since_baseline") or quote.get("matched") is False]
        if notable:
            lines += ["", "- Zmenené/nezhodné ceny (všetky ostatné ceny sedia):", ""]
            lines += _table(["oppId", "eventId", "Trh", "Bunka", "Pôvodná", "Začiatok okna", "Predpovedaná",
                             "Konečná", "Detail-only", "Pokryté prehľadom", "Dostupnosť", "Výsledok", "Stav"],
                            [[_n(quote.get("opp_id")), _n(quote.get("event_id")),
                              quote.get("table_name") or "?", quote.get("box_name") or quote.get("name") or "?",
                              _n(quote.get("initial_odd"), 2), _n(quote.get("interval_initial_odd"), 2),
                              _n(quote.get("predicted_odd"), 2),
                              _n(quote.get("final_odd"), 2), str(quote.get("detail_only")),
                              str(quote.get("covered_by_sport")), _prematch_availability(quote),
                              str(quote.get("outcome") or "?"), str(quote.get("reason") or "")]
                             for quote in notable])
        sources = experiment.get("sources") or []
        if sources:
            lines += ["", "- Zdroje a príslušnosť UO:", ""]
            lines += _table(["Karta", "Socket", "Namespace (MID)", "Rola", "Započítané UO",
                             "Vstupy", "Vylúčené"],
                            [[_n(source.get("tab_id")), source.get("socket_id") or "?",
                              source.get("namespace") or "?", source.get("role") or "?",
                              _n(source.get("sport_only_messages")), _n(source.get("entries")),
                              _n(source.get("excluded_messages"))] for source in sources])
        continuity = experiment.get("continuity") or {}
        reasons = "; ".join(str(reason) for reason in (continuity.get("reasons") or [])) or "–"
        lines.append(f"- Kontinuita: status {continuity.get('status')}, dokázaná: "
                     f"{continuity.get('proven')} (dôvody: {reasons})")
        missing_continuity = continuity.get("missing_evidence") or []
        if missing_continuity:
            lines.append("- Chýbajúce dôkazy kontinuity: "
                         + ", ".join(str(code) for code in missing_continuity))
        diagnostics = continuity.get("diagnostics") or []
        if diagnostics:
            lines.append("- Diagnostika kontinuity:")
            lines += [f"  - {item}" for item in diagnostics]
        if outcome == "AMBIGUOUS_NO_CHANGES":
            lines.append("- Nejednoznačné: chýba rozhodujúca detail-only cenová zmena → kontinuitu NIE je možné tvrdiť.")
        elif outcome == "NO_SUBSCRIPTION":
            lines.append("- Doložený zber nezaznamenal požadovaný odber cieľového MID/ODDS; "
                         "kontinuitu NIE je možné tvrdiť.")
        else:
            lines.append("- Pozor: žiadny výsledok tohto experimentu nedokazuje plnú kontinuitu "
                         "prehľadovej karty.")
        if experiment.get("limitations"):
            lines += ["", "- Obmedzenia:"] + [f"  - {item}" for item in experiment["limitations"]]
    return lines


def render_experiment_report(experiments: list[dict], t0: float | None = None) -> str:
    """Samostatný report experimentov; LIVE a PRE-MATCH zostávajú oddelené."""
    prematch = [item for item in experiments if item.get("mode", "prematch") == "prematch"]
    live = [item for item in experiments if item.get("mode") == "live"]
    mode = "LIVE / PRE-MATCH" if prematch and live else ("LIVE" if live else "PRE-MATCH")
    lines = [f"# Tipsport {mode} experiment – report", "",
             "Tento report obsahuje iba experiment detailu cez viazaný prehľad; nie je to report kapacity.",
             "Meranie je pasívne: dokazuje iba pozorované správy, nikdy úplnú kontinuitu "
             "(``continuity.proven`` je vždy ``False``)."]
    if prematch:
        lines += _experiment_section(prematch, t0)
    if live:
        lines += _experiment_section(live, t0)
    return "\n".join(lines) + "\n"


def render_markdown(report: dict) -> str:
    t0 = report.get("started_at")
    errors = report["errors"]
    lines = ["# Report kapacity Tipsport merania", "",
             f"- Záznam: {report['record']} ({errors['record_rows']} riadkov, "
             f"{errors['skipped_lines']} preskočených)",
             f"- Séria: {report['series_path'] or '– (chýba)'}",
             f"- Fáza: {report['phase']} ({report['phase_source']})"]
    summary = report["test_matches_summary"]
    lines += ["", "## Súhrn", "",
              f"- Fáza: {report['phase']} ({report['phase_source']})",
              f"- Trvanie: {_n(report['duration'])} s (zdroj: {report['duration_source']}); "
              f"záznam {_n(report['record_duration'])} s",
              f"- Vzorky série: {report['samples']}"]
    histogram = report["receiver_status_histogram"]
    lines.append("- Receiver status: " + (", ".join(f"{k} {v}×" for k, v in histogram.items())
                                           if histogram else "séria chýba"))
    lines.append(f"- Zápasy: discovered {_n(report['matches']['discovered'])} "
                 f"({report['matches']['discovered_source']}), loaded {_n(report['matches']['loaded'])} "
                 f"({report['matches']['loaded_source']})")
    lines.append(f"- Testovacie zápasy (záznam): úplná snímka {summary['matches_with_full_snapshot']}×, "
                 f"preukázateľne úplné a bez protidôkazu {summary['matches_with_current_full_market']}× "
                 f"z {summary['matches']}")
    if report["series_max"] is not None:
        lines.append(f"- Testovacie zápasy (séria maximum): úplná {_n(report['series_max']['test_full'])}, "
                     f"preukázateľne aktuálna {_n(report['series_max']['test_current'])}")
    lines += ["", "## Zápasy", "",
              f"- discovered_matches: {_n(report['matches']['discovered'])} "
              f"(zdroj: {report['matches']['discovered_source']})",
              f"- loaded_matches: {_n(report['matches']['loaded'])} "
              f"(zdroj: {report['matches']['loaded_source']})"]
    record_counts = report["matches"]["record"]
    lines.append(f"- Posledné REST telá v zázname: entities {_n(record_counts['entities'])} zápasov, "
                 f"odds {_n(record_counts['odds'])} s aspoň jednou cenovou bunkou")
    if report["matches"]["series_max"] is not None:
        limits = report["matches"]["series_max"]
        lines.append(f"- Séria maximum: discovered {_n(limits['discovered'])}, loaded {_n(limits['loaded'])}")

    websockets = report["websockets"]
    lines += ["", "## WebSocket odbery a miestnosti", ""]
    rows = []
    for view in websockets["sources"]:
        generations = ", ".join(str(value) for value in view["generations"]) or "?"
        classes = ", ".join(f"{name} {count}" for name, count in view["ns_classes"].items()) or "–"
        rx_tx = "–" if view["rx"] is None and view["tx"] is None else f"{_n(view['rx'])}/{_n(view['tx'])}"
        frames = view["frames"]
        frames_text = "–" if frames["rx"] is None and frames["tx"] is None else f"{_n(frames['rx'])}/{_n(frames['tx'])}"
        rows.append([_source_label(view), generations, classes, str(view["connects"]), rx_tx,
                     str(view["join_requested"]), frames_text])
    lines += _table(["Zdroj", "Generácie", "Namespace triedy", "Pripojenia", "rx/tx (ns)",
                     "JOIN_ROOM", "frames rx/tx"], rows)
    lines += ["",
              f"- Spolu: {len(websockets['sources'])} {_sources_word(len(websockets['sources']))}, "
              f"pripojenia {websockets['connects']}, "
              f"join_requested {websockets['join_requested']}, distinct_join_namespaces "
              f"{websockets['distinct_join_namespaces']}, duplicitné odbery "
              f"{websockets['duplicate_joins']}, distinct_match_rooms {websockets['distinct_match_rooms']}, "
              f"rooms_with_observed_updates {websockets['rooms_with_observed_updates']}",
              f"- Rozdiel: žiadané odbery (JOIN_ROOM/ns_seen) {websockets['join_requested']} "
              f"(ns_seen správ {websockets['ns_seen_messages']}) vs pozorované prijaté aktualizácie: "
              f"{websockets['rooms_with_observed_updates']} namespace tried mid/lmsid/lmjpid/fmatch s prijatou udalosťou, "
              f"frames rx {_n(websockets['frames']['rx'])}, ws_test rámcov {websockets['test_frames']}"]
    if websockets["joins_by_room"]:
        rooms = ", ".join(f"{room} {count}" for room, count in sorted(websockets["joins_by_room"].items()))
        lines.append(f"- JOIN_ROOM podľa miestnosti: {rooms}")
    lines.append("- rx/tx sa plnia len z heartbeatov; prázdne hodnoty znamenajú, že heartbeat "
                 "pre daný namespace rx/tx neposlal.")

    updates = report["updates"]
    per_second = updates["per_second"]
    lines += ["", "## Aktualizácie a aktuálnosť", "",
              f"- updates_per_second: priemer {_n(per_second['mean'], 2)}, medián "
              f"{_n(per_second['median'], 2)}, p95 {_n(per_second['p95'], 2)} "
              f"({per_second['source']}, vzoriek {per_second['count']})",
              f"- Aktualizácie spolu: {_n(updates['total_updates'])}",
              f"- missed_updates: {updates['missed_updates']} = max(séria measure_lost "
              f"{_n(updates['missed_components']['series_measure_lost'])}, medzery seq v zázname "
              f"{updates['missed_components']['record_seq_gaps']}) + séria lost_versions "
              f"{_n(updates['missed_components']['series_lost_versions'])}"]
    age = updates["last_update_age"]
    if age["count"]:
        lines.append(f"- last_update_age: medián {_n(age['median'], 2)} s, p95 {_n(age['p95'], 2)} s, "
                     f"max {_n(age['max'], 2)} s ({age['source']}, n={age['count']})")
    else:
        lines.append(f"- last_update_age: nedostatok údajov ({age['source']})")
    drift = updates["drift"]
    lines.append(f"- drift_rate: {_percent(updates['drift_rate'])} "
                 f"({drift['missed']} nepozorovaných zmien z {drift['covered'] + drift['missed']} "
                 f"pokrytých+nepokrytých; kontrolných zápasov {drift['matches_with_control']})")
    for gap in updates["missed_components"]["record_gap_events"]:
        lines.append(f"- medzera seq: karta {gap['tab_id']}, generácia {_n(gap['generation'])} "
                     f"o {_time(gap['at'], t0)}: chýba {gap['lost']} správ "
                     f"({gap['expected']}–{gap['received'] - 1})")

    lines += ["", "## Testovacie zápasy", ""]
    lines.append(f"- matches_with_full_snapshot: {summary['matches_with_full_snapshot']}")
    lines.append(f"- matches_with_current_full_market: {summary['matches_with_current_full_market']}")
    lines.append(f"- Testovacie zápasy spolu: {summary['matches']} "
                 f"({', '.join(f'{name} {count}×' for name, count in sorted(summary['labels'].items()))})")
    if not report["test_matches"]:
        lines.append("- Žiadne testovacie zápasy v zázname.")
    for match in report["test_matches"]:
        lines += ["", f"### Zápas {match['match_id']} – {match['label']}", ""]
        lines.append(f"- Zdroje (karty): {', '.join(str(value) for value in match['sources']) or '–'}; "
                     f"rámce {match['frames']}, UO správy {match['uo_messages']}"
                     + (f", nečitateľné UO rámce {match['unparsed_uo_frames']}" if match["unparsed_uo_frames"] else ""))
        if match["snapshots"]:
            lines += _table(["Čas", "Verzia", "Bunky", "Aktívne bunky"],
                            [[_time(snapshot["at"], t0), _n(snapshot["version"]),
                              str(snapshot["cells"]), str(snapshot["active_cells"])]
                             for snapshot in match["snapshots"]])
        else:
            lines.append("- LM snímka: žiadna")
        lines.append(f"- UO oppId: {match['uo_opps']}; neznáme oppId (mimo prvej snímky) "
                     f"{match['unknown_count']}: {_examples(match['unknown'])}")
        if match["coverage"]:
            lines.append("- Pokrytie tabuliek (dôkaz pre vedľajšie trhy – rohy, handicapy, polčasy):")
            lines += [""]
            lines += _table(["Tabuľka", "Bunky", "Aktívne", "Aktualizované"],
                            [[table["name"] or "(bez názvu)", str(table["cells"]), str(table["active"]),
                              str(table["updated"])] for table in match["coverage"]])
        if match["drift"] is not None:
            lines += ["",
                      f"- Drift (súčet susedných kontrolných intervalov): changed {match['drift']['changed']}, "
                      f"covered {match['drift']['covered']}, missed {match['drift']['missed_count']}; "
                      f"príklady missed: {_examples(match['drift']['missed'])}"]
        else:
            lines.append("- Drift: chýba kontrolná snímka → drift neznámy")
        if match["loss_after_first_snapshot"]:
            lines.append("- Pozor: po prvej snímke vznikla medzera v meracích správach tejto karty.")

    if report.get("prematch_experiments"):
        lines += _experiment_section(report["prematch_experiments"], t0)
    if report.get("live_experiments"):
        lines += _experiment_section(report["live_experiments"], t0)

    lines += ["", "## Chyby a obmedzenia", ""]
    first = errors["http_403"]["first"]
    lines.append(f"- http_403: {errors['http_403']['count']}×"
                 + (f" (prvý výskyt {_time(first['at'], t0)}, {first['request_path']})" if first else
                    (" (bez rest_status riadku, prvý výskyt neznámy)" if errors["http_403"]["count"] else "")))
    first = errors["http_429"]["first"]
    lines.append(f"- http_429: {errors['http_429']['count']}×"
                 + (f" (prvý výskyt {_time(first['at'], t0)}, {first['request_path']})" if first else
                    (" (bez rest_status riadku, prvý výskyt neznámy)" if errors["http_429"]["count"] else "")))
    first = errors["ws_errors"]["first"]
    lines.append(f"- ws_errors: {errors['ws_errors']['count']}×"
                 + (f" (prvý výskyt {_time(first['at'], t0)}, {first['error']})" if first else
                    (" (hlásené len heartbeatom)" if errors["ws_errors"]["count"] else "")))
    first = errors["ws_refused"]["first"]
    lines.append(f"- ws_refused: {errors['ws_refused']['count']}×"
                 + (f" (prvý výskyt {_time(first['at'], t0)}, {first['error']})" if first else
                    (" (hlásené len heartbeatom)" if errors["ws_refused"]["count"] else "")))
    lines.append(f"- reconnects: {errors['reconnects']} ({errors['reconnect_source']})")
    lost = errors["measure_lost"]
    lines.append(f"- measure_lost: {lost['total']} (záznam medzery seq {lost['record_seq_gaps']}, "
                 f"séria measure_lost {_n(lost['series_measure_lost'])})")
    if errors["http_4xx"] or errors["http_5xx"]:
        lines.append(f"- Ostatné HTTP: 4xx {errors['http_4xx']}×, 5xx {errors['http_5xx']}×")
    if not errors["observed"]:
        lines.append("- Nič z toho sa v zázname nepozorovalo – to nie je dôkaz úspechu, len ticho "
                     "pozorovaných kanálov; nepozorované endpointy mohli zlyhať bez záznamu.")
    if errors["skipped_lines"]:
        lines.append(f"- Preskočené prázdne/poškodené riadky záznamu: {errors['skipped_lines']}")

    lines += ["", "## Prostriedky", ""]
    resources = report["resources"]
    if not resources.get("series"):
        lines.append("- séria chýba")
    else:
        rows = []
        for key, title in (("chrome_ram_mb", "Chrome RAM (MB)"), ("receiver_ram_mb", "Receiver RAM (MB)"),
                           ("receiver_cpu_percent", "Receiver CPU (%)"), ("chrome_cpu_percent", "Chrome CPU (%)")):
            entry = resources.get(key) or {}
            rows.append([title, _n(entry.get("peak")), _n(entry.get("median")), str(entry.get("count") or 0)])
        lines += _table(["Ukazovateľ", "Maximum", "Medián", "Vzoriek"], rows)
        growth = (resources.get("chrome_ram_mb") or {}).get("growth_per_hour")
        if growth is not None:
            lines.append(f"- Rast chrome RAM: {_n(growth)} MB/h (lineárna aproximácia prvá→posledná vzorka)")

    lines += ["", "## Úzke miesto (ukazovatele)", "",
              "_Nasledujúce čísla sú ukazovateľ, nie dôkaz príčiny._", ""]
    lines += [f"- {bullet}" for bullet in _bottleneck_bullets(report)]

    lines += ["", "## Čo ešte overiť", ""]
    lines += [f"- {note}" for note in report["notes"]]
    lines += ["- Prejdi rovnaký scenár s jednou, dvomi a tromi kartami a porovnaj odbery, rx a chyby.",
              "- Nechaj meranie bežať dlhšie (napr. hodinu) a sleduj rast chrome RAM a measure_lost.",
              "- Výpadky a návrat dát simuluj iba proti localhost mocku; na Tipsporte sleduj výpadky pasívne a pri odmietnutí test pozastav."]
    return "\n".join(lines) + "\n"


def _bottleneck_bullets(report: dict) -> list[str]:
    bullets: list[str] = []
    resources = report["resources"]
    if resources.get("series"):
        growth = (resources.get("chrome_ram_mb") or {}).get("growth_per_hour")
        if growth is not None:
            bullets.append(f"Rast chrome RAM približne {_n(growth)} MB za hodinu (lineárna aproximácia).")
    updates = report["updates"]
    missed = updates["missed_updates"]
    total = updates["total_updates"]
    if missed and total:
        bullets.append(f"Stratené meracie správy {missed} vs prijaté aktualizácie {_n(total)} "
                       f"({missed / (missed + total) * 100:.1f} % spodný odhad straty).")
    if resources.get("series"):
        cpu = resources.get("receiver_cpu_percent") or {}
        if cpu.get("peak") is not None:
            bullets.append(f"Receiver CPU pri špičke {_n(cpu['peak'])} % (maximum zo série).")
    drift = updates["drift"]
    if drift["covered"] + drift["missed"]:
        bullets.append(f"Drift nálezy: {drift['missed']} nepozorovaných zmien "
                       f"z {drift['covered'] + drift['missed']} zmien s kontrolnou snímkou.")
    websockets = report["websockets"]
    if websockets["join_requested"]:
        bullets.append(f"Odbery vs pozorované aktualizácie: {websockets['join_requested']} JOIN_ROOM, "
                       f"{websockets['rooms_with_observed_updates']} namespace s prijatou udalosťou.")
    if not bullets:
        bullets = ["Nedostatok údajov na číselné ukazovatele (chýba séria alebo merania)."]
    return bullets[:5]


# --------------------------------------------------------------------------- CLI

def load_experiment_json(path: Path) -> list[dict]:
    """Nezávislé prehratie uloženého report.json: iba vložené evidence.records, bez siete.

    Chýbajúce alebo poškodené dôkazy sa jasne odmietnu (``ReportError``); odvodené agregáty
    v koreni dokumentu sa neberú ako dôkaz.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReportError(f"uložený report sa nedá prečítať ({path}): {error}")
    try:
        document = json.loads(text)
    except ValueError as error:
        raise ReportError(f"uložený report nie je platný JSON ({path}): {error}")
    if not isinstance(document, dict):
        raise ReportError(f"uložený report nie je objekt JSON ({path})")
    evidence = document.get("evidence")
    records = evidence.get("records") if isinstance(evidence, dict) else None
    if not isinstance(records, list) or not records:
        raise ReportError("uložený report neobsahuje použiteľné evidence.records; "
                          "nezávislé prehratie nie je možné")
    for index, row in enumerate(records):
        where = f"evidence.records[{index}]"
        if not isinstance(row, dict) or row.get("channel") not in ("live", "measure", "measure_receipt"):
            raise ReportError(f"{where}: chýba platná obálka alebo kanál dôkazu")
        source, client = row.get("source"), row.get("client")
        if (not isinstance(source, dict)
                or any((_int(source.get(key)) or 0) <= 0 for key in ("tab_id", "generation"))
                or not isinstance(source.get("path"), str) or not source["path"]
                or source.get("mode") not in ("live", "prematch")):
            raise ReportError(f"{where}: chýba platný zdroj (tab_id, generation, path, mode)")
        if (not isinstance(client, dict) or not isinstance(client.get("instance"), str)
                or not client["instance"]):
            raise ReportError(f"{where}: chýba identita inštancie rozšírenia")
        is_receipt = row["channel"] == "measure_receipt"
        payload = row.get("receipt" if is_receipt else "message")
        if (not isinstance(payload, dict) or ("message" in row) == ("receipt" in row)
                or not _is_num(payload.get("at")) or not math.isfinite(payload["at"])):
            raise ReportError(f"{where}: chýba jednoznačná správa/potvrdenie s platným časom at")
        if not is_receipt and (not isinstance(payload.get("type"), str) or not payload["type"]):
            raise ReportError(f"{where}: chýba typ pôvodnej správy")
        if (is_receipt or "seq" in payload) and (_int(payload.get("seq")) or 0) <= 0:
            raise ReportError(f"{where}: neplatná pôvodná sekvencia seq")
        received = row.get("received_at")
        if received is not None and (not _is_num(received) or not math.isfinite(received)):
            raise ReportError(f"{where}: neplatný čas prijatia received_at")
    results = analyze_record(records)
    schema = document.get("export_schema")
    claimed = schema.get("experiment_id") if isinstance(schema, dict) else None
    if isinstance(claimed, str) and not any(row.get("experiment_id") == claimed for row in results):
        raise ReportError(f"evidence.records neobsahujú experiment {claimed}")
    if not results:
        raise ReportError("evidence.records neobsahujú použiteľný experiment")
    return results


def _write_outputs(args, markdown: str, payload: dict) -> int:
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
        print(f"JSON report: {args.json_path}")
    if args.out:
        Path(args.out).write_text(markdown, encoding="utf-8")
        print(f"Markdown report: {args.out}")
    else:
        print(markdown, end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m surebet.tipsport_feed.capacity_report",
        description="Report kapacity Tipsport merania zo záznamu receivera (--record), alebo "
                    "nezávislé prehratie uloženého LIVE/PRE-MATCH reportu (--experiment-json).")
    parser.add_argument("--record", help="JSONL záznam receivera (--record CESTA)")
    parser.add_argument("--series", help="JSONL séria monitora kapacity")
    parser.add_argument("--experiment-json", metavar="CESTA",
                        help="uložený report.json s evidence.records → LIVE/PRE-MATCH report bez receivera")
    parser.add_argument("--phase", help="názov fázy merania")
    parser.add_argument("--out", help="zapísať Markdown do súboru (inak stdout)")
    parser.add_argument("--json", dest="json_path", help="zapísať JSON report do súboru")
    args = parser.parse_args(argv)
    if args.experiment_json:
        if args.record or args.series:
            print("chyba: --experiment-json sa nedá kombinovať s --record/--series", file=sys.stderr)
            return 2
        try:
            experiments = load_experiment_json(Path(args.experiment_json))
        except ReportError as error:
            print(f"chyba: {error}", file=sys.stderr)
            return 2
        markdown = render_experiment_report(experiments)
        payload = {"source": str(args.experiment_json), "experiments": experiments}
        return _write_outputs(args, markdown, payload)
    try:
        report = build_report(args.record, args.series, phase=args.phase)
        markdown = render_markdown(report)
    except ReportError as error:
        print(f"chyba: {error}", file=sys.stderr)
        return 2
    return _write_outputs(args, markdown, report)


if __name__ == "__main__":
    sys.exit(main())
