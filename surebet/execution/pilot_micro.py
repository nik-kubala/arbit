"""Financial grants of both pilot versions.

MicroGrant is a private projection of the broker's checked one-shot mandate.
PilotGrant is issued here automatically for one exact plan of pilot_policy/v2.
It is a binding, not a secret: only its stored LIVE reservation allows a claim,
and the broker reads and recomputes that row independently of this process.
"""
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from ..bookmaker_registry import account_access_stopped
from . import live_policy as live, pilot_settlement
from .pilot_contracts import (PILOT_AUTHORIZATION_SCHEMA, PILOT_AUTHORIZATION_TTL_SEC, PILOT_COSTS_SCHEMA,
                              PILOT_PLAN_SCHEMA, PILOT_POLICY_V2, PILOT_V2_LIMITS, PilotConflictError, permits_leg,
                              sanitize_pilot_text)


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
                    or type(plan) is not dict or "schema" in plan  # a versioned plan is never a micro plan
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

    def check_tx(self, bridge, db, store, balances, policy, phase, *, claimed=False):
        return bridge.check_micro_tx(db, store, self, balances, policy, phase, claimed=claimed)


_ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{1,127}")
_STEPS = PILOT_V2_LIMITS.leg_cents // 100


def _canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _text(value):
    return (type(value) is str and 0 < len(value) <= 512 and value == value.strip() and value.isprintable()
            and sanitize_pilot_text(value) == value)


def _opportunity_hash(value):
    if type(value) is not str or not value.strip():
        raise PilotConflictError("missing_opportunity_id")
    return hashlib.sha256(value.strip().encode()).hexdigest()


_PLAN_FIELDS = {"schema", "sport", "competition", "market_id", "identity_score", "identity_verified", "identity_status",
                "identity_valid_until", "settlement", "settlement_completed", "settlement_status", "settlement_proof",
                "settlement_risk_codes", "settlement_tiers", "legs"}
_LEG_FIELDS = {"bookmaker", "fixture", "market_id", "selection_id", "outcome", "native_role", "native_orientation", "type_id",
               "rules_version", "stake_cents", "semantics", "event_start_at", "price"}
_PLAN_PRICE = re.compile(r"[1-9][0-9]{0,11}(?:/[1-9][0-9]{0,11})?")


def _stamp(value):
    return type(value) in (int, float) and 0 < value < math.inf


def _plan_prices(plan):
    """Exact fractions of one pilot_plan/v2. Its market and identity evidence is judged by pilot_settlement."""
    if (type(plan) is not dict or set(plan) != _PLAN_FIELDS or plan["schema"] != PILOT_PLAN_SCHEMA
            or type(plan["legs"]) is not list or len(plan["legs"]) != 2
            or not (plan["identity_valid_until"] is None or _stamp(plan["identity_valid_until"]))
            or any(type(leg) is not dict or set(leg) != _LEG_FIELDS or not _stamp(leg["event_start_at"])
                   or type(leg["semantics"]) is not dict or type(leg["price"]) is not str
                   or not _PLAN_PRICE.fullmatch(leg["price"]) for leg in plan["legs"])):
        raise PilotConflictError("schema_invalid")
    prices = tuple(Fraction(leg["price"]) for leg in plan["legs"])
    if any(p <= 1 or str(p) != leg["price"] for p, leg in zip(prices, plan["legs"])):
        raise PilotConflictError("schema_invalid")
    return prices


def _plan_end(plan):
    """A kickoff or an expiring identity ends the authorization earlier than its own limit."""
    return min([leg["event_start_at"] for leg in plan["legs"]]
               + [plan["identity_valid_until"]] * (plan["identity_valid_until"] is not None))


@dataclass(frozen=True, repr=False)
class PilotTariff:
    """Broker evidence of every remaining cost. No default, interpolation or zero on absence."""
    raw: str

    @classmethod
    def from_wire(cls, value):
        try:
            return cls(_canonical(value))._check()
        except PilotConflictError:
            raise
        except Exception:
            raise PilotConflictError("fees_unknown") from None

    @classmethod
    def read(cls, client, pair, market_id, *, attempt_id=None):
        try:
            request = {"op": "pilot_costs", "pair": list(pair), "market_id": market_id}
            if attempt_id is not None:
                request["attempt_id"] = attempt_id
            row = client.call(request, timeout_sec=2.5)
            if type(row) is not dict or set(row) != {"ok", "evidence"} or row["ok"] is not True:
                raise PilotConflictError("fees_unknown")
        except PilotConflictError:
            raise
        except Exception:
            raise PilotConflictError("fees_unknown") from None
        tariff = cls.from_wire(row["evidence"])
        if tariff.wire["pair"] != list(pair) or tariff.wire["market_id"] != market_id:
            raise PilotConflictError("approval_mismatch")
        return tariff

    @property
    def wire(self):
        return json.loads(self.raw)

    def _check(self):
        w = self.wire
        if (type(w) is not dict or set(w) != {"schema", "revision", "pair", "market_id", "outcomes", "costs",
                                              "source", "observed_at", "expires_at"}
                or w["schema"] != PILOT_COSTS_SCHEMA or type(w["revision"]) is not str
                or not re.fullmatch("[0-9a-f]{40}", w["revision"])
                or type(w["pair"]) is not list or len(w["pair"]) != 2 or not all(map(_text, w["pair"]))
                or not _text(w["market_id"]) or not _text(w["source"])
                or not _stamp(w["observed_at"]) or not _stamp(w["expires_at"])
                or w["observed_at"] >= w["expires_at"]):
            raise PilotConflictError("schema_invalid")
        if (type(w["costs"]) is not list or len(w["costs"]) != 2
                or any(type(leg) is not list or len(leg) != _STEPS or any(type(c) is not int or c < 0 for c in leg)
                       for leg in w["costs"])):
            raise PilotConflictError("fees_unknown")
        try:
            net_terms(w["outcomes"], self.leg_costs((100, 100)))
        except live.NetVeto as exc:
            raise PilotConflictError(exc.reason_code) from None
        return self

    def leg_costs(self, stakes):
        return tuple(leg[stake // 100 - 1] for leg, stake in zip(self.wire["costs"], stakes, strict=True))

    def allocate(self, price1, price2, policy):
        """Best (first, second, net cents, ROI %) within the owner's policy and the v2 ceilings."""
        w = self.wire
        limits = live.pilot_limits(policy, w["pair"])
        costs, outcomes = w["costs"], w["outcomes"]

        def fees(first, second):
            total = costs[0][first // 100 - 1] + costs[1][second // 100 - 1]
            # A vector whose full loss exceeds the attempt limit must never win the search.
            excessive = first + second + total > limits.attempt_loss_cents
            return dict.fromkeys(outcomes, 100 * limits.attempt_loss_cents if excessive else total)

        return live.net_allocation(price1, price2, limits.total_cents // 100, limits.min_roi_bp,
                                   outcomes=outcomes, fees=fees)


@dataclass(frozen=True, repr=False)
class PilotGrant:
    """Immutable canonical JSON. Every property and check derives from that one text."""
    raw: str
    policy = PILOT_POLICY_V2

    @classmethod
    def authorize(cls, *, mode, attempt_id, opportunity_id, plan, tariff, policy, now):
        """Issue for one exact LIVE plan. A rehearsal can never obtain a grant."""
        if mode != "LIVE":
            raise PilotConflictError("rehearsal_not_authorized")
        if type(tariff) is not PilotTariff:
            raise PilotConflictError("fees_unknown")
        opportunity = _opportunity_hash(opportunity_id)
        try:
            _plan_prices(plan)
            pair = tuple(leg["bookmaker"] for leg in plan["legs"])
            grant = cls(_canonical(dict(
                schema=PILOT_AUTHORIZATION_SCHEMA, policy=PILOT_POLICY_V2, attempt_id=attempt_id,
                opportunity_hash=opportunity, plan=plan, tariff=tariff.wire,
                limits=asdict(live.pilot_limits(policy, pair)), issued_at=now,
                expires_at=min(now + PILOT_AUTHORIZATION_TTL_SEC, tariff.wire["expires_at"], _plan_end(plan)))))
            if grant.plan != plan:
                raise PilotConflictError("schema_invalid")
        except PilotConflictError:
            raise
        except Exception:
            raise PilotConflictError("approval_invalid") from None
        return grant.verify()

    @property
    def approval(self):
        return json.loads(self.raw)

    @property
    def binding(self):
        return hashlib.sha256(self.raw.encode()).hexdigest()

    attempt_id = property(lambda self: self.approval["attempt_id"])
    opportunity_hash = property(lambda self: self.approval["opportunity_hash"])
    plan = property(lambda self: self.approval["plan"])
    issued_at = property(lambda self: self.approval["issued_at"])
    expires_at = property(lambda self: self.approval["expires_at"])
    tariff = property(lambda self: PilotTariff(_canonical(self.approval["tariff"])))
    pair = property(lambda self: tuple(leg["bookmaker"] for leg in self.plan["legs"]))
    stakes_cents = property(lambda self: tuple(leg["stake_cents"] for leg in self.plan["legs"]))
    costs = property(lambda self: self.tariff.leg_costs(self.stakes_cents))
    terms = property(lambda self: net_terms(self.tariff.wire["outcomes"], self.costs))

    def verify(self):
        """Recompute everything that does not depend on the clock or the database."""
        try:
            self._verify()
        except PilotConflictError:
            raise
        except live.NetVeto as exc:
            raise PilotConflictError(exc.reason_code) from None
        except Exception:
            raise PilotConflictError("approval_invalid") from None
        return self

    def _verify(self):
        p = self.approval
        if (set(p) != {"schema", "policy", "attempt_id", "opportunity_hash", "plan", "tariff", "limits",
                       "issued_at", "expires_at"} or self.raw != _canonical(p)
                or p["schema"] != PILOT_AUTHORIZATION_SCHEMA or p["policy"] != PILOT_POLICY_V2
                or type(p["attempt_id"]) is not str or not _ATTEMPT_ID.fullmatch(p["attempt_id"])
                or type(p["opportunity_hash"]) is not str or not re.fullmatch("[0-9a-f]{64}", p["opportunity_hash"])
                or not _stamp(p["issued_at"]) or not _stamp(p["expires_at"])):
            raise PilotConflictError("schema_invalid")
        prices = _plan_prices(p["plan"])
        if pilot_settlement.risks(p["plan"]):
            raise PilotConflictError("settlement_unverified")
        pair, stakes = self.pair, self.stakes_cents
        if pair[0] == pair[1] or not permits_leg(pair[0], first=True) or not permits_leg(pair[1], first=False):
            raise PilotConflictError("approval_mismatch")
        if any(account_access_stopped(book) for book in pair):
            raise PilotConflictError("access_stop")
        tariff = self.tariff._check().wire
        if tariff["pair"] != list(pair) or tariff["market_id"] != p["plan"]["market_id"]:
            raise PilotConflictError("approval_mismatch")
        if (not tariff["observed_at"] <= p["issued_at"] < p["expires_at"]
                or p["expires_at"] > min(p["issued_at"] + PILOT_AUTHORIZATION_TTL_SEC, tariff["expires_at"],
                                         _plan_end(p["plan"]))):
            raise PilotConflictError("approval_expired")
        limits, top = p["limits"], asdict(PILOT_V2_LIMITS)
        if (type(limits) is not dict or set(limits) != set(top) or any(type(v) is not int for v in limits.values())
                or limits["min_roi_bp"] < top.pop("min_roi_bp") or any(limits[k] > v for k, v in top.items())):
            raise PilotConflictError("limits_invalid")
        live.check_pilot_stakes(stakes, self.costs, live.PilotLimits(**limits))
        self.check_net(*prices)

    def check_net(self, price1, price2):
        """Worst exact result of these fixed stakes at other prices, or NetVeto."""
        first, second = self.stakes_cents
        return live.check_net(first, price1, second, price2, self.approval["limits"]["min_roi_bp"], **self.terms)

    def within(self, policy):
        """The owner's current policy must be the one this attempt was sized for."""
        return asdict(live.pilot_limits(policy, self.pair)) == self.approval["limits"]

    def matches_opportunity(self, opportunity_id):
        return _opportunity_hash(opportunity_id) == self.opportunity_hash

    def current(self, client):
        """Reread the cost evidence. Only its observation times may move, and only forwards."""
        old = self.tariff.wire
        new = PilotTariff.read(client, self.pair, old["market_id"], attempt_id=self.attempt_id).wire
        moved = {"observed_at", "expires_at"}
        if (any(new[k] != v for k, v in old.items() if k not in moved) or any(new[k] < old[k] for k in moved)):
            raise PilotConflictError("approval_mismatch")

    def reserve(self, bridge, store, balances, admission, journal):
        return bridge.reserve_pilot(store, self, balances, admission, journal)

    def check_tx(self, bridge, db, store, balances, policy, phase, *, claimed=False):
        return bridge.check_pilot_tx(db, store, self, balances, policy, phase, claimed=claimed)

    @classmethod
    def load(cls, pilot_path, attempt_id, now):
        """Broker side: the active reservation, read and verified without the engine."""
        if isinstance(pilot_path, str) and pilot_path.startswith("unix:"):
            from .pilot_authority import read_grant
            return read_grant(pilot_path, attempt_id, now)
        return cls.read_snapshot(pilot_path, attempt_id, now)

    @classmethod
    def read_snapshot(cls, pilot_path, attempt_id, now, *, phase=None):
        """Check reservation, HALT and the requested claim in the same WAL snapshot."""
        with closing(_read_only(pilot_path)) as db:
            row = _active_reservation(db, attempt_id, now)
            if phase is not None:
                claims = db.execute("""SELECT phase,intent_id,bookmaker,cents,outcome,observed_cents,opportunity_hash
                    FROM pilot_submit_intents WHERE attempt_id=? ORDER BY phase""", (attempt_id,)).fetchall()
        if row is None:
            raise PilotConflictError("approval_invalid")
        grant = cls(row[0]).verify()
        if (grant.binding != row[1] or grant.attempt_id != attempt_id or grant.pair != tuple(row[2:4])
                or grant.stakes_cents != tuple(row[4:6]) or sum(grant.costs) != row[6]
                or grant.opportunity_hash != row[7] or grant.expires_at != row[8]
                or not grant.issued_at <= now < grant.expires_at):
            raise PilotConflictError("approval_mismatch")
        if phase is not None and not grant._matches_claims(phase, claims):
            raise PilotConflictError("claim_invalid")
        return grant

    def claim_current(self, pilot_path, phase, intent, now):
        """Fresh committed state immediately before one press. False is a refusal, never a retry."""
        aid = self.attempt_id
        if phase not in ("LEG1", "LEG2") or intent != f"pilot-{aid}:{phase}":
            return False
        try:
            if isinstance(pilot_path, str) and pilot_path.startswith("unix:"):
                from .pilot_authority import read_grant
                return read_grant(pilot_path, aid, now, phase) == self
            return self.read_snapshot(pilot_path, aid, now, phase=phase) == self
        except PilotConflictError:
            return False

    def _matches_claims(self, phase, claims):
        aid = self.attempt_id
        intent = f"pilot-{aid}:{phase}"
        first, second = zip(self.pair, self.stakes_cents, strict=True)
        key = self.opportunity_hash
        expected = [(phase, intent, *(first if phase == "LEG1" else second), None, None, key)]
        if phase == "LEG2":
            expected.insert(0, ("LEG1", f"pilot-{aid}:LEG1", *first, "ACCEPTED", first[1], key))
        return phase in ("LEG1", "LEG2") and claims == expected


def _read_only(pilot_path):
    db = sqlite3.connect(Path(pilot_path).resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=0)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _active_reservation(db, attempt_id, now):
    return db.execute("""SELECT p.authorization,p.binding,a.leg1_bookmaker,a.leg2_bookmaker,p.leg1_cents,p.leg2_cents,
            p.cost_cents,p.opportunity_hash,p.expires_at
        FROM pilot_finance_v2_reservations p
        JOIN pilot_attempts a ON a.attempt_id=p.reservation_id
        JOIN pilot_config c ON c.active_attempt_id=p.reservation_id
        WHERE p.reservation_id=? AND a.execution_id=? AND a.status='IN_PROGRESS' AND a.mode='LIVE'
        AND p.reserved_at<=? AND p.expires_at>? AND c.pilot_policy=?
        AND c.live_enabled=1 AND c.dry_run=0 AND c.halted=0 AND c.allow_unverified_pilot=0
        AND a.finished_at IS NULL AND a.halt_triggered=0 AND a.unverified_pilot_override=0
        AND NOT EXISTS (SELECT 1 FROM pilot_attempts other
                        WHERE other.attempt_id<>a.attempt_id AND other.status='IN_PROGRESS')
        AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_crashes LEFT JOIN pilot_finance_v1_resolutions
                        USING(generation) WHERE resolved_at IS NULL)
        AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_incidents)
        AND NOT EXISTS (SELECT 1 FROM pilot_submit_intents WHERE attempt_id<>? AND outcome IS NULL)""",
        (attempt_id, "pilot-" + attempt_id, now, now, PILOT_POLICY_V2, attempt_id)).fetchone()


def check_pilot_enable_tx(bridge, db, store, *, candidates=None):
    """Pass as `check_finance` to PilotStore.update_config, inside submission_snapshot()."""
    return bridge.check_pilot_enable_tx(db, store, candidates=candidates)
