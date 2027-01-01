"""R24 comprehensive tests: Warm Pre-Warmed Browser Pool (FortunaSK + NikeSK),
Parallel Leg Preparation + Synchronized Pre-Submit Barrier, Strictly Sequential Live Submit,
Warm Keep-Alive Reuse, Clean SIGINT Teardown (0 SingletonLock), and Millisecond Latency Waterfall.

100% offline: uses deterministic mock slot launchers over real AF_UNIX ``phaseb-exec-broker``,
real ``PilotEngine``, real ``PilotStore`` (SQLite WAL), real ``ExecutionJournal``, and real
``PilotSessionKeeper``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from typing import Any, Callable
import unittest

from surebet.execution.adapter import CancelStatus, DualProofCancellationEvidence
from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    PrepareLegResult,
    SessionHealthResult as AdapterSessionHealth,
    SessionHealthStatus,
    StornoStatus,
    SubmitLegResult,
)
from surebet.execution.journal import ExecutionJournal
from surebet.execution.pilot_contracts import (
    PILOT_LATENCY_WATERFALL_SCHEMA,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotSessionStatus,
    SessionHealthResult,
    build_latency_waterfall,
    compute_desired_warm,
    normalize_warm_pool,
    sanitize_latency_waterfall,
)
from surebet.execution.pilot_engine import PilotEngine
from surebet.execution.pilot_exec_bridge import (
    PilotDeferError,
    UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
    UnixSocketExecClient,
    arb_opp_to_pilot_opportunity,
)
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore
from surebet.execution.state_machine import (
    CreditFinality,
    BalanceDeltaObservation,
    CancellationProof,
    LedgerRefundConfirmation,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXEC_BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"


def _load_exec_broker_mod():
    loader = importlib.machinery.SourceFileLoader("_test_r24_phaseb_exec_broker", str(EXEC_BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


EXEC_BROKER = _load_exec_broker_mod()


class _FakeNavResponse:
    def __init__(self, url: str) -> None:
        self.url = url

    def to_response_meta(self) -> dict[str, Any]:
        return {"url": self.url, "status": 200}


class _FakeWarmDriver:
    def __init__(self, bookmaker: str) -> None:
        self.bookmaker = bookmaker
        self.url: str = "about:blank"
        self.goto_urls: list[str] = []
        self.park_calls: int = 0

    def goto(self, url: str, *, timeout_ms: int = 25000) -> _FakeNavResponse:
        del timeout_ms
        self.url = url
        self.goto_urls.append(url)
        return _FakeNavResponse(url)

    def park_blank(self) -> str:
        self.park_calls += 1
        self.url = "about:blank"
        return "about:blank"

    def query_all(self, selector: str) -> list[Any]:
        del selector
        return []


class _FakeWarmAdapter:
    """Deterministic instrumented mock adapter supporting parallel prep, recheck, clear_betslip, submit, cancel."""

    receipt_binding_verified = True  # Simulated receipts only.

    def __init__(
        self,
        bookmaker: str,
        *,
        live_odds: str = "2.10",
        balance_minor: int = 10_000,
        recheck_odds: str | None = None,
        prep_barrier: threading.Barrier | None = None,
        prep_delay_s: float = 0.0,
        on_prepare: Callable[[], None] | None = None,
        on_submit_start: Callable[[str], None] | None = None,
        on_submit_end: Callable[[str], None] | None = None,
        submit_delay_s: float = 0.0,
        clock: Callable[[], float] | None = None,
        event_log: list[tuple[str, str, float]] | None = None,
        clear_result: bool = True,
        clear_raises: bool = False,
    ) -> None:
        self.bookmaker = bookmaker
        self.clear_result = clear_result
        self.clear_raises = clear_raises
        self.live_odds = Decimal(live_odds)
        self.recheck_odds: Decimal | None = Decimal(recheck_odds) if recheck_odds is not None else None
        self.balance_minor = balance_minor
        self.prep_barrier = prep_barrier
        self.prep_delay_s = prep_delay_s
        self.on_prepare = on_prepare
        self.on_submit_start = on_submit_start
        self.on_submit_end = on_submit_end
        self.submit_delay_s = submit_delay_s
        self._clock = clock or time.time
        self.event_log = event_log if event_log is not None else []
        self._pilot_guard: Any = None

        self.prepare_calls: list[dict[str, Any]] = []
        self.recheck_calls: list[dict[str, Any]] = []
        self.clear_betslip_calls: int = 0
        self.slip_empty = True
        self.submit_calls: list[dict[str, Any]] = []
        self.ticket_seq = 0
        self.receipt_suffix = ""
        self.cancel_calls: list[dict[str, Any]] = []
        self.health_calls: int = 0

    def check_session_health(self, *, response_meta=None, audit=None, leg=None) -> AdapterSessionHealth:
        del response_meta, audit, leg
        self.health_calls += 1
        return AdapterSessionHealth(
            bookmaker=self.bookmaker,
            healthy=True,
            status=SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            checked_at=float(self._clock()),
            balance_minor=self.balance_minor,
            detail="ok",
        )

    def clear_betslip(self, *, audit=None, leg=None) -> bool:
        del audit, leg
        self.clear_betslip_calls += 1
        self.event_log.append(("clear_betslip", self.bookmaker, time.monotonic()))
        if self.clear_raises:
            raise RuntimeError("clear_betslip_boom")
        self.slip_empty = self.clear_result
        return self.clear_result

    def _confirmed_empty(self):
        return self.slip_empty, "ok" if self.slip_empty else "betslip_has_existing_legs:1"

    def clear_prepared_leg(self, prepared, *, audit=None):
        # Like the real adapters, a correction (new odds, stake cap) still owns the leg it picked.
        return prepared is not None and self.clear_betslip(audit=audit)

    def prepare_leg(
        self,
        match_url: str,
        market: str,
        selection: str,
        stake_eur: int,
        min_acceptable_odds: Decimal,
        *,
        fixture=None,
        selection_id=None,
        market_id=None,
        event_name=None,
        expected_odds=None,
        allow_balance_below_stake=False,
        audit=None,
        leg=None,
    ) -> PrepareLegResult:
        t0 = time.monotonic()
        started_wall = float(self._clock())
        self.event_log.append(("prepare_start", self.bookmaker, t0))
        self.slip_empty = False
        self.prepare_calls.append(
            {
                "match_url": match_url,
                "stake_eur": stake_eur,
                "expected_odds": str(expected_odds or min_acceptable_odds),
            }
        )
        if self.prep_barrier is not None:
            # Will deadlock/BrokenBarrierError if caller executes legs serially!
            self.prep_barrier.wait()
        if self.on_prepare is not None:
            self.on_prepare()
        if self.prep_delay_s > 0:
            time.sleep(self.prep_delay_s)

        now = float(self._clock())
        total_ms = round((time.monotonic() - t0) * 1000.0, 2)
        self.event_log.append(("prepare_end", self.bookmaker, time.monotonic()))
        sh = self.check_session_health()
        if audit is not None:
            audit.record_step(
                bookmaker=self.bookmaker,
                leg=leg,
                state="PREPARE",
                action="fill_stake",
                outcome="ok",
                expected_odds=expected_odds or min_acceptable_odds,
                observed_odds=self.live_odds,
                stake_cents=stake_eur * 100,
                ts=now,
            )
        status = AdapterPrepareStatus.READY if self.live_odds >= min_acceptable_odds else AdapterPrepareStatus.ODDS_DROPPED

        self._last_owned_prepared = PrepareLegResult(
            storno_available=status == AdapterPrepareStatus.READY,
            storno_deadline_at=now + 240,
            market_id=market_id, selection_id=selection_id,
            ready=(status == AdapterPrepareStatus.READY),
            status=status,
            bookmaker=self.bookmaker,
            match_url=match_url,
            market=market,
            selection=selection,
            stake_eur=stake_eur,
            min_acceptable_odds=min_acceptable_odds,
            prepared_at=now,
            observed_odds=self.live_odds,
            betslip_verified=True,
            selection_open=True,
            prepare_token=f"tok-{self.bookmaker}-{stake_eur}",
            session_health=sh,
            reason="ok" if status == AdapterPrepareStatus.READY else "odds_shifted",
            metadata={
                "prepared_stake_cents": stake_eur * 100,
                "timings": {
                    "open_match_started_at": started_wall,
                    "open_match_done_ms": round(total_ms * 0.4, 2),
                    "check_login_ms": round(total_ms * 0.1, 2),
                    "select_and_odds_ms": round(total_ms * 0.3, 2),
                    "fill_stake_ms": round(total_ms * 0.2, 2),
                    "ready_for_submit_at": now,
                    "total_prep_ms": total_ms,
                },
            },
        )

        return self._last_owned_prepared

    def recheck_prepared_leg(
        self,
        prepared: PrepareLegResult,
        *,
        new_stake_eur: int | None = None,
        min_acceptable_odds: Decimal | None = None,
        audit=None,
        leg=None,
        now_ts=None,
    ) -> PrepareLegResult:
        del audit, leg
        eff_stake = int(new_stake_eur) if new_stake_eur is not None else int(prepared.stake_eur)
        eff_odds = self.recheck_odds if self.recheck_odds is not None else self.live_odds
        eff_min = min_acceptable_odds if min_acceptable_odds is not None else prepared.min_acceptable_odds
        self.recheck_calls.append({"stake_eur": eff_stake, "live_odds": str(eff_odds)})
        self.event_log.append(("recheck", self.bookmaker, time.monotonic()))
        now = float(now_ts) if now_ts is not None else float(self._clock())
        status = AdapterPrepareStatus.READY if eff_odds >= eff_min else AdapterPrepareStatus.ODDS_DROPPED
        self._last_owned_prepared = PrepareLegResult(
            ready=(status == AdapterPrepareStatus.READY),
            market_id=prepared.market_id, selection_id=prepared.selection_id,
            status=status,
            bookmaker=self.bookmaker,
            match_url=prepared.match_url,
            market=prepared.market,
            selection=prepared.selection,
            stake_eur=eff_stake,
            min_acceptable_odds=eff_min,
            prepared_at=now,
            observed_odds=eff_odds,
            betslip_verified=True,
            selection_open=True,
            prepare_token=f"tok-{self.bookmaker}-recheck-{eff_stake}",
            session_health=prepared.session_health,
            reason="recheck_ok" if status == AdapterPrepareStatus.READY else "recheck_odds_shifted",
            metadata={"prepared_stake_cents": eff_stake * 100, "in_place_recheck": True},
        )

        return self._last_owned_prepared

    def supervised_storno_evidence(self, prepared):
        return prepared is self._last_owned_prepared and prepared.ready

    def submit_leg(
        self,
        prepared: PrepareLegResult,
        *,
        dry_run: bool = True,
        pilot_guard: Any = None,
        audit=None,
        leg=None,
    ) -> SubmitLegResult:
        del pilot_guard
        if not dry_run and not (self._submit_trace.authorize() and self._submit_trace.before_press()):
            raise AssertionError('missing final proof')
        if not dry_run:
            self._submit_trace.mark("click_delivered")
        t0 = time.monotonic()
        self.event_log.append(("submit_start" if not dry_run else "dry_submit", self.bookmaker, t0))
        if not dry_run and self.on_submit_start is not None:
            self.on_submit_start(self.bookmaker)
        if not dry_run and self.submit_delay_s > 0:
            time.sleep(self.submit_delay_s)
        self.submit_calls.append(
            {
                "dry_run": dry_run,
                "stake_eur": prepared.stake_eur,
                "odds": str(prepared.observed_odds),
                "started_mono": t0,
            }
        )
        now = float(self._clock())
        if audit is not None:
            audit.record_step(
                bookmaker=self.bookmaker,
                leg=leg,
                state="SUBMIT",
                action="dry_run_stop_before_submit" if dry_run else "live_submit_confirmed",
                outcome="dry_run_stopped" if dry_run else "accepted",
                observed_odds=prepared.observed_odds,
                stake_cents=prepared.stake_eur * 100,
                ts=now,
            )
        if dry_run:
            return SubmitLegResult(
                status=AdapterSubmitStatus.DRY_RUN_HALT,
                bookmaker=self.bookmaker,
                dry_run=True,
                observed_at=now,
                observed_odds=prepared.observed_odds,
                submit_selector='button[data-test="submit"]',
                submit_xy=(640, 480),
                reason="dry_run_stop_before_submit",
            )
        t_end = time.monotonic()
        self.submit_calls[-1]["ended_mono"] = t_end
        self.event_log.append(("submit_end", self.bookmaker, t_end))
        if self.on_submit_end is not None:
            self.on_submit_end(self.bookmaker)
        self.ticket_seq += 1
        prefix = "fortuna" if self.bookmaker == "FortunaSK" else "nike"
        # Synthetic native response, independent of the broker's submit request.
        index = 1 if prefix == "fortuna" else 2
        intent = f"pilot-{audit.attempt_id}:LEG{index}"
        row = dict(schema="provider_receipt/v1", bookmaker=self.bookmaker, leg=index,
                   fixture=f"{prefix}-fix-1{self.receipt_suffix}", market_id=f"{prefix}-mkt-1",
                   selection_id=f"{prefix}-sel-1", outcome="over" if index == 1 else "under",
                   intent_id=intent, status="accepted", proof_ref=f"offline-{index}",
                   provider_at=now, observed_at=now, ticket_id=f"TKT-{self.bookmaker}-{self.ticket_seq:03d}",
                   accepted_cents=prepared.stake_eur * 100, accepted_odds=str(prepared.observed_odds),
                   accepted_at=now, storno_activated=True, ticket_storno_deadline_at=now+300.)
        return SubmitLegResult(
            status=AdapterSubmitStatus.ACCEPTED,
            intent_id=intent, provider_receipts=[row], storno_activated=True,
            bookmaker=self.bookmaker,
            dry_run=False,
            observed_at=now,
            ticket_id=f"TKT-{self.bookmaker}-{self.ticket_seq:03d}",
            fixture=f"{prefix}-fix-1{self.receipt_suffix}", market_id=f"{prefix}-mkt-1",
            selection_id=f"{prefix}-sel-1", outcome="over" if prefix == "fortuna" else "under",
            accepted_stake_cents=prepared.stake_eur * 100,
            accepted_odds=prepared.observed_odds,
            accepted_at=now,
            storno_window_seconds=300,
            storno_deadline_at=now + 300.0,
            reason="accepted",
        )

    def cancel_leg_online(
        self,
        ticket_id: str,
        *,
        expected_refund_cents: int | None = None,
        expected_stake_cents: int | None = None,
        accepted_at: float | None = None,
        event_start_at: float | None = None,
        requested_at: float | None = None,
        ticket_storno_deadline_at: float | None = None,
        dry_run: bool = True,
        pilot_guard: Any = None,
        audit=None,
        leg=None,
    ) -> Any:
        del accepted_at, event_start_at, dry_run, pilot_guard, audit, leg
        refund = int(expected_refund_cents or expected_stake_cents or 700)
        now = float(self._clock())
        self.cancel_calls.append({"ticket_id": ticket_id, "expected_stake_cents": refund,
                                  "requested_at": requested_at,
                                  "deadline": ticket_storno_deadline_at})
        self.event_log.append(("cancel_leg_online", self.bookmaker, time.monotonic()))
        ev = DualProofCancellationEvidence(
            cancellation_proof=CancellationProof(
                ticket_id=ticket_id,
                bookmaker=self.bookmaker,
                cancellation_ref=f"STORNO-{ticket_id}",
                cancelled_at=now,
                evidence_type="provider_cancellation_receipt",
            ),
            ledger_refund=LedgerRefundConfirmation(
                ticket_id=ticket_id,
                bookmaker=self.bookmaker,
                ledger_entry_id=f"LEDGER-{ticket_id}",
                refunded_cents=refund,
                confirmed_at=now,
                currency="EUR",
                source="ledger_payment",
                # Synthetic refund; test clock is advanced separately from the result.
                direction="credit",
                entry_type="storno_refund",
                schema="refund_credit/v1", provider_status="fixture_final",
                credit_finality=CreditFinality.FINAL, observed_at=now,
            ),
            balance_delta=BalanceDeltaObservation(
                bookmaker=self.bookmaker,
                delta_cents=refund,
                observed_at=now,
                ticket_id=ticket_id,
            ),
        )

        class _CancelRes:
            status = StornoStatus.STORNO_CONFIRMED
            bookmaker = self.bookmaker
            observed_at = now
            verified = True
            dry_run = False
            dual_proof = ev
            dual_proof_confirmed = True
            refunded_cents = refund
            reason = "storno_confirmed"

        _CancelRes.ticket_id = ticket_id
        return _CancelRes()


class _ExecBrokerThread:
    """Context manager running real ``phaseb-exec-broker`` AF_UNIX dispatch in a background thread."""

    def __init__(self, sock_path: Path, handler: Any) -> None:
        self._sock_path = sock_path
        self._handler = handler
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def _serve(self) -> None:
        assert self._listener is not None
        self._listener.settimeout(0.1)
        allowed = {os.geteuid()}
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-exec-broker") as pool:
            while not self._stop.is_set():
                self._handler.check_idle_expiry()
                try:
                    conn, _ = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                pool.submit(EXEC_BROKER._handle_client_conn, conn, self._handler, allowed)

    def __enter__(self) -> Path:
        if self._sock_path.exists():
            self._sock_path.unlink()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self._sock_path))
        os.chmod(str(self._sock_path), 0o600)
        self._listener.listen(16)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self._sock_path

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        try:
            self._handler.cleanup_all(reason="test_teardown")
        except Exception:
            pass
        try:
            if self._sock_path.exists():
                self._sock_path.unlink()
        except OSError:
            pass


def _make_arb_opp(
    now_ts: float,
    *,
    fortuna_odds: float = 2.10,
    nike_odds: float = 2.15,
    obs1_offset_s: float = 0.45,
    obs2_offset_s: float = 0.20,
    detected_offset_s: float = 0.08,
    dispatched_offset_s: float = 0.03,
) -> dict[str, Any]:
    return {
        "key": "football|slovan|spartak|totals_2.5",
        "state": "active",
        "klass": "confirmed",
        "market": "totals_2.5",
        "label": "Slovan Bratislava - Spartak Trnava",
        "profit": 3.0,
        "live": False,
        "detected_at": now_ts - detected_offset_s,
        "pilot_dispatched_at": now_ts - dispatched_offset_s,
        "identity_verified": True,
        "identity_provisional": False,
        "settlement": "verified",
        "settlement_status": "verified",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "event": {
            "id": "ev-slovan-spartak-1",
            "sport": "football",
            "league": "Nike liga",
            "home": "Slovan Bratislava",
            "away": "Spartak Trnava",
            "start": now_ts + 7200.0,
            "live": False,
        },
        "legs": [
            {
                "bookmaker": "FortunaSK",
                "outcome": "over",
                "selection_name": "Viac ako 2.5",
                "market_name": "Počet gólov v zápase",
                "event_name": "Slovan Bratislava - Spartak Trnava",
                "price": fortuna_odds,
                "confirmed_at": now_ts - 0.15,
                "observed_at": now_ts - obs1_offset_s,
                "status": "open",
                "hud_event_url": "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnava",
                "native_start": now_ts + 7200.0,
                "fixture": "fortuna-fix-1",
                "market_id": "fortuna-mkt-1",
                "selection_id": "fortuna-sel-1",
                "semantics": {"family": "totals", "total": 2.5, "period": "ft", "ot": False},
            },
            {
                "bookmaker": "NikeSK",
                "outcome": "under",
                "selection_name": "Menej ako 2.5",
                "market_name": "Počet gólov v zápase",
                "event_name": "Slovan Bratislava - Spartak Trnava",
                "price": nike_odds,
                "confirmed_at": now_ts - 0.10,
                "observed_at": now_ts - obs2_offset_s,
                "status": "open",
                "hud_event_url": "https://www.nike.sk/tipovanie/futbal/slovan-trnava",
                "native_start": now_ts + 7200.0,
                "fixture": "nike-fix-1",
                "market_id": "nike-mkt-1",
                "selection_id": "nike-sel-1",
                "semantics": {"family": "totals", "total": 2.5, "period": "ft", "ot": False},
            },
        ],
    }


def _warm_request(now):
    from .tests_r38_receipts import dispatch_row
    from .tests_live_settlement import lab_row
    opp = arb_opp_to_pilot_opportunity(lab_row(dict(dispatch_row(now), actionable_until=now+15)), now_ts=now)
    return replace(opp, legs=tuple(replace(l, ticket_storno_deadline_at=now+280) for l in opp.legs),
                   identity_valid_until=now+20)


def _seed_logged_in_sessions(store: PilotStore, now_ts: float) -> None:
    for bk in ("FortunaSK", "NikeSK"):
        store.update_session_state(
            bk,
            {
                "bookmaker": bk,
                "status": "logged_in",
                "logged_in": True,
                "healthy": True,
                "checked_at": now_ts,
                "currency": "EUR",
                "balance_minor": 10_000,
                "detail": "ok",
            },
            now_ts=now_ts,
        )


class TestPilotWarmParallelAndWaterfall(unittest.TestCase):
    def _historical_terms(self):
        # R24 simulates larger, adjustable stakes. Its broker cannot obtain
        # the fixed micro mandate; test that independent boundary separately.
        from unittest.mock import patch
        from .tests_live_settlement import lab_rules
        self.enterContext(lab_rules())
        self.enterContext(patch("surebet.execution.adapters.submit_trace.APPROVED_STORNO_RESERVE_S", 2))
        self.enterContext(patch.object(EXEC_BROKER.ExecBrokerHandler, "_financial_check", return_value=None))
        self.enterContext(patch.object(PilotEngine, "_micro_grant", return_value=None))

    def test_unverified_receipt_never_publishes_live_readiness(self):
        from types import SimpleNamespace
        from .adapters.fortuna import FortunaSKAdapter
        from .adapters.nike import NikeSKAdapter
        from .adapters.tipsport import TipsportDryRunAdapter

        for cls in (FortunaSKAdapter, NikeSKAdapter, TipsportDryRunAdapter):
            with self.subTest(adapter=cls.__name__):
                adapter = cls.__new__(cls)
                handler = EXEC_BROKER.ExecBrokerHandler.__new__(EXEC_BROKER.ExecBrokerHandler)
                handler._pair = ("FortunaSK", cls.BOOKMAKER)
                handler._state_lock = threading.RLock()
                handler._active_audit_session = object()
                handler._slot_tab_count = lambda _: 1
                handler._active_dry_run = False
                handler._owned_cleanup_cache, handler._prepared_cache, handler._submit_ready = {}, {}, {}
                handler._prepare_blocked = {cls.BOOKMAKER}
                prep = SimpleNamespace(ready=True, status="READY", bookmaker=cls.BOOKMAKER, prepared_at=time.time(),
                                       selection_open=True, observed_odds=Decimal("2.10"), storno_available=False,
                                       metadata={"receipt_binding_verified": True})
                out = handler._publish_prepare(cls.BOOKMAKER, handler._active_audit_session, prep, "warm", 0,
                                               adapter=adapter)["result"]
                self.assertFalse(out["ready"])
                self.assertEqual(out["reason"], "receipt_binding_unverified")
                self.assertFalse(out["metadata"]["receipt_binding_verified"])
                self.assertFalse(handler._submit_ready)

    def test_submit_rechecks_prepared_native_ids_and_binding_before_adapter(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        for index, book in enumerate(("FortunaSK", "NikeSK")):
            for change in ({"market_id": "different"}, {"selection_id": "different"},
                           {"market_id": None}, {"selection_id": None}, {"verified": False}):
                with self.subTest(book=book, change=change):
                    handler = EXEC_BROKER.ExecBrokerHandler.__new__(EXEC_BROKER.ExecBrokerHandler)
                    handler._active_dry_run = False
                    handler._active_attempt_id = "offline"
                    handler._pair = ("FortunaSK", "NikeSK")
                    handler._env = {"PHASE_B_LIVE_EXECUTION": "1"}
                    handler._first_accepted = bool(index)
                    handler._state_lock = threading.RLock()
                    handler._active_audit_session = Mock()
                    prep = SimpleNamespace(ready=True, bookmaker=book, stake_eur=5, observed_odds=Decimal("2.10"),
                                           market_id=change.get("market_id", "m"), selection_id=change.get("selection_id", "s"))
                    adapter = Mock(_last_owned_prepared=prep, receipt_binding_verified=change.get("verified", True))
                    handler._prepared_cache = {book: prep}
                    handler._submit_ready = {book: prep}
                    if not index:
                        handler._submit_ready["NikeSK"] = object()
                    handler._prepare_blocked = set()
                    handler._bookmaker_slot_ready_for_submit = lambda _: True
                    handler._make_live_guard_if_authorized = Mock()
                    handler._acquire_bookmaker = Mock(return_value=(adapter, None, "warm", 0))
                    request = dict(leg=f"LEG{index+1}", armed_token=True, stake_eur=5, expected_odds="2.10",
                                   fixture="f", market_id="m", selection_id="s", outcome="home",
                                   press_deadline=time.time() + 10)
                    req = dict(attempt_id="offline", dry_run=False, request=request, _proof=Mock())
                    result = handler._run_bookmaker_op("submit_leg", req, (book,), "offline", handler._active_audit_session)
                    self.assertEqual(adapter.submit_leg.call_count, 0)
                    self.assertEqual(result.get("error"), "submit_mismatch")
                    req["_proof"].assert_not_called()

    def test_submit_refusal_binds_to_one_observed_press_and_the_requested_native_selection(self):
        self._historical_terms()
        from types import SimpleNamespace
        from unittest.mock import Mock

        for index, book in enumerate(("FortunaSK", "NikeSK")):
            for fault in ("foreign", "absent", "intent", "ticket", "missing_press", "late", "stale", "bound", "old_fill"):
                with self.subTest(book=book, fault=fault):
                    h = EXEC_BROKER.ExecBrokerHandler.__new__(EXEC_BROKER.ExecBrokerHandler)
                    h._active_dry_run = False
                    h._active_attempt_id = "offline"
                    h._pair = ("FortunaSK", "NikeSK")
                    h._env = {"PHASE_B_LIVE_EXECUTION": "1"}
                    h._first_accepted = bool(index)
                    h._state_lock = threading.RLock()
                    h._active_audit_session = Mock()
                    intent = f"pilot-offline:LEG{index+1}"
                    prep = SimpleNamespace(ready=True, bookmaker=book, stake_eur=5, observed_odds=Decimal("2.10"),
                                           storno_deadline_at=time.time()+30,
                                           market_id="m", selection_id="s")
                    adapter = Mock(_last_owned_prepared=prep, receipt_binding_verified=True)
                    h._prepared_cache = {book: prep}
                    h._submit_ready = dict.fromkeys(h._pair, prep)
                    h._prepare_blocked = set()
                    h._bookmaker_slot_ready_for_submit = lambda _: True
                    h._make_live_guard_if_authorized = Mock()
                    h._acquire_bookmaker = Mock(return_value=(adapter, None, "warm", 0))

                    def refuse(*args, **kwargs):
                        trace = adapter._submit_trace
                        if fault != "missing_press":
                            self.assertTrue(trace.authorize() and trace.before_press())
                            trace.mark("click_delivered")
                        if fault == "old_fill":
                            return SubmitLegResult(AdapterSubmitStatus.ACCEPTED, book, False, time.time(),
                                ticket_id="ticket", accepted_stake_cents=500, accepted_odds=Decimal("2.10"),
                                accepted_at=time.time(), fixture="f", market_id="m", selection_id="s",
                                outcome="home", intent_id="other")
                        observed = time.time() + {"late": 60, "stale": -1}.get(fault, 0)
                        row = dict(schema="provider_receipt/v1", bookmaker=book, leg=index+1, fixture="f",
                                   market_id="m", selection_id="s", outcome="home", intent_id=intent,
                                   status="rejected", proof_ref="refusal", provider_at=observed, observed_at=observed)
                        return SimpleNamespace(status=AdapterSubmitStatus.REJECTED, bookmaker=book, dry_run=False,
                            observed_at=observed, provider_receipts=[row],
                            fixture="f", market_id="m", outcome="home",
                            selection_id={"foreign": "other", "absent": None}.get(fault, "s"),
                            intent_id="other" if fault == "intent" else intent,
                            ticket_id="ticket" if fault == "ticket" else None)

                    adapter.submit_leg.side_effect = refuse
                    from .adapters.submit_trace import PressClock, PressDeadline
                    from dataclasses import asdict
                    h._press_clock, h._first_limit, h._financial = PressClock(time.time), time.time()+30, None
                    now = time.time()
                    limit = PressDeadline(index+1, now+20 if index else None, now+10 if index else None, now+10, now)
                    request = dict(leg=f"LEG{index+1}", command_id="cmd", stake_eur=5, expected_odds="2.10",
                                   fixture="f", market_id="m", selection_id="s", outcome="home",
                                   intent_id=intent, press_deadline=asdict(limit))
                    req = dict(attempt_id="offline", dry_run=False, request=request, _proof=lambda: True)
                    out = h._run_bookmaker_op("submit_leg", req, (book,), "offline", h._active_audit_session)
                    self.assertEqual(adapter.submit_leg.call_count, 1)
                    self.assertEqual(out["result"]["status"], "REJECTED" if fault == "bound" else "UNCERTAIN")
                    self.assertEqual(h._first_accepted, bool(index))
                    self.assertNotIn(book, h._submit_ready)

    def test_expired_or_backdated_storno_never_reaches_adapter(self):
        from unittest.mock import Mock, patch
        h = EXEC_BROKER.ExecBrokerHandler.__new__(EXEC_BROKER.ExecBrokerHandler)
        h._active_dry_run = False
        h._pair = ("FortunaSK", "NikeSK")
        h._env = {"PHASE_B_LIVE_EXECUTION": "1"}
        h._make_live_guard_if_authorized = Mock()
        h._acquire_bookmaker = Mock()
        for requested, deadline in ((1001., None), (1001., 1002.), (1001., 1101.), (1003., 1005.)):
            with self.subTest(requested=requested, deadline=deadline), patch.object(EXEC_BROKER.time, "time", return_value=1002.):
                request = dict(ticket_id="ticket", accepted_at=1000., requested_at=requested,
                               ticket_storno_deadline_at=deadline, event_start_at=1100.)
                req = dict(attempt_id="offline", dry_run=False, request=request)
                out = h._run_bookmaker_op("cancel_leg_online", req, ("FortunaSK",), "offline", Mock())
                self.assertEqual(out.get("error"), "invalid_storno_window")
        h._make_live_guard_if_authorized.assert_not_called()
        h._acquire_bookmaker.assert_not_called()

    def _make_slot_launcher(
        self,
        profiles_dir: Path,
        adapters_by_bk: dict[str, _FakeWarmAdapter],
        *,
        rss_by_bk: dict[str, float] | None = None,
        alive_flags: dict[str, bool] | None = None,
        launch_log: list[tuple[str, float]] | None = None,
        close_log: list[tuple[str, float]] | None = None,
        drivers_by_bk: dict[str, _FakeWarmDriver] | None = None,
    ) -> Callable[..., dict[str, Any]]:
        rss_map = rss_by_bk or {"FortunaSK": 395.2, "NikeSK": 412.8, "Tipos": 290.0}
        alive_map = alive_flags if alive_flags is not None else {"FortunaSK": True, "NikeSK": True}
        l_log = launch_log if launch_log is not None else []
        c_log = close_log if close_log is not None else []
        drv_map = drivers_by_bk if drivers_by_bk is not None else {}

        def _launcher(bookmaker: str, *, pilot_guard: Any = None) -> dict[str, Any]:
            del pilot_guard
            prof = profiles_dir / bookmaker
            (prof / "Default" / "Sessions").mkdir(parents=True, exist_ok=True)
            (prof / "Default" / "Sessions" / "Tabs_12345").write_bytes(b"tab-state")
            l_log.append((bookmaker, time.monotonic()))
            alive_map[bookmaker] = True
            drv = _FakeWarmDriver(bookmaker)
            drv_map[bookmaker] = drv
            return {
                "adapter": adapters_by_bk.get(bookmaker) or _FakeWarmAdapter(bookmaker),
                "driver": drv,
                "profile_path": prof,
                "tab_count": 1,
                "parked_url": "about:blank",
                "rss_fn": lambda _bk=bookmaker: rss_map[_bk],
                "alive_fn": lambda _bk=bookmaker: bool(alive_map.get(_bk, False)),
                "close_fn": lambda _bk=bookmaker: (
                    alive_map.__setitem__(_bk, False),
                    c_log.append((_bk, time.monotonic())),
                ),
            }

        return _launcher

    def test_warm_pool_lifecycle_idle_parking_and_staggered_cpu_psi_startup(self) -> None:
        """Staggered Fortuna->Nike startup, about:blank idle parking, 1 tab, RSS sum, and CPU PSI / MemAvailable guards."""
        with tempfile.TemporaryDirectory(prefix="r24_warm_life_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            psi_ok = root / "psi_ok"
            psi_hi = root / "psi_hi"
            mem_ok = root / "mem_ok"
            mem_lo = root / "mem_lo"
            psi_ok.write_text("some avg10=7.50 avg60=6.00 avg300=5.00 total=1\n", encoding="utf-8")
            psi_hi.write_text("some avg10=33.20 avg60=22.00 avg300=18.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")  # 16 GiB
            mem_lo.write_text("MemAvailable:   8388608 kB\n", encoding="utf-8")   # 8 GiB

            adapters = {
                "FortunaSK": _FakeWarmAdapter("FortunaSK"),
                "NikeSK": _FakeWarmAdapter("NikeSK"),
            }
            launch_log: list[tuple[str, float]] = []
            close_log: list[tuple[str, float]] = []
            drivers: dict[str, _FakeWarmDriver] = {}

            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.15,
                slot_launcher=self._make_slot_launcher(
                    profiles_dir, adapters, launch_log=launch_log, close_log=close_log, drivers_by_bk=drivers
                ),
            )
            try:
                # 1) Initial state is strictly off
                st0 = pool.warm_status()
                self.assertFalse(st0["desired_warm"])
                self.assertEqual(st0["state"], "off")
                self.assertIsNone(st0["total_rss_mib"])
                self.assertEqual(st0["browsers"]["FortunaSK"]["state"], "off")
                self.assertEqual(st0["browsers"]["NikeSK"]["state"], "off")

                # 2) Staggered warm_sync(True): FortunaSK -> NikeSK -> Tipos; parked on about:blank (fake driver)
                st_ready = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual([bk for bk, _ in launch_log], ["FortunaSK", "NikeSK", "Tipos"])
                self.assertGreaterEqual(launch_log[1][1] - launch_log[0][1], 0.12)
                self.assertGreaterEqual(launch_log[2][1] - launch_log[1][1], 0.12)
                self.assertTrue(st_ready["desired_warm"])
                self.assertEqual(st_ready["state"], "ready")
                self.assertEqual(st_ready["total_rss_mib"], 1098.0)
                for bk in ("FortunaSK", "NikeSK", "Tipos"):
                    b = st_ready["browsers"][bk]
                    self.assertEqual(b["state"], "ready")
                    self.assertEqual(b["browser_mode"], "warm")
                    self.assertEqual(b["parked_url"], "about:blank")
                    self.assertEqual(b["tab_count"], 1)
                    self.assertGreaterEqual(drivers[bk].park_calls, 1)
                    self.assertEqual(drivers[bk].url, "about:blank")

                # 3) Clean teardown closes ALL warm slots and clears Saved Session Tabs
                st_off = pool.warm_sync(False, reason="mode_off", blocking=True)
                self.assertEqual(st_off["state"], "off")
                self.assertFalse(st_off["desired_warm"])
                self.assertEqual({bk for bk, _ in close_log}, {"FortunaSK", "NikeSK", "Tipos"})
                for bk in ("FortunaSK", "NikeSK", "Tipos"):
                    self.assertFalse((profiles_dir / bk / "Default" / "Sessions" / "Tabs_12345").exists())

                # 4) High CPU PSI (>= 32.0) blocks warm startup -> degraded, reason=cpu_psi_guard, 0 launches!
                launch_log.clear()
                pool_psi = EXEC_BROKER._WarmBrowserPoolManager(
                    profiles_dir=profiles_dir,
                    proxy_config="/nonexistent/proxy.json",
                    cpu_psi_path=str(psi_hi),
                    meminfo_path=str(mem_ok),
                    warm_stagger_sec=0.05,
                    slot_launcher=self._make_slot_launcher(profiles_dir, adapters, launch_log=launch_log),
                )
                st_psi = pool_psi.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(launch_log, [])
                self.assertEqual(st_psi["state"], "degraded")
                self.assertEqual(st_psi["reason"], "cpu_psi_guard")
                self.assertEqual(st_psi["browsers"]["FortunaSK"]["state"], "error")
                self.assertIn("cpu_psi_guard", st_psi["browsers"]["FortunaSK"]["last_error"])

                # 5) Low MemAvailable (< 11 GiB) blocks warm startup -> degraded, reason=mem_guard, 0 launches!
                launch_log.clear()
                pool_mem = EXEC_BROKER._WarmBrowserPoolManager(
                    profiles_dir=profiles_dir,
                    proxy_config="/nonexistent/proxy.json",
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_lo),
                    warm_stagger_sec=0.05,
                    slot_launcher=self._make_slot_launcher(profiles_dir, adapters, launch_log=launch_log),
                )
                st_mem = pool_mem.warm_sync(True, reason="mode_live", blocking=True)
                self.assertEqual(launch_log, [])
                self.assertEqual(st_mem["state"], "degraded")
                self.assertEqual(st_mem["reason"], "mem_guard")
                self.assertIn("mem_guard", st_mem["browsers"]["FortunaSK"]["last_error"])

                # 6) Mid-stagger cancellation wakes stagger immediately without launching NikeSK!
                launch_log.clear()
                close_log.clear()
                fortuna_launched = threading.Event()
                base_launcher = self._make_slot_launcher(
                    profiles_dir, adapters, launch_log=launch_log, close_log=close_log
                )

                def _signaling_launcher(bk: str, *, pilot_guard: Any = None) -> dict[str, Any]:
                    res = base_launcher(bk, pilot_guard=pilot_guard)
                    if bk == "FortunaSK":
                        fortuna_launched.set()
                    return res

                pool_cancel = EXEC_BROKER._WarmBrowserPoolManager(
                    profiles_dir=profiles_dir,
                    proxy_config="/nonexistent/proxy.json",
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    warm_stagger_sec=5.0,
                    slot_launcher=_signaling_launcher,
                )
                pool_cancel.warm_sync(True, reason="mode_dry_run", blocking=False)
                self.assertTrue(fortuna_launched.wait(timeout=2.0))
                t_cancel = time.monotonic()
                st_cancelled = pool_cancel.warm_sync(False, reason="pilot_halted", blocking=True)
                self.assertLess(time.monotonic() - t_cancel, 1.5)
                self.assertEqual([bk for bk, _ in launch_log], ["FortunaSK"])
                self.assertEqual(st_cancelled["state"], "off")
                self.assertIn("FortunaSK", [bk for bk, _ in close_log])
            finally:
                pool.close_browser()

    def test_clean_sigint_teardown_on_off_halt_outside_hours_vnc_and_busy_defer(self) -> None:
        """Verify desired_warm policy, per-bookmaker warm_teardown, 409 single_flight_busy, and deferred teardown."""
        # 1) Policy matrix (compute_desired_warm)
        self.assertEqual(compute_desired_warm({"dry_run": False, "live_enabled": False}), (False, "mode_off"))
        # HALT closes the pool by default. Only the durable DRY-RUN pre-submit
        # driver-loss repeat code can keep it for read-only session checks.
        self.assertEqual(compute_desired_warm({"dry_run": True, "halted": True}), (False, "pilot_halted"))
        allow_code = PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value
        self.assertEqual(
            compute_desired_warm({"dry_run": True, "halted": True, "halted_code": allow_code}),
            (True, "halted_session_checks"),
        )
        self.assertEqual(
            compute_desired_warm({
                "dry_run": True, "halted": True, "halted_code": allow_code, "master_env_live_allowed": True,
            }),
            (False, "pilot_halted"),
        )
        self.assertEqual(
            compute_desired_warm({"live_enabled": True, "halted": True, "halted_code": allow_code}),
            (False, "pilot_halted"),
        )
        self.assertEqual(compute_desired_warm({"live_enabled": True, "halted": True}), (False, "pilot_halted"))
        self.assertEqual(
            compute_desired_warm({"live_enabled": True, "active_hours": {"enabled": True, "in_window": False}}),
            (False, "outside_active_hours"),
        )
        # DRY-RUN prepares around the clock (R30), so a cold pool at night only made its legs slow.
        self.assertEqual(
            compute_desired_warm({"dry_run": True, "active_hours": {"enabled": True, "in_window": False}}),
            (True, "mode_dry_run"),
        )
        self.assertEqual(
            compute_desired_warm({"dry_run": True, "sessions": {"FortunaSK": {"login_active": True}}}),
            (False, "vnc_login_active"),
        )
        self.assertEqual(
            compute_desired_warm({"dry_run": True, "active_hours": {"enabled": True, "in_window": True}}),
            (True, "mode_dry_run"),
        )
        self.assertEqual(
            compute_desired_warm({"live_enabled": True, "dry_run": False}),
            (True, "mode_live"),
        )

        # 2) Real AF_UNIX ExecBrokerHandler: per-bookmaker teardown + 409 during active attempt + deferred warm_sync(False)
        with tempfile.TemporaryDirectory(prefix="r24_td_busy_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=5.00 avg60=5.00 avg300=5.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": _FakeWarmAdapter("NikeSK")}
            close_log: list[tuple[str, float]] = []
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters, close_log=close_log),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            sock_path = Path("/tmp") / f"sb_r24_td_{os.getpid()}.sock"
            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                w1 = ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(w1["warm_pool"]["state"], "ready")

                # Single-bookmaker teardown (e.g. before VNC login on FortunaSK) closes FortunaSK cleanly
                # AND sets per-bookmaker warm holdoff so background warm_sync(True) cannot prematurely re-launch!
                td_res = ec.warm_teardown(bookmaker="FortunaSK", reason="vnc_login_start:FortunaSK")
                self.assertTrue(td_res["ok"])
                self.assertEqual(td_res["torn_down"], ["FortunaSK"])
                self.assertEqual(td_res["warm_pool"]["browsers"]["FortunaSK"]["state"], "off")
                self.assertEqual(td_res["warm_pool"]["browsers"]["NikeSK"]["state"], "ready")

                # Background warm_sync(True) without clear_holdoff respects holdoff!
                ws_held = ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(ws_held["warm_pool"]["browsers"]["FortunaSK"]["state"], "off")

                # Explicit clear_holdoff=True re-warms both, then start an attempt -> warm_teardown MUST return 409!
                ec.warm_sync(True, reason="mode_dry_run", blocking=True, clear_holdoff=True)
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "ready")
                st_att = ec.call({"op": "start_attempt", "attempt_id": "20261217T100000Z_busy01", "dry_run": True})
                self.assertTrue(st_att["ok"])
                td_busy = ec.warm_teardown(bookmaker="FortunaSK", reason="vnc_login_start")
                self.assertFalse(td_busy.get("ok"))
                self.assertEqual(td_busy.get("error"), "single_flight_busy")
                self.assertEqual(td_busy.get("http_status"), 409)

                # warm_sync(False) during active attempt defers & automatically tears down on finish_attempt!
                ws_def = ec.warm_sync(False, reason="pilot_halted", blocking=False)
                self.assertTrue(ws_def["deferred_for_active_attempt"])
                fin = ec.call({"op": "finish_attempt", "attempt_id": "20261217T100000Z_busy01"})
                self.assertTrue(fin["ok"])
                self.assertEqual(fin["warm_pool"]["state"], "off")
                self.assertFalse(fin["warm_pool"]["desired_warm"])

    def test_non_allowlisted_halt_closes_pool_and_refuses_start(self) -> None:
        """A WAF HALT closes the warm pool; preparation remains refused on every path."""
        with tempfile.TemporaryDirectory(prefix="r35_halted_pool_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=5.00 avg60=5.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            now_ts = 1797418800.0
            env = {"PHASE_B_LIVE_EXECUTION": "0"}
            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": _FakeWarmAdapter("NikeSK")}
            launch_log: list[tuple[str, float]] = []
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters, launch_log=launch_log),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env=env,
            )
            sock_path = Path("/tmp") / f"sb_r35_halt_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env=env, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)

            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "ready")
                launches_before = len(launch_log)
                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env=env,
                    clock=lambda: now_ts,
                )
                store.latch_halt(
                    code=PilotAnomalyCode.ACCESS_DENIED_WAF, reason="waf_stop", now_ts=now_ts, env=env,
                )
                self.assertTrue(store.get_config().halted)

                # WAF is not the one allowlisted technical DRY-RUN pre-submit code.
                status = engine.get_status(now_ts=now_ts)
                self.assertEqual(compute_desired_warm(status), (False, "pilot_halted"))
                sync = engine.sync_warm_pool(blocking=True, now_ts=now_ts)
                self.assertIsNotNone(sync)
                assert sync is not None
                self.assertFalse(sync["warm_pool"]["desired_warm"])
                self.assertEqual(sync["warm_pool"]["state"], "off")
                self.assertEqual(len(launch_log), launches_before)

                # Preparation remains blocked by the HALT on every path.
                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED, res.reason)
                self.assertIn("pilot_halted", res.blocks)
                self.assertEqual(adapters["FortunaSK"].submit_calls, [])
                self.assertEqual(adapters["NikeSK"].submit_calls, [])
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "off")
                self.assertEqual(len(launch_log), launches_before)

    def test_halted_warm_pool_allowlist_is_close_by_default(self) -> None:
        allow_code = PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value
        closed_codes = (
            PilotAnomalyCode.OPERATOR_EMERGENCY_STOP.value,
            PilotAnomalyCode.LOGGED_OUT.value,
            PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value,
            PilotAnomalyCode.ACCESS_DENIED_WAF.value,
            PilotAnomalyCode.PROXY_ERROR.value,
            PilotAnomalyCode.UNCERTAIN.value,
            PilotAnomalyCode.STORNO_FAILED.value,
            PilotAnomalyCode.STORNO_UNVERIFIED.value,
            "unknown_future_code",
            None,
        )
        for code in closed_codes:
            with self.subTest(code=code):
                self.assertEqual(
                    compute_desired_warm({"dry_run": True, "halted": True, "halted_code": code}),
                    (False, "pilot_halted"),
                )
        self.assertEqual(
            compute_desired_warm({
                "config": {"halted": True, "halted_code": allow_code, "live_enabled": False},
                "master_env_live_allowed": False,
            }),
            (True, "halted_session_checks"),
        )
        for busy, reason in (
            ({"session_action_active": True}, "session_action_active"),
            ({"vnc_active_bookmaker": "Tipos"}, "vnc_login_active"),
            ({"sessions": {"Tipos": {"login_active": True}}}, "vnc_login_active"),
        ):
            with self.subTest(busy=busy):
                self.assertEqual(
                    compute_desired_warm({"halted": True, "halted_code": allow_code, "live_enabled": False, **busy}),
                    (False, reason),
                )
        now_ts = 1797418800.0
        env = {"PHASE_B_LIVE_EXECUTION": "0"}
        with PilotStore(":memory:", env=env, clock=lambda: now_ts) as store:
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)
            store.latch_halt(
                code=PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED,
                reason="repeat_driver_loss",
                now_ts=now_ts,
                env=env,
            )
            status = store.build_status(now_ts=now_ts, env=env)
        self.assertEqual(status["halted_code"], allow_code)
        self.assertFalse(status["live_enabled"])
        self.assertFalse(status["master_env_live_allowed"])
        self.assertEqual(compute_desired_warm(status), (True, "halted_session_checks"))

    def test_warm_browser_crash_triggers_automatic_cold_fallback_and_mixed_waterfall(self) -> None:
        """If NikeSK warm browser died before an attempt, exec-broker transparently recovers via cold_fallback."""
        with tempfile.TemporaryDirectory(prefix="r24_cold_fb_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=6.10 avg60=5.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            now_ts = 1797418800.0  # 2026-12-16 12:00 Europe/Bratislava
            adapters = {
                "FortunaSK": _FakeWarmAdapter("FortunaSK", live_odds="2.10", clock=lambda: now_ts),
                "NikeSK": _FakeWarmAdapter("NikeSK", live_odds="2.15", clock=lambda: now_ts),
            }
            alive_flags = {"FortunaSK": True, "NikeSK": True}
            launch_log: list[tuple[str, float]] = []
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(
                    profiles_dir, adapters, alive_flags=alive_flags, launch_log=launch_log
                ),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            sock_path = Path("/tmp") / f"sb_r24_fb_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)

            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(len(launch_log), 3)

                # Simulate NikeSK Chromium crash!
                alive_flags["NikeSK"] = False
                st_deg = ec.warm_status()["warm_pool"]
                self.assertEqual(st_deg["state"], "degraded")
                self.assertEqual(st_deg["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(st_deg["browsers"]["NikeSK"]["state"], "error")

                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env={"PHASE_B_LIVE_EXECUTION": "0"},
                    clock=lambda: now_ts,
                )
                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)
                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                # NikeSK relaunched once via cold_fallback; FortunaSK & Tipos stayed warm!
                self.assertEqual([bk for bk, _ in launch_log], ["FortunaSK", "NikeSK", "Tipos", "NikeSK"])
                wf = res.latency_waterfall
                self.assertIsNotNone(wf)
                assert wf is not None
                self.assertEqual(wf["browser_mode"], "mixed")
                self.assertEqual(wf["legs"]["FortunaSK"]["browser_mode"], "warm")
                self.assertEqual(wf["legs"]["NikeSK"]["browser_mode"], "cold_fallback")
                # After finish_attempt, BOTH slots are re-parked warm on about:blank!
                st_after = ec.warm_status()["warm_pool"]
                self.assertEqual(st_after["state"], "ready")
                self.assertEqual(st_after["browsers"]["NikeSK"]["parked_url"], "about:blank")

    def test_keepalive_reuses_warm_browser_and_falls_back_cleanly_when_off(self) -> None:
        """PilotSessionKeeper reuses warm exec-broker slot (0 2nd Chromium) & falls back to session-broker when off."""
        with tempfile.TemporaryDirectory(prefix="r24_ka_warm_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=4.00 avg60=4.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            adapters = {
                "FortunaSK": _FakeWarmAdapter("FortunaSK", clock=lambda: now_ts, balance_minor=8850),
                "NikeSK": _FakeWarmAdapter("NikeSK", clock=lambda: now_ts, balance_minor=9320),
            }
            drivers: dict[str, _FakeWarmDriver] = {}
            launch_log: list[tuple[str, float]] = []
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(
                    profiles_dir, adapters, launch_log=launch_log, drivers_by_bk=drivers
                ),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            sock_path = Path("/tmp") / f"sb_r24_ka_{os.getpid()}.sock"
            now_ts = 1797418800.0
            store = PilotStore(root / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: now_ts)
            self.addCleanup(store.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)

            bridge_calls: list[tuple[str, str]] = []

            class _MockSessionBridge:
                def keepalive(self, bookmaker: str) -> dict[str, Any]:
                    bridge_calls.append(("keepalive", bookmaker))
                    return {
                        "ok": True,
                        "bookmaker": bookmaker,
                        "status": "logged_in",
                        "logged_in": True,
                        "currency": "EUR", "checked_at": now_ts, "balance_minor": 7100,
                    }

                def relogin(self, bookmaker: str) -> dict[str, Any]:
                    bridge_calls.append(("relogin", bookmaker))
                    return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True}

            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                # Tear down ONLY NikeSK so FortunaSK is warm and NikeSK is off!
                ec.warm_teardown(bookmaker="NikeSK", reason="test_nike_off")
                launch_count_before = len(launch_log)

                keeper = PilotSessionKeeper(
                    store=store,
                    session_bridge=_MockSessionBridge(),
                    exec_client=ec,
                    clock=lambda: now_ts,
                )

                # 1) FortunaSK warm -> reused directly via exec-broker! ZERO 2nd Chromium, ZERO bridge call!
                res_f = keeper.run_cycle(bookmakers=("FortunaSK",), force=True, now_ts=now_ts)["FortunaSK"]
                self.assertEqual(res_f["outcome"], "ok")
                self.assertEqual(bridge_calls, [])
                self.assertEqual(len(launch_log), launch_count_before)
                self.assertGreaterEqual(adapters["FortunaSK"].health_calls, 1)
                self.assertEqual(drivers["FortunaSK"].url, "about:blank")  # Re-parked on about:blank!
                st_f = store.get_session("FortunaSK")
                self.assertEqual(st_f.balance_minor, 8850)

                # 2) NikeSK warm slot is off -> falls back cleanly to session_bridge.keepalive!
                res_n = keeper.run_cycle(bookmakers=("NikeSK",), force=True, now_ts=now_ts)["NikeSK"]
                self.assertEqual(res_n["outcome"], "ok")
                self.assertEqual(bridge_calls, [("keepalive", "NikeSK")])
                self.assertEqual(store.get_session("NikeSK").balance_minor, 7100)

                # 3) Active attempt in exec-broker -> keepalive defers cleanly (deferred_busy), 0 bridge calls!
                bridge_calls.clear()
                ec.call({"op": "start_attempt", "attempt_id": "20261217T101000Z_ka_busy", "dry_run": True})
                try:
                    res_busy = keeper.run_cycle(bookmakers=("FortunaSK",), force=True, now_ts=now_ts)["FortunaSK"]
                    self.assertEqual(res_busy["outcome"], "deferred_busy")
                    self.assertEqual(bridge_calls, [])
                finally:
                    ec.call({"op": "finish_attempt", "attempt_id": "20261217T101000Z_ka_busy"})

    def test_parallel_prep_dry_run_true_concurrency_zero_submits_betslip_cleared_and_parked(self) -> None:
        """Barrier(2) proves BOTH legs prepare truly in parallel; DRY-RUN has 0 live submits, clears betslips, parks."""
        with tempfile.TemporaryDirectory(prefix="r24_par_dry_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=8.25 avg60=7.00 avg300=6.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            # Barrier(2) inside prepare_leg() GUARANTEES true concurrent execution (serial would raise BrokenBarrierError!)
            now_ts = 1797418800.0
            barrier = threading.Barrier(2, timeout=3.0)
            adapters = {
                "FortunaSK": _FakeWarmAdapter(
                    "FortunaSK", live_odds="2.10", prep_barrier=barrier, prep_delay_s=0.05, clock=lambda: now_ts
                ),
                "NikeSK": _FakeWarmAdapter(
                    "NikeSK", live_odds="2.15", prep_barrier=barrier, prep_delay_s=0.06, clock=lambda: now_ts
                ),
            }
            drivers: dict[str, _FakeWarmDriver] = {}
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters, drivers_by_bk=drivers),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            sock_path = Path("/tmp") / f"sb_r24_dry_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)

            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env={"PHASE_B_LIVE_EXECUTION": "0"},
                    clock=lambda: now_ts,
                )
                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)

                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                # ZERO live submits; dry_run stop recorded on BOTH legs!
                self.assertEqual(len(adapters["FortunaSK"].submit_calls), 1)
                self.assertTrue(adapters["FortunaSK"].submit_calls[0]["dry_run"])
                self.assertEqual(len(adapters["NikeSK"].submit_calls), 1)
                self.assertTrue(adapters["NikeSK"].submit_calls[0]["dry_run"])
                # BOTH betslips cleared & both warm browsers re-parked on about:blank!
                # Dry-run submit, engine clear_betslips_and_park AND finish_attempt must NOT
                # issue a second blind clear once the slot is verified empty.
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 1)
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 1)
                self.assertEqual(drivers["FortunaSK"].url, "about:blank")
                self.assertEqual(drivers["NikeSK"].url, "about:blank")
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "ready")

                # Full millisecond latency waterfall persisted in both result & attempt.json
                wf = res.latency_waterfall
                self.assertIsNotNone(wf)
                assert wf is not None
                self.assertEqual(wf["schema_version"], PILOT_LATENCY_WATERFALL_SCHEMA)
                self.assertEqual(wf["mode"], "dry_run")
                self.assertEqual(wf["browser_mode"], "warm")
                self.assertIsNone(wf["live_submit"])
                self.assertIsInstance(wf["parallel_prep_wall_ms"], int)
                self.assertGreaterEqual(wf["parallel_prep_wall_ms"], 40)
                self.assertEqual(wf["peak_cpu_psi_avg10"], 8.25)
                self.assertEqual(wf["peak_mem_mib"], 1098.0)

                attempt_json = json.loads((audit_dir / res.attempt_id / "attempt.json").read_text(encoding="utf-8"))
                self.assertEqual(attempt_json["latency_waterfall"]["schema_version"], PILOT_LATENCY_WATERFALL_SCHEMA)
                self.assertEqual(attempt_json["latency_waterfall"]["browser_mode"], "warm")

    def test_barrier_abort_on_leg2_odds_drop_zero_leg1_submits(self) -> None:
        self._historical_terms()
        """If NikeSK odds drop <= 0 EUR during parallel prep, synchronized barrier aborts with 0 Leg 1 submits!"""
        with tempfile.TemporaryDirectory(prefix="r24_bar_drop_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=5.50 avg60=5.00 avg300=4.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            now_ts = 1797418800.0
            barrier = threading.Barrier(2, timeout=3.0)
            adapters = {
                "FortunaSK": _FakeWarmAdapter("FortunaSK", live_odds="2.10", prep_barrier=barrier, clock=lambda: now_ts),
                # NikeSK live odds dropped from 2.15 -> 1.80 (1/2.10 + 1/1.80 = 1.0317 -> negative ROI!)
                "NikeSK": _FakeWarmAdapter("NikeSK", live_odds="1.80", prep_barrier=barrier, clock=lambda: now_ts),
            }
            drivers: dict[str, _FakeWarmDriver] = {}
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters, drivers_by_bk=drivers),
            )
            live_env = {"PHASE_B_LIVE_EXECUTION": "1"}
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env=live_env,
            )
            sock_path = Path("/tmp") / f"sb_r24_drop_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env=live_env, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "live"}, now_ts=now_ts, env=live_env)
            from .tests_pilot_engine import _test_ledger
            ledger, bridge = _test_ledger(root, lambda: now_ts)
            self.addCleanup(ledger.close)

            from unittest.mock import patch
            with patch("time.time", return_value=now_ts), _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_live", blocking=True)
                engine = PilotEngine(
                    store=store,
                    journal=journal, ledger_bridge=bridge,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env=live_env,
                    clock=lambda: now_ts,
                )
                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)

                self.assertEqual(res.status, PilotAttemptStatus.ABORTED, res.reason)
                # ZERO submit calls on EITHER leg!
                self.assertEqual(adapters["FortunaSK"].submit_calls, [])
                self.assertEqual(adapters["NikeSK"].submit_calls, [])
                self.assertEqual(store.build_status(now_ts=now_ts, env=live_env)["today_count"], 0)
                # Both betslips cleared & browsers re-parked!
                self.assertGreaterEqual(adapters["FortunaSK"].clear_betslip_calls, 1)
                self.assertGreaterEqual(adapters["NikeSK"].clear_betslip_calls, 1)
                self.assertEqual(drivers["FortunaSK"].url, "about:blank")
                self.assertEqual(drivers["NikeSK"].url, "about:blank")
                self.assertIsNotNone(res.latency_waterfall)
                assert res.latency_waterfall is not None
                self.assertIsNone(res.latency_waterfall["live_submit"])

    def test_emergency_stop_during_parallel_prep_zero_submits_and_teardown(self) -> None:
        self._historical_terms()
        """If emergency_stop fires mid-parallel-prep, barrier aborts with 0 submits & tears down warm pool."""
        with tempfile.TemporaryDirectory(prefix="r24_estop_prep_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=5.00 avg60=5.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            now_ts = 1797418800.0
            engine_ref: list[PilotEngine] = []
            barrier = threading.Barrier(2, timeout=3.0)

            def _fire_estop() -> None:
                if engine_ref:
                    engine_ref[0].emergency_stop("operator_mid_parallel_prep")

            adapters = {
                "FortunaSK": _FakeWarmAdapter(
                    "FortunaSK", live_odds="2.10", prep_barrier=barrier, on_prepare=_fire_estop, clock=lambda: now_ts
                ),
                "NikeSK": _FakeWarmAdapter("NikeSK", live_odds="2.15", prep_barrier=barrier, clock=lambda: now_ts),
            }
            live_env = {"PHASE_B_LIVE_EXECUTION": "1"}
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env=live_env,
            )
            sock_path = Path("/tmp") / f"sb_r24_estop_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env=live_env, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "live"}, now_ts=now_ts, env=live_env)
            from .tests_pilot_engine import _test_ledger
            ledger, bridge = _test_ledger(root, lambda: now_ts)
            self.addCleanup(ledger.close)

            from unittest.mock import patch
            with patch("time.time", return_value=now_ts), _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_live", blocking=True)
                engine = PilotEngine(
                    store=store,
                    journal=journal, ledger_bridge=bridge,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env=live_env,
                    clock=lambda: now_ts,
                )
                engine_ref.append(engine)
                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)

                self.assertEqual(res.status, PilotAttemptStatus.ABORTED, res.reason)
                self.assertEqual(adapters["FortunaSK"].submit_calls, [])
                self.assertEqual(adapters["NikeSK"].submit_calls, [])
                self.assertTrue(store.get_config().halted)
                self.assertGreaterEqual(adapters["FortunaSK"].clear_betslip_calls, 1)
                self.assertGreaterEqual(adapters["NikeSK"].clear_betslip_calls, 1)

                # Async warm_sync(False) from emergency_stop tears down warm browsers cleanly!
                deadline = time.monotonic() + 2.0
                while ec.warm_status()["warm_pool"]["state"] != "off" and time.monotonic() < deadline:
                    time.sleep(0.03)
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "off")

    def test_live_sequential_submit_sub_second_in_place_adjust_and_post_leg1_storno(self) -> None:
        """LIVE: parallel prep -> STRICTLY SEQUENTIAL submit (<1s), in-place Nike adjust, and post-Leg-1 storno."""
        self._historical_terms()
        with tempfile.TemporaryDirectory(prefix="r24_live_seq_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=9.10 avg60=7.50 avg300=6.20 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")
            live_env = {"PHASE_B_LIVE_EXECUTION": "1"}
            now_ts = 1797418800.0

            t_live = [now_ts]
            from unittest.mock import patch
            self.enterContext(patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES",
                                    frozenset({("FortunaSK", "ledger_payment", "fixture_final")})))
            wall = patch('time.time', new=lambda: t_live[0])
            wall.start()
            self.addCleanup(wall.stop)

            # --- Part A: Happy path parallel prep + STRICTLY SEQUENTIAL submit (<1s gap) ---
            ev_log: list[tuple[str, str, float]] = []
            barrier_a = threading.Barrier(2, timeout=3.0)
            adapters_a = {
                "FortunaSK": _FakeWarmAdapter(
                    "FortunaSK",
                    live_odds="2.10",
                    prep_barrier=barrier_a,
                    submit_delay_s=0.04,
                    clock=lambda: t_live[0],
                    event_log=ev_log,
                ),
                "NikeSK": _FakeWarmAdapter(
                    "NikeSK",
                    live_odds="2.15",
                    prep_barrier=barrier_a,
                    submit_delay_s=0.03,
                    clock=lambda: t_live[0],
                    event_log=ev_log,
                ),
            }
            drivers_a: dict[str, _FakeWarmDriver] = {}
            pool_a = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters_a, drivers_by_bk=drivers_a),
            )
            handler_a = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe_a.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool_a,
                env=live_env,
            )
            sock_a = Path("/tmp") / f"sb_r24_live_a_{os.getpid()}.sock"
            store_a = PilotStore(root / "pilot_a.sqlite3", env=live_env, clock=lambda: t_live[0])
            self.addCleanup(store_a.close)
            journal_a = ExecutionJournal(root / "journal_a.sqlite3")
            self.addCleanup(journal_a.close)
            _seed_logged_in_sessions(store_a, now_ts)
            store_a.update_config({"mode": "live", "max_stake_eur": 10}, now_ts=now_ts, env=live_env)
            from .tests_pilot_engine import _test_ledger
            ledger, bridge = _test_ledger(root, lambda: t_live[0])
            self.addCleanup(ledger.close)

            with _ExecBrokerThread(sock_a, handler_a):
                ec = UnixSocketExecClient(sock_a)
                ec.warm_sync(True, reason="mode_live", blocking=True)
                engine = PilotEngine(
                    store=store_a,
                    journal=journal_a,
                    ledger_bridge=bridge,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env=live_env,
                    clock=lambda: t_live[0],
                )
                opp = _warm_request(now_ts)
                assert opp is not None
                res_a = engine.execute_opportunity(opp, now_ts=now_ts, dispatch_claim=lambda at: True)
                self.assertEqual(res_a.status, PilotAttemptStatus.HEDGED, res_a.reason)
                self.assertEqual(res_a.leg1_ticket_id, "TKT-FortunaSK-001")
                self.assertEqual(res_a.leg2_ticket_id, "TKT-NikeSK-001")

                # STRICTLY SEQUENTIAL submit assertion: NikeSK submit started AFTER FortunaSK submit ended!
                l1_sub = adapters_a["FortunaSK"].submit_calls[0]
                l2_sub = adapters_a["NikeSK"].submit_calls[0]
                self.assertFalse(l1_sub["dry_run"])
                self.assertFalse(l2_sub["dry_run"])
                self.assertGreaterEqual(l2_sub["started_mono"], l1_sub["ended_mono"])
                # Sub-second Leg 1 -> Leg 2 gap on already-prepared warm tab!
                self.assertLess(l2_sub["started_mono"] - l1_sub["ended_mono"], 1.0)
                # Fast in-place recheck ran on already-open Nike tab (only 1 full prepare_leg call!)
                self.assertEqual(len(adapters_a["NikeSK"].prepare_calls), 1)
                self.assertGreaterEqual(len(adapters_a["NikeSK"].recheck_calls), 1)

                wf_a = res_a.latency_waterfall
                self.assertIsNotNone(wf_a)
                assert wf_a is not None
                self.assertEqual(wf_a["mode"], "live")
                self.assertEqual(wf_a["browser_mode"], "warm")
                ls = wf_a["live_submit"]
                self.assertIsNotNone(ls)
                assert ls is not None
                self.assertIsInstance(ls["leg1_submit_ms"], int)
                self.assertIsInstance(ls["leg2_submit_ms"], int)
                self.assertIsInstance(ls["leg1_to_leg2_gap_ms"], int)
                self.assertGreaterEqual(ls["leg1_submit_ms"], 30)
                self.assertGreaterEqual(ls["leg2_submit_ms"], 20)
                self.assertLess(ls["leg1_to_leg2_gap_ms"], 1000)
                self.assertEqual(drivers_a["FortunaSK"].url, "about:blank")
                self.assertEqual(drivers_a["NikeSK"].url, "about:blank")

                # --- Part A2: a favourable move still permits an in-place adjustment. ---
                t_live[0] = now_ts + 2.0
                adapters_a["FortunaSK"].prep_barrier = threading.Barrier(2, timeout=3.0)
                adapters_a["NikeSK"].prep_barrier = adapters_a["FortunaSK"].prep_barrier
                adapters_a["NikeSK"].recheck_odds = Decimal("2.18")
                prep_count_before = len(adapters_a["NikeSK"].prepare_calls)
                recheck_count_before = len(adapters_a["NikeSK"].recheck_calls)
                opp_a2 = _warm_request(now_ts + 2.0)
                for adapter in adapters_a.values():
                    adapter.receipt_suffix = "a2"
                assert opp_a2 is not None
                res_a2 = engine.execute_opportunity(replace(opp_a2, legs=tuple(replace(l, fixture=l.fixture+"a2") for l in opp_a2.legs), event={"canonical_id":"a2"}, opportunity_id="improved"), now_ts=now_ts + 2.0,
                                                     dispatch_claim=lambda at: True)
                self.assertEqual(res_a2.status, PilotAttemptStatus.HEDGED, res_a2.reason)
                # Only 1 full prepare_leg (initial parallel prep), followed by fast in-place recheck adjustment!
                self.assertEqual(len(adapters_a["NikeSK"].prepare_calls) - prep_count_before, 1)
                self.assertGreaterEqual(len(adapters_a["NikeSK"].recheck_calls) - recheck_count_before, 1)

                # --- Part B: Post-Leg-1 Nike odds drop <= 0 EUR -> Leg 1 dual-proof online storno, 0 Nike submits! ---
                t_live[0] = now_ts + 5.0
                adapters_a["FortunaSK"].prep_barrier = threading.Barrier(2, timeout=3.0)
                adapters_a["NikeSK"].prep_barrier = adapters_a["FortunaSK"].prep_barrier
                adapters_a["NikeSK"].recheck_odds = Decimal("1.75")  # Drops unprofitable AFTER Fortuna fills!
                adapters_a["FortunaSK"].submit_calls.clear()
                adapters_a["NikeSK"].submit_calls.clear()
                adapters_a["FortunaSK"].cancel_calls.clear()

                opp_b = _warm_request(now_ts + 5.0)
                adapters_a["FortunaSK"].receipt_suffix = "b"
                assert opp_b is not None
                res_b = engine.execute_opportunity(replace(opp_b, legs=tuple(replace(l, fixture=l.fixture+"b") for l in opp_b.legs), event={"canonical_id":"b"}, opportunity_id="dropped"), now_ts=now_ts + 5.0,
                                                    dispatch_claim=lambda at: True)
                self.assertEqual(res_b.status, PilotAttemptStatus.STORNO_CONFIRMED, res_b.reason)
                self.assertEqual(len(adapters_a["FortunaSK"].submit_calls), 1)
                self.assertEqual(len(adapters_a["NikeSK"].submit_calls), 0)
                self.assertEqual(len(adapters_a["FortunaSK"].cancel_calls), 1)
                self.assertEqual(adapters_a["FortunaSK"].cancel_calls[0]["deadline"], t_live[0] + 240)
                self.assertEqual(adapters_a["FortunaSK"].cancel_calls[0]["requested_at"], t_live[0])
                self.assertTrue(res_b.storno_triggered)
                self.assertTrue(res_b.storno_confirmed)

                # --- Part C: Post-Leg-1 emergency_stop during Leg 1 submit -> Leg 1 dual-proof storno, 0 Nike submits! ---
                t_live[0] = now_ts + 10.0
                adapters_a["NikeSK"].recheck_odds = None
                adapters_a["FortunaSK"].prep_barrier = threading.Barrier(2, timeout=3.0)
                adapters_a["NikeSK"].prep_barrier = adapters_a["FortunaSK"].prep_barrier
                adapters_a["FortunaSK"].on_submit_end = lambda _bk: engine.emergency_stop("stop_after_leg1")
                adapters_a["FortunaSK"].submit_calls.clear()
                adapters_a["NikeSK"].submit_calls.clear()
                adapters_a["FortunaSK"].cancel_calls.clear()

                opp_c = _warm_request(now_ts + 10.0)
                adapters_a["FortunaSK"].receipt_suffix = "c"
                assert opp_c is not None
                res_c = engine.execute_opportunity(replace(opp_c, legs=tuple(replace(l, fixture=l.fixture+"c") for l in opp_c.legs), event={"canonical_id":"c"}, opportunity_id="stopped"), now_ts=now_ts + 10.0,
                                                    dispatch_claim=lambda at: True)
                self.assertEqual(res_c.status, PilotAttemptStatus.STORNO_CONFIRMED, res_c.reason)
                self.assertEqual(len(adapters_a["FortunaSK"].submit_calls), 1)
                self.assertEqual(len(adapters_a["NikeSK"].submit_calls), 0)
                self.assertEqual(len(adapters_a["FortunaSK"].cancel_calls), 1)
                self.assertTrue(store_a.get_config().halted)

    def test_latency_waterfall_math_monotonic_sanity_arb_passthrough_and_zero_secret_leaks(self) -> None:
        """Exact millisecond waterfall math, ArbSearch timestamp passthrough, #37 contract parity, zero secret leaks."""
        base = 1797418800.0
        opp = arb_opp_to_pilot_opportunity(
            _make_arb_opp(
                base,
                obs1_offset_s=0.550,
                obs2_offset_s=0.230,
                detected_offset_s=0.100,
                dispatched_offset_s=0.050,
            ),
            now_ts=base,
        )
        assert opp is not None
        by_bk = {leg.bookmaker: leg for leg in opp.legs}
        self.assertAlmostEqual(by_bk["FortunaSK"].observed_at or 0.0, base - 0.550, places=4)
        self.assertAlmostEqual(by_bk["NikeSK"].observed_at or 0.0, base - 0.230, places=4)
        self.assertAlmostEqual(opp.detected_at, base - 0.100, places=4)
        self.assertAlmostEqual(opp.pilot_dispatched_at or 0.0, base - 0.050, places=4)

        wf = build_latency_waterfall(
            mode="live",
            leg1_odds_observed_at=base + 0.100,
            leg2_odds_observed_at=base + 0.420,
            arb_detected_at=base + 0.650,
            pilot_dispatched_at=base + 0.665,
            exec_broker_received_at=base + 0.671,
            parallel_prep_started_at=base + 0.675,
            barrier_passed_at=base + 2.180,
            finished_at=base + 2.600,
            legs={
                "FortunaSK": {
                    "browser_mode": "warm",
                    "browser_ready_ms": 12.2,
                    "open_match_started_at": base + 0.687,
                    "open_match_done_ms": 640.4,
                    "check_login_ms": 45.1,
                    "select_and_odds_ms": 390.0,
                    "fill_stake_ms": 180.0,
                    "ready_for_submit_at": base + 1.942,
                    "total_prep_ms": 1267.4,
                    "outcome": "READY",
                },
                "NikeSK": {
                    "browser_mode": "warm",
                    "browser_ready_ms": 15.0,
                    "open_match_started_at": base + 0.690,
                    "open_match_done_ms": 710.0,
                    "check_login_ms": 50.0,
                    "select_and_odds_ms": 420.0,
                    "fill_stake_ms": 190.0,
                    "ready_for_submit_at": base + 2.170,
                    "total_prep_ms": 1480.0,
                    "outcome": "READY",
                },
            },
            live_submit={
                "leg1_submit_started_at": base + 2.190,
                "leg1_confirmed_at": base + 2.340,
                "leg2_submit_started_at": base + 2.385,
                "leg2_confirmed_at": base + 2.555,
            },
            parallel_prep_wall_ms=1505.2,
            peak_cpu_psi_avg10=14.23,
            peak_mem_mib=818.4,
        )

        # Exact millisecond math matching contract #37 (all *_ms are non-negative int!)
        self.assertEqual(wf["schema_version"], PILOT_LATENCY_WATERFALL_SCHEMA)
        self.assertEqual(wf["mode"], "live")
        self.assertEqual(wf["browser_mode"], "warm")
        self.assertEqual(wf["oldest_odds_at"], base + 0.100)
        self.assertEqual(wf["leg1_age_at_detection_ms"], 550)
        self.assertEqual(wf["leg2_age_at_detection_ms"], 230)
        self.assertEqual(wf["dispatch_to_broker_ms"], 6)
        self.assertEqual(wf["detected_to_ready_ms"], 1530)
        self.assertEqual(wf["oldest_odds_to_ready_ms"], 2080)
        self.assertEqual(wf["parallel_prep_wall_ms"], 1505)
        self.assertEqual(wf["live_submit"]["leg1_submit_ms"], 150)
        self.assertEqual(wf["live_submit"]["leg1_to_leg2_gap_ms"], 45)
        self.assertEqual(wf["live_submit"]["leg2_submit_ms"], 170)
        self.assertEqual(wf["peak_cpu_psi_avg10"], 14.23)
        self.assertEqual(wf["peak_mem_mib"], 818.4)

        # Monotonic timestamp sanity
        self.assertLessEqual(wf["oldest_odds_at"], wf["arb_detected_at"])
        self.assertLessEqual(wf["arb_detected_at"], wf["pilot_dispatched_at"])
        self.assertLessEqual(wf["pilot_dispatched_at"], wf["exec_broker_received_at"])
        self.assertLessEqual(wf["exec_broker_received_at"], wf["parallel_prep_started_at"])
        self.assertLessEqual(wf["parallel_prep_started_at"], wf["barrier_passed_at"])
        self.assertLessEqual(wf["barrier_passed_at"], wf["live_submit"]["leg1_submit_started_at"])
        self.assertLessEqual(wf["live_submit"]["leg1_submit_started_at"], wf["live_submit"]["leg1_confirmed_at"])
        self.assertLessEqual(wf["live_submit"]["leg1_confirmed_at"], wf["live_submit"]["leg2_submit_started_at"])
        self.assertLessEqual(wf["live_submit"]["leg2_submit_started_at"], wf["live_submit"]["leg2_confirmed_at"])
        self.assertLessEqual(wf["live_submit"]["leg2_confirmed_at"], wf["finished_at"])

        # All *_ms fields are strict non-negative ints
        for k, v in wf.items():
            if k.endswith("_ms"):
                self.assertIsInstance(v, int, k)
                self.assertGreaterEqual(v, 0, k)
        for bk in ("FortunaSK", "NikeSK"):
            for k, v in wf["legs"][bk].items():
                if k.endswith("_ms"):
                    self.assertIsInstance(v, int, (bk, k))
                    self.assertGreaterEqual(v, 0, (bk, k))

        # Secret/balance stripping on both latency_waterfall and warm_pool!
        dirty_wf = dict(wf)
        dirty_wf["password"] = "TOP_SECRET_PW"
        dirty_wf["cookies"] = "SESSION=SECRET_COOKIE"
        dirty_wf["balance_minor"] = 999999
        dirty_wf["legs"] = {
            "FortunaSK": {
                **wf["legs"]["FortunaSK"],
                "outcome": "err http://proxyuser:proxypass@1.2.3.4:8080 Bearer SECRET_JWT_TOKEN",
                "authorization": "Bearer LEAK",
                "balance_minor": 12345,
            },
            "NikeSK": dict(wf["legs"]["NikeSK"]),
        }
        clean_wf = sanitize_latency_waterfall(dirty_wf)
        self.assertIsNotNone(clean_wf)
        raw_clean = json.dumps(clean_wf)
        for forbidden in ("TOP_SECRET_PW", "SECRET_COOKIE", "balance_minor", "proxypass", "SECRET_JWT_TOKEN", "LEAK"):
            self.assertNotIn(forbidden, raw_clean)

        dirty_wp = normalize_warm_pool(
            {
                "desired_warm": True,
                "reason": "http://u:SECRET_PROXY@host:8080",
                "state": "ready",
                "browsers": {
                    "FortunaSK": {
                        "state": "ready",
                        "parked_url": "about:blank",
                        "last_error": "Cookie: JSESSIONID=SECRET_SESS",
                        "cookies": "NOPE",
                    },
                    "NikeSK": {"state": "ready", "parked_url": "about:blank"},
                },
            }
        )
        raw_wp = json.dumps(dirty_wp)
        for forbidden in ("SECRET_PROXY", "SECRET_SESS", "NOPE"):
            self.assertNotIn(forbidden, raw_wp)

    def test_p0_1_recheck_reads_live_dom_stake_never_corrupts_prepared_cache_and_submit_fails_closed(self) -> None:
        self._historical_terms()
        """P0-1 regression: recheck_prepared_leg always reads live DOM stake, never corrupts _prepared_cache, submit_leg fails closed."""
        from surebet.execution.adapters.base import AnomalyCode
        from surebet.execution.adapters.nike import NikeSKAdapter

        class _FakeEl:
            def __init__(self, *, text: str = "", value: str = "", visible: bool = True, attrs: dict[str, str] | None = None) -> None:
                self._text = text
                self._value = value
                self._visible = visible
                self._attrs = dict(attrs or {})
                self.fill_calls: list[str] = []

            def is_visible(self) -> bool:
                return self._visible

            def is_enabled(self) -> bool:
                return True

            def text_content(self) -> str:
                return self._text

            def inner_text(self) -> str:
                return self._text

            def get_attribute(self, name: str) -> str | None:
                return self._attrs.get(name)

            def input_value(self) -> str:
                return self._value

            def fill(self, text: str) -> None:
                self.fill_calls.append(text)
                self._value = text

            def click(self) -> None:
                pass

            def bounding_box(self) -> dict[str, float]:
                return {"x": 100.0, "y": 100.0, "width": 80.0, "height": 32.0}

            def scroll_into_view_if_needed(self) -> None:
                pass

            def query_all(self, selector: str) -> list[Any]:
                del selector
                return []

        stake_el = _FakeEl(value="7", attrs={"data-atid": "te-input-stake"})
        sub_el = _FakeEl()
        sub_el.inner_text = lambda: f"Staviť {stake_el.input_value()} €"  # type: ignore[method-assign]
        live_odds_str = ["2.15"]

        class _DomDriver:
            def __init__(self) -> None:
                self._url = "https://www.nike.sk/tipovanie/futbal/slovan-trnava"

            @property
            def url(self) -> str:
                return self._url

            def title(self) -> str:
                return "NikeSK"

            def goto(self, url: str, *, timeout_ms: int = 20000) -> Any:
                del timeout_ms
                self._url = url
                return _FakeNavResponse(url)

            def wait_ms(self, ms: int) -> None:
                del ms

            def screenshot(self, *, full_page: bool = False) -> bytes:
                del full_page
                return b""

            def outer_html(self, selector: str | None = None) -> str:
                del selector
                return "<html></html>"

            def readonly_page_view(self) -> Any:
                return self

            def query_all(self, selector: str) -> list[Any]:
                if "infobox-username" in selector:
                    return [_FakeEl(text="demo_user")]
                if "infobox-balance" in selector:
                    return [_FakeEl(text="100,00 €")]
                if "te-input-stake" in selector or "stake" in selector:
                    return [stake_el]
                if "te-place-bet" in selector or "submit" in selector:
                    return [sub_el]
                return []

        ad = NikeSKAdapter(_DomDriver())
        # Stub minimal betslip DOM readers on the real BaseBrowserExecutionAdapter subclass
        ad.check_session_health = lambda **_kw: AdapterSessionHealth(  # type: ignore[method-assign]
            bookmaker="NikeSK",
            healthy=True,
            status=SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            checked_at=1797418800.0,
            balance_minor=10_000,
            detail="ok",
        )
        def slip_rows():
            odds = live_odds_str[0]
            return [_FakeEl(
                text=f"Slovan vs Trnava\nMenej ako 2.5\n{odds}",
                attrs={"data-atid": "ts-pick-view", "id": "te-pick-simple-555-777", "data-odds": odds},
            )]

        ad._betslip_leg_elements = slip_rows  # type: ignore[method-assign]
        ad._scan_stake_cap_banner = lambda: type("_Cap", (), {"detected": False, "offered_max_stake_cents": None})()  # type: ignore[method-assign]
        ad._read_betslip_payout_cents = lambda: int(round(float(stake_el.input_value()) * float(live_odds_str[0]) * 100))  # type: ignore[method-assign]
        ad._locate_stake_input = lambda: ('input[data-atid="te-input-stake"]', stake_el, None)  # type: ignore[method-assign]
        ad._locate_submit_button = lambda: ('button[data-atid="te-place-bet"]', sub_el, None)  # type: ignore[method-assign]
        ad._prepare_click_target = lambda _el: ((140, 116), None)  # type: ignore[method-assign]

        # Freeze the original slip before the price moves. A stale stake is not a new identity.
        row, = ad._betslip_leg_elements()
        request = dict(market="totals_2.5", selection="Menej ako 2.5", market_id="555", selection_id="777")
        identity = ad._leg_identity(row, ad._read_betslip_leg_info(row), **request)
        self.assertIsNotNone(identity)
        prepared_7 = PrepareLegResult(
            ready=True,
            status=AdapterPrepareStatus.READY,
            bookmaker="NikeSK",
            match_url="https://www.nike.sk/tipovanie/futbal/slovan-trnava",
            **request,
            _leg_identity=identity,
            stake_eur=7,
            min_acceptable_odds=Decimal("2.15"),
            prepared_at=1797418800.0,
            observed_odds=Decimal("2.15"),
            betslip_verified=True,
            selection_open=True,
            prepare_token="tok-initial-7",
        )

        # 2) First recheck asks for new_stake_eur=5 with min_acceptable_odds=2.15 while live odds shifted to 2.10
        live_odds_str[0] = "2.10"
        r1 = ad.recheck_prepared_leg(prepared_7, new_stake_eur=5, min_acceptable_odds=Decimal("2.15"))
        self.assertFalse(r1.ready)
        self.assertEqual(r1.status, AdapterPrepareStatus.ODDS_DROPPED)
        # Must report ACTUAL DOM/prepared stake (7), NOT unfilled target stake (5)!
        self.assertEqual(r1.stake_eur, 7)
        self.assertEqual(stake_el.input_value(), "7")
        self.assertEqual(stake_el.fill_calls, [])

        # 3) Even if caller passed a stale PrepareLegResult claiming stake_eur=5 while DOM still has "7",
        #    recheck_prepared_leg reads live DOM ("7" != 500c) and MUST fill "5"!
        stale_prepared_claiming_5 = replace(
            prepared_7,
            stake_eur=5,
            min_acceptable_odds=Decimal("2.10"),
            observed_odds=Decimal("2.10"),
            prepare_token="tok-stale-5",
        )
        r2 = ad.recheck_prepared_leg(stale_prepared_claiming_5, new_stake_eur=5, min_acceptable_odds=Decimal("2.10"))
        self.assertTrue(r2.ready, r2.reason)
        self.assertEqual(r2.stake_eur, 5)
        self.assertEqual(stake_el.fill_calls, ["5"])
        self.assertEqual(stake_el.input_value(), "5")

        # 4) Verify ExecBrokerHandler NEVER overwrites _prepared_cache on ready=False recheck,
        #    AND submit_leg fails closed (409 not_prepared) if cached prep has ready=False!
        with tempfile.TemporaryDirectory(prefix="r24_p01_broker_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=4.00 avg60=4.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            stake_el = _FakeEl(value="7", attrs={"data-atid": "te-input-stake"})
            ad.receipt_binding_verified = True  # Simulated recheck on an owned slip.
            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": ad}
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=root / "audit",
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "1"},
            )
            try:
                pool.warm_sync(True, reason="mode_live", blocking=True)
                aid = "20261217T110000Z_p01"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": False})["ok"])
                handler._prepared_cache["NikeSK"] = prepared_7
                # First recheck fails (ODDS_DROPPED) -> _prepared_cache["NikeSK"] MUST remain prepared_7!
                rc1 = handler.handle(
                    {
                        "op": "recheck_prepared_leg",
                        "attempt_id": aid,
                        "bookmaker": "NikeSK",
                        "request": {"new_stake_eur": 5, "min_acceptable_odds": "2.15"},
                    }
                )
                self.assertTrue(rc1["ok"])
                self.assertFalse(rc1["result"]["ready"])
                self.assertIs(handler._prepared_cache["NikeSK"], prepared_7)
                self.assertEqual(stake_el.fill_calls, [])
                # Second recheck succeeds (min_odds=2.10) -> DOM filled with "5" & cache updated!
                rc2 = handler.handle(
                    {
                        "op": "recheck_prepared_leg",
                        "attempt_id": aid,
                        "bookmaker": "NikeSK",
                        "request": {"new_stake_eur": 5, "min_acceptable_odds": "2.10"},
                    }
                )
                self.assertTrue(rc2["ok"])
                self.assertTrue(rc2["result"]["ready"])
                self.assertEqual(stake_el.input_value(), "5")
                self.assertEqual(handler._prepared_cache["NikeSK"].stake_eur, 5)
                self.assertEqual(stake_el.fill_calls, ["5"])
                # If _prepared_cache ever has ready=False, submit_leg MUST fail closed with 409 not_prepared!
                handler._prepared_cache["NikeSK"] = r1
                sub_denied = handler.handle(
                    {"op": "submit_leg", "attempt_id": aid, "bookmaker": "NikeSK", "dry_run": False, "request": {}}
                )
                self.assertFalse(sub_denied["ok"])
                self.assertEqual(sub_denied["http_status"], 409)
                self.assertEqual(sub_denied["error"], "submit_order")
                handler.handle({"op": "finish_attempt", "attempt_id": aid})
            finally:
                handler.cleanup_all(reason="test_done")
        del AnomalyCode

    def test_p0_3_warm_teardown_serialized_holdoff_and_locked_query_clear_ops(self) -> None:
        """P0-3 regression: teardown serialized against start_attempt/warm_sync, session_broker holdoff, locked query/clear."""
        with tempfile.TemporaryDirectory(prefix="r24_p03_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=4.00 avg60=4.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            teardown_entered = threading.Event()
            release_teardown = threading.Event()
            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": _FakeWarmAdapter("NikeSK")}
            base_launcher = self._make_slot_launcher(profiles_dir, adapters)

            def _blocking_close_launcher(bk: str, *, pilot_guard: Any = None) -> dict[str, Any]:
                res = base_launcher(bk, pilot_guard=pilot_guard)
                orig_close = res["close_fn"]

                def _slow_close() -> None:
                    if bk == "FortunaSK":
                        teardown_entered.set()
                        release_teardown.wait(timeout=3.0)
                    orig_close()

                res["close_fn"] = _slow_close
                return res

            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=_blocking_close_launcher,
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=root / "audit",
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            try:
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)

                # 1) Concurrent warm_teardown blocks start_attempt, check_session_health, and defers warm_sync(True)!
                td_out: dict[str, Any] = {}

                def _run_td() -> None:
                    td_out["res"] = handler.handle(
                        {"op": "warm_teardown", "bookmaker": "FortunaSK", "reason": "session_broker_check"}
                    )

                t = threading.Thread(target=_run_td, daemon=True)
                t.start()
                self.assertTrue(teardown_entered.wait(timeout=2.0))

                r_start = handler.handle({"op": "start_attempt", "attempt_id": "20261217T120000Z_race", "dry_run": True})
                self.assertEqual((r_start["ok"], r_start["http_status"], r_start["error"]), (False, 409, "single_flight_busy"))

                r_chk = handler.handle({"op": "check_session_health", "bookmaker": "FortunaSK"})
                self.assertEqual((r_chk["ok"], r_chk["http_status"], r_chk["error"]), (False, 409, "single_flight_busy"))

                r_ws = handler.handle({"op": "warm_sync", "desired_warm": True, "reason": "mode_dry_run"})
                self.assertTrue(r_ws.get("deferred_for_active_attempt"))

                release_teardown.set()
                t.join(timeout=3.0)
                self.assertTrue(td_out["res"]["ok"])

                # 2) After session_broker_check teardown, per-bookmaker holdoff prevents immediate warm_sync(True) re-launch!
                r_ws2 = handler.handle({"op": "warm_sync", "desired_warm": True, "reason": "mode_dry_run", "blocking": True})
                self.assertEqual(r_ws2["warm_pool"]["browsers"]["FortunaSK"]["state"], "off")
                self.assertEqual(r_ws2["warm_pool"]["browsers"]["NikeSK"]["state"], "ready")

                # 3) query_ticket_status REQUIRES matching active attempt_id (409 no_active_attempt otherwise!)
                r_q_no = handler.handle(
                    {"op": "query_ticket_status", "bookmaker": "FortunaSK", "request": {"ticket_id": "TKT-1"}}
                )
                self.assertEqual((r_q_no["ok"], r_q_no["http_status"], r_q_no["error"]), (False, 409, "no_active_attempt"))

                # 4) clear_betslips_and_park rejects mismatched/missing attempt_id while an attempt is active!
                aid = "20261217T120500Z_clr"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})["ok"])
                r_clr_bad = handler.handle({"op": "clear_betslips_and_park", "attempt_id": "20261217T120500Z_other"})
                self.assertEqual((r_clr_bad["ok"], r_clr_bad["http_status"], r_clr_bad["error"]), (False, 409, "single_flight_busy"))
                r_clr_none = handler.handle({"op": "clear_betslips_and_park"})
                self.assertEqual((r_clr_none["ok"], r_clr_none["http_status"], r_clr_none["error"]), (False, 409, "single_flight_busy"))
                r_clr_ok = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid})
                self.assertTrue(r_clr_ok["ok"])
                handler.handle({"op": "finish_attempt", "attempt_id": aid})
            finally:
                release_teardown.set()
                handler.cleanup_all(reason="test_done")

    def test_p1_1_halt_in_attempt_triggers_synchronous_warm_teardown_before_finish_returns(self) -> None:
        """P1-1 regression: halted attempt synchronously tears down warm pool in finish_attempt (zero async race!)."""
        from surebet.execution.adapters.base import AnomalyCode

        with tempfile.TemporaryDirectory(prefix="r24_p11_sync_td_") as td:
            root = Path(td)
            profiles_dir = root / "profiles"
            audit_dir = root / "audit"
            psi_ok = root / "psi_ok"
            mem_ok = root / "mem_ok"
            psi_ok.write_text("some avg10=5.00 avg60=5.00 avg300=4.00 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")
            now_ts = 1797418800.0

            class _CaptchaAdapter(_FakeWarmAdapter):
                def prepare_leg(self, match_url, market, selection, stake_eur, min_acceptable_odds, **kwargs):
                    del kwargs
                    return PrepareLegResult(
                        ready=False,
                        status=AdapterPrepareStatus.SESSION_UNHEALTHY,
                        bookmaker=self.bookmaker,
                        match_url=match_url,
                        market=market,
                        selection=selection,
                        stake_eur=stake_eur,
                        min_acceptable_odds=min_acceptable_odds,
                        prepared_at=now_ts,
                        anomaly_code=AnomalyCode.CHALLENGE_2FA_CAPTCHA,
                        reason="captcha_detected",
                    )

            adapters = {
                "FortunaSK": _CaptchaAdapter("FortunaSK", clock=lambda: now_ts),
                "NikeSK": _FakeWarmAdapter("NikeSK", live_odds="2.15", clock=lambda: now_ts),
            }
            close_log: list[tuple[str, float]] = []
            pool = EXEC_BROKER._WarmBrowserPoolManager(
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=self._make_slot_launcher(profiles_dir, adapters, close_log=close_log),
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                profiles_dir=profiles_dir,
                proxy_config="/nonexistent/proxy.json",
                lock_file=root / "locks" / "probe.lock",
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                browser_manager=pool,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
            )
            sock_path = Path("/tmp") / f"sb_r24_p11_{os.getpid()}.sock"
            store = PilotStore(root / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: now_ts)
            self.addCleanup(store.close)
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            _seed_logged_in_sessions(store, now_ts)
            store.update_config({"mode": "dry_run"}, now_ts=now_ts)

            with _ExecBrokerThread(sock_path, handler):
                ec = UnixSocketExecClient(sock_path)
                ec.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(ec.warm_status()["warm_pool"]["state"], "ready")

                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=UnixSocketExecAuditStore(ec),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", ec),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", ec),
                    exec_client=ec,
                    env={"PHASE_B_LIVE_EXECUTION": "0"},
                    clock=lambda: now_ts,
                )
                # Disable async warm_sync thread to PROVE finish_attempt tears down synchronously!
                engine._trigger_warm_sync_async = lambda *_a, **_kw: None  # type: ignore[method-assign]

                opp = _warm_request(now_ts)
                assert opp is not None
                res = engine.execute_opportunity(opp, now_ts=now_ts)
                self.assertEqual(res.status, PilotAttemptStatus.FAILED)
                self.assertTrue(res.halt_triggered)

                # IMMEDIATELY upon return (ZERO sleep/poll!), warm pool is ALREADY off and BOTH slots closed!
                wp_now = ec.warm_status()["warm_pool"]
                self.assertEqual(wp_now["state"], "off")
                self.assertFalse(wp_now["desired_warm"])
                self.assertEqual({bk for bk, _ in close_log}, {"FortunaSK", "NikeSK", "Tipos"})

    def _make_clear_pool_and_handler(
        self,
        root: Path,
        adapters: dict[str, _FakeWarmAdapter],
        *,
        drivers_by_bk: dict[str, _FakeWarmDriver] | None = None,
    ) -> tuple[Any, Any]:
        profiles_dir = root / "profiles"
        psi_ok = root / "psi_ok"
        mem_ok = root / "mem_ok"
        psi_ok.write_text("some avg10=4.00 avg60=4.00 avg300=3.00 total=1\n", encoding="utf-8")
        mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")
        pool = EXEC_BROKER._WarmBrowserPoolManager(
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            cpu_psi_path=str(psi_ok),
            meminfo_path=str(mem_ok),
            warm_stagger_sec=0.0,
            slot_launcher=self._make_slot_launcher(profiles_dir, adapters, drivers_by_bk=drivers_by_bk),
        )
        handler = EXEC_BROKER.ExecBrokerHandler(
            audit_dir=root / "audit",
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            lock_file=root / "locks" / "probe.lock",
            cpu_psi_path=str(psi_ok),
            meminfo_path=str(mem_ok),
            browser_manager=pool,
            env={"PHASE_B_LIVE_EXECUTION": "0"},
        )
        return pool, handler

    @staticmethod
    def _prepare_payload(bookmaker: str) -> dict[str, Any]:
        return {
            "match_url": f"https://example.test/{bookmaker}/match",
            "stake_eur": 5,
            "min_acceptable_odds": "2.00",
            "expected_odds": "2.10",
            "market": "totals_2.5",
            "selection": "Viac ako 2.5",
        }

    def test_clear_betslips_and_park_reports_only_verified_clears_and_retires_failed_slot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r24_clear_fail_") as td:
            root = Path(td)
            adapters = {
                "FortunaSK": _FakeWarmAdapter("FortunaSK"),
                "NikeSK": _FakeWarmAdapter("NikeSK", clear_raises=True),
            }
            drivers: dict[str, _FakeWarmDriver] = {}
            pool, handler = self._make_clear_pool_and_handler(root, adapters, drivers_by_bk=drivers)
            try:
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                aid = "20261217T130000Z_clear_fail"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})["ok"])
                for bk in ("FortunaSK", "NikeSK"):
                    prep = handler.handle(
                        {"op": "prepare_leg", "attempt_id": aid, "bookmaker": bk, "request": self._prepare_payload(bk)}
                    )
                    self.assertTrue(prep["ok"], prep)
                    self.assertTrue(prep["result"]["ready"], prep["result"]["reason"])

                res = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid})
                self.assertTrue(res["ok"])
                self.assertEqual(res["cleared"], ["FortunaSK"])
                self.assertEqual(res["failed"], ["NikeSK"])
                self.assertNotIn("NikeSK", res["parked"])
                self.assertEqual(res["parked"], {"FortunaSK": "about:blank"})
                # Raised clear: reported once, never retried, slot retired instead of parked ready.
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 1)
                self.assertFalse(pool.has_active_slot("NikeSK"))
                ninfo = res["warm_pool"]["browsers"]["NikeSK"]
                self.assertEqual(ninfo["state"], "error")
                self.assertIn("betslip_clear_unverified", ninfo["last_error"])
                self.assertEqual(handler._prepared_cache, {})

                fin = handler.handle({"op": "finish_attempt", "attempt_id": aid})
                self.assertTrue(fin["ok"])
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 1)  # verified -> no repeat
                self.assertFalse(pool.has_active_slot("NikeSK"))
            finally:
                handler.cleanup_all(reason="test_done")

    def test_verified_clean_slot_is_not_cleared_twice_and_redirty_requires_new_clear(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r24_clear_dedupe_") as td:
            root = Path(td)
            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": _FakeWarmAdapter("NikeSK")}
            drivers: dict[str, _FakeWarmDriver] = {}
            pool, handler = self._make_clear_pool_and_handler(root, adapters, drivers_by_bk=drivers)
            try:
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                aid = "20261217T131000Z_clear_dedupe"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})["ok"])
                for bk in ("FortunaSK", "NikeSK"):
                    self.assertTrue(
                        handler.handle(
                            {
                                "op": "prepare_leg",
                                "attempt_id": aid,
                                "bookmaker": bk,
                                "request": self._prepare_payload(bk),
                            }
                        )["result"]["ready"]
                    )

                res1 = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid})
                self.assertEqual(res1["cleared"], ["FortunaSK", "NikeSK"])
                self.assertEqual(res1["failed"], [])
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 1)
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 1)

                # Repeated explicit clear on verified-empty blank-page slots: no adapter input at all.
                res2 = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid})
                self.assertEqual(res2["cleared"], ["FortunaSK", "NikeSK"])
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 1)
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 1)

                # A new prepared leg dirties only its own slot -> that slot must be cleared again.
                self.assertTrue(
                    handler.handle(
                        {
                            "op": "prepare_leg",
                            "attempt_id": aid,
                            "bookmaker": "FortunaSK",
                            "request": self._prepare_payload("FortunaSK"),
                        }
                    )["result"]["ready"]
                )
                res3 = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid})
                self.assertEqual(res3["cleared"], ["FortunaSK", "NikeSK"])
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 2)
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 1)
            finally:
                handler.cleanup_all(reason="test_done")

    def test_finish_attempt_clears_only_touched_slots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r24_clear_touch_") as td:
            root = Path(td)
            adapters = {"FortunaSK": _FakeWarmAdapter("FortunaSK"), "NikeSK": _FakeWarmAdapter("NikeSK")}
            drivers: dict[str, _FakeWarmDriver] = {}
            pool, handler = self._make_clear_pool_and_handler(root, adapters, drivers_by_bk=drivers)
            try:
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                aid = "20261217T132000Z_clear_touch"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})["ok"])
                self.assertTrue(
                    handler.handle(
                        {
                            "op": "prepare_leg",
                            "attempt_id": aid,
                            "bookmaker": "FortunaSK",
                            "request": self._prepare_payload("FortunaSK"),
                        }
                    )["result"]["ready"]
                )
                fin = handler.handle({"op": "finish_attempt", "attempt_id": aid})
                self.assertTrue(fin["ok"])
                self.assertEqual(adapters["FortunaSK"].clear_betslip_calls, 1)  # touched -> cleared once
                self.assertEqual(adapters["NikeSK"].clear_betslip_calls, 0)  # unrelated slot -> no input
                self.assertEqual(drivers["FortunaSK"].url, "about:blank")
                self.assertEqual(drivers["NikeSK"].url, "about:blank")
                wp = fin["warm_pool"]
                self.assertEqual(wp["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(wp["browsers"]["NikeSK"]["state"], "ready")
            finally:
                handler.cleanup_all(reason="test_done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
