"""Offline testy Stake (CDP cesta, stake.mjs StakeCollector) nad syntetickými odovzdávkami
(fixtures/README.md). Bez siete a bez hodín steny okrem E2E, kde si arbitráž vyžaduje reálny čas."""
from __future__ import annotations

import copy
import functools
import json
import re
import time
from dataclasses import replace
from pathlib import Path

from ...ingestion import bridge, testkit, wire
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import OPEN, REGULATION, SUSPENDED, Fixture, Health, Semantics
from ...ingestion.semantics import engine_market
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import SOURCE, CaptureSource, _FULL_LIMIT, _NEAR, _WANTED_LIMIT, _same_teams

FIX = Path(__file__).parent / "fixtures"
RECORD = "prematch.json"
SLUG = "47005898-alpha-beta"          # Alpha FC - Beta FC, futbal s plnými kurzmi
TENNIS = "47008001-iota-kappa"
VOLLEY = "47009001-lambda-mu"
LIGHT_AT = 1795500000.0
FULL_AT = 1795500030.0


@functools.lru_cache(maxsize=None)
def _raw() -> dict:
    return json.loads((FIX / RECORD).read_text(encoding="utf-8"))


def items() -> list[dict]:
    """Odovzdávky zberača; vždy nová kópia (ako sieť)."""
    return copy.deepcopy(_raw()["items"])


def _item(slug: str = SLUG, *, light: bool = False, at: float | None = None) -> dict:
    for item in items():
        data = item.get("data") or {}
        if data.get("light") is light and any(f["slug"] == slug for f in data.get("fx") or []):
            return item if at is None else {**item, "captured_at": at}
    raise AssertionError(f"záznam pre {slug} light={light} chýba")


def prematch_fixture(*, light: bool = False, at: float | None = None) -> Fixture:
    """Jeden zápas prejdený cez CaptureSource (rovnaká cesta ako brána)."""
    item = _item(at=at)
    src = CaptureSource(clock=lambda: float(item["captured_at"]))
    assert src.accept(item) is None
    slug = SLUG
    return {fx.id: fx for b in src.collect() for fx in b.fixtures}[slug]


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre každý syntetický záznam – bez siete a hodín.
    Číta to `python -m surebet.ingestion evidence stake` (tabuľky do COVERAGE.md)."""
    src = CaptureSource(clock=lambda: FULL_AT)
    for item in items():
        assert src.accept(item) is None
    return [(f"{RECORD} (zberač stake.mjs, syntetické)", [fx for b in src.collect() for fx in b.fixtures])]


# ------------------------------------------------------------------------------------------ mapovanie
def test_mapping_roles_and_semantics():
    """Tabuľka šablón z legacy `market_of`: role, obdobie, rozsah, jednotka, čiara."""
    fx = prematch_fixture()
    assert fx.id == SLUG and fx.home == "Alpha FC" and fx.away == "Beta FC"
    assert fx.sport == "soccer" and fx.sport_raw == "soccer" and fx.start == 1795542300.0
    assert fx.confirmed_at == FULL_AT and fx.max_age == mapping.MAX_AGE == 120.0
    assert fx.competition == "england/premier-league" and not fx.complete
    assert fx.url == "https://stake.com/sports/soccer/england/premier-league/47005898-alpha-beta"

    by_tpl = {m.type_id: m for m in fx.markets}
    winner = by_tpl["1"]
    assert winner.semantics == Semantics("winner", 3, "match", REGULATION)
    assert [s.role for s in winner.selections] == ["home", "draw", "away"]
    assert [(s.id, s.price) for s in winner.selections] == [("1", 2.1), ("2", 3.6), ("3", 3.4)]
    assert engine_market("soccer", winner.semantics) == ("h2h", None)

    half = by_tpl["60"]
    assert half.semantics.period == "half1" and half.id == f"{SLUG}:60:"
    totals = by_tpl["18"]
    assert (totals.semantics.family, totals.semantics.unit, totals.semantics.line) == ("totals", "goals", 2.5)
    assert engine_market("soccer", totals.semantics) == ("totals_2.5", None)
    team = by_tpl["19"]
    assert (team.semantics.side, team.semantics.line) == ("home", 1.5)
    assert [s.role for s in team.selections] == ["over", "under"]
    handicap = by_tpl["16"]
    assert handicap.semantics.family == "handicap" and handicap.semantics.line == -1.5
    assert [s.role for s in handicap.selections] == ["home", "away"]
    assert by_tpl["10"].semantics.family == "double_chance"
    assert by_tpl["11"].semantics.family == "draw_no_bet"
    assert by_tpl["29"].semantics.family == "btts"


def test_mapping_unjustified_markets_stay_untranslated():
    """Neočakávané výbery, cudzia šablóna a `setnr=2` (legacy ho vedome nemapuje) = bez významu s dôvodom."""
    fx = prematch_fixture()
    unclassified = {m.id: m for m in fx.markets if m.semantics is None}
    assert set(unclassified) == {f"{SLUG}:202:setnr=2", f"{SLUG}:9:total=10.5"}, sorted(unclassified)
    assert all(m.note for m in unclassified.values())
    assert all(all(s.role is None for s in m.selections) for m in unclassified.values())

    sem, roles, note = mapping.classify("soccer", 18, {"total": "2,5"}, [(12, 1.9), (13, 1.9)])
    assert sem is not None and sem.line == 2.5 and roles == {12: "over", 13: "under"} and note is None
    sem, roles, note = mapping.classify("soccer", 18, {}, [(12, 1.9), (13, 1.9)])
    assert sem is None and roles == {} and note == mapping.MISSING_LINE
    sem, roles, note = mapping.classify("soccer", 18, {"total": "2.5"}, [(12, 1.9), (13, 1.9), (4, 2.0)])
    assert sem is None and roles == {} and note == mapping.BAD_OUTCOMES
    sem, roles, note = mapping.classify("soccer", 999, {}, [(1, 1.5)])
    assert sem is None and note == mapping.UNKNOWN_TPL
    sem, roles, note = mapping.classify("tennis", 202, {"setnr": "2"}, [(4, 1.5), (5, 2.5)])
    assert sem is None and note == mapping.BAD_SPEC


def test_mapping_is_equivalent_to_the_legacy_oracle():
    """Legacy `market_of` ako orákulum: na každom zaznamenanom trhu musí nové mapovanie vydať ten istý
    kľúč scannera a tie isté roly (`references/semantics.md`: ekvivalenčný test s legacy zdrojom je
    povinný, keď legacy existuje). Nové mapovanie smie byť len PRÍSNE NEJŠIE, nikdy iné."""
    from ...providers.stake import market_of
    checked = 0
    for fx in recorded()[0][1]:
        for m in fx.markets:
            if not str(m.type_id).isdigit():
                continue
            outs = [(int(s.id), s.price) for s in m.selections if str(s.id).isdigit()]
            got = market_of(fx.sport, int(m.type_id), m.extra["specifiers"], outs)
            key = engine_market(fx.sport, m.semantics)[0] if m.semantics else None
            if key is None:
                assert got is None, f"{m.id}: legacy klasifikuje, nové mapovanie nie"
                continue
            assert got is not None, f"{m.id}: legacy neklasifikuje, nové mapovanie áno"
            assert got[0] == key, (m.id, got[0], key)
            assert got[1] == {s.role: s.price for s in m.selections}, m.id
            checked += 1
    assert checked == 21, checked


def test_mapping_refuses_undocumented_specifiers():
    """Neznámy špecifikátor = neznáma varianta trhu: trh ostane bez významu (fail-closed), ale zozbieraný."""
    x12 = [(1, 2.1), (2, 3.6), (3, 3.4)]
    assert mapping.classify("soccer", 1, {}, x12)[:2] == (Semantics("winner", 3, "match", REGULATION),
                                                          {1: "home", 2: "draw", 3: "away"})
    for spec in ({"total": "2.5"}, {"hcp": "-1.5"}, {"setnr": "1"}, {"variant": "early_payout"}):
        sem, roles, note = mapping.classify("soccer", 1, spec, x12)
        assert sem is None and roles == {} and note.startswith(mapping.UNKNOWN_SPEC), (spec, note)
    ou = [(12, 1.95), (13, 1.85)]
    assert mapping.classify("soccer", 18, {"total": "2.5"}, ou)[0].line == 2.5
    for spec in ({"total": "2.5", "setnr": "1"}, {"total": "2.5", "hcp": "-1.5"}, {"player": "9"}):
        sem, roles, note = mapping.classify("soccer", 18, spec, ou)
        assert sem is None and roles == {} and note.startswith(mapping.UNKNOWN_SPEC), (spec, note)
    # trh sa nezahodí: ostane v kontrakte s výbermi a dôvodom (Inšpektor ho vidí)
    m = mapping.market("soccer", [18, "total=2.5|player=9", [[12, 1.95], [13, 1.85]]], "prematch", SLUG)
    assert m.semantics is None and m.note.startswith(mapping.UNKNOWN_SPEC)
    assert [(s.id, s.role) for s in m.selections] == [("12", None), ("13", None)]


def test_rules_cover_exactly_the_collectors_template_table():
    """`mapping.RULES` a tabuľka `KEEP` zberača (`tools/bet365-cdp/stake.mjs`) musia sedieť na tú istú sadu:
    šablóna v `KEEP` bez pravidla = ticho neklasifikovaný trh, pravidlo mimo `KEEP` = mŕtvy riadok."""
    text = (Path(__file__).resolve().parents[3] / "tools" / "bet365-cdp" / "stake.mjs").read_text(encoding="utf-8")
    keep = re.search(r"export const KEEP = \{(.*?)\};", text, re.S)
    assert keep, "KEEP sa v zberači nenašlo"
    documented = set()
    for native, ids in re.findall(r"'?([a-z-]+)'?:\s*\[([0-9,\s]+)\]", keep.group(1)):
        documented |= {(mapping.SPORTS[native], int(tpl)) for tpl in ids.split(",") if tpl.strip()}
    assert set(mapping.RULES) == documented, sorted(set(mapping.RULES) ^ documented)
    assert len(documented) == 21


def test_overtime_regulation_and_scope_lookalikes_never_share_a_key():
    """Hokej: víťaz s predĺžením vs 1X2 riadneho času a totals s predĺžením vs riadny čas majú iný kľúč."""
    ice = prematch_fixture_other("47007001-eta-theta")
    by_tpl = {m.type_id: m for m in ice.markets}
    assert engine_market("icehockey", by_tpl["406"].semantics)[0] == "h2h"
    assert engine_market("icehockey", by_tpl["1"].semantics)[0] == "h2h_regtime"
    ot = by_tpl["412"].semantics
    assert engine_market("icehockey", ot)[0] == "totals_5.5"
    assert engine_market("icehockey", replace(ot, scope=REGULATION))[0] == "rt_totals_5.5"
    assert engine_market("icehockey", replace(by_tpl["410"].semantics, scope=REGULATION))[0] == "rt_ah_-1.5"
    soccer = {m.type_id: m for m in prematch_fixture().markets}
    assert engine_market("soccer", soccer["18"].semantics)[0] == "totals_2.5"
    assert engine_market("soccer", soccer["68"].semantics)[0] == "1h_totals_1.5"      # iné obdobie
    assert engine_market("soccer", soccer["19"].semantics)[0] == "home_totals_1.5"     # tím vs zápas
    assert engine_market("soccer", soccer["20"].semantics)[0] == "away_totals_1.5"
    assert engine_market("soccer", soccer["29"].semantics)[0] == "btts"


def test_other_sports_map_to_scanner_sports():
    """Hokej (víťaz vrátane predĺženia), tenis a volejbal majú iné tabuľky než futbal."""
    ice = prematch_fixture_other("47007001-eta-theta")
    assert ice.sport == "icehockey" and ice.start == 1795545900.0
    by_tpl = {m.type_id: m for m in ice.markets}
    assert by_tpl["406"].semantics.scope == "overtime" and by_tpl["406"].semantics.way == 2
    assert by_tpl["1"].semantics.way == 3 and by_tpl["1"].semantics.scope == REGULATION
    assert engine_market("icehockey", by_tpl["412"].semantics) == ("totals_5.5", None)

    tennis = prematch_fixture_other("47008001-iota-kappa")
    tby = {m.id: m for m in tennis.markets}
    assert tennis.sport == "tennis"
    assert tby[f"{TENNIS}:186:"].semantics == Semantics("winner", 2, "match", "na")
    assert tby[f"{TENNIS}:202:setnr=1"].semantics.period == "set1"
    assert f"{TENNIS}:202:setnr=2" in {m.id for m in tennis.markets if m.semantics is None}
    assert engine_market("tennis", tby[f"{TENNIS}:186:"].semantics) == ("h2h", None)

    volley = prematch_fixture_other("47009001-lambda-mu")
    vby = {m.id: m for m in volley.markets}
    assert engine_market("volleyball", vby[f"{VOLLEY}:314:total=3.5"].semantics) == ("sets_totals_3.5", None)
    assert engine_market("volleyball", vby[f"{VOLLEY}:238:total=180.5"].semantics) == ("pts_totals_180.5", None)


def prematch_fixture_other(slug: str) -> Fixture:
    item = _item(slug)
    src = CaptureSource(clock=lambda: float(item["captured_at"]))
    assert src.accept(item) is None
    return {fx.id: fx for b in src.collect() for fx in b.fixtures}[slug]


def test_recorded_is_valid_and_keeps_everything():
    """Kontrakt platí a nič sa nestratilo: počty zápasov/trhov/výberov = počty v surových odovzdávkach."""
    rows = recorded()
    problems = testkit.recorded_problems(rows)
    assert not problems, problems[:10]
    fixtures = rows[0][1]
    want = {}
    for item in items():
        if item["data"]["light"]:
            continue
        for f in item["data"]["fx"]:
            want[f["slug"]] = len(f["m"])
    got = {fx.id: len(fx.markets) for fx in fixtures if fx.markets}
    assert got == want, got
    assert len(fixtures) == 6
    priced = next(fx for fx in fixtures if fx.id == SLUG)
    assert all(m.status == OPEN for m in priced.markets)
    assert sum(len(m.selections) for m in priced.markets) == 27


# ------------------------------------------------------------------------------------------ cdp_source
def test_cdp_source_light_then_full():
    """Ľahký zoznam = katalóg bez cien, plné kurzy ho zaplatia; katalóg sám nevyrobí ceny."""
    light = CaptureSource(clock=lambda: LIGHT_AT)
    for item in items():
        if item["data"]["light"]:
            assert light.accept(item) is None
    batch, = light.collect()
    assert batch.health.usable is False and batch.health.state == "syncing"
    assert {fx.id for fx in batch.fixtures} == {"47005898-alpha-beta", "47005899-gamma-delta",
                                                "47006001-epsilon-zeta", "47007001-eta-theta",
                                                "47008001-iota-kappa", "47009001-lambda-mu"}
    assert all(not fx.markets and fx.complete is False for fx in batch.fixtures)
    assert next(fx for fx in batch.fixtures if fx.id == SLUG).confirmed_at == LIGHT_AT

    src = CaptureSource(clock=lambda: FULL_AT)
    for item in items():
        assert src.accept(item) is None
    batch, = src.collect()
    assert batch.health.usable and batch.health.state == "ok"
    by_id = {fx.id: fx for fx in batch.fixtures}
    assert len(by_id) == 6
    assert len(by_id[SLUG].markets) == len([r for r in _item()["data"]["fx"][0]["m"]])
    assert by_id[SLUG].max_age == mapping.MAX_AGE
    status = src.status()
    assert status["accepted"] == len(items()) and status["fixtures"] == 6 and status["full"] == 4
    assert status["light"] == 6 and status["sports"]["soccer"] == 3 and status["source"] == SOURCE


def test_newest_capture_wins():
    """Staršie capture (requeue) neprepíše novšie kurzy – ani plné, ani ľahké."""
    src = CaptureSource(clock=lambda: FULL_AT)
    full = _item()
    assert src.accept(full) is None
    stale = copy.deepcopy(full)
    stale["captured_at"] = FULL_AT - 60
    stale["data"]["fx"][0]["m"][0][2][0][1] = 9.99
    assert src.accept(stale) is None
    fi = next(b for b in src.collect() for fx in b.fixtures if fx.id == SLUG for b in [b])
    fx = next(f for f in fi.fixtures if f.id == SLUG)
    assert next(m for m in fx.markets if m.type_id == "1").selections[0].price == 2.1

    src2 = CaptureSource(clock=lambda: LIGHT_AT)
    assert src2.accept(_item(light=True)) is None
    stale_light = {**_item(light=True), "captured_at": LIGHT_AT - 1}
    stale_light["data"] = {"sport": "soccer", "path": "england/premier-league", "light": True,
                           "fx": [{"slug": "47009999-omega", "start": 1795542300000, "h": "X", "a": "Y",
                                   "m": []}]}
    assert src2.accept(stale_light) is None
    ids = {fx.id for b in src2.collect() for fx in b.fixtures}
    assert ids == {f["slug"] for f in _item(light=True)["data"]["fx"]}


def test_full_snapshot_replaces_tournament_state():
    """Plná snímka turnaja nahradí jeho ocenený stav: zápas v novej snímke nie je -> zmizne (`removed`);
    prázdna snímka je úplný výmaz a cudzí turnaj ostáva."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None and src.accept(_item(TENNIS)) is None
    snapshot, = src.collect()
    assert {fx.id for fx in snapshot.fixtures} == {SLUG, TENNIS}
    empty = _item()
    empty["data"] = {**empty["data"], "fx": [], "rows": 0}
    empty["captured_at"] = FULL_AT + 20.0
    assert src.accept(empty) is None
    delta, = src.collect()
    assert delta.kind == "delta" and delta.removed == (SLUG,) and not delta.fixtures
    assert TENNIS in src._full and SLUG not in src._full


def test_full_snapshot_at_cap_does_not_remove():
    """Odpoveď na strope `fixtureList(limit: 50)` môže byť odrezaná – nie je dôkaz úplnosti, nič nemaže."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    src.collect()
    capped = _item()
    capped["data"] = {**capped["data"], "rows": _FULL_LIMIT, "fx": [
        {"slug": f"4700{i:04d}-home-away", "start": 1795542300000 + i, "h": "H", "a": "A", "m": []}
        for i in range(_FULL_LIMIT)]}
    capped["captured_at"] = FULL_AT + 20.0
    assert src.accept(capped) is None
    assert SLUG in src._full and not src.collect()[0].removed


def test_partial_full_snapshot_does_not_remove():
    """Plná snímka, v ktorej server riadok zahodil (neplatný slug), nie je dôkaz úplnosti – nič nemaže."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    src.collect()
    partial = _item()
    partial["data"] = {**partial["data"], "rows": 2, "fx": [
        {"slug": "47009999-omega", "start": 1795542300000, "h": "X", "a": "Y", "m": []},
        {"slug": "BAD SLUG", "start": 1795542300000, "h": "X", "a": "Y", "m": []}]}
    partial["captured_at"] = FULL_AT + 20.0
    assert src.accept(partial) is None
    assert SLUG in src._full and not src.collect()[0].removed


def test_truncated_page_does_not_remove():
    """Zberač pošle menej riadkov, než vrátil `fixtureList` (limit 50 odrezal stránku): nie je dôkaz
    úplnosti, zápasy za hranicou stránky sa nemažú. Rovnako bez `rows` (starý zberač)."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    src.collect()
    for total in (_FULL_LIMIT, None):
        cut = _item()
        data = {**cut["data"], "fx": [{"slug": "47009999-omega", "start": 1795542300000,
                                       "h": "X", "a": "Y", "m": []}]}
        if total is None:
            del data["rows"]                     # starý zberač `rows` neposiela
        else:
            data["rows"] = total
        cut["data"] = data
        cut["captured_at"] = FULL_AT + 20.0
        assert src.accept(cut) is None
        assert SLUG in src._full and not src.collect()[0].removed
        src._full_at[("soccer", "england/premier-league")] = 0.0     # ďalšia iterácia musí prejsť cez ingest


PASS = 1795500040000.0        # id prechodu zberača (ms); stránky jedného prechodu majú rovnaký


def _row(slug: str, *, start: int = 1795542300000, home: str = "Home", away: str = "Away") -> dict:
    """Riadok `fixtureList` bez cien (na test snímky turnaja stačí identita zápasu)."""
    return {"slug": slug, "start": start, "h": home, "a": away, "m": []}


def _page(page: int, rows: list[dict], more: bool, *, light: bool = False, token: float = PASS,
          at: float = FULL_AT + 10.0) -> dict:
    """Odovzdávka jednej stránky stránkovaného prechodu (`page`/`more`/`pass` ako ich posiela zberač)."""
    item = _item(light=light)
    item["data"] = {**item["data"], "rows": len(rows), "fx": copy.deepcopy(rows),
                    "page": page, "more": more, "pass": token}
    item["captured_at"] = at
    return item


def test_paginated_pass_merges_into_one_snapshot():
    """Stránky jedného prechodu sa spoja do jednej snímky turnaja; ďalší úplný prechod nahrádza stav
    (zápas, ktorý v ňom nie je, zmizne)."""
    src = CaptureSource(clock=lambda: FULL_AT)
    first = [_row("4700p001-alpha-beta"), _row("4700p002-gamma-delta"), _row("4700p003-omega")]
    assert src.accept(_page(0, first[:2], True)) is None
    assert src.accept(_page(1, first[2:], False)) is None
    assert set(src._full) == {r["slug"] for r in first} and not src._pages
    assert src.status()["fixtures"] == 3
    second = [_row("4700p003-omega")]
    assert src.accept(_page(0, second, False, token=PASS + 20000, at=FULL_AT + 40.0)) is None
    assert set(src._full) == {"4700p003-omega"}


def test_partial_paginated_pass_never_removes():
    """Neúplný prechod (chýbajúca stránka, posledná stránka plná = strop strán) sa nespojí: nič sa nemaže
    a prechod ostane otvorený v `partial_passes`."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    src.collect()
    full_page = [_row(f"4700c{i:03d}-home-away") for i in range(_FULL_LIMIT)]
    assert src.accept(_page(0, full_page, True, token=PASS + 1000, at=FULL_AT + 20.0)) is None
    assert src.accept(_page(0, full_page[:2], True, token=PASS + 2000, at=FULL_AT + 21.0)) is None
    assert src.accept(_page(1, [], False, token=PASS + 3000, at=FULL_AT + 22.0)) is None   # chýba strana 0
    assert src.accept(_page(0, full_page, False, token=PASS + 4000, at=FULL_AT + 23.0)) is None  # plná "posledná"
    assert SLUG in src._full and not src.collect()[0].removed
    assert src.status()["partial_passes"] == 4
    # ceny stránok neúplného prechodu platia (ako jedna požiadavka predtým), len sa nič nemaže
    assert {r["slug"] for r in full_page} <= set(src._full)


def test_paginated_light_pass_merges_catalogue():
    """Stránkovaný ľahký prechod spojí katalóg turnaja (bez cien) a nikdy neodstráni ocenený zápas."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    assert src.accept(_page(0, [_row("4700l001-alpha-beta"), _row("4700l002-gamma")], True, light=True)) is None
    assert src.accept(_page(1, [_row("4700l003-delta")], False, light=True)) is None
    assert {s for s in src._light if s.startswith("4700l")} == {"4700l001-alpha-beta", "4700l002-gamma", "4700l003-delta"}
    assert all(not fx.markets for _at, fx in src._light.values() if fx.home != "Alpha FC")
    batch, = src.collect()
    assert not batch.removed and SLUG in src._full


def test_paginated_metadata_must_be_sane():
    """`page`/`more`/`pass` mimo tvaru = `parse_error` (nič sa neberie); chýbajúce `rows` v ktorejkoľvek
    stránke = prechod sa nespojí."""
    src = CaptureSource(clock=lambda: FULL_AT)
    good = _page(0, [_row("4700m001-alpha-beta")], False)
    for bad in ({**good["data"], "page": -1}, {**good["data"], "page": 99}, {**good["data"], "page": True},
                {**good["data"], "more": "no"}, {**good["data"], "pass": 0}, {**good["data"], "pass": "x"}):
        assert src.accept({**good, "data": bad}) == "parse_error"
    assert src.status()["partial_passes"] == 0
    assert src.accept(_page(0, [_row("4700m002-alpha-beta")], True)) is None
    last = _page(1, [_row("4700m003-alpha-beta")], False)
    del last["data"]["rows"]
    assert src.accept(last) is None                    # bez `rows` nie je dôkaz úplnosti prechodu
    assert set(src._full) == {"4700m002-alpha-beta", "4700m003-alpha-beta"}     # ceny áno, spojenie nie
    assert src.status()["partial_passes"] == 1
    assert src.accept(_page(0, [_row("4700m004-alpha-beta")], False, token=PASS + 9)) is None
    assert set(src._full) == {"4700m004-alpha-beta"}


def test_non_numeric_ext_ids_keep_the_page():
    """Živý test 25. 11.: nečíselné extId (staršia verzia zberača z nich spravila null) zhodilo celú stránku
    `parse_error`. Teraz trh ostane bez významu a ostatné trhy aj zápas sa prijmú."""
    src = CaptureSource(clock=lambda: FULL_AT)
    row = {**_row("4700x001-alpha-beta"), "m": [[1, "", [[1, 2.0], [2, 3.4], [3, 3.9]]],
                                                 ["ab|c", "", [["x", 1.9], [None, 1.9]]], [None, "", [[1, 2.0]]]]}
    assert src.accept(_page(0, [row], False)) is None
    fx = src._full["4700x001-alpha-beta"][1]
    assert len(fx.markets) == 3 and fx.markets[0].semantics is not None
    assert all(m.semantics is None and "|" not in m.id for m in fx.markets[1:])
    assert src.status()["rejected"] == {}


def test_paginated_pass_end_to_end_arbitrage():
    """Dvojstránkový prechod prejde cez store a most: kurzy z oboch stránok sú v arbitráži."""
    now = time.time()
    base = prematch_fixture()
    row = next(f for f in _item()["data"]["fx"] if f["slug"] == SLUG)
    row = {**row, "start": int((now + 3600) * 1000)}
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_page(0, [row], True, at=now)) is None
    assert src.accept(_page(1, [_row("4700e001-omega", start=int((now + 7200) * 1000))], False, at=now)) is None
    fixtures = {fx.id: fx for b in src.collect() for fx in b.fixtures}
    assert set(fixtures) == {SLUG, "4700e001-omega"} and fixtures[SLUG].markets
    store = OddsStore(clock=lambda: now)
    store.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now).build(
        [Item.of(fixtures[SLUG])], Health(True, "ok", (), 30)))
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    rival = testkit.rival(events[0], "Rival", {"h2h": {"home": 2.6, "draw": 3.9, "away": 3.6}}, updated=now)
    assert testkit.surebets(events, [rival])
    assert not base.markets or fixtures[SLUG].markets          # kurzové trhy prešli mapovaním


def test_light_list_never_removes_fixtures():
    """Ľahký katalóg nie je dôkaz stiahnutia: ani prázdny zoznam nechá ocenené zápasy v stave."""
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    assert {fx.id for fx in src.collect()[0].fixtures} == {SLUG}
    light = _item(light=True)
    light["data"] = {**light["data"], "fx": []}
    light["captured_at"] = FULL_AT + 10.0
    assert src.accept(light) is None
    batch, = src.collect()
    assert not batch.removed and SLUG in src._full and SLUG in src._fixtures(FULL_AT + 10.0)


def test_cdp_source_rejects_bad_items():
    """Cudzí host, zlý tvar cesty, neznámy šport, zlý čas a markery; nič nespadne."""
    src = CaptureSource(clock=lambda: FULL_AT)
    good = _item()
    assert src.accept({**good, "host": "stake.example.com"}) == "unknown_url"
    assert src.accept({**good, "host": "bet365.com"}) == "unknown_url"
    assert src.accept({**good, "url": "https://stake.com/api/other"}) == "unknown_url"
    assert src.accept({**good, "data": {**good["data"], "sport": "basketball"}}) == "unknown_sport"
    assert src.accept({**good, "data": {**good["data"], "path": "England/Premier"}}) == "unknown_url"
    assert src.accept({**good, "data": {**good["data"], "fx": {}}}) == "parse_error"
    assert src.accept({**good, "data": {**good["data"], "light": "no"}}) == "parse_error"
    assert src.accept({**good, "captured_at": 0}) == "bad_capture_time"
    assert src.accept({**good, "captured_at": "1795500030"}) == "bad_capture_time"
    assert src.accept({**good, "data": None}) == "not_json"
    assert src.accept({**good, "url": "https://stake.com/__surebet_state"}) is None
    assert src.accept({**good, "url": "https://stake.com/__surebet_blocked"}) is None
    assert src.status()["fixtures"] == 0
    assert src.status()["rejected"] == {"unknown_url": 4, "unknown_sport": 1, "parse_error": 2,
                                        "bad_capture_time": 2, "not_json": 1}
    assert src.status()["accepted"] == 2


def test_plan_ranks_tournaments_by_peer_overlap():
    """Plán = turnaje s dvojicou tímov iného zdroja a začiatkom do ±3 h, najskôr začínajúce."""
    src = CaptureSource(clock=lambda: LIGHT_AT)
    for item in items():
        if item["data"]["light"]:
            src.accept(item)
    assert src.plan(LIGHT_AT, []) == {}
    peer = Fixture(id="peer:1", name="Alpha FC - Beta FC", sport_raw="Futbal", sport="soccer",
                   confirmed_at=LIGHT_AT, max_age=60, home="Alpha  FC", away="BETA fc",
                   start=1795542300.0 + 3600)
    plan = src.plan(LIGHT_AT, [peer])
    assert plan == {"wanted": ["soccer|england/premier-league"]}
    far = replace(peer, start=1795542300.0 + 4 * 3600)
    assert src.plan(LIGHT_AT, [far]) == {}
    other = replace(peer, home="Someone", away="Else")
    assert src.plan(LIGHT_AT, [other]) == {}
    swapped = replace(peer, home="Beta FC", away="Alpha FC")
    assert src.plan(LIGHT_AT, [swapped]) == {}


def test_plan_sees_fixtures_from_full_pass_not_only_light_catalogue():
    """Plán musí vidieť aj zápasy, ktoré prišli plným prechodom: ľahký katalóg sa pri plnom prechode
    neobnovuje (ten istý `fixtureList`), takže nový zápas turnaja je len v `_full`. Keby plán čítal iba
    `_light`, turnaj by vypadol z priority, hoci zberač nový zápas pozná (a starý v ponuke už nie je)."""
    src = CaptureSource(clock=lambda: FULL_AT)
    for item in items():
        if item["data"]["light"]:
            src.accept(item)                                  # katalóg: alpha-beta + gamma-delta
    full = _item("47005898-alpha-beta", light=False)          # plný prechod turnaja
    fresh = {"slug": "47009999-new-home-new-away", "start": 1795542300000 + 7200_000, "h": "New Home", "a": "New Away",
             "m": [[1, "", [[1, 2.5], [2, 3.2], [3, 2.8]]]]}   # nový zápas turnaja, v katalógu nikdy nebol
    src.accept({**full, "data": {**full["data"], "fx": [fresh], "rows": 1}, "captured_at": FULL_AT})
    assert {"47005898-alpha-beta", "47005899-gamma-delta"} <= set(src._light)    # katalóg ostal starý
    assert set(src._full) == {"47009999-new-home-new-away"}                     # plný stav je nový zápas
    peer = Fixture(id="peer:new", name="New Home - New Away", sport_raw="Futbal", sport="soccer",
                   confirmed_at=FULL_AT, max_age=60, home="new home", away="NEW away",
                   start=1795549500.0)
    assert src.plan(FULL_AT, [peer]) == {"wanted": ["soccer|england/premier-league"]}


def test_plan_uses_newest_start_when_light_list_moves_it():
    """Novší ľahký zoznam posunul začiatok zápasu (+6 h -> +1 h) a iný zdroj to potvrdzuje. Plný prechod
    je ešte čerstvý, takže jeho ceny platia – ale jeho začiatok je starý. Plán musí použiť najnovší
    začiatok, inak turnaj z priority vypadne a jeho kurzy sa obnovujú len rotáciou."""
    path = "england/premier-league"
    old, moved = 1795542300000 + 6 * 3600_000, 1795542300000 + 3600_000
    now = LIGHT_AT + 100.0
    src = CaptureSource(clock=lambda: now)

    def send(at: float, light: bool, start: int) -> None:
        item = {"url": "https://stake.com/_api/v1/graphql", "host": "stake.com", "captured_at": at,
                "data": {"sport": "soccer", "path": path, "light": light, "rows": 1,
                         "fx": [{"slug": SLUG, "start": start, "h": "Alpha FC", "a": "Beta FC",
                                 "m": [] if light else [[1, "", [[1, 2.1], [2, 3.6], [3, 3.4]]]]}]}}
        assert src.accept(item) is None

    send(LIGHT_AT, True, old)                  # katalóg: +6 h
    send(LIGHT_AT + 30.0, False, old)          # plné kurzy (čerstvé, ceny platia), stále +6 h
    send(LIGHT_AT + 60.0, True, moved)         # novší katalóg: +1 h
    fx = src._fixtures(now)[SLUG]
    assert fx.markets and fx.start == moved / 1000.0, "ceny z plného prechodu, začiatok z najnovšieho zoznamu"
    assert fx.confirmed_at == LIGHT_AT + 30.0, "čerstvosť cien sa nemení"
    peer = Fixture(id="peer:moved", name="Alpha FC - Beta FC", sport_raw="Futbal", sport="soccer",
                   confirmed_at=now, max_age=60, home="alpha fc", away="beta fc", start=moved / 1000.0)
    assert src.plan(now, [peer]) == {"wanted": ["soccer|england/premier-league"]}
    assert src.plan(now, [replace(peer, start=old / 1000.0)]) == {}, "starý začiatok je už mimo ±3 h"


def test_resync_returns_snapshot():
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(_item()) is None
    assert src.collect()[0].kind == "snapshot"
    assert src.collect()[0].kind == "delta"
    src.resync(SOURCE)
    assert src.collect()[0].kind == "snapshot"


def test_remote_adapter_roundtrip_via_wire():
    """Dávky prejdú `wire.respond` a /odds/v1 ich vráti tak, ako ich prečíta RemoteAdapter."""
    now = max(item["captured_at"] for item in items())   # reálne hodiny by historické zápasy odrezali
    src = CaptureSource(clock=lambda: now)
    for item in items():
        assert src.accept(item) is None
    store = OddsStore(clock=lambda: now)
    for batch in src.collect():
        store.apply(batch)
    status, payload = wire.respond(store, "/odds/v1/sources", {})
    assert status == 200 and payload == [{"bookmaker": INFO.bookmaker, "source": SOURCE}]
    code, body = wire.respond(store, "/odds/v1/changes",
                              {"bookmaker": INFO.bookmaker, "source": SOURCE, "epoch": "", "after": ""})
    assert code == 200 and {f["id"] for f in body["fixtures"]} == {fx.id for fx in recorded()[0][1]}


# ------------------------------------------------------------------------------------------ E2E arbitráž
def test_valid_arbitrage_and_false_lookalikes():
    """E2E cez store a most: 1X2 s rivalom prejde; bez významu, pozastavené a expirované nie."""
    now = time.time()
    base = replace(prematch_fixture(), confirmed_at=now, start=now + 3600)
    store = OddsStore(clock=lambda: now)
    store.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                .build([Item.of(base)], Health(True, "ok", (), 30)))
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    event, = events
    prices = testkit.prices(store, INFO.bookmaker, False, now)[SLUG]
    assert prices["h2h"] == {"home": 2.1, "draw": 3.6, "away": 3.4}
    assert prices["totals_2.5"] == {"over": 1.95, "under": 1.85}
    assert any(k.startswith("totals_pts_") is False for k in prices)

    rival = testkit.rival(event, "Rival", {"h2h": {"home": 2.6, "draw": 3.9, "away": 3.6}}, updated=now)
    assert testkit.surebets(events, [rival])

    # trh bez významu (setnr=2, šablóna 9) sa do arbitráže nedostane
    assert "totals_10.5" not in prices

    look = next(m for m in base.markets if m.id == f"{SLUG}:202:setnr=2")
    assert look.semantics is None and look.note
    for bad in (replace(base, status=SUSPENDED), replace(base, confirmed_at=now - 400,
                                                         max_age=mapping.MAX_AGE)):
        s2 = OddsStore(clock=lambda: now)
        s2.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                 .build([Item.of(bad)], Health(True, "ok", (), 30)))
        ev2, _ = bridge.export(s2, INFO.bookmaker, False, now)
        assert not testkit.surebets(ev2, [testkit.rival(ev2[0], "Rival",
                                                        {"h2h": {"home": 2.6, "draw": 3.9, "away": 3.6}},
                                                        updated=now)] if ev2 else [])


def test_plan_index_is_equivalent_to_full_scan():
    """Index peerov (šport + zoradené začiatky) musí dať presne ten istý plán ako pôvodný prechod
    všetkých peerov: rovnaké turnaje, rovnaké poradie aj rovnaké počty zhôd (hranica ±3 h vrátane)."""
    def legacy(source, peers):
        peer_fx = [p for p in peers if p.home and p.away and p.start is not None and p.sport]
        if not peer_fx:
            return {}
        scored = {}
        for _at, fx in source._light.values():
            if fx.start is None or not fx.sport:
                continue
            key = f"{fx.sport_raw}|{fx.competition_id}"
            hits = sum(1 for p in peer_fx if p.sport == fx.sport and p.start is not None
                       and abs(p.start - fx.start) <= _NEAR and _same_teams(fx, p))
            if not hits:
                continue
            first, total = scored.get(key, (fx.start, 0))
            scored[key] = (min(first, fx.start), total + hits)
        ranked = sorted(scored.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
        return {"wanted": [key for key, _ in ranked[:_WANTED_LIMIT]]} if ranked else {}

    base = 1795542300.0
    src = CaptureSource(clock=lambda: LIGHT_AT)
    light = []
    for i in range(30):
        sport, raw = ("soccer", "Futbal") if i % 2 else ("icehockey", "Hokej")
        # každý tretí zápas nemá šport (zberač ho neposiela), aby prefilter sedel aj bez indexu
        light.append(Fixture(id=f"own:{i}", name=f"Home {i} - Away {i}", sport_raw=raw,
                             sport=None if i % 3 == 0 else sport, confirmed_at=LIGHT_AT, max_age=60,
                             home=f"Home {i}", away=f"Away {i}", competition_id=f"c/{i % 4}",
                             start=base + 900 * i))
    src._light = {fx.id: (LIGHT_AT, fx) for fx in light}
    peers = []
    for i in range(30):
        sport = ("soccer" if i % 2 else "icehockey")
        for delta in (-_NEAR, -_NEAR - 1, 0, _NEAR, _NEAR + 1):
            peers.append(Fixture(id=f"peer:{i}:{delta}", name="x", sport_raw="x", sport=sport,
                                 confirmed_at=LIGHT_AT, max_age=60, home=f"HOME {i}", away=f"away {i}",
                                 start=base + 900 * i + delta))
    peers.append(Fixture(id="peer:nosport", name="x", sport_raw="x", sport=None, confirmed_at=LIGHT_AT,
                         max_age=60, home="Home 1", away="Away 1", start=base + 900))
    peers.append(Fixture(id="peer:nostart", name="x", sport_raw="x", sport="soccer", confirmed_at=LIGHT_AT,
                         max_age=60, home="Home 1", away="Away 1"))
    peers.append(Fixture(id="peer:notokens", name="x", sport_raw="x", sport="soccer", confirmed_at=LIGHT_AT,
                         max_age=60, home="", away="", start=base))
    expected = legacy(src, peers)
    assert expected["wanted"] and src.plan(LIGHT_AT, peers) == expected, (src.plan(LIGHT_AT, peers), expected)
    assert src.plan(LIGHT_AT, []) == {} == legacy(src, [])
    assert src.plan(LIGHT_AT, peers[100:]) == legacy(src, peers[100:]), "podmnožina peerov sedí tiež"


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
