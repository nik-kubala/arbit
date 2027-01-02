"""TDD unit, boundary, fault-injection and differential tests for Pilot v2 formal verification."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_DIR = Path(__file__).resolve().parent
VERIFY_SCRIPT = VERIFY_DIR / "verify_pilot_v2.py"


def _load_v2():
    if str(VERIFY_DIR) not in sys.path:
        sys.path.insert(0, str(VERIFY_DIR))
    import verify_pilot_v2

    return verify_pilot_v2


def _make_candidate(**overrides):
    base = dict(
        identity_score=60,
        identity_verified=False,
        reval_status="detected",
        hard_conflict=False,
        identity_valid_until=None,
        start1=1_800_000_010.0,
        start2=1_800_000_010.0,
        quote_confirmed_at=None,
        profit_bp=100,
        leg1_book="FortunaSK",
        leg2_book="NikeSK",
    )
    base.update(overrides)
    return base


def _make_grant(**overrides):
    base = dict(
        attempt_id="att-v2-001",
        opp_hash="a" * 64,
        binding="b" * 64,
        leg1_cents=1200,
        leg2_cents=1300,
        cost_cents=0,
        issued_at=1_000.0,
        expires_at=1_120.0,
        start1=2_000.0,
        start2=2_000.0,
        identity_valid_until=None,
        score=60,
        hard_conflict=False,
        net_roi_ok=True,
    )
    base.update(overrides)
    return base


class PilotV2PureModelTests(unittest.TestCase):
    """Pure Lean-reference-model tests (`spec_only`, zero surebet.* imports)."""

    def test_candidate_admits_without_waiting_for_revalidation(self) -> None:
        v2 = _load_v2()
        now = 1_800_000_000.0
        for status in ("detected", "refreshing", "estimated", "confirmed"):
            with self.subTest(status=status):
                self.assertTrue(v2.lean_v2_candidate_admits(_make_candidate(reval_status=status), now))
        self.assertTrue(v2.lean_v2_candidate_admits(_make_candidate(identity_score=100), now))
        # No quote age limit: arbitrarily old or missing confirmation still allowed.
        self.assertTrue(v2.lean_v2_candidate_admits(_make_candidate(quote_confirmed_at=1.0), now))
        self.assertTrue(v2.lean_v2_candidate_admits(_make_candidate(quote_confirmed_at=None), now))
        # Rejections: score bounds, invalidated, hard conflicts, kickoff, clock ahead, ROI, bookmakers.
        for bad in (
            dict(identity_score=59),
            dict(identity_score=59.99),
            dict(identity_score=100.01),
            dict(identity_score=float("nan")),
            dict(reval_status="invalidated"),
            dict(hard_conflict=True),
            dict(start1=now),
            dict(start2=now),
            dict(start1=now - 1.0),
            dict(identity_valid_until=now),
            dict(quote_confirmed_at=now + 0.001),
            dict(profit_bp=99),
            dict(leg1_book="Synottip"),
            dict(leg1_book="Stake"),
            dict(leg2_book="Stake"),
            dict(leg1_book="FortunaSK", leg2_book="FortunaSK"),
        ):
            with self.subTest(bad=bad):
                self.assertFalse(v2.lean_v2_candidate_admits(_make_candidate(**bad), now))

    def test_deadlines_5s_reserve_reread_and_no_15s_cap(self) -> None:
        v2 = _load_v2()
        self.assertEqual(v2.PILOT_V2_STORNO_RESERVE_S, 5)
        d1 = v2.lean_v2_first_press_end(
            plan_at=180.0,
            prep_at=170.0,
            start1_at=160.0,
            start2_at=165.0,
            grant_expiry=190.0,
            reserve_s=5.0,
            publication_at=None,
            price_at=None,
            identity_at=None,
        )
        self.assertEqual(d1, 155.0)
        self.assertIsNone(
            v2.lean_v2_first_press_end(
                plan_at=180.0, prep_at=170.0, start1_at=160.0, start2_at=165.0,
                grant_expiry=190.0, reserve_s=4.9,
            )
        )
        # 25 seconds after confirmed2 (> legacy 15s cap) MUST succeed in v2 when before start2 and d1 - 5.
        d2 = v2.lean_v2_second_press_end(
            plan_at=300.0,
            prep_at=290.0,
            prior_storno_at=250.0,
            ticket_until=260.0,
            accepted_at=100.0,
            window_s=600.0,
            start1_at=300.0,
            start2_at=300.0,
            grant_expiry=300.0,
            reserve_s=5.0,
            confirmed2_at=105.0,
        )
        self.assertEqual(d2, 245.0)
        self.assertTrue(
            v2.lean_v2_hedge_allowed(
                same_selection=True,
                price_unchanged=True,
                storno_activated=True,
                other_checks=True,
                recorded_at=129.0,
                accepted_at=100.0,
                confirmed2_at=105.0,
                now=130.0,  # 25s after confirmed2!
                start1_at=300.0,
                start2_at=300.0,
                d1=250.0,
                margin_s=0.0,
            )
        )
        # Rejections: no fresh post-fill re-read, clock ahead, price change, kickoff, 5s reserve exhausted.
        for bad in (
            dict(confirmed2_at=99.0),
            dict(confirmed2_at=131.0),
            dict(price_unchanged=False),
            dict(same_selection=False),
            dict(storno_activated=False),
            dict(start1_at=130.0),
            dict(start2_at=130.0),
            dict(d1=135.0),  # 130 + 5 == 135 -> reserve exhausted, yet 5s remain for storno!
            dict(recorded_at=131.0),
        ):
            kwargs = dict(
                same_selection=True, price_unchanged=True, storno_activated=True, other_checks=True,
                recorded_at=129.0, accepted_at=100.0, confirmed2_at=105.0, now=130.0,
                start1_at=300.0, start2_at=300.0, d1=250.0, margin_s=0.0,
            )
            kwargs.update(bad)
            with self.subTest(bad=bad):
                self.assertFalse(v2.lean_v2_hedge_allowed(**kwargs))

    def test_limits_narrow_stakes_and_exact_1pct_net_roi(self) -> None:
        v2 = _load_v2()
        narrowed = v2.lean_v2_limits_narrow(policy_max_eur=45, policy_daily=10, policy_min_roi_bp=50)
        self.assertEqual(
            narrowed,
            dict(total_cents=2500, leg_cents=2400, daily_tickets=3,
                 attempt_loss_cents=2500, daily_loss_cents=100_000, min_roi_bp=100),
        )
        tight = v2.lean_v2_limits_narrow(policy_max_eur=10, policy_daily=2, policy_min_roi_bp=250)
        self.assertEqual(tight["total_cents"], 1000)
        self.assertEqual(tight["leg_cents"], 900)
        self.assertEqual(tight["daily_tickets"], 2)
        self.assertEqual(tight["min_roi_bp"], 250)

        self.assertTrue(v2.lean_v2_stakes_valid(narrowed, 2400, 100, (0, 0)))
        self.assertFalse(v2.lean_v2_stakes_valid(narrowed, 2500, 100, (0, 0)))
        self.assertFalse(v2.lean_v2_stakes_valid(narrowed, 1300, 1300, (0, 0)))
        self.assertFalse(v2.lean_v2_stakes_valid(narrowed, 1200, 1300, (1, 0)))
        self.assertTrue(v2.lean_v2_stakes_valid(narrowed, 1200, 1200, (60, 40)))
        self.assertFalse(v2.lean_v2_stakes_valid(narrowed, 1200, 1200, None))
        # Exact 1% net ROI cliff
        self.assertTrue(v2.lean_v2_net_admissible(narrowed, "2.02", "2.02", 100, 100, (0, 0)))
        self.assertFalse(v2.lean_v2_net_admissible(narrowed, "2.02", "2.02", 100, 100, (1, 0)))
        self.assertTrue(v2.lean_v2_net_admissible(narrowed, "2.11", "1.95", 1200, 1300, (0, 0)))
        self.assertFalse(v2.lean_v2_net_admissible(narrowed, "2.10", "1.95", 1200, 1300, (0, 0)))

    def test_one_attempt_grant_dry_isolation_and_broker_gate(self) -> None:
        v2 = _load_v2()
        g = _make_grant()
        self.assertIsNotNone(v2.lean_v2_authorize_grant("LIVE", True, False, "pilot_policy/v2", "pilot_plan/v2", g, 1_010.0, 1_200.0))
        # DRY, OFF, HALTED, env off, allow_unverified, legacy version/schema all denied.
        for args in (
            ("DRY_RUN", True, False, "pilot_policy/v2", "pilot_plan/v2"),
            ("OFF", True, False, "pilot_policy/v2", "pilot_plan/v2"),
            ("HALTED", True, False, "pilot_policy/v2", "pilot_plan/v2"),
            ("LIVE", False, False, "pilot_policy/v2", "pilot_plan/v2"),
            ("LIVE", True, True, "pilot_policy/v2", "pilot_plan/v2"),
            ("LIVE", True, False, "legacy_micro/v1", "pilot_plan/v2"),
            ("LIVE", True, False, "pilot_policy/v2", "legacy_unversioned"),
        ):
            with self.subTest(args=args):
                self.assertIsNone(v2.lean_v2_authorize_grant(*args, g, 1_010.0, 1_200.0))
        # Broker gate closes permanently on refusal.
        gate = v2.LeanV2BrokerGate(attempt_id=g["attempt_id"], active_grant=g)
        denied_gate, ok = v2.lean_v2_broker_check(
            gate, mode="LIVE", env_live=True, allow_unverified=False,
            req_attempt_id=g["attempt_id"], req_binding=g["binding"],
            is_submit=True, is_leg2=False, claim_current=False,
            prices_net_ok=True, route_clear=True, safety_clear=True, now=1_010.0,
        )
        self.assertFalse(ok)
        self.assertTrue(denied_gate.closed)
        _, ok_after = v2.lean_v2_broker_check(
            denied_gate, mode="LIVE", env_live=True, allow_unverified=False,
            req_attempt_id=g["attempt_id"], req_binding=g["binding"],
            is_submit=True, is_leg2=False, claim_current=True,
            prices_net_ok=True, route_clear=True, safety_clear=True, now=1_010.0,
        )
        self.assertFalse(ok_after)

    def test_guard_drain_only_covers_the_committed_owner(self) -> None:
        v2 = _load_v2()
        for owner in (None, "other", "active"):
            for start in (False, True):
                for emergency in (False, True):
                    self.assertEqual(v2.lean_v2_guard_allows(False, emergency, start, owner, "active"),
                                     owner == "active" and not start and not emergency)
                    self.assertEqual(v2.lean_v2_guard_allows(True, emergency, start, owner, "active"),
                                     not emergency)

    def test_open_fee_bound_survives_partial_credit_and_midnight(self) -> None:
        v2 = _load_v2()
        for principal, paid, due in ((1200, 0, 1203), (700, 1, 702), (700, 5, 700), (0, 1, 0)):
            self.assertEqual(v2.lean_v2_open_cost(principal, 3, paid), due)

    def test_repeatable_ledger_proven_end_3_tickets_and_halt(self) -> None:
        v2 = _load_v2()
        st = v2.lean_v2_ledger_init()
        st = v2.lean_v2_ledger_step(st, ("arm_live",))
        self.assertTrue(st.live_armed)
        # Attempt 1: hedged (counts 1 on FortunaSK, 1 on NikeSK)
        st = v2.lean_v2_ledger_step(st, ("reserve", "a1", "h1", "FortunaSK", "NikeSK", 1200, 1300, 0))
        st = v2.lean_v2_ledger_step(st, ("claim_leg1", "a1"))
        st = v2.lean_v2_ledger_step(st, ("resolve_leg1", "a1", "ACCEPTED", 1200))
        st = v2.lean_v2_ledger_step(st, ("claim_leg2", "a1"))
        st = v2.lean_v2_ledger_step(st, ("resolve_leg2", "a1", "ACCEPTED", 1300))
        st = v2.lean_v2_ledger_step(st, ("finish", "a1", "HEDGED"))
        self.assertTrue(st.live_armed and not st.halted)
        # Attempt 2: storno without refund credit MUST HALT and block next reservation!
        st = v2.lean_v2_ledger_step(st, ("reserve", "a2", "h2", "FortunaSK", "NikeSK", 1200, 1300, 0))
        st = v2.lean_v2_ledger_step(st, ("claim_leg1", "a2"))
        st = v2.lean_v2_ledger_step(st, ("resolve_leg1", "a2", "ACCEPTED", 1200))
        st = v2.lean_v2_ledger_step(st, ("finish", "a2", "STORNO_CONFIRMED"))
        self.assertTrue(st.halted)
        blocked = v2.lean_v2_ledger_step(st, ("reserve", "a3", "h3", "FortunaSK", "NikeSK", 1200, 1300, 0))
        self.assertEqual(len(blocked.attempts), len(st.attempts))
        # Rejected ticket does not consume the 3-ticket daily quota; FAILED disarms LIVE.
        st2 = v2.lean_v2_ledger_step(v2.lean_v2_ledger_init(), ("arm_live",))
        st2 = v2.lean_v2_ledger_step(st2, ("reserve", "r1", "hr1", "FortunaSK", "NikeSK", 100, 100, 0))
        st2 = v2.lean_v2_ledger_step(st2, ("claim_leg1", "r1"))
        st2 = v2.lean_v2_ledger_step(st2, ("resolve_leg1", "r1", "REJECTED", None))
        st2 = v2.lean_v2_ledger_step(st2, ("finish", "r1", "FAILED"))
        self.assertFalse(st2.live_armed)
        self.assertFalse(st2.halted)
        self.assertEqual(v2.lean_v2_book_tickets(st2.attempts, "FortunaSK"), 0)
        # 3 accepted tickets on FortunaSK blocks 4th FortunaSK attempt.
        st3 = v2.lean_v2_ledger_step(v2.lean_v2_ledger_init(), ("arm_live",))
        for idx in range(3):
            aid = f"f{idx}"
            st3 = v2.lean_v2_ledger_step(st3, ("reserve", aid, f"hf{idx}", "FortunaSK", "NikeSK", 100, 100, 0))
            st3 = v2.lean_v2_ledger_step(st3, ("claim_leg1", aid))
            st3 = v2.lean_v2_ledger_step(st3, ("resolve_leg1", aid, "ACCEPTED", 100))
            st3 = v2.lean_v2_ledger_step(st3, ("claim_leg2", aid))
            st3 = v2.lean_v2_ledger_step(st3, ("resolve_leg2", aid, "ACCEPTED", 100))
            st3 = v2.lean_v2_ledger_step(st3, ("finish", aid, "HEDGED"))
        self.assertEqual(v2.lean_v2_book_tickets(st3.attempts, "FortunaSK"), 3)
        st4 = v2.lean_v2_ledger_step(st3, ("reserve", "f3", "hf3", "FortunaSK", "Tipos", 100, 100, 0))
        self.assertEqual(len(st4.attempts), 3)
        st5 = v2.lean_v2_ledger_step(st3, ("reserve", "nt0", "hnt0", "Tipos", "TipsportSK", 100, 100, 0))
        self.assertEqual(len(st5.attempts), 4)


class PilotV2MutationTests(unittest.TestCase):
    """Ensure the verifier catches injected regressions (non-vacuity)."""

    def test_spec_only_detects_weakened_invariants(self) -> None:
        v2 = _load_v2()
        # Mutate candidate admission to accept score 59.
        orig_admits = v2.lean_v2_candidate_admits
        with mock.patch.object(
            v2, "lean_v2_candidate_admits",
            side_effect=lambda c, n: True if c["identity_score"] == 59 else orig_admits(c, n),
        ):
            stats = v2._StandaloneStats()
            v2.run_spec_only_v2_suites(stats)
            self.assertGreater(len(stats.divergences), 0, "spec_only missed score=59 regression")
        self.assertIs(v2.lean_v2_candidate_admits, orig_admits)

        # Mutate reserve check to accept 4s reserve.
        orig_first = v2.lean_v2_first_press_end
        with mock.patch.object(
            v2, "lean_v2_first_press_end",
            side_effect=lambda **kw: orig_first(**{**kw, "reserve_s": max(kw["reserve_s"], 5.0)}),
        ):
            stats = v2._StandaloneStats()
            v2.run_spec_only_v2_suites(stats)
            self.assertGreater(len(stats.divergences), 0, "spec_only missed 4s reserve regression")

        # Mutate stake validation to accept 2500 on leg 1.
        orig_stakes = v2.lean_v2_stakes_valid
        with mock.patch.object(
            v2, "lean_v2_stakes_valid",
            side_effect=lambda lim, s1, s2, costs: True if s1 == 2500 else orig_stakes(lim, s1, s2, costs),
        ):
            stats = v2._StandaloneStats()
            v2.run_spec_only_v2_suites(stats)
            self.assertGreater(len(stats.divergences), 0, "spec_only missed 2500 leg cap regression")

        # Mutate authorization to allow DRY_RUN.
        orig_auth = v2.lean_v2_authorize_grant
        with mock.patch.object(
            v2, "lean_v2_authorize_grant",
            side_effect=lambda mode, *rest: rest[3] if mode == "DRY_RUN" else orig_auth(mode, *rest),
        ):
            stats = v2._StandaloneStats()
            v2.run_spec_only_v2_suites(stats)
            self.assertGreater(len(stats.divergences), 0, "spec_only missed DRY_RUN authorization regression")


class PilotV2CLIVerifierTests(unittest.TestCase):
    """End-to-end offline execution of `verify_pilot_v2.py`."""

    EXPECTED_SUITES = {
        "v2_dispatch_evidence_no_revalidation",
        "v2_deadlines_5s_reserve_reread_no_15s",
        "v2_caps_25_24_1pct_net_roi_and_tariff",
        "v2_one_attempt_grant_dry_isolation_and_broker_preflight",
        "v2_repeatable_proven_end_3_tickets_and_halt",
    }

    def _run_cli(self, *args: str) -> dict:
        env = os.environ.copy()
        env["PHASE_B_LIVE_EXECUTION"] = "0"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-B", str(VERIFY_SCRIPT), *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        start = proc.stdout.find("{")
        end = proc.stdout.rfind("}")
        self.assertGreater(end, start, proc.stdout)
        return json.loads(proc.stdout[start : end + 1])

    def test_cli_spec_only_passes(self) -> None:
        data = self._run_cli("--spec-only")
        self.assertEqual(data["status"], "PASS")
        self.assertEqual(data["source"], "spec_only")
        self.assertEqual(data["divergences"], [])
        self.assertGreater(data["total_invariant_checks"], 0)

    def test_cli_direct_import_passes_all_five_suites(self) -> None:
        data = self._run_cli()
        self.assertEqual(data["status"], "PASS")
        self.assertEqual(data["source"], "direct_import")
        self.assertEqual(data["divergences"], [])
        self.assertEqual(set(data["suites"]), self.EXPECTED_SUITES)
        for name, info in data["suites"].items():
            self.assertEqual(info["status"], "PASS", name)
            self.assertGreater(info["assertions"], 0, name)
            self.assertEqual(info["divergences"], 0, name)


if __name__ == "__main__":
    unittest.main()
