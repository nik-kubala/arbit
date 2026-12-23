# Quantitative EV, Tail-Risk & Micro-LIVE Readiness Report (R35 Baseline)

> **Generated reproducibly by `surebet.analytics`** from strictly read-only, anonymized `proxmox2` telemetry (`mode=ro`, zero balances, zero credentials, zero PII).
> - **Baseline / Branch:** `ckpt-r35-reliability-hardening-20261223-1337` (`031f2a69`) -> `feat/neon-ev-risk-quant-engine`
> - **Snapshot Timestamp (UTC):** `2026-12-23T16:09:38.298140+00:00` | **Source Mode:** `proxmox2_ssh_ro`
> - **Scope:** 6 Slovak bookmakers (`FortunaSK, NikeSK, Tipos, TipsportSK, Synottip, MonacoBetSK`) — `Stake` strictly excluded
> - **Simulation Config:** deterministic RNG seed `20261223`, `n_paths = 15,000`, ref ROI `2.0%`, ref stake `10 EUR`, base cancel prob `92%`, conditional-active factor `90%`

## Executive Summary

- **Top unlock candidates (micro-`LIVE`):** `FortunaSK -> Tipos` (Tier 1 — Ready First), `NikeSK -> Tipos` (Tier 1 — Ready First), `NikeSK -> FortunaSK` (Tier 2 — Fix Adapter / Gather N), `MonacoBetSK -> FortunaSK` (Tier 2 — Fix Adapter / Gather N).
- **Zero `LIVE` executions so far (`N_LIVE = 0`):** All submit, recheck-submit, and cancel durations (`1.2s / 1.5s / 1.0s` scaled by bookmaker prep ratio) are **explicitly parametric**; prep durations come from real `DRY_RUN` WARM `READY` waterfalls.
- **Identity-verification gate (`TipsportSK`):** `TipsportSK` has **`0`** identity-verified strict 2-leg SK episodes across all 5 pairs — currently a hard `LIVE` blocker in `pilot_engine.py`.
- **Low-sample latency warning (`N < 20`):** TipsportSK (N=6), MonacoBetSK (N=6) — treat those tail quantiles and hazard estimates with wide Wilson confidence bands.
- **Instant rejections vs genuine lifespans:** Of `7207` strict 2-leg SK episodes, `3218` were instant `rejected`/`expired` (0s gate/stale rejections) and `3893` genuinely `ended` (+ `96` right-censored `active`/`interrupted`). Both cohorts are separated honestly below.

## 1. Data Provenance, Filter Funnel & Caveats

- **History spans:** `arb_history.sqlite3` = **`19.80` days**; `pilot_state.sqlite3` (`pilot_attempts`) = **`6.94` days**.
- **Cross-check (not double-counted into `inspector`):** `scanner` producer has `1274` total / `1113` strict 2-leg SK (`824` ended, median dur `14.4s`, median first ROI `1.56%`); `surebets_seen.jsonl` has `1045` lines / `947` SK 2-leg (median dur `38.0s`, median max ROI `1.79%`).

### 1.1 Inspector Episode Filter Funnel

| Stage | Count | Notes |
| --- | --- | --- |
| Total `inspector` episodes (`arb_history`) | 9500 | origin: {'live': 7920, 'legacy_import': 1580} |
| 2-book SK episodes (`Stake` excluded) | 8186 | Excludes multi-book & non-SK |
| Strict 2-leg SK episodes (`len(legs) == 2`) | 7207 | Excludes 3/4/6-leg rows under 2-book keys |
| Genuine `market_ended` (`end_kind == 'ended'`) | 3893 | Primary lifespan cohort |
| Right-censored (`active` / `interrupted`) | 96 | Included as censored in Kaplan-Meier |
| Instant `rejected` / `expired` | 3218 | Separated from genuine market lifespans |
| `identity_verified == 1` (strict 2-leg SK) | 748 | Hard prerequisite for LIVE mode |
| `was_verified == 1` / `publication_verified == 1` | 254 / 0 | `settlement_verified`: 0 |

### 1.2 Bookmaker Active Observation Windows

All pairwise frequencies divide by the exact **overlap days** of the two bookmakers (never the global span), preventing downward bias for newer integrations such as `MonacoBetSK`.

| Bookmaker | First Seen (UTC) | Last Seen (UTC) | Active Days | Episodes |
| --- | --- | --- | --- | --- |
| FortunaSK | 2026-12-03 23:01 | 2026-12-23 16:00 | 19.71 d | 4647 |
| NikeSK | 2026-12-03 20:58 | 2026-12-23 15:33 | 19.77 d | 5899 |
| Tipos | 2026-12-06 00:34 | 2026-12-23 16:00 | 17.64 d | 4879 |
| TipsportSK | 2026-12-07 08:07 | 2026-12-23 16:09 | 16.33 d | 693 |
| Synottip | 2026-12-03 20:58 | 2026-12-23 15:59 | 19.79 d | 1858 |
| MonacoBetSK | 2026-12-13 16:36 | 2026-12-23 15:59 | 9.97 d | 1735 |

### 1.3 Key Honest Methodological Caveats

1. **No `LIVE` fills yet (`N_LIVE = 0`):** Submit (`1.2s`), post-Leg-1 recheck+submit (`1.5s`), and cancel (`1.0s`) timings are parametric (scaled by each bookmaker's WARM prep median ratio clamped to `[0.7, 2.2]s`). Re-calibrate immediately after the first 20–50 micro-`LIVE` fills.
2. **Low-sample flags (`*`):** Any cell with `N < 20` is marked `*` and carries wide Wilson 95% CIs.
3. **Quote-age vs episode-age:** `detected_to_ready_ms` measures from episode `since` (including `DRY_RUN` cooldowns, P50 ~72s), whereas `oldest_odds_to_ready_ms` and `parallel_prep_wall_ms` measure actual execution quote freshness and prep latency.
4. **Settlement verification:** In historical `arb_history` blobs, `settlement` is mostly `unverified` or unset; empirical frequencies therefore represent *detected* arbs, not yet settlement-verified LIVE flow.
5. **Zero-balance / zero-PII enforcement:** Tables referencing account states, private identifiers, tickets, team names, or diagnostic directories are never queried; numeric balance tokens inside error messages are redacted before aggregation.

## 2. Empirical Arbitrage Telemetry — All 15 SK Pairs

- `Counts`: `All 2-leg / Market-ended / ID-verified` (`*` indicates `N_ended < 20`).
- `Freq/day`: `All / Market-ended / ID-verified` normalized by exact pairwise overlap days.
- `KM Surv`: Kaplan-Meier product-limit survival `P(lifespan > t_exec)` combining `market_ended` durations (`event=True`) and right-censored `active`/`interrupted` durations (`event=False`), with 95% CI.

| Pair | Overlap (d) | All / Ended / ID-Ver | Freq/d (All/Mkt/Ver) | ROI P50/P90 | Lifespan s (P25/P50/P75/P90) | t_prep / t_tot | KM P(L > t_prep) | KM P(L > t_tot) | Lockup P50 | DRY OK/N |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| NikeSK × Tipos | 17.62 | 2192 / 1234 / 478 | 124.38 / **70.02** / 27.12 | 1.92% / 4.72% | 9.9 / 25.5 / 81.5 / 212.8 | 5.11s / 12.6s | 85.8% [83.9–87.8%] (1073/1250) | 70.2% [67.6–72.7%] (877/1250) | 7.64h | 9/11 |
| FortunaSK × Tipos | 17.64 | 1700 / 1145 / 49 | 96.36 / **64.90** / 2.78 | 1.65% / 6.34% | 14.1 / 26.3 / 54.1 / 112.5 | 5.02s / 12.5s | 95.1% [93.9–96.4%] (1094/1150) | 81.7% [79.5–84.0%] (940/1150) | 9.20h | 50/74 |
| NikeSK × Synottip | 19.77 | 792 / 497 / 37 | 40.05 / **25.13** / 1.87 | 1.50% / 5.74% | 21.7 / 37.4 / 136.6 / 313.2 | 5.99s / 13.5s | 88.6% [85.8–91.4%] (444/501) | 85.4% [82.3–88.5%] (428/501) | 14.02h | 3/11 |
| MonacoBetSK × TipsportSK | 9.97 | 139 / 126 / 0 | 13.94 / **12.63** / 0.00 | 1.59% / 3.86% | 20.3 / 42.9 / 127.1 / 318.9 | 8.31s / 15.8s | 93.8% [89.6–97.9%] (122/130) | 81.2% [74.5–88.0%] (106/130) | 6.66h | 0/6 |
| FortunaSK × NikeSK | 19.69 | 673 / 216 / 20 | 34.18 / **10.97** / 1.02 | 1.52% / 3.49% | 14.3 / 34.7 / 101.4 / 223.6 | 5.11s / 12.6s | 89.2% [85.2–93.2%] (207/232) | 78.4% [73.2–83.7%] (182/232) | 12.30h | 11/39 |
| MonacoBetSK × NikeSK | 9.96 | 522 / 107 / 11 | 52.43 / **10.75** / 1.10 | 1.92% / 4.26% | 13.0 / 26.1 / 46.2 / 413.3 | 8.31s / 15.8s | 84.3% [77.4–91.1%] (91/108) | 71.3% [62.8–79.8%] (77/108) | 7.96h | 1/8 |
| FortunaSK × MonacoBetSK | 9.97 | 166 / 105 / 37 | 16.64 / **10.53** / 3.71 | 2.06% / 5.16% | 20.7 / 39.4 / 77.7 / 374.1 | 8.31s / 15.8s | 86.1% [79.8–92.4%] (99/115) | 78.3% [70.7–85.8%] (90/115) | 4.61h | 0/28 |
| FortunaSK × Synottip | 19.71 | 528 / 142 / 51 | 26.79 / **7.21** / 2.59 | 1.92% / 4.70% | 6.5 / 21.0 / 63.6 / 326.2 | 5.99s / 13.5s | 79.3% [73.2–85.4%] (134/169) | 69.2% [62.3–76.2%] (117/169) | 14.71h | 0/2 |
| MonacoBetSK × Tipos | 9.97 | 76 / 54 / 16 | 7.62 / **5.41** / 1.60 | 1.96% / 4.59% | 6.7 / 15.0 / 17.6 / 21.4 | 8.31s / 15.8s | 68.5% [56.1–80.9%] (37/54) | 42.6% [29.4–55.8%] (23/54) | 9.03h | 1/4 |
| Synottip × Tipos | 17.64 | 190 / 80 / 33 | 10.77 / **4.53** / 1.87 | 2.96% / 6.06% | 3.2 / 4.7 / 12.4 / 20.9 | 5.99s / 13.5s | 44.7% [34.1–55.3%] (38/85) | 21.2% [12.5–29.9%] (18/85) | 12.99h | 0/4 |
| Synottip × TipsportSK | 16.33 | 51 / 46 / 0 | 3.12 / **2.82** / 0.00 | 2.65% / 3.83% | 15.2 / 37.4 / 124.1 / 196.8 | 5.99s / 13.5s | 87.0% [77.2–96.7%] (40/46) | 78.3% [66.3–90.2%] (36/46) | 16.50h | 0/7 |
| MonacoBetSK × Synottip | 9.97 | 47 / 28 / 16 | 4.71 / **2.81** / 1.60 | 2.02% / 5.79% | 13.5 / 23.1 / 33.8 / 47.0 | 8.31s / 15.8s | 85.7% [72.8–98.7%] (24/28) | 71.4% [54.7–88.2%] (20/28) | 7.12h | 0/2 |
| Tipos × TipsportSK | 16.33 | 53 / 43 / 0 | 3.25 / **2.63** / 0.00 | 1.84% / 6.21% | 14.8 / 28.1 / 114.8 / 589.7 | 5.66s / 13.1s | 87.2% [77.7–96.8%] (41/47) | 78.7% [67.0–90.4%] (37/47) | 16.53h | 0/13 |
| FortunaSK × TipsportSK | 16.33 | 43 / 38 / 0 | 2.63 / **2.33** / 0.00 | 1.64% / 2.60% | 20.2 / 65.9 / 128.3 / 312.7 | 5.66s / 13.1s | 90.2% [81.2–99.3%] (37/41) | 87.8% [77.8–97.8%] (36/41) | 22.31h | 1/2 |
| NikeSK × TipsportSK | 16.31 | 35 / 32 / 0 | 2.15 / **1.96** / 0.00 | 1.67% / 4.16% | 38.2 / 66.9 / 116.5 / 310.5 | 5.66s / 13.1s | 93.9% [85.8–100.0%] (31/33) | 93.9% [85.8–100.0%] (31/33) | 26.33h | 1/1 |

## 3. Per-Sport & Per-Market-Family Telemetry

### 3.1 By Sport

| Sport | All / Ended / ID-Ver | Mkt/d | ROI P50/P90 | Lifespan s (P25/50/75/90) | KM @6s | KM @12s | Lockup P50 | DRY-RUN Outcomes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| basketball | 3934 / 2617 / 562 | 132.18 | 1.70% / 4.88% | 12.5 / 26.5 / 68.8 / 196.4 | 86.4% | 76.8% | 9.16h | 53/92 (mkt=6, tech=22, grd=11) |
| soccer | 1377 / 306 / 48 | 15.45 | 1.64% / 4.16% | 13.5 / 31.9 / 122.2 / 533.7 | 86.7% | 78.8% | 16.46h | 13/55 (mkt=1, tech=38, grd=2) |
| handball | 676 / 425 / 115 | 21.47 | 2.50% / 6.60% | 14.8 / 27.8 / 81.9 / 195.9 | 92.4% | 87.3% | 4.95h | 0/24 (mkt=0, tech=18, grd=6) |
| icehockey | 644 / 352 / 3 | 17.78 | 1.50% / 2.14% | 14.3 / 28.1 / 63.2 / 212.0 | 94.4% | 78.8% | 29.17h | 0/10 (mkt=0, tech=3, grd=7) |
| volleyball | 333 / 147 / 16 | 7.42 | 2.08% / 4.26% | 14.3 / 44.2 / 99.3 / 332.5 | 82.1% | 80.1% | 13.58h | 11/28 (mkt=2, tech=14, grd=1) |
| tennis | 140 / 8 * / 2 | 0.40 | 2.00% / 8.26% | 0.0 / 9.3 / 15.3 / 79.6 | 62.5% | 37.5% | 13.08h | 0/1 (mkt=0, tech=1, grd=0) |
| tabletennis | 102 / 37 / 2 | 1.87 | 2.49% / 6.03% | 0.0 / 4.5 / 18.6 / 62.7 | 52.4% | 47.6% | 1.79h | 0/2 (mkt=1, tech=1, grd=0) |
| esports | 1 / 1 * / 0 | 0.05 | 2.60% / 2.60% | 3.5 / 3.5 / 3.5 / 3.5 | 0.0% | 0.0% | 17.64h | 0/0 (mkt=0, tech=0, grd=0) |

### 3.2 By Canonical Market Family

| Market Family | All / Ended / ID-Ver | Mkt/d | ROI P50/P90 | Lifespan s (P25/50/75/90) | KM @6s | KM @12s | Lockup P50 | DRY-RUN Outcomes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pts_ah | 2539 / 1548 / 520 | 78.18 | 1.92% / 5.12% | 9.9 / 24.9 / 81.4 / 233.7 | 83.2% | 72.4% | 8.74h | 16/35 (mkt=5, tech=11, grd=3) |
| team_totals | 951 / 335 / 57 | 16.92 | 2.60% / 6.60% | 12.5 / 21.5 / 47.1 / 140.9 | 82.9% | 76.1% | 4.78h | 5/36 (mkt=1, tech=22, grd=8) |
| pts_totals | 856 / 710 / 12 | 35.86 | 1.43% / 3.10% | 17.1 / 29.7 / 57.6 / 100.8 | 95.5% | 87.1% | 9.15h | 35/44 (mkt=0, tech=3, grd=6) |
| h2h | 778 / 553 / 23 | 27.93 | 1.52% / 4.19% | 18.6 / 31.4 / 83.8 / 215.2 | 88.3% | 85.1% | 13.89h | 1/39 (mkt=4, tech=25, grd=9) |
| other | 582 / 348 / 92 | 17.58 | 1.43% / 4.02% | 11.3 / 24.2 / 81.8 / 263.1 | 93.3% | 75.1% | 8.06h | 0/0 (mkt=0, tech=0, grd=0) |
| ah | 569 / 81 / 7 | 4.09 | 2.06% / 4.06% | 11.0 / 24.2 / 262.4 / 920.4 | 87.4% | 73.6% | 36.35h | 2/6 (mkt=0, tech=3, grd=0) |
| sets_periods | 471 / 162 / 20 | 8.18 | 2.51% / 5.58% | 8.0 / 25.3 / 65.2 / 228.7 | 78.8% | 72.1% | 7.61h | 12/26 (mkt=0, tech=14, grd=0) |
| totals | 308 / 34 / 6 | 1.72 | 1.51% / 3.35% | 10.6 / 23.6 / 48.2 / 197.0 | 76.5% | 64.7% | 23.77h | 4/8 (mkt=0, tech=3, grd=1) |
| btts | 153 / 122 / 11 | 6.16 | 1.59% / 2.72% | 31.1 / 63.8 / 176.9 / 478.6 | 94.4% | 91.9% | 8.69h | 2/18 (mkt=0, tech=16, grd=0) |

## 4. Execution Latency Waterfalls & Failure-Mode Breakdown

### 4.1 Global WARM Waterfall Timings (ms)

| Metric | Quantiles (ms) |
| --- | --- |
| detected_to_ready_ms | N=145 | P25=7391 | P50=72128 | P75=661089 | P90=1584908 |
| oldest_odds_to_ready_ms | N=145 | P25=8368 | P50=10605 | P75=14550 | P90=22784 |
| parallel_prep_wall_ms | N=145 | P25=2345 | P50=2640 | P75=3574 | P90=5608 |
| quote_age_at_detect_ms | N=145 | P25=4937 | P50=7489 | P75=11245 | P90=18250 |

### 4.2 Per-Bookmaker WARM Latency & Outcome Rates

Model calibration strictly uses **WARM `READY`** prep timings (avoiding early-abort bias where failed attempts terminate faster than full fills); fallback to ALL warm only when `N_READY < 3`.

| Bookmaker | WARM READY (ms) | WARM ALL P50 | Stage Medians (ms) | LogNormal (sec) | Ready Rate | Odds-Shifted Rate | Rejected Rate | Arb-History Odds-Down |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| FortunaSK | N=90 | P25=2070 | P50=2316 | P75=3050 | P90=9404 | 2347 ms (N=113) | br=26 / login=194 / open=423 / sel=1077 / stake=606 | μ=1.112, σ=0.611 | 78.6% [70.4–85.1%] (92/117) | 3.4% [1.3–8.5%] (4/117) | 13.7% [8.6–21.1%] (16/117) | 0.3% [0.1–0.5%] (8/3110) |
| NikeSK | N=28 | P25=2081 | P50=2410 | P75=3718 | P90=4137 | 2202 ms (N=59) | br=33 / login=362 / open=274 / sel=780 / stake=376 | μ=1.042, σ=0.522 | 46.7% [34.6–59.1%] (28/60) | 3.3% [0.9–11.4%] (2/60) | 38.3% [27.1–51.0%] (23/60) | 0.0% [0.0–0.1%] (1/4214) |
| Tipos | N=64 | P25=1919 | P50=2214 | P75=2384 | P90=3940 | 2178 ms (N=68) | br=35 / login=108 / open=132 / sel=1242 / stake=660 | μ=0.820, σ=0.300 | 83.3% [74.6–89.5%] (80/96) | 5.2% [2.2–11.6%] (5/96) | 10.4% [5.8–18.1%] (10/96) | 0.3% [0.2–0.5%] (13/4211) |
| TipsportSK | N=6 * | P25=2683 | P50=2959 | P75=3009 | P90=5948 | 2198 ms (N=24) | br=4 / login=84 / open=1241 / sel=762 / stake=554 | μ=1.220, σ=0.479 | 20.7% [9.8–38.4%] (6/29) | 0.0% [0.0–11.7%] (0/29) | 79.3% [61.6–90.2%] (23/29) | 2.8% [1.5–5.2%] (9/321) |
| Synottip | N=20 | P25=2856 | P50=3286 | P75=3604 | P90=3780 | 3176 ms (N=24) | br=9 / login=126 / open=1168 / sel=938 / stake=614 | μ=1.188, σ=0.281 | 80.8% [62.1–91.5%] (21/26) | 15.4% [6.2–33.5%] (4/26) | 3.8% [0.7–18.9%] (1/26) | 0.5% [0.3–1.0%] (8/1608) |
| MonacoBetSK | N=6 * | P25=2745 | P50=5608 | P75=8008 | P90=8577 | 2827 ms (N=33) | br=70 / login=443 / open=6 / sel=3594 / stake=1110 | μ=1.460, σ=0.776 | 15.8% [7.4–30.4%] (6/38) | 7.9% [2.7–20.8%] (3/38) | 65.8% [49.9–78.8%] (25/38) | 0.4% [0.2–1.1%] (4/950) |

### 4.3 `pilot_attempts` Outcome Taxonomy & `pilot_skips`

- **Total SK attempts:** `212` | **Completion:** `36.3%` (`77/212`) | **Technical reliability:** `44.3%` (`77/174` excluding market/guard/access).
- **Category split:** `success=77`, `market (odds_dropped/suspended)=11`, `guard=27`, `technical=97`, `access=0`.

| Failure / Outcome Code | Count |
| --- | --- |
| dry_run_complete | 77 |
| selection_not_found | 38 |
| exec_broker_busy | 14 |
| hit_target_blocked | 12 |
| betslip_leg_unverified | 12 |
| betslip_not_empty | 11 |
| odds_dropped | 10 |
| cpu_psi_guard | 10 |
| market_not_found | 9 |
| betslip_leg_selection_mismatch | 7 |
| oo_frame_invalidated | 3 |
| insufficient_balance | 2 |

**`pilot_skips` summary** (total `50`, ROI P50 `1.64%`):

| Skip Reason Code | Count |
| --- | --- |
| dry_run_match_cooldown | 36 |
| dry_run_opp_cooldown | 11 |
| cpu_psi_guard | 2 |
| single_flight_busy | 1 |

## 5. Monte Carlo EV, Tail Risk (CVaR 95%) & Break-Even ROI Floors

### 5.1 Per-Pair Break-Even ROI Floor & Tail Risk (All 15 SK Pairs, Optimal Leg Order)

Evaluated at reference ROI `2.0%`, base online cancel `92%`, conditional-active factor `90%`, re-hedge mean loss `10%` of Leg 1, naked-ride probability `20%` (`vig=5%`, `adverse=4%`). `BE Discrete (10 €)` reflects exact `WholeEuroAlloc` rounding step-function drag.

| Optimal Order | BE Cont. (10€) | BE Cont. (15€) | BE Whole-€ (10€) | EV/sub @2% (10€) | CVaR 95% (10€) | €-Round Drag (10€) | P(L2 fail) | P(cancel eff) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| NikeSK -> Synottip | 0.03% | 0.03% | 4.56% | +0.1886 | -0.046 | 0.199 | 7.32% | 92.0% |
| MonacoBetSK -> Synottip | 0.06% | 0.06% | 3.30% | +0.1840 | -0.166 | 0.199 | 6.85% | 82.8% |
| FortunaSK -> Tipos | 0.05% | 0.05% | 3.98% | +0.1779 | -0.117 | 0.199 | 10.33% | 92.0% |
| NikeSK -> Tipos | 0.06% | 0.06% | 1.71% | +0.1744 | -0.163 | 0.170 | 11.54% | 92.0% |
| NikeSK -> FortunaSK | 0.07% | 0.07% | 5.31% | +0.1706 | -0.189 | 0.202 | 13.57% | 92.0% |
| TipsportSK -> Synottip | 0.13% | 0.13% | 4.23% | +0.1650 | -0.489 | 0.201 | 13.33% | 82.8% |
| FortunaSK -> Synottip | 0.08% | 0.08% | 5.82% | +0.1626 | -0.257 | 0.199 | 16.10% | 92.0% |
| TipsportSK -> Tipos | 0.13% | 0.13% | 1.64% | +0.1578 | -0.453 | 0.150 | 13.37% | 82.8% |
| MonacoBetSK -> Tipos | 0.17% | 0.17% | 1.50% | +0.1544 | -0.552 | 0.138 | 16.78% | 82.8% |
| MonacoBetSK -> FortunaSK | 0.13% | 0.13% | 1.63% | +0.1523 | -0.560 | 0.150 | 13.91% | 82.8% |
| TipsportSK -> FortunaSK | 0.18% | 0.18% | 2.33% | +0.1517 | -0.591 | 0.200 | 16.27% | 82.8% |
| Tipos -> Synottip | 0.14% | 0.14% | 5.09% | +0.1457 | -0.319 | 0.201 | 27.52% | 92.0% |
| MonacoBetSK -> NikeSK | 0.25% | 0.25% | 3.03% | +0.1425 | -0.775 | 0.200 | 26.80% | 82.8% |
| NikeSK -> TipsportSK | 0.16% | 0.16% | 2.84% | +0.1372 | -0.411 | 0.200 | 27.92% | 92.0% |
| TipsportSK -> MonacoBetSK | 0.27% | 0.27% | 0.66% | +0.1353 | -0.834 | 0.090 | 26.82% | 82.8% |

### 5.2 Continuous ROI × Stake × Cancel-Reliability Sweep (`NikeSK -> FortunaSK`)

| Stake € | p_cancel | ROI | EV/sub € | EV bps | EV/att € | CVaR95 € | Sharpe | BE ROI | €-Drag |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 5 | 85% | 0.5% | +0.0187 | +37.4 | +0.0057 | -0.203 | 0.102 | 0.12% | 0.000 |
| 5 | 85% | 1.0% | +0.0405 | +80.9 | +0.0124 | -0.203 | 0.217 | 0.12% | 0.000 |
| 5 | 85% | 1.5% | +0.0622 | +124.4 | +0.0191 | -0.203 | 0.330 | 0.12% | 0.000 |
| 5 | 85% | 2.0% | +0.0839 | +167.9 | +0.0258 | -0.203 | 0.440 | 0.12% | 0.000 |
| 5 | 85% | 2.5% | +0.1057 | +211.4 | +0.0325 | -0.203 | 0.545 | 0.12% | 0.000 |
| 5 | 85% | 3.0% | +0.1274 | +254.9 | +0.0391 | -0.203 | 0.647 | 0.12% | 0.000 |
| 5 | 85% | 3.5% | +0.1492 | +298.4 | +0.0458 | -0.203 | 0.744 | 0.12% | 0.000 |
| 5 | 85% | 4.0% | +0.1709 | +341.9 | +0.0525 | -0.203 | 0.836 | 0.12% | 0.000 |
| 5 | 95% | 0.5% | +0.0189 | +37.7 | +0.0058 | -0.077 | 0.195 | 0.04% | 0.000 |
| 5 | 95% | 1.0% | +0.0405 | +81.1 | +0.0125 | -0.077 | 0.411 | 0.04% | 0.000 |
| 5 | 95% | 1.5% | +0.0622 | +124.5 | +0.0191 | -0.077 | 0.614 | 0.04% | 0.000 |
| 5 | 95% | 2.0% | +0.0839 | +167.8 | +0.0258 | -0.077 | 0.802 | 0.04% | 0.000 |
| 5 | 95% | 2.5% | +0.1056 | +211.2 | +0.0324 | -0.077 | 0.974 | 0.04% | 0.000 |
| 5 | 95% | 3.0% | +0.1273 | +254.5 | +0.0391 | -0.077 | 1.128 | 0.04% | 0.000 |
| 5 | 95% | 3.5% | +0.1489 | +297.9 | +0.0458 | -0.077 | 1.266 | 0.04% | 0.000 |
| 5 | 95% | 4.0% | +0.1706 | +341.2 | +0.0524 | -0.077 | 1.389 | 0.04% | 0.000 |
| 5 | 98% | 0.5% | +0.0220 | +44.0 | +0.0068 | -0.014 | 0.420 | 0.02% | 0.000 |
| 5 | 98% | 1.0% | +0.0437 | +87.3 | +0.0134 | -0.014 | 0.798 | 0.02% | 0.000 |
| 5 | 98% | 1.5% | +0.0653 | +130.7 | +0.0201 | -0.014 | 1.122 | 0.02% | 0.000 |
| 5 | 98% | 2.0% | +0.0870 | +174.0 | +0.0267 | -0.014 | 1.387 | 0.02% | 0.000 |
| 5 | 98% | 2.5% | +0.1087 | +217.4 | +0.0334 | -0.014 | 1.599 | 0.02% | 0.000 |
| 5 | 98% | 3.0% | +0.1304 | +260.8 | +0.0401 | -0.014 | 1.766 | 0.02% | 0.000 |
| 5 | 98% | 3.5% | +0.1521 | +304.1 | +0.0467 | -0.014 | 1.897 | 0.02% | 0.000 |
| 5 | 98% | 4.0% | +0.1737 | +347.5 | +0.0534 | -0.014 | 2.000 | 0.02% | 0.000 |
| 10 | 85% | 0.5% | +0.0374 | +37.4 | +0.0115 | -0.406 | 0.102 | 0.12% | 0.000 |
| 10 | 85% | 1.0% | +0.0809 | +80.9 | +0.0249 | -0.406 | 0.217 | 0.12% | 0.000 |
| 10 | 85% | 1.5% | +0.1244 | +124.4 | +0.0382 | -0.406 | 0.330 | 0.12% | 0.000 |
| 10 | 85% | 2.0% | +0.1679 | +167.9 | +0.0516 | -0.406 | 0.440 | 0.12% | 0.000 |
| 10 | 85% | 2.5% | +0.2114 | +211.4 | +0.0649 | -0.406 | 0.545 | 0.12% | 0.000 |
| 10 | 85% | 3.0% | +0.2549 | +254.9 | +0.0783 | -0.406 | 0.647 | 0.12% | 0.000 |
| 10 | 85% | 3.5% | +0.2984 | +298.4 | +0.0917 | -0.406 | 0.744 | 0.12% | 0.000 |
| 10 | 85% | 4.0% | +0.3419 | +341.9 | +0.1050 | -0.406 | 0.836 | 0.12% | 0.000 |
| 10 | 95% | 0.5% | +0.0377 | +37.7 | +0.0116 | -0.153 | 0.195 | 0.04% | 0.000 |
| 10 | 95% | 1.0% | +0.0811 | +81.1 | +0.0249 | -0.153 | 0.411 | 0.04% | 0.000 |
| 10 | 95% | 1.5% | +0.1245 | +124.5 | +0.0382 | -0.153 | 0.614 | 0.04% | 0.000 |
| 10 | 95% | 2.0% | +0.1678 | +167.8 | +0.0516 | -0.153 | 0.802 | 0.04% | 0.000 |
| 10 | 95% | 2.5% | +0.2112 | +211.2 | +0.0649 | -0.153 | 0.974 | 0.04% | 0.000 |
| 10 | 95% | 3.0% | +0.2545 | +254.5 | +0.0782 | -0.153 | 1.128 | 0.04% | 0.000 |
| 10 | 95% | 3.5% | +0.2979 | +297.9 | +0.0915 | -0.153 | 1.266 | 0.04% | 0.000 |
| 10 | 95% | 4.0% | +0.3412 | +341.2 | +0.1048 | -0.153 | 1.389 | 0.04% | 0.000 |
| 10 | 98% | 0.5% | +0.0440 | +44.0 | +0.0135 | -0.029 | 0.420 | 0.02% | 0.000 |
| 10 | 98% | 1.0% | +0.0873 | +87.3 | +0.0268 | -0.029 | 0.798 | 0.02% | 0.000 |
| 10 | 98% | 1.5% | +0.1307 | +130.7 | +0.0401 | -0.029 | 1.122 | 0.02% | 0.000 |
| 10 | 98% | 2.0% | +0.1740 | +174.0 | +0.0535 | -0.029 | 1.387 | 0.02% | 0.000 |
| 10 | 98% | 2.5% | +0.2174 | +217.4 | +0.0668 | -0.029 | 1.599 | 0.02% | 0.000 |
| 10 | 98% | 3.0% | +0.2608 | +260.8 | +0.0801 | -0.029 | 1.766 | 0.02% | 0.000 |
| 10 | 98% | 3.5% | +0.3041 | +304.1 | +0.0934 | -0.029 | 1.897 | 0.02% | 0.000 |
| 10 | 98% | 4.0% | +0.3475 | +347.5 | +0.1067 | -0.029 | 2.000 | 0.02% | 0.000 |
| 15 | 85% | 0.5% | +0.0561 | +37.4 | +0.0172 | -0.609 | 0.102 | 0.12% | 0.000 |
| 15 | 85% | 1.0% | +0.1214 | +80.9 | +0.0373 | -0.609 | 0.217 | 0.12% | 0.000 |
| 15 | 85% | 1.5% | +0.1866 | +124.4 | +0.0573 | -0.609 | 0.330 | 0.12% | 0.000 |
| 15 | 85% | 2.0% | +0.2518 | +167.9 | +0.0774 | -0.609 | 0.440 | 0.12% | 0.000 |
| 15 | 85% | 2.5% | +0.3171 | +211.4 | +0.0974 | -0.609 | 0.545 | 0.12% | 0.000 |
| 15 | 85% | 3.0% | +0.3823 | +254.9 | +0.1174 | -0.609 | 0.647 | 0.12% | 0.000 |
| 15 | 85% | 3.5% | +0.4475 | +298.4 | +0.1375 | -0.609 | 0.744 | 0.12% | 0.000 |
| 15 | 85% | 4.0% | +0.5128 | +341.9 | +0.1575 | -0.609 | 0.836 | 0.12% | 0.000 |
| 15 | 95% | 0.5% | +0.0566 | +37.7 | +0.0174 | -0.230 | 0.195 | 0.04% | 0.000 |
| 15 | 95% | 1.0% | +0.1216 | +81.1 | +0.0374 | -0.230 | 0.411 | 0.04% | 0.000 |
| 15 | 95% | 1.5% | +0.1867 | +124.5 | +0.0573 | -0.230 | 0.614 | 0.04% | 0.000 |
| 15 | 95% | 2.0% | +0.2517 | +167.8 | +0.0773 | -0.230 | 0.802 | 0.04% | 0.000 |
| 15 | 95% | 2.5% | +0.3168 | +211.2 | +0.0973 | -0.230 | 0.974 | 0.04% | 0.000 |
| 15 | 95% | 3.0% | +0.3818 | +254.5 | +0.1173 | -0.230 | 1.128 | 0.04% | 0.000 |
| 15 | 95% | 3.5% | +0.4468 | +297.9 | +0.1373 | -0.230 | 1.266 | 0.04% | 0.000 |
| 15 | 95% | 4.0% | +0.5119 | +341.2 | +0.1572 | -0.230 | 1.389 | 0.04% | 0.000 |
| 15 | 98% | 0.5% | +0.0659 | +44.0 | +0.0203 | -0.043 | 0.420 | 0.02% | 0.000 |
| 15 | 98% | 1.0% | +0.1310 | +87.3 | +0.0402 | -0.043 | 0.798 | 0.02% | 0.000 |
| 15 | 98% | 1.5% | +0.1960 | +130.7 | +0.0602 | -0.043 | 1.122 | 0.02% | 0.000 |
| 15 | 98% | 2.0% | +0.2611 | +174.0 | +0.0802 | -0.043 | 1.387 | 0.02% | 0.000 |
| 15 | 98% | 2.5% | +0.3261 | +217.4 | +0.1002 | -0.043 | 1.599 | 0.02% | 0.000 |
| 15 | 98% | 3.0% | +0.3911 | +260.8 | +0.1202 | -0.043 | 1.766 | 0.02% | 0.000 |
| 15 | 98% | 3.5% | +0.4562 | +304.1 | +0.1401 | -0.043 | 1.897 | 0.02% | 0.000 |
| 15 | 98% | 4.0% | +0.5212 | +347.5 | +0.1601 | -0.043 | 2.000 | 0.02% | 0.000 |

### 5.3 Whole-Euro Discretization Impact (`NikeSK -> FortunaSK`, `WholeEuroAlloc`, `p_cancel=90%`)

At asymmetric leg shares (e.g., `46.8% / 53.2%`), whole-euro `1 EUR` step sizes make small caps (`5–10 EUR`) infeasible below ~`5.3%` ROI; stepping up to the **`15 EUR`** hard pilot cap unlocks `(7 €, 8 €)` down to `0.31%` ROI with ~`0.03 €` rounding drag.

| Stake Cap € | ROI | EV/sub € | CVaR95 € | BE Whole-€ | €-Drag |
| --- | --- | --- | --- | --- | --- |
| 5 | 0.5% | +0.0000 | 0.000 | 6.74% | 0.025 |
| 5 | 1.0% | +0.0000 | 0.000 | 6.74% | 0.050 |
| 5 | 1.5% | +0.0000 | 0.000 | 6.74% | 0.075 |
| 5 | 2.0% | +0.0000 | 0.000 | 6.74% | 0.101 |
| 5 | 2.5% | +0.0000 | 0.000 | 6.74% | 0.125 |
| 5 | 3.0% | +0.0000 | 0.000 | 6.74% | 0.149 |
| 5 | 3.5% | +0.0000 | 0.000 | 6.74% | 0.176 |
| 5 | 4.0% | +0.0000 | 0.000 | 6.74% | 0.200 |
| 10 | 0.5% | +0.0000 | 0.000 | 5.31% | 0.050 |
| 10 | 1.0% | +0.0000 | 0.000 | 5.31% | 0.100 |
| 10 | 1.5% | +0.0000 | 0.000 | 5.31% | 0.149 |
| 10 | 2.0% | +0.0000 | 0.000 | 5.31% | 0.202 |
| 10 | 2.5% | +0.0000 | 0.000 | 5.31% | 0.249 |
| 10 | 3.0% | +0.0000 | 0.000 | 5.31% | 0.299 |
| 10 | 3.5% | +0.0000 | 0.000 | 5.31% | 0.351 |
| 10 | 4.0% | +0.0000 | 0.000 | 5.31% | 0.401 |
| 15 | 0.5% | +0.0402 | -0.310 | 0.31% | 0.024 |
| 15 | 1.0% | +0.1010 | -0.310 | 0.31% | 0.030 |
| 15 | 1.5% | +0.1618 | -0.310 | 0.31% | 0.034 |
| 15 | 2.0% | +0.2313 | -0.310 | 0.31% | 0.033 |
| 15 | 2.5% | +0.2921 | -0.310 | 0.31% | 0.034 |
| 15 | 3.0% | +0.3615 | -0.310 | 0.31% | 0.028 |
| 15 | 3.5% | +0.4223 | -0.310 | 0.31% | 0.037 |
| 15 | 4.0% | +0.4918 | -0.310 | 0.31% | 0.031 |

### 5.4 Storno-Slippage & Tail-Stress Break-Even Sensitivity (`NikeSK -> FortunaSK`, 10 € continuous)

Shows why zero-slippage continuous `BE ROI` looks tiny (`0.03%–0.27%`), and how quickly real-world storno friction (slippage/abuse penalty or lower cancel reliability) + severe unhedged loss (`p_naked=35%, rehedge=15%, p_fail2>=25%`) pushes the required ROI floor above `1%`.

| p_cancel | Storno Slippage | P(L2 fail) Base | BE Base | BE Severe Stress |
| --- | --- | --- | --- | --- |
| 75% | 0.0% | 13.6% | 0.20% | 0.60% |
| 75% | 0.5% | 13.6% | 0.24% | 0.67% |
| 75% | 1.0% | 13.6% | 0.27% | 0.74% |
| 75% | 2.0% | 13.6% | 0.33% | 0.87% |
| 85% | 0.0% | 13.6% | 0.12% | 0.36% |
| 85% | 0.5% | 13.6% | 0.16% | 0.44% |
| 85% | 1.0% | 13.6% | 0.19% | 0.51% |
| 85% | 2.0% | 13.6% | 0.27% | 0.66% |
| 92% | 0.0% | 13.6% | 0.07% | 0.19% |
| 92% | 0.5% | 13.6% | 0.10% | 0.27% |
| 92% | 1.0% | 13.6% | 0.14% | 0.36% |
| 92% | 2.0% | 13.6% | 0.22% | 0.52% |
| 98% | 0.0% | 13.6% | 0.02% | 0.05% |
| 98% | 0.5% | 13.6% | 0.06% | 0.14% |
| 98% | 1.0% | 13.6% | 0.10% | 0.22% |
| 98% | 2.0% | 13.6% | 0.18% | 0.40% |

## 6. Optimal Leg-Ordering Matrix (All 15 SK Pairs)

**Hard invariant enforced:** `Synottip` (`online_cancel_supported = False`) is **NEVER** Leg 1 in any of its 5 pairs. Counterfactual `Synottip -> Partner` EV is shown strictly as diagnostic proof of the downside cost.

| Pair | Recommended Order | Mode | EV Rec (€) | EV Rev (€) | Adv (bps) | BE Rec | BE Rev | vs R16 Static | Perturb. (9-pt) | Driver Rationale |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| FortunaSK × MonacoBetSK | **MonacoBetSK -> FortunaSK** | EV-opt | +0.1523 | +0.1313 | +21.0 bps | 0.13% | 0.15% | FLIP (R16: FortunaSK->MonacoBetSK) | Stable | MonacoBetSK->FortunaSK leads by +21.0 bps: Leg-2 fail 13.9% vs 27.6%; lower risk outweighs MonacoBetSK conditional cancel. |
| FortunaSK × NikeSK | **NikeSK -> FortunaSK** | EV-opt | +0.1706 | +0.1448 | +25.8 bps | 0.07% | 0.13% | FLIP (R16: FortunaSK->NikeSK) | Stable | NikeSK->FortunaSK leads by +25.8 bps: Leg-2 fail 13.6% vs 26.9%. |
| FortunaSK × Synottip | **FortunaSK -> Synottip** | HARD (LEG2_ONLY) | +0.1626 | +0.0672 | +95.3 bps | 0.08% | 1.26% | YES | Stable | Hard constraint: Synottip lacks online cancel (LEG2_ONLY); FortunaSK->Synottip EV advantage +95.3 bps vs counterfactual. |
| FortunaSK × Tipos | **FortunaSK -> Tipos** | EV-opt | +0.1779 | +0.1718 | +6.1 bps | 0.05% | 0.06% | YES | Stable | FortunaSK->Tipos leads by +6.1 bps: Leg-2 fail 10.3% vs 12.9%; cancel window 600s vs 60s. |
| FortunaSK × TipsportSK | **TipsportSK -> FortunaSK** | EV-opt | +0.1517 | +0.1352 | +16.5 bps | 0.18% | 0.15% | FLIP (R16: FortunaSK->TipsportSK) | Stable | TipsportSK->FortunaSK leads by +16.5 bps: Leg-2 fail 16.3% vs 29.3%; lower risk outweighs TipsportSK conditional cancel. |
| MonacoBetSK × NikeSK | **MonacoBetSK -> NikeSK** | EV-opt | +0.1425 | +0.1409 | +1.6 bps | 0.25% | 0.17% | FLIP (R16: NikeSK->MonacoBetSK) | Sensitive | MonacoBetSK->NikeSK leads by +1.6 bps: lower risk outweighs MonacoBetSK conditional cancel; Leg-2 hazard 0.0069/s vs 0.0095/s. |
| MonacoBetSK × Synottip | **MonacoBetSK -> Synottip** | HARD (LEG2_ONLY) | +0.1840 | +0.0239 | +160.0 bps | 0.06% | 1.72% | YES | Stable | Hard constraint: Synottip lacks online cancel (LEG2_ONLY); MonacoBetSK->Synottip EV advantage +160.0 bps vs counterfactual. |
| MonacoBetSK × Tipos | **MonacoBetSK -> Tipos** | EV-opt | +0.1544 | +0.1329 | +21.5 bps | 0.17% | 0.18% | FLIP (R16: Tipos->MonacoBetSK) | Stable | MonacoBetSK->Tipos leads by +21.5 bps: Leg-2 fail 16.8% vs 31.6%; lower risk outweighs MonacoBetSK conditional cancel. |
| MonacoBetSK × TipsportSK | **TipsportSK -> MonacoBetSK** | EV-opt | +0.1353 | +0.1233 | +12.0 bps | 0.27% | 0.34% | FLIP (R16: MonacoBetSK->TipsportSK) | Stable | TipsportSK->MonacoBetSK leads by +12.0 bps: Leg-2 hazard 0.0070/s vs 0.0045/s; gap 3.52s vs 3.85s. |
| NikeSK × Synottip | **NikeSK -> Synottip** | HARD (LEG2_ONLY) | +0.1886 | +0.0118 | +176.8 bps | 0.03% | 1.87% | YES | Stable | Hard constraint: Synottip lacks online cancel (LEG2_ONLY); NikeSK->Synottip EV advantage +176.8 bps vs counterfactual. |
| NikeSK × Tipos | **NikeSK -> Tipos** | EV-opt | +0.1744 | +0.1394 | +35.0 bps | 0.06% | 0.13% | YES | Stable | NikeSK->Tipos leads by +35.0 bps: Leg-2 fail 11.5% vs 27.3%; cancel window 300s vs 60s. |
| NikeSK × TipsportSK | **NikeSK -> TipsportSK** | EV-opt | +0.1372 | +0.1218 | +15.5 bps | 0.16% | 0.32% | YES | Stable | NikeSK->TipsportSK leads by +15.5 bps: NikeSK unconditional cancel vs TipsportSK conditional; cancel window 300s vs 30s. |
| Synottip × Tipos | **Tipos -> Synottip** | HARD (LEG2_ONLY) | +0.1457 | -0.0157 | +161.4 bps | 0.14% | 2.17% | YES | Stable | Hard constraint: Synottip lacks online cancel (LEG2_ONLY); Tipos->Synottip EV advantage +161.4 bps vs counterfactual. |
| Synottip × TipsportSK | **TipsportSK -> Synottip** | HARD (LEG2_ONLY) | +0.1650 | +0.0064 | +158.6 bps | 0.13% | 2.16% | YES | Stable | Hard constraint: Synottip lacks online cancel (LEG2_ONLY); TipsportSK->Synottip EV advantage +158.6 bps vs counterfactual. |
| Tipos × TipsportSK | **TipsportSK -> Tipos** | EV-opt | +0.1578 | +0.1341 | +23.7 bps | 0.13% | 0.16% | FLIP (R16: Tipos->TipsportSK) | Stable | TipsportSK->Tipos leads by +23.7 bps: Leg-2 fail 13.4% vs 28.9%; lower risk outweighs TipsportSK conditional cancel. |

## 7. Closed-Form & Simulated `PARTIAL_ACCEPT` Decision Policy

When Leg 1 accepts fraction `α ∈ (0, 1]` of planned stake `s₁`, choose **storno Leg 1** vs **proportionally hedge Leg 2**:

- `R₁ = o₁ − 1 − o₁ / o₂` (net hedged profit per EUR of accepted Leg 1)
- `L₀ = p_{c,0} c_s + (1 − p_{c,0}) ℓ_u`, `L₁ = p_{c,1} c_s + (1 − p_{c,1}) ℓ_u`
- Marginal hedge gain over immediate storno: `m = (1 − p₂) R₁ + (L₀ − p₂ L₁)`
- Fixed cost hurdle: `C₀ = c_{sub,2} − (1 − p₂) c_{fixed}`
- Continuous indifference cutoff: `α_ev = clamp(C₀ / (s₁ m), 0, 1)` (exact continuity: `EV_hedge(α_ev) = EV_storno(α_ev)`)
- Minimum Leg-2 stake cutoff: `α_min = (s_{2,min} · o₂) / (s₁ · o₁)`; zero-loss min-stake cutoff: `α_0 = s_{2,min} / (s₁ (o₁ − 1))`
- **Discrete whole-euro rule:** `HEDGE_LEG2` iff `s₂'` fits exposure caps, exact `worst_net_cents(s₁', o₁, s₂', o₂) >= 0`, and `EV_hedge > EV_storno` — otherwise `STORNO_LEG1`.

> **Micro-stake insight:** Whole-euro Leg-2 rounding at ~2% ROI creates **discrete rounding dead bands** (`worst_net_cents < 0`). Blindly running `ALWAYS_HEDGE` below `α*` suffers severe over-hedge losses when `s₂_min = 1 EUR` exceeds the proportional stake; `THRESHOLD_POLICY` strictly dominates both `ALWAYS_STORNO` and `ALWAYS_HEDGE` in EV and worst-case loss.
> **Non-cancellable Leg 1 caveat (`Synottip`):** On `Synottip` (which is forbidden as Leg 1 anyway), strictly refusing tiny negative `worst_net_cents` hedges inside dead bands leaves ~0.008 EUR conservatism gap vs taking a tiny negative hedge rather than riding unhedged.

| S₁ | Odds (o₁/o₂) | Cancel? | α_ev | α_min | α_0loss | α* cont | α* disc | Dead Bands | EV Storno | EV Hedge | EV Thresh | Worst (S/H/T) € | Dom? |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 5 € | 2.04 / 2.04 | YES | 0.000 | 0.200 | 0.192 | 0.200 | 0.962 | 4 (e.g. 0.21–0.38) | -0.0212 | -0.2075 | **+0.0145** | -4.75 / -4.75 / **-4.75** | PASS |
| 5 € | 1.50 / 3.20 | YES | 0.000 | 0.427 | 0.400 | 0.427 | 1.000 | 2 (e.g. 0.44–0.80) | -0.0212 | -0.3572 | **-0.0172** | -4.75 / -4.75 / **-4.75** | PASS |
| 5 € | 3.00 / 1.55 | YES | 0.000 | 0.103 | 0.100 | 0.103 | 1.000 | 9 (e.g. 0.11–0.20) | -0.0212 | -0.0490 | **+0.0112** | -4.75 / -4.75 / **-4.75** | PASS |
| 7 € | 2.04 / 2.04 | YES | 0.000 | 0.143 | 0.137 | 0.143 | 0.963 | 6 (e.g. 0.15–0.27) | -0.0297 | -0.1639 | **-0.0199** | -6.65 / -6.65 / **-6.65** | PASS |
| 7 € | 1.50 / 3.20 | YES | 0.000 | 0.305 | 0.286 | 0.305 | 1.000 | 3 (e.g. 0.32–0.57) | -0.0297 | -0.2707 | **+0.0004** | -6.65 / -6.65 / **-6.65** | PASS |
| 7 € | 3.00 / 1.55 | YES | 0.000 | 0.074 | 0.071 | 0.074 | 0.714 | 9 (e.g. 0.08–0.14) | -0.0297 | +0.0265 | **+0.0801** | -6.65 / -6.65 / **-6.65** | PASS |
| 10 € | 2.04 / 2.04 | YES | 0.000 | 0.100 | 0.096 | 0.100 | 0.962 | 9 (e.g. 0.10–0.19) | -0.0424 | +0.0225 | **+0.1180** | -9.50 / -9.50 / **-9.50** | PASS |
| 10 € | 1.50 / 3.20 | YES | 0.000 | 0.213 | 0.200 | 0.213 | 1.000 | 4 (e.g. 0.22–0.40) | -0.0424 | -0.2689 | **-0.0292** | -9.50 / -9.50 / **-9.50** | PASS |
| 10 € | 3.00 / 1.55 | YES | 0.000 | 0.052 | 0.050 | 0.052 | 0.500 | 9 (e.g. 0.06–0.10) | -0.0424 | +0.0836 | **+0.0836** | -9.50 / -9.50 / **-9.50** | PASS |
| 5 € | 2.04 / 2.04 | NO (Synottip) | 0.000 | 0.200 | 0.192 | 0.200 | 0.962 | 4 (e.g. 0.21–0.38) | -0.2669 | -0.2174 | **-0.1513** | -4.75 / -4.75 / **-4.75** | PASS |
| 10 € | 2.04 / 2.04 | NO (Synottip) | 0.000 | 0.100 | 0.096 | 0.100 | 0.962 | 9 (e.g. 0.10–0.19) | -0.5337 | +0.0026 | **-0.0138** | -9.50 / -9.50 / **-9.50** | CHECK |

## 8. 6-Bookmaker Normalized Bankroll Allocation & Turnover

> **Strictly abstract normalized bankroll `B` ONLY** (`500 / 1,000 / 2,000 EUR` parametric examples). Zero real account balances used anywhere.

### 8.1 Normalized Percentage Weights (Sum = 100.0%)

| Regime | Method | FortunaSK | NikeSK | Tipos | TipsportSK | Synottip | MonacoBetSK | Sum |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all6_opportunity_littles_law | littles_law_burst | 19.9% | 25.6% | 21.5% | 8.8% | 13.4% | 10.8% | 100.0% |
| all6_ev_weighted | ev_weighted_poisson_simplex | 19.9% | 25.6% | 21.5% | 8.8% | 13.4% | 10.8% | 100.0% |
| phase1_micro_live_subset | ev_weighted_poisson_simplex | 24.9% | 29.8% | 28.2% | 0.0% | 17.1% | 0.0% | 100.0% |

### 8.2 Parametric Euro Splits & Capital Turnover (`EUR (max concurrent bets)`)

| Regime | B (€) | FortunaSK | NikeSK | Tipos | TipsportSK | Synottip | MonacoBetSK | Daily Vol (Turnover) | Est. +EV/d |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all6_opportunity_littles_law | 500 € | 99.44 € (19) | 128.05 € (23) | 107.53 € (23) | 43.96 € (9) | 66.91 € (13) | 54.11 € (10) | 200.0 € (0.40×) | 3.401 €/d |
| all6_opportunity_littles_law | 1000 € | 198.87 € (38) | 256.10 € (47) | 215.06 € (46) | 87.92 € (18) | 133.83 € (26) | 108.22 € (21) | 200.0 € (0.20×) | 3.401 €/d |
| all6_opportunity_littles_law | 2000 € | 397.75 € (77) | 512.21 € (94) | 430.13 € (93) | 175.83 € (37) | 267.65 € (52) | 216.43 € (43) | 200.0 € (0.10×) | 3.401 €/d |
| all6_ev_weighted | 500 € | 99.44 € (19) | 128.05 € (23) | 107.53 € (23) | 43.96 € (9) | 66.91 € (13) | 54.11 € (10) | 200.0 € (0.40×) | 3.401 €/d |
| all6_ev_weighted | 1000 € | 198.87 € (38) | 256.10 € (47) | 215.06 € (46) | 87.92 € (18) | 133.83 € (26) | 108.22 € (21) | 200.0 € (0.20×) | 3.401 €/d |
| all6_ev_weighted | 2000 € | 397.75 € (77) | 512.21 € (94) | 430.13 € (93) | 175.83 € (37) | 267.65 € (52) | 216.43 € (43) | 200.0 € (0.10×) | 3.401 €/d |
| phase1_micro_live_subset | 500 € | 124.70 € (24) | 149.17 € (27) | 140.86 € (30) | 0.00 € (0) | 85.27 € (16) | 0.00 € (0) | 155.8 € (0.31×) | 2.745 €/d |
| phase1_micro_live_subset | 1000 € | 249.40 € (48) | 298.34 € (55) | 281.73 € (61) | 0.00 € (0) | 170.53 € (33) | 0.00 € (0) | 155.8 € (0.16×) | 2.745 €/d |
| phase1_micro_live_subset | 2000 € | 498.79 € (97) | 596.68 € (110) | 563.46 € (123) | 0.00 € (0) | 341.07 € (66) | 0.00 € (0) | 155.8 € (0.08×) | 2.745 €/d |

**Modeling Notes:**
- Strictly abstract parametric bankroll B only; zero real account balances used.
- Scope restricted to the 6 SK bookmakers (Stake excluded everywhere).
- Empirical freq_per_day_market summed to 234.631/day; scaled by 0.0852x to target_daily_attempts=20.0/day.
- expected_daily_ev_eur counts positive-EV pairs only (negative-EV opportunities skipped), weighted by joint Poisson arrival non-stockout P(X_a <= K_a - 1) * P(X_b <= K_b - 1).
- phase1_micro_live_subset restricts active books to ('FortunaSK', 'NikeSK', 'Tipos', 'Synottip'); excluded books ('TipsportSK', 'MonacoBetSK') are exactly 0.0%.

## 9. Concrete Micro-`LIVE` Unlock Recommendations

### 9.1 Ranked Pair Unlock Order (All 15 SK Pairs)

| # | Readiness Tier | Order (L1 -> L2) | Freq/d (Mkt / Ver) | BE Cont. (10€) | BE Whole-€ (10€) | Active Blockers / Notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Tier 1 — Ready First | **FortunaSK -> Tipos** | 64.90 / 2.78 | 0.05% | 3.98% | None observed |
| 2 | Tier 1 — Ready First | **NikeSK -> Tipos** | 70.02 / 27.12 | 0.06% | 1.71% | None observed |
| 3 | Tier 2 — Fix Adapter / Gather N | **NikeSK -> FortunaSK** | 10.97 / 1.02 | 0.07% | 5.31% | Moderate DRY-RUN completion (28%, 11/39 < 40%) |
| 4 | Tier 2 — Fix Adapter / Gather N | **MonacoBetSK -> FortunaSK** | 10.53 / 3.71 | 0.13% | 1.63% | Low DRY-RUN completion (0%, 0/28) |
| 5 | Tier 2 — Fix Adapter / Gather N | **MonacoBetSK -> NikeSK** | 10.75 / 1.10 | 0.25% | 3.03% | Low DRY-RUN completion (12%, 1/8) |
| 6 | Tier 3 — After Dual-Cancel Pairs | **NikeSK -> Synottip** | 25.13 / 1.87 | 0.03% | 4.56% | Synottip LEG2_ONLY (no online storno); Moderate DRY-RUN completion (27%, 3/11 < 40%) |
| 7 | Tier 3 — After Dual-Cancel Pairs | **MonacoBetSK -> Synottip** | 2.81 / 1.60 | 0.06% | 3.30% | Synottip LEG2_ONLY (no online storno); Sparse DRY-RUN telemetry (N=2) |
| 8 | Tier 3 — After Dual-Cancel Pairs | **FortunaSK -> Synottip** | 7.21 / 2.59 | 0.08% | 5.82% | Synottip LEG2_ONLY (no online storno); Sparse DRY-RUN telemetry (N=2) |
| 9 | Tier 4 — Hold / Blocked | **TipsportSK -> Synottip** | 2.82 / 0.00 | 0.13% | 4.23% | 0 verified-identity episodes (LIVE hard-block); Synottip LEG2_ONLY (no online storno); Low DRY-RUN completion (0%, 0/7) |
| 10 | Tier 4 — Hold / Blocked | **TipsportSK -> Tipos** | 2.63 / 0.00 | 0.13% | 1.64% | 0 verified-identity episodes (LIVE hard-block); Low DRY-RUN completion (0%, 0/13) |
| 11 | Tier 4 — Hold / Blocked | **MonacoBetSK -> Tipos** | 5.41 / 1.60 | 0.17% | 1.50% | Sparse DRY-RUN telemetry (N=4) |
| 12 | Tier 4 — Hold / Blocked | **TipsportSK -> FortunaSK** | 2.33 / 0.00 | 0.18% | 2.33% | 0 verified-identity episodes (LIVE hard-block); Sparse DRY-RUN telemetry (N=2) |
| 13 | Tier 4 — Hold / Blocked | **Tipos -> Synottip** | 4.53 / 1.87 | 0.14% | 5.09% | Synottip LEG2_ONLY (no online storno); Sparse DRY-RUN telemetry (N=4); Low lifespan survival (45%) |
| 14 | Tier 4 — Hold / Blocked | **NikeSK -> TipsportSK** | 1.96 / 0.00 | 0.16% | 2.84% | 0 verified-identity episodes (LIVE hard-block); Sparse DRY-RUN telemetry (N=1) |
| 15 | Tier 4 — Hold / Blocked | **TipsportSK -> MonacoBetSK** | 12.63 / 0.00 | 0.27% | 0.66% | 0 verified-identity episodes (LIVE hard-block); Low DRY-RUN completion (0%, 0/6) |

### 9.2 Recommended Micro-`LIVE` Policy Guardrails

- **Minimum ROI floor:** Use **≥ 1.5%–2.0%** continuous for `10–15 EUR` stakes on Tier-1 dual-cancel pairs (higher if whole-euro rounding drag pushes `BE Whole-€` above 2.0%), and **≥ 2.5%–3.0%** if testing conditional-cancel pairs (`TipsportSK` / `MonacoBetSK`) or high-hazard pairs (`FortunaSK × Synottip`).
- **Initial sport filter (empirical N ≥ 50, KM @12s ≥ 65%):** `basketball, soccer, handball, icehockey, volleyball`.
- **Initial market-family filter (empirical N ≥ 50, KM @12s ≥ 65%):** `pts_ah, team_totals, pts_totals, h2h, other, ah, sets_periods, btts`.
- **Hard safety rules:** Keep `Synottip` strictly `LEG2_ONLY`; keep `TipsportSK` blocked until verified-identity coverage > 0; apply exact whole-euro `PARTIAL_ACCEPT` cutoff table (never blind `ALWAYS_HEDGE`).
- **Next empirical calibration:** Re-run `python3 -m surebet.analytics --proxmox-host proxmox2 ...` after the first 20–50 micro-`LIVE` fills to replace parametric submit/recheck/cancel timings with measured distributions.
