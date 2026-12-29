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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# --- importy z Main stromu cez PYTHONPATH (žiadne hardcoded cesty) ---------
from surebet.inspector.tests_bettracker_flow import Flow
from surebet.inspector import tests_betproof as feed
from surebet.inspector.redesign import bettracker_receipts as receipts
from surebet.inspector.redesign.bettracker_journal import Transaction
from surebet.inspector.redesign.bettracker_schema import migrate
from surebet.inspector.redesign.bettracker_store import BetError, BetStore, Ledger
from surebet.inspector.redesign.tests_bettracker import _payload, _resolve, _expect, _ROWS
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
            if action not in ("legacy_confirm", "legacy_exclude", "resolve_review"):
                data.setdefault("op", op)
        if ticket is not None:
            t = next(x for x in detail["tickets"] if x["id"] == ticket)
            expected["ticket"] = t["version"]
            if action != "resolve_review":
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
        "target_seq": target_seq, "reason": "oprava údaja",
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


def _external_pending(ledger, now):
    acc = configure(ledger, "fortuna", now - 10)
    external = dict(account=acc, snapshot=dict(sport="soccer", home="A", away="B", canonical_market="h2h"),
                    native=dict(bookmaker="fortuna", outcome="home", description="test", source="s",
                                fixture="f", market_id="m", selection_id="a"))
    pending = dict(reason="čaká sa", effective_us=now - 9, upper_minor=701, evidence=_ev("first", at_us=now))
    first = _cmd(ledger, "record_external", dict(external, submission="unknown", details=pending))["detail"]
    ids = dict(op=first["op"], ticket=first["ticket"])
    return external, ids


def _snapshot(ledger, op):
    # Aj verzie, evidované príkazy, platby a uzavreté kontroly musia zostať bezo zmeny.
    with ledger.locked() as db:
        contents = tuple(db.iterdump())
    return (contents, _ticket_detail(ledger, op), ledger.read("audit"),
            ledger.read("tickets"), ledger.read("report"))


def _external_refunded(ledger, now, *, submitted=False):
    external, ids = _external_pending(ledger, now)
    if submitted:
        _cmd(ledger, "submitted", dict(submitted_us=now - 8, attempted_minor=701), **ids)
    pending = dict(reason="kontrola", effective_us=now - 8, upper_minor=701)
    seq = _cmd(ledger, "unknown", dict(pending, evidence=_ev("check", at_us=now)), **ids)["detail"]["seq"]
    receipt = dict(external_id="receipt", accepted_minor=701, accepted_odds="2",
                   accepted_us=now - 6, evidence=_ev("accepted", at_us=now))
    attached = dict(external, submission="accepted", details=receipt)
    accepted = _cmd(ledger, "record_external", attached, **ids)["detail"]["seq"]
    decision = _cmd(ledger, "decision", dict(result="refunded", cost_minor=701, decided_us=now - 5,
                                            evidence=_ev("decision", at_us=now)), **ids)["detail"]
    _cmd(ledger, "credit", dict(decision_seq=decision["seq"], cost_minor=701, gross_minor=701,
                                fee_minor=0, credited_us=now - 4, evidence=_ev("refund", at_us=now)), **ids)
    return ids, pending, seq, attached, accepted


def test_external_refund_after_correction(tmp):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        ids, pending, seq, attached, accepted = _external_refunded(ledger, now)
        receipt = attached["details"]
        duplicate = _cmd(ledger, "record_external", attached, **ids)["detail"]
        assert duplicate["duplicate"] and duplicate["seq"] == accepted
        before = ledger.read("report")
        _cmd_correct(ledger, seq, _ev("fix", at_us=now), dict(pending, upper_minor=702))

    with Ledger(path, now=lambda: now) as ledger:
        # Nové request_id aj aktuálne verzie: opakovanie musí rozpoznať samotný doklad.
        retry = _cmd(ledger, "record_external", attached, **ids)
        after = ledger.read("report")
        assert after["totals_by_currency"] == before["totals_by_currency"], "Druhý odpis po vratke"
        assert retry["detail"]["duplicate"]
        assert ledger.read("report", {"as_of_seq": before["as_of_seq"]}) == before
        current = _ticket_detail(ledger, ids["op"])["tickets"][0]
        rebuilt = ledger.read("tickets", {"id": ids["ticket"]})["items"][0]
        for ticket in (current, rebuilt):
            assert (ticket["submission"], ticket["result"], ticket["hold_minor"]) == ("accepted", "refunded", 0)
        audit = ledger.read("audit", {"ticket": ids["ticket"]})["items"]
        replay, = [e for e in audit if e["data"].get("replays_seq") == accepted]
        assert replay["kind"] == "record_external" and replay["evidence"] == receipt["evidence"]
        assert replay["effective_us"] == receipt["accepted_us"]
        assert retry["detail"]["seq"] == replay["seq"]
        lines = [line for e in audit for line in e["entries"]]
        assert [sum(line[k] for line in lines) for k in
                ("cash", "held", "open_cost", "turnover", "settled_cost", "pnl")] == [0, 0, 0, 701, 701, 0]
        changed = dict(receipt, accepted_odds="2.1")
        correction = _cmd_correct(ledger, accepted, _ev("new", at_us=now), changed)["detail"]
        again = _cmd(ledger, "record_external", dict(attached, details=changed), **ids)["detail"]
        assert again["duplicate"] and again["seq"] == correction["seq"]
        assert ledger.read("report")["totals_by_currency"] == before["totals_by_currency"]


def test_stale_refund_transitions(tmp):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        ids, _, _, attached, _ = _external_refunded(ledger, now)
        # Simuluj starú projekciu bez zmeny dokladov a účtovných položiek.
        with ledger.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='unknown' WHERE id=?", (ids["ticket"],))
            db.execute("UPDATE operations SET state='submission_unknown' WHERE id=?", (ids["op"],))

    with Ledger(path, now=lambda: now) as ledger:
        op = _ticket_detail(ledger, ids["op"])
        t, = op["tickets"]
        assert (op["state"], t["submission"], t["result"]) == ("submission_unknown", "unknown", "refunded")
        totals, = ledger.read("report")["totals_by_currency"]
        assert totals["turnover"] == totals["settled_cost"] == totals["refunds_cost_minor"] == 701
        before = _snapshot(ledger, ids["op"])
        reject = dict(reason="zamietnutie", effective_us=now, evidence=_ev("denied", at_us=now))
        unknown = dict(reject, upper_minor=800)
        weak = dict(attached["details"], accepted_minor=800, evidence=_ev("weak", "operator_attestation", now))
        attempts = [
            ("reject", reject), ("not_submitted", reject), ("unknown", unknown),
            ("submitted", dict(submitted_us=now - 8)), ("accept", attached["details"]), ("accept", weak),
            ("record_external", attached), ("record_external", dict(attached, details=weak)),
            ("record_external", dict(attached, submission="rejected", details=reject)),
            ("record_external", dict(attached, submission="unknown", details=unknown)),
        ]

        def blocked(pair):
            action, data = pair
            _expect_code(lambda: _cmd(ledger, action, data, **ids), "external_conflict", 409)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(blocked, attempts))
        assert _snapshot(ledger, ids["op"]) == before
        assert op["allowed_actions"] == []


def test_refunded_attempt_replay(tmp, late):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        ids, pending, unknown, attached, _ = _external_refunded(ledger, now, submitted=True)
        submitted, = ledger.read("audit", {"kind": "submitted"})["items"]
        if late is None:
            # Platná oprava prehrá neistotu ešte pred prijatím a vratkou.
            _cmd_correct(ledger, unknown, _ev("first-fix", at_us=now), dict(pending, upper_minor=702))
        else:
            # Syntetická história: po účinnom prijatí ostal v audite ďalší
            # pokus/verdikt. Starý correct presunul unknown za externý doklad.
            with ledger.locked(write=True) as db:
                tx = Transaction(db, "owner", request("correct", {}), now)
                target = dict(ids, account=attached["account"])
                facts = dict(ids, reason="starý doklad", effective_us=now - 7)
                kind = late
                if late == "unknown":
                    tx.event("correct", {"target_seq": unknown}, **target, reverses=unknown)
                    facts.update(upper_minor=702, corrects_seq=unknown)
                elif late.startswith("external_"):
                    kind = "record_external"
                    facts["submission"] = late.removeprefix("external_")
                elif late == "submitted":
                    facts = dict(ids, submitted_us=now - 8)
                seq = tx.event(kind, facts, **target, effective_us=now - 7, evidence=_ev("old", at_us=now))
                if late == "unknown":
                    tx.entry(seq, target["account"], ids["ticket"], kind="unknown_upper", held=702)
                    db.execute("INSERT INTO holds VALUES (?, 'unknown_upper', 702, ?, NULL)", (ids["ticket"], now))
                    db.execute("UPDATE tickets SET submission='unknown' WHERE id=?", (ids["ticket"],))
                tx.finish()
                db.execute("INSERT INTO commands VALUES (?, 'owner', ?, ?, '{}')", (tx.request_id, "0" * 64, now))

    with Ledger(path, now=lambda: now) as ledger:
        before = _snapshot(ledger, ids["op"])
        totals, = ledger.read("report")["totals_by_currency"]
        assert totals["turnover"] == totals["settled_cost"] == totals["refunds_cost_minor"] == 701
        replacement = dict(submitted_us=now - 8, attempted_minor=7401)
        if late is None:
            _cmd_correct(ledger, submitted["seq"], _ev("fix", at_us=now), replacement)
            t, = _ticket_detail(ledger, ids["op"])["tickets"]
            assert (t["submission"], t["result"], t["attempted_minor"]) == ("accepted", "refunded", 7401)
            assert t["hold_minor"] == t["open_minor"] == 0
            assert ledger.read("report")["totals_by_currency"] == [totals]
            return
        if late == "unknown":
            op = _ticket_detail(ledger, ids["op"])
            assert op["allowed_actions"] == [] and op["tickets"][0]["hold_minor"] == 702
            weak = _ev("weak", "operator_attestation", now)
            _expect_code(lambda: _cmd_correct(ledger, submitted["seq"], weak, replacement), "external_conflict", 409)
            assert _snapshot(ledger, ids["op"]) == before
        _expect_code(lambda: _cmd_correct(ledger, submitted["seq"], _ev("fix", at_us=now), replacement),
                     "external_conflict", 409)
        assert _snapshot(ledger, ids["op"]) == before


def test_stale_manual_check(tmp, resolved):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        ids, _, _, _, _ = _external_refunded(ledger, now)
        if resolved:
            for review in _ticket_detail(ledger, ids["op"])["reviews"]:
                _cmd(ledger, "resolve_review", dict(review=review["id"], reason="overené",
                                                   evidence=_ev("verified", at_us=now)), **ids)
        with ledger.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='unknown' WHERE id=?", (ids["ticket"],))
            db.execute("UPDATE operations SET state='submission_unknown' WHERE id=?", (ids["op"],))
        assert _ticket_detail(ledger, ids["op"])["allowed_actions"] == []
        for rows in (ledger.read("actions")["items"], ledger.read("overview")["alerts"]):
            items = [i for i in rows if i["ticket_id"] == ids["ticket"]]
            assert items and all((i["review_id"] is None) == resolved for i in items)
            for item in items:
                text = item["exact_next_manual_check"].lower()
                assert "účtovn" in text and "audit" in text
                assert not any(word in text for word in ("accept", "reject", "not_submitted", "resolve_review"))
                assert item["auto_retry_allowed"] is False


def test_resolved_terms_after_replay(tmp):
    f = Flow(tmp)
    try:
        f.ready()
        now = f.clock.us()
        pending = dict(reason="neisté", effective_us=now, upper_minor=4760)
        seq = f.act("unknown", 0, **pending, evidence=f.evidence("check"))["seq"]
        native = dict(zip(("bookmaker", "source", "fixture", "market_id", "selection_id", "outcome"),
                          f.selection["legs"][0]), description="test")
        receipt = dict(external_id="test", accepted_minor=4759, accepted_odds="2.2", accepted_us=now)
        accepted = f.act("record_external", 0, account=f.accounts[0], submission="accepted", native=native,
                         snapshot=dict(sport="soccer", home="A", away="B", canonical_market="h2h"),
                         details=dict(receipt, evidence=f.evidence("accepted")))["seq"]
        decision = f.act("decision", 0, result="refunded", cost_minor=4759, decided_us=now,
                         evidence=f.evidence("refund"))
        f.act("credit", 0, decision_seq=decision["seq"], cost_minor=4759, gross_minor=4759,
              fee_minor=0, credited_us=now, evidence=f.evidence("paid"))
        f.act("not_submitted", 1, reason="bez pokusu", effective_us=now, evidence=f.evidence("second"))
        reviews = f.detail()["reviews"]
        assert sorted(r["reason"] for r in reviews) == ["terms_changed", "unknown"]
        for r in reviews:
            f.act("resolve_review", 0, review=r["id"], reason="overené", evidence=f.evidence("resolved"))
        assert f.detail()["state"] == "fully_refunded" and f.detail()["allowed_actions"] == ["close"]
        f.act("close")
        before = f.detail()
        report = f.co.store.read("report")
        assert report["totals_by_currency"][0]["refunds_cost_minor"] == 4759
        f.refresh(1)
        result = f.co.command(f.cmd("correct", 0, target_seq=seq, reason="spresnenie", evidence=f.evidence("fix"),
                                    replacement=dict(pending, upper_minor=4761)))
        after = f.detail()
        assert not after["reviews"], [r["reason"] for r in after["reviews"]]
        assert after["state"] == result["state"] == "closed" and after["closed_us"] == before["closed_us"]
        assert after["allowed_actions"] == result["allowed_actions"] == []
        assert after["tickets"][0]["hold_minor"] == after["tickets"][0]["open_minor"] == 0
        assert f.co.store.read("report")["totals_by_currency"] == report["totals_by_currency"]
        f.act("correct", 0, target_seq=accepted, reason="iný kurz", evidence=f.evidence("new"),
              replacement=dict(receipt, accepted_odds="2.21"))
        changed = f.detail()
        assert changed["state"] == "recovery_required" and changed["closed_us"] is None
        assert [r["reason"] for r in changed["reviews"]].count("terms_changed") == 1
        assert changed["allowed_actions"] == ["resolve_review"]
    finally:
        f.co.close()


def test_external_unknown_and_rejection_after_correction(tmp):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        external, ids = _external_pending(ledger, now)
        pending = dict(reason="kontrola", effective_us=now - 8, upper_minor=701)
        seq = _cmd(ledger, "unknown", dict(pending, evidence=_ev("check", at_us=now)), **ids)["detail"]["seq"]
        later = dict(pending, effective_us=now - 7, upper_minor=710, evidence=_ev("later", at_us=now))
        _cmd(ledger, "record_external", dict(external, submission="unknown", details=later), **ids)
        reviews = _ticket_detail(ledger, ids["op"])["reviews"]
        _cmd_correct(ledger, seq, _ev("fix", at_us=now), dict(pending, upper_minor=702))
        assert ledger.read("report")["totals_by_currency"][0]["unknown_volume_minor"] == 710
        assert _acc(ledger, external["account"])["held"] == 710
        assert _ticket_detail(ledger, ids["op"])["reviews"] == reviews
        rejected = dict(reason="odmietnuté", effective_us=now - 6, evidence=_ev("rejected", at_us=now))
        _cmd(ledger, "record_external", dict(external, submission="rejected", details=rejected), **ids)
        _cmd_correct(ledger, seq, _ev("fix-again", at_us=now), dict(pending, upper_minor=711))
        ticket = _ticket_detail(ledger, ids["op"])["tickets"][0]
        assert ticket["submission"] == "rejected" and ticket["hold_minor"] == 0
        assert ledger.read("report")["totals_by_currency"][0]["rejected"] == 1


def test_external_attempt_correction_rollback(tmp):
    now = 1_700_000_000_000_000
    path = tmp / "book.db"
    migrate(None, path, now=now - 11)
    with Ledger(path, now=lambda: now) as ledger:
        external, ids = _external_pending(ledger, now)
        seq = _cmd(ledger, "submitted", dict(submitted_us=now - 8), **ids)["detail"]["seq"]
        receipt = dict(external_id="receipt", accepted_minor=701, accepted_odds="2", submitted_us=now - 8,
                       accepted_us=now - 6, evidence=_ev("accepted", at_us=now))
        _cmd(ledger, "record_external", dict(external, submission="accepted", details=receipt), **ids)
        audit = ledger.read("audit")
        original = _ticket_detail(ledger, ids["op"])
        _expect_code(lambda: _cmd_correct(ledger, seq, _ev("late", at_us=now), dict(submitted_us=now - 5)),
                     "invalid_request", 422)
        assert ledger.read("audit") == audit and _ticket_detail(ledger, ids["op"]) == original
        _cmd_correct(ledger, seq, _ev("earlier", at_us=now), dict(submitted_us=now - 7))
        event = ledger.read("audit", {"kind": "record_external"})["items"][0]
        assert event["data"]["submitted_us"] == now - 7


def test_rejected_attempt(tmp, external_verdict):
    now = 1_700_000_000_000_000
    for amount in (701, 703):
        path = tmp / f"book-{amount}.db"
        migrate(None, path, now=now - 11)
        with Ledger(path, now=lambda: now) as ledger:
            external, ids = _external_pending(ledger, now)
            attempt = dict(submitted_us=now - 8, attempted_minor=701)
            seq = _cmd(ledger, "submitted", attempt, **ids)["detail"]["seq"]
            rejected = dict(effective_us=now - 6, reason="zamietnuté", attempted_minor=amount,
                            evidence=_ev("reject", at_us=now))
            if external_verdict:
                cmd = dict(external, submission="rejected", details=rejected)
                verdict = _cmd(ledger, "record_external", cmd, **ids)
            else:
                verdict = _cmd(ledger, "reject", rejected, **ids)
            original = verdict["detail"]["seq"]
            replacement = dict(attempt, attempted_minor=702)
            before = _snapshot(ledger, ids["op"])
            if amount != attempt["attempted_minor"]:
                _expect_code(lambda: _cmd_correct(ledger, seq, _ev("fix", at_us=now), replacement),
                             "external_conflict", 409)
                assert _snapshot(ledger, ids["op"]) == before
                continue
            _cmd_correct(ledger, seq, _ev("fix", at_us=now), replacement)
            audit = ledger.read("audit", {"ticket": ids["ticket"]})["items"]
            old, = [e for e in audit if e["seq"] == original]
            replay, = [e for e in audit if e["data"].get("replays_seq") == original]
            assert replay["data"]["attempted_minor"] == 702 and old["data"]["attempted_minor"] == 701
            assert replay["evidence"] == old["evidence"] == rejected["evidence"]
            assert replay["kind"] == old["kind"] and replay["effective_us"] == old["effective_us"]
            op = _ticket_detail(ledger, ids["op"])
            assert op["state"] == "recovery_required" and op["allowed_actions"] == ["resolve_review"]
            assert op["tickets"][0]["attempted_minor"] == 702 and op["tickets"][0]["hold_minor"] == 0
            totals, = ledger.read("report")["totals_by_currency"]
            assert (totals["rejected_volume_minor"], totals["turnover"]) == (702, 0)


def _pending_legacy(tmp, now):
    source, path = tmp / "v1.db", tmp / "v2.db"
    store = BetStore(source, now=lambda: 1_700_000_000., resolve=_resolve)
    for book in ("fortuna", "tipsport"):
        store.set_available(book, 100.)
    try:
        store.add_bet(_payload(key="pending-history", stakes=(20., 21.)))
    finally:
        _ROWS.pop(("pending-history", 123.), None)
    migrate(source, path, now=now)
    return path


def _legacy_attempt(action, now):
    if action == "submitted":
        return dict(submitted_us=now - 8, attempted_minor=2000)
    return dict(reason="kontrola", effective_us=now - 8, upper_minor=2000, evidence=_ev("check", at_us=now))


def _legacy_resolution(action, now):
    ev = _ev("legacy", "legacy", now)
    if action == "legacy_exclude":
        return dict(reason="vylúčené", evidence=ev)
    return dict(accept=dict(external_id="old", accepted_minor=2000, accepted_odds="2.1",
                            accepted_us=now - 6, evidence=ev),
                decisions=[dict(result="refunded", decided_us=now - 5, cost_minor=2000, evidence=ev)],
                credits=[dict(decision_index=0, credited_us=now - 4, cost_minor=2000, gross_minor=2000,
                              fee_minor=0, evidence=ev)])


def test_pending_legacy_transitions(tmp):
    now = 1_700_000_001_000_000
    with Ledger(_pending_legacy(tmp, now), now=lambda: now) as ledger:
        op = ledger.read("operations")["items"][0]["id"]
        detail = _ticket_detail(ledger, op)
        assert detail["allowed_actions"] == ["legacy_confirm", "legacy_exclude"]
        t = detail["tickets"][0]
        assert (t["legacy_status"], t["submission"], t["hold_minor"]) == ("unreviewed", "unknown", 2000)
        item, = [i for i in ledger.read("actions")["items"] if i["ticket_id"] == t["id"]]
        check = item["exact_next_manual_check"]
        assert "legacy_confirm" in check and "legacy_exclude" in check and "reject" not in check
        before = _snapshot(ledger, op)
        for action in ("unknown", "submitted"):
            _expect_code(lambda: _cmd(ledger, action, _legacy_attempt(action, now), op=op, ticket=t["id"]),
                         "invalid_transition", 409)
            assert _snapshot(ledger, op) == before


def test_legacy_history(tmp, action, resolution):
    now = 1_700_000_001_000_000
    path = _pending_legacy(tmp, now)
    with Ledger(path, now=lambda: now) as ledger:
        op = ledger.read("operations")["items"][0]["id"]
        t = _ticket_detail(ledger, op)["tickets"][0]
        ids = dict(op=op, ticket=t["id"])
        attempt = _legacy_attempt(action, now)
        # Staršie verzie pri týchto dvoch príkazoch nečítali legacy_map.
        with patch.object(receipts, "_legacy_row", return_value=None):
            seq = _cmd(ledger, action, attempt, **ids)["detail"]["seq"]
        data = _legacy_resolution(resolution, now)
        resolved = _cmd(ledger, resolution, data, **ids)["detail"]["seq"]

    with Ledger(path, now=lambda: now) as ledger:
        detail = _ticket_detail(ledger, op)
        ticket = detail["tickets"][0]
        confirmed = resolution == "legacy_confirm"
        assert ticket["submission"] == ("accepted" if confirmed else "not_submitted")
        assert ticket["hold_minor"] == ticket["open_minor"] == 0
        assert detail["state"] == "submission_unknown"  # druhá noha ešte čaká
        assert {"legacy_confirm", "legacy_exclude"} <= set(detail["allowed_actions"])
        totals, = ledger.read("report")["totals_by_currency"]
        assert totals["turnover"] == totals["refunds_cost_minor"] == (2000 if confirmed else 0)
        replacement = dict(attempt)
        replacement["upper_minor" if action == "unknown" else "attempted_minor"] = 2001
        replacement.pop("evidence", None)
        before = _snapshot(ledger, op)
        for kind in ("account_history", "operator_attestation"):
            _expect_code(lambda: _cmd_correct(ledger, seq, _ev("fix", kind, now), replacement),
                         "invalid_transition", 409)
            assert _snapshot(ledger, op) == before
        if confirmed:
            # Hranica sa týka skoršieho pokusu, samotné potvrdenie ostáva opraviteľné.
            _cmd_correct(ledger, resolved, _ev("proof", "legacy", now), dict(data["accept"], accepted_us=now - 7))
            assert _ticket_detail(ledger, op)["tickets"][0]["accepted_us"] == now - 7
            assert ledger.read("report")["totals_by_currency"] == [totals]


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
    _case(test_external_refund_after_correction, "external-refund-after-correction")
    _case(test_external_unknown_and_rejection_after_correction, "external-unknown-rejection")
    _case(test_external_attempt_correction_rollback, "external-attempt-rollback")
    _case(test_stale_refund_transitions, "stale-refund-transitions")
    for late in (None, "unknown", "submitted", "reject", "not_submitted", "external_unknown", "external_rejected"):
        _case(lambda b: test_refunded_attempt_replay(b, late), f"refunded-replay-{late or 'valid'}")
    _case(lambda b: test_stale_manual_check(b, False), "stale-manual-review")
    _case(lambda b: test_stale_manual_check(b, True), "stale-manual-no-review")
    _case(test_resolved_terms_after_replay, "resolved-terms-after-replay")
    _case(test_pending_legacy_transitions, "pending-legacy-transitions")
    for act in ("unknown", "submitted"):
        for resolution in ("legacy_confirm", "legacy_exclude"):
            _case(lambda b: test_legacy_history(b, act, resolution), f"{act}-{resolution}")
    _case(lambda b: test_rejected_attempt(b, False), "rejected-attempt")
    _case(lambda b: test_rejected_attempt(b, True), "external-rejected-attempt")
    print("§15.1–2 história prešla")


if __name__ == "__main__":
    run()
