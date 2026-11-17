"""Deterministické offline testy `ValidationSource` – žiadna sieť, žiadne reálne čakanie.

Spustenie (rodič): python -c "from surebet.fortuna_validation.tests_source import run; run()"

Testy pokrývajú: golden počty HAR snapshotov (1706/2796 a pod.), JSON-serializovateľnosť
všetkých bundlov, defensive kopírovanie, referencie, normalizačnú mapu, coverage/stale metriky
a ohraničený online beh (budget, limiter, sample cap, stop na 403/429, reserve pre referencie).
"""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

from ..fortuna import api
from ..fortuna.live import LiveSync, PREFIX_MARKET
from ..fortuna.parse import parse_fixture, parse_markets, parse_tournament
from ..fortuna.prematch import DETAIL_PATH, MATCHES_PATH, SPORTS_PATH, TOURNAMENTS_PATH
from .source import MAX_MATCHES, MAX_REQUESTS, MAX_RPS, ValidationSource

BASE = api.BASE
T0 = 1794481000.0
FID = "ufo:mtch:t-1"

TMP_DIRS: list[Path] = []


def _storage() -> Path:
    p = Path(tempfile.mkdtemp(prefix="surebet-fv-test-"))
    TMP_DIRS.append(p)
    return p


class Clock:
    def __init__(self, t: float = T0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def tick(self, dt: float = 1.0) -> None:
        self.t += float(dt)


def _fake_sleep(clock: Clock):
    return lambda dt: clock.tick(dt)


class _Raw:
    def tell(self) -> int:
        return 0


class _Resp:
    """Minimálna napodobenina requests.Response pre FortunaHTTP (streamované čítanie)."""

    def __init__(self, status: int, body=None, headers=None):
        self.status_code = int(status)
        self._body = body
        self.headers = dict(headers or {})
        self.raw = _Raw()

    def iter_content(self, chunk: int):
        data = b"" if self._body is None else json.dumps(self._body, ensure_ascii=False).encode()
        for i in range(0, len(data), chunk):
            yield data[i:i + chunk]

    def close(self) -> None:
        pass

    def json(self):
        return self._body


class FakeSession:
    """Falošná offer API podľa ciest; hodnota payloadu: JSON = 200, int = status, (status, headers)."""

    def __init__(self, routes: dict | None = None, clock: Clock | None = None, tick: float = 0.05):
        self.routes = dict(routes or {})
        self.clock = clock
        self.tick = float(tick)
        self.headers: dict = {}
        self.calls: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def paths(self) -> list[str]:
        with self._lock:
            return [p for p, _ in self.calls]

    def get(self, url: str, params=None, timeout=None, stream=False):
        path = url[len(BASE):] if url.startswith(BASE) else url
        with self._lock:
            self.calls.append((path, dict(params or {})))
        if self.clock is not None and self.tick:
            self.clock.tick(self.tick)
        payload = self.routes.get(path)
        if callable(payload):
            payload = payload(params or {})
        if isinstance(payload, tuple):
            return _Resp(payload[0], None, payload[1])
        if isinstance(payload, int):
            return _Resp(payload)
        if payload is None:
            return _Resp(404, {"error": f"unknown path {path}"})
        return _Resp(200, payload)

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ syntetické offer API

def _sport(sid: str, name: str, count: int) -> dict:
    return {"id": sid, "name": name, "type": "unknown", "seoName": name.lower(), "order": 1,
            "fixturesCount": count, "features": ["MATCHES"], "filters": [["MATCHES"]]}


def _tournament(tid: str, sid: str, name: str, count: int, cat: str = "ufo:ctgr:0w-08") -> dict:
    return {"id": tid, "sportId": sid, "categoryId": cat, "name": name, "fixturesCount": count,
            "features": ["MATCHES"], "seoName": name.lower().replace(" ", "-"), "filters": [["MATCHES"]]}


def _fixture(fid: str, tid: str, name: str, start: float | None = None) -> dict:
    return {"id": fid, "sportId": "ufo:sprt:0w", "categoryId": "ufo:ctgr:0w-08", "tournamentId": tid,
            "kind": "PREMATCH", "name": name, "startDatetime": int((start or (T0 + 3600)) * 1000),
            "hasMarkets": True, "totalMarketCount": 2, "sportSeoName": "hokej",
            "categorySeoName": "c", "tournamentSeoName": "tl", "seoName": name.lower().replace(" ", "-"),
            "features": ["MATCHES"], "marketTypeIds": [], "sportradarIds": [],
            "participants": [{"id": "p1", "name": "A", "type": "HOME"},
                             {"id": "p2", "name": "B", "type": "AWAY"}],
            "status": "ACTIVE"}


def _market(fid: str, mid: str, name: str, outcomes: tuple[str, ...], odds: tuple[float, ...],
            mtid: str = "ufo:mtyp:0w-0d", kind: str = "PREMATCH") -> dict:
    return {"id": mid, "fixtureId": fid, "marketTypeId": mtid, "marketTypeName": name, "name": name,
            "kind": kind, "variant": "STANDARD", "specifiers": None, "syntheticGroupKey": None,
            "order": 1, "overview": True,
            "outcomes": [{"id": f"{mid}-{i}", "marketId": mid, "name": n, "longName": n, "odds": o,
                          "previousOdds": None, "order": {"rowOrder": i, "columnOrder": 0},
                          "displayType": "OPEN", "specifiers": None}
                         for i, (n, o) in enumerate(zip(outcomes, odds))]}


def _h2h_market(fid: str, mid: str) -> dict:
    return _market(fid, mid, "Víťaz zápasu do rozhodnutia", ("1", "2"), (1.8, 2.1))


def _routes(fixtures: int = 4, tid: str = "ufo:tour:t-1") -> dict:
    fids = [f"ufo:mtch:t-{i}" for i in range(fixtures)]
    routes: dict = {
        SPORTS_PATH: [_sport("ufo:sprt:0w", "Hokej", fixtures)],
        TOURNAMENTS_PATH.format(sid="ufo:sprt:0w"): {"sport": _sport("ufo:sprt:0w", "Hokej", fixtures),
                                                     "categories": [], "tournaments": [_tournament(tid, "ufo:sprt:0w", "Test liga", fixtures)]},
        MATCHES_PATH.format(tid=tid): {"tournament": _tournament(tid, "ufo:sprt:0w", "Test liga", fixtures),
                                       "fixtures": [_fixture(fid, tid, f"A{i} - B{i}") for i, fid in enumerate(fids)]},
    }
    for i, fid in enumerate(fids):
        routes[DETAIL_PATH.format(fid=fid)] = [_h2h_market(fid, f"ufo:mkt:t-{i}-a"),
                                               _market(fid, f"ufo:mkt:t-{i}-b", "Nový neznámy typ",
                                                       ("1", "2"), (1.9, 2.2), mtid="ufo:mtyp:0w-new")]
    return routes


class FakeLive:
    """Napodobenina FortunaLive: reálny LiveSync, ručne nakŕmený snímkou a WS správou."""

    def __init__(self, clock: Clock, *, drop_after_ready: int | None = None, fid: str = FID):
        self.clock = clock
        self.fid = fid
        self.sync = LiveSync(clock=clock, stale_after=25.0)
        self.drop_after_ready = drop_after_ready
        self.ready_calls = 0
        self.started = False
        self.stopped = False
        self._dropped = False
        self.ws_t = 0.0
        self.snapshot_t = 0.0

    def start(self) -> None:
        self.started = True
        t = self.clock()
        self.sync.on_session_start("sess-1", t)
        self.sync.apply_tournaments([parse_tournament({"id": "ufo:tour:t-live", "sportId": "ufo:sprt:0w",
                                                       "name": "Live liga", "fixturesCount": 1,
                                                       "features": ["MATCHES"]})])
        fx = parse_fixture({"id": self.fid, "sportId": "ufo:sprt:0w", "categoryId": "ufo:ctgr:0w-08",
                            "tournamentId": "ufo:tour:t-live", "kind": "LIVE", "name": "A - B",
                            "startDatetime": int(T0 * 1000), "status": "ACTIVE", "hasMarkets": True,
                            "totalMarketCount": 2, "sportSeoName": "hokej", "categorySeoName": "c",
                            "tournamentSeoName": "tl", "seoName": "a-b", "features": ["MATCHES"],
                            "marketTypeIds": [], "sportradarIds": [],
                            "participants": [{"id": "p1", "name": "A", "type": "HOME"},
                                             {"id": "p2", "name": "B", "type": "AWAY"}]}, "REST", t)
        self.sync.apply_fixtures([fx], t, True)
        self.sync.on_subscribed(self.fid, t)
        self.snapshot_t = t
        self.sync.apply_snapshot(self.fid, [_h2h_market(self.fid, "ufo:mkt:live-a")], t_req=t - 0.1, t_resp=t)
        self.ws_t = t + 0.4
        self.sync.on_message(PREFIX_MARKET + self.fid,
                             {"operation": "UPDATE", "id": "ufo:mkt:live-b",
                              "data": _market(self.fid, "ufo:mkt:live-b",
                                                                       "Výsledok zápasu – riadny čas",
                                                                       ("1", "0", "2"), (2.0, 3.3, 3.5),
                                                                       mtid="ufo:mtyp:0w-00", kind="LIVE")},
                             self.ws_t)

    def drop(self) -> None:
        if not self._dropped:
            self._dropped = True
            self.sync.on_session_end(self.clock(), "test_drop")

    def wait_ready(self, timeout: float = 1.0, poll: float = 0.5) -> bool:
        self.ready_calls += 1
        if self.drop_after_ready and self.ready_calls >= self.drop_after_ready:
            self.drop()
        return True

    def ready(self) -> bool:
        return True

    def views(self):
        return self.sync.views()

    def status(self) -> dict:
        state = self.sync.status()
        return {"running": self.started and not self.stopped, "ws": {"state": state["state"], "counters": {}},
                "sync": state, "snapshots": state.get("snapshots", {})}

    def stop(self) -> None:
        self.stopped = True
        self.sync.on_session_end(self.clock(), "stopped")


def _check_json(obj) -> None:
    json.dumps(obj, ensure_ascii=False)


def _loaded(storage: Path | None = None, **kw) -> ValidationSource:
    s = ValidationSource(storage=storage or _storage(), **kw)
    s.load_offline()
    return s


# ------------------------------------------------------------------ offline

def test_offline_golden_counts():
    s = _loaded()
    sums = {m["id"]: m for m in s.matches()}
    assert len(sums) == 67, len(sums)
    assert sum(m["market_count"] for m in sums.values()) == 2336
    assert sum(m["outcome_count"] for m in sums.values()) == 4503
    assert sums["ufo:mtch:1xn-014"]["market_count"] == 1706
    assert sums["ufo:mtch:1xn-014"]["outcome_count"] == 2796
    assert sums["ufo:mtch:1xn-022"]["market_count"] == 166
    assert sums["ufo:mtch:1xn-022"]["outcome_count"] == 418
    assert sums["ufo:mtch:1xn-027"]["market_count"] == 214
    assert sums["ufo:mtch:1xn-027"]["outcome_count"] == 612
    assert sums["ufo:mtch:1xn-28z"]["market_count"] == 26
    assert sums["ufo:mtch:1xn-28z"]["live"] is True
    assert sums["ufo:mtch:1xn-0bo"]["market_count"] == 41
    assert sum(1 for m in sums.values() if m["live"]) == 6
    b = s.get("ufo:mtch:1xn-014")
    assert len(b["markets"]) == 1706 and len(b["raw"]) == 1706
    assert all(m["fixture_id"] == "ufo:mtch:1xn-014" for m in b["markets"])
    assert "marketTypeId" in b["raw"][0]          # surové telo odpovede (camelCase) sa zachová
    assert sum(len(m["outcomes"]) for m in b["markets"]) == 2796
    odd = [(m, o) for m in b["markets"] for o in m["outcomes"] if o["odds"] is None]
    assert len(odd) == 4
    assert all(o["raw_odds"] == 1.0 and o["display_type"] == "OPEN" for _m, o in odd)
    assert b["source"] == "HAR" and b["stale"] is True and b["complete_detail"] is True
    assert b["detail_at"] is None                  # čas zachytenia nie je v HAR telese -> čestne neznámy
    assert b["online"] is False and b["run_id"] is None
    b0 = s.get("ufo:mtch:1xn-0bo")
    assert b0["detail_at"] == 1794481469.731        # čas snímky z detail_1xn-0bo.json
    assert b0["ws_at"] == 1794481479.012            # posledný WS rám tejto session pre 0bo
    assert b0["complete_detail"] is True and b0["stale"] is True


def test_bundles_json_and_defensive_copy():
    s = _loaded()
    for summary in s.matches():
        _check_json(summary)
        _check_json(s.get(summary["id"]))
    b = s.get("ufo:mtch:1xn-014")
    b["markets"].append({"x": 1})
    b["fixture"]["name"] = "HACK"
    b["raw"].clear()
    b["normalization"].clear()
    again = s.get("ufo:mtch:1xn-014")
    assert len(again["markets"]) == 1706 and len(again["raw"]) == 1706
    assert again["fixture"]["name"] != "HACK" and again["normalization"]
    assert s.get("ufo:mtch:nope") is None
    assert s.get("") is None


def test_summaries_are_light_and_consistent():
    s = _loaded()
    for m in s.matches():
        assert "markets" not in m and "raw" not in m and "reference_raw" not in m
        assert "market_count" in m and "outcome_count" in m
        b = s.get(m["id"])
        assert m["market_count"] == len(b["markets"])
        assert m["outcome_count"] == sum(len(x["outcomes"]) for x in b["markets"])
        assert m["source"] == b["source"] and m["stale"] == b["stale"]
        assert m["sport_name"] == b["sport_name"] and m["league"] == b["league"]
        assert m["link"] == b["link"]


def test_absent_from_structure_is_honest():
    s = _loaded()
    b = s.get("ufo:mtch:1xn-027")
    assert b["fixture"]["name"] == "" and b["fixture"]["sport_id"] is None
    assert b["sport_name"] is None and b["league"] is None and b["category_name"] is None
    assert any("absent_from_structure" in n for n in b["issues"]["notes"])
    assert b["complete_detail"] is True             # detail zachytený, aj keď mimo štruktúry
    b22 = s.get("ufo:mtch:1xn-022")
    assert b22["sport_name"] == "Hokej" and b22["league"] == "NHL"
    assert b22["category_name"] == "USA"
    assert b22["fixture"]["name"]


def test_overview_channel_and_empty_fixture():
    s = _loaded()
    b = s.get("ufo:mtch:1xn-1i7")                # LIVE zápas objavený, ale bez zachytených trhov
    assert len(b["markets"]) == 0
    assert b["raw"] == []                           # prázdny overview list je zachytená pravda
    assert b["complete_detail"] is False and b["stale"] is True
    assert b["overview_at"] is None                 # čas zachytenia neznámy
    other = s.get("ufo:mtch:1xo-01h")
    assert len(other["markets"]) >= 1
    assert other["complete_detail"] is False and other["detail_at"] is None
    assert other["overview_at"] is None
    assert other["raw"] and "fixtureId" in other["raw"][0]


def test_normalization_direct_map():
    s = _loaded()
    b = s.get("ufo:mtch:1xn-022")
    norm = b["normalization"]
    assert set(norm) == {m["id"] for m in b["markets"]}
    ok = {mid: e for mid, e in norm.items() if e["normalized"]}
    assert len(ok) == 9
    keys = sorted({k for e in ok.values() for k in e["keys"]})
    assert keys == ["dc", "h2h", "h2h_regtime", "totals_3.5", "totals_4.5", "totals_5.5",
                    "totals_6.5", "totals_7.5", "totals_8.5"]
    assert b["normalization_diagnostics"]["normalized_markets"] == {"h2h": 1, "totals": 6,
                                                                      "h2h_regtime": 1, "dc": 1}
    b14 = s.get("ufo:mtch:1xn-014")
    assert len(b14["markets"]) == 1706              # normalizácia nesmie zahodiť surové trhy
    assert len(b14["normalization"]) == 1706
    assert not any(e["normalized"] for e in b14["normalization"].values())
    assert all(e["reason"] for e in b14["normalization"].values())
    assert b14["normalization_diagnostics"]["unmapped_types"] == 193
    fid = "ufo:mtch:conflict"
    fx = parse_fixture(_fixture(fid, "ufo:tour:conflict", "A - B"), "REST", T0)
    raw = [_h2h_market(fid, "ufo:mkt:conflict-a"), _h2h_market(fid, "ufo:mkt:conflict-b")]
    conflicting, _ = parse_markets(raw, "REST", "detail", T0, fixture_id=fid)
    ambiguous, _ = ValidationSource._normalization(fx, conflicting)
    assert all(not e["normalized"] and "konflikt" in e["reason"] for e in ambiguous.values())


def test_metrics_coverage_and_stale():
    s = _loaded()
    m = s.metrics()
    _check_json(m)
    cov = m["coverage"]
    assert cov["discovery"]["sports"] == 38 and cov["discovery"]["sports_live"] == 14
    assert cov["discovery"]["categories"] == 18
    assert cov["discovery"]["tournaments"] == 33
    assert cov["discovery"]["tournaments_with_matches"] == 14
    assert cov["discovery"]["fixtures"] == 67
    assert cov["discovery"]["fixtures_from_structure"] == 64
    assert cov["discovery"]["fixtures_from_details_only"] == 3
    assert cov["discovery"]["sports_without_recorded_fixtures"] == 36
    assert cov["overview"] == {"fixtures": 64, "markets": 186, "outcomes": 493}
    assert cov["full"] == {"fixtures": 5, "markets": 2153, "outcomes": 4018}
    assert cov["fresh"]["fixtures"] == 67 and cov["fresh"]["stale"] == 67
    assert cov["fresh"]["known_timestamp"] == 1 and cov["fresh"]["unknown_timestamp"] == 66
    assert m["fixtures"] == 67 and m["markets"] == 2336 and m["outcomes"] == 4503
    assert m["ws"]["frames"] == 303 and m["ws"]["fixtures"] == 1
    assert m["ws"]["last_frame_at"] == 1794481486.242
    assert m["online_fixture_ids"] == [] and m["last_online_ids"] == []
    assert m["run"] is None and m["http"] is None
    assert m["scope"]["complete_universe"] is False
    assert isinstance(m["memory_peak_bytes"], int)


def test_catalog_bounded_scope():
    s = _loaded()
    cat = s.catalog()
    _check_json(cat)
    assert cat["scope"]["complete_universe"] is False
    assert "bounded" in cat["scope"]["note"] and "HAR" in cat["scope"]["note"]
    assert cat["scope"]["limitations"]
    sports = {x["id"]: x for x in cat["sports"]}
    assert len(sports) == 38
    assert sports["ufo:sprt:01"]["fixtures_count_prematch"] == 67
    assert sports["ufo:sprt:01"]["recorded_fixtures"] == 0
    assert sum(1 for x in cat["sports"] if x["recorded_fixtures"] == 0) == 36
    hk = sports["ufo:sprt:0w"]
    assert hk["name"] == "Hokej" and hk["prematch"] is True and hk["live"] is True
    assert hk["recorded_fixtures"] > 50 and hk["markets"] > 300
    tours = {x["id"]: x for x in cat["tournaments"]}
    assert tours["ufo:tour:0w-00j"]["name"] == "NHL"
    assert tours["ufo:tour:0w-00j"]["matches_captured"] is True
    nf = {x["id"] for x in cat["tournaments"] if x["not_found"]}
    assert nf == {"ufo:tour:0w-003", "ufo:tour:0w-005", "ufo:tour:0w-00i", "ufo:tour:0w-00j",
                  "ufo:tour:0w-00k", "ufo:tour:0w-00l", "ufo:tour:0w-00u", "ufo:tour:0w-014",
                  "ufo:tour:0w-01f", "ufo:tour:0w-01n", "ufo:tour:0w-02e"}
    # neskorší live NOT_FOUND nesmie zmazať starší zachytený listing turnaja (obe snímky sú dôkaz)
    older = tours["ufo:tour:0w-005"]
    assert older["matches_captured"] is True and older["recorded_fixtures"] > 0
    assert "live_matches_not_found" in older["evidence"]
    assert "matches_captured" in older["evidence"]
    assert any("temporal_conflict" in e for e in older["evidence"])
    assert any(c["id"] == "ufo:ctgr:0w-08" and c["name"] == "USA" for c in cat["categories"])
    assert cat["totals"]["fixtures"] == 67 and cat["totals"]["markets"] == 2336
    assert any("detail_1xn-014.json.gz" in f for f in cat["source_files"])


def test_default_storage_outside_repo():
    s = ValidationSource()
    assert str(s.storage).startswith(str(Path(tempfile.gettempdir())))
    assert "surebet-fortuna-validation" in str(s.storage)
    s.close()


# ------------------------------------------------------------------ online

def test_online_prematch_bounded_sample():
    clock = Clock()
    session = FakeSession(_routes(4), clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    events: list[dict] = []
    s.run_online(max_matches=2, max_requests=25, requests_per_sec=1.0, stop=threading.Event(),
                 progress=events.append)
    rep = s.runs()[-1]
    assert rep["mode"] == "PREMATCH" and rep["stop_reason"] == "completed"
    assert rep["limits"] == {"max_matches": 2, "max_requests": 25, "requests_per_sec": 1.0,
                             "reference_reserve": 2, "live_seconds": None}
    t = s.transport
    assert t is not None and not t.closed
    assert len(t.samples) == 2                       # prísny sample limit (žiadny tretí detail)
    assert t.budget.used <= 25 and t.budget.used >= 4
    assert sorted(rep["sample_fixture_ids"]) == s.metrics()["last_online_ids"]
    assert len(rep["sample_fixture_ids"]) == 2
    assert events and all("http_requests" in e and "requests_per_sec_actual" in e and
                          "failures" in e and "retries" in e for e in events)
    assert any(e.get("phase") == "finish" for e in events)
    fid = rep["sample_fixture_ids"][0]
    b = s.get(fid)
    assert b["source"] == "REST" and b["online"] is True and b["run_id"] == rep["id"]
    assert b["complete_detail"] is True and b["stale"] is False
    assert b["detail_at"] is not None and len(b["markets"]) == 2 and len(b["raw"]) == 2
    assert b["raw"][0]["fixtureId"] == fid
    assert fid in s.metrics()["online_fixture_ids"]
    norm = b["normalization"]
    assert set(norm) == {m["id"] for m in b["markets"]}
    assert any(e["normalized"] and e["keys"] == ["h2h"] for e in norm.values())
    before = len(session.paths())
    clock.tick(5.0)
    assert len(session.paths()) == before           # žiadne skryté požiadavky po skončení behu
    assert s.metrics()["http"]["request_log"]["total"] == t.budget.used


def test_online_explicit_fixture_ids_bypass_discovery():
    clock = Clock()
    fid = "ufo:mtch:1xn-022"
    routes = {DETAIL_PATH.format(fid=fid): [_h2h_market(fid, "ufo:mkt:on-a"),
                                           _h2h_market(fid, "ufo:mkt:on-b")]}
    session = FakeSession(routes, clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=3, max_requests=5, requests_per_sec=1.0, stop=threading.Event(),
                 fixture_ids=[fid])
    assert session.paths() == [DETAIL_PATH.format(fid=fid)]   # žiadne objavovanie
    rep = s.runs()[-1]
    assert rep["stop_reason"] == "completed" and rep["requests"]["used"] == 1
    b = s.get(fid)
    assert b["source"] == "REST" and b["online"] is True and b["complete_detail"] is True
    assert b["stale"] is False and len(b["markets"]) == 2 and len(b["raw"]) == 2
    assert b["sport_name"] == "Hokej" and b["league"] == "NHL"    # metadáta z HAR sa zachovali
    assert b["fixture"]["name"]
    other = s.get("ufo:mtch:1xn-014")
    assert other["source"] == "HAR" and other["stale"] is True   # offline dáta sa nezmenili


def test_online_stop_on_403():
    clock = Clock()
    session = FakeSession({SPORTS_PATH: 403}, clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=2, max_requests=10, requests_per_sec=1.0, stop=threading.Event())
    rep = s.runs()[-1]
    assert rep["stop_reason"] == "blocked_403"
    assert s.transport.blocked_reason and "403" in s.transport.blocked_reason
    assert session.paths() == [SPORTS_PATH]          # jediná požiadavka, potom trvalé zastavenie
    assert s.transport.budget.used == 1
    assert s.reference_fetch("ufo:mtch:t-0", threading.Event()) is None
    clock.tick(10.0)
    assert len(session.paths()) == 1
    assert s.metrics()["run"]["stop_reason"] == "blocked_403"


def test_online_stop_on_429():
    clock = Clock()
    session = FakeSession({SPORTS_PATH: (429, {"Retry-After": "7"})}, clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=2, max_requests=10, requests_per_sec=1.0, stop=threading.Event())
    rep = s.runs()[-1]
    assert rep["stop_reason"] == "rate_limited_429"
    assert "429" in s.transport.blocked_reason
    assert len(session.paths()) == 1


def test_online_budget_boundary_and_reference_reserve():
    clock = Clock()
    routes = _routes(4)
    session = FakeSession(routes, clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=4, max_requests=6, requests_per_sec=1.0, stop=threading.Event(),
                 reference_reserve=2)
    rep = s.runs()[-1]
    t = s.transport
    assert rep["stop_reason"] == "budget"
    assert rep["requests"]["used"] == 6 - 2 and rep["requests"]["reference_reserve"] == 2
    assert t.budget.used == 4 and t.budget.remaining() == 0
    assert t.budget.remaining(reference=True) == 2
    stop = threading.Event()
    r1 = s.reference_fetch("ufo:mtch:t-0", stop)
    assert r1 is not None and r1.ok and r1.data == routes[DETAIL_PATH.format(fid="ufo:mtch:t-0")]
    r2 = s.reference_fetch("ufo:mtch:t-1", stop)
    assert r2 is not None and r2.ok
    assert s.reference_fetch("ufo:mtch:t-2", stop) is None       # strop max_requests platí aj pre referencie
    assert t.budget.used == 6 and t.reference_requests == 2
    m = s.metrics()
    assert m["run"]["requests"]["used"] == 6
    assert m["run"]["requests"]["reference_requests"] == 2
    assert s.runs()[-1]["requests"]["used"] == 4                 # uložený report je snímka z konca behu
    assert m["reference_requests"] == 2


def test_reference_fetch_after_stop_or_close():
    clock = Clock()
    session = FakeSession(_routes(2), clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=1, max_requests=8, requests_per_sec=1.0, stop=threading.Event())
    before = len(session.paths())
    stopped = threading.Event()
    stopped.set()
    assert s.reference_fetch("ufo:mtch:t-0", stopped) is None
    s.close()
    assert s.transport is None or s.transport.closed
    assert s.reference_fetch("ufo:mtch:t-0", threading.Event()) is None
    assert len(session.paths()) == before
    s.close()                                        # idempotentné


def test_online_5xx_does_not_block_permanently():
    clock = Clock()
    session = FakeSession({SPORTS_PATH: 500}, clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=2, max_requests=10, requests_per_sec=1.0, stop=threading.Event())
    rep = s.runs()[-1]
    assert rep["stop_reason"] == "stalled"
    assert s.transport.blocked_reason is None
    assert len(session.paths()) == 1


def test_online_limits_are_clamped():
    clock = Clock()
    session = FakeSession(_routes(2), clock=clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock), session=session)
    s.load_offline()
    s.run_online(max_matches=99, max_requests=9999, requests_per_sec=9.0, stop=threading.Event())
    lim = s.runs()[-1]["limits"]
    assert lim["max_matches"] == MAX_MATCHES and lim["max_requests"] == MAX_REQUESTS
    assert lim["requests_per_sec"] == MAX_RPS
    assert s.runs()[-1]["requests"]["used"] <= 8


def test_live_window_keeps_runtime_until_finish_online():
    clock = Clock()
    fake = FakeLive(clock)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock),
                         live_factory=lambda **kw: fake)
    s.load_offline()
    stale_seen: list[bool] = []
    events: list[dict] = []

    def cb(update: dict) -> None:
        events.append(update)
        b = s.get(FID)
        if b is not None:
            _check_json(b)
            stale_seen.append(b["stale"])

    s.run_online(live=True, max_matches=1, max_requests=10, requests_per_sec=1.0,
                 live_seconds=2.0, stop=threading.Event(), progress=cb)
    rep = s.runs()[-1]
    assert rep["mode"] == "LIVE" and rep["stop_reason"] == "completed"
    assert rep["live_runtime"] == "RUNNING"
    assert rep["requests"]["used"] == 0             # napodobenina nerobí HTTP
    assert fake.started and not fake.stopped         # runtime beží ďalej (referencie ešte len prídu)
    assert any(e.get("phase") == "live_window_end" for e in events)
    states = [e.get("ws_state") for e in events]
    assert "CONNECTED" in states
    assert any(x is False for x in stale_seen)
    b = s.get(FID)
    assert b["stale"] is False                       # počas živého runtime sú ceny aktuálne
    assert b["source"] == "WS" and b["online"] is True
    assert b["ws_at"] == T0 + 0.4 and b["detail_at"] == T0
    assert b["complete_detail"] is True
    assert len(b["markets"]) == 2 and len(b["raw"]) == 2
    assert s.metrics()["ws"]["state"] == "CONNECTED"
    s.finish_online()                                # rodič volá po porovnaní referencií
    assert fake.stopped is True
    b2 = s.get(FID)
    assert b2["stale"] is True                       # runtime zastavený -> aktuálne nepoužiteľné
    assert len(b2["markets"]) == 2 and len(b2["raw"]) == 2   # ceny zostávajú na diagnostiku
    assert s.metrics()["ws"]["state"] == "DISCONNECTED"
    s.finish_online()                                # idempotentné
    m = s.metrics()
    assert m["last_online_ids"] == [FID] and FID in m["online_fixture_ids"]
    assert m["ws"]["frames"] > 0
    assert m["run"]["requests"]["used"] == 0


def test_live_stale_retention_on_disconnect():
    clock = Clock()
    fake = FakeLive(clock, drop_after_ready=2)
    s = ValidationSource(storage=_storage(), clock=clock, sleep=_fake_sleep(clock),
                         live_factory=lambda **kw: fake)
    s.load_offline()
    s.run_online(live=True, max_matches=1, max_requests=10, requests_per_sec=1.0,
                 live_seconds=2.0, stop=threading.Event())
    rep = s.runs()[-1]
    assert rep["live_runtime"] == "DISCONNECTED"    # session spadla -> runtime sa hneď zastaví
    assert fake.stopped is True
    b = s.get(FID)
    assert b["stale"] is True
    assert b["complete_detail"] is True              # snímka bola k dispozícii pred odpojením
    assert len(b["raw"]) == 2                        # surové trhy zostávajú aj po výpadku
    assert len(b["markets"]) == 2                    # posledné známe ceny (diagnostika), nie "aktuálne"
    assert s.metrics()["ws"]["state"] == "DISCONNECTED"
    s.finish_online()                                # idempotentné, nič nemení
    assert len(s.get(FID)["markets"]) == 2


TESTS = (
    test_offline_golden_counts,
    test_bundles_json_and_defensive_copy,
    test_summaries_are_light_and_consistent,
    test_absent_from_structure_is_honest,
    test_overview_channel_and_empty_fixture,
    test_normalization_direct_map,
    test_metrics_coverage_and_stale,
    test_catalog_bounded_scope,
    test_default_storage_outside_repo,
    test_online_prematch_bounded_sample,
    test_online_explicit_fixture_ids_bypass_discovery,
    test_online_stop_on_403,
    test_online_stop_on_429,
    test_online_budget_boundary_and_reference_reserve,
    test_reference_fetch_after_stop_or_close,
    test_online_5xx_does_not_block_permanently,
    test_online_limits_are_clamped,
    test_live_window_keeps_runtime_until_finish_online,
    test_live_stale_retention_on_disconnect,
)


def run() -> dict:
    passed = []
    for fn in TESTS:
        fn()
        passed.append(fn.__name__)
    print(f"fortuna_validation.tests_source: {len(passed)} testov OK")
    return {"passed": passed}


if __name__ == "__main__":
    run()
