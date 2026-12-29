"""§15.1–2 end-to-end história: v1 migrácia do skutočného v2 Ledger + kniha.

Spustenie (izolovaný Main strom, offline, bez hardcoded ciest v tele):

    PYTHONPATH=<main-root> python -B -m surebet.inspector.tests_bettracker_history

alebo priamo skriptom (parent ho nájde cez PYTHONPATH Mainu):

    PYTHONPATH=<main-root> python -B <tento-súbor>

Scenáre:
A) v1 settled výhra (skutočné časy prijatia/výplaty) -> migrate -> Ledger:
   legacy_confirm s dôkazom, replay aj druhý kredit bez druhého cash pohybu,
   v1 súbor nezmenený (sha256 pred/po).
B) integrovaný §15.2: 100 € -> hold 20 € -> unknown (žiadny obrat) ->
   prijatých 18 € pri inom kurze (C/H/O=82/0/18, obrat 18, review) ->
   decision K=8, credit refund 8 (P=8,F=0), decision zvyšok K=10,
   credit cash_out P=7 F=1 -> C=96, O=0, P/L=-4, ROI, obrat stále 18 ->
   correct druhého kreditu P 7->8 -> C=97, P/L=-3, audit ostal ->
   report pin pred/po (as_of_seq) sa nezmení spätne.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

# --- importy z Main stromu cez PYTHONPATH (žiadne hardcoded cesty) ---------
from surebet.inspector.tests_bettracker_flow import Flow
from surebet.inspector import tests_betproof as feed
from surebet.inspector.redesign.bettracker_schema import migrate
from surebet.inspector.redesign.bettracker_store import BetError, BetStore, Ledger
from surebet.inspector.redesign.tests_bettracker import _payload, _resolve, _expect
from surebet.inspector.tests_bettracker_v2 import configure, request


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _acc(ledger, acc_id):
    view = ledger.read("overview", {})
    return next(a for a in view["accounts"] if a["id"] == acc_id)


def _ticket_detail(ledger, op_id):
    return ledger.read("operations", {"id": op_id})["items"][0]


def _expect_code(fn, code, status=None):
    try:
        fn()
    except BetError as exc:
        assert exc.code == code, (code, exc.code, exc.message)
        if status is not None:
            assert exc.status == status, (status, exc.status)
        return exc
    raise AssertionError(f"čakal BetError {code}")


def _cmd(ledger, action, data, *, op=None, ticket=None):
    """Príkaz s čerstvými expected verziami z overview/detail (ako Flow.cmd)."""
    view = ledger.read("overview", {})
    expected = dict(control=view["control"],
                    accounts={a["id"]: a["version"] for a in view["accounts"]})
    data = dict(data)
    if op is not None or ticket is not None:
        detail = _ticket_detail(ledger, op) if op else None
        if detail is not None:
            expected["op"] = detail["version"]
            data.setdefault("op", op)
        if ticket is not None:
            t = next(x for x in detail["tickets"] if x["id"] == ticket)
            expected["ticket"] = t["version"]
            data.setdefault("ticket", ticket)
    return ledger.apply("owner", request(action, data, **expected))


def _ev(ref, typ="account_history", at_us=0):
    return dict(type=typ, reference=ref, at_us=at_us)


# --------------------------------------------------------------------- §15.1

def _cmd_correct(ledger, target_seq, evidence, replacement):
    """correct bez op/ticket v data (identitu odvodí preflight z cieľového eventu)."""
    view = ledger.read("overview", {})
    # ticket/op nájdi cez audit bez filtra nie je možné; použi detail z overview operácií
    op_id = ledger.read("operations", {})["items"][0]["id"]
    detail = _ticket_detail(ledger, op_id)
    t = detail["tickets"][0]
    return ledger.apply("owner", request("correct", {
        "target_seq": target_seq, "reason": "oprava výplaty",
        "replacement": replacement, "evidence": evidence,
    }, control=view["control"], op=detail["version"], ticket=t["version"],
        accounts={a["id"]: a["version"] for a in view["accounts"]}))

def test_v1_settled_win_migration(tmp: Path):
    clock = [1_700_000_000.0]
    v1_path = tmp / "v1.sqlite3"
    store = BetStore(v1_path, now=lambda: clock[0], resolve=_resolve)
    # Fortuna 200 €, Tipsport 100 € (rovnaké čísla ako §14/15.1)
    store.set_available("fortuna", 200.0, "test")
    store.set_available("tipsport", 100.0)
    bet, created = store.add_bet(_payload(
        key="opp-hist", episode=123.0, client_request_id="req-hist",
        stakes=(20.0, 21.0)))
    assert created and bet["status"] == "pending"
    # skutočné časy: prijatie o +10 s, vyhodnotenie/výplata o +3600 s
    # (BetStore.settle sám nemá accepted čas; výplata je settled_at).
    clock[0] = 1_700_000_010.0
    accepted_s = clock[0]
    clock[0] = 1_700_003_600.0
    settled = store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], True)
    assert settled["status"] == "settled" and settled["result"] == "won"
    assert settled["actual_profit_eur"] == 1.0
    assert settled["settled_at"] == 1_700_003_600.0
    bals = store.balances()["balances"]
    assert bals["fortuna"]["balance_eur"] == 222.0, bals["fortuna"]
    assert bals["tipsport"]["balance_eur"] == 79.0, bals["tipsport"]

    v1_before = _sha(v1_path)
    v2_path = tmp / "v2.db"
    now_us = int(1_700_010_000 * 1_000_000)
    report = migrate(v1_path, v2_path, now=now_us)
    assert _sha(v1_path) == v1_before, "migrácia nesmie zmeniť v1 súbor"
    assert report["source_kind"] == "sqlite"
    assert report["totals"]["settled"] == 1 and report["totals"]["legs"] == 2

    ledger = Ledger(v2_path, now=lambda: now_us)
    try:
        # pred potvrdením: žiadny obrat/P/L z plánov, opening = presné v1 zostatky
        view = ledger.read("overview", {})
        by_book = {a["book"]: a for a in view["accounts"]}
        assert by_book["fortuna"]["cash"] == 22200, by_book["fortuna"]
        assert by_book["tipsport"]["cash"] == 7900, by_book["tipsport"]
        for book in ("fortuna", "tipsport"):
            a = by_book[book]
            assert a["held"] == 0 and a["open_cost"] == 0, (book, a)
        # denný report pred legacy_confirm: turnover/settled/pnl = 0
        rep = ledger.read("report", {"period": "month"})
        assert rep["incomplete"] is True
        tot = rep["totals_by_currency"][0]
        assert tot["turnover"] == 0 and tot["settled_cost"] == 0 and tot["pnl"] == 0, tot

        # legacy ticket fortuna nohy (won 20 € @2.10 -> 42 €, čas prijatia +10 s)
        ops = ledger.read("operations", {})["items"]
        assert len(ops) == 1
        op_id = ops[0]["id"]
        detail = _ticket_detail(ledger, op_id)
        assert detail["origin"] == "legacy"
        t_fortuna = next(t for t in detail["tickets"] if t["account"] == by_book["fortuna"]["id"])
        assert t_fortuna["submission"] == "legacy_unverified", t_fortuna

        accepted_us = int(accepted_s * 1_000_000)
        decided_us = int(1_700_003_600 * 1_000_000)
        credited_us = decided_us + 60_000_000
        _lev = _ev("hist-legacy-1", "legacy", accepted_us)
        cmd = request("legacy_confirm", {
            "ticket": t_fortuna["id"],
            "accept": {"external_id": "LEG-HIST-1", "accepted_minor": 2000,
                       "accepted_odds": "2.1", "accepted_us": accepted_us,
                       "evidence": _lev},
            "decisions": [{"result": "won", "decided_us": decided_us,
                           "cost_minor": 2000, "evidence": _lev}],
            "credits": [{"decision_index": 0, "cost_minor": 2000,
                         "gross_minor": 4200, "fee_minor": 0,
                         "credited_us": credited_us, "evidence": _lev}],
        }, control=view["control"], op=detail["version"],
            accounts={a["id"]: a["version"] for a in view["accounts"]})
        # ticket verziu preflight vyžaduje cez expected.ticket pre legacy_confirm?
        # (preflight číta ticket z data.ticket -> doplň)
        cmd["expected"]["ticket"] = t_fortuna["version"]
        reply = ledger.apply("owner", cmd)
        assert reply["detail"]["ticket"] == t_fortuna["id"]

        # žiadny druhý cash pohyb: C Fortuna ostáva 222 €, historický turnover 2000
        view = ledger.read("overview", {})
        by_book = {a["book"]: a for a in view["accounts"]}
        assert by_book["fortuna"]["cash"] == 22200, by_book["fortuna"]
        assert by_book["fortuna"]["held"] == 0 and by_book["fortuna"]["open_cost"] == 0
        rep = ledger.read("report", {"period": "month"})
        tot = rep["totals_by_currency"][0]
        assert tot["turnover"] == 2000 and tot["settled_cost"] == 2000, tot
        assert tot["pnl"] == 2200, tot  # 4200 - 2000
        detail = _ticket_detail(ledger, op_id)
        t_after = next(t for t in detail["tickets"] if t["id"] == t_fortuna["id"])
        assert t_after["submission"] == "accepted", t_after
        assert t_after["accepted_us"] == accepted_us, t_after
        assert t_after["accepted_minor"] == 2000 and t_after["accepted_odds"] == "2.1", t_after
        assert t_after["decisions"][0]["credited"] is True, t_after

        # replay rovnakého príkazu: duplicate bez nového side effectu
        replay = ledger.apply("owner", cmd)
        assert replay.get("duplicate") is True, replay
        assert _acc(ledger, by_book["fortuna"]["id"])["cash"] == 22200

        # druhý kredit s novým request_id a rovnakou referenciou nesmie duplikovať cash
        dec_seq = replay["detail"].get("seq") or t_after["decisions"][0]["seq"]
        # nájdi credit seq cez audit
        audit = ledger.read("audit", {"ticket": t_fortuna["id"]})["items"]
        dec_seq = next(e["seq"] for e in audit if e["kind"] == "decision")
        view = ledger.read("overview", {})
        cmd2 = request("credit", {
            "op": op_id, "ticket": t_fortuna["id"], "decision_seq": dec_seq,
            "cost_minor": 2000, "gross_minor": 4200, "fee_minor": 0,
            "credited_us": credited_us,
            "evidence": _ev("hist-legacy-1", "legacy", accepted_us),
        }, control=view["control"], op=detail["version"], ticket=t_after["version"],
            accounts={a["id"]: a["version"] for a in view["accounts"]})
        try:
            r2 = ledger.apply("owner", cmd2)
            # rovnaké fakty + referencia: prípustný je len duplicate replay bez side effectu
            assert r2.get("duplicate") is True or r2["detail"].get("duplicate") is True, r2
        except BetError as exc:
            assert exc.code in ("external_conflict", "invalid_transition"), exc.code
        assert _acc(ledger, by_book["fortuna"]["id"])["cash"] == 22200
        assert _sha(v1_path) == v1_before, "v1 ostáva nedotknutá aj po v2 zápisoch"
    finally:
        ledger.close()


# --------------------------------------------------------------------- §15.2
def test_integrated_book_direct(tmp: Path):
    """§15.2 na skutočnom Ledger.apply (bez Coordinator proof brány).

    Jedna kniha: opening 100 €, reserve hold 20 € (cez accepted_unknown /
    record_external unknown_upper), unknown bez obratu, accept 18 € pri
    inom kurze s review, decision+credit refund 8 €, cash_out 7 € fee 1 €,
    correct kreditu P->8, report pin pred/po.
    """
    from surebet.inspector.redesign.bettracker_store import open_writer
    v2 = tmp / "book.db"
    migrate(None, v2, now=1_700_000_000_000_000)
    now = [1_700_000_000_000_000]
    ledger = Ledger(v2, now=lambda: now[0], backup_dir=tmp / "copies")
    (tmp / "copies").mkdir(parents=True, exist_ok=True)
    try:
        acc = configure(ledger, "fortuna", now[0])
        A = lambda: _acc(ledger, acc)
        assert A()["cash"] == 10000 and A()["held"] == 0

        def ev(ref):
            return _ev(ref, "account_history", now[0])

        # unknown externý tiket s hornou sumou 2000 (H +2000, obrat 0)
        view = ledger.read("overview", {})
        rec = ledger.apply("owner", request("record_external", {
            "account": acc,
            "snapshot": {"sport": "football", "home": "A", "away": "B",
                         "canonical_market": "1x2"},
            "native": {"bookmaker": "fortuna", "outcome": "1", "description": "hist book"},
            "submission": "unknown",
            "details": {"reason": "neznámy výsledok", "effective_us": now[0],
                        "upper_minor": 2000, "evidence": ev("hist-unknown")},
        }, control=view["control"], accounts={acc: A()["version"]}))
        tid = rec["detail"]["ticket"]
        op_id = rec["detail"]["op"]
        a = A()
        assert a["held"] == 2000 and a["cash"] == 10000 and a["open_cost"] == 0, a
        assert a["available"] == 8000
        detail = _ticket_detail(ledger, op_id)
        assert detail["tickets"][0]["submission"] == "unknown", detail["tickets"][0]

        # report pin pred prijatím (turnover 0)
        rep_before = ledger.read("report", {"period": "month"})
        pin_before = rep_before["as_of_seq"]
        tot_before = rep_before["totals_by_currency"][0]
        assert tot_before["turnover"] == 0 and tot_before["pnl"] == 0, tot_before
        assert tot_before["unknown_count"] == 1

        # skutočné prijatie 18 € pri inom kurze (plán 20 € @2.20 -> 18 € @2.00)
        now[0] += 5_000_000
        accepted_us = now[0]
        r = _cmd(ledger, "accept", {
            "external_id": "HIST-A1", "accepted_minor": 1800,
            "accepted_odds": "2", "accepted_us": accepted_us,
            "submitted_us": accepted_us - 1_000_000,
            "evidence": ev("hist-accept"),
        }, op=op_id, ticket=tid)
        a = A()
        assert (a["cash"], a["held"], a["open_cost"]) == (8200, 0, 1800), a
        detail = _ticket_detail(ledger, op_id)
        t = detail["tickets"][0]
        assert t["submission"] == "accepted" and t["accepted_minor"] == 1800, t
        # _terms_changed porovnáva voči planned_*; externý tiket planned nemá,
        # takže vzniká len pôvodné unknown review (žiadny nový terms_changed).
        reasons = [rv.get("reason") for rv in detail.get("reviews", [])]
        assert reasons == ["unknown"], (reasons, detail.get("reviews"))

        # idempotentný externý doklad: rovnaký accept replay s novým request_id
        # nesmie duplikovať debit (rovnaké externé ID + fakty)
        try:
            _cmd(ledger, "accept", {
                "external_id": "HIST-A1", "accepted_minor": 1800,
                "accepted_odds": "2", "accepted_us": accepted_us,
                "evidence": ev("hist-accept"),
            }, op=op_id, ticket=tid)
            dup_ok = True
        except BetError as exc:
            dup_ok = False
            assert exc.code in ("external_conflict", "invalid_transition"), exc.code
        assert A()["cash"] == 8200

        # decision časť K=800 (refund) + credit P=800 F=0
        now[0] += 60_000_000
        dec1_us = now[0]
        d1 = _cmd(ledger, "decision", {
            "result": "refunded", "decided_us": dec1_us, "cost_minor": 800,
            "evidence": ev("hist-dec1"),
        }, op=op_id, ticket=tid)["detail"]
        # Nepotvrdená vratka 8 € a zatiaľ nerozhodnutých 10 € sú obe stále v riziku.
        exp = _ticket_detail(ledger, op_id)['exposure']
        assert exp['open_stake_minor'] == 1800 and exp['worst_minor'] == -1800, exp
        now[0] += 1_000_000
        cred1_us = now[0]
        c1 = _cmd(ledger, "credit", {
            "decision_seq": d1["seq"], "cost_minor": 800, "gross_minor": 800,
            "fee_minor": 0, "credited_us": cred1_us, "evidence": ev("hist-cred1"),
        }, op=op_id, ticket=tid)["detail"]

        # decision zvyšok K=1000 (1800-800) ako cash_out, credit P=700 F=100
        now[0] += 60_000_000
        dec2_us = now[0]
        d2 = _cmd(ledger, "decision", {
            "result": "cash_out", "decided_us": dec2_us, "cost_minor": 1000,
            "evidence": ev("hist-dec2"),
        }, op=op_id, ticket=tid)["detail"]
        now[0] += 1_000_000
        cred2_us = now[0]
        c2 = _cmd(ledger, "credit", {
            "decision_seq": d2["seq"], "cost_minor": 1000, "gross_minor": 700,
            "fee_minor": 100, "credited_us": cred2_us, "evidence": ev("hist-cred2"),
        }, op=op_id, ticket=tid)["detail"]

        a = A()
        # C = 8200 + 800 + (700-100) = 9600; O=0; P/L = (800-800)+(600-1000) = -400
        assert a["cash"] == 9600 and a["open_cost"] == 0 and a["held"] == 0, a

        rep_mid = ledger.read("report", {"period": "month"})
        tot_mid = rep_mid["totals_by_currency"][0]
        assert tot_mid["turnover"] == 1800, tot_mid
        assert tot_mid["settled_cost"] == 1800, tot_mid
        assert tot_mid["pnl"] == -400, tot_mid
        pin_mid = rep_mid["as_of_seq"]
        assert rep_mid["as_of_seq"] > pin_before

        # correct druhého kreditu: P 700 -> 800 (fee ostáva 100, netto 700)
        now[0] += 1
        corr = _cmd_correct(ledger, c2["seq"], ev("hist-correct"),
                            {"op": op_id, "ticket": tid, "decision_seq": d2["seq"],
                             "cost_minor": 1000, "gross_minor": 800, "fee_minor": 100,
                             "credited_us": cred2_us, "evidence": ev("hist-correct")})
        a = A()
        # C = 9600 + 100 = 9700; P/L = -300; audit ostal (pôvodný credit event existuje)
        assert a["cash"] == 9700, a
        audit = ledger.read("audit", {"ticket": tid})["items"]
        kinds = [e["kind"] for e in audit]
        assert c2["seq"] in [e["seq"] for e in audit], audit
        assert "correct" in kinds or any(e.get("reverses") == c2["seq"] for e in audit), kinds

        rep_after = ledger.read("report", {"period": "month"})
        tot_after = rep_after["totals_by_currency"][0]
        assert tot_after["pnl"] == -300 and tot_after["turnover"] == 1800, tot_after
        assert (tot_after["accepted"], tot_after["unknown_count"]) == (1, 0)
        assert ledger.read("report", {"period": "month", "as_of_seq": pin_before})["totals_by_currency"][0] == tot_before
        # pin pred opravou ostáva nezmenený (historický pohľad)
        rep_pinned = ledger.read("report", {"period": "month", "as_of_seq": pin_mid})
        tot_pinned = rep_pinned["totals_by_currency"][0]
        assert rep_pinned["as_of_seq"] == pin_mid
        assert tot_pinned["pnl"] == -400 and tot_pinned["turnover"] == 1800, tot_pinned
        old = ledger.report({"period": "month"}, as_of_us=cred2_us)
        assert old["as_of_seq"] == pin_mid and old["totals_by_currency"][0]["pnl"] == -400
        for status in ("rejected", "unknown"):
            _cmd(ledger, "record_external", dict(account=acc, submission=status,
                 snapshot={"sport": "football", "home": "A", "away": "B", "canonical_market": "1x2"},
                 native={"bookmaker": "fortuna", "outcome": "2", "description": status},
                 details=dict(reason=status, effective_us=now[0], evidence=ev(status))))
        now[0] += 7 * 86400 * 1_000_000
        health = A()["health"]["weeks"][0]
        assert [health[k] for k in ("samples", "accepted", "rejected", "unknown")] == [3, 1, 1, 1], health
    finally:
        ledger.close()


def _paid_parts(ledger, start, book="fortuna", parts=1, *, account=None):
    from surebet.inspector.redesign.tests_bettracker_accounts import rules

    if account is None:
        account = configure(ledger, book, start)
    cost = rules()["stake_min"]
    ext = _cmd(ledger, "record_external", dict(
        account=account, submission="accepted",
        snapshot=dict(sport="tennis", home="A", away="B", canonical_market="h2h"),
        native=dict(bookmaker=book, outcome="home", description="test"),
        details=dict(external_id="sample", accepted_minor=parts * cost, accepted_odds="2",
                     accepted_us=start + 1, evidence=_ev("accepted", at_us=start + 1))))["detail"]
    ids = dict(op=ext["op"], ticket=ext["ticket"])
    credits = []
    for i in range(parts):
        decision = _cmd(ledger, "decision", dict(
            result="won", cost_minor=cost, decided_us=start + 2,
            evidence=_ev(f"won-{i}", at_us=start + 2)), **ids)["detail"]
        credit = dict(decision_seq=decision["seq"], cost_minor=cost, gross_minor=2 * cost,
                      fee_minor=1, credited_us=start + 3)
        seq = _cmd(ledger, "credit", dict(credit, evidence=_ev(f"paid-{i}", at_us=start + 3)),
                   **ids)["detail"]["seq"]
        credits.append((seq, credit))
    assert _acc(ledger, account)["eligible"]
    return account, ids, credits


def _old_v2_times(*, omit=None, facts=None, proof=None):
    """Reproduce inserts from pre-fix v2, including reversals. Keep insert-only triggers."""
    from surebet.inspector.redesign.bettracker_journal import Transaction
    insert = Transaction.event

    def old_insert(tx, kind, data, **kw):
        if kind == "decision" and data.get("reopen_pending"):
            kw["effective_us"] = data["decided_us"]
            data = dict(data, **(facts or {}))
            kw["evidence"] = dict(kw["evidence"], **(proof or {}))
            if omit in ("debited_us", "debit_minor"):
                data = {k: v for k, v in data.items() if k != omit}
            elif omit:
                kw["evidence"] = {k: v for k, v in kw["evidence"].items() if k != omit}
        if kw.get("reverses"):
            kw["effective_us"] = tx.get("events", kw["reverses"])["effective_us"]
        return insert(tx, kind, data, **kw)

    return patch.object(Transaction, "event", old_insert)


def _check_cutoff(ledger, pin, cutoff, expected):
    # Independent signed audit, including reversed entries, vs active facts at this pin.
    filters = {"to": cutoff, "as_of_seq": pin}
    audit = ledger.read("audit", filters)
    assert not audit["next_cursor"]
    assert sum(x["cash"] for e in audit["items"] for x in e["entries"]) == expected
    row, = ledger.read("report", dict(filters, period="day"))["totals_by_currency"]
    assert row["cash"] == row["capital"] == expected


def _check_csv(ledger, account, midnight, expected):
    from surebet.inspector.redesign import bettracker_statements as statements

    value = format(Decimal(expected).scaleb(-2), ".2f").replace(".", ",")
    raw = f"Dátum;Typ;Zostatok;Zmena zostatku\n{midnight} 00:00:00;Zostatok;{value};\n".encode()
    parsed = statements.parse_statement_bytes(raw, "test.csv", bookmaker="fortuna")
    args = dict(bookmaker="fortuna", filename="test.csv", account_id=account)
    preview = statements.preview_statement_reconciliation(ledger, rows=parsed, **args)
    snapshot, = preview["balance_snapshots"]
    assert snapshot["matched"] and not snapshot["can_infer_acceptance"]
    result = statements.confirm_statement_bytes(
        ledger, raw_bytes=raw, preview_id=preview["preview_id"], selections=[], request_id=str(uuid.uuid4()),
        confirm_balance_reconcile=dict(confirmed=True, row_id=snapshot["row_id"], reason="test"), **args)
    assert result["balance_reconcile"]["matched"]


def test_partial_reopen_day(tmp):
    from surebet.inspector.redesign.bettracker_accounts import _sums

    for month, day in ((3, 29), (10, 25)):
        local = datetime(2026, month, day, tzinfo=ZoneInfo("Europe/Bratislava"))
        midnight = int(local.timestamp()) * 1_000_000
        after = int(local.replace(hour=3, minute=30).timestamp()) * 1_000_000
        before = midnight - 1
        for decided, debited in ((before, after), (after, before)):
            path = tmp / f"{decided}.db"
            migrate(None, path, now=before - 20)
            with Ledger(path, now=lambda: after + 2) as ledger:
                acc, ids, ((credit, fields),) = _paid_parts(ledger, before - 10)
                initial = _acc(ledger, acc)["cash"]
                debit = fields["cost_minor"]
                data = dict(result="lost", cost_minor=debit, reopens_seq=credit, decided_us=decided,
                            debit_minor=debit, evidence=_ev("debit", at_us=after + 1))
                _expect_code(lambda: _cmd(ledger, "decision", data, **ids), "invalid_request")
                out = _cmd(ledger, "decision", dict(data, debited_us=debited), **ids)
                seq = out["detail"]["seq"]
                with ledger.locked() as db:
                    assert db.execute("SELECT effective_us FROM events WHERE seq=?", (seq,)).fetchone()[0] == debited
                    assert _sums(db, acc, since=midnight)["cash"] == (-debit if debited == after else 0)
                ticket, = ledger.read("tickets")["items"]
                assert ticket["decisions"][-1]["decided_us"] == decided
                assert ticket["reopen_debits"][0]["at_us"] == debited and ticket["result"] == "won"
                expected = initial - (debit if debited == before else 0)
                _check_cutoff(ledger, out["summary"]["last_seq"], midnight, expected)
                _check_csv(ledger, acc, local.date().isoformat(), expected)
                daily, = ledger.read("daily")["accounts"]
                assert daily["capital"] == initial - debit and daily["pnl"] == daily["settled_cost"] == 0
                assert not _acc(ledger, acc)["eligible"]


def test_partial_reopen_old_pins(tmp):
    t = int(datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()) * 1_000_000
    path = tmp / "old.db"
    migrate(None, path, now=t - 20)
    with Ledger(path, now=lambda: t + 10) as ledger, _old_v2_times():
        acc, ids, ((c1, fields), (c2, _)) = _paid_parts(ledger, t - 10, parts=2)
        initial = _acc(ledger, acc)["cash"]
        cost = fields["cost_minor"]
        first = dict(result="lost", cost_minor=cost, reopens_seq=c1, decided_us=t + 1,
                     debited_us=t - 1, debit_minor=cost)
        second = dict(first, reopens_seq=c2, decided_us=t - 1, debited_us=t + 1)
        a = _cmd(ledger, "decision", dict(first, evidence=_ev("a", at_us=t + 2)), **ids)
        _check_csv(ledger, acc, "2026-03-29", initial - cost)
        assert not _cmd(ledger, "reconcile", dict(
            account=acc, statement_minor=initial, observed_us=t, reason="test",
            evidence=_ev("wrong", "account_statement", t + 2)))["detail"]["matched"]
        b = _cmd(ledger, "decision", dict(second, evidence=_ev("b", at_us=t + 2)), **ids)
        replay = _cmd_correct(ledger, c1, _ev("replay", at_us=t + 3), dict(fields, credited_us=t - 5))
        assert replay["detail"]["replayed"] == 4
        with ledger.locked() as db:
            original = db.execute("SELECT * FROM events ORDER BY seq").fetchall()
    with Ledger(path, now=lambda: t + 20) as ledger:
        # Equal opposing errors cancel in the total. Check each payment and its reversal.
        pin = replay["summary"]["last_seq"]
        ticket, = ledger.read("tickets", {"as_of_seq": pin})["items"]
        one, two = ticket["reopen_debits"]
        assert (one["at_us"], two["at_us"]) == (t - 1, t + 1)
        curve = ledger.read("bankroll")["by_currency"][0]["equity_curve"]
        times = {p["seq"]: p["at_us"] for p in curve}
        assert (times[one["seq"]], times[two["seq"]]) == (t - 1, t + 1)
        _check_csv(ledger, acc, "2026-03-29", initial - cost)
        replacement = dict(first, reopens_seq=replay["detail"]["seq"], debited_us=t + 2)
        moved = _cmd_correct(ledger, one["seq"], _ev("move", at_us=t + 11), replacement)
        zero = _cmd_correct(ledger, moved["detail"]["seq"], _ev("zero", at_us=t + 12),
                            dict(replacement, debit_minor=0))
        full = _cmd_correct(ledger, zero["detail"]["seq"], _ev("full", at_us=t + 13),
                            dict(replacement, debit_minor=fields["gross_minor"] - fields["fee_minor"]))
        for out in (a, b, replay):
            _check_cutoff(ledger, out["summary"]["last_seq"], t, initial - cost)
        for out in (moved, zero, full):
            _check_cutoff(ledger, out["summary"]["last_seq"], t, initial)
        with ledger.locked() as db:
            assert db.execute("SELECT * FROM events WHERE seq<=? ORDER BY seq", (pin,)).fetchall() == original
            assert db.execute("SELECT effective_us FROM events WHERE reverses=?", (one["seq"],)).fetchone()[0] == t - 1
        reversals = {e["reverses"]: e["effective_us"] for e in ledger.read("audit", {"kind": "correct"})["items"]}
        assert reversals[a["detail"]["seq"]] == reversals[one["seq"]] == t - 1
        assert reversals[b["detail"]["seq"]] == reversals[two["seq"]] == t + 1
        audit = ledger.read("audit", {"q": "reopen_pending", "to": t})
        assert {e["seq"] for e in audit["items"]} == {a["detail"]["seq"], one["seq"]}
        assert _cmd(ledger, "reconcile", dict(account=acc, statement_minor=initial, observed_us=t,
                    evidence=_ev("check", "account_statement", t + 14), reason="test"))["detail"]["matched"]
        assert not _acc(ledger, acc)["eligible"]


def test_partial_reopen_incomplete_proof(tmp):
    t = 1_800_000_000_000_000
    for missing in ("debited_us", "debit_minor", "reference", "type", "at_us"):
        path = tmp / f"{missing}.db"
        migrate(None, path, now=t - 20)
        with Ledger(path, now=lambda: t + 10) as ledger, _old_v2_times(omit=missing):
            acc, ids, ((credit, fields),) = _paid_parts(ledger, t - 10)
            decision = dict(result="lost", cost_minor=fields["cost_minor"], decided_us=t + 1)
            reply = _cmd(ledger, "decision", dict(decision, reopens_seq=credit, debited_us=t - 1,
                         debit_minor=1, evidence=_ev("doc", at_us=t + 2)), **ids)
            # Never move an old entry on incomplete evidence; its review stays open.
            ticket, = ledger.read("tickets")["items"]
            assert ticket["reopen_debits"][0]["at_us"] == t + 1
            pin = ledger.read("overview")["last_seq"]
            _expect_code(lambda: _cmd_correct(ledger, credit, _ev("fix", at_us=t + 3),
                                             dict(fields, credited_us=t - 5)), "invalid_request")
            if missing == "debit_minor":
                _expect_code(lambda: _cmd_correct(ledger, reply["detail"]["seq"],
                             _ev("fix", at_us=t + 3), decision), "invalid_request")
            assert ledger.read("overview")["last_seq"] == pin
            assert not _acc(ledger, acc)["eligible"]


def test_reopen_chronology(tmp):
    t = 1_800_000_000_000_000
    path = tmp / "chronology.db"
    migrate(None, path, now=t)
    with Ledger(path, now=lambda: t + 10) as ledger:
        # A historical acceptance can predate the local opening.
        acc = configure(ledger, "fortuna", t)
        _, ids, ((credit, fields),) = _paid_parts(ledger, t - 10, account=acc)
        accepted = t - 9
        data = dict(result="lost", cost_minor=fields["cost_minor"], reopens_seq=credit,
                    debit_minor=1, decided_us=t + 1, evidence=_ev("doc", at_us=t + 2))
        pin = ledger.read("overview")["last_seq"]
        for at in (1, accepted - 1):
            for debit in (1, fields["gross_minor"] - fields["fee_minor"]):
                bad = dict(data, debited_us=at, debit_minor=debit)
                _expect_code(lambda: _cmd(ledger, "decision", bad, **ids), "invalid_request")
                assert ledger.read("overview")["last_seq"] == pin
        zero = _cmd(ledger, "decision", dict(data, debited_us=1, debit_minor=0), **ids)
        seq = zero["detail"]["seq"]
        assert ledger.read("tickets")["items"][0]["reopen_debits"][0]["at_us"] == t + 1
        ev = _ev("fix", at_us=t + 3)
        _expect_code(lambda: _cmd_correct(ledger, seq, ev, dict(data, debited_us=1)), "invalid_request")
        assert ledger.read("overview")["last_seq"] == zero["summary"]["last_seq"]
        fixed = _cmd_correct(ledger, seq, ev, dict(data, debited_us=accepted))
        assert ledger.read("tickets")["items"][0]["reopen_debits"][0]["at_us"] == accepted
        accept = ledger.read("audit", {"kind": "record_external"})["items"][0]
        later = dict(external_id="sample", accepted_minor=fields["cost_minor"],
                     accepted_odds="2", accepted_us=accepted + 1)
        _expect_code(lambda: _cmd_correct(ledger, accept["seq"], ev, later), "invalid_request")
        assert ledger.read("overview")["last_seq"] == fixed["summary"]["last_seq"]


def test_partial_reopen_old_chronology(tmp):
    t = 1_800_000_000_000_000
    path = tmp / "old-chronology.db"
    migrate(None, path, now=t - 20)
    with Ledger(path, now=lambda: t + 10) as ledger:
        acc, ids, ((credit, fields),) = _paid_parts(ledger, t - 10)
        original = _acc(ledger, acc)["cash"]
        data = dict(result="lost", cost_minor=fields["cost_minor"], reopens_seq=credit,
                    debit_minor=1, decided_us=t + 1, debited_us=t - 1)
        ev = _ev("fix", at_us=t + 2)
        with _old_v2_times(facts={"debited_us": t - 10}):
            bad = _cmd(ledger, "decision", dict(data, evidence=ev), **ids)
        pin, seq = bad["summary"]["last_seq"], bad["detail"]["seq"]
        _check_cutoff(ledger, pin, t, original)
        _expect_code(lambda: _cmd_correct(ledger, credit, ev, fields), "invalid_request")
        accept = ledger.read("audit", {"kind": "record_external"})["items"][0]
        earlier = dict(external_id="sample", accepted_minor=fields["cost_minor"],
                       accepted_odds="2", accepted_us=t - 11)
        _expect_code(lambda: _cmd_correct(ledger, accept["seq"], ev, earlier), "invalid_request")
        assert ledger.read("overview")["last_seq"] == pin
        fixed = _cmd_correct(ledger, seq, ev, data)
        _check_cutoff(ledger, fixed["summary"]["last_seq"], t, original - 1)
        replay = _cmd_correct(ledger, accept["seq"], ev, earlier)
        assert replay["detail"]["replayed"] == 3
    with Ledger(path, now=lambda: t + 20) as ledger:
        # An earlier replacement acceptance cannot legitimize the original debit retroactively.
        _check_cutoff(ledger, pin, t, original)
        _check_cutoff(ledger, replay["summary"]["last_seq"], t, original - 1)
        audit = {r["seq"]: r for r in ledger.read("audit", {"ticket": ids["ticket"]})["items"]}
        assert audit[seq]["data"]["debited_us"] == t - 10
        assert audit[seq]["effective_us"] == audit[fixed["detail"]["correct_seq"]]["effective_us"] == t + 1
        assert not _acc(ledger, acc)["eligible"]


def test_partial_reopen_invalid_proof(tmp):
    t = 1_800_000_000_000_000
    for name, changes in (
        ("decision-text", dict(facts={"decided_us": str(t + 1)})),
        ("unknown", dict(proof={"type": "unknown"})),
        ("spaces", dict(proof={"reference": " \t\u00a0"})),
    ):
        path = tmp / f"{name}.db"
        migrate(None, path, now=t - 20)
        with Ledger(path, now=lambda: t + 10) as ledger:
            acc, ids, ((credit, fields),) = _paid_parts(ledger, t - 10)
            with _old_v2_times(**changes):
                _cmd(ledger, "decision", dict(result="lost", cost_minor=fields["cost_minor"], reopens_seq=credit,
                     decided_us=t + 1, debited_us=t - 1, debit_minor=1, evidence=_ev("doc", at_us=t + 2)), **ids)
            assert ledger.read("tickets")["items"][0]["reopen_debits"][0]["at_us"] == t + 1, name
            pin = ledger.read("overview")["last_seq"]
            _expect_code(lambda: _cmd_correct(ledger, credit, _ev("fix", at_us=t + 3), fields), "invalid_request")
            assert ledger.read("overview")["last_seq"] == pin and not _acc(ledger, acc)["eligible"]


def test_partial_reopen_weekly_review(tmp):
    from surebet.inspector.redesign import bettracker_accounts as accounts
    from surebet.inspector.redesign.tests_bettracker_accounts import us

    def resolve(reason, *, ticket=False):
        review, = [a for a in f.co.read("overview", {})["alerts"] if a["reason"] == reason]
        f.act("resolve_review", 0 if ticket else None, review=review["id"], reason="kontrola",
              evidence=f.evidence("check"))

    for name, monday, action in (
        ("open", us(2026, 3, 30), "review"), ("before-recover", us(2026, 10, 26), "review"),
        ("into-week", us(2026, 3, 30), "review"), ("pause", us(2026, 10, 26), "pause"),
        ("corrected", us(2026, 3, 30), "review"),
        ("expired", us(2026, 10, 26), "review"), ("revision", us(2026, 3, 30), "review"),
    ):
        folder = tmp / name
        folder.mkdir(mode=0o700)
        f = Flow(folder, monday // 1_000_000 + 10)
        try:
            ledger, acc = f.co.store, f.accounts[0]
            _, ids, ((credit, fields),) = _paid_parts(ledger, monday - 10, "tipos", account=acc)
            rules = dict(_acc(ledger, acc)["rules"], health_action=action, profit_threshold=1,
                         max_balance_age_s=8 * 86400)
            f.act("policy", account=acc, rules=rules)
            f.co.recover(f.clock.us(), startup=False)
            initial = _acc(ledger, acc)["health"]["weeks"][0]["review"]
            resolve(initial)
            assert _acc(ledger, acc)["eligible"] == (action == "review")
            if name == "open":
                f.op = f.act("select", **f.selection)["op"]
                f.act("quote", accounts=f.accounts, budget_minor=10 * fields["cost_minor"], order=[0, 1])
                plan = f.detail()["plans"][0]
                selected = f.op
            f.op = ids["op"]
            before, after = monday - 1, monday
            decided, debited = (after, before) if name == "into-week" else (before, after)
            data = dict(result="lost", cost_minor=fields["cost_minor"], reopens_seq=credit,
                        debit_minor=1, decided_us=decided, debited_us=debited, evidence=f.evidence("doc"))
            # Old v2 wrote AND read the decision time. Do not edit historical rows.
            with _old_v2_times(), patch.object(accounts, "ACCOUNTING_EVENTS", "events"):
                old = f.act("decision", 0, **data)
                if name != "before-recover":
                    f.co.recover(f.clock.us(), startup=False)
                resolve("reopen_partial", ticket=True)
                pending = _acc(ledger, acc)["health_review"]
            if name == "corrected":
                f.act("correct", 0, target_seq=old["seq"], replacement=dict(data, debited_us=after + 1),
                      evidence=f.evidence("fix"), reason="oprava")
                resolve("reopen_partial", ticket=True)
            row = _acc(ledger, acc)
            assert not row["eligible"] and _acc(ledger, f.accounts[1])["eligible"], name
            assert row["health"]["needs_review"] == (action == "review")
            if name == "open":
                assert row["health_review"] == pending != initial
                f.op = selected
                exc = _expect_code(lambda: f.act("reserve", rev=plan["rev"], consent_hash=plan["consent_hash"]),
                                   "infeasible")
                assert any(r["field"] == "health" for r in exc.extra["reasons"])
            f.co.close()
            f.open()
            f.op = None
            row = _acc(f.co.store, acc)
            assert not row["eligible"] and row["health_review"] != initial
            if pending:
                assert row["health_review"] == pending
            if name in ("expired", "revision"):
                if name == "expired":
                    f.clock.advance(7 * 86400)
                else:
                    f.act("policy", account=acc, rules=rules)
                    f.co.recover(f.clock.us(), startup=False)
                    current = _acc(f.co.store, acc)["health_review"]
                    assert current != pending
                    resolve(current)
                assert _acc(f.co.store, acc)["eligible"]
                assert any(a["reason"] == pending for a in f.co.read("overview", {})["alerts"])
                continue
            if name == "open":
                f.op = f.act("select", **f.selection)["op"]
                exc = _expect_code(lambda: f.act("quote", accounts=f.accounts,
                                   budget_minor=10 * fields["cost_minor"], order=[0, 1]), "infeasible")
                assert any(r["field"] == "health" for r in exc.extra["reasons"])
            resolve(row["health_review"])
            assert _acc(f.co.store, acc)["eligible"] == (action == "review")
        finally:
            f.co.close()


def test_partial_reopen_sync(tmp, *, impossible=False):
    from surebet.execution.pilot_ledger import PilotLedgerBridge
    from surebet.execution.pilot_store import PilotStore
    from surebet.execution.tests_r46_sync import verified_check

    t = 1_800_000_000_000_000
    path = tmp / "sync.db"
    migrate(None, path, now=t - 20)
    with Ledger(path, now=lambda: t + 10) as ledger, PilotStore(":memory:", env={}, clock=lambda: t / 1e6 - 2) as store:
        store.update_config({"mode": "dry_run"})
        acc, ids, ((credit, fields),) = _paid_parts(ledger, t - 10, book="nike")
        raw = dict(bookmaker="NikeSK", status="logged_in", logged_in=True, checked_at=t / 1e6,
                   currency="EUR", balance_minor=_acc(ledger, acc)["cash"])
        session = verified_check(store, raw["bookmaker"], raw, lambda: raw["checked_at"])
        with _old_v2_times(facts={"debited_us": 1} if impossible else None):
            _cmd(ledger, "decision", dict(result="lost", cost_minor=fields["cost_minor"], reopens_seq=credit,
                 decided_us=t + 1 if impossible else t - 1, debited_us=t + 1,
                 debit_minor=1, evidence=_ev("late", at_us=t + 2)), **ids)
        pin = ledger.read("overview")["last_seq"]
        if impossible:
            report = ledger.read("report", {"account": acc, "period": "day",
                                             "from": t - 3 * 86400_000_000, "to": t - 2 * 86400_000_000})
            assert report["incomplete"] and not report["totals_by_currency"]
        with store.session_action() as owner:
            try:
                PilotLedgerBridge(ledger).sync_live_account(session, proof=store.sync_proof(session, owner, 0))
            except ValueError as exc:
                assert str(exc) == "newer_entry"
            else:
                raise AssertionError("Sync missed a debit after the observation")
        assert ledger.read("overview")["last_seq"] == pin
        assert not ledger.read("audit", {"kind": "adjust"})["items"]


def run():
    # samostatné adresáre (migrate má rád existujúci 0700 adresár)
    def _case(fn, name):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve() / name
            base.mkdir(mode=0o700)
            fn(base)
        print(f"OK {name}")

    _case(lambda b: test_v1_settled_win_migration(b), "v1-settled-win")
    _case(lambda b: test_integrated_book_direct(b), "integrated-book-15.2")
    _case(test_partial_reopen_day, "partial-reopen-day")
    _case(test_partial_reopen_old_pins, "partial-reopen-old-pins")
    _case(test_partial_reopen_incomplete_proof, "partial-reopen-incomplete-proof")
    _case(test_reopen_chronology, "reopen-chronology")
    _case(test_partial_reopen_old_chronology, "partial-reopen-old-chronology")
    _case(test_partial_reopen_invalid_proof, "partial-reopen-invalid-proof")
    _case(test_partial_reopen_weekly_review, "partial-reopen-weekly-review")
    _case(test_partial_reopen_sync, "partial-reopen-sync")
    _case(lambda b: test_partial_reopen_sync(b, impossible=True), "partial-reopen-sync-before-accept")
    print("§15.1–2 história prešla")


if __name__ == "__main__":
    run()
