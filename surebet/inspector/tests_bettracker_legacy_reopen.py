"""Rozdelenie znovuotvorenej prehry cez skutočnú migráciu, knihu a pilot."""
import tempfile
import unittest
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from ..execution.pilot_ledger import PilotLedgerBridge, PilotLedgerError
from .redesign import bettracker_receipts as receipts
from .redesign import bettracker_schema as schema
from .redesign.bettracker_journal import Transaction
from .redesign.bettracker_store import BetError, BetStore, Ledger
from .redesign.tests_bettracker import _ROWS, _payload, _resolve
from .redesign.tests_bettracker_accounts import us
from .tests_bettracker_history import _acc, _cmd, _cmd_correct, _ev, _snapshot, _ticket_detail
from .tests_bettracker_v2 import configure, request


START = 1_700_000_000_000_000
REOPEN = us(2023, 11, 15)
NEXT = us(2023, 11, 16)
PAID = us(2023, 11, 17)
NOW = us(2023, 11, 18)


def verdict(result, cost, at, *, ref=None, **extra):
    return dict(result=result, cost_minor=cost, decided_us=at,
                evidence=_ev(ref or f"{result}-{at}", at_us=at), **extra)


def payment(cost, gross, at, ref, **extra):
    return dict(cost_minor=cost, gross_minor=gross, fee_minor=0, credited_us=at,
                evidence=_ev(ref, at_us=at), **extra)


class LegacyReopen(unittest.TestCase):
    def start(self, mode="settled"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = root / "ledger.db"
        accept = dict(external_id="first", accepted_minor=2000, accepted_odds="2.1",
                      accepted_us=START, evidence=_ev("first", at_us=START))
        loss = verdict("lost", 800, REOPEN - 2_000_000)
        win = verdict("won", 1200, REOPEN - 2_000_000)
        paid = payment(1200, 2520, REOPEN - 1_000_000, "won")
        if mode == "ordinary":
            schema.migrate(None, self.path, now=START)
            self.restart(START)
            self.account = configure(self.book, "fortuna", START)
            self.restart()
            detail = _cmd(self.book, "record_external", dict(
                account=self.account, submission="accepted", details=accept,
                snapshot=dict(sport="tennis", home="A", away="B", canonical_market="h2h"),
                native=dict(bookmaker="fortuna", outcome="home", description="test")))["detail"]
            self.op, self.ticket = detail["op"], detail["ticket"]
            self.loss = self.post("decision", loss)
            self.post("credit", dict(paid, decision_seq=self.post("decision", win)))
        else:
            clock = [START // 1_000_000]
            source = root / "v1.db"
            v1 = BetStore(source, now=lambda: clock[0], resolve=_resolve)
            self.addCleanup(_ROWS.pop, ("split-loss", 123.), None)
            payload = _payload(key="split-loss")
            for book in ("fortuna", "tipsport"):
                v1.set_available(book, sum(payload["stakes_eur"]))
            bet, _ = v1.add_bet(payload)
            clock[0] = paid["credited_us"] // 1_000_000
            if mode in ("loss", "pair"):
                v1.settle(bet["id"], ["lost", "lost"], True)
            elif mode != "pending":
                v1.settle(bet["id"], [dict(result="won", actual_payout_eur=25.2), dict(result="lost")], True)
            ddl = schema._V2_DDL
            if mode == "old":
                ddl = tuple(sql.replace(",'monacobet'", "") for sql in ddl)
                self.assertNotEqual(ddl, schema._V2_DDL)
            with patch.object(schema, "_V2_DDL", ddl):
                schema.migrate(source, self.path, now=REOPEN - 1)
            self.restart()
            self.op = self.book.read("operations")["items"][0]["id"]
            first, second = _ticket_detail(self.book, self.op)["tickets"]
            self.ticket, self.account = first["id"], first["account"]
            before = _acc(self.book, self.account)["cash"]
            self.confirm(second, dict(accept, external_id="second", accepted_minor=2100, accepted_odds="2"),
                         [verdict("lost", 2100, REOPEN - 1_000_000)], [])
            if mode == "loss":
                result = self.confirm(first, accept, [dict(loss, cost_minor=2000)], [])
            elif mode == "pair":
                result = self.confirm(first, accept, [
                    loss, verdict("lost", 1200, REOPEN - 2_000_000, ref="other")], [])
                self.other = result["decisions"][1]
            else:
                result = self.confirm(first, accept, [loss, win], [dict(paid, decision_index=1)])
                self.win_credit = result["credits"][0]
            self.assertEqual(result["basis"], "pending" if mode == "pending" else "settled")
            self.loss = result["decisions"][0]
            self.original = result["seq"], accept
            self.assertEqual(_acc(self.book, self.account)["cash"] - before, 520 if mode == "pending" else 0)
        self.cash = _acc(self.book, self.account)["cash"]
        self.check_split(0, 0, 0, -2000 if mode in ("loss", "pair") else 520)

    def restart(self, now=NOW):
        if hasattr(self, "book"):
            self.book.close()
        self.book = self.enterContext(Ledger(self.path, now=lambda: now))
        self.bridge = PilotLedgerBridge(self.book)

    def confirm(self, ticket, accept, decisions, credits):
        cmd = request("legacy_confirm", dict(ticket=ticket["id"], accept=accept,
                      decisions=decisions, credits=credits), ticket=ticket["version"],
                      op=_ticket_detail(self.book, self.op)["version"],
                      accounts={ticket["account"]: _acc(self.book, ticket["account"])["version"]})
        return self.book.apply("owner", cmd)["detail"]

    def post(self, action, fields):
        return _cmd(self.book, action, fields, op=self.op, ticket=self.ticket)["detail"]["seq"]

    def credit_request(self, credit):
        detail = _ticket_detail(self.book, self.op)
        return request("credit", dict(credit, op=self.op, ticket=self.ticket), op=detail["version"],
                       ticket=detail["tickets"][0]["version"],
                       accounts={self.account: _acc(self.book, self.account)["version"]})

    def reopen(self, result, cost):
        fields = verdict(result, cost, REOPEN, reopens_seq=self.loss, debit_minor=0, debited_us=REOPEN)
        self.reversal = self.post("decision", fields), fields
        return self.reversal[0]

    def check_split(self, undecided, pending, received, pnl):
        account = _acc(self.book, self.account)
        self.assertEqual(account["cash"] - self.cash, received)
        self.assertEqual(account["held"], 0)
        self.assertEqual(account["open_cost"], undecided + pending)
        t, = self.book.read("tickets", {"id": self.ticket})["items"]
        self.assertEqual((t["turnover_minor"], t["settled_cost_minor"], t["pnl"]),
                         (2000, 2000 - undecided - pending, pnl))
        for item in (t, _ticket_detail(self.book, self.op)["tickets"][0]):
            self.assertEqual((item["open_minor"], item["pending_cost_minor"]), (undecided, pending))
        positions = self.bridge.open_positions(["FortunaSK"])
        self.assertEqual([(p["open_minor"], p["open_cost_cents"]) for p in positions],
                         [(undecided, undecided + pending)] if undecided else [])

    def measures(self):
        account = _acc(self.book, self.account)
        t, = self.book.read("tickets", {"id": self.ticket})["items"]
        op = _ticket_detail(self.book, self.op)
        values = (account["cash"] - self.cash, account["held"], account["open_cost"],
                  t["accepted_minor"], t["settled_cost_minor"], t["pnl"],
                  op["tickets"][0]["open_minor"], t["pending_cost_minor"],
                  op["exposure"]["open_stake_minor"])
        self.assertTrue(all(type(v) is int for v in values))
        return values

    def denied(self, action):
        before = _snapshot(self.book, self.op)
        alerts = self.book.read("overview")["alerts"]
        with self.assertRaises(BetError) as err:
            action()
        self.assertEqual(err.exception.status, 409)
        self.assertTrue(_snapshot(self.book, self.op) == before)
        self.assertTrue(self.book.read("overview")["alerts"] == alerts)

    def resize(self, cost):
        target, original = self.original
        return _cmd_correct(self.book, target, original["evidence"], dict(original, accepted_minor=cost))

    def shorten_other(self):
        shorter = verdict("lost", 900, REOPEN - 2_000_000, ref="other")
        return _cmd_correct(self.book, self.other, shorter["evidence"], shorter)

    def test_pinned_split_keeps_each_legacy_ticket_separate(self):
        for mode in ("settled", "pending"):
            with self.subTest(mode=mode):
                self.start(mode)
                self.reopen("lost", 200)
                self.post("decision", verdict("void", 300, NEXT))
                second = _ticket_detail(self.book, self.op)["tickets"][1]
                change = verdict("lost", 1700, REOPEN, reopens_seq=second["decisions"][0]["credit_seq"],
                                 debit_minor=0, debited_us=REOPEN)
                _cmd(self.book, "decision", change, op=self.op, ticket=second["id"])
                pin = self.book.read("overview")["last_seq"]
                self.post("decision", verdict("lost", 300, NEXT))
                _cmd(self.book, "decision", verdict("lost", 400, NEXT), op=self.op, ticket=second["id"])
                self.assertEqual(_ticket_detail(self.book, self.op)["exposure"]["open_stake_minor"], 300)
                old, = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"]
                self.assertEqual([(t["open_minor"], t["pending_cost_minor"]) for t in old["tickets"]],
                                 [(300, 300), (400, 0)])
                self.assertEqual(old["exposure"]["open_stake_minor"], 1000)

    def test_old_loss_and_raised_acceptance_require_manual_review(self):
        self.start("pair")
        self.reopen("void", 300)
        loss = verdict("lost", 500, NEXT)

        # Starý zapisovač považoval samostatnú prehru za pôvodnú aj pri
        # prehratí po zvýšení prijatej istiny. Simuluj iba vznik starej knihy.
        def old_part(tx, ticket, events, fields, extra_data):
            return not fields.get("reopens_seq")

        with patch.object(receipts, "_settled_part", old_part):
            seq = self.post("decision", loss)
            pin = self.book.read("overview")["last_seq"]
            self.resize(2300)
        self.restart()
        end = self.book.read("overview")["last_seq"]
        self.assertEqual(self.measures(), (0, 0, 800, 2300, 1700, -1700, 500, 300, 800))
        parts = _ticket_detail(self.book, self.op)["tickets"][0]["decisions"]
        pending, = [d for d in parts if not d["credited"]]
        credit = payment(300, 300, PAID, "late", decision_seq=pending["seq"])
        opening = verdict("lost", 1500, REOPEN - 2_000_000, ref="other")
        corrections = {
            "loss": lambda: _cmd_correct(self.book, seq, loss["evidence"], loss),
            "accept": lambda: self.resize(2000),
            "opening": lambda: _cmd_correct(self.book, self.other, opening["evidence"], opening),
        }

        def state():
            with self.assertRaises(PilotLedgerError) as err:
                self.bridge.open_positions(["FortunaSK"])
            self.assertEqual(err.exception.code, "invalid_ticket_split")
            alerts = self.book.read("overview")["alerts"]
            self.assertEqual([a["amount_at_risk_minor"] for a in alerts if a.get("ticket_id") == self.ticket
                              and a["reason"] == "credit_pending"], [300])
            pins = [self.book.read("operations", {"id": self.op, "as_of_seq": at}) for at in (pin, end)]
            self.assertEqual([p["items"][0]["exposure"]["open_stake_minor"] for p in pins], [800, 800])
            return _snapshot(self.book, self.op), alerts, pins

        before = state()
        for order in permutations(corrections):
            with self.subTest(order=order):
                for key in order:
                    with self.assertRaises(BetError) as err:
                        corrections[key]()
                    self.assertEqual((err.exception.status, err.exception.code), (409, "invalid_transition"))
                    self.assertTrue(state() == before)
        self.denied(lambda: self.post("credit", credit))
        self.denied(lambda: _cmd(self.book, "close", {}, op=self.op))
        self.assertTrue(state() == before)

    def test_incomplete_opening_never_funds_a_new_part(self):
        for mode in ("settled", "pair"):
            for first in ("void", "lost"):
                with self.subTest(mode=mode, first=first):
                    self.start(mode)
                    if mode == "settled":
                        self.resize(2300)
                        expected = (0, 0, 0, 2300, 2000, 520, 0, 0, 0)
                    else:
                        self.shorten_other()
                        expected = (0, 0, 0, 2000, 1700, -1700, 0, 0, 0)
                    parts = _ticket_detail(self.book, self.op)["tickets"][0]["decisions"]
                    self.assertEqual(self.measures(), expected)
                    # Ani presná zhoda s medzerou nedokazuje pôvod chýbajúcej časti.
                    self.denied(lambda: self.post("decision", verdict(first, 300, NEXT)))
                    for part in parts:
                        debit = 2520 if part["result"] == "won" else 0
                        change = verdict(first, 500, NEXT, reopens_seq=part["credit_seq"],
                                         debit_minor=debit, debited_us=NEXT)
                        self.denied(lambda: self.post("decision", change))
                    self.denied(lambda: _cmd(self.book, "close", {}, op=self.op))
                    self.assertEqual(self.measures(), expected)
                    with self.assertRaises(PilotLedgerError) as err:
                        self.bridge.open_positions(["FortunaSK"])
                    self.assertEqual(err.exception.code, "invalid_ticket_split")

    def old_verdict(self, part=None):
        """Staršia v2 dovolila reverz aj samostatný verdikt pri neúplnom importe."""
        with self.book.locked(write=True) as db:
            tx = Transaction(db, "owner", request("decision", {}), NOW)
            data = dict(op=self.op, ticket=self.ticket, result="void", cost_minor=300, decided_us=NEXT)
            if part:
                net = 2520 if part["result"] == "won" else 0
                cost = part["cost_minor"]
                data.update(result="lost", cost_minor=cost - (100 if net else 300),
                            reopens_seq=part["credit_seq"], reopen_reversed=True,
                            debit_minor=net, debited_us=NEXT)
            seq = tx.event("decision", data, op=self.op, ticket=self.ticket, account=self.account,
                           effective_us=NEXT, evidence=_ev(f"old-{data['cost_minor']}", at_us=NEXT))
            if part:
                tx.entry(seq, self.account, self.ticket, kind="correction_reversal", cash=-net,
                         open_cost=cost, settled_cost=-cost, pnl=cost - net)
                tx.entry(seq, self.account, self.ticket, kind="credit", open_cost=-data["cost_minor"],
                         settled_cost=data["cost_minor"], pnl=-data["cost_minor"])
                db.execute("DELETE FROM payments WHERE event_seq=?", (part["credit_seq"],))
                db.execute("INSERT INTO payments VALUES (?,?,?,?)", (self.account, f"loss:{seq}", seq, seq))
            tx.finish()
            db.execute("INSERT INTO commands VALUES (?, 'owner', ?, ?, '{}')", (tx.request_id, "0" * 64, NOW))
        return seq

    def test_old_mixed_remainder_blocks_both_orders_and_late_credit(self):
        for mode in ("settled", "pair"):
            for first in ("void", "lost", "credit"):
                with self.subTest(mode=mode, first=first):
                    self.start(mode)
                    if mode == "settled":
                        self.resize(2300)
                        expected = (-2520, 0, 400, 2300, 1600, -1600, 400, 0, 400)
                    else:
                        self.shorten_other()
                        expected = (0, 0, 300, 2000, 1400, -1400, 300, 0, 300)
                    parts = _ticket_detail(self.book, self.op)["tickets"][0]["decisions"]
                    self.old_verdict(parts[0])
                    if mode == "settled":
                        self.old_verdict(parts[1])
                    self.restart()
                    self.assertEqual(self.measures(), expected)
                    if first == "credit":
                        pending = self.old_verdict()
                        credit = payment(300, 300, PAID, "late", decision_seq=pending)
                        self.denied(lambda: self.post("credit", credit))
                        alerts = self.book.read("overview")["alerts"]
                        self.assertTrue(any(a["reason"] == "credit_pending" for a in alerts))
                        continue
                    cost = expected[2] if first == "void" else 300
                    self.denied(lambda: self.post("decision", verdict(first, cost, PAID)))
                    self.assertEqual(self.measures(), expected)

    def test_gap_cannot_reclassify_an_existing_payment_or_pending_part(self):
        for mode in ("settled", "pair"):
            for first in ("void", "lost"):
                with self.subTest(mode=mode, first=first):
                    self.start(mode)
                    self.reopen("lost", 200)
                    for result in (first, "lost" if first == "void" else "void"):
                        seq = self.post("decision", verdict(result, 300, NEXT))
                        if result == "void":
                            refund = seq
                    pnl = 820 if mode == "settled" else -1700
                    self.assertEqual(self.measures(), (0, 0, 300, 2000, 1700, pnl, 0, 300, 300))
                    change = self.shorten_other if mode == "pair" else lambda: self.resize(2300)
                    self.denied(change)
                    for rows in (self.book.read("overview")["alerts"], self.book.read("actions")["items"]):
                        alerts = [a for a in rows if a.get("ticket_id") == self.ticket
                                  and a["reason"] == "credit_pending"]
                        self.assertEqual([a["amount_at_risk_minor"] for a in alerts], [300])
                    paid = payment(300, 300, PAID, "refund", decision_seq=refund)
                    cmd = self.credit_request(paid)
                    self.book.apply("owner", cmd)
                    self.denied(change)
                    self.assertTrue(self.book.apply("owner", cmd)["duplicate"])
                    self.assertEqual(self.measures(), (300, 0, 0, 2000, 2000, pnl, 0, 0, 0))
                    self.resize(2000)
                    self.resize(2000)
                    self.check_split(0, 0, 300, pnl)

    def test_opening_gap_requires_correction_of_the_documented_part(self):
        self.start("pair")
        self.shorten_other()
        pin = self.book.read("overview")["last_seq"]
        before = _ticket_detail(self.book, self.op)
        self.resize(2000)
        original = verdict("lost", 1200, REOPEN - 2_000_000, ref="other")
        _cmd_correct(self.book, self.other, original["evidence"], original)
        self.check_split(0, 0, 0, -2000)
        self.restart()
        old = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"][0]
        self.assertEqual(old["tickets"][0]["open_minor"], 0)
        self.assertEqual(old["exposure"], before["exposure"])
        self.loss = _ticket_detail(self.book, self.op)["tickets"][0]["decisions"][0]["seq"]
        self.reopen("lost", 500)
        self.denied(lambda: self.post("decision", verdict("lost", 300, NEXT, ref="other")))
        self.post("decision", verdict("lost", 300, NEXT))
        self.check_split(0, 0, 0, -2000)

    def test_missing_opening_credit_cannot_create_negative_open_cost(self):
        self.start("loss")
        void = verdict("void", 2000, REOPEN)
        self.denied(lambda: _cmd_correct(self.book, self.loss, void["evidence"], void))
        self.check_split(0, 0, 0, -2000)

    def test_missing_booked_reversal_cannot_fund_a_verdict_or_credit(self):
        self.start("old")
        entry = Transaction.entry

        def missing_cost(tx, *args, **kwargs):
            entry(tx, *args, **dict(kwargs, open_cost=0))

        with patch.object(Transaction, "entry", missing_cost):
            refund = self.reopen("void", 300)
        self.restart()
        credit = payment(300, 300, PAID, "refund", decision_seq=refund)
        with self.subTest("kredit bez obnovenej istiny"):
            self.denied(lambda: self.post("credit", credit))
        with self.subTest("nepriama oprava cez skorší doklad"):
            self.denied(lambda: self.resize(2000))
        self.denied(lambda: self.post("decision", verdict("void", 500, NEXT)))
        seq, change = self.reversal
        _cmd_correct(self.book, seq, change["evidence"], change)
        self.check_split(500, 300, 0, 1320)

    def test_credit_only_history_preserves_booked_exposure(self):
        self.start("old")
        self.post("decision", verdict("lost", 900, REOPEN, reopens_seq=self.win_credit,
                                      debit_minor=2520, debited_us=REOPEN))
        refund = self.post("decision", verdict("void", 300, NEXT))
        credit = payment(300, 300, PAID, "refund", decision_seq=refund)
        entry = Transaction.entry

        def old_credit(tx, *args, **kwargs):
            entry(tx, *args, **dict(kwargs, cash=0, open_cost=0))

        # Starý zápis po reverze kreditu: platba aj istina zostali mimo knihy.
        with patch.object(Transaction, "entry", old_credit):
            seq = self.post("credit", credit)
        pin = self.book.read("overview")["last_seq"]
        before = _ticket_detail(self.book, self.op)
        self.assertEqual(before["tickets"][0]["open_minor"], 300)
        self.restart()
        with self.assertRaises(PilotLedgerError) as err:
            self.bridge.open_positions(["FortunaSK"])
        self.assertEqual(err.exception.code, "invalid_ticket_split")
        reverse = verdict("lost", 300, PAID + 1, reopens_seq=seq, debit_minor=300, debited_us=PAID + 1)
        self.denied(lambda: self.post("decision", reverse))
        self.denied(lambda: self.resize(2000))
        _cmd_correct(self.book, seq, credit["evidence"], credit)
        self.check_split(0, 0, -2220, -1700)
        old = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"][0]
        self.assertEqual(old["tickets"][0]["open_minor"], 300)
        self.assertEqual(old["exposure"], before["exposure"])

    def days(self, **filters):
        report = self.book.read("report", {"account": self.account, "period": "day",
                                "from": START, "to": NOW, **filters})
        return [(a["turnover"], a["settled_cost"], a["pnl"], a["cash"] - self.cash,
                 a["capital"] - self.cash) for b in report["buckets"] for a in b["accounts"]]

    def split(self, loss_first=False):
        pin = self.book.read("overview")["last_seq"]
        if loss_first:
            self.reopen("lost", 500)
            self.check_split(300, 0, 0, 820)
            fields = verdict("void", 300, NEXT)
            pay_for = self.post("decision", fields)
            rest = pay_for
        else:
            pay_for = self.reopen("void", 300)
            self.check_split(500, 300, 0, 1320)
            fields = verdict("lost", 500, NEXT)
            rest = self.post("decision", fields)
        self.check_split(0, 300, 0, 820)
        with self.assertRaises(BetError) as denied:
            _cmd(self.book, "close", {}, op=self.op)
        self.assertEqual(denied.exception.code, "invalid_transition")
        credit = payment(300, 300, PAID, "void", decision_seq=pay_for)
        cmd = self.credit_request(credit)
        seq = self.book.apply("owner", cmd)["detail"]["seq"]
        self.check_split(0, 0, 300, 820)
        initial = (2000, 2000, 520, 0, 0)
        self.assertEqual(self.days(as_of_seq=pin), [initial] + [(0, 0, 0, 0, 0)] * 3)
        days = [initial, (0, -300, 300, 0, 300) if loss_first else (0, -800, 800, 0, 800),
                (0, 0, 0, 0, 300) if loss_first else (0, 500, -500, 0, 300), (0, 300, 0, 300, 300)]
        self.assertEqual(self.days(), days)
        final = self.book.read("overview")["last_seq"]
        self.restart()
        self.assertTrue(self.book.apply("owner", cmd)["duplicate"])
        self.assertEqual(self.book.read("overview")["last_seq"], final)
        self.check_split(0, 0, 300, 820)
        for target, replacement in ((seq, credit), (rest, fields), self.reversal, self.original):
            _cmd_correct(self.book, target, replacement["evidence"], replacement)
            self.check_split(0, 0, 300, 820)
            self.assertEqual(self.days(), days)
        self.assertEqual(self.days(as_of_seq=final), days)
        detail = self.book.read("operations", {"id": self.op, "as_of_seq": final})["items"][0]
        self.assertEqual(detail["tickets"][0]["open_minor"], 0)
        _cmd(self.book, "close", {}, op=self.op)

    def test_void_then_loss(self):
        self.start()
        self.split()

    def test_loss_then_void_old_v2(self):
        self.start("old")
        self.split(loss_first=True)

    def test_early_payment_then_loss(self):
        for mode in ("settled", "ordinary", "pending"):
            with self.subTest(mode=mode):
                self.start(mode)
                refund = self.reopen("void", 300)
                self.post("credit", payment(300, 300, REOPEN, "early", decision_seq=refund))
                self.check_split(500, 0, 300, 1320)
                self.post("decision", verdict("lost", 500, NEXT))
                self.check_split(0, 0, 300, 820)
                _cmd(self.book, "close", {}, op=self.op)

    def test_several_parts_paid_out_of_order_then_debited(self):
        self.start()
        self.reopen("lost", 200)
        first = self.post("decision", verdict("void", 300, NEXT))
        second = self.post("decision", verdict("won", 200, NEXT))
        self.post("decision", verdict("lost", 100, NEXT))
        self.check_split(0, 500, 0, 1020)
        credit = dict(payment(200, 420, PAID, "second", decision_seq=second), fee_minor=20)
        paid = self.post("credit", credit)
        self.check_split(0, 300, 400, 1220)
        self.post("credit", payment(300, 300, PAID, "first", decision_seq=first))
        self.check_split(0, 0, 700, 1220)
        self.post("decision", verdict("lost", 200, PAID + 1, reopens_seq=paid,
                                      debit_minor=400, debited_us=PAID + 1))
        self.check_split(0, 0, 300, 820)

    def test_full_loss_reopened(self):
        self.start()
        refund = self.reopen("void", 800)
        self.check_split(0, 800, 0, 1320)
        self.post("credit", payment(800, 800, PAID, "all", decision_seq=refund))
        self.check_split(0, 0, 800, 1320)

    def reopen_refund(self):
        self.start("loss")
        # Z pôvodnej prehry ostane 1200. Druhý reverz vráti celú istinu
        # refundácie (800), hoci sa po poplatku odpíše iba 780.
        refund = self.reopen("void", 800)
        paid = self.post("credit", dict(payment(800, 800, NEXT, "refund", decision_seq=refund),
                                        fee_minor=20))
        self.check_split(1200, 0, 780, -20)
        self.post("decision", verdict("lost", 300, NEXT + 1, reopens_seq=paid,
                                      debit_minor=780, debited_us=NEXT + 1))
        self.check_split(1700, 0, 0, -300)

    def test_refund_reopened_then_remainder_paid(self):
        self.reopen_refund()
        rest = self.post("decision", verdict("void", 1700, NEXT + 2))
        self.check_split(0, 1700, 0, -300)
        pin = self.book.read("overview")["last_seq"]
        history = self.days()
        credit = dict(payment(1700, 1700, PAID, "rest", decision_seq=rest), fee_minor=10)
        cmd = self.credit_request(credit)
        self.book.apply("owner", cmd)
        self.check_split(0, 0, 1690, -310)
        last = self.book.read("overview")["last_seq"]
        self.restart()
        self.assertTrue(self.book.apply("owner", cmd)["duplicate"])
        self.assertEqual(self.book.read("overview")["last_seq"], last)
        seq, first = self.reversal
        for at in (REOPEN + 1, REOPEN):
            change = _cmd_correct(self.book, seq, first["evidence"], dict(first, decided_us=at))
            self.assertEqual(change["detail"]["replayed"], 4)
            self.check_split(0, 0, 1690, -310)
        self.restart()
        self.assertEqual(self.days(as_of_seq=pin), history)
        old = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"][0]
        self.assertEqual(old["tickets"][0]["pending_cost_minor"], 1700)
        self.assertEqual(old["exposure"]["open_stake_minor"], 1700)
        self.check_split(0, 0, 1690, -310)

    def test_refund_reopened_then_remainder_lost(self):
        self.reopen_refund()
        self.post("decision", verdict("lost", 1700, PAID))
        self.check_split(0, 0, 0, -2000)

    def test_remainders_from_two_reversed_credits(self):
        self.start()
        refund = self.reopen("void", 500)
        paid = self.post("credit", dict(payment(500, 500, NEXT, "refund", decision_seq=refund),
                                        fee_minor=20))
        self.post("decision", verdict("lost", 200, NEXT + 1, reopens_seq=paid,
                                      debit_minor=480, debited_us=NEXT + 1))
        self.check_split(600, 0, 0, 1120)
        self.post("decision", verdict("lost", 400, NEXT + 2, reopens_seq=self.win_credit,
                                      debit_minor=2520, debited_us=NEXT + 2))
        self.check_split(1400, 0, -2520, -600)
        rest = self.post("decision", verdict("void", 1400, NEXT + 3))
        self.check_split(0, 1400, -2520, -600)
        self.post("credit", payment(1400, 1400, PAID, "rest", decision_seq=rest))
        self.check_split(0, 0, -1120, -600)

    def test_dispute_and_attestation_do_not_consume_reopened_cost(self):
        self.start()
        self.reopen("lost", 500)
        self.post("decision", verdict("lost", 300, NEXT, reopens_seq=self.win_credit,
                                      debit_minor=0, debited_us=NEXT))
        weak = _ev("weak", "operator_attestation", NEXT)
        self.post("decision", dict(verdict("lost", 300, NEXT), evidence=weak))
        self.check_split(300, 0, 0, 820)
        refund = self.post("decision", verdict("void", 300, NEXT))
        credit = payment(300, 300, PAID, "void", decision_seq=refund)
        with self.assertRaises(BetError):
            self.post("credit", dict(credit, evidence=weak))
        self.check_split(0, 300, 0, 820)
        self.post("credit", credit)
        self.check_split(0, 0, 300, 820)
        with self.assertRaises(BetError):
            _cmd(self.book, "close", {}, op=self.op)

    def test_old_inconsistent_entries_stay_blocked_until_explicit_correction(self):
        self.start("old")
        refund = self.reopen("void", 300)
        loss = verdict("lost", 500, NEXT)
        # Starý writer pri tejto samostatnej prehre zapísal nulový pohyb istiny.
        entry = Transaction.entry

        def old_entry(tx, *args, **kwargs):
            entry(tx, *args, **dict(kwargs, open_cost=0))

        with patch.object(Transaction, "entry", old_entry):
            target = self.post("decision", loss)
        self.post("credit", payment(300, 300, PAID, "void", decision_seq=refund))
        pin = self.book.read("overview")["last_seq"]
        prior = self.days()
        self.restart()
        with self.assertRaises(PilotLedgerError) as error:
            self.bridge.open_positions(["FortunaSK"])
        self.assertEqual(error.exception.code, "invalid_ticket_split")
        with self.assertRaises(BetError):
            _cmd(self.book, "close", {}, op=self.op)
        self.assertEqual(self.book.read("overview")["last_seq"], pin)
        detail = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"][0]
        self.assertEqual(detail["tickets"][0]["open_minor"], 500)
        _cmd_correct(self.book, target, loss["evidence"], loss)
        self.assertEqual(self.days(as_of_seq=pin), prior)
        old = self.book.read("operations", {"id": self.op, "as_of_seq": pin})["items"][0]
        self.assertEqual(old["tickets"][0]["open_minor"], 500)
        self.assertEqual(old["exposure"], detail["exposure"])
        self.check_split(0, 0, 300, 820)


if __name__ == "__main__":
    unittest.main()
