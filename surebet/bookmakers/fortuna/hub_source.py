"""Browser zber Fortuny (rozšírenie -> Receiver -> FeedHub) ako dávky spoločného kontraktu.

Hub zostáva diagnostický (raw capture, revízie, chyby); tento modul je jediné miesto, kde sa jeho
stav prekladá na `surebet-odds/1`. Exportujú sa VŠETKY trhy potvrdeného detailu, nie pomenovaný
výber: čo scanner nepozná, vykáže most ako `unclassified` a nič nezmizne ticho.

Čerstvosť sa nevyraďuje tu – ide v `Fixture.confirmed_at`/`max_age` (PREMATCH: `detail_at` a dvojnásobok
cieľového intervalu, LIVE: čas posledného rámu a horizont ticha hubu), takže neaktuálne dáta odmietne
most na strane scannera s dôvodom. Tu sa vynecháva iba to, čo kontrakt nevie uniesť: zápas bez
potvrdeného detailu (pending v `Coverage`), zmazaný zápas a LIVE zápas bez použiteľného LiveSync
pohľadu – ich dôvod je v `Health`/`Coverage`, nie v tichom výpadku.

`HubExport` drží `OddsStore` zberného procesu a obsluhuje `GET /odds/v1/sources` a
`GET /odds/v1/changes` cez `wire.respond`; scanner ich číta cez `INGEST_REMOTE=fortuna=<url>`
(`wire.RemoteAdapter`). Hub sa číta najviac raz za sekundu a iba keď sa niekto pýta.
"""
from __future__ import annotations

import math
import threading
import time
from functools import partial
from typing import Callable, Iterable, Mapping

from ...fortuna.live import LiveView
from ...fortuna.prematch import _tier
from ...fortuna_feed.hub import PREMATCH_TIERS, FeedHub
from ...ingestion import wire
from ...ingestion.adapter import BatchBuilder, Item, Same
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ...ingestion.store import OddsStore
from . import INFO
from . import mapping

LIVE, PREMATCH = "browser-live", "browser-prematch"
PUMP_EVERY_SEC = 1.0


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class HubSource:
    """Aktuálny stav hubu ako dávky kontraktu. Nie je thread-safe; `HubExport` ho serializuje."""

    def __init__(self, hub: FeedHub, clock: Callable[[], float] = time.time,
                 gate: Callable[[], Iterable[str]] | None = None):
        self.hub, self.clock = hub, clock
        self.gate = gate or (lambda: ())
        self._builders = {name: BatchBuilder(INFO.bookmaker, name, clock) for name in (LIVE, PREMATCH)}

    def collect(self) -> list[Batch]:
        """Jedna snímka hubu -> dve dávky (LIVE, PREMATCH). Nikdy nečaká na sieť."""
        # Brána sa pýta dashboardu (jeho zámok) ešte pred zámkom hubu, aby poradie zámkov ostalo rovnaké.
        gate = tuple(self.gate() or ())
        with self.hub._lock:
            now = self.clock()
            health = self._health(self.hub.status(), gate)
            live, live_coverage = self._live(now)
            prematch, prematch_coverage = self._prematch(now)
        return [self._builders[LIVE].build(live, health, live_coverage),
                self._builders[PREMATCH].build(prematch, health, prematch_coverage)]

    def resync(self, source: str) -> None:
        """Store stratil kontinuitu zdroja – ďalšia dávka musí byť snapshot."""
        self._builders[source].reset()

    def _health(self, status: dict, gate: tuple[str, ...]) -> Health:
        reasons = list(status["reasons"])
        if status["invalidated"]:
            reasons.append(f"invalidated: {status['invalidated']}")
        if status["closed"]:
            reasons.append("hub je zatvorený")
        reasons += [f"stratená kontinuita {record['reason']} ({key})"
                    for key, record in self.hub._sources.items()
                    if record["invalidated"] and not record["ended"]]
        reasons += gate
        ttl = max(1.0, float(self.hub.stale_after))
        return Health(not reasons and bool(status["usable"]), str(status["status"]).lower(),
                      tuple(reasons), ttl)

    def _live(self, now: float) -> tuple[list[Item], Coverage]:
        best: dict[str, LiveView] = {}
        for sock in self.hub._sockets.values():
            if sock["state"] != "connected":
                continue
            for view in sock["sync"].views(now):
                current = best.get(view.fixture.id)
                if current is None or view.confirmed_at > current.confirmed_at:
                    best[view.fixture.id] = view
        items = [Item(view.fixture.id,
                      Same((view.fixture, *view.markets), (view.league, view.score, view.clock)),
                      view.confirmed_at, partial(self._live_fixture, view))
                 for view in best.values()]
        known = [fixture["model"] for fixture in self.hub._fixtures.values()
                 if not fixture["deleted"] and fixture["model"] is not None and fixture["model"].kind == "LIVE"]
        declared = _declared(known)
        pending = {"fixtures": max(0, declared["fixtures"] - len(items))}
        gaps = ("LIVE trhy platia až po potvrdenej snímke vlastného socketu",) if pending["fixtures"] else ()
        return items, Coverage(declared, pending, None, gaps)

    def _live_fixture(self, view) -> Fixture:
        return mapping.fixture(view.fixture, view.league, view.markets, live=True,
                               confirmed_at=view.confirmed_at, max_age=self.hub.stale_after,
                               score=view.score, clock=view.clock)

    def _prematch(self, now: float) -> tuple[list[Item], Coverage]:
        items: list[Item] = []
        known = []
        pending = 0
        for fid, fixture in self.hub._fixtures.items():
            model = fixture["model"]
            if fixture["deleted"] or model is None or model.kind == "LIVE":
                continue
            known.append(model)
            detail, at = fixture["detail"], fixture["detail_at"]
            if detail is None or at is None:
                pending += 1
                continue
            league = self.hub._league(fixture)
            tier = 2 * _tier(PREMATCH_TIERS, model, now)      # tier sa mení s časom do štartu -> nová dávka
            items.append(Item(fid, Same((model, detail), (league, tier)), at,
                              partial(self._prematch_fixture, model, league, detail["parsed"], at, tier)))
        gaps: list[str] = []
        if pending:
            gaps.append(f"{pending} zápasov bez potvrdeného detailu")
        queue = _count(self.hub._scheduler.get("inventory_size")) + _count(self.hub._scheduler.get("queue_size"))
        if queue:
            gaps.append(f"navigácia ešte neskončila: {queue} cieľov vo fronte")
        return items, Coverage(_declared(known), {"fixtures": pending} if pending else {}, None, tuple(gaps))

    def _prematch_fixture(self, model, league, markets, at: float, max_age: float) -> Fixture:
        # Staré dáta sa neposielajú ako neprítomné: nesú `max_age`, takže most ich vykáže ako `stale`.
        return mapping.fixture(model, league, markets, live=False, confirmed_at=at, max_age=max_age)


def _declared(models: list) -> dict[str, int]:
    """Menovateľ kanála = známe zápasy jeho druhu a ich športy/turnaje (katalóg hubu obsahuje aj druhý kanál).
    `totalMarketCount` je iba príznak 0/1, preto sa počet trhov nedeklaruje."""
    return {"sports": len({m.sport_id or m.sport_seo or "unknown" for m in models}),
            "competitions": len({m.tournament_id or m.tournament_seo or "" for m in models}),
            "fixtures": len(models)}


class HubExport:
    """Store zberného procesu + lenivý prenos hubu do kontraktu pre `GET /odds/v1/*`."""

    def __init__(self, hub: FeedHub, clock: Callable[[], float] = time.time,
                 gate: Callable[[], Iterable[str]] | None = None):
        self.clock = clock
        self.source = HubSource(hub, clock, gate)
        self.store = OddsStore(clock=clock)
        self._lock = threading.Lock()
        self._at = -math.inf

    def pump(self, *, force: bool = False) -> None:
        """Prenesie zmeny hubu do store najviac raz za sekundu; pri strate kontinuity vyžiada snapshot."""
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
