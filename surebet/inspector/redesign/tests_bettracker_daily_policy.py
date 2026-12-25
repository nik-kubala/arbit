"""Testy bettracker_policy: denný súhrn Bratislava + prospektívna politika + smer.

Policy je deterministicky riadená cez owner stake súbor (rovnaký mechanizmus
ako surebet/tests_execution_policy.py), nikdy cez pinned defaults. Limity sú
EUR sumy: leg_limit = max vklad nohy, stake = celkový vklad, daily_cap = obrat.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from surebet.inspector.redesign import bettracker_policy as P
from surebet.inspector.redesign.bettracker_reports import boundaries

TZ = ZoneInfo("Europe/Bratislava")


def us(y, m, d, hh=0, mm=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp() * 1_000_000)


def owner_policy(tmp, **over):
    """Zapíše owner stake súbor s deterministickou policy a vráti patch dict."""
    rules = dict(leg_limit=15, daily_limit=4, daily_cap=0, start="08:00", end="22:00",
                 spacing=0, two_only=True)
    rules.update(over)
    path = Path(tmp) / "stake.json"
    path.write_text(json.dumps({"total_stake": 25, "execution": rules}))
    return {"SUREBET_OWNER_STAKE_FILE": str(path)}


from surebet.inspector.redesign.bettracker_schema import _V2_DDL, _INDEX_DDL, _LEGACY_DDL, _LEGACY_INDEXES

# Reálna schéma v2 z produkčného modulu (žiadne vlastné mock DDL).
DDL = ";\n".join(s.rstrip(";") for s in _LEGACY_DDL + _V2_DDL + _LEGACY_INDEXES + _INDEX_DDL) + ";\n"


class Fx:
    def __init__(self):
        self.db = memory_db(isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(DDL)
        self.db.execute("INSERT INTO control(id,stopped,version,restore_pending) VALUES(1,0,0,0)")
        self.seq = self.ev = 0
        self.db.execute("INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) VALUES('a1','fortuna','A1','EUR',2,'active',1,NULL)")
        self.db.execute("INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) VALUES('a2','nike','A2','USD',2,'active',1,NULL)")
        # events.request_id -> commands (DEFERRABLE INITIALLY DEFERRED): seed najprv commands riadky
        self._cmds = set()

    def _ensure_cmd(self, rid):
        if rid not in self._cmds:
            self._cmds.add(rid)
            self.db.execute("INSERT OR IGNORE INTO commands(request_id,actor,digest,committed_us,reply) VALUES(?,?,?,0,'{}')",
                            (rid, "owner", "0" * 64))

    def event(self, kind, eff, account="a1", ticket=None, op=None, data=None, entries=()):
        self.seq += 1; self.ev += 1
        rid = f"r{self.ev:032d}"[:36]
        self._ensure_cmd(rid)
        self.db.execute("BEGIN")
        try:
            self.db.execute(
                "INSERT INTO events(seq,event_id,request_id,n,kind,actor,op,ticket,account,effective_us,recorded_us,evidence,data,reverses) "
                "VALUES(?,?,?,?,?,'owner',?,?,?,?,?,?,?,NULL)",
                (self.seq, f"e{self.ev}", rid, 0, kind, op, ticket, account, eff, eff,
                 json.dumps({"type": "operator_receipt", "reference": f"d{self.ev}", "at_us": eff}),
                 json.dumps(data or {})))
            for i, en in enumerate(entries):
                e = dict(kind="x", cash=0, held=0, open_cost=0, turnover=0, settled_cost=0, pnl=0, ticket=ticket)
                e.update(en)
                self.db.execute("INSERT INTO entries(seq,line,account,ticket,kind,cash,held,open_cost,turnover,settled_cost,pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (self.seq, i, account, e["ticket"], e["kind"], e["cash"], e["held"],
                                 e["open_cost"], e["turnover"], e["settled_cost"], e["pnl"]))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return self.seq

    def op_ticket(self, oid="op1", tid="t1", snap=None, native=None, closed=True, account="a1",
                  accepted_us=None, approved=None):
        snap = snap or {"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2",
                        "event_id": "ev1", "start": 100, "legs": []}
        state = "closed" if closed else "all_accepted"
        self.db.execute(
            "INSERT INTO operations(id,origin,key,state,version,created_us,approved_plan,snapshot,closed_us) VALUES(?,?,?,?,1,?,?,?,?)",
            (oid, "external", oid, state, us(2026, 12, 15, 8), approved,
             json.dumps(snap), us(2026, 12, 15, 20) if closed else None))
        acc_us = accepted_us if accepted_us is not None else us(2026, 12, 15, 9)
        nat = native or {"bookmaker": "fortuna", "outcome": "home", "source": "prematch", "fixture": "fx1",
                         "market_id": "m1", "selection_id": "s1", "trace": "prematch|m1|s1",
                         "semantics": {"family": "winner", "way": 3, "period": "match", "scope": "regulation",
                                       "unit": None, "line": None, "side": None, "parts": []}}
        self.db.execute(
            "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
            "VALUES(?,?,?,?,NULL,?,2500,'2.00','accepted','open',?,?,?, '2.00',1)",
            (tid, oid, 0, account, json.dumps(nat), f"ext-{tid}", acc_us, 2500))

    def plan(self, oid="op1", rev=1, worst=250, total=2500):
        self.db.execute(
            "INSERT INTO plans(op,rev,created_us,deadline_us,consent_hash,rules,allocation,scenarios,sequence) VALUES(?,?,?,?,?,?,?,?,?)",
            (oid, rev, us(2026, 12, 15, 8), us(2026, 12, 15, 20), "a" * 64,
             json.dumps({"accounts": ["a1"]}),
             json.dumps({"stakes_minor": [total], "total_minor": total}),
             json.dumps({"worst_minor": worst}),
             json.dumps([0])))


def seeded(expected=False):
    fx = Fx()
    t0 = us(2026, 12, 15, 9)
    fx.op_ticket(approved=None)
    if expected:
        fx.plan("op1", 1, worst=250, total=2500)
        fx.db.execute("UPDATE operations SET approved_plan=1 WHERE id='op1'")
    fx.event("cash", us(2026, 12, 14, 8), data={"kind": "opening", "amount_minor": 100000},
             entries=[{"kind": "cash", "cash": 100000}])
    fx.event("accept", t0, ticket="t1", op="op1",
             data={"external_id": "x", "accepted_minor": 2500, "accepted_odds": "2.00", "accepted_us": t0},
             entries=[{"kind": "accept", "cash": -2500, "open_cost": 2500, "turnover": 2500}])
    dec = fx.event("decision", t0 + 1000, ticket="t1", op="op1",
                   data={"result": "won", "decided_us": t0 + 1000, "cost_minor": 2500})
    fx.event("credit", t0 + 2000, ticket="t1", op="op1",
             data={"decision_seq": dec, "cost_minor": 2500, "gross_minor": 5000, "fee_minor": 0,
                   "credited_us": t0 + 2000},
             entries=[{"kind": "credit", "cash": 5000, "open_cost": -2500, "settled_cost": 2500, "pnl": 2500}])
    return fx, t0


LEG = lambda book="fortuna", outcome="home", fixture="fx1": {
    "bookmaker": book, "outcome": outcome, "fixture": fixture, "source": "prematch",
    "semantics": {"family": "winner", "way": 3}}


@with_databases
def test_daily_summary():
    fx, t0 = seeded(expected=True)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, owner_policy(tmp)):
        out = P.daily_summary(fx.db, {}, t0 + 10**7)
        for bad in ({"date": "2026-12-14"}, {"as_of_seq": 1}):
            try:
                P.daily_summary(fx.db, bad, t0 + 10**7)
            except P.BetError as e:
                assert e.code == "invalid_request", e.code
            else:
                raise AssertionError(f"filter {bad} musí byť invalid_request")
    assert out["date"] == "2026-12-15" and out["timezone"] == "Europe/Bratislava", out
    s, e = boundaries(t0, "day")
    assert (out["from_us"], out["to_us"]) == (s, e)
    tot = out["totals_by_currency"][0]
    assert tot["currency"] == "EUR" and tot["pnl_minor"] == 2500, tot
    assert tot["settled_cost_minor"] == 2500 and tot["roi"] == "100.00", tot
    assert tot["turnover_minor"] == 2500 and tot["accepted"] == 1, tot
    assert tot["failed_count"] == tot["rejected"] == 0
    assert out["placed_vs_limit"]["count"] == 1, out["placed_vs_limit"]
    assert out["placed_vs_limit"]["turnover_cents"] == 2500, out["placed_vs_limit"]
    assert out["expected_n"] == 1 and out["expected_roi_pct"] == "10.00", out
    assert out["policy"]["stake"] == 25 and out["policy"]["leg_limit"] == 15


@with_databases
def test_leg_and_total_eur():
    fx, t0 = seeded()
    row = {"legs": [LEG(), LEG("nike", "away")]}
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, owner_policy(tmp, leg_limit=10, two_only=True)):
        # jedna noha 12 EUR > leg_limit 10 EUR
        blocks, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[1200, 800])
        assert any(b["field"] == "policy_leg_limit" for b in blocks), blocks
        # celkom 26 EUR > stake 25 EUR
        blocks2, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[1000, 1600])
        assert any(b["field"] == "policy_total_stake" for b in blocks2), blocks2
        # OK
        blocks3, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[1000, 1000])
        assert not blocks3, blocks3
        # neznáme skutočné vklady -> fail-closed block, nikdy tichý priechod
        blocks4, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=None)
        assert any(b["field"] == "policy_stake_unknown" for b in blocks4), blocks4


@with_databases
def test_hours_overnight_and_two_only():
    fx, t0 = seeded()
    row = {"legs": [LEG()]}
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, owner_policy(tmp, start="22:00", end="05:00", two_only=True)):
        blocks, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[1000])
        assert any(b["field"] == "policy_hours" for b in blocks), blocks
        assert any(b["field"] == "policy_two_only" for b in blocks), blocks
        b2, _ = P.policy_check(fx.db, {"legs": [LEG(), LEG()]}, us(2026, 12, 15, 23), stakes_cents=[500, 500])
        assert not any(b["field"] == "policy_hours" for b in b2), b2
        b3, _ = P.policy_check(fx.db, {"legs": [LEG(), LEG()]}, us(2026, 12, 16, 4), stakes_cents=[500, 500])
        assert not any(b["field"] == "policy_hours" for b in b3), b3
        b4, _ = P.policy_check(fx.db, {"legs": [LEG(), LEG()]}, us(2026, 12, 16, 6), stakes_cents=[500, 500])
        assert any(b["field"] == "policy_hours" for b in b4), b4


@with_databases
def test_daily_limit_turnover_spacing_midnight():
    fx, t0 = seeded()  # accept dnes 09:00 EUR turnover 25.00
    row = {"legs": [LEG(), LEG("nike", "away")]}
    fx.op_ticket('op2', 't2')
    fx.db.execute("UPDATE tickets SET op='op1',ordinal=1 WHERE id='t2'")
    fx.event('accept', t0, ticket='t2', op='op1', data={'accepted_minor': 1000})
    with tempfile.TemporaryDirectory() as tmp:
        with patch.dict(os.environ, owner_policy(tmp, daily_limit=4)):
            assert P.daily_summary(fx.db, {}, t0+100)['placed_vs_limit']['count'] == 2
            assert not P.policy_check(fx.db, row, t0+100, stakes_cents=[1000, 1000])[0]
        with patch.dict(os.environ, owner_policy(tmp, daily_limit=3)):
            blocks, _ = P.policy_check(fx.db, row, t0+100, stakes_cents=[1000, 1000])
            assert any(b['field'] == 'policy_daily_limit' for b in blocks), blocks
    # daily_limit=1 už splnený (denné okno 08-22, t0 je 09:00 vnútri)
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=1, daily_cap=0, spacing=0, two_only=True)
        # start/end None nie je validné podľa validate -> necháme denné okno, čas t0+100 je 09:00 vnútri
        with patch.dict(os.environ, env):
            blocks, _ = P.policy_check(fx.db, row, t0 + 100, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_daily_limit" for b in blocks), blocks
    # daily_cap = turnover: cap 30 EUR, turnover 25 + prospective 20 = 45 > 30
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, daily_cap=30, spacing=0, two_only=True)
        with patch.dict(os.environ, env):
            blocks, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_daily_cap" for b in blocks), blocks
            assert blocks and next(b for b in blocks if b["field"] == "policy_daily_cap")["turnover_cents"] == 2500
    # spacing 60 min cez polnoc: posledný accept včera 23:30, teraz dnes 00:15 -> blok (45 min)
    fx2 = Fx()
    fx2.op_ticket("opN", "tN")
    late = us(2026, 12, 14, 23, 30)
    fx2.event("accept", late, ticket="tN", op="opN",
              data={"external_id": "n", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": late},
              entries=[{"kind": "accept", "open_cost": 1000, "turnover": 1000}])
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, daily_cap=0, spacing=60, two_only=True, start="00:00", end="23:59")
        with patch.dict(os.environ, env):
            blocks, _ = P.policy_check(fx2.db, row, us(2026, 12, 15, 0, 15), stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_spacing" for b in blocks), blocks
            fx3 = Fx()
            fx3.op_ticket("opE", "tE")
            fx3.event("record_external", late, ticket="tE", op="opE",
                      data={"submission": "accepted", "accepted_minor": 1000})
            blocks, _ = P.policy_check(fx3.db, row, us(2026, 12, 15, 0, 15), stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_spacing" for b in blocks), blocks


@with_databases
def test_currency_not_summed():
    fx, t0 = seeded()
    # USD turnover dnes 100.00 USD nesmie ovplyvniť EUR daily_cap
    fx.op_ticket("opU", "tU", account="a2", native={"bookmaker": "nike", "outcome": "away"})
    fx.event("accept", t0, account="a2", ticket="tU", op="opU",
             data={"external_id": "u", "accepted_minor": 10000, "accepted_odds": "2.00", "accepted_us": t0},
             entries=[{"kind": "accept", "cash": -10000, "open_cost": 10000, "turnover": 10000}])
    row = {"legs": [LEG(), LEG("nike", "away")]}
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, daily_cap=30, spacing=0, two_only=True)
        with patch.dict(os.environ, env):
            blocks, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=[100, 100])
            cap = next((b for b in blocks if b["field"] == "policy_daily_cap"), None)
            # EUR turnover 25.00 + 2.00 = 27 <= 30 -> bez cap blocku; USD sa nepočíta
            assert cap is None, blocks


@with_databases
def test_same_bookmaker_direction():
    assert P.direction({"family": "double_chance"}, "12") == "unknown"
    fx, t0 = seeded()
    snap_old = {"sport": "football", "home": "A", "away": "B", "canonical_market": "ah_1_1",
                "event_id": "ev1", "start": 100,
                "legs": [{"bookmaker": "fortuna", "outcome": "home",
                          "semantics": {"family": "handicap", "way": 2, "line": -1}}]}
    fx.op_ticket("op2", "t2", snap=snap_old, closed=False,
                 native={"bookmaker": "fortuna", "outcome": "home", "source": "prematch", "fixture": "fx1",
                         "market_id": "m-ah", "selection_id": "s-ah", "trace": "prematch|m-ah|s-ah",
                         "semantics": {"family": "handicap", "way": 2, "period": "match", "scope": "regulation",
                                       "unit": "goals", "line": -1, "side": None, "parts": []}})
    fx.event("accept", t0, ticket="t2", op="op2",
             data={"external_id": "z", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t0},
             entries=[{"kind": "accept", "open_cost": 1000, "turnover": 1000}])
    base = {"event_id": "ev1", "canonical_market": "1x2", "sport": "football", "home": "A",
            "away": "B", "start": 100}
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, daily_cap=0, spacing=0, two_only=False)
        with patch.dict(os.environ, env):
            # Team1 win (fortuna) + Team1 AH -1 (fortuna, otvorené) = rovnaký smer OK
            row = {**base, "legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
            blocks, warns = P.policy_check(fx.db, row, t0 + 5000, stakes_cents=[1000, 1000], exclude_op="opX")
            assert not any(b["field"] == "same_direction_opposite" for b in blocks), (blocks, warns)
            # opačná fortuna noha vs otvorená fortuna AH = block
            row2 = {**base, "legs": [LEG("fortuna", "away"), LEG("nike", "home")]}
            blocks2, _ = P.policy_check(fx.db, row2, t0 + 5000, stakes_cents=[1000, 1000], exclude_op="opX")
            assert any(b["field"] == "same_direction_opposite" and b.get("bookmaker") == "fortuna" for b in blocks2), blocks2
            # opačná strana LEN u inej stávkovky (nike) = hedging tejto arbitráže, nikdy block
            row3 = {**base, "legs": [LEG("nike", "away"), LEG("tipos", "home")]}
            blocks3, warns3 = P.policy_check(fx.db, row3, t0 + 5000, stakes_cents=[1000, 1000], exclude_op="opX")
            assert not any(b["field"] == "same_direction_opposite" for b in blocks3), (blocks3, warns3)
            # neznámy smer na rovnakej stávkovke = len warning
            row4 = {**base, "legs": [{"bookmaker": "fortuna", "outcome": "Over 2.5",
                                      "semantics": {"family": "totals", "way": 2}}, LEG("nike", "away")]}
            blocks4, warns4 = P.policy_check(fx.db, row4, t0 + 5000, stakes_cents=[1000, 1000], exclude_op="opX")
            assert not any(b["field"] == "same_direction_opposite" for b in blocks4), blocks4
            assert any(w["field"] == "same_direction_unknown" for w in warns4), warns4
            # disjoint booky na tom istom zápase = len warning, nikdy block
            row_d = {**base, "legs": [LEG("tipos", "away"), LEG("stake", "home")]}
            _b, _w = P.policy_check(fx.db, row_d, t0 + 5000, stakes_cents=[1000, 1000], exclude_op="opX")
            assert any(w["field"] == "same_direction_disjoint_books" for w in _w), (_b, _w)
            assert not any(b["field"] == "same_direction_opposite" for b in _b), _b


@with_databases
def test_variant_filter_13_12_vs_20_5():
    fx, t0 = seeded()
    row = {"event_id": "ev1", "sport": "football", "home": "A", "away": "B", "start": 100,
           "legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
    variants = [{"stakes_minor": [1300, 1200]}, {"stakes_minor": [2000, 500]}]
    acc = [("EUR", 2), ("EUR", 2)]
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, leg_limit=15, daily_limit=99, daily_cap=0, spacing=0, two_only=True)
        with patch.dict(os.environ, env):
            allowed, rejected, _w = P.filter_variants(fx.db, row, us(2026, 12, 15, 12), variants, acc)
            assert allowed == [variants[0]], (allowed, rejected)  # 13/12 pri stake=25 OK
            assert any(b["field"] == "policy_leg_limit" for b in rejected), rejected  # 20 > 15 leg_limit


@with_databases
def test_legacy_no_owner_file_inactive():
    fx, t0 = seeded()
    row = {"legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
    env = {k: v for k, v in os.environ.items() if k != "SUREBET_OWNER_STAKE_FILE"}
    with patch.dict(os.environ, env, clear=True):
        assert P.policy_active() is False
        blocks, warns = P.policy_check(fx.db, row, t0, stakes_cents=[999999, 999999])
        assert blocks == [] and warns == [], (blocks, warns)  # legacy nikdy neblokuje
        allowed, rej, _w = P.filter_variants(fx.db, row, t0, [{"stakes_minor": [200000, 50000]}], [("EUR", 2)] * 2)
        assert len(allowed) == 1 and rej == []


@with_databases
def test_gate_regressions():
    """Body 1,2,5,6: poškodená politika fail-closed v daily; ne-EUR stake_unknown nie je obídený;
    draw ≠ home block; fixture-only link; unknown_dir len exponované tikety."""
    fx, t0 = seeded()
    fx.op_ticket("opU2", "tU2", account="a2", closed=False,
                 native={"bookmaker": "nike", "outcome": "over", "source": "prematch", "fixture": "fxU",
                         "market_id": "mU", "selection_id": "sU", "trace": "prematch|mU|sU"})
    fx.event("accept", t0, account="a2", ticket="tU2", op="opU2",
             data={"external_id": "u2", "accepted_minor": 1000, "accepted_odds": "2.00", "accepted_us": t0},
             entries=[{"kind": "accept", "open_cost": 1000, "turnover": 1000}])
    # 1: poškodený owner súbor -> daily fail-closed 503, nikdy tichý {}"
    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "bad.json"; bad.write_text("{nope")
        with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(bad)}):
            try:
                P.daily_summary(fx.db, {}, t0 + 10**7)
            except P.BetError as e:
                assert e.code == "policy_unavailable" and e.status == 503, (e.code, e.status)
            else:
                raise AssertionError("poškodená policy musí fail-closed")
        # legacy bez súboru -> policy {} (neaktívne), žiadne falošné defaulty"
        env = {k: v for k, v in os.environ.items() if k != "SUREBET_OWNER_STAKE_FILE"}
        with patch.dict(os.environ, env, clear=True):
            out = P.daily_summary(fx.db, {}, t0 + 10**7)
            assert out["policy"] == {}, out["policy"]
            assert out["placed_vs_limit"]["limit"] is None
    row = {"legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, daily_cap=0, spacing=0, two_only=False)
        with patch.dict(os.environ, env):
            # 2 (policy vrstva): ne-EUR/None stakes nikdy tichý priechod"
            blocks, _ = P.policy_check(fx.db, row, us(2026, 12, 15, 12), stakes_cents=None)
            assert any(b["field"] == "policy_stake_unknown" for b in blocks), blocks
            # 5b: home vs draw na tej istej stávkovke blokuje"
            snap_d = {"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2",
                      "event_id": "evD", "start": 200, "legs": []}
            fx.op_ticket("opD", "tD", snap=snap_d, closed=False,
                         native={"bookmaker": "fortuna", "outcome": "x", "source": "prematch", "fixture": "fxD",
                                 "market_id": "mD", "selection_id": "sD", "trace": "prematch|mD|sD",
                                 "semantics": {"family": "winner", "way": 3, "period": "match", "scope": "regulation",
                                               "unit": None, "line": None, "side": None, "parts": []}})
            fx.event("accept", t0, ticket="tD", op="opD",
                     data={"external_id": "d", "accepted_minor": 1000, "accepted_odds": "3.00", "accepted_us": t0},
                     entries=[{"kind": "accept", "open_cost": 1000, "turnover": 1000}])
            row_d = {"event_id": "evD", "sport": "football", "home": "A", "away": "B", "start": 200,
                     "legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
            blocks_d, _ = P.policy_check(fx.db, row_d, us(2026, 12, 15, 12), stakes_cents=[1000, 1000], exclude_op="opX")
            assert any(b["field"] == "same_direction_opposite" for b in blocks_d), blocks_d
            # 5a: len (bookmaker, fixture) zhoda pri rotovanom event_id linkuje"
            a = {"event_id": "rot1", "legs": [{"bookmaker": "fortuna", "fixture": "fxD"}]}
            b = {"event_id": "rot2", "legs": [{"bookmaker": "fortuna", "fixture": "fxD"}]}
            assert P._same_event(a, b) is True
            assert P._same_event(a, {"event_id": "rot2", "legs": [{"bookmaker": "nike", "fixture": "fxD"}]}) is False
            out2 = P.daily_summary(fx.db, {}, us(2026, 12, 15, 12))
            assert out2["same_direction_unknown_count"] == 1, out2


@with_databases
def test_midnight_continuation_no_double_count():
    """P1: 2-leg mid-arb continuation cez bratislavskú polnoc nesmie dvojito započítať leg 0."""
    fx = Fx()
    # Vytvoríme op1 s 2 nohami (a1=fortuna EUR, a3=nike EUR)
    fx.db.execute(
        "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) "
        "VALUES('a3','nike','A3','EUR',2,'active',1,NULL)"
    )
    snap = {"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2",
            "event_id": "evM", "start": 300, "legs": []}
    t_day1 = us(2026, 12, 14, 23, 58)
    fx.db.execute(
        "INSERT INTO operations(id,origin,key,state,version,created_us,approved_plan,snapshot,closed_us) "
        "VALUES('op1','scanner','kM','partially_submitted',4,?,1,?,NULL)",
        (t_day1 - 60_000_000, json.dumps(snap))
    )
    nat0 = {"bookmaker": "fortuna", "outcome": "home", "source": "prematch", "fixture": "fxM1",
            "market_id": "m1", "selection_id": "s1", "trace": "prematch|m1|s1",
            "semantics": {"family": "winner", "way": 2}}
    nat1 = {"bookmaker": "nike", "outcome": "away", "source": "prematch", "fixture": "fxM2",
            "market_id": "m2", "selection_id": "s2", "trace": "prematch|m2|s2",
            "semantics": {"family": "winner", "way": 2}}
    fx.db.execute(
        "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
        "VALUES('t1','op1',0,'a1',NULL,?,8000,'2.00','accepted','open','ext-1',?,8000,'2.00',2)",
        (json.dumps(nat0), t_day1)
    )
    fx.db.execute(
        "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
        "VALUES('t2','op1',1,'a3',NULL,?,7000,'2.00','awaiting_manual','none',NULL,NULL,NULL,NULL,1)",
        (json.dumps(nat1),)
    )
    fx.event("accept", t_day1, account="a1", ticket="t1", op="op1",
             data={"external_id": "ext-1", "accepted_minor": 8000, "accepted_odds": "2.00", "accepted_us": t_day1},
             entries=[{"kind": "accept", "cash": -8000, "open_cost": 8000, "turnover": 8000}])

    # Deň 2 00:01: externý tiket za 7500 na inom účte (a4)
    fx.db.execute(
        "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) "
        "VALUES('a4','tipos','A4','EUR',2,'active',1,NULL)"
    )
    t_day2_ext = us(2026, 12, 15, 0, 1)
    fx.op_ticket("opExt", "tExt", snap={"sport": "tennis", "home": "X", "away": "Y", "canonical_market": "winner",
                                        "event_id": "evOther", "start": 999, "legs": []},
                 closed=False, account="a4", accepted_us=t_day2_ext)
    fx.event("accept", t_day2_ext, account="a4", ticket="tExt", op="opExt",
             data={"external_id": "ext-2", "accepted_minor": 7500, "accepted_odds": "2.00", "accepted_us": t_day2_ext},
             entries=[{"kind": "accept", "cash": -7500, "open_cost": 7500, "turnover": 7500}])

    row = {"event_id": "evM", "canonical_market": "1x2", "sport": "football", "home": "A", "away": "B", "start": 300,
           "legs": [LEG("fortuna", "home", "fxM1"), LEG("nike", "away", "fxM2")]}
    with tempfile.TemporaryDirectory() as tmp:
        def _pol_env(fname="stake.json", **over):
            p = Path(tmp) / fname
            rules = dict(leg_limit=100, daily_limit=2, daily_cap=150, start="00:00", end="23:59",
                         spacing=0, two_only=True)
            rules.update(over)
            p.write_text(json.dumps({"total_stake": 200, "execution": rules}))
            return {"SUREBET_OWNER_STAKE_FILE": str(p)}

        env = _pol_env()
        with patch.dict(os.environ, env):
            t_day2_cont = us(2026, 12, 15, 0, 2)
            ds = P.daily_summary(fx.db, {}, t_day2_cont)["placed_vs_limit"]
            assert ds["count"] == 1 and ds["remaining"] == 1 and ds["turnover_cents"] == 7500, ds
            # Deň 2: 1 externý + 1 zostávajúca noha = 2 <= 2; obrat 75 + 70 = 145 <= 150 -> POVOLENÉ
            blocks, _ = P.policy_check(fx.db, row, t_day2_cont, stakes_cents=[8000, 7000], exclude_op="op1")
            assert not blocks, blocks
        env_sp = _pol_env("stake_sp.json", spacing=60)
        with patch.dict(os.environ, env_sp):
            # Vlastná leg 0 (23:58) nesmie spustiť spacing voči svojej leg 1 (00:02)
            fx_sp = Fx()
            fx_sp.db.execute(
                "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) "
                "VALUES('a3','nike','A3','EUR',2,'active',1,NULL)"
            )
            fx_sp.db.execute(
                "INSERT INTO operations(id,origin,key,state,version,created_us,approved_plan,snapshot,closed_us) "
                "VALUES('op1','scanner','kM','partially_submitted',4,?,1,?,NULL)",
                (t_day1 - 60_000_000, json.dumps(snap))
            )
            fx_sp.db.execute(
                "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
                "VALUES('t1','op1',0,'a1',NULL,?,8000,'2.00','accepted','open','ext-1',?,8000,'2.00',2)",
                (json.dumps(nat0), t_day1)
            )
            fx_sp.db.execute(
                "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
                "VALUES('t2','op1',1,'a3',NULL,?,7000,'2.00','awaiting_manual','none',NULL,NULL,NULL,NULL,1)",
                (json.dumps(nat1),)
            )
            fx_sp.event("accept", t_day1, account="a1", ticket="t1", op="op1",
                        data={"external_id": "ext-1", "accepted_minor": 8000, "accepted_odds": "2.00", "accepted_us": t_day1},
                        entries=[{"kind": "accept", "cash": -8000, "open_cost": 8000, "turnover": 8000}])
            b_sp, _ = P.policy_check(fx_sp.db, row, t_day2_cont, stakes_cents=[8000, 7000], exclude_op="op1")
            assert not b_sp, b_sp
        # Rovnaký deň (Deň 1 23:59) S externým tiketom (23:57): leg 0 (8000) + ext (7500) + leg 1 (7000) -> 3 > 2 aj 225 > 150 -> BLOK
        fx.op_ticket("opExt1", "tExt1", snap={"sport": "tennis", "home": "X", "away": "Y", "canonical_market": "winner",
                                              "event_id": "evOther1", "start": 999, "legs": []},
                     closed=False, account="a4", accepted_us=us(2026, 12, 14, 23, 57))
        fx.event("accept", us(2026, 14 if False else 12, 14, 23, 57), account="a4", ticket="tExt1", op="opExt1",
                 data={"external_id": "ext-1b", "accepted_minor": 7500, "accepted_odds": "2.00",
                       "accepted_us": us(2026, 12, 14, 23, 57)},
                 entries=[{"kind": "accept", "cash": -7500, "open_cost": 7500, "turnover": 7500}])
        with patch.dict(os.environ, env):
            b_same, _ = P.policy_check(fx.db, row, us(2026, 12, 14, 23, 59), stakes_cents=[8000, 7000], exclude_op="op1")
            assert any(b["field"] == "policy_daily_limit" for b in b_same), b_same
            assert any(b["field"] == "policy_daily_cap" for b in b_same), b_same
            # Ak na Deň 2 pridáme ďalší externý za 1000 (spolu 8500 na Deň 2), 8500 + 7000 = 15500 > 15000 -> BLOK daily_cap
            fx.op_ticket("opExt2", "tExt2", snap={"sport": "tennis", "home": "X", "away": "Y", "canonical_market": "winner",
                                                  "event_id": "evOther2", "start": 999, "legs": []},
                         closed=False, account="a4", accepted_us=t_day2_ext + 1000)
            fx.event("accept", t_day2_ext + 1000, account="a4", ticket="tExt2", op="opExt2",
                     data={"external_id": "ext-2b", "accepted_minor": 1000, "accepted_odds": "2.00",
                           "accepted_us": t_day2_ext + 1000},
                     entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
            b_cap, _ = P.policy_check(fx.db, row, t_day2_cont, stakes_cents=[8000, 7000], exclude_op="op1")
            assert any(b["field"] == "policy_daily_cap" for b in b_cap), b_cap
            assert any(b["field"] == "policy_daily_limit" for b in b_cap), b_cap


@with_databases
def test_risk_without_stakes_enforces_eur_and_daily_cap():
    """P2: risk() bez stakes_minor nesmie prepustiť ne-EUR účet ani vyčerpaný daily_cap."""
    from surebet.inspector.redesign import bettracker_guided as G
    from surebet.inspector.redesign.bettracker_store import BetError

    fx, t0 = seeded()
    now = us(2026, 12, 15, 12)
    leg1 = {**LEG("FortunaSK", "home", "fxR1"), "market_id": "m1", "selection_id": "s1"}
    leg2 = {**LEG("NikeSK", "away", "fxR2"), "market_id": "m2", "selection_id": "s2"}
    row_eur = {
        "event_id": "evR", "canonical_market": "h2h", "sport": "tennis",
        "home": "H", "away": "A", "start": 500,
        "legs": [leg1, leg2],
    }
    proof = {"row": row_eur, "accepted": []}
    fake_eur1 = {"id": "a1", "book": "fortuna", "currency": "EUR", "scale": 2, "rev": 1,
                 "cash": 10000, "open_cost": 0, "reasons": [], "binding": "stake_max",
                 "rules": {"op_bankroll_bp": 10000, "step": 1, "stake_min": 100},
                 "limits": {"stake_min": 100}}
    fake_usd2 = {"id": "a2", "book": "nike", "currency": "USD", "scale": 2, "rev": 1,
                 "cash": 10000, "open_cost": 0, "reasons": [], "binding": "stake_max",
                 "rules": {"op_bankroll_bp": 10000, "step": 1, "stake_min": 100},
                 "limits": {"stake_min": 100}}
    fake_eur2 = {"id": "a3", "book": "nike", "currency": "EUR", "scale": 2, "rev": 1,
                 "cash": 10000, "open_cost": 0, "reasons": [], "binding": "stake_max",
                 "rules": {"op_bankroll_bp": 10000, "step": 1, "stake_min": 100},
                 "limits": {"stake_min": 100}}
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "stake.json"
        p.write_text(json.dumps({
            "total_stake": 200,
            "execution": {"leg_limit": 100, "daily_limit": 10, "daily_cap": 25,
                          "start": "00:00", "end": "23:59", "spacing": 0, "two_only": True},
        }))
        with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(p)}):
            # 1) Ne-EUR účet bez stakes_minor -> policy_stake_unknown
            with patch.object(G, "accounts", return_value=[dict(fake_eur1), dict(fake_usd2)]):
                try:
                    G.risk(fx.db, now, "opR", proof, {"accounts": ["a1", "a2"], "budget_minor": 5000})
                    raise AssertionError("ne-EUR účet bez stakes_minor nesmie prejsť")
                except BetError as exc:
                    assert [r["field"] for r in exc.extra["reasons"]] == ["policy_stake_unknown"], exc.extra
            # 2) EUR účty a daily_cap=25 už vyčerpaný (seeded turnover=2500) -> policy_daily_cap
            with patch.object(G, "accounts", return_value=[dict(fake_eur1), dict(fake_eur2)]):
                try:
                    G.risk(fx.db, now, "opR", proof, {"accounts": ["a1", "a3"], "budget_minor": 5000})
                    raise AssertionError("vyčerpaný daily_cap bez stakes_minor musí zlyhať")
                except BetError as exc:
                    assert [r["field"] for r in exc.extra["reasons"]] == ["policy_daily_cap"], exc.extra


@with_databases
def test_concurrent_inflight_holds_enforce_daily_limits():
    """In-flight holds of OTHER open operations must count toward daily_limit
    and daily_cap (EUR only) so two concurrent ops cannot exceed daily limits,
    while own op holds remain excluded (no self-block) and negative caps fail closed."""
    fx = Fx()
    now = us(2026, 12, 15, 12)
    fx.db.execute(
        "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) "
        "VALUES('a3','nike','A3','EUR',2,'active',1,NULL)"
    )
    snap1 = {"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2",
             "event_id": "evH1", "start": 100, "legs": []}
    fx.db.execute(
        "INSERT INTO operations(id,origin,key,state,version,created_us,approved_plan,snapshot,closed_us) "
        "VALUES('opH1','scanner','kH1','reserved',1,?,NULL,?,NULL)",
        (now - 10_000, json.dumps(snap1))
    )
    for idx, (tid, aid, bk, outc, amt) in enumerate([("th1", "a1", "fortuna", "home", 1200), ("th2", "a3", "nike", "away", 1300)]):
        fx.db.execute(
            "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,submission,result,version) "
            "VALUES(?,?,?,?,NULL,?,?,'2','awaiting_manual','none',1)",
            (tid, "opH1", idx, aid, json.dumps({"bookmaker": bk, "outcome": outc}), amt)
        )
        fx.db.execute("INSERT INTO holds VALUES(?,'reserved',?,?,?)", (tid, amt, now, now + 60_000_000))
        fx.event("reserve", now, account=aid, ticket=tid, op="opH1",
                 entries=[{"kind": "reserve", "held": amt}])
    row2 = {"event_id": "evH2", "sport": "football", "home": "C", "away": "D", "start": 200,
            "legs": [LEG("fortuna", "home", "fxH3"), LEG("nike", "away", "fxH4")]}
    with tempfile.TemporaryDirectory() as tmp:
        # 1) opH1 holds 2 tickets / 25 EUR -> opH2 must be blocked by BOTH daily_limit=2 and daily_cap=25
        env = owner_policy(tmp, leg_limit=15, daily_limit=2, daily_cap=25, start="00:00", end="23:59", spacing=0, two_only=True)
        with patch.dict(os.environ, env):
            b2, _ = P.policy_check(fx.db, row2, now, stakes_cents=[1200, 1300], exclude_op="opH2")
            fields = {b["field"] for b in b2}
            assert "policy_daily_limit" in fields and "policy_daily_cap" in fields, b2
            # Own op (opH1) must NOT self-block against its own holds
            row1 = {"event_id": "evH1", "sport": "football", "home": "A", "away": "B", "start": 100,
                    "legs": [LEG("fortuna", "home", "fxH1"), LEG("nike", "away", "fxH2")]}
            b1, _ = P.policy_check(fx.db, row1, now, stakes_cents=[1200, 1300], exclude_op="opH1")
            assert not b1, b1
            # Realized daily_summary must STILL report 0 accepted and 0 turnover_cents (holds are not realized turnover)
            ds = P.daily_summary(fx.db, {}, now)["placed_vs_limit"]
            assert ds["count"] == 0 and ds["turnover_cents"] == 0, ds
        # 2) Negative explicit policy caps must fail closed (policy_invalid)
        b_neg, _ = P.policy_check(fx.db, row2, now, stakes_cents=[100, 100], exclude_op="opH1",
                                  policy={"leg_limit": -1, "stake": 25, "daily_cap": -5, "daily_limit": 4, "two_only": True})
        assert any(b["field"] == "policy_invalid" for b in b_neg), b_neg


@with_databases
def test_same_direction_exposure_symmetry_and_external_fixture():
    """Verify match exposure symmetry & completeness:
    1) record_external (no snapshot.legs) matched by (bookmaker, fixture) blocks opposite exposure & counts in _overlap;
    2) bookmaker aliases ('fortuna' vs 'FortunaSK', 'NikéSK' vs 'NikeSK') match canonically;
    3) multi-leg same-bookmaker ops never collapse a known conflict to 'unknown';
    4) intra-op same-bookmaker opposite legs block, while 2-way/3-way distinct-book arb legs never self-block;
    5) swapped home/away orientation aligns team direction symmetrically;
    6) double-chance 'home_or_away' (12) maps to 'unknown', while '1X'/'X2' work without semantics."""
    from surebet.inspector.redesign import bettracker_guided as G

    assert P.direction(None, "home_or_away") == "unknown"
    assert P.direction({"family": "double_chance"}, "home_or_away") == "unknown"
    assert P.direction(None, "1X") == "home"
    assert P.direction(None, "X2") == "away"

    fx = Fx()
    now = us(2026, 12, 15, 12)
    # Open record_external-style ticket: NO legs in snapshot, rotated/absent event_id, bookmaker='FortunaSK'
    fx.op_ticket(
        "opExt", "tExt", closed=False, account="a1", accepted_us=now - 1000,
        snap={"sport": "football", "home": "TeamA", "away": "TeamB", "canonical_market": "1x2", "event_id": "old-ev"},
        native={"bookmaker": "FortunaSK", "outcome": "home", "source": "prematch", "fixture": "fx-match-1",
                "market_id": "m1", "selection_id": "s1", "trace": "prematch|m1|s1"},
    )
    fx.event("accept", now - 1000, account="a1", ticket="tExt", op="opExt",
             data={"external_id": "ext-m1", "accepted_minor": 2000, "accepted_odds": "2", "accepted_us": now - 1000},
             entries=[{"kind": "accept", "cash": -2000, "open_cost": 2000, "turnover": 2000}])

    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, leg_limit=15, daily_limit=20, daily_cap=0, start="00:00", end="23:59", spacing=0, two_only=False)
        with patch.dict(os.environ, env):
            # 1) External ticket without snapshot.legs matched via (bookmaker, fixture) with rotated event_id -> MUST block opposite
            row_ext_opp = {
                "event_id": "rotated-ev-2", "canonical_market": "ah_0", "sport": "football",
                "home": "TeamA", "away": "TeamB", "start": 1765800000,
                "legs": [
                    {"bookmaker": "FortunaSK", "source": "prematch", "fixture": "fx-match-1",
                     "market_id": "m2", "selection_id": "s2", "outcome": "away",
                     "semantics": {"family": "handicap", "way": 2, "line": 0}},
                    {"bookmaker": "NikeSK", "source": "prematch", "fixture": "fx-match-2",
                     "market_id": "m3", "selection_id": "s3", "outcome": "home",
                     "semantics": {"family": "handicap", "way": 2, "line": 0}},
                ],
            }
            b1, _ = P.policy_check(fx.db, row_ext_opp, now, stakes_cents=[1000, 1000], exclude_op="opNew1")
            assert any(b["field"] == "same_direction_opposite" for b in b1), b1
            # Cross-market _overlap must also see the 2000 open exposure on the same fixture
            assert G._overlap(fx.db, "opNew1", row_ext_opp) == 2000

            # 2) Bookmaker alias ('fortuna' vs stored 'FortunaSK') -> MUST still block opposite
            row_alias = {
                "event_id": "old-ev", "sport": "football", "home": "TeamA", "away": "TeamB",
                "legs": [LEG("fortuna", "away", "fx-match-1"), LEG("nike", "home", "fx-match-2")],
            }
            b2, _ = P.policy_check(fx.db, row_alias, now, stakes_cents=[1000, 1000], exclude_op="opNew2")
            assert any(b["field"] == "same_direction_opposite" for b in b2), b2

            # 3) Multi-leg same bookmaker (home + draw on FortunaSK vs open home) -> MUST block, not collapse to unknown
            row_multi = {
                "event_id": "old-ev", "sport": "football", "home": "TeamA", "away": "TeamB",
                "legs": [LEG("FortunaSK", "home", "fx-match-1"), LEG("FortunaSK", "draw", "fx-match-1"),
                         LEG("NikeSK", "away", "fx-match-2")],
            }
            b3, _ = P.policy_check(fx.db, row_multi, now, stakes_cents=[500, 500, 500], exclude_op="opNew3")
            assert any(b["field"] == "same_direction_opposite" for b in b3), b3

            # 4) Swapped home/away orientation (TeamB vs TeamA):
            #    'home' backs TeamB (OPPOSITE to TeamA -> BLOCK), 'away' backs TeamA (SAME -> ALLOW)
            row_swap_opp = {
                "event_id": "old-ev", "sport": "football", "home": "TeamB", "away": "TeamA",
                "legs": [LEG("FortunaSK", "home", "fx-match-1"), LEG("NikeSK", "away", "fx-match-2")],
            }
            b4_opp, _ = P.policy_check(fx.db, row_swap_opp, now, stakes_cents=[1000, 1000], exclude_op="opNew4")
            assert any(b["field"] == "same_direction_opposite" for b in b4_opp), b4_opp

            row_swap_same = {
                "event_id": "old-ev", "sport": "football", "home": "TeamB", "away": "TeamA",
                "legs": [LEG("FortunaSK", "away", "fx-match-1"), LEG("NikeSK", "home", "fx-match-2")],
            }
            b4_same, _ = P.policy_check(fx.db, row_swap_same, now, stakes_cents=[1000, 1000], exclude_op="opNew5")
            assert not any(b["field"] == "same_direction_opposite" for b in b4_same), b4_same

            # 5) Intra-op same-bookmaker opposite legs block, while 3-way distinct-book arb never self-blocks
            row_intra = {
                "event_id": "fresh-ev", "sport": "football", "home": "X", "away": "Y",
                "legs": [LEG("FortunaSK", "home", "fx-fresh"), LEG("fortuna", "away", "fx-fresh")],
            }
            b5, _ = P.policy_check(fx.db, row_intra, now, stakes_cents=[1000, 1000], exclude_op="opNew6")
            assert any(b["field"] == "same_direction_opposite" for b in b5), b5

            row_3way = {
                "event_id": "fresh-ev-3", "sport": "football", "home": "X", "away": "Y",
                "legs": [LEG("FortunaSK", "home", "fx3-1"), LEG("NikeSK", "draw", "fx3-2"),
                         LEG("Tipos", "away", "fx3-3")],
            }
            b6, _ = P.policy_check(fx.db, row_3way, now, stakes_cents=[500, 500, 500], exclude_op="opNew7")
            assert not b6, b6


@with_databases
def test_pair_risk_controls_and_presets_in_policy_check():
    from surebet import execution_policy as EP

    fx, t0 = seeded()
    now_ok = us(2026, 12, 15, 12)
    stake_synot = {"legs": [LEG("stake", "home"), LEG("synottip", "away")]}
    gen_double = {"legs": [LEG("Bet365", "home"), LEG("stake", "away")]}
    safe_pair = {"legs": [LEG("fortuna", "home"), LEG("synottip", "away")]}
    stake_tipos = {"legs": [LEG("stake", "home"), LEG("tipos", "away")]}

    # 1. Legacy 7-key policy file: safe non-breaking default warns on Stake x SYNOTtip, never blocks
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99)
        raw_before = Path(env["SUREBET_OWNER_STAKE_FILE"]).read_text(encoding="utf-8")
        with patch.dict(os.environ, env):
            blocks, warns = P.policy_check(fx.db, stake_synot, now_ok, stakes_cents=[1000, 1000])
            assert blocks == [], blocks
            assert any(w["field"] == "policy_pair_double_no_storno_warn" and w["pair"] == "Stake × Synottip" for w in warns), warns
            # filter_variants keeps allowed variants and deduplicates identical row-level warnings
            variants = [{"stakes_minor": [1200, 1200]}, {"stakes_minor": [1300, 1100]}]
            allowed, rej, fwarns = P.filter_variants(fx.db, stake_synot, now_ok, variants, [("EUR", 2), ("EUR", 2)])
            assert allowed == variants and rej == [], (allowed, rej)
            pair_warns = [w for w in fwarns if w["field"] == "policy_pair_double_no_storno_warn"]
            assert len(pair_warns) == 1, fwarns
            # General double-no-online-storno pair also warns
            b_gen, w_gen = P.policy_check(fx.db, gen_double, now_ok, stakes_cents=[1000, 1000])
            assert b_gen == [] and any(w["field"] == "policy_pair_double_no_storno_warn" and w["pair"] == "Bet365 × Stake" for w in w_gen), (b_gen, w_gen)
            # FortunaSK x Synottip has online storno on FortunaSK -> clean
            b_safe, w_safe = P.policy_check(fx.db, safe_pair, now_ok, stakes_cents=[1000, 1000])
            assert b_safe == [] and w_safe == [], (b_safe, w_safe)
            # Persisted legacy file and 25 EUR default stake untouched
            assert Path(env["SUREBET_OWNER_STAKE_FILE"]).read_text(encoding="utf-8") == raw_before

    # 2. Opt-in block on double-no-online-storno pairs & per-pair overrides
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, double_no_storno_action="block")
        with patch.dict(os.environ, env):
            b1, w1 = P.policy_check(fx.db, stake_synot, now_ok, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_pair_double_no_storno_block" and b["pair"] == "Stake × Synottip" for b in b1), b1
            assert w1 == [], w1
            b2, _ = P.policy_check(fx.db, gen_double, now_ok, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_pair_double_no_storno_block" and b["pair"] == "Bet365 × Stake" for b in b2), b2
            # filter_variants rejects all variants when pair is blocked
            allowed, rej, _ = P.filter_variants(fx.db, stake_synot, now_ok, [{"stakes_minor": [1200, 1200]}], [("EUR", 2), ("EUR", 2)])
            assert allowed == [] and any(b["field"] == "policy_pair_double_no_storno_block" for b in rej), (allowed, rej)
            # Safe pair still allowed
            assert P.policy_check(fx.db, safe_pair, now_ok, stakes_cents=[1000, 1000]) == ([], [])

    # 3. Explicit blocked_pairs and pair_risk_overrides
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(
            tmp,
            daily_limit=99,
            double_no_storno_action="block",
            blocked_pairs=["Stake x Tipos"],
            pair_risk_overrides={"Stake × Synottip": "allow"},
        )
        with patch.dict(os.environ, env):
            assert P.policy_check(fx.db, stake_synot, now_ok, stakes_cents=[1000, 1000]) == ([], [])
            bt, wt = P.policy_check(fx.db, stake_tipos, now_ok, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_pair_blocked" and b["pair"] == "Stake × Tipos" for b in bt), bt
            assert wt == [], wt

    # 4. Named presets: conservative (4/d, 15m, block Stake x Synottip) vs balanced (8/d, 45m, warn)
    with tempfile.TemporaryDirectory() as tmp:
        cons = EP.apply_preset("conservative")
        path = Path(tmp) / "stake_cons.json"
        path.write_text(json.dumps({"total_stake": 25, "execution": cons}), encoding="utf-8")
        with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(path)}):
            b_c, _ = P.policy_check(fx.db, stake_synot, now_ok, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_pair_double_no_storno_block" for b in b_c), b_c
            # Spacing 15m enforced: t0 is 09:00, checking at 09:10 -> spacing block
            b_sp, _ = P.policy_check(fx.db, safe_pair, t0 + 10 * 60 * 1_000_000, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_spacing" and b["required"] == 15 for b in b_sp), b_sp
            assert P.daily_summary(fx.db, {}, now_ok)["policy"]["stake"] == 25

        bal = EP.apply_preset("balanced")
        path2 = Path(tmp) / "stake_bal.json"
        path2.write_text(json.dumps({"total_stake": 25, "execution": bal}), encoding="utf-8")
        with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(path2)}):
            # Balanced allows Stake x Synottip with warning (non-blocking) after spacing elapsed
            b_b, w_b = P.policy_check(fx.db, stake_synot, now_ok, stakes_cents=[1000, 1000])
            assert b_b == [], b_b
            assert any(w["field"] == "policy_pair_double_no_storno_warn" for w in w_b), w_b
            # Spacing 45m enforced: t0 is 09:00, checking at 09:30 -> spacing block
            b_sp2, _ = P.policy_check(fx.db, safe_pair, t0 + 30 * 60 * 1_000_000, stakes_cents=[1000, 1000])
            assert any(b["field"] == "policy_spacing" and b["required"] == 45 for b in b_sp2), b_sp2
            out_bal = P.daily_summary(fx.db, {}, now_ok)
            assert out_bal["policy"]["daily_limit"] == 8 and out_bal["policy"]["spacing"] == 45 and out_bal["policy"]["stake"] == 25


@with_databases
def test_latency_cutoffs_in_policy_check_and_legacy_inactive():
    fx, _t0 = seeded()
    now_us = us(2026, 12, 15, 12)
    now_s = now_us / 1_000_000.0

    def leg_at(book, outcome, age_s):
        return {**LEG(book, outcome), "confirmed_at": now_s - age_s, "updated": now_s - age_s}

    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99)
        with patch.dict(os.environ, env):
            # Fresh quotes (<= 10s): no warnings
            row_fresh = {"legs": [leg_at("fortuna", "home", 4.0), leg_at("nike", "away", 10.0)]}
            b0, w0 = P.policy_check(fx.db, row_fresh, now_us, stakes_cents=[1000, 1000])
            assert b0 == [] and w0 == [], (b0, w0)

            # > 10s triggers soft warning (non-blocking)
            row_soft = {"legs": [leg_at("fortuna", "home", 3.0), leg_at("nike", "away", 12.5)]}
            b1, w1 = P.policy_check(fx.db, row_soft, now_us, stakes_cents=[1000, 1000])
            assert b1 == [], b1
            assert len(w1) == 1 and w1[0]["field"] == "policy_latency_soft_warn", w1
            assert w1[0]["threshold_sec"] == 10.0 and abs(w1[0]["age_sec"] - 12.5) < 0.05

            # > 15s triggers single hard warning (non-blocking), including via proof ages dict
            row_plain = {"legs": [LEG("fortuna", "home"), LEG("nike", "away")]}
            proof_ages = {"legs": [{"ordinal": 0, "confirmed_at": now_s - 2.0}, {"ordinal": 1, "confirmed_at": now_s - 16.5}]}
            b2, w2 = P.policy_check(fx.db, row_plain, now_us, stakes_cents=[1000, 1000], ages=proof_ages)
            assert b2 == [], b2
            assert len(w2) == 1 and w2[0]["field"] == "policy_latency_hard_warn", w2
            assert w2[0]["threshold_sec"] == 15.0 and abs(w2[0]["age_sec"] - 16.5) < 0.05

            # Already-accepted leg age is ignored during continuation
            row_cont = {"accepted": [0], "legs": [leg_at("fortuna", "home", 25.0), leg_at("nike", "away", 3.0)]}
            b3, w3 = P.policy_check(fx.db, row_cont, now_us, stakes_cents=[1000, 1000])
            assert b3 == [] and w3 == [], (b3, w3)

            # Explicit reaction_latency_sec parameter works too
            b4, w4 = P.policy_check(fx.db, row_plain, now_us, stakes_cents=[1000, 1000], reaction_latency_sec=11.0)
            assert b4 == [] and w4[0]["field"] == "policy_latency_soft_warn", (b4, w4)
            assert "simulácia" not in w4[0]["message"], w4

            # Passive catalog updated (150.34 s) MUST NOT poison fresh confirmed_at (2 s)
            row_mixed_ts = {
                "legs": [
                    {**LEG("fortuna", "home"), "confirmed_at": now_s - 2.0, "updated": now_s - 150.34},
                    {**LEG("nike", "away"), "confirmed_at": now_s - 3.0, "updated": now_s - 120.0},
                ]
            }
            b5, w5 = P.policy_check(fx.db, row_mixed_ts, now_us, stakes_cents=[1000, 1000])
            assert b5 == [] and w5 == [], (b5, w5)

            # Passive-only row without confirmed_at MUST NOT fire reaction-window latency warnings
            row_passive_only = {
                "legs": [
                    {**LEG("fortuna", "home"), "updated": now_s - 150.34},
                    {**LEG("nike", "away"), "updated": now_s - 40.0},
                ]
            }
            b6, w6 = P.policy_check(fx.db, row_passive_only, now_us, stakes_cents=[1000, 1000])
            assert b6 == [] and w6 == [], (b6, w6)

            # Live prod ep 4974/4959 regression: fresh confirmed_at (0.48s) + stale scanner_updated (526.75s)
            # and passive leg.updated (123.62s) MUST NOT trigger latency warning
            row_4974 = {
                "legs": [
                    {**LEG("fortuna", "home"), "updated": now_s - 123.62},
                    {**LEG("nike", "away"), "updated": now_s - 9.04},
                ]
            }
            ages_4974 = {
                "legs": [
                    {"ordinal": 0, "confirmed_at": now_s - 0.48, "quote_updated_at": now_s - 0.48, "scanner_updated": now_s - 526.75},
                    {"ordinal": 1, "confirmed_at": now_s - 0.14, "quote_updated_at": now_s - 0.14, "scanner_updated": now_s - 406.65},
                ]
            }
            b7, w7_4974 = P.policy_check(fx.db, row_4974, now_us, stakes_cents=[1000, 1000], ages=ages_4974)
            assert b7 == [] and w7_4974 == [], (b7, w7_4974)

    # Custom latency thresholds (and disabling via 0)
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp, daily_limit=99, latency_warn_soft_sec=6.0, latency_warn_hard_sec=12.0)
        with patch.dict(os.environ, env):
            row_7 = {"legs": [leg_at("fortuna", "home", 7.0), leg_at("nike", "away", 2.0)]}
            _, w7 = P.policy_check(fx.db, row_7, now_us, stakes_cents=[1000, 1000])
            assert w7[0]["field"] == "policy_latency_soft_warn" and w7[0]["threshold_sec"] == 6.0
            row_13 = {"legs": [leg_at("fortuna", "home", 13.0), leg_at("nike", "away", 2.0)]}
            _, w13 = P.policy_check(fx.db, row_13, now_us, stakes_cents=[1000, 1000])
            assert w13[0]["field"] == "policy_latency_hard_warn" and w13[0]["threshold_sec"] == 12.0

    # Legacy mode without SUREBET_OWNER_STAKE_FILE never warns or blocks even on Stake x Synottip + 20s age
    env_clean = {k: v for k, v in os.environ.items() if k != "SUREBET_OWNER_STAKE_FILE"}
    with patch.dict(os.environ, env_clean, clear=True):
        row_risky = {"legs": [leg_at("stake", "home", 20.0), leg_at("synottip", "away", 20.0)]}
        assert P.policy_check(fx.db, row_risky, now_us, stakes_cents=[1000, 1000]) == ([], [])


@with_databases
def test_daily_summary_backwards_compatible_defaults():
    fx, t0 = seeded(expected=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = owner_policy(tmp)
        path = Path(env["SUREBET_OWNER_STAKE_FILE"])
        before = path.read_text(encoding="utf-8")
        with patch.dict(os.environ, env):
            out = P.daily_summary(fx.db, {}, t0 + 10**7)
        pol = out["policy"]
        assert pol["stake"] == 25
        assert pol["double_no_storno_action"] == "warn"
        assert pol["blocked_pairs"] == []
        assert pol["pair_risk_overrides"] == {}
        assert pol["latency_warn_soft_sec"] == 10.0
        assert pol["latency_warn_hard_sec"] == 15.0
        assert path.read_text(encoding="utf-8") == before


def run():
    test_daily_summary()
    test_leg_and_total_eur()
    test_hours_overnight_and_two_only()
    test_daily_limit_turnover_spacing_midnight()
    test_currency_not_summed()
    test_same_bookmaker_direction()
    test_variant_filter_13_12_vs_20_5()
    test_legacy_no_owner_file_inactive()
    test_gate_regressions()
    test_midnight_continuation_no_double_count()
    test_risk_without_stakes_enforces_eur_and_daily_cap()
    test_concurrent_inflight_holds_enforce_daily_limits()
    test_same_direction_exposure_symmetry_and_external_fixture()
    test_pair_risk_controls_and_presets_in_policy_check()
    test_latency_cutoffs_in_policy_check_and_legacy_inactive()
    test_daily_summary_backwards_compatible_defaults()
    print("bettracker daily/policy: OK")


if __name__ == "__main__":
    run()
