"""Testy scanner PREMATCH publikačnej čerstvosti (Wave 3 aktivácia brány).

Kandidátske TTL ostáva nezávislé (300 s v unified režime); táto brána kryje len publikáciu:
max. 30 s na nohu, 15 s pri zisku ≥ 10 % aj pri povinnej revízii zisku ≥ 20 %, a trvalá
vynútená revalidácia (ROI ≥ 20 % anomália), ktorá musí obstáť nohami potvrdenými po čase
prvého spozorovania. Rovnaká brána platí pri odoslaní, úprave správy aj akčnej revalidácii
Telegram tlačidiel. 100 % offline: žiadne požiadavky na stávkovky.

Beží: `python -m surebet.tests`.
"""
from __future__ import annotations

import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from . import arbitrage, config, main, matcher, publication
from .ingestion import bridge, runtime
from .ingestion.contract import DELTA, SNAPSHOT, Batch, Health
from .ingestion.freshness import PrematchFreshnessPolicy
from .ingestion.store import OddsStore
from .match_store import MatchStore
from .publication_tests import NOW, SOURCE, TOKEN, _case, _duo, _fixture


def _age_quotes(sb, age: float, *, book: str | None = None) -> None:
    """Posunie `updated` kurzov nôh do minulosti (objekty zdieľa zlúčený zápas, identita ostáva)."""
    for leg in sb.legs:
        if book is not None and leg.bookmaker != book:
            continue
        leg.quote.updated = NOW - age
        leg.updated = NOW - age


def _fresh_policy():
    return PrematchFreshnessPolicy(mode="unified_300s")


def _validate_stale():
    """Publikácia PREMATCH tipu s nohou starou nad politický limit je zamietnutá aj bez max_age."""
    _f, evidence, _n, _g, sb = _case(_duo())
    pol = _fresh_policy()
    assert publication.validate(sb, evidence, NOW, policy=pol) is None          # 5 s nohy prejdú
    _age_quotes(sb, 31.0, book="AlphaSK")
    assert publication.validate(sb, evidence, NOW, policy=pol) == "publish_stale"
    _age_quotes(sb, 29.0, book="AlphaSK")
    assert publication.validate(sb, evidence, NOW, policy=pol) is None          # 29 s ešte prejde
    print("freshness: publikačný limit 30 s na nohu OK")


def _validate_high_profit():
    """Zisk ≥ 10 %: per-nohový limit 15 s; zisk ≥ 20 % zdieľa rovnakých 15 s."""
    _f, evidence, _n, _g, sb = _case(_duo())
    pol = _fresh_policy()
    assert pol.publish_age_limit(9.9) == 30.0 and pol.publish_age_limit(10.0) == 15.0
    assert pol.publish_age_limit(25.0) == 15.0                                  # ROI ≥ 20 %: rovnako 15 s
    rich = replace(sb, profit_pct=12.0)
    _age_quotes(rich, 16.0, book="AlphaSK")
    assert publication.validate(rich, evidence, NOW, policy=pol) == "publish_stale"
    _age_quotes(rich, 14.0, book="AlphaSK")
    assert publication.validate(rich, evidence, NOW, policy=pol) is None
    print("freshness: 15 s pre zisk ≥ 10 % (a ≥ 20 %) OK")


def _validate_live_untouched():
    """LIVE príležitosti politika čerstvosti PREMATCH vôbec nereguluje."""
    _f, evidence, _n, _g, sb = _case(_duo())
    pol = _fresh_policy()
    live = replace(sb, event=replace(sb.event, live=True))
    _age_quotes(live, 120.0, book="AlphaSK")
    # bez max_age LIVE nevie politikou zlyhať; jediný možný rozdiel je mimo tejto brány
    why = publication.validate(live, evidence, NOW, policy=pol)
    assert why != "publish_stale", why
    print("freshness: LIVE mimo PREMATCH politiky OK")


def _validate_default_policy():
    """Bez explicitnej politiky scanner publikuje cez efektívnu politiku (predvolená 30/15 s)."""
    publication._SCANNER_POLICY.clear()
    _f, evidence, _n, _g, sb = _case(_duo())
    assert publication.validate(sb, evidence, NOW) is None
    _age_quotes(sb, 31.0, book="AlphaSK")
    assert publication.validate(sb, evidence, NOW) == "publish_stale"          # aj bez argumentu policy
    print("freshness: predvolená scanner politika v validate OK")


def _validate_roi_recheck():
    """Anomálny report s vynúteným preverením pozdrží tip, kým nohy nie sú potvrdené po ňom."""
    from . import consistency
    _f, evidence, _n, _g, sb = _case(_duo())
    pol = _fresh_policy()
    report = consistency.PriceAnomalyReport(requires_recheck=True, reasons=("high_roi_review",),
                                            diagnosis="high_roi_review")
    detected = NOW - 20.0
    _age_quotes(sb, 25.0)                                                        # nohy z času pred detekciou
    assert publication.validate(sb, evidence, NOW, policy=pol,
                                anomaly_report=report, freshly_confirmed_after=detected) == "pending_recheck"
    for leg in sb.legs:                                                          # čerstvé potvrdenie oboch nôh
        leg.quote.updated = NOW - 2.0
        leg.updated = NOW - 2.0
    assert publication.validate(sb, evidence, NOW, policy=pol,
                                anomaly_report=report, freshly_confirmed_after=detected) is None
    print("freshness: vynútená revalidácia po anomálii (ROI ≥ 20 %) OK")


def _current_selection_delta():
    """Dve nohy toho istého trhu: delta potvrdila iba jednu, druhá čaká na vlastný dôkaz."""
    from .ingestion.contract import selection_stamp
    from .ingestion.tests import fix, winner3
    from .match_store import EvidenceSnapshot

    evidence = EvidenceSnapshot(NOW, True, (), frozenset())
    for mode in ("legacy", "unified_300s"):
        policy = PrematchFreshnessPolicy(mode=mode)
        now = NOW
        store = OddsStore(lambda: now, identity_index=True)
        sources = []
        health = Health(True, "up")
        for book, prices in (("FortunaSK", (3.2, 3.2, 2.4)), ("Tipos", (2.4, 2.4, 3.2))):
            market = winner3("result", *prices, confirmed_at=now)
            cells = tuple(replace(s, extra={"confirmed_at": now}) for s in market.selections)
            fx = fix("f", [replace(market, selections=cells)], now, refs={"sportradar": "62001"})
            batch = Batch(book, SOURCE, "e", 1, SNAPSHOT, now, health, fixtures=(fx,))
            assert store.apply(batch).status == "applied"
            sources.append(bridge.export(store, book, False, now)[0])

        def allowed():
            return publication.validate_current([sb], evidence, 300, store, policy=policy)

        with patch("time.time", lambda: now):
            groups = matcher.resolve_verified(sources, evidence=evidence).confirmed
            sb, = arbitrage.find_surebets(groups, 100, 1, now=now)
            assert len(sb.legs) == 3 and allowed()
            now += 31
            for book, sid, role in (("FortunaSK", "result-1", "home"), ("Tipos", "result-2", "away")):
                delta = Batch(book, SOURCE, "e", 2, DELTA, now, health, after=1,
                              market_confirmed=(("f", "result", now),),
                              selection_confirmed=(("f", "result", sid, 3.2, role, now),))
                assert store.apply(delta).status == "applied"
            current = store.authoritative_fixture("FortunaSK", SOURCE, "f", now)[0].markets[0]
            assert current.confirmed_at == now and selection_stamp(current.selections[1]) == NOW
            assert not allowed() and not sb.identity_verified and sb.identity_valid_until is None
            assert not allowed() and selection_stamp(current.selections[1]) == NOW
            # Samostatná delta presného výberu, stále pôvodný export.
            draw = Batch("FortunaSK", SOURCE, "e", 3, DELTA, now, health, after=2,
                         selection_confirmed=(("f", "result", "result-x", 3.2, "draw", now),))
            assert store.apply(draw).status == "applied"
            assert allowed() and all(leg.quote.updated == NOW for leg in sb.legs)


def _current_selection_limits():
    """Starší z dvoch dôkazov viaže vek, platnosť aj pozorovanie po detekcii v oboch režimoch."""
    from .consistency import PriceAnomalyReport

    fixtures, evidence, _, _, sb = _case(_duo(), tokens={book: TOKEN for book in _duo()})
    now = NOW + 45
    report = PriceAnomalyReport(requires_recheck=True, reasons=("high_roi_review",), diagnosis="high_roi_review")
    for mode in ("legacy", "unified_300s"):
        policy = PrematchFreshnessPolicy(mode=mode)

        def check(market_at, selected_at, *, profit=5., cap=None, after=None, ttl=120.):
            def current(book, source, fid, t, *, market_id):
                fx = fixtures[book]
                market, = fx.markets
                home, away = market.selections
                if book == "AlphaSK":
                    home = replace(home, extra={"cdp": {"confirmed_at": selected_at}})
                    market = replace(market, confirmed_at=market_at, max_age=ttl, selections=(home, away))
                else:
                    market = replace(market, confirmed_at=now)
                return replace(fx, markets=(market,)), None, TOKEN

            tip = replace(sb, profit_pct=profit)
            reason = publication.validate(tip, evidence, now, cap, current=current, policy=policy,
                                          anomaly_report=report if after is not None else None,
                                          freshly_confirmed_after=after)
            assert tip.identity_verified == (reason is None)
            return reason, tip.identity_valid_until

        for profit, limit in ((9.99, 30), (10., 15), (20., 15)):
            for cap in (None, 300):
                capped = mode == "unified_300s" and cap is not None
                for offset in (-.001, 0., .001):
                    older = now - limit - offset
                    if offset > 0:
                        expected = ("native_stale" if capped else "publish_stale", None)
                    elif offset == 0 and capped:
                        expected = ("identity_expired", None)
                    else:
                        expected = (None, older + (limit if capped else 120.))
                    for pair in ((now, older), (older, now)):
                        assert check(*pair, profit=profit, cap=cap) == expected, (mode, profit, cap, pair)
        detected = now - 2
        for at in (detected - .001, detected, detected + .001):
            for pair in ((at, now), (now, at)):
                why, _ = check(*pair, profit=20., after=detected)
                assert why == ("pending_recheck" if at <= detected else None)
        assert check(now, now - 3, cap=2) == ("native_stale", None)
        assert check(now, now - 3, ttl=2) == ("identity_expired", None)


def _current_selection_evidence():
    """Historická snímka bez pečiatok ostáva použiteľná. Poškodený dôkaz sa za ňu nevydáva."""
    from .ingestion.contract import CLOCK_AHEAD_SEC, _Stamp

    for live in (False, True):
        fixtures = {book: replace(fx, live=live) for book, fx in _duo().items()}
        _, evidence, _, _, sb = _case(fixtures, tokens={book: TOKEN for book in fixtures})
        fx = fixtures["AlphaSK"]
        market, = fx.markets
        home, away = market.selections

        def check(extra, other=None, *, policy=None, market_at=NOW):
            def current(book, source, fid, t, *, market_id):
                if book != "AlphaSK":
                    return fixtures[book], None, TOKEN
                cells = (replace(home, extra=extra), replace(away, extra=other or {}))
                return replace(fx, markets=(replace(market, confirmed_at=market_at, selections=cells),)), None, TOKEN
            return publication.validate(sb, evidence, NOW, current=current, policy=policy)

        if live:
            assert check({"confirmed_at": "bad"}) is None
            continue
        exact = {"confirmed_at": NOW}
        legacy = {"cdp": {"legacy": True, "request_started_at": None, "confirmed_at": NOW}}
        assert check({"label": "old"}) is None
        assert check({"cdp": {"legacy": True}}) is None
        assert check(legacy, legacy) is None
        assert check(exact, legacy) is None
        assert check({}, legacy) == "native_unconfirmed"
        assert check(legacy, exact) == "native_unconfirmed"
        assert check(legacy, {"cdp": exact}) == "native_unconfirmed"
        assert check(legacy, {"cdp": {}}) == "native_unconfirmed"
        assert check(legacy, {"cdp": {"legacy": True, "request_started_at": NOW}}) == "native_unconfirmed"
        assert check(exact, {"confirmed_at": NOW - 60}) is None
        assert check({**exact, "cdp": {"confirmed_at": int(NOW)}}) is None
        assert check({"confirmed_at": NOW + CLOCK_AHEAD_SEC}) is None
        assert check({"confirmed_at": NOW - 6}) == "native_confirmation_older"
        assert check({}, exact) == "native_unconfirmed"
        assert check({}, 42) == "native_unconfirmed"
        for value in (None, "bad", str(NOW), True, 0, -1, float("nan"), float("inf"), 10**400, [], {}):
            assert check({"confirmed_at": value}, exact) == "native_unconfirmed"
            assert check({"cdp": {"confirmed_at": value}}, exact) == "native_unconfirmed"
        for cdp in (None, [], "bad", {}, {"confirmed_at": NOW - 1}, {"legacy": True, "confirmed_at": NOW}):
            assert check({**exact, "cdp": cdp}) == "native_unconfirmed"
        for extra in (None, [], {"cdp": {}}, {"cdp": {"legacy": 0, "confirmed_at": NOW}},
                      {"cdp": {"legacy": True, "request_started_at": NOW}},
                      {"cdp": {"legacy": True, "confirmed_at": "bad"}}):
            assert check(extra) == "native_unconfirmed"
        assert check({"cdp": {"confirmed_at": NOW + CLOCK_AHEAD_SEC + .001}}) == "native_clock_ahead"
        strict = PrematchFreshnessPolicy(clock_ahead_sec=1.)
        assert check({"confirmed_at": NOW + 2}, policy=strict) == "clock_ahead"
        assert check(exact, market_at=NOW + 2, policy=strict) == "clock_ahead"
        assert check(_Stamp(NOW), legacy) is None
        assert check(_Stamp(NOW - 6), exact) == "native_confirmation_older"
        assert check(_Stamp(True)) == "native_unconfirmed"
        assert check(_Stamp(NOW + 2), policy=strict) == "clock_ahead"


def _current_selection_hidden():
    """Aj neponúkaný sused prezrádza formát trhu. Ani jeho potvrdenie po tiku nestačí."""
    from .ingestion.contract import SUSPENDED, _Stamp, selection_stamp
    from .ingestion.refresh import RefreshRequest

    legacy = {"cdp": {"legacy": True, "confirmed_at": NOW, "captured_at": NOW}}
    for selected in ({}, legacy):
        for state in ("suspended", "suspended_no_price", "no_price", "masked"):
            now = NOW
            fixtures, tokens = _duo(), {}
            store = OddsStore(lambda: now, identity_index=True)
            health = Health(True, "up")
            for book, fx in fixtures.items():
                market, = fx.markets
                home, away = market.selections
                if book == "AlphaSK":
                    home = replace(home, extra=selected)
                    away = replace(away, extra=_Stamp(NOW))
                    if state.startswith("suspended"):
                        away = replace(away, status=SUSPENDED)
                    if state.endswith("no_price"):
                        away = replace(away, price=None)
                market = replace(market, confirmed_at=now, selections=(home, away))
                fixtures[book] = replace(fx, markets=(market,))
                batch = Batch(book, SOURCE, "e", 1, SNAPSHOT, now, health, fixtures=(fixtures[book],))
                assert store.apply(batch).status == "applied"
                tokens[book] = store.authoritative_fixture(book, SOURCE, fx.id, now)[2]
            _, evidence, _, _, sb = _case(fixtures, tokens=tokens)
            if state == "masked":
                now += 10
                fx = fixtures["AlphaSK"]
                market, = fx.markets
                away = market.selections[1]
                delta = Batch("AlphaSK", SOURCE, "e", 2, DELTA, now, health, after=1,
                              market_confirmed=((fx.id, market.id, now),),
                              selection_confirmed=((fx.id, market.id, away.id, away.price, away.role, now),))
                assert store.apply(delta).status == "applied"
                req = RefreshRequest("AlphaSK", fx.id, market_ids=(market.id,), selection_ids=(away.id,))
                store.await_receipt(req, None)
            current = store.authoritative_fixture("AlphaSK", SOURCE, fixtures["AlphaSK"].id, now)[0]
            first, second = current.markets[0].selections
            assert first.offered and selection_stamp(first) is None
            assert not second.offered and selection_stamp(second) == now
            for mode in ("legacy", "unified_300s"):
                policy = PrematchFreshnessPolicy(mode=mode)
                why = publication.validate(sb, evidence, now, 300, current=store.authoritative_fixture, policy=policy)
                assert why == "native_unconfirmed", (state, mode, why)
                assert not sb.identity_verified and sb.identity_valid_until is None


def _current_fixture_format():
    """Aj neponúkaný výber iného trhu dokladá formát zdroja, nikdy čas vybranej ceny."""
    from .ingestion.contract import SUSPENDED, _Stamp

    fx = _duo()["AlphaSK"]
    market, = fx.markets
    home, away = market.selections
    legacy = {"cdp": {"legacy": True, "request_started_at": None, "confirmed_at": NOW - 60}}

    def check(selected, other):
        cell = replace(home, extra=selected)
        current = replace(market, confirmed_at=NOW, selections=(cell,))
        neighbour = replace(market, id="other", transport="detail", confirmed_at=NOW - 60,
                            semantics=None, selections=(replace(other, role=None),))
        return publication._prematch_confirmation(replace(fx, markets=(current, neighbour)),
                                                  current, cell, NOW, 5.)

    assert check({}, away) == (NOW, None)
    assert check({}, replace(away, extra=legacy)) == (NOW, None)
    for extra in (_Stamp(NOW - 60), {"confirmed_at": None}, {"cdp": {"confirmed_at": NOW}},
                  {"cdp": {}}, {"cdp": None}, {"cdp": {"legacy": True, "request_started_at": NOW}}):
        for other in (replace(away, extra=extra), replace(away, status=SUSPENDED, extra=extra),
                      replace(away, price=None, extra=extra)):
            assert check({"label": "old"}, other) == (None, "native_unconfirmed")
            assert check(legacy, other) == (NOW, None)
            assert check(_Stamp(NOW - 2), other) == (NOW - 2, None)


def _current_fixture_versions():
    """Rovnaké ID, kontinuita a ceny; zmena iba v extra musí byť viditeľná aj v jednej dávke."""
    from .ingestion.refresh import RefreshRequest

    for mode in ("legacy", "unified_300s"):
        policy = PrematchFreshnessPolicy(mode=mode)
        store = OddsStore(lambda: NOW, identity_index=True)
        fixtures, tokens = _duo(), {}
        fx = fixtures["AlphaSK"]
        market, = fx.markets
        other = replace(market.selections[1], role=None, id="other-pick")
        neighbour = replace(market, id="other", semantics=None, selections=(other,))
        original = fixtures["AlphaSK"] = replace(fx, markets=(market, neighbour))
        for book, f in fixtures.items():
            batch = Batch(book, SOURCE, "e", 1, SNAPSHOT, NOW, Health(True, "up"), fixtures=(f,))
            assert store.apply(batch).status == "applied"
            tokens[book] = store.authoritative_fixture(book, SOURCE, f.id, NOW)[2]
        _, evidence, _, _, sb = _case(fixtures, tokens=tokens)

        def versions():
            yield sb
            assert sb.identity_verified
            stamped = replace(neighbour, selections=(replace(other, extra={"confirmed_at": NOW}),))
            updated = replace(fx, markets=(market, stamped))
            assert updated == original and updated is not original
            delta = Batch("AlphaSK", SOURCE, "e", 2, DELTA, NOW, Health(True, "up"), after=1, fixtures=(updated,))
            assert store.apply(delta).status == "applied"
            current, _, token = store.authoritative_fixture("AlphaSK", SOURCE, fx.id, NOW)
            assert token == tokens["AlphaSK"] and current.markets[1].selections[0].extra["confirmed_at"] == NOW
            yield sb

        with patch("time.time", return_value=NOW):
            assert not publication.validate_current(versions(), evidence, 300, store, policy=policy)
            assert not sb.identity_verified and sb.identity_valid_until is None
            store.await_receipt(RefreshRequest("AlphaSK", fx.id, market_ids=(neighbour.id,),
                                               selection_ids=(other.id,)), None)
            masked = store.authoritative_fixture("AlphaSK", SOURCE, fx.id, NOW)[0].markets[1].selections[0]
            assert masked.price is None and masked.extra["confirmed_at"] == NOW
            assert publication.validate(sb, evidence, NOW, current=store.authoritative_fixture,
                                        policy=policy) == "native_unconfirmed"


def _current_cdp_anchor():
    """Kompaktná delta môže posunúť iba potvrdenie; explicitná kotva musí zostať platná."""
    fx = _duo()["AlphaSK"]
    market, = fx.markets

    def check(cdp):
        cell = replace(market.selections[0], extra={"cdp": cdp})
        current = replace(market, confirmed_at=NOW, selections=(cell,))
        return publication._prematch_confirmation(replace(fx, markets=(current,)), current, cell, NOW, 5.)

    for meta in ({"confirmed_at": NOW - 2}, {"legacy": False, "confirmed_at": NOW - 2}):
        assert check(meta) == (NOW - 2, None)
        for at in (NOW - 2, int(NOW) - 60):
            assert check({**meta, "request_started_at": at}) == (NOW - 2, None)
        for bad in (None, True, False, 0, -1, "1", [], {}, float("inf"), float("-inf"), float("nan"),
                    10**400, NOW - 1):
            assert check({**meta, "request_started_at": bad}) == (None, "native_unconfirmed")


def _current_legacy_clock():
    """Starý CDP príjem nie je stropom po tiku. Aj tak musí rešpektovať toleranciu budúcnosti."""
    from .ingestion.contract import CLOCK_AHEAD_SEC

    fx = _duo()["AlphaSK"]
    market, = fx.markets
    old = {"legacy": True, "request_started_at": None, "confirmed_at": NOW - 3600, "captured_at": NOW - 3600}

    def check(cdp, tolerance=1.):
        home, away = market.selections
        cells = replace(home, extra={"cdp": cdp}), replace(away, extra={"cdp": old})
        current = replace(market, confirmed_at=NOW, selections=cells)
        return publication._prematch_confirmation(fx, current, cells[0], NOW, tolerance)

    assert check(old) == (NOW, None)
    for field in ("confirmed_at", "captured_at"):
        assert check({**old, field: NOW + 1}) == (NOW, None)
        assert check({**old, field: NOW + 1.001}) == (None, "clock_ahead")
        assert check({**old, field: NOW + CLOCK_AHEAD_SEC}, CLOCK_AHEAD_SEC) == (NOW, None)
        for invalid in (None, True, 0, "bad", float("nan"), float("inf"), 10**400, NOW + CLOCK_AHEAD_SEC + .001):
            assert check({**old, field: invalid}, 10.) == (None, "native_unconfirmed")


def _guard_publish_path():
    """Celá scanner brána (`main._publication_guard`) pri odoslaní: politika čerstvosti aj
    trvalá vynútená revalidácia ROI ≥ 20 % proti skutočnému OddsStore a registru."""
    odds = OddsStore(lambda: NOW, identity_index=True)
    main._ANOMALY_RECHECK.clear()
    publication._SCANNER_POLICY.clear()
    try:
        with tempfile.TemporaryDirectory() as td, closing(MatchStore(str(Path(td) / "registry"))) as registry, \
                patch.object(config, "MATCH_STORE_FILE", str(registry._file)), patch.object(runtime, "STORE", odds), \
                patch("time.time", return_value=NOW):
            sources = []
            fixtures = _duo()
            for book, fx in fixtures.items():
                odds.apply(Batch(book, SOURCE, "epoch", 0, SNAPSHOT, NOW, Health(True, "up"), fixtures=(fx,)))
                sources.append(bridge.export(odds, book, False, NOW)[0])
                for kind, key in (("competition", fx.competition_id), ("participant", "alpha one"),
                                  ("participant", "alpha two")):
                    registry.record_verified_binding(kind, book, SOURCE, fx.sport, key, key,
                                                     provenance="reviewed fixture", author="test")
            evidence, allowed = main.evidence_snapshot(), main._publication_guard(None)
            groups = matcher.resolve_verified(sources, evidence=evidence).confirmed
            sb, = arbitrage.find_surebets(groups, 100, 1, now=NOW)
            assert allowed(sb), "čerstvý tip má prejsť publikačnou bránou"

            # 1) Trh v store potvrdený pred 31 s: ani bez config max_age sa tip nepublikuje (politika 30 s).
            #    Rozhoduje posledné potvrdenie trhu v store, nie čas zamrznutý v kurze tipu.
            with patch("time.time", return_value=NOW + 31.0):
                assert not allowed(sb), "31 s noha nemá prejsť publikačnou bránou"

            # 2) ROI ≥ 20 %: vynútená revalidácia je trvalá, kým nohy neobstoja po detekcii.
            rich = replace(sb, profit_pct=22.0)
            assert not allowed(rich), "ROI ≥ 20 % bez čerstvého potvrdenia sa nesmie publikovať"
            key = f"{sb.event.id}|{sb.market}"
            # Potvrdenie najneskôr v okamihu detekcie nestačí.
            assert not allowed(rich), "nohy potvrdené pred detekciou nespĺňajú revalidáciu"
            # nohy potvrdené po detekcii: revalidácia obstála, publikácia prejde (bez ROI stropu)
            with patch("time.time", return_value=NOW + 2.0):
                # Zmeň iba kópiu tipu, nie nemenný export ani stav zdroja.
                rich.event.detach_markets()
                for leg in rich.legs:
                    old = leg.quote
                    leg.updated = NOW + 1.0
                    leg.quote = replace(old, updated=leg.updated)
                    quotes = rich.event.markets[rich.market][leg.outcome]
                    i, = (i for i, quote in enumerate(quotes) if quote is old)
                    quotes[i] = leg.quote
                assert not allowed(rich), "novší čas tipu bez potvrdenia presných trhov nesmie stačiť"
                for book, fx in fixtures.items():
                    # Obnov iba presný trh, hlavička zápasu ostáva na pôvodnom čase.
                    fx = replace(fx, markets=tuple(replace(m, confirmed_at=NOW + 1.0) for m in fx.markets))
                    odds.apply(Batch(book, SOURCE, "epoch", 1, SNAPSHOT, NOW + 2.0, Health(True, "up"), fixtures=(fx,)))
                updated_sources = [bridge.export(odds, book, False, NOW + 2.0)[0] for book in fixtures]
                updated_groups = matcher.resolve_verified(updated_sources, evidence=evidence).confirmed
                updated, = arbitrage.find_surebets(updated_groups, 100, 1, now=NOW + 2.0)
                assert allowed(replace(updated, profit_pct=22.0)), "po potvrdení oboch trhov smie prejsť aj 22 %"
            # 3) Regresia (aktívne → história po ~30 s): kurz tipu nesie čas exportu a lehotu zdroja z času
            #    výpočtu. Ak zdroj ten istý trh s rovnakou cenou znova potvrdil (delta, súvislý stav),
            #    brána rozhoduje podľa tohto potvrdenia v store, nie podľa zamrznutého `q.updated`/`q.expires`.
            with patch("time.time", return_value=NOW + 45.0):
                assert not allowed(updated), "bez nového potvrdenia trhu je 44 s noha stále stará"
                for book, fx in fixtures.items():
                    fx = replace(fx, markets=tuple(replace(m, confirmed_at=NOW + 25.0) for m in fx.markets))
                    odds.apply(Batch(book, SOURCE, "epoch", 2, DELTA, NOW + 25.0, Health(True, "up"), after=1,
                                     fixtures=(fx,)))
                assert all(leg.quote.updated == NOW + 1.0 for leg in updated.legs)
                assert allowed(updated), "znova potvrdený trh s rovnakou cenou smie prejsť aj so starším tipom"
            with patch("time.time", return_value=NOW + 56.0):
                assert not allowed(updated), "31 s od posledného potvrdenia trhu už neprejde"
            main._prune_anomaly_recheck(NOW + 90000)
            assert key not in main._ANOMALY_RECHECK, "prepoliatovaná revalidácia má zanechať pamäť"
            print("freshness: scanner brána pri odoslaní (30 s, ROI ≥ 20 % revalidácia) OK")
    finally:
        main._ANOMALY_RECHECK.clear()


def _failed_exact_refresh():
    """20-sekundový kurz ešte spĺňa publikačné maximum, ale po chýbajúcom výbere nie je overený."""
    from types import SimpleNamespace
    from .ingestion.refresh import RefreshResult, STATUS_ERROR

    _, evidence, _, _, sb = _case(_duo())
    _age_quotes(sb, 20.0, book="AlphaSK")
    assert publication.validate(sb, evidence, NOW, policy=_fresh_policy()) is None
    requests = []

    def missing(req):
        requests.append(req)
        return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                             STATUS_ERROR, error="selection_not_offered")

    runner = SimpleNamespace(refresh=missing, adapter=SimpleNamespace(boost=lambda ids: None))
    with patch.object(config, "BOOKMAKERS", ("AlphaSK",)), patch.object(config, "INGEST_VERIFY_AGE_SEC", 120), \
            patch.object(runtime, "find", side_effect=lambda book: runner if book == "AlphaSK" else None), \
            patch.object(main, "_INGEST_VERIFY_COOLDOWN", {}), patch("time.time", return_value=NOW):
        result = main._verify_ingest([sb], lambda: [sb])
    assert len(requests) == 1 and requests[0].selection_ids == ("AlphaSK-home",)
    assert result == [], "po zamietnutí presného výberu sa vrátil starý kandidát"

    # Aj sekundový kurz je pri prvom zistení ROI >= 20 % starší než detekcia.
    rich = replace(sb, profit_pct=22.)
    _age_quotes(rich, 1.)
    requests.clear()
    with patch.object(config, "BOOKMAKERS", ("AlphaSK",)), patch.object(config, "INGEST_VERIFY_AGE_SEC", 120), \
            patch.object(runtime, "find", side_effect=lambda book: runner if book == "AlphaSK" else None), \
            patch.object(main, "_INGEST_VERIFY_COOLDOWN", {}), patch.object(main, "_ANOMALY_RECHECK", {}), \
            patch("time.time", return_value=NOW):
        result = main._verify_ingest([rich], lambda: [rich])
        assert len(requests) == 1 and requests[0].force_fresh and result == []
        requests.clear()
        main._INGEST_VERIFY_COOLDOWN.clear()  # isolate the ROI latch from retry pacing
        lower = replace(rich, profit_pct=8.)
        result = main._verify_ingest([lower], lambda: [lower])
    assert len(requests) == 1 and requests[0].force_fresh and requests[0].selection_ids == ("AlphaSK-home",)
    assert result == []


def _telegram_actionable():
    """Akčná revalidácia Telegram tlačidiel používa tú istú politiku aj pamäť revalidácií scannera."""
    from . import telegram_calc
    odds = OddsStore(lambda: NOW, identity_index=True)
    main._ANOMALY_RECHECK.clear()
    publication._SCANNER_POLICY.clear()
    try:
        with tempfile.TemporaryDirectory() as td, closing(MatchStore(str(Path(td) / "registry"))) as registry, \
                patch.object(config, "MATCH_STORE_FILE", str(registry._file)), patch.object(runtime, "STORE", odds), \
                patch("time.time", return_value=NOW):
            sources = []
            for book, fx in _duo().items():
                odds.apply(Batch(book, SOURCE, "epoch", 0, SNAPSHOT, NOW, Health(True, "up"), fixtures=(fx,)))
                sources.append(bridge.export(odds, book, False, NOW)[0])
                for kind, key in (("competition", fx.competition_id), ("participant", "alpha one"),
                                  ("participant", "alpha two")):
                    registry.record_verified_binding(kind, book, SOURCE, fx.sport, key, key,
                                                     provenance="reviewed fixture", author="test")
            evidence = main.evidence_snapshot()
            groups = matcher.resolve_verified(sources, evidence=evidence).confirmed
            sb, = arbitrage.find_surebets(groups, 100, 1, now=NOW)
            assert publication.validate(sb, evidence, NOW,
                                        current=odds.authoritative_fixture,
                                        policy=publication.prematch_policy()) is None
            tip = {"parts": {"best": sb, "others": [], "alts": []}, "chat": "1", "mid": 1}
            assert telegram_calc._current_tip(tip), "čerstvý tip má obstáť v akčnej revalidácii"
            # potvrdenie trhu v store staršie než 30 s (rozhoduje store, nie zamrznutý čas kurzu tipu)
            with patch("time.time", return_value=NOW + 31.0):
                assert not telegram_calc._current_tip(tip), "31 s nohy nemajú obstáť v akčnej revalidácii"
            assert telegram_calc._current_tip(tip)
            # zdieľaná pamäť revalidácií: tip s ROI ≥ 20 % potvrdením pred detekciou neobstojí
            rich = replace(sb, profit_pct=22.0)
            rich.identity_verified, rich.identity_valid_until = sb.identity_verified, sb.identity_valid_until
            key = f"{rich.event.id}|{rich.market}"
            from . import consistency
            report = consistency.PriceAnomalyReport(requires_recheck=True, reasons=("high_roi_review",),
                                                    diagnosis="high_roi_review")
            main._ANOMALY_RECHECK[key] = (report, NOW - 1.0)
            tip_rich = {"parts": {"best": rich, "others": [], "alts": []}, "chat": "1", "mid": 2}
            assert not telegram_calc._current_tip(tip_rich), "pending revalidácia má blokovať aj tlačidlá"
            print("freshness: akčná revalidácia Telegram tlačidiel OK")
    finally:
        main._ANOMALY_RECHECK.clear()


def run() -> None:
    _validate_stale()
    _validate_high_profit()
    _validate_live_untouched()
    _validate_default_policy()
    _validate_roi_recheck()
    _current_selection_delta()
    _current_selection_limits()
    _current_selection_evidence()
    _current_selection_hidden()
    _current_fixture_format()
    _current_fixture_versions()
    _current_cdp_anchor()
    _current_legacy_clock()
    _guard_publish_path()
    _failed_exact_refresh()
    _telegram_actionable()


if __name__ == "__main__":
    run()
