"""Zdroje dát pre TipsportFeed: rozhranie zdroja, offline záznam a generický živý cyklus follow().

Parser nevie nič o sieti. Zdroj dodá REST snapshoty a udalosti v poradí prijatia; TipsportFeed
z nich drží stav. Živý zdroj z Chrome rozšírenia je v receiver.py.
"""
from __future__ import annotations

import json
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Protocol

from ..ingestion.transport.socketio import parse_event
from .feed import TipsportFeed
from .models import (FeedMessage, FeedSnapshot, OddsChange, SnapshotBundle, SnapshotMessage, TransportEvent,
                     UpdateResult)

# Očistený záznam z 5. 11. 2026; je v balíku, aby ho nasadila aj aktualizácia z panela (UPDATE_ALLOWED_TOP).
RECORDED_DIR = Path(__file__).resolve().parent / "fixtures"


class TipsportFeedSource(Protocol):
    """Rozhranie zdroja dát. Zdroj nesmie automatizovať prihlásenie ani obchádzať ochranu stránky.

    Zmluva:
    - snapshots(): aktuálne úplné REST stavy entít a kurzov (+ voliteľne katalóg trhov) s časom prijatia.
      Offline záznam ich má vždy; živý zdroj vráti posledné zachytené (LookupError, ak ešte nie sú).
    - messages(): položky v poradí prijatia s časom prijatia – FeedMessage (LE/LMEG…), pri živom zdroji
      aj SnapshotMessage (stránka stiahla nový snapshot, napr. po obnovení) a TransportEvent (stav
      spojenia). Socket.IO rámce dekóduje parse_socketio_frame(). Správy pred snapshotom netreba
      zahadzovať – feed si ich odloží a po snapshote doplní podľa verzie.
    - Pri needs_resync živý zdroj čaká na nový snapshot zo stránky; parser nikdy nesieťuje.
    """

    def snapshots(self) -> SnapshotBundle: ...

    def messages(self) -> Iterable[FeedMessage | SnapshotMessage | TransportEvent]: ...


def parse_socketio_frame(frame: str, received_at: float | None = None) -> FeedMessage | None:
    """Textový WebSocket rámec -> FeedMessage; riadiace rámce (open, ping, pong, connect…) -> None."""
    parsed = parse_event(frame)
    if parsed is None:
        return None
    # LE/LMEG majú v zázname vždy jeden argument; viac argumentov nezahadzujeme (feed ich odmietne)
    payload = parsed.args[0] if len(parsed.args) == 1 else (list(parsed.args) or None)
    return FeedMessage(parsed.event, payload, received_at, parsed.namespace)


def _load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


class RecordedTipsportSource:
    """Offline záznam: REST snapshoty a JSONL s udalosťami {time, namespace, event, version, patch}."""

    ENTITIES, ODDS, CATALOG, TIMES = ("entities_snapshot.json", "odds_snapshot.json",
                                      "event_groups_matches.json", "snapshot_times.json")

    def __init__(self, directory: str | Path, updates: str = "updates_tezt.jsonl"):
        self.directory = Path(directory)
        self.updates = updates

    def snapshots(self) -> SnapshotBundle:
        d = self.directory
        times = _load_json(d / self.TIMES) if (d / self.TIMES).exists() else {}
        catalog = _load_json(d / self.CATALOG) if (d / self.CATALOG).exists() else None
        return SnapshotBundle(_load_json(d / self.ENTITIES), _load_json(d / self.ODDS), catalog,
                              times.get(self.ENTITIES), times.get(self.ODDS))

    def messages(self) -> Iterator[FeedMessage]:
        with (self.directory / self.updates).open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                # pôvodný WS payload je {"version", "patch"}; chýbajúce pole nedopĺňame (feed ho odmietne)
                payload = {k: rec[k] for k in ("version", "patch") if k in rec}
                yield FeedMessage(rec["event"], payload, rec.get("time"), rec.get("namespace"))


@dataclass(frozen=True)
class ReplayReport:
    feed: TipsportFeed
    results: list[UpdateResult]       # výsledok každej správy v poradí záznamu
    snapshot: FeedSnapshot            # normalizovaný stav po prehratí

    @property
    def changes(self) -> list[OddsChange]:
        return [c for r in self.results for c in r.changes]


def replay(source: TipsportFeedSource, feed: TipsportFeed | None = None) -> ReplayReport:
    """Nahrá snapshoty a prehrá všetky správy zdroja (bez resyncu – záznam nový snapshot nemá)."""
    feed = feed or TipsportFeed()
    feed.load(source.snapshots())
    results = [r for m in source.messages() for r in feed.ingest(m)]
    return ReplayReport(feed, results, feed.snapshot())


def follow(source: TipsportFeedSource, feed: TipsportFeed,
           on_item: Callable[[Any, list[UpdateResult]], None] | None = None,
           lock: AbstractContextManager | None = None,
           accept_item: Callable[[Any], bool] | None = None) -> None:
    """Priebežne spracúva messages() živého zdroja, kým sa prúd neskončí.

    Živý zdroj posiela v prúde aj SnapshotMessage (stránka stiahla nový snapshot) a TransportEvent
    (stav spojenia); feed spracuje prvé dva typy, on_item dostane všetko aj s výsledkami.
    accept_item môže pod tým istým zámkom odmietnuť položku starého transportu ešte pred parserom.
    """
    for item in source.messages():
        with lock or nullcontext():
            if accept_item is not None and not accept_item(item):
                continue
            results = [] if isinstance(item, TransportEvent) else feed.ingest(item)
            if on_item is not None:
                on_item(item, results)
