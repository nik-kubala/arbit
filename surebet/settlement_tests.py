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
from pathlib import Path

from . import settlement, settlement_profiles
from .arbitrage import classify_opportunities, find_surebets
from .models import CONFIRMED, PROVISIONAL, Quote, Surebet, canonical_event_id

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()
_ROOT = Path(__file__).resolve().parent.parent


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
    # Opätovné odvodenie aj pri nenulovom počte konfliktov.
    fresh = dict(settlement_profiles.compatibility_table())
    assert fresh == dict(settlement_profiles.compatibility_table()), "tabuľka nie je deterministická"
    assert {k for k, v in fresh.items() if v == settlement.VERIFIED} <= settlement_profiles.APPROVALS.keys()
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
    config.SETTLEMENT_ENFORCED = ["tennis:h2h", "basketball:pts_totals"]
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
    from .settlement_tiers import _proof, settlement_tiers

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
    # Unknown roles must not default to the "under" or "away" branches of name matching.
    assert _proof("handball", dict(under, outcome="away")) is None
    assert _proof("handball", dict(away, outcome="under")) is None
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
    # Výslovné OT + overený typ. Každú nohu skúšame aj samostatne.
    for side, tid, title, sid, pick, ft, nk, nk_title, tp in (
        (None, "150", "Total", "50445", perix["selection_name"], "07", "3126",
         "Počet bodov vrátane predĺženia", "183"),
        ("home", "362", "Home total", "50467", "Viac Domáci tím dá viac bodov ako ponúknutý limit s predĺžením",
         "08", "3124", "Viking TIF poč.bodov vrátane predl.", "184"),
        ("away", "364", "Away total", "50479", "Viac Hosť dá viac bodov ako ponúknutý limit s predĺžením",
         "09", "3125", "Elverum počet bodov vrátane predĺ.", "185"),
    ):
        team = {None: "", "home": "Viking TIF ", "away": "Elverum "}[side]
        points = dict(pts, side=side)
        key = (f"{side}_" if side else "") + "pts_totals_178.5"
        mb = dict(perix, semantics=points, type_id=tid, market_id=f"{tid}:total=178.5",
                  market_name=f"{title} (incl. overtime)", selection_id=sid, selection_name=pick)
        f = dict(low, semantics=points, type_id="ufo:mtyp:0i-" + ft,
                 market_name=(team + "počet" if team else "Počet") + " bodov (vrátane predĺženia) 178.5")
        t = dict(over, semantics=points, type_id=tp, selection_name="Nad (178.5)",
                 market_name=(team + "počet" if team else "Počet") + " bodov (vrátane predĺženia)")
        n = dict(low, semantics=points, type_id=nk, bookmaker="NikeSK", family="Nike",
                 market_name="Viking TIF-Elverum:" + ("" if side == "away" else " ") + nk_title)
        assert check(t, n, sport="basketball", market=key)["completed"] == "verified", key
        for high, under_leg in ((mb, f), (mb, n), (t, f)):
            assert check(high, under_leg, sport="basketball", market=key)["completed"] == "verified", key
    for bad in (dict(market_id="150:total=180.5"), dict(selection_name="Menej"), dict(selection_id="50446"),
                dict(semantics=dict(pts, scope="regulation")), dict(semantics=dict(pts, period="half1"))):
        assert check(dict(perix, **bad), low, sport="basketball", market="pts_totals_178.5")["completed"] == "unverified"

    # TIPOS 14/7a + IHF 9:1: vlastný gól sa pripíše súperovi, nie družstvu autora.
    team = dict(sem, side="home", line=0.5)
    a = dict(over, type_id="27", market_name="Viking TIF celkový počet gólov",
             selection_name="Nad (0.5)", semantics=team)
    b = dict(under, type_id="ufo:mtyp:0y-06", market_name="Viking TIF počet gólov v zápase 0.5",
             selection_name="Menej ako 0.5", semantics=team)
    assert check(a, b, market="home_rt_totals_0.5")["completed"] == "verified"
    # Dvojcestný víťaz pri výslovnom OT, nie remíza v RT.
    ot = dict(win, way=2, scope="overtime")
    a = dict(one, type_id="13", market_name="Víťaz (vrátane predĺženia)", semantics=ot)
    b = dict(two, type_id="ufo:mtyp:0i-04", market_name="Víťaz zápasu (vrátane predĺženia)", semantics=ot)
    assert check(a, b, sport="basketball", market="h2h")["completed"] == "verified"
    x = dict(draw, bookmaker="Stake", family="Stake", type_id="1", market_name="1x2", selection_name="Draw")
    assert check(one, x, two, sport="soccer", market="h2h")["completed"] == "verified"
    assert check(one, dict(x, selection_name="remíza"), two, sport="soccer", market="h2h")["completed"] == "unverified"


def test_incompatible_propagates_to_three_bookmakers() -> None:
    # Monotonicity (BUG-04): if (BookA, BookC) is documented INCOMPATIBLE, adding BookB on the 3rd leg
    # of a 3-way market (or 4th book, or composite axis market) must still report INCOMPATIBLE and
    # reject as INVALID in enforced scopes.
    old_ev = dict(settlement.EVIDENCE)
    old_scopes = settlement.ENFORCED_SCOPES
    try:
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "h2h", ("BookA", "BookC"))] = settlement.INCOMPATIBLE
        settlement.EVIDENCE[("soccer", "dnb", ("BookA", "BookC"))] = settlement.INCOMPATIBLE
        settlement.ENFORCED_SCOPES = frozenset({("soccer", "h2h")})
        st3, _ = settlement.settlement_status("h2h", "soccer", ("BookA", "BookB", "BookC"))
        assert st3 == settlement.INCOMPATIBLE, st3
        # Even if a 3-book entry were explicitly marked VERIFIED, pairwise INCOMPATIBLE still wins
        settlement.EVIDENCE[("soccer", "h2h", ("BookA", "BookB", "BookC"))] = settlement.VERIFIED
        st3_override, _ = settlement.settlement_status("h2h", "soccer", ("BookA", "BookB", "BookC"))
        assert st3_override == settlement.INCOMPATIBLE, st3_override
        # 4-bookmaker subset propagation
        st4, _ = settlement.settlement_status("h2h", "soccer", ("BookA", "BookB", "BookC", "BookD"))
        assert st4 == settlement.INCOMPATIBLE, st4
        # Multi-family axis market propagates constituent family INCOMPATIBLE
        st_axis, _ = settlement.settlement_status("dnb=home~ah_-0.5=away", "soccer", ("BookA", "BookB", "BookC"))
        assert st_axis == settlement.INCOMPATIBLE, st_axis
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
    # Soundness (BUG-05): if a participating bookmaker has NO profile in PROFILES, pair_status must NEVER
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
    # Multi-family axis markets (BUG-06: e.g. dnb+margin, ah+dnb, dc+h2h) must preserve all settlement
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


def test_settlement_tiers_citations_and_integrity() -> None:
    from pathlib import Path
    from . import settlement_tiers as st

    root = Path(__file__).resolve().parent.parent
    assert len(st._RULES) == 7, sorted(st._RULES)
    total = 0
    for sport, tbl in st._RULES.items():
        by_market: dict[str, set[str]] = {}
        for (book, tid, mk), rule in tbl.items():
            total += 1
            assert book in st._BOOKS, (sport, book, tid, mk)
            assert rule.title.strip(), (sport, book, tid, mk)
            assert rule.citation.strip() and ("HP " in rule.citation or "Stake Soccer" in rule.citation), (
                sport, book, tid, mk, rule.citation)
            assert "surebet/" in rule.citation or "docs/" in rule.citation, (sport, book, tid, mk, rule.citation)
            # Every concrete file reference (without wildcard/brace) must exist in the repository
            for tok in rule.citation.replace("[", " ").replace("]", " ").replace(";", " ").split():
                path_part = tok.split(":", 1)[0]
                if path_part.startswith(("surebet/", "docs/")) and "*" not in path_part and "{" not in path_part:
                    assert (root / path_part).exists(), f"Missing cited repo file: {path_part}"
            if book == "MonacoBetSK":
                from .markets import combo_outcomes
                assert (sport, tid) in st._PERIX, f"Missing _PERIX for {(sport, tid)}"
                perix = st._PERIX[(sport, tid)]
                if mk.startswith("x:"):
                    parts_ex = "&".join(f"{p}_5.5" if p.endswith("totals") else p for p in mk[2:].split("&"))
                    want_roles = set(combo_outcomes("x:" + parts_ex) or ())
                    assert want_roles and set(perix) == want_roles, (sport, tid, mk, set(perix), want_roles)
                elif mk == "dc" or mk.endswith("_dc"):
                    assert set(perix) == {"1X", "12", "X2"}, (sport, tid, perix)
                elif mk == "dnb" or mk.endswith("_dnb"):
                    assert set(perix) == {"home", "away"}, (sport, tid, perix)
                elif mk == "home_range":
                    assert set(perix) == {"0:0", "1:1", "2:2", "3:"}
                elif mk.endswith(("h2h", "h2h_regtime")) and sport not in ("tabletennis", "volleyball") and tid != "140":
                    assert set(perix) == {"home", "draw", "away"}, (sport, tid, perix)
                elif "btts" in mk:
                    assert set(perix) == {"yes", "no"}, (sport, tid, perix)
                elif "ah" in mk:
                    assert set(perix) == {"home", "away"}, (sport, tid, perix)
                elif "totals" in mk:
                    assert set(perix) == {"over", "under"}, (sport, tid, perix)
                else:
                    assert set(perix) == {"home", "away"}, (sport, tid, perix)
            by_market.setdefault(mk, set()).add(book)
        for mk, books in by_market.items():
            assert len(books) >= 2, f"Unpaired market in _RULES: {sport} {mk} {books}"
    assert total >= 330, total


def test_settlement_tiers_3way_incompatible_propagation() -> None:
    from .settlement_tiers import settlement_tiers

    win_ft = dict(family="winner", way=3, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    win_1h = dict(win_ft, period="half1")
    base = dict(source="prematch", fixture="1", market_id="2", selection_id="3", event_name="Alpha - Beta")
    t_home = dict(base, bookmaker="Tipos", family="Tipos", type_id="19", outcome="home",
                  market_name="Zápas", selection_name="1", semantics=win_ft)
    f_1h_away = dict(base, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-2d", outcome="away",
                     market_name="Výsledok 1. polčasu", selection_name="2", semantics=win_1h)
    f_ft_away = dict(base, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-00", outcome="away",
                     market_name="Výsledok zápasu", selection_name="2", semantics=win_ft)
    unproven_draw = dict(base, bookmaker="NikeSK", family="Nike", type_id=None, outcome="draw",
                         market_name="Zápas", selection_name="remíza", semantics=win_ft)
    unknown_draw = dict(base, bookmaker="UnknownBook", family="Unknown", type_id="99", outcome="draw",
                        market_name="Zápas", selection_name="X", semantics=win_ft)

    # Proven conflict (Tipos match h2h vs Fortuna 1st half h2h) MUST stay INCOMPATIBLE even with unproven/unknown 3rd leg
    res1 = settlement_tiers("soccer", "h2h", [t_home, unproven_draw, f_1h_away])
    assert res1 == {"completed": "incompatible", "postponement": "different"}, res1
    res2 = settlement_tiers("soccer", "h2h", [t_home, unknown_draw, f_1h_away])
    assert res2 == {"completed": "incompatible", "postponement": "different"}, res2
    # Two agreeing proven legs + 1 unknown/unproven leg MUST stay UNVERIFIED (never VERIFIED)
    res3 = settlement_tiers("soccer", "h2h", [t_home, unknown_draw, f_ft_away])
    assert res3 == {"completed": "unverified", "postponement": "different"}, res3
    # A malformed third leg is missing evidence, not a reason to drop two existing proofs.
    for missing in (None, [], {}, {"bookmaker": None}, {"bookmaker": []}):
        for index in range(3):
            for away, expected in ((f_1h_away, "incompatible"), (f_ft_away, "unverified")):
                legs = [t_home, away]
                legs.insert(index, missing)
                result = settlement_tiers("soccer", "h2h", legs)
                assert result == {"completed": expected, "postponement": "different"}, result
    # Spoločné pravidlo 12/48/12 nezaručuje rovnakú opravu výsledku.
    mb_home = dict(base, bookmaker="MonacoBetSK", family="PERIX", type_id="552", market_id="552:NULL",
                   selection_id="1", outcome="home", market_name="1x2", selection_name="$h vyhrá", semantics=win_ft)
    mb_draw = dict(mb_home, selection_id="2", outcome="draw", selection_name="Remíza")
    tp_away = dict(base, source="prematch-cdp", bookmaker="TipsportSK", family="Tipsport", type_id="WINNER_3W-1/1",
                   outcome="away", market_name="Výsledok zápasu", selection_name="Beta", semantics=win_ft)
    res4 = settlement_tiers("soccer", "h2h", [mb_home, mb_draw, tp_away])
    assert res4 == {"completed": "verified", "postponement": "different"}, res4
    # Len syntetický dôkaz úplnej zhody. Reálne HP nedokladajú opakovanie ani zmenu dejiska.
    from dataclasses import replace
    from unittest.mock import patch
    rules = settlement_profiles.POSTPONEMENT
    full = replace(rules["Tipsport"], abandonment="void undecided", replay="void", venue="void", correction="24h",
                   scopes=frozenset({("soccer", "h2h")}))
    with patch.dict(rules, {"Tipsport": full, "PERIX": replace(full, citation="test B")}):
        def tier(away=tp_away):
            return settlement_tiers("soccer", "h2h", [mb_home, mb_draw, away])["postponement"]
        assert tier() == "verified"
        for sport, key in (("icehockey", "h2h"), ("soccer", "1h_h2h"), ("soccer", "h2h_regtime")):
            assert settlement_profiles.postponement_status(sport, key, {"Tipsport", "PERIX"}) == "unverified"
        assert tier(dict(tp_away, source="live")) == "unverified"
        assert tier(dict(tp_away, type_id=None)) == "unverified"
        assert settlement.settlement_status("h2h", "soccer", ("Tipsport", "PERIX"))[0] == "unverified"
        for field in ("window", "interruption", "missing_result", "abandonment", "replay", "venue", "correction"):
            rules["PERIX"] = replace(full, **{field: None})
            assert tier() == "unverified", field
            rules["PERIX"] = replace(full, **{field: "other"})
            assert tier() == "different", field
        rules["PERIX"] = replace(full, citation="")
        assert tier() == "unverified"
    for bad in (dict(source="live"), dict(family="PERIX"), dict(type_id=None),
                dict(outcome="draw"), dict(semantics=win_1h), dict(market_name="Víťaz vrátane predĺženia")):
        assert settlement_tiers("soccer", "h2h", [mb_home, mb_draw, dict(tp_away, **bad)]) == {
            "completed": "unverified", "postponement": "unverified" if "source" in bad or "family" in bad else "different",
        }, bad
    # Same-bookmaker 3-leg conflicting proven markets + another bookmaker MUST still return INCOMPATIBLE
    f_ft_home = dict(f_ft_away, outcome="home", selection_id="31", selection_name="1")
    res5 = settlement_tiers("soccer", "h2h", [f_ft_home, f_1h_away, t_home])
    assert res5 == {"completed": "incompatible", "postponement": "different"}, res5
    # Whitespace-only team name in event_name and negative totals line MUST never verify
    ws_leg = dict(f_ft_away, event_name="   - Beta")
    assert settlement_tiers("soccer", "h2h", [t_home, ws_leg])["completed"] == "unverified"
    neg_sem = dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=-0.5, side=None, parts=())
    neg_t = dict(base, bookmaker="Tipos", family="Tipos", type_id="25", outcome="over",
                 market_name="Celkový počet gólov", selection_name="Nad (-0.5)", semantics=neg_sem)
    neg_f = dict(base, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-0u", outcome="under",
                 market_name="Počet gólov -0.5", selection_name="Menej ako -0.5", semantics=neg_sem)
    assert settlement_tiers("soccer", "totals_-0.5", [neg_t, neg_f])["completed"] == "unverified"


def test_settlement_tiers_promoted_real_fixtures_and_negative_ledger() -> None:
    import gzip
    from dataclasses import asdict
    from pathlib import Path
    from . import settlement_tiers as st
    from .bookmakers.fortuna import tests as ftests
    from .bookmakers.monacobet import mapping as mm
    from .bookmakers.nike import mapping as nm
    from .bookmakers.synottip import tests as stests
    from .bookmakers.tipos import tests as ttests
    from .bookmakers.tipsport import mapping as tpm, native_detail
    from .ingestion.semantics import engine_market

    def leg_of(book, fx, m, s):
        return {
            "bookmaker": book, "family": st._BOOKS[book][0],
            "source": "prematch-cdp" if book == "TipsportSK" else "prematch",
            "fixture": fx.id, "market_id": m.id, "selection_id": s.id,
            "event_name": fx.name, "market_name": m.name, "selection_name": s.name,
            "type_id": m.type_id, "outcome": s.role,
            "tipsport_total_pair": m.extra.get("tipsport_total_pair"),
            "semantics": asdict(m.semantics) if m.semantics else None,
        }

    # Verify EVERY selection of EVERY rule-covered market in real recorded fixtures passes _proof()
    from .markets import combo_parts as _combo_parts, parse as _parse_key
    real_by_key: dict[tuple[str, str], dict[str, dict[str, dict]]] = {}
    def ingest(book, fxs):
        for fx in fxs:
            if fx.sport not in st._RULES:
                continue
            for m in fx.markets:
                if not m.semantics or m.semantics.family not in st._ALLOWED_FAMILIES:
                    continue
                sem = m.semantics
                if sem.family == "handicap" and sem.way == 3:
                    if sem.scope != "regulation" or sem.line is None or not float(sem.line).is_integer() or sem.line == 0:
                        continue
                elif sem.family == "combo":
                    if any(p.scope != "regulation" or p.side is not None
                           or (p.family == "totals" and (p.line is None or p.line % 1 != 0.5 or p.line <= 0))
                           for p in sem.parts):
                        continue
                elif sem.line is not None and sem.line % 1 != 0.5:
                    continue
                k, _ = engine_market(fx.sport, sem)
                if not k:
                    continue
                if sem.family == "combo":
                    sub = _combo_parts(k)
                    if not sub:
                        continue
                    base = "x:" + "&".join(p.rsplit("_", 1)[0] if _parse_key(p).line is not None else p for p in sub)
                else:
                    base = k if sem.line is None else k.rsplit("_", 1)[0]
                in_rules = (book, m.type_id, base) in st._RULES[fx.sport]
                for s in m.selections:
                    if not s.role:
                        continue
                    lg = leg_of(book, fx, m, s)
                    got = st._proof(fx.sport, lg)
                    if (book == "Tipos" and sem.family == "handicap" and sem.way == 2 and s.role == "home"
                            and (fx.sport, m.type_id, base) != ("basketball", "182", "pts_ah")):
                        assert got is None  # rozpor 11/8/d pri polke domácich
                    elif in_rules:
                        assert got is not None, (book, fx.sport, m.type_id, base, m.name, s.name)
                        assert st._proof(fx.sport, dict(lg, outcome="invalid")) is None, (book, m.type_id, s.role)
                        real_by_key.setdefault((fx.sport, base), {}).setdefault(book, {}).setdefault(s.role, lg)
                    else:
                        assert got is None, f"Negative-ledger leak: {(book, fx.sport, m.type_id, base)}"

    ingest("FortunaSK", [fx for name, fxs in ftests.recorded() if "live" not in name for fx in fxs])
    ingest("Tipos", [fx for name, fxs in ttests.recorded() if "live" not in name for fx in fxs])
    ingest("Synottip", [fx for name, fxs in stests.recorded() if "live" not in name for fx in fxs])
    nike_fxs = []
    d1 = json.loads(gzip.open(_ROOT / "surebet/bookmakers/nike/fixtures/prematch.json.gz", "rt", encoding="utf-8").read())
    for det in d1["details"]:
        bets = det.get("bets") or []
        for ev in det.get("sportEvents") or []:
            ev_bets = [b for b in bets if str(b.get("sportEventId")) == str(ev.get("sportEventId"))]
            nike_fxs.append(nm.prematch_fixture(ev, ev_bets, 1000.0, "/futbal", complete=True))
    d2 = json.loads(gzip.open(_ROOT / "surebet/bookmakers/nike/fixtures/prematch-extra.json.gz", "rt", encoding="utf-8").read())
    smap = {"icehockey": "/hokej", "basketball": "/basketbal", "handball": "/hadzana",
            "tennis": "/tenis", "volleyball": "/volejbal", "tabletennis": "/stolny-tenis", "soccer": "/futbal"}
    for row in d2["fixtures"]:
        nike_fxs.append(nm.prematch_fixture(row["event"], row["bets"], 1000.0, smap.get(row["sport"], row["sport"]), complete=True))
    ingest("NikeSK", nike_fxs)
    labels = json.loads((_ROOT / "surebet/bookmakers/monacobet/fixtures/labels.json").read_text())
    mb_fxs = []
    for fname in ("detail.json", "indoor.json", "overview.json"):
        raw = json.loads((_ROOT / f"surebet/bookmakers/monacobet/fixtures/{fname}").read_text())
        items = raw if isinstance(raw, list) else raw.get("esMatches") or [raw]
        for it in items:
            mb_fxs.append(mm.fixture(it, labels, 1000.0, True))
    ingest("MonacoBetSK", mb_fxs)
    tp_fxs = []
    for p in ("surebet/bookmakers/tipsport/fixtures/replay/detail_control_8485447.trim.json",
              "surebet/tipsport_feed/fixtures/prematch/match_detail_8424987.json"):
        raw = json.loads((_ROOT / p).read_text())
        res = native_detail.parse_detail(raw.get("body", raw), 1000.0)
        row = next(x for x in res if isinstance(x, dict) and "markets" in x)
        tp_fxs.append(tpm.fixture(row, live=False, confirmed_at=1000.0, max_age=300.0, complete=True, transport="prematch-cdp"))
    ingest("TipsportSK", tp_fxs)

    # Confirm representative cross-book pairs across ALL 7 sports including MonacoBet opposite directions
    def assert_pair(sport, market, leg_a, leg_b, *, want_postp):
        res = st.settlement_tiers(sport, market, [leg_a, leg_b])
        assert res["completed"] == "verified", (sport, market, res)
        assert res["postponement"] == want_postp, (sport, market, res)

    # 1. Soccer AH: FortunaSK 00-0b (home +0.5) vs MonacoBetSK 604 (away -0.5) & NikeSK 458 (double-space away)
    sem_ah = dict(family="handicap", way=2, period="match", scope="regulation", unit="goals", line=0.5, side=None, parts=())
    b = dict(source="prematch", fixture="1", market_id="2", selection_id="3", event_name="Alpha - Beta", semantics=sem_ah)
    f_ah_h = dict(b, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-0b", outcome="home",
                  market_name="Handicap +0.5", selection_name="Alpha (+0.5)")
    mb_ah_a = dict(b, bookmaker="MonacoBetSK", family="PERIX", type_id="604", market_id="604:hcp=0.5",
                   selection_id="53878", outcome="away", market_name="Handicap",
                   selection_name="$a vyhráva na základe handicapu")
    nk_ah_a = dict(b, bookmaker="NikeSK", family="Nike", type_id="458", outcome="away",
                   market_name="Handicap", selection_name="Beta  -0.5")
    sy_ah_a = dict(b, bookmaker="Synottip", family="Synottip", type_id="24", outcome="away",
                   market_name="Handicap", selection_name="Tím 2 (-0.5)")
    assert_pair("soccer", "ah_+0.5", f_ah_h, mb_ah_a, want_postp="different")
    assert_pair("soccer", "ah_+0.5", f_ah_h, nk_ah_a, want_postp="different")
    assert_pair("soccer", "ah_+0.5", f_ah_h, sy_ah_a, want_postp="unverified")

    # 2. MonacoBet opposite direction (under / no / away) now works too
    sem_tot = dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=2.5, side=None, parts=())
    t_over = dict(b, semantics=sem_tot, bookmaker="Tipos", family="Tipos", type_id="25", outcome="over",
                  market_name="Celkový počet gólov", selection_name="Nad (2.5)")
    mb_under = dict(b, semantics=sem_tot, bookmaker="MonacoBetSK", family="PERIX", type_id="610",
                    market_id="610:total=2.5", selection_id="228", outcome="under", market_name="Total",
                    selection_name="Bude menej gólov ako ponuknutý limit")
    assert_pair("soccer", "totals_2.5", t_over, mb_under, want_postp="different")

    # R24: priame výbery 0.5..6.5 (aj suspendovaný trh je dôkazom významu, nie ponuky).
    tp = tp_fxs[0]
    totals = {m.semantics.line: m for m in tp.markets if m.type_id == "ASIAN_TOTAL-1/1" and m.semantics}
    assert set(totals) == {x + 0.5 for x in range(7)}
    for line, market in totals.items():
        under, over = sorted((leg_of("TipsportSK", tp, market, s) for s in market.selections),
                             key=lambda leg: leg["outcome"] == "over")
        peer = dict(t_over, semantics=dict(sem_tot, line=line), selection_name=f"Nad ({line})")
        assert_pair("soccer", f"totals_{line}", under, peer, want_postp="different")
        if line == 2.5:
            tp_under, tp_over = under, over
    for peer, postponement in (
        (dict(t_over, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-0u",
              market_name="Počet gólov 2.5", selection_name="Viac ako 2.5"), "different"),
        (dict(t_over, bookmaker="NikeSK", family="Nike", type_id="3675",
              market_name="Alpha - Beta Počet gólov", selection_name="viac ako 2.5"), "different"),
        (dict(t_over, bookmaker="Synottip", family="Synottip"), "different"),
    ):
        assert_pair("soccer", "totals_2.5", tp_under, peer, want_postp=postponement)
    # R43: neskoršia oprava ostáva rizikom, nie vetom dohrania.
    assert st.settlement_tiers("soccer", "totals_2.5", [tp_over, mb_under]) == {
        "completed": "verified", "postponement": "different",
    }
    legacy = tp_under.copy()
    legacy.pop("tipsport_total_pair")
    assert st.settlement_tiers("soccer", "totals_2.5", [mb_under, dict(tp_over, tipsport_total_pair=False)]) == {
        "completed": "unverified", "postponement": "different",
    }
    assert st.settlement_tiers("soccer", "totals_2.5", [legacy, t_over])["completed"] == "unverified"
    for field, variants in {
        "tipsport_total_pair": [None, False, 1, "true", {}],
        "type_id": ["ASIAN_TOTAL_15", "ASIAN_TOTAL_25", "ASIAN_TOTAL_35", "ASIAN_TOTAL-1/2",
                    "ASIAN_TOTAL-2/2", "ASIAN_TOTAL-1/0", "TOTAL_PARTICIPANT-1/1", "ASIAN_HANDICAP_2W_HOME-1/1"],
        "market_name": ["Počet gólov v zápase vrátane predĺženia"],
        "selection_name": ["Menej ako 2.50", "menej ako 2.5", "Menej  ako 2.5", "Viac ako 2.5"],
        "source": ["prematch", "live"],
    }.items():
        for value in variants:
            assert st._proof("soccer", {**tp_under, field: value}) is None, (field, value)
    for line in (-0.5, 1.0, 2.0, 2.75, 3.25):
        assert st._proof("soccer", dict(tp_under, semantics=dict(sem_tot, line=line),
                                        selection_name=f"Menej ako {line}")) is None
    for sport in ("icehockey", "tennis"):
        assert st._proof(sport, tp_under) is None
    f35 = dict(t_over, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-0u",
               market_name="Počet gólov 3.5", selection_name="Viac ako 3.5", semantics=dict(sem_tot, line=3.5))
    unknown = dict(t_over, bookmaker="Stake", family="Stake", type_id="?")
    assert st.settlement_tiers("soccer", "totals_2.5", [tp_under, f35, unknown])["completed"] == "incompatible"
    interval = dict(t_over, semantics=dict(sem_tot, family="range", way=1, line=None),
                    type_id="32", market_name="Rozpätie gólov", selection_name="0-2", outcome="0:2")
    assert_pair("soccer", "range=0:2~totals_2.5=over", interval, tp_over, want_postp="different")
    half = dict(interval, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-29",
                market_name="1.poločas: multigóly", semantics=dict(interval["semantics"], period="half1"))
    assert st.settlement_tiers("soccer", "1h_range=0:2~totals_2.5=over", [half, tp_over])["completed"] == "incompatible"

    # R24 Niké: presné názvy a roly z oboch natívnych tabuliek, iba úplné osi.
    nike_ranges = {}
    for fx in nike_fxs:
        for m in fx.markets:
            if m.type_id in ("3727", "3728") and fx.sport == "soccer":
                nike_ranges[m.type_id] = {s.name: leg_of("NikeSK", fx, m, s) for s in m.selections}
    for typ, names, line in (("3727", ("0-1", "2-3", "4-6", "7+"), 1.5),
                             ("3728", ("0", "1", "2", "3", "4", "5", "6+"), 0.5)):
        bucket = nike_ranges[typ]
        assert set(bucket) == set(names)
        low = bucket[names[0]]
        peer = dict(t_over, semantics=dict(sem_tot, line=line), selection_name=f"Nad ({line})")
        axis = f"range={low['outcome']}~totals_{line}=over"
        assert_pair("soccer", axis, low, peer, want_postp="different")
        assert st.settlement_tiers("soccer", "range", [low, interval])["completed"] == "unverified"
        assert st.settlement_tiers("soccer", f"range={low['outcome']}~totals_2.5=over",
                                   [low, t_over])["completed"] == "unverified"
        assert st.settlement_tiers("soccer", axis, [low, half])["completed"] == "incompatible"
        for bad in (dict(low, market_name=low["market_name"] + " 1. polčas"),
                    dict(low, selection_name="0-2", outcome="0:2"), dict(low, outcome="1:2"),
                    dict(low, type_id="3727" if typ == "3728" else "3728")):
            assert st._proof("soccer", bad) is None

    # 3. Icehockey 60-min regulation (h2h_regtime, rt_totals, rt_ah, p1_btts)
    sem_ih_w = dict(family="winner", way=3, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    ih_f = dict(b, semantics=sem_ih_w, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0w-00",
                outcome="home", market_name="Výsledok zápasu", selection_name="1")
    ih_n = dict(b, semantics=sem_ih_w, bookmaker="NikeSK", family="Nike", type_id="363",
                outcome="draw", market_name="Zápas", selection_name="remíza")
    ih_tp = dict(b, source="prematch-cdp", semantics=sem_ih_w, bookmaker="TipsportSK", family="Tipsport",
                 type_id="WINNER_WHOLE_MATCH", outcome="away", market_name="WINNER_WHOLE_MATCH", selection_name="2")
    assert st.settlement_tiers("icehockey", "h2h_regtime", [ih_f, ih_n, ih_tp]) == {
        "completed": "verified", "postponement": "different",
    }
    sem_ih_ah = dict(family="handicap", way=2, period="match", scope="regulation", unit="goals", line=-1.5, side=None, parts=())
    assert_pair("icehockey", "rt_ah_-1.5",
                dict(b, semantics=sem_ih_ah, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0w-04",
                     outcome="home", market_name="Handicap v zápase -1.5", selection_name="1 (-1.5)"),
                dict(b, semantics=sem_ih_ah, bookmaker="Synottip", family="Synottip", type_id="24",
                     outcome="away", market_name="Handicap", selection_name="Tím 2 (+1.5)"),
                want_postp="unverified")

    # 4. Tennis h2h & set1_h2h (postponement MUST remain unverified, never different/verified!)
    sem_na2 = dict(family="winner", way=2, period="match", scope="na", unit=None, line=None, side=None, parts=())
    assert_pair("tennis", "h2h",
                dict(b, semantics=sem_na2, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0x-01",
                     outcome="home", market_name="Víťaz zápasu", selection_name="1"),
                dict(b, semantics=sem_na2, bookmaker="Tipos", family="Tipos", type_id="2",
                     outcome="away", market_name="Víťaz zápasu", selection_name="2"),
                want_postp="unverified")
    sem_s1 = dict(sem_na2, period="set1")
    assert_pair("tennis", "set1_h2h",
                dict(b, semantics=sem_s1, bookmaker="NikeSK", family="Nike", type_id="235",
                     outcome="home", market_name="1.set", selection_name="Alpha"),
                dict(b, semantics=sem_s1, bookmaker="Tipos", family="Tipos", type_id="6",
                     outcome="away", market_name="1. set - Víťaz", selection_name="2"),
                want_postp="unverified")

    # 5. Volleyball set1_h2h & set1_pts_totals (immune to golden set!)
    assert_pair("volleyball", "set1_h2h",
                dict(b, semantics=sem_s1, bookmaker="NikeSK", family="Nike", type_id="217",
                     outcome="home", market_name="1.set", selection_name="Alpha"),
                dict(b, semantics=sem_s1, bookmaker="Tipos", family="Tipos", type_id="6",
                     outcome="away", market_name="1. set - Víťaz", selection_name="2"),
                want_postp="different")
    sem_vs1 = dict(family="totals", way=2, period="set1", scope="na", unit="points", line=45.5, side=None, parts=())
    assert_pair("volleyball", "set1_pts_totals_45.5",
                dict(b, semantics=sem_vs1, bookmaker="NikeSK", family="Nike", type_id="230",
                     outcome="over", market_name="Alpha - Beta: počet bodov 1.set", selection_name="viac ako 45.5"),
                dict(b, semantics=sem_vs1, bookmaker="Tipos", family="Tipos", type_id="266",
                     outcome="under", market_name="1. set - Počet bodov", selection_name="Pod (45.5)"),
                want_postp="different")

    # 6. Tabletennis h2h & pts_totals (postponement MUST remain unverified!)
    sem_tt_pts = dict(family="totals", way=2, period="match", scope="na", unit="points", line=74.5, side=None, parts=())
    assert_pair("tabletennis", "pts_totals_74.5",
                dict(b, semantics=sem_tt_pts, bookmaker="Tipos", family="Tipos", type_id="197",
                     outcome="over", market_name="Celkový počet bodov", selection_name="Nad (74.5)"),
                dict(b, semantics=sem_tt_pts, bookmaker="MonacoBetSK", family="PERIX", type_id="382",
                     market_id="382:total=74.5", selection_id="50885", outcome="under",
                     market_name="Total points", selection_name="over/under poena minus"),
                want_postp="unverified")

    # 7. NEGATIVE LEDGER: EVERY forbidden trap MUST stay completed="unverified"
    # 7a. TIPOS 11/8/d: bod 2 pre domácich sa na hostí nevzťahuje.
    tipos_ah = dict(b, semantics=sem_ah, bookmaker="Tipos", family="Tipos", type_id="24", outcome="away",
                    market_name="Handicap", selection_name="Tím 2 (-0.5)")
    assert_pair("soccer", "ah_+0.5", f_ah_h, tipos_ah, want_postp="different")
    # 7b. TIPOS team goal totals (čl. 14/7a own goals)
    sem_ht = dict(sem_tot, side="home", line=1.5)
    assert st.settlement_tiers("soccer", "home_totals_1.5", [
        dict(b, semantics=sem_ht, bookmaker="Tipos", family="Tipos", type_id="27", outcome="over",
             market_name="Alpha celkový počet gólov", selection_name="Nad (1.5)"),
        dict(b, semantics=sem_ht, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:00-10", outcome="under",
             market_name="Alpha počet gólov 1.5", selection_name="Menej ako 1.5"),
    ])["completed"] == "verified"
    # 7c. Icehockey OT/SO (do rozhodnutia)
    sem_ih_ot = dict(family="winner", way=2, period="match", scope="overtime", unit=None, line=None, side=None, parts=())
    assert st.settlement_tiers("icehockey", "h2h", [
        dict(b, semantics=sem_ih_ot, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0w-0d",
             outcome="home", market_name="Víťaz zápasu do rozhodnutia", selection_name="1"),
        dict(b, semantics=sem_ih_ot, bookmaker="Tipos", family="Tipos", type_id="100",
             outcome="away", market_name="Víťaz (vrátane predĺženia a nájazdov)", selection_name="2"),
    ])["completed"] == "verified"
    # 7d. Volleyball match-level (golden set risk)
    assert st.settlement_tiers("volleyball", "h2h", [
        dict(b, semantics=sem_na2, bookmaker="NikeSK", family="Nike", type_id="366",
             outcome="home", market_name="Víťaz zápasu", selection_name="Alpha"),
        dict(b, semantics=sem_na2, bookmaker="Tipos", family="Tipos", type_id="2",
             outcome="away", market_name="Víťaz zápasu", selection_name="2"),
    ])["completed"] == "verified"
    # 7e. Zápasový súčet nie je hráčsky súčet.
    sem_tg = dict(family="totals", way=2, period="match", scope="na", unit="games", line=22.5, side=None, parts=())
    assert st.settlement_tiers("tennis", "games_totals_22.5", [
        dict(b, semantics=sem_tg, bookmaker="NikeSK", family="Nike", type_id="243",
             outcome="over", market_name="Alpha - Beta: Počet gemov", selection_name="viac ako 22.5"),
        dict(b, semantics=sem_tg, bookmaker="Tipos", family="Tipos", type_id="4",
             outcome="under", market_name="Celkový počet gemov", selection_name="Pod (22.5)"),
    ])["completed"] == "unverified"
    # 7f. SYNOTtip basketball OT handicap (HP lacks OT points clause)
    sem_b_ah = dict(family="handicap", way=2, period="match", scope="overtime", unit="points", line=-4.5, side=None, parts=())
    assert st.settlement_tiers("basketball", "pts_ah_-4.5", [
        dict(b, semantics=sem_b_ah, bookmaker="NikeSK", family="Nike", type_id="3127",
             outcome="home", market_name="Alpha-Beta Handicap vrátane predĺženia", selection_name="Alpha -4.5"),
        dict(b, semantics=sem_b_ah, bookmaker="Synottip", family="Synottip", type_id="182",
             outcome="away", market_name="Handicap (vrátane predĺženia)", selection_name="Tím 2 (+4.5)"),
    ])["completed"] == "verified"
    # 7g. Stake non-soccer-1x2 (rules not in repo)
    assert st.settlement_tiers("soccer", "totals_2.5", [
        t_over,
        dict(b, semantics=sem_tot, bookmaker="Stake", family="Stake", type_id="18",
             outcome="under", market_name="Total", selection_name="under 2.5"),
    ])["completed"] == "unverified"
    # 7h. Tipsport explicit half-time
    assert st.settlement_tiers("soccer", "1h_h2h", [
        dict(b, source="prematch-cdp", semantics=dict(sem_ih_w, period="half1"), bookmaker="TipsportSK",
             family="Tipsport", type_id="WINNER_3W-1/2", outcome="home",
             market_name="Výsledok 1. polčasu", selection_name="Alpha"),
        dict(b, semantics=dict(sem_ih_w, period="half1"), bookmaker="Tipos", family="Tipos", type_id="64",
             outcome="draw", market_name="1. polčas", selection_name="X"),
        dict(b, semantics=dict(sem_ih_w, period="half1"), bookmaker="Tipos", family="Tipos", type_id="64",
             selection_id="4", outcome="away", market_name="1. polčas", selection_name="2"),
    ])["completed"] == "verified"


def test_combo_settlement_incompatibility_propagation() -> None:
    # R19-COMBO-SETTLEMENT-3: x:* combos MUST expand to ["combo", *constituent_families] in market_families()
    # so pairwise/subset INCOMPATIBLE on any constituent family propagates to 2-book & 3-book combos
    # and BUG-06 risk_lines() are preserved across constituent families.
    assert settlement.market_families("x:h2h&totals_2.5") == ["combo", "h2h", "totals"]
    assert settlement.market_families("x:1h_h2h&h2h&1h_totals_0.5") == ["combo", "h2h", "totals"]
    assert settlement.market_families("x:1h_btts&2h_btts") == ["btts", "combo"]
    assert settlement.market_families("x:h2h_regtime&rt_totals_5.5") == ["combo", "h2h", "totals"]
    assert settlement.risk_lines("x:h2h_regtime&rt_totals_5.5", "icehockey") == ["regulation_vs_overtime"]
    assert settlement.risk_lines("x:h2h&totals_2.5", "soccer") == []

    old_ev = dict(settlement.EVIDENCE)
    old_scopes = settlement.ENFORCED_SCOPES
    try:
        for const_fam in ("totals", "h2h", "combo"):
            settlement.EVIDENCE = dict(old_ev)
            settlement.EVIDENCE[("soccer", const_fam, ("BookA", "BookB"))] = settlement.INCOMPATIBLE
            st2, _ = settlement.settlement_status("x:h2h&totals_2.5", "soccer", ("BookA", "BookB"))
            assert st2 == settlement.INCOMPATIBLE, (const_fam, st2)
            # 3-book BUG-04 monotonicity: even explicit 3-book VERIFIED on combo cannot override constituent INCOMPATIBLE
            settlement.EVIDENCE[("soccer", "combo+h2h+totals", ("BookA", "BookB", "BookC"))] = settlement.VERIFIED
            st3, _ = settlement.settlement_status("x:h2h&totals_2.5", "soccer", ("BookA", "BookB", "BookC"))
            assert st3 == settlement.INCOMPATIBLE, (const_fam, st3)
        # BTTS constituent propagation on 3-book combo
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "btts", ("BookA", "BookC"))] = settlement.INCOMPATIBLE
        st_btts, _ = settlement.settlement_status("x:h2h&btts", "soccer", ("BookA", "BookB", "BookC"))
        assert st_btts == settlement.INCOMPATIBLE, st_btts
        # Enforced constituent scope rejects incompatible combo as INVALID in classify_opportunities
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "totals", ("BookA", "BookB"))] = settlement.INCOMPATIBLE
        settlement.ENFORCED_SCOPES = frozenset({("soccer", "totals")})
        ev = _ev("cmb:a", "soccer", "Home", "Away", {("x:totals_2.5&btts", "over+yes"): 4.5})
        ev.markets["x:totals_2.5&btts"]["over+yes"][0].bookmaker = "BookA"
        for out in ("over+no", "under+yes", "under+no"):
            ev.add_quote("x:totals_2.5&btts", out, Quote("BookB", 4.5, updated=NOW))
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
        assert not ops.confirmed and not ops.provisional, (ops.confirmed, ops.provisional)
        assert ops.invalid["settlement_incompatible"] == 1, dict(ops.invalid)
    finally:
        settlement.EVIDENCE = old_ev
        settlement.ENFORCED_SCOPES = old_scopes


def test_settlement_tiers_r19_eh_combos_cross_and_bball_ah() -> None:
    import gzip
    from dataclasses import asdict
    from pathlib import Path
    from . import settlement_tiers as st
    from .bookmakers.monacobet import mapping as mm
    from .bookmakers.nike import mapping as nm
    from .bookmakers.synottip import tests as stests
    from .ingestion.contract import (BTTS, COMBO, HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME, REGULATION,
                                     TOTALS, WINNER, Semantics)
    from .markets import combo_outcomes

    base = dict(source="prematch", fixture="fx1", market_id="m1", selection_id="s1", event_name="Alpha - Beta")

    def leg(book, tid, mname, sname, outcome, sem, *, mid="m1", sid="s1", fx="fx1", ev="Alpha - Beta"):
        return dict(
            base, bookmaker=book, family=st._BOOKS[book][0],
            source="prematch-cdp" if book == "TipsportSK" else "prematch",
            fixture=fx, market_id=mid, selection_id=sid, event_name=ev,
            type_id=tid, market_name=mname, selection_name=sname, outcome=outcome, semantics=sem,
        )

    # --- (a) 3-way Soccer European Handicap (eh, 1h_eh, 2h_eh) ---
    eh_m1 = dict(family="handicap", way=3, period="match", scope="regulation", unit="goals", line=-1.0, side=None, parts=())
    eh_p2 = dict(eh_m1, line=2.0)
    eh_1h = dict(eh_m1, period="half1")
    eh_2h = dict(eh_m1, period="half2", line=1.0)
    f_eh_h = leg("FortunaSK", "ufo:mtyp:00-61", "Zápas: handicap 0:1", "1", "home", eh_m1, sid="s1")
    sy_eh_d = leg("Synottip", "22", "Handicap 0:1", "Remíza", "draw", eh_m1, sid="s2")
    t_eh_a = leg("Tipos", "22", "Handicap 0:1", "Tím 2 (0:1)", "away", eh_m1, sid="s3")
    assert st.settlement_tiers("soccer", "eh_-1.0", [f_eh_h, sy_eh_d, t_eh_a]) == {
        "completed": "verified", "postponement": "different",
    }
    # Fortuna §14.2 je nejednoznačný, SYNOTtip §13.1 f a §14.1 si odporujú.
    f_eh_a = leg("FortunaSK", "ufo:mtyp:00-61", "Zápas: handicap 0:1", "2", "away", eh_m1, sid="s3")
    assert st.settlement_tiers("soccer", "eh_-1.0", [f_eh_h, sy_eh_d, f_eh_a]) == {
        "completed": "verified", "postponement": "unverified",
    }
    # Positive line + 1H + 2H (parens on Fortuna 00-60; no space in Tipos "Tím 1(1:0)")
    assert st.settlement_tiers("soccer", "eh_+2.0", [
        leg("Tipos", "22", "Handicap 2:0", "Tím 1(2:0)", "home", eh_p2, sid="s1"),
        leg("Tipos", "22", "Handicap 2:0", "X (2:0)", "draw", eh_p2, sid="s2"),
        leg("FortunaSK", "ufo:mtyp:00-61", "Zápas: handicap 2:0", "2", "away", eh_p2, sid="s3"),
    ])["completed"] == "verified"
    assert st.settlement_tiers("soccer", "1h_eh_-1.0", [
        leg("FortunaSK", "ufo:mtyp:00-5z", "1.polčas: handicap 0:1", "1", "home", eh_1h, sid="s1"),
        leg("Synottip", "169", "1. polčas - Handicap 0:1", "Remíza", "draw", eh_1h, sid="s2"),
        leg("Tipos", "169", "1. polčas - Handicap 0:1", "Tím 2 (0:1)", "away", eh_1h, sid="s3"),
    ])["completed"] == "verified"
    assert st.settlement_tiers("soccer", "2h_eh_+1.0", [
        leg("FortunaSK", "ufo:mtyp:00-60", "2.polčas: handicap (1:0)", "1", "home", eh_2h, sid="s1"),
        leg("Synottip", "487", "2. polčas - Handicap 1:0", "Remíza", "draw", eh_2h, sid="s2"),
        leg("Tipos", "487", "2. polčas - Handicap 1:0", "Tím 2 (1:0)", "away", eh_2h, sid="s3"),
    ])["completed"] == "verified"
    # Negative EH traps: .5 line, 0.0 line, non-soccer, wrong EH line -> incompatible (even with unverified leg!)
    eh_half = dict(eh_m1, line=-1.5)
    assert st.settlement_tiers("soccer", "eh_-1.5", [
        dict(f_eh_h, semantics=eh_half), dict(sy_eh_d, semantics=eh_half), dict(t_eh_a, semantics=eh_half),
    ])["completed"] == "unverified"
    eh_zero = dict(eh_m1, line=0.0)
    assert st.settlement_tiers("soccer", "eh_0.0", [
        dict(f_eh_h, semantics=eh_zero), dict(sy_eh_d, semantics=eh_zero), dict(t_eh_a, semantics=eh_zero),
    ])["completed"] == "unverified"
    assert st.settlement_tiers("icehockey", "rt_eh_-1.0", [
        leg("Tipos", "22", "Handicap 0:1", "Tím 1(0:1)", "home", eh_m1, sid="s1"),
        leg("Synottip", "22", "Handicap 0:1", "Remíza", "draw", eh_m1, sid="s2"),
        leg("Tipos", "22", "Handicap 0:1", "Tím 2 (0:1)", "away", eh_m1, sid="s3"),
    ])["completed"] == "unverified"
    f_eh_p1 = leg("FortunaSK", "ufo:mtyp:00-61", "Zápas: handicap 1:0", "1", "home", dict(eh_m1, line=1.0), sid="s1")
    unv_eh = leg("NikeSK", "999", "Handicap", "X", "draw", eh_m1, sid="s2")
    assert st.settlement_tiers("soccer", "eh_-1.0", [f_eh_p1, unv_eh, t_eh_a])["completed"] == "incompatible"

    # --- (b) Standalone Regulation Combos (`x:...`, .5 totals only) ---
    w_ft = dict(family="winner", way=3, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    w_1h = dict(w_ft, period="half1")
    w_2h = dict(w_ft, period="half2")
    t_25 = dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=2.5, side=None, parts=())
    t_35 = dict(t_25, line=3.5)
    t_1h_05 = dict(t_25, period="half1", line=0.5)
    t_2h_15 = dict(t_25, period="half2", line=1.5)
    b_ft = dict(family="btts", way=2, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    b_1h, b_2h = dict(b_ft, period="half1"), dict(b_ft, period="half2")

    def csem(*parts):
        way = 1
        for p in parts:
            way *= p["way"]
        return dict(family="combo", way=way, period="match", scope="regulation", unit=None, line=None, side=None, parts=parts)

    sem_wt = csem(w_ft, t_25)
    # 6-leg x:h2h&totals_2.5 across all 5 verified books (FortunaSK, Tipos, Synottip, NikeSK 3128, MonacoBetSK 650)
    wt_legs = [
        leg("FortunaSK", "ufo:mtyp:00-1l", "Výsledok zápasu a počet gólov v zápase 2.5", "1/+ 2.5", "home+over", sem_wt, sid="1"),
        leg("Tipos", "44", "1x2 a celkový počet gólov", "Tím 1 a pod (2.5)", "home+under", sem_wt, sid="2"),
        leg("Synottip", "44", "1x2 a celkový počet gólov", "Remíza / nad (2.5)", "draw+over", sem_wt, sid="3"),
        leg("NikeSK", "3128", "Alpha-Beta: Výsledok a počet gólov v zápase", "remíza / menej ako 2.5", "draw+under", sem_wt, sid="4"),
        leg("MonacoBetSK", "650", "1x2 & total", "$a vyhrá zápas a padne viac gólov, ako je ponúknutý limit",
            "away+over", sem_wt, mid="650:total=2.5", sid="362"),
        leg("MonacoBetSK", "650", "1x2 & total", "$a vyhrá zápas a padne menej gólov, ako je ponúknutý limit",
            "away+under", sem_wt, mid="650:total=2.5", sid="361"),
    ]
    assert st.settlement_tiers("soccer", "x:h2h&totals_2.5", wt_legs) == {
        "completed": "verified", "postponement": "different",
    }
    # 6-leg monotonicity: 1 conflicting proven leg (3.5) + 1 unverified leg -> INCOMPATIBLE!
    sem_wt35 = csem(w_ft, t_35)
    bad_wt = leg("FortunaSK", "ufo:mtyp:00-1l", "Výsledok zápasu a počet gólov v zápase 3.5", "1/+ 3.5", "home+over", sem_wt35, sid="1")
    unv_wt = leg("Stake", "99", "1x2 & Total", "away+under", "away+under", sem_wt, sid="6")
    assert st.settlement_tiers("soccer", "x:h2h&totals_2.5", [bad_wt, *wt_legs[1:5], unv_wt])["completed"] == "incompatible"
    # Mixed reg+OT combo part MUST be rejected inside settlement_tiers
    sem_mix = csem(w_ft, dict(t_25, scope="overtime"))
    assert st.settlement_tiers("icehockey", "x:h2h_regtime&totals_2.5", [
        leg("FortunaSK", "ufo:mtyp:0w-0c", "Výsledok zápasu a počet gólov v zápase 2.5", "1/+ 2.5", "home+over", sem_mix, sid="1"),
        leg("Tipos", "44", "1x2 a celkový počet gólov", "Tím 1 a pod (2.5)", "home+under", sem_mix, sid="2"),
    ])["completed"] == "unverified"
    # 4-leg x:totals_2.5&btts (Fortuna 00-1k, Tipos 43, Nike 3731 canonical order; Synottip 43 MUST stay unverified)
    sem_tb = csem(t_25, b_ft)
    tb_legs = [
        leg("FortunaSK", "ufo:mtyp:00-1k", "Oba tímy dajú gól/počet gólov 2.5", "Áno/+ 2.5", "over+yes", sem_tb, sid="1"),
        leg("Tipos", "43", "Počet gólov v zápase a obaja dajú gól", "Nad (2.5) a nie", "over+no", sem_tb, sid="2"),
        leg("NikeSK", "3731", "Alpha - Beta Obaja dajú gól a počet gólov v zápase", "áno / menej ako 2.5", "under+yes", sem_tb, sid="3"),
        leg("NikeSK", "3731", "Alpha - Beta Obaja dajú gól a počet gólov v zápase", "nie / menej ako 2.5", "under+no", sem_tb, sid="4"),
    ]
    assert st.settlement_tiers("soccer", "x:totals_2.5&btts", tb_legs)["completed"] == "verified"
    syn_btts_c = leg("Synottip", "43", "Počet gólov v zápase a obaja dajú gól", "Nad (2.5) a nie", "over+no", sem_tb, sid="2")
    assert st.settlement_tiers("soccer", "x:totals_2.5&btts", [tb_legs[0], syn_btts_c, tb_legs[2], tb_legs[3]])["completed"] == "unverified"
    # 9-leg HT/FT x:1h_h2h&h2h across Fortuna 00-1n, Tipos 46, Synottip 46, NikeSK 115
    sem_htft = csem(w_1h, w_ft)
    htft_legs = [
        leg("FortunaSK", "ufo:mtyp:00-1n", "Výsledok 1. polčasu a výsledok zápasu", "1/1", "home+home", sem_htft, sid="1"),
        leg("Tipos", "46", "1. polčas / zápas", "Tím 1 / X", "home+draw", sem_htft, sid="2"),
        leg("Synottip", "46", "1. polčas / zápas", "Tím 1 / Tím 2", "home+away", sem_htft, sid="3"),
        leg("NikeSK", "115", "Alpha - Beta 1.polčas a zápas", "remíza / Alpha", "draw+home", sem_htft, sid="4"),
        leg("Synottip", "46", "1. polčas / zápas", "Remíza / remíza", "draw+draw", sem_htft, sid="5"),
        leg("NikeSK", "115", "Alpha - Beta 1.polčas a zápas", "remíza / Beta", "draw+away", sem_htft, sid="6"),
        leg("Tipos", "46", "1. polčas / zápas", "Tím 2 / Tím 1", "away+home", sem_htft, sid="7"),
        leg("FortunaSK", "ufo:mtyp:00-1n", "Výsledok 1. polčasu a výsledok zápasu", "2/0", "away+draw", sem_htft, sid="8"),
        leg("NikeSK", "115", "Alpha - Beta 1.polčas a zápas", "Beta / Beta", "away+away", sem_htft, sid="9"),
    ]
    assert st.settlement_tiers("soccer", "x:1h_h2h&h2h", htft_legs)["completed"] == "verified"
    # 12-leg pruned x:1h_h2h&h2h&1h_totals_0.5 across Fortuna 00-2v, Tipos 485, Synottip 485, MonacoBetSK 874
    sem_12 = csem(w_1h, w_ft, t_1h_05)
    outs_12 = combo_outcomes("x:1h_h2h&h2h&1h_totals_0.5")
    assert outs_12 and len(outs_12) == 12
    legs_12 = []
    for idx, o in enumerate(outs_12):
        if idx == 0:
            r0, r1, r2 = o.split("+")
            fm = {"home": "1", "draw": "0", "away": "2"}
            legs_12.append(leg("FortunaSK", "ufo:mtyp:00-2v", "Polčas/zápas a 1.polčas počet gólov 0.5",
                               f"{fm[r0]}/{fm[r1]} a {'+' if r2 == 'over' else '-'}0.5", o, sem_12, sid=str(idx)))
        elif idx == 1:
            r0, r1, r2 = o.split("+")
            tm = {"home": "Tím 1", "draw": "X", "away": "Tím 2"}
            legs_12.append(leg("Tipos", "485", "1. polčas / zápas a počet gólov v 1. polčase",
                               f"{tm[r0]}/ {tm[r1]} a {'nad' if r2 == 'over' else 'pod'} (0.5)", o, sem_12, sid=str(idx)))
        elif idx == 2:
            r0, r1, r2 = o.split("+")
            s1 = {"home": "Tím 1", "draw": "Remíza", "away": "Tím 2"}
            s2 = {"home": "Tím 1", "draw": "remíza", "away": "Tím 2"}
            legs_12.append(leg("Synottip", "485", "1. polčas / zápas a počet gólov v 1. polčase",
                               f"{s1[r0]} / {s2[r1]} a {'nad' if r2 == 'over' else 'pod'} (0.5)", o, sem_12, sid=str(idx)))
        else:
            sid, sname = st._PERIX[("soccer", "874")][o]
            legs_12.append(leg("MonacoBetSK", "874", "Halftime/fulltime & 1st half total", sname, o, sem_12,
                               mid="874:total=0.5", sid=sid))
    assert st.settlement_tiers("soccer", "x:1h_h2h&h2h&1h_totals_0.5", legs_12)["completed"] == "verified"
    # 6-leg hockey x:h2h_regtime&rt_totals_5.5 (Fortuna 0w-0c uses 'X', Tipos 44, MonacoBetSK 652)
    sem_ihc = csem(w_ft, dict(t_25, line=5.5))
    ihc_legs = [
        leg("FortunaSK", "ufo:mtyp:0w-0c", "Výsledok zápasu a počet gólov v zápase 5.5", "X/+ 5.5", "draw+over", sem_ihc, sid="1"),
        leg("FortunaSK", "ufo:mtyp:0w-0c", "Výsledok zápasu a počet gólov v zápase 5.5", "X/- 5.5", "draw+under", sem_ihc, sid="2"),
        leg("Tipos", "44", "1x2 a celkový počet gólov", "Tím 1 a nad (5.5)", "home+over", sem_ihc, sid="3"),
        leg("Tipos", "44", "1x2 a celkový počet gólov", "Tím 1 a pod (5.5)", "home+under", sem_ihc, sid="4"),
        leg("MonacoBetSK", "652", "1x2 & total", st._PERIX[("icehockey", "652")]["away+over"][1],
            "away+over", sem_ihc, mid="652:total=5.5", sid="362"),
        leg("MonacoBetSK", "652", "1x2 & total", st._PERIX[("icehockey", "652")]["away+under"][1],
            "away+under", sem_ihc, mid="652:total=5.5", sid="361"),
    ]
    assert st.settlement_tiers("icehockey", "x:h2h_regtime&rt_totals_5.5", ihc_legs)["completed"] == "verified"
    # 6-leg soccer x:2h_h2h&2h_totals_1.5 (Fortuna 00-20 omits line in sel, Tipos 248, Synottip 248)
    sem_2hc = csem(w_2h, t_2h_15)
    assert st.settlement_tiers("soccer", "x:2h_h2h&2h_totals_1.5", [
        leg("FortunaSK", "ufo:mtyp:00-20", "2.polčas: výsledok/počet gólov 1.5", "1/+", "home+over", sem_2hc, sid="1"),
        leg("FortunaSK", "ufo:mtyp:00-20", "2.polčas: výsledok/počet gólov 1.5", "0/-", "draw+under", sem_2hc, sid="2"),
        leg("Tipos", "248", "2. polčas - Výsledok a počet gólov", "Tím 1 a pod (1.5)", "home+under", sem_2hc, sid="3"),
        leg("Tipos", "248", "2. polčas - Výsledok a počet gólov", "X a nad (1.5)", "draw+over", sem_2hc, sid="4"),
        leg("Synottip", "248", "2. polčas - Výsledok a počet gólov", "Tím 2 / nad (1.5)", "away+over", sem_2hc, sid="5"),
        leg("Synottip", "248", "2. polčas - Výsledok a počet gólov", "Tím 2 / pod (1.5)", "away+under", sem_2hc, sid="6"),
    ])["completed"] == "verified"
    # 4-leg x:1h_btts&2h_btts (Fortuna 00-26, Tipos 57) + x:h2h&btts (Nike 810, Fortuna 00-1j, Tipos 42)
    sem_bb = csem(b_1h, b_2h)
    assert st.settlement_tiers("soccer", "x:1h_btts&2h_btts", [
        leg("FortunaSK", "ufo:mtyp:00-26", "1.polčas/2.polčas Oba tímy dajú gól", "Áno/Áno", "yes+yes", sem_bb, sid="1"),
        leg("FortunaSK", "ufo:mtyp:00-26", "1.polčas/2.polčas Oba tímy dajú gól", "Nie/Nie", "no+no", sem_bb, sid="2"),
        leg("Tipos", "57", "Oba\xa0tímy skórujú v 1. polčase / 2. polčase", "Áno / nie", "yes+no", sem_bb, sid="3"),
        leg("Tipos", "57", "Oba\xa0tímy skórujú v 1. polčase / 2. polčase", "Nie / áno", "no+yes", sem_bb, sid="4"),
    ])["completed"] == "verified"

    # --- (c) Cross-Markets (`dnb_*`, `cross_*`, `=`-axis `~`; excl. `crossot_*` & plain `~`) ---
    sem_dnb = dict(family="draw_no_bet", way=2, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    sem_1h_dnb = dict(sem_dnb, period="half1")
    sem_dc = dict(family="double_chance", way=3, period="match", scope="regulation", unit=None, line=None, side=None, parts=())
    sem_1h_dc = dict(sem_dc, period="half1")
    sem_2h_dc = dict(sem_dc, period="half2")
    sem_rng = dict(family="range", way=1, period="match", scope="regulation", unit="goals", line=None, side=None, parts=())
    sem_mrg = dict(family="margin", way=1, period="match", scope="regulation", unit="goals", line=None, side=None, parts=())

    nk_dnb_h = leg("NikeSK", "627", "Stávka bez remízy", "Alpha", "home", sem_dnb, sid="49")
    mb_dnb_h = leg("MonacoBetSK", "587", "Draw no bet", st._PERIX[("soccer", "587")]["home"][1], "home", sem_dnb, mid="587:NULL", sid="264")
    mb_dc_x2 = leg("MonacoBetSK", "581", "Double chance", st._PERIX[("soccer", "581")]["X2"][1], "X2", sem_dc, mid="581:NULL", sid="9")
    tp_dc_x2 = leg("Tipos", "20", "Dvojtip", "X2", "X2", sem_dc, sid="x2")
    nk_dc_x2 = leg("NikeSK", "361", "Zápas – dvojtip", "X2", "X2", sem_dc, sid="53")
    tp_dnb_h = leg("Tipos", "21", "Stávka bez remízy", "1", "home", sem_dnb, sid="1")
    f_dc_x2 = leg("FortunaSK", "ufo:mtyp:00-01", "Výsledok zápasu - dvojtip", "02", "X2", sem_dc, sid="x2")
    # NikeSK × MonacoBetSK & NikeSK × Tipos-DC & MonacoBetSK × NikeSK-DC verified
    assert st.settlement_tiers("soccer", "dnb_home", [nk_dnb_h, mb_dc_x2]) == {"completed": "verified", "postponement": "different"}
    assert st.settlement_tiers("soccer", "dnb_home", [nk_dnb_h, tp_dc_x2]) == {"completed": "verified", "postponement": "different"}
    assert st.settlement_tiers("soccer", "dnb_home", [mb_dnb_h, nk_dc_x2]) == {"completed": "verified", "postponement": "different"}
    # Tipos DNB and Fortuna DC MUST stay unverified!
    assert st.settlement_tiers("soccer", "dnb_home", [tp_dnb_h, nk_dc_x2])["completed"] == "unverified"
    assert st.settlement_tiers("soccer", "dnb_home", [nk_dnb_h, f_dc_x2])["completed"] == "unverified"
    # Standalone dnb / dc MUST stay unverified!
    assert st.settlement_tiers("soccer", "dnb", [nk_dnb_h, leg("MonacoBetSK", "587", "Draw no bet",
        st._PERIX[("soccer", "587")]["away"][1], "away", sem_dnb, mid="587:NULL", sid="265")])["completed"] == "unverified"
    # cross_home verified (regulation h2h + dc), crossot_home MUST stay unverified!
    f_h2h_h = leg("FortunaSK", "ufo:mtyp:00-00", "Výsledok zápasu", "1", "home", w_ft, sid="1")
    assert st.settlement_tiers("soccer", "cross_home", [f_h2h_h, tp_dc_x2])["completed"] == "verified"
    assert st.settlement_tiers("soccer", "cross_home", [f_h2h_h, dict(tp_dc_x2, native_role="1X")])[
        "completed"] == "unverified"
    assert st.settlement_tiers("icehockey", "crossot_home", [
        leg("FortunaSK", "ufo:mtyp:0w-0d", "Víťaz zápasu do rozhodnutia", "1", "home",
            dict(w_ft, way=2, scope="overtime"), sid="1"),
        leg("Tipos", "20", "Dvojtip", "X2", "X2", sem_dc, sid="2"),
    ])["completed"] == "unverified"
    # `=`-axis `1h_dnb=home~1h_dc=X2` verified
    nk_1h_dnb = leg("NikeSK", "657", "1. polčas stávka bez remízy", "Alpha", "home", sem_1h_dnb, sid="49")
    mb_1h_dc = leg("MonacoBetSK", "692", "1st half - double chance", st._PERIX[("soccer", "692")]["X2"][1],
                   "X2", sem_1h_dc, mid="692:NULL", sid="399")
    tp_2h_dc = leg("Tipos", "82", "2. polčas - Dvojtip", "X2", "X2", sem_2h_dc, sid="x2")
    assert st.settlement_tiers("soccer", "1h_dnb=home~1h_dc=X2", [nk_1h_dnb, mb_1h_dc])["completed"] == "verified"
    # `=`-axis `range` + `totals` Fortuna × Tipos verified (same book Tipos with 2 different market_ids on same fixture!)
    tp_r01 = leg("Tipos", "32", "Rozpätie gólov", "0-1", "0:1", sem_rng, mid="m_rng32", sid="s1")
    tp_r22 = leg("Tipos", "29", "Presný počet gólov", "2", "2:2", sem_rng, mid="m_rng29", sid="s1")
    f_o25 = leg("FortunaSK", "ufo:mtyp:00-0u", "Počet gólov 2.5", "Viac ako 2.5", "over", t_25, mid="m_o25", sid="s1")
    assert st.settlement_tiers("soccer", "range=0:1~range=2:2~totals_2.5=over", [tp_r01, tp_r22, f_o25]) == {
        "completed": "verified", "postponement": "different",
    }
    # Fortuna 00-24 multigoals + Tipos 25 totals verified
    f_r00 = leg("FortunaSK", "ufo:mtyp:00-24", "Multigóly", "Bez gólu", "0:0", sem_rng, mid="m_mg", sid="s0")
    f_r12 = leg("FortunaSK", "ufo:mtyp:00-24", "Multigóly", "1-2", "1:2", sem_rng, mid="m_mg", sid="s1")
    tp_o25 = leg("Tipos", "25", "Celkový počet gólov", "Nad (2.5)", "over", t_25, mid="m_t25", sid="s2")
    assert st.settlement_tiers("soccer", "range=0:0~range=1:2~totals_2.5=over", [f_r00, f_r12, tp_o25])["completed"] == "verified"
    # Plain `~` line-pair without `=` and `dc` self-pairing MUST stay unverified!
    assert st.settlement_tiers("soccer", "totals_3.5~totals_2.5", [
        leg("Tipos", "25", "Celkový počet gólov", "Nad (3.5)", "over", t_35, sid="s1"),
        leg("FortunaSK", "ufo:mtyp:00-0u", "Počet gólov 2.5", "Menej ako 2.5", "under", t_25, sid="s2"),
    ])["completed"] == "unverified"
    assert st.settlement_tiers("soccer", "dc=1X~dc=X2", [
        leg("Tipos", "20", "Dvojtip", "1X", "1X", sem_dc, sid="s1"),
        nk_dc_x2,
    ])["completed"] == "unverified"
    # Mismatched period/axis yields INCOMPATIBLE even with unverified 3rd leg!
    unv_3rd = leg("Stake", "99", "Other", "X", "other", sem_dc, sid="s9")
    assert st.settlement_tiers("soccer", "1h_dnb=home~1h_dc=X2", [nk_1h_dnb, tp_2h_dc, unv_3rd])["completed"] == "incompatible"
    assert st.settlement_tiers("soccer", "1h_dnb=home~1h_dc=X2", [nk_1h_dnb, tp_2h_dc, None])["completed"] == "incompatible"
    assert st.settlement_tiers("soccer", "1h_dnb=home~2h_dc=X2", [nk_1h_dnb, tp_2h_dc, unv_3rd])["completed"] == "incompatible"
    f_m00 = leg("FortunaSK", "ufo:mtyp:00-09", "Víťazný náskok", "0", "0:0", sem_mrg, sid="s0")
    assert st.settlement_tiers("soccer", "range=0:0~range=1:2~totals_2.5=over", [f_m00, tp_o25, unv_3rd])["completed"] == "incompatible"
    # Presná domáca nula, nie zvyškový výber Iný.
    sem_hrng = dict(sem_rng, side="home")
    assert st.settlement_tiers("soccer", "home_range=0:0~home_totals_0.5=over", [
        leg("Tipos", "30", "Alpha presný počet gólov", "0", "0:0", sem_hrng, sid="s1"),
        leg("FortunaSK", "ufo:mtyp:00-10", "Alpha počet gólov 0.5", "Viac ako 0.5", "over", dict(t_25, side="home", line=0.5), sid="s2"),
    ])["completed"] == "verified"

    # --- (d) Volleyball 521 (sets 1-3 ONLY), Synottip hockey 27/28, Basketball pts_ah/1h_pts_ah/q1_pts_ah ---
    for set_n in (1, 2, 3):
        sem_sn = dict(family="winner", way=2, period=f"set{set_n}", scope="na", unit=None, line=None, side=None, parts=())
        assert st.settlement_tiers("volleyball", f"set{set_n}_h2h", [
            leg("MonacoBetSK", "521", "{!setnr} set - winner", "Domáci", "home", sem_sn,
                mid=f"521:setnr={set_n}", sid="201044"),
            leg("Tipos", "6", f"{set_n}. set - Víťaz", "2", "away", sem_sn, sid="2"),
        ]) == {"completed": "verified", "postponement": "different"}
    for bad_set in (4, 5):
        sem_bad = dict(family="winner", way=2, period=f"set{bad_set}", scope="na", unit=None, line=None, side=None, parts=())
        assert st.settlement_tiers("volleyball", f"set{bad_set}_h2h", [
            leg("MonacoBetSK", "521", "{!setnr} set - winner", "Domáci", "home", sem_bad,
                mid=f"521:setnr={bad_set}", sid="201044"),
            leg("Tipos", "6", f"{bad_set}. set - Víťaz", "2", "away", sem_bad, sid="2"),
        ])["completed"] == "unverified"

    # Synottip icehockey 27/28 verified; Tipos 27/28 STILL unverified!
    sem_ih_ht = dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=2.5, side="home", parts=())
    sem_ih_at = dict(sem_ih_ht, side="away")
    assert st.settlement_tiers("icehockey", "home_rt_totals_2.5", [
        leg("Synottip", "27", "Tím1 celkový počet gólov", "Nad (2.5)", "over", sem_ih_ht, sid="1"),
        leg("FortunaSK", "ufo:mtyp:0w-06", "Alpha: počet gólov v zápase 2.5", "Menej ako 2.5", "under", sem_ih_ht, sid="2"),
    ]) == {"completed": "verified", "postponement": "unverified"}
    assert st.settlement_tiers("icehockey", "away_rt_totals_2.5", [
        leg("Synottip", "28", "Tím2 celkový počet gólov", "Pod (2.5)", "under", sem_ih_at, sid="1"),
        leg("NikeSK", "622", "Alpha - Beta: Beta počet gólov", "viac ako 2.5", "over", sem_ih_at, sid="2"),
    ])["completed"] == "verified"
    assert st.settlement_tiers("icehockey", "home_rt_totals_2.5", [
        leg("Tipos", "27", "Alpha celkový počet gólov", "Nad (2.5)", "over", sem_ih_ht, sid="1"),
        leg("Synottip", "27", "Tím1 celkový počet gólov", "Pod (2.5)", "under", sem_ih_ht, sid="2"),
    ])["completed"] == "verified"

    # Basketball pts_ah (Fortuna 0i-06 × Nike 3127 × MonacoBet 146), 1h_pts_ah (0i-0j × 10322), q1_pts_ah (0i-1b × 10325)
    sem_bah = dict(family="handicap", way=2, period="match", scope="overtime", unit="points", line=-1.5, side=None, parts=())
    f_bah_h = leg("FortunaSK", "ufo:mtyp:0i-06", "Handicap (vrátane predĺženia) -1.5", "1 (-1.5)", "home", sem_bah, sid="1")
    nk_bah_a = leg("NikeSK", "3127", "Alpha-Beta Handicap vrátane predĺženia", "Beta +1.5", "away", sem_bah, sid="2")
    mb_bah_a = leg("MonacoBetSK", "146", "Handicap (incl. overtime)", "Handicap hostia $a vyhrá na základe handicapu",
                   "away", sem_bah, mid="146:hcp=-1.5", sid="50431")
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [f_bah_h, nk_bah_a]) == {"completed": "verified", "postponement": "different"}
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [f_bah_h, mb_bah_a]) == {"completed": "verified", "postponement": "different"}
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [
        leg("NikeSK", "3127", "Alpha-Beta Handicap vrátane predĺženia", "Alpha -1.5", "home", sem_bah, sid="1"),
        mb_bah_a,
    ]) == {"completed": "verified", "postponement": "different"}
    sem_1h_bah = dict(family="handicap", way=2, period="half1", scope="regulation", unit="points", line=-1.5, side=None, parts=())
    assert st.settlement_tiers("basketball", "1h_pts_ah_-1.5", [
        leg("FortunaSK", "ufo:mtyp:0i-0j", "Handicap v 1. polčase", "1 (-1.5)", "home", sem_1h_bah, sid="1"),
        leg("NikeSK", "10322", "1.polčas handicap", "Beta +1.5", "away", sem_1h_bah, sid="2"),
    ]) == {"completed": "verified", "postponement": "different"}
    sem_q1_bah = dict(family="handicap", way=2, period="quarter1", scope="regulation", unit="points", line=0.5, side=None, parts=())
    assert st.settlement_tiers("basketball", "q1_pts_ah_+0.5", [
        leg("FortunaSK", "ufo:mtyp:0i-1b", "Handicap v 1. štvrtine", "1 (+0.5)", "home", sem_q1_bah, sid="1"),
        leg("NikeSK", "10325", "1.štvrtina handicap", "Beta -0.5", "away", sem_q1_bah, sid="2"),
    ]) == {"completed": "verified", "postponement": "different"}
    # Basketball AH negative traps: sign flip, .0 line, wrong line -> incompatible, Tipos 182 away & Synottip 182 signed
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [
        dict(f_bah_h, selection_name="1 (+1.5)"), nk_bah_a,
    ])["completed"] == "unverified"
    assert st.settlement_tiers("basketball", "pts_ah_-2.0", [
        leg("FortunaSK", "ufo:mtyp:0i-06", "Handicap (vrátane predĺženia) -2.0", "1 (-2.0)", "home", dict(sem_bah, line=-2.0)),
        leg("NikeSK", "3127", "Alpha-Beta Handicap vrátane predĺženia", "Beta +2.0", "away", dict(sem_bah, line=-2.0)),
    ])["completed"] == "unverified"
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [
        leg("FortunaSK", "ufo:mtyp:0i-06", "Handicap (vrátane predĺženia) -2.5", "1 (-2.5)", "home", dict(sem_bah, line=-2.5)),
        nk_bah_a,
    ])["completed"] == "incompatible"
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [
        f_bah_h,
        leg("Tipos", "182", "Handicap (vrátane predĺženia)", "Tím 2 (+1.5)", "away", sem_bah, sid="2"),
    ])["completed"] == "verified"
    assert st.settlement_tiers("basketball", "pts_ah_-1.5", [
        f_bah_h,
        leg("Synottip", "182", "Handicap (vrátane predĺženia)", "Tím 2 (+1.5)", "away", sem_bah, sid="2"),
    ])["completed"] == "verified"

    # --- Replay ALL newly-mapped-in-R19 raw fixture selections directly against _proof() ---
    d1 = json.loads(gzip.open(_ROOT / "surebet/bookmakers/nike/fixtures/prematch.json.gz", "rt", encoding="utf-8").read())
    for det in d1["details"]:
        bets = det.get("bets") or []
        for ev in det.get("sportEvents") or []:
            ev_bets = [b for b in bets if str(b.get("sportEventId")) == str(ev.get("sportEventId"))]
            fx = nm.prematch_fixture(ev, ev_bets, 1000.0, "/futbal", complete=True)
            for m in fx.markets:
                if m.type_id == "115":
                    s_obj = Semantics(COMBO, 9, parts=(Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION)))
                    rm = {"49": "home+home", "50": "home+draw", "51": "home+away", "52": "draw+home",
                          "53": "draw+draw", "54": "draw+away", "55": "away+home", "56": "away+draw", "57": "away+away"}
                elif m.type_id == "810":
                    s_obj = Semantics(COMBO, 6, parts=(Semantics(WINNER, 3, MATCH, REGULATION), Semantics(BTTS, 2, MATCH, REGULATION)))
                    rm = {"49": "home+yes", "50": "home+no", "51": "draw+yes", "52": "draw+no", "53": "away+yes", "54": "away+no"}
                elif m.type_id == "3128":
                    ln = float(m.extra["params"][0])
                    s_obj = Semantics(COMBO, 6, parts=(Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals", ln)))
                    rm = {"49": "home+under", "50": "home+over", "51": "draw+under", "52": "draw+over", "53": "away+under", "54": "away+over"}
                elif m.type_id == "3731":
                    ln = float(m.extra["params"][0])
                    s_obj = Semantics(COMBO, 4, parts=(Semantics(TOTALS, 2, MATCH, REGULATION, "goals", ln), Semantics(BTTS, 2, MATCH, REGULATION)))
                    rm = {"49": "under+yes", "50": "over+yes", "51": "under+no", "52": "over+no"}
                else:
                    continue
                for s in m.selections:
                    assert st._proof("soccer", leg("NikeSK", m.type_id, m.name, s.name, rm[s.id], asdict(s_obj),
                                                   mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None
    labels = json.loads((_ROOT / "surebet/bookmakers/monacobet/fixtures/labels.json").read_text())
    for fname in ("detail.json", "indoor.json", "overview.json"):
        raw = json.loads((_ROOT / f"surebet/bookmakers/monacobet/fixtures/{fname}").read_text())
        for it in (raw if isinstance(raw, list) else raw.get("esMatches") or [raw]):
            fx = mm.fixture(it, labels, 1000.0, True)
            for m in fx.markets:
                tid, sv = m.type_id, m.extra.get("sv", "")
                if fx.sport == "volleyball" and tid == "521":
                    sn = int(sv.split("=")[1])
                    s_obj = Semantics(WINNER, 2, f"set{sn}", NOT_APPLICABLE)
                    rm = {"201044": "home", "201045": "away"}
                    for s in m.selections:
                        got = st._proof("volleyball", leg("MonacoBetSK", tid, m.name, s.name, rm[s.id], asdict(s_obj),
                                                          mid=m.id, sid=s.id, fx=fx.id, ev=fx.name))
                        assert (got is not None) if sn <= 3 else (got is None)
                elif tid in ("650", "652", "653"):
                    ln = float(sv.split("=")[1])
                    s_obj = Semantics(COMBO, 6, parts=(Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, MATCH, REGULATION, "goals", ln)))
                    rm = {"359": "home+under", "360": "home+over", "50611": "draw+under", "50612": "draw+over", "361": "away+under", "362": "away+over"}
                    mname = labels["betMap"][tid]["caption"]
                    for s in m.selections:
                        assert st._proof(fx.sport, leg("MonacoBetSK", tid, mname, s.name, rm[s.id], asdict(s_obj),
                                                       mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None
                elif tid in ("873", "874"):
                    ln = float(sv.split("=")[1])
                    tp = MATCH if tid == "873" else "half1"
                    s_obj = Semantics(COMBO, 18, parts=(Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION), Semantics(TOTALS, 2, tp, REGULATION, "goals", ln)))
                    sid_role = {v[0]: k for k, v in st._PERIX[("soccer", tid)].items()}
                    for s in m.selections:
                        assert st._proof("soccer", leg("MonacoBetSK", tid, m.name, s.name, sid_role[s.id], asdict(s_obj),
                                                        mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None
    for name, fxs in stests.recorded():
        if "live" in name:
            continue
        for fx in fxs:
            for m in fx.markets:
                if fx.sport == "icehockey" and m.type_id in ("27", "28"):
                    ln = float(m.selections[0].name.split("(")[1].rstrip(")"))
                    s_obj = Semantics(TOTALS, 2, MATCH, REGULATION, "goals", ln, side="home" if m.type_id == "27" else "away")
                    for s in m.selections:
                        out = "over" if s.name.startswith("Nad") else "under"
                        assert st._proof("icehockey", leg("Synottip", m.type_id, m.name, s.name, out, asdict(s_obj),
                                                          mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None
                elif fx.sport == "soccer" and m.type_id == "46":
                    s_obj = Semantics(COMBO, 9, parts=(Semantics(WINNER, 3, "half1", REGULATION), Semantics(WINNER, 3, MATCH, REGULATION)))
                    wm = {"tím 1": "home", "remíza": "draw", "tím 2": "away"}
                    for s in m.selections:
                        p0, p1 = [x.strip().lower() for x in s.name.split("/")]
                        assert st._proof("soccer", leg("Synottip", "46", m.name, s.name, f"{wm[p0]}+{wm[p1]}", asdict(s_obj),
                                                       mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None
                elif fx.sport == "soccer" and m.type_id == "248":
                    ln = float(m.selections[0].name.split("(")[1].rstrip(")"))
                    s_obj = Semantics(COMBO, 6, parts=(Semantics(WINNER, 3, "half2", REGULATION), Semantics(TOTALS, 2, "half2", REGULATION, "goals", ln)))
                    wm = {"tím 1": "home", "remíza": "draw", "tím 2": "away"}
                    for s in m.selections:
                        p0, p1 = [x.strip().lower() for x in s.name.split("/")]
                        out = f"{wm[p0]}+{'over' if p1.startswith('nad') else 'under'}"
                        assert st._proof("soccer", leg("Synottip", "248", m.name, s.name, out, asdict(s_obj),
                                                       mid=m.id, sid=s.id, fx=fx.id, ev=fx.name)) is not None


def test_tipsport_total_mixed_versions():
    """Starý wire nemá doklad, starý _record ho neodovzdáva. Ani jedna zmes nesmie stačiť."""
    from dataclasses import replace
    from datetime import datetime, timezone
    from .bookmakers.tipsport.tests_cdp_source import CAPTURE_AT, CaptureSource, _soccer_detail
    from .ingestion.contract import Market, Selection, from_json, to_json
    from .inspector.arb import ArbSearch
    from .models import Event, Leg, Quote, Surebet
    from .settlement_tiers import settlement_tiers

    now = CAPTURE_AT
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_soccer_detail(now)) is None
    batch, = src.collect()
    fx, = from_json(to_json(batch)).fixtures
    market = next(m for m in fx.markets if m.id == "2296183812")
    under = next(s for s in market.selections if s.role == "under")
    other = Market("25", "Celkový počet gólov", (Selection("4", "Nad (2.5)", 1.45, role="over"),
                                               Selection("3", "Pod (2.5)", 2.8, role="under")),
                   type_id="25", semantics=market.semantics)
    fixtures = {"Tipos": replace(fx, id="321", markets=(other,)), "TipsportSK": fx}

    class Offline:
        def current_fixture(self, book, source, fid, at, market_id):
            return fixtures[book], None

    arb = ArbSearch(Offline(), clock=lambda: now)
    event = Event("e", "soccer", fx.competition, fx.home, fx.away, datetime.fromtimestamp(fx.start, timezone.utc))
    legs = []
    for book, source, m, sel in (("TipsportSK", "prematch-cdp", market, under), ("Tipos", "prematch", other, other.selections[0])):
        q = Quote(book, sel.price, updated=now, ref=fixtures[book].id, trace=f"{source}|{m.id}|{sel.id}")
        legs.append(Leg(sel.role, book, q.price, 10.0, updated=now, quote=q))
    sb = Surebet(event, "totals_2.5", 1.0, 20.0, legs)
    for extra, expected in ((market.extra, "verified"), ({}, "unverified"),
                            ({"tipsport_total_pair": 1}, "unverified"), ({"tipsport_total_pair": "true"}, "unverified")):
        fixtures["TipsportSK"] = replace(fx, markets=(replace(market, extra=extra),))
        row = arb._record(sb, False, 30, now, {"TipsportSK": "Tipsport", "Tipos": "Tipos"}, {}, False)
        assert row["settlement_tiers"] == {"completed": expected, "postponement": "different"}, row
        assert row["settlement"] == expected and row["verified_at"] is None
        assert row["settlement_status"] == ("compatible" if expected == "verified" else "unknown")
        assert row["settlement_verified"] is (expected == "verified")
        assert "settlement_postponement_different" in row.get("settlement_risk_codes", ())
        assert "settlement_proof_missing" in row["settlement_risk_codes"]
        assert ("settlement_completion_unverified" in row["settlement_risk_codes"]) == (expected != "verified")
        if expected == "verified":
            assert row["settlement_warning"] is row["settlement_warning_reason"] is None
        row["legs"][0].pop("tipsport_total_pair", None)
        assert settlement_tiers("soccer", sb.market, row["legs"])["completed"] == "unverified"


def test_tennis_completion_preserves_exception_warnings() -> None:
    from unittest.mock import patch
    from .ingestion.contract import Fixture, Market, Selection, Semantics
    from .inspector.arb import ArbSearch
    from .models import Event, Leg

    now = 1800000000.0
    fixtures = {}

    class Offline:
        def current_fixture(self, book, source, fid, at, market_id):
            return fixtures[book], None

    arb = ArbSearch(Offline(), clock=lambda: now)
    for sport, key, period, book, family, typ, title, pick, other_typ, other_title in (
        ("tennis", "h2h", "match", "FortunaSK", "Fortuna", "ufo:mtyp:0x-01", "Víťaz zápasu", "1", "2", "Víťaz zápasu"),
        ("tennis", "set1_h2h", "set1", "NikeSK", "Nike", "235", "1.set", "Alpha", "6", "1. set - Víťaz"),
        ("tabletennis", "h2h", "match", "FortunaSK", "Fortuna", "ufo:mtyp:0j-00", "Víťaz zápasu", "1", "2", "Víťaz zápasu"),
    ):
        event = Event("e", sport, "Cup", "Alpha", "Beta", datetime.fromtimestamp(now + 600, timezone.utc))
        sem = Semantics("winner", 2, period, "na")
        families = {book: family, "Tipos": "Tipos"}
        legs = []
        for b, t, name, label, role in (
            (book, typ, title, pick, "home"), ("Tipos", other_typ, other_title, "2", "away"),
        ):
            sel = Selection(role, label, 2.1, role=role)
            market = Market("m", name, (sel,), type_id=t, semantics=sem)
            fixtures[b] = Fixture("1", "Alpha - Beta", sport, now, 30, (market,), sport=sport,
                                  home="Alpha", away="Beta", start=now + 600)
            q = Quote(b, sel.price, updated=now, ref="1", trace=f"prematch|m|{role}")
            legs.append(Leg(role, b, q.price, 10.0, updated=now, quote=q))
        sb = Surebet(event, key, 1.0, 20.0, legs)
        row = arb._record(sb, False, 30, now, families, {}, False)
        assert row["settlement_tiers"] == {"completed": "verified", "postponement": "unverified"}
        assert row["settlement_verified"] and row["settlement_status"] == "compatible"
        assert row["settlement_warning"]
        assert {"settlement_retirement_unverified", "settlement_walkover_unverified",
                "settlement_minimum_duration_unverified", "settlement_postponement_unverified",
                "settlement_proof_missing"}.issubset(row.get("settlement_risk_codes", ()))
        for risk in ("retirement", "player_not_starting", "min_duration"):
            assert settlement.RISKS[risk] in row["settlement_warning_reason"]
        evidence = (sport, "h2h", (family, "Tipos"))
        with patch.dict(settlement.EVIDENCE, {evidence: "incompatible"}):
            conflict = arb._record(sb, False, 30, now, families, {}, False)
            assert conflict["settlement_status"] == "incompatible" and not conflict["settlement_verified"]
            assert "settlement_completion_incompatible" in conflict["settlement_risk_codes"]
        with patch.dict(settlement.EVIDENCE, {evidence: "verified"}):
            proven = arb._record(sb, False, 30, now, families, {}, False)
            assert proven["settlement_warning"] is proven["settlement_warning_reason"] is None
        sb.settlement = "verified"
        live = arb._record(sb, True, 30, now, families, {}, False)
        assert live["settlement_tiers"] is None and live["settlement_warning"] is None


def test_six_book_matrix():
    from itertools import combinations
    from .settlement_tiers import settlement_tiers

    sources = {"FortunaSK": "Fortuna", "NikeSK": "Nike", "Tipos": "Tipos",
               "Synottip": "Synottip", "TipsportSK": "Tipsport", "MonacoBetSK": "PERIX"}
    for sport in ("soccer", "handball", "basketball", "icehockey", "volleyball"):
        for a, b in combinations(sources, 2):
            families = (sources[a], sources[b])
            # Samotný názov zdroja nestačí na zhodu. Rozpor nesmie skryť ani neúplná noha.
            legs = [dict(bookmaker=k, family=sources[k], source="prematch-cdp" if k == "TipsportSK" else "prematch")
                    for k in (a, b)]
            for key in ("h2h", "h2h_regtime", "1h_h2h", "set1_h2h", "pts_ah_-1.5", "pts_totals_95.5",
                        "totals_2.5", "home_totals_2.5", "btts", "dc", "dnb_home"):
                status, risks = settlement.settlement_status(key, sport, families)
                assert status != settlement.VERIFIED, (sport, key, families)
                unresolved = set(families) == {"Fortuna", "Synottip"}
                assert all(f"postponement_{f}" in risks for f in families)
                if set(families) == {"Tipsport", "PERIX"}:
                    assert "oprava" in " ".join(settlement.RISKS[r] for r in risks).lower()
                for pair in (legs, legs[::-1]):
                    assert settlement_tiers(sport, key, pair) == {
                        "completed": "unverified", "postponement": "unverified" if unresolved else "different",
                    }, (sport, key, families)
    # Široký kľúč EVIDENCE nesmie zakryť neistotu ani pri platnej časovej zhode.
    for a, b in combinations(sources, 2):
        legs = [dict(bookmaker=k, family=sources[k], source="prematch-cdp" if k == "TipsportSK" else "prematch")
                for k in (a, b)]
        assert settlement_tiers("tennis", "h2h", legs)["postponement"] == "unverified"
        assert settlement.settlement_status("h2h", "tennis", (sources[a], sources[b]))[0] == "unverified"
    for sport in ("soccer", "basketball", "handball", "icehockey", "volleyball", "tennis"):
        for market in ("h2h", "h2h_regtime", "set1_h2h", "1h_h2h", "totals_2.5", "totals_2.0"):
            assert settlement.settlement_status(market, sport, ("PERIX", "Tipsport"))[0] == "unverified"


def test_completed_exact_native_thresholds() -> None:
    from . import settlement_tiers as st
    from .settlement_rules import tipos_ah
    from .arbitrage import leg_interval

    def leg(book, typ, title, label, role, sem):
        return dict(bookmaker=book, family=st._BOOKS[book][0], source="prematch", fixture="1",
                    market_id="m", selection_id=role, event_name="Alpha - Beta", type_id=typ,
                    outcome=role, semantics=sem, market_name=title, selection_name=label)

    def check(sport, key, a, b, verdict="verified"):
        for legs in ([a, b], [b, a]):
            tiers = st.settlement_tiers(sport, key, legs)
            assert st.completed_verdict(legs, tiers, "unverified") == verdict, (sport, key, tiers)
            assert st.completed_verdict(legs, tiers, "incompatible") == "incompatible"

    ah = dict(family="handicap", way=2, period="match", scope="regulation", unit="goals",
              line=-1.5, side=None, parts=())
    away = leg("Tipos", "24", "Handicap", "Tím 2 (+1.5)", "away", ah)
    for sport, prefix, code, ft in (("soccer", "", "458", "00-0b"), ("icehockey", "rt_", "459", "0w-04"),
                                    ("handball", "rt_", "409", "0y-04")):
        key = prefix + "ah_-1.5"
        peers = [leg("NikeSK", code, "Handicap", "Alpha -1.5", "home", ah),
                 leg("Synottip", "24", "Handicap", "Tím 1 (-1.5)", "home", ah),
                 leg("FortunaSK", "ufo:mtyp:" + ft, "Handicap v zápase -1.5" if prefix else "Handicap -1.5",
                     {"soccer": "Alpha (-1.5)", "handball": "1 -1.5", "icehockey": "1 (-1.5)"}[sport], "home", ah)]
        for peer in peers:
            check(sport, key, peer, away)
            check(sport, key, peer, dict(away, event_name="Beta – ALPHA"), "unverified")
            check(sport, key, peer, dict(away, native_role="home"), "unverified")
            check(sport, key, peer, None, "unverified")
            reversed_line = dict(away, semantics=dict(ah, line=1.5), selection_name="Tím 2 (-1.5)")
            check(sport, key, peer, dict(reversed_line, event_name="Beta - Alpha"), "unverified")
            check(sport, key, peer, dict(reversed_line, native_role="home"), "unverified")
            check(sport, key, peer, dict(away, selection_name="Tím 2 (-1.5)"), "unverified")
        check(sport, key, peers[0], dict(away, selection_name="Tím 2 (+2.5)", semantics=dict(ah, line=-2.5)),
              "incompatible")
        check(sport, key, dict(away, outcome="home", selection_name="Tím 1 (-1.5)"),
              dict(peers[0], outcome="away", selection_name="Beta +1.5"), "unverified")
        check(sport, key, peers[0], dict(away, semantics=dict(ah, scope="overtime")), "unverified")

    home = leg("NikeSK", "458", "Handicap", "Alpha -1.5", "home", ah)
    other = leg("FortunaSK", "ufo:mtyp:00-0b", "Handicap +1.5", "Beta (-1.5)", "away", dict(ah, line=1.5))
    triple = [home, other, dict(away, event_name="Beta - Alpha")]
    for i in range(3):
        assert st.settlement_tiers("soccer", "ah_-1.5", triple[i:] + triple[:i])["completed"] == "incompatible"

    dc = leg("NikeSK", "361", "Zápas – dvojtip", "1X", "1X",
             dict(ah, family="double_chance", way=3, unit=None, line=None))
    step_away = dict(away, semantics=dict(ah, line=0.5), selection_name="Tím 2 (-0.5)")
    check("soccer", "ah_+0.5=away~dc=1X", step_away, dc, "unverified")
    check("soccer", "ah_+0.5=away~dc=1X", step_away, dict(dc, family=[]), "unverified")

    for h in (4.0, -2.0):
        k = f"ah_{h:+}~ah_{h-0.5:+}"
        t = leg("Tipos", "24", "Handicap", f"Tím 1 ({h:+g})", "home", dict(ah, line=h))
        n = leg("NikeSK", "458", "Handicap", f"Beta {0.5-h:+}", "away", dict(ah, line=h-0.5))
        check("soccer", k, t, n)
        opposite = leg("FortunaSK", "ufo:mtyp:00-0b", f"Handicap {0.5-h:+}", f"Alpha ({0.5-h:+})",
                       "home", dict(ah, line=0.5-h))
        assert st.settlement_tiers("soccer", k, [n, opposite, dict(t, event_name="Beta - Alpha")])[
            "completed"] == "incompatible"
        check("soccer", k, dict(t, event_name="Beta - Alpha"), n, "unverified")
        check("soccer", k, dict(t, event_name="Alpha - ALPHA"), n, "unverified")
        check("soccer", k, dict(t, event_name="Beta - Alpha"),
              dict(n, outcome="home", selection_name=f"Alpha {h-0.5:+}"), "incompatible")
        check("soccer", k, dict(t, event_name="Beta - Alpha"),
              dict(n, selection_name="Beta +5.5", semantics=dict(ah, line=-5.5)), "incompatible")
        check("soccer", k, dict(t, selection_name=f"Tím 1 ({h:+})"), n)
        check("soccer", k, dict(t, selection_name=f"Tím 1 ({-h:+})"), n, "unverified")
        check("soccer", k, dict(t, semantics=dict(ah, line=h+0.25)), n, "unverified")
        check("soccer", k, t, dict(n, type_id="459"), "unverified")
        check("soccer", k, t, dict(n, selection_name=f"Beta {-h-0.5:+}", semantics=dict(ah, line=h+0.5)),
              "incompatible")
        check("soccer", f"ah_{h:+}~ah_{h+0.5:+}", t, n, "unverified")
        check("soccer", f"ah_{h:+}", t, n, "unverified")
        assert tipos_ah(-h, h, "home", 2.1, False) == 1
        lo, hi = leg_interval(k.split("~")[1], "away")
        for d in range(-10, 11):
            assert (tipos_ah(d, h, "home", 2.1, False) == 2.1) != (lo <= d <= hi)

    for side, team, ht, ft, nt, gt in (("home", "Alpha", "27", "06", "1989", "05"),
                                      ("away", "Beta", "28", "07", "1990", "06")):
        for role, other, label, opp, tip in (("over", "under", "Viac", "Menej", "Pod"),
                                            ("under", "over", "Menej", "Viac", "Nad")):
            sem = dict(ah, family="totals", side=side, line=7.5)
            t = leg("Tipos", ht, f"{team} celkový počet gólov", f"{tip} (7.5)", other, sem)
            f = leg("FortunaSK", "ufo:mtyp:0y-" + ft, f"{team} počet gólov v zápase 7.5", f"{label} ako 7.5", role, sem)
            check("handball", side+"_rt_totals_7.5", f, t)
            swapped = "Beta" if side == "home" else "Alpha"
            check("handball", side+"_rt_totals_7.5", f, dict(t, event_name="Beta - Alpha",
                  market_name=f"{swapped} celkový počet gólov"), "unverified")
            check("handball", side+"_rt_totals_7.5", f, dict(t, market_name="Celkový počet gólov"), "unverified")
            check("handball", side+"_rt_totals_7.5", f, dict(t, semantics=dict(sem, line=8.5),
                                                           selection_name=f"{tip} (8.5)"), "incompatible")
            sem = dict(sem, unit="games", scope="na")
            n = leg("NikeSK", nt, f"Alpha - Beta: {team} Počet gemov v zápase", f"{opp} ako 7.5", other, sem)
            f = leg("FortunaSK", "ufo:mtyp:0x-" + gt, f"{team} počet gemov 7.5", f"{label} ako 7.5", role, sem)
            key = side+"_games_totals_7.5"
            check("tennis", key, f, n, "unverified")  # Niké §14/18, nie počítanie TB


def test_native_signoff() -> None:
    from itertools import permutations
    from unittest.mock import patch
    from . import settlement_tiers as st

    def leg(book, typ, title, pick, role, sem, mid="m", sid=None):
        return dict(bookmaker=book, family=st._BOOKS[book][0], fixture="1", type_id=typ,
                    source="prematch-cdp" if book == "TipsportSK" else "prematch",
                    event_name="Alpha - Beta", market_name=title, selection_name=pick, outcome=role,
                    market_id=mid, selection_id=sid or role, semantics=sem)

    def check(sport, market, legs, want="verified"):
        for order in (legs, legs[::-1]):
            tiers = st.settlement_tiers(sport, market, order)
            assert st.completed_verdict(order, tiers) == want, (sport, market, tiers, order)
            assert st.completed_verdict(order, tiers, "incompatible") == "incompatible"

    win = dict(family="winner", way=2, period="match", scope="overtime", unit=None, line=None, side=None, parts=())
    for sport, rows in (
        ("basketball", [("FortunaSK", "ufo:mtyp:0i-04", "Víťaz zápasu (vrátane predĺženia)"),
                        ("NikeSK", "172", "Víťaz zápasu do rozhodnutia"), ("MonacoBetSK", "140", "Winner (incl. overtime)"),
                        ("Tipos", "13", "Víťaz (vrátane predĺženia)"), ("Synottip", "13", "Víťaz (vrátane predĺženia)")]),
        ("icehockey", [("FortunaSK", "ufo:mtyp:0w-0d", "Víťaz zápasu do rozhodnutia"),
                       ("NikeSK", "324", "Víťaz zápasu do rozhodnutia"),
                       ("Tipos", "100", "Víťaz (vrátane predĺženia a nájazdov)"),
                       ("Synottip", "100", "Víťaz (vrátane predĺženia a nájazdov)")]),
        ("volleyball", [(b, t, "Winner" if b == "MonacoBetSK" else "Víťaz zápasu") for b, t in
                        (("FortunaSK", "ufo:mtyp:0m-00"), ("NikeSK", "366"), ("Tipos", "2"), ("Synottip", "2"),
                         ("MonacoBetSK", "1213"), ("TipsportSK", "WINNER_2W-1/1"))]),
    ):
        for pair in permutations(rows, 2):
            legs = []
            for i, (book, typ, title) in enumerate(pair):
                pick = ("Alpha", "Beta")[i] if book in ("NikeSK", "TipsportSK") else str(i+1)
                sid = None
                if typ == "140":
                    sid, pick = (("50291", "Domáci"), ("50293", "Hostia"))[i]
                elif typ == "1213":
                    sid, pick = (("1", "$h vyhráva"), ("3", "$a vyhráva"))[i]
                legs.append(leg(book, typ, title, pick, ("home", "away")[i],
                                dict(win, scope="na") if sport == "volleyball" else win, typ+":NULL", sid))
            a, b = legs
            if sport == "volleyball" and b["bookmaker"] == "TipsportSK":
                check(sport, "h2h", [a, dict(b, type_id="WINNER_WHOLE_MATCH", market_name="WINNER_WHOLE_MATCH",
                                            selection_name="2")])
            check(sport, "h2h", legs)
            check(sport, "h2h", [a, dict(b, market_name="Postup")], "unverified")
            check(sport, "h2h", [a, dict(b, event_name="Beta - Alpha")], "unverified")
            with patch.dict(st.SIGNOFFS, {(sport, "native_label"): {}}):
                check(sport, "h2h", legs, "unverified")

    # Rovnaký názov oboch strán. Stranu dokazuje natívny box, nie názov celého trhu.
    from dataclasses import asdict
    from .bookmakers.tipsport.mapping import classify_verdict

    for sport, typ, title, market in (
        ("soccer", "ufo:mtyp:00-10", "Alpha počet gólov 0.5", "home_totals_0.5"),
        ("handball", "ufo:mtyp:0y-06", "Alpha počet gólov v zápase 0.5", "home_rt_totals_0.5"),
    ):
        peer = leg("FortunaSK", typ, title, "Menej ako 0.5", "under",
                   dict(win, family="totals", scope="regulation", side="home", unit="goals", line=0.5))
        code, label = "TOTAL_PARTICIPANT-1/1", "Počet gólov tímu v zápase"
        for box, side in (("Alpha", "home"), ("Beta", "away"), ("Unknown", None), ("Conflict", None), (None, None)):
            mapped = classify_verdict(sport, code, label, ["1", "2"], segment=box,
                                      names=["Viac ako 0.5", "Menej ako 0.5"],
                                      known={"Alpha": "home", "Beta": "away", "Conflict": None})
            if side is None:
                assert mapped.semantics is None
                continue
            assert mapped.semantics.side == side
            pick = leg("TipsportSK", code, label, "Viac ako 0.5", mapped.roles["1"], asdict(mapped.semantics))
            check(sport, market, [pick, peer], "verified" if side == "home" else "incompatible")

    btts = dict(win, family="btts", scope="regulation")
    yes = leg("Synottip", "36", "Obaja dajú gól", "Áno", "yes", btts)
    no = leg("Tipos", "36", "Obaja dajú gól", "Nie", "no", btts)
    check("soccer", "btts", [yes, no])
    check("soccer", "btts~btts", [yes, no], "unverified")
    home = dict(win, family="totals", scope="regulation", side="home", unit="goals", line=0.5)
    lo = leg("FortunaSK", "ufo:mtyp:00-10", "Alpha počet gólov 0.5", "Viac ako 0.5", "over", home)
    hi = leg("Tipos", "28", "Beta celkový počet gólov", "Pod (1.5)", "under", dict(home, side="away", line=1.5))
    for middle in ("home_totals_0.5~home_totals_1.5", "home_totals_0.5=over~home_totals_1.5=under"):
        check("soccer", middle, [lo, hi], "incompatible")
        check("soccer", middle, [lo, dict(hi, market_name="Alpha celkový počet gólov", event_name="Beta - Alpha")],
              "unverified")
    sets = dict(win, family="handicap", scope="na", unit="sets", line=2.5)
    fa = leg("FortunaSK", "ufo:mtyp:0m-01", "Handicap setov v zápase 2.5", "Alpha +2.5", "home", sets)
    ta = leg("Tipos", "9", "Sety - Handicap", "Tím 2 (-2.5)", "away", sets)
    check("volleyball", "sets_ah_+2.5", [fa, ta])
    check("volleyball", "sets_ah_+2.5", [dict(fa, selection_name="Beta +2.5"), ta], "unverified")
    check("volleyball", "sets_ah_+2.5", [dict(fa, outcome="away", selection_name="Beta -2.5"),
          dict(ta, outcome="home", selection_name="Tím 1 (+2.5)")], "unverified")
    second = dict(win, family="totals", scope="regulation", period="half2", side="away", unit="goals", line=0.5)
    tt = leg("Tipos", "91", "2. polčas - Tím2 počet gólov", "Nad (0.5)", "over", second)
    ff = leg("FortunaSK", "ufo:mtyp:00-3d", "2.polčas: Beta počet gólov 0.5", "Menej ako 0.5", "under", second)
    check("soccer", "away_2h_totals_0.5", [tt, ff])
    check("soccer", "away_2h_totals_0.5", [dict(tt, semantics=dict(second, side="home")), ff], "unverified")
    total = dict(win, family="totals", line=4.5, unit="goals")
    ot = leg("Tipos", "102", "Počet gólov (vrátane predĺženia a nájazdov)", "Nad (4.5)", "over", total)
    ft = leg("FortunaSK", "ufo:mtyp:0w-0f", "Počet gólov do rozhodnutia 4.5", "Menej ako 4.5", "under", total)
    check("icehockey", "totals_4.5", [ot, ft])
    rt = dict(ft, type_id="ufo:mtyp:0w-05", market_name="Počet gólov v zápase 4.5", semantics=dict(total, scope="regulation"))
    check("icehockey", "totals_4.5", [ot, rt], "incompatible")  # 2:2 → 3:2
    check("icehockey", "totals_4.5", [ot, dict(ft, semantics=rt["semantics"])], "unverified")
    ah = dict(win, family="handicap", line=-1.5, unit="points")
    f = leg("FortunaSK", "ufo:mtyp:0i-06", "Handicap (vrátane predĺženia) -1.5", "1 (-1.5)", "home", ah)
    away = leg("Tipos", "182", "Handicap (vrátane predĺženia)", "Tím 2 (+1.5)", "away", ah)
    check("basketball", "pts_ah_-1.5", [f, away])
    for line in (-1.25, -1.75, -1.0, 0.0):
        bad = dict(ah, line=line)
        check("basketball", f"pts_ah_{line:+}", [
            dict(f, market_name=f"Handicap (vrátane predĺženia) {line:+}", selection_name=f"1 ({line:+})", semantics=bad),
            dict(away, semantics=bad, selection_name=f"Tím 2 ({-line:+})")], "unverified")
    host = dict(away, outcome="home", selection_id="1", selection_name="Tím 1 (-1.5)")
    peer = dict(f, selection_name="2 (+1.5)", outcome="away", selection_id="2")
    check("basketball", "pts_ah_-1.5", [host, peer])
    plus = dict(host, selection_name="Tím 1 (+0.5)", semantics=dict(ah, line=0.5))
    minus = dict(peer, selection_name="2 (-0.5)", market_name="Handicap (vrátane predĺženia) 0.5",
                 semantics=dict(ah, line=0.5))
    check("basketball", "pts_ah_+0.5", [plus, minus])
    peer25 = dict(peer, selection_name="2 (+2.5)", market_name="Handicap (vrátane predĺženia) -2.5",
                  semantics=dict(ah, line=-2.5))
    middle = "pts_ah_-1.5~pts_ah_-2.5"
    check("basketball", middle, [host, peer25])
    for label in ("-2", "-2.0", "1.5", "-1.50000000000000001", "-1.5e0"):
        wrong = dict(host, selection_name=f"Tím 1 ({label})")
        check("basketball", "pts_ah_-1.5", [wrong, peer], "unverified")
        check("basketball", middle, [wrong, peer25], "unverified")
    for label in ("+0", "+0.0", "0.5", "-0.5"):
        check("basketball", "pts_ah_+0.5", [dict(plus, selection_name=f"Tím 1 ({label})"), minus], "unverified")
    check("basketball", "pts_ah_-1.5", [f, dict(away, selection_name="Tím 2 (+2)")], "unverified")
    check("basketball", "pts_ah_-2.5~pts_ah_-1.5", [host, peer25], "unverified")
    check("basketball", "pts_ah_-1.5=home~pts_ah_-2.5=away", [host, peer25], "unverified")
    with patch.dict(st.SIGNOFFS, {("basketball", "tipos_182_home"): {}}):
        check("basketball", "pts_ah_-1.5", [host, peer], "unverified")
        check("basketball", middle, [host, peer25], "unverified")
        check("basketball", "pts_ah_-1.5", [f, away])
    for change in (dict(type_id="68"), dict(selection_name="Tím 1 (+1.5)"),
                   dict(semantics=dict(ah, scope="regulation")), dict(semantics=dict(ah, way=3))):
        check("basketball", "pts_ah_-1.5", [dict(host, **change), peer], "unverified")
    for change in (dict(type_id=""), dict(bookmaker="Stake", family="Stake"), dict(market_name="Handicap")):
        check("basketball", "pts_ah_-1.5", [host, dict(peer, **change)], "unverified")
        check("basketball", middle, [host, dict(peer25, **change)], "unverified")
    for line in (-1.25, -1.75, -1.0, 0.0):
        bad = dict(ah, line=line)
        invalid = dict(host, semantics=bad, selection_name=f"Tím 1 ({line:+})")
        assert st._proof("basketball", invalid) is None
        check("basketball", f"pts_ah_{line}", [
            invalid, dict(peer, semantics=bad, selection_name=f"2 ({-line:+})",
                          market_name=f"Handicap (vrátane predĺženia) {line}")], "unverified")
    away25 = dict(away, selection_name="Tím 2 (+2.5)", semantics=dict(ah, line=-2.5))
    check("basketball", "pts_ah_-1.5~pts_ah_-2.5", [f, away25])
    check("basketball", "pts_ah_-2.5~pts_ah_-1.5", [f, away25], "unverified")
    check("basketball", "pts_ah_-1.5~pts_ah_-2.5", [f, dict(away25, selection_name="Tím 2 (-2.5)")], "unverified")
    q = dict(total, unit="points", period="quarter2", scope="regulation", line=54.5)
    mb = leg("MonacoBetSK", "378", "{!quarternr} quarter - total", "{!quarternr} quarter - total_+ {total}",
             "over", q, "378:quarternr=2,total=54.5", "201175")
    sy = leg("Synottip", "244", "2. štvrtina - Počet bodov", "Pod (54.5)", "under", q)
    check("basketball", "q2_pts_totals_54.5", [mb, sy])
    for bad in (dict(market_id="378:quarternr=3,total=54.5"), dict(selection_id="201176"), dict(type_id="871")):
        check("basketball", "q2_pts_totals_54.5", [dict(mb, **bad), sy], "unverified")
    for n in (53.5, 55.5):
        peer = dict(sy, selection_name=f"Pod ({n})", semantics=dict(q, line=n))
        check("basketball", f"q2_pts_totals_54.5~q2_pts_totals_{n}", [mb, peer], "verified" if n > 54.5 else "unverified")


def run() -> None:
    test_native_signoff()
    test_tennis_completion_preserves_exception_warnings()
    test_completed_exact_native_thresholds()
    test_six_book_matrix()
    test_tipsport_total_mixed_versions()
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
    test_settlement_tiers_citations_and_integrity()
    test_settlement_tiers_3way_incompatible_propagation()
    test_settlement_tiers_promoted_real_fixtures_and_negative_ledger()
    test_combo_settlement_incompatibility_propagation()
    test_settlement_tiers_r19_eh_combos_cross_and_bball_ah()
    print("settlement_tests: OK")


if __name__ == "__main__":
    run()
