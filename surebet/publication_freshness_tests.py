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
    _guard_publish_path()
    _failed_exact_refresh()
    _telegram_actionable()


if __name__ == "__main__":
    run()
