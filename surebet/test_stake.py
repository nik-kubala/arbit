"""Stake: čítanie skrátených odpovedí zberača, výber turnajov, náklady na prevod a súkromné posielanie."""
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from . import config, main
from .models import Event, Leg, Quote
from .providers import stake

START = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(microsecond=0)
MS = START.timestamp() * 1000


def _fx(m, h="Moldova", a="Kazakhstan"):
    return {"slug": "47005898-moldova-kazakhstan", "start": MS, "h": h, "a": a, "m": m}


SOCCER = [
    [1, "", [[1, 2.45], [2, 2.9], [3, 2.95]]],
    [10, "", [[10, 1.33], [11, 1.47], [9, 1.33]]],
    [11, "", [[4, 1.68], [5, 1.99]]],
    [29, "", [[74, 1.95], [76, 1.71]]],
    [18, "total=1.5", [[12, 1.41], [13, 2.65]]],
    [18, "total=1.75", [[12, 1.53], [13, 2.3]]],       # štvrtinová čiara sa nepoužije
    [16, "hcp=-0.5", [[1714, 2.34], [1715, 1.51]]],
    [16, "hcp=0", [[1714, 1.67], [1715, 2.03]]],      # celá čiara sa nepoužije
    [19, "total=1.5", [[12, 2.6], [13, 1.39]]],
    [60, "", [[1, 3.1], [2, 1.92], [3, 3.6]]],
    [999, "", [[1, 5.0]]],                              # neznámy trh sa zahodí
]


def _cap(sport, path, fx, light=False, ts=None):
    return {"ts": ts or time.time(), "url": "https://stake.com/_api/v1/graphql",
            "data": stake.compact("", {"sport": sport, "path": path, "light": light, "fx": fx})}


def test_soccer_markets():
    ev = stake.parse([_cap("soccer", "international/uefa-nations-league", [_fx(SOCCER)])])[0]
    m = ev.markets
    assert {k: v[0].price for k, v in m["h2h"].items()} == {"home": 2.45, "draw": 2.9, "away": 2.95}
    assert m["dc"]["1X"][0].price == 1.33 and m["dc"]["X2"][0].price == 1.47 and m["dc"]["12"][0].price == 1.33
    assert m["dnb"]["home"][0].price == 1.68 and m["btts"]["no"][0].price == 1.71
    assert "totals_1.5" in m and "totals_1.75" not in m and "ah_-0.5" in m and "ah_0.0" not in m
    assert m["home_totals_1.5"]["over"][0].price == 2.6 and m["1h_h2h"]["draw"][0].price == 1.92
    q = m["h2h"]["home"][0]
    assert q.bookmaker == "Stake" and q.origin == "chrome" and q.link.startswith("https://stake.com/sports/soccer/")
    assert q.ref == "soccer|international/uefa-nations-league|47005898-moldova-kazakhstan"


def test_other_sports_use_ids_not_names():
    hockey = [[406, "", [[4, 1.43], [5, 2.7]]], [1, "", [[1, 1.69], [2, 4.3], [3, 3.8]]],
              [412, "total=5.5", [[12, 2.04], [13, 1.72]]], [412, "total=5", [[12, 1.58], [13, 2.28]]],
              [410, "hcp=-1.5", [[1714, 2.21], [1715, 1.62]]]]
    ev = stake.parse([_cap("ice-hockey", "czech-republic/extraliga", [_fx(hockey, "Trinec", "Liberec")])])[0]
    assert ev.sport == "icehockey" and set(ev.markets) == {"h2h", "h2h_regtime", "totals_5.5", "ah_-1.5"}
    assert ev.markets["h2h"]["away"][0].price == 2.7 and ev.markets["h2h_regtime"]["draw"][0].price == 4.3
    volley = [[186, "", [[4, 1.26], [5, 3.5]]], [314, "total=3.5", [[12, 1.68], [13, 2.07]]],
              [238, "total=173.5", [[12, 1.84], [13, 1.87]]], [188, "hcp=-1.5", [[1714, 1.52], [1715, 2.38]]],
              [202, "setnr=1", [[4, 1.41], [5, 2.7]]], [202, "setnr=2", [[4, 1.5], [5, 2.5]]]]
    ev = stake.parse([_cap("volleyball", "poland/liga-siatkowki", [_fx(volley, "Projekt Warsaw", "Chks Chelm")])])[0]
    assert set(ev.markets) == {"h2h", "sets_totals_3.5", "pts_totals_173.5", "sets_ah_-1.5", "set1_h2h"}
    assert ev.markets["h2h"]["home"][0].price == 1.26      # výber 4 = domáci, hoci sa volá „VERVA Warsaw“
    tennis = [[186, "", [[4, 3.4], [5, 1.27]]], [202, "setnr=1", [[4, 2.85], [5, 1.37]]]]
    ev = stake.parse([_cap("tennis", "challenger/atp-challenger-lima", [_fx(tennis, "Magadan, Alan", "Roncadelli, F")])])[0]
    assert set(ev.markets) == {"h2h", "set1_h2h"}


def test_incomplete_or_bad_markets_dropped():
    bad = [[1, "", [[1, 2.45], [2, 2.9]]], [29, "", [[74, 1.95], [74, 1.7]]], [11, "", [[4, 1.0], [5, 1.99]]]]
    assert stake.parse([_cap("soccer", "a/b", [_fx(bad)])]) == []
    assert stake.compact("", {"sport": "basketball", "path": "a/b", "fx": []}) is None
    assert stake.compact("", {"sport": "soccer", "path": "../../etc", "fx": []}) is None
    assert stake.compact("", "x") is None
    assert stake.safe_body("soccer|a/b|f") == "soccer|a/b|f" and stake.safe_body("a b; rm") is None


def test_targets_only_tournaments_with_slovak_match():
    light = [_cap("soccer", "international/uefa-nations-league", [_fx([])], light=True),
             _cap("soccer", "spain/laliga", [dict(_fx([]), slug="1-a-b", h="Real Madrid", a="Barcelona")], light=True)]
    stake.parse(light)
    sk = Event("t:1", "soccer", "NL", "Moldavsko", "Kazachstan", START)
    sk.add_quote("h2h", "home", Quote("Tipos", 2.5, None, time.time()))
    other = Event("t:2", "soccer", "X", "Aaa", "Bbb", START)
    other.add_quote("h2h", "home", Quote("Tipos", 2.5, None, time.time()))
    assert stake.targets([sk, other]) == ["soccer|international/uefa-nations-league"]
    assert stake.targets([]) == []


def _sb(p_stake, p_other):
    ev = Event("e", "soccer", "L", "A", "B", START)
    legs = [Leg("home", "Stake", p_stake, 50, "l", time.time()), Leg("away", "Tipos", p_other, 50, "l", time.time())]
    return mock.Mock(event=ev, legs=legs, market="h2h", profit_pct=0)


def test_net_profit_haircut():
    sb = _sb(2.2, 2.2)                                   # 1/(1/2.2+1/2.2)=1.1 -> 10 %
    with mock.patch.object(config, "STAKE_FX_COST_PCT", 0.0):
        assert abs(main.stake_net_profit(sb) - 10.0) < 1e-6
    with mock.patch.object(config, "STAKE_FX_COST_PCT", 2.0):
        net = main.stake_net_profit(sb)
        assert 8.8 < net < 9.0                           # náklad 2 % na kurze jednej nohy zníži zisk z 10 na ~8,9 %


def test_private_send_gates_and_sends_only_to_alert_chats():
    sent = []

    class N:
        def __init__(self, tok, cid): self.chat_id = cid; self.calc_button = False
        def send(self, text): sent.append((self.chat_id, text)); return 1

    import tempfile, pathlib
    main._PRIV_SENT.clear(); main._PRIV_NOTIFIERS.clear(); main._PRIV_LOADED[0] = True
    tmpf = pathlib.Path(tempfile.mkdtemp()) / "private_sent.json"
    with mock.patch.object(config, "ALERT_CHAT_IDS", ["111", "222"]), mock.patch.object(config, "TELEGRAM_TOKEN", "1:x"), \
            mock.patch.object(config, "PRIVATE_BOOKS", ["stake"]), mock.patch.object(main, "TelegramNotifier", N), mock.patch.object(main, "PRIV_FILE", tmpf), \
            mock.patch.object(main, "_build_tip", lambda *a, **k: ("tip", None)):
        main._private_send([_sb(2.3, 2.3)], True)                         # live -> nič
        assert not sent
        main._private_send([_sb(2.05, 2.05)], False)                      # zisk po nákladoch pod hranicou -> nič
        assert not sent
        old = _sb(2.3, 2.3)
        old.legs[0].updated = time.time() - 3600                          # starý kurz Stake -> nič
        main._private_send([old], False)
        assert not sent
        main._private_send([_sb(2.3, 2.3)], False)
        assert [c for c, _ in sent] == ["111", "222"]
        main._private_send([_sb(2.3, 2.3)], False)                        # ten istý tip znova -> nič
        assert len(sent) == 2

        # po reštarte servera (prázdna pamäť, súbor ostal) sa ten istý tip znova nepošle
        main._PRIV_SENT.clear(); main._PRIV_LOADED[0] = False
        main._private_send([_sb(2.3, 2.3)], False)
        assert len(sent) == 2
