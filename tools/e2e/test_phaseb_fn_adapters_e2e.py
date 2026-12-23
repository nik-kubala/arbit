"""Real headless Chromium E2E test suite for Phase B FortunaSK & NikeSK adapters + forensic audit.

Strictly 100% offline & local:
- Launches real headless Chromium via Playwright with
  ``--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1``.
- Routes ALL browser traffic through ``PhaseBOfflineRouteBridge`` to local
  ``127.0.0.1:0`` mock HTTP servers (``www.ifortuna.sk``, ``api.ifortuna.sk``,
  ``www.nike.sk``); aborts every non-allowlisted host and NEVER calls
  ``route.continue_``.
- Zero live bookmaker requests, zero proxmox2 SSH, zero real bets.

Run:
    python3 -m unittest -v tools/e2e/test_phaseb_fn_adapters_e2e.py
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.execution.adapter import (  # noqa: E402
    KillSwitch,
    KillSwitchEngagedError,
    PHASE_B_LIVE_EXECUTION_ENV,
    TicketStatus,
)
from surebet.execution.adapters import (  # noqa: E402
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    FortunaSKAdapter,
    NikeSKAdapter,
    PilotArmGuard,
    PilotLockError,
    SessionHealthStatus,
    StornoStatus,
    get_execution_adapter,
)
from surebet.execution.audit import (  # noqa: E402
    AttemptStatus,
    AuditAction,
    AuditRecorder,
    DIR_MODE,
    FILE_MODE,
    list_attempts,
    prune_audit_root,
    read_attempt,
)
from surebet.execution.journal import BalanceDeltaInsufficientError  # noqa: E402
from surebet.execution.readers.models import PHASE_B_READONLY_ONLY_ENV  # noqa: E402
from tools.e2e.phaseb_fn_mock_sites import (  # noqa: E402
    ALL_SECRET_CANARY_VALUES,
    DEFAULT_FORTUNA_LEDGER_URL,
    DEFAULT_FORTUNA_MATCH_URL,
    DEFAULT_FORTUNA_TICKETS_URL,
    DEFAULT_NIKE_LEDGER_URL,
    DEFAULT_NIKE_MATCH_URL,
    DEFAULT_NIKE_TICKETS_URL,
    PhaseBFNMockCluster,
    PhaseBOfflineRouteBridge,
    SECRET_CANARIES,
    check_page_dom_unmutated_for_markers,
    chromium_executable,
    count_red_ring_pixels,
    launch_offline_chromium,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
STRICT_PNG_BASENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
STRICT_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")


_REAL_ODDS_POLICY = FortunaSKAdapter._odds_policy


def setUpModule() -> None:
    # These cases are about the rest of the LIVE path; tests_r36_submit covers the odds-change stop.
    unittest.enterModuleContext(patch.object(FortunaSKAdapter, "_odds_policy", lambda self: None))


class PhaseBFNAdaptersE2ETest(unittest.TestCase):
    """Comprehensive real headless Chromium E2E tests for FortunaSK & NikeSK adapters."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cluster = PhaseBFNMockCluster()
        cls._pw = sync_playwright().start()
        try:
            cls._exe = chromium_executable(cls._pw)
            cls._browser = launch_offline_chromium(cls._pw, exe=cls._exe)
            cls._context = cls._browser.new_context(
                viewport={"width": 1280, "height": 900},
                device_scale_factor=1,
            )
            cls.bridge = PhaseBOfflineRouteBridge(cls.cluster)
            cls.bridge.attach(cls._context)
        except Exception:
            cls.cluster.close()
            cls._pw.stop()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls._context.close()
        cls._browser.close()
        cls._pw.stop()
        cls.cluster.close()

    def setUp(self) -> None:
        self.cluster.reset_all()
        self.bridge.reset_logs()
        self._pages: list = []
        self._tmpdir = tempfile.TemporaryDirectory(prefix="phaseb-fn-e2e-")
        self.audit_root = Path(self._tmpdir.name).resolve() / "audit"
        self._recorders: list[AuditRecorder] = []

    def tearDown(self) -> None:
        for rec in self._recorders:
            try:
                rec.close()
            except Exception:
                pass
        self._recorders.clear()
        for page in self._pages:
            try:
                page.close()
            except Exception:
                pass
        self._pages.clear()
        self._tmpdir.cleanup()
        self.assertEqual(
            self.bridge.continued_count,
            0,
            "Offline invariant violated: route.continue_ was called",
        )
        self.assertEqual(
            self.bridge.aborted,
            [],
            f"Unexpected external network egress attempted: {self.bridge.aborted}",
        )

    def _new_page(self):
        page = self._context.new_page()
        page._page_errors = []
        page.on("pageerror", lambda err: page._page_errors.append(str(err)))
        self._pages.append(page)
        return page

    def _new_recorder(self, **kwargs) -> AuditRecorder:
        params = dict(audit_root=self.audit_root, auto_prune=True)
        params.update(kwargs)
        rec = AuditRecorder(**params)
        self._recorders.append(rec)
        return rec

    def _armed_guard(
        self,
        *,
        max_stake_eur: int = 15,
        kill_switch: KillSwitch | None = None,
        env: dict[str, str] | None = None,
    ) -> PilotArmGuard:
        eff_env = {PHASE_B_LIVE_EXECUTION_ENV: "1"} if env is None else env
        return PilotArmGuard.armed(
            arm_token="e2e-pilot-arm-token-001",
            armed_by="e2e-harness",
            reason="offline_chromium_e2e",
            kill_switch=kill_switch or KillSwitch(),
            allowed_bookmakers=("FortunaSK", "NikeSK"),
            max_stake_eur=max_stake_eur,
            env=eff_env,
        )

    def _book_urls(self, bookmaker: str) -> tuple[str, str, str]:
        if bookmaker == "FortunaSK":
            return DEFAULT_FORTUNA_MATCH_URL, DEFAULT_FORTUNA_TICKETS_URL, DEFAULT_FORTUNA_LEDGER_URL
        return DEFAULT_NIKE_MATCH_URL, DEFAULT_NIKE_TICKETS_URL, DEFAULT_NIKE_LEDGER_URL

    def _book_target(self, bookmaker: str) -> dict[str, str]:
        srv = self.cluster.server(bookmaker)
        return {
            "market": str(srv.cfg["market_name"]),
            "selection": str(srv.cfg["selection_name"]),
            "selection_id": str(srv.cfg["selection_id"]),
            "market_id": str(srv.cfg["market_id"]),
            "event_name": str(srv.cfg["event_name"]),
        }

    def _dom_submit_clicks(self, page) -> int:
        val = page.evaluate("() => (window.__phasebMock && window.__phasebMock.submitClicks) || 0")
        return int(val or 0)

    def _assert_no_page_errors_or_dom_markers(self, page) -> None:
        self.assertEqual(getattr(page, "_page_errors", []), [], f"Uncaught JS errors: {page._page_errors}")
        injected = check_page_dom_unmutated_for_markers(page)
        self.assertEqual(injected, [], f"Bookmaker DOM was mutated with marker/overlay nodes: {injected}")

    def _assert_dir_and_file_permissions(self, attempt_dir: Path) -> None:
        self.assertEqual(stat.S_IMODE(os.lstat(self.audit_root).st_mode), DIR_MODE)
        self.assertEqual(stat.S_IMODE(os.lstat(attempt_dir).st_mode), DIR_MODE)
        for child in attempt_dir.iterdir():
            if child.name == ".active.lock":
                continue
            self.assertFalse(child.is_symlink(), f"Unexpected symlink in audit dir: {child}")
            self.assertEqual(
                stat.S_IMODE(os.lstat(child).st_mode),
                FILE_MODE,
                f"File {child.name} does not have 0600 permissions",
            )

    def _assert_marked_png_has_red_ring(self, attempt_dir: Path, step: dict) -> None:
        before_name = step.get("before_screenshot")
        marked_name = step.get("marked_screenshot")
        click_xy = step.get("click_xy")
        self.assertIsNotNone(before_name, f"Missing before_screenshot in step: {step}")
        self.assertIsNotNone(marked_name, f"Missing marked_screenshot in step: {step}")
        self.assertIsInstance(click_xy, dict, f"click_xy must be dict {{x,y}}: {step}")
        self.assertRegex(before_name, STRICT_PNG_BASENAME_RE)
        self.assertRegex(marked_name, STRICT_PNG_BASENAME_RE)

        raw_bytes = (attempt_dir / before_name).read_bytes()
        marked_bytes = (attempt_dir / marked_name).read_bytes()
        self.assertTrue(raw_bytes.startswith(PNG_MAGIC))
        self.assertTrue(marked_bytes.startswith(PNG_MAGIC))
        self.assertNotEqual(raw_bytes, marked_bytes, "Marked PNG copy must differ from raw before PNG")

        red_px = count_red_ring_pixels(raw_bytes, marked_bytes, click_xy)
        self.assertGreater(
            red_px,
            20,
            f"Expected non-zero red-ring marker pixels near {click_xy} on {marked_name}, found {red_px}",
        )

    # ------------------------------------------------------------------
    # 1. Full 2-leg success: FortunaSK Leg 1 + NikeSK Leg 2 + Forensic Audit
    # ------------------------------------------------------------------
    def test_01_full_two_leg_success_with_forensic_audit_and_red_ring_no_dom_mutation(self) -> None:
        # [P0-4] Python 3.11+ StrEnum contract: str(enum) == enum.value
        for enum_val in (
            AdapterPrepareStatus.READY,
            AdapterSubmitStatus.ACCEPTED,
            StornoStatus.STORNO_CONFIRMED,
            SessionHealthStatus.LOGGED_IN,
            AnomalyCode.NONE,
            AuditAction.SUBMIT_CLICK,
            AttemptStatus.HEDGED,
        ):
            self.assertEqual(str(enum_val), enum_val.value)

        # Enable Fortuna's dormant hidden modal password input (zero false-positive logout)
        # AND [P1-1] static Slovak "Prijať zmenu kurzu" checkbox in BOTH betslips (zero false REJECTED!)
        self.cluster.fortuna.configure(
            fortuna_hidden_password_modal=True,
            static_accept_odds_change_checkbox=True,
            odds_initial="2.15",
        )
        self.cluster.nike.configure(
            static_accept_odds_change_checkbox=True,
            odds_initial="2.12",
        )

        guard = self._armed_guard(max_stake_eur=15)
        rec = self._new_recorder(
            match="Slovan Bratislava - Spartak Trnava",
            sport="soccer",
            market="Zápas",
            dry_run=False,
        )

        p_fort = self._new_page()
        p_nike = self._new_page()
        fort_adapter = FortunaSKAdapter(p_fort, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
        nike_adapter = NikeSKAdapter(p_nike, audit=rec, pilot_guard=guard, poll_interval_s=0.05)

        # Leg 1: FortunaSK
        f_url, _, _ = self._book_urls("FortunaSK")
        f_tgt = self._book_target("FortunaSK")
        f_prep = fort_adapter.prepare_leg(
            f_url,
            f_tgt["market"],
            f_tgt["selection"],
            10,
            Decimal("2.05"),
            selection_id=f_tgt["selection_id"],
            market_id=f_tgt["market_id"],
            event_name=f_tgt["event_name"],
            leg="LEG1",
        )
        self.assertTrue(f_prep.ready, f"Fortuna prepare_leg failed: {f_prep}")
        self.assertEqual(f_prep.status, AdapterPrepareStatus.READY)
        self.assertEqual(f_prep.observed_odds, Decimal("2.15"))
        self.assertEqual(f_prep.stake_cents, 1000)
        self.assertEqual(f_prep.potential_payout_cents, 2150)
        self.assertEqual(self.cluster.fortuna.submit_hits, 0)

        f_sub = fort_adapter.submit_leg(f_prep, dry_run=False, leg="LEG1", receipt_timeout_s=5.0)
        self.assertEqual(f_sub.status, AdapterSubmitStatus.ACCEPTED, f"Fortuna submit failed: {f_sub}")
        self.assertFalse(f_sub.dry_run)
        self.assertIsNotNone(f_sub.ticket_id)
        self.assertTrue(str(f_sub.ticket_id).startswith("FRT-"))
        self.assertEqual(f_sub.accepted_stake_cents, 1000)
        self.assertEqual(f_sub.accepted_stake_eur, Decimal("10.00"))
        self.assertEqual(f_sub.accepted_odds, Decimal("2.15"))
        self.assertEqual(f_sub.storno_window_seconds, 600)
        self.assertEqual(self.cluster.fortuna.submit_hits, 1)
        self.assertEqual(self._dom_submit_clicks(p_fort), 1)
        self._assert_no_page_errors_or_dom_markers(p_fort)

        # Leg 2: NikeSK
        n_url, _, _ = self._book_urls("NikeSK")
        n_tgt = self._book_target("NikeSK")
        n_prep = nike_adapter.prepare_leg(
            n_url,
            n_tgt["market"],
            n_tgt["selection"],
            10,
            Decimal("2.05"),
            selection_id=n_tgt["selection_id"],
            market_id=n_tgt["market_id"],
            event_name=n_tgt["event_name"],
            leg="LEG2",
        )
        self.assertTrue(n_prep.ready, f"Nike prepare_leg failed: {n_prep}")
        self.assertEqual(n_prep.status, AdapterPrepareStatus.READY)
        self.assertEqual(n_prep.observed_odds, Decimal("2.12"))
        self.assertEqual(n_prep.stake_cents, 1000)
        self.assertEqual(n_prep.potential_payout_cents, 2120)
        self.assertEqual(self.cluster.nike.submit_hits, 0)

        n_sub = nike_adapter.submit_leg(n_prep, dry_run=False, leg="LEG2", receipt_timeout_s=5.0)
        self.assertEqual(n_sub.status, AdapterSubmitStatus.ACCEPTED, f"Nike submit failed: {n_sub}")
        self.assertFalse(n_sub.dry_run)
        self.assertIsNotNone(n_sub.ticket_id)
        self.assertTrue(str(n_sub.ticket_id).startswith("NKE-"))
        self.assertEqual(n_sub.accepted_stake_cents, 1000)
        self.assertEqual(n_sub.accepted_odds, Decimal("2.12"))
        self.assertEqual(n_sub.storno_window_seconds, 300)
        self.assertEqual(self.cluster.nike.submit_hits, 1)
        self.assertEqual(self._dom_submit_clicks(p_nike), 1)
        self._assert_no_page_errors_or_dom_markers(p_nike)

        # Finalize and inspect forensic audit bundle
        summary = rec.finish(
            status=AttemptStatus.HEDGED,
            execution_state="HEDGED",
            leg1_ticket_id=f_sub.ticket_id,
            leg2_ticket_id=n_sub.ticket_id,
        )
        attempt_dir = rec.attempt_dir
        self.assertEqual(summary.attempt_id, attempt_dir.name)
        self.assertRegex(summary.attempt_id, STRICT_ATTEMPT_ID_RE)
        self.assertEqual(summary.status, "HEDGED")
        self.assertEqual(summary.leg1_ticket_id, f_sub.ticket_id)
        self.assertEqual(summary.leg2_ticket_id, n_sub.ticket_id)
        self._assert_dir_and_file_permissions(attempt_dir)

        bundle = read_attempt(attempt_dir)
        self.assertFalse(bundle.is_partial)
        self.assertEqual(bundle.corrupt_lines, 0)

        actions_by_book = {
            bm: {s["action"] for s in bundle.steps if s.get("bookmaker") == bm}
            for bm in ("FortunaSK", "NikeSK")
        }
        required_actions = {
            "open_match",
            "check_login",
            "click_selection",
            "fill_stake",
            "submit_click",
            "read_receipt",
        }
        for bm in ("FortunaSK", "NikeSK"):
            self.assertTrue(
                required_actions.issubset(actions_by_book[bm]),
                f"{bm} missing expected audit actions: {required_actions - actions_by_book[bm]}",
            )

        # Verify before/after PNGs and non-zero red-ring pixels on PNG copy ONLY
        submit_steps = [s for s in bundle.steps if s.get("action") == "submit_click"]
        self.assertEqual(len(submit_steps), 2)
        for st in submit_steps:
            self.assertIsNotNone(st.get("before_screenshot"))
            self.assertIsNotNone(st.get("after_screenshot"))
            self._assert_marked_png_has_red_ring(attempt_dir, st)

        click_sel_steps = [s for s in bundle.steps if s.get("action") == "click_selection"]
        self.assertEqual(len(click_sel_steps), 2)
        for st in click_sel_steps:
            self._assert_marked_png_has_red_ring(attempt_dir, st)

    # ------------------------------------------------------------------
    # 2. dry_run=True (0 submit clicks on server + DOM) & pilot lock gate
    # ------------------------------------------------------------------
    def test_02_dry_run_zero_submit_clicks_and_pilot_lock_refusal_both_books(self) -> None:
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book):
                self.cluster.reset_all()
                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=True)
                adapter = get_execution_adapter(book, page, audit=rec, poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                tgt = self._book_target(book)

                prep = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertTrue(prep.ready, f"{book} prepare failed: {prep}")
                self.assertIsNotNone(prep.submit_xy)

                # Capture exact outerHTML and attach childList MutationObserver before dry_run submit
                # to prove ZERO DOM nodes are injected/mutated when drawing red-ring PNG marker!
                before_dry_html = page.evaluate("() => document.documentElement.outerHTML")
                page.evaluate(
                    """() => {
                      window.__dryRunMutations = [];
                      window.__dryRunObs = new MutationObserver(recs => {
                        for (const r of recs) window.__dryRunMutations.push(r.type + ':' + (r.target?.tagName || ''));
                      });
                      window.__dryRunObs.observe(document.documentElement, {
                        childList: true, subtree: true,
                      });
                    }"""
                )

                # Default dry_run=True MUST halt 1 mm before clicking Submit
                dry_res = adapter.submit_leg(prep)
                dry_mutations = page.evaluate(
                    "() => { window.__dryRunObs?.disconnect(); return window.__dryRunMutations || []; }"
                )
                after_dry_html = page.evaluate("() => document.documentElement.outerHTML")
                self.assertEqual(
                    dry_mutations,
                    [],
                    f"{book} dry_run=True + red-ring PNG marker MUST NOT add/remove DOM nodes: {dry_mutations}",
                )
                self.assertEqual(
                    before_dry_html,
                    after_dry_html,
                    f"{book} dry_run=True + red-ring PNG marker MUST leave bookmaker outerHTML byte-identical",
                )
                self.assertEqual(dry_res.status, AdapterSubmitStatus.DRY_RUN_HALT)
                self.assertTrue(dry_res.dry_run)
                self.assertIsNone(dry_res.ticket_id)
                self.assertIsNotNone(dry_res.submit_xy)
                self.assertGreater(dry_res.submit_xy[0], 0)
                self.assertGreater(dry_res.submit_xy[1], 0)

                # Prove ZERO submit clicks on BOTH mock HTTP server AND browser DOM!
                srv = self.cluster.server(book)
                self.assertEqual(srv.submit_hits, 0, f"{book} dry_run MUST send 0 submit HTTP calls")
                self.assertEqual(self._dom_submit_clicks(page), 0, f"{book} dry_run MUST click Submit 0 times in DOM")
                self._assert_no_page_errors_or_dom_markers(page)

                # Verify dry_run_halt recorded with pre_submit screenshot + red ring + sanitized DOM + exact (x, y)
                bundle = read_attempt(rec.attempt_dir)
                halt_steps = [s for s in bundle.steps if s.get("action") == "dry_run_halt"]
                self.assertEqual(len(halt_steps), 1, f"{book} expected 1 dry_run_halt step: {bundle.steps}")
                halt = halt_steps[0]
                self.assertIsNotNone(halt.get("dom_snapshot"))
                self.assertTrue((rec.attempt_dir / halt["dom_snapshot"]).is_file())
                self.assertEqual(halt["click_xy"], {"x": dry_res.submit_xy[0], "y": dry_res.submit_xy[1]})
                self._assert_marked_png_has_red_ring(rec.attempt_dir, halt)

                # Live submit refused without armed pilot lock (default disarmed guard)
                with self.assertRaises(PilotLockError):
                    adapter.submit_leg(prep, dry_run=False)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

                # Live submit refused with explicitly disarmed guard
                with self.assertRaises(PilotLockError):
                    adapter.submit_leg(prep, dry_run=False, pilot_guard=PilotArmGuard.disarmed())
                self.assertEqual(srv.submit_hits, 0)

                # Live submit refused when KillSwitch is engaged
                tripped_guard = self._armed_guard(kill_switch=KillSwitch(engaged=True))
                with self.assertRaises(KillSwitchEngagedError):
                    adapter.submit_leg(prep, dry_run=False, pilot_guard=tripped_guard)
                self.assertEqual(srv.submit_hits, 0)

                # Live submit refused when PHASE_B_READONLY_ONLY=1
                ro_guard = PilotArmGuard.armed(
                    arm_token="tok-ro",
                    allowed_bookmakers=(book,),
                    env={PHASE_B_LIVE_EXECUTION_ENV: "1", PHASE_B_READONLY_ONLY_ENV: "1"},
                )
                with self.assertRaises(PilotLockError):
                    adapter.submit_leg(prep, dry_run=False, pilot_guard=ro_guard)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

                # [P0-1] PHASE_B_LIVE_EXECUTION unset / "0" / "false" / "maybe" -> fail-closed PilotLockError, 0 clicks!
                for bad_env in ({}, {PHASE_B_LIVE_EXECUTION_ENV: "0"}, {PHASE_B_LIVE_EXECUTION_ENV: "false"}, {PHASE_B_LIVE_EXECUTION_ENV: "maybe"}):
                    bad_live_guard = PilotArmGuard.armed(
                        arm_token="tok-env-check",
                        allowed_bookmakers=(book,),
                        env=bad_env,
                    )
                    with self.assertRaises(PilotLockError, msg=f"{book} must refuse env={bad_env!r}"):
                        adapter.submit_leg(prep, dry_run=False, pilot_guard=bad_live_guard)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

                # cancel_leg_online dry_run=True also halts with 0 storno clicks, and dry_run=False refuses unarmed
                _, tickets_url, ledger_url = self._book_urls(book)
                ticket = srv.seed_ticket(stake_cents=1000, odds="2.15")
                storno_dry = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_eur=10,
                    tickets_url=tickets_url,
                    ledger_url=ledger_url,
                    dry_run=True,
                )
                self.assertEqual(storno_dry.status, StornoStatus.DRY_RUN_HALT)
                self.assertEqual(srv.storno_hits, 0)
                with self.assertRaises(PilotLockError):
                    adapter.cancel_leg_online(
                        ticket.ticket_id,
                        accepted_at=ticket.placed_at,
                        expected_stake_eur=10,
                        tickets_url=tickets_url,
                        ledger_url=ledger_url,
                        dry_run=False,
                    )
                self.assertEqual(srv.storno_hits, 0)
                rec.finish(status=AttemptStatus.DRY_RUN_COMPLETE)

    # ------------------------------------------------------------------
    # 3. Odds drop before submit -> fail-closed abort, 0 submit clicks
    # ------------------------------------------------------------------
    def test_03_odds_drop_during_prepare_and_before_submit_aborts_zero_clicks(self) -> None:
        guard = self._armed_guard()
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book, phase="after_select_prepare"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(odds_initial="2.15", odds_after_select="1.80")

                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                tgt = self._book_target(book)

                prep = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertFalse(prep.ready)
                self.assertEqual(prep.status, AdapterPrepareStatus.ODDS_DROPPED)
                self.assertEqual(prep.observed_odds, Decimal("1.80"))
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

            with self.subTest(bookmaker=book, phase="right_before_submit"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(odds_initial="2.15")

                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                tgt = self._book_target(book)

                prep = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertTrue(prep.ready)

                # Simulate live odds drop on the betslip right before submit_leg runs!
                page.evaluate(
                    """() => {
                      const el = document.getElementById('active-slip-odds');
                      if (el) { el.textContent = '1.82'; el.setAttribute('data-odds', '1.82'); }
                    }"""
                )
                sub = adapter.submit_leg(prep, dry_run=False, receipt_timeout_s=2.0)
                self.assertEqual(sub.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(sub.observed_odds, Decimal("1.82"))
                self.assertEqual(srv.submit_hits, 0, f"{book} MUST NOT click submit after odds drop")
                self.assertEqual(self._dom_submit_clicks(page), 0)

    def test_changed_slip_identity_at_same_odds_never_submits(self) -> None:
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book):
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=self._armed_guard(), poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                prep = adapter.prepare_leg(url, stake_eur=10, min_acceptable_odds=Decimal("2.05"),
                                           **self._book_target(book))
                self.assertTrue(prep.ready, prep)
                if book == "NikeSK":
                    leg = page.locator('[data-atid="ts-pick-view"]')
                    self.assertEqual(leg.get_attribute("id"), "te-pick-simple-678-49")
                    leg.evaluate("el => el.id = 'te-pick-simple-678-50'")
                else:
                    leg = page.locator('[data-test="betslip-leg"]')
                    icon = leg.locator(".betslip-leg__close > svg")
                    self._assert_no_page_errors_or_dom_markers(page)
                    icon.evaluate("svg => document.body.append(svg.cloneNode(true))")
                    self.assertEqual(len(check_page_dom_unmutated_for_markers(page)), 1)
                    page.locator("body > svg").evaluate("svg => svg.remove()")
                    icon.evaluate("svg => svg.setAttribute('fill', 'red')")
                    self.assertEqual(len(check_page_dom_unmutated_for_markers(page)), 1)
                    icon.evaluate("svg => svg.removeAttribute('fill')")
                    leg.locator('[data-test="betslip-leg-selection"]').evaluate(
                        "el => el.textContent = '1. polčas : Slovan Bratislava'"
                    )
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual(result.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(result.observed_odds, Decimal("2.15"))
                self.assertEqual(self.cluster.server(book).submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)
                page.evaluate("document.addEventListener('click', e => window.lastTarget = e.target.localName, true)")
                # A changed pick is no longer ours, even if the original DOM node survives.
                self.assertFalse(adapter.clear_betslip())
                self.assertIsNone(page.evaluate("window.lastTarget"))
                self.assertEqual(leg.count(), 1)
                self.assertEqual(page.locator("#betslip-count-badge").inner_text(), "1")
                self.assertFalse(page.locator("#betslip-empty-box").is_visible())
                self._assert_no_page_errors_or_dom_markers(page)

    def _prepare_ten(self, book, page):
        adapter = get_execution_adapter(book, page, pilot_guard=self._armed_guard(), poll_interval_s=0.05)
        prep = adapter.prepare_leg(self._book_urls(book)[0], stake_eur=10, min_acceptable_odds=Decimal("2.05"),
                                   **self._book_target(book))
        return adapter, prep

    def test_button_amount_other_than_the_stake_never_submits(self) -> None:
        button = '[data-test="betslip-submit"], [data-atid="te-submit"]'
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book, when="after prepare"):
                page = self._new_page()
                adapter, prep = self._prepare_ten(book, page)
                self.assertTrue(prep.ready, prep)
                self.assertEqual(page.locator(button).inner_text(), "Staviť 10 €")
                page.locator(button).evaluate("el => el.textContent = 'Staviť 11 €'")
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual((result.status, result.reason),
                                 (AdapterSubmitStatus.ABORTED, "pre_submit_stake_amount_mismatch"))
                self.assertEqual((self.cluster.server(book).submit_hits, self._dom_submit_clicks(page)), (0, 0))
            with self.subTest(bookmaker=book, when="during prepare"):
                page = self._new_page()
                page.add_init_script("document.addEventListener('input', () => { document.querySelector("
                                     f"{json.dumps(button)}).textContent = 'Staviť 11 €'; }})")
                _, prep = self._prepare_ten(book, page)
                self.assertFalse(prep.ready)
                self.assertEqual(prep.reason, "submit_amount_mismatch")
                self.assertEqual((self.cluster.server(book).submit_hits, self._dom_submit_clicks(page)), (0, 0))

    def test_fortuna_live_stops_without_a_proven_odds_change_choice(self) -> None:
        with patch.object(FortunaSKAdapter, "_odds_policy", _REAL_ODDS_POLICY):
            page = self._new_page()
            adapter, prep = self._prepare_ten("FortunaSK", page)
            self.assertTrue(prep.ready, prep)
            result = adapter.submit_leg(prep, dry_run=False)
        self.assertEqual((result.status, result.reason),
                         (AdapterSubmitStatus.ABORTED, "pre_submit_odds_policy_unproven"))
        self.assertEqual((self.cluster.fortuna.submit_hits, self._dom_submit_clicks(page)), (0, 0))

    # ------------------------------------------------------------------
    # 4. Max-stake cap banner below requested stake & non-whole-euro stake
    # ------------------------------------------------------------------
    def test_04_max_stake_cap_and_non_whole_euro_stake_abort_zero_clicks(self) -> None:
        guard = self._armed_guard()
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(max_stake_cap_eur=5)

                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                tgt = self._book_target(book)

                # (a) Max-stake cap banner (5 €) below requested stake (10 €) -> STAKE_CAPPED
                capped = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertFalse(capped.ready)
                self.assertEqual(capped.status, AdapterPrepareStatus.STAKE_CAPPED)
                self.assertEqual(capped.max_stake_cents, 500)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

                # (b) Non-whole-euro / invalid stakes -> INVALID_STAKE, 0 submit clicks
                for bad_stake in (Decimal("10.50"), 10.5, "10.50", 0, -5, True):
                    res_bad = adapter.prepare_leg(
                        url,
                        tgt["market"],
                        tgt["selection"],
                        bad_stake,  # type: ignore[arg-type]
                        Decimal("2.05"),
                        selection_id=tgt["selection_id"],
                        market_id=tgt["market_id"],
                        event_name=tgt["event_name"],
                    )
                    self.assertFalse(res_bad.ready)
                    self.assertEqual(
                        res_bad.status,
                        AdapterPrepareStatus.INVALID_STAKE,
                        f"{book} failed to reject invalid stake {bad_stake!r}: {res_bad}",
                    )
                self.assertEqual(srv.submit_hits, 0)

                # (c) Dynamic stake-cap banner injected right before submit -> submit_leg aborts with 0 clicks
                srv.configure(max_stake_cap_eur=None)
                prep_ok = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertTrue(prep_ok.ready)
                cap_attr = "data-test" if book == "FortunaSK" else "data-atid"
                cap_val = "stake-cap-banner" if book == "FortunaSK" else "te-stake-cap"
                page.evaluate(
                    """([attr, val]) => {
                      const d = document.createElement('div');
                      d.setAttribute(attr, val);
                      d.setAttribute('data-stake-cap', '4.00');
                      d.textContent = 'Maximálny vklad: 4,00 €';
                      document.querySelector('aside').prepend(d);
                    }""",
                    [cap_attr, cap_val],
                )
                sub_aborted = adapter.submit_leg(prep_ok, dry_run=False, receipt_timeout_s=2.0)
                self.assertEqual(sub_aborted.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

    # ------------------------------------------------------------------
    # 5. Leg 2 rejection -> Leg 1 online storno + DUAL-PROOF verification
    #    AND negative test: balance delta alone WITHOUT ledger proof fails closed!
    # ------------------------------------------------------------------
    def test_05_leg2_rejection_triggers_leg1_dual_proof_storno_and_balance_delta_only_fails_closed(self) -> None:
        guard = self._armed_guard()

        # (A) Full 2-leg scenario: FortunaSK Leg 1 ACCEPTED -> NikeSK Leg 2 REJECTED -> FortunaSK Storno DUAL-PROOF!
        self.cluster.fortuna.configure(submit_mode="accept", storno_mode="accept", odds_initial="2.15")
        self.cluster.nike.configure(submit_mode="reject", odds_initial="2.10")

        rec = self._new_recorder(match="Slovan Bratislava - Spartak Trnava", dry_run=False)
        p_fort = self._new_page()
        p_nike = self._new_page()
        fort = FortunaSKAdapter(p_fort, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
        nike = NikeSKAdapter(p_nike, audit=rec, pilot_guard=guard, poll_interval_s=0.05)

        f_url, _, _ = self._book_urls("FortunaSK")
        f_tgt = self._book_target("FortunaSK")
        f_prep = fort.prepare_leg(
            f_url, f_tgt["market"], f_tgt["selection"], 10, Decimal("2.05"),
            selection_id=f_tgt["selection_id"], market_id=f_tgt["market_id"], leg="LEG1",
            event_name=f_tgt["event_name"],
        )
        self.assertTrue(f_prep.ready)
        f_sub = fort.submit_leg(f_prep, dry_run=False, leg="LEG1", receipt_timeout_s=5.0)
        self.assertEqual(f_sub.status, AdapterSubmitStatus.ACCEPTED)
        self.assertEqual(self.cluster.fortuna.submit_hits, 1)

        n_url, _, _ = self._book_urls("NikeSK")
        n_tgt = self._book_target("NikeSK")
        n_prep = nike.prepare_leg(
            n_url, n_tgt["market"], n_tgt["selection"], 10, Decimal("2.05"),
            selection_id=n_tgt["selection_id"], market_id=n_tgt["market_id"], leg="LEG2",
            event_name=n_tgt["event_name"],
        )
        self.assertTrue(n_prep.ready)
        n_sub = nike.submit_leg(n_prep, dry_run=False, leg="LEG2", receipt_timeout_s=5.0)
        self.assertEqual(n_sub.status, AdapterSubmitStatus.REJECTED)
        self.assertEqual(self.cluster.nike.submit_hits, 1)

        # Trigger Leg 1 online storno on FortunaSK and verify DUAL PROOF!
        storno_res = fort.cancel_leg_online(
            str(f_sub.ticket_id),
            accepted_at=f_sub.accepted_at,
            expected_stake_eur=10,
            dry_run=False,
            confirm_timeout_s=5.0,
            leg="LEG1",
        )
        self.assertEqual(storno_res.status, StornoStatus.STORNO_CONFIRMED, f"Expected dual-proof storno: {storno_res}")
        self.assertTrue(storno_res.verified)
        self.assertFalse(storno_res.balance_delta_only)
        self.assertEqual(self.cluster.fortuna.storno_hits, 1)
        self.assertIsNotNone(storno_res.ticket_id_cancelled_proof)
        self.assertIsNotNone(storno_res.ledger_credit_proof)
        self.assertIsNotNone(storno_res.dual_proof)
        self.assertEqual(storno_res.ticket_id_cancelled_proof.ticket_id, f_sub.ticket_id)
        self.assertEqual(storno_res.ledger_credit_proof.ticket_id, f_sub.ticket_id)
        self.assertEqual(storno_res.ledger_credit_proof.refunded_cents, 1000)
        self.assertNotEqual(
            storno_res.ticket_id_cancelled_proof.cancellation_ref,
            storno_res.ledger_credit_proof.ledger_entry_id,
        )
        self.assertTrue(
            storno_res.dual_proof.is_complete_for(
                ticket_id=str(f_sub.ticket_id),
                bookmaker="FortunaSK",
                expected_refund_cents=1000,
                accepted_at=f_sub.accepted_at,
            )
        )
        self.assertEqual(self.cluster.fortuna.balance_cents, 25000)

        rec.finish(status=AttemptStatus.STORNO_CONFIRMED, leg1_ticket_id=f_sub.ticket_id)
        bundle = read_attempt(rec.attempt_dir)
        storno_actions = {s["action"] for s in bundle.steps}
        self.assertTrue({"open_tickets", "storno_click", "storno_confirm"}.issubset(storno_actions))
        self.assertTrue(
            bool(bundle.summary.storno and bundle.summary.storno.get("dual_proof_confirmed")),
            f"Expected attempt.json storno.dual_proof_confirmed=True: {bundle.summary.storno}",
        )

        # (B) Also verify NikeSK standalone online storno dual-proof (300s window)!
        self.cluster.nike.reset(storno_mode="accept")
        n_ticket = self.cluster.nike.seed_ticket(stake_cents=1000, odds="2.12")
        p_nike_storno = self._new_page()
        nike_rec = self._new_recorder(bookmaker="NikeSK", dry_run=False)
        nike_ad = NikeSKAdapter(p_nike_storno, audit=nike_rec, pilot_guard=guard, poll_interval_s=0.05)
        n_storno = nike_ad.cancel_leg_online(
            n_ticket.ticket_id,
            accepted_at=n_ticket.placed_at,
            expected_stake_eur=10,
            tickets_url=DEFAULT_NIKE_TICKETS_URL,
            ledger_url=DEFAULT_NIKE_LEDGER_URL,
            dry_run=False,
            confirm_timeout_s=5.0,
        )
        self.assertEqual(n_storno.status, StornoStatus.STORNO_CONFIRMED, f"Nike dual-proof storno failed: {n_storno}")
        self.assertTrue(n_storno.verified)
        self.assertEqual(n_storno.storno_window_seconds, 300)
        self.assertIsNotNone(n_storno.ticket_id_cancelled_proof)
        self.assertIsNotNone(n_storno.ledger_credit_proof)
        self.assertEqual(self.cluster.nike.storno_hits, 1)

        # (C) NEGATIVE TEST (BOTH books): balance delta alone WITHOUT explicit ledger credit proof MUST FAIL CLOSED!
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book, mode="balance_delta_only"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(storno_mode="balance_delta_only")
                ticket = srv.seed_ticket(stake_cents=1000, odds="2.15")
                # Reduce initial balance by stake so storno restores exact +10.00 EUR delta
                srv.configure(balance_cents=24000)

                _, t_url, l_url = self._book_urls(book)
                page = self._new_page()
                b_rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=b_rec, pilot_guard=guard, poll_interval_s=0.05)
                res = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_eur=10,
                    tickets_url=t_url,
                    ledger_url=l_url,
                    dry_run=False,
                    confirm_timeout_s=5.0,
                )
                # Balance DID increase on the mock server (+10 EUR), yet without explicit ledger credit -> FAIL CLOSED!
                self.assertEqual(srv.balance_cents, 25000)
                self.assertEqual(srv.storno_hits, 1)
                self.assertEqual(
                    res.status,
                    StornoStatus.STORNO_UNVERIFIED,
                    f"{book} balance delta alone MUST fail closed as STORNO_UNVERIFIED: {res}",
                )
                self.assertFalse(res.verified)
                self.assertTrue(res.balance_delta_only)
                self.assertIsNone(res.ledger_credit_proof)
                self.assertIsNotNone(res.dual_proof)
                with self.assertRaises(BalanceDeltaInsufficientError):
                    res.dual_proof.validate_complete(
                        ticket_id=ticket.ticket_id,
                        bookmaker=book,
                        expected_refund_cents=1000,
                        accepted_at=ticket.placed_at,
                    )

        # (D) [P0-2] NEGATIVE TEST (BOTH books): partial refund (400c on 500c ticket) with omitted
        #     expected_stake_cents and NO data-stake-cents / stake text in ticket row MUST fail closed!
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book, mode="partial_refund_omitted_expected_stake"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(
                    storno_mode="partial_refund",
                    partial_refund_cents=400,
                    omit_ticket_stake_dom=True,
                )
                ticket = srv.seed_ticket(stake_cents=500, odds="2.15")
                _, t_url, l_url = self._book_urls(book)
                page = self._new_page()
                p_rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=p_rec, pilot_guard=guard, poll_interval_s=0.05)
                res = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    tickets_url=t_url,
                    ledger_url=l_url,
                    dry_run=False,
                    confirm_timeout_s=5.0,
                )
                self.assertEqual(srv.storno_hits, 1)
                self.assertEqual(
                    res.status,
                    StornoStatus.STORNO_UNVERIFIED,
                    f"{book} partial refund without expected_stake_cents MUST fail closed: {res}",
                )
                self.assertFalse(res.verified)
                self.assertIsNotNone(res.ledger_credit_proof)
                self.assertEqual(res.ledger_credit_proof.refunded_cents, 400)

    # ------------------------------------------------------------------
    # 6. Storno failures (rejected / disabled / window expired) -> STORNO_FAILED + forensics
    # ------------------------------------------------------------------
    def test_06_storno_failures_return_storno_failed_with_forensic_screenshots_and_dom(self) -> None:
        guard = self._armed_guard()
        for book in ("FortunaSK", "NikeSK"):
            for mode in ("reject", "disabled", "window_expired"):
                with self.subTest(bookmaker=book, storno_mode=mode):
                    self.cluster.reset_all()
                    srv = self.cluster.server(book)
                    srv.configure(storno_mode=mode)
                    ticket = srv.seed_ticket(stake_cents=1000, odds="2.15")

                    _, t_url, l_url = self._book_urls(book)
                    page = self._new_page()
                    rec = self._new_recorder(bookmaker=book, dry_run=False)
                    adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                    res = adapter.cancel_leg_online(
                        ticket.ticket_id,
                        accepted_at=ticket.placed_at,
                        expected_stake_eur=10,
                        tickets_url=t_url,
                        ledger_url=l_url,
                        dry_run=False,
                        confirm_timeout_s=3.0,
                    )
                    self.assertEqual(res.status, StornoStatus.STORNO_FAILED, f"{book}/{mode}: {res}")
                    self.assertFalse(res.verified)
                    if mode in ("disabled", "window_expired"):
                        self.assertEqual(srv.storno_hits, 0)
                    else:
                        self.assertEqual(srv.storno_hits, 1)

                    rec.finish(status=AttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                    bundle = read_attempt(rec.attempt_dir)
                    has_png = any(a.endswith(".png") for a in bundle.artifacts)
                    has_dom = any(a.endswith("_dom.html") for a in bundle.artifacts)
                    self.assertTrue(has_png, f"{book}/{mode} missing forensic PNG screenshots: {bundle.artifacts}")
                    self.assertTrue(has_dom, f"{book}/{mode} missing forensic DOM snapshot: {bundle.artifacts}")
                    if mode == "reject":
                        # Reject mode clicks storno + confirm -> MUST have BOTH before and after PNGs!
                        self.assertTrue(
                            any(a.endswith("_before.png") for a in bundle.artifacts),
                            f"{book}/reject missing before PNG",
                        )
                        self.assertTrue(
                            any(a.endswith("_after.png") for a in bundle.artifacts),
                            f"{book}/reject missing after PNG",
                        )

    # ------------------------------------------------------------------
    # 7. Ambiguous submit timeout / dropped response -> UNCERTAIN with ZERO retry
    # ------------------------------------------------------------------
    def test_07_ambiguous_submit_timeout_and_dropped_response_uncertain_zero_retry(self) -> None:
        guard = self._armed_guard()
        for book in ("FortunaSK", "NikeSK"):
            for submit_mode in ("timeout", "dropped_response"):
                with self.subTest(bookmaker=book, submit_mode=submit_mode):
                    self.cluster.reset_all()
                    srv = self.cluster.server(book)
                    srv.configure(submit_mode=submit_mode)

                    page = self._new_page()
                    rec = self._new_recorder(bookmaker=book, dry_run=False)
                    adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                    url, _, _ = self._book_urls(book)
                    tgt = self._book_target(book)

                    prep = adapter.prepare_leg(
                        url,
                        tgt["market"],
                        tgt["selection"],
                        10,
                        Decimal("2.05"),
                        selection_id=tgt["selection_id"],
                        market_id=tgt["market_id"],
                        event_name=tgt["event_name"],
                    )
                    self.assertTrue(prep.ready)
                    self.assertEqual(srv.submit_hits, 0)

                    sub = adapter.submit_leg(prep, dry_run=False, receipt_timeout_s=0.6)
                    self.assertEqual(
                        sub.status,
                        AdapterSubmitStatus.UNCERTAIN,
                        f"{book}/{submit_mode} MUST return UNCERTAIN: {sub}",
                    )
                    # CRITICAL INVARIANT: ZERO blind retry -> server submit counter MUST be strictly 1!
                    self.assertEqual(
                        srv.submit_hits,
                        1,
                        f"{book}/{submit_mode} MUST send strictly 1 submit request (ZERO retry), got {srv.submit_hits}",
                    )
                    self.assertEqual(
                        self._dom_submit_clicks(page),
                        1,
                        f"{book}/{submit_mode} DOM submit clicks MUST be strictly 1",
                    )

                    rec.finish(status=AttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                    bundle = read_attempt(rec.attempt_dir)
                    sub_steps = [s for s in bundle.steps if s.get("action") == "submit_click"]
                    self.assertEqual(len(sub_steps), 1)
                    self.assertIsNotNone(sub_steps[0].get("before_screenshot"))
                    self.assertIsNotNone(sub_steps[0].get("after_screenshot"))
                    self.assertIsNotNone(sub_steps[0].get("dom_snapshot"))

    # ------------------------------------------------------------------
    # 8. Unexpected logout / 2FA / CAPTCHA / WAF -> fail-closed STOP, 0 submit clicks
    # ------------------------------------------------------------------
    def test_08_logout_2fa_captcha_waf_fail_closed_zero_submit_clicks(self) -> None:
        guard = self._armed_guard()
        expected_map = {
            "logged_out": (SessionHealthStatus.LOGGED_OUT, AnomalyCode.LOGGED_OUT),
            "guest_header_only": (SessionHealthStatus.LOGGED_OUT, AnomalyCode.LOGGED_OUT),
            "2fa": (SessionHealthStatus.NEEDS_ATTENTION, AnomalyCode.CHALLENGE_2FA_CAPTCHA),
            "captcha": (SessionHealthStatus.NEEDS_ATTENTION, AnomalyCode.CHALLENGE_2FA_CAPTCHA),
            "waf": (SessionHealthStatus.NEEDS_ATTENTION, AnomalyCode.ACCESS_DENIED_WAF),
        }
        for book in ("FortunaSK", "NikeSK"):
            url, tickets_url, _ = self._book_urls(book)
            tgt = self._book_target(book)
            for auth_mode, (expected_health, expected_anomaly) in expected_map.items():
                with self.subTest(bookmaker=book, auth_mode=auth_mode):
                    self.cluster.reset_all()
                    srv = self.cluster.server(book)
                    srv.configure(auth_mode=auth_mode)

                    page = self._new_page()
                    rec = self._new_recorder(bookmaker=book, dry_run=False)
                    adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)

                    prep = adapter.prepare_leg(
                        url,
                        tgt["market"],
                        tgt["selection"],
                        10,
                        Decimal("2.05"),
                        selection_id=tgt["selection_id"],
                        market_id=tgt["market_id"],
                        event_name=tgt["event_name"],
                    )
                    self.assertFalse(prep.ready)
                    self.assertEqual(prep.status, AdapterPrepareStatus.SESSION_UNHEALTHY)
                    self.assertIsNotNone(prep.session_health)
                    self.assertFalse(prep.session_health.healthy)
                    self.assertFalse(prep.session_health.logged_in)
                    self.assertEqual(
                        prep.session_health.status,
                        expected_health,
                        f"{book}/{auth_mode} unexpected session status: {prep.session_health}",
                    )
                    self.assertEqual(
                        prep.session_health.anomaly_code,
                        expected_anomaly,
                        f"{book}/{auth_mode} unexpected anomaly code: {prep.session_health}",
                    )
                    self.assertEqual(srv.submit_hits, 0)

            # Also verify exact live expired-session /user/betslips & /moje-tikety guest markers fail closed!
            with self.subTest(bookmaker=book, auth_mode="logged_out_on_tickets_page"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(auth_mode="logged_out")
                page = self._new_page()
                page.goto(tickets_url, wait_until="domcontentloaded")
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                health = adapter.check_session_health()
                self.assertFalse(health.healthy)
                self.assertFalse(health.logged_in)
                self.assertEqual(health.status, SessionHealthStatus.LOGGED_OUT)

            # Mid-flow unexpected logout right before submit_leg -> ABORTED, 0 submit clicks!
            with self.subTest(bookmaker=book, auth_mode="mid_flow_logout_before_submit"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                prep = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertTrue(prep.ready)
                # Inject live guest login button onto page right before submit_leg
                if book == "FortunaSK":
                    page.evaluate(
                        """() => {
                          const b = document.createElement('button');
                          b.id = 'login-btn';
                          b.textContent = 'Prihlásiť';
                          document.querySelector('header').appendChild(b);
                        }"""
                    )
                else:
                    page.evaluate(
                        """() => {
                          const b = document.createElement('button');
                          b.setAttribute('data-atid', 'header-login-button');
                          b.textContent = 'Prihlásiť sa';
                          document.querySelector('header').appendChild(b);
                        }"""
                    )
                sub = adapter.submit_leg(prep, dry_run=False, receipt_timeout_s=2.0)
                self.assertEqual(sub.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(self._dom_submit_clicks(page), 0)

        # FortunaSK visible password login modal MUST fail closed even if div#my-account-app is mounted!
        with self.subTest(bookmaker="FortunaSK", auth_mode="visible_password_modal_over_account_app"):
            self.cluster.reset_all()
            page = self._new_page()
            f_url, _, _ = self._book_urls("FortunaSK")
            page.goto(f_url, wait_until="domcontentloaded")
            page.evaluate(
                """() => {
                  const modal = document.createElement('div');
                  modal.setAttribute('role', 'dialog');
                  modal.setAttribute('aria-modal', 'true');
                  modal.innerHTML = '<input type="password" name="pw" placeholder="Heslo">';
                  document.body.appendChild(modal);
                }"""
            )
            adapter = FortunaSKAdapter(page, pilot_guard=guard, poll_interval_s=0.05)
            health = adapter.check_session_health()
            self.assertFalse(health.healthy)
            self.assertFalse(health.logged_in)
            self.assertEqual(health.status, SessionHealthStatus.LOGGED_OUT)

    # ------------------------------------------------------------------
    # 9. Forensic privacy redaction (0700/0600, 0 leaked secrets) & bounded retention
    # ------------------------------------------------------------------
    def test_09_forensic_privacy_redaction_permissions_and_bounded_retention_pruning(self) -> None:
        # (A) Privacy redaction + 0700/0600 permissions on real Chromium DOM with injected secret canaries
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(bookmaker=book, check="redaction_and_perms"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(inject_secrets=True)

                page = self._new_page()
                rec = self._new_recorder(
                    bookmaker=book,
                    dry_run=True,
                    meta={
                        "cookie_hdr": f"JSESSIONID={SECRET_CANARIES['jsessionid']}",
                        "auth_hdr": f"Authorization: Bearer {SECRET_CANARIES['jwt']} Basic {SECRET_CANARIES['basic_auth']}",
                        "proxy_url": f"http://{SECRET_CANARIES['proxy_user']}:{SECRET_CANARIES['proxy_pass']}@10.99.0.5:8080",
                        "colonless_proxy_url": f"http://{SECRET_CANARIES['colonless_proxy_token']}@10.0.0.1:8080/path",
                        "tg_url": f"https://api.telegram.org/bot987654321:{SECRET_CANARIES['telegram_bot_token_url']}/sendMessage",
                        "telegram_bot_token": SECRET_CANARIES["telegram_bot_token_raw"],
                        "tg_env_str": f"TELEGRAM_BOT_TOKEN=987654321:{SECRET_CANARIES['telegram_bot_token_env']}",
                        "vnc_password": SECRET_CANARIES["vnc_password"],
                        "user_email": SECRET_CANARIES["email"],
                        "iban": SECRET_CANARIES["iban"],
                    },
                )
                adapter = get_execution_adapter(book, page, audit=rec, poll_interval_s=0.05)
                url, _, _ = self._book_urls(book)
                tgt = self._book_target(book)

                prep = adapter.prepare_leg(
                    url,
                    tgt["market"],
                    tgt["selection"],
                    10,
                    Decimal("2.05"),
                    selection_id=tgt["selection_id"],
                    market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertTrue(prep.ready, f"{book} prepare with secret canaries failed: {prep}")
                dry_res = adapter.submit_leg(prep, dry_run=True)
                self.assertEqual(dry_res.status, AdapterSubmitStatus.DRY_RUN_HALT)
                self.assertEqual(srv.submit_hits, 0)
                rec.finish(status=AttemptStatus.DRY_RUN_COMPLETE)

                attempt_dir = rec.attempt_dir
                self._assert_dir_and_file_permissions(attempt_dir)

                dom_files = sorted(attempt_dir.glob("*_dom.html"))
                self.assertGreaterEqual(len(dom_files), 1, f"{book} expected saved DOM snapshots")

                text_blobs: list[tuple[str, str]] = [
                    ("timeline.jsonl", (attempt_dir / "timeline.jsonl").read_text(encoding="utf-8")),
                    ("attempt.json", (attempt_dir / "attempt.json").read_text(encoding="utf-8")),
                ]
                saw_redacted_marker_in_dom = False
                for df in dom_files:
                    content = df.read_text(encoding="utf-8")
                    text_blobs.append((df.name, content))
                    if "<REDACTED>" in content:
                        saw_redacted_marker_in_dom = True

                self.assertTrue(
                    saw_redacted_marker_in_dom,
                    f"{book} expected at least one DOM snapshot to contain <REDACTED> (proving canary DOM was captured & sanitized)",
                )

                for fname, blob in text_blobs:
                    for secret in ALL_SECRET_CANARY_VALUES:
                        self.assertNotIn(
                            secret,
                            blob,
                            f"{book} SECRET LEAKED in {fname}: {secret!r}",
                        )

        # (B) Bounded retention pruning — COUNT limit (with active-attempt immunity!)
        count_root = Path(self._tmpdir.name).resolve() / "audit_count_retention"
        page = self._new_page()
        page.goto(DEFAULT_FORTUNA_MATCH_URL, wait_until="domcontentloaded")
        real_png = page.screenshot(type="png")

        created_ids: list[str] = []
        base_ts = 1_765_800_000.0
        for idx in range(5):
            r = AuditRecorder(
                audit_root=count_root,
                attempt_id=f"cnt_{idx:02d}",
                bookmaker="FortunaSK",
                dry_run=True,
                max_attempts=3,
                max_total_bytes=50 * 1024 * 1024,
                created_at=base_ts + idx * 10.0,
                auto_prune=True,
            )
            r.record_step(
                action="open_match",
                state="PREPARE",
                bookmaker="FortunaSK",
                before_png=real_png,
                dom_html="<div>snapshot</div>",
                ts=base_ts + idx * 10.0,
            )
            r.finish(status=AttemptStatus.DRY_RUN_COMPLETE, finished_at=base_ts + idx * 10.0 + 1.0)
            created_ids.append(r.attempt_id)

        remaining_after_count = [a.attempt_id for a in list_attempts(count_root, newest_first=False)]
        self.assertEqual(
            len(remaining_after_count),
            3,
            f"Count retention must cap at 3 attempts, got {remaining_after_count}",
        )
        self.assertEqual(remaining_after_count, created_ids[-3:])

        # Active in-progress attempt MUST NEVER be pruned even if max_attempts=1
        active_rec = AuditRecorder(
            audit_root=count_root,
            attempt_id="active_keep",
            bookmaker="FortunaSK",
            dry_run=True,
            max_attempts=1,
            max_total_bytes=50 * 1024 * 1024,
            created_at=base_ts - 100.0,  # deliberately older timestamp!
            auto_prune=False,
        )
        self._recorders.append(active_rec)
        active_rec.record_step(action="open_match", state="PREPARE", before_png=real_png)
        prune_audit_root(count_root, max_attempts=1, max_total_bytes=50 * 1024 * 1024)
        self.assertTrue(active_rec.attempt_dir.is_dir(), "Active in-progress attempt must NEVER be pruned")
        active_rec.close()

        # (C) Bounded retention pruning — BYTE limit (real headless Chromium PNGs!)
        byte_root = Path(self._tmpdir.name).resolve() / "audit_byte_retention"
        byte_attempt_sizes: list[int] = []
        byte_ids: list[str] = []
        for idx in range(4):
            r = AuditRecorder(
                audit_root=byte_root,
                attempt_id=f"bytes_{idx:02d}",
                bookmaker="NikeSK",
                dry_run=True,
                max_attempts=100,
                max_total_bytes=50 * 1024 * 1024,
                created_at=base_ts + idx * 10.0,
                auto_prune=False,
            )
            r.record_step(
                action="dry_run_halt",
                state="PRE_SUBMIT",
                bookmaker="NikeSK",
                click_xy=(120, 120),
                before_png=real_png,
                after_png=real_png,
                dom_html="<div>" + ("x" * 2048) + "</div>",
                ts=base_ts + idx * 10.0,
            )
            r.finish(status=AttemptStatus.DRY_RUN_COMPLETE, finished_at=base_ts + idx * 10.0 + 1.0)
            byte_ids.append(r.attempt_id)
            byte_attempt_sizes.append(read_attempt(r.attempt_dir).total_bytes)

        self.assertGreater(byte_attempt_sizes[0], 5_000, "Expected realistic PNG bundle size > 5 KiB")
        # Set byte budget to allow ~1.5 attempts (strictly less than 2 attempts, greater than 1 attempt)
        tight_byte_cap = int(byte_attempt_sizes[-1] * 1.5)
        report = prune_audit_root(byte_root, max_attempts=100, max_total_bytes=tight_byte_cap)
        self.assertGreaterEqual(len(report.pruned_dirs), 2)
        remaining_bytes_attempts = list_attempts(byte_root, newest_first=False)
        self.assertEqual(len(remaining_bytes_attempts), 1)
        self.assertEqual(remaining_bytes_attempts[0].attempt_id, byte_ids[-1])
        self.assertLessEqual(report.remaining_bytes, tight_byte_cap)

    # ------------------------------------------------------------------
    # 10. Extra fail-closed guards (dirty betslip, locked/duplicate selection,
    #     missing cancel proof, storno timeout zero-retry, read-only query_ticket_status)
    # ------------------------------------------------------------------
    def test_10_extra_fail_closed_guards_storno_timeout_and_ticket_status_reconciliation(self) -> None:
        guard = self._armed_guard()
        for book in ("FortunaSK", "NikeSK"):
            url, t_url, l_url = self._book_urls(book)
            tgt = self._book_target(book)

            # (a) Dirty pre-existing betslip leg -> fail-closed BETSLIP_NOT_EMPTY, 0 submit clicks
            with self.subTest(bookmaker=book, guard="dirty_betslip"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(pre_existing_betslip_leg=True)
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                prep = adapter.prepare_leg(
                    url, tgt["market"], tgt["selection"], 10, Decimal("2.05"),
                    selection_id=tgt["selection_id"], market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertFalse(prep.ready)
                self.assertEqual(prep.status, AdapterPrepareStatus.BETSLIP_NOT_EMPTY)
                self.assertEqual(srv.submit_hits, 0)

            # (b) Suspended / locked selection (incl. Nike verified [data-atid="n1-bet-box-locked"]) -> fail closed
            with self.subTest(bookmaker=book, guard="suspended_selection"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(selection_suspended=True)
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                prep = adapter.prepare_leg(
                    url, tgt["market"], tgt["selection"], 10, Decimal("2.05"),
                    selection_id=tgt["selection_id"], market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertFalse(prep.ready)
                self.assertIn(
                    prep.status,
                    (AdapterPrepareStatus.SELECTION_SUSPENDED, AdapterPrepareStatus.SELECTION_NOT_FOUND),
                )
                if book == "NikeSK":
                    self.assertEqual(prep.status, AdapterPrepareStatus.SELECTION_SUSPENDED)
                self.assertEqual(srv.submit_hits, 0)

            # (c) Ambiguous duplicate selection -> SELECTION_AMBIGUOUS, 0 submit clicks
            with self.subTest(bookmaker=book, guard="duplicate_selection"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(duplicate_selection=True)
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                prep = adapter.prepare_leg(
                    url, tgt["market"], tgt["selection"], 10, Decimal("2.05"),
                    selection_id=tgt["selection_id"], market_id=tgt["market_id"],
                    event_name=tgt["event_name"],
                )
                self.assertFalse(prep.ready)
                self.assertEqual(prep.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
                self.assertEqual(srv.submit_hits, 0)

            # (d) Missing ticket-ID cancellation proof (ledger credit exists, ticket still open) -> fails closed!
            with self.subTest(bookmaker=book, guard="missing_cancel_proof"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(storno_mode="missing_cancel_proof")
                ticket = srv.seed_ticket(stake_cents=1000, odds="2.15")
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                res = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_eur=10,
                    tickets_url=t_url,
                    ledger_url=l_url,
                    dry_run=False,
                    confirm_timeout_s=0.6,
                )
                self.assertFalse(res.verified)
                self.assertNotEqual(res.status, StornoStatus.STORNO_CONFIRMED)
                self.assertEqual(srv.storno_hits, 1)

            # (e) Ambiguous storno timeout -> fail-closed UNCERTAIN/STORNO_UNVERIFIED with ZERO retry (storno_hits == 1 strictly!)
            with self.subTest(bookmaker=book, guard="storno_timeout_zero_retry"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                srv.configure(storno_mode="timeout")
                ticket = srv.seed_ticket(stake_cents=1000, odds="2.15")
                page = self._new_page()
                rec = self._new_recorder(bookmaker=book, dry_run=False)
                adapter = get_execution_adapter(book, page, audit=rec, pilot_guard=guard, poll_interval_s=0.05)
                res = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_eur=10,
                    tickets_url=t_url,
                    ledger_url=l_url,
                    dry_run=False,
                    confirm_timeout_s=0.6,
                )
                self.assertIn(res.status, (StornoStatus.UNCERTAIN, StornoStatus.STORNO_UNVERIFIED))
                self.assertFalse(res.verified)
                self.assertEqual(srv.storno_hits, 1, f"{book} storno timeout MUST NOT retry")

            # (f) Read-only query_ticket_status reconciliation (open -> PENDING, cancelled -> CANCELLED + dual-proof; 0 hits)
            with self.subTest(bookmaker=book, guard="query_ticket_status_reconciliation"):
                self.cluster.reset_all()
                srv = self.cluster.server(book)
                ticket = srv.seed_ticket(stake_cents=1000, odds="2.15", status="open")
                page = self._new_page()
                adapter = get_execution_adapter(book, page, pilot_guard=guard, poll_interval_s=0.05)
                q_open = adapter.query_ticket_status(
                    ticket.ticket_id,
                    expected_stake_cents=1000,
                    tickets_url=t_url,
                    ledger_url=l_url,
                )
                self.assertEqual(q_open.status, TicketStatus.PENDING)
                self.assertEqual(q_open.ticket_id, ticket.ticket_id)
                self.assertEqual(srv.submit_hits, 0)
                self.assertEqual(srv.storno_hits, 0)

                # Now cancel via storno, then verify read-only query_ticket_status reconciles dual-proof CANCELLED!
                st_res = adapter.cancel_leg_online(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_eur=10,
                    tickets_url=t_url,
                    ledger_url=l_url,
                    dry_run=False,
                    confirm_timeout_s=5.0,
                )
                self.assertEqual(st_res.status, StornoStatus.STORNO_CONFIRMED)
                q_cancelled = adapter.query_ticket_status(
                    ticket.ticket_id,
                    accepted_at=ticket.placed_at,
                    expected_stake_cents=1000,
                    tickets_url=t_url,
                    ledger_url=l_url,
                )
                self.assertEqual(q_cancelled.status, TicketStatus.CANCELLED)
                self.assertIsNotNone(q_cancelled.dual_proof)
                self.assertTrue(
                    q_cancelled.dual_proof.is_complete_for(
                        ticket_id=ticket.ticket_id,
                        bookmaker=book,
                        expected_refund_cents=1000,
                        accepted_at=ticket.placed_at,
                    )
                )
                self.assertEqual(srv.storno_hits, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
