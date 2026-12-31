"""Offline only: deterministic clocks, no browser, network or real input events."""
import subprocess
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import patch

from .adapters import submit_trace
from .adapters.driver import ActiveCdpElement, BrowserDriverError, ElementClickInterceptedError, _FENCE_JS


class Clock:
    wall = 100.0
    mono = 10.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono


class Target(ActiveCdpElement):
    """Keep the real dispatch sequence; replace only browser operations."""

    def __init__(self, trace, guard=None):
        self.sent = []
        self.commands = []
        driver = SimpleNamespace(_document=object(), _input_guard=guard, _send=self.send)
        super().__init__(driver, 1)
        self._point = (4, 5)
        self._wager_deadline = trace.deadline
        self.submit_trace = trace

    def send(self, method, params):
        self.sent.append(params["type"])

    def _hit_result(self, x, y):
        return {"ok": True}

    def _center_xy(self):
        return self._point

    def _command(self, op):
        self.commands.append(op)
        return True


class PressTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(submit_trace, "time", self.clock))

    def test_short_budget_consumed_during_proof_even_with_frozen_wall(self):
        def proof():
            self.clock.mono += .125
            return True

        trace = submit_trace.SubmitTrace(proof, 100.125)
        self.assertFalse(trace.authorize() and trace.before_press())
        self.assertIsNone(trace.press)

    def test_clock_rollback_cannot_reopen_authorization(self):
        trace = submit_trace.SubmitTrace(lambda: True, 112)
        self.assertTrue(trace.authorize())
        self.clock.wall = 99
        self.assertFalse(trace.before_press())
        self.clock.wall = 100
        self.assertFalse(trace.before_press())

    def test_old_scalar_rpc_cannot_dispatch_physical_press(self):
        self.refused(Target(submit_trace.SubmitTrace(lambda: True, 112)))

    def test_journal_regression_at_binding_survives_catch_up_before_authorize(self):
        # 250 ms left at the journal watermark, but 375 ms elapse before authorization.
        self.clock.wall = 99.75
        trace = self.trace(until=100.25, journal=100)
        self.clock.mono += .375
        self.clock.wall = 100
        self.refused(Target(trace))
        self.assertEqual(trace.reason_code, "press_clock_regressed")
        self.assertFalse(trace.authorize())

    def test_bool_is_not_a_bound_timestamp(self):
        self.clock.wall = .75
        deadline = submit_trace.PressDeadline(1, None, None, 1, .5)
        target = Target(submit_trace.SubmitTrace(lambda: True, deadline, stopped=lambda: False))
        target._wager_deadline = True
        self.refused(target)
        self.assertEqual(target.submit_trace.reason_code, "press_deadline_missing")

    def test_deadline_must_match_the_fenced_slip(self):
        target = Target(self.trace())
        target._wager_deadline = 112
        self.refused(target)
        self.assertEqual(target.submit_trace.reason_code, "press_deadline_missing")

    def refused(self, target):
        with self.assertRaises(ElementClickInterceptedError):
            target._dispatch_click()
        self.assertEqual(target.sent, ["mouseMoved"])
        self.assertIn("cancel", target.commands)
        self.assertIsNone(target.submit_trace.press)
        self.assertFalse(any(e["kind"] == "submit_press" for e in target.submit_trace.events))

    def trace(self, proof=lambda: True, stopped=lambda: False, *, until=100.25, journal=99):
        deadline = submit_trace.PressDeadline(2, 101, 100.5, until, journal)
        return submit_trace.SubmitTrace(proof, deadline, stopped=stopped)

    def test_proof_and_last_guard_delays_consume_remaining_time(self):
        for stage in ("sql", "rpc", "stop"):
            for delay in (.25, .375):
                with self.subTest(stage=stage, delay=delay):
                    self.clock.wall, self.clock.mono = 100, 10

                    def wait(where):
                        if stage == where:
                            self.clock.mono += delay
                            if where != "rpc":
                                self.clock.wall += delay

                    def proof():
                        wait("sql")
                        return True

                    def stopped():
                        wait("stop")
                        return False

                    trace = self.trace(proof, stopped)
                    wait("rpc")
                    self.refused(Target(trace))
                    self.assertEqual(trace.reason_code, "press_deadline_expired")

    def test_journal_and_local_clock_high_water(self):
        for journal, wall, mono in ((100.01, 100, 10), (99, 99.99, 10), (99, 100, 9.99),
                                    (99, float("nan"), 10), (99, 100, float("inf"))):
            with self.subTest(journal=journal, wall=wall, mono=mono):
                self.clock.wall, self.clock.mono = 100, 10
                trace = self.trace(journal=journal)
                self.clock.wall, self.clock.mono = wall, mono
                self.refused(Target(trace))
                self.assertEqual(trace.reason_code, "press_clock_regressed")

    def test_forward_jump_shortens_monotonic_budget(self):
        trace = self.trace()
        self.clock.wall = 100.125
        self.assertTrue(trace.authorize())
        self.clock.mono += .125
        self.assertFalse(trace.before_press())
        self.assertEqual(trace.reason_code, "press_deadline_expired")

    def test_half_second_never_renewed(self):
        trace = self.trace(until=100.5)
        self.assertTrue(trace.authorize())
        self.clock.mono += .5
        self.assertFalse(trace.authorize())
        self.assertFalse(trace.before_press())

    def test_long_deadline_cannot_extend_half_second(self):
        trace = submit_trace.SubmitTrace(lambda: True, submit_trace.PressDeadline(1, None, None, 112, 99),
                                         stopped=lambda: False)
        self.assertTrue(trace.authorize())
        self.clock.mono += .5
        self.assertFalse(trace.before_press())

    def test_transient_monotonic_rollback_at_authorization(self):
        trace = self.trace()
        self.clock.monotonic = iter([9.99, 10, 10, 10, 10, 10, 10]).__next__
        self.assertFalse(trace.authorize() and trace.before_press())
        self.assertEqual(trace.reason_code, "press_clock_regressed")

    def test_stop_after_proof_and_missing_or_broken_stop_are_denials(self):
        def broken():
            raise RuntimeError

        for check in (None, lambda: None, lambda: 0, broken, lambda: authorized):
            with self.subTest(check=check):
                authorized = False

                def proof():
                    nonlocal authorized
                    authorized = True
                    return True

                trace = self.trace(proof, check)
                self.refused(Target(trace))
                self.assertEqual(trace.reason_code, "press_stopped")
                self.assertFalse(trace.before_press())

    def test_driver_reloads_guard_after_authorization(self):
        for new_guard in (None, lambda: False):
            with self.subTest(new_guard=new_guard):
                def proof():
                    target._driver._input_guard = new_guard
                    return True

                target = Target(self.trace(proof), lambda: True)
                self.refused(target)
                self.assertFalse(target.submit_trace.before_press())

    def test_one_press_after_equal_journal_and_fresh_stop(self):
        sequence = []
        trace = self.trace(lambda: sequence.append("proof") is None,
                           lambda: sequence.append("stop") is not None, journal=100)
        target = Target(trace, lambda: sequence.append("guard") is None)
        target._dispatch_click()
        self.assertEqual(sequence, ["guard", "proof", "guard", "stop"])
        self.assertEqual(target.sent, ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertEqual(trace.events, [dict(ms=0, kind="submit_press", at=100)])
        self.assertFalse(trace.before_press())
        self.assertFalse(trace.authorize())

    def test_press_transport_failure_is_uncertain_and_never_retried(self):
        target = Target(self.trace())

        def send(method, params):
            target.send(method, params)
            if params["type"] == "mousePressed":
                raise TimeoutError

        target._driver._send = send
        with self.assertRaisesRegex(BrowserDriverError, "delivery uncertain"):
            target._dispatch_click()
        self.assertIsNotNone(target.submit_trace.press)
        self.assertFalse(target.submit_trace.authorize())
        self.assertEqual(target.sent.count("mousePressed"), 1)


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.common = dict(plan_at=140, preparation_at=130, start1_at=120, start2_at=150,
                           publication_at=145, price_at=148, identity_at=149, journal_max_at=100)
        self.after = dict(ticket_storno_deadline_at=127, accepted_at=99, window_s=30,
                          storno_activated=True, reserve_s=2, confirmed2_at=100,
                          prior_storno_at=(125, 123))

    def test_first_press_uses_every_bound(self):
        for field in self.common.keys() - {"journal_max_at"}:
            with self.subTest(field=field):
                d = submit_trace.PressDeadline.first(**{**self.common, field: 102})
                self.assertEqual(asdict(d), dict(schema="press_deadline/v1", leg=1, d1_at=None,
                                                 d2_at=None, press_deadline_at=102, journal_max_at=100))

    def test_future_confirmation_cannot_extend_the_second_window(self):
        with patch.object(submit_trace, "time", Clock()):
            with self.assertRaisesRegex(ValueError, "press_clock_regressed"):
                submit_trace.PressDeadline.second(**self.common, **{**self.after, "confirmed2_at": 100.125})
            current = submit_trace.PressDeadline.second(**self.common, **self.after)
            self.assertEqual(current.d2_at, 115)

    def test_other_limits_shorten_both_presses_without_changing_protection(self):
        for build, args in ((submit_trace.PressDeadline.first, self.common),
                            (submit_trace.PressDeadline.second, {**self.common, **self.after})):
            with self.subTest(builder=build.__name__):
                deadline = build(**args, other_at=(108, 102, 110))
                self.assertEqual(deadline.press_deadline_at, 102)
                if deadline.leg == 2:
                    self.assertEqual((deadline.d1_at, deadline.d2_at), (120, 102))
                for bad in (None, [], (None,), (False,), (0,), (float("nan"),)):
                    with self.assertRaises(ValueError):
                        build(**args, other_at=bad)

    def test_earlier_first_start_and_nonrenewable_protection(self):
        for change, d1, d2 in (({}, 120, 115), ({"start1_at": 103}, 103, 101),
                               ({"start2_at": 101}, 120, 101), ({"prior_storno_at": (110, 107)}, 107, 105),
                               ({"plan_at": 108}, 108, 106), ({"preparation_at": 109}, 109, 107),
                               ({"window_s": 12}, 111, 109), ({"ticket_storno_deadline_at": 112}, 112, 110),
                               ({"price_at": 104}, 120, 104), ({"publication_at": 106}, 120, 106),
                               ({"identity_at": 113}, 120, 113)):
            with self.subTest(change=change):
                d = submit_trace.PressDeadline.second(**{**self.common, **self.after, **change})
                self.assertEqual((d.leg, d.d1_at, d.d2_at, d.press_deadline_at), (2, d1, d2, d2))

    def test_unknown_limits_inactive_or_stale_quote_never_authorize(self):
        fields = {**self.common, **self.after}
        for field in fields:
            with self.subTest(field=field), self.assertRaises(ValueError):
                submit_trace.PressDeadline.second(**{**fields, field: None})
        for change in (dict(storno_activated=1), dict(confirmed2_at=98), dict(reserve_s=0),
                       dict(reserve_s=True), dict(plan_at=float("inf")), dict(prior_storno_at=(None,))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                submit_trace.PressDeadline.second(**{**fields, **change})

    def test_malformed_contract_and_wrong_leg(self):
        d = submit_trace.PressDeadline.second(**self.common, **self.after)
        for change in (dict(schema="press_deadline/v2"), dict(leg=True), dict(leg=1), dict(d1_at=None),
                       dict(d2_at=120), dict(press_deadline_at=116), dict(journal_max_at=float("nan"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(d, **change)

    def test_exact_wire_contract_requires_explicit_version_and_expected_leg(self):
        d = submit_trace.PressDeadline.second(**self.common, **self.after)
        row = asdict(d)
        self.assertEqual(submit_trace.PressDeadline.from_wire(row, leg=2), d)
        for bad, leg in ((row, 1), (row, 2.0), ({**row, "extra": 0}, 2),
                         ({k: v for k, v in row.items() if k != "schema"}, 2), (112, 2)):
            with self.subTest(leg=leg), self.assertRaisesRegex(ValueError, "schema_invalid"):
                submit_trace.PressDeadline.from_wire(bad, leg=leg)


class RendererTests(unittest.TestCase):
    def test_slip_expires_in_renderer_even_if_wall_freezes_or_rewinds(self):
        # Execute the shipped closure with inert objects. No browser, timers or events.
        script = r"""
const fence = (""" + _FENCE_JS + r""");
const el = {isConnected:true, contains:n=>n===el, getAttributeNames:()=>[],
    getBoundingClientRect:()=>({left:0,top:0,width:8,height:8}),
    matches:()=>false, querySelector:()=>null, querySelectorAll:()=>[]};
globalThis.HTMLInputElement = class {};
globalThis.MutationObserver = class { observe(){} disconnect(){} takeRecords(){return []} };
globalThis.document = {elementFromPoint:()=>el};
globalThis.window = {addEventListener(){}, removeEventListener(){}};
globalThis.getComputedStyle = ()=>({visibility:'visible',opacity:'1'});
globalThis.setTimeout = ()=>1;
for (const [deadline, wall, mono, want, lag=0] of [[100.125,100000,124,true],
        [100.125,100000,124,false,1],
        [100.125,100000,125,false], [101,100000,500,false], [101,99999,1,false]]) {
    let w = 100000, m = 0;
    Date.now = ()=>w;
    globalThis.performance = {now:()=>m};
    const check = fence(el, [4,4,false]);
    if (!check({bindSlip:deadline}, el) || !check('arm')) throw Error('setup');
    w = wall; m = mono;
    el.querySelectorAll = ()=>{m+=lag; return []};
    if (check('check') !== want) throw Error('deadline');
    el.querySelectorAll = ()=>[];
    w = 100000; m = 0;
    if (!want && check('check')) throw Error('reopened');
}
"""
        result = subprocess.run(["node", "-e", script], timeout=10, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[:300])
