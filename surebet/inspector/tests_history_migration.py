"""Regresie #4/#5: migračná backfill kompletnosť (transitions end_kind/end_cause/
publication_verified, interrupted identity/publication), marker-gated vynechanie
BEGIN IMMEDIATE na aktuálnej DB, súbežný ALTER z pre-migračnej schémy, zatvorenie
spojenia pri zlyhanom inite, oprava archívneho best=-1e9 z dôkazov a reconcile
divergentných opps riadkov z a59e858 na kanonickú epizódu."""
from __future__ import annotations

import gc
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import arb_history as _arb_history_mod
from .arb_history import ArbHistory, _fingerprint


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


def _blob(rec) -> bytes:
    return zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str).encode())


def _pre_migration_db(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL, data TEXT NOT NULL);
    CREATE TABLE opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, last REAL NOT NULL,
     ended REAL, state TEXT NOT NULL, profile TEXT, profile_version INTEGER, profile_digest TEXT,
     config_revision INTEGER, input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
     diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
     PRIMARY KEY (lane, run, key, since));
    CREATE TABLE episodes (id INTEGER PRIMARY KEY AUTOINCREMENT, producer TEXT NOT NULL, lane TEXT NOT NULL,
     run TEXT NOT NULL, group_key TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, started REAL NOT NULL,
     last REAL NOT NULL, ended REAL, state TEXT NOT NULL, origin TEXT NOT NULL,
     seen_count INTEGER NOT NULL DEFAULT 1, first_profit REAL, profit REAL, best REAL, reason TEXT,
     invalid_at REAL, sport TEXT, live INTEGER, books TEXT, search TEXT,
     first_data BLOB NOT NULL, latest_data BLOB NOT NULL,
     UNIQUE (producer, lane, run, key, since));
    CREATE TABLE transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, episode_id INTEGER NOT NULL,
     producer TEXT, lane TEXT, group_key TEXT, key TEXT, at REAL NOT NULL, kind TEXT NOT NULL, state TEXT,
     profit REAL, reason TEXT, censored INTEGER NOT NULL DEFAULT 0, verified INTEGER NOT NULL DEFAULT 0,
     provisional INTEGER NOT NULL DEFAULT 0, reval_status TEXT, reval_profit REAL, reval_at REAL, data BLOB NOT NULL);
    CREATE TABLE history_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE history_replays (batch_id TEXT PRIMARY KEY, applied_at REAL NOT NULL);
    """)
    con.commit(); con.close()


_LOOKUPS = {"episodes_key_producer_lane", "episodes_lane_group_producer"}


def _lookups(con):
    return {r[1] for r in con.execute("PRAGMA index_list(episodes)")} & _LOOKUPS


def test_existing_archive_never_builds_optional_indexes_on_open() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        with closing(ArbHistory(path, defer_recovery=True)) as h:
            h.write([("A", "run1", _rec(), META)])
            for name in _LOOKUPS:
                h._con.execute(f"DROP INDEX {name}")
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            for missing in (2, 1):
                other.execute("BEGIN IMMEDIATE")
                try:
                    for producer in ("scanner", "inspector"):
                        with closing(ArbHistory(path, producer=producer, timeout=0.1, defer_recovery=True)) as h:
                            assert h._con.execute("PRAGMA busy_timeout").fetchone() == (100,)
                            assert len(_lookups(h._con)) == 2 - missing
                            assert h._con.execute("SELECT COUNT(*) FROM episodes").fetchone() == (1,)
                finally:
                    other.execute("ROLLBACK")
                with closing(ArbHistory(path, min_free_mb=10**12, defer_recovery=True)) as h:
                    assert len(_lookups(h._con)) == 2 - missing
                if missing == 2:
                    other.execute("CREATE INDEX episodes_key_producer_lane ON episodes(key, producer, lane)")


def test_new_archive_indexes_require_empty_schema_and_room() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        with closing(ArbHistory(path, min_free_mb=10**12)) as h:
            assert not _lookups(h._con)
        with closing(ArbHistory(path)) as h:
            assert not _lookups(h._con)  # empty episodes table is still an existing archive
        legacy = path + ".legacy"
        _pre_migration_db(legacy)
        with closing(ArbHistory(legacy)) as h:
            assert not _lookups(h._con)


def test_concurrent_new_archive_gets_both_lookup_indexes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        barrier = threading.Barrier(2)

        def open_archive(producer):
            barrier.wait(10)
            with closing(ArbHistory(path, producer=producer, defer_recovery=True)) as h:
                assert _lookups(h._con) == _LOOKUPS

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(open_archive, ("inspector", "scanner")))
        with closing(sqlite3.connect(path)) as con:
            assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert _lookups(con) == _LOOKUPS


class TestLookupMaintenance(unittest.TestCase):
    def setUp(self):
        from .history_indexes import maintain
        self.maintain = maintain
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(_db(tmp.name))
        with closing(ArbHistory(str(self.path))) as h:
            h.write([("A", "run1", _rec(key=f"ver:{i}"), META) for i in range(100)])
            for name in _LOOKUPS:
                h._con.execute(f"DROP INDEX {name}")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)

    def test_prototype_is_rejected_before_any_index_creation(self):
        self.db.execute("CREATE INDEX EPISODES_GROUP_PRODUCER_LANE ON episodes(group_key, producer, lane)")
        real_connect, ddl = sqlite3.connect, []

        def traced(*args, **kwargs):
            con = real_connect(*args, **kwargs)
            con.set_trace_callback(lambda s: ddl.append(s) if s.upper().startswith(("CREATE ", "DROP ")) else None)
            return con

        for extra in ("", "CREATE INDEX episodes_key_producer_lane ON episodes(key, producer, lane)",
                      "CREATE INDEX episodes_lane_group_producer ON episodes(lane, group_key, producer)",
                      "DROP INDEX episodes_key_producer_lane"):
            if extra:
                self.db.execute(extra)
            self.db.execute("ANALYZE")
            before = list(self.db.iterdump())
            version = self.db.execute("PRAGMA schema_version").fetchone()
            with closing(ArbHistory(str(self.path), defer_recovery=True)) as h:
                self.assertEqual(h._con.execute("SELECT COUNT(*) FROM episodes").fetchone(), (100,))
            for apply in (False, True):
                with self.subTest(extra=extra, apply=apply):
                    with patch.object(sqlite3, "connect", traced), self.assertRaisesRegex(
                            ValueError, "episodes_group_producer_lane"):
                        self.maintain(self.path, apply=apply)
                    self.assertFalse(ddl)
                    self.assertEqual(self.db.execute("PRAGMA schema_version").fetchone(), version)
                    self.assertEqual(list(self.db.iterdump()), before)

    def test_renamed_prototype_still_conflicts(self):
        self.db.execute("CREATE INDEX other_name ON episodes(group_key, producer, lane)")
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.maintain(self.path, apply=True)
        self.assertEqual(list(self.db.iterdump()), before)

    def test_recent_groups_keep_all_lanes_states_and_time_boundary(self):
        self.db.execute("UPDATE episodes SET last=100")
        self.db.executemany(
            "UPDATE episodes SET producer=?, lane=?, state=?, group_key=?, last=? WHERE id=?",
            [("inspector", "A", "active", "group", 700, 1),
             ("inspector", "B", "invalid", "group", 700, 2),
             ("inspector", "B", "interrupted", "Group", 701, 3),
             ("inspector", "A", "invalid", "old", 699.999, 4),
             ("scanner", "scanner", "active", "elsewhere", 701, 5)])

        def check():
            with closing(ArbHistory(str(self.path), defer_recovery=True)) as h:
                self.assertEqual(h.recent_groups("inspector", since_last=700), {"group", "Group"})
                self.assertEqual(h.recent_groups("inspector", since_last=700.001), {"Group"})
                self.assertEqual(h.recent_groups("scanner", since_last=700), {"elsewhere"})

        check()
        self.db.execute("ANALYZE")
        check()
        self.maintain(self.path, apply=True)
        check()  # old statistics, newly installed indexes
        self.db.execute("ANALYZE")
        check()

    def test_check_partial_and_repeat_preserve_data_and_existing_indexes(self):
        rows = self.db.execute("SELECT * FROM episodes ORDER BY id").fetchall()
        self.assertEqual(set(self.maintain(self.path)), _LOOKUPS)
        self.assertFalse(_lookups(self.db))
        self.assertEqual(set(self.maintain(self.path, apply=True)), _LOOKUPS)
        for name in _LOOKUPS:
            self.db.execute(f"DROP INDEX {name}")
            self.assertEqual(self.maintain(self.path, apply=True), [name])
        version = self.db.execute("PRAGMA schema_version").fetchone()
        self.assertEqual(self.maintain(self.path, apply=True), [])
        self.assertEqual(self.db.execute("PRAGMA schema_version").fetchone(), version)
        self.assertEqual(self.db.execute("SELECT * FROM episodes ORDER BY id").fetchall(), rows)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_missing_file_foreign_db_wrong_definitions(self):
        other = self.path.with_suffix(".other")
        with self.assertRaises((OSError, sqlite3.Error)):
            self.maintain(other, apply=True)
        self.assertFalse(other.exists())
        with closing(sqlite3.connect(other)) as con:
            con.execute("CREATE TABLE episodes (key, producer, lane, group_key)")
        with self.assertRaises(ValueError):
            self.maintain(other, apply=True)
        for spec in ("opps(key, lane)", "episodes(key, producer, lane)",
                     "episodes(lane, group_key DESC, producer)", "episodes(lane, group_key COLLATE NOCASE, producer)",
                     "episodes(lane, group_key, producer) WHERE state='active'"):
            self.db.execute(f"CREATE INDEX EPISODES_LANE_GROUP_PRODUCER ON {spec}")
            with self.assertRaises(ValueError):
                self.maintain(self.path, apply=True)
            names = self.db.execute("SELECT name FROM sqlite_master WHERE name COLLATE NOCASE"
                                    " IN ('episodes_lane_group_producer', 'episodes_key_producer_lane')")
            self.assertEqual(names.fetchall(), [("EPISODES_LANE_GROUP_PRODUCER",)])
            self.db.execute("DROP INDEX EPISODES_LANE_GROUP_PRODUCER")
        self.db.execute("CREATE UNIQUE INDEX episodes_key_producer_lane ON episodes(key, producer, lane)")
        with self.assertRaises(ValueError):
            self.maintain(self.path, apply=True)
        self.assertEqual(_lookups(self.db), {"episodes_key_producer_lane"})

    def test_require_complete_apply_flag_and_report_space_error(self):
        from .history_indexes import main
        command = ["history_indexes", str(self.path)]
        with patch("sys.argv", command + ["--apply"]), redirect_stderr(io.StringIO()), \
                redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as err:
            main()
        self.assertEqual(err.exception.code, 2)
        with patch("sys.argv", command + ["--min-free-mb", str(10**12)]), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(), 1)
        self.assertIn("Nedostatok miesta", err.getvalue())
        self.assertNotIn(str(self.path), err.getvalue())
        self.assertFalse(_lookups(self.db))

    def test_room_lost_before_commit_keeps_only_preexisting_index(self):
        self.db.execute("CREATE INDEX episodes_key_producer_lane ON episodes(key, producer, lane)")
        before = list(self.db.iterdump())
        with patch.dict(os.environ, {"SQLITE_TMPDIR": str(self.path.parent.resolve())}), \
                patch("shutil.disk_usage", side_effect=[SimpleNamespace(free=10**14), SimpleNamespace(free=0)]), \
                self.assertRaises(OSError):
            self.maintain(self.path, apply=True)
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(self.maintain(self.path, apply=True), ["episodes_lane_group_producer"])

    def test_locked_or_no_room(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.OperationalError) as err:
            self.maintain(self.path, apply=True)
        self.assertEqual(err.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
        self.db.execute("ROLLBACK")
        with self.assertRaises(OSError):
            self.maintain(self.path, apply=True, min_free_mb=10**12)
        with patch("shutil.disk_usage", side_effect=OSError("unavailable")), self.assertRaises(OSError):
            self.maintain(self.path, apply=True)
        # There's enough room for the reserve itself, but not the index build.
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=8192 * 1024**2)), self.assertRaises(OSError):
            self.maintain(self.path, apply=True, min_free_mb=8192)
        self.assertFalse(_lookups(self.db))

    def test_second_index_full_rolls_back_first(self):
        # Calibrate on a copy: the first tree fits, the second has no free pages.
        self.db.execute("VACUUM")  # reclaim the pages freed by the two fixture DROPs
        with closing(sqlite3.connect(":memory:")) as probe:
            self.db.backup(probe)
            probe.execute("CREATE INDEX first_lookup ON episodes(key, producer, lane)")
            pages = probe.execute("PRAGMA page_count").fetchone()[0]
        before = list(self.db.iterdump())
        real_connect, started = sqlite3.connect, []

        def capped(*args, **kwargs):
            con = real_connect(*args, **kwargs)
            con.execute(f"PRAGMA max_page_count={pages}")
            con.set_trace_callback(lambda s: started.append(s) if s.startswith("CREATE INDEX") else None)
            return con

        with patch.object(sqlite3, "connect", capped), self.assertRaises(sqlite3.OperationalError) as err:
            self.maintain(self.path, apply=True)
        self.assertEqual(err.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(len(started), 2)
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertEqual(set(self.maintain(self.path, apply=True)), _LOOKUPS)


def test_concurrent_alter_from_premigration_schema() -> None:
    """Dve inštancie súčasne otvoria skutočnú pre-migračnú DB: ALTER race sa toleruje, migrácia raz."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        _pre_migration_db(path)
        errors: list[BaseException] = []
        opened: list[ArbHistory] = []
        barrier = threading.Barrier(2)

        def worker(key: str) -> None:
            try:
                barrier.wait(10)
                h = ArbHistory(path, clock=_Clock(), producer="inspector", timeout=15.0, defer_recovery=True)
                opened.append(h)
                h.write([("A", "run1", _rec(key=key), META)])
            except BaseException as e:                # noqa: BLE001 - test zbiera chyby z threadu
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(f"ver:c{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not errors, errors
        assert len(opened) == 2
        con = opened[0]._con
        assert con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 2
        assert {"backfill_v1", "backfill_v2"} <= {r[0] for r in con.execute("SELECT key FROM history_meta")}
        for h in opened:
            h.close()


def test_current_db_opens_under_writer_lock_and_pending_still_raises() -> None:
    """Aktuálna DB (marker nastavený, bez NULL diery): open pod BEGIN IMMEDIATE iného spojenia
    nesmie zlyhať — backfill sa vynechá. S pending NULL dierou musí migrácia zlyhať (nie ticho)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(), META)])
        h.close()
        holder = sqlite3.connect(path, timeout=5)
        # Test overuje fail-closed správanie pod cudzím lockom; 5 s produkčný init
        # timeout len zdržuje test (timeout=0.3 volajúceho je inak zdvihnutý na 5 s).
        with patch.object(_arb_history_mod, "_INIT_MIN_TIMEOUT", 0.3):
            holder.execute("BEGIN IMMEDIATE")
            try:
                d = ArbHistory(path, clock=_Clock(), timeout=0.3, defer_recovery=True)   # nesmie raise
                try:
                    d.write([("A", "run1", _rec(last=110.0), META)])
                    raise AssertionError("zápis pod cudzím lockom mal zlyhať")
                except sqlite3.OperationalError:
                    pass
                d.close()
            finally:
                holder.execute("ROLLBACK")
            # pending: diera + chýbajúci marker (skutočný upgrade) — init musí skúsiť migráciu a pod lockom padnúť
            con = sqlite3.connect(path)
            con.execute("UPDATE episodes SET identity_verified = NULL")
            con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")
            con.commit(); con.close()
            holder.execute("BEGIN IMMEDIATE")
            try:
                try:
                    ArbHistory(path, clock=_Clock(), timeout=0.3, defer_recovery=True)
                    raise AssertionError("pending migrácia pod lockom mala zlyhať")
                except sqlite3.OperationalError:
                    pass
            finally:
                holder.execute("ROLLBACK")
                holder.close()
        h2 = ArbHistory(path, clock=_Clock(), timeout=5.0, defer_recovery=True)
        assert h2.episodes()["rows"][0]["episodes"][0]["identity_verified"] is True
        h2.close()


def test_interrupted_episode_identity_and_publication_backfill() -> None:
    """Interrupted epizóda: identity/publication sa doplnia z latest snapshotu (aj keď chýba signál)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(publication_verified=True), META)])
        h.write([("A", "run1", _rec(key="ver:k2", since=200.0, last=200.0), META)])  # bez pub signálu
        h.close()
        h2 = ArbHistory(path, clock=_Clock())          # -> interrupted
        assert h2.episodes()["rows"][0]["state"] == "interrupted"
        con = h2._con
        con.execute("UPDATE episodes SET identity_verified = NULL, publication_verified = NULL")
        con.execute("UPDATE transitions SET identity_verified = NULL, publication_verified = NULL")
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade
        h2.close()
        h3 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        eps = {e["key"]: e for g in h3.episodes()["rows"] for e in g["episodes"]}
        assert eps["ver:k1"]["identity_verified"] is True and eps["ver:k1"]["publication_verified"] is True
        assert eps["ver:k2"]["identity_verified"] is True and eps["ver:k2"]["publication_verified"] is None
        t1 = eps["ver:k1"]["transitions"][-1]
        assert t1["identity_verified"] is True and t1["publication_verified"] is True
        h3.close()


def test_dropped_columns_db_backfills_transitions_and_best_sentinel() -> None:
    """Simulovaný downgrade dropnutím stĺpcov (marker ostáva): reopen doplní transitions
    end_kind/end_cause/publication + identity, epizódy publication, a opraví best=-1e9 z dôkazov."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        rec = _rec(state="invalid", end_kind="expired", end_cause="quote_stale", publication_verified=True)
        h.write([("A", "run1", _rec(), META)])
        h.write([("A", "run1", _rec(last=110.0, state="invalid", end_kind="expired",
                                    end_cause="quote_stale", publication_verified=True), META)])
        h.close()
        con = sqlite3.connect(path)
        for stmt in ("ALTER TABLE episodes DROP COLUMN publication_verified",
                     "ALTER TABLE transitions DROP COLUMN publication_verified",
                     "ALTER TABLE transitions DROP COLUMN end_kind",
                     "ALTER TABLE transitions DROP COLUMN end_cause",
                     "ALTER TABLE transitions DROP COLUMN fingerprint",
                     "UPDATE episodes SET best = -1e9",
                     "UPDATE transitions SET identity_verified = NULL",
                     "DELETE FROM history_meta WHERE key = 'backfill_v1'"):
            con.execute(stmt)
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock())
        ep = h2.episodes()["rows"][0]["episodes"][0]
        assert ep["best_profit"] == 4.0 and ep["publication_verified"] is True   # sentinel opravený z blobov
        t = ep["transitions"][-1]
        assert t["end_kind"] == "expired" and t["end_cause"] == "quote_stale"
        assert h2._con.execute(
            "SELECT fingerprint IS NOT NULL FROM transitions ORDER BY at DESC LIMIT 1").fetchone()[0] == 1
        h2.close()

def test_undecodable_blobs_leave_fingerprint_null_and_preserve_summaries() -> None:
    """Oba bloby nede kódovateľné: fingerprint ostáva NULL (nie vymyslený odtlačok prázdneho
    rec), existujúce summaries sa neprepíšu (COALESCE), summary z prázdneho dekódu ostáva prázdny
    objekt a best bez dôkazu ide na NULL (nie -1e9)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(state="invalid", end_kind="expired"), META)])
        h.close()
        con = sqlite3.connect(path)
        sentinel = _blob({"event": {"home": "SENT"}, "legs": [], "market": None, "label": None, "live": False})
        con.execute("UPDATE episodes SET first_data = ?, latest_data = ?, first_summary = ?,"
                    " latest_summary = NULL, fingerprint = NULL, end_kind = NULL, best = -1e9",
                    (b"not-zlib-ab", b"not-zlib-cd", sentinel))
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade: marker chýba
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        row = h2._con.execute("SELECT fingerprint, first_summary, latest_summary, best FROM episodes").fetchone()
        assert row[0] is None                                     # nikdy vymyslený odtlačok
        assert json.loads(zlib.decompress(row[1]))["event"]["home"] == "SENT"   # COALESCE zachoval
        assert json.loads(zlib.decompress(row[2]))["event"]["home"] is None     # prázdny summary z {}
        assert row[3] == 4.0                                    # best z transitions.profit dôkazu
        h2.close()


def test_failed_init_closes_connection() -> None:
    """Init, ktorý padne po connecte (pending migrácia pod lockom), zatvorí svoje spojenie."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(), META)])
        h.close()
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET identity_verified = NULL")
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade: marker chýba
        con.commit(); con.close()
        holder = sqlite3.connect(path, timeout=5)
        holder.execute("BEGIN IMMEDIATE")
        real_connect = sqlite3.connect
        made: list[sqlite3.Connection] = []

        def tracking(*args, **kwargs):
            c = real_connect(*args, **kwargs)
            made.append(c)
            return c

        sqlite3.connect = tracking
        try:
            with patch.object(_arb_history_mod, "_INIT_MIN_TIMEOUT", 0.3):
                try:
                    ArbHistory(path, clock=_Clock(), timeout=0.3, defer_recovery=True)
                    raise AssertionError("init pod lockom s pending migráciou mal zlyhať")
                except sqlite3.OperationalError:
                    pass
        finally:
            sqlite3.connect = real_connect
            holder.execute("ROLLBACK")
            holder.close()
        gc.collect()
        assert made, "init mal otvoriť spojenie"
        for c in made:
            try:
                c.execute("SELECT 1")
                raise AssertionError("spojenie zo zlyhaného initu ostalo otvorené")
            except sqlite3.ProgrammingError:
                pass
        h2 = ArbHistory(path, clock=_Clock(), timeout=5.0, defer_recovery=True)   # retry funguje
        h2.close()


def _insert_opps(con, key, since, last, profit, best, state, rec) -> None:
    con.execute(
        "INSERT INTO opps (lane, run, key, since, last, ended, state, verified, diagnostic,"
        " profit, best, reason, data) VALUES ('A','r1',?,?,?,NULL,?,1,0,?,?,NULL,?)",
        (key, since, last, state, profit, best, _blob(rec)))

def _insert_episode(con, key, since, last, profit, best, state, first, latest, *, ended=None,
                    reason=None, identity_verified=1, fingerprint="fp") -> int:
    con.execute(
        "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
        "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data,"
        "fingerprint,identity_verified) VALUES ('inspector','A','r1','g1',?,?,?, ?,?,?,'live',1,?,?,?,NULL,"
        "'soccer',0,'|FortunaSK|','alfa be',?,?,?,?,?)",
        (key, since, since, last, ended, state, profit, profit, best, reason, _blob(first), _blob(latest),
         fingerprint, identity_verified))
    return con.execute("SELECT id FROM episodes WHERE key = ? AND since = ?", (key, since)).fetchone()[0]


def test_reconcile_preserves_other_episodes_opps_rows_and_provenance() -> None:
    """Boundary (`ep2.since == ep1.last`) aj nested epizóda majú vlastné opps riadky: reconcile
    ep1 nesmie tie riadky zmazať ani z nich krvácat diagnostic do ep1; ich provenance ostáva."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        con = h._con
        rec1 = _rec(key="ver:k1", since=100.0, last=130.0, profit=6.0)
        rec2 = _rec(key="ver:k1", since=130.0, last=135.0, profit=8.0)
        rec_old = _rec(key="ver:k2", since=100.0, last=190.0, profit=9.0)
        rec_nested = _rec(key="ver:k2", since=120.0, last=140.0, profit=3.0)
        ep1 = _insert_episode(con, "ver:k1", 100.0, 130.0, 6.0, 6.0, "active", rec1, rec1)
        ep2 = _insert_episode(con, "ver:k1", 130.0, 135.0, 8.0, 8.0, "active", rec2, rec2)
        ep_old = _insert_episode(con, "ver:k2", 100.0, 190.0, 9.0, 9.0, "active", rec_old, rec_old)
        ep_nested = _insert_episode(con, "ver:k2", 120.0, 140.0, 3.0, 3.0, "active", rec_nested, rec_nested)
        for since, last, profit, diag in ((100.0, 130.0, 6.0, 0), (130.0, 135.0, 8.0, 1)):
            rec = _rec(key="ver:k1", since=since, last=last, profit=profit)
            con.execute(
                "INSERT INTO opps (lane,run,key,since,last,ended,state,profile,profile_version,profile_digest,"
                "config_revision,input_seq,input_digest,verified,diagnostic,profit,best,reason,data)"
                " VALUES ('A','r1','ver:k1',?,?,NULL,'active','P',1,'d',7,42,'in',1,?,?,?,NULL,?)",
                (since, last, diag, profit, profit, _blob(rec)))
        for since, last, profit, diag in ((100.0, 190.0, 9.0, 0), (120.0, 140.0, 3.0, 1)):
            rec = _rec(key="ver:k2", since=since, last=last, profit=profit)
            con.execute(
                "INSERT INTO opps (lane,run,key,since,last,ended,state,profile,profile_version,profile_digest,"
                "config_revision,input_seq,input_digest,verified,diagnostic,profit,best,reason,data)"
                " VALUES ('A','r1','ver:k2',?,?,NULL,'active','P',1,'d',7,42,'in',1,?,?,?,NULL,?)",
                (since, last, diag, profit, profit, _blob(rec)))
        con.execute("DELETE FROM history_meta WHERE key LIKE 'backfill%'")
        h.close()
        d = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        k1 = d._con.execute(
            "SELECT since,last,profit,best,diagnostic,profile,input_seq FROM opps WHERE key='ver:k1' ORDER BY since").fetchall()
        assert k1 == [(100.0, 130.0, 6.0, 6.0, 0, "P", 42), (130.0, 135.0, 8.0, 8.0, 1, "P", 42)], k1
        k2 = d._con.execute(
            "SELECT since,last,profit,best,diagnostic,profile,input_seq FROM opps WHERE key='ver:k2' ORDER BY since").fetchall()
        assert k2 == [(100.0, 190.0, 9.0, 9.0, 0, "P", 42), (120.0, 140.0, 3.0, 3.0, 1, "P", 42)], k2
        d.close()


def test_reconcile_preserves_valid_opps_evidence_when_latest_undecodable() -> None:
    """Nedekódovateľný episodes.latest_data pri platnom opps riadku: verified ani data sa
    neprepíšu (provenance ostáva), epizódny identity ostáva NULL."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        con = h._con
        first = _rec(since=100.0, last=100.0, profit=4.0)
        valid = _rec(since=100.0, last=130.0, profit=6.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data,"
            "fingerprint,identity_verified) VALUES ('inspector','A','r1','g1','ver:k1',100,100,130,NULL,'active','live',"
            "1,4,6,6,NULL,NULL,'soccer',0,'|FortunaSK|','alfa be',?,?,'keep-fp',NULL)", (_blob(first), b"not-zlib"))
        con.execute(
            "INSERT INTO opps (lane,run,key,since,last,ended,state,profile,profile_version,profile_digest,"
            "config_revision,input_seq,input_digest,verified,diagnostic,profit,best,reason,data)"
            " VALUES ('A','r1','ver:k1',100,130,NULL,'active','Prof',2,'dig',9,77,'inp',1,0,6,6,NULL,?)",
            (_blob(valid),))
        con.execute("DELETE FROM history_meta WHERE key LIKE 'backfill%'")
        h.close()
        d = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        row = d._con.execute(
            "SELECT verified, profile, profile_version, profile_digest, config_revision, input_seq,"
            " input_digest, data FROM opps WHERE key='ver:k1' AND since=100").fetchone()
        assert row[:7] == (1, "Prof", 2, "dig", 9, 77, "inp")
        assert json.loads(zlib.decompress(row[7]))["profit"] == 6.0
        assert d._con.execute("SELECT identity_verified, fingerprint FROM episodes").fetchone() == (None, "keep-fp")
        d.close()


def test_partial_migration_backfills_null_fingerprint_and_publication() -> None:
    """Čiastočná migrácia: summaries/identity/best sú populované, ale fingerprint a
    publication_verified sú NULL — bez markeru sa musia doplniť z snapshotov."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        rec = _rec(state="invalid", end_kind="expired", publication_verified=True)
        h.write([("A", "run1", rec, META)])
        h.close()
        fresh = _fingerprint(rec)
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET fingerprint = NULL, publication_verified = NULL")
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade: marker chýba
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h2._con.execute("SELECT fingerprint, publication_verified FROM episodes").fetchone() == (fresh, 1)
        h2.close()


def test_a59e858_divergent_opps_reconciled_to_canonical_episode() -> None:
    """a59e858 baseline: opps (105,120,5),(106,125,2) bez best_profit; epizóda (100,130,6,-1e9).
    Upgrade: obe projekcie = (100,130,6,6,active); out-of-window a legacy riadky ostávajú;
    reštart preruší kanonicky jedným prechodom."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        con = h._con
        first = _rec(since=100.0, last=110.0, profit=4.0); first.pop("best_profit")
        latest = _rec(since=100.0, last=130.0, profit=6.0); latest.pop("best_profit")
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('inspector','A','r1','g1','ver:k1',100,100,130,NULL,'active','live',4,4,6,-1e9,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first), _blob(latest)))
        eid = con.execute("SELECT id FROM episodes").fetchone()[0]
        con.execute(
            "INSERT INTO transitions (episode_id,producer,lane,group_key,key,at,kind,state,profit,data)"
            " VALUES (?,?,?,?,?,100,'appeared','active',4,?)", (eid, "inspector", "A", "g1", "ver:k1", _blob(first)))
        for since, last, profit in ((105.0, 120.0, 5.0), (106.0, 125.0, 2.0)):
            rec = _rec(since=since, last=last, profit=profit); rec.pop("best_profit")
            _insert_opps(con, "ver:k1", since, last, profit, None, "active", rec)
        early = _rec(key="ver:k1", since=90.0, last=95.0, profit=3.0); early.pop("best_profit")
        _insert_opps(con, "ver:k1", 90.0, 95.0, 3.0, -1e9, "active", early)      # mimo okna epizódy
        legacy = _rec(key="ver:legacy", since=50.0, last=60.0, profit=7.0, state="invalid"); legacy.pop("best_profit")
        _insert_opps(con, "ver:legacy", 50.0, 60.0, 7.0, -1e9, "invalid", legacy)
        con.execute("DELETE FROM history_meta WHERE key LIKE 'backfill%'")
        h.close()

        d = ArbHistory(path, clock=_Clock(), defer_recovery=True)    # upgrade rebuild
        rows = d._con.execute(
            "SELECT since, last, profit, best, state FROM opps WHERE key='ver:k1' ORDER BY since").fetchall()
        assert rows == [(90.0, 95.0, 3.0, 3.0, "active"), (100.0, 130.0, 6.0, 6.0, "active")], rows
        canon = d._con.execute(
            "SELECT data FROM opps WHERE key='ver:k1' AND since=100").fetchone()[0]
        latest_blob = d._con.execute("SELECT latest_data, best FROM episodes").fetchone()
        assert canon == latest_blob[0] and latest_blob[1] == 6.0               # sentinel opravený, projekcie zhodné
        assert d._con.execute("SELECT best, state FROM opps WHERE key='ver:legacy'").fetchone() == (7.0, "invalid")
        assert d._con.execute("SELECT COUNT(*) FROM transitions WHERE episode_id=?", (eid,)).fetchone()[0] == 1
        d.close()

        r = ArbHistory(path, clock=_Clock())                         # reštart: kanonické prerušenie
        ep = r.episodes()["rows"][0]["episodes"][0]
        assert ep["state"] == "interrupted" and ep["best_profit"] == 6.0 and ep["profit"] == 6.0
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "interrupted"]
        orow = r._con.execute(
            "SELECT last, state, ended, best FROM opps WHERE key='ver:k1' AND since=100").fetchone()
        assert orow == (130.0, "interrupted", 130.0, 6.0)
        assert json.loads(zlib.decompress(r._con.execute(
            "SELECT data FROM opps WHERE key='ver:k1' AND since=100").fetchone()[0]))["state"] == "interrupted"
        r.close()

def test_stale_nonnull_fingerprints_recalculated_from_snapshots() -> None:
    """a59e858 archív: non-NULL fingerprinty podľa starej schémy sa jednorazovo (bez markeru)
    prepočítajú z dekódovateľných snapshotov vrátane settlementu; nede kódovateľný snapshot
    existujúci fingerprint nesmie prepísať ani inventovať."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        rec = _rec(settlement="won", settlement_status="settled")
        h.write([("A", "run1", rec, META)])
        h.close()
        fresh = _fingerprint(rec)
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET fingerprint = 'stale-episode',"
                    " first_summary = NULL, latest_summary = NULL")
        con.execute("UPDATE transitions SET fingerprint = 'stale-transition'")
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade: marker chýba
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        row = h2._con.execute("SELECT fingerprint FROM episodes").fetchone()
        trow = h2._con.execute("SELECT fingerprint FROM transitions").fetchone()
        assert row == (fresh,) and '"settlement"' in fresh
        assert trow == (fresh,)
        h2.close()
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET fingerprint = 'keep-me', first_data = ?, latest_data = ?,"
                    " first_summary = NULL, latest_summary = NULL", (b"not-zlib-ab", b"not-zlib-cd"))
        con.execute("UPDATE transitions SET fingerprint = 'keep-transition', data = ?",
                    (b"not-zlib-cd",))
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")
        con.commit(); con.close()
        h3 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h3._con.execute("SELECT fingerprint FROM episodes").fetchone() == ("keep-me",)
        assert h3._con.execute("SELECT fingerprint FROM transitions").fetchone() == ("keep-transition",)
        h3.close()

def test_reconcile_preserves_divergent_evidence_when_no_safe_projection() -> None:
    """Bez bezpečnej kanonickej projekcie (nede kódovateľné latest_data, unsupported
    producent, alebo čitateľné kanonické data nepotvrdené latest) divergentný opps
    riadok ostáva nedotknutý bajt-za-bajtom, kanonický riadok sa neprepisuje,
    žiadny dôkaz sa nevymýšľa a default-open z neho nesmie vyrobiť fantomovú epizódu.
    Bezpečná (a59e858) epizóda v tej istej DB sa naďalej reconciliuje."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        con = h._con
        # k_bad: latest_data nede kódovateľné; divergentný riadok (105) je jediné čitateľné
        # svedectvo a kanonický riadok (100) nesie vlastné platné data — nič sa nesmie meniť.
        first_bad = _rec(key="ver:k_bad", since=100.0, last=110.0, profit=4.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data,"
            "fingerprint) VALUES ('inspector','A','r1','g1','ver:k_bad',100,100,130,NULL,'valid','live',4,4,6,-1e9,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?,'keep-fp-bad')", (_blob(first_bad), b"not-zlib-ab"))
        canon_bad = _rec(key="ver:k_bad", since=100.0, last=130.0, profit=6.0, state="invalid")
        _insert_opps(con, "ver:k_bad", 100.0, 130.0, 6.0, 6.0, "invalid", canon_bad)
        shifted_bad = _rec(key="ver:k_bad", since=105.0, last=120.0, profit=5.0, state="invalid")
        _insert_opps(con, "ver:k_bad", 105.0, 120.0, 5.0, 5.0, "invalid", shifted_bad)
        # k_unsup: unsupported producent + čitateľné latest — reconcile ho nesmie použiť na DELETE.
        first_unsup = _rec(key="ver:k_unsup", since=100.0, last=110.0, profit=4.0)
        latest_unsup = _rec(key="ver:k_unsup", since=100.0, last=130.0, profit=6.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('otherprod','A','r1','g1','ver:k_unsup',100,100,130,NULL,'valid','live',4,4,6,6,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first_unsup), _blob(latest_unsup)))
        shifted_unsup = _rec(key="ver:k_unsup", since=105.0, last=120.0, profit=5.0, state="invalid")
        _insert_opps(con, "ver:k_unsup", 105.0, 120.0, 5.0, 5.0, "invalid", shifted_unsup)
        # k_unread: čitateľné kanonické data, latest s cudzím active_since ich nepotvrdzuje.
        first_unread = _rec(key="ver:k_unread", since=100.0, last=110.0, profit=4.0)
        foreign = _rec(key="ver:k_unread", since=999.0, last=130.0, profit=9.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('inspector','A','r1','g1','ver:k_unread',100,100,130,NULL,'valid' ,'live',4,4,6,6,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first_unread), _blob(foreign)))
        canon_unread = _rec(key="ver:k_unread", since=100.0, last=130.0, profit=6.0)
        _insert_opps(con, "ver:k_unread", 100.0, 130.0, 6.0, 6.0, "valid", canon_unread)
        shifted_unread = _rec(key="ver:k_unread", since=106.0, last=125.0, profit=2.0)
        _insert_opps(con, "ver:k_unread", 106.0, 125.0, 2.0, 2.0, "valid", shifted_unread)
        # k_safe: bezpečná a59e858 epizóda — divergentné riadky sa majú vymazať, kanonika prepísať.
        first_safe = _rec(key="ver:k_safe", since=100.0, last=110.0, profit=4.0); first_safe.pop("best_profit")
        latest_safe = _rec(key="ver:k_safe", since=100.0, last=130.0, profit=6.0); latest_safe.pop("best_profit")
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('inspector','A','r1','g1','ver:k_safe',100,100,130,NULL,'valid','live',4,4,6,-1e9,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first_safe), _blob(latest_safe)))
        canon_safe = _rec(key="ver:k_safe", since=100.0, last=130.0, profit=6.0)
        _insert_opps(con, "ver:k_safe", 100.0, 130.0, 6.0, 6.0, "valid", canon_safe)
        shifted_safe = _rec(key="ver:k_safe", since=105.0, last=120.0, profit=5.0)
        _insert_opps(con, "ver:k_safe", 105.0, 120.0, 5.0, 5.0, "valid", shifted_safe)
        # Control: čiastočne prekrývajúci riadok (last > ep.last) je odlišný legacy
        # záznam — reconcile ho necháva a import z neho VYROBÍ epizódu (nie fantóm).
        partial = _rec(key="ver:k_bad", since=120.0, last=200.0, profit=7.0, state="invalid")
        _insert_opps(con, "ver:k_bad", 120.0, 200.0, 7.0, 7.0, "invalid", partial)
        # B1: producer/lane nesúlad — epizóda 'inspector'@lane scanner s čitateľným latest
        # nesmie zmazať jediný opps riadok @105 (cudzí dôkaz podľa lane->producent).
        first_x = _rec(key="ver:k_xlane", since=100.0, last=110.0, profit=4.0)
        latest_x = _rec(key="ver:k_xlane", since=100.0, last=130.0, profit=6.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('inspector','scanner','s1','g1','ver:k_xlane',100,100,130,NULL,'valid','live',4,4,6,6,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first_x), _blob(latest_x)))
        shifted_x = _rec(key="ver:k_xlane", since=105.0, last=120.0, profit=5.0, state="invalid")
        con.execute(
            "INSERT INTO opps (lane,run,key,since,last,ended,state,verified,diagnostic,profit,best,reason,data)"
            " VALUES ('scanner','s1','ver:k_xlane',105,120,NULL,'invalid',1,0,5,5,NULL,?)", (_blob(shifted_x),))
        # A1: kanonický riadok @ep.since cudzej epizódy (producer='otherprod', lane A):
        # identita have (derived inspector) nesedí a since<since bola false — bez fixu phantom.
        first_c = _rec(key="ver:k_canon", since=100.0, last=110.0, profit=4.0)
        latest_c = _rec(key="ver:k_canon", since=100.0, last=130.0, profit=6.0)
        con.execute(
            "INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
            "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
            " VALUES ('otherprod','A','r1','g1','ver:k_canon',100,100,130,NULL,'valid','live',4,4,6,6,NULL,NULL,"
            "'soccer',0,'|FortunaSK|','alfa be',?,?)", (_blob(first_c), _blob(latest_c)))
        canon_c = _rec(key="ver:k_canon", since=100.0, last=130.0, profit=6.0, state="invalid")
        _insert_opps(con, "ver:k_canon", 100.0, 130.0, 6.0, 6.0, "invalid", canon_c)
        orig = {}
        for k, s in (("ver:k_bad", 105.0), ("ver:k_bad", 100.0), ("ver:k_unsup", 105.0),
                     ("ver:k_unread", 100.0), ("ver:k_unread", 106.0), ("ver:k_safe", 100.0),
                     ("ver:k_bad", 120.0)):
            orig[(k, s)] = con.execute(
                "SELECT data, profit, best, state, last FROM opps WHERE key=? AND since=?", (k, s)).fetchone()
        orig[("ver:k_xlane", 105.0)] = con.execute(
            "SELECT data, profit, best, state, last FROM opps WHERE key=? AND since=? AND lane='scanner'",
            ("ver:k_xlane", 105.0)).fetchone()
        orig[("ver:k_canon", 100.0)] = con.execute(
            "SELECT data, profit, best, state, last FROM opps WHERE key=? AND since=?",
            ("ver:k_canon", 100.0)).fetchone()
        con.execute("DELETE FROM history_meta WHERE key LIKE 'backfill%'")
        con.execute("DELETE FROM history_meta WHERE key = 'legacy_imported'")
        h.close()

        d = ArbHistory(path, clock=_Clock(), defer_recovery=False)  # defaultný open: backfill + recovery/import
        for k, s in (("ver:k_bad", 105.0), ("ver:k_bad", 100.0), ("ver:k_unsup", 105.0),
                     ("ver:k_unread", 100.0), ("ver:k_unread", 106.0)):
            row = d._con.execute(
                "SELECT data, profit, best, state, last FROM opps WHERE key=? AND since=?", (k, s)).fetchone()
            assert row == orig[(k, s)], (k, s, row, orig[(k, s)])     # bajt-za-bajtom zachované
        # Bezpečná epizóda sa reconciliovala: shifted zmazaný, kanonika = latest projection.
        assert d._con.execute(
            "SELECT COUNT(*) FROM opps WHERE key='ver:k_safe' AND since=105").fetchone()[0] == 0
        safe_canon = d._con.execute(
            "SELECT data, profit, best, state, last FROM opps WHERE key='ver:k_safe' AND since=100").fetchone()
        assert safe_canon[1:] == (6.0, 6.0, "valid", 130.0), safe_canon
        assert json.loads(zlib.decompress(safe_canon[0]))["profit"] == 6.0
        # Z úzko vnorených zachovaných riadkov žiadna fantomová epizóda; čiastočne
        # prekrývajúci control riadok (120,200) epizódu VYROBÍ (odlišný legacy záznam).
        phantom = d._con.execute(
            "SELECT COUNT(*) FROM episodes WHERE origin='legacy_import' AND key IN"
            " ('ver:k_unsup','ver:k_unread','ver:k_safe','ver:k_canon')").fetchone()[0]
        assert phantom == 0, phantom
        # B1: jediný riadok cudzej dráhy ostáva bajt-za-bajtom; kanonika @100 nevznikla.
        xrow = d._con.execute(
            "SELECT data, profit, best, state, last FROM opps WHERE key='ver:k_xlane' AND since=105 AND lane='scanner'").fetchone()
        assert xrow == orig[("ver:k_xlane", 105.0)], xrow
        assert d._con.execute(
            "SELECT COUNT(*) FROM opps WHERE key='ver:k_xlane' AND since=100").fetchone()[0] == 0
        # A1: kanonický riadok cudzej epizódy bez phantomu; riadok nedotknutý.
        crow = d._con.execute(
            "SELECT data, profit, best, state, last FROM opps WHERE key='ver:k_canon' AND since=100").fetchone()
        assert crow == orig[("ver:k_canon", 100.0)], crow
        ctrl = d._con.execute(
            "SELECT since, last, profit, state FROM episodes WHERE origin='legacy_import'"
            " AND key='ver:k_bad'").fetchall()
        assert ctrl == [(120.0, 200.0, 7.0, "invalid")], ctrl
        total = d._con.execute(
            "SELECT COUNT(*) FROM episodes WHERE key IN ('ver:k_bad','ver:k_unsup','ver:k_unread','ver:k_safe','ver:k_xlane','ver:k_canon')").fetchone()[0]
        assert total == 7, total
        # Žiadny vymyslený dôkaz: nede kódovateľné latest ostáva ako bolo, fingerprint sa nevyrába.
        bad_ep = d._con.execute(
            "SELECT latest_data, fingerprint FROM episodes WHERE key='ver:k_bad'").fetchone()
        assert bad_ep[0] == b"not-zlib-ab" and bad_ep[1] == "keep-fp-bad", bad_ep
        d.close()

        r = ArbHistory(path, clock=_Clock(), defer_recovery=True)    # reopen: zachovanie je stabilné
        for k, s in (("ver:k_bad", 105.0), ("ver:k_bad", 100.0), ("ver:k_unsup", 105.0),
                     ("ver:k_unread", 100.0), ("ver:k_unread", 106.0)):
            row = r._con.execute(
                "SELECT data, profit, best, state, last FROM opps WHERE key=? AND since=?", (k, s)).fetchone()
            assert row == orig[(k, s)], (k, s, row)
        r.close()


def run() -> None:
    test_existing_archive_never_builds_optional_indexes_on_open()
    test_new_archive_indexes_require_empty_schema_and_room()
    test_concurrent_new_archive_gets_both_lookup_indexes()
    unittest.defaultTestLoader.loadTestsFromTestCase(TestLookupMaintenance).debug()
    test_concurrent_alter_from_premigration_schema()
    test_current_db_opens_under_writer_lock_and_pending_still_raises()
    test_interrupted_episode_identity_and_publication_backfill()
    test_dropped_columns_db_backfills_transitions_and_best_sentinel()
    test_undecodable_blobs_leave_fingerprint_null_and_preserve_summaries()
    test_failed_init_closes_connection()
    test_stale_nonnull_fingerprints_recalculated_from_snapshots()
    test_a59e858_divergent_opps_reconciled_to_canonical_episode()
    test_reconcile_preserves_other_episodes_opps_rows_and_provenance()
    test_reconcile_preserves_valid_opps_evidence_when_latest_undecodable()
    test_partial_migration_backfills_null_fingerprint_and_publication()
    test_reconcile_preserves_divergent_evidence_when_no_safe_projection()
    print("inspector history_migration: OK")


if __name__ == "__main__":
    run()
