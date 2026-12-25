"""Testy BetTrackera: python -m surebet.inspector.redesign.tests_bettracker"""
from __future__ import annotations

import copy
import json
import math
import os
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from .bettracker_store import BOOK_KEYS, BetError, BetStore, seed_demo
from ...models import CONFIRMED


_ROWS = {}


def _resolve(key, episode, now):
    return _ROWS.get((key, episode))


def _leg(book, price, selection="Domáci"):
    return {"bookmaker": book, "family": book, "book": book, "outcome": selection,
            "price": price, "event_name": "A – B", "home": "A", "away": "B",
            "competition": "Liga", "start_at": 1_700_000_100,
            "source": book, "trace": f"{book}|winner|{selection}",
            "updated": 1_699_999_999, "expires": 1_700_000_100,
            "fixture": f"{book}:event", "market_id": "winner", "selection_id": selection,
            "market_name": "Víťaz zápasu", "selection_name": selection, "url": None}


def _payload(key="opp-1", books=("fortuna", "tipsport"), prices=(2.1, 2.0),
             stakes=(20.0, 21.0), client_request_id="req-1", episode=123.0, calc=None, **extra):
    outcomes = ("home", "away") if len(books) == 2 else ("home", "draw", "away")
    sport = "tennis" if len(books) == 2 else "soccer"
    legs = [_leg(book, price, outcome) for book, price, outcome in zip(books, prices, outcomes)]
    row = {"key": key, "first_seen": episode, "market": "Víťaz zápasu", "canonical_market": "h2h",
           "live": False, "profit": 1.0, "expires_at": 1_700_000_030, "identity_verified": True,
           "settlement": "verified", "klass": CONFIRMED, "sport": sport, "league": "Liga",
           "home": "A", "away": "B", "start": "2023-11-14T22:15:00+00:00", "legs": legs}
    _ROWS[(key, episode)] = row
    payload = {
        "client_request_id": client_request_id, "allow_overdraw": False,
        "stakes_eur": list(stakes), "calc": calc,
        "opportunity": {"key": key, "episode": episode, "market": row["market"],
                         "label": "A – B", "sport": sport, "league": "Liga",
                         "home": "A", "away": "B", "start": 1_700_000_100,
                         "first_seen": 1_700_000_000, "profit_pct": 1.0,
                         "identity_verified": True, "settlement_status": "compatible",
                         "legs": copy.deepcopy(legs), "raw": copy.deepcopy(row)},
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
        path = os.path.join(tmp, "state.sqlite3")
        store = BetStore(path, now=lambda: clock[0], resolve=_resolve)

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
        _expect(lambda: store.add_bet(_payload(stakes=(25.0, 26.0))), "idempotency_conflict", 409)
        assert store.balances()["balances"]["fortuna"]["reserved_eur"] == 20.0

        # rovnaká príležitosť+epizóda → 409 already_tracked
        _expect(lambda: store.add_bet(_payload(client_request_id="req-2")), "already_tracked", 409)

        # server nikdy neprijme neoverenú zhodu ani stratovú kombináciu (UI brány sa dajú obísť priamym POST)
        unv = _payload(key="opp-unv", client_request_id="req-unv")
        _ROWS[("opp-unv", 123.0)]["identity_verified"] = False
        _expect(lambda: store.add_bet(unv), "not_actionable", 422)
        _expect(lambda: store.add_bet(_payload(key="opp-loss", client_request_id="req-loss", stakes=(20.0, 19.0))), "not_profitable", 422)

        # nedostatok zostatku → 422 s shortfalls (iné kreslo nepridá)
        store.set_available("nike", 10.0)
        p2 = _payload(key="opp-2", books=("nike", "stake"), client_request_id="req-3",
                      episode=124.0, stakes=(20.0, 21.0))
        exc = _expect(lambda: store.add_bet(p2), "insufficient_balance", 422)
        assert exc.extra["shortfalls"][0]["book"] == "nike"
        p2["allow_overdraw"] = True
        _expect(lambda: store.add_bet(p2), "insufficient_balance", 422)
        store.set_available("nike", 20)
        store.set_available("stake", 21)
        bet2, _ = store.add_bet(p2)
        cancelled = store.cancel(bet2["id"], "test")
        assert store.add_bet(p2) == (cancelled, False)
        assert store.balances()["balances"]["nike"]["available_eur"] == 20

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
        assert store.settle(bet["id"], ["won", "lost"], True) == settled
        _expect(lambda: store.settle(bet["id"], ["lost", "won"], True), "already_settled", 409)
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
        _expect(lambda: store.add_bet(bad), "opportunity_changed", 409)
        bad2 = _payload(key="opp-bad3", client_request_id="b4")
        bad2["stakes_eur"] = [10.0]
        _expect(lambda: store.add_bet(bad2), "invalid_payload", 422)
        bad3 = _payload(key="opp-bad4", client_request_id="b5")
        bad3["opportunity"]["legs"][0]["bookmaker"] = "XXX"
        _expect(lambda: store.add_bet(bad3), "opportunity_changed", 409)
        bad4 = _payload(key="opp-bad5", client_request_id="b6",
                        calc={"basis": "market_outcomes", "total_eur": 999.0})
        _expect(lambda: store.add_bet(bad4), "invalid_payload", 422)

        # reštart: reopen zachová bety, zostatky aj log; pending rezervácia drží
        before = store.balances()
        reopened = BetStore(path, now=lambda: clock[0], resolve=_resolve)
        after = reopened.balances()
        assert after["balances"] == before["balances"]
        assert after["log"] == before["log"]
        assert len(reopened.snapshot()["bets"]) == len(store.snapshot()["bets"])
        pending = [b for b in reopened.snapshot()["bets"] if b["status"] == "pending"]
        assert pending and pending[0]["id"] == cents["id"]
        assert reopened.balances()["balances"]["fortuna"]["reserved_eur"] >= 9.01

        # seed demo: deterministické, konzistentné, druhý beh nič nepridá
        demo_path = os.path.join(tmp, "demo.sqlite3")
        demo = BetStore(demo_path, now=lambda: 1_700_000_000.0, demo=True)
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
        demo2 = BetStore(demo_path, now=lambda: 1_700_000_000.0, demo=True)
        assert demo2.snapshot()["balances"] == snap["balances"]
        assert len(demo2.snapshot()["bets"]) == len(snap["bets"])

    print("BetTracker testy prešli ✅")
    _durable()

def _durable():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "tracker.sqlite3"
        now = lambda: 1_700_000_000.0
        store = BetStore(path, now=now, resolve=_resolve)
        store.set_available("fortuna", 20)
        store.set_available("tipsport", 21)
        p1 = _payload(key="race-a", client_request_id="race-a", episode=101.012345678)
        p2 = _payload(key="race-b", client_request_id="race-b")
        start = threading.Barrier(2)

        def reserve(payload):
            independent = BetStore(path, now=now, resolve=_resolve)
            start.wait(timeout=5)
            try:
                return independent.add_bet(payload)[0]
            except BetError as exc:
                assert exc.code == "insufficient_balance", exc.code
                assert len(exc.extra["shortfalls"]) == 2
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(reserve, (p1, p2)))
        assert sum(bet is not None for bet in results) == 1
        bet = next(x for x in results if x)
        request = p1 if results[0] else p2
        before = store.snapshot()
        assert before["balances"]["fortuna"]["available_eur"] == 0
        assert [x["kind"] for x in before["log"]].count("reserve") == 2
        restarted = BetStore(path, now=now)
        assert restarted.add_bet(request) == (bet, False)  # autorita po reštarte chýba
        changed = copy.deepcopy(request)
        changed["opportunity"]["raw"]["legs"][0]["price"] = 2.2
        _expect(lambda: restarted.add_bet(changed), "idempotency_conflict", 409)

        legacy = root / "tracker.json"
        legacy_data = {**before, "log": list(reversed(before["log"]))}
        legacy.write_text(json.dumps(legacy_data))
        original = legacy.read_bytes()
        imported_path = root / "import.sqlite3"
        invalid_legacy = root / "broken.json"
        invalid_legacy.write_text(json.dumps({**legacy_data, "log": [
            *legacy_data["log"][:-1], {**legacy_data["log"][-1], "balance_after": 999}]}))
        invalid_bytes = invalid_legacy.read_bytes()
        try:
            BetStore(imported_path, now=now, legacy_path=invalid_legacy)
        except ValueError as exc:
            assert "audit" in str(exc)
        else:
            raise AssertionError("chybný import mal zlyhať pri zápise logu")
        assert invalid_legacy.read_bytes() == invalid_bytes
        # Rovnaký cieľ: predchádzajúci import musel vrátiť aj tiket, zostatky a migračnú značku.
        imported = BetStore(imported_path, now=now, legacy_path=legacy)
        assert imported.snapshot() == before
        assert legacy.read_bytes() == original
        _expect(lambda: imported.add_bet(request), "idempotency_conflict", 409)

        # Chyba pri druhom zápise logu musí vrátiť aj už vykonanú zmenu prvej stávkovky.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TRIGGER reject_settle BEFORE INSERT ON ledger_log
                          WHEN NEW.kind = 'settle' AND NEW.book = 'tipsport'
                          BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        try:
            restarted.settle(bet["id"], ["won", "lost"], True)
        except sqlite3.IntegrityError as exc:
            assert "simulated failure" in str(exc)
        else:
            raise AssertionError("zápis mal zlyhať")
        assert BetStore(path, now=now).snapshot() == before
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TRIGGER reject_settle")
        winning = {"result": "won", "actual_payout_eur": 41.73}
        _expect(lambda: restarted.settle(bet["id"], [
            winning, {"result": "lost", "actual_payout_eur": 0.01}], True), "invalid_payload", 422)
        _expect(lambda: restarted.settle(bet["id"], [
            {"result": "won", "actual_payout_eur": 41.731}, "lost"], True), "invalid_payload", 422)
        assert restarted.snapshot() == before
        settled = restarted.settle(bet["id"], [winning, "lost"], True)
        assert settled["legs"][0]["payout_eur"] == 42
        assert settled["legs"][0]["actual_payout_eur"] == 41.73
        assert settled["legs"][0]["actual_payout_manual"] is True
        assert settled["actual_profit_eur"] == 0.73
        after = BetStore(path, now=now).snapshot()
        reopened = BetStore(path, now=now)
        assert reopened.settle(bet["id"], [winning, "lost"], True) == settled
        _expect(lambda: reopened.settle(bet["id"], ["won", "lost"], True), "already_settled", 409)
        assert store.snapshot() == after
        assert after["balances"]["fortuna"]["available_eur"] == 41.73
        assert after["balances"]["tipsport"]["available_eur"] == 0
        # Chyby, ktoré nemenia celkové saldo, ale skreslia centy alebo históriu tiketu.
        completed_legacy = {**after, "log": list(reversed(after["log"]))}
        invalid_cases = (
            ("subcent_balance", lambda data: data["balances"]["fortuna"].update(balance_eur=41.731)),
            ("subcent_log", lambda data: data["log"][-1].update(delta_eur=-21.001)),
            ("foreign_ticket", lambda data: data["log"][-1].update(bet_id="other-ticket")),
            ("wrong_kind", lambda data: data["log"][-1].update(kind="cancel")),
            ("wrong_stake_log", lambda data: (
                data["log"][2].update(reserved_delta_eur=19),
                data["log"][4].update(reserved_delta_eur=-19))),
            ("wrong_payout", lambda data: (
                data["bets"][0]["legs"][0].update(actual_payout_eur=41.74),
                data["bets"][0].update(actual_profit_eur=0.74))),
            ("relabelled_as_cancelled", lambda data: data["bets"][0].update(status="cancelled")),
        )
        audit_path = root / "audit.sqlite3"
        for label, corrupt in invalid_cases:
            data = copy.deepcopy(completed_legacy)
            corrupt(data)
            invalid_legacy.write_text(json.dumps(data))
            try:
                BetStore(audit_path, now=now, legacy_path=invalid_legacy)
            except ValueError:
                pass
            else:
                raise AssertionError(f"migrácia neodmietla poškodenie: {label}")
        legacy_settled = root / "settled.json"
        legacy_settled.write_text(json.dumps(completed_legacy))
        assert BetStore(audit_path, now=now, legacy_path=legacy_settled).snapshot() == after

        _expect(lambda: imported.settle(bet["id"], [
            {"result": "refunded", "actual_payout_eur": 19.99}, "void"], True), "invalid_payload", 422)
        voided = imported.settle(bet["id"], [{"result": "refunded", "actual_payout_eur": 20}, "void"], True)
        assert voided["legs"][0]["result"] == "void"
        assert voided["legs"][0]["actual_payout_eur"] == 20
        assert imported.settle(bet["id"], ["void", "void"], True) == voided
        assert BetStore(imported_path, now=now, legacy_path=legacy).snapshot() == imported.snapshot()
        assert legacy.read_bytes() == original

        rejected = _payload(key="forged", client_request_id="forged")
        _expect(lambda: restarted.add_bet(rejected), "not_actionable", 422)
        _ROWS[("forged", 123.0)]["expires_at"] = now()
        _expect(lambda: store.add_bet(rejected), "not_actionable", 422)
        _ROWS[("forged", 123.0)]["expires_at"] += 1
        rejected["opportunity"]["raw"]["legs"][0]["selection_id"] = "wrong"
        _expect(lambda: store.add_bet(rejected), "opportunity_changed", 409)
        rejected = _payload(key="no-basis", client_request_id="no-basis")
        del _ROWS[("no-basis", 123.0)]["canonical_market"]
        rejected["opportunity"]["raw"]["canonical_market"] = "h2h"
        _expect(lambda: store.add_bet(rejected), "unsupported_payout_basis", 422)
        assert store.snapshot() == after

    print("Súbeh, migrácia, rollback a replay BetTrackera prešli")


if __name__ == "__main__":
    run()
