"""Read-only Unclassified Market Value Prioritizer (Idea #13).

Analyzes collected raw/unclassified market families (`Market.semantics is None`) across
bookmakers and produces a deterministic, ranked engineering backlog for future
adapter-mapping, settlement-audit, and prefill work.

Core invariants:
- Strictly preserves "Collect all, classify few": NEVER promotes unclassified markets
  into arbitrage calculation, NEVER synthesizes `Semantics`, NEVER triggers `/api/arb`
  or revalidation, and NEVER mutates `Hub`, `OddsStore`, `Snapshot`, `ReviewQueue`,
  `MatchStore`, or `arb_history`.
- Strictly read-only SQLite access (`?mode=ro` + `PRAGMA query_only = ON`, using
  `immutable=1` when no `-wal`/`-shm` sidecar exists so zero WAL/SHM files are created
  on read-only snapshots).
- Honest sample sizes (`sample_size` + `low_sample_warning` on low N) and missing
  metrics represented as `None`, never fabricated as `0`.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import statistics
import time
import unicodedata
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import identity as identity_mod
from .. import match_store, settlement_rules, settlement_tiers
from ..arbitrage import book_family
from ..ingestion import bridge
from ..ingestion.contract import CLOCK_AHEAD_SEC, OPEN, Fixture, Market, market_confirmed_at
from ..ingestion.overlap import PROVENANCE_ALL, PROVENANCE_VERIFIED
from ..matcher import resolve_verified
from . import compare, confidence

_PROVENANCE_DIAGNOSTIC = PROVENANCE_ALL - PROVENANCE_VERIFIED

POLICY_ID = "collect_all_classify_few"
POLICY_NOTE = (
    "Collect all, classify few — read-only engineering backlog prioritization only. "
    "Unclassified markets are never promoted into arbitrage calculation or publication."
)

DEFAULT_FRESH_THRESHOLD_SEC = 30.0
DEFAULT_LOW_SAMPLE_THRESHOLD = 10
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
OVERLAP_SATURATION_EVENTS = 20.0
BOOKMAKER_FAMILY_TARGET = 6.0
SINGLE_BOOK_READINESS_DAMPENER = 0.2
START_BUCKET_SEC = 300

DEFAULT_SCORING_WEIGHTS: dict[str, float] = {
    "overlap": 0.35,
    "bookmaker_count": 0.20,
    "freshness": 0.15,
    "identity": 0.15,
    "prefill": 0.15,
}

# Prefill support tiers grounded in tools/prefill.py + surebet/inspector/arb.py +
# surebet/ingestion/deeplink.py. Generic unclassified market support distinguishes
# full/generic prefill vs allowlist-only/1X2-only restrictions.
PREFILL_CAPABILITIES: dict[str, dict[str, Any]] = {
    "FortunaSK": {
        "supported": True,
        "tier": "direct_betslip",
        "note": "Generic PREMATCH UFO betslip URL prefill + event URL + HUD (arb.py / tools/prefill.py).",
    },
    "NikeSK": {
        "supported": True,
        "tier": "direct_betslip",
        "note": "Generic PREMATCH numeric betId/selectionCode URL prefill + event URL + HUD.",
    },
    "Tipos": {
        "supported": True,
        "tier": "assisted_dom",
        "note": "Event URL + assisted DOM/HUD pick beyond 1X2 when market/selection labels match.",
    },
    "TipsportSK": {
        "supported": True,
        "tier": "guest_hud",
        "note": "Isolated guest browser HUD pick using exact native selection label + IDs.",
    },
    "Synottip": {
        "supported": False,
        "tier": "limited_1x2_only",
        "note": "tools/prefill.py checked_pick restricts Synottip to type_id=19 (Zápas) only; new markets unsupported.",
    },
    "Stake": {
        "supported": False,
        "tier": "limited_allowlist",
        "note": "tools/prefill.py guest_target restricts Stake to 9 hardcoded templates; new markets need allowlist work.",
    },
    "DOXXbet": {
        "supported": False,
        "tier": "unsupported",
        "note": "No verified event link or betslip prefill support.",
    },
    "MonacoBetSK": {
        "supported": False,
        "tier": "unsupported",
        "note": "No verified prefill route in tools/prefill.py.",
    },
    "Bet365": {
        "supported": False,
        "tier": "unsupported",
        "note": "No verified prefill route in tools/prefill.py.",
    },
}

_SPORTS_WITH_OVERTIME = frozenset({"icehockey", "basketball", "handball", "esports"})
_SPORTS_INDIVIDUAL = frozenset({"tennis", "tabletennis"})
_STATS_TOPICS = frozenset({
    "corners_total", "corners_handicap", "corners",
    "cards_total", "cards",
    "shots_on_target", "shots",
    "fouls", "offsides",
    "aces", "double_faults",
})
_PLAYER_TOPICS = frozenset({"goalscorer"})

# Ordered period detection rules (applied to diacritic-stripped lowercase text).
# Backlog clustering hint ONLY — never semantic classification for arbitrage.
_PERIOD_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("half1", "1st Half", re.compile(r"\b(?:1\.?\s*pol(?:cas|c)?|1st\s+half|first\s+half|1h)\b")),
    ("half2", "2nd Half", re.compile(r"\b(?:2\.?\s*pol(?:cas|c)?|2nd\s+half|second\s+half|2h)\b")),
    ("period1", "1st Period", re.compile(r"\b(?:1\.?\s*tret(?:ina)?|1st\s+period|p1)\b")),
    ("period2", "2nd Period", re.compile(r"\b(?:2\.?\s*tret(?:ina)?|2nd\s+period|p2)\b")),
    ("period3", "3rd Period", re.compile(r"\b(?:3\.?\s*tret(?:ina)?|3rd\s+period|p3)\b")),
    ("quarter1", "1st Quarter", re.compile(r"\b(?:1\.?\s*(?:stvrt(?:ina)?|st)|1st\s+quarter|q1)\b")),
    ("quarter2", "2nd Quarter", re.compile(r"\b(?:2\.?\s*(?:stvrt(?:ina)?|st)|2nd\s+quarter|q2)\b")),
    ("quarter3", "3rd Quarter", re.compile(r"\b(?:3\.?\s*(?:stvrt(?:ina)?|st)|3rd\s+quarter|q3)\b")),
    ("quarter4", "4th Quarter", re.compile(r"\b(?:4\.?\s*(?:stvrt(?:ina)?|st)|4th\s+quarter|q4)\b")),
    ("set1", "1st Set", re.compile(r"\b(?:1\.?\s*set|1st\s+set|set\s*1)\b")),
    ("set2", "2nd Set", re.compile(r"\b(?:2\.?\s*set|2nd\s+set|set\s*2)\b")),
    ("set3", "3rd Set", re.compile(r"\b(?:3\.?\s*set|3rd\s+set|set\s*3)\b")),
    ("overtime", "Incl. OT", re.compile(
        r"\b(?:vratane\s+predl|vr\.?\s*predl|do\s+rozhodnutia|incl\.?\s*overtime|including\s+overtime|with\s+overtime)\b"
    )),
)

# Ordered bilingual (SK + EN) topic clustering patterns for engineering backlog grouping.
# Backlog clustering ONLY — never market classification or settlement equivalence.
_TOPIC_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("ht_ft", "Halftime / Fulltime", re.compile(
        r"\b(?:polcas\s*/\s*zapas|half\s*time\s*/\s*full\s*time|halftime\s*/\s*fulltime|ht\s*/\s*ft)\b"
    )),
    ("correct_score", "Correct Score", re.compile(
        r"\b(?:presn\w*\s+vysled\w*|correct\s+score|exact\s+score)\b"
    )),
    ("corners_handicap", "Corners Handicap", re.compile(
        r"(?=.*\b(?:rohy|rohov(?:ych|e|y)?|corner\w*)\b)(?=.*\b(?:handicap|hendikep|spread|ah)\b)"
    )),
    ("corners_total", "Corners Total", re.compile(
        r"\b(?:pocet\s+rohov|rohy|rohov(?:ych|e|y)?|total\s+corners|corners?)\b"
    )),
    ("cards_total", "Cards / Bookings", re.compile(
        r"\b(?:zlt\w*\s+kart\w*|cerven\w*\s+kart\w*|pocet\s+kariet|kariet|kart(?:y|a|u|ami|ach)|yellow\s+cards?|red\s+cards?|total\s+cards?|booking\w*)\b"
    )),
    ("goalscorer", "Goalscorer / Player Prop", re.compile(
        r"\b(?:strel(?:ec|ci|cov|ca)\w*|goalscorer|anytime\s+scorer|first\s+scorer|player\s+to\s+score|da\s+gol\s+hrac)\b"
    )),
    ("shots_on_target", "Shots on Target", re.compile(
        r"\b(?:strel(?:y|a|u)\s+na\s+bran\w*|striel\s+na\s+bran\w*|shots?\s+on\s+(?:target|goal))\b"
    )),
    ("shots", "Total Shots", re.compile(
        r"\b(?:pocet\s+striel|striel|strel(?:y|a|u|ami|ach)|total\s+shots|shots?)\b"
    )),
    ("fouls", "Fouls", re.compile(r"\b(?:faul(?:y|ov|u|ami|ach)?|fouls?)\b")),
    ("offsides", "Offsides", re.compile(r"\b(?:ofsajd\w*|offsides?)\b")),
    ("odd_even", "Odd / Even", re.compile(
        r"\b(?:parn\w*\s*/\s*neparn\w*|parny|neparny|odd\s*/\s*even|odd\s+or\s+even)\b"
    )),
    ("clean_sheet", "Clean Sheet / Win to Nil", re.compile(
        r"\b(?:cist\w*\s+konto|vyhr\w*\s+na\s+nulu|na\s+nulu|clean\s+sheet|win\s+to\s+nil)\b"
    )),
    ("winning_margin", "Winning Margin", re.compile(
        r"\b(?:vitazn\w*\s+rozdiel|o\s+kolko|winning\s+margin|margin\s+of\s+victory)\b"
    )),
    ("first_to_score", "First Team to Score", re.compile(
        r"\b(?:prv\w*\s+gol|kto\s+da\s+prv\w*|first\s+(?:team\s+to\s+score|goal))\b"
    )),
    ("tiebreak", "Tiebreak", re.compile(r"\b(?:tie\s*-?\s*break|tajbrejk)\b")),
    ("aces", "Aces", re.compile(r"\b(?:pocet\s+es|es\s+v\s+zapase|esa|total\s+aces|aces?)\b")),
    ("double_faults", "Double Faults", re.compile(r"\b(?:dvojchyb\w*|double\s+faults?)\b")),
    ("double_chance", "Double Chance", re.compile(r"\b(?:dvojtip|dvojita\s+sanca|double\s+chance)\b")),
    ("draw_no_bet", "Draw No Bet", re.compile(r"\b(?:bez\s+remizy|draw\s+no\s+bet|dnb)\b")),
    ("btts", "Both Teams to Score", re.compile(
        r"\b(?:obaja\s+daju\s+gol|oba\s+timy\s+(?:daju\s+gol|skoruju)|kazdy\s+z\s+timov\s+da\s+gol|both\s+teams\s+to\s+score|btts)\b"
    )),
    ("totals_games", "Total Games", re.compile(r"\b(?:pocet\s+gemov|total\s+games|games\s+over)\b")),
    ("totals_sets", "Total Sets", re.compile(r"\b(?:pocet\s+setov|total\s+sets)\b")),
    ("totals_points", "Total Points", re.compile(r"\b(?:pocet\s+bodov|poc\.?\s*bodov|total\s+points)\b")),
    ("handicap", "Handicap / Spread", re.compile(r"\b(?:handicap|hendikep|asian\s+handicap|spread)\b")),
    ("totals_goals", "Total Goals", re.compile(r"\b(?:pocet\s+golov|total\s+goals)\b")),
    ("totals", "Total / Over-Under", re.compile(r"\b(?:celkovy\s+pocet|over\s*/\s*under|\btotal\b)\b")),
    ("winner", "Winner / Result", re.compile(r"(?:^\s*zapas\s*$|\b(?:vysledok\s+zapasu|vitaz\s+zapasu|vitaz|winner|1x2|moneyline)\b)")),
)

_LINE_TOKEN_RE = re.compile(r"(?:^|[\s(:])([+-]?\d+(?:[.,]\d+)?)(?=[\s):]|$)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_RAW_STOPWORDS = frozenset({
    "v", "vo", "na", "a", "i", "z", "zo", "s", "so", "do", "od", "po", "pre", "pri",
    "in", "of", "the", "to", "for", "and", "or", "at", "by", "with", "match", "zapas", "zapase",
    "team", "tim",
})


@dataclass(frozen=True, slots=True)
class _FixtureItem:
    member_id: str
    bookmaker: str
    family: str
    source: str
    usable: bool
    fixture: Fixture


@dataclass(slots=True)
class _CandidateAcc:
    market_family_key: str
    family_slug: str
    display_label: str
    sports: set[str]
    raw_labels: set[str]
    bookmakers: set[str]
    bookmaker_families: set[str]
    observation_count: int
    fresh_count: int
    stale_count: int
    unknown_age_count: int
    ages: list[float]
    # event_id -> (status, set of bookmaker families carrying this candidate on this event)
    event_books: dict[str, tuple[str, set[str]]]
    # (bookmaker, type_id, name, note) -> count
    native_types: Counter[tuple[str, str, str, str]]
    # (bookmaker, type_id) -> set of sports
    type_keys: set[tuple[str, str]]


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _clean_text(text: str) -> str:
    return " ".join(_strip_accents(text).casefold().split())


def _replace_participant(text: str, participant: str | None) -> str:
    if not participant or len(participant.strip()) < 3:
        return text
    cleaned_p = _clean_text(participant)
    if len(cleaned_p) < 3:
        return text
    return re.sub(r"(?<!\w)" + re.escape(cleaned_p) + r"(?!\w)", " ", text)


def normalize_raw_market_family(
    sport: str | None,
    name: str,
    type_id: str | None = None,
    *,
    sport_raw: str = "",
    home: str | None = None,
    away: str | None = None,
    note: str | None = None,
) -> tuple[str, str]:
    """Deterministically group raw/unclassified market names into an engineering backlog key.

    Returns `(market_family_key, display_label)`. This is strictly a read-only backlog
    clustering heuristic for prioritization and NEVER implies semantic or settlement equivalence.
    """
    del note  # reserved for future diagnostics; never affects key stability when adapter notes evolve
    sport_norm = _NON_ALNUM_RE.sub("_", _clean_text(sport or "")).strip("_")
    if not sport_norm:
        raw_sp = _NON_ALNUM_RE.sub("_", _clean_text(sport_raw or "")).strip("_")
        sport_norm = f"unmapped_{raw_sp}" if raw_sp else "unmapped"
    sport_title = sport_norm.replace("_", " ").title()

    base = _clean_text(name)
    base = _replace_participant(base, home)
    base = _replace_participant(base, away)
    base = re.sub(r"\{[a-z]\}", " ", base)

    period_slug = ""
    period_label = ""
    for p_slug, p_label, p_re in _PERIOD_RULES:
        if p_re.search(base):
            period_slug, period_label = p_slug, p_label
            break

    topic_slug = ""
    topic_label = ""
    for t_slug, t_label, t_re in _TOPIC_RULES:
        if t_re.search(base):
            topic_slug, topic_label = t_slug, t_label
            break

    if topic_slug:
        family_slug = f"{period_slug}_{topic_slug}" if period_slug else topic_slug
        label_core = f"{period_label} · {topic_label}" if period_label else topic_label
        return f"{sport_norm}:{family_slug}", f"{sport_title}: {label_core}"

    stripped = _LINE_TOKEN_RE.sub(" ", base)
    tokens = [tok for tok in _NON_ALNUM_RE.split(stripped) if tok and tok not in _RAW_STOPWORDS and not tok.isdigit()]
    if not tokens:
        tid_slug = _NON_ALNUM_RE.sub("_", _clean_text(type_id or "")).strip("_") or "unknown"
        family_slug = f"raw_type_{tid_slug[:36]}"
        label_core = (name or "").strip() or f"Raw Type {type_id or 'unknown'}"
        return f"{sport_norm}:{family_slug}", f"{sport_title}: {label_core}"

    slug = "_".join(tokens[:5])[:48].strip("_") or "unknown"
    family_slug = f"{period_slug}_raw_{slug}" if period_slug else f"raw_{slug}"
    clean_disp = " ".join(tokens[:5]).title()
    label_core = f"{period_label} · {clean_disp}" if period_label else clean_disp
    return f"{sport_norm}:{family_slug}", f"{sport_title}: {label_core}"


def prefill_support_for_bookmakers(bookmakers: Iterable[str]) -> dict[str, Any]:
    """Evaluate verified prefill readiness for unclassified/future markets across bookmakers."""
    ordered = sorted({str(b) for b in bookmakers if b})
    supported: list[str] = []
    unsupported: list[str] = []
    by_bookmaker: dict[str, dict[str, Any]] = {}
    for bk in ordered:
        cap = PREFILL_CAPABILITIES.get(bk)
        if cap is None:
            info = {
                "supported": False,
                "tier": "unsupported",
                "note": "No verified prefill capability entry in tools/prefill.py.",
            }
        else:
            info = dict(cap)
        by_bookmaker[bk] = info
        if info["supported"]:
            supported.append(bk)
        else:
            unsupported.append(bk)
    coverage_ratio = round(len(supported) / len(ordered), 4) if ordered else None
    return {
        "supported_bookmakers": supported,
        "unsupported_bookmakers": unsupported,
        "coverage_ratio": coverage_ratio,
        "by_bookmaker": by_bookmaker,
    }


def settlement_evidence_for_family(
    sports: Iterable[str],
    bookmakers: Iterable[str],
    family_slug: str,
    *,
    review_queue_items: int = 0,
) -> dict[str, Any]:
    """Summarize missing settlement evidence for an unclassified market family.

    Never returns `"verified"` for an unclassified market family.
    """
    ordered_books = sorted({str(b) for b in bookmakers if b})
    ordered_sports = sorted({str(s) for s in sports if s})
    rulebook_covered = [bk for bk in ordered_books if book_family(bk) in settlement_rules.RULEBOOKS]
    rulebook_missing = [bk for bk in ordered_books if book_family(bk) not in settlement_rules.RULEBOOKS]

    missing: list[str] = [
        "native_semantics_mapping",
        "settlement_profile_evidence",
        "cross_bookmaker_approval",
    ]
    for bk in rulebook_missing:
        missing.append(f"rulebook_missing:{bk}")

    # Sport- and topic-specific open risks from settlement.RISKS taxonomy
    open_risks: list[str] = []
    if any(sp in _SPORTS_WITH_OVERTIME for sp in ordered_sports) or "overtime" in family_slug:
        open_risks.append("regulation_vs_overtime")
    if any(sp in _SPORTS_INDIVIDUAL for sp in ordered_sports):
        open_risks.extend(["retirement", "player_not_starting", "min_duration"])
    base_topic = family_slug
    for p_slug, _, _ in _PERIOD_RULES:
        prefix = f"{p_slug}_"
        if base_topic.startswith(prefix):
            base_topic = base_topic[len(prefix):]
            break
    if base_topic in _PLAYER_TOPICS:
        for code in ("player_not_starting", "dead_heat"):
            if code not in open_risks:
                open_risks.append(code)
    if base_topic in _STATS_TOPICS:
        open_risks.append("official_stats_source")

    # Check documented postponement windows across participating bookmakers
    windows: set[str | None] = set()
    for bk in ordered_books:
        entry = settlement_tiers._BOOKS.get(bk)
        windows.add(entry[1] if entry is not None else None)
    if len(ordered_books) >= 2 and (None in windows or len(windows) > 1):
        if "postponement" not in open_risks:
            open_risks.append("postponement")

    for risk in open_risks:
        missing.append(f"risk:{risk}")

    # Preserve deterministic order without duplicates
    missing_unique = list(dict.fromkeys(missing))
    status = "partial" if rulebook_covered else "missing"
    return {
        "status": status,
        "missing_items": missing_unique,
        "review_queue_items": int(max(0, review_queue_items)),
        "rulebook_covered_bookmakers": rulebook_covered,
        "rulebook_missing_bookmakers": rulebook_missing,
        "open_risk_factors": open_risks,
    }


def compute_priority_score(
    *,
    overlap_events: int,
    bookmaker_count: int,
    fresh_ratio: float | None,
    verified_events: int,
    ambiguous_events: int,
    unmatched_events: int,
    prefill_coverage_ratio: float | None,
    weights: Mapping[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """Compute transparent 0..100 priority score and exact component breakdown.

    Invariant: `priority_score == round(sum(score_breakdown.values()), 2)`.
    """
    w = dict(DEFAULT_SCORING_WEIGHTS if weights is None else weights)
    w_sum = sum(float(v) for v in w.values())
    if w_sum <= 0 or not math.isfinite(w_sum):
        w = dict(DEFAULT_SCORING_WEIGHTS)
        w_sum = 1.0

    # 1. Overlap frequency (0 when no multi-book matched event carries this family)
    overlap_sub = (
        min(1.0, math.log1p(max(0, overlap_events)) / math.log1p(OVERLAP_SATURATION_EVENTS))
        if overlap_events > 0
        else 0.0
    )
    # 2. Bookmaker breadth (0 for single bookmaker family; linear up to 6 active families)
    book_sub = (
        min(1.0, max(0, bookmaker_count) / BOOKMAKER_FAMILY_TARGET)
        if bookmaker_count >= 2
        else 0.0
    )
    # 3. Freshness (unknown freshness = 0.0; never rewarded without confirmation timestamps)
    fresh_sub = (
        max(0.0, min(1.0, float(fresh_ratio)))
        if fresh_ratio is not None and math.isfinite(fresh_ratio)
        else 0.0
    )
    # 4. Event identity readiness (verified=1.0, ambiguous=0.25, unmatched=0.0)
    total_ev = max(0, verified_events) + max(0, ambiguous_events) + max(0, unmatched_events)
    identity_sub = (
        max(0.0, min(1.0, (max(0, verified_events) + 0.25 * max(0, ambiguous_events)) / total_ev))
        if total_ev > 0
        else 0.0
    )
    # 5. Prefill support coverage across participating bookmakers
    prefill_sub = (
        max(0.0, min(1.0, float(prefill_coverage_ratio)))
        if prefill_coverage_ratio is not None and math.isfinite(prefill_coverage_ratio)
        else 0.0
    )

    # Without real >=2-bookmaker matched overlap, freshness/identity/prefill readiness alone
    # cannot unlock cross-bookmaker value; dampen readiness components so any overlapping
    # multi-bookmaker family outranks single-bookmaker/0-overlap monitoring items.
    readiness_scale = 1.0 if (overlap_events >= 1 and bookmaker_count >= 2) else SINGLE_BOOK_READINESS_DAMPENER

    subs = {
        "overlap": overlap_sub,
        "bookmaker_count": book_sub,
        "freshness": fresh_sub * readiness_scale,
        "identity": identity_sub * readiness_scale,
        "prefill": prefill_sub * readiness_scale,
    }
    breakdown = {
        k: round(100.0 * (float(w.get(k, 0.0)) / w_sum) * subs[k], 2)
        for k in ("overlap", "bookmaker_count", "freshness", "identity", "prefill")
    }
    total = round(sum(breakdown.values()), 2)
    return total, breakdown


def _build_next_step(
    *,
    bookmaker_count: int,
    overlap_events: int,
    sample_size: int,
    low_sample_threshold: int,
    verified_events: int,
    fresh_ratio: float | None,
    rulebook_missing: Sequence[str],
    unsupported_bookmakers: Sequence[str],
    bookmakers: Sequence[str],
) -> str:
    if bookmaker_count < 2 or overlap_events == 0:
        return (
            "Monitor only — single-bookmaker coverage; wait for >=2 bookmaker overlap "
            "on matched events before starting classification work."
        )
    if sample_size < low_sample_threshold:
        return (
            f"Collect more observations (low sample N={sample_size} < {low_sample_threshold} "
            "overlapping events) before prioritizing classification or settlement engineering."
        )
    if verified_events == 0:
        return (
            "Verify event identity mappings across participating bookmakers in MatchStore / "
            "Review Queue before classifying this market family."
        )
    if fresh_ratio is None or fresh_ratio < 0.5:
        return (
            "Improve market-specific confirmation tracking and refresh cadence (low fresh ratio) "
            "before investing in classification rules."
        )
    if rulebook_missing:
        missing_txt = ", ".join(rulebook_missing)
        books_txt = ", ".join(bookmakers)
        return (
            f"Audit official settlement rules for {missing_txt}, document verified native Semantics "
            f"across {books_txt}, and submit proposals to Review Queue."
        )
    if unsupported_bookmakers:
        unsup_txt = ", ".join(unsupported_bookmakers)
        books_txt = ", ".join(bookmakers)
        return (
            f"Document market-specific settlement clauses & verified Semantics for {books_txt}, "
            f"then evaluate prefill support for {unsup_txt}."
        )
    books_txt = ", ".join(bookmakers)
    return (
        f"High-readiness backlog candidate: document market-specific settlement clauses, add verified "
        f"Semantics mapping for {books_txt}, and queue for Review Queue approval."
    )


def _open_sqlite_readonly(path: str | os.PathLike | None) -> sqlite3.Connection | None:
    """Open an existing SQLite file strictly read-only without creating WAL/SHM sidecars."""
    if not path:
        return None
    try:
        abs_path = os.path.abspath(os.fspath(path))
    except TypeError:
        return None
    if not os.path.isfile(abs_path):
        return None
    has_wal = os.path.exists(abs_path + "-wal") or os.path.exists(abs_path + "-shm")
    suffix = "?mode=ro" if has_wal else "?mode=ro&immutable=1"
    uri = "file:" + urllib.parse.quote(abs_path) + suffix
    try:
        con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=2.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.Error:
        return None


def _read_evidence_readonly(path: str | os.PathLike | None, now: float) -> match_store.EvidenceSnapshot | None:
    """Read MatchStore verified evidence strictly read-only without creating WAL/SHM files."""
    if not path:
        return None
    try:
        abs_path = os.path.abspath(os.fspath(path))
    except TypeError:
        return None
    if not os.path.isfile(abs_path):
        return None
    if Path(abs_path + match_store.RECOVERY_MARKER_SUFFIX).exists():
        return None
    con = _open_sqlite_readonly(abs_path)
    if con is None:
        return None
    try:
        con.execute("BEGIN")
        if not match_store._schema_current(con):
            con.execute("ROLLBACK")
            return None
        denied = frozenset(
            r[0]
            for r in con.execute(
                "SELECT scope_key FROM override WHERE scope='pair' "
                "AND verdict='different' AND revoked_at IS NULL"
            )
        )
        records = tuple(
            match_store._evidence_record(r, now)
            for r in con.execute("SELECT * FROM verified_binding")
        )
        con.execute("ROLLBACK")
        return match_store.EvidenceSnapshot(now, True, records, denied)
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return None
    finally:
        con.close()


def _load_review_queue_market_proposals(review_queue: Any) -> list[dict[str, Any]]:
    """Read `market_classification` proposals strictly read-only (zero writes / zero WAL creation)."""
    if review_queue is None:
        return []
    # Support direct list/sequence of proposal dicts (e.g. preloaded fixtures in callers/tests)
    if isinstance(review_queue, (list, tuple)):
        return [dict(r) for r in review_queue if isinstance(r, Mapping) and r.get("category", "market_classification") == "market_classification"]

    db_path: str | os.PathLike | None = None
    if isinstance(review_queue, (str, os.PathLike)):
        db_path = review_queue
    elif hasattr(review_queue, "_path"):
        db_path = getattr(review_queue, "_path")
    elif hasattr(review_queue, "path"):
        db_path = getattr(review_queue, "path")

    if db_path is None:
        return []

    con = _open_sqlite_readonly(db_path)
    if con is None:
        return []
    try:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "review_proposal" not in tables:
            con.execute("ROLLBACK")
            return []
        cols = {r[1] for r in con.execute("PRAGMA table_info(review_proposal)")}
        if not {"proposal_id", "category", "bookmaker", "sport", "native_identifiers_json", "raw_labels_json"}.issubset(cols):
            con.execute("ROLLBACK")
            return []
        rows = con.execute(
            "SELECT proposal_id, bookmaker, sport, native_identifiers_json, raw_labels_json, status "
            "FROM review_proposal WHERE category = 'market_classification'"
        ).fetchall()
        con.execute("ROLLBACK")
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                nat = json.loads(r["native_identifiers_json"] or "{}")
            except ValueError:
                nat = {}
            try:
                raw_l = json.loads(r["raw_labels_json"] or "{}")
            except ValueError:
                raw_l = {}
            out.append({
                "proposal_id": str(r["proposal_id"]),
                "bookmaker": str(r["bookmaker"] or ""),
                "sport": str(r["sport"] or ""),
                "native_identifiers": nat if isinstance(nat, dict) else {},
                "raw_labels": raw_l if isinstance(raw_l, dict) else {},
                "status": str(r["status"] or ""),
            })
        return out
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return []
    finally:
        con.close()


def _index_review_proposals(
    proposals: Sequence[Mapping[str, Any]],
) -> tuple[dict[tuple[str, str, str], set[str]], dict[str, set[str]]]:
    """Index Review Queue market_classification proposals by `(bookmaker, sport, type_id)` and family key."""
    by_type: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    by_family: dict[str, set[str]] = defaultdict(set)
    for idx, p in enumerate(proposals):
        pid = str(p.get("proposal_id") or f"row:{idx}")
        book = str(p.get("bookmaker") or "")
        sport_raw = str(p.get("sport") or "").strip().lower()
        sport = sport_raw or None
        nat = p.get("native_identifiers")
        if not isinstance(nat, Mapping):
            nat = {}
        raw_l = p.get("raw_labels")
        if not isinstance(raw_l, Mapping):
            raw_l = {}
        tid = nat.get("type_id") or p.get("type_id")
        if book and tid is not None and str(tid).strip():
            by_type[(book, sport_raw, str(tid).strip())].add(pid)
        names: list[str] = []
        for key in ("name", "market", "market_name", "label"):
            val = raw_l.get(key)
            if isinstance(val, str) and val.strip():
                names.append(val.strip())
        sample_names = raw_l.get("sample_names")
        if isinstance(sample_names, (list, tuple)):
            for val in sample_names:
                if isinstance(val, str) and val.strip():
                    names.append(val.strip())
        for nm in names:
            fkey, _ = normalize_raw_market_family(sport, nm, str(tid) if tid is not None else None)
            by_family[fkey].add(pid)
    return by_type, by_family


def _hub_clock(hub: Any) -> float:
    clk = getattr(hub, "_clock", None)
    if callable(clk):
        try:
            val = float(clk())
            if math.isfinite(val):
                return val
        except Exception:
            pass
    return time.time()


def _bookmaker_family(hub: Any, bookmaker: str) -> str:
    fam_fn = getattr(hub, "family", None)
    if callable(fam_fn):
        try:
            info = fam_fn(bookmaker)
            if isinstance(info, Mapping) and info.get("family"):
                return str(info["family"])
        except Exception:
            pass
    return book_family(bookmaker)


def _extract_fixtures_readonly(
    hub: Any,
    now: float,
    *,
    include_live: bool = False,
) -> tuple[bool, list[_FixtureItem], list[str]]:
    """Extract deduplicated fixtures per `(bookmaker, fixture.id)` without mutating input stores."""
    if hub is None:
        return False, [], []

    raw_rows: list[tuple[str, str, bool, Fixture]] = []
    scanned_books: set[str] = set()

    try:
        # 1. Hub instance (preferred production path: consistent read-lock Snapshot)
        if hasattr(hub, "snapshot") and hasattr(hub, "lanes") and callable(hub.snapshot):
            with hub.snapshot(now) as snap:
                for book, views in sorted(snap.views.items()):
                    scanned_books.add(book)
                    for view in views:
                        pair = (book, view.source)
                        av = snap.avail.get(pair)
                        why = av[0] if av is not None else None
                        mirrored = snap.owners.get(pair) or ()
                        usable = bool(view.usable and why is None and len(mirrored) <= 1)
                        for fx in view.fixtures:
                            if not include_live and fx.live:
                                continue
                            raw_rows.append((book, view.source, usable, fx))
        # 2. Existing hub.Snapshot (read views directly without mutating snap._by_book)
        elif hasattr(hub, "views") and isinstance(hub.views, Mapping):
            avail = getattr(hub, "avail", None) or {}
            owners = getattr(hub, "owners", None) or {}
            for book, views in sorted(hub.views.items()):
                scanned_books.add(str(book))
                for view in views:
                    pair = (book, view.source)
                    av = avail.get(pair)
                    why = av[0] if av is not None else None
                    mirrored = owners.get(pair) or ()
                    usable = bool(view.usable and why is None and len(mirrored) <= 1)
                    for fx in view.fixtures:
                        if not include_live and fx.live:
                            continue
                        raw_rows.append((str(book), str(view.source), usable, fx))
        # 3. OddsStore instance
        elif hasattr(hub, "catalogue") and hasattr(hub, "sources") and callable(hub.sources):
            lock_fn = getattr(hub, "read_lock", None)
            if callable(lock_fn):
                with lock_fn():
                    books = sorted({pair[0] for pair in hub.catalogue()})
                    for book in books:
                        scanned_books.add(book)
                        for view in hub.sources(book, now):
                            for fx in view.fixtures:
                                if not include_live and fx.live:
                                    continue
                                raw_rows.append((book, view.source, bool(view.usable), fx))
            else:
                books = sorted({pair[0] for pair in hub.catalogue()})
                for book in books:
                    scanned_books.add(book)
                    for view in hub.sources(book, now):
                        for fx in view.fixtures:
                            if not include_live and fx.live:
                                continue
                            raw_rows.append((book, view.source, bool(view.usable), fx))
        # 4. Plain Mapping[bookmaker, Sequence[Fixture]] (pure read-only snapshot dict)
        elif isinstance(hub, Mapping):
            for book, fxs in sorted(hub.items(), key=lambda kv: str(kv[0])):
                bname = str(book)
                scanned_books.add(bname)
                if not isinstance(fxs, Iterable) or isinstance(fxs, (str, bytes)):
                    continue
                for fx in fxs:
                    if not isinstance(fx, Fixture):
                        continue
                    if not include_live and fx.live:
                        continue
                    raw_rows.append((bname, "snapshot", True, fx))
        else:
            return False, [], []
    except Exception:
        return False, [], []

    # Deterministic deduplication per (bookmaker, fixture.id)
    best_by_key: dict[tuple[str, str], tuple[tuple[int, int, float, int, str], _FixtureItem]] = {}
    for book, source, usable, fx in raw_rows:
        if not isinstance(fx, Fixture) or not fx.id:
            continue
        conf = float(fx.confirmed_at) if isinstance(fx.confirmed_at, (int, float)) and math.isfinite(fx.confirmed_at) else 0.0
        # Higher rank wins; source inverted via secondary tie-break for total determinism
        rank_key = (int(usable), int(bool(fx.complete)), conf, len(fx.markets), source)
        item = _FixtureItem(
            member_id=f"{book}:{fx.id}",
            bookmaker=book,
            family=_bookmaker_family(hub, book),
            source=source,
            usable=usable,
            fixture=fx,
        )
        k = (book, fx.id)
        prev = best_by_key.get(k)
        if prev is None:
            best_by_key[k] = (rank_key, item)
        else:
            prev_rk = prev[0]
            # Prefer higher (usable, complete, confirmed_at, market_count); on exact tie prefer lexically smaller source
            if rank_key[:4] > prev_rk[:4] or (rank_key[:4] == prev_rk[:4] and source < prev_rk[4]):
                best_by_key[k] = (rank_key, item)

    items = [v[1] for _, v in sorted(best_by_key.items(), key=lambda kv: kv[0])]
    return True, items, sorted(scanned_books)


def _overlap_provenance_map(overlap_snapshot: Mapping[str, Any] | None) -> dict[str, str]:
    """Return `member_id -> identity_provenance` from a `surebet-overlap/1` snapshot."""
    if not isinstance(overlap_snapshot, Mapping):
        return {}
    books = overlap_snapshot.get("books")
    if not isinstance(books, Mapping):
        return {}
    out: dict[str, str] = {}
    for book, entries in books.items():
        if not isinstance(entries, Mapping):
            continue
        for fid, entry in entries.items():
            if not isinstance(entry, Mapping):
                continue
            prov = entry.get("identity_provenance")
            if isinstance(prov, str) and prov:
                out[f"{book}:{fid}"] = prov
    return out


def _heuristic_candidate_groups(
    items: Sequence[_FixtureItem],
    assigned: set[str],
    denied_pairs: set[tuple[str, str]],
) -> list[tuple[str, ...]]:
    """Conservative diagnostic-only cross-bookmaker event grouping when registry is unavailable.

    Groups ONLY fixtures across >=2 distinct bookmaker families sharing either:
      - an identical Betradar / external reference ID (`compare.LABEL_NS` or shared ref value), OR
      - exact normalized `(sport, live, sorted(home, away), start_bucket_300s)` without identity_conflict.
    Never promotes any group to `verified` without independent proof.
    """
    remaining = [it for it in items if it.member_id not in assigned]
    if len(remaining) < 2:
        return []

    by_id = {it.member_id: it for it in remaining}
    ref_buckets: dict[tuple, list[str]] = defaultdict(list)
    name_buckets: dict[tuple, list[_FixtureItem]] = defaultdict(list)

    for it in remaining:
        fx = it.fixture
        if fx.identity_conflict:
            continue
        # 1. Shared Betradar / external reference ID
        label_ns = compare.LABEL_NS.get(it.bookmaker)
        if label_ns and fx.refs.get(label_ns):
            ref_buckets[("betradar", bool(fx.live), fx.sport or "", str(fx.refs[label_ns]))].append(it.member_id)
        for ns, val in sorted(fx.refs.items()):
            if ns and val and ns != label_ns:
                ref_buckets[("ref", bool(fx.live), fx.sport or "", ns, str(val))].append(it.member_id)
        # 2. Normalized (sport, live, participants) clustered by kickoff window <= START_BUCKET_SEC
        if fx.sport and fx.home and fx.away and fx.start is not None and math.isfinite(fx.start):
            na = identity_mod.exact_name(fx.home)
            nb = identity_mod.exact_name(fx.away)
            if na and nb and na != nb:
                sides = tuple(sorted((na, nb)))
                name_buckets[(bool(fx.live), fx.sport, sides)].append(it)

    used: set[str] = set()
    groups: list[tuple[str, ...]] = []

    def _try_emit(candidate_mids: Sequence[str]) -> None:
        mids = sorted({m for m in candidate_mids if m not in used})
        if len(mids) < 2:
            return
        fams = {by_id[m].family for m in mids}
        if len(fams) < 2 or len(fams) != len(mids):
            return
        if any((a, b) in denied_pairs for i, a in enumerate(mids) for b in mids[i + 1:]):
            return
        starts = [by_id[m].fixture.start for m in mids if by_id[m].fixture.start is not None]
        if len(starts) >= 2 and (max(starts) - min(starts)) > START_BUCKET_SEC:
            return
        groups.append(tuple(mids))
        used.update(mids)

    # Process betradar/ref buckets before name buckets for stability
    for key in sorted(ref_buckets, key=lambda k: (0 if k[0] == "betradar" else 1, k)):
        _try_emit(ref_buckets[key])

    # Time-window clustering on exact normalized participant names (no 300s boundary straddling)
    for key in sorted(name_buckets):
        cluster_items = sorted(
            (it for it in name_buckets[key] if it.member_id not in used),
            key=lambda it: (float(it.fixture.start or 0.0), it.member_id),
        )
        i = 0
        while i < len(cluster_items):
            start0 = float(cluster_items[i].fixture.start or 0.0)
            window = [cluster_items[i].member_id]
            j = i + 1
            while j < len(cluster_items) and float(cluster_items[j].fixture.start or 0.0) - start0 <= START_BUCKET_SEC:
                window.append(cluster_items[j].member_id)
                j += 1
            if len(window) >= 2:
                _try_emit(window)
            i = j
    return groups


def _assign_event_cohorts(
    items: Sequence[_FixtureItem],
    *,
    now: float,
    evidence: Any = None,
    overlap_snapshot: Mapping[str, Any] | None = None,
    verified_cohorts: Sequence[Sequence[str]] | None = None,
    ambiguous_cohorts: Sequence[Sequence[str]] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, ...]]]:
    """Assign each `member_id` to a deterministic `(event_id, identity_status)` pair.

    Returns:
      - `member_event`: `member_id -> (event_id, status)` where status is one of
        `"verified"`, `"ambiguous"`, `"unmatched"`.
      - `cohort_members`: `event_id -> tuple[member_id, ...]`
    """
    by_id = {it.member_id: it for it in items}
    member_event: dict[str, tuple[str, str]] = {}
    cohort_members: dict[str, tuple[str, ...]] = {}
    assigned: set[str] = set()
    ambiguous_singles: set[str] = set()
    denied_pairs: set[tuple[str, str]] = set()
    overlap_prov = _overlap_provenance_map(overlap_snapshot)

    def _register_cohort(mids: Sequence[str], status: str) -> None:
        clean = sorted({m for m in mids if m in by_id and m not in assigned})
        if len(clean) < 2:
            return
        fams = {by_id[m].family for m in clean}
        if len(fams) < 2:
            return
        eid = f"{status}:{'|'.join(clean)}"
        cohort_members[eid] = tuple(clean)
        for m in clean:
            member_event[m] = (eid, status)
            assigned.add(m)

    # 1. Explicit verified cohorts (e.g., passed by caller or test fixture)
    if verified_cohorts:
        for grp in sorted((tuple(sorted(set(g))) for g in verified_cohorts if g)):
            _register_cohort(grp, "verified")

    # 2. Official read-only MatchStore evidence -> resolve_verified + confidence.candidates
    if evidence is not None and getattr(evidence, "available", False):
        for pair_key in getattr(evidence, "denied", ()) or ():
            parts = sorted(p for p in str(pair_key).split("|") if p)
            for i, a in enumerate(parts):
                for b in parts[i + 1:]:
                    denied_pairs.add((a, b))
        by_live_book: dict[bool, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
        for it in items:
            ev = bridge.native_event(it.fixture, it.bookmaker, it.source)
            if ev is not None:
                by_live_book[bool(it.fixture.live)][it.bookmaker].append(ev)

        family_map = {it.bookmaker: it.family for it in items}
        for live, book_evs in sorted(by_live_book.items()):
            sources = [book_evs[b] for b in sorted(book_evs)]
            if len(sources) < 2:
                continue
            try:
                resolved = resolve_verified(sources, evidence=evidence)
            except Exception:
                continue
            for grp in sorted(
                (tuple(sorted(ev.members)) for ev in resolved.confirmed if ev.identity_proof is not None and len(ev.members) >= 2)
            ):
                _register_cohort(grp, "verified")
            for dec in resolved.decisions:
                mids = sorted(set(dec.get("members") or ()))
                if dec.get("outcome") == "distinct":
                    for i, a in enumerate(mids):
                        for b in mids[i + 1:]:
                            denied_pairs.add((a, b))
                elif dec.get("outcome") == "ambiguous":
                    _register_cohort(mids, "ambiguous")
                    ambiguous_singles.update(mids)
            try:
                cand = confidence.candidates(sources, evidence, resolved, family_map, now)
            except Exception:
                cand = None
            if cand is not None:
                for mids, _pairs in sorted(cand.groups, key=lambda g: g[0]):
                    _register_cohort(mids, "ambiguous")
                for mid, alts in sorted(cand.alternatives.items()):
                    if alts:
                        ambiguous_singles.add(mid)
                        ambiguous_singles.update(alts.keys())

    # 3. Explicit ambiguous cohorts
    if ambiguous_cohorts:
        for grp in sorted((tuple(sorted(set(g))) for g in ambiguous_cohorts if g)):
            _register_cohort(grp, "ambiguous")

    # 4. Diagnostic fallback grouping across remaining fixtures
    #    Only promotes a group to "verified" if ALL members carry PROVENANCE_VERIFIED
    #    in an authoritative `surebet-overlap/1` snapshot; otherwise strictly "ambiguous".
    for grp in _heuristic_candidate_groups(items, assigned, denied_pairs):
        all_verified_overlap = bool(overlap_prov) and all(
            overlap_prov.get(m) in PROVENANCE_VERIFIED for m in grp
        )
        _register_cohort(grp, "verified" if all_verified_overlap else "ambiguous")

    # 5. Remaining unassigned fixtures -> single-fixture event (verified/ambiguous from overlap/diag, else unmatched)
    for it in items:
        mid = it.member_id
        if mid in member_event:
            continue
        prov = overlap_prov.get(mid)
        if prov in PROVENANCE_VERIFIED:
            status = "verified"
        elif mid in ambiguous_singles or prov in _PROVENANCE_DIAGNOSTIC:
            status = "ambiguous"
        else:
            status = "unmatched"
        eid = f"{status}:{mid}"
        member_event[mid] = (eid, status)
        cohort_members[eid] = (mid,)

    return member_event, cohort_members


def _empty_payload(
    *,
    available: bool,
    now: float,
    low_sample_threshold: int,
    bookmakers_scanned: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "available": available,
        "generated_at": round(float(now), 3),
        "policy": POLICY_ID,
        "policy_note": POLICY_NOTE,
        "arbitrage_eligible": False,
        "low_sample_threshold": low_sample_threshold,
        "summary": {
            "total_candidates": 0,
            "multi_book_candidates": 0,
            "overlapping_candidates": 0,
            "returned_candidates": 0,
            "total_unclassified_observations": 0,
            "bookmakers_scanned": list(bookmakers_scanned or ()),
        },
        "scoring_weights": dict(DEFAULT_SCORING_WEIGHTS),
        "candidates": [],
    }


def prioritize_unclassified_markets(
    hub: Any,
    *,
    review_queue: Any = None,
    overlap_snapshot: Mapping[str, Any] | None = None,
    registry_path: str | os.PathLike | None = None,
    evidence: Any = None,
    verified_cohorts: Sequence[Sequence[str]] | None = None,
    ambiguous_cohorts: Sequence[Sequence[str]] | None = None,
    arb: Any = None,
    now: float | None = None,
    limit: int = DEFAULT_LIMIT,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    fresh_threshold_sec: float = DEFAULT_FRESH_THRESHOLD_SEC,
    include_live: bool = False,
) -> dict[str, Any]:
    """Rank collected raw/unclassified market families into a strictly read-only engineering backlog.

    Never promotes unclassified markets to arbitrage calculation and never mutates any store,
    snapshot, Review Queue, MatchStore, or `/api/arb` state.
    """
    t_now = _hub_clock(hub) if now is None else float(now)
    if not math.isfinite(t_now):
        t_now = time.time()
    try:
        eff_limit = max(0, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        eff_limit = DEFAULT_LIMIT
    try:
        eff_low_n = max(1, int(low_sample_threshold))
    except (TypeError, ValueError):
        eff_low_n = DEFAULT_LOW_SAMPLE_THRESHOLD
    try:
        eff_fresh_sec = float(fresh_threshold_sec)
        if not math.isfinite(eff_fresh_sec) or eff_fresh_sec <= 0:
            eff_fresh_sec = DEFAULT_FRESH_THRESHOLD_SEC
    except (TypeError, ValueError):
        eff_fresh_sec = DEFAULT_FRESH_THRESHOLD_SEC

    ok, items, scanned_books = _extract_fixtures_readonly(hub, t_now, include_live=include_live)
    if not ok:
        return _empty_payload(available=False, now=t_now, low_sample_threshold=eff_low_n)

    # Optional read-only context from ArbSearch (never calls arb.state() or mutates arb)
    if arb is not None:
        if review_queue is None:
            review_queue = getattr(arb, "review_queue", None)
        if overlap_snapshot is None:
            op = getattr(arb, "overlap_producer", None)
            if op is not None and callable(getattr(op, "latest", None)):
                try:
                    overlap_snapshot = op.latest(now=t_now)
                except Exception:
                    overlap_snapshot = None
        if evidence is None and registry_path is None:
            registry_path = getattr(arb, "registry_path", None)

    eff_evidence = evidence
    if eff_evidence is None and registry_path is not None:
        eff_evidence = _read_evidence_readonly(registry_path, t_now)

    member_event, _cohort_members = _assign_event_cohorts(
        items,
        now=t_now,
        evidence=eff_evidence,
        overlap_snapshot=overlap_snapshot,
        verified_cohorts=verified_cohorts,
        ambiguous_cohorts=ambiguous_cohorts,
    )

    rq_proposals = _load_review_queue_market_proposals(review_queue)
    rq_by_type, rq_by_family = _index_review_proposals(rq_proposals)

    # Aggregate raw/unclassified markets (`m.semantics is None`) strictly read-only
    buckets: dict[str, _CandidateAcc] = {}
    total_unclassified_obs = 0

    # Bound reuse to this request. Notes and freshness belong to each observation,
    # not to the family key (normalize_raw_market_family ignores note).
    clean_label = lru_cache(maxsize=1024)(_clean_text)
    normalize = lru_cache(maxsize=1024)(normalize_raw_market_family)
    for it in items:
        fx = it.fixture
        eid, id_status = member_event[it.member_id]
        fx_sport = (fx.sport or "").strip() or (f"unmapped:{fx.sport_raw}" if fx.sport_raw else "unmapped")
        fx_ttl = float(fx.max_age) if isinstance(fx.max_age, (int, float)) and math.isfinite(fx.max_age) and fx.max_age > 0 else None
        home, away = _clean_text(fx.home or ""), _clean_text(fx.away or "")

        for m in fx.markets:
            # Strictly only unclassified raw markets; classified markets stay out of this backlog.
            if not isinstance(m, Market) or m.semantics is not None:
                continue
            total_unclassified_obs += 1
            # Apply the empty-name fallback before either cache hashes the input.
            name = m.name or ""
            # _replace_participant matches escaped literals in the cleaned label.
            # If either might match, preserve both names and the original order.
            label = clean_label(name)
            mentions_side = (home and home in label) or (away and away in label)
            fkey, display = normalize(
                fx.sport,
                name,
                str(m.type_id or ""),
                sport_raw=str(fx.sport_raw or ""),
                home=fx.home if mentions_side else None,
                away=fx.away if mentions_side else None,
            )
            acc = buckets.get(fkey)
            if acc is None:
                _, _, fslug = fkey.partition(":")
                acc = buckets[fkey] = _CandidateAcc(
                    market_family_key=fkey,
                    family_slug=fslug or fkey,
                    display_label=display,
                    sports=set(),
                    raw_labels=set(),
                    bookmakers=set(),
                    bookmaker_families=set(),
                    observation_count=0,
                    fresh_count=0,
                    stale_count=0,
                    unknown_age_count=0,
                    ages=[],
                    event_books={},
                    native_types=Counter(),
                    type_keys=set(),
                )
            acc.observation_count += 1
            acc.sports.add(fx_sport)
            if m.name and m.name.strip():
                acc.raw_labels.add(m.name.strip())
            acc.bookmakers.add(it.bookmaker)
            acc.bookmaker_families.add(it.family)
            tid = str(m.type_id).strip() if m.type_id is not None else ""
            acc.native_types[(it.bookmaker, tid, (m.name or "").strip(), (m.note or "").strip())] += 1
            if tid:
                acc.type_keys.add((it.bookmaker, tid))

            ev_entry = acc.event_books.get(eid)
            if ev_entry is None:
                acc.event_books[eid] = (id_status, {it.family})
            else:
                ev_entry[1].add(it.family)

            # Market-specific confirmation freshness (never process age or fixture header updates)
            confirmed_at, _prov = market_confirmed_at(fx, m)
            if confirmed_at is None:
                acc.unknown_age_count += 1
            else:
                raw_age = t_now - confirmed_at
                if raw_age < -CLOCK_AHEAD_SEC:
                    acc.unknown_age_count += 1
                else:
                    age = max(0.0, raw_age)
                    acc.ages.append(age)
                    m_ttl = (
                        float(m.max_age)
                        if isinstance(m.max_age, (int, float)) and math.isfinite(m.max_age) and m.max_age > 0
                        else fx_ttl
                    )
                    effective_limit = min(eff_fresh_sec, m_ttl) if m_ttl is not None else eff_fresh_sec
                    has_offered = any(s.offered for s in m.selections)
                    if fx.status == OPEN and m.status == OPEN and has_offered and age <= effective_limit:
                        acc.fresh_count += 1
                    else:
                        acc.stale_count += 1

    del clean_label, normalize

    # Score and assemble candidate rows
    all_candidates: list[dict[str, Any]] = []
    for fkey, acc in buckets.items():
        overlap_events = 0
        verified_events = 0
        ambiguous_events = 0
        unmatched_events = 0
        verified_overlap_events = 0
        ambiguous_overlap_events = 0
        for _eid, (st, fams) in acc.event_books.items():
            is_overlap = len(fams) >= 2
            if is_overlap:
                overlap_events += 1
            if st == "verified":
                verified_events += 1
                if is_overlap:
                    verified_overlap_events += 1
            elif st == "ambiguous":
                ambiguous_events += 1
                if is_overlap:
                    ambiguous_overlap_events += 1
            else:
                unmatched_events += 1

        total_events = verified_events + ambiguous_events + unmatched_events
        verified_ratio = round(verified_events / total_events, 4) if total_events > 0 else None

        known_age_n = len(acc.ages)
        fresh_ratio = round(acc.fresh_count / known_age_n, 4) if known_age_n > 0 else None
        median_age_sec = round(float(statistics.median(acc.ages)), 2) if known_age_n > 0 else None

        sorted_books = sorted(acc.bookmakers)
        bookmaker_count = len(acc.bookmaker_families)
        sorted_sports = sorted(acc.sports)

        # Match existing Review Queue proposals strictly read-only (sport-scoped when known)
        rq_ids: set[str] = set(rq_by_family.get(fkey, ()))
        for bk, tid in acc.type_keys:
            rq_ids.update(rq_by_type.get((bk, "", tid), ()))
            for sp in sorted_sports:
                rq_ids.update(rq_by_type.get((bk, sp.lower(), tid), ()))

        prefill = prefill_support_for_bookmakers(sorted_books)
        settlement_ev = settlement_evidence_for_family(
            sorted_sports,
            sorted_books,
            acc.family_slug,
            review_queue_items=len(rq_ids),
        )

        # Independent sampling unit for cross-bookmaker overlap value is matched overlapping events
        sample_size = overlap_events
        low_sample_warning = sample_size < eff_low_n

        priority_score, breakdown = compute_priority_score(
            overlap_events=overlap_events,
            bookmaker_count=bookmaker_count,
            fresh_ratio=fresh_ratio,
            verified_events=verified_events,
            ambiguous_events=ambiguous_events,
            unmatched_events=unmatched_events,
            prefill_coverage_ratio=prefill["coverage_ratio"],
        )

        next_step = _build_next_step(
            bookmaker_count=bookmaker_count,
            overlap_events=overlap_events,
            sample_size=sample_size,
            low_sample_threshold=eff_low_n,
            verified_events=verified_events,
            fresh_ratio=fresh_ratio,
            rulebook_missing=settlement_ev["rulebook_missing_bookmakers"],
            unsupported_bookmakers=prefill["unsupported_bookmakers"],
            bookmakers=sorted_books,
        )

        native_rows = [
            {
                "bookmaker": bk,
                "type_id": tid or None,
                "name": nm,
                "note": nt or None,
                "observations": cnt,
            }
            for (bk, tid, nm, nt), cnt in sorted(
                acc.native_types.items(),
                key=lambda kv: (-kv[1], kv[0][0], kv[0][1], kv[0][2], kv[0][3]),
            )[:20]
        ]

        all_candidates.append({
            "rank": 0,  # filled after deterministic sort
            "market_family_key": fkey,
            "display_label": acc.display_label,
            "raw_labels": sorted(acc.raw_labels)[:20],
            "sports": sorted_sports,
            "overlap_events": overlap_events,
            "bookmaker_count": bookmaker_count,
            "bookmakers": sorted_books,
            "observation_count": acc.observation_count,
            "sample_size": sample_size,
            "sample_size_basis": "overlap_events",
            "low_sample_warning": low_sample_warning,
            "freshness": {
                "n": known_age_n,
                "fresh_ratio": fresh_ratio,
                "median_age_sec": median_age_sec,
                "fresh_threshold_sec": eff_fresh_sec,
                "fresh_count": acc.fresh_count,
                "stale_count": acc.stale_count,
                "unknown_age_count": acc.unknown_age_count,
            },
            "settlement_evidence": settlement_ev,
            "event_identity": {
                "verified_events": verified_events,
                "ambiguous_events": ambiguous_events,
                "unmatched_events": unmatched_events,
                "verified_ratio": verified_ratio,
                "verified_overlap_events": verified_overlap_events,
                "ambiguous_overlap_events": ambiguous_overlap_events,
            },
            "prefill_support": prefill,
            "priority_score": priority_score,
            "score_breakdown": breakdown,
            "next_step": next_step,
            "arbitrage_eligible": False,
            "policy_note": POLICY_NOTE,
            "native_types": native_rows,
        })

    # Total deterministic ordering
    all_candidates.sort(
        key=lambda c: (
            -c["priority_score"],
            -c["overlap_events"],
            -c["bookmaker_count"],
            -c["observation_count"],
            c["market_family_key"],
        )
    )

    multi_book_count = sum(1 for c in all_candidates if c["bookmaker_count"] >= 2)
    overlapping_count = sum(1 for c in all_candidates if c["overlap_events"] >= 1)
    selected = all_candidates[:eff_limit]
    for idx, row in enumerate(selected, start=1):
        row["rank"] = idx

    return {
        "available": True,
        "generated_at": round(t_now, 3),
        "policy": POLICY_ID,
        "policy_note": POLICY_NOTE,
        "arbitrage_eligible": False,
        "low_sample_threshold": eff_low_n,
        "summary": {
            "total_candidates": len(all_candidates),
            "multi_book_candidates": multi_book_count,
            "overlapping_candidates": overlapping_count,
            "returned_candidates": len(selected),
            "total_unclassified_observations": total_unclassified_obs,
            "bookmakers_scanned": scanned_books,
        },
        "scoring_weights": dict(DEFAULT_SCORING_WEIGHTS),
        "candidates": selected,
    }


__all__ = [
    "DEFAULT_FRESH_THRESHOLD_SEC",
    "DEFAULT_LIMIT",
    "DEFAULT_LOW_SAMPLE_THRESHOLD",
    "DEFAULT_SCORING_WEIGHTS",
    "POLICY_ID",
    "POLICY_NOTE",
    "PREFILL_CAPABILITIES",
    "compute_priority_score",
    "normalize_raw_market_family",
    "prefill_support_for_bookmakers",
    "prioritize_unclassified_markets",
    "settlement_evidence_for_family",
]
