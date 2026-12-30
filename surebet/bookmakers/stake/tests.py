"""Offline testy Stake (CDP cesta, stake.mjs StakeCollector) nad syntetickými odovzdávkami natívneho
wire tvaru (fixtures/README.md – provenencia). Bez siete a bez hodín steny okrem E2E, kde si arbitráž
vyžaduje reálny čas."""
from __future__ import annotations

import copy
import functools
import json
import time
from dataclasses import replace
from pathlib import Path

from ...identity import esport_game
from ...ingestion import bridge, semantics, testkit, wire
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import OPEN, SUSPENDED, Fixture, Health, batch_problems, market_confirmed_at
from ...ingestion.semantics import engine_market
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import SOURCE, CaptureSource

FIX = Path(__file__).parent / "fixtures"
RECORD = "prematch.json"
AB = "47005898"                     # Alpha FC - Beta FC, futbal s plnými kurzmi (aj detail upload)
GD = "47005899"                     # Gamma United - Delta Town (pozastavený polčasový trh)
EZ = "47005900"                     # Epsilon SC - Zeta City (1x2 dvakrát, druhá s exactorder)
NHL = "47006001"                    # Rho Rangers - Sigma Sharks, hokej
TEN = "47008001"                    # Iota Novak - Kappa Rafa, tenis
VOL = "47009001"                    # Lambda Modena - Mu Milano, volejbal
LIGHT_AT = 1795500000.0
FULL_AT = 1795500030.0
DETAIL_AT = 1795500045.0


@functools.lru_cache(maxsize=None)
def _raw() -> dict:
    return json.loads((FIX / RECORD).read_text(encoding="utf-8"))


def items() -> list[dict]:
    """Odovzdávky zberača; vždy nová kópia (ako sieť)."""
    return copy.deepcopy(_raw()["items"])


def _item(*, light: bool | None = False, detail: bool | None = None, fid: str | None = None) -> dict:
    for item in items():
        data = item.get("data") or {}
        if light is not None and data.get("light") is not light:
            continue
        if detail is not None and bool(data.get("detail")) is not detail:
            continue
        rows = data.get("fx") or []
        if fid is None or any(str(f.get("id")) == fid for f in rows if isinstance(f, dict)):
            return item
    raise AssertionError(f"záznam light={light} detail={detail} fid={fid} chýba")


def _feed(src: CaptureSource, *its: dict) -> None:
    for item in its:
        assert src.accept(item) is None, f"odovzdávka odmietnutá: {src.accept(item)}"


def _fixtures(src: CaptureSource) -> dict[str, Fixture]:
    return {fx.id: fx for b in src.collect() for fx in b.fixtures}


def prematch_fixture(fid: str = AB, *, skip_detail: bool = False) -> Fixture:
    """Jeden zápas prejdený cez CaptureSource (rovnaká cesta ako brána), stav po všetkých vrstvách."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    its = [i for i in items() if not (skip_detail and (i.get("data") or {}).get("detail"))]
    _feed(src, *its)
    return _fixtures(src)[fid]


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre syntetický záznam – bez siete a hodín.
    Číta to `python -m surebet.ingestion evidence stake` (tabuľky do COVERAGE.md)."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    return [(f"{RECORD} (zberač stake.mjs native=true, syntetické)",
             [fx for b in src.collect() for fx in b.fixtures])]


def _mk_rows(fx_raw: dict) -> list:
    """Natívny zápas -> spriadané [(group, template, market)] riadky v poradí skupín."""
    out = []
    for g in fx_raw.get("group") or []:
        for t in g.get("templates") or []:
            for m in t.get("markets") or []:
                out.append((g["name"], t, m))
    return out


def _full_rows(fid: str) -> dict:
    item = _item(light=False, detail=False, fid=fid)
    fx, = [f for f in item["data"]["fx"] if str(f.get("id")) == fid]
    return fx


def test_relative_socket_cannot_authorize_cooperative_stamps():
    from unittest.mock import patch
    from ...ingestion.contract import selection_stamp

    item = _item(detail=True, fid=AB)
    raw = next(f for f in item["data"]["fx"] if str(f["id"]) == AB)
    for _, _, market in _mk_rows(raw):
        for outcome in market.get("outcomes") or ():
            outcome["coop_observed_at"] = item["started_at"]
    with patch.dict("os.environ", {"SUREBET_COOP_SOCKET": "relative/socket"}, clear=True):
        src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, item)
    offered = [s for m in _fixtures(src)[AB].markets for s in m.selections if s.offered]
    assert offered and all(selection_stamp(s) is None for s in offered)


# ------------------------------------------------------------------------------------------ mapovanie
def test_mapping_roles_and_semantics():
    """Tabuľka šablón z legacy `market_of`: role, obdobie, rozsah, jednotka, čiara – z natívnych riadkov."""
    fx = prematch_fixture(skip_detail=True)
    by_id = {m.id.split(":", 1)[1]: m for m in fx.markets}
    m1x2 = by_id["mkt88000001"]
    assert m1x2.semantics.family == "winner" and m1x2.semantics.way == 3
    assert m1x2.semantics.period == "match" and m1x2.semantics.scope == "regulation"
    assert [(s.role) for s in m1x2.selections] == ["home", "draw", "away"]
    assert [s.price for s in m1x2.selections] == [2.1, 3.4, 3.2]
    hcp = by_id["mkt88000016:hcp=-0.5"]
    assert hcp.semantics.family == "handicap" and hcp.semantics.line == -0.5 and hcp.semantics.unit == "goals"
    assert [s.role for s in hcp.selections] == ["home", "away"]
    tot = by_id["mkt88000018:total=2.5"]
    assert tot.semantics.family == "totals" and tot.semantics.line == 2.5
    assert [s.role for s in tot.selections] == ["over", "under"]
    assert by_id["mkt88000019:total=1.5"].semantics.side == "home"
    assert by_id["mkt88000020:total=1.5"].semantics.side == "away"
    half = by_id["mkt88000060"]
    assert half.semantics.period == "half1" and engine_market("soccer", half.semantics)[0] == "1h_h2h"
    assert engine_market("soccer", by_id["mkt88000068:total=0.5"].semantics)[0] == "1h_totals_0.5"
    btts = by_id["mkt88000029"]
    assert btts.semantics.family == "btts" and [s.role for s in btts.selections] == ["yes", "no"]


def test_quarter_and_push_lines_stay_unclassified():
    """Celá čiara (push) aj štvrťová čiara (delený vklad) nemajú settlement dôkaz – len raw."""
    fx = prematch_fixture(skip_detail=True)
    push = next(m for m in fx.markets if m.id.endswith(":mkt88000017:hcp=1"))
    quarter = next(m for m in fx.markets if m.type_id == "9")
    assert push.semantics is None and push.note == mapping.PUSH_LINE
    assert quarter.semantics is None and quarter.note == mapping.UNKNOWN_TPL
    assert mapping.classify("soccer", 18, {"total": "2.75"}, (12, 13))[0] is None
    # oba trhy sú zozbierané so všetkými výbermi – nič sa nestratilo
    assert len(push.selections) == 2 and len(quarter.selections) == 2


def test_unknown_spec_and_bad_setnr_stay_unclassified():
    """Neznámy špecifikátor (exactorder) a `setnr=6` = bez významu s dôvodom; sety 1..5 sú klasifikované."""
    ez = prematch_fixture(EZ, skip_detail=True)
    odd = next(m for m in ez.markets if "exactorder" in str(m.extra.get("specifiers")))
    assert odd.semantics is None and odd.note and odd.note.startswith(mapping.UNKNOWN_SPEC)
    ten = prematch_fixture(TEN, skip_detail=True)
    set1 = next(m for m in ten.markets if m.extra.get("specifiers") == "setnr=1")
    set2 = next(m for m in ten.markets if m.extra.get("specifiers") == "setnr=2")
    assert set1.semantics is not None and set1.semantics.period == "set1"
    assert set2.semantics is not None and set2.semantics.period == "set2"
    assert engine_market("tennis", set2.semantics) == ("set2_h2h", None)
    for bad_set in ("0", "6", "abc"):
        sem, roles, note = mapping.classify("tennis", 202, {"setnr": bad_set}, (4, 5))
        assert sem is None and not roles and note == mapping.BAD_SPEC


def test_mapping_is_equivalent_to_the_legacy_oracle():
    """Legacy `market_of` ako orákulum: na každom zaznamenanom trhu so semantikou musí nové mapovanie
    vydať ten istý kľúč a tie isté roly. Nové mapovanie smie byť len prísnejšie (push/štvrť čiary,
    neznáme špecifikátory), nikdy iné."""
    from ...providers import stake as legacy

    checked = 0
    for fid in (AB, NHL, TEN, VOL):
        fx = prematch_fixture(fid, skip_detail=True)
        raw = _full_rows(fid)
        for _g, t, m in _mk_rows(raw):
            ext = mapping.ext_id(t.get("extId"))
            if not isinstance(ext, int):
                continue
            outs = [(mapping.ext_id(o.get("extId")), float(o["odds"])) for o in m.get("outcomes") or []
                    if isinstance(o.get("odds"), (int, float))]
            got = legacy.market_of(_scanner(fid), ext,
                                   str(m.get("specifiers") or ""), outs)
            if isinstance(ext, int) and got is not None:
                key, prices = got
                ours = next((mm for mm in fx.markets
                             if mm.type_id == str(ext)
                             and str(mm.extra.get("specifiers") or "") == str(m.get("specifiers") or "")),
                            None)
                assert ours is not None
                if ours.semantics is None:
                    assert ours.note in {mapping.PUSH_LINE, mapping.QUARTER_LINE, mapping.BAD_SPEC}
                    continue
                ours_key, why = engine_market(_scanner(fid), ours.semantics)
                assert why is None and ours_key == key, (fid, ext, m.get("specifiers"), ours_key, key)
                roles = {s.role: s.price for s in ours.selections if s.role}
                for role, price in prices.items():
                    assert roles.get(role) == price, (fid, ext, role, roles, prices)
                checked += 1
    assert checked >= 15, checked


def _scanner(fid: str) -> str:
    return {AB: "soccer", GD: "soccer", EZ: "soccer", NHL: "icehockey", TEN: "tennis", VOL: "volleyball"}[fid]


def test_overtime_regulation_and_scope_lookalikes_never_share_a_key():
    """Hokej: víťaz s predĺžením vs 1X2 riadneho času a totals/handicap s predĺžením majú iný kľúč."""
    fx = prematch_fixture(NHL, skip_detail=True)
    by_id = {m.id.split(":", 1)[1]: m for m in fx.markets}
    ot, rt = by_id["mkt88000406"].semantics, by_id["mkt88000401"].semantics
    assert ot.scope == "overtime" and rt.scope == "regulation"
    assert engine_market("icehockey", ot)[0] == "h2h"
    assert engine_market("icehockey", rt)[0] == "h2h_regtime"
    assert engine_market("icehockey", by_id["mkt88000412:total=6.5"].semantics)[0] == "totals_6.5"
    assert engine_market("icehockey", by_id["mkt88000410:hcp=0.5"].semantics)[0] == "ah_+0.5"


def test_volleyball_units_and_periods():
    fx = prematch_fixture(VOL, skip_detail=True)
    by_id = {m.id.split(":", 1)[1]: m for m in fx.markets}
    assert engine_market("volleyball", by_id["mkt88009186"].semantics)[0] == "h2h"
    assert engine_market("volleyball", by_id["mkt88009202:setnr=1"].semantics)[0] == "set1_h2h"
    assert engine_market("volleyball", by_id["mkt88009314:total=4.5"].semantics)[0] == "sets_totals_4.5"
    assert engine_market("volleyball", by_id["mkt88009188:hcp=-1.5"].semantics)[0] == "sets_ah_-1.5"
    assert engine_market("volleyball", by_id["mkt88009238:total=180.5"].semantics)[0] == "pts_totals_180.5"


# ---------------------------------------------------------------------- natívna identita a dôkazy
def test_fixture_identity_is_native_and_lossless():
    """Identita zápasu = natívne id (opaque; v syntetickom zázname číselné, naživo UUID); slug v refs,
    deeplink Level 1, tímy podľa qualifier, natívne mená súťaže/turnaja, štart v sekundách."""
    fx = prematch_fixture(skip_detail=True)
    assert fx.id == AB
    assert fx.refs.get("stake-slug") == "1795542300000-alpha-beta"
    assert fx.home == "Alpha FC" and fx.away == "Beta FC"
    assert fx.start == 1795542300.0
    assert fx.sport_raw == "soccer" and fx.sport == "soccer"
    # Natívne id turnaja je súťažná identita v scope zdroja (opaque; tu synteticky číselné);
    # slugová cesta je len navigačný údaj, nie identita.
    assert fx.competition_id == "501"
    assert "Premier League" in fx.competition
    assert fx.url == "https://stake.com/sports/soccer/england/premier-league/1795542300000-alpha-beta"
    ok, why = __import__("surebet.ingestion.deeplink", fromlist=["validate_bookmaker_url"]
                         ).validate_bookmaker_url(fx.url, mapping.ALLOWED_DOMAINS)
    assert ok, why
    assert fx.extra.get("tournament_id") == "501" or fx.extra.get("tournament", {}).get("id") in (501, "501")


def test_competition_id_is_scoped_tournament_id_not_slug_path():
    """Pre každý turnaj so záznamom: competition_id = natívne tournament.id (rovnaký tvar vo všetkých
    vrstvách – light, full, detail), cesta zostáva navigačným dôkazom v extra. Tvar je opaque:
    v syntetickom zázname číselný, naživo UUID – test viaže len presnosť, nie abecedu."""
    want = {}
    for item in items():
        data = item.get("data") or {}
        tid = (data.get("tournament") or {}).get("id")
        for row in data.get("fx") or []:
            if isinstance(row, dict) and row.get("id") is not None:
                want[str(row["id"])] = str(tid) if tid is not None else None
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    got = _fixtures(src)
    assert set(got) == set(want)
    for fid, tid in want.items():
        fx = got[fid]
        assert fx.competition_id == tid, (fid, fx.competition_id)
        assert fx.extra.get("tournament_path") == fx.url.split("/sports/", 1)[1].split("/", 1)[1].rsplit("/", 1)[0]


def test_betradar_only_from_explicit_match_header():
    row = _full_rows(AB)
    row.update(provider="betradar", extId="sr:match:72221482")

    def header(sport="soccer", **fields):
        return mapping.fixture_header(AB, sport, "england/premier-league", {**row, **fields},
                                      tournament=None, confirmed_at=FULL_AT, max_age=120, transport="cdp:graphql")

    for sport in ("soccer", "basketball"):
        assert header(sport).refs == {"stake-slug": row["slug"], "stake-betradar": "72221482"}
    for bad in (None, 72221482, "72221482", "sr:match:0", "sr:match:01", "sr:match:١",
                "sr:match:1\n", " sr:match:1", "sr:season:1", "SR:match:1", "sr:match:1:x"):
        assert "stake-betradar" not in header(extId=bad).refs
    for fields in ({"provider": None}, {"provider": "Betradar"}, {"provider": "other"},
                   {"sport": "tennis"}, {"status": "live"},
                   {"data": dict(row["data"], isOutright=True)}, {"data": dict(row["data"], isOutright=None)},
                   {"data": dict(row["data"], teams=[])}, {"data": dict(row["data"], __typename="Other")}):
        assert "stake-betradar" not in header(**fields).refs


def test_betradar_refresh_and_conflicting_ids():
    src = CaptureSource(clock=lambda: DETAIL_AT + 20)
    full = _item(fid=AB)
    _feed(src, full)
    before = _fixtures(src)[AB]
    detail = _item(fid=AB, detail=True)
    row, = detail["data"]["fx"]
    row.update(provider="betradar", extId="sr:match:72221482", group=[])
    _feed(src, detail)
    added = _fixtures(src)[AB]
    assert added.refs["stake-betradar"] == "72221482" and not added.identity_conflict
    assert added.markets == before.markets
    _feed(src, dict(full, started_at=FULL_AT-2))
    src.resync(SOURCE)
    assert _fixtures(src)[AB].refs == added.refs
    row.pop("provider")
    _feed(src, dict(detail, started_at=DETAIL_AT+1, captured_at=DETAIL_AT+2))
    assert "stake-betradar" not in _fixtures(src)[AB].refs
    row.update(provider="betradar", extId="sr:match:72221483")
    _feed(src, dict(detail, started_at=DETAIL_AT+3, captured_at=DETAIL_AT+4))
    changed = _fixtures(src)[AB]
    assert changed.identity_conflict and not changed.markets
    assert {r[2] for r in changed.identity_extra_refs} == {"72221482", "72221483"}
    assert "stake-betradar" not in changed.refs


def test_betradar_delayed_foreign_markets_do_not_attach():
    src = CaptureSource(clock=lambda: DETAIL_AT)
    detail = _item(fid=AB, detail=True)
    detail["data"]["fx"][0].update(provider="betradar", extId="sr:match:72221482")
    _feed(src, detail)
    first = _fixtures(src)[AB]
    full = _item(fid=AB)
    row = next(r for r in full["data"]["fx"] if str(r["id"]) == AB)
    row.update(provider="betradar", extId="sr:match:72221483")
    _feed(src, full)
    conflict = _fixtures(src)[AB]
    assert conflict.identity_conflict and "stake-betradar" not in conflict.refs
    assert {r[2] for r in conflict.identity_extra_refs} == {"72221482", "72221483"}
    assert conflict.markets == first.markets and conflict.confirmed_at == first.confirmed_at
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, detail)
    row["extId"] = "sr:match:72221482"
    _feed(src, full)
    merged = _fixtures(src)[AB]
    assert merged.refs == first.refs and {m.id for m in merged.markets} > {m.id for m in first.markets}


def test_betradar_same_page_conflict_is_order_independent():
    for providers in (("other", "betradar"), ("betradar", "other"), ("betradar", "betradar")):
        item = _item(fid=AB, detail=True)
        row, = item["data"]["fx"]
        row.update(provider=providers[0], extId="sr:match:72221482")
        duplicate = dict(row, provider=providers[1], extId="sr:match:72221483", group=[],
                         slug="rejected", status="live")
        item["data"].update({"rows": 2, "fx": [row, duplicate], "page": 0, "pass": 1, "more": False,
                             "detail": False})
        for rows in ([row, duplicate], [duplicate, row]):
            src = CaptureSource(clock=lambda: DETAIL_AT)
            item["data"]["fx"] = rows
            _feed(src, item)
            fx = _fixtures(src)[AB]
            assert fx.identity_conflict and "stake-betradar" not in fx.refs
            assert fx.refs["stake-slug"] == row["slug"] and not fx.markets
            assert {r[2] for r in fx.identity_extra_refs} == {
                ref for provider, ref in zip(providers, ("72221482", "72221483")) if provider == "betradar"}


def test_betradar_live_collision_is_not_a_clean_exit_or_a_permanent_id_change():
    for reverse in (True, False):
        src = CaptureSource(clock=lambda: DETAIL_AT + 20)
        item = _anchor()
        row, = item["data"]["fx"]
        rows = [row, dict(row, status="live", group=[])]
        item["data"].update(fx=rows[::-1] if reverse else rows, rows=2)
        _feed(src, item)
        held = _fixtures(src)[AB]
        assert held.identity_conflict and not held.markets and "stake-betradar" not in held.refs
        _feed(src, _anchor(offset=1))
        clean = _fixtures(src)[AB]
        assert not clean.identity_conflict and clean.refs["stake-betradar"] == "72221482" and clean.markets


def test_betradar_delayed_live_cannot_end_or_silently_change_newer_prematch():
    for fields in ({"extId": "sr:match:72221483"}, {"provider": "other", "extId": "other:9"}):
        src = CaptureSource(clock=lambda: DETAIL_AT + 20)
        _feed(src, _anchor(offset=2))
        clean = _fixtures(src)[AB]
        _feed(src, _anchor(offset=1, status="live", **fields))
        held = _fixtures(src)[AB]
        assert held.identity_conflict and held.markets == clean.markets and held.confirmed_at == clean.confirmed_at
        assert "stake-betradar" not in held.refs and "72221482" in {r[2] for r in held.identity_extra_refs}


def test_betradar_late_conflict_does_not_mix_markets_across_missing_headers():
    src = CaptureSource(clock=lambda: DETAIL_AT + 20)
    full = _item(fid=AB)
    row = next(r for r in full["data"]["fx"] if str(r["id"]) == AB)
    row.update(provider="other", extId="other:999")
    missing = _anchor(offset=2, provider=None, extId=None)
    _feed(src, full, missing)
    assert len(_fixtures(src)[AB].markets) > 1
    _feed(src, _anchor(offset=1))
    held = _fixtures(src)[AB]
    assert held.identity_conflict and len(held.markets) == 1
    _feed(src, _anchor(offset=3, provider=None, extId=None, group=[]))
    assert not _fixtures(src)[AB].markets


def _anchor(fid=AB, offset=0, **fields):
    item = _item(fid=AB, detail=True)
    item.update(started_at=DETAIL_AT + offset, captured_at=DETAIL_AT + 20)
    row, = item["data"]["fx"]
    row.update(id=fid, provider="betradar", extId="sr:match:72221482")
    row.update(fields)
    return item


def test_betradar_ineligible_witness_vetoes_peer_in_both_orders():
    data = _full_rows(AB)["data"]
    for fields in ({"status": "suspended"}, {"data": dict(data, teams=[])},
                   {"data": dict(data, teams=[{"name": "A"}, {"name": "B"}])}):
        a, b = _anchor(**fields), _anchor(GD)
        for pair in ((a, b), (b, a)):
            src = CaptureSource(clock=lambda: DETAIL_AT + 20)
            _feed(src, *pair)
            both = _fixtures(src)
            assert "stake-betradar" not in both[AB].refs
            assert all(both[fid].identity_conflict for fid in (AB, GD))


def test_betradar_duplicate_veto_lasts_until_uuid_exit():
    from ...ingestion.contract import from_json, to_json

    now = DETAIL_AT + 20
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now, identity_index=True)

    def update(item):
        _feed(src, item)
        for batch in src.collect():
            store.apply(from_json(to_json(batch)))
        return {f.id: f for s in store.sources(INFO.bookmaker, now) for f in s.fixtures}

    original = update(_anchor(GD))[GD]
    assert not original.identity_conflict
    assert update(_anchor())[GD].identity_conflict
    missing = _anchor(offset=2)
    missing["data"]["fx"][0].pop("provider")
    for item in (_anchor(offset=1, status="suspended"), missing, _anchor(offset=3, provider=None, extId=None)):
        both = update(item)
        assert "stake-betradar" not in both[AB].refs
        assert both[GD].identity_conflict and both[AB].identity_conflict
        assert "stake-betradar" not in both[GD].refs
        assert both[GD].identity_extra_refs == (("soccer", "stake-betradar", "72221482"),)
        assert both[AB].identity_extra_refs == (("soccer", "stake-betradar", "72221482"),)
        by_ref = store.identity_candidates("soccer", False, 0, ["72221482"], now)
        assert {fx.id for _, _, fx in by_ref} == {AB, GD}
    moved = _anchor(offset=4, provider=None, extId=None)
    moved["data"]["path"] = "england/other"
    assert update(moved)[GD].identity_conflict
    after = update(_anchor(offset=5, status="live"))
    assert AB not in after and after[GD] == original
    restored = update(_anchor(offset=6, extId="sr:match:72221483"))
    assert not restored[AB].identity_conflict and not restored[GD].identity_conflict


def test_betradar_foreign_provider_and_id_veto_in_both_orders():
    for fields in ({"provider": "other", "extId": "other:999"}, {"extId": "sr:match:72221483"},
                   {"extId": "sr:season:1"}):
        for early, late in ((_anchor(), _anchor(offset=2, **fields)),
                            (_anchor(**fields), _anchor(offset=2))):
            for first, last in ((early, late), (late, early)):
                src = CaptureSource(clock=lambda: DETAIL_AT + 20)
                _feed(src, first, _anchor(offset=1, provider=None, extId=None), last, _anchor(GD))
                both = _fixtures(src)
                assert both[AB].identity_conflict and both[GD].identity_conflict
                assert "stake-betradar" not in both[AB].refs
                assert "72221482" in {r[2] for r in both[AB].identity_extra_refs}


def test_betradar_absence_or_status_alone_is_not_a_provider_switch():
    for fields in ({"status": "suspended"}, {"provider": None}, {"provider": None, "extId": None}):
        src = CaptureSource(clock=lambda: DETAIL_AT + 20)
        _feed(src, _anchor(), _anchor(**fields), _anchor(offset=1))
        fx = _fixtures(src)[AB]
        assert not fx.identity_conflict and fx.refs["stake-betradar"] == "72221482"
    src = CaptureSource(clock=lambda: DETAIL_AT + 20)
    _feed(src, _anchor(), _item(fid=AB))
    fx = _fixtures(src)[AB]
    assert not fx.identity_conflict and fx.refs["stake-betradar"] == "72221482"
    assert {m.id for m in fx.markets} == {m.id for m in prematch_fixture(skip_detail=True).markets}


def test_betradar_authoritative_exit_fences_old_era_after_reappearance():
    src = CaptureSource(clock=lambda: DETAIL_AT + 20)
    empty = _item(fid=AB)
    empty.update(started_at=DETAIL_AT + 1, captured_at=DETAIL_AT + 2)
    empty["data"].update(fx=[], rows=0)
    empty["data"]["tournament"]["fixtureCount"] = 0
    _feed(src, _anchor(), empty, _anchor(offset=2, extId="sr:match:72221483"), _anchor())
    fx = _fixtures(src)[AB]
    assert not fx.identity_conflict and fx.refs["stake-betradar"] == "72221483"


def test_competition_id_is_none_without_tournament_id():
    """Bez natívneho tournament.id sa competition_id nevymýšľa zo slug cesty – žiadne miešanie
    menných priestorov v scoped registri; navigácia ostáva len v extra."""
    item = _item(light=False, detail=False, fid=AB)
    (item["data"].get("tournament") or {}).pop("id", None)
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    assert fx.competition_id is None
    assert fx.extra.get("tournament_path") == "england/premier-league"


def test_tournament_id_numeric_string_normalizes_to_same_key():
    """Textové číselné tournament.id z wire sa znormalizuje na rovnaký kľúč ako číslo (jedna identita)."""
    item = _item(light=False, detail=False, fid=AB)
    item["data"]["tournament"]["id"] = "501"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    assert _fixtures(src)[AB].competition_id == "501"


def test_opaque_uuid_identity_roundtrips_export_and_scoped_evidence():
    """Produkčný tvar identity je opaque UUID (pozorované 7. 12. 2026, 704/704 zápasov): natívne id
    zápasu aj turnaja prežije accept -> batch -> wire -> export do natívneho Eventu so scoped
    zdrojom bezo zmeny. Žiadna číslica sa nepredpokladá ani sa text nenormalizuje."""
    f_uuid = "e7aaddcc-9d96-43ea-8a7c-ed7af6594fee"
    t_uuid = "656ef645-5872-4645-ae8c-001d74d9ce58"
    item = _item(light=False, detail=False, fid=AB)
    item["data"]["tournament"]["id"] = t_uuid
    seen = []
    for row in item["data"]["fx"]:
        if isinstance(row, dict) and str(row.get("id")) == AB:
            row["id"] = f_uuid
            seen.append(True)
    assert seen, "záznam bez zápasu AB"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    from ...ingestion.contract import from_json, to_json
    from ...ingestion.store import identity_index_keys
    (batch,) = src.collect()
    assert batch.kind == "snapshot"
    fx, = [f for f in batch.fixtures if f.id == f_uuid]
    assert fx.competition_id == t_uuid and fx.extra.get("tournament_id") == t_uuid
    assert fx.refs.get("stake-slug") and f_uuid not in fx.refs.get("stake-slug")

    back = from_json(to_json(batch))
    out, = [f for f in back.fixtures if f.id == f_uuid]
    assert out.competition_id == t_uuid
    assert ("native", INFO.bookmaker, f_uuid) in set(identity_index_keys(INFO.bookmaker, out))

    event = bridge.native_event(out, INFO.bookmaker, SOURCE)
    assert event is not None
    assert event.id == f"{INFO.bookmaker}:{f_uuid}"
    assert event.competition_id == t_uuid
    assert event.identity_source == (INFO.bookmaker, SOURCE)
    # Matcher kľúčuje súťažné dôkazy pod zdrojom: „kniha/competition_id“ – UUID je lokálne pre Stake,
    # nikdy sa neporovnáva ako globálne ID inej knihy.
    from ... import matcher as _matcher
    assert _matcher._comp_key(event) == f"{INFO.bookmaker}/{t_uuid}"


def test_participant_ids_stay_empty_without_native_proof():
    """Wire (všetky doložené dotazy) nesie účastníkov len ako meno + qualifier; natívne ID účastníka
    neexistuje v žiadnom dôkaze, preto adaptér participant_ids nevypĺňa a podľa mien sa len kandiduje."""
    for fid in (AB, NHL, TEN):
        fx = prematch_fixture(fid, skip_detail=True)
        assert fx.participant_ids is None


def test_market_and_selection_identity_is_native():
    """Trh = natívne extId (mkt…), výber = natívne extId výberu; mená sú natívne, nie čísla."""
    fx = prematch_fixture(skip_detail=True)
    m = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert m.type_id == "1" and m.name
    assert [s.id for s in m.selections] == ["1", "2", "3"]
    assert [s.name for s in m.selections] == ["Alpha FC", "Draw", "Beta FC"]
    assert m.extra.get("native_market_id") in (88000001, "88000001")


def test_duplicate_market_instances_merge_across_groups():
    """Ten istý natívny trh (extId 88000001) v skupinách main aj winner = jeden trh, členstvá zachytené,
    výbery sa nenásobia."""
    fx = prematch_fixture(skip_detail=True)
    dup = [m for m in fx.markets if m.id.endswith(":mkt88000001")]
    assert len(dup) == 1
    m = dup[0]
    assert len(m.selections) == 3
    assert sorted(m.extra.get("groups") or []) == ["main", "winner"]
    assert (m.extra.get("instances") or 0) == 2


def test_conflicting_duplicate_prices_are_not_evidence():
    """Rovnaký natívny trh v dvoch skupinách s rôznou cenou: konflikt nie je dôkaz ceny –
    výber ostane bez kurzu (raw), trh bez významu, konflikt je v dôkaze."""
    item = _item(light=False, detail=False, fid=AB)
    fx_rows = item["data"]["fx"]
    for f in fx_rows:
        if str(f.get("id")) != AB:
            continue
        # v skupine winner zmen cenu duplicitného trhu -> konflikt s main
        for g in f["group"]:
            if g["name"] == "winner":
                g["templates"][0]["markets"][0]["outcomes"][0]["odds"] = 2.5
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    m = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert m.semantics is None and m.note == mapping.CONFLICTING_INSTANCE
    assert all(s.price is None for s in m.selections)
    assert m.extra.get("conflicting_instances") is True


def test_suspended_market_collected_not_offered():
    """Pozastavený trh sa zozbiera ako SUSPENDED (raw stav), žiadny výber nie je offered."""
    fx = prematch_fixture(GD, skip_detail=True)
    susp = next((m for m in fx.markets if m.status == SUSPENDED), None)
    assert susp is not None, [ (m.id, m.status) for m in fx.markets]
    assert not any(s.offered for s in susp.selections)
    assert susp.extra.get("native_status") == "suspended"
    open1x2 = next(m for m in fx.markets if m.type_id == "1")
    assert open1x2.status == OPEN and all(s.offered for s in open1x2.selections)


def test_unknown_market_status_is_not_open():
    """Neznámy natívny stav trhu nikdy nevznikne ako OPEN: raw stav v extra, offered=False."""
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            f["group"][0]["templates"][0]["markets"][0]["status"] = "weird-status"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    m = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert m.status != OPEN and m.extra.get("native_status") == "weird-status"
    assert not any(s.offered for s in m.selections)


def test_positional_orientation_is_flagged():
    """Chýbajúci qualifier: pozičný fallback je evidenčne označený a hlavička je v konflikte –
    arbitráž ho fail-closed nepoužije."""
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            for t in f["data"]["teams"]:
                t.pop("qualifier", None)
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    assert fx.identity_conflict is True
    assert fx.home == "Alpha FC" and fx.away == "Beta FC"
    assert fx.extra.get("orientation") == "positional"


def test_missing_native_id_row_is_dropped_and_counted():
    """Zápas bez natívneho číselného id sa nezozbiera (identita by bola nestabilná) a je priznaný."""
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            f.pop("id")
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    assert AB not in _fixtures(src)
    assert src.status()["dropped_rows"] >= 1


def test_srl_rows_are_filtered():
    """SRL turnaj/zápas sa do stavu nedostane (obrana v hĺbke za filtrom zberača) a počíta sa."""
    item = _item(light=False, detail=False, fid=AB)
    item["data"]["path"] = "england/srl-premier-league"
    item["data"]["tournament"]["slug"] = "srl-premier-league"
    item["data"]["tournament"]["name"] = "SRL Premier League"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    assert not _fixtures(src)
    assert src.status()["filtered_srl_events"] >= 1


def test_outright_is_collected_but_never_eligible_for_match_arbitrage():
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            f["data"]["isOutright"] = True
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    assert fx.extra["outright"] and fx.markets and all(m.semantics is None for m in fx.markets)
    assert fx.identity_conflict


def test_opaque_fixture_and_exact_ids_required_for_eligibility():
    item = _item(light=False, detail=False, fid=AB)
    row = item["data"]["fx"][0]
    row["id"] = "33ca9b87-2deb-43cc-a939-e8167c5a73fb"
    for _, _, market in _mk_rows(row):
        market.pop("extId", None)
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[row["id"]]
    assert fx.markets and all(m.semantics is None for m in fx.markets)


def test_stale_detail_cannot_resurrect_a_removed_fixture():
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    full = _item(light=False, detail=False, fid=AB)
    full["data"].update(fx=[], rows=0)
    full["data"]["tournament"]["fixtureCount"] = 0
    full.update(captured_at=DETAIL_AT+4, started_at=DETAIL_AT+3)
    _feed(src, full, _item(light=False, detail=True, fid=AB))
    assert AB not in _fixtures(src)


def test_started_fixture_is_not_prematch():
    """Zápas v LIVE stave (status=live) alebo po výkope nepatrí do PREMATCH exportu."""
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            f["status"] = "live"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    out = _fixtures(src)
    assert AB not in out or out[AB].live is True


def test_unknown_sport_is_collected_raw():
    """Šport mimo tabuľky pravidiel (stolný tenis): zozbiera sa, zápas/trhy sú raw, bez významu."""
    item = copy.deepcopy(_item(light=False, detail=False, fid=AB))
    item["data"]["sport"] = "table-tennis"
    item["data"]["path"] = "international/tt-cup"
    item["data"]["tournament"]["slug"] = "tt-cup"
    src = CaptureSource(clock=lambda: FULL_AT)
    _feed(src, item)
    fx = _fixtures(src)[AB]
    assert fx.sport_raw == "table-tennis"
    assert all(m.semantics is None for m in fx.markets)
    assert all(m.note for m in fx.markets)


def test_recorded_is_valid_and_keeps_everything():
    """Kontrakt platí a nič sa nestratilo: počty trhov/výberov zodpovedajú natívnym riadkom záznamu."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    batches = src.collect()
    assert len(batches) == 1
    for b in batches:
        assert not batch_problems(b), batch_problems(b)[:5]
    fixtures = {fx.id: fx for b in batches for fx in b.fixtures}
    assert set(fixtures) == {AB, GD, EZ, "47005901", NHL, TEN, VOL}
    assert not fixtures["47005901"].markets  # katalógový zápas bez vymyslených cien
    ab = fixtures[AB]
    assert len(ab.markets) == 12
    assert sum(len(m.selections) for m in ab.markets) == 27
    assert len(fixtures[VOL].markets) == 5


# ------------------------------------------------------------------------------------------ vrstvy a čas
def test_per_market_confirmed_at_and_header_isolation():
    """Každý trh má vlastné confirmed_at z požiadavky, ktorá ho vrátila; hlavička zápasu ani trh
    v inej odpovedi ho neobnoví. Detail potvrdí len vrátené trhy."""
    fx = prematch_fixture()
    m1x2 = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    other = next(m for m in fx.markets if m.id.endswith(":mkt88000018:total=2.5"))
    # detail (started 44.5) potvrdil 1x2; totals zostali na plnom prechode (started 29.5)
    assert m1x2.confirmed_at == 1795500044.5
    assert other.confirmed_at == 1795500029.5
    at, prov = market_confirmed_at(fx, m1x2)
    assert at == m1x2.confirmed_at and prov == "market"
    # novšia cena z detailu
    assert [s.price for s in m1x2.selections] == [2.15, 3.35, 3.15]


def test_detail_is_additive_never_removes_siblings():
    """Detail s jedným trhom neodstráni ostatné trhy zápasu ani zápasy turnaja."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    fx = _fixtures(src)[AB]
    assert len(fx.markets) == 12                       # detail pridal len potvrdenie/cenu, nič nevzal
    batch_removed = [b.removed for b in src.collect()]
    assert not any(batch_removed)


def test_stale_capture_does_not_overwrite_newer_market():
    """Requeue staršej odpovede (nižšie started_at/captured_at) neprepíše novšiu cenu ani potvrdenie."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 10)
    _feed(src, *items())
    old_full = _item(light=False, detail=False, fid=AB)
    # starý full má cenu 2.1; prišiel by po novšom detaile (2.15) – nesmie prepísať
    fx = _fixtures(src)[AB]
    before = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert [s.price for s in before.selections] == [2.15, 3.35, 3.15]
    assert src.accept(old_full) is None
    fx = _fixtures(src)[AB]
    after = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert [s.price for s in after.selections] == [2.15, 3.35, 3.15]
    assert after.confirmed_at == 1795500044.5


def test_light_catalogue_does_not_remove_priced_fixtures():
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    empty_light = _item(light=True, fid=None)
    empty_light["data"]["fx"] = []
    empty_light["data"]["rows"] = 0
    empty_light["captured_at"] = DETAIL_AT + 20
    empty_light["started_at"] = DETAIL_AT + 19.5
    assert src.accept(empty_light) is None
    fx = _fixtures(src)
    assert AB in fx and len(fx[AB].markets) == 12


def test_complete_pass_authoritative_removal():
    """Úplný novší plný prechod turnaja: zápas, ktorý v ňom nie je, sa odstráni (removed)."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    src.collect()                       # snímka obsadená – removed je delta voči nej
    full = _item(light=False, detail=False, fid=AB)
    full["captured_at"] = DETAIL_AT + 60
    full["started_at"] = DETAIL_AT + 59.5
    full["data"]["fx"] = [f for f in full["data"]["fx"] if str(f.get("id")) == AB]
    full["data"]["rows"] = 1
    full["data"]["tournament"]["fixtureCount"] = 1
    assert src.accept(full) is None
    batches = src.collect()
    removed = [r for b in batches for r in b.removed]
    assert GD in removed and EZ in removed and AB not in removed


def test_fixturecount_mismatch_blocks_removal():
    """Deklarovaný fixtureCount vyšší než prijaté riadky = prechod nie je autoritatívny, nič nemaže."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    src.collect()
    full = _item(light=False, detail=False, fid=AB)
    full["captured_at"] = DETAIL_AT + 60
    full["started_at"] = DETAIL_AT + 59.5
    full["data"]["fx"] = [f for f in full["data"]["fx"] if str(f.get("id")) == AB]
    full["data"]["rows"] = 1
    full["data"]["tournament"]["fixtureCount"] = 3          # server hlási 3, prišiel 1 -> neúplný
    assert src.accept(full) is None
    removed = [r for b in src.collect() for r in b.removed]
    assert not removed


def test_stale_pass_never_removes():
    """Prechod so started_at starším než posledná autorita turnaja nič neodstráni."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 100)
    _feed(src, *items())
    newer = _item(light=False, detail=False, fid=AB)
    newer["captured_at"] = DETAIL_AT + 50
    newer["started_at"] = DETAIL_AT + 49.5
    assert src.accept(newer) is None
    stale = _item(light=False, detail=False, fid=AB)
    stale["data"]["fx"] = [f for f in stale["data"]["fx"] if str(f.get("id")) == AB]
    stale["data"]["rows"] = 1
    stale["captured_at"] = DETAIL_AT + 51          # oneskorený upload staršej požiadavky
    stale["started_at"] = DETAIL_AT + 40.0         # požiadavka začala PRED novou autoritou
    assert src.accept(stale) is None
    removed = [r for b in src.collect() for r in b.removed]
    assert not removed


# ------------------------------------------------------------------------------------------ stránkovanie
PASS = 1795500040000.0


def _page_rows(fid: str) -> dict:
    """Riadok natívneho zápasu bez cien (katalógová stránka)."""
    base = copy.deepcopy(_full_rows(AB) if fid == AB else _full_rows(NHL))
    base["id"] = int(fid)
    base["slug"] = f"{fid}-x-{fid}"
    base["group"] = []
    return base


def _page(page: int, rows: list[dict], more: bool, *, light: bool = False, token: float = PASS,
          at: float = DETAIL_AT + 10.0) -> dict:
    item = _item(light=light, detail=False, fid=None) if not light else _item(light=True, fid=None)
    item = copy.deepcopy(item)
    item["data"]["fx"] = rows
    item["data"]["rows"] = len(rows)
    item["data"]["light"] = light
    item["data"]["page"] = page
    item["data"]["more"] = more
    item["data"]["pass"] = token
    item["captured_at"] = at
    item["started_at"] = at - 0.5
    return item


def test_paginated_pass_merges_into_one_snapshot():
    """Stránky jedného prechodu sa spoja do jednej snímky turnaja; úplný prechod nahrádza stav."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 30)
    rows_a = [_page_rows(AB), _page_rows(NHL)]
    rows_b = [copy.deepcopy(rows_a[0]) | {"id": 47000003, "slug": "47000003-omega-x"}]
    assert src.accept(_page(0, rows_a, True)) is None
    assert src.accept(_page(1, rows_b, False)) is None
    fx = _fixtures(src)
    assert "47000003" in fx and AB in fx
    # ďalší úplný prechod len so stránkou 0 a jedným riadkom -> NHL a omega zmiznú
    rows_c = [copy.deepcopy(rows_a[0])]
    token2 = PASS + 60000
    last = _page(0, rows_c, False, token=token2, at=DETAIL_AT + 25)
    last["data"]["tournament"]["fixtureCount"] = 1
    assert src.accept(last) is None
    removed = [r for b in src.collect() for r in b.removed]
    assert set(removed) == {NHL, "47000003"}


def test_partial_paginated_pass_never_removes():
    """Chýbajúca stránka alebo posledná plná stránka (strop) = žiadne odstránenie."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 30)
    _feed(src, *items())
    assert AB in _fixtures(src)
    last = _page(1, [_page_rows(NHL)], False)
    last["data"]["tournament"]["fixtureCount"] = 1
    assert src.accept(last) is None                    # chýba strana 0
    assert not [r for b in src.collect() for r in b.removed]
    malformed = _page(0, [_page_rows(NHL)], False, token=PASS + 1)
    malformed["data"]["tournament"]["fixtureCount"] = True  # JSON true nie je počet 1
    assert src.accept(malformed) is None
    assert not [r for b in src.collect() for r in b.removed]


def test_paginated_metadata_must_be_sane():
    src = CaptureSource(clock=lambda: DETAIL_AT + 30)
    bad = _page(-1, [_page_rows(AB)], False)
    assert src.accept(bad) == "parse_error"
    bad2 = _page(0, [_page_rows(AB)], False)
    bad2["data"]["pass"] = "x"
    assert src.accept(bad2) == "parse_error"
    bad3 = _page(0, [_page_rows(AB)], "yes")
    assert src.accept(bad3) == "parse_error"


def test_non_numeric_ext_ids_keep_the_page():
    """Nečíselné extId (text) nesmie zhodiť stránku: trh sa zozbiera, len bez významu."""
    item = _item(light=False, detail=False, fid=AB)
    for f in item["data"]["fx"]:
        if str(f.get("id")) == AB:
            f["group"][0]["templates"][0]["extId"] = "abc"
    src = CaptureSource(clock=lambda: FULL_AT)
    assert src.accept(item) is None
    fx = _fixtures(src)[AB]
    m = next(m for m in fx.markets if m.type_id == "abc")
    assert m.semantics is None and len(m.selections) == 3
    assert src.status()["rejected"] == {}


# ------------------------------------------------------------------------------------------ plán a stav
def test_resync_returns_snapshot():
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    assert src.collect()[0].kind == "snapshot"
    src.resync(SOURCE)
    assert src.collect()[0].kind == "snapshot"


def test_rejects_bad_items():
    src = CaptureSource(clock=lambda: DETAIL_AT)
    good = _item(light=False, detail=False, fid=AB)
    assert src.accept({"url": "https://evil.example/x", "host": "evil.example", "data": {}, "captured_at": 1.0}) == "unknown_url"
    bad_sport = copy.deepcopy(good)
    bad_sport["data"]["sport"] = ""
    assert src.accept(bad_sport) == "unknown_sport"
    bad_time = copy.deepcopy(good)
    bad_time["captured_at"] = "soon"
    assert src.accept(bad_time) == "bad_capture_time"
    untimed = copy.deepcopy(good)
    del untimed["started_at"]
    assert src.accept(untimed) == "bad_capture_time"
    untimed["started_at"] = untimed["captured_at"] + 1
    assert src.accept(untimed) == "bad_capture_time"
    bad_rows = copy.deepcopy(good)
    bad_rows["data"]["fx"] = "nope"
    assert src.accept(bad_rows) == "parse_error"
    marker = {"url": "https://stake.com/__surebet_state", "host": "stake.com", "data": {}, "captured_at": 1.0}
    assert src.accept(marker) is None
    assert src.status()["accepted"] == 1          # len marker sa počíta ako prijatý


# ------------------------------------------------------------------------------------------ metriky
def test_status_exposes_native_classification_and_eligibility():
    """Status: natívne počty (oddelene trhy/výbery), klasifikované, oprávnené (merané), pokrytie,
    market_review dôkazy. Žiadne percentily vekov (tie vlastní spoločná politika)."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    st = src.status()
    assert st["native_fixtures_count"] == 7
    assert st["native_markets_count"] == 28
    assert st["native_selections_count"] > st["native_markets_count"]
    assert 0 < st["classified_markets_count"] < st["native_markets_count"]
    assert st["classified_selections_count"] >= st["classified_markets_count"]
    assert st["eligible_markets_count"] <= st["classified_markets_count"]
    assert st["candidate_ttl_sec"] in (120.0, 300.0)
    assert st["freshness_mode"] in ("legacy", "unified_300s")
    assert isinstance(st["market_review"], list) and st["market_review"]
    review = st["market_review"][0]
    assert review["type_id"] and review["reason"] and review["count"] >= 1
    assert st["declared_fixtures"] == 7
    assert not any(k.endswith("p95") or k.endswith("p90") for k in st)


def test_market_review_evidence_is_native_grouped():
    """Dôkazy pre Review Queue zoskupujú natívne (sport, šablóna, čiara/špecifikátory, dôvod),
    nie jednotlivé zápasy."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    fixtures = list(_fixtures(src).values())
    ev = mapping.market_review_evidence(fixtures, limit=25)
    assert ev
    by_reason = {e["reason"] for e in ev}
    assert mapping.QUARTER_LINE in by_reason or mapping.PUSH_LINE in by_reason
    q = next(e for e in ev if e["reason"] in (mapping.QUARTER_LINE, mapping.PUSH_LINE))
    assert q["type_id"] and q["sport"]
    assert q["specifiers_sample"]
    assert q["sample_names"]
    assert q["fixture_count"] >= 1


# ------------------------------------------------------------------------------------------ E2E arbitráž
def test_valid_arbitrage_and_false_lookalikes():
    """E2E cez store a most: 1X2 s rivalom prejde; bez významu, pozastavené a expirované nie."""
    now = time.time()
    base = replace(prematch_fixture(), confirmed_at=now, start=now + 3600, max_age=300.0)
    markets = tuple(replace(m, confirmed_at=now) for m in base.markets)
    base = replace(base, markets=markets)
    store = OddsStore(clock=lambda: now)
    store.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                .build([Item.of(base)], Health(True, "ok", (), 30)))
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    event, = events
    prices = testkit.prices(store, INFO.bookmaker, False, now)[AB]
    assert prices["h2h"] == {"home": 2.15, "draw": 3.35, "away": 3.15}
    assert prices["totals_2.5"] == {"over": 1.9, "under": 1.85}
    assert "totals_2.75" not in prices                         # štvrťová čiara je bez významu
    assert not any(k for k in prices if "exactorder" in k)

    rival = testkit.rival(event, "Rival", {"h2h": {"home": 2.6, "draw": 3.9, "away": 3.6}}, updated=now)
    assert testkit.surebets(events, [rival])

    for bad in (replace(base, status=SUSPENDED),
                replace(base, markets=tuple(replace(m, confirmed_at=now - 400) for m in base.markets))):
        s2 = OddsStore(clock=lambda: now)
        s2.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                 .build([Item.of(bad)], Health(True, "ok", (), 30)))
        ev2, _ = bridge.export(s2, INFO.bookmaker, False, now)
        assert not testkit.surebets(ev2, [testkit.rival(ev2[0], "Rival",
                                                        {"h2h": {"home": 2.6, "draw": 3.9, "away": 3.6}},
                                                        updated=now)] if ev2 else [])


def test_verify_detail_reconfirms_end_to_end():
    """C4 cesta: detail upload cez bránový accept -> store má čerstvé potvrdenie presne vráteného trhu."""
    now = DETAIL_AT + 100
    src = CaptureSource(clock=lambda: now)
    for item in items():
        if (item.get("data") or {}).get("detail"):
            continue
        assert src.accept(item) is None
    store = OddsStore(clock=lambda: now)
    for b in src.collect():
        store.apply(b)
    # starnutie: potom detail s novou cenou pre 1x2
    detail = _item(light=False, detail=True, fid=AB)
    detail["captured_at"] = now + 5
    detail["started_at"] = now + 4.5
    for b in src.collect():
        store.apply(b)
    assert src.accept(detail) is None
    for b in src.collect():
        store.apply(b)
    views = list(store.sources(INFO.bookmaker, now + 6))
    assert views, "store zdroj stratil"
    fx = next(f for v in views for f in v.fixtures if f.id == AB)
    m1x2 = next(m for m in fx.markets if m.id.endswith(":mkt88000001"))
    assert m1x2.confirmed_at == now + 4.5
    assert [s.price for s in m1x2.selections] == [2.15, 3.35, 3.15]
    at, prov = market_confirmed_at(fx, m1x2, strict=True)
    assert at == m1x2.confirmed_at and prov == "market"


def test_native_http_date_kickoff():
    item = _item(fid=AB)
    row = next(r for r in item["data"]["fx"] if str(r["id"]) == AB)
    row.pop("start", None)
    for raw, expected in (("Sun, 06 Dec 2026 13:00:00 GMT", 1796562000),
                          ("neznámy čas", None)):
        row["data"]["startTime"] = raw
        src = CaptureSource(clock=lambda: FULL_AT)
        _feed(src, item)
        assert _fixtures(src)[AB].start == expected


def test_remote_adapter_roundtrip_via_wire():
    """Dávky prejdú `wire.respond` a /odds/v1 ich vráti tak, ako ich prečíta RemoteAdapter. Identita
    (natívne id zápasu, scoped id súťaže, prázdne participant_ids) prežije serializáciu."""
    from unittest.mock import patch
    from ... import config
    from ...ingestion import registry
    from ...ingestion.tests import Loopback

    src = CaptureSource(clock=lambda: DETAIL_AT)
    _feed(src, *items())
    batch, = src.collect()
    store = OddsStore(clock=lambda: DETAIL_AT)
    assert store.apply(batch).status == "applied"
    with patch.object(config, "INGEST_REMOTE", {INFO.key: "https://stake-export.invalid"}):
        gateway = registry.build(INFO.key)
    remote = registry.build_remote(INFO.key, "https://export.invalid", "")
    assert (gateway.url, remote.url) == ("https://stake-export.invalid", "https://export.invalid")
    for reader in (gateway, remote):
        assert isinstance(reader, wire.BaseChromeAdapter)
        reader._http, reader._clock = Loopback(store), lambda: DETAIL_AT
        back, = reader.collect()
        assert back.health.usable and [f.id for f in back.fixtures] == [f.id for f in batch.fixtures]
        # Opaque identita (číslo v zázname, UUID naživo): prežije serializáciu bajtovo presne,
        # žiadny tvar sa nepredpokladá.
        assert {f.id: f.competition_id for f in back.fixtures} == \
            {f.id: f.competition_id for f in batch.fixtures}
        assert all(f.participant_ids is None for f in back.fixtures)


def test_fuzz_mapping_and_cdp_regressions():
    from dataclasses import replace as _replace
    from ...ingestion.contract import bad_markets, fixture_problems

    # 1. Negative total line must remain unclassified (not Semantics(TOTALS, line=-2.5))
    sem, roles, note = mapping.classify("soccer", 18, {"total": "-2.5"}, [12, 13])
    assert sem is None and not roles and note is not None

    # 2. Huge int odds (10**400), huge start (10**400), non-iterable group/teams/outcomes, duplicate selection IDs
    tour = {"id": "t1", "name": "Liga", "category": {"name": "SK"}}
    row = {
        "id": "stake-fuzz-1", "slug": "a-vs-b", "name": "A - B", "status": "active",
        "start": 10**400,
        "data": {"__typename": "SportFixtureDataMatch", "isOutright": False, "teams": 123, "competitors": True},
        "group": [
            {"name": "G1", "templates": [
                {"extId": 1, "name": "1X2", "markets": [
                    {"extId": "m_dup", "status": "active", "specifiers": "", "outcomes": [
                        {"extId": 1, "name": "Home", "odds": 10**400, "active": True},
                        {"extId": "1", "name": "Home dup", "odds": 2.1, "active": True},
                        {"extId": 2, "name": "Draw", "odds": 3.2, "active": True},
                    ]},
                ]},
                {"extId": 999, "name": "Unknown", "markets": [
                    {"extId": "m_noid", "status": "active", "specifiers": "", "outcomes": [
                        {"extId": None, "name": "Same", "odds": 1.9, "active": True},
                        {"extId": None, "name": "Same", "odds": 2.0, "active": True},
                    ]},
                    {"extId": "m_bad_out", "status": "active", "specifiers": "", "outcomes": 999},
                ]},
            ]},
            {"name": "G2", "templates": [
                {"extId": 1, "name": "1X2", "markets": [
                    {"extId": "m_dup", "status": "active", "specifiers": "", "outcomes": 456},
                ]},
            ]},
        ],
    }
    hdr = mapping.fixture_header("stake-fuzz-1", "soccer", "sk/liga", row, tournament=tour,
                                 confirmed_at=DETAIL_AT, max_age=300.0, transport="cdp:graphql")
    mkts = mapping.fixture_markets("stake-fuzz-1", hdr.sport, row,
                                   confirmed_at=DETAIL_AT, observed_at=DETAIL_AT, transport="cdp:graphql", max_age=300.0)
    fx = _replace(hdr, markets=mkts)
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert fx.start is None
    # Non-iterable top-level group must not crash
    assert mapping.fixture_markets("stake-fuzz-1", "soccer", {"group": 123},
                                   confirmed_at=DETAIL_AT, observed_at=DETAIL_AT, transport="cdp:graphql", max_age=300.0) == ()
    # Huge captured_at in CaptureSource rejects cleanly as bad_capture_time (no OverflowError)
    src = CaptureSource(clock=lambda: DETAIL_AT)
    bad_it = {**items()[0], "started_at": 10**400, "captured_at": DETAIL_AT}
    assert src.accept(bad_it) == "bad_capture_time"


def test_multiline_shared_market_extid_no_collision_and_same_spec_still_conflicts():
    """Naživo má každý trh `market.extId == template.extId`; rôzne čiary nesmú kolidovať na `mkt<tpl>`,
    zatiaľ čo rozporná cena na rovnakej dvojici `(extId, specifiers)` naďalej vyvolá CONFLICTING_INSTANCE."""
    assert mapping.market_key(18, "total=2.5", 18) == "mkt18:total=2.5"
    assert mapping.market_key(1, "", 1) == "mkt1"
    assert mapping.market_key(1, "  ", 1) == "mkt1"
    assert mapping.market_key(446, "periodnr=1|total=1.5", 446) == "mkt446:periodnr=1/total=1.5"
    assert mapping.market_key(18, "total=2.5", None) == "tpl18:total=2.5"

    row = {
        "group": [
            {"name": "main", "templates": [
                {"extId": 18, "name": "Asian Total", "markets": [
                    {"extId": 18, "status": "active", "specifiers": "total=1.5", "outcomes": [
                        {"extId": 12, "name": "Over 1.5", "odds": 1.32, "active": True},
                        {"extId": 13, "name": "Under 1.5", "odds": 3.40, "active": True},
                    ]},
                    {"extId": 18, "status": "active", "specifiers": "total=2.5", "outcomes": [
                        {"extId": 12, "name": "Over 2.5", "odds": 1.95, "active": True},
                        {"extId": 13, "name": "Under 2.5", "odds": 1.85, "active": True},
                    ]},
                    {"extId": 18, "status": "active", "specifiers": "total=3.5", "outcomes": [
                        {"extId": 12, "name": "Over 3.5", "odds": 3.20, "active": True},
                        {"extId": 13, "name": "Under 3.5", "odds": 1.34, "active": True},
                    ]},
                ]},
                {"extId": 16, "name": "Asian Handicap", "markets": [
                    {"extId": 16, "status": "active", "specifiers": "hcp=-0.5", "outcomes": [
                        {"extId": 1714, "name": "A (-0.5)", "odds": 2.05, "active": True},
                        {"extId": 1715, "name": "B (0.5)", "odds": 1.80, "active": True},
                    ]},
                    {"extId": 16, "status": "active", "specifiers": "hcp=0.5", "outcomes": [
                        {"extId": 1714, "name": "A (0.5)", "odds": 1.42, "active": True},
                        {"extId": 1715, "name": "B (-0.5)", "odds": 2.85, "active": True},
                    ]},
                ]},
            ]},
            {"name": "goals", "templates": [
                {"extId": 18, "name": "Asian Total", "markets": [
                    # rovnaká cena pre 2.5 -> zlúči sa bez konfliktu
                    {"extId": 18, "status": "active", "specifiers": "total=2.5", "outcomes": [
                        {"extId": 12, "name": "Over 2.5", "odds": 1.95, "active": True},
                        {"extId": 13, "name": "Under 2.5", "odds": 1.85, "active": True},
                    ]},
                    # odlišná cena pre 3.5 -> konflikt len na 3.5, ostatné čiary ostávajú platné
                    {"extId": 18, "status": "active", "specifiers": "total=3.5", "outcomes": [
                        {"extId": 12, "name": "Over 3.5", "odds": 3.35, "active": True},
                        {"extId": 13, "name": "Under 3.5", "odds": 1.34, "active": True},
                    ]},
                ]},
            ]},
        ],
    }
    mkts = {m.id.split(":", 1)[1]: m for m in mapping.fixture_markets(
        "fx1", "soccer", row, confirmed_at=FULL_AT, observed_at=FULL_AT, transport="cdp:graphql", max_age=300.0
    )}
    assert set(mkts) == {
        "mkt18:total=1.5", "mkt18:total=2.5", "mkt18:total=3.5",
        "mkt16:hcp=-0.5", "mkt16:hcp=0.5",
    }
    assert engine_market("soccer", mkts["mkt18:total=1.5"].semantics) == ("totals_1.5", None)
    assert engine_market("soccer", mkts["mkt18:total=2.5"].semantics) == ("totals_2.5", None)
    assert sorted(mkts["mkt18:total=2.5"].extra["groups"]) == ["goals", "main"]
    assert mkts["mkt18:total=2.5"].extra["instances"] == 2
    assert engine_market("soccer", mkts["mkt16:hcp=-0.5"].semantics) == ("ah_-0.5", None)
    assert engine_market("soccer", mkts["mkt16:hcp=0.5"].semantics) == ("ah_+0.5", None)
    # 3.5 mal konflikt v skupine goals -> bez významu a bez cien
    c35 = mkts["mkt18:total=3.5"]
    assert c35.semantics is None and c35.note == mapping.CONFLICTING_INSTANCE
    assert all(s.price is None for s in c35.selections)


def test_partial_outcomes_rejected_and_setnr_1_to_5():
    """Neúplná sada výberov (chýbajúca remíza, 1 z 2, 5 zo 6 v combo) musí vrátiť BAD_OUTCOMES."""
    sem, roles, note = mapping.classify("soccer", 1, {}, (1, 3))
    assert sem is None and not roles and note == mapping.BAD_OUTCOMES
    sem, roles, note = mapping.classify("soccer", 18, {"total": "2.5"}, (12,))
    assert sem is None and not roles and note == mapping.BAD_OUTCOMES
    sem, roles, note = mapping.classify("soccer", 37, {"total": "2.5"}, (794, 796, 798, 800, 802))
    assert sem is None and not roles and note == mapping.BAD_OUTCOMES
    # setnr 1..5 pre tenis aj volejbal
    for sport in ("tennis", "volleyball"):
        for n in range(1, 6):
            sem, roles, note = mapping.classify(sport, 202, {"setnr": str(n)}, (4, 5))
            assert note is None and sem is not None and not sem.problems()
            assert engine_market(sport, sem) == (f"set{n}_h2h", None)
            assert roles == {4: "home", 5: "away"}


def test_live_verified_soccer_basketball_handball_hockey_esports_rules():
    """Všetky nové pravidlá doložené zo živých pasívnych vzoriek vrátane negatívnych zábran."""
    from ...markets import combo_outcomes

    exact_cases = [
        # Soccer
        ("soccer", 14, {"hcp": "0:1"}, (1711, 1712, 1713), "eh_-1.0", {1711: "home", 1712: "draw", 1713: "away"}),
        ("soccer", 14, {"hcp": "1:0"}, (1711, 1712, 1713), "eh_+1.0", {1711: "home", 1712: "draw", 1713: "away"}),
        ("soccer", 64, {}, (4, 5), "1h_dnb", {4: "home", 5: "away"}),
        ("soccer", 66, {"hcp": "-0.5"}, (1714, 1715), "1h_ah_-0.5", {1714: "home", 1715: "away"}),
        ("soccer", 83, {}, (1, 2, 3), "2h_h2h", {1: "home", 2: "draw", 3: "away"}),
        ("soccer", 85, {}, (9, 10, 11), "2h_dc", {9: "1X", 10: "12", 11: "X2"}),
        ("soccer", 86, {}, (4, 5), "2h_dnb", {4: "home", 5: "away"}),
        ("soccer", 88, {"hcp": "0.5"}, (1714, 1715), "2h_ah_+0.5", {1714: "home", 1715: "away"}),
        ("soccer", 90, {"total": "1.5"}, (12, 13), "2h_totals_1.5", {12: "over", 13: "under"}),
        ("soccer", 35, {}, (78, 80, 82, 84, 86, 88), "x:h2h&btts", None),
        ("soccer", 36, {"total": "2.5"}, (90, 92, 94, 96), "x:totals_2.5&btts",
         {90: "over+yes", 92: "under+yes", 94: "over+no", 96: "under+no"}),
        ("soccer", 36, {"total": "1.5"}, (90, 94, 96), "x:totals_1.5&btts",
         {90: "over+yes", 94: "over+no", 96: "under+no"}),
        ("soccer", 37, {"total": "2.5"}, (794, 796, 798, 800, 802, 804), "x:h2h&totals_2.5", None),
        ("soccer", 37, {"total": "0.5"}, (796, 798, 800, 804), "x:h2h&totals_0.5", None),
        ("soccer", 47, {}, (418, 420, 422, 424, 426, 428, 430, 432, 434), "x:1h_h2h&h2h", None),
        ("soccer", 78, {}, (78, 80, 82, 84, 86, 88), "x:1h_h2h&1h_btts", None),
        ("soccer", 79, {"total": "1.5"}, (794, 796, 798, 800, 802, 804), "x:1h_h2h&1h_totals_1.5", None),
        ("soccer", 23, {"variant": "sr:exact_goals:3+"},
         ("sr:exact_goals:3+:88", "sr:exact_goals:3+:89", "sr:exact_goals:3+:90", "sr:exact_goals:3+:91"),
         "home_range", None),
        ("soccer", 24, {"variant": "sr:exact_goals:3+"},
         ("sr:exact_goals:3+:88", "sr:exact_goals:3+:89", "sr:exact_goals:3+:90", "sr:exact_goals:3+:91"),
         "away_range", None),
        ("soccer", 25, {"variant": "sr:point_range:6+"},
         ("sr:point_range:6+:1121", "sr:point_range:6+:1122", "sr:point_range:6+:1123", "sr:point_range:6+:1124"),
         "range", None),
        ("soccer", 549, {}, (1746, 1747, 1748, 1749, 1805), "home_range", None),
        ("soccer", 550, {}, (1746, 1747, 1748, 1749, 1805), "away_range", None),
        # Basketball
        ("basketball", 219, {}, (4, 5), "h2h", {4: "home", 5: "away"}),
        ("basketball", 223, {"hcp": "-1.5"}, (1714, 1715), "pts_ah_-1.5", None),
        ("basketball", 225, {"total": "231.5"}, (12, 13), "pts_totals_231.5", None),
        ("basketball", 227, {"total": "114.5"}, (12, 13), "home_pts_totals_114.5", None),
        ("basketball", 228, {"total": "116.5"}, (12, 13), "away_pts_totals_116.5", None),
        ("basketball", 290, {"variant": "sr:winning_margin_no_draw:11+"},
         ("sr:winning_margin_no_draw:11+:137", "sr:winning_margin_no_draw:11+:138",
          "sr:winning_margin_no_draw:11+:139", "sr:winning_margin_no_draw:11+:140",
          "sr:winning_margin_no_draw:11+:141", "sr:winning_margin_no_draw:11+:142"), "pts_margin", None),
        ("basketball", 37, {"total": "233.5"}, (794, 796, 798, 800, 802, 804),
         "x:h2h_regtime&rt_pts_totals_233.5", None),
        ("basketball", 47, {}, (418, 420, 422, 424, 426, 428, 430, 432, 434), "x:1h_h2h&h2h_regtime", None),
        ("basketball", 1177, {"total": "114.5"}, (794, 796, 798, 800, 802, 804),
         "x:1h_h2h&1h_pts_totals_114.5", None),
        ("basketball", 1175, {"total": "57.5"}, (794, 796, 798, 800, 802, 804),
         "x:q1_h2h&q1_pts_totals_57.5", None),
        ("basketball", 60, {}, (1, 2, 3), "1h_h2h", None),
        ("basketball", 64, {}, (4, 5), "1h_dnb", None),
        ("basketball", 66, {"hcp": "-0.5"}, (1714, 1715), "1h_pts_ah_-0.5", None),
        ("basketball", 68, {"total": "113.5"}, (12, 13), "1h_pts_totals_113.5", None),
        ("basketball", 69, {"total": "55.5"}, (12, 13), "home_1h_pts_totals_55.5", None),
        ("basketball", 70, {"total": "56.5"}, (12, 13), "away_1h_pts_totals_56.5", None),
        ("basketball", 235, {"quarternr": "1"}, (1, 2, 3), "q1_h2h", None),
        ("basketball", 235, {"quarternr": "3"}, (1, 2, 3), "q3_h2h", None),
        ("basketball", 302, {"quarternr": "2"}, (4, 5), "q2_dnb", None),
        ("basketball", 303, {"quarternr": "1", "hcp": "0.5"}, (1714, 1715), "q1_pts_ah_+0.5", None),
        ("basketball", 236, {"quarternr": "3", "total": "57.5"}, (12, 13), "q3_pts_totals_57.5", None),
        ("basketball", 756, {"quarternr": "1", "total": "28.5"}, (12, 13), "home_q1_pts_totals_28.5", None),
        ("basketball", 757, {"quarternr": "2", "total": "29.5"}, (12, 13), "away_q2_pts_totals_29.5", None),
        # Handball
        ("handball", 1, {}, (1, 2, 3), "h2h_regtime", None),
        ("handball", 10, {}, (9, 10, 11), "dc", None),
        ("handball", 15, {"variant": "sr:winning_margin:11+"},
         ("sr:winning_margin:11+:123", "sr:winning_margin:11+:124", "sr:winning_margin:11+:125",
          "sr:winning_margin:11+:126", "sr:winning_margin:11+:127", "sr:winning_margin:11+:128",
          "sr:winning_margin:11+:129"), "rt_margin", None),
        ("handball", 16, {"hcp": "-0.5"}, (1714, 1715), "rt_ah_-0.5", None),
        ("handball", 18, {"total": "59.5"}, (12, 13), "rt_totals_59.5", None),
        ("handball", 19, {"total": "29.5"}, (12, 13), "home_rt_totals_29.5", None),
        ("handball", 20, {"total": "29.5"}, (12, 13), "away_rt_totals_29.5", None),
        ("handball", 37, {"total": "59.5"}, (794, 796, 798, 800, 802, 804), "x:h2h_regtime&rt_totals_59.5", None),
        ("handball", 60, {}, (1, 2, 3), "1h_h2h", None),
        ("handball", 63, {}, (9, 10, 11), "1h_dc", None),
        ("handball", 64, {}, (4, 5), "1h_dnb", None),
        ("handball", 66, {"hcp": "-0.5"}, (1714, 1715), "1h_ah_-0.5", None),
        ("handball", 68, {"total": "29.5"}, (12, 13), "1h_totals_29.5", None),
        ("handball", 83, {}, (1, 2, 3), "2h_h2h", None),
        # Ice Hockey
        ("icehockey", 10, {}, (9, 10, 11), "dc", None),
        ("icehockey", 29, {}, (74, 76), "rt_btts", None),
        ("icehockey", 37, {"total": "5.5"}, (794, 796, 798, 800, 802, 804), "x:h2h_regtime&rt_totals_5.5", None),
        ("icehockey", 443, {"periodnr": "1"}, (1, 2, 3), "p1_h2h", None),
        ("icehockey", 443, {"periodnr": "3"}, (1, 2, 3), "p3_h2h", None),
        ("icehockey", 446, {"periodnr": "2", "total": "1.5"}, (12, 13), "p2_totals_1.5", None),
        # Esports
        ("esports", 1, {"variant": "way:two", "way": "two"}, (1, 2), "h2h", {1: "home", 2: "away"}),
    ]
    for sport, tpl, spec, outs, want_key, want_roles in exact_cases:
        sem, roles, note = mapping.classify(sport, tpl, spec, outs)
        assert note is None and sem is not None, (sport, tpl, spec, note)
        assert not sem.problems(), (sport, tpl, sem.problems())
        key, why = engine_market(sport, sem)
        assert why is None and key == want_key, (sport, tpl, spec, key, want_key, why)
        assert all(sem.role_ok(r) for r in roles.values()), (sport, tpl, roles)
        if want_roles is not None:
            assert roles == want_roles, (sport, tpl, roles, want_roles)
        if sem.family == "combo":
            assert set(roles.values()) == set(combo_outcomes(key)), (sport, tpl, key, roles)

    # Negatívne zábrany: nejednoznačné / neoverené trhy MUSIA zostať neklasifikované
    for sport, tpl, spec, outs in (
        ("soccer", 1601, {"xup": "1"}, (1, 2, 3)),                          # skorá výplata 1up/2up
        ("soccer", 14, {"hcp": "0:0"}, (1711, 1712, 1713)),                 # nulový EH
        ("soccer", 14, {"hcp": "0.5"}, (1711, 1712, 1713)),                 # neplatný tvar EH
        ("soccer", 36, {"total": "1.5"}, (90, 92, 94, 96)),                 # nemožná bunka under+yes
        ("soccer", 15, {"variant": "sr:winning_margin:3+"},
         ("sr:winning_margin:3+:113", "sr:winning_margin:3+:114")),         # chýba overené Draw ID
        ("basketball", 83, {}, (1, 2, 3)),                                  # 2H v basketbale (OT nejednoznačnosť)
        ("basketball", 235, {"quarternr": "4"}, (1, 2, 3)),                 # Q4 v basketbale (OT nejednoznačnosť)
        ("basketball", 236, {"quarternr": "4", "total": "57.5"}, (12, 13)),
        ("basketball", 292, {"total": "221.5"}, (973, 974, 975, 976)),      # 2-way Winner & Total
        ("basketball", 290, {"variant": "sr:winning_margin_no_draw:26+"},
         ("sr:winning_margin_no_draw:11+:137",)),                           # iný variant
        ("icehockey", 443, {"periodnr": "4"}, (1, 2, 3)),                   # neplatná tretina
        ("esports", 1, {"variant": "way:three", "way": "three"}, (1, 2, 3)),  # 3-way esport
    ):
        sem, roles, note = mapping.classify(sport, tpl, spec, outs)
        assert sem is None and not roles and note is not None, (sport, tpl, spec, sem, note)


def test_oddeven_and_esports_maps_wave2b():
    """Wave 2B: ODD_EVEN (futbal/basketbal/hádzaná/hokej) + esporty map1..5 a maps totals/AH/oddeven;
    kontrola presnej polarity výberov (70=odd/72=even, 4=under/5=over, 60=odd/61=even), zamietnutie
    basketbalu 2H/Q4, volejbalu 26, 3-way mapy, celých/štvrťových čiar a kolových/kill rekvizít,
    E2E arbitráž + settlement_tiers completed='unverified'."""
    from dataclasses import replace as _replace
    from ...ingestion.contract import Batch, Health, SNAPSHOT
    from ...ingestion.store import APPLIED
    from ...settlement_tiers import settlement_tiers

    # 1. Pozitívne prípady: presný kľúč + presné roly (žiadne prevrátenie polarity!)
    oe_roles = {70: "odd", 72: "even"}
    cases = [
        # Futbal odd/even (26/27/28/74/94)
        ("soccer", 26, {}, (70, 72), "oddeven", oe_roles),
        ("soccer", 27, {}, (70, 72), "home_oddeven", oe_roles),
        ("soccer", 28, {}, (70, 72), "away_oddeven", oe_roles),
        ("soccer", 74, {}, (70, 72), "1h_oddeven", oe_roles),
        ("soccer", 94, {}, (70, 72), "2h_oddeven", oe_roles),
        # Basketbal odd/even (229 OT, 74 1H, 304 Q1..Q3; bez 2H=94 a Q4)
        ("basketball", 229, {}, (70, 72), "pts_oddeven", oe_roles),
        ("basketball", 74, {}, (70, 72), "1h_pts_oddeven", oe_roles),
        ("basketball", 304, {"quarternr": "1"}, (70, 72), "q1_pts_oddeven", oe_roles),
        ("basketball", 304, {"quarternr": "2"}, (70, 72), "q2_pts_oddeven", oe_roles),
        ("basketball", 304, {"quarternr": "3"}, (70, 72), "q3_pts_oddeven", oe_roles),
        # Hádzaná odd/even (26/74)
        ("handball", 26, {}, (70, 72), "rt_oddeven", oe_roles),
        ("handball", 74, {}, (70, 72), "1h_oddeven", oe_roles),
        # Hokej odd/even (419 OT, 462 P1..P3)
        ("icehockey", 419, {}, (70, 72), "oddeven", oe_roles),
        ("icehockey", 462, {"periodnr": "1"}, (70, 72), "p1_oddeven", oe_roles),
        ("icehockey", 462, {"periodnr": "2"}, (70, 72), "p2_oddeven", oe_roles),
        ("icehockey", 462, {"periodnr": "3"}, (70, 72), "p3_oddeven", oe_roles),
        # Esporty (2=Map Handicap, 3=Total Maps, 6=Map N Winner 2-way, 101=Total Maps Odd/Even)
        ("esports", 2, {"handicap": "-1.5"}, (1, 2), "maps_ah_-1.5", {1: "home", 2: "away"}),
        ("esports", 2, {"handicap": "1.5"}, (1, 2), "maps_ah_+1.5", {1: "home", 2: "away"}),
        ("esports", 3, {"threshold": "2.5"}, (4, 5), "maps_totals_2.5", {4: "under", 5: "over"}),
        ("esports", 3, {"threshold": "3.5"}, (4, 5), "maps_totals_3.5", {4: "under", 5: "over"}),
        ("esports", 101, {}, (60, 61), "maps_oddeven", {60: "odd", 61: "even"}),
        *(("esports", 6, {"map": str(n), "variant": "way:two", "way": "two"}, (1, 2),
           f"map{n}_h2h", {1: "home", 2: "away"}) for n in range(1, 6)),
    ]
    for sport, tpl, spec, outs, want_key, want_roles in cases:
        sem, roles, note = mapping.classify(sport, tpl, spec, outs)
        assert note is None and sem is not None and not sem.problems(), (sport, tpl, spec, note)
        assert engine_market(sport, sem) == (want_key, None), (sport, tpl, spec, engine_market(sport, sem))
        assert roles == want_roles, (sport, tpl, roles, want_roles)
        # settlement_tiers MUST stay completed='unverified' for all new odd_even & esports maps
        legs = [
            {"bookmaker": "Stake", "outcome": r, "type_id": str(tpl), "market_name": want_key,
             "selection_name": r, "semantics": sem, "home": "HOTU", "away": "9INE"}
            for r in want_roles.values()
        ]
        legs[1]["bookmaker"] = "FortunaSK"
        assert settlement_tiers(sport, want_key, legs)["completed"] == "unverified", (sport, want_key)

    # 2. Negatívne zábrany: nejednoznačné / neoverené / kolové & kill rekvizity MUSIA zostať raw
    neg_cases = [
        ("basketball", 94, {}, (70, 72)),                                        # 2H basketbal (OT neisté)
        ("basketball", 304, {"quarternr": "4"}, (70, 72)),                       # Q4 basketbal (OT neisté)
        ("volleyball", 26, {}, (70, 72)),                                        # nejednoznačné body vs sety
        ("icehockey", 462, {"periodnr": "4"}, (70, 72)),                         # neplatná tretina
        ("soccer", 26, {}, (70,)),                                               # neúplný Pár/Nepár
        ("soccer", 26, {"extra": "1"}, (70, 72)),                                # neznámy špecifikátor
        ("esports", 6, {"map": "1", "variant": "way:three", "way": "three"}, (1, 2, 3)),  # 3-way mapa s remízou!
        ("esports", 6, {"map": "6", "variant": "way:two", "way": "two"}, (1, 2)),          # mapa mimo 1..5
        ("esports", 2, {"handicap": "-1"}, (1, 2)),                              # celá čiara (push)
        ("esports", 2, {"handicap": "-1.25"}, (1, 2)),                           # štvrťová čiara
        ("esports", 3, {"threshold": "2"}, (4, 5)),                              # celá čiara (push)
        ("esports", 3, {"threshold": "2.25"}, (4, 5)),                           # štvrťová čiara
        ("esports", 3, {"threshold": "-2.5"}, (4, 5)),                           # záporný total
        ("esports", 3, {"threshold": "2.5"}, (12, 13)),                          # zlé Betradar outcome IDs
        ("esports", 101, {}, (70, 72)),                                          # zlé Betradar outcome IDs
        # CS kolové / kill / pištoľkové / OT / combo / presné skóre rekvizity zo živých vzoriek:
        ("esports", 4, {"best_of": "3", "variant": "best_of:3"}, (8, 10, 11, 12)),
        ("esports", 7, {"map": "1", "round": "1"}, (1, 2)),
        ("esports", 10, {"map": "1", "order": "1", "round": "1"}, (1, 2)),
        ("esports", 11, {"handicap": "-2.5", "map": "1"}, (1, 2)),
        ("esports", 24, {"map": "1", "threshold": "17.5"}, (4, 5)),
        ("esports", 25, {"map": "1"}, (60, 61)),
        ("esports", 28, {"map": "1"}, (6, 7)),
        ("esports", 37, {"side": "away"}, (6, 7)),
        ("esports", 105, {"map": "1"}, (73, 158, 159, 160)),
        ("esports", 119, {"map": "1", "threshold": "17.5"}, (154, 155, 156, 157)),
        ("esports", 122, {"map": "1"}, (73, 158, 159, 160)),
        ("esports", 126, {"map": "1", "side": "away", "threshold": "10.5"}, (4, 5)),
        ("esports", 128, {"map": "1"}, (210, 211, 212, 213, 215, 216, 217, 218)),
        ("esports", 136, {"handicap": "-10.5"}, (1, 2)),
        ("esports", 156, {"threshold": "40.5"}, (4, 5)),
        ("esports", 197, {"map": "1", "round": "13", "threshold": "6.5"}, (4, 5)),
        ("esports", 198, {"map": "1", "round": "13", "side": "away", "threshold": "1.5"}, (4, 5)),
        ("esports", 199, {"handicap": "-0.5", "map": "1", "round": "1"}, (1, 2)),
        ("esports", 217, {"map": "1"}, (6, 7)),
    ]
    for sport, tpl, spec, outs in neg_cases:
        sem, roles, note = mapping.classify(sport, tpl, spec, outs)
        assert sem is None and not roles and note is not None, (sport, tpl, spec, sem, note)

    # 3. E2E counter-strike fixture cez fixture_header + fixture_markets + OddsStore + bridge + surebets
    # Vrátane nekolízie 2-way vs 3-way tpl=6 na tej istej mape a viacčiarového tpl=2/3!
    now = time.time()
    tour = {"id": "cs-tour-1", "name": "ESL Challenger", "category": {"name": "International"}}
    cs_row = {
        "id": "cs-fx-1", "slug": "hotu-vs-9ine", "name": "HOTU vs 9INE", "status": "active",
        "start": int((now + 7200) * 1000),
        "data": {"__typename": "SportFixtureDataMatch", "isOutright": False,
                 "teams": [{"name": "HOTU", "qualifier": "home"}, {"name": "9INE", "qualifier": "away"}]},
        "group": [
            {"name": "main", "templates": [
                {"extId": 1, "name": "Match Winner - {way}way", "markets": [
                    {"extId": 1, "status": "active", "specifiers": "variant=way:two|way=two", "outcomes": [
                        {"extId": 1, "name": "HOTU", "odds": 1.28, "active": True},
                        {"extId": 2, "name": "9INE", "odds": 3.30, "active": True},
                    ]},
                ]},
                {"extId": 2, "name": "Map Handicap", "markets": [
                    {"extId": 2, "status": "active", "specifiers": "handicap=-1.5", "outcomes": [
                        {"extId": 1, "name": "HOTU (-1.5)", "odds": 2.05, "active": True},
                        {"extId": 2, "name": "9INE (1.5)", "odds": 1.75, "active": True},
                    ]},
                    {"extId": 2, "status": "active", "specifiers": "handicap=1.5", "outcomes": [
                        {"extId": 1, "name": "HOTU (1.5)", "odds": 1.15, "active": True},
                        {"extId": 2, "name": "9INE (-1.5)", "odds": 5.20, "active": True},
                    ]},
                ]},
                {"extId": 3, "name": "Total Maps", "markets": [
                    {"extId": 3, "status": "active", "specifiers": "threshold=2.5", "outcomes": [
                        {"extId": 4, "name": "Under 2.5", "odds": 1.65, "active": True},
                        {"extId": 5, "name": "Over 2.5", "odds": 2.10, "active": True},
                    ]},
                ]},
                {"extId": 6, "name": "Map {map} Winner - {way}way", "markets": [
                    {"extId": 6, "status": "active", "specifiers": "map=1|variant=way:two|way=two", "outcomes": [
                        {"extId": 1, "name": "HOTU", "odds": 1.45, "active": True},
                        {"extId": 2, "name": "9INE", "odds": 2.65, "active": True},
                    ]},
                    {"extId": 6, "status": "active", "specifiers": "map=1|variant=way:three|way=three", "outcomes": [
                        {"extId": 1, "name": "HOTU", "odds": 1.60, "active": True},
                        {"extId": 3, "name": "Draw", "odds": 8.00, "active": True},
                        {"extId": 2, "name": "9INE", "odds": 3.00, "active": True},
                    ]},
                ]},
                {"extId": 101, "name": "Total Maps Odd/Even", "markets": [
                    {"extId": 101, "status": "active", "specifiers": "", "outcomes": [
                        {"extId": 60, "name": "Odd", "odds": 2.10, "active": True},
                        {"extId": 61, "name": "Even", "odds": 1.65, "active": True},
                    ]},
                ]},
                {"extId": 24, "name": "Map {map} - Total Rounds", "markets": [
                    {"extId": 24, "status": "active", "specifiers": "map=1|threshold=21.5", "outcomes": [
                        {"extId": 4, "name": "Under 21.5", "odds": 1.90, "active": True},
                        {"extId": 5, "name": "Over 21.5", "odds": 1.90, "active": True},
                    ]},
                ]},
            ]},
        ],
    }
    hdr = mapping.fixture_header("cs-fx-1", "counter-strike", "int/esl", cs_row, tournament=tour,
                                 confirmed_at=now, max_age=300.0, transport="cdp:graphql")
    mkts = mapping.fixture_markets("cs-fx-1", hdr.sport, cs_row, confirmed_at=now, observed_at=now,
                                   transport="cdp:graphql", max_age=300.0)
    fx = _replace(hdr, markets=mkts)
    assert fx.sport == "esports" and fx.extra["esport_game"] == "cs"
    store = OddsStore(clock=lambda: now)
    assert store.apply(Batch(INFO.bookmaker, "prematch-cdp", "e1", 1, SNAPSHOT, now,
                             Health(True, "ok", (), 60.0), fixtures=(fx,))).status == APPLIED
    prices = testkit.prices(store, INFO.bookmaker, False, now)["cs-fx-1"]
    assert prices == {
        "h2h": {"home": 1.28, "away": 3.30},
        "maps_ah_-1.5": {"home": 2.05, "away": 1.75},
        "maps_ah_+1.5": {"home": 1.15, "away": 5.20},
        "maps_totals_2.5": {"under": 1.65, "over": 2.10},
        "map1_h2h": {"home": 1.45, "away": 2.65},
        "maps_oddeven": {"odd": 2.10, "even": 1.65},
    }, prices
    ev = bridge.export(store, INFO.bookmaker, False, now)[0][0]
    assert ev.esport_game == "cs"
    for key, r_out in (
        ("maps_ah_-1.5", {"away": 2.50}),
        ("maps_totals_2.5", {"under": 2.30}),
        ("map1_h2h", {"home": 2.00}),
        ("maps_oddeven", {"even": 2.30}),
    ):
        riv = testkit.rival(ev, "Rival", {key: r_out}, updated=now)
        riv.esport_game = ev.esport_game
        found = testkit.surebets([ev], [riv])
        assert any(sb.market == key for sb in found), (key, found)
    # Negatívna pasca: map1 nesmie párovať s map2; maps_totals nesmie s goals totals; maps_oddeven nesmie s goals oddeven
    riv_trap = testkit.rival(ev, "Rival", {
        "map2_h2h": {"home": 9.0, "away": 9.0},
        "totals_2.5": {"over": 9.0, "under": 9.0},
        "oddeven": {"odd": 9.0, "even": 9.0},
    }, updated=now)
    riv_trap.esport_game = "cs"
    assert not testkit.surebets([ev], [riv_trap])
    # Izolácia znamienka: Stake má len maps_ah_-1.5, rival má iba maps_ah_+1.5 (nesmú sa spárovať)
    cs_ah_only = {
        **cs_row,
        "group": [{"name": "main", "templates": [
            {"extId": 2, "name": "Map Handicap", "markets": [
                {"extId": 2, "status": "active", "specifiers": "handicap=-1.5", "outcomes": [
                    {"extId": 1, "name": "HOTU (-1.5)", "odds": 2.05, "active": True},
                    {"extId": 2, "name": "9INE (1.5)", "odds": 1.75, "active": True},
                ]},
            ]},
        ]}],
    }
    fx_ah = _replace(hdr, markets=mapping.fixture_markets(
        "cs-fx-1", hdr.sport, cs_ah_only, confirmed_at=now, observed_at=now,
        transport="cdp:graphql", max_age=300.0))
    store_ah = OddsStore(clock=lambda: now)
    assert store_ah.apply(Batch(INFO.bookmaker, "prematch-cdp", "e1b", 1, SNAPSHOT, now,
                                Health(True, "ok", (), 60.0), fixtures=(fx_ah,))).status == APPLIED
    ev_ah = bridge.export(store_ah, INFO.bookmaker, False, now)[0][0]
    # Izolácia znamienka: Stake maps_ah_-1.5 (home >= +2) + rival maps_ah_+1.5 away (<= -2) necháva medzeru -> žiadna arbitráž
    riv_inv = testkit.rival(ev_ah, "Rival", {"maps_ah_+1.5": {"away": 9.0}}, updated=now)
    riv_inv.esport_game = "cs"
    assert not testkit.surebets([ev_ah], [riv_inv])

    # 4. E2E futbalový odd/even (26) arbitráž + izolácia od 1h_oddeven a corners_oddeven
    soc_row = {
        "id": "soc-oe-1", "slug": "alpha-vs-beta", "name": "Alpha FC vs Beta FC", "status": "active",
        "start": int((now + 7200) * 1000),
        "data": {"__typename": "SportFixtureDataMatch", "isOutright": False,
                 "teams": [{"name": "Alpha FC", "qualifier": "home"}, {"name": "Beta FC", "qualifier": "away"}]},
        "group": [{"name": "main", "templates": [
            {"extId": 26, "name": "Odd/Even", "markets": [
                {"extId": 26, "status": "active", "specifiers": "", "outcomes": [
                    {"extId": 70, "name": "Odd", "odds": 1.95, "active": True},
                    {"extId": 72, "name": "Even", "odds": 1.85, "active": True},
                ]},
            ]},
        ]}],
    }
    soc_hdr = mapping.fixture_header("soc-oe-1", "soccer", "eng/pl", soc_row, tournament=tour,
                                     confirmed_at=now, max_age=300.0, transport="cdp:graphql")
    soc_fx = _replace(soc_hdr, markets=mapping.fixture_markets(
        "soc-oe-1", soc_hdr.sport, soc_row, confirmed_at=now, observed_at=now,
        transport="cdp:graphql", max_age=300.0))
    store_soc = OddsStore(clock=lambda: now)
    assert store_soc.apply(Batch(INFO.bookmaker, "prematch-cdp", "e2", 1, SNAPSHOT, now,
                                 Health(True, "ok", (), 60.0), fixtures=(soc_fx,))).status == APPLIED
    ev_soc = bridge.export(store_soc, INFO.bookmaker, False, now)[0][0]
    assert testkit.prices(store_soc, INFO.bookmaker, False, now)["soc-oe-1"] == {
        "oddeven": {"odd": 1.95, "even": 1.85},
    }
    assert any(sb.market == "oddeven" for sb in testkit.surebets(
        [ev_soc], [testkit.rival(ev_soc, "Rival", {"oddeven": {"even": 2.40}}, updated=now)]))
    assert not testkit.surebets(
        [ev_soc], [testkit.rival(ev_soc, "Rival", {"1h_oddeven": {"odd": 5.0, "even": 5.0},
                                                   "corners_oddeven": {"odd": 5.0, "even": 5.0}}, updated=now)])


# ------------------------------------------------------------- hlavička PREMATCH: šport a čas štartu
KICKOFF = 1795542300.0              # 2026-11-24T17:45:00Z, tvar z fixtures/prematch.json
HDR_ID = "47000001"


def _header(sport: str, *, start_time: str | None = None, outright: bool = False) -> Fixture:
    """Hlavička priamo z `mapping.fixture_header` – minimálny natívny riadok zberača bez odovzdávok."""
    data: dict = {"__typename": "SportFixtureDataMatch", "isOutright": outright,
                  "teams": [{"name": "Alpha FC", "qualifier": "home"},
                            {"name": "Beta FC", "qualifier": "away"}]}
    if start_time is not None:
        data["startTime"] = start_time
    row = {"id": HDR_ID, "slug": "alpha-fc-beta-fc", "name": "Alpha FC vs Beta FC", "status": "active",
           "data": data}
    return mapping.fixture_header(HDR_ID, sport, "england/premier-league", row, tournament=None,
                                  confirmed_at=0.0, max_age=300.0, transport="cdp:graphql")


def test_header_sport_aliases_share_the_scanner_namespace():
    """Doložený slug športu -> presne hodnota scannera + natívny `sport_raw`; oba aliasy sú v jednom
    menovom priestore `semantics.SPORTS`, bez ktorého arbitráž zápas nevyhodnotí. Iteruje tabuľky
    (legitímne rozšírenie test nerozbije), nepinnuje hardkódovanú množinu slugov."""
    assert set(mapping.SPORTS.values()) | {"esports"} <= set(semantics.SPORTS)
    assert not set(mapping.SPORTS) & set(mapping.ESPORT_GAMES)       # slug nemá dva výklady
    for slug, expected in mapping.SPORTS.items():
        fx = _header(slug)
        assert (fx.sport, fx.sport_raw) == (expected, slug)
        assert "esport_game" not in fx.extra


def test_header_esport_slug_carries_the_canonical_title():
    """Esportový slug -> `sport="esports"` + kanonický titul v `extra["esport_game"]`; titul musí prejsť
    `identity.esport_game` bez premenovania – alias namiesto titulu by esporty prestal párovať."""
    for slug, game in mapping.ESPORT_GAMES.items():
        fx = _header(slug)
        assert (fx.sport, fx.sport_raw, fx.extra.get("esport_game")) == ("esports", slug, game)
        assert esport_game("", fx.extra) == game


def test_header_unknown_sport_slug_keeps_the_whole_header_raw():
    """Úplne nemapovaný slug (`golf`): `sport=None`, ale zber sa nezužuje – id, účastníci, štart aj súťaž
    zostávajú. Trhy sa netvrdia: hlavička ich neplní (`fixture_markets` je samostatné volanie), takže
    `markets == ()` by bola vakuová asercia."""
    fx = _header("golf", start_time="2026-11-24T17:45:00.000Z")
    assert (fx.sport, fx.sport_raw) == (None, "golf")
    assert fx.id == HDR_ID
    assert (fx.home, fx.away) == ("Alpha FC", "Beta FC")
    assert fx.start == KICKOFF
    assert fx.competition == "england/premier-league"
    assert "esport_game" not in fx.extra


def test_header_outright_never_carries_a_scanner_sport():
    """Outright (víťaz turnaja, nie zápas) nemá šport scannera ani pri doloženom slugu, inak by vošiel do
    párovania zápasov. Ten istý slug bez outright šport má – kontrola, že `None` spôsobuje outright."""
    for slug in ("soccer", "counter-strike"):
        assert _header(slug).sport is not None
        fx = _header(slug, outright=True)
        assert fx.sport is None, slug
        assert fx.sport_raw == slug
        assert fx.extra["outright"] is True


def test_header_kickoff_text_forms_resolve_to_one_instant():
    """Živá cesta nesie len `data.startTime` (zberač `stake.mjs` `trimFixture`; číselné `start` negeneruje):
    ISO s `Z` vrátane repo tvaru `.000Z`, ISO s offsetom aj RFC-822 `" GMT"` = ten istý okamih v sekundách."""
    for raw in ("2026-11-24T17:45:00.000Z",         # tvar z fixtures/prematch.json (zberač aj repo)
                "2026-11-24T17:45:00Z",
                "2026-11-24T17:45:00+00:00",
                "2026-11-24T19:45:00+02:00",
                "2026-11-24T12:45:00-05:00",
                "Tue, 24 Nov 2026 17:45:00 GMT"):
        assert _header("soccer", start_time=raw).start == KICKOFF, raw


def test_header_kickoff_without_offset_stays_unknown():
    """Bez offsetu niet dôkazu o tz: naivný ISO, prázdny aj nezmyselný text -> `None`. Žiadne domýšľanie
    lokálneho času a žiadna nula – chýbajúci čas nesmie vyzerať ako dávno odohraný zápas."""
    for raw in ("2026-11-24T17:45:00", "", "neznámy čas", "24.11.2026 17:45"):
        assert _header("soccer", start_time=raw).start is None, raw
    assert _header("soccer").start is None


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
