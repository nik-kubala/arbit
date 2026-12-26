"""Offline testy DOXXbetu (CDP cesta, doxx.mjs) nad sanitizovanými záznamami
(feat/doxxbet-ingestion, 17.-18. 11. 2026, fixtures/README.md). Bez siete a reálnych hodín."""
from __future__ import annotations

import copy
import gzip
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ...ingestion import bridge, testkit, wire
from collections import Counter
from ...ingestion.contract import (CLOSED, DOUBLE_CHANCE, DRAW_NO_BET, OPEN, OVERTIME, REGULATION, SUSPENDED,
                                   TOTALS, WINNER, Fixture, Health)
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
    assert hockey.live and hockey.complete and len(hockey.markets) == 101    # 99 natívnych, uf:1 a uf:443 = 1X2 + dvojtip
    assert sum(len(m.selections) for m in hockey.markets) == 296
    assert sum(1 for m in hockey.markets if m.semantics) == 26


def test_detail_semantics_uf406_uf412():
    """uf:406/uf:412 = predĺženie (explicitný ToolTip); uf:1, uf:11, uf:18 = riadny čas (vedľa OT typov)."""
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
    rt = [m for m in hockey.markets if m.type_id == "uf:18"]
    assert len(rt) == 9 and all(m.semantics and m.semantics.scope == REGULATION and m.semantics.line
                                == float(m.extra["ParamLimit"].split()[-1]) for m in rt)
    # tímové počty (uf:19/uf:20) a pozastavené/neoverené typy ostávajú bez významu
    assert all(m.semantics is None for m in hockey.markets if m.type_id in ("uf:19", "uf:20", "uf:14", "uf:16"))
    dnb = [m for m in hockey.markets if m.type_id == "uf:11"]
    assert len(dnb) == 1 and dnb[0].semantics.family == DRAW_NO_BET and dnb[0].semantics.scope == REGULATION
    keys = {k for _m, k, _w, _d in bridge.describe(hockey, hockey.confirmed_at)[1] if k}
    assert {"h2h_regtime", "h2h", "rt_totals_4.5", "totals_4.5"} <= keys, keys


def _hockey_keys(mutate=None) -> dict[str, str]:
    """Kľúče trhov hokejového detailu podľa názvu trhu; `mutate` mení natívne riadky (negatívne prípady)."""
    rec = load(DETAIL)[0]
    data = copy.deepcopy(rec["data"])
    if mutate is not None:
        mutate({m["ChanceTypeName"]: m for m in data["EventChanceTypes"].values()})
    fx = mapping.detail(data, rec["at"], 60.0, load(MENU)[0]["data"])
    reason, rows = bridge.describe(fx, rec["at"])
    assert reason is None
    return {m.name: key if key else f"!{why}" for m, key, why, _d in rows}


def test_hockey_period_markets():
    """Úsek hokeja („N. Tretina - …“): obdobie z názvu trhu, kľúč je úsekový a nikdy sa nemieša so zápasovým.
    Dôkaz: detail-hockey.json.gz – uf:443/uf:459/uf:446/uf:452 nesú číslo tretiny v názve."""
    keys = _hockey_keys()
    assert {keys[n] for n in ("3. Tretina - Výsledok", "3. Tretina - Výsledok – dvojtip", "3. Tretina - Výsledok bez remízy",
                              "3. Tretina - Počet gólov 1", "3. Tretina - Počet gólov 2",
                              "3. Tretina - Oba tímy dajú gól")} == {
        "p3_h2h", "p3_dc", "p3_dnb", "p3_totals_1.0", "p3_totals_2.0", "p3_btts"}
    assert not {keys[n] for n in keys if keys[n].startswith("p3_")} & {"h2h", "h2h_regtime", "rt_totals_1.0", "rt_btts"}
    hockey = _hockey()
    by_name = {m.name: m for m in hockey.markets}
    assert {s.role: s.price for s in by_name["3. Tretina - Výsledok"].selections} == {
        "home": 3.7, "draw": 2.3, "away": 2.55}
    assert {s.role for s in by_name["3. Tretina - Oba tímy dajú gól"].selections} == {"yes", "no"}
    assert {s.role: s.price for s in by_name["3. Tretina - Počet gólov 1"].selections} == {"over": 1.37, "under": 2.45}
    # obdobie pochádza z názvu: ten istý typ s názvom „1. Tretina“ je prvý úsek, nie tretí
    renamed = _hockey_keys(lambda rows: rows["3. Tretina - Výsledok"].update(ChanceTypeName="1. Tretina - Výsledok"))
    assert renamed["1. Tretina - Výsledok"] == "p1_h2h"
    # čiara z názvu sa musí rovnať ParamLimit
    assert _hockey_keys(lambda rows: rows["3. Tretina - Počet gólov 1"].update(ParamLimit="ako 2"))[
        "3. Tretina - Počet gólov 1"] == "!unclassified"
    # bez ToolTipu nie je stávka bez remízy doložená
    assert _hockey_keys(lambda rows: rows["3. Tretina - Výsledok bez remízy"].update(ToolTip=""))[
        "3. Tretina - Výsledok bez remízy"] == "!unclassified"
    # názov hlási úsek -> zápasové pravidlo (uf:11) sa nesmie uplatniť ani s rovnakým ToolTipom
    assert _hockey_keys(lambda rows: rows["3. Tretina - Výsledok bez remízy"].update(ChanceTypeID="uf:11"))[
        "3. Tretina - Výsledok bez remízy"] == "!unclassified"
    # neznámy typ (variant) sa neklasifikuje ani pri doloženom názve
    assert _hockey_keys(lambda rows: rows["3. Tretina - Oba tímy dajú gól"].update(ChanceTypeID="uf:999"))[
        "3. Tretina - Oba tímy dajú gól"] == "!unclassified"
    # výber mimo presnej sady 1/X/2 (+ dvojtipy) ruší celý úsekový výsledok aj dvojtip
    rec = load(DETAIL)[0]
    data = copy.deepcopy(rec["data"])
    row = next(m for m in data["EventChanceTypes"].values() if m["ChanceTypeName"] == "3. Tretina - Výsledok")
    odds = data["Odds"].values() if isinstance(data["Odds"], dict) else data["Odds"]
    extra = {**next(o for o in odds if o["EventChanceTypeID"] == row["EventChanceTypeID"]), "_probe": True}
    extra["OddsID"], extra["TipType"] = 999_999_999, "GG"
    if isinstance(data["Odds"], dict):
        data["Odds"]["999999999"] = extra
    else:
        data["Odds"].append(extra)
    fx = mapping.detail(data, rec["at"], 60.0, load(MENU)[0]["data"])
    assert all(m.semantics is None for m in fx.markets if m.type_id == "uf:443")
    assert len([m for m in fx.markets if m.type_id == "uf:443"]) == 1, "výber navyše ostáva v kontrakte"


def test_basketball_overtime_result():
    """uf:219 „Výsledok (Vrátane predĺženia)“ = víťaz vrátane predĺženia (basketbal h2h), riadny čas nesie uf:1.
    Dôkaz: offers-prematch.json.gz/offers-live.json.gz, udalosť 83370032 (duo 1/2, názov s predĺžením)."""
    rec = load(OFFERS)[0]
    menu = load(MENU)[0]["data"]
    over = mapping.overview(rec["data"], rec["at"], 600.0, menu, live_max_age=60.0)
    fx = next(f for f in over if f.id == "83370032")
    reason, rows = bridge.describe(fx, rec["at"])
    assert reason is None and fx.live and fx.sport == "basketball"
    ot = [(m, key) for m, key, why, _d in rows if m.type_id == "uf:219"]
    assert len(ot) == 1 and ot[0][1] == "h2h", ot
    assert {s.role: s.price for s in ot[0][0].selections} == {"home": None, "away": 31.0}
    # bez „(Vrátane predĺženia)“ v názve, s trojcestným výsledkom alebo s iným športom význam nemá
    def keys(mutate=None) -> dict:
        data = copy.deepcopy(rec["data"])
        row = next(m for m in data["EventChanceTypes"] if m.get("ChanceTypeID") == "uf:219")
        if mutate is not None:
            mutate(row, data)
        patched = next(f for f in mapping.overview(data, rec["at"], 600.0, menu, live_max_age=60.0)
                       if f.id == "83370032")
        return {m.type_id: (key, why) for m, key, why, _d in bridge.describe(patched, rec["at"])[1]}
    assert keys()[("uf:219")] == ("h2h", None)
    assert keys(lambda row, _d: row.update(ChanceTypeName="Výsledok"))["uf:219"] == (None, "unclassified")
    assert keys(lambda row, _d: row.update(BetType="TRIO"))["uf:219"] == (None, "unclassified")
    # pravidlo je pripnuté na basketbal: ten istý riadok v hokeji význam nemá
    def hockey(row, data):
        for other in data["EventChanceTypes"]:
            if other.get("EventID") == row.get("EventID"):
                other["SportID"] = 53
    assert keys(hockey)["uf:219"] == (None, "unclassified")


def test_result_without_double_chance():
    """LIVE záznam má uf:1 TRIO len s 1/X/2 (basketbal 82838536, 82838660; hádzaná 83129680):
    dvojtip sa nevyrába, víťaz 1X2 sa klasifikuje; bez úplnej sady 1/X/2 trh význam nemá."""
    rec = load(OFFERS)[0]
    menu = load(MENU)[0]["data"]
    over = mapping.overview(rec["data"], rec["at"], 600.0, menu, live_max_age=60.0)
    fx = next(f for f in over if f.id == "82838536")
    reason, rows = bridge.describe(fx, rec["at"])
    assert reason is None and [(m.type_id, key) for m, key, _w, _d in rows] == [("uf:1", "h2h_regtime")]
    assert {s.role: s.price for s in rows[0][0].selections} == {"home": 1.06, "draw": 13.0, "away": 9.5}
    # chýbajúca remíza: trojcestný výsledok nie je úplný -> trh ostáva v kontrakte bez významu
    data = copy.deepcopy(rec["data"])
    mid = next(str(m["EventChanceTypeID"]) for m in data["EventChanceTypes"] if str(m.get("EventID")) == "82838536")
    data["Odds"] = {k: v for k, v in data["Odds"].items() if not (str(v["EventChanceTypeID"]) == mid and v["TipType"] == "X")}
    fx = next(f for f in mapping.overview(data, rec["at"], 600.0, menu, live_max_age=60.0) if f.id == "82838536")
    assert [(m.type_id, key, why) for m, key, why, _d in bridge.describe(fx, rec["at"])[1]] == [
        ("uf:1", None, "unclassified")]


def test_overview_main_markets_evidence():
    """Hlavné trhy prehľadu: význam len kde ho záznam dokazuje; spojený 1X2 + dvojtip sa rozdelí bez straty výberu."""
    over = dict(recorded())["offers-prematch"]
    fams = Counter((f.sport, m.type_id, m.semantics and m.semantics.family) for f in over for m in f.markets)
    assert fams[("icehockey", "uf:1", WINNER)] == fams[("icehockey", "uf:1", DOUBLE_CHANCE)] == 110
    assert fams[("basketball", "uf:1", WINNER)] == fams[("basketball", "uf:1", DOUBLE_CHANCE)] == 81
    assert fams[("tennis", "uf:186", WINNER)] == 133 and fams[("volleyball", "uf:186", WINNER)] == 31
    # futbal a hádzaná: remíza nedokazuje riadny čas (pohárové predĺženie) -> bez významu, s dôvodom
    assert fams[("soccer", "uf:1", None)] == 510 and fams[("handball", "uf:1", None)] == 31
    assert not any(f.sport == "soccer" and m.semantics for f in over for m in f.markets)
    hockey = next(f for f in over if f.sport == "icehockey" and f.markets)
    win, dc = hockey.markets
    assert dc.id == f"{win.id}/double" and {s.role for s in win.selections} == {"home", "draw", "away"}
    assert {s.role for s in dc.selections} == {"1X", "12", "X2"}
    rec = _load(OFFERS)[0]
    live = {c["EventChanceTypeID"] for c in rec["data"]["EventChanceTypes"] if c.get("LiveBetting") == "Y"}
    prematch_odds = sum(1 for r in rec["data"]["Odds"].values() if r["EventChanceTypeID"] not in live)
    assert sum(len(m.selections) for f in over for m in f.markets) == prematch_odds     # rozdelenie nič nestratí
    at = rec["at"]
    usable = sum(1 for f in over if (d := bridge.describe(f, at))[0] is None and any(k for _m, k, _w, _x in d[1]))
    assert usable == 365, usable


def test_legacy_equivalence_main_markets():
    """Starý parser (providers/extension.parse_doxx) ako orákulum: hokej 1X2 riadny čas a tenis/volejbal víťaz –
    rovnaké ceny tam, kde starý parser trh vydal (futbal starý parser mapoval bez dôkazu, preto sa neporovnáva)."""
    from ...providers.extension import parse_doxx
    rec = load(OFFERS)[0]
    legacy = {e.id[5:]: e for e in parse_doxx([{"data": rec["data"], "ts": rec["at"]}])}
    compared = 0
    for f in dict(recorded())["offers-prematch"]:
        ev = legacy.get(f.id)
        if ev is None or f.sport == "soccer":
            continue
        _reason, rows = bridge.describe(f, rec["at"])
        for m, key, _why, _d in rows:
            if key in ("h2h_regtime", "h2h") and key in ev.markets:
                ours = {s.role: s.price for s in m.selections}
                theirs = {o: qs[0].price for o, qs in ev.markets[key].items()}
                assert ours == theirs, (f.id, key, ours, theirs)
                compared += 1
    assert compared >= 250, compared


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


def _future_detail() -> dict:
    """Detail hokejového zápasu posunutý do budúcnosti (záznam v `fixtures/` je LIVE)."""
    raw = load("detail-hockey")[0]["data"]
    raw["Event"] = dict(raw["Event"], LiveBetting="N", EventDate="2026-12-01T18:00:00")
    return raw


def _list_body(raw: dict, *, price: float | None = None, suspended: bool = False) -> dict:
    """Telo `GetOfferList` pre jeden zápas: natívne polia eventu v každom riadku (CT_F), trh 'Výsledok'.

    `suspended=True` = natívny trh je suspendovaný a bez kurzov (tak ho vracia prehľad).
    """
    body = {k: copy.deepcopy(v) for k, v in raw.items() if k != "Event"}
    fields = {k: raw["Event"][k] for k in ("EventID", "EventName", "EventDate", "BetradarSportID",
                                           "LiveBetting", "RegionID", "LeagueCupID", "SportID")}
    rows = [dict(row, **fields) for row in body["EventChanceTypes"].values()
            if row.get("ChanceTypeName") == "Výsledok"]
    assert len(rows) == 1, "prehľad nesie práve trh 'Výsledok'"
    keep = str(rows[0]["EventChanceTypeID"])
    if suspended:
        rows = [dict(rows[0], EventChanceTypeStatus="suspended")]
    body["EventChanceTypes"] = rows
    odds = [o for o in body["Odds"] if str(o["EventChanceTypeID"]) == keep]
    body["Odds"] = [] if suspended else [dict(o, OddsRate=price) for o in odds] if price else odds
    return body


def _detail_item(raw: dict, at: float) -> dict:
    return _item("/offer/GetOfferEventDetail", {"eventId": raw["Event"]["EventID"]}, raw, at=at)


def _list_item(body: dict, at: float) -> dict:
    return _item("/offer/GetOfferList", NATIVES["list_body"], body, at=at)


def test_cdp_newer_list_keeps_detail_markets():
    """Novší prehľad obnoví ceny hlavných trhov, ale nesmie odobrať trhy, ktoré potvrdil detail.

    Reálny prehľad GetOfferList nesie len 'Výsledok' (1X2) – pri prepise celého zápasu by každý
    cyklus zoznam/detail vyrobil `market_removed` + `market_new` pre každý hlboký trh
    (25. 11. 2026: 149 520 odstránení za 7 h, 96 % trhov re-created).
    """
    raw = _future_detail()
    eid, keep = raw["Event"]["EventID"], str(_list_body(raw)["EventChanceTypes"][0]["EventChanceTypeID"])
    src = CaptureSource(clock=lambda: 1_000_000.0)
    assert src.accept(_detail_item(raw, 1_000_000.0)) is None
    detail_fx, = src.collect()[0].fixtures
    assert len(detail_fx.markets) > 50 and detail_fx.complete
    assert src.accept(_list_item(_list_body(raw, price=4.44), 1_000_015.0)) is None
    delta, = src.collect()
    assert delta.removed == ()
    fx, = delta.fixtures
    markets = {m.id: m for m in fx.markets}
    assert len(fx.markets) == len(detail_fx.markets), "trhy detailu ostávajú"
    assert fx.complete and fx.confirmed_at == 1_000_015.0, "zápas potvrdil novší prehľad"
    refreshed = markets[keep]
    assert refreshed.confirmed_at == 1_000_015.0 and refreshed.selections[0].price == 4.44
    other = next(m for m in fx.markets if m.id != keep and not m.id.endswith("/double"))
    assert other.confirmed_at == 1_000_000.0, "trh, ktorý prehľad nepriniesol, si drží svoj čas"
    assert [s.id for s in other.selections] == [s.id for m in detail_fx.markets if m.id == other.id
                                                for s in m.selections]


def test_cdp_suspended_list_market_suspends_derived_double():
    """Suspendovaný natívny trh v prehľade suspenduje aj odvodený dvojtip (`<id>/double`).

    Prehľad suspendovaný trh vráti bez kurzov, takže `mapping` z neho vyrobí len základné ID
    (dvojtip sa delí z kurzov). Bez prenosu stavu na odvodené trhy ostane `<id>/double` otvorený
    s pôvodnými kurzami a most ich používa až do expirácie. Ceny sa pritom neomladzujú.
    """
    raw = _future_detail()
    keep = str(_list_body(raw)["EventChanceTypes"][0]["EventChanceTypeID"])
    double_id = f"{keep}/double"
    src = CaptureSource(clock=lambda: 1_000_000.0)
    assert src.accept(_detail_item(raw, 1_000_000.0)) is None
    detail_fx, = src.collect()[0].fixtures
    before = next(m for m in detail_fx.markets if m.id == double_id)
    assert before.status == OPEN and before.selections, "detail nesie otvorený dvojtip s kurzami"
    assert src.accept(_list_item(_list_body(raw, suspended=True), 1_000_015.0)) is None
    fx, = src.collect()[0].fixtures
    markets = {m.id: m for m in fx.markets}
    assert markets[keep].status == SUSPENDED, "základný trh je suspendovaný"
    double = markets[double_id]
    assert double.status == SUSPENDED, "suspendovaný natívny trh suspenduje aj dvojtip"
    assert double.confirmed_at == 1_000_000.0, "staré ceny sa nesmú znova potvrdiť"
    assert [s.price for s in double.selections] == [s.price for s in before.selections]


def test_cdp_open_list_cannot_reopen_unconfirmed_double():
    """Prehľad, ktorý natívny trh znova otvorí len s 1/X/2, dvojtip neotvára.

    `mapping._result_split` vyrobí dvojtip len z úplnej sady 1X/12/X2 a prehľad nesie len hlavné trhy,
    takže OPEN natívneho trhu nie je potvrdením výberov `<id>/double`. Detail -> suspendovaný prehľad ->
    otvorený prehľad bez dvojtipov: dvojtip ostáva suspendovaný a needportuje sa, kým nepríde pozorovanie
    s jeho výbermi.
    """
    raw = _future_detail()
    fid = str(raw["Event"]["EventID"])
    keep = str(_list_body(raw)["EventChanceTypes"][0]["EventChanceTypeID"])
    double_id = f"{keep}/double"
    now = 1_000_045.0
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_detail_item(raw, 1_000_000.0)) is None
    assert next(m for m in src._fixtures[fid][1].markets if m.id == double_id).status == OPEN
    assert src.accept(_list_item(_list_body(raw, suspended=True), 1_000_015.0)) is None
    bare = _list_body(raw)                                     # prehľad vie len 1/X/2
    bare["Odds"] = [o for o in bare["Odds"] if o["TipType"] in ("1", "X", "2")]
    assert src.accept(_list_item(bare, 1_000_030.0)) is None
    markets = {m.id: m for m in src._fixtures[fid][1].markets}
    assert markets[keep].status == OPEN, "natívny trh je otvorený"
    assert markets[double_id].status == SUSPENDED, "OPEN natívneho trhu bez výberov dvojtip nepotvrdzuje"
    store = _export_from_source(src, now)
    exported = testkit.prices(store, INFO.bookmaker, False, now)
    assert "h2h_regtime" in exported[fid] and "dc" not in exported[fid], exported[fid]
    # až pozorovanie s výbermi dvojtipu (plný detail) ho znova otvorí
    assert src.accept(_detail_item(raw, now)) is None
    testkit.pump(src, store)
    exported = testkit.prices(store, INFO.bookmaker, False, now)
    assert "dc" in exported[fid], exported[fid]


def test_cdp_late_detail_removes_market_and_keeps_newer_list_prices():
    """Detail, ktorý príde po novšom prehľade (requeue), platí pre množinu trhov.

    Detail t=10, prehľad t=20, oneskorený detail t=15: staršie pravidlo zahodilo detail t=15 celý,
    takže trh, ktorý ním stávkovka prestala ponúkať, ostal exportovaný z t=10. Novšie ceny z prehľadu
    (t=20) sa pritom nesmú prepísať detailom t=15.
    """
    raw = _future_detail()
    keep = str(_list_body(raw)["EventChanceTypes"][0]["EventChanceTypeID"])
    gone = next(row for key, row in raw["EventChanceTypes"].items() if str(key) != keep)
    gone_id = str(gone["EventChanceTypeID"])
    later = copy.deepcopy(raw)                      # detail t=15 už ten trh neponúka
    later["EventChanceTypes"] = {k: v for k, v in later["EventChanceTypes"].items() if k != gone_id}
    later["Odds"] = [b for b in later["Odds"] if str(b["EventChanceTypeID"]) != gone_id]
    src = CaptureSource(clock=lambda: 1_000_000.0)
    assert src.accept(_detail_item(raw, 1_000_000.0)) is None
    assert gone_id in {m.id for m in src.collect()[0].fixtures[0].markets}
    assert src.accept(_list_item(_list_body(raw, price=4.44), 1_000_020.0)) is None
    assert src.accept(_detail_item(later, 1_000_015.0)) is None          # requeue: prišiel neskôr
    delta, = src.collect()
    fx, = delta.fixtures
    markets = {m.id: m for m in fx.markets}
    assert gone_id not in markets, "detail t=15 dokázal, že trh už nie je v ponuke"
    assert markets[keep].selections[0].price == 4.44, "novšie ceny z prehľadu ostávajú"
    assert fx.confirmed_at == 1_000_020.0, "zápas je potvrdený najnovším pozorovaním"


def test_cdp_late_detail_keeps_newer_list_start_and_status():
    """Oneskorený detail nesie starší štart a stav udalosti než prehľad, ktorý prišiel pred ním.

    Detail t=10 hovorí štart 1. 12. 18:00; prehľad t=15 už štart posunul na 1. 11. 18:00 (čas prešiel).
    Requeue staršieho detailu nesmie vrátiť štart do budúcnosti – most (`bridge._fixture_reason`) by zápas
    podal ako PREMATCH a arbitráž by naň stavila po začiatku. Hlavičku preto nesie novšie pozorovanie;
    trhy a ich `confirmed_at` ostávajú z detailu.
    """
    raw = _future_detail()                                   # detail: štart 2026-12-01T18:00
    fid = str(raw["Event"]["EventID"])
    detail_start = mapping.detail(copy.deepcopy(raw), 0.0, 600.0).start
    moved = _list_body(raw)
    for row in moved["EventChanceTypes"]:                     # prehľad: štart už prešiel
        row["EventDate"] = "2026-11-01T18:00:00.0000000"
    list_start = mapping.overview(copy.deepcopy(moved), 0.0, 600.0)[0].start
    assert list_start < detail_start
    now = list_start + 60.0
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_list_item(moved, now - 5.0)) is None
    assert src.accept(_detail_item(raw, now - 10.0)) is None   # requeue: prišiel po novšom prehľade
    fx = src._fixtures[fid][1]
    assert fx.start == list_start and fx.confirmed_at == now - 5.0
    assert src.plan(now, []) == {"wanted": [], "hot": []}, "začatý zápas sa na detail neplánuje"
    store = _export_from_source(src, now)
    events, rep = bridge.export(store, INFO.bookmaker, False, now)
    assert events == [] and rep.fixture_rejections["started"] == 1, "po štarte sa PREMATCH nesmie exportovať"

    # stav udalosti: novší prehľad ju uzavrel (ActualGamePartID=ended), starší detail ju nevráti na OPEN
    closed = _list_body(raw)
    for row in closed["EventChanceTypes"]:
        row["ActualGamePartID"] = "ended"
    src2 = CaptureSource(clock=lambda: now)
    assert src2.accept(_list_item(closed, now - 5.0)) is None
    assert src2.accept(_detail_item(raw, now - 10.0)) is None
    fx2 = src2._fixtures[fid][1]
    assert fx2.status == CLOSED and bridge.describe(fx2, now)[0] == "fixture_closed"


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
    raw["Event"]["EventDate"] = datetime.fromtimestamp(now + 7200, timezone.utc).isoformat()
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
    """Čítač z registra preberie detail z Gateway aj z explicitného exportu bez prehliadača."""
    from unittest.mock import patch
    from ... import config
    from ...ingestion import registry
    from ...ingestion.tests import Loopback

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

    with patch.object(config, "INGEST_REMOTE", {}), patch.object(config, "CDP_GATEWAY_URL", "https://gateway.invalid"):
        gateway = registry.build(INFO.key)
    remote = registry.build_remote(INFO.key, "https://export.invalid", "")
    assert (gateway.url, remote.url) == ("https://gateway.invalid", "https://export.invalid")
    for reader in (gateway, remote):
        assert isinstance(reader, wire.BaseChromeAdapter)
        reader._http, reader._clock = Loopback(store), lambda: now
        snapshot, = reader.collect()
        assert snapshot.health.usable and [f.id for f in snapshot.fixtures] == ["1"]


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} kontrakt a arbitráž: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
