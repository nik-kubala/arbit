"""Offline testy: python -m surebet.tests [--jobs 1..12] [--match PATTERN] [--fail-fast] [--list]."""
import argparse
import fnmatch
from importlib import import_module
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from .arbitrage import calc_stakes
from .matcher import similarity


def _test_near_misses_equivalence():
    """Rýchla zhoda `_near_misses` s referenčnou implementáciou vrátane hraničného prípadu `s1 < 0.2, s1+s2 > t1+t2`."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from . import main as _m
    from .matcher import similarity as _sim

    base = datetime.now(timezone.utc) + timedelta(hours=2)

    def mk(home, away, book, minutes=0, sport="soccer"):
        q = SimpleNamespace(bookmaker=book)
        return SimpleNamespace(sport=sport, live=False, start=base + timedelta(minutes=minutes),
                               home=home, away=away, markets={"h2h": {"home": [q]}})

    evs = [
        mk("Manchester United", "Liverpool", "FortunaSK", 0),
        mk("Man Utd", "Liverpool FC", "NikeSK", 10),
        mk("Liverpool FC", "Man United", "Tipos", 15),   # prehodené strany
        mk("Arsenal", "Chelsea", "FortunaSK", 20),
        mk("ZZZZZ", "Chelsea FC", "NikeSK", 25),         # s1 < 0.2, s2 > 0.8
        mk("Chelsea FC", "QQQQQ", "TipsportSK", 30),     # t1 = 0, t2 > 0.8
        mk("Slovan Bratislava", "Spartak Trnava", "Stake", 35),
        mk("Slovan Bratislava", "Trencin", "Synottip", 40),
        mk("Real Madrid", "Barcelona", "FortunaSK", 500),  # mimo 3h okna
        mk("Real Madrid CF", "FC Barcelona", "NikeSK", 10),
        mk("Djokovic N.", "Alcaraz C.", "FortunaSK", 0, sport="tennis"),
        mk("Novak Djokovic", "Carlos Alcaraz", "NikeSK", 400, sport="tennis"),  # v 8h tenis okne
        # Hraničný prípad: priama orientácia má s1 < 0.2 (neprejde), ale s1+s2 > t1+t2 (t prejde samo o sebe!)
        mk("X", "Barcelona FC", "FortunaSK", 60, sport="handball"),
        mk("Barcelona FC", "Barcelona FC", "NikeSK", 65, sport="handball"),
    ]
    saved = dict(_m._NEAR)
    try:
        _m._NEAR["at"] = 0.0
        _m._NEAR["rows"] = []
        got = _m._near_misses(evs)

        # Referenčná implementácia bez skratiek
        lim = datetime.now(timezone.utc) + timedelta(hours=24)
        by = {}
        for ev in evs:
            if ev.start <= lim and not ev.live:
                books = frozenset(q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs)
                by.setdefault(ev.sport, []).append((ev, books))
        exp = []
        for sport, lst in by.items():
            win = 8 * 3600 if sport == "tennis" else 3 * 3600
            lst.sort(key=lambda x: x[0].start)
            for i, (a, ba) in enumerate(lst):
                for b, bb in lst[i + 1:]:
                    dt = (b.start - a.start).total_seconds()
                    if dt > win:
                        break
                    if ba & bb:
                        continue
                    s1, s2 = _sim(a.home, b.home), _sim(a.away, b.away)
                    t1, t2 = _sim(a.home, b.away), _sim(a.away, b.home)
                    if s1 + s2 < t1 + t2:
                        s1, s2 = t1, t2
                    if max(s1, s2) >= 0.8 and min(s1, s2) >= 0.3 or (s1 + s2) / 2 >= 0.6:
                        exp.append({"sport": sport, "score": round((s1 + s2) / 2, 2), "dt_min": round(dt / 60),
                                    "a": f"{a.home} – {a.away}", "a_books": sorted(ba)[:4],
                                    "b": f"{b.home} – {b.away}", "b_books": sorted(bb)[:4]})
        exp.sort(key=lambda r: -r["score"])
        exp = exp[:80]
        assert got == exp, (got, exp)
    finally:
        _m._NEAR.clear()
        _m._NEAR.update(saved)


def _setup():
    # scan_once v starších testoch presmeruje len sent/history/state – neisté tipy (D2) by inak
    # zapisovali provisional_sent.json / surebets_provisional.jsonl do pracovného adresára
    import tempfile as _tfp
    from pathlib import Path as _Pp
    from . import main as _mp
    _dp = _Pp(_tfp.mkdtemp(prefix="surebet-tests-prov-"))
    _mp.PROV_SENT_FILE, _mp.PROV_HISTORY_FILE = _dp / "provisional_sent.json", _dp / "surebets_provisional.jsonl"
    # staršie testy berú Bet365 ako bežnú stávkovku; referenčný režim (REFERENCE_ONLY_BOOKS) overuje
    # settlement_rules_tests s vlastným nastavením
    from . import settlement_rules as _sr
    _sr.REFERENCE_ONLY = frozenset()


def _core():
    _test_near_misses_equivalence()
    _setup()
    # Hodnoty zo screenshotov BetBurger bota
    p, s = calc_stakes([2.375, 1.86], 100)
    assert round(p, 2) == 4.31 and s == [43.92, 56.08], (p, s)
    p, s = calc_stakes([2.62, 1.85], 100)
    assert round(p, 2) == 8.43 and s == [41.39, 58.61], (p, s)
    p, s = calc_stakes([2.2, 2.73], 100)
    assert round(p, 2) == 21.81 and s == [55.38, 44.62], (p, s)   # najhorší prípad centov (plan 11.9), nie teoretický 21.83
    # Zaokrúhlenie vkladov na celé eurá
    p, s = calc_stakes([2.375, 1.86], 100, round_to=1)
    assert s == [44, 56], s
    p, s = calc_stakes([1.8, 2.625], 100, round_to=1)          # 59,32 + 40,68 -> 59 + 41 (bežné zaokrúhlenie)
    assert s == [59, 41], s
    for pr in ([2.05, 2.0], [1.91, 2.25], [3.75, 1.39], [2.9, 3.6, 3.1], [1.5, 5.2, 9.0]):   # súčet vždy 100
        p, s = calc_stakes(pr, 100, round_to=1)
        assert abs(sum(s) - 100) < 1e-9 and all(abs(x * 10 - round(x * 10)) < 1e-9 for x in s) \
            and min(a * b for a, b in zip(s, pr)) >= 100, (pr, s)
    p, s = calc_stakes([1.67, 2.625], 200, round_to=5)          # na 5 €: vždy zaokrúhlené, ak zisk ostane ≥ 0
    assert all(x % 2.5 == 0 for x in s) and min(a * b for a, b in zip(s, [1.67, 2.625])) >= sum(s), s
    # Malý zisk: zaokrúhlenie nesmie zmazať garantovaný zisk (inak ostanú centy)
    p, s = calc_stakes([2.03, 1.99], 100, round_to=1)
    assert min(a * b for a, b in zip(s, [2.03, 1.99])) > sum(s), s
    # 1 % s nerovnakými kurzami: celé eurá by dali len +0,10 € -> po 0,10 € (Poľsko – V. Británia, 7. 11.)
    p, s = calc_stakes([4.53, 1.3], 100, round_to=1)
    assert sum(s) == 100 and min(a * b for a, b in zip(s, [4.53, 1.3])) - 100 >= 0.5 * p, (p, s)
    # Žiadna arbitráž
    p, _ = calc_stakes([1.9, 1.9], 100)
    assert p < 0
    # Párovanie mien
    assert similarity("Sardo, Gabriel", "Gabriel Sardo") == 1.0
    assert similarity("Peter Kovač", "Kovac, Peter") == 1.0
    assert similarity("Woking FC", "Woking") == 1.0
    assert similarity("Fils A.", "Fils Arthur") > 0.9
    assert similarity("Shelton B.", "Ben Shelton") > 0.9
    assert similarity("Fils A.", "Fils Bernard") < 0.9
    assert similarity("Leeds United", "Leeds") >= 0.9
    assert similarity("Hamburger SV", "Hamburg") >= 0.9
    assert similarity("Borussia Monchengladbach", "Mönchengladbach") >= 0.9
    assert similarity("Manchester United", "Manchester City") < 0.8
    assert similarity("Boston Celtics", "Atlanta Hawks") < 0.6
    # B-tím, juniori a ženy nie sú hlavný tím
    assert similarity("Sparta Praha", "Sparta Praha B") == 0
    assert similarity("Slavia Praha", "Slavia Praha U19") == 0
    assert similarity("Arsenal", "Arsenal Women") == 0
    assert similarity("Haddad Maia B.", "Beatriz Haddad Maia") > 0.9
    # Zlučovanie nesmie meniť dáta zdrojov (cachujú sa medzi skenmi)
    from datetime import datetime, timedelta, timezone
    from .matcher import merge_sources
    from .models import Event, Quote
    t = datetime(2030, 1, 1, tzinfo=timezone.utc)
    a = Event("a", "soccer", "L", "Plzen", "Sparta", t)
    a.add_quote("h2h", "home", Quote("A", 2.0))
    b = Event("b", "soccer", "L", "Sparta", "Plzen", t)
    b.add_quote("h2h", "home", Quote("B", 2.1))
    for _ in range(3):
        m = merge_sources([[a], [b]])
        assert len(m) == 1 and len(m[0].markets["h2h"]["home"]) == 1 and len(m[0].markets["h2h"]["away"]) == 1
    assert len(a.markets["h2h"]["home"]) == 1 and b.home == "Sparta"
    # dva zápasy z jedného zdroja sa nezlúčia
    a2 = Event("a2", "soccer", "L", "Plzen", "Sparta", t)
    assert len(merge_sources([[a, a2]])) == 2
    # Polymarket: trh "vyhrá domáci?" -> 1 (áno) a X2 (nie); spread hostí -> handicap domácich
    from .providers.polymarket import Polymarket
    g = {"home": "Everton FC", "away": "Coventry City FC"}
    leg = Polymarket._leg({"sportsMarketType": "moneyline", "question": "Will Everton FC win on 2026-11-06?",
                           "clobTokenIds": '["1","2"]', "outcomes": '["Yes","No"]'}, g)
    assert leg[2:] == (("h2h", "home"), ("dc", "X2")), leg
    leg = Polymarket._leg({"sportsMarketType": "spreads", "line": -1.5, "question": "Spread: Coventry City FC (-1.5)",
                           "clobTokenIds": '["1","2"]', "outcomes": '["Coventry City FC","Everton FC"]'}, g)
    assert leg[2:] == (("ah_+1.5", "away"), ("ah_+1.5", "home")), leg
    assert round(Polymarket()._odds(0.5), 3) == round(1 / 0.5125, 3)
    # Hokej: víťaz s predĺžením (Bet365) + opačná dvojitá šanca v riadnom čase (Tipsport)
    from .arbitrage import find_surebets
    h = Event("h", "icehockey", "L", "Trinec", "Liberec", t)
    h.add_quote("h2h", "home", Quote("Bet365", 1.80))
    h.add_quote("h2h", "away", Quote("Bet365", 2.10))
    h.add_quote("dc", "X2", Quote("TipsportCZ", 2.40))
    sbs = find_surebets([h], 100, 1, 30)
    assert [x.market for x in sbs] == ["crossot_home"] and round(sbs[0].profit_pct, 2) == 2.85, sbs   # najhorší prípad centov (plan 11.9)
    # Handicap: obe konvencie zápisu (vlastná čiara hostí / čiara domácich pri oboch – BC.Game)
    from .providers.pulsescore import PulseScoreTipsport as PT
    base = {"eventId": "1", "home": "A", "away": "B", "startTime": "2030-01-01T00:00:00Z"}
    for sels in ([("HOME", -1.5, 2.8), ("AWAY", 1.5, 1.4)], [("HOME", -1.5, 2.8), ("AWAY", -1.5, 1.4)]):
        raw = dict(base, markets=[{"canonicalMarket": "ASIAN_HANDICAP", "period": "FULL_TIME", "selections":
               [{"canonicalOutcome": o, "line": li, "odds": od} for o, li, od in sels]}])
        e = PT._parse(raw, "soccer")
        assert set(e.markets) == {"ah_-1.5"} and set(e.markets["ah_-1.5"]) == {"home", "away"}, e.markets
    # Orbit: rebrík čiar v jednom trhu, hostia s vlastnou čiarou
    raw = dict(base, markets=[{"canonicalMarket": "ASIAN_HANDICAP", "period": "FULL_TIME", "selections": [
        {"canonicalOutcome": "HOME", "line": -0.5, "odds": 2.26}, {"canonicalOutcome": "HOME", "line": 0.5, "odds": 1.38},
        {"canonicalOutcome": "AWAY", "line": 0.5, "odds": 1.68}, {"canonicalOutcome": "AWAY", "line": -0.5, "odds": 3.1}]}])
    e = PT._parse(raw, "soccer")
    assert e.markets["ah_-0.5"]["away"][0].price == 1.68 and e.markets["ah_+0.5"]["away"][0].price == 3.1, e.markets
    # Sledovanie tipov: platí, kým zisk s tými istými kurzmi ≥ 0; starší kurz (starý výpis) nie je zmena
    import tempfile, time as _t
    from pathlib import Path as _P
    from .tracker import TipTracker, load as tload, report as treport
    tmp = _P(tempfile.mkdtemp()) / "t.jsonl"
    now = _t.time()
    def tev(p_home, p_away, ts):
        e = Event("x", "soccer", "L", "A", "B", datetime.now(timezone.utc) + timedelta(hours=2))
        e.add_quote("ah_-0.5", "home", Quote("Bet365", p_home, updated=ts))
        e.add_quote("ah_-0.5", "away", Quote("Pinnacle (PS3838)", p_away, updated=ts))
        return e
    e0 = tev(2.10, 2.05, now)
    sb = find_surebets([e0], 100, 0, 30)[0]
    tr = TipTracker(tmp)
    tr.add(sb, live=False, sent_at=now - 40)
    tr.update([tev(2.10, 2.05, now)], False)                  # 40 s: stále platí
    tr.update([tev(1.80, 2.05, now - 900)], False)            # starý výpis Bet365 – ignorovať
    assert tr.active and not tmp.exists()
    tr.update([tev(1.90, 2.05, now + 5)], False)              # čerstvý pokles -> koniec
    rows = tload(tmp)
    assert not tr.active and len(rows) == 1 and rows[0]["checks"]["30"] is not None, rows
    assert rows[0]["checks"]["60"] is None and "Bet365" in rows[0]["reason"], rows
    assert "PREMATCH" in treport(tmp)
    # Moje stávkovky + záloha: hlavný tip len z mojich, záloha s inou stávkovkou v jednej nohe
    from .arbitrage import alternative
    from .notifier import format_alt
    m = Event("m", "soccer", "L", "A", "B", t)
    m.add_quote("ah_-0.5", "home", Quote("Bet365", 2.10))
    m.add_quote("ah_-0.5", "away", Quote("TipsportCZ", 2.00))
    m.add_quote("ah_-0.5", "away", Quote("Pinnacle (PS3838)", 2.05))
    m.add_quote("ah_-0.5", "away", Quote("Stake", 2.20))
    my = ["bet365", "tipsport", "pinnacle"]
    main_sb = find_surebets([m], 100, 0, 30, books=my)[0]
    assert {l.bookmaker for l in main_sb.legs} == {"Bet365", "Pinnacle (PS3838)"}, main_sb
    alt = alternative(main_sb, 100, books=my)
    assert alt and {l.bookmaker for l in alt.legs} == {"Bet365", "TipsportCZ"}, alt
    assert find_surebets([m], 100, 0, 30)[0].legs[1].bookmaker == "Stake"
    assert "Záloha" in format_alt(alt, "🔁 Záloha")
    # Tipsport priorita: blízke kolo stiahne len strany do near_hours, vzdialené zápasy ostanú z minula
    from .providers.pulsescore import PulseScoreBook
    import time as _tm
    def _raw(i, h):
        return {"eventId": str(i), "home": f"H{i}", "away": f"A{i}", "league": "L", "live": False,
                "startTime": datetime.fromtimestamp(_tm.time() + h * 3600, timezone.utc).isoformat(),
                "markets": [{"canonicalMarket": "MATCH_RESULT", "period": "FULL_TIME", "selections": [
                    {"canonicalOutcome": c, "odds": 2.9} for c in ("HOME", "DRAW", "AWAY")]}]}
    pages = {1: [_raw(1, 2), _raw(2, 5)], 2: [_raw(3, 30), _raw(4, 40)], 3: [_raw(5, 60)]}
    calls = []
    pb = PulseScoreBook("k", "tipsport", ["soccer"], near_hours=24, far_every=3)
    pb._get = lambda path, page, limit: (calls.append(page) or
                                         {"events": pages[page], "hasNextPage": page < 3})
    assert len(pb.fetch()) == 5 and calls == [1, 2, 3]          # 1. kolo: všetko
    calls.clear(); pages[1] = [_raw(1, 2)]                       # zápas 2 zmizol
    got = {e.home for e in pb.fetch()}
    assert calls == [1, 2] and got == {"H1", "H3", "H4", "H5"}, (calls, got)   # 2. kolo: len blízke
    # Tipsport: české názvy krajín a "Ž" = ženy
    from .matcher import similarity as _sim
    assert _sim("Česko", "Czech Republic") == 1 and _sim("Španělsko", "Spain") == 1
    assert _sim("Slovensko U20", "Slovakia U20") == 1 and _sim("Slovensko U20", "Slovakia") == 0
    assert _sim("Chemik Police Ž", "Chemik Police") == 0 and _sim("Chemik Police Ž", "Chemik Police (W)") > 0.9
    # Tenis: Tipsport má iný (odhadovaný) čas – rovnaké mená do 3 h sa spárujú, podobné nie
    from .matcher import merge_sources as _ms
    t0 = datetime(2026, 11, 6, 10, 0, tzinfo=timezone.utc)
    def te(bk, h, a, mins):
        e = Event(bk + h, "tennis", "L", h, a, t0 + timedelta(minutes=mins))
        e.add_quote("h2h", "home", Quote(bk, 2.0)); e.add_quote("h2h", "away", Quote(bk, 1.9))
        return e
    m2 = _ms([[te("TipsportCZ", "Gill Felix", "Clarke Jay", 0)], [te("Bet365", "Felix Gill", "Jay Clarke", 40)]])
    assert len(m2) == 1, m2
    m2 = _ms([[te("TipsportCZ", "Gill Felix", "Clarke Jay", 0)], [te("Bet365", "Felix Gill", "Jay Clarkson", 40)]])
    assert len(m2) == 2
    assert _sim("M.Guo/H.Shi", "Guo/Shi") == 1 and _sim("Köge", "HB Koege") > 0.85
    assert _sim("Bayern München Ž", "Bayern Munich (W)") > 0.9
    assert _sim("RW Essen", "Rot-Weiss Essen") >= 0.9 and _sim("Pjunik Jerevan", "Pyunik Yerevan") == 1
    assert _sim("Breda", "NAC") == 1 and _sim("Llandudno", "The New Saints") < 0.5
    # Bet365 detail: liga bez zápasu do max_hours sa ďalšie kolo nesťahuje (do idle_recheck_sec)
    from .providers.bet365_pulsescore import Bet365Detail
    bd = Bet365Detail("k", ["A||near", "B||far"], max_hours=32)
    got = []
    def _fake(path, league):
        got.append(league)
        h = 2 if "near" in league else 200
        return [{"fi": league, "home": "H" + league, "away": "A", "bc": (datetime.now(timezone.utc) + timedelta(hours=h)).strftime("%Y%m%d%H%M%S"), "tabs": []}]
    bd._get = _fake
    bd._parse_markets = lambda ev, raw: True
    bd.fetch(); got.clear(); bd.fetch()
    assert got == ["A||near"], got
    # horúce ligy (zápas do hot_hours) každé kolo, neskoršie len raz za warm_recheck_sec; poradie od najbližšieho
    bd = Bet365Detail("k", ["C||mid", "A||near"], max_hours=48, hot_hours=12)
    def _fake2(path, league):
        got.append(league)
        h = 2 if "near" in league else 20
        return [{"fi": league, "home": "H" + league, "away": "A", "bc": (datetime.now(timezone.utc) + timedelta(hours=h)).strftime("%Y%m%d%H%M%S"), "tabs": []}]
    bd._get, bd._parse_markets = _fake2, (lambda ev, raw: True)
    bd.fetch(); got.clear(); bd.fetch()
    assert got == ["A||near"], got
    bd._fetched["C||mid"] -= 601; got.clear(); bd.fetch()
    assert got == ["A||near", "C||mid"], got
    # ďalšie surebety na zápase: kurzy, vklady a odkaz na tiket
    from .notifier import format_others
    from .models import Leg as _L, Surebet as _S, Event as _E
    _ev = _E(id="x", sport="soccer", league="L", home="Platense", away="Cacahuatique", start=datetime.now(timezone.utc))
    _o = format_others([_S(_ev, "h2h", 5.1, 100, [_L("home", "TipsportCZ", 2.75, 40, "https://t"),
                                                _L("away", "Bet365", 2.1, 60, "https://b", slip="https://slip")])])
    assert "Ďalšie na tomto zápase" in _o and "2.75" in _o and "Tiket" in _o and "slip" in _o and "40.00" in _o, _o
    # Bet365 nad férovým kurzom Pinnacle = starý kurz (Villarreal B pod 3.5: 1.6154 vs. trh ~1.5)
    from .main import _b365_off_market, _fair_price
    from .models import Quote as _Q
    _e2 = _E(id="v", sport="soccer", league="L", home="Villarreal B", away="Torremolinos", start=datetime.now(timezone.utc))
    _e2.add_quote("totals_3.5", "over", _Q("Pinnacle (PS3838)", 2.80))
    _e2.add_quote("totals_3.5", "under", _Q("Pinnacle (PS3838)", 1.48))
    for _o, _pr in (("home", 1.9), ("draw", 3.6), ("away", 4.0)):
        _e2.add_quote("h2h", _o, _Q("Orbit (Betfair)", _pr))
    assert abs(_fair_price(_e2, "totals_3.5", "under") - 1.5286) < 0.01
    assert abs(_fair_price(_e2, "dc", "X2") - 1 / ((1/3.6 + 1/4.0) / (1/1.9 + 1/3.6 + 1/4.0))) < 1e-6
    _bad = _S(_e2, "totals_3.5", 1.76, 100, [_L("over", "TipsportCZ", 2.75, 37), _L("under", "Bet365", 1.6154, 63)])
    _ok = _S(_e2, "totals_3.5", 1.0, 100, [_L("over", "TipsportCZ", 3.10, 33), _L("under", "Bet365", 1.53, 67)])
    assert _b365_off_market(_bad) and not _b365_off_market(_ok)
    # starý zápas: Bet365 pod 2.5 +18 % nad Pinnacle -> aj tip na pod 3.5 (bez Pinnacle 3.5) sa zastaví
    _e4 = _E(id="w", sport="soccer", league="L", home="Villarreal B", away="Torremolinos", start=datetime.now(timezone.utc))
    _e4.add_quote("totals_2.5", "over", _Q("Pinnacle (PS3838)", 1.74)); _e4.add_quote("totals_2.5", "under", _Q("Pinnacle (PS3838)", 2.18))
    _e4.add_quote("totals_2.5", "under", _Q("Bet365", 2.5)); _e4.add_quote("totals_3.5", "under", _Q("Bet365", 1.6154))
    _e4.add_quote("totals_3.5", "over", _Q("TipsportCZ", 2.75))
    assert _b365_off_market(_S(_e4, "totals_3.5", 1.76, 100, [_L("over", "TipsportCZ", 2.75, 37), _L("under", "Bet365", 1.6154, 63)]))
    from .main import _b365_at_fair
    _e6 = _E(id="t", sport="tennis", league="", home="Halys", away="Harrison", start=datetime.now(timezone.utc))
    _e6.add_quote("h2h", "home", _Q("Pinnacle (PS3838)", 2.25)); _e6.add_quote("h2h", "away", _Q("Pinnacle (PS3838)", 1.68))
    assert _b365_at_fair(_S(_e6, "h2h", 1.2, 100, [_L("home", "Bet365", 2.25, 45), _L("away", "TipsportCZ", 1.84, 55)]))
    assert not _b365_at_fair(_S(_e6, "h2h", 3.0, 100, [_L("home", "Bet365", 2.60, 40), _L("away", "TipsportCZ", 1.84, 60)]))
    _e3 = _E(id="h", sport="volleyball", league="L", home="Himeji", away="Denso", start=datetime.now(timezone.utc))
    _e3.add_quote("h2h", "home", _Q("FortunaSK", 1.45)); _e3.add_quote("h2h", "away", _Q("FortunaSK", 2.50))
    assert _b365_off_market(_S(_e3, "h2h", 2.15, 100, [_L("home", "Bet365", 1.7273, 59), _L("away", "TipsportCZ", 2.5, 41)]))
    assert not _b365_off_market(_S(_e3, "h2h", 0.5, 100, [_L("home", "Bet365", 1.62, 61), _L("away", "TipsportCZ", 2.5, 39)]))
    # párovanie 8. 11.: tenis s iným časom (Bet365 začiatok programu), iniciála W. nie je "ženy", aliasy, krajiny
    from .matcher import merge_sources as _ms, similarity as _sim
    _t0 = datetime(2026, 11, 6, 13, tzinfo=timezone.utc)
    _a = _E(id="a", sport="tennis", league="", home="Gonzalo Bueno", away="Lautaro Midon", start=_t0)
    _b = _E(id="b", sport="tennis", league="", home="Bueno Gonzalo", away="Midon Lautaro", start=_t0 + timedelta(hours=5))
    _a.add_quote("h2h", "home", _Q("Bet365", 1.5)); _b.add_quote("h2h", "away", _Q("TipsportCZ", 2.9))
    assert len(_ms([[_a], [_b]])) == 1
    assert _sim("Hsieh/Ostapenko", "S.W.Hsieh/Ostapenko") == 1.0 and _sim("Arsenal (W)", "Arsenal") == 0.0
    assert _sim("Faroe Islands", "Faerské ostrovy") == 1.0 and _sim("Montenegro", "Černá Hora") == 1.0
    assert _sim("Nottm Forest", "Nottingham") == 1.0 and _sim("Athletic Club", "Bilbao") == 1.0
    _c = _E(id="c", sport="soccer", league="", home="Arbroath", away="Ayr", start=_t0)
    _d = _E(id="d", sport="soccer", league="", home="Arbroath", away="Ayr United", start=_t0)
    _e5 = _E(id="e", sport="soccer", league="", home="Crystal Palace", away="Liverpool", start=_t0)
    _f = _E(id="f", sport="soccer", league="", home="Crystal Palace", away="Charlton Athletic", start=_t0)
    for _x in (_c, _d, _e5, _f):
        _x.add_quote("h2h", "home", _Q("X" + _x.id, 2.0))
    assert len(_ms([[_c], [_d]])) == 1 and len(_ms([[_e5], [_f]])) == 2
    # Fortuna: 1X2, dvojtip, góly X.5, hendikep (vlastná čiara tímu -> kľúč podľa domácich)
    from .providers.fortuna import Fortuna as _F
    fx = {"id": "f1", "_sport": "soccer", "_start": t, "participants": [
        {"name": "Banská Bystrica", "type": "HOME"}, {"name": "Trnava", "type": "AWAY"}]}
    mk = [{"marketTypeName": "Výsledok zápasu", "name": "Výsledok zápasu", "outcomes": [
              {"name": "1", "odds": 4.5}, {"name": "0", "odds": 3.6}, {"name": "2", "odds": 1.71}]},
          {"marketTypeName": "Počet gólov", "name": "Počet gólov 2.5", "outcomes": [
              {"name": "Menej ako 2.5", "odds": 2.12}, {"name": "Viac ako 2.5", "odds": 1.68}]},
          {"marketTypeName": "Počet gólov", "name": "Počet gólov 2", "outcomes": [
              {"name": "Viac ako 2", "odds": 1.31}, {"name": "Menej ako 2", "odds": 3.3}]},
          {"marketTypeName": "Handicap", "name": "Handicap\xa0+1.5", "outcomes": [
              {"name": "Trnava\xa0(-1.5)", "odds": 2.85}, {"name": "Banská Bystrica\xa0(+1.5)", "odds": 1.41}]}]
    fe = _F._parse(fx, mk)
    assert fe.markets["h2h"]["away"][0].price == 1.71 and "totals_2.0" not in fe.markets
    assert fe.markets["totals_2.5"]["over"][0].price == 1.68
    assert fe.markets["ah_+1.5"]["home"][0].price == 1.41 and fe.markets["ah_+1.5"]["away"][0].price == 2.85
    from .providers.bet365_pulsescore import Bet365Event
    hv = Event(id="b365:1", sport="icehockey", league="", home="Vaxjo Lakers HC", away="Frolunda HC",
               start=datetime(2026, 11, 10, 17, tzinfo=timezone.utc))
    w3 = {"name": "3-Way", "ma": [
        {"name": "", "pa": [{"NA": "Line"}, {"NA": "Money Line"}, {"NA": "Total"}]},
        {"name": "Vaxjo Lakers HC", "pa": [{"ID": "1", "decimal": "1.65"}, {"ID": "2", "decimal": "2.60"},
                                           {"ID": "3", "decimal": "2.2"}]},
        {"name": "Tie", "pa": [{"ID": "4", "decimal": "7.0"}, {"ID": "5", "decimal": "4.00"}, {"ID": "6", "decimal": "5.5"}]},
        {"name": "Frolunda HC", "pa": [{"ID": "7", "decimal": "2.85"}, {"ID": "8", "decimal": "2.15"},
                                       {"ID": "9", "decimal": "2.15"}]}]}
    dcm = {"name": "Double Chance", "ma": [{"name": "x", "pa": [
        {"ID": "a", "N2": "12", "decimal": "1.20"}, {"ID": "b", "N2": "1X", "decimal": "1.65"},
        {"ID": "c", "N2": "2X", "decimal": "1.45"}]}]}
    assert Bet365Event._parse_other(hv, {"fi": "1", "tabs": [{"mg": [w3, dcm]}], "updatedAtUTC": 0})
    assert [hv.markets["h2h_regtime"][k][0].price for k in ("home", "draw", "away")] == [2.6, 4.0, 2.15]
    assert hv.markets["dc"]["X2"][0].price == 1.45 and hv.markets["dc"]["12"][0].price == 1.2
    from .providers.bet365_pulsescore import Bet365Detail
    sv = Event(id="b365:2", sport="soccer", league="", home="Sri Lanka", away="Bhutan",
               start=datetime(2026, 11, 8, 14, tzinfo=timezone.utc))
    ahm = {"name": "Alternative Asian Handicap", "ma": [
        {"name": "Sri Lanka", "pa": [{"ID": "1", "HD": "-1.5", "decimal": "2.20"}, {"ID": "2", "HD": "-1.0,-1.5", "decimal": "1.97"},
                                      {"ID": "3", "HD": "-2.5", "decimal": "3.10"}]},
        {"name": "Bhutan", "pa": [{"ID": "4", "HD": "+1.5", "decimal": "1.65"}, {"ID": "5", "HD": "+1.0,+1.5", "decimal": "1.82"},
                                   {"ID": "6", "HD": "+3.5", "decimal": "1.30"}]}]}
    Bet365Detail._parse_markets(sv, {"fi": "2", "tabs": [{"mg": [ahm]}], "updatedAtUTC": 0})
    assert sv.markets["ah_-1.5"]["home"][0].price == 2.2 and sv.markets["ah_-1.5"]["away"][0].price == 1.65
    assert "ah_-2.5" not in sv.markets, sv.markets.keys()      # -2.5 / +3.5 nie je tá istá čiara
    # čas kurzu podľa záložky (nie najnovšej záložky celej udalosti); rovnaký trh z najčerstvejšej záložky
    sv2 = Event(id="b365:3", sport="soccer", league="", home="Sri Lanka", away="Bhutan",
                start=datetime(2026, 11, 8, 14, tzinfo=timezone.utc))
    import copy as _cp
    old_ah = _cp.deepcopy(ahm); old_ah["ma"][0]["pa"][0]["decimal"] = "2.50"
    Bet365Detail._parse_markets(sv2, {"fi": "3", "updatedAtUTC": 3_000_000, "tabs": [
        {"updatedAtUTC": 1_000_000, "mg": [old_ah]}, {"updatedAtUTC": 2_000_000, "mg": [ahm]},
        {"updatedAtUTC": 3_000_000, "mg": []}]})
    q0 = sv2.markets["ah_-1.5"]["home"][0]
    assert q0.price == 2.2 and q0.updated == 2000, (q0.price, q0.updated)
    from .providers.extension import parse_doxx
    lst = {"EventChanceTypes": [{"EventID": 9, "EventName": "Sunderland vs. Chelsea", "EventDate": "2099-11-08T15:00:00.0000000",
                                 "BetradarSportID": 1, "EventChanceTypeID": 1, "ChanceTypeName": "Výsledok",
                                 "EventChanceTypeStatus": "active", "LiveBetting": "N"}],
           "Odds": {"1_1": {"EventChanceTypeID": 1, "TipType": "1", "OddsRate": 4.1, "Status": "active"},
                    "1_X": {"EventChanceTypeID": 1, "TipType": "X", "OddsRate": 3.6, "Status": "active"},
                    "1_2": {"EventChanceTypeID": 1, "TipType": "2", "OddsRate": 1.85, "Status": "active"}}}
    det = {"Event": {"EventID": 9}, "EventChanceTypes": {
        "5": {"EventChanceTypeID": 5, "ChanceTypeID": "uf:18", "ChanceTypeName": "Počet gólov 2.5", "ParamLimit": "ako 2.5",
              "EventChanceTypeStatus": "active", "LiveBetting": "N"},
        "6": {"EventChanceTypeID": 6, "ChanceTypeID": "uf:16", "ChanceTypeName": "Handicap góly +0.5/-0.5", "ParamLimit": "0.5",
              "EventChanceTypeStatus": "active", "LiveBetting": "N"},
        "7": {"EventChanceTypeID": 7, "ChanceTypeID": "uf:16", "ChanceTypeName": "Handicap góly +1/-1", "ParamLimit": "1",
              "EventChanceTypeStatus": "active", "LiveBetting": "N"}},
           "Odds": [{"EventChanceTypeID": 5, "TipType": "1", "OddsRate": 1.83, "Status": "active"},
                    {"EventChanceTypeID": 5, "TipType": "2", "OddsRate": 2.03, "Status": "active"},
                    {"EventChanceTypeID": 6, "TipType": "1", "OddsRate": 1.85, "Status": "active"},
                    {"EventChanceTypeID": 6, "TipType": "2", "OddsRate": 1.95, "Status": "active"},
                    {"EventChanceTypeID": 7, "TipType": "1", "OddsRate": 1.45, "Status": "active"},
                    {"EventChanceTypeID": 7, "TipType": "2", "OddsRate": 2.75, "Status": "active"}]}
    dv = parse_doxx([{"url": "a", "data": lst, "ts": 1}, {"url": "b", "data": det, "ts": 2}])[0]
    assert dv.markets["h2h"]["away"][0].price == 1.85 and dv.markets["totals_2.5"]["over"][0].price == 1.83
    assert dv.markets["ah_+0.5"]["home"][0].price == 1.85 and "ah_+1" not in dv.markets and dv.markets["h2h"]["home"][0].ref == "9"
    # DOXXbet hokej: "Výsledok" = riadny čas (h2h_regtime), "Počet gólov" = riadny čas (rt_totals_)
    lsth = {"EventChanceTypes": [dict(lst["EventChanceTypes"][0], EventID=10, EventName="KooKoo vs. Eisbaren Berlin",
                                      BetradarSportID=4)],
            "Odds": {k: dict(v) for k, v in lst["Odds"].items()}}
    deth = {"Event": {"EventID": 10}, "EventChanceTypes": {"5": dict(det["EventChanceTypes"]["5"], ChanceTypeName="Počet gólov 5.5",
                                                                     ParamLimit="ako 5.5")},
            "Odds": [{"EventChanceTypeID": 5, "TipType": "1", "OddsRate": 1.9, "Status": "active"},
                     {"EventChanceTypeID": 5, "TipType": "2", "OddsRate": 1.87, "Status": "active"}]}
    dh = parse_doxx([{"url": "a", "data": lsth, "ts": 1}, {"url": "b", "data": deth, "ts": 2}])[0]
    assert dh.sport == "icehockey" and dh.markets["rt_totals_5.5"]["over"][0].price == 1.9 and "h2h_regtime" in dh.markets
    assert "totals_5.5" not in dh.markets
    from .providers.extension import tipsport_markets
    tsd = {"match": {"nameFull": "Viettel FC - Thanh Hoa", "eventTables": [
        {"name": "Výsledok zápasu", "boxes": [{"cells": [{"name": "Viettel FC", "odd": 1.93, "oppNumber": "1", "active": True},
                                                          {"name": "Remíza", "odd": 3.25, "oppNumber": "0", "active": True},
                                                          {"name": "Thanh Hoa", "odd": 3.87, "oppNumber": "2", "active": True}]},
                                              {"cells": [{"name": "Neprehra Thanh Hoa", "odd": 1.76, "oppNumber": "02", "active": True}]}]},
        {"name": "Počet gólov v zápase", "boxes": [{"cells": [{"name": "Menej ako 2.5", "odd": 1.74, "oppNumber": "1010"},
                                                               {"name": "Viac ako 2.5", "odd": 1.98, "oppNumber": "1210"}]},
                                                    {"cells": [{"name": "Menej ako 0.75 (0.5, 1.0)", "odd": 2.2}, {"name": "Viac ako 0.75 (0.5, 1.0)", "odd": 1.5}]}]},
        {"name": "Handicap v zápase", "boxes": [{"cells": [{"name": "Viettel FC -1.5", "odd": 2.9}, {"name": "Thanh Hoa +1.5", "odd": 1.38}]}]},
        {"name": "Každý tím dá v zápase", "boxes": [{"name": "1 a viac gólov", "cells": [{"name": "Áno", "odd": 1.79}, {"name": "Nie", "odd": 1.92}]}]}]}}
    th, ta, tm = tipsport_markets(tsd)
    assert (th, ta) == ("Viettel FC", "Thanh Hoa") and tm["h2h"]["home"] == 1.93 and tm["dc"]["X2"] == 1.76
    assert tm["totals_2.5"] == {"under": 1.74, "over": 1.98} and tm["ah_-1.5"] == {"home": 2.9, "away": 1.38}
    assert tm["btts"] == {"yes": 1.79, "no": 1.92} and len([k for k in tm if k.startswith("totals")]) == 1
    from .providers.fortuna import Fortuna as _F
    _fx = {"id": "f1", "participants": [{"type": "HOME", "name": "A"}, {"type": "AWAY", "name": "B"}], "_sport": "soccer",
           "_start": datetime(2099, 1, 1, tzinfo=timezone.utc)}
    _fe = _F._parse(_fx, [{"marketTypeName": "Každý z tímov dá gól", "name": "Každý z tímov dá gól",
                           "outcomes": [{"name": "Áno", "odds": 1.59}, {"name": "Nie", "odds": 2.26}]}])
    assert _fe.markets["btts"]["yes"][0].price == 1.59 and _fe.markets["btts"]["no"][0].price == 2.26
    # Fortuna: detail zápasu z adresy so zakódovaným ID ("ufo%3Amtch%3A1") + prehľad (novší) sa spoja
    from .providers.extension import parse_fortuna as _pf
    _fxl = {"fixtures": [{"id": "ufo:mtch:1", "kind": "PREMATCH", "sportId": "ufo:sprt:00", "startDatetime": 4102444800000,
                          "participants": [{"type": "HOME", "name": "A"}, {"type": "AWAY", "name": "B"}]}]}
    _det = [{"marketTypeName": "Počet gólov", "name": "Počet gólov 2.5",
             "outcomes": [{"name": "Viac ako 2.5", "odds": 1.9}, {"name": "Menej ako 2.5", "odds": 1.9}]},
            {"marketTypeName": "Výsledok zápasu", "name": "Výsledok zápasu",
             "outcomes": [{"name": "1", "odds": 2.0}, {"name": "0", "odds": 3.0}, {"name": "2", "odds": 4.0}]}]
    _ov = {"ufo:mtch:1": [{"marketTypeName": "Výsledok zápasu", "name": "Výsledok zápasu",
                           "outcomes": [{"name": "1", "odds": 2.1}, {"name": "0", "odds": 3.0}, {"name": "2", "odds": 3.8}]}]}
    _fe2 = _pf([{"url": "x/structure/api/v1_0/sport/ufo:sprt:00/matches", "data": _fxl, "ts": 1},
                {"url": "https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/ufo%3Amtch%3A1/markets", "data": _det, "ts": 5},
                {"url": "x/markets/api/v1_0/fixtures/markets/overview?fixtureIds=ufo:mtch:1", "data": _ov, "ts": 9}])[0]
    assert _fe2.markets["totals_2.5"]["over"][0].price == 1.9 and _fe2.markets["totals_2.5"]["over"][0].updated == 5
    assert _fe2.markets["h2h"]["home"][0].price == 2.1 and _fe2.markets["h2h"]["home"][0].updated == 9
    from .providers.extension import parse_nike
    _nk = parse_nike([{"ts": 1, "url": "x", "data": {"sportEvents": [{"sportEventId": 5, "sportId": "7", "isLive": False,
        "participants": ["Fils A.", "Shelton B."], "expiration": "2099-11-08T12:00:00+01:00"}],
        "markets": [{"marketId": 9, "name": "Víťaz zápasu"}],
        "bets": [{"betId": 1, "marketId": 9, "sportEventId": 5, "selectionGrid": [[{"type": "selection", "name": "Fils A.", "odds": 1.8},
                                                                                  {"type": "selection", "name": "Shelton B.", "odds": 2.0}]]}]}}])
    assert _nk[0].sport == "tennis" and _nk[0].markets["h2h"]["away"][0].price == 2.0
    _nv = parse_nike([{"ts": 1, "url": "x", "data": {"sportEvents": [{"sportEventId": 6, "sportId": "13", "isLive": False,
        "participants": ["PAOK", "AO Kalamata 80"], "expiration": "2099-11-08T18:00:00+01:00"}],
        "markets": [{"marketId": 9, "name": "Víťaz zápasu"}],
        "bets": [{"betId": 1, "marketId": 9, "sportEventId": 6, "selectionGrid": [[{"type": "selection", "name": "PAOK", "odds": 1.3},
                                                                                  {"type": "selection", "name": "AO Kalamata 80", "odds": 3.2}]]}]}}])
    assert _nv[0].sport == "volleyball" and _nv[0].markets["h2h"]["home"][0].price == 1.3
    # 10. 11.: tipsport.sk hokej – „Výsledok zápasu“ (1/X/2) je riadny čas, h2h len „do rozhodnutia“ (Utah 2.69 vs. 2.03)
    from .providers.extension import tipsport_markets as _tmk
    def _c(n, odd): return {"oppNumber": n, "odd": odd, "active": True, "name": ""}
    _hk = {"match": {"nameFull": "Vegas - Utah", "eventTables": [
        {"name": "Výsledok zápasu", "boxes": [{"cells": [_c("1", 2.2), _c("0", 4.0), _c("2", 2.69), _c("10", 1.41), _c("02", 1.59)]}]},
        {"name": "Víťaz zápasu do rozhodnutia", "boxes": [{"cells": [_c("1", 1.7), _c("2", 2.03)]}]},
        {"name": "Počet gólov v zápase", "boxes": [{"cells": [dict(_c("", 1.9), name="Viac ako 5.5"), dict(_c("", 1.9), name="Menej ako 5.5")]}]}]}}
    _hm = _tmk(_hk, "icehockey")[2]
    assert _hm["h2h"] == {"home": 1.7, "away": 2.03} and _hm["h2h_regtime"]["away"] == 2.69, _hm
    assert "rt_totals_5.5" in _hm and "totals_5.5" not in _hm and _hm["dc"]["X2"] == 1.59, _hm
    _hk["match"]["eventTables"].pop(1)                       # bez trhu do rozhodnutia: žiadne h2h (nie riadny čas!)
    assert "h2h" not in _tmk(_hk, "icehockey")[2]
    assert _tmk(_hk)[2]["h2h"]["away"] == 2.69               # futbal po starom
    # 10. 11.: Tipsport hokej 2-cestný trh bez "do rozhodnutí" (riadny čas/bez remízy) NESMIE byť h2h s predĺžením
    _tr = {"eventId": 1, "home": "Toronto", "away": "Colorado", "startTime": "2026-11-11T00:07:00Z", "slug": "/x",
           "markets": [{"canonicalMarket": "MATCH_WINNER", "period": "FULL_TIME", "rawName": "Zápas bez remízy",
                        "selections": [{"canonicalOutcome": "HOME", "odds": 3.29}, {"canonicalOutcome": "AWAY", "odds": 1.3}]}]}
    _te = PT._parse(_tr, "icehockey")
    assert _te is None or "h2h" not in _te.markets
    assert "h2h" in PT._parse(_tr, "icehockey", "Pinnacle", "ps-ps3838").markets
    # hokej: riadny čas (rt_) oddelene od "do rozhodnutia"; volejbal: sety (sets_)
    _hx = dict(_fx, _sport="icehockey", participants=[{"type": "HOME", "name": "Banská Bystrica"},
                                                     {"type": "AWAY", "name": "Košice"}])
    _he = _F._parse(_hx, [
        {"marketTypeName": "Počet gólov v zápase", "name": "Počet gólov v zápase 4.5",
         "outcomes": [{"name": "Viac ako 4.5", "odds": 1.59}, {"name": "Menej ako 4.5", "odds": 2.22}]},
        {"marketTypeName": "Počet gólov do rozhodnutia", "name": "Počet gólov do rozhodnutia 4.5",
         "outcomes": [{"name": "Menej ako 4.5", "odds": 2.7}, {"name": "Viac ako 4.5", "odds": 1.41}]},
        {"marketTypeName": "Handicap v zápase", "name": "Handicap v zápase -0.5",
         "outcomes": [{"name": "2 (+0.5)", "odds": 1.53}, {"name": "1 (-0.5)", "odds": 2.34}]},
        {"marketTypeName": "Handicap do rozhodnutia", "name": "Handicap do rozhodnutia -2.5",
         "outcomes": [{"name": "1 (-2.5)", "odds": 5.4}, {"name": "2 (+2.5)", "odds": 1.13}]},
        {"marketTypeName": "Víťaz zápasu do rozhodnutia", "name": "Víťaz zápasu do rozhodnutia",
         "outcomes": [{"name": "1", "odds": 1.87}, {"name": "2", "odds": 1.86}]}])
    assert _he.markets["rt_totals_4.5"]["over"][0].price == 1.59 and _he.markets["totals_4.5"]["over"][0].price == 1.41
    assert _he.markets["rt_ah_-0.5"]["home"][0].price == 2.34 and _he.markets["ah_-2.5"]["away"][0].price == 1.13
    assert _he.markets["h2h"]["home"][0].price == 1.87
    _vx = dict(_fx, _sport="volleyball", participants=[{"type": "HOME", "name": "Volei Renata"},
                                                      {"type": "AWAY", "name": "Sesi Bauru"}])
    _ve = _F._parse(_vx, [
        {"marketTypeName": "Handicap setov v zápase -1.5", "name": "Handicap setov v zápase -1.5",
         "outcomes": [{"name": "Sesi Bauru +1.5", "odds": 2.55}, {"name": "Volei Renata -1.5", "odds": 1.43}]},
        {"marketTypeName": "Počet setov v zápase 3.5 ", "name": "Počet setov v zápase 3.5 ",
         "outcomes": [{"name": "Viac ako 3.5", "odds": 1.64}, {"name": "Menej ako 3.5", "odds": 2.08}]}])
    assert _ve.markets["sets_ah_-1.5"]["home"][0].price == 1.43 and _ve.markets["sets_totals_3.5"]["under"][0].price == 2.08
    _nh = parse_nike([{"ts": 1, "url": "x", "data": {"sportEvents": [{"sportEventId": 7, "sportId": "3", "isLive": False,
        "participants": ["Sputnik", "Medvede"], "expiration": "2099-11-08T18:00:00+01:00"}],
        "markets": [{"marketId": 1, "name": "Počet gólov v zápase"}, {"marketId": 2, "name": "Počet gólov do rozhodnutia"},
                    {"marketId": 3, "name": "Handicap"}, {"marketId": 4, "name": "Víťaz zápasu do rozhodnutia"}],
        "bets": [{"betId": i, "marketId": i, "sportEventId": 7, "selectionGrid": [[{"type": "selection", "name": a, "odds": x},
                                                                                {"type": "selection", "name": b, "odds": y}]]}
                 for i, a, x, b, y in ((1, "menej ako 5.5", 2.0, "viac ako 5.5", 1.8), (2, "menej ako 5.5", 2.3, "viac ako 5.5", 1.6),
                                       (3, "Sputnik -1.5", 3.9, "Medvede +1.5", 1.21), (4, "Sputnik", 2.11, "Medvede", 1.65))]}}])
    _m = _nh[0].markets
    assert _nh[0].sport == "icehockey" and _m["rt_totals_5.5"]["under"][0].price == 2.0
    assert _m["totals_5.5"]["over"][0].price == 1.6 and _m["rt_ah_-1.5"]["away"][0].price == 1.21 and _m["h2h"]["home"][0].price == 2.11
    from .arbitrage import required_outcomes as _ro
    from .markets import swapped_key as _sw
    assert _ro("sets_ah_-1.5", {}) == ("home", "away") and _ro("rt_totals_5.5", {}) == ("over", "under")
    assert _sw("rt_ah_-1.5") == "rt_ah_+1.5" and _sw("sets_ah_+1.5") == "sets_ah_-1.5"
    # 9. 11.: čerstvý detail Bet365 z pamäte sa použije pri hľadaní (len trhy, ktoré má; len keď je novší)
    import time as _t
    from . import main as _mn
    from .models import Event as _Ev, Quote as _Q
    from datetime import datetime as _dt, timezone as _tz
    _now = _t.time()
    _me = _Ev(id="m", sport="icehockey", league="", home="Sparta", away="Kometa", start=_dt.now(_tz.utc))
    _me.add_quote("h2h", "home", _Q("Bet365", 1.80, updated=_now - 900, ref="77"))
    _me.add_quote("h2h_regtime", "home", _Q("Bet365", 2.40, updated=_now - 900, ref="77"))
    _me.add_quote("h2h", "home", _Q("TipsportCZ", 1.75, updated=_now))
    _fe = _Ev(id="b365:77", sport="icehockey", league="", home="Sparta", away="Kometa", start=_me.start)
    _fe.add_quote("h2h", "home", _Q("Bet365", 1.95, updated=_now - 20, ref="77"))

    class _V:
        def cached(self, fi, sport):
            return (_now - 5, _fe) if fi == "77" else None
    _old, _mn._b365_verifier = _mn._b365_verifier, _V()
    _oo, _mn.config.BET365_OVERLAY = _mn.config.BET365_OVERLAY, 1
    try:
        _mn._b365_overlay([_me])
    finally:
        _mn._b365_verifier = _old
        _mn.config.BET365_OVERLAY = _oo
    _b = {q.bookmaker: q.price for q in _me.markets["h2h"]["home"]}
    assert _b == {"Bet365": 1.95, "TipsportCZ": 1.75}, _b
    assert _me.markets["h2h_regtime"]["home"][0].price == 2.40          # trh, ktorý detail nemá, ostal
    from .providers import RateLimiter as _RL
    _RL.wait("test-used", 0)
    assert _RL.used("test-used") == 1
    # 9. 11.: bez overovania Bet365 sa "takmer surebety" (záporný zisk) nesmú dostať ďalej
    class _SB:
        def __init__(self, p):
            self.profit_pct = p
    _of = _mn.config.BET365_VERIFY_FETCH
    _mn.config.BET365_VERIFY_FETCH = 0
    try:
        _r = _mn._verify_bet365([], [_SB(1.2), _SB(-1.33)], lambda: [])
    finally:
        _mn.config.BET365_VERIFY_FETCH = _of
    assert [x.profit_pct for x in _r] == [1.2], _r
    # Tipsport .cz (PulseScore) a .sk (priamo z receivera) sú tá istá stávkovka – nie surebet medzi sebou
    tp = Event("tp", "tennis", "L", "A", "B", t, live=True)
    tp.add_quote("h2h", "home", Quote("TipsportCZ", 2.3))
    tp.add_quote("h2h", "away", Quote("TipsportSK", 2.3))
    assert find_surebets([tp], 100, 1, 30) == []
    # LIVE: kde je potvrdený kurz Tipsport SK, oneskorený Tipsport CZ z PulseScore sa zahodí
    import time as _tl
    from .main import _live_filter
    lv = Event("lv", "tennis", "L", "A", "B", t, live=True)
    lv.add_quote("h2h", "home", Quote("TipsportCZ", 2.5, updated=_tl.time()))
    lv.add_quote("h2h", "home", Quote("TipsportSK", 2.2, updated=_tl.time()))
    lv.add_quote("h2h", "away", Quote("TipsportCZ", 1.7, updated=_tl.time()))
    out = _live_filter([lv])
    assert [q.bookmaker for q in out[0].markets["h2h"]["home"]] == ["TipsportSK"], out[0].markets
    assert [q.bookmaker for q in out[0].markets["h2h"]["away"]] == ["TipsportCZ"], out[0].markets


def _scanner():
    import time as _tl
    from datetime import datetime, timedelta, timezone
    from pathlib import Path as _P
    from .arbitrage import find_surebets
    from .models import Event, Quote

    t = datetime(2030, 1, 1, tzinfo=timezone.utc)
    # Do Telegramu len od SEND_MIN_PROFIT (3 %): 2 % surebet nejde, 4 % ide
    import tempfile as _tf4
    from . import main as _m4, config as _c4
    from .scanner_test_support import scan_native
    class _S:
        def __init__(self): self.msgs = []
        def send(self, text): self.msgs.append(text); return 1
    _t4 = datetime.now(timezone.utc) + timedelta(hours=5)
    # futbal sa od 10. 11. počíta len ako 1 / X / 2 (trojcestný výsledok)
    lo = Event("lo", "soccer", "L", "Low FC", "Two Pct", _t4)       # 3 × 1/3.05 -> +1,7 %
    for _o, _b in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
        lo.add_quote("h2h", _o, Quote(_b, 3.05))
    hi = Event("hi", "soccer", "L", "High FC", "Four Pct", _t4)      # 3 × 1/3.2 -> +6,7 %
    for _o, _b in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
        hi.add_quote("h2h", _o, Quote(_b, 3.2))
    _o4 = (_m4.HISTORY_FILE, _m4.SENT_FILE, _m4.STATE_FILE, _c4.SEND_MIN_PROFIT, _c4.MIN_PROFIT)
    _d4 = _P(_tf4.mkdtemp())
    _m4.HISTORY_FILE, _m4.SENT_FILE, _m4.STATE_FILE = _d4 / "h.jsonl", _d4 / "s.json", _d4 / "st.json"
    _c4.SEND_MIN_PROFIT, _c4.MIN_PROFIT = 3.0, 1.0
    s4 = _S()
    try:
        scan_native(_d4, [lo, hi], s4, {})
    finally:
        _m4.HISTORY_FILE, _m4.SENT_FILE, _m4.STATE_FILE, _c4.SEND_MIN_PROFIT, _c4.MIN_PROFIT = _o4
    assert len(s4.msgs) == 1 and "High FC" in s4.msgs[0], s4.msgs
    # Tiché tipy bez ID Bet365/Tipsportu majú každý vlastný kľúč (nie spoločné "silent|")
    import tempfile as _tf2
    from . import main as _m2
    class _Q:
        def __init__(self): self.n = 0
        def send(self, text): self.n += 1; return 1
    _t2 = datetime.now(timezone.utc) + timedelta(hours=3)
    evs = []
    for i in range(2):
        q = Event(f"q{i}", "soccer", "L", f"Tim{i}", f"Hostia{i}", _t2)
        for _o, _b in (("home", "Pinnacle (PS3838)"), ("draw", "FortunaSK"), ("away", "Pinnacle (PS3838)")):
            q.add_quote("h2h", _o, Quote(_b, 3.3))      # futbal len ako 1 / X / 2
        evs.append(q)
    _o2 = (_m2.HISTORY_FILE, _m2.SENT_FILE, _m2.STATE_FILE)
    _d2 = _P(_tf2.mkdtemp())
    _m2.HISTORY_FILE, _m2.SENT_FILE, _m2.STATE_FILE = _d2 / "h.jsonl", _d2 / "s.json", _d2 / "st.json"
    from . import config as _c2
    _sb_old = _c2.SILENT_BOOKS
    _c2.SILENT_BOOKS = ["pinnacle"]
    sent2 = {}
    scan_native(_d2, evs, _Q(), sent2)
    _c2.SILENT_BOOKS = _sb_old
    _m2.HISTORY_FILE, _m2.SENT_FILE, _m2.STATE_FILE = _o2
    assert len([k for k in sent2 if k.startswith("silent|")]) == 2 and "silent|" not in sent2, sent2
    # Najlepšie kurzy oboch strán u Tipsportu (CZ + SK = jedna stávkovka) -> nezahodiť trh, vziať najlepšiu
    # kombináciu s inou stávkovkou (Bet365 2.15 + Tipsport 2.05 = +4,9 %)
    mx = Event("mx", "soccer", "L", "A", "B", t)
    mx.add_quote("totals_2.5", "over", Quote("TipsportCZ", 2.25))
    mx.add_quote("totals_2.5", "over", Quote("Bet365", 2.15))
    mx.add_quote("totals_2.5", "under", Quote("TipsportSK", 2.05))
    mx.add_quote("totals_2.5", "under", Quote("Pinnacle (PS3838)", 1.95))
    got = find_surebets([mx], 100, 0, 30)
    assert len(got) == 1 and {l.bookmaker for l in got[0].legs} == {"Bet365", "TipsportSK"}, got
    assert abs(got[0].profit_pct - 4.94) < 0.05, got[0].profit_pct
    one = Event("one", "soccer", "L", "A", "B", t)          # len jedna stávkovka -> nič
    one.add_quote("totals_2.5", "over", Quote("TipsportCZ", 2.25))
    one.add_quote("totals_2.5", "under", Quote("TipsportSK", 2.05))
    assert find_surebets([one], 100, 0, 30) == []
    # Dlhá správa sa skráti po celých blokoch pod limit Telegramu
    from .notifier import fit_telegram
    long = "<b>tip</b>\n\n" + "\n\n".join("<i>" + "x" * 500 + "</i>" for _ in range(12))
    short = fit_telegram(long)
    assert len(short) <= 4096 and short.startswith("<b>tip</b>") and short.endswith("…"), len(short)
    assert short.count("<i>") == short.count("</i>")
    assert fit_telegram("ok") == "ok"
    # Zlyhaná úprava správy -> nová správa (nie žiadna)
    import tempfile as _tf
    from . import main as _mm
    class _N:
        def __init__(self): self.sent = []
        def edit(self, mid, text): return False
        def send(self, text): self.sent.append(text); return 99
    _te = datetime.now(timezone.utc) + timedelta(hours=2)
    eu = Event("eu", "soccer", "L", "Edit", "Fail", _te)
    for _o, _b in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
        eu.add_quote("h2h", _o, Quote(_b, 3.15))         # futbal len ako 1 / X / 2, zisk ~5 % (pod WARN_ABOVE)
    _old = (_mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE, _mm.TRACKER.path if hasattr(_mm.TRACKER, "path") else None)
    _d = _P(_tf.mkdtemp())
    _mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE = _d / "h.jsonl", _d / "s.json", _d / "st.json"
    if hasattr(_mm.TRACKER, "path"):
        _mm.TRACKER.path = _d / "t.jsonl"
    import time as _tt
    from . import config as _cfg
    sent = {}
    assert scan_native(_d, [eu], _N(), sent) == 1
    k, rec = next(iter(sent.items()))
    profit = rec["profit"]
    rec.update(profit=profit - (_cfg.RESEND_DELTA + _cfg.RESEND_BIG) / 2, mid=5)
    n = _N()
    scan_native(_d, [eu], n, sent)
    assert n.sent and sent[k]["mid"] == 99, (n.sent, sent)
    # 10. 11.: tip stále platí, ale zisk klesol (kurz sa pohol) -> prepíše sa pôvodná správa, nová sa neposiela
    class _ND:
        def __init__(self): self.sent, self.edits = [], []
        def edit(self, mid, text): self.edits.append((mid, text)); return True
        def send(self, text): self.sent.append(text); return 77
    nd = _ND()
    sent[k].update(profit=profit + 2.0, at=_tt.time() - 60, first_at=_tt.time() - 60, mid=5)
    scan_native(_d, [eu], nd, sent)
    assert not nd.sent and len(nd.edits) == 1 and nd.edits[0][0] == 5 and "zisk klesol" in nd.edits[0][1], (nd.sent, nd.edits)
    assert abs(sent[k]["profit"] - profit) < 1e-9 and sent[k]["mid"] == 5, sent[k]
    scan_native(_d, [eu], nd, sent)                       # rovnaký zisk -> už nič
    assert len(nd.edits) == 1 and not nd.sent
    sent[k].update(profit=profit + 0.2, at=_tt.time() - 60, first_at=_tt.time() - 60, mid=5)
    scan_native(_d, [eu], nd, sent)                       # pokles pod 0,5 p. b. sa neprepisuje
    assert len(nd.edits) == 1 and not nd.sent
    _mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE = _old[:3]
    if _old[3] is not None:
        _mm.TRACKER.path = _old[3]
    # Upratovanie pomocných máp: staré záznamy preč, čerstvé ostanú
    from . import main as _m
    _now = 1_000_000.0
    _m._HIGH_SKIP.update({"old": _now - 2000, "new": _now - 10})
    _m._TS_PEND.update({"old": _now - 4000, "new": _now - 10})
    _m._TS_MARKETS.update({"old": (_now - 700, ()), "new": (_now - 10, ())})
    _m._prune_caches(_now)
    assert "old" not in _m._HIGH_SKIP and "new" in _m._HIGH_SKIP
    assert "old" not in _m._TS_PEND and "new" in _m._TS_PEND
    assert "old" not in _m._TS_MARKETS and "new" in _m._TS_MARKETS
    for d in (_m._HIGH_SKIP, _m._TS_PEND, _m._TS_MARKETS):
        d.pop("new", None)
    # 🪙 KRYPTO: surebet Stake vs Melbet ide do krypto kanála (s 🪙), Bet365 vs Tipsport hlavným kanálom,
    # krypto surebet sa NEpošle hlavným kanálom a krypto kurz nezakryje tip Bet365/Tipsport
    import tempfile as _tf3
    from . import main as _m3, config as _c3
    class _K:
        def __init__(self): self.msgs = []
        def send(self, text): self.msgs.append(text); return 1
    _t3 = datetime.now(timezone.utc) + timedelta(hours=4)
    ce = Event("ce", "tennis", "L", "Krypto FC", "Coin United", _t3)
    ce.add_quote("totals_2.5", "over", Quote("Stake", 2.15, updated=_tl.time()))
    ce.add_quote("totals_2.5", "under", Quote("Melbet", 2.05, updated=_tl.time()))
    ce.add_quote("totals_2.5", "under", Quote("Bet365", 1.80, updated=_tl.time()))
    me = Event("me", "soccer", "L", "Main FC", "Classic United", _t3)
    # futbal len ako 1 / X / 2 (dvojcestný h2h už nie je surebet), zisk ~5 %
    me.add_quote("h2h", "home", Quote("Bet365", 3.15, updated=_tl.time()))
    me.add_quote("h2h", "draw", Quote("Bet365", 3.15, updated=_tl.time()))
    me.add_quote("h2h", "away", Quote("TipsportCZ", 3.15))
    me.add_quote("h2h", "away", Quote("Thunderpick", 3.40, updated=_tl.time()))   # krypto nesmie zakryť Tipsport
    _o3 = (_m3.HISTORY_FILE, _m3.SENT_FILE, _m3.STATE_FILE, _c3.CRYPTO_BOOKS, _c3.CRYPTO_NAMES, _c3.SILENT_BOOKS)
    _d3 = _P(_tf3.mkdtemp())
    _m3.HISTORY_FILE, _m3.SENT_FILE, _m3.STATE_FILE = _d3 / "h.jsonl", _d3 / "s.json", _d3 / "st.json"
    _c3.CRYPTO_BOOKS, _c3.CRYPTO_NAMES = ["stake", "melbet", "thunderpick"], ["stake", "melbet", "thunderpick"]
    _c3.SILENT_BOOKS = ["pinnacle", "stake", "melbet", "thunderpick"]
    _m3._CRYPTO_NOTIFIER.clear()
    _c3.CRYPTO_SEND, _send3 = True, _c3.CRYPTO_SEND
    _m3._CRYPTO_OBS[:] = [__import__("surebet.crypto_backtest", fromlist=["Observer"]).Observer(_d3 / "cb.jsonl")]
    k3 = _K()
    try:
        scan_native(_d3, [ce, me], k3, {})
    finally:
        _c3.CRYPTO_SEND = _send3
        _m3._CRYPTO_OBS.clear()
        _m3.HISTORY_FILE, _m3.SENT_FILE, _m3.STATE_FILE, _c3.CRYPTO_BOOKS, _c3.CRYPTO_NAMES, _c3.SILENT_BOOKS = _o3
        _m3._CRYPTO_NOTIFIER.clear()
    crypto_msgs = [m for m in k3.msgs if m.startswith("🪙")]
    main_msgs = [m for m in k3.msgs if not m.startswith("🪙")]
    assert len(crypto_msgs) == 1 and "Krypto FC" in crypto_msgs[0] and "Bet365" not in crypto_msgs[0], k3.msgs
    assert len(main_msgs) == 1 and "Main FC" in main_msgs[0] and "Tipsport" in main_msgs[0], k3.msgs
    hist = [json.loads(x) for x in (_d3 / "h.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(1 for r in hist if r.get("crypto")) == 1 and not any(
        r.get("silent") and r["home"] == "Krypto FC" for r in hist), hist
    # Spoločná hranica 3 %: krypto s CRYPTO_MIN_PROFIT=1 aj tak nepošle 2 % surebet
    from . import main as _m5, config as _c5
    class _S5:
        def __init__(self): self.msgs = []
        def send(self, text): self.msgs.append(text); return 1
    c2 = Event("c2", "tennis", "L", "Two FC", "Pct Coin", datetime.now(timezone.utc) + timedelta(hours=6))
    c2.add_quote("h2h", "home", Quote("Stake", 2.04)); c2.add_quote("h2h", "away", Quote("Melbet", 2.04))
    _o5 = (_c5.CRYPTO_BOOKS, _c5.CRYPTO_NAMES, _c5.CRYPTO_MIN_PROFIT, _c5.SEND_MIN_PROFIT, _m5.HISTORY_FILE)
    _c5.CRYPTO_BOOKS, _c5.CRYPTO_NAMES, _c5.CRYPTO_MIN_PROFIT, _c5.SEND_MIN_PROFIT = ["stake", "melbet"], ["stake", "melbet"], 1.0, 3.0
    _m5._CRYPTO_NOTIFIER.clear(); s5 = _S5()
    _send5 = _c5.CRYPTO_SEND; _c5.CRYPTO_SEND = True
    _m5._CRYPTO_OBS[:] = [__import__("surebet.crypto_backtest", fromlist=["Observer"]).Observer(_P(_tf4.mkdtemp()) / "c5.jsonl")]
    try:
        assert _m5._crypto_scan([c2], s5, {}, {}, 50) == 0 and not s5.msgs, s5.msgs
    finally:
        _c5.CRYPTO_SEND = _send5
        _m5._CRYPTO_OBS.clear()
        _c5.CRYPTO_BOOKS, _c5.CRYPTO_NAMES, _c5.CRYPTO_MIN_PROFIT, _c5.SEND_MIN_PROFIT, _m5.HISTORY_FILE = _o5
        _m5._CRYPTO_NOTIFIER.clear()
    # 🪙 KRYPTO backtest: všetky kombinácie (nie len najlepšia), sledovanie trvania a report podľa kombinácií
    import tempfile as _tf6
    from .crypto_backtest import Observer, find_all, load as _cl, summary as _cs, report as _cr
    _t6 = datetime.now(timezone.utc) + timedelta(hours=3)
    k6 = Event("k6", "tennis", "L", "Coin A", "Coin B", _t6)
    k6.add_quote("totals_2.5", "over", Quote("Stake", 2.20)); k6.add_quote("totals_2.5", "over", Quote("Melbet", 2.15))
    k6.add_quote("totals_2.5", "under", Quote("BC.Game", 2.05)); k6.add_quote("totals_2.5", "under", Quote("Thunderpick", 1.80))
    k6.add_quote("totals_2.5", "under", Quote("Bet365", 2.60))             # nie krypto – ignorovať
    names = ["stake", "melbet", "bc.game", "thunderpick"]
    obs = find_all([k6], names, 3.0)
    combos6 = sorted(" + ".join(o["books"]) for o in obs)
    # Stake 2.20 + BC.Game 2.05 = +6,1 %; Melbet 2.15 + BC.Game 2.05 = +4,9 %; s Thunderpick 1.80 < 3 %
    assert combos6 == ["BC.Game + Melbet", "BC.Game + Stake"], combos6
    d6 = _P(_tf6.mkdtemp()) / "c.jsonl"
    ob = Observer(d6)
    ob.update(obs, now=1000); ob.update(obs, now=1030); ob.update(obs[:1], now=1060)   # jeden zmizol po 30 s
    ob.update([], now=1100)                                                               # druhý po 60 s
    rows6 = _cl(d6)
    assert sorted(r["duration"] for r in rows6) == [30.0, 60.0] and all(r["scans"] >= 2 for r in rows6), rows6
    sm = _cs(rows6)
    assert sm["surebetov"] == 2 and {k for k, _ in sm["kombinacie"]} == {"BC.Game + Melbet", "BC.Game + Stake"}, sm
    assert dict(sm["stavkovky"])["BC.Game"]["n"] == 2 and _cs(rows6, 45)["surebetov"] == 1
    assert "BC.Game + Stake" in _cr(rows6)
    # PulseScore: neznáma stávkovka (404) sa na hodinu vynechá, nespamuje každé 2 s
    from .providers.pulsescore import PulseScoreBook as _PSB
    pb6 = _PSB("k", "neexistuje", ["soccer"])
    calls6 = []
    def _g404(path, **kw):
        calls6.append(path); pb6._last_status = 404; return None
    pb6._get = _g404
    pb6.fetch(); pb6.fetch()
    assert len(calls6) == 1, calls6
    # 🪙 Lokálny zber: jeden cyklus s falošným PulseScore -> surebet v jsonl, snímka, report pri Ctrl+C
    import os as _os7, tempfile as _tf7
    from . import crypto_collect as _cc, crypto_backtest as _cb, config as _c7
    from .providers import pulsescore as _ps7
    _t7 = datetime.now(timezone.utc) + timedelta(hours=2)
    def _fake(book):
        e = Event(f"{book}1", "soccer", "L", "Satoshi FC", "Block United", _t7)
        if book == "bcgame":
            e.add_quote("totals_2.5", "over", Quote("BC.Game", 2.25, updated=_tl.time()))
        else:
            e.add_quote("totals_2.5", "under", Quote(_ps7.BOOK_NAMES[book], 2.0, updated=_tl.time()))
        return [e]
    class _FakePS:
        def __init__(self, key, book, *a, **k): self.book = book
        def fetch(self): return _fake(self.book)
    _cwd7, _d7 = _os7.getcwd(), _tf7.mkdtemp()
    _saved7 = (_ps7.PulseScoreBook, _cb.FILE, _cc.FILE, _cc.SNAP_DIR, _c7.PULSESCORE_KEY, _cc.time.sleep)
    _os7.environ["CRYPTO_COLLECT_BOOKS"] = "bcgame,melbet"
    _ps7.PulseScoreBook = _FakePS
    _cc.FILE = _cb.FILE = _P(_d7) / "cb.jsonl"; _cc.SNAP_DIR = _P(_d7) / "snaps"; _c7.PULSESCORE_KEY = "x"
    _n7 = {"i": 0}
    def _sleep7(sec):
        _n7["i"] += 1
        if _n7["i"] > 3:
            raise KeyboardInterrupt
        _saved7[5](0.3)
    _cc.time.sleep = _sleep7
    try:
        _cc.run(scan_every=0.3, snap_every=0)
    finally:
        _ps7.PulseScoreBook, _cb.FILE, _cc.FILE, _cc.SNAP_DIR, _c7.PULSESCORE_KEY, _cc.time.sleep = _saved7
        _os7.environ.pop("CRYPTO_COLLECT_BOOKS", None)
    _rows7 = _cb.load(_P(_d7) / "cb.jsonl")
    assert len(_rows7) == 1 and _rows7[0]["books"] == ["BC.Game", "Melbet"] and _rows7[0]["max_profit"] > 5, _rows7
    assert list((_P(_d7) / "snaps").glob("*.json.gz")), "chýba snímka"
    # Cloudbet (PulseScore): rebrík ázijských čiar z pohľadu DOMÁCICH pre oba výbery -> hostia NEotáčať
    from .providers.pulsescore import PulseScoreTipsport as _PT8
    raw8 = {"eventId": "c8", "home": "H", "away": "A", "live": False,
            "startTime": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            "markets": [{"canonicalMarket": "ASIAN_HANDICAP", "period": "FULL_TIME", "selections": [
                {"canonicalOutcome": "HOME", "line": -0.5, "odds": 1.9}, {"canonicalOutcome": "AWAY", "line": -0.5, "odds": 1.95},
                {"canonicalOutcome": "HOME", "line": -1.5, "odds": 3.0}, {"canonicalOutcome": "AWAY", "line": -1.5, "odds": 1.38}]}]}
    e8 = _PT8._parse(raw8, "soccer", "Cloudbet", "ps-cloudbet")
    assert e8.markets["ah_-0.5"]["away"][0].price == 1.95 and e8.markets["ah_-1.5"]["away"][0].price == 1.38, e8.markets
    assert "ah_+0.5" not in e8.markets and "ah_+1.5" not in e8.markets, e8.markets
    e8b = _PT8._parse(raw8, "soccer", "Orbit (Betfair)", "ps-orbitxch")      # burza: vlastná čiara (bez zmeny)
    assert "ah_+0.5" in e8b.markets, e8b.markets
    # Záznam dát + prehratie: PulseScore kolo sa uloží do tap/, replay z neho nájde rovnaký krypto surebet
    import os as _os9, tempfile as _tf9
    from . import tap as _tap9, config as _c9, replay as _rp9
    from .providers.pulsescore import PulseScoreBook as _PSB9
    _d9 = _P(_tf9.mkdtemp()); _cwd9 = _os9.getcwd(); _os9.chdir(_d9)
    _st9 = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    def _rawp(book, side, odds):
        return {"events": [{"eventId": f"{book}-1", "home": "Tap FC", "away": "Replay United", "live": False,
                            "startTime": _st9, "updatedAt": datetime.now(timezone.utc).isoformat(),
                            "markets": [{"canonicalMarket": "OVER_UNDER", "period": "FULL_TIME", "selections": [
                                {"canonicalOutcome": side, "line": 2.5, "odds": odds}]}]}], "hasNextPage": False}
    _o9 = (_c9.TAP_BOOKS, _c9.TAP_EVERY_SEC)
    _c9.TAP_BOOKS, _c9.TAP_EVERY_SEC = ["melbet", "thunderpick"], 0
    try:
        for bk, side, odds in (("melbet", "OVER", 2.2), ("thunderpick", "UNDER", 2.05)):
            pb9 = _PSB9("k", bk, ["soccer"])
            pb9._get = lambda path, page, limit, bk=bk, side=side, odds=odds: _rawp(bk, side, odds)
            assert pb9.fetch(), bk
        lst = _tap9.listing()
        assert lst["melbet"]["files"] == 1 and lst["thunderpick"]["files"] == 1, lst
        zb = _tap9.zip_bytes(1)
        (_d9 / "t.zip").write_bytes(zb)
        rows9 = _rp9.replay(_d9 / "t.zip", 3.0, 15.0, _d9 / "out.jsonl", 0)
        assert len(rows9) == 1 and rows9[0]["books"] == ["Melbet", "Thunderpick"], rows9
    finally:
        _c9.TAP_BOOKS, _c9.TAP_EVERY_SEC = _o9
        _os9.chdir(_cwd9)
    # Bez horného stropu: 40 % surebet sa nájde (predtým MAX_PROFIT 30 % ho zahodil)
    from . import config as _c10
    big = Event("big", "soccer", "L", "Big FC", "Forty Pct", datetime.now(timezone.utc) + timedelta(hours=2))
    for _o10, _b10 in (("home", "Bet365"), ("draw", "Bet365"), ("away", "TipsportCZ")):   # futbal len 1 / X / 2
        big.add_quote("h2h", _o10, Quote(_b10, 4.2))
    uncapped = find_surebets([big], 100, 1, _c10.MAX_PROFIT)[0]
    assert sorted(leg.stake for leg in uncapped.legs) == [33.33, 33.33, 33.34]
    assert uncapped.profit_pct == round(33.33 * 4.2 - 100, 2) and _c10.MAX_PROFIT == float("inf")
    import json as _j10
    _j10.loads(_j10.dumps({"max_profit": None}))
    # Bet365 nad nezávislým trhom: mierna odchýlka varuje, veľká blokuje.
    from . import main as _m11
    def _market_status(b365, benchmark):
        e = Event("off-market", "tennis", "L", "Player One", "Player Two", _t4)
        e.add_quote("h2h", "home", Quote("Bet365", b365, updated=_tt.time()))
        e.add_quote("h2h", "away", Quote("TipsportCZ", 1.33, updated=_tt.time()))
        e.add_quote("h2h", "home", Quote(benchmark, 4.6, updated=_tt.time()))
        e.add_quote("h2h", "away", Quote(benchmark, 1.25, updated=_tt.time()))
        return _m11._b365_off_market_info(find_surebets([e], 100, 0, 30)[0])[0]
    assert _market_status(5.0, "Pinnacle (PS3838)") == "warn"
    assert _market_status(5.3, "Pinnacle (PS3838)") == "block"
    assert _market_status(6.1, "NikeSK") == "warn"
    # Prehratie preskočí poškodený (useknutý) súbor záznamu namiesto pádu
    import tempfile as _tf13
    _d13 = _P(_tf13.mkdtemp()); (_d13 / "melbet").mkdir()
    (_d13 / "melbet" / "20260101-000000.json.gz").write_bytes(b"\x1f\x8b\x08\x00broken")
    from . import replay as _rp13
    assert _rp13.replay(_d13, 3.0, float("inf"), _d13 / "o.jsonl", 0) == []
    # Dvojitá šanca nesedí s vlastným 1X2 (Cloudbet Maldonado: X2 1.41 vs. férový ~1.23) -> trh dc zahodiť
    from .providers.pulsescore import drop_stale_dc
    d14 = Event("d14", "soccer", "L", "Maldonado", "Nacional", t)
    for o, p in (("home", 4.8), ("draw", 4.05), ("away", 1.49)):
        d14.add_quote("h2h", o, Quote("Cloudbet", p))
    for o, p in (("X2", 1.41), ("12", 1.31), ("1X", 1.54)):
        d14.add_quote("dc", o, Quote("Cloudbet", p))
    assert drop_stale_dc(d14) and "dc" not in d14.markets
    d15 = Event("d15", "soccer", "L", "Maldonado", "Nacional", t)        # Melbet: X2 1.11, 12 1.18, 1X 2.25 = OK
    for o, p in (("home", 5.2), ("draw", 4.2), ("away", 1.56)):
        d15.add_quote("h2h", o, Quote("Melbet", p))
    for o, p in (("X2", 1.11), ("12", 1.18), ("1X", 2.25)):
        d15.add_quote("dc", o, Quote("Melbet", p))
    assert not drop_stale_dc(d15) and "dc" in d15.markets
    d16 = Event("d16", "soccer", "L", "Guinea", "Eritrea", t)          # dvaja outsideri: X2 4.8 pri 6 / 13 = zdravý trh
    for o, p in (("home", 1.16), ("draw", 6.0), ("away", 13.0)):
        d16.add_quote("h2h", o, Quote("Bovada", p))
    for o, p in (("12", 1.1), ("X2", 4.8)):
        d16.add_quote("dc", o, Quote("Bovada", p))
    assert not drop_stale_dc(d16)
    d17 = Event("d17", "soccer", "L", "Estrella", "Motagua", t)        # 1X 10.9 > remíza 10 = nemožné
    for o, p in (("home", 24.0), ("draw", 10.0), ("away", 1.03)):
        d17.add_quote("h2h", o, Quote("Melbet", p))
    d17.add_quote("dc", "1X", Quote("Melbet", 10.9))
    assert drop_stale_dc(d17)
    # Virtuálny futbal: rovnakí hráči o 20 min (prehodení) ani iný hráč s rovnakým klubom sa NEspoja
    from .matcher import merge_sources as _ms15
    t15 = datetime(2026, 11, 9, 21, 0, tzinfo=timezone.utc)
    def ve(bk, h, a, mins):
        e = Event(bk + h + str(mins), "esports", "L", h, a, t15 + timedelta(minutes=mins))
        e.add_quote("h2h_regtime", "home", Quote(bk, 2.0)); return e
    assert len(_ms15([[ve("Thunderpick", "Real Madrid (pimchik)", "Liverpool (Uruchi)", 0)],
                      [ve("Melbet", "Liverpool(Uruchi)", "Real Madrid(pimchik)", 20)]])) == 2
    assert len(_ms15([[ve("Thunderpick", "Real Madrid (pimchik)", "Liverpool (Uruchi)", 0)],
                      [ve("BC.Game", "Real Madrid (GHOST)", "Liverpool (Uruchi)", 0)]])) == 2
    assert len(_ms15([[ve("Thunderpick", "Real Madrid (pimchik)", "Liverpool (Uruchi)", 0)],
                      [ve("Melbet", "Real Madrid(pimchik)", "Liverpool(Uruchi)", 1)]])) == 1
    assert len(_ms15([[ve("Thunderpick", "Team Spirit", "NAVI", 0)], [ve("Melbet", "Team Spirit", "Natus Vincere NAVI", 2)]])) == 1
    assert len(_ms15([[ve("Bet365", "Team Spirit", "NAVI", 0)], [ve("TipsportCZ", "Team Spirit", "NAVI", 40)]])) == 1   # CS2: iný čas OK
    assert len(_ms15([[ve("Melbet", "Real Madrid(pimchik)", "Liverpool(Uruchi)", 0)],
                      [ve("Thunderpick", "Real Madrid", "Liverpool", 1)]])) == 2      # eSim bez hráčov != hráčsky zápas
    # Zisk v % sedí so ziskom v € pri zaokrúhlených vkladoch (Cordova – Dillon: 5,19 % teoreticky, 68 / 32 € = 4,26 %)
    from .arbitrage import calc_stakes as _cs21
    p21, st21 = _cs21([1.5333, 3.35], 100, 1)
    assert st21 == [68, 32] and abs(p21 - 4.26) < 0.01, (p21, st21)
    p22, st22 = _cs21([1.5333, 3.35], 100, 0)                      # bez zaokrúhlenia ostáva teoretický zisk
    assert abs(p22 - 5.19) < 0.01, p22
    b21 = Event("b21", "tennis", "L", "Bidan Fadi", "Nara Koki", datetime.now(timezone.utc) + timedelta(hours=3))
    b21.add_quote("h2h", "home", Quote("Bet365", 1.5333)); b21.add_quote("h2h", "away", Quote("TipsportCZ", 3.2))
    assert find_surebets([b21], 100, 3.0, float("inf"), round_to=1) == []   # reálne 2,73 % -> pod 3 % sa nepošle
    assert find_surebets([b21], 100, 2.5, float("inf"), round_to=1)[0].profit_pct == 2.73
    # Bet365: medzera od KONCA requestu (veľká liga 0,3 s) + štatistika 429 podľa druhu
    import time as _t19
    from .providers import RateLimiter as _RL19
    from .providers import bet365_pulsescore as _bp19
    from . import config as _c19
    class _R19:
        def __init__(self, code): self.status_code, self.content, self.text = code, b"{}", ""
        def json(self): return {}
    class _S19:
        def __init__(self): self.codes, self.starts, self.headers = [429, 200], [], {}
        def get(self, url, params=None, timeout=None):
            self.starts.append(_t19.time()); _t19.sleep(0.3)      # „veľká liga“ sa sťahuje 0,3 s
            return _R19(self.codes.pop(0) if self.codes else 200)
    _o19 = (_c19.BET365_MIN_GAP_SEC, _c19.PULSESCORE_RPS, _c19.BET365_GAP_FROM_END)
    _c19.BET365_MIN_GAP_SEC, _c19.PULSESCORE_RPS, _c19.BET365_GAP_FROM_END = 0.2, 100, True
    _RL19._last.pop("bet365", None); _bp19._Base.calls.clear()
    _b19 = _bp19._Base("k"); _b19.session = _S19()
    _o_sleep, _bp19.time.sleep = _bp19.time.sleep, (lambda s: None)    # bez čakania po 429 v teste
    try:
        _b19._get("/events", league="x")
        _bp19.time.sleep = _o_sleep
        _b19.session.codes = [200]
        _b19._get("/events/123")
        _b19.session.codes = [200]
        _b19._get("/events/456")
    finally:
        _bp19.time.sleep = _o_sleep
        _c19.BET365_MIN_GAP_SEC, _c19.PULSESCORE_RPS, _c19.BET365_GAP_FROM_END = _o19
    st19 = _bp19.stats_429()
    assert st19["requests"] == 4 and st19["n429"] == 1, st19
    assert st19["by_kind"]["/events/{id}"]["requests"] == 2, st19
    _s = _b19.session.starts
    assert _s[-1] - _s[-2] >= 0.3 + 0.2 - 0.02, _s           # ďalší začal až 0,2 s PO KONCI predchádzajúceho
    # Nevybraná stávkovka nezmení už odoslaný tip ani jeho kľúč.
    ev18 = Event("e18", "tennis", "L", "Barrientos Nicolas", "Alcala Max", _te)
    ev18.add_quote("h2h", "home", Quote("TipsportCZ", 1.42))
    ev18.add_quote("h2h", "away", Quote("Bet365", 3.9))
    _o18 = (_mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE)
    _d18 = _P(_tf.mkdtemp())
    _mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE = _d18 / "h.jsonl", _d18 / "s.json", _d18 / "st.json"
    try:
        sent18, s18 = {}, _N()
        assert scan_native(_d18, [ev18], s18, sent18) == 1
        key18 = next(iter(sent18))
        ev18.add_quote("h2h", "away", Quote("Betaaa", 1.5))
        assert scan_native(_d18, [ev18], s18, sent18) == 0
        assert len(s18.sent) == 1 and set(sent18) == {key18}
    finally:
        _mm.HISTORY_FILE, _mm.SENT_FILE, _mm.STATE_FILE = _o18
    # Krypto stávkovky vlastným tempom (60 s), Pinnacle/Stake z PULSESCORE_BOOKS ostávajú na svojom intervale
    from . import main as _m20, config as _c20
    _o20 = (_c20.PROVIDERS, _c20.PULSESCORE_KEY, _c20.PULSESCORE_BOOKS, _c20.CRYPTO_BOOKS, _c20.CRYPTO_INTERVAL_SEC,
            _c20.PULSESCORE_BOOKS_INTERVAL_SEC, _c20.HYBRID_ENABLED, _c20.BET365_CHROME_HYBRID)
    _c20.PROVIDERS, _c20.PULSESCORE_KEY, _c20.PULSESCORE_BOOKS = [], "k", ["ps3838", "stake"]
    _c20.CRYPTO_BOOKS, _c20.CRYPTO_INTERVAL_SEC, _c20.PULSESCORE_BOOKS_INTERVAL_SEC = ["stake", "melbet"], 60, 2
    _c20.HYBRID_ENABLED = _c20.BET365_CHROME_HYBRID = False
    try:
        pv = {p.name: p.interval for p in _m20.build_providers(False)}
    finally:
        (_c20.PROVIDERS, _c20.PULSESCORE_KEY, _c20.PULSESCORE_BOOKS, _c20.CRYPTO_BOOKS, _c20.CRYPTO_INTERVAL_SEC,
         _c20.PULSESCORE_BOOKS_INTERVAL_SEC, _c20.HYBRID_ENABLED, _c20.BET365_CHROME_HYBRID) = _o20
    assert pv.get("Melbet") == 60 and pv.get("Stake") == 2 and pv.get("Pinnacle (PS3838)") == 2, pv
    # Dvojtip mimo futbalu bez remízy u Pinnacle -> _fair_price NESMIE spadnúť (10. 11.: KeyError 'draw' zastavil skeny)
    from . import main as _m23
    h23 = Event("h23", "icehockey", "L", "Kometa", "Sparta", datetime.now(timezone.utc) + timedelta(hours=2))
    h23.add_quote("h2h", "home", Quote("Pinnacle (PS3838)", 2.1, updated=_tt.time()))
    h23.add_quote("h2h", "away", Quote("Pinnacle (PS3838)", 1.8, updated=_tt.time()))
    h23.add_quote("dc", "X2", Quote("Bet365", 1.3, updated=_tt.time()))
    assert _m23._fair_price(h23, "dc", "X2") is None
    assert _m23._b365_event_stale(h23) is None
    assert _m23._safe(lambda x: 1 / 0, 5, default="ok") == "ok"          # chyba v kontrole -> default, nie pád
    # Diagnostika stavu nesmie zhodiť sken – všetky volania cez _safe (10. 11.)
    import inspect as _i24
    _src24 = _i24.getsource(_m23.scan_once)
    for _f in ("_book_stats(events)", "_pair_stats(events)", "_near_misses(events)", "_ext_check(events)",
               "_b365_budget()", "hybrid_stats()", "_track(events"):
        assert _f not in _src24, f"nechránené volanie {_f}"
    _boom = Event("b24", "soccer", "L", "A", "B", datetime.now(timezone.utc) + timedelta(hours=2))
    _boom.markets = None                                                 # pokazená udalosť
    assert _m23._safe(_m23._book_stats, [_boom]) is None
    # Backtest číta záznam po jednom kole (10. 11.: 24 h naraz v RAM zhodilo panel na serveri)
    import types as _ty25
    from . import replay as _rp25
    from pathlib import Path as _P25
    assert isinstance(_rp25.iter_rounds(_P25(".")), _ty25.GeneratorType)
    # Zaseknutý „running“ po reštarte panelu sa zobrazí ako prerušený
    import tempfile as _tf26, json as _js26
    from . import backtest_runner as _br26
    _old26 = _br26.ROOT
    try:
        _br26.ROOT = _P25(_tf26.mkdtemp())
        (_br26.ROOT / "x").mkdir()
        (_br26.ROOT / "x" / "result.json").write_text(_js26.dumps({"branch": "x", "state": "running", "started": 1}))
        assert _br26.results()[0]["state"] == "error"
    finally:
        _br26.ROOT = _old26
    # Replay s oknom: rovnaké nálezy ako po jednom súbore (len hrubšie trvanie)
    import inspect as _i27
    assert "window_sec" in _i27.signature(_rp25.replay).parameters
    # Backtest ako samostatná úloha: výsledok sa dotiahne aj po reštarte panelu; starý rc.txt sa ignoruje
    import tempfile as _tf28, json as _js28, time as _tm28, os as _os28
    from . import backtest_runner as _br28
    _old28 = (_br28.ROOT, _br28._unit_active)
    try:
        _br28.ROOT = _P25(_tf28.mkdtemp())
        _d28 = _br28.ROOT / "b"; _d28.mkdir()
        def _rj(state="running", started=None):
            (_d28 / "result.json").write_text(_js28.dumps({"branch": "b", "state": state, "started": started or _tm28.time() - 100,
                                                          "commit": "abc1234", "args": ["--min=3"]}))
        _br28._unit_active = lambda b: False
        _rj()                                                     # beží, panel reštartovaný, úloha neexistuje -> prerušené
        assert _br28.results()[0]["state"] == "error"
        _rj(); (_d28 / "out.txt").write_text("REPORT"); (_d28 / "rc.txt").write_text("0\n")
        _r = _br28.results()[0]                                   # úloha dobehla počas reštartu -> hotovo
        assert _r["state"] == "done" and _r["text"] == "REPORT" and _r["commit"] == "abc1234", _r
        _rj(started=_tm28.time() + 50)                            # rc.txt je starší ako štart -> ignorovať
        _os28.utime(_d28 / "rc.txt", (_tm28.time() - 500, _tm28.time() - 500))
        assert _br28.results()[0]["state"] == "error"
        _rj(); _br28._unit_active = lambda b: True                # úloha ešte beží mimo panelu
        (_d28 / "rc.txt").unlink()
        _r = _br28.results()[0]
        assert _r["state"] == "running" and _r.get("running_detached"), _r
        assert _br28.start("b", 3) == "Táto vetva sa práve testuje."
        _rj(); _br28._unit_active = lambda b: False
        (_d28 / "err.txt").write_text("Killed"); (_d28 / "rc.txt").write_text("137\n")
        _r = _br28.results()[0]
        assert _r["state"] == "error" and "pamäte" in _r["text"], _r
    finally:
        _br28.ROOT, _br28._unit_active = _old28
    # Telegram kalkulačka vkladov: tlačidlá 50/100/200/500 + „✍️ Vklad“ (zadanie sumy), prepis správy, ďalšie tipy s novou sumou
    import re, tempfile as _tf29
    from . import telegram_calc as _tc
    from .notifier import TelegramNotifier as _TN29, ConsoleNotifier
    assert _tc.parse_amount("/vklad 250") == 250 and _tc.parse_amount("250,5 €") == 250.5
    assert _tc.parse_amount("1") is None and _tc.parse_amount("abc") is None and _tc.parse_amount("2000000") is None and _tc.parse_amount("200000") == 200000 and _tc.parse_amount("1000000") == 1000000
    _d29 = _P25(_tf29.mkdtemp())
    _old29 = (_tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS, _tc._api, _tc._current_tip)
    _calls29 = []
    try:
        _tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS = _d29 / "v.json", _d29 / "t.pkl", None, None
        _tc._api = lambda token, method, **kw: _calls29.append((method, kw))
        _ev29 = Event("c29", "soccer", "L", "Slovan", "Spartak", datetime.now(timezone.utc) + timedelta(hours=3))
        for _o, _b, _p in (("home", "TipsportCZ", 3.30), ("draw", "Bet365", 3.60), ("away", "Bet365", 3.05)):
            _ev29.add_quote("h2h", _o, Quote(_b, _p))
        _sb29 = find_surebets([_ev29], 100, 1, 30)[0]
        _pa = _tc.make_parts(_sb29, [_sb29])
        assert not _tc._current_tip({"parts": _pa})  # historický tip nesmie znovu získať vklady
        _tc._current_tip = lambda tip: True  # ďalej testujeme Telegram, nie pôvod nôh
        _stk = lambda t: [float(x) for x in re.findall(r"Stake: <code>(\d+\.\d+)</code>", t)]
        assert _tc.render(_pa, None) == _tc.render(_pa, 100.0) or abs(sum(_stk(_tc.render(_pa, 100.0))) - 100) < 1e-6
        _t250 = _tc.render(_pa, 250)
        assert abs(sum(_stk(_t250)) - 250) < 1e-6 and "Vklad spolu: 250.00" in _t250, _t250
        # tlačidlá: predvolené + označená aktuálna suma
        _mk = _tc.markup(100)
        assert _mk["inline_keyboard"] == [[{"text": "✍️ Vklad: 100 € – zmeniť", "callback_data": "ask"}]], _mk
        _tc.register(100, 77, _pa, "1", _sb29.event.start.timestamp())
        _tc.register(100, 78, _pa, "1", _sb29.event.start.timestamp())
        _tc.register(100, 79, _pa, "1", _sb29.event.start.timestamp())
        _tc._TIPS["100:79"]["at"] -= 10 * 3600                              # starý tip (nad 6 h) sa neprepočítava
        _tc.register(100, True, _pa)                                        # bool nie je ID správy -> ignorovať
        assert _tc._tip(100, 1) is None
        def _cbk(data, mid=77):
            return {"update_id": 1, "callback_query": {"id": "q", "data": data, "from": {"id": 5},
                                                       "message": {"message_id": mid, "chat": {"id": 100}}}}
        # tlačidlo 200 -> správa 77 prepísaná, ostatné čerstvé tiež, starý nie; suma uložená pre chat
        _tc.handle_update("1:TOK", _cbk("amt:200"), background=False)
        _ed = {c[1]["message_id"]: c[1] for c in _calls29 if c[0] == "editMessageText"}
        assert _tc.chat_amount(100) == 200 and set(_ed) == {77, 78}, set(_ed)
        assert "Vklad spolu: 200.00" in _ed[77]["text"] and "200 €" in _ed[77]["reply_markup"]["inline_keyboard"][0][0]["text"]
        # „✍️ Vklad“ -> výzva s poľom na zadanie
        _calls29.clear(); _tc.handle_update("1:TOK", _cbk("ask"))
        _pr = [c for c in _calls29 if c[0] == "sendMessage"][0][1]
        assert _pr["text"].startswith("✍️ Napíš sumu") and _pr["reply_markup"]["force_reply"] is True and _pr["reply_to_message_id"] == 77
        # odpoveď so sumou -> prepis + upratanie výzvy aj odpovede; neplatná suma nič nezmení
        _rep = lambda txt: {"update_id": 2, "message": {"message_id": 91, "text": txt, "chat": {"id": 100}, "from": {"id": 5},
                            "reply_to_message": {"message_id": 90, "text": _pr["text"], "from": {"is_bot": True},
                                                 "reply_to_message": {"message_id": 77}}}}
        _calls29.clear(); _tc.handle_update("1:TOK", _rep("abc"), background=False)
        assert _tc.chat_amount(100) == 200 and "Neplatná" in _calls29[-1][1]["text"]
        _calls29.clear(); _tc.handle_update("1:TOK", _rep("350"), background=False)
        assert _tc.chat_amount(100) == 350
        _e2 = {c[1]["message_id"]: c[1] for c in _calls29 if c[0] == "editMessageText"}
        assert "Vklad spolu: 350.00" in _e2[77]["text"] and sum(1 for c in _calls29 if c[0] == "deleteMessage") == 2
        # príkaz /vklad v známom chate; v cudzom chate sa nenastavuje
        _calls29.clear()
        _tc.handle_update("1:TOK", {"update_id": 3, "message": {"message_id": 5, "text": "/vklad 120", "chat": {"id": 100}, "from": {"id": 5}}}, background=False)
        assert _tc.chat_amount(100) == 120
        _tc.handle_update("1:TOK", {"update_id": 4, "message": {"message_id": 6, "text": "/vklad 80", "chat": {"id": 555}, "from": {"id": 9}}}, background=False)
        assert _tc.chat_amount(555) is None and _tc.user_amount(9) == 80 and "Môj vklad" in _calls29[-1][1]["text"]
        # tlačidlo na tip, ktorý bot nepozná
        _calls29.clear(); _tc.handle_update("1:TOK", _cbk("amt:50", mid=1))
        assert _calls29[-1][1]["show_alert"] is True and _tc.chat_amount(100) == 120
        # po reštarte sa suma aj tipy načítajú zo súborov
        _tc._AMOUNTS = _tc._TIPS = None
        assert _tc.chat_amount(100) == 120 and _tc._tip(100, 77)
        # nový tip chodí rovno s nastavenou sumou chatu
        class _N29:
            calc_button = True; chat_id = "100"
        _tx, _pp = _m23._build_tip(_sb29, [_sb29], False, "", _N29())
        assert "Vklad spolu: 120.00" in _tx and _pp is not None
        _tx0, _ = _m23._build_tip(_sb29, [_sb29], False, "", ConsoleNotifier())
        assert "Vklad spolu: 100.00" in _tx0
    finally:
        _tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS, _tc._api, _tc._current_tip = _old29
    # skupina: správa je spoločná – nesmie sa prepísať; suma patrí používateľovi, vklady vidí len on (okno)
    _old29g = (_tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS, _tc._api, _tc._current_tip)
    _cg = []
    try:
        _tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS = _d29 / "vg.json", _d29 / "tg.pkl", None, None
        _tc._api = lambda token, method, **kw: _cg.append((method, kw))
        _tc._current_tip = lambda tip: True
        _tc.register(-200, 11, _pa, "1", _sb29.event.start.timestamp())
        assert not _tc.is_private(-200) and _tc.is_private(5) and _tc.chat_amount(-200) is None
        _mg = _tc.markup(-200)["inline_keyboard"]
        assert len(_mg) == 1 and [b["callback_data"] for b in _mg[0]] == ["mine", "ask"]   # bez 50/100/200/500
        def _cg_cb(data, uid):
            return {"update_id": 1, "callback_query": {"id": "q", "data": data, "from": {"id": uid, "first_name": "U%d" % uid},
                                                       "message": {"message_id": 11, "chat": {"id": -200}}}}
        _tc.handle_update("1:TOK", _cg_cb("amt:500", 1)); _tc.handle_update("1:TOK", _cg_cb("amt:50", 2))
        assert _tc.user_amount(1) == 500 and _tc.user_amount(2) == 50 and _tc.chat_amount(-200) is None
        assert not [c for c in _cg if c[0] == "editMessageText"], "správa v skupine sa nesmie prepisovať"
        _al = [c[1] for c in _cg if c[0] == "answerCallbackQuery"]
        assert "Vklad 500 €" in _al[0]["text"] and "Vklad 50 €" in _al[1]["text"] and all(len(a["text"]) <= 200 for a in _al), _al
        assert all(a["show_alert"] for a in _al)
        _cg.clear(); _tc.handle_update("1:TOK", _cg_cb("mine", 1))               # Môj vklad = moja suma, bez zmeny sumy
        assert "Vklad 500 €" in _cg[0][1]["text"] and _tc.user_amount(1) == 500
        _cg.clear(); _tc.handle_update("1:TOK", _cg_cb("mine", 77))              # nový používateľ bez sumy
        assert "Najprv" in _cg[0][1]["text"]
        _cg.clear(); _tc.handle_update("1:TOK", _cg_cb("ask", 2))                # výzva označí klikajúceho
        _pg = [c[1] for c in _cg if c[0] == "sendMessage"][0]
        assert _pg["entities"][0]["user"]["id"] == 2 and _pg["reply_markup"]["selective"] and "U2" in _pg["text"]
        _rg = {"update_id": 2, "message": {"message_id": 91, "text": "250", "chat": {"id": -200}, "from": {"id": 2, "first_name": "U2"},
                                           "reply_to_message": {"message_id": 90, "text": _pg["text"], "from": {"is_bot": True},
                                                                "reply_to_message": {"message_id": 11}}}}
        _cg.clear(); _tc.handle_update("1:TOK", _rg, background=False)
        assert _tc.user_amount(2) == 250 and _tc.user_amount(1) == 500
        assert sum(1 for c in _cg if c[0] == "deleteMessage") == 2 and not [c for c in _cg if c[0] == "editMessageText"]
        assert "Vklad 250 €" in [c for c in _cg if c[0] == "sendMessage"][0][1]["text"]
        # nový tip v skupine ide so štandardnou sumou (nie so sumou niektorého člena)
        class _G29:
            calc_button = True; chat_id = "-200"
        assert "Vklad spolu: 100.00" in _m23._build_tip(_sb29, [_sb29], False, "", _G29())[0]
        # /vklad v skupine nastaví sumu len volajúcemu
        _cg.clear()
        _tc.handle_update("1:TOK", {"update_id": 3, "message": {"message_id": 5, "text": "/vklad 120", "chat": {"id": -200}, "from": {"id": 3}}}, background=False)
        assert _tc.user_amount(3) == 120 and _tc.user_amount(1) == 500 and not [c for c in _cg if c[0] == "editMessageText"]
        # ✍️ Iná suma = odkaz do súkromného chatu s botom (funguje aj v kanáli); tam stačí napísať číslo
        _tc._USERNAMES["1:TOK"] = "SurebetBot"
        _ask = _tc.markup(-200, "1:TOK")["inline_keyboard"][0][1]
        assert _ask["url"] == "https://t.me/SurebetBot?start=vklad" and "callback_data" not in _ask
        _cg.clear()
        _tc.handle_update("1:TOK", {"update_id": 5, "message": {"message_id": 1, "text": "/start vklad", "chat": {"id": 4, "type": "private"}, "from": {"id": 4}}})
        assert any(c[1].get("reply_markup", {}).get("force_reply") for c in _cg if c[0] == "sendMessage")
        _cg.clear()
        _tc.handle_update("1:TOK", {"update_id": 6, "message": {"message_id": 2, "text": "275", "chat": {"id": 4, "type": "private"}, "from": {"id": 4}}})
        assert _tc.user_amount(4) == 275 and "275" in _cg[-1][1]["text"]
        _cg.clear(); _tc.handle_update("1:TOK", _cg_cb("mine", 4))
        assert "Vklad 275 €" in _cg[0][1]["text"] and _cg[0][1]["show_alert"]
        _cg.clear()
        _tc.handle_update("1:TOK", {"update_id": 7, "message": {"message_id": 3, "text": "ahoj", "chat": {"id": 4, "type": "private"}, "from": {"id": 4}}})
        assert not _cg and _tc.user_amount(4) == 275
        # dlhé názvy: okno sa zmestí do 200 znakov
        assert len(_tc.stakes_text(_pa, 99999)) <= 200 and len(_tc.stakes_text(_pa, 1000000)) <= 200
        assert "e+" not in _tc.stakes_text(_pa, 1000000) and _tc._n(1000000) == "1 000 000" and _tc._n(250.5) == "250.5"
    finally:
        _tc.AMOUNTS_FILE, _tc.TIPS_FILE, _tc._AMOUNTS, _tc._TIPS, _tc._api, _tc._current_tip = _old29g
    # 32 súbežných klikov a rovnako veľa spojení na Telegram (inak sa spojenia pri návale otvárajú nanovo)
    assert _tc.WORKERS == 32 and _tc._SESSION.get_adapter("https://api.telegram.org")._pool_maxsize == 32
    # jednorazové odstránenie tlačidiel zo starých tipov; nové tipy (po spustení) ostanú s tlačidlami
    import time
    _old29c = (_tc.TIPS_FILE, _tc._TIPS, _tc._api, _tc.OLD_V1_TIPS, _tc.CLEANUP_FLAG, _tc.CLEANUP_PAUSE)
    _cc = []
    _tc.CLEANUP_PAUSE = 0
    try:
        _tc.TIPS_FILE, _tc._TIPS, _tc.OLD_V1_TIPS, _tc.CLEANUP_FLAG = _d29 / "tc.pkl", None, _d29 / "v1.json", _d29 / "c.done"
        _tc.OLD_V1_TIPS.write_text('{"-300:5": {"legs": []}}', encoding="utf-8")
        class _OK:
            ok = True; status_code = 200; text = "{}"
        _tc._api = lambda token, method, **kw: (_cc.append((token, method, kw)) or _OK())
        _tc.register(-300, 21, _pa, "1"); _tc.register(-300, 22, _pa, "1")
        _cut = time.time() + 0.001
        time.sleep(0.01); _tc.register(-300, 23, _pa, "1")                  # nový tip po spustení
        _tc._cleanup_once(["1:TOK"], _cut)
        _mids = sorted(c[2]["message_id"] for c in _cc if c[1] == "editMessageReplyMarkup")
        assert _mids == [5, 21, 22], _mids
        assert all(c[2]["reply_markup"] == {"inline_keyboard": []} for c in _cc)
        assert "-300:23" in _tc._TIPS and "-300:21" not in _tc._TIPS and _tc.CLEANUP_FLAG.exists()
        assert _tc._tip(-300, 23) is None             # uloženie ešte nie je aktuálne overenie
        _cc.clear(); _tc._cleanup_once(["1:TOK"], time.time())              # druhé spustenie (reštart) už nič nerobí
        assert not _cc
    finally:
        _tc.TIPS_FILE, _tc._TIPS, _tc._api, _tc.OLD_V1_TIPS, _tc.CLEANUP_FLAG, _tc.CLEANUP_PAUSE = _old29c
    # tlačidlá sú pri odoslaní aj pri úprave správy (inak by pri „🔄 aktualizované“ zmizli)
    _posts29 = []
    class _R29:
        ok = True; status_code = 200; text = ""
        def json(self): return {"result": {"message_id": 5}}
    import requests as _rq29
    _orig_post = _rq29.post
    _rq29.post = lambda url, json=None, timeout=0: (_posts29.append((url, json)) or _R29())
    try:
        _n29 = _TN29("1:TOK", "-100"); _n29.calc_button = True
        _n29.send("a"); _n29.edit(5, "b")
        assert all(j.get("reply_markup", {}).get("inline_keyboard") for _u, j in _posts29) and len(_posts29) == 2
        assert _n29.bot == "1"
        _posts29.clear(); _n29.calc_button = False; _n29.send("a")
        assert "reply_markup" not in _posts29[0][1]
    finally:
        _rq29.post = _orig_post
    # 11. 11.: PulseScore pozastavil celý kľúč (429 + retryAfterSec) – žiadny zdroj nesmie posielať ďalej (inak sa pauza predlžuje)
    from .providers import PulseScorePause as _PSP
    from .providers.pulsescore import PulseScoreBook as _PSB
    class _R429:
        status_code = 429; ok = False; headers = {}
        text = '{"statusCode":429,"message":"Rate limit exceeded repeatedly: this key is paused for 48s.","retryAfterSec":48}'
        def json(self): return {"statusCode": 429, "retryAfterSec": 48}
    class _R429plain(_R429):
        text = "{}"
        def json(self): return {}
    _oldp = (_PSP.until, _PSP.hits)
    # 11. 11. 10:30: po konci pauzy sa zdroje nesmú zobudiť naraz (hneď ďalšie 429 -> nová pauza donekonečna) – postupný nábeh
    import threading as _th
    _oldr = (_PSP.MARGIN_SEC, _PSP.RAMP_GAP_SEC, _PSP.RAMP_SEC, _PSP.streak, _PSP._slot)
    try:
        _PSP.MARGIN_SEC, _PSP.RAMP_GAP_SEC, _PSP.RAMP_SEC, _PSP.streak, _PSP._slot = 0.05, 0.06, 5.0, 1, 0.0
        _PSP.until = time.time() + 0.05            # pauza končí o chvíľu
        _woke = []
        _ts = [_th.Thread(target=lambda: (_PSP.wait(), _woke.append(time.time()))) for _ in range(5)]
        _t0 = time.time(); [t.start() for t in _ts]; [t.join(5) for t in _ts]
        _woke.sort()
        assert len(_woke) == 5 and _woke[0] - _t0 >= 0.09, _woke                     # až po pauze + rezerve
        assert all(b - a >= 0.05 for a, b in zip(_woke, _woke[1:])), [b - a for a, b in zip(_woke, _woke[1:])]   # po jednom
        _PSP.until = time.time() - 100; _t1 = time.time(); _PSP.wait(); assert time.time() - _t1 < 0.05   # dávno po pauze: bez čakania
        _PSP.until = 0; _t1 = time.time(); _PSP.wait(); assert time.time() - _t1 < 0.05                   # žiadna pauza: bez čakania
        _PSP.until = time.time() - 1; _PSP.streak = 1
        assert _PSP.note(_R429()) and _PSP.streak == 2                                # nová pauza hneď po predošlej = pomalší nábeh
        _u = _PSP.until; _PSP.note(_R429()); assert _PSP.streak == 2 and _PSP.until - _u < 1   # to isté hlásenie znova sa neráta
    finally:
        _PSP.MARGIN_SEC, _PSP.RAMP_GAP_SEC, _PSP.RAMP_SEC, _PSP.streak, _PSP._slot = _oldr
    try:
        _PSP.until = 0
        _t0 = time.time()
        assert 48 < _PSP.note(_R429()) <= 50 and _PSP.until > _t0 + 48 and _PSP.hits >= 1
        _PSP.until = 0
        assert _PSP.note(_R429plain()) == 0 and _PSP.until == 0     # obyčajné 429 bez údaja: bežný backoff
        _bk = _PSB("x", "chance", ["soccer"])
        _sent = []
        _bk.session.get = lambda *a, **k: (_sent.append(1) or _R429())
        import surebet.providers.pulsescore as _psm
        _oldw = _psm.PulseScorePause.wait
        _psm.PulseScorePause.wait = classmethod(lambda cls: None)    # test nečaká naozaj
        _oldrl = _psm.RateLimiter.wait
        _psm.RateLimiter.wait = classmethod(lambda cls, *a, **k: None)
        try:
            assert _bk._get("/soccer/events", page=1) is None and len(_sent) == 1, _sent   # 1 pokus, nie 4
            assert _bk._last_status == 429 and _PSP.until > time.time() + 40
        finally:
            _psm.PulseScorePause.wait = _oldw
            _psm.RateLimiter.wait = _oldrl
    finally:
        _PSP.until, _PSP.hits = _oldp


def _matching():
    from . import test_matcher_near, test_matcher_age, test_match_names_1211, test_match_pairs_1212
    from . import test_esport_publication, test_overlap_veto
    import unittest as _u
    _suite = _u.TestLoader().loadTestsFromModule(test_matcher_near)
    for _mod in (test_matcher_age, test_match_names_1211, test_match_pairs_1212, test_esport_publication,
                 test_overlap_veto):
        _suite.addTests(_u.TestLoader().loadTestsFromModule(_mod))
    _res = _u.TextTestRunner(verbosity=0).run(_suite)
    assert _res.wasSuccessful(), f"kurátorské testy párovania: {_res.errors + _res.failures}"
    # Pôvodný beh overoval iba import; samostatná sada má vlastný vstupný bod.
    from .review_tests import run as run_review  # noqa: F401


def _formal():
    from .formal_tests import run_adversarial as run_formal_adversarial, run_static as run_formal_static
    run_formal_static()
    run_formal_adversarial(quiet=True)


def _manifest() -> list[str]:
    """Pôvodné poradie. Modul bez prípony :funkcia má vlastné run() vrátane prípravy a čistenia."""
    from .ingestion import registry

    errors = registry.discovery_errors()
    if errors:
        raise RuntimeError("Neúplný register adaptérov: " + ", ".join(sorted(errors)))
    adapters = registry.test_modules()
    if not adapters:
        raise RuntimeError("Register nenašiel žiadne testy adaptérov")
    return [
        "surebet.tests:_core",
        "surebet.tipsport_feed.tests",
        "surebet.tipsport_feed.tests_live",
        "surebet.tipsport_feed.tests_prematch",
        "surebet.tipsport_feed.tests_hub",
        "surebet.tipsport_feed.tests_capacity",
        "surebet.tipsport_feed.tests_monitor",
        "surebet.tipsport_feed.tests_capacity_report",
        "surebet.tipsport_feed.tests_prematch_experiment",
        "surebet.tipsport_feed.tests_prematch_export",
        "surebet.tipsport_feed.tests_live_experiment",
        "surebet.tipsport_feed.tests_live_export",
        "surebet.tipsport_feed.tests_lmjpid_experiment",
        "surebet.tipsport_feed.tests_lmjpid_stream",
        "surebet.ingestion.tests",
        "surebet.eval_tests",
        "surebet.engine_tests",
        "surebet.scanner_funnel_tests",
        "surebet.market_coverage_tests",
        "surebet.settlement_tests",
        "surebet.settlement_rules_tests",
        *adapters,
        "surebet.fortuna.tests",
        "surebet.fortuna.tests_prematch",
        "surebet.fortuna.tests_live",
        "surebet.inspector.tests",
        "surebet.inspector.tests_ingest",
        "surebet.inspector.tests_quality",
        "surebet.inspector.tests_quality_resources",
        "surebet.inspector.tests_revalidation",
        "surebet.inspector.tests_revalidation2",
        "surebet.inspector.tests_latency",
        "surebet.inspector.tests_publication_verified",
        "surebet.inspector.tests_blocked_capture",
        "surebet.inspector.tests_proof_gates",
        "surebet.inspector.tests_restart_profit",
        "surebet.inspector.tests_revalidation_estimate",
        "surebet.inspector.tests_ui_replay",
        "surebet.inspector.redesign.tests_bettracker",
        "surebet.inspector.redesign.tests_admin_mock",
        "surebet.inspector.redesign.tests_production_mode",
        "surebet.inspector.redesign.tests_redesign",
        "surebet.inspector.redesign.tests_snapshot_ownership",
        "surebet.inspector.redesign.test_current",
        "surebet.arbitrage_calc_tests:test_presentation_profit_floor_and_guarantee",
        "surebet.tests_scanner_arb_history",
        "surebet.tests_scanner_outcomes",
        "surebet.tests_scanner_spool",
        "surebet.inspector.tests_archive_worker",
        "surebet.inspector.tests_archive_clear",
        "surebet.inspector.tests_thread_gate",
        "surebet.ingestion.tests_publish",
        "surebet.release_tests",
        "surebet.cdp_gateway.tests",
        "surebet.server.tests",
        "surebet.server.tests_collection_ops",
        "surebet.server.tests_memory_monitor",
        "surebet.server.tests_ram_history",
        "surebet.ingestion.tests_reader_memory",
        "surebet.inspector.tests_collection_routes",
        "surebet.tests:_scanner",
        "surebet.recorder_tests",
        "surebet.lifecycle_tests",
        "surebet.matching_tests",
        "surebet.tests:_matching",
        "surebet.anchor_tests",
        "surebet.store_tests",
        "surebet.verified_registry_tests",
        "surebet.verified_identity_tests",
        "surebet.verified_identity_invalidation_tests",
        "surebet.publication_tests",
        "surebet.legacy_tests",
        "surebet.market_key_tests",
        "surebet.r19_markets_tests",
        "surebet.alias_tests",
        "surebet.diag_tests",
        "surebet.find_split_tests",
        "surebet.incremental_tests",
        "surebet.tests_snapshot",
        "surebet.fixture_proof_tests",
        "surebet.label_tests",
        "surebet.identity_evaluation_tests",
        "surebet.ingestion.tests_shared_contracts",
        "surebet.ingestion.tests_rate_floor",
        "surebet.ingestion.tests_refresh_health",
        "surebet.wave1_matching_tests",
        "surebet.anchor_bridge_dt_tests",
        "surebet.wave2a_integration_tests",
        "surebet.wave2b_integration_tests",
        "surebet.overlap_delivery_tests",
        "surebet.rate_activation_tests",
        "surebet.publication_freshness_tests",
        "surebet.reverify_selection_tests",
        "surebet.tests:_formal",
    ]


# Iba poradie štartu: dlhé sady nesmú ostať na koniec. Zoznam testov určuje výlučne _manifest().
_LONG = ("surebet.inspector.tests", "surebet.tests:_formal", "surebet.tests_scanner_spool",
         "surebet.cdp_gateway.tests", "surebet.bookmakers.tipos.tests",
         "surebet.bookmakers.tipsport.tests_cdp_source", "surebet.ingestion.tests",
         "surebet.incremental_tests")
_JOBS = range(1, 13)
_DEFAULT_JOBS = min(6, getattr(os, "process_cpu_count", os.cpu_count)() or 1)


def _release_self_test() -> bool:
    # Aj starší nainštalovaný surebet-release rozbaľuje nový balík do releases/.build-REV.
    package = Path(__file__).parents[1]
    return package.parent.name == "releases" and package.name.startswith(".build-")


def _scratch_parent() -> str:
    # Necháme priestor pre sbXXXXXXXX/NNN/t a názvy AF_UNIX soketov aj na macOS.
    path = os.getenv("TMPDIR", "")
    if os.path.isabs(path) and len(os.fsencode(path)) <= 40:
        try:
            mode = os.stat(path).st_mode
            if (stat.S_ISDIR(mode) and (mode & stat.S_ISVTX or not mode & 0o022)
                    and os.access(path, os.W_OK | os.X_OK)):
                return path
        except OSError:
            pass
    return "/tmp"


def _worker():
    name, done = sys.argv[1:]
    del sys.argv[1:]
    # Test-only: zrýchli shutdown HTTP serverov v testoch (predvolený poll_interval=0.5 s
    # zdrží každý `shutdown()` až o pol sekundy). Explicitné poll_interval zostávajú nedotknuté.
    import socketserver
    if socketserver.BaseServer.serve_forever.__defaults__ == (0.5,):
        socketserver.BaseServer.serve_forever.__defaults__ = (0.02,)
    if name != "surebet.tests:_core":
        _setup()
    module, _, function = name.partition(":")
    getattr(import_module(module), function or "run")()
    # Ani sys.exit(0) uprostred testu nesmie znamenať úspech.
    Path(done).touch()


def _start(name: str, root: Path) -> subprocess.Popen:
    work, tmp = root / "w", root / "t"
    work.mkdir(parents=True)
    tmp.mkdir()
    repo = str(Path(__file__).resolve().parents[1])
    paths = [repo] + [os.path.abspath(p) for p in os.getenv("PYTHONPATH", "").split(os.pathsep) if p]
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "PYTHONHASHSEED") if k in os.environ}
    # CPython publikuje .pyc atómovo. Spoločná cache existuje iba počas tohto behu.
    env.update(HOME=str(work), TMPDIR=str(tmp), PYTHONPATH=os.pathsep.join(paths),
               PYTHONPYCACHEPREFIX=str(root.parent / "pyc"), PHASE_B_LIVE_EXECUTION="0", live_enabled="0")
    command = [sys.executable, "-u", "-c", "from surebet.tests import _worker; _worker()",
               name, str(root / "done")]
    with (root / "log").open("wb") as log:
        return subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _can_waitid() -> bool:
    return (callable(getattr(os, "waitid", None)) and hasattr(os, "P_PID")
            and all(getattr(os, flag, 0) for flag in ("WEXITED", "WNOHANG", "WNOWAIT")))


def _waitid(pid: int):
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _exited(proc: subprocess.Popen) -> bool:
    """Zistíme koniec bez poll()/waitpid(): nezobratý líder drží číslo skupiny."""
    if proc.returncode is not None or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise ChildProcessError("Stratené vlastníctvo potomka")
    if _can_waitid():
        status = _waitid(proc.pid)
        if status is None or not status.si_pid:
            return False
        if status.si_pid != proc.pid:
            raise ChildProcessError("Neočakávaný PID potomka")
        return True
    # CPython 3.11 na macOS nemá waitid. Darwin už pri zombie vráti ESRCH.
    if sys.platform != "darwin":
        raise ChildProcessError("Nedostupné waitid s WNOWAIT")
    try:
        if os.getpgid(proc.pid) != proc.pid:
            raise ChildProcessError("Neočakávaná skupina potomka")
    except ProcessLookupError:
        return True
    return False


def _has_descendant(pgid: int) -> bool:
    if sys.platform == "linux":
        # Na Linuxe killpg(..., 0) uspeje aj so samotným zombie lídrom.
        deadline = time.monotonic() + 1
        leader_seen = False
        with os.scandir("/proc") as entries:
            for count, entry in enumerate(entries):
                if count >= 65536 or time.monotonic() >= deadline:
                    raise TimeoutError("Neúplný výpis /proc")
                if not entry.name.isdecimal():
                    continue
                pid = int(entry.name)
                if pid == pgid:
                    leader_seen = True
                    continue
                try:
                    if os.getpgid(pid) == pgid:
                        return True
                except ProcessLookupError:
                    continue
        if not leader_seen:
            raise PermissionError("V /proc chýba vlastný líder")
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        # Darwin: pri samotnom zombie EPERM. Po wait() ešte vyžadujeme ESRCH.
        return False
    return True


def _stop(proc: subprocess.Popen, *, cancel: bool) -> bool | None:
    """None: ešte beží. Inak vrátime, či líder zanechal potomka."""
    exited = _exited(proc)
    if not exited and not cancel:
        return None
    inspection_error = None
    leaked = False
    if exited:
        try:
            leaked = _has_descendant(proc.pid)
        except OSError as exc:
            inspection_error = exc
        # Aj po pomalom výpise musíme stále vlastniť nezobratého lídra.
        if not _exited(proc):
            raise ChildProcessError("Zmenil sa stav lídra")
    try:
        if not exited or leaked or inspection_error:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                if sys.platform != "darwin":
                    raise
    finally:
        proc.wait(timeout=5)
    # Po wait() sa číslo môže použiť znovu. Už iba kontrola, nikdy ďalší signál.
    deadline = time.monotonic() + 5
    while True:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            if inspection_error is not None:
                raise inspection_error
            return leaked
        except PermissionError:
            # macOS môže pri zániku skupiny krátko hlásiť EPERM. Čakáme na ESRCH.
            pass
        # Člen neviditeľný pri výpise alebo vzniknutý medzitým nesmie prejsť potichu.
        leaked = True
        if time.monotonic() >= deadline:
            raise TimeoutError("Skupina procesov stále existuje")
        time.sleep(0.01)


def _select(names: list[str], patterns: list[str] | None) -> list[str]:
    """Cielený výber sád: podreťazec alebo shell vzor (`*`, `?`, `[...]`)."""
    if not patterns:
        return list(names)
    selected = []
    for name in names:
        for pattern in patterns:
            if any(ch in pattern for ch in "*?["):
                matched = fnmatch.fnmatchcase(name, pattern)
            else:
                matched = pattern in name
            if matched:
                selected.append(name)
                break
    if not selected:
        raise RuntimeError("Filtru --match nezodpovedá žiadna sada: " + ", ".join(patterns))
    return selected


def run(jobs: int = _DEFAULT_JOBS, *, match: list[str] | None = None, fail_fast: bool = False):
    if type(jobs) is not int or jobs not in _JOBS:
        raise ValueError("Počet procesov musí byť 1 až 12")
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise RuntimeError("Spúšťač musí byť jediný, kto čaká na potomkov (SIGCHLD)")
    if _can_waitid():
        # Vlastný PID nemôže byť náš potomok. Overíme aj podporu príznakov v jadre.
        try:
            _waitid(os.getpid())
        except ChildProcessError:
            pass
        except (OSError, NotImplementedError) as exc:
            raise RuntimeError("Nedostupné waitid s WNOWAIT") from exc
    elif sys.platform != "darwin":
        raise RuntimeError("Spúšťač potrebuje waitid s WNOWAIT")
    if _release_self_test():
        jobs = 1
    names = _select(_manifest(), match)
    if not names:
        raise RuntimeError("Nenašli sa žiadne testy")
    if jobs > 1:
        names.sort(key=lambda name: _LONG.index(name) if name in _LONG else len(_LONG))
    pending = iter(enumerate(names))
    active = {}
    failed = []
    undrained = []
    interrupted = 0
    stop_scheduling = False

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = interrupted or signum

    def drain(proc, *, cancel=False):
        try:
            leaked = _stop(proc, cancel=cancel)
            if leaked is None:
                return None
        except (OSError, NotImplementedError, subprocess.TimeoutExpired) as exc:
            undrained.append(f"{active[proc][0]}: rc={proc.returncode} ({type(exc).__name__})")
            leaked = None
        del active[proc]
        return leaked

    previous = {}
    try:
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, interrupt)
        directory = Path(tempfile.mkdtemp(prefix="sb", dir=_scratch_parent()))
        try:
            while not interrupted and not undrained:
                while len(active) < jobs and not interrupted and not stop_scheduling:
                    item = next(pending, None)
                    if item is None:
                        break
                    index, name = item
                    root = directory / str(index)
                    active[_start(name, root)] = (name, root, time.monotonic())
                if not active:
                    break
                for proc, (name, root, start) in list(active.items()):
                    leaked = drain(proc)
                    if undrained:
                        break
                    if leaked is None:
                        continue
                    print(f"--- {name} ({time.monotonic() - start:.2f} s)", flush=True)
                    with (root / "log").open(encoding="utf-8", errors="replace") as log:
                        shutil.copyfileobj(log, sys.stdout)
                    sys.stdout.flush()
                    if proc.returncode or leaked or not (root / "done").exists():
                        reason = "zlyhanie" if proc.returncode else "neúplný beh"
                        if leaked:
                            reason = "zostal proces"
                        failed.append(f"{name}: rc={proc.returncode} ({reason})")
                        if fail_fast:
                            stop_scheduling = True
                    shutil.rmtree(root)
                if active and not interrupted:
                    time.sleep(0.02)
        finally:
            for proc in list(active):
                drain(proc, cancel=True)
            if undrained:
                raise RuntimeError("Neukončené skupiny, dočasné dáta ponechané: " + ", ".join(undrained))
            shutil.rmtree(directory)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if interrupted:
        raise SystemExit(128 + interrupted)
    if failed:
        print("Zlyhania:", *failed, sep="\n", file=sys.stderr)
        raise SystemExit(1)
    print(f"Počet sád: {len(names)}, limit procesov: {jobs}")
    print("Všetky testy prešli ✅")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", "-j", type=int, choices=_JOBS, default=_DEFAULT_JOBS)
    parser.add_argument("--match", "-k", action="append", metavar="PATTERN",
                        help="cielený výber sád (podreťazec alebo vzor s * ? []); možno opakovať")
    parser.add_argument("--fail-fast", action="store_true",
                        help="po prvom zlyhaní už nezačínať nové sady")
    parser.add_argument("--list", action="store_true", help="vypíše sady bez spustenia")
    args = parser.parse_args()
    if args.list:
        print(*_select(_manifest(), args.match), sep="\n")
    else:
        run(args.jobs, match=args.match, fail_fast=args.fail_fast)


if __name__ == "__main__":
    main()
