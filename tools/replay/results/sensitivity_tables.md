# R16 Shadow-Execution Replay Simulator — Sensitivity Analysis

> **SIMULATION DISCLAIMER:** CALIBRATED OFFLINE SIMULATION — NOT A LIVE FINANCIAL GUARANTEE. This simulator executes the real surebet-scanner R16 policy, whole-euro allocation, storno ordering, freshness, and same-direction modules against a synthetic calibrated 7-bookmaker market stream. It proves internal policy compliance and measures sensitivity to reaction latency, odds drift, rejection rates, stake caps, and storno mechanics; it cannot predict whether a real bookmaker will accept, limit, or cancel any live bet.

## Simulation Setup & Calibration

- **Mode:** `synthetic` (anonymized=`True`, sample size `n=1393`, low-sample warning=`False`)
- **Horizon:** `30` days × `5` deterministic seeds (`base_seed=20261215`, seeds `[20261215, 20262224, 20263233, 20264242, 20265251]`)
- **R16 Baseline Policy (validated via `surebet.execution_policy.validate`):** `stake=25 €`, `leg_limit=15 €`, `daily_limit=4` tickets/day, `hours=08:00–22:00` Europe/Bratislava, `spacing=0 min`, `two_only=True`, `reaction_latency=5 s`, `leg2_reject_rate=15%`, `cap_regime=tipos_drop`
- **Calibrated Stream Check (seed 0 via real `arb_analytics.analytics()`):** `n=1421` prematch episodes, mean nominal ROI `2.29%` (median `1.82%`), top pair `FortunaSK × Tipos` (`312` episodes, avg ROI `2.34%`)
- **Baseline Pipeline Diagnostics (per 30-day run):** detected `1393.2`, reval fresh-enough `389.0`, reval network `1004.2`, reval invalidated `170.0`, ROI≥10% `26.4`, ROI≥20% review `5.4`, dup-book alt resolved `56.4/56.4`, policy/alloc blocked `1142.6`
- **Baseline Policy Blocks by Reason (mean/run):** `{"alloc_below_threshold": 18.4, "policy_daily_limit": 933.0, "policy_hours": 269.2, "policy_two_only": 161.8, "same_direction_opposite": 3.4}`
- **Active-hours 24h note:** surebet.execution_policy.validate() enforces start != end; therefore the widest valid R16 active-hours policy is 00:00-23:59 Europe/Bratislava (1439/1440 min).

---

## 1. Reaction / Execution Latency Sweep

- **R16 Default (`daily_limit=4`) Break-Even Latency (expected net ROI = 0%):** `19.00 s`
- **Unconstrained Throughput (`daily_limit=100`) Break-Even Latency (expected net ROI = 0%):** `18.74 s`
- **Operational Cutoffs:** target `<= 5s`, soft warn `>= 10s`, hard warn `>= 15s`.

### 1a. R16 Default Policy (`daily_limit=4`, `25 €/15 €`, `08:00–22:00`)

| Latency (s) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `1` | 47.0 | 66.0 | 2.99 | 2.86 | 2.58 | 0.861 | +22.81 ± 9.89 | +20.54 | 6.98 / 14.00 | 22.7 | 81.2 | 0.0 | 4.28 |
| `2` | 47.4 | 63.0 | 2.92 | 2.63 | 2.76 | 0.942 | +21.17 ± 7.01 | +22.19 | 5.35 / 14.00 | 23.6 | 87.7 | 0.0 | 2.90 |
| `3` | 46.0 | 61.2 | 3.01 | 1.90 | 2.59 | 0.860 | +14.91 ± 11.35 | +20.31 | 9.28 / 18.41 | 25.6 | 86.1 | 0.0 | 3.56 |
| `4` | 42.8 | 55.3 | 2.93 | 1.74 | 2.18 | 0.744 | +13.02 ± 13.81 | +16.32 | 10.53 / 18.63 | 31.9 | 86.0 | 0.0 | 4.46 |
| `5` | 40.6 | 50.4 | 2.79 | 1.05 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 14.25 / 28.95 | 35.6 | 81.2 | 0.9 | 6.67 |
| `6` | 41.6 | 52.3 | 2.90 | 3.84 | 2.20 | 0.758 | +28.55 ± 14.62 | +16.36 | 5.78 / 14.90 | 33.5 | 82.9 | 0.9 | 5.75 |
| `8` | 34.0 | 38.9 | 2.87 | 1.56 | 1.53 | 0.532 | +10.21 ± 20.74 | +10.00 | 14.36 / 24.68 | 48.2 | 78.5 | 0.0 | 10.37 |
| `10` | 33.2 | 35.6 | 2.95 | 4.53 | 1.34 | 0.455 | +28.33 ± 19.65 | +8.40 | 8.52 / 14.90 | 50.3 | 82.1 | 0.0 | 8.98 |
| `12` | 30.4 | 32.3 | 2.96 | 1.66 | 1.08 | 0.366 | +10.06 ± 12.91 | +6.59 | 13.31 / 31.19 | 54.9 | 79.5 | 0.5 | 11.28 |
| `14` | 29.4 | 28.8 | 3.10 | 0.08 | 0.94 | 0.302 | +0.50 ± 26.00 | +5.54 | 19.96 / 39.04 | 57.6 | 80.5 | 0.0 | 11.24 |
| `15` | 27.4 | 25.7 | 3.04 | -0.43 | 0.48 | 0.159 | -2.47 ± 20.38 | +2.78 | 24.21 / 39.04 | 61.5 | 79.5 | 0.9 | 12.64 |
| `16` | 29.0 | 26.8 | 2.97 | 1.23 | 0.67 | 0.224 | +7.34 ± 16.14 | +3.97 | 17.91 / 26.38 | 58.7 | 78.6 | 0.5 | 12.54 |
| `20` | 21.4 | 18.6 | 2.90 | 2.11 | -0.22 | -0.077 | +10.48 ± 20.19 | -1.11 | 15.64 / 24.13 | 69.9 | 78.2 | 0.0 | 15.21 |
| `25` | 20.4 | 16.5 | 3.09 | -0.55 | -0.40 | -0.128 | -2.79 ± 17.92 | -2.02 | 22.39 / 32.25 | 72.0 | 76.7 | 0.0 | 16.76 |

### 1b. Unconstrained Throughput (`daily_limit=100`, pure microstructure latency decay)

| Latency (s) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `1` | 378.8 | 61.5 | 2.90 | 2.56 | 2.27 | 0.783 | +166.25 ± 18.81 | +147.28 | 16.26 / 25.00 | 27.2 | 81.6 | 0.8 | 5.00 |
| `2` | 367.0 | 58.9 | 2.83 | 2.36 | 2.19 | 0.774 | +148.87 ± 20.05 | +138.51 | 16.84 / 22.30 | 29.1 | 83.0 | 0.8 | 4.95 |
| `3` | 351.4 | 56.7 | 2.86 | 2.02 | 2.02 | 0.706 | +124.12 ± 31.30 | +123.94 | 21.08 / 22.54 | 30.5 | 78.6 | 0.8 | 6.53 |
| `4` | 323.8 | 51.7 | 2.88 | 2.45 | 1.97 | 0.684 | +137.40 ± 65.39 | +110.66 | 21.51 / 35.81 | 35.0 | 82.3 | 1.0 | 6.18 |
| `5` | 314.2 | 50.4 | 2.90 | 1.90 | 1.84 | 0.635 | +105.18 ± 33.39 | +101.86 | 26.03 / 61.21 | 35.6 | 80.2 | 0.9 | 7.05 |
| `6` | 293.4 | 46.9 | 2.88 | 1.84 | 1.80 | 0.624 | +94.09 ± 30.23 | +92.16 | 25.65 / 38.75 | 38.3 | 81.5 | 0.7 | 7.11 |
| `8` | 270.4 | 42.7 | 2.84 | 1.52 | 1.62 | 0.568 | +73.92 ± 38.99 | +78.56 | 34.98 / 43.49 | 42.6 | 81.1 | 0.6 | 8.06 |
| `10` | 229.6 | 36.6 | 2.87 | 1.91 | 1.40 | 0.489 | +81.51 ± 25.60 | +59.80 | 30.22 / 51.12 | 48.4 | 81.4 | 0.7 | 8.99 |
| `12` | 210.2 | 33.2 | 2.89 | 2.02 | 0.99 | 0.344 | +80.60 ± 26.41 | +39.72 | 32.50 / 43.19 | 52.2 | 78.2 | 0.9 | 11.37 |
| `14` | 194.0 | 30.9 | 2.84 | 0.54 | 0.82 | 0.288 | +20.40 ± 67.82 | +31.00 | 45.99 / 107.74 | 54.2 | 77.2 | 0.6 | 12.33 |
| `15` | 179.2 | 28.4 | 2.88 | 1.22 | 0.84 | 0.291 | +42.51 ± 60.98 | +29.28 | 46.74 / 90.12 | 57.0 | 79.8 | 0.4 | 11.55 |
| `16` | 168.4 | 26.6 | 2.88 | 0.57 | 0.48 | 0.166 | +19.20 ± 26.39 | +16.24 | 53.02 / 72.16 | 59.3 | 77.0 | 0.7 | 13.62 |
| `20` | 126.8 | 20.2 | 2.94 | 0.26 | -0.22 | -0.074 | +7.10 ± 45.79 | -6.07 | 57.71 / 74.28 | 67.6 | 76.0 | 0.5 | 16.26 |
| `25` | 95.8 | 15.2 | 2.96 | -0.66 | -1.22 | -0.410 | -15.50 ± 87.61 | -28.76 | 79.16 / 172.55 | 74.5 | 74.3 | 0.5 | 19.14 |

---

## 2. Storno-Ordered Execution (`assisted.js`) vs. Naive Unordered Execution

### 2a. Overall Portfolio Comparison (R16 Default & High-Throughput)

| Mode | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `r16_storno_ordered` | 40.6 | 50.4 | 2.79 | 1.05 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 14.25 / 28.95 | 35.6 | 81.2 | 0.9 | 6.67 |
| `r16_naive_outcome_order` | 41.0 | 49.2 | 3.00 | 3.84 | 1.81 | 0.604 | +29.71 ± 17.19 | +13.98 | 9.93 / 17.74 | 33.9 | 67.6 | 8.6 | 10.97 |
| `r16_naive_worst_first` | 42.0 | 52.0 | 2.96 | 3.18 | 1.71 | 0.578 | +26.03 ± 10.76 | +14.02 | 9.96 / 27.36 | 32.0 | 62.6 | 22.2 | 11.97 |
| `unlim_storno_ordered` | 314.2 | 50.4 | 2.90 | 1.90 | 1.84 | 0.635 | +105.18 ± 33.39 | +101.86 | 26.03 / 61.21 | 35.6 | 80.2 | 0.9 | 7.05 |
| `unlim_naive_outcome_order` | 312.4 | 50.0 | 2.95 | 1.69 | 1.69 | 0.571 | +96.33 ± 40.80 | +95.95 | 34.40 / 62.04 | 34.9 | 70.6 | 10.6 | 10.25 |
| `unlim_naive_worst_first` | 320.2 | 51.7 | 2.84 | 1.19 | 1.53 | 0.539 | +71.39 ± 32.71 | +91.96 | 34.03 / 40.24 | 31.0 | 57.9 | 24.1 | 13.02 |

### 2b. Pair-Group Breakout (`Synottip` / `Stake` paired with `FortunaSK` / `NikeSK` / `Tipos`, `daily_limit=100` for high sample size)

| Mode | Pair Group | Leg-1 Acc / Run | Filled / Run | Expected Net ROI (%) | Expected P/L (€) | Realized P/L (€) | Worst DD Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno / Run | No-Storno / Run | Unhedged (%) |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `unlim_storno_ordered` | Synottip x {FortunaSK,NikeSK,Tipos} | 117.0 | 79.0 | 1.78 | +27.38 | +28.64 | 24.66 | 32.5 | 80.0 | 0.00 | 0.00 | 6.50 |
| `unlim_storno_ordered` | Stake x {FortunaSK,NikeSK,Tipos} | 31.4 | 20.6 | 1.66 | +6.46 | +4.53 | 12.00 | 34.4 | 72.2 | 0.00 | 0.00 | 9.55 |
| `unlim_storno_ordered` | OnlineStorno x OnlineStorno | 334.2 | 211.4 | 1.93 | +67.86 | +65.43 | 62.81 | 36.7 | 81.8 | 0.00 | 0.00 | 6.70 |
| `unlim_naive_outcome_order` | Synottip x {FortunaSK,NikeSK,Tipos} | 116.2 | 75.4 | 1.37 | +21.03 | +8.31 | 34.09 | 35.1 | 61.3 | 17.20 | 0.00 | 13.60 |
| `unlim_naive_outcome_order` | Stake x {FortunaSK,NikeSK,Tipos} | 31.2 | 19.6 | 0.61 | +2.71 | +0.02 | 23.35 | 37.2 | 37.9 | 0.00 | 6.60 | 23.08 |
| `unlim_naive_outcome_order` | OnlineStorno x OnlineStorno | 325.0 | 212.4 | 1.99 | +71.58 | +90.61 | 18.49 | 34.6 | 78.3 | 0.00 | 0.00 | 7.51 |
| `unlim_naive_worst_first` | Synottip x {FortunaSK,NikeSK,Tipos} | 112.8 | 78.6 | 0.93 | +15.82 | -6.23 | 64.36 | 30.3 | 33.9 | 34.20 | 0.00 | 20.04 |
| `unlim_naive_worst_first` | Stake x {FortunaSK,NikeSK,Tipos} | 30.4 | 20.8 | 0.74 | +3.68 | +2.61 | 40.98 | 31.6 | 0.0 | 0.00 | 9.60 | 31.58 |
| `unlim_naive_worst_first` | OnlineStorno x OnlineStorno | 314.0 | 216.4 | 1.98 | +73.09 | +76.16 | 29.92 | 31.1 | 73.4 | 0.00 | 0.00 | 8.28 |

---

## 3. Leg-2 Rejection Rate × Stake-Cap Severity Matrix

| Cap Regime | Leg-2 Reject (%) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Unhedged (%) |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `none` | 5% | 45.8 | 65.2 | 2.78 | 2.44 | 2.16 | 0.778 | +23.82 ± 22.81 | +21.06 | 10.23 / 34.38 | 25.6 | 78.5 | 5.52 |
| `none` | 15% | 42.2 | 52.5 | 2.69 | 2.17 | 2.19 | 0.814 | +19.34 ± 10.85 | +19.51 | 7.49 / 12.00 | 33.9 | 88.9 | 3.76 |
| `none` | 25% | 38.6 | 44.4 | 2.90 | 1.47 | 1.99 | 0.687 | +12.39 ± 18.94 | +16.79 | 12.09 / 19.99 | 40.4 | 83.2 | 6.79 |
| `none` | 35% | 31.8 | 32.2 | 2.79 | 4.09 | 1.55 | 0.558 | +29.85 ± 21.25 | +11.35 | 10.01 / 18.09 | 52.8 | 82.0 | 9.50 |
| `tipos_drop` | 5% | 44.6 | 60.0 | 3.04 | 2.33 | 2.38 | 0.784 | +18.09 ± 5.48 | +18.55 | 6.66 / 13.10 | 28.1 | 79.3 | 5.81 |
| `tipos_drop` | 15% | 40.6 | 50.4 | 2.79 | 1.05 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 14.25 / 28.95 | 35.6 | 81.2 | 6.67 |
| `tipos_drop` | 25% | 37.0 | 42.2 | 2.75 | 1.78 | 2.02 | 0.733 | +11.94 ± 10.13 | +13.48 | 8.92 / 15.00 | 42.4 | 85.3 | 6.23 |
| `tipos_drop` | 35% | 29.2 | 29.0 | 2.81 | -0.46 | 1.38 | 0.490 | -2.61 ± 12.22 | +7.82 | 17.22 / 26.36 | 57.8 | 80.5 | 11.27 |
| `severe` | 5% | 45.4 | 62.2 | 2.99 | 2.99 | 2.24 | 0.750 | +22.26 ± 9.36 | +16.69 | 6.56 / 15.00 | 27.0 | 82.1 | 4.82 |
| `severe` | 15% | 37.6 | 46.4 | 2.94 | 1.88 | 1.93 | 0.657 | +12.19 ± 19.93 | +12.56 | 10.25 / 34.75 | 41.4 | 82.7 | 7.17 |
| `severe` | 25% | 35.0 | 37.4 | 3.05 | 4.85 | 1.57 | 0.513 | +28.85 ± 10.56 | +9.31 | 10.62 / 18.12 | 47.1 | 80.8 | 9.06 |
| `severe` | 35% | 33.2 | 33.6 | 3.12 | 2.15 | 1.75 | 0.562 | +12.64 ± 7.88 | +10.30 | 12.93 / 17.64 | 51.6 | 81.4 | 9.62 |

---

## 4. R16 Policy Lever Comparisons

| Scenario | Policy Summary | Filled / Run | Fill Rate (%) | Turnover (€) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Max (€) | Unhedged (%) | Top Policy Blocks |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|
| `baseline_25_15_d4_08_22_sp0_2leg` | 25€/15€ d=4 08:00-22:00 sp=0m 2-leg | 40.6 | 50.4 | 755 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 28.95 | 6.67 | policy_daily_limit:933, policy_hours:269, policy_two_only:162 |
| `two_plus_three_leg` | 25€/15€ d=4 08:00-22:00 sp=0m 2+3-leg | 40.6 | 53.0 | 723 | 1.93 | 0.644 | +17.85 ± 8.28 | +13.97 | 14.00 | 6.17 | policy_daily_limit:940, policy_hours:270, alloc_below_threshold:24 |
| `two_plus_three_leg_d8` | 25€/15€ d=8 08:00-22:00 sp=0m 2+3-leg | 82.0 | 48.2 | 1460 | 1.75 | 0.584 | +17.67 ± 17.28 | +25.59 | 49.48 | 8.58 | policy_daily_limit:807, policy_hours:267, alloc_below_threshold:63 |
| `stake_15_leg_10` | 15€/10€ d=4 08:00-22:00 sp=0m 2-leg | 41.6 | 50.0 | 495 | 2.01 | 0.673 | +16.05 ± 6.45 | +9.95 | 11.71 | 6.92 | policy_daily_limit:915, policy_hours:275, policy_two_only:164 |
| `stake_25_leg_25` | 25€/25€ d=4 08:00-22:00 sp=0m 2-leg | 40.2 | 49.3 | 814 | 1.81 | 0.644 | +15.26 ± 22.87 | +14.73 | 31.70 | 7.21 | policy_daily_limit:932, policy_hours:268, policy_two_only:161 |
| `stake_50_leg_30` | 50€/30€ d=4 08:00-22:00 sp=0m 2-leg | 37.6 | 45.5 | 1277 | 1.84 | 0.634 | +41.05 ± 13.75 | +23.53 | 29.00 | 7.50 | policy_daily_limit:933, policy_hours:272, policy_two_only:168 |
| `stake_25_leg_15_dailycap_50` | 25€/15€ d=4 08:00-22:00 sp=0m 2-leg cap=50€ | 40.6 | 50.4 | 755 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 28.95 | 6.67 | policy_daily_limit:933, policy_hours:269, policy_two_only:162 |
| `daily_limit_8` | 25€/15€ d=8 08:00-22:00 sp=0m 2-leg | 83.6 | 47.5 | 1519 | 1.77 | 0.632 | +8.77 ± 18.81 | +26.95 | 32.36 | 7.52 | policy_daily_limit:790, policy_hours:267, policy_two_only:165 |
| `daily_limit_16` | 25€/15€ d=16 08:00-22:00 sp=0m 2-leg | 175.2 | 49.8 | 3106 | 2.04 | 0.696 | +62.84 ± 24.40 | +63.49 | 28.97 | 5.92 | policy_daily_limit:521, policy_hours:273, policy_two_only:163 |
| `spacing_15m` | 25€/15€ d=4 08:00-22:00 sp=15m 2-leg | 40.0 | 51.3 | 737 | 2.18 | 0.749 | +19.29 ± 17.80 | +16.07 | 13.16 | 7.28 | policy_daily_limit:923, policy_hours:266, policy_two_only:164 |
| `spacing_30m` | 25€/15€ d=4 08:00-22:00 sp=30m 2-leg | 38.2 | 49.2 | 731 | 1.85 | 0.646 | +5.72 ± 13.17 | +13.51 | 26.60 | 9.43 | policy_daily_limit:911, policy_hours:267, policy_two_only:163 |
| `spacing_45m` | 25€/15€ d=4 08:00-22:00 sp=45m 2-leg | 38.6 | 46.4 | 738 | 1.89 | 0.658 | +20.54 ± 5.11 | +13.93 | 14.00 | 8.20 | policy_daily_limit:901, policy_hours:270, policy_two_only:167 |
| `spacing_45m_d8` | 25€/15€ d=8 08:00-22:00 sp=45m 2-leg | 89.2 | 52.5 | 1517 | 2.16 | 0.745 | +39.87 ± 23.00 | +32.78 | 21.81 | 4.91 | policy_daily_limit:639, policy_hours:268, policy_spacing:237 |
| `hours_24h_d4` | 25€/15€ d=4 00:00-23:59 sp=0m 2-leg | 41.2 | 50.2 | 712 | 2.06 | 0.716 | +24.55 ± 7.73 | +14.64 | 5.00 | 4.10 | policy_daily_limit:1104, policy_two_only:165, alloc_below_threshold:19 |
| `hours_24h_d8` | 25€/15€ d=8 00:00-23:59 sp=0m 2-leg | 84.0 | 49.3 | 1530 | 1.80 | 0.606 | +37.68 ± 5.92 | +27.47 | 17.72 | 7.88 | policy_daily_limit:977, policy_two_only:166, alloc_below_threshold:51 |

---

## 5. Bookmaker-Pair Realizable Net P/L Ranking

### 5a. R16 Baseline (`daily_limit=4`, `tipos_drop` cap regime)

| Rank | Bookmaker Pair | Risk Flag | n (Det) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Expected Net ROI (%) | Realized ROI (%) | ROI Capture | Expected Net P/L (€) | Realized P/L (€) | Storno Trig (%) | Unhedged (%) |
|---:|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | FortunaSK x NikeSK | online storno | 203.6 | 8.2 | 51.2 | 3.07 | 2.38 | 3.09 | 0.775 | +4.12 | +5.35 | 35.9 | 4.69 |
| 2 | FortunaSK x Tipos | online storno | 314.8 | 10.6 | 52.0 | 2.72 | 2.09 | 1.18 | 0.771 | +3.17 | +1.79 | 32.9 | 2.53 |
| 3 | FortunaSK x Synottip | 1 no-online-storno | 134.4 | 4.2 | 46.7 | 2.89 | 2.10 | 0.91 | 0.726 | +1.92 | +0.83 | 38.2 | 5.88 |
| 4 | FortunaSK x TipsportSK | online storno | 65.6 | 3.6 | 58.1 | 2.74 | 2.28 | -1.73 | 0.833 | +1.64 | -1.24 | 35.7 | 3.57 |
| 5 | FortunaSK x MonacoBetSK | online storno (low-n) | 45.8 | 2.6 | 65.0 | 2.73 | 1.66 | -3.46 | 0.610 | +0.96 | -2.00 | 23.5 | 11.76 |
| 6 | NikeSK x Synottip | 1 no-online-storno (low-n) | 55.0 | 2.6 | 50.0 | 2.79 | 1.59 | 3.23 | 0.570 | +0.89 | +1.80 | 38.1 | 9.52 |
| 7 | NikeSK x Tipos | online storno (low-n) | 143.6 | 2.4 | 44.4 | 3.08 | 2.56 | 1.72 | 0.832 | +0.81 | +0.54 | 40.0 | 10.00 |
| 8 | FortunaSK x Stake | 1 no-online-storno (low-n) | 44.0 | 1.8 | 50.0 | 2.48 | 1.72 | 1.88 | 0.694 | +0.69 | +0.76 | 30.8 | 7.69 |
| 9 | Synottip x Tipos | 1 no-online-storno (low-n) | 98.8 | 2.6 | 48.1 | 2.74 | 0.98 | 4.43 | 0.359 | +0.38 | +1.73 | 31.6 | 10.53 |
| 10 | Tipos x TipsportSK | online storno (low-n) | 37.0 | 0.6 | 42.9 | 2.51 | 3.10 | 3.29 | 1.232 | +0.19 | +0.20 | 50.0 | 0.00 |
| 11 | NikeSK x TipsportSK | online storno (low-n) | 12.2 | 0.4 | 33.3 | 2.12 | 1.60 | 1.88 | 0.755 | +0.16 | +0.19 | 50.0 | 0.00 |
| 12 | Stake x Tipos | 1 no-online-storno (low-n) | 26.0 | 0.6 | 33.3 | 2.16 | 0.79 | -8.25 | 0.364 | +0.10 | -1.01 | 50.0 | 33.33 |
| 13 | MonacoBetSK x Synottip | 1 no-online-storno (low-n) | 0.8 | 0.2 | 100.0 | 1.09 | 0.80 | 0.80 | 0.731 | +0.04 | +0.04 | 0.0 | 0.00 |
| 14 | MonacoBetSK x NikeSK | online storno (low-n) | 0.6 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 15 | MonacoBetSK x Stake | 1 no-online-storno (low-n) | 0.4 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 16 | MonacoBetSK x TipsportSK | online storno (low-n) | 0.6 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 17 | NikeSK x Stake | 1 no-online-storno (low-n) | 2.4 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 18 | Stake x TipsportSK | 1 no-online-storno (low-n) | 0.2 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 19 | Synottip x TipsportSK | 1 no-online-storno (low-n) | 1.2 | 0.0 | 0.0 | 1.67 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 20 | Stake x Synottip | DOUBLE NO-ONLINE-STORNO (low-n) | 12.8 | 0.2 | 50.0 | 2.01 | -2.70 | -36.30 | -1.343 | -0.15 | -1.96 | 50.0 | 50.00 |
| 21 | MonacoBetSK x Tipos | online storno (low-n) | 1.4 | 0.0 | 0.0 | 2.75 | -12.00 | 29.00 | -4.361 | -0.36 | +0.87 | 100.0 | 100.00 |

### 5b. Unconstrained Throughput (`daily_limit=100`, isolating pair execution quality & storno/cap drag)

| Rank | Bookmaker Pair | Risk Flag | n (Det) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Expected Net ROI (%) | Realized ROI (%) | ROI Capture | Expected Net P/L (€) | Realized P/L (€) | Storno Trig (%) | Unhedged (%) |
|---:|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | FortunaSK x NikeSK | online storno | 203.6 | 72.2 | 53.2 | 2.80 | 1.93 | 2.28 | 0.687 | +29.75 | +35.15 | 33.9 | 5.31 |
| 2 | FortunaSK x Synottip | 1 no-online-storno | 134.4 | 42.0 | 50.9 | 2.73 | 1.71 | 1.61 | 0.624 | +15.62 | +14.72 | 36.2 | 6.99 |
| 3 | FortunaSK x Tipos | online storno | 314.8 | 62.8 | 46.7 | 3.18 | 1.82 | 1.25 | 0.571 | +13.25 | +9.11 | 41.5 | 7.26 |
| 4 | FortunaSK x TipsportSK | online storno | 65.6 | 23.2 | 55.0 | 2.63 | 1.98 | 1.23 | 0.753 | +9.49 | +5.88 | 31.8 | 5.29 |
| 5 | NikeSK x Synottip | 1 no-online-storno | 55.0 | 19.0 | 57.6 | 2.50 | 1.94 | 1.97 | 0.775 | +7.92 | +8.04 | 26.4 | 5.43 |
| 6 | NikeSK x Tipos | online storno | 143.6 | 27.2 | 49.1 | 3.29 | 2.55 | 2.24 | 0.774 | +7.23 | +6.36 | 36.1 | 6.57 |
| 7 | FortunaSK x Stake | 1 no-online-storno | 44.0 | 13.8 | 46.0 | 2.55 | 1.63 | 1.41 | 0.637 | +5.01 | +4.34 | 37.3 | 8.18 |
| 8 | FortunaSK x MonacoBetSK | online storno | 45.8 | 13.6 | 42.8 | 2.70 | 1.51 | 1.62 | 0.561 | +4.60 | +4.94 | 44.3 | 9.84 |
| 9 | Synottip x Tipos | 1 no-online-storno | 98.8 | 18.0 | 51.7 | 2.93 | 1.82 | 2.79 | 0.622 | +3.84 | +5.88 | 29.1 | 6.30 |
| 10 | Tipos x TipsportSK | online storno | 37.0 | 8.0 | 57.1 | 3.53 | 2.44 | -0.34 | 0.690 | +2.14 | -0.30 | 23.1 | 9.62 |
| 11 | NikeSK x TipsportSK | online storno (low-n) | 12.2 | 3.4 | 42.5 | 2.57 | 1.75 | 5.06 | 0.680 | +1.37 | +3.96 | 32.0 | 12.00 |
| 12 | Stake x Tipos | 1 no-online-storno | 26.0 | 6.0 | 56.6 | 3.58 | 2.02 | -0.09 | 0.565 | +1.22 | -0.05 | 26.8 | 12.20 |
| 13 | NikeSK x Stake | 1 no-online-storno (low-n) | 2.4 | 0.8 | 57.1 | 2.09 | 1.14 | 1.17 | 0.546 | +0.23 | +0.23 | 33.3 | 16.67 |
| 14 | MonacoBetSK x Synottip | 1 no-online-storno (low-n) | 0.8 | 0.4 | 100.0 | 2.16 | 2.16 | 2.27 | 1.000 | +0.16 | +0.17 | 0.0 | 0.00 |
| 15 | MonacoBetSK x NikeSK | online storno (low-n) | 0.6 | 0.2 | 50.0 | 2.98 | 2.60 | 2.96 | 0.873 | +0.13 | +0.15 | 0.0 | 0.00 |
| 16 | Stake x Synottip | DOUBLE NO-ONLINE-STORNO (low-n) | 12.8 | 2.6 | 41.9 | 1.98 | 0.15 | 5.53 | 0.076 | +0.11 | +4.02 | 38.1 | 28.57 |
| 17 | MonacoBetSK x Tipos | online storno (low-n) | 1.4 | 0.6 | 75.0 | 2.58 | 2.29 | 2.53 | 0.889 | +0.08 | +0.09 | 0.0 | 0.00 |
| 18 | MonacoBetSK x Stake | 1 no-online-storno (low-n) | 0.4 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 19 | Stake x TipsportSK | 1 no-online-storno (low-n) | 0.2 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |
| 20 | Synottip x TipsportSK | 1 no-online-storno (low-n) | 1.2 | 0.2 | 33.3 | 2.26 | -2.08 | 49.88 | -0.922 | -0.10 | +2.39 | 50.0 | 50.00 |
| 21 | MonacoBetSK x TipsportSK | online storno (low-n) | 0.6 | 0.2 | 50.0 | 1.16 | -2.07 | 1.11 | -1.791 | -0.18 | +0.10 | 50.0 | 50.00 |

---

## Methodological Notes & Uncertainty Honesty

1. **What this simulator proves:** Internal R16 execution-policy enforcement (`execution_policy.validate`, `owner_stake.total_stake`, `bettracker_policy.policy_check` / `filter_variants`), whole-euro allocation (`allocation.allocate`, `arbitrage.calc_stakes`, `execution.js` counterpart re-hedging), duplicate-bookmaker alternative resolution (`arbitrage.alternative`), two-tier settlement assessment (`settlement_tiers`), PREMATCH freshness & high-ROI review gates (`PrematchFreshnessPolicy`, `consistency.evaluate_price_anomalies`), and canonical `assisted.js` storno leg ordering.
2. **What this simulator does NOT prove:** Live bookmaker acceptance probability, real-world personal account gubbing/limiting timelines, actual customer-support phone storno willingness at SYNOTtip, or future real-money P/L.
3. **Why both Expected Net P/L and Realized Net P/L are reported:** Complete filled arbs earn deterministic locked margins, whereas unhedged Leg-1 exposures carry ±100% single-bet outcome variance. Expected Net P/L (analytical EV under latent fair probabilities with adverse selection) isolates systematic parameter sensitivity cleanly, while Realized Net P/L (± 95% CI across seeds) and Worst-Case Drawdown expose true tail-risk variance.
