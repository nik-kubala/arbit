"""Oracle testy migrovaných legacy parserov (WP3.1, plán 11.9 / K1 / D4).

Pred prepnutím parserov na `ingestion.semantics.engine_market` boli ich kľúče spustené nad
minimálnymi SYNTETICKÝMI vstupmi z dokumentovaného formátu každého parsera (docstringy,
príklady v tests.py). V repozitári nie sú žiadne zaznamenané dáta pre tieto zdroje (žiadny
tap/, fixtures, recordings) – zmrznuté kľúče nižšie sú doslovný výstup parserov
2026-11-22 pred migráciou. Po migrácii musí parser na rovnaký vstup vydať rovnaké kľúče.

Schválené odchýlky (K1 scope-mix opravy – každá vymenovaná, nič tiché):
  1. pulsescore handball 2-way bez remízy: dnes h2h, teraz sa počíta do UNMAPPED
     (engine pre hádzanú 2-way OT pravidlo nemá).
  2. pulsescore/oddspapi trhy „vrátane predĺženia“ (perioda FULL_TIME_INCL_OT,
     INCLUDING_OVERTIME; oddspapi `result`): dnes sa miešali s kľúčmi riadneho času
     (h2h/rt_totals/ah/totals bez rozlíšenia). Teraz idú cez Semantics(scope=OVERTIME):
     hokej „do rozhodnutí“ h2h/totals_ ostáva, futbal/hádzaná 3-way a dc bez pravidla
     sa POČÍTAJÚ do UNMAPPED (nemiešajú sa so 90-min kľúčmi).
  3. the_odds_api totals s ne-polovou čiarou (napr. 3.0, K5): dnes totals_3.0 priamo
     (porušenie invariantu .5), teraz sa započíta do UNMAPPED.
  4. the_odds_api h2h s remízou mimo futbalu (hokej/basketbal): dnes „h2h“ (remíza
     pribalená k víťazovi vrátane predĺženia), teraz sa započíta do UNMAPPED.
  5. pulsescore hokej FULL_TIME_INCL_OT/„do rozhodnutí“ totals bez rawName u TipsportCZ:
     dnes rt_totals_ (riadny čas!), teraz totals_ (správny vrátane predĺženia);
     soccer INCL_OT trhy (dnes zamrznuté h2h/totals/ah/dc) a Pinnacle INCL_OT
     (dnes potichu zahodené) sa odvtedy započítavajú. Hokej INCL_OT 1X2 (HEAD h2h_regtime)
     sa započíta.
  6. the_odds_api totals mimo futbalu/hokeja (basketbal body, tenis gamy) a celé čiary
     (aj hokej 6.0): dnes totals_{point} priamo v hocaktorej jednotke, teraz započítané.
  Pozn.: oddspapi 2-way `result` (Money Line) a 1X2 `fulltime` ostávajú h2h/h2h_regtime
  ako doteraz; tipsport hokej „do rozhodnutí“ s rawName si drží totals_/h2h (predĺženie)
  oddelené od rt_totals_ (riadny čas) presne ako dnes.

Spustenie: python -m surebet.tests (alebo python -m surebet.legacy_tests)
"""
from __future__ import annotations

from datetime import datetime, timezone

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)


def _ps_raw(mkts: list[dict]) -> dict:
    """PulseScore event v tvare z docstringu pulsescore.py (leagues/events)."""
    return {"eventId": "1", "home": "A", "away": "B", "league": "L", "live": False,
            "startTime": T0.isoformat(), "markets": mkts}


def _sel(*triples) -> list[dict]:
    """[(canonicalOutcome, line, odds), ...] -> selections."""
    return [{"canonicalOutcome": o, "line": li, "odds": od} for o, li, od in triples]


def _mkt(canon: str, period: str, sels: list[dict], **extra) -> dict:
    m = {"canonicalMarket": canon, "period": period, "selections": sels}
    m.update(extra)
    return m


def _keys(ev) -> list:
    """[(market, sorted(outcomes))] zoradené – stabilné porovnanie."""
    return sorted((k, sorted(v)) for k, v in ev.markets.items()) if ev else []


def _tl_raw(mkts: list[dict], sport: str) -> dict:
    """LIVE event v tvare z docstringu live.py (Tipsport/BookLiveWS rovnaký formát)."""
    return {"eventId": "9", "home": "A", "away": "B", "league": "L", "sport": sport,
            "startTime": T0.isoformat(), "updatedAt": T0.isoformat(),
            "score": {"home": 1, "away": 0}, "matchClock": {"minute": 30}, "markets": mkts}


# ------------------------------------------------------------------ PulseScore (TipsportCZ prematch + extra knihy)

# (názov, šport, book, [markets], zmrznuté [(kľúč, [výsledky])])
PS_FROZEN = [
    ("s_h2h", "soccer", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     [("h2h", ["away", "draw", "home"])]),
    ("s_2way", "soccer", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     []),                        # futbal 2-way (postup/s predĺžením) sa NEmieša s 90-min 1X2
    ("s_totals", "soccer", "TipsportCZ",
     [_mkt("OVER_UNDER", "FULL_TIME", _sel(("OVER", 2.5, 1.9), ("UNDER", 2.5, 1.9)))],
     [("totals_2.5", ["over", "under"])]),
    ("s_ah_own_lines", "soccer", "TipsportCZ",
     [_mkt("ASIAN_HANDICAP", "FULL_TIME", _sel(("HOME", -1.5, 2.8), ("AWAY", 1.5, 1.4)))],
     [("ah_-1.5", ["away", "home"])]),
    ("s_ah_home_view", "soccer", "TipsportCZ",
     [_mkt("ASIAN_HANDICAP", "FULL_TIME", _sel(("HOME", -1.5, 2.8), ("AWAY", -1.5, 1.4)))],
     [("ah_-1.5", ["away", "home"])]),   # obe čiary z pohľadu domácich (BC.Game tvar)
    ("s_ah_orbit_ladder", "soccer", "Orbit (Betfair)",
     [_mkt("ASIAN_HANDICAP", "FULL_TIME", _sel(("HOME", -0.5, 2.26), ("HOME", 0.5, 1.38),
                                               ("AWAY", 0.5, 1.68), ("AWAY", -0.5, 3.1)))],
     [("ah_+0.5", ["away", "home"]), ("ah_-0.5", ["away", "home"])]),   # burza: rebrík, vlastná čiara oboch
    ("s_ah_cloudbet", "soccer", "Cloudbet",
     [_mkt("ASIAN_HANDICAP", "FULL_TIME", _sel(("HOME", -0.5, 1.9), ("AWAY", -0.5, 1.95),
                                               ("HOME", -1.5, 3.0), ("AWAY", -1.5, 1.38)))],
     [("ah_-0.5", ["away", "home"]), ("ah_-1.5", ["away", "home"])]),  # Cloudbet = home-view deklarácia
    ("s_btts", "soccer", "TipsportCZ",
     [_mkt("BOTH_TEAMS_TO_SCORE", "FULL_TIME", _sel(("YES", None, 1.8), ("NO", None, 1.9)), line=1)],
     [("btts", ["no", "yes"])]),
    ("s_dc", "soccer", "TipsportCZ",
     [_mkt("DOUBLE_CHANCE", "FULL_TIME", _sel(("HOME_DRAW", None, 1.3), ("DRAW_AWAY", None, 1.4),
                                              ("HOME_AWAY", None, 1.2)))],
     [("dc", ["12", "1X", "X2"])]),
    ("s_1h_h2h", "soccer", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FIRST_HALF", _sel(("HOME", None, 2.5), ("DRAW", None, 2.1), ("AWAY", None, 3.3)))],
     [("1h_h2h", ["away", "draw", "home"])]),
    ("s_1h_tot", "soccer", "TipsportCZ",
     [_mkt("OVER_UNDER", "FIRST_HALF", _sel(("OVER", 1.5, 2.0), ("UNDER", 1.5, 1.7)))],
     [("1h_totals_1.5", ["over", "under"])]),
    ("h_rt_1x2", "icehockey", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     [("h2h_regtime", ["away", "draw", "home"])]),
    ("h_ot_2way", "icehockey", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)),
           rawName="Výsledek do rozhodnutí")],
     [("h2h", ["away", "home"])]),    # „do rozhodnutí“ = vrátane predĺženia a nájazdov
    ("h_tips_rt_totals", "icehockey", "TipsportCZ",
     [_mkt("OVER_UNDER", "FULL_TIME", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)))],
     [("rt_totals_5.5", ["over", "under"])]),   # Tipsport bez „do rozhodnutí“ = riadny čas (60 min)
    ("h_pin_2way", "icehockey", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     [("h2h", ["away", "home"])]),
    ("h_pin_ot_totals", "icehockey", "Pinnacle (PS3838)",
     [_mkt("OVER_UNDER", "FULL_TIME", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)),
           rawName="Počet gólů do rozhodnutí")],
     [("totals_5.5", ["over", "under"])]),
    ("h_pin_totals_plain", "icehockey", "Pinnacle (PS3838)",
     [_mkt("OVER_UNDER", "FULL_TIME", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)))],
     []),                # hokejový total bez označenia rozsahu = neznámy scope -> UNMAPPED (K1)
    ("h_tips_2way", "icehockey", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     []),                # Tipsport hokej 2-way bez „do rozhodnutí“ sa NEvydá (10. 11. fix v tests.py)
    ("t_2way", "tennis", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     [("h2h", ["away", "home"])]),
    ("b_3way", "basketball", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     [("h2h_regtime", ["away", "draw", "home"])]),
    ("hh_2way", "handball", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     []),                # K1 oprava č. 1: dnes h2h, teraz sa počíta (engine pre hádzanú 2-way OT nemá)
    ("pin_esports", "esports", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     [("h2h", ["away", "home"])]),
    ("pin_soccer_2way", "soccer", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
     []),                # dvojcestný futbal bez remízy sa NEmieša s 1X2 po 90 min
    # periody „vrátane predĺženia“ (K1 č. 2/5): dnes zamrznuté kľúče z HEAD hore –
    # s_incl_ot_* boli pred migráciou ZMESENÉ s 90-min kľúčmi (h2h/totals/ah/dc),
    # teraz sa započítajú; hokej INCL_OT totals TipsportCZ bol CHYBNE rt_totals_, teraz totals_.
    ("s_incl_ot_1x2", "soccer", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME_INCL_OT", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     []),                # HEAD: h2h; incl-OT 1X2 sa nemieša s 90-min
    ("s_incl_ot_totals", "soccer", "TipsportCZ",
     [_mkt("OVER_UNDER", "INCLUDING_OVERTIME", _sel(("OVER", 2.5, 1.9), ("UNDER", 2.5, 1.9)))],
     []),                # HEAD: totals_2.5; 90-min trh s predĺžením sa nemieša
    ("s_incl_ot_ah", "soccer", "TipsportCZ",
     [_mkt("ASIAN_HANDICAP", "FULL_TIME_INCL_OT", _sel(("HOME", -1.5, 2.8), ("AWAY", 1.5, 1.4)))],
     []),                # HEAD: ah_-1.5; handicap vrátane predĺženia sa nemieša
    ("s_incl_ot_dc", "soccer", "TipsportCZ",
     [_mkt("DOUBLE_CHANCE", "FULL_TIME_INCL_OT", _sel(("HOME_DRAW", None, 1.3), ("DRAW_AWAY", None, 1.4),
                                                       ("HOME_AWAY", None, 1.2)))],
     []),                # HEAD: dc
    ("h_incl_ot_totals_tips", "icehockey", "TipsportCZ",
     [_mkt("OVER_UNDER", "FULL_TIME_INCL_OT", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)))],
     [("totals_5.5", ["over", "under"])]),   # K1 č. 5: HEAD rt_totals_5.5 (zlý scope), teraz totals_ (OT)
    ("h_incl_ot_totals_pin", "icehockey", "Pinnacle (PS3838)",
     [_mkt("OVER_UNDER", "FULL_TIME_INCL_OT", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)))],
     []),                # HEAD: potichu zahodené; teraz započítané
    ("h_incl_ot_1x2_tips", "icehockey", "TipsportCZ",
     [_mkt("MATCH_RESULT", "FULL_TIME_INCL_OT", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     []),                # K1: HEAD h2h_regtime (riadny čas) incl-OT 1X2; engine 3-way+OT nemá -> započíta sa
    ("h_incl_ot_1x2_pin", "icehockey", "Pinnacle (PS3838)",
     [_mkt("MATCH_RESULT", "FULL_TIME_INCL_OT", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
     []),                # K1: HEAD h2h_regtime; teraz započítané
]


def test_pulsescore_tipscz_and_extra_books() -> None:
    from .providers.pulsescore import PulseScoreTipsport as PT
    for name, sport, book, mkts, want in PS_FROZEN:
        ev = PT._parse(_ps_raw(mkts), sport, book, "ps-test")
        got = _keys(ev)
        assert got == want, f"{name}: {got} != {want}"


def test_sk_books_unchanged() -> None:
    """FortunaSK/DOXXbet/Niké (retirement/unknown, mimo migrácie) volajú spoločný parser
    s presmerovaním športu – ich kľúče musia ostať nezmenené. Hokej: REGULAR_TIME = 60 min
    (docstring fortuna_pulsescore.py), trojcestný výsledok."""
    from .providers.fortuna_pulsescore import parse_fortuna
    got = _keys(parse_fortuna(_ps_raw([
        _mkt("MATCH_RESULT", "REGULAR_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4))),
        _mkt("OVER_UNDER", "REGULAR_TIME", _sel(("OVER", 5.5, 1.9), ("UNDER", 5.5, 1.9)))]), "icehockey"))
    assert got == [("h2h_regtime", ["away", "draw", "home"]), ("rt_totals_5.5", ["over", "under"])], got


# ------------------------------------------------------------------ Stake (Betradar šablóny)
# (názov, šport, tpl, spec, outs, zmrznuté (kľúč, [výsledky]) alebo None)
STAKE_FROZEN = [
    ("soccer_h2h", "soccer", 1, "", [[1, 2.9], [2, 3.2], [3, 3.4]], ("h2h", ["away", "draw", "home"])),
    ("soccer_1h", "soccer", 60, "", [[1, 2.9], [2, 3.2], [3, 3.4]], ("1h_h2h", ["away", "draw", "home"])),
    ("soccer_dc", "soccer", 10, "", [[9, 1.3], [10, 1.4], [11, 1.2]], ("dc", ["12", "1X", "X2"])),
    ("soccer_dnb", "soccer", 11, "", [[4, 1.9], [5, 1.9]], ("dnb", ["away", "home"])),
    ("soccer_btts", "soccer", 29, "", [[74, 1.8], [76, 1.9]], ("btts", ["no", "yes"])),
    ("soccer_totals", "soccer", 18, "total=2.5", [[12, 1.9], [13, 1.9]], ("totals_2.5", ["over", "under"])),
    ("soccer_1h_totals", "soccer", 68, "total=1.5", [[12, 2.0], [13, 1.7]], ("1h_totals_1.5", ["over", "under"])),
    ("soccer_home_totals", "soccer", 19, "total=1.5", [[12, 2.0], [13, 1.7]], ("home_totals_1.5", ["over", "under"])),
    ("soccer_away_totals", "soccer", 20, "total=1.5", [[12, 2.0], [13, 1.7]], ("away_totals_1.5", ["over", "under"])),
    ("soccer_ah", "soccer", 16, "hcp=-1.5", [[1714, 2.8], [1715, 1.4]], ("ah_-1.5", ["away", "home"])),
    ("hockey_ml", "icehockey", 406, "", [[4, 1.9], [5, 1.9]], ("h2h", ["away", "home"])),
    ("hockey_1x2", "icehockey", 1, "", [[1, 2.9], [2, 3.2], [3, 3.4]], ("h2h_regtime", ["away", "draw", "home"])),
    ("hockey_totals", "icehockey", 412, "total=5.5", [[12, 1.9], [13, 1.9]], ("totals_5.5", ["over", "under"])),
    ("hockey_ah", "icehockey", 410, "hcp=-1.5", [[1714, 2.8], [1715, 1.4]], ("ah_-1.5", ["away", "home"])),
    ("tennis_h2h", "tennis", 186, "", [[4, 1.9], [5, 1.9]], ("h2h", ["away", "home"])),
    ("tennis_set1", "tennis", 202, "setnr=1", [[4, 1.9], [5, 1.9]], ("set1_h2h", ["away", "home"])),
    ("volley_sets_totals", "volleyball", 314, "total=3.5", [[12, 1.9], [13, 1.9]],
     ("sets_totals_3.5", ["over", "under"])),
    ("volley_sets_ah", "volleyball", 188, "hcp=-1.5", [[1714, 2.8], [1715, 1.4]],
     ("sets_ah_-1.5", ["away", "home"])),
    ("volley_pts", "volleyball", 238, "total=180.5", [[12, 1.9], [13, 1.9]],
     ("pts_totals_180.5", ["over", "under"])),
    # celá čiara: kľúč áno, počíta sa však len cez páry čiar s istou výhrou (arbitrage._line_pairs)
    ("soccer_ah_integer_line", "soccer", 16, "hcp=-2", [[1714, 2.8], [1715, 1.4]], ("ah_-2.0", ["away", "home"])),
    ("tennis_202_set2", "tennis", 202, "setnr=2", [[4, 1.9], [5, 1.9]], None),              # len 1. set
]


def test_stake() -> None:
    from .providers.stake import market_of
    for name, sport, tpl, spec, outs, want in STAKE_FROZEN:
        r = market_of(sport, tpl, spec, outs)
        got = None if not r else (r[0], sorted(r[1]))
        assert got == want, f"{name}: {got} != {want}"


# ------------------------------------------------------------------ OddsPapi

def _oddspapi(markets: dict):
    op = __import__("surebet.providers.oddspapi", fromlist=["OddsPapi"]).OddsPapi("k", [1], ["bet365"])
    op.cache = {"sports": {}, "participants": {}, "markets": markets}
    return op


# (názov, definícia trhu z /markets, šport, zmrznutý kľúč alebo None)
ODDSPAPI_FROZEN = [
    ("fulltime_3w", {"type": "1x2", "period": "fulltime", "handicap": None,
                     "outcomes": {"10": "1", "11": "x", "12": "2"}}, "soccer", "h2h"),
    ("fulltime_3w_basket", {"type": "1x2", "period": "fulltime", "handicap": None,
                            "outcomes": {"10": "1", "11": "x", "12": "2"}}, "basketball", "h2h_regtime"),
    ("fulltime_2w_tennis", {"type": "1x2", "period": "fulltime", "handicap": None,
                            "outcomes": {"10": "1", "12": "2"}}, "tennis", "h2h"),
    ("result_3w", {"type": "1x2", "period": "result", "handicap": None,
                   "outcomes": {"10": "1", "11": "x", "12": "2"}}, "basketball", None),  # K1: 3-way + result
    ("result_2w", {"type": "1x2", "period": "result", "handicap": None,
                   "outcomes": {"10": "1", "12": "2"}}, "basketball", "h2h"),
    ("soccer_result_3w", {"type": "1x2", "period": "result", "handicap": None,
                          "outcomes": {"10": "1", "11": "x", "12": "2"}}, "soccer", None),  # K1 oprava č. 2
    ("soccer_totals", {"type": "totals", "period": "fulltime", "handicap": 2.5,
                       "outcomes": {"10": "over", "11": "under"}}, "soccer", "totals_2.5"),
    ("soccer_ah", {"type": "spreads", "period": "fulltime", "handicap": -1.5,
                   "outcomes": {"10": "1", "11": "2"}}, "soccer", "ah_-1.5"),
    ("basket_totals", {"type": "totals", "period": "fulltime", "handicap": 155.5,
                       "outcomes": {"10": "over", "11": "under"}}, "basketball", None),
]


def test_oddspapi() -> None:
    op = _oddspapi({name: m for name, m, _s, _k in ODDSPAPI_FROZEN})
    for name, m, sport, want in ODDSPAPI_FROZEN:
        got = op._market_key(name, sport)
        assert got == want, f"{name}: {got} != {want}"


# ------------------------------------------------------------------ Polymarket

def test_polymarket() -> None:
    from .providers.polymarket import Polymarket
    g = {"home": "Everton FC", "away": "Coventry City FC"}

    def leg(m):
        r = Polymarket._leg(m, g)
        return None if not r else [tuple(x) for x in r[2:]]

    assert leg({"sportsMarketType": "moneyline", "question": "Will Everton FC win on 2026-11-06?",
                "clobTokenIds": '["1","2"]', "outcomes": '["Yes","No"]'}) \
        == [("h2h", "home"), ("dc", "X2")]
    assert leg({"sportsMarketType": "moneyline", "question": "Will Coventry City FC win on 2026-11-06?",
                "clobTokenIds": '["1","2"]', "outcomes": '["Yes","No"]'}) \
        == [("h2h", "away"), ("dc", "1X")]
    assert leg({"sportsMarketType": "moneyline", "question": "Will the match end in a draw?",
                "clobTokenIds": '["1","2"]', "outcomes": '["Yes","No"]'}) \
        == [("h2h", "draw"), ("dc", "12")]
    assert leg({"sportsMarketType": "totals", "line": 2.5, "clobTokenIds": '["1","2"]',
                "outcomes": '["Over","Under"]'}) == [("totals_2.5", "over"), ("totals_2.5", "under")]
    assert leg({"sportsMarketType": "both_teams_to_score", "clobTokenIds": '["1","2"]',
                "outcomes": '["Yes","No"]'}) == [("btts", "yes"), ("btts", "no")]
    assert leg({"sportsMarketType": "spreads", "line": -1.5, "clobTokenIds": '["1","2"]',
                "outcomes": '["Everton FC","Coventry City FC"]'}) \
        == [("ah_-1.5", "home"), ("ah_-1.5", "away")]
    assert leg({"sportsMarketType": "spreads", "line": -1.5, "clobTokenIds": '["1","2"]',
                "outcomes": '["Coventry City FC","Everton FC"]'}) \
        == [("ah_+1.5", "away"), ("ah_+1.5", "home")]


# ------------------------------------------------------------------ The Odds API

def test_the_odds_api() -> None:
    from .providers.the_odds_api import TheOddsAPI
    raw = {"id": "e1", "sport_key": "soccer_epl", "commence_time": "2030-01-01T18:00:00Z",
           "home_team": "A", "away_team": "B", "sport_title": "EPL",
           "bookmakers": [{"key": "pinnacle", "title": "Pinnacle", "markets": [
               {"key": "h2h", "outcomes": [{"name": "A", "price": 2.9}, {"name": "draw", "price": 3.3},
                                           {"name": "B", "price": 3.4}]},
               {"key": "totals", "outcomes": [{"name": "over", "price": 1.9, "point": 2.5},
                                             {"name": "under", "price": 1.9, "point": 2.5},
                                             {"name": "over", "price": 1.7, "point": 3.0}]}]}]}
    got = _keys(TheOddsAPI._parse(raw))
    # totals_3.0 (celá čiara) má vlastný kľúč, sama sa nepočíta (len páry čiar); predtým UNMAPPED (K5)
    assert got == [("h2h", ["away", "draw", "home"]), ("totals_2.5", ["over", "under"]),
                   ("totals_3.0", ["over"])], got

    def _toa(sport_key: str, markets: list) -> list:
        return _keys(TheOddsAPI._parse({"id": "e1", "sport_key": sport_key,
                                        "commence_time": "2030-01-01T18:00:00Z",
                                        "home_team": "A", "away_team": "B", "sport_title": "L",
                                        "bookmakers": [{"key": "p", "title": "P", "markets": markets}]}))

    two = [{"name": "A", "price": 1.9}, {"name": "B", "price": 1.8}]
    draw3 = [{"name": "A", "price": 2.9}, {"name": "draw", "price": 3.2}, {"name": "B", "price": 3.4}]
    # mimo futbalu: dvojcestný víťaz = h2h (hokej/basketbal vrátane predĺženia, tenis bez rozsahu)
    assert _toa("icehockey_nhl", [{"key": "h2h", "outcomes": two}]) == [("h2h", ["away", "home"])]
    assert _toa("basketball_nba", [{"key": "h2h", "outcomes": two}]) == [("h2h", ["away", "home"])]
    assert _toa("tennis_atp", [{"key": "h2h", "outcomes": two}]) == [("h2h", ["away", "home"])]
    # hokej totals = góly vrátane predĺženia (totals_); HEAD totoľa tiež (rovnaký kľúč)
    assert _toa("icehockey_nhl", [{"key": "totals", "outcomes": [
        {"name": "over", "price": 1.9, "point": 5.5}, {"name": "under", "price": 1.9, "point": 5.5}]}]) \
        == [("totals_5.5", ["over", "under"])]
    # K1 č. 6: HEAD písal totals_{point} pre hocaktorý šport/jednotku (basketbal body 155.5,
    # tenis gamy 22.5) – engine také významy nemá, teraz sa započítajú (žiadne miešanie gólov)
    assert _toa("basketball_nba", [{"key": "totals", "outcomes": [
        {"name": "over", "price": 1.9, "point": 155.5}, {"name": "under", "price": 1.9, "point": 155.5}]}]) == []
    assert _toa("tennis_atp", [{"key": "totals", "outcomes": [
        {"name": "over", "price": 1.9, "point": 22.5}, {"name": "under", "price": 1.9, "point": 22.5}]}]) == []
    # celá čiara (6.0) aj na hokeji: vlastný kľúč totals_6.0, počíta sa len cez páry čiar
    assert _toa("icehockey_nhl", [{"key": "totals", "outcomes": [
        {"name": "over", "price": 1.9, "point": 6.0}, {"name": "under", "price": 1.9, "point": 6.0}]}]) \
        == [("totals_6.0", ["over", "under"])]
    # hádzaná: rozsah (predĺženie?) a jednotka The Odds API totals neoverené -> UNMAPPED
    assert _toa("handball_germany_bundesliga", [{"key": "totals", "outcomes": [
        {"name": "over", "price": 1.9, "point": 55.5}, {"name": "under", "price": 1.9, "point": 55.5}]}]) == []
    # K1 oprava č. 4: remíza mimo futbalu v h2h – dnes „h2h“, teraz UNMAPPED
    assert _toa("icehockey_nhl", [{"key": "h2h", "outcomes": draw3}]) == []
    assert _toa("basketball_nba", [{"key": "h2h", "outcomes": draw3}]) == []


# ------------------------------------------------------------------ LIVE_BOOKS (BookLiveWS)

def test_book_live() -> None:
    from .providers.live import parse_live_book
    cases = [
        ("soccer_h2h_dc", "soccer", [
            _mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4))),
            _mkt("DOUBLE_CHANCE", "FULL_TIME", _sel(("HOME_DRAW", None, 1.3), ("DRAW_AWAY", None, 1.4),
                                                     ("HOME_AWAY", None, 1.2)))],
         [("dc", ["12", "1X", "X2"]), ("h2h", ["away", "draw", "home"])]),
        ("soccer_2way", "soccer",
         [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))], []),
        ("tennis_2way", "tennis",
         [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
         [("h2h", ["away", "home"])]),
        ("basket_2way", "basketball",
         [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))],
         [("h2h", ["away", "home"])]),
        ("basket_3way", "basketball",
         [_mkt("MATCH_RESULT", "FULL_TIME", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
         []),                # 3-cestné mimo futbalu v LIVE sa len počíta (parita s původním parserem)
        ("soccer_period", "soccer",
         [_mkt("MATCH_RESULT", "FIRST_PERIOD", _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))],
         []),
    ]
    for name, sport, mkts, want in cases:
        ev = parse_live_book(_tl_raw(mkts, sport), sport, "Pinnacle (PS3838)", "test")
        got = _keys(ev)
        assert got == want, f"{name}: {got} != {want}"
    # TipsportLive/TipsportLiveWS (klasifikácia „unknown“) ostáva na pôvodnom parseri
    from .providers.live import TipsportLive
    ev = TipsportLive._parse(_tl_raw(cases[0][2], "soccer"), "soccer")
    assert _keys(ev) == [("dc", ["12", "1X", "X2"]), ("h2h", ["away", "draw", "home"])], _keys(ev)


# ------------------------------------------------------------------ počítadlá UNMAPPED (WP3.1/K6)

def test_unmapped_counters() -> None:
    """Neporovnávané významy sa POČÍTAJÚ a nesmú sa vydať – nič nezmizne bez stopy."""
    import surebet.providers.pulsescore as ps
    import surebet.providers.stake as st
    import surebet.providers.the_odds_api as toa
    import surebet.providers.oddspapi as oa
    import surebet.providers.live as lv
    ps_before = sum(ps.UNMAPPED.values())
    st_before = sum(st.UNMAPPED.values())
    # handball 2-way (K1 č. 1) skončí v UNMAPPED, nie v trhoch
    ev = ps.PulseScoreTipsport._parse(_ps_raw([_mkt("MATCH_RESULT", "FULL_TIME",
                                                     _sel(("HOME", None, 1.9), ("AWAY", None, 1.8)))]),
                                      "handball", "Pinnacle (PS3838)", "ps-test")
    assert ev is None and sum(ps.UNMAPPED.values()) == ps_before + 1, dict(ps.UNMAPPED)
    # Stake: šablóna mimo zoznamu (2. set tenisu) sa započíta
    assert st.market_of("tennis", 202, "setnr=2", [[4, 1.9], [5, 1.9]]) is None \
        and sum(st.UNMAPPED.values()) == st_before + 1, dict(st.UNMAPPED)
    # The Odds API: totals mimo futbalu/hokeja (neoverený rozsah) sa započíta
    raw = {"id": "e2", "sport_key": "basketball_nba", "commence_time": "2030-01-01T18:00:00Z",
           "home_team": "A", "away_team": "B", "sport_title": "NBA",
           "bookmakers": [{"key": "p", "title": "P", "markets": [
               {"key": "totals", "outcomes": [{"name": "over", "price": 1.9, "point": 155.5}]}]}]}
    toa_before = sum(toa.UNMAPPED.values())
    TheOddsAPI = toa.TheOddsAPI
    assert not TheOddsAPI._parse(raw).markets and sum(toa.UNMAPPED.values()) == toa_before + 1, dict(toa.UNMAPPED)
    # OddsPapi: futbal `result` 1X2 (K1 č. 2) sa započíta
    op = _oddspapi({"m1": {"type": "1x2", "period": "result", "handicap": None,
                           "outcomes": {"10": "1", "11": "x", "12": "2"}}})
    oa_before = sum(oa.OddsPapi.UNMAPPED.values())
    assert op._market_key("m1", "soccer") is None and sum(oa.OddsPapi.UNMAPPED.values()) == oa_before + 1
    # LIVE: basketbal 3-cestný len v počítadle
    lv_before = sum(lv.BOOK_UNMAPPED.values())
    raw = _tl_raw([_mkt("MATCH_RESULT", "FULL_TIME",
                        _sel(("HOME", None, 2.9), ("DRAW", None, 3.2), ("AWAY", None, 3.4)))], "basketball")
    ev = lv.parse_live_book(raw, "basketball", "Pinnacle (PS3838)", "test")
    assert ev is None and sum(lv.BOOK_UNMAPPED.values()) == lv_before + 1, dict(lv.BOOK_UNMAPPED)
    # polymarket: neplatná čiara spreadu (nie násobok 0.25) sa započíta; celé čiary už majú kľúč
    import surebet.providers.polymarket as pm
    pm_before = sum(pm.Polymarket.UNMAPPED.values())
    leg = pm.Polymarket._leg({"sportsMarketType": "spreads", "line": -2.1, "question": "Spread: A (-2.1)",
                              "clobTokenIds": '["1","2"]', "outcomes": '["A","B"]'},
                             {"home": "A", "away": "B"})
    assert leg is None and sum(pm.Polymarket.UNMAPPED.values()) == pm_before + 1, dict(pm.Polymarket.UNMAPPED)


def run() -> None:
    test_pulsescore_tipscz_and_extra_books()
    test_sk_books_unchanged()
    test_stake()
    test_oddspapi()
    test_polymarket()
    test_the_odds_api()
    test_book_live()
    test_unmapped_counters()
    print("legacy_tests: OK")


if __name__ == "__main__":
    run()
