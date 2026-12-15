"""Direct integration bridge to real surebet-scanner R16 production modules.

Every policy decision, stake allocation, whole-euro calculation, duplicate-bookmaker
alternative lookup, freshness gate, price-anomaly check, two-tier settlement check,
storno leg ordering, and BetTracker same-direction / daily-limit / active-hours /
spacing ledger check executes the REAL R16 code in this repository rather than
re-implementing simplified copies.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from surebet import consistency, execution_policy, owner_stake
from surebet.arbitrage import (
    allocation_presentation,
    alternative,
    book_family,
    calc_stakes,
    classify_opportunities,
    find_surebets,
    leg_market,
)
from surebet.ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
from surebet.inspector import allocation as inspector_allocation
from surebet.inspector import arb_analytics
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.redesign import bettracker_policy
from surebet.inspector.redesign.bettracker_schema import (
    _INDEX_DDL,
    _LEGACY_DDL,
    _LEGACY_INDEXES,
    _V2_DDL,
)
from surebet.inspector.redesign.bettracker_store import BOOK_KEYS as BETTRACKER_BOOK_KEYS
from surebet.models import Event, Leg, Quote, Surebet
from surebet.server.collection_ops import BOOKS as CANONICAL_BOOK_SLUGS
from surebet.settlement_tiers import settlement_tiers

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSISTED_JS_PATH = REPO_ROOT / "surebet" / "inspector" / "static" / "assisted.js"
EXECUTION_JS_PATH = REPO_ROOT / "surebet" / "inspector" / "static" / "execution.js"

BRATISLAVA_TZ = ZoneInfo("Europe/Bratislava")

# Reverse map: canonical bookmaker display name -> lowercase book slug used in BetTracker
BOOK_DISPLAY_TO_SLUG: dict[str, str] = {v: k for k, v in CANONICAL_BOOK_SLUGS.items()}

# Complete production BetTracker v2 DDL (same assembly as tests_bettracker_daily_policy.py)
BETTRACKER_DDL = (
    ";\n".join(s.rstrip(";") for s in _LEGACY_DDL + _V2_DDL + _LEGACY_INDEXES + _INDEX_DDL)
    + ";\n"
)

_ASSISTED_RULES_CACHE: dict[str, dict[str, Any]] | None = None


def load_assisted_storno_rules() -> dict[str, dict[str, Any]]:
    """Parse canonical R16 storno rules JSON directly from surebet/inspector/static/assisted.js."""
    global _ASSISTED_RULES_CACHE
    if _ASSISTED_RULES_CACHE is not None:
        return {k: dict(v) for k, v in _ASSISTED_RULES_CACHE.items()}
    text = ASSISTED_JS_PATH.read_text(encoding="utf-8")
    match = re.search(r"const\s+rules\s*=\s*(\{.*?\});\s*\n\s*function\s+ordered", text, re.DOTALL)
    if not match:
        raise RuntimeError(f"Could not parse canonical storno rules from {ASSISTED_JS_PATH}")
    rules = json.loads(match.group(1))
    if not isinstance(rules, dict) or not rules:
        raise RuntimeError(f"Invalid storno rules parsed from {ASSISTED_JS_PATH}")
    _ASSISTED_RULES_CACHE = rules
    return {k: dict(v) for k, v in rules.items()}


def order_legs_storno(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exact R16 storno leg ordering matching surebet/inspector/static/assisted.js Assisted.ordered()."""
    rules = load_assisted_storno_rules()
    indexed = []
    for idx, leg in enumerate(legs):
        bk = str(leg["bookmaker"])
        rule = rules.get(bk)
        rank = int(rule["rank"]) if isinstance(rule, dict) and rule.get("rank") is not None else 99
        indexed.append((rank, bk.lower(), bk, idx, leg, rule))
    indexed.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    ordered_legs: list[dict[str, Any]] = []
    for pos, (_, _, bk, orig_idx, leg, rule) in enumerate(indexed, start=1):
        entry = dict(leg)
        entry["orig_index"] = orig_idx
        entry["order"] = pos
        entry["storno_rule"] = dict(rule) if isinstance(rule, dict) else None
        entry["storno_rank"] = int(rule["rank"]) if isinstance(rule, dict) and rule.get("rank") is not None else 99
        entry["storno_online"] = (rule.get("online") if isinstance(rule, dict) else None) == "verified"
        entry["storno_phone_only"] = bk == "Synottip"
        entry["storno_unavailable"] = (rule.get("online") if isinstance(rule, dict) else None) == "unavailable"
        ordered_legs.append(entry)
    return ordered_legs


def order_indices_storno(legs: list[dict[str, Any]]) -> list[int]:
    """Return leg index permutation [i0, i1, ...] following assisted.js Assisted.ordered()."""
    return [int(item["orig_index"]) for item in order_legs_storno(legs)]


def parse_pair_books(pair: str) -> list[str]:
    """Extract sorted canonical bookmaker names from a pair string ('A x B' or 'A × B')."""
    raw = str(pair or "")
    if " × " in raw:
        parts = [p.strip() for p in raw.split(" × ") if p.strip()]
    elif " x " in raw:
        parts = [p.strip() for p in raw.split(" x ") if p.strip()]
    else:
        parts = [raw.strip()] if raw.strip() else []
    return sorted(parts)


def pair_storno_risk(books: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Assess storno risk for a bookmaker pair strictly from canonical assisted.js rules."""
    rules = load_assisted_storno_rules()
    sorted_books = sorted(str(b) for b in books if b)
    online_count = 0
    non_online_details: list[str] = []
    for bk in sorted_books:
        rule = rules.get(bk)
        if isinstance(rule, dict) and rule.get("online") == "verified":
            online_count += 1
        elif bk == "Stake":
            non_online_details.append("Stake: no storno")
        elif bk == "Synottip":
            non_online_details.append("Synottip: phone-only storno")
        else:
            non_online_details.append(f"{bk}: online storno unverified")

    total = len(sorted_books)
    double_no_online = total >= 2 and online_count == 0
    single_no_online = total >= 2 and 0 < online_count < total
    if double_no_online:
        tier = "double_no_online_storno"
        risk_flag: str | None = "double_no_online_storno"
        warning: str | None = (
            "HIGH RISK (double no-online-storno pair): neither bookmaker supports verified online storno "
            f"({', '.join(non_online_details)}). Elevated unhedged exposure risk."
        )
    elif single_no_online:
        tier = "single_no_online_storno"
        risk_flag = "single_no_online_storno"
        warning = (
            "Elevated storno risk: one leg lacks verified online storno "
            f"({', '.join(non_online_details)}). Always submit the online-storno leg first."
        )
    else:
        tier = "both_online_storno"
        risk_flag = None
        warning = None

    return {
        "bookmakers": sorted_books,
        "online_storno_books": online_count,
        "double_no_online_storno": double_no_online,
        "storno_risk_tier": tier,
        "risk_flag": risk_flag,
        "risk_warning": warning,
    }


def build_validated_policy(
    *,
    stake: float = 25.0,
    leg_limit: float = 15.0,
    daily_limit: int = 4,
    daily_cap: float = 0.0,
    start: str = "08:00",
    end: str = "22:00",
    spacing: int = 0,
    two_only: bool = True,
) -> dict[str, Any]:
    """Validate execution rules via real surebet.execution_policy.validate() and attach stake."""
    rules = {
        "leg_limit": leg_limit,
        "daily_limit": daily_limit,
        "daily_cap": daily_cap,
        "start": start,
        "end": end,
        "spacing": spacing,
        "two_only": two_only,
    }
    validated = execution_policy.validate(rules)
    if type(stake) not in (int, float) or isinstance(stake, bool) or not 1 <= stake <= 1_000_000:
        raise ValueError(f"Invalid stake: {stake!r}")
    return dict(validated, stake=float(stake))


@contextmanager
def owner_policy_file_env(policy_dict: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Persist policy via real owner_stake.total_stake() into an isolated temp file and verify via policy()."""
    rules = {k: v for k, v in policy_dict.items() if k != "stake"}
    validated = execution_policy.validate(rules)
    stake = float(policy_dict["stake"])
    prev = os.environ.get("SUREBET_OWNER_STAKE_FILE")
    with tempfile.TemporaryDirectory(prefix="surebet-replay-pol-") as tmpdir:
        path = Path(tmpdir) / "owner_stake.json"
        os.environ["SUREBET_OWNER_STAKE_FILE"] = str(path)
        try:
            owner_stake.total_stake(stake, execution=validated)
            loaded = execution_policy.policy()
            yield loaded
        finally:
            if prev is None:
                os.environ.pop("SUREBET_OWNER_STAKE_FILE", None)
            else:
                os.environ["SUREBET_OWNER_STAKE_FILE"] = prev


def make_freshness_policy() -> PrematchFreshnessPolicy:
    """Real R16 PREMATCH freshness policy (300s candidate TTL, 15s shortcut, 30s max, >=10% 15s, >=20% review)."""
    return PrematchFreshnessPolicy(
        mode=UNIFIED_300S_MODE,
        candidate_ttl_sec=300.0,
        publish_fresh_without_reval_sec=15.0,
        publish_max_age_sec=30.0,
        high_profit_publish_max_age_sec=15.0,
        high_profit_threshold_pct=10.0,
        high_roi_review_threshold_pct=20.0,
    )


# ---------------------------------------------------------------------------
# Exact execution.js whole-euro counterpart math (mirroring static/execution.js)
# Uses exact Decimal/Fraction rational arithmetic (matching R17 BigInt math in
# execution.js — zero float epsilon, zero float round(), safe on unlimited caps).
# ---------------------------------------------------------------------------
def _to_fraction(value: Any) -> Fraction | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, Fraction)):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        raw = str(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            return None
        raw = str(value)
    elif isinstance(value, str):
        raw = value.strip().replace(" ", "").replace(",", ".")
        if not raw:
            return None
    else:
        return None
    try:
        d = Decimal(raw)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return Fraction(d)


def _parse_cents_floor(value: Any) -> int | None:
    """Mirror static/execution.js parseCents() with exact Decimal floor (no float round)."""
    frac = _to_fraction(value)
    if frac is None or frac < 0:
        return None
    return math.floor(frac * 100)


def whole_euros(cents: int) -> int:
    return cents // 100


def caps_whole(policy: dict[str, Any], leg2_book_cap_cents: int | None = None) -> dict[str, int | float]:
    """Mirror static/execution.js capsWhole() with optional live bookmaker cap (e.g. Tipos 4.13 EUR -> 4 EUR)."""
    def _cap_cents(raw: Any) -> int | None:
        frac = _to_fraction(raw)
        if frac is None or frac <= 0:
            return None
        return math.floor(frac * 100)

    leg_c = _cap_cents(policy.get("leg_limit"))
    if leg2_book_cap_cents is not None and leg2_book_cap_cents > 0:
        leg_c = leg2_book_cap_cents if leg_c is None else min(leg_c, int(leg2_book_cap_cents))
    stake_c = _cap_cents(policy.get("stake"))
    dcap_c = _cap_cents(policy.get("daily_cap"))
    if stake_c is None:
        total_c = dcap_c
    elif dcap_c is None:
        total_c = stake_c
    else:
        total_c = min(stake_c, dcap_c)
    return {
        "leg_cap_euros": math.inf if leg_c is None else whole_euros(leg_c),
        "total_cap_cents": math.inf if total_c is None else total_c,
        "total_cap_euros": math.inf if total_c is None else whole_euros(total_c),
    }


def scenario_nets_cents(s1_cents: int, p1: float, s2_cents: int, p2: float) -> tuple[int, int] | None:
    s1_f = _to_fraction(s1_cents)
    s2_f = _to_fraction(s2_cents)
    p1_f = _to_fraction(p1)
    p2_f = _to_fraction(p2)
    if (
        s1_f is None or s2_f is None or p1_f is None or p2_f is None
        or s1_f <= 0 or s2_f <= 0 or p1_f <= 1 or p2_f <= 1
    ):
        return None
    n1 = math.floor(s1_f * (p1_f - 1) - s2_f)
    n2 = math.floor(s2_f * (p2_f - 1) - s1_f)
    return n1, n2


def best_counterpart_whole(
    anchor_cents: int,
    anchor_price: float,
    counter_price: float,
    cap: dict[str, int | float],
) -> tuple[int, int | None]:
    """Exact mirror of surebet/inspector/static/execution.js calc.bestCounterpart().

    Uses exact rational math (matching R17 BigInt floorDiv/ceilDiv) and handles
    unbounded caps (math.inf) without OverflowError.
    Returns (counter_stake_euros, worst_net_cents).
    """
    max_e: int | float = cap["leg_cap_euros"]
    if math.isfinite(cap["total_cap_cents"]):
        rem_e = whole_euros(int(cap["total_cap_cents"]) - anchor_cents)
        max_e = min(max_e, rem_e)
    a_f = _to_fraction(anchor_cents)
    p1_f = _to_fraction(anchor_price)
    p2_f = _to_fraction(counter_price)
    if (
        not (max_e >= 1)
        or a_f is None or a_f <= 0
        or p1_f is None or p1_f <= 1
        or p2_f is None or p2_f <= 1
    ):
        return 0, None
    max_e_int = int(max_e) if math.isfinite(max_e) else None
    exact = (a_f * p1_f) / (100 * p2_f)

    def _clamp(v: int) -> int:
        if v <= 1:
            return 1
        if max_e_int is not None and v >= max_e_int:
            return max_e_int
        return v

    raw_cands = [_clamp(math.floor(exact)), _clamp(math.ceil(exact)), 1]
    if max_e_int is not None:
        raw_cands.append(max_e_int)
    cands = list(dict.fromkeys(raw_cands))
    best_e = 0
    best_w: int | None = None
    best_dist: Fraction | None = None
    for e in cands:
        nets = scenario_nets_cents(anchor_cents, anchor_price, e * 100, counter_price)
        if nets is None:
            continue
        w = min(nets[0], nets[1])
        dist = abs(Fraction(e) - exact)
        if best_w is None or w > best_w or (w == best_w and best_dist is not None and dist < best_dist):
            best_e, best_w, best_dist = e, w, dist
    return best_e, best_w


# ---------------------------------------------------------------------------
# Real BetTracker v2 SQLite ledger for policy_check / filter_variants / daily_summary
# ---------------------------------------------------------------------------
@dataclass
class LedgerAccount:
    account_id: str
    book_display: str
    book_slug: str
    cap_cents: int


class SimBetTrackerLedger:
    """In-memory BetTracker v2 SQLite ledger using the REAL production schema & policy_check.

    Tracks accepted tickets, daily turnover, cross-midnight spacing, and open match
    exposures so bettracker_policy.policy_check() and bettracker_policy.filter_variants()
    enforce exact R16 semantics during multi-day replay.
    """

    def __init__(self, initial_caps_eur: dict[str, float] | None = None, *, compact_closed_days: bool = True) -> None:
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(BETTRACKER_DDL)
        self.db.execute("INSERT INTO control(id,stopped,version,restore_pending) VALUES(1,0,0,0)")
        self.seq = 0
        self.ev_n = 0
        self._cmds: set[str] = set()
        self.compact_closed_days = compact_closed_days
        self._last_compacted_day: str | None = None
        self.accounts: dict[str, LedgerAccount] = {}

        default_caps = {
            "FortunaSK": 50.0,
            "NikeSK": 40.0,
            "Tipos": 20.0,
            "Synottip": 30.0,
            "TipsportSK": 50.0,
            "MonacoBetSK": 25.0,
            "Stake": 100.0,
        }
        if initial_caps_eur:
            default_caps.update(initial_caps_eur)

        for slug, display in sorted(CANONICAL_BOOK_SLUGS.items()):
            aid = f"acc_{slug}"
            # BetTracker v2 schema constrains accounts.book to BETTRACKER_BOOK_KEYS (6 books;
            # MonacoBet HUD/BetTracker integration is on HOLD per DEFERRED_BACKLOG.md).
            # We still give MonacoBetSK its own distinct account_id ('acc_monacobet') and
            # native.bookmaker='MonacoBetSK' so real bettracker_policy.policy_check() tracks
            # daily_limit, daily_cap, spacing, and same_direction_opposite for all 7 books.
            schema_book = slug if slug in BETTRACKER_BOOK_KEYS else BETTRACKER_BOOK_KEYS[0]
            self.db.execute(
                "INSERT INTO accounts(id,book,alias,currency,scale,status,version,reconciled_us) "
                "VALUES(?,?,?, 'EUR', 2, 'active', 1, NULL)",
                (aid, schema_book, display),
            )
            self.accounts[display] = LedgerAccount(
                account_id=aid,
                book_display=display,
                book_slug=slug,
                cap_cents=int(round(default_caps.get(display, 25.0) * 100)),
            )

    def close(self) -> None:
        self.db.close()

    def _ensure_cmd(self, rid: str) -> None:
        if rid not in self._cmds:
            self._cmds.add(rid)
            self.db.execute(
                "INSERT OR IGNORE INTO commands(request_id,actor,digest,committed_us,reply) "
                "VALUES(?, 'owner', ?, 0, '{}')",
                (rid, "0" * 64),
            )

    def _append_event(
        self,
        kind: str,
        effective_us: int,
        *,
        account: str,
        ticket: str | None = None,
        op: str | None = None,
        data: dict[str, Any] | None = None,
        entries: list[dict[str, Any]] = (),
    ) -> int:
        self.seq += 1
        self.ev_n += 1
        rid = f"sim-{self.ev_n:012d}"
        self._ensure_cmd(rid)
        self.db.execute("BEGIN")
        try:
            self.db.execute(
                "INSERT INTO events(seq,event_id,request_id,n,kind,actor,op,ticket,account,"
                "effective_us,recorded_us,evidence,data,reverses) "
                "VALUES(?,?,?,?,?,'owner',?,?,?,?,?,?,?,NULL)",
                (
                    self.seq,
                    f"ev-{self.ev_n}",
                    rid,
                    0,
                    kind,
                    op,
                    ticket,
                    account,
                    effective_us,
                    effective_us,
                    json.dumps({"type": "sim_receipt", "reference": f"ref-{self.ev_n}", "at_us": effective_us}),
                    json.dumps(data or {}),
                ),
            )
            for line_idx, entry in enumerate(entries):
                row = {
                    "kind": kind,
                    "cash": 0,
                    "held": 0,
                    "open_cost": 0,
                    "turnover": 0,
                    "settled_cost": 0,
                    "pnl": 0,
                    "ticket": ticket,
                }
                row.update(entry)
                self.db.execute(
                    "INSERT INTO entries(seq,line,account,ticket,kind,cash,held,open_cost,"
                    "turnover,settled_cost,pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.seq,
                        line_idx,
                        account,
                        row["ticket"],
                        row["kind"],
                        row["cash"],
                        row["held"],
                        row["open_cost"],
                        row["turnover"],
                        row["settled_cost"],
                        row["pnl"],
                    ),
                )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return self.seq

    def build_allocator_accounts(
        self,
        legs: list[dict[str, Any]],
        policy: dict[str, Any],
        book_caps_cents: dict[str, int],
        *,
        step_cents: int = 100,
        min_roi_bp: int = 50,
    ) -> list[dict[str, Any]]:
        """Build account rule dicts for surebet.inspector.allocation.allocate() enforcing policy leg_limit + book caps."""
        leg_cap_eur = float(policy.get("leg_limit") or 0)
        leg_cap_cents = int(round(leg_cap_eur * 100)) if leg_cap_eur > 0 else 100_000
        out: list[dict[str, Any]] = []
        for leg in legs:
            bk = str(leg["bookmaker"])
            acc = self.accounts[bk]
            live_cap = book_caps_cents.get(bk, acc.cap_cents)
            eff_max = min(leg_cap_cents, live_cap)
            out.append(
                {
                    "id": acc.account_id,
                    "book": acc.book_slug,
                    "currency": "EUR",
                    "scale": 2,
                    "eligible": True,
                    "max_minor": eff_max,
                    "rules": {
                        "stake_min": 100,
                        "stake_max": eff_max,
                        "step": step_cents,
                        "preferred_step": step_cents,
                        "odds_min": "1.01",
                        "odds_max": "1000",
                        "min_roi_bp": min_roi_bp,
                        "partial_loss_max": 100_000,
                        "payout_verified": True,
                        "turnover_week": 10**9,
                    },
                }
            )
        return out

    def compact_before_day(self, now_us: int) -> None:
        """Prune closed prior-day events/entries while preserving exact policy_check semantics.

        Keeps:
        - ALL open operations (closed_us IS NULL) and their tickets/events/entries
          (needed for same_direction_opposite checks).
        - ALL events on or after Bratislava 00:00 today (needed for daily_limit & daily_cap).
        - The single latest accepted event before today (needed for cross-midnight spacing).
        """
        if not self.compact_closed_days:
            return
        day_s, _ = bettracker_policy.boundaries(now_us, "day")
        day_label = datetime.fromtimestamp(day_s / 1_000_000, BRATISLAVA_TZ).strftime("%Y-%m-%d")
        if day_label == self._last_compacted_day:
            return
        self._last_compacted_day = day_label
        # Find the single most recent prior-day 'accept' event seq to preserve cross-midnight spacing
        row = self.db.execute(
            "SELECT seq, op FROM events WHERE kind='accept' AND effective_us < ? "
            "ORDER BY effective_us DESC, seq DESC LIMIT 1",
            (day_s,),
        ).fetchone()
        keep_seq = int(row[0]) if row else -1
        keep_op = str(row[1]) if (row and row[1]) else ""
        # Identify closed ops whose events are all strictly before today (and not keep_op)
        stale_ops = [
            r[0]
            for r in self.db.execute(
                "SELECT id FROM operations WHERE closed_us IS NOT NULL AND closed_us < ? AND id <> ?",
                (day_s, keep_op),
            ).fetchall()
        ]
        if not stale_ops:
            return
        self.db.execute("BEGIN")
        try:
            for op_id in stale_ops:
                seqs = [
                    r[0]
                    for r in self.db.execute(
                        "SELECT seq FROM events WHERE op=? AND seq <> ?", (op_id, keep_seq)
                    ).fetchall()
                ]
                if seqs:
                    placeholders = ",".join("?" for _ in seqs)
                    self.db.execute(f"DELETE FROM entries WHERE seq IN ({placeholders})", seqs)
                    self.db.execute(f"DELETE FROM events WHERE seq IN ({placeholders})", seqs)
                self.db.execute("DELETE FROM tickets WHERE op=?", (op_id,))
                self.db.execute("DELETE FROM operations WHERE id=?", (op_id,))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def allocate_and_check_policy(
        self,
        row: dict[str, Any],
        now_us: int,
        policy: dict[str, Any],
        book_caps_cents: dict[str, int],
        *,
        order: list[int] | None = None,
        min_profit_pct: float = 0.5,
        step_cents: int = 100,
    ) -> dict[str, Any]:
        """Run REAL allocation.allocate() + REAL bettracker_policy.policy_check() / filter_variants()."""
        self.compact_before_day(now_us)
        legs = row["legs"]
        budget_cents = int(round(float(policy["stake"]) * 100))
        daily_cap_eur = float(policy.get("daily_cap") or 0)

        # Single fast pre-check via REAL bettracker_policy.policy_check() with min stakes
        # catches policy_two_only, policy_hours, policy_daily_limit, policy_spacing,
        # policy_daily_cap, and same_direction_opposite before running the integer-grid solver.
        min_stakes = [100] * len(legs)
        pre_blocks, pre_warnings = bettracker_policy.policy_check(
            self.db, row, now_us, stakes_cents=min_stakes, policy=policy
        )
        hard_pre = [
            b for b in pre_blocks if b.get("field") not in ("policy_leg_limit", "policy_total_stake")
        ]
        if hard_pre:
            return {
                "allowed": False,
                "variant": None,
                "blocks": hard_pre,
                "warnings": pre_warnings,
                "alloc": None,
            }

        if daily_cap_eur > 0:
            _, turnover_cents, _ = bettracker_policy._placed_and_turnover(self.db, now_us)
            rem = int(round(daily_cap_eur * 100)) - turnover_cents
            if rem <= 0:
                return {
                    "allowed": False,
                    "variant": None,
                    "blocks": [{"field": "policy_daily_cap", "turnover_cents": turnover_cents}],
                    "warnings": pre_warnings,
                    "alloc": None,
                }
            budget_cents = min(budget_cents, rem)

        accounts = self.build_allocator_accounts(
            legs,
            policy,
            book_caps_cents,
            step_cents=step_cents,
            min_roi_bp=max(1, int(round(min_profit_pct * 100))),
        )
        alloc = inspector_allocation.allocate(
            row,
            accounts,
            budget_cents,
            now_us,
            min_profit_pct=min_profit_pct,
            deadline_us=now_us + 60_000_000,
            order=order,
        )
        if not alloc["variants"]:
            reasons = alloc.get("reasons") or [{"code": "infeasible"}]
            blocks = [{"field": f"alloc_{r.get('code', 'infeasible')}", **r} for r in reasons if isinstance(r, dict)]
            return {
                "allowed": False,
                "variant": None,
                "blocks": blocks,
                "warnings": pre_warnings,
                "alloc": alloc,
            }

        acc_meta = [("EUR", 2)] * len(legs)
        # Validate top optimal variant first via REAL bettracker_policy.filter_variants();
        # fall back to remaining variants only if top variant is rejected.
        variants = alloc["variants"]
        allowed_variants, rej_blocks, warns = bettracker_policy.filter_variants(
            self.db, row, now_us, variants[:1], acc_meta, policy=policy
        )
        if not allowed_variants and len(variants) > 1:
            allowed_variants, rej_blocks, warns = bettracker_policy.filter_variants(
                self.db, row, now_us, variants[1:], acc_meta, policy=policy
            )
        if not allowed_variants:
            return {
                "allowed": False,
                "variant": None,
                "blocks": rej_blocks or [{"field": "policy_no_variant"}],
                "warnings": warns,
                "alloc": alloc,
            }
        return {
            "allowed": True,
            "variant": allowed_variants[0],
            "blocks": [],
            "warnings": warns,
            "alloc": alloc,
        }

    def open_operation(
        self,
        op_id: str,
        row: dict[str, Any],
        created_us: int,
    ) -> None:
        self.db.execute(
            "INSERT INTO operations(id,origin,key,state,version,created_us,approved_plan,snapshot,closed_us) "
            "VALUES(?, 'scanner', ?, 'partially_submitted', 1, ?, NULL, ?, NULL)",
            (op_id, op_id, created_us, json.dumps(row)),
        )

    def record_ticket_accepted(
        self,
        op_id: str,
        ticket_id: str,
        ordinal: int,
        leg: dict[str, Any],
        stake_cents: int,
        price: float,
        accepted_us: int,
    ) -> None:
        acc = self.accounts[str(leg["bookmaker"])]
        odds_s = f"{price:.4f}".rstrip("0").rstrip(".")
        self.db.execute(
            "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,"
            "submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
            "VALUES(?,?,?,?,NULL,?,?,?,'accepted','open',?,?,?,?,1)",
            (
                ticket_id,
                op_id,
                ordinal,
                acc.account_id,
                json.dumps(leg),
                stake_cents,
                odds_s,
                f"ext-{ticket_id}",
                accepted_us,
                stake_cents,
                odds_s,
            ),
        )
        self._append_event(
            "accept",
            accepted_us,
            account=acc.account_id,
            ticket=ticket_id,
            op=op_id,
            data={
                "external_id": f"ext-{ticket_id}",
                "accepted_minor": stake_cents,
                "accepted_odds": odds_s,
                "accepted_us": accepted_us,
            },
            entries=[
                {
                    "kind": "accept",
                    "cash": -stake_cents,
                    "open_cost": stake_cents,
                    "turnover": stake_cents,
                }
            ],
        )

    def record_ticket_rejected(
        self,
        op_id: str,
        ticket_id: str,
        ordinal: int,
        leg: dict[str, Any],
        stake_cents: int,
        price: float,
        rejected_us: int,
    ) -> None:
        acc = self.accounts[str(leg["bookmaker"])]
        odds_s = f"{price:.4f}".rstrip("0").rstrip(".")
        self.db.execute(
            "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,"
            "submission,result,external_id,accepted_us,accepted_minor,accepted_odds,version) "
            "VALUES(?,?,?,?,NULL,?,?,?,'rejected','none',NULL,NULL,NULL,NULL,1)",
            (ticket_id, op_id, ordinal, acc.account_id, json.dumps(leg), stake_cents, odds_s),
        )
        self._append_event(
            "reject",
            rejected_us,
            account=acc.account_id,
            ticket=ticket_id,
            op=op_id,
            data={"attempted_minor": stake_cents, "reason": "bookmaker_rejected"},
            entries=[],
        )

    def settle_ticket(
        self,
        op_id: str,
        ticket_id: str,
        book_display: str,
        stake_cents: int,
        gross_return_cents: int,
        result_label: str,
        settled_us: int,
    ) -> None:
        """Settle an accepted ticket (won/lost/cancelled/void) and release its open_cost exposure."""
        acc = self.accounts[book_display]
        pnl_cents = gross_return_cents - stake_cents
        dec_seq = self._append_event(
            "decision",
            settled_us,
            account=acc.account_id,
            ticket=ticket_id,
            op=op_id,
            data={"result": result_label, "decided_us": settled_us, "cost_minor": stake_cents},
            entries=[],
        )
        self._append_event(
            "credit",
            settled_us + 1,
            account=acc.account_id,
            ticket=ticket_id,
            op=op_id,
            data={
                "decision_seq": dec_seq,
                "cost_minor": stake_cents,
                "gross_minor": gross_return_cents,
                "fee_minor": 0,
                "credited_us": settled_us + 1,
            },
            entries=[
                {
                    "kind": "credit",
                    "cash": gross_return_cents,
                    "open_cost": -stake_cents,
                    "settled_cost": stake_cents,
                    "pnl": pnl_cents,
                }
            ],
        )
        self.db.execute(
            "UPDATE tickets SET result=? WHERE id=?",
            (result_label, ticket_id),
        )

    def close_operation(self, op_id: str, closed_us: int) -> None:
        self.db.execute(
            "UPDATE operations SET state='closed', closed_us=? WHERE id=?",
            (closed_us, op_id),
        )


def compute_arb_analytics_for_episodes(episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Write episode dicts into a temp real ArbHistory DB and run real arb_analytics.analytics()."""
    meta = {
        "profile": {"name": "r16-sim", "version": 1, "digest": "sim"},
        "config_revision": 1,
        "input": {"seq": 1, "digest": "sim", "at": 1_764_547_200.0},
    }
    with tempfile.TemporaryDirectory(prefix="surebet-replay-hist-") as tmpdir:
        db_path = os.path.join(tmpdir, "arb_history.sqlite3")
        t_cur = [1_764_547_200.0]

        def clock() -> float:
            return t_cur[0]

        hist = ArbHistory(db_path, clock=clock)
        try:
            batch = []
            for ep in episodes:
                t_cur[0] = float(ep["detected_at"])
                rec = {
                    "key": ep["key"],
                    "live": False,
                    "state": "invalid",
                    "profit": round(float(ep["nominal_roi_pct"]), 4),
                    "best_profit": round(float(ep["nominal_roi_pct"]), 4),
                    "stake": float(ep.get("stake", 25.0)),
                    "market": ep["market"],
                    "label": ep["market"],
                    "first_seen": float(ep["detected_at"]),
                    "active_since": float(ep["detected_at"]),
                    "last_seen": float(ep["detected_at"]) + 10.0,
                    "invalid_at": float(ep["detected_at"]) + 10.0,
                    "end_kind": "ended",
                    "end_cause": "price_changed",
                    "reason": "sim_completed",
                    "identity_verified": True,
                    "identity_provisional": False,
                    "settlement": "unverified",
                    "klass": "confirmed",
                    "event": {
                        "id": ep["event_id"],
                        "sport": ep["sport"],
                        "league": ep["league"],
                        "home": ep["home"],
                        "away": ep["away"],
                        "start": float(ep["kickoff_at"]),
                    },
                    "legs": [
                        {
                            "bookmaker": leg["bookmaker"],
                            "source": leg["source"],
                            "outcome": leg["outcome"],
                            "fixture": leg["fixture"],
                            "market_id": leg["market_id"],
                            "selection_id": leg["selection_id"],
                            "price": float(leg["price"]),
                            "stake": float(leg.get("stake", 12.0)),
                        }
                        for leg in ep["legs"]
                    ],
                }
                if ep.get("reval_status"):
                    rec["revalidation"] = {
                        "status": ep["reval_status"],
                        "confirmed_profit": ep.get("reval_roi_pct"),
                        "attempts": 1,
                        "completed_at": float(ep["detected_at"]) + float(ep.get("reval_delay_sec", 1.0)),
                    }
                batch.append(("A", "sim-run", rec, meta))
            if batch:
                hist.write(batch)
        finally:
            hist.close()
        return arb_analytics.analytics(db_path)


__all__ = [
    "ASSISTED_JS_PATH",
    "BOOK_DISPLAY_TO_SLUG",
    "BRATISLAVA_TZ",
    "CANONICAL_BOOK_SLUGS",
    "EXECUTION_JS_PATH",
    "Event",
    "Leg",
    "PrematchFreshnessPolicy",
    "Quote",
    "SimBetTrackerLedger",
    "Surebet",
    "allocation_presentation",
    "alternative",
    "best_counterpart_whole",
    "book_family",
    "build_validated_policy",
    "calc_stakes",
    "caps_whole",
    "classify_opportunities",
    "compute_arb_analytics_for_episodes",
    "consistency",
    "execution_policy",
    "find_surebets",
    "inspector_allocation",
    "leg_market",
    "load_assisted_storno_rules",
    "make_freshness_policy",
    "order_indices_storno",
    "order_legs_storno",
    "owner_policy_file_env",
    "owner_stake",
    "pair_storno_risk",
    "parse_pair_books",
    "scenario_nets_cents",
    "settlement_tiers",
    "whole_euros",
]
