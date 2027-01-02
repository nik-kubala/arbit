#!/usr/bin/env python3
"""Adversarial exact-integer / Fraction state-machine verifier for BetTracker
Financial Ledger Invariants (Domain 4).

Directly imports and attacks the REAL SQLite/Python BetTracker implementation:
  - surebet.inspector.redesign.bettracker_accounts
  - surebet.inspector.redesign.bettracker_receipts
  - surebet.inspector.redesign.bettracker_policy
  - surebet.inspector.redesign.bettracker_guided
  - surebet.inspector.redesign.bettracker_journal
  - surebet.inspector.redesign.bettracker_recovery
  - surebet.inspector.redesign.bettracker_reports
  - surebet.inspector.redesign.bettracker_schema
  - surebet.inspector.redesign.bettracker_store  (Ledger v2 + BetStore v1)
  - surebet.inspector.bettracker                (Coordinator)

Strictly offline & local. Zero network calls, zero production paths touched.
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
import tempfile
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.inspector import tests_betproof as feed
from surebet.inspector.bettracker import Coordinator
from surebet.inspector.bettracker_test_server import _guard
from surebet.inspector.redesign import bettracker_accounts as A
from surebet.inspector.redesign import bettracker_guided as G
from surebet.inspector.redesign import bettracker_journal as J
from surebet.inspector.redesign import bettracker_policy as P
from surebet.inspector.redesign import bettracker_receipts as R
from surebet.inspector.redesign import bettracker_reports as REP
from surebet.inspector.redesign import bettracker_views as V
from surebet.inspector.redesign.bettracker_schema import migrate
from surebet.inspector.redesign.bettracker_store import (
    BOOK_KEYS,
    BetError,
    BetStore,
    Ledger,
    _cents,
)
from surebet.inspector.redesign.tests_bettracker import _ROWS, _payload, _resolve
from surebet.inspector.tests_bettracker_flow import Flow
from surebet.inspector.tests_bettracker_v2 import configure, request

TZ = ZoneInfo("Europe/Bratislava")
T0 = int(datetime(2026, 12, 15, 9, 0, tzinfo=TZ).timestamp() * 1_000_000)


def _tmp_dir():
    """Return TemporaryDirectory avoiding macOS /var -> /private/var symlink rejection."""
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base)


def _ev(ref: str, typ: str = "account_history", at_us: int = T0) -> dict:
    return {"type": typ, "reference": ref, "at_us": at_us}


def _db_fingerprint(db: sqlite3.Connection) -> tuple:
    """Snapshot of all financial & state tables to prove strict no-op on replay/conflict."""
    tables = ("accounts", "operations", "tickets", "holds", "attempts", "events", "entries", "payments", "reviews")
    return tuple(
        tuple(tuple(r) for r in db.execute(f"SELECT * FROM {t}").fetchall())
        for t in tables
    )


def _assert_v2_conservation(db: sqlite3.Connection, acc_ids: list[str], now_us: int, label: str, *, settled_legacy: bool = False) -> None:
    """Exact Fraction + integer conservation, stake split, hold sync, and report parity."""
    J.verify(db)
    for acc in acc_ids:
        raw = dict(db.execute(
            "SELECT COALESCE(SUM(cash),0) cash, COALESCE(SUM(held),0) held,"
            " COALESCE(SUM(open_cost),0) open_cost, COALESCE(SUM(turnover),0) turnover,"
            " COALESCE(SUM(settled_cost),0) settled_cost, COALESCE(SUM(pnl),0) pnl"
            " FROM entries WHERE account=?", (acc,),
        ).fetchone())
        eff = A._sums(db, acc)
        for col in ("cash", "held", "open_cost", "turnover", "settled_cost", "pnl"):
            if raw[col] != eff[col]:
                raise AssertionError(f"[{label}] raw!=eff {col}: {raw[col]} != {eff[col]}")

        cash_flows = db.execute(
            "SELECT COALESCE(SUM(x.cash),0) FROM entries x JOIN events e ON e.seq=x.seq"
            " WHERE x.account=? AND x.kind IN ('cash','adjust','legacy_opening')"
            " AND e.reverses IS NULL AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq)",
            (acc,),
        ).fetchone()[0]
        reopen_debits = db.execute(
            "SELECT COALESCE(SUM(-x.cash),0) FROM entries x JOIN events e ON e.seq=x.seq"
            " WHERE x.account=? AND x.kind='reopen_debit'"
            " AND e.reverses IS NULL AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq)",
            (acc,),
        ).fetchone()[0]

        available = raw["cash"] - raw["held"]
        if not settled_legacy:
            lhs = Fraction(available + raw["held"] + raw["open_cost"], 100)
            rhs = Fraction(cash_flows + raw["pnl"] - reopen_debits, 100)
            if lhs != rhs:
                raise AssertionError(
                    f"[{label}] CAPITAL CONSERVATION BROKEN acc={acc}: {lhs} != {rhs} raw={raw} cf={cash_flows} rd={reopen_debits}"
                )
            if raw["open_cost"] + raw["settled_cost"] != raw["turnover"]:
                raise AssertionError(
                    f"[{label}] STAKE CONSERVATION BROKEN acc={acc}: open={raw['open_cost']} settled={raw['settled_cost']} turnover={raw['turnover']}"
                )

        holds_sum = db.execute(
            "SELECT COALESCE(SUM(h.amount),0) FROM holds h JOIN tickets t ON t.id=h.ticket WHERE t.account=?",
            (acc,),
        ).fetchone()[0]
        if raw["held"] != holds_sum or raw["held"] < 0:
            raise AssertionError(f"[{label}] HOLD SYNC BROKEN acc={acc}: entries={raw['held']} holds={holds_sum}")

        for t in db.execute("SELECT * FROM tickets WHERE account=?", (acc,)).fetchall():
            t = dict(t)
            ts = dict(db.execute(
                "SELECT COALESCE(SUM(held),0) h, COALESCE(SUM(open_cost),0) o,"
                " COALESCE(SUM(turnover),0) t, COALESCE(SUM(settled_cost),0) s, COALESCE(SUM(pnl),0) p"
                " FROM entries WHERE ticket=?", (t["id"],),
            ).fetchone())
            hrow = db.execute("SELECT amount FROM holds WHERE ticket=?", (t["id"],)).fetchone()
            hamt = hrow["amount"] if hrow else 0
            if ts["h"] != hamt or ts["h"] < 0:
                raise AssertionError(f"[{label}] ticket hold mismatch {t['id']}: {ts['h']} != {hamt}")
            if t["submission"] == "accepted":
                if ts["h"] != 0:
                    raise AssertionError(f"[{label}] accepted ticket retains hold: {ts['h']}")
                decs = R.effective_decisions(db, t["id"])
                pending = sum(d["cost_minor"] for d in decs if not d["credited"])
                open_minor = ts["o"] - pending
                if not settled_legacy:
                    if open_minor < 0 or pending < 0 or ts["s"] < 0:
                        raise AssertionError(f"[{label}] negative ticket split: open={open_minor} pend={pending} settled={ts['s']}")
                    if open_minor + pending + ts["s"] != t["accepted_minor"]:
                        raise AssertionError(
                            f"[{label}] ticket split mismatch: {open_minor}+{pending}+{ts['s']} != {t['accepted_minor']}"
                        )
            elif t["submission"] in ("rejected", "not_submitted"):
                if ts["h"] != 0 or ts["o"] != 0 or ts["t"] != 0:
                    raise AssertionError(f"[{label}] rejected/not_submitted leaked balances: {ts}")


class VerifierStats:
    def __init__(self):
        self.sequences = 0
        self.transitions = 0
        self.assertions = 0
        self.suites: dict[str, dict] = {}
        self.divergences: list[dict] = []

    def record_suite(self, name: str, sequences: int, transitions: int, assertions: int) -> None:
        self.sequences += sequences
        self.transitions += transitions
        self.assertions += assertions
        self.suites[name] = {
            "sequences": sequences,
            "transitions": transitions,
            "assertions": assertions,
            "status": "PASS",
        }


# --------------------------------------------------------------------------- #
# Suite 1: Randomized Multi-Step V2 Ledger Conservation, Reopen & Correct Fuzz
# --------------------------------------------------------------------------- #

def suite_1_v2_conservation_fuzz(stats: VerifierStats) -> None:
    from surebet.execution.pilot_ledger import PilotLedgerBridge

    rng = random.Random(20261215)
    n_seqs = 100
    n_trans = 0
    n_checks = 0
    stakes_pool = [1, 413, 777, 1000, 1337, 1800, 2501, 4760]
    covered = set()

    for seed in range(n_seqs):
        with _tmp_dir() as tmp:
            db_path = Path(tmp) / f"fuzz_{seed}.db"
            now = [T0]
            migrate(None, db_path, now=now[0])
            led = Ledger(db_path, now=lambda: now[0])
            bridge = PilotLedgerBridge(led)
            try:
                def av(aid: str) -> int:
                    return next(a["version"] for a in led.read("overview")["accounts"] if a["id"] == aid)

                def ov(oid: str) -> dict:
                    return led.read("operations", {"id": oid})["items"][0]

                acc = led.apply("owner", request("account", dict(book="fortuna", alias="F1", currency="EUR", scale=2)))["detail"]["account"]
                led.apply("owner", request("cash", dict(account=acc, kind="opening", amount_minor=100000, effective_us=now[0], evidence=_ev("open-0", at_us=now[0])), accounts={acc: av(acc)}))
                n_trans += 2

                ops: list[str] = []
                ref_i = 0
                for step_i in range(40):
                    now[0] += 1000
                    ref_i += 1
                    choice = rng.choice([
                        "deposit", "withdraw", "reconcile_adjust",
                        "ext_accept", "ext_unknown", "decision", "decision",
                        "credit", "credit", "reopen", "reopen", "correct", "correct", "close",
                    ])
                    try:
                        if choice == "deposit":
                            c = request("cash", dict(account=acc, kind="deposit", amount_minor=rng.choice(stakes_pool), effective_us=now[0], evidence=_ev(f"dep-{ref_i}", at_us=now[0])), accounts={acc: av(acc)})
                            led.apply("owner", c)
                            # Idempotent replay on every deposit
                            assert led.apply("owner", c)["duplicate"] is True
                            n_trans += 2
                        elif choice == "withdraw":
                            led.apply("owner", request("cash", dict(account=acc, kind="withdrawal", amount_minor=rng.choice([100, 413, 1500]), effective_us=now[0], evidence=_ev(f"wd-{ref_i}", at_us=now[0])), accounts={acc: av(acc)}))
                            n_trans += 1
                        elif choice == "reconcile_adjust":
                            cash_now = next(a["cash"] for a in led.read("overview")["accounts"] if a["id"] == acc)
                            diff = rng.choice([-317, 413])
                            rec = led.apply("owner", request("reconcile", dict(account=acc, statement_minor=cash_now + diff, observed_us=now[0], evidence=_ev(f"st-{ref_i}", "account_statement", now[0]), reason="check"), accounts={acc: av(acc)}))["detail"]
                            n_trans += 1
                            rev_id = rec.get("review")
                            if rev_id:
                                adj_data = dict(account=acc, difference_minor=diff, review=rev_id, reason="adj", evidence=_ev(f"adj-{ref_i}", "account_statement", now[0]))
                                led.apply("owner", request("adjust", adj_data, accounts={acc: av(acc)}))
                                n_trans += 1
                                # Document-level idempotent replay of adjust (new request_id!)
                                dup_adj = led.apply("owner", request("adjust", adj_data, accounts={acc: av(acc)}))
                                assert dup_adj["detail"].get("duplicate") is True
                                n_trans += 1
                        elif choice == "ext_accept":
                            stake = rng.choice(stakes_pool)
                            r = led.apply("owner", request("record_external", dict(
                                account=acc,
                                snapshot=dict(sport="football", home="H", away="A", canonical_market="1x2", event_id=f"ev-{ref_i}"),
                                native=dict(bookmaker="FortunaSK", outcome="home", description="Home", source="prematch", fixture=f"fx-{ref_i}", market_id=f"m-{ref_i}", selection_id=f"s-{ref_i}", trace=f"prematch|m-{ref_i}|s-{ref_i}"),
                                submission="accepted",
                                details=dict(external_id=f"EXT-{ref_i}", accepted_minor=stake, accepted_odds="2.13", accepted_us=now[0], evidence=_ev(f"acc-{ref_i}", at_us=now[0])),
                            ), accounts={acc: av(acc)}))
                            ops.append(r["detail"]["op"])
                            n_trans += 1
                        elif choice == "ext_unknown":
                            upper = rng.choice([1000, 2000, 413])
                            r = led.apply("owner", request("record_external", dict(
                                account=acc,
                                snapshot=dict(sport="football", home="H", away="A", canonical_market="1x2", event_id=f"ev-{ref_i}"),
                                native=dict(bookmaker="FortunaSK", outcome="home", description="Home", source="prematch", fixture=f"fx-{ref_i}", market_id=f"m-{ref_i}", selection_id=f"s-{ref_i}", trace=f"prematch|m-{ref_i}|s-{ref_i}"),
                                submission="unknown",
                                details=dict(reason="timeout", effective_us=now[0], upper_minor=upper, evidence=_ev(f"unk-{ref_i}", "operator_attestation", now[0])),
                            ), accounts={acc: av(acc)}))
                            op_id = r["detail"]["op"]
                            ops.append(op_id)
                            n_trans += 1
                            o = ov(op_id); t = o["tickets"][0]
                            roll = rng.random()
                            if roll < 0.55:
                                # Partial or full fill
                                fill = rng.choice([upper, max(1, upper - 113), upper + 200])
                                led.apply("owner", request("accept", dict(op=op_id, ticket=t["id"], external_id=f"EXTU-{ref_i}", accepted_minor=fill, accepted_odds="2.05", accepted_us=now[0], evidence=_ev(f"accu-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                n_trans += 1
                            elif roll < 0.85:
                                led.apply("owner", request("reject", dict(op=op_id, ticket=t["id"], reason="refused", effective_us=now[0], evidence=_ev(f"reju-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                n_trans += 1
                            else:
                                led.apply("owner", request("not_submitted", dict(op=op_id, ticket=t["id"], reason="closed", effective_us=now[0], evidence=_ev(f"nsu-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                n_trans += 1
                        elif choice == "decision" and ops:
                            op_id = rng.choice(ops)
                            o = ov(op_id); t = o["tickets"][0]
                            if o["closed_us"] is None and t["submission"] == "accepted" and t["open_minor"] > 0:
                                part = rng.choice([t["open_minor"], max(1, t["open_minor"] // 2)])
                                res = rng.choice(["won", "lost", "void", "refunded", "cancelled", "cash_out"])
                                typ = "operator_attestation" if rng.random() < 0.18 else "account_history"
                                led.apply("owner", request("decision", dict(op=op_id, ticket=t["id"], result=res, decided_us=now[0], cost_minor=part, evidence=_ev(f"dec-{ref_i}", typ, now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                n_trans += 1
                        elif choice == "credit" and ops:
                            op_id = rng.choice(ops)
                            o = ov(op_id); t = o["tickets"][0]
                            uncred = [d for d in t["decisions"] if not d["credited"]]
                            if o["closed_us"] is None and uncred:
                                d = rng.choice(uncred)
                                cost = d["cost_minor"]
                                gross = (cost * 2 + 17) if d["result"] == "won" else (cost if d["result"] in ("void", "refunded", "cancelled") else max(0, cost - 50))
                                fee = rng.choice([0, min(37, gross)])
                                c = request("credit", dict(op=op_id, ticket=t["id"], decision_seq=d["seq"], cost_minor=cost, gross_minor=gross, fee_minor=fee, credited_us=now[0], evidence=_ev(f"cred-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)})
                                led.apply("owner", c)
                                assert led.apply("owner", c)["duplicate"] is True
                                n_trans += 2
                        elif choice == "reopen" and ops:
                            op_id = rng.choice(ops)
                            o = ov(op_id); t = o["tickets"][0]
                            cred_decs = [d for d in t["decisions"] if d["credited"]]
                            if cred_decs:
                                d = rng.choice(cred_decs)
                                cseq = d["credit_seq"]
                                with led.locked() as db:
                                    cev = dict(db.execute("SELECT kind, data FROM events WHERE seq=?", (cseq,)).fetchone())
                                cdata = json.loads(cev["data"])
                                net = 0 if cev["kind"] == "decision" else (cdata["gross_minor"] - cdata["fee_minor"])
                                debit = net if rng.random() < 0.72 else (net // 2 if net > 0 else 50)
                                new_res = rng.choice(["won", "lost", "void", "refunded"])
                                led.apply("owner", request("decision", dict(op=op_id, ticket=t["id"], result=new_res, decided_us=now[0], cost_minor=d["cost_minor"], reopens_seq=cseq, debited_us=now[0], debit_minor=debit, evidence=_ev(f"reop-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                n_trans += 1
                        elif choice == "correct" and ops:
                            op_id = rng.choice(ops)
                            o = ov(op_id); t = o["tickets"][0]
                            with led.locked() as db:
                                evs = [dict(r) for r in db.execute(
                                    "SELECT * FROM events WHERE ticket=? AND reverses IS NULL AND kind IN ('accept','record_external','decision','credit','unknown','reject')"
                                    " AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=events.seq)", (t["id"],),
                                ).fetchall()]
                            if evs:
                                target = rng.choice(evs)
                                td = json.loads(target["data"])
                                repl = None
                                if (target["kind"] == "accept" or (target["kind"] == "record_external" and td.get("submission") == "accepted")) and t["submission"] == "accepted":
                                    repl = dict(external_id=td["external_id"], accepted_minor=td["accepted_minor"], accepted_odds="2.25", accepted_us=td["accepted_us"])
                                elif target["kind"] == "credit":
                                    repl = dict(decision_seq=td["decision_seq"], cost_minor=td["cost_minor"], gross_minor=td["gross_minor"] + 13, fee_minor=td["fee_minor"], credited_us=td["credited_us"])
                                elif target["kind"] == "decision":
                                    repl = dict(result=td["result"], decided_us=td["decided_us"], cost_minor=td["cost_minor"])
                                    if td.get("reopens_seq"):
                                        with led.locked() as db:
                                            cev = dict(db.execute("SELECT kind, data FROM events WHERE seq=?", (td["reopens_seq"],)).fetchone())
                                        cdata = json.loads(cev["data"])
                                        net = 0 if cev["kind"] == "decision" else (cdata["gross_minor"] - cdata["fee_minor"])
                                        repl.update(reopens_seq=td["reopens_seq"], debited_us=td["debited_us"], debit_minor=net)
                                if repl is not None:
                                    led.apply("owner", request("correct", dict(target_seq=target["seq"], reason="fix", replacement=repl, evidence=_ev(f"corr-{ref_i}", at_us=now[0])), op=o["version"], ticket=t["version"], accounts={acc: av(acc)}))
                                    n_trans += 1
                        elif choice == "close" and ops:
                            op_id = rng.choice(ops)
                            o = ov(op_id)
                            if "close" in o["allowed_actions"]:
                                led.apply("owner", request("close", dict(op=op_id), op=o["version"]))
                                n_trans += 1
                    except BetError as exc:
                        if exc.code == "unavailable":
                            raise AssertionError(f"503 unavailable in seed={seed} step={step_i} {choice}: {exc} cause={exc.__cause__!r}")
                    with led.locked() as db:
                        _assert_v2_conservation(db, [acc], now[0], f"S1:seed={seed}:step={step_i}:{choice}")
                        n_checks += 1
                        # TicketSplit: compare the bridge with the canonical per-operation
                        # view after each step, including corrections and reopened credits.
                        expected = []
                        for op_id in ops:
                            for t in V.tickets(db, op_id):
                                accepted = t["submission"] == "accepted"
                                if accepted and 0 < t["open_minor"] < t["accepted_minor"]:
                                    covered.add("partial_pending" if t["pending_cost_minor"] else "partial_settled")
                                if accepted and not t["open_minor"] and t["pending_cost_minor"]:
                                    covered.add("pending_only")
                                if (t["result"] == "open" or t["hold_kind"] or t["submission"] == "unknown"
                                        or (accepted and t["open_minor"] > 0)):
                                    expected.append((t["id"], t["result"], t["open_minor"] if accepted else None,
                                                     t["open_minor"] + t["pending_cost_minor"], t["hold_kind"]))
                        actual = [(r["ticket_id"], r["result"], r["open_minor"], r["open_cost_cents"], r["hold_kind"])
                                  for r in bridge.open_positions(["FortunaSK"])]
                        if actual != sorted(expected):
                            raise AssertionError(f"pilot position mismatch seed={seed} step={step_i} action={choice}")
                        n_checks += 1
                # Final report parity check for each lifecycle
                with led.locked() as db:
                    rep = REP.report(db, {"period": "day", "from": "2026-12-15", "to": "2026-12-16"}, now[0])
                    if rep["buckets"]:
                        r_acc = rep["buckets"][-1]["accounts"][0]
                        sums = A._sums(db, acc)
                        assert r_acc["cash"] == sums["cash"] and r_acc["capital"] == sums["cash"] + sums["open_cost"]
                        n_checks += 1
            finally:
                led.close()
    if covered != {"partial_pending", "partial_settled", "pending_only"}:
        raise AssertionError("incomplete TicketSplit coverage")

    stats.record_suite("suite_1_v2_conservation_fuzz", n_seqs, n_trans, n_checks)


# --------------------------------------------------------------------------- #
# Suite 2: Full Coordinator Guided Lifecycle, Partial Fills, Recovery & Caps
# --------------------------------------------------------------------------- #

def suite_2_coordinator_lifecycle(stats: VerifierStats) -> None:
    n_seqs = 0
    n_trans = 0
    n_checks = 0

    scenarios = ("full_win_loss", "full_void_refund", "partial_fill_revoke", "expiry_release_holds", "stop_resume_recovery", "concurrent_cap_enforcement")
    for scen in scenarios:
        n_seqs += 1
        with _tmp_dir() as tmp:
            base = Path(tmp)
            db_path = base / "v2.db"
            scanner_path = base / "scanner.json"
            backups = base / "copies"
            backups.mkdir(mode=0o700)
            pol_path = base / "stake.json"
            pol_path.write_text(json.dumps({
                "total_stake": 100,
                "execution": {
                    "leg_limit": 60, "daily_limit": 2, "daily_cap": 100,
                    "start": "00:00", "end": "23:59", "spacing": 0, "two_only": True,
                },
            }))

            t0 = int(datetime(2026, 12, 15, 10, 0, 0, tzinfo=TZ).timestamp())
            clock = feed.MutableClock(t0)
            migrate(None, db_path, now=clock.us())
            selection = feed.make_selection(clock)
            first = clock.t - 50
            arb = feed.FakeArb(clock, *feed.make_inspector_row(clock, selection))
            arb.revalidator = SimpleNamespace(min_profit_pct=1.0)
            co = Coordinator(Ledger(db_path, now=clock.us, backup_dir=backups), arb, scanner_path, _guard, clock)
            try:
                co.recover(clock.us(), startup=True)
                accs = [configure(co.store, b.lower(), clock.us()) for b, *_ in feed.BOOKS]
                feed.refresh(arb, scanner_path, clock, selection, first)

                def check(tag: str) -> None:
                    nonlocal n_checks
                    with co.store.locked() as db:
                        _assert_v2_conservation(db, accs, clock.us(), f"S2:{scen}:{tag}")
                    n_checks += 1

                def cmd_for(op_id, action, idx=None, **data):
                    ov_view = co.read("overview", {})
                    exp = dict(control=ov_view["control"], accounts={a["id"]: a["version"] for a in ov_view["accounts"]})
                    if op_id:
                        op = co.read("operations", {"id": op_id})["items"][0]
                        exp["op"] = op["version"]
                        if action not in ("correct", "resolve_review", "stop", "resume"):
                            data["op"] = op_id
                        if idx is not None:
                            t = op["tickets"][idx]
                            exp["ticket"] = t["version"]
                            if action not in ("correct", "resolve_review"):
                                data["ticket"] = t["id"]
                    return request(action, data, **exp)

                with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(pol_path)}):
                    op_id = co.command(cmd_for(None, "select", **selection))["detail"]["op"]
                    n_trans += 1; check("select")
                    co.command(cmd_for(op_id, "quote", accounts=accs, budget_minor=10000, order=[0, 1]))
                    n_trans += 1; check("quote")
                    plan = co.read("operations", {"id": op_id})["items"][0]["plans"][0]
                    consent = plan["consent_hash"]
                    co.command(cmd_for(op_id, "reserve", rev=plan["rev"], consent_hash=consent))
                    n_trans += 1; check("reserve")

                    if scen == "concurrent_cap_enforcement":
                        # Op1 holds 2 tickets / 9996 cents (daily_limit=2, daily_cap=10000).
                        # A second independent selection MUST be blocked by policy_daily_limit AND policy_daily_cap
                        # even BEFORE Op1's tickets are accepted — both in policy_check AND via Coordinator._prove!
                        with co.store.locked() as db:
                            row2 = {
                                "event_id": "ev-other-match", "canonical_market": "h2h",
                                "sport": "football", "home": "X", "away": "Y", "start": t0 + 7200,
                                "legs": [
                                    {"bookmaker": "FortunaSK", "fixture": "fx-o1", "outcome": "home"},
                                    {"bookmaker": "NikeSK", "fixture": "fx-o2", "outcome": "away"},
                                ],
                            }
                            blks, _ = P.policy_check(db, row2, clock.us(), stakes_cents=[1000, 1000], exclude_op="op-second")
                            bf = {b["field"] for b in blks}
                            assert "policy_daily_limit" in bf and "policy_daily_cap" in bf, blks
                            # Also check exact pre-allocator remaining cap with _active_other_holds:
                            _, held_c = P._active_other_holds(db, exclude_op="op-second")
                            assert held_c == 9996, held_c
                            # Own op (op_id) still sees 0 other-op holds (no self-block)
                            _, own_other = P._active_other_holds(db, exclude_op=op_id)
                            assert own_other == 0, own_other
                            n_checks += 3
                        continue

                    if scen == "expiry_release_holds":
                        clock.advance(120)
                        co.recover(clock.us(), startup=False)
                        n_trans += 1; check("expired")
                        op = co.read("operations", {"id": op_id})["items"][0]
                        assert op["state"] == "abandoned" and all(t["hold_minor"] == 0 for t in op["tickets"])
                        n_checks += 1
                        continue

                    checks = []
                    for i, t in enumerate(co.read("operations", {"id": op_id})["items"][0]["tickets"]):
                        clock.advance(10); feed.refresh(arb, scanner_path, clock, selection, first)
                        p = co.command(cmd_for(op_id, "prepare", i, method="guest"))["detail"]
                        co.command(cmd_for(op_id, "prepared", i, prepare_id=p["prepare_id"], observed_odds=t["planned_odds"], selection_checked=True))
                        checks.append(dict(ticket=t["id"], account=t["account"], stake_minor=t["planned_minor"], odds=t["planned_odds"], identity_checked=True))
                        n_trans += 2; check(f"prepared_{i}")

                    clock.advance(10); feed.refresh(arb, scanner_path, clock, selection, first)
                    co.command(cmd_for(op_id, "ready", checks=checks, consent_hash=consent))
                    n_trans += 1; check("ready")

                    if scen == "stop_resume_recovery":
                        co.command(cmd_for(None, "stop", reason="safety"))
                        n_trans += 1; check("stop")
                        for i, t in enumerate(co.read("operations", {"id": op_id})["items"][0]["tickets"]):
                            co.command(cmd_for(op_id, "not_submitted", i, reason="aborted", effective_us=clock.us(), evidence=_ev(f"ns-{i}", at_us=clock.us())))
                            op_now = co.read("operations", {"id": op_id})["items"][0]
                            for rev in op_now["tickets"][i]["reviews"]:
                                co.command(cmd_for(op_id, "resolve_review", i, review=rev["id"], reason="checked", evidence=_ev(f"rr-{i}", at_us=clock.us())))
                            n_trans += 2; check(f"cleanup_{i}")
                        co.command(cmd_for(None, "resume", reason="clear"))
                        n_trans += 1; check("resume")
                        continue

                    # Leg 0 intent + accept
                    t0_row = co.read("operations", {"id": op_id})["items"][0]["tickets"][0]
                    clock.advance(5); feed.refresh(arb, scanner_path, clock, selection, first)
                    co.command(cmd_for(op_id, "intent", 0, declared_minor=t0_row["planned_minor"], declared_odds=t0_row["planned_odds"], consent_hash=consent))
                    n_trans += 1; check("intent_0")

                    if scen == "partial_fill_revoke":
                        # Bookmaker accepts only 2500 instead of 4760 (partial fill -> excess 2260 hold released!)
                        co.command(cmd_for(op_id, "accept", 0, accepted_minor=2500, accepted_odds=t0_row["planned_odds"], accepted_us=clock.us(), submitted_us=clock.us(), external_id="PF-0", evidence=_ev("pf-0", at_us=clock.us())))
                        n_trans += 1; check("partial_fill_0")
                        op_after = co.read("operations", {"id": op_id})["items"][0]
                        assert op_after["revoked"] is True and op_after["tickets"][0]["hold_minor"] == 0 and op_after["tickets"][0]["open_minor"] == 2500
                        # Release leg 1 safely
                        co.command(cmd_for(op_id, "not_submitted", 1, reason="leg0 partial", effective_us=clock.us(), evidence=_ev("pf-ns-1", at_us=clock.us())))
                        n_trans += 1; check("partial_fill_release_1")
                        continue

                    co.command(cmd_for(op_id, "accept", 0, accepted_minor=t0_row["planned_minor"], accepted_odds=t0_row["planned_odds"], accepted_us=clock.us(), submitted_us=clock.us(), external_id="A-0", evidence=_ev("acc-0", at_us=clock.us())))
                    n_trans += 1; check("accept_0")

                    # Leg 1 continuation + intent + accept
                    clock.advance(5); feed.refresh(arb, scanner_path, clock, selection, first)
                    cont = co.command(cmd_for(op_id, "continuation"))["detail"]
                    t1_row = co.read("operations", {"id": op_id})["items"][0]["tickets"][1]
                    co.command(cmd_for(op_id, "intent", 1, declared_minor=t1_row["planned_minor"], declared_odds=t1_row["planned_odds"], consent_hash=consent, continuation_hash=cont["continuation_hash"]))
                    co.command(cmd_for(op_id, "accept", 1, accepted_minor=t1_row["planned_minor"], accepted_odds=t1_row["planned_odds"], accepted_us=clock.us(), submitted_us=clock.us(), external_id="A-1", evidence=_ev("acc-1", at_us=clock.us())))
                    n_trans += 3; check("accept_1")

                    if scen == "full_win_loss":
                        d0 = co.command(cmd_for(op_id, "decision", 0, result="won", decided_us=clock.us(), cost_minor=t0_row["planned_minor"], evidence=_ev("d-0", at_us=clock.us())))["detail"]
                        co.command(cmd_for(op_id, "credit", 0, decision_seq=d0["seq"], cost_minor=t0_row["planned_minor"], gross_minor=10472, fee_minor=0, credited_us=clock.us(), evidence=_ev("c-0", at_us=clock.us())))
                        co.command(cmd_for(op_id, "decision", 1, result="lost", decided_us=clock.us(), cost_minor=t1_row["planned_minor"], evidence=_ev("d-1", at_us=clock.us())))
                        co.command(cmd_for(op_id, "close"))
                        n_trans += 4; check("settled_closed")
                    elif scen == "full_void_refund":
                        init_cash = [10000, 10000]
                        for idx, trow in enumerate((t0_row, t1_row)):
                            d = co.command(cmd_for(op_id, "decision", idx, result="void", decided_us=clock.us(), cost_minor=trow["planned_minor"], evidence=_ev(f"dv-{idx}", at_us=clock.us())))["detail"]
                            co.command(cmd_for(op_id, "credit", idx, decision_seq=d["seq"], cost_minor=trow["planned_minor"], gross_minor=trow["planned_minor"], fee_minor=0, credited_us=clock.us(), evidence=_ev(f"cv-{idx}", at_us=clock.us())))
                            n_trans += 2; check(f"void_{idx}")
                        ov_final = co.read("overview", {})["accounts"]
                        assert [a["cash"] for a in ov_final] == init_cash and all(a["open_cost"] == 0 and a["held"] == 0 for a in ov_final)
                        assert co.read("operations", {"id": op_id})["items"][0]["state"] == "fully_refunded"
                        co.command(cmd_for(op_id, "close"))
                        n_trans += 1; check("refund_closed")
            finally:
                co.close()

    stats.record_suite("suite_2_coordinator_lifecycle", n_seqs, n_trans, n_checks)


# --------------------------------------------------------------------------- #
# Suite 3: Command-Key & Document-Reference Idempotency + Unverified Upgrade
# --------------------------------------------------------------------------- #

def suite_3_idempotency_and_unverified(stats: VerifierStats) -> None:
    n_seqs = 1
    n_trans = 0
    n_checks = 0
    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "idem.db"
        now = T0
        migrate(None, db_path, now=now)
        led = Ledger(db_path, now=lambda: now)
        try:
            def av(aid: str) -> int:
                return next(a["version"] for a in led.read("overview")["accounts"] if a["id"] == aid)

            def assert_replay_exact_and_mutated(cmd_obj: dict, mutated_obj: dict) -> None:
                nonlocal n_trans, n_checks
                with led.locked() as db:
                    snap_before = _db_fingerprint(db)
                dup = led.apply("owner", cmd_obj)
                assert dup["duplicate"] is True
                with led.locked() as db:
                    assert _db_fingerprint(db) == snap_before
                try:
                    led.apply("owner", mutated_obj)
                    raise AssertionError("mutated replay did not raise idempotency_conflict")
                except BetError as exc:
                    assert exc.code == "idempotency_conflict" and exc.status == 409
                with led.locked() as db:
                    assert _db_fingerprint(db) == snap_before
                n_trans += 2; n_checks += 3

            # 1. account + replay + mutated replay
            c_acc = request("account", dict(book="fortuna", alias="IDEM", currency="EUR", scale=2))
            acc = led.apply("owner", c_acc)["detail"]["account"]
            n_trans += 1
            assert_replay_exact_and_mutated(c_acc, {**c_acc, "data": {**c_acc["data"], "alias": "OTHER"}})

            # 2. cash opening + deposit + doc-ref replay + mutated doc-ref conflict
            c_open = request("cash", dict(account=acc, kind="opening", amount_minor=10000, effective_us=now, evidence=_ev("open-r", "account_statement", now)), accounts={acc: av(acc)})
            led.apply("owner", c_open); n_trans += 1
            assert_replay_exact_and_mutated(c_open, {**c_open, "data": {**c_open["data"], "amount_minor": 9999}})

            c_dep = request("cash", dict(account=acc, kind="deposit", amount_minor=2500, effective_us=now, evidence=_ev("dep-r", "account_statement", now)), accounts={acc: av(acc)})
            led.apply("owner", c_dep); n_trans += 1
            with led.locked() as db:
                snap = _db_fingerprint(db)
            dup_doc = led.apply("owner", request("cash", dict(account=acc, kind="deposit", amount_minor=2500, effective_us=now, evidence=_ev("dep-r", "account_statement", now)), accounts={acc: av(acc)}))
            assert dup_doc["detail"]["duplicate"] is True
            with led.locked() as db:
                assert _db_fingerprint(db) == snap
            n_trans += 1; n_checks += 2

            # 3. reconcile mismatch + adjust + document-ref replay + conflict (Bug #1 verification!)
            rec = led.apply("owner", request("reconcile", dict(account=acc, statement_minor=13000, observed_us=now, evidence=_ev("st-r", "account_statement", now), reason="bonus"), accounts={acc: av(acc)}))["detail"]
            rev_id = rec["review"]
            c_adj = request("adjust", dict(account=acc, difference_minor=500, review=rev_id, reason="bonus", evidence=_ev("adj-r", "account_statement", now)), accounts={acc: av(acc)})
            led.apply("owner", c_adj); n_trans += 2
            assert_replay_exact_and_mutated(c_adj, {**c_adj, "data": {**c_adj["data"], "difference_minor": 501}})
            # New request_id, SAME document reference -> MUST be duplicate=True with zero state mutation!
            with led.locked() as db:
                snap = _db_fingerprint(db)
            dup_adj = led.apply("owner", request("adjust", dict(account=acc, difference_minor=500, review=rev_id, reason="bonus", evidence=_ev("adj-r", "account_statement", now)), accounts={acc: av(acc)}))
            assert dup_adj["detail"] == {"account": acc, "duplicate": True}, dup_adj["detail"]
            with led.locked() as db:
                assert _db_fingerprint(db) == snap
            # New request_id, SAME reference, DIFFERENT difference -> external_conflict (409)!
            try:
                led.apply("owner", request("adjust", dict(account=acc, difference_minor=499, review=rev_id, reason="bonus", evidence=_ev("adj-r", "account_statement", now)), accounts={acc: av(acc)}))
                raise AssertionError("mutated adjust doc ref did not conflict")
            except BetError as exc:
                assert exc.code == "external_conflict" and exc.status == 409
            n_trans += 2; n_checks += 3

            # 4. record_external + accept doc replay + unverified decision upgrade via correct (Bug #2!) + credit replay + double-credit block
            ext = led.apply("owner", request("record_external", dict(
                account=acc,
                snapshot=dict(sport="football", home="A", away="B", canonical_market="1x2", event_id="ev-id"),
                native=dict(bookmaker="FortunaSK", outcome="home", description="Home", source="prematch", fixture="fx-id", market_id="m-id", selection_id="s-id", trace="prematch|m-id|s-id"),
                submission="accepted",
                details=dict(external_id="EXT-ID-1", accepted_minor=2000, accepted_odds="2.1", accepted_us=now, evidence=_ev("acc-id-1", "operator_receipt", now)),
            ), accounts={acc: av(acc)}))["detail"]
            op_id, tid = ext["op"], ext["ticket"]
            n_trans += 1

            def vers():
                o = led.read("operations", {"id": op_id})["items"][0]
                return dict(op=o["version"], ticket=o["tickets"][0]["version"], accounts={acc: av(acc)})

            # Accept document replay with new request_id
            with led.locked() as db:
                snap = _db_fingerprint(db)
            dup_acc = led.apply("owner", request("accept", dict(op=op_id, ticket=tid, external_id="EXT-ID-1", accepted_minor=2000, accepted_odds="2.1", accepted_us=now, evidence=_ev("acc-id-1", "operator_receipt", now)), **vers()))
            assert dup_acc["detail"]["duplicate"] is True
            with led.locked() as db:
                assert _db_fingerprint(db) == snap
            n_trans += 1; n_checks += 2

            # Unverified decision -> cannot credit -> strong-evidence correct upgrades it cleanly!
            d_unv = led.apply("owner", request("decision", dict(op=op_id, ticket=tid, result="won", decided_us=now, cost_minor=2000, evidence=_ev("att-d", "operator_attestation", now)), **vers()))["detail"]
            assert d_unv.get("unverified") is True
            try:
                led.apply("owner", request("credit", dict(op=op_id, ticket=tid, decision_seq=d_unv["seq"], cost_minor=2000, gross_minor=4200, fee_minor=0, credited_us=now, evidence=_ev("cred-bad", "operator_receipt", now)), **vers()))
                raise AssertionError("unverified decision must not be creditable")
            except BetError as exc:
                assert exc.status == 409
            up = led.apply("owner", request("correct", dict(target_seq=d_unv["seq"], reason="got receipt", replacement=dict(result="won", decided_us=now, cost_minor=2000), evidence=_ev("rec-d", "operator_receipt", now)), **vers()))["detail"]
            c_cred = request("credit", dict(op=op_id, ticket=tid, decision_seq=up["seq"], cost_minor=2000, gross_minor=4200, fee_minor=50, credited_us=now, evidence=_ev("cred-id-1", "operator_receipt", now)), **vers())
            led.apply("owner", c_cred)
            assert_replay_exact_and_mutated(c_cred, {**c_cred, "data": {**c_cred["data"], "gross_minor": 4201}})
            # Double-credit with DIFFERENT reference -> external_conflict (409)!
            try:
                led.apply("owner", request("credit", dict(op=op_id, ticket=tid, decision_seq=up["seq"], cost_minor=2000, gross_minor=4200, fee_minor=50, credited_us=now, evidence=_ev("cred-id-2", "operator_receipt", now)), **vers()))
                raise AssertionError("double credit with different ref must fail")
            except BetError as exc:
                assert exc.code == "external_conflict" and exc.status == 409
            n_trans += 5; n_checks += 4
            with led.locked() as db:
                _assert_v2_conservation(db, [acc], now, "S3:final")
                n_checks += 1
        finally:
            led.close()

    stats.record_suite("suite_3_idempotency_and_unverified", n_seqs, n_trans, n_checks)


# --------------------------------------------------------------------------- #
# Suite 4: Daily Limit & Daily Cap Boundary, Multi-Leg, Holds & DST Attacks
# --------------------------------------------------------------------------- #

def suite_4_daily_cap_attacks(stats: VerifierStats) -> None:
    n_seqs = 0
    n_trans = 0
    n_checks = 0

    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "daily.db"
        now = int(datetime(2026, 12, 15, 12, 0, tzinfo=TZ).timestamp() * 1_000_000)
        migrate(None, db_path, now=now)
        led = Ledger(db_path, now=lambda: now)
        try:
            a_f = led.apply("owner", request("account", dict(book="fortuna", alias="F", currency="EUR", scale=2)))["detail"]["account"]
            a_n = led.apply("owner", request("account", dict(book="nike", alias="N", currency="EUR", scale=2)))["detail"]["account"]
            a_t = led.apply("owner", request("account", dict(book="tipos", alias="T", currency="EUR", scale=2)))["detail"]["account"]
            a_u = led.apply("owner", request("account", dict(book="stake", alias="U", currency="USD", scale=2)))["detail"]["account"]
            for aid in (a_f, a_n, a_t, a_u):
                led.apply("owner", request("cash", dict(account=aid, kind="opening", amount_minor=500000, effective_us=now, evidence=_ev(f"o-{aid}", "account_statement", now)), accounts={aid: 1}))
            n_trans += 8

            # Record 1 accepted EUR ticket today (413 cents = 4.13 EUR) + 1 accepted USD ticket (99900 cents)
            led.apply("owner", request("record_external", dict(
                account=a_f,
                snapshot=dict(sport="football", home="A", away="B", canonical_market="1x2", event_id="ev-d1"),
                native=dict(bookmaker="FortunaSK", outcome="home", description="H", source="prematch", fixture="fx-d1", market_id="m1", selection_id="s1", trace="prematch|m1|s1"),
                submission="accepted",
                details=dict(external_id="D-EUR-1", accepted_minor=413, accepted_odds="2", accepted_us=now - 5000, evidence=_ev("de1", at_us=now - 5000)),
            ), accounts={a_f: 2}))
            led.apply("owner", request("record_external", dict(
                account=a_u,
                snapshot=dict(sport="football", home="C", away="D", canonical_market="1x2", event_id="ev-d2"),
                native=dict(bookmaker="Stake", outcome="home", description="H", source="prematch", fixture="fx-d2", market_id="m2", selection_id="s2", trace="prematch|m2|s2"),
                submission="accepted",
                details=dict(external_id="D-USD-1", accepted_minor=99900, accepted_odds="2", accepted_us=now - 4000, evidence=_ev("du1", at_us=now - 4000)),
            ), accounts={a_u: 2}))
            # Add an in-flight unknown hold of 587 cents on a_n (so EUR used = 413 + 587 = 1000 cents, ticket count used = 2 accepted + 1 held = 3!)
            led.apply("owner", request("record_external", dict(
                account=a_n,
                snapshot=dict(sport="football", home="E", away="F", canonical_market="1x2", event_id="ev-d3"),
                native=dict(bookmaker="NikeSK", outcome="home", description="H", source="prematch", fixture="fx-d3", market_id="m3", selection_id="s3", trace="prematch|m3|s3"),
                submission="unknown",
                details=dict(reason="timeout", effective_us=now - 3000, upper_minor=587, evidence=_ev("dn1", "operator_attestation", now - 3000)),
            ), accounts={a_n: 2}))
            n_trans += 3

            # Sweep 50 exact cap/limit boundary probes (cap-1, cap, cap+1; 2-way & 3-way)
            row2 = {"event_id": "ev-new", "sport": "football", "home": "P", "away": "Q", "start": 999,
                    "legs": [{"bookmaker": "FortunaSK", "fixture": "fx-p1", "outcome": "home"},
                             {"bookmaker": "Tipos", "fixture": "fx-p2", "outcome": "away"}]}
            row3 = {"event_id": "ev-new3", "sport": "football", "home": "P", "away": "Q", "start": 999,
                    "legs": [{"bookmaker": "FortunaSK", "fixture": "fx-p1", "outcome": "home"},
                             {"bookmaker": "NikeSK", "fixture": "fx-p2", "outcome": "draw"},
                             {"bookmaker": "Tipos", "fixture": "fx-p3", "outcome": "away"}]}
            with led.locked() as db:
                for cap_eur in (20, 25, 30, 50, 100):
                    n_seqs += 1
                    cap_c = cap_eur * 100
                    rem_c = cap_c - 1000  # 413 accepted EUR + 587 held EUR
                    pol = dict(leg_limit=cap_eur, stake=cap_eur, daily_limit=5, daily_cap=cap_eur, start="00:00", end="23:59", spacing=0, two_only=False)
                    # Exact boundary: rem_c (2 legs, count = 3 + 2 = 5 == limit) -> MUST PASS
                    s0 = rem_c // 2; s1 = rem_c - s0
                    b_ok, _ = P.policy_check(db, row2, now, stakes_cents=[s0, s1], exclude_op="op-test", policy=pol)
                    assert not b_ok, (cap_eur, b_ok)
                    # cap + 1 cent -> MUST BLOCK policy_daily_cap
                    b_cap, _ = P.policy_check(db, row2, now, stakes_cents=[s0, s1 + 1], exclude_op="op-test", policy=pol)
                    assert any(b["field"] == "policy_daily_cap" for b in b_cap), (cap_eur, b_cap)
                    # cap - 1 cent -> MUST PASS
                    b_under, _ = P.policy_check(db, row2, now, stakes_cents=[s0, s1 - 1], exclude_op="op-test", policy=pol)
                    assert not b_under, (cap_eur, b_under)
                    # 3-way op -> count = 3 + 3 = 6 > daily_limit 5 -> MUST BLOCK policy_daily_limit even if stake <= rem_c!
                    b_lim, _ = P.policy_check(db, row3, now, stakes_cents=[100, 100, 100], exclude_op="op-test", policy=pol)
                    assert any(b["field"] == "policy_daily_limit" for b in b_lim), (cap_eur, b_lim)
                    # Negative policy caps -> MUST FAIL CLOSED with policy_invalid
                    b_neg, _ = P.policy_check(db, row2, now, stakes_cents=[100, 100], exclude_op="op-test",
                                              policy=dict(pol, daily_cap=-1))
                    assert any(b["field"] == "policy_invalid" for b in b_neg), b_neg
                    n_checks += 5

                # DST day-length checks (Bratislava spring-forward 23h, fall-back 25h, normal 24h)
                for y, m, d, hrs in ((2026, 3, 29, 23), (2026, 10, 25, 25), (2026, 12, 15, 24)):
                    t_mid = int(datetime(y, m, d, 12, 0, tzinfo=TZ).timestamp() * 1_000_000)
                    ds, de = REP.boundaries(t_mid, "day")
                    assert (de - ds) == hrs * 3_600_000_000
                    n_checks += 1
        finally:
            led.close()

    stats.record_suite("suite_4_daily_cap_attacks", n_seqs, n_trans, n_checks)


def suite_daily_snapshot(stats: VerifierStats) -> None:
    """Public writes at midnight, then rewind one microsecond into a 23/24/25-hour day."""
    sequences = transitions = checks = 0
    for day in (datetime(2026, 3, 29, tzinfo=TZ), datetime(2026, 12, 15, tzinfo=TZ),
                datetime(2026, 10, 25, tzinfo=TZ)):
        start = int(day.timestamp()) * 1_000_000
        end = int((day + timedelta(days=1)).timestamp()) * 1_000_000
        # (previous effective time, final effective time, expected charge).
        # Include both directions of correction: stale facts can also overblock.
        for old, final, charged in ((None, end - 1, True), (None, end, False),
                                    (start - 1, start, True), (start, end, False)):
            with _tmp_dir() as tmp:
                path = Path(tmp) / "policy.json"
                path.write_text(json.dumps(dict(total_stake=200, execution=dict(
                    leg_limit=100, daily_limit=2, daily_cap=100, spacing=0,
                    start="23:00", end="01:00", two_only=True))))
                with patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=str(path)):
                    f = Flow(tmp, t0=end // 1_000_000 - 2)
                    try:
                        account = configure(f.co.store, "fortuna", f.clock.us())
                        f.op = f.act("select", **f.selection)["op"]
                        f.act("quote", accounts=f.accounts, budget_minor=10000, order=[0, 1])
                        plan = f.detail()["plans"][0]
                        cmd = f.cmd("reserve", rev=plan["rev"], consent_hash=plan["consent_hash"])
                        transitions += 2
                        f.op = None
                        receipt = dict(external_id="day", accepted_minor=100, accepted_odds="2",
                                       accepted_us=final if old is None else old)
                        if old is None:
                            f.clock.advance(2)
                        fact = f.act("record_external", account=account, submission="accepted",
                                     details=dict(receipt, evidence=f.evidence("original")),
                                     native=dict(bookmaker="fortuna", source="prematch", fixture="d",
                                                 market_id="m", selection_id="s", outcome="home", description="day"),
                                     snapshot=dict(sport="soccer", event_id="d", canonical_market="other",
                                                   home="X", away="Y"))
                        transitions += 1
                        if old is not None:
                            f.op = fact["op"]
                            f.clock.advance(2)
                            f.act("correct", 0, target_seq=fact["seq"], reason="date",
                                  replacement=dict(receipt, accepted_us=final), evidence=f.evidence("date"))
                            transitions += 1
                        f.clock.advance(-0.000001)
                        daily = f.co.read("daily", {})
                        assert f.clock.us() == end - 1 and daily["as_of_seq"] < daily["last_seq"]
                        assert daily["placed_vs_limit"]["count"] == int(old == start)
                        f.op = cmd["data"]["op"]
                        if charged:
                            try:
                                f.co.command(cmd)
                            except BetError as exc:
                                assert exc.code == "infeasible" and {r["field"] for r in exc.extra["reasons"]} == {
                                    "policy_daily_limit", "policy_daily_cap"}
                            else:
                                raise AssertionError("current acceptance missing from reservation")
                            assert not f.detail()["tickets"]
                        else:
                            result = f.co.command(cmd)
                            assert not result["duplicate"]
                            assert f.detail()["state"] == "reserved"
                        transitions += 1
                        checks += 4
                        sequences += 1
                    finally:
                        f.co.close()
    stats.record_suite("suite_daily_snapshot", sequences, transitions, checks)


# --------------------------------------------------------------------------- #
# Suite 5: Exhaustive Same-Direction Match Exposure Symmetry & Overlap Attacks
# --------------------------------------------------------------------------- #

def suite_5_match_exposure_symmetry(stats: VerifierStats) -> None:
    n_seqs = 0
    n_trans = 0
    n_checks = 0

    # 5A: Exhaustive Direction x Direction x Orientation truth table (32 combinations)
    outcome_for = {
        "home": ("home", {"family": "winner", "way": 3}),
        "away": ("away", {"family": "winner", "way": 3}),
        "draw": ("draw", {"family": "winner", "way": 3}),
        "unknown": ("Over 2.5", {"family": "totals", "way": 2}),
    }
    def align(d: str, swapped: bool) -> str:
        if not swapped:
            return d
        return {"home": "away", "away": "home"}.get(d, d)

    pol = dict(leg_limit=100, stake=200, daily_limit=99, daily_cap=0, start="00:00", end="23:59", spacing=0, two_only=False)

    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "exp.db"
        now = T0
        migrate(None, db_path, now=now)
        led = Ledger(db_path, now=lambda: now)
        try:
            acc = led.apply("owner", request("account", dict(book="fortuna", alias="F", currency="EUR", scale=2)))["detail"]["account"]
            led.apply("owner", request("cash", dict(account=acc, kind="opening", amount_minor=100000, effective_us=now, evidence=_ev("open-e", "account_statement", now)), accounts={acc: 1}))
            n_trans += 2

            idx = 0
            for old_d in ("home", "away", "draw", "unknown"):
                idx += 1
                ev_id = f"ev-sym-{idx}"
                fx_id = f"fx-sym-{idx}"
                out_str, _ = outcome_for[old_d]
                led.apply("owner", request("record_external", dict(
                    account=acc,
                    snapshot=dict(sport="football", home="Alpha", away="Beta", canonical_market="1x2", event_id=ev_id),
                    native=dict(bookmaker="FortunaSK", outcome=out_str, description=out_str, source="prematch", fixture=fx_id, market_id=f"m-{idx}", selection_id=f"s-{idx}", trace=f"prematch|m-{idx}|s-{idx}"),
                    submission="accepted",
                    details=dict(external_id=f"SYM-{idx}", accepted_minor=1500, accepted_odds="2", accepted_us=now, evidence=_ev(f"sym-{idx}", at_us=now)),
                ), accounts={acc: next(a["version"] for a in led.read("overview")["accounts"] if a["id"] == acc)}))
                n_trans += 1

                for new_d in ("home", "away", "draw", "unknown"):
                    new_out, new_sem = outcome_for[new_d]
                    for swapped in (False, True):
                        n_seqs += 1
                        row_h, row_a = ("Beta", "Alpha") if swapped else ("Alpha", "Beta")
                        # Test BOTH rotated event_id (linked via record_external fixture!) AND bookmaker alias 'fortuna'!
                        row = {
                            "event_id": f"rotated-{idx}-{new_d}-{swapped}",
                            "canonical_market": "ah_0",
                            "sport": "football", "home": row_h, "away": row_a, "start": 999,
                            "legs": [
                                {"bookmaker": "fortuna", "source": "prematch", "fixture": fx_id,
                                 "market_id": "m-new", "selection_id": "s-new", "outcome": new_out, "semantics": new_sem},
                                {"bookmaker": "NikeSK", "source": "prematch", "fixture": f"fx-nike-{idx}",
                                 "market_id": "m-new2", "selection_id": "s-new2", "outcome": "away", "semantics": {"family": "winner", "way": 3}},
                            ],
                        }
                        with led.locked() as db:
                            blks, warns = P.policy_check(db, row, now, stakes_cents=[1000, 1000], exclude_op="op-probe", policy=pol)
                            aligned_old = align(old_d, swapped)
                            expect_block = (
                                aligned_old in ("home", "away", "draw")
                                and new_d in ("home", "away", "draw")
                                and aligned_old != new_d
                            )
                            has_block = any(b["field"] == "same_direction_opposite" for b in blks)
                            assert has_block is expect_block, (
                                f"Symmetry violation old={old_d} new={new_d} swapped={swapped}: expect={expect_block} got={blks} warns={warns}"
                            )
                            # Cross-market _overlap MUST see the 1500 open exposure on record_external fixture!
                            ov_amt = G._overlap(db, "op-probe", row)
                            assert ov_amt == 1500, f"Overlap missed record_external fixture: got {ov_amt}"
                            n_checks += 2

            # 5B: All bookmaker aliases + multi-leg same-book + intra-op + 2-way/3-way paired arb non-self-block + double chance
            alias_pairs = [
                ("fortuna", "FortunaSK"),
                ("nike", "NikeSK"),
                ("NikéSK", "NikeSK"),
                ("synottip", "SYNOTtip"),
                ("SYNOTtip", "Synottip"),
                ("tipsport", "TipsportSK"),
                ("tipos", "Tipos"),
                ("stake", "Stake"),
            ]
            for a1, a2 in alias_pairs:
                assert P._canon_book(a1) == P._canon_book(a2), (a1, a2)
                n_checks += 1

            for outc, expected_d in (
                ("home_or_away", "unknown"), ("away_or_home", "unknown"), ("12", "unknown"),
                ("1X", "home"), ("home_or_draw", "home"), ("X2", "away"), ("draw_or_away", "away"),
                ("1", "home"), ("1W", "home"), ("2", "away"), ("2W", "away"), ("X", "draw"), ("draw", "draw"),
            ):
                assert P.direction(None, outc) == expected_d, (outc, expected_d)
                n_checks += 1

            with led.locked() as db:
                # 2-way & 3-way paired arb across distinct books NEVER self-block
                for legs in (
                    [{"bookmaker": "FortunaSK", "fixture": "fx-u1", "outcome": "home"},
                     {"bookmaker": "NikeSK", "fixture": "fx-u2", "outcome": "away"}],
                    [{"bookmaker": "FortunaSK", "fixture": "fx-u1", "outcome": "home"},
                     {"bookmaker": "NikeSK", "fixture": "fx-u2", "outcome": "draw"},
                     {"bookmaker": "Tipos", "fixture": "fx-u3", "outcome": "away"}],
                ):
                    b, _ = P.policy_check(db, {"event_id": "ev-fresh", "sport": "football", "home": "U", "away": "V", "legs": legs},
                                          now, stakes_cents=[500] * len(legs), exclude_op="op-u", policy=pol)
                    assert not b, (legs, b)
                    n_checks += 1
                # Intra-op opposite legs on same canonical book (alias pair!) MUST block
                b_intra, _ = P.policy_check(
                    db,
                    {"event_id": "ev-fresh2", "sport": "football", "home": "U", "away": "V",
                     "legs": [{"bookmaker": "NikéSK", "fixture": "fx-n1", "outcome": "home"},
                              {"bookmaker": "NikeSK", "fixture": "fx-n1", "outcome": "away"}]},
                    now, stakes_cents=[500, 500], exclude_op="op-u2", policy=pol,
                )
                assert any(x["field"] == "same_direction_opposite" for x in b_intra), b_intra
                n_checks += 1
        finally:
            led.close()

    stats.record_suite("suite_5_match_exposure_symmetry", n_seqs, n_trans, n_checks)


# --------------------------------------------------------------------------- #
# Suite 6: Legacy V1 BetStore Exact Fraction Conservation + V1->V2 Migration
# --------------------------------------------------------------------------- #

def suite_6_v1_betstore_and_migration(stats: VerifierStats) -> None:
    rng = random.Random(777)
    n_seqs = 30
    n_trans = 0
    n_checks = 0

    for seed in range(n_seqs):
        with _tmp_dir() as tmp:
            v1_path = Path(tmp) / f"v1_{seed}.sqlite3"
            v2_path = Path(tmp) / f"v2_{seed}.sqlite3"
            t = [1700000000.0]
            store = BetStore(str(v1_path), now=lambda: t[0], resolve=_resolve)
            manual_net = {bk: Fraction(0) for bk in BOOK_KEYS}
            settled_pnl = {bk: Fraction(0) for bk in BOOK_KEYS}
            pending_res = {bk: Fraction(0) for bk in BOOK_KEYS}

            def check_v1(tag: str) -> None:
                nonlocal n_checks
                snap = store.snapshot()
                bals = snap["balances"]
                for bk in BOOK_KEYS:
                    b = bals[bk]
                    tot = Fraction(_cents(b["balance_eur"]), 100)
                    res = Fraction(_cents(b["reserved_eur"]), 100)
                    avail = Fraction(_cents(b["available_eur"]), 100)
                    assert avail + res == tot, f"{tag}: avail+res!=tot"
                    assert tot == manual_net[bk] + settled_pnl[bk], f"{tag}: {tot} != {manual_net[bk]}+{settled_pnl[bk]}"
                    assert res == pending_res[bk] and res >= 0, f"{tag}: res={res} expected={pending_res[bk]}"
                n_checks += 1

            for bk in ("fortuna", "tipsport"):
                init_eur = rng.choice([250.0, 413.27, 500.0])
                store.set_available(bk, init_eur)
                manual_net[bk] += Fraction(_cents(init_eur), 100)
                n_trans += 1
            check_v1("init")

            pending_bets = []
            for i in range(6):
                t[0] += 1.0
                key = f"v1-k-{seed}-{i}"
                s1 = rng.choice([4.13, 12.37, 25.0, 30.0])
                s2 = round(s1 * 1.05, 2)
                p = _payload(key=key, stakes=(s1, s2), client_request_id=f"req-{seed}-{i}")
                try:
                    bet, created = store.add_bet(p)
                    assert created is True
                    pending_res["fortuna"] += Fraction(_cents(s1), 100)
                    pending_res["tipsport"] += Fraction(_cents(s2), 100)
                    n_trans += 1
                    check_v1(f"add_{i}")
                    # Idempotent replay + mutated conflict
                    b_dup, c_dup = store.add_bet(p)
                    assert c_dup is False and b_dup["id"] == bet["id"]
                    try:
                        store.add_bet({**p, "stakes_eur": [round(s1 + 0.01, 2), s2]})
                        raise AssertionError("v1 mutated replay must conflict")
                    except BetError as exc:
                        assert exc.code == "idempotency_conflict"
                    n_trans += 2; check_v1(f"replay_{i}")

                    action = rng.choice(["settle_win", "settle_void", "cancel", "keep_pending"])
                    if action == "settle_win":
                        manual_pay = round(s1 * 2.13, 2)
                        store.settle(bet["id"], [{"result": "won", "actual_payout_eur": manual_pay}, {"result": "lost"}], confirmed=True)
                        pending_res["fortuna"] -= Fraction(_cents(s1), 100)
                        pending_res["tipsport"] -= Fraction(_cents(s2), 100)
                        settled_pnl["fortuna"] += Fraction(_cents(manual_pay) - _cents(s1), 100)
                        settled_pnl["tipsport"] += Fraction(-_cents(s2), 100)
                        n_trans += 1; check_v1(f"settle_win_{i}")
                    elif action == "settle_void":
                        store.settle(bet["id"], ["void", "void"], confirmed=True)
                        pending_res["fortuna"] -= Fraction(_cents(s1), 100)
                        pending_res["tipsport"] -= Fraction(_cents(s2), 100)
                        n_trans += 1; check_v1(f"settle_void_{i}")
                    elif action == "cancel":
                        store.cancel(bet["id"], "cancel")
                        pending_res["fortuna"] -= Fraction(_cents(s1), 100)
                        pending_res["tipsport"] -= Fraction(_cents(s2), 100)
                        n_trans += 1; check_v1(f"cancel_{i}")
                    else:
                        pending_bets.append(bet)
                finally:
                    _ROWS.pop((key, 123.0), None)

            # Migrate V1 -> V2 and verify exact balance/hold conservation parity!
            rep = migrate(v1_path, v2_path, now=int(t[0] * 1_000_000))
            assert migrate(v1_path, v2_path, now=int((t[0] + 1) * 1_000_000)) == rep
            led = Ledger(v2_path, now=lambda: int((t[0] + 2) * 1_000_000))
            try:
                with led.locked() as db:
                    J.verify(db)
                    for row in db.execute("SELECT id, book FROM accounts").fetchall():
                        sums = A._sums(db, row["id"])
                        bk = row["book"]
                        assert Fraction(sums["cash"], 100) == manual_net[bk] + settled_pnl[bk]
                        assert Fraction(sums["held"], 100) == pending_res[bk]
                    n_checks += 2
            finally:
                led.close()
            n_trans += 1

    stats.record_suite("suite_6_v1_betstore_and_migration", n_seqs, n_trans, n_checks)


@dataclass(frozen=True)
class _Position:
    """Projection of one reservation/intent, in cents. None upper = unknown, never zero."""
    approved: int
    upper: int | None
    accepted: int = 0

    def observe(self, bound: int | None) -> _Position:
        if self.upper is None or bound is None:
            return replace(self, upper=None)
        return replace(self, upper=max(self.approved, self.upper, bound))

    def confirm(self, cents: int) -> _Position:
        # A single definitive bound receipt replaces its hold, including on replay.
        if self.accepted:
            if self.accepted == cents:
                return self
            return replace(self, accepted=max(self.accepted, cents), upper=None)
        return replace(self, accepted=cents, upper=cents)

    @property
    def incident(self) -> bool:
        return self.accepted > self.approved


@dataclass(frozen=True)
class _Recovery:
    """Executable crash_barrier/v1 projection; no production persistence assumed."""
    reservation: int = 7
    generation: int = 0
    resolved: int = 0
    held: bool = True
    acknowledged: bool = False
    live: bool = False
    consumed: bool = True

    def persist(self) -> _Recovery:
        if not self.held or self.generation != self.resolved:
            return self
        return replace(self, generation=self.generation + 1, live=False, acknowledged=False)

    def release(self) -> _Recovery:
        return replace(self, held=False) if self.generation > self.resolved else self

    def ack(self) -> _Recovery:
        return replace(self, acknowledged=True)

    def resolve(self, reservation, generation, journal, attempts, receipts, global_upper, pending_credit) -> _Recovery:
        if (not self.held and reservation == self.reservation and generation == self.generation > self.resolved
                and journal and attempts == receipts == (True, True) and global_upper == pending_credit == 0):
            return replace(self, resolved=generation, live=False)
        return self

    def permits(self, action, positions, leg, requested) -> bool:
        # Additional conditions only: an open generation vetoes even a fresh approval.
        return (self.generation == self.resolved and
                all(not p.incident and p.upper is not None for p in positions)
                and (not self.held and not self.consumed if action in ("enable", "reserve")
                     else self.held and self.live)
                and 0 < requested <= positions[leg - 1].approved)


def suite_external_fill_and_barrier(stats: VerifierStats) -> None:
    """Compare actual durable entries to the external-position and crash models."""
    from itertools import product
    from formal.verify.verify_pilot_r35 import _setup_6_sk_ledger
    from surebet.execution.pilot_ledger import PilotLedgerBridge, PilotLegFill

    actions = ("enable", "reserve", "intent", "press")
    pending = _Position(700, 700)
    sequences = transitions = checks = 0
    for leg, actual in product((1, 2), (699, 700, 701, 1400)):
        sequences += 1
        before = pending.observe(1401).observe(699)
        assert before.upper == 1401 and before.observe(None).observe(700).upper is None
        confirmed = before.confirm(actual)
        assert confirmed.upper == actual and confirmed.confirm(actual) == confirmed
        assert confirmed.incident is (actual > 700)
        conflict = confirmed.confirm(1)
        assert conflict.upper is None and conflict.incident is confirmed.incident
        transitions += 7
        checks += 4
        with _tmp_dir() as tmp:
            root = Path(tmp)
            ledger, bridge, ids = _setup_6_sk_ledger(root, lambda: T0 / 1_000_000)
            first = PilotLegFill("sample", "FortunaSK", "t1", actual if leg == 1 else 700,
                                 "2.10", T0, home="A", away="B")
            second = PilotLegFill("sample", "NikeSK", "t2", actual, "2.10", T0,
                                  home="A", away="B", outcome="away")
            # Cut immediately before the write, immediately after, and after replay.
            for cut in range(3):
                try:
                    prior = 700 if leg == 2 else 0
                    assert sum(bridge.exposure_cents().values()) == (prior + confirmed.upper if cut else 0)
                    checks += 1
                    if cut < 2:
                        result = bridge.record_leg1_placed(first)
                        if leg == 2:
                            result = bridge.record_leg2_unhedged(second, leg1_op_id=result.op_id,
                                                                 reason="manual_check")
                        assert result.duplicate is bool(cut)
                        transitions += leg
                        checks += 1
                    with ledger.locked() as db:
                        J.verify(db)
                        assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == leg
                        checks += 1
                finally:
                    ledger.close()
                if cut < 2:
                    ledger = Ledger(root / "bettracker.sqlite3", now=lambda: T0)
                    bridge = PilotLedgerBridge(ledger, account_ids=ids, now_us=lambda: T0)
                    transitions += 1

        positions = (confirmed, pending) if leg == 1 else (pending, confirmed)
        for action, other in product(actions, (1, 2)):
            ready = _Recovery(held=action in ("intent", "press"), live=True, consumed=False)
            assert ready.permits(action, positions, other, 700) is (actual <= 700)
            assert not ready.permits(action, positions, other, 701)
            assert not ready.permits(action, (pending.observe(None), pending), other, 700)
            checks += 3
    stats.record_suite("external_fill_both_legs", sequences, transitions, checks)

    sequences = transitions = checks = 0
    for generation, journal, a, b, r, s, upper, credit in product(
            (1, 2), *([(False, True)] * 5), (None, 0, 1, 701), (None, 0, 1)):
        sequences += 1
        # Durable reservation still held if the process dies before the first write.
        boot = _Recovery(generation=1, resolved=1)
        opened = boot.persist()
        released = opened.release()
        assert boot.release() == boot and opened.generation == 2 and opened.held
        assert opened.persist() == opened and not released.held and released.persist() == released
        transitions += 5
        checks += 2
        for cut in (boot, opened, released):
            acked = cut.ack().ack()
            assert acked == replace(cut, acknowledged=True) and not acked.live and acked.consumed
            checks += 1
            transitions += 2
            for action, leg in product(actions, (1, 2)):
                assert not acked.permits(action, (pending, pending), leg, 700)
                checks += 1
            assert acked.resolve(8, generation, journal, (a, b), (r, s), upper, credit) == acked
            after = acked.resolve(7, generation, journal, (a, b), (r, s), upper, credit)
            valid = (cut is released and generation == 2 and journal and a and b and r and s
                     and upper == 0 and credit == 0)
            assert after == (replace(acked, resolved=2) if valid else acked)
            assert after.ack() == after and not after.live and after.consumed
            checks += 3
            transitions += 3
    stats.record_suite("crash_generation_model", sequences, transitions, checks)


def suite_micro_residual_and_ack(stats: VerifierStats) -> None:
    """Mirror residualExposure and micro_completion_consumed_after_ack on real v2 histories."""
    from itertools import product
    from surebet.execution.tests_pilot_one_shot import OneShotTests
    from surebet.execution.pilot_ledger import PilotLedgerError
    from surebet.execution.pilot_store import PilotStore

    sequences = checks = 0
    for observed, upper in product((99, 100, 101), (100, 101, 160)):
        case = OneShotTests()
        try:
            case.setUp()
            case._manual_verdict("accept", submitted_us=case.us(), intermediate=(
                dict(observed={"accepted_minor": observed}), dict(upper_minor=upper)))
            case.store.update_config({"acknowledge_halt": True})
            with PilotStore(case.path, clock=lambda: case.now) as peer:
                try:
                    loss, remaining = case.bridge.one_shot_risk(peer)
                except PilotLedgerError as exc:
                    assert exc.code == "exposure_unknown" and observed != 100
                else:
                    assert observed == 100 and loss == 0 and remaining == 100 + max(upper - 100, 0)
                assert not peer.get_config().live_enabled
                checks += 2
                sequences += 1
        finally:
            case.doCleanups()
    stats.record_suite("micro_residual", sequences, sequences * 3, checks)
    sequences = checks = 0
    for leg, actual in product((1, 2), (100, 101)):
        from surebet.execution.tests_broker_financial import BrokerFinancial
        case = BrokerFinancial()
        try:
            case.setUp()
            result, _, _ = case._socket_attempt(f"over{leg}" if actual > 100 else None)
            expected = _Position(100, 100).confirm(actual)
            assert result.halt_triggered == expected.incident
            with case.bridge.ledger.locked() as db:
                J.verify(db)
                assert db.execute("SELECT SUM(open_cost) FROM entries").fetchone()[0] == (
                    100 * (leg - 1) + expected.accepted if expected.incident else 200)
            if expected.incident:
                case.store.update_config({"acknowledge_halt": True})
            with PilotStore(case.store.db_path, clock=lambda: case.now) as peer:
                model = _Recovery(held=False, live=False, consumed=True).ack()
                assert model.live == peer.get_config().live_enabled
                blockers = peer.build_status()["enable_live_blockers"]
                assert model.consumed == ("one_shot_consumed" in blockers)
                assert expected.incident == ("external_overfill" in blockers)
                assert [i.accepted_cents for i in peer.overfill_incidents()] == (
                    [expected.accepted] if expected.incident else [])
                checks += 6
                sequences += 1
        finally:
            case.doCleanups()
    stats.record_suite("micro_debit_and_ack", sequences, sequences * 3, checks)


def main() -> int:
    stats = VerifierStats()
    for fn in (
        suite_1_v2_conservation_fuzz,
        suite_2_coordinator_lifecycle,
        suite_3_idempotency_and_unverified,
        suite_4_daily_cap_attacks,
        suite_daily_snapshot,
        suite_5_match_exposure_symmetry,
        suite_6_v1_betstore_and_migration,
        suite_external_fill_and_barrier,
        suite_micro_residual_and_ack,
    ):
        fn(stats)

    r35_path = Path(__file__).resolve().parent / "verify_pilot_r35.py"
    if (REPO_ROOT / "surebet" / "execution" / "pilot_ledger.py").is_file() and r35_path.is_file():
        verify_dir = str(r35_path.parent)
        if verify_dir not in sys.path:
            sys.path.insert(0, verify_dir)
        import verify_pilot_r35

        verify_pilot_r35.run_ledger_r35_suites(stats)

    v2_path = Path(__file__).resolve().parent / "verify_pilot_v2.py"
    if (REPO_ROOT / "surebet" / "execution" / "pilot_ledger.py").is_file() and v2_path.is_file():
        verify_dir = str(v2_path.parent)
        if verify_dir not in sys.path:
            sys.path.insert(0, verify_dir)
        import verify_pilot_v2

        verify_pilot_v2.run_ledger_v2_suites(stats)

    summary = {
        "domain": "Domain 4 — BetTracker Financial Ledger Invariants",
        "status": "PASS" if not stats.divergences else "FAIL",
        "total_sequences": stats.sequences,
        "total_transitions": stats.transitions,
        "total_invariant_checks": stats.assertions,
        "divergences": stats.divergences,
        "suites": stats.suites,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not stats.divergences else 1


if __name__ == "__main__":
    raise SystemExit(main())
