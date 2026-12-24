"""Offline regressions for Scope, retained telemetry and transport continuity."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..ingestion.contract import DELTA, SNAPSHOT, Batch, Fixture, Health, Market, Selection, Semantics
from ..ingestion.store import OddsStore
from .history import History
from .quality import MinuteCounts, QualityHistory, native_inputs, request_yield, row_state, summarize
from .tracker import Tracker


def test_prematch_freshness_stops_at_kickoff_not_at_expiry():
    market = Market("m", "A", (Selection("x", "X", 2.),))
    future = Fixture("f", "Future", "1", 9590, 300, start=10600, markets=(market,))
    past = replace(future, id="p", start=10000, confirmed_at=8020)
    active = replace(future, id="a", confirmed_at=9990)
    summary = summarize([future, past, active, replace(past, id="live", live=True)], 10000)
    assert summary[False]["coverage"]["received"] == 3
    for level in ("fixture", "market", "selection"):
        ages = summary[False]["freshness"][level]
        assert (ages["p95"], ages["expired"], ages["fresh"]) == (410, 1, 1)
        assert summary[True]["freshness"][level]["p95"] == 1980
    assert summary[False]["freshness"]["started_prematch"] == 1
    assert summarize([past], 10000)[False]["freshness"]["selection"]["p95"] is None
    assert summarize([replace(past, start=10100)], 10000)[False]["freshness"]["selection"]["p95"] == 1980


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


def test_row_state_and_native_inputs():
    from types import SimpleNamespace
    from . import quality, rates

    raw = {"workload": {"pending": 503, "overdue": 503, "overlap": 3, "overlap_overdue": 3, "solo_due": 500}}
    work = rates.adaptive(raw, 1000, 999)["workload"]
    assert (work["overdue"], work["overlap_overdue"], work["solo_due"]) == (503, 3, 500)
    collector = {"site": "tipsport", "collector_state": {"adaptive_rate": raw}}
    split = quality.coverage_fields(SimpleNamespace(coverage=None), {}, None, None, collector, mixed=False)
    assert (split["overdue"], split["overdue_unit"]) == (3, "prekryvy")
    del raw["workload"]["overlap_overdue"]
    assert quality.coverage_fields(SimpleNamespace(coverage=None), {}, None, None, collector, mixed=False)["overdue"] == 503
    now = 1_000_000.0
    body = {
        "updated": now - 5.0,
        "bookmakers": {
            "fortuna": {
                "bookmaker": "FortunaSK",
                "adapter": {
                    "prematch": {
                        "http": {
                            "requests": 5000,
                            "bytes_body": 25_000_000,
                            "consecutive_failures": 0,
                            "terminal": False,
                            "paused_until": None,
                        },
                        "coverage": {"eligible": 1847, "with_detail": 1846, "discovery_complete": False},
                        "fixtures": {"overdue": 1},
                        "tournaments": {"listed": 400, "fetched_ok": 398, "failed": 1, "pending": 1,
                                        "count_mismatches": [
                                            {"tournament": "t1", "declared": 5, "received": 4, "classification": "incomplete"},
                                            {"tournament": "t2", "declared": 5, "received": 6, "classification": "flagged"},
                                        ]},
                        "sports": {"error": None, "tournaments": {"ok": 24, "failed": 0, "pending": 1}},
                    },
                },
            },
        },
    }
    ni = native_inputs(body, "fortuna", now - 5.0)["prematch"]
    assert ni["requests"] == 5000 and ni["overdue"] == 1
    assert (ni["discovery_done"], ni["tournaments_failed"], ni["tournaments_pending"]) == (398, 1, 1)
    assert ni["incomplete_mismatches"] == 1
    assert (ni["sports_ok"], ni["sports_failed"], ni["sports_pending"], ni["sports_error"]) == (24, 0, 1, False)
    assert (ni["consecutive_failures"], ni["http_terminal"], ni["http_paused_until"]) == (0, False, None)
    # prázdna dráha bez requests/coverage/fixtures/tournaments sa naďalej preskočí
    assert native_inputs({"bookmakers": {"fortuna": {"adapter": {"prematch": {"http": {"adaptive_rate": {}}}}}}},
                         "fortuna", now) == {}

    healthy_freshness = {
        "selection": {"fresh": 263_601, "expired": 0, "unknown": 0},
        "market": {"fresh": 115_043, "expired": 0, "unknown": 4},
    }
    healthy_cov = {"received": 1847, "discovered": 1852, "first_pending": 5, "overdue": 1}
    healthy_rate = {"stale": False, "observed_rps": 15.375, "error_rate": 0.0, "backoff_until": None}
    kw = dict(available=True, usable=True, v_reasons=(), collector_state=None,
              freshness=healthy_freshness, coverage=healthy_cov, rate=healthy_rate, native=ni, now=now)

    # 1. Zdravá FortunaSK s drobným posunom katalógu (0 expirovaných, 15.38 rps, 115k trhov,
    #    5 first_pending, 1 pending/failed turnaj, 1 incomplete mismatch) -> ok.
    assert row_state("degraded", **kw) == "ok"
    # 2. Skutočná expirácia výberov alebo trhov -> degraded ostáva.
    assert row_state("degraded", **{**kw, "freshness": {**healthy_freshness,
                                                        "selection": {"fresh": 263_600, "expired": 1, "unknown": 0}}}) == "degraded"
    assert row_state("degraded", **{**kw, "freshness": {**healthy_freshness,
                                                        "market": {"fresh": 115_042, "expired": 1, "unknown": 4}}}) == "degraded"
    # 3. Zastavený príjem / chýbajúce čerstvé dáta / veľa neznámych časov -> degraded ostáva.
    assert row_state("degraded", **{**kw, "freshness": {**healthy_freshness,
                                                        "selection": {"fresh": 0, "expired": 0, "unknown": 0}}}) == "degraded"
    assert row_state("degraded", **{**kw, "freshness": {**healthy_freshness,
                                                        "market": {"fresh": 100, "expired": 0, "unknown": 20}}}) == "degraded"
    assert row_state("degraded", **{**kw, "rate": {**healthy_rate, "observed_rps": 0.0}}) == "degraded"
    # 4. Chýbajúca alebo stale telemetria tempa, HTTP chyby alebo aktívny backoff -> degraded ostáva.
    assert row_state("degraded", **{**kw, "rate": None}) == "degraded"
    assert row_state("degraded", **{**kw, "rate": {**healthy_rate, "stale": True}}) == "degraded"
    assert row_state("degraded", **{**kw, "rate": {**healthy_rate, "error_rate": 0.05}}) == "degraded"
    assert row_state("degraded", **{**kw, "rate": {**healthy_rate, "backoff_until": now + 30.0}}) == "degraded"
    assert row_state("degraded", **{**kw, "rate": {**healthy_rate, "backoff_until": now - 1.0}}) == "ok"
    # 5. Skutočný backlog po lehote (>= 25 alebo >= 5 %) a prázdny/čiastočný katalóg -> degraded ostáva.
    assert row_state("degraded", **{**kw, "coverage": {"received": 1847, "overdue": 25}}) == "degraded"
    assert row_state("degraded", **{**kw, "coverage": {"received": 50, "overdue": 3}}) == "degraded"
    assert row_state("degraded", **{**kw, "coverage": {"received": 0, "discovered": 1847, "first_pending": 0, "overdue": 0}}) == "degraded"
    assert row_state("degraded", **{**kw, "coverage": {"received": 1847, "discovered": 0, "first_pending": 0, "overdue": 0}}) == "degraded"
    assert row_state("degraded", **{**kw, "coverage": {"received": 500, "discovered": 2000, "first_pending": 1500, "overdue": 0}}) == "degraded"
    # 6. Natívne HTTP/štruktúrne zlyhania, zaseknuté pending objavovanie a systémové mismatches -> degraded ostáva.
    assert row_state("degraded", **{**kw, "native": {**ni, "http_terminal": True}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "sports_error": True}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "http_paused_until": now + 10.0}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "consecutive_failures": 5}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "discovery_done": 300, "tournaments_failed": 100}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "discovery_done": 0, "tournaments_pending": 374, "tournaments_failed": 0}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "incomplete_mismatches": 120}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "sports_ok": 5, "sports_failed": 5}}) == "degraded"
    assert row_state("degraded", **{**kw, "native": {**ni, "sports_ok": 0, "sports_pending": 25, "sports_failed": 0}}) == "degraded"
    # 7. Nepoužiteľný / nedostupný prúd / dôvody zdravia -> degraded ostáva.
    assert row_state("degraded", **{**kw, "available": False}) == "degraded"
    assert row_state("degraded", **{**kw, "usable": False}) == "degraded"
    assert row_state("degraded", **{**kw, "v_reasons": ("silent",)}) == "degraded"
    # 8. Terminálny stav brány má vždy prednosť; ostatné stavy prejdú nezmenené.
    for term in ("denied", "rate_limited", "auth_required", "blocked", "stopped"):
        assert row_state("degraded", **{**kw, "collector_state": term}) == term
        assert row_state("ok", **{**kw, "collector_state": term}) == term
    for passthrough in ("ok", "connected", "paused", "stopped", "error", "stale"):
        assert row_state(passthrough, **kw) == passthrough


def test_hub_ops_quality_row_fortuna_degraded_reconciliation():
    import json
    import requests
    from ..ingestion import wire
    from .devsource import DevSource, _x12
    from .hub import Endpoint, Hub
    from .ops import OpsMonitor, parse_ops_files

    now = [1_000_000.0]
    clock = lambda: now[0]
    dev = DevSource(clock)
    base_url = "http://fortuna-test.local"

    class _FakeHTTP:
        def get(self, url, params=None, headers=None, timeout=None):
            code, body = wire.respond(dev.store, url[len(base_url):], {k: str(v) for k, v in (params or {}).items()})
            r = requests.Response()
            r.status_code, r._content, r.url = code, json.dumps(body).encode(), url
            return r

    def make_fxs(at: float, count: int = 25):
        return [
            Fixture(
                f"ufo:mtch:{i}", f"Domáci {i} – Hostia {i}", "soccer", at, 300.0,
                (replace(_x12(2.0, 3.3, 3.8), confirmed_at=at),),
                sport="soccer", competition="Liga", competition_id="liga",
                home=f"Domáci {i}", away=f"Hostia {i}", start=at + 7200.0,
            )
            for i in range(count)
        ]

    with TemporaryDirectory() as tmp:
        status_path = Path(tmp) / "fortuna_status.json"

        def write_status(*, overdue=1, failed_t=1, pending_t=0, err_rate=0.0,
                         eligible=1847, with_detail=1846, incomplete_mm=0):
            mm = [{"tournament": f"t{i}", "declared": 5, "received": 0, "classification": "incomplete"}
                  for i in range(incomplete_mm)]
            fetched_ok = max(0, 400 - failed_t - pending_t)
            status_path.write_text(json.dumps({
                "updated": clock() - 2.0,
                "bookmakers": {
                    "fortuna": {
                        "bookmaker": "FortunaSK",
                        "adapter": {
                            "prematch": {
                                "http": {
                                    "requests": 5000,
                                    "bytes_body": 25_000_000,
                                    "consecutive_failures": 0,
                                    "terminal": False,
                                    "paused_until": None,
                                    "adaptive_rate": {
                                        "initial_rps": 4.0, "current_rps": 20.0,
                                        "adaptive_ceiling_rps": 20.0, "hard_max_rps": 20.0,
                                        "observed_rps": 15.375, "utilization": 0.77,
                                        "success_rate": 1.0 - err_rate, "error_rate": err_rate,
                                        "sample_count": 200, "sample_sec": 60.0,
                                        "backoff_until": None,
                                    },
                                },
                                "coverage": {"eligible": eligible, "with_detail": with_detail, "discovery_complete": False},
                                "fixtures": {"overdue": overdue},
                                "tournaments": {"listed": 400, "fetched_ok": fetched_ok, "failed": failed_t,
                                                "pending": pending_t, "count_mismatches": mm},
                                "sports": {"error": None, "tournaments": {"ok": 25, "failed": 0, "pending": 0}},
                            },
                        },
                    },
                },
            }), encoding="utf-8")

        write_status(overdue=1)
        ops = OpsMonitor([], clock=clock, ops_files=parse_ops_files([f"fortuna={status_path}"]))
        ops.poll_once()
        ep = Endpoint(base_url, "fortuna")
        hub = Hub([ep], {}, history_dir=str(Path(tmp) / "hist"), clock=clock, http=_FakeHTTP(),
                  min_free_mb=0, ops=ops, ops_exports={"fortuna": base_url})
        try:
            # 1. Legacy producent pošle Health(True, "degraded", ()), ale dáta sú čerstvé (0 exp, 15.38 rps, 1/25 overdue) -> ok.
            t0 = clock()
            dev.publish("FortunaSK", "prematch", make_fxs(t0, 25), health=Health(True, "degraded", (), ttl=600.0))
            hub.poll(ep)
            row = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row["state"] == "ok" and row["stale"] is False and row["reason"] is None, row
            assert row["freshness"]["selection"]["expired"] == 0 and row["rate"]["observed_rps"] == 15.375, row

            # 2. Skutočný backlog po lehote (3/25 = 12 % >= 5 %) pri v.state="degraded" -> ostáva degraded!
            write_status(overdue=3)
            ops.poll_once()
            row_od = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_od["state"] == "degraded" and row_od["coverage"]["overdue"] == 3, row_od

            # 2b. Závažný čiastočný výpadok detailov (75 % first_pending = 1500/2000) -> ostáva degraded!
            write_status(overdue=0, eligible=2000, with_detail=500)
            ops.poll_once()
            row_part = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_part["state"] == "degraded" and row_part["coverage"]["first_pending"] == 1500, row_part

            # 2c. Prázdny katalóg (eligible=0 pri listed=400, aj kým staré kurzy neexpirovali),
            #     zaseknuté objavovanie štruktúry (pending=400, fetched_ok=0) a systémové count_mismatches -> ostáva degraded!
            write_status(overdue=0, failed_t=0, pending_t=0, eligible=0, with_detail=0, incomplete_mm=0)
            ops.poll_once()
            row_empty = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_empty["state"] == "degraded" and row_empty["coverage"]["discovered"] == 0, row_empty
            write_status(overdue=0, failed_t=0, pending_t=400)
            ops.poll_once()
            row_pend = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_pend["state"] == "degraded", row_pend
            write_status(overdue=0, failed_t=0, pending_t=0, incomplete_mm=120)
            ops.poll_once()
            row_mm = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_mm["state"] == "degraded", row_mm

            # 3. Skutočná expirácia kurzov (vek > 300 s) pri rovnakom v.state="degraded" -> ostáva degraded!
            now[0] = t0 + 350.0
            write_status(overdue=0)
            ops.poll_once()
            dev.publish("FortunaSK", "prematch", make_fxs(t0, 25), health=Health(True, "degraded", (), ttl=600.0))
            hub.poll(ep)
            row_exp = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_exp["state"] == "degraded" and row_exp["freshness"]["selection"]["expired"] > 0, row_exp

            # 4. Skutočné zablokovanie (usable=False) -> stale=True a dôvod z natívneho zdroja sa prenesie.
            now[0] = t0 + 360.0
            write_status(overdue=0)
            ops.poll_once()
            dev.publish("FortunaSK", "prematch", make_fxs(now[0], 25),
                        health=Health(False, "paused", ("blokované: HTTP 403",), ttl=600.0))
            hub.poll(ep)
            row_blk = next(r for r in hub.ops_view()["quality"]["rows"] if r["bookmaker"] == "FortunaSK")
            assert row_blk["stale"] is True and row_blk["state"] != "ok", row_blk
            assert row_blk["reason"] and "403" in row_blk["reason"], row_blk
        finally:
            hub.close()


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
    test_prematch_freshness_stops_at_kickoff_not_at_expiry()
    test_throughput()
    test_catalogue_price_after_detail_expiry()
    test_confirmation_then_redefinition()
    test_row_state_and_native_inputs()
    test_hub_ops_quality_row_fortuna_degraded_reconciliation()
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
