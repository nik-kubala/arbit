# R19 Lean 4 Formal Verification Report (`feat/r19-lean4-verified`)

This report documents the end-to-end machine verification of all **6 Lean 4 proof modules** (**295 public + 103 private = 398 theorems**, **295/295 `#print axioms`**, **0 `sorry`/admit/custom axioms**, **0 warnings**) and all **6 paired adversarial Python/Node verification suites** (**184,420 checks/cases**, **0 divergences**) landed on branch `feat/r19-lean4-verified` (base `67f7d55`).

---

## 1. Executive Summary & Toolchain Provenance

- **Branch / Base:** `feat/r19-lean4-verified` branched from `67f7d55` (`origin/release/proxmox2-r18-20261215`), covering all 6 verified Lean 4 proof modules, the surgical `surebet/matcher.py` soundness fix (`0a7f9c0`), CI gate integration (`9eec0c0`), and the `AG-REVIEW` P1/P2 remediation pass.
- **Pinned Toolchain (`formal/lean/lean-toolchain`):** `leanprover/lean4:v4.14.0`
- **Local `elan` Activation:** Installed and activated locally via `elan` (`elan default leanprover/lean4:v4.14.0`), compiling all modules natively from scratch with zero external Lake dependencies (`formal/lean/lake-manifest.json` locked to empty packages):
  - `Lean (version 4.14.0, arm64-apple-darwin23.6.0, commit 410fab728470, Release)`
  - `Lake version 5.0.0-410fab7 (Lean version 4.14.0)`
- **Zero-Cheat Kernel Policy (100% Enforced):**
  - Pure Lean 4 core (`Init` only) across all 6 modules: **0 external `import`s**.
  - **0 `sorry`**, **0 `sorryAx`**, **0 `admit`**, **0 custom `axiom`**, **0 `lcProof`**, **0 `ofReduceBool`/`trustCompiler`/`native_decide`**, **0 `unsafe`/`partial`/`opaque`/`extern`/`implemented_by`**, **0 compiler warnings** (strictly machine-enforced by `check_lean_static.py --lake`).
  - **295/295** public theorems emit an explicit `#print axioms` report checked by both `check_lean_static.py --lake` and an independent `lake env lean --stdin` audit, depending strictly on standard Lean 4 core axioms (`propext`, `Classical.choice`, `Quot.sound`) or no axioms at all.
- **Real Bugs Discovered & Dispositions:**
  - **5 real `surebet/matcher.py` subset-identity soundness divergences** (`A1`, `A2`, `B1/B1b`, `B2`, `B3/B3b`) caught by `SubsetIdentity.lean` + `verify_subset_identity.py` → **fixed** in `0a7f9c0` with regression tests in `surebet/verified_identity_tests.py`.
  - **3 real upstream market/settlement false-arbitrage bugs** (`R19-COMBO-OT-1`, `R19-COMBO-OT-2`, `R19-COMBO-SETTLEMENT-3`) caught by `ArbPartitionR19.lean` + `verify_arb_partition_r19.py` → reported to `AG-MARKETS` via `/rex` — **all 3/3 `[FIXED]`** on `feat/r19-market-classification` (`468917b` + `dd3a300`, verified via `--strict-upstream`: **EXIT 0, 17,043 checks, 0 divergences**).
  - **2 formal verifier harness bugs** → **fixed & unit-tested**: (1) multiline `#print axioms` regex in `check_lean_static.py` (`9eec0c0`, plus strict `depends\s+on\s+axioms:` and zero-warning enforcement in the `AG-REVIEW` P2-3 pass), and (2) `.git`-free release tarball resilience (`P1-1` / `P2-1`) in `verify_execution_state_machine.py` (3-tier loader with `spec_only_no_git` fallback, `--require-python`, `tarfile` `filter="data"`, and full `sys.path`/`__path__` cleanup).
  - **Phase B 16-state execution machine (`31c16774` / `AG-PHASEB-RO` `26af7d3`)** → **0 counterexamples / 0 divergences** across 65 public theorems and 4,865 adversarial checks (verified both via `git_archive:31c16774` and via `direct_import` against `AG-PHASEB-RO`).

---

## 2. Six-Module Lean 4 & Adversarial Verifier Matrix

| Module | Domain | Lean Lines | Public | Private | Total | `#print axioms` | Core Axioms Used | Verifier Script (Lines) | Checks / Cases | Divergences |
|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|
| `formal/lean/ArbPartition.lean` | Domain 1: Arb Partition & Settlement | 2,038 | 44 | 26 | 70 | 44/44 | `{propext, Classical.choice, Quot.sound}` | `verify_arb_partition.py` (835) | 103,497 checks | 0 |
| `formal/lean/WholeEuroAlloc.lean` | Domains 2 & 3: Whole-Euro Alloc & Minimax | 1,175 | 23 | 27 | 50 | 23/23 | `{propext, Classical.choice, Quot.sound}` | `verify_whole_euro_alloc.py` (1,108) | 51,480 cases | 0 |
| `formal/lean/LedgerInvariants.lean` | Domain 4: BetTracker Financial Ledger | 1,079 | 53 | 0 | 53 | 53/53 | `{propext, Quot.sound}` | `verify_ledger_invariants.py` (1,038) | 4,873 checks (174 seqs / 4,375 trans) | 0 |
| `formal/lean/SubsetIdentity.lean` | Domain 5: R18 Subset-Verified Identity (`fxv1`) | 3,006 | 44 | 15 | 59 | 44/44 | `{propext, Classical.choice, Quot.sound}` | `verify_subset_identity.py` (1,178) | 2,662 checks (660 cases) | 0 |
| `formal/lean/ExecutionStateMachine.lean` | Domain 6: Phase B 16-State Execution Machine | 2,471 | 65 | 2 | 67 | 65/65 | `{propext, Classical.choice, Quot.sound}` | `verify_execution_state_machine.py` (3,236) | 4,865 checks (3,841 seqs / 2,022 trans) | 0 |
| `formal/lean/ArbPartitionR19.lean` | Domain 7: R19 Market Families & False-Arbs | 2,245 | 66 | 33 | 99 | 66/66 | `{propext, Classical.choice, Quot.sound}` | `verify_arb_partition_r19.py` (1,059) | 17,043 checks | 0 |
| **TOTAL** | **6 Modules / 7 Domains** | **12,014** | **295** | **103** | **398** | **295/295** | **Standard core only (0 `sorryAx`)** | **6 scripts (8,454 L)** | **184,420** | **0** |

Combined formal corpus size: **20,468 lines** (`12,014` lines Lean 4 + `8,454` lines adversarial Python verifiers). In `.git`-free release tarballs without `surebet/execution/` on disk, `verify_execution_state_machine.py` falls back cleanly to `source="spec_only_no_git"` executing **6,223** pure Lean-spec invariant checks (0 divergences).

---

## 3. Baseline Diff Audit vs `67f7d55` (`8bd4196`)

Prior to adding the three R19 proof modules, all three existing baseline modules (`ArbPartition.lean`, `WholeEuroAlloc.lean`, `LedgerInvariants.lean`) were machine-checked under the newly activated local Lean `4.14.0` kernel (`8bd4196`):

- **Baseline theorem inventory:** **120 public + 53 private = 173 theorems** (`ArbPartition`: 44 pub + 26 priv = 70; `WholeEuroAlloc`: 23 pub + 27 priv = 50; `LedgerInvariants`: 53 pub + 0 priv = 53).
- **Independent diff audit (`git diff 67f7d55`, 4 files, +106/-116):**
  - Inspected all 529 lines of diff plus programmatic theorem-signature comparison across all 173 theorems.
  - **ZERO theorem/lemma statements, hypotheses, return types, or semantic definitions were weakened, altered, or deleted.**
  - All code changes were strictly tactic-only Lean 4.14.0 compatibility fixes: `Int.mul_pos` / `Int.mul_nonneg`, `dsimp only` before `omega`/`split`, explicit `Nat.mul_succ` and `Nat.succ_le_of_lt`, `trivial` for an unchanged `opening` record field, and `have _ :=` to clear 2 unused-variable compiler warnings.
  - Added `formal/lean/lake-manifest.json` (empty dependencies) so `lake build` produces a clean working tree.
- **Baseline verification gate:** `cd formal/lean && lake build` exited `0` with `0` errors / `0` warnings; `120/120` `#print axioms` passed; baseline `python3 formal/verify/run_all.py` passed `159,850` checks/cases with `0` divergences.

---

## 4. Detailed Highlights of the Three New Lean 4 Modules

### 4.1 `formal/lean/SubsetIdentity.lean` (Domain 5 — R18 Subset-Verified Group Identity)

- **Scope & Targets:** `surebet/identity.py`, `surebet/match_store.py`, `surebet/matcher.py` (`fxv1` subset-verified identity & `resolve_verified` vs `cohort_compatible` soundness).
- **Metrics:** `3,006` lines, **44 public + 15 private = 59 theorems**, **44/44 `#print axioms`**, paired verifier `formal/verify/verify_subset_identity.py` (`1,178` lines, **2,662 invariant checks across 660 cases, 0 divergences**, including exhaustive powersets, rotated IDs, dual-group attacks, A1–B3b regressions, and 320-case seeded fuzzing).
- **Key Proven Invariants:**
  - **Triplet Integrity, Kickoff Expiry & Tombstone Revocation:** Exact 8-field `TripletKey` and 3-role approval completeness (`active_record_iff`, `expired_at_kickoff_inactive`, `triplet_requires_all_three_roles`, `mismatched_triplet_key_never_completes`, `revoke_single_role_invalidates_triplet`, `revoke_role_preserves_tombstone_membership`, `revoke_member_deactivates_and_preserves_tombstone`).
  - **Header Exactness & `Z/2Z` Orientation Algebra:** Exact orientation laws (`verifiedOrientation_refl`, `verifiedOrientation_swap`, `verifiedOrientation_symm`, `verifiedOrientation_trans`), swapped home/away and header drift break `fxv1` derivation (`swapped_home_away_breaks_fx_key`, `header_drift_breaks_fx_key`, `live_or_pair_never_derives_fx`, `general_binding_conflict_vetoes_fx`, `deriveFxSignature_implies_activeApproved`).
  - **Master Soundness & Subset Preservation Under Offline Drop / ID Rotation:** `resolve_verified_soundness`, `offline_member_drop_preserves_verified`, `rotated_id_preserves_subset_and_stays_isolated`, `minimal_two_member_subset_verifies`, `single_rotated_eviction_legacyUpgradeSafe`.
  - **Non-Absorption, Non-Forgery & Quorum Boundaries:** `rotated_or_unknown_id_never_absorbed`, `forged_unapproved_member_rejected`, `singleton_never_verifies`, `missing_tipsport_anchor_never_verifies`, `unapproved_outsider_never_evicted`, `permanent_binding_member_never_evicted`, `revoking_member_removes_rotated_eviction_privilege`.
  - **Fail-Closed `HOLD` on Conflicts & Mismatches:** `dual_legacy_group_conflict_strictly_hold`, `disjoint_outsider_legacy_group_strictly_hold`, `fx_legacy_orientation_conflict_strictly_hold`, `present_drifted_or_revoked_member_strictly_hold`, `cross_lineage_mixing_rejected`, `same_bookmaker_in_subset_rejected`, `kickoff_mismatch_in_subset_rejected`, `participant_or_competition_mismatch_in_subset_rejected`, `denied_pair_in_subset_strictly_hold`, `outsider_mismatch_strictly_hold`, `outsider_claims_or_book_or_denial_strictly_hold`, `unavailable_or_competing_instance_strictly_hold`, `post_kickoff_expiry_strictly_hold`, plus non-vacuity kernel witnesses (`r13_rotated_monacobet_subset_witness`, `r13_wolfsburg_dual_group_hold_witness`).

### 4.2 `formal/lean/ExecutionStateMachine.lean` (Domain 6 — Phase B 16-State Execution Machine)

- **Scope & Targets:** Phase B execution subsystem (`31c16774:surebet/execution/{journal,state_machine,storno,adapter,replay}.py`, verified byte-identical on `AG-PHASEB-RO` `26af7d3`).
- **Metrics:** `2,471` lines, **65 public + 2 private = 67 theorems**, **65/65 `#print axioms`**, paired verifier `formal/verify/verify_execution_state_machine.py` (`3,236` lines, **4,865 invariant checks across 3,841 sequences & 2,022 live SQLite transitions, 0 divergences** via `direct_import` or `git_archive:31c16774`, plus **6,223 pure-spec invariant checks, 0 divergences** via `spec_only_no_git` in `.git`-free release tarballs).
- **Key Proven Invariants:**
  - **Exact 16-State / 34-Edge Machine Fidelity:** Exact cardinality and enumeration of all 16 `ExecutionState` values, 4 `TERMINAL_STATES`, 3 `UNCERTAIN_STATES`, 3 `SUBMITTING_TO_UNCERTAIN` crash-recovery edges, and all 34 directed edges of `ALLOWED_TRANSITIONS` (`state_machine_cardinality`, `allExecStates_complete`, `execStep_respects_allowedTransition`).
  - **Deadlock-Freedom, Acyclicity & Bounded Terminal Reachability:** Strict DAG ranking (`stateRank` in `0..10`) proving acyclicity, sharp 10-step worst-case path witness, and constructive `<= 2`-step terminal reachability on both the abstract transition graph and guarded runtime `ExecMachine` (`stateRank_le_ten`, `stateRank_zero_iff_terminal`, `allowedTransition_strictly_decreases_rank`, `allowedTransition_acyclic`, `validStatePath_length_le_ten`, `longest_path_exact_ten_steps`, `deadlock_free_abstract`, `deadlock_free_machine`, `terminal_reachable_within_two_steps`, `machine_reaches_terminal_within_two_events`, `machineMeasure_decreases_on_progress`).
  - **R16 Storno Ordering Invariant:** Exact R16 `STORNO_MATRIX` (`FortunaSK=1/600s`, `NikeSK=2/300s`, `Tipos=3/60s`, `TipsportSK=4/30s cond`, `MonacoBetSK=4/30s cond`, `Synottip=5/phone-only`, `Stake=6/jurisdiction-blocked`, unknown=`99`), tie-break `MonacoBetSK < TipsportSK`, universal pair and arbitrary-list ordering invariants, and fail-closed storno window evaluation (`storno_matrix_verified_classification`, `legLe_verified_before_nonverified`, `storno_ordering_pair_invariant`, `storno_non_cancellable_never_first`, `storno_synottip_stake_unknown_never_first`, `storno_ordering_list_invariant`, `storno_verified_rank_chain`, `storno_window_fail_closed`).
  - **Dual-Proof Refund Guard (`STORNO_CONFIRMED`):** Exact 5+5 independent-proof allowlists proving balance delta alone can never confirm a storno, spoofed/recycled/mismatched proof records are rejected, and multi-step traces preserve `dualProofInv` (`balance_delta_alone_cannot_confirm_storno`, `single_proof_plus_balance_delta_insufficient`, `spoofed_balance_delta_proof_rejected`, `recycled_proof_reference_rejected`, `mismatched_refund_fields_rejected`, `record_single_proof_never_reaches_stornoConfirmed`, `step_entering_stornoConfirmed_has_dual_proofs`, `trace_preserves_dualProofInv`).
  - **Strict No-Retry & No-Backtrack from `*_UNCERTAIN` States:** Prohibits retry/re-place and backward transitions from `LEG1_UNCERTAIN`, `LEG2_UNCERTAIN`, and `STORNO_UNCERTAIN`, enforces provider proof for reconciliation, and bounds submits to at most one per phase (`retry_events_always_forbidden`, `uncertain_states_reject_all_submits_and_retries`, `leg1_uncertain_no_retry_or_backtrack`, `leg2_uncertain_no_retry_or_backtrack`, `storno_uncertain_no_retry_or_backtrack`, `uncertain_reconcile_requires_provider_proof`, `trace_at_most_one_submit_per_phase`).
  - **Crash/Restart Journal Idempotency & Global Safety:** Replay/conflict no-ops, `n`-fold idempotency of command application and journal recovery, terminal absorption, crash-after-commit replay without double placement, prefix replay idempotency, and global safety preservation (`applyCommand_replay_unchanged`, `applyCommand_conflict_unchanged`, `applyCommand_replayN_idempotent`, `recoverJournal_idempotent`, `recoverJournal_n_idempotent`, `recoverJournal_preserves_terminal`, `recoverJournal_submitting_to_uncertain_no_double_place`, `terminal_absorbing_under_any_ops`, `crash_after_commit_recover_replay_no_double_place`, `replay_committed_cmds_noop`, `replay_prefix_of_committed_trace_noop`, `journal_ops_preserve_global_safety`).

### 4.3 `formal/lean/ArbPartitionR19.lean` (Domain 7 — R19 Market Families & False-Arb Proofs)

- **Scope & Targets:** `surebet/markets.py`, `surebet/arbitrage.py`, `surebet/settlement.py`, `surebet/settlement_tiers.py`, `surebet/ingestion/semantics.py` (R19 market expansion & combo/settlement soundness).
- **Metrics:** `2,245` lines, **66 public + 33 private = 99 theorems**, **66/66 `#print axioms`**, paired verifier `formal/verify/verify_arb_partition_r19.py` (`1,059` lines, **17,043 exact-`Fraction` checks across 7 suites, 0 divergences**; `--strict-upstream` audits the 3 tracked upstream `AG-MARKETS` combo bugs).
- **Key Proven Invariants:**
  - **General `n`-Way Reciprocal-Stake Portfolio Soundness:** Exact rational `n`-way partition sufficiency and total-loss theorem when any reachable state is uncovered (`portfolio_partition_sound`, `arb_nway_partition_sound`, `missing_state_total_loss`, `arbCond2_iff_arbCondN`).
  - **Sound Same-Scope Combos, Odd/Even, Countable Non-Goal & Period Markets:** Pruned & full combos (`partition_combo_pruned_sound`, `partition_combo_h2h_totals05_pruned_complete`, `partition_combo_totals15_btts_pruned_complete`, `partition_combo_h2h_totals_complete`, `partition_combo_htft_complete`), Odd/Even with `0 = even` (`partition_odd_even_complete`), countable non-goal/team Totals & AH (`partition_countable_totals_line_pair_sound`, `partition_unit_ah_line_pair_sound`, `partition_team_totals_half_complete`), period-scoped 1X2/DNB+DC/BTTS, Team To Score, DC vs 1X2 complement, and combo settlement-tier propagation (`combo_settlement_incompatibility_propagates`).
  - **R19 Expansion Markets (Esports, Basketball, Soccer `dc` Axis Unlock):**
    - Esports BO3/BO5 `maps` & `map1..5`: `partition_esports_bo3_maps_totals25_complete`, `partition_esports_bo3_maps_ah15_complete`, `partition_esports_bo5_maps_totals_complete`, `partition_esports_bo5_maps_ah_complete`, `partition_esports_mapk_winner_complete`.
    - Basketball period & OT point handicaps: `partition_basketball_period_pts_ah_complete` (half-point + integer push), `partition_basketball_ot_pts_ah_half_complete`.
    - Soccer `dc` ↔ `ah` cross-axis unlock & non-AH impossibility: `dc_oneX_equiv_ah_plus_half`, `dc_xTwo_equiv_ah_minus_half_away`, `partition_dc_vs_ah_cross_axis_complete`, and `dc_oneTwo_not_any_ah_line` (proving `dc 12` matches no quarter-line `q : Int` on either side, Asian or strict).
  - **15 Exact-Rational False-Arbitrage Counterexamples:**
    1. `counterexample_combo_mixed_regtime_ot_hockey` (mixed regtime+OT ice hockey combo, `0-0 reg + 1-0 OT`)
    2. `counterexample_combo_handball_halves_vs_ot_totals` (handball `1H + 2H` vs OT totals)
    3. `counterexample_odd_even_zero_void_asymmetry` (`0` goals void vs even)
    4. `counterexample_odd_even_regtime_vs_ot_parity_flip` (regtime vs OT parity flip)
    5. `counterexample_card_counting_asymmetry` (2-vs-3 card counting for second yellow → red)
    6. `counterexample_tennis_super_tiebreak_games_asymmetry` (super-tiebreak 1 game vs 10 points)
    7. `counterexample_basketball_two_leg_draw_no_ot` (basketball 2-leg regtime draw)
    8. `counterexample_basketball_q4_2h_ot_inclusion_mismatch` (Q4/2H OT inclusion mismatch)
    9. `counterexample_hockey_shootout_goal_asymmetry` (ice hockey shootout `+1` goal asymmetry)
    10. `counterexample_volleyball_golden_set_asymmetry` (volleyball golden set asymmetry)
    11. `counterexample_h2h_home_vs_dc_12_missing_draw` (`h2h home + dc 12` missing draw state)
    12. `counterexample_esports_bo2_draw_misclassified_as_bo3` (BO2 `1-1` draw misclassified as BO3)
    13. `counterexample_esports_bo3_vs_bo5_maps_ah_mismatch` (BO3 vs BO5 `3-1` map AH mismatch)
    14. `counterexample_esports_map_rounds_regtime_vs_ot_mismatch` (CS2 `12-12` reg 24 vs OT 28 rounds)
    15. `counterexample_basketball_dnb_regtime_vs_ot_ml_mismatch` (basketball `80-80 -> 84-88` regtime DNB vs OT ML)

---

## 5. Complete Catalog of Real Bugs Caught & Dispositions

### 5.1 Five Real `surebet/matcher.py` Subset-Identity Soundness Divergences — **FIXED (`0a7f9c0`)**

Formalizing `SubsetIdentity.lean` and differential-fuzzing `resolve_verified` against `cohort_compatible` in `verify_subset_identity.py` uncovered **5 distinct soundness divergences** (reproducing as **6 failing checks** on unpatched base `67f7d55`):

| ID | Affected Code | Root Cause | Fix & Verification (`0a7f9c0`) |
|---|---|---|---|
| **A1** | `surebet/matcher.py:2828-2910` (`cohort_compatible` / `current_cohort`) | Fail-open on `fx`-vs-legacy relative orientation conflict when `other_inst == []` because `legacy_cohorts` reconstruction was gated inside `if anchor_outsiders:`. | Moved `legacy_cohorts` reconstruction unconditionally for `fx` cohorts so legacy orientation compatibility is always enforced. |
| **A2** | `surebet/matcher.py:2828-2910` (`cohort_compatible`) | Fail-open on internal dual-legacy-group conflict (e.g. 5 approved members splitting into 2 legacy groups) when `other_inst == []`. | Unconditional `legacy_cohorts` check now enforces `len(legacy_cohorts) <= 1` for every `fx` group. |
| **B1 / B1b** | `surebet/matcher.py:3258-3267, 3462-3475` (`resolve_verified` Pass 1 & Pass 2) | `resolve_verified` returned verified while `cohort_compatible=False` on 2-hop and secondary-anchor denied pairs. | Added `not _denied_members(sorted(members), distinct)` in Pass 1 anchor spelling branch and secondary-anchor peer denial checks in Pass 2. |
| **B2** | `surebet/matcher.py:3011` (`_spelling_only`) vs `2860` (`cohort_compatible`) | `resolve_verified` returned verified while `cohort_compatible=False` on 2-hop 2-character unrelated names (`"XX"` / `"YY"`): `_spelling_only` matched only `[^\W_]{3,}` without the `[^\W_]+` short-word fallback used in `cohort_compatible`. | Added `[^\W_]+` short-word fallback in `_spelling_only` when a member has unmapped names with no 3+ char tokens. |
| **B3 / B3b** | `surebet/matcher.py:3003, 3462-3475` (`_spelling_only` / Pass 2) vs `2851` | Case-variant same-bookmaker bypass (`"MonacoBetSK"` vs `"monacobetsk"`): case-sensitive `s.scope[0]` vs `.lower()` in `cohort_compatible`. | Normalized bookmaker names with `.lower()` in `_spelling_only` and enforced distinct lowercased books across secondary-anchor peers in Pass 2. |

- **Ownership & Regression Gate:** Surgical fix applied in commit `0a7f9c0` (`surebet/matcher.py` + `surebet/verified_identity_tests.py`, adding `r19_subset_identity_soundness_regressions()`) after `AG-MAIN` confirmed exclusive ownership. Verified by `verify_subset_identity.py` (**660 cases, 2,662 checks, 0 divergences**) and all **12 `surebet` identity/matching/publication/inspector test suites** (**ALL PASS, 0 regressions**).

### 5.2 Three Real Upstream Market/Settlement False-Arb Bugs — **REPORTED to `AG-MARKETS` via `/rex`**

`ArbPartitionR19.lean` + `verify_arb_partition_r19.py` uncovered **3 real false-arbitrage bugs** in upstream market/settlement files owned by the parallel `AG-MARKETS` stream (`feat/r19-market-classification`):

| ID | Upstream Location | Root Cause & Concrete Failure | Disposition |
|---|---|---|---|
| **`R19-COMBO-OT-1`** | `surebet/markets.py:141-169`, `surebet/ingestion/semantics.py:115-125` | Ice hockey `x:h2h_regtime&totals_0.5&rt_btts` mixes regulation-time and OT components in `_combo()` / `_combo_token()`, falsely pruning reachable `draw+over+no` (`0-0 reg + 1-0 OT`). Live `find_surebets()` emits a **`+9.96%` false arbitrage** resulting in **`-100%` total loss**. | **CLOSED** in `AG-MARKETS` Wave 1 commit `468917b` (`semantics.py:_combo()` rejects OT/mixed scopes; `markets.py:combo_outcomes(key, sport=None)` fails closed to `full`). |
| **`R19-COMBO-OT-2`** | `surebet/markets.py:147` | Handball `x:1h_totals_0.5&2h_totals_0.5&totals_0.5` (and `x:rt_totals_0.5&totals_0.5`, `x:rt_btts&btts`) prunes reachable `under+under+over` (`0-0 reg + 1-0 OT`). | **CLOSED** in `AG-MARKETS` Wave 1 commit `468917b`. |
| **`R19-COMBO-SETTLEMENT-3`** | `surebet/settlement.py:43-50, 110-125` | `market_families` does not expand `x:*` combo constituent parts, so a constituent `INCOMPATIBLE` settlement tier fails to propagate to the enclosing combo market. | **`[FIXED]`** in `AG-MARKETS` commit `dd3a300` (`surebet/settlement.py` expands `x:*` via `combo_parts` into `["combo", *part_families]`). |

- **Cross-Branch Verification & Isolation:** `surebet/markets.py`, `surebet/ingestion/semantics.py`, and `surebet/settlement.py` were intentionally left untouched on `feat/r19-lean4-verified` to prevent cross-stream merge conflicts. Running `verify_arb_partition_r19.py --strict-upstream` read-only against `AG-MARKETS` (`feat/r19-market-classification` @ `dd3a300`) exits **`0` with 17,043 exact-`Fraction` checks, 0 divergences, and all 3/3 tracked upstream bugs automatically flipped to `[FIXED]`** (with all 8 `settlement_tiers` exclusion guards intact).

### 5.3 Formal Verifier Harness Hardening & `AG-REVIEW` P1/P2 Remediation — **FIXED**

1. **Multiline `#print axioms` parser & zero-warning gate (`formal/verify/check_lean_static.py`, `surebet/formal_tests.py`):**
   - Original single-line regex at `check_lean_static.py:288` missed Lean 4.14.0's 2–3-line wrapped `#print axioms` output on long theorem names (`WholeEuroAlloc.fixed_leg1_capped_no_profitable_euro_iff_storno` + 5 theorems in `ExecutionStateMachine.lean`). Fixed in `9eec0c0` with a `re.MULTILINE` `finditer` parser plus wrapped `sorryAx`/`CustomAxiom`/`ofReduceBool`/`trustCompiler` rejection self-tests in `surebet/formal_tests.py`.
   - Hardened per `AG-REVIEW` **P2-3**: `depends\s+on\s+axioms:` whitespace-flexible matching and strict failure on Lean `warning:` lines in `run_lake_build()` and `lake env lean` output, with dedicated unit tests in `surebet/formal_tests.py`.
2. **`.git`-free release tarball resilience (`formal/verify/verify_execution_state_machine.py` — `AG-REVIEW` P1-1 & P2-1):**
   - Previous loader invoked `git archive 31c16774` unconditionally when `surebet/execution/` was absent, crashing with `CalledProcessError(128)` inside `.git`-free release tarballs (`deploy/bin/surebet-release`) or shallow clones.
   - Fixed with a 3-tier loader: (a) if `surebet/execution/` exists on disk (or is installed) → `direct_import` (fails loudly on any import error, never silently downgrades); (b) else if inside a git worktree containing `31c16774:surebet/execution` → `git_archive:31c16774` extracted with `tarfile.extractall(..., filter="data")` when supported and full `sys.modules["surebet"].__path__`, `sys.path`, and temp-dir cleanup in `finally`; (c) else → exits non-zero (`rc=2`) if `--require-python` is passed, or executes a self-contained Lean-spec invariant pass (`source="spec_only_no_git"`, **6,223** genuine checks across all 5 invariant families, `0` divergences).
3. **Domain label polish (`AG-REVIEW` P2-2 & P2-4):**
   - Aligned cosmetic labels (`Domain 6` in `verify_execution_state_machine.py`, `Domain 7` in `verify_arb_partition_r19.py`) and updated this report to remove stale pre-report HEAD references and reflect `AG-MARKETS` `dd3a300` & `AG-PHASEB-RO` verification results.

### 5.4 Phase B Execution State Machine Audit — **0 COUNTEREXAMPLES / 0 DIVERGENCES**

- Audited `31c16774:surebet/execution/` (`origin/feat/phase-b-execution`) and cross-checked against `AG-PHASEB-RO` (`feat/r19-phaseb-readonly-readers`, HEAD `26af7d3` / `308fe9e`).
- Verified `git diff 31c16774..26af7d3` is empty across all 5 core modules (`journal.py`, `state_machine.py`, `storno.py`, `adapter.py`, `replay.py`).
- All **65 public (+ 2 private) Lean theorems** and **4,865 adversarial checks** (3,841 sequences, 2,022 live SQLite transitions) aligned 100% with **0 counterexamples** and **0 divergences** — verified via both `git_archive:31c16774` and `direct_import` (against `AG-PHASEB-RO` / extracted `surebet/execution/`), plus **6,223** pure-spec checks (`0` divergences) in `.git`-free release tarballs.

---

## 6. Exact Verification Command Results (`feat/r19-lean4-verified`)

Every verification gate below was executed cleanly on `feat/r19-lean4-verified` with `Lean 4.14.0` / `Lake 5.0.0-410fab7` and independently re-audited:

| # | Command | Result | Exact Summary Output |
|---|---|---|---|
| 1 | `cd formal/lean && lake clean && lake build` | **PASS (`rc=0`)** | 0 errors, 0 warnings across all 6 Lake roots (`ArbPartition`, `WholeEuroAlloc`, `LedgerInvariants`, `SubsetIdentity`, `ExecutionStateMachine`, `ArbPartitionR19`). |
| 2 | `python3 formal/verify/check_lean_static.py --lake` | **PASS (`rc=0`)** | `FORMAL LEAN STATIC AUDIT: PASS \| 295 public theorems (+103 private) \| 295/295 #print axioms \| 0 sorry/admit/custom-axiom` (strict zero-warning enforcement). |
| 3 | Independent `lake env lean --stdin` `#print axioms` audit | **PASS (`rc=0`)** | 295/295 public theorems across all 6 built modules depend ONLY on `{propext, Classical.choice, Quot.sound}` (or none); 0 `sorryAx`. |
| 4 | `python3 formal/verify/run_all.py -q` | **PASS (`rc=0`)** | `OVERALL: PASS \| TOTAL CHECKS/CASES: 184,420 \| TOTAL DIVERGENCES: 0` |
| 5 | `python3 -m surebet.formal_tests --lake -q` | **PASS (`rc=0`)** | `formal_tests static: PASS (295 public theorems, 295/295 #print axioms, 0 sorry/admit/custom-axiom)` + `formal_tests adversarial: PASS (184,420 checks/cases, 0 divergences)` |
| 6 | `python3 -m unittest -v surebet.formal_tests` | **PASS (`rc=0`)** | All formal static, multiline `#print axioms`, zero-warning, `.git`-free tarball, and adversarial gate tests OK. |
| 7 | `.git`-free release tarball (`git archive HEAD` → `verify_execution_state_machine.py`) | **PASS (`rc=0` / `--require-python` `rc=2`)** | Default: `source="spec_only_no_git"`, **6,223 checks, 0 divergences** (`0.023s`); `--require-python`: fails loudly (`rc=2`); with `surebet/execution/`: `source="direct_import"`, **4,865 checks, 0 divergences** (broken import fails loudly). |
| 8 | Cross-branch audits (`AG-MARKETS` `dd3a300`, `AG-PHASEB-RO`) | **PASS (`rc=0`)** | `verify_arb_partition_r19.py --strict-upstream` @ `dd3a300`: **17,043 checks, 0 divergences, 3/3 `[FIXED]`**; `verify_execution_state_machine.py` (`direct_import`) @ `AG-PHASEB-RO`: **4,865 checks, 0 divergences**. |
| 9 | 12 `surebet` identity / matching / publication / inspector suites | **ALL PASS (`rc=0`)** | `verified_identity_tests`, `fixture_proof_tests`, `identity_r13_fragility_tests`, `identity_resolver_tests`, `identity_evaluation_tests`, `matching_tests` (55 tests), `publication_tests`, `verified_registry_tests`, `wave1_matching_tests`, `inspector.tests_compare`, `overlap_delivery_tests`, `publication_freshness_tests`. |

---

## 7. Cross-Panel `/rex` Coordination Summary

- **`AG-MARKETS` (`feat/r19-market-classification`, Wave 1 commits `468917b`, `a0bd592`, `dd3a300`):**
  - Locked `formal/lean/*` and `formal/verify/*` ownership strictly to `AG-LEAN` and aligned on the 7-field market-family contract schema.
  - Reported `R19-COMBO-OT-1`, `R19-COMBO-OT-2`, and `R19-COMBO-SETTLEMENT-3` with exact Lean counterexamples and Python reproducers; verified **all 3/3 `[FIXED]`** on `dd3a300` via `verify_arb_partition_r19.py --strict-upstream` (**17,043 checks, 0 divergences**).
  - Audited `468917b` and `dd3a300` read-only and confirmed every newly introduced market family (`oddeven`, soccer `corners`, esports `maps`/`map1..5`, soccer `dc` axis unlock, `eh`/`margin` boundary behavior) and all 8 `settlement_tiers` exclusion guards are 100% covered with zero new false-arb issues.
- **`AG-PHASEB-RO` (`feat/r19-phaseb-readonly-readers`, HEAD `26af7d3` / `308fe9e`):**
  - Synced schema contract for all 16 states, 34 edges, R16 storno priority matrix, dual-proof refund guard, and SQLite WAL journal replay idempotency.
  - Confirmed empty `git diff 31c16774..26af7d3` across all 5 core execution files and **0 counterexamples** across 4,865 adversarial checks (`direct_import` PASS).
- **`AG-MAIN`:**
  - Delivered kickoff acknowledgment, obtained explicit exclusive-ownership clearance before committing the surgical `surebet/matcher.py` + `surebet/verified_identity_tests.py` soundness fix (`0a7f9c0`), and sent `AG-REVIEW` submission status pings.

---

## 8. Commit History (`67f7d55..HEAD` on `feat/r19-lean4-verified`)

| # | Commit SHA | Subject | Files & Diffstat |
|---|---|---|---|
| 1 | `8bd4196` (`8bd4196e9dbadd531b5e1637dc7e24ee360f9efc`) | `formal(lean): verify all 120 baseline theorems with lake build` | `formal/lean/{ArbPartition,WholeEuroAlloc,LedgerInvariants}.lean`, `formal/lean/lake-manifest.json` (`4 files, +106/-116`) |
| 2 | `0a7f9c0` (`0a7f9c0cf0eeab92ab9b8345de8619aa774d596c`) | `fix(identity): close resolve_verified vs cohort_compatible subset-identity divergences` | `surebet/matcher.py`, `surebet/verified_identity_tests.py` (`2 files, +182/-46`) |
| 3 | `2d5e4ba` (`2d5e4ba8488869577ce52e68076f6f20f00b04d1`) | `formal(lean): add SubsetIdentity.lean and adversarial subset-identity verifier` | `formal/lean/SubsetIdentity.lean`, `formal/verify/verify_subset_identity.py` (`2 files, +4184`) |
| 4 | `654ec01` (`654ec01b2864da19c797e68c468ce4fda80473a2`) | `formal(lean): add ExecutionStateMachine.lean and Phase B adversarial verifier` | `formal/lean/ExecutionStateMachine.lean`, `formal/verify/verify_execution_state_machine.py` (`2 files, +4676`) |
| 5 | `2503080` (`250308075de3c54ec6fad6b9274361bb9b744893`) | `formal(lean): add ArbPartitionR19.lean and R19 market-partition verifier` | `formal/lean/ArbPartitionR19.lean`, `formal/verify/verify_arb_partition_r19.py` (`2 files, +3304`) |
| 6 | `9eec0c0` (`9eec0c01d424d43d28a427247106f4f8f410db17`) | `formal(verify): integrate all 6 Lean modules, fix multiline axiom parser, update formal tests` | `formal/README.md`, `formal/lean/lakefile.toml`, `formal/verify/{check_lean_static,run_all}.py`, `surebet/formal_tests.py` (`5 files, +205/-80`) |
| 7 | `23bf90f` (`23bf90f9667e54b58a47a1fde8745b97f776acb4`) | `docs(formal): add LEAN4_VERIFICATION_REPORT.md` | `docs/LEAN4_VERIFICATION_REPORT.md` (`1 file, +194`) |

*(Followed by the `AG-REVIEW` P1/P2 remediation commit updating `formal/verify/{verify_execution_state_machine,verify_arb_partition_r19,check_lean_static}.py`, `surebet/formal_tests.py`, and this report.)*
