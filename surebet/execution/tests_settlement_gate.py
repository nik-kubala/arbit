"""Offline B6: completion alone never authorizes a pilot."""
from __future__ import annotations

import json
import unittest
from collections import Counter
from itertools import combinations
from unittest.mock import patch

from ..settlement_profiles import postponement_status
from . import policy, settlement_gate


def _wire():
    return {
        "schema": "settlement_proof/v1",
        "pair": ["LabA", "LabB"], "rules_versions": ["a-v1", "b-v2"],
        "sport": "soccer", "competition": "Lab Cup", "market_id": "totals_2.5",
        "market_types": ["total-a", "total-b"], "period": "match",
        "unit": "goals", "line": "2.5", "sides": ["over", "under"],
        "exception_status": {
            "completion": "verified", "postponement": "verified", "interruption": "verified",
            "abandonment": "verified", "replay": "verified", "retirement": "verified",
            "walkover": "verified", "minimum_duration": "verified", "overtime": "verified",
            "shootout": "verified", "venue_change": "verified", "unknown_result": "verified",
            "correction": "verified",
        },
        "risk_codes": [],
    }


def _quotes():
    return (
        policy.LegQuote("FortunaSK", "2.10", "over", confirmed_at=999),
        policy.LegQuote("NikeSK", "2.10", "under", confirmed_at=999),
    )


class PilotSettlementPolicyTests(unittest.TestCase):
    def test_no_production_reference_even_for_complete_self_attestation(self):
        self.assertFalse(settlement_gate.evaluate_settlement(_wire()).allowed)

    def test_pilot_cannot_promote_legacy_warning_or_missing_proof(self):
        for status in ("different", "unverified", "incompatible", None, "verified"):
            with self.subTest(status=status):
                result = policy.evaluate_policy(
                    policy.ExecutionPolicy(active_hours_start=None, active_hours_end=None),
                    _quotes(), 1000, stakes_cents=(100, 100), identity_verified=True,
                    settlement_completed="verified", settlement_postponement=status,
                    settlement_status="compatible", review_approved=True,
                    event={"revalidation": {"pilot": True}, "settlement_warning": ""},
                )
                self.assertFalse(result.allowed)
                self.assertIn("settlement_proof_missing", result.block_codes)
                if status != "verified":
                    self.assertIn("settlement_postponement_" + (status or "missing"), result.block_codes)

    def test_unmarked_legacy_event_denied_at_pilot_boundary_on_both_legs(self):
        for accepted in (set(), {0}):
            result = policy.evaluate_pilot_policy(
                policy.ExecutionPolicy(active_hours_start=None, active_hours_end=None),
                _quotes(), 1000, stakes_cents=(100, 100), accepted_leg_indices=accepted,
                identity_verified=True, settlement_completed="verified", settlement_postponement="verified",
            )
            self.assertIn("settlement_proof_missing", result.block_codes)

    def test_publication_risks_cannot_be_erased_by_explicit_verified_tiers(self):
        result = policy.evaluate_policy(
            policy.ExecutionPolicy(active_hours_start=None, active_hours_end=None),
            _quotes(), 1000, stakes_cents=(100, 100), identity_verified=True,
            settlement_tiers={"completed": "verified", "postponement": "verified"},
            event={"settlement_risk_codes": ["settlement_retirement_unverified", "opaque"],
                   "settlement_tiers": {"completed": "verified", "postponement": "different"}},
        )
        self.assertIn("settlement_retirement_unverified", result.block_codes)
        self.assertIn("settlement_postponement_different", result.block_codes)
        self.assertIn("settlement_risk_unknown", result.block_codes)
        self.assertNotIn("opaque", repr(result.blocks))

    def test_binds_proof_to_current_pair_sides_and_market(self):
        result = policy.evaluate_policy(
            policy.ExecutionPolicy(active_hours_start=None, active_hours_end=None),
            _quotes(), 1000, stakes_cents=(100, 100), identity_verified=True,
            settlement_tiers={"completed": "verified", "postponement": "verified"},
            event={"settlement_proof": dict(_wire(), sides=["under", "over"]),
                   "settlement_risk_codes": [], "line": "-2.5", "period": "1h"},
        )
        for field in ("scope", "side", "line", "period"):
            self.assertIn(f"settlement_{field}_mismatch", result.block_codes)

    def test_pilot_never_echoes_invalid_legacy_tiers(self):
        result = policy.evaluate_pilot_policy(
            policy.ExecutionPolicy(), _quotes(), 1000, settlement_tiers="opaque",
            settlement_status="opaque", settlement_postponement="opaque",
        )
        self.assertIn("settlement_tiers_invalid", result.block_codes)
        self.assertNotIn("opaque", repr(result.blocks))


class SettlementGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = settlement_gate
        # Only the local, independently reviewed reference can grant a match.
        reference = self.gate.SettlementProof.from_wire(_wire())
        self.enterContext(patch.object(self.gate, "_APPROVED", (reference,)))

    def deny(self, raw, code):
        result = self.gate.evaluate_settlement(raw)
        self.assertFalse(result.allowed)
        self.assertIn(code, result.risk_codes)
        self.assertTrue(result.reason_code)
        return result

    def test_synthetic_reference_only_and_frozen_roundtrip(self):
        raw = _wire()
        proof = self.gate.SettlementProof.from_wire(raw)
        raw["exception_status"]["retirement"] = "different"
        raw["pair"].reverse()
        raw["risk_codes"].append("opaque")
        self.assertEqual(proof.to_wire(), _wire())
        with self.assertRaises(TypeError):
            proof.exception_status["walkover"] = "verified"
        for value in (proof, _wire(), json.dumps(_wire())):
            result = self.gate.evaluate_settlement(value)
            self.assertTrue(result.allowed, result.risk_codes)
            self.assertIsNone(result.reason_code)
        with patch.object(self.gate, "_APPROVED", ()):
            self.deny(proof, "settlement_scope_mismatch")
        self.assertEqual(self.gate.evaluate_settlement(proof, current=[]).reason_code, "schema_invalid")
        self.deny(None, "settlement_proof_missing")

    def test_all_exceptions_require_positive_proof_even_when_not_applicable(self):
        for key in _wire()["exception_status"]:
            for status in ("different", "unverified", "incompatible", "missing"):
                with self.subTest(key=key, status=status):
                    raw = _wire()
                    if status == "missing":
                        del raw["exception_status"][key]
                    else:
                        raw["exception_status"][key] = status
                    result = self.deny(raw, f"settlement_{key}_{status}")
                    if status == "missing":
                        self.assertEqual(result.reason_code, "schema_invalid")

    def test_policy_checks_all_independent_sources_against_approved_proof(self):
        legs = (policy.LegQuote("LabA", "2.10", "over", confirmed_at=999),
                policy.LegQuote("LabB", "2.10", "under", confirmed_at=999))
        current = {k: v for k, v in _wire().items()
                   if k not in ("schema", "pair", "sides", "exception_status", "risk_codes")}

        def risks(**changes):
            event = {**current, "settlement_risk_codes": [], **changes}
            result = policy.evaluate_pilot_policy(
                policy.ExecutionPolicy(), legs, 1000, stakes_cents=(100, 100), event=event,
                settlement_proof=_wire(), settlement_completed="verified", settlement_postponement="verified",
                settlement_status="compatible", identity_verified=True,
            )
            # Lab books have no real execution capability. Only test settlement here.
            return {c for c in result.block_codes if c.startswith("settlement_") or c == "schema_invalid"}

        self.assertFalse(risks())
        for field, value, code in (
            ("settlement_postponement", "different", "settlement_postponement_different"),
            ("postponement_tier", "incompatible", "settlement_postponement_incompatible"),
            ("settlement", "unverified", "settlement_completion_unverified"),
            ("settlement_status", "incompatible", "settlement_completion_incompatible"),
            ("settlement_compatibility", "unknown", "settlement_risk_unknown"),
            ("settlement_risk_codes", None, "settlement_risk_unknown"),
            ("settlement_tiers", False, "schema_invalid"),
            ("settlement_proof", _wire(), "schema_invalid"),
            ("pair", ["LabB", "LabA"], "settlement_scope_mismatch"),
            ("sides", ["under", "over"], "settlement_side_mismatch"),
            ("market_types", ["total-b", "total-a"], "settlement_scope_mismatch"),
            ("rules_versions", ["a-v2", "b-v2"], "settlement_scope_mismatch"),
            ("competition", "Other Cup", "settlement_scope_mismatch"),
            ("market_id", "1h_totals_2.5", "settlement_scope_mismatch"),
            ("unit", "points", "settlement_scope_mismatch"),
            ("period", "overtime", "settlement_period_mismatch"),
            ("line", 2.5, "settlement_line_mismatch"),
        ):
            with self.subTest(field=field):
                self.assertIn(code, risks(**{field: value}))

    def test_exact_native_scope_and_order(self):
        for field, values, code in (
            ("pair", (["LabB", "LabA"], ["LabC", "LabB"]), "scope"),
            ("rules_versions", (["b-v2", "a-v1"], ["a-v1", "b-v3"]), "scope"),
            ("sport", ("icehockey", "basketball", "tennis", "tabletennis"), "scope"),
            ("competition", ("Other Cup",), "scope"),
            ("market_id", ("1h_totals_2.5", "home_totals_2.5", "ah_-2.5", "totals_2.25"), "scope"),
            ("market_types", (["total-b", "total-a"], ["total-a", "182"]), "scope"),
            ("unit", ("points",), "scope"),
            ("period", ("1h", "2h", "overtime", "shootout"), "period"),
            ("line", ("-2.5", "2.5000000000000001", "2.25", "3.5"), "line"),
            ("sides", (["under", "over"], ["over", "over"], ["home", "away"]), "side"),
        ):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.deny(dict(_wire(), **{field: value}), f"settlement_{code}_mismatch")

    def test_wire_shape_duplicates_and_risk_redaction(self):
        for key in _wire():
            raw = _wire()
            del raw[key]
            result = self.deny(raw, "schema_invalid")
            if key == "risk_codes":
                self.assertIn("settlement_risk_unknown", result.risk_codes)
        for changes in (
            {"schema": "settlement_proof/v2"}, {"extra": True}, {"risk_codes": None},
            {"risk_codes": ["opaque", "opaque"]}, {"risk_codes": "verified"},
            {"risk_codes": [False]}, {"market_types": ["total-a", 1]}, {"rules_versions": ["", "b"]},
            {"pair": ["LabA", "LabA"]}, {"pair": ("LabA", "LabB")}, {"sides": ["over"]},
            {"exception_status": []}, {"line": "25e-1"}, {"line": 2.5}, {"line": True},
            {"exception_status": dict(_wire()["exception_status"], other="verified")},
            {"exception_status": dict(_wire()["exception_status"], completion=True)},
            {"exception_status": dict(_wire()["exception_status"], shootout="na")},
        ):
            self.deny(dict(_wire(), **changes), "schema_invalid")
        for key in ("line", "walkover"):
            field = f'"{key}":'
            self.deny(json.dumps(_wire()).replace(field, field + '"different", ' + field), "schema_invalid")
        unknown = self.deny(dict(_wire(), risk_codes=["opaque"]), "settlement_risk_unknown")
        self.assertNotIn("opaque", repr(unknown))
        self.deny(dict(_wire(), risk_codes=["settlement_venue_change_different"]),
                  "settlement_venue_change_different")

    def test_direct_dto_cannot_bypass_validation_or_authorize_a_bad_reference(self):
        from dataclasses import replace

        proof = self.gate.SettlementProof.from_wire(_wire())
        for changes in ({"schema": ""}, {"line": 2.5}, {"risk_codes": None},
                        {"exception_status": {}}, {"pair": ("LabA", True)}):
            with self.assertRaisesRegex(ValueError, "schema_invalid"):
                replace(proof, **changes)
        bad = replace(proof, exception_status=dict(proof.exception_status, retirement="different"))
        with patch.object(self.gate, "_APPROVED", (bad,)):
            self.deny(proof, "settlement_scope_mismatch")

    def test_sk_totals_profiles_veto_even_self_attested_verified_payloads(self):
        books = {"FortunaSK": ("Fortuna", "ufo:mtyp:00-0u"), "NikeSK": ("Nike", "3675"),
                 "Tipos": ("Tipos", "25"), "TipsportSK": ("Tipsport", "ASIAN_TOTAL-1/1"),
                 "MonacoBetSK": ("PERIX", "610"), "Synottip": ("Synottip", "25")}
        counts = Counter()
        for a, b in combinations(books, 2):
            status = postponement_status("soccer", "totals", {books[a][0], books[b][0]})
            counts[status] += 1
            for x, y in ((a, b), (b, a)):
                raw = dict(_wire(), pair=[x, y], market_types=[books[x][1], books[y][1]])
                with self.subTest(pair=(x, y)):
                    self.deny(raw, "settlement_postponement_" + status)
                    raw["market_types"].reverse()
                    if books[x][1] != books[y][1]:
                        self.deny(raw, "settlement_scope_mismatch")
        self.assertEqual(counts, {"different": 14, "unverified": 1})


if __name__ == "__main__":
    unittest.main()
