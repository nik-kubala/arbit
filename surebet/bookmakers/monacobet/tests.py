"""Offline replay MonacoBet cez kontrakt, OddsStore a skutočný výpočet arbitráže."""
from contextlib import contextmanager
import json
from pathlib import Path
import time

from ...ingestion import bridge, testkit
from ...ingestion.adapter import BaseHttpAdapter, BatchBuilder, Item
from ...ingestion.contract import (BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE,
                                   ODD_EVEN, OVERTIME, RANGE, REGULATION, TOTALS, WINNER, Health, SUSPENDED, Semantics)
from ...ingestion.semantics import engine_market
from ...ingestion.store import APPLIED, OddsStore
from ...settlement_tiers import settlement_tiers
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
    # Zmrazený výstup aadd8eda pred migráciou.
    assert testkit.recorded_digest(BK, rows) == "117a740502a5403185a40447dffd246ca4d4fd654144c79795ff682182fe8135"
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
        assert testkit.batch_digest((first, second, same, stale, restored)) == (
            "52fb600cdee1644f648f5f7005a37809125406725051c7cca6208e6de68c338f")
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


@contextmanager
def _isolated_stops():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from . import adapter

    # _blocked kontroluje aj relatívny monacobet.ACCESS-STOP mimo stop_file.
    with TemporaryDirectory() as tmp, patch.object(adapter, "Path", Path(tmp).joinpath):
        yield Path(tmp) / "ACCESS-STOP"


def test_off_blocks_runner():
    testkit.assert_runner_blocked(INFO.key)


def test_prematch_resync_preserves_stop():
    from unittest.mock import Mock
    from .adapter import MonacoBet

    with _isolated_stops() as marker:
        marker.touch()
        client = Mock()
        source = MonacoBet(client, lambda: 1797157900., marker)
        first, = source.collect()
        source.resync("live")
        same, = source.collect()
        assert same.kind == "delta" and same.after == first.seq
        source.resync("prematch")
        restored, = source.collect()
        assert restored.kind == "snapshot" and first.epoch == restored.epoch
        assert all(not b.health.usable and b.health.state == "blocked" for b in (first, same, restored))
        assert source.refresh("513778331", deadline_ms=100).status == "source_unavailable"
        assert marker.exists() and not client.get.called
        assert isinstance(source, BaseHttpAdapter) and source._live_batches is None


def test_proxy_public_state():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import patch

    from requests.exceptions import ProxyError
    from ...ingestion.transport import proxy
    from ...ingestion.transport.http import PoliteHTTP

    key, marker = INFO.key, "canary-route-r39"
    host = marker + ".invalid"

    def private(value):
        assert marker not in str(value)

    with TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True):
        file = Path(tmp) / "registry"
        old = {"ok": False, "error": marker, "status": "unreachable", "effective_route": host,
               "tested_at": 123, "debug": marker}
        store = proxy.ProxyConfigStore(file, probe_fn=lambda *_: old)
        routes = {}
        proxy.register_proxy_routes(SimpleNamespace(add_get=routes.__setitem__, add_post=routes.__setitem__), store)
        assert store.view_one(key)["effective_route"] == "blocked:proxy_required"
        assert proxy.resolve_proxy_for_bookmaker(key).error == "proxy_required"
        for supplied in (None, proxy.ResolvedProxy(key), proxy.ResolvedProxy("tipos", True, host=host, port=3128)):
            client = PoliteHTTP("https://example.invalid", {}, key, proxy=supplied)
            with patch.object(client.session, "send") as send:
                assert client.get("/").error == client.post("/", {}).error == "proxy_config_error"
                assert not send.called
        for entry in ({}, {key: {"enabled": False}}, {key: {"enabled": True, "host": host, "port": False}}):
            file.write_text(json.dumps({"schema": proxy.SCHEMA, "bookmakers": entry}))
            assert proxy.resolve_proxy_for_bookmaker(key, proxies_file=file).error

        payload = dict(bookmaker=key, enabled=True, protocol="http", host=host, port=3128,
                       username=marker, password=marker)
        code, result = routes["/api/proxies/save"](payload, {}, {})
        assert code == 200 and result["config"]["has_credentials"]
        private(result)
        spec = proxy.resolve_proxy_for_bookmaker(key, proxies_file=file)
        assert spec.enabled and not spec.error and spec.host == host
        assert file.stat().st_mode & 0o777 == store.secrets_path.stat().st_mode & 0o777 == 0o600
        assert routes["/api/proxies/save"](dict(payload, enabled=False), {}, {})[0] == 400
        for op in ("save", "test"):
            bad = dict(payload, host="elsewhere.invalid", username=None, password=None)
            assert routes["/api/proxies/" + op](bad, {}, {})[0] == 400
        stop = Path(tmp) / "ACCESS-STOP"
        stop.write_text("403")
        store.monaco_stop = stop
        row = store.view_one(key)
        assert row["active_restriction"] == "ACCESS-STOP" and row["resume_allowed"]
        resume = routes["/api/proxies/resume"]
        request = dict(bookmaker=key, confirmed=True, revision=row["revision"])
        assert resume(dict(request, confirmed=False), {}, {})[0] == 400
        assert resume(request, {}, {})[0] == 409 and stop.exists()
        store._probe_fn = lambda *_: {"ok": True, "status": "connected"}
        assert resume(request, {}, {})[0] == 200 and stop.exists()
        assert store.resume_requested(stop) and not store.resume_requested(Path(tmp) / "other")
        stop.write_text("403 again")
        assert not store.resume_requested(stop) and resume(request, {}, {})[0] == 409
        assert routes["/api/proxies/save"](dict(payload, bookmaker="stake", credentials_ref="foreign"), {}, {})[0] == 400
        from .adapter import MonacoBet
        current = store.view_one(key)
        assert resume(dict(request, revision=current["revision"]), {}, {})[0] == 200
        worker = MonacoBet(client, stop_file=stop)
        suffixed = Path(tmp) / "stopped.resuming"
        suffixed.write_text("denied")
        other = MonacoBet(client, stop_file=suffixed)
        with patch.object(other.done, "wait", return_value=True):
            other._serve()
        assert suffixed.read_text() == "denied" and other.health.state == "blocked"
        stop.rename(worker.claim)
        orphan = store.view_one(key)
        assert orphan["active_restriction"] == "ACCESS-STOP" and not orphan["resume_allowed"]
        restore = worker._restore_claim
        with patch.dict("os.environ", {proxy.ENV_PROXIES_FILE: str(file)}), \
             patch.object(worker.done, "wait", side_effect=[False, True]), \
             patch.object(worker, "_restore_claim") as recover:
            def retry_claim(*_):
                if recover.call_count == 1:
                    raise OSError()
                assert worker.health.state == "blocked"
                restore()
            recover.side_effect = retry_claim
            worker._serve()
        assert recover.call_count == 2
        assert stop.exists() and not worker.claim.exists() and not store.resume_requested(stop)
        for race in ("replace", "reconfigure", "newer"):
            revision = store.view_one(key)["revision"]
            assert resume(dict(request, revision=revision), {}, {})[0] == 200
            rename = Path.rename

            def race_rename(src, dest):
                if race == "replace":
                    src.write_text("replacement")
                rename(src, dest)
                if race == "reconfigure":
                    store.save(key, payload)
                if race == "newer":
                    src.write_text("newer")

            candidate = PoliteHTTP("https://example.invalid", {}, key, proxy=store.resolve(key))
            with patch.dict("os.environ", {proxy.ENV_PROXIES_FILE: str(file)}), \
                 patch.object(worker.done, "wait", side_effect=[False, True]), patch.object(Path, "rename", race_rename), \
                 patch("surebet.bookmakers.monacobet.adapter.build", return_value=SimpleNamespace(client=candidate)):
                worker._serve()
            assert stop.read_text() == ("newer" if race == "newer" else "replacement")
            assert not worker.claim.exists() and not store.resume_requested(stop) and worker.client is client
        assert resume(dict(request, revision=store.view_one(key)["revision"]), {}, {})[0] == 200
        fresh = PoliteHTTP("https://example.invalid", {}, key, proxy=store.resolve(key))
        worker.items["before-stop"] = object()
        worker.finished = True
        with patch.dict("os.environ", {proxy.ENV_PROXIES_FILE: str(file)}), \
             patch.object(worker.done, "wait", side_effect=[False, True]), \
             patch("surebet.bookmakers.monacobet.adapter.build", return_value=SimpleNamespace(client=fresh)), \
             patch.object(worker, "_cycle", side_effect=InterruptedError) as cycle:
            worker._serve()
        assert not stop.exists() and worker.client is fresh and cycle.call_count == 1
        assert not worker.items and not worker.finished and not worker.claim.exists()
        store.save("nike", dict(payload, bookmaker="nike", host="initial.invalid"))
        for op in ("save", "test"):
            changed = dict(payload, bookmaker="nike", host="other.invalid", username=None, password=None)
            assert routes["/api/proxies/" + op](changed, {}, {})[0] == 400
        previous = store.resolve("nike")
        replacement = dict(payload, bookmaker="nike", host="other.invalid", password=marker + "2")
        write = proxy._atomic_write_json

        def fail_registry(path, data, **kwargs):
            if path == file:
                assert proxy.ProxyConfigStore(file).resolve("nike") == previous
                raise OSError("registry unavailable")
            write(path, data, **kwargs)

        with patch.object(proxy, "_atomic_write_json", fail_registry):
            try:
                store.save("nike", replacement)
            except OSError:
                pass
            else:
                raise AssertionError("failed write reported success")
        assert store.resolve("nike") == previous
        store.save("nike", replacement)
        assert previous.credentials_ref not in store._load_secrets()
        assert store.resolve("nike").password == marker + "2"
        store._probe_fn = lambda *_: old
        assert spec.public_dict()["effective_route"] == "proxy"
        private((spec, spec.public_dict(), spec.effective_route))
        code, result = routes["/api/proxies/test"]({"bookmaker": key}, {}, {})
        assert code == 200 and not result["ok"] and result["test"]["status"] == "unreachable"
        private(result)
        doc = json.loads(file.read_text())
        private(doc["bookmakers"][key]["last_test"])
        doc["bookmakers"][key]["last_test"] = old
        file.write_text(json.dumps(doc))
        private(routes["/api/proxies"]({}, {}))
        private(store.view_one(key))
        private(store.save(key, dict(payload, username=None, password=None)))
        assert store.view_one(key)["last_test"]["tested_at"] == 123
        for path in ("/api/proxies/save", "/api/proxies/test"):
            code, result = routes[path](dict(payload, protocol=marker), {}, {})
            assert not result.get("ok")
            private(result)

        import ssl
        tls = proxy.ResolvedProxy(key, True, "https", host, 443)
        with patch.object(proxy.proxy_probe, "_connect") as connect, patch.object(
                ssl, "create_default_context", wraps=ssl.create_default_context) as context:
            with patch.object(ssl.SSLContext, "wrap_socket", side_effect=ssl.SSLError(marker)) as wrap:
                result = proxy.test_proxy_connection(tls)
                assert not result["ok"] and context.called and wrap.call_args.kwargs["server_hostname"] == host
                assert not connect.return_value.__enter__.return_value.sendall.called
                private(result)
        for status in (403, 407):
            client = PoliteHTTP("https://example.invalid", {}, key, proxy=tls, rate_wait=lambda *_: None)
            client.session.proxies.clear()
            with patch.object(client.session, "send", side_effect=ProxyError(
                    "tunnel", OSError(f"Tunnel connection failed: {status} {marker}"))) as send:
                result = client.get("/")
                assert result.error == f"proxy_connect_{status}" and result.status is None
                assert client.get("/").error == "blocked" and send.call_count == 1
                assert send.call_args.kwargs["proxies"]["https"] == tls.proxy_url()
                assert send.call_args.kwargs["verify"] is True
                private((result, client.stats()))
        with patch.object(proxy.proxy_probe, "_connect", side_effect=OSError(marker)):
            private(proxy.test_proxy_connection(spec))
        # Rovnaká ochrana adresy pre všetky zdroje.
        other = store.save("fortuna", dict(enabled=True, host="other.invalid", port=3128))
        assert other["host"] is None and other["effective_route"] == "proxy"

        with patch.dict("os.environ", {proxy.ENV_PROXIES_FILE: str(file)}):
            running = PoliteHTTP("https://example.invalid", {}, key, rate_wait=lambda *_: None)
        doc["bookmakers"][key]["credentials_ref"] = marker
        for raw in (json.dumps(doc), "{", None):
            if raw is None:
                file.unlink()
            else:
                file.write_text(raw)
            blocked = proxy.resolve_proxy_for_bookmaker(key, proxies_file=file)
            assert blocked.enabled and blocked.error
            client = PoliteHTTP("https://example.invalid", {}, key, proxy=blocked)
            with patch.object(client.session, "send") as send:
                assert client.get("/").error == "proxy_config_error"
                assert not send.called and client.total == 0
            private((blocked, client.stats(), client))
            try:
                blocked.proxy_url()
            except proxy.ProxyConfigError as exc:
                private(exc)
            else:
                raise AssertionError("poškodená konfigurácia už vyžiadanej proxy nesmie povoliť direct")

        # Živý klient po strate súboru musí ostať na pôvodnej trase, aj keď požiadavka zlyhá.
        with patch.object(running.session, "send", side_effect=ProxyError("unavailable")) as send:
            assert running.get("/").error == "proxy_error"
            assert send.call_count == 1 and not running.session.trust_env
            assert send.call_args.kwargs["proxies"] == dict.fromkeys(("http", "https"), spec.proxy_url())
            private(running.stats())


def test_proxy_failure_diagnostics():
    from io import StringIO
    from logging import StreamHandler
    from unittest.mock import patch

    import requests
    from ...ingestion.transport import http, proxy
    from .adapter import MonacoBet

    marker = "canary-error-r39"
    spec = proxy.ResolvedProxy(INFO.key, True, host=marker + ".invalid", port=3128,
                               username=marker, password=marker, credentials_ref=marker)
    output = StringIO()
    handler = StreamHandler(output)
    http.log.addHandler(handler)
    try:
        for case in ("proxy_error", 403, 407, 302, 503, "challenge", "invalid_json"):
            with _isolated_stops() as stop, patch.dict("os.environ", {"SUREBET_NATIVE_STOP_FILE": str(stop)}):
                client = http.PoliteHTTP("https://example.invalid", {}, INFO.key, proxy=spec, redirects=False,
                                         rate_wait=lambda *_: None)
                adapter = MonacoBet(client, stop_file=stop)

                def respond(req, **kwargs):
                    assert not client.session.trust_env and not kwargs["allow_redirects"]
                    assert kwargs["proxies"]["https"] == spec.proxy_url()
                    if case == "proxy_error":
                        raise requests.exceptions.ProxyError("tunnel", OSError(f"{marker}: {spec.proxy_url()}"))
                    response = requests.Response()
                    response.status_code = case if isinstance(case, int) else 200
                    response.headers["Location"] = "https://" + marker + ".invalid/"
                    if case == 503:
                        response.headers["Retry-After"] = marker
                    if case == "challenge":
                        response.headers["cf-mitigated"] = "challenge"
                    response._content, response._content_consumed = marker.encode(), True
                    return response

                with patch.object(client.session, "send", side_effect=respond) as send:
                    try:
                        adapter._get("/ttg_lang", "labels")
                    except ConnectionError as exc:
                        assert case == 503 and marker not in str(exc) and "rate_limited" in str(exc)
                        assert not stop.exists()
                    except InterruptedError:
                        assert case != 503 and stop.exists() and adapter._blocked()
                        if case in (403, 407):
                            assert str(case) in stop.read_text()
                        MonacoBet(client, stop_file=stop)._run()
                    else:
                        raise AssertionError("chyba nikdy nesmie potvrdiť zber")
                    assert send.call_count == 1
                assert not adapter.health.usable
                assert marker not in str((spec, client, client.stats(), adapter.status(), adapter.health,
                                          stop.read_text() if stop.exists() else "", output.getvalue()))
    finally:
        http.log.removeHandler(handler)


def test_split_categories():
    with _isolated_stops() as stop_file:
        _check_split_categories(stop_file)


def _check_split_categories(stop_file):
    from unittest.mock import Mock
    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    client = Mock()
    adapter = MonacoBet(client, lambda: now, stop_file)
    store = OddsStore(clock=lambda: now)
    labels = load("labels")
    sample = load("indoor")[1]
    picks = {k: sample["betMap"][k] for k in ("1", "2", "3")}
    rows = {code: [dict(sample, id=i, sport=code, brMatchId=i, sourceId=f"BR_{i}", betMap=picks)
                   for i in ids] for code, ids in (("B", range(1, 91)), ("D", range(91, 140)))}

    def poll(categories, order):
        root = {"categories": [{"id": k, "count": n} for k, n in categories]}
        bodies = [labels, root]
        for k in order:
            bodies.extend([{"id": k, "esMatches": rows[k]}, rows[k]])
        client.get.reset_mock()
        client.get.side_effect = [Result(True, 200, body, finished_at=now) for body in bodies]
        adapter._cycle()
        assert [c.args[0] for c in client.get.call_args_list if c.args[2] == "sport"] == [
            f"/sport/{k}/desk" for k in order]
        batch, = adapter.collect()
        assert batch.health.usable and store.apply(batch).status == APPLIED
        return batch

    first = poll([("B", 88), ("D", 37), ("B", 2), ("D", 12)], "BD")
    assert first.coverage.complete and first.coverage.declared == {"sports": 2, "fixtures": 139}
    assert adapter.status()["duplicate_sport_categories"] == 2
    assert {fx.id for fx in store.sources()[0].fixtures if fx.markets} == {str(i) for i in range(1, 140)}

    now += 1
    repeated = poll([("D", 49), ("D", 49), ("B", 90)], "DB")
    assert not repeated.coverage.complete and repeated.coverage.pending["fixtures"] == 49
    assert repeated.coverage.declared == {"sports": 2, "fixtures": 188}
    assert "D: 49/98" in repeated.coverage.gaps and adapter.status()["duplicate_sport_categories"] == 1

    now += 1
    rows["D"].pop()
    gap = poll([("B", 90), ("D", 49)], "BD")
    assert not gap.coverage.complete and adapter.status()["duplicate_sport_categories"] == 0
    missing = next(f for f in store.sources()[0].fixtures if f.id == "139")
    assert missing.markets[0].confirmed_at == now - 1
    now += 1
    final = poll([("D", 48), ("B", 90), ("D", 0)], "DB")
    assert final.coverage.complete and final.removed == ("139",)
    assert final.coverage.declared == {"sports": 2, "fixtures": 138}


def test_invalid_sport_pages():
    from unittest.mock import Mock
    from ...ingestion.transport.http import Result
    from .adapter import MonacoBet

    now = 1797157900.
    row = load("indoor")[1]
    page = {"id": "B", "esMatches": [row]}
    root = {"categories": [{"id": "B", "count": 1}, {"id": "D", "count": 1}]}
    labels = load("labels")

    def reject(catalogue, *pages):
        client = Mock()
        client.get.side_effect = [Result(True, 200, body, finished_at=now) for body in [labels, catalogue, *pages]]
        with _isolated_stops() as stop_file:
            adapter = MonacoBet(client, lambda: now, stop_file)
            adapter._run()
            batch, = adapter.collect()
            assert not batch.health.usable and batch.health.state == "invalid_payload"
            assert not adapter.ready(False) and not batch.coverage.complete
            assert client.get.call_count == 2 + len(pages)

    reject(root, dict(page, id="D"))
    reject(root, dict(page, esMatches=[dict(row, sport="D")]))
    reject(root, dict(page, esMatches=[row, row]))
    reject(root, page, [row], {"id": "D", "esMatches": [dict(row, sport="D")]})
    for count in (-1, True, False, 1.0, "1", None):
        reject({"categories": [{"id": "B", "count": 2}, {"id": "B", "count": count}]})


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
        from ...ingestion.transport.proxy import ResolvedProxy
        return PoliteHTTP("https://example.invalid", {}, INFO.key, session=session,
                          proxy=ResolvedProxy(INFO.key, True, host="proxy.invalid", port=3128),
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
        assert client.get.call_args.args[1]["matchIdsToken"].split(",") == ["12", "10", "11", "13"]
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
    for turn in range(2):
        client.get.return_value = Result(True, 200, [], finished_at=now)
        adapter._priority()
        adapter._priority()
        assert client.get.call_count == turn + 1
        ids = set(client.get.call_args.args[1]["matchIdsToken"].split(","))
        assert len(ids & hot) == (160 if turn == 0 else 33)
        assert len(ids) == 160
        if turn == 1:
            assert not seen.intersection(ids)
        seen.update(ids)
        now += 2
    assert hot <= seen
    adapter._priority()
    assert client.get.call_count == 2  # chýbajúce riadky nemajú potvrdenie, platí 5 s odstup
    now += 4
    adapter._priority()
    assert client.get.call_count == 3
    adapter.boosted.clear()
    adapter.boost([next(iter(ids & hot))])
    now += 2
    adapter._priority()
    assert client.get.call_count == 4
    seen.update(client.get.call_args.args[1]["matchIdsToken"].split(","))
    assert seen == adapter.items.keys()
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
    assert hit.markets["558:NULL"]["selection_confirmed_at"] == {"1": now}
    market = next(m for m in runner.store.sources()[0].fixtures[0].markets if m.id == "558:NULL")
    assert next(s for s in market.selections if s.id == "1").extra["confirmed_at"] == now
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


def test_combos_ranges_and_indoor_additions():
    """Overenie 12 combo trhov, 8 futbalových intervalov, V setov 1-5, H BTTS a negatívov (neúplné combo,
    zlý betCode caption, DualSoft 214_S preklep, .0/.25 čiary)."""
    now = time.time()
    labels = load("labels")
    detail = load("detail")
    detail["kickOffTime"] = int((now + 3600) * 1000)
    fx = mapping.fixture(detail, labels, now, True)
    by_id = {m.id: m for m in fx.markets}

    # 1. Futbalové kombá a kanonické poradie rolí (najmä bc=649: TOTALS pred BTTS)
    m650 = by_id["650:total=2.5"]
    assert engine_market("soccer", m650.semantics) == ("x:h2h&totals_2.5", None)
    assert {s.id: s.role for s in m650.selections} == {
        "359": "home+under", "360": "home+over", "50611": "draw+under",
        "50612": "draw+over", "361": "away+under", "362": "away+over",
    }
    m647 = by_id["647:NULL"]
    assert engine_market("soccer", m647.semantics) == ("x:h2h&btts", None)
    assert {s.id: s.role for s in m647.selections} == {
        "365": "home+yes", "282": "home+no", "512": "draw+yes",
        "513": "draw+no", "366": "away+yes", "283": "away+no",
    }
    m649 = by_id["649:total=2.5"]
    assert engine_market("soccer", m649.semantics) == ("x:totals_2.5&btts", None)
    assert {s.id: s.role for s in m649.selections} == {
        "50904": "over+yes", "50903": "under+yes", "51623": "over+no", "51622": "under+no",
    }
    assert engine_market("soccer", by_id["658:NULL"].semantics) == ("x:1h_h2h&h2h", None)
    assert engine_market("soccer", by_id["283:total=1.5"].semantics) == ("x:1h_h2h&1h_totals_1.5", None)
    assert engine_market("soccer", by_id["220:total=1.5"].semantics) == ("x:2h_h2h&2h_totals_1.5", None)
    assert engine_market("soccer", by_id["282:NULL"].semantics) == ("x:1h_h2h&1h_btts", None)
    assert engine_market("soccer", by_id["219:NULL"].semantics) == ("x:2h_h2h&2h_btts", None)

    # 873/874 s orezanými nemožnými kombináciami: presná zhoda počtu platných výberov (14/16/18 a 12/18)
    for sv, want_n in (("total=1.5", 14), ("total=2.5", 16), ("total=3.5", 18), ("total=4.5", 18)):
        m = by_id[f"873:{sv}"]
        assert m.semantics is not None and m.semantics.family == COMBO and len(m.selections) == want_n
        assert engine_market("soccer", m.semantics) == (f"x:1h_h2h&h2h&totals_{sv.split('=')[1]}", None)
    for sv, want_n in (("total=0.5", 12), ("total=1.5", 18), ("total=2.5", 18)):
        m = by_id[f"874:{sv}"]
        assert m.semantics is not None and m.semantics.family == COMBO and len(m.selections) == want_n
        assert engine_market("soccer", m.semantics) == (f"x:1h_h2h&h2h&1h_totals_{sv.split('=')[1]}", None)

    # 2. Futbalové intervaly (8 bc) vrátane regresie na DualSoft preklep 214_S (label hovorí „1. polčase“)
    for mid, want_key in (
        ("154:variant=sr:exact_goals:6+", "range"),
        ("156:variant=sr:exact_goals:3+", "home_range"),
        ("158:variant=sr:exact_goals:3+", "away_range"),
        ("532:variant=sr:exact_goals:3+", "1h_range"),
        ("540:variant=sr:exact_goals:2+", "2h_range"),
        ("224:NULL", "range"),
        ("228:NULL", "1h_range"),
        ("229:NULL", "2h_range"),
    ):
        m = by_id[mid]
        assert m.semantics is not None and m.semantics.family == RANGE, mid
        assert engine_market("soccer", m.semantics) == (want_key, None), mid
    m540 = by_id["540:variant=sr:exact_goals:2+"]
    assert {s.id: s.role for s in m540.selections} == {"269": "0:0", "270": "1:1", "214": "2:"}
    assert "1. polčase" in next(s.name for s in m540.selections if s.id == "214")
    # Mutácia cap na 214_S musí odmietnuť bc=540
    bad_cap_labels = json.loads(json.dumps(labels))
    bad_cap_labels["betPickMap"]["214_S"]["caption"] = "3+"
    assert {m.id: m for m in mapping.fixture(detail, bad_cap_labels, now, True).markets}[
        "540:variant=sr:exact_goals:2+"].semantics is None

    # Spoločný export presných gólov (154) a multigólov (224): bez duplicate_key, vyhráva vyšší kurz na 0:0
    store = OddsStore(clock=lambda: now)
    builder = BatchBuilder(BK, "prematch", lambda: now)
    assert store.apply(builder.build([Item.of(fx)], Health(True, "connected"))).status == APPLIED
    prices = testkit.prices(store, BK, False, now)["513778331"]
    assert prices["range"]["0:0"] == 33.48  # max(33.38 z bc=154, 33.48 z bc=224)
    assert prices["x:totals_2.5&btts"]["over+yes"] == 1.42
    # E2E arbitráž na combo (649) a intervale (2h_range)
    ev = bridge.export(store, BK, False, now)[0][0]
    riv_combo = testkit.rival(ev, "Rival", {"x:totals_2.5&btts": {"over+yes": 2.2}}, updated=now)
    assert any("x:totals_2.5&btts" in sb.key for sb in testkit.surebets([ev], [riv_combo]))

    # 3. Negatívy: neúplné combo (chýba 1 bunka) sa nesmie klasifikovať
    partial_650 = json.loads(json.dumps(detail))
    partial_650["betMap"]["359"].pop("total=2.5")
    assert {m.id: m for m in mapping.fixture(partial_650, labels, now, True).markets}[
        "650:total=2.5"].semantics is None
    partial_873 = json.loads(json.dumps(detail))
    partial_873["betMap"]["51226"].pop("total=1.5")
    assert {m.id: m for m in mapping.fixture(partial_873, labels, now, True).markets}[
        "873:total=1.5"].semantics is None
    partial_874 = json.loads(json.dumps(detail))
    partial_874["betMap"]["51299"].pop("total=0.5")
    assert {m.id: m for m in mapping.fixture(partial_874, labels, now, True).markets}[
        "874:total=0.5"].semantics is None
    # Negatív: .0 a .25 čiary na combe ostávajú odmietnuté
    for bad_sv in ("total=2.0", "total=2.25"):
        raw_bad = json.loads(json.dumps(detail))
        for tt in ("359", "360", "361", "362", "50611", "50612"):
            raw_bad["betMap"][tt][bad_sv] = dict(raw_bad["betMap"][tt].pop("total=2.5"), sv=bad_sv)
        assert {m.id: m for m in mapping.fixture(raw_bad, labels, now, True).markets}[
            f"650:{bad_sv}"].semantics is None

    # 4. Indoor: V bc=521 set1..set5, H bc=638, H bc=652, HB bc=653 + negatívy (zlý betCode caption, setnr=6)
    indoor = [dict(r, kickOffTime=int((now + 7200) * 1000)) for r in load("indoor")]
    h_fx, b_fx, hb_fx, v_fx = [mapping.fixture(r, labels, now, False) for r in indoor]
    h_by = {m.id: m for m in h_fx.markets}
    assert engine_market("icehockey", h_by["638:NULL"].semantics) == ("rt_btts", None)
    assert engine_market("icehockey", h_by["652:total=5.5"].semantics) == ("x:h2h_regtime&rt_totals_5.5", None)
    assert h_by["652:total=5.5"].name == "1x2 & total"
    hb_by = {m.id: m for m in hb_fx.markets}
    assert engine_market("handball", hb_by["653:total=62.5"].semantics) == ("x:h2h_regtime&rt_totals_62.5", None)
    assert hb_by["653:total=62.5"].name == "1x2 & total"
    v_by = {m.id: m for m in v_fx.markets}
    for n in range(1, 6):
        m = v_by[f"521:setnr={n}"]
        assert m.semantics == Semantics(WINNER, 2, f"set{n}", NOT_APPLICABLE)
        assert engine_market("volleyball", m.semantics) == (f"set{n}_h2h", None)
    # B bc=612 a 590 ostávajú bez sémantiky (chýbajú v labels.json)
    assert all(m.semantics is None for m in b_fx.markets if m.type_id in ("612", "590"))
    # Multi-betCode mutácia caption musí odmietnuť H bc=652 a S bc=228
    bad_multi = json.loads(json.dumps(labels))
    bad_multi["betMap"]["1894"]["caption"] = "Other"
    bad_multi["betMap"]["1932"]["caption"] = "Other"
    assert {m.id: m for m in mapping.fixture(indoor[0], bad_multi, now, False).markets}[
        "652:total=5.5"].semantics is None
    assert {m.id: m for m in mapping.fixture(detail, bad_multi, now, True).markets}[
        "228:NULL"].semantics is None
    # V bc=521 setnr=6 (mimo 1..5) sa odmietne
    v_bad = json.loads(json.dumps(indoor[3]))
    for tt in ("201044", "201045"):
        v_bad["betMap"][tt]["setnr=6"] = dict(v_bad["betMap"][tt]["setnr=1"], sv="setnr=6")
    assert {m.id: m for m in mapping.fixture(v_bad, labels, now, False).markets}["521:setnr=6"].semantics is None


def test_live_verified_basketball_hockey_and_tennis_rules():
    """Živé pasívne vzorky: basketbal OT handicap (146) + Q1-Q3 (bez Q4/2H), hokej P1-P3 (bez 353/354)
    a tenis (984/522/524/985/987/988/989/990/495) vrátane stráženia znamienka handicapu."""
    now = 1797158000.0
    base = {
        "id": 9001, "home": "Home", "away": "Away", "leagueName": "Test", "leagueId": 1,
        "status": 0, "blocked": False, "kickOffTime": int((now + 3600) * 1000),
        "tmstmp": int(now * 1000), "brMatchId": 12345, "sourceId": "BR_12345",
    }

    def synth_labels(sport, entries):
        bm, bpm = {}, {}
        for bc, cap, sels in entries:
            bm[str(bc)] = {"sport": sport, "caption": cap}
            for tt, bpc, label, sel_cap in sels:
                bpm[f"{tt}_{sport}"] = {
                    "betCode": bc, "tipTypeCode": tt, "tipTypeName": f"TT_{tt}",
                    "label": label, "caption": sel_cap,
                }
        return {"betMap": bm, "betPickMap": bpm}

    # 1. Basketbal: bc=146 (OT HC), Q1-Q3 (376/378/484/871/872), zamietnuté Q4 a 2H (bc=303)
    b_labels = synth_labels("B", [
        (146, "Handicap (incl. overtime)", [
            (50430, 354, "Handicap domáci $h vyhrá na základe handicapu", "1 {+hcp}"),
            (50431, 355, "Handicap hostia $a vyhrá na základe handicapu", "2 {-hcp}"),
        ]),
        (303, "2nd half - total", [
            (50986, 896, "Over/under drugo poluvreme - manje", "-"),
            (50988, 895, "Over/under drugo poluvreme - vise", "+"),
        ]),
        (376, "{!quarternr} quarter - 1x2", [
            (201170, 1110, "Domáci", "1"), (201171, 1111, "Remíza", "X"), (201172, 1112, "Hostia", "2"),
        ]),
        (378, "{!quarternr} quarter - total", [
            (201175, 1115, "{!quarternr} quarter - total_+ {total}", "+"),
            (201176, 1116, "{!quarternr} quarter - total_- {total}", "-"),
        ]),
        (484, "{!quarternr} quarter - draw no bet", [
            (201340, 1375, "Domáci", "1"), (201341, 1376, "Hostia", "2"),
        ]),
        (871, "{!quarternr} quarter - Home total", [
            (202963, 2538, "{!quarternr} quarter - Home total_+ {total}", "+"),
            (202964, 2539, "{!quarternr} quarter - Home total_- {total}", "-"),
        ]),
        (872, "{!quarternr} quarter - Away total", [
            (202965, 2540, "{!quarternr} quarter - Away total_+ {total}", "+"),
            (202966, 2541, "{!quarternr} quarter - Away total_- {total}", "-"),
        ]),
    ])
    b_raw = dict(base, sport="B", betMap={
        "50430": {"hcp=-19.5": {"bc": 146, "bpc": 354, "tt": 50430, "sv": "hcp=-19.5", "s": "U", "ov": 1.74},
                  "hcp=-19.0": {"bc": 146, "bpc": 354, "tt": 50430, "sv": "hcp=-19.0", "s": "U", "ov": 1.80}},
        "50431": {"hcp=-19.5": {"bc": 146, "bpc": 355, "tt": 50431, "sv": "hcp=-19.5", "s": "U", "ov": 1.98},
                  "hcp=-19.0": {"bc": 146, "bpc": 355, "tt": 50431, "sv": "hcp=-19.0", "s": "U", "ov": 1.90}},
        "50986": {"total=81.5": {"bc": 303, "bpc": 896, "tt": 50986, "sv": "total=81.5", "s": "U", "ov": 2.2}},
        "50988": {"total=81.5": {"bc": 303, "bpc": 895, "tt": 50988, "sv": "total=81.5", "s": "U", "ov": 1.6}},
        "201170": {"quarternr=3": {"bc": 376, "bpc": 1110, "tt": 201170, "sv": "quarternr=3", "s": "U", "ov": 1.29},
                   "quarternr=4": {"bc": 376, "bpc": 1110, "tt": 201170, "sv": "quarternr=4", "s": "U", "ov": 1.5}},
        "201171": {"quarternr=3": {"bc": 376, "bpc": 1111, "tt": 201171, "sv": "quarternr=3", "s": "U", "ov": 19.79},
                   "quarternr=4": {"bc": 376, "bpc": 1111, "tt": 201171, "sv": "quarternr=4", "s": "U", "ov": 18.0}},
        "201172": {"quarternr=3": {"bc": 376, "bpc": 1112, "tt": 201172, "sv": "quarternr=3", "s": "U", "ov": 3.52},
                   "quarternr=4": {"bc": 376, "bpc": 1112, "tt": 201172, "sv": "quarternr=4", "s": "U", "ov": 2.6}},
        "201175": {"quarternr=3,total=41.5": {"bc": 378, "bpc": 1115, "tt": 201175, "sv": "quarternr=3,total=41.5", "s": "U", "ov": 1.77}},
        "201176": {"quarternr=3,total=41.5": {"bc": 378, "bpc": 1116, "tt": 201176, "sv": "quarternr=3,total=41.5", "s": "U", "ov": 1.94}},
        "201340": {"quarternr=3": {"bc": 484, "bpc": 1375, "tt": 201340, "sv": "quarternr=3", "s": "U", "ov": 1.24}},
        "201341": {"quarternr=3": {"bc": 484, "bpc": 1376, "tt": 201341, "sv": "quarternr=3", "s": "U", "ov": 3.3}},
        "202963": {"quarternr=1,total=27.5": {"bc": 871, "bpc": 2538, "tt": 202963, "sv": "quarternr=1,total=27.5", "s": "U", "ov": 2.57}},
        "202964": {"quarternr=1,total=27.5": {"bc": 871, "bpc": 2539, "tt": 202964, "sv": "quarternr=1,total=27.5", "s": "U", "ov": 1.43}},
        "202965": {"quarternr=1,total=17.5": {"bc": 872, "bpc": 2540, "tt": 202965, "sv": "quarternr=1,total=17.5", "s": "U", "ov": 1.36}},
        "202966": {"quarternr=1,total=17.5": {"bc": 872, "bpc": 2541, "tt": 202966, "sv": "quarternr=1,total=17.5", "s": "U", "ov": 2.82}},
    })
    b_by = {m.id: m for m in mapping.fixture(b_raw, b_labels, now, True).markets}
    assert b_by["146:hcp=-19.5"].semantics == Semantics(HANDICAP, 2, MATCH, OVERTIME, "points", line=-19.5)
    assert engine_market("basketball", b_by["146:hcp=-19.5"].semantics) == ("pts_ah_-19.5", None)
    assert b_by["146:hcp=-19.0"].semantics is None  # celá čiara zamietnutá
    assert b_by["303:total=81.5"].semantics is None  # 2. polčas basketbalu zámerne neklasifikovaný
    assert b_by["376:quarternr=4"].semantics is None  # Q4 zámerne neklasifikovaná (OT nejednoznačnosť)
    assert engine_market("basketball", b_by["376:quarternr=3"].semantics) == ("q3_h2h", None)
    assert engine_market("basketball", b_by["378:quarternr=3,total=41.5"].semantics) == ("q3_pts_totals_41.5", None)
    assert engine_market("basketball", b_by["484:quarternr=3"].semantics) == ("q3_dnb", None)
    assert engine_market("basketball", b_by["871:quarternr=1,total=27.5"].semantics) == ("home_q1_pts_totals_27.5", None)
    assert engine_market("basketball", b_by["872:quarternr=1,total=17.5"].semantics) == ("away_q1_pts_totals_17.5", None)
    # Znamienková poistka: prevrátené {-hcp} na domácom výbere odmietne bc=146
    bad_sign = json.loads(json.dumps(b_labels))
    bad_sign["betPickMap"]["50430_B"]["caption"] = "1 {-hcp}"
    assert {m.id: m for m in mapping.fixture(b_raw, bad_sign, now, True).markets}["146:hcp=-19.5"].semantics is None

    # 2. Hokej: P1-P3 team totals (812/813), OT+pen (353/354) ostávajú neklasifikované
    h_labels = synth_labels("H", [
        (812, "{!periodnr} period - Home total", [
            (202484, 2379, "Celkový počet gólov $h v danej tretine bude vyšší ako stanovená hranica", "+"),
            (202485, 2380, "Celkový počet gólov $h v danej tretine bude nižší ako stanovená hranica", "-"),
        ]),
        (813, "{!periodnr} period - Away total", [
            (202486, 2381, "Celkový počet gólov $a v danej tretine bude vyšší ako stanovená hranica", "+"),
            (202487, 2382, "Celkový počet gólov $a v danej tretine bude nižší ako stanovená hranica", "-"),
        ]),
        (353, "Home total (incl. overtime and penalties)", [
            (202290, 1048, "$h dá viac gólov ako ponúknutý limit (vrátane predĺženia a samostatných nájazdov)", "+"),
            (202291, 1049, "$h dá menej gólov ako ponúknutý limit (vrátane predĺženia a samostatných nájazdov)", "-"),
        ]),
    ])
    h_raw = dict(base, sport="H", betMap={
        "202484": {"periodnr=2,total=2.5": {"bc": 812, "bpc": 2379, "tt": 202484, "sv": "periodnr=2,total=2.5", "s": "U", "ov": 5.81}},
        "202485": {"periodnr=2,total=2.5": {"bc": 812, "bpc": 2380, "tt": 202485, "sv": "periodnr=2,total=2.5", "s": "U", "ov": 1.1}},
        "202486": {"periodnr=2,total=2.5": {"bc": 813, "bpc": 2381, "tt": 202486, "sv": "periodnr=2,total=2.5", "s": "U", "ov": 9.22}},
        "202487": {"periodnr=2,total=2.5": {"bc": 813, "bpc": 2382, "tt": 202487, "sv": "periodnr=2,total=2.5", "s": "U", "ov": 1.03}},
        "202290": {"total=0.5": {"bc": 353, "bpc": 1048, "tt": 202290, "sv": "total=0.5", "s": "U", "ov": 1.01}},
        "202291": {"total=0.5": {"bc": 353, "bpc": 1049, "tt": 202291, "sv": "total=0.5", "s": "U", "ov": 11.26}},
    })
    h_by = {m.id: m for m in mapping.fixture(h_raw, h_labels, now, True).markets}
    assert engine_market("icehockey", h_by["812:periodnr=2,total=2.5"].semantics) == ("home_p2_totals_2.5", None)
    assert engine_market("icehockey", h_by["813:periodnr=2,total=2.5"].semantics) == ("away_p2_totals_2.5", None)
    assert h_by["353:total=0.5"].semantics is None

    # 3. Tenis: všetkých 9 engine trhov (984, 522, 524, 985, 987, 988, 989, 990, 495)
    t_labels = synth_labels("T", [
        (984, "12", [(1, 2971, "$h vyhráva", "1"), (3, 2972, "$a vyhráva", "2")]),
        (522, "{!setnr} set - winner", [(201046, 1457, "$h vyhráva set", "1"), (201047, 1458, "$a vyhráva set", "2")]),
        (524, "{!setnr} set - total games", [
            (201050, 1461, "Set bude obsahovať viac gemov, ako je ponúkaný limit", "+"),
            (201051, 1462, "Set bude obsahovať menej gemov, ako je ponúkaný limit", "-"),
        ]),
        (985, "Game handicap", [(251, 2973, "$h gem handicap", "1"), (253, 2974, "$a gem handicap", "2")]),
        (987, "Set handicap", [
            (50538, 2977, "$h vyhráva zápas s handicapom", "1"),
            (50539, 2978, "$a vyhráva zápas s handicapom", "2"),
        ]),
        (988, "Total games", [
            (256, 2979, "Celkový počet gemov v zápase bude vyšší ako ponúkaný limit", "+"),
            (254, 2980, "Celkový počet gemov v zápase bude menší ako ponúkaný limit", "-"),
        ]),
        (989, "Home total games", [
            (50941, 2981, "$h vyhrá viac gemov, ako je ponúkaný limit", "+"),
            (50940, 2982, "$h vyhrá menej gemov, ako je ponúkaný limit", "-"),
        ]),
        (990, "Away total games", [
            (50943, 2983, "$a vyhrá viac gemov, ako je ponúkaný limit", "+"),
            (50942, 2984, "$a vyhrá menej gemov, ako je ponúkaný limit", "-"),
        ]),
        (495, "Total sets", [
            (51448, 1397, "bude viac sád, ako je ponúkaný limit", "+"),
            (51447, 1398, "bude menej sád, ako je ponúkaný limit", "-"),
        ]),
        (518, "Odd/even games", [
            (604, 1448, "odohrá sa párny počet gemov", "Párny"),
            (605, 1447, "odohrá sa nepárny počet gemov", "Nepárny"),
        ]),
    ])
    t_raw = dict(base, sport="T", betMap={
        "1": {"NULL": {"bc": 984, "bpc": 2971, "tt": 1, "sv": "NULL", "s": "U", "ov": 6.4}},
        "3": {"NULL": {"bc": 984, "bpc": 2972, "tt": 3, "sv": "NULL", "s": "U", "ov": 1.08}},
        "201046": {"setnr=1": {"bc": 522, "bpc": 1457, "tt": 201046, "sv": "setnr=1", "s": "U", "ov": 4.51}},
        "201047": {"setnr=1": {"bc": 522, "bpc": 1458, "tt": 201047, "sv": "setnr=1", "s": "U", "ov": 1.16}},
        "201050": {"setnr=1,total=8.5": {"bc": 524, "bpc": 1461, "tt": 201050, "sv": "setnr=1,total=8.5", "s": "U", "ov": 1.76}},
        "201051": {"setnr=1,total=8.5": {"bc": 524, "bpc": 1462, "tt": 201051, "sv": "setnr=1,total=8.5", "s": "U", "ov": 1.95}},
        "251": {"hcp=5.5": {"bc": 985, "bpc": 2973, "tt": 251, "sv": "hcp=5.5", "s": "U", "ov": 2.07}},
        "253": {"hcp=5.5": {"bc": 985, "bpc": 2974, "tt": 253, "sv": "hcp=5.5", "s": "U", "ov": 1.68}},
        "50538": {"hcp=-1.5": {"bc": 987, "bpc": 2977, "tt": 50538, "sv": "hcp=-1.5", "s": "U", "ov": 9.4}},
        "50539": {"hcp=-1.5": {"bc": 987, "bpc": 2978, "tt": 50539, "sv": "hcp=-1.5", "s": "U", "ov": 1.03}},
        "256": {"total=17.5": {"bc": 988, "bpc": 2979, "tt": 256, "sv": "total=17.5", "s": "U", "ov": 1.74}},
        "254": {"total=17.5": {"bc": 988, "bpc": 2980, "tt": 254, "sv": "total=17.5", "s": "U", "ov": 1.98}},
        "50941": {"total=6.5": {"bc": 989, "bpc": 2981, "tt": 50941, "sv": "total=6.5", "s": "U", "ov": 2.02}},
        "50940": {"total=6.5": {"bc": 989, "bpc": 2982, "tt": 50940, "sv": "total=6.5", "s": "U", "ov": 1.71}},
        "50943": {"total=12.5": {"bc": 990, "bpc": 2983, "tt": 50943, "sv": "total=12.5", "s": "U", "ov": 2.52}},
        "50942": {"total=12.5": {"bc": 990, "bpc": 2984, "tt": 50942, "sv": "total=12.5", "s": "U", "ov": 1.47}},
        "51448": {"total=2.5": {"bc": 495, "bpc": 1397, "tt": 51448, "sv": "total=2.5", "s": "U", "ov": 3.64}},
        "51447": {"total=2.5": {"bc": 495, "bpc": 1398, "tt": 51447, "sv": "total=2.5", "s": "U", "ov": 1.23}},
        "604": {"NULL": {"bc": 518, "bpc": 1448, "tt": 604, "sv": "NULL", "s": "U", "ov": 1.84}},
        "605": {"NULL": {"bc": 518, "bpc": 1447, "tt": 605, "sv": "NULL", "s": "U", "ov": 1.87}},
    })
    t_by = {m.id: m for m in mapping.fixture(t_raw, t_labels, now, True).markets}
    for mid, want_key in (
        ("984:NULL", "h2h"),
        ("522:setnr=1", "set1_h2h"),
        ("524:setnr=1,total=8.5", "set1_games_totals_8.5"),
        ("985:hcp=5.5", "games_ah_+5.5"),
        ("987:hcp=-1.5", "sets_ah_-1.5"),
        ("988:total=17.5", "games_totals_17.5"),
        ("989:total=6.5", "home_games_totals_6.5"),
        ("990:total=12.5", "away_games_totals_12.5"),
        ("495:total=2.5", "sets_totals_2.5"),
        ("518:NULL", "games_oddeven"),
    ):
        assert engine_market("tennis", t_by[mid].semantics) == (want_key, None), mid
    assert {s.id: s.role for s in t_by["518:NULL"].selections} == {"604": "even", "605": "odd"}
    # Mutácia polarity na tenise bc=518 musí zamietnuť klasifikáciu
    bad_t518 = json.loads(json.dumps(t_labels))
    bad_t518["betPickMap"]["604_T"]["label"] = "odohrá sa nepárny počet gemov"
    assert {m.id: m for m in mapping.fixture(t_raw, bad_t518, now, True).markets}["518:NULL"].semantics is None
    # Tenis games_oddeven musí ostať unverified v settlement_tiers
    m518 = t_by["518:NULL"]
    assert settlement_tiers("tennis", "games_oddeven", [
        {"bookmaker": BK, "outcome": "even", "type_id": m518.type_id, "market_name": m518.name,
         "selection_name": "odohrá sa párny počet gemov", "semantics": m518.semantics, "home": "Home", "away": "Away"},
        {"bookmaker": "Rival", "outcome": "odd", "type_id": "oe", "market_name": "Odd/even",
         "selection_name": "Odd", "semantics": m518.semantics, "home": "Home", "away": "Away"},
    ])["completed"] == "unverified"


def test_oddeven_and_soccer_corners():
    """Overenie 5× gólového Pár/Nepár (625/274/306/632/634), 14× futbalových rohov (1192/1193/1194/1200/
    1195/1205/1188/1196/534..537/1203..1204), polarity Párny=even/Nepárny=odd, izolácie rohov od gólov,
    vylúčenia kariet (1164..1187) a posledného rohu (1190/1198), a unverified settlement_tiers."""
    now = time.time()
    labels = load("labels")
    detail = load("detail")
    detail["kickOffTime"] = int((now + 3600) * 1000)
    fx = mapping.fixture(detail, labels, now, True)
    by_id = {m.id: m for m in fx.markets}

    # 1. Gólový Pár/Nepár: presná polarita Párny -> "even", Nepárny -> "odd"
    oe_cases = (
        ("625:NULL", "oddeven", MATCH, None, "231", "232"),
        ("274:NULL", "1h_oddeven", "half1", None, "50051", "50052"),
        ("306:NULL", "2h_oddeven", "half2", None, "50200", "50201"),
        ("632:NULL", "home_oddeven", MATCH, "home", "486", "487"),
        ("634:NULL", "away_oddeven", MATCH, "away", "488", "489"),
    )
    for mid, want_key, period, side, even_tt, odd_tt in oe_cases:
        m = by_id[mid]
        assert m.semantics == Semantics(ODD_EVEN, 2, period, REGULATION, "goals", side=side), (mid, m.semantics)
        assert engine_market("soccer", m.semantics) == (want_key, None), mid
        assert {s.id: s.role for s in m.selections} == {even_tt: "even", odd_tt: "odd"}, mid

    # 2. Futbalové rohy (unit="corners", iba riadny čas)
    for sv in ("total=8.5", "total=9.5", "total=10.5", "total=11.5", "total=12.5"):
        m = by_id[f"1192:{sv}"]
        line = float(sv.split("=")[1])
        assert m.semantics == Semantics(TOTALS, 2, MATCH, REGULATION, "corners", line=line)
        assert engine_market("soccer", m.semantics) == (f"corners_totals_{line:.1f}", None)
        assert {s.id: s.role for s in m.selections} == {"51667": "over", "51666": "under"}
    for sv in ("total=3.5", "total=4.5"):
        m = by_id[f"1193:{sv}"]
        line = float(sv.split("=")[1])
        assert m.semantics == Semantics(TOTALS, 2, MATCH, REGULATION, "corners", line=line, side="home")
        assert engine_market("soccer", m.semantics) == (f"home_corners_totals_{line:.1f}", None)
        assert {s.id: s.role for s in m.selections} == {"50073": "over", "50072": "under"}
    m1194 = by_id["1194:total=6.5"]
    assert engine_market("soccer", m1194.semantics) == ("away_corners_totals_6.5", None)
    assert {s.id: s.role for s in m1194.selections} == {"50075": "over", "50074": "under"}
    for sv in ("total=3.5", "total=4.5", "total=5.5", "total=6.5"):
        m = by_id[f"1200:{sv}"]
        line = float(sv.split("=")[1])
        assert m.semantics == Semantics(TOTALS, 2, "half1", REGULATION, "corners", line=line)
        assert engine_market("soccer", m.semantics) == (f"1h_corners_totals_{line:.1f}", None)
        assert {s.id: s.role for s in m.selections} == {"51669": "over", "51668": "under"}

    # Rohy Pár/Nepár (zápas + 1H)
    assert engine_market("soccer", by_id["1195:NULL"].semantics) == ("corners_oddeven", None)
    assert {s.id: s.role for s in by_id["1195:NULL"].selections} == {"51108": "even", "51109": "odd"}
    assert engine_market("soccer", by_id["1205:NULL"].semantics) == ("1h_corners_oddeven", None)
    assert {s.id: s.role for s in by_id["1205:NULL"].selections} == {"51110": "even", "51111": "odd"}

    # Rohy 1X2 = 3-cestný EH 0.0 (zápas + 1H)
    assert by_id["1188:NULL"].semantics == Semantics(HANDICAP, 3, MATCH, REGULATION, "corners", line=0.0)
    assert engine_market("soccer", by_id["1188:NULL"].semantics) == ("corners_eh_0.0", None)
    assert {s.id: s.role for s in by_id["1188:NULL"].selections} == {"51102": "home", "51103": "draw", "51104": "away"}
    assert by_id["1196:NULL"].semantics == Semantics(HANDICAP, 3, "half1", REGULATION, "corners", line=0.0)
    assert engine_market("soccer", by_id["1196:NULL"].semantics) == ("1h_corners_eh_0.0", None)
    assert {s.id: s.role for s in by_id["1196:NULL"].selections} == {"51105": "home", "51106": "draw", "51107": "away"}

    # Rohy rozpätia / presný počet (6 bc)
    for mid, want_key, want_roles in (
        ("534:variant=sr:point_range:12+", "corners_range", {"52902": "0:8", "52903": "9:11", "52904": "12:"}),
        ("535:variant=sr:point_range:7+", "home_corners_range",
         {"51118": "0:2", "51119": "3:4", "51120": "5:6", "51121": "7:"}),
        ("536:variant=sr:point_range:7+", "away_corners_range",
         {"51122": "0:2", "51123": "3:4", "51124": "5:6", "51125": "7:"}),
        ("537:variant=sr:point_range:7+_2", "1h_corners_range", {"52905": "0:4", "52906": "5:6", "52907": "7:"}),
        ("1203:NULL", "home_1h_corners_range", {"51126": "0:1", "51127": "2:2", "51128": "3:3", "51129": "4:"}),
        ("1204:NULL", "away_1h_corners_range", {"51130": "0:1", "51131": "2:2", "51132": "3:3", "51133": "4:"}),
    ):
        m = by_id[mid]
        assert m.semantics is not None and m.semantics.family == RANGE and m.semantics.unit == "corners", mid
        assert engine_market("soccer", m.semantics) == (want_key, None), mid
        assert {s.id: s.role for s in m.selections} == want_roles, mid

    # 3. Karty/bookings (1164..1187) a posledný roh (1190/1198) NESMÚ byť nikdy klasifikované
    for forbidden_bc in ("1164", "1167", "1170", "1171", "1172", "1173", "1174", "1175", "1176",
                         "1183", "1184", "1185", "1186", "1187", "1190", "1198"):
        ms = [m for m in fx.markets if m.type_id == forbidden_bc]
        assert ms and all(m.semantics is None for m in ms), forbidden_bc

    # 4. Mutácie a negatívy: obrátený popis polarity, celé/štvrťové/priveľké čiary rohov, neznámy sv/variant
    bad_pol = json.loads(json.dumps(labels))
    bad_pol["betPickMap"]["231_S"]["caption"] = "Nepárny"
    bad_pol["betPickMap"]["51108_S"]["caption"] = "Nepárny"
    bad_pol_by = {m.id: m for m in mapping.fixture(detail, bad_pol, now, True).markets}
    assert bad_pol_by["625:NULL"].semantics is None and bad_pol_by["1195:NULL"].semantics is None

    for bad_sv in ("total=9.0", "total=9.25", "total=40.5"):
        raw_c = json.loads(json.dumps(detail))
        for tt in ("51666", "51667"):
            raw_c["betMap"][tt][bad_sv] = dict(raw_c["betMap"][tt]["total=9.5"], sv=bad_sv)
        assert {m.id: m for m in mapping.fixture(raw_c, labels, now, True).markets}[f"1192:{bad_sv}"].semantics is None

    raw_eh = json.loads(json.dumps(detail))
    for tt in ("51102", "51103", "51104"):
        raw_eh["betMap"][tt]["hcp=0:1"] = dict(raw_eh["betMap"][tt].pop("NULL"), sv="hcp=0:1")
    assert {m.id: m for m in mapping.fixture(raw_eh, labels, now, True).markets}["1188:hcp=0:1"].semantics is None

    raw_rng = json.loads(json.dumps(detail))
    for tt in ("52902", "52903", "52904"):
        raw_rng["betMap"][tt]["variant=sr:point_range:15+"] = dict(
            raw_rng["betMap"][tt].pop("variant=sr:point_range:12+"), sv="variant=sr:point_range:15+")
    assert {m.id: m for m in mapping.fixture(raw_rng, labels, now, True).markets}[
        "534:variant=sr:point_range:15+"].semantics is None

    # 5. E2E export, pozitívne arbitráže a striktná izolácia rohov od gólov / periód / strán
    store = OddsStore(clock=lambda: now)
    builder = BatchBuilder(BK, "prematch", lambda: now)
    assert store.apply(builder.build([Item.of(fx)], Health(True, "connected"))).status == APPLIED
    prices = testkit.prices(store, BK, False, now)["513778331"]
    assert prices["oddeven"] == {"even": 1.82, "odd": 1.92}
    assert prices["corners_totals_10.5"] == {"over": 1.9, "under": 1.84}
    assert prices["corners_oddeven"] == {"even": 1.86, "odd": 1.85}
    assert prices["corners_eh_0.0"] == {"home": 3.29, "draw": 9.65, "away": 1.49}
    assert "home_corners_totals_3.5" not in prices  # zamknuté s=L v detail.json
    assert "1h_corners_totals_6.5" not in prices    # zamknuté s=L v detail.json

    ev = bridge.export(store, BK, False, now)[0][0]
    for key, r_out in (
        ("oddeven", {"odd": 2.4}),
        ("corners_totals_10.5", {"under": 2.4}),
        ("corners_oddeven", {"odd": 2.4}),
        ("corners_eh_0.0", {"away": 3.5}),
    ):
        found = testkit.surebets([ev], [testkit.rival(ev, "Rival", {key: r_out}, updated=now)])
        assert any(sb.market == key for sb in found), (key, found)

    # Rohy sa NESMÚ nikdy krížovo spárovať s gólmi, ani 1H s celým zápasom, ani tím s celým zápasom
    for trap_key, trap_outs in (
        ("totals_10.5", {"under": 9.0}),        # Monaco nemá goals totals_10.5; nesmie sa spárovať s corners_totals_10.5
        ("totals_8.5", {"under": 9.0}),         # nesmie sa spárovať s corners_totals_8.5 ani corners_range 0:8
        ("corners_totals_2.5", {"under": 9.0}), # nesmie sa spárovať s goals totals_2.5
    ):
        found_trap = testkit.surebets([ev], [testkit.rival(ev, "Rival", {trap_key: trap_outs}, updated=now)])
        assert not any("corners" in sb.market and ("totals_2.5" in sb.market or "totals_8.5" in sb.market
                                                   or "totals_10.5" in sb.market)
                       and not sb.market.startswith("corners_") for sb in found_trap), (trap_key, found_trap)
    # Izolovaný test gólový oddeven vs rohový oddeven: rival má len corners_oddeven, Monaco orezané na goals oddeven
    raw_oe_only = json.loads(json.dumps(detail))
    raw_oe_only["betMap"] = {k: raw_oe_only["betMap"][k] for k in ("231", "232")}
    store_iso = OddsStore(clock=lambda: now)
    assert store_iso.apply(BatchBuilder(BK, "prematch", lambda: now).build(
        [Item.of(mapping.fixture(raw_oe_only, labels, now, True))], Health(True, "connected"))).status == APPLIED
    ev_oe = bridge.export(store_iso, BK, False, now)[0][0]
    assert not testkit.surebets([ev_oe], [testkit.rival(ev_oe, "Rival", {"corners_oddeven": {"odd": 5.0, "even": 5.0}},
                                                        updated=now)])
    assert not testkit.surebets([ev_oe], [testkit.rival(ev_oe, "Rival", {"1h_oddeven": {"odd": 5.0, "even": 5.0}},
                                                        updated=now)])
    assert not testkit.surebets([ev_oe], [testkit.rival(ev_oe, "Rival", {"home_oddeven": {"odd": 5.0, "even": 5.0}},
                                                        updated=now)])
    # Izolovaný test rohy totals vs góly totals: Monaco má len corners_totals_9.5, rival má totals_9.5 / 1h_corners_totals_9.5
    raw_cr_only = json.loads(json.dumps(detail))
    raw_cr_only["betMap"] = {k: {"total=9.5": raw_cr_only["betMap"][k]["total=9.5"]} for k in ("51666", "51667")}
    store_cr = OddsStore(clock=lambda: now)
    assert store_cr.apply(BatchBuilder(BK, "prematch", lambda: now).build(
        [Item.of(mapping.fixture(raw_cr_only, labels, now, True))], Health(True, "connected"))).status == APPLIED
    ev_cr = bridge.export(store_cr, BK, False, now)[0][0]
    assert not testkit.surebets([ev_cr], [testkit.rival(ev_cr, "Rival", {"totals_9.5": {"over": 5.0, "under": 5.0}},
                                                        updated=now)])
    assert not testkit.surebets([ev_cr], [testkit.rival(ev_cr, "Rival", {"1h_corners_totals_9.5": {"over": 5.0, "under": 5.0}},
                                                        updated=now)])

    # 6. Všetky nové odd_even a corners trhy musia ostať completed='unverified' v settlement_tiers
    tier_checks = (
        ("625:NULL", "oddeven", ("even", "odd")),
        ("274:NULL", "1h_oddeven", ("even", "odd")),
        ("306:NULL", "2h_oddeven", ("even", "odd")),
        ("632:NULL", "home_oddeven", ("even", "odd")),
        ("634:NULL", "away_oddeven", ("even", "odd")),
        ("1192:total=10.5", "corners_totals_10.5", ("over", "under")),
        ("1193:total=4.5", "home_corners_totals_4.5", ("over", "under")),
        ("1194:total=6.5", "away_corners_totals_6.5", ("over", "under")),
        ("1200:total=4.5", "1h_corners_totals_4.5", ("over", "under")),
        ("1195:NULL", "corners_oddeven", ("even", "odd")),
        ("1205:NULL", "1h_corners_oddeven", ("even", "odd")),
        ("1188:NULL", "corners_eh_0.0", ("home", "draw", "away")),
        ("1196:NULL", "1h_corners_eh_0.0", ("home", "draw", "away")),
        ("534:variant=sr:point_range:12+", "corners_range", ("0:8", "9:11", "12:")),
    )
    for mid, mkey, roles in tier_checks:
        m = by_id[mid]
        legs = []
        for idx, role in enumerate(roles):
            sel = next(s for s in m.selections if s.role == role)
            legs.append({
                "bookmaker": BK if idx == 0 else "FortunaSK",
                "outcome": role, "type_id": m.type_id, "market_name": m.name,
                "selection_name": sel.name, "semantics": m.semantics,
                "home": fx.home, "away": fx.away,
            })
        assert settlement_tiers("soccer", mkey, legs)["completed"] == "unverified", (mid, mkey)


def test_selection_observation_evidence():
    """Selection.extra['confirmed_at'] = čas prijatia surovej odpovede (at) pre natívne OPEN bunky s platným
    kurzom; pozastavené a neplatné bunky bez stampu; surová odpoveď sa mappingom nemodifikuje."""
    from ...ingestion.contract import OPEN
    at = 1797157795.984
    raw = load("detail")
    fx = mapping.fixture(raw, load("labels"), at, True)
    stamped = unstamped = 0
    for m in fx.markets:
        for s in m.selections:
            if s.status == OPEN and s.price is not None:
                assert s.extra["confirmed_at"] == at, (m.id, s.id)
                stamped += 1
            else:
                assert "confirmed_at" not in s.extra, (m.id, s.id)
                unstamped += 1
    assert stamped > 0 and unstamped > 0
    # Surové bunky odpovede nesmú dostať stamp (adaptér ňou porovnáva tokeny riadkov).
    for variants in raw["betMap"].values():
        for cell in variants.values():
            assert "confirmed_at" not in cell
    # OPEN bunka s neplatným kurzom: price None a žiadny stamp.
    broken = load("detail")
    for variants in broken["betMap"].values():
        for cell in variants.values():
            if cell.get("s") == "U":
                cell["ov"] = 1.0
    bfx = mapping.fixture(broken, load("labels"), at, True)
    open_sels = [s for m in bfx.markets for s in m.selections if s.status == OPEN]
    assert open_sels and all(s.price is None and "confirmed_at" not in s.extra for s in open_sels)
    # Overview cesta nesie vlastný čas prijatia.
    ov_at = 1797157703.093
    ov = mapping.fixture(load("overview")[0], load("labels"), ov_at, False)
    ov_open = [s for m in ov.markets for s in m.selections if s.status == OPEN and s.price is not None]
    assert ov_open and all(s.extra["confirmed_at"] == ov_at for s in ov_open)


def run():
    test_off_blocks_runner()
    test_prematch_resync_preserves_stop()
    test_selection_observation_evidence()
    test_proxy_public_state()
    test_proxy_failure_diagnostics()
    test_recorded()
    test_football_classification()
    test_combos_ranges_and_indoor_additions()
    test_live_verified_basketball_hockey_and_tennis_rules()
    test_oddeven_and_soccer_corners()
    test_refs()
    test_indoor()
    test_arbitrage()
    test_poll()
    test_split_categories()
    test_invalid_sport_pages()
    test_backoff()
    test_priority()
    test_absent_rotation()
    test_background_omission()
    test_refresh_proof()
    test_fuzz_mapping_regressions()


if __name__ == "__main__":
    run()
