//! Kernel 2: Bit-exact Python `round(x, 2)`, `calc_stakes`, `_cents`, and `alternative`.
//!
//! Exact replicas of:
//! - `surebet/arbitrage.py::calc_stakes` (`L147-197`)
//! - `surebet/arbitrage.py::_cents` (`L200-226`)
//! - `surebet/arbitrage.py::alternative` (`L1093-1162`)

use crate::{
    ffi_guard, py_sum_f64, read_ref, slice_from_raw, uninit_slice_from_raw_mut, valid_price,
    write_uninit, SB_INVALID_ARG, SB_NONE, SB_OK, SB_OVERFLOW,
};

/// Upper bound on `total_stake` where `total_stake * 100.0` stays safely within exact
/// integer range without overflow or runaway cent-adjustment loops.
const MAX_SAFE_TOTAL_STAKE: f64 = 1e13;

/// 100% bit-exact replica of Python `round(x, 2)`:
/// exact IEEE-754 binary64 -> decimal round-half-to-even at `10^-2` -> nearest binary64,
/// preserving `-0.0` sign bit, NaN, and infinities.
#[inline]
pub fn round2(x: f64) -> f64 {
    if !x.is_finite() || x == 0.0 {
        return x;
    }
    let bits = x.to_bits();
    let sign = (bits >> 63) != 0;
    let abs_x = f64::from_bits(bits & 0x7FFF_FFFF_FFFF_FFFF);

    // Every binary64 with |x| >= 2^52 is already an exact integer (fractional part == 0).
    if abs_x >= 4_503_599_627_370_496.0 {
        return x;
    }

    let exp_bits = ((bits >> 52) & 0x7FF) as i32;
    // Subnormals (exp_bits == 0) and |x| < 2^-8 = 0.00390625 (< 0.005) always round to ±0.0.
    // Unbiased exponent = exp_bits - 1023; unbiased <= -9 => exp_bits <= 1014.
    if exp_bits <= 1014 {
        return if sign { -0.0 } else { 0.0 };
    }

    // Normal float with unbiased exponent in -8..=51:
    //   |x| = m * 2^e, where m in [2^52, 2^53), e = exp_bits - 1023 - 52 in [-60, -1].
    // Therefore shift = -e is in 1..=60, and 100 * |x| = (m * 100) / 2^shift EXACTLY.
    // Note: m < 2^53 and 100 < 2^7 => m * 100 < 2^60, fits in u64 with zero overflow!
    let mantissa: u64 = (1_u64 << 52) | (bits & ((1_u64 << 52) - 1));
    let shift: u32 = (1075 - exp_bits) as u32; // 1..=60
    let scaled: u64 = mantissa * 100;

    let quot = scaled >> shift;
    let rem = scaled & ((1_u64 << shift) - 1);
    let half = 1_u64 << (shift - 1);

    let round_up = rem > half || (rem == half && (quot & 1) == 1);
    let cents = if round_up { quot + 1 } else { quot };

    if cents == 0 {
        return if sign { -0.0 } else { 0.0 };
    }

    // For cents <= 2^53, both `cents as f64` and `100.0` are exact binary64 floats,
    // so IEEE-754 division `cents as f64 / 100.0` is mathematically guaranteed to yield
    // the exact nearest binary64 (ties-to-even) to the decimal rational `cents / 100`.
    let res = if cents <= (1_u64 << 53) {
        (cents as f64) / 100.0
    } else {
        // Rare path: 9.007e13 < |x| < 4.503e15 (cents in (2^53, 100*2^52]).
        // Format exact decimal string on stack and parse via std's exact Eisel-Lemire parser.
        decimal_cents_to_f64(cents)
    };

    if sign {
        -res
    } else {
        res
    }
}

/// Converts exact integer `cents` (`> 2^53`) to the correctly rounded binary64 float
/// representing `cents / 100` without heap allocation.
#[cold]
fn decimal_cents_to_f64(cents: u64) -> f64 {
    let whole = cents / 100;
    let frac = cents % 100;
    let mut buf = [0_u8; 32];
    let mut pos = buf.len();

    // Two fractional digits
    pos -= 1;
    buf[pos] = b'0' + (frac % 10) as u8;
    pos -= 1;
    buf[pos] = b'0' + (frac / 10) as u8;
    pos -= 1;
    buf[pos] = b'.';

    let mut w = whole;
    if w == 0 {
        pos -= 1;
        buf[pos] = b'0';
    } else {
        while w > 0 {
            pos -= 1;
            buf[pos] = b'0' + (w % 10) as u8;
            w /= 10;
        }
    }

    // SAFETY: `buf[pos..]` contains only ASCII digits and '.'.
    let s = std::str::from_utf8(&buf[pos..]).unwrap_or("0.0");
    s.parse::<f64>().unwrap_or((cents as f64) / 100.0)
}

#[inline]
fn sum_f64(xs: &[f64]) -> f64 {
    py_sum_f64(xs.iter().copied())
}

#[inline]
fn sure_val(stakes: &[f64], prices: &[f64]) -> f64 {
    let mut min_pay = f64::INFINITY;
    for (&x, &p) in stakes.iter().zip(prices.iter()) {
        let pay = x * p;
        if pay < min_pay {
            min_pay = pay;
        }
    }
    min_pay - sum_f64(stakes)
}

/// Exact replica of `surebet/arbitrage.py::_cents` (`L200-226`) in place on `out`.
fn cents_in_place(out: &mut [f64], total: f64, prices: &[f64]) -> Result<(), i32> {
    for s in out.iter_mut() {
        *s = round2(*s);
    }
    let units_f = (total * 100.0).round_ties_even();
    if !units_f.is_finite() || units_f.abs() > 9e15 {
        return Err(SB_OVERFLOW);
    }
    let units = units_f as i64;
    if units <= 0 {
        return Ok(());
    }
    for &s in out.iter() {
        let sc = (s * 100.0).round_ties_even();
        if !sc.is_finite() || sc.abs() > 9e15 {
            return Err(SB_OVERFLOW);
        }
        if (sc as i64) < 0 {
            return Ok(());
        }
    }
    let have_f = (sum_f64(out) * 100.0).round_ties_even();
    if !have_f.is_finite() || have_f.abs() > 9e15 {
        return Err(SB_OVERFLOW);
    }
    let mut have = have_f as i64;
    let n = out.len();

    // Missing cents -> add 0.01 to leg with minimum payout (ties -> lowest index)
    while have < units {
        let mut best_i = 0_usize;
        let mut best_pay = out[0] * prices[0];
        for k in 1..n {
            let pay = out[k] * prices[k];
            if pay < best_pay {
                best_pay = pay;
                best_i = k;
            }
        }
        out[best_i] = round2(out[best_i] + 0.01);
        have += 1;
    }

    // Excess cents -> subtract 0.01 from leg with maximum payout > 0.01 (ties -> lowest index)
    while have > units && n > 1 {
        let mut best_i: Option<usize> = None;
        let mut best_pay = f64::NEG_INFINITY;
        for k in 0..n {
            if out[k] > 0.01 {
                let pay = out[k] * prices[k];
                if best_i.is_none() || pay > best_pay {
                    best_pay = pay;
                    best_i = Some(k);
                }
            }
        }
        let Some(i) = best_i else {
            break;
        };
        out[i] = round2(out[i] - 0.01);
        have -= 1;
    }

    // Lift any leg <= 0.0 to 0.01 by taking 0.01 from max-payout leg > 0.01 (ties -> lowest index)
    for i in 0..n {
        if out[i] <= 0.0 {
            let mut best_j: Option<usize> = None;
            let mut best_pay = f64::NEG_INFINITY;
            for k in 0..n {
                if out[k] > 0.01 {
                    let pay = out[k] * prices[k];
                    if best_j.is_none() || pay > best_pay {
                        best_pay = pay;
                        best_j = Some(k);
                    }
                }
            }
            let Some(j) = best_j else {
                break;
            };
            out[i] = 0.01;
            out[j] = round2(out[j] - 0.01);
        }
    }

    Ok(())
}

/// Safe Rust exact replica of `surebet/arbitrage.py::calc_stakes` (`L147-197`).
/// Writes rounded stakes into `out_stakes` (must have `out_stakes.len() == prices.len()`).
pub fn calc_stakes_into(
    prices: &[f64],
    total_stake_raw: f64,
    round_to: f64,
    out_stakes: &mut [f64],
) -> Result<f64, i32> {
    let n = prices.len();
    if n == 0 || out_stakes.len() != n {
        return Err(SB_INVALID_ARG);
    }
    for &p in prices {
        if !valid_price(p) {
            return Err(SB_INVALID_ARG);
        }
    }
    if !total_stake_raw.is_finite()
        || total_stake_raw <= 0.0
        || !round_to.is_finite()
        || round_to < 0.0
    {
        return Err(SB_INVALID_ARG);
    }
    let total_stake = round2(total_stake_raw);
    if total_stake <= 0.0 || total_stake < round2((n as f64) * 0.01) {
        return Err(SB_INVALID_ARG);
    }
    if total_stake > MAX_SAFE_TOTAL_STAKE {
        return Err(SB_OVERFLOW);
    }

    // Exact replica of Python `sum(1 / p for p in prices)`
    let inv_sum = py_sum_f64(prices.iter().map(|&p| 1.0 / p));
    if !inv_sum.is_finite() || inv_sum <= 0.0 {
        return Err(SB_OVERFLOW);
    }
    let mut profit_pct = (1.0 / inv_sum - 1.0) * 100.0;
    if !profit_pct.is_finite() {
        return Err(SB_OVERFLOW);
    }
    let gain = total_stake * profit_pct / 100.0;

    // Fast zero-allocation stack path for n <= 10 (covers all step-rounding cases & 2..4-leg markets)
    if n <= 10 {
        let mut exact = [0.0_f64; 10];
        let mut stakes = [0.0_f64; 10];
        for i in 0..n {
            let e = total_stake * (1.0 / prices[i]) / inv_sum;
            exact[i] = e;
            stakes[i] = e;
        }

        if round_to != 0.0 {
            let trial_steps = [round_to, round_to / 2.0, round_to / 10.0];
            for &step in &trial_steps {
                if !exact[..n].iter().all(|&x| x >= step) {
                    continue;
                }
                let mut base0 = [0.0_f64; 10];
                let mut base1 = [0.0_f64; 10];
                for k in 0..n {
                    let fl = (exact[k] / step + 1e-9).floor();
                    base0[k] = round2(fl * step);
                    base1[k] = round2((fl + 1.0) * step);
                }

                let combos = 1_u32 << n;
                let mut has_best = false;
                let mut best_sure = f64::NEG_INFINITY;
                let mut best_c = [0.0_f64; 10];
                let mut cand = [0.0_f64; 10];

                // Exact lexicographic order matching `itertools.product((0, 1), repeat=n)`:
                // leg k gets bit (n - 1 - k).
                for mask in 0..combos {
                    for k in 0..n {
                        let up = ((mask >> (n - 1 - k)) & 1) != 0;
                        cand[k] = if up { base1[k] } else { base0[k] };
                    }
                    let c_sum = sum_f64(&cand[..n]);
                    if (c_sum - total_stake).abs() < 1e-6 {
                        let s = sure_val(&cand[..n], prices);
                        if !has_best || s > best_sure {
                            has_best = true;
                            best_sure = s;
                            best_c[..n].copy_from_slice(&cand[..n]);
                        }
                    }
                }

                if has_best && best_sure >= 0.0 && best_sure >= 0.5 * gain - 1e-9 {
                    stakes[..n].copy_from_slice(&best_c[..n]);
                    break;
                }
            }
        }

        for s in &mut stakes[..n] {
            *s = round2(*s);
        }
        cents_in_place(&mut stakes[..n], total_stake, prices)?;
        if stakes[..n] != exact[..n] {
            let s_total = sum_f64(&stakes[..n]);
            profit_pct = sure_val(&stakes[..n], prices) / s_total * 100.0;
        }
        out_stakes.copy_from_slice(&stakes[..n]);
        return Ok(profit_pct);
    }

    // General path for n > 10 (Python skips step loop when len(exact) > 10)
    let mut exact = vec![0.0_f64; n];
    for i in 0..n {
        exact[i] = total_stake * (1.0 / prices[i]) / inv_sum;
        out_stakes[i] = round2(exact[i]);
    }
    cents_in_place(out_stakes, total_stake, prices)?;
    if out_stakes != exact.as_slice() {
        let s_total = sum_f64(out_stakes);
        profit_pct = sure_val(out_stakes, prices) / s_total * 100.0;
    }
    Ok(profit_pct)
}

/// FFI entrypoint for `surebet_calc_stakes`.
///
/// # Safety
/// `prices` must point to `n` valid `f64`s, `out_profit_pct` to 1 writable `f64`,
/// and `out_stakes` to `n` writable `f64`s.
#[no_mangle]
pub unsafe extern "C" fn surebet_calc_stakes(
    prices: *const f64,
    n: u32,
    total_stake: f64,
    round_to: f64,
    out_profit_pct: *mut f64,
    out_stakes: *mut f64,
) -> i32 {
    ffi_guard(|| {
        if n == 0 {
            return SB_INVALID_ARG;
        }
        let n_usize = n as usize;
        // SAFETY: validated inside slice_from_raw / write_uninit / uninit_slice_from_raw_mut.
        let price_slice = match unsafe { slice_from_raw(prices, n_usize) } {
            Ok(s) => s,
            Err(rc) => return rc,
        };
        let profit_ref = match unsafe { write_uninit(out_profit_pct) } {
            Ok(r) => r,
            Err(rc) => return rc,
        };
        let stakes_uninit = match unsafe { uninit_slice_from_raw_mut(out_stakes, n_usize) } {
            Ok(s) => s,
            Err(rc) => return rc,
        };
        if n_usize <= 10 {
            let mut tmp = [0.0_f64; 10];
            match calc_stakes_into(price_slice, total_stake, round_to, &mut tmp[..n_usize]) {
                Ok(profit) => {
                    profit_ref.write(profit);
                    for (dst, &val) in stakes_uninit.iter_mut().zip(&tmp[..n_usize]) {
                        dst.write(val);
                    }
                    SB_OK
                }
                Err(rc) => rc,
            }
        } else {
            let mut tmp = vec![0.0_f64; n_usize];
            match calc_stakes_into(price_slice, total_stake, round_to, &mut tmp) {
                Ok(profit) => {
                    profit_ref.write(profit);
                    for (dst, &val) in stakes_uninit.iter_mut().zip(&tmp) {
                        dst.write(val);
                    }
                    SB_OK
                }
                Err(rc) => rc,
            }
        }
    })
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetAltParams {
    pub total_stake: f64,
    pub round_to: f64,
    pub min_profit: f64,
    pub max_profit: f64,
    pub cand_offsets: [u32; 5],
    pub top_cand_idx: [i32; 4],
    pub n_legs: u32,
    pub duplicate_top: u8,
    pub _pad: [u8; 7],
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct SurebetAltOutput {
    pub best_cand_idx: [u32; 4],
    pub profit_pct: f64,
    pub stakes: [f64; 4],
    pub found: u8,
    pub _pad: [u8; 7],
}

#[inline]
fn families_ok(fams: &[u32], n_legs: usize, duplicate_top: bool) -> bool {
    if duplicate_top {
        for i in 0..n_legs {
            for j in (i + 1)..n_legs {
                if fams[i] == fams[j] {
                    return false;
                }
            }
        }
        true
    } else {
        let first = fams[0];
        for &f in &fams[1..n_legs] {
            if f != first {
                return true;
            }
        }
        false
    }
}

/// Safe Rust exact replica of `surebet/arbitrage.py::alternative` (`L1137-1154`) combo search.
pub fn find_alternative_safe(
    params: &SurebetAltParams,
    cand_prices: &[f64],
    cand_family_ids: &[u32],
) -> Result<(i32, SurebetAltOutput), i32> {
    let n_legs = params.n_legs as usize;
    if !(2..=4).contains(&n_legs) {
        return Err(SB_INVALID_ARG);
    }
    if !params.total_stake.is_finite()
        || !params.round_to.is_finite()
        || params.round_to < 0.0
        || params.min_profit.is_nan()
        || params.max_profit.is_nan()
    {
        return Err(SB_INVALID_ARG);
    }
    if params.total_stake < 0.04 {
        return Ok((SB_NONE, SurebetAltOutput::default()));
    }

    // Validate CSR offsets for n_legs
    let mut counts = [0_usize; 4];
    let mut starts = [0_usize; 4];
    for l in 0..n_legs {
        let s = params.cand_offsets[l] as usize;
        let e = params.cand_offsets[l + 1] as usize;
        if e < s || e > cand_prices.len() || e > cand_family_ids.len() {
            return Err(SB_INVALID_ARG);
        }
        starts[l] = s;
        counts[l] = e - s;
        let top_i = params.top_cand_idx[l];
        if top_i < -1 || (top_i >= 0 && (top_i as usize) >= counts[l]) {
            return Err(SB_INVALID_ARG);
        }
        for &p in &cand_prices[s..e] {
            if !valid_price(p) {
                return Err(SB_INVALID_ARG);
            }
        }
    }

    // If any leg has 0 candidates -> no alternative possible
    if counts[..n_legs].contains(&0) {
        return Ok((SB_NONE, SurebetAltOutput::default()));
    }

    let duplicate_top = params.duplicate_top != 0;
    let has_top_sig = params.top_cand_idx[..n_legs].iter().all(|&idx| idx >= 0);

    // Prepare 4-level bounds (unused legs iterate 0..1)
    let c0 = counts[0];
    let c1 = counts[1];
    let c2 = if n_legs >= 3 { counts[2] } else { 1 };
    let c3 = if n_legs >= 4 { counts[3] } else { 1 };

    let mut best_found = false;
    let mut best_profit = f64::NEG_INFINITY;
    let mut best_idx = [0_u32; 4];
    let mut best_stakes = [0.0_f64; 4];

    let mut combo_prices = [0.0_f64; 4];
    let mut combo_fams = [0_u32; 4];
    let mut tmp_stakes = [0.0_f64; 4];

    for i0 in 0..c0 {
        let g0 = starts[0] + i0;
        combo_prices[0] = cand_prices[g0];
        combo_fams[0] = cand_family_ids[g0];
        for i1 in 0..c1 {
            let g1 = starts[1] + i1;
            combo_prices[1] = cand_prices[g1];
            combo_fams[1] = cand_family_ids[g1];
            for i2 in 0..c2 {
                if n_legs >= 3 {
                    let g2 = starts[2] + i2;
                    combo_prices[2] = cand_prices[g2];
                    combo_fams[2] = cand_family_ids[g2];
                }
                for i3 in 0..c3 {
                    if n_legs >= 4 {
                        let g3 = starts[3] + i3;
                        combo_prices[3] = cand_prices[g3];
                        combo_fams[3] = cand_family_ids[g3];
                    }

                    if !families_ok(&combo_fams, n_legs, duplicate_top) {
                        continue;
                    }

                    if has_top_sig {
                        let local = [i0 as i32, i1 as i32, i2 as i32, i3 as i32];
                        let is_top = (0..n_legs).all(|l| local[l] == params.top_cand_idx[l]);
                        if is_top {
                            continue;
                        }
                    }

                    // Exact Python check: `inv = sum(1 / p for p in prices); if inv >= 1: continue`
                    let inv = py_sum_f64(combo_prices[..n_legs].iter().map(|&p| 1.0 / p));
                    if inv >= 1.0 {
                        continue;
                    }

                    // Safe upper-bound prefilter: actual rounded profit <= theoretical (1/inv - 1)*100.
                    // Relative + absolute margin prevents false pruning even at giant odds (~1e16).
                    let theo = (1.0 / inv - 1.0) * 100.0;
                    let margin = 1e-6 + 1e-9 * (theo.abs() + 100.0);
                    if theo + margin < params.min_profit
                        || (best_found && theo + margin < best_profit)
                    {
                        continue;
                    }

                    let profit = calc_stakes_into(
                        &combo_prices[..n_legs],
                        params.total_stake,
                        params.round_to,
                        &mut tmp_stakes[..n_legs],
                    )?;

                    if profit.is_finite()
                        && profit > 0.0
                        && profit >= params.min_profit
                        && profit <= params.max_profit
                        && (!best_found || profit > best_profit)
                    {
                        best_found = true;
                        best_profit = profit;
                        best_idx = [
                            i0 as u32,
                            i1 as u32,
                            if n_legs >= 3 { i2 as u32 } else { 0 },
                            if n_legs >= 4 { i3 as u32 } else { 0 },
                        ];
                        best_stakes = [0.0; 4];
                        best_stakes[..n_legs].copy_from_slice(&tmp_stakes[..n_legs]);
                    }
                }
            }
        }
    }

    if best_found {
        Ok((
            SB_OK,
            SurebetAltOutput {
                best_cand_idx: best_idx,
                profit_pct: best_profit,
                stakes: best_stakes,
                found: 1,
                _pad: [0; 7],
            },
        ))
    } else {
        Ok((SB_NONE, SurebetAltOutput::default()))
    }
}

/// FFI entrypoint for `surebet_find_alternative`.
///
/// # Safety
/// `params` and `out` must be valid aligned pointers; `cand_prices` and `cand_family_ids`
/// must point to at least `params.cand_offsets[params.n_legs]` elements.
#[no_mangle]
pub unsafe extern "C" fn surebet_find_alternative(
    params: *const SurebetAltParams,
    cand_prices: *const f64,
    cand_family_ids: *const u32,
    out: *mut SurebetAltOutput,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: validated inside read_ref / write_uninit / slice_from_raw.
        let p = match unsafe { read_ref(params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let out_ref = match unsafe { write_uninit(out) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let n_legs = p.n_legs as usize;
        if !(2..=4).contains(&n_legs) {
            out_ref.write(SurebetAltOutput::default());
            return SB_INVALID_ARG;
        }
        let total_cands = p.cand_offsets[n_legs] as usize;
        let prices_slice = match unsafe { slice_from_raw(cand_prices, total_cands) } {
            Ok(s) => s,
            Err(rc) => {
                out_ref.write(SurebetAltOutput::default());
                return rc;
            }
        };
        let fams_slice = match unsafe { slice_from_raw(cand_family_ids, total_cands) } {
            Ok(s) => s,
            Err(rc) => {
                out_ref.write(SurebetAltOutput::default());
                return rc;
            }
        };
        match find_alternative_safe(p, prices_slice, fams_slice) {
            Ok((rc, res)) => {
                out_ref.write(res);
                rc
            }
            Err(rc) => {
                out_ref.write(SurebetAltOutput::default());
                rc
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_round2_python_parity_edge_cases() {
        // Famous IEEE-754 decimal round-half-to-even cases in Python:
        assert_eq!(round2(2.675).to_bits(), 2.67_f64.to_bits());
        assert_eq!(round2(2.685).to_bits(), 2.69_f64.to_bits());
        assert_eq!(round2(0.125).to_bits(), 0.12_f64.to_bits());
        assert_eq!(round2(0.375).to_bits(), 0.38_f64.to_bits());
        assert_eq!(round2(0.625).to_bits(), 0.62_f64.to_bits());
        assert_eq!(round2(0.875).to_bits(), 0.88_f64.to_bits());
        assert_eq!(round2(1.005).to_bits(), 1.0_f64.to_bits()); // 1.005 in f64 is 1.00499999999999989...
        assert_eq!(round2(1.015).to_bits(), 1.01_f64.to_bits());
        assert_eq!(round2(1.025).to_bits(), 1.02_f64.to_bits());
        assert_eq!(round2(1.035).to_bits(), 1.03_f64.to_bits());
        assert_eq!(round2(1.045).to_bits(), 1.04_f64.to_bits());
        assert_eq!(round2(1.055).to_bits(), 1.05_f64.to_bits());
        assert_eq!(round2(1.065).to_bits(), 1.06_f64.to_bits());
        assert_eq!(round2(1.075).to_bits(), 1.07_f64.to_bits());
        assert_eq!(round2(1.085).to_bits(), 1.08_f64.to_bits());
        assert_eq!(round2(1.095).to_bits(), 1.09_f64.to_bits());
        assert_eq!(round2(1.105).to_bits(), 1.1_f64.to_bits());
        assert_eq!(round2(1.115).to_bits(), 1.11_f64.to_bits());
        assert_eq!(round2(1.125).to_bits(), 1.12_f64.to_bits());
        assert_eq!(round2(1.135).to_bits(), 1.14_f64.to_bits());
        // Signed zero preservation
        assert_eq!(round2(-0.0).to_bits(), (-0.0_f64).to_bits());
        assert_eq!(round2(-0.001).to_bits(), (-0.0_f64).to_bits());
        assert_eq!(round2(-0.005).to_bits(), (-0.01_f64).to_bits());
        assert_eq!(round2(0.004).to_bits(), 0.0_f64.to_bits());
        assert_eq!(round2(f64::MIN_POSITIVE).to_bits(), 0.0_f64.to_bits());
        assert_eq!(round2(-f64::MIN_POSITIVE).to_bits(), (-0.0_f64).to_bits());
        // Exact dyadic 0.005 cannot be represented; nearest binary64 above 0.005 is > 0.005
        assert_eq!(round2(0.005).to_bits(), 0.01_f64.to_bits());
        // Large floats (>= 2^52 and > 2^53/100)
        assert_eq!(round2(4_503_599_627_370_496.0), 4_503_599_627_370_496.0);
        assert_eq!(round2(90_071_992_547_409.94), 90_071_992_547_409.94);
        assert!(round2(f64::NAN).is_nan());
        assert_eq!(round2(f64::INFINITY), f64::INFINITY);
        assert_eq!(round2(f64::NEG_INFINITY), f64::NEG_INFINITY);
    }

    #[test]
    fn test_calc_stakes_historical_regressions() {
        let mut stakes = [0.0; 2];
        let p1 = calc_stakes_into(&[2.375, 1.86], 100.0, 0.0, &mut stakes).unwrap();
        assert_eq!(stakes, [43.92, 56.08]);
        assert!(p1 > 0.0);

        let p2 = calc_stakes_into(&[2.2, 2.73], 100.0, 0.0, &mut stakes).unwrap();
        assert_eq!(round2(p2), 21.81);
        assert_eq!(stakes, [55.38, 44.62]);

        let p3 = calc_stakes_into(&[1.5333, 3.35], 100.0, 1.0, &mut stakes).unwrap();
        assert_eq!(stakes, [68.0, 32.0]);
        assert!((p3 - 4.26).abs() < 0.01);

        let p4 = calc_stakes_into(&[1.8, 2.625], 100.0, 1.0, &mut stakes).unwrap();
        assert_eq!(stakes, [59.0, 41.0]);
        assert!(p4 > 0.0);

        // Small total_stake 0.03 -> [0.01, 0.02] or [0.02, 0.01]
        let _ = calc_stakes_into(&[2.0, 2.0], 0.03, 0.0, &mut stakes).unwrap();
        assert_eq!(stakes, [0.02, 0.01]);

        // Invalid inputs
        assert_eq!(
            calc_stakes_into(&[1.0, 2.0], 100.0, 0.0, &mut stakes),
            Err(SB_INVALID_ARG)
        );
        assert_eq!(
            calc_stakes_into(&[2.0, 2.0], 0.004, 0.0, &mut stakes),
            Err(SB_INVALID_ARG)
        );
    }

    #[test]
    fn test_calc_stakes_12way_neumaier_bit_exact() {
        // Regression matching CPython 3.12+ Neumaier float sum on 12 * 0.01 == 0.12
        let prices = [
            7.393, 7.6359, 15.38, 10.72, 9.97, 7.9931, 6.22, 15.9955, 23.478, 23.4892, 23.3712,
            4.84,
        ];
        let mut stakes = [0.0; 12];
        let profit = calc_stakes_into(&prices, 0.12, 0.0, &mut stakes).unwrap();
        assert_eq!(stakes, [0.01; 12]);
        assert_eq!(profit.to_bits(), (-59.66666666666667_f64).to_bits());
    }

    #[test]
    fn test_find_alternative_duplicate_3way() {
        // Matches arbitrage_alt_tests.py:63-66:
        // ("home", "Bet365", 3.46), ("home", "Stake", 3.19)
        // ("draw", "Bet365", 3.53), ("draw", "Stake", 3.34)
        // ("away", "Pinnacle", 3.60)
        // total=25, round_to=1, duplicate_top=1 -> profit_pct rounded == 12.96
        let params = SurebetAltParams {
            total_stake: 25.0,
            round_to: 1.0,
            min_profit: 0.0,
            max_profit: f64::INFINITY,
            cand_offsets: [0, 2, 4, 5, 5],
            top_cand_idx: [0, 0, 0, -1],
            n_legs: 3,
            duplicate_top: 1,
            _pad: [0; 7],
        };
        let prices = [3.46, 3.19, 3.53, 3.34, 3.60];
        let fams = [1, 2, 1, 2, 3];
        let (rc, out) = find_alternative_safe(&params, &prices, &fams).unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(out.found, 1);
        assert_eq!(round2(out.profit_pct), 12.96);
        // Must pick 3 distinct families
        let chosen_fams = [
            fams[out.best_cand_idx[0] as usize],
            fams[2 + out.best_cand_idx[1] as usize],
            fams[4 + out.best_cand_idx[2] as usize],
        ];
        assert_ne!(chosen_fams[0], chosen_fams[1]);
        assert_ne!(chosen_fams[0], chosen_fams[2]);
        assert_ne!(chosen_fams[1], chosen_fams[2]);
    }
}
