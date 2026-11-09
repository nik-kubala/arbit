"""Izolované karty Tipsportu: potvrdený LIVE a iba pozorované predzápasové snímky."""
from __future__ import annotations

import json
import logging
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from . import experiment_export
from .capacity import (MATCH_CLASSES, drift_between, namespace_class, namespace_match_id,
                       parse_lm_body, parse_uo_entries, snapshot_odds, snapshot_summary, table_coverage)
from .models import TransportEvent
from .prematch import PrematchFeed
from .match_experiment import MatchExperimentStore
from .receiver import CONTACT_TIMEOUT_SEC, CONNECTED, DISCONNECTED, LiveReceiver

_DETAIL_PAGE = re.compile(r"^/kurzy/zapas/[^/]+/(\d+)(?:/[^?]*)?$")
_DETAIL_REQUEST = re.compile(r"^/rest/offer/v3/matches/(\d+)$")
_SNAPSHOT_REASON = "REST snímky; kontinuita predzápasových aktualizácií nie je potvrdená"
log = logging.getLogger(__name__)

# Merací režim kapacity: mená a počty pre všetky karty; obsahy UO/LM len pre vybrané testovacie zápasy.
MAX_TEST_MATCHES = 10          # koľko testovacích zápasov sa ukladá na kartu
MAX_TEST_SNAPSHOTS = 10        # koľko LM snímok sa uchová na testovací zápas
MAX_HTTP_LOG = 100             # koľko HTTP chýb (mimo sledovaných endpointov) sa uchová
MAX_ERROR_LOG = 20             # koľko meracích chýb sa uchová na kartu


def _counter(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _test_entry() -> dict:
    return {"snapshots": [], "uo_odds": {}, "uo_messages": 0, "uo_entries": 0, "uo_last_at": None,
            "lm_messages": 0, "lm_last_at": None, "frames": 0, "events": {}, "last_frame_at": None,
            "last_event": None, "first": None, "last": None, "first_at": None,
            "interval_odds": {}, "drift": None}


def _integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _timestamp(value, fallback: float) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else fallback


@dataclass
class _Source:
    tab_id: int
    generation: int
    path: str
    mode: str
    last_contact_at: float
    live: LiveReceiver | None = None
    prematch: PrematchFeed | None = None
    last_seq: int | None = None
    live_seq: int = 0                  # interné poradie LIVE enginu nezávislé od generácií transportu
    attached: bool = True
    invalid_after: float | None = None
    expired: bool = False
    measure: dict | None = None        # merací režim: mená a počty; obsahy len pre testovacie zápasy
    measure_active: bool = False
    measure_last_seq: int | None = None


class FeedReceiver:
    """Každá generácia karty má vlastné seq, parser aj potvrdenie čerstvosti."""

    def __init__(self, clock: Callable[[], float] = time.time, record_path: str | None = None):
        self.clock = clock
        self.receiver_id = secrets.token_hex(8)
        self._lock = threading.RLock()
        self._sources: dict[int, _Source] = {}
        self._generations: dict[int, int] = {}
        self._instance: str | None = None
        self._client_version: str | None = None
        self._retired_instances: set[str] = set()
        self._empty_live = LiveReceiver(clock=clock)
        self._catalogue = {"captured_at": None, "nodes": [], "edges": []}
        self._experiments = MatchExperimentStore()  # nezávislé od životnosti detailovej karty
        self._saved_experiments: dict[str, dict] = {}          # hotové exporty experimentov
        self._record = open(record_path, "a", encoding="utf-8") if record_path else None
        self._running = False

    def start(self) -> None:
        """Zapne príjem; jednotlivé LIVE vlákna sa vytvárajú až s kartami."""
        with self._lock:
            self._running = True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            for source in self._sources.values():
                if source.live is not None:
                    source.live.stop()
            self._sources.clear()
            if self._record is not None:
                self._record.close()
                self._record = None

    def wait_idle(self) -> None:
        with self._lock:
            for source in self._sources.values():
                if source.live is not None:
                    source.live.wait_idle()

    def _invalidate(self, source: _Source, reason: str, now: float) -> None:
        source.invalid_after = max(source.invalid_after or now, now)
        log.warning("Tipsport %s karta %s: %s", source.mode, source.tab_id, reason)
        if source.prematch is not None:
            source.prematch.invalidate(reason)
        if source.live is not None:
            source.live.source.put(TransportEvent("transport_gap", now, {"reason": reason}))

    def _expire(self, now: float) -> None:
        for source in self._sources.values():
            if not source.expired and now - source.last_contact_at > CONTACT_TIMEOUT_SEC:
                self._invalidate(source, "karta sa prestala ozývať", now)
                source.expired = True

    def _drop_sources(self) -> None:
        for source in self._sources.values():
            if source.live is not None:
                source.live.stop()
        self._sources.clear()
        self._generations.clear()

    def accept(self, batch) -> dict:
        if not isinstance(batch, dict) or batch.get("protocol") != 2:
            raise ValueError("očakávaný protokol 2 s identitou karty")
        client, identity, messages = batch.get("client"), batch.get("source"), batch.get("messages")
        if not isinstance(client, dict) or not isinstance(client.get("instance"), str) or not client["instance"]:
            raise ValueError("chýba inštancia rozšírenia")
        if not isinstance(identity, dict) or not _integer(identity.get("tab_id")) or not _integer(identity.get("generation")) or identity["generation"] <= 0:
            raise ValueError("neplatná identita karty/generácie")
        path, mode = identity.get("path"), identity.get("mode")
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or mode not in ("live", "prematch"):
            raise ValueError("neplatný režim alebo cesta karty")
        expected_mode = ("live" if path == "/live" or path.startswith("/live/") else
                         "prematch" if path == "/kurzy" or path.startswith("/kurzy/") else None)
        if mode != expected_mode:
            raise ValueError("režim nezodpovedá sledovanej stránke")
        if not isinstance(messages, list) or not all(isinstance(m, dict) and _integer(m.get("seq")) and m["seq"] > 0 and isinstance(m.get("type"), str) for m in messages):
            raise ValueError("každá správa musí mať kladné seq a type")
        instance = client["instance"]
        submitted_ack = max((m["seq"] for m in messages), default=0)
        with self._lock:
            now = self.clock()
            self._expire(now)
            if not self._running:
                raise RuntimeError("receiver nie je spustený")
            if instance in self._retired_instances:
                return self._ignored(submitted_ack)
            if instance != self._instance:
                if self._instance is not None:
                    self._retired_instances.add(self._instance)
                self._drop_sources()
                self._instance = instance
            self._client_version = client.get("version")
            tab_id, generation = identity["tab_id"], identity["generation"]
            source = self._sources.get(tab_id)
            if source is None and generation <= self._generations.get(tab_id, 0):
                return self._ignored(submitted_ack)
            if source is not None and generation < source.generation:
                return self._ignored(submitted_ack)
            if source is None or generation > source.generation:
                previous = source
                source = _Source(tab_id, generation, path, mode, now)
                if previous is not None:
                    # meranie prežíva navigáciu v tej istej karte (snímky aj drift testovacieho zápasu)
                    source.measure = previous.measure
                    source.measure_active = previous.measure_active
                    source.measure_last_seq = previous.measure_last_seq
                if mode == "live":
                    if previous is not None and previous.live is not None:
                        # SPA môže ponechať ten istý fyzický socket aj jeho súvislé verzie.
                        # Cache sa zachová, ale nová generácia musí transport znovu potvrdiť.
                        source.live, source.live_seq = previous.live, previous.live_seq
                        source.live.source.put(TransportEvent("ws_closed", now, {"socket": source.live.socket_id}))
                    else:
                        source.live = LiveReceiver(clock=self.clock)
                        source.live.start()
                else:
                    if previous is not None and previous.live is not None:
                        previous.live.stop()
                    source.prematch = PrematchFeed()
                self._sources[tab_id] = source
                self._generations[tab_id] = generation
            elif source.path != path or source.mode != mode:
                raise ValueError("cesta/režim sa zmenili bez novej generácie")
            source.last_contact_at = now
            source.expired = False
            for message in messages:
                seq = message["seq"]
                if source.last_seq is not None and seq <= source.last_seq:
                    continue
                at = _timestamp(message.get("at"), now)
                if source.last_seq is not None and seq != source.last_seq + 1:
                    self._invalidate(source, "stratené správy tejto karty", now)
                source.last_seq = seq
                if self._record is not None:
                    self._record.write(json.dumps({"received_at": now, "client": client, "source": identity, "message": message}, ensure_ascii=False) + "\n")
                self._observe_experiment(identity, message, "live", now)
                if isinstance(message.get("measure"), dict):
                    try:
                        self._measure_heartbeat(source, message["measure"], now)
                    except Exception as error:
                        state = self._measure(source)
                        state["errors"].append({"at": now, "message": f"neplatný merací blok v heartbeate: {error}"})
                        del state["errors"][:-MAX_ERROR_LOG]
                kind = message["type"]
                if kind == "detached":
                    source.attached = False
                    self._invalidate(source, "karta odpojená", now)
                elif kind == "attached":
                    source.attached = True
                if source.live is not None:
                    source.live_seq += 1
                    source.live.accept({"protocol": 1, "client": client,
                                        "messages": [{**message, "seq": source.live_seq}]})
                elif source.prematch is not None:
                    self._prematch_message(source, message, at, now)
            if self._record is not None:
                self._record.flush()
            if source.live is not None:
                source.live.wait_idle()
                state = source.live.status()["status"]
                need_snapshot = source.attached and source.live.need_snapshot()
            else:
                state = source.prematch.snapshot_json(now)["status"] if source.attached else DISCONNECTED
                need_snapshot = False  # Nie je dovolené automatické prematch pollovanie.
            if not source.attached:
                if source.live is not None:
                    source.live.stop()
                del self._sources[tab_id]
            return {"ok": True, "receiver_id": self.receiver_id, "ack": source.last_seq,
                    "status": state, "need_snapshot": need_snapshot}

    def _ignored(self, ack: int) -> dict:
        return {"ok": True, "receiver_id": self.receiver_id, "ack": ack, "status": DISCONNECTED,
                "need_snapshot": False, "ignored": True}

    def _prematch_message(self, source: _Source, message: dict, at: float, now: float) -> None:
        if message["type"] == "rest":
            if message.get("status") != 200 or "body" not in message:
                self._invalidate(source, f"športová REST odpoveď HTTP {message.get('status')}", now)
                return
            started = _timestamp(message.get("started_at"), at)
            if source.invalid_after is not None and started < source.invalid_after:
                return
            endpoint, request_path = message.get("endpoint"), message.get("request_path", "")
            if endpoint == "detail":
                selected, requested = _DETAIL_PAGE.fullmatch(source.path), _DETAIL_REQUEST.fullmatch(request_path)
                if selected is None or requested is None or selected[1] != requested[1]:
                    self._invalidate(source, "detail nepatrí vybranému zápasu", now)
                    return
            try:
                source.prematch.ingest(endpoint, message["body"], at, request_path)
                source.expired = False
                catalogue = source.prematch.catalog_json()
                if catalogue.get("captured_at") is not None and (self._catalogue["captured_at"] is None or catalogue["captured_at"] > self._catalogue["captured_at"]):
                    self._catalogue = catalogue
            except (ValueError, TypeError, KeyError) as error:
                self._invalidate(source, f"neplatná športová odpoveď: {error}", now)
        elif message["type"] == "page_load" and isinstance(message.get("status"), int) and message["status"] >= 400:
            self._invalidate(source, "stránka ponuky nie je dostupná", now)

    # ------------------------------------------------------------------ merací režim kapacity
    def capacity_json(self) -> dict:
        """Merací prehľad (mená a počty; obsahy len pre vybrané testovacie zápasy)."""
        with self._lock:
            return self._capacity_json_locked()

    def accept_measure(self, batch) -> dict:
        """Meracia dávka z /ingest-measure. Medzera v seq ruší len meranie, nikdy LIVE stav.

        Inštanciu rozšírenia prepína výhradne živý kanál; meranie prijme len dávku, ktorá
        patrí aktuálnej inštancii, karte a generácii už sledovaného zdroja.
        """
        if not isinstance(batch, dict) or batch.get("protocol") != 2:
            raise ValueError("očakávaný protokol 2 s identitou karty")
        client, identity, messages = batch.get("client"), batch.get("source"), batch.get("messages")
        if not isinstance(client, dict) or not isinstance(client.get("instance"), str) or not client["instance"]:
            raise ValueError("chýba inštancia rozšírenia")
        if not isinstance(identity, dict) or not _integer(identity.get("tab_id")) or not _integer(identity.get("generation")) or identity["generation"] <= 0:
            raise ValueError("neplatná identita karty/generácie")
        path, mode = identity.get("path"), identity.get("mode")
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or mode not in ("live", "prematch"):
            raise ValueError("neplatný režim alebo cesta karty")
        if not isinstance(messages, list) or not all(
                isinstance(m, dict) and _integer(m.get("seq")) and m["seq"] > 0 and isinstance(m.get("type"), str)
                for m in messages):
            raise ValueError("každá správa musí mať kladné seq a type")
        if any((message["type"].startswith("pm_") and mode != "prematch")
               or (message["type"].startswith("live_") and mode != "live") for message in messages):
            raise ValueError("režim experimentu nezodpovedá režimu zdrojovej karty")
        instance = client["instance"]
        submitted = max((m["seq"] for m in messages), default=0)
        with self._lock:
            now = self.clock()
            self._expire(now)
            if not self._running:
                raise RuntimeError("receiver nie je spustený")
            if instance in self._retired_instances or (self._instance is not None and instance != self._instance):
                return self._ignored(submitted)
            if self._instance is None:
                self._instance = instance
                self._client_version = client.get("version")
            source = self._sources.get(identity["tab_id"])
            if source is None or source.generation != identity["generation"] or source.path != path or source.mode != mode:
                return self._ignored(submitted)          # meranie zatvorenej/starej generácie sa neukladá
            for message in messages:
                seq = message["seq"]
                if source.measure_last_seq is not None and seq <= source.measure_last_seq:
                    continue
                at = _timestamp(message.get("at"), now)
                if source.measure_last_seq is not None and seq != source.measure_last_seq + 1:
                    state = self._measure(source)
                    state["lost"] += seq - source.measure_last_seq - 1
                    state["last_lost_at"] = now
                    log.warning("Tipsport meranie %s: chýbajú meracie správy (%d–%d)", path,
                                source.measure_last_seq + 1, seq - 1)
                source.measure_last_seq = seq
                if self._record is not None:
                    self._record.write(json.dumps({"received_at": now, "channel": "measure", "client": client,
                                                   "source": identity, "message": message}, ensure_ascii=False) + "\n")
                self._observe_experiment(identity, message, "measure", now)
                try:
                    if not message["type"].startswith(("pm_", "live_")):
                        self._measure_message(source, message, at)
                except Exception as error:
                    state = self._measure(source)
                    state["errors"].append({"at": now, "message": f"neplatná meracia správa {message.get('type')}: {error}"})
                    del state["errors"][:-MAX_ERROR_LOG]
            if self._record is not None:
                self._record.flush()
            return {"ok": True, "receiver_id": self.receiver_id, "ack": source.measure_last_seq or submitted,
                    "measure": True}

    def _observe_experiment(self, identity: dict, message: dict, channel: str, now: float) -> None:
        try:
            self._experiments.observe(identity, message, channel=channel,
                                      received_at=now, instance=self._instance)
        except Exception as error:
            # Diagnostika nesmie zhodiť ani potvrdiť bežný LIVE/PRE-MATCH feed.
            log.warning("Meranie detailu: nespracovaná správa %s (%s)",
                        message.get("type"), type(error).__name__)

    def _measure(self, source: _Source) -> dict:
        if source.measure is None:
            source.measure = {"ns": {}, "joins": {}, "frames": {"rx": 0, "tx": 0}, "events": {},
                              "ws": {"open": 0, "closed": 0, "errors": 0, "refused": 0},
                              "http": {"403": 0, "429": 0, "4xx": 0, "5xx": 0},
                              "uo": 0, "uo_entries": 0, "uo_last_at": None, "lm": 0, "lm_last_at": None,
                              "lost": 0, "last_lost_at": None, "test": {}, "http_log": [], "errors": []}
        return source.measure

    def _measure_message(self, source: _Source, message: dict, at: float) -> None:
        kind = message["type"]
        state = self._measure(source)
        if kind == "measure_start":
            source.measure_active = True
        elif kind == "measure_stop":
            source.measure_active = False
        elif kind == "ns_seen":
            namespace = message.get("namespace")
            if not isinstance(namespace, str) or not namespace:
                return
            entry = state["ns"].setdefault(namespace, {"class": namespace_class(namespace), "rx": 0, "tx": 0,
                                                       "events": {}, "connects": 0, "first_at": at, "last_at": at})
            entry["connects"] += 1
            entry["last_at"] = max(entry["last_at"], at)
        elif kind == "ns_join":
            namespace, event = message.get("namespace"), message.get("event")
            if not isinstance(namespace, str) or not isinstance(event, str):
                return
            room = message.get("room") if isinstance(message.get("room"), str) else None
            entry = state["joins"].setdefault(namespace, {"event": event, "room": room, "count": 0, "last_at": at})
            entry["event"] = event
            if room is not None:
                entry["room"] = room
            entry["last_at"] = max(entry["last_at"], at)
        elif kind == "rest_status":
            state["http_log"].append({"at": at, "request_path": message.get("request_path"),
                                      "status": message.get("status")})
            del state["http_log"][:-MAX_HTTP_LOG]
        elif kind == "ws_refused":
            state["errors"].append({"at": at, "message": "odmietnuté pripojenie WebSocketu: "
                                   + str(message.get("error") or "neznámy dôvod")})
            del state["errors"][:-MAX_ERROR_LOG]
        elif kind == "rest_measure":
            self._measure_lm(source, message, at)
        elif kind == "ws_test":
            self._measure_ws_test(source, message, at)
        else:
            state["errors"].append({"at": at, "message": f"neznáma meracia správa {kind}"})
            del state["errors"][:-MAX_ERROR_LOG]

    def _measure_lm(self, source: _Source, message: dict, at: float) -> None:
        match_id = message.get("match_id")
        if not _integer(match_id) or message.get("status") != 200:
            return
        snapshot = parse_lm_body(message.get("body"))
        if snapshot is None:
            return
        state = self._measure(source)
        if match_id not in state["test"] and len(state["test"]) >= MAX_TEST_MATCHES:
            return
        test = state["test"].setdefault(match_id, _test_entry())
        if test["last"] is not None:
            interval = drift_between(test["last"], snapshot, test["interval_odds"])
            if test["drift"] is None:
                test["drift"] = interval
            else:
                for key in ("changed", "covered", "missed_count"):
                    test["drift"][key] += interval[key]
                test["drift"]["missed"] = sorted(set(test["drift"]["missed"]) | set(interval["missed"]))[:10]
        test["interval_odds"].clear()
        test["lm_messages"] += 1
        test["lm_last_at"] = at
        test["snapshots"].append({"at": at, **snapshot_summary(snapshot)})
        del test["snapshots"][:-MAX_TEST_SNAPSHOTS]
        if test["first"] is None:
            test["first"] = snapshot
            test["first_at"] = at
        test["last"] = snapshot

    def _measure_ws_test(self, source: _Source, message: dict, at: float) -> None:
        match_id = message.get("match_id")
        frame = message.get("frame")
        if not _integer(match_id) or not isinstance(frame, str):
            return
        state = self._measure(source)
        if match_id not in state["test"] and len(state["test"]) >= MAX_TEST_MATCHES:
            return
        test = state["test"].setdefault(match_id, _test_entry())
        event = message.get("event") if isinstance(message.get("event"), str) else None
        test["frames"] += 1
        test["last_frame_at"] = at
        test["last_event"] = event
        if event is not None:
            test["events"][event] = test["events"].get(event, 0) + 1
        if event == "UO":
            entries = parse_uo_entries(frame)
            if entries is None:
                return
            test["uo_messages"] += 1
            test["uo_entries"] += len(entries)
            state["uo_entries"] += len(entries)
            test["uo_last_at"] = at
            odds = test["uo_odds"]
            for entry in entries:
                if entry["odd"] is not None:
                    odds[entry["opp_id"]] = entry["odd"]
                    test["interval_odds"][entry["opp_id"]] = entry["odd"]
                else:
                    odds.setdefault(entry["opp_id"], None)

    def _measure_heartbeat(self, source: _Source, block: dict, now: float) -> None:
        """Kumulatívne súčty z heartbeatu; idempotentné, všade sa berú maximá."""
        state = self._measure(source)
        if "active" in block:
            source.measure_active = bool(block.get("active"))
        ns_block = block.get("ns")
        if isinstance(ns_block, dict):
            for namespace, entry in ns_block.items():
                if not isinstance(namespace, str) or not isinstance(entry, dict):
                    continue
                current = state["ns"].setdefault(namespace, {"class": namespace_class(namespace), "rx": 0, "tx": 0,
                                                             "events": {}, "connects": 0, "first_at": now, "last_at": now})
                current["rx"] = max(current["rx"], _counter(entry.get("rx")))
                current["tx"] = max(current["tx"], _counter(entry.get("tx")))
                last = entry.get("last")
                if isinstance(last, (int, float)) and not isinstance(last, bool):
                    current["last_at"] = max(current["last_at"], float(last))
                events = entry.get("events")
                if isinstance(events, dict):
                    for name, count in events.items():
                        if isinstance(name, str):
                            current["events"][name] = max(current["events"].get(name, 0), _counter(count))
        joins_block = block.get("joins")
        if isinstance(joins_block, dict):
            for namespace, entry in joins_block.items():
                if not isinstance(namespace, str) or not isinstance(entry, dict):
                    continue
                current = state["joins"].setdefault(namespace, {"event": "JOIN_ROOM", "room": None, "count": 0,
                                                               "last_at": now})
                if isinstance(entry.get("event"), str):
                    current["event"] = entry["event"]
                if isinstance(entry.get("room"), str):
                    current["room"] = entry["room"]
                current["count"] = max(current["count"], _counter(entry.get("count")))
                last = entry.get("last")
                if isinstance(last, (int, float)) and not isinstance(last, bool):
                    current["last_at"] = max(current["last_at"], float(last))
        for name, keys in (("ws", ("open", "closed", "errors", "refused")),
                           ("http", ("403", "429", "4xx", "5xx"))):
            wanted = block.get(name)
            if isinstance(wanted, dict):
                for key in keys:
                    state[name][key] = max(state[name][key], _counter(wanted.get(key)))
        frames = block.get("frames")
        if isinstance(frames, dict):
            state["frames"]["rx"] = max(state["frames"]["rx"], _counter(frames.get("rx")))
            state["frames"]["tx"] = max(state["frames"]["tx"], _counter(frames.get("tx")))
        events = block.get("events")
        if isinstance(events, dict):
            for name, count in events.items():
                if isinstance(name, str):
                    state["events"][name] = max(state["events"].get(name, 0), _counter(count))
        state["uo"] = max(state["uo"], _counter(block.get("uo")))
        state["lm"] = max(state["lm"], _counter(block.get("lm")))
        for key, target in (("uo_last", "uo_last_at"), ("lm_last", "lm_last_at")):
            value = block.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                state[target] = max(state[target] or 0.0, float(value))
        test_block = block.get("test")
        if isinstance(test_block, dict):
            for match_id, entry in test_block.items():
                if not isinstance(entry, dict) or not re.fullmatch(r"\d+", str(match_id)):
                    continue
                key = int(str(match_id))
                if key not in state["test"] and len(state["test"]) >= MAX_TEST_MATCHES:
                    continue
                test = state["test"].setdefault(key, _test_entry())
                test["uo_messages"] = max(test["uo_messages"], _counter(entry.get("uo")))
                test["lm_messages"] = max(test["lm_messages"], _counter(entry.get("lm")))
                for field, target in (("uo_last", "uo_last_at"), ("lm_last", "lm_last_at")):
                    value = entry.get(field)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        test[target] = max(test[target] or 0.0, float(value))

    def _capacity_json_locked(self) -> dict:
        now = self.clock()
        session = {"namespaces_active": 0, "namespaces_distinct": 0, "namespaces_by_class": {},
                   "join_requested": 0, "joins_by_event": {}, "joins_by_room": {},
                   "distinct_join_namespaces": 0, "rooms_with_observed_updates": 0,
                   "distinct_match_rooms": 0, "frames_rx": 0, "frames_tx": 0, "events_rx": {},
                   "ws": {"open": 0, "closed": 0, "errors": 0, "refused": 0},
                   "http": {"403": 0, "429": 0, "4xx": 0, "5xx": 0}, "uo": 0, "lm": 0,
                   "uo_entries": 0, "test_matches": 0, "test_full": 0, "test_current": 0,
                   "test_drift_missed": 0, "test_unknown_opps": 0, "measure_lost": 0, "reconnects": 0}
        sources = []
        class_names: dict[str, set[str]] = {}
        observed_rooms: set[str] = set()
        join_names: set[str] = set()
        match_rooms: set[int] = set()
        enabled = False
        measured = False
        for source in self._sources.values():
            if source.measure is None:
                continue
            measured = True
            enabled = enabled or source.measure_active
            state = source.measure
            connected = source.attached and now - source.last_contact_at <= CONTACT_TIMEOUT_SEC
            live_connected = bool(connected and source.live is not None
                                  and source.live.status()["status"] == CONNECTED)
            ns_json = {}
            for namespace, entry in sorted(state["ns"].items()):
                ns_json[namespace] = {"class": entry["class"], "rx": entry["rx"], "tx": entry["tx"],
                                      "events": dict(entry["events"]), "connects": entry["connects"],
                                      "first_at": entry["first_at"], "last_at": entry["last_at"]}
                class_names.setdefault(entry["class"], set()).add(namespace)
                if entry["class"] in MATCH_CLASSES:
                    match_id = namespace_match_id(namespace)
                    if match_id is not None:
                        match_rooms.add(match_id)
                    if any(entry["events"].values()):
                        observed_rooms.add(namespace)
            session["namespaces_active"] += len(state["ns"])
            joins_json = []
            for namespace, entry in sorted(state["joins"].items()):
                joins_json.append({"namespace": namespace, "event": entry["event"], "room": entry["room"],
                                   "count": entry["count"], "last_at": entry["last_at"]})
                join_names.add(namespace)
                session["join_requested"] += entry["count"]
                session["joins_by_event"][entry["event"]] = session["joins_by_event"].get(entry["event"], 0) + entry["count"]
                room = entry["room"] or "?"
                session["joins_by_room"][room] = session["joins_by_room"].get(room, 0) + entry["count"]
            tests = []
            for match_id in sorted(state["test"]):
                test = state["test"][match_id]
                first, last = test["first"], test["last"]
                uo_odds = test["uo_odds"]
                known = set(snapshot_odds(first)) if first is not None else set()
                unknown = [opp for opp in sorted(uo_odds) if opp not in known]
                drift = test["drift"]
                if first is None:
                    match_state = "NO_SNAPSHOT"
                elif unknown:
                    match_state = "INCOMPLETE"
                elif drift is not None and drift["missed_count"] > 0:
                    match_state = "DRIFT"
                elif (source.measure_active and live_connected and drift is not None
                      and not (state["last_lost_at"] is not None
                               and test["first_at"] <= state["last_lost_at"])):
                    match_state = "CURRENT"
                else:
                    match_state = "FULL"
                tests.append({"match_id": match_id, "state": match_state,
                              "snapshots": [dict(item) for item in test["snapshots"]],
                              "lm_messages": test["lm_messages"], "uo_messages": test["uo_messages"],
                              "uo_entries": test["uo_entries"], "uo_last_at": test["uo_last_at"],
                              "lm_last_at": test["lm_last_at"],
                              "frames": test["frames"], "events": dict(test["events"]),
                              "last_event": test["last_event"], "last_frame_at": test["last_frame_at"],
                              "known_opps": len(known), "uo_opps": len(uo_odds),
                              "unknown_opps": unknown[:10], "unknown_count": len(unknown),
                              "tables": table_coverage(first, set(uo_odds)) if first is not None else [],
                              "drift": drift})
                session["test_matches"] += 1
                session["test_full"] += 1 if first is not None else 0
                session["test_current"] += 1 if match_state == "CURRENT" else 0
                session["test_drift_missed"] += drift["missed_count"] if drift else 0
                session["test_unknown_opps"] += len(unknown)
            session["frames_rx"] += state["frames"]["rx"]
            session["frames_tx"] += state["frames"]["tx"]
            for name, count in state["events"].items():
                session["events_rx"][name] = session["events_rx"].get(name, 0) + count
            for key in ("open", "closed", "errors", "refused"):
                session["ws"][key] += state["ws"][key]
            session["reconnects"] += max(0, state["ws"]["open"] - 1)
            for key in ("403", "429", "4xx", "5xx"):
                session["http"][key] += state["http"][key]
            session["uo"] += state["uo"]
            session["lm"] += state["lm"]
            session["uo_entries"] += state["uo_entries"]
            session["measure_lost"] += state["lost"]
            sources.append({"tab_id": source.tab_id, "generation": source.generation, "path": source.path,
                            "mode": source.mode, "active": source.measure_active, "lost": state["lost"],
                            "namespaces": ns_json, "joins": joins_json, "frames": dict(state["frames"]),
                            "events": dict(state["events"]), "ws": dict(state["ws"]), "http": dict(state["http"]),
                            "uo": state["uo"], "lm": state["lm"], "uo_entries": state["uo_entries"],
                            "uo_last_at": state["uo_last_at"], "lm_last_at": state["lm_last_at"],
                            "test_matches": tests, "http_log": list(state["http_log"]),
                            "errors": list(state["errors"])})
        namespaces_distinct: set[str] = set()
        for names in class_names.values():
            namespaces_distinct |= names
        session["namespaces_distinct"] = len(namespaces_distinct)
        session["namespaces_by_class"] = {name: len(sorted(names)) for name, names in sorted(class_names.items())}
        session["distinct_join_namespaces"] = len(join_names)
        session["rooms_with_observed_updates"] = len(observed_rooms)
        session["distinct_match_rooms"] = len(match_rooms)
        experiments = self._experiments.results()
        return {"enabled": enabled, "measured": measured, "session": session, "sources": sources,
                "prematch_experiments": [item for item in experiments if item.get("mode", "prematch") == "prematch"],
                "live_experiments": [item for item in experiments if item.get("mode") == "live"]}

    def selected_live(self) -> LiveReceiver:
        with self._lock:
            now = self.clock()
            self._expire(now)
            candidates = [s.live for s in self._sources.values() if s.live is not None and s.attached and now - s.last_contact_at <= CONTACT_TIMEOUT_SEC]
            healthy = [live for live in candidates if live.status()["usable"]]
            return max(healthy, key=lambda live: live.snapshot_json()["confirmed_at"]) if healthy else (candidates[-1] if candidates else self._empty_live)

    def snapshot_json(self) -> dict:
        with self._lock:
            return self.selected_live().snapshot_json()

    def live_json(self, tab_id: int) -> dict:
        """LIVE stav výhradne zadanej karty; nikdy nepreberie globálne vybraný zdroj."""
        with self._lock:
            now = self.clock()
            self._expire(now)
            source = self._sources.get(tab_id)
            if (source is None or source.mode != "live" or source.live is None
                    or not source.attached or now - source.last_contact_at > CONTACT_TIMEOUT_SEC):
                return {**self._empty_live.snapshot_json(), "source": None}
            return {**source.live.snapshot_json(),
                    "source": {"tab_id": source.tab_id, "generation": source.generation,
                               "path": source.path, "mode": source.mode}}

    def catalog_json(self) -> dict:
        with self._lock:
            return self._catalogue

    def prematch_json(self, tab_id: int | None = None) -> dict:
        with self._lock:
            now = self.clock()
            self._expire(now)
            matches, chosen, coverage = {}, {}, []
            tabs = []
            selected_status = DISCONNECTED
            selected_reasons = ["Vybraná karta sa nesleduje."]
            for source in self._sources.values():
                if source.prematch is None:
                    continue
                tabs.append({"tab_id": source.tab_id, "generation": source.generation, "path": source.path})
                if tab_id is not None and source.tab_id != tab_id:
                    continue
                snapshot = source.prematch.snapshot_json(now)
                active = source.attached and now - source.last_contact_at <= CONTACT_TIMEOUT_SEC
                if tab_id is not None:
                    selected_status = snapshot["status"] if active else DISCONNECTED
                    selected_reasons = snapshot["reasons"] if active else ["Karta nie je pripojená k receiveru."]
                if not active or snapshot["status"] != "SNAPSHOT_ONLY":
                    continue
                origin = {"tab_id": source.tab_id, "generation": source.generation, "path": source.path}
                coverage.extend({**item, "source": origin} for item in snapshot.get("coverage", []))
                for match in snapshot["matches"]:
                    match_id = match["match_id"]
                    matches.setdefault(match_id, {**match, "markets": []})
                    for market in match["markets"]:
                        captured = max((s["updated_at"] for s in market["selections"]), default=snapshot.get("captured_at") or 0)
                        priority = (market["source"]["endpoint"] == "detail", captured)
                        key = match_id, market["event_id"]
                        if key not in chosen or priority > chosen[key][0]:
                            chosen[key] = (priority, {**market, "source": {
                                **market["source"], **origin, "captured_at": captured}})
            for (match_id, _), (_, market) in chosen.items():
                matches[match_id]["markets"].append(market)
            result = list(matches.values())
            captured = max((market["source"]["captured_at"] for match in result for market in match["markets"]), default=None)
            state = ("SNAPSHOT_ONLY" if result else "WAITING_SNAPSHOT") if tab_id is None else selected_status
            reasons = [_SNAPSHOT_REASON] if tab_id is None else (selected_reasons or [_SNAPSHOT_REASON])
            return {"status": state, "usable": False, "reasons": reasons,
                    "generated_at": now, "captured_at": captured,
                    "matches": sorted(result, key=lambda match: match["match_id"]), "coverage": coverage,
                    "tabs": sorted(tabs, key=lambda tab: tab["tab_id"]), "selected_tab_id": tab_id}

    # ------------------------------------------------------------------ experiment API
    def experiment_json(self, experiment_id: str, mode: str) -> dict | None:
        """Výsledok iba požadovaného režimu; LIVE a PRE-MATCH sa nesmú zameniť."""
        with self._lock:
            result = self._experiments.result(experiment_id)
            return result if result is not None and result.get("mode", "prematch") == mode else None

    def save_experiment(self, experiment_id: str, instance: str, mode: str) -> dict:
        """Atómový export vlastného experimentu daného režimu; prvý export ostáva zmrazený."""
        with self._lock:
            result = self.experiment_json(experiment_id, mode)
            if result is None:
                raise KeyError(experiment_id)
            owner = result.get("instance")
            if not isinstance(instance, str) or instance == "" or instance != owner:
                raise PermissionError("experiment patrí inej inštancii rozšírenia")
            saved = self._saved_experiments.get(experiment_id)
            if saved is not None:
                return saved["response"]
            record = self._experiments.export_record(experiment_id)
            files = experiment_export.save_export(experiment_id, result, record)
            response = {"ok": True, "experiment_id": experiment_id,
                        "report_url": f"/{mode}/experiments/{experiment_id}/report",
                        "files": files}
            self._saved_experiments[experiment_id] = {
                "mode": mode,
                "response": response,
                "files": files,
                "html": experiment_export.render_report_html(experiment_id, result)}
            return response

    def experiment_export_file(self, experiment_id: str, key: str, mode: str) -> str | None:
        with self._lock:
            saved = self._saved_experiments.get(experiment_id)
            return saved["files"].get(key) if saved is not None and saved["mode"] == mode else None

    def experiment_report_html(self, experiment_id: str, mode: str) -> str | None:
        with self._lock:
            saved = self._saved_experiments.get(experiment_id)
            return saved["html"] if saved is not None and saved["mode"] == mode else None

    def status(self) -> dict:
        with self._lock:
            now = self.clock()
            self._expire(now)
            status = self.selected_live().status()
            sources = []
            for source in self._sources.values():
                detail = source.live.status() if source.live is not None else source.prematch.snapshot_json(now)
                state = detail["status"]
                if not source.attached or now - source.last_contact_at > CONTACT_TIMEOUT_SEC:
                    state = DISCONNECTED
                sources.append({"tab_id": source.tab_id, "generation": source.generation, "path": source.path,
                                "mode": source.mode, "status": state, "reasons": detail["reasons"],
                                "last_contact_at": source.last_contact_at})
            snapshot = self.prematch_json()
            last_contact = max((s.last_contact_at for s in self._sources.values()), default=None)
            status["extension"] = {"instance": self._instance, "version": self._client_version,
                                   "last_contact_at": last_contact,
                                   "contact_age": now - last_contact if last_contact is not None else None}
            status.update({"receiver_id": self.receiver_id, "sources": sources,
                           "prematch": {"status": snapshot["status"], "usable": False,
                                        "matches": len(snapshot["matches"]),
                                        "markets": sum(len(m["markets"]) for m in snapshot["matches"]),
                                        "selections": sum(len(mk["selections"]) for m in snapshot["matches"] for mk in m["markets"]),
                                        "captured_at": snapshot["captured_at"]},
                           "capacity": self._capacity_json_locked(),
                           "features": {"prematch_auto_export": True, "prematch_evidence_version": 1,
                                        "live_auto_export": True, "live_evidence_version": 1,
                                        "live_lmjpid_evidence_version": 1}})
            return status
