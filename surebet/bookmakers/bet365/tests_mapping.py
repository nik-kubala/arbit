"""Retencia skutočných natívnych ponúk a ich identity, nie layoutových počtov."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

from .mapping import map_snapshot

FIX = Path(__file__).parent / "fixtures"


def load(name):
    with gzip.open(FIX / (name + ".json.gz"), "rt", encoding="utf-8") as handle:
        return json.load(handle)


def response(name, suffix):
    return next(r for r in load(name) if r["type"] == "http" and r["path"].endswith(suffix))


def native_price_ids(fixtures):
    return {s.extra["native"]["ID"] for f in fixtures for m in f.markets for s in m.selections
            if s.extra.get("native", {}).get("ID") and s.price is not None
            and s.extra["native"].get("OD") not in (None, "", "0/0")}


def test_prematch_identity_full_result_and_all_price_ids():
    raw = response("prematch", "/coupon")
    fixtures = map_snapshot(raw["data"], raw["at"], path=raw["path"])
    match = next(f for f in fixtures if f.id == "202407734")
    assert (match.home, match.away, match.sport, match.live) == ("Wales", "Portugal", "soccer", False)
    assert match.start is not None
    assert len(native_price_ids(fixtures)) == 716
    winner = next(m for m in match.markets if m.type_id == "40" and m.semantics is not None)
    assert winner.semantics.way == 3 and winner.semantics.scope == "regulation"
    assert {s.id: (s.role, s.price) for s in winner.selections} == {
        "148397563": ("home", 6.25), "148397566": ("draw", 5.25), "148397567": ("away", 1.42)}
    altered = raw["data"].replace("CC=UEFA-NAT-LGE-A", "CC=NONSTANDARD-FORMAT")
    variants = map_snapshot(altered, raw["at"], path=raw["path"])
    assert all(m.semantics is None for f in variants for m in f.markets if m.type_id == "40")


def test_hockey_aliases_do_not_split_one_fixture():
    raw = response("hockey-catalogue", "/upcomingmatches")
    fixtures = map_snapshot(raw["data"], raw["at"], path=raw["path"])
    assert len(native_price_ids(fixtures)) == 402
    match = next(f for f in fixtures if f.id == "204680738")
    assert (match.home, match.away, match.sport) == ("PHI Flyers", "BUF Sabres", "icehockey")
    native_fi = {s.extra["native"].get("FI") for m in match.markets for s in m.selections if s.price is not None}
    assert {"204680738", "204680739", "204680741"} <= native_fi
    assert not any(f.id in ("204680739", "204680741") for f in fixtures)


def test_virtual_and_enhanced_prices_are_not_regular_markets():
    raw = response("prematch", "/coupon")
    fixtures = map_snapshot(raw["data"], raw["at"], path=raw["path"])
    enhanced = [m for f in fixtures for m in f.markets if m.type_id == "4001"]
    assert enhanced and all(m.semantics is None and m.note for m in enhanced)
    virtual = raw["data"].replace("CC=UEFA-NAT-LGE-A", "CC=Virtual Ice Hockey")
    mapped = map_snapshot(virtual, raw["at"], path=raw["path"])
    assert all(f.sport != "icehockey" and not any(m.semantics for m in f.markets) for f in mapped)


def _live_detail():
    """Telo snímky LIVE detailu (téma 6V<zápas>) tak, ako ho dostane map_snapshot."""
    raw = next(r for r in load("live") if r["type"] == "ws" and r["data"].startswith("\x146V204628515C1A"))
    return raw["data"]


def test_live_identity_is_event_id_and_start_is_unknown():
    fixtures = map_snapshot(_live_detail(), 1000.0, transport="ws")
    match = next(f for f in fixtures if f.id == "204628515")
    assert (match.home, match.away, match.sport, match.live) == ("Singapur", "Brazília", "soccer", True)
    assert match.start is None                      # TU je čas rámca, nie začiatok zápasu
    native_fi = {s.extra["native"]["FI"] for m in match.markets for s in m.selections if s.price is not None}
    assert "204640077" in native_fi                 # FI riadkov je id ponuky, nie zápasu


def _inplay(name):
    """Telo snímky InPlay (`F` rámec) tak, ako ho dostane map_snapshot."""
    return next(r["data"] for r in load(name) if r["type"] == "ws" and r["data"].startswith("\x14InPlay_26_0"))


def test_inplay_header_keeps_native_market_type():
    """LIVE InPlay nemá `MG`: typ trhu je v `MA.ID` hlavičky, ktorá deklaruje počet stĺpcov `CN`."""
    markets = [m for f in map_snapshot(_inplay("hockey-live"), 1000.0, transport="ws")
               for m in f.markets if (m.name or "").startswith("Konečný výsledok")]
    assert len(markets) == 20                       # surový F rámec; evidence po prehratí záznamu vidí 19
    assert {m.type_id for m in markets} == {"1777"}   # pred opravou bol typ prázdny
    assert {len(m.selections) for m in markets} == {3}
    assert all(m.semantics is None and m.note for m in markets)


def test_column_header_id_is_not_a_market_type():
    """Hlavička stĺpca (`MA` s číselným ID a bez `CN`) je meno výsledku, nie typ trhu.

    Syntetické telo (testovacia konštrukcia, nie dôkaz o webe) má hlavičku stĺpca bez `CN` a výsledky bez
    vlastného typu – natívny typ takej ponuky nie je známy a nesmie sa ním stať ID výsledku (1/2/3).
    """
    body = ("F|CL;ID=1;|EV;FI=11;N2=A;N3=B;CC=C;BC=20300101000000;|"
            "MA;ID=1;NA=A;|PA;ID=21;FI=11;OD=2/1;|PA;ID=22;FI=11;OD=2/1;|")
    fixture = next(f for f in map_snapshot(body, 1000.0) if f.id == "11")
    assert fixture.markets and all(m.type_id in (None, "") for m in fixture.markets)
    fixtures = map_snapshot(_live_detail(), 1000.0, transport="ws")
    types = {m.type_id for f in fixtures for m in f.markets}
    assert not types & {"1", "2", "3"}               # kódy výsledkov 1/X/2 sa nesmú stať typom
    handicap = [m for f in fixtures for m in f.markets if (m.name or "").startswith("Hendikep (3 možnosti)")]
    assert {m.type_id for m in handicap} == {"10159", "50301", "50302", "50303", "50304"}


def test_status_is_never_open_when_the_bookmaker_says_otherwise():
    raw = response("prematch", "/coupon")
    unknown = raw["data"].replace("NA=Draw;N2=X;SU=0;", "NA=Draw;N2=X;SU=7;")
    assert unknown != raw["data"]
    match = next(f for f in map_snapshot(unknown, raw["at"], path=raw["path"]) if f.id == "202407734")
    winner = next(m for m in match.markets if m.type_id == "40")
    assert next(s for s in winner.selections if s.id == "148397566").status == "suspended"
    inherited = raw["data"].replace("|MG;XT=0;SY=dbg;", "|MG;XT=0;SY=dbg;SU=1;", 1)
    assert inherited != raw["data"]
    fixtures = map_snapshot(inherited, raw["at"], path=raw["path"])
    root = next(s for f in fixtures for m in f.markets for s in m.selections if s.id == "453772865")
    assert root.status == "suspended"          # riadok bez SU dedí stav skupiny


def test_unknown_outcomes_keep_prices_without_semantics():
    raw = response("prematch", "/coupon")
    altered = raw["data"].replace("NA=Draw;N2=X;SU=0;", "NA=Draw;N2=Q;SU=0;")
    assert altered != raw["data"]
    fixtures = map_snapshot(altered, raw["at"], path=raw["path"])
    assert all(m.semantics is None and m.note for f in fixtures for m in f.markets if m.type_id == "40")
    # druhá snímka (BetBoost) nesie vlastné ponuky; bez nadradeného EV by sa stratili
    assert {"148397567", "453772865"} <= native_price_ids(map_snapshot(raw["data"], raw["at"], path=raw["path"]))


def test_unknown_sport_and_missing_su_are_kept_unclassified():
    raw = response("prematch", "/coupon")
    altered = raw["data"].replace("F|CL;ID=1;", "F|CL;ID=9999;", 1)
    assert altered != raw["data"]
    fixtures = map_snapshot(altered, raw["at"], path=raw["path"])
    match = next(f for f in fixtures if f.id == "202407734")
    assert match.sport is None                       # neznámy šport sa zbiera, len sa neklasifikuje
    assert not any(m.semantics for f in fixtures for m in f.markets)
    assert native_price_ids(fixtures) == {
        s.extra["native"]["ID"] for f in map_snapshot(raw["data"], raw["at"], path=raw["path"])
        for m in f.markets for s in m.selections if s.extra["native"].get("ID") and s.price is not None}
    root = next(s for f in fixtures if f.id == "202407734" for m in f.markets for s in m.selections
                if s.id == "453772865")
    assert (root.price, root.status) == (8.0, "open")   # riadok bez SU nie je pozastavený


def test_slice_without_event_row_keeps_prices_and_priceboost_has_none():
    raw = next(r for r in load("prematch")
               if r["type"] == "http" and r["path"].endswith("/partial") and len(r["data"]) == 598)
    fixtures = map_snapshot(raw["data"], raw["at"], path=raw["path"])
    assert [f.id for f in fixtures] == ["202407734"]
    assert native_price_ids(fixtures) == {"457185159", "457185160", "457185161"}
    boost = response("live", "/priceboostv2")
    assert map_snapshot(boost["data"], boost["at"], path=boost["path"]) == []


def test_overview_retains_prices_without_event_fi():
    from .zap import parse_records

    raw = next(frame for r in load("live") if r["type"] == "ws"
               for frame in r["data"].split("\x08") if frame.startswith("\x14OVInPlay_26_0\x01F|"))
    expected = {row["ID"] for kind, row in parse_records(raw)
                if kind == "PA" and row.get("ID") and row.get("OD") not in (None, "", "0/0")}
    assert expected <= native_price_ids(map_snapshot(raw, 1000.0, transport="ws"))


def test_suspended_ancestor_never_exports_open_child():
    from ...ingestion.adapter import BatchBuilder, Item
    from ...ingestion.contract import Health
    from ...ingestion.store import OddsStore
    from ...ingestion.testkit import prices

    raw = ("F|CL;ID=1;|EV;FI=11;N2=A;N3=B;CC=UEFA-NAT-LGE-A;BC=20300101000000;|"
           "MG;ID=40;SU=0;|MA;MA=40;SU=0;|"
           "PA;ID=1;FI=11;N2=1;OD=2/1;SU=0;|PA;ID=2;FI=11;N2=X;OD=2/1;SU=0;|"
           "PA;ID=3;FI=11;N2=2;OD=2/1;SU=0;|")
    for marker in ("EV;FI=11;", "MG;ID=40;", "MA;MA=40;"):
        body = raw.replace(marker, marker + "SU=1;").replace("SU=1;SU=0;", "SU=1;")
        store = OddsStore(clock=lambda: 1000.0)
        builder = BatchBuilder("Bet365", "test", lambda: 1000.0)
        store.apply(builder.build([Item.of(f) for f in map_snapshot(body, 1000.0)], Health(True, "connected")))
        assert prices(store, "Bet365", False, 1000.0) == {}, marker

def test_priced_combined_offers_are_not_only_component_prices():
    raw = response("prematch", "/coupon")
    fixtures = map_snapshot(raw["data"], raw["at"])
    combined = [(m, s) for f in fixtures for m in f.markets for s in m.selections
                if s.extra["native"].get("BI") and not s.extra["native"].get("ID")]
    assert {s.id: s.price for m, s in combined}["3270060"] == 41.0
    assert len(combined) == 7 and all(m.semantics is None and m.note for m, s in combined)
    market = next(m for m, s in combined if s.id == "3270060")
    assert {row["ID"] for row in market.extra["native"]["components"]} == {"453585103", "460383641", "474470356"}


def test_native_class_overrides_channel_and_away_first_group():
    raw = next(r["data"] for r in load("hockey-live") if r["type"] == "ws" and "FI=204630469;" in r["data"])
    match = next(f for f in map_snapshot(raw, 1000, transport="ws") if f.id == "204630469")
    assert (match.sport_raw, match.sport) == ("17", "icehockey")
    group = ("F|CL;ID=17;|EV;C1=1;|MG;FI=11;CL=17;NA=BUF Sabres @ PHI Flyers;BC=20300101000000;|"
             "MA;MA=973;|PA;ID=21;FI=11;OD=1/1;|")
    match = next(f for f in map_snapshot(group, 1000) if f.id == "11")
    assert (match.home, match.away) == ("PHI Flyers", "BUF Sabres")



def run():
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_"):
            fn()


if __name__ == "__main__":
    run()
