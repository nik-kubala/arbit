"""Offline unit tests for BetTracker Pro Feature 4: Expected vs. Realized P/L Attribution."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from ..tests_bettracker_flow import Flow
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
CREATE TABLE legacy_map(ticket TEXT PRIMARY KEY, status TEXT NOT NULL) STRICT;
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
        self.db.execute("UPDATE tickets SET submission='accepted' WHERE id=?", (tid,))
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


@contextmanager
def _flow(start_us):
    with tempfile.TemporaryDirectory() as tmp:
        f = Flow(tmp, t0=start_us // US)
        try:
            yield f
        finally:
            f.co.close()


def _external(f, ref):
    f.op = None
    f.op = f.act(
        "record_external", account=f.accounts[0], submission="accepted",
        snapshot=dict(sport="soccer", home="X", away="Y", canonical_market="moneyline"),
        native=dict(bookmaker="tipos", outcome="home", description=ref),
        details=dict(external_id=ref, accepted_minor=100, accepted_odds="2",
                     accepted_us=f.clock.us(), evidence=f.evidence(ref)),
    )["op"]
    return f.op


def test_partial_losses_complete_once_at_bratislava_midnight_in_either_order():
    for month, day, hours in ((3, 29, 23), (10, 25, 25)):
        start, end = local_us(2026, month, day, 0), local_us(2026, month, day + 1, 0)
        assert end - start == hours * 3600 * US
        dates = [f"2026-{month:02d}-{d}" for d in (day, day + 1, day + 2)]
        for times in ((end - 1, end), (end, end - 1)):
            with _flow(end - US) as f:
                _external(f, "split")
                f.clock.advance(2)
                for when in times:
                    loss = f.act("decision", 0, result="lost", cost_minor=50, decided_us=when,
                                 evidence=f.evidence(f"loss-{when}"))
                    assert loss["credited"]
                result = f.co.read("attribution", {})
                pin = result["as_of_seq"]
                # The two postings still belong to separate daily reports and drilldowns.
                for frm, to in zip(dates, dates[1:]):
                    scope = {"from": frm, "to": to, "as_of_seq": pin, "account": f.accounts[0]}
                    daily = f.co.read("report", dict(scope, period="day"))
                    ticket, = f.co.read("tickets", dict(scope, basis="credited"))["items"]
                    assert daily["totals_by_currency"][0]["pnl"] == ticket["period_pnl_minor"] == -50
                item, = result["items"]
                assert item["settled_us"] == end
                assert item["final_pnl_minor"] == sum(item["buckets"].values()) == -100
                earlier = f.co.read("attribution", {"from": dates[0], "to": dates[1]})
                assert earlier["items"] == earlier["summary_by_currency"] == []
                assert f.co.read("attribution", {"from": dates[1], "to": dates[2]}) == result


def test_corrected_refund_and_full_reopen_use_only_effective_times_and_fees():
    t = local_us(2026, 3, 30, 0)
    with _flow(t - US) as f:
        _external(f, "refund")
        f.clock.advance(2)
        d = f.act("decision", 0, result="refunded", cost_minor=100, decided_us=t - 2,
                  evidence=f.evidence("refund-decision"))
        credit = dict(decision_seq=d["seq"], cost_minor=100, gross_minor=100, fee_minor=1, credited_us=t + 9)
        paid = f.act("credit", 0, **credit, evidence=f.evidence("original"))
        original = f.co.read("attribution", {})
        corrected = f.act("correct", 0, target_seq=paid["seq"], reason="oprava dokladu",
                          replacement=dict(credit, fee_minor=3, credited_us=t - 1), evidence=f.evidence("updated"))
        refund = f.co.read("attribution", {})
        f.act("decision", 0, result="lost", cost_minor=100, decided_us=t, reopens_seq=corrected["seq"],
              debited_us=t + 1, debit_minor=97, evidence=f.evidence("debit"))
        reopened = f.co.read("attribution", {})
        for snapshot, when, fee, pnl in ((reopened, t + 1, 0, -100), (refund, t - 1, -3, -3),
                                         (original, t + 9, -1, -1)):
            item, = snapshot["items"]
            assert item["settled_us"] == when
            assert item["buckets"]["fees_deductions"] == fee
            assert item["final_pnl_minor"] == sum(item["buckets"].values()) == pnl
            assert f.co.read("attribution", {"as_of_seq": snapshot["as_of_seq"]}) == snapshot


def _check_reopen_chain(month, day, hours, *, third):
    h = 3600 * US
    midnight = local_us(2026, month, day, 0)
    start = local_us(2026, month, day - 1, 0)
    assert midnight - start == hours * h
    with _flow(start) as f:
        _external(f, "reopen-chain")
        f.clock.advance((hours + 4) * 3600)
        win = f.act("decision", 0, result="won", cost_minor=100, decided_us=midnight - 10 * h,
                    evidence=f.evidence("win"))
        paid = f.act("credit", 0, decision_seq=win["seq"], cost_minor=100, gross_minor=200,
                     fee_minor=2, credited_us=midnight - 9 * h, evidence=f.evidence("prize"))
        first = dict(result="void", cost_minor=100, decided_us=midnight - 7 * h,
                     reopens_seq=paid["seq"], debit_minor=198, debited_us=midnight + 2 * h)
        void = f.act("decision", 0, **first, evidence=f.evidence("void"))
        refund = f.act("credit", 0, decision_seq=void["seq"], cost_minor=100, gross_minor=100,
                       fee_minor=0, credited_us=midnight - 6 * h, evidence=f.evidence("refund"))
        # With three reopens the middle debit still fixes the day after correcting the first.
        second_debit = midnight + h if third else midnight - 4 * h
        loss = f.act("decision", 0, result="lost", cost_minor=100, decided_us=midnight - 5 * h,
                     reopens_seq=refund["seq"], debit_minor=100, debited_us=second_debit,
                     evidence=f.evidence("loss"))
        if third:
            final = f.act("decision", 0, result="refunded", cost_minor=100, decided_us=midnight - 3 * h,
                          reopens_seq=loss["seq"], debit_minor=0, debited_us=midnight - 3 * h,
                          evidence=f.evidence("reopened-loss"))
            f.act("credit", 0, decision_seq=final["seq"], cost_minor=100, gross_minor=100,
                  fee_minor=1, credited_us=midnight - 2 * h, evidence=f.evidence("final"))

        before = f.co.read("attribution", {})
        cmd = f.cmd("correct", 0, target_seq=void["seq"], reason="oprava času odpisu",
                    replacement=dict(first, debited_us=midnight - 6 * h), evidence=f.evidence("updated"))
        correction = f.co.command(cmd)
        assert correction["detail"]["replayed"] == (4 if third else 2)
        after = f.co.read("attribution", {})
        replay = f.co.command(cmd)
        assert replay["duplicate"]
        assert f.co.read("attribution", {}) == after
        assert before["summary_by_currency"] == after["summary_by_currency"]
        f.act("close")  # Both snapshots must now be served from history.
        for snapshot, when in ((before, midnight + 2 * h), (after, second_debit)):
            pin = snapshot["as_of_seq"]
            assert f.co.read("attribution", {"as_of_seq": pin}) == snapshot
            item, = snapshot["items"]
            assert item["final_pnl_minor"] == sum(item["buckets"].values()) == (-1 if third else -100)
            scope = {"as_of_seq": pin, "from": midnight, "to": local_us(2026, month, day + 1, 0)}
            posted = f.co.read("tickets", dict(scope, basis="credited"))["items"]
            assert len(posted) == int(when >= midnight)
            assert item["settled_us"] == when
            assert f.co.read("attribution", scope)["items"] == ([item] if when >= midnight else [])


def test_second_reopen_keeps_first_debit_until_corrected():
    _check_reopen_chain(3, 30, 23, third=False)


def test_third_reopen_keeps_middle_debit_through_correction_replay():
    _check_reopen_chain(10, 26, 25, third=True)


def _check_superseded_posting(month, day, *, loss):
    h = 3600 * US
    midnight = local_us(2026, month, day, 0)
    late = midnight + 2 * h
    with _flow(local_us(2026, month, day - 1, 0)) as f:
        _external(f, "late-posting")
        f.clock.advance((late - f.clock.us()) // US)
        if loss:
            original = f.act("decision", 0, result="lost", cost_minor=100, decided_us=late,
                             evidence=f.evidence("loss"))
            replacement = dict(result="lost", cost_minor=100, decided_us=midnight - 6 * h)
        else:
            win = f.act("decision", 0, result="won", cost_minor=100, decided_us=midnight - 8 * h,
                        evidence=f.evidence("win"))
            credit = dict(decision_seq=win["seq"], cost_minor=100, gross_minor=200, fee_minor=2)
            original = f.act("credit", 0, **credit, credited_us=late, evidence=f.evidence("paid"))
            replacement = dict(credit, credited_us=midnight - 6 * h)
        initial = f.co.read("attribution", {})
        reopened = f.act("decision", 0, result="void" if loss else "lost", cost_minor=100,
                         decided_us=midnight - 5 * h, reopens_seq=original["seq"],
                         debit_minor=0 if loss else 198, debited_us=midnight - 4 * h,
                         evidence=f.evidence("reopen"))
        if loss:
            f.act("credit", 0, decision_seq=reopened["seq"], cost_minor=100, gross_minor=100,
                  fee_minor=1, credited_us=midnight - 3 * h, evidence=f.evidence("refund"))
        before = f.co.read("attribution", {})
        fix = f.act("correct", 0, target_seq=original["seq"], reason="oprava času",
                    replacement=replacement, evidence=f.evidence("updated"))
        assert fix["replayed"] == (2 if loss else 1)
        after = f.co.read("attribution", {})
        f.act("close")

        # A reopen adds a compensating posting. Only correct reverses the original.
        for snapshot, reversed_at_pin in ((initial, False), (before, False), (after, True)):
            pin = {"as_of_seq": snapshot["as_of_seq"]}
            assert f.co.read("attribution", pin) == snapshot
            audit = f.co.read("audit", dict(pin, op=f.op))["items"]
            assert any(e["reverses"] == original["seq"] for e in audit) == reversed_at_pin
        scope = {"from": midnight, "to": local_us(2026, month, day + 1, 0), "as_of_seq": before["as_of_seq"]}
        daily, = f.co.read("report", dict(scope, period="day", account=f.accounts[0]))["totals_by_currency"]
        ticket, = f.co.read("tickets", dict(scope, basis="credited"))["items"]
        assert ticket["decisions"][0]["superseded"]
        assert daily["settled_cost"] == ticket["period_settled_minor"] == 100
        assert daily["pnl"] == ticket["period_pnl_minor"] == (-100 if loss else 98)
        item, = before["items"]
        assert item["final_pnl_minor"] == sum(item["buckets"].values()) == (-1 if loss else -100)
        assert item["buckets"]["fees_deductions"] == (-1 if loss else 0)
        assert after["items"] == [dict(item, settled_us=midnight - (3 if loss else 4) * h)]
        assert after["summary_by_currency"] == before["summary_by_currency"]
        assert not f.co.read("attribution", dict(scope, as_of_seq=after["as_of_seq"]))["items"]
        assert item["settled_us"] == late
        assert f.co.read("attribution", scope) == before
        assert not f.co.read("attribution", {"to": midnight, "as_of_seq": before["as_of_seq"]})["items"]


def test_superseded_credit_keeps_its_day_until_corrected():
    _check_superseded_posting(3, 30, loss=False)


def test_superseded_automatic_loss_keeps_its_day_until_corrected():
    _check_superseded_posting(10, 26, loss=True)


def test_zero_debit_sets_time_after_later_verdict_is_superseded():
    t = local_us(2026, 3, 30, 0)
    with _flow(t - US) as f:
        _external(f, "zero-debit")
        f.clock.advance(2)
        first = f.act("decision", 0, result="lost", cost_minor=100, decided_us=t - 9,
                      evidence=f.evidence("first"))
        second = f.act("decision", 0, result="lost", cost_minor=100, decided_us=t + 2,
                       reopens_seq=first["seq"], debit_minor=0, debited_us=t - 8,
                       evidence=f.evidence("second"))
        active = f.co.read("attribution", {})
        assert active["items"][0]["settled_us"] == t + 2
        assert not f.co.read("tickets", {"basis": "credited", "from": t})["items"]
        final = f.act("decision", 0, result="void", cost_minor=100, decided_us=t - 6,
                      reopens_seq=second["seq"], debit_minor=0, debited_us=t + 1,
                      evidence=f.evidence("final"))
        f.act("credit", 0, decision_seq=final["seq"], cost_minor=100, gross_minor=100,
              fee_minor=0, credited_us=t - 5, evidence=f.evidence("refund"))
        item, = f.co.read("attribution", {})["items"]
        assert item["settled_us"] == t + 1
        assert item["final_pnl_minor"] == sum(item["buckets"].values()) == 0
        assert f.co.read("attribution", {"as_of_seq": active["as_of_seq"]}) == active


def test_disputed_correction_blocks_only_its_operation_until_resolution():
    with _flow(local_us(2026, 3, 29, 12)) as f:
        f.ready()
        f.accept(0, 4760, "2.2")
        f.act("not_submitted", 1, reason="nepodané", effective_us=f.clock.us(), evidence=f.evidence("skip"))
        op = f.op
        other = _external(f, "other")
        f.act("decision", 0, result="lost", cost_minor=100, decided_us=f.clock.us(), evidence=f.evidence("other"))
        f.op = op
        f.clock.advance(1)
        when = f.clock.us()
        loss = f.act("decision", 0, result="lost", cost_minor=2380, decided_us=when, evidence=f.evidence("loss"))
        f.act("decision", 0, result="lost", cost_minor=2380, decided_us=when - 1, evidence=f.evidence("earlier"))
        before = f.co.read("attribution", {})
        dispute = f.act("correct", 0, target_seq=loss["seq"], reason="sporný výsledok",
                        replacement=dict(result="void", cost_minor=2380, decided_us=when),
                        evidence=dict(f.evidence("pending"), type="operator_attestation"))
        assert dispute["disputed"]
        review, = f.detail()["reviews"]
        assert review["reason"] == "correction_disputed"
        during = f.co.read("attribution", {})
        f.act("resolve_review", 0, review=review["id"], reason="potvrdená prehra", evidence=f.evidence("proof"))
        assert f.co.read("attribution", {})["items"] == before["items"]
        assert f.co.read("attribution", {"as_of_seq": before["as_of_seq"]}) == before
        # The review already blocks finality at its opening seq, before the state event.
        for report in (during, f.co.read("attribution", {"as_of_seq": review["opened_seq"]})):
            items = {x["op_id"]: x for x in report["items"]}
            item = items[op]
            assert item["status"] == "unsettled"
            for key in ("final_pnl_minor", "delta_plan_to_actual_minor", "settled_us", "buckets"):
                assert item[key] is None
            assert item["plan_expected_profit_minor"] == 476
            alone = f.co.read("attribution", {"op": other, "as_of_seq": report["as_of_seq"]})
            assert items[other] == alone["items"][0]
            assert report["summary_by_currency"] == [dict(alone["summary_by_currency"][0], unsettled_ops_count=1)]
        assert next(x for x in during["items"] if x["op_id"] == op)["state"] == "recovery_required"
        assert f.co.read("attribution", {"as_of_seq": during["as_of_seq"]}) == during
        assert next(x for x in before["items"] if x["op_id"] == op)["settled_us"] == when
        for item in before["items"]:
            _assert_reconciles(item)


def test_pin_before_creation_and_stable_pages_after_new_operations_and_settlement():
    with _flow(local_us(2026, 10, 25, 12)) as f:
        empty = f.co.read("attribution", {})
        first = _external(f, "first")
        _external(f, "second")
        both = f.co.read("attribution", {})
        page = f.co.read("attribution", {"limit": 1})
        f.act("decision", 0, result="lost", cost_minor=100, decided_us=f.clock.us(), evidence=f.evidence("loss"))
        f.act("close")
        _external(f, "third")
        for pin in (0, empty["as_of_seq"]):
            for resource in ("operations", "tickets", "attribution"):
                assert f.co.read(resource, {"as_of_seq": pin})["items"] == []
            assert f.co.read("attribution", {"op": first, "as_of_seq": pin}) == dict(empty, as_of_seq=pin)
        scope = dict(as_of_seq=both["as_of_seq"], account=f.accounts[0], book="tipos")
        assert f.co.read("attribution", scope) == both
        assert f.co.read("attribution", dict(scope, limit=1)) == page
        assert page["next_cursor"]
        tail = f.co.read("attribution", dict(scope, limit=1, cursor=page["next_cursor"]))
        assert page["items"] + tail["items"] == both["items"] and tail["next_cursor"] is None
        assert page["summary_by_currency"] == tail["summary_by_currency"] == both["summary_by_currency"]


def test_selection_requotes_and_approval_at_the_same_clock_tick():
    with _flow(local_us(2026, 3, 29, 12)) as f:
        f.op = f.act("select", **f.selection)["op"]
        selected = f.co.read("attribution", {})
        assert selected["items"][0]["plan_expected_profit_minor"] is None
        snapshots = [selected]
        for budget in (5000, 10000):
            f.act("quote", accounts=f.accounts, budget_minor=budget, order=[0, 1])
            quoted = f.co.read("attribution", {})
            assert quoted["items"][0]["plan_stake_minor"] == f.detail()["plans"][-1]["allocation"]["total_minor"]
            snapshots.append(quoted)
        plan = f.detail()["plans"][0]
        f.act("reserve", rev=plan["rev"], consent_hash=plan["consent_hash"])
        assert f.co.read("attribution", {})["items"][0]["plan_stake_minor"] == plan["allocation"]["total_minor"]
        for snapshot in snapshots:
            pin = snapshot["as_of_seq"]
            detail, = f.co.read("operations", {"id": f.op, "as_of_seq": pin})["items"]
            assert detail["state"] == snapshot["items"][0]["state"] and not detail["tickets"]
            assert f.co.read("attribution", {"as_of_seq": pin, "book": "tipos"})["items"] == []
            assert f.co.read("attribution", {"as_of_seq": pin, "account": f.accounts[0]})["items"] == []
            assert f.co.read("attribution", {"as_of_seq": pin, "op": f.op}) == snapshot


def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
    print(f"tests_bettracker_attribution: {len(tests)} OK")


if __name__ == "__main__":
    run()
