"""Offline unit tests for BetTracker Pro Feature 4: Expected vs. Realized P/L Attribution."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from . import bettracker_attribution as AT
from .bettracker_store import BetError

TZ = ZoneInfo("Europe/Bratislava")
US = 1_000_000


def local_us(y, m, d, hh=12, mm=0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp() * US)


DDL = """
CREATE TABLE accounts(id TEXT PRIMARY KEY, book TEXT NOT NULL, alias TEXT NOT NULL,
 currency TEXT NOT NULL, scale INTEGER NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
 reconciled_us INTEGER) STRICT;
CREATE TABLE operations(id TEXT PRIMARY KEY, origin TEXT NOT NULL, key TEXT, scanner_first_seen REAL,
 inspector_since REAL, parent TEXT, fingerprint TEXT, state TEXT NOT NULL, version INTEGER NOT NULL,
 created_us INTEGER NOT NULL, approved_plan INTEGER, snapshot TEXT NOT NULL, closed_us INTEGER) STRICT;
CREATE TABLE plans(op TEXT NOT NULL, rev INTEGER NOT NULL, created_us INTEGER NOT NULL,
 deadline_us INTEGER NOT NULL, consent_hash TEXT NOT NULL, rules TEXT NOT NULL,
 allocation TEXT NOT NULL, scenarios TEXT NOT NULL, sequence TEXT NOT NULL, PRIMARY KEY(op, rev)) STRICT;
CREATE TABLE tickets(id TEXT PRIMARY KEY, op TEXT NOT NULL, ordinal INTEGER NOT NULL,
 account TEXT NOT NULL, plan_rev INTEGER, native TEXT NOT NULL,
 planned_minor INTEGER, planned_odds TEXT, submission TEXT NOT NULL, result TEXT NOT NULL,
 prepare_id TEXT, external_id TEXT, submitted_us INTEGER, accepted_us INTEGER, accepted_minor INTEGER,
 accepted_odds TEXT, decided_us INTEGER, version INTEGER NOT NULL, UNIQUE(op, ordinal)) STRICT;
CREATE TABLE attempts(id TEXT PRIMARY KEY, ticket TEXT NOT NULL UNIQUE,
 intent_us INTEGER, submitted_us INTEGER, declared_minor INTEGER, declared_odds TEXT, upper_minor INTEGER,
 intent_until_us INTEGER, attempted_minor INTEGER, decided_us INTEGER, proof_hash TEXT NOT NULL,
 provider_state TEXT) STRICT;
CREATE TABLE events(seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
 n INTEGER NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, op TEXT, ticket TEXT, account TEXT,
 effective_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL, evidence TEXT NOT NULL,
 data TEXT NOT NULL, reverses INTEGER, UNIQUE(request_id, n)) STRICT;
CREATE TABLE entries(seq INTEGER NOT NULL, line INTEGER NOT NULL,
 account TEXT NOT NULL, ticket TEXT, kind TEXT NOT NULL, cash INTEGER NOT NULL, held INTEGER NOT NULL,
 open_cost INTEGER NOT NULL, turnover INTEGER NOT NULL, settled_cost INTEGER NOT NULL, pnl INTEGER NOT NULL,
 PRIMARY KEY(seq, line)) STRICT;
CREATE TABLE reviews(id TEXT PRIMARY KEY, op TEXT, ticket TEXT, account TEXT, reason TEXT NOT NULL,
 opened_seq INTEGER NOT NULL, resolved_seq INTEGER, due_us INTEGER) STRICT;
CREATE TABLE holds(ticket TEXT PRIMARY KEY, kind TEXT NOT NULL, amount INTEGER NOT NULL,
 created_us INTEGER NOT NULL, deadline_us INTEGER) STRICT;
"""


class AttrFx:
    def __init__(self):
        self.db = memory_db()
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DDL)
        self.seq = 0
        self.t0 = local_us(2026, 12, 10, 12, 0)
        self.account("a1", "fortuna", "EUR", 2)
        self.account("a2", "nike", "EUR", 2)

    def account(self, aid, book, cur="EUR", scale=2):
        self.db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,'active',1,NULL)",
            (aid, book, aid.upper(), cur, scale),
        )

    def op_with_plan(
        self,
        oid,
        *,
        stakes=(4760, 5236),
        odds=("2.2", "2.0"),
        det_profit_pct=4.80,
        worst_minor=476,
        best_minor=476,
        state="fully_settled",
        created_us=None,
        accounts=("a1", "a2"),
    ):
        c_us = created_us or self.t0
        snap = {
            "sport": "football",
            "home": "Slovan",
            "away": "Trnava",
            "canonical_market": "totals_2.5",
            "profit": det_profit_pct,
            "legs": [
                {"bookmaker": "FortunaSK", "outcome": "over", "price": float(odds[0])},
                {"bookmaker": "NikeSK", "outcome": "under", "price": float(odds[1])},
            ],
        }
        self.db.execute(
            "INSERT INTO operations VALUES (?,?,?,NULL,NULL,NULL,NULL,?,1,?,1,?,NULL)",
            (oid, "scanner", oid, state, c_us, json.dumps(snap)),
        )
        alloc = {
            "stakes_minor": list(stakes),
            "total_minor": sum(stakes),
            "worst_minor": worst_minor,
            "payouts_minor": [int(round(stakes[0] * float(odds[0]))), int(round(stakes[1] * float(odds[1])))],
        }
        scen = {"worst_minor": worst_minor, "best_minor": best_minor, "payouts_minor": alloc["payouts_minor"]}
        self.db.execute(
            "INSERT INTO plans VALUES (?,1,?,?,?, ?,?,?,?)",
            (oid, c_us, c_us + 60 * US, "a" * 64, json.dumps({"accounts": list(accounts)}),
             json.dumps(alloc), json.dumps(scen), json.dumps([0, 1])),
        )
        tids = []
        for idx, (aid, st, od) in enumerate(zip(accounts, stakes, odds)):
            tid = f"{oid}-t{idx}"
            tids.append(tid)
            self.db.execute(
                "INSERT INTO tickets VALUES (?,?,?,?,1,?,?,?,'planned','none',NULL,NULL,NULL,NULL,NULL,NULL,NULL,1)",
                (tid, oid, idx, aid, json.dumps({"outcome": "over" if idx == 0 else "under"}), st, od),
            )
        return tids

    def ev(self, kind, eff_us, account, ticket, op, data=None, entries=()):
        self.seq += 1
        s = self.seq
        self.db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,'owner',?,?,?,?,?,?,?,NULL)",
            (s, f"e-{s}", f"r-{s}", 0, kind, op, ticket, account, eff_us, eff_us,
             json.dumps({"type": "operator_receipt", "reference": f"doc-{s}", "at_us": eff_us}),
             json.dumps(data or {})),
        )
        for idx, en in enumerate(entries):
            row = dict(kind=kind, cash=0, held=0, open_cost=0, turnover=0, settled_cost=0, pnl=0, ticket=ticket)
            row.update(en)
            self.db.execute(
                "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (s, idx, account, row["ticket"], row["kind"], row["cash"], row["held"],
                 row["open_cost"], row["turnover"], row["settled_cost"], row["pnl"]),
            )
        return s

    def accept_leg(self, oid, tid, aid, minor, odds, at_us):
        return self.ev(
            "accept", at_us, aid, tid, oid,
            data={"external_id": f"ext-{tid}", "accepted_minor": minor, "accepted_odds": odds, "accepted_us": at_us},
            entries=[{"kind": "accept", "cash": -minor, "open_cost": minor, "turnover": minor}],
        )

    def settle_win(self, oid, tid, aid, cost, gross, fee, at_us, *, result="won"):
        dseq = self.ev("decision", at_us, aid, tid, oid,
                       data={"result": result, "cost_minor": cost, "decided_us": at_us})
        cseq = self.ev(
            "credit", at_us + 1000, aid, tid, oid,
            data={"decision_seq": dseq, "cost_minor": cost, "gross_minor": gross, "fee_minor": fee,
                  "credited_us": at_us + 1000, "result": result},
            entries=[{"kind": "credit", "cash": gross - fee, "open_cost": -cost,
                      "settled_cost": cost, "pnl": gross - fee - cost}],
        )
        return dseq, cseq

    def settle_loss(self, oid, tid, aid, cost, at_us):
        return self.ev(
            "decision", at_us, aid, tid, oid,
            data={"result": "lost", "cost_minor": cost, "decided_us": at_us},
            entries=[{"kind": "credit", "cash": 0, "open_cost": -cost, "settled_cost": cost, "pnl": -cost}],
        )


def _assert_reconciles(item):
    assert item["status"] == "settled", item
    assert isinstance(item["final_pnl_minor"], int)
    assert isinstance(item["buckets"], dict)
    assert set(item["buckets"]) == set(AT.BUCKET_KEYS)
    if item["delta_plan_to_actual_minor"] is not None:
        assert sum(item["buckets"].values()) == item["delta_plan_to_actual_minor"], (
            item["op_id"], item["buckets"], item["delta_plan_to_actual_minor"]
        )
        assert item["plan_expected_profit_minor"] + sum(item["buckets"].values()) == item["final_pnl_minor"]


@with_databases
def test_clean_settled_and_multi_factor_exact_reconciliation():
    fx = AttrFx()
    t = fx.t0

    # Op 1: Clean win at exact plan (4760 @ 2.2 = 10472, 5236 @ 2.0 = 10472, total 9996, expected +476)
    t0, t1 = fx.op_with_plan("op-clean", created_us=t)
    fx.accept_leg("op-clean", t0, "a1", 4760, "2.2", t + 10 * US)
    fx.accept_leg("op-clean", t1, "a2", 5236, "2.0", t + 20 * US)
    fx.settle_win("op-clean", t0, "a1", 4760, 10472, 0, t + 100 * US)
    fx.settle_loss("op-clean", t1, "a2", 5236, t + 110 * US)

    # Op 2: Multi-factor! Capped stake (4760 -> 2000), odds drift (2.2 -> 2.1), +1c rounding, fee 25c
    # Actual gross on winning leg = floor(2000 * 2.1) + 1 = 4201, fee 25 -> leg0 pnl = +2176
    # Leg1 lost 5236 -> total final_pnl = 2176 - 5236 = -3060; delta vs plan 476 = -3536
    u0, u1 = fx.op_with_plan("op-multi", created_us=t + 200 * US)
    fx.accept_leg("op-multi", u0, "a1", 2000, "2.1", t + 210 * US)
    fx.accept_leg("op-multi", u1, "a2", 5236, "2.0", t + 220 * US)
    fx.settle_win("op-multi", u0, "a1", 2000, 4201, 25, t + 300 * US)
    fx.settle_loss("op-multi", u1, "a2", 5236, t + 310 * US)

    # Op 3: Partial execution (leg 0 accepted & lost 4760, leg 1 rejected)
    p0, p1 = fx.op_with_plan("op-partial", created_us=t + 400 * US)
    fx.accept_leg("op-partial", p0, "a1", 4760, "2.2", t + 410 * US)
    fx.ev("reject", t + 420 * US, "a2", p1, "op-partial", data={"reason": "limit_exceeded", "attempted_minor": 5236})
    fx.settle_loss("op-partial", p0, "a1", 4760, t + 500 * US)

    # Op 4: Single-leg void (leg 0 voided, leg 1 lost 5236) -> refund_void = -5712
    v0, v1 = fx.op_with_plan("op-void", created_us=t + 600 * US)
    fx.accept_leg("op-void", v0, "a1", 4760, "2.2", t + 610 * US)
    fx.accept_leg("op-void", v1, "a2", 5236, "2.0", t + 620 * US)
    fx.settle_win("op-void", v0, "a1", 4760, 4760, 0, t + 700 * US, result="void")
    fx.settle_loss("op-void", v1, "a2", 5236, t + 710 * US)

    # Op 5: Cash-out (leg 0 cashed out for 8000 with 100 fee; leg 1 lost 5236) -> settlement_variance + fees
    c0, c1 = fx.op_with_plan("op-cashout", created_us=t + 800 * US)
    fx.accept_leg("op-cashout", c0, "a1", 4760, "2.2", t + 810 * US)
    fx.accept_leg("op-cashout", c1, "a2", 5236, "2.0", t + 820 * US)
    fx.settle_win("op-cashout", c0, "a1", 4760, 8000, 100, t + 900 * US, result="cash_out")
    fx.settle_loss("op-cashout", c1, "a2", 5236, t + 910 * US)

    rep = AT.attribution_report(fx.db, {}, t + 2000 * US)
    by_id = {x["op_id"]: x for x in rep["items"]}

    for item in by_id.values():
        _assert_reconciles(item)

    # Op 1 clean
    clean = by_id["op-clean"]
    assert clean["detection_expected_profit_minor"] == 480  # 4.80% of 9996 = 479.808 -> 480
    assert clean["plan_expected_profit_minor"] == 476
    assert clean["final_pnl_minor"] == 476
    assert clean["delta_detection_to_plan_minor"] == -4
    assert all(v == 0 for v in clean["buckets"].values()), clean["buckets"]

    # Op 2 multi-factor exact bucket values
    multi = by_id["op-multi"]
    assert multi["final_pnl_minor"] == -3060
    assert multi["buckets"]["capped_reduced_stake"] == -3312
    assert multi["buckets"]["odds_drift"] == -200
    assert multi["buckets"]["rounding"] == 1
    assert multi["buckets"]["fees_deductions"] == -25
    assert multi["buckets"]["unexplained_variance"] == 0

    # Op 3 partial execution
    part = by_id["op-partial"]
    assert part["final_pnl_minor"] == -4760
    assert part["buckets"]["partial_execution"] == -5236
    assert part["buckets"]["unexplained_variance"] == 0

    # Op 4 refund/void
    vd = by_id["op-void"]
    assert vd["final_pnl_minor"] == -5236
    assert vd["buckets"]["refund_void"] == -5712
    assert vd["buckets"]["unexplained_variance"] == 0

    # Op 5 cash-out
    co = by_id["op-cashout"]
    assert co["final_pnl_minor"] == (8000 - 100 - 4760) - 5236  # -2096
    assert co["buckets"]["fees_deductions"] == -100
    assert co["buckets"]["settlement_variance"] == 8000 - 10472  # -2472
    assert co["buckets"]["unexplained_variance"] == 0

    # Aggregate summary reconciles to the exact cent!
    summ = rep["summary_by_currency"][0]
    assert summ["settled_ops_count"] == 5 and summ["unsettled_ops_count"] == 0
    assert sum(summ["buckets"].values()) == summ["total_delta_vs_plan_minor"]
    assert summ["plan_expected_profit_minor"] + summ["total_delta_vs_plan_minor"] == summ["actual_realized_pnl_minor"]


@with_databases
def test_unsettled_ops_never_display_final_pnl():
    fx = AttrFx()
    t = fx.t0

    # Case A: Open accepted legs (one settled, one still open)
    a0, a1 = fx.op_with_plan("op-open", state="all_accepted", created_us=t)
    fx.accept_leg("op-open", a0, "a1", 4760, "2.2", t + 10 * US)
    fx.accept_leg("op-open", a1, "a2", 5236, "2.0", t + 20 * US)
    fx.settle_win("op-open", a0, "a1", 4760, 10472, 0, t + 50 * US)  # leg 1 still open!

    # Case B: Settled decision waiting for credit (`credit_pending`)
    b0, b1 = fx.op_with_plan("op-unpaid", state="all_accepted", created_us=t + 100 * US)
    fx.accept_leg("op-unpaid", b0, "a1", 4760, "2.2", t + 110 * US)
    fx.accept_leg("op-unpaid", b1, "a2", 5236, "2.0", t + 120 * US)
    fx.ev("decision", t + 130 * US, "a1", b0, "op-unpaid",
          data={"result": "won", "cost_minor": 4760, "decided_us": t + 130 * US})
    fx.settle_loss("op-unpaid", b1, "a2", 5236, t + 140 * US)

    # Case C: Unknown submission
    u0, u1 = fx.op_with_plan("op-unknown", state="submission_unknown", created_us=t + 200 * US)
    fx.accept_leg("op-unknown", u0, "a1", 4760, "2.2", t + 210 * US)
    fx.ev("unknown", t + 220 * US, "a2", u1, "op-unknown",
          data={"reason": "timeout", "upper_minor": 5236}, entries=[{"kind": "unknown", "held": 5236}])

    # Case D: Partial reopen dispute (reopen_pending)
    r0, r1 = fx.op_with_plan("op-dispute", state="recovery_required", created_us=t + 300 * US)
    fx.accept_leg("op-dispute", r0, "a1", 4760, "2.2", t + 310 * US)
    fx.accept_leg("op-dispute", r1, "a2", 5236, "2.0", t + 320 * US)
    _, cr_seq = fx.settle_win("op-dispute", r0, "a1", 4760, 10472, 0, t + 330 * US)
    fx.settle_loss("op-dispute", r1, "a2", 5236, t + 340 * US)
    fx.ev("decision", t + 350 * US, "a1", r0, "op-dispute",
          data={"result": "won", "cost_minor": 4760, "decided_us": t + 350 * US,
                "reopens_seq": cr_seq, "reopen_pending": True, "debit_minor": 1000},
          entries=[{"kind": "reopen_debit", "cash": -1000}])

    rep = AT.attribution_report(fx.db, {}, t + 1000 * US)
    assert len(rep["items"]) == 4
    for item in rep["items"]:
        assert item["status"] == "unsettled", item
        assert item["final_pnl_minor"] is None, item
        assert item["delta_plan_to_actual_minor"] is None, item
        assert item["buckets"] is None, item
        assert item["settled_us"] is None, item

    summ = rep["summary_by_currency"][0]
    assert summ["settled_ops_count"] == 0
    assert summ["unsettled_ops_count"] == 4
    assert summ["actual_realized_pnl_minor"] == 0
    assert all(v == 0 for v in summ["buckets"].values())


@with_databases
def test_pinned_as_of_seq_transitions_unsettled_to_settled():
    fx = AttrFx()
    t = fx.t0
    t0, t1 = fx.op_with_plan("op-pin", created_us=t)
    fx.accept_leg("op-pin", t0, "a1", 4760, "2.2", t + 10 * US)
    s_open = fx.accept_leg("op-pin", t1, "a2", 5236, "2.0", t + 20 * US)
    fx.settle_win("op-pin", t0, "a1", 4760, 10472, 0, t + 100 * US)
    fx.settle_loss("op-pin", t1, "a2", 5236, t + 110 * US)

    before = AT.attribution_report(fx.db, {"op": "op-pin", "as_of_seq": s_open}, t + 500 * US)
    assert before["items"][0]["status"] == "unsettled"
    assert before["items"][0]["final_pnl_minor"] is None
    assert before["items"][0]["buckets"] is None

    after = AT.attribution_report(fx.db, {"op": "op-pin"}, t + 500 * US)
    assert after["items"][0]["status"] == "settled"
    assert after["items"][0]["final_pnl_minor"] == 476
    _assert_reconciles(after["items"][0])

    try:
        AT.attribution_report(fx.db, {"bad": "x"}, t + 500 * US)
        raise AssertionError("Expected BetError")
    except BetError as exc:
        assert exc.status == 400


@with_databases
def test_plan_fallback_extra_recovery_leg_and_missing_planned_odds():
    """P1-1 regression: fallback branch reconciles to (final_pnl - plan_expected_profit)."""
    fx = AttrFx()
    t = fx.t0

    # Case 1: 2-leg plan (expected +476) + extra 3rd recovery ticket (len(op_tickets) != len(plan_stakes))
    t0, t1 = fx.op_with_plan("op-extra-leg", worst_minor=476, best_minor=476, created_us=t)
    t2 = "op-extra-leg-t2"
    fx.db.execute(
        "INSERT INTO tickets VALUES (?,?,?,?,NULL,?,?,?,'planned','none',NULL,NULL,NULL,NULL,NULL,NULL,NULL,1)",
        (t2, "op-extra-leg", 2, "a1", json.dumps({"outcome": "over"}), 1000, "2.0"),
    )
    fx.accept_leg("op-extra-leg", t0, "a1", 4760, "2.2", t + 10 * US)
    fx.accept_leg("op-extra-leg", t1, "a2", 5236, "2.0", t + 20 * US)
    fx.accept_leg("op-extra-leg", t2, "a1", 1000, "2.0", t + 30 * US)
    fx.settle_win("op-extra-leg", t0, "a1", 4760, 10472, 20, t + 100 * US)
    fx.settle_loss("op-extra-leg", t1, "a2", 5236, t + 110 * US)
    fx.settle_win("op-extra-leg", t2, "a1", 1000, 2000, 0, t + 120 * US)

    # Case 2: 2-leg plan (expected +476) where one ticket AND snapshot leg lack planned_odds
    m0, m1 = fx.op_with_plan("op-missing-odds", worst_minor=476, best_minor=476, created_us=t + 200 * US)
    fx.db.execute("UPDATE tickets SET planned_odds=NULL WHERE id=?", (m1,))
    snap_no_price = json.loads(fx.db.execute("SELECT snapshot FROM operations WHERE id='op-missing-odds'").fetchone()[0])
    snap_no_price["legs"][1].pop("price", None)
    fx.db.execute("UPDATE operations SET snapshot=? WHERE id='op-missing-odds'", (json.dumps(snap_no_price),))
    fx.accept_leg("op-missing-odds", m0, "a1", 4760, "2.2", t + 210 * US)
    fx.accept_leg("op-missing-odds", m1, "a2", 5236, "2.0", t + 220 * US)
    fx.settle_win("op-missing-odds", m0, "a1", 4760, 10472, 10, t + 300 * US)
    fx.settle_loss("op-missing-odds", m1, "a2", 5236, t + 310 * US)

    rep = AT.attribution_report(fx.db, {}, t + 1000 * US)
    by_id = {x["op_id"]: x for x in rep["items"]}
    assert set(by_id) == {"op-extra-leg", "op-missing-odds"}
    for item in by_id.values():
        assert item["plan_expected_profit_minor"] == 476
        _assert_reconciles(item)
        assert sum(item["buckets"].values()) == item["delta_plan_to_actual_minor"]

    agg = rep["summary_by_currency"][0]
    assert agg["settled_ops_count"] == 2
    assert agg["plan_expected_profit_minor"] == 952
    assert sum(agg["buckets"].values()) == agg["total_delta_vs_plan_minor"], agg
    assert agg["plan_expected_profit_minor"] + agg["total_delta_vs_plan_minor"] == agg["actual_realized_pnl_minor"]


def run():
    test_clean_settled_and_multi_factor_exact_reconciliation()
    test_unsettled_ops_never_display_final_pnl()
    test_pinned_as_of_seq_transitions_unsettled_to_settled()
    test_plan_fallback_extra_recovery_leg_and_missing_planned_odds()
    print("tests_bettracker_attribution OK")


if __name__ == "__main__":
    run()
