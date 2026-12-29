"""Spôsobilosť po spätnej zmene knihy. Reálny žurnál a HTTP handler bez siete."""
import base64
import json
import tempfile
import unittest
import uuid
from datetime import datetime
from http.client import HTTPMessage
from zoneinfo import ZoneInfo

from ..execution.pilot_ledger import PilotLedgerBridge
from . import tests_bettracker_http as http
from .bettracker import register_bettracker_routes
from .redesign import bettracker_schema as schema
from .redesign.bettracker_store import BetError
from .server import RouteRegistry
from .tests_bettracker_flow import Flow
from .tests_bettracker_v2 import configure, request


class StatementMatch(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 12, 14, 12, tzinfo=ZoneInfo("Europe/Bratislava"))
        self.f = Flow(self.enterContext(tempfile.TemporaryDirectory()), t0=start.timestamp())
        self.addCleanup(lambda: self.f.co.close())
        self.aid = self.f.accounts[0]
        self.step = self.account()["rules"]["step"]
        self.f.refresh(2)
        self.observed = self.f.clock.us() - 1_000_000

    def account(self, aid=None):
        return next(a for a in self.f.co.read("overview", {})["accounts"] if a["id"] == (aid or self.aid))

    def command(self, action, **data):
        if action != "correct":
            data["account"] = self.aid
        data["evidence"] = dict(type="account_statement", reference=uuid.uuid4().hex, at_us=self.f.clock.us())
        view = self.f.co.read("overview", {})
        return request(action, data, control=view["control"], accounts={self.aid: self.account()["version"]})

    def post(self, action, **data):
        return self.f.co.command(self.command(action, **data))["detail"]

    def match(self, when=None):
        cmd = self.command("reconcile", statement_minor=self.account()["cash"],
                           observed_us=when or self.observed, reason="výpis")
        self.assertTrue(self.f.co.command(cmd)["detail"]["matched"])
        return cmd

    def deposit(self, offset=-1):
        cmd = self.command("cash", kind="deposit", effective_us=self.observed + offset, amount_minor=self.step)
        self.f.co.command(cmd)
        return cmd

    def check_match(self, valid):
        a = self.account()
        r = next(r for r in self.f.co.read("readiness", {})["accounts_readiness"] if r["account"] == self.aid)
        self.assertEqual(a["eligible"], valid)
        self.assertEqual(r["eligible"], valid)
        self.assertEqual(r["statement_fresh"], valid)
        self.assertEqual([x["field"] for x in a["reasons"]], [] if valid else ["reconciled_us"])
        self.assertFalse(a["health"]["blocked"] or a["health"]["needs_review"])
        self.assertFalse(r["open_reviews"])
        bridge = PilotLedgerBridge(self.f.co)
        codes = bridge.live_blockers([a["book"]])
        self.assertEqual(len(codes), int(not valid))
        if not valid:
            self.assertTrue(codes[0].endswith("_not_reconciled"))

    def http_command(self, cmd, expected):
        auth = self.f.base / "fixture"
        http.write_auth(auth)
        routes = RouteRegistry()
        register_bettracker_routes(routes, self.f.co, http.ORIGIN, auth)
        handler, raw, limit, check = routes.post_handler("/api/bettracker/v2/command")
        payload = json.dumps(cmd).encode()
        self.assertTrue(raw and len(payload) <= limit)
        headers = HTTPMessage()
        for key, value in {**http.CREDS, "Origin": http.ORIGIN, "Content-Type": "application/json",
                           "Content-Length": str(len(payload))}.items():
            headers[key] = value
        self.assertIsNone(check({}, headers))
        status, reply = handler(payload, {}, headers)
        self.assertEqual(status, expected)
        if expected == 422:
            self.assertEqual(reply["error"], "infeasible")
            self.assertIn("reconciled_us", {r["field"] for r in reply["reasons"]})
        return reply

    def quote(self):
        return self.f.cmd("quote", accounts=self.f.accounts, budget_minor=100 * self.account()["rules"]["stake_min"],
                          order=[0, 1])

    def test_quote_rechecks_funding_and_replays_both_outcomes(self):
        f = self.f
        a = self.account()
        amount = a["cash"] - a["rules"]["cash_floor"] - a["rules"]["reserve_buffer"]
        self.post("cash", kind="withdrawal", amount_minor=amount, effective_us=self.observed - 1)
        matched = self.match()
        f.op = f.act("select", **f.selection)["op"]
        with self.assertRaises(BetError) as denied:
            f.co.command(self.quote())
        self.assertIn("available_after_floor", {r["field"] for r in denied.exception.extra["reasons"]})
        self.post("cash", kind="deposit", amount_minor=amount, effective_us=self.observed)
        self.assertTrue(f.co.command(matched)["duplicate"])
        quote = self.quote()
        self.http_command(quote, 422)
        self.assertFalse(f.detail()["plans"])
        self.match()
        self.http_command(quote, 422)
        self.http_command(self.quote(), 200)
        plan = f.detail()["plans"][0]
        self.http_command(f.cmd("reserve", rev=plan["rev"], consent_hash=plan["consent_hash"]), 200)
        self.http_command(f.cmd("prepare", 0, method="manual"), 200)

    def test_reserve_after_correction_to_zero(self):
        f = self.f
        diff = -self.step
        mismatch = self.post("reconcile", statement_minor=self.account()["cash"] + diff,
                             observed_us=self.observed - 1, reason="výpis")
        adjustment = dict(review=mismatch["review"], reason="oprava")
        self.post("adjust", difference_minor=diff, **adjustment)
        seq = f.co.read("audit", {"kind": "adjust"})["items"][0]["seq"]
        self.match()
        f.op = f.act("select", **f.selection)["op"]
        f.co.command(self.quote())
        plan = f.detail()["plans"][0]
        self.post("correct", target_seq=seq, replacement=dict(adjustment, difference_minor=0), reason="oprava")
        self.http_command(f.cmd("reserve", rev=plan["rev"], consent_hash=plan["consent_hash"]), 422)
        self.assertFalse(f.detail()["tickets"])
        self.check_match(False)
        self.match()
        self.check_match(True)

    def test_prepare_after_backdated_deposit(self):
        self.match()
        self.f.reserve()
        self.deposit()
        self.http_command(self.f.cmd("prepare", 0, method="manual"), 422)
        self.assertTrue(self.f.detail()["revoked"])
        self.assertTrue(all(t["submission"] == "planned" for t in self.f.detail()["tickets"]))

    def test_intent_after_backdated_deposit(self):
        self.match()
        self.f.ready(intent=False)
        self.deposit()
        t = self.f.detail()["tickets"][0]
        cmd = self.f.cmd("intent", 0, declared_minor=t["planned_minor"], declared_odds=t["planned_odds"],
                         consent_hash=self.f.consent)
        self.http_command(cmd, 422)
        self.assertIsNone(self.f.detail()["tickets"][0]["attempt_id"])

    def test_accept_and_refund_remain_recordable(self):
        f = self.f
        self.match()
        f.ready()
        self.deposit()
        t = f.detail()["tickets"][0]
        stake = t["planned_minor"]
        f.accept(0, stake, t["planned_odds"])
        decision = f.act("decision", 0, result="void", decided_us=f.clock.us(),
                         cost_minor=stake, evidence=f.evidence("decision"))
        f.act("credit", 0, decision_seq=decision["seq"], cost_minor=stake, gross_minor=stake,
              fee_minor=0, credited_us=f.clock.us(), evidence=f.evidence("refund"))
        self.assertFalse(self.account()["open_cost"])
        self.check_match(False)
        self.match(f.clock.us())
        self.check_match(True)

    def test_existing_database_replay_net_zero_and_later_cash(self):
        other = self.account(self.f.accounts[1])
        match = self.match()
        move = self.deposit()
        self.f.co.close()
        self.f.open()
        with self.f.co.store.locked() as db:
            before = db.total_changes
            self.assertTrue(self.f.co.command(match)["duplicate"] and self.f.co.command(move)["duplicate"])
            self.assertEqual(len(PilotLedgerBridge(self.f.co).live_blockers([self.account()["book"]])), 1)
            self.check_match(False)
            self.assertEqual(before, db.total_changes)
            self.assertEqual(db.execute("SELECT reconciled_us FROM accounts WHERE id=?", (self.aid,)).fetchone()[0],
                             self.observed)
        self.post("cash", kind="withdrawal", effective_us=self.observed, amount_minor=self.step)
        self.deposit(1)
        self.check_match(True)
        self.assertTrue(other == self.account(self.f.accounts[1]))

    def test_older_match_does_not_replace_newer_one(self):
        self.match()
        self.deposit(0)
        self.post("reconcile", statement_minor=self.account()["cash"] - self.step,
                  observed_us=self.observed - 1, reason="starší výpis")
        self.check_match(False)
        self.match()
        self.check_match(True)
        self.post("cash", kind="withdrawal", effective_us=self.observed, amount_minor=self.step)
        self.check_match(False)  # znovu sedí iba prvý výpis s týmto časom

    def test_moving_a_payment_across_the_cutoff_changes_only_the_historical_sum(self):
        self.deposit()
        self.match()
        before = self.account()["cash"]
        seq = self.f.co.read("audit", {"kind": "cash"})["items"][0]["seq"]
        payment = dict(kind="deposit", amount_minor=self.step, effective_us=self.observed + 1)
        self.post("correct", target_seq=seq, replacement=payment, reason="čas")
        self.assertTrue(self.account()["cash"] == before)
        self.check_match(False)
        self.match(self.f.clock.us())
        self.check_match(True)

    def test_activation_needs_current_match(self):
        self.match()
        self.post("account_status", status="paused", reason="pauza")
        self.deposit()
        with self.assertRaises(BetError) as denied:
            self.post("account_status", status="active", reason="pokračovanie")
        self.assertEqual(denied.exception.code, "not_actionable")
        self.match()
        self.post("account_status", status="active", reason="pokračovanie")
        self.check_match(True)

    def test_unrelated_pair_excludes_disputed_capital(self):
        expected = sum(self.account(aid)["cash"] for aid in self.f.accounts)
        self.aid = configure(self.f.co.store, "fortuna", self.observed - 1)
        self.match()
        self.deposit()
        self.f.reserve()
        self.assertTrue(self.f.detail()["plans"][0]["rules"]["bankroll_minor"] == expected)

    def test_imported_match_and_reconfirmation_at_same_time(self):
        def confirm():
            units, cents = divmod(self.account()["cash"], 100)
            csv = f"Dátum;Typ;Zostatok\n14.12.2026 12:00:01;Zostatok;{units},{cents:02d}\n"
            payload = dict(account=self.aid, bookmaker=self.account()["book"], filename="statement.csv",
                           content_base64=base64.b64encode(csv.encode()).decode())
            preview = self.f.co.statement_preview(payload)
            snapshot, = preview["balance_snapshots"]
            self.assertEqual(snapshot["observed_us"], self.observed)
            confirmation = dict(row_id=snapshot["row_id"], confirmed=True, reason="výpis")
            result = self.f.co.statement_confirm(dict(payload, preview_id=preview["preview_id"], selections=[],
                confirmed=True, request_id=str(uuid.uuid4()), confirm_balance_reconcile=confirmation))
            self.assertTrue(result["balance_reconcile"]["matched"])

        confirm()
        self.deposit()
        self.check_match(False)
        confirm()
        self.check_match(True)

    def test_automatic_sync_restores_match_after_backdated_entry(self):
        from ..execution.pilot_store import PilotStore
        from ..execution.tests_r46_sync import verified_check

        self.aid = configure(self.f.co.store, "nike", self.observed - 1)
        self.match()
        value = self.account()["cash"]
        self.deposit()
        self.check_match(False)
        with PilotStore(":memory:", env={}, clock=lambda: self.f.clock() - 3) as store:
            store.update_config({"mode": "dry_run"})
            raw = dict(bookmaker="NikeSK", status="logged_in", logged_in=True,
                       checked_at=self.f.clock(), currency="EUR", balance_minor=value)
            session = verified_check(store, raw["bookmaker"], raw, self.f.clock)
            with store.session_action() as owner:
                proof = store.sync_proof(session, owner, 0)
                bridge = PilotLedgerBridge(self.f.co)
                bridge.sync_live_account(session, proof=proof)
                bridge.sync_live_account(session, proof=proof)
        self.assertEqual(self.f.co.read("audit", {"kind": "adjust"})["total"], 1)
        self.check_match(True)

    def test_restore_needs_still_matching_post_restore_evidence(self):
        f = self.f
        copy = f.base / "snapshot"
        schema.backup(f.db, copy)
        f.co.close()
        f.db = f.base / "restored.db"
        schema.restore(copy, f.db, now=self.observed)
        f.open()
        for self.aid in f.accounts:
            self.match()
        self.deposit()
        with self.assertRaises(BetError) as denied:
            f.act("resume", reason="obnova")
        self.assertEqual(denied.exception.code, "invalid_transition")
        self.match()
        f.act("resume", reason="obnova")
        self.assertFalse(f.co.read("overview", {})["restore_pending"])


if __name__ == "__main__":
    unittest.main()
