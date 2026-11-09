"""Rýchle testy: python -m surebet.tests"""
from .arbitrage import calc_stakes
from .matcher import similarity


def run():
    # Hodnoty zo screenshotov BetBurger bota
    p, s = calc_stakes([2.375, 1.86], 100)
    assert round(p, 2) == 4.31 and s == [43.92, 56.08], (p, s)
    p, s = calc_stakes([2.62, 1.85], 100)
    assert round(p, 2) == 8.43 and s == [41.39, 58.61], (p, s)
    p, s = calc_stakes([2.2, 2.73], 100)
    assert round(p, 2) == 21.83 and s == [55.38, 44.62], (p, s)
    # Zaokrúhlenie vkladov na celé eurá
    p, s = calc_stakes([2.375, 1.86], 100, round_to=1)
    assert s == [44, 56], s
    # Malý zisk: zaokrúhlenie nesmie zmazať garantovaný zisk (inak ostanú centy)
    p, s = calc_stakes([2.03, 1.99], 100, round_to=1)
    assert min(a * b for a, b in zip(s, [2.03, 1.99])) > sum(s), s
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
    from datetime import datetime, timezone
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
    assert [x.market for x in sbs] == ["crossot_home"] and round(sbs[0].profit_pct, 2) == 2.86, sbs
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
    # Tipsport .cz (PulseScore) a .sk (priamo z receivera) sú tá istá stávkovka – nie surebet medzi sebou
    tp = Event("tp", "tennis", "L", "A", "B", t, live=True)
    tp.add_quote("h2h", "home", Quote("TipsportCZ", 2.3))
    tp.add_quote("h2h", "away", Quote("TipsportSK", 2.3))
    assert find_surebets([tp], 100, 1, 30) == []
    # LIVE: kde je potvrdený kurz Tipsport SK, oneskorený Tipsport CZ z PulseScore sa zahodí
    import time
    from .main import _live_filter
    lv = Event("lv", "tennis", "L", "A", "B", t, live=True)
    lv.add_quote("h2h", "home", Quote("TipsportCZ", 2.5, updated=time.time()))
    lv.add_quote("h2h", "home", Quote("TipsportSK", 2.2, updated=time.time()))
    lv.add_quote("h2h", "away", Quote("TipsportCZ", 1.7, updated=time.time()))
    out = _live_filter([lv])
    assert [q.bookmaker for q in out[0].markets["h2h"]["home"]] == ["TipsportSK"], out[0].markets
    assert [q.bookmaker for q in out[0].markets["h2h"]["away"]] == ["TipsportCZ"], out[0].markets
    # Tipsport live parser (LE/LMEG, JSON Patch, verzie) nad zaznamenanými dátami + živý receiver a provider
    from .tipsport_feed.tests import run as run_tipsport_feed
    from .tipsport_feed.tests_live import run as run_tipsport_live
    from .tipsport_feed.tests_prematch import run as run_tipsport_prematch
    from .tipsport_feed.tests_hub import run as run_tipsport_hub
    from .tipsport_feed.tests_capacity import run as run_tipsport_capacity
    from .tipsport_feed.tests_monitor import run as run_tipsport_monitor
    from .tipsport_feed.tests_capacity_report import run as run_tipsport_capacity_report
    from .tipsport_feed.tests_prematch_experiment import run as run_prematch_experiment
    from .tipsport_feed.tests_prematch_export import run as run_prematch_export
    from .tipsport_feed.tests_live_experiment import run as run_live_experiment
    from .tipsport_feed.tests_live_export import run as run_live_export
    from .tipsport_feed.tests_lmjpid_experiment import run as run_lmjpid_experiment
    from .tipsport_feed.tests_lmjpid_stream import run as run_lmjpid_stream
    run_tipsport_feed()
    run_tipsport_live()
    run_tipsport_prematch()
    run_tipsport_hub()
    run_tipsport_capacity()
    run_tipsport_monitor()
    run_tipsport_capacity_report()
    run_prematch_experiment()
    run_prematch_export()
    run_live_experiment()
    run_live_export()
    run_lmjpid_experiment()
    run_lmjpid_stream()
    print("Všetky testy prešli ✅")


if __name__ == "__main__":
    run()
