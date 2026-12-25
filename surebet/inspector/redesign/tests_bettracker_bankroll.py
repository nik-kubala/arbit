"""Offline unit tests for BetTracker Pro Feature 2: Bankroll & True Drawdown Control Panel."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from surebet.inspector.redesign._test_sqlite import memory_db, with_databases
from . import bettracker_accounts as A
from . import bettracker_bankroll as B
from .bettracker_store import BetError

TZ = ZoneInfo("Europe/Bratislava")
US = 1_000_000


def local_us(y, m, d, hh=12, mm=0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp() * US)


DDL = """
CREATE TABLE control(id INTEGER PRIMARY KEY, stopped INTEGER NOT NULL, version INTEGER NOT NULL,
 restore_pending INTEGER NOT NULL) STRICT;
CREATE TABLE accounts(id TEXT PRIMARY KEY, book TEXT NOT NULL, alias TEXT NOT NULL,
 currency TEXT NOT NULL, scale INTEGER NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
 reconciled_us INTEGER) STRICT;
CREATE TABLE policies(account TEXT NOT NULL, rev INTEGER NOT NULL, effective_us INTEGER NOT NULL,
 rules TEXT NOT NULL, PRIMARY KEY(account, rev)) STRICT;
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
CREATE TABLE legacy_map(bet_id TEXT, ordinal INTEGER, ticket TEXT, status TEXT) STRICT;
"""


def _rules(**over):
    r = {
        "turnover_day": 500000, "turnover_week": 2000000, "stake_min": 100,
        "stake_max": 100000, "step": 100, "preferred_step": 500,
        "exposure_max": 500000, "budget_day": 50000, "budget_week": 150000,
        "cash_floor": 0, "reserve_buffer": 0, "op_bankroll_bp": 2000,
        "partial_loss_max": 20000, "odds_min": "1.01", "odds_max": "10",
        "max_balance_age_s": 86400, "min_roi_bp": 50, "health_weeks": 2,
        "health_action": "review", "profit_threshold": 5000,
        "payout_verified": True,
    }
    r.update(over)
    return r


class BankrollFx:
    def __init__(self, now_us=None):
        self.db = memory_db()
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DDL)
        self.db.execute("INSERT INTO control VALUES (1,0,0,0)")
        self.seq = 0
        self.now = now_us or local_us(2026, 12, 14, 12, 0)

    def account(self, aid, book="fortuna", cur="EUR", scale=2, reconciled_us=None, policy=None):
        self.db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,'active',1,?)",
            (aid, book, aid.upper(), cur, scale, reconciled_us if reconciled_us is not None else self.now),
        )
        if policy is not False:
            self.db.execute(
                "INSERT INTO policies VALUES (?,1,?,?)",
                (aid, self.now - 30 * 86400 * US, json.dumps(policy or _rules())),
            )

    def op(self, oid, snapshot, *, state="all_accepted", created_us=None, origin="scanner", closed_us=None):
        self.db.execute(
            "INSERT INTO operations VALUES (?,?,?,NULL,NULL,NULL,NULL,?,1,?,NULL,?,?)",
            (oid, origin, oid, state, created_us or self.now, json.dumps(snapshot), closed_us),
        )

    def ticket(self, tid, oid, aid, ordinal, *, planned_minor=5000, planned_odds="2.0",
               submission="accepted", result="open", native=None):
        nat = native or {"bookmaker": aid, "outcome": "home" if ordinal == 0 else "away"}
        self.db.execute(
            "INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,1)",
            (tid, oid, ordinal, aid, None, json.dumps(nat), planned_minor, planned_odds, submission, result),
        )

    def ev(self, kind, eff_us, account=None, ticket=None, op=None, data=None, entries=()):
        self.seq += 1
        s = self.seq
        self.db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,'owner',?,?,?,?,?,?,?,NULL)",
            (s, f"ev-{s}", f"req-{s}", 0, kind, op, ticket, account, eff_us, eff_us,
             json.dumps({"type": "account_statement", "reference": f"ref-{s}", "at_us": eff_us}),
             json.dumps(data or {})),
        )
        for idx, en in enumerate(entries):
            row = dict(kind=kind, cash=0, held=0, open_cost=0, turnover=0, settled_cost=0, pnl=0,
                       ticket=ticket, account=account)
            row.update(en)
            self.db.execute(
                "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (s, idx, row["account"], row["ticket"], row["kind"], row["cash"], row["held"],
                 row["open_cost"], row["turnover"], row["settled_cost"], row["pnl"]),
            )
        return s


@with_databases
def test_withdrawals_deposits_transfers_never_cause_drawdown():
    now = local_us(2026, 12, 14, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna")
    fx.account("a2", "nike")
    t0 = local_us(2026, 12, 1, 10, 0)

    # Opening 1000 EUR on a1
    fx.ev("cash", t0, account="a1", data={"kind": "opening", "amount_minor": 100000},
          entries=[{"kind": "cash", "cash": 100000}])
    # Winning bet +200 EUR -> peak betting equity = +200 EUR, running capital = 1200 EUR
    fx.ev("credit", t0 + 3600 * US, account="a1", data={"cost_minor": 20000, "gross_minor": 40000, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": 20000, "settled_cost": 20000, "pnl": 20000}])
    # Huge owner withdrawal -900 EUR! MUST NOT create drawdown or look like loss!
    fx.ev("cash", t0 + 7200 * US, account="a1", data={"kind": "withdrawal", "amount_minor": 90000},
          entries=[{"kind": "cash", "cash": -90000}])
    # Deposit +300 EUR on a2 + transfer -100 EUR on a1 -> +100 EUR on a2 (net transfer 0)
    fx.ev("cash", t0 + 10800 * US, account="a2", data={"kind": "deposit", "amount_minor": 30000},
          entries=[{"kind": "cash", "cash": 30000}])
    fx.ev("transfer", t0 + 14400 * US, account="a1", data={"kind": "transfer"},
          entries=[{"kind": "transfer", "account": "a1", "cash": -10000},
                   {"kind": "transfer", "account": "a2", "cash": 10000}])

    panel = B.bankroll_panel(fx.db, {}, now)
    eur = panel["by_currency"][0]
    assert eur["currency"] == "EUR"
    assert eur["opening_minor"] == 100000
    assert eur["deposits_minor"] == 30000
    assert eur["withdrawals_minor"] == 90000
    assert eur["transfers_minor"] == 0
    assert eur["net_cashflows_minor"] == 40000
    assert eur["realized_betting_pnl_minor"] == 20000
    assert eur["capital_minor"] == 60000
    assert eur["betting_equity_minor"] == 20000
    assert eur["peak_betting_equity_minor"] == 20000
    assert eur["current_drawdown_minor"] == 0
    assert eur["current_drawdown_bps"] == 0
    assert eur["current_drawdown_pct"] == "0.00"
    assert eur["max_drawdown_minor"] == 0
    assert eur["max_drawdown_bps"] == 0
    assert eur["max_drawdown_pct"] == "0.00"
    # Conservation identity
    assert eur["available_minor"] + eur["locked_open_bets_minor"] == eur["capital_minor"]
    assert eur["capital_minor"] == eur["net_cashflows_minor"] + eur["realized_betting_pnl_minor"] - eur["reopen_debits_minor"]

    # Now a real betting loss of -150 EUR (from active capital 600 EUR -> drawdown 150 EUR = 2500 bps = 25.00%)
    t_loss = t0 + 18000 * US
    fx.ev("credit", t_loss, account="a1", data={"cost_minor": 15000, "gross_minor": 0, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": -15000, "settled_cost": 15000, "pnl": -15000}])
    # Followed by partial recovery +50 EUR -> current drawdown = 100 EUR, max drawdown stays 150 EUR
    t_rec = t0 + 21600 * US
    fx.ev("credit", t_rec, account="a2", data={"cost_minor": 5000, "gross_minor": 10000, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": 5000, "settled_cost": 5000, "pnl": 5000}])

    panel2 = B.bankroll_panel(fx.db, {}, now)
    eur2 = panel2["by_currency"][0]
    assert eur2["betting_equity_minor"] == 10000
    assert eur2["peak_betting_equity_minor"] == 20000
    assert eur2["current_drawdown_minor"] == 10000
    assert eur2["current_drawdown_bps"] == 1667  # 10000 / 60000 * 10000 = 1666.67 -> 1667
    assert eur2["current_drawdown_pct"] == "16.67"
    assert eur2["max_drawdown_minor"] == 15000
    assert eur2["max_drawdown_bps"] == 2500  # 15000 / 60000 * 10000 = 2500
    assert eur2["max_drawdown_pct"] == "25.00"
    assert eur2["max_drawdown_trough_us"] == t_loss
    assert len(eur2["equity_curve"]) == 3  # Only betting events, NOT cashflows!


@with_databases
def test_profit_limit_risk_separated_and_preserves_rule():
    now = local_us(2026, 12, 14, 12, 0)
    prev_thu = local_us(2026, 12, 10, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna", policy=_rules(profit_threshold=5000, health_weeks=2, health_action="review"))
    fx.ev("cash", local_us(2026, 12, 1, 9, 0), account="a1",
          data={"kind": "opening", "amount_minor": 50000}, entries=[{"kind": "cash", "cash": 50000}])
    # +60 EUR profit in previous completed week triggers profit_limit_risk (NOT a drawdown!)
    fx.ev("credit", prev_thu, account="a1", data={"cost_minor": 10000, "gross_minor": 16000, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": 6000, "settled_cost": 10000, "pnl": 6000}])

    accs = A.accounts(fx.db, now)
    h = accs[0]["health"]
    assert h["triggered"] is True
    assert h["needs_review"] is True
    assert h["alert_kind"] == "profit_limit_risk"
    assert "gubbing" in h["semantic_label"].lower() or "zisku" in h["semantic_label"].lower()
    assert h["profit_threshold_minor"] == 5000
    assert h["health_weeks"] == 2

    panel = B.bankroll_panel(fx.db, {}, now)
    assert panel["by_currency"][0]["current_drawdown_minor"] == 0
    plr = panel["profit_limit_risk"][0]
    assert plr["alert_kind"] == "profit_limit_risk"
    assert plr["triggered"] is True
    assert plr["profit_threshold_minor"] == 5000


@with_databases
def test_exposure_concentration_and_unlock_schedule():
    now = local_us(2026, 12, 14, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna")
    fx.account("a2", "nike")
    fx.account("a3", "tipos")
    for aid, amt in (("a1", 50000), ("a2", 50000), ("a3", 20000)):
        fx.ev("cash", now - 86400 * US, account=aid,
              data={"kind": "opening", "amount_minor": amt}, entries=[{"kind": "cash", "cash": amt}])

    # Op 1: balanced 2-leg arb starting in 1 hour (4760 @ 2.20 vs 5236 @ 2.00)
    # Normal worst = +476 (loss 0), single-leg void worst = -5236 (void loss = 5236)
    t_1h = (now // US) + 3600
    fx.op("op1", {"event_id": "ev-match-1", "sport": "football", "home": "Slovan", "away": "Zilina",
                  "start": t_1h, "legs": [{"outcome": "home"}, {"outcome": "away"}]})
    fx.ticket("t1", "op1", "a1", 0, planned_minor=4760, planned_odds="2.2")
    fx.ticket("t2", "op1", "a2", 1, planned_minor=5236, planned_odds="2.0")
    fx.ev("accept", now - 600 * US, account="a1", ticket="t1", op="op1",
          data={"external_id": "e1", "accepted_minor": 4760, "accepted_odds": "2.2", "accepted_us": now - 600 * US},
          entries=[{"kind": "accept", "cash": -4760, "open_cost": 4760, "turnover": 4760}])
    fx.ev("accept", now - 500 * US, account="a2", ticket="t2", op="op1",
          data={"external_id": "e2", "accepted_minor": 5236, "accepted_odds": "2.0", "accepted_us": now - 500 * US},
          entries=[{"kind": "accept", "cash": -5236, "open_cost": 5236, "turnover": 5236}])

    # Op 2: 1 accepted leg + 1 bounded unknown ticket (R17 452fcd5 parity), starting in 48 hours
    t_48h = (now // US) + 48 * 3600
    fx.op("op2", {"event_id": "ev-match-2", "sport": "tennis", "home": "A", "away": "B",
                  "start": t_48h, "legs": [{"outcome": "home"}, {"outcome": "away"}]},
          state="submission_unknown")
    fx.ticket("t3", "op2", "a1", 0, planned_minor=3000, planned_odds="2.1")
    fx.ticket("t4", "op2", "a3", 1, planned_minor=3500, planned_odds="1.9", submission="unknown", result="none")
    fx.ev("accept", now - 300 * US, account="a1", ticket="t3", op="op2",
          data={"external_id": "e3", "accepted_minor": 3000, "accepted_odds": "2.1", "accepted_us": now - 300 * US},
          entries=[{"kind": "accept", "cash": -3000, "open_cost": 3000, "turnover": 3000}])
    fx.ev("unknown", now - 200 * US, account="a3", ticket="t4", op="op2",
          data={"reason": "timeout", "upper_minor": 3500, "attempted_minor": 3500},
          entries=[{"kind": "unknown", "held": 3500}])

    panel = B.bankroll_panel(fx.db, {}, now)
    eur = panel["by_currency"][0]
    assert eur["exposure_bounded"] is True
    assert eur["locked_open_bets_minor"] == 4760 + 5236 + 3000 + 3500
    assert eur["available_minor"] == eur["capital_minor"] - eur["locked_open_bets_minor"]
    # Op1 worst=5236 (void), Op2 worst=max(normal=3000, void_with_bounded_unk=3500)=3500 -> total 8736
    assert eur["worst_case_open_exposure_minor"] == 5236 + 3500, eur
    assert eur["remaining_loss_budget_day_minor"] is not None

    # Bookmaker concentration shares sum to ~10000 bps
    bks = {b["book"]: b for b in panel["bookmaker_concentration"]}
    assert set(bks) == {"fortuna", "nike", "tipos"}
    assert abs(sum(b["share_bps"] for b in bks.values()) - 10000) <= 2

    # Match concentration has both matches
    matches = {m["match_key"]: m for m in panel["match_concentration"]}
    assert "event:ev-match-1" in matches and matches["event:ev-match-1"]["locked_minor"] == 9996
    assert "event:ev-match-2" in matches and matches["event:ev-match-2"]["worst_case_loss_minor"] == 3500

    # Unlock schedule separates 1h (within_2h) and 48h (within_72h)
    sched = {u["window"]: u for u in panel["unlock_schedule"]}
    assert sched["within_2h"]["locked_minor"] == 9996 and sched["within_2h"]["ticket_count"] == 2
    assert sched["within_72h"]["locked_minor"] == 6500 and sched["within_72h"]["ticket_count"] == 2

    # Adding an unbounded unknown ticket marks exposure_bounded=False & worst_case=None
    fx.op("op3", {"event_id": "ev-match-3", "sport": "hockey", "home": "X", "away": "Y"},
          state="submission_unknown")
    fx.ticket("t5", "op3", "a2", 0, planned_minor=2000, planned_odds="2.0", submission="unknown", result="none")
    fx.ev("unknown", now - 100 * US, account="a2", ticket="t5", op="op3",
          data={"reason": "crash"}, entries=[{"kind": "unknown", "held": 2000}])
    panel_unb = B.bankroll_panel(fx.db, {}, now)
    eur_unb = panel_unb["by_currency"][0]
    assert eur_unb["exposure_bounded"] is False
    assert eur_unb["worst_case_open_exposure_minor"] is None
    assert eur_unb["known_open_exposure_floor_minor"] >= 8736


@with_databases
def test_pinned_as_of_seq_and_invalid_filters():
    now = local_us(2026, 12, 14, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna")
    s1 = fx.ev("cash", now - 7200 * US, account="a1",
               data={"kind": "opening", "amount_minor": 10000}, entries=[{"kind": "cash", "cash": 10000}])
    fx.ev("credit", now - 3600 * US, account="a1", data={"cost_minor": 2000},
          entries=[{"kind": "credit", "cash": -2000, "settled_cost": 2000, "pnl": -2000}])

    pinned = B.bankroll_panel(fx.db, {"as_of_seq": s1}, now)
    assert pinned["by_currency"][0]["realized_betting_pnl_minor"] == 0
    assert pinned["by_currency"][0]["current_drawdown_minor"] == 0

    latest = B.bankroll_panel(fx.db, {}, now)
    assert latest["by_currency"][0]["current_drawdown_minor"] == 2000

    for bad in ({"unknown_key": "1"}, {"from": "2026-12-15", "to": "2026-12-10"}):
        try:
            B.bankroll_panel(fx.db, bad, now)
            raise AssertionError(f"Expected BetError for {bad}")
        except BetError as exc:
            assert exc.status == 400


@with_databases
def test_windowed_to_only_and_from_to_consistency():
    now = local_us(2025, 12, 18, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna")
    fx.ev("cash", local_us(2025, 12, 14, 10, 0), account="a1",
          data={"kind": "opening", "amount_minor": 10000}, entries=[{"kind": "cash", "cash": 10000}])
    # Day 1 settled win +500
    fx.ev("credit", local_us(2025, 12, 15, 12, 0), account="a1",
          data={"cost_minor": 1000, "gross_minor": 1500, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": 500, "settled_cost": 1000, "pnl": 500}])
    # Day 3 settled loss -2000
    fx.ev("credit", local_us(2025, 12, 17, 12, 0), account="a1",
          data={"cost_minor": 2000, "gross_minor": 0, "fee_minor": 0},
          entries=[{"kind": "credit", "cash": -2000, "settled_cost": 2000, "pnl": -2000}])

    # to-only filter must exclude Day 3 loss from betting_equity_minor, peak, drawdown, and curve
    to_only = B.bankroll_panel(fx.db, {"to": "2025-12-16"}, now)["by_currency"][0]
    assert to_only["betting_equity_minor"] == 500, to_only
    assert to_only["peak_betting_equity_minor"] == 500, to_only
    assert to_only["current_drawdown_minor"] == 0, to_only
    assert to_only["max_drawdown_minor"] == 0, to_only
    assert to_only["equity_curve"][-1]["betting_equity_minor"] == 500

    # from-only filter starts fresh from 0 on Day 2 -> only Day 3 loss (-2000) in window
    from_only = B.bankroll_panel(fx.db, {"from": "2025-12-16"}, now)["by_currency"][0]
    assert from_only["betting_equity_minor"] == -2000, from_only
    assert from_only["peak_betting_equity_minor"] == 0, from_only
    assert from_only["current_drawdown_minor"] == 2000, from_only

    # Unfiltered returns full history equity (-1500) and drawdown from +500 peak (2000)
    full = B.bankroll_panel(fx.db, {}, now)["by_currency"][0]
    assert full["betting_equity_minor"] == -1500, full
    assert full["peak_betting_equity_minor"] == 500, full
    assert full["current_drawdown_minor"] == 2000, full


@with_databases
def test_start_to_us_rejects_non_finite_values():
    """P2-1 regression: non-finite start timestamps return None instead of crashing."""
    for bad in (float("inf"), float("-inf"), float("nan"), "inf", "-inf", "nan", "NaN", "Infinity"):
        assert B._start_to_us(bad) is None, bad
    now = local_us(2026, 12, 14, 12, 0)
    fx = BankrollFx(now)
    fx.account("a1", "fortuna")
    fx.ev("cash", now - 3600 * US, account="a1",
          data={"kind": "opening", "amount_minor": 10000}, entries=[{"kind": "cash", "cash": 10000}])
    fx.op("op-inf", {"event_id": "ev-inf", "sport": "football", "home": "A", "away": "B", "start": "inf"})
    fx.ticket("t-inf", "op-inf", "a1", 0, planned_minor=1000, planned_odds="2.0",
              native={"outcome": "home", "native_start": "nan"})
    fx.ev("accept", now - 100 * US, account="a1", ticket="t-inf", op="op-inf",
          data={"external_id": "e-inf", "accepted_minor": 1000, "accepted_odds": "2.0", "accepted_us": now - 100 * US},
          entries=[{"kind": "accept", "cash": -1000, "open_cost": 1000, "turnover": 1000}])
    panel = B.bankroll_panel(fx.db, {}, now)
    assert any(u["window"] == "unscheduled" for u in panel["unlock_schedule"])


def run():
    test_withdrawals_deposits_transfers_never_cause_drawdown()
    test_profit_limit_risk_separated_and_preserves_rule()
    test_exposure_concentration_and_unlock_schedule()
    test_pinned_as_of_seq_and_invalid_filters()
    test_windowed_to_only_and_from_to_consistency()
    test_start_to_us_rejects_non_finite_values()
    print("tests_bettracker_bankroll OK")


if __name__ == "__main__":
    run()
