# Formal Verification CI Gate (`formal/`)

Machine-verified Lean 4 (`leanprover/lean4:v4.14.0`, pure `Init` only) formal proofs and unweakened adversarial Python/Node verification suites covering core arbitrage, allocation, ledger, group identity, Phase B execution state-machine, and R19 market-partition invariants.

## Layout

| Path | Purpose |
|---|---|
| `formal/lean/lean-toolchain` | Pinned Lean 4 toolchain (`leanprover/lean4:v4.14.0`). |
| `formal/lean/lakefile.toml` | Lake package manifest (`SurebetFormal`, 6 roots: `ArbPartition`, `WholeEuroAlloc`, `LedgerInvariants`, `SubsetIdentity`, `ExecutionStateMachine`, `ArbPartitionR19`). |
| `formal/lean/ArbPartition.lean` | Domain 1 Lean 4 proofs — exact rational arbitrage iff, market outcome partitions, settlement monotonicity (**44** public + **26** private = **70** theorems, **44** `#print axioms`). |
| `formal/lean/WholeEuroAlloc.lean` | Domains 2 & 3 Lean 4 proofs — tick-step/whole-euro cent-floor allocation, grid dominance, exact Leg 2 bounds, storno impossibility & minimax optimality (**23** public + **27** private = **50** theorems, **23** `#print axioms`). |
| `formal/lean/LedgerInvariants.lean` | Domain 4 Lean 4 proofs — BetTracker capital/stake conservation, reversal inverse, idempotency, daily cap/limit holds, unknown-state safety, match exposure symmetry (**53** public theorems, **53** `#print axioms`). |
| `formal/lean/SubsetIdentity.lean` | Domain 5 Lean 4 proofs — R18 subset-verified group identity (`fxv1`): triplet integrity, kickoff expiry, tombstone-preserving revocation, Z/2Z orientation algebra, offline drop / ID-rotation subset preservation, non-absorption, non-forgery, and fail-closed dual-group HOLD (**44** public + **15** private = **59** theorems, **44** `#print axioms`). |
| `formal/lean/ExecutionStateMachine.lean` | Domain 6 Lean 4 proofs — Phase B 16-state execution machine: 34-edge DAG acyclicity & bounded terminal reachability, R16 storno ordering, dual-proof refund guard (`STORNO_CONFIRMED`), strict no-retry from `*_UNCERTAIN`, and crash/restart journal idempotency (**65** public + **2** private = **67** theorems, **65** `#print axioms`). |
| `formal/lean/ArbPartitionR19.lean` | Domain 7 Lean 4 proofs — R19 market-family partition completeness (`n`-way reciprocal portfolios, same-scope combos, Odd/Even, countable non-goal/team/period Totals & AH, esports BO3/BO5 `maps`/`map_k`, basketball `pts_ah`/`1h_pts_ah`/`q1_pts_ah`, soccer `dc` vs `ah` equivalence & `dc 12` impossibility) + 15 exact-rational false-arb counterexamples (**66** public + **33** private = **99** theorems, **66** `#print axioms`). |
| `formal/verify/run_all.py` | Unified runner executing all 6 adversarial Python/Node verifiers (**184,420** total checks/cases, **0** divergences). |
| `formal/verify/verify_arb_partition.py` | Domain 1 adversarial verifier (**103,497** checks against `surebet/arbitrage.py`, `surebet/settlement*.py`). |
| `formal/verify/verify_whole_euro_alloc.py` | Domains 2 & 3 adversarial verifier (**51,480** cases against `surebet/inspector/allocation.py`, `execution.js`, `assisted.js`, `telegram_calc.py`, `owner_stake.py`, `arb.py`). |
| `formal/verify/verify_ledger_invariants.py` | Domain 4 adversarial state-machine verifier (**4,873** invariant checks across 174 sequences / 4,375 transitions against real SQLite BetTracker v1/v2). |
| `formal/verify/verify_subset_identity.py` | Domain 5 adversarial subset-identity verifier (**2,662** invariant checks across 660 cases against live `surebet/matcher.py` / `surebet/match_store.py`). |
| `formal/verify/verify_execution_state_machine.py` | Domain 6 adversarial Phase B verifier (**4,865** invariant checks across 3,841 sequences / 2,022 SQLite transitions against `surebet/execution/`). |
| `formal/verify/verify_arb_partition_r19.py` | Domain 7 adversarial R19 market-partition & false-arb verifier (**17,043** exact-`Fraction` checks; `--strict-upstream` audits tracked upstream combo bugs). |
| `formal/verify/check_lean_static.py` | Fast (~0.2s) offline Lean 4 static integrity auditor + optional `--lake` machine-check gate (supports multiline `#print axioms` output). |
| `surebet/formal_tests.py` | `unittest` & CLI CI gate integrating both static Lean verification and unweakened `formal/verify/run_all.py`. |

All six `.lean` files are **pure Lean 4 core (`Init` only)**: 0 external imports, 0 `sorry`/`sorryAx`, 0 `admit`, 0 custom `axiom`, 0 `lcProof`, 0 `ofReduceBool`/`trustCompiler`/`native_decide`, 0 `unsafe`/`partial`/`opaque`/`extern`/`implemented_by`, balanced comments/strings, and **295/295** public theorems (+ **103** private = **398** total theorems) machine-verified with `#print axioms` using standard Lean 4 core axioms (`propext`, `Classical.choice`, `Quot.sound`) only.

## 1-Command Local Lean 4 Verification

When Lean 4 (`elan` + `leanprover/lean4:v4.14.0`) is installed locally:

```bash
# Direct Lake machine-check of all 295 public (+103 private) theorems + #print axioms output
(cd formal/lean && lake build)
```

Or run the strict combined static + `lake build` + `lake env lean <root>.lean` axiom gate (always re-evaluates `#print axioms` even with a warm `.lake/build` cache, verifies all 295 public theorems emit an axiom report, and rejects `sorryAx` or any non-standard axiom outside `{propext, Classical.choice, Quot.sound}`):

```bash
python3 formal/verify/check_lean_static.py --lake
```

Without Lean installed locally, run the zero-dependency static integrity gate (~0.2s):

```bash
python3 formal/verify/check_lean_static.py
```

## CI Gate & Test-Harness Entry Points

```bash
# 1. Unified adversarial verifier directly (all 6 suites, unweakened)
python3 formal/verify/run_all.py

# 2. Combined formal CI gate (static Lean audit + full unweakened run_all.py)
python3 -m surebet.formal_tests

# 3. Combined formal CI gate WITH live Lean 4 `lake build` + `#print axioms` check
python3 -m surebet.formal_tests --lake

# 4. Fast static Lean + harness gate only (~0.2s)
python3 -m surebet.formal_tests --static-only

# 5. Standard Python unittest runner (both FormalLeanStaticTests & FormalAdversarialGateTests)
python3 -m unittest surebet.formal_tests

# 6. Full repository offline test suite (`surebet.tests`)
python3 -m surebet.tests
```

> Note: `verify_whole_euro_alloc.py` executes `surebet/inspector/static/execution.js` and `assisted.js` via local `node`. `verify_execution_state_machine.py` loads `surebet/execution/` directly when present or cleanly from `git archive 31c16774` into an auto-cleaned temporary directory. `run_all.py` automatically resolves `TMPDIR` symlinks (macOS `/var -> /private/var`) and runs from the repository root regardless of the caller's working directory.

## Verified R19 Totals (`feat/r19-lean4-verified`)

- **Lean 4 kernel (`lake clean && lake build` + `check_lean_static.py --lake`, `leanprover/lean4:v4.14.0`):** **PASS** (**295** public + **103** private = **398** theorems, **295/295** `#print axioms`, 0 errors, 0 warnings, 0 `sorry`/admit/custom axioms).
- **Adversarial verifiers (`formal/verify/run_all.py` / `FormalAdversarialGateTests`):** **PASS** (**184,420/184,420** checks/cases, **0** divergences):
  - `verify_arb_partition.py`: 103,497 checks, **0 divergences**.
  - `verify_whole_euro_alloc.py`: 51,480 cases, **0 divergences**.
  - `verify_ledger_invariants.py`: 4,873 invariant checks (174 sequences, 4,375 transitions), **0 divergences**.
  - `verify_subset_identity.py`: 2,662 invariant checks (660 cases), **0 divergences**.
  - `verify_execution_state_machine.py`: 4,865 invariant checks (3,841 sequences, 2,022 transitions), **0 divergences**.
  - `verify_arb_partition_r19.py`: 17,043 exact-`Fraction` checks, **0 divergences** (3 tracked upstream `AG-MARKETS` combo bugs audited cleanly).
