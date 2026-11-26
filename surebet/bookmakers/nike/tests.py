"""Záznamy Niké na ceste CDP zberača: upload položky -> brána (CaptureSource) -> store -> /odds/v1 -> RemoteAdapter -> arbitráž.

Záznamy vychádzajú z `fixtures/prematch.json.gz` (HAR 2026-11-18, vetva `feat/nike-ingestion`);
list a detail tvary sa nesmú teda normovať: make sure `collect_all` posiela surovené telo API.
Žiadna sieť, žiadny Chrome, injektovaný čas. Príkaz: `python -m surebet.bookmakers.nike.tests`.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

from ...arbitrage import find_surebets
from ...ingestion import bridge, testkit, wire
from ...ingestion.contract import Health
from ...ingestion.store import OddsStore
from ...matcher import merge_sources
from . import INFO
from .cdp_source import CaptureSource
from .mapping import PRE_MAX_AGE

FIX = Path(__file__).with_name("fixtures")
AT = 1795040765.0            # ~2026-11-18 22:26 UTC (HAR podľa zostavy stop) – čas zachytenia záznamov
DETAIL = "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId={}"
LIST = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal"
        "?date=2026-11-18&limit=50&live=false&menu=%2Ffutbal&minutes&order=&prematch=true&results=false")


def load() -> dict:
    with gzip.open(FIX / "prematch.json.gz", "rt", encoding="utf-8") as f:
        return json.load(f)


def upload_items(at: float = AT):
    """Položky uploadu, aké by poslal main.mjs pri `collect_all`: každá stránka zoznamu + detail.

    Search stránka sa zloží z detailu (tie isté telá, čo by vrátilo API: boxes, bets, sportEvents).
    """
    for detail in load()["details"]:
        yield {"url": LIST, "host": "nike.sk", "body": None,
               "data": {"boxes": detail["boxes"], "bets": detail["bets"],
                        "sportEvents": detail["sportEvents"], "markets": detail.get("markets", []),
                        "hasMoreBets": False, "maxBoxOrder": detail.get("maxBoxOrder")},
               "captured_at": at, "via": None}
        yield {"url": DETAIL.format(detail["sportEvents"][0]["sportEventId"]), "host": "nike.sk",
               "body": None, "data": detail, "captured_at": at, "via": None}


def recorded():
    """Kontraktné zápasy presne v čase záznamu (`evidence` hodnotí dáta, keď vznikli)."""
    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        assert src.accept(item) is None
    published = src.collect()
    assert len(published) == 1
    yield "prematch", list(published[0].fixtures)


def test_recordings():
    rows = dict(recorded())
    assert testkit.recorded_problems(rows.items()) == []
    fixtures = rows["prematch"]
    assert len(fixtures) == 4 and all(fx.complete for fx in fixtures), "detaily tu sú úplné (betCount)"
    assert all(fx.confirmed_at > 0 and fx.max_age == PRE_MAX_AGE for fx in fixtures)
    counts = {fx.id: (len(fx.markets), sum(len(m.selections) for m in fx.markets)) for fx in fixtures}
    assert counts == {"1019828022": (27, 101), "1019828023": (27, 101),
                      "1019828044": (26, 99), "1015894699": (92, 274)}, counts
    classified = {m.type_id for fx in fixtures for m in fx.markets if m.semantics is not None}
    assert classified == {"361", "223", "122", "627", "109"}, classified
    assert all(m.semantics is None or m.note is None for fx in fixtures for m in fx.markets)
    # promo-only event (superchance box) sa nesie ako špeciál/variant: zberá sa, ale bez sémantiky
    promo = next(fx for fx in fixtures if fx.id == "1015894699")
    assert promo.markets and all(m.semantics is None and "špeciál" in (m.note or "") for m in promo.markets)


def test_accept_list_then_detail_confirmed_at():
    half = CaptureSource(clock=lambda: AT)
    data = load()
    list_item = {"url": LIST, "host": "nike.sk", "body": None,
                 "data": {"boxes": data["details"][0]["boxes"], "bets": data["details"][0]["bets"],
                          "sportEvents": data["details"][0]["sportEvents"]},
                 "captured_at": AT, "via": None}
    assert half.accept(list_item) is None
    (batch,) = half.collect()
    fx, = batch.fixtures
    assert fx.id == "1019828022" and fx.confirmed_at == AT and not fx.complete, "zoznam = čiastočný bez sémantiky"
    detail_item = {"url": DETAIL.format("1019828022"), "host": "nike.sk", "body": None,
                   "data": data["details"][0], "captured_at": AT + 30, "via": None}
    assert half.accept(detail_item) is None
    (batch,) = half.collect()
    fx = batch.fixtures[0]
    assert fx.complete and len({m.id.partition("/")[0] for m in fx.markets}) == 25
    assert sum(len(m.selections) for m in fx.markets) == 101 and fx.confirmed_at == AT + 30
    # Neskorší zoznam neprepíše detail ani neomladí jeho kurzy.
    assert half.accept(dict(list_item, captured_at=AT + 60)) is None
    half.resync("prematch")
    assert half.collect()[0].fixtures == (fx,)


def test_late_promo_metadata_retracts_semantics_without_refreshing_prices():
    src = CaptureSource(clock=lambda: AT)
    detail = load()["details"][0]
    assert src.accept(page(detail)) is None
    eid = detail["sportEvents"][0]["sportEventId"]
    assert src.accept({"url": DETAIL.format(eid), "host": "nike.sk", "body": None, "data": detail,
                       "captured_at": AT + 1}) is None
    before, = src.collect()[0].fixtures
    bid = next(m.extra["bet_id"] for m in before.markets if m.id.endswith("/double"))
    expected = {s.id: s.price for m in before.markets if m.extra["bet_id"] == bid for s in m.selections}
    promo = page(detail, at=AT + 2)
    promo["data"]["boxes"] = [{"special": True, "betIds": [bid]}]
    assert src.accept(promo) is None
    after, = src.collect()[0].fixtures
    market, = (m for m in after.markets if m.extra["bet_id"] == bid)
    assert market.id == bid and market.semantics is None and market.extra["special"] is True
    assert {s.id: s.price for s in market.selections} == expected
    assert all(s.role is None for s in market.selections)
    assert after.confirmed_at == market.observed_at == before.confirmed_at == AT + 1
    assert [m for m in before.markets if m.extra["bet_id"] != bid] == [
        m for m in after.markets if m.extra["bet_id"] != bid]


def test_newest_capture_wins():
    """Requeue staršieho uploadu nesmie prepísať čerstvejšie ceny (detail ani zoznam)."""
    src = CaptureSource(clock=lambda: AT + 300)
    data = load()["details"][0]
    eid = str(data["sportEvents"][0]["sportEventId"])
    fresh = {"url": DETAIL.format(eid), "host": "nike.sk", "body": None,
             "data": data, "captured_at": AT + 300, "via": None}
    assert src.accept(fresh) is None
    stale = dict(fresh, captured_at=AT)                       # ten istý detail, starší capture
    assert src.accept(stale) is None, "starší capture sa spotrebuje, ale neprepíše"
    fx = src.collect()[0].fixtures[0]
    assert fx.confirmed_at == AT + 300 and fx.complete

    # zoznam: čerstvejší capture vyhrá, starší (requeue) sa zahodí
    listing = {"url": LIST, "host": "nike.sk", "body": None,
               "data": {"boxes": data["boxes"], "bets": data["bets"],
                        "sportEvents": data["sportEvents"]}, "captured_at": AT + 300, "via": None}
    assert src.accept(listing) is None
    assert src.accept(dict(listing, captured_at=AT)) is None
    src.resync("prematch")
    assert src.collect()[0].fixtures[0].confirmed_at == AT + 300
    assert src.status()["last_accept_at"] == AT + 300, "horizont prunovania sa nesmie posunúť dozadu"


def test_rejections_never_raise():
    src = CaptureSource(clock=lambda: AT)
    assert src.collect() == []
    cases = [
        ({"url": "https://example.com/x", "data": {}, "captured_at": AT}, "unknown_url"),
        ({"url": "https://nike.sk/api-gw/nikeone/v1/boxes/search/portal", "data": "nie-json",
          "captured_at": AT}, "not_json"),
        ({"url": DETAIL.format("111"), "data": {"sportEvents": [], "bets": []}, "captured_at": AT},
         "parse_error"),
        ({"url": LIST, "data": {"sportEvents": [], "bets": []}}, "parse_error"),
        ("nie-dict", "parse_error"),
        ({"url": "https://push.nike.sk/n1/match/1/bets/portal/", "data": {}, "captured_at": AT},
         "unknown_url"),                                    # LIVE push nepatrí do CDP cesty
    ]
    for item, code in cases:
        assert src.accept(item) == code, (item, code)
    assert src.collect() == []                              # odmietnuté nikam neviedlo
    skip = {"url": "https://www.nike.sk/__surebet_blocked", "data": {"status": 429},
            "captured_at": AT}
    assert src.accept(skip) is None, "hlásenie bloku sa konzumuje bez vplyvu"
    assert src.collect() == []
    st = src.status()
    assert st["rejected"]["unknown_url"] == 2 and st["rejected"]["parse_error"] == 3


def test_freshness_stale_and_resync():
    from ...ingestion.adapter import BatchBuilder, Item
    from ...ingestion.contract import Health as H

    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        assert src.accept(item) is None
    (snapshot,) = src.collect()
    fixtures = list(snapshot.fixtures)
    # vek kurzu riadi max_age, nie ttl dávky: dlhé ttl odhalí práve PRE_MAX_AGE
    builder = BatchBuilder(INFO.bookmaker, "prematch", lambda: AT)
    store = OddsStore(clock=lambda: AT)
    store.apply(builder.build([Item.of(fx) for fx in fixtures], H(True, "ok", (), 7200.0)))
    assert testkit.prices(store, INFO.bookmaker, False, AT)["1019828022"]["h2h"] == {
        "home": 3.55, "draw": 3.55, "away": 1.89}
    assert testkit.prices(store, INFO.bookmaker, False, AT + PRE_MAX_AGE - 1), "pred max_age ešte platí"
    assert testkit.prices(store, INFO.bookmaker, False, AT + PRE_MAX_AGE + 1) == {}, "po max_age staré"
    src.resync("prematch")
    (batch,) = src.collect()
    assert batch.kind == "snapshot", "resync vynúti snapshot"


def test_plan_wanted_sorted_and_fresh_excluded():
    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        if "search/portal" in item["url"]:
            assert src.accept(item) is None
    assert src.plan(AT + 5, [])["wanted"] == ["1015894699", "1019828044", "1019828022", "1019828023"]
    detail = {"url": DETAIL.format("1019828022"), "host": "nike.sk", "body": None,
              "data": load()["details"][0], "captured_at": AT, "via": None}
    assert src.accept(detail) is None
    assert src.plan(AT + 5, [])["wanted"] == ["1015894699", "1019828044", "1019828023"]
    assert "1019828022" in src.plan(AT + PRE_MAX_AGE + 1, [])["wanted"], "prehľad po max_age znovu chce"


def test_real_engine_through_remote_adapter():
    from ...ingestion import contract
    now = AT
    src = CaptureSource(clock=lambda: now)
    for item in upload_items(now):
        assert src.accept(item) is None
    collector = OddsStore(clock=lambda: now)
    for batch in src.collect():
        collector.apply(batch)
        assert batch.health.usable and batch.source == "prematch"

    class _Reply:
        def __init__(self, payload): self._payload = payload
        def raise_for_status(self): pass
        def json(self): return self._payload

    responses = {}
    code, sources = wire.respond(collector, wire.PREFIX + "sources", {})
    assert code == 200 and sources == [{"bookmaker": "NikeSK", "source": "prematch"}]
    code, snapshot = wire.respond(collector, wire.PREFIX + "changes",
                                  {"bookmaker": "NikeSK", "source": "prematch"})
    assert code == 200
    assert contract.from_json(snapshot).kind == "snapshot"
    responses[wire.PREFIX + "sources"] = sources
    responses[wire.PREFIX + "changes"] = snapshot

    class _Http:
        def get(self, url, params=None, headers=None, timeout=None):
            for key, payload in responses.items():
                if url.endswith(key):
                    return _Reply(payload)
            raise AssertionError(url)

    from .adapter import build
    remote = build()
    assert remote.info.key == "nike" and remote.info.live is False
    from ...ingestion.wire import RemoteAdapter
    remote = RemoteAdapter(INFO, "http://127.0.0.1:8799", "", clock=lambda: now, http=_Http())
    (batch,) = remote.collect()
    assert batch.health.usable and batch.bookmaker == "NikeSK"
    assert len(batch.fixtures) == 4

    reader = OddsStore(clock=lambda: now)
    reader.apply(batch)
    events, report = bridge.export(reader, INFO.bookmaker, False, now)
    assert report.events >= 1 and any(ev.id.endswith("1019828022") for ev in events)
    assert bridge.export(reader, INFO.bookmaker, True, now)[0] == [], "CDP cesta je PREMATCH only"
    ev = next(ev for ev in events if ev.id.endswith("1019828022"))
    rival = testkit.rival(ev, "OtherBook", {"h2h": {"away": 3.4}}, updated=now)

    def evaluate(other):
        return find_surebets(merge_sources([[ev], [other]]), min_profit=0.5, now=now)

    assert evaluate(rival), "Nike 1.89 vs OtherBook 3.40 na rovnakom výsledku"
    false_live = testkit.rival(ev, "OtherBook", {"h2h": {"away": 3.4}}, updated=now)
    false_live.live = True
    assert evaluate(false_live) == []
    assert evaluate(testkit.rival(ev, "OtherBook", {"h2h_regtime": {"away": 3.4}}, updated=now)) == []
    st = src.status()
    assert st["fixtures"] == 4 and st["detailed"] == 4 and st["sports"] == {"1": 4}
    assert st["markets"] == 172 and st["selections"] == 575 and st["accepted"] == 8


def test_pruning_last_event_still_emits_removed():
    """Keď čistenie odreže posledný zápas, ďalšia dávka musí byť delta s `removed` – inak zápas
    zostane v store navždy."""
    clock = {"now": AT}
    src = CaptureSource(clock=lambda: clock["now"])
    for item in upload_items(AT):
        assert src.accept(item) is None
    ids = {fx.id for fx in src.collect()[0].fixtures}
    assert len(ids) == 4
    clock["now"] = AT + 25 * 86400.0        # horizont = posledné capture - 7 dní, teda za všetkými štyrmi
    detail = load()["details"][0]
    later = {"url": DETAIL.format(detail["sportEvents"][0]["sportEventId"]), "host": "nike.sk", "body": None,
             "data": detail, "captured_at": clock["now"], "via": None}
    assert src.accept(later) is None, "staré zápasy padnú až v čistení, nie v accept"
    batch, = src.collect()
    assert batch.kind == "delta" and set(batch.removed) == ids and not batch.fixtures
    assert not src._listed and not src._details
    assert src.collect()[0].removed == (), "po výmaze už nie je čo odstraňovať"



# ------------------------------------------------------------------ katalóg menu a prechod katalógom

CATALOGUE = ("https://www.nike.sk/api-gw/nikeone/v1/init-data/portal"
             "?live=false&prematch=true&results=false")


def list_url(menu: str = "%2Ffutbal", day: str = "2026-11-18", *, pid: str | None = None,
             page: int = 0, chains: int = 1, end: str | None = None, started: float | None = None) -> str:
    """Zoznamová URL so značkami, aké posiela `tools/bet365-cdp/nike.mjs` po úpravách."""
    url = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal"
           f"?date={day}&limit=100&live=false&menu={menu}&minutes&order=&prematch=true&results=false")
    if pid is not None:
        url += f"&pass={pid}&page={page}&chains={chains}" + (f"&end={end}" if end else "")
        if started is not None:
            url += f"&pass_started_at={started}"
    return url


def page(data: dict, at: float = AT, **kw) -> dict:
    return {"url": list_url(**kw), "host": "nike.sk", "body": None,
            "data": {"sportEvents": data["sportEvents"], "bets": data["bets"]}, "captured_at": at, "via": None}


def test_catalogue_declares_menus():
    """init-data/portal = deklarácia ponuky: koreňové menu (reálny záznam), staršie capture neprepíše."""
    src = CaptureSource(clock=lambda: AT)
    catalogue = {"url": CATALOGUE, "host": "nike.sk", "body": None,
                 "data": load()["catalogue"], "captured_at": AT, "via": None}
    assert src.accept(catalogue) is None
    assert src.status()["menus_declared"] == 32, "záznam z 18. 11. 2026: 32 koreňových menu"
    assert len(src._declared) == 32 and all(slug.count("/") == 1 for slug in src._declared)
    assert src._declared["/stolny-tenis"] == "61" and "/futbal/slovensko/nike-liga" not in src._declared
    stale = dict(catalogue, captured_at=AT - 60,
                 data={"menu": {"items": [{"slug": "/futbal", "sportId": 1}]}})
    assert src.accept(stale) is None and src.status()["menus_declared"] == 32, "requeue nemaže deklaráciu"
    assert src.accept(dict(catalogue, captured_at=AT + 1, data={"menu": "nie"})) == "parse_error"
    assert src.status()["menus_declared"] == 32, "nezmyselné init-data deklaráciu nemení"


def test_pass_termination_and_diagnostics():
    """Prechod katalógom: strany per menu, dôvody konca reťazcov, neúplný prechod sa prizná."""
    src = CaptureSource(clock=lambda: AT)
    data = load()["details"][0]
    assert src.accept(page(data, pid="1000", chains=4)) is None            # prebieha: bez `end`
    st = src.status()
    assert (st["chains"], st["chains_declared"], st["ends"]) == (1, 4, {}), st
    assert src.accept(page(data, pid="1000", menu="%2Fhokej", chains=4, end="done")) is None
    assert src.accept(page(data, pid="1000", menu="%2Ftenis", chains=4, end="repeat")) is None
    st = src.status()
    assert st["pages"] == {"/futbal": 1, "/hokej": 1, "/tenis": 1} and st["menus_listed"] == 3
    assert st["ends"] == {"done": 1, "repeat": 1}, st["ends"]
    assert st["chains_open"] == 1, "reťazec bez `end` = prerušený (chyba/blok), nepočíta sa ako koniec"
    assert st["swept"] == [], "neúplný prechod (chýba tretí reťazec, jeden sa zacyklil) nič neodsúdi"
    gaps = src.collect()[0].coverage.gaps
    assert any("nedobehol celý" in g and "repeat" in g for g in gaps), gaps
    assert any("3 z 4 reťazcov" in g for g in gaps), gaps
    # strana staršieho prechodu (requeue) diagnostiku novšieho neprepíše
    assert src.accept(page(data, pid="999", chains=1, end="done")) is None
    assert src.status()["chains_declared"] == 4


def test_incomplete_pass_no_removals():
    """Odstraňuje sa len z menu, ktoré prechod prešiel celé; neúplný prechod nemení stav."""
    clock = {"now": AT + 5}
    src = CaptureSource(clock=lambda: clock["now"])
    details = load()["details"]
    both = {"sportEvents": [d["sportEvents"][0] for d in details[:2]],
            "bets": [b for d in details[:2] for b in d["bets"]]}
    first, second = (str(d["sportEvents"][0]["sportEventId"]) for d in details[:2])
    one = {"sportEvents": details[0]["sportEvents"], "bets": details[0]["bets"]}

    assert src.accept(page(both, at=clock["now"], pid="1000", end="done")) is None
    (snapshot,) = src.collect()
    assert {fx.id for fx in snapshot.fixtures} == {first, second} and not snapshot.removed
    assert src.status()["swept"] == ["/futbal"]

    clock["now"] = AT + 15
    assert src.accept(page(one, at=clock["now"], pid="2000", chains=2)) is None   # neúplný: 1 z 2
    (delta,) = src.collect()
    assert delta.removed == () and set(src._listed) == {first, second}, \
        "neúplný prechod nesmie vyhodiť zápas, ktorý v ňom chýba"

    clock["now"] = AT + 30
    assert src.accept(page(one, at=clock["now"], pid="3000", end="done")) is None
    (delta,) = src.collect()
    assert set(delta.removed) == {second} and set(src._listed) == {first}, \
        "úplne prejdené menu bez zápasu = zápas zo zdroja zmizol"


def test_catalogue_keeps_detail_captured_during_pass_before_first_page():
    src = CaptureSource(clock=lambda: AT + 20)
    one, two = load()["details"][:2]
    assert src.accept(page(one)) is None
    src.collect()
    eid = one["sportEvents"][0]["sportEventId"]
    assert src.accept({"url": DETAIL.format(eid), "host": "nike.sk", "body": None, "data": one,
                       "captured_at": AT + 8}) is None
    assert src.accept(page(two, at=AT + 10, pid="1001", end="done", started=AT + 5)) is None
    (delta,) = src.collect()
    assert not delta.removed and any(fx.id == eid and fx.confirmed_at == AT + 8 for fx in delta.fixtures)
    assert src.accept(page(two, at=AT + 15, pid="1002", end="done", started=AT + 13)) is None
    assert src.collect()[0].removed == (eid,)


def test_unknown_sport_collected():
    """Menu mimo mapovania (napr. nová esport hra) sa zbiera: sport=None, trhy bez sémantiky."""
    src = CaptureSource(clock=lambda: AT)
    data = load()["details"][0]
    assert src.accept(page(data, menu="%2Fleague-of-legends", pid="1000", end="done")) is None
    (batch,) = src.collect()
    fx = batch.fixtures[0]
    assert fx.sport is None and fx.extra["sports_slug"] == "/league-of-legends"
    assert fx.markets and all(m.semantics is None for m in fx.markets)
    assert src.status()["menus_listed"] == 1

def run():
    test_recordings()
    test_late_promo_metadata_retracts_semantics_without_refreshing_prices()
    test_accept_list_then_detail_confirmed_at()
    test_newest_capture_wins()
    test_rejections_never_raise()
    test_pruning_last_event_still_emits_removed()
    test_freshness_stale_and_resync()
    test_plan_wanted_sorted_and_fresh_excluded()
    test_catalogue_declares_menus()
    test_pass_termination_and_diagnostics()
    test_incomplete_pass_no_removals()
    test_catalogue_keeps_detail_captured_during_pass_before_first_page()
    test_unknown_sport_collected()
    test_real_engine_through_remote_adapter()
    print("Niké CDP: záznamy, plan, odmietnutia, čerstvosť a arbitráž cez bránu OK")


if __name__ == "__main__":
    run()
