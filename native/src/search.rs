//! Kernel 3: Arbitrage search kernels.
//!
//! Exact replicas of:
//! - `surebet/arbitrage.py::_line_best` (`L678-729`) + `_pair` (`L564-597`)
//! - `surebet/arbitrage.py::_chain` / `_axis_best` (`L764-845`)
//! - `surebet/arbitrage.py::_market_surebet` (`L928-981`) + `_best_mixed` (`L600-616`) + `_fresh` (`L525-538`)

use std::collections::{BTreeMap, HashMap};
use std::mem::MaybeUninit;

use crate::stakes::{calc_stakes_into, round2};
use crate::{
    ffi_guard, opt_slice_from_raw, py_sum_f64, quick_profit, read_ref, slice_from_raw,
    uninit_slice_from_raw_mut, valid_price, validate_csr, write_uninit, SB_INVALID_ARG,
    SB_MKT_PAIR_MODE, SB_MKT_SKIP, SB_NEG_INF, SB_NONE, SB_OK, SB_OVERFLOW, SB_POS_INF,
};

/// Exact replica of `surebet/arbitrage.py::_top_families` (`L564-578`).
/// Filters `indices` in-place (preserving exact input order) to quotes whose price is at least
/// the second-highest family maximum (or keeps all if fewer than 2 distinct families exist).
fn filter_top_families(
    local_indices: &mut Vec<usize>,
    prices: &[f64],
    family_ids: &[u32],
    base_offset: usize,
) {
    if local_indices.len() <= 2 {
        return;
    }
    // Track top max price per distinct family. Typical bookmaker count <= 12 -> small Vec faster than HashMap.
    let mut fam_top: Vec<(u32, f64)> = Vec::with_capacity(8);
    for &loc in local_indices.iter() {
        let g = base_offset + loc;
        let fam = family_ids[g];
        let price = prices[g];
        if let Some(entry) = fam_top.iter_mut().find(|(f, _)| *f == fam) {
            if price > entry.1 {
                entry.1 = price;
            }
        } else {
            fam_top.push((fam, price));
        }
    }
    if fam_top.len() < 2 {
        return;
    }
    let mut top1 = f64::NEG_INFINITY;
    let mut top2 = f64::NEG_INFINITY;
    for &(_, p) in &fam_top {
        if p >= top1 {
            top2 = top1;
            top1 = p;
        } else if p > top2 {
            top2 = p;
        }
    }
    local_indices.retain(|&loc| prices[base_offset + loc] >= top2);
}

struct PairWin {
    local_a: u32,
    local_b: u32,
    profit_pct: f64,  // round2(profit) matching Surebet.profit_pct
    total_stake: f64, // round2(stake_a + stake_b)
    stake_a: f64,
    stake_b: f64,
}

/// Exact replica of `surebet/arbitrage.py::_pair` (`L580-597`) over two slices of eligible local indices.
#[allow(clippy::too_many_arguments)]
fn eval_pair(
    a_locs: &mut Vec<usize>,
    a_base: usize,
    a_prices: &[f64],
    a_fams: &[u32],
    b_locs: &mut Vec<usize>,
    b_base: usize,
    b_prices: &[f64],
    b_fams: &[u32],
    total_stake: f64,
    min_profit: f64,
    max_profit: f64,
    round_to: f64,
) -> Result<Option<PairWin>, i32> {
    if a_locs.is_empty() || b_locs.is_empty() {
        return Ok(None);
    }
    filter_top_families(a_locs, a_prices, a_fams, a_base);
    filter_top_families(b_locs, b_prices, b_fams, b_base);

    let mut best_pair: Option<(usize, usize)> = None;
    let mut best_inv = f64::INFINITY;
    for &la in a_locs.iter() {
        let ga = a_base + la;
        let fa = a_fams[ga];
        let inv_a = 1.0 / a_prices[ga];
        for &lb in b_locs.iter() {
            let gb = b_base + lb;
            if fa == b_fams[gb] {
                continue;
            }
            let inv = inv_a + 1.0 / b_prices[gb];
            if best_pair.is_none() || inv < best_inv {
                best_inv = inv;
                best_pair = Some((la, lb));
            }
        }
    }
    let Some((la, lb)) = best_pair else {
        return Ok(None);
    };
    let pair_prices = [a_prices[a_base + la], b_prices[b_base + lb]];
    let qp = quick_profit(&pair_prices);
    if !(qp >= min_profit && qp <= max_profit) {
        return Ok(None);
    }
    let mut stakes = [0.0_f64; 2];
    let profit = calc_stakes_into(&pair_prices, total_stake, round_to, &mut stakes)?;
    if !(profit >= min_profit && profit <= max_profit) {
        return Ok(None);
    }
    Ok(Some(PairWin {
        local_a: la as u32,
        local_b: lb as u32,
        profit_pct: round2(profit),
        total_stake: round2(stakes[0] + stakes[1]),
        stake_a: stakes[0],
        stake_b: stakes[1],
    }))
}

// ========================================================================= //
// Sub-kernel 3a: surebet_line_best                                          //
// ========================================================================= //

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetLineBestParams {
    pub total_stake: f64,
    pub round_to: f64,
    pub min_profit: f64,
    pub max_profit: f64,
    pub num_keys: u32,
    pub num_up_quotes: u32,
    pub num_down_quotes: u32,
    pub _pad: u32,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct SurebetLineBestOutput {
    pub key_a: u32,
    pub key_b: u32,
    pub quote_a: u32,
    pub quote_b: u32,
    pub profit_pct: f64,
    pub total_stake: f64,
    pub stake_a: f64,
    pub stake_b: f64,
    pub found: u8,
    pub _pad: [u8; 7],
}

/// Safe Rust exact replica of `surebet/arbitrage.py::_line_best` (`L678-729`).
#[allow(clippy::too_many_arguments)]
pub fn line_best_safe(
    params: &SurebetLineBestParams,
    lo: &[i32],
    hi: &[i32],
    top_up_opt: Option<&[f64]>,
    top_down_opt: Option<&[f64]>,
    up_offsets: &[u32],
    up_prices: &[f64],
    up_family_ids: &[u32],
    up_eligible: Option<&[u8]>,
    down_offsets: &[u32],
    down_prices: &[f64],
    down_family_ids: &[u32],
    down_eligible: Option<&[u8]>,
) -> Result<(i32, SurebetLineBestOutput), i32> {
    if !params.total_stake.is_finite()
        || params.total_stake <= 0.0
        || !params.round_to.is_finite()
        || params.round_to < 0.0
        || params.min_profit.is_nan()
        || params.max_profit.is_nan()
    {
        return Err(SB_INVALID_ARG);
    }
    let k = params.num_keys as usize;
    if lo.len() != k || hi.len() != k {
        return Err(SB_INVALID_ARG);
    }
    validate_csr(up_offsets, k, up_prices.len())?;
    validate_csr(down_offsets, k, down_prices.len())?;
    if up_prices.len() != up_family_ids.len() || down_prices.len() != down_family_ids.len() {
        return Err(SB_INVALID_ARG);
    }
    if let Some(el) = up_eligible {
        if el.len() != up_prices.len() {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(el) = down_eligible {
        if el.len() != down_prices.len() {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(tu) = top_up_opt {
        if tu.len() != k {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(td) = top_down_opt {
        if td.len() != k {
            return Err(SB_INVALID_ARG);
        }
    }
    if k < 2 {
        return Ok((SB_NONE, SurebetLineBestOutput::default()));
    }

    // Raw top_up / top_down per key (before eligibility filtering, matching Python L684-687)
    let mut top_up_buf: Vec<f64> = Vec::new();
    let top_up: &[f64] = match top_up_opt {
        Some(slice) => slice,
        None => {
            top_up_buf.resize(k, 0.0);
            for i in 0..k {
                let s = up_offsets[i] as usize;
                let e = up_offsets[i + 1] as usize;
                let mut m = 0.0_f64;
                for &p in &up_prices[s..e] {
                    if valid_price(p) && p > m {
                        m = p;
                    }
                }
                top_up_buf[i] = m;
            }
            &top_up_buf
        }
    };
    let mut top_down_buf: Vec<f64> = Vec::new();
    let top_down: &[f64] = match top_down_opt {
        Some(slice) => slice,
        None => {
            top_down_buf.resize(k, 0.0);
            for i in 0..k {
                let s = down_offsets[i] as usize;
                let e = down_offsets[i + 1] as usize;
                let mut m = 0.0_f64;
                for &p in &down_prices[s..e] {
                    if valid_price(p) && p > m {
                        m = p;
                    }
                }
                top_down_buf[i] = m;
            }
            &top_down_buf
        }
    };

    let mut a_buf: Vec<usize> = Vec::with_capacity(16);
    let mut b_buf: Vec<usize> = Vec::with_capacity(16);

    let mut eval_key_pair = |ka: usize, kb: usize| -> Result<Option<PairWin>, i32> {
        let sa = up_offsets[ka] as usize;
        let ea = up_offsets[ka + 1] as usize;
        a_buf.clear();
        for g in sa..ea {
            let ok_el = up_eligible.is_none_or(|el| el[g] != 0);
            if ok_el && valid_price(up_prices[g]) {
                a_buf.push(g - sa);
            }
        }
        let sb = down_offsets[kb] as usize;
        let eb = down_offsets[kb + 1] as usize;
        b_buf.clear();
        for g in sb..eb {
            let ok_el = down_eligible.is_none_or(|el| el[g] != 0);
            if ok_el && valid_price(down_prices[g]) {
                b_buf.push(g - sb);
            }
        }
        eval_pair(
            &mut a_buf,
            sa,
            up_prices,
            up_family_ids,
            &mut b_buf,
            sb,
            down_prices,
            down_family_ids,
            params.total_stake,
            params.min_profit,
            params.max_profit,
            params.round_to,
        )
    };

    let stream = k > 128;
    let mut best: Option<(usize, usize, PairWin)> = None;

    if stream {
        for ka in 0..k {
            let top_a = top_up[ka];
            if !valid_price(top_a) {
                continue;
            }
            let lo_a = i64::from(lo[ka]);
            for kb in 0..k {
                if ka == kb || lo_a > i64::from(hi[kb]) + 1 {
                    continue;
                }
                let top_b = top_down[kb];
                if !valid_price(top_b) || quick_profit(&[top_a, top_b]) < params.min_profit {
                    continue;
                }
                if let Some(win) = eval_key_pair(ka, kb)? {
                    let take = match &best {
                        None => true,
                        Some((_, _, b)) => win.profit_pct > b.profit_pct,
                    };
                    if take {
                        best = Some((ka, kb, win));
                    }
                }
            }
        }
    } else {
        let mut cands: Vec<(f64, usize, usize)> = Vec::new();
        for ka in 0..k {
            let top_a = top_up[ka];
            if !valid_price(top_a) {
                continue;
            }
            let lo_a = i64::from(lo[ka]);
            for kb in 0..k {
                if ka == kb || lo_a > i64::from(hi[kb]) + 1 {
                    continue;
                }
                let top_b = top_down[kb];
                if !valid_price(top_b) {
                    continue;
                }
                let bound = quick_profit(&[top_a, top_b]);
                if bound < params.min_profit {
                    continue;
                }
                cands.push((bound, ka, kb));
            }
        }

        let mut order: Vec<usize> = (0..cands.len()).collect();
        // Stable sort descending by bound (exact match to Python Timsort `key=lambda i: -cands[i][0]`)
        order.sort_by(|&ia, &ib| cands[ib].0.total_cmp(&cands[ia].0));

        let mut best_i: usize = usize::MAX;
        for &i in &order {
            let (bound, ka, kb) = cands[i];
            if let Some((_, _, ref b)) = best {
                if bound + 0.006 + 1e-9 * (bound.abs() + 100.0) < b.profit_pct {
                    break;
                }
            }
            if let Some(win) = eval_key_pair(ka, kb)? {
                let take = match &best {
                    None => true,
                    Some((_, _, b)) => {
                        win.profit_pct > b.profit_pct
                            || (win.profit_pct == b.profit_pct && i < best_i)
                    }
                };
                if take {
                    best = Some((ka, kb, win));
                    best_i = i;
                }
            }
        }
    }

    match best {
        Some((ka, kb, win)) => Ok((
            SB_OK,
            SurebetLineBestOutput {
                key_a: ka as u32,
                key_b: kb as u32,
                quote_a: win.local_a,
                quote_b: win.local_b,
                profit_pct: win.profit_pct,
                total_stake: win.total_stake,
                stake_a: win.stake_a,
                stake_b: win.stake_b,
                found: 1,
                _pad: [0; 7],
            },
        )),
        None => Ok((SB_NONE, SurebetLineBestOutput::default())),
    }
}

/// FFI entrypoint for `surebet_line_best`.
///
/// # Safety
/// All non-null pointers must satisfy the lengths and alignment documented in `surebet_native.h`.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn surebet_line_best(
    params: *const SurebetLineBestParams,
    lo: *const i32,
    hi: *const i32,
    top_up: *const f64,
    top_down: *const f64,
    up_offsets: *const u32,
    up_prices: *const f64,
    up_family_ids: *const u32,
    up_eligible: *const u8,
    down_offsets: *const u32,
    down_prices: *const f64,
    down_family_ids: *const u32,
    down_eligible: *const u8,
    out: *mut SurebetLineBestOutput,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: pointers checked for null, alignment, and length inside helpers.
        let p = match unsafe { read_ref(params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let out_ref = match unsafe { write_uninit(out) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let k = p.num_keys as usize;
        if k == 0 {
            out_ref.write(SurebetLineBestOutput::default());
            if !p.total_stake.is_finite()
                || p.total_stake <= 0.0
                || !p.round_to.is_finite()
                || p.round_to < 0.0
                || p.min_profit.is_nan()
                || p.max_profit.is_nan()
            {
                return SB_INVALID_ARG;
            }
            return SB_NONE;
        }
        let nu = p.num_up_quotes as usize;
        let nd = p.num_down_quotes as usize;

        let res = (|| -> Result<(i32, SurebetLineBestOutput), i32> {
            let k1 = k.checked_add(1).ok_or(SB_INVALID_ARG)?;
            let lo_s = unsafe { slice_from_raw(lo, k) }?;
            let hi_s = unsafe { slice_from_raw(hi, k) }?;
            let tu_s = unsafe { opt_slice_from_raw(top_up, k) }?;
            let td_s = unsafe { opt_slice_from_raw(top_down, k) }?;
            let uoff_s = unsafe { slice_from_raw(up_offsets, k1) }?;
            let up_s = unsafe { slice_from_raw(up_prices, nu) }?;
            let ufam_s = unsafe { slice_from_raw(up_family_ids, nu) }?;
            let uel_s = unsafe { opt_slice_from_raw(up_eligible, nu) }?;
            let doff_s = unsafe { slice_from_raw(down_offsets, k1) }?;
            let dp_s = unsafe { slice_from_raw(down_prices, nd) }?;
            let dfam_s = unsafe { slice_from_raw(down_family_ids, nd) }?;
            let del_s = unsafe { opt_slice_from_raw(down_eligible, nd) }?;
            line_best_safe(
                p, lo_s, hi_s, tu_s, td_s, uoff_s, up_s, ufam_s, uel_s, doff_s, dp_s, dfam_s,
                del_s,
            )
        })();

        match res {
            Ok((rc, val)) => {
                out_ref.write(val);
                rc
            }
            Err(rc) => {
                out_ref.write(SurebetLineBestOutput::default());
                rc
            }
        }
    })
}

// ========================================================================= //
// Sub-kernel 3b: surebet_axis_chain                                         //
// ========================================================================= //

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetAxisChainParams {
    pub total_stake: f64,
    pub round_to: f64,
    pub min_profit: f64,
    pub max_profit: f64,
    pub n_items: u32,
    pub max_legs: u32,
    pub is_count: u8,
    pub mixed: u8,
    pub compute_stakes: u8,
    pub _pad: [u8; 5],
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct SurebetAxisChainOutput {
    pub n_legs: u32,
    pub found: u8,
    pub _pad: [u8; 3],
    pub item_indices: [u32; 4],
    pub best_cost: f64,
    pub profit_pct: f64,
    pub stakes: [f64; 4],
}

#[inline]
fn to_ext(x: i32) -> i64 {
    if x == SB_NEG_INF {
        i64::MIN
    } else if x == SB_POS_INF {
        i64::MAX
    } else {
        i64::from(x)
    }
}

#[inline]
fn plus_one_inf(x: i32) -> i64 {
    if x == SB_NEG_INF {
        i64::MIN
    } else if x == SB_POS_INF {
        i64::MAX
    } else {
        i64::from(x) + 1
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
struct ChainStateKey {
    reach: i32,
    prev: i32,
    tag: Option<u32>, // None == "*" (mixed / wildcard), Some(fam) == single family
    n: u8,
    used: [u32; 4], // sorted outcome IDs in [0..n], 0-filled for [n..4]
}

impl ChainStateKey {
    #[inline]
    fn contains_outcome(&self, oid: u32) -> bool {
        self.used[..self.n as usize].contains(&oid)
    }

    #[inline]
    fn with_outcome(&self, oid: u32) -> [u32; 4] {
        let len = self.n as usize;
        let mut next = self.used;
        let mut pos = len;
        while pos > 0 && next[pos - 1] > oid {
            next[pos] = next[pos - 1];
            pos -= 1;
        }
        next[pos] = oid;
        next
    }
}

#[derive(Clone, Copy)]
struct ChainStateVal {
    key: ChainStateKey,
    cost: f64,
    path: [u32; 4],
}

/// Safe Rust exact replica of `surebet/arbitrage.py::_chain` (`L808-845`) with optional
/// `_quick_profit` + `calc_stakes` + profit-band filtering.
pub fn axis_chain_safe(
    params: &SurebetAxisChainParams,
    lo: &[i32],
    hi: &[i32],
    prices: &[f64],
    family_ids: &[u32],
    outcome_ids: &[u32],
) -> Result<(i32, SurebetAxisChainOutput), i32> {
    let n_items = params.n_items as usize;
    let max_legs = params.max_legs as usize;
    if !(1..=4).contains(&max_legs) {
        return Err(SB_INVALID_ARG);
    }
    if lo.len() != n_items
        || hi.len() != n_items
        || prices.len() != n_items
        || family_ids.len() != n_items
        || outcome_ids.len() != n_items
    {
        return Err(SB_INVALID_ARG);
    }
    if params.compute_stakes != 0
        && (!params.total_stake.is_finite()
            || params.total_stake <= 0.0
            || !params.round_to.is_finite()
            || params.round_to < 0.0
            || params.min_profit.is_nan()
            || params.max_profit.is_nan())
    {
        return Err(SB_INVALID_ARG);
    }
    for &p in prices {
        if !valid_price(p) {
            return Err(SB_INVALID_ARG);
        }
    }
    if n_items == 0 {
        return Ok((SB_NONE, SurebetAxisChainOutput::default()));
    }

    let is_count = params.is_count != 0;
    let mixed = params.mixed != 0;
    let start: i32 = if is_count { -1 } else { SB_NEG_INF };
    let start_plus_one = plus_one_inf(start);

    // Filter out always-winning legs: `not (lo <= start + 1 and hi == inf)` (Python L814)
    let mut active_items: Vec<usize> = Vec::with_capacity(n_items);
    for idx in 0..n_items {
        if !(to_ext(lo[idx]) <= start_plus_one && hi[idx] == SB_POS_INF) {
            active_items.push(idx);
        }
    }

    // Preserve exact Python dict insertion order per `reach` bucket using BTreeMap<i32, Vec<usize>>
    let mut arena: Vec<ChainStateVal> = Vec::new();
    let mut index_map: HashMap<ChainStateKey, usize> = HashMap::new();
    let mut buckets: BTreeMap<i32, Vec<usize>> = BTreeMap::new();

    let relax = |key: ChainStateKey,
                 cost: f64,
                 path: [u32; 4],
                 arena: &mut Vec<ChainStateVal>,
                 index_map: &mut HashMap<ChainStateKey, usize>,
                 buckets: &mut BTreeMap<i32, Vec<usize>>| {
        if let Some(&slot) = index_map.get(&key) {
            if cost < arena[slot].cost {
                arena[slot].cost = cost;
                arena[slot].path = path;
            }
        } else {
            let slot = arena.len();
            arena.push(ChainStateVal { key, cost, path });
            index_map.insert(key, slot);
            buckets.entry(key.reach).or_default().push(slot);
        }
    };

    for &idx in &active_items {
        if to_ext(lo[idx]) <= start_plus_one {
            let tag = if mixed { Some(family_ids[idx]) } else { None };
            let key = ChainStateKey {
                reach: hi[idx],
                prev: start,
                tag,
                n: 1,
                used: [outcome_ids[idx], 0, 0, 0],
            };
            let path = [idx as u32, 0, 0, 0];
            relax(
                key,
                1.0 / prices[idx],
                path,
                &mut arena,
                &mut index_map,
                &mut buckets,
            );
        }
    }

    let mut best_found = false;
    let mut best_cost = f64::INFINITY;
    let mut best_len: usize = 0;
    let mut best_path = [0_u32; 4];

    while let Some((reach, slots)) = buckets.pop_first() {
        let reach_plus_one = plus_one_inf(reach);
        let reach_ext = to_ext(reach);

        for slot in slots {
            let st = arena[slot];
            let key = st.key;
            index_map.remove(&key);

            if (key.n as usize) >= max_legs {
                continue;
            }
            let prev_plus_one = plus_one_inf(key.prev);

            for &idx in &active_items {
                let lo_i = to_ext(lo[idx]);
                let hi_i = hi[idx];
                if lo_i > reach_plus_one
                    || to_ext(hi_i) <= reach_ext
                    || lo_i <= prev_plus_one
                    || key.contains_outcome(outcome_ids[idx])
                {
                    continue;
                }
                let item_tag = if mixed { Some(family_ids[idx]) } else { None };
                let new_tag = if key.tag == item_tag { key.tag } else { None };
                let c = st.cost + 1.0 / prices[idx];
                let new_n = (key.n as usize) + 1;
                let mut new_path = st.path;
                new_path[key.n as usize] = idx as u32;

                if hi_i == SB_POS_INF {
                    if (!mixed || new_tag.is_none()) && c < best_cost {
                        best_found = true;
                        best_cost = c;
                        best_len = new_n;
                        best_path = new_path;
                    }
                } else if c < best_cost {
                    let next_key = ChainStateKey {
                        reach: hi_i,
                        prev: reach,
                        tag: new_tag,
                        n: new_n as u8,
                        used: key.with_outcome(outcome_ids[idx]),
                    };
                    relax(
                        next_key,
                        c,
                        new_path,
                        &mut arena,
                        &mut index_map,
                        &mut buckets,
                    );
                }
            }
        }
    }

    if !best_found {
        return Ok((SB_NONE, SurebetAxisChainOutput::default()));
    }

    // Sort winning legs by (lo, hi) DESCENDING (stable, exact match to Python L839)
    let mut sorted_idx = best_path;
    sorted_idx[..best_len].sort_by(|&a, &b| {
        let ka = (to_ext(lo[a as usize]), to_ext(hi[a as usize]));
        let kb = (to_ext(lo[b as usize]), to_ext(hi[b as usize]));
        kb.cmp(&ka)
    });

    let mut sorted_prices = [0.0_f64; 4];
    for i in 0..best_len {
        sorted_prices[i] = prices[sorted_idx[i] as usize];
    }
    let qp = quick_profit(&sorted_prices[..best_len]);

    if params.compute_stakes == 0 {
        return Ok((
            SB_OK,
            SurebetAxisChainOutput {
                n_legs: best_len as u32,
                found: 1,
                _pad: [0; 3],
                item_indices: sorted_idx,
                best_cost,
                profit_pct: qp,
                stakes: [0.0; 4],
            },
        ));
    }

    if !(qp >= params.min_profit && qp <= params.max_profit) {
        return Ok((SB_NONE, SurebetAxisChainOutput::default()));
    }
    let mut stakes = [0.0_f64; 4];
    let profit = calc_stakes_into(
        &sorted_prices[..best_len],
        params.total_stake,
        params.round_to,
        &mut stakes[..best_len],
    )?;
    if !(profit >= params.min_profit && profit <= params.max_profit) {
        return Ok((SB_NONE, SurebetAxisChainOutput::default()));
    }

    Ok((
        SB_OK,
        SurebetAxisChainOutput {
            n_legs: best_len as u32,
            found: 1,
            _pad: [0; 3],
            item_indices: sorted_idx,
            best_cost,
            profit_pct: profit,
            stakes,
        },
    ))
}

/// FFI entrypoint for `surebet_axis_chain`.
///
/// # Safety
/// All pointers must be valid and properly aligned with length `params.n_items`.
#[no_mangle]
pub unsafe extern "C" fn surebet_axis_chain(
    params: *const SurebetAxisChainParams,
    lo: *const i32,
    hi: *const i32,
    prices: *const f64,
    family_ids: *const u32,
    outcome_ids: *const u32,
    out: *mut SurebetAxisChainOutput,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: validated inside helpers.
        let p = match unsafe { read_ref(params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let out_ref = match unsafe { write_uninit(out) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let n = p.n_items as usize;
        let res = (|| -> Result<(i32, SurebetAxisChainOutput), i32> {
            let lo_s = unsafe { slice_from_raw(lo, n) }?;
            let hi_s = unsafe { slice_from_raw(hi, n) }?;
            let pr_s = unsafe { slice_from_raw(prices, n) }?;
            let fam_s = unsafe { slice_from_raw(family_ids, n) }?;
            let oid_s = unsafe { slice_from_raw(outcome_ids, n) }?;
            axis_chain_safe(p, lo_s, hi_s, pr_s, fam_s, oid_s)
        })();
        match res {
            Ok((rc, val)) => {
                out_ref.write(val);
                rc
            }
            Err(rc) => {
                out_ref.write(SurebetAxisChainOutput::default());
                rc
            }
        }
    })
}

// ========================================================================= //
// Sub-kernel 3c: surebet_market_batch                                       //
// ========================================================================= //

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SurebetMarketBatchParams {
    pub now: f64,
    pub max_age_sec: f64,
    pub total_stake: f64,
    pub round_to: f64,
    pub min_profit: f64,
    pub max_profit: f64,
    pub num_markets: u32,
    pub num_outcomes: u32,
    pub num_quotes: u32,
    pub num_books: u32,
    pub has_max_age: u8,
    pub _pad: [u8; 7],
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct SurebetMarketHit {
    pub market_idx: u32,
    pub n_legs: u32,
    pub quote_indices: [u32; 4],
    pub profit_pct: f64,
    pub total_stake: f64,
    pub stakes: [f64; 4],
    pub overflow_legs: u8,
    pub _pad: [u8; 7],
}

#[inline]
#[allow(clippy::too_many_arguments)]
fn quote_is_fresh(
    q: usize,
    prices: &[f64],
    expiries: Option<&[f64]>,
    has_expiry: Option<&[u8]>,
    updates: Option<&[f64]>,
    has_updated: Option<&[u8]>,
    book_ids: Option<&[u32]>,
    book_allowed: Option<&[u8]>,
    now: f64,
    check_age: bool,
    max_age_sec: f64,
) -> Result<bool, i32> {
    if !valid_price(prices[q]) {
        return Ok(false);
    }
    if let Some(exps) = expiries {
        let exp_present = match has_expiry {
            Some(he) => he[q] != 0,
            None => !exps[q].is_nan(),
        };
        if exp_present && (exps[q].is_nan() || now > exps[q]) {
            return Ok(false);
        }
    }
    if let Some(allowed) = book_allowed {
        let bids = book_ids.ok_or(SB_INVALID_ARG)?;
        let bid = bids[q] as usize;
        if bid >= allowed.len() {
            return Err(SB_INVALID_ARG);
        }
        if allowed[bid] == 0 {
            return Ok(false);
        }
    }
    if check_age {
        let Some(upds) = updates else {
            return Ok(false);
        };
        let upd_present = match has_updated {
            Some(hu) => hu[q] != 0,
            None => true,
        };
        let u = upds[q];
        let age = now - u;
        if !upd_present || !u.is_finite() || age.is_nan() || age > max_age_sec {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Safe Rust CSR batch scanner matching `surebet/arbitrage.py::_market_surebet`
/// (and `_pair` when `SB_MKT_PAIR_MODE` flag is set).
#[allow(clippy::too_many_arguments)]
pub fn market_batch_safe(
    params: &SurebetMarketBatchParams,
    market_outcome_offsets: &[u32],
    market_flags: Option<&[u8]>,
    outcome_quote_offsets: &[u32],
    prices: &[f64],
    expiries: Option<&[f64]>,
    has_expiry: Option<&[u8]>,
    updates: Option<&[f64]>,
    has_updated: Option<&[u8]>,
    family_ids: &[u32],
    book_ids: Option<&[u32]>,
    book_allowed: Option<&[u8]>,
    out_hits: &mut [MaybeUninit<SurebetMarketHit>],
) -> Result<(i32, u32), i32> {
    if params.now.is_nan()
        || !params.total_stake.is_finite()
        || params.total_stake <= 0.0
        || !params.round_to.is_finite()
        || params.round_to < 0.0
        || params.min_profit.is_nan()
        || params.max_profit.is_nan()
    {
        return Err(SB_INVALID_ARG);
    }
    if params.has_max_age != 0 && params.max_age_sec.is_nan() {
        return Err(SB_INVALID_ARG);
    }

    let nm = params.num_markets as usize;
    let no = params.num_outcomes as usize;
    let nq = params.num_quotes as usize;

    validate_csr(market_outcome_offsets, nm, no)?;
    validate_csr(outcome_quote_offsets, no, nq)?;
    if prices.len() != nq || family_ids.len() != nq {
        return Err(SB_INVALID_ARG);
    }
    if let Some(mf) = market_flags {
        if mf.len() != nm {
            return Err(SB_INVALID_ARG);
        }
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
    if let Some(bids) = book_ids {
        if bids.len() != nq {
            return Err(SB_INVALID_ARG);
        }
    }
    if let Some(ba) = book_allowed {
        if ba.len() != params.num_books as usize || book_ids.is_none() {
            return Err(SB_INVALID_ARG);
        }
    }

    let check_age = params.has_max_age != 0 && params.max_age_sec != 0.0;
    let mut total_hits: u32 = 0;

    // Reusable scratch vectors (allocated once per batch, zero per-market heap churn)
    let mut ceilings: Vec<f64> = Vec::with_capacity(8);
    let mut best_local: Vec<usize> = Vec::with_capacity(8);
    let mut best_global: Vec<usize> = Vec::with_capacity(8);
    let mut win_prices: Vec<f64> = Vec::with_capacity(8);
    let mut win_stakes: Vec<f64> = Vec::with_capacity(8);
    let mut fresh_offsets: Vec<usize> = Vec::with_capacity(9);
    let mut fresh_globals: Vec<usize> = Vec::with_capacity(64);
    let mut pair_a: Vec<usize> = Vec::with_capacity(16);
    let mut pair_b: Vec<usize> = Vec::with_capacity(16);

    for m in 0..nm {
        let flags = market_flags.map_or(0, |mf| mf[m]);
        if (flags & SB_MKT_SKIP) != 0 {
            continue;
        }
        let o_start = market_outcome_offsets[m] as usize;
        let o_end = market_outcome_offsets[m + 1] as usize;
        let n_legs = o_end - o_start;
        if n_legs < 2 {
            continue;
        }

        // Optional exact 2-way `_pair` mode (`_top_families` + min `1/pa + 1/pb`)
        if (flags & SB_MKT_PAIR_MODE) != 0 {
            if n_legs != 2 {
                return Err(SB_INVALID_ARG);
            }
            let qa_s = outcome_quote_offsets[o_start] as usize;
            let qa_e = outcome_quote_offsets[o_start + 1] as usize;
            let qb_s = outcome_quote_offsets[o_start + 1] as usize;
            let qb_e = outcome_quote_offsets[o_start + 2] as usize;
            pair_a.clear();
            for q in qa_s..qa_e {
                if quote_is_fresh(
                    q,
                    prices,
                    expiries,
                    has_expiry,
                    updates,
                    has_updated,
                    book_ids,
                    book_allowed,
                    params.now,
                    check_age,
                    params.max_age_sec,
                )? {
                    pair_a.push(q - qa_s);
                }
            }
            if pair_a.is_empty() {
                continue;
            }
            pair_b.clear();
            for q in qb_s..qb_e {
                if quote_is_fresh(
                    q,
                    prices,
                    expiries,
                    has_expiry,
                    updates,
                    has_updated,
                    book_ids,
                    book_allowed,
                    params.now,
                    check_age,
                    params.max_age_sec,
                )? {
                    pair_b.push(q - qb_s);
                }
            }
            if pair_b.is_empty() {
                continue;
            }
            if let Some(win) = eval_pair(
                &mut pair_a,
                qa_s,
                prices,
                family_ids,
                &mut pair_b,
                qb_s,
                prices,
                family_ids,
                params.total_stake,
                params.min_profit,
                params.max_profit,
                params.round_to,
            )? {
                let idx = total_hits as usize;
                total_hits = total_hits.checked_add(1).ok_or(SB_OVERFLOW)?;
                if idx < out_hits.len() {
                    out_hits[idx].write(SurebetMarketHit {
                        market_idx: m as u32,
                        n_legs: 2,
                        quote_indices: [win.local_a, win.local_b, 0, 0],
                        profit_pct: win.profit_pct,
                        total_stake: win.total_stake,
                        stakes: [win.stake_a, win.stake_b, 0.0, 0.0],
                        overflow_legs: 0,
                        _pad: [0; 7],
                    });
                }
            }
            continue;
        }

        // Standard `_market_surebet` path:
        // 1. Raw ceiling precheck across ALL quotes (no freshness/book filters, matching Python L942-944)
        ceilings.clear();
        let mut missing_raw = false;
        for o in o_start..o_end {
            let qs = outcome_quote_offsets[o] as usize;
            let qe = outcome_quote_offsets[o + 1] as usize;
            let mut max_p = 0.0_f64;
            for &p in &prices[qs..qe] {
                if valid_price(p) && p > max_p {
                    max_p = p;
                }
            }
            if max_p <= 1.0 {
                missing_raw = true;
                break;
            }
            ceilings.push(max_p);
        }
        if missing_raw || quick_profit(&ceilings) < params.min_profit {
            continue;
        }

        // 2. Fresh + book_allowed filtering + `best_quote` (first max price per outcome)
        best_local.clear();
        best_global.clear();
        fresh_offsets.clear();
        fresh_globals.clear();
        fresh_offsets.push(0);

        let mut missing_fresh = false;
        for o in o_start..o_end {
            let qs = outcome_quote_offsets[o] as usize;
            let qe = outcome_quote_offsets[o + 1] as usize;
            let mut best_q: Option<usize> = None;
            let mut best_p = f64::NEG_INFINITY;
            for q in qs..qe {
                if quote_is_fresh(
                    q,
                    prices,
                    expiries,
                    has_expiry,
                    updates,
                    has_updated,
                    book_ids,
                    book_allowed,
                    params.now,
                    check_age,
                    params.max_age_sec,
                )? {
                    fresh_globals.push(q);
                    let p = prices[q];
                    if best_q.is_none() || p > best_p {
                        best_p = p;
                        best_q = Some(q);
                    }
                }
            }
            fresh_offsets.push(fresh_globals.len());
            match best_q {
                Some(gq) => {
                    best_global.push(gq);
                    best_local.push(gq - qs);
                }
                None => {
                    missing_fresh = true;
                    break;
                }
            }
        }
        if missing_fresh {
            continue;
        }

        // 3. Single-family check + exact `_best_mixed` single-leg swap (Python L600-616, L960-964)
        let first_fam = family_ids[best_global[0]];
        let all_same_fam = best_global[1..].iter().all(|&gq| family_ids[gq] == first_fam);
        if all_same_fam {
            let mut swap_leg: Option<(usize, usize)> = None;
            let mut swap_cost = f64::INFINITY;
            for leg in 0..n_legs {
                let fs = fresh_offsets[leg];
                let fe = fresh_offsets[leg + 1];
                let mut alt_q: Option<usize> = None;
                let mut alt_p = f64::NEG_INFINITY;
                for &gq in &fresh_globals[fs..fe] {
                    if family_ids[gq] != first_fam {
                        let p = prices[gq];
                        if alt_q.is_none() || p > alt_p {
                            alt_p = p;
                            alt_q = Some(gq);
                        }
                    }
                }
                if let Some(aq) = alt_q {
                    let cost = 1.0 / prices[aq] - 1.0 / prices[best_global[leg]];
                    if cost < swap_cost {
                        swap_cost = cost;
                        swap_leg = Some((leg, aq));
                    }
                }
            }
            match swap_leg {
                Some((leg, aq)) => {
                    let qs = outcome_quote_offsets[o_start + leg] as usize;
                    best_global[leg] = aq;
                    best_local[leg] = aq - qs;
                }
                None => continue,
            }
        }

        // 4. `_quick_profit` prefilter + exact `calc_stakes` (Python L966-973)
        win_prices.clear();
        for &gq in &best_global {
            win_prices.push(prices[gq]);
        }
        let qp = quick_profit(&win_prices);
        if !(qp >= params.min_profit && qp <= params.max_profit) {
            continue;
        }
        win_stakes.resize(n_legs, 0.0);
        let profit = calc_stakes_into(&win_prices, params.total_stake, params.round_to, &mut win_stakes)?;
        if !(profit >= params.min_profit && profit <= params.max_profit) {
            continue;
        }

        let s_sum = py_sum_f64(win_stakes.iter().copied());

        let idx = total_hits as usize;
        total_hits = total_hits.checked_add(1).ok_or(SB_OVERFLOW)?;
        if idx < out_hits.len() {
            let mut hit = SurebetMarketHit {
                market_idx: m as u32,
                n_legs: n_legs as u32,
                quote_indices: [0; 4],
                profit_pct: round2(profit),
                total_stake: round2(s_sum),
                stakes: [0.0; 4],
                overflow_legs: u8::from(n_legs > 4),
                _pad: [0; 7],
            };
            if n_legs <= 4 {
                for l in 0..n_legs {
                    hit.quote_indices[l] = best_local[l] as u32;
                    hit.stakes[l] = win_stakes[l];
                }
            }
            out_hits[idx].write(hit);
        }
    }

    if (total_hits as usize) > out_hits.len() {
        Ok((SB_OVERFLOW, total_hits))
    } else {
        Ok((SB_OK, total_hits))
    }
}

/// FFI entrypoint for `surebet_market_batch`.
///
/// # Safety
/// All non-null pointers must satisfy the lengths and alignment documented in `surebet_native.h`.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn surebet_market_batch(
    params: *const SurebetMarketBatchParams,
    market_outcome_offsets: *const u32,
    market_flags: *const u8,
    outcome_quote_offsets: *const u32,
    prices: *const f64,
    expiries: *const f64,
    has_expiry: *const u8,
    updates: *const f64,
    has_updated: *const u8,
    family_ids: *const u32,
    book_ids: *const u32,
    book_allowed: *const u8,
    out_hits: *mut SurebetMarketHit,
    out_cap: u32,
    out_count: *mut u32,
) -> i32 {
    ffi_guard(|| {
        // SAFETY: all raw pointers checked via helper guards (out_hits & out_count use MaybeUninit).
        let p = match unsafe { read_ref(params) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        let count_ref = match unsafe { write_uninit(out_count) } {
            Ok(v) => v,
            Err(rc) => return rc,
        };
        count_ref.write(0);

        let nm = p.num_markets as usize;
        if nm == 0 {
            if p.now.is_nan()
                || !p.total_stake.is_finite()
                || p.total_stake <= 0.0
                || !p.round_to.is_finite()
                || p.round_to < 0.0
                || p.min_profit.is_nan()
                || p.max_profit.is_nan()
                || (p.has_max_age != 0 && p.max_age_sec.is_nan())
            {
                return SB_INVALID_ARG;
            }
            return SB_OK;
        }

        let no = p.num_outcomes as usize;
        let nq = p.num_quotes as usize;
        let nb = p.num_books as usize;

        let res = (|| -> Result<(i32, u32), i32> {
            let nm1 = nm.checked_add(1).ok_or(SB_INVALID_ARG)?;
            let no1 = no.checked_add(1).ok_or(SB_INVALID_ARG)?;
            let mo_s = unsafe { slice_from_raw(market_outcome_offsets, nm1) }?;
            let mf_s = unsafe { opt_slice_from_raw(market_flags, nm) }?;
            let oq_s = unsafe { slice_from_raw(outcome_quote_offsets, no1) }?;
            let pr_s = unsafe { slice_from_raw(prices, nq) }?;
            let ex_s = unsafe { opt_slice_from_raw(expiries, nq) }?;
            let he_s = unsafe { opt_slice_from_raw(has_expiry, nq) }?;
            let up_s = unsafe { opt_slice_from_raw(updates, nq) }?;
            let hu_s = unsafe { opt_slice_from_raw(has_updated, nq) }?;
            let fam_s = unsafe { slice_from_raw(family_ids, nq) }?;
            let bid_s = unsafe { opt_slice_from_raw(book_ids, nq) }?;
            let bal_s = unsafe { opt_slice_from_raw(book_allowed, nb) }?;
            let hits_s = unsafe { uninit_slice_from_raw_mut(out_hits, out_cap as usize) }?;
            market_batch_safe(
                p, mo_s, mf_s, oq_s, pr_s, ex_s, he_s, up_s, hu_s, fam_s, bid_s, bal_s, hits_s,
            )
        })();

        match res {
            Ok((rc, count)) => {
                count_ref.write(count);
                rc
            }
            Err(rc) => rc,
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_line_best_giant_odds_tie_break() {
        // Matches incremental_tests.py:650-654:
        // totals_2.0 over A=399999999999999.94, totals_3.0 under B=133333333333333.3
        // totals_4.0 over B=399999999999999.94, totals_5.0 under A=133333333333333.31
        // Expected winner: key 0 (totals_2.0) ~ key 1 (totals_3.0)
        let params = SurebetLineBestParams {
            total_stake: 100.0,
            round_to: 0.0,
            min_profit: 1.0,
            max_profit: f64::INFINITY,
            num_keys: 4,
            num_up_quotes: 2,
            num_down_quotes: 2,
            _pad: 0,
        };
        // full_win("totals_X.0", "over")[0] = X + 1; full_win("totals_X.0", "under")[1] = X - 1
        let lo = [3, 4, 5, 6];
        let hi = [1, 2, 3, 4];
        let up_offsets = [0, 1, 1, 2, 2];
        let up_prices = [399_999_999_999_999.94, 399_999_999_999_999.94];
        let up_fams = [1, 2];
        let down_offsets = [0, 0, 1, 1, 2];
        let down_prices = [133_333_333_333_333.3, 133_333_333_333_333.31];
        let down_fams = [2, 1];

        let (rc, out) = line_best_safe(
            &params,
            &lo,
            &hi,
            None,
            None,
            &up_offsets,
            &up_prices,
            &up_fams,
            None,
            &down_offsets,
            &down_prices,
            &down_fams,
            None,
        )
        .unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(out.found, 1);
        assert_eq!(out.key_a, 0);
        assert_eq!(out.key_b, 1);
    }

    #[test]
    fn test_axis_chain_3way_count() {
        // under 1.5 -> (-inf, 1), exact 2 -> (2, 2), over 2.5 -> (3, +inf)
        let params = SurebetAxisChainParams {
            total_stake: 100.0,
            round_to: 0.0,
            min_profit: 1.0,
            max_profit: f64::INFINITY,
            n_items: 4,
            max_legs: 4,
            is_count: 1,
            mixed: 1,
            compute_stakes: 1,
            _pad: [0; 5],
        };
        // Item 3 is an always-winning dummy (-inf, +inf) which MUST be excluded!
        let lo = [SB_NEG_INF, 2, 3, SB_NEG_INF];
        let hi = [1, 2, SB_POS_INF, SB_POS_INF];
        let prices = [3.5, 3.6, 3.4, 99.0];
        let fams = [1, 1, 2, 3];
        let oids = [10, 20, 30, 40];

        let (rc, out) = axis_chain_safe(&params, &lo, &hi, &prices, &fams, &oids).unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(out.found, 1);
        assert_eq!(out.n_legs, 3);
        // Sorted by (lo, hi) DESC: item 2 (3, +inf), item 1 (2, 2), item 0 (-inf, 1)
        assert_eq!(&out.item_indices[..3], &[2, 1, 0]);
        assert!(out.profit_pct > 10.0);
        assert!((out.stakes[0] + out.stakes[1] + out.stakes[2] - 100.0).abs() < 1e-9);
    }

    #[test]
    fn test_market_batch_best_mixed_and_dnb_skip() {
        // Market 0: 2-way where best of both outcomes are family 1 (2.5, 2.5),
        //           family 2 has (2.1, 1.9). Best mixed swaps outcome 0 -> (2.1, 2.5):
        //           inv = 1/2.1 + 1/2.5 = 0.87619 -> profit ~14.13%
        // Market 1: marked SB_MKT_SKIP (dnb self-pair) -> skipped even though profitable
        let params = SurebetMarketBatchParams {
            now: 1000.0,
            max_age_sec: 60.0,
            total_stake: 100.0,
            round_to: 0.0,
            min_profit: 1.0,
            max_profit: f64::INFINITY,
            num_markets: 2,
            num_outcomes: 4,
            num_quotes: 6,
            num_books: 3,
            has_max_age: 1,
            _pad: [0; 7],
        };
        let mo = [0, 2, 4];
        let mf = [0, SB_MKT_SKIP];
        let oq = [0, 2, 4, 5, 6];
        let prices = [2.5, 2.1, 2.5, 1.9, 3.0, 3.0];
        let expiries = [1100.0; 6];
        let updates = [990.0; 6];
        let fams = [1, 2, 1, 2, 1, 2];
        let bids = [0, 1, 0, 1, 0, 1];
        let ballow = [1, 1, 1];
        let mut hits = [MaybeUninit::uninit(); 4];

        let (rc, cnt) = market_batch_safe(
            &params,
            &mo,
            Some(&mf),
            &oq,
            &prices,
            Some(&expiries),
            None,
            Some(&updates),
            None,
            &fams,
            Some(&bids),
            Some(&ballow),
            &mut hits,
        )
        .unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(cnt, 1);
        // SAFETY: `cnt == 1` guarantees `hits[0]` was initialized by `market_batch_safe`.
        let h0 = unsafe { hits[0].assume_init() };
        assert_eq!(h0.market_idx, 0);
        assert_eq!(h0.n_legs, 2);
        assert_eq!(&h0.quote_indices[..2], &[1, 0]); // outcome 0 swapped to idx 1 (2.1), outcome 1 kept idx 0 (2.5)
        assert!(h0.profit_pct > 14.0);

        // SB_MKT_PAIR_MODE with n_legs != 2 must return SB_INVALID_ARG
        let bad_params = SurebetMarketBatchParams {
            num_markets: 1,
            num_outcomes: 3,
            num_quotes: 3,
            ..params
        };
        let bad_mo = [0, 3];
        let bad_mf = [SB_MKT_PAIR_MODE];
        let bad_oq = [0, 1, 2, 3];
        let bad_p = [3.0, 3.0, 3.0];
        let bad_f = [1, 2, 3];
        let mut bad_hits = [MaybeUninit::uninit(); 1];
        assert_eq!(
            market_batch_safe(
                &bad_params,
                &bad_mo,
                Some(&bad_mf),
                &bad_oq,
                &bad_p,
                None,
                None,
                None,
                None,
                &bad_f,
                None,
                None,
                &mut bad_hits,
            ),
            Err(SB_INVALID_ARG)
        );
    }

    #[test]
    fn test_search_bug01_breakeven_rejection_and_overflow_propagation() {
        // 1) market_batch_safe (standard + PAIR_MODE) must reject exact break-even [2.25, 1.80]
        //    @ total=3.69, min_profit=1e-15 (old float calc_stakes gave +1.20e-14 > 1e-15).
        let mb_params = SurebetMarketBatchParams {
            now: 1000.0,
            max_age_sec: 0.0,
            total_stake: 3.69,
            round_to: 0.0,
            min_profit: 1e-15,
            max_profit: f64::INFINITY,
            num_markets: 2,
            num_outcomes: 4,
            num_quotes: 4,
            num_books: 0,
            has_max_age: 0,
            _pad: [0; 7],
        };
        let mo = [0, 2, 4];
        let mf = [0, SB_MKT_PAIR_MODE];
        let oq = [0, 1, 2, 3, 4];
        let prices = [2.25, 1.80, 2.25, 1.80];
        let fams = [1, 2, 1, 2];
        let mut hits = [MaybeUninit::uninit(); 4];
        let (rc, cnt) = market_batch_safe(
            &mb_params,
            &mo,
            Some(&mf),
            &oq,
            &prices,
            None,
            None,
            None,
            None,
            &fams,
            None,
            None,
            &mut hits,
        )
        .unwrap();
        assert_eq!(rc, SB_OK);
        assert_eq!(cnt, 0);

        // 2) line_best_safe must reject exact break-even [2.25, 1.80] @ total=3.69, min_profit=1e-15.
        let lb_params = SurebetLineBestParams {
            total_stake: 3.69,
            round_to: 0.0,
            min_profit: 1e-15,
            max_profit: f64::INFINITY,
            num_keys: 2,
            num_up_quotes: 1,
            num_down_quotes: 1,
            _pad: 0,
        };
        let lo = [2, 3];
        let hi = [0, 1];
        let uo = [0, 1, 1];
        let up = [2.25];
        let uf = [1];
        let doff = [0, 0, 1];
        let dp = [1.80];
        let df = [2];
        let (rc_lb, out_lb) = line_best_safe(
            &lb_params,
            &lo,
            &hi,
            None,
            None,
            &uo,
            &up,
            &uf,
            None,
            &doff,
            &dp,
            &df,
            None,
        )
        .unwrap();
        assert_eq!(rc_lb, SB_NONE);
        assert_eq!(out_lb.found, 0);

        // 3) Arithmetic SB_OVERFLOW from calc_stakes_into propagates cleanly in all search kernels
        //    (and FFI surebet_market_batch leaves *out_count == 0 so Python falls back without retry).
        let ovf_up = [1e308];
        let ovf_dp = [2.0];
        let ovf_lb_params = SurebetLineBestParams {
            total_stake: 100.0,
            min_profit: 0.0,
            ..lb_params
        };
        assert_eq!(
            line_best_safe(
                &ovf_lb_params,
                &lo,
                &hi,
                None,
                None,
                &uo,
                &ovf_up,
                &uf,
                None,
                &doff,
                &ovf_dp,
                &df,
                None,
            )
            .err(),
            Some(SB_OVERFLOW)
        );

        let ovf_ax_params = SurebetAxisChainParams {
            total_stake: 100.0,
            round_to: 0.0,
            min_profit: 0.0,
            max_profit: f64::INFINITY,
            n_items: 2,
            max_legs: 4,
            is_count: 1,
            mixed: 1,
            compute_stakes: 1,
            _pad: [0; 5],
        };
        let ax_lo = [SB_NEG_INF, 2];
        let ax_hi = [1, SB_POS_INF];
        let ax_pr = [1e308, 2.0];
        let ax_fam = [1, 2];
        let ax_oid = [10, 20];
        assert_eq!(
            axis_chain_safe(&ovf_ax_params, &ax_lo, &ax_hi, &ax_pr, &ax_fam, &ax_oid).err(),
            Some(SB_OVERFLOW)
        );

        let ovf_mb_params = SurebetMarketBatchParams {
            total_stake: 100.0,
            min_profit: 0.0,
            num_markets: 1,
            num_outcomes: 2,
            num_quotes: 2,
            ..mb_params
        };
        let ovf_mo = [0, 2];
        let ovf_oq = [0, 1, 2];
        let ovf_p = [1e308, 2.0];
        let ovf_f = [1, 2];
        let mut out_cnt: u32 = 99;
        let mut out_hits_arr = [SurebetMarketHit::default(); 2];
        let rc_ffi = unsafe {
            surebet_market_batch(
                &ovf_mb_params,
                ovf_mo.as_ptr(),
                std::ptr::null(),
                ovf_oq.as_ptr(),
                ovf_p.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                std::ptr::null(),
                std::ptr::null(),
                ovf_f.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                out_hits_arr.as_mut_ptr(),
                2,
                &mut out_cnt,
            )
        };
        assert_eq!(rc_ffi, SB_OVERFLOW);
        assert_eq!(out_cnt, 0);
    }
}
