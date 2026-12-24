"""Offline testy PRE-MATCH engine Fortuny: python -m surebet.fortuna.tests_prematch

Dáta: očistené snímky offer API v surebet/fortuna/fixtures (HAR 12. 11. 2026), žiadna sieť.
Testy sú black-box na rozhranie PrematchEngine: run_cycle / refresh_fixture / views / refresh_interval / status.
"""
from __future__ import annotations

from dataclasses import replace
import json
import pathlib
import re
import threading
import time

import requests

from .api import FortunaHTTP
from .model import REST
from .parse import parse_markets
from .prematch import (MATCHES_PATH, OVERVIEW_PATH, SPORTS_PATH, FixtureView, PrematchConfig, PrematchEngine,
                       _FetchOutcome)

FIX = pathlib.Path(__file__).parent / "fixtures"
BASE = "https://fake-fortuna.test"
HOCKEY = "ufo:sprt:0w"
EHOKEJ_SPORT = "ufo:sprt:35"
EHOKEJ_TOUR = "ufo:tour:35-001"
CESKO = "ufo:tour:0w-00l"
AHL = "ufo:tour:0w-01n"
NCAA = "ufo:tour:0w-014"
FIX_1XO = "ufo:mtch:1xo-01h"
FIX_EHOKEJ = "ufo:mtch:1xn-2g0"
FIX_1XN = "ufo:mtch:1xn-0bo"
T0 = 1_794_400_000.0

_RE_TOURNAMENTS = re.compile(r"^/structure/api/v1_0/sport/([^/]+)/tournaments$")
_RE_MATCHES = re.compile(r"^/structure/api/v1_0/tournament/([^/]+)/matches$")
_RE_DETAIL = re.compile(r"^/markets/api/v1_0/fixture/([^/]+)/markets$")
_RE_CODEBOOK = re.compile(r"^/markets/api/v1_0/codebook/sport/([^/]+)/overview-market-types$")


def _load(name: str):
    with (FIX / name).open(encoding="utf-8") as fh:
        return json.load(fh)


RECORDED = frozenset(_load("structure_tournament_matches.json"))


# ------------------------------------------------------------------ pomocníci dát

def _sports_only_hockey(hockey_fc=None):
    """Reálny zoznam 38 športov, ale hokej je jediný s fixturesCount > 0 (ostatné = non-match)."""
    data = _load("structure_sports_all.json")
    for sport in data:
        if sport["id"] == HOCKEY:
            if hockey_fc is not None:
                sport["fixturesCount"] = hockey_fc
        else:
            sport["fixturesCount"] = 0
    return data


def _tournaments(ids=None, counts=None, sport_fc=None, *, full_offer=False):
    """Záznam turnajov; testy iba zápasov používajú jeho výslovný MATCHES výrez."""
    data = _load("structure_sport_0w_tournaments.json")
    if ids is not None:
        data["tournaments"] = [t for t in data["tournaments"] if t["id"] in ids]
    total = 0
    for t in data["tournaments"]:
        if not full_offer and "MATCHES" in t["features"]:
            t["features"] = ["MATCHES"]
            if t["id"] in RECORDED:
                t["fixturesCount"] = len(_load("structure_tournament_matches.json")[t["id"]]["fixtures"])
        elif not full_offer:
            t["features"] = []
        if counts and t["id"] in counts:
            t["fixturesCount"] = counts[t["id"]]
        total += t["fixturesCount"]
    data["sport"]["fixturesCount"] = sport_fc if sport_fc is not None else total
    return data


def _tournaments_payload(items):
    """items = [(tid, názov, fixturesCount, features, sportId)]"""
    return {
        "sport": {"id": items[0][4], "fixturesCount": sum(i[2] for i in items)},
        "categories": [],
        "tournaments": [{"id": tid, "sportId": sid, "categoryId": None, "name": name,
                          "fixturesCount": count, "features": list(features), "seoName": tid.split(":")[-1]}
                         for tid, name, count, features, sid in items],
    }


def _matches_payload(tid, fixtures, declared=None, features=("MATCHES",), sport=HOCKEY):
    return {"tournament": {"id": tid, "sportId": sport, "name": "Test turnaj",
                            "fixturesCount": len(fixtures) if declared is None else declared,
                            "features": list(features)},
            "fixtures": fixtures}


def _fixture(fid, name, home, away, start_ms, tid, sport=HOCKEY, kind="PREMATCH"):
    return {"id": fid, "sportId": sport, "categoryId": "ufo:ctgr:test", "tournamentId": tid,
            "kind": kind, "name": name, "participants": [{"id": None, "name": home, "type": "HOME"},
                                                           {"id": None, "name": away, "type": "AWAY"}],
            "startDatetime": start_ms, "status": "ACTIVE", "hasMarkets": True, "totalMarketCount": 4,
            "sportSeoName": "hokej", "categorySeoName": "test", "tournamentSeoName": "test-t",
            "seoName": fid.rsplit("-", 1)[-1], "features": [], "marketTypeIds": [], "sportradarIds": []}


def _market(mid, fid, name="Výsledok zápasu", outcomes=(("1", 1.5), ("0", 3.0), ("2", 2.0)),
            kind="PREMATCH", market_type="ufo:mtyp:0w-00"):
    """Syntetický trh; outcomes = (názov, kurz[, displayType])."""
    rows = []
    for i, item in enumerate(outcomes):
        sel, odds = item[0], item[1]
        rows.append({"id": f"{mid}-{sel}", "marketId": mid, "name": sel, "odds": odds,
                     "displayType": item[2] if len(item) > 2 else "OPEN", "longName": None,
                     "previousOdds": None, "optionTypeId": None, "badges": None,
                     "order": {"rowOrder": i, "columnOrder": 0}, "specifiers": None})
    return {"id": mid, "fixtureId": fid, "marketTypeId": market_type, "marketTypeName": name, "name": name,
            "kind": kind, "variant": "STANDARD", "specifiers": None, "syntheticGroupKey": None,
            "order": 1, "overview": True, "outcomes": rows}


def _ehokej_fixture():
    """Reálny LIVE zápas eHokeja z HAR, ale ako PREMATCH (šport zápasu ufo:sprt:35)."""
    fx = dict(_load("live_tournament_matches.json")["matches"][EHOKEJ_TOUR]["fixtures"][0])
    fx["kind"] = "PREMATCH"
    return fx


# ------------------------------------------------------------------ fake klient

class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if isinstance(self._body, (dict, list)):
            return self._body
        raise ValueError("invalid json")


class Clock:
    def __init__(self, t=T0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def tick(self, dt=1.0):
        self.t += dt


class FakeFortuna:
    """Falošné offer API: routovanie podľa cesty, žiadna sieť.

    Hodnota payloadu: JSON = 200, int = HTTP kód, None = 404, `http_codes`/`raise_exc` pre presnú cestu.
    """

    def __init__(self, sports=None, tournaments=None, matches=None, overview=None, detail=None):
        self.outrights = {}
        self.races = {}
        self.sports = sports
        self.tournaments = dict(tournaments or {})   # sportId -> payload
        self.matches = dict(matches or {})           # tournamentId -> payload
        self.overview = dict(overview or {})         # fixtureId -> [markets]
        self.detail = dict(detail or {})             # fixtureId -> [markets]
        self.codebook = {}                           # sportId -> [typy] | int kód; nezadaný šport sa odvodí z payloadov
        self.overview_batch_first_only = False
        self.http_codes = {}                         # presná cesta -> (kód, hlavičky)
        self.raise_exc = {}                          # presná cesta -> výnimka alebo trieda
        self.calls = []
        self.lock = threading.Lock()
        self.clock = None
        self.tick = 0.0
        self.headers = {}

    def paths(self):
        with self.lock:
            return [p for p, _ in self.calls]

    def params_for(self, prefix):
        with self.lock:
            return [dict(q) for p, q in self.calls if p.startswith(prefix)]

    def get(self, url, params=None, timeout=None, stream=False, **_kw):
        path = url[len(BASE):]
        params = dict(params or {})
        with self.lock:
            self.calls.append((path, params))
        if self.clock is not None and self.tick:
            self.clock.tick(self.tick)
        if path in self.http_codes:
            status, headers = self.http_codes[path]
            return _Resp(status, None, headers)
        if path in self.raise_exc:
            exc = self.raise_exc[path]
            raise exc() if isinstance(exc, type) else exc
        if path == SPORTS_PATH:
            return _Resp(200, self.sports)
        m = _RE_TOURNAMENTS.match(path)
        if m:
            return self._payload(self.tournaments.get(m.group(1)))
        m = _RE_MATCHES.match(path)
        if m:
            return self._payload(self.matches.get(m.group(1), 404))
        if path.endswith("/outrights"):
            return self._payload(self.outrights.get(path.split("/")[-2]))
        if path.endswith("/races"):
            return self._payload(self.races.get(path.split("/")[-2]))
        if path == OVERVIEW_PATH:
            ids = [x for x in (params.get("fixtureIds") or "").split(",") if x]
            if len(ids) > 1 and self.overview_batch_first_only:
                ids = ids[:1]
            wanted = {x for x in (params.get("marketTypeIds") or "").split(",") if x}
            data = {}
            for fid in ids:
                payload = self.overview.get(fid)
                if isinstance(payload, int):
                    return _Resp(payload)
                if payload is not None:
                    # server: typovaný prehľad vracia len žiadané typy, najviac ~3 línie na typ
                    data[fid] = [m for m in payload if not wanted or m.get("marketTypeId") in wanted]
            return _Resp(200, data)
        m = _RE_DETAIL.match(path)
        if m:
            return self._payload(self.detail.get(m.group(1)))
        m = _RE_CODEBOOK.match(path)
        if m:
            sid = m.group(1)
            value = self.codebook.get(sid)
            if value is None:
                value = self._types_of(sid)
            if isinstance(value, int):
                return _Resp(value)
            return _Resp(200, [{"marketTypeId": t, "marketTypeName": t, "order": i}
                               for i, t in enumerate(value)])
        return _Resp(500, {"error": f"neznáma cesta {path}"})

    def _types_of(self, sid):
        """Zoradená únia marketTypeId detail payloadov zápasov daného športu (podľa zoznamu zápasov)."""
        fids = set()
        for payload in self.matches.values():
            if isinstance(payload, dict):
                fids.update(f["id"] for f in payload.get("fixtures") or [] if f.get("sportId") == sid)
        types = set()
        for fid in fids:
            markets = self.detail.get(fid)
            if isinstance(markets, list):
                types.update(m.get("marketTypeId") for m in markets if m.get("marketTypeId"))
        if not types:
            for fid in fids:
                markets = self.overview.get(fid)
                if isinstance(markets, list):
                    types.update(m.get("marketTypeId") for m in markets if m.get("marketTypeId"))
        return sorted(types)


    @staticmethod
    def _payload(value):
        if isinstance(value, int):
            return _Resp(value)
        if value is None:
            return _Resp(404)
        return _Resp(200, value)


def engine_for(fake, clock, cfg=None, http_kw=None, **engine_kw):
    http = FortunaHTTP(BASE, min_interval=0.0, session=fake, clock=clock,
                       rate_wait=lambda key, interval: None, **(http_kw or {}))
    return PrematchEngine(http, cfg or PrematchConfig(), clock=clock, **engine_kw)


def _check_json(obj):
    json.dumps(obj, ensure_ascii=False)


def _check_partition(status):
    """Počty v status musia dávať zmysel: každý známy turnaj/šport je práve v jednej skupine."""
    t = status["tournaments"]
    assert t["listed"] == t["fetched_ok"] + t["failed"] + t["pending"] + t["non_match"] + t["filtered"], t
    s = status["sports"]
    assert s["listed"] == s["with_matches"] + s["non_match"], s
    f = status["fixtures"]
    assert f["known"] == f["prematch"] + f["other_kind"], f
    assert f["prematch"] == f["never_fetched"] + f["fresh"] + f["overdue"], f
    m, o = status["markets"], status["outcomes"]
    assert m["total"] == m["open"] + m["suspended"] + m["invalid"], m
    assert o["total"] == o["open"] + o["suspended"] + o["invalid"], o


def _check_status(status):
    """Status musí byť JSON-serializovateľný a počty musia dávať zmysel."""
    _check_json(status)
    _check_partition(status)


# ------------------------------------------------------------------ scenáre

def test_discovery_and_coverage():
    """Záznam má 59 zápasov, ale chýbajú samostatné odpovede pre 6 outright vetiev."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED, full_offer=True)},
                       matches=_matches_all(full_offer=True), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    report = eng.run_cycle(clock.t + 10_000)
    assert report["stopped"] == "idle", report
    assert not report["complete"] and report["state"] == "DEGRADED", report
    status = eng.status()
    assert status["sports"]["listed"] == 38
    assert status["sports"]["with_matches"] == 1 and status["sports"]["non_match"] == 37
    assert status["sports"]["tournaments"] == {"ok": 1, "failed": 0, "pending": 0}
    assert status["tournaments"]["listed"] == 9 and status["tournaments"]["fetched_ok"] == 3
    assert status["fixtures"]["known"] == 59 and status["fixtures"]["prematch"] == 59
    assert status["fixtures"]["other_kind"] == 0
    assert status["fixtures"]["prematch_sports"] == 1 and status["tournaments"]["never_fetched"] == 6
    assert status["fixtures"]["prematch_tournaments"] == len({v.fixture.tournament_id for v in eng.views()})
    views = eng.views()
    assert len(views) == 59 and len({v.fixture.id for v in views}) == 59
    assert all(v.fixture.kind == "PREMATCH" and v.markets_endpoint == "overview" for v in views)
    assert all(v.markets and v.markets_at is not None for v in views)
    # rekoncilácia deklarované vs. prijaté: 6 turnajov s OUTRIGHTS
    mismatches = status["tournaments"]["count_mismatches"]
    assert len(mismatches) == 6, mismatches
    assert {m["classification"] for m in mismatches} == {"incomplete"}
    assert {m["tournament"] for m in mismatches} == {"ufo:tour:0w-00l", "ufo:tour:0w-00k", "ufo:tour:0w-00i",
            "ufo:tour:0w-00j", "ufo:tour:0w-005", "ufo:tour:0w-01f"}
    assert all(m["declared"] == m["received"] + 1 for m in mismatches)
    # súčet fixturesCount turnajov == fixturesCount športu (65 == 65)
    sums = [s for s in status["tournaments"]["sport_sums"] if s["sport"] == HOCKEY]
    assert len(sums) == 1 and sums[0]["ok"] is True
    assert sums[0]["declared"] == sums[0]["sum_tournaments"] == 65
    # trhy a výsledky z prehľadu
    assert status["markets"]["total"] >= 59 and status["markets"]["open"] > 0
    assert status["outcomes"]["total"] > status["markets"]["total"]
    assert status["issues"]["invalid_markets"] == 0 and status["issues"]["invalid_outcomes"] == 0
    assert status["guaranteed_full_refresh_sec"] > 0
    _check_status(status)
    # druhý cyklus: nič nie je splatné, žiadna požiadavka
    before = len(fake.calls)
    report2 = eng.run_cycle(clock.t + 10_000)
    assert report2["requests"] == 0 and len(fake.calls) == before, report2
    assert not eng.status()["coverage"]["discovery_complete"]
    assert eng.status(clock.t + 700)["coverage"]["discovery_complete"] is False


def test_mixed_outrights_echo_excludes_only_observed_live_matches():
    clock = Clock()
    features = ("MATCHES", "OUTRIGHTS")
    a, b, outright = "ufo:mtch:a", "ufo:mtch:b", "ufo:otrt:c"
    future = int((T0 + 7200) * 1000)
    rows = [_fixture(a, "A - B", "A", "B", future, AHL),
            _fixture(b, "C - D", "C", "D", int(T0 * 1000), AHL, kind="LIVE")]
    winner = _fixture(outright, "Víťaz", None, None, future, AHL)
    winner.pop("participants")
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Liga", 3, features, HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows, 3, features)},
                       detail={fid: [_market("m" + fid, fid)] for fid in (a, outright)})
    fake.outrights = {AHL: _matches_payload(AHL, [winner], 2, features)}
    eng = engine_for(fake, clock, PrematchConfig(workers=1))
    try:
        assert eng.run_cycle(clock.t + 100)["complete"], eng.status()["reasons"]
        assert {v.fixture.id for v in eng.views()} == {a, outright}
        # Rovnaký súčet 3/3 bez dôkazu LIVE zostáva konfliktom, aj keď štart už uplynul.
        rows[1]["kind"] = "PREMATCH"
        clock.tick(901)
        assert not eng.run_cycle(clock.t + 100)["complete"]
        rows[1]["kind"] = "LIVE"
        fake.outrights[AHL]["pagingInfo"] = {"hasNext": True}
        clock.tick(901)
        assert not eng.run_cycle(clock.t + 100)["complete"]
        assert {v.fixture.id for v in eng.views()} == {a, outright}
        fake.outrights[AHL].pop("pagingInfo")
        clock.tick(901)
        assert eng.run_cycle(clock.t + 100)["complete"], eng.status()["reasons"]
        # Nové matches so starým echo z outrights nesmú zahodiť predošlú ponuku.
        new = "ufo:mtch:new"
        rows[0] = _fixture(new, "E - F", "E", "F", future, AHL)
        fake.detail[new] = [_market("m" + new, new)]
        fake.outrights[AHL]["pagingInfo"] = {"hasNext": True}
        clock.tick(901)
        assert not eng.run_cycle(clock.t + 100)["complete"]
        assert {v.fixture.id for v in eng.views()} == {a, new, outright}
        fake.outrights[AHL].pop("pagingInfo")
        clock.tick(901)
        assert eng.run_cycle(clock.t + 100)["complete"]
        assert {v.fixture.id for v in eng.views()} == {new, outright}
    finally:
        eng.close()


def test_non_match_catalogue_uses_independent_authoritative_lists():
    from ..bookmakers.fortuna.adapter import FortunaAdapter

    features = ("MATCHES", "OUTRIGHTS")
    race_sport, race_tour = "ufo:sprt:29", "ufo:tour:29-004"
    only_sport, only_tour = "ufo:sprt:1y", "ufo:tour:1y-00q"
    match, mixed, outright, race = "ufo:mtch:test", "ufo:otrt:mixed", "ufo:otrt:only", "ufo:race:test"
    clock = Clock()
    upcoming, past = int((T0 + 7200) * 1000), int((T0 - 7200) * 1000)
    match_row = _fixture(match, "A - B", "A", "B", upcoming, AHL)
    mixed_row = _fixture(mixed, "Víťaz sezóny", None, None, past, AHL)
    outright_row = _fixture(outright, "Víťaz sezóny", None, None, int((T0 + 600) * 1000), only_tour, only_sport)
    race_row = _fixture(race, "Dostihy", None, None, upcoming, race_tour, race_sport)
    for row in (mixed_row, outright_row, race_row):
        row.pop("participants")
    race_data = _tournaments_payload([(race_tour, "Dostihový míting", 1, ("RACES",), race_sport)])
    race_data["sport"]["features"] = ["RACES"]
    race_data["fixtures"] = [race_row]
    fake = FakeFortuna(
        sports=[{"id": s, "name": s, "fixturesCount": n, "features": list(f)}
                for s, n, f in ((HOCKEY, 2, features), (race_sport, 1, ("RACES",)),
                                (only_sport, 1, ("OUTRIGHTS",)))],
        tournaments={HOCKEY: _tournaments_payload([(AHL, "Hokej", 2, features, HOCKEY)]),
                     only_sport: _tournaments_payload([(only_tour, "Plochá dráha", 1, ("OUTRIGHTS",), only_sport)])},
        matches={AHL: _matches_payload(AHL, [match_row], 2, features)},
        detail={f: [_market(f"ufo:mkt:{i}", f, outcomes=(("1", 1.85), ("0", 3.7), ("2", 2.6))),
                    _market(f"ufo:mkt:{i}-extra", f, outcomes=(("A", 4.2, "SUSPENDED"),))]
                for i, f in enumerate((match, mixed, outright, race))},
    )
    fake.outrights = {AHL: _matches_payload(AHL, [mixed_row], 2, features),
                      only_tour: _matches_payload(only_tour, [outright_row], 1, ("OUTRIGHTS",), only_sport)}
    fake.races = {race_sport: race_data}
    eng = engine_for(fake, clock, PrematchConfig(workers=1))
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    try:
        adapter.start()
        assert eng.run_cycle(clock.t + 100)["complete"], eng.status()["reasons"]
        fixtures = {f.id: f for f in adapter.collect()[0].fixtures}
        assert set(fixtures) == {match, mixed, outright, race}
        assert fixtures[race].competition == "Dostihový míting"
        for fid in (mixed, outright, race):
            f = fixtures[fid]
            assert f.complete and [m.semantics for m in f.markets] == [None, None]
            assert [(s.price, s.status) for m in f.markets for s in m.selections] == [
                (1.85, "open"), (3.7, "open"), (2.6, "open"), (4.2, "suspended")]
        before = fixtures[outright].markets[0]
        clock.tick(601)
        adapter.resync("prematch")
        after = next(f for f in adapter.collect()[0].fixtures if f.id == outright).markets[0]
        assert after.confirmed_at == before.confirmed_at and after.max_age == before.max_age

        extra = "ufo:mtch:extra"
        extra_row = _fixture(extra, "C - D", "C", "D", upcoming, AHL)
        fake.matches[AHL] = _matches_payload(AHL, [extra_row, {}], 2, features)
        fake.detail[extra] = [_market("ufo:mkt:extra", extra)]
        fake.outrights[AHL] = 404
        fake.tournaments[HOCKEY]["tournaments"][0].pop("fixturesCount")
        fake.sports[1].pop("fixturesCount")
        fake.races[race_sport] = {**race_data, "sport": {"id": race_sport, "features": ["RACES"]},
                                 "tournaments": [], "fixtures": []}
        clock.tick(301)
        assert not eng.run_cycle(clock.t + 100)["complete"]
        assert {v.fixture.id for v in eng.views()} == {match, mixed, outright, race, extra}

        fake.matches[AHL] = _matches_payload(AHL, [], 1, features)
        fake.outrights[AHL] = _matches_payload(AHL, [mixed_row], 1, features)
        fake.tournaments[HOCKEY]["tournaments"][0]["fixturesCount"] = 2
        fake.sports[1]["fixturesCount"] = 1
        clock.tick(181)
        assert not eng.run_cycle(clock.t + 100)["complete"]
        assert {v.fixture.id for v in eng.views()} == {match, mixed, outright, race, extra}

        fake.tournaments[HOCKEY]["tournaments"][0]["fixturesCount"] = 0
        fake.races[race_sport] = {**race_data, "sport": {**race_data["sport"], "fixturesCount": 0},
                                 "tournaments": [], "fixtures": []}
        clock.tick(181)
        eng.run_cycle(clock.t + 100)
        assert {v.fixture.id for v in eng.views()} == {outright}
    finally:
        adapter.stop()


def _matches_all(*, full_offer=False):
    data = _load("structure_tournament_matches.json")
    if not full_offer:
        for item in data.values():
            item["tournament"].update(features=["MATCHES"], fixturesCount=len(item["fixtures"]))
    return data


def test_failed_tournaments_incomplete():
    """Turnaje bez fixtures -> 500: pokrytie je neúplné, dáta sa nemažú, backoff sa drží."""
    failing = ("ufo:tour:0w-001", "ufo:tour:0w-002", "ufo:tour:0w-003")
    matches = _matches_all()
    for tid in failing:
        matches[tid] = 500
    fake = FakeFortuna(sports=_sports_only_hockey(173), tournaments={HOCKEY: _tournaments()}, matches=matches,
                       overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    report = eng.run_cycle(clock.t + 10_000)
    assert report["structure"]["failures"] == 3, report
    status = eng.status()
    assert status["tournaments"]["listed"] == 33
    assert status["tournaments"]["non_match"] == 1          # OUTRIGHTS-only turnaj sa nefetchuje
    assert status["tournaments"]["fetched_ok"] == 29 and status["tournaments"]["failed"] == 3
    assert "/structure/api/v1_0/tournament/ufo:tour:0w-00e/matches" not in fake.paths()
    # Zo záznamu 173 položiek je 6 doložených rozdielov OUTRIGHTS mimo tohto výrezu.
    sums = [s for s in status["tournaments"]["sport_sums"] if s["sport"] == HOCKEY][0]
    assert sums["declared"] == 173 and sums["sum_tournaments"] == 167 and sums["ok"] is False
    # 9 reálnych turnajov -> 59 PREMATCH zápasov (24 chýbajúcich = 404 = prázdno)
    assert status["fixtures"]["prematch"] == 59
    assert status["complete"] is False and status["state"] == "DEGRADED"
    assert any("matches turnajov zlyhali: 3" in r for r in status["reasons"]), status["reasons"]
    assert any("0w-001" in r for r in status["reasons"]), status["reasons"]
    # zlyhanie sa skúsi znova až po backoffe (~60 s), nie hneď; TTL 900 čakať netreba
    before = len(fake.calls)
    eng.run_cycle(clock.t + 10_000)
    assert len(fake.calls) == before
    clock.tick(61)
    eng.run_cycle(clock.t + 3_000)
    retries = fake.paths()[before:]
    for tid in failing:
        assert retries.count(f"/structure/api/v1_0/tournament/{tid}/matches") == 1
    # Súbežné 404 iných turnajov zdieľajú jedinú kontrolu športu, nie slučku každú minútu.
    assert sum(p.endswith("/tournaments") for p in retries) == 1
    before = len(fake.calls)
    clock.tick(61)
    eng.run_cycle(clock.t + 3_000)
    assert not any(p.endswith("/tournaments") for p in fake.paths()[before:])
    assert status["fixtures"]["prematch"] == eng.status()["fixtures"]["prematch"]
    _check_status(eng.status())


def test_other_sports_incomplete():
    """Zlyhané turnaje iných športov -> neúplné pokrytie s dôvodmi (nikdy ticho)."""
    fake = FakeFortuna(sports=_load("structure_sports_all.json"),
                       tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    fake.tournaments["ufo:sprt:01"] = 500                     # Box
    fake.tournaments["ufo:sprt:0r"] = 500                     # Badminton
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    report = eng.run_cycle(clock.t + 10_000)
    assert report["stopped"] == "idle", report
    status = eng.status()
    assert status["sports"]["listed"] == 38
    assert status["sports"]["with_matches"] == 30 and status["sports"]["non_match"] == 8
    assert status["sports"]["tournaments"] == {"ok": 1, "failed": 30, "pending": 0}
    assert status["state"] == "DEGRADED" and status["complete"] is False
    assert any("turnaje športov zlyhali: 30" in r for r in status["reasons"]), status["reasons"]
    assert status["http"]["pause_reason"] is None             # 404/500 bez pauzy
    # hokej prešel -> jeho 59 zápasov ostáva; iné športy nemajú ani matches požiadavky
    assert status["fixtures"]["prematch"] == 59 and len(eng.views()) == 59
    assert all("ufo:tour:0w-" in p for p in fake.paths() if p.endswith("/matches"))
    _check_status(status)


def test_fixture_fields_dedupe_ehokej():
    """Deduplikácia podľa ID naprieč turnajmi; eHokej zápas si drží šport ufo:sprt:35."""
    real = _matches_all()
    cesko = [dict(f) for f in real[CESKO]["fixtures"]]
    dup = dict(cesko[0])                                   # 1xo-01h (Třinec - Liberec)
    cesko_rest = [f for f in cesko if f["id"] != dup["id"]]
    ahl_own = [dict(f) for f in real[AHL]["fixtures"]]
    ehokej = _ehokej_fixture()
    tid2 = "ufo:tour:test-d"
    items = [(CESKO, "1. Česko", 14, ("MATCHES",), HOCKEY),
             (tid2, "Test turnaj D", 3, ("MATCHES",), HOCKEY),
             (EHOKEJ_TOUR, "ESports Battle", 1, ("MATCHES",), HOCKEY)]
    fake = FakeFortuna(
        sports=_sports_only_hockey(18),
        tournaments={HOCKEY: _tournaments_payload(items)},
        matches={
            CESKO: _matches_payload(CESKO, cesko_rest + [dup, ehokej], declared=14),
            tid2: _matches_payload(tid2, ahl_own + [dup], declared=3),
            EHOKEJ_TOUR: _matches_payload(EHOKEJ_TOUR, [ehokej], declared=1, sport=EHOKEJ_SPORT),
        },
        overview=_load("overview_prematch.json"))
    fake.overview[FIX_EHOKEJ] = [_market(f"ufo:mkt:{FIX_EHOKEJ}-01", FIX_EHOKEJ)]
    for fx in cesko_rest + ahl_own + [dup]:
        fake.overview.setdefault(fx["id"], [_market(f"ufo:mkt:{fx['id']}-00", fx["id"])])
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 10_000)
    views = eng.views()
    ids = [v.fixture.id for v in views]
    assert len(ids) == len(set(ids)) == len(cesko_rest) + 1 + 1 + len(ahl_own), (len(ids), len(set(ids)))
    by_id = {v.fixture.id: v for v in views}
    td = by_id[FIX_1XO]
    assert td.fixture.home == "Třinec" and td.fixture.away == "Liberec"
    assert td.fixture.start_ms == 1794585600000
    assert td.fixture.link == "https://www.ifortuna.sk/stavkovanie/hokej/cesko-2/1-cesko/trinec-liberec"
    assert td.league == "1. Česko"
    assert by_id[FIX_EHOKEJ].fixture.sport_id == EHOKEJ_SPORT
    assert by_id[FIX_EHOKEJ].fixture.kind == "PREMATCH"
    assert sum(1 for c in fake.params_for(OVERVIEW_PATH) if c["fixtureIds"] == FIX_1XO) == 1
    # zmizne z jedného turnaja (v druhom zostáva) -> zápas zostáva
    fake.matches[tid2] = _matches_payload(tid2, ahl_own, declared=2)
    clock.tick(1_000)
    eng.run_cycle(clock.t + 10_000)
    assert FIX_1XO in {v.fixture.id for v in eng.views()}
    # zmizne zo všetkých -> odstráni sa
    fake.matches[CESKO] = _matches_payload(CESKO, cesko_rest, declared=13, features=("MATCHES", "OUTRIGHTS"))
    clock.tick(1_000)
    eng.run_cycle(clock.t + 10_000)
    assert FIX_1XO not in {v.fixture.id for v in eng.views()}
    assert eng.status()["fixtures"]["removed"] >= 1


def test_other_kinds_counted_not_scheduled():
    """LIVE/neznámy druh sa počíta, ale neplánuje na trhy a nie je vo views()."""
    tid = "ufo:tour:test-k"
    fixtures = [_fixture("ufo:mtch:test-k1", "A - B", "A", "B", 1_794_585_600_000, tid),
                _fixture("ufo:mtch:test-k2", "C - D", "C", "D", 1_794_585_600_000, tid, kind="LIVE"),
                _fixture("ufo:mtch:test-k3", "E - F", "E", "F", 1_794_585_600_000, tid, kind=None)]
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test K", 3, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={"ufo:mtch:test-k1": [_market("ufo:mkt:test-k1-01", "ufo:mtch:test-k1")]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 10_000)
    status = eng.status()
    assert status["fixtures"]["known"] == 3
    assert status["fixtures"]["prematch"] == 1 and status["fixtures"]["other_kind"] == 2
    views = eng.views()
    assert [v.fixture.id for v in views] == ["ufo:mtch:test-k1"]
    assert len(fake.params_for(OVERVIEW_PATH)) == 1


def test_market_counts_and_issues():
    """Počty open/suspended/invalid vrátane chýb parsovania (nič sa nestratí ticho)."""
    tid = "ufo:tour:test-m"
    fid = "ufo:mtch:test-m1"
    good = _market(f"ufo:mkt:{fid}-01", fid)
    mixed = _market(f"ufo:mkt:{fid}-02", fid, name="Víťaz zápasu",
                    outcomes=(("1", 1.8), ("2", 1.0, "SUSPENDED"), ("X", None, "OPEN")))
    broken = {"fixtureId": fid, "name": "Bez ID", "outcomes": []}
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test M", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     1_794_585_600_000, tid)])},
                       overview={fid: [good, mixed, broken]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 10_000)
    view = eng.views()[0]
    assert len(view.markets) == 2                       # trh bez ID sa nezaradí
    status = eng.status()
    assert status["markets"]["total"] == 2 and status["markets"]["open"] == 2
    assert status["outcomes"]["total"] == 6
    assert status["outcomes"]["open"] == 4 and status["outcomes"]["suspended"] == 1
    assert status["outcomes"]["invalid"] == 1           # OPEN bez platného kurzu
    assert status["issues"]["invalid_markets"] == 1 and status["issues"]["invalid_odds"] == 1
    _check_status(status)


def test_detail_success_and_authoritative_replace():
    """Detail vráti plný zoznam (41 trhov / 135 výsledkov); kratší zoznam chýbajúce trhy vymaže."""
    body = _load("detail_1xn-0bo.json")["1371"]["body"]
    tid = "ufo:tour:test-1"
    fx = _ehokej_fixture()
    fx["id"] = FIX_1XN
    fx["tournamentId"] = tid
    fx["sportId"] = HOCKEY
    fx["seoName"] = "test-1xn"
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test 1", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [fx])}, detail={FIX_1XN: body})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 10_000)
    view = eng.views()[0]
    assert view.fixture.id == FIX_1XN and view.markets_endpoint == "detail"
    assert len(view.markets) == 41 and sum(len(m.outcomes) for m in view.markets) == 135
    status = eng.status()
    assert status["markets"]["total"] == 41 and status["outcomes"]["total"] == 135
    assert status["outcomes"]["open"] == 117 and status["outcomes"]["suspended"] == 18
    assert status["outcomes"]["invalid"] == 0
    assert status["markets"]["mode"] == "detail" and status["markets"]["detail_supported"] is True
    assert status["complete"] is True
    # autoritatívna náhrada: kratší detail -> zmiznú trhy, ktoré v odpovedi nie sú
    keep = body[:5]
    fake.detail[FIX_1XN] = keep
    clock.tick(4_000)
    eng.run_cycle(clock.t + 10_000)
    markets = eng.views()[0].markets
    assert len(markets) == 5 and {m.id for m in markets} == {m["id"] for m in keep}
    assert eng.status()["markets"]["total"] == 5

    def details():
        return eng.status()["coverage"]["detail_results"]

    assert details() == {"unconfirmed": 0, "nonempty": 1, "empty": 0, "failed": 0}
    fake.detail[FIX_1XN] = []
    clock.tick()
    assert eng.refresh_fixture(FIX_1XN)
    assert not eng.views()[0].markets and details()["empty"] == 1

    fake.detail[FIX_1XN] = [{}]                  # poškodený detail nie je autoritatívna snímka
    clock.tick()
    assert not eng.refresh_fixture(FIX_1XN)
    assert not eng.views()[0].markets and details()["failed"] == 1

    fake.detail[FIX_1XN] = []
    old = eng._fetch_detail(FIX_1XN)
    fake.detail[FIX_1XN] = 500
    clock.tick()
    assert not eng.refresh_fixture(FIX_1XN)
    eng._apply_outcomes(old)                     # neskoré dokončenie staršieho čítania
    assert details() == {"unconfirmed": 0, "nonempty": 0, "empty": 0, "failed": 1}

    fake.detail[FIX_1XN] = 404
    fake.overview[FIX_1XN] = keep
    clock.tick(1000)
    assert eng.refresh_fixture(FIX_1XN)
    assert eng.views()[0].markets and details()["failed"] == 1


def test_detail_404_fallback_and_global_switch():
    """404 na detaile -> per-zápas prehľad hneď; po N pokusoch globálne prepnutie a jeden re-probe."""
    cfg = PrematchConfig(markets="detail", workers=1, detail_probe_failures=3, detail_reprobe_sec=600)
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, cfg)
    eng.run_cycle(clock.t + 10_000)
    detail_calls = [p for p in fake.paths() if p.startswith("/markets/api/v1_0/fixture/")]
    assert len(detail_calls) == 3, detail_calls
    status = eng.status()
    assert status["markets"]["detail_supported"] is False and status["markets"]["mode"] == "overview"
    assert status["markets"]["unsupported_streak"] == 3
    views = eng.views()
    assert len(views) == 59 and all(v.markets_endpoint == "overview" and v.markets for v in views)
    assert status["complete"] is True
    # po detail_reprobe_sec (a po intervale obnovy) jeden probe (znova 404) a ďalej prehľad
    clock.tick(4_000)
    eng.run_cycle(clock.t + 10_000)
    detail_calls = [p for p in fake.paths() if p.startswith("/markets/api/v1_0/fixture/")]
    assert len(detail_calls) == 4, detail_calls
    assert eng.status()["markets"]["mode"] == "overview"


def test_detail_404_overview_preference_expires():
    """Jeden 404 detailu zúži zápas na prehľad iba na detail_reprobe_sec; potom sa znova pýta detail a vráti všetky
    trhy (predtým platila preferencia prehľadu natrvalo -> zápas navždy iba s hlavnými trhmi)."""
    tid = "ufo:tour:test-p"
    f1, f2 = "ufo:mtch:test-p1", "ufo:mtch:test-p2"
    start = int((T0 + 48 * 3600) * 1000)

    def full(fid):
        return [_market(f"ufo:mkt:{fid}-{i:02d}", fid, name=f"Trh {i}", market_type=f"ufo:mtyp:0w-{i:02d}")
                for i in range(5)]

    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test P", 2, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(f1, "A - B", "A", "B", start, tid),
                                                            _fixture(f2, "C - D", "C", "D", start, tid)])},
                       overview={f1: full(f1)[:1], f2: full(f2)[:1]},
                       detail={f1: None, f2: full(f2)})
    clock = Clock(T0)
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1, detail_reprobe_sec=600, fit=False))
    eng.run_cycle(clock.t + 1_000)
    detail_f1 = f"/markets/api/v1_0/fixture/{f1}/markets"
    views = {v.fixture.id: v for v in eng.views()}
    assert views[f1].markets_endpoint == "overview" and len(views[f1].markets) == 1, views[f1]
    assert eng.status()["markets"]["detail_supported"] is True
    fake.detail[f1] = full(f1)                         # detail je znova dostupný
    clock.tick(300)                                    # ešte v okne preferencie: žiadny nový detail
    eng.run_cycle(clock.t + 1_000)
    assert fake.paths().count(detail_f1) == 1
    clock.tick(400)                                    # okno uplynulo -> detail ako prvá snímka, všetky trhy
    eng.run_cycle(clock.t + 1_000)
    assert fake.paths().count(detail_f1) == 2
    views = {v.fixture.id: v for v in eng.views()}
    assert views[f1].markets_endpoint == "detail" and len(views[f1].markets) == 5, views[f1]


def test_overview_batching_mismatch():
    """Dávka s chýbajúcim kľúčom: prítomné zápasy sa aplikujú, chýbajúci sa overí samostatne; keď samostatná
    odpoveď kľúč má, dávka vynechala existujúci zápas -> dávka sa zmenší (2 -> 1 = vypnuté), nič sa nestratí."""
    tid = "ufo:tour:test-b"
    f1, f2 = "ufo:mtch:test-b1", "ufo:mtch:test-b2"
    fixtures = [_fixture(f1, "A - B", "A", "B", 1_794_585_600_000, tid),
                _fixture(f2, "C - D", "C", "D", 1_794_589_200_000, tid)]
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test B", 2, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={f1: [_market("ufo:mkt:test-b1-01", f1)],
                                 f2: [_market("ufo:mkt:test-b2-01", f2)]})
    fake.overview_batch_first_only = True
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=2))
    eng.run_cycle(clock.t + 10_000)
    status = eng.status()
    assert status["markets"]["batching_disabled"] is True
    assert status["markets"]["batching_mismatches"] == 1
    calls = fake.params_for(OVERVIEW_PATH)
    assert sum(1 for c in calls if "," in c["fixtureIds"]) == 1, calls
    assert {c["fixtureIds"] for c in calls if "," not in c["fixtureIds"]} == {f2}
    assert all(len(v.markets) == 1 and v.markets[0].received_at is not None for v in eng.views())
    # ďalší cyklus už iba samostatne
    clock.tick(4_000)
    before = len(calls)
    eng.run_cycle(clock.t + 10_000)
    new_calls = fake.params_for(OVERVIEW_PATH)[before:]
    assert new_calls and all("," not in c["fixtureIds"] for c in new_calls), new_calls


def test_batch_missing_vanished_fixture_keeps_batch():
    """Zápas chýba v dávke aj v samostatnej odpovedi (zmizol z ponuky): dávka sa nezmenší, zoznam turnaja
    sa načíta znova a zápas bez snímky trhov bráni stavu complete."""
    tid = "ufo:tour:test-g"
    f1, f2, f3 = "ufo:mtch:test-g1", "ufo:mtch:test-g2", "ufo:mtch:test-g3"
    fixtures = [_fixture(fid, "A - B", "A", "B", 1_794_585_600_000 + i * 60_000, tid)
                for i, fid in enumerate((f1, f2, f3))]
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test G", 3, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={f1: [_market("ufo:mkt:test-g1-01", f1)], f2: [_market("ufo:mkt:test-g2-01", f2)]})
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0                 # každá požiadavka posunie čas
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=4))
    eng.run_cycle(clock.t + 10_000)
    status = eng.status()
    assert status["markets"]["batching_mismatches"] == 1 and status["markets"]["batching_disabled"] is False
    assert status["markets"]["overview_batch"] == 4, status["markets"]
    calls = fake.params_for(OVERVIEW_PATH)
    assert [c["fixtureIds"] for c in calls] == [f"{f1},{f2},{f3}", f3], calls
    assert len(fake.params_for(MATCHES_PATH.format(tid=tid))) == 2   # pôvodný zoznam + overenie po zmiznutí
    assert {v.fixture.id for v in eng.views() if v.markets} == {f1, f2}
    assert status["complete"] is False and status["coverage"]["covered"] == 2, status["coverage"]


def test_out_of_order_guard():
    """Staršia odpoveď (menší started_at) nesmie prepísať novšiu množinu trhov."""
    tid, fid = "ufo:tour:test-o", "ufo:mtch:test-o1"
    old_market = _market(f"ufo:mkt:{fid}-old", fid)
    new_market = _market(f"ufo:mkt:{fid}-new", fid)

    class RacingFake(FakeFortuna):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.entered = threading.Event()
            self.release = threading.Event()
            self.detail_calls = 0

        def get(self, url, params=None, timeout=None, stream=False, **_kw):
            if _RE_DETAIL.match(url[len(BASE):]) and self.detail_calls == 0:
                self.detail_calls = 1
                self.entered.set()
                assert self.release.wait(5.0)
                return _Resp(200, [old_market])
            if _RE_DETAIL.match(url[len(BASE):]):
                self.detail_calls += 1
            return super().get(url, params, timeout)

    fake = RacingFake(sports=_sports_only_hockey(1),
                      tournaments={HOCKEY: _tournaments_payload([(tid, "Test O", 1, ("MATCHES",), HOCKEY)])},
                      matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                    1_794_585_600_000, tid)])},
                      detail={fid: [new_market]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    out: dict = {}

    def cycle():
        out["report"] = eng.run_cycle(clock.t + 100)

    thread = threading.Thread(target=cycle, daemon=True)
    thread.start()
    try:
        assert fake.entered.wait(5.0), "cyklus sa nedostal k detailu"
        clock.tick(50)                                  # novšia požiadavka má väčší started_at
        assert eng.refresh_fixture(fid) is True         # refresh_fixture z iného vlákna
    finally:
        fake.release.set()
        thread.join(10.0)
    assert not thread.is_alive()
    assert out["report"]["markets"]["skipped_outdated"] == 1, out["report"]
    assert eng.status()["outdated_skips"] == 1
    markets = eng.views()[0].markets
    assert [m.id for m in markets] == [new_market["id"]]
    assert markets[0].received_at == clock.t          # použila sa novšia odpoveď
    assert fake.detail_calls == 2, fake.detail_calls   # stará odpoveď prišla po novšej a zahodila sa
    assert out["report"]["stopped"] == "idle"


def test_overview_drops_vanished_overview_markets():
    """Prehľad je autoritatívny pre trhy z prehľadu: zmena línie (nové ID) alebo prázdne `[]` hneď odstráni
    starý trh. Trh z detailu s jednolíniovým overview typom zmizne tiež; trh z detailu, ktorého typ v prehľade
    nie je, ostáva so svojím pôvodným časom."""
    tid, fid = "ufo:tour:test-v", "ufo:mtch:test-v1"
    detail_only = _market(f"ufo:mkt:{fid}-det", fid, name="Počet gólov v zápase 5.5",
                          outcomes=(("Menej ako 5.5", 1.9), ("Viac ako 5.5", 1.9)), market_type="ufo:mtyp:0w-05")
    line_old = _market(f"ufo:mkt:{fid}-l35", fid, name="Handicap v zápase -1.5",
                       outcomes=(("1 (-1.5)", 2.1), ("2 (+1.5)", 1.7)), market_type="ufo:mtyp:0w-04")
    line_new = _market(f"ufo:mkt:{fid}-l25", fid, name="Handicap v zápase -0.5",
                       outcomes=(("1 (-0.5)", 1.6), ("2 (+0.5)", 2.3)), market_type="ufo:mtyp:0w-04")
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test V", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     1_794_585_600_000, tid)])},
                       detail={fid: [detail_only, line_old]}, overview={fid: [line_old]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 100)
    t_detail = clock.t
    assert {m.id for m in eng.views()[0].markets} == {detail_only["id"], line_old["id"]}
    # detail prestane fungovať -> prehľad: línia sa zmenila (nové ID)
    fake.detail[fid] = 404
    fake.overview[fid] = [line_new]
    clock.tick(500)
    assert eng.refresh_fixture(fid) is True
    markets = {m.id: m for m in eng.views()[0].markets}
    # line_old (z detailu) má rovnaký jednolíniový typ ako line_new -> línia sa zmenila, starý kurz nesmie žiť ďalej
    assert set(markets) == {detail_only["id"], line_new["id"]}, set(markets)
    assert markets[detail_only["id"]].received_at == t_detail and markets[line_new["id"]].received_at == clock.t
    # ďalší prehľad: línia sa znova zmenila -> predchádzajúci trh z prehľadu zmizne hneď
    fake.overview[fid] = [line_old]
    clock.tick(500)
    assert eng.refresh_fixture(fid) is True
    markets = {m.id: m for m in eng.views()[0].markets}
    assert set(markets) == {detail_only["id"], line_old["id"]}, set(markets)
    assert markets[line_old["id"]].received_at == clock.t and markets[line_old["id"]].endpoint == "overview"
    # prázdny prehľad: zmiznú všetky trhy z prehľadu, trh z detailu ostáva so starým časom
    fake.overview[fid] = []
    clock.tick(500)
    assert eng.refresh_fixture(fid) is True
    markets = {m.id: m for m in eng.views()[0].markets}
    assert set(markets) == {detail_only["id"]} and markets[detail_only["id"]].received_at == t_detail


def test_removal_only_after_successful_relist():
    """Odstránenie len po úspešnej autoritatívnej odpovedi; zlyhanie nič nemaže."""
    matches = _matches_all()
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=matches, overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    eng.run_cycle(clock.t + 10_000)
    assert len(eng.views()) == 59
    ahl_ids = {f["id"] for f in matches[AHL]["fixtures"]}
    # (a) turnaj zmizne z úspešného zoznamu -> aj jeho zápasy
    fake.tournaments[HOCKEY] = _tournaments(RECORDED - {AHL})
    clock.tick(200)
    eng.run_cycle(clock.t + 10_000)
    ids = {v.fixture.id for v in eng.views()}
    assert len(ids) == 57 and not (ids & ahl_ids)
    # (b) zlyhaný zoznam turnajov nesmie nič zmazať
    fake.tournaments[HOCKEY] = 500
    clock.tick(200)
    eng.run_cycle(clock.t + 10_000)
    assert len(eng.views()) == 57
    status = eng.status()
    assert status["complete"] is False and status["sports"]["tournaments"]["failed"] == 1
    assert any("turnaje športov zlyhali" in r for r in status["reasons"]), status["reasons"]
    # (c) turnaj zostáva v zozname, ale jeho matches už zápasy neobsahujú -> odstránia sa
    fake.tournaments[HOCKEY] = _tournaments(RECORDED - {AHL})
    fake.matches[NCAA] = _matches_payload(NCAA, [])          # autoritatívne prázdno
    clock.tick(1_000)
    eng.run_cycle(clock.t + 10_000)
    assert len(eng.views()) == 55
    # (c2) 404 = tiež prázdno: zápasy sa vrátia a potom zmiznú
    fake.matches[NCAA] = _matches_all()[NCAA]
    clock.tick(1_000)
    eng.run_cycle(clock.t + 10_000)
    assert len(eng.views()) == 57
    fake.matches[NCAA] = 404
    clock.tick(1_000)
    eng.run_cycle(clock.t + 10_000)
    assert len(eng.views()) == 55
    # (d) šport zmizne z úspešného zoznamu športov -> zmiznú všetky jeho dáta
    fake.sports = [s for s in _sports_only_hockey() if s["id"] != HOCKEY]
    clock.tick(400)
    eng.run_cycle(clock.t + 10_000)
    assert eng.views() == []
    status = eng.status()
    assert status["fixtures"]["known"] == 0 and status["tournaments"]["listed"] == 0
    assert status["sports"]["listed"] == 37
    _check_status(status)


def test_timeout_keeps_old_markets():
    """Timeout pri obnove: staré trhy aj staré časy zostávajú, čerstvosť sa nepredstiera."""
    class TimeoutOne(FakeFortuna):
        """Timeout pre jeden určený zápas, ale až od zapnutia `fail`."""
        def __init__(self, slow_fid, **kw):
            super().__init__(**kw)
            self.slow_fid = slow_fid
            self.fail = False

        def get(self, url, params=None, timeout=None, stream=False, **_kw):
            if (self.fail and url[len(BASE):] == OVERVIEW_PATH
                    and (params or {}).get("fixtureIds") == self.slow_fid):
                with self.lock:
                    self.calls.append((OVERVIEW_PATH, dict(params)))
                raise requests.exceptions.Timeout("test")
            return super().get(url, params, timeout)

    slow = FIX_1XO
    fake = TimeoutOne(slow, sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                      matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    eng.run_cycle(clock.t + 10_000)
    before = {v.fixture.id: (v.markets_at, tuple((m.id, m.received_at) for m in v.markets))
              for v in eng.views()}
    assert before[slow][0] is not None
    fake.fail = True
    clock.tick(4_000)
    report = eng.run_cycle(clock.t + 10_000)
    assert report["markets"]["failed"] == 1, report
    views = {v.fixture.id: v for v in eng.views()}
    assert len(views) == 59
    slow_view = views[slow]
    assert (slow_view.markets_at, tuple((m.id, m.received_at) for m in slow_view.markets)) == before[slow]
    others = [fid for fid in views if fid != slow]
    assert all(views[fid].markets_at > before[fid][0] for fid in others)
    status = eng.status()
    assert status["fixtures"]["overdue"] == 1 and status["fixtures"]["fresh"] == 58
    # okamžite sa neopakuje (retry backoff)
    requests_before = len(fake.calls)
    eng.run_cycle(clock.t + 10_000)
    assert len(fake.calls) == requests_before
    _check_status(status)


def test_missing_tournaments_recheck_sports_without_assuming_removal():
    fake = FakeFortuna(sports=_sports_only_hockey(2), tournaments={HOCKEY: _tournaments({AHL})},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"
    ids = {v.fixture.id for v in eng.views()}
    fake.tournaments[HOCKEY] = 404
    clock.tick(181)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    assert fake.paths().count(SPORTS_PATH) == 2  # rodič stále hlási hokej
    assert {v.fixture.id for v in eng.views()} == ids
    clock.tick(60)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    assert fake.paths().count(SPORTS_PATH) == 2  # ďalšia 404 nezrýchľuje /sports
    fake.sports = _sports_only_hockey(0)
    clock.tick(59)  # pôvodná obnova /sports v čase 300, nie až 481
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"
    assert not eng.views()


def test_missing_matches_recheck_parent_without_immediate_child_retry():
    fake = FakeFortuna(sports=_sports_only_hockey(2), tournaments={HOCKEY: _tournaments({AHL})},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, matches_ttl=90))
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"
    ids = {v.fixture.id for v in eng.views()}
    fake.matches[AHL] = 404
    clock.tick(91)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    fake.matches[AHL] = _matches_all()[AHL]
    clock.tick(59)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    clock.tick(1)
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"
    assert {v.fixture.id for v in eng.views()} == ids


def test_withdrawn_shell_reconciled_before_child_retry():
    fake = FakeFortuna(sports=_sports_only_hockey(2), tournaments={HOCKEY: _tournaments({AHL})},
                       matches={AHL: 404})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    fake.tournaments[HOCKEY] = _tournaments(set())
    clock.tick(6)
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"
    assert sum(p.endswith("/matches") for p in fake.paths()) == 1
    eng.close()


def test_early_recheck_does_not_delay_regular_catalogue():
    fake = FakeFortuna(sports=_sports_only_hockey(2), tournaments={HOCKEY: _tournaments({AHL})},
                       matches={AHL: 404})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    clock.tick(60)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    assert not eng.status()["coverage"]["discovery_complete"]
    clock.tick(60)
    assert eng.run_cycle(clock.t + 10)["state"] == "DEGRADED"
    assert sum(p.endswith("/matches") for p in fake.paths()) == 2
    fake.tournaments[HOCKEY] = _tournaments(set())
    clock.tick(60)
    assert eng.run_cycle(clock.t + 10)["state"] == "OK"


def test_positive_tournament_rechecks_empty_matches_on_parent_refresh():
    matches = _matches_all()
    expected = {f["id"] for f in matches[AHL]["fixtures"]}
    original = matches[AHL]
    matches[AHL] = 404
    fake = FakeFortuna(sports=_sports_only_hockey(len(expected)), tournaments={HOCKEY: _tournaments({AHL})},
                       matches=matches, overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    eng.run_cycle(clock.t + 10_000)
    assert not eng.views()
    assert not eng.status()["coverage"]["discovery_complete"]
    fake.matches[AHL] = original
    clock.tick(59)
    eng.run_cycle(clock.t + 10_000)
    assert not eng.views()
    clock.tick(1)
    eng.run_cycle(clock.t + 10_000)
    assert {v.fixture.id for v in eng.views()} == expected, "pozitívny turnaj zostal prázdny po obnove rodiča"


def test_positive_parent_rechecks_short_matches_without_removing_known_fixtures():
    matches = _matches_all()
    complete = matches[AHL]
    expected = {f["id"] for f in complete["fixtures"]}
    fake = FakeFortuna(sports=_sports_only_hockey(len(expected)),
                       tournaments={HOCKEY: _tournaments({AHL})},
                       matches=matches, overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, matches_ttl=900))
    eng.run_cycle(clock.t + 100)

    # Zmena deklarovaného počtu načíta zoznam, v ktorom dočasne chýbajú aj známe zápasy.
    new = _fixture("ufo:mtch:test-relist", "C - D", "C", "D", int((T0 + 5000) * 1000), AHL)
    declared = len(expected) + 1
    fake.tournaments[HOCKEY] = _tournaments({AHL}, counts={AHL: declared})
    fake.matches[AHL] = _matches_payload(AHL, [], declared=declared)
    clock.tick(301)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == expected
    assert not eng.status()["coverage"]["discovery_complete"]

    fake.matches[AHL] = _matches_payload(AHL, [*complete["fixtures"], new])
    clock.tick(61)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == expected  # ešte bez nového potvrdenia rodiča
    clock.tick(140)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == expected | {new["id"]}


def test_matches_refetch_on_count_change():
    """Zmena fixturesCount v zozname turnajov vynúti matches aj pred TTL; delta bez OUTRIGHTS = incomplete."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    eng.run_cycle(clock.t + 10_000)
    before = [p for p in fake.paths() if p.endswith("/matches")]
    fake.tournaments[HOCKEY] = _tournaments(RECORDED, counts={AHL: 3})
    fake.matches[AHL] = _matches_payload(AHL, _matches_all()[AHL]["fixtures"], declared=3)
    clock.tick(200)                                    # obnoví sa len zoznam turnajov
    eng.run_cycle(clock.t + 10_000)
    match_calls = [p for p in fake.paths() if p.endswith("/matches")][len(before):]
    assert match_calls == [f"/structure/api/v1_0/tournament/{AHL}/matches"], match_calls
    status = eng.status()
    mismatch = [m for m in status["tournaments"]["count_mismatches"] if m["tournament"] == AHL]
    assert mismatch and mismatch[0]["classification"] == "incomplete"
    assert mismatch[0]["declared"] == 3 and mismatch[0]["received"] == 2
    assert status["complete"] is False
    assert any("nedoručil všetky zápasy" in r for r in status["reasons"]), status["reasons"]


def test_config_filters():
    """Filter športov/turnajov: ostatné sa nefetchujú a pokrytie ostáva úplné."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    cfg = PrematchConfig(markets="overview", sports=(HOCKEY,), tournaments=(AHL,))
    eng = engine_for(fake, clock, cfg)
    eng.run_cycle(clock.t + 10_000)
    status = eng.status()
    assert status["sports"]["filtered"] == 37 and status["sports"]["with_matches"] == 1
    assert status["tournaments"]["listed"] == 9 and status["tournaments"]["filtered"] == 8
    assert status["tournaments"]["fetched_ok"] == 1
    assert len(eng.views()) == 2 and status["complete"] is True
    assert [p for p in fake.paths() if p.endswith("/tournaments")] == \
        [f"/structure/api/v1_0/sport/{HOCKEY}/tournaments"]
    assert [p for p in fake.paths() if p.endswith("/matches")] == \
        [f"/structure/api/v1_0/tournament/{AHL}/matches"]


def test_fit_scales_detail_tiers_to_budget():
    """fit: pri ponuke nad kapacitu sa pásma detailu natiahnu tak, aby plán (detail + štruktúra) vyšiel presne na
    kapacitu, pomer pásiem zostane (bližší zápas stále častejšie); pevné pásma trvalo prekračujú
    kapacitu (živý test 27. 11.: dopyt 4,77 pri 4 req/s). Pri malej ponuke najviac 2× rýchlejšie než pásma,
    pri veľkej najviac FIT_MAX_SCALE× pomalšie; spomalenie po 429/503 ani timeouty výpadku plán (ani `max_age`)
    nenaťahujú."""
    from surebet.fortuna.prematch import FIT_MAX_SCALE
    tid = "ufo:tour:test-f"
    near = int((T0 + 1800) * 1000)
    far = int((T0 + 48 * 3600) * 1000)
    ids = [f"ufo:mtch:test-f{i}" for i in range(300)]
    fixtures = [_fixture(fid, "A - B", f"A{i}", f"B{i}", near if i < 50 else far, tid) for i, fid in enumerate(ids)]
    tiers = ((1, 120), (None, 600))

    def run(fit, min_interval):
        fake = FakeFortuna(sports=_sports_only_hockey(len(ids)),
                           tournaments={HOCKEY: _tournaments_payload([(tid, "Test F", len(ids), ("MATCHES",), HOCKEY)])},
                           matches={tid: _matches_payload(tid, fixtures)},
                           detail={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in ids})
        clock = Clock(T0)
        http = FortunaHTTP(BASE, min_interval=min_interval, session=fake, clock=clock,
                           rate_wait=lambda key, interval: None)
        eng = PrematchEngine(http, PrematchConfig(markets="detail", workers=1, tiers=tiers, fit=fit, side_batch=1),
                             clock=clock)  # side_batch 1: mierka je čisto mechanika detailu, test meria len ju
        eng.run_cycle(clock.t + 10_000)
        views = {v.fixture.id: v for v in eng.views()}
        assert len(views) == len(ids)
        pair = lambda: (eng.refresh_interval(views[ids[0]].fixture, clock.t),
                        eng.refresh_interval(views[ids[-1]].fixture, clock.t))
        return eng, pair

    # pevné pásma chcú 50/120 + 250/600 ≈ 0,83 detailu/s, kapacita 0,25 req/s
    eng, pair = run(False, 4.0)                         # 0,25 req/s
    assert eng.status()["schedule"]["overloaded"] is True and pair() == (120, 600), pair()
    eng, pair = run(True, 4.0)
    schedule, (i_near, i_far) = eng.status()["schedule"], pair()
    assert schedule["overloaded"] is False, schedule
    assert abs(schedule["demand_rps"] - 0.25) < 0.005, schedule
    assert i_near > 120 and abs(i_far / i_near - 5.0) < 1e-6, (i_near, i_far)
    eng.http.interval = 8.0                             # adaptívne spomalenie po 429/503
    eng._fit = eng._capacity = None
    assert pair() == (i_near, i_far), pair()           # plán ani max_age sa výpadkom nenafúknu
    eng.http.interval = 4.0
    fake, clock = eng.http.session, eng.clock
    clock.tick(301)                                    # úspešné čítania (latencia 0) mimo okna metriky 300 s
    eng._fit = eng._capacity = None
    base = pair()
    fake.clock, fake.tick = clock, 5.0
    for fid in ids[1:4]:                               # tri timeouty po 5 s: latencia p50 všetkých čítaní 5 s
        fake.raise_exc[f"/markets/api/v1_0/fixture/{fid}/markets"] = requests.exceptions.Timeout
        assert not eng.refresh_fixture(fid)
    fake.tick = 0.0
    eng._fit = eng._capacity = None
    assert pair() == base, (pair(), base)              # nominálna kapacita z latencie úspešných čítaní
    eng, pair = run(True, 10.0)                         # 0,1 req/s: potreba by bola ~9× -> strop
    assert pair() == (120 * FIT_MAX_SCALE, 600 * FIT_MAX_SCALE), pair()
    assert eng.status()["schedule"]["overloaded"] is True
    eng, pair = run(True, 0.1)                          # 10 req/s: ponuka malá -> 2× rýchlejšie, nie viac
    assert pair() == (60, 300), pair()


def test_fit_scale_accounts_for_detail_cap():
    """Regresia: `max_detail_age` reže aj natiahnuté pásmo, takže fit ho musí mať v mierke.
    Bázy 60/200 s, strop 300 s, rozpočet detailu 0,01 req/s: bez stropu by mierka 2,167 dala skutočný dopyt
    1/130 + 1/300 = 0,0110 (nad rozpočet); správna mierka je 2,5 → 150 s a 300 s (strop reže len vzdialené pásmo)."""
    tid = "ufo:tour:test-cap"
    near, far = "ufo:mtch:test-cap0", "ufo:mtch:test-cap1"
    ids = [near, far]
    fixtures = [_fixture(near, "A - B", "A", "B", int((T0 + 1800) * 1000), tid),
                _fixture(far, "C - D", "C", "D", int((T0 + 48 * 3600) * 1000), tid)]
    fake = FakeFortuna(sports=_sports_only_hockey(len(ids)),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test Cap", len(ids), ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       detail={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in ids})
    clock = Clock(T0)
    # 1/60 req/s; štruktúra (1 šport + 1 turnaj pri TTL) 0,0067 -> rozpočet detailu presne 0,01
    http = FortunaHTTP(BASE, min_interval=60.0, session=fake, clock=clock, rate_wait=lambda key, interval: None)
    cfg = PrematchConfig(markets="detail", workers=1, tiers=((1, 60), (None, 200)), max_detail_age=300,
                         side_batch=1, codebook_ttl=1e12)  # presná mierka: vedľajší kanál aj codebook dopyt vylúčené
    eng = PrematchEngine(http, cfg, clock=clock)
    eng.run_cycle(clock.t + 10_000)
    views = {v.fixture.id: v for v in eng.views()}
    assert abs(eng.refresh_interval(views[near].fixture, clock.t) - 150) < 0.01
    assert abs(eng.refresh_interval(views[far].fixture, clock.t) - 300) < 0.01   # jediné pásmo na strope
    schedule = eng.status()["schedule"]
    assert abs(schedule["fit_scale"] - 2.5) < 1e-3, schedule
    assert abs(schedule["demand_rps"] - 1 / 60.0) < 1e-3, schedule    # rozpočet minutý presne na kapacitu
    assert schedule["overloaded"] is False, schedule


def test_tiers_priority_and_no_starvation():
    """Poradie obnovy podľa (splatnosť, štart): blízke zápasy prvé, žiadne vyhladovanie."""
    tid = "ufo:tour:test-t"
    start_ms = int(T0 * 1000)
    f1, f2, f3 = "ufo:mtch:test-t1", "ufo:mtch:test-t2", "ufo:mtch:test-t3"
    fixtures = [_fixture(f1, "A - B", "A", "B", start_ms + 30 * 60_000, tid),
                _fixture(f2, "C - D", "C", "D", start_ms + 12 * 3_600_000, tid),
                _fixture(f3, "E - F", "E", "F", None, tid)]
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test T", 3, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in (f1, f2, f3)})
    clock = Clock(T0)
    fake.clock, fake.tick = clock, 1.0                 # každá požiadavka posunie čas
    tiers = ((1, 120), (6, 300), (24, 900), (None, 3600))   # pevné hodnoty, test meria poradie, nie defaulty
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, tiers=tiers))
    eng.run_cycle(clock.t + 5_000)
    order = [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)]
    assert order == [f1, f2, f3], order
    views = {v.fixture.id: v for v in eng.views()}
    assert eng.refresh_interval(views[f1].fixture, clock.t) == 120
    assert eng.refresh_interval(views[f2].fixture, clock.t) == 900
    assert eng.refresh_interval(views[f3].fixture, clock.t) == 3600
    # časy: t1 (30 min) -> 120 s, t2 (12 h) -> 900 s, t3 (bez štartu) -> 3600 s
    clock.tick(200)
    eng.run_cycle(clock.t + 5_000)
    assert [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)][3:] == [f1]
    clock.tick(800)                                    # t1 aj t2 sú splatné, t1 je viac zmeškaný
    eng.run_cycle(clock.t + 5_000)
    assert [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)][4:] == [f1, f2]
    clock.tick(3_000)                                  # splatné t2 aj t3: nikto nevyhladuje
    matches_before = len(fake.params_for(MATCHES_PATH.format(tid=tid)))
    eng.run_cycle(clock.t + 5_000)
    # t1 už začal (štart T0+30 min): PRE-MATCH obnova ho vynechá a zoznam turnaja sa načíta znova (LIVE/odklad)
    assert [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)][6:] == [f2, f3]
    assert len(fake.params_for(MATCHES_PATH.format(tid=tid))) == matches_before + 1
    # light = dvojnásobné intervaly, max = odhad kola (nikdy 0)
    light = PrematchEngine(eng.http, PrematchConfig(mode="light", markets="overview", tiers=tiers), clock=clock)
    assert light.refresh_interval(views[f1].fixture, clock.t) == 240
    assert light.refresh_interval(views[f2].fixture, clock.t) == 1800
    mx = PrematchEngine(eng.http, PrematchConfig(mode="max", markets="overview"), clock=clock)
    r1 = mx.refresh_interval(views[f1].fixture, clock.t)
    assert r1 > 0 and r1 == mx.refresh_interval(views[f2].fixture, clock.t)
    # max: všetko stále splatné, čistý round robin podľa najstaršej obnovy (začatý t1 vynechaný)
    eng_max = engine_for(fake, clock, PrematchConfig(mode="max", markets="overview", workers=1))
    eng_max.run_cycle(clock.t + 10_000)
    first = [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)][-2:]
    assert first == [f2, f3], first
    eng_max.run_cycle(clock.t + 10_000)
    second = [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)][-2:]
    assert second == [f2, f3], second


def _kind(path):
    return "s" if "/codebook/" in path else "m" if path.startswith(("/markets/",)) else "s"


def test_structure_refresh_does_not_starve_markets():
    """Reálny beh 17. 11. 2026: synchronizované TTL zoznamov zápasov zabrali 118 zo 119 požiadaviek za minútu.
    Objavovanie ide pred trhy, obyčajná obnova štruktúry len v dávke STRUCTURE_BURST, zvyšok po trhoch."""
    start_ms = int((T0 + 48 * 3600) * 1000)
    tids = [f"ufo:tour:test-s{i}" for i in range(4)]
    matches, overview = {}, {}
    for tid in tids:
        fixtures = [_fixture(f"{tid}-{n}".replace("tour", "mtch"), "A - B", "A", "B", start_ms, tid) for n in (1, 2)]
        matches[tid] = _matches_payload(tid, fixtures)
        overview.update({f["id"]: [_market(f"ufo:mkt:{f['id']}-01", f["id"])] for f in fixtures})
    fake = FakeFortuna(sports=_sports_only_hockey(8),
                       tournaments={HOCKEY: _tournaments_payload([(t, t, 2, ("MATCHES",), HOCKEY) for t in tids])},
                       matches=matches, overview=overview)
    clock = Clock(T0)
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=1))
    eng.run_cycle(clock.t + 5_000)
    first = [_kind(p) for p in fake.paths()]
    assert first == ["s"] * 7 + ["m"] * 8, first          # objavovanie (+ codebook športu) má prednosť pred trhmi
    before = len(fake.calls)
    clock.tick(3_601)                                      # splatné všetko: 6 zoznamov aj 8 zápasov
    report = eng.run_cycle(clock.t + 5_000)
    kinds = [_kind(p) for p in fake.paths()[before:]]
    assert kinds == ["s"] * 2 + ["m"] * 8 + ["s"] * 4, kinds
    assert report["complete"] is True and eng.status()["fixtures"]["fresh"] == 8
    # zmena počtu zápasov turnaja je objavovanie, nie obnova: ide pred splatné trhy aj bez žetónov
    fake.matches[tids[0]] = _matches_payload(tids[0], [_fixture("ufo:mtch:test-new", "C - D", "C", "D", start_ms,
                                                                tids[0])] + matches[tids[0]]["fixtures"])
    fake.overview["ufo:mtch:test-new"] = [_market("ufo:mkt:test-new-01", "ufo:mtch:test-new")]
    fake.tournaments[HOCKEY] = _tournaments_payload([(t, t, 3 if t == tids[0] else 2, ("MATCHES",), HOCKEY)
                                                     for t in tids])
    eng._structure_tokens = 0.0
    eng._tournaments[tids[0]].tournament = replace(eng._tournaments[tids[0]].tournament, fixtures_count=3)
    before = len(fake.calls)
    clock.tick(3_601)
    eng.run_cycle(clock.t + 5_000)
    assert fake.paths()[before] == MATCHES_PATH.format(tid=tids[0]), fake.paths()[before:]
    assert "ufo:mtch:test-new" in {v.fixture.id for v in eng.views()}


def test_ttl_refresh_waits_behind_due_markets_until_defer():
    """Zoznam zápasov starší ako TTL (900 s), ale mladší ako DEFER × TTL, počká za splatnými trhmi;
    zoznamy športov/turnajov po DEFER × TTL idú pred trhy (najviac BURST naraz)."""
    tid = "ufo:tour:test-d"
    fids = [f"ufo:mtch:test-d{i}" for i in range(3)]
    fixtures = [_fixture(f, "A - B", "A", "B", int((T0 + 3 * 3600) * 1000), tid) for f in fids]   # interval 300 s
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "D", 3, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={f: [_market(f"ufo:mkt:{f}-01", f)] for f in fids})
    clock = Clock(T0)
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=1))
    eng.run_cycle(clock.t + 5_000)
    before = len(fake.calls)
    clock.tick(1_000)
    eng.run_cycle(clock.t + 5_000)
    paths = fake.paths()[before:]
    assert set(paths[:2]) == {SPORTS_PATH, f"/structure/api/v1_0/sport/{HOCKEY}/tournaments"}, paths
    assert [_kind(p) for p in paths[2:]] == ["m"] * 3 + ["s"], paths
    assert paths[-1] == MATCHES_PATH.format(tid=tid), paths


def test_deadline_and_resume():
    """Deadline zastaví cyklus; ďalší cyklus pokračuje bez straty dát."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    fake.clock, fake.tick = clock, 2.0
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    report = eng.run_cycle(clock.t + 6.0)
    assert report["stopped"] == "deadline" and report["requests"] == 3, report
    assert report["structure"] == {"sports": 1, "tournaments": 1, "matches": 1, "outrights": 0,
                                    "races": 0, "codebook": 0, "failures": 0}
    assert report["complete"] is False and eng.status()["complete"] is False
    report2 = eng.run_cycle(clock.t + 5_000)
    assert report2["stopped"] == "idle" and report2["requests"] > 0, report2
    assert len(eng.views()) == 59 and eng.status()["complete"] is True
    # trhy len pre časť zápasov: discovery je úplné, dataset nie -> nikdy „complete“
    eng2 = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng2.run_cycle(clock.t + 6.0)
    eng2.run_cycle(clock.t + 20.0)
    status = eng2.status()
    cov = status["coverage"]
    assert cov["discovery_complete"] is True and 0 < cov["covered"] < cov["eligible"] == 59, cov
    assert status["complete"] is False and any("snímk" in r for r in status["reasons"]), status["reasons"]


class _SlowFake(FakeFortuna):
    """Fake s reálnou latenciou: jeden pomalý zápas, meria súbežnosť a prácu počas pomalej požiadavky."""

    def __init__(self, *args, slow=None, **kw):
        super().__init__(*args, **kw)
        self.slow, self.active, self.peak, self.during_slow, self.slow_active = slow, 0, 0, 0, False

    def get(self, url, params=None, timeout=None, stream=False, **_kw):
        is_slow = (params or {}).get("fixtureIds") == self.slow
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.slow_active |= is_slow
        try:
            time.sleep(0.4 if is_slow else 0.01)
            with self.lock:
                if is_slow:
                    self.slow_active = False
                elif self.slow_active and url.endswith(OVERVIEW_PATH):
                    self.during_slow += 1
            return super().get(url, params, timeout, stream)
        finally:
            with self.lock:
                self.active -= 1


def test_pipeline_bounded_concurrency_without_barrier():
    """Kĺzavé okno: najviac `workers` súbežných požiadaviek a pomalá odpoveď neblokuje ostatné sloty."""
    matches = _matches_all()
    first = min((f for p in matches.values() for f in p["fixtures"] if f["kind"] == "PREMATCH"),
                key=lambda f: (f["startDatetime"], f["id"]))["id"]
    fake = _SlowFake(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                     matches=matches, overview=_load("overview_prematch.json"), slow=first)
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=3), http_kw={"max_in_flight": 3})
    try:
        report = eng.run_cycle(clock.t + 10_000)
    finally:
        eng.close()
    assert report["complete"] is True and len(eng.views()) == 59
    assert fake.peak == 3, fake.peak
    assert fake.during_slow >= 10, fake.during_slow       # bariéra dávky by tu dala najviac 2


def test_close_returns_pending_cycle_immediately():
    """close() počas čakania na ďalšiu splatnú obnovu vráti run_cycle hneď (`closed`), nie až po deadline –
    inak adaptér pri stop() čaká 5 s na vlákno, ktoré ešte minute visí."""
    tid, fid = "ufo:tour:test-close", "ufo:mtch:test-close"
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test C", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       overview={fid: [_market(f"ufo:mkt:{fid}-01", fid)]})
    clock = Clock(T0)
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=1))
    assert eng.run_cycle(clock.t + 5_000)["stopped"] == "idle" and eng.views()
    calls = len(fake.paths())
    out: dict = {}

    def cycle():
        out["report"] = eng.run_cycle(clock.t + 5_000, until_idle=False)

    thread = threading.Thread(target=cycle, daemon=True)
    thread.start()
    time.sleep(0.1)                                # kolo čaká na najbližšiu splatnosť (overview 600 s)
    eng.close()
    thread.join(timeout=2.0)
    assert not thread.is_alive(), "run_cycle po close() čaká do deadline"
    assert out["report"]["stopped"] == "closed" and len(fake.paths()) == calls


def test_detail_mode_with_batched_overview_side_channel():
    """Detail mód + typovaný vedľajší kanál: dávky nesú marketTypeIds (únia typov športu), obnovujú hlavné trhy
    častejšie než detail a zlúčenie je aditívne – vrátený trh má nový kurz a čas odpovede, trh mimo prehľadu drží
    čas detailu a fixture-level markets_at/detail_at sa vedľajším kanálom neobnovia."""
    tid = "ufo:tour:test-s"
    fids = [f"ufo:mtch:test-s{i:02d}" for i in range(12)]
    start = int((T0 + 48 * 3600) * 1000)                # > 24 h: detail 3600 s, overview 600 s
    fixtures = [_fixture(fid, "A - B", "A", "B", start + i * 60_000, tid) for i, fid in enumerate(fids)]
    main = {fid: _market(f"ufo:mkt:{fid}-00", fid) for fid in fids}
    extra = {fid: _market(f"ufo:mkt:{fid}-05", fid, name="Počet gólov v zápase 5.5",
                          outcomes=(("Menej ako 5.5", 1.9), ("Viac ako 5.5", 1.9)), market_type="ufo:mtyp:0w-05")
             for fid in fids}
    fake = FakeFortuna(sports=_sports_only_hockey(12),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test S", 12, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={fid: [main[fid]] for fid in fids},
                       detail={fid: [main[fid], extra[fid]] for fid in fids})
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1, overview_batch=10))
    eng.run_cycle(clock.t + 10_000)
    batches = [q for q in fake.params_for(OVERVIEW_PATH) if "," in (q.get("fixtureIds") or "")]
    assert len(batches) == 1 and len(batches[0]["fixtureIds"].split(",")) == 12, batches   # side_batch 50
    typed = {t for t in batches[0]["marketTypeIds"].split(",") if t}
    assert typed == {"ufo:mtyp:0w-00", "ufo:mtyp:0w-05"}, batches[0]                        # únia typov športu
    assert sum(1 for p in fake.paths() if p != OVERVIEW_PATH and p.startswith("/markets/api/v1_0/fixture/")) == 12
    status = eng.status()
    assert status["coverage"]["with_detail"] == 12 and status["coverage"]["with_overview"] == 12
    assert status["complete"] is True and status["markets"]["overview_refresh"] is True
    assert status["markets"]["side"]["requests"] >= 1 and status["markets"]["side"]["markets_per_request"]
    assert status["markets"]["codebook"]["ok"] == 1 and status["markets"]["codebook"]["failed"] == []
    t_markets_at = {v.fixture.id: v.markets_at for v in eng.views()}
    t_detail = {v.fixture.id: v.detail_at for v in eng.views()}
    # o 700 s: overview (600 s) splatné, detail (3600 s) nie -> iba vedľajšia dávka; aditívne zlúčenie
    fake.overview[fids[0]] = [_market(f"ufo:mkt:{fids[0]}-00", fids[0], outcomes=(("1", 1.77), ("0", 3.0),
                                                                                   ("2", 2.0)))]
    clock.tick(700)
    before = len(fake.calls)
    eng.run_cycle(clock.t + 10_000)
    new = [p for p, q in fake.calls[before:] if p.startswith("/markets/")]
    assert new == [OVERVIEW_PATH], new
    view = next(v for v in eng.views() if v.fixture.id == fids[0])
    by_id = {m.id: m for m in view.markets}
    assert by_id[main[fids[0]]["id"]].endpoint == "overview"
    assert by_id[main[fids[0]]["id"]].outcomes[0].odds == 1.77
    assert by_id[main[fids[0]]["id"]].received_at == view.overview_at > view.detail_at
    assert by_id[extra[fids[0]]["id"]].received_at == t_detail[fids[0]] == view.detail_at
    assert view.markets_at == t_markets_at[fids[0]]                       # čas zápasu vedľajší kanál neobnovuje
    # vedľajší kanál vypnutý pri malej dávke (side_batch < OVERVIEW_SIDE_MIN_BATCH)
    fake2 = FakeFortuna(sports=fake.sports, tournaments=fake.tournaments, matches=fake.matches,
                        overview=dict(fake.overview), detail=dict(fake.detail))
    clock2 = Clock()
    fake2.clock, fake2.tick = clock2, 1.0
    eng2 = engine_for(fake2, clock2, PrematchConfig(markets="detail", workers=1, side_batch=2))
    eng2.run_cycle(clock2.t + 10_000)
    clock2.tick(700)
    eng2.run_cycle(clock2.t + 10_000)
    assert all(not q.get("marketTypeIds") for q in fake2.params_for(OVERVIEW_PATH))
    assert eng2.status()["markets"]["overview_refresh"] is False
    assert eng2.status()["coverage"]["with_detail"] == 12


def test_large_typed_batch_falls_back_after_uri_limit():
    ids = [f"ufo:mtch:test-{i:03d}" for i in range(200)]
    rows = [_fixture(f, "A - B", "A", "B", int((T0 + 100000) * 1000), AHL) for f in ids]
    markets = {f: [_market("m" + f, f)] for f in ids}
    fake = FakeFortuna(sports=_sports_only_hockey(200),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Liga", 200, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)}, detail=markets, overview=markets)
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1))
    try:
        eng.run_cycle(clock.t + 1000)
        batches = fake.params_for(OVERVIEW_PATH)
        assert len(batches) == 1 and set(batches[0]["fixtureIds"].split(",")) == set(ids)
        fake.http_codes[OVERVIEW_PATH] = (414, {})
        clock.tick(700)
        eng.run_cycle(clock.t + 1000)
        assert all(v.overview_at == T0 for v in eng.views())
        fake.http_codes.clear()
        clock.tick(61)
        before = len(fake.calls)
        eng.run_cycle(clock.t + 1000)
        assert [len(q["fixtureIds"].split(",")) for p, q in fake.calls[before:] if p == OVERVIEW_PATH] == [50] * 4
        assert all(v.overview_at == clock.t for v in eng.views())
    finally:
        eng.close()

    # Úspešná, ale orezaná odpoveď: ostatných 199 ID ostane v typovaných dávkach.
    fake.calls.clear()
    fake.overview_batch_first_only = True
    eng = engine_for(fake, clock, PrematchConfig(workers=1))
    try:
        def after_first_batch():
            if fake.params_for(OVERVIEW_PATH):
                fake.overview_batch_first_only = False

        fake.clock, fake.tick = clock, 1
        eng.run_cycle(clock.t + 1000, on_progress=after_first_batch)
        batches = fake.params_for(OVERVIEW_PATH)
        assert all(q.get("marketTypeIds") for q in batches)
        assert [len(q["fixtureIds"].split(",")) for q in batches] == [200, 50, 50, 50, 49]
    finally:
        eng.close()


def test_side_batch_type_union_cap_and_unioned_sports():
    """marketTypeIds = zoradená únia typov športov dávky; zápas, ktorého šport by cap prekročil, sa do dávky
    nepridá (jeho detail beží ďalej) a ani iná dávka ho nevezme, kým je únia nad capom."""
    tid = "ufo:tour:test-u"
    sport2 = "ufo:sprt:x1"
    fids = [f"ufo:mtch:test-u{i}" for i in range(3)]
    start = int((T0 + 48 * 3600) * 1000)
    fx = [_fixture(fids[0], "A - B", "A", "B", start, tid),
          _fixture(fids[1], "C - D", "C", "D", start, tid),
          _fixture(fids[2], "E - F", "E", "F", start, tid, sport=sport2)]
    types1 = [f"ufo:mtyp:0w-0{i}" for i in range(3)]
    types2 = [f"ufo:mtyp:x1-{i:02d}" for i in range(65)]                   # 65 > cap 64: presiahne aj samostatne
    fake = FakeFortuna(sports=_sports_only_hockey(3) + [{"id": sport2, "name": "Iný", "fixturesCount": 1,
                                                         "seoName": "iny", "features": [], "type": None}],
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test U", 3, ("MATCHES",), HOCKEY)]),
                                    sport2: _tournaments_payload([(tid, "Test U", 3, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fx)},
                       overview={fid: [] for fid in fids},
                       detail={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in fids})
    fake.codebook = {HOCKEY: types1, sport2: types2}
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 10_000)
    batches = [q for q in fake.params_for(OVERVIEW_PATH) if q.get("marketTypeIds")]
    assert len(batches) == 1, batches                                     # druhý šport sa do capu nezmestí
    got_ids = set(batches[0]["fixtureIds"].split(","))
    assert got_ids == {fids[0], fids[1]}, batches[0]
    assert batches[0]["marketTypeIds"] == ",".join(types1), batches[0]
    assert len(batches[0]["marketTypeIds"].split(",")) <= 64
    # menšia únia: jedna dávka zoberie oba športy a zoradí úniu typov
    fake.codebook[sport2] = types2[:2] + ["ufo:mtyp:0w-00"]               # únia 3 + 3 = 4 typy
    eng2 = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng2.run_cycle(clock.t + 10_000)
    both = [q for q in fake.params_for(OVERVIEW_PATH) if q.get("marketTypeIds")][-1]
    assert set(both["fixtureIds"].split(",")) == set(fids), both
    assert both["marketTypeIds"] == ",".join(sorted(set(types1) | set(fake.codebook[sport2]))), both


def test_side_codebook_failure_keeps_detail_only():
    """Zlyhanie codebooku športu (500): zápas nemá typovaný vedľajší kanál (žiadna požiadavka s marketTypeIds),
    detail beží ďalej a status hlási zlyhaný codebook bez pádu cyklu; oneskorený úspech kanál obnoví."""
    tid = "ufo:tour:test-k"
    fid = "ufo:mtch:test-k1"
    start = int((T0 + 48 * 3600) * 1000)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test K", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B", start, tid)])},
                       detail={fid: [_market(f"ufo:mkt:{fid}-01", fid)]})
    fake.codebook = {HOCKEY: 500}
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 10_000)
    assert fake.params_for("/markets/api/v1_0/codebook/")                 # codebook sa pýtal
    assert all(not q.get("marketTypeIds") for q in fake.params_for(OVERVIEW_PATH))
    view = next(iter(eng.views()))
    assert view.detail_at is not None and view.markets                    # detail beží
    status = eng.status()["markets"]["codebook"]
    assert status["failed"] == [HOCKEY] and status["ok"] == 0, status
    fake.codebook = {}                                                    # server sa uzdravil
    clock.tick(70)                                                        # STRUCTURE_RETRY_SEC 60
    eng.run_cycle(clock.t + 10_000)
    assert eng.status()["markets"]["codebook"]["ok"] == 1
    clock.tick(540)                                                       # splatnosť vedľajšieho kanála: detail_at + 600 s
    eng.run_cycle(clock.t + 10_000)
    assert any(q.get("marketTypeIds") for q in fake.params_for(OVERVIEW_PATH))


def test_adapter_overview_market_time_and_max_age():
    """Trh obnovený typovaným prehľadom má confirmed_at z času prehľadu (novší než zápas/detail); platnosť
    = 2 × max(60, overview interval jeho pásma), no trh z posledného detailu nevyprší skôr než by vypršal podľa
    detailu (typovaný prehľad ho môže v ďalšej dávke vynechať). Trh, ktorý detail nepotvrdil, má iba platnosť
    prehľadu; trhy mimo prehľadu držia čas a platnosť detailu."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    tid = "ufo:tour:test-a"
    fid = "ufo:mtch:test-a1"
    start = int((T0 + 48 * 3600) * 1000)                                  # detail 3600 s, overview 600 s
    main = _market(f"ufo:mkt:{fid}-00", fid)
    extra = _market(f"ufo:mkt:{fid}-05", fid, name="Počet gólov v zápase 5.5",
                    outcomes=(("Menej ako 5.5", 1.9), ("Viac ako 5.5", 1.9)), market_type="ufo:mtyp:0w-05")
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test A", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B", start, tid)])},
                       overview={fid: [main]}, detail={fid: [main, extra]})
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    eng.run_cycle(clock.t + 10_000)
    fresh = _market(f"ufo:mkt:{fid}-06", fid, name="Počet gólov v zápase 6.5",
                    outcomes=(("Menej ako 6.5", 1.5), ("Viac ako 6.5", 2.5)), market_type="ufo:mtyp:0w-05")
    fake.overview[fid] = [main, fresh]                                  # nová línia, ktorú detail ešte nevidel
    clock.tick(700)                                                       # overview splatný, detail nie
    eng.run_cycle(clock.t + 10_000)
    view = next(iter(eng.views()))
    assert view.overview_at > view.detail_at
    batch = adapter._prematch_batch(eng.status(), clock.t)
    fx = next(f for f in batch.fixtures if f.id == fid)
    by_key = {m.id: m for m in fx.markets}
    ov, det, new = by_key[main["id"]], by_key[extra["id"]], by_key[fresh["id"]]
    assert ov.confirmed_at == new.confirmed_at == view.overview_at > fx.confirmed_at == view.detail_at
    assert det.confirmed_at == view.detail_at
    assert det.max_age == 2 * 1800, det.max_age                          # detail: pásmo 1800, mierka >= 1
    assert ov.confirmed_at + ov.max_age == det.confirmed_at + det.max_age > ov.confirmed_at + 2 * 600
    assert new.max_age == 2 * 600, new.max_age


def test_untyped_overview_still_deletes_missing_markets():
    """Netypovaný prehľad (hlavný mód/probe) je autoritatívna podmnožina: trh chýbajúci v odpovedi zaniká.
    Regresia pravidla pred typovaným kanálom (typovaný vedľajší kanál nemaže)."""
    tid = "ufo:tour:test-n"
    fid = "ufo:mtch:test-n1"
    start = int((T0 + 48 * 3600) * 1000)
    two = [_market(f"ufo:mkt:{fid}-01", fid), _market(f"ufo:mkt:{fid}-02", fid)]
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test N", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B", start, tid)])},
                       overview={fid: two})
    clock = Clock()
    fake.clock, fake.tick = clock, 1.0
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 10_000)
    assert len(next(iter(eng.views())).markets) == 2
    fake.overview[fid] = two[:1]                                          # druhý trh z ponuky zmizol
    clock.tick(2_000)
    eng.run_cycle(clock.t + 10_000)
    view = next(iter(eng.views()))
    assert [m.id for m in view.markets] == [two[0]["id"]]


def test_hot_boost_shortens_interval():
    """boost() (surebet/overenie) skráti interval hlavného kanála na hot_interval, po hot_sec sa vráti."""
    tid = "ufo:tour:test-h"
    f1, f2 = "ufo:mtch:test-h1", "ufo:mtch:test-h2"
    start = int((T0 + 48 * 3600) * 1000)
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test H", 2, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(f1, "A - B", "A", "B", start, tid),
                                                            _fixture(f2, "C - D", "C", "D", start, tid)])},
                       overview={f1: [_market("ufo:mkt:test-h1-01", f1)], f2: [_market("ufo:mkt:test-h2-01", f2)]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, tiers=((None, 3600),)))
    eng.run_cycle(clock.t + 10_000)
    eng.boost([f2])
    views = {v.fixture.id: v for v in eng.views()}
    assert eng.refresh_interval(views[f2].fixture, clock.t) == 30
    assert eng.refresh_interval(views[f1].fixture, clock.t) == 3600
    clock.tick(40)
    before = len(fake.params_for(OVERVIEW_PATH))
    eng.run_cycle(clock.t + 10_000)
    assert [c["fixtureIds"] for c in fake.params_for(OVERVIEW_PATH)[before:]] == [f2]
    clock.tick(1_000)                                  # hot_sec 900 uplynulo, tier 3600 s ešte nie
    before = len(fake.params_for(OVERVIEW_PATH))
    eng.run_cycle(clock.t + 10_000)
    assert fake.params_for(OVERVIEW_PATH)[before:] == []


def test_boost_bounded_share_of_capacity():
    """boost: najviac HOT_SHARE kapacity (4 req/s × 0,25 × 30 s = 30 zápasov), inak desiatky surebetov vyhladujú
    ostatné zápasy; prednosť majú naposledy posilnené. Začaté zápasy do limitu nepatria (nevytlačia aktívne)."""
    tid = "ufo:tour:test-b"
    ids = [f"ufo:mtch:test-b{i}" for i in range(40)]
    soon = [f"ufo:mtch:test-bs{i}" for i in range(5)]
    start, start_soon = int((T0 + 48 * 3600) * 1000), int((T0 + 60) * 1000)
    fixtures = ([_fixture(fid, "A - B", f"A{i}", f"B{i}", start, tid) for i, fid in enumerate(ids)]
                + [_fixture(fid, "C - D", f"C{i}", f"D{i}", start_soon, tid) for i, fid in enumerate(soon)])
    fake = FakeFortuna(sports=_sports_only_hockey(len(fixtures)),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test B", len(fixtures), ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in ids + soon})
    clock = Clock()
    http = FortunaHTTP(BASE, min_interval=0.25, session=fake, clock=clock, rate_wait=lambda key, interval: None)
    eng = PrematchEngine(http, PrematchConfig(markets="overview", workers=1), clock=clock)
    eng.run_cycle(clock.t + 10_000)
    eng.boost(ids[:35])
    clock.tick(1)
    eng.boost(ids[35:])
    views = {v.fixture.id: v.fixture for v in eng.views()}
    hot = lambda: [fid for fid in ids if eng.refresh_interval(views[fid], clock.t) == 30]
    assert len(hot()) == 30 and set(ids[35:]) <= set(hot()), hot()
    before = hot()
    clock.tick(120)                                    # `soon` už začali (scanner ich ešte môže posilniť)
    eng.boost(soon)
    assert hot() == before, hot()


def test_detail_validity_fixed_at_confirmation():
    """max_age detailu = aktuálne pásmo × mierka z času potvrdenia (≥ 1): boost iných zápasov (iná mierka plánu)
    platnosť potvrdeného kurzu nepredĺži (neoživí vypršaný kurz) ani nezmení token exportu; mierka ide so snímkou
    `views()` (nový detail pred výpočtom veku starý kurz nepredĺži); pri malej ponuke (obnova 2× rýchlejšia)
    platnosť neklesne pod pevné pásmo."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    tid = "ufo:tour:test-v"
    near, far = int((T0 + 1800) * 1000), int((T0 + 48 * 3600) * 1000)
    ids = [f"ufo:mtch:test-v{i}" for i in range(300)]
    fixtures = [_fixture(fid, "A - B", f"A{i}", f"B{i}", near if i < 50 else far, tid) for i, fid in enumerate(ids)]

    def run(min_interval):
        fake = FakeFortuna(sports=_sports_only_hockey(len(ids)),
                           tournaments={HOCKEY: _tournaments_payload([(tid, "Test V", len(ids), ("MATCHES",), HOCKEY)])},
                           matches={tid: _matches_payload(tid, fixtures)},
                           detail={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in ids})
        clock = Clock(T0)
        http = FortunaHTTP(BASE, min_interval=min_interval, session=fake, clock=clock,
                           rate_wait=lambda key, interval: None)
        eng = PrematchEngine(http, PrematchConfig(markets="detail", workers=1, tiers=((1, 120), (None, 600)),
                                                  side_batch=1),
                             clock=clock)
        eng.run_cycle(clock.t + 10_000)
        return eng, clock, {v.fixture.id: v for v in eng.views()}

    eng, clock, views = run(4.0)                       # 0,25 req/s: ponuka nad kapacitu, mierka > 1
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    view = views[ids[-1]]
    fx, age = view.fixture, adapter._ages(view, clock.t)["detail"]
    valid, plan = eng.refresh_interval(fx, clock.t, hot=False), eng.refresh_interval(fx, clock.t)
    eng.boost(ids[:1])                                 # boost zaberie časť rozpočtu -> plán ostatných sa natiahne
    assert eng.refresh_interval(fx, clock.t) > plan
    assert eng.refresh_interval(fx, clock.t, hot=False) == valid, (valid, eng.refresh_interval(fx, clock.t, hot=False))
    assert eng.refresh_fixture(ids[-1])                # nový detail s väčšou mierkou medzi views() a výpočtom veku
    assert adapter._ages(view, clock.t)["detail"] == age, (age, adapter._ages(view, clock.t))
    fresh = next(v for v in eng.views() if v.fixture.id == ids[-1])
    assert fresh.detail_scale > view.detail_scale and adapter._ages(fresh, clock.t)["detail"] > age
    eng, clock, views = run(0.1)                       # 10 req/s: obnova 2× rýchlejšie, platnosť ako pevné pásmo
    fx = views[ids[-1]].fixture
    assert eng.refresh_interval(fx, clock.t) == 300 and eng.refresh_interval(fx, clock.t, hot=False) == 600


def test_overview_cooldown_expiry_reprobes_detail_after_earlier_detail():
    """Zápas s detailom, potom 404 (tu počas boostu) -> prehľad; po cooldown-e sa detail pýta hneď, aj keď od
    posledného detailu neuplynul interval (inak hlavný kanál nebol splatný a kurzy prehľadu vypršali). Zlyhaný probe
    (500) je jednorazový: späť na prehľad s jeho pásmom (inak 500 každú minútu). Platnosť kurzov prehľadu ostáva
    z role pri potvrdení: koniec cooldownu ju neskráti a zlyhaný probe nepredĺži (neoživí vypršané kurzy)."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    tid, fid = "ufo:tour:test-c", "ufo:mtch:test-c1"
    full = [_market(f"ufo:mkt:{fid}-{i:02d}", fid, name=f"Trh {i}", market_type=f"ufo:mtyp:0w-{i:02d}")
            for i in range(5)]
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test C", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       overview={fid: full[:1]}, detail={fid: full})
    clock = Clock(T0)
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1, detail_reprobe_sec=600, fit=False,
                                                 tiers=((None, 3600),), hot_sec=60, hot_interval=30))
    detail = f"/markets/api/v1_0/fixture/{fid}/markets"
    eng.run_cycle(clock.t + 1_000)
    fake.detail[fid] = None
    eng.boost([fid])
    clock.tick(31)
    eng.run_cycle(clock.t + 10)                        # boost -> detail splatný -> 404 -> prehľad
    assert fake.paths().count(detail) == 2
    assert {v.fixture.id: v for v in eng.views()}[fid].markets_endpoint == "overview"
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    overview_age = lambda: adapter._ages({v.fixture.id: v for v in eng.views()}[fid], clock.t)["overview"]
    valid = overview_age()
    assert valid == 7200, valid                        # potvrdený ako hlavný kanál: 2 × 3 600
    fake.detail[fid] = 500
    clock.tick(600)                                    # boost aj cooldown vypršali, od detailu len ~630 s z 3 600
    assert overview_age() == valid
    eng.run_cycle(clock.t + 10)                        # jednorazový probe -> 500
    assert fake.paths().count(detail) == 3
    fx = {v.fixture.id: v for v in eng.views()}[fid].fixture
    assert eng.refresh_interval(fx, clock.t, "overview") == 3600   # plán: prehľad je znova hlavný kanál
    assert overview_age() == valid
    clock.tick(120)
    eng.run_cycle(clock.t + 10)
    assert fake.paths().count(detail) == 3             # bez opakovania po MARKET_RETRY_SEC
    fake.detail[fid] = full
    clock.tick(600)                                    # ďalší cooldown vypršal
    eng.run_cycle(clock.t + 10)
    assert fake.paths().count(detail) == 4
    view = {v.fixture.id: v for v in eng.views()}[fid]
    assert view.markets_endpoint == "detail" and len(view.markets) == 5, view


def test_overview_role_from_request_time():
    """Hlavné overview odoslané tesne pred koncom 404 cooldownu a potvrdené po ňom ostáva hlavným kanálom: rola
    z času odpovede by ho zmenila na vedľajšie (platnosť 2 × 600 s), hoci po zlyhanom probe detailu je ďalšie
    overview plánované až podľa pásma hlavného kanála – zápas by vypadol z exportu ako zastaraný."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    tid, fid = "ufo:tour:test-r", "ufo:mtch:test-r1"
    full = [_market(f"ufo:mkt:{fid}-{i:02d}", fid, name=f"Trh {i}", market_type=f"ufo:mtyp:0w-{i:02d}")
            for i in range(5)]
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test R", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       overview={fid: full[:1]}, detail={fid: full})
    clock = Clock(T0)
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1, detail_reprobe_sec=600, fit=False,
                                                 tiers=((None, 3600),), hot_sec=900, hot_interval=30))
    eng.run_cycle(clock.t + 1_000)
    fake.detail[fid] = None
    eng.boost([fid])
    clock.tick(31)
    eng.run_cycle(clock.t + 10)                        # boost -> detail splatný -> 404 -> prehľad, cooldown 600 s
    end = eng._fixtures[fid].prefer_overview_until
    clock.tick(end - 0.5 - clock.t)                    # horúci zápas: hlavné overview splatné pred koncom cooldownu
    sent = []
    orig = fake.get

    def slow_overview(url, params=None, timeout=None, stream=False, **_kw):
        if url[len(BASE):] == OVERVIEW_PATH:
            sent.append(clock.t)
            clock.tick(1.0)                            # odpoveď príde 0,5 s po konci cooldownu
        return orig(url, params=params, timeout=timeout, stream=stream)

    fake.get = slow_overview
    fake.detail[fid] = 500
    eng.run_cycle(clock.t + 10)
    view = {v.fixture.id: v for v in eng.views()}[fid]
    assert len(sent) == 1 and sent[0] < end < view.overview_at, (sent, end, view.overview_at)
    assert FortunaAdapter(eng, clock=clock, threads=False)._ages(view, clock.t)["overview"] == 7200



def test_fit_counts_hot_overview_fallbacks():
    """Boostované zápasy s prehľadom namiesto detailu (404) idú do rozpočtu `fit` s hot_interval, nie s pásmom:
    inak plán (status demand) prekročí kapacitu. Bez potvrdeného detailu je max_age z pevného pásma (mierka 1), nie
    z globálnej mierky: boost iných zápasov inak menil token exportu a preposielal všetky zápasy bez detailu."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    tid = "ufo:tour:test-o"
    ids = [f"ufo:mtch:test-o{i}" for i in range(300)]
    start = int((T0 + 48 * 3600) * 1000)
    fixtures = [_fixture(fid, "A - B", f"A{i}", f"B{i}", start + (3_600_000 if i >= 270 else 0), tid)
                for i, fid in enumerate(ids)]                     # 404 zápasy až po úspešných detailoch
    fake = FakeFortuna(sports=_sports_only_hockey(len(ids)),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test O", len(ids), ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, fixtures)},
                       overview={fid: [_market(f"ufo:mkt:{fid}-01", fid)] for fid in ids},
                       detail={fid: None if i >= 270 else [_market(f"ufo:mkt:{fid}-01", fid)]
                               for i, fid in enumerate(ids)})
    clock = Clock(T0)
    http = FortunaHTTP(BASE, min_interval=0.25, session=fake, clock=clock, rate_wait=lambda key, interval: None)
    eng = PrematchEngine(http, PrematchConfig(markets="detail", workers=1, tiers=((None, 60),)), clock=clock)
    eng.run_cycle(clock.t + 10_000)
    fallback = [v for v in eng.views() if v.markets_endpoint == "overview"]
    assert len(fallback) == 30
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    ages = [adapter._ages(v, clock.t) for v in fallback]
    assert all(a == {"detail": 120.0, "overview": 120.0} for a in ages), ages[0]
    eng.boost(ids[270:])                               # 30 = limit boostu pri 4 req/s
    schedule = eng.status()["schedule"]
    assert schedule["overloaded"] is False and abs(schedule["demand_rps"] - 4.0) < 0.01, schedule
    assert schedule["fit_scale"] > 1 and [adapter._ages(v, clock.t) for v in fallback] == ages


def test_stale_detail_does_not_override_newer_overview():
    """Detail začatý pred aplikovaným overview: hlavné trhy z novšieho overview ostávajú, detail doplní ostatné."""
    tid, fid = "ufo:tour:test-r", "ufo:mtch:test-r1"
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test R", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     1_794_585_600_000, tid)])},
                       overview={fid: [_market(f"ufo:mkt:{fid}-00", fid, outcomes=(("1", 1.5), ("0", 3.0),
                                                                                  ("2", 2.0)))]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 10_000)                    # overview v čase T0
    clock.tick(10)
    assert eng.refresh_fixture(fid)                  # overview novší než rozpracovaný detail, ktorý začal už po objavení
    old_main = _market(f"ufo:mkt:{fid}-00", fid, outcomes=(("1", 9.0), ("0", 3.0), ("2", 2.0)))
    extra = _market(f"ufo:mkt:{fid}-05", fid, name="Počet gólov v zápase 5.5",
                    outcomes=(("Menej ako 5.5", 1.9), ("Viac ako 5.5", 1.9)), market_type="ufo:mtyp:0w-05")
    markets, _issues = parse_markets([old_main, extra], REST, "detail", clock.t, fixture_id=fid)
    applied, _failed, skipped = eng._apply_outcomes(
        [_FetchOutcome(fid, True, tuple(markets), "detail", clock.t - 5, clock.t, None, replace=True)])
    assert (applied, skipped) == (1, 0)
    by_id = {m.id: m for m in eng.views()[0].markets}
    assert by_id[old_main["id"]].outcomes[0].odds == 1.5 and by_id[old_main["id"]].endpoint == "overview"
    assert extra["id"] in by_id


def test_late_detail_only_keeps_newer_typed_overview_markets():
    """Čiastočný prehľad neprebije detail trhom zo staršej dávky ani ho nevráti do ponuky."""
    tid, fid = "ufo:tour:test-typed", "ufo:mtch:test-typed1"
    first, second, corrected, removed = (_market(f"ufo:mkt:{fid}-{i}", fid) for i in range(4))
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     1_794_585_600_000, tid)])},
                       detail={fid: [first, second, corrected, removed]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 10_000)

    def apply(endpoint, start, end, rows):
        markets, _ = parse_markets(rows, REST, endpoint, end, fixture_id=fid)
        clock.t = end
        applied, failed, skipped = eng._apply_outcomes(
            [_FetchOutcome(fid, True, tuple(markets), endpoint, start, end, None,
                           side=endpoint == "overview", typed=endpoint == "overview")])
        assert (applied, failed, skipped) == (1, 0, 0)

    t = clock.t
    apply("overview", t + 1, t + 5, [corrected, removed])
    apply("overview", t + 6, t + 7, [first])
    apply("overview", t + 8, t + 9, [second])
    apply("detail", t + 3, t + 10, [first, second, corrected])
    view, = eng.views()
    got = {m.id: (m.endpoint, m.received_at) for m in view.markets}
    assert got == {first["id"]: ("overview", t + 7), second["id"]: ("overview", t + 9),
                   corrected["id"]: ("detail", t + 10)}, got


def test_fallback_does_not_revive_untouched_side_market():
    """Čas a platnosť bočného trhu sa nemenia, keď 404 fallback potvrdí iný hlavný trh."""
    from ..bookmakers.fortuna.adapter import FortunaAdapter
    from ..ingestion import bridge
    from ..ingestion.store import OddsStore

    tid, fid = "ufo:tour:test-roles", "ufo:mtch:test-roles1"
    main = _market(f"ufo:mkt:{fid}-main", fid)
    side = _market(f"ufo:mkt:{fid}-side", fid, name="Počet gólov do rozhodnutia 6.5",
                   outcomes=(("Menej ako 6.5", 1.9), ("Viac ako 6.5", 1.9)), market_type="ufo:mtyp:0w-0f")
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       detail={fid: [main]}, overview={fid: [main]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1, fit=False))
    eng.run_cycle(clock.t + 10_000)
    adapter = FortunaAdapter(eng, clock=clock, threads=False)
    adapter.start()
    try:
        store = OddsStore()
        clock.tick(700)
        side_at = clock.t
        markets, _ = parse_markets([side], REST, "overview", side_at, fixture_id=fid)
        eng._apply_outcomes([_FetchOutcome(fid, True, tuple(markets), "overview", side_at, side_at, None,
                                          side=True, typed=True)])
        store.apply(adapter.collect()[0])
        before, _ = bridge.export(store, "FortunaSK", False, clock.t)
        assert before[0].markets["totals_6.5"]["over"][0].updated == side_at
        clock.tick(1_201)
        fake.detail[fid] = None
        assert adapter.refresh(fid)
        batch, = adapter.collect()
        fx, = batch.fixtures
        assert {m.id: (m.confirmed_at, m.max_age) for m in fx.markets} == {
            main["id"]: (clock.t, 3_600), side["id"]: (side_at, 1_200)}
        store.apply(batch)
        after, report = bridge.export(store, "FortunaSK", False, clock.t)
        assert set(after[0].markets) == {"h2h_regtime"}
        assert report.market_rejections["stale"] == 1
    finally:
        adapter.stop()


def test_older_detail_404_does_not_override_newer_success():
    """Oneskorený fallback zo staršieho 404 nesmie vyradiť obnovený detail."""
    tid, fid = "ufo:tour:test-late-404", "ufo:mtch:test-late-404-1"
    main = _market(f"ufo:mkt:{fid}-main", fid)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       detail={fid: [main]}, overview={fid: [main]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="detail", workers=1))
    eng.run_cycle(clock.t + 10_000)
    old_attempt = clock.t
    clock.tick(1)
    assert eng.refresh_fixture(fid)                     # novší úspešný detail
    clock.tick(1)
    markets, _ = parse_markets([main], REST, "overview", clock.t, fixture_id=fid)
    eng._apply_outcomes([_FetchOutcome(fid, True, tuple(markets), "overview", clock.t, clock.t, None,
                                      unsupported_detail=True, detail_result=(old_attempt, "failed"))])
    assert eng.views()[0].markets_endpoint == "detail"
    assert eng.refresh_fixture(fid)
    assert eng.views()[0].markets_endpoint == "detail"


def test_pause_429_and_403():
    """429 s Retry-After je prechodné a po vypršaní engine pokračuje; 403 je fail closed (aj bez STOP markera)."""
    def build():
        fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                           matches=_matches_all(), overview=_load("overview_prematch.json"))
        clock = Clock()
        return fake, clock, engine_for(fake, clock, PrematchConfig(markets="overview"))

    fake, clock, eng = build()
    fake.http_codes[SPORTS_PATH] = (429, {"Retry-After": "120"})
    report = eng.run_cycle(clock.t + 60)
    assert report["stopped"] == "paused" and report["paused"] is True and report["requests"] == 1, report
    status = eng.status()
    assert status["state"] == "PAUSED"
    assert status["http"]["pause_reason"] and "429" in status["http"]["pause_reason"]
    n = len(fake.calls)
    eng.run_cycle(clock.t + 60)
    assert len(fake.calls) == n                              # počas pauzy sa neposiela nič
    clock.tick(121)
    del fake.http_codes[SPORTS_PATH]
    eng.run_cycle(clock.t + 5_000)
    assert len(fake.calls) > n and eng.status()["state"] == "OK"
    fake2, clock2, eng2 = build()
    fake2.http_codes[SPORTS_PATH] = (403, {})
    report2 = eng2.run_cycle(clock2.t + 60)
    assert report2["stopped"] == "paused" and report2["requests"] == 1
    status2 = eng2.status()
    assert status2["state"] == "PAUSED" and status2["http"]["pause_reason"] == \
        "HTTP 403 – zastavené"
    n2 = len(fake2.calls)
    eng2.run_cycle(clock2.t + 60)
    assert len(fake2.calls) == n2
    clock2.tick(901)
    del fake2.http_codes[SPORTS_PATH]
    eng2.run_cycle(clock2.t + 5_000)
    assert len(fake2.calls) == n2 and eng2.views() == []      # 403 sa po pauze neobnoví (fail closed)
    # (c) zoznam športov trvalo zlyháva (500, bez pauzy) -> ERROR, nič sa nevymyslí
    fake3, clock3, eng3 = build()
    fake3.http_codes[SPORTS_PATH] = (500, {})
    eng3.run_cycle(clock3.t + 60)
    status3 = eng3.status()
    assert status3["state"] == "ERROR" and status3["complete"] is False, status3
    assert status3["reasons"] and "zoznam športov zlyhal" in status3["reasons"][0], status3["reasons"]
    assert eng3.views() == []


def test_views_thread_safety_and_progress():
    """views()/status() z iného vlákna počas cyklu; on_progress sa volá priebežne."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=4))
    errors: list = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                for view in eng.views():
                    assert isinstance(view, FixtureView)
                    assert isinstance(view.markets, tuple)
                    assert all(isinstance(m.received_at, float) for m in view.markets)
                _check_status(eng.status())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    progress: list = []
    try:
        report = eng.run_cycle(clock.t + 10_000, on_progress=lambda: progress.append(clock.t))
        clock.tick(4_000)
        eng.run_cycle(clock.t + 10_000, on_progress=lambda: progress.append(clock.t))
    finally:
        stop.set()
        thread.join(10.0)
    assert not errors, errors
    assert progress and len(progress) >= 10, progress
    assert report["complete"] is True and len(eng.views()) == 59
    assert eng.status()["fixtures"]["fresh"] == 59


def test_prematch_reports_freshness_pressure():
    """Skutočný tlak na čerstvosť (zápas po termíne) sa odovzdá transportu; splnený cieľ je ticho."""
    fake = FakeFortuna(sports=_sports_only_hockey(65), tournaments={HOCKEY: _tournaments(RECORDED)},
                       matches=_matches_all(), overview=_load("overview_prematch.json"))
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview"))
    eng.run_cycle(clock.t + 60)
    assert eng.http._demand is False                        # všetko čerstvé = žiadny tlak
    assert eng.http.stats()["adaptive_rate"]["workload"]["overdue"] == 0
    assert "adaptive_rate" in eng.status()["http"]
    clock.tick(100_000)
    eng.http._pause(10_000, "test")
    eng.run_cycle(clock.t + 60)
    assert eng.http._demand is True                         # zápasy sú po termíne
    status = eng.status()
    assert status["fixtures"]["overdue"] > 0
    assert status["http"]["adaptive_rate"]["workload"]["overdue"] == status["fixtures"]["overdue"]
    assert status["http"]["adaptive_rate"]["workload"]["pending"] == status["fixtures"]["never_fetched"]


def test_partial_tournament_catalogue_retains_previous_sport_inventory():
    a, b = "ufo:tour:test-page-a", "ufo:tour:test-page-b"
    ids = ("ufo:mtch:test-page-a", "ufo:mtch:test-page-b")
    items = [(tid, tid, 1, ("MATCHES",), HOCKEY) for tid in (a, b)]
    fake = FakeFortuna(sports=_sports_only_hockey(2), tournaments={HOCKEY: _tournaments_payload(items[:1])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 5000) * 1000), tid)])
                                for tid, fid in zip((a, b), ids)})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1))
    eng.run_cycle(clock.t + 100)
    fake.tournaments[HOCKEY] = dict(_tournaments_payload(items[1:]), pagingInfo={"hasNext": True})
    clock.tick(301)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == set(ids)
    assert not eng.status()["coverage"]["discovery_complete"]
    fake.sports = [{"invalid": True}]
    clock.tick(301)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == set(ids)
    assert not eng.status()["coverage"]["discovery_complete"]


def test_incomplete_listing_preserves_omitted_fixture():
    tid = "ufo:tour:test-partial"
    ids = ("ufo:mtch:test-pa", "ufo:mtch:test-pb", "ufo:mtch:test-pc")
    rows = [_fixture(fid, f"{i} - B", str(i), "B", int((T0 + 5000) * 1000), tid)
            for i, fid in enumerate(ids)]
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 2, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, rows[:2])})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, matches_ttl=90))
    eng.run_cycle(clock.t + 100)
    fake.matches[tid] = _matches_payload(tid, rows[1:], declared=3)
    clock.tick(100)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == set(ids)
    assert not eng.status()["coverage"]["discovery_complete"]


def test_first_partial_mixed_catalogue_reports_incomplete_without_coverage_loss():
    features = ("MATCHES", "OUTRIGHTS")
    fid = "ufo:mtch:test-mixed-partial"
    row = _fixture(fid, "A - B", "A", "B", int((T0 + 5000) * 1000), AHL)
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 2, features, HOCKEY)])},
                       matches={AHL: dict(_matches_payload(AHL, [row], 2, features), pagingInfo={"hasNext": True})})
    fake.outrights = {AHL: dict(_matches_payload(AHL, [], 2, features), pagingInfo={"hasNext": True})}
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1))
    eng.run_cycle(clock.t + 100)
    assert not eng.status()["coverage"]["discovery_complete"]
    assert [v.fixture.id for v in eng.views()] == [fid]


def test_priority_follows_market_capability_not_quote_availability():
    from ..bookmakers.fortuna.mapping import prematch_priority
    from ..ingestion import semantics
    from ..ingestion.contract import WINNER

    tid = "ufo:tour:test-priority"
    a, b = "ufo:mtch:test-pria", "ufo:mtch:test-prib"
    rows = [_fixture(fid, f"{fid} - B", fid, "B", int((T0 + 10000) * 1000), tid) for fid in (a, b)]
    eligible = _market("w", a, outcomes=(("1", 1.5, "SUSPENDED"), ("0", 3.0), ("2", 2.0)))
    raw = _market("x", b, name="Neznámy trh", market_type="test:unmapped")
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 2, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, rows)}, detail={a: [eligible], b: [raw]})
    clock = Clock()
    http = engine_for(fake, clock).http
    cfg = PrematchConfig(workers=1, fit=False, tiers=((None, 120),), overview_refresh=False)
    eng = PrematchEngine(http, cfg, clock=clock, priority=prematch_priority)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views() if v.detail_at is not None} == {a, b}
    clock.tick(700)  # prvý trh sa obnoví napriek už expirovanej cene, bez párovania/identity
    eng.run_cycle(clock.t + 100)
    views = {v.fixture.id: v for v in eng.views()}
    assert views[a].detail_at == clock.t and views[b].detail_at < clock.t
    fx, markets = views[a].fixture, views[a].markets
    original = semantics.SPORTS.pop("icehockey")
    try:
        assert prematch_priority(fx, markets)[0] == "unsupported_sport"
    finally:
        semantics.SPORTS["icehockey"] = original
    assert prematch_priority(fx, markets)[0] == "relevant"
    original_market = semantics.engine_market
    try:
        semantics.engine_market = lambda sport, sem: (None, "unsupported") if sem.family == WINNER else original_market(sport, sem)
        assert prematch_priority(fx, markets)[0] == "unsupported_markets"
    finally:
        semantics.engine_market = original_market
    assert prematch_priority(fx, markets)[0] == "relevant"
    status = eng.status()
    assert status["fixtures"]["overdue"] == sum(g["overdue"] for g in status["schedule"]["groups"].values())
    fake.detail[b] = [_market("new", b)]
    clock.tick(3000)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id: v for v in eng.views()}[b].detail_at == clock.t
    clock.tick(121)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id: v for v in eng.views()}[b].detail_at == clock.t


def test_cutoff_and_reschedule_require_new_detail():
    tid, fid = "ufo:tour:test-cutoff", "ufo:mtch:test-cutoff"
    row = _fixture(fid, "A - B", "A", "B", int((T0 + 30) * 1000), tid)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [row])}, detail={fid: [_market("m", fid)]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1, overview_refresh=False))
    eng.run_cycle(clock.t + 10)
    old = eng.views()[0]
    clock.tick(31)
    assert not eng.refresh_fixture(fid)  # ani overenie pred alertom nesmie po štarte poslať detail
    eng.run_cycle(clock.t + 10)
    assert eng.views()[0].fixture.kind == "PREMATCH" and eng.views()[0].detail_at == old.detail_at
    rescheduled = dict(row, startDatetime=int((T0 + 1000) * 1000))
    fake.matches[tid] = _matches_payload(tid, [rescheduled])
    fake.detail[fid] = 500
    clock.tick(1000 - 31 - 1)
    eng.run_cycle(clock.t + .5)
    view = eng.views()[0]
    assert view.fixture.start_ms == rescheduled["startDatetime"] and view.markets_at is None
    markets, _ = parse_markets([_market("late", fid)], REST, "overview", clock.t, fixture_id=fid)
    applied, _, _ = eng._apply_outcomes([_FetchOutcome(
        fid, True, tuple(markets), "overview", clock.t, clock.t, None,
        unsupported_detail=True, detail_result=(old.detail_at, "failed"))])
    assert applied == 0 and not eng.views()[0].markets


def test_reopened_outright_requires_new_confirmation():
    fid, tid = "ufo:otrt:test-reopen", AHL
    row = _fixture(fid, "Víťaz sezóny", None, None, int((T0 - 1000) * 1000), tid)
    row.pop("participants")
    features = ("OUTRIGHTS",)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, features, HOCKEY)])},
                       detail={fid: [_market("m", fid)]})
    fake.outrights = {tid: _matches_payload(tid, [row], 1, features)}
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1, matches_ttl=90, overview_refresh=False))
    eng.run_cycle(clock.t + 100)
    assert eng.views()[0].detail_at is not None
    fake.outrights[tid] = _matches_payload(tid, [dict(row, hasMarkets=False)], 1, features)
    clock.tick(91)
    eng.run_cycle(clock.t + 100)
    fake.outrights[tid] = _matches_payload(tid, [row], 1, features)
    fake.detail[fid] = 500
    clock.tick(91)
    eng.run_cycle(clock.t + 100)
    assert eng.views()[0].detail_at is None and not eng.views()[0].markets


def test_fallback_promotes_and_detail_only_confirmation_drives_queue_order():
    from ..bookmakers.fortuna.mapping import prematch_priority

    a, b, fallback = ("ufo:mtch:test-detail-a", "ufo:mtch:test-detail-b", "ufo:mtch:test-detail-c")
    rows = [_fixture(fid, "A - B", "A", "B", int((T0 + 5000 + i) * 1000), AHL)
            for i, fid in enumerate((a, b, fallback))]
    main = {fid: _market("w" + fid, fid) for fid in (a, b, fallback)}
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 3, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)},
                       detail={a: [main[a]], b: [main[b]], fallback: None},
                       overview={fallback: [main[fallback]]})
    clock = Clock()
    eng = PrematchEngine(engine_for(fake, clock).http, PrematchConfig(
        workers=1, fit=False, tiers=((None, 120),), overview_refresh=False), clock=clock, priority=prematch_priority)
    eng.run_cycle(clock.t + 100)
    assert eng.status()["schedule"]["groups"]["relevant"]["fixtures"] == 3
    clock.tick(110)
    markets, _ = parse_markets([main[a]], REST, "overview", clock.t, fixture_id=a)
    eng._apply_outcomes([_FetchOutcome(a, True, tuple(markets), "overview", clock.t, clock.t, None,
                                       side=True, typed=True)])
    clock.tick(11)
    task, = eng._market_tasks(clock.t, 1)
    assert task.kind == "detail" and task.fixtures == (b,)


def test_unified_spare_detail_yields_to_catalogue_and_due_work():
    from ..ingestion.freshness import PrematchFreshnessPolicy

    a, b, c = ("ufo:mtch:" + s for s in ("due", "spare", "background"))
    clock = Clock()
    rows = [_fixture(fid, "A - B", "A", "B", int((T0 + 100000) * 1000), AHL) for fid in (a, b, c)]
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Liga", 3, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)},
                       detail={fid: [_market("m" + fid, fid)] for fid in (a, b, c)})
    cfg = PrematchConfig(workers=1, overview_refresh=False, freshness=PrematchFreshnessPolicy(mode="unified_300s"))
    eng = engine_for(fake, clock, cfg, priority=lambda fx, ms: (
        "unsupported_sport" if fx.id == c else "relevant", None))
    try:
        eng.run_cycle(clock.t + 100)
        first = eng.view(c).detail_at
        st = eng._fixtures[a]
        deadline = st.detail_at + eng._scheduled_interval(st, "detail", clock.t)
        # Bez posunu cieľa dostane blížiaci sa termín prednosť pred bežným bonusom.
        assert eng._main_prio(st, deadline - 1) == (3, 1, deadline, float(st.fixture.start_ms))
        assert eng._main_prio(st, deadline)[0] == -1
        st.detail_retry_at = deadline + 1
        assert eng._main_prio(st, deadline - 1) is None
        st.detail_retry_at = 0
        clock.tick(170)
        assert eng.refresh_fixture(b)
        clock.tick(121)
        # A je splatný. Po katalógu čaká C dlhšie na voľný slot než predčasná obnova B.
        eng._structure_tokens = 0
        eng._structure_tokens_at = clock.t
        tasks = eng._take_tasks(clock.t, 4)
        assert [(t.kind, t.fixtures) for t in tasks] == [
            ("detail", (a,)), ("tournaments", ()), ("detail", (c,)), ("detail", (b,))]
        assert eng.view(c).detail_at == first
        from .prematch import _Task
        eng._release_fixtures((a, b, c))
        eng._urgent.append(_Task("overview", key=1, fixtures=(b,), probe=True))
        eng._rank_dirty = True
        tasks = eng._take_tasks(eng.view(b).detail_at + eng._scheduled_interval(eng._fixtures[b], "detail", clock.t) - 1, 8)
        assert [t.kind for t in tasks if b in t.fixtures] == ["overview"]
        assert eng._inflight_fx[b] == 1
    finally:
        eng.close()


def test_verified_overlap_spare_batch_and_active_detail():
    from ..ingestion.freshness import PrematchFreshnessPolicy
    from ..ingestion.overlap import OverlapConsumer

    active, shared, fuzzy, unrelated = ids = ["ufo:mtch:test-" + s for s in ("arb", "pair", "diag", "other")]
    clock = Clock()
    first = clock.t
    snapshot = {"schema": "surebet-overlap/1", "version": 1, "generated_at": first,
                   "ttl_sec": 60, "books": {"FortunaSK": {
                       f: {"bookmaker_count": 2, "identity_confidence": 1, "active_arb_candidate": f == active,
                           "compatible_market_families": int(f != unrelated),
                           "identity_provenance": "diagnostic_high" if f == fuzzy else "verified_anchor"}
                       for f in ids}}}

    class DelayedSignal(OverlapConsumer):
        def reload(self):
            return clock.t > first and self.apply(snapshot)

    overlap = DelayedSignal(clock=clock)
    rows = [_fixture(f, "A - B", "A", "B", int((clock.t + 100000) * 1000), AHL) for f in ids]
    markets = {f: [_market("m" + f, f)] for f in ids}
    fake = FakeFortuna(sports=_sports_only_hockey(4),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Liga", 4, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)}, detail=markets, overview=markets)
    cfg = PrematchConfig(workers=1, freshness=PrematchFreshnessPolicy(mode="unified_300s"))
    eng = engine_for(fake, clock, cfg, priority=lambda fx, ms: ("relevant", None), overlap=overlap)
    try:
        # Signál prišiel až po prvých detailoch, nie až v ďalšom 120 s cykle.
        def publish():
            if clock.t == first and all(eng.view(f).detail_at == first for f in ids):
                clock.tick(11)

        eng.run_cycle(first + 120, on_progress=publish)
        assert clock.t == first + 11
        assert eng.view(active).detail_at == clock.t
        assert eng.view(shared).overview_at == clock.t and eng.view(shared).detail_at == first
        assert all(eng.view(f).overview_at != clock.t and eng.view(f).detail_at == first for f in (fuzzy, unrelated))
        clock.tick(31)
        eng.run_cycle(clock.t + 10)
        assert eng.view(shared).detail_at == first
        clock.tick(14)
        eng.run_cycle(clock.t + 10)
        assert eng.view(shared).detail_at == clock.t
        assert eng.view(fuzzy).detail_at == eng.view(unrelated).detail_at == first
        clock.tick(10)
        assert not eng._take_tasks(clock.t, 4)
        # Ani vysoký limit nesmie povoliť bonus po výpadku reálnych potvrdení.
        clock.tick(160)
        snapshot.update(version=2, generated_at=clock.t)
        overlap.apply(snapshot)
        assert eng._fast_overlap(eng._fixtures[active], clock.t) is None
        # Staré pozadie a prechod na overview po 404 nemajú termín detailu 300 s.
        bg, fallback = eng._fixtures[fuzzy], eng._fixtures[unrelated]
        bg.priority = "unsupported_markets"
        fallback.prefer_overview_until = clock.t + 600
        bg.detail_at = fallback.detail_at = clock.t - 301
        eng._market_ok.extend([clock.t] * 120)
        eng._round_robin = (clock.t, 140)
        eng._rebuild_rank(clock.t)
        arb = eng._fixtures[active]
        arb.detail_at = arb.overview_at = clock.t - 10
        assert eng._main_prio(arb, clock.t)[:2] == (3, 0)
        eng._active_sent.extend([clock.t] * 2)
        assert eng._main_prio(arb, clock.t) is None
        assert eng._side_prio(arb, clock.t)[1][:2] == (3, 1)
        clock.tick(5)
        assert eng._main_prio(arb, clock.t)[:2] == (3, 0)
        fallback.prefer_overview_until = 0
        eng._rebuild_rank(clock.t)
        assert eng._fast_overlap(arb, clock.t) is None
    finally:
        eng.close()


def test_unified_policy_drives_real_detail_queue():
    from ..bookmakers.fortuna.mapping import prematch_priority
    from ..ingestion.freshness import PrematchFreshnessPolicy
    from ..ingestion.overlap import OverlapConsumer

    a, b = "ufo:mtch:shared", "ufo:mtch:fuzzy"
    clock = Clock()
    overlap = OverlapConsumer()
    overlap.apply({"schema": "surebet-overlap/1", "version": 1, "generated_at": clock.t,
                   "ttl_sec": 180, "books": {"FortunaSK": {
                       fid: {"bookmaker_count": 2, "identity_provenance": prov, "identity_confidence": .99}
                       for fid, prov in ((a, "verified_registry"), (b, "diagnostic_high"))}}})
    rows = [_fixture(fid, "A - B", "A", "B", int((clock.t + 5000) * 1000), AHL) for fid in (a, b)]
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 2, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)}, detail={fid: [_market("m", fid)] for fid in (a, b)})
    cfg = PrematchConfig(workers=1, fit=False, tiers=((None, 900),), overview_refresh=False)
    cfg.freshness = PrematchFreshnessPolicy(mode="unified_300s")
    eng = engine_for(fake, clock, cfg, priority=prematch_priority, overlap=overlap)
    eng.run_cycle(clock.t + 100)
    first = eng.view(b).detail_at
    clock.tick(61)
    eng.run_cycle(clock.t + 100)
    assert eng.view(a).detail_at == eng.view(b).detail_at == clock.t > first
    refreshed = clock.t
    clock.tick(181)  # po exspirácii signálu sa oba vrátia na 240 s
    eng.run_cycle(clock.t + 100)
    assert eng.view(a).detail_at == eng.view(b).detail_at == refreshed
    clock.tick(60)
    eng.run_cycle(clock.t + 100)
    assert eng.view(a).detail_at == eng.view(b).detail_at == clock.t
    eng.close()


def test_unified_saturated_queue_serves_first_detail_and_due_batch():
    from ..bookmakers.fortuna.mapping import prematch_priority
    from ..ingestion.freshness import PrematchFreshnessPolicy

    a, b, c = ("ufo:mtch:test-fair-" + s for s in "abc")
    clock = Clock()
    fixtures = [_fixture(fid, "A - B", "A", "B", int((T0 + 5000) * 1000), AHL) for fid in (a, b, c)]
    markets = {fid: [_market("m" + fid, fid)] for fid in (a, b, c)}
    fake = FakeFortuna(sports=_sports_only_hockey(3),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 3, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, fixtures)}, detail=markets, overview=markets)
    cfg = PrematchConfig(workers=1, fit=False, tiers=((None, 240),), overview_tiers=((None, 60),),
                         freshness=PrematchFreshnessPolicy(mode="unified_300s"))
    eng = engine_for(fake, clock, cfg, priority=prematch_priority)
    eng.run_cycle(clock.t + 100)
    clock.tick(140)
    assert eng.refresh_fixture(b)
    clock.tick(160)
    # C čaká od objavenia, B má prehľad splatný v +200 a A celý detail v +240.
    eng._fixtures[c].detail_at = None
    eng._rank_dirty = True
    tasks = eng._market_tasks(clock.t, 3)
    assert [(t.kind, t.fixtures) for t in tasks] == [("detail", (c,)), ("overview", (a, b))]
    eng.close()


def test_unified_overdue_detail_does_not_collapse_typed_side_channel():
    """Regresia kolapsu vedľajšieho kanála pri preťažení (produkcia 6. 12. 2026): do typovanej dávky sa brali
    len zápasy, ktorých detail nebol splatný – pri preťažení je splatný takmer vždy, takže najlacnejší kanál
    (~415 potvrdených trhov na požiadavku) zhasol presne vtedy, keď detail nestíhal (0,31 -> 0,05 req/s,
    hoci fit rezervuje jeho dopyt nepretržite). Dávka súťaží o kapacitu vlastnou splatnosťou (žiadna tvrdá
    priorita): detaily v rovnakom kole bežia ďalej a zápas, ktorého detail je práve rozpracovaný, slot
    v dávke neobsadí."""
    from ..bookmakers.fortuna.mapping import prematch_priority
    from ..ingestion.freshness import PrematchFreshnessPolicy

    a, b = "ufo:mtch:test-side-a", "ufo:mtch:test-side-b"
    clock = Clock()
    rows = [_fixture(fid, "A - B", "A", "B", int((T0 + 5000) * 1000), AHL) for fid in (a, b)]
    markets = {fid: [_market("m" + fid, fid)] for fid in (a, b)}
    fake = FakeFortuna(sports=_sports_only_hockey(2),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 2, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, rows)}, detail=markets, overview=markets)
    cfg = PrematchConfig(workers=1, fit=False, tiers=((None, 240),), overview_tiers=((None, 60),),
                         freshness=PrematchFreshnessPolicy(mode="unified_300s"))
    eng = engine_for(fake, clock, cfg, priority=prematch_priority)
    eng.run_cycle(clock.t + 100)
    before = len(fake.calls)
    clock.tick(400)                                   # detail splatný od +240, prehľad od +60: trvalý tlak
    eng.run_cycle(clock.t + 100)
    batches = [q for p, q in fake.calls[before:]
               if p == OVERVIEW_PATH and q.get("marketTypeIds")]
    assert batches and set(batches[0]["fixtureIds"].split(",")) == {a, b}, batches
    details = {p.rsplit("/", 2)[-2] for p, _q in fake.calls[before:] if "/fixture/" in p}
    assert details == {a, b}                          # dávka detail nevytlačí: oba bežia v tom istom kole
    eng.close()


def test_adaptive_change_rate_cannot_renew_unchanged_quotes():
    fid = "ufo:mtch:test-adaptive-validity"
    row = _fixture(fid, "A - B", "A", "B", int((T0 + 10000) * 1000), AHL)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(AHL, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={AHL: _matches_payload(AHL, [row])}, detail={fid: [_market("m", fid)]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(adaptive=True, workers=1, fit=False,
                                                 tiers=((None, 180),), overview_refresh=False))
    eng.run_cycle(clock.t + 100)
    clock.tick(10)
    fake.detail[fid] = [_market("changed", fid)]
    eng._median_rate = 0.0001
    assert eng.refresh_fixture(fid)
    view = eng.views()[0]
    assert eng.refresh_interval(view.fixture, clock.t, "detail", hot=False, view=view) == 90
    eng._median_rate = None  # vzorka plánovača klesla pod minimum; detail sa nezmenil
    clock.tick(200)
    assert eng.refresh_interval(view.fixture, clock.t, "detail", hot=False, view=view) == 90


def test_malformed_detail_cannot_replace_complete_snapshot():
    tid, fid = "ufo:tour:test-malform", "ufo:mtch:test-malform"
    row = _fixture(fid, "A - B", "A", "B", int((T0 + 10000) * 1000), tid)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Test", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [row])},
                       detail={fid: [_market("a", fid), _market("b", fid)]})
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1, overview_refresh=False))
    eng.run_cycle(clock.t + 100)
    old = eng.views()[0]
    fake.detail[fid] = [dict(_market("a", fid), outcomes=None)]
    clock.tick(121)
    assert not eng.refresh_fixture(fid)
    assert eng.views()[0].markets == old.markets and eng.views()[0].detail_at == old.detail_at
    fake.detail[fid] = {"fixtures": []}
    fake.overview[fid] = [_market("different", fid)]
    clock.tick(121)
    assert not eng.refresh_fixture(fid)
    assert eng.views()[0].markets == old.markets and eng.views()[0].detail_at == old.detail_at


def test_prematch_configured_ceiling_preserves_learned_budget():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from .. import config
    from ..bookmakers.fortuna.adapter import build
    from ..ingestion.transport.rate import RateStore

    with TemporaryDirectory() as workdir:
        state = pathlib.Path(workdir) / "native_rate.json"
        RateStore(state).save("fortuna", "prematch", {"current": 3.2, "ceiling": 3.6})
        with patch.multiple(config, FORTUNA_RATE_STATE=state, FORTUNA_LIVE=False, FORTUNA_MIN_INTERVAL=.25,
                            FORTUNA_INITIAL_RPS=3.0, FORTUNA_ADAPTIVE_CEILING_RPS=10.0,
                            FORTUNA_PREMATCH_MAX_RPS=10.0, FORTUNA_HARD_MAX_RPS=4.0, create=True):
            rates = build().status()["prematch"]["http"]["adaptive_rate"]
            assert (rates["hard_max_rps"], rates["current_rps"], rates["adaptive_ceiling_rps"]) == (4, 3.2, 3.6)
            with patch.object(config, "FORTUNA_HARD_MAX_RPS", 12.0):
                rates = build().status()["prematch"]["http"]["adaptive_rate"]
                assert (rates["hard_max_rps"], rates["current_rps"]) == (10, 3.2)
            with patch.object(config, "FORTUNA_PREMATCH_MAX_RPS", 3.0):
                rates = build().status()["prematch"]["http"]["adaptive_rate"]
                assert (rates["hard_max_rps"], rates["current_rps"]) == (3, 3)
        assert RateStore(state).load("fortuna", "prematch")["current"] == 3.2


def test_srl_excluded_early_and_withdrawn_on_rename():
    """SRL turnaj nedostane žiadnu `matches`/`detail`/`overview` požiadavku; SRL zápas v normálnom turnaji
    sa nevyžiada; e-šport so slovom SRL v názve sa zachová; premenovanie na SRL zápas stiahne."""
    srl_tid = "ufo:tour:test-srl"
    norm_tid = "ufo:tour:test-norm"
    esp_sport = "ufo:sprt:02"
    esp_tid = "ufo:tour:test-esp-srl"
    real_fid = "ufo:mtch:test-real"
    srl_in_norm_fid = "ufo:mtch:test-srl-inside"
    esp_fid = "ufo:mtch:test-esp-1"
    sports = [
        {"id": HOCKEY, "name": "Hokej", "fixturesCount": 2, "features": ["MATCHES"]},
        {"id": esp_sport, "name": "CS2", "fixturesCount": 1, "features": ["MATCHES"]},
    ]
    fake = FakeFortuna(
        sports=sports,
        tournaments={
            HOCKEY: _tournaments_payload([
                (srl_tid, "NHL Simulated Reality League", 5, ("MATCHES",), HOCKEY),
                (norm_tid, "NHL", 2, ("MATCHES",), HOCKEY),
            ]),
            esp_sport: _tournaments_payload([(esp_tid, "SRL Open Cup", 1, ("MATCHES",), esp_sport)]),
        },
        matches={
            norm_tid: _matches_payload(norm_tid, [
                _fixture(real_fid, "Boston - Toronto", "Boston", "Toronto", int((T0 + 7200) * 1000), norm_tid),
                _fixture(srl_in_norm_fid, "Boston SRL - Toronto SRL", "Boston SRL", "Toronto SRL",
                         int((T0 + 7200) * 1000), norm_tid),
            ]),
            esp_tid: _matches_payload(esp_tid, [
                _fixture(esp_fid, "Team SRL - Astralis", "Team SRL", "Astralis",
                         int((T0 + 7200) * 1000), esp_tid, sport=esp_sport),
            ]),
        },
        detail={
            real_fid: [_market("m1", real_fid)],
            esp_fid: [_market("m2", esp_fid, market_type="ufo:mtyp:02-00")],
        },
    )
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(workers=1, srl_exclusion=True, matches_ttl=60))
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == {real_fid, esp_fid}
    assert not any(srl_tid in c[0] for c in fake.calls)            # ZERO požiadaviek pre SRL turnaj
    assert not any(srl_in_norm_fid in c[0] for c in fake.calls)    # ZERO detail požiadaviek pre SRL zápas
    st = eng.status()
    assert st["srl"]["excluded_tournaments"] == 1 and st["srl"]["excluded_fixtures"] == 1
    assert st["coverage"]["discovery_complete"] is True

    # Premenovanie existujúceho zápasu na SRL ho stiahne cez normálny GC lifecycle
    fake.matches[norm_tid] = _matches_payload(norm_tid, [
        _fixture(real_fid, "Boston SRL - Toronto SRL", "Boston SRL", "Toronto SRL",
                 int((T0 + 7200) * 1000), norm_tid),
    ])
    clock.tick(65)
    eng.run_cycle(clock.t + 100)
    assert {v.fixture.id for v in eng.views()} == {esp_fid}


def test_dynamic_typed_overview_filter_and_sport_grouping():
    """Typovaný vedľajší prehľad posiela iba typy odvodené z `overview_types_filter`; nepodporovaný šport
    nedostáva side-overview, ale plný detail zostáva zachovaný."""
    from ..bookmakers.fortuna.mapping import prematch_priority, useful_overview_types

    basket = "ufo:sprt:0i"
    unmapped_sport = "ufo:sprt:0c"
    tb, tu = "ufo:tour:tb", "ufo:tour:tu"
    fb, fu = "ufo:mtch:fb", "ufo:mtch:fu"
    fake = FakeFortuna(
        sports=[
            {"id": basket, "name": "Basketbal", "fixturesCount": 1, "features": ["MATCHES"]},
            {"id": unmapped_sport, "name": "eFutbal", "fixturesCount": 1, "features": ["MATCHES"]},
        ],
        tournaments={
            basket: _tournaments_payload([(tb, "NBA", 1, ("MATCHES",), basket)]),
            unmapped_sport: _tournaments_payload([(tu, "eLiga", 1, ("MATCHES",), unmapped_sport)]),
        },
        matches={
            tb: _matches_payload(tb, [_fixture(fb, "Lakers - Celtics", "Lakers", "Celtics", int((T0 + 3600) * 1000), tb, sport=basket)]),
            tu: _matches_payload(tu, [_fixture(fu, "A - B", "A", "B", int((T0 + 3600) * 1000), tu, sport=unmapped_sport)]),
        },
        detail={
            fb: [_market("mb", fb, market_type="ufo:mtyp:0i-04", outcomes=(("1", 1.9), ("2", 1.9)))],
            fu: [_market("mu", fu, market_type="ufo:mtyp:0c-00")],
        },
        overview={
            fb: [_market("mb", fb, market_type="ufo:mtyp:0i-04", outcomes=(("1", 1.85), ("2", 1.95)))],
            fu: [_market("mu", fu, market_type="ufo:mtyp:0c-00")],
        },
    )
    fake.codebook = {
        basket: ["ufo:mtyp:0i-04", "ufo:mtyp:0i-06", "ufo:mtyp:0i-99", "ufo:mtyp:0i-unknown"],
        unmapped_sport: ["ufo:mtyp:0c-00"],
    }
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(
        workers=1, overview_refresh=True, side_batch=50,
        tiers=((10_000, 600), (float("inf"), 1800)), overview_tiers=((10_000, 120), (float("inf"), 300)),
    ), priority=prematch_priority)
    eng._overview_types_filter = useful_overview_types
    eng.run_cycle(clock.t + 100)
    clock.tick(130)
    eng.run_cycle(clock.t + 100)
    ov_calls = [params for path, params in fake.calls if path == OVERVIEW_PATH]
    assert ov_calls, "očakávaný vedľajší typovaný prehľad pre basketbal"
    assert all(set(p["marketTypeIds"].split(",")) == {"ufo:mtyp:0i-04", "ufo:mtyp:0i-06"} for p in ov_calls)
    assert all(fu not in p["fixtureIds"].split(",") for p in ov_calls)
    assert {v.fixture.id for v in eng.views()} == {fb, fu}          # ale plný detail má aj nepodporovaný šport!
    assert eng.status()["markets"]["side"]["types_filtered"] is True


def test_overview_age_sec_anomaly_resolved():
    """Overí opravu anomálie `overview_age_sec` p95 = 41 652 s:
    1) zápas udržiavaný čerstvým detailom nemá zamrznutý `overview_age_sec`;
    2) zápas degradovaný na `unsupported_markets` po úvodnom prehľade neznečisťuje `overview_age_sec`."""
    from ..bookmakers.fortuna.mapping import prematch_priority

    tid = "ufo:tour:test-ov-age"
    f_rel = "ufo:mtch:test-ov-rel"
    f_bg = "ufo:mtch:test-ov-bg"
    fake = FakeFortuna(
        sports=_sports_only_hockey(2),
        tournaments={HOCKEY: _tournaments_payload([(tid, "NHL", 2, ("MATCHES",), HOCKEY)])},
        matches={tid: _matches_payload(tid, [
            _fixture(f_rel, "A - B", "A", "B", int((T0 + 50_000) * 1000), tid),
            _fixture(f_bg, "C - D", "C", "D", int((T0 + 50_000) * 1000), tid),
        ])},
        detail={
            f_rel: [_market("mr", f_rel, market_type="ufo:mtyp:0w-00")],
            f_bg: [_market("mb", f_bg, name="Neznámy", market_type="ufo:mtyp:0w-unmapped")],
        },
        overview={
            f_rel: [_market("mr", f_rel, market_type="ufo:mtyp:0w-00")],
            f_bg: [_market("mb", f_bg, name="Neznámy", market_type="ufo:mtyp:0w-unmapped")],
        },
    )
    fake.codebook = {HOCKEY: ["ufo:mtyp:0w-00"]}
    clock = Clock()
    eng = engine_for(fake, clock, PrematchConfig(
        workers=1, overview_refresh=True,
        tiers=((float("inf"), 120),), overview_tiers=((float("inf"), 180),),  # detail je rýchlejší ako overview
    ), priority=prematch_priority)
    eng.run_cycle(clock.t + 100)
    # Simulujeme počiatočný overview z T0 pre oba zápasy, potom 10 000 s neskôr čerstvý detail iba pre f_rel
    with eng._lock:
        eng._fixtures[f_rel].overview_at = T0
        eng._fixtures[f_bg].overview_at = T0
    clock.tick(10_000)
    assert eng.refresh_fixture(f_rel) is True
    fresh = eng.status()["freshness"]
    assert fresh["overview_age_sec"]["max"] < 10.0          # f_rel je čerstvý cez detail, f_bg nekontaminuje!
    assert fresh["overview_covered_by_detail"] == 1
    assert fresh["overview_ineligible_stale"] == 1


def test_c3_overlap_boost_and_c4_singleflight_refresh():
    """Overí C3 OverlapConsumer boost (bez zmeny TTL pri hot=False) a C4 single-flight deduplikáciu + force_fresh."""
    import pathlib
    import threading
    from ..ingestion.overlap import OverlapConsumer

    tid = "ufo:tour:test-c34"
    fid_matched = "ufo:mtch:arb1"         # zhodné s `surebet/ingestion/fixtures/overlap_signal_fixture.json`
    fid_other = "ufo:mtch:other-999"
    t_snap = 1_764_883_250.0
    fixture_path = pathlib.Path(__file__).resolve().parents[1] / "ingestion" / "fixtures" / "overlap_signal_fixture.json"
    overlap = OverlapConsumer(fixture_path, clock=lambda: t_snap)
    assert overlap.reload() is True

    fake = FakeFortuna(
        sports=_sports_only_hockey(2),
        tournaments={HOCKEY: _tournaments_payload([(tid, "NHL", 2, ("MATCHES",), HOCKEY)])},
        matches={tid: _matches_payload(tid, [
            _fixture(fid_matched, "A - B", "A", "B", int((t_snap + 20_000) * 1000), tid),
            _fixture(fid_other, "C - D", "C", "D", int((t_snap + 20_000) * 1000), tid),
        ])},
        detail={
            fid_matched: [_market("m1", fid_matched)],
            fid_other: [_market("m2", fid_other)],
        },
    )
    clock = Clock(t_snap)
    eng = engine_for(fake, clock, PrematchConfig(workers=1, tiers=((float("inf"), 600),)), overlap=overlap)
    eng.run_cycle(clock.t + 100)
    v_m = eng.view(fid_matched)
    v_o = eng.view(fid_other)
    # C3: hot=True zohľadňuje overlap boost; hot=False (pre TTL) nesmie skrátiť platnosť!
    iv_hot_m = eng.refresh_interval(v_m.fixture, clock.t, "detail", hot=True, view=v_m)
    iv_hot_o = eng.refresh_interval(v_o.fixture, clock.t, "detail", hot=True, view=v_o)
    iv_ttl_m = eng.refresh_interval(v_m.fixture, clock.t, "detail", hot=False, view=v_m)
    assert iv_hot_m < iv_hot_o
    assert iv_ttl_m == 600.0
    assert eng.status()["schedule"]["overlap"]["entries"] >= 1

    # C4: single-flight deduplikácia pre súbežné force_fresh=False vs. nová požiadavka pri force_fresh=True
    gate = threading.Event()
    entered = threading.Event()
    detail_hits = []
    orig_get = fake.get

    def blocking_detail(url, params=None, timeout=None, stream=False, **_kw):
        if f"/fixture/{fid_matched}/markets" in url:
            detail_hits.append(clock.t)
            entered.set()
            gate.wait(timeout=2.0)
        return orig_get(url, params=params, timeout=timeout, stream=stream)

    fake.get = blocking_detail
    results = []

    def worker(force: bool):
        results.append(eng.refresh_fixture_detailed(fid_matched, deadline_ms=3000, force_fresh=force))

    t1 = threading.Thread(target=worker, args=(False,))
    t2 = threading.Thread(target=worker, args=(False,))
    t1.start()
    assert entered.wait(timeout=1.0)
    t2.start()
    time.sleep(0.05)
    gate.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert len(detail_hits) == 1                           # 2 súbežné požiadavky -> 1 HTTP volanie!
    assert len(results) == 2 and all(r["status"] == "refreshed" for r in results)
    assert sum(1 for r in results if r["deduplicated"]) == 1

    # force_fresh=True vždy vyžiada nové potvrdenie
    r_force = eng.refresh_fixture_detailed(fid_matched, deadline_ms=3000, force_fresh=True)
    assert r_force["status"] == "refreshed" and r_force["deduplicated"] is False
    assert len(detail_hits) == 2

def run():
    tests = [test_discovery_and_coverage, test_failed_tournaments_incomplete, test_other_sports_incomplete,
             test_mixed_outrights_echo_excludes_only_observed_live_matches,
             test_non_match_catalogue_uses_independent_authoritative_lists,
             test_fixture_fields_dedupe_ehokej, test_other_kinds_counted_not_scheduled,
             test_market_counts_and_issues, test_detail_success_and_authoritative_replace,
             test_detail_404_fallback_and_global_switch, test_detail_404_overview_preference_expires,
             test_overview_batching_mismatch,
             test_batch_missing_vanished_fixture_keeps_batch,
             test_out_of_order_guard, test_overview_drops_vanished_overview_markets,
             test_removal_only_after_successful_relist,
             test_timeout_keeps_old_markets, test_matches_refetch_on_count_change,
             test_missing_tournaments_recheck_sports_without_assuming_removal,
             test_missing_matches_recheck_parent_without_immediate_child_retry,
             test_withdrawn_shell_reconciled_before_child_retry,
             test_early_recheck_does_not_delay_regular_catalogue,
             test_positive_tournament_rechecks_empty_matches_on_parent_refresh,
             test_positive_parent_rechecks_short_matches_without_removing_known_fixtures,
             test_config_filters, test_fit_scales_detail_tiers_to_budget, test_fit_scale_accounts_for_detail_cap,
             test_tiers_priority_and_no_starvation,
             test_structure_refresh_does_not_starve_markets, test_ttl_refresh_waits_behind_due_markets_until_defer,
             test_deadline_and_resume, test_pause_429_and_403,
             test_views_thread_safety_and_progress, test_pipeline_bounded_concurrency_without_barrier,
             test_detail_mode_with_batched_overview_side_channel,
             test_large_typed_batch_falls_back_after_uri_limit,
             test_side_batch_type_union_cap_and_unioned_sports, test_side_codebook_failure_keeps_detail_only,
             test_adapter_overview_market_time_and_max_age, test_untyped_overview_still_deletes_missing_markets,
             test_hot_boost_shortens_interval,
             test_boost_bounded_share_of_capacity, test_close_returns_pending_cycle_immediately,
             test_detail_validity_fixed_at_confirmation, test_overview_cooldown_expiry_reprobes_detail_after_earlier_detail,
             test_overview_role_from_request_time, test_fit_counts_hot_overview_fallbacks,
             test_verified_overlap_spare_batch_and_active_detail,
             test_stale_detail_does_not_override_newer_overview, test_late_detail_only_keeps_newer_typed_overview_markets,
             test_fallback_does_not_revive_untouched_side_market, test_older_detail_404_does_not_override_newer_success,
             test_prematch_reports_freshness_pressure, test_incomplete_listing_preserves_omitted_fixture,
             test_partial_tournament_catalogue_retains_previous_sport_inventory,
             test_first_partial_mixed_catalogue_reports_incomplete_without_coverage_loss,
             test_reopened_outright_requires_new_confirmation,
             test_priority_follows_market_capability_not_quote_availability, test_cutoff_and_reschedule_require_new_detail,
             test_fallback_promotes_and_detail_only_confirmation_drives_queue_order,
             test_unified_spare_detail_yields_to_catalogue_and_due_work,
             test_unified_policy_drives_real_detail_queue,
             test_unified_saturated_queue_serves_first_detail_and_due_batch,
             test_unified_overdue_detail_does_not_collapse_typed_side_channel,
             test_adaptive_change_rate_cannot_renew_unchanged_quotes,
             test_malformed_detail_cannot_replace_complete_snapshot, test_prematch_configured_ceiling_preserves_learned_budget,
             test_srl_excluded_early_and_withdrawn_on_rename, test_dynamic_typed_overview_filter_and_sport_grouping,
             test_overview_age_sec_anomaly_resolved, test_c3_overlap_boost_and_c4_singleflight_refresh]
    for test in tests:
        test()
    print(f"tests_prematch: OK – {len(tests)} scenárov offline")


if __name__ == "__main__":
    run()
