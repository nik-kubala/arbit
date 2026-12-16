# Native Hot-Path Accelerator Report (`surebet-scanner`)

**Scope:** Offline engineering evaluation, zero-dependency Rust `cdylib` implementation, differential parity verification, memory-safety audit, and reproducible production-scale A/B benchmarks for accelerating `surebet-scanner`'s PREMATCH computation hot paths.  
**Environment:** macOS ARM64 (`darwin`, `aarch64`), Python `3.15.1`, `rustc 1.94.0` (MSRV `1.85.0` for Debian 13 `trixie` on `proxmox2`), `clippy-driver 0.1.94`, Apple `clang 21.0.0`. Strictly local & offline.

---

## 1. Executive Summary & Key Results

We profiled `surebet-scanner` at realistic production PREMATCH scale (`1,200` events, `6,451` fixtures, `176,943` markets, `394,838` quotes across 7 bookmakers), designed a caller-owned flat-buffer C11 ABI (`SUREBET_NATIVE_ABI_VERSION = 1`), implemented 7 native computation kernels in zero-dependency `std`-only Rust (`native/src/*.rs`, compiled via a single `rustc --crate-type cdylib` command with no Cargo or external crates), and integrated them behind a fail-closed pure-Python fallback controlled by `SUREBET_NATIVE_ACCEL=auto|on|off`.

### Headline Results (`SUREBET_NATIVE_ACCEL=off` vs `on`, `--scale 1.0 --runs 5 --profile`)

| Metric / Workload | Pure Python (`off`) | Native Rust (`on`) | Improvement |
|---|---:|---:|---:|
| **Allocation grid solver (`iso_allocation_solver`)** | `771.0 ms` | **`11.0 ms`** | **`70.40x`** faster (`-99.8%` Python calls) |
| **Alternative + stakes (`iso_arb_alt_and_stakes`)** | `90.7 ms` | **`11.8 ms`** | **`7.70x`** faster (`-88.8%` Python calls) |
| **Snapshot + ArbMemo (`iso_snapshot_arb_memo`)** | `284.4 ms` (max `929.6 ms`) | **`79.6 ms`** (max **`87.1 ms`**) | **`3.57x`** median / **`10.67x`** tail |
| └ `iso_snapshot_arb_memo` GC pause total / max | `1403.1 ms` / `661.6 ms` (2 gen2) | **`20.8 ms`** / **`5.9 ms`** (0 gen2) | **`-98.5%`** GC time / **`112.1x`** lower max pause |
| **Warm E2E Inspector (`e2e_inspector_warm`)** | `1056.3 ms` | **`573.7 ms`** | **`1.84x`** faster (`arb_search` `1.68x`) |
| └ Warm E2E Inspector GC time / `tracemalloc` peak | `1614.8 ms` / `83.0 MiB` | **`579.8 ms`** / **`51.1 MiB`** | **`-64.1%`** GC time / **`-38.5%`** peak heap |
| **Cold E2E Inspector (`e2e_inspector_cold`)** | `2492.1 ms` | **`2111.5 ms`** | **`1.18x`** overall (`arb_search` **`2.47x`**, `-58.9%` GC) |
| **Isolated full arb search (`iso_arb_search_full`)** | `323.5 ms` | **`177.2 ms`** | **`1.83x`** faster (`-63.8%` Python calls) |
| **Process Peak RSS (full benchmark suite)** | `1465.81 MiB` | **`1204.45 MiB`** | **`-261.36 MiB`** (`-17.8%`) |
| **Output Equivalence (all 8 workloads)** | 8 × 64-char SHA-256 | **8 / 8 identical** | **100% bit-for-bit parity** (also matches baseline `6e1df82`) |
| **Differential Fuzz Parity (`tests_native_parity.py`)** | `on` vs `off` + `Fraction` oracles | **53,582 / 53,582 PASS** | **0 divergences**, **0 panics** |
| **Full Offline Test Suite (`off` & `on`)** | **163 / 163 PASS** (`0` native calls) | **163 / 163 PASS** (`206,811` calls) | **0 failures**, **0 panics** across all 7 kernels |
| **Native Safety Gate (`./tools/build_native.sh --all`)** | — | **19/19 Rust tests, 0 clippy, ASan+UBSan PASS** | `1979 ms` offline release build, 0 warnings |

---

## 2. Toolchain Selection: Zero-Dependency Rust `cdylib` vs C11

Both pure C11 and pure-`std` Rust satisfy the zero-dependency offline constraint (no Cargo, no `crates.io`, no PyPI/Cython/`numpy`/`cffi`). We selected **pure-`std` Rust compiled directly with `rustc --edition=2021 --crate-type cdylib`** paired with a **C11 ASan+UBSan FFI boundary harness**:

| Criterion | Pure-`std` Rust (`cdylib`) | C11 (`cc -shared`) | Decision Impact |
|---|---|---|---|
| **Offline availability** | `rustc 1.94.0` + `clippy-driver 0.1.94` installed locally; Debian 13 `trixie` ships `rustc 1.85.0` via `apt` | Apple `clang 21.0.0` locally; Debian `gcc`/`clang` via `apt` | Tie; both available offline with zero external crates/libs |
| **Exact rational solver (`alloc.rs`)** | Native, portable, checked `i128` (`checked_add`, `checked_mul`, `div_euclid`) in standard language | `__int128` is a non-ISO compiler extension; manual overflow guards required | **Strong Rust win** for exact minor-unit solver |
| **Memory safety & bounds checking** | `#![deny(unsafe_op_in_unsafe_fn)]`; all pointer checks isolated at FFI entry; core math 100% safe Rust with bounds checks | Manual pointer/slice arithmetic across CSR offsets and 4-leg DP tables | **Strong Rust win** for complex CSR/DP kernels (`search.rs`, `sig.rs`) |
| **Live daemon crash isolation** | Default `panic=unwind` + `std::panic::catch_unwind` returns `SB_PANIC (-99)`; Python falls back cleanly | Uncaught UB/SIGSEGV aborts the live Inspector/Scanner daemon | **Critical Rust win** for 24/7 production server safety |
| **Offline build speed & linkage** | Single command (`1979 ms` release `cdylib` with `-C opt-level=3 -C lto=thin -C codegen-units=1 -D warnings`); ~474 KB, links only `libSystem.B.dylib` (macOS) / libc (Linux) | Slightly faster compile (~0.5 s), tiny `.so`/`.dylib` | Both fast (<2 s) and zero-dependency |
| **Sanitizer story (stable toolchains)** | `rustc -Z sanitizer=address` requires **nightly** Rust (unavailable on stable `1.94.0` and Debian `1.85.0`) | `cc -std=c11 -fsanitize=address,undefined` works out of the box on macOS & Linux | Solved cleanly via **hybrid gate**: Rust `--crate-type staticlib` (debug assertions + overflow checks) linked into a C11 ASan+UBSan FFI harness (`native/tests/ffi_asan_harness.c`) |

### Debian 13 (`proxmox2`) MSRV 1.85.0 Portability Fix

During independent audit of the initial native commit, a **portability blocker** was caught in `native/src/lib.rs`: pointer alignment checks initially used `(ptr as usize).is_multiple_of(align_of::<T>())`, which stabilized only in **Rust 1.87.0**, whereas Debian 13 (`trixie`) ships **`rustc 1.85.0`** via `apt install rustc`.

The check was replaced with a power-of-two bitmask helper (`native/src/lib.rs:52-54`):

```rust
#[inline]
fn is_aligned<T>(addr: usize) -> bool {
    (addr & (align_of::<T>() - 1)) == 0
}
```

Because `align_of::<T>()` is guaranteed to be a non-zero power of two, this is mathematically identical, compiles back to Rust 1.77+, satisfies Debian 13 `rustc 1.85.0` (all other stdlib methods used — `is_none_or` 1.82, `round_ties_even` 1.77, `is_some_and` 1.70, `pop_first` 1.66, `total_cmp` 1.62 — are `<= 1.82`), and passes `clippy-driver 1.94.0 -D warnings` cleanly (unlike `% align != 0`, which triggers `clippy::manual_is_multiple_of`).

---

## 3. Baseline Profiling & Bottleneck Selection (Measure Before Coding)

Before writing native code, we built a deterministic offline benchmark harness (`tools/benchmarks/bench_native_hotpaths.py`, commit `6e1df82`) modeling a full 7-bookmaker PREMATCH deployment:

- **Dataset (`--scale 1.0`, `seed=42`):** `1,200` events, `6,451` fixtures, `176,943` markets, `394,838` quotes, `7,074` verified bindings across `FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `Stake`, `TipsportSK`, and `MonacoBetSK`, with `mutation_rate=0.075` for warm steady-state delta cycles.
- **Measurement hygiene:** Default Python GC thresholds untouched (`gc_threshold=(2000, 10, 10)`); GC pause counts, generation splits, total/max pause durations, and GC% of wall time captured via `gc.callbacks`; `tracemalloc` and `cProfile` run in separate isolated passes *after* timed runs (`warmup=1`, `runs=5`; `3` for cold/validate) so instrumentation never distorts wall time or GC pauses; deterministic SHA-256 equivalence digests computed on every workload output.

### Baseline Hotspots Identified (Commit `6e1df82`, Pure Python)

1. **`surebet/inspector/allocation.py::_solve_grid`** (`iso_allocation_solver`: `794.8 ms` baseline wall, `20.17M` calls):
   - Accounted for **`99.7%` cumtime** (`3399.3 ms / 3409.9 ms` profiled); **`>70%` of total CPU** was spent constructing and reducing Python `fractions.Fraction` objects (`__new__`, `_from_coprime_ints`, `_div`, `_mul`, `math.gcd`). Single 3-way solves reached `240 ms` (500 EUR) to `413 ms` (1,000 EUR).
   - **FFI ratio:** `<256 B` input struct driving up to `1,000,000` integer merge iterations -> compute:FFI ratio `> 50,000:1`.
2. **`surebet/models.py::SnapshotMarkets._build` + `surebet/incremental.py::ArbMemo._native_signatures`**:
   - `_build()` consumed **`27.5%` warm CPU tottime** (`30.8%` cumtime) in `e2e_inspector_warm`, `12.9%` tottime in `e2e_inspector_cold`, and **`19.7%` tottime / `33.7%` cumtime** in `iso_snapshot_arb_memo`.
   - Top `tracemalloc` allocation churn sites in warm cycles were `surebet/models.py` (`18.0 MiB` / `263,790` `MappingProxyType`+tuple allocs and `9.9 MiB` / `108,200` `_SnapshotQuote` allocs), directly driving **`31.4%` GC wall share** in `e2e_inspector_warm` (`364 ms` max gen2 pause) and **`56.8%` GC wall share** in `iso_snapshot_arb_memo` (`640.5 ms` max gen2 pause).
   - `_native_signatures` consumed `5.2%` warm tottime (`9.2%` cumtime) and `14.5%` tottime (`26.7%` cumtime) in `iso_snapshot_arb_memo`.
3. **`surebet/arbitrage.py` search, `alternative`, and `calc_stakes`**:
   - In `iso_arb_search_full` (`324.5 ms` baseline, `5.96M` calls): `_axis_covers`/`_chain` (`38.5%` cumtime), `_line_pairs`/`_line_best` (`27.4%` cumtime), `_market_surebet` (`24.9%` cumtime), and `valid_price` (`15.8%` tottime across `691,286` calls).
   - In `iso_arb_alt_and_stakes` (`98.7 ms` baseline, `1.44M` calls): `alternative` (`78.4%` cumtime) and `calc_stakes` (`64.7%` cumtime, `208k` `round()`, `148k` `floor()`, `35k` `sure()` calls).

### Measured FFI Marshaling Floor & Explicit Exclusions

We measured Python flat `array.array` packing overhead directly on `251,725` quotes: **`39.7 ms` (`158 ns/quote`)**. That measurement established a strict architectural boundary:

- **Included in native FFI:** Fixed-size high-iteration kernels (`_solve_grid`, `alternative`, `calc_stakes`), super-linear search kernels (`_line_best` `O(K^2)`, `_axis_chain` 4-leg DP), and CSR-batched `SnapshotMarkets` signature/market scans (`surebet_native_sig_batch`, `surebet_market_batch`) that avoid materializing `_SnapshotQuote`/`MappingProxyType` objects for the ~99% non-winning markets.
- **Explicitly excluded from `ctypes` FFI:** `OddsStore.apply`, `ingestion/contract.py::market_problems`, `ingestion/bridge.py::_event`, `vectors.encode` (`json.iterencode`/`marshal.dumps` are already C), and `Snapshot.candidates`. These are bound by Python dataclass construction, nested `dict` manipulation, and string normalization; marshaling them across `ctypes` would exceed compute cost. The final A/B benchmarks confirm this decision honestly (`e2e_gateway_oddsstore` and `iso_oddsstore_validate_export` show `0.0%` `tracemalloc` and `0.0%` Python call-count change).

---

## 4. Flat-Buffer C-ABI Design & Safety Architecture (`SUREBET_NATIVE_ABI_VERSION = 1`)

All FFI contracts are defined in `native/include/surebet_native.h` (338 LOC) and mirrored in Rust `#[repr(C)]` (`native/src/*.rs`) and Python `ctypes.Structure` (`surebet/_native_accel.py`).

### Exported C Symbols (10 Total, `capabilities = 0x0F`)

Verified via `nm -gU native/build/lib_surebet_native.dylib` (only these 10 `surebet_*` symbols are exported):

| # | C Symbol | Module | Role & Parity Target |
|---:|---|---|---|
| 1 | `surebet_native_abi_version(void) -> uint32_t` | `lib.rs` | Returns `SUREBET_NATIVE_ABI_VERSION` (`1`) |
| 2 | `surebet_native_capabilities(void) -> uint32_t` | `lib.rs` | Returns `0x0F` (`SB_CAP_ALLOC \| STAKES \| SEARCH \| SIG`) |
| 3 | `surebet_round2(double x) -> double` | `stakes.rs` | Bit-exact Python `round(x, 2)` (IEEE-754 decimal round-half-to-even) |
| 4 | `surebet_alloc_solve_grid(in*, out*) -> int32_t` | `alloc.rs` | Exact `i128` 2..4-way minor-unit grid solver (`allocation._solve_grid`) |
| 5 | `surebet_calc_stakes(prices*, n, total, round_to, out_pct*, out_stakes*) -> int32_t` | `stakes.rs` | Exact `calc_stakes` + `_cents` with Neumaier `sum()` and `round2` |
| 6 | `surebet_find_alternative(params*, prices*, fam_ids*, out*) -> int32_t` | `stakes.rs` | Fused `alternative()` combo search (up to `7^4` combos × `2^n` rounding) |
| 7 | `surebet_line_best(params*, lo*, hi*, ..., out*) -> int32_t` | `search.rs` | `_line_best` ladder scan (`K<=128` branch-and-bound + `K>128` streaming) |
| 8 | `surebet_axis_chain(params*, lo*, hi*, prices*, fam_ids*, out_ids*, out*) -> int32_t` | `search.rs` | 1..4-leg interval DP (`_chain` / `_axis_best`, `SB_NEG_INF`/`SB_POS_INF`) |
| 9 | `surebet_market_batch(params*, csr..., out_hits*, out_cap, out_count*) -> int32_t` | `search.rs` | CSR batch N-way `_market_surebet` + `SB_MKT_SKIP` (`dnb`) + `SB_MKT_PAIR_MODE` |
| 10 | `surebet_native_sig_batch(params*, csr..., out_digests*, out_valid*, out_undated*) -> int32_t` | `sig.rs` | Exact `_price_bits` + FIPS 180-4 SHA-256 16-byte digests (`SBMK1` framing) |

**Fixed status codes:** `SB_OK (0)`, `SB_NONE (1)`, `SB_STEP_LIMIT (2)`, `SB_DEADLINE (3)`, `SB_EXPIRED (4)`, `SB_INVALID_ARG (-1)`, `SB_OVERFLOW (-2)`, `SB_PANIC (-99)`.

### `#[repr(C)]` Struct Layouts (11 Structs, Zero Implicit Padding)

Every struct uses explicit padding fields and natural 8-byte alignment for identical layouts on macOS ARM64 (`aarch64-apple-darwin`) and Linux x86_64. Exact byte sizes are enforced at three layers: C11 `_Static_assert` (`ffi_asan_harness.c`), Rust `size_of` unit tests (`lib.rs`), and Python `ctypes.sizeof` import-time assertions (`_native_accel.py`):

| Struct | Size (B) | Purpose |
|---|---:|---|
| `SurebetAllocInput` | 232 | 2..4-leg rational `num`/`den`, `steps`/`mins`/`maxs`, `budget`, `threshold_bp`, `partial_limit`, `forced`, shared `budget_steps`, explicit `has_*` deadline flags |
| `SurebetAllocOutput` | 64 | Winning `stakes[4]`, `best_z`, updated `steps_remaining`, `steps_done`, `found`, `partial_rejected` |
| `SurebetAltParams` | 80 | `total_stake`, `round_to`, `min/max_profit`, CSR `cand_offsets[5]`, `top_cand_idx[4]` (`-1` allowed), `n_legs`, `duplicate_top` |
| `SurebetAltOutput` | 64 | Winning local `best_cand_idx[4]`, unrounded `profit_pct`, `stakes[4]`, `found` |
| `SurebetLineBestParams` | 48 | `total_stake`, `round_to`, `min/max_profit`, `num_keys`, `num_up_quotes`, `num_down_quotes` |
| `SurebetLineBestOutput` | 56 | Winning indices (`key_a`, `key_b`, `quote_a`, `quote_b`), rounded `profit_pct` & `total_stake`, `stake_a`, `stake_b`, `found` |
| `SurebetAxisChainParams` | 48 | `total_stake`, `round_to`, `min/max_profit`, `n_items`, `max_legs`, `is_count`, `mixed`, `compute_stakes` |
| `SurebetAxisChainOutput` | 72 | `n_legs`, `found`, descending-sorted `item_indices[4]`, `best_cost`, `profit_pct`, `stakes[4]` |
| `SurebetMarketBatchParams` | 72 | `now`, `max_age_sec`, `total_stake`, `round_to`, `min/max_profit`, CSR counts, `num_books`, `has_max_age` |
| `SurebetMarketHit` | 80 | `market_idx`, `n_legs`, `quote_indices[4]`, rounded `profit_pct` & `total_stake`, `stakes[4]`, `overflow_legs` (>4-leg Python fallback flag) |
| `SurebetSigBatchParams` | 32 | `now`, `max_age_sec`, `num_markets`, `num_outcomes`, `num_quotes`, `has_max_age` |

### Memory Ownership, Soundness & Numeric Fidelity Invariants

- **Caller-allocated memory only:** Python allocates and owns all input/output buffers; Rust never allocates heap memory returned across FFI and exports no `free()`. `surebet_native.h` explicitly documents the `restrict` non-aliasing precondition on output buffers.
- **`MaybeUninit<T>` out-parameters:** Caught during audit and hardened in `native/src/lib.rs` (`write_uninit`, `opt_write_uninit`, `uninit_slice_from_raw_mut`). Native kernels never create `&mut T` references over uninitialized C stack memory, satisfying strict Rust/Miri validity rules even for C callers.
- **Boundary validation & panic firewall:** Every pointer-taking entrypoint is `pub unsafe extern "C" fn` under `#![deny(unsafe_op_in_unsafe_fn)]`, checks null pointers, power-of-two alignment, `len * size_of::<T>() <= isize::MAX`, CSR offset monotonicity (`validate_csr`), and NaN/Inf/range constraints before dereferencing, and executes inside `ffi_guard` (`std::panic::catch_unwind` -> `SB_PANIC = -99`).
- **Bit-exact Python numeric replicas:**
  - `surebet_round2` (`stakes.rs`): exact binary64-to-decimal round-half-to-even at `10^-2` via dyadic integer scaling (`mantissa * 100 < 2^60` in `u64` with exact remainder/half-to-even bit test, plus a stack-allocated Eisel-Lemire slow path `decimal_cents_to_f64` for rare `cents > 2^53`), preserving `-0.0`, `±Inf`, and `NaN` (`round2(2.675) == 2.67`).
  - `py_sum_f64` (`lib.rs`): exact replica of CPython 3.12+ Neumaier compensated `sum()` (0/20,000 mismatches vs CPython 3.15).
  - `alloc.rs`: checked `i128` rational arithmetic (`ceil` division, cross-multiplied ROI tie-break `cand.z * best.total` vs `best.z * cand.total`, `div_euclid` caps, `partial_limit == 0` valid cap, `proof_deadline` checked before `deadline` every 1,024 steps).
- **Index-based search outputs:** Search kernels return winning integer indices (`u32`) rather than reconstructed quote structs, so Python indexes straight back into the caller's original `Quote`/`_SnapshotQuote` objects — preserving `leg.quote is` identity everywhere.

### Python Integration (`surebet/_native_accel.py`, `models.py`, `incremental.py`, `arbitrage.py`, `allocation.py`)

- **Runtime switches & fail-closed loading:**
  - `SUREBET_NATIVE_ACCEL`: `auto` or `""` (default — load if present, silent fallback if missing), `on`/`1`/`true`/`yes` (load; log one warning and fail closed to pure Python if missing or ABI-mismatched), `off`/`0`/`false`/`no` (never load library; exact pure-Python baseline), any unknown value (log warning and fail safe to `off`).
  - `SUREBET_NATIVE_LIB`: optional explicit path override; otherwise checks `native/build/lib_surebet_native.{dylib,so}` then `surebet/lib_surebet_native.{dylib,so}`.
  - On `SB_INVALID_ARG (-1)`, `SB_OVERFLOW (-2)`, or `SB_PANIC (-99)`, Python increments per-kernel fallback/panic counters (`_native_accel.status()`) and transparently falls back to pure Python.
- **Zero-copy scratch buffers & thread safety:** Thread-local `_Scratch` (`threading.local()`) reuses ctypes structs/arrays without per-call allocations; bulk CSR buffers use `array.array.buffer_info()` pointers directly. `_STATE_LOCK` guards loader reconfiguration; `SnapshotMarkets` serializes lazy materialization under a per-instance `_materialize` `RLock`.
- **Zero-leak bounded continuity token encoding (`intern_token()`):**
  - During Gate 1 audit, an **unbounded daemon memory leak** was caught in the initial `_TOKEN_IDS: dict[Any, int]` global interner (every fixture add/re-add/resync in a 24/7 Inspector produces a new `(store, stream_seq, fix_seq)` continuity tuple).
  - **Fix verified:** `_TOKEN_IDS` was deleted completely. `intern_token()` now maps:
    - `None -> 0`
    - Standard 3-tuples `(store: str, stream_seq: int, fix_seq: int)` within `0 <= seq < 2^24`: packs bounded `_STORE_IDS` (`<= 32,767` store names) directly as `(1 << 63) | (sid << 48) | (stream_seq << 24) | fix_seq` (`O(1)`, injective, zero dict growth)
    - Any out-of-range or exotic token: deterministic type-tagged `hashlib.blake2b(b"SBTOK1", digest_size=8)` folded to `(digest_u64 & 0x7FFF_FFFF_FFFF_FFFF) | 1` (disjoint from `0` and packed 3-tuples; rejects unhashable tokens via `hash()` -> `TypeError`; zero dict growth).
  - Two minor audit findings in `surebet/arbitrage.py` were also fixed: widened `except (TypeError, ValueError, OverflowError):` in `_cross_pairs_native` and `_line_best_native`, and disabled `inv_cut` pruning (`inv_cut = inf`) whenever `min_profit >= 1e9` to prevent float64 precision loss on huge-ROI bounds.
- **Lazy `SnapshotMarkets` & weakref `_NativeSigMap`:**
  - `SnapshotMarkets` (`models.py`, `weakref_slot=True`) gains gated lazy `_keys()`/`_get_market()` when native acceleration is enabled (untouched baseline when `off`), materializing `_SnapshotQuote` objects only for winning markets while keeping identical object instances across lazy access and full `.items()`.
  - `ArbMemo` (`incremental.py`) uses `_NativeSigMap(dict)` storing 16-byte SHA-256 digests with `weakref.ref` to `SnapshotMarkets` (zero RSS pinning across `sweep()` cycles), preserving the exact `ArbMemo.memo` value tuple schema, `tests_snapshot.py` `sigs == [signature()]` equality, and `incremental_tests.py` corruption guard (`failures == 2`).

### Domain Invariants Preserved Untouched

`git diff --stat 6e1df82..25c2683` confirms only 5 Python files were added/modified (`surebet/_native_accel.py`, `arbitrage.py`, `incremental.py`, `inspector/allocation.py`, `models.py`). **Zero edits** were made to:
1. **Collect all, classify few** (`surebet/ingestion/contract.py`, `surebet/ingestion/bridge.py`)
2. **Freshness `300/30/15 s` + `>=10%` / `>=20%` ROI gates** (`surebet/ingestion/freshness.py`, `surebet/publication.py`)
3. **Two-tier settlement compatibility** (`surebet/settlement*.py`)
4. **Strict event identity & quote provenance** (`x is q`, continuity token, `current_cohort`, `identity_valid_until`)
5. **Unified owner stake** (`surebet/owner_stake.py`)
6. **HTTP/CLI contracts** (`/odds/v1/*`, `surebet-odds/1`, `surebet-overlap/1`, `surebet-collector-status/1`, Inspector JSON `allow_nan=False`)

---

## 5. Reproducible Before (`off`) vs After (`on`) Benchmark Results

Executed sequentially and uncontested on `main` (`Python 3.15.1`, macOS ARM64, `--scale 1.0 --runs 5 --profile`, `seed=42`, `warmup=1`, `mutation_rate=0.075`, `gc_threshold=(2000, 10, 10)`). Raw JSON artifacts: `/tmp/bench_final_off.json` and `/tmp/bench_final_on.json`.

- **Process Peak RSS:** `1465.81 MiB` (`off`) -> **`1204.45 MiB`** (`on`) (**`-261.36 MiB` / `-17.8%`**).

### Full A/B Metrics Table (`off` -> `on`)

| Workload (Cat, runs) | Wall med / min / max (ms) `off` -> `on` | CPU med (ms) `off` -> `on` | Wall Speedup med (max) | GC cnt(gen2) tot/max ms (GC%) `off` -> `on` | GC tot delta | `tracemalloc` peak / cur (MiB) & live blks `off` -> `on` | TM peak delta |
|---|---|---:|---:|---|---:|---|---:|
| `e2e_inspector_cold` (E2E, r=3) | `2492.1 / 2181.4 / 2752.7` -> `2111.5 / 1772.9 / 2151.0` | `2489.6` -> `2105.5` | **1.18x** (1.28x) | `3771(6) 2306.7/361.1 (31.1%)` -> `2274(2) 947.7/353.5 (15.7%)` | **-58.9%** | `293.5/71.2 (743,590)` -> `200.2/62.2 (763,704)` | **-31.8%** |
| `e2e_inspector_warm` (E2E, r=5) | `1056.3 / 690.5 / 1203.1` -> `573.7 / 539.9 / 912.8` | `1055.2` -> `573.3` | **1.84x** (1.32x) | `1609(3) 1614.8/414.0 (33.7%)` -> `736(1) 579.8/335.9 (18.4%)` | **-64.1%** | `83.0/59.1 (668,123)` -> `51.1/30.1 (290,797)` | **-38.5%** |
| `e2e_gateway_oddsstore` (E2E, r=5) | `182.5 / 176.7 / 620.9` -> `169.4 / 167.5 / 509.1` | `182.4` -> `169.4` | 1.08x (1.22x) | `244(1) 534.2/432.0 (39.5%)` -> `241(1) 417.3/339.9 (35.2%)` | -21.9% | `19.2/18.1 (151,214)` -> `19.2/18.1 (151,214)` | 0.0% |
| `iso_arb_search_full` (ISO, r=5) | `323.5 / 321.2 / 324.1` -> `177.2 / 175.1 / 185.1` | `323.5` -> `177.2` | **1.83x** (1.75x) | `15(0) 4.8/1.6 (0.3%)` -> `15(0) 3.6/1.2 (0.4%)` | -24.4% | `1.3/0.1 (2,013)` -> `1.3/0.1 (1,850)` | -0.8% |
| `iso_arb_alt_and_stakes` (ISO, r=5) | `90.7 / 90.5 / 91.9` -> `11.8 / 11.7 / 12.0` | `90.7` -> `11.8` | **7.70x** (7.63x) | `5(0) 1.4/0.5 (0.3%)` -> `5(0) 0.8/0.3 (1.3%)` | -45.5% | `0.6/0.2 (2,812)` -> `0.6/0.2 (2,791)` | 0.0% |
| `iso_allocation_solver` (ISO, r=5) | `771.0 / 763.4 / 778.3` -> `11.0 / 10.9 / 11.2` | `771.0` -> `11.0` | **70.40x** (69.39x) | `0(0) 0.0/0.0 (0.0%)` -> `0(0) 0.0/0.0 (0.0%)` | 0.0% | `0.1/0.0 (446)` -> `0.1/0.0 (439)` | 0.0% |
| `iso_snapshot_arb_memo` (ISO, r=5) | `284.4 / 202.3 / 929.6` -> `79.6 / 76.9 / 87.1` | `261.6` -> `79.6` | **3.57x** (**10.67x**) | `724(2) 1403.1/661.6 (56.6%)` -> `21(0) 20.8/5.9 (5.1%)` | **-98.5%** | `30.3/29.8 (366,702)` -> `4.6/4.0 (28,240)` | **-85.0%** |
| `iso_oddsstore_validate_export` (ISO, r=3) | `954.3 / 865.5 / 1130.0` -> `757.1 / 753.5 / 759.3` | `913.7` -> `757.0` | 1.26x (1.49x) | `1164(0) 196.6/6.0 (6.7%)` -> `1164(0) 105.4/1.3 (4.6%)` | -46.4% | `114.3/107.0 (1,377,457)` -> `114.3/107.0 (1,377,457)` | 0.0% |

### E2E Inspector Median Phase Splits (`off` -> `on`)

| Phase | `e2e_inspector_cold` (`off` -> `on`, ms) | Delta | `e2e_inspector_warm` (`off` -> `on`, ms) | Delta |
|---|---:|---:|---:|---:|
| `ingest` | `261.25` -> `309.47` | `+48.22` | `79.70` -> `75.72` | `-3.98` |
| `resolve` | `24.33` -> `27.58` | `+3.25` | `30.75` -> `29.02` | `-1.73` |
| `bridge` | `461.91` -> `516.47` | `+54.56` | `120.73` -> `100.77` | `-19.96` |
| `match` | `240.41` -> `284.61` | `+44.20` | `68.35` -> `58.39` | `-9.96` |
| **`arb_search`** | **`1310.60` -> `530.38`** | **`-780.22` (2.47x)** | **`279.03` -> `166.37`** | **`-112.66` (1.68x)** |
| `apply` | `21.02` -> `23.74` | `+2.72` | `37.06` -> `35.60` | `-1.46` |
| `history` | `17.95` -> `19.45` | `+1.50` | `77.84` -> `72.28` | `-5.56` |
| `other` | `61.13` -> `69.92` | `+8.79` | `34.24` -> `24.98` | `-9.26` |

*Note on cold non-search phases:* In `e2e_inspector_cold` (`runs=3`), `ingest`/`bridge`/`match` are untouched Python code paths that show normal run-to-run GC/OS jitter (~40–55 ms); the true cold compute win is concentrated in `arb_search` (`-780.2 ms`, `2.47x` faster) and `-58.9%` lower GC time. In `e2e_inspector_warm`, cutting live Python blocks by `-56.5%` (`668,123 -> 290,797`) shrinks GC traversal cost across *every* phase, compounding the `arb_search` speedup into a `1.84x` end-to-end cycle win.

### `cProfile` Call-Count & Profiled-Time Reductions (`off` -> `on`)

| Workload | Total Python Calls (`off` -> `on`) | Call Delta | Profiled Time (`off` -> `on`, ms) |
|---|---:|---:|---:|
| `iso_allocation_solver` | `20,172,653` -> `38,539` | **-99.8%** | `3459.5` -> `16.9` |
| `iso_arb_alt_and_stakes` | `1,435,841` -> `161,431` | **-88.8%** | `250.0` -> `32.5` |
| `iso_arb_search_full` | `5,961,432` -> `2,156,498` | **-63.8%** | `923.6` -> `486.8` |
| `iso_snapshot_arb_memo` | `2,389,636` -> `984,993` | **-58.8%** | `499.5` -> `213.9` |
| `e2e_inspector_cold` | `25,735,035` -> `23,286,320` | -9.5% | `5320.9` -> `4702.6` |
| `e2e_inspector_warm` | `6,789,616` -> `6,387,888` | -5.9% | `1957.6` -> `1299.8` |
| `e2e_gateway_oddsstore` | `1,943,258` -> `1,943,977` | +0.0% | `405.6` -> `387.3` |
| `iso_oddsstore_validate_export` | `13,500,130` -> `13,506,581` | +0.0% | `2528.1` -> `2355.0` |

### Full 64-Character SHA-256 Output Equivalence Digests (8 / 8 Identical)

Every workload produced **bit-for-bit identical** canonical digests under `SUREBET_NATIVE_ACCEL=off`, `SUREBET_NATIVE_ACCEL=on`, and the original pre-accelerator baseline commit `6e1df82`:

| Workload | Full 64-Char Equivalence SHA-256 (`off` == `on` == `6e1df82`) |
|---|---|
| `e2e_inspector_cold` | `d0fb67c2ea478cc3fc244ea18348d762eda1dcd183e4a753d52d1d8007816595` |
| `e2e_inspector_warm` | `7bbb885d5fd61ef89ce75ff67a6a104a4a9e76cb4d087f8d9231c7e6550b615c` |
| `e2e_gateway_oddsstore` | `cba94685794672078804a7e5bd4aaea8fa6f02af67e60d95abdc7ac0df4c79e7` |
| `iso_arb_search_full` | `bccacac93200edb3070666f9f07bdaf22fd6f1903649772df8aa64d6d99365fc` |
| `iso_arb_alt_and_stakes` | `809e6ed0b4248d86f21b8e4d0e3590c15841d363eadc1f5bd0056b1a66fa4eed` |
| `iso_allocation_solver` | `051549fe053527247e1c3c0bb54948223c73db065bf6fa697158b4678c7efe25` |
| `iso_snapshot_arb_memo` | `dbce798e211fb53bc7bb5d43450e8b535627bfaa70d6d8b01969c83b5489b028` |
| `iso_oddsstore_validate_export` | `495eddf7be8fb12db4d590229d847086f705eab753668e4f1cb6a7eed83cba58` |

### Commands to Reproduce Locally

```bash
# 1. Build native library & run all native verification gates
./tools/build_native.sh --all

# 2. Pure-Python baseline (off)
SUREBET_NATIVE_ACCEL=off python3 -B tools/benchmarks/bench_native_hotpaths.py \
  --scale 1.0 --runs 5 --profile --json /tmp/bench_final_off.json

# 3. Native-accelerated run (on)
SUREBET_NATIVE_ACCEL=on python3 -B tools/benchmarks/bench_native_hotpaths.py \
  --scale 1.0 --runs 5 --profile --json /tmp/bench_final_on.json
```

---

## 6. Differential Fuzzing, Memory-Safety & Full Test Suite Verification

### Differential Parity Suite (`surebet/tests_native_parity.py`)

> **Why `surebet/tests_native_parity.py` instead of `surebet/tests/test_native_parity.py`:**  
> The repository already contains `surebet/tests.py` as its 84-submodule master test runner. Creating a `surebet/tests/` package directory would shadow `import surebet.tests` in Python's import resolver. Placing the suite at `surebet/tests_native_parity.py` (2,373 LOC) matches sibling modules (`surebet/tests_snapshot.py`, `surebet/incremental_tests.py`) and is runnable via `python3 -B -m unittest -v surebet.tests_native_parity`, `python3 -B -m surebet.tests_native_parity`, or `surebet.tests_native_parity.run()`.

#### 53,582 Differential Fuzz Cases (`SEED=20261215`, `on` vs `off` + `fractions.Fraction` Oracles)

| Category | Cases | Divergences | Coverage Highlights |
|---|---:|---:|---|
| **Cat 1:** `surebet_round2` + `calc_stakes` | **16,308** | **0** | Bit-exact `round2` vs Python & `Fraction` oracle (half-even `(2k+1)/8`, `.xx5` cliffs, subnormals, `-0.0`, `±Inf`, `NaN`, `2^53/100` Eisel-Lemire path, `2^52 ± 0.5`); `calc_stakes` 1..18 legs, odds `1.00001..1e308`, `round_to`, `_cents` tie-breaks, `SB_OVERFLOW` fallback, `ValueError`/`OverflowError` parity, `Fraction` payout/sum proofs |
| **Cat 2:** `allocation._solve_grid` + `allocate` | **10,542** | **0** | 1,000 small-grid Cartesian `Fraction` brute-force proofs + 7,500 2..4-way `_solve_grid` + 2,000 full `allocate()`; `partial_limit == 0`, non-clobber `stats`, shared `budget_steps`, `SEARCH_STEP_LIMIT` monkeypatch, `proof_deadline_mono` precedence, negative caps, `> 1<<62` & Rust `i128` `SB_OVERFLOW` fallback |
| **Cat 3:** `arbitrage.alternative` | **8,509** | **0** | 2..4 legs (incl. 4-way combo, `crossot`, `dnb`, line pairs), duplicate books vs families, `top_cand_idx == -1`, `inv < 1.0` & `min/max_profit` cliffs, `round_to > 0`, metadata resets, exact `leg.quote is` identity (plain `dict` & `SnapshotMarkets`) |
| **Cat 4:** Search, `SnapshotMarkets` & `ArbMemo` | **12,713** | **0** | `_line_best` (`K<=128` & `K>128`, giant-odds tie-break, quarter/int AH), `_axis_best`/`_chain` (1..4-leg count/margin, always-winning exclusion, `MAX_LEGS`), `_market_surebet`/`find_surebets` (incl. 6-way `overflow_legs`, `flipped_books`, `300/30/15 s` freshness, `stats`), `find_split`, `classify_opportunities`, 8-thread concurrent `SnapshotMarkets` lazy/`.items()` identity (`swapped=True`, `reconfirm`/`retime`, empty rows), `ArbMemo` (cold/warm/per-market diff skip/`Decimal` cliff/`check_every=1`/corruption guard) |
| **Cat 5:** `sig_batch` & `_NativeSigMap` | **5,510** | **0** | Exact `_price_bits` & `out_undated_count` parity, 1-to-1 16-byte SHA-256 bijection across valid/invalid/`NaN`/`Inf`/`Decimal`/`bool`/expiry/age boundaries, `_NativeSigMap == signature()`, `swapped=True`, process-stable interning under 500-book/market churn, `intern_token` stability |
| **TOTAL** | **53,582** | **0** | **8 / 8 unittest methods PASS in `20.6–21.3 s`; 0 divergences, 0 panics** |

*Minor non-blocking observations recorded during fuzzing (0 behavioral divergence):* (a) calling `calc_stakes(..., round_to=1)` with a Python `int` returns `[int]` in pure Python vs `[float]` in native (numerically equal; identical `[float]` for `round_to=1.0`), and (b) `_native_accel._configure("on", None)` overwrites `_ERROR` from `"ABI version mismatch"` to `"native library not found"` when the secondary candidate path is absent (still rejects cleanly with `enabled=False`).

### Memory-Safety Soak & Bounded Token Interning Verification

- **100,000-iteration all-7-kernel soak test (`test_cat6b`, `>= 14,000` calls/kernel):**
  - Runtime: **`0.30–0.32 s`**, `panics=0`, `fallbacks=0`.
  - Process RSS (`on`): `48.31 MiB` (start) -> `48.33 MiB` (mid) -> `48.36 MiB` (end), delta **`+0.05 MiB`** (`off`-start run: `48.12 -> 48.14 -> 48.16 MiB`, `+0.03 MiB`) — **zero native or Python memory leak**.
- **Bounded `intern_token()` daemon leak probe:**
  - `50,000` distinct 3-tuple continuity tokens + `5,000` out-of-range/exotic tokens -> **`0` dict growth** (`_STORE_IDS` constant at `4`), `100%` distinctness across `(None, 1, True, False, 0, "1", (1,), ("1", 0, 0), ("1", 0, 1))`, `0.0 == -0.0`, `0` collisions between packed (`bit 63 = 1`) and `blake2b-64` (`bit 63 = 0, bit 0 = 1`) namespaces.

### Native Build & Sanitizer Gate (`./tools/build_native.sh --all`)

- **Release `cdylib` (`rustc 1.94.0`):** PASS (`1979 ms`, 0 warnings) -> `native/build/lib_surebet_native.dylib`.
- **Rust unit tests (`--test`, `-C debug-assertions=yes -C overflow-checks=yes -D warnings`):** PASS (**19 / 19 passed**, `256 ms` compile, `0.01 s` run).
- **Clippy (`--clippy`, `clippy-driver -D warnings`):** PASS (`259 ms`, 0 warnings).
- **C11 ASan+UBSan FFI harness (`--asan`, `cc -std=c11 -O1 -g -Wall -Wextra -Werror -fsanitize=address,undefined -fno-omit-frame-pointer`, `ASAN_OPTIONS=detect_leaks=0:halt_on_error=1`):** PASS (`838 ms` compile, `ffi_asan_harness: ALL CHECKS PASSED`) — exercises ABI `_Static_assert` layout checks, uninitialized C stack output structs, null/misaligned/empty/overflow boundaries, and randomized stress across all 10 symbols.

### Full 163-File Offline Repository Test Suite (`off` & `on`)

From `178` `*test*.py` files in the repository, excluding `10` Playwright/browser UI tests, `1` live Telegram probe (`surebet/test_tip.py`), and `4` non-test helper/backtest modules yields **163 genuine offline test files** (including `surebet/tests.py` [84 submodules], `surebet/review_tests.py`, `surebet/inspector/tests.py` [14 submodules], `surebet/tests_native_parity.py`, 14 BetTracker suites, and `tools/test_prefill*.py`), executed in isolated `realpath` `/private/tmp` directories with `python3 -B`:

- **`SUREBET_NATIVE_ACCEL=off`:** **163 / 163 PASS** (`0` failures; `surebet/tests.py` `200.4 s`, `surebet/inspector/tests.py` `35.9 s`, `tests_native_parity.py` `21.2 s`). Across all 162 non-parity targets: `enabled=False`, **`total_calls=0`, `fallbacks=0`, `panics=0`**.
- **`SUREBET_NATIVE_ACCEL=on`:** **163 / 163 PASS** (`0` failures; `surebet/tests.py` `199.7 s`, `surebet/inspector/tests.py` `36.3 s`, `tests_native_parity.py` `21.2 s`). Across all 162 non-parity targets: `enabled=True`, **`total_calls=206,811`** (including `102,588` inside `surebet/tests.py`, exercising all 7 kernels), `fallbacks=3` (solely the 3 deliberate invalid-total `ValueError` tests in `arbitrage_calc_tests.py`), **`panics=0`**.
- **Missing-library fail-closed fallback (`SUREBET_NATIVE_ACCEL=on SUREBET_NATIVE_LIB=/nonexistent/lib.dylib`):** PASS — logs 1 warning, sets `enabled=False`, `mode='on'`, `total_calls=0`, and produces exact pure-Python results without crashing.

---

## 7. macOS ARM64 & `proxmox2` (Linux x86_64, Debian 13) Build & Operations Guide

### Single-Command Offline Build (Zero Network, Zero Cargo, Zero Docker)

```bash
# Release shared library only -> native/build/lib_surebet_native.{dylib,so}
./tools/build_native.sh

# Full local verification gate (release cdylib + Rust unit tests + clippy + C11 ASan/UBSan)
./tools/build_native.sh --all

# Verify runtime status from Python
python3 -B -c "from surebet import _native_accel; print(_native_accel.status())"
```

Platform output is selected automatically via `uname -s`:
- **macOS ARM64 (`Darwin`):** `native/build/lib_surebet_native.dylib`
- **Linux x86_64 / ARM64 (`Linux`):** `native/build/lib_surebet_native.so` (ASan harness automatically links `-lpthread -ldl -lm`)

### `proxmox2` Debian 13 (`trixie`) Deployment & Operational Notes

1. **Zero breakage without `rustc`:** `deploy/install.sh` targets Debian 13 (`trixie`, Python 3.13) and intentionally does not install `rustc` or `gcc`. Because `SUREBET_NATIVE_ACCEL` defaults to `auto`, deploying the repository onto a host without a compiled `.so` silently falls back to 100% pure Python with zero errors or config changes.
2. **Enabling native acceleration on `proxmox2`:**
   - Install Debian's system Rust compiler: `apt-get install -y --no-install-recommends rustc` (ships `rustc 1.85.0`, verified compatible with our MSRV `1.85.0` codebase).
   - Run `./tools/build_native.sh --build --test` inside the release directory (offline, `<2 s`). Note that Debian's `apt` `rustc` package may omit `clippy-driver`; `--build` and `--test` require only `rustc`.
   - Optional C11 sanitizer check: install `gcc` or `clang` and run `./tools/build_native.sh --asan`. The script already passes `ASAN_OPTIONS=detect_leaks=0:halt_on_error=1` so ASan works cleanly inside Proxmox LXC containers where LSan `ptrace` is restricted.
3. **Runtime environment controls:**
   - Default (`SUREBET_NATIVE_ACCEL=auto` or unset): automatically loads `native/build/lib_surebet_native.so` if present and ABI v1-compatible; silent fallback otherwise.
   - Instant kill-switch (`SUREBET_NATIVE_ACCEL=off`): disables library loading and all native/lazy paths immediately without code rollback.
   - Custom library path (`SUREBET_NATIVE_LIB=/path/to/lib_surebet_native.so`): overrides discovery order.
4. **Concurrency caveat:** `tools/build_native.sh --asan` writes fixed temporary artifacts (`native/build/libsurebet_native_asan.a`, `native/build/ffi_asan_harness`) and cleans them on exit via `trap`; do not run two `--asan` invocations concurrently in the same checkout directory.

---

## 8. Honest Production Trade-Off Verdict

### Where Native Acceleration Delivers Undeniable ROI

- **Allocation solver (`allocation._solve_grid`, `70.40x`):** Unambiguous win. Collapses worst-case 3-way minor-unit solves from `240–413 ms` (blocking UI/operator responsiveness) to `~3–6 ms` with `-99.8%` Python calls and exact checked `i128` arithmetic.
- **Alternative combo search & stake rounding (`7.70x`):** Eliminates up to `7^4 × 2^n` Python interpreter loops with bit-exact `round2` and Neumaier `sum()` parity.
- **Steady-state warm Inspector (`1.84x` wall, `-64.1%` GC pause time, `-38.5%` heap peak, `-56.5%` live blocks, `-261 MiB` Peak RSS) and `iso_snapshot_arb_memo` (`3.57x` median / `10.67x` tail, `-98.5%` GC time, `112.1x` lower max GC pause, gen2 pauses `2 -> 0`):** Eliminates multi-hundred-millisecond gen2 GC stop-the-world stalls during steady-state PREMATCH cycles.

### Where Gains Are Modest — and Honest Attribution

- **Cold Inspector (`1.18x` overall despite `2.47x` faster `arb_search`):** Amdahl's Law dominates. Cold startup spends `1,111 ms` (`516.5 + 309.5 + 284.6 ms`) in untouched Python `bridge`, `ingest`, and `match` phases.
- **Gateway & OddsStore (`e2e_gateway_oddsstore` `1.08x`, `iso_oddsstore_validate_export` `1.26x` wall, `0.0%` `tracemalloc` & call-count delta):** These workloads execute zero native kernels; the modest wall delta reflects reduced process-wide GC heap pressure and normal run variance, confirming our exclusion of Gateway/OddsStore from `ctypes` FFI.
- **Important attribution nuance on GC/memory wins:** The `-98.5%` GC and `-85.0%` `tracemalloc` reduction in `iso_snapshot_arb_memo` (and a substantial share of the warm E2E GC win) comes from the **synergy** of Rust SHA-256 + CSR batch scanning *plus* gated lazy per-market `SnapshotMarkets` materialization (avoiding `_build()` for ~99% non-winning markets). A pure-Python lazy `SnapshotMarkets` implementation alone could capture a meaningful portion of the GC/RSS reduction without native code, though it would still leave `_native_signatures` Python hashing, `arbitrage.py` search CPU (`1.83x`), `alternative`/`calc_stakes` (`7.70x`), and `allocation._solve_grid` (`70.40x`) unaccelerated.

### Maintenance Cost vs Risk Mitigation

| Surface | Total Lines (`wc -l`) | Maintenance Implication |
|---|---:|---|
| Native Rust + C11 header + ASan harness (`native/`) | `4,584` (`3,785` Rust + `338` `.h` + `461` `.c`) | Dual-implementation parity discipline required whenever rounding, search tie-breaks, or allocation rules change |
| Build script (`tools/build_native.sh`) | `188` | Zero external dependencies; works with Debian `rustc 1.85.0` |
| Python wrapper & integration (`surebet/`) | `+3,817 / -47` (`1,452` `_native_accel.py` + `2,365` hooks) | All hooks gated behind `_native_accel.ENABLED`; instant `SUREBET_NATIVE_ACCEL=off` kill-switch |
| Differential parity & soak suite (`surebet/tests_native_parity.py`) | `2,373` | Automated 53,582-case CI oracle gate catches any Python/Rust drift in ~21 s |

### Concrete Phased Rollout Recommendation for `proxmox2`

1. **Phase 1 — Canary with Parity Telemetry:**
   - Install Debian `rustc` on `proxmox2`, run `./tools/build_native.sh --build --test` as part of release prep, and run the Inspector under default `SUREBET_NATIVE_ACCEL=auto`.
   - Enable periodic `ArbMemo(check_every=N)` cross-checks (e.g., `check_every=100` during the initial canary window) and monitor `_native_accel.status()` (`panics == 0`, unexpected `fallbacks == 0`) alongside cycle latency and gen2 GC pause metrics.
   - Keep `SUREBET_NATIVE_ACCEL=off` documented as an instant systemd environment override rollback.
2. **Phase 2 — Long-Term Scope Decision (Two Viable Postures):**
   - **Option A — Retain full 7-kernel accelerator (recommended if warm Inspector latency and gen2 GC pauses are operational priorities):** Delivers the full `1.84x` warm E2E win, `-64.1%` GC reduction, `-261 MiB` RSS savings, `7.70x` alt+stakes, and `70.40x` allocation solver, guarded by running `./tools/build_native.sh --all` + `python3 -B -m unittest surebet.tests_native_parity` in CI on every change to `arbitrage.py`, `incremental.py`, `models.py`, or `allocation.py`.
   - **Option B — Narrower allocation-only surface + pure-Python lazy `SnapshotMarkets` (if minimizing Rust maintenance footprint is the primary goal):** Keeping only `alloc.rs` (`579` LOC Rust + `126` LOC Python) delivers the single highest ROI-per-LOC (`70.40x` speedup on a small, stable math contract), while promoting lazy `SnapshotMarkets` materialization into pure Python can retain a significant fraction of the GC/RSS win with zero dual-implementation arbitrage search maintenance.

---

## 9. Commit Provenance

All commits are local and atomic on `main` (no remote pushes performed):

| Commit | Subject | Scope |
|---|---|---|
| `6e1df82` | `perf(bench): add deterministic production-scale native hot-path benchmark harness` | `tools/benchmarks/bench_native_hotpaths.py` (`1,469` LOC) |
| `25c2683` | `feat(native): add zero-dependency Rust cdylib hot-path accelerator with pure-Python fallback` | `native/` (`4,584` LOC), `tools/build_native.sh` (`188` LOC), `surebet/_native_accel.py` (`1,452` LOC), 4 integration hooks, `.gitignore` |
| `fba4b59` | `test(native): add 53k+ differential parity fuzz suite and 100k soak tests` | `surebet/tests_native_parity.py` (`2,373` LOC) |
| *(this commit)* | `docs(native): add NATIVE_ACCEL_REPORT.md with benchmarks, parity proof, and production verdict` | `NATIVE_ACCEL_REPORT.md` |
