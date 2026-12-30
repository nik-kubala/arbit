"""Offline tests for current.snapshot -- projected Scanner input only, no I/O."""
import copy
import unittest
from datetime import datetime, timedelta, timezone

from .current import snapshot

T = 1_800_000_000.0  # fixed clock; updated = T-5 unless overridden


def leg(updated=T - 5, price=2.0, expires=T + 300, fixture="fx1", market="m1", selection="s1"):
    return {"bookmaker": "TipsportSK", "outcome": "home", "price": price, "stake": 10.0,
            "link": "https://example.invalid/x", "updated": updated, "slip": {"secret": 1},
            "source": "tipsport", "fixture": fixture, "market_id": market,
            "selection_id": selection, "trace": f"tipsport|{market}|{selection}",
            "expires": expires}


def row(profit=5.0, legs=None, **kw):
    r = {"key": "k1", "profit": profit, "sport": "football", "league": "L", "live": False,
         "score": None, "clock": None, "home": "A", "away": "B",
         "start": (datetime.fromtimestamp(T, timezone.utc) + timedelta(hours=2)).isoformat(),
         "market": "1X2", "total_stake": 20.0, "klass": "confirmed", "reasons": [],
         "settlement": "verified", "risks": [], "basis": "market_outcomes", "assumptions": [],
         "canonical_id": None, "identity_verified": True, "identity_valid_until": T + 3600,
         "first_seen": T - 100,
         "legs": legs if legs is not None else [leg(), leg(price=2.1, fixture="fx2", market="m2", selection="s2")]}
    r.update(kw)
    return r


def data(rows=None, updated=T - 5, count=None):
    rows = [row()] if rows is None else rows
    return {"updated": updated, "surebets_count": len(rows) if count is None else count, "surebets": rows}


class CurrentSnapshot(unittest.TestCase):
    def test_available_preserves_native_and_strips_flags(self):
        out = snapshot(data(), T)
        self.assertEqual(out["state"], "available")
        self.assertEqual(out["reason"], "ok")
        self.assertEqual(out["source"], "scanner.prematch")
        self.assertEqual(out["as_of"], T - 5)
        self.assertEqual(out["expires_at"], T + 25)  # envelope: updated+30, not earliest leg deadline
        opp = out["opportunities"][0]
        self.assertEqual(opp["expires_at"], T + 25)
        self.assertIs(opp["identity_verified"], True)  # preserved verbatim, strict gate
        self.assertEqual(opp["identity_valid_until"], T + 3600)
        self.assertEqual(opp["legs"][0]["fixture"], "fx1")
        self.assertEqual(opp["legs"][0]["trace"], "tipsport|m1|s1")
        self.assertEqual(opp["legs"][0]["price"], 2.0)
        self.assertNotIn("slip", opp["legs"][0])
        self.assertEqual(opp["first_seen"], T - 100)  # first_seen is not detection

    def test_two_rows_envelope_independent_row_deadlines(self):
        early = row(key="early")
        late = row(key="late")
        late["legs"] = [leg(updated=T - 1, expires=T + 900),
                        leg(updated=T - 1, price=2.1, fixture="fx2", market="m2", selection="s2", expires=T + 900)]
        out = snapshot(data([early, late], updated=T - 5), T)
        self.assertEqual(out["state"], "available")
        self.assertEqual(out["expires_at"], T + 25)  # updated+30, never min(row deadlines)
        by_key = {o["key"]: o for o in out["opportunities"]}
        self.assertEqual(by_key["early"]["expires_at"], T + 25)   # own leg.updated+30
        self.assertEqual(by_key["late"]["expires_at"], T + 25)    # capped by envelope (ledger gate)

    def test_payout_basis_engine_proof_only(self):
        legs = [leg(), leg(price=2.1, fixture="fx2", market="m2", selection="s2")]
        legs[0]["outcome"], legs[1]["outcome"] = "home", "away"
        proven = row(sport="tennis", canonical_market="h2h", market="Víťaz zápasu", legs=legs)
        out = snapshot(data([proven]), T)
        self.assertEqual(out["opportunities"][0]["payout_basis"], "market_outcomes")
        unproven = row(sport="tennis", market="Víťaz zápasu", legs=legs)  # display label alone never proves
        out2 = snapshot(data([unproven]), T)
        self.assertIsNone(out2["opportunities"][0]["payout_basis"])

    def test_empty_only_for_valid_zero_count(self):
        out = snapshot({"updated": T - 5, "surebets_count": 0, "surebets": []}, T)
        self.assertEqual((out["state"], out["reason"], out["opportunities"]), ("empty", "no_opportunities", []))
        self.assertEqual(out["expires_at"], T + 25)

    def test_stale_state_is_unavailable_not_empty(self):
        out = snapshot(data(updated=T - 31), T)
        self.assertEqual(out["state"], "unavailable")
        self.assertEqual(out["reason"], "stale_state")

    def test_count_mismatch_fails_closed(self):
        self.assertEqual(snapshot(data(count=2), T)["reason"], "count_mismatch")
        self.assertEqual(snapshot(data(count=0), T)["state"], "unavailable")

    def test_truncated_snapshot_fails_closed_not_partial(self):
        rows = [row(key=f"k{i}") for i in range(200)]
        out = snapshot(data(rows, count=201), T)  # Scanner detected more than it transmitted
        self.assertEqual((out["state"], out["reason"]), ("unavailable", "scanner_snapshot_truncated"))
        self.assertEqual((out["opportunities"], out["expires_at"], out["as_of"]), ([], None, T - 5))
        full = snapshot(data(rows), T)  # 200/200 is the supported shape and stays usable
        self.assertEqual((full["state"], full["reason"]), ("available", "ok"))
        self.assertEqual((full["count"], len(full["opportunities"])), (200, 200))

    def test_empty_requires_strictly_fresh_state(self):
        out = snapshot({"updated": T - 30, "surebets_count": 0, "surebets": []}, T)
        self.assertEqual(out["state"], "unavailable")  # now == updated+30 is already stale

    def test_leg_expires_is_required_finite(self):
        legs = [leg(expires=None), leg(price=2.1, fixture="fx2", market="m2", selection="s2")]
        self.assertEqual(snapshot(data([row(legs=legs)]), T)["reason"], "invalid_leg")

    def test_missing_or_bad_top_level(self):
        for bad, why in [(None, "missing_input"), ([], "missing_input"), ({}, "invalid_updated"),
                         ({"updated": "x", "surebets_count": 0, "surebets": []}, "invalid_updated"),
                         (data(updated=T + 60), "clock_ahead")]:
            with self.subTest(why=why):
                self.assertEqual(snapshot(bad, T)["reason"], why)
        self.assertEqual(snapshot(data(), float("nan"))["reason"], "invalid_now")

    def test_publisher_verdict_gates(self):
        for kw in [{"klass": "provisional"}, {"settlement": "unverified"}, {"settlement": "compatible"},
                   {"identity_verified": False}, {"identity_verified": 1},
                   {"identity_valid_until": None}, {"live": True}, {"profit": 0.0}]:
            with self.subTest(kw=kw):
                out = snapshot(data([row(**kw)]), T)
                self.assertEqual(out["state"], "unavailable")
                self.assertEqual(out["opportunities"], [])

    def test_leg_freshness_profit_tiers_and_boundary(self):
        fresh = lambda age: [leg(updated=T - age), leg(updated=T - age, price=2.1, fixture="fx2", market="m2", selection="s2")]
        self.assertEqual(snapshot(data([row(profit=5.0, legs=fresh(29))]), T)["state"], "available")   # <30s ok
        self.assertEqual(snapshot(data([row(profit=5.0, legs=fresh(31))]), T)["reason"], "all_rows_expired")
        self.assertEqual(snapshot(data([row(profit=10.0, legs=fresh(14))]), T)["state"], "available")  # >=10% -> 15s
        self.assertEqual(snapshot(data([row(profit=10.0, legs=fresh(16))]), T)["reason"], "all_rows_expired")
        self.assertEqual(snapshot(data([row(profit=25.0, legs=fresh(16))]), T)["reason"], "all_rows_expired") # >=20% alone insufficient

    def test_each_clock_can_expire_the_row(self):
        cases = [
            ("kickoff", row(start=(datetime.fromtimestamp(T - 1, timezone.utc)).isoformat())),
            ("identity", row(identity_valid_until=T - 1)),
            ("native_expires", row(legs=[leg(expires=T - 1), leg(price=2.1, fixture="fx2", market="m2", selection="s2")])),
        ]
        for name, r in cases:
            with self.subTest(name=name):
                out = snapshot(data([r]), T)
                self.assertEqual(out["state"], "unavailable")
                self.assertEqual(out["opportunities"], [])

    def test_native_leg_validation(self):
        dup = [leg(), leg()]
        bad_trace = leg(); bad_trace["trace"] = "tipsport|m1|OTHER"
        no_native = leg(); del no_native["fixture"]
        for name, legs in [("dup", dup), ("trace", [bad_trace, leg(price=2.1, fixture="fx2", market="m2", selection="s2")]),
                           ("missing", [no_native, leg(price=2.1, fixture="fx2", market="m2", selection="s2")]),
                           ("price1", [leg(price=1.0), leg(price=2.1, fixture="fx2", market="m2", selection="s2")]),
                           ("one_leg", [leg()])]:
            with self.subTest(name=name):
                self.assertEqual(snapshot(data([row(legs=legs)]), T)["state"], "unavailable")

    def test_expired_peer_dropped_valid_kept_malformed_fatal(self):
        good, aged = row(), row(key="k2")
        aged["legs"] = [leg(updated=T - 99), leg(price=2.1, fixture="fx2", market="m2", selection="s2")]
        out = snapshot(data([good, aged]), T)
        self.assertEqual(out["state"], "available")
        self.assertEqual(out["reason"], "ok_stale_dropped:1")
        self.assertEqual([o["key"] for o in out["opportunities"]], ["k1"])
        malformed = row(key="k3", legs=[leg(price=1.0), leg(price=2.1, fixture="fx2", market="m2", selection="s2")])
        self.assertEqual(snapshot(data([good, malformed]), T)["state"], "unavailable")
        self.assertEqual(snapshot(data([aged]), T)["reason"], "all_rows_expired")  # never "empty"

    def test_input_not_mutated(self):
        d = data()
        before = copy.deepcopy(d)
        snapshot(d, T)
        self.assertEqual(d, before)


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromModule(__import__(__name__, fromlist=["*"]))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise AssertionError("current.snapshot tests failed")
    print("OK: current.snapshot fail-closed states, freshness clocks, identity and native legs")


if __name__ == "__main__":
    unittest.main()
