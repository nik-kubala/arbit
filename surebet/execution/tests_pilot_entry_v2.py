"""Offline v2 entry contracts. No broker, network or provider profile."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from .pilot_engine import PilotGate
from .pilot_exec_bridge import PilotArbDispatcher, arb_opp_to_pilot_opportunity
from .tests_pilot_engine import _make_opp
from .tests_r27f_telegram_parity import _StubEngine
from .tests_r38_dispatch import candidate, NOW

VERSION = "pilot_policy/v2"


def pending(score=60):
    row = candidate()
    row.update(pilot_policy=VERSION, state="active", identity_verified=False,
               identity_provisional=True, klass="diagnostic", match_confidence={"score": score},
               actionable=False, publication_verified=False, revalidation={"status": "refreshing"})
    row["legs"] = [dict(leg, observed_at=NOW - 180, confirmed_at=None) for leg in row["legs"]]
    return row


class Entry(unittest.TestCase):
    def setUp(self):
        self.engine = _StubEngine()
        self.engine.store.get_config = lambda: SimpleNamespace(pilot_policy=VERSION)
        self.engine.get_status = lambda **kw: dict(mode="dry_run", pilot_policy=VERSION,
            active_hours={"enabled": True, "in_window": True}, dry_run=True)
        self.disp = PilotArbDispatcher(self.engine, clock=lambda: NOW)
        self.addCleanup(self.disp.stop)

    def test_launch_before_refresh_without_fabricated_confirmation(self):
        row = pending()
        self.disp.notify_opportunities([row], snapshot_seq=1, is_current=lambda _: True)
        self.assertEqual(len(self.disp._pending), 1)
        self.disp.process_batch([row], now_ts=NOW, snapshot_seq=1, is_current=lambda _: True)
        self.assertEqual(len(self.engine.executed), 1)
        opp = arb_opp_to_pilot_opportunity(row, now_ts=NOW, pilot_v2=True)
        self.assertFalse(opp.identity_verified)
        self.assertEqual(opp.extra["identity_score"], 60)
        self.assertTrue(all(l.confirmed_at is None and l.observed_at == NOW - 180 for l in opp.legs))

    def test_no_bypass_for_missing_score_veto_withdrawal_or_version_change(self):
        for row in [pending(None), pending(False), pending(59.99), pending(101),
                    pending(float("nan")), dict(pending(), identity_conflict=True),
                    dict(pending(), revalidation={"status": "invalidated"}),
                    dict(pending(), pilot_policy="legacy_micro/v1")]:
            self.disp.process_batch([row], now_ts=NOW, is_current=lambda _: True)
            self.assertFalse(self.engine.executed)
        for claim in (None, lambda _: False):
            self.disp.process_batch([pending()], now_ts=NOW, is_current=claim)
            self.assertFalse(self.engine.executed)
        self.engine.store.get_config = lambda: SimpleNamespace(pilot_policy="legacy_micro/v1")
        self.disp.process_batch([pending()], now_ts=NOW, is_current=lambda _: True)
        self.assertFalse(self.engine.executed)

    def test_hours_enforced_for_v2_dry(self):
        self.engine.get_status = lambda **kw: dict(mode="dry_run", pilot_policy=VERSION,
            active_hours={"enabled": True, "in_window": False}, dry_run=True)
        self.disp.process_batch([pending()], now_ts=NOW, is_current=lambda _: True)
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.engine.skips[-1]["reason_code"], "outside_active_hours")

    def test_gate_score_start_odds_and_explicit_conflict(self):
        opp = _make_opp(now_ts=NOW, leg1_start=NOW + 10, leg2_start=NOW + 10,
                        leg1_confirmed_at=NOW - 240, leg2_confirmed_at=NOW - 240,
                        identity_verified=False, identity_status="diagnostic",
                        settlement="unknown", settlement_status="unknown", settlement_completed=None,
                        extra={"identity_score": 60, "pilot_policy": VERSION})
        def run(value):
            return PilotGate.evaluate(value, now_ts=NOW, max_stake_eur=25,
                allow_unverified_pilot=False, dry_run=True, pilot_v2=True)
        ok = run(opp)
        self.assertTrue(ok.allowed, ok.blocks)
        self.assertLessEqual(ok.leg1_stake_cents + ok.leg2_stake_cents, 2500)
        self.assertLessEqual(max(ok.leg1_stake_cents, ok.leg2_stake_cents), 2400)
        self.assertFalse(ok.diagnostic_identity_override)
        for bad in (replace(opp, identity_conflict=True), replace(opp, extra={"identity_score": 59}),
                    replace(opp, legs=tuple(replace(l, price="2.01") for l in opp.legs)),
                    replace(opp, legs=tuple(replace(l, event_start_at=NOW) for l in opp.legs))):
            self.assertFalse(run(bad).allowed)
        legacy = PilotGate.evaluate(opp, now_ts=NOW, max_stake_eur=15,
                                    allow_unverified_pilot=False, dry_run=True)
        self.assertFalse(legacy.allowed)
        self.assertIn("kickoff_too_close", legacy.blocks)
        self.assertIn("freshness_stale", legacy.blocks)


if __name__ == "__main__":
    unittest.main()
