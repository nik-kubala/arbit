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


def test_settlement_tiers() -> None:
    from .settlement_tiers import settlement_tiers

    # R9 #4012. Pri 62.5 nemôže nastať rovnosť; odklad sa riadi inými pravidlami.
    sem = dict(family="totals", way=2, period="match", scope="regulation",
               unit="goals", line=62.5, side=None, parts=())
    base = dict(source="prematch", fixture="1", market_id="2", selection_id="3",
                event_name="Viking TIF - Elverum", semantics=sem)
    over = dict(base, bookmaker="Tipos", family="Tipos", type_id="25", outcome="over",
                market_name="Celkový počet gólov", selection_name="Nad (62.5)")
    under = dict(base, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0y-05",
                 outcome="under", market_name="Počet gólov v zápase 62.5", selection_name="Menej ako 62.5")

    def check(*legs, market="rt_totals_62.5", sport="handball"):
        return settlement_tiers(sport, market, legs)

    assert check(under, over) == {"completed": "verified", "postponement": "different"}
    for bad in (dict(semantics=None), dict(type_id="27"), dict(family="Nike"), dict(selection_id=""),
                dict(selection_name="Pod (62.5)"), dict(selection_name="Nad (61.5)"),
                dict(market_name="Celkový počet gólov vrátane predĺženia"), dict(source="live"),
                dict(outcome="under"), dict(type_id=None)):
        assert check(dict(over, **bad), under)["completed"] == "unverified", bad
    for key, value in (("unit", "points"), ("scope", "overtime"), ("period", "half1"),
                       ("way", 3), ("parts", [{}]), ("side", "away"), ("line", float("nan"))):
        assert check(dict(over, semantics=dict(sem, **{key: value})), under)["completed"] == "unverified"
    for line in (62.0, 62.25, 62.75):
        changed = dict(sem, line=line)
        assert check(dict(over, semantics=changed, selection_name=f"Nad ({line})"),
                     dict(under, semantics=changed, selection_name=f"Menej ako {line}",
                          market_name=f"Počet gólov v zápase {line}"),
                     market=f"rt_totals_{line}")["completed"] == "unverified"
    assert check(over, under, market="rt_totals_63.5")["completed"] == "unverified"
    assert check(over, under, sport="icehockey")["completed"] == "unverified"
    assert check(over, dict(under, type_id=None))["postponement"] == "different"
    for legs in ((), (over,), (over, over), (over, dict(under, bookmaker="Unknown"))):
        assert check(*legs) == {"completed": "unverified", "postponement": "unverified"}

    # R9 #4101: čiara trhu je z pohľadu domácich, výber hostí má opačné znamienko.
    ah = dict(sem, family="handicap", line=8.5)
    home = dict(base, bookmaker="NikeSK", family="Nike", type_id="409", outcome="home",
                event_name="Viking TIF – Elverum", market_name="Handicap",
                selection_name="Viking TIF +8.5", semantics=ah)
    away = dict(under, type_id="ufo:mtyp:0y-04", outcome="away", semantics=ah,
                market_name="Handicap v zápase 8.5", selection_name="2 -8.5")
    assert check(home, away, market="rt_ah_+8.5")["completed"] == "verified"
    assert check(home, dict(away, selection_name="2 +8.5"), market="rt_ah_+8.5")["completed"] == "unverified"
    shifted = dict(over, selection_name="Nad (63.5)", semantics=dict(sem, line=63.5))
    assert check(shifted, under)["completed"] == "incompatible"
    assert check(shifted, under, market="rt_totals_63.5~rt_totals_62.5")["completed"] == "unverified"

    win = dict(sem, family="winner", line=None, unit=None, way=3)
    one = dict(over, semantics=win, type_id="19", market_name="Zápas", selection_name="1", outcome="home")
    two = dict(under, semantics=win, type_id="ufo:mtyp:00-00", market_name="Výsledok zápasu",
               selection_name="2", outcome="away")
    draw = dict(two, selection_id="4", selection_name="0", outcome="draw")
    assert check(one, draw, two, sport="soccer", market="h2h")["completed"] == "verified"
    for legs in ((one, two), (one, two, two), (one, dict(draw, selection_id="3"), two),
                 (one, dict(draw, fixture="x"), two), (one, dict(draw, semantics=dict(win, scope=[])), two)):
        assert check(*legs, sport="soccer", market="h2h")["completed"] == "unverified"

    pts = dict(sem, scope="overtime", unit="points", line=178.5)
    perix = dict(base, bookmaker="MonacoBetSK", family="PERIX", type_id="150", market_id="150:total=178.5",
                 selection_id="50445", outcome="over", semantics=pts, market_name="Total (incl. overtime)",
                 selection_name="Viac Celkový počet bodov s predĺžením nad")
    low = dict(under, semantics=pts, type_id="ufo:mtyp:0i-07", selection_name="Menej ako 178.5",
               market_name="Počet bodov (vrátane predĺženia) 178.5")
    assert check(perix, low, sport="basketball", market="pts_totals_178.5")["completed"] == "verified"
    for bad in (dict(market_id="150:total=180.5"), dict(selection_name="Menej"), dict(selection_id="50446"),
                dict(semantics=dict(pts, scope="regulation")), dict(semantics=dict(pts, period="half1"))):
        assert check(dict(perix, **bad), low, sport="basketball", market="pts_totals_178.5")["completed"] == "unverified"

    # TIPOS 14/7a: tímový súčet nemusí zahŕňať vlastný gól súpera.
    team = dict(sem, side="home", line=0.5)
    a = dict(over, type_id="27", market_name="Viking TIF celkový počet gólov",
             selection_name="Nad (0.5)", semantics=team)
    b = dict(under, type_id="ufo:mtyp:0y-06", market_name="Viking TIF počet gólov v zápase 0.5",
             selection_name="Menej ako 0.5", semantics=team)
    assert check(a, b, market="home_rt_totals_0.5")["completed"] == "unverified"
    # Aj riadne dokončený zápas môže skončiť remízou bez predĺženia.
    ot = dict(win, way=2, scope="overtime")
    a = dict(one, type_id="13", market_name="Víťaz (vrátane predĺženia)", semantics=ot)
    b = dict(two, type_id="ufo:mtyp:0i-04", market_name="Víťaz zápasu (vrátane predĺženia)", semantics=ot)
    assert check(a, b, sport="basketball", market="h2h")["completed"] == "unverified"
    x = dict(draw, bookmaker="Stake", family="Stake", type_id="1", market_name="1x2", selection_name="Draw")
    assert check(one, x, two, sport="soccer", market="h2h")["completed"] == "verified"
    assert check(one, dict(x, selection_name="remíza"), two, sport="soccer", market="h2h")["completed"] == "unverified"


def test_incompatible_propagates_to_three_bookmakers() -> None:
    # Monotonicity: if (BookA, BookC) is documented INCOMPATIBLE, adding BookB on the 3rd leg
    # of a 3-way market must still report INCOMPATIBLE and reject as INVALID in enforced scopes.
    old_ev = dict(settlement.EVIDENCE)
    old_scopes = settlement.ENFORCED_SCOPES
    try:
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "h2h", ("BookA", "BookC"))] = settlement.INCOMPATIBLE
        settlement.ENFORCED_SCOPES = frozenset({("soccer", "h2h")})
        st3, _ = settlement.settlement_status("h2h", "soccer", ("BookA", "BookB", "BookC"))
        assert st3 == settlement.INCOMPATIBLE, st3
        ev = _ev("m3:a", "soccer", "Home", "Away", {("h2h", "home"): 3.3})
        ev.markets["h2h"]["home"][0].bookmaker = "BookA"
        ev.add_quote("h2h", "draw", Quote("BookB", 3.3, updated=NOW))
        ev.add_quote("h2h", "away", Quote("BookC", 3.3, updated=NOW))
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
        assert not ops.confirmed and not ops.provisional, (ops.confirmed, ops.provisional)
        assert ops.invalid["settlement_incompatible"] == 1, dict(ops.invalid)
    finally:
        settlement.EVIDENCE = old_ev
        settlement.ENFORCED_SCOPES = old_scopes


def test_pair_status_missing_profile_never_verified() -> None:
    # Soundness: if a participating bookmaker has NO profile in PROFILES, pair_status must NEVER
    # certify VERIFIED even when >=2 other participants match and APPROVALS has a record.
    old_profiles = settlement_profiles.PROFILES
    old_appr = dict(settlement_profiles.APPROVALS)
    try:
        settlement_profiles.PROFILES = (
            settlement_profiles._p("A", "tennis", "h2h", ("test",), retirement="void"),
            settlement_profiles._p("D", "tennis", "h2h", ("test",), retirement="void"),
            settlement_profiles._p("E", "tennis", "h2h", ("test",), retirement="loss"),
        )
        settlement_profiles.APPROVALS[("tennis", "h2h", ("A", "B", "D"))] = {
            "approved_by": "test", "approved_at": "2026-12-15",
        }
        # B has no profile -> must stay UNVERIFIED, never VERIFIED
        st = settlement_profiles.pair_status("tennis", "h2h", ("A", "B", "D"), ("retirement",))
        assert st == settlement.UNVERIFIED, st
        # Unsorted or duplicate fams must also be handled soundly
        st_unsorted = settlement_profiles.pair_status("tennis", "h2h", ("D", "B", "A"), ("retirement",))
        assert st_unsorted == settlement.UNVERIFIED, st_unsorted
        st_dup = settlement_profiles.pair_status("tennis", "h2h", ("A", "A"), ("retirement",))
        assert st_dup == settlement.UNVERIFIED, st_dup
        # Documented conflict (A=void vs E=loss) still returns INCOMPATIBLE even if B lacks a profile
        st_conflict = settlement_profiles.pair_status("tennis", "h2h", ("A", "B", "E"), ("retirement",))
        assert st_conflict == settlement.INCOMPATIBLE, st_conflict
    finally:
        settlement_profiles.PROFILES = old_profiles
        settlement_profiles.APPROVALS.clear()
        settlement_profiles.APPROVALS.update(old_appr)


def test_risk_lines_multi_family_axis_markets() -> None:
    # Multi-family axis markets (e.g. dnb+margin, ah+dnb, dc+h2h) must preserve all settlement
    # risk lines opened by their constituent families rather than dropping them to [].
    assert set(settlement.risk_lines("dnb=home~rt_margin=0:0~dnb=away", "icehockey")) >= {
        "regulation_vs_overtime", "postponement",
    }
    assert set(settlement.risk_lines("dnb=home~ah_-0.5=away", "soccer")) >= {
        "regulation_vs_overtime", "postponement",
    }
    assert set(settlement.risk_lines("h2h_regtime=home~dc=X2", "icehockey")) >= {
        "regulation_vs_overtime",
    }
    # Single-family markets retain exact existing behavior
    assert settlement.risk_lines("totals_2.5", "soccer") == []
    assert settlement.risk_lines("h2h", "icehockey") == ["regulation_vs_overtime"]
    assert settlement.risk_lines("h2h", "tennis") == ["retirement", "player_not_starting", "min_duration"]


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
    test_settlement_tiers()
    test_incompatible_propagates_to_three_bookmakers()
    test_pair_status_missing_profile_never_verified()
    test_risk_lines_multi_family_axis_markets()
    print("settlement_tests: OK")


if __name__ == "__main__":
    run()
