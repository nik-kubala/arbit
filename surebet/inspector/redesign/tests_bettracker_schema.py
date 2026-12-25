"""Testy schémy/migrácie BetTrackera v2: python -m surebet.inspector.redesign.tests_bettracker_schema"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

from . import bettracker_schema as schema
from .bettracker_store import (BOOK_KEYS, BetError, BetStore, _SCHEMA, _json,
                               check_writer_path, open_writer, transaction)
from ...models import CONFIRMED

def _priv_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _writer(path):
    """Test čítačka: zarovnaj práva len testovacieho adresára (nie jeho rodičov)."""
    p = Path(path)
    parent = p.parent
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    if p.exists():
        os.chmod(p, 0o600)
    return open_writer(p)

NOW_US = 1_700_000_000_000_000
_ROWS = {}


def _resolve(key, episode, now):
    return _ROWS.get((key, episode))


def _leg(book, price, selection="Domáci"):
    return {"bookmaker": book, "family": book, "book": book, "outcome": selection,
            "price": price, "event_name": "A – B", "home": "A", "away": "B",
            "competition": "Liga", "start_at": 1_700_000_100,
            "source": book, "trace": f"{book}|winner|{selection}",
            "updated": 1_699_999_999, "expires": 1_700_000_100,
            "fixture": f"{book}:event", "market_id": "winner", "selection_id": selection,
            "market_name": "Víťaz zápasu", "selection_name": selection, "url": None}


def _payload(key="opp-1", books=("fortuna", "tipsport"), prices=(2.1, 2.0),
             stakes=(20.0, 21.0), client_request_id="req-1", episode=123.0):
    outcomes = ("home", "away") if len(books) == 2 else ("home", "draw", "away")
    legs = [_leg(book, price, outcome) for book, price, outcome in zip(books, prices, outcomes)]
    row = {"key": key, "first_seen": episode, "market": "Víťaz zápasu", "canonical_market": "h2h",
           "live": False, "profit": 1.0, "expires_at": 1_700_000_030, "identity_verified": True,
           "settlement": "verified", "klass": CONFIRMED, "sport": "tennis", "league": "Liga",
           "home": "A", "away": "B", "start": "2023-11-14T22:15:00+00:00", "legs": legs}
    _ROWS[(key, episode)] = row
    return {"client_request_id": client_request_id, "allow_overdraw": False,
            "stakes_eur": list(stakes), "calc": None,
            "opportunity": {"key": key, "episode": episode, "market": row["market"],
                            "label": "A – B", "sport": "tennis", "league": "Liga",
                            "home": "A", "away": "B", "start": 1_700_000_100,
                            "first_seen": 1_700_000_000, "profit_pct": 1.0,
                            "identity_verified": True, "settlement_status": "compatible",
                            "legs": copy.deepcopy(legs), "raw": copy.deepcopy(row)}}


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _expect(fn, code=None, status=None, kinds=(BetError,)):
    try:
        fn()
    except kinds as exc:
        if code is not None:
            assert getattr(exc, "code", None) == code, (code, getattr(exc, "code", None), exc)
        if status is not None:
            assert getattr(exc, "status", None) == status, (status, getattr(exc, "status", None))
        return exc
    raise AssertionError(f"čakal chybu {code or kinds}")


def _v1(tmp, name="v1.sqlite3"):
    clock = [1_700_000_000.0]
    store = BetStore(Path(tmp) / name, now=lambda: clock[0], resolve=_resolve)
    return store, clock


def _sums(target, book):
    db = _writer(target)
    try:
        acc, = db.execute("SELECT id FROM accounts WHERE book=? AND alias='legacy'", (book,)).fetchone()
        row = db.execute("""SELECT COALESCE(SUM(cash),0), COALESCE(SUM(held),0),
                          COALESCE(SUM(open_cost),0), COALESCE(SUM(turnover),0),
                          COALESCE(SUM(settled_cost),0), COALESCE(SUM(pnl),0)
                          FROM entries WHERE account=?""", (acc,)).fetchone()
        hold, = db.execute("SELECT COALESCE(SUM(amount),0) FROM holds h JOIN tickets t ON t.id=h.ticket WHERE t.account=?",
                           (acc,)).fetchone()
        return acc, tuple(row), hold
    finally:
        db.close()


def _raw_v1(path, balances, bets, log):
    """Ručne zložená v1 SQLite (percentá konzistentné s validátorom)."""
    db = sqlite3.connect(path)
    try:
        with db:
            for sql in _SCHEMA:
                db.execute(sql)
            for book in BOOK_KEYS:
                total, held, updated = balances.get(book, (0, 0, 1700000000.0))
                db.execute("INSERT INTO balances VALUES (?,?,?,?)", (book, total, held, updated))
            for bet in bets:
                opp = bet["opportunity"]
                db.execute("INSERT INTO bets (id,request_id,request_hash,key,episode,data) VALUES (?,?,?,?,?,?)",
                           (bet["id"], bet.get("client_request_id"), None, opp["key"], opp.get("episode"), _json(bet)))
            for ts, book, kind, delta, held_delta, after, bet_id, note in log:
                db.execute("""INSERT INTO ledger_log
                           (ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note)
                           VALUES (?,?,?,?,?,?,?,?)""",
                           (ts, book, kind, delta, held_delta, after, bet_id, note))
            db.execute("PRAGMA user_version = 1")
            db.execute("PRAGMA application_id = 1112822866")
    finally:
        db.close()


def _pending_bet(bet_id="bt_neg", stake_f=10.0, stake_t=10.0):
    legs = []
    for book, price, stake, outcome in (("fortuna", 2.1, stake_f, "home"), ("tipsport", 2.0, stake_t, "away")):
        leg = _leg(book, price, outcome)
        leg.update(book=book, stake_eur=stake, payout_eur=round(stake * price, 2),
                   result=None, actual_payout_eur=None)
        legs.append(leg)
    return {"id": bet_id, "status": "pending", "created_at": 1700000000.0, "settled_at": None,
            "opportunity": {"key": "opp-neg", "episode": 123.0, "sport": "tennis", "league": "Liga",
                            "home": "A", "away": "B", "start": 1700000100, "market": "Víťaz zápasu"},
            "legs": legs, "currency": "EUR", "total_stake_eur": stake_f + stake_t,
            "reserved": {"fortuna": stake_f, "tipsport": stake_t}, "source": "tracker",
            "client_request_id": "req-neg", "actual_profit_eur": None, "result": None,
            "cancelled_at": None}


def run():
    with tempfile.TemporaryDirectory() as tmp:
        # Migrácia musí prejsť aj cez systémový symlink macOS; zapisovač (store) vyžaduje skutočnú cestu.
        _system_symlinks(Path(tmp))
        tmp = Path(tmp).resolve()
        _empty(Path(tmp))
        _extend_accounts(Path(tmp))
        _pending_case(Path(tmp))
        _settled_cancelled(Path(tmp))
        _negative_and_broken(Path(tmp))
        _json_source(Path(tmp))
        _conflicts(Path(tmp))
        _backup_restore(Path(tmp))
        _strict_and_writer(Path(tmp))
        _v1_unchanged(Path(tmp))
    print("Schéma, migrácia, záloha a obnova BetTrackera v2 prešli")


def _extend_accounts(tmp):
    from unittest.mock import patch
    from ..tests_bettracker_v2 import request
    from .bettracker_statements import normalize_bookmaker
    from .bettracker_store import Ledger

    source = tmp / "old-books.sqlite3"
    _raw_v1(source, {}, [], [])
    path = tmp / "upgrade.sqlite3"
    old = tuple(sql.replace(",'monacobet'", "") for sql in schema._V2_DDL)
    with patch.object(schema, "_V2_DDL", old):
        receipt = schema.migrate(source, path, now=NOW_US)
    db = _writer(path)
    try:
        before = tuple(map(tuple, db.execute("SELECT * FROM accounts ORDER BY id")))
        assert len(before) == len(BOOK_KEYS)
        assert "monacobet" not in db.execute("SELECT sql FROM sqlite_schema WHERE name='accounts'").fetchone()[0]
    finally:
        db.close()

    assert normalize_bookmaker("MonacoBetSK") == "monacobet"
    cmd = request("account", dict(book="monacobet", alias="A", currency="EUR", scale=2))
    for replay in (False, True):
        ledger = Ledger(path)
        try:
            assert ledger.apply("owner", cmd)["duplicate"] is replay
            with ledger.locked() as db:
                assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
                assert schema._read_v2_receipt(db)[1] == receipt
                assert tuple(map(tuple, db.execute(
                    "SELECT * FROM accounts WHERE book!='monacobet' ORDER BY id"))) == before
                assert db.execute("SELECT status FROM accounts WHERE book='monacobet'").fetchone()[0] == "reconcile"
        finally:
            ledger.close()


def _empty(tmp):
    target = tmp / "empty.sqlite3"
    report = schema.migrate(None, target, now=NOW_US)
    assert report["source_kind"] == "empty" and report["source_sha256"] == hashlib.sha256(b"").hexdigest()
    assert report["totals"]["bets"] == 0 and report["accounts"] == [] and report["totals"]["accounts"] == 0
    db = _writer(target)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("PRAGMA application_id").fetchone()[0] == 0x42545452
        assert tuple(db.execute("SELECT stopped,version,restore_pending FROM control").fetchone()) == (0, 0, 0)
        receipt = db.execute("SELECT source_kind,source_sha256,report,report_sha256 FROM migration_receipt").fetchone()
        assert receipt[2] == _json(report)
        assert receipt[3] == hashlib.sha256(receipt[2].encode()).hexdigest()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"control", "accounts", "policies", "operations", "plans", "tickets", "holds", "attempts",
                "commands", "events", "entries", "reviews", "payments", "legacy_map",
                "migration_receipt", "legacy_balances", "legacy_bets", "legacy_ledger_log",
                "legacy_migrations"} <= tables
        # genuinely empty: žiadne legacy účty ani udalosti
        assert db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 0
    finally:
        db.close()
    # idempotentný beh nad rovnakým vstupom: rovnaký report, bez nových riadkov
    assert schema.migrate(None, target, now=NOW_US + 1) == report
    db = _writer(target)
    try:
        assert db.execute("SELECT COUNT(*) FROM migration_receipt").fetchone()[0] == 1
    finally:
        db.close()
    _expect(lambda: schema.migrate(None, tmp / "x.sqlite3", now=True), "invalid_payload", 422)
    _expect(lambda: schema.migrate(None, tmp / "x.sqlite3", now=1.5), "invalid_payload", 422)


def _pending_case(tmp):
    store, _clock = _v1(tmp)
    src = tmp / "v1.sqlite3"
    store.set_available("fortuna", 100.0, "test")
    store.set_available("tipsport", 100.0)
    bet, created = store.add_bet(_payload(stakes=(30.0, 31.5)))
    assert created and bet["status"] == "pending"
    before = _sha(src)
    target = tmp / "v2.sqlite3"
    snapshot = tmp / "before-migration.sqlite3"
    receipt = schema.backup(src, snapshot)
    assert receipt["user_version"] == 1 and receipt["last_seq"] == 4
    assert receipt["sha256"] == _sha(snapshot)
    report = schema.migrate(snapshot, target, now=NOW_US)
    assert _sha(src) == before, "zdroj sa nesmie zmeniť"
    assert report["source_kind"] == "sqlite" and len(report["source_sha256"]) == 64
    assert report["totals"]["bets"] == 1 and report["totals"]["legs"] == 2
    assert report["totals"]["pending"] == 1 and report["totals"]["open_minor"] == 6150
    assert len(report["ledger_checksum"]) == 64
    by_book = {a["book"]: a for a in report["accounts"]}
    assert by_book["fortuna"]["balance_cents"] == 10000 and by_book["fortuna"]["reserved_cents"] == 3000
    assert by_book["fortuna"]["available_cents"] == 7000
    assert by_book["tipsport"]["available_cents"] == 6850
    # §14 prvý prípad: C−H 70 €, obrat 0 na oboch kontách
    for book, avail in (("fortuna", 7000), ("tipsport", 6850)):
        _acc, (cash, held, open_cost, turnover, settled, pnl), hold = _sums(target, book)
        assert cash - held == avail and turnover == 0 and open_cost == 0 and settled == 0 and pnl == 0, book
        assert held == hold > 0
    db = _writer(target)
    try:
        rows = db.execute("""SELECT t.ordinal,t.submission,t.result,t.planned_minor,t.planned_odds,h.kind,h.amount
                             FROM tickets t JOIN holds h ON h.ticket=t.id ORDER BY t.ordinal""").fetchall()
        assert [tuple(r) for r in rows] == [(0, "unknown", "none", 3000, "2.1", "legacy_unknown", 3000),
                                            (1, "unknown", "none", 3150, "2", "legacy_unknown", 3150)]
        assert db.execute("SELECT COUNT(*) FROM tickets WHERE accepted_us IS NOT NULL OR external_id IS NOT NULL"
                          " OR accepted_minor IS NOT NULL").fetchone()[0] == 0
        assert tuple(db.execute("SELECT origin,state FROM operations").fetchone()) == ("legacy", "submission_unknown")
        assert db.execute("SELECT scanner_first_seen FROM operations").fetchone()[0] == 123.0
        assert [tuple(r) for r in db.execute("SELECT ordinal,status FROM legacy_map ORDER BY ordinal")] == \
            [(0, "unreviewed"), (1, "unreviewed")]
        assert db.execute("SELECT COUNT(*) FROM legacy_balances").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM legacy_bets").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM legacy_ledger_log").fetchone()[0] == 4
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind='legacy_opening'").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind='legacy_import'").fetchone()[0] == 2
        eff, = db.execute("SELECT MIN(effective_us) FROM events WHERE kind='legacy_import'").fetchone()
        assert eff == 1_700_000_000_000_000  # round(created_at 1700000000.0 * 1e6)
    finally:
        db.close()
    # druhý beh: rovnaký report, žiadny nový zápis
    n_events = _event_count(target)
    assert schema.migrate(src, target, now=NOW_US + 5) == report
    assert _event_count(target) == n_events
    return src, target, report


def _event_count(path):
    db = _writer(path)
    try:
        return db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        db.close()


def _settled_cancelled(tmp):
    store, _clock = _v1(tmp, "v1s.sqlite3")
    store.set_available("fortuna", 200.0)
    store.set_available("tipsport", 100.0)
    bet, _ = store.add_bet(_payload(key="opp-s", episode=200.0, client_request_id="req-s",
                                    stakes=(20.0, 21.0)))
    settled = store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], True)
    assert settled["status"] == "settled"
    bet2, _ = store.add_bet(_payload(key="opp-c", episode=201.0, client_request_id="req-c",
                                     stakes=(10.0, 10.5)))
    store.cancel(bet2["id"], "test")
    target = tmp / "v2s.sqlite3"
    report = schema.migrate(tmp / "v1s.sqlite3", target, now=NOW_US)
    assert report["totals"]["settled"] == 1 and report["totals"]["cancelled"] == 1
    # §14: výhra 2,10 pri vklade 20 € → C 222 € (nie 244 €), obrat do potvrdenia 0
    _acc, (cash, held, _o, turnover, _s, _p), hold = _sums(target, "fortuna")
    assert cash == 22200 and held == 0 and hold == 0 and turnover == 0
    db = _writer(target)
    try:
        subs = [tuple(r) for r in db.execute("SELECT submission,result FROM tickets ORDER BY op,ordinal")]
        assert ("legacy_unverified", "none") in subs and ("not_submitted", "none") in subs
        states = {r[0] for r in db.execute("SELECT state FROM operations")}
        assert states == {"recovery_required", "abandoned"}
        reasons = {r[0] for r in db.execute("SELECT reason FROM reviews")}
        assert "recovery_required" in reasons
        rows = [json.loads(r[0]) for r in db.execute(
            "SELECT data FROM events WHERE kind='legacy_import' AND ticket IN (SELECT id FROM tickets WHERE submission='legacy_unverified') ORDER BY seq")]
        assert [r["actual_payout_minor"] for r in rows] == [4200, 0]
        assert db.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 0
        # cancelled v1 nohy sú excluded (neblokujú účet ako unreviewed)
        lm = [tuple(r) for r in db.execute(
            "SELECT lm.status,t.submission FROM legacy_map lm JOIN tickets t ON t.id=lm.ticket"
            " ORDER BY lm.bet_id,lm.ordinal")]
        assert ("excluded", "not_submitted") in lm, lm
        assert ("unreviewed", "legacy_unverified") in lm, lm
    finally:
        db.close()


def _negative_and_broken(tmp):
    # záporný opening −5 € s rezervou 10 € → dostupných −15 €
    bet = _pending_bet()
    src = tmp / "neg.sqlite3"
    _raw_v1(src, {"fortuna": (-500, 1000, 1700000000.0), "tipsport": (0, 1000, 1700000000.0)},
            [bet],
            [(1700000000.0, "fortuna", "manual", -500, 0, -500, None, None),
             (1700000000.0, "fortuna", "reserve", 0, 1000, -500, "bt_neg", None),
             (1700000000.0, "tipsport", "reserve", 0, 1000, 0, "bt_neg", None)])
    target = tmp / "neg2.sqlite3"
    schema.migrate(src, target, now=NOW_US)
    _acc, (cash, held, *_rest), _h = _sums(target, "fortuna")
    assert cash == -500 and held == 1000 and cash - held == -1500

    # porušený stĺpec bets.key (data JSON nezmenený) musí konverziu zablokovať
    src_k = tmp / "badkey.sqlite3"
    _raw_v1(src_k, {"fortuna": (-500, 1000, 1700000000.0), "tipsport": (0, 1000, 1700000000.0)},
            [_pending_bet("bt_badkey")],
            [(1700000000.0, "fortuna", "manual", -500, 0, -500, None, None),
             (1700000000.0, "fortuna", "reserve", 0, 1000, -500, "bt_badkey", None),
             (1700000000.0, "tipsport", "reserve", 0, 1000, 0, "bt_badkey", None)])
    con = sqlite3.connect(src_k)
    try:
        with con:
            con.execute("UPDATE bets SET key='other-key' WHERE id='bt_badkey'")
    finally:
        con.close()
    out_k = tmp / "badkey2.sqlite3"
    _expect(lambda: schema.migrate(src_k, out_k, now=NOW_US), "invalid_payload", 422)
    assert not out_k.exists()

    # porušený ledger_log.bet_id bez porušenia FK musí konverziu zablokovať
    bet2 = _pending_bet("bt_bad")
    src2 = tmp / "bad.sqlite3"
    _raw_v1(src2, {"fortuna": (-500, 1000, 1700000000.0), "tipsport": (0, 1000, 1700000000.0)},
            [bet2],
            [(1700000000.0, "fortuna", "manual", -500, 0, -500, None, None),
             (1700000000.0, "fortuna", "reserve", 0, 1000, -500, "bt_missing", None),
             (1700000000.0, "tipsport", "reserve", 0, 1000, 0, "bt_bad", None)])
    before = _sha(src2)
    out = tmp / "bad2.sqlite3"
    _expect(lambda: schema.migrate(src2, out, now=NOW_US), "invalid_payload", 422)
    assert not out.exists() and _sha(src2) == before

    # porušený FK (neznáma stávkovka v logu)
    src3 = tmp / "badfk.sqlite3"
    _raw_v1(src3, {"fortuna": (-500, 1000, 1700000000.0), "tipsport": (0, 1000, 1700000000.0)},
            [_pending_bet("bt_badfk")],
            [(1700000000.0, "xxx", "reserve", 0, 1000, 0, "bt_badfk", None)])
    out3 = tmp / "badfk2.sqlite3"
    _expect(lambda: schema.migrate(src3, out3, now=NOW_US), "invalid_payload", 422)
    assert not out3.exists()

    # nesúlad balance_after
    src4 = tmp / "badbal.sqlite3"
    _raw_v1(src4, {"fortuna": (0, 1000, 1700000000.0), "tipsport": (0, 1000, 1700000000.0)},
            [_pending_bet("bt_badbal")],
            [(1700000000.0, "fortuna", "reserve", 0, 1000, 999, "bt_badbal", None),
             (1700000000.0, "tipsport", "reserve", 0, 1000, 0, "bt_badbal", None)])
    out4 = tmp / "badbal2.sqlite3"
    _expect(lambda: schema.migrate(src4, out4, now=NOW_US), "invalid_payload", 422)
    assert not out4.exists()


def _json_source(tmp):
    balances = {book: {"balance_eur": 0.0, "reserved_eur": 0.0, "available_eur": 0.0,
                       "updated_at": 1700000000.0} for book in BOOK_KEYS}
    balances["fortuna"].update(balance_eur=100.0, reserved_eur=30.0, available_eur=70.0)
    balances["tipsport"].update(balance_eur=100.0, reserved_eur=31.5, available_eur=68.5)
    bet = _pending_bet("bt_json", 30.0, 31.5)
    bet["opportunity"]["key"] = "opp-json"
    log = [
        {"ts": 1700000000.0, "book": "fortuna", "kind": "manual", "delta_eur": 100.0,
         "reserved_delta_eur": 0.0, "balance_after": 100.0, "bet_id": None, "note": None},
        {"ts": 1700000000.0, "book": "tipsport", "kind": "manual", "delta_eur": 100.0,
         "reserved_delta_eur": 0.0, "balance_after": 100.0, "bet_id": None, "note": None},
        {"ts": 1700000000.0, "book": "fortuna", "kind": "reserve", "delta_eur": 0.0,
         "reserved_delta_eur": 30.0, "balance_after": 100.0, "bet_id": "bt_json", "note": None},
        {"ts": 1700000000.0, "book": "tipsport", "kind": "reserve", "delta_eur": 0.0,
         "reserved_delta_eur": 31.5, "balance_after": 100.0, "bet_id": "bt_json", "note": None},
    ]
    payload = {"balances": balances, "bets": [bet], "log": log}
    src = tmp / "legacy.json"
    src.write_text(_json(payload), encoding="utf-8")
    raw = src.read_bytes()
    target = tmp / "json2.sqlite3"
    report = schema.migrate(src, target, now=NOW_US)
    assert src.read_bytes() == raw, "pôvodný JSON sa nesmie zmeniť"
    assert report["source_kind"] == "json"
    assert report["source_sha256"] == hashlib.sha256(raw).hexdigest()
    _acc, (cash, held, *_r), _h = _sums(target, "fortuna")
    assert cash - held == 7000
    db = _writer(target)
    try:
        mig = db.execute("SELECT sha256 FROM legacy_migrations WHERE id='tracker-json-v0'").fetchone()
        assert mig[0] == hashlib.sha256(raw).hexdigest()
    finally:
        db.close()
    assert schema.migrate(src, target, now=NOW_US) == report

    # demo záznam v osobnej knihe sa odmietne
    bet_demo = copy.deepcopy(bet)
    bet_demo["source"] = "preview-demo"
    src2 = tmp / "demo.json"
    src2.write_text(_json({"balances": balances, "bets": [bet_demo], "log": log}), encoding="utf-8")
    out = tmp / "demo2.sqlite3"
    _expect(lambda: schema.migrate(src2, out, now=NOW_US), "invalid_payload", 422)
    assert not out.exists()


def _conflicts(tmp):
    # vlastný malý zdroj/cieľ pre konflikty
    store, _c = _v1(tmp, "conf.sqlite3")
    store.set_available("fortuna", 50.0)
    srcp = tmp / "conf.sqlite3"
    tgt = tmp / "conf2.sqlite3"
    schema.migrate(srcp, tgt, now=NOW_US)
    digest = _sha(tgt)
    # iný vstup na existujúci cieľ → konflikt, cieľ nedotknutý
    _expect(lambda: schema.migrate(None, tgt, now=NOW_US), "migration_conflict", 409)
    assert _sha(tgt) == digest
    # poškodený report hash: receipt je insert-only, preto poškodenie priamo v súbore
    raw = bytearray(tgt.read_bytes())
    idx = raw.find(b'"source_kind"')
    assert idx > 0
    raw[idx + 3] ^= 0x01
    tgt.write_bytes(bytes(raw))
    os.chmod(tgt, 0o600)
    digest = _sha(tgt)
    _expect(lambda: schema.migrate(srcp, tgt, now=NOW_US), "migration_conflict", 409)
    assert _sha(tgt) == digest
    _expect(lambda: open_writer(tgt), "unavailable", 503)
    db = sqlite3.connect(tgt.as_uri() + "?mode=ro", uri=True)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        db.close()

    # cieľ je v1 databáza
    v1tgt = tmp / "isv1.sqlite3"
    BetStore(v1tgt)
    before = _sha(v1tgt)
    _expect(lambda: schema.migrate(srcp, v1tgt, now=NOW_US), "migration_conflict", 409)
    assert _sha(v1tgt) == before

    # predvytvorený cieľ so sentinel obsahom sa nikdy neprepíše
    sentinel = tmp / "sentinel.sqlite3"
    sentinel.write_bytes(b"sentinel")
    _expect(lambda: schema.migrate(srcp, sentinel, now=NOW_US), "migration_conflict", 409)
    assert sentinel.read_bytes() == b"sentinel"

    # chýbajúci a neplatný vstup
    out = tmp / "never.sqlite3"
    _expect(lambda: schema.migrate(tmp / "missing.sqlite3", out, now=NOW_US), "not_found", 404)
    assert not out.exists()
    garbage = tmp / "garbage.sqlite3"
    garbage.write_bytes(b"not a database at all" * 10)
    _expect(lambda: schema.migrate(garbage, out, now=NOW_US))
    assert not out.exists()

    # demo SQLite (application_id BTDM) sa odmietne
    demo = tmp / "demo.sqlite3"
    BetStore(demo, demo=True)
    _expect(lambda: schema.migrate(demo, out, now=NOW_US), "invalid_payload", 422)
    assert not out.exists()

    # symlink cieľ
    link = tmp / "link.sqlite3"
    real = tmp / "real.sqlite3"
    real.write_bytes(b"x")
    link.symlink_to(real)
    _expect(lambda: schema.migrate(srcp, link, now=NOW_US), "migration_conflict", 409)
    assert real.read_bytes() == b"x"


def _system_symlinks(tmp):
    from unittest.mock import patch

    # Povolené sú len presné systémové symlinky macOS, nie symlink používateľa ani iný cieľ.
    for path in ("/tmp", "/var"):
        allowed = sys.platform == "darwin" and os.path.islink(path)
        assert schema._is_allowed_system_symlink(Path(path)) is allowed
    if sys.platform == "darwin":
        schema._reject_symlink_components(Path("/var/folders"))
        schema._reject_symlink_components(Path("/tmp/bettracker.sqlite3"))

    real = _priv_dir(tmp / "real-dir")
    link = tmp / "link-dir"
    link.symlink_to(real)
    _expect(lambda: schema._reject_symlink_components(link / "db.sqlite3"), "migration_conflict", 409)
    system = schema._DARWIN_SYSTEM_SYMLINKS
    with patch.object(schema, "_DARWIN_SYSTEM_SYMLINKS", {**system, link: "private/var"}):
        _expect(lambda: schema._reject_symlink_components(link / "db.sqlite3"), "migration_conflict", 409)
    with patch.object(schema, "_DARWIN_SYSTEM_SYMLINKS", {**system, link: str(real)}):
        schema._reject_symlink_components(link / "db.sqlite3")

    source = tmp / "symlink-source.sqlite3"
    _raw_v1(source, {}, [], [])
    target = _priv_dir(tmp / "migrated") / "v2.sqlite3"
    schema.migrate(source, target, now=NOW_US)
    assert target.is_file()


def _backup_restore(tmp):
    store, _c = _v1(tmp, "b.sqlite3")
    store.set_available("fortuna", 100.0)
    store.set_available("tipsport", 100.0)
    store.add_bet(_payload(key="opp-b", episode=300.0, client_request_id="req-b", stakes=(30.0, 31.5)))
    src = tmp / "b.sqlite3"
    live = tmp / "live.sqlite3"
    schema.migrate(src, live, now=NOW_US)
    live_before = _sha(live)
    last_seq = _event_count(live)

    bak_dir = tmp / "backups" / "daily"
    bak = bak_dir / "bt.sqlite3"
    report = schema.backup(live, bak)
    assert report["sha256"] == _sha(bak) and report["last_seq"] == last_seq
    assert report["size"] == bak.stat().st_size
    assert report["user_version"] == 2 and report["application_id"] == 0x42545452
    sidecar = bak.with_name(bak.name + ".sha256")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == report
    assert _sha(live) == live_before, "záloha nesmie meniť živú DB"
    # opakovaná záloha na rovnaký cieľ → konflikt, existujúca záloha nedotknutá
    bak_before = _sha(bak)
    _expect(lambda: schema.backup(live, bak), "migration_conflict", 409)
    assert _sha(bak) == bak_before

    # obnova šťastná cesta
    restored = tmp / "restored.sqlite3"
    RESTORE_NOW = NOW_US + 777_000_000
    rreport = schema.restore(bak, restored, now=RESTORE_NOW)
    assert rreport["sha256"] == report["sha256"] and rreport["backup_last_seq"] == last_seq
    assert rreport["last_seq"] == last_seq + 1  # restore marker
    assert rreport["restore_pending"] is True and rreport["stopped"] is True
    assert rreport["control_version"] == 1
    assert _sha(bak) == bak_before, "obnova nesmie meniť zálohu"
    db = _writer(restored)
    try:
        assert tuple(db.execute("SELECT stopped,version,restore_pending FROM control").fetchone()) == (1, 1, 1)
        assert db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0] == last_seq + 1
        marker = db.execute("SELECT kind,actor,data,recorded_us,effective_us FROM events WHERE seq=?", (last_seq + 1,)).fetchone()
        assert marker[0] == "restore" and marker[1] == "system"
        assert marker[3] == RESTORE_NOW and marker[4] == RESTORE_NOW, marker
        committed, = db.execute(
            "SELECT committed_us FROM commands WHERE request_id IN"
            " (SELECT request_id FROM events WHERE seq=?)", (last_seq + 1,)).fetchone()
        assert committed == RESTORE_NOW, committed
        mdata = json.loads(marker[2])
        assert mdata["backup_sha256"] == report["sha256"] and mdata["backup_last_seq"] == last_seq
        cmd = db.execute("SELECT request_id FROM commands WHERE request_id IN (SELECT request_id FROM events WHERE seq=?)",
                         (last_seq + 1,)).fetchone()
        import uuid as _uuid
        assert _uuid.UUID(cmd[0]).version == 5
    finally:
        db.close()
    _acc, (cash, held, *_r), _h = _sums(restored, "fortuna")
    assert cash - held == 7000

    # cieľ obnovy už existuje
    _expect(lambda: schema.restore(bak, restored), "migration_conflict", 409)

    # poškodená záloha (digest nesedí) → chyba, cieľ nevznikne
    bad = tmp / "bad-backup.sqlite3"
    data = bytearray(bak.read_bytes())
    data[len(data) // 2] ^= 0xFF
    bad.write_bytes(bytes(data))
    bad_side = bad.with_name(bad.name + ".sha256")
    bad_side.write_text(sidecar.read_text(encoding="utf-8"), encoding="utf-8")
    out = tmp / "never-restored.sqlite3"
    _expect(lambda: schema.restore(bad, out), "migration_conflict", 409)
    assert not out.exists()

    # chýbajúci sidecar
    noside = tmp / "noside.sqlite3"
    noside.write_bytes(bak.read_bytes())
    _expect(lambda: schema.restore(noside, tmp / "nr2.sqlite3"))
    assert not (tmp / "nr2.sqlite3").exists()

    # sidecar s cudzím last_seq
    wrong = tmp / "wrong.sqlite3"
    wrong.write_bytes(bak.read_bytes())
    wreport = dict(report)
    wreport["last_seq"] = last_seq + 9
    wrong.with_name(wrong.name + ".sha256").write_text(_json(wreport), encoding="utf-8")
    _expect(lambda: schema.restore(wrong, tmp / "nr3.sqlite3"))
    assert not (tmp / "nr3.sqlite3").exists()

    # useknutá záloha aj s aktualizovaným sidecar digestom → integrita zlyhá
    trunc = tmp / "trunc.sqlite3"
    trunc.write_bytes(bak.read_bytes()[:512])
    treport = dict(report)
    treport["sha256"] = _sha(trunc)
    treport["size"] = trunc.stat().st_size
    trunc.with_name(trunc.name + ".sha256").write_text(_json(treport), encoding="utf-8")
    _expect(lambda: schema.restore(trunc, tmp / "nr4.sqlite3"))
    assert not (tmp / "nr4.sqlite3").exists()

    # Záloha v1 musí ísť cez migráciu; sama nie je obnoviteľnou v2.
    before = tmp / "v1bak.sqlite3"
    schema.backup(src, before)
    _expect(lambda: schema.restore(before, tmp / "wrong-version.sqlite3"))
    assert not (tmp / "wrong-version.sqlite3").exists()
    leaked = [str(x) for x in tmp.rglob(".bt-migrate-*.partial*")]
    assert leaked == [], leaked
    # restore bez now (default time.time_ns) a nesprávny now typ
    restored2 = tmp / "restored2.sqlite3"
    r2 = schema.restore(bak, restored2)
    assert r2["last_seq"] == last_seq + 1
    _expect(lambda: schema.restore(bak, tmp / "nr5.sqlite3", now=True))
    assert not (tmp / "nr5.sqlite3").exists()

    # Overenie P1: neoverený -wal / -shm / -journal vedľa zálohy nesmie prejsť cez restore/_verify_v2_file
    tamper_dir = tmp / "tamper_sidecar"
    tamper_dir.mkdir(mode=0o700)
    tampered_bak = tamper_dir / "bak.sqlite3"
    tampered_bak.write_bytes(bak.read_bytes())
    tampered_bak.chmod(0o600)
    tampered_bak.with_name(tampered_bak.name + ".sha256").write_text(
        sidecar.read_text(encoding="utf-8"), encoding="utf-8")
    # Vytvoríme -wal/-shm s necheckpointnutou zmenou účtu na kópii DB pri zachovaní rovnakého hlavného súboru
    stage = tamper_dir / "stage.sqlite3"
    stage.write_bytes(bak.read_bytes())
    stage.chmod(0o600)
    sconn = sqlite3.connect(str(stage))
    try:
        sconn.execute("PRAGMA journal_mode = WAL")
        sconn.execute("PRAGMA wal_autocheckpoint = 0")
        sconn.execute("UPDATE accounts SET alias = 'TAMPERED'")
        sconn.commit()
        assert Path(str(stage) + "-wal").exists() and Path(str(stage) + "-wal").stat().st_size > 0
        Path(str(tampered_bak) + "-wal").write_bytes(Path(str(stage) + "-wal").read_bytes())
        if Path(str(stage) + "-shm").exists():
            Path(str(tampered_bak) + "-shm").write_bytes(Path(str(stage) + "-shm").read_bytes())
    finally:
        sconn.close()
    assert _sha(tampered_bak) == report["sha256"]
    wal_out = tamper_dir / "wal-restored.sqlite3"
    _expect(lambda: schema.restore(tampered_bak, wal_out), "migration_conflict", 409)
    assert not wal_out.exists()
    _expect(lambda: schema._verify_v2_file(tampered_bak), "migration_conflict", 409)
    for suf in ("-wal", "-shm"):
        Path(str(tampered_bak) + suf).unlink(missing_ok=True)
    # Rovnako aj samostatný -shm alebo -journal alebo symlinkovaný -wal vedľa zálohy
    for suf in ("-shm", "-journal"):
        side = Path(str(tampered_bak) + suf)
        side.write_bytes(b"unverified")
        _expect(lambda: schema.restore(tampered_bak, wal_out), "migration_conflict", 409)
        assert not wal_out.exists()
        side.unlink()
    wal_link = Path(str(tampered_bak) + "-wal")
    wal_link.symlink_to(tamper_dir / "missing-wal")
    _expect(lambda: schema.restore(tampered_bak, wal_out), "migration_conflict", 409)
    assert not wal_out.exists()
    wal_link.unlink()


def _strict_and_writer(tmp):
    old = tmp / "wrong-version.sqlite3"
    BetStore(old)
    old.chmod(0o600)
    original = old.read_bytes()
    _expect(lambda: open_writer(old), "unavailable", 503)
    assert old.read_bytes() == original  # Ani zmena režimu journalu v1.
    target = tmp / "strict.sqlite3"
    schema.migrate(None, target, now=NOW_US)
    db = _writer(target)
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
        assert isinstance(db.execute("SELECT 1").fetchone(), sqlite3.Row)
        # open_writer nesmie vytvoriť chýbajúcu DB (mode=rw) a práva sa vynucujú
        missing = tmp / "missing-writer.sqlite3"
        _expect(lambda: open_writer(missing), "not_found", 404)
        assert not missing.exists()
        loose = tmp / "loose.sqlite3"
        loose.write_bytes(b"")
        os.chmod(loose, 0o644)
        _expect(lambda: check_writer_path(loose), "invalid_path", 422)
        os.chmod(loose, 0o600)
        wal = Path(str(loose) + "-wal")
        wal.symlink_to(missing)
        _expect(lambda: check_writer_path(loose), "invalid_path", 422)
        wal.unlink()
        shm = Path(str(loose) + "-shm")
        shm.touch()
        shm.chmod(0o644)
        _expect(lambda: check_writer_path(loose), "invalid_path", 422)
        # nové CHECK hodnoty sú povolené (mixed / visible / intent / unknown)
        with transaction(db):
            db.execute("INSERT INTO accounts VALUES ('acc-mixed','fortuna','mixedchk','EUR',2,'reconcile',0,NULL)")
            db.execute("INSERT INTO operations VALUES ('op-mixed','external',NULL,NULL,NULL,NULL,NULL,'selected',0,1,NULL,'{}',NULL)")
            db.execute("INSERT INTO tickets (id,op,account,ordinal,native,planned_minor,planned_odds,submission,result,version) "
                       "VALUES ('t-mixed','op-mixed','acc-mixed',0,'{}',100,'2','accepted','mixed',0)")
            db.execute("INSERT INTO holds VALUES ('t-mixed','visible',10,1,NULL)")
        with transaction(db):
            db.execute("DELETE FROM holds WHERE ticket='t-mixed'")
            db.execute("DELETE FROM tickets WHERE id='t-mixed'")
            db.execute("INSERT INTO tickets (id,op,account,ordinal,native,submission,result,version) "
                       "VALUES ('t-mixed','op-mixed','acc-mixed',0,'{}','unknown','none',0)")
            db.execute("INSERT INTO holds VALUES ('t-mixed','unknown',10,1,NULL)")
        with transaction(db):
            db.execute("UPDATE holds SET kind='intent' WHERE ticket='t-mixed'")
            db.execute("DELETE FROM holds WHERE ticket='t-mixed'")
            db.execute("DELETE FROM tickets WHERE id='t-mixed'")
            db.execute("DELETE FROM operations WHERE id='op-mixed'")
            db.execute("DELETE FROM accounts WHERE id='acc-mixed'")
        # Odložený FK dovoľuje vložiť výsledok príkazu až na konci transakcie.
        # (Insert-only triggery: riadky ostávajú; kontrola len commit bez porušenia FK.)
        with transaction(db):
            db.execute("""INSERT INTO events (event_id,request_id,n,kind,actor,effective_us,recorded_us,evidence,data)
                       VALUES ('ev-defer','req-defer',0,'restore','system',1,1,'{}','{}')""")
            db.execute("INSERT INTO commands VALUES ('req-defer','system',?,1,'{}')",
                       ("0" * 64,))
            db.execute("INSERT INTO legacy_bets(id,key,data) VALUES ('x','op','{}')")
        # Insert-only triggery: UPDATE/DELETE na denníku a legacy tabuľkách zlyhá.
        for sql in (
            "UPDATE commands SET actor='x' WHERE request_id='req-defer'",
            "DELETE FROM commands WHERE request_id='req-defer'",
            "UPDATE events SET kind='x' WHERE event_id='ev-defer'",
            "DELETE FROM events WHERE event_id='ev-defer'",
            "UPDATE migration_receipt SET report='{}'",
            "DELETE FROM migration_receipt WHERE id=1",
            "DELETE FROM legacy_balances WHERE book='fortuna'",
            "UPDATE legacy_bets SET data='changed' WHERE id='x'",
        ):
            try:
                with transaction(db):
                    db.execute(sql)
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"insert-only trigger malo odmietnuť: {sql}")
        # entries/policies/plans triggery existujú (prázdne tabuľky: DELETE bez riadkov nevadí,
        # ale UPDATE cez trigger na neexistujúcom riadku tiež prejde; over trigger existenciu)
        trig = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        for name in ("commands_no_update", "events_no_delete", "entries_no_update",
                     "policies_no_delete", "plans_no_update", "migration_receipt_no_delete",
                     "legacy_balances_no_update", "legacy_bets_no_delete",
                     "legacy_map_no_delete", "legacy_map_no_mutate"):
            assert name in trig, (name, sorted(trig))
        # legacy_map: status smie meniť, kľúčové stĺpce nie
        with transaction(db):
            db.execute("INSERT INTO accounts VALUES ('acc-lm','fortuna','lmchk','EUR',2,'reconcile',0,NULL)")
            db.execute("INSERT INTO operations VALUES ('op-lm','external',NULL,NULL,NULL,NULL,NULL,'selected',0,1,NULL,'{}',NULL)")
            db.execute("INSERT INTO tickets (id,op,account,ordinal,native,submission,result,version) "
                       "VALUES ('t-lm','op-lm','acc-lm',0,'{}','not_submitted','none',0)")
            db.execute("INSERT INTO legacy_map VALUES ('bt-lm',0,'t-lm','unreviewed')")
            db.execute("UPDATE legacy_map SET status='confirmed' WHERE ticket='t-lm'")
        try:
            with transaction(db):
                db.execute("UPDATE legacy_map SET ticket='t-other' WHERE ticket='t-lm'")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("legacy_map kľúč/ticket nesmie meniť")
        # prievlak z iného vlákna: spojenie vytvorené tu sa použije v thread cez nový writer
        errs = []
        def _touch():
            try:
                other = _writer(target)
                try:
                    with transaction(other):
                        other.execute("SELECT 1")
                finally:
                    other.close()
            except BaseException as exc:  # noqa: BLE001
                errs.append(exc)
        th = threading.Thread(target=_touch)
        th.start()
        th.join(10)
        assert not errs, errs
        # STRICT: nesprávny typ a CHECK hodnoty
        for sql in (
            "INSERT INTO accounts VALUES (1,'fortuna','strictchk','EUR','x','active',0,NULL)",
            "INSERT INTO accounts VALUES ('a','fortuna','legacy','EUR',2,'bogus',0,NULL)",
            "INSERT INTO holds VALUES ('t','reserved',0,1,NULL)",
            "INSERT INTO tickets (id,op,account,ordinal,native,submission,result,version) "
            "VALUES ('t','o','a',0,'{}','bogus','none',0)",
            "INSERT INTO reviews (id,reason,opened_seq) VALUES ('r','x',1)",
        ):
            try:
                with transaction(db):
                    db.execute(sql)
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"STRICT/CHECK malo odmietnuť: {sql}")
        # transaction rollback: čiastočný zápis sa neuloží
        try:
            with transaction(db):
                db.execute("INSERT INTO accounts VALUES ('acc1','fortuna','acc1alias','EUR',2,'reconcile',0,NULL)")
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        assert db.execute("SELECT COUNT(*) FROM accounts WHERE id='acc1'").fetchone()[0] == 0
        with transaction(db):
            db.execute("INSERT INTO accounts VALUES ('acc1','fortuna','acc1alias','EUR',2,'reconcile',0,NULL)")
        assert db.execute("SELECT COUNT(*) FROM accounts WHERE id='acc1'").fetchone()[0] == 1
    finally:
        db.close()
    # BetStore nad v2 nesmie inicializovať v1 ani meniť súbor
    before = _sha(target)
    _expect(lambda: BetStore(target), kinds=(ValueError,))
    assert _sha(target) == before
    db = _writer(target)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='balances'").fetchone() is None
    finally:
        db.close()


def _v1_unchanged(tmp):
    store, _clock = _v1(tmp, "v1ok.sqlite3")
    store.set_available("fortuna", 200.0)
    store.set_available("tipsport", 50.0)
    bet, created = store.add_bet(_payload(key="opp-ok", episode=400.0, client_request_id="req-ok"))
    assert created
    again, created2 = store.add_bet(_payload(key="opp-ok", episode=400.0, client_request_id="req-ok"))
    assert not created2 and again["id"] == bet["id"]
    settled = store.settle(bet["id"], [{"result": "won"}, {"result": "lost"}], True)
    assert settled["result"] == "won" and settled["actual_profit_eur"] == 1.0
    assert store.balances()["balances"]["fortuna"]["balance_eur"] == 222.0


if __name__ == "__main__":
    run()
