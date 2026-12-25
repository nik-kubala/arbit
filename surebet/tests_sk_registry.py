"""Offline contracts for canonical session IDs, LIVE policy and EUR accounts."""
import sqlite3
import subprocess
import sys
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


def _extended_registry(root, check, *, storno=False):
    # Import consumers with tomorrow's registry without reloading modules in the test runner.
    subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from surebet.ingestion.registry import BookmakerInfo, SessionInfo, infos
infos()["demo"] = BookmakerInfo("demo", "DemoSK", "Demo", "https://demo.invalid/",
                                session=SessionInfo(order=99, sk=True, label="Demo"))
if sys.argv[3] == "True":
    from surebet.execution import storno
    storno.STORNO_MATRIX["DemoSK"] = storno.get_storno_rule("DemoSK")
from surebet.tests_sk_registry import RegistryTests
getattr(RegistryTests(), sys.argv[2])(Path(sys.argv[1]))
""", str(root), check, str(storno)], check=True)


class RegistryTests(unittest.TestCase):
    def test_metadata_import_needs_no_runtime_dependencies(self):
        subprocess.run([sys.executable, "-S", "-c", """
import sys
from surebet.bookmaker_registry import BOOK_KEYS
assert BOOK_KEYS["MonacoBetSK"] == "monacobet"
assert not {"surebet.ingestion.adapter", "surebet.ingestion.contract", "surebet.execution"} & sys.modules.keys()
"""], check=True)

    def test_browser_registry_matches_package_metadata(self):
        from .inspector.redesign.generate_session_books import OUTPUT, render
        self.assertEqual(OUTPUT.read_text(encoding="utf-8"), render())

    def test_new_session_preserves_existing_stop_session_and_limits(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pilot.db"
            with PilotStore(path, env={}) as store:
                policy = store.live_policy()
                policy["books"]["NikeSK"]["daily"] = 9
                store.set_live_policy(policy)
                store.update_session_state("NikeSK", dict(status="logged_in", logged_in=True,
                                                          currency="EUR", balance_minor=4200,
                                                          last_checked_at=1700000000.0))
                self.assertEqual(store.get_session("NikeSK").balance_minor, 4200)
                store.latch_halt(code="operator_stop", reason="fixture")
            _extended_registry(root, "_check_sessions")

    def _check_sessions(self, root):
        for name in ("pilot.db", "pilot.db", "new.db"):
            with PilotStore(root / name, env={}) as store:
                self.assertFalse(store.get_session("DemoSK").logged_in)
                self.assertFalse(store.get_config().live_enabled)
                self.assertEqual(tuple(store.live_policy()["books"]), SK)
                if name == "pilot.db":
                    self.assertTrue(store.get_config().halted)
                    self.assertEqual(store.get_session("NikeSK").balance_minor, 4200)
                    self.assertEqual(store.live_policy()["books"]["NikeSK"]["daily"], 9)

    def test_capabilities_require_explicit_support_even_with_storno_metadata(self):
        for storno in (False, True):
            with self.subTest(storno=storno):
                _extended_registry(".", "_check_capabilities", storno=storno)

    def _check_capabilities(self, root):
        status = _normalize_status_response({})
        self.assertIn("DemoSK", status["sk_books"])
        from .ingestion.transport.proxy import DEFAULT_BOOKMAKERS
        self.assertIn("demo", DEFAULT_BOOKMAKERS)
        self.assertEqual(status["book_labels"]["DemoSK"], "Demo")
        self.assertEqual(status.get("live_books"), list(SK))
        self.assertNotIn("DemoSK", pilot_contracts.AUTO_RELOGIN_BOOKMAKERS)
        self.assertNotIn("DemoSK", live_policy.default_policy()["books"])
        self.assertFalse(live_policy.valid_pair(("NikeSK", "DemoSK"), "LIVE"))

    def test_v2_widens_known_account_schema_and_refuses_unrelated_changes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "ledger.db"
            migrate(None, path, now=NOW_US)
            with closing(Ledger(path, now=lambda: NOW_US)) as ledger:
                configure(ledger, "monacobet", NOW_US)
                before = ledger.read("overview")
            unknown = path.with_name("unknown.db")
            migrate(None, unknown, now=NOW_US)
            with closing(sqlite3.connect(unknown)) as db:
                db.execute("ALTER TABLE accounts ADD COLUMN extra TEXT")
            _extended_registry(path.parent, "_check_v2")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 2)
                self.assertGreater(db.execute("SELECT MAX(seq) FROM events").fetchone()[0], before["last_seq"])
            with closing(sqlite3.connect(unknown)) as db:
                self.assertIn("extra", {r[1] for r in db.execute("PRAGMA table_info(accounts)")})

    def _check_v2(self, root):
        from .inspector.redesign.bettracker_store import BOOK_KEYS, BetError, V2_BOOK_KEYS
        self.assertEqual(BOOK_KEYS, ("fortuna", "nike", "tipos", "synottip", "stake", "tipsport"))
        self.assertEqual(V2_BOOK_KEYS, (*BOOK_KEYS, "monacobet", "demo"))
        with self.assertRaises(BetError):
            Ledger(root / "unknown.db")
        for name in ("ledger.db", "new.db"):
            path = root / name
            if name == "new.db":
                migrate(None, path, now=NOW_US)
            with closing(Ledger(path, now=lambda: NOW_US)) as ledger:
                self.assertIn("demo", [r["book"] for r in ledger.read("overview")["eur_books"]])
                account = configure(ledger, "demo", NOW_US)
            with closing(Ledger(path, now=lambda: NOW_US)) as ledger:
                bridge = PilotLedgerBridge(ledger)
                self.assertEqual(bridge.resolve_account_id("DemoSK"), account)
                self.assertEqual(set(bridge.exposure_cents()), set(SK))
                if name == "ledger.db":
                    self.assertEqual(bridge.live_blockers(["MonacoBetSK"]), [])
                with ledger.locked() as db:
                    self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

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
