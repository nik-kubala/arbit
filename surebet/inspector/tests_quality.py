"""Offline regressions for Scope, retained telemetry and transport continuity."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..ingestion.contract import DELTA, SNAPSHOT, Batch, Fixture, Health, Market, Selection, Semantics
from ..ingestion.store import OddsStore
from .history import History
from .quality import MinuteCounts, QualityHistory, request_yield, summarize
from .tracker import Tracker


def test_throughput():
    now = [1000.]
    clock = lambda: now[0]
    store = OddsStore(clock)
    with TemporaryDirectory() as tmp:
        history = History(str(Path(tmp) / "events.sqlite"), clock=clock, min_free_mb=0)
        tracker = Tracker(history, clock)
        health = Health(True, "ok", ttl=600)
        def send(t, seq, *, fixtures=(), confirmed=(), after=None, h=health):
            now[0] = t
            b = Batch("book", "feed", "e", seq, SNAPSHOT if after is None else DELTA,
                      t, h, after, fixtures, confirmed=confirmed)
            validated = {}
            result = store.apply(b, validated=validated)
            tracker.ingest(b, result.status, validated)

        s = Selection("x", "X", 2)
        a = Market("a", "A", (s,), confirmed_at=1000)
        b = Market("b", "B", (s,))
        f = Fixture("f", "Fixture", "1", 1000, 60, markets=(a, b))
        send(1000, 1, fixtures=(f,))
        send(1021, 2, confirmed=(("f", 1021),), after=1)  # only B inherits the confirmation
        send(1021, 2, confirmed=(("f", 1021),), after=1)  # duplicate
        fa = replace(f, confirmed_at=1021, markets=(replace(a, selections=(replace(s, price=3),),
                                                           confirmed_at=1022), b))
        send(1022, 3, fixtures=(fa,), after=2)
        send(1023, 4, fixtures=(replace(fa, score="1:0"),), after=3)
        send(1024, 5, fixtures=(replace(fa, markets=(fa.markets[0],), complete=False),), after=4)
        send(1025, 6, fixtures=(fa,), after=5)  # same B returns after a partial response
        window, _ = tracker.quality_view("book", "feed", False, 1080)
        assert window["1"]["price"] == window["1"]["unchanged"] == 1
        assert window["1"]["confirmed_selections"] == 2
        assert window["1"]["refreshed"] == window["1"]["event_new"] == 0
        assert window["1"]["market_removed"] == window["1"]["selection_removed"] == 0
        assert window["1"]["market_new"] == window["1"]["selection_new"] == 0
        send(1081, 7, fixtures=(f,))  # different price on resync must not enter the next window
        assert tracker.quality_view("book", "feed", False, 1140)[0]["1"] is None
        assert tracker.quality_view("book", "feed", False, 1200)[0]["1"]["price"] == 0
        send(1201, 8, after=7, h=Health(False, "blocked"))
        send(1261, 9, fixtures=(fa,), after=8)
        assert tracker.quality_view("book", "feed", False, 1320)[0]["1"] is None
        assert tracker.quality_view("book", "feed", False, 1380)[0]["1"]["price"] == 0
        assert tracker.quality_view("book", "feed", False, 1862) == (None, None)
        history.close()


def test_catalogue_price_after_detail_expiry():
    now = [1000.]
    clock = lambda: now[0]
    producer, consumer = OddsStore(clock), OddsStore(clock, identity_index=True)
    with TemporaryDirectory() as tmp:
        history = History(str(Path(tmp) / "events.sqlite"), clock=clock, min_free_mb=0)
        tracker = Tracker(history, clock)
        health = Health(True, "ok", ttl=600.)
        selection = Selection("x", "X", 2.)
        market = Market("a", "A", (selection,), confirmed_at=1000.)
        fixture = Fixture("f", "Fixture", "1", 1000., 60., markets=(market,))
        cursor = None, None
        for at, price, seq in ((1000., 2., 1), (1059., 2., 2), (1062., 3., 3)):
            now[0] = at
            refreshed = replace(market, selections=(replace(selection, price=price),), confirmed_at=at)
            batch = Batch("book", "feed", "e", seq, SNAPSHOT if seq == 1 else DELTA, at, health,
                          after=seq - 1 if seq > 1 else None, fixtures=(replace(fixture, markets=(refreshed,)),))
            producer.apply(batch)
            update = producer.changes("book", "feed", *cursor)
            cursor = update.epoch, update.seq
            validated = {}
            applied = consumer.apply(update, validated=validated)
            tracker.ingest(update, applied.status, validated)
        counts = tracker.quality_view("book", "feed", False, 1080.)[0]["1"]
        assert counts["price"] == 1
        assert counts["event_new"] == counts["market_removed"] == counts["selection_removed"] == 0
        history.close()


def test_confirmation_then_redefinition():
    import json

    now = [1000.]
    clock = lambda: now[0]
    store = OddsStore(clock)
    with TemporaryDirectory() as tmp:
        history = History(str(Path(tmp) / "events.sqlite"), clock=clock, min_free_mb=0)
        tracker = Tracker(history, clock)
        market = Market("a", "A", (Selection("x", "X", 2.), Selection("y", "Y", None)), confirmed_at=1000.)
        for seq, m in enumerate((market, replace(market, confirmed_at=1021.),
                                 replace(market, name="B", confirmed_at=1022.)), 1):
            now[0] = m.confirmed_at
            fx = Fixture("f", "Fixture", "1", 1000., 60., markets=(m,))
            batch = Batch("book", "feed", "e", seq, SNAPSHOT if seq == 1 else DELTA, now[0],
                          Health(True, "ok", ttl=600.), after=None if seq == 1 else seq - 1, fixtures=(fx,))
            validated = {}
            applied = store.apply(batch, validated=validated)
            tracker.ingest(batch, applied.status, validated)
        counts = tracker.quality_view("book", "feed", False, 1080.)[0]["1"]
        assert counts["unchanged"] == 1 and counts["confirmed_selections"] == 2
        assert [json.loads(row)["k"] for row in tracker.since(0)[0]] == ["src_snapshot", "market_redefined"]
        history.close()


def run():
    f = Fixture("f", "Fixture", "1", 995, 20, markets=(
        Market("a", "A", (Selection("1", "A", 2), Selection("2", "B", 3))),
        Market("b", "B", (Selection("3", "C", 4),), confirmed_at=900, max_age=50),
        Market("c", "C", (Selection("4", "D", 5),), confirmed_at=1100),
        Market("d", "D", (Selection("5", "E", None),), confirmed_at=999),
    ))
    summary = summarize([f, replace(f, id="incomplete", complete=False, markets=())], 1000)
    ages = summary[False]["freshness"]
    assert (ages["selection"]["fresh"], ages["selection"]["expired"], ages["selection"]["unknown"]) == (2, 1, 1)
    assert ages["selection"]["expired_pct"] == 100 / 3
    assert ages["market"]["p95"] == ages["market"]["max"] == 100
    assert ages["fixture"]["fresh"] == 0     # no upgrade from the fresh market
    assert summary[False]["coverage"]["complete"] == 1
    # Hlavička čerstvá, ale o kurze bez vlastného času nič nepotvrdila.
    header = replace(f, extra={"header_only_confirm": True})
    market_age = summarize([header], 1000)[False]["freshness"]["market"]
    assert (market_age["fresh"], market_age["expired"], market_age["unknown"]) == (0, 1, 2)
    classified = replace(f, markets=tuple(replace(m, semantics=Semantics("winner", 2)) for m in f.markets))
    for event, expected in ((f, 0), (classified, 1)):
        assert summarize([event], 1000)[False]["freshness"]["market"]["expired_classified"] == expected
    sample = replace(f, markets=tuple(replace(f.markets[0], id=str(i), confirmed_at=999-i*2)
                                      for i in range(20)))
    percentiles = summarize([sample], 1000)[False]["freshness"]["market"]
    assert [percentiles[k] for k in ("p50", "p90", "p95", "p99")] == [19, 35, 37, 39]
    test_throughput()
    test_catalogue_price_after_detail_expiry()
    test_confirmation_then_redefinition()
    efficiency = {}
    request_yield((60, 100, 0, {"price": 2}), (120, 115, 0, {"price": 5}), efficiency)
    assert efficiency["changes_per_request"] == .2
    assert "changes_per_request" not in _after_reset()
    window = MinuteCounts()
    window.reset(61)
    window.add(121, "price", 6)
    window.add(179, "unchanged", 30)
    assert window.view(179)["1"] is None
    assert window.view(180)["1"]["price"] == 6
    assert window.view(180)["1"]["unchanged"] == 30
    assert window.view(180)["5"] is None
    window.reset(181)
    assert window.view(240)["1"] is None
    assert window.view(300)["1"]["price"] == 0
    with TemporaryDirectory() as tmp:
        from .bandwidth import TrafficHistory
        TrafficHistory(tmp)  # creates shared collection-quality.sqlite before first QualityHistory.add()
        empty = QualityHistory(tmp).read(120 * 60, 60)
        assert empty["started_at"] is None and empty["points"] == [] and empty["samples"] == 0
        timeline = QualityHistory(tmp)
        for minute in (120, 121, 124, 1559, 1560, 1561):
            timeline.add(minute * 60, {"rows": [{"p95": 0}], "resources": {}})
        result = QualityHistory(tmp).read(1561 * 60, 1440)
        assert result["started_at"] == 120 * 60
        assert result["points"][0]["at"] == 124 * 60
        assert result["points"][-1]["at"] == 1561 * 60
        assert QualityHistory(tmp).read(1561 * 60, 15)["points"][0]["at"] == 1559 * 60
    print("Inspector quality: freshness, distinct time semantics, rolling gaps and retention OK")


def _after_reset():
    efficiency = {}
    request_yield((60, 100, 0, {"price": 2}), (120, 115, 119, {"price": 5}), efficiency)
    return efficiency


if __name__ == "__main__":
    run()
