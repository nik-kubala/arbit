# Two-Tier Settlement Coverage Ledger & `BUG-04/05/06` Soundness Audit

This ledger documents:
1. Full soundness compatibility with `lab-lean/main` (`55f3740`) `BUG-04`, `BUG-05`, and `BUG-06` across `surebet/settlement.py`, `surebet/settlement_profiles.py`, and `surebet/settlement_tiers.py`.
2. The evidence-backed expansion of Two-Tier Settlement (`surebet/settlement_tiers.py`) completed-match verified coverage strictly from official Game Plan documents and native fixtures already committed in this repository (zero web browsing, zero rule invention, zero title guessing).
3. The explicit Negative Ledger accounting for **100% of remaining unverified pairs** and the invariant that `postponement_status` remains explicitly honest (never falsely `'verified'`).

---

## 1. Provenance of R12's `143/316` vs. Programmatic In-Repo Coverage

- **R12 `143/316` denominator provenance:** Per `docs/DEFERRED_BACKLOG.md:87,107`, R12 (`ebda6bf`) evaluated `settlement_tiers()` against **316 historical R9 episodes** archived outside Git (`surebet-scanner-evidence/r12-1215-0750/settlement.md`, `arb_feedback.sqlite3`), yielding `143/316` completed-match verified (`128` with `postponement='different'`, `15` with `postponement='unverified'`, `0` full guarantee). Because those private historical R9 episode logs are not in this repository (and external DBs are never touched during isolated implementation), we do **not** fabricate an updated `X/316` replay count against non-repo data.
- **Exact programmatic in-repo universe:** Enumerating every simple 2-way/3-way market (`winner`, `btts`, `totals`, 2-way `handicap`) declared across all **7 active PREMATCH bookmakers** (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `Stake`, `TipsportSK`, `MonacoBetSK`, including all `TYPE_RULES`, `NAME_RULES`, `TYPE_NAME_RULES`, `RULES`, `SPORT_RULES`, `{p}` period templates, `NAMED`, `LINED`, and `WINNER_SEGMENTS`) yields **669 cross-bookmaker pairs** across **8 sports**.

| Sport | Universe (pairs) | R12 (`ebda6bf`) | After | Delta | Coverage % | Promoted Rules | Distinct Markets |
|---|---:|---:|---:|---:|---:|---:|---:|
| `soccer` | 210 | 36 | **133** | +97 | 63.3% | 77 | 18 |
| `icehockey` | 118 | 0 | **68** | +68 | 57.6% | 59 | 19 |
| `basketball` | 123 | 18 | **52** | +34 | 42.3% | 46 | 16 |
| `handball` | 65 | 8 | **34** | +26 | 52.3% | 27 | 8 |
| `tabletennis` | 30 | 1 | **11** | +10 | 36.7% | 7 | 2 |
| `tennis` | 59 | 0 | **8** | +8 | 13.6% | 8 | 3 |
| `volleyball` | 63 | 0 | **4** | +4 | 6.3% | 8 | 4 |
| `esports` | 1 | 0 | **0** | +0 | 0.0% | 0 | 0 |
| **TOTAL** | **669** | **63 (9.4%)** | **310 (46.3%)** | **+247 (4.92×)** | **46.3%** | **232** | **70** |

Additional structural metrics:
- **Rules in `_RULES`:** `59` (4 sports) → **`232` (7 sports, 70 sport-market combinations)**; every rule carries a frozen `TierRule(title, citation)` with verified repo paths.
- **MonacoBet (`_PERIX`) bidirectional coverage:** `12` single-direction outcomes → **`78` full-direction outcomes across `35` markets** (all outcomes byte-verified against `surebet/bookmakers/monacobet/fixtures/labels.json`, including `604` handicap `hcp=<line>`).
- **Real-fixture replay verification:** **`5,207` native selections** across all 6 fixture-bearing bookmakers (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `MonacoBetSK`, `TipsportSK`) verified through `settlement_tiers._proof()` with **`0` mismatches** and **`0` negative-ledger leaks** (`test_settlement_tiers_promoted_real_fixtures_and_negative_ledger`).
- **Phase 2/3 overall guarantees untouched:** `settlement_profiles.APPROVALS == {}` and `settlement_profiles.SIGNOFFS == {}` remain empty; `postponement_status` is **never** `'verified'`.

---

## 2. Official Game Plan Citations (In-Repo Sources Only)

Every rule in `surebet/settlement_tiers.py` references one of the following official Game Plan citations already committed in the repository:

| Citation Key | Official Game Plan & Decision | Exact Clauses | In-Repo Citation & Fixture Proof |
|---|---|---|---|
| `_C_FORT_RT` | HP FORTUNA SK (ÚRHH `000884/2025`, eff. 2026-01-03) | `§15.2` (regulation time), `§14.11` ("v zápase") | `surebet/settlement_rules.py:39-43`; `surebet/bookmakers/fortuna/mapping.py:85-91`; `surebet/fortuna/fixtures/detail_{1xn-014.json.gz,1xn-022.json,1xn-0bo.json}` |
| `_C_FORT_HC` | HP FORTUNA SK (ÚRHH `000884/2025`) | `§15.2`, `§14.11`, `§14.14` (handicap added to regulation score) | `surebet/settlement_rules.py:39-43`; `surebet/bookmakers/fortuna/mapping.py:85-91`; `detail_1xn-014.json.gz`, `detail_1xn-022.json` |
| `_C_FORT_OT` | HP FORTUNA SK (ÚRHH `000884/2025`) | `§15.2` explicit "(vrátane predĺženia)" offer | `surebet/bookmakers/fortuna/mapping.py:401-416`; `surebet/settlement_tiers.py` (R12) |
| `_C_NIKE_RT` | HP Niké (ÚRHH `000836/2026` / HP-KS `1.7.2025`) | `§8.2.1-2`, `§15.1` (default regulation time) | `surebet/bookmakers/nike/mapping.py:34-92,95-217`; `docs/Nike/README.md:77`; `surebet/bookmakers/nike/fixtures/prematch*.json.gz` |
| `_C_NIKE_HC` | HP Niké (ÚRHH `000836/2026` / HP-KS `1.7.2025`) | `§14.3` (home handicap line), `§15.1` | `surebet/bookmakers/nike/mapping.py:71,98,129,196`; `fixtures/prematch*.json.gz` |
| `_C_NIKE_OT` | HP Niké (ÚRHH `000836/2026`) | `§15.1` explicit OT offer | `surebet/bookmakers/nike/mapping.py:173-176`; `fixtures/prematch-extra.json.gz` |
| `_C_NIKE_SET` | HP Niké (ÚRHH `000836/2026`) | `§15.1` set/match without golden-set impact (sets 1–3) | `surebet/bookmakers/nike/mapping.py:112-116,155-157,210-216`; `fixtures/prematch-extra.json.gz` |
| `_C_TIPOS_RT` | HP TIPOS (ÚRHH `000350/2026` + dod. `000632/2026`) | `čl. 11/6`, `čl. 11/e,h`, `čl. 14/2a`, `čl. 14/7` | `surebet/settlement_rules.py:44-49`; `surebet/bookmakers/tipos/mapping.py:44-51`; `surebet/bookmakers/tipos/fixtures/events_*.json.gz` |
| `_C_TIPOS_OT` | HP TIPOS (ÚRHH `000350/2026`) | `čl. 11/14` explicit OT offer | `surebet/bookmakers/tipos/mapping.py:52,270-275`; `fixtures/events_5.json.gz` |
| `_C_TIPOS_SET` | HP TIPOS (ÚRHH `000350/2026`) | `čl. 11` (2-way / part `písm. e`), `čl. 14 písm. b` | `surebet/bookmakers/tipos/mapping.py:47,50,54`; `fixtures/events_{2,41,43}.json.gz` |
| `_C_SYNOT_RT` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 15.2` (regulation), `čl. 8 písm. I.d` (part) | `surebet/bookmakers/synottip/mapping.py:42-59,102-153`; `surebet/bookmakers/synottip/fixtures/*.json.gz` |
| `_C_SYNOT_HC` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 14.16` (handicap), `čl. 15.2`, `čl. 8 písm. I.d` | `surebet/bookmakers/synottip/mapping.py:42-45,104,125-127,141,151`; `fixtures/*.json.gz` |
| `_C_SYNOT_2W` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 8 písm. I.a` (2-way no draw), `čl. 15.2` | `surebet/bookmakers/synottip/mapping.py:48,154,157`; `fixtures/probe_ext_3993929.json.gz` |
| `_C_PERIX_RT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 2.1.8 ods. 2`, `čl. 7 bod 3`, `čl. 7.1 (xii)` | `surebet/bookmakers/monacobet/INTEGRATION.md:51-56`; `mapping.py:12-113`; `fixtures/{detail,indoor,overview,labels}.json` |
| `_C_PERIX_HC` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 7 bod 3`, `čl. 7.1 (xii), (xv)` | `surebet/bookmakers/monacobet/INTEGRATION.md:54`; `mapping.py:12-13,58-59`; `fixtures/{detail,labels}.json` |
| `_C_PERIX_OT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 7 bod 3` explicit OT offer | `surebet/bookmakers/monacobet/INTEGRATION.md:56`; `mapping.py:61,83-94`; `fixtures/{indoor,labels}.json` |
| `_C_PERIX_TT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 2.1.8`, `čl. 7` (table tennis completed match) | `surebet/bookmakers/monacobet/INTEGRATION.md:57`; `mapping.py:120-125`; `fixtures/{overview,labels}.json` |
| `_C_TIPS_RT` | HP Tipsport SK | `§15.2` (regulation 3-way 1/0/2 whole match) | `surebet/settlement_tiers.py` (R12); `surebet/bookmakers/tipsport/mapping.py:98-100,198-199`; `cdp_source.py:867` |
| `_C_STAKE_SOCCER` | Stake Soccer 1x2 (R12 verified only) | 90-min regulation 1x2 (all other Stake markets excluded) | `surebet/settlement_tiers.py` (R12); `surebet/bookmakers/stake/mapping.py:15,68-69,91` |

---

## 3. Complete Promoted Market Ledger (70 Markets, 232 Rules)

All lined markets (`totals`, `handicap`) strictly require **half-lines only** (`line % 1 == 0.5`; integer `.0` and quarter `.25/.75` lines remain `unverified`).

### `soccer` (77 rules, 18 markets; 36/210 → 133/210 pairs)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:00-00`, MonacoBetSK `552`, NikeSK `361`, Stake `1`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` | FortunaSK `ufo:mtyp:00-2d`, MonacoBetSK `681`, NikeSK `223`, Synottip `64`, Tipos `64` |
| `2h_h2h` | FortunaSK `ufo:mtyp:00-2w`, MonacoBetSK `287`, NikeSK `374`, Synottip `81`, Tipos `81` |
| `totals` | FortunaSK `ufo:mtyp:00-0u`, MonacoBetSK `610`, NikeSK `3675`, Synottip `25`, Tipos `25` |
| `home_totals` | FortunaSK `ufo:mtyp:00-10`, MonacoBetSK `616`, NikeSK `623`, Synottip `27` *(no Tipos `27` — čl. 14/7a)* |
| `away_totals` | FortunaSK `ufo:mtyp:00-13`, MonacoBetSK `621`, NikeSK `624`, Synottip `28` *(no Tipos `28` — čl. 14/7a)* |
| `1h_totals` | FortunaSK `ufo:mtyp:00-2i`, MonacoBetSK `260`, NikeSK `507`, Synottip `69`, Tipos `69` |
| `2h_totals` | FortunaSK `ufo:mtyp:00-3b`, MonacoBetSK `301`, NikeSK `508`, Synottip `89`, Tipos `89` |
| `home_1h_totals` | FortunaSK `ufo:mtyp:00-2j`, MonacoBetSK `265`, NikeSK `4393`, Synottip `70` *(no Tipos `70`)* |
| `away_1h_totals` | FortunaSK `ufo:mtyp:00-2k`, MonacoBetSK `270`, NikeSK `4396`, Synottip `71` *(no Tipos `71`)* |
| `home_2h_totals` | FortunaSK `ufo:mtyp:00-3c`, MonacoBetSK `304`, NikeSK `4395`, Synottip `90` *(no Tipos `90`)* |
| `away_2h_totals` | FortunaSK `ufo:mtyp:00-3d`, MonacoBetSK `305`, NikeSK `4397`, Synottip `91` *(no Tipos `91`)* |
| `btts` | FortunaSK `ufo:mtyp:00-1c`, MonacoBetSK `636`, NikeSK `122`, Tipos `36` |
| `1h_btts` | FortunaSK `ufo:mtyp:00-2n`, MonacoBetSK `279`, NikeSK `168`, Tipos `74` |
| `2h_btts` | FortunaSK `ufo:mtyp:00-3g`, MonacoBetSK `309`, NikeSK `169`, Tipos `94` |
| `ah` | FortunaSK `ufo:mtyp:00-0b`, MonacoBetSK `604`, NikeSK `458`, Synottip `24` *(no Tipos `24` — čl. 11/8/d)* |
| `1h_ah` | FortunaSK `ufo:mtyp:00-2h`, Synottip `68` *(no Tipos `68`)* |
| `2h_ah` | FortunaSK `ufo:mtyp:00-37`, Synottip `85` *(no Tipos `85`)* |

### `icehockey` (59 rules, 19 markets; 0/118 → 68/118 pairs; 60-min regulation & periods ONLY)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | FortunaSK `ufo:mtyp:0w-00`, MonacoBetSK `562`, NikeSK `363`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `rt_totals` | FortunaSK `ufo:mtyp:0w-05`, MonacoBetSK `614`, NikeSK `4135`, Synottip `25`, Tipos `25` |
| `home_rt_totals` | FortunaSK `ufo:mtyp:0w-06`, MonacoBetSK `619`, NikeSK `621` *(no Tipos `27`)* |
| `away_rt_totals` | FortunaSK `ufo:mtyp:0w-08`, MonacoBetSK `624`, NikeSK `622` *(no Tipos `28`)* |
| `rt_ah` | FortunaSK `ufo:mtyp:0w-04`, NikeSK `459`, Synottip `24` *(no Tipos `24`)* |
| `rt_btts` | FortunaSK `ufo:mtyp:0w-0b`, NikeSK `654`, Tipos `36` |
| `p1_h2h` / `p2_h2h` / `p3_h2h` | FortunaSK `ufo:mtyp:0w-0j`, NikeSK `383`/`384`/`385`, Tipos `105` |
| `p1_totals` / `p2_totals` / `p3_totals` | FortunaSK `ufo:mtyp:0w-0l`, NikeSK `389`/`390`/`391`, Tipos `107`/`108`/`109` |
| `home_p1_totals` / `home_p2_totals` | FortunaSK `ufo:mtyp:0w-0m`, NikeSK `10548`/`10550` *(no Tipos `430..442`; no p3 fixture)* |
| `away_p1_totals` / `away_p2_totals` | FortunaSK `ufo:mtyp:0w-0n`, NikeSK `10549`/`10551` *(no Tipos `430..442`; no p3 fixture)* |
| `p1_btts` / `p2_btts` / `p3_btts` | FortunaSK `ufo:mtyp:0w-0o`, NikeSK `3184`/`4131`/`4132`, Tipos `110` |

### `basketball` (46 rules, 16 markets; 18/123 → 52/123 pairs; regulation 1X2/1H/Q1–Q3 & explicit OT totals ONLY)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | FortunaSK `ufo:mtyp:0i-00`, MonacoBetSK `558`, NikeSK `365`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` | MonacoBetSK `684`, NikeSK `173`, Tipos `64` |
| `q1_h2h` / `q2_h2h` / `q3_h2h` | NikeSK `175`/`176`/`177`, Tipos `187` *(no Q4 / 2H)* |
| `pts_totals` | FortunaSK `ufo:mtyp:0i-07`, MonacoBetSK `150`, NikeSK `3126`, Tipos `183` |
| `home_pts_totals` | FortunaSK `ufo:mtyp:0i-08`, MonacoBetSK `362`, NikeSK `3124`, Tipos `184` |
| `away_pts_totals` | FortunaSK `ufo:mtyp:0i-09`, MonacoBetSK `364`, NikeSK `3125`, Tipos `185` |
| `1h_pts_totals` | FortunaSK `ufo:mtyp:0i-0k`, MonacoBetSK `263`, NikeSK `182`, Tipos `69` |
| `home_1h_pts_totals` / `away_1h_pts_totals` | MonacoBetSK `268`/`273`, Tipos `70`/`71` *(points, not goals — čl. 14/7a own-goals N/A)* |
| `q1_pts_totals` / `q2_pts_totals` / `q3_pts_totals` | NikeSK `419`/`420`/`421`, Tipos `243`/`244`/`245` |
| `home_q1_pts_totals` / `away_q1_pts_totals` | NikeSK `10326`/`10327`, Tipos `194`/`195` |

### `handball` (27 rules, 8 markets; 8/65 → 34/65 pairs)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | MonacoBetSK `563`, NikeSK `364`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` / `2h_h2h` | MonacoBetSK `686` (1H), NikeSK `200`/`201`, Tipos `64`/`81` |
| `rt_totals` | FortunaSK `ufo:mtyp:0y-05`, MonacoBetSK `615`, NikeSK `205`, Synottip `25`, Tipos `25` |
| `home_rt_totals` / `away_rt_totals` | FortunaSK `ufo:mtyp:0y-06`/`0y-07`, MonacoBetSK `620`/`751`, NikeSK `209`/`210` *(no Tipos `27`/`28`)* |
| `1h_totals` | NikeSK `206`, Tipos `69` |
| `rt_ah` | FortunaSK `ufo:mtyp:0y-04`, NikeSK `409`, Synottip `24` *(no Tipos `24`)* |

### `tabletennis` (7 rules, 2 markets; 1/30 → 11/30 pairs; `postponement` ALWAYS `unverified`)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:0j-00`, MonacoBetSK `1211`, NikeSK `2782`, Synottip `2`, Tipos `2` |
| `pts_totals` | MonacoBetSK `382`, Tipos `197` |

### `tennis` (8 rules, 3 markets; 0/59 → 8/59 pairs; `postponement` ALWAYS `unverified`)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:0x-01`, NikeSK `367`, Synottip `2`, Tipos `2` |
| `set1_h2h` / `set2_h2h` | NikeSK `235`/`236`, Tipos `6` *(match/set winner only; games/sets totals & AH excluded for tiebreak/super-tiebreak)* |

### `volleyball` (8 rules, 4 markets; 0/63 → 4/63 pairs; sets 1–3 ONLY — immune to golden set)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `set1_h2h` / `set2_h2h` / `set3_h2h` | NikeSK `217`/`218`/`219`, Tipos `6` |
| `set1_pts_totals` | NikeSK `230`, Tipos `266` |

---

## 4. Honest `postponement_status` Invariant

| Bookmaker | Family | Proven Calendar Postponement Window | Game Plan Clause |
|---|---|---|---|
| `FortunaSK` | `Fortuna` | `D+1` (midnight next day) | HP FORTUNA SK `§13.1.f`, `§14.1`, `§14.2` |
| `Tipos` | `Tipos` | `D+2` (two calendar days) | HP TIPOS `čl. 14/9`, `čl. 14/10` |
| `NikeSK` | `Nike` | `24h` | HP Niké `§14.1` |
| `MonacoBetSK` | `PERIX` | `12h` | HP PERIX `čl. 7.1` |
| `TipsportSK` | `Tipsport` | `12h` | HP Tipsport SK `§14.1` |
| `Stake` | `Stake` | `48h` (`soccer`/`volleyball` only) | R12 baseline (`settlement_tiers.py`) |
| `Synottip` | `Synottip` | `None` (ambiguous `§13.1.f` vs `§14.1`) | HP SYNOTtip 2026 `§13.1.f` vs `§14.1` |

- On `soccer`, `icehockey`, `basketball`, `handball`, and `volleyball`: when ≥2 distinct known windows collide, `postponement = 'different'`; otherwise `'unverified'`.
- On `tennis` and `tabletennis`: `postponement` is **always** `'unverified'` (tournament/completion postponement rules differ from standard calendar windows).
- Matching single windows (e.g. `MonacoBetSK 12h` + `TipsportSK 12h`) **still** return `postponement = 'unverified'` (matching a single window does not prove full interruption/venue-change equivalence).
- **`postponement` is NEVER `'verified'`.**

---

## 5. Explicit Negative Ledger (359 / 669 Unverified Pairs — 0 Unexplained)

Every single one of the `359` remaining unverified pairs in the 669-pair programmatic universe is intentionally excluded for one of the following 11 documented reasons:

| Count | Category | Evidence / Reason for Keeping `unverified` |
|---:|---|---|
| 98 | `Tipsport_non_3way_match_rules_not_in_repo` | Only Tipsport 3-way regulation `§15.2` (`WINNER_3W-1/1`, `WINNER_WHOLE_MATCH`) has a cited HP clause in repo; 2-way, half-time, quarter, set, and lined Tipsport markets have no HP citation (`settlement_profiles.py:95-96`, `tipsport/mapping.py:101-103`). |
| 75 | `Stake_rules_not_in_repo` | Stake sportsbook settlement rules are not in the repository (`stake/mapping.py:15,68-69`, `docs/Stake/README.md:30`); only R12 `soccer h2h` retained. |
| 48 | `TIPOS_team_goal_totals_14_7a_own_goals` | HP TIPOS `čl. 14/7a` excludes own goals from team goal totals (`settlement_tiers.py`, `settlement_tests.py:342`, `docs/DEFERRED_BACKLOG.md:87`). |
| 42 | `Fortuna_no_real_fixture_for_native_title` | Fortuna handball `0y-00/0c/0g/0i/0f`, basketball `0i-0h/0b/0c/06/0j/1b/0l/0m/0o/0p`, tabletennis `0j-02..0c`, volleyball `0m-*`, and tennis `0x-0e/3o/02..0i` lack real recorded Fortuna detail fixtures; synthetic test titles differed from real R9 titles, so zero title guessing. |
| 40 | `TIPOS_handicap_11_8_d_contradiction` | HP TIPOS `čl. 11/8/d` literal contradiction on handicap at `+0.5` (`settlement_rules.py:55-64`, `settlement_tiers.py`). |
| 18 | `tennis_tiebreak_super_tiebreak_unproven` | Tennis games/sets totals & handicaps depend on tiebreak/super-tiebreak counting (`Niké §14/5` vs `Fortuna §14.15` vs `TIPOS` unproven). |
| 16 | `volleyball_golden_set_risk` | Match-level volleyball markets (`h2h`, `pts_totals`, `sets_totals`, `ah`) can be affected by golden sets (`nike/mapping.py:114-117,206-208`). |
| 10 | `basketball_2way_OT_draw_without_OT` | Two-leg basketball ties can end in a draw without overtime (`settlement_tiers.py`, `settlement_tests.py:349-353`). |
| 7 | `icehockey_OT_shootout_divergence` | Ice hockey OT/shootout markets diverge on shootout decisive-goal counting and draw-void rules (`nike/mapping.py:97-98,120-121`, `synottip/mapping.py:193-194`, `fortuna/mapping.py:88`). |
| 3 | `Fortuna_icehockey_period_ah_or_p3_team_unobserved_fixture` | Fortuna `0w-0r` (period AH) and `p3` team totals not observed in recorded Fortuna fixtures. |
| 2 | `Synottip_basketball_OT_points_clause_missing` | `synottip/mapping.py:197` explicitly notes HP SYNOTtip 2026 lacks a written clause confirming OT points count for `182` (`pts_ah`). |
| **359** | **TOTAL NEGATIVE (0 unexplained)** | `310 verified + 359 negative = 669 / 669` exact partition. |

---

## 6. `lab-lean/main` (`55f3740`) `BUG-04 / BUG-05 / BUG-06` Soundness Checklist

| Bug / Invariant | Implementation | Parity & Tests |
|---|---|---|
| **BUG-04**: 3+ bookmaker & composite-axis `INCOMPATIBLE` propagation | `surebet/settlement.py:109-125` (`settlement_status`): checks all `k=2..len(fams)` subsets across `(fam, *mkt_fams)` for `INCOMPATIBLE` even if an exact tuple exists in `EVIDENCE`; never upgrades `UNVERIFIED` to `VERIFIED`. | Superset of `lab-lean/main` (handles `k=2..len(fams)` AND composite axis constituent families); `test_incompatible_propagates_to_three_bookmakers` + Suite 5A **PASS**. |
| **BUG-05**: Missing bookmaker profile in `pair_status` | `surebet/settlement_profiles.py:176-195` (`pair_status`): deduplicates/sorts `uniq = tuple(sorted(set(fams)))`, checks factor conflicts first (preserving `INCOMPATIBLE` even with missing 3rd profile), then requires `{p.book for p in profs} == set(uniq)` before `None`/`APPROVALS`. | **0-line diff** vs `lab-lean/main`; `test_pair_status_missing_profile_never_verified` + Suite 5B **PASS**. |
| **BUG-06**: Multi-family axis market `risk_lines` | `surebet/settlement.py:57-66` (`risk_lines`): inspects `set(market_families(market))` instead of `market_family(market)`, preserving `regulation_vs_overtime` & `postponement` for composite axis markets (`dnb=home~ah_-0.5=away`, `h2h_regtime=home~dc=X2`, etc.). | **0-line diff** vs `lab-lean/main`; `test_risk_lines_multi_family_axis_markets` + Suite 5C **PASS**. |
| **Two-Tier 3-way `INCOMPATIBLE` monotonicity** | `surebet/settlement_tiers.py:710-765` (`_completed`, `settlement_tiers`): evaluates proven leg conflict (`len({k for k, _ in proven}) > 1`) **before** `if not all_known or not all(proofs)`, so a proven 2-leg conflict is never masked by an unproven, unknown, or live 3rd leg. | `test_settlement_tiers_3way_incompatible_propagation` + Suite 5E **PASS**. |
| **`surebet/inspector/arb.py` caller compatibility** | Audited `surebet/inspector/arb.py:2240-2275` and `git log HEAD..lab-lean/main -- surebet/inspector/arb.py`. `arb.py` already passes all leg families to `settlement.settlement_status` and propagates `INCOMPATIBLE` from `verdict`, `st_code`, and `tiers["completed"]`. | **0 caller edits required** (`surebet/inspector/arb.py` untouched). |
