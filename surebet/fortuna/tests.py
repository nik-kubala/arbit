"""Offline testy Fortuny: parser, normalizácia a HTTP klient (PRE-MATCH aj LIVE).

    python -c "from surebet.fortuna.tests import run; run()"

Referenčné hodnoty sú z HAR 12. 11. 2026 (hokej) – fixtures v surebet/fortuna/fixtures/.

Testy providera a napojenia na scanner (čerstvosť kurzov, arbitráž, overenie pred odoslaním) sú
prepísané na adaptér zbernej vrstvy: `surebet/bookmakers/fortuna/tests.py`.
"""
from __future__ import annotations

import gzip
import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path

import requests
from urllib3.response import HTTPResponse

from ..ingestion.transport.http import retry_after
from .api import FortunaHTTP
from .model import Fixture, Market
from .normalize import Diagnostics, build_event, normalize, sport_name
from .parse import clean, outcome_params, parse_fixture, parse_market, parse_markets, Issues

FIX = Path(__file__).parent / "fixtures"
T_HAR = 1794481466.231          # odpoveď detailu live#896


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def live_fixture(fid: str) -> Fixture:
    for t in load("live_tournament_matches.json")["matches"].values():
        for raw in t["fixtures"]:
            if raw["id"] == fid:
                return parse_fixture(raw, "REST", T_HAR)
    raise KeyError(fid)


def prematch_fixtures() -> dict[str, Fixture]:
    return {raw["id"]: parse_fixture(raw, "REST", 1.0)
            for t in load("structure_tournament_matches.json").values() for raw in t["fixtures"]}


def detail(key: str = "896") -> list[Market]:
    d = load("detail_1xn-0bo.json")[key]
    markets, issues = parse_markets(d["body"], "REST", "detail", d["t_resp"])
    assert issues.invalid_markets == issues.invalid_outcomes == issues.invalid_odds == 0, issues.as_dict()
    return markets


def prices(norm: dict) -> dict:
    return {k: {side: v[0] for side, v in sides.items()} for k, sides in norm.items()}


# ---------------------------------------------------------------------------------------------- parser
def test_parser_full_detail() -> None:
    markets = detail()
    outcomes = [o for m in markets for o in m.outcomes]
    assert len(markets) == 41 and len(outcomes) == 135, (len(markets), len(outcomes))
    assert sum(o.display_type == "OPEN" for o in outcomes) == 117
    assert sum(o.display_type == "SUSPENDED" for o in outcomes) == 18
    assert sum(o.available for o in outcomes) == 117         # SUSPENDED (kurz 1.0) nie je dostupný
    assert all(o.odds is None for o in outcomes if o.display_type == "SUSPENDED")
    assert len({m.market_type_id for m in markets}) == 22 and len({m.id for m in markets}) == 41
    by_id = {m.id: m for m in markets}
    m = by_id["ufo:mkt:1xn-0bo-00w"]
    assert (m.market_type_id, m.synthetic_group_key, m.kind, m.fixture_id) == (
        "ufo:mtyp:0w-00", "match", "LIVE", "ufo:mtch:1xn-0bo")
    o = next(o for o in m.outcomes if o.name == "1")
    assert (o.long_name, o.odds, o.previous_odds is not None, o.option_type_id) == (
        "Anyang Halla", 1.33, True, "ufo:otyp:0w-1j")
    # REST polia mimo modelu sa nestratia (extra)
    assert {"tournamentStageIds", "stakeSplit", "orderByFirstOdds"} <= set(m.extra), m.extra
    # aj vlastnosti výsledku (features: OFFER / BB_EPS) – opakujúce sa hodnoty sú zdieľané a nemenné
    big, _ = parse_markets(load("detail_1xn-027.json"), "REST", "detail", 1.0)
    feats = [o.extra.get("features") for mk in big for o in mk.outcomes]
    assert len(feats) == 612 and set(feats) == {("OFFER",), ("OFFER", "BB_EPS")}, set(feats)
    assert not any(isinstance(v, list) for mk in big for v in mk.extra.values())
    # NBSP a medzera na konci názvu sa normalizujú, surový názov ostane
    h = by_id["ufo:mkt:1xn-0bo-00x"]
    assert h.name == "Handicap v zápase -1.5" and "\xa0" in h.raw_name and h.params == {"line": -1.5}
    assert {o.name: o.params for o in h.outcomes} == {
        "1 (-1.5)": {"side": "1", "handicap": -1.5}, "2 (+1.5)": {"side": "2", "handicap": 1.5}}
    g = by_id["ufo:mkt:1xn-0bo-00g"]
    assert g.raw_name.endswith(" ") and g.name == "Anyang Halla: počet gólov do rozhodnutia 3.5"
    # rovnaký obsah REST snímok 896 a 1371 = rovnaký content_key (čas sa neporovnáva)
    assert {m.id: m.content_key() for m in detail("896")} == {m.id: m.content_key() for m in detail("1371")}


def test_parser_robustness() -> None:
    issues = Issues()
    assert parse_market({"name": "bez id"}, "REST", "detail", 1.0, issues) is None and issues.invalid_markets == 1
    m = parse_market({"id": "m1", "fixtureId": "f1", "outcomes": [
        {"id": "o1", "name": "1", "odds": "abc", "displayType": "OPEN"},
        {"id": "o2", "name": "2", "odds": 0.9, "displayType": "OPEN"},
        {"id": "o3", "name": "0", "odds": 2.5, "displayType": "NEW_STATE", "brandNew": 1},
        {"name": "bez id", "odds": 2.0}, "nie je dict"], "unknownField": {"x": 1}}, "WS", "ws-market", 2.0, issues)
    assert m is not None and [o.id for o in m.outcomes] == ["o1", "o2", "o3"]
    assert issues.invalid_outcomes == 2 and issues.invalid_odds == 2, issues.as_dict()
    assert [o.available for o in m.outcomes] == [False, False, False]      # neznámy stav nie je OPEN
    assert m.outcomes[2].extra == {"brandNew": 1} and m.extra == {"unknownField": {"x": 1}}
    assert issues.display_types["NEW_STATE"] == 1
    # chýbajúce polia nespôsobia výnimku
    f = parse_fixture({"id": "ufo:mtch:x"}, "REST", 1.0)
    assert f and f.home is None and f.start_ms is None and f.link == "https://www.ifortuna.sk"
    assert parse_fixture({"name": "bez id"}, "REST", 1.0) is None
    ms, iss = parse_markets({"not": "list"}, "REST", "detail", 1.0)
    assert ms == [] and iss.invalid_markets == 1
    assert clean("A\xa0\xa0 B ") == "A B"
    assert outcome_params("Menej ako 3.5") == {"direction": "under", "line": 3.5}
    assert outcome_params("1\xa0-1.5".replace("\xa0", " ")) == {"side": "1", "handicap": -1.5}   # eHokej bez zátvoriek
    assert outcome_params("2/- 7.5") == {"result": "2", "direction": "under", "line": 7.5}
    assert outcome_params("4:3") == {"score": "4:3"} and outcome_params("Nikto") == {}


def test_fixture_identity() -> None:
    fx = prematch_fixtures()
    assert len(fx) == 59
    f = fx["ufo:mtch:1xo-01h"]
    assert (f.home, f.away, f.start_ms, f.kind, f.sport_id) == ("Třinec", "Liberec", 1794585600000, "PREMATCH", "ufo:sprt:0w")
    assert f.participants[0].type == "AWAY"                  # AWAY je v poli prvý – mená idú podľa typu
    assert f.link == "https://www.ifortuna.sk/stavkovanie/hokej/cesko-2/1-cesko/trinec-liberec"
    live = live_fixture("ufo:mtch:1xn-0bo")
    assert live.link == "https://www.ifortuna.sk/stavkovanie/hokej/medzinarodne-9/azijska-liga/anyang-halla-yokohama-grits"
    eh = live_fixture("ufo:mtch:1xn-2g0")
    # eHokej: turnaj je v hokeji, zápas má vlastný šport -> nesmie sa stať icehockey
    assert eh.sport_id == "ufo:sprt:35" and eh.tournament_id == "ufo:tour:35-001"
    assert sport_name(eh.sport_id, eh.sport_seo) == "fortuna-ehokej" and sport_name("ufo:sprt:0w") == "icehockey"
    assert sport_name("ufo:sprt:0k", "kriket") == "fortuna-kriket"       # Kriket má type "baseball"
    assert sport_name("ufo:sprt:0c", "efutbal") == "fortuna-efutbal"


# ---------------------------------------------------------------------------------------------- normalizácia
def test_normalize_detail() -> None:
    f, diag = live_fixture("ufo:mtch:1xn-0bo"), Diagnostics()
    norm = normalize(f, detail(), diag)
    assert prices(norm) == {
        "h2h_regtime": {"home": 1.33, "draw": 4.65, "away": 8.1},
        "h2h": {"home": 1.16, "away": 4.05},
        "dc": {"1X": 1.04, "X2": 2.85, "12": 1.16},
        "totals_5.5": {"over": 1.41, "under": 2.47},       # len 0w-0f (do rozhodnutia)
        "totals_6.5": {"over": 1.78, "under": 1.86},       # 0w-05 riadny čas by mal 2.10/1.58
        "totals_7.5": {"over": 3.3, "under": 1.23},
    }, prices(norm)
    assert norm["totals_6.5"]["over"][1].id == "ufo:mkt:1xn-0bo-013"
    d = diag.as_dict()
    # všetky ostatné trhy sú zachované v surovej vrstve a evidované ako nenormalizované
    assert d["unmapped_markets"] == 41 - 6 and d["rejected"] == [], d
    reasons = {(x["market_type"]): x["reason"] for x in d["unmapped_top"]}
    assert "riadnom čase" in reasons["ufo:mtyp:0w-05"] and "handicap" in reasons["ufo:mtyp:0w-04"]


def test_normalize_safety() -> None:
    f = live_fixture("ufo:mtch:1xn-0bo")
    by_id = {m.id: m for m in detail()}
    base = by_id["ufo:mkt:1xn-0bo-013"]                      # totals do rozhodnutia 6.5

    def norm_one(m: Market) -> tuple[dict, dict]:
        d = Diagnostics()
        return prices(normalize(f, [m], d)), d.as_dict()

    # celá čiara (push) sa nenormalizuje
    whole = replace(base, name="Počet gólov do rozhodnutia 6", params={"line": 6.0}, outcomes=tuple(
        replace(o, name=o.name.replace("6.5", "6"), params={**o.params, "line": 6.0}) for o in base.outcomes))
    p, d = norm_one(whole)
    assert p == {} and "celá" in d["rejected"][0]["reason"], d
    # nesúlad čiary v názve a vo výsledkoch
    p, d = norm_one(replace(base, params={"line": 5.5}))
    assert p == {} and "≠" in d["rejected"][0]["reason"], d
    # iný syntheticGroupKey pri rovnakom ID = nedôverovať
    p, d = norm_one(replace(base, synthetic_group_key="total_goals"))
    assert p == {} and "syntheticGroupKey" in d["rejected"][0]["reason"], d
    # neznáme specifiers / variant
    assert norm_one(replace(base, specifiers={"total": "6.5"}))[0] == {}
    assert norm_one(replace(base, variant="ASIAN"))[0] == {}
    # neočakávaná sada výsledkov v 1X2
    res = by_id["ufo:mkt:1xn-0bo-00w"]
    p, d = norm_one(replace(res, outcomes=res.outcomes[:2]))
    assert p == {} and d["rejected"], d
    # SUSPENDED výsledok sa vynechá, ostatné z trhu ostanú
    susp = replace(res, outcomes=tuple(replace(o, display_type="SUSPENDED", odds=None) if o.name == "0" else o
                                       for o in res.outcomes))
    assert norm_one(susp)[0] == {"h2h_regtime": {"home": 1.33, "away": 8.1}}
    # dva rôzne trhy s rovnakým významom -> konflikt, nepoužije sa ani jeden
    twin = replace(res, id="ufo:mkt:1xn-0bo-zzz")
    p, d = prices(normalize(f, [res, twin], Diagnostics())), None
    assert "h2h_regtime" not in p
    # trh iného zápasu sa nepriradí
    assert norm_one(replace(res, fixture_id="ufo:mtch:iny"))[0] == {}
    # eHokej (iný šport) s rovnakým názvom trhu sa nenormalizuje
    eh = live_fixture("ufo:mtch:1xn-2g0")
    ov = load("overview_live.json")["ufo:mtch:1xn-2g0"]
    eh_markets, _ = parse_markets(ov, "REST", "overview", T_HAR)
    d = Diagnostics()
    assert normalize(eh, eh_markets, d) == {} and d.as_dict()["unmapped_markets"] == 3
    assert build_event(eh, "ESports Battle", eh_markets, lambda m: m.received_at, live=True) is None


def test_normalize_prematch_overview_and_legacy() -> None:
    fx = prematch_fixtures()
    counts: dict[str, int] = {}
    for fid, raw in load("overview_prematch.json").items():
        markets, issues = parse_markets(raw, "REST", "overview", 1.0)
        for key in normalize(fx[fid], markets, Diagnostics()):
            k = key.split("_")[0] if key.startswith("totals") else key
            counts[k] = counts.get(k, 0) + 1
    assert counts == {"h2h_regtime": 59, "dc": 59, "h2h": 56}, counts      # žiadne totals z 0w-05

    def mk(name: str, outs: list[tuple[str, float]], mtype: str = "ufo:mtyp:xx-00") -> Market:
        return parse_market({"id": "m", "fixtureId": "f", "marketTypeId": mtype, "name": name, "variant": "STANDARD",
                             "outcomes": [{"id": f"o{i}", "name": n, "odds": p, "displayType": "OPEN"}
                                          for i, (n, p) in enumerate(outs)]}, "REST", "overview", 1.0, Issues())

    def fx_of(sport: str) -> Fixture:
        return Fixture("f", sport, None, None, "PREMATCH", "A - B", (), 0, "ACTIVE", True, 1, "s", None, None, None)

    soccer_1x2 = mk("Výsledok zápasu", [("1", 2.0), ("0", 3.2), ("2", 3.9)])
    assert prices(normalize(fx_of("ufo:sprt:00"), [soccer_1x2])) == {"h2h": {"home": 2.0, "draw": 3.2, "away": 3.9}}
    # futbalový 2-cestný „Víťaz zápasu“ (postup/predĺženie) NIE je 1X2
    assert normalize(fx_of("ufo:sprt:00"), [mk("Víťaz zápasu", [("1", 1.5), ("2", 2.6)])]) == {}
    assert prices(normalize(fx_of("ufo:sprt:0x"), [mk("Víťaz zápasu", [("1", 1.5), ("2", 2.6)])])) == {
        "h2h": {"home": 1.5, "away": 2.6}}
    bb = [mk("Výsledok zápasu", [("1", 1.6), ("0", 12), ("2", 2.4)]),
          mk("Víťaz zápasu (vrátane predĺženia)", [("1", 1.5), ("2", 2.6)])]
    bb = [bb[0], replace(bb[1], id="m2")]
    assert prices(normalize(fx_of("ufo:sprt:0i"), bb)) == {"h2h_regtime": {"home": 1.6, "draw": 12.0, "away": 2.4},
                                                             "h2h": {"home": 1.5, "away": 2.6}}
    # neoverený šport (hádzaná) – rovnaký názov sa nenormalizuje
    assert normalize(fx_of("ufo:sprt:0y"), [soccer_1x2]) == {}


# ---------------------------------------------------------------------------------------------- HTTP
@dataclass
class FakeResp:
    status_code: int
    payload: object = None
    headers: dict = None
    bad_json: bool = False

    def json(self):
        if self.bad_json:
            raise ValueError("bad json")
        return self.payload


class FakeSession:
    def __init__(self, script):
        self.headers: dict = {}
        self.script = list(script)
        self.calls: list = []

    def get(self, url, params=None, timeout=None, stream=False, **_kw):
        self.calls.append((url, params))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        item.headers = item.headers or {}
        return item


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_http_client() -> None:
    clock = Clock()

    def http(script):
        s = FakeSession(script)
        return FortunaHTTP("https://x/offer", 0.5, "test", session=s, clock=clock, rate_wait=lambda k, i: None), s

    h, s = http([FakeResp(200, []), FakeResp(404), FakeResp(200, bad_json=True)])
    r = h.get("/a", endpoint="detail")
    assert r.ok and r.data == [] and r.error is None                  # prázdny výsledok = úspech
    r = h.get("/b", endpoint="detail")
    assert not r.ok and r.not_found and r.error == "not_found"
    r = h.get("/c", endpoint="detail")
    assert not r.ok and r.error == "invalid_json"
    assert s.headers["Accept-Language"] == "sk-SK"
    # 429 s Retry-After v sekundách: pauza, počas nej žiadny request
    h, s = http([FakeResp(429, headers={"Retry-After": "120"}), FakeResp(200, [])])
    assert h.get("/x").error == "rate_limited" and h.paused()
    assert h.get("/x").error == "paused" and len(s.calls) == 1
    clock.t += 121
    assert h.get("/x").ok and len(s.calls) == 2
    # Retry-After ako HTTP dátum
    when = datetime.fromtimestamp(clock.t + 300, tz=timezone.utc)
    assert 299 <= retry_after(format_datetime(when, usegmt=True), clock.t) <= 301
    # 403: terminálne odmietnutie, zostane blokované aj po uplynutí prechodnej pauzy.
    h, s = http([FakeResp(403)])
    assert h.get("/x").error == "blocked" and h.paused() and h.stats()["pause_reason"].startswith("HTTP 403")
    clock.t += 10_000
    assert h.get("/y").error == "blocked" and len(s.calls) == 1
    # timeout, spojenie, 5xx: chyba (nie prázdny výsledok); po 5 zlyhaniach krátka pauza
    h, s = http([requests.Timeout(), requests.ConnectionError(), FakeResp(500), FakeResp(502), FakeResp(503),
                 FakeResp(500), FakeResp(500)])
    errs = [h.get("/z").error for _ in range(3)]
    assert errs == ["timeout", "connection", "server_error"], errs
    h.get("/z")
    assert h.get("/z").error == "rate_limited"          # 503 bez Retry-After = backoff
    st = h.stats()
    assert st["requests"] == 5 and st["by_endpoint"]["other"]["timeout"] == 1


class StreamResp:
    """Odpoveď ako z requests pri stream=True: telo po kúskoch, raw.tell() = prenesené (skomprimované) bajty."""

    def __init__(self, status: int, body: bytes, wire: int, headers: dict | None = None):
        self.status_code, self.body, self.headers = status, body, headers or {}
        self.raw = type("Raw", (), {"tell": lambda _self: wire})()
        self.closed = False

    def iter_content(self, size):
        for i in range(0, len(self.body), 7):
            yield self.body[i:i + 7]

    def close(self):
        self.closed = True


def test_http_transport() -> None:
    import threading
    clock = Clock(5000.0)
    body = json.dumps([{"id": "m1"}]).encode()
    # streamované telo: JSON, bajty prenosu/tela v Result aj metrikách, odpoveď sa zatvorí
    resp = StreamResp(200, body, wire=9)
    h = FortunaHTTP("https://x/offer", 0.5, "t", session=FakeSession([resp]), clock=clock,
                    rate_wait=lambda k, i: None)
    r = h.get("/d", endpoint="detail")
    assert r.ok and r.data == [{"id": "m1"}] and (r.bytes_wire, r.bytes_body) == (9, len(body)) and resp.closed
    m = h.metrics()
    assert m["requests"] == 1 and m["by_endpoint"]["detail"]["bytes_body"] == len(body) and m["status"] == {"200": 1}
    # strop veľkosti tela: zahodí sa, nie je to zlyhanie servera (žiadna pauza)
    h = FortunaHTTP("https://x/offer", 0.5, "t", session=FakeSession([StreamResp(200, body, 5)] * 5), clock=clock,
                    rate_wait=lambda k, i: None, max_bytes=10)
    errs = {h.get("/d").error for _ in range(5)}
    assert errs == {"too_large"} and not h.paused()
    # 200 s telom, ktoré nie je JSON: chyba invalid_json s typom, kódovaním, presmerovaním, titulkom, bez tokenu
    html = b"<!DOCTYPE html><title>Udrzba</title>tok=" + b"Ab9" * 20
    page = StreamResp(200, html, 7, {"Content-Type": "text/html", "Content-Encoding": "gzip"})
    page.history, page.url = [StreamResp(302, b"", 0)], "https://www.x.sk/lp/novy/?t=" + "Ab9" * 20
    h = FortunaHTTP("https://x/offer", 0.5, "t", session=FakeSession([page]), clock=clock,
                    rate_wait=lambda k, i: None)
    assert h.get("/d").error == "invalid_json"
    err = h.stats()["last_error"]
    assert "text/html" in err and "gzip" in err and "titulok b'Udrzba'" in err and "Ab9Ab9" not in err, err
    assert "presmerovanie 302 -> www.x.sk/lp/novy/," in err, err
    # pauza, ktorá začala počas čakania v limiteri, zastaví aj čakajúcu požiadavku
    s = FakeSession([FakeResp(200, [])])
    h = FortunaHTTP("https://x/offer", 0.5, "t", session=s, clock=clock,
                    rate_wait=lambda k, i: h._pause(60, "429 iného vlákna"))
    assert h.get("/d").error == "paused" and s.calls == []
    # adaptívny odstup: 503 zdvojnásobí, séria úspechov ho postupne vráti, nikdy pod min_interval
    h = FortunaHTTP("https://x/offer", 0.5, "t", session=FakeSession([FakeResp(503)] + [FakeResp(200, [])] * 100),
                    clock=clock, rate_wait=lambda k, i: None, max_interval=8)
    h.get("/d")
    assert h.interval == 1.0
    clock.t += 3600
    for _ in range(20):
        assert h.get("/d").ok
    assert abs(h.interval - 0.8) < 1e-9                  # postupne, nie skokom
    for _ in range(80):
        assert h.get("/d").ok
    assert h.interval == 0.5
    # súbežnosť: najviac max_in_flight rozpracovaných požiadaviek naraz
    gate, lock, active, peak = threading.Event(), threading.Lock(), [0], [0]

    class Slow:
        headers: dict = {}

        def get(self, url, params=None, timeout=None, stream=False, **_kw):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            gate.wait(5)
            with lock:
                active[0] -= 1
            return FakeResp(200, [], {})

    h = FortunaHTTP("https://x/offer", 0, "t", session=Slow(), rate_wait=lambda k, i: None, max_in_flight=2)
    threads = [threading.Thread(target=h.get, args=("/d",)) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    assert peak[0] == 2 and h.in_flight == 2
    gate.set()
    for t in threads:
        t.join(5)
    assert peak[0] == 2 and h.in_flight == 0 and h.total == 6


def _response(encoding, body):
    r = requests.Response()
    r.status_code = 200
    r.headers["Content-Encoding"] = encoding
    r.raw = HTTPResponse(body=BytesIO(body), headers=r.headers, preload_content=False)
    return r


def test_brotli_fallback():
    session = FakeSession([_response("br", bytes.fromhex("0b03805b312c322c335d03")),
                           _response("br", b"invalid-brotli-data"),
                           _response("gzip", gzip.compress(b"[4]"))])
    http = FortunaHTTP(session=session, rate_wait=lambda *_: None)
    if "br" in HTTPResponse.CONTENT_DECODERS:
        assert "br" in session.headers["Accept-Encoding"]
        assert http.get("/a").data == [1, 2, 3]
    else:
        assert session.headers["Accept-Encoding"] == "gzip"
        assert not http.get("/a").ok
    assert not http.get("/b").ok and len(session.calls) == 2
    assert session.headers["Accept-Encoding"] == "gzip"
    assert http.get("/c").data == [4]


def test_fuzz_regressions() -> None:
    from .parse import number, parse_odds, parse_outcome

    # Huge int odds must return None instead of crashing with OverflowError
    assert parse_odds(10**400) is None
    assert parse_odds(-(10**400)) is None
    # Huge numeric text must return None instead of float('inf')
    assert number("9" * 400 + ".5") is None
    # Deeply nested specifiers/extra must not trigger RecursionError in ValuePool._key
    deep: object = "leaf"
    for _ in range(1200):
        deep = {"k": deep}
    out = parse_outcome({"id": "o1", "name": "1", "odds": 2.0, "displayType": "OPEN", "specifiers": deep}, "m1", Issues())
    assert out is not None and out.odds == 2.0
    # Extreme start_ms in build_event must not crash with OverflowError/OSError
    fx = parse_fixture({
        "id": "ufo:mtch:extreme", "sportId": "ufo:sprt:0w", "name": "A - B",
        "participants": [{"id": "1", "name": "A", "type": "HOME"}, {"id": "2", "name": "B", "type": "AWAY"}],
        "startDatetime": 10**400, "status": "ACTIVE",
    }, "REST", T_HAR)
    assert fx is not None
    mkts, _ = parse_markets([{
        "id": "m1", "fixtureId": "ufo:mtch:extreme", "marketTypeId": "ufo:mtyp:0w-00",
        "syntheticGroupKey": "match", "name": "Výsledok zápasu",
        "outcomes": [
            {"id": "o1", "name": "1", "odds": 2.1, "displayType": "OPEN"},
            {"id": "o2", "name": "0", "odds": 3.2, "displayType": "OPEN"},
            {"id": "o3", "name": "2", "odds": 3.4, "displayType": "OPEN"},
        ],
    }], "REST", "detail", T_HAR)
    assert build_event(fx, "Liga", mkts, lambda _m: T_HAR, False) is None


def run() -> None:
    test_parser_full_detail()
    test_parser_robustness()
    test_fixture_identity()
    test_normalize_detail()
    test_normalize_safety()
    test_normalize_prematch_overview_and_legacy()
    test_http_client()
    test_http_transport()
    test_brotli_fallback()
    test_fuzz_regressions()
    print("Fortuna parser/normalizácia/HTTP: testy prešli – OK")


if __name__ == "__main__":
    run()
