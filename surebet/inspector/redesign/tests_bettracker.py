"""Testy BetTrackera: python -m surebet.inspector.redesign.tests_bettracker"""
from __future__ import annotations

import math
import os
import tempfile

from .bettracker_store import BOOK_KEYS, BetError, BetStore, seed_demo


def _leg(book, price, selection="Domáci"):
    return {"bookmaker": book, "family": book, "book": book, "outcome": selection,
            "price": price, "event_name": "A – B", "home": "A", "away": "B",
            "competition": "Liga", "start_at": 1_700_000_100,
            "market_name": "Víťaz zápasu", "selection_name": selection, "url": None}


def _payload(key="opp-1", books=("fortuna", "tipsport"), prices=(2.1, 2.0),
             stakes=(20.0, 21.0), client_request_id="req-1", episode=123.0, calc=None, **extra):
    legs = [_leg(books[i], prices[i], f"Výber {i + 1}") for i in range(len(books))]
    payload = {
        "client_request_id": client_request_id, "allow_overdraw": False,
        "stakes_eur": list(stakes), "calc": calc,
        "opportunity": {"key": key, "episode": episode, "market": "Víťaz zápasu",
                         "label": "A – B", "sport": "football", "league": "Liga",
                         "home": "A", "away": "B", "start": 1_700_000_100,
                         "first_seen": 1_700_000_000, "profit_pct": 1.0,
                         "identity_verified": True, "settlement_status": "manual",
                         "legs": legs, "raw": {}},
    }
    payload.update(extra)
    return payload


def _expect(store_call, code, status=None):
    try:
        store_call()
    except BetError as exc:
        assert exc.code == code, f"{exc.code} != {code}"
        if status is not None:
            assert exc.status == status, f"{exc.status} != {status}"
        return exc
    raise AssertionError(f"čakal BetError {code}")


def run():
    clock = [1_700_000_000.0]
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "state.json")
        store = BetStore(path, now=lambda: clock[0])

        # prázdne úložisko
        assert set(store.balances()["balances"]) == set(BOOK_KEYS)
        assert store.snapshot()["bets"] == []

        # ručný zostatok: available + reserved = balance
        store.set_available("fortuna", 200.0, "test")
        store.set_available("tipsport", 50.0)
        assert store.balances()["balances"]["fortuna"]["available_eur"] == 200.0
        _expect(lambda: store.set_available("xx", 1), "invalid_payload", 422)
        _expect(lambda: store.set_available("fortuna", -1), "invalid_payload", 422)
        _expect(lambda: store.set_available("fortuna", math.nan), "invalid_payload", 422)

        # pridanie: rezervácia a serverový prepočet (21 × 2,0 = 42; 20 × 2,1 = 42)
        bet, created = store.add_bet(_payload())
        assert created is True and bet["status"] == "pending"
        assert bet["legs"][0]["payout_eur"] == 42.0 and bet["legs"][1]["payout_eur"] == 42.0
        assert bet["total_stake_eur"] == 41.0 and bet["expected_profit_eur"] == 1.0
        bals = store.balances()["balances"]
        assert bals["fortuna"]["reserved_eur"] == 20.0
        assert bals["fortuna"]["available_eur"] == 180.0
        assert bals["tipsport"]["available_eur"] == 29.0

        # duplikát podľa client_request_id → rovnaký záznam, bez dvojitej rezervácie
        again, created = store.add_bet(_payload())
        assert created is False and again["id"] == bet["id"]
        # rovnaké client_request_id s inými vkladmi nie je duplikát, ale chyba
        _expect(lambda: store.add_bet(_payload(stakes=(25.0, 26.0))), "invalid_payload", 422)
        assert store.balances()["balances"]["fortuna"]["reserved_eur"] == 20.0

        # rovnaká príležitosť+epizóda → 409 already_tracked
        _expect(lambda: store.add_bet(_payload(client_request_id="req-2")), "already_tracked", 409)

        # server nikdy neprijme neoverenú zhodu ani stratovú kombináciu (UI brány sa dajú obísť priamym POST)
        unv = _payload(key="opp-unv", client_request_id="req-unv")
        unv["opportunity"]["identity_verified"] = False
        _expect(lambda: store.add_bet(unv), "not_actionable", 422)
        _expect(lambda: store.add_bet(_payload(key="opp-loss", client_request_id="req-loss", stakes=(20.0, 19.0))), "not_profitable", 422)

        # nedostatok zostatku → 422 s shortfalls (iné kreslo nepridá)
        store.set_available("nike", 10.0)
        p2 = _payload(key="opp-2", books=("nike", "stake"), client_request_id="req-3",
                      episode=124.0, stakes=(20.0, 21.0))
        exc = _expect(lambda: store.add_bet(p2), "insufficient_balance", 422)
        assert exc.extra["shortfalls"][0]["book"] == "nike"
        p2["allow_overdraw"] = True
        bet2, created = store.add_bet(p2)
        assert created is True
        store.cancel(bet2["id"], "test")
        assert store.balances()["balances"]["nike"]["available_eur"] == 10.0

        # vyhodnotenie vyžaduje potvrdenie; won → zisk +1, rezervácia uvoľnená
        _expect(lambda: store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], False),
                "confirmation_required", 422)
        _expect(lambda: store.settle(bet["id"], [{"result": "won"}], True), "invalid_payload", 422)
        _expect(lambda: store.settle("bt_xxxx", [{"result": "won"}, {"result": "lost"}], True),
                "not_found", 404)
        settled = store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], True)
        assert settled["status"] == "settled" and settled["result"] == "won"
        assert settled["actual_profit_eur"] == 1.0
        assert settled["legs"][0]["actual_payout_eur"] == 42.0
        assert settled["legs"][1]["actual_payout_eur"] == 0.0
        bals = store.balances()["balances"]
        assert bals["fortuna"]["balance_eur"] == 222.0 and bals["fortuna"]["reserved_eur"] == 0.0
        assert bals["tipsport"]["balance_eur"] == 29.0
        _expect(lambda: store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], True),
                "already_settled", 409)
        _expect(lambda: store.cancel(bet["id"]), "not_pending", 409)

        # void/lost/even + všetky void
        cases = [
            (("void", "lost"), "lost"),
            (("won", "won"), "won"),
            (("void", "void"), "void"),
        ]
        for idx, (results, expected) in enumerate(cases):
            bidx, _ = store.add_bet(_payload(
                key=f"opp-void-{idx}", episode=200.0 + idx,
                client_request_id=f"req-void-{idx}", stakes=(10.0, 10.5)))
            done = store.settle(bidx["id"], [{"result": r} for r in results], True)
            assert done["result"] == expected, (results, done["result"])
            if results == ("won", "won"):
                assert done["actual_profit_eur"] == 21.5  # 21 + 21 − 20,5
        store.set_available("nike", 500.0)
        store.set_available("tipos", 500.0)
        store.set_available("tipsport", 500.0)

        # 3-nohový záznam
        bet3, _ = store.add_bet(_payload(
            key="opp-3", books=("fortuna", "nike", "tipos"), prices=(3.6, 3.7, 2.9),
            stakes=(10.0, 10.0, 12.0), client_request_id="req-3leg", episode=400.0))
        assert len(bet3["legs"]) == 3 and bet3["total_stake_eur"] == 32.0
        assert bet3["worst_payout_eur"] == 34.8 and bet3["expected_profit_eur"] == 2.8
        done3 = store.settle(bet3["id"], [{"result": "won"}, {"result": "lost"}, {"result": "void"}], True)
        assert done3["actual_profit_eur"] == 16.0  # 36 + 0 + 12 − 32

        # zaokrúhlenie centov: 9,01 × 2,08 = 18,7408 → 18,74
        cents, _ = store.add_bet(_payload(key="opp-cents", episode=500.0,
                                          client_request_id="req-cents", prices=(2.08, 2.08),
                                          stakes=(9.01, 9.0)))
        assert cents["legs"][0]["payout_eur"] == 18.74
        assert cents["legs"][1]["payout_eur"] == 18.72
        assert cents["total_stake_eur"] == 18.01

        # neplatné vstupy
        _expect(lambda: store.add_bet(_payload(key="opp-bad", client_request_id="b1", prices=(1.0, 2.0))),
                "invalid_payload", 422)
        _expect(lambda: store.add_bet(_payload(key="opp-bad", client_request_id="b2", stakes=(0.0, 10.0))),
                "invalid_payload", 422)
        bad = _payload(key="opp-bad2", client_request_id="b3")
        bad["opportunity"]["legs"] = bad["opportunity"]["legs"][:1]
        _expect(lambda: store.add_bet(bad), "invalid_payload", 422)
        bad2 = _payload(key="opp-bad3", client_request_id="b4")
        bad2["stakes_eur"] = [10.0]
        _expect(lambda: store.add_bet(bad2), "invalid_payload", 422)
        bad3 = _payload(key="opp-bad4", client_request_id="b5")
        bad3["opportunity"]["legs"][0]["book"] = "xxx"
        bad3["opportunity"]["legs"][0]["bookmaker"] = "XXX"
        _expect(lambda: store.add_bet(bad3), "invalid_payload", 422)
        bad4 = _payload(key="opp-bad5", client_request_id="b6",
                        calc={"basis": "market_outcomes", "total_eur": 999.0})
        _expect(lambda: store.add_bet(bad4), "invalid_payload", 422)

        # reštart: reopen zachová bety, zostatky aj log; pending rezervácia drží
        before = store.balances()
        reopened = BetStore(path, now=lambda: clock[0])
        after = reopened.balances()
        assert after["balances"] == before["balances"]
        assert after["log"] == before["log"]
        assert len(reopened.snapshot()["bets"]) == len(store.snapshot()["bets"])
        pending = [b for b in reopened.snapshot()["bets"] if b["status"] == "pending"]
        assert pending and pending[0]["id"] == cents["id"]
        assert reopened.balances()["balances"]["fortuna"]["reserved_eur"] >= 9.01

        # seed demo: deterministické, konzistentné, druhý beh nič nepridá
        demo_path = os.path.join(tmp, "demo.json")
        demo = BetStore(demo_path, now=lambda: 1_700_000_000.0)
        count = seed_demo(demo)
        assert count == len(demo.snapshot()["bets"]) >= 25
        assert seed_demo(demo) == 0
        snap = demo.snapshot()
        assert all(b["source"] == "preview-demo" for b in snap["bets"])
        assert any(b["status"] == "pending" for b in snap["bets"])
        for book, bal in snap["balances"].items():
            assert abs(bal["balance_eur"] - bal["reserved_eur"] - bal["available_eur"]) < 0.005
        books_used = {leg["book"] for b in snap["bets"] for leg in b["legs"]}
        assert books_used == set(BOOK_KEYS), books_used
        demo2 = BetStore(demo_path, now=lambda: 1_700_000_000.0)
        assert demo2.snapshot()["balances"] == snap["balances"]
        assert len(demo2.snapshot()["bets"]) == len(snap["bets"])

    print("BetTracker testy prešli ✅")


if __name__ == "__main__":
    run()
