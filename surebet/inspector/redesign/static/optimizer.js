// Optimalizátor vkladov: čistá logika bez DOM, spúšťa sa v prehliadači aj v Node (optimizer.test.mjs).
//
// Model výplaty ("outcomes"): každá noha pokrýva práve jeden výsledok trhu, výplata nohy = vklad × kurz.
// Zodpovedá `payout_basis == "market_outcomes"` v `surebet.arbitrage.allocation_presentation`; pre trhy s inou
// bázou (draw+OT, dnb/dc, intervaly) sa neoptimalizuje – pozri `supports()`. Peniaze sú v centoch (celé čísla).
//
// Poradie návrhov (zhoda so zadaním):
//   0. nosnosť zostatku (vklad, ktorý si nemožno dovoliť, nie je realizovateľný) – len pri zadaných zostatkoch
//   1. pokrytie každého výsledku (každý vklad > 0) – nepokrývajúca kombinácia sa nikdy nenavrhne
//   2. kladný zaručený zisk
//   3. skutočné ROI po zaokrúhlení (rozdiely do ROI_TOLERANCE_PP sa považujú za rovnaké, inak by vždy
//      vyhrala "špinavá" kombinácia o 0,001 p. b. lepšia než čistá)
//   4. čistota súm (všetky ÷10 > všetky ÷5 > celé eurá > centy)
//   5. najmenšia odchýlka od zamýšľaného vkladu/rozpočtu

// 0,1 p. b.: používateľov príklad 9,01 € → 9 € stojí ~0,05 p. b.; pri nižšej tolerancii by vždy vyhral „špinavý“ cent. Rozdiel voči najlepšiemu ROI vidno pri každom návrhu.
export const ROI_TOLERANCE_PP = 0.1;
export const GRIDS = [1000, 500, 100]; // 10 €, 5 €, 1 € v centoch
export const MAX_LEGS = 4; // reálne trhy majú 2–3 nohy; kombinatorika nad 4 nohy nie je overená

const TIER_BY_GRID = { 1000: 3, 500: 2, 100: 1 };
export const TIER_LABEL = { 3: "násobky 10 €", 2: "násobky 5 €", 1: "celé eurá", 0: "presné centy" };

export const toCents = (eur) => Math.round(Number(eur) * 100 + 1e-9);
export const fromCents = (c) => c / 100;

export function supports(basis) {
  return basis === "market_outcomes"; // chýbajúca/neznáma báza = fail-closed, optimalizovať sa nesmie
}

export function validPrices(prices) {
  return Array.isArray(prices) && prices.length >= 2 && prices.length <= MAX_LEGS &&
    prices.every((p) => typeof p === "number" && Number.isFinite(p) && p > 1);
}

// Vyhodnotenie vektora vkladov (v centoch). Výplata = zaokrúhlený vklad × kurz, ako v engine (round(s*price, 2)).
export function evaluate(prices, stakesC) {
  const payouts = stakesC.map((s, i) => Math.round(s * prices[i] + 1e-9));
  const total = stakesC.reduce((a, b) => a + b, 0);
  const covered = stakesC.length === prices.length && stakesC.every((s) => Number.isInteger(s) && s > 0);
  const worst = payouts.length ? Math.min(...payouts) : 0;
  const best = payouts.length ? Math.max(...payouts) : 0;
  const profit = worst - total;
  return {
    stakes: stakesC.slice(), payouts, total, worst, best, profit, covered,
    roi: total > 0 ? (profit / total) * 100 : null,
    profitable: covered && profit > 0,
    // zaručený zisk = rozdiel najhoršej výplaty a vkladu; najlepší stav ukazuje, o koľko môže byť vyšší
    spread: best - worst,
  };
}

export function tierOf(stakesC) {
  if (stakesC.every((s) => s % 1000 === 0)) return 3;
  if (stakesC.every((s) => s % 500 === 0)) return 2;
  if (stakesC.every((s) => s % 100 === 0)) return 1;
  return 0;
}

// Ideálne (matematicky presné) vklady so zhodnou výplatou. anchor = {index, stakeC} alebo budgetC.
export function idealStakes(prices, { anchor, budgetC } = {}) {
  const inv = prices.map((p) => 1 / p);
  const sum = inv.reduce((a, b) => a + b, 0);
  if (anchor) {
    const payout = anchor.stakeC * prices[anchor.index];
    return prices.map((p, i) => (i === anchor.index ? anchor.stakeC : payout / p));
  }
  return inv.map((x) => (budgetC * x) / sum);
}

function neighbours(valueC, grid, spread) {
  const base = Math.floor(valueC / grid);
  const out = [];
  for (let k = base - spread + 1; k <= base + spread; k++) if (k * grid >= 100) out.push(k * grid);
  return out;
}

function cartesian(lists, cap = 5000) {
  let acc = [[]];
  for (const list of lists) {
    const next = [];
    for (const prefix of acc) for (const v of list) { next.push([...prefix, v]); if (next.length >= cap) break; }
    acc = next;
    if (acc.length >= cap) break;
  }
  return acc;
}

/**
 * suggest({prices, anchorIndex?, anchorEur?, budgetEur?, balancesEur?})
 * Vráti {ideal, intendedTotalC, ranked[], keepAnchor, exact} alebo {error}.
 *  - anchorIndex+anchorEur: používateľ zadal vklad jednej nohy (vklad sa smie posunúť na čistú sumu).
 *  - budgetEur: zadaný celkový rozpočet, všetky vklady sa odvodia.
 *  - keepAnchor: najlepší návrh, ktorý ponecháva zadaný vklad presne (tým sa dopĺňa protinoha).
 */
export function suggest({ prices, anchorIndex = null, anchorEur = null, budgetEur = null, balancesEur = null, limit = 6 }) {
  if (!validPrices(prices)) return { error: "invalid_prices" };
  const hasAnchor = anchorIndex != null && Number.isInteger(anchorIndex) && anchorIndex >= 0 && anchorIndex < prices.length;
  const anchorC = hasAnchor ? toCents(anchorEur) : null;
  const budgetC = budgetEur != null ? toCents(budgetEur) : null;
  if (hasAnchor ? !(anchorC >= 100) : !(budgetC >= prices.length * 100)) return { error: "invalid_stake" };
  const ideal = idealStakes(prices, hasAnchor ? { anchor: { index: anchorIndex, stakeC: anchorC } } : { budgetC });
  const intendedTotal = ideal.reduce((a, b) => a + b, 0);
  const caps = balancesEur ? balancesEur.map((b) => (b == null ? Infinity : toCents(b))) : null;

  const seen = new Map();
  const add = (stakes) => {
    if (stakes.some((s) => !(s >= 100))) return;
    const key = stakes.join(",");
    if (!seen.has(key)) seen.set(key, stakes);
  };

  // presné centy – referenčný bod (kotva ponechaná, ostatné zaokrúhlené na centy)
  add(ideal.map((v, i) => (hasAnchor && i === anchorIndex ? anchorC : Math.round(v))));

  for (const grid of GRIDS) {
    const spreadOther = 2;
    const lists = ideal.map((v, i) => {
      if (hasAnchor && i === anchorIndex) {
        const around = neighbours(anchorC, grid, 2);
        if (!around.includes(anchorC)) around.push(anchorC);
        return around;
      }
      return null;
    });
    // ostatné nohy sa viažu na skutočný (možno posunutý) vklad kotvy, preto sa generujú vnorene
    if (hasAnchor) {
      for (const a of lists[anchorIndex]) {
        const idl = idealStakes(prices, { anchor: { index: anchorIndex, stakeC: a } });
        const others = idl.map((v, i) => (i === anchorIndex ? [a] : neighbours(v, grid, spreadOther)));
        for (const combo of cartesian(others)) add(combo);
      }
    } else {
      for (const combo of cartesian(ideal.map((v) => neighbours(v, grid, spreadOther)))) add(combo);
    }
  }

  const rows = [...seen.values()].map((stakes) => {
    const ev = evaluate(prices, stakes);
    const kept = hasAnchor && stakes[anchorIndex] === anchorC;
    // ponechaný vklad zadal používateľ, preto o čistote rozhodujú len ostatné nohy
    const tier = tierOf(kept ? stakes.filter((_, i) => i !== anchorIndex) : stakes);
    const over = caps ? stakes.map((s, i) => s > caps[i]) : stakes.map(() => false);
    return {
      ...ev, tier, tierLabel: TIER_LABEL[tier], overBalance: over, fitsBalance: !over.some(Boolean),
      anchorKept: hasAnchor ? stakes[anchorIndex] === anchorC : false,
      deviationC: Math.abs(ev.total - intendedTotal) + (hasAnchor ? Math.abs(stakes[anchorIndex] - anchorC) : 0),
    };
  }).filter((r) => r.covered);

  const bestRoi = Math.max(...rows.map((r) => (r.roi == null ? -Infinity : r.roi)));
  const bucket = (r) => Math.floor((bestRoi - r.roi) / ROI_TOLERANCE_PP + 1e-9);
  const cmp = (a, b) =>
    (caps ? Number(b.fitsBalance) - Number(a.fitsBalance) : 0) ||
    Number(b.profitable) - Number(a.profitable) ||
    (a.profitable && b.profitable ? bucket(a) - bucket(b) : b.roi - a.roi) ||
    b.tier - a.tier ||
    a.deviationC - b.deviationC ||
    b.roi - a.roi ||
    a.total - b.total;
  rows.sort(cmp);

  const keep = rows.filter((r) => r.anchorKept || !hasAnchor);
  return {
    ideal, intendedTotalC: Math.round(intendedTotal), roiTolerancePp: ROI_TOLERANCE_PP,
    ranked: pickVariety(rows, limit), keepAnchor: keep[0] || null,
    exact: rows.find((r) => r.tier === 0 && r.anchorKept !== false) || null,
    theoreticalRoi: (1 / prices.reduce((a, p) => a + 1 / p, 0) - 1) * 100,
  };
}

// Do zoznamu patrí najlepší návrh z každej úrovne čistoty (÷10, ÷5, celé €) a potom zvyšok podľa poradia;
// bez toho by prvých šesť riadkov bolo takmer identických.
function pickVariety(rows, limit) {
  const out = [];
  for (const tier of [3, 2, 1, 0]) {
    const r = rows.find((x) => x.tier === tier && !out.includes(x));
    if (r) out.push(r);
  }
  for (const r of rows) if (out.length < limit && !out.includes(r)) out.push(r);
  return out.sort((a, b) => rows.indexOf(a) - rows.indexOf(b)).slice(0, limit);
}

// Prepojené pole: zmena vkladu jednej nohy dopočíta ostatné (kotva ostáva presne tak, ako ju používateľ zadal).
export function linkedStakes(prices, index, eur, balancesEur = null) {
  const s = suggest({ prices, anchorIndex: index, anchorEur: eur, balancesEur });
  if (s.error) return s;
  return { ...s, applied: s.keepAnchor };
}
