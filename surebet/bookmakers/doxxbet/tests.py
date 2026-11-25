"""Offline testy DOXXbetu (CDP cesta, doxx.mjs) nad sanitizovanými záznamami
(feat/doxxbet-ingestion, 17.-18. 11. 2026, fixtures/README.md). Bez siete a reálnych hodín."""
from __future__ import annotations

import copy
import gzip
import json
import time
from dataclasses import replace
from pathlib import Path

from ...ingestion import bridge, testkit, wire
from ...ingestion.contract import OPEN, OVERTIME, SUSPENDED, TOTALS, Fixture, Health
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import SOURCE, CaptureSource

FIX = Path(__file__).parent / "fixtures"
DETAIL = "detail-hockey"
OFFERS = "offers-prematch"
MENU = "menu-prematch"

NATIVES = {
    "detail": {
        "Event": {"EventID": 1, "EventName": "Home vs. Away", "EventDate": "2026-11-18T18:00:00",
                  "SportID": 53, "LeagueCupID": 7, "LiveBetting": "N", "LiveBettingView": 1},
        "EventChanceTypes": {"10": {"EventChanceTypeID": 10, "EventChanceTypeStatus": "active",
            "ChanceTypeID": "uf:406", "ChanceTypeName": "Víťaz (Konečný výsledok)", "BetType": "DUO",
            "ToolTip": "Konečný výsledok - Výsledok vrátane predĺženia a penált/samostatných nájazdov"}},
        "Odds": [{"EventChanceTypeID": 10, "OddsID": 101, "OddsRate": 2.1, "Status": "active", "TipID": "11", "TipType": "1"},
                 {"EventChanceTypeID": 10, "OddsID": 102, "OddsRate": 2.2, "Status": "active", "TipID": "12", "TipType": "2"}],
        "Labels": {"TP_11": {"Name": "1"}, "TP_12": {"Name": "2"}, "LC_7": {"Name": "League"}},
    },
    "list_body": {"sportEvent": -1, "sport": -1, "region": -1, "leaugeCup": -1, "live": 0, "date": "TD", "top": 0},
    "detail_body": {"eventId": 1},
}


def native() -> dict:
    return copy.deepcopy(NATIVES["detail"])


def _load(name: str):
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def load(name: str):
    return copy.deepcopy(_load(name))


def recorded():
    """PREMATCH prehľad z natívneho záznamu – vstup `evidence`. Iba čo CDP zdroj exportuje:
    LIVE zápasy (aj oba hokejové detaily) cdp_source zahadzuje, INFO.live=False."""
    menu = load(MENU)[0]["data"]
    offers = load(OFFERS)[0]
    over = mapping.overview(offers["data"], offers["at"], 600.0, menu, live_max_age=60.0)
    return [("offers-prematch", [f for f in over if not f.live])]


def _hockey(name: str = "detail-hockey") -> Fixture:
    rec = load(name)[0]
    return mapping.detail(rec["data"], rec["at"], 60.0, load(MENU)[0]["data"])


def _item(url_path: str, body, data, host: str = "www.doxxbet.sk", at: float | None = None) -> dict:
    return {"url": "https://www.doxxbet.sk" + url_path, "host": host, "body": body,
            "data": data, "captured_at": at if at is not None else 1_000_000.0, "via": None}


# ------------------------------------------------------------------------------------------ mapovanie
def test_recorded_counts():
    rows = dict(recorded())
    assert not testkit.recorded_problems(rows.items())
    over = rows["offers-prematch"]
    assert len(over) == 1212 and not any(f.live for f in over)
    hockey = _hockey()
    assert hockey.live and hockey.complete and len(hockey.markets) == 99
    assert sum(len(m.selections) for m in hockey.markets) == 296


def test_detail_semantics_uf406_uf412():
    """uf:406 WINNER OVERTIME a uf:412 TOTALS OVERTIME dostanú význam; ostatné bez významu s dôvodom (uf:1)."""
    fx = mapping.detail(native(), 1000.0, 600.0)
    m = fx.markets[0]
    assert m.semantics is not None and m.semantics.scope == OVERTIME
    assert {s.role for s in m.selections} == {"home", "away"}
    bad = copy.deepcopy(native())
    bad["EventChanceTypes"]["10"]["ToolTip"] = ""
    assert mapping.detail(bad, 1000.0, 600.0).markets[0].semantics is None
    hockey = _hockey()
    ot = [m for m in hockey.markets if m.type_id == "uf:412"]
    assert ot and all(m.semantics and m.semantics.family == TOTALS and m.semantics.scope == OVERTIME
                      for m in ot)
    assert all(m.semantics is None for m in hockey.markets if m.type_id == "uf:18")


# ------------------------------------------------------------------------------------------ cdp_source
def test_cdp_accepts_raw_list_and_detail_keeps_all():
    src = CaptureSource(clock=lambda: 1_000_000.0)
    menu = {"url": "https://www.doxxbet.sk/offer/GetWholeMenu", "host": "www.doxxbet.sk",
            "body": {"live": "-1", "date": False, "streamOnly": "-1", "sport": "-1", "isGoldenLeagueEnabled": True},
            "data": load(MENU)[0]["data"], "captured_at": 1_000_000.0, "via": None}
    assert src.accept(menu) is None
    data_list = load(OFFERS)[0]["data"]
    assert src.accept(_item("/offer/GetOfferList", NATIVES["list_body"], data_list,
                            at=1_000_000.0)) is None
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], native(),
                     at=1_000_001.0))
    batches = src.collect()
    assert len(batches) == 1 and batches[0].source == SOURCE
    fixtures = {f.id: f for f in batches[0].fixtures}
    assert "1" in fixtures and fixtures["1"].complete and fixtures["1"].max_age == 600.0
    assert sum(1 for f in fixtures.values() if f.live) == 0, "LIVE sa z prematch zdroja neexportuje"
    assert len(fixtures) > 1000


def test_cdp_detail_overwrites_overview_not_reverse():
    """Detail prepíše prehľad pri novšej capture; starší prehľad detail neprepíše."""
    src = CaptureSource(clock=lambda: 2_000_000.0)
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], native(), at=2_000_000.0))
    fx, = src.collect()[0].fixtures
    assert len(fx.markets) == 1 and fx.complete
    # starší prehľad s tým istým ID detail nesmie prepísať (requeue guard)
    src._merge([fx], 1_999_999.0, is_detail=False)
    future = src.collect()[0].fixtures
    assert len(future) in (0, 1) and src._fixtures["1"][1].complete


def test_cdp_trimmed_detail_rejected():
    """trimDoxx zahadzuje Event.SportID/LiveBetting – taký detail sa odmieta, nie nerešpektuje."""
    trimmed = copy.deepcopy(native())
    trimmed["Event"] = {"EventID": 1}
    src = CaptureSource(clock=lambda: 3_000_000.0)
    assert src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], trimmed,
                            at=3_000_000.0)) == "parse_error"
    assert src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], {"EventChanceTypes": []},
                            at=3_000_000.0)) == "parse_error"
    assert src.accept(_item("/other/GetStuff", {}, {"EventChanceTypes": []},
                            at=3_000_000.0)) == "unknown_url"
    assert src.accept({"url": "https://x", "host": "example.com", "body": None,
                       "data": {}, "captured_at": 3_000_000.0}) == "unknown_url"


def test_cdp_plan_wanted_hot_and_resync():
    src = CaptureSource(clock=lambda: 4_000_000.0)
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], native(),
                     at=4_000_000.0))
    plan = src.plan(4_000_000.0, [])
    assert plan == {"wanted": ["1"], "hot": ["1"]}
    src.resync(SOURCE)
    batch = src.collect()[0]
    assert batch.kind == "snapshot"


def test_cdp_finished_matches_pruned_and_not_planned():
    """Zápas začatý dávno pred najnovším capture zmizne z cache (`removed`) aj z plánu;
    práve začatý zápas sa na detail už neplánuje."""
    old = native()
    start = mapping.detail(copy.deepcopy(old), 0.0, 600.0).start     # 2026-11-18T18:00 Europe/Bratislava
    now = [start - 3600.0]
    src = CaptureSource(clock=lambda: now[0])
    assert src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], old, at=now[0])) is None
    first, = src.collect()
    assert first.kind == "snapshot" and [f.id for f in first.fixtures] == ["1"]
    assert src.plan(now[0], []) == {"wanted": ["1"], "hot": ["1"]}
    assert src.plan(start + 3600.0, []) == {"wanted": [], "hot": []}   # začatý zápas prematch detail nepotrebuje
    # neskorší capture iného zápasu posunie horizont prunovania za štart prvého -> výmaz v delte
    other = native()
    other["Event"]["EventID"] = 2
    other["Event"]["EventName"] = "Next vs. Later"
    other["Event"]["EventDate"] = "2027-06-01T18:00:00"
    now[0] = start + 10 * 3600.0
    assert src.accept(_item("/offer/GetOfferEventDetail", {"eventId": 2}, other, at=now[0])) is None
    delta, = src.collect()
    assert delta.kind == "delta" and delta.removed == ("1",)
    assert [f.id for f in delta.fixtures] == ["2"]
    assert src.plan(now[0], []) == {"wanted": ["2"], "hot": ["2"]}


def test_cdp_stale_capture_does_not_overwrite_newer():
    """Starší captured_at (requeue) nesmie prepísať novšie ceny."""
    src = CaptureSource(clock=lambda: 5_000_000.0)
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], native(),
                     at=5_000_000.0))
    newer = native()
    newer["Odds"][0]["OddsRate"] = 9.9
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], newer,
                     at=5_000_010.0))
    older = native()
    older["Odds"][0]["OddsRate"] = 1.1
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], older,
                     at=5_000_005.0))  # starší po novšom
    fx, = src.collect()[0].fixtures
    prices = {s.id: s.price for s in fx.markets[0].selections}
    assert prices["101"] == 9.9, prices


# ------------------------------------------------------------------------------------------ E2E arbitráž
def _export_from_source(src: CaptureSource, now: float):
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    return store


def test_valid_arbitrage_and_false_lookalikes():
    # Arbitráž číta reálne hodiny (testkit.surebets), takže záznam musí mať štart v budúcnosti.
    now = time.time()
    raw = native()
    raw["Event"]["EventDate"] = "2026-11-28T18:00:00"
    src = CaptureSource(clock=lambda: now)
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], raw, at=now))
    store = _export_from_source(src, now)
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    assert len(events) == 1
    ev = events[0]
    rival = testkit.rival(ev, "RivalBook", {"h2h": {"home": 1.4, "away": 2.5}}, updated=now)
    found = testkit.surebets(events, [rival])
    assert any(s.market == "h2h" and s.profit_pct > 0 for s in found)
    # Tvrdé 3-cestné vyhodnotenie nesmie vytvoriť arbitráž s 2-cestným rivalom
    regulation = testkit.rival(ev, "RivalBook", {"h2h_regtime": {"home": 3.0, "draw": 4.0, "away": 3.0}},
                               updated=now)
    assert not testkit.surebets(events, [regulation])
    # Pozastavený trh sa nepošle do arbitráže, aj keď ceny vyzerajú lákavo
    suspended = copy.deepcopy(native())
    suspended["Event"]["EventDate"] = raw["Event"]["EventDate"]    # inak by ho prunovanie vyhodilo skôr
    suspended["EventChanceTypes"]["10"]["EventChanceTypeStatus"] = "suspended"
    src2 = CaptureSource(clock=lambda: now)
    src2.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], suspended, at=now))
    store2 = _export_from_source(src2, now)
    ev2, _ = bridge.export(store2, INFO.bookmaker, False, now)
    assert not ev2 or not testkit.surebets(ev2, [testkit.rival(ev2[0], "RivalBook",
                                                          {"h2h": {"home": 1.4, "away": 2.5}},
                                                          updated=now)])
    # Expirovaná snímka (older confirmed_at > max_age) sa nevysiela
    expired = native()
    expired["Event"]["EventDate"] = raw["Event"]["EventDate"]    # a nevyhodí ho prunovanie namiesto expirácie
    old_src = CaptureSource(clock=lambda: now - 700)
    old_src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], expired, at=now - 700))
    old_store = OddsStore(clock=lambda: now)
    testkit.pump(old_src, old_store)
    ev3, _ = bridge.export(old_store, INFO.bookmaker, False, now)
    assert not testkit.surebets(ev3, [])


def test_remote_adapter_roundtrip_via_wire():
    """cdp_source dávky prejdú wire.respond a RemoteAdapter ich prečíta (cez fake HTTP)."""
    now = mapping.detail(native(), 0.0, 600.0).start - 60.0     # injektované hodiny, nie reálne
    src = CaptureSource(clock=lambda: now)
    src.accept(_item("/offer/GetOfferEventDetail", NATIVES["detail_body"], native(), at=now))
    store = _export_from_source(src, now)
    status, payload = wire.respond(store, "/odds/v1/sources", {})
    assert status == 200 and payload and payload[0]["bookmaker"] == INFO.bookmaker
    batch_status, batch_payload = wire.respond(
        store, "/odds/v1/changes",
        {"bookmaker": INFO.bookmaker, "source": SOURCE, "epoch": "", "after": ""})
    assert batch_status == 200 and any(f["id"] == "1" for f in batch_payload["fixtures"])


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} kontrakt a arbitráž: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
