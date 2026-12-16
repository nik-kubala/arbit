"""Offline regresie exportu browser zberu do kontraktu a jeho čítania cez `GET /odds/v1/*`.

Celý reťazec beží v procese a bez siete: FeedHub -> HubSource -> HubExport.respond ->
wire.RemoteAdapter -> OddsStore -> bridge.export. Testy používajú iba lokálne fixtures a vymyslené
správy protokolu 2; žiadna požiadavka na Fortunu ani prehliadač.

Pokrývajú zmluvu: všetky trhy potvrdeného detailu prejdú až do store, nepotvrdené vykáže Report,
snapshot + klientsky kurzor delta, strata hubu (diera/bez rozšírenia/ticho) = nepoužiteľný zdroj,
stiahnutý zápas = removed, reštart zberu = nová epocha bez duplicít, PREMATCH po 2×tier = `stale`
a každá dávka musí spĺňať `contract.batch_problems`.
"""
from __future__ import annotations

from urllib.parse import urlsplit

import requests

from ...fortuna_feed.hub import FeedHub
from ...ingestion import bridge
from ...ingestion.contract import DELTA, SNAPSHOT, Batch, batch_problems
from ...ingestion.store import OddsStore
from ...ingestion.wire import RemoteAdapter
from . import INFO
from .hub_source import LIVE, PREMATCH, HubExport, HubSource

URL = "http://127.0.0.1:8768"


class _Reply:
    """Minimálna odpoveď `requests` (raise_for_status + json)."""

    def __init__(self, status: int, data):
        self.status_code, self._data = status, data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}: {self._data}")

    def json(self):
        return self._data


class Wire:
    """Reťazec scannera bez siete: hub -> HubExport.respond -> RemoteAdapter -> OddsStore -> bridge.

    `get()` je `requests`-like objekt pre `RemoteAdapter`, takže sa testuje presne tá časť kódu,
    ktorá pobeží v scanneri s `INGEST_REMOTE=fortuna=<url>`.
    """

    def __init__(self, hub: FeedHub, clock, gate=None):
        self.clock = clock
        self.export = HubExport(hub, clock=clock, gate=gate)
        self.store = OddsStore(clock=clock)
        self.adapter = RemoteAdapter(INFO, URL, clock=clock, http=self)

    def get(self, url: str, params=None, headers=None, timeout=None):
        query = {key: str(value) for key, value in (params or {}).items() if value not in (None, "")}
        return _Reply(*self.export.respond(urlsplit(url).path, query))

    def exchange(self, *, force: bool = True) -> list[Batch]:
        """Pump hubu + jedna výmena po drôte; vráti dávky, ktoré dostal adaptér scannera."""
        self.export.pump(force=force)
        batches = self.adapter.collect()
        for batch in batches:
            applied = self.store.apply(batch)
            assert not applied.resync, (batch.source, applied.status, applied.detail)
        return batches

    def export_events(self, live: bool, now: float | None = None) -> tuple[list, bridge.Report]:
        self.exchange()
        return bridge.export(self.store, INFO.bookmaker, live, self.clock() if now is None else now)


def _feed():
    """Testovacie pomôcky feedu (lazy import: tests_hub nesmie importovať feed tests pri načítaní)."""
    from ...fortuna_feed import tests as feed_tests
    return feed_tests


def _golden_hub(clock) -> FeedHub:
    """Hub s potvrdeným detailom golden fixture (1706 trhov / 2796 výsledkov) ako PREMATCH."""
    feed = _feed()
    fid = feed.GOLDEN_FID
    hub = FeedHub(clock=clock)
    fixture = {"id": fid, "sportId": "ufo:sprt:00", "kind": "PREMATCH", "status": "ACTIVE",
               "name": "Třinec - Liberec", "startDatetime": 1794481200000, "hasMarkets": True,
               "totalMarketCount": feed.GOLDEN_MARKETS, "sportSeoName": "futbal",
               "categorySeoName": "futbal", "tournamentSeoName": "extraliga", "seoName": "trinec-liberec",
               "participants": [{"id": "t1", "name": "Třinec", "type": "HOME"},
                                {"id": "t2", "name": "Liberec", "type": "AWAY"}]}
    flow = feed.Flow(at=clock()).add("attached", path="/stavkovanie/futbal/extraliga/trinec-liberec")
    flow.add("rest", at=clock(), url_path="/offer/structure/api/v1_0/tournament/ufo:tour:1xn-014/matches",
             status=200, request_started_at=clock(), request_finished_at=clock(),
             body={"tournament": {"id": "ufo:tour:1xn-014", "name": "Extraliga", "fixturesCount": 1},
                   "fixtures": [fixture]})
    flow.detail(fid, feed._golden_detail(), clock(), clock())
    flow.connect(at=clock()).heartbeat(at=clock())      # živé spojenie = zdroj je CONNECTED
    flow.ingest(hub)
    return hub


def _live_fixture(hub: FeedHub, clock, fid: str = "ufo:mtch:aa", tab: int = 8):
    """Pridá potvrdený LIVE zápas z vlastnej karty (bez dotyku Fortuny); vráti tok pre pokračovanie."""
    feed = _feed()
    flow = feed.Flow(feed._source(tab=tab), at=clock())
    flow.matches(fid, at=clock()).connect(at=clock()).subscribe(fid, at=clock())
    flow.detail(fid, [feed._market("mid-1", fid)], clock(), clock())
    flow.ingest(hub)
    return flow


def test_golden_detail_reaches_remote_store_in_full() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    batches = wire.exchange()
    assert [batch_problems(batch) for batch in batches] == [[], []]
    assert {batch.source for batch in batches} == {LIVE, PREMATCH}
    prematch = next(view for view in wire.store.sources(INFO.bookmaker) if view.source == PREMATCH)
    [fixture] = prematch.fixtures
    assert fixture.id == feed.GOLDEN_FID and fixture.live is False
    assert len(fixture.markets) == feed.GOLDEN_MARKETS
    assert sum(len(market.selections) for market in fixture.markets) == feed.GOLDEN_OUTCOMES
    events, report = wire.export_events(live=False, now=clock())
    assert len(events) == 1, report.as_dict()
    assert report.markets == feed.GOLDEN_MARKETS
    # 78 trhov má doložený význam (1X2, polčasy 1./2., dvojtip a bez remízy aj polčasové, BTTS, počty gólov,
    # polčasové handicapy a tímové góly, európske handicapy vrátane polčasov, multigóly/presné góly,
    # víťazný náskok, kombinované trhy: výsledok×góly, polčas/zápas, výsledok×BTTS a polčasové kombinácie,
    # plus R19 pár/nepár a futbalové rohy); všetky exportuje (intervalové trhy s jedným kľúčom sa zlúčia
    # do jedného kľúča). Tímové trhy sa NEzaradia: syntetický zápas má iné mená tímov než telo detailu
    # (Turecko – Belgicko).
    classified = sum(1 for market in fixture.markets if market.semantics is not None)
    assert classified == 78 and "engine_unsupported" not in report.market_rejections, dict(report.market_rejections)
    assert report.markets_exported == 78 and report.quotes == 244
    assert set(events[0].markets) >= {"h2h", "1h_h2h", "dc", "dnb", "btts", "totals_2.5", "1h_totals_0.5",
                                      "totals_2.0", "2h_totals_1.5", "1h_btts", "eh_-1.0", "1h_ah_+0.5",
                                      "1h_eh_-1.0", "2h_eh_+1.0", "range", "1h_range", "2h_range", "margin",
                                      "1h_dc", "2h_dnb", "x:h2h&btts", "x:1h_h2h&h2h",
                                      "x:1h_h2h&h2h&1h_totals_0.5"}
    assert sum(report.unclassified.values()) == feed.GOLDEN_MARKETS - classified
    assert not any(key.startswith(("home_", "away_")) for key in events[0].markets)
    assert report.markets_exported + sum(report.market_rejections.values()) == report.markets


def test_snapshot_then_cursor_delta_over_the_wire() -> None:
    clock = _feed().Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    first = wire.exchange()
    assert all(batch.kind == SNAPSHOT for batch in first)
    seqs = {batch.source: batch.seq for batch in first}
    second = wire.exchange()
    assert all(batch.kind == DELTA and batch.after == batch.seq and not batch.fixtures
               and not batch.removed and not batch.confirmed for batch in second), second
    assert all(batch_problems(batch) == [] for batch in second)
    # nový LIVE zápas = delta nesie celý zápas a nadväzuje na seq predošlej dávky
    clock.set(1010.0)
    live_flow = _live_fixture(hub, clock)
    batches = wire.exchange()
    live = next(batch for batch in batches if batch.source == LIVE)
    assert live.kind == DELTA and live.after == seqs[LIVE] and [fx.id for fx in live.fixtures] == ["ufo:mtch:aa"]
    seqs[LIVE] = live.seq
    # zmena kurzu na WS = ďalšia delta s tým istým zápasom, store vidí novú cenu
    clock.set(1012.0)
    feed = _feed()
    update = feed.Flow(feed._source(tab=8), at=clock(), after=live_flow.seq)
    update.ws_market("ufo:mtch:aa", {"operation": "UPDATE", "id": "mid-1",
                                     "data": feed._market("mid-1", odds=(3.00, 1.40))}, at=clock()).ingest(hub)
    batches = wire.exchange()
    live = next(batch for batch in batches if batch.source == LIVE)
    assert live.kind == DELTA and live.after == seqs[LIVE] and [fx.id for fx in live.fixtures] == ["ufo:mtch:aa"]
    assert all(batch_problems(batch) == [] for batch in batches)
    events, _ = wire.export_events(live=True, now=clock())
    assert {role: quote.price for role, quotes in events[0].markets["h2h"].items() for quote in quotes} == {
        "home": 3.00, "away": 1.40}
    # heartbeat predĺži platnosť LIVE kurzov potvrdením, nie opätovným poslaním tisícov trhov
    clock.set(1013.0)
    feed.Flow(feed._source(tab=8), at=clock(), after=update.seq).heartbeat(at=clock()).ingest(hub)
    seqs[LIVE] = live.seq
    batches = wire.exchange()
    live = next(batch for batch in batches if batch.source == LIVE)
    assert live.kind == DELTA and live.after == seqs[LIVE]
    assert not live.fixtures and live.confirmed == (("ufo:mtch:aa", 1013.0),)
    events, _ = wire.export_events(live=True, now=clock())
    quote = events[0].markets["h2h"]["home"][0]
    assert quote.expires == 1013.0 + 25.0 and quote.price == 3.00


def test_hub_loss_makes_remote_source_unusable() -> None:
    feed = _feed()
    # (a) diera v seq zdroja
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    _live_fixture(hub, clock)
    wire = Wire(hub, clock)
    wire.exchange()
    clock.set(1005.0)
    feed.Flow(feed._source(tab=8), at=clock(), after=100).heartbeat(at=clock()).ingest(hub)
    assert hub.last_batch["status"] == "gap"
    batches = wire.exchange()
    assert all(not batch.health.usable for batch in batches), [batch.health for batch in batches]
    assert any(reason.startswith("stratená kontinuita") for batch in batches for reason in batch.health.reasons)
    events, report = wire.export_events(live=True, now=clock())
    assert events == [] and report.fixture_rejections["source_unusable"] >= 1
    # (b) ticho dlhšie než stale_after
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    wire.exchange()
    clock.set(1000.0 + 40)
    batches = wire.exchange()
    assert all(not batch.health.usable for batch in batches)
    assert any(any("tichšie" in reason for reason in batch.health.reasons) for batch in batches)
    events, report = wire.export_events(live=False, now=clock())
    assert events == [] and report.fixture_rejections["source_unusable"] >= 1
    # (c) žiadne rozšírenie: prázdny zdroj, ale stav je jasný a nič sa neexportuje
    clock = feed.Clock(1000.0)
    hub = FeedHub(clock=clock)
    wire = Wire(hub, clock)
    wire.exchange()
    events, report = wire.export_events(live=True, now=clock())
    assert events == [] and len(report.sources) == 2
    assert all(not source["usable"] for source in report.sources)
    assert all(any("neprihlásilo" in reason for reason in source["reasons"]) for source in report.sources)


def test_fixture_leaving_offer_is_removed_on_scanner_side() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    wire.exchange()
    assert next(view for view in wire.store.sources(INFO.bookmaker) if view.source == PREMATCH).fixtures
    hub._fixtures[feed.GOLDEN_FID]["deleted"] = True        # rozšírenie zápas stiahlo z ponuky
    clock.set(1001.0)
    batches = wire.exchange()
    prematch = next(batch for batch in batches if batch.source == PREMATCH)
    assert prematch.kind == DELTA and prematch.removed == (feed.GOLDEN_FID,)
    assert next(view for view in wire.store.sources(INFO.bookmaker) if view.source == PREMATCH).fixtures == ()
    assert wire.export_events(live=False, now=clock())[0] == []


def test_collector_restart_resnapshots_without_duplicates() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    wire.exchange()
    old_epoch = wire.store.id
    wire.export = HubExport(hub, clock=clock)               # reštart zberu = nový store (nová epocha)
    assert wire.export.store.id != old_epoch
    batches = wire.exchange()
    assert all(batch.kind == SNAPSHOT for batch in batches), batches
    assert all(batch.epoch == wire.export.store.id for batch in batches)
    [prematch] = [view for view in wire.store.sources(INFO.bookmaker) if view.source == PREMATCH]
    assert [fixture.id for fixture in prematch.fixtures] == [feed.GOLDEN_FID]
    assert len(prematch.fixtures[0].markets) == feed.GOLDEN_MARKETS
    events, _ = wire.export_events(live=False, now=clock())
    assert [event.id for event in events] == ["FortunaSK:" + feed.GOLDEN_FID]


def test_prematch_stale_beyond_double_tier_is_reported() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    wire.exchange()
    fixture = next(view for view in wire.store.sources(INFO.bookmaker)
                   if view.source == PREMATCH).fixtures[0]
    assert fixture.max_age == 3600                     # 49 rokov do štartu -> posledný tier 1800 s
    clock.set(1000.0 + fixture.max_age + 1)
    feed.Flow(feed._source(tab=9), at=clock()).connect(at=clock()).heartbeat(at=clock()).ingest(hub)
    events, report = wire.export_events(live=False, now=clock())
    assert events == [] and report.market_rejections["stale"] == 78     # všetky porovnateľné trhy (pozri vyššie)
    assert sum(report.unclassified.values()) == feed.GOLDEN_MARKETS - 78
    # zápas ostáva v zdroji, len jeho trhy nesú dôvod – nie tiché zmiznutie
    assert next(view for view in wire.store.sources(INFO.bookmaker) if view.source == PREMATCH).fixtures
    assert hub.status()["fixtures_total"] == 1


def test_started_prematch_is_rejected_with_reason() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    wire = Wire(hub, clock)
    wire.exchange()
    clock.set(1794481300.0)                            # po začiatku zápasu
    feed.Flow(feed._source(tab=9), at=clock()).connect(at=clock()).heartbeat(at=clock()).ingest(hub)
    events, report = wire.export_events(live=False, now=clock())
    assert events == [] and report.fixture_rejections["started"] == 1
    assert report.fixture_rejections["source_unusable"] == 0


def test_coverage_reports_pending_detail_and_navigation_queue() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = FeedHub(clock=clock)
    flow = feed.Flow(at=clock())
    flow.add("scheduler", stats={"inventory_size": 3, "queue_size": 2})
    flow.matches("ufo:mtch:p1", kind="PREMATCH", startDatetime=8200000).ingest(hub)
    batches = HubSource(hub, clock).collect()
    prematch = next(batch for batch in batches if batch.source == PREMATCH)
    assert prematch.fixtures == () and prematch.coverage.pending == {"fixtures": 1}
    # totalMarketCount je príznak 0/1, nie počet trhov: deklarované sú len športy, súťaže a zápasy
    assert prematch.coverage.declared == {"sports": 1, "competitions": 1, "fixtures": 1}
    assert prematch.coverage.complete is None
    assert "1 zápasov bez potvrdeného detailu" in prematch.coverage.gaps
    assert "navigácia ešte neskončila: 5 cieľov vo fronte" in prematch.coverage.gaps
    assert batch_problems(prematch) == []


def test_closed_export_gate_makes_source_unusable() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    gate = lambda: ("diagnostic_only: Export pre scanner nie je výslovne zapnutý.",)
    wire = Wire(hub, clock, gate=gate)
    batches = wire.exchange()
    assert all(not batch.health.usable for batch in batches)
    assert all(any(reason.startswith("diagnostic_only:") for reason in batch.health.reasons) for batch in batches)
    events, report = wire.export_events(live=False, now=clock())
    assert events == [] and report.fixture_rejections["source_unusable"] >= 1


def test_pump_reads_hub_at_most_once_per_second() -> None:
    feed = _feed()
    clock = feed.Clock(1000.0)
    hub = _golden_hub(clock)
    export = HubExport(hub, clock=clock)
    export.pump(force=True)
    hub._fixtures[feed.GOLDEN_FID]["deleted"] = True        # zmena hubu v tej istej sekunde
    clock.set(1000.4)
    export.pump()
    assert next(view for view in export.store.sources(INFO.bookmaker) if view.source == PREMATCH).fixtures
    clock.set(1001.1)
    export.pump()
    assert next(view for view in export.store.sources(INFO.bookmaker) if view.source == PREMATCH).fixtures == ()


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"OK: fortuna hub export – {len(tests)} testov")


if __name__ == "__main__":
    run()
