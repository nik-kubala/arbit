"""Offline tests for bettracker_accounts (fake tx and isolated SQLite Ledger).

Parent runs this via run(). No production DB, no network.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from .bettracker_accounts import _adjust, accounts, apply, ensure_health_reviews
from .bettracker_schema import migrate
from .bettracker_store import BetError, Ledger, V2_BOOK_KEYS, _json

TZ = ZoneInfo("Europe/Bratislava")


def us(y, m, d, hh=0, mm=0, ss=0):
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=TZ).timestamp() * 1_000_000)


# Monday 2026-12-14 12:00 Bratislava
NOW = us(2026, 12, 14, 12)
PREV_THU = us(2026, 12, 10, 12)   # previous week (2026-12-07 .. 2026-12-14)
TODAY = us(2026, 12, 14, 9)


def schema(db):
    db.executescript(
        """
        CREATE TABLE accounts(id TEXT PRIMARY KEY, book TEXT NOT NULL, alias TEXT NOT NULL,
          currency TEXT NOT NULL, scale INTEGER NOT NULL, status TEXT NOT NULL,
          version INTEGER NOT NULL, reconciled_us INTEGER,
          UNIQUE(book, alias, currency));
        CREATE TABLE policies(account TEXT NOT NULL REFERENCES accounts(id), rev INTEGER NOT NULL,
          effective_us INTEGER NOT NULL, rules TEXT NOT NULL, PRIMARY KEY(account, rev));
        CREATE TABLE operations(id TEXT PRIMARY KEY, state TEXT, version INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE tickets(id TEXT PRIMARY KEY, op TEXT REFERENCES operations(id),
          account TEXT REFERENCES accounts(id), submission TEXT, result TEXT,
          version INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE holds(ticket TEXT PRIMARY KEY REFERENCES tickets(id), kind TEXT NOT NULL,
          amount INTEGER NOT NULL, created_us INTEGER NOT NULL, deadline_us INTEGER);
        CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE,
          request_id TEXT, n INTEGER, kind TEXT NOT NULL, actor TEXT, op TEXT, ticket TEXT,
          account TEXT, effective_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL,
          evidence TEXT NOT NULL, data TEXT NOT NULL, reverses INTEGER);
        CREATE TABLE entries(seq INTEGER NOT NULL REFERENCES events(seq), line INTEGER NOT NULL,
          account TEXT NOT NULL, ticket TEXT, kind TEXT NOT NULL, cash INTEGER NOT NULL,
          held INTEGER NOT NULL, open_cost INTEGER NOT NULL, turnover INTEGER NOT NULL,
          settled_cost INTEGER NOT NULL, pnl INTEGER NOT NULL, PRIMARY KEY(seq, line));
        CREATE TABLE reviews(id TEXT PRIMARY KEY, op TEXT, ticket TEXT, account TEXT,
          reason TEXT NOT NULL, opened_seq INTEGER NOT NULL REFERENCES events(seq),
          resolved_seq INTEGER REFERENCES events(seq), due_us INTEGER);
        CREATE TABLE payments(account TEXT NOT NULL, reference TEXT NOT NULL,
          decision_seq INTEGER, event_seq INTEGER NOT NULL UNIQUE, PRIMARY KEY(account, reference));
        CREATE TABLE legacy_map(bet_id TEXT, ordinal INTEGER, ticket TEXT, status TEXT);
        """
    )


class FakeTx:
    def __init__(self, db, now=NOW):
        self.db = db
        self.now = now
        self.actor = "owner"
        self.request_id = "req-" + uuid.uuid4().hex[:8]
        self.op = self.ticket = self.account = None
        self.touched = []
        self._n = 0

    def get(self, table, oid):
        row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (oid,)).fetchone()
        if row is None:
            raise BetError("not_found", 404, "Nenájdené")
        return dict(row)

    def check(self, table, oid):
        self.get(table, oid)

    def touch(self, table, oid):
        self.touched.append((table, oid))

    def event(self, kind, data, *, op=None, ticket=None, account=None,
              effective_us=None, evidence=None, reverses=None):
        self._n += 1
        cur = self.db.execute(
            "INSERT INTO events(event_id,request_id,n,kind,actor,op,ticket,account,"
            "effective_us,recorded_us,evidence,data,reverses) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), self.request_id, self._n, kind, self.actor, op, ticket,
             account, self.now if effective_us is None else effective_us, self.now,
             _json(evidence), _json(data), reverses))
        return cur.lastrowid

    def entry(self, seq, account, ticket=None, *, kind, cash=0, held=0, open_cost=0,
              turnover=0, settled_cost=0, pnl=0):
        line = self.db.execute("SELECT COUNT(*) FROM entries WHERE seq=?", (seq,)).fetchone()[0]
        self.db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (seq, line, account, ticket, kind, cash, held, open_cost,
                         turnover, settled_cost, pnl))

    def review(self, reason, seq, *, op=None, ticket=None, account=None, due_us=None):
        rid = str(uuid.uuid4())
        self.db.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?)",
                        (rid, op, ticket, account, reason, seq, None, due_us))
        return rid


def fresh():
    db = memory_db()
    db.row_factory = sqlite3.Row
    schema(db)
    return db


def rules(**over):
    r = {
        "turnover_day": 50000, "turnover_week": 200000, "stake_min": 100,
        "stake_max": 20000, "step": 100, "preferred_step": 500,
        "exposure_max": 100000, "budget_day": 50000, "budget_week": 150000,
        "cash_floor": 0, "reserve_buffer": 0, "op_bankroll_bp": 500,
        "partial_loss_max": 10000, "odds_min": "1.01", "odds_max": "10",
        "max_balance_age_s": 86400, "min_roi_bp": 50, "health_weeks": 1,
        "health_action": "report", "profit_threshold": 5000,
        "payout_verified": True,
    }
    r.update(over)
    return r


def ev(ref="ref-1"):
    return {"type": "account_statement", "reference": ref, "at_us": TODAY}


def make_account(db, *, policy=None, cash_opening=50000, status=None, **kw):
    tx = FakeTx(db)
    apply(tx, "account", {"book": "fortuna", "alias": "hlavny", "currency": "EUR",
                          "scale": 2, **kw})
    acc = tx.account
    if policy is not None:
        apply(tx, "policy", {"account": acc, "rules": policy})
    if cash_opening is not None:
        apply(tx, "cash", {"account": acc, "kind": "opening",
                           "amount_minor": cash_opening, "effective_us": TODAY,
                           "evidence": ev("open-1")})
    if status:
        db.execute("UPDATE accounts SET status=? WHERE id=?", (status, acc))
    return acc


def seed_entry(db, acc, *, effective_us, kind="credit", cash=0, held=0, open_cost=0,
               turnover=0, settled_cost=0, pnl=0, ticket=None, op=None, reverses=None):
    tx = FakeTx(db)
    seq = tx.event(kind, {}, op=op, ticket=ticket, account=acc,
                   effective_us=effective_us)
    if reverses is not None:
        db.execute("UPDATE events SET reverses=? WHERE seq=?", (reverses, seq))
    tx.entry(seq, acc, ticket, kind=kind, cash=cash, held=held, open_cost=open_cost,
             turnover=turnover, settled_cost=settled_cost, pnl=pnl)
    return seq


def one(db, **kw):
    rows = accounts(db, NOW, **kw)
    assert len(rows) == 1, rows
    return rows[0]


def expect_error(fn, code=None):
    try:
        fn()
    except BetError as e:
        if code:
            assert e.code == code, (e.code, e.message)
        return e
    raise AssertionError("expected BetError")


@with_databases
def test_account_and_policy():
    db = fresh()
    acc = make_account(db, policy=None, cash_opening=None)
    row = one(db)
    assert row["id"] == acc and row["status"] == "reconcile"
    assert row["rules"] is None and row["rev"] is None and row["eligible"] is False
    assert {r["field"] for r in row["reasons"]} >= {"status", "rules"}
    # duplicate (book, alias, currency)
    tx = FakeTx(db)
    expect_error(lambda: apply(tx, "account",
                               {"book": "fortuna", "alias": "hlavny",
                                "currency": "EUR", "scale": 2}), "external_conflict")

    apply(tx, "policy", {"account": acc, "rules": rules()})
    apply(tx, "policy", {"account": acc, "rules": rules(stake_max=30000)})
    row = one(db)
    assert row["rev"] == 2 and row["rules"]["stake_max"] == 30000

    bad = rules(); del bad["turnover_week"]
    expect_error(lambda: apply(FakeTx(db), "policy", {"account": acc, "rules": bad}))
    bad = rules(); bad["extra"] = 1
    expect_error(lambda: apply(FakeTx(db), "policy", {"account": acc, "rules": bad}))
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(stake_min=999999)}))
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(step=0)}))
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(payout_verified=1)}))
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(odds_min="2.0", odds_max="2")}))
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(health_action="ignore")}))
    assert one(db)["rev"] == 2  # failed policies wrote nothing


@with_databases
def test_cash_reconcile_adjust():
    db = fresh()
    tx = FakeTx(db)
    apply(tx, "account", {"book": "nike", "alias": "a1", "currency": "EUR", "scale": 2})
    acc = tx.account
    # deposit before opening rejected
    expect_error(lambda: apply(FakeTx(db), "cash",
                               {"account": acc, "kind": "deposit", "amount_minor": 100,
                                "effective_us": TODAY, "evidence": ev("d0")}))
    apply(tx, "cash", {"account": acc, "kind": "opening", "amount_minor": 10000,
                       "effective_us": TODAY, "evidence": ev("open-1")})
    expect_error(lambda: apply(FakeTx(db), "cash",
                               {"account": acc, "kind": "opening", "amount_minor": 5,
                                "effective_us": TODAY, "evidence": ev("open-2")}))
    apply(tx, "cash", {"account": acc, "kind": "withdrawal", "amount_minor": 2500,
                       "effective_us": TODAY, "evidence": ev("w-1")})
    assert one(db)["cash"] == 7500
    # same payment reference + same facts = replay, nothing added
    dup = apply(FakeTx(db), "cash", {"account": acc, "kind": "withdrawal",
                                     "amount_minor": 2500, "effective_us": TODAY,
                                     "evidence": ev("w-1")})
    assert dup.get("duplicate") is True and one(db)["cash"] == 7500
    # same reference, different facts = conflict
    expect_error(lambda: apply(FakeTx(db), "cash",
                               {"account": acc, "kind": "withdrawal", "amount_minor": 1,
                                "effective_us": TODAY, "evidence": ev("w-1")}),
                 "external_conflict")

    # reconcile mismatch (statement 7000 vs book 7500 at observed time)
    out = apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 7000,
                                          "observed_us": NOW, "evidence": ev("st-1"),
                                          "reason": "výpis"})
    assert out["matched"] is False and out["difference_minor"] == -500
    row = one(db)
    assert row["status"] == "reconcile" and row["reconciled_us"] is None
    review_id = out["review"]

    # adjust blocked while a ticket of the account is unknown
    db.execute("INSERT INTO tickets VALUES ('t-unk', NULL, ?, 'unknown', 'none', 0)", (acc,))
    expect_error(lambda: apply(FakeTx(db), "adjust",
                               {"account": acc, "difference_minor": -500,
                                "review": review_id, "reason": "poplatok",
                                "evidence": ev("adj-1")}))
    db.execute("UPDATE tickets SET submission='accepted' WHERE id='t-unk'")
    apply(FakeTx(db), "adjust", {"account": acc, "difference_minor": -500,
                                 "review": review_id, "reason": "poplatok",
                                 "evidence": ev("adj-1")})
    assert one(db)["cash"] == 7000
    resolved = db.execute("SELECT resolved_seq FROM reviews WHERE id=?",
                          (review_id,)).fetchone()[0]
    assert resolved is not None
    # resolved review cannot be reused
    expect_error(lambda: apply(FakeTx(db), "adjust",
                               {"account": acc, "difference_minor": 1,
                                "review": review_id, "reason": "znova",
                                "evidence": ev("adj-2")}))
    # matched reconcile now advances reconciled_us
    out = apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 7000,
                                          "observed_us": NOW, "evidence": ev("st-2"),
                                          "reason": "výpis 2"})
    assert out["matched"] is True and one(db)["reconciled_us"] == NOW


@with_databases
def test_status_transitions():
    db = fresh()
    acc = make_account(db, policy=rules())
    # activation without fresh reconcile fails
    expect_error(lambda: apply(FakeTx(db), "account_status",
                               {"account": acc, "status": "active", "reason": "štart",
                                "evidence": ev("s-1")}))
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"),
                                    "reason": "výpis"})
    apply(FakeTx(db), "account_status", {"account": acc, "status": "active",
                                         "reason": "štart", "evidence": ev("s-1")})
    assert one(db)["eligible"] is True
    apply(FakeTx(db), "account_status", {"account": acc, "status": "restricted",
                                         "reason": "limit", "evidence": ev("s-2")})
    expect_error(lambda: apply(FakeTx(db), "account_status",
                               {"account": acc, "status": "active", "reason": "x",
                                "evidence": ev("s-3")}))
    apply(FakeTx(db), "account_status", {"account": acc, "status": "reconcile",
                                         "reason": "koniec obmedzenia",
                                         "evidence": ev("s-4")})
    apply(FakeTx(db), "account_status", {"account": acc, "status": "closed",
                                         "reason": "koniec", "evidence": ev("s-5")})
    expect_error(lambda: apply(FakeTx(db), "account_status",
                               {"account": acc, "status": "active", "reason": "x",
                                "evidence": ev("s-6")}))


@with_databases
def test_limits_example_and_exclude_op():
    # §6 example: 500 EUR, accepted today 320, held 30 -> day remainder leaves 150
    db = fresh()
    acc = make_account(db, policy=rules(), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"),
                                    "reason": "výpis"})
    db.execute("INSERT INTO operations VALUES ('op-1', 'x', 0)")
    db.execute("INSERT INTO tickets VALUES ('tk-1', 'op-1', ?, 'planned', 'none', 0)", (acc,))
    db.execute("INSERT INTO holds VALUES ('tk-1', 'planned', 3000, ?, NULL)", (NOW,))
    seed_entry(db, acc, effective_us=TODAY, kind="accept", cash=-32000,
               turnover=32000, open_cost=32000)
    seed_entry(db, acc, effective_us=TODAY, kind="reserve", held=3000, ticket="tk-1")
    row = one(db)
    assert row["cash"] == 18000 and row["held"] == 3000
    assert row["open_cost"] == 32000 and row["available"] == 15000
    assert row["max_minor"] == 15000, row
    # excluding own op holds lifts the cap by the held 3000, held field unchanged
    row_ex = one(db, exclude_op="op-1")
    assert row_ex["held"] == 3000 and row_ex["max_minor"] == 18000

    # weekly turnover binds: turnover_week small
    db2 = fresh()
    acc2 = make_account(db2, policy=rules(turnover_week=21000), status="active")
    apply(FakeTx(db2), "reconcile", {"account": acc2, "statement_minor": 50000,
                                     "observed_us": NOW, "evidence": ev("st-1"),
                                     "reason": "výpis"})
    seed_entry(db2, acc2, effective_us=TODAY, kind="accept", turnover=20000)
    assert one(db2)["max_minor"] == 1000


@with_databases
def test_stale_and_health_review_pause():
    db = fresh()
    acc = make_account(db, policy=rules(health_action="review"), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW - 90000 * 1_000_000,
                                    "evidence": ev("st-old"), "reason": "starý"})
    db.execute("UPDATE accounts SET reconciled_us=? WHERE id=?", (NOW - 90000 * 1_000_000, acc))
    row = one(db)
    assert row["eligible"] is False
    assert any(r["field"] == "reconciled_us" for r in row["reasons"])
    db.execute("DELETE FROM reviews WHERE account=? AND reason='reconcile_mismatch'", (acc,))

    # fresh reconcile, profit above threshold in previous completed week
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"),
                                    "reason": "výpis"})
    seed_entry(db, acc, effective_us=PREV_THU, kind="credit", pnl=6000,
               settled_cost=10000, cash=6000)
    # The backdated credit invalidates the first statement independently of health.
    assert any(r["field"] == "reconciled_us" for r in one(db)["reasons"])
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": one(db)["cash"],
                                    "observed_us": NOW, "evidence": ev("st-2"), "reason": "výpis"})
    tx = FakeTx(db)
    ensure_health_reviews(tx, acc)
    row = one(db)
    assert row["health_review"] and row["health_review"].startswith("health:1:")
    assert row["health"]["weeks"][0]["triggered"] is True
    assert row["health"]["needs_review"] is True and row["eligible"] is False
    # resolving the health review unblocks (review action)
    db.execute("UPDATE reviews SET resolved_seq=(SELECT MAX(seq) FROM events) "
               "WHERE account=? AND reason LIKE 'health:%'", (acc,))
    row = one(db)
    assert row["health"]["needs_review"] is False and row["eligible"] is True

    # pause action: resolving the review alone does NOT unblock
    db3 = fresh()
    acc3 = make_account(db3, policy=rules(health_action="pause"), status="active")
    apply(FakeTx(db3), "reconcile", {"account": acc3, "statement_minor": 50000,
                                     "observed_us": NOW, "evidence": ev("st-1"),
                                     "reason": "výpis"})
    seed_entry(db3, acc3, effective_us=PREV_THU, kind="credit", pnl=6000,
               settled_cost=10000)
    tx3 = FakeTx(db3)
    ensure_health_reviews(tx3, acc3)
    db3.execute("UPDATE reviews SET resolved_seq=(SELECT MAX(seq) FROM events) "
                "WHERE account=? AND reason LIKE 'health:%'", (acc3,))
    row3 = one(db3)
    assert row3["health"]["blocked"] is True and row3["eligible"] is False


@with_databases
def test_week_boundary_microsecond():
    # 1 μs before Monday 00:00 Bratislava belongs to previous week
    db = fresh()
    acc = make_account(db, policy=rules(turnover_week=15000), status="active")
    seed_entry(db, acc, effective_us=NOW, kind="accept", turnover=0)
    before = us(2026, 12, 14, 0) - 1
    seed_entry(db, acc, effective_us=before, kind="accept", turnover=14000)
    row = one(db)
    # 14000 is last week, today/current week turnover is 0 -> not binding
    assert row["max_minor"] >= 15000 or row["max_minor"] == row["rules"]["stake_max"]

@with_databases
def test_health_each_week_and_no_recreate():
    db = fresh()
    acc = make_account(db, policy=rules(health_action="review", health_weeks=2), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"), "reason": "v"})
    seed_entry(db, acc, effective_us=us(2026, 12, 3, 12), kind="credit", pnl=6000,
               settled_cost=10000)
    tx = FakeTx(db); ensure_health_reviews(tx, acc)
    row = one(db)
    assert row["eligible"] is False and row["health"]["needs_review"] is True
    reasons = [w["review"] for w in row["health"]["weeks"] if w["triggered"]]
    assert reasons and row["health_review"] in reasons
    db.execute("UPDATE reviews SET resolved_seq=(SELECT MAX(seq) FROM events) "
               "WHERE account=? AND reason LIKE 'health:%'", (acc,))
    tx = FakeTx(db); created = ensure_health_reviews(tx, acc)
    assert created == []
    assert one(db)["eligible"] is True


@with_databases
def test_blockers_and_binding_and_restriction_path():
    db = fresh()
    acc = make_account(db, policy=rules(turnover_day=300000), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"), "reason": "v"})
    assert one(db)["eligible"] is True
    tx = FakeTx(db); seq = tx.event("x", {}, account=acc); tx.review("legacy_unreviewed", seq, account=acc)
    assert one(db)["eligible"] is False
    db.execute("DELETE FROM reviews WHERE account=?", (acc,))
    db.execute("INSERT INTO legacy_map VALUES ('b1',0,'t1','unreviewed')")
    db.execute("INSERT INTO tickets VALUES ('t1',NULL,?,'planned','none',0)", (acc,))
    assert any(r["field"] == "legacy_unreviewed" for r in one(db)["reasons"])
    db.execute("UPDATE legacy_map SET status='confirmed'")
    db.execute("INSERT INTO tickets VALUES ('t-unk',NULL,?,'unknown','none',0)", (acc,))
    row = one(db)
    assert row["eligible"] is False and any(r["field"] == "unknown" for r in row["reasons"])
    db.execute("DELETE FROM tickets WHERE id='t-unk'")
    seed_entry(db, acc, effective_us=TODAY, kind="accept", turnover=199000)
    row = one(db)
    assert row["max_minor"] == 1000 and row["binding"] == "turnover_week", row
    assert any(r["field"] == "turnover_week" and r["remaining"] == 1000 for r in row["limits"])
    apply(FakeTx(db), "account_status", {"account": acc, "status": "restricted",
                                         "reason": "limit", "evidence": ev("s-r")})
    assert one(db)["reconciled_us"] is None
    expect_error(lambda: apply(FakeTx(db), "account_status",
                               {"account": acc, "status": "paused", "reason": "x",
                                "evidence": ev("s-p")}))
    expect_error(lambda: apply(FakeTx(db), "account_status",
                               {"account": acc, "status": "reconcile", "reason": "x",
                                "evidence": {"type": "operator_attestation",
                                             "reference": "r", "at_us": TODAY}}))
    apply(FakeTx(db), "account_status", {"account": acc, "status": "reconcile",
                                         "reason": "koniec", "evidence": ev("s-rec")})
    expect_error(lambda: apply(FakeTx(db), "reconcile",
                               {"account": acc, "statement_minor": 50000,
                                "observed_us": TODAY - 1, "evidence": ev("st-stale"),
                                "reason": "starý"}))


@with_databases
def test_validation_strict():
    db = fresh()
    acc = make_account(db, policy=None, cash_opening=None)
    big = 2**53
    for bad in (rules(health_weeks=0), rules(health_weeks=53), rules(health_weeks=2.0),
                rules(stake_max=big), rules(stake_min=-1), rules(turnover_day="5"),
                rules(odds_min="1.0"), rules(odds_min="01.5"), rules(odds_min="1e1"),
                rules(payout_verified="true")):
        expect_error(lambda b=bad: apply(FakeTx(db), "policy", {"account": acc, "rules": b}))
    expect_error(lambda: apply(FakeTx(db), "account",
                               {"book": "fortuna", "alias": "x2", "currency": "EUR", "scale": 7}))
    expect_error(lambda: apply(FakeTx(db), "account",
                               {"book": "fortuna", "alias": "x3", "currency": "EUR", "scale": True}))
    expect_error(lambda: apply(FakeTx(db), "cash",
                               {"account": acc, "kind": "opening", "amount_minor": big,
                                "effective_us": TODAY, "evidence": ev("big")}))

@with_databases
def test_legacy_opening_counts_as_opening():
    """LedgerRebuild #1: legacy_opening satisfies opening; no second opening."""
    db = fresh()
    tx = FakeTx(db)
    apply(tx, "account", {"book": "fortuna", "alias": "legacy", "currency": "EUR", "scale": 2})
    acc = tx.account
    seq = tx.event("legacy_opening", {"kind": "legacy_opening"}, account=acc,
                   effective_us=TODAY)
    tx.entry(seq, acc, kind="legacy_opening", cash=10000)
    expect_error(lambda: apply(FakeTx(db), "cash",
                               {"account": acc, "kind": "opening", "amount_minor": 5000,
                                "effective_us": TODAY, "evidence": ev("open-2")}))
    apply(FakeTx(db), "cash", {"account": acc, "kind": "deposit", "amount_minor": 1000,
                               "effective_us": TODAY, "evidence": ev("dep-1")})
    assert one(db)["cash"] == 11000


@with_databases
def test_budget_full_reopen_not_double_loss():
    """§6 RiskCheck #2: full reopen reversal is not a loss; re-decided lost counts once."""
    db = fresh()
    acc = make_account(db, policy=rules(budget_day=50000), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"), "reason": "v"})
    # credited win: cost 5000, gross 11000, pnl +6000 today
    seed_entry(db, acc, effective_us=TODAY, kind="credit", cash=11000, open_cost=-5000,
               settled_cost=5000, pnl=6000)
    before = one(db)
    assert before["max_minor"] > 0
    # full reopen today: negating entries (kind=correction_reversal, pnl -6000)
    seed_entry(db, acc, effective_us=TODAY, kind="correction_reversal", cash=-11000,
               open_cost=5000, settled_cost=-5000, pnl=-6000)
    after_reopen = one(db)
    # budget_day headroom unchanged by the reversal itself (no loss counted)
    assert after_reopen["max_minor"] == before["max_minor"], (before["max_minor"], after_reopen["max_minor"])
    # re-decided lost: pnl -5000 counts exactly once
    seed_entry(db, acc, effective_us=TODAY, kind="credit", cash=0, open_cost=-5000,
               settled_cost=5000, pnl=-5000)
    row = one(db)
    lim = next(x for x in row["limits"] if x["field"] == "budget_day")
    assert lim["remaining"] == 50000 - 5000 - (-5000), lim  # budget - loss(5000 once) - open_cost(-5000 net)

@with_databases
def test_budget_reopen_losing_decision_excluded():
    """MoneyTransitions #1 remaining half: superseded losing credit not a loss."""
    db = fresh()
    acc = make_account(db, policy=rules(budget_day=50000), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"), "reason": "v"})
    # original lost credit today: pnl -5000 (counts as loss before reopen)
    lost_seq = seed_entry(db, acc, effective_us=TODAY, kind="credit", open_cost=-5000,
                          settled_cost=5000, pnl=-5000)
    before = next(x for x in one(db)["limits"] if x["field"] == "budget_day")
    assert before["remaining"] == 50000 - 5000 - (-5000), before
    # full reopen to void today: active reopen_reversed decision referencing lost_seq,
    # plus negating correction_reversal entries (pnl +5000)
    tx = FakeTx(db)
    tx.event("decision", {"result": "void", "reopens_seq": lost_seq,
                          "reopen_reversed": True}, account=acc, effective_us=TODAY)
    seed_entry(db, acc, effective_us=TODAY, kind="correction_reversal", open_cost=5000,
               settled_cost=-5000, pnl=5000)
    row = one(db)
    lim = next(x for x in row["limits"] if x["field"] == "budget_day")
    # superseded -5000 excluded and reversal excluded: loss 0; open_cost nets to 0
    assert lim["remaining"] == 50000, lim
    # re-decided lost counts exactly once again
    seed_entry(db, acc, effective_us=TODAY, kind="credit", open_cost=-5000,
               settled_cost=5000, pnl=-5000)
    lim2 = next(x for x in one(db)["limits"] if x["field"] == "budget_day")
    assert lim2["remaining"] == 50000 - 5000 - (-5000), lim2


@with_databases
def test_matched_reconcile_closes_prior_mismatch():
    """MoneyTransitions #4: clean reconcile closes earlier reconcile_mismatch."""
    db = fresh()
    tx = FakeTx(db)
    apply(tx, "account", {"book": "nike", "alias": "a1", "currency": "EUR", "scale": 2})
    acc = tx.account
    apply(tx, "cash", {"account": acc, "kind": "opening", "amount_minor": 10000,
                       "effective_us": TODAY, "evidence": ev("open-1")})
    out = apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 9000,
                                          "observed_us": TODAY, "evidence": ev("st-bad"),
                                          "reason": "chýba vklad"})
    assert out["matched"] is False and out.get("review")
    review_id = out["review"]
    assert one(db)["eligible"] is False
    # book the missing withdrawal, then a matching reconcile closes the review
    apply(FakeTx(db), "cash", {"account": acc, "kind": "withdrawal", "amount_minor": 1000,
                               "effective_us": TODAY, "evidence": ev("w-1")})
    out2 = apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 9000,
                                           "observed_us": NOW, "evidence": ev("st-good"),
                                           "reason": "sedí"})
    assert out2["matched"] is True
    resolved = db.execute("SELECT resolved_seq FROM reviews WHERE id=?",
                          (review_id,)).fetchone()[0]
    assert resolved is not None

@with_databases
def test_health_diagnostics_and_zero_cap():
    """§7 diagnostics per week/month + zero cap representable and blocking."""
    db = fresh()
    acc = make_account(db, policy=rules(health_action="report"), status="active")
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 50000,
                                    "observed_us": NOW, "evidence": ev("st-1"), "reason": "v"})
    # previous completed week (Dec 7-14): accepted credit + turnover
    seed_entry(db, acc, effective_us=PREV_THU, kind="credit", pnl=6000,
               settled_cost=10000, turnover=20000, cash=6000)
    seed_entry(db, acc, effective_us=TODAY, kind="accept", turnover=5000, open_cost=5000)
    row = one(db)
    assert row["turnover_day"] == 5000 and row["turnover_week"] == 5000, row
    assert isinstance(row["held_by_kind"], dict)
    h = row["health"]
    assert "month" in h and h["month"]["from"] < h["month"]["to"]
    w = h["weeks"][0]
    for k in ("samples", "accepted", "rejected", "unknown", "active_us",
              "policy_changes", "status_changes"):
        assert k in w, (k, w)
    assert w["samples"] == w["accepted"] + w["rejected"] + w["unknown"]
    assert w["active_us"] is None or w["active_us"] >= 0
    m = h["month"]
    for k in ("samples", "accepted", "rejected", "unknown", "active_us",
              "policy_changes", "status_changes", "turnover", "settled_cost", "pnl", "roi_bp"):
        assert k in m, (k, m)
    assert m["turnover"] >= 0 and m["from"] < us(2026, 12, 1)  # last completed month = November
    assert w["turnover"] >= 20000 and w["pnl"] >= 6000
    # zero financial cap: representable policy, account blocked
    apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": row["cash"],
                                    "observed_us": NOW, "evidence": ev("st-2"), "reason": "výpis"})
    apply(FakeTx(db), "policy", {"account": acc, "rules": rules(stake_max=0)})
    row0 = one(db)
    assert row0["max_minor"] == 0 and row0["eligible"] is False
    expect_error(lambda: apply(FakeTx(db), "policy",
                               {"account": acc, "rules": rules(stake_min=0)}))
    # measured active duration: status active from TODAY, still active at NOW
    db2 = fresh()
    acc2 = make_account(db2, policy=rules(health_action="report"), status=None)
    apply(FakeTx(db2), "account_status", {"account": acc2, "status": "paused",
                                          "reason": "x", "evidence": ev("pa")})
    row2 = one(db2)
    w2 = row2["health"]["weeks"][0]
    assert w2["active_us"] == 0, w2
    assert row0["binding"] == "stake_max" and {r["field"] for r in row0["reasons"]} == {"stake_max"}

@with_databases
def test_adjust_document_idempotency_and_conflict():
    """Replay of committed adjust by (account, reference) returns duplicate=True;
    mutated facts on the same reference raise external_conflict; a new reference
    on an already-resolved review still raises invalid_transition."""
    db = fresh()
    tx = FakeTx(db)
    apply(tx, "account", {"book": "nike", "alias": "idem", "currency": "EUR", "scale": 2})
    acc = tx.account
    apply(tx, "cash", {"account": acc, "kind": "opening", "amount_minor": 10000,
                       "effective_us": TODAY, "evidence": ev("open-idem")})
    rec = apply(FakeTx(db), "reconcile", {"account": acc, "statement_minor": 9500,
                                          "observed_us": NOW, "evidence": ev("st-idem"),
                                          "reason": "výpis"})
    review_id = rec["review"]
    apply(FakeTx(db), "adjust", {"account": acc, "difference_minor": -500,
                                 "review": review_id, "reason": "poplatok",
                                 "evidence": ev("adj-idem-1")})
    entries_before = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    assert one(db)["cash"] == 9500
    # Identical document replay (new request_id) -> duplicate=True, zero state mutation
    dup = apply(FakeTx(db), "adjust", {"account": acc, "difference_minor": -500,
                                       "review": review_id, "reason": "poplatok",
                                       "evidence": ev("adj-idem-1")})
    assert dup == {"account": acc, "duplicate": True}, dup
    assert one(db)["cash"] == 9500
    assert db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == entries_before
    # Same reference with different facts -> external_conflict (409)
    expect_error(lambda: apply(FakeTx(db), "adjust",
                               {"account": acc, "difference_minor": -400,
                                "review": review_id, "reason": "iný rozdiel",
                                "evidence": ev("adj-idem-1")}),
                 "external_conflict")
    # Different reference against already-resolved review -> invalid_transition (409)
    expect_error(lambda: apply(FakeTx(db), "adjust",
                               {"account": acc, "difference_minor": -500,
                                "review": review_id, "reason": "nový doklad",
                                "evidence": ev("adj-idem-2")}),
                 "invalid_transition")
    assert one(db)["cash"] == 9500
    assert db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == entries_before


_MOVE = rules()["stake_min"]
_OPENING = 4 * _MOVE
_STATEMENT = _OPENING - _MOVE


def _command(ledger, action, **data):
    state = ledger.read("overview")
    versions = {a["id"]: a["version"] for a in state["accounts"]}
    if action in ("cash", "reconcile", "adjust"):
        data["account"], = versions
    return dict(action=action, request_id=str(uuid.uuid4()), confirmed=True,
                expected=dict(control=state["control"], accounts=versions), data=data)


@contextmanager
def _empty_ledger():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "accounts.sqlite"
        migrate(None, path, now=TODAY - 2)
        with Ledger(path, now=lambda: NOW) as ledger:
            yield ledger


@contextmanager
def _cash_ledger():
    with _empty_ledger() as ledger:
        ledger.apply("owner", _command(ledger, "account", book=V2_BOOK_KEYS[0],
                                       alias="test", currency="EUR", scale=2))
        ledger.apply("owner", _command(ledger, "cash", kind="opening", amount_minor=_OPENING,
                                       effective_us=TODAY - 1, evidence=ev("opening")))
        yield ledger


def _statement(ledger, observed=TODAY):
    return ledger.apply("owner", _command(
        ledger, "reconcile", statement_minor=_STATEMENT, observed_us=observed,
        evidence=ev("statement"), reason="výpis"))["detail"]


def _adjustment(ledger, review, ref, difference=-_MOVE):
    return _command(ledger, "adjust", difference_minor=difference, review=review,
                    reason="oprava", evidence=ev(ref))


def _check_cash(ledger, expected, *, as_of_seq=None):
    filters = {} if as_of_seq is None else {"as_of_seq": as_of_seq}
    report, = ledger.read("report", filters)["totals_by_currency"]
    bank, = ledger.read("bankroll", filters)["by_currency"]
    assert report["cash"] == bank["cash_minor"] == bank["net_cashflows_minor"] == expected
    assert report["pnl"] == report["turnover"] == bank["realized_betting_pnl_minor"] == 0
    assert report["roi"] is None and bank["max_drawdown_minor"] == 0
    if not filters:
        with ledger.locked() as db:
            assert db.execute("SELECT SUM(cash) FROM entries").fetchone()[0] == expected
        assert ledger.read("overview")["accounts"][0]["cash"] == expected


def _check_statement_cutoff(ledger, pin):
    # Report periods are half-open. Bankroll cash uses the full stream at the pin.
    before = ledger.read("report", {"as_of_seq": pin, "to": TODAY + 1})
    after = ledger.read("report", {"to": TODAY + 1})
    assert before["totals_by_currency"][0]["cash"] == _OPENING
    assert after["totals_by_currency"][0]["cash"] == _STATEMENT


def test_adjust_at_observation_keeps_later_deposit_and_prior_pin():
    with _cash_ledger() as ledger:
        review = _statement(ledger)["review"]
        deposit = _command(ledger, "cash", kind="deposit", amount_minor=_MOVE,
                           effective_us=TODAY + 1, evidence=ev("deposit"))
        pin = ledger.apply("owner", deposit)["summary"]["last_seq"]
        ledger.apply("owner", _adjustment(ledger, review, "adjustment"))
        assert _statement(ledger)["matched"]
        event, = ledger.read("audit", {"kind": "adjust"})["items"]
        assert event["effective_us"] == TODAY and event["recorded_us"] == NOW
        _check_statement_cutoff(ledger, pin)
        _check_cash(ledger, _OPENING + _MOVE, as_of_seq=pin)
        _check_cash(ledger, _STATEMENT + _MOVE)


def test_adjust_rechecks_withdrawal_after_replacement():
    with _cash_ledger() as ledger:
        movement = dict(kind="withdrawal", amount_minor=_MOVE, evidence=ev("withdrawal"))
        later = _command(ledger, "cash", **movement, effective_us=TODAY + 1)
        ledger.apply("owner", later)
        review = _statement(ledger)["review"]
        audit = ledger.read("audit", {"kind": "cash"})
        replacement = dict(movement, effective_us=TODAY)
        ledger.apply("owner", _command(ledger, "correct", target_seq=audit["items"][0]["seq"],
                                       replacement=replacement, reason="čas", evidence=ev("correction")))
        replay = ledger.apply("owner", _command(ledger, "cash", **replacement))
        assert replay["detail"]["duplicate"]
        expect_error(lambda: ledger.apply("owner", _command(
            ledger, "cash", **later["data"])), "external_conflict")
        expect_error(lambda: ledger.apply("owner", _adjustment(ledger, review, "obsolete")),
                     "invalid_transition")
        assert _statement(ledger)["matched"]
        _check_statement_cutoff(ledger, audit["as_of_seq"])
        _check_cash(ledger, _OPENING - _MOVE, as_of_seq=audit["as_of_seq"])
        _check_cash(ledger, _STATEMENT)


def test_adjust_requires_original_and_current_difference():
    with _cash_ledger() as ledger:
        review = _statement(ledger)["review"]
        expect_error(lambda: ledger.apply("owner", _adjustment(ledger, review, "wrong", _MOVE)),
                     "invalid_transition")
        ledger.apply("owner", _command(ledger, "cash", kind="withdrawal", amount_minor=2 * _MOVE,
                                       effective_us=TODAY - 1, evidence=ev("withdrawal")))
        for delta in (-_MOVE, _MOVE):
            cmd = _adjustment(ledger, review, "changed", delta)
            expect_error(lambda: ledger.apply("owner", cmd), "invalid_transition")
        fresh = _statement(ledger)["review"]
        ledger.apply("owner", _adjustment(ledger, fresh, "changed", _MOVE))
        assert _statement(ledger)["matched"]
        _check_cash(ledger, _STATEMENT)


def test_older_adjust_cannot_undo_newer_adjustment_or_match():
    for matched in (False, True):
        with _cash_ledger() as ledger:
            if matched:
                ledger.apply("owner", _command(ledger, "cash", kind="withdrawal", amount_minor=_MOVE,
                                               effective_us=TODAY + 1, evidence=ev("withdrawal")))
                assert _statement(ledger, TODAY + 1)["matched"]
            else:
                newer = _statement(ledger, TODAY + 1)["review"]
                ledger.apply("owner", _adjustment(ledger, newer, "newer"))
            older = _statement(ledger)["review"]
            expect_error(lambda: ledger.apply("owner", _adjustment(ledger, older, "older")),
                         "invalid_transition")
            assert _statement(ledger, TODAY + 1)["matched"]
            _check_cash(ledger, _STATEMENT)


def test_adjust_concurrent_reviews_and_retry_with_fresh_version():
    with _cash_ledger() as ledger:
        reviews = [_statement(ledger)["review"] for _ in range(2)]
        commands = [_adjustment(ledger, review, review) for review in reviews]
        start = threading.Barrier(2, timeout=5)

        def submit(cmd):
            start.wait()
            try:
                ledger.apply("owner", cmd)
                return "posted"
            except BetError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, commands))
        assert sorted(results) == ["posted", "stale_version"]
        loser = reviews[results.index("stale_version")]
        retry = _adjustment(ledger, loser, loser)
        expect_error(lambda: ledger.apply("owner", retry), "invalid_transition")
        assert ledger.read("audit", {"kind": "adjust"})["total"] == 1
        assert _statement(ledger)["matched"]
        _check_cash(ledger, _STATEMENT)


def test_adjust_rollback_and_payment_replay():
    with _cash_ledger() as ledger:
        review = _statement(ledger)["review"]
        cmd = _adjustment(ledger, review, "adjustment")
        before = ledger.read("overview")

        def fail_before_commit():
            with ledger.locked() as db:
                if db.execute("SELECT 1 FROM commands WHERE request_id=?", (cmd["request_id"],)).fetchone():
                    raise OSError("synthetic commit interruption")

        expect_error(lambda: ledger.apply("owner", cmd, proof={"authorize": fail_before_commit}),
                     "unavailable")
        assert ledger.read("overview") == before and ledger.lookup("owner", cmd)[1] is None
        _check_cash(ledger, _OPENING)
        assert not ledger.apply("owner", cmd)["duplicate"]
        assert ledger.apply("owner", cmd)["duplicate"]
        replay = ledger.apply("owner", _adjustment(ledger, review, "adjustment"))
        assert replay["detail"]["duplicate"]
        assert ledger.read("audit", {"kind": "adjust"})["total"] == 1
        assert _statement(ledger)["matched"]
        _check_cash(ledger, _STATEMENT)


def test_sync_adjust_first_observation_update_match_and_replay():
    from ...execution.pilot_ledger import PilotLedgerBridge
    from ...execution.pilot_store import PilotStore
    from ...execution.tests_r46_sync import verified_check

    with _empty_ledger() as ledger, PilotStore(":memory:", env={}, clock=lambda: NOW / 1e6 - 4) as store:
        store.update_config({"mode": "dry_run"})
        bridge = PilotLedgerBridge(ledger)
        for age, value, count in ((3, _OPENING, 1), (2, _STATEMENT, 2), (1, _STATEMENT, 2)):
            checked = NOW / 1e6 - age
            raw = dict(bookmaker="NikeSK", status="logged_in", logged_in=True,
                       checked_at=checked, currency="EUR", balance_minor=value)
            session = verified_check(store, raw["bookmaker"], raw, lambda: checked)
            with store.session_action() as owner:
                proof = store.sync_proof(session, owner, 0)
                bridge.sync_live_account(session, proof=proof)
                with ledger.locked() as db:
                    before = db.total_changes
                bridge.sync_live_account(session, proof=proof)
                with ledger.locked() as db:
                    assert db.total_changes == before
            events = ledger.read("audit", {"kind": "adjust"})["items"]
            assert len(events) == count
            if age > 1:
                assert events[0]["effective_us"] == round(checked * 1e6)
            _check_cash(ledger, value)


@with_databases
def test_adjust_time_witness_checked_before_post_and_replay():
    db = fresh()
    acc = make_account(db, cash_opening=None)
    observed = 1  # True and 1.0 compare equal to this timestamp.
    result = apply(FakeTx(db), "reconcile", dict(account=acc, statement_minor=_STATEMENT,
                                                observed_us=observed, evidence=ev("statement")))
    data = dict(account=acc, difference_minor=result["difference_minor"], review=result["review"],
                reason="test", evidence=ev("adjustment"))
    for replay in (False, True):
        before = db.total_changes
        for wrong in (True, float(observed), str(observed), None, observed + 1):
            expect_error(lambda: _adjust(FakeTx(db), data, effective_us=wrong))
            assert db.total_changes == before
        out = _adjust(FakeTx(db), data, effective_us=observed)
        assert bool(out.get("duplicate")) is replay
        if replay:
            assert db.total_changes == before
    assert db.execute("SELECT effective_us FROM events WHERE kind='adjust'").fetchone()[0] == observed


@with_databases
def test_adjust_rejects_boolean_source_fields_despite_sqlite_integer_coercion():
    db = fresh()
    acc = make_account(db, cash_opening=None)
    unit = int(True)
    for field in ("observed_us", "statement_minor", "difference_minor"):
        # Synthetic malformed source only: the public reconcile command rejects booleans.
        tx = FakeTx(db)
        source = dict(account=acc, matched=False, observed_us=unit, statement_minor=unit,
                      difference_minor=unit)
        source[field] = True
        seq = tx.event("reconcile", source, account=acc, effective_us=unit)
        review = tx.review("reconcile_mismatch", seq, account=acc)
        data = dict(account=acc, review=review, difference_minor=unit, evidence=ev(field))
        before = db.total_changes
        expect_error(lambda: apply(FakeTx(db), "adjust", data), "invalid_transition")
        assert db.total_changes == before


@with_databases
def test_same_time_match_blocks_an_inconsistently_open_review():
    db = fresh()
    acc = make_account(db, cash_opening=_OPENING)
    review = apply(FakeTx(db), "reconcile", dict(account=acc, statement_minor=_STATEMENT,
                                                observed_us=TODAY, evidence=ev("first")))["review"]
    # Isolate the ordering guard; normal reconcile also marks the old review resolved.
    FakeTx(db).event("reconcile", dict(account=acc, matched=True, observed_us=TODAY,
                                      statement_minor=_OPENING, difference_minor=0),
                     account=acc, effective_us=TODAY)
    data = dict(account=acc, review=review, difference_minor=-_MOVE, evidence=ev("stale"))
    before = db.total_changes
    expect_error(lambda: apply(FakeTx(db), "adjust", data), "invalid_transition")
    assert db.total_changes == before


def test_same_time_adjust_supersedes_older_reviews_even_when_book_returns():
    for mode in ("replacement", "deposit", "different_statement"):
        with _cash_ledger() as ledger:
            first = _statement(ledger)["review"]
            delta = -2 * _MOVE if mode == "different_statement" else -_MOVE
            second = ledger.apply("owner", _command(
                ledger, "reconcile", statement_minor=_OPENING + delta, observed_us=TODAY,
                evidence=ev("second"), reason="výpis"))["detail"]["review"]
            used, stale = (second, first) if mode == "different_statement" else (first, second)
            ledger.apply("owner", _adjustment(ledger, used, "used", delta))
            if mode == "replacement":
                event, = ledger.read("audit", {"kind": "adjust"})["items"]
                ledger.apply("owner", _command(
                    ledger, "correct", target_seq=event["seq"], reason="storno", evidence=ev("void"),
                    replacement=dict(review=used, difference_minor=0, reason="storno")))
            else:
                ledger.apply("owner", _command(ledger, "cash", kind="deposit", amount_minor=-delta,
                                               effective_us=TODAY - 1, evidence=ev("deposit")))
            _check_cash(ledger, _OPENING)
            retry = _adjustment(ledger, stale, "stale")
            with ledger.locked() as db:
                before = db.total_changes
                expect_error(lambda: ledger.apply("owner", retry), "invalid_transition")
                assert db.total_changes == before
            # A new observation at the same time is still usable after the adjustment and match.
            assert ledger.apply("owner", _command(
                ledger, "reconcile", statement_minor=_OPENING, observed_us=TODAY,
                evidence=ev("matched"), reason="výpis"))["detail"]["matched"]
            fresh_review = _statement(ledger)["review"]
            ledger.apply("owner", _adjustment(ledger, fresh_review, "fresh"))
            _check_cash(ledger, _STATEMENT)


def run():
    test_account_and_policy()
    test_cash_reconcile_adjust()
    test_adjust_document_idempotency_and_conflict()
    test_adjust_at_observation_keeps_later_deposit_and_prior_pin()
    test_adjust_rechecks_withdrawal_after_replacement()
    test_adjust_requires_original_and_current_difference()
    test_older_adjust_cannot_undo_newer_adjustment_or_match()
    test_adjust_concurrent_reviews_and_retry_with_fresh_version()
    test_adjust_rollback_and_payment_replay()
    test_sync_adjust_first_observation_update_match_and_replay()
    test_adjust_time_witness_checked_before_post_and_replay()
    test_adjust_rejects_boolean_source_fields_despite_sqlite_integer_coercion()
    test_same_time_match_blocks_an_inconsistently_open_review()
    test_same_time_adjust_supersedes_older_reviews_even_when_book_returns()
    test_status_transitions()
    test_limits_example_and_exclude_op()
    test_stale_and_health_review_pause()
    test_week_boundary_microsecond()
    test_health_each_week_and_no_recreate()
    test_blockers_and_binding_and_restriction_path()
    test_legacy_opening_counts_as_opening()
    test_budget_full_reopen_not_double_loss()
    test_budget_reopen_losing_decision_excluded()
    test_matched_reconcile_closes_prior_mismatch()
    test_health_diagnostics_and_zero_cap()
    test_validation_strict()
    print("tests_bettracker_accounts OK")


if __name__ == "__main__":
    run()
