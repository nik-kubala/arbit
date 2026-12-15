"""Headless Chromium end-to-end UI verification for Bookmaker Analytics & Policy Controls.

Spins up the real production Inspector `make_server` on an ephemeral loopback port with
realistic synthetic fixtures (strictly offline, read-only SQLite snapshot, temp owner stake
file with preserved 25 EUR default stake) and verifies in headless Chromium:
1. Zero console errors and zero uncaught page errors across all 4 views & interactive actions.
2. Bookmaker Practical Performance Scorecard (`#/analytics/scorecard`): per-bookmaker &
   per-market-family tables, explicit `n` + low-N warnings, BetTracker locked status, filter.
3. Unclassified Market Value Prioritizer (`#/analytics/prioritizer`): ranked backlog,
   "Collect all, classify few" non-arbitrage banner, missing settlement evidence, identity,
   prefill coverage, and low-N warnings.
4. Read-Only Shadow-Simulation Report (`#/analytics/shadow`): prominent "Calibrated Offline
   Simulation — Not Guaranteed Live Profit" disclaimer, 2s/5s/10s/15s latency table, storno
   ordering, Conservative 4/day & Balanced 8/day+45m cap/spacing rows, `Stake × Synottip`
   double-no-online-storno highlight, AND live read-only snapshot replay switch.
5. High-Risk Pair Policy Controls & Presets (`#/arb`): Conservative/Balanced/Default presets
   keep every field individually editable, NEVER auto-mutate persisted `25 EUR` default stake
   or disk file until explicit Save, toggle double-no-storno warn/block + custom pair rules +
   10s/15s latency cutoffs, persist cleanly on explicit Save with `25 EUR` stake preserved.

Optional full-window screenshot capture:
    TMPDIR=/private/tmp python3 tools/test_analytics_ui_browser.py --screenshots-dir <dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import expect, sync_playwright

from surebet import match_store
from surebet.ingestion.contract import Batch, Fixture, Health, Market, OPEN, SNAPSHOT, Selection
from surebet.inspector.arb import ArbSearch
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.hub import Hub
from surebet.inspector.outages import OutageMonitor, register_outage_routes
from surebet.inspector.server import RouteRegistry, make_server
from surebet.inspector.tests_arb_history import META, _Clock, _rec
from surebet.owner_stake import owner_record
from surebet.review_queue import ReviewQueue, register_review_routes

SCREENSHOTS_DIR: Path | None = None


def chromium_exe(pw) -> str:
    import shutil
    for cand in (
        os.environ.get("CHROME_FOR_TESTING"),
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if cand and Path(cand).is_file():
            return cand
    raise RuntimeError("No Chromium executable found")


def _seed_rich_history(db_path: Path) -> None:
    """Create a realistic synthetic prematch arb_history.sqlite3 fixture."""
    clock = _Clock(1_765_790_000.0)
    h = ArbHistory(str(db_path), clock=clock)
    pairs = [
        ("FortunaSK", "NikeSK", "h2h", 3.4, "confirmed", "quote_stale", 1.8),
        ("FortunaSK", "Tipos", "totals_2.5", 2.8, "confirmed", "price_moved_unprofitable", 2.4),
        ("NikeSK", "Tipos", "totals_2.5", 2.5, "confirmed", "quote_stale", 2.1),
        ("FortunaSK", "Synottip", "h2h", 3.9, "invalidated", "price_moved_unprofitable", 4.6),
        ("Stake", "Synottip", "handicap_-0.5", 2.2, "invalidated", "revalidation_timeout", 7.8),
        ("FortunaSK", "TipsportSK", "btts", 3.1, "confirmed", "quote_stale", 1.9),
    ]
    base_t = 1_765_790_000.0
    for idx in range(24):
        b1, b2, mkt, profit, rv_st, end_cause, lat = pairs[idx % len(pairs)]
        t0 = base_t + idx * 90.0
        key = f"ep:{idx}:{b1}:{b2}:{mkt}"
        legs = [
            {"bookmaker": b1, "source": "prematch", "outcome": "home", "fixture": f"f{idx}a",
             "market_id": f"m{idx}a", "selection_id": f"s{idx}a", "price": 2.05, "stake": 12.0},
            {"bookmaker": b2, "source": "prematch", "outcome": "away", "fixture": f"f{idx}b",
             "market_id": f"m{idx}b", "selection_id": f"s{idx}b", "price": 2.08, "stake": 13.0},
        ]
        h.write([("A", "run1", _rec(key=key, since=t0, last=t0, market=mkt, profit=profit, legs=legs), META)])
        rv_payload = {
            "status": rv_st,
            "confirmed_profit": round(profit - (0.3 if rv_st == "confirmed" else 3.1), 2),
            "attempts": 1,
            "requested_at": t0 + 1.0,
            "completed_at": t0 + 1.0 + lat,
            "timings": {"total_ms": int(lat * 1000)},
            "cause": None if rv_st == "confirmed" else end_cause,
        }
        h.write([("A", "run1", _rec(key=key, since=t0, last=t0 + 1.0 + lat, market=mkt, profit=profit,
                                    legs=legs, revalidation=rv_payload), META)])
        h.write([("A", "run1", _rec(key=key, since=t0, last=t0 + 16.0 + lat, market=mkt, profit=profit,
                                    state="invalid", legs=legs, revalidation=rv_payload,
                                    end_cause=end_cause, reason=end_cause), META)])
    # Also seed 1 shadow B and 1 LIVE row to prove exclusion in UI
    h.write([("B", "run1", _rec(key="shadow:1", since=base_t, last=base_t + 5, profit=44.0,
                                legs=[{"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home",
                                       "fixture": "fs", "market_id": "ms", "selection_id": "ss", "price": 2.5, "stake": 10},
                                      {"bookmaker": "Tipos", "source": "prematch", "outcome": "away",
                                       "fixture": "ft", "market_id": "mt", "selection_id": "st", "price": 2.5, "stake": 10}]), META)])
    h.write([("A", "run1", _rec(key="live:1", since=base_t, last=base_t + 5, live=True, profit=33.0,
                                legs=[{"bookmaker": "FortunaSK", "source": "live", "outcome": "home",
                                       "fixture": "fl", "market_id": "ml", "selection_id": "sl", "price": 2.5, "stake": 10},
                                      {"bookmaker": "Tipos", "source": "live", "outcome": "away",
                                       "fixture": "fl2", "market_id": "ml2", "selection_id": "sl2", "price": 2.5, "stake": 10}]), META)])
    h.close()
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)


def _seed_unclassified_hub(hub: Hub, now: float) -> None:
    """Populate Hub with multi-bookmaker unclassified markets (corners, cards, shots)."""
    events = [
        ("Slovan Bratislava", "Spartak Trnava", now + 3600.0, "soccer"),
        ("MŠK Žilina", "DAC Dunajská Streda", now + 7200.0, "soccer"),
        ("HC Košice", "HC Slovan", now + 5400.0, "icehockey"),
    ]
    book_specs = [
        ("FortunaSK", [("Počet rohov 9.5", "m_corn"), ("Počet žltých kariet 4.5", "m_card"), ("Strely na bránu", "m_shot")]),
        ("NikeSK", [("Total Corners 9.5", "m_corn"), ("Total Yellow Cards 4.5", "m_card")]),
        ("Tipos", [("Rohové kopy 9.5", "m_corn"), ("Karty v zápase 4.5", "m_card")]),
        ("Synottip", [("Počet rohov 9.5", "m_corn")]),
    ]
    for book, mspecs in book_specs:
        fixtures = []
        for idx, (home, away, start, sport) in enumerate(events):
            mkts = []
            for m_idx, (mname, tid) in enumerate(mspecs):
                if sport == "icehockey" and tid != "m_shot":
                    continue
                mkts.append(Market(
                    id=f"{tid}_{idx}_{m_idx}",
                    name=mname,
                    type_id=tid,
                    semantics=None,
                    status=OPEN,
                    confirmed_at=now - (6.0 + m_idx * 4.0),
                    max_age=120.0,
                    selections=(
                        Selection(id="s1", name="Over", price=1.88, status=OPEN),
                        Selection(id="s2", name="Under", price=1.92, status=OPEN),
                    ),
                ))
            if not mkts:
                continue
            fixtures.append(Fixture(
                id=f"{book}-fx-{idx}",
                name=f"{home} - {away}",
                sport_raw="Futbal" if sport == "soccer" else "Hokej",
                sport=sport,
                competition="Niké liga" if sport == "soccer" else "Tipos Extraliga",
                home=home,
                away=away,
                start=start,
                live=False,
                status=OPEN,
                complete=True,
                confirmed_at=now - 5.0,
                max_age=120.0,
                markets=tuple(mkts),
            ))
        batch = Batch(
            bookmaker=book,
            source="prematch",
            epoch="ep-ui",
            seq=1,
            kind=SNAPSHOT,
            at=now - 3.0,
            fixtures=tuple(fixtures),
            health=Health(True, "connected", (), 120.0),
        )
        ln = hub.lane(book)
        assert ln is not None
        assert ln.store.apply(batch).status == "applied"


class AnalyticsBrowserUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=chromium_exe(cls._pw),
            headless=True,
            args=["--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._browser.close()
        cls._pw.stop()

    def _capture(self, page, filename: str) -> None:
        if SCREENSHOTS_DIR is None:
            return
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SCREENSHOTS_DIR / filename), full_page=False)

    def test_all_four_analytics_views_and_policy_controls_zero_console_errors(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_dir = root / "ro_db"
            db_dir.mkdir()
            db_path = db_dir / "arb_history.sqlite3"
            _seed_rich_history(db_path)
            before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
            before_entries = sorted(os.listdir(db_dir))

            stake_file = root / "owner_stake.json"
            stake_file.write_text(json.dumps({
                "total_stake": 25,
                "execution": {
                    "leg_limit": 15, "daily_limit": 4, "daily_cap": 0,
                    "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True,
                },
            }), encoding="utf-8")
            initial_stake_text = stake_file.read_text(encoding="utf-8")

            os.chmod(db_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # 0444
            os.chmod(db_dir, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)  # 0555

            reg_path = str(root / "reg.sqlite3")
            match_store.MatchStore(reg_path).close()
            rq = ReviewQueue(root / "rq.sqlite3", registry_path=reg_path)
            hub = Hub([], {}, clock=lambda: now, history_dir=str(root / "lane_hist"))
            _seed_unclassified_hub(hub, now)
            arb = ArbSearch(hub, clock=lambda: now, review_queue=rq, registry_path=reg_path)
            outage = OutageMonitor(hub, state_path=root / "outages.json", clock=lambda: now, max_history=10)
            routes = RouteRegistry()
            register_review_routes(routes, rq, registry_path=reg_path)
            register_outage_routes(routes, outage)

            class _ROHistoryRef:
                path = str(db_path)

            arb.history = _ROHistoryRef()
            # Bind ephemeral port first to construct exact canonical operator_origin
            import socket
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            origin = f"http://127.0.0.1:{port}"

            try:
                with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(stake_file)}):
                    with make_server(
                        hub,
                        arb,
                        host="127.0.0.1",
                        port=port,
                        routes=routes,
                        operator_origin=origin,
                        bettracker_enabled=True,
                    ) as srv:
                        worker = threading.Thread(target=srv.serve_forever, daemon=True)
                        worker.start()
                        try:
                            with self._browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark") as ctx:
                                page = ctx.new_page()
                                page.set_default_timeout(12000)
                                console_errors: list[str] = []
                                page_errors: list[str] = []
                                http_4xx: list[str] = []
                                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                                page.on("pageerror", lambda e: page_errors.append(str(e)))
                                page.on("response", lambda r: http_4xx.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                                # 1. View 1: Bookmaker Practical Performance Scorecard (#/analytics/scorecard)
                                page.goto(f"{origin}/#/analytics/scorecard")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Scorecard praktického výkonu stávkoviek")
                                expect(page.locator("#analytics-page-body")).to_contain_text("BetTracker: zamknutý")
                                expect(page.locator("#analytics-page-body")).to_contain_text("FortunaSK")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Synottip")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Malá vzorka")
                                expect(page.locator("#analytics-page-body")).to_contain_text("tieň B 1")
                                self._capture(page, "01_bookmaker_scorecard.png")

                                # Interactive market-family filter
                                fam_filter = page.locator('[data-scorecard-filter="1"]')
                                expect(fam_filter).to_be_visible()
                                fam_filter.select_option("FortunaSK")
                                expect(page.locator("#analytics-page-body")).to_contain_text("totals")

                                # 2. View 2: Unclassified Market Value Prioritizer (#/analytics/prioritizer)
                                page.locator('[data-an-tab="prioritizer"]').click()
                                expect(page.locator("#analytics-page-body")).to_contain_text("Prioritizácia neklasifikovaných trhov")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Collect all, classify few")
                                expect(page.locator("#analytics-page-body")).to_contain_text("arbitrage_eligible: false")
                                expect(page.locator("#analytics-page-body")).to_contain_text("mimo arbitráže")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Malá vzorka")
                                expect(page.locator("#analytics-page-body")).to_contain_text("corners")
                                self._capture(page, "02_market_prioritizer.png")

                                # 3. View 3: Read-Only Shadow-Simulation Report (#/analytics/shadow)
                                page.locator('[data-an-tab="shadow"]').click()
                                expect(page.locator('[data-testid="shadow-disclaimer"]')).to_contain_text(
                                    "Kalibrovaná offline simulácia — nie záruka živého zisku"
                                )
                                expect(page.locator("#analytics-page-body")).to_contain_text("CALIBRATED OFFLINE SIMULATION")
                                expect(page.locator("#analytics-page-body")).to_contain_text("mäkký prah ≥10 s")
                                expect(page.locator("#analytics-page-body")).to_contain_text("tvrdý prah ≥15 s")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Storno-first")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Vyvážený")
                                expect(page.locator("#analytics-page-body")).to_contain_text("Stake × Synottip")
                                expect(page.locator("#analytics-page-body")).to_contain_text("2× bez online storna")
                                self._capture(page, "03_shadow_simulation_report.png")

                                # Scroll shadow report to pair realizable P/L & storno/cap tables and capture
                                page.locator(".an-sec", has_text="4. Realizovateľný P/L").scroll_into_view_if_needed()
                                self._capture(page, "03b_shadow_pairs_and_cap_spacing.png")

                                # Switch to strictly read-only snapshot replay of the chmod 0444 DB
                                page.locator('[data-shadow-source="snapshot"]').scroll_into_view_if_needed()
                                page.locator('[data-shadow-source="snapshot"]').click()
                                expect(page.locator("#analytics-page-body")).to_contain_text("anonymizovaný snapshot replay (mode=ro)")
                                expect(page.locator('[data-testid="shadow-disclaimer"]')).to_be_visible()

                                # Verify zero DB mutation after Scorecard + Snapshot Replay
                                self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), before_sha)
                                self.assertEqual(sorted(os.listdir(db_dir)), before_entries)

                                # Switch arb.history to None before testing #/arb policy Save so
                                # /api/arb/history and arb.start() never hit the read-only stub
                                arb.history = None

                                # 4. View 4: Policy Controls & Presets (#/arb #rules-panel)
                                page.goto(f"{origin}/#/arb")
                                expect(page.locator("#arbstake")).to_have_value("25")
                                rules_panel = page.locator("#rules-panel")
                                expect(rules_panel).to_be_visible()
                                rules_panel.locator("summary").click()
                                expect(page.locator("#plan-rules")).to_be_visible()
                                expect(page.locator("#plan-rules")).to_contain_text("Stake × Synottip")
                                expect(page.locator("#plan-rules")).to_contain_text("28,6–50,0 %")

                                # Clicking Conservative preset fills 4/day, 15m, block + Stake × Synottip WITHOUT touching 25 EUR stake or disk
                                page.locator('[data-preset-id="conservative"]').click()
                                expect(page.locator('#plan-rules input[name="daily_limit"]')).to_have_value("4")
                                expect(page.locator('#plan-rules input[name="spacing"]')).to_have_value("15")
                                expect(page.locator('#plan-rules select[name="double_no_storno_action"]')).to_have_value("block")
                                expect(page.locator('#plan-rules input[name="_block_stake_synottip"]')).to_be_checked()
                                expect(page.locator("#arbstake")).to_have_value("25")
                                self.assertEqual(stake_file.read_text(encoding="utf-8"), initial_stake_text)

                                # Clicking Balanced preset fills 8/day + 45m spacing, warn, still preserving 25 EUR stake
                                page.locator('[data-preset-id="balanced"]').click()
                                expect(page.locator('#plan-rules input[name="daily_limit"]')).to_have_value("8")
                                expect(page.locator('#plan-rules input[name="spacing"]')).to_have_value("45")
                                expect(page.locator('#plan-rules select[name="double_no_storno_action"]')).to_have_value("warn")
                                expect(page.locator("#arbstake")).to_have_value("25")
                                self.assertEqual(stake_file.read_text(encoding="utf-8"), initial_stake_text)

                                # Every field remains individually editable after applying a preset
                                page.locator('#plan-rules input[name="spacing"]').fill("30")
                                page.locator('#plan-rules select[name="double_no_storno_action"]').select_option("block")
                                page.locator('#plan-rules input[name="_block_stake_synottip"]').check()
                                page.locator('#plan-rules input[name="latency_warn_soft_sec"]').fill("10")
                                page.locator('#plan-rules input[name="latency_warn_hard_sec"]').fill("15")
                                page.locator("#rules-panel").scroll_into_view_if_needed()
                                self._capture(page, "04_policy_controls_presets.png")

                                # Explicit Save persists edited rules and preserves 25 EUR stake
                                page.locator('[data-save-rules]').click()
                                expect(page.locator("#arbctl")).to_contain_text("Pravidlá uložené")
                                saved = owner_record()
                                self.assertEqual(saved["total_stake"], 25)
                                self.assertEqual(saved["execution"]["daily_limit"], 8)
                                self.assertEqual(saved["execution"]["spacing"], 30)
                                self.assertEqual(saved["execution"]["double_no_storno_action"], "block")
                                self.assertEqual(saved["execution"]["blocked_pairs"], ["Stake × Synottip"])
                                self.assertEqual(saved["execution"]["latency_warn_soft_sec"], 10.0)
                                self.assertEqual(saved["execution"]["latency_warn_hard_sec"], 15.0)

                                self.assertEqual(console_errors, [], f"Console errors: {console_errors} (4xx={http_4xx})")
                                self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
                        finally:
                            arb.stop()
                            srv.shutdown()
            finally:
                os.chmod(db_dir, stat.S_IRWXU)
                os.chmod(db_path, stat.S_IRUSR | stat.S_IWUSR)
                hub.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots-dir", type=Path, default=None)
    args, remaining = parser.parse_known_args()
    SCREENSHOTS_DIR = args.screenshots_dir
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
