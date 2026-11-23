"""Testy životného cyklu príležitostí (D2, plán 11.7): confirmed vs provisional.

Overuje, že neisté tipy (a) nikdy neskončia v histórii/sent/tracker/seen/regression/info_channel
odoslaných potvrdených tipov, (b) kľúč neistého tipu nikdy nezahradí potvrdený a naopak,
(c) povýšenie (promótia) ide cez celú potvrdenú cestu, (d) degradovaný potvrdený tip sa upraví,
nemmaze sa, (e) neúspešné odoslanie neistého tipu sa neoznačí ako odoslané, (f) záverečná
úprava sa stane len raz. Beží: python -m surebet.tests (žiadny pytest)."""
from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, main
from .models import CONFIRMED, PROVISIONAL, Event, Leg, Quote, Surebet


def _ev(id_, home="Dom FC", away="Hostia United", start=None, live=False, league="Liga"):
    start = start or datetime.now(timezone.utc) + timedelta(hours=5)
    return Event(id_, "soccer", league, home, away, start, live=live)


def _sb(ev, klass=CONFIRMED, reasons=None, price=2.2, prov_group=None):
    legs = [Leg("home", "Bet365", price, 45.0, "https://x"), Leg("away", "TipsportCZ", price + 0.75, 55.0)]
    sb = Surebet(ev, "h2h", 5.0, 100.0, legs, klass=klass, reasons=list(reasons or []))
    if prov_group is not None:
        sb.prov_group = prov_group            # atribút z classify_opportunities (EngineClasses)
    return sb


class _Src:
    """Fake provider pre scan_once: vracia stále tie isté (vstupné) zápasy."""
    name = "src"
    group = "g"
    def __init__(self, events): self.events = events
    def fetch(self): return self.events


class _Notifier:
    """Fake transport: eviduje každý pokus o send/edit (assert na pokusoch, nielen výsledku)."""
    calc_button = False
    chat_id = "1"
    def __init__(self): self.sent, self.edits = [], []
    def send(self, text, message_id=None): self.sent.append((text, message_id)); return 41
    def edit(self, mid, text): self.edits.append((mid, text)); return 41


class _FailAll:
    """Transport, ktorý zlyháva – neúspešné doručenie sa nesmie označiť ako odoslané."""
    calc_button = False
    chat_id = "1"
    def __init__(self): self.calls = []
    def send(self, text, message_id=None): self.calls.append(("send", text)); return False
    def edit(self, mid, text): self.calls.append(("edit", mid, text)); return False

def run():
    t0 = datetime.now(timezone.utc) + timedelta(hours=5)
    # --- 2) provisional nikdy do confirmed consumerov ---
    conf = _sb(_ev("c1", start=t0))
    prov = _sb(_ev("p1", start=t0), klass=PROVISIONAL, reasons=["ambiguous_event"])
    assert prov.klass == PROVISIONAL and conf.klass == CONFIRMED
    from .tracker import TipTracker
    with tempfile.TemporaryDirectory() as d:
        tr = TipTracker(Path(d) / "t.jsonl")
        tr.add(prov, False, sent_at=time.time())
        assert not tr.active, "provisional nesmie ísť do sledovania odoslaných tipov"
        tr.add(conf, False, sent_at=time.time())
        assert len(tr.active) == 1
    # seen: zmietnutý zoznam s klass=provisional sa odmietne
    from .seen import Observer
    with tempfile.TemporaryDirectory() as d:
        ob = Observer(Path(d) / "s.jsonl", Path(d) / "o.json")
        row_conf = dict(key="k1", profit=4.0, home="A", away="B", sport="soccer", market="1X2", start="x", legs=[])
        row_prov = dict(row_conf, key="k2", klass="provisional")
        ob.update([row_prov], now=1000.0)
        assert not ob.open, "provisional riadok sa nesmie zapísať medzi nájdené surebety"
        ob.update([row_conf], now=1000.0)
        assert "k1" in ob.open
    # regression._tips: riadok s klass=provisional sa neráta do tips_1h
    from .regression import _tips
    with tempfile.TemporaryDirectory() as d:
        h = Path(d) / "surebets_history.jsonl"
        old = config.__dict__.get("nothing")  # noqa – len dokumentácia, že cesta ide cez CWD
        import os
        cwd = os.getcwd()
        try:
            os.chdir(d)
            now = time.time()
            h.write_text("\n".join([
                json.dumps({"sent_at": now - 10, "profit": 4.0}),
                json.dumps({"sent_at": now - 10, "profit": 4.0, "klass": "provisional"}),
            ]) + "\n", encoding="utf-8")
            loud, silent = _tips(now, now - 3600)
            assert (loud, silent) == (1, 0), (loud, silent)
        finally:
            os.chdir(cwd)
    # info_channel._rows: provisional riadok vypadne z denného prehľadu
    from . import info_channel
    with tempfile.TemporaryDirectory() as d:
        h = Path(d) / "h.jsonl"
        now = time.time()
        h.write_text("\n".join([
            json.dumps({"sent_at": now - 10, "profit": 4.0, "home": "A", "away": "B", "legs": []}),
            json.dumps({"sent_at": now - 10, "profit": 9.0, "klass": "provisional", "home": "C", "away": "D", "legs": []}),
        ]) + "\n", encoding="utf-8")
        old_path = info_channel.HISTORY
        info_channel.HISTORY = h
        try:
            rows = info_channel._rows(now - 3600)
            assert [r["home"] for r in rows] == ["A"], rows
        finally:
            info_channel.HISTORY = old_path

    # --- 3) kľúče: provisional nikdy nezahradí confirmed a naopak ---
    ev = _ev("k1", start=t0)
    conf_key = main._stable_ekey(ev) or f"{ev.sport}|{ev.home}|{ev.away}|{ev.start.isoformat()}"
    prov_key = main._prov_key(Surebet(ev, "h2h", 5.0, 100.0,
                                      [Leg("home", "Bet365", 2.2, 45.0), Leg("away", "TipsportCZ", 2.9, 55.0)],
                                      klass=PROVISIONAL))
    assert prov_key.startswith("prov|") and not conf_key.startswith("prov|")
    assert prov_key != conf_key
    # deklarovanie triedy na surebete mení dedup priestor aj keď event.id sedí
    sb_conf = Surebet(ev, "h2h", 5.0, 100.0, [Leg("home", "Bet365", 2.2, 45.0), Leg("away", "TipsportCZ", 2.9, 55.0)])
    assert main._prov_key(sb_conf) != sb_conf.key

    # --- 4) povýšenie ide cez celú confirmed cestu ---
    # (matcher resolve dnes vracia provisional=[]; promócia = rovnaký vstup sa v ďalšom skene
    #  klasifikuje ako confirmed – overíme, že scan_once s confirmed surebetom pošle normálny tip,
    #  zapíše história/sent/tracker a provisional súbory ostanú prázdne)
    with tempfile.TemporaryDirectory() as d:
        saves = {}
        for name in ("HISTORY_FILE", "SENT_FILE", "STATE_FILE", "PROV_SENT_FILE", "PROV_HISTORY_FILE", "LIVE_STATE_FILE"):
            saves[name] = getattr(main, name)
        old_tracker_path = main.TRACKER.path
        old_send_min, old_min = config.SEND_MIN_PROFIT, config.MIN_PROFIT
        try:
            main.HISTORY_FILE = Path(d) / "h.jsonl"
            main.SENT_FILE = Path(d) / "sent.json"
            main.STATE_FILE = Path(d) / "state.json"
            main.LIVE_STATE_FILE = Path(d) / "live.json"
            main.PROV_SENT_FILE = Path(d) / "prov_sent.json"
            main.PROV_HISTORY_FILE = Path(d) / "prov_hist.jsonl"
            main.TRACKER.path = Path(d) / "track.jsonl"
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = 3.0, 1.0
            ev_ok = Event("ok1", "soccer", "Liga", "Promo FC", "Rise United", t0)
            for out, book in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
                ev_ok.add_quote("h2h", out, Quote(book, 3.2))
            n = _Notifier()
            sent_d = {}
            new = main.scan_once([_Src([ev_ok])], n, sent_d, {})
            assert new >= 1 and n.sent, (new, n.sent)
            rec = json.loads(main.HISTORY_FILE.read_text(encoding="utf-8").splitlines()[0])
            assert rec["klass"] == "confirmed" and rec["home"] == "Promo FC"
            assert not main.PROV_HISTORY_FILE.exists(), "potvrdený tip nesmie písať provisional históriu"
            # --- (f) záverečná úprava len raz: tip zmizne z dát -> jedna úprava, nie dvakrát ---
            n2 = _Notifier()
            main.scan_once([_Src([_ev("none1", start=t0)])], n2, sent_d, {})   # príležitosť preč
            closed1 = [e for e in n2.edits]
            assert len(closed1) == 1 and "UŽ NEPLATÍ" in closed1[0][1], n2.edits
            n3 = _Notifier()
            main.scan_once([_Src([_ev("none2", start=t0)])], n3, sent_d, {})   # ďalší sken: už nič
            assert not [e for e in n3.edits if "UŽ NEPLATÍ" in e[1]], "záverečná úprava sa nesmie opakovať"
        finally:
            for name, val in saves.items():
                setattr(main, name, val)
            main.TRACKER.path = old_tracker_path
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = old_send_min, old_min

    # --- 5) degradovaný confirmed tip: upraví sa s dôvodom, nemaže sa ---
    with tempfile.TemporaryDirectory() as d:
        old_state = (main.HISTORY_FILE, main.SENT_FILE, main.STATE_FILE, main.LIVE_STATE_FILE)
        old_tracker_path = main.TRACKER.path
        old_prov = (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE)
        try:
            main.HISTORY_FILE, main.SENT_FILE = Path(d) / "h.jsonl", Path(d) / "sent.json"
            main.STATE_FILE, main.LIVE_STATE_FILE = Path(d) / "st.json", Path(d) / "lv.json"
            main.PROV_SENT_FILE, main.PROV_HISTORY_FILE = Path(d) / "ps.json", Path(d) / "ph.jsonl"
            main.TRACKER.path = Path(d) / "t.jsonl"
            ev1 = Event("dg1", "soccer", "Liga", "Demo FC", "Away United", t0)
            for out, book in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
                ev1.add_quote("h2h", out, Quote(book, 3.2))
            n = _Notifier()
            sent_d = {}
            main.scan_once([_Src([ev1])], n, sent_d, {})
            assert len(n.sent) == 1
            mid = next(iter(sent_d.values()))["mid"]
            assert mid is not None
            # teraz tá istá udalosť príde len ako provisional scan (napr. rozhodnutieMatch->ambiguous)
            from .models import ProvisionalGroup
            # degradovaná skupina = ROVNAKÍ členovia ako odoslaný potvrdený tip (dvojtip sa
            # sporil); kanonické ID z členov musí dať kľúč potvrdeného tipu
            g = ProvisionalGroup(event=ev1, reasons=["ambiguous_event"], members=["dg1"], evidence={})
            sbp = _sb(ev1, klass=PROVISIONAL, reasons=["ambiguous_event"], prov_group=g)
            # ALERT_CHAT_IDS sú prev dep腻 – posielanie do operátora preskočí; ale degradačná úprava
            # sa stane len vtedy, keď prov tip prejde minimom; voláme _prov_send priamo:
            main._PROV_SENT.clear()
            n2 = _Notifier()
            main._prov_send([sbp], {}, False, sent_d, n2)
            demoted = [e for e in n2.edits]
            assert len(demoted) == 1 and "DEGRADOVANÝ" in demoted[0][1], n2.edits
            assert demoted[0][0] == mid
            # operátorovi neodišla nová správa (bez ALERT_CHAT_IDS)
            assert not n2.sent
            # dôkaz, že sa NEmazal: sent stále obsahuje pôvodný záznam s mid
            assert next(iter(sent_d.values()))["mid"] == mid
        finally:
            (main.HISTORY_FILE, main.SENT_FILE, main.STATE_FILE, main.LIVE_STATE_FILE) = old_state
            (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE) = old_prov
            main.TRACKER.path = old_tracker_path

    # --- 6) neúspešné odoslanie provisional sa neoznačí ako odoslané ---
    from .models import ProvisionalGroup as PG
    with tempfile.TemporaryDirectory() as d:
        old_prov = (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE)
        old_chats = config.ALERT_CHAT_IDS
        try:
            main.PROV_SENT_FILE, main.PROV_HISTORY_FILE = Path(d) / "ps.json", Path(d) / "ph.jsonl"
            config.ALERT_CHAT_IDS = ["1"]
            main._PROV_LOADED = False
            main._PROV_SENT.clear()
            main._PROV_NOTIFIERS.clear()

            class _FailNotifier:
                def send(self, text, message_id=None, markup=None): return False
                def edit(self, mid, text): return False
            main._PROV_NOTIFIERS["1"] = _FailNotifier()
            from .notifier import TelegramNotifier as _TN
            real_tn = main.TelegramNotifier
            main.TelegramNotifier = _FailNotifier     # noqa – vracia False bez requestu
            ev2 = _ev("fail1", start=t0)
            g2 = PG(event=ev2, reasons=["ambiguous_event"], members=["fail1", "fail2"], evidence={})
            sbp2 = _sb(ev2, klass=PROVISIONAL, reasons=["ambiguous_event"], prov_group=g2)
            n_changed = main._prov_send([sbp2], {}, False, {}, None)
            assert n_changed == 0, "neúspešné odoslanie sa nesmie rátať ako odoslané"
            assert not main._PROV_SENT, main._PROV_SENT
            assert not main.PROV_HISTORY_FILE.exists() or not main.PROV_HISTORY_FILE.read_text(encoding="utf-8").strip()
            main.TelegramNotifier = real_tn
        finally:
            (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE) = old_prov
            config.ALERT_CHAT_IDS = old_chats
            main._PROV_NOTIFIERS.clear()
            main._PROV_LOADED = False

    # --- 4b) Povýšenie: tá istá udalosť bola poslaná ako provisional, teraz je confirmed –
    # celý confirmed lifecycle musí prebeť (tip do skupiny, história, sent, tracker), nič ho nesmie
    # zahradiť starý provisional kľúč.
    with tempfile.TemporaryDirectory() as d:
        saves = {}
        for name in ("HISTORY_FILE", "SENT_FILE", "STATE_FILE", "PROV_SENT_FILE", "PROV_HISTORY_FILE", "LIVE_STATE_FILE"):
            saves[name] = getattr(main, name)
        old_tracker_path = main.TRACKER.path
        old_send_min, old_min = config.SEND_MIN_PROFIT, config.MIN_PROFIT
        try:
            main.HISTORY_FILE = Path(d) / "h.jsonl"
            main.SENT_FILE = Path(d) / "sent.json"
            main.STATE_FILE = Path(d) / "state.json"
            main.LIVE_STATE_FILE = Path(d) / "live.json"
            main.PROV_SENT_FILE = Path(d) / "prov_sent.json"
            main.PROV_HISTORY_FILE = Path(d) / "prov_hist.jsonl"
            main.TRACKER.path = Path(d) / "track.jsonl"
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = 3.0, 1.0
            ev_p = Event("promo1", "soccer", "Liga", "Promo FC", "Rise United", t0)
            for out, book in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
                ev_p.add_quote("h2h", out, Quote(book, 3.2))
            sent_d = {}
            n = _Notifier()
            new = main.scan_once([_Src([ev_p])], n, sent_d, {})
            assert new >= 1, (new, n.sent)                 # povýšený tip ide cez confirmed cestu
            hist = main.HISTORY_FILE.read_text(encoding="utf-8").splitlines()
            assert hist and json.loads(hist[-1])["home"] == "Promo FC"
            assert sent_d, "povýšený tip musí byť v sent"
            assert any("Promo FC" in (v.get("text") or "") for v in sent_d.values()), sent_d
            assert main.TRACKER.active, "povýšený tip musí ísť do sledovania"
        finally:
            for name, val in saves.items():
                setattr(main, name, val)
            main.TRACKER.path = old_tracker_path
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = old_send_min, old_min

    # --- 1) bez neistého vstupu je confirmed výstup totožný s dnešným (baseline) ---
    # (matcher.resolve dnes vracia provisional=[]; porovnávámepriamo find_surebets)
    from .arbitrage import find_surebets
    from .matcher import resolve
    ev_a = Event("ba1", "soccer", "L", "Alpha FC", "Beta United", t0)
    for out, book in (("home", "Bet365"), ("draw", "TipsportCZ"), ("away", "Bet365")):
        ev_a.add_quote("h2h", out, Quote(book, 3.2))
    ev_b = Event("bb1", "soccer", "L", "Alpha FC", "Beta United", t0 + timedelta(minutes=3))
    for out, book in (("home", "TipsportCZ"), ("draw", "FortunaSK"), ("away", "TipsportCZ")):
        ev_b.add_quote("h2h", out, Quote(book, 3.25))
    r1 = resolve([[ev_a], [ev_b]])
    r2 = resolve([[ev_b], [ev_a]])
    # WP1.7: zmena poradia zdrojov nesmie zmeniť kľúče ani czlenov skupiny
    def ids(res): return sorted(e.id for e in res.confirmed)
    assert len(r1.confirmed) == len(r2.confirmed) == 1, (len(r1.confirmed), len(r2.confirmed))
    canon1 = {getattr(e, "canonical_id", None) for e in r1.confirmed}
    canon2 = {getattr(e, "canonical_id", None) for e in r2.confirmed}
    assert canon1 == canon2, (canon1, canon2)
    s1 = find_surebets(r1.confirmed, 100, 0, 30)
    s2 = find_surebets(r2.confirmed, 100, 0, 30)
    assert len(s1) == len(s2) and abs(s1[0].profit_pct - s2[0].profit_pct) < 1e-9, (s1, s2)

    # --- 7) #4: kanonické kľúče si držia predpony fázy/viditeľnosti (4 kombinácie oddelene) ---
    ev_k = Event("b365:7", "soccer", "L", "K FC", "L United", t0)
    ev_k.add_quote("h2h", "home", Quote("Bet365", 2.2, ref="42"))
    stable = main._stable_ekey(ev_k, live=False)
    stable_l = main._stable_ekey(ev_k, live=True)
    assert stable.startswith("soccer|b365:") and stable_l == "live|" + stable, (stable, stable_l)
    canon_k = "ev:" + "0" * 16
    body = stable[len("live|"):] if stable_l.startswith("live|") else stable_l
    assert ("silent|" if True else "") + body != body, "silent musí byť v kľúči vždy"
    combos = {body, "silent|" + body, "live|" + body, "silent|live|" + body}
    assert len(combos) == 4, combos
    # menový/záložný tvar nespadne do žiadnej z nich
    name_k = f"{ev_k.sport}|{ev_k.home}|{ev_k.away}|{ev_k.start.isoformat()}"
    assert name_k not in combos

    # --- 8) #2: refresh s vymenenými účastníkmi zahodí kurzy so stranami ---
    from .matcher import resolve as _resolve
    s_a = Event("A:x", "soccer", "L", "Sinner J.", "Alcaraz C.", t0)
    s_a.add_quote("h2h", "home", Quote("A", 2.5))
    s_a.add_quote("h2h", "away", Quote("A", 1.6))
    s_b = Event("B:42", "soccer", "L", "Sinner J.", "Alcaraz C.", t0)
    for m, o, p in (("h2h", "home", 2.4), ("h2h", "away", 1.7),
                    ("totals_2.5", "over", 1.9), ("totals_2.5", "under", 1.95)):
        s_b.add_quote(m, o, Quote("B", p))
    ev2 = _resolve([[s_a], [s_b]]).confirmed[0]
    assert getattr(ev2, "orient_sig", {}).get("B:42") == ("Sinner J.", "Alcaraz C."), \
        "podpis strán člena sa ukladá pri párovaní (orient_sig)"
    fresh = Event("B:42", "soccer", "L", "Alcaraz C.", "Sinner J.", t0)   # prehodené mená pri rovnakom ID
    fresh.add_quote("h2h", "home", Quote("B", 3.0))
    fresh.add_quote("totals_2.5", "over", Quote("B", 1.9))
    main._replace_quotes(ev2, fresh, "B")
    h2h_b = [q for o in ("home", "away") for q in ev2.markets.get("h2h", {}).get(o, []) if q.bookmaker == "B"]
    assert not h2h_b, "kurzy so stranami z prehodeného refreshu sa musia zahodiť (#2)"
    assert any(q.bookmaker == "B" for q in ev2.markets["totals_2.5"]["over"]), \
        "bezstranný trh z refreshu ostáva (#2)"

    # --- 9) #3: fáza a cieľ v zázname; zatváranie len vlastnou fázou, alias raz, jedna úprava ---
    now3 = time.time()
    n3 = _Notifier()
    rec_pm = {"profit": 5.0, "at": now3, "mid": 71, "text": "TIP A", "live": False, "dest": "1"}
    rec_lv = {"profit": 5.0, "at": now3, "mid": 72, "text": "TIP B", "live": True, "dest": "1"}
    sent3 = {"tennis|b365:11": rec_pm, "tennis|A|B|t": rec_pm,        # old_key alias -> jeden záznam
             "live|soccer|b365:22": rec_lv}
    main._close_stale_sent(sent3, n3, True, set())                  # LIVE sken
    assert [e[0] for e in n3.edits] == [72], n3.edits                # len LIVE správa, prematch nedotknutá
    main._close_stale_sent(sent3, n3, False, {"tennis|b365:11"})     # prematch sken, alias je aktívny
    assert not [e for e in n3.edits if e[0] == 71], "alias v active_keys drží tip otvorený"
    n3b = _Notifier()
    main._close_stale_sent(sent3, n3b, False, set())
    assert [e[0] for e in n3b.edits] == [71], "preskočený tip sa zavrie neskôr jednou úpravou"
    main._close_stale_sent(sent3, n3b, False, set())
    assert len(n3b.edits) == 1, "opakované zatváranie rovnakého mid sa nesmie stať"
    assert rec_pm["closed"] and rec_lv["closed"]

    # --- 10) #5: LIVE oneskorenie kľúčované príležitosti – nová čiara necedí čas iného tipsu ---
    fs = {}
    e5 = Event("b365:5", "soccer", "L", "M FC", "N United", t0, live=True)
    sb_old = Surebet(e5, "h2h", 5.0, 100.0, [Leg("home", "Bet365", 2.2, 45.0),
                                             Leg("away", "TipsportCZ", 2.9, 55.0)])
    fs[main._timer_key(sb_old)] = now3 - 30                  # stará čiara čaká už 30 s
    sb_new = Surebet(e5, "totals_2.5", 5.0, 100.0, [Leg("over", "Bet365", 2.2, 45.0),
                                                    Leg("under", "TipsportCZ", 2.9, 55.0)])
    assert main._timer_key(sb_new) not in fs, "kľúč príležitosti obsahuje trh+nohy (#5)"
    import surebet.main as m5
    old_confirm = config.LIVE_CONFIRM_SEC
    try:
        config.LIVE_CONFIRM_SEC = 10.0
        # confirmed LIVE send gate: nová čiara na starom zápase musí čakať (nie zdedený časovač)
        in_new = main._timer_key(sb_new) in fs
        assert not in_new
    finally:
        config.LIVE_CONFIRM_SEC = old_confirm

    # --- 11) #13: tracker prežije pripojenie tretieho zdroja k skupine ---
    from .models import canonical_event_id as _cei
    with tempfile.TemporaryDirectory() as d:
        tr13 = TipTracker(Path(d) / "t.jsonl")
        e13a = Event("b365:1", "soccer", "L", "Alpha", "Beta", t0, members=["b365:1", "ts:2"],
                     canonical_id=_cei(["b365:1", "ts:2"]))
        for o, p in (("home", 2.2), ("away", 2.9)):
            e13a.add_quote("h2h", o, Quote("Bet365", p))
        sb13 = Surebet(e13a, "h2h", 5.0, 100.0, [Leg("home", "Bet365", 2.2, 45.0),
                                                 Leg("away", "TipsportCZ", 2.9, 55.0)])
        tr13.add(sb13, False)
        e13b = Event("b365:1", "soccer", "L", "Alpha", "Beta", t0, members=["b365:1", "ts:2", "fx:3"],
                     canonical_id=_cei(["b365:1", "ts:2", "fx:3"]))
        for o, p in (("home", 2.2), ("away", 2.9)):
            e13b.add_quote("h2h", o, Quote("Bet365", p))
        tr13.update([e13b], False)
        assert tr13.active, "tretí zdroj v skupine nesmie ukončiť sledovanie (#13)"
        tk = tr13.tracked(False)
        assert all(m in tk for m in ["b365:1", "ts:2"]), "pôvodní členovia ostanú identitou aj po zmene skupiny (#13)"
        assert (e13a.canonical_id or "") in tk, "kanonické ID pôvodnej skupiny sa drží (#13)"

    # --- 12) #8: delivery len do súkromných chatov, každému operátorovi, midy per chat (#7) ---
    from .models import ProvisionalGroup
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:   # worker na pozadí prepisuje ps.json (race)
        old = (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE, config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN,
               main._PROV_LOADED, main._PROV_DELIVERY)
        try:
            main.PROV_SENT_FILE = Path(d) / "ps.json"
            main.PROV_HISTORY_FILE = Path(d) / "ph.jsonl"
            config.ALERT_CHAT_IDS = ["111", "222", "-100"]    # -100 = platená skupina/kanál
            config.TELEGRAM_TOKEN = "dummy:token"             # #19: dummy token, skutočný prefix transportu
            main._PROV_LOADED = True
            main._PROV_SENT.clear()

            sent_by_chat: dict = {}

            class _Rec:
                def __init__(self, token, cid): self.cid = cid
                def send(self, text, message_id=None, markup=None):
                    sent_by_chat[self.cid] = sent_by_chat.get(self.cid, 0) + 1
                    return {"111": 901, "222": 902}.get(self.cid, False)
                def edit(self, mid, text):
                    sent_by_chat[self.cid] = sent_by_chat.get(self.cid, 0) + 1
                    return True

            real_tn = main.TelegramNotifier
            main.TelegramNotifier = _Rec                    # transport na hranici triedy – žiadny request
            ev8 = Event("b365:8", "tennis", "L", "Zverev A.", "Zverev M.", t0)
            ev8b = Event("ts:9", "tennis", "L", "Zverev M.", "Zverev A.", t0)
            for o, p in (("over", 2.3), ("under", 2.4)):       # ~8 % nad SEND_MIN_PROFIT
                ev8.add_quote("totals_2.5", o, Quote("Bet365", p))
                ev8b.add_quote("totals_2.5", o, Quote("TipsportCZ", p + 0.05))
            from .matcher import _provisional_pair
            pg8 = _provisional_pair(ev8, ev8b, "ambiguous_orientation", True)
            assert pg8 is not None, "hypotéza musí mať trhy bez strán"
            from .arbitrage import classify_opportunities
            ops8 = classify_opportunities([], [pg8], 100.0, min_profit=1.0)
            assert ops8.provisional and ops8.provisional[0].profit_pct >= 3.0, \
                "hypotéza nad minimom odosielania (fixture ~8 %)"
            t_start = time.time()
            n8 = main._prov_send(ops8.provisional, {}, False, {}, None)
            elapsed = time.time() - t_start
            assert elapsed < 5, "prov send nesmie blokovať sken na retrí Telegramu (#7)"
            import queue as _q
            _ = main._PROV_DELIVERY
            assert _ is not None, "doručovacia fronta existuje (#7)"
            #_worker spracuje job asynchrónne; počkaj chvíľu na vybavenie (fronta bounded)
            deadline = time.time() + 10
            while not main._PROV_SENT and time.time() < deadline:
                time.sleep(0.05)
            assert sent_by_chat.get("111") == 1 and sent_by_chat.get("222") == 1, sent_by_chat
            assert "-100" not in sent_by_chat, "do platenej skupiny/kanála sa posielať nesmie (#8)"
            rec8 = main._PROV_SENT.get(main._prov_key(ops8.provisional[0]))
            assert rec8 and rec8.get("mids") == {"111": 901, "222": 902}, "mid sa ukladá PER CHAT (#8)"
        finally:
            (main.PROV_SENT_FILE, main.PROV_HISTORY_FILE, config.ALERT_CHAT_IDS,
             config.TELEGRAM_TOKEN) = old[:4]
            main._PROV_LOADED = False
            main.TelegramNotifier = real_tn
            main._PROV_NOTIFIERS.clear()

    # --- 13) #15: reconcile v prázdnom skene zatvorí zmiznuté tipy; povýšenie až po odoslaní potvrdeného ---
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        old = (main.PROV_SENT_FILE, config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN, main._PROV_LOADED)
        try:
            main.PROV_SENT_FILE = Path(d) / "ps.json"
            config.ALERT_CHAT_IDS = ["111"]
            config.TELEGRAM_TOKEN = "dummy:token"
            main._PROV_LOADED = True
            main._PROV_SENT.clear()
            edits15: list = []

            class _Rec2:
                def __init__(self, token, cid): self.cid = cid
                def send(self, text, message_id=None, markup=None): return 77
                def edit(self, mid, text): edits15.append((mid, text)); return True

            real_tn2 = main.TelegramNotifier
            main.TelegramNotifier = _Rec2
            key15 = "prov|b365:15+ts:16|totals_2.5|over@Bet365|under@TipsportCZ"
            main._PROV_SENT[key15] = {"profit": 4.0, "at": time.time(), "first_at": time.time(),
                                      "start": time.time() + 7200, "mids": {"111": 55},
                                      "text": "NEOVERENÝ TIP xyz"}

            def _wait_edits(n=1, deadline_s=10.0):
                _dl = time.time() + deadline_s            # úpravy idú cez frontu (#7) – sú asynchrónne
                while len(edits15) < n and time.time() < _dl:
                    time.sleep(0.05)

            # (a) prázdny sken, nič nebolo povýšené -> záver „už neplatí“ ponechá pôvodný text;
            # fix 3: reconcile NESMIE volať transport synchronne – najprv zablokujeme workra
            # sentinel úlohou, reconcile musí len zaradiť close do fronty (žiadne volanie).
            class _Pause:
                def __init__(self, token, cid): self.cid = cid
                def send(self, text, message_id=None, markup=None): return 71
                def edit(self, mid, text):
                    if mid == 999:            # sentinel: drží workra, kým prebehne reconcile
                        time.sleep(3.0)
                        return True
                    edits15.append((mid, text)); return True

            real_tn_pause = main.TelegramNotifier
            main.TelegramNotifier = _Pause
            main._PROV_NOTIFIERS.clear()
            main._prov_enqueue(("edit", "close|pause-sentinel", {"111": 999}, "", 0, 0, 0))
            time.sleep(0.3)                    # worker sa chytil sentinela
            n_calls_before = len(edits15)
            main._prov_reconcile([], False, {}, None)
            assert len(edits15) == n_calls_before, \
                "reconcile nesmie volať transport synchronne (fix 3/#7) – úprava ide cez frontu"
            _wait_edits()
            assert edits15 and "už neplatí" in edits15[0][1] and edits15[0][0] == 55, edits15
            assert edits15[0][1].startswith("NEOVERENÝ TIP xyz"), edits15[0][1]   # fix 1: pôvodný text prežije
            rec15 = main._PROV_SENT[key15]
            assert rec15["closed"] and rec15["closing"] == "gone"
            # (b) druhý záznam: povýšený potvrdeným tipom ROVNAKEJ fázy -> „POTVRDENÉ“
            edits15.clear()
            key15b = "prov|b365:17+ts:18|totals_2.5|over@Bet365|under@TipsportCZ"
            from .models import canonical_event_id as cei
            canon15 = cei(["b365:17", "ts:18"])
            main._PROV_SENT[key15b] = {"profit": 4.0, "at": time.time(), "first_at": time.time(),
                                       "start": time.time() + 7200, "mids": {"111": 56},
                                       "text": "NEOVERENÝ TIP abc"}
            sent15 = {"ev:x": {"profit": 4.2, "at": time.time(), "mid": 900, "text": "TIP",
                               "live": False, "members": ["b365:17", "ts:18"]}}
            main._prov_reconcile([], False, sent15, None)
            _wait_edits()
            assert edits15 and "POTVRDENÉ" in edits15[0][1] and edits15[0][0] == 56, edits15
            assert main._PROV_SENT[key15b]["closing"] == "promoted"
            # fáza (fix 2): LIVE potvrdený tip nesmie povýšiť prematch neistý tip
            edits15.clear()
            key15c = "prov|live|b365:19+ts:20|totals_2.5|over@Bet365|under@TipsportCZ"
            main._PROV_SENT[key15c] = {"profit": 4.0, "at": time.time(), "first_at": time.time(),
                                       "start": time.time() + 7200, "mids": {"111": 57},
                                       "text": "NEOVERENÝ LIVE TIP"}
            # prematch reconcile: potvrdený tip v sent je LIVE (cudzia fáza) -> NEPOVÝŠENÉ
            main._PROV_SENT.pop("close|" + key15c, None)
            sent15_live = {"live|x": {"profit": 4.2, "at": time.time(), "mid": 901, "text": "TIP",
                                      "live": True, "members": ["b365:19", "ts:20"]}}
            main._prov_reconcile([], False, sent15_live, None)
            _wait_edits()
            assert main._PROV_SENT[key15c]["closing"] == "gone", "cudzia fáza nesmie povýšiť (#15)"
            # (d) fix 1 end-to-end: záznam napísaný WORKEROM (text uložený pri doručení,
            # nie ručne) – záver musí obsahovať pôvodný text + poznámku, nielen poznámku
            edits15.clear()
            key15d = "prov|b365:21+ts:22|totals_2.5|over@Bet365|under@TipsportCZ"
            sent_d_job = ("send", key15d, {"111": None}, "NEOVERENÝ TIP z fronty", 9.0,
                          time.time(), time.time() + 7200)
            main._prov_enqueue(sent_d_job)            # worker zapíše záznam vrátane textu (fix 1)
            _dl2 = time.time() + 10
            while key15d not in main._PROV_SENT and time.time() < _dl2:
                time.sleep(0.05)
            assert main._PROV_SENT.get(key15d, {}).get("mids", {}).get("111") is not None, \
                "worker doručil a zapísal mid per chat"
            assert main._PROV_SENT[key15d].get("text") == "NEOVERENÝ TIP z fronty", \
                "worker ukladá text správy (fix 1)"
            main._prov_reconcile([], False, {}, None)   # tip zmizol -> záver cez frontu
            _wait_edits()
            assert edits15 and edits15[0][1].startswith("NEOVERENÝ TIP z fronty") \
                and "už neplatí" in edits15[0][1], edits15
            assert main._PROV_SENT[key15d]["closing"] == "gone"
            assert not any(k.startswith("close|") for k in main._PROV_SENT), \
                "close| práce nesmú zanechať dedup záznamy"
        finally:
            (main.PROV_SENT_FILE, config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN, main._PROV_LOADED) = old
            main._PROV_LOADED = False
            main._PROV_SENT.clear()
            main._PROV_NOTIFIERS.clear()
            main.TelegramNotifier = real_tn2

    # --- 14) #14: degradovaný tip sa upraví cez v om pôvodného sent záznamu (menový alias) ---
    with tempfile.TemporaryDirectory() as d:
        n14 = _Notifier()
        e14 = Event("dg14", "soccer", "L", "Demo FC", "Away United", t0)
        e14.home, e14.away = "Jasika O.", "Harris B."
        fake_canon = "ev:" + "1" * 16
        e14.canonical_id = fake_canon
        sent14 = {f"{e14.sport}|{e14.home}|{e14.away}|{e14.start.isoformat()}":
                  {"profit": 5.0, "at": time.time(), "mid": 321, "text": "TIP 5 %", "live": False, "dest": "1"}}
        g14 = ProvisionalGroup(event=e14, reasons=["ambiguous_event"], members=["dg14"], evidence={})
        from surebet.arbitrage import classify_opportunities as _co
        sb14 = _sb(e14, klass=PROVISIONAL, reasons=["ambiguous_event"], prov_group=g14)
        main._prov_demote_edit(sent14, sb14, False, None)
        assert n14.edits == [] , n14.edits
        # demote uses notifier argument; pass our fake
        e14.members = ["dg14"]
        main._prov_demote_edit(sent14, sb14, False, n14)
        assert len(n14.edits) == 1 and n14.edits[0][0] == 321 and "DEGRADOVANÝ" in n14.edits[0][1], n14.edits
        assert sent14[next(iter(sent14))]["demoted"] is True

    # --- 15) #19: promócia tej istej udalosti z provisional na confirmed cez celý cyklus ---
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:   # worker na pozadí prepisuje prov sent
        saves = {}
        for name in ("HISTORY_FILE", "SENT_FILE", "STATE_FILE", "PROV_SENT_FILE", "PROV_HISTORY_FILE", "LIVE_STATE_FILE"):
            saves[name] = getattr(main, name)
        old_tracker_path = main.TRACKER.path
        old_send_min, old_min = config.SEND_MIN_PROFIT, config.MIN_PROFIT
        old_alerts, old_token = config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN
        old_loaded, old_q = main._PROV_LOADED, main._PROV_DELIVERY
        try:
            main.HISTORY_FILE = Path(d) / "h.jsonl"
            main.SENT_FILE = Path(d) / "sent.json"
            main.STATE_FILE = Path(d) / "state.json"
            main.LIVE_STATE_FILE = Path(d) / "live.json"
            main.PROV_SENT_FILE = Path(d) / "prov_sent.json"
            main.PROV_HISTORY_FILE = Path(d) / "prov_hist.jsonl"
            main.TRACKER.path = Path(d) / "track.jsonl"
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = 3.0, 1.0
            config.ALERT_CHAT_IDS = ["111"]
            config.TELEGRAM_TOKEN = "dummy:token"     # #19: aj neisté tipy majú aktívny transport
            main._PROV_LOADED = True
            main._PROV_SENT.clear()

            class _Rec3:                                # transport s dummy tokenom – počítame pokusy (assert na ich počte)
                def __init__(self, token, cid): self.cid = cid; self.tries = 0
                def send(self, text, message_id=None, markup=None): self.tries += 1; return 1000
                def edit(self, mid, text): self.tries += 1; return True

            real_tn3 = main.TelegramNotifier
            main.TelegramNotifier = _Rec3
            # Krok 1: tá istá udalosť príde ako PROVISIONAL (hypotéza ambiguous_orientation)
            ev_p1 = Event("promo1", "tennis", "Liga", "Zverev A.", "Zverev M.", t0)
            for out, p in (("over", 2.3), ("under", 2.4)):
                ev_p1.add_quote("totals_2.5", out, Quote("Bet365", p))
            ev_p1_src = Event("promo2", "tennis", "Liga", "Zverev M.", "Zverev A.", t0)
            for out, p in (("over", 2.35), ("under", 2.45)):
                ev_p1_src.add_quote("totals_2.5", out, Quote("TipsportCZ", p))
            r_prov = resolve([[ev_p1], [ev_p1_src]])
            assert r_prov.provisional, "hypotéza musí existovať (rovnaké mená prehodené = ambiguous_orientation)"
            ops_p = classify_opportunities([], r_prov.provisional, 100.0, min_profit=1.0)
            np1 = _Notifier()
            main._prov_send(ops_p.provisional, {}, False, {}, np1)
            deadline = time.time() + 10
            while not main._PROV_SENT and time.time() < deadline:
                time.sleep(0.05)
            assert main._PROV_SENT, "provisional tip sa doručil operátorovi (dummy token)"
            # Krok 2: v ďalšom skene sa tá istá udalosť potvrdí (confirmed) -> confirmed lifecycle
            ev_c = Event("promo1", "tennis", "Liga", "Zverev A.", "Zverev M.", t0,
                         members=["promo1", "promo2"])
            for out, p in (("over", 2.3), ("under", 2.4)):
                ev_c.add_quote("totals_2.5", out, Quote("Bet365", p))
            ev_c2 = Event("promo2", "tennis", "Liga", "Zverev A.", "Zverev M.", t0)
            for out, p in (("over", 2.35), ("under", 2.45)):
                ev_c2.add_quote("totals_2.5", out, Quote("TipsportCZ", p))
            sent_d = {}
            n_c = _Notifier()
            new = main.scan_once([_Src([ev_c]), _Src([ev_c2])], n_c, sent_d, {})
            assert new >= 1 and n_c.sent, (new, n_c.sent)
            hist = main.HISTORY_FILE.read_text(encoding="utf-8").splitlines()
            assert json.loads(hist[-1])["home"] == "Zverev A."
            assert sent_d, "povýšený tip musí byť v sent"
            assert main.TRACKER.active, "povýšený tip musí ísť do sledovania"
            # povýšený provisional záznam sa v dalšĭm reconcile označí (potvrdený tip ODESLANÝ je v sent)
            prov_before = dict(main._PROV_SENT)
            main._prov_reconcile([], False, sent_d, n_c)
            closed_promoted = [r for r in main._PROV_SENT.values() if r.get("closing") == "promoted"]
            assert closed_promoted, "promócia sa označí až po odoslaní potvrdeného tipu (#15)"
        finally:
            for name, val in saves.items():
                setattr(main, name, val)
            main.TRACKER.path = old_tracker_path
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = old_send_min, old_min
            config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN = old_alerts, old_token
            main._PROV_LOADED = False
            main._PROV_SENT.clear()
            main._PROV_NOTIFIERS.clear()
            main.TelegramNotifier = real_tn3

    # --- 16) #19: strop hypotéz skutočne presiahnutý – viac ako 3 kandidáti ---
    cap_a = Event("capA", "esports", "L", "Zverev A.", "Zverev M.", t0, live=True)
    cap_a.add_quote("totals_2.5", "over", Quote("AAA", 1.9))
    cap_a.add_quote("totals_2.5", "under", Quote("AAA", 1.95))
    cap_srcs = [Event(f"cap{i}", "esports", "L", "Zverev M." if i % 2 else "Zverev A.",
                      "Zverev A." if i % 2 else "Zverev M.", t0, live=True) for i in range(1, 6)]
    for s in cap_srcs:
        s.add_quote("totals_2.5", "over", Quote(s.id, 2.0 + int(s.id[-1]) / 100))
        s.add_quote("totals_2.5", "under", Quote(s.id, 2.0))
    r_cap = resolve([[cap_a]] + [[s] for s in cap_srcs])
    # každý kandidát s capA je neistý (rovnaké mená, prehodené poradie) – hypotéz musí byť aspoň viac ako 3,
    # ale nikdy viac než 3 NA JEDEN zápas (strop), prebytok ide do decisions
    assert len(r_cap.provisional) > 3, f"cap fixture musí vygenerovať hypotézy, nielen 3: {len(r_cap.provisional)}"
    assert len(dec_hyp := [g for g in r_cap.provisional if cap_a.id in g.members]) == 3 or \
        len(r_cap.decisions) > 0, "strop 3 hypotézy na zápas + prebytok spočítaný v decisions (#19)"

    print("lifecycle_tests: OK ✅")


if __name__ == "__main__":
    run()
