"""Deterministic regression tests for R35 upstream safety fixes.

Commit 1 (`UPSTREAM-P1-5-DIRECT-CLEAR`):
- Ownership-verified `BaseBrowserExecutionAdapter.clear_betslip` (via `NikeSKAdapter`)
  and `FortunaSKAdapter.clear_betslip`: empty slip, owned single leg after `prepare_leg`
  and `recheck_prepared_leg`, live submit reset of `_last_owned_prepared`, foreign leg
  alone, foreign after ready, foreign beside owned (multi-leg), ambiguous leg, and
  `durableDryMark` acceptance in DRY-RUN vs strict rejection in LIVE/armed mode.
- `PilotEngine._clear_both_betslips_and_park` (`exec_client=None` fallback): foreign leg
  preservation, owned single-leg removal, and legacy `_DirectClearMock` ownership gating
  with `quarantine_slot=True` audit evidence.

Commit 2 (`UPSTREAM-R34B-CONDITIONAL-WINDOW-NONE`):
- `_remaining_storno_sec` and `_resolve_leg1_storno_deadline` across all 6 SK bookmakers
  (`FortunaSK=600s`, `NikeSK=300s`, `Tipos=60s`, `TipsportSK`/`MonacoBetSK` conditional
  `None` window with explicit deadline / `storno_activated=True` / fail-closed `False`/`None`,
  `Synottip` non-cancellable `0.0`/`None`, plus unknown/`Stake` fail-closed, `event_start_at`
  clamping, receipt-tighter-than-fixed deadline, and AST proof of zero `PILOT_LEG1_BOOKMAKER`
  hardcoding inside `_remaining_storno_sec`).
"""
from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal
import inspect
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from surebet.execution import pilot_engine as pe
from surebet.execution import tests_pilot_engine as eng
from surebet.execution import tests_pilot_prepare_veto as veto
from surebet.execution.adapters import base as adapter_base
from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    BaseBrowserExecutionAdapter,
    PilotArmGuard,
    _LegMark,
)
from surebet.execution.adapters.fortuna import FortunaSKAdapter
from surebet.execution.adapters.nike import NikeSKAdapter
from surebet.execution.adapters.tests_adapters import (
    FakeElement,
    _build_fortuna_match_driver,
)
from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotAttemptStatus,
    PilotPrepareResult,
    PrepareStatus,
    SessionHealthResult,
    PilotSessionStatus,
)


class _RecordingAudit:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def record_step(self, **kwargs: Any) -> int:
        seq = len(self.steps) + 1
        entry = dict(kwargs)
        entry["seq"] = seq
        self.steps.append(entry)
        return seq


class _LegacyDirectClearMock(MockPilotAdapter):
    """Legacy direct mock whose clear_betslip does NOT accept `prepared`."""

    def __init__(
        self,
        bookmaker: str,
        *,
        cleared: bool = True,
        prep_status: PrepareStatus = PrepareStatus.READY,
        prep_exc: Exception | None = None,
    ) -> None:
        super().__init__(bookmaker, emit_screenshots=False)
        self._cleared = cleared
        self._prep_status = prep_status
        self._prep_exc = prep_exc
        self.clear_calls = 0

    def prepare_leg(self, request, *, audit=None):  # type: ignore[override]
        if self._prep_exc is not None:
            raise self._prep_exc
        if self._prep_status != PrepareStatus.READY:
            return PilotPrepareResult(
                status=self._prep_status,
                bookmaker=self.bookmaker,
                observed_at=request.requested_at + 0.05,
                live_odds=None,
                selection_open=False,
                reason="foreign_leg_present",
            )
        return super().prepare_leg(request, audit=audit)

    def clear_betslip(self, *, audit=None, leg=None) -> bool:  # type: ignore[override]
        del audit, leg
        self.clear_calls += 1
        return self._cleared


class TestUpstreamP15DirectClear(unittest.TestCase):
    """Verify UPSTREAM-P1-5-DIRECT-CLEAR across Base/Nike, Fortuna, and PilotEngine."""

    def _prepare_slip_book(self, adapter, fields):
        return adapter.prepare_leg(
            fields["match_url"],
            fields["market"],
            fields["selection"],
            5,
            Decimal("1.90"),
            selection_id=fields["selection_id"],
            market_id=fields["market_id"],
            event_name=fields["event_name"],
        )

    def test_empty_slip_returns_true_zero_clicks_for_nike_and_fortuna(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, _fields, _foreign, legs, removed, counters = veto._slip_book(book)
                audit = _RecordingAudit()
                self.assertEqual(legs(), 0)
                if book == "NikeSK":
                    ok = BaseBrowserExecutionAdapter.clear_betslip(ad, audit=audit, leg="LEG2")
                else:
                    ok = ad.clear_betslip(audit=audit, leg="LEG1")
                self.assertTrue(ok)
                self.assertEqual(legs(), 0)
                self.assertEqual(len(removed), 0)
                self.assertEqual(counters["submit_clicks"], 0)
                self.assertEqual(audit.steps[-1]["outcome"], "ok")
                self.assertTrue(audit.steps[-1]["meta"]["already_empty"])
                self.assertNotIn("quarantine_slot", audit.steps[-1]["meta"])

    def test_owned_single_leg_clears_after_prepare_and_recheck(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            for via in ("implicit", "explicit_prepared", "after_recheck"):
                with self.subTest(book=book, via=via):
                    ad, fields, _foreign, legs, removed, counters = veto._slip_book(book)
                    prep = self._prepare_slip_book(ad, fields)
                    self.assertTrue(prep.ready, prep.reason)
                    self.assertEqual(legs(), 1)
                    if via == "after_recheck":
                        prep = ad.recheck_prepared_leg(prep, new_stake_eur=6)
                        self.assertTrue(prep.ready, prep.reason)
                    audit = _RecordingAudit()
                    if via == "explicit_prepared":
                        ok = ad.clear_betslip(prepared=prep, audit=audit, leg="LEG1")
                    else:
                        ok = ad.clear_betslip(audit=audit, leg="LEG1")
                    self.assertTrue(ok)
                    self.assertEqual(legs(), 0)
                    self.assertEqual(len(removed), 1)
                    self.assertEqual(counters["submit_clicks"], 0)
                    self.assertEqual(audit.steps[-1]["outcome"], "ok")
                    self.assertIsNone(ad._last_owned_prepared)

    def test_foreign_leg_alone_fails_closed_zero_clicks_and_quarantines(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, _fields, foreign, legs, removed, counters = veto._slip_book(book)
                foreign()
                self.assertEqual(legs(), 1)
                audit = _RecordingAudit()
                if book == "NikeSK":
                    ok = BaseBrowserExecutionAdapter.clear_betslip(ad, audit=audit, leg="LEG2")
                else:
                    ok = ad.clear_betslip(audit=audit, leg="LEG1")
                self.assertFalse(ok)
                self.assertEqual(legs(), 1)
                self.assertEqual(len(removed), 0)
                self.assertEqual(counters["submit_clicks"], 0)
                step = audit.steps[-1]
                self.assertEqual(step["outcome"], "clear_incomplete")
                self.assertEqual(step["error"], "unverified_preparation_or_session")
                self.assertIs(step["meta"]["quarantine_slot"], True)

    def test_foreign_after_ready_fails_closed_zero_clicks(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, fields, foreign, legs, removed, _counters = veto._slip_book(book)
                prep = self._prepare_slip_book(ad, fields)
                self.assertTrue(prep.ready, prep.reason)
                foreign(beside=False)
                self.assertEqual(legs(), 1)
                audit = _RecordingAudit()
                ok = ad.clear_betslip(audit=audit)
                self.assertFalse(ok)
                self.assertEqual(legs(), 1)
                self.assertEqual(len(removed), 0)
                step = audit.steps[-1]
                self.assertEqual(step["outcome"], "clear_incomplete")
                self.assertEqual(step["error"], "unverified_ownership")
                self.assertIs(step["meta"]["quarantine_slot"], True)

    def test_foreign_beside_owned_multileg_fails_closed_zero_clicks(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, fields, foreign, legs, removed, _counters = veto._slip_book(book)
                prep = self._prepare_slip_book(ad, fields)
                self.assertTrue(prep.ready, prep.reason)
                foreign(beside=True)
                self.assertEqual(legs(), 2)
                audit = _RecordingAudit()
                ok = ad.clear_betslip(prepared=prep, audit=audit)
                self.assertFalse(ok)
                self.assertEqual(legs(), 2)
                self.assertEqual(len(removed), 0)
                step = audit.steps[-1]
                self.assertEqual(step["outcome"], "clear_incomplete")
                self.assertEqual(step["error"], "unverified_ownership")
                self.assertIs(step["meta"]["quarantine_slot"], True)

    def test_ambiguous_leg_fails_closed_zero_clicks(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, fields, _foreign, legs, removed, _counters = veto._slip_book(book)
                prep = self._prepare_slip_book(ad, fields)
                self.assertTrue(prep.ready, prep.reason)
                # Strip native identity from the rendered row to make it ambiguous.
                row = ad._betslip_leg_elements()[0]
                row.attrs.clear()
                row.children.pop("[data-selection-id]", None)
                row.text = "Ambiguous text only"
                audit = _RecordingAudit()
                ok = ad.clear_betslip(prepared=prep, audit=audit)
                self.assertFalse(ok)
                self.assertEqual(legs(), 1)
                self.assertEqual(len(removed), 0)
                step = audit.steps[-1]
                self.assertEqual(step["outcome"], "clear_incomplete")
                self.assertEqual(step["error"], "unverified_ownership")
                self.assertIs(step["meta"]["quarantine_slot"], True)

    def test_durable_dry_mark_allowed_in_dry_run_and_rejected_in_live_or_armed(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                # 1. DRY-RUN (disarmed guard, dry_run=True): succeeds with 1 click.
                ad_dry, fields, _foreign, legs_dry, rem_dry, _ = veto._slip_book(book)
                prep_dry = self._prepare_slip_book(ad_dry, fields)
                self.assertTrue(prep_dry.ready and prep_dry._leg_mark is not None)
                mark = prep_dry._leg_mark
                ad_dry._last_owned_prepared = None
                self.assertTrue(ad_dry.clear_betslip(mark=mark, dry_run=True))
                self.assertEqual(legs_dry(), 0)
                self.assertEqual(len(rem_dry), 1)

                # 2. Explicit dry_run=False (LIVE): rejected with 0 clicks + quarantine_slot=True.
                ad_live, fields_l, _foreign_l, legs_l, rem_l, _ = veto._slip_book(book)
                prep_l = self._prepare_slip_book(ad_live, fields_l)
                self.assertTrue(prep_l.ready and prep_l._leg_mark is not None)
                mark_l = prep_l._leg_mark
                ad_live._last_owned_prepared = None
                audit_live = _RecordingAudit()
                self.assertFalse(ad_live.clear_betslip(mark=mark_l, dry_run=False, audit=audit_live))
                self.assertEqual(legs_l(), 1)
                self.assertEqual(len(rem_l), 0)
                self.assertIs(audit_live.steps[-1]["meta"]["quarantine_slot"], True)

                # 3. Armed PilotArmGuard (even with default dry_run=None or clear_owned_leg):
                # strictly rejected with 0 clicks.
                guard = PilotArmGuard.armed(arm_token="arm-r35-test", env={"PHASE_B_LIVE_EXECUTION": "1"})
                ad_live._pilot_guard = guard
                audit_armed = _RecordingAudit()
                self.assertFalse(ad_live.clear_betslip(mark=mark_l, audit=audit_armed))
                self.assertFalse(ad_live.clear_owned_leg(mark_l, audit=audit_armed))
                self.assertEqual(legs_l(), 1)
                self.assertEqual(len(rem_l), 0)
                self.assertIs(audit_armed.steps[-1]["meta"]["quarantine_slot"], True)

    def test_suspended_mark_cannot_replace_live_identity(self) -> None:
        for book in ("NikeSK", "FortunaSK"):
            with self.subTest(book=book):
                ad, fields, _, legs, removed, counters = veto._slip_book(book)
                prep = self._prepare_slip_book(ad, fields)
                self.assertTrue(prep.ready and prep._leg_mark is not None)
                partial = replace(prep, status=AdapterPrepareStatus.SELECTION_SUSPENDED, ready=False,
                                  betslip_verified=False, selection_open=False, _leg_identity=None)
                self.assertFalse(ad.clear_betslip(prepared=partial, dry_run=False))
                ad._last_owned_prepared = partial
                self.assertFalse(ad.clear_betslip(dry_run=False))
                self.assertFalse(ad.clear_prepared_leg(partial, dry_run=False))
                # Broker acquires an unarmed slot before it builds a submit guard.
                with patch.dict("os.environ", {"PHASE_B_LIVE_EXECUTION": "1"}):
                    self.assertFalse(ad.clear_prepared_leg(partial))
                    self.assertFalse(ad.clear_betslip(mark=partial._leg_mark))
                guard = PilotArmGuard.armed(arm_token="arm-r35-test", env={"PHASE_B_LIVE_EXECUTION": "1"})
                with patch.object(ad, "_pilot_guard", guard):
                    self.assertFalse(ad.clear_prepared_leg(partial))
                    self.assertFalse(ad.clear_betslip(dry_run=True))
                    self.assertFalse(ad.clear_betslip(prepared=partial))
                self.assertEqual((legs(), len(removed), counters["submit_clicks"]), (1, 0, 0))
                self.assertTrue(ad.clear_prepared_leg(partial))
                self.assertEqual((legs(), len(removed)), (0, 1))

    def test_live_submit_dispatch_resets_last_owned_prepared(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15", submit_mode="timeout")
        guard = PilotArmGuard.armed(arm_token="arm-r35-reset", env={"PHASE_B_LIVE_EXECUTION": "1"})
        ad = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = ad.prepare_leg(
            drv.url, "Zápas", "Slovan", 5, Decimal("2.10"),
            selection_id="ufo:opt:m1-k1-1", market_id="ufo:mkt:m1-k1", event_name="Slovan - Trnava",
        )
        self.assertTrue(prep.ready)
        self.assertIs(ad._last_owned_prepared, prep)
        # Put a remove control on the leg so we can prove unowned clear_betslip won't click it after live submit.
        remove_btn = FakeElement(text="x")
        state["betslip_wrapper"].children['[data-test="betslip-leg"]'][0].children[
            '[data-test="betslip-leg-remove-button"]'
        ] = [remove_btn]
        self.assertEqual(ad.submit_leg(prep, dry_run=False).reason, "receipt_binding_unverified")
        self.assertEqual(state["submit_clicks"], 0)
        ad.receipt_binding_verified = True
        self.assertEqual(ad.submit_leg(prep, dry_run=False).reason, "pre_submit_odds_policy_unproven")
        self.assertEqual(state["submit_clicks"], 0)
        # Isolate dispatch in the fake driver; Fortuna's real allowlist stays empty.
        with patch.object(ad, "_odds_policy", return_value="fixture"), \
                patch.object(ad, "_safe_odds_policies", frozenset({"fixture"})):
            ad.submit_leg(prep, dry_run=False, receipt_timeout_s=0.05)
        self.assertEqual(state["submit_clicks"], 1)
        self.assertIsNone(ad._last_owned_prepared)
        self.assertFalse(ad.clear_betslip())
        self.assertEqual(remove_btn.click_count, 0)

    def test_pilot_engine_direct_fallback_preserves_foreign_leg_and_clears_owned_leg(self) -> None:
        for with_foreign in (True, False):
            with self.subTest(with_foreign=with_foreign), tempfile.TemporaryDirectory() as td:
                ad_fe, fields_fe, foreign_fe, legs_fe, rem_fe, _cnt_fe = veto._slip_book("FortunaSK")
                if with_foreign:
                    foreign_fe()
                na_ok = MockPilotAdapter("NikeSK", emit_screenshots=False)
                engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                    td, fortuna=ad_fe, nike=na_ok, env={"PHASE_B_LIVE_EXECUTION": "0"}, arm_live=False
                )
                try:
                    engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=eng.T0)
                    for bk in ("FortunaSK", "NikeSK"):
                        engine.store.update_session_state(
                            bk,
                            SessionHealthResult(
                                bookmaker=bk,
                                status=PilotSessionStatus.LOGGED_IN,
                                logged_in=True,
                                checked_at=eng.T0,
                                balance_minor=25000,
                            ),
                        )
                    engine.adapters["FortunaSK"].clear_betslip = ad_fe.clear_betslip
                    opp = eng._make_opp(now_ts=eng.T0)
                    opp = replace(
                        opp,
                        legs=(
                            replace(
                                opp.legs[0],
                                match_url=fields_fe["match_url"],
                                market_id=fields_fe["market_id"],
                                selection_id=fields_fe["selection_id"],
                                market_name="Zápas",
                                selection_name=fields_fe["selection"],
                            ),
                            opp.legs[1],
                        ),
                    )
                    orig_na_prep = na_ok.prepare_leg

                    def _trip_stop(*args: Any, **kw: Any) -> Any:
                        store.latch_halt(code="test_stop", reason="stop", now_ts=eng.T0)
                        return orig_na_prep(*args, **kw)

                    with patch.object(na_ok, "prepare_leg", _trip_stop):
                        engine.execute_opportunity(opp, now_ts=eng.T0)

                    if with_foreign:
                        self.assertEqual(legs_fe(), 1, "foreign leg must remain intact")
                        self.assertEqual(len(rem_fe), 0, "foreign leg must suffer 0 remove clicks")
                    else:
                        self.assertEqual(legs_fe(), 0, "owned single leg must be cleanly removed")
                        self.assertEqual(len(rem_fe), 1, "owned single leg must be clicked once")
                finally:
                    for obj in (store, journal, bt_led):
                        if obj is not None:
                            obj.close()

    def test_pilot_engine_legacy_direct_clear_mock_requires_owned_prepare(self) -> None:
        # 1. Unowned prepare failure (e.g. BETSLIP_NOT_EMPTY -> UNCERTAIN): legacy mock clear_betslip NOT called.
        with tempfile.TemporaryDirectory() as td:
            fa = _LegacyDirectClearMock(PILOT_LEG1_BOOKMAKER, cleared=True, prep_status=PrepareStatus.UNCERTAIN)
            na = _LegacyDirectClearMock(PILOT_LEG2_BOOKMAKER, cleared=True, prep_status=PrepareStatus.READY)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                td, fortuna=fa, nike=na, env={"PHASE_B_LIVE_EXECUTION": "0"}, arm_live=False
            )
            try:
                engine.update_config({"mode": "dry_run", "allow_unverified_pilot": True}, now_ts=eng.T0)
                res = engine.execute_opportunity(eng._make_opp(now_ts=eng.T0), now_ts=eng.T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertEqual(fa.clear_calls, 0, "legacy clear_betslip must NOT be called without ownership proof")
                self.assertEqual(na.clear_calls, 1, "owned leg 2 legacy clear_betslip should still clear")
                detail = engine.get_audit_detail(res.attempt_id)
                cleanup_steps = [
                    s for s in detail["timeline"]
                    if s.get("state") == "CLEANUP" and s.get("action") == "clear_betslip"
                ]
                self.assertTrue(cleanup_steps)
                self.assertEqual(cleanup_steps[0]["outcome"], "clear_incomplete")
                self.assertEqual(cleanup_steps[0]["error"], "unverified_ownership")
                self.assertIs(cleanup_steps[0]["meta"]["quarantine_slot"], True)
            finally:
                for obj in (store, journal, bt_led):
                    if obj is not None:
                        obj.close()

        # 2. Owned prepare on both legs -> legacy mock clear_betslip called once per leg -> DRY_RUN_COMPLETE.
        with tempfile.TemporaryDirectory() as td:
            fa = _LegacyDirectClearMock(PILOT_LEG1_BOOKMAKER, cleared=True, prep_status=PrepareStatus.READY)
            na = _LegacyDirectClearMock(PILOT_LEG2_BOOKMAKER, cleared=True, prep_status=PrepareStatus.READY)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                td, fortuna=fa, nike=na, env={"PHASE_B_LIVE_EXECUTION": "0"}, arm_live=False
            )
            try:
                engine.update_config({"mode": "dry_run", "allow_unverified_pilot": True}, now_ts=eng.T0)
                res = engine.execute_opportunity(eng._make_opp(now_ts=eng.T0), now_ts=eng.T0)
                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
                self.assertEqual((fa.clear_calls, na.clear_calls), (1, 1))
            finally:
                for obj in (store, journal, bt_led):
                    if obj is not None:
                        obj.close()


class TestUpstreamR34bConditionalStornoWindow(unittest.TestCase):
    """Verify UPSTREAM-R34B-CONDITIONAL-WINDOW-NONE fixes in pilot_engine."""

    def test_remaining_storno_sec_has_no_hardcoded_pilot_leg1_bookmaker(self) -> None:
        src = inspect.getsource(pe._remaining_storno_sec)
        tree = ast.parse(src)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertNotIn("PILOT_LEG1_BOOKMAKER", names)

    def test_fixed_window_books_exact_remaining_and_deadline(self) -> None:
        for book, window in (("Tipos", 60.0), ("NikeSK", 300.0), ("FortunaSK", 600.0)):
            with self.subTest(book=book):
                self.assertIsNone(pe._remaining_storno_sec(book, None, 1000.0))
                self.assertEqual(pe._remaining_storno_sec(book, 1000.0, 1000.0), window)
                self.assertEqual(pe._remaining_storno_sec(book, 1000.0, 1015.0), window - 15.0)
                self.assertEqual(pe._remaining_storno_sec(book, 1000.0, 1000.0 + window + 1.0), 0.0)
                self.assertEqual(pe._resolve_leg1_storno_deadline(book, 1000.0), 1000.0 + window)

                # Receipt deadline tighter than fixed window wins.
                tight = 1000.0 + 25.0
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(book, 1000.0, ticket_deadline_at=tight),
                    tight,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, 1005.0, ticket_deadline_at=tight),
                    20.0,
                )

                # Receipt deadline looser than fixed window is still capped by fixed window.
                loose = 1000.0 + window + 120.0
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(book, 1000.0, ticket_deadline_at=loose),
                    1000.0 + window,
                )

                # Event start earlier than deadline clamps both helpers.
                early_start = 1000.0 + 18.0
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(book, 1000.0, event_start_at=early_start),
                    early_start,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, 1008.0, event_start_at=early_start),
                    10.0,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, early_start, event_start_at=early_start),
                    0.0,
                )

    def test_conditional_window_none_books_zero_typeerror_and_fail_closed(self) -> None:
        for book in ("TipsportSK", "MonacoBetSK"):
            with self.subTest(book=book):
                # Without explicit deadline and without storno_activated=True -> fail closed (0.0 / None), NO TypeError!
                for act in (None, False):
                    self.assertEqual(
                        pe._remaining_storno_sec(book, 1000.0, 1000.0, storno_activated=act),
                        0.0,
                    )
                    self.assertIsNone(
                        pe._resolve_leg1_storno_deadline(book, 1000.0, storno_activated=act)
                    )

                # Explicit ticket deadline works (and clamps to event_start_at if earlier).
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(book, 1000.0, ticket_deadline_at=1045.0),
                    1045.0,
                )
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(
                        book, 1000.0, event_start_at=1020.0, ticket_deadline_at=1045.0
                    ),
                    1020.0,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, 1010.0, ticket_deadline_at=1045.0),
                    35.0,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(
                        book, 1000.0, 1010.0, event_start_at=1020.0, ticket_deadline_at=1045.0
                    ),
                    10.0,
                )
                # Explicit deadline but storno_activated=False still fails closed in _remaining_storno_sec.
                self.assertEqual(
                    pe._remaining_storno_sec(
                        book, 1000.0, 1010.0, ticket_deadline_at=1045.0, storno_activated=False
                    ),
                    0.0,
                )

                # Confirmed storno_activated=True without explicit deadline -> 30s min window (clamped by event_start_at).
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(book, 1000.0, storno_activated=True),
                    1030.0,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, 1005.0, storno_activated=True),
                    25.0,
                )
                self.assertEqual(
                    pe._resolve_leg1_storno_deadline(
                        book, 1000.0, event_start_at=1012.0, storno_activated=True
                    ),
                    1012.0,
                )
                self.assertEqual(
                    pe._remaining_storno_sec(
                        book, 1000.0, 1005.0, event_start_at=1012.0, storno_activated=True
                    ),
                    7.0,
                )
                # Event already started at acceptance -> None / 0.0.
                self.assertIsNone(
                    pe._resolve_leg1_storno_deadline(
                        book, 1000.0, event_start_at=999.0, storno_activated=True
                    )
                )

    def test_non_cancellable_and_unknown_books_fail_closed(self) -> None:
        for book in ("Synottip", "Stake", "UnknownBook"):
            with self.subTest(book=book):
                self.assertEqual(
                    pe._remaining_storno_sec(book, 1000.0, 1000.0, storno_activated=True, ticket_deadline_at=1500.0),
                    0.0,
                )
                self.assertIsNone(
                    pe._resolve_leg1_storno_deadline(
                        book, 1000.0, storno_activated=True, ticket_deadline_at=1500.0
                    )
                )


if __name__ == "__main__":
    unittest.main()
