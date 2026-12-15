"""Offline replay MonacoBet cez kontrakt, OddsStore a skutočný výpočet arbitráže."""
import json
from pathlib import Path
import time

from ...ingestion import bridge, testkit
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, REGULATION, TOTALS, WINNER,
                                   Health, SUSPENDED, Semantics)
from ...ingestion.semantics import engine_market
from ...ingestion.store import APPLIED, OddsStore
from . import INFO, mapping

FIX = Path(__file__).parent / "fixtures"
BK = INFO.bookmaker


def load(name):
    return json.loads((FIX / (name + ".json")).read_text(encoding="utf-8"))


def recorded():
    labels = load("labels")
    return [(name, [mapping.fixture(raw, labels, at, name in ("detail", "update")) for raw in rows])
            for name, at, rows in (("overview", 1797157703.093, load("overview")),
                                   ("indoor", 1797157703.093, load("indoor")),
                                   ("detail", 1797157795.984, [load("detail")]),
                                   ("update", 1797157909.626, [load("update")]))]


# Futbal S v detail.json (513778331): očakávaný význam podľa bc:sv. PERIX čl. 7 bod 3 +
# čl. 7.1 bod 1 písm. (xii)/(xv); kódy/názvy z fixtures/labels.json + detail buniek.
def _sem_by_bc(fx):
    return {(m.id.split(":", 1)[0], m.id.split(":", 1)[1]): m for m in fx.markets}


def _classifications(fx):
    return {mid: (m.semantics, {s.id: s.role for s in m.selections})
            for mid, m in _sem_by_bc(fx).items() if m.semantics is not None}


def test_football_classification():
    fx = mapping.fixture(load("detail"), load("labels"), 1797157795.984, True)
    cls = _classifications(fx)
    by_bc = {k[0]: v for k, v in cls.items()}
    def sem(bc, family, way, period=MATCH, line=None, side=None):
        got, roles = by_bc[str(bc)]
        assert got == Semantics(family, way, period, REGULATION, "goals" if family in (TOTALS, HANDICAP) else None,
                                line=line, side=side), (bc, got)
        return roles
    assert sem(552, WINNER, 3) == {"1": "home", "2": "draw", "3": "away"}
    assert sem(681, WINNER, 3, "half1") == {"4": "home", "5": "draw", "6": "away"}
    assert sem(287, WINNER, 3, "half2") == {"235": "home", "236": "draw", "237": "away"}
    assert sem(581, DOUBLE_CHANCE, 3) == {"7": "1X", "8": "12", "9": "X2"}
    assert sem(692, DOUBLE_CHANCE, 3, "half1") == {"397": "1X", "398": "12", "399": "X2"}
    assert sem(292, DOUBLE_CHANCE, 3, "half2") == {"608": "1X", "609": "12", "610": "X2"}
    assert sem(587, DRAW_NO_BET, 2) == {"264": "home", "265": "away"}
    assert sem(695, DRAW_NO_BET, 2, "half1") == {"611": "home", "612": "away"}
    sem(294, DRAW_NO_BET, 2, "half2")
    assert sem(636, BTTS, 2) == {"272": "yes", "273": "no"}
    assert sem(279, BTTS, 2, "half1") == {"291": "yes", "292": "no"}
    assert sem(309, BTTS, 2, "half2") == {"299": "yes", "300": "no"}
    totals = {k: v[0] for k, v in cls.items() if v[0].family == TOTALS}
    for bc, period, side, lines in ((610, MATCH, None, (0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5)),
                                    (616, MATCH, "home", (0.5, 1.5, 2.5, 3.5, 4.5)),
                                    (621, MATCH, "away", (0.5, 1.5, 2.5, 3.5, 4.5, 5.5)),
                                    (260, "half1", None, (0.5, 1.5, 2.5)),
                                    (265, "half1", "home", (0.5, 1.5, 2.5)),
                                    (270, "half1", "away", (0.5, 1.5, 2.5)),
                                    (301, "half2", None, (0.5, 1.5, 2.5, 3.5)),
                                    (304, "half2", "home", (0.5, 1.5, 2.5)),
                                    (305, "half2", "away", (0.5, 1.5, 2.5))):
        sel = {k: s for k, s in totals.items() if k[0] == str(bc)}
        assert sorted(s.line for s in sel.values()) == list(lines), (bc, sel)
        assert all(s.period == period and s.side == side for s in sel.values()), (bc, sel)
    roles610 = {s.id: s.role for s in _sem_by_bc(fx)[("610", "total=2.5")].selections}
    assert roles610 == {"227": "over", "228": "under"}
    hc = {k: v for k, v in cls.items() if k[0] == "604"}
    assert {k[1]: (v[0].line, v[1]) for k, v in hc.items()} == {
        "hcp=0.5": (0.5, {"53877": "home", "53878": "away"}),
        "hcp=1.5": (1.5, {"53877": "home", "53878": "away"}),
        "hcp=2.5": (2.5, {"53877": "home", "53878": "away"})}, hc
    assert engine_market("soccer", by_bc["552"][0]) == ("h2h", None)
    assert engine_market("soccer", by_bc["681"][0]) == ("1h_h2h", None)
    assert engine_market("soccer", by_bc["581"][0]) == ("dc", None)
    assert engine_market("soccer", by_bc["587"][0]) == ("dnb", None)
    assert engine_market("soccer", by_bc["636"][0]) == ("btts", None)
    assert any(s.line == 0.5 for _k, (s, _r) in cls.items() if _k[0] == "610")
    raw = load("detail"); raw["sport"] = "H"
    hfx = mapping.fixture(raw, load("labels"), 1797157795.984, True)
    assert all(m.semantics is None for m in hfx.markets if m.id.split(":", 1)[0] in by_bc)


def test_recorded():
    rows = recorded()
    assert not testkit.recorded_problems(rows), testkit.recorded_problems(rows)[:3]
    assert [(len(fs), sum(len(f.markets) for f in fs), sum(len(m.selections) for f in fs for m in f.markets))
            for _, fs in rows] == [(3, 54, 115), (4, 107, 233), (1, 158, 636), (1, 158, 636)]
    assert {x["id"] for x in load("sports")["categories"]} - mapping.SPORTS.keys() == {
        "OR", "SH", "SK", "W", "BD", "BO", "D", "FB", "FS", "BV", "R"}
    _, tt, outright = rows[0][1]
    assert tt.sport == "tabletennis" and not tt.live and not tt.complete
    assert outright.sport is None and all(m.semantics is None for m in outright.markets)
    before, after = rows[2][1][0], rows[3][1][0]
    assert before.id == "513778331" and before.start == 1797179400
    assert sum(s.status == SUSPENDED for m in before.markets for s in m.selections) == 12
    def prices(f):
        return {(m.id, s.id): s.price for m in f.markets for s in m.selections}
    old, new = prices(before), prices(after)
    assert old.keys() == new.keys() and sum(old[k] != new[k] for k in old) == 31


def test_refs():
    from unittest.mock import Mock
    from .adapter import MonacoBet

    raw, labels = load("detail"), load("labels")
    now = 1797157900.
    fx = mapping.fixture(raw, labels, now, True)
    assert fx.refs == {"sportradar": "72513368"} and not fx.identity_conflict
    for bad in (True, 0, -1, "72513368", 72513368., None, 45):
        broken = mapping.fixture(dict(raw, brMatchId=bad), labels, now, True)
        assert not broken.refs and broken.identity_conflict
    for source in ("BR_072513368", "BR_72513368 ", "LM_72513368", None):
        broken = mapping.fixture(dict(raw, sourceId=source), labels, now, True)
        assert not broken.refs and broken.identity_conflict
    adapter = MonacoBet(Mock(), lambda: now)
    adapter.items = {fx.id: Item.of(fx)}
    assert not adapter.collect()[0].fixtures[0].identity_conflict
    other = mapping.fixture(dict(raw, id=1), labels, now, True)
    adapter.items[other.id] = Item.of(other)
    dupes = adapter.collect()[0].fixtures
    assert {f.id for f in dupes if f.identity_conflict and f.markets} == {other.id, fx.id}
    del adapter.items[other.id]
    restored, = adapter.collect()[0].fixtures
    assert not restored.identity_conflict and restored.confirmed_at == now


def test_indoor():
    now = time.time()
    store = OddsStore(clock=lambda: now)
    labels = load("labels")
    builder = BatchBuilder(BK, "prematch", lambda: now)
    rows = load("indoor") + [load("overview")[1]]
    items = [Item.of(mapping.fixture(dict(r, kickOffTime=int((now + 7200) * 1000)), labels, now, False))
             for r in rows]
    assert store.apply(builder.build(items, Health(True, "connected"))).status == APPLIED
    prices = testkit.prices(store, BK, False, now)
    hockey, basket, handball, volley, table = [prices[item.id] for item in items]
    assert hockey["h2h_regtime"]["home"] == 2.9 and "h2h" not in hockey
    assert hockey["rt_totals_5.5"]["under"] == 1.64
    assert basket["h2h"] == {"home": 1.38, "away": 2.82} and basket["h2h_regtime"]["draw"] == 14.13
    assert basket["pts_totals_157.5"] == {"over": 1.73, "under": 2.0}
    assert handball["dnb"]["home"] == 1.02 and volley["h2h"]["away"] == 9.94
    assert table["pts_totals_69.5"]["under"] == 1.83 and "pts_totals_70.5" not in table
    labels["betMap"]["150"]["caption"] = "Total"
    fx = mapping.fixture(rows[1], labels, now, False)
    assert not any(m.semantics for m in fx.markets if m.type_id in ("150", "612"))


def test_arbitrage():
    now = time.time()
    store = OddsStore(clock=lambda: now)
    builder = BatchBuilder(BK, "prematch", lambda: now)
    labels = load("labels")

    def export(raw):
        raw["kickOffTime"] = int((now + 3600) * 1000)
        f = mapping.fixture(raw, labels, now, True)
        assert store.apply(builder.build([Item.of(f)], Health(True, "connected"))).status == APPLIED
        return bridge.export(store, BK, False, now)[0]

    raw = load("detail")
    events = export(raw)
    prices = testkit.prices(store, BK, False, now)["513778331"]
    assert prices["h2h"] == {"home": 3.37, "draw": 4.32, "away": 1.95}
    assert {k: prices[k] for k in prices if k.startswith("1h_totals_")} == {
        "1h_totals_0.5": {"over": 1.17, "under": 4.63},
        "1h_totals_1.5": {"over": 1.8, "under": 1.95},
        "1h_totals_2.5": {"over": 3.41, "under": 1.29}}
    assert not testkit.prices(store, BK, True, now)
    assert not testkit.prices(store, BK, False, now + mapping.MAX_AGE + 1)
    rival = testkit.rival(events[0], "Rival", {"h2h": {"away": 2.45}}, updated=now)
    assert testkit.surebets(events, [rival])
    raw["betMap"]["1"]["NULL"]["s"] = "L"
    assert not testkit.surebets(export(raw), [rival])
    for change in ({"sport": "SH"}, {"blocked": True}, {"status": 1}):
        assert not export(dict(load("detail"), **change))
    raw = load("detail")
    raw["betMap"].pop("2")
    assert not testkit.surebets(export(raw), [rival])
    labels["betPickMap"]["1_S"]["tipTypeName"] = "half"
    assert not testkit.surebets(export(load("detail")), [rival])
    raw = load("detail")
    for tt in ("229", "230"):
        variants = raw["betMap"][tt]
        variants["total=0.25"] = dict(variants.pop("total=0.5"), sv="total=0.25")
    raw["betMap"]["229"]["total=1.5"]["bpc"] = 999
    export(raw)
    partial = testkit.prices(store, BK, False, now)["513778331"]
    assert {k: v for k, v in partial.items() if k.startswith("1h_totals_")} == {
        "1h_totals_2.5": prices["1h_totals_2.5"]}
    labels["betMap"]["1647"]["caption"] = "Total"
    export(load("detail"))
    assert "1h_totals_2.5" not in testkit.prices(store, BK, False, now)["513778331"]
    labels = load("labels")
    ev = export(load("detail"))[0]
    got = testkit.prices(store, BK, False, now)["513778331"]
    for key, outs in (("totals_2.5", {"over": 1.29, "under": 3.51}),
                      ("home_totals_1.5", {"over": 1.86, "under": 1.88}),
                      ("away_totals_1.5", {"over": 1.45, "under": 2.62}),
                      ("1h_h2h", {"home": 3.5, "draw": 2.77, "away": 2.31}),
                      ("btts", {"yes": 1.31, "no": 3.28}),
                      ("dnb", {"home": 2.6, "away": 1.52}),
                      ("dc", {"1X": 1.84, "12": 1.25, "X2": 1.34}),
                      ("ah_+0.5", {"home": 1.85, "away": 1.89})):
        assert got.get(key) == outs, (key, got.get(key))
    assert "totals_0.5" not in got and "away_totals_5.5" not in got  # zamknuté (s=L) v detaili
    # pozitívne arbitráže na tých istých kľúčoch (Monaco ceny z detaili + rival kurz)
    for key, r_out, role in (("totals_2.5", {"under": 6.0}, "under"), ("btts", {"no": 5.0}, "no"),
                             ("ah_+0.5", {"away": 2.3}, "away"), ("home_totals_1.5", {"under": 2.4}, "under"),
                             ("1h_h2h", {"away": 3.2, "home": 3.0, "draw": 3.0}, "away")):
        riv = testkit.rival(ev, "Rival", {key: r_out}, updated=now)
        found = testkit.surebets([ev], [riv])
        assert any(role in sb.key for sb in found), (key, found)
    # DNB×DC cross (remíza vráti DNB nohu): Monaco dnb home 2.60 + rival dc X2 1.80
    riv = testkit.rival(ev, "Rival", {"dc": {"X2": 1.8}}, updated=now)
    assert any("dnb_home" in sb.key for sb in testkit.surebets([ev], [riv]))
    # Opačný smer necháva medzeru pri troch góloch (over 3.5 + under 2.5).
    fp = testkit.surebets([ev], [testkit.rival(ev, "Rival", {"totals_2.5": {"under": 9.0}}, updated=now)])
    assert not any("totals_3.5" in sb.key and "totals_2.5" in sb.key for sb in fp)
    assert not testkit.surebets([ev], [testkit.rival(ev, "Rival", {"btts": {"no": 1.02}}, updated=now)])
    # mutácie: presné tt/bpc/kód/línia sv pre nové trhy
    raw = load("detail")
    raw["betMap"]["227"]["total=2.5"]["bpc"] = 999
    export(raw)
    assert "totals_2.5" not in testkit.prices(store, BK, False, now)["513778331"]
    raw = load("detail")
    for tt in ("227", "228"):
        raw["betMap"][tt]["total=2.0"] = dict(raw["betMap"][tt].pop("total=2.5"), sv="total=2.0")
    export(raw)
    assert not {"totals_2.5", "totals_2.0", "totals_2"}.intersection(
        testkit.prices(store, BK, False, now)["513778331"])
    labels["betPickMap"]["7_S"]["tipTypeName"] = "DS_1XX"
    labels["betMap"]["1646"]["caption"] = "X"
    labels["betPickMap"]["53877_S"]["caption"] = "HC 1 {-hcp}"
    export(load("detail"))
    assert not {"dc", "totals_2.5", "ah_+0.5"}.intersection(testkit.prices(store, BK, False, now)["513778331"])


def test_poll():
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock

    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    clock = lambda: now
    client = Mock(paused_until=0)
    overview = load("overview")[0]
    root = {"categories": [{"id": "S", "count": 1}]}
    sport = {"id": "S", "esMatches": [overview]}
    with TemporaryDirectory() as tmp:
        state = Path(tmp) / "stop"
        adapter = MonacoBet(client, clock, state)
        store = OddsStore(clock=clock)

        def poll(rows):
            client.get.side_effect = [Result(True, 200, payload, finished_at=now)
                                      for payload in (load("labels"), root, sport, rows)]
            adapter._cycle()
            batch, = adapter.collect()
            assert store.apply(batch).status == APPLIED
            return batch

        assert not adapter.ready(False)
        first = poll([load("detail")])
        assert first.health.usable and first.coverage.complete and adapter.ready(False)
        assert len(first.fixtures[0].markets) == 158
        now += 10
        second = poll([load("update")])
        assert second.kind == "delta" and second.fixtures[0].markets[0].confirmed_at == now
        now += 1
        same = poll([load("update")])
        assert not same.fixtures and len(same.market_confirmed) == 158
        assert store.sources()[0].fixtures[0].markets[0].confirmed_at == now
        now += 10
        stale = poll([load("detail")])
        assert not stale.coverage.complete and not stale.fixtures and not stale.confirmed
        adapter.resync("prematch")
        restored, = adapter.collect()
        assert restored.kind == "snapshot" and restored.fixtures[0].confirmed_at == now - 10
        assert store.apply(restored).status == APPLIED
        missing = poll([])
        assert not missing.coverage.complete and missing.coverage.pending["fixtures"] == 1
        assert not testkit.prices(store, BK, False, now)
        overview["tmstmp"] = load("update")["tmstmp"] + 1
        partial = poll([]).fixtures[0]
        assert not partial.complete
        stamps = {m.id: m.confirmed_at for m in partial.markets}
        assert stamps["552:NULL"] == now
        assert len(stamps) == 158 and now - 10 in stamps.values()
        sport["esMatches"] = []
        gap = poll([])
        assert not gap.health.usable and not gap.removed and not gap.coverage.complete
        root["categories"][0]["count"] = 0
        assert poll([]).removed == ("513778331",)
        client.get.side_effect = [Result(False, 429, error="rate_limited")]
        adapter.start()
        adapter.thread.join(2)
        assert not adapter.thread.is_alive() and not adapter.collect()[0].health.usable
        client.get.reset_mock()
        restarted = MonacoBet(client, clock, state)
        restarted.start()
        restarted.thread.join(2)
        assert not client.get.called and restarted.collect()[0].health.state == "blocked"
        restarted.stop()


def test_backoff():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import Mock

    from ...ingestion.transport.http import PoliteHTTP
    from .adapter import MonacoBet

    now = 1000.
    session = Mock(headers={})
    session.get.return_value = SimpleNamespace(status_code=503, headers={"Retry-After": "90"})

    def client():
        return PoliteHTTP("https://example.invalid", {}, INFO.key, session=session,
                          clock=lambda: now, rate_wait=lambda key, interval: None)

    with TemporaryDirectory() as tmp:
        file = Path(tmp) / "stop"
        first = MonacoBet(client(), lambda: now, file)
        first.done.wait = Mock(side_effect=InterruptedError)
        first._run()
        assert not first.health.usable and first.client.paused_until == 1090
        now += 20
        restarted = MonacoBet(client(), lambda: now, file)
        restarted.done.wait = Mock(side_effect=InterruptedError)
        restarted._run()
        assert session.get.call_count == 1 and not restarted.health.usable
        restarted.done.wait.assert_called_once_with(70)


def test_priority():
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock
    from ...ingestion.overlap import OverlapConsumer, sample_overlap_snapshot
    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    clock = lambda: now
    overlap = OverlapConsumer(clock=clock)
    snapshot = sample_overlap_snapshot(now)
    hints = snapshot["books"]["FortunaSK"]
    snapshot["books"] = {BK: {"10": hints["ufo:mtch:pair2"],
                              "11": dict(hints["ufo:mtch:pair2"], identity_provenance="diagnostic_high")}}
    assert overlap.apply(snapshot)
    with TemporaryDirectory() as tmp:
        marker = Path(tmp) / "ACCESS-STOP"
        client = Mock(paused_until=0)
        adapter = MonacoBet(client, clock, marker, overlap=overlap)
        rows = [dict(load("detail"), id=i, brMatchId=i, sourceId=f"BR_{i}") for i in range(10, 13)]
        client.get.side_effect = [Result(True, 200, body, finished_at=now) for body in
                                  (load("labels"), {"categories": [{"id": "S", "count": 3}]},
                                   {"id": "S", "esMatches": rows}, rows)]
        adapter._cycle()
        adapter.collect()
        adapter.boost(["12", "unknown"])
        old = mapping.fixture(dict(rows[0], id=13, brMatchId=13, sourceId="BR_13"), load("labels"), now - 20, True)
        adapter.items["13"] = Item.of(old)
        adapter.collect()
        now += 10
        client.get.side_effect = [Result(True, 200, [rows[0], rows[2]], finished_at=now)]
        adapter._priority()
        assert client.get.call_args.args[1]["matchIdsToken"].split(",") == ["12", "10", "13"]
        delta, = adapter.collect()
        assert {k for k, _, _ in delta.market_confirmed} == {"10", "12"}
        assert not delta.fixtures
        now += 1000
        client.get.reset_mock()
        adapter._priority()
        assert not client.get.called
        marker.touch()
        assert adapter.refresh("12", deadline_ms=100).status == "source_unavailable"
        assert not adapter.refresh("12")
        assert not adapter.collect()[0].health.usable
        assert not client.get.called


def test_absent_rotation():
    from unittest.mock import Mock
    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    client = Mock()
    adapter = MonacoBet(client, lambda: now)
    adapter.health = Health(True, "connected")
    adapter.labels = load("labels")
    raw = load("detail")
    raw["betMap"] = {k: raw["betMap"][k] for k in ("1", "2", "3")}
    for i in range(1, 323):
        row = dict(raw, id=i, brMatchId=i, sourceId=f"BR_{i}")
        adapter.items[str(i)] = Item.of(mapping.fixture(row, adapter.labels, now, True))
    store = OddsStore(clock=lambda: now)
    assert store.apply(adapter.collect()[0]).status == APPLIED
    hot = {str(i) for i in range(1, 194)}
    now += 20
    adapter.boost(hot)
    seen = set()
    for turn in range(3):
        client.get.return_value = Result(True, 200, [], finished_at=now)
        adapter._priority()
        adapter._priority()
        assert client.get.call_count == turn + 1
        ids = set(client.get.call_args.args[1]["matchIdsToken"].split(","))
        assert len(ids & hot) == 96 and len(ids - hot) == 64
        if turn == 1:
            assert not seen.intersection(ids)
        seen.update(ids)
        now += 2
    assert seen == adapter.items.keys()
    adapter.boosted.clear()
    adapter.boost([next(iter(ids & hot))])
    adapter._priority()
    assert client.get.call_count == 3
    # Jediný vrátený detail nesmie predĺžiť TTL ostatných.
    now += 95
    client.get.return_value = Result(True, 200, [row], finished_at=now)
    adapter._details(["1", "322"], "refresh")
    assert store.apply(adapter.collect()[0]).status == APPLIED
    assert set(testkit.prices(store, BK, False, now)) == {"322"}


def test_background_omission():
    from unittest.mock import Mock
    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    client = Mock()
    adapter = MonacoBet(client, lambda: now)
    adapter.finished = True
    labels = load("labels")
    for i, start in ((1, now - 1), (2, now + 600)):
        raw = dict(load("detail"), id=i, kickOffTime=int(start * 1000))
        adapter.items[str(i)] = Item.of(mapping.fixture(raw, labels, now - 20, True))
    rows = load("indoor")[:2]
    bodies = [labels, {"categories": [{"id": r["sport"], "count": 1} for r in rows]}]
    for row in rows:
        bodies.extend([{"id": row["sport"], "esMatches": [row]}, [row]])
    client.get.side_effect = [Result(True, 200, body, finished_at=now) for body in bodies]
    adapter._cycle()
    assert [c.args[1]["matchIdsToken"] for c in client.get.call_args_list if c.args[2] == "details"] == [
        f"{rows[0]['id']},2", str(rows[1]["id"])]


def test_refresh_proof():
    from concurrent.futures import Future
    from threading import current_thread
    from unittest.mock import Mock, patch
    from ...ingestion.refresh import RefreshRequest
    from ...ingestion.runtime import Runner
    from ...ingestion.transport.http import Result
    from . import adapter

    now = 1797157900.
    row = load("indoor")[1]
    key = str(row["id"])
    book = adapter.MonacoBet(Mock(), lambda: now)
    book.labels = load("labels")
    book.items[key] = book._detail_item(row, now - 50, None)
    book.health = Health(True, "connected")
    book.thread = current_thread()
    runner = Runner(book, OddsStore(clock=book.clock))
    with patch.object(book, "start"):
        runner.pump()

    class Turn(Future):
        def result(self, timeout=None):
            book._priority()
            return super().result(0)

    def refresh(rows, market="558:NULL", selection="1"):
        book.client.get.return_value = Result(True, 200, rows, finished_at=now)
        req = RefreshRequest(BK, key, market_ids=(market,), selection_ids=(selection,), force_fresh=True)
        with patch.object(adapter, "Future", Turn):
            return runner.refresh(req)

    missing = refresh([])
    stale = refresh([dict(row, tmstmp=row["tmstmp"] - 1)])
    assert missing.status == stale.status == "error" and missing.error != stale.error
    assert missing.fixture_confirmed_at == stale.fixture_confirmed_at == now - 50
    assert book.refresh(key, deadline_ms=0).status == "timeout"
    hit = refresh([row])
    assert hit.status == "refreshed" and hit.markets["558:NULL"]["prices"] == {"1": 1.46}
    assert hit.markets["558:NULL"]["confirmed_at"] == now
    now += 1
    assert refresh([row], "140:NULL", "1").status == "not_found"
    assert refresh([row], "140:NULL", "50291").markets["140:NULL"]["prices"] == {"50291": 1.38}
    assert refresh([dict(row, blocked=True)]).status == "not_found"
    assert runner.store.sources()[0].fixtures[0].status == SUSPENDED


def test_fuzz_mapping_regressions():
    from ...ingestion.contract import ContractError, bad_markets, fixture_problems

    labels = load("labels")
    base = load("detail")
    now = 1797157900.0

    # 1. Bool/NaN/Inf/Overflow/str timestamps must raise ContractError (never emit start=0.001/nan/inf or OverflowError)
    for field in ("kickOffTime", "tmstmp"):
        for bad_ts in (True, False, float("nan"), float("inf"), 10**400, "not-ms", None, []):
            try:
                mapping.fixture({**base, field: bad_ts}, labels, now, True)
                assert False, f"expected ContractError for {field}={bad_ts!r}"
            except ContractError:
                pass

    # 2. Missing/malformed top-level fields or labels must raise ContractError (never KeyError/TypeError/AttributeError)
    for bad_raw in (
        None,
        "not-dict",
        {k: v for k, v in base.items() if k != "sport"},
        {k: v for k, v in base.items() if k != "betMap"},
        {**base, "id": None},
        {**base, "id": ""},
        {**base, "id": True},
        {**base, "betMap": None},
        {**base, "betMap": {"1": None}},
        {**base, "betMap": {"1": {"NULL": "not-dict"}}},
        {**base, "betMap": {"1": {"NULL": {"bc": [], "tt": 1, "sv": "NULL", "ov": 2.0, "s": "U"}}}},
    ):
        try:
            mapping.fixture(bad_raw, labels, now, True)
            assert False, f"expected ContractError for {type(bad_raw).__name__}"
        except ValueError:
            pass
    for bad_labels in (None, {}, {"betPickMap": None, "betMap": {}}):
        try:
            mapping.fixture(base, bad_labels, now, True)
            assert False, "expected ContractError for bad labels"
        except ContractError:
            pass

    # 3. Huge int ov (10**400), NaN/Inf ov, None pick metadata must NOT crash with OverflowError/AttributeError
    raw_odd = {
        **base,
        "betMap": {
            "1": {"NULL": {"bc": 552, "bpc": 1574, "ov": 10**400, "s": "U", "sv": "NULL", "tt": 1}},
            "2": {"NULL": {"bc": 552, "bpc": 1575, "ov": float("inf"), "s": "U", "sv": "NULL", "tt": 2}},
            "3": {"NULL": {"bc": 552, "bpc": 1576, "ov": float("nan"), "s": "U", "sv": "NULL", "tt": 3}},
        },
    }
    fx = mapping.fixture(raw_odd, {"betPickMap": {"1_S": None}, "betMap": {"1": None}}, now, True)
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert all(s.price is None for m in fx.markets for s in m.selections)


def run():
    test_recorded()
    test_football_classification()
    test_refs()
    test_indoor()
    test_arbitrage()
    test_poll()
    test_backoff()
    test_priority()
    test_absent_rotation()
    test_background_omission()
    test_refresh_proof()
    test_fuzz_mapping_regressions()


if __name__ == "__main__":
    run()
