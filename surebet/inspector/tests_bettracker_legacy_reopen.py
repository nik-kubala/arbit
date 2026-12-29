"""Rozdelenie znovuotvorenej prehry cez skutočnú migráciu, knihu a pilot."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ..execution.pilot_ledger import PilotLedgerBridge, PilotLedgerError
from .redesign import bettracker_schema as schema
from .redesign.bettracker_journal import Transaction
from .redesign.bettracker_store import BetError, BetStore, Ledger
from .redesign.tests_bettracker import _ROWS, _payload, _resolve
from .redesign.tests_bettracker_accounts import us
from .tests_bettracker_history import _acc, _cmd, _cmd_correct, _ev, _ticket_detail
from .tests_bettracker_v2 import configure, request


START = 1_700_000_000_000_000
REOPEN = us(2023, 11, 15)
NEXT = us(2023, 11, 16)
PAID = us(2023, 11, 17)
NOW = us(2023, 11, 18)


def verdict(result, cost, at, **extra):
    return dict(result=result, cost_minor=cost, decided_us=at,
                evidence=_ev(result, at_us=at), **extra)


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
            if mode == "loss":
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
            else:
                result = self.confirm(first, accept, [loss, win], [dict(paid, decision_index=1)])
                self.win_credit = result["credits"][0]
            self.assertEqual(result["basis"], "pending" if mode == "pending" else "settled")
            self.loss = result["decisions"][0]
            self.original = result["seq"], accept
            self.assertEqual(_acc(self.book, self.account)["cash"] - before, 520 if mode == "pending" else 0)
        self.cash = _acc(self.book, self.account)["cash"]
        self.check_split(0, 0, 0, -2000 if mode == "loss" else 520)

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
        self.assertEqual(account["open_cost"], undecided + pending)
        t, = self.book.read("tickets", {"id": self.ticket})["items"]
        self.assertEqual((t["turnover_minor"], t["settled_cost_minor"], t["pnl"]),
                         (2000, 2000 - undecided - pending, pnl))
        for item in (t, _ticket_detail(self.book, self.op)["tickets"][0]):
            self.assertEqual((item["open_minor"], item["pending_cost_minor"]), (undecided, pending))
        positions = self.bridge.open_positions(["FortunaSK"])
        self.assertEqual([(p["open_minor"], p["open_cost_cents"]) for p in positions],
                         [(undecided, undecided + pending)] if undecided else [])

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
