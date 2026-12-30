"""Regresie finding #1 (rollback pod zámkom) a #6 (kanonická interrupted projekcia):
`_transaction()` drží zámok cez BEGIN..ROLLBACK aj pri nesql výnimke, druhý thread
nevstupuje do otvorenej transakcie počas rollbacku; interrupted epizóda má
invalid_at stĺpec, transitions.group_key z episodes a bez end_kind/cause zvyškov."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import zlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from unittest.mock import patch

from ..scanner_arb_history import HistorySink
from .arb_history import ArbHistory, _end_kind
from .archive_writer import ArchiveWriter


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rec(key="ver:k1", since=100.0, last=100.0, profit=4.0, state="active", **kw):
    rec = {"key": key, "market": "1x2", "label": "Zápas", "state": state, "profit": profit,
           "best_profit": profit, "active_since": since, "first_seen": since, "last_seen": last,
           "invalid_at": None if state == "active" else last, "reason": None, "identity_verified": True,
           "identity_provisional": False, "live": False,
           "event": {"id": "ev1", "sport": "soccer", "league": "Liga", "home": "Alfa", "away": "Beta",
                     "start": since + 3600, "live": False},
           "legs": [{"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": "f1",
                     "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
                    {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
                     "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]}
    rec.update(kw)
    return rec


META = {"profile": {"name": "Produkcia", "version": 1, "digest": "p1"}, "config_revision": 3,
        "input": {"seq": 7, "digest": "in1", "at": 100.0}}


def _db(tmp: str) -> str:
    return os.path.join(tmp, "hist", "arb.sqlite3")


def _raw(path: str, sql: str, args=()):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


class _TestInterrupt(KeyboardInterrupt):
    pass


class _InterruptAtReset(ArbHistory):
    """Jeden čakajúci signál pri vstupe do Python setteru, iba na tejto inštancii."""
    armed = False

    def __setattr__(self, name, value):
        if name == "_txn_depth" and value == 0 and self.armed:
            self.armed = False
            raise _TestInterrupt("reset")
        super().__setattr__(name, value)


def test_scanner_busy_commit_then_forced_close_keeps_batch() -> None:
    """Čitateľ v rollback journale blokuje až COMMIT. Pri close musí byť replay trvalý."""
    with tempfile.TemporaryDirectory() as tmp:
        path, spool = _db(tmp), os.path.join(tmp, "pending.db")
        sink = HistorySink(path, spool, "s", min_free_mb=0)
        h = sink.db = _InterruptAtReset(path, producer="scanner", defer_recovery=True, timeout=0)
        try:
            assert sink.can_admit_scan()
            assert h._con.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            h._use_reader = False
            generation = h.write_generation
            boundaries = []

            def trace(sql):
                if sql in ("BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"):
                    boundaries.append(sql)

            h._con.set_trace_callback(trace)
            with closing(sqlite3.connect(path)) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM episodes").fetchone()
                h.armed = True
                with suppress(_TestInterrupt):
                    sink.write([("scanner", "s", _rec("busy"), {})])
                h.armed = False
                failed = h._txn_depth, h._con.in_transaction, h.write_generation
        finally:
            sink.close(force=True)
        assert sink.lost_batches == 0
        assert _raw(path, "SELECT producer, key FROM episodes") == [("scanner", "busy")]
        assert _raw(path, "SELECT COUNT(*) FROM history_replays") == [(1,)]
        assert _raw(spool, "SELECT COUNT(*) FROM pending") == [(0,)]
        assert failed == (0, False, generation)
        assert boundaries == ["BEGIN IMMEDIATE", "COMMIT", "ROLLBACK", "BEGIN IMMEDIATE", "COMMIT"]


def test_successful_commit_does_not_leave_next_write_in_autocommit() -> None:
    """Falošné vnorenie po úspechu by ďalšiu dávku uložilo po príkazoch aj pri zákaze COMMIT."""
    with tempfile.TemporaryDirectory() as tmp, closing(_InterruptAtReset(_db(tmp))) as h:
        assert h._use_reader
        generation = h.write_generation
        h.armed = True
        with suppress(_TestInterrupt):
            h.write([("A", "i", _rec("ok"), {})], batch_id="ok")
        h.armed = False
        assert _raw(h.path, "SELECT batch_id FROM history_replays") == [("ok",)]

        def deny_commit(action, name, *_):
            if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        h._con.set_authorizer(deny_commit)
        try:
            h.write([("A", "i", _rec("denied"), {})], batch_id="denied")
        except sqlite3.DatabaseError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_AUTH
        else:
            raise AssertionError("zápis potvrdil dávku bez vlastného COMMIT")
        finally:
            h._con.set_authorizer(None)
        assert h.write_generation == generation + 1 and not h._con.in_transaction
        assert _raw(h.path, "SELECT batch_id FROM history_replays") == [("ok",)]
        assert _raw(h.path, "SELECT key FROM episodes") == [("ok",)]


def test_inspector_interrupted_body_replays_before_next_writer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        with (closing(_InterruptAtReset(path, defer_recovery=True)) as h,
              closing(ArchiveWriter(h, os.path.join(tmp, "pending.db"))) as writer):
            assert writer.recover() and h._use_reader
            generation = h.write_generation
            # Receipt už je v transakcii, no epizóda ešte chýba.
            h.armed = True
            with patch.object(h, "_upsert_episode", side_effect=_TestInterrupt), suppress(_TestInterrupt):
                writer.write([("A", "i", _rec("first"), {})], batch_id="first")
            h.armed = False
            assert writer.pending == 1 and h.write_generation == generation
            assert not _raw(path, "SELECT batch_id FROM history_replays")
            assert writer.flush() and writer.pending == 0
            assert _raw(path, "SELECT key FROM episodes") == [("first",)]
            assert h._txn_depth == 0 and not h._con.in_transaction
            with ThreadPoolExecutor(1) as pool:
                rows = [("A", "i", _rec("next"), {})]
                assert pool.submit(writer.write, rows, batch_id="next").result(timeout=10)
            assert h.write_generation == generation + 2
        assert _raw(path, "SELECT batch_id FROM history_replays ORDER BY batch_id") == [("first",), ("next",)]
        with closing(ArbHistory(path)) as reopened:
            assert _raw(path, "SELECT key, state FROM episodes ORDER BY key") == [
                ("first", "interrupted"), ("next", "interrupted")]
            assert not reopened.write(rows, batch_id="next")


def test_interrupt_after_begin_rolls_back_only_own_transaction() -> None:
    class InterruptAfterBegin(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            cursor = super().execute(sql, parameters)
            if sql.startswith("BEGIN"):
                raise _TestInterrupt
            return cursor

    with tempfile.TemporaryDirectory() as tmp, closing(ArbHistory(_db(tmp))) as h:
        with (closing(sqlite3.connect(h.path, isolation_level=None, factory=InterruptAfterBegin)) as con,
              patch.object(h, "_con", con)):
            for immediate in (True, False):
                with suppress(_TestInterrupt), h._transaction(immediate=immediate):
                    raise AssertionError("prerušený BEGIN nesmie spustiť telo")
                assert not con.in_transaction and h._txn_depth == 0
            con.cursor().execute("BEGIN")
            with suppress(sqlite3.OperationalError), h._transaction():
                raise AssertionError("BEGIN nad otvorenou transakciou mal zlyhať")
            assert con.in_transaction
            con.execute("ROLLBACK")


def test_transaction_rolls_back_non_sqlite_and_retry_works() -> None:
    """Nesql výnimka vnútri `_finish_interrupted` transakcie: rollback pod zámkom,
    `_recovered` ostáva False, retry na tom istom objekte prejde."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        try:
            h.write([("A", "run1", _rec(last=110.0), META)])
            def boom():
                raise ValueError("boom")
            h._import_legacy = boom                     # type: ignore[method-assign]
            try:
                h._finish_interrupted()
            except ValueError:
                pass
            else:
                raise AssertionError("non-sqlite exception must propagate")
            assert not h._con.in_transaction            # transakcia nezostala visieť
            assert not h._recovered
            assert h.episodes()["rows"][0]["state"] == "active"   # nič sa necommitlo
            del h._import_legacy
            h._finish_interrupted()                     # retry na tom istom objekte
            assert h._recovered
            ep = h.episodes()["rows"][0]
            assert ep["state"] == "interrupted" and ep["ended_at"] == 110.0
        finally:
            h.close()


def test_second_thread_cannot_enter_during_rollback_gap() -> None:
    """Thread 2 píše počas zlyhania threadu 1: nesmie naraziť na otvorenú transakciu
    (`cannot start a transaction within a transaction`) ani čítať nepotvrdené riadky;
    thread 1 rollbackne, thread 2 potom commitne vlastný zápis."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        inside, release = threading.Event(), threading.Event()
        outcome: dict = {}
        try:
            h.write([("A", "run1", _rec(key="ver:a", last=110.0), META)])
            def fail_slowly():
                inside.set()
                assert release.wait(timeout=10)
                raise ValueError("boom")
            h._import_legacy = fail_slowly              # type: ignore[method-assign]

            def first():
                try:
                    h._finish_interrupted()
                    outcome["first"] = "ok"
                except BaseException as e:              # noqa: BLE001 - test zachytáva thread výsledok
                    outcome["first"] = e

            def second():
                outcome["second_started"] = True
                try:
                    outcome["second"] = h.write([("A", "run1", _rec(key="ver:b", last=120.0), META)])
                except BaseException as e:              # noqa: BLE001
                    outcome["second"] = e

            t1 = threading.Thread(target=first)
            t2 = threading.Thread(target=second)
            t1.start()
            assert inside.wait(timeout=10)              # t1 je vnútri otvorenej transakcie
            t2.start()
            import time as _time
            _time.sleep(0.3)                            # t2 sa musí pokúsiť o BEGIN počas t1 txn
            release.set()
            t1.join(timeout=10); t2.join(timeout=10)
            assert not t1.is_alive() and not t2.is_alive()
            assert isinstance(outcome.get("first"), ValueError), outcome
            assert outcome.get("second") is True, outcome   # žiadny "transaction within transaction"
            assert not h._con.in_transaction
            states = {r[0]: r[1] for r in _raw(path, "SELECT key, state FROM episodes")}
            assert states["ver:a"] == "active"          # rollback t1: A ostáva aktívna
            assert states["ver:b"] == "active"          # zápis t2 sa nestratil rollbackom
        finally:
            release.set(); h.close()


class _Flaky(sqlite3.Connection):
    def execute(self, sql, parameters=(), /):           # noqa: D102
        if str(sql).lstrip().upper().startswith("DELETE FROM TRANSITIONS"):
            raise ValueError("boom")
        return super().execute(sql, parameters)


def test_clear_rolls_back_on_non_sqlite() -> None:
    """`clear()` cez `_transaction()`: nesql chyba v strede DELETE dávky rollbackne
    aj prvý DELETE a nezanechá otvorenú transakciu."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        orig = h._con
        try:
            h.write([("A", "run1", _rec(last=110.0), META)])
            h._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None,
                                     timeout=30.0, factory=_Flaky)
            try:
                h.clear(["A"])
            except ValueError:
                pass
            else:
                raise AssertionError("non-sqlite exception must propagate")
            assert not h._con.in_transaction
            h._con.close()
            h._con = orig
            assert h.page("A")                          # opps riadok prežil (rollback)
            assert h.clear(["A"]) == 1 and h.page("A") == []
        finally:
            try:
                h._con.close()
            except Exception:
                pass
            if h._con is not orig:
                h.close()


def test_transaction_helper_nesting_and_deferred() -> None:
    """Vnorený `_transaction` sa pripojí k vonkajšej (bez vlastného COMMITu);
    `immediate=False` používa odložený BEGIN a commitne pri čistom výstupe."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock(), defer_recovery=True)
        try:
            try:
                with h._transaction():
                    h._con.execute("INSERT INTO history_meta (key, value) VALUES ('k1', '1')")
                    with h._transaction(immediate=False):   # join: nesmie commitnúť ani otvoriť novú
                        h._con.execute("INSERT INTO history_meta (key, value) VALUES ('k2', '1')")
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            assert not h._con.in_transaction
            assert h._con.execute("SELECT COUNT(*) FROM history_meta WHERE key IN ('k1', 'k2')").fetchone()[0] == 0
            with h._transaction(immediate=False):
                h._con.execute("INSERT INTO history_meta (key, value) VALUES ('k3', '1')")
            assert h._con.execute("SELECT value FROM history_meta WHERE key = 'k3'").fetchone()[0] == "1"
        finally:
            h.close()


def test_interrupted_projection_canonical_and_group_key_reused() -> None:
    """#6: interrupted epizóda má `invalid_at` stĺpec aj v JSON, bez zvyškov
    end_kind/end_cause/cause; transition nesie episodes.group_key aj keď sa
    blob nohy líšia (starý kód group_key prepočítaval z bloku)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(last=100.0), META)])
        leftover = _rec(last=110.0, end_kind="expired", end_cause="quote_stale", cause="quote_stale")
        h.write([("A", "run1", leftover, META)])
        h.close()
        # latest/episodes blob aj opps blob: neúplné nohy → prepočítaný group_key by sa líšil
        corrupt = {**leftover, "legs": [{"bookmaker": "Ina"}]}
        blob = zlib.compress(json.dumps(corrupt, ensure_ascii=False).encode(), 6)
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET latest_data = ?", (blob,))
        con.execute("UPDATE opps SET data = ?", (blob,))
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock())           # reopen = _finish_interrupted
        try:
            row = _raw(path, "SELECT group_key, invalid_at, ended, end_kind, end_cause, state FROM episodes")[0]
            ep_gk, invalid_at, ended, ek, ec, state = row
            assert state == "interrupted" and invalid_at == 110.0 and ended == 110.0
            assert ek is None and ec is None
            t = _raw(path, "SELECT group_key FROM transitions WHERE kind = 'interrupted'")[0][0]
            assert t == ep_gk                           # nikdy prepočítaný z bloku
            ep = h2.episodes()["rows"][0]
            assert ep["ended_at"] == 110.0 and ep["end_kind"] is None
            detail = h2.episode(ep["latest_episode_id"])
            assert detail["invalid_at"] == 110.0 and detail["ended_at"] == 110.0
            assert detail["end_kind"] is None and detail["end_cause"] is None
            latest = detail["latest"]
            assert latest["state"] == "interrupted" and latest["invalid_at"] == 110.0
            assert "end_kind" not in latest and "end_cause" not in latest and "cause" not in latest
            assert latest["reason"]
        finally:
            h2.close()


def test_end_kind_interrupted_wins_over_leftovers() -> None:
    assert _end_kind({"state": "interrupted", "end_kind": "expired",
                      "end_cause": "quote_stale", "cause": "quote_stale"}) == (None, None)
    assert _end_kind({"state": "interrupted", "cause": "native_unavailable"}) == (None, None)
    assert _end_kind({"state": "invalid", "end_kind": "expired",
                      "end_cause": "quote_stale"}) == ("expired", "quote_stale")
    assert _end_kind({"state": "active", "end_kind": "expired"}) == (None, None)


def run() -> None:
    test_scanner_busy_commit_then_forced_close_keeps_batch()
    test_successful_commit_does_not_leave_next_write_in_autocommit()
    test_inspector_interrupted_body_replays_before_next_writer()
    test_interrupt_after_begin_rolls_back_only_own_transaction()
    test_transaction_rolls_back_non_sqlite_and_retry_works()
    test_second_thread_cannot_enter_during_rollback_gap()
    test_clear_rolls_back_on_non_sqlite()
    test_transaction_helper_nesting_and_deferred()
    test_interrupted_projection_canonical_and_group_key_reused()
    test_end_kind_interrupted_wins_over_leftovers()
    print("inspector history_atomic: OK")


if __name__ == "__main__":
    run()
