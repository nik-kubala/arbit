//! Kernel 1: Exact minor-unit allocation grid solver.
//!
//! Exact replica of `surebet/inspector/allocation.py::_solve_grid` (`L366-435`) using
//! stack-allocated 2..=4-way merge and checked `i128` rational arithmetic.

use std::cmp::Ordering;
use std::time::Instant;

use crate::{
    ffi_guard, read_ref, write_uninit, SB_DEADLINE, SB_EXPIRED, SB_INVALID_ARG, SB_NONE, SB_OK,
    SB_OVERFLOW, SB_STEP_LIMIT,
};

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetAllocInput {
    pub n: u32,
    pub has_partial_limit: u8,
    pub has_forced: u8,
    pub has_proof_deadline: u8,
    pub has_deadline: u8,
    pub num: [i64; 4],
    pub den: [i64; 4],
    pub steps: [i64; 4],
    pub mins: [i64; 4],
    pub maxs: [i64; 4],
    pub budget: i64,
    pub threshold_bp: i64,
    pub partial_limit: i64,
    pub forced: [i32; 4],
    pub budget_steps: i64,
    pub deadline_remaining_ns: i64,
    pub proof_remaining_ns: i64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct SurebetAllocOutput {
    pub stakes: [i64; 4],
    pub best_z: i64,
    pub steps_remaining: i64,
    pub steps_done: i64,
    pub found: u8,
    pub partial_rejected: u8,
    pub _pad: [u8; 6],
}

#[derive(Clone, Copy)]
struct BestCandidate {
    z: i128,
    max_partial: i128,
    total: i128,
    stakes: [i128; 4],
}

/// Exact comparison of Python lexicographic key:
/// `(-z, -Fraction(10000 * z, total), max_partial, total, tuple(stakes))`
/// Returns `Ok(Ordering::Less)` if `cand` is strictly better than `best`.
#[inline]
fn compare_key(
    cand: &BestCandidate,
    best: &BestCandidate,
    n: usize,
) -> Result<Ordering, i32> {
    // 1. -z: larger z is smaller (better)
    if cand.z != best.z {
        return Ok(best.z.cmp(&cand.z));
    }
    // 2. -Fraction(10000 * z, total): larger z/total is smaller (better)
    // Cross-multiply: cand.z / cand.total vs best.z / best.total
    // Since total > 0: cand better iff cand.z * best.total > best.z * cand.total
    let lhs = cand.z.checked_mul(best.total).ok_or(SB_OVERFLOW)?;
    let rhs = best.z.checked_mul(cand.total).ok_or(SB_OVERFLOW)?;
    if lhs != rhs {
        return Ok(rhs.cmp(&lhs));
    }
    // 3. max_partial ascending
    if cand.max_partial != best.max_partial {
        return Ok(cand.max_partial.cmp(&best.max_partial));
    }
    // 4. total ascending
    if cand.total != best.total {
        return Ok(cand.total.cmp(&best.total));
    }
    // 5. stakes[0..n] lexicographically ascending
    Ok(cand.stakes[..n].cmp(&best.stakes[..n]))
}

/// Safe Rust implementation of `_solve_grid`.
pub fn solve_grid_safe(inp: &SurebetAllocInput) -> Result<(i32, SurebetAllocOutput), i32> {
    let n = inp.n as usize;
    if !(2..=4).contains(&n) {
        return Err(SB_INVALID_ARG);
    }
    if inp.budget < 0 {
        return Err(SB_INVALID_ARG);
    }

    let mut num = [0_i128; 4];
    let mut den = [0_i128; 4];
    let mut steps = [0_i128; 4];
    let mut mins = [0_i128; 4];
    let mut maxs = [0_i128; 4];
    let mut sum_min: i128 = 0;

    for i in 0..n {
        if inp.num[i] <= 0 || inp.den[i] <= 0 || inp.steps[i] <= 0 || inp.mins[i] < 0 {
            return Err(SB_INVALID_ARG);
        }
        num[i] = i128::from(inp.num[i]);
        den[i] = i128::from(inp.den[i]);
        steps[i] = i128::from(inp.steps[i]);
        mins[i] = i128::from(inp.mins[i]);
        maxs[i] = i128::from(inp.maxs[i]);
        sum_min = sum_min.checked_add(mins[i]).ok_or(SB_OVERFLOW)?;
    }

    let has_forced = inp.has_forced != 0;
    let mut forced = [0_usize; 4];
    if has_forced {
        let mut seen = [false; 4];
        for (dst, &idx) in forced[..n].iter_mut().zip(&inp.forced[..n]) {
            if idx < 0 || (idx as usize) >= n {
                return Err(SB_INVALID_ARG);
            }
            let u = idx as usize;
            if seen[u] {
                return Err(SB_INVALID_ARG);
            }
            seen[u] = true;
            *dst = u;
        }
    }

    let budget = i128::from(inp.budget);
    let threshold_bp = i128::from(inp.threshold_bp);
    let has_partial_limit = inp.has_partial_limit != 0;
    let partial_limit = i128::from(inp.partial_limit);
    let has_proof_deadline = inp.has_proof_deadline != 0;
    let has_deadline = inp.has_deadline != 0;

    // Precompute aligned caps and denominators num[i] * steps[i]
    let mut caps = [0_i128; 4];
    let mut num_step = [0_i128; 4];
    let mut cur_s = [0_i128; 4];
    let mut cur_p = [0_i128; 4];
    let mut active = [false; 4];

    for i in 0..n {
        let other_min = sum_min.checked_sub(mins[i]).ok_or(SB_OVERFLOW)?;
        let cap_raw = maxs[i].min(budget.checked_sub(other_min).ok_or(SB_OVERFLOW)?);
        // Python floor division `(cap // steps[i]) * steps[i]` (steps[i] > 0)
        let cap = cap_raw
            .div_euclid(steps[i])
            .checked_mul(steps[i])
            .ok_or(SB_OVERFLOW)?;
        caps[i] = cap;
        num_step[i] = num[i].checked_mul(steps[i]).ok_or(SB_OVERFLOW)?;
        if mins[i] <= cap {
            cur_s[i] = mins[i];
            cur_p[i] = num[i].checked_mul(mins[i]).ok_or(SB_OVERFLOW)? / den[i];
            active[i] = true;
        }
    }

    let start_instant = Instant::now();
    let mut budget_steps = inp.budget_steps;
    let mut steps_done: i64 = 0;
    let mut has_prev_p = false;
    let mut prev_p: i128 = 0;
    let mut partial_rejected = false;
    let mut best: Option<BestCandidate> = None;

    loop {
        // Pick minimum (cur_p[i], i) among active streams — exact match to heapq.merge(*seqs)
        let mut pick: Option<usize> = None;
        for i in 0..n {
            if !active[i] {
                continue;
            }
            match pick {
                None => pick = Some(i),
                Some(b) if cur_p[i] < cur_p[b] => pick = Some(i),
                _ => {}
            }
        }
        let Some(stream_idx) = pick else {
            break;
        };

        let p = cur_p[stream_idx];

        // Advance popped stream
        match cur_s[stream_idx].checked_add(steps[stream_idx]) {
            Some(next_s) if next_s <= caps[stream_idx] => {
                cur_s[stream_idx] = next_s;
                cur_p[stream_idx] =
                    num[stream_idx].checked_mul(next_s).ok_or(SB_OVERFLOW)? / den[stream_idx];
            }
            Some(_) => {
                active[stream_idx] = false;
            }
            None => return Err(SB_OVERFLOW),
        }

        // Decrement shared step budget on EVERY popped item BEFORE p == prev_p dedup
        steps_done = steps_done.checked_add(1).ok_or(SB_OVERFLOW)?;
        budget_steps = budget_steps.checked_sub(1).ok_or(SB_OVERFLOW)?;
        if budget_steps < 0 {
            return Ok((
                SB_STEP_LIMIT,
                SurebetAllocOutput {
                    stakes: [0; 4],
                    best_z: 0,
                    steps_remaining: budget_steps,
                    steps_done,
                    found: 0,
                    partial_rejected: u8::from(partial_rejected),
                    _pad: [0; 6],
                },
            ));
        }

        // Check proof deadline (first) and search deadline every 1024 steps
        if steps_done % 1024 == 0 && (has_proof_deadline || has_deadline) {
            let elapsed_ns = start_instant.elapsed().as_nanos();
            if has_proof_deadline
                && (inp.proof_remaining_ns < 0 || elapsed_ns > inp.proof_remaining_ns as u128)
            {
                return Ok((
                    SB_EXPIRED,
                    SurebetAllocOutput {
                        stakes: [0; 4],
                        best_z: 0,
                        steps_remaining: budget_steps,
                        steps_done,
                        found: 0,
                        partial_rejected: u8::from(partial_rejected),
                        _pad: [0; 6],
                    },
                ));
            }
            if has_deadline
                && (inp.deadline_remaining_ns < 0 || elapsed_ns > inp.deadline_remaining_ns as u128)
            {
                return Ok((
                    SB_DEADLINE,
                    SurebetAllocOutput {
                        stakes: [0; 4],
                        best_z: 0,
                        steps_remaining: budget_steps,
                        steps_done,
                        found: 0,
                        partial_rejected: u8::from(partial_rejected),
                        _pad: [0; 6],
                    },
                ));
            }
        }

        if has_prev_p && p == prev_p {
            continue;
        }
        has_prev_p = true;
        prev_p = p;

        let mut stakes = [0_i128; 4];
        let mut too_big = false;
        let mut total: i128 = 0;

        for i in 0..n {
            // need = ceil((p * den[i]) / (num[i] * steps[i])) * steps[i]
            let numer = p.checked_mul(den[i]).ok_or(SB_OVERFLOW)?;
            let denom = num_step[i];
            let q = numer / denom;
            let r = numer % denom;
            let ceil_q = if r > 0 {
                q.checked_add(1).ok_or(SB_OVERFLOW)?
            } else {
                q
            };
            let need = ceil_q.checked_mul(steps[i]).ok_or(SB_OVERFLOW)?;
            let s = mins[i].max(need);
            if s > caps[i] {
                too_big = true;
                break;
            }
            stakes[i] = s;
            total = total.checked_add(s).ok_or(SB_OVERFLOW)?;
        }
        if too_big || total > budget {
            break;
        }

        let mut min_pay = i128::MAX;
        for i in 0..n {
            let pay = num[i].checked_mul(stakes[i]).ok_or(SB_OVERFLOW)? / den[i];
            if pay < min_pay {
                min_pay = pay;
            }
        }
        let z = min_pay.checked_sub(total).ok_or(SB_OVERFLOW)?;
        if z < 1 {
            continue;
        }
        let lhs_thr = 10_000_i128.checked_mul(z).ok_or(SB_OVERFLOW)?;
        let rhs_thr = threshold_bp.checked_mul(total).ok_or(SB_OVERFLOW)?;
        if lhs_thr < rhs_thr {
            continue;
        }

        let max_partial = if has_forced {
            let mut run: i128 = 0;
            let mut mp: i128 = 0;
            for &k in &forced[..n - 1] {
                run = run.checked_add(stakes[k]).ok_or(SB_OVERFLOW)?;
                if run > mp {
                    mp = run;
                }
            }
            mp
        } else {
            let mut max_s: i128 = stakes[0];
            for &s in &stakes[1..n] {
                if s > max_s {
                    max_s = s;
                }
            }
            total.checked_sub(max_s).ok_or(SB_OVERFLOW)?
        };

        if has_partial_limit && max_partial > partial_limit {
            partial_rejected = true;
            continue;
        }

        let cand = BestCandidate {
            z,
            max_partial,
            total,
            stakes,
        };
        let is_better = match &best {
            None => true,
            Some(b) => compare_key(&cand, b, n)? == Ordering::Less,
        };
        if is_better {
            best = Some(cand);
        }
    }

    match best {
        Some(b) => {
            let mut out_stakes = [0_i64; 4];
            for (dst, &src) in out_stakes[..n].iter_mut().zip(&b.stakes[..n]) {
                *dst = i64::try_from(src).map_err(|_| SB_OVERFLOW)?;
            }
            let best_z = i64::try_from(b.z).map_err(|_| SB_OVERFLOW)?;
            Ok((
                SB_OK,
                SurebetAllocOutput {
                    stakes: out_stakes,
                    best_z,
                    steps_remaining: budget_steps,
                    steps_done,
                    found: 1,
                    partial_rejected: u8::from(partial_rejected),
                    _pad: [0; 6],
                },
            ))
        }
        None => Ok((
            SB_NONE,
            SurebetAllocOutput {
                stakes: [0; 4],
                best_z: 0,
                steps_remaining: budget_steps,
                steps_done,
                found: 0,
                partial_rejected: u8::from(partial_rejected),
                _pad: [0; 6],
            },
        )),
    }
}

/// FFI entrypoint for `surebet_alloc_solve_grid`.
///
/// # Safety
/// `in_params` and `out` must be valid, properly aligned pointers to `SurebetAllocInput`
/// and `SurebetAllocOutput` respectively.
#[no_mangle]
pub unsafe extern "C" fn surebet_alloc_solve_grid(
    in_params: *const SurebetAllocInput,
    out: *mut SurebetAllocOutput,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: validated non-null and aligned inside read_ref / write_uninit.
        let inp = match unsafe { read_ref(in_params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        // SAFETY: validated non-null and aligned inside write_uninit (no read of uninit memory).
        let out_ref = match unsafe { write_uninit(out) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        match solve_grid_safe(inp) {
            Ok((rc, res)) => {
                out_ref.write(res);
                rc
            }
            Err(rc) => {
                out_ref.write(SurebetAllocOutput::default());
                rc
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_input(
        n: u32,
        num: [i64; 4],
        den: [i64; 4],
        steps: [i64; 4],
        mins: [i64; 4],
        maxs: [i64; 4],
        budget: i64,
        threshold_bp: i64,
    ) -> SurebetAllocInput {
        SurebetAllocInput {
            n,
            has_partial_limit: 0,
            has_forced: 0,
            has_proof_deadline: 0,
            has_deadline: 1,
            num,
            den,
            steps,
            mins,
            maxs,
            budget,
            threshold_bp,
            partial_limit: 0,
            forced: [0, 1, 2, 3],
            budget_steps: 1_000_000,
            deadline_remaining_ns: 30_000_000_000,
            proof_remaining_ns: 0,
        }
    }

    #[test]
    fn test_plan_table_cents_2way() {
        // 2.20 = 11/5, 2.00 = 2/1, budget=10000, thr=100 -> [4760, 5236], z=476
        let inp = make_input(
            2,
            [11, 2, 0, 0],
            [5, 1, 0, 0],
            [1, 1, 0, 0],
            [100, 100, 0, 0],
            [100_000, 100_000, 0, 0],
            10_000,
            100,
        );
        let (rc, out) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(out.found, 1);
        assert_eq!(&out.stakes[..2], &[4760, 5236]);
        assert_eq!(out.best_z, 476);
        assert_eq!(out.partial_rejected, 0);
    }

    #[test]
    fn test_4way_forced_partial_limit() {
        // Matches tests_allocation.py:151-157:
        // prices4 = (4.10, 4.90, 4.75, 4.20) = (41/10, 49/10, 19/4, 21/5)
        // steps=[1,3,2,11], mins=[108,90,94,110], maxs=[123,123,124,132], budget=461, thr=50, plim=332, forced=[3,1,0,2]
        let mut inp = make_input(
            4,
            [41, 49, 19, 21],
            [10, 10, 4, 5],
            [1, 3, 2, 11],
            [108, 90, 94, 110],
            [123, 123, 124, 132],
            461,
            50,
        );
        inp.has_partial_limit = 1;
        inp.partial_limit = 332;
        inp.has_forced = 1;
        inp.forced = [3, 1, 0, 2];
        let (rc, out) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(out.found, 1);
        // Verify solution satisfies all constraints
        let total: i64 = out.stakes.iter().sum();
        assert!(total <= 461);
        let partial = out.stakes[3] + out.stakes[1] + out.stakes[0];
        assert!(partial <= 332);
        assert!(out.best_z >= 1);
        assert!(10_000 * out.best_z >= 50 * total);
    }

    #[test]
    fn test_partial_limit_zero_is_valid_cap() {
        let mut inp = make_input(
            2,
            [11, 2, 0, 0],
            [5, 1, 0, 0],
            [1, 1, 0, 0],
            [100, 100, 0, 0],
            [160, 160, 0, 0],
            280,
            100,
        );
        inp.has_partial_limit = 1;
        inp.partial_limit = 0;
        let (rc, out) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc, SB_NONE);
        assert_eq!(out.found, 0);
        assert_eq!(out.partial_rejected, 1);
    }

    #[test]
    fn test_step_limit_and_deadlines() {
        let mut inp = make_input(
            2,
            [11, 2, 0, 0],
            [5, 1, 0, 0],
            [1, 1, 0, 0],
            [100, 100, 0, 0],
            [100_000, 100_000, 0, 0],
            10_000,
            100,
        );
        inp.budget_steps = 10;
        let (rc, out) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc, SB_STEP_LIMIT);
        assert_eq!(out.found, 0);
        assert_eq!(out.steps_done, 11);
        assert_eq!(out.steps_remaining, -1);

        // Proof deadline checked BEFORE search deadline at step 1024
        inp.budget_steps = 1_000_000;
        inp.has_proof_deadline = 1;
        inp.proof_remaining_ns = -1;
        inp.deadline_remaining_ns = -1;
        let (rc2, out2) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc2, SB_EXPIRED);
        assert_eq!(out2.steps_done, 1024);

        // Search deadline alone
        inp.has_proof_deadline = 0;
        inp.deadline_remaining_ns = -1;
        let (rc3, out3) = solve_grid_safe(&inp).unwrap();
        assert_eq!(rc3, SB_DEADLINE);
        assert_eq!(out3.steps_done, 1024);
    }

    #[test]
    fn test_overflow_returns_sb_overflow() {
        // Trigger i128 overflow in 10_000 * z (~10_000 * i64::MAX * i64::MAX / 4 > i128::MAX)
        let inp = make_input(
            2,
            [i64::MAX, i64::MAX, 0, 0],
            [1, 1, 0, 0],
            [1, 1, 0, 0],
            [i64::MAX / 4, i64::MAX / 4, 0, 0],
            [i64::MAX / 2, i64::MAX / 2, 0, 0],
            i64::MAX,
            100,
        );
        assert_eq!(solve_grid_safe(&inp).err(), Some(SB_OVERFLOW));
    }
}
