"""Comprehensive tests for surebet.analytics.privacy and surebet.analytics.telemetry."""
from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path

from surebet.analytics.privacy import (
    assert_zero_pii_text,
    require_zero_pii_text,
    sanitize_analytics_mapping,
    sanitize_analytics_text,
)
from surebet.analytics.schemas import SK_BOOKMAKERS, SK_PAIRS_15
from surebet.analytics.telemetry import (
    KaplanMeierCurve,
    _REMOTE_EXTRACT_SCRIPT,
    _remote_config,
    extract_from_local_sqlite,
    fit_lognormal_sec,
    load_snapshot_json,
    normalize_market_family,
    save_snapshot_json,
    summarize_quantiles,
    wilson_ci,
)


def _zblob(obj: dict) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


class TestPrivacyRedaction(unittest.TestCase):
    def test_sanitize_text_redacts_all_sensitive_patterns(self) -> None:
        raw = (
            "err insufficient_balance:0<600 user=alice.smith@example.org "
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop "
            "tg=123456789:ABCdefGHIjklMNOpqrSTUvwxyz1234 "
            "Authorization: Bearer sk_live_abcdef1234567890 "
            "Basic dXNlcjpwYXNzMTIzNDU= "
            "Cookie: sessionid=xyz987; other=1 "
            "Set-Cookie: sid=secret123 "
            "proxy=socks5h://proxyuser:proxypass@10.0.0.1:1080 "
            "display=vnc://127.0.0.1:5900 "
            "path=/var/lib/surebet-phase-b/audit/20261223_abc "
            "balance_minor=12345 balance_eur: 99.50 EUR balance_cents=500 "
            "key=" + "a" * 64
        )
        cleaned = sanitize_analytics_text(raw)
        self.assertNotIn("0<600", cleaned)
        self.assertNotIn("alice.smith@example.org", cleaned)
        self.assertNotIn("proxyuser", cleaned)
        self.assertNotIn("proxypass", cleaned)
        self.assertNotIn("vnc://", cleaned)
        self.assertNotIn("20261223_abc", cleaned)
        self.assertNotIn("12345", cleaned)
        self.assertNotIn("99.50", cleaned)
        self.assertNotIn("500", cleaned)
        self.assertNotIn("xyz987", cleaned)
        self.assertNotIn("secret123", cleaned)
        self.assertNotIn("a" * 64, cleaned)
        self.assertEqual(assert_zero_pii_text(cleaned), [])

    def test_sanitize_mapping_redacts_forbidden_keys(self) -> None:
        dirty = {
            "balance_minor": 12345,
            "balance_eur": 12.34,
            "balance_cents": 1234,
            "ticket_id": "T-999",
            "match_name": "Team A vs Team B",
            "audit_dir": "/var/lib/surebet-phase-b/audit/foo",
            "home": "Slovan",
            "away": "Spartak",
            "nested": {
                "email": "bob@example.com",
                "cookie": "sid=123",
                "reason": "insufficient_balance:0<600",
                "safe_count": 7,
            },
        }
        clean = sanitize_analytics_mapping(dirty)
        for key in ("balance_minor", "balance_eur", "balance_cents", "ticket_id", "match_name", "audit_dir", "home", "away"):
            self.assertEqual(clean[key], "<REDACTED>")
        self.assertEqual(clean["nested"]["email"], "<REDACTED>")
        self.assertEqual(clean["nested"]["cookie"], "<REDACTED>")
        self.assertEqual(clean["nested"]["reason"], "insufficient_balance:<REDACTED>")
        self.assertEqual(clean["nested"]["safe_count"], 7)
        # Forbidden key values are redacted; only the literal key name 'audit_dir' matches audit_dir_key.
        self.assertEqual(assert_zero_pii_text(json.dumps(clean)), ["audit_dir_key"])
        clean_without_key = {k: v for k, v in clean.items() if k != "audit_dir"}
        self.assertEqual(assert_zero_pii_text(json.dumps(clean_without_key)), [])

    def test_require_zero_pii_raises_on_leaks(self) -> None:
        samples = [
            "insufficient_balance:0<600",
            "contact owner@example.org",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop",
            "bot123456789:ABCdefGHIjklMNOpqrSTUvwxyz",
            "Bearer abcdef123456",
            "Basic dXNlcjpwYXNz",
            "Cookie: sid=abc",
            "Set-Cookie: sid=abc",
            "balance_minor=100",
            "balance_eur=12.50",
            "balance_cents=500",
            '{"audit_dir": "/tmp/x"}',
            "http://user:pass@proxy.local:8080",
            "vnc://127.0.0.1:5900",
            "f" * 64,
        ]
        for s in samples:
            with self.subTest(sample=s[:30]):
                with self.assertRaises(ValueError):
                    require_zero_pii_text(s)


class TestTelemetryMath(unittest.TestCase):
    def test_normalize_market_family(self) -> None:
        cases = {
            "pts_ah_-9.5~pts_ah_-10.5": "pts_ah",
            "pts_ah_+4.5": "pts_ah",
            "pts_ou_155.5~pts_ou_156.5": "pts_totals",
            "pts_total_210.5": "pts_totals",
            "h2h": "h2h",
            "rt_h2h": "h2h",
            "dc=1X": "h2h",
            "ah_-0.5": "ah",
            "eh_-1": "ah",
            "totals_2.5": "totals",
            "ou_2.5": "totals",
            "home_totals_1.5": "team_totals",
            "away_ou_0.5": "team_totals",
            "btts": "btts",
            "set1_winner": "sets_periods",
            "sets_ou_2.5": "sets_periods",
            "1h_ah_-0.5": "sets_periods",
            "2h_totals_1.5": "sets_periods",
            "q1_winner": "sets_periods",
            "q2_totals": "sets_periods",
            "p1_h2h": "sets_periods",
            "p2_ou": "sets_periods",
            "p3_ah": "sets_periods",
            "corners_ou_9.5": "other",
            "": "other",
            None: "other",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_market_family(raw), expected)

    def test_wilson_ci(self) -> None:
        empty = wilson_ci(0, 0)
        self.assertIsNone(empty.rate)
        self.assertIsNone(empty.ci_low)
        self.assertIsNone(empty.ci_high)
        self.assertTrue(empty.low_sample)

        half = wilson_ci(10, 20)
        self.assertAlmostEqual(half.rate or 0.0, 0.5, places=10)
        self.assertAlmostEqual(half.ci_low or 0.0, 0.299298, places=5)
        self.assertAlmostEqual(half.ci_high or 0.0, 0.700702, places=5)
        self.assertFalse(half.low_sample)

        zero_hit = wilson_ci(0, 5)
        self.assertEqual(zero_hit.ci_low, 0.0)
        self.assertTrue(0.0 < (zero_hit.ci_high or 0.0) < 1.0)
        self.assertTrue(zero_hit.low_sample)

        all_hit = wilson_ci(5, 5)
        self.assertEqual(all_hit.ci_high, 1.0)
        self.assertTrue(0.0 < (all_hit.ci_low or 0.0) < 1.0)

        with self.assertRaises(ValueError):
            wilson_ci(6, 5)

    def test_summarize_quantiles_linear_interpolation(self) -> None:
        q_empty = summarize_quantiles([])
        self.assertEqual(q_empty.n, 0)
        self.assertIsNone(q_empty.p50)
        self.assertTrue(q_empty.low_sample)

        q = summarize_quantiles([10.0, 20.0, 30.0, 40.0, float("nan"), float("inf")])
        self.assertEqual(q.n, 4)
        self.assertAlmostEqual(q.mean or 0.0, 25.0)
        self.assertAlmostEqual(q.p10 or 0.0, 13.0)
        self.assertAlmostEqual(q.p25 or 0.0, 17.5)
        self.assertAlmostEqual(q.p50 or 0.0, 25.0)
        self.assertAlmostEqual(q.p75 or 0.0, 32.5)
        self.assertAlmostEqual(q.p90 or 0.0, 37.0)
        self.assertAlmostEqual(q.p95 or 0.0, 38.5)
        self.assertAlmostEqual(q.min_val or 0.0, 10.0)
        self.assertAlmostEqual(q.max_val or 0.0, 40.0)
        self.assertTrue(q.low_sample)

    def test_kaplan_meier_exact_and_greenwood_ci(self) -> None:
        km = KaplanMeierCurve([(5.0, True), (5.0, False), (10.0, True), (12.0, False)])
        self.assertAlmostEqual(km.survival_at(0.0), 1.0)
        self.assertAlmostEqual(km.survival_at(4.99), 1.0)
        self.assertAlmostEqual(km.survival_at(5.0), 0.75)
        self.assertAlmostEqual(km.survival_at(9.99), 0.75)
        self.assertAlmostEqual(km.survival_at(10.0), 0.375)
        self.assertAlmostEqual(km.survival_at(99.0), 0.375)

        ci5 = km.survival_ci_at(5.0)
        se5 = 0.75 * math.sqrt(1.0 / (4.0 * 3.0))
        z = 1.959963984540054
        self.assertAlmostEqual(ci5.rate or 0.0, 0.75, places=10)
        self.assertAlmostEqual(ci5.ci_low or 0.0, max(0.0, 0.75 - z * se5), places=8)
        self.assertAlmostEqual(ci5.ci_high or 0.0, min(1.0, 0.75 + z * se5), places=8)
        self.assertTrue(ci5.low_sample)

        ci0 = km.survival_ci_at(0.0)
        self.assertEqual(ci0.rate, 1.0)
        self.assertEqual(ci0.ci_high, 1.0)
        self.assertLess(ci0.ci_low or 1.0, 1.0)

        exp_s = km.expected_survival_against_samples([2.0, 5.0, 10.0])
        self.assertAlmostEqual(exp_s or 0.0, (1.0 + 0.75 + 0.375) / 3.0, places=10)

        km_all_end = KaplanMeierCurve([(2.0, True), (4.0, True)])
        ci_end = km_all_end.survival_ci_at(4.0)
        self.assertEqual(ci_end.rate, 0.0)
        self.assertEqual(ci_end.ci_low, 0.0)
        self.assertGreater(ci_end.ci_high or 0.0, 0.0)

        self.assertIsNone(KaplanMeierCurve([]).expected_survival_against_samples([1.0]))

    def test_only_events_establish_zero_time_and_only_zero_survival_extends(self) -> None:
        km = KaplanMeierCurve([(0, True), (0, False), (2, False)])
        self.assertEqual((km.n_total, km.n_events), (2, 1))
        self.assertEqual(km.survival_ci_at(2).rate, 0.5)
        self.assertIsNone(km.survival_ci_at(3).rate)
        self.assertIsNone(km.expected_survival_against_samples([1, 3]))
        self.assertEqual(KaplanMeierCurve([(0, True)]).survival_ci_at(3).rate, 0)

    def test_wilson_edges_exclude_earlier_censors(self) -> None:
        for n in (1, 5):
            with self.subTest(losses=n):
                km = KaplanMeierCurve([(1, False)] * (100 - n) + [(3, True)] * n)
                self.assertEqual(km.survival_ci_at(1), wilson_ci(100, 100))
                self.assertEqual(km.survival_ci_at(2), wilson_ci(n, n))
                self.assertEqual(km.survival_ci_at(3), wilson_ci(0, n))
                self.assertEqual(km.survival_ci_at(12), wilson_ci(0, n))

    def test_fit_lognormal_sec(self) -> None:
        self.assertEqual(fit_lognormal_sec([]), (0.85, 0.35))
        self.assertEqual(fit_lognormal_sec([-5.0, 0.0]), (0.85, 0.35))
        mu1, sig1 = fit_lognormal_sec([2000.0])
        self.assertAlmostEqual(mu1, math.log(2.0))
        self.assertEqual(sig1, 0.35)
        mu_zv, sig_zv = fit_lognormal_sec([1000.0, 1000.0, 1000.0])
        self.assertAlmostEqual(mu_zv, 0.0)
        self.assertEqual(sig_zv, 0.35)
        _, sig_hi = fit_lognormal_sec([10.0, 1_000_000.0])
        self.assertEqual(sig_hi, 1.50)
        _, sig_lo = fit_lognormal_sec([1000.0, 1001.0])
        self.assertEqual(sig_lo, 0.10)


class TelemetryFixtures:
    def _seed_dbs(self, tmpdir: Path, *, confirmed_exit=False) -> tuple[Path, Path, Path]:
        arb_db = tmpdir / "arb_history.sqlite3"
        pilot_db = tmpdir / "pilot_state.sqlite3"
        seen_path = tmpdir / "surebets_seen.jsonl"
        base_ts = 1_700_000_000.0
        day = 86_400.0

        con = sqlite3.connect(arb_db)
        con.execute(
            """CREATE TABLE episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                producer TEXT NOT NULL, origin TEXT NOT NULL, state TEXT NOT NULL,
                end_kind TEXT, end_cause TEXT,
                since REAL NOT NULL, last REAL NOT NULL, ended REAL,
                seen_count INTEGER NOT NULL, first_profit REAL, profit REAL, best REAL,
                sport TEXT, books TEXT,
                identity_verified INTEGER, was_verified INTEGER, publication_verified INTEGER,
                first_summary BLOB, latest_summary BLOB,
                first_data BLOB, latest_data BLOB
            )"""
        )

        def add_ep(
            producer: str,
            state: str,
            end_kind: str | None,
            since: float,
            last: float,
            ended: float | None,
            fp: float,
            sport: str,
            books: str,
            legs_first: list[dict],
            legs_latest: list[dict] | None = None,
            market: str = "pts_ah_-9.5~pts_ah_-10.5",
            ev_start: float | None = None,
            id_ver: int = 1,
            was_ver: int = 1,
            pub_ver: int = 1,
            settlement: str = "verified",
            pair_stamp: float | None = None,
        ) -> None:
            fs = {
                "event": {"home": "SECRET_HOME", "away": "SECRET_AWAY", "start": ev_start},
                "market": market,
                "settlement": settlement,
                "legs": legs_first,
            }
            ls = {
                "event": {"home": "SECRET_HOME", "away": "SECRET_AWAY", "start": ev_start},
                "market": market,
                "settlement": settlement,
                "legs": legs_latest if legs_latest is not None else legs_first,
            }
            if pair_stamp is not None:
                ls["last_pair_confirmed_at"] = pair_stamp
            con.execute(
                "INSERT INTO episodes (producer, origin, state, end_kind, end_cause, since, last, ended, "
                "seen_count, first_profit, profit, best, sport, books, identity_verified, was_verified, "
                "publication_verified, first_summary, latest_summary, first_data, latest_data) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    producer, "live", state, end_kind, "price_changed" if end_kind == "ended" else "cause", since, last, ended,
                    2, fp, fp, fp, sport, books, id_ver, was_ver, pub_ver,
                    _zblob(fs), _zblob(ls), b"secret_blob", b"secret_blob",
                ),
            )

        # FortunaSK + NikeSK: overlap 4 days (FortunaSK [0, 6] via Tipos ep at day 0; NikeSK [2, 6])
        add_ep(
            "inspector", "ended", "ended",
            base_ts + 2 * day, base_ts + 2 * day + 8.0, base_ts + 2 * day + 10.0, 2.5, "soccer",
            "|FortunaSK|NikeSK|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.10, "stake": 40.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 2.00, "stake": 60.0},
            ],
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.05, "stake": 40.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 2.00, "stake": 60.0},
            ],
            market="h2h",
            ev_start=base_ts + 2 * day + 7200.0,
            pair_stamp=base_ts + 2 * day + 8.0 if confirmed_exit else None,
        )
        # Right-censored active FortunaSK + NikeSK
        add_ep(
            "inspector", "active", None,
            base_ts + 2 * day + 100.0, base_ts + 2 * day + 120.0, None, 1.2, "soccer",
            "|FortunaSK|NikeSK|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.05, "stake": 50.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 2.05, "stake": 50.0},
            ],
            market="pts_ah_-9.5~pts_ah_-10.5",
            ev_start=base_ts + 2 * day + 3700.0,
            pair_stamp=base_ts + 2 * day + 120.0,
            id_ver=0,
        )
        # End of FortunaSK + NikeSK window at day 6: rejected episode (must NOT be in ended lifespan)
        add_ep(
            "inspector", "ended", "rejected",
            base_ts + 6 * day, base_ts + 6 * day + 1.0, base_ts + 6 * day + 1.0, 4.0, "basketball",
            "|FortunaSK|NikeSK|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.20, "stake": 50.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 2.00, "stake": 50.0},
            ],
            market="pts_ou_155.5",
        )
        # Expired episode under FortunaSK + Tipos (anchors FortunaSK window at day 0)
        add_ep(
            "inspector", "ended", "expired",
            base_ts + 0.0, base_ts + 3.0, base_ts + 3.0, 0.8, "tennis",
            "|FortunaSK|Tipos|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.02, "stake": 50.0},
                {"bookmaker": "Tipos", "outcome": "2", "price": 2.02, "stake": 50.0},
            ],
            market="set1_winner",
        )
        # 3-leg row hidden under 2-book string -> must be excluded from strict_2leg_sk_episodes
        add_ep(
            "inspector", "ended", "ended",
            base_ts + 3 * day, base_ts + 3 * day + 15.0, base_ts + 3 * day + 15.0, 3.0, "soccer",
            "|FortunaSK|NikeSK|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 3.0, "stake": 33.0},
                {"bookmaker": "FortunaSK", "outcome": "X", "price": 3.2, "stake": 33.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 3.1, "stake": 34.0},
            ],
            market="h2h",
        )
        # Stake episode -> MUST be strictly excluded
        add_ep(
            "inspector", "ended", "ended",
            base_ts + 3 * day, base_ts + 3 * day + 30.0, base_ts + 3 * day + 30.0, 5.0, "soccer",
            "|FortunaSK|Stake|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.1, "stake": 50.0},
                {"bookmaker": "Stake", "outcome": "2", "price": 2.1, "stake": 50.0},
            ],
            market="h2h",
        )
        # Scanner episode -> tracked in scanner_crosscheck only, NOT inspector funnel
        add_ep(
            "scanner", "ended", "ended",
            base_ts + 1 * day, base_ts + 1 * day + 12.0, base_ts + 1 * day + 14.0, 2.2, "soccer",
            "|FortunaSK|NikeSK|",
            [
                {"bookmaker": "FortunaSK", "outcome": "1", "price": 2.08, "stake": 50.0},
                {"bookmaker": "NikeSK", "outcome": "2", "price": 2.02, "stake": 50.0},
            ],
            market="h2h",
        )
        con.commit()
        con.close()

        pcon = sqlite3.connect(pilot_db)
        # FAKE pilot_sessions with sensitive fields that must NEVER be queried!
        pcon.execute(
            """CREATE TABLE pilot_sessions (
                bookmaker TEXT, balance_minor INTEGER, email TEXT, cookie TEXT,
                proxy_url TEXT, token TEXT
            )"""
        )
        pcon.execute(
            "INSERT INTO pilot_sessions VALUES (?,?,?,?,?,?)",
            (
                "FortunaSK", 987654, "leak@example.org", "sessionid=DO_NOT_READ",
                "socks5h://u:p@1.2.3.4:1080", "eyJhbGciOiJIUzI1NiJ9.eyJhIjoxfQ.sig1234567890",
            ),
        )
        pcon.execute(
            """CREATE TABLE pilot_attempts (
                mode TEXT, status TEXT, started_at REAL, finished_at REAL,
                bratislava_date TEXT, match_name TEXT, sport TEXT, market TEXT,
                leg1_bookmaker TEXT, leg2_bookmaker TEXT, leg1_ticket_id TEXT,
                reason TEXT, anomaly_code TEXT, audit_dir TEXT, meta_json TEXT
            )"""
        )
        wf_warm_ready = {
            "latency_waterfall": {
                "browser_mode": "warm",
                "parallel_prep_wall_ms": 2000,
                "detected_to_ready_ms": 2200,
                "oldest_odds_to_ready_ms": 5000,
                "legs": {
                    "FortunaSK": {
                        "browser_mode": "warm",
                        "outcome": "READY",
                        "total_prep_ms": 1800,
                        "browser_ready_ms": 50,
                        "check_login_ms": 100,
                        "open_match_done_ms": 900,
                        "select_and_odds_ms": 500,
                        "fill_stake_ms": 250,
                    },
                    "NikeSK": {
                        "browser_mode": "warm",
                        "outcome": "READY",
                        "total_prep_ms": 2000,
                        "browser_ready_ms": 60,
                        "check_login_ms": 120,
                        "open_match_done_ms": 1000,
                        "select_and_odds_ms": 520,
                        "fill_stake_ms": 300,
                    },
                },
            }
        }
        wf_warm_shift = {
            "latency_waterfall": {
                "browser_mode": "warm",
                "parallel_prep_wall_ms": 2400,
                "detected_to_ready_ms": 2600,
                "oldest_odds_to_ready_ms": 6400,
                "legs": {
                    "FortunaSK": {"browser_mode": "warm", "outcome": "READY", "total_prep_ms": 1900},
                    "NikeSK": {"browser_mode": "warm", "outcome": "ODDS_SHIFTED", "total_prep_ms": 2300},
                },
            }
        }
        pcon.execute(
            "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "DRY_RUN", "DRY_RUN_COMPLETE", base_ts + 100, base_ts + 103, "2023-11-14",
                "SECRET_MATCH", "soccer", "h2h", "FortunaSK", "NikeSK", "TICKET_99",
                "", "", "/var/lib/surebet-phase-b/audit/SECRET_DIR", json.dumps(wf_warm_ready),
            ),
        )
        pcon.execute(
            "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "DRY_RUN", "ABORTED", base_ts + 200, base_ts + 204, "2023-11-14",
                "SECRET_MATCH2", "soccer", "pts_ah_-9.5", "FortunaSK", "NikeSK", "TICKET_88",
                "insufficient_balance:0<600", "bal", "/var/lib/surebet-phase-b/audit/SECRET_DIR2",
                json.dumps(wf_warm_shift),
            ),
        )
        pcon.execute(
            "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "DRY_RUN", "ABORTED", base_ts + 300, base_ts + 302, "2023-11-14",
                "SECRET_MATCH3", "soccer", "h2h", "FortunaSK", "Stake", "TICKET_77",
                "live_odds_shift", "shift", None, "{}",
            ),
        )
        pcon.execute(
            "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "DRY_RUN", "ABORTED", base_ts + 400, base_ts + 402, "2023-11-14",
                "SECRET_MATCH4", "soccer", "h2h", "FortunaSK", "NikeSK", "TICKET_66",
                "live_odds_shift", "shift", None, json.dumps(wf_warm_shift),
            ),
        )
        pcon.execute(
            """CREATE TABLE pilot_skips (
                skipped_at REAL, opportunity_key TEXT, match_name TEXT,
                sport TEXT, market TEXT, roi_pct REAL, mode TEXT,
                reason_code TEXT, reason_label_sk TEXT, detail TEXT
            )"""
        )
        pcon.execute(
            "INSERT INTO pilot_skips VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                base_ts + 500, "secret_key", "SECRET_MATCH", "soccer", "totals_2.5",
                1.5, "DRY_RUN", "roi_below_min", "Nizke ROI", "secret@example.org",
            ),
        )
        pcon.commit()
        pcon.close()

        seen_lines = [
            json.dumps({
                "key": "k1", "home": "SECRET_H", "away": "SECRET_A",
                "dur": 14, "max": 2.1, "first": base_ts, "last": base_ts + 14,
                "legs": [{"b": "FortunaSK", "o": "1", "p": 2.0}, {"b": "NikeSK", "o": "2", "p": 2.1}],
            }),
            json.dumps({
                "key": "k2", "home": "SECRET_H2", "away": "SECRET_A2",
                "dur": 9, "max": 3.5, "first": base_ts, "last": base_ts + 9,
                "legs": [{"b": "FortunaSK", "o": "1", "p": 2.0}, {"b": "Stake", "o": "2", "p": 2.2}],
            }),
        ]
        seen_path.write_text("\n".join(seen_lines) + "\n", encoding="utf-8")
        return arb_db, pilot_db, seen_path

    def _waterfall_snapshots(self):
        with tempfile.TemporaryDirectory() as td:
            arb, pilot, _ = self._seed_dbs(Path(td))
            books = ("FortunaSK", "NikeSK")

            def attempt(mode, status, outcomes, ms, reason=""):
                wf = dict(browser_mode="warm", parallel_prep_wall_ms=ms, detected_to_ready_ms=ms+10,
                          oldest_odds_to_ready_ms=2*ms, legs={
                              book: dict(browser_mode="warm", outcome=outcome, total_prep_ms=ms,
                                         open_match_done_ms=ms//2)
                              for book, outcome in zip(books, outcomes)
                          })
                return mode, status, *books, reason, json.dumps({"latency_waterfall": wf})

            sql = ("INSERT INTO pilot_attempts (mode, status, leg1_bookmaker, leg2_bookmaker, reason, "
                   "meta_json, started_at, finished_at, market) VALUES (?,?,?,?,?,?,100,102,'h2h')")
            with closing(sqlite3.connect(pilot)) as db, db:
                db.execute("DELETE FROM pilot_attempts")
                db.executemany(sql, [attempt("DRY_RUN", "DRY_RUN_COMPLETE", ("READY", "READY"), 2000)] * 10)
            dry = extract_from_local_sqlite(arb, pilot)
            self._assert_parity(arb, pilot, None, dry)
            with closing(sqlite3.connect(pilot)) as db, db:
                db.executemany(sql, [attempt("LIVE", "HEDGED", ("ACCEPTED", "ACCEPTED"), 15000)] * 5
                               + [attempt("LIVE", "ABORTED", ("READY", "ODDS_SHIFTED"), 13000, "odds_dropped")] * 10
                               + [attempt(None, "ABORTED", ("REJECTED", "UNCERTAIN"), 20000, "timeout")])
            mixed = extract_from_local_sqlite(arb, pilot)
            self._assert_parity(arb, pilot, None, mixed)
            return dry, mixed

    def _assert_parity(self, arb_db, pilot_db, seen_path, snap):
        # Both extractors run offline on the same local synthetic databases.
        cfg = _remote_config(
            arb_history_db=str(arb_db), pilot_state_db=str(pilot_db),
            seen_jsonl=str(seen_path) if seen_path else None,
            submit_latency_sec=1.2, recheck_submit_sec=1.5, cancel_latency_sec=1.0,
            source_mode="local_sqlite_ro",
        )
        proc = subprocess.run([sys.executable, "-", json.dumps(cfg)], input=_REMOTE_EXTRACT_SCRIPT,
                              text=True, capture_output=True, check=True)
        self.assertEqual(assert_zero_pii_text(proc.stdout), [])
        remote_snap_dict = json.loads(proc.stdout)
        local_snap_dict = snap.to_dict()
        remote_snap_dict["extracted_at_utc"] = local_snap_dict["extracted_at_utc"]
        self.assertEqual(remote_snap_dict, local_snap_dict)


class TestSQLiteTelemetryExtraction(TelemetryFixtures, unittest.TestCase):
    def test_waterfalls_and_failure_profiles_use_only_dry_attempts(self) -> None:
        dry, mixed = self._waterfall_snapshots()
        direction = mixed.failure_breakdown["by_direction"]["FortunaSK__NikeSK"]
        self.assertEqual(direction["LIVE"]["hedged"], 5)
        self.assertEqual(direction["LIVE"]["odds_dropped"], 10)
        self.assertEqual(direction["unknown"]["finished"], 1)
        self.assertEqual(direction["DRY_RUN"]["finished"], 10)
        for book in ("FortunaSK", "NikeSK"):
            ready = mixed.bookmaker_latencies[book].ready_rate
            self.assertEqual((ready.k, ready.n), (10, 10))
        self.assertEqual(mixed.bookmaker_latencies, dry.bookmaker_latencies)
        self.assertEqual(mixed.global_waterfall_ms, dry.global_waterfall_ms)
        self.assertEqual(mixed.pair_stats, dry.pair_stats)
        for key in ("by_code", "by_bookmaker", "by_pair", "top_sanitized_reasons"):
            self.assertEqual(mixed.failure_breakdown[key], dry.failure_breakdown[key], key)

    def test_km_requires_follow_up_only_for_censoring(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as td:
                _, pilot, _ = self._seed_dbs(Path(td))
                arb = Path(td) / "history.sqlite"
                history = ArbHistory(str(arb), clock=lambda: 500)
                try:
                    for i in range(10):
                        price_exit = i == 0
                        stamp = 101 if price_exit else 110
                        legs = [dict(bookmaker=book, fixture="fixture", market_id="m", selection_id=side,
                                     outcome=side, price="2.10", source="synthetic")
                                for book, side in (("NikeSK", "home"), ("FortunaSK", "away"))]
                        rv = {"status": "detected"}
                        if confirmed:
                            rv = dict(status="confirmed", quotes_fresh=True, episode_since=100,
                                      completed_at=stamp+0.5,
                                      legs=[dict(leg, fixture_id="fixture", selection_confirmed_at=stamp)
                                            for leg in legs])
                        rec = dict(key=f"ep-{i}", active_since=100, first_seen=100, last_seen=stamp+0.5,
                                   sport="soccer", market="h2h", state="active", profit=2,
                                   legs=legs, revalidation=rv)
                        closed = dict(rec, state="invalid", invalid_at=102 if price_exit else 120,
                                      end_kind="ended", censored=not price_exit,
                                      end_cause="price_changed" if price_exit else "censored_close",
                                      revalidation={"status": "detected"})
                        self.assertTrue(history.write([("test", "run", rec, {}), ("test", "run", closed, {})]))
                finally:
                    history.close()
                snap = extract_from_local_sqlite(arb, pilot)
                self._assert_parity(arb, pilot, None, snap)
                pair = snap.pair_stats["FortunaSK", "NikeSK"]
                self.assertEqual((pair.n_market_ended, pair.n_right_censored), (1, 9))
                self.assertEqual(pair.survival_at_prep_exec.n, 10 if confirmed else 1)
                self.assertEqual(pair.survival_at_prep_exec.rate, 0.9 if confirmed else 0)
                self.assertEqual(snap.filter_funnel["km_excluded"], 0 if confirmed else 9)
                self.assertEqual(pair.lifespan_lower_bound_sec.n, 10 if confirmed else 0)
                if not confirmed:
                    self.assertIsNone(pair.survival_lower_bound_at_prep)
                for group in (*snap.sport_stats, *snap.market_family_stats):
                    if group.n_market_ended:
                        self.assertEqual(group.survival_at_6s, 0.9 if confirmed else 0)

    @staticmethod
    def _episode(key, completed, stamps):
        legs = [dict(bookmaker=book, fixture="fixture", market_id="m", selection_id=side,
                     outcome=side, price=2.1, source="prematch", native_role=side, updated=stamp)
                for (book, side), stamp in zip((("NikeSK", "home"), ("FortunaSK", "away")), stamps)]
        proofs = [dict(leg, fixture_id=leg["fixture"], status="fresh_enough",
                       confirmed_at=stamp, quote_updated_at=stamp, selection_confirmed_at=stamp,
                       native_valid_until=stamp+30) for leg, stamp in zip(legs, stamps)]
        rv = dict(status="confirmed", quotes_fresh=True, episode_since=100, opp_key=key,
                  requested_at=100, completed_at=completed, legs=proofs)
        return dict(key=key, active_since=100, last_seen=completed, sport="soccer", market="h2h",
                    state="active", profit=2, legs=legs, revalidation=rv)

    @staticmethod
    def _remove_observation_fields(arb):
        def legacy(blob):
            summary = json.loads(zlib.decompress(blob))
            del summary["last_pair_confirmed_at"], summary["censored"]
            return _zblob(summary)

        with closing(sqlite3.connect(arb)) as db, db:
            rows = db.execute("SELECT id, first_summary, latest_summary FROM episodes").fetchall()
            db.executemany("UPDATE episodes SET first_summary=?, latest_summary=? WHERE id=?",
                           [(legacy(first), legacy(latest), eid) for eid, first, latest in rows])

    def _check_survival(self, arb, pilot, n, rate, excluded):
        snap = extract_from_local_sqlite(arb, pilot)
        self._assert_parity(arb, pilot, None, snap)
        pair = snap.pair_stats["FortunaSK", "NikeSK"]
        self.assertEqual(snap.filter_funnel["km_excluded"], excluded)
        self.assertEqual(pair.survival_at_prep_exec.n, n)
        for value in (pair.survival_at_prep_exec.rate, pair.survival_at_total_horizon.rate):
            self.assertAlmostEqual(value, rate)
        for groups in (snap.sport_stats, snap.market_family_stats):
            group, = (g for g in groups if g.n_all_2leg)
            self.assertAlmostEqual(group.survival_at_6s, rate)
            self.assertAlmostEqual(group.survival_at_12s, rate)
        return pair

    def test_rapid_price_losses_start_at_detection_in_both_formats(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "rapid.sqlite"
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                for i in range(9):
                    rec = self._episode(str(i), 101, (99, 100))
                    if i % 3 == 0:
                        rec.pop("revalidation")
                    elif i % 3 == 1:
                        rec["revalidation"] = {"status": "detected"}
                    closed = dict(rec, state="invalid", last_seen=102, invalid_at=102,
                                  end_kind="ended", end_cause="price_changed")
                    if i % 3 == 1:
                        closed["revalidation"] = {"status": "invalidated", "quotes_fresh": False}
                    self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", closed, {})]))
                # Only the bound selection stamps at 119 establish follow-up.
                opened = dict(self._episode("open", 119, (119, 119)), last_seen=120)
                self.assertTrue(history.record("inspector", "A", "run", opened))
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        self._remove_observation_fields(arb)
                        self._check_survival(arb, pilot, 9, 0, 1)
                        with closing(ArbHistory(str(arb), clock=lambda: 600)):
                            pass
                    pair = self._check_survival(arb, pilot, 10, 0.1, 0)
                    self.assertEqual((pair.n_market_ended, pair.n_right_censored), (9, 1))
                    self.assertEqual((pair.lifespan_ended_sec.n, pair.lifespan_ended_sec.p50), (9, 2))
                    self.assertEqual(pair.lifespan_lower_bound_sec.n, 1)
                    self.assertEqual(pair.lifespan_lower_bound_sec.p50, 19)
                    self.assertIsNone(pair.survival_lower_bound_at_prep)

    def test_native_price_proves_offer_loss_but_not_numeric_movement(self) -> None:
        from dataclasses import replace
        from surebet import publication
        from surebet.inspector.arb import _end_kind_for_cause
        from surebet.inspector.arb_history import ArbHistory
        from surebet.publication_tests import NOW, TOKEN, _case, _duo

        fixtures, evidence, _, _, sb = _case(_duo(), tokens=dict.fromkeys(_duo(), TOKEN))
        fx = fixtures["AlphaSK"]
        market, = fx.markets
        selected, other = market.selections

        def verify(current_fx):
            def current(book, *args, **kwargs):
                return (current_fx if book == "AlphaSK" else fixtures[book]), NOW + 400, TOKEN
            return publication.validate(sb, evidence, NOW, current=current)

        self.assertIsNone(verify(fx))
        causes = []
        for price in (2.05, None, 1.0):
            changed = replace(market, selections=(replace(selected, price=price), other))
            causes.append(verify(replace(fx, markets=(changed,))))
        self.assertEqual(causes, ["native_price"] * 3)
        self.assertEqual(verify(replace(fx, markets=())), "native_missing")
        self.assertEqual(publication.validate(sb, evidence, NOW, current=lambda *a, **k: None),
                         "native_unavailable")
        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "native.sqlite"
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                for i, cause in enumerate(causes * 3):
                    rec = dict(self._episode(str(i), 100, (100, 100)),
                               identity_verified=True, publication_verified=True)
                    closed = dict(rec, state="invalid", last_seen=102, invalid_at=102,
                                  publication_verified=False, reason=cause, end_cause=cause,
                                  end_kind=_end_kind_for_cause(cause))
                    self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", closed, {})]))
                opened = dict(self._episode("open", 119, (119, 119)), last_seen=120)
                self.assertTrue(history.record("inspector", "A", "run", opened))
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        self._remove_observation_fields(arb)
                        with closing(ArbHistory(str(arb), clock=lambda: 600)):
                            pass
                    pair = self._check_survival(arb, pilot, 10, 0.1, 0)
                    self.assertEqual((pair.n_market_ended, pair.n_instant_rejected_or_stale), (9, 0))
                    self.assertEqual(pair.lifespan_ended_sec.p50, 2)
                    snap = extract_from_local_sqlite(arb, pilot)
                    self.assertEqual(snap.filter_funnel["native_price_offer_lost"], 9)
                    self.assertEqual(snap.filter_funnel["by_end_kind"]["rejected"], 9)
                    moves = snap.bookmaker_latencies["NikeSK"].arb_history_odds_down_rate
                    self.assertEqual((moves.k, moves.n), (0, 1))  # only the independent open observation

    def test_native_exit_before_publication_survives_nullable_history(self) -> None:
        from surebet.inspector.arb import _end_kind_for_cause
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "detected.sqlite"
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                for i in range(9):
                    rec = dict(self._episode(str(i), 100, (100, 100)), identity_verified=True,
                               publication_verified=False, revalidation={"status": "detected"})
                    closed = dict(rec, state="invalid", last_seen=102, invalid_at=102,
                                  reason="native_price", end_cause="native_price",
                                  end_kind=_end_kind_for_cause("native_price"))
                    self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", closed, {})]))
                self.assertTrue(history.record("inspector", "A", "run", self._episode("open", 120, (120, 120))))
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        with closing(sqlite3.connect(arb)) as db, db:
                            db.execute("UPDATE transitions SET publication_verified=NULL")
                            db.execute("UPDATE episodes SET publication_verified=NULL")
                        self._remove_observation_fields(arb)
                        with closing(ArbHistory(str(arb), clock=lambda: 600)):
                            pass
                    pair = self._check_survival(arb, pilot, 10, 0.1, 0)
                    self.assertEqual((pair.n_market_ended, pair.lifespan_ended_sec.p50), (9, 2))
                    self.assertEqual(pair.lifespan_lower_bound_sec.p50, 20)

    def test_lane_native_stop_after_callback_uses_invalid_at(self) -> None:
        from dataclasses import replace
        from surebet import publication
        from surebet.inspector.arb_history import ArbHistory
        from surebet.inspector.tests_blocked_capture import _Clock, _check, _comp, _inp, _make_lane
        from surebet.publication_tests import NOW, TOKEN, _case, _fixture

        fixtures = {"NikeSK": _fixture("NikeSK", "1", "Alpha One", "Alpha Two", 2.1, 1.8),
                    "FortunaSK": _fixture("FortunaSK", "2", "Alpha One", "Alpha Two", 1.8, 2.1)}
        _, evidence, _, _, sb = _case(fixtures, tokens=dict.fromkeys(fixtures, TOKEN))
        clock = _Clock()
        clock.t = NOW
        hub, search, lane = _make_lane(clock)
        hub.current_fixture = lambda book, *a, **kw: (fixtures[book], NOW + 400, TOKEN)
        search._block_reason = lambda sb, ev, now, age, fam, **kw: publication.validate(
            sb, evidence, now, age, current=hub.current_fixture)
        inp = replace(_inp(NOW), family={book: book for book in fixtures})
        active, = lane.apply(_comp([(sb, False, 300.0, None)]), inp, _check(NOW))
        self.assertEqual((active["state"], active["identity_verified"], active["publication_verified"],
                          active["revalidation"]["status"]), ("active", True, False, "detected"))
        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "callback.sqlite"
            with closing(ArbHistory(str(arb), clock=clock)) as history:
                self.assertTrue(history.record("inspector", "A", "run", active))
                active.update(last_seen=NOW+5, revalidation={"status": "invalidated", "completed_at": NOW+5})
                self.assertTrue(history.record("inspector", "A", "run", active))
                fx = fixtures["NikeSK"]
                market, = fx.markets
                home, away = market.selections
                changed = replace(market, selections=(replace(home, price=2.05), away))
                fixtures["NikeSK"] = replace(fx, markets=(changed,))
                closed, = lane.revalidate(NOW+4, evidence, inp.family, lambda: {})
                self.assertEqual((closed["end_kind"], closed["end_cause"]), ("rejected", "native_price"))
                self.assertTrue(history.record("inspector", "A", "run", closed))
            with closing(sqlite3.connect(arb)) as db:
                self.assertEqual(db.execute("SELECT ended, last FROM episodes").fetchone(), (NOW+4, NOW+5))
                self.assertEqual(db.execute("SELECT at FROM transitions WHERE kind='invalidated'").fetchone(),
                                 (NOW+5,))
            for stop in (5, 4):
                with self.subTest(stop=stop):
                    with closing(sqlite3.connect(arb)) as db, db:
                        db.execute("UPDATE transitions SET at=? WHERE state='invalid'", (NOW+stop,))
                    pair = self._check_survival(arb, pilot, 1, 0, 0)
                    self.assertEqual(pair.lifespan_ended_sec.p50, 4)

    def test_native_exit_rejects_contradictory_evidence(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "contradictions.sqlite"
            mutations = (
                "UPDATE transitions SET provisional=1 WHERE state='active'",
                "UPDATE transitions SET provisional=1 WHERE state='invalid'",
                "UPDATE transitions SET identity_verified=NULL WHERE state='active'",
                "UPDATE transitions SET censored=1 WHERE state='active'",
                "UPDATE transitions SET kind='invalidated' WHERE state='active'",
                "UPDATE transitions SET end_cause='native_price' WHERE state='active'",
                "UPDATE transitions SET censored=1, group_key='different' WHERE state='invalid'",
                "UPDATE transitions SET publication_verified=1 WHERE state='invalid'",
                "UPDATE episodes SET publication_verified=1",
                "UPDATE episodes SET reason='blocked:native_price'",
                "UPDATE episodes SET group_key='different'",
                "UPDATE transitions SET at=105 WHERE state='active'",
                "UPDATE transitions SET at=103 WHERE state='invalid'",
                "UPDATE transitions SET at=99 WHERE state='active'",
            )
            rec = dict(self._episode("only", 100, (100, 100)), identity_verified=True, publication_verified=True)
            closed = dict(rec, state="invalid", invalid_at=104, last_seen=105, publication_verified=False,
                          reason="native_price", end_cause="native_price", end_kind="rejected")
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", closed, {})]))
            for i, statement in enumerate(mutations):
                with self.subTest(statement=statement):
                    copy = Path(td) / f"case-{i}.sqlite"
                    with closing(sqlite3.connect(arb)) as src, closing(sqlite3.connect(copy)) as db, db:
                        src.backup(db)
                        db.execute("UPDATE transitions SET at=104 WHERE state='invalid'")
                        db.execute(statement)
                    snap = extract_from_local_sqlite(copy, pilot)
                    self._assert_parity(copy, pilot, None, snap)
                    self.assertEqual(snap.filter_funnel["market_ended"], 0)
                    self.assertEqual(snap.filter_funnel["right_censored"], 0)

    def test_native_exit_requires_same_verified_active_episode_even_at_zero(self) -> None:
        from surebet.inspector.arb import _end_kind_for_cause
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "rejected.sqlite"
            rows = []
            for key, cause in (("loss", "native_price"), ("blocked", "native_price"),
                               ("unpublished", "native_price"), ("unverified", "native_price"),
                               ("alone", "native_price"), ("unrelated", "native_header"),
                               ("missing", "native_missing"), ("invalid", "native_invalid"),
                               ("gap", "native_unavailable"), ("explicit", "native_price"),
                               ("wrong_selection", "native_price"), ("blocked_reason", "native_price")):
                rec = dict(self._episode(key, 100, (100, 100)), identity_verified=key != "unverified",
                           publication_verified=key != "unpublished")
                if key not in ("blocked", "alone"):
                    rows.append(("A", "run", rec, {}))
                closed = dict(rec, state="invalid", invalid_at=100, publication_verified=False,
                              reason=cause, end_cause=cause, end_kind=_end_kind_for_cause(cause),
                              censored=key == "explicit")
                if key == "blocked":
                    closed.update(preliminary=True, reason="blocked:native_price", identity_verified=False,
                                  revalidation={"status": "invalidated", "reason": "blocked:native_price"})
                if key == "blocked_reason":
                    closed["reason"] = "blocked:native_price"
                if key == "wrong_selection":
                    closed["legs"] = [dict(leg, selection_id="other") for leg in rec["legs"]]
                rows.append(("A", "run", closed, {}))
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.write(rows))
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        self._remove_observation_fields(arb)
                    snap = extract_from_local_sqlite(arb, pilot)
                    self._assert_parity(arb, pilot, None, snap)
                    pair = snap.pair_stats["FortunaSK", "NikeSK"]
                    self.assertEqual((pair.n_market_ended, pair.lifespan_ended_sec.p50), (2, 0))
                    self.assertEqual((pair.survival_at_prep_exec.n, pair.survival_at_prep_exec.rate), (2, 0))
                    self.assertEqual(snap.filter_funnel["feed_gap"], 1)
                    self.assertEqual(snap.filter_funnel["native_price_offer_lost"], 2)
                    self.assertEqual(pair.n_right_censored, 2)
                    self.assertEqual(pair.n_instant_rejected_or_stale, 8)
            # Old exports without transition evidence cannot prove prior admission.
            with closing(sqlite3.connect(arb)) as db, db:
                db.execute("DROP TABLE transitions")
            snap = extract_from_local_sqlite(arb, pilot)
            self._assert_parity(arb, pilot, None, snap)
            self.assertEqual(snap.filter_funnel["market_ended"], 0)

    def test_interior_sample_excludes_censors_strictly_before_horizon(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        km = KaplanMeierCurve([(1, False)] * 95 + [(3, True)] * 2 + [(20, False)] * 3)
        self.assertEqual(km.survival_ci_at(1).n, 100)
        for horizon in (3, 5, 20):
            ci = km.survival_ci_at(horizon)
            self.assertEqual((ci.k, ci.n, ci.rate, ci.low_sample), (3, 5, 0.6, True))
        self.assertEqual(km.survival_ci_at(21), wilson_ci(0, 0))
        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "interior.sqlite"
            rows = []
            for i in range(100):
                stamp = 101 if i < 97 else 120
                rec = self._episode(str(i), stamp, (stamp, stamp))
                if 95 <= i < 97:
                    rec.update(state="invalid", invalid_at=103, end_kind="ended", end_cause="price_changed")
                rows.append(("A", "run", rec, {}))
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.write(rows))
            pair = self._check_survival(arb, pilot, 5, 0.6, 0)
            self.assertEqual(pair.survival_at_prep_exec, km.survival_ci_at(5))
            self.assertEqual(pair.survival_at_total_horizon, km.survival_ci_at(5))

    def test_positive_early_censors_do_not_tighten_zero_survival(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "risk.sqlite"
            rows = []
            for i in range(100):
                rec = self._episode(str(i), 101, (101, 101))
                if i < 5:
                    rec.update(state="invalid", invalid_at=102, end_kind="ended", end_cause="price_changed")
                rows.append(("A", "run", rec, {}))
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.write(rows))
            pair = self._check_survival(arb, pilot, 5, 0, 0)
            self.assertEqual(pair.n_right_censored, 95)
            self.assertEqual(pair.survival_at_prep_exec, wilson_ci(0, 5))
            self.assertIsNone(pair.cond_survive_leg2_gap)
            self.assertEqual(pair.hazard_per_sec, 0.25)

    def test_unsupported_censors_never_dilute_immediate_losses_or_confidence(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        for events, delay in ((10, 0), (5, 2), (0, 0)):
            with tempfile.TemporaryDirectory() as td:
                _, pilot, _ = self._seed_dbs(Path(td))
                arb = Path(td) / "gaps.sqlite"
                rows = []
                for i in range(100):
                    cause = "price_changed" if i < events else (
                        "censored_close", "stream_unavailable", "unknown", None)[i % 4]
                    end = 100 + delay if i < events else 130
                    rec = self._episode(str(i), 100, (100, 100))
                    if i % 2:
                        rec["revalidation"] = {"status": "detected"}
                    if cause:
                        rec.update(state="invalid", invalid_at=end, end_kind="ended", end_cause=cause,
                                   censored=cause == "censored_close")
                    rows.append(("A", "run", rec, {}))
                with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                    self.assertTrue(history.write(rows))
                for legacy in (False, True):
                    with self.subTest(events=events, legacy=legacy):
                        if legacy:
                            self._remove_observation_fields(arb)
                        pair = self._check_survival(arb, pilot, events, 0 if events else None, 100-events)
                        self.assertEqual((pair.n_market_ended, pair.n_right_censored), (events, 100-events))
                        self.assertTrue(pair.survival_at_prep_exec.low_sample)
                        self.assertIsNone(pair.survival_lower_bound_at_prep)
                        if events == 5:
                            self.assertAlmostEqual(pair.survival_at_prep_exec.ci_high, 0.4344824648)
                        if not events:
                            self.assertIsNone(pair.survival_at_prep_exec.ci_high)
                            self.assertIsNone(pair.cond_survive_leg2_gap)

    def test_gap_censors_at_minimum_selection_stamp_without_extrapolation(self) -> None:
        from surebet.analytics.ev_simulator import build_sim_params_for_direction
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "short.sqlite"
            rec = self._episode("short", 105, (102, 104))
            gap = dict(rec, state="invalid", invalid_at=140, last_seen=140, end_kind="ended",
                       end_cause="stream_unavailable", revalidation={"status": "invalidated"})
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", gap, {})]))
            pair = self._check_survival(arb, pilot, 0, None, 0)
            self.assertEqual(pair.lifespan_lower_bound_sec.p50, 2)
            self.assertEqual(pair.lifespan_all_sec.p50, 2)
            self.assertIsNone(pair.survival_lower_bound_at_prep)
            self.assertIsNone(pair.survival_at_prep_exec.ci_high)
            self.assertIsNone(pair.cond_survive_leg2_gap)
            self.assertEqual(pair.hazard_per_sec, 0.25)
            snap = extract_from_local_sqlite(arb, pilot)
            self.assertEqual(snap.filter_funnel["hazard_stress_pairs"], len(SK_PAIRS_15))
            self.assertEqual(build_sim_params_for_direction("FortunaSK", "NikeSK", snap).leg2_hazard_per_sec, 0.25)

    def test_gap_hazard_needs_a_supported_denominator_and_endpoint(self) -> None:
        from surebet.analytics.telemetry import _pair_survival_metrics

        for observations, expected in (
            ([(1, True), (3, False)], (None, 0.25)),  # positive plateau without support
            ([(1, True)], (None, 0.25)),              # no survivors at gap entry
            ([(4, True)], (0.0, 0.25)),              # observed loss within the gap
            ([(4, True), (6, False)], (0.5, math.log(2) / 3)),
        ):
            with self.subTest(observations=observations):
                result = _pair_survival_metrics(observations, [], 5, 6, 3)
                self.assertEqual(result[-2:], expected)

    def test_cached_selection_cannot_move_to_job_completion(self) -> None:
        from surebet.inspector.arb_history import ArbHistory, _list_summary

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "cache.sqlite"
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                for i, (stamps, completed, want) in enumerate((
                    ((96, 96), 125, None), ((99.9, 108), 120, None),
                    ((100, 108), 120, 100), ((100.1, 108), 120, 100.1),
                )):
                    rec = self._episode(str(i), completed, stamps)
                    first, second = rec["revalidation"]["legs"]
                    first["native_valid_until"] = second["native_valid_until"] = 150
                    if i:
                        second["status"] = "refreshed"
                    with self.subTest(stamps=stamps):
                        self.assertEqual(_list_summary(rec)["last_pair_confirmed_at"], want)
                    self.assertTrue(history.record("inspector", "A", "run", rec))
            pair = self._check_survival(arb, pilot, 0, None, 3)
            self.assertAlmostEqual(pair.lifespan_lower_bound_sec.p50, 0.1)
            self._remove_observation_fields(arb)
            # Legacy summaries lack selection stamps and last was advanced by
            # the callback itself. Recovery must not turn it into an observation.
            self._check_survival(arb, pilot, 0, None, 4)
            with closing(ArbHistory(str(arb), clock=lambda: 600)):
                pass
            pair = self._check_survival(arb, pilot, 0, None, 3)
            self.assertAlmostEqual(pair.lifespan_lower_bound_sec.p50, 0.1)

    def test_followup_requires_source_stamps_even_after_later_scan_and_restart(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "scan.sqlite"
            cases = ("cached", "absent", "detected", "duplicate", "foreign", "future", "bad", "valid")
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                for key in cases:
                    rec = self._episode(key, 120, (96, 96) if key == "cached" else (114, 118))
                    rv = rec["revalidation"]
                    first, second = rv["legs"]
                    first["native_valid_until"] = second["native_valid_until"] = 150
                    if key == "absent":
                        rec.pop("revalidation")
                    elif key == "detected":
                        rec["revalidation"] = {"status": "detected"}
                    elif key == "duplicate":
                        rv["legs"] = [first, first]
                    elif key == "foreign":
                        rv["opp_key"] = "other"
                    elif key == "future":
                        first["selection_confirmed_at"] = 121
                    elif key == "bad":
                        first["selection_confirmed_at"] = "114"
                    self.assertTrue(history.record("inspector", "A", "run", rec))
                    self.assertTrue(history.record("inspector", "A", "run", dict(rec, last_seen=125)))
            pair = self._check_survival(arb, pilot, 1, 1, 7)
            self.assertEqual((pair.lifespan_lower_bound_sec.n, pair.lifespan_lower_bound_sec.p50), (1, 14))
            self._remove_observation_fields(arb)
            with self.subTest(state="active"):
                pair = self._check_survival(arb, pilot, 0, None, 8)
                self.assertEqual(pair.lifespan_lower_bound_sec.n, 0)
            with closing(ArbHistory(str(arb), clock=lambda: 600)):
                pass
            with self.subTest(state="interrupted"):
                pair = self._check_survival(arb, pilot, 1, 1, 7)
                self.assertEqual((pair.lifespan_lower_bound_sec.n, pair.lifespan_lower_bound_sec.p50), (1, 14))

    def test_corrupt_summary_cannot_supply_a_pair_observation(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "malformed.sqlite"
            with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                self.assertTrue(history.record("inspector", "A", "run", self._episode("a", 120, (120, 120))))
            with closing(sqlite3.connect(arb)) as db:
                blob, = db.execute("SELECT latest_summary FROM episodes").fetchone()
                summary = json.loads(zlib.decompress(blob))
                first, second = summary["legs"]
                for stamp, legs in (("119", [first, second]), (99, [first, second]), (121, [first, second]),
                                    (119, [first, first]), (119, [first, dict(second, outcome="other")])):
                    with self.subTest(stamp=stamp, duplicate=first == legs[1]):
                        altered = dict(summary, last_pair_confirmed_at=stamp, legs=legs)
                        db.execute("UPDATE episodes SET latest_summary=?", (_zblob(altered),))
                        db.commit()
                        self._check_survival(arb, pilot, 0, None, 1)

    def test_current_selection_needs_a_bound_fresh_pair(self) -> None:
        from surebet.inspector.arb_history import _list_summary
        from surebet.inspector.revalidator import _opp_fingerprint

        rec = self._episode("fresh", 103, (101, 102))
        rv = rec["revalidation"]
        first, second = rv["legs"]
        rv["fingerprint"] = _opp_fingerprint(rec)
        self.assertEqual(_list_summary(rec)["last_pair_confirmed_at"], 101)
        mixed = dict(rv, legs=[first, dict(second, status="refreshed")])
        self.assertEqual(_list_summary(dict(rec, revalidation=mixed))["last_pair_confirmed_at"], 101)
        self.assertEqual([p["selection_confirmed_at"] for p in rv["legs"]], [101, 102])
        self.assertEqual([leg["updated"] for leg in rec["legs"]], [101, 102])
        null_profit = dict(rv, confirmed_profit=None)
        self.assertIsNone(_list_summary(dict(rec, profit=21, revalidation=null_profit))["last_pair_confirmed_at"])
        self.assertEqual(_list_summary(dict(rec, revalidation=null_profit))["last_pair_confirmed_at"], 101)
        for change in (dict(status="invalidated"), dict(episode_since=99), dict(opp_key="other"),
                       dict(quotes_fresh=False), dict(completed_at=104), dict(requested_at=104),
                       dict(completed_at=99), dict(force_fresh=True), dict(legs=[first, first]),
                       dict(fingerprint="other"), dict(requested_at=99), dict(confirmed_profit=21)):
            with self.subTest(fields=tuple(change)):
                self.assertIsNone(_list_summary(dict(rec, revalidation=dict(rv, **change)))["last_pair_confirmed_at"])
        for change in (dict(price=2.2), dict(selection_id="other"), dict(source="other"),
                       dict(fixture_id="other"), dict(native_role="other"), dict(status="invalidated"),
                       dict(status="stale_after_refresh"), dict(selection_confirmed_at=104),
                       dict(selection_confirmed_at=None), dict(quote_updated_at=100), dict(confirmed_at=102),
                       dict(native_valid_until=101), dict(selection_confirmed_at=50, confirmed_at=50,
                                                           quote_updated_at=50, native_valid_until=120)):
            with self.subTest(fields=tuple(change)):
                bad = dict(rv, legs=[dict(first, **change), second])
                self.assertIsNone(_list_summary(dict(rec, revalidation=bad))["last_pair_confirmed_at"])
        self.assertIsNone(_list_summary(dict(rec, invalid_at=101))["last_pair_confirmed_at"])

    def test_current_episode_stamps_do_not_override_conflicting_proof(self) -> None:
        from surebet.inspector.arb_history import _list_summary

        rec = self._episode("current", 104, (101, 103))
        rv = rec["revalidation"]
        first, second = rv["legs"]
        self.assertEqual(_list_summary(rec)["last_pair_confirmed_at"], 101)
        for change in (dict(native_valid_until=103), dict(confirmed_at=102),
                       dict(quote_updated_at=102), dict(status="invalidated")):
            with self.subTest(fields=tuple(change)):
                bad = dict(rv, legs=[dict(first, **change), second])
                self.assertIsNone(_list_summary(dict(rec, revalidation=bad))["last_pair_confirmed_at"])

    def test_interruption_cannot_invent_legacy_observations_across_recovery(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        for old_interruption in (True, False):
            with self.subTest(old_interruption=old_interruption), tempfile.TemporaryDirectory() as td:
                _, pilot, _ = self._seed_dbs(Path(td))
                arb = Path(td) / "restart.sqlite"
                with closing(ArbHistory(str(arb), clock=lambda: 500)) as history:
                    rec = dict(self._episode("legacy", 120, (100, 100)), revalidation={"status": "detected"})
                    loss = dict(rec, key="loss", state="invalid", last_seen=102, invalid_at=102,
                                end_kind="ended", end_cause="price_changed")
                    self.assertTrue(history.write([("A", "run", rec, {}), ("A", "run", loss, {})]))
                    if old_interruption:
                        history.interrupt_run("run", "stop")
                self._remove_observation_fields(arb)
                with closing(ArbHistory(str(arb), clock=lambda: 600)) as history:
                    # A new-format detection with no follow-up must stay unsupported on restart.
                    self.assertTrue(history.record("inspector", "A", "next", dict(rec, key="new")))
                    history.interrupt_run("next", "stop")
                pair = self._check_survival(arb, pilot, 1, 0, 2)
                self.assertEqual(pair.lifespan_lower_bound_sec.n, 0)

    def test_legacy_price_exit_survives_writer_timestamp_clamp(self) -> None:
        # A legacy summary omits the confirmation field. The old writer stored
        # last=max(last_seen, invalid_at), even when the price ended earlier.
        with tempfile.TemporaryDirectory() as td:
            arb, pilot, _ = self._seed_dbs(Path(td))
            for delay, first_only in ((0, False), (20, False), (0, True)):
                with self.subTest(delay=delay, first_only=first_only):
                    with closing(sqlite3.connect(arb)) as db, db:
                        db.execute("UPDATE episodes SET ended=since+2, last=since+2+?, state='invalid' "
                                   "WHERE end_kind='ended'", (delay,))
                        if first_only:
                            db.execute("UPDATE episodes SET latest_summary=? WHERE end_kind='ended'",
                                       (_zblob({"legs": []}),))
                    snap = extract_from_local_sqlite(arb, pilot)
                    self._assert_parity(arb, pilot, None, snap)
                    pair = snap.pair_stats["FortunaSK", "NikeSK"]
                    self.assertEqual((pair.n_market_ended, pair.n_right_censored), (1, 1))
                    self.assertEqual(snap.scanner_crosscheck["median_dur_ended_sec"], 2)
                    self.assertEqual(pair.lifespan_ended_sec.p50, 2)
                    self.assertEqual((pair.lifespan_lower_bound_sec.n, pair.lifespan_lower_bound_sec.p50),
                                     (1, 20))  # only the active row has a confirmed pair
                    self.assertEqual(pair.survival_at_prep_exec.rate, 0.5)
                    self.assertEqual(pair.survival_at_prep_exec.n, 2)
                    self.assertEqual(pair.survival_at_total_horizon.rate, 0.5)
                    self.assertIsNone(pair.survival_lower_bound_at_prep)
                    self.assertEqual(snap.filter_funnel["km_excluded"], 0)

    def test_mixed_legacy_and_confirmed_episode_risk_sets(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            _, pilot, _ = self._seed_dbs(Path(td))
            arb = Path(td) / "mixed.sqlite"
            history = ArbHistory(str(arb), clock=lambda: 1000)
            try:
                # The same key recurs. Keep the two newest closed episodes in
                # the new format, one with proof and the other explicitly null.
                for since, cause, end in ((100, "price_changed", 2), (200, "below_threshold", 8),
                                          (300, "stream_unavailable", 30), (400, "censored_close", 30),
                                          (500, "native_unavailable", 30), (600, "price_changed", 3),
                                          (700, None, None)):
                    legs = [dict(bookmaker=book, outcome=side) for book, side in
                            (("NikeSK", "home"), ("FortunaSK", "away"))]
                    if since == 500:
                        legs = [dict(leg, confirmed_at=since+5+i) for i, leg in enumerate(legs)]
                    if since == 700:
                        legs = [dict(leg, confirmed_at=720) for leg in legs]
                    rec = dict(key="same", active_since=since, last_seen=since+(20 if not cause else 1),
                               sport="soccer", market="h2h", state="active", profit=2, legs=legs)
                    if since == 500:
                        rec["last_seen"] = since+7
                    self.assertTrue(history.record("inspector", "A", "run", rec))
                    if cause:
                        closed = dict(rec, state="invalid", invalid_at=since+end, end_kind="ended",
                                      end_cause=cause, censored=cause == "censored_close",
                                      legs=[dict(leg, confirmed_at=None) for leg in legs])
                        self.assertTrue(history.record("inspector", "A", "run", closed))
            finally:
                history.close()

            def legacy(blob):
                summary = json.loads(zlib.decompress(blob))
                del summary["last_pair_confirmed_at"], summary["censored"]
                return _zblob(summary)

            with closing(sqlite3.connect(arb)) as db, db:
                rows = db.execute("SELECT id, since, last, ended, first_summary, latest_summary "
                                  "FROM episodes ORDER BY since").fetchall()
                self.assertEqual([(r[1], r[2], r[3]) for r in rows], [
                    (100, 102, 102), (200, 208, 208), (300, 330, 330), (400, 430, 430),
                    (500, 530, 530), (600, 603, 603), (700, 720, None)])
                db.executemany("UPDATE episodes SET first_summary=?, latest_summary=? WHERE id=?",
                               [(legacy(first), legacy(latest), eid)
                                for eid, since, _, _, first, latest in rows if since not in (500, 600, 700)])
            snap = extract_from_local_sqlite(arb, pilot)
            self._assert_parity(arb, pilot, None, snap)
            pair = snap.pair_stats["FortunaSK", "NikeSK"]
            self.assertEqual((pair.n_all_2leg, pair.n_market_ended, pair.n_right_censored), (7, 3, 4))
            self.assertEqual(snap.filter_funnel["feed_gap"], 2)
            self.assertEqual((pair.lifespan_lower_bound_sec.n, pair.lifespan_lower_bound_sec.min_val,
                              pair.lifespan_lower_bound_sec.max_val), (2, 5, 20))
            # Five at risk: losses at 2s and 3s (including episode 600), then
            # censor at 5s, loss at 8s, censor at 20s. Two unsupported closes.
            self.assertEqual(snap.filter_funnel["km_excluded"], 2)
            self.assertEqual(pair.survival_at_prep_exec.n, 5)
            self.assertAlmostEqual(pair.survival_at_prep_exec.rate, 0.60)
            self.assertAlmostEqual(pair.survival_at_total_horizon.rate, 0.30)
            for groups in (snap.sport_stats, snap.market_family_stats):
                group, = (g for g in groups if g.n_all_2leg)
                self.assertAlmostEqual(group.survival_at_6s, 0.60)
                self.assertAlmostEqual(group.survival_at_12s, 0.30)

    def test_scanner_price_exit_also_counts_in_inspector(self) -> None:
        from surebet.inspector.arb_history import PRICE_MOVED_CAUSE

        with tempfile.TemporaryDirectory() as td:
            arb, pilot, _ = self._seed_dbs(Path(td))
            with closing(sqlite3.connect(arb)) as db, db:
                db.execute("UPDATE episodes SET end_cause=? WHERE end_kind='ended'", (PRICE_MOVED_CAUSE,))
            snap = extract_from_local_sqlite(arb, pilot)
            self._assert_parity(arb, pilot, None, snap)
            self.assertEqual(snap.scanner_crosscheck["market_ended"], 1)
            self.assertEqual(snap.scanner_crosscheck["right_censored"], 0)
            self.assertEqual(snap.filter_funnel["market_ended"], 1)
            self.assertEqual(snap.filter_funnel["right_censored"], 1)
            self.assertEqual(snap.pair_stats["FortunaSK", "NikeSK"].survival_at_prep_exec.n, 2)

    def test_preparation_and_hedging_are_disjoint_by_direction(self) -> None:
        from surebet.execution.pilot_outcome import classify_attempt, summarize_outcomes

        dry = classify_attempt({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE"})
        hedge = classify_attempt({"mode": "LIVE", "status": "HEDGED"})
        self.assertNotEqual(dry["category"], hedge["category"])
        self.assertEqual(classify_attempt({"mode": "DRY_RUN", "status": "HEDGED"})["code"], "mode_mismatch")
        summary = summarize_outcomes([dry, hedge])
        self.assertEqual((summary["dry_run_complete"], summary["hedged"]), (1, 1))
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(summary["dry_run_attempts"], 1)
        with tempfile.TemporaryDirectory() as td:
            arb, pilot, _ = self._seed_dbs(Path(td))
            with closing(sqlite3.connect(pilot)) as db, db:
                db.execute("DELETE FROM pilot_attempts")
                db.executemany("INSERT INTO pilot_attempts (mode, status, leg1_bookmaker, leg2_bookmaker, "
                               "started_at, finished_at, market) VALUES (?,?,?,?,100,102,'h2h')", [
                    ("DRY_RUN", "DRY_RUN_COMPLETE", "FortunaSK", "NikeSK"),
                    ("LIVE", "HEDGED", "NikeSK", "FortunaSK"),
                    ("LIVE", "ABORTED", "FortunaSK", "NikeSK"),
                    ("DRY_RUN", "ABORTED", "NikeSK", "FortunaSK"),
                    ("LIVE", "STORNO_CONFIRMED", "NikeSK", "FortunaSK"),
                ])
                db.executemany("INSERT INTO pilot_attempts (mode, status, leg1_bookmaker, leg2_bookmaker, "
                               "anomaly_code) VALUES ('LIVE','MANUAL_INTERVENTION_REQUIRED','FortunaSK','NikeSK',?)",
                               [("leg2_unhedged_partial",), ("crash_recovery_uncertain",)])
            snap = extract_from_local_sqlite(arb, pilot)
            pair = snap.pair_stats["FortunaSK", "NikeSK"]
            self.assertEqual((pair.pilot_attempts_n, pair.pilot_completed_n), (2, 1))
            by_dir = snap.failure_breakdown["by_direction"]
            ab, ba = by_dir["FortunaSK__NikeSK"], by_dir["NikeSK__FortunaSK"]
            self.assertEqual(ab["DRY_RUN"]["dry_run_complete"], 1)
            self.assertEqual(ab["LIVE"].get("hedged", 0), 0)
            self.assertEqual(ab["LIVE"].get("leg2_unhedged_partial"), 1)
            self.assertEqual(ab["LIVE"].get("uncertain"), 1)
            self.assertEqual(ba["LIVE"]["hedged"], 1)
            self.assertEqual(ba["LIVE"]["storno_confirmed"], 1)
            self.assertEqual(ba["DRY_RUN"].get("dry_run_complete", 0), 0)
            self.assertEqual(ba["LIVE"]["finished"], 2)
            self.assertEqual(ba["LIVE"]["elapsed_sec"]["p99"], 2)
            self.assertEqual(ba["LIVE"]["by_market"]["h2h"]["hedged"], 1)
            self._assert_parity(arb, pilot, None, snap)

    def test_confirmed_selection_stamps_bind_both_legs_and_episode(self) -> None:
        from surebet.inspector.arb_history import _list_summary

        legs = [dict(bookmaker=book, fixture="fixture", market_id="m", selection_id=side,
                     outcome=side, price="2.10", source="synthetic")
                for book, side in (("NikeSK", "home"), ("FortunaSK", "away"))]
        proofs = [dict(leg, fixture_id="fixture", selection_confirmed_at=104+i)
                  for i, leg in enumerate(legs)]
        rv = dict(status="confirmed", quotes_fresh=True, episode_since=100, completed_at=109, legs=proofs[::-1])
        rec = dict(active_since=100, last_seen=110, legs=legs, revalidation=rv)
        self.assertEqual(_list_summary(rec)["last_pair_confirmed_at"], 104)
        for bad in (dict(rv, episode_since=99), dict(rv, legs=proofs[:1]),
                    dict(rv, legs=[proofs[0], proofs[0]]), dict(rv, status="invalid"), dict(rv, quotes_fresh=False),
                    dict(rv, legs=[proofs[0], dict(proofs[1], selection_id="other")]),
                    dict(rv, legs=[proofs[0], dict(proofs[1], selection_confirmed_at=110)])):
            self.assertIsNone(_list_summary(dict(rec, revalidation=bad))["last_pair_confirmed_at"])

    def test_censored_close_and_missing_feed_are_not_price_loss(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            arb, pilot, _ = self._seed_dbs(Path(td))
            for cause in ("censored_close", "stream_unavailable", "unknown", "closed"):
                with closing(sqlite3.connect(arb)) as db, db:
                    db.execute("UPDATE episodes SET end_cause=?, last=ended WHERE end_kind='ended'", (cause,))
                snap = extract_from_local_sqlite(arb, pilot)
                self.assertEqual(snap.filter_funnel["market_ended"], 0)
                self.assertEqual(snap.filter_funnel["right_censored"], 2)
                self.assertEqual(snap.filter_funnel.get("feed_gap"), int(cause == "stream_unavailable"))
                self.assertEqual(snap.scanner_crosscheck["market_ended"], 0)
                self.assertEqual(snap.scanner_crosscheck["right_censored"], 1)
                pair = snap.pair_stats["FortunaSK", "NikeSK"]
                self.assertEqual(pair.lifespan_ended_sec.n, 0)
                self.assertEqual(pair.lifespan_lower_bound_sec.n, 1)  # only active observation
                self.assertIsNone(pair.cond_survive_leg2_gap)
                self._assert_parity(arb, pilot, None, snap)

    def test_same_key_distinct_episodes_keep_last_two_selection_confirmation(self) -> None:
        from surebet.inspector.arb_history import ArbHistory

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, pilot, _ = self._seed_dbs(tmp)
            arb = tmp / "history.sqlite"
            history = ArbHistory(str(arb), clock=lambda: 500)
            try:
                for since, offset, cause in ((100, 4, "censored_close"), (200, 8, "quote_price_changed")):
                    rec = dict(key="same", active_since=since, first_seen=since, last_seen=since+10,
                               sport="soccer", market="h2h", state="active", profit=2,
                               legs=[dict(bookmaker="NikeSK", outcome="home", confirmed_at=since+offset),
                                     dict(bookmaker="FortunaSK", outcome="away", confirmed_at=since+9)])
                    closed = dict(rec, state="invalid", invalid_at=since+50, end_kind="ended",
                                  end_cause=cause, legs=[dict(l, confirmed_at=None) for l in rec["legs"]])
                    self.assertTrue(history.write([("test", "run", rec, {}), ("test", "run", closed, {})]))
            finally:
                history.close()
            snap = extract_from_local_sqlite(arb, pilot)
            pair = snap.pair_stats["FortunaSK", "NikeSK"]
            self.assertEqual((pair.n_all_2leg, pair.n_market_ended, pair.n_right_censored), (2, 1, 1))
            self.assertEqual((pair.lifespan_lower_bound_sec.min_val, pair.lifespan_lower_bound_sec.max_val), (4, 8))
            self.assertEqual(pair.lifespan_ended_sec.p50, 50)
            self._assert_parity(arb, pilot, None, snap)

    def test_extract_from_local_sqlite_and_roundtrip_and_remote_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmpdir = Path(td)
            arb_db, pilot_db, seen_path = self._seed_dbs(tmpdir, confirmed_exit=True)
            snap = extract_from_local_sqlite(arb_db, pilot_db, seen_jsonl=seen_path)

            # Funnel & exclusions
            self.assertEqual(snap.filter_funnel["total_inspector_episodes"], 6)
            self.assertEqual(snap.filter_funnel["two_book_sk_episodes"], 5)
            self.assertEqual(snap.filter_funnel["strict_2leg_sk_episodes"], 4)
            self.assertEqual(snap.filter_funnel["market_ended"], 1)
            self.assertEqual(snap.filter_funnel["right_censored"], 1)
            self.assertEqual(snap.filter_funnel["instant_rejected_or_stale"], 2)
            self.assertEqual(snap.filter_funnel["identity_verified_2leg"], 3)

            # Scanner and seen_jsonl crosschecks separate from inspector
            self.assertEqual(snap.scanner_crosscheck["total_scanner_episodes"], 1)
            self.assertEqual(snap.scanner_crosscheck["strict_2leg_sk_episodes"], 1)
            self.assertAlmostEqual(snap.scanner_crosscheck["median_dur_ended_sec"], 14.0)
            self.assertTrue(snap.seen_jsonl_crosscheck["present"])
            self.assertEqual(snap.seen_jsonl_crosscheck["line_count"], 2)
            self.assertEqual(snap.seen_jsonl_crosscheck["sk_2leg_count"], 1)

            # All 6 books & all 15 pairs populated even with n == 0
            self.assertEqual(set(snap.bookmaker_latencies.keys()), set(SK_BOOKMAKERS))
            self.assertEqual(set(snap.pair_stats.keys()), set(SK_PAIRS_15))

            # Exact overlap days: FortunaSK [0, 6d+1s], NikeSK [2d, 6d+1s] => 4d + 1s
            fn_pair = snap.pair_stats[("FortunaSK", "NikeSK")]
            self.assertAlmostEqual(fn_pair.overlap_days, 4.0 + 1.0 / 86_400.0, places=6)
            self.assertEqual(fn_pair.n_all_2leg, 3)
            self.assertEqual(fn_pair.n_market_ended, 1)
            self.assertEqual(fn_pair.n_right_censored, 1)
            self.assertEqual(fn_pair.n_instant_rejected_or_stale, 1)
            self.assertAlmostEqual(fn_pair.freq_per_day_market, 1.0 / fn_pair.overlap_days, places=6)
            self.assertAlmostEqual(fn_pair.lifespan_ended_sec.p50 or 0.0, 10.0, places=6)
            self.assertAlmostEqual(fn_pair.lifespan_lower_bound_sec.p50 or 0.0, 14.0, places=6)
            self.assertAlmostEqual(fn_pair.avg_leg1_stake_share, (0.4 + 0.5 + 0.5) / 3.0, places=6)
            # lockup_hours: (2.0 + 2.0 + 0.5)=4.5 and (1.0 + 2.0 + 0.5)=3.5
            self.assertAlmostEqual(fn_pair.lockup_hours.mean or 0.0, 4.0, places=6)
            self.assertEqual(fn_pair.roi_above_thresholds["1.0"], 2)
            self.assertEqual(fn_pair.roi_above_thresholds["2.0"], 1)
            self.assertEqual(fn_pair.roi_above_thresholds["3.0"], 0)

            # Bookmaker odds-down rate: FortunaSK went 2.10 -> 2.05 (1 down / 4 strict 2-leg episodes)
            fort_lat = snap.bookmaker_latencies["FortunaSK"]
            self.assertEqual(fort_lat.arb_history_odds_down_rate.k, 1)
            self.assertEqual(fort_lat.arb_history_odds_down_rate.n, 4)
            self.assertEqual(fort_lat.stage_medians_ms["open_match_done_ms"], 900.0)
            self.assertEqual(snap.bookmaker_latencies["NikeSK"].odds_shifted_rate.k, 2)
            self.assertEqual(snap.bookmaker_latencies["NikeSK"].odds_shifted_rate.n, 3)

            # Zero-episode pair has safe zero overlap & freq
            empty_pair = snap.pair_stats[("MonacoBetSK", "Synottip")]
            self.assertEqual(empty_pair.n_all_2leg, 0)
            self.assertEqual(empty_pair.freq_per_day_market, 0.0)
            self.assertIsNone(empty_pair.cond_survive_leg2_gap)

            # Global waterfall quote age at detect: [3000, 4000, 4000] => p50=4000
            self.assertAlmostEqual(snap.global_waterfall_ms["quote_age_at_detect_ms"].p50 or 0.0, 4000.0)

            # Failure breakdown excludes Stake & sanitizes balance numbers
            self.assertEqual(snap.failure_breakdown["excluded_non_sk_attempts"], 1)
            self.assertEqual(snap.failure_breakdown["summary"]["total"], 3)
            self.assertEqual(snap.failure_breakdown["summary"]["completed"], 1)
            self.assertEqual(snap.failure_breakdown["by_code"]["insufficient_balance"], 1)
            self.assertEqual(snap.failure_breakdown["by_code"]["odds_dropped"], 1)

            # Zero PII anywhere in JSON (no secret DB rows, emails, cookies, balances, match names)
            serialized = json.dumps(snap.to_dict(), ensure_ascii=False)
            self.assertEqual(assert_zero_pii_text(serialized), [])
            for forbidden in (
                "987654", "DO_NOT_READ", "leak@example.org", "SECRET_HOME",
                "SECRET_MATCH", "TICKET_99", "SECRET_DIR", "0<600", "secret@example.org",
            ):
                self.assertNotIn(forbidden, serialized)

            # Round-trip persistence
            out_path = tmpdir / "snapshot.json"
            save_snapshot_json(snap, out_path)
            loaded = load_snapshot_json(out_path)
            self.assertEqual(loaded.filter_funnel, snap.filter_funnel)
            self.assertEqual(loaded.pair_stats[("FortunaSK", "NikeSK")], fn_pair)

            self._assert_parity(arb_db, pilot_db, seen_path, snap)


if __name__ == "__main__":
    unittest.main()
