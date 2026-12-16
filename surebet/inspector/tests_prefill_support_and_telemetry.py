"""Unit a HTTP testy pre verzovanú maticu podpory (Idea #6), bezpečnú lokálnu
telemetriu (Idea 5.4) a serverové napojenie prep lifecycle (`server.py`).
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest

from surebet.inspector import prefill_support
from surebet.inspector.prefill_telemetry import (
    MAX_POST_BYTES,
    PrefillTelemetryStore,
    TelemetryValidationError,
    telemetry_path_for,
    validate_telemetry_payload,
)
from surebet.inspector.server import make_server


class PrefillSupportMatrixTests(unittest.TestCase):
    def test_export_matrix_schema_and_honest_defaults(self):
        matrix = prefill_support.export_matrix()
        self.assertEqual(matrix["schema"], prefill_support.SCHEMA_VERSION)
        self.assertEqual(matrix["version"], prefill_support.MATRIX_VERSION)
        self.assertEqual(matrix["helper_min_version"], prefill_support.HELPER_MIN_VERSION)
        self.assertEqual(
            matrix["bookmakers"],
            ["FortunaSK", "NikeSK", "Tipos", "Synottip", "TipsportSK", "Stake", "MonacoBetSK"],
        )
        self.assertIs(matrix["profile_empty_slip_click_default"], False)
        self.assertIs(matrix["stake_input_prefill_default"], False)
        self.assertGreater(len(matrix["entries"]), 20)

        for entry in matrix["entries"]:
            # Opt-in prepínače pre prázdny tiket aj predvyplnenie vkladu sú predvolene vypnuté.
            self.assertIs(entry["profile_empty_slip_click"], False)
            self.assertIs(entry["stake_input_prefill"], False)
            self.assertEqual(entry["version"], prefill_support.MATRIX_VERSION)
            self.assertEqual(entry["last_verified"], entry["last_verified_date"])
            if entry["prefill"]:
                self.assertIsNotNone(entry["last_verified"])
                self.assertTrue(entry["open"])
            else:
                # Žiadne vymyslené last_verified dátumy pri neoverených položkách.
                self.assertIsNone(entry["last_verified"])

    def test_market_family_normalization(self):
        self.assertEqual(prefill_support.normalize_market_family("h2h"), "1X2/Moneyline")
        self.assertEqual(prefill_support.normalize_market_family("1h_h2h"), "1X2/Moneyline")
        self.assertEqual(prefill_support.normalize_market_family("h2h_regtime"), "1X2/Moneyline")
        self.assertEqual(prefill_support.normalize_market_family("dc"), "Double Chance")
        self.assertEqual(prefill_support.normalize_market_family("1h_dc"), "Double Chance")
        self.assertEqual(prefill_support.normalize_market_family("dnb"), "Draw No Bet")
        self.assertEqual(prefill_support.normalize_market_family("p1_dnb"), "Draw No Bet")
        self.assertEqual(prefill_support.normalize_market_family("ah_-0.5"), "Handicap")
        self.assertEqual(prefill_support.normalize_market_family("eh_1"), "Handicap")
        self.assertEqual(prefill_support.normalize_market_family("totals_2.5"), "Totals")
        self.assertEqual(prefill_support.normalize_market_family("sets_totals_3.5"), "Totals")
        self.assertEqual(prefill_support.normalize_market_family("1h_btts"), "BTTS")
        self.assertEqual(prefill_support.normalize_market_family("x:h2h&totals_2.5"), "Other")
        self.assertEqual(prefill_support.normalize_market_family(None, type_id="412"), "Totals")
        self.assertEqual(prefill_support.normalize_market_family(None, type_id="19"), "1X2/Moneyline")
        self.assertEqual(prefill_support.normalize_market_family(None, market_name="Počet gólov"), "Totals")
        self.assertEqual(prefill_support.normalize_market_family(None, market_name="Handicap -1.5"), "Handicap")
        self.assertEqual(prefill_support.normalize_market_family("1X2/Moneyline"), "1X2/Moneyline")

    def test_lookup_honest_bookmaker_sport_boundaries(self):
        # FortunaSK podporuje všetky hlavné rodiny cez UFO ID.
        f = prefill_support.lookup_support("FortunaSK", sport="tennis", market_key="totals_22.5")
        self.assertTrue(f["open"] and f["prefill"] and f["verify"] and f["hud_verify"])
        self.assertEqual(f["supported_level"], "full")

        # Tipos & Synottip: h2h v MATCH_SPORTS je full, v tenise len open_only!
        t_soc = prefill_support.lookup_support("Tipos", sport="soccer", market_key="h2h")
        self.assertEqual(t_soc["supported_level"], "full")
        t_ten = prefill_support.lookup_support("Tipos", sport="tennis", market_key="h2h")
        self.assertEqual(t_ten["supported_level"], "open_only")
        self.assertFalse(t_ten["prefill"])
        self.assertIsNone(t_ten["last_verified"])

        # Synottip: handicap/totals sú open_only (checked_pick povoľuje len Zápas).
        s_hcp = prefill_support.lookup_support("Synottip", sport="soccer", market_key="ah_-0.5")
        self.assertEqual(s_hcp["supported_level"], "open_only")
        self.assertFalse(s_hcp["prefill"])

        # Stake: BTTS je overený len pre futbal, Totals pre hokej/basketbal/volejbal.
        st_btts_soc = prefill_support.lookup_support("Stake", sport="soccer", market_key="btts")
        self.assertEqual(st_btts_soc["supported_level"], "full")
        st_btts_hok = prefill_support.lookup_support("Stake", sport="ice-hockey", market_key="btts")
        self.assertEqual(st_btts_hok["supported_level"], "open_only")
        st_tot_vol = prefill_support.lookup_support("Stake", sport="volleyball", market_key="sets_totals_3.5")
        self.assertEqual(st_tot_vol["supported_level"], "full")
        st_tot_soc = prefill_support.lookup_support("Stake", sport="soccer", market_key="totals_2.5")
        self.assertEqual(st_tot_soc["supported_level"], "open_only")

        # TipsportSK: h2h/dc/dnb/totals overené; handicap zatiaľ open_only.
        tp_dnb = prefill_support.lookup_support("TipsportSK", sport="soccer", market_key="dnb")
        self.assertEqual(tp_dnb["supported_level"], "full")
        tp_hcp = prefill_support.lookup_support("TipsportSK", sport="soccer", market_key="ah_-1.5")
        self.assertEqual(tp_hcp["supported_level"], "open_only")

        # MonacoBetSK: klasifikované (sport, market_family) z mapping.py sú offline_dom / iframe_cdp_dom;
        # neklasifikované športy (tenis, esports) a neklasifikované rodiny/Other sú open_only.
        mb_soc = prefill_support.lookup_support("MonacoBetSK", sport="soccer", market_key="h2h")
        self.assertEqual(mb_soc["supported_level"], "full")
        self.assertEqual(mb_soc["verification_level"], "offline_dom")
        self.assertEqual(mb_soc["transport"], "iframe_cdp_dom")
        self.assertEqual(mb_soc["last_verified"], "2026-12-16")
        self.assertIs(mb_soc["stake_input_prefill"], False)

        mb_soc_ah = prefill_support.lookup_support("MonacoBetSK", sport="soccer", market_key="ah_-0.5")
        self.assertEqual(mb_soc_ah["supported_level"], "full")
        self.assertEqual(mb_soc_ah["verification_level"], "offline_dom")

        mb_hok_btts = prefill_support.lookup_support("MonacoBetSK", sport="ice-hockey", market_key="btts")
        self.assertEqual(mb_hok_btts["supported_level"], "open_only")
        self.assertFalse(mb_hok_btts["prefill"])
        self.assertEqual(mb_hok_btts["transport"], "iframe_cdp_dom")
        self.assertIsNone(mb_hok_btts["last_verified"])

        mb_bask_tot = prefill_support.lookup_support("MonacoBetSK", sport="basketball", market_key="pts_totals_155.5")
        self.assertEqual(mb_bask_tot["supported_level"], "full")
        self.assertEqual(mb_bask_tot["verification_level"], "offline_dom")

        mb_bask_dnb = prefill_support.lookup_support("MonacoBetSK", sport="basketball", market_key="dnb")
        self.assertEqual(mb_bask_dnb["supported_level"], "open_only")
        self.assertIsNone(mb_bask_dnb["last_verified"])

        mb_tt_tot = prefill_support.lookup_support("MonacoBetSK", sport="table-tennis", market_key="pts_totals_70.5")
        self.assertEqual(mb_tt_tot["supported_level"], "full")

        mb_ten = prefill_support.lookup_support("MonacoBetSK", sport="tennis", market_key="h2h")
        self.assertEqual(mb_ten["supported_level"], "open_only")
        self.assertFalse(mb_ten["prefill"])
        self.assertEqual(mb_ten["transport"], "iframe_cdp_dom")
        self.assertIsNone(mb_ten["last_verified"])

        mb_other = prefill_support.lookup_support("MonacoBetSK", sport="soccer", market_key="x:h2h&totals_2.5")
        self.assertEqual(mb_other["supported_level"], "open_only")
        self.assertEqual(mb_other["transport"], "iframe_cdp_dom")
        self.assertEqual(mb_other["matched_rule"], "other_market_open_only")

        # Neznáma stávkovka: poctivé unsupported.
        unk = prefill_support.lookup_support("UnknownBook", sport="soccer", market_key="h2h")
        self.assertEqual(unk["supported_level"], "unsupported")
        self.assertFalse(unk["open"])

    def test_monacobet_matrix_matches_mapping_rules(self):
        from surebet.bookmakers.monacobet import mapping as mb_mapping
        from surebet.ingestion import contract as c

        fam_map = {
            c.WINNER: "1X2/Moneyline",
            c.DOUBLE_CHANCE: "Double Chance",
            c.DRAW_NO_BET: "Draw No Bet",
            c.HANDICAP: "Handicap",
            c.TOTALS: "Totals",
            c.BTTS: "BTTS",
        }
        derived = {}
        for sport_code, rules in mb_mapping.RULES.items():
            canonical_sport = mb_mapping.SPORTS[sport_code]
            derived[canonical_sport] = {fam_map[row[1]] for row in rules.values()}

        self.assertEqual(set(prefill_support.MONACOBET_CLASSIFIED_MARKETS), set(derived))
        for sport, expected_fams in derived.items():
            self.assertEqual(set(prefill_support.MONACOBET_CLASSIFIED_MARKETS[sport]), expected_fams)
            for fam in prefill_support.MARKET_FAMILIES:
                entry = prefill_support.lookup_support("MonacoBetSK", sport=sport, market_family=fam)
                if fam in expected_fams:
                    self.assertEqual(entry["supported_level"], "full", (sport, fam))
                    self.assertEqual(entry["verification_level"], "offline_dom", (sport, fam))
                    self.assertEqual(entry["transport"], "iframe_cdp_dom", (sport, fam))
                else:
                    self.assertEqual(entry["supported_level"], "open_only", (sport, fam))
                    self.assertIsNone(entry["last_verified"], (sport, fam))

    def test_summarize_opportunity_support_levels(self):
        full = prefill_support.summarize_opportunity_support(
            [{"bookmaker": "FortunaSK"}, {"bookmaker": "NikeSK"}],
            sport="soccer",
            market_key="h2h",
        )
        self.assertEqual(full["level"], "full")
        self.assertTrue(full["all_open"] and full["all_prefill"] and full["all_hud_verify"])
        self.assertEqual([l["bookmaker"] for l in full["legs"]], ["FortunaSK", "NikeSK"])

        partial = prefill_support.summarize_opportunity_support(
            [{"bookmaker": "FortunaSK"}, {"bookmaker": "Synottip"}],
            sport="soccer",
            market_key="totals_2.5",
        )
        self.assertEqual(partial["level"], "partial")
        self.assertTrue(partial["all_open"])
        self.assertFalse(partial["all_prefill"])

        open_only = prefill_support.summarize_opportunity_support(
            [{"bookmaker": "Synottip"}, {"bookmaker": "Stake"}],
            sport="soccer",
            market_key="ah_-0.5",
        )
        self.assertEqual(open_only["level"], "open_only")
        self.assertTrue(open_only["all_open"])
        self.assertFalse(open_only["any_prefill"])

        mb_full = prefill_support.summarize_opportunity_support(
            [{"bookmaker": "FortunaSK"}, {"bookmaker": "MonacoBetSK"}],
            sport="soccer",
            market_key="h2h",
        )
        self.assertEqual(mb_full["level"], "full")
        self.assertTrue(mb_full["all_open"] and mb_full["all_prefill"] and mb_full["all_hud_verify"])

        unsup = prefill_support.summarize_opportunity_support(
            [{"bookmaker": "UnknownBook"}, {"bookmaker": "AnotherUnknown"}],
            sport="soccer",
            market_key="h2h",
        )
        self.assertEqual(unsup["level"], "unsupported")
        self.assertFalse(unsup["all_open"])

    def test_helper_version_compatibility(self):
        self.assertTrue(prefill_support.is_helper_compatible("1.0.0")["compatible"])
        self.assertTrue(prefill_support.is_helper_compatible("1.4.2")["compatible"])
        self.assertFalse(prefill_support.is_helper_compatible("0.9.9")["compatible"])
        self.assertFalse(prefill_support.is_helper_compatible("2.0.0")["compatible"])
        self.assertFalse(prefill_support.is_helper_compatible("bad")["compatible"])
        self.assertFalse(prefill_support.is_helper_compatible(None)["compatible"])


class PrefillTelemetryTests(unittest.TestCase):
    def test_attempt_never_counted_as_verified_prep(self):
        store = PrefillTelemetryStore(None)
        att = store.record(
            {
                "event_kind": "attempt",
                "bookmaker": "FortunaSK",
                "sport": "soccer",
                "market_key": "h2h",
                "duration_ms": 1450,
                "expected_odds": 2.1,
                "observed_odds": 2.05,
                "outcome": "odds_changed",
                "failure_reason": "odds_changed",
                "helper_version": "1.0.0",
                "matrix_version": prefill_support.MATRIX_VERSION,
            },
            now=1000.0,
        )
        self.assertFalse(att["counts_as_verified_prep"])
        self.assertIs(att["odds_changed"], True)
        self.assertEqual(att["market_family"], "1X2/Moneyline")

        # Ani úspešný /attempt (outcome="added") sa nikdy nepočíta ako overená príprava!
        att_ok = store.record(
            {
                "event_kind": "attempt",
                "bookmaker": "NikeSK",
                "duration_ms": 900,
                "expected_odds": 1.95,
                "observed_odds": 1.95,
                "outcome": "added",
            },
            now=1001.0,
        )
        self.assertFalse(att_ok["counts_as_verified_prep"])
        self.assertIs(att_ok["odds_changed"], False)

        # Skutočné prep_verified bez zlyhania sa počíta ako overená príprava (vrátane support_level="partial").
        pv = store.record(
            {
                "event_kind": "prep_verified",
                "bookmaker": "FortunaSK",
                "duration_ms": 8200,
                "expected_odds": 2.1,
                "observed_odds": 2.1,
                "outcome": "ok",
                "support_level": "partial",
            },
            now=1002.0,
        )
        self.assertTrue(pv["counts_as_verified_prep"])
        self.assertEqual(pv["support_level"], "partial")

        # prep_verified so zlyhaním sa NEpočíta ako overená príprava.
        pv_fail = store.record(
            {
                "event_kind": "prep_verified",
                "bookmaker": "FortunaSK",
                "outcome": "failed",
                "failure_reason": "timeout",
            },
            now=1003.0,
        )
        self.assertFalse(pv_fail["counts_as_verified_prep"])

        res = store.query(limit=20)
        self.assertEqual(res["summary"]["total"], 4)
        self.assertEqual(res["summary"]["attempt_count"], 2)
        self.assertEqual(res["summary"]["verified_prep_count"], 1)
        self.assertEqual(res["summary"]["odds_changed_count"], 1)
        self.assertEqual(res["summary"]["failure_count"], 2)
        # Najnovšie záznamy prvé.
        self.assertEqual(res["entries"][0]["ts"], 1003.0)

    def test_strict_allowlist_and_secret_rejection(self):
        disallowed_payloads = [
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "cookies": "sid=abc"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "cookie": "a=b"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "token": "secret123"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "authorization": "Bearer abc"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "password": "pw"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "proxy": "http://u:p@h:8080"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "raw_body": "<html></html>"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "headers": {"Cookie": "x"}},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "url": "https://stake.com/?token=1"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "counts_as_verified_prep": True},
        ]
        for bad in disallowed_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(TelemetryValidationError) as ctx:
                    validate_telemetry_payload(bad)
                self.assertEqual(ctx.exception.code, "disallowed_field")

        secret_value_payloads = [
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "Bearer secretToken12345"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "Basic dXNlcjpwYXNz"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "Cookie: sid=xyz"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "user:secret@proxy.local:8080"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "opportunity_key": "https://secret.local/path"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "opportunity_key": "token=supersecret"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "opportunity_key": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig"},
            {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "line1\nCookie: abc"},
        ]
        for bad in secret_value_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(TelemetryValidationError) as ctx:
                    validate_telemetry_payload(bad)
                self.assertEqual(ctx.exception.code, "sensitive_value_rejected")

        # Bezpečné slovenské dôvody zlyhania s diakritikou sú povolené.
        ok = validate_telemetry_payload(
            {
                "event_kind": "attempt",
                "bookmaker": "Tipos",
                "failure_reason": "Vypršal čas otvorenia (proxy)",
                "outcome": "timeout",
            }
        )
        self.assertEqual(ok["failure_reason"], "Vypršal čas otvorenia (proxy)")

    def test_jsonl_persistence_mode_0600_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist_db = os.path.join(tmp, "arb_history.sqlite3")
            tpath = telemetry_path_for(hist_db)
            store = PrefillTelemetryStore(tpath)
            store.record({"event_kind": "attempt", "bookmaker": "Tipos", "duration_ms": 510}, now=2000.0)
            store.record({"event_kind": "prep_verified", "bookmaker": "FortunaSK", "duration_ms": 6200, "outcome": "ok"}, now=2001.0)

            mode = stat.S_IMODE(os.stat(tpath).st_mode)
            self.assertEqual(mode, 0o600)

            # Pridaj poškodený riadok a podstrčený pokus s counts_as_verified_prep=true -> reload opraví invariant!
            with open(tpath, "a", encoding="utf-8") as fh:
                fh.write("{corrupt json\n")
                fh.write(json.dumps({"event_kind": "attempt", "bookmaker": "Stake", "counts_as_verified_prep": True, "ts": 2002.0}) + "\n")

            reloaded = PrefillTelemetryStore(tpath)
            out = reloaded.query(limit=10)
            self.assertEqual(out["summary"]["total"], 3)
            self.assertEqual(out["summary"]["attempt_count"], 2)
            self.assertEqual(out["summary"]["verified_prep_count"], 1)

    def test_jsonl_compaction_preserves_0600_and_bounds_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = os.path.join(tmp, "prefill_telemetry.jsonl")
            store = PrefillTelemetryStore(tpath, max_entries=10, max_file_bytes=4096)
            for i in range(60):
                store.record(
                    {
                        "event_kind": "attempt",
                        "bookmaker": "FortunaSK",
                        "opportunity_key": f"opp-{i:03d}-" + ("x" * 80),
                        "duration_ms": 100 + i,
                    },
                    now=3000.0 + i,
                )
            self.assertLessEqual(os.stat(tpath).st_size, 4096)
            self.assertEqual(stat.S_IMODE(os.stat(tpath).st_mode), 0o600)
            reloaded = PrefillTelemetryStore(tpath)
            self.assertLessEqual(reloaded.query(limit=50)["summary"]["total"], 10)


class _FakeHub:
    fleet = None
    def books(self): return []
    def host_view(self): return {}
    def ops_view(self): return {}


class _FakePrepHistory:
    """Mock ArbHistory implementujúci kontrakt #11 pre testovanie HTTP drôtovania."""

    def __init__(self):
        self.path = ":memory:"
        self.starts = []
        self.finishes = []
        self.samples = []

    def record_prep_start(self, *, key, episode_since=None, group_key=None, episode_id=None,
                          prep_id=None, sport=None, market_family=None, books=None,
                          source="prep_panel", started_at=None):
        if source in ("attempt", "/attempt", "prefill_attempt", "prefill"):
            raise ValueError("attempt_not_allowed_in_prep_lifecycle")
        pid = prep_id or f"prep-{len(self.starts) + 1}"
        rec = {
            "ok": True,
            "prep_id": pid,
            "key": key,
            "group_key": group_key or "gk-1",
            "episode_id": episode_id or 42,
            "episode_since": episode_since or 1700000000.0,
            "prep_started_at": started_at or 1700000010.0,
            "status": "in_progress",
            "prep_stats": self.prep_time_stats(),
        }
        self.starts.append({"args": dict(key=key, episode_since=episode_since, group_key=group_key,
                                         episode_id=episode_id, prep_id=pid, sport=sport,
                                         market_family=market_family, books=books, source=source),
                            "res": rec})
        return rec

    def record_prep_finish(self, *, key=None, episode_since=None, group_key=None, episode_id=None,
                           prep_id=None, status="prepared", verified_prep=False, source="prep_panel",
                           finished_at=None, duration_ms=None, failure_reason=None,
                           sport=None, market_family=None, books=None):
        if source in ("attempt", "/attempt", "prefill_attempt", "prefill"):
            raise ValueError("attempt_not_verified_prep")
        counted = bool(status == "prepared" and verified_prep is True and source == "prep_panel" and duration_ms is not None)
        if counted:
            self.samples.append(float(duration_ms) / 1000.0)
        rec = {
            "ok": True,
            "prep_id": prep_id or "prep-1",
            "key": key,
            "group_key": group_key or "gk-1",
            "episode_id": episode_id or 42,
            "status": status,
            "prep_started_at": 1700000010.0,
            "prep_finished_at": 1700000022.0 if status == "prepared" else None,
            "accepted_at": 1700000025.0 if status == "accepted" else None,
            "prep_duration_sec": round(float(duration_ms) / 1000.0, 3) if duration_ms is not None else None,
            "verified_prep": verified_prep,
            "counted_as_sample": counted,
            "prep_stats": self.prep_time_stats(),
        }
        self.finishes.append(rec)
        return rec

    def prep_time_stats(self, *, bookmaker=None, sport=None, market_family=None, books=None):
        n = len(self.samples)
        insuff = n < 5
        med = sorted(self.samples)[n // 2] if not insuff else None
        return {
            "sample_count": n,
            "min_samples_required": 5,
            "insufficient_samples": insuff,
            "median_prep_sec": med,
            "p75_prep_sec": med,
            "min_prep_sec": min(self.samples) if not insuff else None,
            "max_prep_sec": max(self.samples) if not insuff else None,
            "label_sk": "Nedostatok meraní" if insuff else f"{med:.1f} s ({n} meraní)",
            "filters": {"bookmaker": bookmaker, "sport": sport, "market_family": market_family, "books": books},
        }


class _FakeArb:
    def __init__(self, history=None):
        self.history = history
    def state(self):
        return {"running": False, "opportunities": []}


class InspectorPrefillHttpTests(unittest.TestCase):
    def setUp(self):
        self.history = _FakePrepHistory()
        self.arb = _FakeArb(self.history)
        self.tstore = PrefillTelemetryStore(None)
        self.srv = make_server(_FakeHub(), self.arb, host="127.0.0.1", port=0, telemetry_store=self.tstore)
        self.port = self.srv.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _req(self, method, path, body=None, *, origin="same", host=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host if host is not None else f"127.0.0.1:{self.port}"}
        if origin == "same":
            headers["Origin"] = self.origin
        elif origin is not None:
            headers["Origin"] = origin
        data = None
        if raw is not None:
            data = raw
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw_resp = resp.read()
            parsed = json.loads(raw_resp) if raw_resp else None
            return resp.status, parsed
        finally:
            conn.close()

    def test_support_matrix_endpoint(self):
        code, data = self._req("GET", "/api/prefill/support-matrix", origin=None)
        self.assertEqual(code, 200)
        self.assertEqual(data["version"], prefill_support.MATRIX_VERSION)
        self.assertIn("FortunaSK", data["bookmakers"])

        code, filtered = self._req("GET", "/api/prefill/support-matrix?bookmaker=Tipos&sport=soccer&market_key=h2h", origin=None)
        self.assertEqual(code, 200)
        self.assertEqual(filtered["match"]["supported_level"], "full")
        self.assertTrue(all(e["bookmaker"] == "Tipos" for e in filtered["entries"]))

        code, bad_host = self._req("GET", "/api/prefill/support-matrix", host="evil.example", origin=None)
        self.assertEqual(code, 403)

    def test_telemetry_http_post_get_and_security_guards(self):
        # Bez Origin alebo s cudzím Origin -> 403
        code, _ = self._req("POST", "/api/prefill/telemetry", {"event_kind": "attempt", "bookmaker": "FortunaSK"}, origin=None)
        self.assertEqual(code, 403)
        code, _ = self._req("POST", "/api/prefill/telemetry", {"event_kind": "attempt", "bookmaker": "FortunaSK"}, origin="http://evil.test")
        self.assertEqual(code, 403)

        # Query string na POST -> 400
        code, _ = self._req("POST", "/api/prefill/telemetry?foo=1", {"event_kind": "attempt", "bookmaker": "FortunaSK"})
        self.assertEqual(code, 400)

        # Duplicitný kľúč alebo NaN v JSON -> 400
        code, _ = self._req("POST", "/api/prefill/telemetry", raw=b'{"event_kind":"attempt","event_kind":"prep_verified","bookmaker":"FortunaSK"}')
        self.assertEqual(code, 400)
        code, _ = self._req("POST", "/api/prefill/telemetry", raw=b'{"event_kind":"attempt","bookmaker":"FortunaSK","duration_ms":NaN}')
        self.assertEqual(code, 400)

        # Príliš veľké telo -> 413
        code, _ = self._req("POST", "/api/prefill/telemetry", raw=b" " * (MAX_POST_BYTES + 1))
        self.assertEqual(code, 413)

        # Tajné pole alebo tajná hodnota -> 400
        code, err = self._req("POST", "/api/prefill/telemetry", {"event_kind": "attempt", "bookmaker": "FortunaSK", "cookie": "sid=1"})
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "disallowed_field")
        code, err = self._req("POST", "/api/prefill/telemetry", {"event_kind": "attempt", "bookmaker": "FortunaSK", "failure_reason": "Bearer abc12345"})
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "sensitive_value_rejected")

        # Platný POST /attempt + platný POST prep_verified
        code, r1 = self._req("POST", "/api/prefill/telemetry", {
            "event_kind": "attempt", "bookmaker": "NikeSK", "sport": "soccer", "market_key": "h2h",
            "duration_ms": 1200, "expected_odds": 2.0, "observed_odds": 1.95, "outcome": "odds_changed",
        })
        self.assertEqual(code, 200)
        self.assertFalse(r1["entry"]["counts_as_verified_prep"])
        self.assertTrue(r1["entry"]["odds_changed"])

        code, r2 = self._req("POST", "/api/prefill/telemetry", {
            "event_kind": "prep_verified", "bookmaker": "FortunaSK", "sport": "soccer", "market_key": "h2h",
            "duration_ms": 9500, "expected_odds": 2.0, "observed_odds": 2.0, "outcome": "ok",
            "support_level": "partial",
        })
        self.assertEqual(code, 200)
        self.assertTrue(r2["entry"]["counts_as_verified_prep"])
        self.assertEqual(r2["entry"]["support_level"], "partial")

        # GET /api/prefill/telemetry + filtrovanie
        code, listing = self._req("GET", "/api/prefill/telemetry?limit=10", origin=None)
        self.assertEqual(code, 200)
        self.assertEqual(listing["summary"]["attempt_count"], 1)
        self.assertEqual(listing["summary"]["verified_prep_count"], 1)

        code, only_attempt = self._req("GET", "/api/prefill/telemetry?event_kind=attempt&bookmaker=NikeSK", origin=None)
        self.assertEqual(code, 200)
        self.assertEqual(len(only_attempt["entries"]), 1)
        self.assertEqual(only_attempt["entries"][0]["bookmaker"], "NikeSK")

        code, bad_lim = self._req("GET", "/api/prefill/telemetry?limit=abc", origin=None)
        self.assertEqual(code, 400)

    def test_prep_panel_js_static_route_handles_missing_cleanly(self):
        # static/prep_panel.js je vo vlastníctve @frontend-ui — pred zlúčením 404, nie 500;
        # s reálnym súborom musí vrátiť 200 + text/javascript.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/prep_panel.js", headers={"Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            resp.read()
            self.assertIn(resp.status, (200, 404))
            if resp.status == 200:
                self.assertIn("javascript", resp.getheader("Content-Type") or "")
        finally:
            conn.close()

    def test_prep_finish_rejects_secret_failure_reason(self):
        code, err = self._req("POST", "/api/arb/prep/finish", {
            "key": "k1", "status": "aborted", "failure_reason": "Cookie: sid=secret123",
        })
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "sensitive_value_rejected")

    def test_prep_lifecycle_endpoints_wired_to_history(self):
        # Štart s pokusným source="attempt" musí failovať 400!
        code, err = self._req("POST", "/api/arb/prep/start", {"key": "k1", "source": "attempt"})
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "attempt_not_allowed_in_prep_lifecycle")

        # Validný štart
        code, started = self._req("POST", "/api/arb/prep/start", {
            "key": "k1", "episode_since": 1700000000.0, "group_key": "gk-1",
            "sport": "soccer", "market_family": "1X2/Moneyline", "books": ["FortunaSK", "NikeSK"],
        })
        self.assertEqual(code, 200)
        self.assertTrue(started["ok"])
        pid = started["prep_id"]

        # Finish s source="attempt" musí failovať 400!
        code, err = self._req("POST", "/api/arb/prep/finish", {
            "prep_id": pid, "status": "prepared", "verified_prep": True, "source": "attempt", "duration_ms": 5000,
        })
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "attempt_not_verified_prep")

        # Finish: Pripravený tiket (status="prepared", verified_prep=True) -> counted_as_sample=True
        code, fin_prep = self._req("POST", "/api/arb/prep/finish", {
            "prep_id": pid, "key": "k1", "status": "prepared", "verified_prep": True, "duration_ms": 11500,
        })
        self.assertEqual(code, 200)
        self.assertTrue(fin_prep["counted_as_sample"])
        self.assertEqual(fin_prep["status"], "prepared")

        # Finish: Prijatá stávka (status="accepted") -> oddelený stav bez dvojitého počítania vzorky
        code, fin_acc = self._req("POST", "/api/arb/prep/finish", {
            "prep_id": pid, "key": "k1", "status": "accepted", "verified_prep": True,
        })
        self.assertEqual(code, 200)
        self.assertFalse(fin_acc["counted_as_sample"])
        self.assertEqual(fin_acc["status"], "accepted")

        # GET /api/arb/prep/stats (1 vzorka < 5 -> Nedostatok meraní)
        code, stats = self._req("GET", "/api/arb/prep/stats?sport=soccer&books=FortunaSK,NikeSK", origin=None)
        self.assertEqual(code, 200)
        self.assertTrue(stats["insufficient_samples"])
        self.assertIsNone(stats["median_prep_sec"])
        self.assertEqual(stats["label_sk"], "Nedostatok meraní")
        self.assertEqual(stats["sample_count"], 1)

        # Origin guard na prep/start a prep/finish
        code, _ = self._req("POST", "/api/arb/prep/start", {"key": "k1"}, origin=None)
        self.assertEqual(code, 403)
        code, _ = self._req("POST", "/api/arb/prep/finish", {"prep_id": pid, "status": "aborted"}, origin="http://evil.test")
        self.assertEqual(code, 403)

    def test_prep_endpoints_graceful_when_history_missing(self):
        self.arb.history = None
        code, stats = self._req("GET", "/api/arb/prep/stats", origin=None)
        self.assertEqual(code, 200)
        self.assertFalse(stats["enabled"])
        self.assertTrue(stats["insufficient_samples"])
        self.assertIsNone(stats["median_prep_sec"])
        self.assertEqual(stats["label_sk"], "Nedostatok meraní")

        code, err = self._req("POST", "/api/arb/prep/start", {"key": "k1"})
        self.assertEqual(code, 503)
        self.assertEqual(err["error"], "prep_history_unavailable")

        code, err = self._req("POST", "/api/arb/prep/finish", {"key": "k1", "status": "aborted"})
        self.assertEqual(code, 503)
        self.assertEqual(err["error"], "prep_history_unavailable")


if __name__ == "__main__":
    unittest.main()
