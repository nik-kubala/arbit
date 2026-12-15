"""Analytika histórie arbitráže (`arb_analytics.analytics`): SQL agregáty nad
aktuálnou schémou `episodes`/`transitions` (reálne zápisy cez ArbHistory),
produkčná množina A+scanner/prematch, tiene B + LIVE osobitne, poctivé `n`
pri každom priemere vrátane signed reval."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile

from .arb_analytics import analytics
from .arb_history import ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec


def _legs(a="FortunaSK", b="Tipos"):
    return [
        {"bookmaker": a, "source": "prematch", "outcome": "home", "fixture": "f1",
         "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
        {"bookmaker": b, "source": "prematch", "outcome": "away", "fixture": "f2",
         "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]


def _seed(path: str) -> None:
    """Produkcia A: e1 expired+confirmed, e2 ended+estimated, e3 rejected+invalidated,
    e4 active. Mimo produkcie: tieň B (e5), LIVE A (e6), scanner (e7)."""
    clock = _Clock()
    h = ArbHistory(path, clock=clock)
    h.write([("A", "run1", _rec(key="ver:e1", profit=4.0, legs=_legs()), META)])
    h.write([("A", "run1", _rec(key="ver:e1", last=110.0, profit=4.2, legs=_legs(),
                                 revalidation={"status": "confirmed", "confirmed_profit": 3.9,
                                               "attempts": 1, "completed_at": 110.0}), META)])
    h.write([("A", "run1", _rec(key="ver:e1", last=120.0, profit=4.2, state="invalid",
                                 revalidation={"status": "detected"},
                                 legs=_legs(), end_cause="quote_stale", reason="stale"), META)])
    h.write([("A", "run1", _rec(key="ver:e2", profit=10.0, legs=_legs("FortunaSK", "Stake")), META)])
    h.write([("A", "run1", _rec(key="ver:e2", last=110.0, profit=10.0, legs=_legs("FortunaSK", "Stake"),
                                 revalidation={"status": "estimated", "confirmed_profit": 9.5,
                                               "attempts": 1, "completed_at": 110.0}), META)])
    h.write([("A", "run1", _rec(key="ver:e2", last=120.0, profit=10.0, state="invalid",
                                 revalidation={"status": "estimated", "confirmed_profit": 9.5,
                                               "attempts": 1, "completed_at": 110.0},
                                 legs=_legs("FortunaSK", "Stake"), end_cause="price_moved_unprofitable",
                                 reason="cena preč"), META)])
    h.write([("A", "run1", _rec(key="ver:e3", profit=2.0, legs=_legs("Tipos", "Stake")), META)])
    h.write([("A", "run1", _rec(key="ver:e3", last=110.0, profit=2.0, legs=_legs("Tipos", "Stake"),
                                 revalidation={"status": "invalidated", "confirmed_profit": -1.5,
                                               "attempts": 1, "completed_at": 110.0}), META)])
    h.write([("A", "run1", _rec(key="ver:e3", last=120.0, profit=2.0, state="invalid",
                                 legs=_legs("Tipos", "Stake"), end_cause="operator_incorrect_match",
                                 reason="nesprávny zápas"), META)])
    h.write([("A", "run1", _rec(key="ver:e4", profit=6.0, legs=_legs()), META)])
    h.write([("B", "run1", _rec(key="ver:e5", profit=99.0, legs=_legs()), META)])          # shadow
    h.write([("A", "run1", _rec(key="ver:e6", profit=88.0, live=True, legs=_legs()), META)])  # LIVE
    h.close()
    sca = ArbHistory(path, clock=clock, producer="scanner")
    sca.record("scanner", "scanner", "scan1",
               _rec(key="ver:e7", profit=1.0, legs=_legs("FortunaSK", "Stake")), META)
    sca.close()


def test_analytics_aggregates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        _seed(path)
        before = open(path, "rb").read()
        d = analytics(path)
        json.dumps(d)
        assert open(path, "rb").read() == before          # read-only
        assert d["available"] is True
        # produkcia = A prematch (4) + scanner (1); B/LIVE vyňaté osobitne
        assert d["episodes_total"] == 5, d["episodes_total"]
        assert d["by_producer"] == {"inspector": 4, "scanner": 1}
        assert d["excluded"] == {"shadow_B": 1, "live": 1, "other_lane": 0}
        assert d["by_state"] in ({"invalid": 4, "active": 1}, {"invalid": 3, "active": 2})
        # ROI produkcie: (4.2+10+2+6+1)/5 = 4.64, n=5 (B 99 a LIVE 88 nesmú vstúpiť)
        assert d["roi"]["n"] == 5 and d["roi"]["avg_pct"] == 4.64, d["roi"]
        assert d["roi"]["avg_first_pct"] == 4.6 and d["roi"]["avg_first_n"] == 5   # (4+10+2+6+1)/5 = 4.6
        assert d["roi"]["median_pct"] == 4.2
        assert d["missing"] == {"profit": 0, "books": 0, "first_profit": 0, "best": 0}
        pairs = {p["pair"]: p for p in d["pairs"]}
        assert pairs["FortunaSK × Tipos"]["episodes"] == 2
        assert pairs["FortunaSK × Tipos"]["avg_roi_pct"] == 5.1 and pairs["FortunaSK × Tipos"]["n"] == 2
        assert pairs["FortunaSK × Stake"]["avg_roi_pct"] == 5.5   # (10+1)/2 vrátane scannera
        assert d["pairs_most"]["episodes"] == 2
        assert d["pairs_least"]["pair"] == "Stake × Tipos"
        books = {b["bookmaker"]: b for b in d["books"]}
        assert books["FortunaSK"]["episodes"] == 4 and books["FortunaSK"]["share_pct"] == 80.0
        assert books["Tipos"]["episodes"] == 3 and books["Stake"]["episodes"] == 3
        assert books["FortunaSK"]["n"] == 4
        assert d["end_kinds"] == {"expired": 1, "ended": 1, "rejected": 1}
        assert d["end_causes"]["quote_stale"] == 1
        rv = d["revalidation"]
        assert rv["episodes_with_any"] == 3, rv
        assert rv["latest_status"] == {"confirmed": 1, "estimated": 1, "invalidated": 1}
        assert rv["ever"] == {"confirmed": 1, "estimated": 1, "invalidated": 1}
        assert rv["confirmed"] == {"n": 1, "avg_pct": 3.9}, rv["confirmed"]
        # signed delta nad VŠETKÝMI reval prechodmi s oboma číslami:
        # e1: 3.9-4.2=-0.3, e2: 9.5-10=-0.5 → priemer -0.4, n=2 (invalidated -1.5 bez profit páru? profit 2 existuje → -3.5)
        assert rv["signed_delta"]["n"] == 3 and rv["signed_delta"]["avg_pct"] == -1.4333, rv["signed_delta"]
        rc = d["raw_vs_confirmed"]
        assert rc["raw"] == {"n": 5, "avg_pct": 4.64}
        assert rc["confirmed"] == {"n": 1, "avg_pct": 3.9}
        assert rc["paired"] == {"n": 1, "avg_raw_pct": 4.2,
                                "avg_confirmed_pct": 3.9, "avg_delta_pct": -0.3}, rc["paired"]
        with sqlite3.connect(path) as db:
            db.execute("UPDATE episodes SET books='|A|B|C|' WHERE profit=10")
        adjusted = analytics(path)
        assert adjusted["pairs_most"]["pair"] == "FortunaSK × Tipos"
        assert sum(p["episodes"] for p in adjusted["pairs"]) == 4


def test_analytics_empty_and_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = analytics(os.path.join(tmp, "nope.sqlite3"))
        assert m["available"] is False and m["episodes_total"] == 0 and m["roi"]["n"] == 0
        assert m["pairs"] == [] and m["pairs_least"] is None and m["pairs_most"] is None
        json.dumps(m)
        path = os.path.join(tmp, "arb_history.sqlite3")
        con = sqlite3.connect(path); con.execute("CREATE TABLE foo (x INTEGER)")
        con.commit(); con.close()
        assert analytics(path)["available"] is False
        path2 = _db(tmp)
        h = ArbHistory(path2, clock=_Clock()); h.close()
        d2 = analytics(path2)
        assert d2["available"] is True and d2["episodes_total"] == 0 and d2["roi"]["avg_pct"] is None


def test_analytics_missing_values() -> None:
    """NULL profit/books sa hlásia v missing a nevstupujú do priemerov (n klesá)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(key="ver:m1", profit=3.0, legs=_legs("Alpha", "Beta")), META)])
        h.close()
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET books = NULL, profit = NULL, first_profit = NULL, best = NULL")
        con.commit(); con.close()
        d = analytics(path)
        assert d["missing"]["profit"] == 1 and d["missing"]["books"] == 1
        assert d["missing"]["first_profit"] == 1 and d["missing"]["best"] == 1
        assert d["roi"]["n"] == 0 and d["roi"]["avg_pct"] is None and d["books"] == []


def run() -> None:
    test_analytics_aggregates()
    test_analytics_empty_and_missing()
    test_analytics_missing_values()
    print("inspector arb analytics: OK")


if __name__ == "__main__":
    run()
