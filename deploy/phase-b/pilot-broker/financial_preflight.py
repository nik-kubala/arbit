"""Offline contract for the operator and broker integrator (L6 → L5/L8).

One gate per attempt. Check the independently reconstructed plan at admission
and immediately before *each* press, under the broker's action lock. A return
value only proves these prerequisites. L5 must durably consume both unique
keys before any financial action; L8 must also enforce the reservation, live
policy, verified adapters, deadlines and HALT. No issuer or activation here.
"""
from dataclasses import asdict, dataclass, fields
from decimal import Decimal
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from typing import Callable

from surebet.bookmaker_registry import BOOK_KEYS, account_access_stopped
from surebet.execution.pilot_contracts import permits_leg
from surebet.execution import pilot_settlement


OWNER_FILE = Path("/etc/surebet-phase-b/kill-switch/financial-approval.json")
OWNER_UID = 0
MEMINFO = Path("/proc/meminfo")
CPU_PSI = Path("/proc/pressure/cpu")
MASTER = Path(__file__).resolve().parents[1] / "bin/phase-b-kill-switch-check.sh"
# Only separately reviewed (ordered canonical keys, full market incl. period
# and exact line) can ever match. No inference from provider strings or RPC.
APPROVED_MARKETS: frozenset[tuple[tuple[str, str], str]] = frozenset()
_BOOKS = {key: book for book, key in BOOK_KEYS.items()}


@dataclass(frozen=True, slots=True, repr=False)
class FinancialApproval:
    approval_id: str
    revision: str
    pair: tuple[str, str]
    market_id: str
    selection_ids: tuple[str, str]
    stakes_cents: tuple[int, int]
    max_loss_cents: int
    daily_loss_cap_cents: int
    issued_at: int | float
    expires_at: int | float
    revoked: bool
    one_shot_token_digest: str
    schema: str = "financial_approval/v1"


@dataclass(frozen=True, slots=True, repr=False)
class LocalMandate:
    """Broker-private inputs from an independent local authority, never a wire DTO."""
    attempt_id: str
    revision: str
    approval: FinancialApproval
    plan: dict
    worst_loss_cents: int
    one_shot_token: bytes


class PreflightDenied(Exception):
    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


def _identifier(value):
    return type(value) is str and value.isprintable() and bool(value) and value == value.strip()


def _epoch(value):
    return type(value) in (int, float) and 0 < value < math.inf


def _validate(value):
    if (type(value) is not FinancialApproval
            or not _identifier(value.schema) or value.schema != "financial_approval/v1"
            or any(type(pair) is not tuple or len(pair) != 2
                   for pair in (value.pair, value.selection_ids, value.stakes_cents))
            or not all(map(_identifier, (value.approval_id, value.market_id, *value.pair, *value.selection_ids,
                                         value.revision, value.one_shot_token_digest)))
            or not re.fullmatch("[0-9a-f]{40}", value.revision)
            or not re.fullmatch("[0-9a-f]{64}", value.one_shot_token_digest)
            or any(type(x) is not int for x in (*value.stakes_cents, value.max_loss_cents,
                                                value.daily_loss_cap_cents))
            or type(value.revoked) is not bool
            or not _epoch(value.issued_at) or not _epoch(value.expires_at)):
        raise PreflightDenied("schema_invalid")
    return value


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        raise PreflightDenied("schema_invalid")
    return data


def _read_owner():
    # Fixed root-controlled directory, no user/RPC path or UID override.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(OWNER_FILE.parent, flags | os.O_DIRECTORY)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != OWNER_UID or parent.st_mode & 0o022:
            raise PreflightDenied("approval_invalid")
        with os.fdopen(os.open(OWNER_FILE.name, flags, dir_fd=directory), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o440, 0o600, 0o640)
                    or not 0 < info.st_size <= 16384):
                raise PreflightDenied("approval_invalid")
            raw = stream.read(16385)
            current = OWNER_FILE.lstat()
            if (len(raw) != info.st_size or not os.path.samestat(info, current)
                    or info.st_ctime_ns != current.st_ctime_ns
                    or not os.path.samestat(parent, OWNER_FILE.parent.lstat())):
                raise PreflightDenied("approval_invalid")
    finally:
        os.close(directory)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if type(data) is not dict or data.keys() != {f.name for f in fields(FinancialApproval)}:
            raise PreflightDenied("schema_invalid")
        for key in ("pair", "selection_ids", "stakes_cents"):
            if type(data[key]) is not list:
                raise PreflightDenied("schema_invalid")
            data[key] = tuple(data[key])
        return _validate(FinancialApproval(**data))
    except (ValueError, RecursionError):
        raise PreflightDenied("schema_invalid") from None


def _lines(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError
    return raw.decode("ascii").splitlines()


def _metrics():
    # Use integer KiB before any rounding; require one unambiguous reading.
    mem, = (line for line in _lines(MEMINFO) if line.lstrip().startswith("MemAvailable"))
    some, = (line for line in _lines(CPU_PSI) if line.lstrip().startswith("some"))
    ram = re.fullmatch(r"MemAvailable:\s+([0-9]{1,20})\s+kB", mem)
    number = r"([0-9]+(?:\.[0-9]+)?)"
    cpu = re.fullmatch(rf"some +avg10={number} +avg60={number} +avg300={number} +total=[0-9]+", some)
    if not ram or not cpu:
        raise ValueError
    averages = tuple(map(Decimal, cpu.groups()))
    if any(value > 100 for value in averages):
        raise ValueError
    return int(ram[1]), averages[0]


def _master_clear():
    if (os.getenv("PHASE_B_LIVE_EXECUTION") != "1" or os.getenv("PHASE_B_KILL_SWITCH", "0") != "0"
            or os.getenv("PHASE_B_REQUIRE_HW_SENTINEL", "1") != "1"
            or os.getenv("PHASE_B_EXECUTION_MODE", "live") != "live"):
        return False
    # No inherited interpreter, path overrides, test switches or shell startup files.
    env = {"PATH": "/usr/bin:/bin", "PHASE_B_LIVE_EXECUTION": os.environ["PHASE_B_LIVE_EXECUTION"],
           "PHASE_B_MIN_MEM_AVAILABLE_GIB": os.getenv("PHASE_B_MIN_MEM_AVAILABLE_GIB", "12")}
    return subprocess.run(
        ["/bin/bash", MASTER, "--mode=live"], env=env, timeout=2, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


class FinancialPreflight:
    """Local trusted probes only. Never accept these functions/results over RPC.

    safety_clear must freshly attest guard liveness, no pending STOP, HALT
    clear and authorization still active. verified_route(key) must verify the
    assigned account proxy against the actual route, returning (key, "proxy",
    True) only on an exact working match. No route details cross this boundary.
    """

    def __init__(self, *, safety_clear: Callable[[], bool],
                 verified_route: Callable[[str], tuple[str, str, bool]]):
        self._safety_clear = safety_clear
        self._verified_route = verified_route
        self._lock = threading.Lock()
        self._stopped = False
        self._bound = None
        self._last_at = 0

    def _current(self, plan):
        owner = _read_owner()
        if owner.revoked:
            raise PreflightDenied("approval_revoked")
        if owner != plan or (self._bound is not None and owner != self._bound):
            raise PreflightDenied("approval_mismatch")
        for leg, key in enumerate(owner.pair):
            book = _BOOKS.get(key)
            if not book or not permits_leg(book, first=leg == 0) or account_access_stopped(book):
                raise PreflightDenied("approval_invalid")
        if self._safety_clear() is not True:
            raise PreflightDenied("approval_invalid")
        now = time.time()
        if not _epoch(now) or now < self._last_at or now < owner.issued_at or owner.expires_at <= owner.issued_at:
            raise PreflightDenied("approval_invalid")
        if now >= owner.expires_at:
            raise PreflightDenied("approval_expired")
        self._last_at = now

    def check(self, plan: FinancialApproval, *, one_shot_token: bytes, worst_loss_cents: int) -> FinancialApproval:
        """Validate one snapshot; every failure permanently closes this gate."""
        with self._lock:
            if self._stopped:
                raise PreflightDenied("approval_invalid")
            self._stopped = True
            reason = "approval_invalid"
            try:
                _validate(plan)
                self._current(plan)
                if (type(one_shot_token) is not bytes or not one_shot_token or not hmac.compare_digest(
                        hashlib.sha256(one_shot_token).hexdigest(), plan.one_shot_token_digest)):
                    raise PreflightDenied("approval_mismatch")
                # Whole-euro policy and the micro ceiling intersect at exactly one euro per leg.
                if (plan.pair[0] == plan.pair[1] or plan.stakes_cents != (100, 100)
                        or type(worst_loss_cents) is not int
                        or not 0 < worst_loss_cents <= plan.max_loss_cents <= plan.daily_loss_cap_cents <= 200):
                    raise PreflightDenied("approval_invalid")
                if (plan.pair, plan.market_id) not in APPROVED_MARKETS:
                    raise PreflightDenied("approval_mismatch")
                if _master_clear() is not True:
                    raise PreflightDenied("approval_invalid")
                reason = "account_route_missing"
                for key in plan.pair:
                    route = self._verified_route(key)
                    if (type(route) is not tuple or len(route) != 3 or type(route[0]) is not str
                            or type(route[1]) is not str or route[:2] != (key, "proxy") or route[2] is not True):
                        raise PreflightDenied(reason)
                reason = "metrics_unavailable"
                ram_kib, psi = _metrics()
                if type(ram_kib) is not int or ram_kib < 0 or type(psi) is not Decimal or not 0 <= psi < 35:
                    raise PreflightDenied(reason)
                if ram_kib < 12 * 1024 * 1024:
                    raise PreflightDenied("ram_insufficient")
                reason = "approval_invalid"
                if _master_clear() is not True:
                    raise PreflightDenied(reason)
                self._current(plan)
            except PreflightDenied:
                raise
            except Exception:
                raise PreflightDenied(reason) from None
            self._bound = plan
            self._stopped = False
            return plan


class BrokerPreflight:
    """Pin one local authorization at boot. RPC can only narrow it."""

    def __init__(self, source, safety_clear):
        if source is None:
            raise PreflightDenied("approval_invalid")
        self._source = source
        self._gate = FinancialPreflight(safety_clear=lambda: source.safety_clear() is True and safety_clear(),
                                        verified_route=source.verified_route)
        self._action = threading.Lock()
        self._bound = None
        self._closed = False
        self._mono = time.monotonic()
        self._expires = math.inf
        self.approval_expires_at = math.inf

    def expired(self):
        return self._closed or time.monotonic() >= self._expires

    @staticmethod
    def _check_prepared(leg, prepared):
        if (getattr(prepared, "ready", None) is not True
                or any(getattr(prepared, k, None) != leg[k] for k in ("bookmaker", "market_id", "selection_id"))
                or getattr(getattr(prepared, "_leg_identity", None), "event_id", None) != leg["fixture"]
                or type(prepared.stake_eur) is not int or prepared.stake_eur * 100 != leg["stake_cents"]):
            raise PreflightDenied("approval_mismatch")

    @staticmethod
    def _check_prepare(operation, local):
        if operation.get("attempt_id") != local.attempt_id:
            raise PreflightDenied("approval_mismatch")
        op = operation["op"]
        legs = local.plan["legs"]
        if op == "prepare_parallel":
            if set(operation) != {"op", "attempt_id", "legs"}:
                raise PreflightDenied("schema_invalid")
            requests = operation["legs"]
            if set(requests) != {leg["bookmaker"] for leg in legs}:
                raise PreflightDenied("approval_mismatch")
        else:
            if (set(operation) != {"op", "attempt_id", "bookmaker", "request"}
                    or operation["bookmaker"] not in (legs[0]["bookmaker"], legs[1]["bookmaker"])):
                raise PreflightDenied("schema_invalid")
            requests = {operation["bookmaker"]: operation["request"]}
        for i, leg in enumerate(legs, 1):
            if leg["bookmaker"] not in requests:
                continue
            p = requests[leg["bookmaker"]]
            if p.get("leg") != f"LEG{i}":
                raise PreflightDenied("approval_mismatch")
            if op == "recheck_prepared_leg":
                if set(p) - {"leg", "new_stake_eur", "min_acceptable_odds"}:
                    raise PreflightDenied("schema_invalid")
                if "new_stake_eur" not in p:
                    continue
                amount = p["new_stake_eur"]
            else:
                if set(p) - {"leg", "fixture", "market_id", "selection_id", "stake_eur", "market", "selection",
                             "match_url", "event_name", "min_acceptable_odds", "expected_odds"}:
                    raise PreflightDenied("schema_invalid")
                if any(p.get(k) != leg[k] for k in ("fixture", "market_id", "selection_id")):
                    raise PreflightDenied("approval_mismatch")
                amount = p.get("stake_eur")
            if type(amount) is not int or amount * 100 != leg["stake_cents"]:
                raise PreflightDenied("approval_mismatch")

    def check(self, request=None, *, book=None, prepared=None, submit=None, cached=None, operation=None):
        # Never acquire this lock while holding the broker state lock. STOP must
        # remain observable while the slower master, route and owner probes run.
        with self._action:
            if self._closed:
                raise PreflightDenied("approval_invalid")
            self._closed = True
            try:
                started = time.monotonic()
                now = time.time()
                if (not math.isfinite(started) or not self._mono <= started
                        or not _epoch(now) or now < self._gate._last_at):
                    raise PreflightDenied("approval_invalid")
                local = self._source.read()
                if type(local) is not LocalMandate or not _identifier(local.attempt_id):
                    raise PreflightDenied("approval_invalid")
                approval = _validate(local.approval)
                plan = local.plan
                if pilot_settlement.risks(plan):
                    raise PreflightDenied("approval_mismatch")
                legs = plan["legs"]
                books = [leg["bookmaker"] for leg in legs]
                market = ":".join((plan["sport"], legs[0]["period"], legs[0]["unit"], plan["market_id"]))
                if (not _identifier(local.revision) or local.revision != approval.revision
                        or tuple(BOOK_KEYS[b] for b in books) != approval.pair
                        or market != approval.market_id
                        or tuple(l["selection_id"] for l in legs) != approval.selection_ids
                        or tuple(l["stake_cents"] for l in legs) != approval.stakes_cents
                        or type(local.worst_loss_cents) is not int
                        or local.worst_loss_cents < sum(approval.stakes_cents)):
                    raise PreflightDenied("approval_mismatch")
                from surebet.execution import live_policy as live
                from surebet.execution.pilot_micro import net_terms, claim_current
                outcomes, costs = self._source.costs(local)
                try:
                    net_terms(outcomes, costs)
                except live.NetVeto as exc:
                    raise PreflightDenied(exc.reason_code) from None
                if type(outcomes) is not tuple or type(costs) is not tuple:
                    raise PreflightDenied("schema_invalid")
                if sum(approval.stakes_cents) + sum(costs) > local.worst_loss_cents:
                    raise PreflightDenied("daily_loss_limit")
                binding = (local.attempt_id, local.revision, local.worst_loss_cents, approval, outcomes, costs,
                           json.dumps(plan, sort_keys=True, allow_nan=False))
                if self._bound is not None and binding != self._bound:
                    raise PreflightDenied("approval_mismatch")
                if request is not None:
                    if (self._bound is None or request.get("attempt_id") != local.attempt_id
                            or request.get("pair") != books or request.get("pilot_plan") != plan
                            or pilot_settlement.risks(request.get("pilot_plan"))):
                        raise PreflightDenied("approval_mismatch")
                if operation is not None:
                    self._check_prepare(operation, local)
                if book is not None:
                    i = books.index(book)
                    leg = legs[i]
                    self._check_prepared(leg, prepared)
                    if submit is not None and (
                            set(submit) != {"intent_id", "command_id", "leg", "stake_eur", "expected_odds",
                                            "press_deadline", "fixture", "market_id", "selection_id", "outcome"}
                            or not _identifier(submit["intent_id"]) or not _identifier(submit["command_id"])
                            or submit.get("leg") != f"LEG{i+1}" or type(submit.get("stake_eur")) is not int
                            or submit["stake_eur"] != prepared.stake_eur
                            or any(submit.get(k) != leg[k] for k in ("fixture", "market_id", "selection_id", "outcome"))):
                        raise PreflightDenied("approval_mismatch")
                    if submit is not None:
                        if cached.get(book) is not prepared:
                            raise PreflightDenied("approval_mismatch")
                        self._check_prepared(legs[1-i], cached.get(books[1-i]))
                self._expires = min(self._expires, started + (approval.expires_at - now))
                self.approval_expires_at = min(self.approval_expires_at, approval.expires_at)
                self._gate._last_at = now
                self._gate.check(approval, one_shot_token=local.one_shot_token, worst_loss_cents=local.worst_loss_cents)
                # The local revision, authority and pinned selections must
                # survive even a slow route probe or master check.
                if (local != self._source.read() or self._source.costs(local) != (outcomes, costs)
                        or json.dumps(plan, sort_keys=True, allow_nan=False) != binding[-1]):
                    raise PreflightDenied("approval_mismatch")
                # Never serialize LocalMandate: the one-shot secret stays here.
                projection = dict(ok=True, attempt_id=local.attempt_id, plan=json.loads(binding[-1]),
                                  approval=dict(asdict(approval), pair=books), outcomes=outcomes, costs=costs)
                if submit is not None and not claim_current(self._source.pilot_path, projection,
                                                            submit["leg"], submit["intent_id"], time.time()):
                    raise PreflightDenied("one_shot_consumed")
                self._gate._current(approval)
                self._mono = time.monotonic()
                if not started <= self._mono < self._expires:
                    raise PreflightDenied("approval_expired")
                self._bound = binding
                self._closed = False
                return projection
            except PreflightDenied:
                raise
            except Exception:
                raise PreflightDenied("approval_invalid") from None
