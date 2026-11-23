"""Offline testy nástrojov match_eval (WP0.2): matematika metrik a generátor šedých párov.

Deterministické dáta, žiadna sieť. Spúšťa sa cez `python -m surebet.tests` (pattern ingestion/tests.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .match_eval import (bcubed, pairwise_counts, prf, rate_ci, silver_pairs, stratified_sample,
                         wilson, zero_error_bound)
from .models import Event


def _idt(book, fid, home, away, start, sport="soccer", refs=None, phase="prematch"):
    return {"bookmaker": book, "fixture_id": fid, "phase": phase, "sport": sport,
            "league": "Liga", "competition_id": "c1", "home": home, "away": away,
            "start": start, "start_real": True, "refs": refs or {}}


def test_pairwise_prf_tiny():
    """Precision/recall/F1 na malej ručnej množine: 3 zlaté páry, 2 spojené (z toho 1 zlý)."""
    labels = {("a", "b"): "same", ("c", "d"): "same", ("e", "f"): "different"}
    predicted = {("a", "b"), ("e", "f")}          # jeden správny zlúčenie + jeden falošný
    c = pairwise_counts(labels, predicted)
    assert c == {"tp": 1, "fp": 1, "fn": 1, "unsure_merged": 0}, c
    m = prf(c)
    assert m["precision"] == 0.5 and m["recall"] == 0.5 and m["f1"] == 0.5, m


def test_pairwise_unsure_excluded():
    """`unsure` sa z precision vylučuje (11.3), ale spojenie unsure páru sa počíta zvlášť."""
    labels = {("a", "b"): "same", ("c", "d"): "unsure"}
    predicted = {("c", "d")}
    c = pairwise_counts(labels, predicted)
    assert c == {"tp": 0, "fp": 0, "fn": 1, "unsure_merged": 1}, c
    assert prf(c)["precision"] is None and prf(c)["recall"] == 0.0


def test_wilson_bounds():
    """Wilson interval: hranice okolo pozorovanej chyby; na hraniciach 0 a všetko."""
    lo, hi = wilson(0, 100)
    assert lo == 0.0 and 0 < hi < 0.05, (lo, hi)          # 0/100: horná ~3% (3/n)
    lo, hi = wilson(50, 100)
    assert 0.40 < lo < 0.50 < hi < 0.60, (lo, hi)         # 50 %: najširší interval ~±10 %
    lo, hi = wilson(1, 1)                               # 1 chyba z 1: interval takmer celý
    assert 0.0 <= lo < 0.5 and hi == 1.0, (lo, hi)
    lo, hi = wilson(10, 10)                              # všetky chyby: horná hranica na 1
    assert lo < 1.0 and hi == 1.0, (lo, hi)
    lo, hi = wilson(0, 0)                                 # n=0: nič nie je známe
    assert (lo, hi) == (0.0, 1.0)


def test_zero_error_bound():
    """Bez jedinej chyby n pozorovaní viaže mieru ~3/n: 3 000 párov → pod 0.1 % (plán 11.5)."""
    assert zero_error_bound(3000) <= 0.001
    assert rate_ci(0, 3000)["ci_high"] == 1.0             # per 1 000: ~1 ‰ (3/n)
    assert rate_ci(0, 3000)["bound"] == "3/n"
    assert rate_ci(0, 25) == {"rate": 0.0, "ci_low": 0.0, "ci_high": 120.0,
                              "bound": "3/n", "n": 25}
    assert zero_error_bound(0) == 1.0


def test_false_merge_rate():
    """Miera potvrdených falošných zlúčení: FP na 1 000 spojených; Wilson pri chybách."""
    r = rate_ci(1, 1000)                                  # 1 FP na 1 000: ~1 ‰
    assert r["rate"] == 1.0 and "bound" not in r        # pri nejakej chyba: plný interval
    assert 0.1 < r["ci_low"] < r["rate"] < r["ci_high"], r   # interval obsahuje mieru
    assert rate_ci(0, 0)["rate"] is None


def test_bcubed():
    """B-cubed cez ohodnotené dvojice: dva klastre, jeden zlý pár v klastri A."""
    clusters = [["a", "b", "e"], ["c", "d"]]
    gold = {("a", "b"): True, ("c", "d"): True, ("a", "e"): False}
    b3 = bcubed(clusters, gold)
    # together = {ab, ae, be-x, cd}: ohodnotené spoločné: ab (same), ae (diff), cd (same)
    assert b3["n_precision_pairs"] == 3, b3                 # ae(diff), ab(same), cd(same)
    assert b3["precision"] == round(2 / 3, 4)               # dva správne z troch ohodnotených
    assert b3["recall"] == 1.0                               # obe gold-same dvojice sú spolu
    # recall klesne, keď gold same pár nie je spolu
    b3 = bcubed([["a"], ["b"]], {("a", "b"): True})
    assert b3["precision"] is None and b3["recall"] == 0.0


def test_silver_generator():
    """Pozitívy: spoločné menované ID. Ťažké negatívy: rovnaký šport+okno+token, rôzne ID
    (len medzi stávkovkami s overeným menným priestorom). Bez ID = žiadny pár."""
    t0 = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    ids = [
        _idt("tipos", "1", "Liverpool", "West Ham", t0, refs={"sportradar": "X1"}),
        _idt("synottip", "2", "Liverpool", "West Ham United", t0, refs={"sportradar": "X1"}),
        _idt("tipos", "3", "Liverpool", "West Bromwich", t0, refs={"sportradar": "X2"}),
        _idt("synottip", "4", "Liverpool", "West Bromwich Albion", t0, refs={"sportradar": "X3"}),
        # bez ID: nie je ani pozitívum, ani negatívum
        _idt("fortuna", "5", "Liverpool", "West Ham", t0),
        # iný čas (mimo okno): negatívum nesmie vzniknúť
        _idt("synottip", "6", "Slavia", "Sparta", t0 + 3600, refs={"sportradar": "X9"}),
        _idt("tipos", "7", "Slavia Praha", "Sparta Praha", t0, refs={"sportradar": "X10"}),
    ]
    pairs = silver_pairs(ids)
    lab = {frozenset((p["a"], p["b"])): p["label"] for p in pairs}
    assert lab[frozenset(("tipos:1", "synottip:2"))] == "same"      # spoločné sportradar ID
    assert lab[frozenset(("tipos:3", "synottip:4"))] == "different"  # iný token, rôzne ID
    # dvojice X1 vs X2/X3 sú tiež ťažké negatíva (rovnaký šport, čas, token Liverpool)
    assert lab[frozenset(("tipos:3", "synottip:2"))] == "different"
    assert not any("fortuna" in k for k in map(frozenset, lab))         # bez ID niet čo labelovať
    assert not any({"tipos:7", "synottip:6"} == set(p) for p in lab)  # mimo časového okna
    # determinizmus a zoraditeľnosť
    again = silver_pairs(ids)
    assert pairs == again


def test_silver_no_cross_book_or_unverified_ns():
    """Pár v rámci jednej stávkovky nesmaid vzniknúť; negatívum netreba medzi knihami
    s neovereným menným priestorom (KNOWN_NS_PAIRS)."""
    t0 = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    ids = [
        _idt("tipos", "1", "Liverpool", "West Ham", t0, refs={"sportradar": "X1"}),
        _idt("tipos", "2", "Liverpool", "West Ham United", t0, refs={"sportradar": "X2"}),
        _idt("bet365", "3", "Liverpool", "West Ham", t0 + 60, refs={"sportradar": "Y1"}),
        _idt("tipos", "4", "Liverpool", "West Ham", t0 + 60, refs={"sportradar": "X4"}),
    ]
    pairs = silver_pairs(ids)
    for p in pairs:
        assert p["a"].split(":")[0] != p["b"].split(":")[0]
        if p["label"] == "different":
            books = {p["a"].split(":")[0], p["b"].split(":")[0]}
            assert any(books <= set(pair) for pair in ({"tipos", "synottip"},)), p
    # bet365 × tipos: rovnaký menný priestor, rôzne ID, ale dvojica nie je overená -> žiadne negatívum




def test_recorder_row_is_evaluator_identity():
    """Zdieľaná schéma (recenzia #17): riadok, ktorý zapíše IdentityRecorder, musí ísť bez
    konverzie načítajúť cez match_eval.event_from_identity; premenné fázy (skóre, clock)
    sa do Eventu prenesú, aby LIVE kontroly bolo čo replayovať."""
    import gzip
    import json
    import tempfile
    from pathlib import Path

    from . import identity_recorder as IR
    from .match_eval import event_from_identity
    from .models import Quote

    t0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
    now = datetime.now(tz=timezone.utc).timestamp()
    ev = Event("Bet365:Slovan-Spartak", "soccer", "Corgoň liga", "Slovan", "Spartak", t0, live=True)
    ev.competition_id = "ufo:tour:0w-123"
    ev.start_real = True
    ev.refs = {"sportradar": "68932630"}
    ev.score, ev.clock = "1-0", "67'"
    ev.add_quote("h2h", "home", Quote("Bet365", 2.1, updated=now))
    ev.add_quote("h2h", "draw", Quote("Bet365", 3.3, updated=now))
    ev.add_quote("h2h", "away", Quote("Bet365", 3.6, updated=now))

    with tempfile.TemporaryDirectory() as td:
        rec = IR.IdentityRecorder(root=td)
        rec._interval = lambda phase: 0
        rec.capture([[ev]], "live")
        rec._step()                      # synchrónne spracovanie fronty (bez štartu vlákna)
        f = next(Path(td).glob("*.jsonl.gz"))

        row = json.loads(gzip.open(f, "rt", encoding="utf-8").readline())

    ev2 = event_from_identity(row)
    key = f"{row['bookmaker']}:{row['fixture_id']}"
    assert key == "Bet365:Slovan-Spartak" == ev.id, \
        f"fixture_id nie je holé ID zdroja: riadok={row['fixture_id']}, key={key}"
    assert ev2.id == ev.id, f"dvojitý prefix v Event.id: {ev2.id}"
    refs = {q.ref for out in ev2.markets["h2h"].values() for q in out}
    assert refs == {"Slovan-Spartak"}, f"dvojitý prefix v Quote.ref: {refs}"
    assert ev2.sport == "soccer" and ev2.league == "Corgoň liga", ev2
    assert ev2.home == "Slovan" and ev2.away == "Spartak", ev2
    assert ev2.start == t0 and ev2.live is True, ev2
    assert ev2.start_real is True, "start_real sa pri načítaní stratil"
    assert ev2.score == "1-0" and ev2.clock == "67'", (ev2.score, ev2.clock)
    assert ev2.competition_id == "ufo:tour:0w-123" and ev2.refs == {"sportradar": "68932630"}, ev2


def run():
    test_pairwise_prf_tiny()
    test_pairwise_unsure_excluded()
    test_wilson_bounds()
    test_zero_error_bound()
    test_false_merge_rate()
    test_bcubed()
    test_silver_generator()
    test_silver_no_cross_book_or_unverified_ns()
    test_recorder_row_is_evaluator_identity()
    # determinizmus silver_pairs aj na väčšej množine (bodovanie seeded)
    from .match_eval import silver_pairs as sp
    t0 = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    big = [_idt("tipos", str(i), f"Tím{i}", f"Klub{i % 7}", t0 + (i % 3) * 300, 
                sport="soccer", refs={"sportradar": f"S{i % 5}"}) for i in range(40)]
    big += [_idt("synottip", str(i), f"Tím{i}", f"Klub{i % 7}", t0 + (i % 3) * 300,
                 sport="soccer", refs={"sportradar": f"S{i % 5}"}) for i in range(40)]
    p1, p2 = sp(big), sp(big)
    assert p1 == p2 and p1, "silver_pairs nie je deterministický"
    pos = [p for p in p1 if p["label"] == "same"]
    assert len(pos) > 0, "spoločné ID musia dať pozitíva"
    print("match_eval testy prešli ✅")


if __name__ == "__main__":
    run()
