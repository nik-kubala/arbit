"""Offline contracts for canonical session IDs, LIVE policy and EUR accounts."""
import tempfile
import unittest
from contextlib import closing
from itertools import combinations
from pathlib import Path

from .execution import live_policy, pilot_contracts
from .execution.pilot_ledger import PilotLedgerBridge, PilotLedgerError
from .execution.pilot_store import PilotStore
from .inspector.pilot_routes import _normalize_status_response
from .inspector.redesign.bettracker_schema import migrate
from .inspector.redesign.bettracker_store import Ledger
from .inspector.tests_bettracker_v2 import configure


SESSIONS = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK")
SK = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK")
NOW_US = 1_800_000_000_000_000


class RegistryTests(unittest.TestCase):
    def test_proxy_tab_includes_unconfigured_books_with_public_labels(self):
        from .ingestion.transport.proxy import ProxyConfigStore
        with tempfile.TemporaryDirectory() as root:
            rows = ProxyConfigStore(Path(root) / "proxies.json").view_all()["bookmakers"]
        self.assertEqual({row["bookmaker_name"] for row in rows},
                         {"FortunaSK", "NikeSK", "Tipos", "TipsportSK", "SYNOTtip", "Stake", "MonacoBetSK"})
        self.assertEqual(len(rows), 7)

    def test_empty_pilot_publishes_all_sessions_and_sk_controls_without_arming_live(self):
        with tempfile.TemporaryDirectory() as root:
            with closing(PilotStore(Path(root) / "pilot.db", env={})) as store:
                status = _normalize_status_response(store.build_status())
                policy = store.live_policy()
        self.assertEqual(status.get("session_books"), list(SESSIONS))
        self.assertEqual(status.get("sk_books"), list(SK))
        self.assertEqual(status["book_labels"]["Synottip"], "SYNOTtip")
        self.assertEqual(tuple(status["sessions"]), SESSIONS)
        self.assertFalse(status["sessions"]["MonacoBetSK"]["logged_in"])
        self.assertFalse(status["can_enable_live"])
        self.assertFalse(status["live_enabled"])
        self.assertEqual(tuple(policy["books"]), SK)
        self.assertEqual(live_policy.enabled(policy), ("FortunaSK", "NikeSK"))
        self.assertEqual(status["allowed_pair"], ["FortunaSK", "NikeSK"])
        self.assertEqual(pilot_contracts.AUTO_RELOGIN_BOOKMAKERS, SK)
        self.assertEqual(tuple(pilot_contracts.LIVE_CAPABILITIES), SK)
        policy["books"]["Stake"] = policy["books"]["FortunaSK"]
        with self.assertRaises(ValueError):
            live_policy.validate_policy(policy)

    def test_ledger_overview_lists_missing_books_in_manual_panel_order(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "ledger.db"
            migrate(None, path, now=NOW_US)
            with closing(Ledger(path, now=lambda: NOW_US)) as ledger:
                overview = ledger.read("overview")
                self.assertEqual(overview["accounts"], [])
                rows = overview.get("eur_books")
                self.assertIsInstance(rows, list)
                self.assertEqual([row["book"] for row in rows],
                                 ["fortuna", "nike", "tipos", "synottip", "monacobet", "tipsport"])
                self.assertEqual(rows[3]["label"], "SYNOTtip")
                bridge = PilotLedgerBridge(ledger)
                self.assertEqual(bridge.live_blockers(SK), [f"ledger_account_{b}_missing" for b in SK])
                with self.assertRaises(PilotLedgerError):
                    bridge.live_blockers(["Stake"])
                for row in rows:
                    account = configure(ledger, row["book"], NOW_US)
                    self.assertEqual(bridge.resolve_account_id(row["id"]), account)
                self.assertEqual(bridge.live_blockers(SK), [])

    def test_registry_preserves_collector_keys_and_separate_leg_order(self):
        from . import bookmaker_registry as registry
        self.assertEqual(registry.SESSION_BOOKS, SESSIONS)
        self.assertEqual(registry.SK_BOOKS, SK)
        self.assertEqual(dict(registry.BOOK_KEYS), {
            "FortunaSK": "fortuna", "NikeSK": "nike", "Tipos": "tipos", "TipsportSK": "tipsport",
            "Synottip": "synottip", "Stake": "stake", "MonacoBetSK": "monacobet",
        })
        self.assertEqual(set(registry.DISPLAY_NAMES), set(SESSIONS))
        self.assertEqual(registry.DISPLAY_NAMES["Synottip"], "SYNOTtip")
        leg_order = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK", "Synottip")
        self.assertEqual(pilot_contracts.PILOT_DRY_PAIRS, tuple(combinations(leg_order, 2)))
        self.assertFalse(live_policy.valid_pair(("Synottip", "FortunaSK"), "LIVE"))
        self.assertFalse(live_policy.valid_pair(("FortunaSK", "Stake"), "LIVE"))
        self.assertTrue(live_policy.valid_pair(("MonacoBetSK", "Synottip"), "LIVE"))
