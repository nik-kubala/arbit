"""Private projection of the broker's checked mandate. No issuing or signing here."""
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import live_policy as live, pilot_settlement
from .pilot_contracts import PilotConflictError


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                      separators=(",", ":")).encode()).hexdigest()


def claim_current(pilot_path, projection, phase, intent, now):
    """Fresh read through the broker's own configured path, including committed WAL pages."""
    aid = projection["attempt_id"]
    proof = projection["approval"]
    if phase not in ("LEG1", "LEG2") or intent != f"pilot-{aid}:{phase}":
        return False
    with closing(sqlite3.connect(Path(pilot_path).resolve(strict=True).as_uri() + "?mode=ro",
                                 uri=True, timeout=0)) as db:
        db.execute("BEGIN")
        allowed = db.execute("""SELECT 1 FROM pilot_finance_v1_reservations r
            JOIN pilot_attempts a ON a.attempt_id=r.reservation_id
            JOIN pilot_config c ON c.active_attempt_id=r.reservation_id
            WHERE r.reservation_id=? AND r.binding=? AND r.approval_id=? AND r.one_shot_token_digest=?
            AND r.reserved_at BETWEEN ? AND ? AND a.execution_id=? AND a.status='IN_PROGRESS'
            AND a.mode='LIVE' AND a.leg1_bookmaker=? AND a.leg2_bookmaker=?
            AND c.live_enabled=1 AND c.dry_run=0 AND c.halted=0 AND c.allow_unverified_pilot=0
            AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_crashes LEFT JOIN pilot_finance_v1_resolutions
                            USING(generation) WHERE resolved_at IS NULL)
            AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_incidents)
            AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_reservations WHERE reservation_id<>?)
            AND NOT EXISTS (SELECT 1 FROM pilot_submit_intents WHERE attempt_id<>?
                            AND (outcome IS NULL OR outcome='AMBIGUOUS_SUBMIT'))""",
            (aid, digest(projection), proof["approval_id"], proof["one_shot_token_digest"],
             proof["issued_at"], now, "pilot-" + aid, *proof["pair"], aid, aid)).fetchone()
        claims = db.execute("""SELECT phase,intent_id,bookmaker,cents,outcome,observed_cents
            FROM pilot_submit_intents WHERE attempt_id=? ORDER BY phase""", (aid,)).fetchall()
        first, second = proof["pair"]
        expected = [(phase, intent, first if phase == "LEG1" else second, 100, None, None)]
        if phase == "LEG2":
            expected.insert(0, ("LEG1", f"pilot-{aid}:LEG1", first, 100, "ACCEPTED", 100))
        return bool(allowed) and claims == expected


def net_terms(outcomes, costs):
    """Fixed remaining cost per leg for this exact pair of stakes only."""
    if (type(costs) not in (tuple, list) or len(costs) != 2
            or any(type(c) is not int or c < 0 for c in costs)):
        raise live.NetVeto("fees_unknown")
    if type(outcomes) not in (tuple, list) or any(type(o) is not str for o in outcomes):
        raise live.NetVeto("outcome_unknown")
    terms = dict(outcomes=list(outcomes), fees={o: sum(costs) for o in outcomes})
    # Validate coverage independently of any scanner price.
    live.completed_outcomes(100, "2.00", 100, "2.00", **terms)
    return terms


@dataclass(frozen=True, repr=False)
class MicroGrant:
    attempt_id: str
    approval: dict
    plan: dict
    costs: tuple
    terms: dict
    binding: str

    @classmethod
    def read(cls, client):
        try:
            row = client.call({"op": "financial_projection"}, timeout_sec=2.5)
            if row.get("ok") is not True:
                raise PilotConflictError(row["error"] if row.get("error") in (
                    "fees_unknown", "outcome_unknown", "approval_expired", "approval_revoked",
                    "daily_loss_limit", "approval_mismatch") else "approval_invalid")
            attempt, proof, plan = row["attempt_id"], row["approval"], row["plan"]
            if (set(row) != {"ok", "attempt_id", "approval", "plan", "costs", "outcomes"}
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,127}", attempt)
                    or pilot_settlement.risks(plan) or type(proof) is not dict):
                raise PilotConflictError("approval_invalid")
            terms = net_terms(row["outcomes"], row["costs"])
            legs = plan["legs"]
            for key in ("pair", "selection_ids", "stakes_cents"):
                if type(proof[key]) is not list:
                    raise PilotConflictError("schema_invalid")
                proof[key] = tuple(proof[key])
            if (proof["pair"] != tuple(l["bookmaker"] for l in legs)
                    or proof["selection_ids"] != tuple(l["selection_id"] for l in legs)
                    or proof["stakes_cents"] != (100, 100)
                    or proof["stakes_cents"] != tuple(l["stake_cents"] for l in legs)
                    or proof["market_id"] != ":".join((plan["sport"], legs[0]["period"],
                                                       legs[0]["unit"], plan["market_id"]))):
                raise PilotConflictError("approval_mismatch")
            return cls(attempt, proof, plan, tuple(row["costs"]), terms, digest(row))
        except PilotConflictError:
            raise
        except Exception:
            raise PilotConflictError("approval_invalid") from None

    def current(self, client):
        if self != self.read(client):
            raise PilotConflictError("approval_mismatch")

    def reserve(self, bridge, store, balances, admission, journal):
        p = self.approval
        return bridge.reserve_one_shot(store, approval=p, revision=p["revision"], pair=p["pair"],
            market_id=p["market_id"], selection_ids=p["selection_ids"], stakes_cents=p["stakes_cents"],
            fees_cents=self.costs, balances_cents=balances, attempt_id=self.attempt_id,
            execution_id="pilot-" + self.attempt_id, grant=self, admission=admission, journal=journal)
