"""Versioned native LMJPID research, not a scanner feed.

REST uses matchPatches.patches; native LM websocket packets carry {patch, version}.
The wire shape and +1 chain were replayed against the user's LIVE recording.
Unknown frames remain in the original export and never count as decoded prices.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter

from ..ingestion.transport.jsonpatch import apply_patch, PatchError
from .match_experiment import (
    _causal_rows, _before, _in_window, _int, _num, _pos_int, _text,
    _source_identity, _matches_bound_source, _lm_state, _opportunity_map,
    _snapshot_dict, _live_request_ok, _live_listing, _unique,
)

_DIAGNOSTICS = {
    "CAPTURE_COMPLETENESS_NOT_ESTABLISHED": "Nie je doložený celý začiatok navigácie a bezstratový zber; neprítomnosť odberu sa nedá tvrdiť.",
    "CAPTURE_SEQUENCE_INCOMPLETE": "Chýba súvislá pôvodná mseq tohto zdroja od začiatku merania.",
    "LMJPID_CONNECT_NOT_OBSERVED": "Chýba prijatý connect konkrétneho LMJPID na fyzickom sockete tohto zdroja.",
    "LM_SOURCE_NOT_VERIFIED": "LM má nedoložený alebo už vyradený socket/namespace; jeho ceny sa nezapočítali.",
    "UNSUPPORTED_LM_SCHEMA": "LM obsah je zachytený, ale nemá rozpoznanú version/patch obálku; pôvodný rámec zostáva v evidence.records.",
    "OVERVIEW_LISTING_NOT_OBSERVED": "Chýba použiteľný LE/LMEG zoznam viazaného prehľadu; detail-only príslušnosť je neznáma.",
    "CONTROL_VERSION_NOT_REACHED": "Predikcia nedosiahla verziu kontroly; zmenu počas kontrolnej medzery nemožno časovo priradiť.",
    "CONTROL_SNAPSHOT_ROLLBACK": "Kontrolná snímka je staršia než posledný aplikovaný LM stav; na potvrdenie pokrytia ju nemožno použiť.",
    "BASELINE_NOT_OBSERVED": "Chýba platné kompletné natívne telo úvodného detailu s identitou tohto zápasu.",
    "CONTROL_SNAPSHOT_NOT_OBSERVED": "Chýba platná kontrolná snímka po explicitnom konci tohto intervalu.",
    "EXPLICIT_WINDOW_END_NOT_OBSERVED": "Interval ešte nemá výslovnú koncovú značku; použi Obnoviť detail alebo Ukončiť interval bez detailu.",
    "DETAIL_ONLY_PRICE_CHANGE_NOT_OBSERVED": "Chýba rozhodujúca číselná zmena detail-only príležitosti.",
    "TARGET_LM_NOT_OBSERVED": "V definovanom okne neprišiel cenový LM rámec tohto zdroja a zápasu.",
    "TRANSPORT_OR_NAMESPACE_DISCONNECTED": "V meranom okne sa odpojil transport alebo cieľový namespace.",
    "SOURCE_IDENTITY_CHANGED": "Počas okna sa zmenila inštancia, generácia alebo cesta viazaného zdroja.",
    "MEASUREMENT_SEQUENCE_GAP": "V pôvodnej mseq tohto zdroja chýba prijatá správa; nemožno ju nahradiť seq inej karty.",
    "MEASUREMENT_LOSS": "Meranie hlási zahodené správy; cenové pokrytie sa neuznáva.",
    "LM_VERSION_GAP": "LM verzia nenadväzuje +1; ďalšie patche neobnovia platnosť bez novej natívnej baseline.",
    "LM_PATCH_FAILED": "Patch zlyhal; predchádzajúci stav ostal atómovo zachovaný, nie potvrdene aktuálny.",
}


def _entries(body: object) -> list[dict]:
    envelope = body.get("matchPatches") if isinstance(body, dict) else None
    entries = envelope.get("patches") if isinstance(envelope, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("UNSUPPORTED_LM_SCHEMA")
    for entry in entries:
        if (not isinstance(entry, dict) or _int(entry.get("version")) is None
                or entry["version"] < 0 or ("value" in entry) == ("patch" in entry)):
            raise ValueError("INVALID_VERSION_ENVELOPE")
    return entries


def _pairs(node: object) -> dict[tuple[int, int], dict]:
    opportunities, duplicates = _opportunity_map(node)
    if duplicates or any(_pos_int(item["event_id"]) is None for item in opportunities.values()):
        raise ValueError("AMBIGUOUS_OPPORTUNITY_IDENTITY")
    return {(opp_id, item["event_id"]): item for opp_id, item in opportunities.items()}


def _validate(node: object, match_id: int) -> None:
    if (not isinstance(node, dict) or _pos_int(node.get("id")) != match_id
            or not isinstance(node.get("eventTables"), list)):
        raise ValueError("WRONG_MATCH_OR_INCOMPLETE_STATE")
    for table in node["eventTables"]:
        if not isinstance(table, dict) or not isinstance(table.get("boxes"), list):
            raise ValueError("INCOMPLETE_EVENT_TABLE")
        for box in table["boxes"]:
            if not isinstance(box, dict) or not isinstance(box.get("cells"), list):
                raise ValueError("INCOMPLETE_BOX")
            for cell in box["cells"]:
                if (not isinstance(cell, dict) or _pos_int(cell.get("id")) is None
                        or _pos_int(cell.get("eventId")) is None
                        or (cell.get("odd") is not None and _num(cell["odd"]) is None)
                        or (cell.get("active") is not None and not isinstance(cell["active"], bool))):
                    raise ValueError("INCOMPLETE_OPPORTUNITY")
    _pairs(node)


class LMStream:
    """Atomic, strict +1 version chain. Failure is sticky for this measurement window."""

    def __init__(self, match_id: int, body: dict) -> None:
        self.match_id = match_id
        entries = _entries(body)
        for previous, entry in zip(entries, entries[1:]):
            if "patch" in entry and entry["version"] != previous["version"] + 1:
                raise ValueError("SNAPSHOT_VERSION_GAP")
        self.state = _lm_state(body)
        _validate(self.state, match_id)
        self.version = entries[-1]["version"]
        self.initial_version = self.version
        self.valid = True
        self.errors: list[str] = []
        self.gaps: list[dict] = []
        self.applied = 0
        self.unsupported = 0
        self.events: Counter = Counter()
        self.profiles: set[str] = set()
        self._fingerprints: dict[int, bytes] = {}

    def apply(self, frame: str) -> str:
        try:
            marker = frame.index("[")
            if not re.fullmatch(rf"42/LMJPID{self.match_id}sk,[0-9]*", frame[:marker]):
                raise ValueError("FRAME_NAMESPACE_MISMATCH")
            arguments = json.loads(frame[marker:])
            if not isinstance(arguments, list) or len(arguments) != 2 or not isinstance(arguments[0], str):
                raise ValueError("UNSUPPORTED_LM_SCHEMA")
            self.events[arguments[0]] += 1
            payload = arguments[1]
            if (arguments[0] != "LM" or not isinstance(payload, dict)
                    or set(payload) != {"patch", "version"} or not isinstance(payload["patch"], list)
                    or _int(payload["version"]) is None or payload["version"] < 0):
                raise ValueError("UNSUPPORTED_LM_SCHEMA")
            self.profiles.add("LM {patch, version} (native)")
        except (ValueError, TypeError, AttributeError):
            self.unsupported += 1
            self.valid = False
            self.errors.append("UNSUPPORTED_LM_SCHEMA")
            return "unsupported"
        if not self.valid:
            return "invalid"
        try:
            incoming = payload["version"]
            fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).digest()
            if incoming <= self.version:
                known = self._fingerprints.get(incoming)
                if known is not None and known != fingerprint:
                    raise ValueError("CONFLICTING_DUPLICATE_VERSION")
                return "duplicate"
            if incoming != self.version + 1:
                self.gaps.append({"expected": self.version + 1, "received": incoming})
                raise ValueError("LM_VERSION_GAP")
            candidate = apply_patch(copy.deepcopy(self.state), payload["patch"])
            _validate(candidate, self.match_id)
        except (PatchError, ValueError, KeyError, IndexError, TypeError) as error:
            self.valid = False
            self.errors.append(str(error) if isinstance(error, ValueError) and not isinstance(error, PatchError)
                               else "LM_PATCH_FAILED")
            return "invalid"
        self.state, self.version = candidate, incoming
        self._fingerprints[incoming] = fingerprint
        self.applied += 1
        return "applied"


def _rows(records: list[dict]) -> list[dict]:
    rows = []
    for order, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        receipt = record.get("channel") == "measure_receipt"
        message = record.get("receipt" if receipt else "message")
        if not isinstance(message, dict) or _num(message.get("at")) is None:
            continue
        client = record.get("client") or {}
        rows.append({"order": order, "key_at": message["at"], "at": message["at"],
                     "kind": "_sequence" if receipt else message.get("type"),
                     "channel": "measure" if receipt else record.get("channel"),
                     "instance": _text(client.get("instance")),
                     "source": _source_identity(record.get("source")), "message": message})
    return _causal_rows(rows)


def _snapshot(row: dict, match_id: int) -> dict | None:
    message = row["message"]
    if (row["kind"] != "live_snapshot" or message.get("status") != 200
            or not _live_request_ok(message.get("request_path"), match_id)):
        return None
    try:
        stream = LMStream(match_id, message.get("body"))
    except (ValueError, TypeError):
        return None
    return {**_snapshot_dict(row, "live"), "version": stream.version}


def _socket_event(sockets: dict, row: dict, namespace: str) -> None:
    message = row["message"]
    if row["kind"] == "live_socket" and message.get("state") == "capture_start":
        # The explicit reload starts a new document even when Chrome omits old socket close events.
        for previous in sockets.values():
            previous.update(active=False, namespace_connected=False)
        return
    socket = _text(message.get("socket"))
    if socket is None:
        return
    state = sockets.setdefault(socket, {"socket_id": socket, "opened_at": None,
        "handshake_at": None, "namespace_requested": False, "namespace_connected": False,
        "join_room_odds_requested": False, "active": False, "last_activity_at": None})
    if row["kind"] == "live_socket":
        kind = message.get("state")
        if kind == "open":
            state.update(opened_at=row["key_at"], active=True, namespace_connected=False)
        elif kind == "handshake" and state["opened_at"] is not None:
            state.update(handshake_at=row["key_at"], active=True, last_activity_at=row["key_at"])
        elif kind == "ping":
            state["last_activity_at"] = row["key_at"]
        elif kind in ("closed", "error"):
            state.update(active=False, namespace_connected=False)
    elif message.get("namespace") == namespace:
        if row["kind"] == "ns_seen":
            if message.get("kind") == "connect":
                if message.get("direction") == "received":
                    state["namespace_connected"] = True
                elif message.get("direction") == "sent":
                    state["namespace_requested"] = True
            elif message.get("kind") == "disconnect":
                state["namespace_connected"] = False
        elif row["kind"] == "ns_join" and message.get("room") == "ODDS":
            state["join_room_odds_requested"] = message.get("event") == "JOIN_ROOM"


def _comparison(baseline: dict | None, initial_node: dict | None, predicted_node: dict | None,
                final: dict | None, listing: set[int] | None, trusted: bool) -> tuple[dict, list[dict], list[dict]]:
    initial = _pairs(initial_node) if initial_node is not None else {}
    predicted = _pairs(predicted_node) if predicted_node is not None else {}
    final_node = _lm_state(final["body"]) if final else None
    final_pairs = _pairs(final_node) if final_node is not None else {}
    baseline_pairs = _pairs(_lm_state(baseline["body"])) if baseline else {}
    ready = baseline is not None and final is not None
    quotes, markets = [], {}
    for key in sorted(set(baseline_pairs) | set(initial) | set(final_pairs) | set(predicted)):
        before, after, forecast = initial.get(key), final_pairs.get(key), predicted.get(key)
        old = baseline_pairs.get(key)
        info = after or before or forecast or old
        identity = lambda item: None if item is None else (item["odd"], item["betting_enabled"])
        changed = identity(before) != identity(after) if ready else None
        matched = identity(forecast) == identity(after) if ready and trusted else None
        numeric = (before is not None and after is not None and before["odd"] is not None
                   and after["odd"] is not None and before["odd"] != after["odd"]) if ready else None
        availability = ((before is None) != (after is None)
                        or (before or {}).get("betting_enabled") != (after or {}).get("betting_enabled")
                        or ((before or {}).get("odd") is None) != ((after or {}).get("odd") is None)) if ready else None
        covered = bool(changed and matched) if ready and trusted else None
        quote = {"opp_id": key[0], "event_id": key[1], **{k: info.get(k) for k in
                 ("table_id", "table_name", "box_id", "box_name", "name", "label")},
                 "initial_odd": (old or {}).get("odd"), "interval_initial_odd": (before or {}).get("odd"),
                 "predicted_odd": (forecast or {}).get("odd") if trusted else None,
                 "final_odd": (after or {}).get("odd") if final else None,
                 "initial_present": old is not None if baseline else None,
                 "interval_initial_present": before is not None if initial_node is not None else None,
                 "predicted_present": forecast is not None if trusted else None,
                 "final_present": after is not None if final else None,
                 "initial_betting_enabled": (old or {}).get("betting_enabled"),
                 "interval_initial_betting_enabled": (before or {}).get("betting_enabled"),
                 "predicted_betting_enabled": (forecast or {}).get("betting_enabled") if trusted else None,
                 "final_betting_enabled": (after or {}).get("betting_enabled") if final else None,
                 "changed": changed, "price_changed": numeric, "availability_changed": availability,
                 "matched": matched, "covered_by_source": covered,
                 "detail_only": key[0] not in listing if listing is not None else None,
                 "outcome": "UNKNOWN" if matched is None else "COVERED" if covered else
                            "MISSED" if changed or not matched else "UNCHANGED"}
        quotes.append(quote)
        group = (info["table_id"], info["table_name"])
        market = markets.setdefault(group, {"table_id": group[0], "name": group[1], "cells": 0,
            "changed": 0 if ready else None, "covered": 0 if ready and trusted else None,
            "uncovered": 0 if ready and trusted else None, "mismatched": 0 if ready and trusted else None})
        market["cells"] += 1
        for field, test in (("changed", changed), ("covered", covered),
                            ("uncovered", changed and matched is False), ("mismatched", matched is False)):
            if market[field] is not None and test:
                market[field] += 1
    count = lambda predicate, assessed=True: sum(bool(predicate(q)) for q in quotes) if assessed else None
    detailed = listing is not None and ready
    summary = {"baseline_opps": len(baseline_pairs) if baseline else None,
               "interval_initial_opps": len(initial) if initial_node is not None else None,
               "final_opps": len(final_pairs) if final else None,
               "changed_opps": count(lambda q: q["changed"], ready),
               "covered_changes": count(lambda q: q["covered_by_source"], ready and trusted),
               "uncovered_changes": count(lambda q: q["changed"] and q["matched"] is False, ready and trusted),
               "mismatched_opps": count(lambda q: q["matched"] is False, ready and trusted),
               "availability_changed_opps": count(lambda q: q["availability_changed"], ready),
               "all_prices_match": all(q["predicted_odd"] == q["final_odd"] and q["predicted_present"] == q["final_present"] for q in quotes) if ready and trusted else None,
               "all_states_match": all(q["matched"] for q in quotes) if ready and trusted else None,
               "detail_only_opps": count(lambda q: q["detail_only"], listing is not None and baseline is not None),
               "detail_only_changed": count(lambda q: q["detail_only"] and q["changed"], detailed),
               "detail_only_price_changed": count(lambda q: q["detail_only"] and q["price_changed"], detailed),
               "detail_only_covered": count(lambda q: q["detail_only"] and q["covered_by_source"], detailed and trusted),
               "detail_only_missed": count(lambda q: q["detail_only"] and q["outcome"] == "MISSED", detailed and trusted)}
    return summary, quotes, list(markets.values())


def _stage(rows: list[dict], *, name: str, bound: dict, instance: str | None, match_id: int,
           baseline_row: dict | None, final_row: dict | None, start: dict | None, end: dict | None,
           capture_from_navigation: bool, dropped: int | None, listing: set[int] | None,
           problems: list[str]) -> dict:
    namespace = f"LMJPID{match_id}sk"
    baseline = _snapshot(baseline_row, match_id) if baseline_row else None
    final = _snapshot(final_row, match_id) if final_row else None
    stream = LMStream(match_id, baseline["body"]) if baseline else None
    initial_node = copy.deepcopy(stream.state) if stream else None
    sockets, missing, breaks = {}, [], []
    lm_messages = ignored = warmup = unverified = applied = 0
    freeze = False
    for row in rows:
        in_window = _in_window(row, start, end)
        scoped = _matches_bound_source(row, bound, instance, "live")
        if scoped and start is not None and not _before(row, start) and not freeze:
            initial_node = copy.deepcopy(stream.state) if stream else None
            freeze = True
        if end is not None and not _before(row, end):
            continue
        message, kind = row["message"], row["kind"]
        if scoped:
            if in_window and (kind in ("detached", "measure_stop", "resync_reload")
                    or kind == "live_socket" and message.get("state") in ("closed", "error", "capture_start")
                    or kind == "ns_seen" and message.get("namespace") == namespace and message.get("kind") == "disconnect"):
                breaks.append("TRANSPORT_OR_NAMESPACE_DISCONNECTED")
            if in_window and kind == "heartbeat" and (message.get("measure") or {}).get("lost", 0):
                breaks.append("MEASUREMENT_LOSS")
            _socket_event(sockets, row, namespace)
        elif (in_window and row["source"].get("tab_id") == bound.get("tab_id")
              and kind not in ("_sequence",)):
            breaks.append("SOURCE_IDENTITY_CHANGED")
        if kind != "ws_test" or _pos_int(message.get("match_id")) != match_id:
            continue
        if message.get("namespace") != namespace:
            continue
        if not scoped:
            if in_window:
                ignored += 1
            continue
        if stream is None or baseline_row is None:
            continue
        # LM môže predbehnúť dokončenie REST. Novšie verzie od začiatku požiadavky
        # patria do warmupu, nie do dôkazu zmeny po začiatku meraného okna.
        baseline_from = baseline["started_at"] if baseline["started_at"] is not None else baseline["at"]
        if row["key_at"] < baseline_from:
            continue
        if in_window:
            lm_messages += 1
        else:
            warmup += 1
        socket = sockets.get(message.get("socket"))
        verified = (socket is not None and socket["active"] and socket["opened_at"] is not None
                    and socket["handshake_at"] is not None and socket["namespace_connected"])
        if not verified:
            unverified += 1
            continue
        disposition = stream.apply(message.get("frame"))
        if in_window and disposition == "applied":
            applied += 1
    if not freeze and stream is not None:
        initial_node = copy.deepcopy(stream.state)
    audit_end = final_row if name == "detail_open" else end
    end_seq = (_pos_int(audit_end["message"].get("seq")) if audit_end is not None
               and audit_end["channel"] == "measure"
               and _matches_bound_source(audit_end, bound, instance, "live") else None)
    # getResponseBody môže priradiť seq až po neskoršie zachytených metadátach.
    # Audit prijatých správ sa preto končí pôvodnou mseq, nie časom zachytenia REST.
    audit = [r for r in rows if _matches_bound_source(r, bound, instance, "live")
             and r["channel"] == "measure"
             and ((end_seq is not None and _pos_int(r["message"].get("seq")) is not None
                   and r["message"]["seq"] <= end_seq)
                  or (end_seq is None and (audit_end is None or _before(r, audit_end) or r is audit_end)))]
    capture_starts = [r for r in audit if r["kind"] == "measure_start"]
    first = capture_starts[-1] if capture_starts else None
    seqs = {_pos_int(r["message"].get("seq")) for r in audit if r["channel"] == "measure"}
    first_seq = _pos_int(first["message"].get("seq")) if first else None
    last_seq = max((n for n in seqs if n is not None), default=None)
    gapless = (first_seq is not None and last_seq is not None and last_seq >= first_seq
               and len({n for n in seqs if n is not None and first_seq <= n <= last_seq}) == last_seq - first_seq + 1)
    if baseline is not None:
        # REST can come from the detail; mseq must be delimited by this phase's own source.
        preceding = [_pos_int(r["message"].get("seq")) for r in audit
                     if r["channel"] == "measure" and _before(r, baseline_row)
                     and _pos_int(r["message"].get("seq")) is not None]
        base_seq = preceding[-1] if preceding else min((n for n in seqs if n is not None), default=None)
        after_base = {n for n in seqs if n is not None and base_seq is not None and n >= base_seq}
        if after_base and len(after_base) != max(after_base) - base_seq + 1:
            breaks.append("MEASUREMENT_SEQUENCE_GAP")
    active = [s for s in sockets.values() if s["active"]]
    connected = any(s["namespace_connected"] for s in active)
    requested = any(s["namespace_requested"] for s in active)
    complete = bool(capture_from_navigation and end is not None and _int(dropped) == 0 and gapless
                    and active and first and not breaks and not unverified
                    and all(s["opened_at"] is not None and s["handshake_at"] is not None
                            and first["key_at"] <= s["opened_at"] for s in active))
    if not complete:
        missing.append("CAPTURE_COMPLETENESS_NOT_ESTABLISHED")
    if not gapless:
        missing.append("CAPTURE_SEQUENCE_INCOMPLETE")
    if not connected:
        missing.append("LMJPID_CONNECT_NOT_OBSERVED")
    if lm_messages == 0:
        missing.append("TARGET_LM_NOT_OBSERVED")
    if unverified:
        missing.append("LM_SOURCE_NOT_VERIFIED")
    if stream and stream.unsupported:
        missing.append("UNSUPPORTED_LM_SCHEMA")
    if _int(dropped) is not None and dropped > 0:
        breaks.append("MEASUREMENT_LOSS")
    if stream and not stream.valid and not stream.unsupported:
        breaks.extend(stream.errors)
    if listing is None:
        missing.append("OVERVIEW_LISTING_NOT_OBSERVED")
    if final and stream and stream.version != final["version"]:
        missing.append("CONTROL_VERSION_NOT_REACHED")
    rollback = bool(final and stream and final["version"] < stream.version)
    if rollback:
        missing.append("CONTROL_SNAPSHOT_ROLLBACK")
    if baseline is None:
        missing.append("BASELINE_NOT_OBSERVED")
    if final is None:
        missing.append("CONTROL_SNAPSHOT_NOT_OBSERVED")
    if end is None:
        missing.append("EXPLICIT_WINDOW_END_NOT_OBSERVED")
    if problems:
        breaks.append("INVALID_EXPERIMENT_BINDING")
    trusted = bool(stream and stream.valid and not breaks and not unverified and not rollback)
    summary, quotes, markets = _comparison(baseline, initial_node,
        stream.state if stream and trusted else None, final, listing, trusted)
    summary.update(lm_messages=lm_messages, applied_messages=applied,
                   ignored_wrong_source=ignored, warmup_lm_messages=warmup)
    pause = next((r for r in rows if r["kind"] == "live_pause"
                  and r["instance"] == instance and (end is None or _before(r, end))), None)
    if pause:
        outcome = "ABORTED"
    elif breaks:
        outcome = "INVALID_EVIDENCE"
    elif baseline is None:
        outcome = "WAITING_BASELINE"
    elif start is None:
        outcome = "WAITING_DETAIL_CLOSE"
    elif end is None or final is None:
        outcome = "WAITING_CONTROL"
    elif not trusted:
        outcome = "UNKNOWN"
    elif complete and not connected and lm_messages == 0:
        outcome = "NO_SUBSCRIPTION"
    elif summary["mismatched_opps"]:
        outcome = "MISSED"
    elif summary["detail_only_price_changed"]:
        outcome = "COVERED" if stream.version == final["version"] else "UNKNOWN"
    else:
        outcome = "AMBIGUOUS_NO_CHANGES"
    if not summary.get("detail_only_price_changed"):
        missing.append("DETAIL_ONLY_PRICE_CHANGE_NOT_OBSERVED")
    initial_at = start["key_at"] if start else None
    end_at = end["key_at"] if end else None
    gap = final["started_at"] - end_at if final and final["started_at"] is not None and end_at is not None else None
    continuity = {"proven": False, "status": "OBSERVED_BREAK" if breaks else "UNKNOWN",
                  "reasons": _unique(breaks) or ["FINITE_OBSERVATION_ONLY"],
                  "missing_evidence": _unique(missing),
                  "diagnostics": _unique(list(problems) + (stream.errors if stream else []) +
                    [_DIAGNOSTICS[code] for code in _unique(missing + breaks) if code in _DIAGNOSTICS] +
                    ["Porovnanie snímok dokladá iba pozorované koncové stavy, nie všetky medzikroky "
                     "ani úplnosť serverového odberu. Preto continuity.proven ostáva false."])}
    return {"outcome": outcome, "target_source": dict(bound), "baseline": baseline, "final": final,
            "interval": {"start_at": initial_at, "closed_at": initial_at if name == "overview_only" else None,
                         "end_at": end_at, "seconds": end_at - initial_at if end_at is not None and initial_at is not None else None,
                         "ended_explicitly": end is not None, "control_gap_seconds": gap},
            "summary": summary, "opportunities": quotes, "markets": markets, "continuity": continuity,
            "subscription": {"namespace": namespace, "namespace_requested": requested,
                "namespace_connected": connected if connected or complete else None,
                "join_room_odds_requested": any(s["join_room_odds_requested"] for s in active),
                "observed_lm_messages": lm_messages, "capture_complete": complete,
                "sockets": sorted(sockets.values(), key=lambda s: s["socket_id"]),
                "missing_evidence": _unique(missing)},
            "protocol": {"initial_version": stream.initial_version if stream else None,
                "predicted_version": stream.version if stream and stream.valid else None,
                "control_version": final["version"] if final else None,
                "events": dict(stream.events) if stream else {},
                "schema_profiles": sorted(stream.profiles) if stream else [],
                "unsupported_messages": stream.unsupported if stream else 0,
                "gaps": stream.gaps if stream else [], "diagnostics": stream.errors if stream else []},
            "limitations": ["Meranie nepreukazuje úplnú kontinuitu. Známy natívny formát sám nepotvrdzuje odber všetkých zápasov.",
                "Rozdiel v kontrolnej medzere sám nedokazuje čas ani príčinu straty odberu."]}


def build_experiment(experiment_id: str, records: list[dict], *, problems: list[str] | None = None) -> dict:
    rows = _rows(records)
    starts = [r for r in rows if r["kind"] == "live_start" and r["message"].get("experiment_id") == experiment_id]
    if not starts:
        raise ValueError("MISSING_EXPERIMENT_BINDING")
    origin, message = starts[0], starts[0]["message"]
    instance, match_id = origin["instance"], _pos_int(message.get("match_id"))
    if match_id is None:
        raise ValueError("INVALID_MATCH_ID")
    overview = {"tab_id": _pos_int(message.get("overview_tab_id")),
                "generation": _pos_int(message.get("overview_generation")), "path": _text(message.get("overview_path"))}
    detail = {"tab_id": _pos_int(message.get("detail_tab_id")),
              "generation": _pos_int(message.get("detail_generation")), "path": _text(message.get("detail_path"))}
    issues = list(problems or [])
    if any(r["message"] != message for r in starts[1:]):
        issues.append("Conflicting experiment binding")
    own = lambda r: r["instance"] == instance and r["message"].get("experiment_id") == experiment_id
    valid_marker = lambda r: own(r) and _matches_bound_source(r, overview, instance, "live")
    snapshots = [r for r in rows if own(r) and _snapshot(r, match_id) is not None]
    baseline = next((r for r in snapshots if _matches_bound_source(r, detail, instance, "live")), None)
    marker = next((r for r in rows if r["kind"] == "live_lm_control" and valid_marker(r)
        and r["message"].get("detail_tab_id") == detail["tab_id"]
        and r["message"].get("detail_generation") == detail["generation"]
        and r["message"].get("detail_path") == detail["path"]
        and baseline is not None and _before(baseline, r)), None)
    control = next((r for r in snapshots if marker is not None and _before(marker, r)
        and _matches_bound_source(r, detail, instance, "live")
        and _num(r["message"].get("started_at")) is not None
        and r["message"]["started_at"] >= marker["key_at"]), None)
    closed = next((r for r in rows if r["kind"] == "live_detail_closed" and valid_marker(r)
        and r["message"].get("detail_tab_id") == detail["tab_id"]
        and baseline is not None and _before(baseline, r)), None)
    end = next((r for r in rows if r["kind"] == "live_window_end" and valid_marker(r)
                and closed is not None and _before(closed, r)), None)
    opened = next((r for r in rows if r["kind"] == "live_detail_open" and valid_marker(r)
                  and end is not None and _before(end, r)), None)
    final = next((r for r in snapshots if opened is not None and _before(opened, r)
                  and r["source"]["tab_id"] == opened["message"].get("detail_tab_id")
                  and r["source"]["path"] == detail["path"]
                  and _num(r["message"].get("started_at")) is not None
                  and r["message"]["started_at"] >= end["key_at"]), None)
    listing_notes = []
    known, listed = _live_listing(rows, overview, baseline["key_at"] if baseline else None,
                                 match_id, instance, listing_notes)
    listing = listed if known else None
    open_stage = _stage(rows, name="detail_open", bound=detail, instance=instance, match_id=match_id,
        baseline_row=baseline, final_row=control, start=baseline, end=marker,
        capture_from_navigation=False,
        dropped=marker["message"].get("measure_dropped", closed["message"].get("measure_dropped") if closed else None) if marker else None,
        listing=listing, problems=issues)
    closed_stage = _stage(rows, name="overview_only", bound=overview, instance=instance, match_id=match_id,
        baseline_row=control or baseline, final_row=final, start=closed, end=end,
        capture_from_navigation=message.get("overview_capture_from_navigation") is True,
        dropped=end["message"].get("measure_dropped") if end else None,
        listing=listing, problems=issues)
    for stage in (open_stage, closed_stage):
        stage["limitations"].extend(listing_notes)
    return {"experiment_id": experiment_id, "match_id": match_id, "instance": instance,
            "mode": "live", "mechanism": "lmjpid", "overview_source": overview,
            "stages": {"detail_open": open_stage, "overview_only": closed_stage},
            **{key: closed_stage[key] for key in ("outcome", "baseline", "final", "interval", "summary",
               "opportunities", "markets", "continuity", "subscription", "limitations")},
            "sources": [], "protocol": {"schema": "LM {patch, version}",
                "note": "Native shape observed in finding 47; a matching shape alone never proves continuity."}}
