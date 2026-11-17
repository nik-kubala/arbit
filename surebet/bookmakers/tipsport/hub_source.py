"""Zber Tipsportu (Chrome rozšírenie -> receiver -> `surebet/tipsport_feed`) ako dávky kontraktu.

Zber vlastní receiver: rozšírenie posiela natívne REST/WS dáta, `tipsport_feed` ich parsuje a drží
normalizovaný stav. Tento modul je jediné miesto, kde sa ten stav prekladá na `surebet-odds/1`:

  live      LE/LMEG snímka (`FeedReceiver.snapshot_json()`) – všetky trhy zápasu, ktoré receiver má
  prematch  predzápasové snímky (`FeedReceiver.prematch_json()`) – TOP, ponuka, detail

Exportujú sa VŠETKY trhy, nie pomenovaný výber: čo scanner nepozná, vykáže most ako `unclassified`
a nič nezmizne ticho. Čerstvosť sa nevyraďuje tu – ide v `Fixture.confirmed_at`/`max_age` a v `Health`,
takže neaktuálne dáta odmietne most na strane scannera s dôvodom.

`HubExport` drží `OddsStore` zberného procesu a obsluhuje `GET /odds/v1/sources` a
`GET /odds/v1/changes` cez `wire.respond`; receiver ich vystaví a scanner ich číta cez
`INGEST_REMOTE=tipsport=<url>`. Hub sa číta najviac raz za sekundu a iba keď sa niekto pýta.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from ...ingestion import wire
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ...ingestion.store import OddsStore
from . import INFO
from . import mapping

LIVE, PREMATCH = "live", "prematch"
PUMP_EVERY_SEC = 1.0
HEALTH_TTL = 30.0          # ďalšia dávka príde každé ~2 s; po tomto čase je zdroj v store stale
LIVE_MAX_AGE_SEC = 30.0    # rovnaké ako LIVE_MAX_AGE_SEC v config.py – starší LIVE kurz scanner nepoužije
PREMATCH_MAX_AGE_SEC = 300.0   # predzápasové snímky nemajú plánovanú obnovu; platia len chvíľu

_PREMATCH_REASON = ("kontinuita predzápasových kurzov nie je potvrdená (docs/tipsport-prematch-discovery.md), "
                    "preto sa snímky zbierajú, ale do arbitráže nevstupujú")
_LIVE_WINDOW = ("LIVE snímka LMEG obsahuje len trhy práve zobrazené na živej stránke, nie všetky "
                "`countEventTables` zápasu; chýbajúce trhy sú viditeľné ako market shortfall")
_NOT_STARTED = "zápasy pred začiatkom z LIVE zoznamu sa neexportujú ako LIVE ceny, kým sa nezačnú"
_PREMATCH_TOP = "TOP prehľad nemá identitu typu trhu (len bunky), preto sa jeho trhy neklasifikujú"
_PREMATCH_PAGING = ("stránkovanie predzápasovej ponuky nie je overené (pagination.nextPage v záznamoch "
                    "vždy false); počet zápasov, ktoré stávkovka deklaruje, sa z odpovedí spoľahlivo nezistí")


def _offered(match: Mapping[str, Any]) -> bool:
    """LIVE zápas patrí do LIVE cien až po začiatku; `not_started` True/None znamená ešte nezačal."""
    return match.get("not_started") is False


def _max_time(values: Iterable[Any]) -> float:
    return max((v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)), default=0.0)


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class HubSource:
    """Aktuálny stav receivera ako dávky kontraktu. Nie je thread-safe; `HubExport` ho serializuje."""

    def __init__(self, hub, clock: Callable[[], float] = time.time):
        self.hub, self.clock = hub, clock
        self._builders = {name: BatchBuilder(INFO.bookmaker, name, clock) for name in (LIVE, PREMATCH)}

    def collect(self) -> list[Batch]:
        """Jedna snímka receivera -> dve dávky (LIVE, PREMATCH). Nikdy nečaká na sieť."""
        now = self.clock()
        live_json = self.hub.snapshot_json()
        prematch_json = self.hub.prematch_json()
        catalog = self.hub.catalog_json()
        live_items, live_coverage, live_health = self._live(live_json, now)
        prematch_items, prematch_coverage, prematch_health = self._prematch(prematch_json, catalog, now)
        return [self._builders[LIVE].build(live_items, live_health, live_coverage),
                self._builders[PREMATCH].build(prematch_items, prematch_health, prematch_coverage)]

    def resync(self, source: str) -> None:
        """Store stratil kontinuitu zdroja – ďalšia dávka musí byť snapshot."""
        self._builders[source].reset()

    # ------------------------------------------------------------------ LIVE
    def _live(self, snapshot: Mapping[str, Any], now: float) -> tuple[list[Item], Coverage, Health]:
        usable = snapshot.get("usable") is True
        confirmed = snapshot.get("confirmed_at")
        at = float(confirmed) if isinstance(confirmed, (int, float)) and not isinstance(confirmed, bool) else now
        matches = list(snapshot.get("matches") or ())
        items, not_started, declared_markets = [], 0, 0
        for match in matches:
            declared_markets += _count(match.get("declared_markets"))
            if not _offered(match):
                not_started += 1
                continue
            markets = match.get("markets") or ()
            declared = _count(match.get("declared_markets")) or None
            fixture = mapping.fixture(match, live=True, confirmed_at=at, max_age=LIVE_MAX_AGE_SEC,
                                      complete=bool(declared is not None and len(markets) >= declared),
                                      transport="ws", declared_markets=declared)
            items.append(Item.of(fixture))
        declared = {"fixtures": len(matches), "markets": declared_markets}
        pending = {"fixtures": not_started} if not_started else {}
        gaps = (_LIVE_WINDOW,) + ((_NOT_STARTED,) if not_started else ())
        health = Health(usable, str(snapshot.get("status") or "unknown").lower(),
                        tuple(str(reason) for reason in snapshot.get("reasons") or ()), HEALTH_TTL)
        return items, Coverage(declared, pending, True, gaps), health

    # ------------------------------------------------------------------ PREMATCH
    def _prematch(self, snapshot: Mapping[str, Any], catalog: Mapping[str, Any],
                  now: float) -> tuple[list[Item], Coverage, Health]:
        items = []
        for match in snapshot.get("matches") or ():
            def market_times(raw: Mapping[str, Any]) -> tuple[float | None, float | None]:
                source = raw.get("source") or {}
                captured = source.get("captured_at")
                at = float(captured) if isinstance(captured, (int, float)) and not isinstance(captured, bool) else None
                return at, PREMATCH_MAX_AGE_SEC

            at = _max_time([(raw.get("source") or {}).get("captured_at")
                            for raw in match.get("markets") or ()]) or now
            fixture = mapping.fixture(match, live=False, confirmed_at=at,
                                      max_age=PREMATCH_MAX_AGE_SEC, complete=_complete(match),
                                      transport="rest",
                                      declared_markets=_count(match.get("declared_markets")) or None,
                                      market_times=market_times)
            items.append(Item.of(fixture))
        nodes = catalog.get("nodes") or ()
        declared = {"sports": sum(1 for node in nodes if node.get("type") == "SUPERSPORT"),
                    "competitions": sum(1 for node in nodes if node.get("type") == "COMPETITION")}
        gaps = (_PREMATCH_REASON, _PREMATCH_TOP, _PREMATCH_PAGING)
        reasons = [str(reason) for reason in snapshot.get("reasons") or ()] + [_PREMATCH_REASON]
        return (items, Coverage(declared, {}, None, gaps),
                Health(False, str(snapshot.get("status") or "snapshot_only").lower(), tuple(reasons), HEALTH_TTL))


def _complete(match: Mapping[str, Any]) -> bool:
    """Úplný zoznam trhov dáva len detail (`eventTable`); TOP a ponuka sú prehľad, nie všetky trhy."""
    markets = list(match.get("markets") or ())
    return bool(markets) and all((raw.get("source") or {}).get("endpoint") == "detail" for raw in markets)


class HubExport:
    """Store zberného procesu + lenivý prenos receivera do kontraktu pre `GET /odds/v1/*`."""

    def __init__(self, hub, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.source = HubSource(hub, clock)
        self.store = OddsStore(clock=clock)
        self._lock = threading.Lock()
        self._at = -math.inf

    def pump(self, *, force: bool = False) -> None:
        """Prenesie zmeny receivera do store najviac raz za sekundu; pri strate kontinuity vyžiada snapshot."""
        with self._lock:
            now = self.clock()
            if not force and 0.0 <= now - self._at < PUMP_EVERY_SEC:
                return
            self._at = now
            lost = [batch.source for batch in self.source.collect() if self.store.apply(batch).resync]
            if lost:
                for name in lost:
                    self.source.resync(name)
                for batch in self.source.collect():
                    self.store.apply(batch)

    def respond(self, path: str, query: Mapping[str, str]) -> tuple[int, object]:
        self.pump()
        return wire.respond(self.store, path, {str(key): str(value) for key, value in query.items()})
