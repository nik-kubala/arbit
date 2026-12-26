#!/usr/bin/env python3
"""Deterministic, offline CPU, allocation, and GC benchmark for the Inspector PREMATCH pipeline.

Exercises the real production Inspector PREMATCH path locally without network/SSH:
  1. Synthetic multi-bookmaker workload (~1,200 events, ~380k-420k quotes across all 7 bookmakers:
     FortunaSK, NikeSK, Tipos, Synottip, Stake, TipsportSK, MonacoBetSK) with realistic markets
     (h2h, totals_*, ah_*, eh_*, btts, dc, dnb, period markets, unclassified native markets),
     natural surebets, near-arbs, verified MatchStore bindings, and diagnostic candidates.
  2. Real Hub ingestion (OddsStore SNAPSHOT + incremental DELTA batches, Tracker, History)
     -> resolve.resolve -> resolve.export / bridge -> ArbSearch.run_once()
     (resolve_verified + MatchMemo, classify_opportunities + ArbMemo, CandidateMemo +
     confidence.candidates + _diagnostic_opps, Lane.apply + publication.validate +
     current_cohort + native_valid, ArbHistory SQLite persistence).
  3. Default Python GC thresholds are untouched (`gc.set_threshold` is NEVER called).
  4. Runs an isolated `--_tracemalloc-probe` pass for `tracemalloc` MiB measurements so
     allocation tracing overhead does not distort CPU, GC pauses, or RSS in the timed run.

Usage:
  python3 tools/benchmarks/bench_inspector.py
  python3 tools/benchmarks/bench_inspector.py --events 1200 --warm-cycles 12 --seed 42 --json /tmp/inspector_before.json
"""
from __future__ import annotations

import argparse
import functools
import gc
import hashlib
import json
import logging
import math
import os
import random
import resource
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet import config, match_profiles, matcher  # noqa: E402
from surebet.ingestion import registry  # noqa: E402
from surebet.ingestion.contract import (  # noqa: E402
    BTTS,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    HANDICAP,
    MATCH,
    NOT_APPLICABLE,
    OPEN,
    OVERTIME,
    REGULATION,
    SNAPSHOT,
    DELTA,
    SUSPENDED,
    TOTALS,
    WINNER,
    Batch,
    Coverage,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
)
from surebet.ingestion.store import APPLIED  # noqa: E402
from surebet.identity import exact_name  # noqa: E402
from surebet.inspector import confidence, resolve  # noqa: E402
from surebet.inspector.arb import ArbSearch, Lane  # noqa: E402
from surebet.inspector.arb_history import ArbHistory  # noqa: E402
from surebet.inspector.compare import ShadowGuard  # noqa: E402
from surebet.inspector.hub import Endpoint, Hub  # noqa: E402
from surebet.inspector.revalidator import ArbRevalidator  # noqa: E402
from surebet.match_store import MatchStore  # noqa: E402
from surebet.server.collection_guard import Sample  # noqa: E402

BOOKMAKERS = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "Stake",
    "TipsportSK",
    "MonacoBetSK",
)
BOOKMAKER_KEYS = {
    "FortunaSK": "fortuna",
    "NikeSK": "nike",
    "Tipos": "tipos",
    "Synottip": "synottip",
    "Stake": "stake",
    "TipsportSK": "tipsport",
    "MonacoBetSK": "monacobet",
}

T0 = 1_893_456_000.0  # 2030-01-01 00:00:00 UTC (fixed deterministic benchmark epoch)
CYCLE_STEP_SEC = 3.0
FIXTURE_MAX_AGE_SEC = 180.0
HEALTH_TTL_SEC = 120.0

SPORTS = (
    ("soccer", 0.55),
    ("tennis", 0.15),
    ("icehockey", 0.12),
    ("basketball", 0.10),
    ("volleyball", 0.05),
    ("esports", 0.03),
)
TIERS = (("A", 0.12), ("B", 0.33), ("C", 0.55))

# Realistic per-bookmaker coverage and market depth across the 7 active PREMATCH bookmakers.
# Calibrated so default --events 1200 yields ~390k-410k quotes across all 7 bookmakers
# and ~80-160 natural surebets + near-arbs.
BOOK_PROFILES = {
    "FortunaSK": {
        "cover": {"A": 0.97, "B": 0.90, "C": 0.80},
        "markets": 33,
        "unclassified": 5,
        "margin": 0.052,
        "sigma": 0.018,
        "refs": 0.65,
        "market_ts": True,
        "style": 0.85,
    },
    "TipsportSK": {
        "cover": {"A": 0.97, "B": 0.89, "C": 0.78},
        "markets": 32,
        "unclassified": 5,
        "margin": 0.050,
        "sigma": 0.019,
        "refs": 0.55,
        "market_ts": True,
        "style": 0.70,
    },
    "Tipos": {
        "cover": {"A": 0.95, "B": 0.85, "C": 0.74},
        "markets": 30,
        "unclassified": 5,
        "margin": 0.054,
        "sigma": 0.020,
        "refs": 0.50,
        "market_ts": False,
        "style": 0.60,
    },
    "Stake": {
        "cover": {"A": 0.93, "B": 0.82, "C": 0.68},
        "markets": 29,
        "unclassified": 4,
        "margin": 0.042,
        "sigma": 0.021,
        "refs": 0.45,
        "market_ts": False,
        "style": 0.45,
    },
    "NikeSK": {
        "cover": {"A": 0.90, "B": 0.78, "C": 0.63},
        "markets": 26,
        "unclassified": 4,
        "margin": 0.058,
        "sigma": 0.019,
        "refs": 0.40,
        "market_ts": False,
        "style": 0.75,
    },
    "Synottip": {
        "cover": {"A": 0.85, "B": 0.71, "C": 0.54},
        "markets": 23,
        "unclassified": 3,
        "margin": 0.060,
        "sigma": 0.021,
        "refs": 0.25,
        "market_ts": False,
        "style": 0.55,
    },
    "MonacoBetSK": {
        "cover": {"A": 0.75, "B": 0.59, "C": 0.43},
        "markets": 19,
        "unclassified": 3,
        "margin": 0.064,
        "sigma": 0.022,
        "refs": 0.15,
        "market_ts": False,
        "style": 0.40,
    },
}

TIER_MULT = {"A": 1.15, "B": 0.98, "C": 0.84}
BASE_LINE = {
    "soccer": 2.5,
    "icehockey": 5.5,
    "basketball": 168.5,
    "tennis": 21.5,
    "volleyball": 176.5,
    "esports": 2.5,
}
SPORT_RAW = {
    "soccer": "Futbal",
    "tennis": "Tenis",
    "icehockey": "Hokej",
    "basketball": "Basketbal",
    "volleyball": "Volejbal",
    "esports": "Esport",
}

SYL = (
    "bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa", "du", "ke",
    "si", "ga", "ha", "ju", "le", "mo", "na", "ti", "ro", "sa", "vi", "da",
    "pi", "lu", "fe", "ko", "wu", "ye", "za", "čo", "ře", "šu", "ží", "öl",
)
TEAM_SUFFIX = ("", "", " FC", " United", " City", " SK", " 1905", " Wanderers", " Athletic")
LEAGUES = {
    "soccer": ("England Premier League", "Spain La Liga", "Italy Serie A", "Germany Bundesliga",
               "France Ligue 1", "Slovakia Nike Liga", "Czech Chance Liga", "Netherlands Eredivisie",
               "Portugal Primeira Liga", "UEFA Champions League", "Austria Bundesliga", "Poland Ekstraklasa"),
    "tennis": ("ATP Tour", "WTA Tour", "ATP Challenger", "ITF Men", "ITF Women"),
    "icehockey": ("NHL", "Slovakia Tipos Extraliga", "Czech Tipsport Extraliga", "Finland Liiga",
                  "Sweden SHL", "Switzerland National League"),
    "basketball": ("NBA", "EuroLeague", "Spain ACB", "Germany BBL", "Italy Lega A", "Adriatic ABA"),
    "volleyball": ("Italy SuperLega", "Poland PlusLiga", "Turkey Efeler Ligi", "CEV Champions League"),
    "esports": ("CS2 ESL Pro League", "LoL LEC", "Dota 2 DreamLeague"),
}

_ASCII_TR = str.maketrans("čřšžíöáéíóúýäô", "crszioaeiouyao")

_SEM_CACHE: dict[tuple, Semantics] = {}


def _sem(family: str, way: int, period: str = MATCH, scope: str = REGULATION,
         unit: str | None = None, line: float | None = None, side: str | None = None) -> Semantics:
    key = (family, way, period, scope, unit, line, side)
    s = _SEM_CACHE.get(key)
    if s is None:
        s = _SEM_CACHE[key] = Semantics(family, way, period, scope, unit, line, side)
    return s


def _pick(rng: random.Random, table: tuple[tuple[str, float], ...]) -> str:
    x = rng.random()
    for k, w in table:
        if x < w:
            return k
        x -= w
    return table[0][0]


def _sig(x: float) -> float:
    return min(0.98, max(0.02, 1.0 / (1.0 + math.exp(-x))))


def _make_team_pool(rng: random.Random, sport: str, count: int) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    while len(names) < count:
        if sport == "tennis":
            a = "".join(rng.choice(SYL) for _ in range(3)).title().translate(_ASCII_TR)
            b = rng.choice("ABCDEFGHJKLMNPRSTVZ")
            name = f"{a} {b}."
        else:
            core = "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).title()
            name = core + (rng.choice(TEAM_SUFFIX) if sport == "soccer" else "")
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _render_variant(rng: random.Random, name: str, style: float, verified: bool) -> str:
    if verified:
        return name
    if style < 0.5:
        name = name.translate(_ASCII_TR)
    x = rng.random()
    if x < 0.25 and " " in name and not name.endswith("."):
        return name.rsplit(" ", 1)[0]
    if x < 0.45 and not name.endswith("."):
        return "FK " + name
    if x < 0.60:
        return name.upper()
    return name


@functools.lru_cache(maxsize=None)
def _sport_catalog(sport: str) -> list[tuple[str, Semantics, tuple[str, ...], str]]:
    """Returns list of (code, Semantics, roles, label) valid for `semantics.engine_market`."""
    cat: list[tuple[str, Semantics, tuple[str, ...], str]] = []
    if sport == "soccer":
        cat.append(("h2h", _sem(WINNER, 3, MATCH, REGULATION), ("home", "draw", "away"), "Match Result 1X2"))
        cat.append(("dc", _sem(DOUBLE_CHANCE, 3, MATCH, REGULATION), ("1X", "12", "X2"), "Double Chance"))
        cat.append(("btts", _sem(BTTS, 2, MATCH, REGULATION), ("yes", "no"), "Both Teams To Score"))
        cat.append(("dnb", _sem(DRAW_NO_BET, 2, MATCH, REGULATION), ("home", "away"), "Draw No Bet"))
        cat.append(("1h_h2h", _sem(WINNER, 3, "half1", REGULATION), ("home", "draw", "away"), "1st Half 1X2"))
        for line in (2.5, 1.5, 3.5, 2.0, 3.0, 2.25, 2.75, 0.5, 4.5, 5.5):
            cat.append((f"totals_{line}", _sem(TOTALS, 2, MATCH, REGULATION, "goals", line),
                        ("over", "under"), f"Total Goals {line}"))
        for line in (-0.5, +0.5, -1.5, +1.5, -1.0, +1.0, -2.5, +2.5):
            cat.append((f"ah_{line:+g}", _sem(HANDICAP, 2, MATCH, REGULATION, "goals", line),
                        ("home", "away"), f"Asian Handicap {line:+g}"))
        for line in (0.5, 1.5, 2.5):
            cat.append((f"1h_totals_{line}", _sem(TOTALS, 2, "half1", REGULATION, "goals", line),
                        ("over", "under"), f"1st Half Total {line}"))
        for side in ("home", "away"):
            for line in (0.5, 1.5, 2.5):
                cat.append((f"tt_{side}_{line}", _sem(TOTALS, 2, MATCH, REGULATION, "goals", line, side),
                            ("over", "under"), f"Team {side.title()} Total {line}"))
        for line in (-1.0, 1.0):
            cat.append((f"eh_{line:+g}", _sem(HANDICAP, 3, MATCH, REGULATION, "goals", line),
                        ("home", "draw", "away"), f"European Handicap {line:+g}"))
    elif sport == "icehockey":
        cat.append(("h2h", _sem(WINNER, 2, MATCH, OVERTIME), ("home", "away"), "Moneyline (incl. OT)"))
        cat.append(("h2h_rt", _sem(WINNER, 3, MATCH, REGULATION), ("home", "draw", "away"), "Regular Time 1X2"))
        cat.append(("dc", _sem(DOUBLE_CHANCE, 3, MATCH, REGULATION), ("1X", "12", "X2"), "Double Chance"))
        cat.append(("dnb", _sem(DRAW_NO_BET, 2, MATCH, REGULATION), ("home", "away"), "Draw No Bet"))
        cat.append(("btts", _sem(BTTS, 2, MATCH, REGULATION), ("yes", "no"), "Both Teams To Score"))
        for line in (5.5, 4.5, 6.5, 5.0, 6.0, 5.25, 5.75, 3.5, 7.5, 8.5):
            cat.append((f"totals_{line}", _sem(TOTALS, 2, MATCH, REGULATION, "goals", line),
                        ("over", "under"), f"Total Goals {line}"))
        for line in (-1.5, +1.5, -0.5, +0.5, -1.0, +1.0, -2.5, +2.5):
            cat.append((f"ah_{line:+g}", _sem(HANDICAP, 2, MATCH, REGULATION, "goals", line),
                        ("home", "away"), f"Handicap {line:+g}"))
        cat.append(("p1_h2h", _sem(WINNER, 3, "period1", REGULATION), ("home", "draw", "away"), "1st Period 1X2"))
        for line in (0.5, 1.5, 2.5):
            cat.append((f"p1_totals_{line}", _sem(TOTALS, 2, "period1", REGULATION, "goals", line),
                        ("over", "under"), f"1st Period Total {line}"))
        for side in ("home", "away"):
            for line in (1.5, 2.5, 3.5):
                cat.append((f"tt_{side}_{line}", _sem(TOTALS, 2, MATCH, REGULATION, "goals", line, side),
                            ("over", "under"), f"Team {side.title()} Total {line}"))
    elif sport == "basketball":
        cat.append(("h2h", _sem(WINNER, 2, MATCH, OVERTIME), ("home", "away"), "Winner (incl. OT)"))
        cat.append(("h2h_rt", _sem(WINNER, 3, MATCH, REGULATION), ("home", "draw", "away"), "Regular Time 1X2"))
        for off in range(-14, 16, 2):
            line = 168.5 + off
            cat.append((f"totals_{line}", _sem(TOTALS, 2, MATCH, OVERTIME, "points", line),
                        ("over", "under"), f"Total Points {line}"))
        for hl in (-14.5, -12.5, -10.5, -8.5, -6.5, -4.5, -2.5, 2.5, 4.5, 6.5, 8.5, 10.5, 12.5, 14.5):
            cat.append((f"ah_{hl:+g}", _sem(HANDICAP, 2, MATCH, OVERTIME, "points", hl),
                        ("home", "away"), f"Spread {hl:+g}"))
        for line in (80.5, 82.5, 84.5, 86.5, 88.5):
            cat.append((f"1h_totals_{line}", _sem(TOTALS, 2, "half1", REGULATION, "points", line),
                        ("over", "under"), f"1st Half Total {line}"))
    elif sport == "tennis":
        cat.append(("h2h", _sem(WINNER, 2, MATCH, NOT_APPLICABLE), ("home", "away"), "Match Winner"))
        cat.append(("s1_h2h", _sem(WINNER, 2, "set1", NOT_APPLICABLE), ("home", "away"), "1st Set Winner"))
        cat.append(("s2_h2h", _sem(WINNER, 2, "set2", NOT_APPLICABLE), ("home", "away"), "2nd Set Winner"))
        cat.append(("sets_2.5", _sem(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets", 2.5),
                    ("over", "under"), "Total Sets 2.5"))
        for line in (17.5, 18.5, 19.5, 20.5, 21.5, 22.5, 23.5, 24.5, 25.5, 26.5):
            cat.append((f"games_{line}", _sem(TOTALS, 2, MATCH, NOT_APPLICABLE, "games", line),
                        ("over", "under"), f"Total Games {line}"))
        for hl in (-6.5, -5.5, -4.5, -3.5, -2.5, -1.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5):
            cat.append((f"ah_g_{hl:+g}", _sem(HANDICAP, 2, MATCH, NOT_APPLICABLE, "games", hl),
                        ("home", "away"), f"Games Handicap {hl:+g}"))
        for line in (8.5, 9.5, 10.5):
            cat.append((f"s1_games_{line}", _sem(TOTALS, 2, "set1", NOT_APPLICABLE, "games", line),
                        ("over", "under"), f"1st Set Games {line}"))
    elif sport == "volleyball":
        cat.append(("h2h", _sem(WINNER, 2, MATCH, NOT_APPLICABLE), ("home", "away"), "Match Winner"))
        cat.append(("s1_h2h", _sem(WINNER, 2, "set1", NOT_APPLICABLE), ("home", "away"), "1st Set Winner"))
        for line in (3.5, 4.5):
            cat.append((f"sets_{line}", _sem(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets", line),
                        ("over", "under"), f"Total Sets {line}"))
        for line in (168.5, 172.5, 174.5, 176.5, 178.5, 180.5, 182.5, 184.5, 186.5, 188.5):
            cat.append((f"pts_{line}", _sem(TOTALS, 2, MATCH, NOT_APPLICABLE, "points", line),
                        ("over", "under"), f"Total Points {line}"))
        for hl in (-12.5, -10.5, -8.5, -6.5, -4.5, 4.5, 6.5, 8.5, 10.5, 12.5):
            cat.append((f"ah_p_{hl:+g}", _sem(HANDICAP, 2, MATCH, NOT_APPLICABLE, "points", hl),
                        ("home", "away"), f"Points Handicap {hl:+g}"))
    else:  # esports
        cat.append(("h2h", _sem(WINNER, 2, MATCH, NOT_APPLICABLE), ("home", "away"), "Match Winner"))
    return cat


UNCLASSIFIED_TEMPLATES = (
    ("First Team to Score", ("Home", "No Goal", "Away")),
    ("Exact Correct Score Band", ("0-1", "2-3", "4+")),
    ("Odd / Even Total", ("Odd", "Even")),
    ("Winning Margin Band", ("Home by 1", "Home by 2+", "Draw", "Away by 1", "Away by 2+")),
    ("Half with Most Goals", ("1st Half", "Equal", "2nd Half")),
    ("Clean Sheet", ("Yes", "No")),
)


def _poisson_pmf(lam: float, k_max: int) -> list[float]:
    vals = []
    p = math.exp(-lam)
    vals.append(p)
    for k in range(1, k_max + 1):
        p = p * lam / k
        vals.append(p)
    s = sum(vals)
    return [v / s for v in vals]


def _clamp_probs(ps: list[float]) -> list[float]:
    clamped = [min(0.97, max(0.015, p)) for p in ps]
    s = sum(clamped)
    if s > 0 and len(clamped) != 3 or abs(s - 1.0) < 0.1:
        pass
    return clamped


def _truth_probs(rng: random.Random, sport: str, cat: list[tuple[str, Semantics, tuple[str, ...], str]]) -> dict[str, list[float]]:
    """Coherent underlying probability model so cross-markets and lines stay arb-consistent."""
    if sport in ("soccer", "icehockey"):
        base = 2.65 if sport == "soccer" else 5.5
        lam_tot = max(1.2, base + rng.gauss(0.0, 0.55 if sport == "soccer" else 0.9))
        share = _sig(rng.gauss(0.0, 0.55))
        lam_h = max(0.35, lam_tot * share)
        lam_a = max(0.35, lam_tot * (1.0 - share))
        k_max = 10 if sport == "soccer" else 14
        ph_vec = _poisson_pmf(lam_h, k_max)
        pa_vec = _poisson_pmf(lam_a, k_max)
        ph = pd = pa = pbtts = 0.0
        tot_pmf: dict[int, float] = {}
        diff_pmf: dict[int, float] = {}
        for h, ph_v in enumerate(ph_vec):
            for a, pa_v in enumerate(pa_vec):
                p = ph_v * pa_v
                if h > a:
                    ph += p
                elif h == a:
                    pd += p
                else:
                    pa += p
                if h >= 1 and a >= 1:
                    pbtts += p
                tot_pmf[h + a] = tot_pmf.get(h + a, 0.0) + p
                diff_pmf[h - a] = diff_pmf.get(h - a, 0.0) + p
        ph_h1_vec = _poisson_pmf(lam_h * 0.45, 7)
        pa_h1_vec = _poisson_pmf(lam_a * 0.45, 7)
        ph1 = pd1 = pa1 = 0.0
        tot1_pmf: dict[int, float] = {}
        for h, ph_v in enumerate(ph_h1_vec):
            for a, pa_v in enumerate(pa_h1_vec):
                p = ph_v * pa_v
                if h > a:
                    ph1 += p
                elif h == a:
                    pd1 += p
                else:
                    pa1 += p
                tot1_pmf[h + a] = tot1_pmf.get(h + a, 0.0) + p

        def _over_prob(pmf: dict[int, float], line: float) -> float:
            # Fair non-push win probability (supports .5, .0, .25, .75 lines coherently)
            parts = (line,) if (2 * line).is_integer() else (line - 0.25, line + 0.25)
            num = den = 0.0
            for x in parts:
                over = sum(p for k, p in pmf.items() if k > x)
                under = sum(p for k, p in pmf.items() if k < x)
                num += over
                den += over + under
            return num / den if den > 0 else 0.5

        out: dict[str, list[float]] = {}
        for code, sem, _roles, _label in cat:
            fam = sem.family
            if fam == WINNER:
                if sem.way == 3:
                    if sem.period != MATCH:
                        out[code] = [max(0.02, ph1), max(0.02, pd1), max(0.02, pa1)]
                    else:
                        out[code] = [max(0.02, ph), max(0.02, pd), max(0.02, pa)]
                else:
                    denom = max(1e-6, ph + pa)
                    out[code] = [max(0.02, ph / denom), max(0.02, pa / denom)]
            elif fam == DOUBLE_CHANCE:
                out[code] = [min(0.98, ph + pd), min(0.98, ph + pa), min(0.98, pd + pa)]
            elif fam == DRAW_NO_BET:
                denom = max(1e-6, ph + pa)
                out[code] = [max(0.02, ph / denom), max(0.02, pa / denom)]
            elif fam == BTTS:
                pb = min(0.95, max(0.05, pbtts))
                out[code] = [pb, 1.0 - pb]
            elif fam == TOTALS:
                line = float(sem.line or 2.5)
                if sem.period != MATCH:
                    po = _over_prob(tot1_pmf, line)
                elif sem.side == "home":
                    po = _over_prob({i: v for i, v in enumerate(ph_vec)}, line)
                elif sem.side == "away":
                    po = _over_prob({i: v for i, v in enumerate(pa_vec)}, line)
                else:
                    po = _over_prob(tot_pmf, line)
                po = min(0.97, max(0.03, po))
                out[code] = [po, 1.0 - po]
            elif fam == HANDICAP:
                line = float(sem.line or 0.0)
                if sem.way == 3:
                    h = max(0.02, sum(p for k, p in diff_pmf.items() if k + line > 0))
                    dr = max(0.02, sum(p for k, p in diff_pmf.items() if k + line == 0))
                    a = max(0.02, sum(p for k, p in diff_pmf.items() if k + line < 0))
                    s = h + dr + a
                    out[code] = [h / s, dr / s, a / s]
                else:
                    phc = _over_prob(diff_pmf, -line)
                    phc = min(0.97, max(0.03, phc))
                    out[code] = [phc, 1.0 - phc]
        return out

    base = BASE_LINE[sport]
    step = {"basketball": 6.0, "volleyball": 8.0, "tennis": 1.8}.get(sport, 0.9)
    mu = base + rng.gauss(0.0, step * 0.7)
    d = rng.gauss(0.0, step * 0.8)
    s = max(0.7, step * 0.9)
    pd = {"basketball": 0.05}.get(sport, 0.0)
    ph = (1.0 - pd) * _sig(d / s * 1.3)
    pa = max(0.02, 1.0 - pd - ph)
    total = ph + pd + pa
    ph, pd, pa = ph / total, pd / total, pa / total

    out = {}
    for code, sem, _roles, _label in cat:
        fam = sem.family
        if fam == WINNER:
            if sem.way == 3:
                out[code] = [ph, pd, pa]
            else:
                denom = ph + pa
                out[code] = [ph / denom, pa / denom]
        elif fam == TOTALS:
            line = float(sem.line or 2.5)
            if sem.unit == "sets":
                po = _sig((2.5 - line) / 0.6)
            elif sem.period != MATCH:
                po = _sig((mu * 0.48 - line) / (s * 0.75))
            else:
                po = _sig((mu - line) / s)
            out[code] = [po, 1.0 - po]
        elif fam == HANDICAP:
            line = float(sem.line or 0.0)
            phc = _sig((d + line) / s)
            out[code] = [phc, 1.0 - phc]
    return out


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _build_url(book: str, sport: str, fid: str, slug: str) -> str:
    if book == "FortunaSK":
        return f"https://www.ifortuna.sk/stavkovanie/{sport}/liga/{slug}"
    if book == "TipsportSK":
        return f"https://www.tipsport.sk/kurzy/zapas/{slug}/{fid}"
    if book == "NikeSK":
        return f"https://www.nike.sk/tipovanie/zapas/{fid}"
    if book == "Tipos":
        return f"https://tipkurz.etipos.sk/zapas/{fid}cxx100"
    if book == "Synottip":
        return f"https://sport.synottip.sk/zapas/{fid}cxx100"
    if book == "Stake":
        return f"https://stake.com/sports/{sport}/intl/{slug}"
    return f"https://kurzy.monacobet.sk/kurzy/{fid}"


def _build_fixture(
    rng: random.Random,
    book: str,
    profile: dict[str, Any],
    ev_spec: dict[str, Any],
    seq_idx: int,
    now: float,
) -> Fixture:
    sport = ev_spec["sport"]
    fid = f"{seq_idx + 100000}"
    if book == "FortunaSK":
        fid = f"ufo:mtch:b{seq_idx:05d}"
    elif book == "Stake":
        fid = f"{seq_idx:08x}-0000-4000-8000-{seq_idx:012x}"

    verified = ev_spec["verified"]
    home = _render_variant(rng, ev_spec["home"], profile["style"], verified)
    away = _render_variant(rng, ev_spec["away"], profile["style"], verified)
    swap = rng.random() < 0.01
    if swap:
        home, away = away, home
    jitter_min = 0 if verified else rng.choices((0, 5, -5), weights=(85, 8, 7))[0]
    start = ev_spec["start"] + jitter_min * 60.0

    cat = _sport_catalog(sport)
    k_markets = max(
        4,
        int(round(profile["markets"] * TIER_MULT[ev_spec["tier"]] * rng.uniform(0.85, 1.15))),
    )
    chosen = cat[: min(len(cat), k_markets)]
    probs_map = ev_spec["truth"]
    use_market_ts = profile["market_ts"]

    markets: list[Market] = []
    for m_idx, (code, sem, roles, label) in enumerate(chosen):
        if m_idx > 0 and rng.random() < 0.08:
            continue
        probs = probs_map[code]
        m_sem = sem
        m_roles = roles
        if swap:
            if sem.family == HANDICAP and sem.line is not None:
                m_sem = _sem(sem.family, sem.way, sem.period, sem.scope, sem.unit, -sem.line, sem.side)
            elif sem.family == TOTALS and sem.side in ("home", "away"):
                other_side = "away" if sem.side == "home" else "home"
                m_sem = _sem(sem.family, sem.way, sem.period, sem.scope, sem.unit, sem.line, other_side)
            m_roles = tuple(
                {"home": "away", "away": "home", "1X": "X2", "X2": "1X"}.get(r, r) for r in roles
            )

        # Occasional sharper pricing + slight outliers produce realistic natural surebets & near-arbs.
        sharp = rng.random() < 0.004
        margin = (profile["margin"] * 0.25) if sharp else profile["margin"]
        sigma = (profile["sigma"] * 1.45) if sharp else profile["sigma"]
        est = [pr * math.exp(rng.gauss(0.0, sigma)) for pr in probs]
        norm = sum(probs) / sum(est)
        suspended = rng.random() < 0.015
        m_status = SUSPENDED if suspended else OPEN
        mid = f"ufo:mkt:b{seq_idx:05d}-m{m_idx:03d}" if book == "FortunaSK" else f"{fid}:m{m_idx}"

        sels = []
        for s_idx, (role, pr) in enumerate(zip(m_roles, est)):
            raw_price = 1.0 / (pr * norm * (1.0 + margin))
            price = max(1.02, round(raw_price, 2))
            if suspended:
                s_status = OPEN
                s_price = price
            elif rng.random() < 0.005:
                s_status = SUSPENDED
                s_price = None
            else:
                s_status = OPEN
                s_price = price
            sid = (
                f"ufo:opt:b{seq_idx:05d}-m{m_idx:03d}-s{s_idx}"
                if book == "FortunaSK"
                else f"{mid}:s{s_idx}"
            )
            sels.append(Selection(id=sid, name=role, price=s_price, status=s_status, role=role))

        markets.append(
            Market(
                id=mid,
                name=label,
                selections=tuple(sels),
                type_id=f"t:{code}",
                status=m_status,
                semantics=m_sem,
                observed_at=now,
                transport="rest",
                confirmed_at=now if use_market_ts else None,
                max_age=FIXTURE_MAX_AGE_SEC,
            )
        )

    # Unclassified native markets (realistic production noise & coverage accounting).
    n_unclass = profile["unclassified"]
    for u_idx in range(n_unclass):
        uname, uoutcomes = UNCLASSIFIED_TEMPLATES[(seq_idx + u_idx) % len(UNCLASSIFIED_TEMPLATES)]
        umid = f"{fid}:u{u_idx}"
        usels = tuple(
            Selection(
                id=f"{umid}:s{j}",
                name=oname,
                price=round(rng.uniform(1.45, 5.5), 2),
                status=OPEN,
                role=None,
            )
            for j, oname in enumerate(uoutcomes)
        )
        markets.append(
            Market(
                id=umid,
                name=uname,
                selections=usels,
                type_id=f"u:{u_idx}",
                status=OPEN,
                semantics=None,
                note="unclassified_native_market",
                observed_at=now,
                transport="rest",
                confirmed_at=now if use_market_ts else None,
                max_age=FIXTURE_MAX_AGE_SEC,
            )
        )

    refs = {"sportradar": ev_spec["sr_id"]} if (ev_spec["sr_id"] and rng.random() < profile["refs"]) else {}
    extra: dict[str, Any] = {}
    if book == "FortunaSK":
        extra["kind"] = "PREMATCH"
    elif book in ("Tipos", "Synottip"):
        extra["category_id"] = "xx100"
    elif book == "Stake":
        extra["tournament_path"] = "intl"
        extra["tournament_id"] = ev_spec["comp_id"]
        refs["stake-slug"] = f"m-{seq_idx}"

    slug = f"match-{seq_idx}"
    return Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw=SPORT_RAW[sport],
        confirmed_at=now,
        max_age=FIXTURE_MAX_AGE_SEC,
        markets=tuple(markets),
        sport=sport,
        competition=ev_spec["league"],
        competition_id=ev_spec["comp_id"],
        home=home,
        away=away,
        start=start,
        live=False,
        status=OPEN,
        complete=True,
        declared_markets=len(markets),
        observed_at=now,
        url=_build_url(book, sport, fid, slug),
        refs=refs,
        extra=extra,
    )


def generate_workload(n_events: int, seed: int) -> tuple[dict[str, list[Fixture]], list[tuple[str, str, str, str, str]], dict[str, int]]:
    """Build deterministic multi-bookmaker workload and verified binding specs."""
    rng = random.Random(seed)
    team_pools = {
        sp: _make_team_pool(rng, sp, max(40, int(n_events * w * 1.8)))
        for sp, w in SPORTS
    }

    program: list[dict[str, Any]] = []
    verified_bindings: set[tuple[str, str, str, str, str]] = set()
    # Verified binding tuples: (kind, bookmaker, sport, native, canonical)

    for i in range(n_events):
        sport = _pick(rng, SPORTS)
        tier = _pick(rng, TIERS)
        leagues = LEAGUES[sport]
        comp_idx = rng.randrange(len(leagues))
        league = leagues[comp_idx]
        comp_id = f"comp:{sport}:{comp_idx}"
        pool = team_pools[sport]
        h_idx = rng.randrange(len(pool))
        a_idx = rng.randrange(len(pool))
        while a_idx == h_idx:
            a_idx = rng.randrange(len(pool))
        home, away = pool[h_idx], pool[a_idx]
        start = T0 + 3600.0 + 900.0 * rng.randrange(4, 7 * 24 * 4)
        verified = rng.random() < 0.76
        cat = _sport_catalog(sport)
        truth = _truth_probs(rng, sport, cat)
        sr_id = f"sr:{10_000_000 + i}" if rng.random() < 0.75 else ""
        program.append(
            {
                "i": i,
                "sport": sport,
                "tier": tier,
                "league": league,
                "comp_id": comp_id,
                "home": home,
                "away": away,
                "start": start,
                "verified": verified,
                "truth": truth,
                "sr_id": sr_id,
            }
        )

    fixtures_by_book: dict[str, list[Fixture]] = {}
    total_quotes = 0
    total_markets = 0
    total_fixtures = 0

    for bk in BOOKMAKERS:
        prof = BOOK_PROFILES[bk]
        brng = random.Random(f"{seed}:book:{bk}")
        rows: list[Fixture] = []
        seq_idx = 0
        for ev in program:
            if brng.random() >= prof["cover"][ev["tier"]]:
                continue
            fx = _build_fixture(brng, bk, prof, ev, seq_idx, T0)
            rows.append(fx)
            seq_idx += 1
            if ev["verified"]:
                verified_bindings.add(("competition", bk, ev["sport"], ev["comp_id"], ev["comp_id"]))
                verified_bindings.add(("participant", bk, ev["sport"], exact_name(ev["home"]), exact_name(ev["home"])))
                verified_bindings.add(("participant", bk, ev["sport"], exact_name(ev["away"]), exact_name(ev["away"])))

        # ~4% exclusive single-bookmaker fixtures (distinct teams per bookmaker).
        n_excl = max(1, int(round(len(rows) * 0.04)))
        for j in range(n_excl):
            sport = _pick(brng, SPORTS)
            tag = f"{bk[:3]}{j}"
            ev = {
                "i": f"excl:{bk}:{j}",
                "sport": sport,
                "tier": "C",
                "league": LEAGUES[sport][0],
                "comp_id": f"comp:{sport}:excl:{bk}",
                "home": f"Excl{tag} Alpha",
                "away": f"Excl{tag} Beta",
                "start": T0 + 7200.0 + 900.0 * (j % 40),
                "verified": False,
                "truth": _truth_probs(brng, sport, _sport_catalog(sport)),
                "sr_id": "",
            }
            rows.append(_build_fixture(brng, bk, prof, ev, seq_idx, T0))
            seq_idx += 1

        fixtures_by_book[bk] = rows
        total_fixtures += len(rows)
        total_markets += sum(len(f.markets) for f in rows)
        total_quotes += sum(len(m.selections) for f in rows for m in f.markets)

    counts = {
        "events": n_events,
        "fixtures": total_fixtures,
        "markets": total_markets,
        "quotes": total_quotes,
        "verified_bindings": len(verified_bindings),
    }
    return fixtures_by_book, sorted(verified_bindings), counts


def mutate_cycle(
    fixtures_by_book: dict[str, list[Fixture]],
    rng: random.Random,
    mutation_rate: float,
    now: float,
    cycle_idx: int,
) -> tuple[dict[str, tuple[Fixture, ...]], dict[str, tuple[tuple[str, float], ...]], dict[str, tuple[tuple[str, str, float], ...]], dict[str, int]]:
    """Mutate ~mutation_rate fixtures per bookmaker and heartbeat a rotating subset."""
    changed_by_book: dict[str, tuple[Fixture, ...]] = {}
    confirmed_by_book: dict[str, tuple[tuple[str, float], ...]] = {}
    mkt_confirmed_by_book: dict[str, tuple[tuple[str, str, float], ...]] = {}
    stats = {"mutated_fixtures": 0, "mutated_markets": 0, "confirmed_fixtures": 0, "confirmed_markets": 0}

    for bk, rows in fixtures_by_book.items():
        use_mkt_ts = BOOK_PROFILES[bk]["market_ts"]
        changed: list[Fixture] = []
        confirmed: list[tuple[str, float]] = []
        mconf: list[tuple[str, str, float]] = []

        for idx, fx in enumerate(rows):
            if rng.random() < mutation_rate:
                # Update 1-4 markets on this fixture with realistic odds movement.
                n_mkts = len(fx.markets)
                if n_mkts == 0:
                    continue
                n_pick = min(n_mkts, rng.randint(2, 6))
                pick_indices = set(rng.sample(range(n_mkts), n_pick))
                new_markets = list(fx.markets)
                for mi in pick_indices:
                    m = new_markets[mi]
                    if m.status == SUSPENDED and rng.random() < 0.4:
                        new_m = replace(
                            m,
                            status=OPEN,
                            observed_at=now,
                            confirmed_at=now if use_mkt_ts else None,
                        )
                    elif m.status == OPEN and rng.random() < 0.01:
                        new_m = replace(
                            m,
                            status=SUSPENDED,
                            observed_at=now,
                            confirmed_at=now if use_mkt_ts else None,
                        )
                    else:
                        # Preserve market overround while shifting implied probabilities realistically.
                        imp = [1.0 / s.price if (s.offered and s.price and s.price > 1.0) else 0.0 for s in m.selections]
                        imp_sum = sum(imp)
                        if imp_sum > 0:
                            step_sigma = 0.045 if rng.random() < 0.2 else 0.020
                            shifted = [v * math.exp(rng.gauss(0.0, step_sigma)) if v > 0 else 0.0 for v in imp]
                            shift_sum = sum(shifted)
                            scale = imp_sum / shift_sum if shift_sum > 0 else 1.0
                            new_sels = [
                                replace(s, price=max(1.02, round(1.0 / (v * scale), 2))) if v > 0 else s
                                for s, v in zip(m.selections, shifted)
                            ]
                        else:
                            new_sels = list(m.selections)
                        new_m = replace(
                            m,
                            selections=tuple(new_sels),
                            observed_at=now,
                            confirmed_at=now if use_mkt_ts else None,
                        )
                    new_markets[mi] = new_m
                    stats["mutated_markets"] += 1

                # Keep unmodified markets' observed_at consistent with fx.observed_at when fixture-confirmed.
                if not use_mkt_ts:
                    for mi, m in enumerate(new_markets):
                        if mi not in pick_indices and m.observed_at != now:
                            new_markets[mi] = replace(m, observed_at=now)

                new_fx = replace(fx, confirmed_at=now, observed_at=now, markets=tuple(new_markets))
                rows[idx] = new_fx
                changed.append(new_fx)
                stats["mutated_fixtures"] += 1
            elif (idx + cycle_idx) % 7 == 0:
                if use_mkt_ts:
                    for m in fx.markets:
                        mconf.append((fx.id, m.id, now))
                    stats["confirmed_markets"] += len(fx.markets)
                else:
                    confirmed.append((fx.id, now))
                    stats["confirmed_fixtures"] += 1

        changed_by_book[bk] = tuple(changed)
        confirmed_by_book[bk] = tuple(confirmed)
        mkt_confirmed_by_book[bk] = tuple(mconf)
    return changed_by_book, confirmed_by_book, mkt_confirmed_by_book, stats


class PhaseProfiler:
    """Zero-overlap wall & CPU phase profiler using lightweight temporary call wrappers."""

    PHASES = ("ingest", "resolve", "bridge", "match", "arb_search", "apply", "history", "other")

    def __init__(self) -> None:
        self.reset()
        self._stack = ExitStack()

    def reset(self) -> None:
        self.wall = {p: 0.0 for p in self.PHASES}
        self.cpu = {p: 0.0 for p in self.PHASES}
        self.sub = {
            "match_verified": 0.0,
            "match_candidates": 0.0,
            "witness_snapshot": 0.0,
            "witness_stamp": 0.0,
        }
        self.sub_cpu = {
            "match_verified": 0.0,
            "match_candidates": 0.0,
            "witness_snapshot": 0.0,
            "witness_stamp": 0.0,
        }
        self.last_verified_groups = 0
        self.last_confirmed_events = 0
        self.last_provisional_groups = 0
        self.last_diag_groups = 0

    def add(self, phase: str, dw: float, dc: float) -> None:
        self.wall[phase] += dw
        self.cpu[phase] += dc

    def install(self, arb: ArbSearch) -> None:
        orig_resolve = resolve.resolve
        orig_export = resolve.export
        orig_resolve_verified = matcher.resolve_verified
        orig_cand_get = confidence.CandidateMemo.get
        orig_lane_compute = Lane.compute
        orig_lane_apply = Lane.apply
        orig_finish = ArbSearch._finish
        orig_archive_write = ArbSearch._archive_write
        orig_witness_snap = confidence.witness_snapshot
        orig_stamp = confidence.stamp

        # Also patch imported references in hub.py and arb.py modules!
        import surebet.inspector.hub as hub_mod
        import surebet.inspector.arb as arb_mod

        def timed_resolve(*args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_resolve(*args, **kwargs)
            finally:
                self.add("resolve", (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0)

        def timed_export(*args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_export(*args, **kwargs)
            finally:
                self.add("bridge", (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0)

        def timed_resolve_verified(*args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            res = orig_resolve_verified(*args, **kwargs)
            dw, dc = (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0
            self.sub["match_verified"] += dw
            self.sub_cpu["match_verified"] += dc
            self.add("match", dw, dc)
            self.last_verified_groups = sum(1 for g in res.confirmed if g.identity_proof is not None)
            self.last_confirmed_events = len(res.confirmed)
            self.last_provisional_groups = len(res.provisional)
            return res

        def timed_cand_get(cm_self, *args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            plan = orig_cand_get(cm_self, *args, **kwargs)
            dw, dc = (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0
            self.sub["match_candidates"] += dw
            self.sub_cpu["match_candidates"] += dc
            self.add("match", dw, dc)
            self.last_diag_groups = len(plan.groups)
            return plan

        def timed_lane_compute(lane_self, inp):
            m_before_w = self.wall["match"]
            m_before_c = self.cpu["match"]
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_lane_compute(lane_self, inp)
            finally:
                tot_w = (time.perf_counter() - w0) * 1000.0
                tot_c = (time.process_time() - c0) * 1000.0
                dm_w = self.wall["match"] - m_before_w
                dm_c = self.cpu["match"] - m_before_c
                self.add("arb_search", max(0.0, tot_w - dm_w), max(0.0, tot_c - dm_c))

        def timed_lane_apply(lane_self, comp, inp, check):
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_lane_apply(lane_self, comp, inp, check)
            finally:
                self.add("apply", (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0)

        finishing = threading.local()

        def timed_finish(arb_self, changes, input_info=None, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            finishing.on = True
            try:
                return orig_finish(arb_self, changes, input_info, **kwargs)
            finally:
                finishing.on = False
                self.add("history", (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0)

        def timed_archive_write(arb_self, rows):
            if getattr(finishing, "on", False):          # už v čase _finish
                return orig_archive_write(arb_self, rows)
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_archive_write(arb_self, rows)
            finally:
                self.add("history", (time.perf_counter() - w0) * 1000.0, (time.process_time() - c0) * 1000.0)

        def timed_witness_snap(*args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_witness_snap(*args, **kwargs)
            finally:
                self.sub["witness_snapshot"] += (time.perf_counter() - w0) * 1000.0
                self.sub_cpu["witness_snapshot"] += (time.process_time() - c0) * 1000.0

        def timed_stamp(*args, **kwargs):
            w0, c0 = time.perf_counter(), time.process_time()
            try:
                return orig_stamp(*args, **kwargs)
            finally:
                self.sub["witness_stamp"] += (time.perf_counter() - w0) * 1000.0
                self.sub_cpu["witness_stamp"] += (time.process_time() - c0) * 1000.0

        self._stack.enter_context(patch.object(resolve, "resolve", timed_resolve))
        self._stack.enter_context(patch.object(resolve, "export", timed_export))
        self._stack.enter_context(patch.object(hub_mod.resolve, "resolve", timed_resolve))
        self._stack.enter_context(patch.object(hub_mod.resolve, "export", timed_export))
        self._stack.enter_context(patch.object(arb_mod, "resolve_verified", timed_resolve_verified))
        self._stack.enter_context(patch.object(confidence.CandidateMemo, "get", timed_cand_get))
        self._stack.enter_context(patch.object(confidence, "witness_snapshot", timed_witness_snap))
        self._stack.enter_context(patch.object(confidence, "stamp", timed_stamp))
        self._stack.enter_context(patch.object(Lane, "compute", timed_lane_compute))
        self._stack.enter_context(patch.object(Lane, "apply", timed_lane_apply))
        self._stack.enter_context(patch.object(ArbSearch, "_finish", timed_finish))
        self._stack.enter_context(patch.object(ArbSearch, "_archive_write", timed_archive_write))

    def close(self) -> None:
        self._stack.close()


class GCMonitor:
    """Honest GC monitor using `gc.callbacks` without modifying `gc.set_threshold`."""

    def __init__(self) -> None:
        self._starts: list[tuple[int, float]] = []
        self.reset_window()

    def reset_window(self) -> None:
        self.counts = [0, 0, 0]
        self.pause_ms = [0.0, 0.0, 0.0]
        self.collected = [0, 0, 0]
        self.max_pause_ms = 0.0

    def _callback(self, phase: str, info: dict[str, Any]) -> None:
        gen = int(info.get("generation", 0))
        if phase == "start":
            self._starts.append((gen, time.perf_counter()))
        elif phase == "stop":
            t1 = time.perf_counter()
            if self._starts:
                sgen, t0 = self._starts.pop()
                gen = sgen
            else:
                t0 = t1
            dt_ms = (t1 - t0) * 1000.0
            if 0 <= gen <= 2:
                self.counts[gen] += 1
                self.pause_ms[gen] += dt_ms
                self.collected[gen] += int(info.get("collected", 0))
            if dt_ms > self.max_pause_ms:
                self.max_pause_ms = dt_ms

    def __enter__(self) -> "GCMonitor":
        gc.callbacks.append(self._callback)
        return self

    def __exit__(self, *_args) -> None:
        try:
            gc.callbacks.remove(self._callback)
        except ValueError:
            pass

    def snapshot(self) -> dict[str, Any]:
        total_pauses = sum(self.counts)
        total_pause_ms = sum(self.pause_ms)
        return {
            "pauses_by_gen": {"gen0": self.counts[0], "gen1": self.counts[1], "gen2": self.counts[2]},
            "total_pauses": total_pauses,
            "gen2_full_gc_count": self.counts[2],
            "pause_ms_by_gen": {
                "gen0": round(self.pause_ms[0], 3),
                "gen1": round(self.pause_ms[1], 3),
                "gen2": round(self.pause_ms[2], 3),
            },
            "total_pause_ms": round(total_pause_ms, 3),
            "max_single_pause_ms": round(self.max_pause_ms, 3),
            "collected_by_gen": {"gen0": self.collected[0], "gen1": self.collected[1], "gen2": self.collected[2]},
        }


def _peak_rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024 if sys.platform == "darwin" else 1024), 2)


def _current_rss_mib() -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True).stdout
    return round(int(out.strip() or 0) / 1024, 2)


def _cycle_digest(arb: ArbSearch, profiler: PhaseProfiler, exported_events: int) -> dict[str, Any]:
    lane = arb.lanes["A"]
    active_rows = []
    for opp in lane.opps.values():
        if opp.get("state") != "active":
            continue
        legs = sorted(
            (
                str(l.get("bookmaker") or ""),
                str(l.get("outcome") or ""),
                round(float(l.get("price") or 0.0), 4),
                str(l.get("fixture") or ""),
                str(l.get("market_id") or ""),
                str(l.get("selection_id") or ""),
            )
            for l in (opp.get("legs") or ())
        )
        active_rows.append(
            (
                str(opp["key"]),
                round(float(opp["profit"]), 3),
                str(opp.get("klass") or ""),
                bool(opp.get("identity_verified")),
                bool(opp.get("identity_provisional")),
                str(opp.get("settlement") or ""),
                legs,
            )
        )
    active_rows.sort(key=lambda r: r[0])
    payload = {
        "active_arbs": active_rows,
        "active_opportunity_count": len(active_rows),
        "total_tracked_opportunities": len(lane.opps),
        "verified_match_groups": profiler.last_verified_groups,
        "confirmed_events": profiler.last_confirmed_events,
        "provisional_match_groups": profiler.last_provisional_groups,
        "diagnostic_match_groups": profiler.last_diag_groups,
        "exported_events": exported_events,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "active_opportunity_count": len(active_rows),
        "total_tracked_opportunities": len(lane.opps),
        "verified_match_groups": profiler.last_verified_groups,
        "confirmed_events": profiler.last_confirmed_events,
        "provisional_match_groups": profiler.last_provisional_groups,
        "diagnostic_match_groups": profiler.last_diag_groups,
        "exported_events": exported_events,
    }


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return s[lo]
    return s[lo] * (hi - k) + s[hi] * (k - lo)


def _setup_environment(
    tmpdir: str,
    verified_bindings: list[tuple[str, str, str, str, str]],
    clock: Clock,
    *,
    start_tracemalloc: bool = False,
):
    reg_path = os.path.join(tmpdir, "match_registry.sqlite3")
    hist_dir = os.path.join(tmpdir, "history")
    arb_db = os.path.join(tmpdir, "arb_history.sqlite3")
    os.makedirs(hist_dir, exist_ok=True)

    ms = MatchStore(reg_path)
    try:
        for kind, bk, sport, native, canonical in verified_bindings:
            ms.record_verified_binding(
                kind,
                bk,
                "prematch",
                sport,
                native,
                canonical,
                provenance="Offline synthetic benchmark fixture",
                author="bench",
            )
    finally:
        ms.close()

    if start_tracemalloc:
        gc.collect()
        tracemalloc.start(1)

    all_infos = registry.infos()
    enabled = {all_infos[BOOKMAKER_KEYS[bk]].bookmaker: all_infos[BOOKMAKER_KEYS[bk]] for bk in BOOKMAKERS}
    ep = Endpoint("http://127.0.0.1:0", "offline-bench")
    ep.reachable = True
    ep.listed = {(bk, "prematch") for bk in BOOKMAKERS}
    hub = Hub([ep], enabled, clock=clock, history_dir=hist_dir, retain_days=30.0, retain_mb=10240.0, min_free_mb=0)
    for bk in BOOKMAKERS:
        hub._owner[(bk, "prematch")] = ep
    arb_hist = ArbHistory(arb_db, retain_days=30.0, retain_mb=10240.0, min_free_mb=0, clock=clock)
    calm = Sample(32 * 1024 * 1024, 0.0, 0.0, 7)
    guard = ShadowGuard(sampler=lambda: calm, rss=lambda: 500.0, clock=clock)
    reval = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    profiles = match_profiles.ProfileStore(None, clock)
    arb = ArbSearch(
        hub,
        clock,
        profiles=profiles,
        history=arb_hist,
        guard=guard,
        revalidator=reval,
        registry_path=reg_path,
    )
    arb.params = {"min_profit": 1.0, "stake": 100.0}
    reval.min_profit_pct = 1.0
    reval._total_stake = 100.0
    return reg_path, hub, arb_hist, reval, arb


def _run_pipeline(
    n_events: int,
    warm_cycles: int,
    seed: int,
    mutation_rate: float,
    *,
    trace_memory: bool = False,
) -> dict[str, Any]:
    assert gc.get_threshold(), "gc must be enabled"
    gc_threshold_before = list(gc.get_threshold())

    gen_t0 = time.perf_counter()
    fixtures_by_book, verified_bindings, workload_counts = generate_workload(n_events, seed)
    gen_ms = round((time.perf_counter() - gen_t0) * 1000.0, 1)

    mut_rng = random.Random(seed + 1337)
    clock = Clock(T0)

    with tempfile.TemporaryDirectory(prefix="bench-inspector-") as tmpdir:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "SUREBET_BOOKMAKERS_CONFIG",
                "SUREBET_OWNER_STAKE_FILE",
                "SUREBET_ARB_HISTORY_DB",
                "SUREBET_SITE_STATES_FILE",
            )
        }
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, clean_env, clear=True))
            reg_path, hub, arb_hist, reval, arb = _setup_environment(
                tmpdir, verified_bindings, clock, start_tracemalloc=trace_memory
            )
            stack.enter_context(patch.object(config, "MATCH_STORE_FILE", reg_path))
            stack.enter_context(patch.object(config, "MIN_PROFIT", 1.0))
            stack.enter_context(patch.object(config, "MAX_PROFIT", float("inf")))
            stack.enter_context(patch.object(config, "STAKE_ROUND", 1.0))
            stack.enter_context(patch.object(config, "TOTAL_STAKE", 100.0))
            stack.enter_context(patch.object(config, "MAX_ODDS_AGE_MIN", 0.0))
            stack.enter_context(patch.object(config, "SETTLEMENT_ENFORCED", []))

            timing_logger = logging.getLogger("surebet.inspector.timing")
            old_timing_level = timing_logger.level
            timing_logger.setLevel(logging.WARNING)
            profiler = PhaseProfiler()
            profiler.install(arb)
            gc_mon = GCMonitor()

            try:
                stack.enter_context(gc_mon)
                baseline_gc_objects = len(gc.get_objects()) if not trace_memory else 0

                cycles_data: list[dict[str, Any]] = []
                mem_snapshots: dict[str, Any] = {}

                total_cycles = 1 + warm_cycles
                for c in range(total_cycles):
                    is_cold = c == 0
                    if not is_cold:
                        clock.t += CYCLE_STEP_SEC
                        changed_map, conf_map, mconf_map, mut_stats = mutate_cycle(
                            fixtures_by_book, mut_rng, mutation_rate, clock.t, c
                        )
                    else:
                        mut_stats = {
                            "mutated_fixtures": workload_counts["fixtures"],
                            "mutated_markets": workload_counts["markets"],
                            "confirmed_fixtures": 0,
                            "confirmed_markets": 0,
                        }

                    profiler.reset()
                    gc_mon.reset_window()
                    gc_count_before = gc.get_count()

                    cyc_w0, cyc_c0 = time.perf_counter(), time.process_time()

                    # 1. Ingestion into Hub / OddsStore / Tracker / History
                    ing_w0, ing_c0 = time.perf_counter(), time.process_time()
                    for bk in BOOKMAKERS:
                        ln = hub.lane(bk)
                        health = Health(True, "connected", ttl=HEALTH_TTL_SEC)
                        if is_cold:
                            fxs = tuple(fixtures_by_book[bk])
                            batch = Batch(
                                bk,
                                "prematch",
                                "bench-e1",
                                1,
                                SNAPSHOT,
                                clock.t,
                                health,
                                fixtures=fxs,
                                coverage=Coverage({"fixtures": len(fxs)}, {}, True),
                            )
                        else:
                            fxs = changed_map[bk]
                            batch = Batch(
                                bk,
                                "prematch",
                                "bench-e1",
                                c + 1,
                                DELTA,
                                clock.t,
                                health,
                                after=c,
                                fixtures=fxs,
                                confirmed=conf_map[bk],
                                market_confirmed=mconf_map[bk],
                                coverage=Coverage({"fixtures": len(fixtures_by_book[bk])}, {}, True),
                            )
                        applied = hub._apply(ln, batch, len(fxs) * 2048)
                        if applied.status != APPLIED:
                            raise RuntimeError(f"Batch apply failed for {bk} cycle {c}: {applied}")
                    profiler.add(
                        "ingest",
                        (time.perf_counter() - ing_w0) * 1000.0,
                        (time.process_time() - ing_c0) * 1000.0,
                    )

                    fl_w0, fl_c0 = time.perf_counter(), time.process_time()
                    hub.flush()
                    profiler.add(
                        "history",
                        (time.perf_counter() - fl_w0) * 1000.0,
                        (time.process_time() - fl_c0) * 1000.0,
                    )

                    # 2. Full Inspector scan cycle (Hub.export -> bridge/resolve -> MatchMemo/ArbMemo/CandidateMemo -> Lane.apply -> ArbHistory)
                    scan_w0, scan_c0 = time.perf_counter(), time.process_time()
                    arb.run_once()
                    scan_wall_ms = (time.perf_counter() - scan_w0) * 1000.0
                    scan_cpu_ms = (time.process_time() - scan_c0) * 1000.0

                    total_wall_ms = (time.perf_counter() - cyc_w0) * 1000.0
                    total_cpu_ms = (time.process_time() - cyc_c0) * 1000.0

                    measured_w = sum(profiler.wall[k] for k in PhaseProfiler.PHASES if k != "other")
                    measured_c = sum(profiler.cpu[k] for k in PhaseProfiler.PHASES if k != "other")
                    profiler.wall["other"] = max(0.0, total_wall_ms - measured_w)
                    profiler.cpu["other"] = max(0.0, total_cpu_ms - measured_c)

                    gc_count_after = gc.get_count()
                    gc_stats = gc_mon.snapshot()
                    gc_pct_wall = (100.0 * gc_stats["total_pause_ms"] / total_wall_ms) if total_wall_ms > 0 else 0.0

                    exported_events = sum(
                        v for k, v in (arb.last_counts.get("events") or {}).items() if k.endswith("/prematch")
                    )
                    digest = _cycle_digest(arb, profiler, exported_events)

                    # Measure memory outside timed cycle window!
                    if trace_memory:
                        tm_cur, tm_peak = tracemalloc.get_traced_memory()
                        if is_cold:
                            mem_snapshots["cold"] = {
                                "tracemalloc_current_mib": round(tm_cur / (1024 * 1024), 2),
                                "tracemalloc_peak_mib": round(tm_peak / (1024 * 1024), 2),
                            }
                        elif c == total_cycles - 1:
                            mem_snapshots["warm_end"] = {
                                "tracemalloc_current_mib": round(tm_cur / (1024 * 1024), 2),
                                "tracemalloc_peak_mib": round(tm_peak / (1024 * 1024), 2),
                            }
                    else:
                        if is_cold:
                            mem_snapshots["cold"] = {
                                "gc_objects": len(gc.get_objects()),
                                "rss_current_mib": _current_rss_mib(),
                                "rss_peak_mib": _peak_rss_mib(),
                            }
                        elif c == total_cycles - 1:
                            mem_snapshots["warm_end"] = {
                                "gc_objects": len(gc.get_objects()),
                                "rss_current_mib": _current_rss_mib(),
                                "rss_peak_mib": _peak_rss_mib(),
                            }

                    cycles_data.append(
                        {
                            "cycle": c,
                            "kind": "cold" if is_cold else "warm",
                            "wall_ms": round(total_wall_ms, 2),
                            "cpu_ms": round(total_cpu_ms, 2),
                            "scan_wall_ms": round(scan_wall_ms, 2),
                            "scan_cpu_ms": round(scan_cpu_ms, 2),
                            "phases_wall_ms": {k: round(profiler.wall[k], 2) for k in PhaseProfiler.PHASES},
                            "phases_cpu_ms": {k: round(profiler.cpu[k], 2) for k in PhaseProfiler.PHASES},
                            "sub_phases_wall_ms": {k: round(v, 2) for k, v in profiler.sub.items()},
                            "sub_phases_cpu_ms": {k: round(v, 2) for k, v in profiler.sub_cpu.items()},
                            "gc": {
                                **gc_stats,
                                "pct_wall": round(gc_pct_wall, 2),
                                "count_before": list(gc_count_before),
                                "count_after": list(gc_count_after),
                            },
                            "mutations": mut_stats,
                            "digest": digest,
                        }
                    )
            finally:
                timing_logger.setLevel(old_timing_level)
                profiler.close()
                reval.close(wait=False)
                arb_hist.close()
                hub.close()

    if trace_memory:
        tm_cur, tm_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        mem_snapshots["after_close"] = {
            "tracemalloc_current_mib": round(tm_cur / (1024 * 1024), 2),
            "tracemalloc_peak_mib": round(tm_peak / (1024 * 1024), 2),
        }
        return {"tracemalloc": mem_snapshots, "digest": cycles_data[-1]["digest"]["sha256"]}

    assert list(gc.get_threshold()) == gc_threshold_before, "gc threshold must remain unmodified"

    cold = cycles_data[0]
    warm = cycles_data[1:]

    warm_wall = [x["wall_ms"] for x in warm]
    warm_cpu = [x["cpu_ms"] for x in warm]
    warm_scan_wall = [x["scan_wall_ms"] for x in warm]
    warm_scan_cpu = [x["scan_cpu_ms"] for x in warm]

    warm_phase_stats: dict[str, dict[str, Any]] = {}
    for ph in PhaseProfiler.PHASES:
        wvals = [x["phases_wall_ms"][ph] for x in warm]
        cvals = [x["phases_cpu_ms"][ph] for x in warm]
        warm_phase_stats[ph] = {
            "wall_ms": {
                "median": round(statistics.median(wvals), 2) if wvals else 0.0,
                "p95": round(_percentile(wvals, 0.95), 2),
                "max": round(max(wvals), 2) if wvals else 0.0,
            },
            "cpu_ms": {
                "median": round(statistics.median(cvals), 2) if cvals else 0.0,
                "p95": round(_percentile(cvals, 0.95), 2),
                "max": round(max(cvals), 2) if cvals else 0.0,
            },
        }

    total_wall_all = sum(x["wall_ms"] for x in cycles_data)
    total_gc_pause_ms_all = sum(x["gc"]["total_pause_ms"] for x in cycles_data)
    total_gen0 = sum(x["gc"]["pauses_by_gen"]["gen0"] for x in cycles_data)
    total_gen1 = sum(x["gc"]["pauses_by_gen"]["gen1"] for x in cycles_data)
    total_gen2 = sum(x["gc"]["pauses_by_gen"]["gen2"] for x in cycles_data)
    max_single_pause_ms = max((x["gc"]["max_single_pause_ms"] for x in cycles_data), default=0.0)

    warm_wall_sum = sum(warm_wall)
    warm_gc_pause_sum = sum(x["gc"]["total_pause_ms"] for x in warm)

    run_digest_input = [
        {
            "cycle": x["cycle"],
            "sha256": x["digest"]["sha256"],
            "active": x["digest"]["active_opportunity_count"],
            "groups": x["digest"]["verified_match_groups"],
        }
        for x in cycles_data
    ]
    run_digest = hashlib.sha256(
        json.dumps(run_digest_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return {
        "meta": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "events": n_events,
            "warm_cycles": warm_cycles,
            "seed": seed,
            "mutation_rate": mutation_rate,
            "bookmakers": list(BOOKMAKERS),
            "gc_threshold": gc_threshold_before,
            "workload_gen_ms": gen_ms,
        },
        "workload": workload_counts,
        "cold": cold,
        "warm_summary": {
            "cycles": len(warm),
            "wall_ms": {
                "median": round(statistics.median(warm_wall), 2) if warm_wall else 0.0,
                "p95": round(_percentile(warm_wall, 0.95), 2),
                "max": round(max(warm_wall), 2) if warm_wall else 0.0,
            },
            "cpu_ms": {
                "median": round(statistics.median(warm_cpu), 2) if warm_cpu else 0.0,
                "p95": round(_percentile(warm_cpu, 0.95), 2),
                "max": round(max(warm_cpu), 2) if warm_cpu else 0.0,
            },
            "scan_wall_ms": {
                "median": round(statistics.median(warm_scan_wall), 2) if warm_scan_wall else 0.0,
                "p95": round(_percentile(warm_scan_wall, 0.95), 2),
                "max": round(max(warm_scan_wall), 2) if warm_scan_wall else 0.0,
            },
            "scan_cpu_ms": {
                "median": round(statistics.median(warm_scan_cpu), 2) if warm_scan_cpu else 0.0,
                "p95": round(_percentile(warm_scan_cpu, 0.95), 2),
                "max": round(max(warm_scan_cpu), 2) if warm_scan_cpu else 0.0,
            },
            "phases": warm_phase_stats,
            "gc": {
                "pauses_by_gen": {
                    "gen0": sum(x["gc"]["pauses_by_gen"]["gen0"] for x in warm),
                    "gen1": sum(x["gc"]["pauses_by_gen"]["gen1"] for x in warm),
                    "gen2": sum(x["gc"]["pauses_by_gen"]["gen2"] for x in warm),
                },
                "total_pauses": sum(x["gc"]["total_pauses"] for x in warm),
                "gen2_full_gc_count": sum(x["gc"]["gen2_full_gc_count"] for x in warm),
                "total_pause_ms": round(warm_gc_pause_sum, 3),
                "max_single_pause_ms": round(
                    max((x["gc"]["max_single_pause_ms"] for x in warm), default=0.0), 3
                ),
                "pct_wall": round((100.0 * warm_gc_pause_sum / warm_wall_sum) if warm_wall_sum > 0 else 0.0, 2),
            },
        },
        "gc_total": {
            "pauses_by_gen": {"gen0": total_gen0, "gen1": total_gen1, "gen2": total_gen2},
            "total_pauses": total_gen0 + total_gen1 + total_gen2,
            "gen2_full_gc_count": total_gen2,
            "total_pause_ms": round(total_gc_pause_ms_all, 3),
            "max_single_pause_ms": round(max_single_pause_ms, 3),
            "pct_wall": round((100.0 * total_gc_pause_ms_all / total_wall_all) if total_wall_all > 0 else 0.0, 2),
            "tracked_gc_objects": {
                "baseline": baseline_gc_objects,
                "cold_end": mem_snapshots["cold"]["gc_objects"],
                "warm_end": mem_snapshots["warm_end"]["gc_objects"],
            },
            "gc_count": {
                "cold_end": cold["gc"]["count_after"],
                "warm_end": cycles_data[-1]["gc"]["count_after"],
            },
        },
        "memory": {
            "rss_cold_mib": mem_snapshots["cold"]["rss_current_mib"],
            "rss_warm_end_mib": mem_snapshots["warm_end"]["rss_current_mib"],
            "rss_peak_mib": mem_snapshots["warm_end"]["rss_peak_mib"],
            "tracemalloc": None,
        },
        "equivalence": {
            "final_digest": cycles_data[-1]["digest"]["sha256"],
            "run_digest": run_digest,
            "cold_active_opportunities": cold["digest"]["active_opportunity_count"],
            "final_active_opportunities": cycles_data[-1]["digest"]["active_opportunity_count"],
            "final_tracked_opportunities": cycles_data[-1]["digest"]["total_tracked_opportunities"],
            "final_verified_match_groups": cycles_data[-1]["digest"]["verified_match_groups"],
            "final_provisional_match_groups": cycles_data[-1]["digest"]["provisional_match_groups"],
            "final_diagnostic_match_groups": cycles_data[-1]["digest"]["diagnostic_match_groups"],
            "final_exported_events": cycles_data[-1]["digest"]["exported_events"],
        },
        "cycles": cycles_data,
    }


def _run_tracemalloc_subprocess(n_events: int, warm_cycles: int, seed: int, mutation_rate: float) -> dict[str, Any]:
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--events",
        str(n_events),
        "--warm-cycles",
        str(warm_cycles),
        "--seed",
        str(seed),
        "--mutation-rate",
        str(mutation_rate),
        "--_tracemalloc-probe",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def _print_report(report: dict[str, Any]) -> None:
    meta = report["meta"]
    wl = report["workload"]
    cold = report["cold"]
    warm = report["warm_summary"]
    gct = report["gc_total"]
    mem = report["memory"]
    eq = report["equivalence"]

    print(
        f"Inspector PREMATCH Benchmark | events={wl['events']} fixtures={wl['fixtures']} "
        f"markets={wl['markets']} quotes={wl['quotes']} warm_cycles={meta['warm_cycles']} "
        f"seed={meta['seed']} python={meta['python']} gc_threshold={tuple(meta['gc_threshold'])}"
    )
    print("-" * 92)
    print(
        f"Cold cycle   : wall={cold['wall_ms']:.2f} ms | cpu={cold['cpu_ms']:.2f} ms | "
        f"scan_wall={cold['scan_wall_ms']:.2f} ms | scan_cpu={cold['scan_cpu_ms']:.2f} ms"
    )
    print(
        f"Warm cycles  : wall p50/p95/max = {warm['wall_ms']['median']:.2f} / "
        f"{warm['wall_ms']['p95']:.2f} / {warm['wall_ms']['max']:.2f} ms | "
        f"cpu p50/p95/max = {warm['cpu_ms']['median']:.2f} / "
        f"{warm['cpu_ms']['p95']:.2f} / {warm['cpu_ms']['max']:.2f} ms"
    )
    print("-" * 108)
    print(
        f"{'Phase':<12} {'Cold W':>9} {'Cold C':>9} {'Warm p50 W':>10} {'Warm p95 W':>10} {'Warm max W':>10} "
        f"{'Warm p50 C':>10} {'Warm p95 C':>10} {'Warm max C':>10}"
    )
    for ph in PhaseProfiler.PHASES:
        cw = cold["phases_wall_ms"][ph]
        cc = cold["phases_cpu_ms"][ph]
        wp = warm["phases"][ph]["wall_ms"]
        cp = warm["phases"][ph]["cpu_ms"]
        print(
            f"{ph:<12} {cw:>9.2f} {cc:>9.2f} {wp['median']:>10.2f} {wp['p95']:>10.2f} {wp['max']:>10.2f} "
            f"{cp['median']:>10.2f} {cp['p95']:>10.2f} {cp['max']:>10.2f}"
        )
    print("-" * 108)
    pbg = gct["pauses_by_gen"]
    tbg = gct["tracked_gc_objects"]
    gcc = gct["gc_count"]
    print(
        f"GC Total     : pauses={gct['total_pauses']} (gen0={pbg['gen0']} gen1={pbg['gen1']} gen2={pbg['gen2']}) | "
        f"gen2_full={gct['gen2_full_gc_count']} | total_pause={gct['total_pause_ms']:.2f} ms | "
        f"max_pause={gct['max_single_pause_ms']:.2f} ms | gc_pct_wall={gct['pct_wall']:.2f}%"
    )
    wpbg = warm["gc"]["pauses_by_gen"]
    print(
        f"GC Warm      : pauses={warm['gc']['total_pauses']} (gen0={wpbg['gen0']} gen1={wpbg['gen1']} gen2={wpbg['gen2']}) | "
        f"total_pause={warm['gc']['total_pause_ms']:.2f} ms | max_pause={warm['gc']['max_single_pause_ms']:.2f} ms | "
        f"gc_pct_wall={warm['gc']['pct_wall']:.2f}%"
    )
    print(
        f"GC Objects   : baseline={tbg['baseline']} | cold_end={tbg['cold_end']} | warm_end={tbg['warm_end']} | "
        f"gc_count(cold={tuple(gcc['cold_end'])}, warm={tuple(gcc['warm_end'])})"
    )
    tm = mem.get("tracemalloc") or {}
    tm_cold = tm.get("cold") or {}
    tm_warm = tm.get("warm_end") or {}
    print(
        f"Memory       : RSS cold={mem['rss_cold_mib']:.2f} MiB warm={mem['rss_warm_end_mib']:.2f} MiB "
        f"peak={mem['rss_peak_mib']:.2f} MiB | tracemalloc cold={tm_cold.get('tracemalloc_current_mib', 'n/a')}/"
        f"{tm_cold.get('tracemalloc_peak_mib', 'n/a')} MiB warm={tm_warm.get('tracemalloc_current_mib', 'n/a')}/"
        f"{tm_warm.get('tracemalloc_peak_mib', 'n/a')} MiB"
    )
    print(
        f"Equivalence  : active_opps={eq['final_active_opportunities']} (cold={eq['cold_active_opportunities']}, "
        f"tracked={eq['final_tracked_opportunities']}) | verified_groups={eq['final_verified_match_groups']} "
        f"prov_groups={eq['final_provisional_match_groups']} diag_groups={eq['final_diagnostic_match_groups']} "
        f"exported={eq['final_exported_events']}"
    )
    print(f"Final SHA256 : {eq['final_digest']}")
    print(f"Run   SHA256 : {eq['run_digest']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--events", type=int, default=1200, help="Number of synthetic underlying events (default: 1200)")
    ap.add_argument("--warm-cycles", type=int, default=12, help="Number of warm incremental delta cycles (default: 12)")
    ap.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed (default: 42)")
    ap.add_argument("--mutation-rate", type=float, default=0.075, help="Fraction of fixtures mutated per warm cycle")
    ap.add_argument("--json", dest="json_path", help="Write full JSON benchmark results to <path>")
    ap.add_argument("--no-tracemalloc", action="store_true", help="Skip isolated tracemalloc memory probe pass")
    ap.add_argument("--_tracemalloc-probe", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.events < 10:
        ap.error("--events must be >= 10")
    if args.warm_cycles < 1:
        ap.error("--warm-cycles must be >= 1")
    if not 0.0 < args.mutation_rate <= 1.0:
        ap.error("--mutation-rate must be in (0, 1]")

    if args._tracemalloc_probe:
        probe = _run_pipeline(args.events, args.warm_cycles, args.seed, args.mutation_rate, trace_memory=True)
        print(json.dumps(probe))
        return 0

    report = _run_pipeline(args.events, args.warm_cycles, args.seed, args.mutation_rate, trace_memory=False)
    if not args.no_tracemalloc:
        probe = _run_tracemalloc_subprocess(args.events, args.warm_cycles, args.seed, args.mutation_rate)
        assert probe["digest"] == report["equivalence"]["final_digest"], (
            f"Tracemalloc probe digest mismatch: {probe['digest']} != {report['equivalence']['final_digest']}"
        )
        report["memory"]["tracemalloc"] = probe["tracemalloc"]

    _print_report(report)
    if args.json_path:
        out_path = Path(args.json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
