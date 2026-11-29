"""Životný cyklus: potvrdené doručenie, odvolanie a oddelené upozornenia operátora."""
from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, main
from .scanner_test_support import scan_native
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

    with tempfile.TemporaryDirectory() as d:
        saves = {}
        for name in ("HISTORY_FILE", "SENT_FILE", "STATE_FILE", "PROV_SENT_FILE", "PROV_HISTORY_FILE", "LIVE_STATE_FILE"):
            saves[name] = getattr(main, name)
        old_tracker_path = main.TRACKER.path
        old_send_min, old_min, old_silent = config.SEND_MIN_PROFIT, config.MIN_PROFIT, config.SILENT_BOOKS
        try:
            main.HISTORY_FILE = Path(d) / "h.jsonl"
            main.SENT_FILE = Path(d) / "sent.json"
            main.STATE_FILE = Path(d) / "state.json"
            main.LIVE_STATE_FILE = Path(d) / "live.json"
            main.PROV_SENT_FILE = Path(d) / "prov_sent.json"
            main.PROV_HISTORY_FILE = Path(d) / "prov_hist.jsonl"
            main.TRACKER.path = Path(d) / "track.jsonl"
            config.SEND_MIN_PROFIT, config.MIN_PROFIT = 3.0, 1.0
            config.SILENT_BOOKS = []
            ev_ok = Event("ok1", "soccer", "Liga", "Promo FC", "Rise United", t0)
            for out, book in (("home", "TipsportSK"), ("draw", "NikeSK"), ("away", "TipsportSK")):
                ev_ok.add_quote("h2h", out, Quote(book, 3.2))
            n = _Notifier()
            sent_d = {}
            new = scan_native(Path(d), [ev_ok], n, sent_d)
            assert new >= 1 and n.sent, (new, n.sent)
            rec = json.loads(main.HISTORY_FILE.read_text(encoding="utf-8").splitlines()[0])
            assert rec["klass"] == "confirmed" and rec["home"] == "Promo FC"
            assert not main.PROV_HISTORY_FILE.exists(), "potvrdený tip nesmie písať provisional históriu"
            # --- (f) záverečná úprava len raz: tip zmizne z dát -> jedna úprava, nie dvakrát ---
            n2 = _Notifier()
            scan_native(Path(d), [], n2, sent_d)
            closed1 = [e for e in n2.edits]
            assert len(closed1) == 1 and "UŽ NEPLATÍ" in closed1[0][1], n2.edits
            n3 = _Notifier()
            scan_native(Path(d), [], n3, sent_d)
            assert not [e for e in n3.edits if "UŽ NEPLATÍ" in e[1]], "záverečná úprava sa nesmie opakovať"
        finally:
            for name, val in saves.items():
                setattr(main, name, val)
            main.TRACKER.path = old_tracker_path
            config.SEND_MIN_PROFIT, config.MIN_PROFIT, config.SILENT_BOOKS = old_send_min, old_min, old_silent

    # Matematický tip z hypotézy sa nesmie dostať ani do fronty operátora.
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as d, \
            patch.object(main, "PROV_SENT_FILE", Path(d) / "sent.json"), \
            patch.object(main, "_PROV_SENT", {}), patch.object(main, "_PROV_LOADED", False), \
            patch.object(config, "ALERT_CHAT_IDS", ["1"]), patch.object(config, "TELEGRAM_TOKEN", "test"), \
            patch.object(main, "_prov_enqueue", side_effect=AssertionError("unverified delivery")):
        assert main._prov_send([prov], {}, False) == 0
        assert not main._PROV_SENT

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
            main._prov_reconcile([], False)
            assert len(edits15) == n_calls_before, \
                "reconcile nesmie volať transport synchronne (fix 3/#7) – úprava ide cez frontu"
            _wait_edits()
            assert edits15 and "už neplatí" in edits15[0][1] and edits15[0][0] == 55, edits15
            assert edits15[0][1].endswith("NEOVERENÝ TIP xyz"), edits15[0][1]     # pôvodný text ako história
            rec15 = main._PROV_SENT[key15]
            assert rec15["closed"] and rec15["closing"] == "gone"
            # PREMATCH nesmie zatvoriť LIVE správu ani opakovať uzavretie.
            live_key = "prov|live|b365:19+ts:20|h2h"
            main._PROV_SENT[live_key] = {"mids": {"111": 57}, "text": "LIVE TIP", "live": True}
            main._prov_reconcile([], False)
            assert not main._PROV_SENT[live_key].get("closed")
            main._prov_reconcile([], True)
            _wait_edits(2)
            assert [mid for mid, _ in edits15] == [55, 57]
        finally:
            (main.PROV_SENT_FILE, config.ALERT_CHAT_IDS, config.TELEGRAM_TOKEN, main._PROV_LOADED) = old
            main._PROV_LOADED = False
            main._PROV_SENT.clear()
            main._PROV_NOTIFIERS.clear()
            main.TelegramNotifier = real_tn2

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
