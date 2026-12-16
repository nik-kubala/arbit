/*
 * ffi_asan_harness.c — C11 FFI ABI layout, boundary, error-handling, and stress harness
 * compiled with -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined against
 * the Rust staticlib built with debug-assertions + overflow-checks.
 */

#include <assert.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "surebet_native.h"

/* ========================================================================= */
/* Compile-time ABI layout verification (must match Rust #[repr(C)])         */
/* ========================================================================= */

_Static_assert(sizeof(SurebetAllocInput) == 232, "SurebetAllocInput size mismatch");
_Static_assert(offsetof(SurebetAllocInput, num) == 8, "SurebetAllocInput.num offset");
_Static_assert(offsetof(SurebetAllocInput, budget) == 168, "SurebetAllocInput.budget offset");
_Static_assert(offsetof(SurebetAllocInput, forced) == 192, "SurebetAllocInput.forced offset");
_Static_assert(offsetof(SurebetAllocInput, budget_steps) == 208, "SurebetAllocInput.budget_steps offset");
_Static_assert(offsetof(SurebetAllocInput, proof_remaining_ns) == 224, "SurebetAllocInput.proof_remaining_ns offset");

_Static_assert(sizeof(SurebetAllocOutput) == 64, "SurebetAllocOutput size mismatch");
_Static_assert(offsetof(SurebetAllocOutput, best_z) == 32, "SurebetAllocOutput.best_z offset");
_Static_assert(offsetof(SurebetAllocOutput, found) == 56, "SurebetAllocOutput.found offset");

_Static_assert(sizeof(SurebetAltParams) == 80, "SurebetAltParams size mismatch");
_Static_assert(offsetof(SurebetAltParams, cand_offsets) == 32, "SurebetAltParams.cand_offsets offset");
_Static_assert(offsetof(SurebetAltParams, top_cand_idx) == 52, "SurebetAltParams.top_cand_idx offset");
_Static_assert(offsetof(SurebetAltParams, n_legs) == 68, "SurebetAltParams.n_legs offset");

_Static_assert(sizeof(SurebetAltOutput) == 64, "SurebetAltOutput size mismatch");
_Static_assert(offsetof(SurebetAltOutput, profit_pct) == 16, "SurebetAltOutput.profit_pct offset");
_Static_assert(offsetof(SurebetAltOutput, found) == 56, "SurebetAltOutput.found offset");

_Static_assert(sizeof(SurebetLineBestParams) == 48, "SurebetLineBestParams size mismatch");
_Static_assert(sizeof(SurebetLineBestOutput) == 56, "SurebetLineBestOutput size mismatch");
_Static_assert(sizeof(SurebetAxisChainParams) == 48, "SurebetAxisChainParams size mismatch");
_Static_assert(sizeof(SurebetAxisChainOutput) == 72, "SurebetAxisChainOutput size mismatch");
_Static_assert(sizeof(SurebetMarketBatchParams) == 72, "SurebetMarketBatchParams size mismatch");
_Static_assert(sizeof(SurebetMarketHit) == 80, "SurebetMarketHit size mismatch");
_Static_assert(sizeof(SurebetSigBatchParams) == 32, "SurebetSigBatchParams size mismatch");

/* Simple deterministic xorshift64* PRNG for fuzzing */
static uint64_t rng_state = 0x20261215cafe1234ULL;
static uint64_t rng_next(void) {
    uint64_t x = rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    rng_state = x;
    return x * 2685821657736338717ULL;
}
static double rng_uniform(double lo, double hi) {
    double u = (double)(rng_next() >> 11) * (1.0 / 9007199254740992.0);
    return lo + u * (hi - lo);
}

static void check_true(int cond, const char *msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
}

static void test_version_and_round2(void) {
    check_true(surebet_native_abi_version() == SUREBET_NATIVE_ABI_VERSION, "abi version == 1");
    uint32_t caps = surebet_native_capabilities();
    check_true(caps == (SB_CAP_ALLOC | SB_CAP_STAKES | SB_CAP_SEARCH | SB_CAP_SIG), "capabilities == 0x0F");

    const char *fp = surebet_source_fingerprint();
    check_true(fp != NULL, "source fingerprint non-NULL");
    size_t fp_len = strlen(fp);
    check_true(fp_len == 64, "source fingerprint length == 64");
    for (size_t i = 0; i < fp_len; ++i) {
        char c = fp[i];
        check_true((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'), "source fingerprint lowercase hex");
    }

    check_true(surebet_round2(2.675) == 2.67, "round2(2.675) == 2.67");
    check_true(surebet_round2(2.685) == 2.69, "round2(2.685) == 2.69");
    check_true(surebet_round2(0.125) == 0.12, "round2(0.125) == 0.12");
    check_true(surebet_round2(0.375) == 0.38, "round2(0.375) == 0.38");

    double neg_zero = surebet_round2(-0.001);
    check_true(neg_zero == 0.0 && signbit(neg_zero) != 0, "round2(-0.001) preserves -0.0");
    check_true(isnan(surebet_round2(NAN)), "round2(NAN) is NaN");
    check_true(isinf(surebet_round2(INFINITY)), "round2(INF) is Inf");
}

static void test_alloc_boundary_and_stress(void) {
    SurebetAllocInput inp;
    /* Intentionally uninitialized output struct to verify MaybeUninit write soundness */
    SurebetAllocOutput out;
    memset(&inp, 0, sizeof(inp));

    /* Null pointer checks */
    check_true(surebet_alloc_solve_grid(NULL, &out) == SB_INVALID_ARG, "alloc null in");
    check_true(surebet_alloc_solve_grid(&inp, NULL) == SB_INVALID_ARG, "alloc null out");

    /* Invalid n */
    inp.n = 1;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_INVALID_ARG, "alloc n=1");
    inp.n = 5;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_INVALID_ARG, "alloc n=5");

    /* Valid 2-way case */
    memset(&inp, 0, sizeof(inp));
    inp.n = 2;
    inp.has_deadline = 1;
    inp.num[0] = 11; inp.den[0] = 5;
    inp.num[1] = 2;  inp.den[1] = 1;
    inp.steps[0] = 1; inp.steps[1] = 1;
    inp.mins[0] = 100; inp.mins[1] = 100;
    inp.maxs[0] = 100000; inp.maxs[1] = 100000;
    inp.budget = 10000;
    inp.threshold_bp = 100;
    inp.budget_steps = 1000000;
    inp.deadline_remaining_ns = 10000000000LL;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_OK, "alloc 2-way OK");
    check_true(out.found == 1 && out.stakes[0] == 4760 && out.stakes[1] == 5236 && out.best_z == 476,
               "alloc 2-way exact values");

    /* partial_limit == 0 is a valid cap */
    inp.has_partial_limit = 1;
    inp.partial_limit = 0;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_NONE, "alloc partial_limit=0 -> SB_NONE");
    check_true(out.partial_rejected == 1, "alloc partial_limit=0 sets partial_rejected");

    /* Step limit */
    inp.has_partial_limit = 0;
    inp.budget_steps = 5;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_STEP_LIMIT, "alloc step limit");
    check_true(out.found == 0 && out.steps_done == 6 && out.steps_remaining == -1, "alloc step counts");

    /* Proof deadline takes precedence over search deadline */
    inp.budget_steps = 1000000;
    inp.has_proof_deadline = 1;
    inp.proof_remaining_ns = -1;
    inp.has_deadline = 1;
    inp.deadline_remaining_ns = -1;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_EXPIRED, "alloc proof deadline precedence");

    /* Overflow returns SB_OVERFLOW */
    memset(&inp, 0, sizeof(inp));
    inp.n = 2;
    inp.num[0] = INT64_MAX; inp.den[0] = 1;
    inp.num[1] = INT64_MAX; inp.den[1] = 1;
    inp.steps[0] = 1; inp.steps[1] = 1;
    inp.mins[0] = INT64_MAX / 4; inp.mins[1] = INT64_MAX / 4;
    inp.maxs[0] = INT64_MAX / 2; inp.maxs[1] = INT64_MAX / 2;
    inp.budget = INT64_MAX;
    inp.threshold_bp = 100;
    inp.budget_steps = 10000;
    check_true(surebet_alloc_solve_grid(&inp, &out) == SB_OVERFLOW, "alloc overflow returns SB_OVERFLOW");

    /* Fuzz 200 random small 2..4-way grids */
    for (int iter = 0; iter < 200; ++iter) {
        memset(&inp, 0, sizeof(inp));
        uint32_t n = 2 + (uint32_t)(rng_next() % 3);
        inp.n = n;
        inp.budget = 200 + (int64_t)(rng_next() % 800);
        inp.threshold_bp = (int64_t)(rng_next() % 200);
        inp.budget_steps = 50000;
        inp.has_deadline = 1;
        inp.deadline_remaining_ns = 5000000000LL;
        for (uint32_t i = 0; i < n; ++i) {
            inp.num[i] = 150 + (int64_t)(rng_next() % 450);
            inp.den[i] = 100;
            inp.steps[i] = 1 + (int64_t)(rng_next() % 15);
            inp.mins[i] = inp.steps[i] * (1 + (int64_t)(rng_next() % 10));
            inp.maxs[i] = inp.mins[i] + inp.steps[i] * (5 + (int64_t)(rng_next() % 40));
            inp.forced[i] = (int32_t)i;
        }
        inp.has_forced = (uint8_t)(rng_next() & 1);
        inp.has_partial_limit = (uint8_t)(rng_next() & 1);
        inp.partial_limit = (int64_t)(rng_next() % 600);
        int32_t rc = surebet_alloc_solve_grid(&inp, &out);
        check_true(rc == SB_OK || rc == SB_NONE || rc == SB_STEP_LIMIT, "alloc fuzz valid rc");
        if (rc == SB_OK) {
            int64_t sum = 0;
            for (uint32_t i = 0; i < n; ++i) sum += out.stakes[i];
            check_true(sum <= inp.budget && out.best_z >= 1, "alloc fuzz feasibility");
        }
    }
}

static void test_stakes_and_alt_boundary_and_stress(void) {
    double prices[4] = {2.2, 2.73, 0.0, 0.0};
    double stakes[4] = {0};
    double profit = 0.0;

    /* Null & invalid checks */
    check_true(surebet_calc_stakes(NULL, 2, 100.0, 0.0, &profit, stakes) == SB_INVALID_ARG, "calc null prices");
    check_true(surebet_calc_stakes(prices, 0, 100.0, 0.0, &profit, stakes) == SB_INVALID_ARG, "calc n=0");
    check_true(surebet_calc_stakes(prices, 2, 100.0, 0.0, NULL, stakes) == SB_INVALID_ARG, "calc null profit");
    check_true(surebet_calc_stakes(prices, 2, 100.0, 0.0, &profit, NULL) == SB_INVALID_ARG, "calc null stakes");
    check_true(surebet_calc_stakes(prices, 2, NAN, 0.0, &profit, stakes) == SB_INVALID_ARG, "calc NaN total");
    check_true(surebet_calc_stakes(prices, 2, INFINITY, 0.0, &profit, stakes) == SB_INVALID_ARG, "calc Inf total");
    check_true(surebet_calc_stakes(prices, 2, 100.0, -1.0, &profit, stakes) == SB_INVALID_ARG, "calc neg round_to");
    check_true(surebet_calc_stakes(prices, 2, 0.004, 0.0, &profit, stakes) == SB_INVALID_ARG, "calc tiny total");
    check_true(surebet_calc_stakes(prices, 2, 1e15, 0.0, &profit, stakes) == SB_OVERFLOW, "calc huge total overflow");

    /* Valid 2-way + 12-way (tests >10 general path) */
    check_true(surebet_calc_stakes(prices, 2, 100.0, 0.0, &profit, stakes) == SB_OK, "calc 2-way OK");
    check_true(stakes[0] == 55.38 && stakes[1] == 44.62 && surebet_round2(profit) == 21.81, "calc 2-way exact");

    double p12[12];
    double s12[12];
    for (int i = 0; i < 12; ++i) p12[i] = 14.0 + 0.1 * i;
    check_true(surebet_calc_stakes(p12, 12, 100.0, 1.0, &profit, s12) == SB_OK, "calc 12-way OK");
    double sum12 = 0.0;
    for (int i = 0; i < 12; ++i) {
        check_true(s12[i] >= 0.01, "calc 12-way stake >= 0.01");
        sum12 += s12[i];
    }
    check_true(fabs(sum12 - 100.0) < 1e-6, "calc 12-way sum == 100");

    /* Alternative null & edge checks */
    SurebetAltParams ap;
    SurebetAltOutput ao;
    memset(&ap, 0, sizeof(ap));
    memset(&ao, 0, sizeof(ao));
    check_true(surebet_find_alternative(NULL, prices, NULL, &ao) == SB_INVALID_ARG, "alt null params");
    check_true(surebet_find_alternative(&ap, prices, NULL, NULL) == SB_INVALID_ARG, "alt null out");

    /* Valid 3-way duplicate_top */
    double alt_p[5] = {3.46, 3.19, 3.53, 3.34, 3.60};
    uint32_t alt_f[5] = {1, 2, 1, 2, 3};
    ap.total_stake = 25.0;
    ap.round_to = 1.0;
    ap.min_profit = 0.0;
    ap.max_profit = INFINITY;
    ap.cand_offsets[0] = 0; ap.cand_offsets[1] = 2; ap.cand_offsets[2] = 4; ap.cand_offsets[3] = 5; ap.cand_offsets[4] = 5;
    ap.top_cand_idx[0] = 0; ap.top_cand_idx[1] = 0; ap.top_cand_idx[2] = 0; ap.top_cand_idx[3] = -1;
    ap.n_legs = 3;
    ap.duplicate_top = 1;
    check_true(surebet_find_alternative(&ap, alt_p, alt_f, &ao) == SB_OK, "alt 3-way OK");
    check_true(ao.found == 1 && surebet_round2(ao.profit_pct) == 12.96, "alt 3-way exact 12.96");

    /* BUG-01 exact Decimal break-even cliffs: exact +0.0 (!signbit) */
    {
        double be1[2] = {13.5, 1.08};
        check_true(surebet_calc_stakes(be1, 2, 1.89, 0.0, &profit, stakes) == SB_OK, "be1 OK");
        check_true(profit == 0.0 && !signbit(profit) && stakes[0] == 0.14 && stakes[1] == 1.75,
                   "be1 [13.5, 1.08]@1.89 exact +0.0");

        double be2[2] = {2.0002, 2.0002};
        check_true(surebet_calc_stakes(be2, 2, 100.01, 0.0, &profit, stakes) == SB_OK, "be2 OK");
        check_true(profit == 0.0 && !signbit(profit) && stakes[0] == 50.0 && stakes[1] == 50.01,
                   "be2 [2.0002, 2.0002]@100.01 exact +0.0");

        double be3[3] = {111.0, 2.22, 1.85};
        check_true(surebet_calc_stakes(be3, 3, 1.11, 0.0, &profit, stakes) == SB_OK, "be3 OK");
        check_true(profit == 0.0 && !signbit(profit) && stakes[0] == 0.01 && stakes[1] == 0.5 && stakes[2] == 0.6,
                   "be3 [111.0, 2.22, 1.85]@1.11 exact +0.0");

        /* Strict-loss float-zero trap: strictly < 0.0 */
        double loss_p[2] = {1.3, 4.333333333333333};
        check_true(surebet_calc_stakes(loss_p, 2, 26.0, 0.0, &profit, stakes) == SB_OK, "strict loss OK");
        check_true(profit < 0.0 && stakes[0] == 20.0 && stakes[1] == 6.0,
                   "strict loss [1.3, 4.333333333333333]@26.0 < 0.0");

        /* round_to > 0 exact Decimal sure() tie-break trap */
        double rt_p[2] = {2.5, 3.3333333333333335};
        check_true(surebet_calc_stakes(rt_p, 2, 50.0, 1.0, &profit, stakes) == SB_OK, "rt sure trap OK");
        check_true(stakes[0] == 29.0 && stakes[1] == 21.0,
                   "rt sure trap [2.5, 3.3333333333333335]@50 rt=1 -> {29.0, 21.0}");

        /* Overflow boundary checks (no UB/crash; clean SB_OVERFLOW for Python Decimal fallback) */
        double ovf1[2] = {1e308, 2.0};
        check_true(surebet_calc_stakes(ovf1, 2, 100.0, 0.0, &profit, stakes) == SB_OVERFLOW,
                   "calc 1e308 -> SB_OVERFLOW");
        double ovf2[2] = {1.0000000000000002, 2.0};
        check_true(surebet_calc_stakes(ovf2, 2, 1e12, 0.0, &profit, stakes) == SB_OVERFLOW,
                   "calc >= 10^28 product -> SB_OVERFLOW");

        /* Forward break-even cliff in surebet_find_alternative -> SB_NONE */
        SurebetAltParams fwd_ap;
        memset(&fwd_ap, 0, sizeof(fwd_ap));
        fwd_ap.total_stake = 1.89;
        fwd_ap.round_to = 0.0;
        fwd_ap.min_profit = 0.0;
        fwd_ap.max_profit = INFINITY;
        fwd_ap.cand_offsets[0] = 0; fwd_ap.cand_offsets[1] = 2; fwd_ap.cand_offsets[2] = 3;
        fwd_ap.top_cand_idx[0] = 0; fwd_ap.top_cand_idx[1] = 0; fwd_ap.top_cand_idx[2] = -1; fwd_ap.top_cand_idx[3] = -1;
        fwd_ap.n_legs = 2;
        fwd_ap.duplicate_top = 0;
        double fwd_p[3] = {14.0, 13.5, 1.08};
        uint32_t fwd_f[3] = {3, 1, 2};
        check_true(surebet_find_alternative(&fwd_ap, fwd_p, fwd_f, &ao) == SB_NONE && ao.found == 0,
                   "alt forward break-even [13.5, 1.08]@1.89 -> SB_NONE");

        /* Reverse cliff 3-way in surebet_find_alternative -> SB_OK */
        SurebetAltParams rev_ap;
        memset(&rev_ap, 0, sizeof(rev_ap));
        rev_ap.total_stake = 7.0;
        rev_ap.round_to = 0.0;
        rev_ap.min_profit = 0.0;
        rev_ap.max_profit = INFINITY;
        rev_ap.cand_offsets[0] = 0; rev_ap.cand_offsets[1] = 2; rev_ap.cand_offsets[2] = 3; rev_ap.cand_offsets[3] = 4;
        rev_ap.top_cand_idx[0] = 0; rev_ap.top_cand_idx[1] = 0; rev_ap.top_cand_idx[2] = 0; rev_ap.top_cand_idx[3] = -1;
        rev_ap.n_legs = 3;
        rev_ap.duplicate_top = 0;
        double rev_p[4] = {8.0, 7.000000000000001, 3.5000000000000004, 1.7500000000000002};
        uint32_t rev_f[4] = {1, 2, 3, 4};
        check_true(surebet_find_alternative(&rev_ap, rev_p, rev_f, &ao) == SB_OK && ao.found == 1,
                   "alt reverse cliff 3-way -> SB_OK");
        check_true(ao.profit_pct > 0.0 && ao.stakes[0] == 1.0 && ao.stakes[1] == 2.0 && ao.stakes[2] == 4.0,
                   "alt reverse cliff 3-way exact stakes & positive profit");
    }

    /* Fuzz 500 random calc_stakes & alternative calls */
    for (int iter = 0; iter < 500; ++iter) {
        uint32_t n = 2 + (uint32_t)(rng_next() % 3);
        double fp[4];
        double fs[4];
        for (uint32_t i = 0; i < n; ++i) fp[i] = rng_uniform(1.05, 12.0);
        double tot = 10.0 + (double)(rng_next() % 500);
        double rto = (rng_next() % 3 == 0) ? 0.0 : ((rng_next() % 2 == 0) ? 1.0 : 5.0);
        int32_t rc = surebet_calc_stakes(fp, n, tot, rto, &profit, fs);
        check_true(rc == SB_OK, "calc fuzz OK");
        double ssum = 0.0;
        for (uint32_t i = 0; i < n; ++i) ssum += fs[i];
        check_true(fabs(ssum - surebet_round2(tot)) < 1e-6, "calc fuzz exact cent sum");
    }
}

static void test_search_kernels_boundary_and_stress(void) {
    /* 1. surebet_line_best */
    SurebetLineBestParams lp;
    SurebetLineBestOutput lo_out;
    memset(&lp, 0, sizeof(lp));
    memset(&lo_out, 0, sizeof(lo_out));

    check_true(surebet_line_best(NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, &lo_out) == SB_INVALID_ARG,
               "line_best null params");

    /* K=0 returns SB_NONE cleanly even with NULL offsets (symmetric with sig_batch) */
    lp.total_stake = 100.0; lp.round_to = 0.0; lp.min_profit = 1.0; lp.max_profit = INFINITY;
    lp.num_keys = 0; lp.num_up_quotes = 0; lp.num_down_quotes = 0;
    check_true(surebet_line_best(&lp, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, &lo_out) == SB_NONE,
               "line_best K=0 NULL offsets -> SB_NONE");
    uint32_t empty_off[1] = {0};
    check_true(surebet_line_best(&lp, NULL, NULL, NULL, NULL, empty_off, NULL, NULL, NULL, empty_off, NULL, NULL, NULL, &lo_out) == SB_NONE,
               "line_best K=0 [0] offsets -> SB_NONE");

    /* Giant odds K=4 */
    lp.num_keys = 4; lp.num_up_quotes = 2; lp.num_down_quotes = 2;
    int32_t lo_arr[4] = {3, 4, 5, 6};
    int32_t hi_arr[4] = {1, 2, 3, 4};
    uint32_t uo[5] = {0, 1, 1, 2, 2};
    double up[2] = {399999999999999.94, 399999999999999.94};
    uint32_t uf[2] = {1, 2};
    uint32_t doff[5] = {0, 0, 1, 1, 2};
    double dp[2] = {133333333333333.3, 133333333333333.31};
    uint32_t df[2] = {2, 1};
    check_true(surebet_line_best(&lp, lo_arr, hi_arr, NULL, NULL, uo, up, uf, NULL, doff, dp, df, NULL, &lo_out) == SB_OK,
               "line_best giant odds OK");
    check_true(lo_out.found == 1 && lo_out.key_a == 0 && lo_out.key_b == 1, "line_best giant odds winner");

    /* Streaming mode K=135 (> 128) */
    uint32_t K = 135;
    int32_t *s_lo = calloc(K, sizeof(int32_t));
    int32_t *s_hi = calloc(K, sizeof(int32_t));
    uint32_t *s_uo = calloc(K + 1, sizeof(uint32_t));
    uint32_t *s_do = calloc(K + 1, sizeof(uint32_t));
    double *s_up = calloc(K, sizeof(double));
    double *s_dp = calloc(K, sizeof(double));
    uint32_t *s_uf = calloc(K, sizeof(uint32_t));
    uint32_t *s_df = calloc(K, sizeof(uint32_t));
    for (uint32_t i = 0; i < K; ++i) {
        s_lo[i] = (int32_t)(i + 1);
        s_hi[i] = (int32_t)i;
        s_uo[i] = i; s_do[i] = i;
        s_up[i] = (i == 50) ? 2.40 : 1.50;
        s_dp[i] = (i == 51) ? 2.40 : 1.50;
        s_uf[i] = 1; s_df[i] = 2;
    }
    s_uo[K] = K; s_do[K] = K;
    lp.num_keys = K; lp.num_up_quotes = K; lp.num_down_quotes = K;
    check_true(surebet_line_best(&lp, s_lo, s_hi, NULL, NULL, s_uo, s_up, s_uf, NULL, s_do, s_dp, s_df, NULL, &lo_out) == SB_OK,
               "line_best streaming K=135 OK");
    check_true(lo_out.found == 1 && lo_out.key_a == 50 && lo_out.key_b == 51, "line_best streaming winner");
    free(s_lo); free(s_hi); free(s_uo); free(s_do); free(s_up); free(s_dp); free(s_uf); free(s_df);

    /* 2. surebet_axis_chain */
    SurebetAxisChainParams acp;
    SurebetAxisChainOutput aco;
    memset(&acp, 0, sizeof(acp));
    memset(&aco, 0, sizeof(aco));
    check_true(surebet_axis_chain(NULL, NULL, NULL, NULL, NULL, NULL, &aco) == SB_INVALID_ARG, "axis null params");

    int32_t a_lo[4] = {SB_NEG_INF, 2, 3, SB_NEG_INF};
    int32_t a_hi[4] = {1, 2, SB_POS_INF, SB_POS_INF};
    double a_pr[4] = {3.5, 3.6, 3.4, 99.0};
    uint32_t a_fam[4] = {1, 1, 2, 3};
    uint32_t a_oid[4] = {10, 20, 30, 40};
    acp.total_stake = 100.0; acp.round_to = 0.0; acp.min_profit = 1.0; acp.max_profit = INFINITY;
    acp.n_items = 4; acp.max_legs = 4; acp.is_count = 1; acp.mixed = 1; acp.compute_stakes = 1;
    check_true(surebet_axis_chain(&acp, a_lo, a_hi, a_pr, a_fam, a_oid, &aco) == SB_OK, "axis 3-way OK");
    check_true(aco.found == 1 && aco.n_legs == 3 && aco.item_indices[0] == 2 && aco.item_indices[1] == 1 && aco.item_indices[2] == 0,
               "axis 3-way exact order");

    /* 3. surebet_market_batch (including capacity overflow check) */
    SurebetMarketBatchParams mbp;
    memset(&mbp, 0, sizeof(mbp));
    mbp.now = 1000.0; mbp.max_age_sec = 60.0; mbp.total_stake = 100.0;
    mbp.round_to = 0.0; mbp.min_profit = 1.0; mbp.max_profit = INFINITY;
    mbp.num_markets = 3; mbp.num_outcomes = 6; mbp.num_quotes = 12; mbp.num_books = 2;
    mbp.has_max_age = 1;

    uint32_t mo[4] = {0, 2, 4, 6};
    uint8_t mf[3] = {0, SB_MKT_PAIR_MODE, SB_MKT_SKIP};
    uint32_t oq[7] = {0, 2, 4, 6, 8, 10, 12};
    double mp[12] = {2.5, 2.1, 2.5, 1.9, 2.3, 2.0, 2.4, 1.8, 3.0, 3.0, 3.0, 3.0};
    double mex[12], mup[12];
    uint32_t mfam[12], mbid[12];
    for (int i = 0; i < 12; ++i) {
        mex[i] = 1100.0;
        mup[i] = 990.0;
        mfam[i] = (uint32_t)(1 + (i % 2));
        mbid[i] = (uint32_t)(i % 2);
    }
    uint8_t ballow[2] = {1, 1};
    SurebetMarketHit hit1[1];
    uint32_t out_cnt = 0;

    /* Capacity = 1 when 2 winners exist -> SB_OVERFLOW and *out_count == 2 without OOB write */
    check_true(surebet_market_batch(&mbp, mo, mf, oq, mp, mex, NULL, mup, NULL, mfam, mbid, ballow, hit1, 1, &out_cnt) == SB_OVERFLOW,
               "market_batch out_cap overflow");
    check_true(out_cnt == 2 && hit1[0].market_idx == 0, "market_batch overflow count == 2");

    /* Capacity = 4 -> SB_OK */
    SurebetMarketHit hits4[4];
    check_true(surebet_market_batch(&mbp, mo, mf, oq, mp, mex, NULL, mup, NULL, mfam, mbid, ballow, hits4, 4, &out_cnt) == SB_OK,
               "market_batch OK");
    check_true(out_cnt == 2 && hits4[0].market_idx == 0 && hits4[1].market_idx == 1, "market_batch winners");

    /* num_markets == 0 with NULL offsets -> SB_OK, out_cnt == 0 (symmetric with sig_batch) */
    SurebetMarketBatchParams mbp0 = mbp;
    mbp0.num_markets = 0; mbp0.num_outcomes = 0; mbp0.num_quotes = 0;
    out_cnt = 99;
    check_true(surebet_market_batch(&mbp0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 0, &out_cnt) == SB_OK,
               "market_batch nm=0 NULL offsets -> SB_OK");
    check_true(out_cnt == 0, "market_batch nm=0 out_cnt == 0");

    /* SB_MKT_PAIR_MODE with n_legs != 2 -> SB_INVALID_ARG */
    SurebetMarketBatchParams mbp_bad = mbp;
    mbp_bad.num_markets = 1; mbp_bad.num_outcomes = 3; mbp_bad.num_quotes = 3; mbp_bad.num_books = 0;
    uint32_t bad_mo[2] = {0, 3};
    uint8_t bad_mf[1] = {SB_MKT_PAIR_MODE};
    uint32_t bad_oq[4] = {0, 1, 2, 3};
    double bad_p[3] = {3.0, 3.0, 3.0};
    uint32_t bad_f[3] = {1, 2, 3};
    check_true(surebet_market_batch(&mbp_bad, bad_mo, bad_mf, bad_oq, bad_p, NULL, NULL, NULL, NULL, bad_f, NULL, NULL, hits4, 4, &out_cnt) == SB_INVALID_ARG,
               "market_batch PAIR_MODE n_legs!=2 -> SB_INVALID_ARG");

    /* BUG-01: break-even [2.25, 1.80] @ total=3.69, min_profit=1e-15 -> 0 hits; arithmetic SB_OVERFLOW -> out_cnt==0 */
    {
        SurebetMarketBatchParams mbp_be = mbp;
        mbp_be.has_max_age = 0;
        mbp_be.total_stake = 3.69;
        mbp_be.min_profit = 1e-15;
        mbp_be.num_markets = 1; mbp_be.num_outcomes = 2; mbp_be.num_quotes = 2; mbp_be.num_books = 0;
        uint32_t be_mo[2] = {0, 2};
        uint32_t be_oq[3] = {0, 1, 2};
        double be_p[2] = {2.25, 1.80};
        uint32_t be_f[2] = {1, 2};
        out_cnt = 99;
        check_true(surebet_market_batch(&mbp_be, be_mo, NULL, be_oq, be_p, NULL, NULL, NULL, NULL, be_f, NULL, NULL, hits4, 4, &out_cnt) == SB_OK,
                   "market_batch break-even -> SB_OK");
        check_true(out_cnt == 0, "market_batch break-even -> 0 hits");

        SurebetMarketBatchParams mbp_ovf = mbp_be;
        mbp_ovf.total_stake = 100.0;
        mbp_ovf.min_profit = 0.0;
        double ovf_p[2] = {1e308, 2.0};
        out_cnt = 99;
        check_true(surebet_market_batch(&mbp_ovf, be_mo, NULL, be_oq, ovf_p, NULL, NULL, NULL, NULL, be_f, NULL, NULL, hits4, 4, &out_cnt) == SB_OVERFLOW,
                   "market_batch 1e308 -> SB_OVERFLOW");
        check_true(out_cnt == 0, "market_batch arithmetic SB_OVERFLOW -> out_cnt == 0");
    }
}

static void test_sig_batch_boundary_and_stress(void) {
    SurebetSigBatchParams sp;
    memset(&sp, 0, sizeof(sp));
    sp.now = 1000.0; sp.max_age_sec = 60.0; sp.has_max_age = 1;
    uint32_t undated = 99;

    /* Null params */
    check_true(surebet_native_sig_batch(NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, &undated) == SB_INVALID_ARG,
               "sig null params");

    /* Zero markets -> SB_OK, undated == 0 */
    check_true(surebet_native_sig_batch(&sp, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, &undated) == SB_OK,
               "sig zero markets OK");
    check_true(undated == 0, "sig zero markets undated == 0");

    /* NaN now -> SB_INVALID_ARG */
    sp.now = NAN;
    check_true(surebet_native_sig_batch(&sp, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, &undated) == SB_INVALID_ARG,
               "sig NaN now");

    /* Stress 500 markets, 1500 outcomes, 6000 quotes */
    const uint32_t NM = 500, NO = 1500, NQ = 6000;
    sp.now = 1800000000.0; sp.max_age_sec = 120.0; sp.has_max_age = 1;
    sp.num_markets = NM; sp.num_outcomes = NO; sp.num_quotes = NQ;

    uint32_t *mo = calloc(NM + 1, sizeof(uint32_t));
    uint64_t *mids = calloc(NM, sizeof(uint64_t));
    uint32_t *oq = calloc(NO + 1, sizeof(uint32_t));
    uint32_t *oids = calloc(NO, sizeof(uint32_t));
    uint32_t *bids = calloc(NQ, sizeof(uint32_t));
    double *pr = calloc(NQ, sizeof(double));
    double *ex = calloc(NQ, sizeof(double));
    uint8_t *hexp = calloc(NQ, sizeof(uint8_t));
    double *up = calloc(NQ, sizeof(double));
    uint8_t *hupd = calloc(NQ, sizeof(uint8_t));
    uint64_t *tok = calloc(NQ, sizeof(uint64_t));
    uint8_t *dig = calloc(NM * SB_SIG_DIGEST_BYTES, sizeof(uint8_t));
    uint32_t *vc = calloc(NM, sizeof(uint32_t));

    for (uint32_t m = 0; m < NM; ++m) {
        mo[m] = m * 3;
        mids[m] = 10000 + m;
    }
    mo[NM] = NO;
    for (uint32_t o = 0; o < NO; ++o) {
        oq[o] = o * 4;
        oids[o] = o % 3;
    }
    oq[NO] = NQ;
    for (uint32_t q = 0; q < NQ; ++q) {
        bids[q] = q % 7;
        pr[q] = (q % 17 == 0) ? NAN : rng_uniform(1.02, 10.0);
        hexp[q] = (uint8_t)(q % 5 != 0);
        ex[q] = sp.now + ((q % 11 == 0) ? -10.0 : 120.0);
        hupd[q] = (uint8_t)(q % 13 != 0);
        up[q] = sp.now - ((q % 9 == 0) ? 200.0 : 5.0);
        tok[q] = 1000 + (q % 50);
    }

    check_true(surebet_native_sig_batch(&sp, mo, mids, oq, oids, bids, pr, ex, hexp, up, hupd, tok, dig, vc, &undated) == SB_OK,
               "sig stress 500 markets OK");
    check_true(undated > 0, "sig stress detected undated quotes");
    /* Verify digests are distinct across distinct market IDs */
    check_true(memcmp(dig, dig + SB_SIG_DIGEST_BYTES, SB_SIG_DIGEST_BYTES) != 0, "sig stress distinct market digests");

    free(mo); free(mids); free(oq); free(oids); free(bids); free(pr);
    free(ex); free(hexp); free(up); free(hupd); free(tok); free(dig); free(vc);
}

int main(void) {
    test_version_and_round2();
    test_alloc_boundary_and_stress();
    test_stakes_and_alt_boundary_and_stress();
    test_search_kernels_boundary_and_stress();
    test_sig_batch_boundary_and_stress();
    printf("ffi_asan_harness: ALL CHECKS PASSED\n");
    return 0;
}
