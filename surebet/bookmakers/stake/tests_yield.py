"""Offline regression tests for Stake yield, stale-market pruning, caching, pump-churn avoidance,
and R17b generation-fencing preservation (without modifying AG-MARKETS-owned `stake/tests.py`)."""
from __future__ import annotations

import copy
import json
import subprocess
from dataclasses import replace
from pathlib import Path

from ...ingestion import bridge, testkit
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


def _list_uploads(rows, *, details=()):
    """Skutočný pass/execDetail vrátane trimFixture; nahradená len GraphQL odpoveď a prenos obálky."""
    script = """
        import {readFileSync} from 'node:fs';
        import {StakeCollector} from './tools/bet365-cdp/stake.mjs';
        const uploads = [];
        let now = Number(process.argv[1]);
        const c = new StakeCollector({now: () => now, plan: () => ({at: now, disabled: []}),
          load: () => ({}), upload: async x => uploads.push({...x, host: new URL(x.url).hostname})});
        const key = 'soccer|uk/epl';
        c.tours.set(key, {sport: 'soccer', category: 'uk', tournament: 'epl', fixtureCount: 1});
        const {rows, details} = JSON.parse(readFileSync(0, 'utf8'));
        for (const [i, row] of rows.entries()) {
          if (details.includes(i)) {
            c.gql = async () => ({slugFixture: row});
            await c.execDetail(c.resolveFixture(row.id));
          } else {
            c.gql = async () => ({slugTournament: {fixtureList: [row]}});
            await c.pass(key);
          }
          now += 5;
        }
        console.log(JSON.stringify(uploads));
    """
    raw = subprocess.check_output(["node", "--input-type=module", "-e", script, str(FULL_AT)],
                                  cwd=Path(__file__).resolve().parents[3], input=json.dumps(dict(rows=rows, details=details)),
                                  text=True, timeout=10)
    uploads = json.loads(raw)
    assert len(uploads) == len(rows)
    return uploads


def _stored(*uploads, timed=False):
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)
    for upload in uploads:
        now = upload["captured_at"]
        _feed(src, upload)
        testkit.pump(src, store)
        view, = store.sources(INFO.bookmaker, now)
        fx, = view.fixtures
        assert fx.id == AB
        if timed:
            (event,), _ = bridge.export(store, INFO.bookmaker, False, now)
            yield fx, {key: {role: (q.price, q.updated) for role, (q,) in outcomes.items()}
                       for key, outcomes in event.markets.items()}
        else:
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


def _two_templates():
    row = _full_rows(AB)
    main, goals = row["group"][:2]
    a = next(t for t in goals["templates"] if t["extId"] == 18)
    b = next(t for t in main["templates"] if t["extId"] == 1)
    row.update(provider="betradar", extId="sr:match:12345", group=[dict(main, templates=[a, b])])
    return row, a, b


def test_partial_withdrawal_only_keeps_the_unknown_template():
    row, a, b = _two_templates()
    unknown = dict(b, markets=None)
    cases = [[dict(a, markets=[]), unknown], [unknown], [unknown, dict(a, markets=[])]]
    first, *updates = _list_uploads([row] + [dict(row, group=[dict(name="main", templates=ts)]) for ts in cases])
    for update in updates:
        (before, p0), (after, p1) = _stored(first, update)
        assert p0["totals_2.5"] and after.refs == before.refs
        assert after.markets == (before.markets[1],) and after.markets[0].confirmed_at == FULL_AT
        assert p1 == {"h2h": p0["h2h"]}


def test_partial_native_rotation_does_not_duplicate_or_reopen():
    row, a, b = _two_templates()
    old, = a["markets"]
    updates = []
    for status in ("active", "suspended"):
        rotated = dict(a, markets=[dict(old, extId=99000018, status=status)])
        updates.append(dict(row, group=[dict(name="main", templates=[rotated, dict(b, markets=None)])]))
    first, full, detail, active, suspended = _list_uploads([row, row, row, *updates], details=[2])
    for update in (active, suspended):
        for old_upload in (full, detail):
            late = dict(old_upload, captured_at=update["captured_at"] + 1)
            (before, p0), (after, p1), (final, p2) = _stored(first, update, late)
            markets = {m.id: m for m in after.markets}
            assert markets.pop(f"{AB}:mkt88000001") == before.markets[1]
            assert set(markets) == {f"{AB}:mkt99000018:total=2.5"}
            new = markets[f"{AB}:mkt99000018:total=2.5"]
            assert new.confirmed_at == update["started_at"]
            assert new.status == ("open" if update is active else "suspended")
            assert p1 == (p0 if update is active else {"h2h": p0["h2h"]})
            assert final == after and p2 == p1


def test_withdrawal_fences_delayed_list_and_detail_but_not_new_observations():
    row, a, b = _two_templates()
    withdrawn = dict(row, group=[dict(name="main", templates=[dict(a, markets=[]), dict(b, markets=None)])])
    first, full, detail, partial, empty, new = _list_uploads(
        [row, row, row, withdrawn, dict(row, group=[]), row], details=[2, 5])
    for removal in (empty, partial):
        for old in (full, detail):
            late = dict(old, captured_at=removal["captured_at"] + 1)
            (_, p0), (after, p1), (held, p2), (fresh, p3) = _stored(first, removal, late, new)
            assert p1 == ({} if removal is empty else {"h2h": p0["h2h"]})
            assert held.confirmed_at == after.confirmed_at == removal["started_at"]
            assert p2 == p1 and held == after
            assert p3 == p0 and all(m.confirmed_at == new["started_at"] for m in fresh.markets)


def test_partial_duplicate_and_changed_scopes_cannot_mask_withdrawal():
    row, a, b = _two_templates()
    shared = dict(row, group=[*row["group"], dict(name="goals", templates=[a])])
    empty, unknown = dict(a, markets=[]), dict(a, markets=None)
    sibling = dict(b, markets=None)
    cases = [
        [dict(name="main", templates=[empty, sibling]), dict(name="goals", templates=None)],
        [dict(name="main", templates=[empty, sibling]), dict(name="goals", templates=[unknown])],
        [dict(name="main", templates=[unknown, sibling]), dict(name="goals", templates=[empty])],
        [dict(name="main", templates=[unknown, sibling]), dict(name="goals", templates=[])],
        [dict(name="main", templates=[unknown, sibling]), dict(name="other", templates=[unknown])],
        [dict(name="main", templates=[unknown, empty, sibling]), dict(name="goals", templates=[unknown])],
        [dict(name="main", templates=[empty, unknown, sibling]), dict(name="goals", templates=[unknown])],
    ]
    first, detail, *updates = _list_uploads([shared, row] + [dict(row, group=groups) for groups in cases],
                                            details=[1])
    for update in updates:
        late = dict(detail, captured_at=update["captured_at"] + 1)
        (before, p0), (after, p1), (final, p2) = _stored(first, update, late)
        assert p0["totals_2.5"] and before.markets[0].extra["instances"] == 2
        assert after.markets == (before.markets[1],) and p1 == {"h2h": p0["h2h"]}
        assert final == after and p2 == p1


def test_partial_rotation_shared_groups_and_omitted_line():
    row, a, b = _two_templates()
    original, = a["markets"]
    second = dict(original, specifiers="total=3.5")
    first = dict(row, group=[dict(name="main", templates=[dict(a, markets=[original, second]), b]),
                             dict(name="goals", templates=[a])])
    rotated = dict(a, markets=[dict(original, extId=99000018)])
    update = dict(row, group=[dict(name="goals", templates=None),
                              dict(name="main", templates=[dict(b, markets=None), rotated])])
    (before, p0), (after, p1) = _stored(*_list_uploads([first, update]))
    assert p0["totals_3.5"] and before.markets[0].extra["instances"] == 2
    assert {m.id for m in after.markets} == {f"{AB}:mkt99000018:total=2.5", f"{AB}:mkt88000001"}
    assert p1 == {"h2h": p0["h2h"], "totals_2.5": p0["totals_2.5"]}


def test_partial_malformed_market_does_not_hide_suspension_or_lose_neighbour():
    row, a, b = _two_templates()
    original, = a["markets"]
    suspended = dict(original, status="suspended")
    unknown = dict(b, markets=None)
    cases = [[None, suspended], [dict(original, extId=None)]]
    first, *updates = _list_uploads([row] + [
        dict(row, group=[dict(name="main", templates=[dict(a, markets=markets), unknown])])
        for markets in cases
    ])
    for update in updates:
        (before, p0), (after, p1) = _stored(first, update)
        assert before.markets[1] in after.markets and p1 == {"h2h": p0["h2h"]}
        market, = (m for m in after.markets if m.type_id == "18")
        if update is updates[0]:
            assert market.id == before.markets[0].id and market.status == "suspended"
        else:
            assert market.id != before.markets[0].id and market.semantics is None


def _mixed_passes(row, b, updates):
    """T0 A+B, T2 detail s novou cenou B, potom T1 a ešte starší aktívny replay T0.5."""
    replay = copy.deepcopy(row)
    replay["group"][0]["templates"][0]["markets"][0]["outcomes"][0]["odds"] = 7.77
    newer = copy.deepcopy(b)
    newer["markets"][0]["outcomes"][0]["odds"] = 2.31
    only_b = dict(row, group=[dict(row["group"][0], templates=[newer])])
    first, older, *lists, detail = _list_uploads([row, replay, *updates, only_b], details=[1, len(updates) + 2])
    for item in (first, older, *lists, detail):
        fx, = item["data"]["fx"]
        assert (fx["provider"], fx["extId"]) == ("betradar", "sr:match:12345")
    first["data"].pop("stake_list_version", None)
    older["captured_at"] = detail["captured_at"] + 2
    for item in lists:
        item["captured_at"] = detail["captured_at"] + 1
    return first, detail, lists, older


def _mixed_result(first, detail, late, replay):
    (initial, _), (current, prices), after, again = _stored(first, detail, late, replay, timed=True)
    a, b = current.markets
    t2 = detail["started_at"]
    assert current.refs == initial.refs and current.refs["stake-betradar"] == "12345"
    assert a == initial.markets[0] and a.confirmed_at == FULL_AT and b.confirmed_at == t2
    assert [s.price for s in a.selections] == [1.9, 1.85]
    assert [s.price for s in b.selections] == [2.31, 3.4, 3.2]
    assert prices == {"totals_2.5": {"over": (1.9, FULL_AT), "under": (1.85, FULL_AT)},
                      "h2h": {"home": (2.31, t2), "draw": (3.4, t2), "away": (3.2, t2)}}
    return (current, prices), after, again


def test_delayed_legacy_trim_cannot_prove_absence_or_refresh_prices():
    row, a, b = _two_templates()
    group, = row["group"]
    # R24 trimFixture nahradil každú z troch chýbajúcich vetiev rovnakým [] ako pri stiahnutí.
    empty = [dict(row, group=[]), dict(row, group=[dict(group, templates=[])]),
             dict(row, group=[dict(group, templates=[dict(a, markets=[]), b])])]
    missing = [dict(row, group=None), dict(row, group=[dict(group, templates=None)]),
               dict(row, group=[dict(group, templates=[dict(a, markets=None), b])])]
    first, detail, lists, replay = _mixed_passes(row, b, empty + missing)
    # T1 bez autority nesmie zablokovať skutočne novší detail; tu skúšame replay starší než A.
    stale = dict(replay, started_at=FULL_AT - 1)
    invalid = [{}] + [{"stake_list_version": v} for v in (None, True, False, 1.0, "1", 0, 2)]
    for index, item in enumerate(lists):
        panel = {k: v for k, v in item["data"].items() if k not in ("page", "pass", "more")}
        for data in (panel, dict(item["data"], page=1, more=True, rows=50)):
            legacy = data.copy()
            legacy.pop("stake_list_version", None)
            for version in invalid:
                before, after, again = _mixed_result(first, detail, dict(item, data={**legacy, **version}), stale)
                assert again == after == before, (index, data.get("page"), version)
            (current, prices), after, again = _mixed_result(first, detail, dict(item, data=data), replay)
            if index < len(empty):
                assert again == after == (replace(current, markets=(current.markets[1],)), {"h2h": prices["h2h"]})
            else:
                assert after == (current, prices)
                # T0.5 je novšie než držaná cena T0, ale za neúplným v1 listom smie len vyvrátiť over.
                total, sibling = current.markets
                over, under = total.selections
                held = replace(total, selections=(replace(over, price=None), under))
                assert again == (replace(current, markets=(held, sibling)),
                                 {"h2h": prices["h2h"], "totals_2.5": {"under": (1.85, FULL_AT)}})


def test_only_current_legacy_empty_fences_an_older_detail():
    row, a, b = _two_templates()
    original, = a["markets"]
    c = dict(a, markets=[dict(original, specifiers="total=3.5")])
    only_c = dict(row, group=[dict(row["group"][0], templates=[c])])
    only_b = dict(row, group=[dict(row["group"][0], templates=[b])])
    first, older, empty, detail, fresh = _list_uploads(
        [row, only_c, dict(row, group=[]), only_b, row], details=[1, 3, 4])
    empty["data"].pop("stake_list_version", None)
    panel = {k: v for k, v in empty["data"].items() if k not in ("page", "pass", "more")}
    for data in (panel, dict(empty["data"], page=1, more=True, rows=50)):
        late = dict(empty, data=data, captured_at=detail["captured_at"] + 1)
        delayed_c = dict(older, captured_at=late["captured_at"] + 1)
        _, before, after, (merged, prices) = _stored(first, detail, late, delayed_c, timed=True)
        assert before == after
        assert merged.markets[:-1] == before[0].markets and merged.confirmed_at == detail["started_at"]
        market = merged.markets[-1]
        t = older["started_at"]
        assert market.id == f"{AB}:mkt88000018:total=3.5" and market.confirmed_at == t
        assert prices == {**before[1], "totals_3.5": {"over": (1.9, t), "under": (1.85, t)}}

        # Rovnaký legacy [] prijatý pred T2 je autorita: A sa z T0.5 nevráti, z T3 áno.
        replay_a = dict(fresh, started_at=t, captured_at=late["captured_at"] + 1)
        (_, p0), removed, held, (new, p3) = _stored(first, late, replay_a, fresh)
        assert not removed[0].markets and not removed[1] and held == removed
        assert p3 == p0 and all(m.confirmed_at == fresh["started_at"] for m in new.markets)


def _returned_steps(row, a, b, market, replay_price):
    """T1 skutočne obsahuje A; T0.5 skúša prepísať A a dodať dosiaľ neznámu čiaru C."""
    update = dict(row, group=[dict(row["group"][0], templates=[dict(a, markets=[market]), b])])
    first, detail, (item,), replay = _mixed_passes(row, b, [update])
    without_a = copy.deepcopy(first)
    without_a["data"]["fx"][0]["group"][0]["templates"].pop(0)
    markets = replay["data"]["fx"][0]["group"][0]["templates"][0]["markets"]
    markets[0]["outcomes"][0]["odds"] = replay_price
    markets.append(dict(markets[0], specifiers="total=3.5"))
    t, t1, t2 = replay["started_at"], item["started_at"], detail["started_at"]
    panel = {k: v for k, v in item["data"].items() if k not in ("page", "pass", "more")}
    light = dict(detail, data=dict(detail["data"], light=True, detail=False,
                                   fx=[dict(detail["data"]["fx"][0], group=None)]))
    for data in (panel, item["data"], dict(item["data"], page=1, more=True, rows=50)):
        legacy = data.copy()
        del legacy["stake_list_version"]
        for wire in (legacy, data):
            for start in (first, without_a):
                for header in (detail, light):
                    _, (before, p0), (after, p1), (merged, p2) = _stored(
                        start, header, dict(item, data=wire), replay, timed=True)
                    assert after.confirmed_at == t2 and before.refs == after.refs == merged.refs
                    assert p2["h2h"] == p1["h2h"]
                    if header is detail:
                        assert before.markets[-1] in after.markets and before.markets[-1] in merged.markets
                        assert p1["h2h"] == p0["h2h"] == {
                            "home": (2.31, t2), "draw": (3.4, t2), "away": (3.2, t2)}
                    else:
                        assert p1["h2h"] == {role: (price, t1) for role, (price, _) in p0["h2h"].items()}
                    if wire is legacy:
                        c = merged.markets[-1]
                        assert c.id == f"{AB}:mkt88000018:total=3.5" and c.confirmed_at == t
                        assert p2["totals_3.5"] == {"over": (replay_price, t), "under": (1.85, t)}
                    else:
                        # Celý v1 list na rozdiel od legacy dokazuje aj absenciu C.
                        assert merged == after and p2 == p1
                    yield wire is legacy, start is first, t1, after, p1, merged, p2


def _returned_totals(row, a, b, market, *, replay_price=7.77):
    for legacy, _, t1, after, p1, merged, p2 in _returned_steps(row, a, b, market, replay_price):
        total, = (m for m in after.markets if m.type_id == "18")
        assert total.confirmed_at == t1 and total.observed_at == after.confirmed_at + 1
        if legacy:
            assert merged.markets[:-1] == after.markets and p2.get("totals_2.5") == p1.get("totals_2.5")
        yield total, p1.get("totals_2.5"), t1


def test_delayed_active_prices_fence_older_detail_even_when_unchanged():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]
    for price, other, replay in ((1.20, 1.85, 4.50), (2.40, 1.70, 7.77), (1.90, 1.85, 7.77),
                                 (1.70, 1.65, 7.77), (2.40, 2.10, 7.77)):
        market = dict(original, outcomes=[dict(over, odds=price), dict(under, odds=other)])
        for total, quotes, t1 in _returned_totals(row, a, b, market, replay_price=replay):
            assert total.id == f"{AB}:mkt88000018:total=2.5"
            assert [(s.id, s.price) for s in total.selections] == [("12", price), ("13", other)]
            assert quotes == {"over": (price, t1), "under": (other, t1)}


def test_delayed_returned_veto_confirms_only_observed_selections():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]
    for price in (8.88, 1.55):
        inactive = dict(original, outcomes=[dict(over, active=False, odds=9.91), dict(under, odds=price)])
        for total, quotes, t1 in _returned_totals(row, a, b, inactive):
            assert [s.price for s in total.selections] == [9.91, price]
            assert not total.selections[0].offered and total.selections[1].offered
            assert quotes == {"under": (price, t1)}
    for native, status in (("suspended", "suspended"), ("deactivated", "closed")):
        for total, quotes, _ in _returned_totals(row, a, b, dict(original, status=native)):
            assert total.status == status and quotes is None
    partial = dict(original, outcomes=[dict(over, odds=1.2)])
    for total, quotes, _ in _returned_totals(row, a, b, partial):
        assert [(s.id, s.price) for s in total.selections] == [("12", 1.2)]
        assert quotes is None


def test_delayed_market_rotation_never_combines_old_and_new_native_prices():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]
    old_id, new_id = (f"{AB}:mkt{i}:total=2.5" for i in (88000018, 99000018))
    for status in ("active", "suspended"):
        market = dict(original, extId=99000018, status=status, outcomes=[dict(over, odds=1.2), under])
        for legacy, had_a, t1, after, p1, merged, p2 in _returned_steps(row, a, b, market, 4.5):
            totals = {m.id: m for m in after.markets if m.type_id == "18"}
            assert set(totals) == ({old_id, new_id} if legacy and had_a else {new_id})
            new = totals[new_id]
            assert new.confirmed_at == t1 and [s.price for s in new.selections] == [1.2, 1.85]
            assert new in merged.markets
            if (legacy and had_a) or status == "suspended":
                assert "totals_2.5" not in p1
            else:
                assert p1["totals_2.5"] == {"over": (1.2, t1), "under": (1.85, t1)}
            if legacy:
                # Nezlučuj dve natívne inštancie. Most vyradí kolíziu aj po príchode starého ID.
                assert old_id in {m.id for m in merged.markets} and "totals_2.5" not in p2


def test_delayed_active_market_cannot_override_newer_veto():
    row, a, b = _two_templates()
    old, = a["markets"]
    over, under = old["outcomes"]
    off = dict(old, outcomes=[dict(over, active=False), under])
    stopped = [dict(row, group=[dict(row["group"][0], templates=[dict(a, markets=[m]), b])])
               for m in (off, dict(old, status="deactivated"))]
    first, active, veto, closed = _list_uploads([row, row, *stopped], details=[2, 3])
    for newer in (veto, closed):
        for version in (True, False):
            late = dict(active, data=active["data"].copy(), captured_at=newer["captured_at"] + 1)
            if not version:
                del late["data"]["stake_list_version"]
            _, before, after = _stored(first, newer, late, timed=True)
            assert before == after
            if newer is veto:
                assert after[1]["totals_2.5"] == {"under": (1.85, veto["started_at"])}
            else:
                assert "totals_2.5" not in after[1]


def test_delayed_market_distinguishes_missing_header_refs_from_conflict():
    row, a, b = _two_templates()
    changed = copy.deepcopy(row)
    changed["group"][0]["templates"][0]["markets"][0]["outcomes"][0]["odds"] = 1.2
    only_b = dict(row, group=[dict(name="main", templates=[b])])
    first, item, missing, conflict = _list_uploads([
        row, changed, dict(only_b, provider=None, extId=None), dict(only_b, extId="sr:match:12346")
    ], details=[2, 3])
    for header in (missing, conflict):
        for light in (False, True):
            newer = dict(header, data=dict(header["data"], light=light, detail=not light))
            for version in (True, False):
                late = dict(item, data=item["data"].copy(), captured_at=header["captured_at"] + 1)
                if not version:
                    del late["data"]["stake_list_version"]
                _, before, (after, prices) = _stored(first, newer, late)
                assert after.identity_conflict == (header is conflict)
                assert "stake-betradar" not in after.refs
                if header is conflict or light:
                    assert (after, prices) == before and "totals_2.5" not in prices
                else:
                    total, = (m for m in after.markets if m.type_id == str(a["extId"]))
                    assert total.confirmed_at == item["started_at"] and prices["totals_2.5"]["over"] == 1.2


def test_list_version_cannot_authorize_light_detail_or_malformed_envelopes():
    row, _, _ = _two_templates()
    first, page, detail = _list_uploads([row, dict(row, group=[]), dict(row, group=[])], details=[2])
    for item in (dict(page, data=dict(page["data"], light=True, stake_list_version=1)),
                 dict(detail, data=dict(detail["data"], stake_list_version=1))):
        (initial, p0), (after, p1) = _stored(first, item, timed=True)
        assert after.markets == initial.markets and p1 == p0

    src = CaptureSource(clock=lambda: detail["captured_at"])
    _feed(src, first)
    initial = _fixtures(src)[AB]
    for version in ({}, {"stake_list_version": 1}):
        for more in (False, True):
            invalid = {**page["data"], "detail": True, "more": more}
            invalid.pop("stake_list_version", None)
            assert src.accept(dict(page, data={**invalid, **version})) == "parse_error"
        invalid_details = [{"detail": value} for value in (1, "true", 0, None)]
        invalid_details += [{"light": True}, {"page": None}, {"more": None}, {"pass": None}]
        for bad in invalid_details:
            data = {**detail["data"], **version, **bad}
            assert src.accept(dict(detail, data=data)) == "parse_error", (version, bad)
    src.resync(SOURCE)
    assert _fixtures(src)[AB] == initial


def test_delayed_list_prunes_only_matching_older_markets():
    row, a, b = _two_templates()
    only_b = dict(row, group=[dict(name="main", templates=[b])])
    moved, postponed = copy.deepcopy(row), copy.deepcopy(row)
    moved["data"]["teams"][0]["name"] = "Other FC"
    postponed["data"]["startTime"] = "2026-11-25T17:45:00.000Z"
    first, empty, missing, other, later, detail = _list_uploads([
        row, dict(row, group=[]), dict(row, group=None), dict(moved, group=[]), postponed, only_b,
    ], details=[5])
    for upload in (empty, missing, other, later):
        late = dict(upload, captured_at=detail["captured_at"] + 1)
        (_, p0), (current, _), (after, p1) = _stored(first, detail, late)
        assert current.markets[1].confirmed_at == detail["started_at"]
        if upload is empty:
            assert after == replace(current, markets=(current.markets[1],))
            assert p1 == {"h2h": p0["h2h"]}
        else:
            assert after == current and p1 == p0
    # Detail samotný nie je autoritou odstránenia: úplný starší list smie doplniť chýbajúci trh.
    _, (merged, prices) = _stored(detail, dict(first, captured_at=detail["captured_at"] + 1))
    assert prices == p0 and {m.type_id: m.confirmed_at for m in merged.markets} == {
        str(a["extId"]): FULL_AT, str(b["extId"]): detail["started_at"]}


def test_delayed_list_withdrawal_survives_unknown_list_and_preserves_returned_suspension():
    row, a, b = _two_templates()
    original, = a["markets"]
    suspended = dict(original, status="suspended")
    unknown = dict(b, markets=None)

    def update(markets):
        return dict(row, group=[dict(name="main", templates=[dict(a, markets=markets), unknown])])

    first, empty, stopped, rotated, missing, detail = _list_uploads([
        row, update([]), update([suspended]), update([dict(suspended, extId=99000018)]),
        dict(row, group=None), dict(row, group=[dict(name="main", templates=[b])]),
    ], details=[5])
    for newer, delayed in ((missing, empty), (missing, stopped), (detail, rotated)):
        late = dict(delayed, captured_at=newer["captured_at"] + 1)
        (_, p0), (current, _), (after, prices) = _stored(first, newer, late)
        assert current.markets[1] in after.markets and prices == {"h2h": p0["h2h"]}
        assert after.confirmed_at == newer["started_at"]
        if delayed is empty:
            assert after.markets == (current.markets[1],)
        else:
            veto, = (m for m in after.markets if m.type_id == "18")
            assert veto.status == "suspended" and veto.confirmed_at == delayed["started_at"]
            assert veto.extra["native_market_id"] == (99000018 if delayed is rotated else 88000018)


def test_delayed_inactive_only_withdraws_exact_selections_even_after_replay():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]

    def update(*outcomes):
        market = dict(original, outcomes=outcomes)
        return dict(row, group=[dict(name="main", templates=[dict(a, markets=[market]), dict(b, markets=None)])])

    off = dict(over, active=False, odds=9.91)
    both = update(off, dict(under, active=False))
    mixed = update(under, off)
    repriced = update(dict(under, odds=8.88), off)
    other_a = dict(a, markets=[dict(original, outcomes=[off, under])])
    conflict = dict(row, group=[*row["group"], dict(name="goals", templates=[other_a])])
    only_b = dict(row, group=[dict(name="main", templates=[b])])
    first, all_off, one, partial, extra, ambiguous, changed, unknown, fresh, sibling_detail = _list_uploads(
        [row, both, mixed, update(off), update(off, dict(over, extId=99)), conflict, repriced,
         dict(row, group=None), row, only_b], details=[4, 8, 9])
    for item in (all_off, one, partial, extra, ambiguous, changed):
        late = dict(item, captured_at=unknown["captured_at"] + 1)
        replay = dict(first, captured_at=late["captured_at"] + 1)
        (_, p0), (held, p1), (after, prices), (again, p3), (new, p4) = _stored(first, unknown, late, replay, fresh)
        assert p0 == p1 and p0["totals_2.5"] == {"over": 1.9, "under": 1.85}
        old, sibling = held.markets
        market = after.markets[0]
        assert after == replace(held, markets=(market, sibling))
        assert replace(market, selections=old.selections) == old and market.confirmed_at == FULL_AT
        assert [s.id for s in market.selections] == ["12", "13"]
        expected = {"h2h": p0["h2h"]}
        if item is changed:
            assert market.selections[1] == replace(old.selections[1], price=None)
        elif item is not all_off and item is not ambiguous:
            assert market.selections[1] == old.selections[1]
            expected["totals_2.5"] = {"under": 1.85}
        else:
            assert not market.selections[1].offered
        assert not market.selections[0].offered and prices == expected
        assert again == after and p3 == expected
        assert p4 == p0 and new.markets[0].confirmed_at == fresh["started_at"]
        if item is one or item is changed:
            expiry = FULL_AT + old.max_age + 1
            keep_alive = dict(sibling_detail, started_at=expiry, captured_at=expiry)
            *_, (expired, p5) = _stored(first, unknown, late, replay, keep_alive)
            assert expired.markets[0] == market and p5 == {"h2h": p0["h2h"]}


def test_behind_list_changed_price_is_not_an_offer_or_a_suspension():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]
    over["odds"] = 2.40
    unknown = dict(row, group=None)
    partial = dict(row, group=[dict(name="main", templates=[dict(a, markets=None), b])])
    # Zmena oboma smermi, odvolanie jedného výberu aj neaktívny over so zmeneným under.
    cases = [(1.70, 1.85, True), (3.10, 1.85, True), (1.70, 2.15, True),
             (9.91, 1.55, False), (9.91, 8.88, False), (9.91, 1.85, False)]
    updates = []
    for price, other, active in cases:
        market = dict(original, outcomes=[dict(under, odds=other), dict(over, active=active, odds=price)])
        updates.append(dict(row, group=[dict(name="main", templates=[dict(a, markets=[market]), b])]))
    first, replay, *returned, missing, branch, fresh = _list_uploads(
        [row, row, *updates, unknown, partial, row], details=[1])
    for item, (_, other, active) in zip(returned, cases, strict=True):
        panel = {k: v for k, v in item["data"].items() if k not in ("page", "pass", "more")}
        for data in (panel, item["data"], dict(item["data"], page=1, more=True, rows=50)):
            for newer in (missing, branch):
                late = dict(item, data=data, captured_at=newer["captured_at"] + 1)
                older = dict(late, started_at=FULL_AT - 1)
                again = dict(replay, captured_at=late["captured_at"] + 1)
                _, held, stale, (after, quotes), repeated, (new, restored) = _stored(
                    first, newer, older, late, again, fresh, timed=True)
                assert held == stale and held[1]["totals_2.5"] == {"over": (2.4, FULL_AT), "under": (1.85, FULL_AT)}
                market, sibling = after.markets
                old = held[0].markets[0]
                assert after == replace(held[0], markets=(market, sibling)) and sibling == held[0].markets[1]
                assert replace(market, selections=old.selections) == old and market.confirmed_at == FULL_AT
                withdrawn, peer = market.selections
                if active:
                    assert withdrawn == replace(old.selections[0], price=None)
                else:
                    assert withdrawn.status == "suspended" and not withdrawn.offered
                if other == 1.85:
                    assert peer == old.selections[1] and quotes["totals_2.5"] == {"under": (1.85, FULL_AT)}
                else:
                    assert peer == replace(old.selections[1], price=None) and "totals_2.5" not in quotes
                assert repeated == (after, quotes) and quotes["h2h"] == held[1]["h2h"]
                t3 = fresh["started_at"]
                assert restored["totals_2.5"] == {"over": (2.4, t3), "under": (1.85, t3)}
                assert new.markets[0].confirmed_at == t3


def test_behind_list_inactive_still_applies_after_disproved_price():
    row, a, b = _two_templates()
    original, = a["markets"]
    over, under = original["outcomes"]

    def update(**changes):
        market = dict(original, outcomes=[dict(over, **changes), under])
        return dict(row, group=[dict(name="main", templates=[dict(a, markets=[market]), b])])

    only_b = dict(row, group=[dict(name="main", templates=[b])])
    first, absent, replay, changed, inactive, missing, fresh = _list_uploads(
        [row, only_b, row, update(odds=1.20), update(active=False), dict(row, group=None), row], details=[2])
    for offset, item in enumerate((changed, inactive, replay), 1):
        item["captured_at"] = missing["captured_at"] + offset
    _, held, (withdrawn, prices), veto, repeated, (new, restored) = _stored(
        first, missing, changed, inactive, replay, fresh, timed=True)
    old = held[0].markets[0]
    assert withdrawn.markets[0].selections[0] == replace(old.selections[0], price=None)
    assert prices == {"h2h": held[1]["h2h"], "totals_2.5": {"under": (1.85, FULL_AT)}}
    stopped = veto[0].markets[0]
    assert stopped.selections[0].status == "suspended" and stopped.selections[0].price is None
    assert stopped.confirmed_at == FULL_AT and stopped.selections[1] == old.selections[1]
    assert repeated == veto and veto[1] == prices
    assert restored["totals_2.5"]["over"] == (1.9, fresh["started_at"]) and new.markets[0].selections[0].offered
    _, held, absent_price, absent_veto, repeated = _stored(absent, missing, changed, inactive, replay, timed=True)
    assert held == absent_price == absent_veto == repeated and "totals_2.5" not in held[1]


def test_behind_list_price_change_requires_exact_valid_native_selection():
    row, a, b = _two_templates()
    original, = a["markets"]
    over = dict(original["outcomes"][0], odds=1.2)

    def update(outcome=over, *, template=18, **changes):
        market = dict(original, outcomes=[outcome], **changes)
        return dict(row, group=[dict(name="main", templates=[dict(a, extId=template, markets=[market]), b])])

    cases = [update(extId=99000018), update(specifiers="total=3.5"), update(template=999),
             update(dict(over, extId=99)), update(dict(over, extId=None, name="12")),
             update(dict(over, odds=None)), update(dict(over, odds=1.0)), dict(update(), provider=None, extId=None)]
    first, *others, missing = _list_uploads([row, *cases, dict(row, group=None)], details=list(range(1, len(cases) + 1)))
    for item in others:
        late = dict(item, captured_at=missing["captured_at"] + 1)
        _, before, after = _stored(first, missing, late, timed=True)
        assert before == after and after[1]["totals_2.5"]["over"] == (1.9, FULL_AT)


def test_delayed_inactive_respects_identity_newer_detail_and_empty_list():
    row, a, _ = _two_templates()
    original, = a["markets"]
    off = dict(original["outcomes"][0], active=False)

    def update(outcome=off, *, template=18, **changes):
        market = dict(original, outcomes=[outcome], **changes)
        return dict(row, group=[dict(name="main", templates=[dict(a, extId=template, markets=[market])])])

    changed = copy.deepcopy(update())
    changed["data"]["teams"][0]["name"] = "Other FC"
    cases = [update(extId=99000018), update(specifiers="total=3.5"), update(template=999),
             update(dict(off, extId=99)), update(dict(off, extId=None, name="12")),
             dict(update(), provider=None, extId=None), changed]
    first, same, *others, detail, missing, empty = _list_uploads(
        [row, update(), *cases, row, dict(row, group=None), dict(row, group=[])],
        details=list(range(1, len(cases) + 3)))
    for item in others:
        late = dict(item, captured_at=missing["captured_at"] + 1)
        _, before, after = _stored(first, missing, late)
        assert before == after and after[1]["totals_2.5"]["over"] == 1.9
    late = dict(same, captured_at=empty["captured_at"] + 1)
    replay = dict(first, captured_at=late["captured_at"] + 1)
    for sequence in ((first, detail), (first, detail, missing)):
        *_, before, after, again = _stored(*sequence, late, replay)
        assert before == after == again and after[0].markets[0].confirmed_at == detail["started_at"]
        assert again[1]["totals_2.5"] == {"over": 1.9, "under": 1.85}
    _, _, (removed, prices) = _stored(first, empty, late)
    assert not removed.markets and not prices


def test_delayed_list_cannot_repopulate_changed_detail_header():
    row, _, b = _two_templates()
    only_b = dict(row, group=[dict(name="main", templates=[b])])
    moved, postponed = copy.deepcopy(only_b), copy.deepcopy(only_b)
    moved["data"]["teams"][0]["name"] = "Other FC"
    postponed["data"]["startTime"] = "2026-11-25T17:45:00.000Z"
    first, old, teams, start = _list_uploads([row, row, moved, postponed], details=[2, 3])
    for detail in (teams, start):
        late = dict(old, captured_at=detail["captured_at"] + 1)
        (_, p0), (current, p1), (after, p2) = _stored(first, detail, late)
        assert p1 == {"h2h": p0["h2h"]} and after == current and p2 == p1
        assert {m.id for m in after.markets} == {f"{AB}:mkt88000001"}


def test_light_team_change_before_partial_cannot_transfer_prices():
    row, _, _ = _two_templates()
    moved = copy.deepcopy(row)
    moved["data"]["teams"][0]["name"] = "Other FC"
    first, light, partial = _list_uploads([row, dict(moved, group=[]), dict(moved, group=None)])
    light["data"]["light"] = True
    (_, p0), (_, p1), (after, p2) = _stored(first, light, partial)
    assert p0 and not p1 and not after.markets and not p2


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
    current = _fixtures(src)[AB]
    newer = tuple(m for m in current.markets if m.confirmed_at == FULL_AT + 40.0)
    assert {m.id for m in newer} == {f"{AB}:mkt88000001", f"{AB}:mkt88999999"}

    # T1 je starší než detail, ale novší než T0. Odreže len trhy z T0, hlavička aj obe ceny z T2 ostanú.
    stale_full = _clone_full_with_markets({88000001}, started_at=FULL_AT + 20.0, captured_at=FULL_AT + 42.0)
    stale_full["data"]["stake_list_version"] = 1
    _feed(src, stale_full)
    (delta,) = src.collect()
    expected = replace(current, markets=newer)
    assert AB not in delta.removed and [f for f in delta.fixtures if f.id == AB] == [expected]
    src.resync(SOURCE)
    mid_fx = _fixtures(src)[AB]
    assert mid_fx == expected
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
    assert ids_t50 == {"mkt88000001", "mkt88999999"}, "trh s m_order (90) > order (50) musí prežiť"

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

    def multi_line_fm(fid, sport_scanner, fx_raw, *, confirmed_at, observed_at, transport,
                      max_age, cooperative: bool = False):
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
