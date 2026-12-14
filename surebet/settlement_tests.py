"""Testy vyhodnotenia stávok (WP3.3 fáza 2 + WP3.5 fáza 3; plán 11.8).

Fáza 2: každý profil cituje dôkaz; odvodená tabuľka je deterministická; tienová správa
počíta demotions na fixture. Fáza 3: tabuľkové testy nad dočasne vynúteným rozsahom
(unverified -> PROVISIONAL, incompatible -> INVALID, verified -> CONFIRMED; mimo rozsah
nezmenené; rozsah bez schválenia odmietnutý).

Tests dočasne prepisujú settlement.ENFORCED_SCOPES a EVIDENCE; v finally vracajú pôvodný
stav (rovnaký vzor ako engine_tests).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

from . import settlement, settlement_profiles
from .arbitrage import classify_opportunities, find_surebets
from .models import CONFIRMED, PROVISIONAL, Quote, Surebet, canonical_event_id

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()


def _ev(eid: str, sport: str, home: str, away: str, prices: dict, live: bool = False):
    """Zápas s kurzmi {trh: {výsledok: cena}} od stávkoviek a/b (rodiny TestBooks)."""
    from .models import Event
    e = Event(eid, sport, "Liga", home, away, T0 + timedelta(hours=2), live=live)
    for (market, outcome), price in prices.items():
        e.add_quote(market, outcome, Quote("a", round(price, 2), updated=NOW))
    return e


def _merged2(a, b):
    """Dva zápasy jednej stávkovky -> spoločný zápas s rodinami a/b (ako engine_tests)._merged2."""
    from .models import Event
    out = Event(f"{a.id}|{b.id}", a.sport, a.league, a.home, a.away, a.start, live=a.live)
    for src in (a, b):
        for market, outs in src.markets.items():
            for o, qs in outs.items():
                for q in qs:
                    out.add_quote(market, o, q)
    out.members = [a.id, b.id]
    out.canonical_id = canonical_event_id([a.id, b.id])
    return out


def test_profiles_cite_evidence() -> None:
    # plan 11.8 fáza 2: každý profil musí citovať zdroj v repozitári ceste + revíziu (dátum)
    assert len(settlement_profiles.PROFILES) >= 15, "dôkazová báza nesmie byť prázdna"
    for p in settlement_profiles.PROFILES:
        assert p.evidence, f"{p.book}/{p.sport}/{p.family}: žiadny dôkaz"
        joined = "\n".join(p.evidence)
        assert "surebet/" in joined or "docs/" in joined, f"{p.book}/{p.sport}/{p.family}: dôkaz mimo repozitára: {joined}"
        assert any(token in joined for token in ("rev. ", "overené 3. 11")), (
            f"{p.book}/{p.sport}/{p.family}: dôkaz bez revízie/dátumu: {joined}")
        for f, v in p.factors:
            assert f in settlement.RISKS, f"{p.book}/{p.sport}/{p.family}: neznámy faktor {f}"
            assert v is None or isinstance(v, str), f"{p.book}/{p.sport}/{p.family}: hodnota {v}"
        assert p.family == settlement.market_family(
            settlement_profiles.CANONICAL_MARKETS[p.family]), f"rodina {p.family} nesedí na kanonický trh"


def test_derived_table_deterministic() -> None:
    # znovu odvodená tabuľka musí byť identická s EVIDENCE; všetky dnesné statusy UNVERIFIED
    fresh = dict(settlement_profiles.compatibility_table())
    assert fresh == dict(settlement_profiles.compatibility_table()), "tabuľka nie je deterministická"
    # fáza 1/2: kým nič nie je schválené (APPROVALS prázdne), nič nie je verified
    assert not settlement_profiles.APPROVALS, "APPROVALS majú ostať prázdne, kým revízor neschváli"
    assert set(fresh.values()) <= {settlement.UNVERIFIED}, "bez schválení nesmie byť nič verified/incompatible"
    assert fresh, "tabuľka nesmie byť prázdna"
    # kľúče sedia na tvary, ktoré používa settlement_status
    for (sport, family, fams), status in fresh.items():
        assert len(fams) == 2 and fams == tuple(sorted(fams)), (sport, family, fams)
        status2, _ = settlement.settlement_status(
            settlement_profiles.CANONICAL_MARKETS[family], sport, fams)
        assert status == status2, (sport, family, fams, status, status2)


def test_derivation_rules() -> None:
    old_profiles = settlement_profiles.PROFILES
    old_appr = dict(settlement_profiles.APPROVALS)
    # syntetické profily: A a B zhodné na oboch faktoroch; C rozporné na retirement
    settlement_profiles.PROFILES = (
        settlement_profiles._p("A", "tennis", "h2h", ("test",), retirement="void", min_duration="void"),
        settlement_profiles._p("B", "tennis", "h2h", ("test",), retirement="void", min_duration="void"),
        settlement_profiles._p("C", "tennis", "h2h", ("test",), retirement="loss", min_duration="void"),
    )
    factors = ("retirement", "min_duration")
    try:
        # bez schválenia je aj plná zhoda dôkazov UNVERIFIED (žiadny VERIFIED bez recenzenta)
        assert settlement_profiles.pair_status("tennis", "h2h", ("A", "B"), factors) == settlement.UNVERIFIED
        # rozporné doložené hodnoty = INCOMPATIBLE (dokonce aj bez schválenia)
        assert settlement_profiles.pair_status("tennis", "h2h", ("A", "C"), factors) == settlement.INCOMPATIBLE
        # chýbajúci profil zúčastnenej stávkovky = UNVERIFIED
        assert settlement_profiles.pair_status("tennis", "h2h", ("A", "Neexistuje"), factors) == settlement.UNVERIFIED
        # zhoda + schválenie = VERIFIED; schválenie bez zhody nedokáže nič zvýšiť
        settlement_profiles.APPROVALS[("tennis", "h2h", ("A", "B"))] = {"approved_by": "t", "approved_at": "2030-01-01"}
        assert settlement_profiles.pair_status("tennis", "h2h", ("A", "B"), factors) == settlement.VERIFIED
        assert settlement_profiles.pair_status("tennis", "h2h", ("A", "C"), factors) == settlement.INCOMPATIBLE
    finally:
        settlement_profiles.PROFILES = old_profiles
        settlement_profiles.APPROVALS.clear()
        settlement_profiles.APPROVALS.update(old_appr)
    # reálne páry: Tipos má retirement=at_odds, ostatní None -> žiadny facto rozpor, ale ani zhoda
    assert settlement_profiles.pair_status(
        "tennis", "h2h", ("Tipos", "Tipsport"), ("retirement", "min_duration")) == settlement.UNVERIFIED


def test_shadow_report_fixtures() -> None:
    # tienová správa: label z histórie -> rodina; počty per rozsah + mimo rozsah; nič sa nezahodí
    from . import config

    hist = [
        {"sport": "tennis", "market": "1X2/víťaz", "legs": [{"bookmaker": "Bet365", "outcome": "home"},
                                                           {"bookmaker": "Tipos", "outcome": "away"}]},
        {"sport": "soccer", "market": "1X2/víťaz", "legs": [{"bookmaker": "Bet365", "outcome": "home"},
                                                            {"bookmaker": "Tipos", "outcome": "away"}]},
        {"sport": "icehockey", "market": "O/U 2.5", "legs": [{"bookmaker": "Bet365", "outcome": "over"},
                                                             {"bookmaker": "Tipos", "outcome": "under"}]},
        {"sport": "tennis", "market": "Nový trh", "legs": [{"bookmaker": "Bet365"}, {"bookmaker": "Tipos"}]},
    ]
    old = config.SETTLEMENT_ENFORCED
    config.SETTLEMENT_ENFORCED = ["tennis:h2h"]
    try:
        data = settlement.shadow_report(hist)
        assert data["per_scope"][("tennis", "h2h")]["tips"] == 1
        assert data["per_scope"][("tennis", "h2h")]["unverified"] == 1, data  # fáza 2: neznáme faktory
        assert data["outside"]["tips"] == 2, data       # soccer + icehockey mimo vynúteného rozsahu
        assert data["unknown_market"] == 1, data        # "Nový trh" – nezapočítané, NEZAHODENÉ
    finally:
        config.SETTLEMENT_ENFORCED = old
    # bez configu: žiadny rozsah -> všetko mimo, nič nevyhodnotené
    old_enf, settlement.ENFORCED_SCOPES = settlement.ENFORCED_SCOPES, frozenset()
    try:
        data = settlement.shadow_report(hist)
        assert data["per_scope"] == {} and data["outside"]["tips"] == 3 and data["unknown_market"] == 1, data
    finally:
        settlement.ENFORCED_SCOPES = old_enf


# fáza 3 (WP3.5): table-driven cez všetky statusy; scope "tennis:h2h" dočasne vynútený
_SCOPE = ("tennis", "h2h")

_STAGE3_CASES = [
    # (status do EVIDENCE, očakávaná trieda, dôvod v reasons/invalid)
    (settlement.VERIFIED, CONFIRMED, None),
    (settlement.UNVERIFIED, PROVISIONAL, "settlement_unverified"),
    (settlement.INCOMPATIBLE, None, "settlement_incompatible"),   # None = INVALID (žiadny tip)
]


def _tennis_pair(eid: str, fam_b: str = "b"):
    a = _ev(f"{eid}:a", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10})
    b = _ev(f"{eid}:b", "tennis", "Zverev", "Alcaraz", {("h2h", "away"): 2.20})
    for q in b.markets["h2h"]["away"]:
        q.bookmaker = fam_b
    ev = _merged2(a, b)
    # "away" má mať iba stávkovku b (inak by si istú nohu stávkovka a vyberala sama)
    ev.markets["h2h"]["away"] = [Quote(fam_b, 2.20, updated=NOW)]
    return ev


def test_stage3_enforcement_table() -> None:
    # plan 11.8 fáza 3: verified -> CONFIRMED, unverified -> PROVISIONAL, incompatible -> INVALID
    old_evidence = dict(settlement.EVIDENCE)
    old_scopes = settlement.ENFORCED_SCOPES
    fams = ("a", "b")
    for status, want_klass, want_reason in _STAGE3_CASES:
        settlement.EVIDENCE = dict(old_evidence)
        settlement.EVIDENCE[("tennis", "h2h", fams)] = status
        settlement.ENFORCED_SCOPES = frozenset({_SCOPE})
        try:
            ev = _tennis_pair(f"s3-{status}")
            ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
            if want_klass is None:
                assert not ops.confirmed and not ops.provisional, (status, ops.confirmed, ops.provisional)
                assert ops.invalid["settlement_incompatible"] == 1, (status, dict(ops.invalid))
            else:
                sb = (ops.confirmed if want_klass == CONFIRMED else ops.provisional)[0]
                assert sb.klass == want_klass, (status, sb.klass)
                assert want_reason is None or want_reason in sb.reasons, (status, sb.reasons)
        finally:
            settlement.EVIDENCE = old_evidence
            settlement.ENFORCED_SCOPES = old_scopes


def test_stage3_outside_scopes_unchanged() -> None:
    # mimo vynúteného rozsahu sa trieda nemení (soccer h2h, aj keď EVIDENCE hovorí incompatible)
    old_evidence = dict(settlement.EVIDENCE)
    old_scopes = settlement.ENFORCED_SCOPES
    settlement.EVIDENCE = dict(old_evidence)
    settlement.EVIDENCE[("soccer", "h2h", ("a", "b"))] = settlement.INCOMPATIBLE
    settlement.ENFORCED_SCOPES = frozenset({_SCOPE})      # len tennis
    try:
        a = _ev("o:a", "soccer", "Liverpool", "West Ham", {("h2h", "home"): 3.4})
        b = _ev("o:b", "soccer", "Liverpool", "West Ham", {("h2h", "draw"): 3.6})
        c = _ev("o:c", "soccer", "Liverpool", "West Ham", {("h2h", "away"): 3.7})
        for q in b.markets["h2h"]["draw"] + c.markets["h2h"]["away"]:
            q.bookmaker = "b"
        ev = _merged2(a, b)
        for o, qs in c.markets["h2h"].items():
            for q in qs:
                ev.add_quote("h2h", o, q)
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
        assert ops.confirmed, "soccer mimo rozsahu musí ostať CONFIRMED aj pri incompatible v tabuľke"
        assert ops.invalid.get("settlement_incompatible", 0) == 0
    finally:
        settlement.EVIDENCE = old_evidence
        settlement.ENFORCED_SCOPES = old_scopes


def test_scope_without_signoff_refused() -> None:
    # WP3.5: rozsah v configu bez SIGNOFFS sa odmietne (log) a nevojde do ENFORCED_SCOPES
    from . import config

    old = config.SETTLEMENT_ENFORCED
    assert settlement_profiles.SIGNOFFS == {}, "SIGNOFFS majú ostať prázdne (žiadne schválenie)"
    config.SETTLEMENT_ENFORCED = ["tennis:h2h"]
    try:
        scopes = settlement.enforced_scopes()
        assert scopes == frozenset(), "rozsah bez SIGNOFFS sa musí odmietnuť"
    finally:
        config.SETTLEMENT_ENFORCED = old
    # schválenie musí niesť approved_by aj approved_at (kto/kedy), inak sa odmietne
    settlement_profiles.SIGNOFFS[_SCOPE] = {"approved_by": "owner"}
    config.SETTLEMENT_ENFORCED = ["tennis:h2h"]
    try:
        assert settlement.enforced_scopes() == frozenset(), "schválenie bez approved_at sa musí odmietnuť"
    finally:
        config.SETTLEMENT_ENFORCED = old
        del settlement_profiles.SIGNOFFS[_SCOPE]
    # úplný záznam (kto + kedy) sa prijme
    settlement_profiles.SIGNOFFS[_SCOPE] = {"approved_by": "owner", "approved_at": "2030-01-01"}
    config.SETTLEMENT_ENFORCED = ["tennis:h2h"]
    try:
        assert settlement.enforced_scopes() == frozenset({_SCOPE})
    finally:
        config.SETTLEMENT_ENFORCED = old
        del settlement_profiles.SIGNOFFS[_SCOPE]
    assert settlement.ENFORCED_SCOPES == frozenset(), "produktívny predvolený stav = nič nevynútené"


def test_production_default_no_enforcement() -> None:
    # akceptačná podmienka: produkčný predvolený stav nevynucuje nič
    assert settlement.ENFORCED_SCOPES == frozenset(), settlement.ENFORCED_SCOPES
    # ...a status pre obvyklý pár je UNVERIFIED, takže sa nič nespája predčasne
    st, risks = settlement.settlement_status("h2h", "tennis", ("Bet365", "Tipos"))
    assert st == settlement.UNVERIFIED and risks, (st, risks)


def test_asymmetric_void_windows_not_verified() -> None:
    # Zhodná hranica a čas hry nestačia: pri odklade môže zostať platná len jedna noha.
    # Fortuna 14.1 (polnoc D+1), TIPOS 14/9 (D+2), Niké 14.1/1 (24 h),
    # PERIX 7.1 a Tipsport 14.1 (12 h), SYNOTtip 13.1 f vs 14.1 (D+1 vs 48 h).
    for sport, market, books in (
        ("handball", "rt_totals_62.5", ("Fortuna", "Tipos")),
        ("handball", "away_rt_totals_34.5", ("Nike", "Tipos")),
        ("basketball", "pts_ah_-8.5", ("Nike", "Tipos")),
        ("basketball", "pts_totals_177.5", ("Fortuna", "Nike")),
        ("basketball", "pts_totals_178.5", ("PERIX", "Fortuna")),
        ("basketball", "1h_pts_totals_90.5", ("PERIX", "Nike")),
        ("soccer", "totals_4.25~totals_4.5", ("Synottip", "Nike")),
        ("soccer", "h2h", ("Stake", "Tipsport", "Tipsport")),
        ("handball", "h2h_regtime", ("Tipsport", "Tipos", "Nike")),
    ):
        status, _ = settlement.settlement_status(market, sport, books)
        assert status in (settlement.UNVERIFIED, settlement.INCOMPATIBLE), (sport, market, books, status)


def run() -> None:
    test_profiles_cite_evidence()
    test_derived_table_deterministic()
    test_derivation_rules()
    test_shadow_report_fixtures()
    test_stage3_enforcement_table()
    test_stage3_outside_scopes_unchanged()
    test_scope_without_signoff_refused()
    test_production_default_no_enforcement()
    test_asymmetric_void_windows_not_verified()
    print("settlement_tests: OK")


if __name__ == "__main__":
    run()
