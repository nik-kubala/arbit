//! Zero-dependency Rust hot-path accelerator for `surebet-scanner`.
//!
//! Compiled directly via `rustc --edition=2021 --crate-type cdylib` with pure `std`
//! (no third-party crates; MSRV Rust 1.85.0 for Debian 13 compatibility). Exports a
//! caller-owned-memory C11 ABI matching `native/include/surebet_native.h`.

#![deny(unsafe_op_in_unsafe_fn)]

pub mod alloc;
pub mod search;
pub mod sig;
pub mod stakes;

use std::ffi::c_char;
use std::mem::{align_of, size_of, MaybeUninit};
use std::panic::{catch_unwind, AssertUnwindSafe};

pub const SUREBET_NATIVE_ABI_VERSION: u32 = 1;

pub const SB_CAP_ALLOC: u32 = 1 << 0;
pub const SB_CAP_STAKES: u32 = 1 << 1;
pub const SB_CAP_SEARCH: u32 = 1 << 2;
pub const SB_CAP_SIG: u32 = 1 << 3;

pub const SB_OK: i32 = 0;
pub const SB_NONE: i32 = 1;
pub const SB_STEP_LIMIT: i32 = 2;
pub const SB_DEADLINE: i32 = 3;
pub const SB_EXPIRED: i32 = 4;
pub const SB_INVALID_ARG: i32 = -1;
pub const SB_OVERFLOW: i32 = -2;
pub const SB_PANIC: i32 = -99;

pub const SB_MKT_SKIP: u8 = 1 << 0;
pub const SB_MKT_PAIR_MODE: u8 = 1 << 1;

pub const SB_NEG_INF: i32 = i32::MIN;
pub const SB_POS_INF: i32 = i32::MAX;

pub const SB_SIG_DIGEST_BYTES: usize = 16;

/// Static NUL-terminated 64-char lowercase hex SHA-256 fingerprint baked in at
/// compile time via `SUREBET_NATIVE_SOURCE_SHA256` (or empty C string `""` if
/// unset or malformed). Zero allocation, MSRV 1.85.0 compatible.
static SOURCE_FINGERPRINT_BYTES: [u8; 65] = {
    let mut buf = [0_u8; 65];
    if let Some(s) = option_env!("SUREBET_NATIVE_SOURCE_SHA256") {
        let b = s.as_bytes();
        if b.len() == 64 {
            let mut i = 0;
            let mut valid = true;
            while i < 64 {
                let c = b[i];
                if !c.is_ascii_hexdigit() {
                    valid = false;
                    break;
                }
                buf[i] = c.to_ascii_lowercase();
                i += 1;
            }
            if !valid {
                buf = [0_u8; 65];
            }
        }
    }
    buf
};

/// Panic firewall for every `extern "C"` status-returning entrypoint.
#[inline]
pub(crate) fn ffi_guard<F: FnOnce() -> i32>(f: F) -> i32 {
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(rc) => rc,
        Err(_) => SB_PANIC,
    }
}

/// Checks pointer alignment using a power-of-two bitmask (MSRV Rust 1.77+, Debian 13 rustc 1.85).
#[inline]
fn is_aligned<T>(addr: usize) -> bool {
    (addr & (align_of::<T>() - 1)) == 0
}

/// Validates a non-null, properly aligned pointer to a single initialized `T`.
///
/// # Safety
/// Caller must ensure `ptr` points to a valid initialized `T` for the returned lifetime.
#[inline]
pub(crate) unsafe fn read_ref<'a, T>(ptr: *const T) -> Result<&'a T, i32> {
    if ptr.is_null() || !is_aligned::<T>(ptr as usize) {
        return Err(SB_INVALID_ARG);
    }
    // SAFETY: pointer checked non-null and aligned; caller guarantees validity.
    Ok(unsafe { &*ptr })
}

/// Validates a non-null, properly aligned mutable output pointer to a single (possibly uninit) `T`.
///
/// # Safety
/// Caller must ensure `ptr` points to valid writable storage for `T` with exclusive non-aliasing access.
#[inline]
pub(crate) unsafe fn write_uninit<'a, T>(ptr: *mut T) -> Result<&'a mut MaybeUninit<T>, i32> {
    if ptr.is_null() || !is_aligned::<T>(ptr as usize) {
        return Err(SB_INVALID_ARG);
    }
    // SAFETY: non-null, aligned, MaybeUninit<T> has identical layout and permits uninit memory.
    Ok(unsafe { &mut *ptr.cast::<MaybeUninit<T>>() })
}

/// Validates a nullable mutable output pointer to a single (possibly uninit) `T`.
///
/// # Safety
/// If `ptr` is non-null, caller must ensure it points to valid writable non-aliasing storage for `T`.
#[inline]
pub(crate) unsafe fn opt_write_uninit<'a, T>(
    ptr: *mut T,
) -> Result<Option<&'a mut MaybeUninit<T>>, i32> {
    if ptr.is_null() {
        return Ok(None);
    }
    if !is_aligned::<T>(ptr as usize) {
        return Err(SB_INVALID_ARG);
    }
    // SAFETY: non-null, aligned, MaybeUninit<T> has identical layout and permits uninit memory.
    Ok(Some(unsafe { &mut *ptr.cast::<MaybeUninit<T>>() }))
}

/// Converts a raw pointer + length to an immutable slice, allowing NULL iff `len == 0`.
///
/// # Safety
/// If `len > 0`, caller must ensure `ptr` points to `len` initialized `T` elements.
#[inline]
pub(crate) unsafe fn slice_from_raw<'a, T>(ptr: *const T, len: usize) -> Result<&'a [T], i32> {
    if len == 0 {
        return Ok(&[]);
    }
    if ptr.is_null() || !is_aligned::<T>(ptr as usize) {
        return Err(SB_INVALID_ARG);
    }
    match len.checked_mul(size_of::<T>()) {
        Some(bytes) if bytes <= isize::MAX as usize => {}
        _ => return Err(SB_INVALID_ARG),
    }
    // SAFETY: non-null, aligned, byte size within isize::MAX, caller guarantees validity.
    Ok(unsafe { std::slice::from_raw_parts(ptr, len) })
}

/// Converts a nullable raw pointer + length to an optional immutable slice.
/// Returns `Ok(None)` if `ptr` is null (regardless of `len`), else validates alignment/length.
///
/// # Safety
/// If `ptr` is non-null and `len > 0`, caller must ensure `ptr` points to `len` valid `T`s.
#[inline]
pub(crate) unsafe fn opt_slice_from_raw<'a, T>(
    ptr: *const T,
    len: usize,
) -> Result<Option<&'a [T]>, i32> {
    if ptr.is_null() {
        return Ok(None);
    }
    // SAFETY: forwarded to slice_from_raw.
    unsafe { slice_from_raw(ptr, len) }.map(Some)
}

/// Converts a raw mutable output pointer + length to a `&mut [MaybeUninit<T>]`,
/// allowing NULL iff `len == 0`. Never requires caller output memory to be pre-initialized.
///
/// # Safety
/// If `len > 0`, caller must ensure `ptr` points to `len` writable `T` slots with exclusive access.
#[inline]
pub(crate) unsafe fn uninit_slice_from_raw_mut<'a, T>(
    ptr: *mut T,
    len: usize,
) -> Result<&'a mut [MaybeUninit<T>], i32> {
    if len == 0 {
        return Ok(&mut []);
    }
    if ptr.is_null() || !is_aligned::<T>(ptr as usize) {
        return Err(SB_INVALID_ARG);
    }
    match len.checked_mul(size_of::<T>()) {
        Some(bytes) if bytes <= isize::MAX as usize => {}
        _ => return Err(SB_INVALID_ARG),
    }
    // SAFETY: non-null, aligned, byte size within isize::MAX, MaybeUninit<T> permits uninit memory.
    Ok(unsafe { std::slice::from_raw_parts_mut(ptr.cast::<MaybeUninit<T>>(), len) })
}

/// Converts a nullable mutable output pointer + length to an optional `&mut [MaybeUninit<T>]`.
///
/// # Safety
/// If `ptr` is non-null and `len > 0`, caller must ensure `ptr` points to `len` writable `T` slots.
#[inline]
pub(crate) unsafe fn opt_uninit_slice_from_raw_mut<'a, T>(
    ptr: *mut T,
    len: usize,
) -> Result<Option<&'a mut [MaybeUninit<T>]>, i32> {
    if ptr.is_null() {
        return Ok(None);
    }
    // SAFETY: forwarded to uninit_slice_from_raw_mut.
    unsafe { uninit_slice_from_raw_mut(ptr, len) }.map(Some)
}

/// Validates CSR offset monotonicity and upper bound (`offsets.len() == count + 1`).
#[inline]
pub(crate) fn validate_csr(offsets: &[u32], count: usize, child_len: usize) -> Result<(), i32> {
    let expected = count.checked_add(1).ok_or(SB_INVALID_ARG)?;
    if offsets.len() != expected {
        return Err(SB_INVALID_ARG);
    }
    let mut prev = offsets[0] as usize;
    if prev > child_len {
        return Err(SB_INVALID_ARG);
    }
    for &off in &offsets[1..] {
        let cur = off as usize;
        if cur < prev || cur > child_len {
            return Err(SB_INVALID_ARG);
        }
        prev = cur;
    }
    Ok(())
}

/// Exact replica of `surebet/arbitrage.py::valid_price`.
#[inline]
pub(crate) fn valid_price(p: f64) -> bool {
    p.is_finite() && p > 1.0
}

/// Exact replica of CPython 3.12+ `sum()` Neumaier compensated float summation.
#[inline]
pub(crate) fn py_sum_f64<I: IntoIterator<Item = f64>>(iter: I) -> f64 {
    let mut total = 0.0_f64;
    let mut comp = 0.0_f64;
    for x in iter {
        let t = total + x;
        if total.is_finite() && x.is_finite() && t.is_finite() {
            if total.abs() >= x.abs() {
                comp += (total - t) + x;
            } else {
                comp += (x - t) + total;
            }
        } else {
            comp = 0.0;
        }
        total = t;
    }
    total + comp
}

/// Exact replica of `surebet/arbitrage.py::_quick_profit`.
#[inline]
pub(crate) fn quick_profit(prices: &[f64]) -> f64 {
    let inv_sum = py_sum_f64(prices.iter().map(|&p| 1.0 / p));
    (1.0 / inv_sum - 1.0) * 100.0 + 1e-9
}

#[no_mangle]
pub extern "C" fn surebet_native_abi_version() -> u32 {
    SUREBET_NATIVE_ABI_VERSION
}

#[no_mangle]
pub extern "C" fn surebet_native_capabilities() -> u32 {
    SB_CAP_ALLOC | SB_CAP_STAKES | SB_CAP_SEARCH | SB_CAP_SIG
}

#[no_mangle]
pub extern "C" fn surebet_source_fingerprint() -> *const c_char {
    SOURCE_FINGERPRINT_BYTES.as_ptr().cast::<c_char>()
}

#[no_mangle]
pub extern "C" fn surebet_round2(x: f64) -> f64 {
    catch_unwind(AssertUnwindSafe(|| stakes::round2(x))).unwrap_or(f64::NAN)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_abi_and_caps() {
        assert_eq!(surebet_native_abi_version(), 1);
        assert_eq!(surebet_native_capabilities(), 0x0F);
    }

    #[test]
    fn test_source_fingerprint() {
        let ptr = surebet_source_fingerprint();
        assert!(!ptr.is_null());
        // SAFETY: SOURCE_FINGERPRINT_BYTES is a static NUL-terminated byte array.
        let cstr = unsafe { std::ffi::CStr::from_ptr(ptr) };
        let s = cstr.to_str().expect("fingerprint must be valid ASCII/UTF-8");
        if let Some(env_fp) = option_env!("SUREBET_NATIVE_SOURCE_SHA256") {
            assert_eq!(s.len(), 64);
            assert!(s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')));
            assert_eq!(s, env_fp.to_ascii_lowercase());
        } else {
            assert!(s.is_empty());
        }
    }

    #[test]
    fn test_struct_sizes_match_c11() {
        assert_eq!(size_of::<alloc::SurebetAllocInput>(), 232);
        assert_eq!(size_of::<alloc::SurebetAllocOutput>(), 64);
        assert_eq!(size_of::<stakes::SurebetAltParams>(), 80);
        assert_eq!(size_of::<stakes::SurebetAltOutput>(), 64);
        assert_eq!(size_of::<search::SurebetLineBestParams>(), 48);
        assert_eq!(size_of::<search::SurebetLineBestOutput>(), 56);
        assert_eq!(size_of::<search::SurebetAxisChainParams>(), 48);
        assert_eq!(size_of::<search::SurebetAxisChainOutput>(), 72);
        assert_eq!(size_of::<search::SurebetMarketBatchParams>(), 72);
        assert_eq!(size_of::<search::SurebetMarketHit>(), 80);
        assert_eq!(size_of::<sig::SurebetSigBatchParams>(), 32);
    }

    #[test]
    fn test_panic_firewall() {
        let rc = ffi_guard(|| panic!("intentional firewall test"));
        assert_eq!(rc, SB_PANIC);
    }

    #[test]
    fn test_alignment_helper() {
        assert!(is_aligned::<u64>(0));
        assert!(is_aligned::<u64>(8));
        assert!(!is_aligned::<u64>(4));
        assert!(is_aligned::<u32>(4));
        assert!(!is_aligned::<u32>(2));
        assert!(is_aligned::<u8>(1));
    }
}
