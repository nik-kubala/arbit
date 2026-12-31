"""Independent tests for bettracker_reports (own DDL per plan §4, main runs)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
try:
    from . import bettracker_reports as R
except ImportError:  # pragma: no cover
    from surebet.inspector.redesign import bettracker_reports as R

TZ = ZoneInfo("Europe/Bratislava")


def us(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000)


def local_us(y, m, d, hh=0, mm=0) -> int:
    return us(datetime(y, m, d, hh, mm, tzinfo=TZ))


DDL = """
CREATE TABLE accounts(id TEXT PRIMARY KEY, book TEXT NOT NULL, alias TEXT NOT NULL,
 currency TEXT NOT NULL, scale INTEGER NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
 reconciled_us INTEGER) STRICT;
CREATE TABLE operations(id TEXT PRIMARY KEY, origin TEXT NOT NULL, key TEXT, scanner_first_seen REAL,
 inspector_since REAL, parent TEXT, fingerprint TEXT, state TEXT NOT NULL, version INTEGER NOT NULL,
 created_us INTEGER NOT NULL, approved_plan INTEGER, snapshot TEXT NOT NULL, closed_us INTEGER) STRICT;
CREATE TABLE tickets(id TEXT PRIMARY KEY, op TEXT NOT NULL REFERENCES operations(id), ordinal INTEGER NOT NULL,
 account TEXT NOT NULL REFERENCES accounts(id), plan_rev INTEGER, native TEXT NOT NULL,
 planned_minor INTEGER, planned_odds TEXT, submission TEXT NOT NULL, result TEXT NOT NULL,
 prepare_id TEXT, external_id TEXT, submitted_us INTEGER, accepted_us INTEGER, accepted_minor INTEGER,
 accepted_odds TEXT, decided_us INTEGER, version INTEGER NOT NULL, UNIQUE(op, ordinal)) STRICT;
CREATE TABLE attempts(id TEXT PRIMARY KEY, ticket TEXT NOT NULL REFERENCES tickets(id) UNIQUE,
 intent_us INTEGER, submitted_us INTEGER, declared_minor INTEGER, declared_odds TEXT, upper_minor INTEGER,
 intent_until_us INTEGER, attempted_minor INTEGER, decided_us INTEGER, proof_hash TEXT NOT NULL,
 provider_state TEXT) STRICT;
CREATE TABLE events(seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
 n INTEGER NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, op TEXT, ticket TEXT, account TEXT,
 effective_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL, evidence TEXT NOT NULL,
 data TEXT NOT NULL, reverses INTEGER, UNIQUE(request_id, n)) STRICT;
CREATE TABLE entries(seq INTEGER NOT NULL REFERENCES events(seq), line INTEGER NOT NULL,
 account TEXT NOT NULL, ticket TEXT, kind TEXT NOT NULL, cash INTEGER NOT NULL, held INTEGER NOT NULL,
 open_cost INTEGER NOT NULL, turnover INTEGER NOT NULL, settled_cost INTEGER NOT NULL, pnl INTEGER NOT NULL,
 PRIMARY KEY(seq, line)) STRICT;
CREATE TABLE reviews(id TEXT PRIMARY KEY, op TEXT, ticket TEXT, account TEXT, reason TEXT NOT NULL,
 opened_seq INTEGER NOT NULL, resolved_seq INTEGER, due_us INTEGER) STRICT;
CREATE TABLE holds(ticket TEXT PRIMARY KEY, kind TEXT NOT NULL, amount INTEGER NOT NULL,
 created_us INTEGER NOT NULL, deadline_us INTEGER) STRICT;
"""


class Fx:
    def __init__(self):
        self.db = memory_db()
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DDL)
        self.seq = 0
        self.ev = 0

    def account(self, aid="a1", book="fortuna", cur="EUR", scale=2):
        self.db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,'active',1,NULL)",
                        (aid, book, aid.upper(), cur, scale))

    def op(self, oid="op1", created=None, snapshot=None, state="closed"):
        import json
        snap = snapshot or {"sport": "football", "home": "A", "away": "B",
                            "canonical_market": "1x2", "legs": []}
        self.db.execute("INSERT INTO operations VALUES (?,?,?,NULL,NULL,NULL,NULL,?,1,?,NULL,?,NULL)",
                        (oid, "external", oid, state, created or local_us(2026, 3, 28, 8),
                         json.dumps(snap)))

    def ticket(self, tid="t1", oid="op1", account="a1", ordinal=0):
        self.db.execute(
            "INSERT INTO tickets VALUES (?,?,?, ?,NULL,'{\"bookmaker\":\"fortuna\",\"outcome\":\"1\"}',"
            "1800,'2.00','accepted','won',NULL,'ext-1',NULL,NULL,NULL,NULL,NULL,3)",
            (tid, oid, ordinal, account))

    def event(self, kind, effective, account="a1", ticket=None, op=None, data=None,
              entries=(), recorded=None, reverses=None):
        self.seq += 1
        self.ev += 1
        seq = self.seq
        rec = recorded if recorded is not None else effective
        import json
        self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,'owner',?,?,?,?,?,?,?,?)",
                        (seq, f"e{self.ev}", f"r{self.ev}", 0, kind, op, ticket, account,
                         effective, rec, json.dumps({"type": "operator_receipt", "reference": f"doc{self.ev}",
                                                      "at_us": effective}),
                         json.dumps(data or {}), reverses))
        for i, en in enumerate(entries):
            e = dict(kind="x", cash=0, held=0, open_cost=0, turnover=0, settled_cost=0, pnl=0, ticket=ticket)
            e.update(en)
            self.db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (seq, i, account, e["ticket"], e["kind"], e["cash"], e["held"],
                             e["open_cost"], e["turnover"], e["settled_cost"], e["pnl"]))
        return seq

    def basic(self):
        """100.00 opening; accept 18.00; refund K=8 gross 8; cash-out K=10 gross 7 fee 1."""
        self.account()
        self.op()
        self.ticket()
        t_op = local_us(2026, 3, 28, 8)
        self.event("cash", t_op, data={"kind": "opening", "amount_minor": 10000},
                   entries=[{"kind": "cash", "cash": 10000}])
        t_acc = local_us(2026, 3, 29, 12)
        s_acc = self.event("accept", t_acc, ticket="t1", op="op1",
                           data={"external_id": "ext-1", "accepted_minor": 1800,
                                 "accepted_odds": "2.20", "accepted_us": t_acc},
                           entries=[{"kind": "accept", "cash": -1800, "held": 0, "open_cost": 1800,
                                     "turnover": 1800}])
        t30 = local_us(2026, 3, 30, 12)
        s_dec1 = self.event("decision", t30, ticket="t1", op="op1",
                            data={"result": "refunded", "decided_us": t30, "cost_minor": 800})
        s_cr1 = self.event("credit", t30 + 1000, ticket="t1", op="op1",
                           data={"decision_seq": s_dec1, "cost_minor": 800, "gross_minor": 800,
                                 "fee_minor": 0, "credited_us": t30 + 1000},
                           entries=[{"kind": "credit", "cash": 800, "open_cost": -800,
                                     "settled_cost": 800, "pnl": 0}])
        s_dec2 = self.event("decision", t30 + 2000, ticket="t1", op="op1",
                            data={"result": "cash_out", "decided_us": t30 + 2000, "cost_minor": 1000})
        s_cr2 = self.event("credit", t30 + 3000, ticket="t1", op="op1",
                           data={"decision_seq": s_dec2, "cost_minor": 1000, "gross_minor": 700,
                                 "fee_minor": 100, "credited_us": t30 + 3000},
                           entries=[{"kind": "credit", "cash": 600, "open_cost": -1000,
                                     "settled_cost": 1000, "pnl": -400}])
        return {"acc": s_acc, "cr1": s_cr1, "cr2": s_cr2, "dec2": s_dec2, "t_acc": t_acc, "t30": t30}


@with_databases
def test_boundaries_dst():
    # 29 Mar 2026: 23h day; 25 Oct 2026: 25h day (Europe/Bratislava).
    s, e = R.boundaries(local_us(2026, 3, 29, 12), "day")
    assert e - s == 23 * 3600 * 1_000_000, (s, e)
    assert datetime.fromtimestamp(s / 1e6, TZ).strftime("%H:%M") == "00:00"
    s, e = R.boundaries(local_us(2026, 10, 25, 12), "day")
    assert e - s == 25 * 3600 * 1_000_000, (s, e)
    # Both 02:30 occurrences on 25 Oct belong to the same local day.
    first = us(datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc))  # 02:30 CEST
    second = us(datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc))  # 02:30 CET
    assert R.boundaries(first, "day")[0] == R.boundaries(second, "day")[0]
    # 2026-12-13T23:00Z == Mon 14 Dec 00:00 local; 1us before = previous week.
    edge = us(datetime(2026, 12, 13, 23, 0, tzinfo=timezone.utc))
    s_new, _ = R.boundaries(edge, "week")
    s_old, e_old = R.boundaries(edge - 1, "week")
    assert e_old == s_new and s_new == edge
    assert datetime.fromtimestamp(s_new / 1e6, TZ).weekday() == 0
    # Month Dec -> Jan; completed weeks end at current week start.
    s, e = R.boundaries(local_us(2026, 12, 20, 12), "month")
    assert datetime.fromtimestamp(e / 1e6, TZ).strftime("%Y-%m-%d") == "2027-01-01"
    weeks = R.completed_weeks(local_us(2026, 12, 14, 12), 2)
    assert len(weeks) == 2 and weeks[0][1] == weeks[1][0]
    assert weeks[-1][1] == local_us(2026, 12, 14, 0)


@with_databases
def test_report_kpis_and_roi():
    fx = Fx()
    fx.basic()
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-03-31"},
                   local_us(2026, 3, 31, 12))
    assert rep["timezone"] == "Europe/Bratislava" and rep["incomplete"] is False
    assert [b["from"] for b in rep["buckets"]] == ["2026-03-28", "2026-03-29", "2026-03-30"]
    d28, d29, d30 = (b["accounts"][0] for b in rep["buckets"])
    assert d28["cash"] == 10000 and d28["capital"] == 10000 and d28["turnover"] == 0
    assert d29["turnover"] == 1800 and d29["accepted"] == 1 and d29["settled_cost"] == 0
    assert d29["roi"] is None and d29["cash"] == 8200 and d29["capital"] == 10000
    assert d30["settled_cost"] == 1800 and d30["pnl"] == -400 and d30["roi"] == "-22.22"
    assert d30["cash"] == 9600 and d30["capital"] == 9600 and d30["rejected"] == 0
    tot = rep["totals_by_currency"][0]
    assert tot["currency"] == "EUR" and tot["turnover"] == 1800 and tot["pnl"] == -400
    assert tot["roi"] == "-22.22" and tot["accepted"] == 1
    # Month default period contains as_of.
    rep2 = R.report(fx.db, {"period": "month"}, local_us(2026, 3, 31, 12))
    assert rep2["buckets"][0]["from"] == "2026-03-01"


@with_databases
def test_report_pin_and_correction():
    fx = Fx()
    ids = fx.basic()
    pin_before = ids["cr2"]  # seq of second credit, before correction exists
    t30 = ids["t30"]
    # correct: reverse cr2 (negating entries, original effective), replacement gross 800 fee 100.
    fx.event("correct", t30 + 3000, ticket="t1", op="op1",
             data={"target_seq": ids["cr2"], "reason": "zly gross"},
             entries=[{"kind": "credit_rev", "cash": -600, "open_cost": 1000,
                       "settled_cost": -1000, "pnl": 400}], reverses=ids["cr2"])
    fx.event("credit", t30 + 3000, ticket="t1", op="op1", recorded=t30 + 5000,
             data={"decision_seq": ids["dec2"], "cost_minor": 1000, "gross_minor": 800,
                   "fee_minor": 100, "credited_us": t30 + 3000},
             entries=[{"kind": "credit", "cash": 700, "open_cost": -1000,
                       "settled_cost": 1000, "pnl": -300}])
    f = {"period": "day", "from": "2026-03-30", "to": "2026-03-31"}
    old = R.report(fx.db, {**f, "as_of_seq": pin_before}, t30 + 999_000)
    assert old["buckets"][0]["accounts"][0]["pnl"] == -400  # pinned: correction invisible
    assert old["buckets"][0]["accounts"][0]["cash"] == 9600
    new = R.report(fx.db, f, t30 + 999_000)
    row = new["buckets"][0]["accounts"][0]
    assert row["pnl"] == -300 and row["cash"] == 9700 and row["settled_cost"] == 1800, row
    assert row["roi"] == "-16.67"


@with_databases
def test_drilldown_matches_report():
    fx = Fx()
    ids = fx.basic()
    f = {"from": "2026-03-30", "to": "2026-03-31", "as_of_seq": ids["cr2"]}
    credited = R.listing(fx.db, "tickets", {**f, "basis": "credited"}, ids["t30"] + 999_000)
    item = credited["items"][0]
    assert item["id"] == "t1" and item["credited"] is True
    assert item["settled_cost_minor"] == 1800 and item["pnl_minor"] == -400, item
    assert item["decisions"] and all(d["credited"] for d in item["decisions"]), item["decisions"]
    accepted = R.listing(fx.db, "tickets",
                         {"from": "2026-03-29", "to": "2026-03-30", "basis": "accepted",
                          "as_of_seq": ids["cr2"]}, ids["t_acc"])
    assert accepted["items"][0]["turnover_minor"] == 1800
    assert accepted["items"][0]["native"]["bookmaker"] == "fortuna"  # JSON decoded
    # credit_pending: ticket with decision but no credit for it.
    fx.ticket("t2", account="a1", ordinal=1)
    fx.db.execute("UPDATE tickets SET submission='accepted', result='none' WHERE id='t2'")
    t31 = local_us(2026, 3, 31, 10)
    fx.event("accept", t31, ticket="t2", op="op1",
             data={"external_id": "ext-2", "accepted_minor": 500, "accepted_odds": "2.00",
                   "accepted_us": t31},
             entries=[{"kind": "accept", "cash": -500, "open_cost": 500, "turnover": 500}])
    fx.event("decision", t31 + 1000, ticket="t2", op="op1",
             data={"result": "won", "decided_us": t31 + 1000, "cost_minor": 500})
    pend = R.listing(fx.db, "tickets", {"credit_pending": 1}, t31 + 2000)
    assert [i["id"] for i in pend["items"]] == ["t2"], pend


@with_databases
def test_pagination_and_filters():
    fx = Fx()
    fx.account()
    fx.op()
    for i in range(3):
        fx.ticket(f"t{i}", ordinal=i)
        t = local_us(2026, 3, 28 + i, 10)
        fx.event("accept", t, ticket=f"t{i}", op="op1",
                 data={"external_id": f"e{i}", "accepted_minor": 100 * (i + 1),
                       "accepted_odds": "2.00", "accepted_us": t},
                 entries=[{"kind": "accept", "cash": -100 * (i + 1), "open_cost": 100 * (i + 1),
                           "turnover": 100 * (i + 1)}])
    page1 = R.listing(fx.db, "tickets", {"limit": 2}, local_us(2026, 4, 1))
    assert [i["id"] for i in page1["items"]] == ["t2", "t1"]  # desc by accepted time
    assert page1["next_cursor"]
    page2 = R.listing(fx.db, "tickets", {"limit": 2, "cursor": page1["next_cursor"]},
                      local_us(2026, 4, 1))
    assert [i["id"] for i in page2["items"]] == ["t0"] and not page2["next_cursor"]
    one = R.listing(fx.db, "tickets", {"account": "a1", "book": "fortuna", "limit": 10},
                    local_us(2026, 4, 1))
    assert len(one["items"]) == 3
    none = R.listing(fx.db, "tickets", {"book": "nike"}, local_us(2026, 4, 1))
    assert none["items"] == []


@with_databases
def test_operations_and_audit():
    fx = Fx()
    ids = fx.basic()
    ops = R.listing(fx.db, "operations", {"state": "closed"}, local_us(2026, 4, 1))
    assert ops["items"][0]["id"] == "op1"
    assert ops["items"][0]["snapshot"]["sport"] == "football"  # decoded
    detail = R.listing(fx.db, "operations", {"id": "op1"}, local_us(2026, 4, 1))
    assert len(detail["items"]) == 1
    audit = R.listing(fx.db, "audit", {"op": "op1", "limit": 3}, local_us(2026, 4, 1))
    assert audit["items"] and all(isinstance(i["data"], dict) for i in audit["items"])
    assert all(isinstance(i["evidence"], dict) for i in audit["items"])
    assert audit["items"][0]["seq"] > audit["items"][-1]["seq"]  # newest first
    by_ticket = R.listing(fx.db, "audit", {"ticket": "t1", "limit": 50}, local_us(2026, 4, 1))
    assert by_ticket["items"] and all(i["ticket"] == "t1" for i in by_ticket["items"])
    assert any(i["entries"] for i in by_ticket["items"])


@with_databases
def test_rejected_unknown_kpis():
    fx = Fx()
    fx.account()
    fx.op()
    fx.ticket()
    fx.ticket('t2', ordinal=1)
    t = local_us(2026, 3, 29, 10)
    fx.event("cash", local_us(2026, 3, 28, 8), data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    fx.event("reject", t, ticket="t1", op="op1", data={"attempted_minor": 2000},
             entries=[{"kind": "reject", "held": -2000}])
    fx.event("unknown", t + 1000, ticket="t2", op="op1", data={"upper_minor": 2500},
             entries=[{"kind": "unknown", "held": 2500}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, t + 2000)
    row = rep["buckets"][0]["accounts"][0]
    assert row["rejected"] == 1 and row["rejected_volume_minor"] == 2000
    assert row["unknown_count"] == 1 and row["unknown_volume_minor"] == 2500
    assert row["turnover"] == 0 and row["accepted"] == 0


@with_databases
def test_multi_currency_no_mixing():
    fx = Fx()
    fx.basic()
    fx.account("a2", book="nike", cur="USD")
    fx.ticket("t9", account="a2", ordinal=1)
    fx.db.execute("UPDATE tickets SET op='op1' WHERE id='t9'")
    t = local_us(2026, 3, 29, 9)
    fx.event("cash", local_us(2026, 3, 28, 9), account="a2",
             data={"kind": "opening", "amount_minor": 5000},
             entries=[{"kind": "cash", "cash": 5000}])
    fx.event("accept", t, account="a2", ticket="t9", op="op1",
             data={"external_id": "u1", "accepted_minor": 700, "accepted_odds": "2.00",
                   "accepted_us": t},
             entries=[{"kind": "accept", "cash": -700, "open_cost": 700, "turnover": 700}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, t + 1)
    totals = {x["currency"]: x for x in rep["totals_by_currency"]}
    assert totals["EUR"]["turnover"] == 1800 and totals["USD"]["turnover"] == 700
    assert totals["USD"]["cash"] == 4300


@with_databases
def test_history_30d():
    fx = Fx()
    fx.account()
    fx.op()
    fx.ticket()
    now = local_us(2026, 4, 15, 12)
    old = local_us(2026, 3, 1, 10)  # >30 local days before now -> excluded
    fx.db.execute("INSERT INTO attempts VALUES ('at-old','t1',?,?,2000,'2.00',2000,NULL,2000,?, 'h', 'rejected')",
                  (old, old, old + 10**9))
    fx.db.execute(
        "UPDATE attempts SET intent_us=?, submitted_us=?, attempted_minor=1000, decided_us=? "
        "WHERE id='at-old'", (local_us(2026, 4, 10, 10), local_us(2026, 4, 10, 10),
                              local_us(2026, 4, 10, 10) + 60 * 1_000_000))
    fx.db.execute("UPDATE attempts SET provider_state='accepted' WHERE id='at-old'")
    fx.ticket("t2", ordinal=1)
    fx.db.execute("INSERT INTO attempts VALUES ('at-new2','t2',?,?,1000,'2.00',1000,NULL,1000,?, 'h', 'rejected')",
                  (local_us(2026, 4, 11, 10), local_us(2026, 4, 11, 10),
                   local_us(2026, 4, 11, 10) + 120 * 1_000_000))
    fx.ticket("t3", ordinal=2)
    fx.event("unknown", local_us(2026, 4, 12, 10), ticket="t3", op="op1",
             data={"upper_minor": 1000}, entries=[{"kind": "unknown", "held": 1000}])
    hist = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                     {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)
    h = hist["a1"]
    assert h["verdict_samples"] == 2 and h["p95_verdict_us"] == 120 * 1_000_000, h
    assert h["attempts"] == 2 and h["rejected"] == 1  # only clicked attempts
    assert h["unknown"] == 1 and h["unclicked_unknown"] == 1
    assert h["failure_rate"] == 0.5  # (1 rejected) / 2 clicked; unclicked separate
    fx2 = Fx()
    fx2.account(); fx2.op(); fx2.ticket()
    fx2.event("unknown", local_us(2026, 4, 12, 10), ticket="t1", op="op1",
              data={"upper_minor": 1000}, entries=[{"kind": "unknown", "held": 1000}])
    h2 = R.history(fx2.db, [{"id": "a1", "book": "fortuna"}], {"snapshot": {"sport": "football"}}, local_us(2026, 4, 15, 12))
    assert h2["a1"]["unknown"] == 1 and h2["a1"]["attempts"] == 0 and h2["a1"]["unclicked_unknown"] == 1, h2

@with_databases
def test_reopen_full_debit():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "x1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec1 = fx.event("decision", t2, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000})
    cr1 = fx.event("credit", t2 + 1000, ticket="t1", op="op1",
                   data={"decision_seq": dec1, "cost_minor": 1000, "gross_minor": 2000, "fee_minor": 0, "credited_us": t2 + 1000},
                   entries=[{"kind": "credit", "cash": 2000, "open_cost": -1000, "settled_cost": 1000, "pnl": 1000}])
    # Provider debits back in full at t3: new decision reopens cr1, correction_reversal negates it.
    t3 = local_us(2026, 3, 31, 10)
    dec2 = fx.event("decision", t3, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000,
                          "reopens_seq": cr1, "debited_us": t3, "debit_minor": 2000},
                    entries=[{"kind": "correction_reversal", "cash": -2000, "open_cost": 1000,
                              "settled_cost": -1000, "pnl": -1000}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-04-01"}, t3 + 10**9)
    tot = rep["totals_by_currency"][0]
    assert tot["pnl"] == 0 and tot["settled_cost"] == 0 and tot["cash"] == 9000, tot
    assert tot["credits_count"] == 0, tot  # superseded credit not counted; reversal entry nets money
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t3 + 10**9)["items"][0]
    live = [d for d in item["decisions"] if not d.get("superseded")]
    assert [d["seq"] for d in live] == [dec2] and live[0]["credited"] is False, item["decisions"]
    assert item["pending_cost_minor"] == 1000 and item["credit_pending"] is True, item
    assert item["open_minor"] == 0 and item["settled_cost_minor"] == 0 and item["pnl_minor"] == 0, item
    assert item["credited"] is False, item



@with_databases
def test_reopen_partial_and_pin():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "x1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec1 = fx.event("decision", t2, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000})
    cr1 = fx.event("credit", t2 + 1000, ticket="t1", op="op1",
                   data={"decision_seq": dec1, "cost_minor": 1000, "gross_minor": 2000, "fee_minor": 0, "credited_us": t2 + 1000},
                   entries=[{"kind": "credit", "cash": 2000, "open_cost": -1000, "settled_cost": 1000, "pnl": 1000}])
    # Pinned before reopen: original decision live + credited.
    before = R.listing(fx.db, "tickets", {"id": "t1", "as_of_seq": cr1}, t2 + 2000)["items"][0]
    assert before["credited"] is True and before["credit_pending"] is False, before
    assert before["pending_cost_minor"] == 0 and before["settled_cost_minor"] == 1000
    # Partial reopen (Main/Receipts latest): original stays effective+credited,
    # reopen_pending decision never counts as pending/credit.
    t3 = local_us(2026, 3, 31, 10)
    dec2 = fx.event("decision", t3, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t3, "cost_minor": 1000,
                          "reopens_seq": cr1, "reopen_pending": True})
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t3 + 10**9)["items"][0]
    assert item["pending_cost_minor"] == 0 and item["credit_pending"] is False, item["decisions"]
    assert item["credited"] is True and item["settled_cost_minor"] == 1000 and item["pnl_minor"] == 1000
    assert item["open_minor"] == 0
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-04-01"}, t3 + 10**9)
    tot = rep["totals_by_currency"][0]
    assert tot["pnl"] == 1000 and tot["settled_cost"] == 1000 and tot["credits_count"] == 1, tot
    cred = R.listing(fx.db, "tickets", {"basis": "credited"}, t3 + 10**9)
    assert [i["id"] for i in cred["items"]] == ["t1"], cred
    dec_basis = R.listing(fx.db, "tickets", {"basis": "decision"}, t3 + 10**9)
    assert [i["id"] for i in dec_basis["items"]] == ["t1"]


@with_databases
def test_arbitrary_period_alignment():
    fx = Fx(); fx.basic()
    # Explicit start is inclusive even when the week is clipped on Sunday.
    r = R.report(fx.db, {"period": "week", "from": "2026-03-29"}, local_us(2026, 4, 1, 12))
    assert r["from"] == "2026-03-29" and r["to"] == "2026-03-30"
    assert r["buckets"][0]["accounts"][0]["turnover"] == 1800
    # month to-only: first of previous month..to.
    r2 = R.report(fx.db, {"period": "month", "to": "2026-04-01"}, local_us(2026, 4, 1, 12))
    assert r2["from"] == "2026-03-01" and r2["to"] == "2026-04-01"
    # invalid period / reversed range -> BetError 400.
    from surebet.inspector.redesign.bettracker_store import BetError
    for f in ({"period": "year"}, {"period": "day", "from": "2026-03-31", "to": "2026-03-28"}):
        try:
            R.report(fx.db, f, local_us(2026, 4, 1))
            raise AssertionError(f"no error for {f}")
        except BetError as e:
            assert e.code == "invalid_request" and e.status == 400, e.code



@with_databases
def test_reopen_partial_debit_entry():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "x1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec1 = fx.event("decision", t2, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000})
    cr1 = fx.event("credit", t2 + 1000, ticket="t1", op="op1",
                   data={"decision_seq": dec1, "cost_minor": 1000, "gross_minor": 2000, "fee_minor": 0, "credited_us": t2 + 1000},
                   entries=[{"kind": "credit", "cash": 2000, "open_cost": -1000, "settled_cost": 1000, "pnl": 1000}])
    # Partial debit 500: cash-only entry on new decision, no principal breakdown.
    t3 = local_us(2026, 3, 31, 10)
    fx.event("decision", t3, ticket="t1", op="op1",
             data={"result": "won", "decided_us": t3, "cost_minor": 1000,
                   "reopens_seq": cr1, "reopen_pending": True, "debited_us": t3, "debit_minor": 500},
             entries=[{"kind": "reopen_debit", "cash": -500}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t3 + 10**9)["items"][0]
    assert item["pending_cost_minor"] == 0 and item["credit_pending"] is False and item["credited"] is True, item
    assert item["settled_cost_minor"] == 1000 and item["pnl_minor"] == 1000, item
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-04-01"}, t3 + 10**9)
    tot = rep["totals_by_currency"][0]
    assert tot["cash"] == 10500 and tot["pnl"] == 1000 and tot["settled_cost"] == 1000, tot



@with_databases
def test_totals_cash_capital_two_accounts_multi_bucket():
    fx = Fx()
    # a1: opening 10000 on 28 Mar; accept 1800 on 29 Mar -> cash 8200 at period end.
    fx.basic()
    # a2 (same EUR): opening 5000 on 28 Mar; accept 1000 on 30 Mar -> cash 4000.
    fx.account("a2", book="nike")
    fx.ticket("t9", account="a2", ordinal=1)
    fx.event("cash", local_us(2026, 3, 28, 9), account="a2",
             data={"kind": "opening", "amount_minor": 5000},
             entries=[{"kind": "cash", "cash": 5000}])
    t30 = local_us(2026, 3, 30, 9)
    fx.event("accept", t30, account="a2", ticket="t9", op="op1",
             data={"external_id": "n1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t30},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-03-31"},
                   local_us(2026, 3, 31, 12))
    tot = rep["totals_by_currency"][0]
    # Final-bucket cash/capital summed across BOTH accounts: (9600 + 4000), not overwritten.
    end_rows = {r["account"]: r for r in rep["buckets"][-1]["accounts"]}
    assert end_rows["a1"]["cash"] == 9600 and end_rows["a2"]["cash"] == 4000, end_rows
    assert tot["cash"] == 13600 and tot["capital"] == 14600, tot  # a1 capital 9600 (settled) + a2 capital 5000 (4000 cash + 1000 open)
    assert tot["turnover"] == 2800 and tot["accepted"] == 2 and tot["pnl"] == -400, tot




@with_databases
def test_parse_when_strict_dst_and_malformed():
    from surebet.inspector.redesign.bettracker_store import BetError
    # ISO dates allowed (local midnight).
    assert R._parse_when("2026-10-25") == local_us(2026, 10, 25)
    # Ambiguous local time without offset (02:30 on 25 Oct occurs twice) -> 400.
    for bad in ("2026-10-25T02:30:00", "2026-10-25t02:30:00", "2026-10-25 02:30:00",
                "2026-13-40", "garbage", "25.10.2026"):
        try:
            R._parse_when(bad)
            raise AssertionError(f"accepted {bad!r}")
        except BetError as e:
            assert e.code == "invalid_request" and e.status == 400, (bad, e.code)
    # Explicit offsets are unambiguous and accepted (both 02:30 occurrences).
    a = R._parse_when("2026-10-25T02:30:00+02:00")
    b = R._parse_when("2026-10-25T02:30:00+01:00")
    assert a != b and b - a == 3600 * 1_000_000
    assert R._parse_when("2026-10-25T00:30:00Z") == a  # 02:30+02:00 == 00:30Z
    assert R._parse_when("2026-10-25t02:30:00+02:00") == a
    assert R._parse_when("2026-10-25t02:30:00+01:00") == b
    assert R._parse_when("2026-10-25t00:30:00z") == a
    # Naive non-ambiguous datetime is treated as local wall time.
    assert R._parse_when("2026-03-28T12:00:00") == local_us(2026, 3, 28, 12)
    assert R._parse_when("2026-03-28t12:00:00") == local_us(2026, 3, 28, 12)
    # Nonexistent wall time (spring forward gap 02:30 on 29 Mar) -> 400.
    for bad_gap in ("2026-03-29T02:30:00", "2026-03-29t02:30:00"):
        try:
            R._parse_when(bad_gap)
            raise AssertionError(f"accepted nonexistent wall time {bad_gap!r}")
        except BetError as e:
            assert e.status == 400


@with_databases
def test_unverified_and_reopen_pending_not_pending():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "x1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    d_unv = fx.event("decision", t2, ticket="t1", op="op1",
                     data={"result": "won", "decided_us": t2, "cost_minor": 1000, "unverified": True})
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t2 + 10**6)["items"][0]
    assert item["pending_cost_minor"] == 0 and item["credit_pending"] is False, item["decisions"]
    assert item["open_minor"] == 1000, item
    assert item["decisions"][0]["unverified"] is True and item["decisions"][0]["credited"] is False
    # No entries on unverified decision -> settled/pnl unchanged.
    assert item["settled_cost_minor"] == 0 and item["pnl_minor"] == 0



@with_databases
def test_record_external_submissions_and_loss_decision():
    fx = Fx()
    fx.account(); fx.op()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    # record_external accepted (own op/ticket, money in entries)
    fx.ticket("te1", ordinal=0)
    ta = local_us(2026, 3, 29, 9)
    fx.event("record_external", ta, ticket="te1", op="op1",
             data={"submission": "accepted", "external_id": "rx1", "accepted_minor": 2000,
                   "accepted_odds": "1.90", "accepted_us": ta},
             entries=[{"kind": "accept", "cash": -2000, "open_cost": 2000, "turnover": 2000}])
    # record_external rejected (no accepted_minor) - must NOT count as accepted
    fx.ticket("te2", ordinal=1)
    fx.event("record_external", ta + 1000, ticket="te2", op="op1",
             data={"submission": "rejected", "reason": "closed"},
             entries=[{"kind": "record_external", "held": 0}])
    # record_external unknown - counts as unknown, not accepted
    fx.ticket("te3", ordinal=2)
    fx.event("record_external", ta + 2000, ticket="te3", op="op1",
             data={"submission": "unknown", "upper_minor": 1500},
             entries=[{"kind": "unknown_upper", "held": 1500}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, ta + 3000)
    row = rep["buckets"][0]["accounts"][0]
    assert row["accepted"] == 1 and row["turnover"] == 2000, row
    assert row["rejected"] == 1 and row["unknown_count"] == 1, row
    assert row["unknown_volume_minor"] == 1500
    listed = {i["id"]: i for i in R.listing(fx.db, "tickets", {"limit": 10}, ta + 3000)["items"]}
    assert listed["te1"]["submission"] == "accepted" and listed["te1"]["accepted_minor"] == 2000
    assert listed["te2"]["submission"] == "rejected"
    assert listed["te3"]["submission"] == "unknown" and listed["te3"]["upper_minor"] == 1500
    # Lost decision carries its own credit entry (no separate credit event).
    fx.ticket("tl1", ordinal=3)
    fx.event("accept", ta, ticket="tl1", op="op1",
             data={"external_id": "lx1", "accepted_minor": 1800, "accepted_odds": "2.00", "accepted_us": ta},
             entries=[{"kind": "accept", "cash": -1800, "open_cost": 1800, "turnover": 1800}])
    td = local_us(2026, 3, 30, 10)
    fx.event("decision", td, ticket="tl1", op="op1",
             data={"result": "lost", "decided_us": td, "cost_minor": 1800},
             entries=[{"kind": "credit", "cash": 0, "open_cost": -1800, "settled_cost": 1800, "pnl": -1800}])
    item = R.listing(fx.db, "tickets", {"id": "tl1"}, td + 1000)["items"][0]
    assert item["credited"] is True and item["credit_pending"] is False, item["decisions"]
    assert item["settled_cost_minor"] == 1800 and item["pnl_minor"] == -1800 and item["open_minor"] == 0
    rep2 = R.report(fx.db, {"period": "day", "from": "2026-03-30", "to": "2026-03-31"}, td + 1000)
    tot = rep2["buckets"][0]["accounts"][0]
    assert tot["pnl"] == -1800 and tot["settled_cost"] == 1800 and tot["credits_count"] >= 1, tot


@with_databases
def test_cash_flows_and_fees_mixed():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    fx.event("cash", t0 + 1000, data={"kind": "deposit", "amount_minor": 5000},
             entries=[{"kind": "cash", "cash": 5000}])
    fx.event("cash", t0 + 2000, data={"kind": "withdrawal", "amount_minor": 3000},
             entries=[{"kind": "cash", "cash": -3000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "m1", "accepted_minor": 1000, "accepted_odds": "1.80", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec = fx.event("decision", t2, ticket="t1", op="op1",
                   data={"result": "refunded", "decided_us": t2, "cost_minor": 1000})
    fx.event("credit", t2 + 1000, ticket="t1", op="op1",
             data={"decision_seq": dec, "cost_minor": 1000, "gross_minor": 1000, "fee_minor": 200, "credited_us": t2 + 1000},
             entries=[{"kind": "credit", "cash": 800, "open_cost": -1000, "settled_cost": 1000, "pnl": -200}])
    rep = R.report(fx.db, {"period": "month", "from": "2026-03-01", "to": "2026-04-01"}, t2 + 2000)
    tot = rep["totals_by_currency"][0]
    assert tot["cash"] == 11800 and tot["capital"] == 11800, tot  # 10000+5000-3000-1000+800
    assert tot["pnl"] == -200 and tot["fees_minor"] == 200 and tot["refunds_cost_minor"] == 1000, tot
    assert tot["turnover"] == 1000 and tot["roi"] == "-20.00", tot
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t2 + 2000)["items"][0]
    assert item["pnl_minor"] == -200 and item["open_minor"] == 0 and item["credited"] is True



@with_databases
def test_partial_reopen_does_not_double_count_partial_stake():
    # Stake 1000, credit settles 600, partial reopen dispute on remainder-free stake:
    # open must be S-settled-pending = 1000-600-0 = 400, never S-2*cost.
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "p1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec = fx.event("decision", t2, ticket="t1", op="op1",
                   data={"result": "cash_out", "decided_us": t2, "cost_minor": 600})
    cr = fx.event("credit", t2 + 1000, ticket="t1", op="op1",
                  data={"decision_seq": dec, "cost_minor": 600, "gross_minor": 500, "fee_minor": 0, "credited_us": t2 + 1000},
                  entries=[{"kind": "credit", "cash": 500, "open_cost": -600, "settled_cost": 600, "pnl": -100}])
    t3 = local_us(2026, 3, 31, 10)
    fx.event("decision", t3, ticket="t1", op="op1",
             data={"result": "cash_out", "decided_us": t3, "cost_minor": 600,
                   "reopens_seq": cr, "reopen_pending": True, "debit_minor": 100},
             entries=[{"kind": "reopen_debit", "cash": -100}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t3 + 1000)["items"][0]
    assert item["open_minor"] == 400 and item["pending_cost_minor"] == 0, item
    assert item["settled_cost_minor"] == 600 and item["credited"] is True




@with_databases
def test_totals_grouped_by_currency_scale_and_flows():
    fx = Fx()
    fx.basic()  # a1 EUR scale2: pnl -400, cash 9600, refund800, cashout1000/fee100
    fx.account("a-usd2", book="nike", cur="USD", scale=2)
    fx.account("a-usd3", book="stake", cur="USD", scale=3)
    fx.ticket("tu2", account="a-usd2", ordinal=1)
    fx.ticket("tu3", account="a-usd3", ordinal=2)
    for aid, tid, opening, acc_minor in (("a-usd2", "tu2", 5000, 700), ("a-usd3", "tu3", 9000, 1500)):
        fx.event("cash", local_us(2026, 3, 28, 9), account=aid,
                 data={"kind": "opening", "amount_minor": opening},
                 entries=[{"kind": "cash", "cash": opening}])
        t = local_us(2026, 3, 29, 9)
        fx.event("accept", t, account=aid, ticket=tid, op="op1",
                 data={"external_id": f"u-{aid}", "accepted_minor": acc_minor, "accepted_odds": "2.00", "accepted_us": t},
                 entries=[{"kind": "accept", "cash": -acc_minor, "open_cost": acc_minor, "turnover": acc_minor}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-03-31"}, local_us(2026, 3, 31, 12))
    by = {(t["currency"], t["scale"]): t for t in rep["totals_by_currency"]}
    assert set(by) == {("EUR", 2), ("USD", 2), ("USD", 3)}, sorted(by)
    assert by[("USD", 2)]["cash"] == 4300 and by[("USD", 3)]["cash"] == 7500
    assert by[("USD", 2)]["turnover"] == 700 and by[("USD", 3)]["turnover"] == 1500
    eur = by[("EUR", 2)]
    assert eur["gross_turnover"] == 1800 and eur["refunds_cost_minor"] == 800
    assert eur["voids_cost_minor"] == 0 and eur["cashouts_cost_minor"] == 1000
    assert eur["net_turnover"] == 1000, eur  # gross 1800 - refund cost 800; cashout cost stays settled (not netted)


@with_databases
def test_flows_net_deposits_withdrawals_cashouts_actual():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    fx.event("cash", t0 + 1000, data={"kind": "deposit", "amount_minor": 5000},
             entries=[{"kind": "cash", "cash": 5000}])
    fx.event("cash", t0 + 2000, data={"kind": "withdrawal", "amount_minor": 3000},
             entries=[{"kind": "cash", "cash": -3000}])
    fx.event("adjust", t0 + 3000, data={"kind": "adjust", "difference_minor": 200},
             entries=[{"kind": "adjust", "cash": 200}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "f1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec = fx.event("decision", t2, ticket="t1", op="op1",
                   data={"result": "cash_out", "decided_us": t2, "cost_minor": 1000})
    fx.event("credit", t2 + 1000, ticket="t1", op="op1",
             data={"decision_seq": dec, "cost_minor": 1000, "gross_minor": 900, "fee_minor": 100, "credited_us": t2 + 1000},
             entries=[{"kind": "credit", "cash": 800, "open_cost": -1000, "settled_cost": 1000, "pnl": -200}])
    rep = R.report(fx.db, {"period": "month", "from": "2026-03-01", "to": "2026-04-01"}, t2 + 2000)
    tot = rep["totals_by_currency"][0]
    assert tot["net_deposits_minor"] == 2200, tot  # deposits 5000 - withdrawals 3000 + adjust 200; opening separate
    assert tot["cashout_gross_minor"] == 900 and tot["cashouts_cost_minor"] == 1000, tot
    assert tot["pnl"] == -200 and tot["fees_minor"] == 100


@with_databases
def test_rejected_volume_actual_attempt_not_declared():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    # submitted logged with actual attempted 1800; reject later declares only 1000.
    fx.event("submitted", t1, ticket="t1", op="op1",
             data={"submitted_us": t1, "attempted_minor": 1800})
    fx.event("reject", t1 + 60000 * 1000, ticket="t1", op="op1",
             data={"attempted_minor": 1000, "effective_us": t1 + 60000 * 1000},
             entries=[{"kind": "reject", "held": -1800}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, t1 + 10**9)
    row = rep["buckets"][0]["accounts"][0]
    assert row["rejected"] == 1 and row["rejected_volume_minor"] == 1800, row


@with_databases
def test_operations_filters_and_pin_no_leak():
    fx = Fx()
    fx.basic()
    ops = R.listing(fx.db, "operations", {"account": "a1"}, local_us(2026, 4, 1))
    assert [i["id"] for i in ops["items"]] == ["op1"]
    assert R.listing(fx.db, "operations", {"account": "nope"}, local_us(2026, 4, 1))["items"] == []
    assert R.listing(fx.db, "operations", {"op": "op1"}, local_us(2026, 4, 1))["items"][0]["id"] == "op1"
    assert R.listing(fx.db, "operations", {"result": "won"}, local_us(2026, 4, 1))["items"]
    # Pin before accept: ticket detail must not leak later accepted fields from row projection.
    ids_pin = fx.db.execute("SELECT MIN(seq) FROM events WHERE kind='accept'").fetchone()[0]
    assert R.listing(fx.db, "tickets", {"id": "t1", "as_of_seq": ids_pin - 1},
                     local_us(2026, 4, 1))["items"] == []


@with_databases
def test_incomplete_accept_not_real_and_malformed_no_crash():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"incomplete": True, "accepted_minor": 1500},
             entries=[{"kind": "unknown_upper", "held": 1500}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, t1 + 1000)
    row = rep["buckets"][0]["accounts"][0]
    assert row["accepted"] == 0 and row["turnover"] == 0 and row["unknown_count"] == 1, row
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t1 + 1000)["items"][0]
    assert item["submission"] == "unknown", item
    # Malformed filters must raise BetError(400) or return empty, never crash with other types.
    from surebet.inspector.redesign.bettracker_store import BetError
    for fn in (lambda: R.report(fx.db, {"period": [], "from": {}}, 1),
               lambda: R.report(fx.db, {"from": ["2026-01-01"]}, 1),
               lambda: R.listing(fx.db, "tickets", {"limit": "x", "cursor": {}}, 1),
               lambda: R.listing(fx.db, "operations", {"limit": []}, 1),
               lambda: R.listing(fx.db, "audit", {"op": []}, 1),
               lambda: R.listing(fx.db, "bogus", {}, 1)):
        try:
            fn()
        except BetError as e:
            assert e.status == 400, (e.code, e.status)
        except Exception as e:
            raise AssertionError(f"non-BetError crash: {type(e).__name__}: {e}") from e



@with_databases
def test_audit_pagination_cursor_sql():
    fx = Fx(); fx.basic()
    p1 = R.listing(fx.db, "audit", {"limit": 2}, local_us(2026, 4, 1))
    assert len(p1["items"]) == 2 and p1["next_cursor"]
    p2 = R.listing(fx.db, "audit", {"limit": 2, "cursor": p1["next_cursor"]}, local_us(2026, 4, 1))
    seqs1 = [i["seq"] for i in p1["items"]]; seqs2 = [i["seq"] for i in p2["items"]]
    assert max(seqs2) < min(seqs1), (seqs1, seqs2)
    seen = seqs1 + seqs2
    cur = p2["next_cursor"]
    while cur:
        pg = R.listing(fx.db, "audit", {"limit": 2, "cursor": cur}, local_us(2026, 4, 1))
        seen += [i["seq"] for i in pg["items"]]; cur = pg["next_cursor"]
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)), seen


@with_databases
def test_history_only_true_acceptances():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    # incomplete accept attempt must not count as verdict sample / accepted.
    fx.db.execute("INSERT INTO attempts VALUES ('ai','t1',?,?,1500,'2.00',1500,NULL,1500,NULL,'h','unknown')",
                  (local_us(2026, 4, 10, 10), local_us(2026, 4, 10, 10)))
    fx.event("accept", local_us(2026, 4, 10, 10), ticket="t1", op="op1",
             data={"incomplete": True, "accepted_minor": 1500},
             entries=[{"kind": "unknown_upper", "held": 1500}])
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football"}}, local_us(2026, 4, 15, 12))["a1"]
    assert h["accepted"] == 0 and h["verdict_samples"] == 0, h
    assert h["unknown"] == 1
    from surebet.inspector.redesign.bettracker_store import BetError
    for fn in (lambda: R.listing(fx.db, "tickets", {"unknown_key": 1}, 1),
               lambda: R.report(fx.db, {"unknown_key": 1}, 1),
               lambda: R.listing(fx.db, "audit", {"cursor": "not-a-cursor"}, 1)):
        try:
            fn(); raise AssertionError("accepted bad input")
        except BetError as e:
            assert e.status == 400, (e.code, e.status)



@with_databases
def test_history_unclicked_unknown_not_in_failure_rate():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    now = local_us(2026, 4, 15, 12)
    # One clicked accepted attempt (60s verdict) in segment football/1x2.
    fx.db.execute("INSERT INTO attempts VALUES ('ac','t1',?,?,1000,'2.00',1000,NULL,1000,?, 'h','accepted')",
                  (local_us(2026, 4, 10, 10), local_us(2026, 4, 10, 10),
                   local_us(2026, 4, 10, 10) + 60 * 1_000_000))
    fx.event("accept", local_us(2026, 4, 10, 10), ticket="t1", op="op1",
             data={"external_id": "hc1", "accepted_minor": 1000, "accepted_odds": "2.00",
                   "accepted_us": local_us(2026, 4, 10, 10)},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    # Unclicked unknown on another ticket, SAME segment: reported separately, not clicked.
    fx.ticket("tu", ordinal=1)
    fx.event("unknown", local_us(2026, 4, 11, 10), ticket="tu", op="op1",
             data={"upper_minor": 1500}, entries=[{"kind": "unknown_upper", "held": 1500}])
    # Unclicked unknown on hokej segment: must be filtered out entirely for football row.
    fx.op("oph", snapshot={"sport": "hokej", "home": "C", "away": "D", "canonical_market": "1x2", "legs": []})
    fx.ticket("th", oid="oph", ordinal=0)
    fx.event("unknown", local_us(2026, 4, 12, 10), ticket="th", op="oph",
             data={"upper_minor": 900}, entries=[{"kind": "unknown_upper", "held": 900}])
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h["attempts"] == 1 and h["accepted"] == 1, h
    assert h["failure_rate"] == 0.0, h  # unclicked unknown not in denominator/numerator
    assert h["unknown"] == 1, h  # reported separately (same segment only)
    assert h["unclicked_unknown"] == 1, h
    unk = [s for s in h["samples"] if s["verdict"] == "unknown"]
    assert unk and unk[0]["submitted_us"] is None and unk[0]["sport"] == "football", unk
    assert all(s["ticket"] != "th" for s in h["samples"]), h["samples"]


@with_databases
def test_full_reopen_not_double_counted_across_periods():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "r1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec1 = fx.event("decision", t2, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000})
    cr1 = fx.event("credit", t2 + 1000, ticket="t1", op="op1",
                   data={"decision_seq": dec1, "cost_minor": 1000, "gross_minor": 2000,
                         "fee_minor": 0, "credited_us": t2 + 1000},
                   entries=[{"kind": "credit", "cash": 2000, "open_cost": -1000, "settled_cost": 1000, "pnl": 1000}])
    # Full reopen next day: correction_reversal negates original credit same-day chronology.
    t3 = local_us(2026, 3, 31, 10)
    dec2 = fx.event("decision", t3, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t2, "cost_minor": 1000,
                          "reopens_seq": cr1, "reopen_reversed": True,
                          "debited_us": t3, "debit_minor": 2000},
                    entries=[{"kind": "correction_reversal", "cash": -2000, "open_cost": 1000,
                              "settled_cost": -1000, "pnl": -1000}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-04-01"}, t3 + 10**9)
    d30 = rep["buckets"][2]["accounts"][0]
    d31 = rep["buckets"][3]["accounts"][0]
    tot = rep["totals_by_currency"][0]
    # Day of original credit keeps +1000 historically; reopen day nets -1000 chronologically;
    # whole-range pnl must be 0 (not +2000, and settled not double-counted).
    assert tot["pnl"] == 0 and tot["settled_cost"] == 0 and tot["cash"] == 9000, tot
    assert tot["credits_count"] == 0, tot
    assert d30["pnl"] == 1000 and d31["pnl"] == -1000, (d30, d31)
    # Cash basis is chronological: bucket cash after reopen excludes the debited gross.
    assert d31["cash"] == 9000 and d31["capital"] == 10000, d31  # capital = cash+open(1000 reopened stake restores open_cost)



@with_databases
def test_out_of_seq_earlier_effective_not_dropped():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    # Later-dated events first in seq; opening corrected/backdated afterwards (higher seq).
    t_acc = local_us(2026, 3, 29, 10)
    fx.event("accept", t_acc, ticket="t1", op="op1",
             data={"external_id": "o1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t_acc},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t_open = local_us(2026, 3, 28, 8)
    fx.event("legacy_opening", t_open, data={"kind": "legacy_opening", "opening_minor": 10000},
             entries=[{"kind": "legacy_opening", "cash": 10000}])
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-03-30"}, t_acc + 10**6)
    assert rep["buckets"][0]["accounts"], rep["buckets"]
    assert rep["buckets"][0]["accounts"][0]["cash"] == 10000, rep["buckets"][0]
    assert rep["totals_by_currency"][0]["turnover"] == 1000


@with_databases
def test_reserve_hold_and_not_submitted_distinct():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("reserve", t1, ticket="t1", op="op1", data={"amount": 1800},
             entries=[{"kind": "reserve", "held": 1800}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t1 + 1000)["items"][0]
    assert item["hold_minor"] == 1800 and item["submission"] == "planned", item
    # not_submitted releases hold, is NOT rejected (history + listing).
    fx.event("not_submitted", t1 + 5000, ticket="t1", op="op1",
             data={"reason": "never clicked", "effective_us": t1 + 5000},
             entries=[{"kind": "not_submitted", "held": -1800}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t1 + 6000)["items"][0]
    assert item["submission"] == "not_submitted" and item["hold_minor"] == 0, item
    assert R.listing(fx.db, "tickets", {"state": "not_submitted"}, t1 + 6000)["items"]
    assert R.listing(fx.db, "tickets", {"state": "rejected"}, t1 + 6000)["items"] == []
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-29", "to": "2026-03-30"}, t1 + 6000)
    row = rep["buckets"][0]["accounts"][0]
    assert row["rejected"] == 0, row
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football"}}, t1 + 6000)["a1"]
    assert h["rejected"] == 0 and h["failure_rate"] in (None, 0.0), h


@with_databases
def test_legacy_import_hold_and_exclude():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 20, 10)  # backdated legacy import
    fx.event("legacy_import", t1, ticket="t1", op="op1",
             data={"kind": "legacy_import", "legacy_status": "pending"},
             entries=[{"kind": "legacy_unknown", "held": 3000}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t1 + 10**9)["items"][0]
    assert item["hold_minor"] == 3000 and item["submission"] == "unknown", item
    assert item["legacy_status"] == "unreviewed"
    fx.event("legacy_exclude", t1 + 5000, ticket="t1", op="op1",
             data={"reason": "x"}, entries=[{"kind": "legacy_exclude", "held": -3000}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t1 + 10**9)["items"][0]
    assert item["hold_minor"] == 0 and item["submission"] == "not_submitted", item
    assert item["legacy_status"] == "excluded"


@with_databases
def test_reopened_lost_decision_superseded_and_mixed():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    t1 = local_us(2026, 3, 29, 10)
    fx.event("accept", t1, ticket="t1", op="op1",
             data={"external_id": "l1", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    t2 = local_us(2026, 3, 30, 10)
    dec_lost = fx.event("decision", t2, ticket="t1", op="op1",
                        data={"result": "lost", "decided_us": t2, "cost_minor": 1000},
                        entries=[{"kind": "credit", "cash": 0, "open_cost": -1000, "settled_cost": 1000, "pnl": -1000}])
    # Full reopen of the lost-as-credit decision itself.
    t3 = local_us(2026, 3, 31, 10)
    dec2 = fx.event("decision", t3, ticket="t1", op="op1",
                    data={"result": "won", "decided_us": t3, "cost_minor": 1000,
                          "reopens_seq": dec_lost, "reopen_reversed": True,
                          "debited_us": t3, "debit_minor": 0},
                    entries=[{"kind": "correction_reversal", "cash": 0, "open_cost": 1000,
                              "settled_cost": -1000, "pnl": 1000}])
    item = R.listing(fx.db, "tickets", {"id": "t1"}, t3 + 1000)["items"][0]
    lost = [d for d in item["decisions"] if d["seq"] == dec_lost][0]
    assert lost["superseded"] is True, item["decisions"]
    assert item["credited"] is False, item  # superseded loss-credit must not stay credited
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-30", "to": "2026-03-31"}, t2 + 1000)
    assert rep["buckets"][0]["accounts"][0]["credits_count"] == 1
    rep_all = R.report(fx.db, {"period": "day", "from": "2026-03-28", "to": "2026-04-01"}, t3 + 1000)
    assert rep_all["totals_by_currency"][0]["credits_count"] == 0, rep_all["totals_by_currency"]
    reopened = R.listing(fx.db, "tickets", {"from": "2026-03-31", "to": "2026-04-01",
                         "basis": "credited"}, t3 + 1000)["items"]
    assert [(i["id"], i["period_pnl_minor"]) for i in reopened] == [("t1", 1000)]
    # Mixed: two effective decisions won+lost -> result mixed (once credited).
    fx.ticket("tm", ordinal=1)
    fx.event("accept", t1, ticket="tm", op="op1",
             data={"external_id": "m1", "accepted_minor": 2000, "accepted_odds": "2.00", "accepted_us": t1},
             entries=[{"kind": "accept", "cash": -2000, "open_cost": 2000, "turnover": 2000}])
    da = fx.event("decision", t2, ticket="tm", op="op1",
                  data={"result": "won", "decided_us": t2, "cost_minor": 1000})
    fx.event("credit", t2 + 1000, ticket="tm", op="op1",
             data={"decision_seq": da, "cost_minor": 1000, "gross_minor": 2000, "fee_minor": 0, "credited_us": t2 + 1000},
             entries=[{"kind": "credit", "cash": 2000, "open_cost": -1000, "settled_cost": 1000, "pnl": 1000}])
    db_ = fx.event("decision", t2 + 2000, ticket="tm", op="op1",
                   data={"result": "lost", "decided_us": t2 + 2000, "cost_minor": 1000},
                   entries=[{"kind": "credit", "cash": 0, "open_cost": -1000, "settled_cost": 1000, "pnl": -1000}])
    mix = R.listing(fx.db, "tickets", {"id": "tm"}, t2 + 3000)["items"][0]
    assert mix["result"] == "mixed", mix["decisions"]



@with_databases
def test_history_not_submitted_attempt_not_rejected():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t = local_us(2026, 4, 10, 10)
    fx.db.execute("INSERT INTO attempts VALUES ('a1','t1',?,?,1000,'2.00',1000,NULL,1000,?, 'h','rejected')",
                  (t, t, t + 60 * 1_000_000))
    fx.event("not_submitted", t + 1000, ticket="t1", op="op1",
             data={"reason": "x", "effective_us": t + 1000},
             entries=[{"kind": "not_submitted", "held": -1000}])
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football"}}, local_us(2026, 4, 15, 12))["a1"]
    assert h["rejected"] == 0 and h["verdict_samples"] == 0 and h["attempts"] == 0, h



@with_databases
def test_history_preparations_separate_from_clicks():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    now = local_us(2026, 4, 15, 12)
    t_prep = local_us(2026, 4, 10, 10)
    # prepare (request_id = prepare_id in data) -> prepared 90s later, price changed vs planned 2.00.
    fx.event("prepare", t_prep, ticket="t1", op="op1",
             data={"prepare_id": "prep-1", "method": "manual"}, recorded=t_prep)
    fx.event("prepared", t_prep + 90 * 1_000_000, ticket="t1", op="op1",
             data={"prepare_id": "prep-1", "observed_odds": "2.10"},
             recorded=t_prep + 90 * 1_000_000)
    # second prepare -> prepare_failed (no price): count preparation, not prepared, no price sample.
    fx.event("prepare", t_prep + 2000, ticket="t1", op="op1",
             data={"prepare_id": "prep-2", "method": "guest"}, recorded=t_prep + 2000)
    fx.event("prepare_failed", t_prep + 2000 + 30 * 1_000_000, ticket="t1", op="op1",
             data={"prepare_id": "prep-2", "reason": "gone"},
             recorded=t_prep + 2000 + 30 * 1_000_000)
    # A declined declared-vs-planned change on a click must NOT count as price change.
    fx.db.execute("INSERT INTO attempts VALUES ('ac','t1',?,?,1800,'1.80',1800,NULL,1800,?, 'h','accepted')",
                  (t_prep + 100 * 1_000_000, t_prep + 100 * 1_000_000,
                   t_prep + 100 * 1_000_000 + 60 * 1_000_000))
    fx.event("accept", t_prep + 100 * 1_000_000, ticket="t1", op="op1",
             data={"external_id": "hp1", "accepted_minor": 1800, "accepted_odds": "1.80",
                   "accepted_us": t_prep + 100 * 1_000_000},
             entries=[{"kind": "accept", "cash": -1800, "open_cost": 1800, "turnover": 1800}])
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna", "max_minor": 4321}],
                  {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h["preparations"] == 2 and h["prepared"] == 1, h
    assert h["prep_p95_us"] == 90 * 1_000_000, h
    # price_changes: from observed_odds vs planned (2.10 vs 2.00 fixture planned) = 1; declared 1.80 ignored.
    assert h["price_changes"] == 1, h["samples"]
    assert h["attempts"] == 1 and h["accepted"] == 1 and h["verdict_samples"] == 1
    assert h["free_limit_minor"] == 4321, h  # supplied remaining max wins verbatim
    # No-observation account: price_changes must be None, prep_p95 None.
    fx2 = Fx(); fx2.account(); fx2.op(); fx2.ticket()
    h2 = R.history(fx2.db, [{"id": "a1", "book": "fortuna"}],
                   {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h2["preparations"] == 0 and h2["prepared"] == 0
    assert h2["prep_p95_us"] is None and h2["price_changes"] is None, h2


@with_databases
def test_history_verdict_requires_family_and_proven_timing():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    now = local_us(2026, 4, 15, 12)
    # Attempt without decided_us and provider_state accepted: timing unproven -> not a verdict sample.
    fx.db.execute("INSERT INTO attempts VALUES ('ax','t1',?,?,1000,'2.00',1000,NULL,1000,NULL,'h','accepted')",
                  (local_us(2026, 4, 10, 10), local_us(2026, 4, 10, 10)))
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h["verdict_samples"] == 0 and h["p95_verdict_us"] is None, h
    # Negative duration (decided before submitted) must be excluded.
    fx2 = Fx(); fx2.account(); fx2.op(); fx2.ticket()
    fx2.db.execute("INSERT INTO attempts VALUES ('an','t1',?,?,1000,'2.00',1000,NULL,1000,?, 'h','rejected')",
                   (local_us(2026, 4, 10, 10), local_us(2026, 4, 10, 10),
                    local_us(2026, 4, 10, 10) - 5 * 1_000_000))
    h2 = R.history(fx2.db, [{"id": "a1", "book": "fortuna"}],
                   {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h2["verdict_samples"] == 0, h2



@with_databases
def test_history_segment_missing_market_and_failed_price():
    fx = Fx()
    fx.account()
    fx.op(snapshot={"sport": "football", "home": "A", "away": "B", "legs": []})  # no canonical_market
    fx.ticket()
    now = local_us(2026, 4, 15, 12)
    t = local_us(2026, 4, 10, 10)
    fx.db.execute("INSERT INTO attempts VALUES ('am','t1',?,?,1000,'2.00',1000,NULL,1000,?, 'h','accepted')",
                  (t, t, t + 60 * 1_000_000))
    fx.event("prepare", t, ticket="t1", op="op1", data={"prepare_id": "pf1"}, recorded=t)
    fx.event("prepare_failed", t + 10 * 1_000_000, ticket="t1", op="op1",
             data={"prepare_id": "pf1", "observed_odds": "2.50"}, recorded=t + 10 * 1_000_000)
    # market_want set but snapshot market missing -> NOT matched anywhere.
    h = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                  {"snapshot": {"sport": "football", "canonical_market": "1x2"}}, now)["a1"]
    assert h["attempts"] == 0 and h["preparations"] == 0 and h["price_changes"] is None, h
    # Without market_want, prepare_failed observed price counts as price change.
    h2 = R.history(fx.db, [{"id": "a1", "book": "fortuna"}],
                   {"snapshot": {"sport": "football"}}, now)["a1"]
    assert h2["preparations"] == 1 and h2["prepared"] == 0, h2
    assert h2["price_changes"] == 1, h2



@with_databases
def test_listing_op_filter_period_sums_and_day_split():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    fx.op("op2")
    fx.ticket("t2", oid="op2", ordinal=0)
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    # t1 accepted 29 Mar, credited 30 Mar; t2 accepted+lost-credited 30 Mar.
    ta = local_us(2026, 3, 29, 10)
    fx.event("accept", ta, ticket="t1", op="op1",
             data={"external_id": "d1", "accepted_minor": 1800, "accepted_odds": "2.00", "accepted_us": ta},
             entries=[{"kind": "accept", "cash": -1800, "open_cost": 1800, "turnover": 1800}])
    tb = local_us(2026, 3, 30, 10)
    dec = fx.event("decision", tb, ticket="t1", op="op1",
                   data={"result": "won", "decided_us": tb, "cost_minor": 1800})
    fx.event("credit", tb + 1000, ticket="t1", op="op1",
             data={"decision_seq": dec, "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0, "credited_us": tb + 1000},
             entries=[{"kind": "credit", "cash": 3600, "open_cost": -1800, "settled_cost": 1800, "pnl": 1800}])
    fx.event("accept", tb, ticket="t2", op="op2",
             data={"external_id": "d2", "accepted_minor": 500, "accepted_odds": "2.00", "accepted_us": tb},
             entries=[{"kind": "accept", "cash": -500, "open_cost": 500, "turnover": 500}])
    fx.event("decision", tb + 2000, ticket="t2", op="op2",
             data={"result": "lost", "decided_us": tb + 2000, "cost_minor": 500},
             entries=[{"kind": "credit", "cash": 0, "open_cost": -500, "settled_cost": 500, "pnl": -500}])
    pin_now = tb + 3000
    only = R.listing(fx.db, "tickets", {"op": "op1"}, pin_now)
    assert [i["id"] for i in only["items"]] == ["t1"], only
    # Period sums exact [from,to) and match report buckets for same interval.
    day30 = R.listing(fx.db, "tickets",
                      {"from": "2026-03-30", "to": "2026-03-31", "basis": "credited", "limit": 50}, pin_now)
    by_id = {i["id"]: i for i in day30["items"]}
    assert set(by_id) >= {"t1", "t2"}, by_id  # lost decision-credit is a credited movement too
    rep = R.report(fx.db, {"period": "day", "from": "2026-03-30", "to": "2026-03-31"}, pin_now)
    rep_row = rep["buckets"][0]["accounts"][0]
    assert sum(i["period_pnl_minor"] for i in by_id.values()) == rep_row["pnl"], (by_id, rep_row)
    assert sum(i["period_settled_minor"] for i in by_id.values()) == rep_row["settled_cost"]
    assert by_id["t1"]["period_turnover_minor"] == 0 and by_id["t1"]["period_pnl_minor"] == 1800
    assert by_id["t2"]["period_turnover_minor"] == 500 and by_id["t2"]["period_pnl_minor"] == -500
    dec30 = R.listing(fx.db, "tickets",
                      {"from": "2026-03-30", "to": "2026-03-31", "basis": "decision", "limit": 50}, pin_now)
    assert {i["id"] for i in dec30["items"]} >= {"t1", "t2"}


@with_databases
def test_listing_pin_no_new_tickets_or_future_state():
    fx = Fx()
    fx.account(); fx.op(); fx.ticket()
    t0 = local_us(2026, 3, 28, 8)
    fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
             entries=[{"kind": "cash", "cash": 10000}])
    fx.event("reserve", t0 + 1000, ticket="t1", op="op1", data={"amount": 1800},
             entries=[{"kind": "reserve", "held": 1800}])
    pin_seq = fx.db.execute("SELECT MAX(seq) FROM events").fetchone()[0]
    # Ticket + prepare + attempt created AFTER the pin must not leak into pinned listing.
    fx.db.execute("INSERT INTO attempts VALUES ('future','t1',?,NULL,1800,'2.00',1800,NULL,NULL,NULL,'h',NULL)",
                  (t0 + 999999,))
    fx.db.execute("INSERT INTO holds VALUES ('t1','reserved',1800,?,NULL)", (t0 + 1000,))
    fx.db.execute("INSERT INTO reviews VALUES ('r-future','op1','t1','a1','x',?,NULL,NULL)", (pin_seq + 5,))
    fx.ticket("tnew", ordinal=1)
    fx.event("prepare", t0 + 2000, ticket="t1", op="op1", data={"prepare_id": "pp1"}, recorded=t0 + 2000)
    item = R.listing(fx.db, "tickets", {"id": "t1", "as_of_seq": pin_seq}, t0 + 9999)["items"][0]
    assert item["submission"] == "planned" and item["attempts"] == [] and item["holds"] and item["holds"][0]["amount"] == 1800, item  # hold synthesized at pin, future row not leaked
    assert item["reviews"] == [], item
    names = [i["id"] for i in R.listing(fx.db, "tickets", {"as_of_seq": pin_seq}, t0 + 9999)["items"]]
    assert "tnew" not in names, names
    # At current pin, preparing state derives from the prepare event.
    cur = R.listing(fx.db, "tickets", {"id": "t1"}, t0 + 9999)["items"][0]
    assert cur["submission"] == "preparing" and cur["prepare_id"] == "pp1", cur


@with_databases
def test_ticket_op_versions_follow_operation_history():
    fx = Fx()
    fx.account()
    t0 = local_us(2026, 3, 28, 8)
    fx.op("scan")
    fx.db.execute("UPDATE operations SET origin='scanner', version=3 WHERE id='scan'")
    fx.ticket("a", "scan")
    fx.ticket("b", "scan", ordinal=1)
    fx.event("reserve", t0, op="scan", ticket="a")
    fx.event("reserve", t0, op="scan", ticket="b")
    fx.event("versions", t0, data={"changes": {"operations": {"scan": [0, 1]}}})
    fx.op("ext")
    fx.ticket("c", "ext")
    fx.event("record_external", t0, op="ext", ticket="c", data={"submission": "rejected"})
    first = fx.event("versions", t0, data={"changes": {"operations": {"ext": [0, 1]}}})
    fx.event("prepare", t0 + 1, op="scan", ticket="a")
    second = fx.event("versions", t0 + 1, data={"changes": {"operations": {"scan": [1, 2]}}})
    fx.event("prepared", t0 + 2, op="scan", ticket="a")
    third = fx.event("versions", t0 + 2, data={"changes": {"operations": {"scan": [2, 3]}}})
    fx.event("close", t0 + 3, op="ext")
    last = fx.event("versions", t0 + 3, data={"changes": {"operations": {"ext": [1, 2]}}})
    fx.db.execute("UPDATE operations SET version=2 WHERE id='ext'")

    for pin, scan, ext in ((first, 1, 1), (second, 2, 1), (third, 3, 1), (last, 3, 2)):
        query = {"as_of_seq": pin, "sport": "football"}
        ops = R.listing(fx.db, "operations", query)["items"]
        tickets = R.listing(fx.db, "tickets", query)["items"]
        assert {o["id"]: o["version"] for o in ops} == {"scan": scan, "ext": ext}
        assert {t["id"]: t["op_version"] for t in tickets} == {"a": scan, "b": scan, "c": ext}
    timed = R.listing(fx.db, "tickets", {"id": "b", "op": "scan"}, as_of_us=t0 + 1)
    assert timed["as_of_seq"] == second and timed["items"][0]["op_version"] == 2
    assert R.listing(fx.db, "tickets", {"as_of_seq": 0})["items"] == []


def test_migrated_ticket_cursor_cannot_authorize_stale_operation():
    from surebet.inspector.tests_bettracker_v2 import request
    from surebet.inspector.redesign.bettracker_store import Ledger
    from surebet.inspector.redesign.tests_bettracker import _expect
    from surebet.inspector.redesign.tests_bettracker_backup import NOW_US, _make_v1_betstore, _make_v2_ledger

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        source, path = root / "v1.db", root / "v2.db"
        _make_v1_betstore(source)
        pin = _make_v2_ledger(source, path)
        with Ledger(path, now=lambda: NOW_US) as ledger:
            def exclude(row):
                view = ledger.read("overview")
                account = next(a for a in view["accounts"] if a["id"] == row["account"])
                data = dict(ticket=row["id"], reason="Kontrola migrácie",
                            evidence=dict(type="account_history", reference="fixture", at_us=NOW_US))
                command = request("legacy_exclude", data, control=view["control"],
                                  accounts={account["id"]: account["version"]},
                                  op=row["op_version"], ticket=row["version"])
                return ledger.apply("owner", command)

            first = ledger.read("tickets", {"limit": 1})
            assert first["as_of_seq"] == pin and first["next_cursor"]
            query = dict(limit=1, cursor=first["next_cursor"], as_of_seq=pin)
            before, = ledger.read("tickets", query)["items"]
            # Only the sibling changes. The migrated operation has no initial versions event.
            changed = exclude(first["items"][0])
            old, = ledger.read("tickets", query)["items"]
            current, = ledger.read("tickets", {"id": before["id"]})["items"]
            assert old["id"] == before["id"] and old["legacy_status"] == "unreviewed"
            assert old["version"] == before["version"] == current["version"]
            assert current["op_version"] == changed["versions"]["op"] > before["op_version"]
            _expect(lambda: exclude(old), "stale_version", 409)
            assert ledger.read("overview")["last_seq"] == changed["summary"]["last_seq"]
            op, = ledger.read("operations", {"id": old["op"], "as_of_seq": pin})["items"]
            assert old["op_version"] == before["op_version"] == op["version"] == 1
            assert all(t["op_version"] == op["version"] for t in op["tickets"])
            assert exclude(current)["versions"]["op"] == current["op_version"] + 1


@with_databases
def test_operations_listing_pin_no_future_leak():
    """P2: _listing_operations musí rešpektovať as_of_seq pin na operations aj tickets."""
    fx = Fx()
    fx.account()
    t0 = local_us(2026, 3, 28, 8)
    s_open = fx.event("cash", t0, data={"kind": "opening", "amount_minor": 10000},
                      entries=[{"kind": "cash", "cash": 10000}])
    # Pred vytvorením op1 musí byť zoznam operácií k as_of_seq=s_open prázdny.
    fx.op("op1", created=t0 + 1000, state="closed")
    fx.ticket("t1", oid="op1", account="a1", ordinal=0)
    fx.event("select", t0 + 1000, op="op1", data={})
    s_sel = fx.event("versions", t0 + 1000, data={"changes": {"operations": {"op1": [0, 1]}}, "control": 0})
    fx.event("reserve", t0 + 2000, ticket="t1", op="op1", data={"rev": 1, "amount": 1800},
             entries=[{"kind": "reserve", "held": 1800}])
    fx.event("state", t0 + 2000, op="op1", data={"before": "selected", "after": "reserved"})
    s_res = fx.event("versions", t0 + 2000, data={"changes": {"operations": {"op1": [1, 2]}}, "control": 0})
    fx.event("accept", t0 + 3000, ticket="t1", op="op1",
             data={"external_id": "e1", "accepted_minor": 1800, "accepted_odds": "2.00", "accepted_us": t0 + 3000},
             entries=[{"kind": "accept", "cash": -1800, "held": -1800, "open_cost": 1800, "turnover": 1800}])
    s_acc = fx.event("state", t0 + 3000, op="op1", data={"before": "reserved", "after": "all_accepted"})
    s_dec = fx.event("decision", t0 + 4000, ticket="t1", op="op1",
                     data={"result": "won", "decided_us": t0 + 4000, "cost_minor": 1800})
    fx.event("close", t0 + 5000, op="op1", data={}, recorded=t0 + 5000)

    before = R.listing(fx.db, "operations", {"as_of_seq": s_open}, t0 + 9999)
    assert before["as_of_seq"] == s_open and before["items"] == [], before

    at_sel = R.listing(fx.db, "operations", {"as_of_seq": s_sel}, t0 + 9999)
    assert len(at_sel["items"]) == 1
    assert at_sel["items"][0]["state"] == "selected"
    assert at_sel["items"][0]["ticket_ids"] == []
    assert R.listing(fx.db, "operations", {"account": "a1", "as_of_seq": s_sel}, t0 + 9999)["items"] == []
    assert R.listing(fx.db, "operations", {"book": "fortuna", "as_of_seq": s_sel}, t0 + 9999)["items"] == []

    at_res = R.listing(fx.db, "operations", {"as_of_seq": s_res}, t0 + 9999)
    assert at_res["items"][0]["state"] == "reserved"
    assert at_res["items"][0]["ticket_ids"] == ["t1"]
    assert R.listing(fx.db, "operations", {"state": "closed", "as_of_seq": s_res}, t0 + 9999)["items"] == []
    assert R.listing(fx.db, "operations", {"result": "won", "as_of_seq": s_res}, t0 + 9999)["items"] == []

    at_acc = R.listing(fx.db, "operations", {"as_of_seq": s_acc}, t0 + 9999)
    assert R.listing(fx.db, "operations", {"result": "open", "as_of_seq": s_acc}, t0 + 9999)["items"]
    assert R.listing(fx.db, "operations", {"result": "won", "as_of_seq": s_acc}, t0 + 9999)["items"] == []
    assert at_acc["items"][0]["closed_us"] is None

    at_dec = R.listing(fx.db, "operations", {"as_of_seq": s_dec, "result": "won"}, t0 + 9999)
    assert len(at_dec["items"]) == 1

    # Op-level expired (ticket=None) musí vrátiť state='abandoned' a closed_us=recorded_us;
    # ticket-level expired (ticket!=None, submission in data) nesmie zmeniť stav operácie na abandoned.
    # Quote failure (denied action='quote') musí vrátiť state='selected' pri approved_plan=None.
    fx.op("op2", created=t0 + 6000, state="abandoned")
    fx.event("select", t0 + 6000, op="op2", data={})
    s_q1 = fx.event("quote", t0 + 6100, op="op2", data={"first_rev": 1, "last_rev": 1})
    s_den = fx.event("denied", t0 + 6200, op="op2", data={"action": "quote", "error": "infeasible"},
                     recorded=t0 + 6200)
    s_q2 = fx.event("quote", t0 + 6300, op="op2", data={"first_rev": 2, "last_rev": 2})
    s_exp = fx.event("expired", t0 + 6400, op="op2", data={}, recorded=t0 + 6400)
    fx.event("versions", t0 + 6400, data={"changes": {"operations": {"op2": [0, 1]}}, "control": 0})
    assert R.listing(fx.db, "operations", {"id": "op2", "as_of_seq": s_q1}, t0 + 9999)["items"][0]["state"] == "allocated"
    assert R.listing(fx.db, "operations", {"id": "op2", "as_of_seq": s_den}, t0 + 9999)["items"][0]["state"] == "selected"
    assert R.listing(fx.db, "operations", {"id": "op2", "as_of_seq": s_q2}, t0 + 9999)["items"][0]["state"] == "allocated"
    exp_item = R.listing(fx.db, "operations", {"id": "op2", "as_of_seq": s_exp}, t0 + 9999)["items"][0]
    assert exp_item["state"] == "abandoned" and exp_item["closed_us"] == t0 + 6400, exp_item

    # Ticket-level expired na op3 nesmie označiť operáciu ako abandoned.
    fx.op("op3", created=t0 + 7000, state="recovery_required")
    fx.ticket("t3", oid="op3", account="a1", ordinal=0)
    fx.event("select", t0 + 7000, op="op3", data={})
    fx.event("reserve", t0 + 7100, ticket="t3", op="op3", data={"rev": 1, "amount": 1800},
             entries=[{"kind": "reserve", "held": 1800}])
    fx.event("state", t0 + 7100, op="op3", data={"before": "allocated", "after": "reserved"})
    s_texp = fx.event("expired", t0 + 7200, ticket="t3", op="op3",
                      data={"submission": "awaiting_manual"}, recorded=t0 + 7200)
    fx.event("state", t0 + 7200, op="op3", data={"before": "reserved", "after": "recovery_required"})
    texp_item = R.listing(fx.db, "operations", {"id": "op3", "as_of_seq": s_texp}, t0 + 9999)["items"][0]
    assert texp_item["state"] == "reserved" and texp_item["closed_us"] is None, texp_item


@with_databases
def test_clipped_month_drilldown():
    fx = Fx(); fx.basic()
    now = local_us(2026, 4, 1, 12)
    opts = {"period": "month", "from": "2026-03-30", "to": "2026-04-01"}
    bucket, = R.report(fx.db, opts, now)["buckets"]
    for basis, field, key in (("accepted", "period_turnover_minor", "turnover"),
                              ("credited", "period_pnl_minor", "pnl")):
        filt = {"basis": basis, "from": bucket["from"], "to": bucket["to"]}
        detail = R.listing(fx.db, "tickets", filt, now)["items"]
        assert sum(t[field] for t in detail) == bucket["accounts"][0][key], (basis, bucket)
    # The first available statement is on March 28, not March 1.
    assert R.report(fx.db, {"from": "2026-03-01", "to": "2026-04-01"}, now)["incomplete"]


class TicketVersionTests(unittest.TestCase):
    def test_scanner_versions_change_only_at_versions_events(self):
        from surebet.inspector.tests_bettracker_flow import Flow

        flow = Flow(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(flow.co.close)
        flow.ready()
        read = flow.co.read
        initial = read("tickets", {"op": flow.op})
        a, b = sorted(initial["items"], key=lambda t: t["ordinal"])
        with flow.co.store.locked() as db:
            reserve = db.execute("SELECT MIN(seq) FROM events WHERE kind='reserve'").fetchone()[0]
        self.assertFalse(read("tickets", {"as_of_seq": reserve - 1})["items"])
        first, = read("tickets", {"as_of_seq": reserve})["items"]
        self.assertEqual((first["id"], first["version"]), (a["id"], 0))

        submitted = flow.act("submitted", 0, submitted_us=flow.clock.us())["seq"]
        boundary = read("overview", {})["last_seq"]
        flow.clock.advance(1)
        correction = flow.act("correct", 0, target_seq=submitted, reason="fixture",
                              evidence=flow.evidence("fixture"), replacement={"submitted_us": flow.clock.us()})
        latest = read("tickets", {"op": flow.op})
        self.assertTrue(read("tickets", {"op": flow.op, "as_of_seq": initial["as_of_seq"]}) == initial)
        for pin, step in ((submitted, 0), (boundary, 1), (correction["correct_seq"], 1),
                          (correction["seq"], 1), (latest["as_of_seq"], 2)):
            with self.subTest(pin=pin):
                row, = read("tickets", {"id": a["id"], "account": a["account"], "as_of_seq": pin})["items"]
                op, = read("operations", {"id": flow.op, "as_of_seq": pin})["items"]
                self.assertEqual(row["version"], a["version"] + step)
                self.assertEqual(row["op_version"], op["version"])
                self.assertEqual([t["version"] for t in op["tickets"]], [row["version"], b["version"]])
        self.assertTrue(read("tickets", {"op": flow.op}) == latest)

    @staticmethod
    @with_databases
    def test_external_reversal_preserves_version_without_creating_ticket():
        fx = Fx()
        fx.account(); fx.op(); fx.ticket()
        t = local_us(2026, 3, 28, 8)
        fact = dict(op="op1", ticket="t1", data={"submission": "accepted"})
        original = fx.event("record_external", t, **fact)
        initial = fx.event("versions", t, data={"changes": {"tickets": {"t1": [0, 1]}}})
        reversal = fx.event("correct", t, ticket="t1", op="op1", reverses=original, recorded=t + 1)
        replaced = fx.event("record_external", t, **fact, recorded=t + 1)
        changed = fx.event("versions", t + 1, data={"changes": {"tickets": {"t1": [1, 2]}}})
        for pair in ([2], [2, True], [2, "3"], [2, 4]):
            malformed = fx.event("versions", t + 2, data={"changes": {"tickets": {"t1": pair}}})
        fx.event("versions", t + 3, data={"changes": {"tickets": {"t1": [2, 3]}}})
        for pin, expected in ((original, [0]), (initial, [1]), (reversal, []), (replaced, [1]),
                              (changed, [2]), (malformed, [2]), (fx.seq, [3])):
            items = R.listing(fx.db, "tickets", {"as_of_seq": pin, "sport": "football"})["items"]
            assert [i["version"] for i in items] == expected, pin
        timed, = R.listing(fx.db, "tickets", as_of_us=t + 1)["items"]
        assert timed["version"] == 2

    @staticmethod
    @with_databases
    def test_pinned_versions_do_not_issue_per_ticket_queries():
        fx = Fx()
        fx.account(); fx.op()
        t = local_us(2026, 3, 28, 8)
        ids = [f"t{i}" for i in range(16)]
        for i, tid in enumerate(ids):
            fx.ticket(tid, ordinal=i)
            fx.event("reserve", t, op="op1", ticket=tid)
        pin = fx.event("versions", t, data={"changes": {"tickets": {tid: [0, 1] for tid in ids}}})
        fx.event("versions", t + 1, data={"changes": {"tickets": {tid: [1, 2] for tid in ids}}})

        def count(**filters):
            queries = []
            fx.db.set_trace_callback(queries.append)
            try:
                page = R.listing(fx.db, "tickets", dict(as_of_seq=pin, **filters))
            finally:
                fx.db.set_trace_callback(None)
            assert [r["version"] for r in page["items"]] == [1] * (1 if filters else len(ids))
            # Reviews already have their own per-ticket lookup.
            return sum("from reviews" not in sql.lower() for sql in queries)

        assert count(id=ids[0]) == count()
        # Current reads still use the stored row, even with an incomplete fixture journal.
        current = R.listing(fx.db, "tickets")["items"]
        assert {r["id"]: r["version"] for r in current} == dict(fx.db.execute("SELECT id,version FROM tickets"))

    def test_migrated_cursor_and_nested_ticket_keep_version_over_http(self):
        import json
        from urllib.parse import urlencode

        from surebet.inspector import tests_bettracker_pro_api as http
        from surebet.inspector.bettracker import Coordinator
        from surebet.inspector.redesign.bettracker_store import Ledger
        from surebet.inspector.redesign.tests_bettracker_backup import NOW_US, _make_v1_betstore, _make_v2_ledger
        from surebet.inspector.tests_bettracker_v2 import request

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source, path = root / "v1.db", root / "v2.db"
        _make_v1_betstore(source)
        pin = _make_v2_ledger(source, path)
        co = Coordinator(Ledger(path, now=lambda: NOW_US), None, root / "unused", None, lambda: NOW_US / US)
        self.addCleanup(co.close)
        with co.store.locked() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM events WHERE kind='versions'").fetchone())
        auth = root / "fixture.hash"
        http._write_auth(auth)
        port = self.enterContext(http._running(co, auth, http._make_static(root)))

        def get(resource, **params):
            url = "/api/bettracker/v2/" + resource + "?" + urlencode(params)
            code, _, raw = http._call(port, "GET", url, headers=http.CREDS)
            self.assertEqual(code, 200)
            return json.loads(raw)

        def post(action, row, version, status, *, error="stale_version", **data):
            view = get("overview")
            account = next(a for a in view["accounts"] if a["id"] == row["account"])
            cmd = request(action, dict(ticket=row["id"], **data), control=view["control"],
                          accounts={account["id"]: account["version"]}, op=row["op_version"], ticket=version)
            code, _, raw = http._call(port, "POST", "/api/bettracker/v2/command", body=cmd, headers=http.POST_HDRS)
            self.assertEqual(code, status)
            if status == 409:
                self.assertEqual(json.loads(raw)["error"], error)
                self.assertEqual(get("overview")["last_seq"], view["last_seq"])

        first = get("tickets", limit=1)
        query = dict(limit=1, as_of_seq=pin, cursor=first["next_cursor"])
        before, = get("tickets", **query)["items"]
        post("submitted", before, 1, 409, error="invalid_transition", op=before["op"], submitted_us=NOW_US)
        evidence = dict(type="account_history", reference="fixture", at_us=NOW_US)
        accept = dict(external_id="fixture", accepted_minor=before["planned_minor"],
                      accepted_odds=before["planned_odds"], accepted_us=NOW_US, evidence=evidence)
        post("legacy_confirm", before, 1, 200, accept=accept, decisions=[], credits=[])
        mark = get("overview")["last_seq"]
        old, = get("tickets", **query)["items"]
        nested, = get("operations", id=old["op"], as_of_seq=pin)["items"]
        child = next(t for t in nested["tickets"] if t["id"] == old["id"])
        gap, = get("tickets", id=old["id"], as_of_seq=mark - 1)["items"]
        fresh, = get("tickets", id=old["id"])["items"]
        self.assertEqual([t["version"] for t in (before, old, child, gap, fresh)], [1, 1, 1, 1, 2])
        self.assertTrue(old == before)
        self.assertEqual((old["op_version"], nested["version"], fresh["op_version"]), (1, 1, 2))
        post("legacy_exclude", fresh, old["version"], 409, reason="fixture", evidence=evidence)
        data = dict(op=fresh["op"], result="lost", decided_us=NOW_US, cost_minor=accept["accepted_minor"],
                    evidence=evidence)
        post("decision", fresh, old["version"], 409, **data)
        post("decision", fresh, fresh["version"], 200, **data)
        current, = get("tickets", id=old["id"])["items"]
        self.assertEqual((current["legacy_status"], current["result"], current["version"]), ("confirmed", "lost", 3))
        self.assertTrue(get("tickets", **query)["items"] == [before])


def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(TicketVersionTests))
    if not result.wasSuccessful():
        raise SystemExit(1)
    print(f"tests_bettracker_reports: {len(tests) + result.testsRun} ok")


if __name__ == "__main__":
    run()
