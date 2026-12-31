"""Offline testy pre redesign.bettracker_receipts (BET financial authority).

Vlastný FakeTx podľa kontraktu; schéma podľa §4 (subset potrebný pre receipts).
"""
from __future__ import annotations

import json
import sqlite3
import uuid

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from .bettracker_receipts import apply, effective_decisions
from .bettracker_store import BetError, _json

NOW = 1_800_000_100_000_000  # µs


class FakeTx:
    def __init__(self, db, now=NOW + 10**7):
        self.db = db
        self.now = now
        self.actor = "owner"
        self.request_id = "req-1"
        self.op = self.ticket = self.account = None
        self._n = 0
        self.touched = []
        self.checked = []

    def event(self, kind, data, *, op=None, ticket=None, account=None,
              effective_us=None, evidence=None, reverses=None):
        self._n += 1
        cur = self.db.execute(
            "INSERT INTO events(request_id,n,kind,actor,op,ticket,account,"
            "effective_us,recorded_us,evidence,data,reverses) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.request_id, self._n, kind, self.actor, op, ticket, account,
             self.now if effective_us is None else effective_us, self.now,
             None if evidence is None else _json(evidence), _json(data), reverses))
        return cur.lastrowid

    def entry(self, seq, account, ticket=None, *, kind, cash=0, held=0,
              open_cost=0, turnover=0, settled_cost=0, pnl=0):
        line = self.db.execute("SELECT COUNT(*) c FROM entries WHERE seq=?",
                               (seq,)).fetchone()["c"]
        self.db.execute(
            "INSERT INTO entries(seq,line,account,ticket,kind,cash,held,open_cost,"
            "turnover,settled_cost,pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (seq, line, account, ticket, kind, cash, held, open_cost,
             turnover, settled_cost, pnl))

    def review(self, reason, seq, *, op=None, ticket=None, account=None, due_us=None):
        rid = str(uuid.uuid4())
        self.db.execute(
            "INSERT INTO reviews(id,op,ticket,account,reason,opened_seq,resolved_seq,due_us)"
            " VALUES(?,?,?,?,?,?,NULL,?)", (rid, op, ticket, account, reason, seq, due_us))
        return rid

    def get(self, table, rid):
        row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise BetError("not_found", 404, "Záznam sa nenašiel")
        return dict(row)

    def check(self, table, rid):
        self.checked.append((table, rid))

    def touch(self, table, rid):
        self.touched.append((table, rid))


DDL = """
CREATE TABLE accounts(id TEXT PRIMARY KEY, book TEXT NOT NULL, alias TEXT NOT NULL,
 currency TEXT NOT NULL, scale INTEGER NOT NULL, status TEXT NOT NULL,
 version INTEGER NOT NULL, reconciled_us INTEGER) STRICT;
CREATE TABLE operations(id TEXT PRIMARY KEY, origin TEXT NOT NULL, key TEXT,
 scanner_first_seen REAL, inspector_since REAL, parent TEXT, fingerprint TEXT,
 state TEXT NOT NULL, version INTEGER NOT NULL, created_us INTEGER NOT NULL,
 approved_plan INTEGER, snapshot TEXT NOT NULL, closed_us INTEGER) STRICT;
CREATE TABLE plans(op TEXT NOT NULL, rev INTEGER NOT NULL, created_us INTEGER NOT NULL,
 deadline_us INTEGER NOT NULL, consent_hash TEXT NOT NULL, rules TEXT NOT NULL,
 allocation TEXT NOT NULL, scenarios TEXT NOT NULL, sequence TEXT NOT NULL,
 PRIMARY KEY(op,rev)) STRICT;
CREATE TABLE tickets(id TEXT PRIMARY KEY, op TEXT NOT NULL, ordinal INTEGER NOT NULL,
 account TEXT NOT NULL, plan_rev INTEGER, native TEXT NOT NULL, planned_minor INTEGER,
 planned_odds TEXT, submission TEXT NOT NULL, result TEXT NOT NULL, prepare_id TEXT,
 external_id TEXT, submitted_us INTEGER, accepted_us INTEGER, accepted_minor INTEGER,
 accepted_odds TEXT, decided_us INTEGER, version INTEGER NOT NULL) STRICT;
CREATE TABLE holds(ticket TEXT PRIMARY KEY, kind TEXT NOT NULL, amount INTEGER NOT NULL,
 created_us INTEGER NOT NULL, deadline_us INTEGER) STRICT;
CREATE TABLE attempts(id TEXT PRIMARY KEY, ticket TEXT NOT NULL UNIQUE, intent_us INTEGER NOT NULL,
 submitted_us INTEGER, declared_minor INTEGER, declared_odds TEXT, upper_minor INTEGER,
 intent_until_us INTEGER, attempted_minor INTEGER, decided_us INTEGER,
 proof_hash TEXT NOT NULL, provider_state TEXT) STRICT;
CREATE TABLE commands(request_id TEXT PRIMARY KEY, actor TEXT NOT NULL, digest TEXT NOT NULL,
 committed_us INTEGER NOT NULL, reply TEXT NOT NULL) STRICT;
CREATE TABLE events(seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE, request_id TEXT NOT NULL,
 n INTEGER NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, op TEXT, ticket TEXT,
 account TEXT, effective_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL,
 evidence TEXT, data TEXT NOT NULL, reverses INTEGER,
 UNIQUE(request_id,n)) STRICT;
CREATE TABLE entries(seq INTEGER NOT NULL, line INTEGER NOT NULL, account TEXT NOT NULL,
 ticket TEXT, kind TEXT NOT NULL, cash INTEGER NOT NULL, held INTEGER NOT NULL,
 open_cost INTEGER NOT NULL, turnover INTEGER NOT NULL, settled_cost INTEGER NOT NULL,
 pnl INTEGER NOT NULL, PRIMARY KEY(seq,line)) STRICT;
CREATE TABLE reviews(id TEXT PRIMARY KEY, op TEXT, ticket TEXT, account TEXT,
 reason TEXT NOT NULL, opened_seq INTEGER NOT NULL, resolved_seq INTEGER,
 due_us INTEGER) STRICT;
CREATE TABLE payments(account TEXT NOT NULL, reference TEXT NOT NULL,
 decision_seq INTEGER UNIQUE, event_seq INTEGER NOT NULL UNIQUE,
 PRIMARY KEY(account,reference)) STRICT;
CREATE TABLE legacy_map(bet_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 ticket TEXT NOT NULL UNIQUE, status TEXT NOT NULL, PRIMARY KEY(bet_id,ordinal)) STRICT;
CREATE TABLE policies(account TEXT NOT NULL, rev INTEGER NOT NULL,
 effective_us INTEGER NOT NULL, rules TEXT NOT NULL, PRIMARY KEY(account,rev)) STRICT;
CREATE TABLE control(id INTEGER PRIMARY KEY CHECK(id=1), stopped INTEGER NOT NULL,
 version INTEGER NOT NULL, restore_pending INTEGER NOT NULL) STRICT;
"""


def _ev(ref="doc-1", typ="operator_receipt"):
    return {"type": typ, "reference": ref, "at_us": NOW}


def _setup(cash=10000):
    db = memory_db()
    db.row_factory = sqlite3.Row
    db.executescript(DDL)
    db.execute("INSERT INTO control VALUES(1,0,0,0)")
    acct = str(uuid.uuid4())
    db.execute("INSERT INTO accounts VALUES(?,?,?, 'EUR',2,'active',0,NULL)",
               (acct, "fortuna", "main"))
    op = str(uuid.uuid4())
    db.execute("INSERT INTO operations VALUES(?,?,NULL,NULL,NULL,NULL,NULL,'awaiting_manual',0,?,NULL,'{}',NULL)",
               (op, "scanner", NOW))
    db.commit()
    tx = FakeTx(db)
    if cash is not None:
        seq = tx.event("cash", {"account": acct, "kind": "opening",
                                "amount_minor": cash, "effective_us": NOW},
                       account=acct, effective_us=NOW, evidence=_ev("open-1"))
        tx.entry(seq, acct, kind="cash", cash=cash)
        db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq) VALUES(?,?,NULL,?)",
                   (acct, "open-1", seq))
    db.commit()
    return db, tx, acct, op


def _ticket(db, tx, acct, op, *, planned=2000, odds="2.10", submission="planned",
            hold=None, hold_kind="reserved", native=None, ordinal=0):
    tid = str(uuid.uuid4())
    db.execute("INSERT INTO tickets VALUES(?,?,?,?,NULL,?, ?,?, ?, 'none',NULL,NULL,NULL,NULL,NULL,NULL,NULL,0)",
               (tid, op, ordinal, acct, _json(native or {"bookmaker": "fortuna"}),
                planned, odds, submission))
    if hold:
        db.execute("INSERT INTO holds VALUES(?,?,?,?,NULL)", (tid, hold_kind, hold, NOW))
        seq0 = tx.event("reserve", {"op": op, "ticket": tid}, op=op, ticket=tid,
                        account=acct, effective_us=NOW)
        tx.entry(seq0, acct, tid, kind="reserve", held=hold)
        db.commit()
    db.commit()
    return tid


def _attempt(db, tid, **kw):
    aid = str(uuid.uuid4())
    vals = {"intent_us": NOW, "submitted_us": None, "declared_minor": 2000,
            "declared_odds": "2.10", "upper_minor": None, "intent_until_us": NOW + 10**6,
            "attempted_minor": None, "decided_us": None, "provider_state": None}
    vals.update(kw)
    db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?, 'x',?)",
               (aid, tid, vals["intent_us"], vals["submitted_us"], vals["declared_minor"],
                vals["declared_odds"], vals["upper_minor"], vals["intent_until_us"],
                vals["attempted_minor"], vals["decided_us"], vals["provider_state"]))
    db.commit()
    return aid


def _sums(db, account):
    r = db.execute("SELECT COALESCE(SUM(cash),0) c, COALESCE(SUM(held),0) h,"
                   " COALESCE(SUM(open_cost),0) o, COALESCE(SUM(turnover),0) t,"
                   " COALESCE(SUM(settled_cost),0) s, COALESCE(SUM(pnl),0) p"
                   " FROM entries WHERE account=?", (account,)).fetchone()
    return dict(c=r["c"], h=r["h"], o=r["o"], t=r["t"], s=r["s"], p=r["p"])

def _ticket_row(db, tid):
    return dict(db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone())


def _legacy_ticket(db, submission, *, hold=0, hold_kind=None):
    tx = FakeTx(db)
    acct = str(uuid.uuid4())
    db.execute("INSERT INTO accounts VALUES(?,?,?, 'EUR',2,'active',0,NULL)",
               (acct, "nike", "legacy"))
    seq = tx.event("cash", {"account": acct, "kind": "opening",
                            "amount_minor": 5000, "effective_us": NOW},
                   account=acct, effective_us=NOW, evidence=_ev("leg-open", "legacy"))
    tx.entry(seq, acct, kind="cash", cash=5000)
    if hold:
        tx.entry(seq, acct, kind="legacy_unknown", held=hold)
    op = str(uuid.uuid4())
    db.execute("INSERT INTO operations VALUES(?,?,NULL,NULL,NULL,NULL,NULL,'selected',0,?,NULL,'{}',NULL)",
               (op, "legacy", NOW))
    tid = _ticket(db, tx, acct, op, planned=None, odds=None, submission=submission)
    if hold:
        db.execute("INSERT INTO holds VALUES(?,?,?,?,NULL)", (tid, hold_kind, hold, NOW))
    db.execute("INSERT INTO legacy_map VALUES('bet-1',0,?,'unreviewed')", (tid,))
    db.commit()
    return tx, acct, op, tid


def _reviews(db, ticket=None):
    q = "SELECT * FROM reviews WHERE resolved_seq IS NULL"
    args = []
    if ticket:
        q += " AND ticket=?"
        args.append(ticket)
    return [dict(r) for r in db.execute(q, args)]


def _accept(db, tx, acct, op, tid, **kw):
    data = {"op": op, "ticket": tid, "external_id": "EXT-1", "accepted_minor": 1800,
            "accepted_odds": "2.00", "accepted_us": NOW + 5000,
            "submitted_us": NOW + 1000, "evidence": _ev()}
    data.update(kw)
    return apply(tx, "accept", data)


@with_databases
def test_accept_terms_changed():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="intent_recorded", hold=2000)
    _attempt(db, tid)
    tx.op, tx.ticket, tx.account = op, tid, acct
    detail = _accept(db, tx, acct, op, tid)
    assert detail["terms_changed"] is True, detail
    s = _sums(db, acct)
    assert s == {"c": 8200, "h": 0, "o": 1800, "t": 1800, "s": 0, "p": 0}, s
    t = _ticket_row(db, tid)
    assert t["submission"] == "accepted" and t["accepted_minor"] == 1800
    assert t["accepted_odds"] == "2.00" and t["submitted_us"] == NOW + 1000
    assert [r["reason"] for r in _reviews(db, tid)] == ["terms_changed"]
    att = dict(db.execute("SELECT * FROM attempts WHERE ticket=?", (tid,)).fetchone())
    assert att["provider_state"] == "accepted" and att["decided_us"] == NOW + 5000


@with_databases
def test_reject_releases_hold_no_turnover():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    detail = apply(tx, "reject", {"op": op, "ticket": tid, "reason": "kurz preč",
                                  "effective_us": NOW + 2000, "evidence": _ev("rej-1")})
    assert detail["hold_minor"] == 0
    s = _sums(db, acct)
    assert s["h"] == 0 and s["t"] == 0 and s["o"] == 0 and s["c"] == 10000, s
    assert _ticket_row(db, tid)["submission"] == "rejected"


@with_databases
def test_unknown_upper_increases_hold():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    detail = apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "timeout",
                                   "effective_us": NOW + 3000, "upper_minor": 3000,
                                   "evidence": _ev(typ="operator_attestation")})
    assert detail["hold_minor"] == 3000 and detail["unbounded"] is False
    assert _sums(db, acct)["h"] == 3000
    assert _ticket_row(db, tid)["submission"] == "unknown"
    hold = dict(db.execute("SELECT * FROM holds WHERE ticket=?", (tid,)).fetchone())
    assert hold["amount"] == 3000


@with_databases
def test_unknown_without_upper_unbounded_review():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="intent_recorded", hold=0)
    _attempt(db, tid)
    detail = apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "pád",
                                   "effective_us": NOW + 3000,
                                   "evidence": _ev(typ="operator_attestation")})
    assert detail["unbounded"] is True
    reasons = [r["reason"] for r in _reviews(db, tid)]
    assert "unknown_unbounded" in reasons, reasons


@with_databases
def test_submitted_after_unknown_fills_time_no_entries():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "timeout",
                          "effective_us": NOW + 3000, "upper_minor": 2000,
                          "evidence": _ev(typ="operator_attestation")})
    before = _sums(db, acct)
    detail = apply(tx, "submitted", {"op": op, "ticket": tid,
                                     "submitted_us": NOW + 1500})
    assert _sums(db, acct) == before
    assert _ticket_row(db, tid)["submission"] == "unknown"
    assert detail["submitted_us"] == NOW + 1500


@with_databases
def test_attestation_reject_downgraded_to_unknown():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    apply(tx, "reject", {"op": op, "ticket": tid, "reason": "vraj zamietnuté",
                         "effective_us": NOW + 2000,
                         "evidence": _ev(typ="operator_attestation")})
    t = _ticket_row(db, tid)
    assert t["submission"] == "unknown", t
    assert _sums(db, acct)["h"] == 2000  # hold ostáva
    assert "reject_unverified" in [r["reason"] for r in _reviews(db, tid)]


@with_databases
def test_not_submitted_before_attempt_releases():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="awaiting_manual", hold=2000)
    apply(tx, "not_submitted", {"op": op, "ticket": tid, "reason": "zavreté",
                                "effective_us": NOW + 2000,
                                "evidence": _ev(typ="operator_attestation")})
    assert _ticket_row(db, tid)["submission"] == "not_submitted"
    assert _sums(db, acct)["h"] == 0


@with_databases
def test_incomplete_accept_becomes_unknown_hold():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    detail = apply(tx, "accept", {"op": op, "ticket": tid, "external_id": "E9",
                                  "accepted_minor": 2500, "accepted_us": NOW + 5000,
                                  "evidence": _ev()})  # chýba kurz
    assert detail["incomplete"] is True
    t = _ticket_row(db, tid)
    assert t["submission"] == "unknown" and t["accepted_minor"] is None
    s = _sums(db, acct)
    assert s["h"] == 2500 and s["o"] == 0 and s["t"] == 0, s
    assert "accept_incomplete" in [r["reason"] for r in _reviews(db, tid)]


def _accepted_ticket():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="intent_recorded", hold=2000)
    _attempt(db, tid)
    _accept(db, tx, acct, op, tid)
    return db, tx, acct, op, tid


@with_databases
def test_partial_credits_and_correct_credit():
    db, tx, acct, op, tid = _accepted_ticket()
    d1 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "refunded",
                                "decided_us": NOW + 10000, "cost_minor": 800,
                                "evidence": _ev("dec-1", "account_history")})
    assert d1["pending_cost_minor"] == 800 and d1["open_minor"] == 1000, d1  # S-settled-pending
    c1 = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d1["seq"],
                              "cost_minor": 800, "gross_minor": 800, "fee_minor": 0,
                              "credited_us": NOW + 11000, "evidence": _ev("cred-1", "account_history")})
    assert c1["credited"] is True
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "cash_out",
                                "decided_us": NOW + 12000, "cost_minor": 1000,
                                "evidence": _ev("dec-2", "account_history")})
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d2["seq"],
                         "cost_minor": 1000, "gross_minor": 700, "fee_minor": 100,
                         "credited_us": NOW + 13000, "evidence": _ev("cred-2", "account_history")})
    s = _sums(db, acct)
    assert s == {"c": 8200 + 800 + 600, "h": 0, "o": 0, "t": 1800, "s": 1800, "p": -400}, s
    # oprava gross 700 -> 800
    apply(tx, "correct", {"target_seq": c1 and _credit_seq(db, tid, 1000), "reason": "zlý gross",
                          "replacement": {"gross_minor": 800},
                          "evidence": _ev("cred-2b", "account_history")})
    s = _sums(db, acct)
    assert s["c"] == 9600 + 100 and s["p"] == -300, s
    evs = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY seq")]
    assert any(e["kind"] == "correct" and e["reverses"] is not None for e in evs)
    assert any(e["kind"] == "credit" for e in evs)  # pôvodný audit ostal


def _credit_seq(db, tid, cost):
    for r in db.execute("SELECT seq,data FROM events WHERE ticket=? AND kind='credit'", (tid,)):
        if json.loads(r["data"]).get("cost_minor") == cost:
            return r["seq"]
    raise AssertionError("credit nenájdený")


@with_databases
def test_loss_auto_settles():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-l", "account_history")})
    assert d["credited"] is True and d["pending_cost_minor"] == 0
    s = _sums(db, acct)
    assert s["o"] == 0 and s["p"] == -1800 and s["c"] == 8200, s
    pay = dict(db.execute("SELECT * FROM payments WHERE reference=?",
                          (f"loss:{d['seq']}",)).fetchone())
    assert pay["decision_seq"] == d["seq"]


@with_databases
def test_credit_pending_math():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-w", "account_history")})
    assert d["open_minor"] == 0 and d["pending_cost_minor"] == 1800  # nové pravidlo: open odčíta pending
    assert _ticket_row(db, tid)["result"] == "won"


@with_databases
def test_credit_replay_and_conflicts():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-w", "account_history")})
    body = {"op": op, "ticket": tid, "decision_seq": d["seq"], "cost_minor": 1800,
            "gross_minor": 3600, "fee_minor": 0, "credited_us": NOW + 11000,
            "evidence": _ev("cred-x", "account_history")}
    apply(tx, "credit", dict(body))
    before = _sums(db, acct)
    again = apply(tx, "credit", dict(body))
    assert again["duplicate"] is True
    assert _sums(db, acct) == before
    bad = dict(body, gross_minor=3500)
    try:
        apply(tx, "credit", bad)
        raise AssertionError("mal nastať external_conflict")
    except BetError as e:
        assert e.code == "external_conflict" and e.status == 409, e.code
    other = dict(body, evidence=_ev("cred-y", "account_history"))
    try:
        apply(tx, "credit", other)
        raise AssertionError("mal nastať konflikt na decision")
    except BetError as e:
        assert e.status == 409, e.code


@with_databases
def test_accept_refuses_already_booked_turnover_with_stale_submission():
    db, tx, acct, op, tid = _accepted_ticket()
    apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost", "cost_minor": 1800,
                           "decided_us": NOW + 10000, "evidence": _ev("decision", "account_history")})
    # Staršia oprava mohla vrátiť projekciu do unknown aj po úplnom vyrovnaní.
    db.execute("UPDATE tickets SET submission='unknown' WHERE id=?", (tid,))
    before = _sums(db, acct)
    try:
        _accept(db, tx, acct, op, tid)
        raise AssertionError("Tiket už má zaúčtované prijatie")
    except BetError as exc:
        assert exc.code == "external_conflict" and exc.status == 409
    # Aj interná vetva neúplného dokladu by inak vytvorila novú držbu.
    try:
        apply(tx, "accept", {"op": op, "ticket": tid, "accepted_minor": 1801, "evidence": _ev()})
        raise AssertionError("Neúplný doklad nesmie zmeniť už zaúčtovaný tiket")
    except BetError as exc:
        assert exc.code == "external_conflict" and exc.status == 409
    assert _sums(db, acct) == before


@with_databases
def test_duplicate_accept_same_facts_noop():
    db, tx, acct, op, tid = _accepted_ticket()
    before = _sums(db, acct)
    detail = _accept(db, tx, acct, op, tid)
    assert detail["duplicate"] is True
    assert _sums(db, acct) == before


@with_databases
def test_reopen_full_debit_then_loss():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "refunded",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-r", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 1800, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-r", "account_history")})
    assert _sums(db, acct)["o"] == 0
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                                "decided_us": NOW + 20000, "cost_minor": 1800,
                                "reopens_seq": c["seq"],
                                "debited_us": NOW + 19000, "debit_minor": 1800,
                                "evidence": _ev("dec-l2", "account_history")})
    assert d2.get("reopen_reversed") is True, d2
    s = _sums(db, acct)
    assert s["o"] == 0 and s["p"] == -1800 and s["c"] == 8200, s
    assert db.execute("SELECT COUNT(*) c FROM payments WHERE reference='cred-r'").fetchone()["c"] == 0
    assert _ticket_row(db, tid)["result"] == "lost"


@with_databases
def test_reopen_partial_debit_disputed():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-r", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-r", "account_history")})
    before = _sums(db, acct)
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                                "decided_us": NOW + 20000, "cost_minor": 1800,
                                "reopens_seq": c["seq"],
                                "debited_us": NOW + 19000, "debit_minor": 1000,
                                "evidence": _ev("dec-l2", "account_history")})
    assert d2.get("reopen_pending") is True
    # doložený odpis 1000 je skutočný pohyb hotovosti; istina ostáva otvorená
    after = _sums(db, acct)
    assert after["c"] == before["c"] - 1000 and after["o"] == before["o"] and after["p"] == before["p"], after
    assert "reopen_partial" in [r["reason"] for r in _reviews(db, tid)]


@with_databases
def test_correct_accept_replays_chain():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 800,
                               "evidence": _ev("dec-1", "account_history")})
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                         "cost_minor": 800, "gross_minor": 800, "fee_minor": 0,
                         "credited_us": NOW + 11000,
                         "evidence": _ev("cred-1", "account_history")})
    acc_seq = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='accept'",
                         (tid,)).fetchone()["seq"]
    apply(tx, "correct", {"target_seq": acc_seq, "reason": "zlá suma",
                          "replacement": {"accepted_minor": 2000},
                          "evidence": _ev("acc-fix")})
    s = _sums(db, acct)
    # C: 10000-2000+800=8800; O: 2000-800=1200; turnover 2000
    assert s["c"] == 8800 and s["o"] == 1200 and s["t"] == 2000, s
    assert _ticket_row(db, tid)["accepted_minor"] == 2000


@with_databases
def test_record_external_new_accepted():
    db, tx, acct, op = _setup()
    native = {"bookmaker": "fortuna", "outcome": "1", "description": "d1"}
    snap = {"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2"}
    detail = apply(tx, "record_external",
                   {"account": acct, "snapshot": snap, "native": native,
                    "submission": "accepted",
                    "details": {"external_id": "EXT-NEW", "accepted_minor": 1500,
                                "accepted_odds": "2.20", "accepted_us": NOW + 4000,
                                "evidence": _ev("ext-1")}})
    assert tx.ticket and tx.op
    t = _ticket_row(db, tx.ticket)
    assert t["submission"] == "accepted" and t["accepted_minor"] == 1500
    assert json.loads(t["native"]).get("identity_unverified") is True
    s = _sums(db, acct)
    assert s["c"] == 8500 and s["o"] == 1500 and s["t"] == 1500 and s["h"] == 0, s
    assert detail["ticket"] == tx.ticket


@with_databases
def test_record_external_attached_releases_hold():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="awaiting_manual", hold=2000,
                  native={"bookmaker": "FortunaSK", "market_id": "M1", "selection_id": "S1",
                          "source": "prematch", "fixture": "F1", "outcome": "home"})
    apply(tx, "record_external",
          {"account": acct, "op": op, "ticket": tid, "snapshot": {},
           "native": {"bookmaker": "fortuna", "market_id": "M1", "selection_id": "S1",
                      "source": "prematch", "fixture": "F1", "outcome": "home"},
           "submission": "accepted",
           "details": {"external_id": "EXT-A", "accepted_minor": 2000,
                       "accepted_odds": "2.10", "accepted_us": NOW + 4000,
                       "evidence": _ev("ext-2")}})
    s = _sums(db, acct)
    assert s["h"] == 0 and s["o"] == 2000 and s["c"] == 8000, s


@with_databases
def test_replay_attached_accept_preserves_open_terms_review():
    db, tx, acct, op = _setup()
    native = dict(bookmaker="FortunaSK", source="s", fixture="f", market_id="m", selection_id="a", outcome="home")
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000, native=native)
    _attempt(db, tid)
    pending = dict(op=op, ticket=tid, reason="timeout", effective_us=NOW, upper_minor=2000)
    seq = apply(tx, "unknown", dict(pending, evidence=_ev("pending")))["seq"]
    receipt = dict(external_id="attached", accepted_minor=1999, accepted_odds="2.1",
                   accepted_us=NOW + 1000, evidence=_ev("receipt"))
    apply(tx, "record_external", dict(op=op, ticket=tid, account=acct, native=native, snapshot={},
                                      submission="accepted", details=receipt))
    reviews = _reviews(db, tid)
    assert sorted(r["reason"] for r in reviews) == ["terms_changed", "unknown"]
    apply(tx, "correct", dict(target_seq=seq, reason="oprava", evidence=_ev("fix"),
                               replacement={"upper_minor": 2001}))
    assert _ticket_row(db, tid)["submission"] == "accepted"
    assert _reviews(db, tid) == reviews


@with_databases
def test_record_external_unknown_unbounded():
    db, tx, acct, op = _setup()
    detail = apply(tx, "record_external",
                   {"account": acct, "snapshot": {}, "native": {"bookmaker": "fortuna"}, "submission": "unknown",
                    "details": {"reason": "vraj podané", "effective_us": NOW + 1000,
                                "evidence": _ev(typ="operator_attestation")}})
    assert detail["unbounded"] is True
    assert _ticket_row(db, tx.ticket)["submission"] == "unknown"




@with_databases
def test_legacy_pending_confirm():
    db, _, _, _ = _setup(cash=None)
    tx, acct, op, tid = _legacy_ticket(db, "unknown", hold=2000, hold_kind="legacy_unknown")
    apply(tx, "legacy_confirm",
          {"ticket": tid,
           "accept": {"external_id": "LEG-1", "accepted_minor": 2000,
                      "accepted_odds": "2.10", "accepted_us": NOW + 9000},
           "decisions": [{"result": "won", "decided_us": NOW + 10000, "cost_minor": 2000}],
           "credits": [{"decision_index": 0, "cost_minor": 2000, "gross_minor": 4200,
                        "fee_minor": 0, "credited_us": NOW + 11000}],
           "evidence": _ev("leg-1", "legacy")})
    s = _sums(db, acct)
    # cash: 5000 -2000 +4200 = 7200; O 0; turnover 2000; pnl 2200
    assert s == {"c": 7200, "h": 0, "o": 0, "t": 2000, "s": 2000, "p": 2200}, s
    lm = db.execute("SELECT status FROM legacy_map WHERE ticket=?", (tid,)).fetchone()
    assert lm["status"] == "confirmed"


@with_databases
def test_legacy_settled_confirm_no_cash_twice():
    db, _, _, _ = _setup(cash=None)
    tx, acct, op, tid = _legacy_ticket(db, "legacy_unverified")
    rev = tx.review("legacy_recovery", 1, ticket=tid, op=op, account=acct)
    db.commit()
    apply(tx, "legacy_confirm",
          {"ticket": tid,
           "accept": {"external_id": "LEG-2", "accepted_minor": 2000,
                      "accepted_odds": "2.10", "accepted_us": NOW + 9000},
           "decisions": [{"result": "lost", "decided_us": NOW + 10000, "cost_minor": 2000}],
           "credits": [],
           "evidence": _ev("leg-2", "legacy")})
    s = _sums(db, acct)
    # žiadny druhý cash pohyb; historické turnover/settled/pnl
    assert s["c"] == 5000 and s["o"] == 0 and s["t"] == 2000 and s["s"] == 2000 and s["p"] == -2000, s
    assert _reviews(db, tid) == []  # review vyriešené


@with_databases
def test_legacy_exclude_pending_releases_hold():
    db, _, _, _ = _setup(cash=None)
    tx, acct, op, tid = _legacy_ticket(db, "unknown", hold=2000, hold_kind="legacy_unknown")
    apply(tx, "legacy_exclude", {"ticket": tid, "reason": "nie je náš",
                                 "evidence": _ev("leg-x", "legacy")})
    assert _sums(db, acct)["h"] == 0
    assert _ticket_row(db, tid)["submission"] == "not_submitted"
    lm = db.execute("SELECT status FROM legacy_map WHERE ticket=?", (tid,)).fetchone()
    assert lm["status"] == "excluded"


@with_databases
def test_invalid_transitions():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="planned", planned=2000)
    cases = [
        ("decision", {"op": op, "ticket": tid, "result": "won", "decided_us": NOW,
                      "cost_minor": 100, "evidence": _ev()}),
        ("credit", {"op": op, "ticket": tid, "decision_seq": 999999, "cost_minor": 100,
                    "gross_minor": 100, "fee_minor": 0, "credited_us": NOW,
                    "evidence": _ev()}),
        ("reject", {"op": op, "ticket": tid, "reason": "x", "effective_us": NOW,
                    "evidence": _ev()}),
        ("unknown", {"op": op, "ticket": tid, "reason": "x", "effective_us": NOW,
                     "evidence": _ev()}),
    ]
    for action, data in cases:
        try:
            apply(tx, action, dict(data))
            raise AssertionError(f"{action} mal zlyhať")
        except BetError as e:
            assert e.status in (404, 409, 422), (action, e.code)


@with_databases
def test_decision_cost_exceeds_stake_rejected():
    db, tx, acct, op, tid = _accepted_ticket()
    try:
        apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1801,
                               "evidence": _ev("dec-x", "account_history")})
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status == 422, e.code


@with_databases
def test_correct_cash_preserves_payment_reference():
    db, tx, acct, op = _setup()
    seq = tx.event("cash", {"account": acct, "kind": "deposit", "amount_minor": 500,
                            "effective_us": NOW + 1000},
                   account=acct, effective_us=NOW + 1000, evidence=_ev("dep-1"))
    tx.entry(seq, acct, kind="cash", cash=500)
    db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
               " VALUES(?,?,NULL,?)", (acct, "dep-1", seq))
    db.commit()
    apply(tx, "correct", {"target_seq": seq, "reason": "zlá suma",
                          "replacement": {"amount_minor": 700},
                          "evidence": _ev("dep-1")})
    assert _sums(db, acct)["c"] == 10000 + 700
    pay = db.execute("SELECT * FROM payments WHERE account=? AND reference='dep-1'",
                     (acct,)).fetchone()
    assert pay is not None and pay["decision_seq"] is None


@with_databases
def test_correct_adjust_restores_payment():
    db, tx, acct, op = _setup()
    seq = tx.event("adjust", {"account": acct, "difference_minor": 300,
                              "review": "rev-x", "reason": "korekcia"},
                   account=acct, effective_us=NOW + 1000, evidence=_ev("adj-1"))
    tx.entry(seq, acct, kind="adjust", cash=300)
    db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
               " VALUES(?,?,NULL,?)", (acct, "adj-1", seq))
    db.commit()
    apply(tx, "correct", {"target_seq": seq, "reason": "zlý rozdiel",
                          "replacement": {"difference_minor": 450},
                          "evidence": _ev("adj-1")})
    assert _sums(db, acct)["c"] == 10450
    assert db.execute("SELECT COUNT(*) c FROM payments WHERE reference='adj-1'").fetchone()["c"] == 1


@with_databases
def test_partial_reopen_moves_cash():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-r", "account_history")})
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                         "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                         "credited_us": NOW + 11000,
                         "evidence": _ev("cred-r", "account_history")})
    before = _sums(db, acct)
    apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                           "decided_us": NOW + 20000, "cost_minor": 1800,
                           "reopens_seq": _credit_seq(db, tid, 1800),
                           "debited_us": NOW + 19000, "debit_minor": 1000,
                           "evidence": _ev("dec-l2", "account_history")})
    s = _sums(db, acct)
    assert s["c"] == before["c"] - 1000 and s["o"] == before["o"] and s["p"] == before["p"], s


@with_databases
def test_unknown_observed_floor_and_chronology():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    d = apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "?",
                              "effective_us": NOW + 3000,
                              "observed": {"accepted_minor": 2600},
                              "evidence": _ev(typ="operator_attestation")})
    assert d["hold_minor"] == 2600 and d["unbounded"] is True
    # chronológia: accept pred submitted_us pokusu
    db2, tx2, acct2, op2 = _setup()
    tid2 = _ticket(db2, tx2, acct2, op2, submission="attempted", hold=2000)
    _attempt(db2, tid2, submitted_us=NOW + 5000)
    try:
        _accept(db2, tx2, acct2, op2, tid2, accepted_us=NOW + 1000)
        raise AssertionError("mal zlyhať na chronológii")
    except BetError as e:
        assert e.status == 422, e.code


@with_databases
def test_correct_accept_after_paid_decision_credit():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1000,
                               "evidence": _ev("dec-1", "account_history")})
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                         "cost_minor": 1000, "gross_minor": 2000, "fee_minor": 0,
                         "credited_us": NOW + 11000,
                         "evidence": _ev("cred-1", "account_history")})
    acc_seq = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='accept'",
                         (tid,)).fetchone()["seq"]
    apply(tx, "correct", {"target_seq": acc_seq, "reason": "zlá suma",
                          "replacement": {"accepted_minor": 2000},
                          "evidence": _ev("acc-fix")})
    s = _sums(db, acct)
    # 10000 -2000 +2000 = 10000; O = 2000-1000=1000; turnover 2000; pnl 1000
    assert s["c"] == 10000 and s["o"] == 1000 and s["t"] == 2000 and s["p"] == 1000, s
    revs = [r["reverses"] for r in db.execute(
        "SELECT reverses FROM events WHERE kind='correct' AND reverses IS NOT NULL")]
    # reverz existuje pre accept aj decision aj credit články
    assert acc_seq in revs
    dec_rev = db.execute("SELECT COUNT(*) c FROM events WHERE kind='correct' AND reverses=?",
                         (d["seq"],)).fetchone()["c"]
    assert dec_rev == 1, dec_rev
    # payment referencia prežitá na replayovanom kredite
    assert db.execute("SELECT COUNT(*) c FROM payments WHERE reference='cred-1'").fetchone()["c"] == 1
    # opakovaná oprava cez náhradu (head cez corrects_seq)
    new_acc = _ticket_row(db, tid)
    assert new_acc["accepted_minor"] == 2000


@with_databases
def test_repeated_correction_of_credit():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-1", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 3000, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-1", "account_history")})
    apply(tx, "correct", {"target_seq": c["seq"], "reason": "prvá oprava",
                          "replacement": {"gross_minor": 3200},
                          "evidence": _ev("cred-1")})
    s1 = _sums(db, acct)
    assert s1["c"] == 8200 + 3200, s1
    # druhá oprava cielí pôvodný seq; head = posledná náhrada
    apply(tx, "correct", {"target_seq": c["seq"], "reason": "druhá oprava",
                          "replacement": {"gross_minor": 3100},
                          "evidence": _ev("cred-1")})
    s2 = _sums(db, acct)
    assert s2["c"] == 8200 + 3100, s2
    assert db.execute("SELECT COUNT(*) c FROM payments WHERE reference='cred-1'").fetchone()["c"] == 1


@with_databases
def test_direct_accept_from_planned_rejected():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="planned", hold=2000)
    try:
        _accept(db, tx, acct, op, tid)
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status == 409, e.code


@with_databases
def test_partial_reopen_not_pending_effective():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-1", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-1", "account_history")})
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                                "decided_us": NOW + 20000, "cost_minor": 1800,
                                "reopens_seq": c["seq"],
                                "debited_us": NOW + 19000, "debit_minor": 1000,
                                "evidence": _ev("dec-2", "account_history")})
    assert d2.get("reopen_pending") is True
    eff = effective_decisions(db, tid)
    seqs = [e["seq"] for e in eff]
    assert seqs == [d["seq"]], seqs  # partial spor nie je effective/pending
    assert eff[0]["credited"] is True
    assert eff[0]["event"]["_data"]["result"] == "won"
    # credit na spornom rozhodnutí zakázaný
    try:
        apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d2["seq"],
                             "cost_minor": 1800, "gross_minor": 1, "fee_minor": 0,
                             "credited_us": NOW + 21000,
                             "evidence": _ev("cred-x", "account_history")})
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status == 409, e.code


@with_databases
def test_full_reopen_of_loss_decision():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-l", "account_history")})
    assert d["credited"] is True
    assert _sums(db, acct)["o"] == 0
    # full reopen lossu (debit 0 = net 0) -> nový refund decision, strata sa vracia
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "refunded",
                                "decided_us": NOW + 20000, "cost_minor": 1800,
                                "reopens_seq": d["seq"],
                                "debited_us": NOW + 19000, "debit_minor": 0,
                                "evidence": _ev("dec-r", "account_history")})
    assert d2.get("reopen_reversed") is True, d2
    s = _sums(db, acct)
    assert s["o"] == 1800 and s["p"] == 0 and s["c"] == 8200, s
    eff = effective_decisions(db, tid)
    assert [e["seq"] for e in eff] == [d2["seq"]]
    assert eff[0]["credited"] is False  # refund ešte bez kreditu -> pending
    # opakovaný reopen toho istého lossu zakázaný
    try:
        apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 21000, "cost_minor": 100,
                               "reopens_seq": d["seq"],
                               "debited_us": NOW + 20500, "debit_minor": 0,
                               "evidence": _ev("dec-x", "account_history")})
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status == 409, e.code


@with_databases
def test_correct_rejected_accept_not_created():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="unknown", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    # unknown event existuje; correct na accept neexistuje. Vytvor rejected cez accept incomplete?
    # priamo: correct cieľ je unknown event -> náhrada unknown ostáva unknown, nie accepted
    ev = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='reserve'", (tid,)).fetchone()
    # unknown cez apply
    apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "?", "effective_us": NOW + 2000,
                          "upper_minor": 2000, "evidence": _ev(typ="operator_attestation")})
    seq_u = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='unknown' ORDER BY seq DESC LIMIT 1",
                       (tid,)).fetchone()["seq"]
    apply(tx, "correct", {"target_seq": seq_u, "reason": "upravené",
                          "replacement": {"reason": "iný dôvod"},
                          "evidence": _ev("u-fix", "operator_attestation")})
    assert _ticket_row(db, tid)["submission"] == "unknown"


def _hold_sum(db, tid):
    return db.execute("SELECT COALESCE(SUM(held),0) s FROM entries WHERE ticket=?",
                      (tid,)).fetchone()["s"]


def _hold_row_amt(db, tid):
    r = db.execute("SELECT amount FROM holds WHERE ticket=?", (tid,)).fetchone()
    return r["amount"] if r else 0


@with_databases
def test_correct_unknown_syncs_hold_and_no_dup_reviews():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "timeout",
                          "effective_us": NOW + 3000, "upper_minor": 3000,
                          "evidence": _ev("u1", "operator_attestation")})
    assert _hold_sum(db, tid) == 3000 and _hold_row_amt(db, tid) == 3000
    seq_u = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='unknown' ORDER BY seq DESC LIMIT 1",
                       (tid,)).fetchone()["seq"]
    n_unknown_reviews = len(_reviews(db, tid))
    apply(tx, "correct", {"target_seq": seq_u, "reason": "oprava hornej hranice",
                          "replacement": {"upper_minor": 2500},
                          "evidence": _ev("u-fix", "account_history")})
    # SUM(held) == holds.amount po oprave (balances invariant)
    assert _hold_sum(db, tid) == _hold_row_amt(db, tid), (_hold_sum(db, tid), _hold_row_amt(db, tid))
    assert _hold_row_amt(db, tid) == 2500
    NR = len(_reviews(db, tid))
    assert NR == n_unknown_reviews, (n_unknown_reviews, NR)  # replay bez duplicitných unknown review
    att = dict(db.execute("SELECT * FROM attempts WHERE ticket=?", (tid,)).fetchone())
    assert att["upper_minor"] == 2500, att


@with_databases
def test_correct_unknown_then_accept_chain_holds_agree():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="attempted", hold=2000)
    _attempt(db, tid, submitted_us=NOW + 1000)
    apply(tx, "unknown", {"op": op, "ticket": tid, "reason": "timeout",
                          "effective_us": NOW + 3000, "upper_minor": 2000,
                          "evidence": _ev("u1", "operator_attestation")})
    _accept(db, tx, acct, op, tid)
    assert _hold_sum(db, tid) == 0 and _hold_row_amt(db, tid) == 0
    seq_u = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='unknown' ORDER BY seq DESC LIMIT 1",
                       (tid,)).fetchone()["seq"]
    apply(tx, "correct", {"target_seq": seq_u, "reason": "oprava dôvodu",
                          "replacement": {"reason": "presný dôvod"},
                          "evidence": _ev("u-fix", "account_history")})
    assert _hold_sum(db, tid) == _hold_row_amt(db, tid) == 0
    assert _ticket_row(db, tid)["submission"] == "accepted"


@with_databases
def test_second_reopen_after_partial_blocked():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-1", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-1", "account_history")})
    cash_after_credit = _sums(db, acct)["c"]
    apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                           "decided_us": NOW + 20000, "cost_minor": 1800,
                           "reopens_seq": c["seq"], "debited_us": NOW + 19000,
                           "debit_minor": 1000, "evidence": _ev("dec-p", "account_history")})
    # druhý (plný) reopen toho istého kreditu bez correct na spor -> blokovaný, žiadny dvojitý odpis
    try:
        apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                               "decided_us": NOW + 21000, "cost_minor": 1800,
                               "reopens_seq": c["seq"], "debited_us": NOW + 20500,
                               "debit_minor": 3600, "evidence": _ev("dec-f", "account_history")})
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status == 409, e.code
    assert _sums(db, acct)["c"] == cash_after_credit - 1000


@with_databases
def test_settled_basis_full_reopen_real_cash():
    db, _, _, _ = _setup(cash=None)
    tx2, acct, op, tid = _legacy_ticket(db, "legacy_unverified")
    apply(tx2, "legacy_confirm",
          {"ticket": tid,
           "accept": {"external_id": "LEG-S", "accepted_minor": 2000,
                      "accepted_odds": "2.10", "accepted_us": NOW + 9000},
           "decisions": [{"result": "won", "decided_us": NOW + 10000, "cost_minor": 2000}],
           "credits": [{"decision_index": 0, "cost_minor": 2000, "gross_minor": 4200,
                        "fee_minor": 0, "credited_us": NOW + 11000}],
           "evidence": _ev("leg-s", "legacy")})
    s = _sums(db, acct)
    assert s["c"] == 5000 and s["o"] == 0 and s["p"] == 2200, s
    cred_seq = _credit_seq(db, tid, 2000)
    apply(tx2, "decision", {"op": op, "ticket": tid, "result": "lost",
                            "decided_us": NOW + 20000, "cost_minor": 2000,
                            "reopens_seq": cred_seq, "debited_us": NOW + 19000,
                            "debit_minor": 4200, "evidence": _ev("dec-r", "account_history")})
    s = _sums(db, acct)
    # Odpis 5000-4200=800; nové rozhodnutie o prehre ihneď vyrovná istinu.
    assert s["c"] == 800 and s["o"] == 0 and s["s"] == 2000 and s["p"] == -2000, s
    eff = effective_decisions(db, tid)
    assert eff and eff[0]["credited"] is True  # loss auto-kredit


@with_databases
def test_unreviewed_legacy_bricks_nonlegacy_verdicts():
    db, _, _, _ = _setup(cash=None)
    tx2, acct, op, tid = _legacy_ticket(db, "unknown", hold=2000, hold_kind="legacy_unknown")
    for action, data in [
        ("reject", {"op": op, "ticket": tid, "reason": "x", "effective_us": NOW + 2000,
                    "evidence": _ev("r1", "account_history")}),
        ("not_submitted", {"op": op, "ticket": tid, "reason": "x", "effective_us": NOW + 2000,
                           "evidence": _ev("r2", "account_history")}),
        ("accept", {"op": op, "ticket": tid, "external_id": "E", "accepted_minor": 2000,
                    "accepted_odds": "2.00", "accepted_us": NOW + 3000,
                    "evidence": _ev("r3", "account_history")}),
    ]:
        try:
            apply(tx2, action, dict(data))
            raise AssertionError(action + " mal zlyhať")
        except BetError as e:
            assert e.status == 409, (action, e.code)
    assert _hold_row_amt(db, tid) == 2000


@with_databases
def test_correct_submitted_after_accept():
    db, tx, acct, op = _setup()
    tid = _ticket(db, tx, acct, op, submission="intent_recorded", hold=2000)
    _attempt(db, tid)
    apply(tx, "submitted", {"op": op, "ticket": tid, "submitted_us": NOW + 1000})
    _accept(db, tx, acct, op, tid)
    seq_s = db.execute("SELECT seq FROM events WHERE ticket=? AND kind='submitted' ORDER BY seq DESC LIMIT 1",
                       (tid,)).fetchone()["seq"]
    apply(tx, "correct", {"target_seq": seq_s, "reason": "zlý čas kliku",
                          "replacement": {"submitted_us": NOW + 1500},
                          "evidence": _ev("sub-fix", "account_history")})
    att = dict(db.execute("SELECT * FROM attempts WHERE ticket=?", (tid,)).fetchone())
    assert att["submitted_us"] == NOW + 1500, att
    assert _ticket_row(db, tid)["submitted_us"] == NOW + 1500
    assert _ticket_row(db, tid)["submission"] == "accepted"
    assert "submitted_conflict" not in [r["reason"] for r in _reviews(db, tid)]


@with_databases
def test_correct_cash_invalid_kind_and_adjust_effective():
    db, tx, acct, op = _setup()
    seq = tx.event("cash", {"account": acct, "kind": "deposit", "amount_minor": 500,
                            "effective_us": NOW + 1000},
                   account=acct, effective_us=NOW + 1000, evidence=_ev("dep-1"))
    tx.entry(seq, acct, kind="cash", cash=500)
    db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq) VALUES(?,?,NULL,?)",
               (acct, "dep-1", seq)); db.commit()
    try:
        with db:
            apply(tx, "correct", {"target_seq": seq, "reason": "zlý druh",
                                  "replacement": {"kind": "withdraw"},
                                  "evidence": _ev("dep-1")})
        raise AssertionError("mal zlyhať")
    except BetError as e:
        assert e.status in (400, 409, 422), e.code
    assert _sums(db, acct)["c"] == 10500  # žiadny phantom deposit
    # adjust: effective_us náhrady = pôvodný effetívny čas udalosti
    db2, tx2, acct2, op2 = _setup()
    seq2 = tx2.event("adjust", {"account": acct2, "difference_minor": 300,
                                "review": "rev-x", "reason": "korekcia"},
                     account=acct2, effective_us=NOW + 5000, evidence=_ev("adj-1"))
    tx2.entry(seq2, acct2, kind="adjust", cash=300)
    db2.execute("INSERT INTO payments(account,reference,decision_seq,event_seq) VALUES(?,?,NULL,?)",
                (acct2, "adj-1", seq2)); db2.commit()
    apply(tx2, "correct", {"target_seq": seq2, "reason": "zlý rozdiel",
                           "replacement": {"difference_minor": 450},
                           "evidence": _ev("adj-1")})
    ev = db2.execute("SELECT effective_us FROM events WHERE kind='adjust' ORDER BY seq DESC LIMIT 1").fetchone()
    assert ev["effective_us"] == NOW + 5000, ev


@with_databases
def test_correct_reopen_decision_and_unverified_dependent():
    db, tx, acct, op, tid = _accepted_ticket()
    d = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                               "decided_us": NOW + 10000, "cost_minor": 1800,
                               "evidence": _ev("dec-1", "account_history")})
    c = apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d["seq"],
                             "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                             "credited_us": NOW + 11000,
                             "evidence": _ev("cred-1", "account_history")})
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                                "decided_us": NOW + 20000, "cost_minor": 1800,
                                "reopens_seq": c["seq"], "debited_us": NOW + 19000,
                                "debit_minor": 3600, "evidence": _ev("dec-2", "account_history")})
    assert d2.get("reopen_reversed") is True
    # oprava reopen rozhodnutia nesmie 409 na chýbajúcom payment reopens_seq
    apply(tx, "correct", {"target_seq": d2["seq"], "reason": "zlý čas",
                          "replacement": {"decided_us": NOW + 21000},
                          "evidence": _ev("dec-2", "account_history")})
    eff = effective_decisions(db, tid)
    assert len(eff) == 1 and eff[0]["result"] == "lost" and eff[0]["credited"] is True, eff
    # A loss replacing a win contains both the previous reversal and its own
    # zero credit. A second verdict may undo only the latter.
    apply(tx, "decision", {"op": op, "ticket": tid, "result": "void",
                           "decided_us": NOW + 30000, "cost_minor": 1800,
                           "reopens_seq": eff[0]["seq"], "debited_us": NOW + 29000,
                           "debit_minor": 0, "evidence": _ev("dec-3", "account_history")})
    assert _sums(db, acct)["c"] == 8200
    assert db.execute("SELECT SUM(open_cost),SUM(pnl) FROM entries").fetchone()[:] == (1800, 0)
    # credit oprava na neaktívne decision zakázaná (cez _do_credit effective check)
    db2, tx2, acct2, op2, tid2 = _accepted_ticket()
    dd = apply(tx2, "decision", {"op": op2, "ticket": tid2, "result": "won",
                                 "decided_us": NOW + 10000, "cost_minor": 1800,
                                 "evidence": _ev("dec-1", "account_history")})
    cc = apply(tx2, "credit", {"op": op2, "ticket": tid2, "decision_seq": dd["seq"],
                               "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                               "credited_us": NOW + 11000,
                               "evidence": _ev("cred-1", "account_history")})
    apply(tx2, "correct", {"target_seq": dd["seq"], "reason": "vymaž rozhodnutie",
                           "replacement": {"result": "void", "cost_minor": 1800},
                           "evidence": _ev("dec-1", "account_history")})
    # po oprave rozhodnutia je nový decision effective; starý credit replay remapovaný
    eff2 = effective_decisions(db2, tid2)
    assert eff2 and eff2[0]["credited"] is True, eff2


@with_databases
def test_mixed_result_and_not_submitted_provider_state():
    db, tx, acct, op, tid = _accepted_ticket()
    d1 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                                "decided_us": NOW + 10000, "cost_minor": 900,
                                "evidence": _ev("dec-1", "account_history")})
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": d1["seq"],
                         "cost_minor": 900, "gross_minor": 1800, "fee_minor": 0,
                         "credited_us": NOW + 11000, "evidence": _ev("cred-1", "account_history")})
    d2 = apply(tx, "decision", {"op": op, "ticket": tid, "result": "lost",
                                "decided_us": NOW + 12000, "cost_minor": 900,
                                "evidence": _ev("dec-2", "account_history")})
    t = _ticket_row(db, tid)
    assert t["result"] == "mixed", t
    # not_submitted provider_state
    db2, tx2, acct2, op2 = _setup()
    tid2 = _ticket(db2, tx2, acct2, op2, submission="intent_recorded", hold=2000)
    _attempt(db2, tid2)
    apply(tx2, "not_submitted", {"op": op2, "ticket": tid2, "reason": "zavreté",
                                 "effective_us": NOW + 2000,
                                 "evidence": _ev("ns1", "account_history")})
    att = db2.execute("SELECT provider_state FROM attempts WHERE ticket=?", (tid2,)).fetchone()
    assert att["provider_state"] == "not_submitted", att


@with_databases
def test_unverified_decision_reopen_opens_closed_op():
    db, tx, acct, op, tid = _accepted_ticket()
    db.execute("UPDATE operations SET closed_us=? WHERE id=?", (NOW + 500, op)); db.commit()
    apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                           "decided_us": NOW + 10000, "cost_minor": 1800,
                           "evidence": _ev("dec-u", "operator_attestation")})
    row = db.execute("SELECT closed_us FROM operations WHERE id=?", (op,)).fetchone()
    assert row["closed_us"] is None
    assert "reopened" in [r["reason"] for r in _reviews(db)]
    eff = effective_decisions(db, tid)
    assert eff == []


@with_databases
def test_correct_unverified_decision_with_strong_evidence():
    """Strong-evidence correct on an attestation-downgraded decision upgrades it
    to a real effective decision (creditable / auto-credited loss) instead of
    permanently keeping unverified=True."""
    db, tx, acct, op, tid = _accepted_ticket()
    d_unv = apply(tx, "decision", {"op": op, "ticket": tid, "result": "won",
                                   "decided_us": NOW + 10000, "cost_minor": 1800,
                                   "evidence": _ev("dec-att", "operator_attestation")})
    assert d_unv.get("unverified") is True
    assert effective_decisions(db, tid) == []
    # Attestation correct stays disputed and does not promote
    disp = apply(tx, "correct", {"target_seq": d_unv["seq"], "reason": "stále bez dokladu",
                                 "replacement": {"result": "won", "cost_minor": 1800,
                                                 "decided_us": NOW + 10000},
                                 "evidence": _ev("att-2", "operator_attestation")})
    assert disp.get("disputed") is True
    assert effective_decisions(db, tid) == []
    # Strong evidence promotes the decision so it becomes effective and creditable
    up = apply(tx, "correct", {"target_seq": d_unv["seq"], "reason": "doložený doklad",
                               "replacement": {"result": "won", "cost_minor": 1800,
                                               "decided_us": NOW + 10000},
                               "evidence": _ev("rec-dec-1", "operator_receipt")})
    eff = effective_decisions(db, tid)
    assert len(eff) == 1 and eff[0]["seq"] == up["seq"] and eff[0]["result"] == "won" and not eff[0]["credited"], eff
    apply(tx, "credit", {"op": op, "ticket": tid, "decision_seq": up["seq"],
                         "cost_minor": 1800, "gross_minor": 3600, "fee_minor": 0,
                         "credited_us": NOW + 11000,
                         "evidence": _ev("cred-up-1", "operator_receipt")})
    s = _sums(db, acct)
    assert s == {"c": 11800, "h": 0, "o": 0, "t": 1800, "s": 1800, "p": 1800}, s
    # Unverified decision upgraded directly to lost auto-credits loss cleanly
    db2, tx2, acct2, op2, tid2 = _accepted_ticket()
    d_unv2 = apply(tx2, "decision", {"op": op2, "ticket": tid2, "result": "lost",
                                     "decided_us": NOW + 10000, "cost_minor": 1800,
                                     "evidence": _ev("dec-att2", "operator_attestation")})
    apply(tx2, "correct", {"target_seq": d_unv2["seq"], "reason": "doložená prehra",
                           "replacement": {"result": "lost", "cost_minor": 1800,
                                           "decided_us": NOW + 10000},
                           "evidence": _ev("rec-dec-2", "account_history")})
    eff2 = effective_decisions(db2, tid2)
    assert len(eff2) == 1 and eff2[0]["result"] == "lost" and eff2[0]["credited"] is True, eff2
    s2 = _sums(db2, acct2)
    assert s2 == {"c": 8200, "h": 0, "o": 0, "t": 1800, "s": 1800, "p": -1800}, s2


def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
    print(f"tests_bettracker_receipts: {len(tests)} OK")


if __name__ == "__main__":
    run()
