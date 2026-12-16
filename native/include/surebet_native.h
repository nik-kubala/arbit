/*
 * surebet_native.h — C11 FFI ABI for the zero-dependency Rust hot-path accelerator.
 *
 * Ownership & Safety Contract:
 *   - Caller owns ALL input and output memory buffers. The native library never
 *     returns heap-allocated pointers across FFI and exports no free() function.
 *   - Non-aliasing precondition: output buffers MUST NOT overlap any input buffer
 *     or any other output buffer (equivalent to C11 `restrict` on output params).
 *   - Output buffers need not be pre-initialized by the caller; native kernels
 *     write initialized values directly without reading prior output contents.
 *   - Every pointer-taking function validates null pointers, alignment, lengths,
 *     CSR monotonicity, and non-NaN numeric arguments before dereferencing.
 *   - Every extern "C" entrypoint is wrapped in a panic firewall (panic=unwind +
 *     catch_unwind) and returns SB_PANIC (-99) instead of unwinding across FFI.
 *   - On SB_OVERFLOW (-2) or SB_PANIC (-99), Python callers MUST transparently
 *     fall back to the pure-Python reference implementation.
 *   - All structs have explicit padding, natural 8-byte alignment, and identical
 *     layouts on macOS ARM64 (aarch64-apple-darwin) and Linux x86_64.
 */

#ifndef SUREBET_NATIVE_H
#define SUREBET_NATIVE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ========================================================================= */
/* ABI Version, Capabilities, and Fixed Status Codes                         */
/* ========================================================================= */

#define SUREBET_NATIVE_ABI_VERSION 1u

/* Capability bitmask returned by surebet_native_capabilities(). */
#define SB_CAP_ALLOC   (1u << 0)
#define SB_CAP_STAKES  (1u << 1)
#define SB_CAP_SEARCH  (1u << 2)
#define SB_CAP_SIG     (1u << 3)

/* Fixed status codes returned by all status-returning entrypoints. */
#define SB_OK           0   /* Success (winner / solution found or batch completed) */
#define SB_NONE         1   /* Valid call, no feasible solution / winner found */
#define SB_STEP_LIMIT   2   /* Allocation step budget exhausted */
#define SB_DEADLINE     3   /* Allocation search wall-time deadline exceeded */
#define SB_EXPIRED      4   /* Allocation proof deadline exceeded */
#define SB_INVALID_ARG -1   /* Invalid argument (null ptr, bad length/alignment, NaN/Inf, range) */
#define SB_OVERFLOW    -2   /* Arithmetic overflow risk or output buffer capacity exceeded */
#define SB_PANIC      -99   /* Caught Rust panic across FFI boundary */

/* Market flags for surebet_market_batch(). */
#define SB_MKT_SKIP      (1u << 0) /* Skip market (e.g., dnb self-pair or unsupported market) */
#define SB_MKT_PAIR_MODE (1u << 1) /* 2-way _top_families + _pair exact mode (requires n_legs == 2, else SB_INVALID_ARG) */

/* Interval infinity sentinels for surebet_axis_chain(). */
#define SB_NEG_INF INT32_MIN
#define SB_POS_INF INT32_MAX

/* Digest size in bytes per market for surebet_native_sig_batch() (SHA-256 prefix). */
#define SB_SIG_DIGEST_BYTES 16u

/* ========================================================================= */
/* Version, Capabilities, and Exact Rounding                                 */
/* ========================================================================= */

uint32_t surebet_native_abi_version(void);
uint32_t surebet_native_capabilities(void);

/* Returns a static NUL-terminated 64-char lowercase hex SHA-256 fingerprint
 * computed over sorted native/include/surebet_native.h and native/src Rust sources
 * (or "" if compiled without SUREBET_NATIVE_SOURCE_SHA256). Caller must not free. */
const char *surebet_source_fingerprint(void);

/* 100% bit-exact replica of Python round(x, 2) (IEEE-754 decimal round-half-to-even). */
double surebet_round2(double x);

/* ========================================================================= */
/* Kernel 1: Exact Minor-Unit Allocation Grid Solver                         */
/* Replica of surebet/inspector/allocation.py::_solve_grid                   */
/* ========================================================================= */

typedef struct {
    uint32_t n;                     /* Number of legs: 2..=4 */
    uint8_t  has_partial_limit;     /* 0 = None (unlimited), 1 = enforce partial_limit (0 is valid!) */
    uint8_t  has_forced;            /* 0 = None, 1 = enforce forced[0..n] permutation */
    uint8_t  has_proof_deadline;    /* 0 = None, 1 = check proof_remaining_ns (before deadline) every 1024 steps */
    uint8_t  has_deadline;          /* 0 = None, 1 = check deadline_remaining_ns every 1024 steps */
    int64_t  num[4];                /* Exact positive rational numerators */
    int64_t  den[4];                /* Exact positive rational denominators */
    int64_t  steps[4];              /* Positive minor-unit grid steps */
    int64_t  mins[4];               /* Non-negative aligned leg minimums */
    int64_t  maxs[4];               /* Aligned leg maximums */
    int64_t  budget;                /* Non-negative total minor-unit budget */
    int64_t  threshold_bp;          /* Required ROI threshold in basis points (10000*z >= threshold_bp*total) */
    int64_t  partial_limit;         /* Max partial loss minor units (valid even when 0 if has_partial_limit=1) */
    int32_t  forced[4];             /* Permutation of 0..n when has_forced != 0 */
    int64_t  budget_steps;          /* Shared remaining step budget before this grid call */
    int64_t  deadline_remaining_ns; /* Remaining ns until search deadline (checked every 1024 steps) */
    int64_t  proof_remaining_ns;    /* Remaining ns until proof deadline (checked before search deadline) */
} SurebetAllocInput;

typedef struct {
    int64_t  stakes[4];             /* Winning stakes_minor[0..n] (0 for i >= n) */
    int64_t  best_z;                /* Guaranteed worst-case profit in minor units */
    int64_t  steps_remaining;       /* Updated shared step budget after this call */
    int64_t  steps_done;            /* Number of merged stream items popped during this call */
    uint8_t  found;                 /* 1 if feasible solution found (SB_OK), else 0 */
    uint8_t  partial_rejected;      /* 1 if at least one candidate was rejected by partial_limit */
    uint8_t  _pad[6];
} SurebetAllocOutput;

int32_t surebet_alloc_solve_grid(
    const SurebetAllocInput *in_params,
    SurebetAllocOutput      *out
);

/* ========================================================================= */
/* Kernel 2: Exact calc_stakes + Fused alternative() Combo Search            */
/* Replica of surebet/arbitrage.py::calc_stakes, _cents, alternative         */
/* ========================================================================= */

int32_t surebet_calc_stakes(
    const double *prices,           /* length n; all finite > 1.0 */
    uint32_t      n,                /* >= 1 */
    double        total_stake,      /* finite > 0, round(total_stake,2) >= round(n*0.01,2) */
    double        round_to,         /* finite >= 0 */
    double       *out_profit_pct,   /* non-NULL; receives exact unrounded profit_pct */
    double       *out_stakes        /* non-NULL; caller buffer of length >= n */
);

typedef struct {
    double   total_stake;           /* finite >= 0.04 */
    double   round_to;              /* finite >= 0.0 */
    double   min_profit;            /* non-NaN (-inf allowed) */
    double   max_profit;            /* non-NaN (+inf allowed) */
    uint32_t cand_offsets[5];       /* CSR offsets: leg l has [cand_offsets[l] .. cand_offsets[l+1]) */
    int32_t  top_cand_idx[4];       /* Local candidate index matching top_sig for leg l, or -1 if absent */
    uint32_t n_legs;                /* 2..=4 */
    uint8_t  duplicate_top;         /* 1 = all legs must have distinct families; 0 = >=2 families */
    uint8_t  _pad[7];
} SurebetAltParams;

typedef struct {
    uint32_t best_cand_idx[4];      /* Local candidate index within leg l */
    double   profit_pct;            /* Exact unrounded profit_pct from calc_stakes */
    double   stakes[4];             /* Winning rounded stakes[0..n_legs] */
    uint8_t  found;                 /* 1 if positive alternative found (SB_OK), else 0 (SB_NONE) */
    uint8_t  _pad[7];
} SurebetAltOutput;

int32_t surebet_find_alternative(
    const SurebetAltParams *params,
    const double           *cand_prices,     /* length >= cand_offsets[n_legs] */
    const uint32_t         *cand_family_ids, /* length >= cand_offsets[n_legs] */
    SurebetAltOutput       *out
);

/* ========================================================================= */
/* Kernel 3: Arbitrage Search Kernels                                        */
/* Replicas of surebet/arbitrage.py::_line_best, _chain/_axis_best,          */
/*             _market_surebet                                               */
/* ========================================================================= */

typedef struct {
    double   total_stake;
    double   round_to;
    double   min_profit;
    double   max_profit;
    uint32_t num_keys;              /* K >= 0 (if < 2 returns SB_NONE) */
    uint32_t num_up_quotes;         /* Total length of up_prices / up_family_ids / up_eligible */
    uint32_t num_down_quotes;       /* Total length of down_prices / down_family_ids / down_eligible */
    uint32_t _pad;
} SurebetLineBestParams;

typedef struct {
    uint32_t key_a;                 /* Winning index in 0..K for `up` side (over/home) */
    uint32_t key_b;                 /* Winning index in 0..K for `down` side (under/away) */
    uint32_t quote_a;               /* Local index within up[key_a] */
    uint32_t quote_b;               /* Local index within down[key_b] */
    double   profit_pct;            /* round(profit, 2) matching Surebet.profit_pct */
    double   total_stake;           /* round(stake_a + stake_b, 2) matching Surebet.total_stake */
    double   stake_a;
    double   stake_b;
    uint8_t  found;                 /* 1 if winner found (SB_OK), else 0 (SB_NONE) */
    uint8_t  _pad[7];
} SurebetLineBestOutput;

/*
 * Exact replica of surebet/arbitrage.py::_line_best:
 *   - If top_up / top_down are non-NULL, uses caller-provided raw max valid prices per key;
 *     if NULL, computes them from all valid prices in up_prices / down_prices.
 *   - If up_eligible / down_eligible are non-NULL, only quotes with eligible[q] != 0
 *     participate in _pair (matching filt(k)); if NULL, all valid quotes participate.
 */
int32_t surebet_line_best(
    const SurebetLineBestParams *params,
    const int32_t               *lo,              /* len num_keys */
    const int32_t               *hi,              /* len num_keys */
    const double                *top_up,          /* nullable; len num_keys */
    const double                *top_down,        /* nullable; len num_keys */
    const uint32_t              *up_offsets,      /* len num_keys + 1 */
    const double                *up_prices,       /* len num_up_quotes */
    const uint32_t              *up_family_ids,   /* len num_up_quotes */
    const uint8_t               *up_eligible,     /* nullable; len num_up_quotes */
    const uint32_t              *down_offsets,    /* len num_keys + 1 */
    const double                *down_prices,     /* len num_down_quotes */
    const uint32_t              *down_family_ids, /* len num_down_quotes */
    const uint8_t               *down_eligible,   /* nullable; len num_down_quotes */
    SurebetLineBestOutput       *out
);

typedef struct {
    double   total_stake;           /* Used only when compute_stakes != 0 */
    double   round_to;              /* Used only when compute_stakes != 0 */
    double   min_profit;            /* Used only when compute_stakes != 0 */
    double   max_profit;            /* Used only when compute_stakes != 0 */
    uint32_t n_items;               /* Number of candidate interval items */
    uint32_t max_legs;              /* 1..=4 (Python MAX_LEGS = 4) */
    uint8_t  is_count;              /* 1 = count axis (start=-1), 0 = margin axis (start=-inf) */
    uint8_t  mixed;                 /* 1 = require >= 2 distinct families, 0 = ceiling pass */
    uint8_t  compute_stakes;        /* 0 = DP chain only, 1 = also run _quick_profit + calc_stakes + band check */
    uint8_t  _pad[5];
} SurebetAxisChainParams;

typedef struct {
    uint32_t n_legs;                /* Number of legs in winning chain (1..=4), 0 if not found */
    uint8_t  found;                 /* 1 if chain found (SB_OK), else 0 (SB_NONE) */
    uint8_t  _pad[3];
    uint32_t item_indices[4];       /* Input item indices sorted by (lo, hi) DESC */
    double   best_cost;             /* Exact sum(1 / price) in DP accumulation order */
    double   profit_pct;            /* If compute_stakes=1: exact profit_pct; else _quick_profit(sorted_prices) */
    double   stakes[4];             /* If compute_stakes=1: rounded stakes[0..n_legs] */
} SurebetAxisChainOutput;

int32_t surebet_axis_chain(
    const SurebetAxisChainParams *params,
    const int32_t                *lo,          /* len n_items; SB_NEG_INF for -inf */
    const int32_t                *hi,          /* len n_items; SB_POS_INF for +inf */
    const double                 *prices,      /* len n_items; finite > 1.0 */
    const uint32_t               *family_ids,  /* len n_items */
    const uint32_t               *outcome_ids, /* len n_items */
    SurebetAxisChainOutput       *out
);

typedef struct {
    double   now;
    double   max_age_sec;           /* Checked iff has_max_age != 0 && max_age_sec != 0.0 */
    double   total_stake;
    double   round_to;
    double   min_profit;
    double   max_profit;
    uint32_t num_markets;
    uint32_t num_outcomes;
    uint32_t num_quotes;
    uint32_t num_books;             /* Length of book_allowed[] when non-NULL */
    uint8_t  has_max_age;           /* 0 = None, 1 = max_age_sec supplied */
    uint8_t  _pad[7];
} SurebetMarketBatchParams;

typedef struct {
    uint32_t market_idx;            /* Index in 0..num_markets */
    uint32_t n_legs;                /* Number of legs in winning market */
    uint32_t quote_indices[4];      /* Local quote index within each outcome (valid when overflow_legs == 0) */
    double   profit_pct;            /* round(profit, 2) matching Surebet.profit_pct */
    double   total_stake;           /* round(sum(stakes), 2) matching Surebet.total_stake */
    double   stakes[4];             /* Winning rounded stakes[0..n_legs] (valid when overflow_legs == 0) */
    uint8_t  overflow_legs;         /* 1 if winning market has > 4 legs (caller re-evaluates that market in Python) */
    uint8_t  _pad[7];
} SurebetMarketHit;

/*
 * CSR batch scan for N-way _market_surebet (and 2-way _pair via SB_MKT_PAIR_MODE).
 * Writes up to out_cap winning hits into out_hits and writes the total number of
 * winning markets to *out_count. Returns SB_OK if all hits fit (including 0 hits),
 * or SB_OVERFLOW (-2) if *out_count > out_cap (with the first out_cap hits populated).
 */
int32_t surebet_market_batch(
    const SurebetMarketBatchParams *params,
    const uint32_t                 *market_outcome_offsets, /* len num_markets + 1 */
    const uint8_t                  *market_flags,           /* nullable; len num_markets */
    const uint32_t                 *outcome_quote_offsets,  /* len num_outcomes + 1 */
    const double                   *prices,                 /* len num_quotes */
    const double                   *expiries,               /* nullable; len num_quotes */
    const uint8_t                  *has_expiry,             /* nullable; len num_quotes */
    const double                   *updates,                /* nullable; len num_quotes */
    const uint8_t                  *has_updated,            /* nullable; len num_quotes */
    const uint32_t                 *family_ids,             /* len num_quotes */
    const uint32_t                 *book_ids,               /* nullable; required if book_allowed != NULL */
    const uint8_t                  *book_allowed,           /* nullable; len num_books (1=ok, 0=excluded/flipped) */
    SurebetMarketHit               *out_hits,               /* caller-allocated; len >= out_cap */
    uint32_t                        out_cap,
    uint32_t                       *out_count               /* non-NULL; total winning markets found */
);

/* ========================================================================= */
/* Kernel 4: Native Market Signature Batch (SHA-256 128-bit digest)          */
/* Replica of surebet/incremental.py::_price_bits + market_signature         */
/* ========================================================================= */

typedef struct {
    double   now;
    double   max_age_sec;           /* Active iff has_max_age != 0 && max_age_sec != 0.0 */
    uint32_t num_markets;
    uint32_t num_outcomes;
    uint32_t num_quotes;
    uint8_t  has_max_age;           /* 0 = None, 1 = max_age_sec supplied */
    uint8_t  _pad[3];
} SurebetSigBatchParams;

/*
 * Computes exact _price_bits and canonical SHA-256 (16-byte prefix) market digests
 * for num_markets CSR-packed markets.
 *   - out_digests: required if num_markets > 0; caller buffer of num_markets * 16 bytes.
 *   - out_valid_counts: optional (nullable); if non-NULL, receives per-market count of
 *     quotes with valid price and unexpired ((bits & 3) == 3).
 *   - out_undated_count: optional (nullable); if non-NULL, receives total count across
 *     all markets of valid, unexpired quotes lacking a finite updated timestamp.
 */
int32_t surebet_native_sig_batch(
    const SurebetSigBatchParams *params,
    const uint32_t              *market_outcome_offsets, /* len num_markets + 1 */
    const uint64_t              *market_ids,             /* len num_markets */
    const uint32_t              *outcome_quote_offsets,  /* len num_outcomes + 1 */
    const uint32_t              *outcome_ids,            /* len num_outcomes */
    const uint32_t              *book_ids,               /* len num_quotes */
    const double                *prices,                 /* len num_quotes */
    const double                *expiries,               /* nullable; len num_quotes */
    const uint8_t               *has_expiry,             /* nullable; len num_quotes */
    const double                *updates,                /* nullable; len num_quotes */
    const uint8_t               *has_updated,            /* nullable; len num_quotes */
    const uint64_t              *token_ids,              /* nullable; len num_quotes (0 if NULL) */
    uint8_t                     *out_digests,            /* len num_markets * 16 */
    uint32_t                    *out_valid_counts,       /* nullable; len num_markets */
    uint32_t                    *out_undated_count       /* nullable; single uint32_t */
);

#ifdef __cplusplus
}
#endif

#endif /* SUREBET_NATIVE_H */
