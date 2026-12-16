//! Kernel 2: Bit-exact Python `round(x, 2)`, `calc_stakes`, `_cents`, and `alternative`.
//!
//! Exact replicas of:
//! - `surebet/arbitrage.py::calc_stakes` (`L147-197`)
//! - `surebet/arbitrage.py::_cents` (`L200-226`)
//! - `surebet/arbitrage.py::alternative` (`L1093-1162`)

use std::cmp::Ordering;
use std::fmt::Write as _;

use crate::{
    ffi_guard, py_sum_f64, read_ref, slice_from_raw, uninit_slice_from_raw_mut, valid_price,
    write_uninit, SB_INVALID_ARG, SB_NONE, SB_OK, SB_OVERFLOW,
};

/// Upper bound on `total_stake` where `total_stake * 100.0` stays safely within exact
/// integer range without overflow or runaway cent-adjustment loops.
const MAX_SAFE_TOTAL_STAKE: f64 = 1e13;

/// Exclusive upper bound `10^28` matching Python `decimal.Decimal` default precision (`prec=28`).
/// Any intermediate product or scale-aligned operand `>= 10^28` returns `Err(SB_OVERFLOW)` so
/// Python callers transparently fall back to exact `decimal.Decimal`.
const TEN_POW_28: u128 = 10_000_000_000_000_000_000_000_000_000;

/// Exact powers of 10 in `u128` for exponents `0..=28`.
const POW10_U128: [u128; 29] = [
    1,
    10,
    100,
    1_000,
    10_000,
    100_000,
    1_000_000,
    10_000_000,
    100_000_000,
    1_000_000_000,
    10_000_000_000,
    100_000_000_000,
    1_000_000_000_000,
    10_000_000_000_000,
    100_000_000_000_000,
    1_000_000_000_000_000,
    10_000_000_000_000_000,
    100_000_000_000_000_000,
    1_000_000_000_000_000_000,
    10_000_000_000_000_000_000,
    100_000_000_000_000_000_000,
    1_000_000_000_000_000_000_000,
    10_000_000_000_000_000_000_000,
    100_000_000_000_000_000_000_000,
    1_000_000_000_000_000_000_000_000,
    10_000_000_000_000_000_000_000_000,
    100_000_000_000_000_000_000_000_000,
    1_000_000_000_000_000_000_000_000_000,
    10_000_000_000_000_000_000_000_000_000,
];

/// Exact powers of 10 in `f64` for exponents `0..=22` (`5^22 < 2^53`, exact in binary64).
const POW10_F64: [f64; 23] = [
    1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16,
    1e17, 1e18, 1e19, 1e20, 1e21, 1e22,
];

/// Zero-allocation stack byte buffer for formatting shortest floats and exact decimals.
struct StackBuf<const N: usize> {
    buf: [u8; N],
    len: usize,
}

impl<const N: usize> StackBuf<N> {
    #[inline]
    fn new() -> Self {
        Self {
            buf: [0_u8; N],
            len: 0,
        }
    }

    #[inline]
    fn as_bytes(&self) -> &[u8] {
        &self.buf[..self.len]
    }
}

impl<const N: usize> std::fmt::Write for StackBuf<N> {
    #[inline]
    fn write_str(&mut self, s: &str) -> std::fmt::Result {
        let bytes = s.as_bytes();
        if self.len + bytes.len() > N {
            return Err(std::fmt::Error);
        }
        self.buf[self.len..self.len + bytes.len()].copy_from_slice(bytes);
        self.len += bytes.len();
        Ok(())
    }
}

/// Exact positive decimal `mant * 10^exp` matching Python `Decimal(str(p))`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Dec {
    mant: u64,
    exp: i32,
}

/// Exact signed decimal `mant * 10^exp` with `|mant| < 10^28`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SignedDec {
    mant: i128,
    exp: i32,
}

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

/// Converts a finite positive price `p > 1.0` to its exact shortest-round-trip decimal
/// `mant * 10^exp`, matching Python `Decimal(str(p))`.
#[inline]
fn f64_to_dec(p: f64) -> Result<Dec, i32> {
    // Fast path for typical bookmaker odds (1 < p < 1e9 with <= 4 fractional digits):
    // Since ulp(p) <= 2^-23 < 1.2e-7 << 1e-4, at most one multiple of 10^-4 lies inside
    // p's binary64 rounding interval, and no shorter decimal can differ from it -> exact
    // numerical parity with Python `Decimal(str(p))`.
    if p > 1.0 && p < 1e9 {
        let k = (p * 10_000.0).round_ties_even() as u64;
        if (k as f64) / 10_000.0 == p {
            return Ok(Dec { mant: k, exp: -4 });
        }
    }
    f64_to_dec_slow(p)
}

/// Tests whether the exact dyadic value of positive normal `f64` `p` equals
/// `(odd_mid_num / 2) * 10^exp` (where `odd_mid_num` is odd, i.e., `2*m ± 1`).
#[cold]
fn is_exact_halfway_tie(p: f64, odd_mid_num: u128, exp: i32) -> bool {
    let bits = p.to_bits();
    let exp_bits = ((bits >> 52) & 0x7FF) as i32;
    if exp_bits == 0 || exp_bits == 0x7FF {
        return false;
    }
    let m2: u64 = (1_u64 << 52) | (bits & ((1_u64 << 52) - 1));
    let tz = m2.trailing_zeros();
    let odd_m2 = u128::from(m2 >> tz);
    let e2_norm = (exp_bits - 1023 - 52) + (tz as i32);
    // Exact dyadic `p = odd_m2 * 2^e2_norm` vs `odd_mid_num * 5^exp * 2^(exp - 1)`:
    // By unique factorization, the powers of 2 must match first.
    if e2_norm != exp - 1 {
        return false;
    }
    if exp >= 0 {
        // Need `odd_m2 == odd_mid_num * 5^exp`; 5^23 > 2^53 > odd_m2.
        if exp > 22 {
            return false;
        }
        let p5 = 5_u128.pow(exp as u32);
        odd_mid_num.checked_mul(p5) == Some(odd_m2)
    } else {
        // Need `odd_m2 * 5^(-exp) == odd_mid_num`; 5^26 > 2 * 10^17 > odd_mid_num.
        let neg_exp = (-exp) as u32;
        if neg_exp > 25 {
            return false;
        }
        let p5 = 5_u128.pow(neg_exp);
        odd_m2.checked_mul(p5) == Some(odd_mid_num)
    }
}

#[cold]
fn f64_to_dec_slow(p: f64) -> Result<Dec, i32> {
    if !p.is_finite() || p <= 0.0 {
        return Err(SB_INVALID_ARG);
    }
    let mut sb = StackBuf::<32>::new();
    if write!(sb, "{p:e}").is_err() {
        return Err(SB_OVERFLOW);
    }
    let bytes = sb.as_bytes();
    let mut i = 0;
    let mut mant: u64 = 0;
    let mut seen_dot = false;
    let mut frac_digits: i32 = 0;
    let mut sig_digits: u32 = 0;

    while i < bytes.len() && bytes[i] != b'e' && bytes[i] != b'E' {
        let b = bytes[i];
        if b == b'.' {
            seen_dot = true;
        } else if b.is_ascii_digit() {
            sig_digits += 1;
            if sig_digits > 18 {
                return Err(SB_OVERFLOW);
            }
            mant = mant * 10 + u64::from(b - b'0');
            if seen_dot {
                frac_digits += 1;
            }
        } else {
            return Err(SB_OVERFLOW);
        }
        i += 1;
    }
    if i >= bytes.len() || sig_digits == 0 || mant == 0 {
        return Err(SB_OVERFLOW);
    }
    i += 1; // skip 'e'
    let mut exp_neg = false;
    if i < bytes.len() && (bytes[i] == b'-' || bytes[i] == b'+') {
        exp_neg = bytes[i] == b'-';
        i += 1;
    }
    if i >= bytes.len() {
        return Err(SB_OVERFLOW);
    }
    let mut e_val: i32 = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if !b.is_ascii_digit() {
            return Err(SB_OVERFLOW);
        }
        e_val = e_val
            .checked_mul(10)
            .and_then(|v| v.checked_add(i32::from(b - b'0')))
            .ok_or(SB_OVERFLOW)?;
        i += 1;
    }
    if exp_neg {
        e_val = -e_val;
    }
    let exp = e_val.checked_sub(frac_digits).ok_or(SB_OVERFLOW)?;
    if exp.abs() > 100 || e_val.abs() > 100 {
        return Err(SB_OVERFLOW);
    }

    // Match CPython `dtoa` round-half-to-even tie-breaking on exact halfway dyadic floats
    // (Rust's `core::fmt::float` Dragon4 breaks exact ties half-up, e.g. 1167968612017314.25
    // prints as `...14.3` in Rust vs `...14.2` in CPython).
    if (mant & 1) == 1 {
        if mant > 1
            && is_exact_halfway_tie(p, 2 * u128::from(mant) - 1, exp)
            && format_dec_to_f64(false, u128::from(mant - 1), exp) == p
        {
            mant -= 1;
        } else if is_exact_halfway_tie(p, 2 * u128::from(mant) + 1, exp)
            && format_dec_to_f64(false, u128::from(mant + 1), exp) == p
        {
            mant += 1;
        }
    }

    Ok(Dec { mant, exp })
}

/// Converts a `round2`-rounded non-negative stake (`<= 2e13`) to exact integer cents (`exp = -2`).
#[inline]
fn stake_to_cents(s: f64) -> Result<u64, i32> {
    if !s.is_finite() || s < 0.0 {
        return Err(SB_OVERFLOW);
    }
    let sc = (s * 100.0).round_ties_even();
    if !sc.is_finite() || !(0.0..=9e15).contains(&sc) {
        return Err(SB_OVERFLOW);
    }
    Ok(sc as u64)
}

/// Returns the number of decimal digits in `v` for `1 <= v < 10^28` (in `1..=28`).
#[inline]
fn num_digits_u128(v: u128) -> u32 {
    debug_assert!(v > 0 && v < TEN_POW_28);
    let mut lo: usize = 1;
    let mut hi: usize = 28;
    while lo < hi {
        let mid = (lo + hi) >> 1;
        if v < POW10_U128[mid] {
            hi = mid;
        } else {
            lo = mid + 1;
        }
    }
    lo as u32
}

/// Exact overflow-free ordering of non-negative decimals `(a_mant * 10^a_exp)` vs
/// `(b_mant * 10^b_exp)` for `a_mant, b_mant < 10^28`.
#[inline]
fn cmp_pos_dec(a_mant: u128, a_exp: i32, b_mant: u128, b_exp: i32) -> Ordering {
    match (a_mant == 0, b_mant == 0) {
        (true, true) => return Ordering::Equal,
        (true, false) => return Ordering::Less,
        (false, true) => return Ordering::Greater,
        (false, false) => {}
    }
    if a_exp == b_exp {
        return a_mant.cmp(&b_mant);
    }
    let da = num_digits_u128(a_mant) as i32;
    let db = num_digits_u128(b_mant) as i32;
    let mag_a = (da - 1) + a_exp;
    let mag_b = (db - 1) + b_exp;
    match mag_a.cmp(&mag_b) {
        Ordering::Equal => {
            if a_exp > b_exp {
                let diff = (a_exp - b_exp) as usize;
                // Since mag_a == mag_b, da + diff == db <= 28 => a_mant * 10^diff < 10^28.
                (a_mant * POW10_U128[diff]).cmp(&b_mant)
            } else {
                let diff = (b_exp - a_exp) as usize;
                a_mant.cmp(&(b_mant * POW10_U128[diff]))
            }
        }
        ord => ord,
    }
}

/// Exact overflow-free ordering of two `SignedDec` values (`|mant| < 10^28`).
#[inline]
fn cmp_signed_dec(a: SignedDec, b: SignedDec) -> Ordering {
    let sa = a.mant.signum();
    let sb = b.mant.signum();
    match sa.cmp(&sb) {
        Ordering::Equal => {
            if sa == 0 {
                Ordering::Equal
            } else if sa > 0 {
                cmp_pos_dec(a.mant as u128, a.exp, b.mant as u128, b.exp)
            } else {
                // Both negative: larger magnitude is strictly smaller.
                cmp_pos_dec(b.mant.unsigned_abs(), b.exp, a.mant.unsigned_abs(), a.exp)
            }
        }
        ord => ord,
    }
}

/// Exact decimal worst-case net profit matching Python:
/// `min(Decimal(str(x)) * Decimal(str(p)) for x, p in zip(stakes, prices)) - sum(Decimal(str(x)))`.
///
/// Returns `(d_net, total_cents)` or `Err(SB_OVERFLOW)` whenever any intermediate product or
/// scale-aligned operand could reach `10^28` (where Python `Decimal(prec=28)` begins rounding).
#[inline]
fn sure_dec(stakes: &[f64], d_prices: &[Dec]) -> Result<(SignedDec, u64), i32> {
    let mut total_cents: u64 = 0;
    let mut has_min = false;
    let mut min_mant: u128 = 0;
    let mut min_exp: i32 = 0;

    for (&s, &dp) in stakes.iter().zip(d_prices.iter()) {
        let cents = stake_to_cents(s)?;
        total_cents = total_cents.checked_add(cents).ok_or(SB_OVERFLOW)?;
        if total_cents > 9_000_000_000_000_000 {
            return Err(SB_OVERFLOW);
        }

        let (pay_mant, pay_exp) = if cents == 0 {
            // `cents == 0` legs are included in `min_pay` with exact value 0, matching Python.
            (0_u128, -2_i32)
        } else {
            let prod = u128::from(cents)
                .checked_mul(u128::from(dp.mant))
                .ok_or(SB_OVERFLOW)?;
            if prod >= TEN_POW_28 {
                return Err(SB_OVERFLOW);
            }
            (prod, dp.exp - 2)
        };

        if !has_min || cmp_pos_dec(pay_mant, pay_exp, min_mant, min_exp) == Ordering::Less {
            has_min = true;
            min_mant = pay_mant;
            min_exp = pay_exp;
        }
    }

    if !has_min {
        return Err(SB_INVALID_ARG);
    }

    // `Decimal('0E+...') - Decimal(str(total))` == `-total` regardless of zero's exponent.
    if min_mant == 0 {
        return Ok((
            SignedDec {
                mant: -i128::from(total_cents),
                exp: -2,
            },
            total_cents,
        ));
    }

    let tot = u128::from(total_cents);
    let (pay_aligned, tot_aligned, common_exp) = if min_exp == -2 {
        (min_mant, tot, -2)
    } else if min_exp < -2 {
        let shift = (-2 - min_exp) as usize;
        if shift > 28 {
            return Err(SB_OVERFLOW);
        }
        let tot_a = tot.checked_mul(POW10_U128[shift]).ok_or(SB_OVERFLOW)?;
        if tot_a >= TEN_POW_28 {
            return Err(SB_OVERFLOW);
        }
        (min_mant, tot_a, min_exp)
    } else {
        let shift = (min_exp + 2) as usize;
        if shift > 28 {
            return Err(SB_OVERFLOW);
        }
        let pay_a = min_mant.checked_mul(POW10_U128[shift]).ok_or(SB_OVERFLOW)?;
        if pay_a >= TEN_POW_28 {
            return Err(SB_OVERFLOW);
        }
        (pay_a, tot, -2)
    };

    let net_mant = (pay_aligned as i128) - (tot_aligned as i128);
    Ok((
        SignedDec {
            mant: net_mant,
            exp: common_exp,
        },
        total_cents,
    ))
}

/// Formats `(-)?<abs_m>e<exp>` into a stack buffer and parses with Rust std's exact
/// correctly-rounded decimal-to-f64 parser (bit-identical to CPython `float(Decimal)`).
#[cold]
fn format_dec_to_f64(neg: bool, abs_m: u128, exp: i32) -> f64 {
    let mut sb = StackBuf::<64>::new();
    if neg {
        let _ = sb.write_str("-");
    }
    let _ = write!(sb, "{abs_m}e{exp}");
    // SAFETY: `sb` contains only ASCII digits, '-', and 'e'.
    let s = std::str::from_utf8(sb.as_bytes()).unwrap_or("0.0");
    s.parse::<f64>().unwrap_or(0.0)
}

/// Exact replica of Python `float(Decimal)` for `SignedDec` (`|mant| < 10^28`).
#[inline]
fn dec_to_f64(d: SignedDec) -> f64 {
    if d.mant == 0 {
        return 0.0;
    }
    let neg = d.mant < 0;
    let abs_m = d.mant.unsigned_abs();
    // Exact single-operation IEEE-754 fast path when both mantissa (<= 2^53) and 10^|exp| (|exp|<=22)
    // are exactly representable in binary64.
    if abs_m <= (1_u128 << 53) {
        if d.exp == 0 {
            let v = abs_m as f64;
            return if neg { -v } else { v };
        } else if d.exp < 0 && d.exp >= -22 {
            let v = (abs_m as f64) / POW10_F64[(-d.exp) as usize];
            return if neg { -v } else { v };
        } else if d.exp > 0 && d.exp <= 22 {
            let v = (abs_m as f64) * POW10_F64[d.exp as usize];
            return if neg { -v } else { v };
        }
    }
    format_dec_to_f64(neg, abs_m, d.exp)
}

/// Exact 28-significant-digit `ROUND_HALF_EVEN` integer long-division of
/// `(num / den) * 10^base_exp`, converted to binary64 via exact stack decimal parsing.
///
/// Preconditions: `1 <= num < 10^28`, `1 <= den <= 9e15`.
#[cold]
fn dec_div_28_to_f64(neg: bool, num: u128, den: u128, base_exp: i32) -> f64 {
    let d_num = num_digits_u128(num) as i32;
    let d_den = num_digits_u128(den) as i32;
    let k0 = d_num - d_den;

    // Exact leading-digit exponent `k` such that 10^k <= num/den < 10^(k+1).
    let ge_k0 = if k0 >= 0 {
        // d_den + k0 == d_num <= 28 => den * 10^k0 < 10^28.
        num >= den * POW10_U128[k0 as usize]
    } else {
        // d_num + (-k0) == d_den <= 16 => num * 10^(-k0) < 10^16.
        num * POW10_U128[(-k0) as usize] >= den
    };
    let k = if ge_k0 { k0 } else { k0 - 1 };

    // Since num < 10^28 and den >= 1, k <= 27, so shift = 27 - k is in 0..=43.
    let shift = (27 - k) as u32;
    let mut quot = num / den;
    let mut rem = num % den;

    // Scale remainder in chunks of up to 18 digits: rem < den <= 9e15 => rem * 10^18 < 10^34 < u128::MAX.
    let mut rem_shift = shift;
    while rem_shift > 0 {
        let chunk = if rem_shift > 18 { 18 } else { rem_shift };
        let p10 = POW10_U128[chunk as usize];
        let scaled = rem * p10;
        let q_part = scaled / den;
        rem = scaled % den;
        quot = quot * p10 + q_part;
        rem_shift -= chunk;
    }

    // Exact ROUND_HALF_EVEN on the 28th significant digit (2 * rem <= 1.8e16 << u128::MAX).
    let twice_rem = rem << 1;
    if twice_rem > den || (twice_rem == den && (quot & 1) == 1) {
        quot += 1;
    }

    let final_exp = base_exp - (shift as i32);
    format_dec_to_f64(neg, quot, final_exp)
}

/// Exact replica of Python `0.0 if d_net == 0 else float(d_net / d_total * 100)` under
/// `decimal.Decimal` default context (`prec = 28`, `ROUND_HALF_EVEN`).
#[inline]
fn dec_div_to_f64_pct(d_net: SignedDec, total_cents: u64) -> Result<f64, i32> {
    if d_net.mant == 0 {
        return Ok(0.0); // Always +0.0 (positive zero)
    }
    if total_cents == 0 {
        return Err(SB_OVERFLOW);
    }
    let neg = d_net.mant < 0;
    let num = d_net.mant.unsigned_abs();
    debug_assert!(num < TEN_POW_28);
    // (d_net.mant * 10^d_net.exp) / (total_cents * 10^-2) * 10^2 = (num / total_cents) * 10^(d_net.exp + 4)
    let base_exp = d_net.exp + 4;

    // Proven bit-exact fast path (covers 99.99%+ of real calls):
    // When quotient = N / D with 1 <= N <= 2^53 and 1 <= D <= 10^9:
    //  1) N/D cannot equal any binary64 midpoint (2m+1)*2^(e-53) since 2m+1 >= 2^53+1 > N;
    //  2) Minimum relative distance to any midpoint is > 1/(D * 2^54) >= 5.55e-26;
    //  3) Maximum relative error of 28-sig-digit Decimal rounding is <= 5e-28 (111x smaller);
    // Thus `float(round28(N / D)) == (N as f64) / (D as f64)` bit-for-bit.
    if (-6..=0).contains(&base_exp) && num <= (1_u128 << 53) {
        let scale = POW10_U128[(-base_exp) as usize] as u64;
        if let Some(den_scaled) = total_cents.checked_mul(scale) {
            if den_scaled <= 1_000_000_000 {
                let v = (num as f64) / (den_scaled as f64);
                return Ok(if neg { -v } else { v });
            }
        }
    } else if (1..=6).contains(&base_exp) && total_cents <= 1_000_000_000 {
        if let Some(num_scaled) = num.checked_mul(POW10_U128[base_exp as usize]) {
            if num_scaled <= (1_u128 << 53) {
                let v = (num_scaled as f64) / (total_cents as f64);
                return Ok(if neg { -v } else { v });
            }
        }
    }

    Ok(dec_div_28_to_f64(neg, num, u128::from(total_cents), base_exp))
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
    let profit_pct = (1.0 / inv_sum - 1.0) * 100.0;
    if !profit_pct.is_finite() {
        return Err(SB_OVERFLOW);
    }
    let gain = total_stake * profit_pct / 100.0;

    // Fast zero-allocation stack path for n <= 10 (covers all step-rounding cases & 2..4-leg markets)
    if n <= 10 {
        let mut d_prices = [Dec { mant: 0, exp: 0 }; 10];
        let mut exact = [0.0_f64; 10];
        let mut stakes = [0.0_f64; 10];
        for i in 0..n {
            d_prices[i] = f64_to_dec(prices[i])?;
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
                if step <= 0.0 {
                    return Err(SB_OVERFLOW);
                }
                let mut base0 = [0.0_f64; 10];
                let mut base1 = [0.0_f64; 10];
                for k in 0..n {
                    let fl = (exact[k] / step + 1e-9).floor();
                    if !fl.is_finite() || fl >= 4_503_599_627_370_496.0 {
                        return Err(SB_OVERFLOW);
                    }
                    base0[k] = round2(fl * step);
                    base1[k] = round2((fl + 1.0) * step);
                }

                let combos = 1_u32 << n;
                let mut has_best = false;
                let mut best_net = SignedDec { mant: 0, exp: 0 };
                let mut best_c = [0.0_f64; 10];
                let mut cand = [0.0_f64; 10];

                // Exact lexicographic order matching `itertools.product((0, 1), repeat=n)`:
                // leg k gets bit (n - 1 - k). Strict `>` preserves first-tie parity.
                for mask in 0..combos {
                    for k in 0..n {
                        let up = ((mask >> (n - 1 - k)) & 1) != 0;
                        cand[k] = if up { base1[k] } else { base0[k] };
                    }
                    let c_sum = sum_f64(&cand[..n]);
                    if (c_sum - total_stake).abs() < 1e-6 {
                        let (net, _) = sure_dec(&cand[..n], &d_prices[..n])?;
                        if !has_best || cmp_signed_dec(net, best_net) == Ordering::Greater {
                            has_best = true;
                            best_net = net;
                            best_c[..n].copy_from_slice(&cand[..n]);
                        }
                    }
                }

                if has_best && best_net.mant >= 0 && dec_to_f64(best_net) >= 0.5 * gain - 1e-9 {
                    stakes[..n].copy_from_slice(&best_c[..n]);
                    break;
                }
            }
        }

        for s in &mut stakes[..n] {
            *s = round2(*s);
        }
        cents_in_place(&mut stakes[..n], total_stake, prices)?;
        // Always compute exact decimal worst-case profit for actual stakes (no `stakes != exact` bypass).
        let (d_net, total_cents) = sure_dec(&stakes[..n], &d_prices[..n])?;
        let final_profit = dec_div_to_f64_pct(d_net, total_cents)?;
        out_stakes.copy_from_slice(&stakes[..n]);
        return Ok(final_profit);
    }

    // General path for n > 10 (Python skips step loop when len(exact) > 10)
    let mut d_prices = Vec::with_capacity(n);
    for i in 0..n {
        d_prices.push(f64_to_dec(prices[i])?);
        let e = total_stake * (1.0 / prices[i]) / inv_sum;
        out_stakes[i] = round2(e);
    }
    cents_in_place(out_stakes, total_stake, prices)?;
    let (d_net, total_cents) = sure_dec(out_stakes, &d_prices)?;
    dec_div_to_f64_pct(d_net, total_cents)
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

                    // Exact Python check (`5715cbe`): `inv = sum(1 / p for p in prices); if inv > 1 + 1e-12: continue`
                    let inv = py_sum_f64(combo_prices[..n_legs].iter().map(|&p| 1.0 / p));
                    if inv > 1.0 + 1e-12 {
                        continue;
                    }

                    // Safe upper-bound prefilter: actual rounded profit <= theoretical (1/inv - 1)*100.
                    // Guarded by `theo.is_finite()`; relative + absolute margin remains sound across
                    // inv in (1.0, 1.0 + 1e-12] and giant odds (~1e16).
                    let theo = (1.0 / inv - 1.0) * 100.0;
                    if theo.is_finite() {
                        let margin = 1e-6 + 1e-9 * (theo.abs() + 100.0);
                        if theo + margin < params.min_profit
                            || (best_found && theo + margin < best_profit)
                        {
                            continue;
                        }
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
        // Exact Decimal worst-case profit for 12 * 0.01 == 0.12:
        // min(0.01 * 4.84) - 0.12 = -0.0716; float(Decimal('-0.0716') / Decimal('0.12') * 100)
        // == -59.666666666666664 (replaces old float drift -59.66666666666667).
        let prices = [
            7.393, 7.6359, 15.38, 10.72, 9.97, 7.9931, 6.22, 15.9955, 23.478, 23.4892, 23.3712,
            4.84,
        ];
        let mut stakes = [0.0; 12];
        let profit = calc_stakes_into(&prices, 0.12, 0.0, &mut stakes).unwrap();
        assert_eq!(stakes, [0.01; 12]);
        assert_eq!(profit.to_bits(), (-59.666666666666664_f64).to_bits());
    }

    #[test]
    fn test_dec_tables_and_helpers() {
        for (i, &p10) in POW10_U128.iter().enumerate() {
            assert_eq!(p10, 10_u128.pow(i as u32));
        }
        assert_eq!(num_digits_u128(1), 1);
        assert_eq!(num_digits_u128(9), 1);
        assert_eq!(num_digits_u128(10), 2);
        assert_eq!(num_digits_u128(99), 2);
        assert_eq!(num_digits_u128(100), 3);
        assert_eq!(num_digits_u128(POW10_U128[27] - 1), 27);
        assert_eq!(num_digits_u128(POW10_U128[27]), 28);
        assert_eq!(num_digits_u128(TEN_POW_28 - 1), 28);

        // `cents == 0` leg is included in min_pay (never skipped), even with high-exponent price.
        let dp = [Dec { mant: 1, exp: 25 }, Dec { mant: 20_000, exp: -4 }];
        let (net, tot) = sure_dec(&[0.0, 10.0], &dp).unwrap();
        assert_eq!(tot, 1000);
        assert_eq!(net, SignedDec { mant: -1000, exp: -2 });
        assert_eq!(dec_div_to_f64_pct(net, tot).unwrap(), -100.0);

        // Exact halfway dyadic tie-breaking parity with CPython `dtoa` (round-half-to-even):
        // Exact binary64 value 1167968612017314.25 (0x4310990b88e99289) formats as `...14.3`
        // under Rust `{p:e}` (half-up) vs `...14.2` under CPython `str(p)` (half-to-even).
        assert_eq!(
            f64_to_dec(f64::from_bits(0x4310_990b_88e9_9289)).unwrap(),
            Dec {
                mant: 11_679_686_120_173_142,
                exp: -1,
            }
        );
        assert_eq!(
            f64_to_dec(3_625_305_775_197.781_2).unwrap(),
            Dec {
                mant: 36_253_057_751_977_812,
                exp: -4,
            }
        );

        // Direct 28-digit division parity check (bypassing fast path)
        assert_eq!(
            dec_div_28_to_f64(true, 716, 12, 0).to_bits(),
            (-59.666666666666664_f64).to_bits()
        );
        assert_eq!(
            dec_div_28_to_f64(true, 200, 2600, -13).to_bits(),
            (-7.692307692307692e-15_f64).to_bits()
        );
        assert_eq!(
            dec_div_28_to_f64(false, 99_999_999_999_998_975_000, 10_000, 0).to_bits(),
            9_999_999_999_999_898.0_f64.to_bits()
        );
    }

    #[test]
    fn test_calc_stakes_bug01_breakeven_cliffs_positive_zero() {
        // Every exact break-even cliff must return +0.0 (bits == 0_u64, never +1e-14 or -0.0).
        let cases_2way: [([f64; 2], f64, f64, [f64; 2]); 7] = [
            ([13.5, 1.08], 1.89, 0.0, [0.14, 1.75]),
            ([13.5, 1.08], 1.89, 1.0, [0.14, 1.75]),
            ([2.25, 1.80], 3.69, 0.0, [1.64, 2.05]),
            ([2.0002, 2.0002], 100.01, 0.0, [50.0, 50.01]),
            ([2.0002, 2.0002], 100.01, 0.01, [50.0, 50.01]),
            ([1.02, 51.0], 3.57, 0.0, [3.50, 0.07]),
            ([1.05, 21.0], 1.89, 0.0, [1.80, 0.09]),
        ];
        for (prices, total, rt, expected_stakes) in cases_2way {
            let mut stakes = [0.0; 2];
            let profit = calc_stakes_into(&prices, total, rt, &mut stakes).unwrap();
            assert_eq!(stakes, expected_stakes, "stakes for {prices:?} @ {total} rt={rt}");
            assert_eq!(
                profit.to_bits(),
                0_u64,
                "expected +0.0 for {prices:?} @ {total} rt={rt}, got {profit:e}"
            );
        }

        // 3-way exact break-even cliff
        let mut stakes3 = [0.0; 3];
        let p3 = calc_stakes_into(&[111.0, 2.22, 1.85], 1.11, 0.0, &mut stakes3).unwrap();
        assert_eq!(stakes3, [0.01, 0.50, 0.60]);
        assert_eq!(p3.to_bits(), 0_u64);
    }

    #[test]
    fn test_calc_stakes_bug01_strict_loss_and_round_to_sure_traps() {
        // Strict-loss float-zero trap: old float code returned 0.0; exact Decimal is strictly < 0.
        let mut s = [0.0; 2];
        let loss = calc_stakes_into(&[1.3, 4.333_333_333_333_333], 26.0, 0.0, &mut s).unwrap();
        assert_eq!(s, [20.0, 6.0]);
        assert!(loss < 0.0);
        assert_eq!(loss.to_bits(), (-7.692_307_692_307_692e-15_f64).to_bits());

        // round_to > 0 exact Decimal vs float sure() tie-break traps:
        // Float sure() wrongly picks [28.0, 22.0] (40.0); exact Decimal picks [29.0, 21.0].
        let p_rt1 = calc_stakes_into(&[2.5, 3.333_333_333_333_333_5], 50.0, 1.0, &mut s).unwrap();
        assert_eq!(s, [29.0, 21.0]);
        assert_eq!(p_rt1.to_bits(), 40.000_000_000_000_01_f64.to_bits());

        // Float sure() wrongly picks [14.0, 16.0]; exact Decimal picks [15.0, 15.0].
        let p_rt2 = calc_stakes_into(&[2.5, 2.333_333_333_333_333_5], 30.0, 1.0, &mut s).unwrap();
        assert_eq!(s, [15.0, 15.0]);
        assert_eq!(p_rt2.to_bits(), 16.666_666_666_666_675_f64.to_bits());
    }

    #[test]
    fn test_calc_stakes_bug01_overflow_boundaries_and_giant_odds() {
        let mut s = [0.0; 2];
        // Extreme exponent (> 100) cleanly triggers SB_OVERFLOW for Python Decimal fallback.
        assert_eq!(
            calc_stakes_into(&[1e308, 2.0], 100.0, 0.0, &mut s),
            Err(SB_OVERFLOW)
        );
        // 14-digit stake * 17-digit price >= 10^28 cleanly triggers SB_OVERFLOW.
        assert_eq!(
            calc_stakes_into(&[1.000_000_000_000_000_2, 2.0], 1e12, 0.0, &mut s),
            Err(SB_OVERFLOW)
        );
        // Giant odds within 28 digits stay SB_OK with bit-exact profit.
        let p_giant = calc_stakes_into(
            &[399_999_999_999_999.94, 133_333_333_333_333.3],
            100.0,
            0.0,
            &mut s,
        )
        .unwrap();
        assert_eq!(s, [25.0, 75.0]);
        assert_eq!(p_giant.to_bits(), 9_999_999_999_999_898.0_f64.to_bits());
    }

    #[test]
    fn test_find_alternative_bug01_forward_reverse_cliffs_and_overflow() {
        // 1) Forward break-even cliff: [13.5, 1.08] @ 1.89 has exact profit == 0.0 -> rejected.
        let fwd_params = SurebetAltParams {
            total_stake: 1.89,
            round_to: 0.0,
            min_profit: 0.0,
            max_profit: f64::INFINITY,
            cand_offsets: [0, 2, 3, 3, 3],
            top_cand_idx: [0, 0, -1, -1],
            n_legs: 2,
            duplicate_top: 0,
            _pad: [0; 7],
        };
        let fwd_prices = [14.0, 13.5, 1.08];
        let fwd_fams = [3, 1, 2];
        let (rc_fwd, out_fwd) = find_alternative_safe(&fwd_params, &fwd_prices, &fwd_fams).unwrap();
        assert_eq!(rc_fwd, SB_NONE);
        assert_eq!(out_fwd.found, 0);

        // 2) Reverse cliff: Neumaier float inv == 1.0, exact Decimal profit == +1.1428571428571428e-14 > 0.
        let rev_params = SurebetAltParams {
            total_stake: 7.0,
            round_to: 0.0,
            min_profit: 0.0,
            max_profit: f64::INFINITY,
            cand_offsets: [0, 2, 3, 4, 4],
            top_cand_idx: [0, 0, 0, -1],
            n_legs: 3,
            duplicate_top: 0,
            _pad: [0; 7],
        };
        let rev_prices = [
            8.0,
            7.000_000_000_000_001,
            3.500_000_000_000_000_4,
            1.750_000_000_000_000_2,
        ];
        let rev_fams = [1, 2, 3, 4];
        let (rc_rev, out_rev) = find_alternative_safe(&rev_params, &rev_prices, &rev_fams).unwrap();
        assert_eq!(rc_rev, SB_OK);
        assert_eq!(out_rev.found, 1);
        assert_eq!(&out_rev.best_cand_idx[..3], &[1, 0, 0]);
        assert_eq!(&out_rev.stakes[..3], &[1.0, 2.0, 4.0]);
        assert_eq!(
            out_rev.profit_pct.to_bits(),
            1.142_857_142_857_142_8e-14_f64.to_bits()
        );

        // 3) Overflow propagation: extreme price candidate must propagate Err(SB_OVERFLOW)
        // so Python falls back instead of silently skipping an alternative.
        let ovf_params = SurebetAltParams {
            total_stake: 100.0,
            round_to: 0.0,
            min_profit: 0.0,
            max_profit: f64::INFINITY,
            cand_offsets: [0, 2, 3, 3, 3],
            top_cand_idx: [0, 0, -1, -1],
            n_legs: 2,
            duplicate_top: 0,
            _pad: [0; 7],
        };
        let ovf_prices = [3.0, 1e308, 2.0];
        let ovf_fams = [1, 2, 3];
        assert_eq!(
            find_alternative_safe(&ovf_params, &ovf_prices, &ovf_fams).err(),
            Some(SB_OVERFLOW)
        );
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
