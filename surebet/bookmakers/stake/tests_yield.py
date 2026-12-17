"""Offline regression tests for Stake yield, stale-market pruning, caching, pump-churn avoidance,
and R17b generation-fencing preservation (without modifying AG-MARKETS-owned `stake/tests.py`)."""
from __future__ import annotations

import copy
import json
import subprocess
from dataclasses import replace
from pathlib import Path

from ...ingestion import testkit
from ...ingestion.contract import Market, Selection
from ...ingestion.store import OddsStore
from . import INFO, cdp_source, mapping
from .cdp_source import SOURCE, CaptureSource, _REVIEW_REFRESH_SEC
from .tests import AB, DETAIL_AT, FULL_AT, _feed, _fixtures, _full_rows, _item, items


def _clone_full_with_markets(keep_ext_ids: set[int] | None, *, started_at: float, captured_at: float) -> dict:
    item = copy.deepcopy(_item(light=False, detail=False, fid=AB))
    item["started_at"] = started_at
    item["captured_at"] = captured_at
    for row in item["data"]["fx"]:
        if str(row.get("id")) != AB:
            continue
        if keep_ext_ids is None:
            row["group"] = []
            continue
        for g in row.get("group") or []:
            for t in g.get("templates") or []:
                t["markets"] = [m for m in (t.get("markets") or []) if m.get("extId") in keep_ext_ids]
    return item


def _list_uploads(rows):
    """Skutočný pass vrátane trimFixture; nahradená len GraphQL odpoveď a prenos obálky."""
    script = """
        import {readFileSync} from 'node:fs';
        import {StakeCollector} from './tools/bet365-cdp/stake.mjs';
        const uploads = [];
        let now = Number(process.argv[1]);
        const c = new StakeCollector({now: () => now, plan: () => ({at: now, disabled: []}),
          load: () => ({}), upload: async x => uploads.push({...x, host: new URL(x.url).hostname})});
        const key = 'soccer|uk/epl';
        c.tours.set(key, {sport: 'soccer', category: 'uk', tournament: 'epl', fixtureCount: 1});
        for (const row of JSON.parse(readFileSync(0, 'utf8'))) {
          c.gql = async () => ({slugTournament: {fixtureList: [row]}});
          await c.pass(key);
          now += 5;
        }
        console.log(JSON.stringify(uploads));
    """
    raw = subprocess.check_output(["node", "--input-type=module", "-e", script, str(FULL_AT)],
                                  cwd=Path(__file__).resolve().parents[3], input=json.dumps(rows),
                                  text=True, timeout=10)
    uploads = json.loads(raw)
    assert len(uploads) == len(rows)
    return uploads


def _stored(*uploads):
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)
    for upload in uploads:
        now = upload["captured_at"]
        _feed(src, upload)
        testkit.pump(src, store)
        view, = store.sources(INFO.bookmaker, now)
        fx, = view.fixtures
        assert fx.id == AB
        yield fx, testkit.prices(store, INFO.bookmaker, False, now).get(AB, {})


def test_partial_list_through_js_and_store():
    row = _full_rows(AB)
    row.update(provider="betradar", extId="sr:match:12345", group=row["group"][:1])
    row["group"][0]["templates"] = row["group"][0]["templates"][:1]
    cases = {}
    for key in ("group", "templates", "markets"):
        for fault in ("missing", "null", "wrong_type"):
            bad = copy.deepcopy(row)
            group = bad["group"][0]
            parent = {"group": bad, "templates": group, "markets": group["templates"][0]}[key]
            del parent[key]
            if fault != "missing":
                parent[key] = None if fault == "null" else {}
            cases[key, fault] = bad
    first, *partial, empty = _list_uploads([row, *cases.values(), dict(row, group=[])])
    for case, item in zip(cases, partial, strict=True):
        (before, p0), (after, p1), (removed, p2) = _stored(first, item, empty)
        assert p0["h2h"] and before.markets[0].confirmed_at == FULL_AT
        assert after.refs == before.refs and after.markets == before.markets and p1 == p0, case
        assert after.confirmed_at == item["started_at"] and not after.identity_conflict
        assert not removed.markets and not p2
    late = FULL_AT + before.max_age + 1
    _, (expired, prices) = _stored(first, dict(partial[1], started_at=late, captured_at=late))
    assert expired.markets == before.markets and not prices
    conflict, = _list_uploads([dict(row, group=None, extId="sr:match:12346")])
    _, (held, prices) = _stored(first, dict(conflict, started_at=FULL_AT + 5, captured_at=FULL_AT + 5))
    assert held.identity_conflict and not held.markets and not prices


def test_partial_list_does_not_hide_suspension_or_reconfirm_missing_outcomes():
    row = _full_rows(AB)
    row["group"] = row["group"][:2]
    for g, tpl in zip(row["group"], (1, 18), strict=True):
        g["templates"] = [t for t in g["templates"] if t["extId"] == tpl]
    damaged = copy.deepcopy(row)
    damaged["group"][1]["templates"][0]["markets"] = None
    changed = damaged["group"][0]["templates"][0]["markets"][0]
    siblings = []
    for state in ("suspended", "deactivated", "active"):
        changed["status"] = state
        if state == "active":
            changed["outcomes"].pop()
        siblings.append(copy.deepcopy(damaged))
    first, *updates, empty = _list_uploads([row, *siblings, dict(row, group=[])])
    for item, status in zip(updates, ("suspended", "closed", "open"), strict=True):
        (before, p0), (after, p1), (removed, p2) = _stored(first, item, empty)
        current, missing = after.markets
        assert current.status == status and current.confirmed_at == item["started_at"]
        assert missing == before.markets[1] and p1["totals_2.5"] == p0["totals_2.5"]
        if status == "open":
            assert [s.id for s in current.selections] == [s.id for s in before.markets[0].selections[:-1]]
        assert "h2h" not in p1
        assert not removed.markets and not p2
    late = dict(updates[-1], captured_at=empty["captured_at"] + 1)
    _, _, (withdrawn, prices) = _stored(first, empty, late)
    assert not withdrawn.markets and not prices


def test_partial_list_cannot_reopen_or_transfer_old_prices():
    row = _full_rows(AB)
    changed = copy.deepcopy(row)
    changed["data"]["teams"][0]["name"] = "Other FC"
    first, suspended, reopened, other = _list_uploads([
        row, dict(row, status="suspended", group=None), dict(row, group=None), dict(changed, group=None)])
    (_, p0), (_, p1), (_, p2) = _stored(first, suspended, reopened)
    assert p0 and not p1 and not p2
    _, (moved, prices) = _stored(first, other)
    assert not moved.markets and not prices


def test_r17b_generation_fencing_invariants_preserved():
    assert cdp_source.REQUIRES_GENERATION is True
    assert cdp_source.GENERATION_FENCED_MARKERS is True


def test_full_pass_prunes_disappeared_markets_prevents_ghosts():
    """Novší úplný Q_FULL prechod (light=False, detail=False, order >= header_key) odreže zmiznuté
    trhy s časom <= order, čím bráni 8.8h duchom aj kolíziám kľúčov."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 100.0)
    full1 = _item(light=False, detail=False, fid=AB)
    _feed(src, full1)
    before = _fixtures(src)[AB]
    assert len(before.markets) == 12
    assert any(m.id.endswith(":mkt88000029") for m in before.markets)

    # Druhý Q_FULL prechod bez trhu 88000029 (BTTS zmizol z ponuky)
    keep = {88000001, 88000016, 88000018}
    full2 = _clone_full_with_markets(keep, started_at=FULL_AT + 30.0, captured_at=FULL_AT + 31.0)
    _feed(src, full2)
    after = _fixtures(src)[AB]
    ids = {m.id.split(":", 1)[1] for m in after.markets}
    assert ids == {"mkt88000001", "mkt88000016:hcp=-0.5", "mkt88000018:total=2.5"}, ids
    assert all(m.confirmed_at == FULL_AT + 30.0 for m in after.markets)

    # Prázdne group=[] v novšom Q_FULL (všetky trhy stiahnuté) vyčistí staré trhy
    empty = _clone_full_with_markets(None, started_at=FULL_AT + 60.0, captured_at=FULL_AT + 61.0)
    _feed(src, empty)
    assert _fixtures(src)[AB].markets == ()

    # Deformované chýbajúce/non-list group nesmie zmazať existujúce trhy
    _feed(src, _clone_full_with_markets({88000001}, started_at=FULL_AT + 70.0, captured_at=FULL_AT + 71.0))
    assert len(_fixtures(src)[AB].markets) == 1
    bad = copy.deepcopy(_item(light=False, detail=False, fid=AB))
    bad["started_at"] = FULL_AT + 80.0
    bad["captured_at"] = FULL_AT + 81.0
    for row in bad["data"]["fx"]:
        if str(row.get("id")) == AB:
            row["group"] = None
    _feed(src, bad)
    assert len(_fixtures(src)[AB].markets) == 1


def test_detail_and_light_passes_never_prune_sibling_markets():
    """detail=True a light=True sú striktne aditívne / hlavičkové a nikdy neodstránia súrodenecké trhy."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 50.0)
    _feed(src, _item(light=False, detail=False, fid=AB))
    assert len(_fixtures(src)[AB].markets) == 12

    detail = copy.deepcopy(_item(light=False, detail=True, fid=AB))
    detail["started_at"] = FULL_AT + 20.0
    detail["captured_at"] = FULL_AT + 21.0
    _feed(src, detail)
    after_detail = _fixtures(src)[AB]
    assert len(after_detail.markets) == 12
    by_id = {m.id.split(":", 1)[1]: m for m in after_detail.markets}
    assert by_id["mkt88000001"].confirmed_at == FULL_AT + 20.0
    assert by_id["mkt88000018:total=2.5"].confirmed_at == 1795500029.5

    light = copy.deepcopy(_item(light=True, fid=AB))
    light["started_at"] = FULL_AT + 40.0
    light["captured_at"] = FULL_AT + 41.0
    _feed(src, light)
    after_light = _fixtures(src)[AB]
    assert len(after_light.markets) == 12
    assert next(m for m in after_light.markets if m.id.endswith(":mkt88000018:total=2.5")).confirmed_at == 1795500029.5


def test_out_of_order_full_pass_never_prunes_or_overwrites_newer_observations():
    """Starší oneskorený Q_FULL (order < header_key) ani Q_FULL starší než timestamp trhu nesmie
    odstrániť alebo prepísať novšie pozorovanie z detailu."""
    src = CaptureSource(clock=lambda: DETAIL_AT + 100.0)
    _feed(src, _item(light=False, detail=False, fid=AB))

    # Detail na T2=FULL_AT+40 pridá nový trh mkt88999999 a aktualizuje mkt88000001
    detail = copy.deepcopy(_item(light=False, detail=True, fid=AB))
    detail["started_at"] = FULL_AT + 40.0
    detail["captured_at"] = FULL_AT + 41.0
    detail_row = detail["data"]["fx"][0]
    extra_market = {
        "extId": 88999999,
        "status": "active",
        "specifiers": "",
        "outcomes": [{"extId": 1, "name": "Alpha FC", "odds": 2.2, "active": True}],
    }
    detail_row["group"][0]["templates"][0]["markets"].append(extra_market)
    _feed(src, detail)
    assert any(m.id.endswith(":mkt88999999") for m in _fixtures(src)[AB].markets)

    # Oneskorený starší Q_FULL na T_old=FULL_AT+20 (< T2) bez mkt88999999 -> nesmie ho odrezať ani prepísať cenu
    stale_full = _clone_full_with_markets({88000001}, started_at=FULL_AT + 20.0, captured_at=FULL_AT + 42.0)
    _feed(src, stale_full)
    (no_change,) = src.collect()
    assert AB not in {f.id for f in no_change.fixtures} and AB not in no_change.removed, (
        "oneskorený Q_FULL nesmie zmeniť AB"
    )
    src.resync(SOURCE)
    mid_fx = _fixtures(src)[AB]
    mid_ids = {m.id.split(":", 1)[1] for m in mid_fx.markets}
    assert "mkt88999999" in mid_ids, "oneskorený Q_FULL nesmie zmazať novší detail trh"
    assert len(mid_ids) == 13, mid_ids
    m1 = next(m for m in mid_fx.markets if m.id.endswith(":mkt88000001"))
    assert m1.confirmed_at == FULL_AT + 40.0
    assert [s.price for s in m1.selections] == [2.15, 3.35, 3.15]

    # Obrana v hĺbke: aj keby mal trh timestamp > order pri rovnakom header_key, m_order <= order ho ochráni
    entry = src._fx[AB]
    newer_m = next(m for m in mid_fx.markets if m.id.endswith(":mkt88999999"))
    entry.markets[newer_m.id] = (FULL_AT + 90.0, replace(newer_m, confirmed_at=FULL_AT + 90.0))
    entry.header_key = FULL_AT + 45.0
    src._mutated()
    full_t50 = _clone_full_with_markets({88000001}, started_at=FULL_AT + 50.0, captured_at=FULL_AT + 51.0)
    _feed(src, full_t50)
    src.resync(SOURCE)
    ids_t50 = {m.id.split(":", 1)[1] for m in _fixtures(src)[AB].markets}
    assert "mkt88999999" in ids_t50, "trh s m_order (90) > order (50) musí prežiť"
    assert "mkt88000018:total=2.5" not in ids_t50, "starší neprítomný trh (29.5 <= 50) sa odreže"

    # Novší Q_FULL na T=FULL_AT+95 (>= 90) bez mkt88999999 ho už čisto odreže
    full_t95 = _clone_full_with_markets({88000001}, started_at=FULL_AT + 95.0, captured_at=FULL_AT + 96.0)
    _feed(src, full_t95)
    src.resync(SOURCE)
    assert {m.id.split(":", 1)[1] for m in _fixtures(src)[AB].markets} == {"mkt88000001"}


def test_market_review_evidence_cached_for_30s_ttl():
    """status() kešuje market_review_evidence na 30 s (a bez mutácií neobnovuje ani po 30 s)."""
    now = [DETAIL_AT]
    src = CaptureSource(clock=lambda: now[0])
    calls = 0
    orig = mapping.market_review_evidence

    def counted(fixtures, *, limit=40):
        nonlocal calls
        calls += 1
        return orig(fixtures, limit=limit)

    mapping.market_review_evidence = counted
    try:
        # Studený štart: prázdny stav -> neskorší príchod dát musí okamžite prepočítať
        empty_st = src.status()
        assert empty_st["market_review"] == []
        assert calls == 1

        _feed(src, *items())
        st1 = src.status()
        assert st1["market_review"], "prechod z prázdneho na obsadený stav musí prepočítať okamžite"
        assert calls == 2

        # Zmena v dátach počas 30 s okna: stále cache hit (žiadny full-catalog scan)
        detail = copy.deepcopy(_item(light=False, detail=True, fid=AB))
        detail["started_at"] = DETAIL_AT + 5.0
        detail["captured_at"] = DETAIL_AT + 6.0
        _feed(src, detail)
        now[0] = DETAIL_AT + 10.0
        st2 = src.status()
        assert calls == 2
        assert st2["market_review"] == st1["market_review"]

        # Mutácia vráteného zoznamu nesmie pokaziť internú cache
        st2["market_review"].clear()
        now[0] = DETAIL_AT + _REVIEW_REFRESH_SEC - 1.0
        st3 = src.status()
        assert calls == 2 and len(st3["market_review"]) == len(st1["market_review"])

        # Po uplynutí 30 s TTL s mutáciami sa prepočíta raz
        now[0] = DETAIL_AT + _REVIEW_REFRESH_SEC
        st4 = src.status()
        assert calls == 3 and st4["market_review"]

        # Bez ďalších mutácií sa neprepočítava ani po +120 s
        now[0] = DETAIL_AT + _REVIEW_REFRESH_SEC + 120.0
        src.status()
        assert calls == 3
    finally:
        mapping.market_review_evidence = orig


def test_collect_skips_redundant_built_rebuilds_and_tracks_changes_and_prune():
    """1 s pumpa bez zmien neprestavuje _built()/_build() ani Item zoznam; mutácia a kickoff prune áno."""
    now = [DETAIL_AT]
    src = CaptureSource(clock=lambda: now[0])
    _feed(src, *items())

    build_calls = 0
    orig_build = src._build

    def counted_build(entry):
        nonlocal build_calls
        if entry.fixture is None:
            build_calls += 1
        return orig_build(entry)

    src._build = counted_build
    (snap,) = src.collect()
    assert snap.kind == "snapshot" and snap.health.usable is True
    initial_builds = build_calls
    assert initial_builds == 7
    built_obj = src._built()

    # 10 po sebe idúcich 1 s tikov bez zmien: 0 nových _build volaní, rovnaká _built cache, prázdne delty
    for step in range(1, 11):
        now[0] = DETAIL_AT + step
        (delta,) = src.collect()
        assert delta.kind == "delta"
        assert delta.fixtures == () and delta.removed == ()
        assert delta.health.usable is True
        assert src._built() is built_obj
    assert build_calls == initial_builds, f"očakávané 0 rebuildov pri nezmenenom stave, bolo {build_calls - initial_builds}"

    # Jedna mutácia detailu prestavia iba 1 dotknutý zápas
    detail = copy.deepcopy(_item(light=False, detail=True, fid=AB))
    detail["started_at"] = DETAIL_AT + 12.0
    detail["captured_at"] = DETAIL_AT + 12.5
    now[0] = DETAIL_AT + 13.0
    _feed(src, detail)
    (delta2,) = src.collect()
    assert [f.id for f in delta2.fixtures] == [AB]
    assert build_calls == initial_builds + 1

    # Clock skew (budúci confirmed_at > now): fallback na presný per-market scan udrží health fail-closed
    skew_now = [DETAIL_AT + 10.0]
    skew_src = CaptureSource(clock=lambda: skew_now[0])
    future_item = copy.deepcopy(_item(light=False, detail=True, fid=AB))
    future_item["started_at"] = DETAIL_AT + 50.0
    future_item["captured_at"] = DETAIL_AT + 51.0
    _feed(skew_src, future_item)
    (skew_b,) = skew_src.collect()
    assert skew_b.health.usable is False, "len budúci confirmed_at (> now) nesmie robiť usable=True"
    assert skew_b.coverage.pending["fixtures"] == 1

    # Kickoff prune (now >= fx.start) odstráni začaté zápasy a emituje removed
    earliest_start = min(f.start for f in snap.fixtures if f.start is not None)
    now[0] = earliest_start + 1.0
    (pruned_delta,) = src.collect()
    assert pruned_delta.removed, "začaté zápasy musia byť odstránené pri now >= start"


def test_cdp_source_preserves_distinct_specifier_market_ids_from_mapping():
    """cdp_source.py kľúčuje entry.markets výlučne plným contract Market.id (bez kolapsu na extId),
    takže po oprave mapping.market_key() ostanú všetky čiary oddelené."""
    src = CaptureSource(clock=lambda: DETAIL_AT)
    orig_fm = mapping.fixture_markets

    def multi_line_fm(fid, scanner, row, *, confirmed_at, observed_at, transport, max_age):
        sel_a = (Selection("12", "Over 1.5", 1.35, status="open"), Selection("13", "Under 1.5", 3.1, status="open"))
        sel_b = (Selection("12", "Over 2.5", 1.9, status="open"), Selection("13", "Under 2.5", 1.9, status="open"))
        return (
            Market(f"{fid}:mkt18:total=1.5", "Asian Total", sel_a, type_id="18", status="open",
                   confirmed_at=confirmed_at, observed_at=observed_at, transport=transport, max_age=max_age,
                   extra={"specifiers": "total=1.5", "native_market_id": 18}),
            Market(f"{fid}:mkt18:total=2.5", "Asian Total", sel_b, type_id="18", status="open",
                   confirmed_at=confirmed_at, observed_at=observed_at, transport=transport, max_age=max_age,
                   extra={"specifiers": "total=2.5", "native_market_id": 18}),
        )

    mapping.fixture_markets = multi_line_fm
    try:
        _feed(src, _item(light=False, detail=False, fid=AB))
        fx = _fixtures(src)[AB]
        assert {m.id for m in fx.markets} == {f"{AB}:mkt18:total=1.5", f"{AB}:mkt18:total=2.5"}
    finally:
        mapping.fixture_markets = orig_fm


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} yield/soak testy: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
