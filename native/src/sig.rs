//! Kernel 4: Native market signature batch engine (pure-std FIPS 180-4 SHA-256).
//!
//! Exact replica of `surebet/incremental.py::_price_bits` (`L59-65`) and canonical market
//! stream hashing (`L42-52`, `L108-133`), emitting 16-byte (128-bit) SHA-256 prefix digests
//! plus optional per-market valid-quote counts and total undated-quote count.

use std::mem::MaybeUninit;

use crate::{
    ffi_guard, opt_slice_from_raw, opt_uninit_slice_from_raw_mut, opt_write_uninit, read_ref,
    slice_from_raw, uninit_slice_from_raw_mut, valid_price, validate_csr, SB_INVALID_ARG, SB_OK,
    SB_SIG_DIGEST_BYTES,
};

const SIG_DOMAIN_TAG: &[u8; 5] = b"SBMK1";

/// Pure-std incremental FIPS 180-4 SHA-256 hasher (zero heap allocation, stack-only).
struct Sha256 {
    state: [u32; 8],
    buf: [u8; 64],
    buf_len: usize,
    total_bytes: u64,
}

const SHA256_IV: [u32; 8] = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
];

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

impl Sha256 {
    #[inline]
    fn new() -> Self {
        Self {
            state: SHA256_IV,
            buf: [0; 64],
            buf_len: 0,
            total_bytes: 0,
        }
    }

    #[inline]
    fn compress(state: &mut [u32; 8], block: &[u8; 64]) {
        let mut w = [0_u32; 64];
        for (i, word) in w.iter_mut().enumerate().take(16) {
            let j = i * 4;
            *word = u32::from_be_bytes([block[j], block[j + 1], block[j + 2], block[j + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    #[inline]
    fn update(&mut self, mut data: &[u8]) {
        self.total_bytes = self.total_bytes.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                Self::compress(&mut self.state, &self.buf);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut blk = [0_u8; 64];
            blk.copy_from_slice(&data[..64]);
            Self::compress(&mut self.state, &blk);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn finalize(mut self) -> [u8; 32] {
        let bit_len = self.total_bytes.wrapping_mul(8);
        self.buf[self.buf_len] = 0x80;
        self.buf_len += 1;
        if self.buf_len > 56 {
            for b in &mut self.buf[self.buf_len..64] {
                *b = 0;
            }
            Self::compress(&mut self.state, &self.buf);
            self.buf_len = 0;
        }
        for b in &mut self.buf[self.buf_len..56] {
            *b = 0;
        }
        self.buf[56..64].copy_from_slice(&bit_len.to_be_bytes());
        Self::compress(&mut self.state, &self.buf);

        let mut out = [0_u8; 32];
        for (i, &word) in self.state.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }
}

/// Exact replica of `surebet/incremental.py::_price_bits` (`L59-65`).
#[inline]
pub fn price_bits(
    price: f64,
    expiry: Option<f64>,
    updated: Option<f64>,
    now: f64,
    max_age_sec: Option<f64>,
) -> u8 {
    if !valid_price(price) {
        return 0;
    }
    let unexpired = match expiry {
        None => true,
        Some(e) => now <= e,
    };
    let mut bits: u8 = if unexpired { 3 } else { 1 };
    if let (Some(max_age), Some(u)) = (max_age_sec, updated) {
        if max_age != 0.0 && u.is_finite() {
            bits |= if now - u <= max_age { 12 } else { 4 };
        }
    }
    bits
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetSigBatchParams {
    pub now: f64,
    pub max_age_sec: f64,
    pub num_markets: u32,
    pub num_outcomes: u32,
    pub num_quotes: u32,
    pub has_max_age: u8,
    pub _pad: [u8; 3],
}

/// Safe Rust CSR market signature batch engine.
#[allow(clippy::too_many_arguments)]
pub fn native_sig_batch_safe(
    params: &SurebetSigBatchParams,
    market_outcome_offsets: &[u32],
    market_ids: &[u64],
    outcome_quote_offsets: &[u32],
    outcome_ids: &[u32],
    book_ids: &[u32],
    prices: &[f64],
    expiries: Option<&[f64]>,
    has_expiry: Option<&[u8]>,
    updates: Option<&[f64]>,
    has_updated: Option<&[u8]>,
    token_ids: Option<&[u64]>,
    out_digests: &mut [MaybeUninit<u8>],
    mut out_valid_counts: Option<&mut [MaybeUninit<u32>]>,
) -> Result<u32, i32> {
    if params.now.is_nan() {
        return Err(SB_INVALID_ARG);
    }
    if params.has_max_age != 0 && params.max_age_sec.is_nan() {
        return Err(SB_INVALID_ARG);
    }

    let nm = params.num_markets as usize;
    let no = params.num_outcomes as usize;
    let nq = params.num_quotes as usize;

    if nm == 0 {
        return Ok(0);
    }

    validate_csr(market_outcome_offsets, nm, no)?;
    validate_csr(outcome_quote_offsets, no, nq)?;
    if market_ids.len() != nm
        || outcome_ids.len() != no
        || book_ids.len() != nq
        || prices.len() != nq
        || out_digests.len() != nm * SB_SIG_DIGEST_BYTES
    {
        return Err(SB_INVALID_ARG);
    }
    if let Some(ex) = expiries {
        if ex.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(he) = has_expiry {
        if he.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(up) = updates {
        if up.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(hu) = has_updated {
        if hu.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(tk) = token_ids {
        if tk.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(ref vc) = out_valid_counts {
        if vc.len() != nm {
            return Err(SB_INVALID_ARG);
        }
    }

    let max_age_opt = if params.has_max_age != 0 && params.max_age_sec != 0.0 {
        Some(params.max_age_sec)
    } else {
        None
    };
    let now = params.now;
    let mut undated_total: u32 = 0;

    for m in 0..nm {
        let o_start = market_outcome_offsets[m] as usize;
        let o_end = market_outcome_offsets[m + 1] as usize;
        let n_out = (o_end - o_start) as u32;

        let mut hasher = Sha256::new();
        let mut hdr = [0_u8; 17];
        hdr[0..5].copy_from_slice(SIG_DOMAIN_TAG);
        hdr[5..13].copy_from_slice(&market_ids[m].to_le_bytes());
        hdr[13..17].copy_from_slice(&n_out.to_le_bytes());
        hasher.update(&hdr);

        let mut valid_unexpired: u32 = 0;

        for o in o_start..o_end {
            let q_start = outcome_quote_offsets[o] as usize;
            let q_end = outcome_quote_offsets[o + 1] as usize;
            let n_q = (q_end - q_start) as u32;

            let mut ohdr = [0_u8; 8];
            ohdr[0..4].copy_from_slice(&outcome_ids[o].to_le_bytes());
            ohdr[4..8].copy_from_slice(&n_q.to_le_bytes());
            hasher.update(&ohdr);

            for q in q_start..q_end {
                let p = prices[q];
                let expiry_opt = match expiries {
                    None => None,
                    Some(ex) => {
                        let present = match has_expiry {
                            Some(he) => he[q] != 0,
                            None => !ex[q].is_nan(),
                        };
                        if present {
                            Some(ex[q])
                        } else {
                            None
                        }
                    }
                };
                let updated_opt = match updates {
                    None => None,
                    Some(up) => {
                        let present = match has_updated {
                            Some(hu) => hu[q] != 0,
                            None => true,
                        };
                        if present {
                            Some(up[q])
                        } else {
                            None
                        }
                    }
                };

                let bits = price_bits(p, expiry_opt, updated_opt, now, max_age_opt);
                let canon_price_bits: u64 = if bits != 0 { p.to_bits() } else { 0 };
                let tok: u64 = token_ids.map_or(0, |tk| tk[q]);

                let mut qrec = [0_u8; 21];
                qrec[0..4].copy_from_slice(&book_ids[q].to_le_bytes());
                qrec[4] = bits;
                qrec[5..13].copy_from_slice(&canon_price_bits.to_le_bytes());
                qrec[13..21].copy_from_slice(&tok.to_le_bytes());
                hasher.update(&qrec);

                if (bits & 3) == 3 {
                    valid_unexpired = valid_unexpired.saturating_add(1);
                    if !updated_opt.is_some_and(f64::is_finite) {
                        undated_total = undated_total.saturating_add(1);
                    }
                }
            }
        }

        let digest = hasher.finalize();
        let dst = m * SB_SIG_DIGEST_BYTES;
        for (slot, &byte) in out_digests[dst..dst + SB_SIG_DIGEST_BYTES]
            .iter_mut()
            .zip(&digest[..SB_SIG_DIGEST_BYTES])
        {
            slot.write(byte);
        }
        if let Some(ref mut vc) = out_valid_counts {
            vc[m].write(valid_unexpired);
        }
    }

    Ok(undated_total)
}

/// FFI entrypoint for `surebet_native_sig_batch`.
///
/// # Safety
/// All non-null pointers must satisfy the lengths and alignment documented in `surebet_native.h`.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn surebet_native_sig_batch(
    params: *const SurebetSigBatchParams,
    market_outcome_offsets: *const u32,
    market_ids: *const u64,
    outcome_quote_offsets: *const u32,
    outcome_ids: *const u32,
    book_ids: *const u32,
    prices: *const f64,
    expiries: *const f64,
    has_expiry: *const u8,
    updates: *const f64,
    has_updated: *const u8,
    token_ids: *const u64,
    out_digests: *mut u8,
    out_valid_counts: *mut u32,
    out_undated_count: *mut u32,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: validated inside helpers (output buffers use MaybeUninit).
        let p = match unsafe { read_ref(params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let mut undated_ref = match unsafe { opt_write_uninit(out_undated_count) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };

        let nm = p.num_markets as usize;
        if nm == 0 {
            if p.now.is_nan() || (p.has_max_age != 0 && p.max_age_sec.is_nan()) {
                return SB_INVALID_ARG;
            }
            if let Some(ref mut u) = undated_ref {
                u.write(0);
            }
            return SB_OK;
        }

        let no = p.num_outcomes as usize;
        let nq = p.num_quotes as usize;

        let digest_bytes = match nm.checked_mul(SB_SIG_DIGEST_BYTES) {
            Some(v) => v,
            None => return SB_INVALID_ARG,
        };

        let res = (|| -> Result<u32, i32> {
            let nm1 = nm.checked_add(1).ok_or(SB_INVALID_ARG)?;
            let no1 = no.checked_add(1).ok_or(SB_INVALID_ARG)?;
            let mo_s = unsafe { slice_from_raw(market_outcome_offsets, nm1) }?;
            let mid_s = unsafe { slice_from_raw(market_ids, nm) }?;
            let oq_s = unsafe { slice_from_raw(outcome_quote_offsets, no1) }?;
            let oid_s = unsafe { slice_from_raw(outcome_ids, no) }?;
            let bid_s = unsafe { slice_from_raw(book_ids, nq) }?;
            let pr_s = unsafe { slice_from_raw(prices, nq) }?;
            let ex_s = unsafe { opt_slice_from_raw(expiries, nq) }?;
            let he_s = unsafe { opt_slice_from_raw(has_expiry, nq) }?;
            let up_s = unsafe { opt_slice_from_raw(updates, nq) }?;
            let hu_s = unsafe { opt_slice_from_raw(has_updated, nq) }?;
            let tk_s = unsafe { opt_slice_from_raw(token_ids, nq) }?;
            let dig_s = unsafe { uninit_slice_from_raw_mut(out_digests, digest_bytes) }?;
            let vc_s = unsafe { opt_uninit_slice_from_raw_mut(out_valid_counts, nm) }?;
            native_sig_batch_safe(
                p, mo_s, mid_s, oq_s, oid_s, bid_s, pr_s, ex_s, he_s, up_s, hu_s, tk_s, dig_s,
                vc_s,
            )
        })();

        match res {
            Ok(undated) => {
                if let Some(ref mut u) = undated_ref {
                    u.write(undated);
                }
                SB_OK
            }
            Err(rc) => rc,
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(bytes: &[u8]) -> String {
        let mut s = String::with_capacity(bytes.len() * 2);
        for &b in bytes {
            use std::fmt::Write;
            let _ = write!(&mut s, "{b:02x}");
        }
        s
    }

    #[test]
    fn test_sha256_fips_180_4_vectors() {
        // Official NIST FIPS 180-4 test vectors
        let h_empty = Sha256::new().finalize();
        assert_eq!(
            hex(&h_empty),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );

        let mut h_abc = Sha256::new();
        h_abc.update(b"abc");
        assert_eq!(
            hex(&h_abc.finalize()),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );

        let mut h_448 = Sha256::new();
        h_448.update(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq");
        assert_eq!(
            hex(&h_448.finalize()),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );

        // Multi-chunk streaming test around 55/56/63/64-byte boundaries
        let msg = b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu";
        let mut h_stream = Sha256::new();
        for chunk in msg.chunks(7) {
            h_stream.update(chunk);
        }
        assert_eq!(
            hex(&h_stream.finalize()),
            "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1"
        );
    }

    #[test]
    fn test_price_bits_exact_python_parity() {
        // Invalid prices -> 0 regardless of expiry/updated
        assert_eq!(price_bits(1.0, None, Some(100.0), 100.0, Some(60.0)), 0);
        assert_eq!(price_bits(0.5, None, Some(100.0), 100.0, Some(60.0)), 0);
        assert_eq!(price_bits(f64::NAN, None, Some(100.0), 100.0, Some(60.0)), 0);
        assert_eq!(price_bits(f64::INFINITY, None, Some(100.0), 100.0, Some(60.0)), 0);

        // Valid price, no max_age: 3 if not expired, 1 if expired
        assert_eq!(price_bits(2.0, None, None, 100.0, None), 3);
        assert_eq!(price_bits(2.0, Some(100.0), None, 100.0, None), 3);
        assert_eq!(price_bits(2.0, Some(99.9), None, 100.0, None), 1);

        // Valid price + max_age active:
        // undated -> no age bits (3)
        assert_eq!(price_bits(2.0, Some(200.0), None, 100.0, Some(30.0)), 3);
        assert_eq!(price_bits(2.0, Some(200.0), Some(f64::NAN), 100.0, Some(30.0)), 3);
        // fresh dated -> 3 | 12 = 15
        assert_eq!(price_bits(2.0, Some(200.0), Some(70.0), 100.0, Some(30.0)), 15);
        // stale dated -> 3 | 4 = 7
        assert_eq!(price_bits(2.0, Some(200.0), Some(69.9), 100.0, Some(30.0)), 7);
        // expired + fresh dated -> 1 | 12 = 13
        assert_eq!(price_bits(2.0, Some(99.0), Some(90.0), 100.0, Some(30.0)), 13);
    }

    #[test]
    fn test_sig_batch_invalid_price_canonical_and_undated() {
        let params = SurebetSigBatchParams {
            now: 1000.0,
            max_age_sec: 60.0,
            num_markets: 2,
            num_outcomes: 2,
            num_quotes: 4,
            has_max_age: 1,
            _pad: [0; 3],
        };
        // Both markets have identical market_id=7, outcome_id=1, book_id=1, token=42,
        // quote 0 is valid (2.10, undated), quote 1 is invalid (NaN vs -5.0 -> MUST produce identical digest!)
        let mo = [0, 1, 2];
        let mids = [7, 7];
        let oq = [0, 2, 4];
        let oids = [1, 1];
        let bids = [1, 2, 1, 2];
        let prices = [2.10, f64::NAN, 2.10, -5.0];
        let expiries = [1100.0, 1100.0, 1100.0, 1100.0];
        let updates = [f64::NAN, 990.0, f64::NAN, 990.0];
        let toks = [42, 43, 42, 43];
        let mut digests = [MaybeUninit::uninit(); 32];
        let mut valid_counts = [MaybeUninit::uninit(); 2];

        let undated = native_sig_batch_safe(
            &params,
            &mo,
            &mids,
            &oq,
            &oids,
            &bids,
            &prices,
            Some(&expiries),
            None,
            Some(&updates),
            None,
            Some(&toks),
            &mut digests,
            Some(&mut valid_counts),
        )
        .unwrap();

        // SAFETY: `native_sig_batch_safe` returned Ok, initializing all 32 digest bytes & 2 counts.
        let dig_init: [u8; 32] = digests.map(|b| unsafe { b.assume_init() });
        let vc_init: [u32; 2] = valid_counts.map(|v| unsafe { v.assume_init() });
        assert_eq!(&dig_init[0..16], &dig_init[16..32]);
        assert_eq!(vc_init, [1, 1]);
        assert_eq!(undated, 2);

        // Changing token_id must change digest
        let toks2 = [42, 43, 99, 43];
        let mut digests2 = [MaybeUninit::uninit(); 32];
        native_sig_batch_safe(
            &params,
            &mo,
            &mids,
            &oq,
            &oids,
            &bids,
            &prices,
            Some(&expiries),
            None,
            Some(&updates),
            None,
            Some(&toks2),
            &mut digests2,
            None,
        )
        .unwrap();
        // SAFETY: `native_sig_batch_safe` returned Ok, initializing all 32 digest bytes.
        let dig2_init: [u8; 32] = digests2.map(|b| unsafe { b.assume_init() });
        assert_ne!(&dig2_init[0..16], &dig2_init[16..32]);
    }
}
