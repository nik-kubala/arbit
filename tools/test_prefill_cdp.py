"""Unit tests for tools/prefill_selectors.py and tools/prefill_cdp.py (R19).

Covers:
- 7-bookmaker selector registry parity with tools/prefill.js & AG-PHASEB-RO traps.
- Exact rational-cent R16 math cross-checked against static/execution.js vectors.
- Live stake-typing guard (unfavorable drift, worst_net_cents <= 0, caps).
- Stake & payout DOM readback verification (European comma, currency, mismatch).
- CDP OOPIF FrameBridge (single OOPIF, nested depth-2 iframe, same-origin child,
  0 frames -> iframe_not_found, 2 frames -> iframe_ambiguous, evil origin ->
  iframe_origin_mismatch, detach & reload recovery, zero URL/secret leaks).
"""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import unittest

import prefill_cdp
import prefill_selectors


REPO_ROOT = Path(__file__).resolve().parent.parent
PREFILL_JS = (REPO_ROOT / "tools" / "prefill.js").read_text(encoding="utf-8")
EXECUTION_JS = REPO_ROOT / "surebet" / "inspector" / "static" / "execution.js"


# ---------------------------------------------------------------------------
# Minimal Playwright/CDP test doubles (zero browser required)
# ---------------------------------------------------------------------------


class _FakeFrame:
    def __init__(self, url: str, parent=None, *, frame_id: str = "", detached: bool = False):
        self.url = url
        self.parent_frame = parent
        self._frame_id = frame_id
        self._detached = detached

    def is_detached(self) -> bool:
        return self._detached


class _FakeCDPSession:
    def __init__(self, handlers=None, *, name: str = "cdp"):
        self.name = name
        self.handlers = dict(handlers or {})
        self.calls: list[tuple[str, dict | None]] = []
        self.detached = False

    def send(self, method: str, params=None):
        self.calls.append((method, params))
        if self.detached:
            raise RuntimeError("Session closed")
        handler = self.handlers.get(method)
        if callable(handler):
            return handler(params or {})
        if isinstance(handler, Exception):
            raise handler
        if handler is not None:
            return handler
        raise RuntimeError(f"Unexpected CDP method {method} on {self.name}")

    def detach(self):
        self.detached = True


class _FakeContext:
    def __init__(self, page_cdp, frame_cdp_factory):
        self._page_cdp = page_cdp
        self._frame_cdp_factory = frame_cdp_factory
        self.cdp_requests: list[object] = []

    def new_cdp_session(self, target):
        self.cdp_requests.append(target)
        if isinstance(target, _FakePage):
            return self._page_cdp
        return self._frame_cdp_factory(target)


class _FakePage:
    def __init__(self, url: str, main_frame: _FakeFrame, frames: list[_FakeFrame], context: _FakeContext):
        self.url = url
        self.main_frame = main_frame
        self.frames = frames
        self.context = context


# ---------------------------------------------------------------------------
# 1. Selector registry tests
# ---------------------------------------------------------------------------


class PrefillSelectorsTests(unittest.TestCase):
    REQUIRED_KEYS = {
        "top_origins",
        "frame_origins",
        "offer_sel",
        "slip_container_sel",
        "slip_item_sel",
        "slip_count_sel",
        "empty_slip_sel",
        "stake_input_sel",
        "payout_sel",
        "submit_trap_sel",
        "login_markers",
        "verified_live",
    }

    def test_canonical_seven_books_and_schema(self):
        self.assertEqual(
            prefill_selectors.CANONICAL_BOOKMAKERS,
            ("FortunaSK", "NikeSK", "Tipos", "Synottip", "TipsportSK", "Stake", "MonacoBetSK"),
        )
        self.assertEqual(set(prefill_selectors.BOOKMAKER_SELECTORS), set(prefill_selectors.CANONICAL_BOOKMAKERS))
        for book in prefill_selectors.CANONICAL_BOOKMAKERS:
            entry = prefill_selectors.get_selectors(book)
            self.assertEqual(set(entry), self.REQUIRED_KEYS, book)
            self.assertTrue(entry["top_origins"], book)
            self.assertTrue(entry["stake_input_sel"], book)
            self.assertTrue(entry["payout_sel"], book)
            self.assertTrue(entry["submit_trap_sel"], book)

        # Returned copy must not mutate module state.
        copy_entry = prefill_selectors.get_selectors("FortunaSK")
        copy_entry["verified_live"] = False
        self.assertTrue(prefill_selectors.BOOKMAKER_SELECTORS["FortunaSK"]["verified_live"])

        with self.assertRaises(KeyError):
            prefill_selectors.get_selectors("UnknownBook")
        self.assertEqual(prefill_selectors.iframe_origins("UnknownBook"), ())
        self.assertFalse(prefill_selectors.is_iframe_bookmaker("UnknownBook"))
        self.assertIsNone(prefill_selectors.stake_input_selector("UnknownBook"))
        self.assertIsNone(prefill_selectors.payout_selector("UnknownBook"))
        self.assertEqual(prefill_selectors.submit_trap_selectors("UnknownBook"), ())

    def test_six_existing_books_match_prefill_js_verbatim(self):
        # Verify core slip, stake-input, and submit-trap selectors exist verbatim in tools/prefill.js.
        for book in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "TipsportSK", "Stake"):
            sel = prefill_selectors.get_selectors(book)
            self.assertFalse(prefill_selectors.is_iframe_bookmaker(book))
            self.assertTrue(sel["verified_live"])
            self.assertIn(sel["slip_item_sel"], PREFILL_JS, book)
            self.assertIn(sel["stake_input_sel"], PREFILL_JS, book)
            for trap in sel["submit_trap_sel"]:
                self.assertIn(trap, PREFILL_JS, (book, trap))

    def test_monacobet_iframe_and_conservative_submit_traps(self):
        mb = prefill_selectors.get_selectors("MonacoBetSK")
        self.assertTrue(prefill_selectors.is_iframe_bookmaker("MonacoBetSK"))
        self.assertEqual(prefill_selectors.iframe_origins("MonacoBetSK"), ("https://ibet-monaco.dualsoft.bet",))
        self.assertEqual(mb["top_origins"], ("https://kurzy.monacobet.sk",))
        self.assertFalse(mb["verified_live"])
        self.assertEqual(mb["offer_sel"], "[data-ds-event-id] button[data-ds-market-id][data-ds-selection-id]")
        self.assertEqual(mb["slip_container_sel"], "[data-ds-betslip]")
        self.assertEqual(mb["slip_item_sel"], "[data-ds-betslip-item]")
        self.assertEqual(mb["empty_slip_sel"], "[data-ds-betslip-empty]")
        self.assertEqual(prefill_selectors.stake_input_selector("MonacoBetSK"), "[data-ds-betslip] input[data-ds-stake-input]")
        self.assertEqual(prefill_selectors.payout_selector("MonacoBetSK"), "[data-ds-betslip] [data-ds-potential-payout]")

        # AG-PHASEB-RO (#18) conservative submit traps must all be present.
        traps = prefill_selectors.submit_trap_selectors("MonacoBetSK")
        for expected in (
            "[data-ds-betslip-submit]",
            '[data-dualsoft-role="betslip-submit"]',
            ".betslip-submit",
            '[data-action="place-bet"]',
            'button[type="submit"]',
            'form [type="submit"]',
        ):
            self.assertIn(expected, traps)
        all_traps = prefill_selectors.submit_trap_selectors()
        self.assertEqual(len(all_traps), len(set(all_traps)))
        self.assertIn('[data-test="betslip-submit"]', all_traps)
        self.assertIn("[data-ds-betslip-submit]", all_traps)


# ---------------------------------------------------------------------------
# 2. Exact R16 math & readback tests
# ---------------------------------------------------------------------------


class PrefillR16MathTests(unittest.TestCase):
    POLICY = {
        "leg_limit": 15,
        "daily_limit": 4,
        "daily_cap": 0,
        "start": "08:00",
        "end": "22:00",
        "spacing": 0,
        "two_only": True,
        "stake": 25,
    }

    def test_to_rat_exact_and_rejects_bad(self):
        self.assertEqual(prefill_cdp.to_rat(2.1), Fraction(21, 10))
        self.assertEqual(prefill_cdp.to_rat("2,10"), Fraction(21, 10))
        self.assertEqual(prefill_cdp.to_rat("1e-7"), Fraction(1, 10_000_000))
        self.assertEqual(prefill_cdp.to_rat(Decimal("1.999999995")), Fraction(1999999995, 1_000_000_000))
        self.assertEqual(prefill_cdp.to_rat(Fraction(3, 2)), Fraction(3, 2))
        for bad in (None, True, False, "", "   ", "abc", "12 34", "1.2.3", "1,2.3", float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    prefill_cdp.to_rat(bad)

    def test_caps_whole_matches_execution_js_vectors(self):
        self.assertEqual(prefill_cdp.caps_whole(self.POLICY), {"leg_cap_eur": 15, "total_cap_eur": 25})
        self.assertEqual(prefill_cdp.caps_whole({**self.POLICY, "leg_limit": 4.13})["leg_cap_eur"], 4)
        self.assertEqual(prefill_cdp.caps_whole({**self.POLICY, "stake": 4.99})["total_cap_eur"], 4)
        self.assertEqual(prefill_cdp.caps_whole({**self.POLICY, "daily_cap": 20})["total_cap_eur"], 20)
        self.assertEqual(prefill_cdp.caps_whole({}), {"leg_cap_eur": None, "total_cap_eur": None})
        self.assertEqual(prefill_cdp.caps_whole({**self.POLICY, "leg_limit": 1e-7})["leg_cap_eur"], 0)
        self.assertEqual(
            prefill_cdp.caps_whole({"leg_limit": "4,13", "stake": "25,00"}),
            {"leg_cap_eur": 4, "total_cap_eur": 25},
        )
        # Fallback to total_stake when stake key is omitted.
        self.assertEqual(prefill_cdp.caps_whole({"total_stake": 50, "leg_limit": 12}), {"leg_cap_eur": 12, "total_cap_eur": 50})

    def test_scenario_nets_and_worst_net_exact_floor(self):
        self.assertEqual(prefill_cdp.worst_net_cents(10, 2.0, 10, 2.0), 0)
        # Mirror execution.node-test.mjs BigInt boundary vectors (zero float epsilon!):
        self.assertEqual(prefill_cdp.worst_net_cents(1, 2.009999995, 1, 2.009999995), 0)
        self.assertEqual(prefill_cdp.worst_net_cents(1, 1.999999995, 1, 2.0), -1)
        # Cent-level mirror of execution.node-test.mjs bestCounterpart(413, 2.0, 1.9, POLICY)
        self.assertEqual(prefill_cdp.best_counterpart(413, 2.0, 1.9, self.POLICY), (4, -53))
        self.assertEqual(prefill_cdp.best_counterpart(100, 3.01, 2.009999995, self.POLICY), (2, 1))
        self.assertEqual(prefill_cdp.best_counterpart(1000, 3.0, 1.5, self.POLICY)[0], 15)
        self.assertEqual(prefill_cdp.best_counterpart(2400, 2.0, 2.0, self.POLICY)[0], 1)
        self.assertEqual(prefill_cdp.best_counterpart(0, 2.0, 2.0, self.POLICY), (0, None))
        self.assertEqual(prefill_cdp.fit_suggested(0, 15, [2.0, 2.0], self.POLICY), (15, 10))
        self.assertEqual(prefill_cdp.fit_suggested(0, 4.9, [2.1, 2.1], self.POLICY), (4, 4))

        with self.assertRaises(ValueError):
            prefill_cdp.worst_net_cents(10.5, 2.1, 10, 2.1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            prefill_cdp.worst_net_cents(True, 2.1, 10, 2.1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            prefill_cdp.worst_net_cents(10, 1.0, 10, 2.1)

    def test_cross_check_direct_parity_with_execution_js_via_node(self):
        node = shutil.which("node")
        if not node or not EXECUTION_JS.is_file():
            self.skipTest("node or execution.js unavailable")
        cases = [
            (10, 2.10, 10, 2.10),
            (12, 2.05, 11, 2.25),
            (1, 2.009999995, 1, 2.009999995),
            (1, 1.999999995, 1, 2.0),
            (15, 1.85, 10, 2.65),
            (7, 3.17, 13, 1.71),
        ]
        script = (
            "const fs = require('fs');"
            f"new Function(fs.readFileSync({json.dumps(str(EXECUTION_JS))}, 'utf8'))();"
            "const {calc} = globalThis.SurebetExecution;"
            "const cap = calc.capsWhole({leg_limit: 15, stake: 25});"
            f"const cases = {json.dumps(cases)};"
            "const out = cases.map(([s1, p1, s2, p2]) => ({"
            "  nets: calc.scenarioNets(s1*100, p1, s2*100, p2),"
            "  worst: calc.worstNetCents(s1*100, p1, s2*100, p2),"
            "  bc: calc.bestCounterpart(s1*100, p1, p2, cap),"
            "  fit: calc.fitSuggested(0, s1, [p1, p2], cap),"
            "}));"
            "process.stdout.write(JSON.stringify(out));"
        )
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=10)
        js_rows = json.loads(proc.stdout)
        policy = {"leg_limit": 15, "stake": 25}
        for (s1, p1, s2, p2), js in zip(cases, js_rows):
            self.assertEqual(list(prefill_cdp.scenario_nets_cents(s1, p1, s2, p2)), js["nets"])
            self.assertEqual(prefill_cdp.worst_net_cents(s1, p1, s2, p2), js["worst"])
            bc_e, bc_w = prefill_cdp.best_counterpart(s1 * 100, p1, p2, policy)
            self.assertEqual({"stakeEuros": bc_e, "worstNetCents": bc_w}, js["bc"])
            f0, f1 = prefill_cdp.fit_suggested(0, s1, [p1, p2], policy)
            self.assertEqual([f0 * 100, f1 * 100], js["fit"])

    def test_compute_whole_euro_stakes_caps_and_rounding(self):
        # Symmetric 2.10 / 2.10 with leg_limit=12 caps cleanly to 12 / 12.
        res = prefill_cdp.compute_whole_euro_stakes(
            [2.10, 2.10],
            0,
            {"leg_limit": 12, "stake": 50},
            allocation={"valid": True, "legs": [{"stake": 25.0}, {"stake": 25.0}]},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["local_stake_eur"], 12)
        self.assertEqual(res["other_stake_eur"], 12)
        self.assertEqual(res["worst_net_cents"], 120)

        # Asymmetric 2.10 / 2.00 with leg_limit=12 avoids artificial 12/12 zero-profit clamp -> 11/12 (+10c).
        asym = prefill_cdp.compute_whole_euro_stakes(
            [2.10, 2.00],
            1,
            {"leg_limit": 12, "stake": 50},
            allocation={"valid": True, "legs": [{"stake": 24.4}, {"stake": 25.6}]},
        )
        self.assertTrue(asym["ok"])
        self.assertEqual(asym["local_stake_eur"], 12)
        self.assertEqual(asym["other_stake_eur"], 11)
        self.assertEqual(asym["worst_net_cents"], 10)

        # Without allocation: derives from policy budget + daily_cap.
        no_alloc = prefill_cdp.compute_whole_euro_stakes(
            [2.10, 2.10], 0, {"stake": 50, "daily_cap": 20, "leg_limit": 15}
        )
        self.assertTrue(no_alloc["ok"])
        self.assertEqual(no_alloc["local_stake_eur"] + no_alloc["other_stake_eur"], 20)
        self.assertGreater(no_alloc["worst_net_cents"], 0)

        # Non-arb (2.00 / 2.00) must fail closed as unprofitable.
        flat = prefill_cdp.compute_whole_euro_stakes([2.00, 2.00], 0, {"stake": 20, "leg_limit": 15})
        self.assertFalse(flat["ok"])
        self.assertEqual(flat["reason"], "unprofitable")

        # Invalid allocation or missing budget fails closed.
        self.assertEqual(
            prefill_cdp.compute_whole_euro_stakes([2.1, 2.1], 0, {})["reason"],
            "missing_stake_budget",
        )
        self.assertEqual(
            prefill_cdp.compute_whole_euro_stakes([2.1, 2.1], 0, {"stake": 20}, {"valid": False})["reason"],
            "invalid_allocation",
        )

    def test_evaluate_live_stake_guard_drift_and_caps(self):
        policy = {"leg_limit": 12, "stake": 25}
        # Exact odds, profitable -> OK.
        ok = prefill_cdp.evaluate_live_stake_guard(12, 2.10, 2.10, 12, 2.10, policy)
        self.assertTrue(ok["ok"])
        self.assertIsNone(ok["reason"])
        self.assertEqual(ok["worst_net_cents"], 120)
        self.assertEqual(ok["expected_payout_cents"], 2520)
        self.assertFalse(ok["unprofitable"])

        # Favorable drift (2.10 -> 2.15) -> OK.
        fav = prefill_cdp.evaluate_live_stake_guard(12, 2.10, 2.15, 12, 2.10, policy)
        self.assertTrue(fav["ok"])
        self.assertEqual(fav["expected_payout_cents"], 2580)

        # Unfavorable drift (2.10 -> 2.05) MUST abort even while worst_net_cents > 0!
        unf = prefill_cdp.evaluate_live_stake_guard(12, 2.10, 2.05, 12, 2.10, policy)
        self.assertFalse(unf["ok"])
        self.assertEqual(unf["reason"], "aborted_odds_drift")
        self.assertEqual(unf["worst_net_cents"], 60)
        self.assertFalse(unf["unprofitable"])

        # Unfavorable drift making worst_net_cents <= 0 -> abort + unprofitable=True.
        neg = prefill_cdp.evaluate_live_stake_guard(12, 2.10, 1.95, 12, 2.10, policy)
        self.assertFalse(neg["ok"])
        self.assertEqual(neg["reason"], "aborted_odds_drift")
        self.assertLessEqual(neg["worst_net_cents"], 0)
        self.assertTrue(neg["unprofitable"])

        # Exact break-even (worst_net_cents == 0) -> abort + unprofitable=True.
        zero = prefill_cdp.evaluate_live_stake_guard(10, 2.00, 2.00, 10, 2.00, policy)
        self.assertFalse(zero["ok"])
        self.assertEqual(zero["reason"], "aborted_odds_drift")
        self.assertEqual(zero["worst_net_cents"], 0)
        self.assertTrue(zero["unprofitable"])

        # Exceeding leg_cap or total_cap aborts.
        over_leg = prefill_cdp.evaluate_live_stake_guard(13, 2.10, 2.10, 12, 2.10, policy)
        self.assertFalse(over_leg["ok"])
        self.assertEqual(over_leg["reason"], "exceeds_leg_cap")

        over_tot = prefill_cdp.evaluate_live_stake_guard(13, 2.10, 2.10, 13, 2.10, {"leg_limit": 20, "stake": 25})
        self.assertFalse(over_tot["ok"])
        self.assertEqual(over_tot["reason"], "exceeds_total_cap")

        # Non-int / bool / zero stakes fail closed.
        for bad_stake in (0, -5, 12.0, True, "12"):
            r = prefill_cdp.evaluate_live_stake_guard(bad_stake, 2.1, 2.1, 12, 2.1, policy)  # type: ignore[arg-type]
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "invalid_stake")

    def test_verify_stake_readback_formatting_and_payout(self):
        # European comma + currency symbol + matching payout within tolerance.
        for raw_stake in ("12", "12.00", "12,00", "12,00 €", "12.00 EUR", "€ 12,00", 12, 12.0):
            with self.subTest(raw_stake=raw_stake):
                r = prefill_cdp.verify_stake_readback(12, raw_stake, 2.10, "25,20 €")
                self.assertTrue(r["ok"])
                self.assertIsNone(r["reason"])
                self.assertEqual(r["readback_stake_eur"], 12.0)
                self.assertEqual(r["readback_stake_cents"], 1200)
                self.assertEqual(r["payout_readback"], 25.2)
                self.assertTrue(r["payout_verified"])

        # Thousands grouping + labeled payout text.
        big = prefill_cdp.verify_stake_readback(1200, "1 200,00 €", 2.05, "Možná výhra: 2 460,01 €")
        self.assertTrue(big["ok"])
        self.assertTrue(big["payout_verified"])
        self.assertEqual(big["payout_readback"], 2460.01)

        # Missing payout -> ok=True, payout_verified=False.
        no_pay = prefill_cdp.verify_stake_readback(12, "12", 2.10, None)
        self.assertTrue(no_pay["ok"])
        self.assertIsNone(no_pay["payout_readback"])
        self.assertFalse(no_pay["payout_verified"])

        # Bookmaker rewrote/capped stake -> readback_mismatch.
        capped = prefill_cdp.verify_stake_readback(12, "10,00 €", 2.10, "21,00 €")
        self.assertFalse(capped["ok"])
        self.assertEqual(capped["reason"], "readback_mismatch")
        self.assertEqual(capped["readback_stake_eur"], 10.0)
        self.assertEqual(capped["readback_stake_cents"], 1000)

        # Sub-cent mismatch ("12.005") must NOT silently floor to 12.00!
        subcent = prefill_cdp.verify_stake_readback(12, "12.005", 2.10)
        self.assertFalse(subcent["ok"])
        self.assertEqual(subcent["reason"], "readback_mismatch")

        # Unparseable / ambiguous / negative stake strings fail closed.
        for bad in ("", None, "abc", "-12", "12 34", "12.34.56", True):
            r = prefill_cdp.verify_stake_readback(12, bad, 2.10)
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "readback_unparseable")

        # Payout mismatch beyond tolerance fails closed.
        bad_pay = prefill_cdp.verify_stake_readback(12, "12,00 €", 2.10, "20,00 €", payout_tolerance_cents=2)
        self.assertFalse(bad_pay["ok"])
        self.assertEqual(bad_pay["reason"], "payout_mismatch")
        self.assertEqual(bad_pay["payout_readback"], 20.0)
        self.assertFalse(bad_pay["payout_verified"])


# ---------------------------------------------------------------------------
# 3. FrameBridge CDP OOPIF tests
# ---------------------------------------------------------------------------


class FrameBridgeTests(unittest.TestCase):
    def _make_single_oopif_page(self, child_url="https://ibet-monaco.dualsoft.bet/match/513778331?token=secret"):
        top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP-1")
        child = _FakeFrame(child_url, parent=top, frame_id="OOPIF-1")
        top_cdp = _FakeCDPSession(
            {
                "Target.setAutoAttach": {},
                "Target.getTargets": {
                    "targetInfos": [{"targetId": "OOPIF-1", "type": "iframe", "url": child_url}]
                },
                "Page.getFrameTree": {
                    "frameTree": {
                        "frame": {"id": "TOP-1", "url": top.url, "securityOrigin": "https://kurzy.monacobet.sk"},
                        "childFrames": [
                            {
                                "frame": {
                                    "id": "OOPIF-1",
                                    "parentId": "TOP-1",
                                    "url": child_url,
                                    "securityOrigin": "https://ibet-monaco.dualsoft.bet",
                                }
                            }
                        ],
                    }
                },
            },
            name="top-cdp",
        )
        frame_cdp = _FakeCDPSession(
            {
                "Page.getFrameTree": {
                    "frameTree": {
                        "frame": {
                            "id": "OOPIF-REAL-1",
                            "url": child_url,
                            "securityOrigin": "https://ibet-monaco.dualsoft.bet",
                        }
                    }
                },
                "Page.createIsolatedWorld": {"executionContextId": 77},
                "Runtime.evaluate": lambda p: {
                    "result": (
                        {"value": {"ok": True, "ctx": p["contextId"]}}
                        if p.get("returnByValue", True)
                        else {"objectId": "fn-obj-1"}
                    )
                },
                "Runtime.callFunctionOn": lambda p: {
                    "result": {"value": {"called": p["objectId"], "argc": len(p.get("arguments") or ())}}
                },
            },
            name="oopif-cdp",
        )
        ctx = _FakeContext(top_cdp, lambda f: frame_cdp)
        page = _FakePage(top.url, top, [top, child], ctx)
        return page, top_cdp, frame_cdp, top, child

    def test_single_oopif_discovery_world_eval_and_sanitized_info(self):
        page, top_cdp, frame_cdp, _top, child = self._make_single_oopif_page()
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        target = bridge.discover()
        self.assertIs(target.frame, child)
        self.assertEqual(target.origin, "https://ibet-monaco.dualsoft.bet")
        self.assertTrue(target.is_oopif)
        self.assertEqual(target.depth, 1)

        # Verify Target.setAutoAttach flatten=True and Page.getFrameTree were sent on top_cdp.
        methods = [m for m, _ in top_cdp.calls]
        self.assertIn("Target.setAutoAttach", methods)
        attach_params = dict(top_cdp.calls)["Target.setAutoAttach"]
        self.assertEqual(
            attach_params,
            {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
        )
        self.assertIn("Target.getTargets", methods)
        self.assertIn("Page.getFrameTree", methods)

        # ensure_world attaches OOPIF session and resolves authoritative frameId.
        cdp_used, ctx_id, verified_target = bridge.ensure_world()
        self.assertIs(cdp_used, frame_cdp)
        self.assertEqual(ctx_id, 77)
        self.assertEqual(verified_target.frame_id, "OOPIF-REAL-1")

        # evaluate & call_function execute in the OOPIF isolated world.
        self.assertEqual(bridge.evaluate("1+1"), {"ok": True, "ctx": 77})
        fn_obj = bridge.evaluate("() => {}", return_by_value=False)
        self.assertEqual(fn_obj["objectId"], "fn-obj-1")
        self.assertEqual(
            bridge.call_function("fn-obj-1", [{"value": {"bookmaker": "MonacoBetSK"}}]),
            {"called": "fn-obj-1", "argc": 1},
        )

        # target_info must be origin-only (never leak /match/513778331?token=secret!).
        info = bridge.target_info()
        self.assertEqual(info, {"origin": "https://ibet-monaco.dualsoft.bet", "attached": True})
        self.assertNotIn("secret", json.dumps(info))
        self.assertNotIn("513778331", json.dumps(info))

        bridge.close()
        self.assertTrue(frame_cdp.detached)
        self.assertTrue(top_cdp.detached)
        self.assertEqual(bridge.target_info(), {"origin": None, "attached": False})

    def test_nested_depth2_iframe_even_when_hidden_from_top_frametree(self):
        top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP")
        wrapper = _FakeFrame("https://wrapper.monacobet.sk/host", parent=top, frame_id="WRAP")
        inner = _FakeFrame("https://ibet-monaco.dualsoft.bet:443/offer", parent=wrapper, frame_id="")

        # Top Page.getFrameTree stops at cross-origin wrapper (real Chromium OOPIF behavior).
        top_cdp = _FakeCDPSession(
            {
                "Target.setAutoAttach": {},
                "Target.getTargets": {
                    "targetInfos": [
                        {"targetId": "WRAP", "type": "iframe", "url": wrapper.url},
                        {"targetId": "INNER-T", "type": "iframe", "url": inner.url},
                    ]
                },
                "Page.getFrameTree": {
                    "frameTree": {
                        "frame": {"id": "TOP", "url": top.url},
                        "childFrames": [{"frame": {"id": "WRAP", "parentId": "TOP", "url": wrapper.url}}],
                    }
                },
            }
        )
        inner_cdp = _FakeCDPSession(
            {
                "Page.getFrameTree": {
                    "frameTree": {"frame": {"id": "INNER-CDP-ID", "url": inner.url}}
                },
                "Page.createIsolatedWorld": {"executionContextId": 99},
                "Runtime.evaluate": {"result": {"value": "nested-ok"}},
            }
        )
        ctx = _FakeContext(top_cdp, lambda f: inner_cdp)
        page = _FakePage(top.url, top, [top, wrapper, inner], ctx)
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        target = bridge.discover()
        self.assertEqual(target.depth, 2)
        self.assertTrue(target.is_oopif)
        self.assertEqual(target.origin, "https://ibet-monaco.dualsoft.bet")

        _, ctx_id, verified = bridge.ensure_world()
        self.assertEqual(ctx_id, 99)
        self.assertEqual(verified.frame_id, "INNER-CDP-ID")
        self.assertEqual(bridge.evaluate("x"), "nested-ok")
        bridge.close()

    def test_same_origin_child_reuses_top_cdp(self):
        top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP")
        child = _FakeFrame("https://kurzy.monacobet.sk/inner", parent=top, frame_id="CHILD-1")
        top_cdp = _FakeCDPSession(
            {
                "Target.setAutoAttach": {},
                "Target.getTargets": {"targetInfos": []},
                "Page.getFrameTree": {
                    "frameTree": {
                        "frame": {"id": "TOP", "url": top.url},
                        "childFrames": [{"frame": {"id": "CHILD-1", "parentId": "TOP", "url": child.url}}],
                    }
                },
                "Page.createIsolatedWorld": {"executionContextId": 55},
                "Runtime.evaluate": {"result": {"value": "same-origin-ok"}},
            }
        )
        ctx = _FakeContext(top_cdp, lambda f: (_ for _ in ()).throw(AssertionError("should not attach child cdp")))
        page = _FakePage(top.url, top, [top, child], ctx)
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK", allowed_origins=("https://kurzy.monacobet.sk",))

        cdp_used, ctx_id, target = bridge.ensure_world(top_cdp=top_cdp)
        self.assertIs(cdp_used, top_cdp)
        self.assertFalse(target.is_oopif)
        self.assertEqual(ctx_id, 55)
        self.assertEqual(bridge.evaluate("1", top_cdp=top_cdp), "same-origin-ok")
        bridge.close()
        # Caller-owned top_cdp must NOT be detached by bridge.close().
        self.assertFalse(top_cdp.detached)

    def test_zero_frames_raises_iframe_not_found(self):
        top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP")
        blank = _FakeFrame("about:blank", parent=top, frame_id="B1")
        top_cdp = _FakeCDPSession(
            {
                "Target.setAutoAttach": {},
                "Target.getTargets": {"targetInfos": []},
                "Page.getFrameTree": {"frameTree": {"frame": {"id": "TOP", "url": top.url}}},
            }
        )
        ctx = _FakeContext(top_cdp, lambda f: None)
        page = _FakePage(top.url, top, [top, blank], ctx)
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        with self.assertRaises(prefill_cdp.IframeTargetError) as cm:
            bridge.discover()
        self.assertEqual(cm.exception.reason, "iframe_not_found")
        bridge.close()

    def test_duplicate_allowlisted_frames_raises_iframe_ambiguous(self):
        top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP")
        c1 = _FakeFrame("https://ibet-monaco.dualsoft.bet/a", parent=top, frame_id="F1")
        c2 = _FakeFrame("https://ibet-monaco.dualsoft.bet/b", parent=top, frame_id="F2")
        top_cdp = _FakeCDPSession(
            {
                "Target.setAutoAttach": {},
                "Target.getTargets": {"targetInfos": []},
                "Page.getFrameTree": {
                    "frameTree": {
                        "frame": {"id": "TOP", "url": top.url},
                        "childFrames": [
                            {"frame": {"id": "F1", "url": c1.url}},
                            {"frame": {"id": "F2", "url": c2.url}},
                        ],
                    }
                },
            }
        )
        ctx = _FakeContext(top_cdp, lambda f: None)
        page = _FakePage(top.url, top, [top, c1, c2], ctx)
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        with self.assertRaises(prefill_cdp.IframeTargetError) as cm:
            bridge.discover()
        self.assertEqual(cm.exception.reason, "iframe_ambiguous")
        bridge.close()

    def test_evil_and_spoofed_origins_raise_origin_mismatch(self):
        bad_urls = (
            "https://evil.dualsoft.invalid/offer",
            "https://ibet-monaco.dualsoft.bet.evil.com/offer",
            "http://ibet-monaco.dualsoft.bet/offer",
            "https://ibet-monaco.dualsoft.bet:8443/offer",
            "https://user:pass@ibet-monaco.dualsoft.bet/offer",
        )
        for bad_url in bad_urls:
            with self.subTest(bad_url=bad_url):
                top = _FakeFrame("https://kurzy.monacobet.sk/kurzy", parent=None, frame_id="TOP")
                evil = _FakeFrame(bad_url, parent=top, frame_id="EVIL")
                top_cdp = _FakeCDPSession(
                    {
                        "Target.setAutoAttach": {},
                        "Target.getTargets": {"targetInfos": []},
                        "Page.getFrameTree": {
                            "frameTree": {
                                "frame": {"id": "TOP", "url": top.url},
                                "childFrames": [{"frame": {"id": "EVIL", "url": bad_url}}],
                            }
                        },
                    }
                )
                ctx = _FakeContext(top_cdp, lambda f: None)
                page = _FakePage(top.url, top, [top, evil], ctx)
                bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")
                with self.assertRaises(prefill_cdp.IframeTargetError) as cm:
                    bridge.discover()
                expected = "iframe_not_found" if "user:pass@" in bad_url else "iframe_origin_mismatch"
                self.assertEqual(cm.exception.reason, expected)
                bridge.close()

    def test_harmless_third_party_plus_one_valid_iframe_succeeds(self):
        page, _top_cdp, _frame_cdp, top, child = self._make_single_oopif_page()
        consent = _FakeFrame("https://consent.cookiebot.com/banner", parent=top, frame_id="CONSENT")
        orphan = _FakeFrame("https://ibet-monaco.dualsoft.bet/popup", parent=None, frame_id="ORPHAN")
        page.frames = [top, consent, child, orphan]
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        target = bridge.discover()
        self.assertIs(target.frame, child)
        bridge.close()

    def test_detach_and_reload_recovery_and_inplace_origin_drift(self):
        page, top_cdp, frame_cdp_1, top, child_1 = self._make_single_oopif_page()
        child_2 = _FakeFrame("https://ibet-monaco.dualsoft.bet/match/513778331", parent=top, frame_id="OOPIF-2")
        frame_cdp_2 = _FakeCDPSession(
            {
                "Page.getFrameTree": {
                    "frameTree": {"frame": {"id": "OOPIF-REAL-2", "url": child_2.url}}
                },
                "Page.createIsolatedWorld": {"executionContextId": 88},
                "Runtime.evaluate": {"result": {"value": "recovered-ok"}},
            },
            name="oopif-cdp-2",
        )
        sessions = {child_1: frame_cdp_1, child_2: frame_cdp_2}
        page.context = _FakeContext(top_cdp, lambda f: sessions[f])
        bridge = prefill_cdp.FrameBridge(page, "MonacoBetSK")

        # Initial attach succeeds.
        self.assertEqual(bridge.evaluate("1"), {"ok": True, "ctx": 77})

        # Permanent detach -> iframe_detached.
        child_1._detached = True
        self.assertFalse(bridge.target_info()["attached"])
        with self.assertRaises(prefill_cdp.IframeTargetError) as cm:
            bridge.evaluate("1")
        self.assertEqual(cm.exception.reason, "iframe_detached")
        self.assertTrue(frame_cdp_1.detached)

        # Replacement iframe mounts (reload) -> bridge recovers cleanly!
        page.frames = [top, child_2]
        self.assertEqual(bridge.evaluate("1"), "recovered-ok")
        self.assertEqual(bridge.target_info(), {"origin": "https://ibet-monaco.dualsoft.bet", "attached": True})

        # In-place navigation of attached iframe to an evil origin -> fails closed!
        child_2.url = "https://evil.example/hijack"
        with self.assertRaises(prefill_cdp.IframeTargetError) as cm2:
            bridge.evaluate("1")
        self.assertEqual(cm2.exception.reason, "iframe_origin_mismatch")
        self.assertTrue(frame_cdp_2.detached)
        bridge.close()


if __name__ == "__main__":
    unittest.main()
