# Formal Verification CI Gate (`formal/`)

Ported cleanly from `lab-lean/main` (`55f3740`) without weakening or skipping any proof or assertion.

## Layout

| Path | Purpose |
|---|---|
| `formal/lean/lean-toolchain` | Pinned Lean 4 toolchain (`leanprover/lean4:v4.14.0`). |
| `formal/lean/lakefile.toml` | Lake package manifest (`SurebetFormal`, roots: `ArbPartition`, `WholeEuroAlloc`, `LedgerInvariants`). |
| `formal/lean/ArbPartition.lean` | Domain 1 Lean 4 proofs — exact rational arbitrage iff, market outcome partitions, settlement monotonicity (**44** public + **26** private theorems, **44** `#print axioms`). |
| `formal/lean/WholeEuroAlloc.lean` | Domains 2 & 3 Lean 4 proofs — tick-step/whole-euro cent-floor allocation, grid dominance, exact Leg 2 bounds, storno impossibility & minimax optimality (**23** public + **27** private theorems, **23** `#print axioms`). |
| `formal/lean/LedgerInvariants.lean` | Domain 4 Lean 4 proofs — BetTracker capital/stake conservation, reversal inverse, idempotency, daily cap/limit holds, unknown-state safety, match exposure symmetry (**53** public theorems, **53** `#print axioms`). |
| `formal/verify/run_all.py` | Unified runner executing all 3 adversarial Python/Node verifiers (**159,850** total checks/cases on patched runtime). |
| `formal/verify/verify_arb_partition.py` | Domain 1 adversarial verifier (**103,497** checks against `surebet/arbitrage.py`, `surebet/settlement*.py`). |
| `formal/verify/verify_whole_euro_alloc.py` | Domains 2 & 3 adversarial verifier (**51,480** cases against `surebet/inspector/allocation.py`, `execution.js`, `assisted.js`, `telegram_calc.py`, `owner_stake.py`, `arb.py`). |
| `formal/verify/verify_ledger_invariants.py` | Domain 4 adversarial state-machine verifier (**4,873** invariant checks across 174 sequences / 4,375 transitions against real SQLite BetTracker v1/v2). |
| `formal/verify/check_lean_static.py` | Fast (~0.1s) offline Lean 4 static integrity auditor + optional `--lake` machine-check gate. |
| `surebet/formal_tests.py` | `unittest` & CLI CI gate integrating both static Lean verification and unweakened `formal/verify/run_all.py`. |

All three `.lean` files are **pure Lean 4 core (`Init` only)**: 0 external imports, 0 `sorry`/`sorryAx`, 0 `admit`, 0 custom `axiom`, 0 `lcProof`, 0 `ofReduceBool`/`trustCompiler`/`native_decide`, 0 `unsafe`/`partial`/`opaque`/`extern`/`implemented_by`, balanced comments/strings, and **120/120** public theorems audited with `#print axioms`.

## 1-Command Local Lean 4 Verification

When Lean 4 (`elan` + `leanprover/lean4:v4.14.0`) is installed locally:

```bash
# Direct Lake machine-check of all 120 theorems + #print axioms output
(cd formal/lean && lake build)
```

Or run the strict combined static + `lake build` + `lake env lean <root>.lean` axiom gate (always re-evaluates `#print axioms` even with a warm `.lake/build` cache, verifies all 120 theorems emit an axiom report, and rejects `sorryAx` or any non-standard axiom outside `{propext, Classical.choice, Quot.sound}`):

```bash
python3 formal/verify/check_lean_static.py --lake
```

Without Lean installed locally, run the zero-dependency static integrity gate (~0.1s):

```bash
python3 formal/verify/check_lean_static.py
```

## CI Gate & Test-Harness Entry Points

```bash
# 1. Unified adversarial verifier directly (all 3 domains, unweakened)
python3 formal/verify/run_all.py

# 2. Combined formal CI gate (static Lean audit + full unweakened run_all.py)
python3 -m surebet.formal_tests

# 3. Fast static Lean + harness gate only (~0.1s)
python3 -m surebet.formal_tests --static-only

# 4. Standard Python unittest runner (both FormalLeanStaticTests & FormalAdversarialGateTests)
python3 -m unittest surebet.formal_tests
python3 -m unittest surebet.formal_tests.FormalLeanStaticTests

# 5. Full repository offline test suite (`surebet.tests`)
#    - Runs BOTH `formal_tests.run_static()` (~0.1s) AND full unweakened
#      `formal_tests.run_adversarial(quiet=True)` (`formal/verify/run_all.py`, ~20s)
#      unconditionally on every invocation:
python3 -m surebet.tests
```

> Note: `verify_whole_euro_alloc.py` executes `surebet/inspector/static/execution.js` and `assisted.js` via local `node`. `run_all.py` automatically resolves `TMPDIR` symlinks (macOS `/var -> /private/var`) and runs from the repository root regardless of the caller's working directory.

## Verified Baseline (`int/r17-all-fixes` `f7f835d`)

The adversarial verifiers in `formal/verify/` import and test live production modules directly and are **never weakened or skipped**. With `BUG-01..BUG-17` merged in `int/r17-all-fixes` (`f7f835d`, via `852b38f` and `08d6977`):

- **Static Lean 4 audit (`check_lean_static.py` / `FormalLeanStaticTests`):** **PASS** (120/120 public theorems + `#print axioms`, 0 `sorry`/admit/custom axioms, ~0.1s).
- **Adversarial verifiers (`formal/verify/run_all.py` / `FormalAdversarialGateTests`):** **PASS** (**159,850/159,850** checks/cases, **0** divergences, ~20s):
  - `verify_arb_partition.py`: 103,497/103,497 checks, **0 divergences**.
  - `verify_whole_euro_alloc.py`: 51,480/51,480 cases, **0 divergences**.
  - `verify_ledger_invariants.py`: 4,873/4,873 invariant checks (174 sequences, 4,375 transitions), **0 divergences**.
- **`python3 -m surebet.tests`:** executes both `formal_tests.run_static()` and `formal_tests.run_adversarial(quiet=True)` unconditionally.
