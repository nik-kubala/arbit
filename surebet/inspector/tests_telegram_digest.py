"""Offline unittest suite pre Smart Telegram v2 Digest (`surebet/inspector/telegram_digest.py`).

100 % offline, čisto stdlib (spustiteľné na Python 3.11, 3.13, 3.14 aj 3.15 bez `requests`),
100 % mockovaný transport, nulové reálne Telegram volania, nulové tajomstvá.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import telegram_digest as td
from .redesign import bettracker_backup as bt_backup
from .redesign import bettracker_schema as bt_schema

TZ = ZoneInfo("Europe/Bratislava")
FAKE_SECRET = "s3cr3t-P@ssw0rd-DO-NOT-LEAK-987654321"
FAKE_TOKEN = "1" * 9 + ":" + "a" * 32


def _ts(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0, *, fold: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ, fold=fold).timestamp()


def _create_arb_history_db(path: Path, now_ts: float) -> None:
    """Vytvorí reálnu testovaciu `arb_history.sqlite3` s produkčnými, shadow B, LIVE aj mimo-oknovými riadkami."""
    con = sqlite3.connect(str(path))
    try:
        con.executescript(
            """
            CREATE TABLE episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                producer TEXT NOT NULL,
                lane TEXT NOT NULL,
                run TEXT NOT NULL,
                group_key TEXT NOT NULL,
                key TEXT NOT NULL,
                since REAL NOT NULL,
                started REAL NOT NULL,
                last REAL NOT NULL,
                ended REAL,
                state TEXT NOT NULL,
                origin TEXT NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                first_profit REAL,
                profit REAL,
                best REAL,
                reason TEXT,
                invalid_at REAL,
                sport TEXT,
                live INTEGER,
                books TEXT,
                search TEXT,
                first_data BLOB NOT NULL,
                latest_data BLOB NOT NULL,
                detected_at REAL,
                verified_at REAL,
                confirmed_at REAL,
                was_verified INTEGER DEFAULT 0
            );
            CREATE TABLE transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                episode_id INTEGER NOT NULL,
                at REAL NOT NULL,
                kind TEXT NOT NULL,
                reval_status TEXT,
                reval_profit REAL,
                data BLOB NOT NULL
            );
            """
        )
        rows = [
            # In-window production PREMATCH rows
            ("inspector", "A", "r1", "g1", "k1", now_ts - 3600, now_ts - 3600, now_ts - 3500, "invalid",
             2.80, 0, "|FortunaSK|TipsportSK|", now_ts - 3600, 1),
            ("inspector", "A", "r1", "g1", "k1b", now_ts - 3000, now_ts - 3000, now_ts - 2900, "invalid",
             2.40, 0, "|FortunaSK|TipsportSK|", now_ts - 3000, 1),
            ("scanner", "scanner", "r1", "g2", "k2", now_ts - 2400, now_ts - 2400, now_ts - 2300, "invalid",
             2.10, 0, "|NikeSK|Synottip|", now_ts - 2400, 0),
            ("inspector", "A", "r1", "g3", "k3", now_ts - 1800, now_ts - 1800, now_ts - 1700, "active",
             3.10, 0, "|FortunaSK|Tipos|", now_ts - 1800, 1),
            ("inspector", "A", "r1", "g4", "k4", now_ts - 1200, now_ts - 1200, now_ts - 1100, "invalid",
             1.60, 0, "|FortunaSK|MonacoBetSK|NikeSK|", now_ts - 1200, 0),
            # Excluded: shadow lane B
            ("inspector", "B", "r1", "gB", "kB", now_ts - 1500, now_ts - 1500, now_ts - 1400, "invalid",
             99.00, 0, "|FortunaSK|Stake|", now_ts - 1500, 1),
            # Excluded: LIVE
            ("inspector", "A", "r1", "gL", "kL", now_ts - 1400, now_ts - 1400, now_ts - 1300, "invalid",
             88.00, 1, "|FortunaSK|Stake|", now_ts - 1400, 1),
            # Excluded: outside window (older than 12h)
            ("inspector", "A", "r1", "gOld", "kOld", now_ts - 60000, now_ts - 60000, now_ts - 59900, "invalid",
             77.00, 0, "|Stake|Synottip|", now_ts - 60000, 1),
        ]
        for prod, lane, run, gk, key, since, started, last, st, prof, live, books, det, wv in rows:
            con.execute(
                "INSERT INTO episodes (producer, lane, run, group_key, key, since, started, last, state, "
                "origin, first_profit, profit, best, live, books, first_data, latest_data, detected_at, was_verified) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'live', ?, ?, ?, ?, ?, X'7B7D', X'7B7D', ?, ?)",
                (prod, lane, run, gk, key, since, started, last, st, prof, prof, prof, live, books, det, wv),
            )
        # Confirmed transitions for episodes 1, 2, 4 (plus an earlier non-confirmed transition for ep 1)
        con.executemany(
            "INSERT INTO transitions (episode_id, at, kind, reval_status, reval_profit, data) VALUES (?, ?, ?, ?, ?, X'7B7D')",
            [
                (1, now_ts - 3590, "revalidated", "refreshing", None),
                (1, now_ts - 3580, "revalidated", "confirmed", 2.50),
                (2, now_ts - 2990, "revalidated", "confirmed", 2.10),
                (4, now_ts - 1790, "revalidated", "confirmed", 2.90),
                (6, now_ts - 1490, "revalidated", "confirmed", 99.00),  # shadow B
            ],
        )
        con.commit()
    finally:
        con.close()


def _create_bettracker_v2_db(path: Path, now_ts: float) -> None:
    """Vytvorí reálnu BetTracker v2 databázu (s akceptovanými, vyhodnotenými, otvorenými aj stornovanými udalosťami)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    now_us = int(round(now_ts * 1_000_000))
    day_earlier_us = now_us - 2 * 3600 * 1_000_000
    yesterday_us = now_us - 30 * 3600 * 1_000_000
    bt_schema.migrate(None, path, now=yesterday_us)
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA foreign_keys = ON")
        digest = "a" * 64
        con.execute(
            "INSERT INTO accounts (id, book, alias, currency, scale, status, version, reconciled_us) "
            "VALUES ('acc_f', 'fortuna', ?, 'EUR', 2, 'active', 1, ?)",
            (f"LOGIN-{FAKE_SECRET}", yesterday_us),
        )
        con.execute(
            "INSERT INTO accounts (id, book, alias, currency, scale, status, version, reconciled_us) "
            "VALUES ('acc_n', 'nike', 'nike-main', 'EUR', 2, 'active', 1, ?)",
            (yesterday_us,),
        )
        con.execute(
            "INSERT INTO operations (id, origin, state, version, created_us, snapshot) "
            "VALUES ('op1', 'external', 'all_accepted', 1, ?, '{}')",
            (yesterday_us,),
        )
        for idx, (tid, acc, sub, res, acc_minor, acc_us) in enumerate([
            ("t_yest", "acc_f", "accepted", "won", 2000, yesterday_us),
            ("t1", "acc_f", "accepted", "won", 2500, day_earlier_us),
            ("t2", "acc_n", "accepted", "open", 2500, day_earlier_us + 10_000),
            ("t_rev", "acc_f", "accepted", "won", 9999, day_earlier_us + 20_000),
        ]):
            con.execute(
                "INSERT INTO tickets (id, op, ordinal, account, native, submission, result, "
                "external_id, accepted_us, accepted_minor, accepted_odds, version) "
                "VALUES (?, 'op1', ?, ?, '{}', ?, ?, ?, ?, ?, '2.05', 1)",
                (tid, idx, acc, sub, res, f"EXT-{tid}-{FAKE_SECRET}", acc_us, acc_minor),
            )
        for seq, (rid, eff_us, kind, acc, tid, data_obj, rev_of) in enumerate([
            ("cmd-1", yesterday_us, "accept", "acc_f", "t_yest", {"accepted_minor": 2000}, None),
            ("cmd-2", day_earlier_us, "accept", "acc_f", "t1", {"accepted_minor": 2500}, None),
            ("cmd-3", day_earlier_us + 10_000, "accept", "acc_n", "t2", {"accepted_minor": 2500}, None),
            ("cmd-4", day_earlier_us + 20_000, "accept", "acc_f", "t_rev", {"accepted_minor": 9999}, None),
            ("cmd-5", day_earlier_us + 30_000, "reversal", "acc_f", "t_rev", {}, 4),
        ], start=1):
            con.execute(
                "INSERT INTO commands (request_id, actor, digest, committed_us, reply) "
                "VALUES (?, 'owner', ?, ?, '{}')",
                (rid, digest, eff_us),
            )
            con.execute(
                "INSERT INTO events (seq, event_id, request_id, n, kind, actor, op, ticket, account, "
                "effective_us, recorded_us, evidence, data, reverses) "
                "VALUES (?, ?, ?, 0, ?, 'owner', 'op1', ?, ?, ?, ?, '{}', ?, ?)",
                (seq, f"ev-{seq}", rid, kind, tid, acc, eff_us, eff_us, json.dumps(data_obj), rev_of),
            )
        # Opening cash + entries (cash + held + open_cost + turnover + settled_cost + pnl)
        con.executemany(
            "INSERT INTO entries (seq, line, account, ticket, kind, cash, held, open_cost, turnover, settled_cost, pnl) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 0, "acc_f", None, "deposit", 10000, 0, 0, 0, 0, 0),
                (1, 1, "acc_f", "t_yest", "settle", 500, 0, 0, 2000, 2000, 500),
                (2, 0, "acc_f", "t1", "settle", 1420, 0, 0, 2500, 2500, 1420),
                (3, 0, "acc_n", None, "deposit", 10000, 0, 0, 0, 0, 0),
                (3, 1, "acc_n", "t2", "accept", -2500, 0, 2500, 2500, 0, 0),
                (4, 0, "acc_f", "t_rev", "settle", 9999, 0, 0, 9999, 9999, 9999),
                (5, 0, "acc_f", "t_rev", "reversal", -9999, 0, 0, -9999, -9999, -9999),
            ],
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA journal_mode = DELETE")
    finally:
        con.close()
    os.chmod(path, 0o600)


def _sample_ops_7_of_7(*, broken_pipe: int | None = 0, degraded_tipos: bool = False) -> dict:
    books = {
        "fortuna": ("FortunaSK", 9420, 310),
        "monacobet": ("MonacoBetSK", 2110, 95),
        "nike": ("NikeSK", 8850, 260),
        "stake": ("Stake", 5640, 175),
        "synottip": ("Synottip", 4320, 140),
        "tipos": ("Tipos", 6190, 150),
        "tipsport": ("TipsportSK", 5650, 110),
    }
    bookmaker_states = {}
    modes = {}
    for key, (bk, sels, fix) in books.items():
        if degraded_tipos and key == "tipos":
            bookmaker_states[key] = {"bookmaker": bk, "enabled": True, "state": "blocked", "access_state": "access_stop"}
            modes[f"{bk}/prematch"] = {
                "bookmaker": bk, "source": "prematch", "usable": False, "available": False,
                "ingesting": False, "selections": 0, "markets": 0, "fixtures": 0,
            }
        else:
            bookmaker_states[key] = {"bookmaker": bk, "enabled": True, "state": "healthy", "access_state": None}
            modes[f"{bk}/prematch"] = {
                "bookmaker": bk, "source": "prematch", "usable": True, "available": True,
                "ingesting": True, "selections": sels, "markets": sels // 3, "fixtures": fix,
            }
            # Duplicitný menší zdroj nesmie zdvojnásobiť počty kurzov (berie sa max)
            modes[f"{bk}/prematch-cdp"] = {
                "bookmaker": bk, "source": "prematch-cdp", "usable": True, "available": True,
                "ingesting": True, "selections": sels // 4, "markets": sels // 12, "fixtures": fix // 2,
            }
    # Vypnuté zdroje sa nesmú započítať do menovateľa 7/7
    bookmaker_states["chance"] = {"bookmaker": "ChanceSK", "enabled": False, "state": "disabled", "access_state": "denied"}
    bookmaker_states["bet365"] = {"bookmaker": "Bet365", "enabled": False, "state": "disabled", "access_state": None}

    gw_summary: dict = {"schema": "surebet-collector-status/1", "role": "cdp-gateway", "sites": {}}
    if broken_pipe is not None:
        gw_summary["broken_pipe"] = broken_pipe
    return {
        "bookmaker_states": bookmaker_states,
        "modes": modes,
        "ops": [{"name": "gateway", "reachable": True, "summary": gw_summary}],
        "host": {
            "configured": True,
            "host": {
                "units": {
                    "surebet-server-gateway.service": {
                        "active": "active", "sub": "running", "restarts": 0, "memory_mb": 420.0,
                    }
                },
                "memory": {
                    "processes": [
                        {"unit": "surebet-server-gateway.service", "pid": 1001, "name": "python3", "rss_mb": 412.5, "pss_mb": 390.0},
                    ]
                },
                "alerts": [],
            },
        },
        "quality": {"resources": {"units": []}},
    }


class _FakeHub:
    def __init__(self, ops: dict) -> None:
        self._ops = ops
        self.ops_calls = 0

    def ops_view(self, now=None) -> dict:
        self.ops_calls += 1
        return self._ops


class _FakeArb:
    def __init__(self, history_path: Path | None) -> None:
        self.history = type("_H", (), {"path": str(history_path) if history_path else None})()
        self.state_calls = 0

    def state(self):
        self.state_calls += 1
        raise AssertionError("Digest nesmie nikdy volať arb.state()!")


class TestConfigValidation(unittest.TestCase):
    def test_defaults_and_flat_and_nested_extraction(self) -> None:
        cfg = td.validate_digest_config(None)
        self.assertTrue(cfg["digest_enabled"])
        self.assertEqual(cfg["digest_morning_time"], "08:05")
        self.assertEqual(cfg["digest_evening_time"], "21:55")
        self.assertEqual(cfg["timezone"], "Europe/Bratislava")

        # Shared TelegramConfigStore flat payload with alert-policy keys ignored cleanly
        shared = {
            "alerts_enabled": True,
            "quiet_hours_enabled": True,
            "digest_enabled": False,
            "digest_morning_time": "07:30",
            "digest_evening_time": "22:10",
        }
        ext = td.extract_digest_config(shared)
        self.assertFalse(ext["digest_enabled"])
        self.assertEqual(ext["digest_morning_time"], "07:30")
        self.assertEqual(ext["digest_evening_time"], "22:10")

        # Short keys accepted too
        short = td.validate_digest_config({"enabled": True, "morning_time": "09:00", "evening_time": "20:00"})
        self.assertEqual(short["digest_morning_time"], "09:00")
        self.assertEqual(short["digest_evening_time"], "20:00")

    def test_rejects_secrets_and_invalid_values(self) -> None:
        for secret_key in (
            "token", "bot_token", "botToken", "chat_id", "chatId", "myChatId",
            "password", "passwd", "bearer", "secret", "apiKey", "cookie",
            "private_key", "auth_key", "authFile", "user_credential",
        ):
            with self.assertRaises(ValueError, msg=f"validate should reject {secret_key}"):
                td.validate_digest_config({secret_key: "x"})
            with self.assertRaises(ValueError, msg=f"extract should reject {secret_key}"):
                td.extract_digest_config({secret_key: "x"})
            with self.assertRaises(ValueError, msg=f"nested extract should reject {secret_key}"):
                td.extract_digest_config({secret_key: "x", "digest": {"enabled": True}})

        for bad in (
            {"digest_morning_time": "24:00"},
            {"digest_evening_time": "8:05"},
            {"digest_morning_time": "08:05", "digest_evening_time": "08:05"},
            {"digest_enabled": "yes"},
            {"timezone": "Mars/Olympus"},
            {"catchup_window_sec": 5},
            {"unknown_field": 1},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                td.validate_digest_config(bad)

        # Equal morning/evening allowed when at least one is disabled
        ok = td.validate_digest_config({
            "digest_morning_enabled": True,
            "digest_evening_enabled": False,
            "digest_morning_time": "08:05",
            "digest_evening_time": "08:05",
        })
        self.assertFalse(ok["digest_evening_enabled"])


class TestDstSafeScheduling(unittest.TestCase):
    def test_spring_forward_nonexistent_time_and_normal_slots(self) -> None:
        # 2026-03-29: Europe/Bratislava jumps 02:00 CET -> 03:00 CEST (23-hour day)
        d = date(2026, 3, 29)
        t_morning = td.resolve_slot_timestamp(d, "08:05", "Europe/Bratislava")
        dt_m = datetime.fromtimestamp(t_morning, timezone.utc)
        self.assertEqual((dt_m.hour, dt_m.minute), (6, 5))  # CEST = UTC+2

        # Nonexistent wall time 02:30 aligns cleanly to first valid post-gap instant (03:00 CEST = 01:00 UTC)
        t_gap = td.resolve_slot_timestamp(d, "02:30", "Europe/Bratislava")
        dt_gap_local = datetime.fromtimestamp(t_gap, TZ)
        self.assertEqual((dt_gap_local.hour, dt_gap_local.minute), (3, 0))
        self.assertEqual(dt_gap_local.utcoffset().total_seconds(), 7200)

        cfg = td.validate_digest_config({"digest_morning_time": "02:30", "digest_evening_time": "21:55"})
        before_jump = _ts(2026, 3, 29, 1, 59)
        at_jump = _ts(2026, 3, 29, 3, 0)
        self.assertEqual(td.due_slots(before_jump, cfg, {}), [])
        due = td.due_slots(at_jump, cfg, {})
        self.assertEqual([x["slot_key"] for x in due], ["2026-03-29:morning"])

    def test_fall_back_ambiguous_time_never_double_sends(self) -> None:
        # 2026-10-25: Europe/Bratislava repeats 02:00..03:00 (fold=0 CEST, fold=1 CET)
        d = date(2026, 10, 25)
        cfg = td.validate_digest_config({"digest_morning_time": "02:30", "digest_evening_time": "21:55"})
        first_0230 = _ts(2026, 10, 25, 2, 30, fold=0)   # 00:30 UTC (CEST)
        second_0230 = _ts(2026, 10, 25, 2, 30, fold=1)  # 01:30 UTC (CET)
        self.assertEqual(second_0230 - first_0230, 3600.0)

        # Resolves deterministically to first occurrence (CEST)
        self.assertEqual(td.resolve_slot_timestamp(d, "02:30", "Europe/Bratislava"), first_0230)

        sent_msgs: list[str] = []
        clock = [first_0230]
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(os.path.realpath(tmp)) / "telegram_digest_state.json"
            sched = td.TelegramDigestScheduler(
                sender=lambda txt: (sent_msgs.append(txt) or True),
                state_path=state_path,
                config=cfg,
                clock=lambda: clock[0],
            )
            r1 = sched.tick()
            self.assertIsNotNone(r1)
            self.assertEqual(r1["slot_key"], "2026-10-25:morning")
            # Second 02:30 (CET) 1 hour later + simulated Inspector restart -> MUST NOT double-send
            clock[0] = second_0230
            sched2 = td.TelegramDigestScheduler(
                sender=lambda txt: (sent_msgs.append(txt) or True),
                state_path=state_path,
                config=cfg,
                clock=lambda: clock[0],
            )
            self.assertIsNone(sched2.tick())
            self.assertEqual(len(sent_msgs), 1)


class TestCrashIdempotencyAndPersistence(unittest.TestCase):
    def test_restart_idempotency_catchup_and_0600_atomic_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            state_path = root / "telegram_digest_state.json"
            sent: list[str] = []

            # 08:04 -> not due yet
            clock = [_ts(2026, 12, 16, 8, 4, 59)]
            sched = td.TelegramDigestScheduler(
                sender=lambda txt: (sent.append(txt) or True),
                hub=_FakeHub(_sample_ops_7_of_7()),
                state_path=state_path,
                clock=lambda: clock[0],
            )
            self.assertIsNone(sched.tick())
            self.assertEqual(len(sent), 0)
            self.assertIsNone(sched.telemetry_snapshot()["last_digest_at"])

            # 08:05 -> fires once and atomically persists 0o600 state
            clock[0] = _ts(2026, 12, 16, 8, 5, 0)
            res = sched.tick()
            self.assertIsNotNone(res)
            self.assertEqual(res["slot_key"], "2026-12-16:morning")
            self.assertEqual(len(sent), 1)
            self.assertTrue(state_path.is_file())
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
            self.assertEqual(list(root.glob("*.tmp")), [])

            # Simulated Inspector restart inside catch-up window (08:20) -> zero double-send
            clock[0] = _ts(2026, 12, 16, 8, 20, 0)
            sched_restarted = td.TelegramDigestScheduler(
                sender=lambda txt: (sent.append(txt) or True),
                hub=_FakeHub(_sample_ops_7_of_7()),
                state_path=state_path,
                clock=lambda: clock[0],
            )
            self.assertIsNone(sched_restarted.tick())
            self.assertEqual(len(sent), 1)
            snap = sched_restarted.telemetry_snapshot()
            self.assertEqual(snap["last_digest_at"], _ts(2026, 12, 16, 8, 5, 0))
            self.assertEqual(snap["last_digest_slot"], "2026-12-16:morning")
            self.assertEqual(snap["next_digest_slot"], "2026-12-16:evening")

            # Stale slot beyond catch-up window (next day 11:00 -> morning 08:05 expired > 1h)
            clock[0] = _ts(2026, 12, 17, 11, 0, 0)
            self.assertIsNone(sched_restarted.tick())
            self.assertEqual(len(sent), 1)

            # Evening slot at 21:55 -> fires once
            clock[0] = _ts(2026, 12, 17, 21, 55, 10)
            res_ev = sched_restarted.tick()
            self.assertIsNotNone(res_ev)
            self.assertEqual(res_ev["slot_key"], "2026-12-17:evening")
            self.assertEqual(len(sent), 2)

    def test_failure_backoff_retry_and_secret_safe_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(os.path.realpath(tmp)) / "state.json"
            clock = [_ts(2026, 12, 16, 8, 5, 0)]
            attempts = [0]

            def flaky_sender(_txt: str):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise RuntimeError(f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage failed")
                return ("successes", True)

            sched = td.TelegramDigestScheduler(
                sender=flaky_sender,
                state_path=state_path,
                clock=lambda: clock[0],
            )
            # First attempt fails; error string NEVER exposes URL/token
            self.assertIsNone(sched.tick())
            snap = sched.telemetry_snapshot()
            self.assertEqual(snap["failed_count"], 1)
            self.assertEqual(snap["last_error"], "RuntimeError")
            self.assertNotIn(FAKE_TOKEN, json.dumps(snap))

            # Within 60s fail-cooldown -> no hammering
            clock[0] += 30.0
            self.assertIsNone(sched.tick())
            self.assertEqual(attempts[0], 1)

            # After cooldown -> retries and succeeds once
            clock[0] += 35.0
            res = sched.tick()
            self.assertIsNotNone(res)
            self.assertEqual(attempts[0], 2)
            self.assertIsNone(sched.telemetry_snapshot()["last_error"])
            self.assertEqual(sched.telemetry_snapshot()["sent_count"], 1)

    def test_state_prunes_slots_older_than_90_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(os.path.realpath(tmp)) / "state.json"
            state_path.write_text(json.dumps({
                "version": 1,
                "last_digest_at": _ts(2026, 1, 1, 8, 5),
                "last_digest_slot": "2026-01-01:morning",
                "sent_count": 1,
                "failed_count": 0,
                "sent_slots": {
                    "2026-01-01:morning": {"date": "2026-01-01", "slot": "morning", "sent_at": _ts(2026, 1, 1, 8, 5)},
                },
            }), encoding="utf-8")
            clock = [_ts(2026, 12, 16, 8, 5)]
            sched = td.TelegramDigestScheduler(
                sender=lambda _t: True,
                state_path=state_path,
                clock=lambda: clock[0],
            )
            self.assertIsNotNone(sched.tick())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("2026-01-01:morning", saved["sent_slots"])
            self.assertIn("2026-12-16:morning", saved["sent_slots"])

    def test_concurrent_tick_blocked_during_atomic_state_write(self) -> None:
        """Regresný test (#19 nález 4): _inflight_slot chráni aj _atomic_write_json pred súbežným tick()."""
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(os.path.realpath(tmp)) / "state.json"
            clock = [_ts(2026, 12, 16, 8, 5, 0)]
            in_write = threading.Event()
            release_write = threading.Event()
            orig_write = td._atomic_write_json
            sent: list[str] = []

            def paused_write(path, payload):
                in_write.set()
                release_write.wait(timeout=5.0)
                return orig_write(path, payload)

            sched = td.TelegramDigestScheduler(
                sender=lambda txt: (sent.append(txt) or True),
                state_path=state_path,
                config={"digest_morning_time": "08:05", "digest_evening_time": "08:10"},
                clock=lambda: clock[0],
            )
            results: list[object] = []
            try:
                td._atomic_write_json = paused_write
                t1 = threading.Thread(target=lambda: results.append(sched.tick()))
                t1.start()
                self.assertTrue(in_write.wait(timeout=5.0))
                # Pasívna telemetria nesmie blokovať počas zápisu na disk
                snap = sched.telemetry_snapshot()
                self.assertEqual(snap["last_digest_slot"], "2026-12-16:morning")
                # Súbežný tick() pre ďalší slot (08:10) musí vidieť _inflight_slot a vrátiť None
                clock[0] = _ts(2026, 12, 16, 8, 10, 0)
                self.assertIsNone(sched.tick())
                self.assertEqual(len(sent), 1)
                release_write.set()
                t1.join(timeout=5.0)
            finally:
                release_write.set()
                td._atomic_write_json = orig_write

            self.assertEqual(len(results), 1)
            self.assertIsNotNone(results[0])
            # Po uvoľnení _inflight_slot už druhý slot (08:10) prebehne čisto a zapíše oba sloty
            res2 = sched.tick()
            self.assertIsNotNone(res2)
            self.assertEqual(res2["slot_key"], "2026-12-16:evening")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("2026-12-16:morning", saved["sent_slots"])
            self.assertIn("2026-12-16:evening", saved["sent_slots"])

    def test_passive_telemetry_zero_side_effects_and_thread_lifecycle(self) -> None:
        hub = _FakeHub(_sample_ops_7_of_7())
        arb = _FakeArb(None)
        clock = [_ts(2026, 12, 16, 12, 0)]
        sched = td.TelegramDigestScheduler(
            sender=lambda _t: True,
            hub=hub,
            arb=arb,
            clock=lambda: clock[0],
            poll_sec=60.0,
        )
        snap = sched.telemetry_snapshot()
        self.assertEqual(hub.ops_calls, 0)
        self.assertEqual(arb.state_calls, 0)
        self.assertIsNone(snap["last_digest_at"])
        self.assertEqual(snap["next_digest_slot"], "2026-12-16:evening")

        # Hot config update disables evening digest without losing state
        sched.update_config({"digest_evening_enabled": False})
        self.assertEqual(sched.telemetry_snapshot()["next_digest_slot"], "2026-12-17:morning")

        # Thread start/stop cleans up properly
        sched.start()
        sched.stop(wait=True, timeout=2.0)
        self.assertIsNone(sched._thread)


class TestDataSourcesAndReadOnlyInvariants(unittest.TestCase):
    def test_bookmakers_7_of_7_and_gateway_health(self) -> None:
        ops = _sample_ops_7_of_7(broken_pipe=3)
        bm = td.collect_bookmaker_health(_FakeHub(ops), ops=ops)
        self.assertEqual(bm["healthy_count"], 7)
        self.assertEqual(bm["total_count"], 7)
        # Max per source (never sum overlapping prematch + prematch-cdp!)
        self.assertEqual(bm["total_selections"], 9420 + 2110 + 8850 + 5640 + 4320 + 6190 + 5650)
        self.assertEqual(bm["degraded"], [])

        gw = td.collect_gateway_health(ops)
        self.assertTrue(gw["reachable"])
        self.assertEqual(gw["broken_pipe"], 3)
        self.assertEqual(gw["rss_mb"], 412.5)
        self.assertEqual(gw["rss_source"], "proc_rss_mb")

        # Older Gateway without broken_pipe -> None (never fabricated as 0!)
        ops_old = _sample_ops_7_of_7(broken_pipe=None)
        gw_old = td.collect_gateway_health(ops_old)
        self.assertIsNone(gw_old["broken_pipe"])

    def test_gateway_broken_pipe_counter_and_ops_summarize_passthrough(self) -> None:
        try:
            from ..cdp_gateway import gateway as gw_mod
            from . import ops as ops_mod
        except ModuleNotFoundError:
            self.skipTest("stdlib-only interpreter without requests")

        with tempfile.TemporaryDirectory() as tmp:
            gw = gw_mod.Gateway([], Path(os.path.realpath(tmp)), clock=lambda: 1_800_000_000.0)
            st0 = gw.status()
            self.assertEqual(st0["broken_pipe"], 0)
            gw.record_refresh_disconnect()
            gw.record_refresh_disconnect()
            st2 = gw.status()
            self.assertEqual(st2["broken_pipe"], 2)

            summ = ops_mod.summarize(st2)
            self.assertEqual(summ["broken_pipe"], 2)
            # Older gateway body without broken_pipe field -> None (never fabricated as 0)
            legacy_body = {k: v for k, v in st2.items() if k != "broken_pipe"}
            self.assertIsNone(ops_mod.summarize(legacy_body)["broken_pipe"])

            gw_health = td.collect_gateway_health({
                "ops": [{"name": "gateway", "reachable": True, "summary": summ}],
            })
            self.assertEqual(gw_health["broken_pipe"], 2)

    def test_window_opportunities_readonly_zero_sidecars_and_scope(self) -> None:
        now_ts = _ts(2026, 12, 16, 8, 5)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            db_path = root / "arb_history.sqlite3"
            _create_arb_history_db(db_path, now_ts)
            os.chmod(db_path, 0o444)
            st_before = db_path.stat()
            try:
                res = td.collect_window_opportunities(
                    db_path, window_start=now_ts - 12 * 3600, window_end=now_ts, top_n=3,
                )
            finally:
                os.chmod(db_path, 0o644)
            st_after = db_path.stat()
            self.assertEqual((st_before.st_size, st_before.st_mtime_ns), (st_after.st_size, st_after.st_mtime_ns))
            self.assertFalse(Path(str(db_path) + "-wal").exists())
            self.assertFalse(Path(str(db_path) + "-shm").exists())

            self.assertTrue(res["available"])
            # 5 in-window production PREMATCH episodes (excludes lane B, LIVE, and old >12h)
            self.assertEqual(res["detected"], 5)
            self.assertEqual(res["unique"], 4)  # g1 (2x), g2, g3, g4
            self.assertEqual(res["verified"], 3)
            self.assertEqual(res["avg_roi_n"], 5)
            self.assertAlmostEqual(res["avg_roi_pct"], 2.40, places=2)
            self.assertEqual(res["verified_avg_roi_n"], 3)
            self.assertAlmostEqual(res["verified_avg_roi_pct"], 2.50, places=2)
            self.assertEqual(res["top_pairs"][0]["pair"], "FortunaSK × TipsportSK")
            self.assertEqual(res["top_pairs"][0]["episodes"], 2)

    def test_bettracker_locked_fail_closed_and_unlocked_readonly_v2(self) -> None:
        now_ts = _ts(2026, 12, 16, 16, 0)
        pol = lambda: {"daily_limit": 4, "daily_cap": 100.0}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            bt_path = root / "bettracker.sqlite3"
            _create_bettracker_v2_db(bt_path, now_ts)
            os.chmod(bt_path, 0o444)
            st_before = bt_path.stat()
            try:
                # 1) Raw Coordinator without explicit unlock attestation MUST fail closed as locked
                class _RawCoord:
                    store = type("_S", (), {"path": str(bt_path)})()

                locked_res = td.read_bettracker_daily_status(_RawCoord(), now=now_ts, policy_provider=pol)
                self.assertEqual(locked_res["status"], "locked")
                self.assertIsNone(locked_res["tickets_placed"])
                self.assertIsNone(locked_res["daily_pnl_eur"])
                self.assertIsNone(locked_res["daily_limit_reached"])

                # 2) Explicit locked dict sentinels -> locked
                for sentinel in ({"status": "locked"}, {"locked": True}, {"unlocked": False}):
                    r = td.read_bettracker_daily_status(sentinel, now=now_ts, policy_provider=pol)
                    self.assertEqual(r["status"], "locked")

                # 3) Explicitly unlocked Coordinator -> strict read-only aggregate counters, zero sidecars, zero secrets
                class _UnlockedCoord:
                    unlocked = True
                    store = type("_S", (), {"path": str(bt_path)})()

                un_res = td.read_bettracker_daily_status(_UnlockedCoord(), now=now_ts, policy_provider=pol)
            finally:
                os.chmod(bt_path, 0o644)

            st_after = bt_path.stat()
            self.assertEqual((st_before.st_size, st_before.st_mtime_ns), (st_after.st_size, st_after.st_mtime_ns))
            self.assertFalse(Path(str(bt_path) + "-wal").exists())
            self.assertFalse(Path(str(bt_path) + "-shm").exists())

            self.assertEqual(un_res["status"], "unlocked")
            self.assertEqual(un_res["date"], "2026-12-16")
            self.assertEqual(un_res["tickets_placed"], 2)  # t1 + t2 (ignores yesterday + reversed t_rev)
            self.assertEqual(un_res["daily_limit"], 4)
            self.assertEqual(un_res["daily_remaining"], 2)
            self.assertFalse(un_res["daily_limit_reached"])
            self.assertEqual(un_res["turnover_eur"], 50.0)
            self.assertEqual(un_res["daily_cap_eur"], 100.0)
            self.assertFalse(un_res["daily_cap_reached"])
            self.assertEqual(un_res["daily_pnl_eur"], 14.20)
            self.assertEqual(un_res["open_tickets"], 1)
            self.assertNotIn(FAKE_SECRET, json.dumps(un_res))

            # 4) Daily limit reached check (policy-fmt integration seam)
            lim_res = td.read_bettracker_daily_status(
                _UnlockedCoord(), now=now_ts, policy_provider=lambda: {"daily_limit": 2, "daily_cap": 50.0},
            )
            self.assertTrue(lim_res["daily_limit_reached"])
            self.assertTrue(lim_res["daily_cap_reached"])
            self.assertEqual(lim_res["daily_remaining"], 0)

    def test_bettracker_backup_verified_and_unverified_modes(self) -> None:
        now_ts = _ts(2026, 12, 16, 8, 5)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            db_dir = root / "db"
            bdir = root / "backups"
            db_dir.mkdir(mode=0o700)
            bdir.mkdir(mode=0o700)
            os.chmod(db_dir, 0o700)
            os.chmod(bdir, 0o700)

            bt_path = db_dir / "bettracker.sqlite3"
            _create_bettracker_v2_db(bt_path, now_ts - 4 * 3600)
            backup_created_us = int(round((now_ts - 4 * 3600 - 12 * 60) * 1_000_000))
            bt_backup.create_verified_backup(bt_path, bdir, now_us=backup_created_us)

            # Direct backup_dir inspection -> MANUAL_BACKUP_VERIFIED + exact age (~4h12m)
            st_ok = td.read_bettracker_backup_status(backup_dir=bdir, now=now_ts)
            self.assertTrue(st_ok["configured"])
            self.assertTrue(st_ok["verified"])
            self.assertEqual(st_ok["mode_label"], "MANUAL_BACKUP_VERIFIED")
            self.assertEqual(st_ok["age_seconds"], 4 * 3600 + 12 * 60)
            self.assertNotIn(str(root), json.dumps(st_ok))  # nikdy celá FS cesta!

            # Ledger.backed_up == False MUST NOT be weakened
            class _UnbackedLedger:
                backup_dir = bdir
                path = bt_path
                _backup = None

                def backed_up(self, _now_us: int) -> bool:
                    return False

            st_fail = td.read_bettracker_backup_status(_UnbackedLedger(), now=now_ts)
            self.assertFalse(st_fail["verified"])
            self.assertEqual(st_fail["mode_label"], "MANUAL_FACTS_ONLY")


class TestDigestFormattingAndEndToEnd(unittest.TestCase):
    def test_morning_unlocked_and_evening_locked_rendered_outputs(self) -> None:
        morning_ts = _ts(2026, 12, 16, 8, 5)
        evening_ts = _ts(2026, 12, 16, 21, 55)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            hist_path = root / "arb_history.sqlite3"
            _create_arb_history_db(hist_path, morning_ts)

            bt_dir = root / "bt"
            bdir = root / "bt_backups"
            bt_dir.mkdir(mode=0o700)
            bdir.mkdir(mode=0o700)
            os.chmod(bt_dir, 0o700)
            os.chmod(bdir, 0o700)
            bt_path = bt_dir / "bettracker.sqlite3"
            _create_bettracker_v2_db(bt_path, morning_ts)
            bt_backup.create_verified_backup(bt_path, bdir, now_us=int(round((morning_ts - 15120) * 1_000_000)))

            class _UnlockedBT:
                unlocked = True
                store = type("_S", (), {"path": str(bt_path)})()

            sent_m: list[str] = []
            sched_m = td.TelegramDigestScheduler(
                sender=lambda txt: (sent_m.append(txt) or True),
                hub=_FakeHub(_sample_ops_7_of_7(broken_pipe=0)),
                arb=_FakeArb(hist_path),
                state_path=root / "state_m.json",
                bettracker_reader=_UnlockedBT(),
                backup_dir=bdir,
                policy_provider=lambda: {"daily_limit": 4, "daily_cap": 0},
                clock=lambda: morning_ts,
            )
            res_m = sched_m.tick()
            self.assertIsNotNone(res_m)
            msg_m = res_m["text"]
            self.assertLessEqual(len(msg_m), td.MAX_MESSAGE_CHARS)
            for must in (
                "Ranný prehľad Inspectora",
                "7/7 zdravých",
                "BrokenPipe: 0",
                "RSS: 412.5 MB",
                "MANUAL_BACKUP_VERIFIED",
                "FortunaSK × TipsportSK",
                "+14.20 €",
                "2 / 4",
            ):
                self.assertIn(must, msg_m)
            self.assertNotIn(FAKE_SECRET, msg_m)
            self.assertNotIn(str(root), msg_m)

            # Evening digest with locked BetTracker + degraded 6/7 + older Gateway (BrokenPipe: N/A)
            class _RawLockedBT:
                store = type("_S", (), {"path": str(bt_path)})()

            sent_e: list[str] = []
            sched_e = td.TelegramDigestScheduler(
                sender=lambda txt: (sent_e.append(txt) or True),
                hub=_FakeHub(_sample_ops_7_of_7(broken_pipe=None, degraded_tipos=True)),
                arb=_FakeArb(hist_path),
                state_path=root / "state_e.json",
                bettracker_reader=_RawLockedBT(),
                backup_dir=bdir,
                clock=lambda: evening_ts,
            )
            res_e = sched_e.tick()
            self.assertIsNotNone(res_e)
            msg_e = res_e["text"]
            self.assertLessEqual(len(msg_e), td.MAX_MESSAGE_CHARS)
            for must in (
                "Večerný prehľad Inspectora",
                "6/7 zdravých",
                "Tipos (blocked/access_stop)",
                "BrokenPipe: N/A",
                "MANUAL_BACKUP_VERIFIED",
                "BetTracker zamknutý",
            ):
                self.assertIn(must, msg_e)
            self.assertNotIn("+14.20", msg_e)
            self.assertNotIn(FAKE_SECRET, msg_e)
            self.assertNotIn(str(root), msg_e)


if __name__ == "__main__":
    unittest.main()
