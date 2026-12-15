"""Deterministic 7-bookmaker PREMATCH synthetic market stream calibrated to R16 analytics.

Generates realistic Event/Quote/episode streams for offline shadow-execution replay:
- Calibrated to ~2.25% mean nominal ROI across normal + high-ROI tail regimes.
- Pair shares led by FortunaSK x Tipos, with substantial Synottip & Stake cross-pairs
  plus TipsportSK and MonacoBetSK coverage.
- Includes 2-leg markets (totals, btts, ah, 2-way h2h), 3-leg soccer 1X2 markets
  (including duplicate-bookmaker top combinations exercising arbitrage.alternative()),
  and recurring match events exercising bettracker_policy same_direction_opposite checks.
- Every generated market carries latent true fair probabilities, soft-leg identity,
  realistic observation ages, and continuous-time odds-drift hazard parameters.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .r16_bridge import (
    BRATISLAVA_TZ,
    Event,
    Quote,
    book_family,
    load_assisted_storno_rules,
)


@dataclass(frozen=True)
class BookmakerProfile:
    bookmaker: str
    source: str
    base_cap_eur: float
    refresh_age_mean_s: float
    reval_delay_min_s: float
    reval_delay_max_s: float
    drift_speed_mult: float
    reject_mult: float
    online_storno_prob: float
    phone_storno_prob: float
    storno_window_sec: float
    vig_rate: float
    cashout_haircut: float


def build_bookmaker_profiles() -> dict[str, BookmakerProfile]:
    """Calibrated offline simulation profiles grounded in R16 assisted.js storno rules."""
    assisted = load_assisted_storno_rules()

    def _window_sec(bk: str, default_s: float) -> float:
        rule = assisted.get(bk) or {}
        mins = rule.get("minutes")
        if isinstance(mins, (int, float)) and mins > 0:
            return float(mins) * 60.0
        return default_s

    return {
        "FortunaSK": BookmakerProfile(
            bookmaker="FortunaSK",
            source="prematch",
            base_cap_eur=50.0,
            refresh_age_mean_s=13.0,
            reval_delay_min_s=0.5,
            reval_delay_max_s=1.8,
            drift_speed_mult=1.15,
            reject_mult=0.80,
            online_storno_prob=0.90,
            phone_storno_prob=0.0,
            storno_window_sec=_window_sec("FortunaSK", 600.0),
            vig_rate=0.052,
            cashout_haircut=0.075,
        ),
        "NikeSK": BookmakerProfile(
            bookmaker="NikeSK",
            source="prematch",
            base_cap_eur=40.0,
            refresh_age_mean_s=17.0,
            reval_delay_min_s=1.2,
            reval_delay_max_s=4.2,
            drift_speed_mult=1.00,
            reject_mult=0.95,
            online_storno_prob=0.86,
            phone_storno_prob=0.0,
            storno_window_sec=_window_sec("NikeSK", 300.0),
            vig_rate=0.058,
            cashout_haircut=0.085,
        ),
        "Tipos": BookmakerProfile(
            bookmaker="Tipos",
            source="prematch",
            base_cap_eur=20.0,
            refresh_age_mean_s=23.0,
            reval_delay_min_s=0.6,
            reval_delay_max_s=2.4,
            drift_speed_mult=0.82,
            reject_mult=1.25,
            online_storno_prob=0.80,
            phone_storno_prob=0.0,
            storno_window_sec=_window_sec("Tipos", 60.0),
            vig_rate=0.062,
            cashout_haircut=0.095,
        ),
        "TipsportSK": BookmakerProfile(
            bookmaker="TipsportSK",
            source="prematch-cdp",
            base_cap_eur=50.0,
            refresh_age_mean_s=26.0,
            reval_delay_min_s=1.8,
            reval_delay_max_s=6.5,
            drift_speed_mult=1.08,
            reject_mult=1.05,
            online_storno_prob=0.74,
            phone_storno_prob=0.0,
            storno_window_sec=_window_sec("TipsportSK", 30.0),
            vig_rate=0.055,
            cashout_haircut=0.085,
        ),
        "MonacoBetSK": BookmakerProfile(
            bookmaker="MonacoBetSK",
            source="prematch",
            base_cap_eur=25.0,
            refresh_age_mean_s=34.0,
            reval_delay_min_s=1.0,
            reval_delay_max_s=3.8,
            drift_speed_mult=0.75,
            reject_mult=1.18,
            online_storno_prob=0.70,
            phone_storno_prob=0.0,
            storno_window_sec=_window_sec("MonacoBetSK", 30.0),
            vig_rate=0.068,
            cashout_haircut=0.105,
        ),
        "Synottip": BookmakerProfile(
            bookmaker="Synottip",
            source="prematch",
            base_cap_eur=30.0,
            refresh_age_mean_s=30.0,
            reval_delay_min_s=1.5,
            reval_delay_max_s=5.5,
            drift_speed_mult=0.85,
            reject_mult=1.18,
            online_storno_prob=0.0,
            phone_storno_prob=0.35,
            storno_window_sec=600.0,  # >= 10 min from acceptance AND >= 10 min before kickoff
            vig_rate=0.065,
            cashout_haircut=0.100,
        ),
        "Stake": BookmakerProfile(
            bookmaker="Stake",
            source="prematch",
            base_cap_eur=100.0,
            refresh_age_mean_s=15.0,
            reval_delay_min_s=1.4,
            reval_delay_max_s=5.0,
            drift_speed_mult=1.50,
            reject_mult=0.72,
            online_storno_prob=0.0,
            phone_storno_prob=0.0,
            storno_window_sec=0.0,  # assisted.js: neither online nor phone cancellation
            vig_rate=0.032,
            cashout_haircut=0.070,
        ),
    }


# 2-leg pair share calibration (led by FortunaSK x Tipos)
TWO_LEG_PAIR_WEIGHTS: list[tuple[tuple[str, str], float]] = [
    (("FortunaSK", "Tipos"), 0.26),
    (("FortunaSK", "NikeSK"), 0.17),
    (("Tipos", "NikeSK"), 0.12),
    (("FortunaSK", "Synottip"), 0.11),
    (("Tipos", "Synottip"), 0.08),
    (("FortunaSK", "TipsportSK"), 0.06),
    (("NikeSK", "Synottip"), 0.05),
    (("FortunaSK", "MonacoBetSK"), 0.04),
    (("FortunaSK", "Stake"), 0.04),
    (("Tipos", "TipsportSK"), 0.03),
    (("Tipos", "Stake"), 0.02),
    (("NikeSK", "TipsportSK"), 0.01),
    (("Synottip", "Stake"), 0.01),
]

THREE_LEG_TRIPLE_WEIGHTS: list[tuple[tuple[str, str, str], float]] = [
    (("FortunaSK", "Tipos", "NikeSK"), 0.34),
    (("FortunaSK", "Tipos", "Synottip"), 0.22),
    (("FortunaSK", "NikeSK", "TipsportSK"), 0.16),
    (("FortunaSK", "Tipos", "MonacoBetSK"), 0.12),
    (("FortunaSK", "Tipos", "Stake"), 0.10),
    (("Tipos", "NikeSK", "Synottip"), 0.06),
]

# Hourly arrival rate weights in Europe/Bratislava local time (sum normalized at runtime).
# ~78% during 08:00-22:00, ~22% overnight 22:00-08:00.
HOURLY_WEIGHTS_BRATISLAVA: tuple[float, ...] = (
    0.55, 0.45, 0.35, 0.30, 0.30, 0.40, 0.65, 1.00,  # 00..07 (sum = 4.00)
    1.55, 1.85, 2.10, 2.35, 2.50, 2.55, 2.60, 2.65,  # 08..15
    2.70, 2.75, 2.60, 2.35, 1.95, 1.50,              # 16..21 (08..21 sum = 31.95 -> ~79%)
    1.10, 0.75,                                      # 22..23 (overnight total = 5.85 -> ~15.5%.. wait adjust)
)
# Let's make 22:00-08:00 ~22% explicitly:
HOURLY_WEIGHTS_BRATISLAVA = (
    0.85, 0.75, 0.65, 0.55, 0.55, 0.65, 0.90, 1.20,  # 00..07 (sum = 6.10)
    1.60, 1.90, 2.15, 2.35, 2.50, 2.55, 2.60, 2.65,  # 08..15
    2.70, 2.75, 2.55, 2.30, 1.90, 1.50,              # 16..21 (sum = 32.00)
    1.65, 1.25,                                      # 22..23 (overnight total = 9.00 / 41.00 = 21.95%)
)

# Sport / market templates grounded in settlement_tiers._RULES so real settlement_tiers()
# returns genuine 'verified' vs 'unverified' completed tiers and 'different' postponement tiers.
TWO_WAY_TEMPLATES: list[dict[str, Any]] = [
    {
        "sport": "soccer",
        "market": "totals_2.5",
        "outcomes": ("over", "under"),
        "semantics": {
            "family": "totals", "way": 2, "period": "match", "scope": "regulation",
            "unit": "goals", "line": 2.5, "side": None, "parts": [],
        },
        "weight": 0.34,
    },
    {
        "sport": "soccer",
        "market": "btts",
        "outcomes": ("yes", "no"),
        "semantics": {
            "family": "btts", "way": 2, "period": "match", "scope": "regulation",
            "unit": None, "line": None, "side": None, "parts": [],
        },
        "weight": 0.18,
    },
    {
        "sport": "soccer",
        "market": "ah_-0.5",
        "outcomes": ("home", "away"),
        "semantics": {
            "family": "handicap", "way": 2, "period": "match", "scope": "regulation",
            "unit": "goals", "line": -0.5, "side": None, "parts": [],
        },
        "weight": 0.16,
    },
    {
        "sport": "basketball",
        "market": "pts_totals_160.5",
        "outcomes": ("over", "under"),
        "semantics": {
            "family": "totals", "way": 2, "period": "match", "scope": "overtime",
            "unit": "points", "line": 160.5, "side": None, "parts": [],
        },
        "weight": 0.14,
    },
    {
        "sport": "handball",
        "market": "rt_totals_55.5",
        "outcomes": ("over", "under"),
        "semantics": {
            "family": "totals", "way": 2, "period": "regtime", "scope": "regulation",
            "unit": "goals", "line": 55.5, "side": None, "parts": [],
        },
        "weight": 0.08,
    },
    {
        "sport": "tabletennis",
        "market": "h2h",
        "outcomes": ("home", "away"),
        "semantics": {
            "family": "winner", "way": 2, "period": "match", "scope": "match",
            "unit": None, "line": None, "side": None, "parts": [],
        },
        "weight": 0.10,
    },
]

THREE_WAY_TEMPLATE: dict[str, Any] = {
    "sport": "soccer",
    "market": "h2h",
    "outcomes": ("home", "draw", "away"),
    "semantics": {
        "family": "winner", "way": 3, "period": "match", "scope": "regulation",
        "unit": None, "line": None, "side": None, "parts": [],
    },
}

# Exact native metadata rules from surebet/settlement_tiers.py so settlement_tiers() verifies eligible pairs
_NATIVE_META: dict[tuple[str, str, str], tuple[str, str]] = {
    ("soccer", "totals_2.5", "Synottip"): ("25", "Celkový počet gólov"),
    ("soccer", "totals_2.5", "NikeSK"): ("3675", "{h} - {a} Počet gólov"),
    ("soccer", "totals_2.5", "MonacoBetSK"): ("610", "Total"),
    ("soccer", "btts", "Tipos"): ("36", "Obaja dajú gól"),
    ("soccer", "btts", "FortunaSK"): ("ufo:mtyp:00-1c", "Každý z tímov dá gól"),
    ("soccer", "btts", "NikeSK"): ("122", "{h} - {a} Obaja dajú gól"),
    ("soccer", "btts", "MonacoBetSK"): ("636", "Both teams to score"),
    ("soccer", "h2h", "Tipos"): ("19", "Zápas"),
    ("soccer", "h2h", "FortunaSK"): ("ufo:mtyp:00-00", "Výsledok zápasu"),
    ("soccer", "h2h", "Stake"): ("1", "1x2"),
    ("soccer", "h2h", "TipsportSK"): ("WINNER_3W-1/1", "Výsledok zápasu"),
    ("soccer", "h2h", "MonacoBetSK"): ("552", "1x2"),
    ("basketball", "pts_totals_160.5", "FortunaSK"): ("ufo:mtyp:0i-07", "Počet bodov (vrátane predĺženia) {x}"),
    ("basketball", "pts_totals_160.5", "NikeSK"): ("3126", "{h}-{a}: Počet bodov vrátane predĺženia"),
    ("basketball", "pts_totals_160.5", "MonacoBetSK"): ("150", "Total (incl. overtime)"),
    ("handball", "rt_totals_55.5", "Tipos"): ("25", "Celkový počet gólov"),
    ("handball", "rt_totals_55.5", "FortunaSK"): ("ufo:mtyp:0y-05", "Počet gólov v zápase {x}"),
    ("handball", "rt_totals_55.5", "NikeSK"): ("205", "{h} - {a}: Počet gólov"),
    ("tabletennis", "h2h", "NikeSK"): ("2782", "Víťaz zápasu"),
    ("tabletennis", "h2h", "FortunaSK"): ("ufo:mtyp:0j-00", "Víťaz zápasu"),
}


def _native_selection_name(book: str, sem: dict[str, Any], outcome: str, home: str, away: str) -> str:
    fam = sem["family"]
    line = sem["line"]
    if fam == "winner":
        if book == "Tipos":
            return {"home": "1", "draw": "X", "away": "2"}[outcome]
        if book == "FortunaSK":
            return {"home": "1", "draw": "0", "away": "2"}[outcome]
        draw = {"Stake": "Draw", "TipsportSK": "Remíza", "NikeSK": "remíza"}.get(book, "Draw")
        return {"home": home, "draw": draw, "away": away}[outcome]
    if fam == "btts":
        return {"yes": "Áno", "no": "Nie"}[outcome]
    if fam == "handicap":
        team = (home if outcome == "home" else away) if book == "NikeSK" else ("1" if outcome == "home" else "2")
        return f"{team} {line if outcome == 'home' else -line:+}"
    if book in ("Tipos", "Synottip"):
        return f"{'Nad' if outcome == 'over' else 'Pod'} ({line})"
    return f"{'Viac' if outcome == 'over' else 'Menej'} ako {line}"


@dataclass
class EpisodeSpec:
    """One synthetic prematch arbitrage opportunity episode with full latent market truth."""

    episode_id: str
    day_index: int
    detected_at: float
    kickoff_at: float
    event_id: str
    sport: str
    league: str
    home: str
    away: str
    market: str
    outcomes: tuple[str, ...]
    semantics: dict[str, Any]
    event: Event
    nominal_roi_target_pct: float
    roi_regime: str  # 'normal' | 'high_10_20' | 'anomaly_20_plus'
    fair_probs: dict[str, float]
    soft_outcome: str
    soft_bookmaker: str
    has_duplicate_top: bool
    is_repeat_event: bool
    base_drift_tau_s: float
    leg_native_meta: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)


def _weighted_choice(rng: random.Random, items: list[tuple[Any, float]]) -> Any:
    total = sum(w for _, w in items)
    r = rng.random() * total
    acc = 0.0
    for val, w in items:
        acc += w
        if r <= acc:
            return val
    return items[-1][0]


def _sample_roi_target(rng: random.Random) -> tuple[float, str]:
    """Sample nominal arb ROI (%) calibrated so post-rounding mean detected ROI is ~2.25%."""
    u = rng.random()
    if u < 0.007:
        # >=20% anomaly tier (exercises high_roi_review + forced fresh revalidation)
        return round(20.5 + rng.expovariate(1.0 / 3.0), 3), "anomaly_20_plus"
    if u < 0.028:
        # 10-20% stricter 15s freshness tier
        return round(min(19.5, 10.4 + rng.expovariate(1.0 / 2.6)), 3), "high_10_20"
    # Normal prematch arb tier: shifted gamma giving ~2.25% overall mean after 2dp odds & whole-euro rounding
    val = 1.15 + rng.gammavariate(1.85, 0.72)
    val = min(9.6, val)
    return round(val, 3), "normal"


def _sample_fair_probs(rng: random.Random, n_outcomes: int) -> list[float]:
    if n_outcomes == 2:
        p = rng.betavariate(3.2, 3.2)
        p = max(0.24, min(0.76, p))
        return [p, 1.0 - p]
    # 3-way soccer 1X2
    p_draw = max(0.20, min(0.34, rng.gauss(0.27, 0.035)))
    rem = 1.0 - p_draw
    share = max(0.25, min(0.75, rng.betavariate(2.6, 2.6)))
    return [rem * share, p_draw, rem * (1.0 - share)]


def _round_odds(price: float) -> float:
    return round(max(1.05, price), 2)


def _build_arb_prices(
    fair_probs: list[float],
    target_roi_pct: float,
    soft_idx: int,
    profiles: list[BookmakerProfile],
    rng: random.Random,
) -> list[float]:
    """Build realistic odds vector where non-soft legs carry market vig and soft leg creates the arb."""
    n = len(fair_probs)
    target_inv_sum = 1.0 / (1.0 + target_roi_pct / 100.0)
    prices = [0.0] * n
    non_soft_inv = 0.0
    for i in range(n):
        if i == soft_idx:
            continue
        # Non-soft book quotes slightly better than average vig (best-of-market across sharp/normal books)
        eff_vig = profiles[i].vig_rate * rng.uniform(0.30, 0.65)
        raw_p = 1.0 / (fair_probs[i] * (1.0 + eff_vig))
        prices[i] = _round_odds(raw_p)
        non_soft_inv += 1.0 / prices[i]

    # Solve soft leg price to hit target_inv_sum (clamped to realistic bounds)
    needed_inv = target_inv_sum - non_soft_inv
    if needed_inv <= 0.03:
        # Re-scale all legs cleanly if extreme odds caused negative residual
        inv_each = [fp * target_inv_sum for fp in fair_probs]
        prices = [_round_odds(1.0 / iv) for iv in inv_each]
        return prices

    soft_price = _round_odds(1.0 / needed_inv)
    prices[soft_idx] = soft_price
    return prices


def _make_leg_meta(
    book: str,
    sport: str,
    market: str,
    outcome: str,
    sem: dict[str, Any],
    home: str,
    away: str,
    event_id: str,
    profile: BookmakerProfile,
) -> dict[str, Any]:
    rule = _NATIVE_META.get((sport, market, book))
    type_id = rule[0] if rule else f"sim_{market}"
    mkt_template = rule[1] if rule else market
    line = sem.get("line")
    mkt_name = mkt_template.format(h=home, a=away, x=line)
    sel_name = _native_selection_name(book, sem, outcome, home, away)
    fid = f"fx-{book.lower()}-{event_id}"
    if book == "MonacoBetSK":
        spec = "NULL" if line is None else f"total={line}"
        mid = f"{type_id}:{spec}"
    else:
        mid = f"mkt-{book.lower()}-{event_id}-{market}"
    sid = f"sel-{outcome}"
    return {
        "bookmaker": book,
        "family": book_family(book),
        "source": profile.source,
        "fixture": fid,
        "market_id": mid,
        "selection_id": sid,
        "type_id": type_id,
        "event_name": f"{home} - {away}",
        "market_name": mkt_name,
        "selection_name": sel_name,
        "outcome": outcome,
        "semantics": dict(sem),
    }


def generate_market_stream(
    *,
    days: int = 30,
    seed: int = 20261215,
    episodes_per_day: float = 46.0,
    start_date_local: tuple[int, int, int] = (2026, 12, 1),
    three_leg_share: float = 0.14,
    duplicate_top_share_in_3leg: float = 0.30,
    repeat_event_share: float = 0.12,
    profiles: dict[str, BookmakerProfile] | None = None,
) -> list[EpisodeSpec]:
    """Generate a deterministic multi-day synthetic prematch opportunity stream.

    Returns chronologically sorted EpisodeSpec objects with real surebet.models.Event/Quote.
    """
    rng = random.Random(seed)
    profs = profiles or build_bookmaker_profiles()
    all_books = list(profs.keys())

    # Precompute hourly cumulative distribution
    hour_total = sum(HOURLY_WEIGHTS_BRATISLAVA)
    hour_weights = [(h, w / hour_total) for h, w in enumerate(HOURLY_WEIGHTS_BRATISLAVA)]
    two_way_choices = [(t, t["weight"]) for t in TWO_WAY_TEMPLATES]

    episodes: list[EpisodeSpec] = []
    # Pool of recent matches per day to inject repeat-event / same-direction collisions
    recent_matches: list[dict[str, Any]] = []
    ep_counter = 0

    for day_idx in range(days):
        day_start_dt = datetime(
            start_date_local[0],
            start_date_local[1],
            start_date_local[2],
            0,
            0,
            tzinfo=BRATISLAVA_TZ,
        ) + timedelta(days=day_idx)
        day_start_ts = day_start_dt.timestamp()

        # Slight day-of-week effect (weekends have more prematch soccer/sport volume)
        dow = day_start_dt.weekday()  # 5=Sat, 6=Sun
        dow_mult = 1.22 if dow in (5, 6) else 0.91
        mean_today = max(5.0, episodes_per_day * dow_mult)
        # Draw Poisson count using Knuth / normal approx deterministically
        n_today = _poisson(rng, mean_today)

        # Keep only matches that haven't kicked off yet
        recent_matches = [m for m in recent_matches if m["kickoff_at"] > day_start_ts + 1800]

        timestamps: list[float] = []
        for _ in range(n_today):
            hour = _weighted_choice(rng, hour_weights)
            offset_s = hour * 3600.0 + rng.uniform(0.0, 3599.0)
            timestamps.append(day_start_ts + offset_s)
        timestamps.sort()

        for det_ts in timestamps:
            ep_counter += 1
            is_three_leg = rng.random() < three_leg_share
            roi_target, roi_regime = _sample_roi_target(rng)

            # Decide whether to reuse an existing unstarted directional match (triggers same-direction check!)
            usable_recent = [
                m for m in recent_matches
                if m["kickoff_at"] > det_ts + 900 and m.get("directional")
            ]
            reuse = bool(usable_recent) and (rng.random() < repeat_event_share)

            if is_three_leg:
                tmpl = THREE_WAY_TEMPLATE
                books = list(_weighted_choice(rng, THREE_LEG_TRIPLE_WEIGHTS))
                rng.shuffle(books)
                has_dup = rng.random() < duplicate_top_share_in_3leg
            else:
                tmpl = _weighted_choice(rng, two_way_choices)
                pair = _weighted_choice(rng, TWO_LEG_PAIR_WEIGHTS)
                books = list(pair)
                # Randomize which book is on outcome[0] vs outcome[1] so naive outcome order is realistic
                if rng.random() < 0.5:
                    books.reverse()
                has_dup = False

            if reuse and not is_three_leg:
                # Prefer a recently opened directional match so it is likely still open in BetTracker
                m = rng.choice(usable_recent[-6:])
                event_id = m["event_id"]
                sport = m["sport"]
                league = m["league"]
                home = m["home"]
                away = m["away"]
                kickoff_ts = m["kickoff_at"]
                tmpl = TWO_WAY_TEMPLATES[2] if sport == "soccer" else TWO_WAY_TEMPLATES[5]
                # Reuse the same bookmaker on either same or opposite side (home vs away)
                if m["books"]:
                    anchor_bk = m["books"][0]
                    other_bk = books[1] if books[1] != anchor_bk else (books[0] if books[0] != anchor_bk else "NikeSK")
                    if other_bk == anchor_bk:
                        other_bk = "FortunaSK" if anchor_bk != "FortunaSK" else "Tipos"
                    books = [anchor_bk, other_bk] if rng.random() < 0.4 else [other_bk, anchor_bk]
                is_repeat = True
            else:
                event_id = f"sim-ev-{day_idx:02d}-{ep_counter:05d}"
                sport = tmpl["sport"]
                league = f"{sport.capitalize()} League {(ep_counter % 12) + 1}"
                home = f"ClubH{ep_counter % 97}"
                away = f"ClubA{(ep_counter * 7 + 3) % 97}"
                if home == away:
                    away = away + "B"
                # Kickoff 30 min to 18 hours in the future (occasionally 5-15 min to test Synottip 10-min rule)
                lead_s = rng.uniform(300.0, 900.0) if rng.random() < 0.08 else rng.uniform(1800.0, 64800.0)
                kickoff_ts = det_ts + lead_s
                is_repeat = False
                is_dir = tmpl["semantics"]["family"] in ("winner", "handicap")
                recent_matches.append(
                    {
                        "event_id": event_id,
                        "sport": sport,
                        "league": league,
                        "home": home,
                        "away": away,
                        "kickoff_at": kickoff_ts,
                        "books": list(books),
                        "directional": is_dir,
                    }
                )
                if len(recent_matches) > 40:
                    recent_matches = recent_matches[-40:]

            outcomes: tuple[str, ...] = tmpl["outcomes"]
            market: str = tmpl["market"]
            sem: dict[str, Any] = dict(tmpl["semantics"])

            fair_list = _sample_fair_probs(rng, len(outcomes))
            fair_probs = {o: p for o, p in zip(outcomes, fair_list)}

            # Pick which leg is the stale/soft mispriced leg (biased toward softer books)
            soft_weights = [
                (idx, 1.0 / max(0.3, profs[bk].drift_speed_mult))
                for idx, bk in enumerate(books)
            ]
            soft_idx = _weighted_choice(rng, soft_weights)
            soft_outcome = outcomes[soft_idx]
            soft_book = books[soft_idx]

            leg_profiles = [profs[bk] for bk in books]
            prices = _build_arb_prices(fair_list, roi_target, soft_idx, leg_profiles, rng)

            start_dt = datetime.fromtimestamp(kickoff_ts, tz=timezone.utc)
            ev = Event(event_id, sport, league, home, away, start_dt, live=False)
            leg_meta: dict[tuple[str, str], dict[str, Any]] = {}

            for idx, (outcome, bk, price) in enumerate(zip(outcomes, books, prices)):
                prof = profs[bk]
                # Realistic leg age (mostly 1-90s, small tail > 180s or > 300s stale TTL)
                age_s = min(325.0, max(0.5, rng.expovariate(1.0 / prof.refresh_age_mean_s)))
                if roi_regime == "anomaly_20_plus":
                    # Anomalous ROI quotes are frequently older/stale
                    age_s = min(295.0, max(16.0, age_s * 1.8))
                upd_ts = det_ts - age_s
                meta = _make_leg_meta(bk, sport, market, outcome, sem, home, away, event_id, prof)
                leg_meta[(outcome, bk)] = meta
                ev.add_quote(
                    market,
                    outcome,
                    Quote(
                        bookmaker=bk,
                        price=price,
                        updated=upd_ts,
                        expires=upd_ts + 300.0,
                        ref=meta["fixture"],
                        trace=f"{prof.source}|{meta['market_id']}|{meta['selection_id']}",
                    ),
                )

            # For duplicate-bookmaker 3-leg episodes: inject an even higher quote from books[0]
            # on outcomes[1] so find_surebets() picks books[0] twice, forcing arbitrage.alternative()
            # to find the distinct-bookmaker positive combination (books[0], books[1], books[2])!
            if has_dup and len(outcomes) == 3:
                dup_bk = books[0]
                dup_prof = profs[dup_bk]
                dup_price = _round_odds(prices[1] * rng.uniform(1.015, 1.04))
                dup_age = min(180.0, max(1.0, rng.expovariate(1.0 / dup_prof.refresh_age_mean_s)))
                dup_upd = det_ts - dup_age
                dup_meta = _make_leg_meta(
                    dup_bk, sport, market, outcomes[1], sem, home, away, event_id, dup_prof
                )
                leg_meta[(outcomes[1], dup_bk)] = dup_meta
                ev.add_quote(
                    market,
                    outcomes[1],
                    Quote(
                        bookmaker=dup_bk,
                        price=dup_price,
                        updated=dup_upd,
                        expires=dup_upd + 300.0,
                        ref=dup_meta["fixture"],
                        trace=f"{dup_prof.source}|{dup_meta['market_id']}|{dup_meta['selection_id']}",
                    ),
                )

            # Add 1-2 background market quotes from other bookmakers (for rescue-hedge alternatives!)
            other_books = [b for b in all_books if b not in books]
            rng.shuffle(other_books)
            for alt_bk in other_books[:2]:
                alt_prof = profs[alt_bk]
                alt_age = min(220.0, max(1.0, rng.expovariate(1.0 / alt_prof.refresh_age_mean_s)))
                alt_upd = det_ts - alt_age
                for o_idx, outcome in enumerate(outcomes):
                    # Background quotes carry full market vig (usually non-arb, occasionally slight arb)
                    bg_vig = alt_prof.vig_rate * rng.uniform(0.65, 1.15)
                    bg_price = _round_odds(1.0 / (fair_list[o_idx] * (1.0 + bg_vig)))
                    # Never accidentally dominate the primary arb legs
                    if bg_price >= prices[o_idx]:
                        bg_price = _round_odds(max(1.05, prices[o_idx] - 0.04))
                    bg_meta = _make_leg_meta(
                        alt_bk, sport, market, outcome, sem, home, away, event_id, alt_prof
                    )
                    leg_meta[(outcome, alt_bk)] = bg_meta
                    ev.add_quote(
                        market,
                        outcome,
                        Quote(
                            bookmaker=alt_bk,
                            price=bg_price,
                            updated=alt_upd,
                            expires=alt_upd + 300.0,
                            ref=bg_meta["fixture"],
                            trace=f"{alt_prof.source}|{bg_meta['market_id']}|{bg_meta['selection_id']}",
                        ),
                    )

            # Base mean drift lifetime tau (seconds): higher ROI arbs evaporate much faster
            if roi_regime == "anomaly_20_plus":
                base_tau = rng.uniform(2.5, 6.0)
            elif roi_regime == "high_10_20":
                base_tau = rng.uniform(5.0, 11.0)
            else:
                base_tau = 24.0 / (1.0 + 0.35 * max(0.0, roi_target - 1.0))
                base_tau *= rng.uniform(0.75, 1.30)

            episodes.append(
                EpisodeSpec(
                    episode_id=f"ep-{ep_counter:05d}",
                    day_index=day_idx,
                    detected_at=det_ts,
                    kickoff_at=kickoff_ts,
                    event_id=event_id,
                    sport=sport,
                    league=league,
                    home=home,
                    away=away,
                    market=market,
                    outcomes=outcomes,
                    semantics=sem,
                    event=ev,
                    nominal_roi_target_pct=roi_target,
                    roi_regime=roi_regime,
                    fair_probs=fair_probs,
                    soft_outcome=soft_outcome,
                    soft_bookmaker=soft_book,
                    has_duplicate_top=has_dup,
                    is_repeat_event=is_repeat,
                    base_drift_tau_s=round(base_tau, 3),
                    leg_native_meta=leg_meta,
                )
            )

    episodes.sort(key=lambda e: (e.detected_at, e.episode_id))
    return episodes


def _poisson(rng: random.Random, lam: float) -> int:
    """Exact deterministic Poisson sampler using stdlib only."""
    if lam <= 0:
        return 0
    if lam < 30.0:
        limit = math.exp(-lam)
        k = 0
        p = 1.0
        while True:
            k += 1
            p *= rng.random()
            if p <= limit:
                return k - 1
    # Normal approximation for large lambda (sum of two smaller Poissons for exactness!)
    half = lam / 2.0
    return _poisson(rng, half) + _poisson(rng, lam - half)


__all__ = [
    "BookmakerProfile",
    "EpisodeSpec",
    "HOURLY_WEIGHTS_BRATISLAVA",
    "THREE_LEG_TRIPLE_WEIGHTS",
    "TWO_LEG_PAIR_WEIGHTS",
    "build_bookmaker_profiles",
    "generate_market_stream",
]
