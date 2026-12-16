import { api, bookKey, btn, fmt, h, ico, render, shared, toast } from './core.js';
import { evaluate, fromCents, idealStakes, linkedStakes, suggest, supports, toCents, validPrices } from './optimizer.js';

export const MAX_STAKE_EUR = 1_000_000;
export const MAX_STAKE_CENTS = 100_000_000;
export const MAX_PRICE = 100_000;

export const DEFAULT_EXECUTION_POLICY = Object.freeze({
  stake: 25,
  leg_limit: 15,
  daily_cap: 0,
  double_no_storno_action: 'warn',
  blocked_pairs: [],
  pair_risk_overrides: {},
});

export const CALC_BOOKS = Object.freeze([
  Object.freeze({ id: 'FortunaSK', key: 'fortuna', label: 'Fortuna', stornoOnline: true, stornoMinutes: 10, stornoShort: 'online storno 10 min' }),
  Object.freeze({ id: 'NikeSK', key: 'nike', label: 'Niké', stornoOnline: true, stornoMinutes: 5, stornoShort: 'online storno 5 min' }),
  Object.freeze({ id: 'Tipos', key: 'tipos', label: 'Tipos', stornoOnline: true, stornoMinutes: 1, stornoShort: 'online storno 1 min' }),
  Object.freeze({ id: 'TipsportSK', key: 'tipsport', label: 'Tipsport', stornoOnline: true, stornoMinutes: null, stornoShort: 'online storno (≥30 s)' }),
  Object.freeze({ id: 'MonacoBetSK', key: 'monacobet', label: 'MonacoBet', stornoOnline: true, stornoMinutes: null, stornoShort: 'online storno (≥30 s)' }),
  Object.freeze({ id: 'Synottip', key: 'synottip', label: 'SYNOTtip', stornoOnline: false, stornoMinutes: null, stornoShort: 'len telefonické storno' }),
  Object.freeze({ id: 'Stake', key: 'stake', label: 'Stake', stornoOnline: false, stornoMinutes: null, stornoShort: 'bez storna' }),
]);

const STANDALONE_EXAMPLES = Object.freeze([
  Object.freeze({
    id: 'tipos-cap',
    label: 'Tipos limit 4 €',
    leg1Mode: 'cap',
    books: ['Tipos', 'FortunaSK'],
    prices: ['2,15', '2,05'],
    stake: '4',
  }),
  Object.freeze({
    id: 'accepted-exact',
    label: 'Prijaté 4,13 €',
    leg1Mode: 'accepted',
    books: ['Tipos', 'FortunaSK'],
    prices: ['2,15', '2,05'],
    stake: '4,13',
  }),
  Object.freeze({
    id: 'odds-drop',
    label: 'Pokles kurzu (storno)',
    leg1Mode: 'accepted',
    books: ['Tipos', 'FortunaSK'],
    prices: ['2,15', '1,95'],
    stake: '4,13',
  }),
]);

const euros = cents => (Number.isFinite(cents) ? fmt.eur(fromCents(cents)) : '–');
const field = (label, value, max = MAX_STAKE_EUR) => h('input', { type: 'number', inputmode: 'decimal',
  min: 0.01, max, step: 0.01, value, 'aria-label': label });

const POLICY_CAP_KEYS = ['stake', 'leg_limit', 'daily_cap'];

function mergePolicy(rawPolicy) {
  const out = { ...DEFAULT_EXECUTION_POLICY };
  if (rawPolicy && typeof rawPolicy === 'object') {
    for (const [k, v] of Object.entries(rawPolicy)) {
      if (v !== undefined) out[k] = v;
    }
  }
  return out;
}

/**
 * Safely parse a EUR stake/cap input into integer cents without ever passing
 * scientific notation, non-finite numbers, or unsafe values to `calcApi.parseCents` / `BigInt`.
 */
function parseSafeCents(raw, calcApi, { allowZero = false, maxCents = MAX_STAKE_CENTS } = {}) {
  const maxEur = maxCents / 100;
  if (raw == null || typeof raw === 'boolean' || typeof raw === 'symbol' || typeof raw === 'object') {
    return { ok: false, reason: 'invalid' };
  }
  if (typeof raw === 'bigint') {
    if (raw < 0n || (!allowZero && raw === 0n)) return { ok: false, reason: 'invalid' };
    if (raw > BigInt(Math.floor(maxEur))) return { ok: false, reason: 'range' };
    const cents = Number(raw) * 100;
    return Number.isSafeInteger(cents) && cents <= maxCents
      ? { ok: true, cents }
      : { ok: false, reason: 'range' };
  }
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw)) return { ok: false, reason: 'invalid' };
    if (raw < 0 || (!allowZero && raw <= 0)) return { ok: false, reason: 'invalid' };
    if (raw > maxEur) return { ok: false, reason: 'range' };
    if (raw === 0 || raw < 0.01) return allowZero ? { ok: true, cents: 0 } : { ok: false, reason: 'invalid' };
    let cents;
    try {
      cents = typeof calcApi?.parseCents === 'function'
        ? calcApi.parseCents(raw)
        : Math.floor(raw * 100 + 1e-9);
    } catch {
      return { ok: false, reason: 'invalid' };
    }
    if (!Number.isSafeInteger(cents) || cents < 0 || (!allowZero && cents <= 0) || cents > maxCents) {
      return { ok: false, reason: cents > maxCents ? 'range' : 'invalid' };
    }
    return { ok: true, cents };
  }
  if (typeof raw === 'string') {
    const s = raw.trim().replace(/\s+/g, '');
    if (!s) return { ok: false, reason: 'empty' };
    if (/[eE]/.test(s)) return { ok: false, reason: 'invalid' };
    const m = /^(\d+)(?:[.,](\d*))?$/.exec(s);
    if (!m) return { ok: false, reason: 'invalid' };
    const intStr = m[1].replace(/^0+(?=\d)/, '');
    const fracStr = m[2] || '';
    const maxIntDigits = String(Math.floor(maxEur)).length;
    if (intStr.length > maxIntDigits) return { ok: false, reason: 'range' };
    const intVal = Number(intStr);
    if (!Number.isSafeInteger(intVal) || intVal > maxEur) return { ok: false, reason: 'range' };
    if (intVal === maxEur && /[1-9]/.test(fracStr)) return { ok: false, reason: 'range' };
    const normalized = fracStr ? `${intStr}.${fracStr.slice(0, 2)}` : intStr;
    let cents;
    try {
      cents = typeof calcApi?.parseCents === 'function'
        ? calcApi.parseCents(normalized)
        : (intVal * 100 + Number((fracStr + '00').slice(0, 2)));
    } catch {
      return { ok: false, reason: 'invalid' };
    }
    if (!Number.isSafeInteger(cents) || cents < 0 || (!allowZero && cents <= 0) || cents > maxCents) {
      return { ok: false, reason: cents > maxCents ? 'range' : 'invalid' };
    }
    return { ok: true, cents };
  }
  return { ok: false, reason: 'invalid' };
}

/**
 * Safely parse a decimal odd (> 1 and <= MAX_PRICE), rejecting scientific notation
 * and non-finite inputs before calling `calcApi.parsePrice` / `BigInt`.
 */
function parseSafePrice(raw, calcApi) {
  if (raw == null || typeof raw === 'boolean' || typeof raw === 'symbol' || typeof raw === 'object') {
    return null;
  }
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw) || raw <= 1 || raw > MAX_PRICE) return null;
    try {
      const p = typeof calcApi?.parsePrice === 'function' ? calcApi.parsePrice(raw) : raw;
      return Number.isFinite(p) && p > 1 && p <= MAX_PRICE ? p : null;
    } catch {
      return null;
    }
  }
  if (typeof raw === 'string') {
    const s = raw.trim().replace(/\s+/g, '');
    if (!s || /[eE]/.test(s)) return null;
    const m = /^(\d+)(?:[.,](\d+))?$/.exec(s);
    if (!m) return null;
    const intStr = m[1].replace(/^0+(?=\d)/, '');
    const fracStr = m[2] || '';
    if (intStr.length > String(MAX_PRICE).length) return null;
    const intVal = Number(intStr);
    if (!Number.isSafeInteger(intVal) || intVal > MAX_PRICE) return null;
    if (intVal === MAX_PRICE && /[1-9]/.test(fracStr)) return null;
    const bounded = fracStr.length > 20 ? `${intStr}.${fracStr.slice(0, 20)}` : `${intStr}${fracStr ? `.${fracStr}` : ''}`;
    try {
      const p = typeof calcApi?.parsePrice === 'function' ? calcApi.parsePrice(bounded) : Number(bounded);
      return Number.isFinite(p) && p > 1 && p <= MAX_PRICE ? p : null;
    } catch {
      return null;
    }
  }
  return null;
}

function parseSafePolicy(rawPolicy, calcApi) {
  const merged = mergePolicy(rawPolicy);
  const sanitized = { ...merged };
  for (const key of POLICY_CAP_KEYS) {
    const val = merged[key];
    if (val == null || val === '' || (typeof val === 'string' && val.trim() === '')) {
      sanitized[key] = 0;
      continue;
    }
    const parsed = parseSafeCents(val, calcApi, { allowZero: true, maxCents: MAX_STAKE_CENTS });
    if (!parsed.ok) {
      return { ok: false, policy: sanitized, invalidField: key };
    }
    sanitized[key] = parsed.cents / 100;
  }
  return { ok: true, policy: sanitized, invalidField: null };
}

function normalizeOrigIndices(rawIndices, count) {
  if (!Number.isInteger(count) || count <= 0) return [];
  if (Array.isArray(rawIndices) && rawIndices.length === count) {
    const seen = new Set();
    let valid = true;
    for (const idx of rawIndices) {
      if (!Number.isInteger(idx) || idx < 0 || idx >= count || seen.has(idx)) {
        valid = false;
        break;
      }
      seen.add(idx);
    }
    if (valid) return rawIndices.slice();
  }
  return Array.from({ length: count }, (_, i) => i);
}

/**
 * Remap an array ordered by displayed (storno) leg index back to original `row.scannerRow.legs` order.
 * `origIndices[displayIdx]` is the original leg index in `scannerRow.legs`.
 */
export function remapStakesToOrigOrder(values, origIndices) {
  if (!Array.isArray(values)) return [];
  const norm = normalizeOrigIndices(origIndices, values.length);
  const out = new Array(values.length);
  for (let displayIdx = 0; displayIdx < values.length; displayIdx++) {
    out[norm[displayIdx]] = values[displayIdx];
  }
  return out;
}

function resolveCalcRow(row, opts) {
  if (!row) return { displayRow: null, origIndices: [] };
  const baseLegs = Array.isArray(row.legs) ? row.legs : [];
  if (Array.isArray(opts?.orderedLegs) && opts.orderedLegs.length > 0) {
    const wrapped = opts.orderedLegs.every(item => item && typeof item === 'object' && item.leg && typeof item.leg === 'object');
    const orderedLegs = wrapped ? opts.orderedLegs.map(item => item.leg) : opts.orderedLegs.slice();
    let inferredIndices = null;
    if (wrapped && opts.orderedLegs.every(item => Number.isInteger(item.legIndex))) {
      inferredIndices = opts.orderedLegs.map(item => item.legIndex);
    } else if (!wrapped && baseLegs.length === orderedLegs.length) {
      const idxByRef = orderedLegs.map(leg => baseLegs.indexOf(leg));
      if (idxByRef.every(i => i >= 0) && new Set(idxByRef).size === orderedLegs.length) {
        inferredIndices = idxByRef;
      }
    }
    const origIndices = normalizeOrigIndices(opts?.origIndices ?? inferredIndices, orderedLegs.length);
    return {
      displayRow: { ...row, legs: orderedLegs },
      origIndices,
    };
  }
  const origIndices = normalizeOrigIndices(opts?.origIndices, baseLegs.length);
  return { displayRow: row, origIndices };
}

function canonicalBookId(name, calcApi = globalThis.SurebetExecution?.calc) {
  const s = String(name ?? '').trim();
  if (!s) return 'FortunaSK';
  const fromCalc = typeof calcApi?.canonicalBookmaker === 'function' ? calcApi.canonicalBookmaker(s) : '';
  const hitCalc = CALC_BOOKS.find(b => b.id === fromCalc);
  if (hitCalc) return hitCalc.id;
  const folded = s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z]/g, '');
  const hitFold = CALC_BOOKS.find(b =>
    b.id.toLowerCase() === folded || b.key === folded || b.label.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase() === folded);
  if (hitFold) return hitFold.id;
  const key = bookKey(s);
  const hitKey = key && CALC_BOOKS.find(b => b.key === key);
  return hitKey ? hitKey.id : s;
}

function bookMeta(name, calcApi) {
  const id = canonicalBookId(name, calcApi);
  return CALC_BOOKS.find(b => b.id === id) || {
    id, key: bookKey(id), label: id || 'Stávkovka', stornoOnline: null, stornoMinutes: null, stornoShort: 'storno neoverené',
  };
}

function fmtEurSafe(cents, calcApi) {
  if (cents == null || !Number.isFinite(cents)) return '–';
  return typeof calcApi?.fmtEUR === 'function' ? calcApi.fmtEUR(cents) : euros(cents);
}

function fmtSignedEur(cents, calcApi) {
  if (cents == null || !Number.isFinite(cents)) return '–';
  const txt = fmtEurSafe(cents, calcApi);
  return cents > 0 ? `+${txt}` : txt;
}

function fmtPriceInput(price, calcApi) {
  if (!Number.isFinite(price) || price <= 1 || price > MAX_PRICE) return '';
  if (typeof calcApi?.fmtPrice === 'function') return calcApi.fmtPrice(price);
  return String(price).replace('.', ',');
}

function invalidPlan(error, extra = {}) {
  return {
    valid: false,
    error,
    stakesCents: null,
    pairedWholeEuros: 0,
    totalCents: 0,
    scenarioNetsCents: null,
    worstNetCents: null,
    roiPct: null,
    overCapFixed: false,
    pairBlocks: [],
    pairWarnings: [],
    verdict: null,
    verdictTone: 'warn',
    verdictLabel: '',
    verdictDetail: '',
    anchorClamped: false,
    ...extra,
  };
}

/**
 * Pure BigInt whole-euro reduced-stake & live odds-move recalculator.
 * Delegates all cent/profit math to `SurebetExecution.calc` (ZERO floating-point profit math).
 */
export function recalcExecutionPlan(input, calcApi = globalThis.SurebetExecution?.calc) {
  if (!calcApi || typeof calcApi.scenarioNets !== 'function' || typeof calcApi.bestCounterpart !== 'function') {
    return invalidPlan('Výpočtový modul (SurebetExecution.calc) nie je načítaný.');
  }
  const legs = Array.isArray(input?.legs) ? input.legs : null;
  if (!legs || legs.length !== 2) {
    return invalidPlan('Prepočet podporuje práve 2 nohy.');
  }

  const anchorIndex = input?.anchorIndex === 1 ? 1 : 0;
  const partnerIndex = 1 - anchorIndex;
  const leg1Mode = input?.leg1Mode === 'accepted' ? 'accepted' : 'cap';

  const parsedPolicy = parseSafePolicy(input?.policy, calcApi);
  if (!parsedPolicy.ok) {
    return invalidPlan('Zadajte platný limit do 1 000 000 €.', {
      anchorIndex, partnerIndex, leg1Mode,
    });
  }
  const policy = parsedPolicy.policy;
  const cap = calcApi.capsWhole(policy);

  const pairRisk = typeof calcApi.evaluatePairRisk === 'function'
    ? calcApi.evaluatePairRisk(legs, policy)
    : { blocks: [], warnings: [] };
  const pairBlocks = Array.isArray(pairRisk?.blocks) ? pairRisk.blocks : [];
  const pairWarnings = Array.isArray(pairRisk?.warnings) ? pairRisk.warnings : [];

  const rawPrices = [0, 1].map(i => (
    Array.isArray(input?.livePrices) && input.livePrices[i] !== undefined
      ? input.livePrices[i]
      : legs[i]?.price
  ));
  const prices = rawPrices.map(p => parseSafePrice(p, calcApi));
  if (prices[0] == null || prices[1] == null) {
    return invalidPlan('Zadajte oba kurzy vyššie ako 1 (max. 100 000).', {
      anchorIndex, partnerIndex, leg1Mode, caps: cap, pairBlocks, pairWarnings,
    });
  }

  const parsedAnchor = parseSafeCents(input?.anchorStakeInput, calcApi, { allowZero: false, maxCents: MAX_STAKE_CENTS });
  if (!parsedAnchor.ok) {
    return invalidPlan('Zadajte kladný vklad do 1 000 000 €.', {
      anchorIndex, partnerIndex, leg1Mode, prices, caps: cap, pairBlocks, pairWarnings,
    });
  }
  const parsedAnchorCents = parsedAnchor.cents;

  let stakesCents;
  let scenarioNetsCents;
  let worstNetCents;
  try {
    if (leg1Mode === 'accepted') {
      stakesCents = calcApi.fitFixed(anchorIndex, parsedAnchorCents, prices, cap);
    } else {
      const anchorWholeEuros = calcApi.wholeEuros(parsedAnchorCents);
      if (!Number.isSafeInteger(anchorWholeEuros) || anchorWholeEuros < 1 || anchorWholeEuros > MAX_STAKE_EUR) {
        return invalidPlan('Znížený limit musí byť aspoň 1 € (celé eurá, max. 1 000 000 €).', {
          anchorIndex, partnerIndex, leg1Mode, prices, caps: cap, pairBlocks, pairWarnings,
        });
      }
      stakesCents = calcApi.fitSuggested(anchorIndex, anchorWholeEuros, prices, cap);
    }

    if (!Array.isArray(stakesCents) || stakesCents.length !== 2
        || !stakesCents.every(v => Number.isSafeInteger(v) && v >= 0)) {
      return invalidPlan('Zadajte kladný vklad do 1 000 000 €.', {
        anchorIndex, partnerIndex, leg1Mode, prices, caps: cap, pairBlocks, pairWarnings,
      });
    }

    scenarioNetsCents = calcApi.scenarioNets(stakesCents[0], prices[0], stakesCents[1], prices[1]);
    worstNetCents = scenarioNetsCents
      ? calcApi.worstNetCents(stakesCents[0], prices[0], stakesCents[1], prices[1])
      : null;
  } catch {
    return invalidPlan('Zadajte kladný vklad do 1 000 000 €.', {
      anchorIndex, partnerIndex, leg1Mode, prices, caps: cap, pairBlocks, pairWarnings,
    });
  }

  const pairedWholeEuros = Math.max(0, Math.round((stakesCents[partnerIndex] || 0) / 100));
  const totalCents = (stakesCents[0] || 0) + (stakesCents[1] || 0);
  if (!Number.isSafeInteger(totalCents) || !Number.isSafeInteger(pairedWholeEuros)
      || (scenarioNetsCents && !scenarioNetsCents.every(Number.isSafeInteger))
      || (worstNetCents != null && !Number.isSafeInteger(worstNetCents))) {
    return invalidPlan('Zadajte kladný vklad do 1 000 000 €.', {
      anchorIndex, partnerIndex, leg1Mode, prices, caps: cap, pairBlocks, pairWarnings,
    });
  }
  const rawRoi = worstNetCents != null && totalCents > 0 ? (worstNetCents / totalCents) * 100 : null;
  const roiPct = rawRoi != null && Number.isFinite(rawRoi) ? rawRoi : null;

  const legCapCents = Number.isFinite(cap.legCapEuros) ? cap.legCapEuros * 100 : Infinity;
  const overCapFixed = leg1Mode === 'accepted' && (
    totalCents > cap.totalCapCents
    || stakesCents[0] > legCapCents
    || stakesCents[1] > legCapCents
  );
  const anchorClamped = leg1Mode === 'cap' && stakesCents[anchorIndex] > 0 && stakesCents[anchorIndex] < parsedAnchorCents;

  const anchorNum = anchorIndex + 1;
  const partnerNum = partnerIndex + 1;
  let verdict;
  let verdictTone;
  let verdictLabel;
  let verdictDetail;

  if (pairBlocks.length > 0) {
    verdict = 'blocked';
    verdictTone = 'bad';
    verdictLabel = 'Blokované pravidlom páru';
    verdictDetail = pairBlocks[0]?.message || 'Tento pár stávkoviek je blokovaný v pravidlách exekúcie.';
  } else if (leg1Mode === 'accepted' && (worstNetCents == null || worstNetCents <= 0 || overCapFixed)) {
    verdict = 'cancel_first';
    verdictTone = 'bad';
    verdictLabel = `Stornovať ${anchorNum}. nohu`;
    if (overCapFixed && (pairedWholeEuros <= 0 || worstNetCents == null)) {
      verdictDetail = `Prijatý vklad ${fmtEurSafe(stakesCents[anchorIndex], calcApi)} prekračuje limit a pre ${partnerNum}. nohu nezostáva miesto — stornujte ${anchorNum}. nohu v okne.`;
    } else if (overCapFixed) {
      verdictDetail = `Prijatý vklad ${fmtEurSafe(stakesCents[anchorIndex], calcApi)} prekračuje nastavený limit — stornujte ${anchorNum}. nohu v okne.`;
    } else if (pairedWholeEuros <= 0 || worstNetCents == null) {
      verdictDetail = `Pod nastaveným limitom nezostáva miesto pre ${partnerNum}. nohu — stornujte ${anchorNum}. nohu v okne.`;
    } else if (worstNetCents < 0) {
      verdictDetail = `Pri novom kurze je garantovaná strata ${fmtEurSafe(worstNetCents, calcApi)} — stornujte ${anchorNum}. nohu v okne.`;
    } else {
      verdictDetail = `Pri novom kurze je minimálny zisk ${fmtEurSafe(0, calcApi)} — zvážte storno ${anchorNum}. nohy v okne.`;
    }
  } else if (leg1Mode === 'cap' && (worstNetCents == null || worstNetCents <= 0)) {
    verdict = 'cancel_none';
    verdictTone = worstNetCents === 0 ? 'warn' : 'bad';
    verdictLabel = 'Nepodávať';
    if (pairedWholeEuros <= 0 || worstNetCents == null) {
      verdictDetail = `V rámci nastavených limitov nie je možné zostaviť ${partnerNum}. nohu za celé eurá — nepodávajte.`;
    } else if (worstNetCents < 0) {
      verdictDetail = `Pri celoeurovom vklade je garantovaná strata ${fmtEurSafe(worstNetCents, calcApi)} — nepodávajte.`;
    } else {
      verdictDetail = `Pri celoeurovom vklade je minimálny zisk ${fmtEurSafe(0, calcApi)} — nepodávajte.`;
    }
  } else {
    verdict = 'continue';
    verdictTone = pairWarnings.length > 0 ? 'warn' : 'ok';
    verdictLabel = 'Pokračovať';
    verdictDetail = `Podajte ${partnerNum}. nohu za ${pairedWholeEuros} € · min. zisk +${fmtEurSafe(worstNetCents, calcApi)}`;
  }

  return {
    valid: true,
    error: null,
    stakesCents,
    pairedWholeEuros,
    totalCents,
    scenarioNetsCents,
    worstNetCents,
    roiPct,
    overCapFixed,
    pairBlocks,
    pairWarnings,
    verdict,
    verdictTone,
    verdictLabel,
    verdictDetail,
    anchorIndex,
    partnerIndex,
    leg1Mode,
    prices,
    caps: cap,
    anchorClamped,
  };
}

function split(prices, budgetC) {
  const ideal = idealStakes(prices, { budgetC });
  const stakes = ideal.map(Math.floor);
  const remaining = budgetC - stakes.reduce((a, b) => a + b, 0);
  const order = ideal.map((v, i) => ({ i, fraction: v - stakes[i] })).sort((a, b) => b.fraction - a.fraction);
  for (const { i } of order.slice(0, remaining)) stakes[i]++;
  return stakes;
}

async function record(button, row, result, origIndices = null) {
  if (!row || !result || !row.scannerRow || row.deadline <= Date.now() / 1000 || button.disabled) return;
  button.disabled = true;
  const raw = row.scannerRow;
  const hasOrigMap = Array.isArray(origIndices) && origIndices.length === result.stakes.length;
  const orderedStakes = hasOrigMap ? remapStakesToOrigOrder(result.stakes, origIndices) : result.stakes;
  const orderedPayouts = hasOrigMap ? remapStakesToOrigOrder(result.payouts, origIndices) : result.payouts;
  const payload = {
    client_request_id: crypto.randomUUID(), stakes_eur: orderedStakes.map(fromCents),
    calc: { basis: 'market_outcomes', payouts_eur: orderedPayouts.map(fromCents), total_eur: result.total / 100,
      worst_eur: result.worst / 100, profit_eur: result.profit / 100, roi_pct: result.roi },
    opportunity: { key: raw.key, episode: raw.first_seen, market: raw.market, start: raw.start, legs: raw.legs, raw },
  };
  try {
    const data = await api.post('/api/app/bets', payload);
    if (data.bet?.client_request_id !== payload.client_request_id) throw new Error();
    shared.set({ balances: data.balances });
    toast('Stávka je v BetTrackeri. Výsledok doplníte ručne.', 'ok');
    location.hash = 'tracker';
  } catch (e) {
    if (e.body?.error === 'insufficient_balance') toast('V Zostatkoch doplňte voľné prostriedky pre vybrané stávkovky.', 'warn');
    else toast(e.body?.message || 'Zápis sa nepodarilo potvrdiť. Skontrolujte BetTracker.', 'error');
    button.disabled = false;
  }
}

function buildRecalcPane(row, opts = {}) {
  const calcApi = opts?.calcApi || globalThis.SurebetExecution?.calc;
  const policy = mergePolicy(opts?.policy);
  const initPol = parseSafePolicy(policy, calcApi);
  const safeInitPolicy = initPol.ok ? initPol.policy : DEFAULT_EXECUTION_POLICY;
  const initialCaps = typeof calcApi?.capsWhole === 'function'
    ? calcApi.capsWhole(safeInitPolicy)
    : { legCapEuros: 15, totalCapEuros: 25, totalCapCents: 2500 };

  const initialLeg0Stake = (() => {
    if (!row) return '4';
    const s = Number(row.legs[0]?.stake);
    if (!Number.isFinite(s) || s < 1) {
      return String(Math.min(10, Number.isFinite(initialCaps.legCapEuros) ? initialCaps.legCapEuros : 10));
    }
    const cappedStake = Math.min(Math.floor(s), MAX_STAKE_EUR);
    const room = Number.isFinite(initialCaps.totalCapEuros) ? Math.max(1, initialCaps.totalCapEuros - 1) : MAX_STAKE_EUR;
    const legCap = Number.isFinite(initialCaps.legCapEuros) ? initialCaps.legCapEuros : MAX_STAKE_EUR;
    return String(Math.max(1, Math.min(cappedStake, legCap, room)));
  })();

  const state = {
    leg1Mode: 'cap',
    activeExample: row ? null : 'tipos-cap',
    legs: row
      ? row.legs.slice(0, 2).map(l => ({
        bookmaker: canonicalBookId(l.bookmaker, calcApi),
        priceInput: fmtPriceInput(Number(l.price), calcApi),
        selection: l.selection_name || l.bet_label || l.outcome || '',
      }))
      : [
        { bookmaker: 'Tipos', priceInput: '2,15', selection: '' },
        { bookmaker: 'FortunaSK', priceInput: '2,05', selection: '' },
      ],
    anchorStakeInput: initialLeg0Stake,
  };

  const textInput = (label, value, placeholder = '') => h('input', {
    type: 'text',
    inputmode: 'decimal',
    autocomplete: 'off',
    value,
    placeholder,
    'aria-label': label,
  });

  const bookSelect = (label, selectedId) => {
    const list = CALC_BOOKS.some(b => b.id === selectedId)
      ? CALC_BOOKS
      : [...CALC_BOOKS, { id: selectedId, label: selectedId }];
    const sel = h('select', { 'aria-label': label },
      list.map(b => h('option', { value: b.id, selected: b.id === selectedId }, b.label)));
    sel.value = selectedId;
    return sel;
  };

  // Mode toggle: cap vs accepted
  const modeBtnCap = h('button', { type: 'button', dataset: { legMode: 'cap' } }, 'Znížený limit (€)');
  const modeBtnAcc = h('button', { type: 'button', dataset: { legMode: 'accepted' } }, 'Prijatý vklad (presne)');
  const submode = h('div', { class: 'segments p-calc-submode', role: 'group', 'aria-label': 'Režim 1. nohy' }, modeBtnCap, modeBtnAcc);

  // Leg 1 controls
  const book0 = bookSelect('Stávkovka 1. nohy', state.legs[0].bookmaker);
  const price0 = textInput('Kurz 1. nohy', state.legs[0].priceInput, 'napr. 2,15');
  const stake0LabelText = h('span', 'Znížený limit (€)');
  const stake0 = textInput('Vklad alebo znížený limit 1. nohy (€)', state.anchorStakeInput, 'napr. 4');
  const leg0Badge = h('span', { class: 'p-calc-role' });
  const leg0Sel = h('span', { class: 'p-calc-sel' });
  const leg0Meta = h('div', { class: 'p-calc-leg-meta' });

  // Leg 2 controls
  const book1 = bookSelect('Stávkovka 2. nohy', state.legs[1].bookmaker);
  const price1 = textInput('Kurz 2. nohy', state.legs[1].priceInput, 'napr. 2,05');
  const partnerStakeVal = h('strong', { class: 'p-calc-paired-val' }, '–');
  const leg1Sel = h('span', { class: 'p-calc-sel' });
  const leg1Meta = h('div', { class: 'p-calc-leg-meta' });

  // Policy strip (editable in standalone, compact read-only in inline)
  const totalCapInput = !row ? textInput('Celkový maximálny vklad (€)', safeInitPolicy.stake ? String(safeInitPolicy.stake) : '', '25') : null;
  const legCapInput = !row ? textInput('Maximálny vklad na nohu (€)', safeInitPolicy.leg_limit ? String(safeInitPolicy.leg_limit) : '', '15') : null;
  const policyStrip = h('div', { class: 'p-calc-policy' });

  // Standalone quick example chips
  const chipButtons = !row
    ? STANDALONE_EXAMPLES.map(ex => h('button', {
      type: 'button',
      class: 'btn chip p-calc-chip',
      dataset: { example: ex.id },
      onclick: () => applyExample(ex),
    }, ex.label))
    : [];
  const chipsRow = !row
    ? h('div', { class: 'p-calc-chips', role: 'group', 'aria-label': 'Rýchle príklady' },
      h('span', { class: 'p-calc-chips-label' }, 'Príklady:'),
      chipButtons)
    : null;

  const output = h('div', { class: 'p-calc-output', 'aria-live': 'polite' });

  function renderInvalidOutput(message) {
    partnerStakeVal.textContent = '–';
    partnerStakeVal.className = 'p-calc-paired-val is-muted';
    render(output,
      h('div', { class: 'p-calc-verdict p-tone-warn', dataset: { verdict: 'invalid' } },
        h('div', { class: 'p-calc-verdict-top' },
          h('span', { class: 'p-calc-verdict-title' }, ico('info', { size: 17 }), h('strong', message)))));
  }

  function syncPolicyText() {
    if (!row) return;
    const liveCalcApi = opts?.calcApi || globalThis.SurebetExecution?.calc;
    const parsedPol = parseSafePolicy(policy, liveCalcApi);
    if (!parsedPol.ok) {
      render(policyStrip, ico('shield', { size: 14 }), h('span', 'Limity: neplatná hodnota'));
      return;
    }
    const cap = typeof liveCalcApi?.capsWhole === 'function' ? liveCalcApi.capsWhole(parsedPol.policy) : initialCaps;
    const parts = [];
    if (Number.isFinite(cap.totalCapEuros)) parts.push(`Celkom max ${cap.totalCapEuros} €`);
    if (Number.isFinite(cap.legCapEuros)) parts.push(`Noha max ${cap.legCapEuros} €`);
    render(policyStrip,
      ico('shield', { size: 14 }),
      h('span', parts.length ? `Limity: ${parts.join(' · ')}` : 'Limity: bez stropu'));
  }

  if (!row) {
    const syncStandalonePolicy = () => {
      try {
        const totalRaw = String(totalCapInput.value ?? '').trim();
        const legRaw = String(legCapInput.value ?? '').trim();
        policy.stake = totalRaw === '' ? 0 : totalRaw;
        policy.leg_limit = legRaw === '' ? 0 : legRaw;
        state.activeExample = null;
        recompute();
      } catch {
        renderInvalidOutput('Zadajte platný limit do 1 000 000 €.');
      }
    };
    totalCapInput.oninput = syncStandalonePolicy;
    legCapInput.oninput = syncStandalonePolicy;
    render(policyStrip,
      h('span', { class: 'p-calc-policy-title' }, ico('shield', { size: 14 }), 'Limity'),
      h('label', { class: 'p-calc-policy-field' }, h('span', 'Celkom max (€)'), totalCapInput),
      h('label', { class: 'p-calc-policy-field' }, h('span', 'Noha max (€)'), legCapInput),
      Number.isFinite(safeInitPolicy.daily_cap) && safeInitPolicy.daily_cap > 0
        && h('span', { class: 'p-calc-policy-note' }, `Denný strop ${safeInitPolicy.daily_cap} €`));
  } else {
    syncPolicyText();
  }

  function applyExample(ex) {
    state.leg1Mode = ex.leg1Mode;
    state.activeExample = ex.id;
    state.legs[0].bookmaker = ex.books[0];
    state.legs[1].bookmaker = ex.books[1];
    state.legs[0].priceInput = ex.prices[0];
    state.legs[1].priceInput = ex.prices[1];
    state.anchorStakeInput = ex.stake;
    book0.value = ex.books[0];
    book1.value = ex.books[1];
    price0.value = ex.prices[0];
    price1.value = ex.prices[1];
    stake0.value = ex.stake;
    recompute();
  }

  function swapLegs() {
    const tmp = state.legs[0];
    state.legs[0] = state.legs[1];
    state.legs[1] = tmp;
    state.activeExample = null;
    book0.value = state.legs[0].bookmaker;
    book1.value = state.legs[1].bookmaker;
    price0.value = state.legs[0].priceInput;
    price1.value = state.legs[1].priceInput;
    recompute();
  }

  const safeRecompute = fn => () => {
    try {
      if (fn) fn();
      recompute();
    } catch {
      renderInvalidOutput('Zadajte platné kurzy a kladný vklad do 1 000 000 €.');
    }
  };

  modeBtnCap.onclick = safeRecompute(() => { state.leg1Mode = 'cap'; state.activeExample = null; });
  modeBtnAcc.onclick = safeRecompute(() => { state.leg1Mode = 'accepted'; state.activeExample = null; });

  book0.onchange = safeRecompute(() => { state.legs[0].bookmaker = book0.value; state.activeExample = null; });
  book1.onchange = safeRecompute(() => { state.legs[1].bookmaker = book1.value; state.activeExample = null; });
  price0.oninput = safeRecompute(() => { state.legs[0].priceInput = price0.value; state.activeExample = null; });
  price1.oninput = safeRecompute(() => { state.legs[1].priceInput = price1.value; state.activeExample = null; });
  stake0.oninput = safeRecompute(() => { state.anchorStakeInput = stake0.value; state.activeExample = null; });

  function recompute() {
    try {
      const liveCalcApi = opts?.calcApi || globalThis.SurebetExecution?.calc;
      const isAcc = state.leg1Mode === 'accepted';
      modeBtnCap.setAttribute('aria-pressed', String(!isAcc));
      modeBtnAcc.setAttribute('aria-pressed', String(isAcc));
      if (!isAcc) {
        modeBtnCap.setAttribute('aria-current', 'true');
        modeBtnAcc.removeAttribute('aria-current');
      } else {
        modeBtnAcc.setAttribute('aria-current', 'true');
        modeBtnCap.removeAttribute('aria-current');
      }

      stake0LabelText.textContent = isAcc ? 'Prijatý vklad (€)' : 'Znížený limit (€)';
      stake0.placeholder = isAcc ? 'napr. 4,13' : 'napr. 4';
      stake0.setAttribute('aria-label', isAcc ? 'Prijatý vklad 1. nohy (€)' : 'Znížený limit 1. nohy (€)');
      leg0Badge.textContent = isAcc ? 'Už prijatá · presne' : 'Kotva · celé €';
      leg0Badge.className = `p-calc-role ${isAcc ? 'is-accepted' : ''}`.trim();

      for (const chip of chipButtons) {
        chip.classList.toggle('on', chip.dataset.example === state.activeExample);
      }

      leg0Sel.textContent = state.legs[0].selection || '';
      leg0Sel.hidden = !state.legs[0].selection;
      leg1Sel.textContent = state.legs[1].selection || '';
      leg1Sel.hidden = !state.legs[1].selection;

      const meta0 = bookMeta(state.legs[0].bookmaker, liveCalcApi);
      const meta1 = bookMeta(state.legs[1].bookmaker, liveCalcApi);

      const plan = recalcExecutionPlan({
        legs: state.legs.map(l => {
          const m = bookMeta(l.bookmaker, liveCalcApi);
          return {
            bookmaker: m.id,
            price: l.priceInput,
            stornoMinutes: m.stornoMinutes,
            stornoOnline: m.stornoOnline,
          };
        }),
        policy,
        anchorIndex: 0,
        leg1Mode: state.leg1Mode,
        anchorStakeInput: state.anchorStakeInput,
        livePrices: [state.legs[0].priceInput, state.legs[1].priceInput],
      }, liveCalcApi);

      const leg0Hints = [`${meta0.label}: ${meta0.stornoShort}`];
      if (plan.valid && plan.anchorClamped) {
        leg0Hints.push(`počítam s ${Math.round(plan.stakesCents[0] / 100)} €`);
      } else if (plan.valid && plan.overCapFixed) {
        leg0Hints.push('nad limitom — ponechané v plnej sume');
      }
      leg0Meta.textContent = leg0Hints.join(' · ');
      leg0Meta.className = `p-calc-leg-meta ${plan.overCapFixed ? 'is-bad' : ''}`.trim();
      leg1Meta.textContent = `${meta1.label}: ${meta1.stornoShort}`;

      partnerStakeVal.textContent = plan.valid && plan.pairedWholeEuros > 0
        ? `${plan.pairedWholeEuros} €`
        : '–';
      partnerStakeVal.className = `p-calc-paired-val ${plan.valid && plan.verdict === 'continue' ? 'is-ok' : 'is-muted'}`;

      if (!plan.valid) {
        renderInvalidOutput(plan.error);
        return;
      }

      const iconName = plan.verdictTone === 'ok' ? 'check' : 'warn';
      const netClass = c => (c == null ? '' : c > 0 ? 'pos' : c < 0 ? 'neg' : '');
      const fmtNet = c => fmtSignedEur(c, liveCalcApi);
      const fmtStake = c => fmtEurSafe(c, liveCalcApi);

      const nowrap = txt => h('span', { class: 'p-calc-nowrap' }, txt);
      const verdictCard = h('div', {
        class: `p-calc-verdict p-tone-${plan.verdictTone}`,
        dataset: { verdict: plan.verdict },
      },
        h('div', { class: 'p-calc-verdict-top' },
          h('span', { class: 'p-calc-verdict-title' },
            ico(iconName, { size: 18 }),
            h('strong', plan.verdictLabel)),
          plan.verdict === 'continue' && plan.pairedWholeEuros > 0 && h('span', { class: 'p-calc-verdict-pill' },
            `2. noha: ${plan.pairedWholeEuros} €`)),
        h('p', { class: 'p-calc-verdict-detail' }, plan.verdictDetail),
        plan.scenarioNetsCents && h('div', { class: 'p-calc-scenarios' },
          h('div', { class: 'p-calc-metric' },
            h('small', { title: `Ak vyhrá 1. noha (${meta0.label})` }, `1. noha (${meta0.label})`),
            h('strong', { class: netClass(plan.scenarioNetsCents[0]) }, nowrap(fmtNet(plan.scenarioNetsCents[0])))),
          h('div', { class: 'p-calc-metric' },
            h('small', { title: `Ak vyhrá 2. noha (${meta1.label})` }, `2. noha (${meta1.label})`),
            h('strong', { class: netClass(plan.scenarioNetsCents[1]) }, nowrap(fmtNet(plan.scenarioNetsCents[1])))),
          h('div', { class: 'p-calc-metric' },
            h('small', 'Min. zisk / výnos'),
            h('strong', { class: netClass(plan.worstNetCents) },
              nowrap(fmtNet(plan.worstNetCents)),
              plan.roiPct != null ? h('span', { class: 'p-calc-roi' }, ` (${fmt.pct(plan.roiPct)})`) : null))),
        h('div', { class: 'p-calc-totals-line' },
          'Spolu vklad: ', nowrap(fmtStake(plan.totalCents)),
          ' · 1. noha ', nowrap(fmtStake(plan.stakesCents[0])),
          ' + 2. noha ', nowrap(fmtStake(plan.stakesCents[1]))));

      const risks = [...plan.pairBlocks, ...plan.pairWarnings];
      const riskList = risks.length
        ? h('div', { class: 'p-calc-risk-list' },
          risks.map(r => h('div', { class: `p-calc-risk p-tone-${r.severity === 'block' ? 'bad' : 'warn'}` },
            ico('warn', { size: 15 }),
            h('span', r.message))))
        : null;

      render(output, verdictCard, riskList);
    } catch {
      renderInvalidOutput('Zadajte platné kurzy a kladný vklad do 1 000 000 €.');
    }
  }

  const swapBtn = btn('Vymeniť', {
    icon: 'swap',
    cls: 'sm p-calc-swap',
    title: 'Vymeniť 1. a 2. nohu',
    onClick: swapLegs,
  });

  const pane = h('div', { class: 'p-calc-pane p-calc-recalc' },
    h('div', { class: 'bar p-calc-head' }, h('h3', 'Prepočet pri limite alebo zmene kurzu'), swapBtn),
    chipsRow,
    submode,
    h('div', { class: 'p-calc-legs' },
      h('div', { class: 'p-calc-leg p-calc-leg-anchor' },
        h('div', { class: 'p-calc-leg-head' }, h('strong', '1. noha'), leg0Badge),
        leg0Sel,
        h('label', { class: 'p-calc-field' }, h('span', 'Stávkovka'), book0),
        h('div', { class: 'p-calc-fields' },
          h('label', { class: 'p-calc-field' }, h('span', 'Kurz'), price0),
          h('label', { class: 'p-calc-field' }, stake0LabelText, stake0)),
        leg0Meta),
      h('div', { class: 'p-calc-leg p-calc-leg-partner' },
        h('div', { class: 'p-calc-leg-head' }, h('strong', '2. noha'), h('span', { class: 'p-calc-role' }, 'Protinoha · celé €')),
        leg1Sel,
        h('label', { class: 'p-calc-field' }, h('span', 'Stávkovka'), book1),
        h('div', { class: 'p-calc-fields' },
          h('label', { class: 'p-calc-field' }, h('span', 'Kurz'), price1),
          h('div', { class: 'p-calc-field p-calc-paired-box' }, h('span', 'Odporúčaný vklad'), partnerStakeVal)),
        leg1Meta)),
    policyStrip,
    output,
    h('small', 'Presný centový výpočet (BigInt) pre 2 opačné výsledky bez poplatkov a vratiek. Stávku podávate ručne.'));

  recompute();
  return pane;
}

// Standalone mode has editable odds, never a tracker action or bookmaker links.
export function calculator(root, row = null, trackerEnabled = false, opts = {}) {
  const { displayRow, origIndices } = resolveCalcRow(row, opts);
  const canOptimize = !displayRow || supports(displayRow.payout_basis);
  const canRecalc = !displayRow || (Array.isArray(displayRow.legs) && displayRow.legs.length === 2);
  if (!canOptimize && !canRecalc) {
    render(root);
    return;
  }

  let classicPane = null;
  let drawClassic = null;

  if (canOptimize) {
    const isValidClassicInput = (el, { min = 0.01, exclusiveMin = null, max = MAX_STAKE_EUR } = {}) => {
      const raw = String(el?.value ?? '').trim();
      if (!raw || /[eE]/.test(raw)) return false;
      if (el.validity && !el.validity.valid) return false;
      const n = el.valueAsNumber;
      if (!Number.isFinite(n) || n > max) return false;
      return exclusiveMin != null ? n > exclusiveMin : n >= min;
    };

    const hasPositiveStakes = Boolean(
      displayRow && Array.isArray(displayRow.legs) && displayRow.legs.length > 0
      && displayRow.legs.every(l => {
        const n = Number(l.stake);
        return Number.isFinite(n) && n > 0 && n <= MAX_STAKE_EUR;
      }),
    );
    const rawRowTotalCents = hasPositiveStakes
      ? displayRow.legs.reduce((s, l) => s + toCents(Number(l.stake)), 0)
      : 0;
    const useRowStakes = hasPositiveStakes && Number.isSafeInteger(rawRowTotalCents)
      && rawRowTotalCents > 0 && rawRowTotalCents <= MAX_STAKE_CENTS;
    const parsedPolicyStake = parseSafeCents(opts?.policy?.stake, opts?.calcApi, { allowZero: false, maxCents: MAX_STAKE_CENTS });
    const defaultBudget = useRowStakes
      ? rawRowTotalCents / 100
      : (parsedPolicyStake.ok && parsedPolicyStake.cents >= 100 ? parsedPolicyStake.cents / 100 : 100);
    const budget = field('Celkový vklad v eurách', defaultBudget, MAX_STAKE_EUR);
    const lines = h('div', { class: 'calc-lines' });
    const summary = h('div', { class: 'result', 'aria-live': 'polite' });
    const alternatives = h('div', { class: 'variants' });
    const linked = h('input', { type: 'checkbox', checked: true });
    const picks = displayRow ? displayRow.legs.map(l => l.price) : [2.1, 2.05];
    const odds = [], stakes = [], payouts = [];
    let result;
    const save = displayRow && trackerEnabled && btn('Pridať do BetTrackera', { icon: 'ticket', cls: 'primary block',
      onClick: () => record(save, displayRow, result, origIndices) });
    const variants = btn('Navrhnúť zaokrúhlenie', { icon: 'sliders', onClick: () => {
      if (alternatives.childElementCount) return render(alternatives);
      if (!result?.covered) return;
      const choices = suggest({ prices: prices(), budgetEur: result.total / 100, limit: 4 }).ranked || [];
      render(alternatives, h('p', { class: 'muted' }, choices.length ? 'Návrhy menia celkový vklad. Vyberte sumu a zisk.' : 'Na návrhy treba aspoň 1 € na výber.'),
        choices.map(c => h('button', { class: 'btn', onclick: () => apply(c.stakes) }, c.tierLabel,
          h('b', euros(c.total)), h('span', { class: c.profitable ? 'pos' : 'neg' }, euros(c.profit)))));
    } });
    const prices = () => displayRow ? picks : odds.map(n => n.valueAsNumber);
    function update(error = '') {
      render(alternatives);
      let nextResult = null;
      if (!error) {
        const curPrices = prices();
        const stakeCents = stakes.map(n => toCents(n.valueAsNumber));
        if (validPrices(curPrices) && curPrices.every(p => p <= MAX_PRICE)
            && stakeCents.every(c => Number.isSafeInteger(c) && c >= 0 && c <= MAX_STAKE_CENTS)) {
          const ev = evaluate(curPrices, stakeCents);
          if (ev && Number.isSafeInteger(ev.total) && ev.total <= MAX_STAKE_CENTS
              && Number.isFinite(ev.worst) && Number.isFinite(ev.profit)
              && (ev.roi == null || Number.isFinite(ev.roi))
              && ev.payouts.every(Number.isFinite)) {
            nextResult = ev;
          }
        }
      }
      result = nextResult;
      if (save) save.disabled = !result?.profitable;
      variants.disabled = !result?.covered;
      payouts.forEach((p, i) => { p.textContent = result?.covered ? euros(result.payouts[i]) : '–'; });
      if (!result?.covered) return render(summary, h('span', { class: 'warn' }, error || 'Zvýšte vklad, aby každý výber dostal aspoň cent.'));
      const metric = (label, value) => h('div', h('small', label), h('strong', value));
      render(summary, h('div', { class: 'allocation', 'aria-hidden': 'true' }, result.stakes.map(s => h('i', { style: { flex: s } }))),
        h('div', { class: 'metrics ' + (result.profitable ? 'positive' : 'negative') },
          metric('Min. výplata', euros(result.worst)), metric('Min. zisk', euros(result.profit)), metric('Výnos', fmt.pct(result.roi))));
    }
    function apply(values, anchor = -1) {
      stakes.forEach((n, i) => { if (i !== anchor) n.value = (values[i] / 100).toFixed(2); });
      budget.value = (values.reduce((a, b) => a + b, 0) / 100).toFixed(2);
      update();
    }
    function recalc(anchor = -1) {
      try {
        const curPrices = prices();
        if (!validPrices(curPrices) || curPrices.some(p => p > MAX_PRICE)
            || odds.some(n => !isValidClassicInput(n, { exclusiveMin: 1, max: MAX_PRICE }))) {
          return update('Zadajte všetky kurzy vyššie ako 1.');
        }
        const validStake = n => isValidClassicInput(n, { min: 0.01, max: MAX_STAKE_EUR });
        if (anchor < 0) {
          if (!validStake(budget)) return update('Zadajte kladný vklad do 1 000 000 € na centy.');
          const budgetCents = toCents(budget.valueAsNumber);
          if (!Number.isSafeInteger(budgetCents) || budgetCents <= 0 || budgetCents > MAX_STAKE_CENTS) {
            return update('Zadajte kladný vklad do 1 000 000 € na centy.');
          }
          const values = split(curPrices, budgetCents);
          stakes.forEach((n, i) => { n.value = (values[i] / 100).toFixed(2); });
          return update();
        }
        if (!validStake(stakes[anchor])) return update('Zadajte kladný vklad do 1 000 000 € na centy.');
        if (linked.checked) {
          const proposal = linkedStakes(curPrices, anchor, stakes[anchor].valueAsNumber).applied;
          if (!proposal || !Number.isSafeInteger(proposal.total) || proposal.total > MAX_STAKE_CENTS) {
            return update('Prepojené vklady musia byť aspoň 1 € a spolu najviac 1 000 000 €.');
          }
          return apply(proposal.stakes, anchor);
        }
        if (!stakes.every(validStake)) return update('Doplňte vklady pre všetky výbery.');
        const sumCents = stakes.reduce((s, n) => s + toCents(n.valueAsNumber), 0);
        if (!Number.isSafeInteger(sumCents) || sumCents <= 0 || sumCents > MAX_STAKE_CENTS) {
          return update('Celkový vklad presahuje limit.');
        }
        budget.value = sumCents / 100;
        if (!validStake(budget)) return update('Celkový vklad presahuje limit.');
        update();
      } catch {
        update('Zadajte kladný vklad do 1 000 000 € na centy.');
      }
    }
    drawClassic = function draw() {
      odds.length = stakes.length = payouts.length = 0;
      render(lines, h('div', { class: 'calc-row muted' }, h('span', displayRow ? 'Výber' : 'Kurz'), h('span', 'Vklad (€)'), h('span', 'Výplata')),
        picks.map((price, i) => {
          const stake = field(`Vklad ${i + 1}`, useRowStakes ? displayRow.legs[i].stake : '', MAX_STAKE_EUR);
          stake.oninput = () => recalc(i);
          stakes.push(stake);
          const payout = h('b');
          payouts.push(payout);
          let name;
          if (displayRow) {
            const leg = displayRow.legs[i];
            name = h('span', leg.selection_name || leg.bet_label || leg.outcome || '');
          } else {
            name = field(`Kurz ${i + 1}`, price, MAX_PRICE);
            name.step = 'any';
            name.oninput = () => { picks[i] = name.value; recalc(); };
            odds.push(name);
          }
          const rowAttrs = displayRow
            ? {
              class: 'calc-row',
              dataset: {
                legIndex: String(i),
                origLegIndex: String(origIndices[i]),
                bookmaker: canonicalBookId(displayRow.legs[i]?.bookmaker, opts?.calcApi),
              },
            }
            : { class: 'calc-row' };
          return h('div', rowAttrs, name, stake, payout);
        }));
      if (displayRow && useRowStakes) update(); else recalc();
    };
    budget.oninput = () => recalc();
    linked.onchange = () => linked.checked ? recalc() : recalc(0);
    const count = h('select', { 'aria-label': 'Počet výberov' }, [2, 3, 4].map(n => h('option', { value: n }, `${n} výbery`)));
    count.onchange = () => { picks.splice(+count.value); while (picks.length < +count.value) picks.push(''); drawClassic(); };

    classicPane = h('div', { class: 'p-calc-pane p-calc-optimizer' },
      h('div', { class: 'bar' }, h('h3', displayRow ? 'Upraviť vklady' : 'Rozdelenie vkladu'), !displayRow && count),
      h('label', { class: 'budget' }, 'Celkový vklad (€)', budget), lines,
      h('label', { class: 'sync' }, linked, ico('link', { size: 15 }), 'Prepojiť vklady'), summary, variants, alternatives, save,
      h('small', save ? 'Iba lokálny záznam. Stávku musíte podať sami.' : 'Výpočet predpokladá, že vyhrá práve jeden výber. Nezahŕňa poplatky ani vrátené stávky.'));
  }

  let modeTabs = null;
  let recalcPane = null;

  if (canRecalc) {
    recalcPane = buildRecalcPane(displayRow, opts);
    if (canOptimize) {
      const reqMode = opts?.initialMode;
      let activeMode = (reqMode === 'recalc' || reqMode === 'limit' || reqMode === 'execution') ? 'recalc' : 'optimizer';

      const tabOpt = h('button', { type: 'button', role: 'tab', dataset: { mode: 'optimizer' } }, 'Rozdelenie vkladu');
      const tabRec = h('button', { type: 'button', role: 'tab', dataset: { mode: 'recalc' } }, 'Limit / zmena kurzu');

      const syncMode = () => {
        const optActive = activeMode === 'optimizer';
        classicPane.hidden = !optActive;
        recalcPane.hidden = optActive;
        tabOpt.setAttribute('aria-selected', String(optActive));
        tabRec.setAttribute('aria-selected', String(!optActive));
        if (optActive) {
          tabOpt.setAttribute('aria-current', 'true');
          tabRec.removeAttribute('aria-current');
        } else {
          tabRec.setAttribute('aria-current', 'true');
          tabOpt.removeAttribute('aria-current');
        }
      };

      tabOpt.onclick = () => { activeMode = 'optimizer'; syncMode(); };
      tabRec.onclick = () => { activeMode = 'recalc'; syncMode(); };
      modeTabs = h('div', { class: 'segments p-calc-tabs', role: 'tablist', 'aria-label': 'Režim kalkulačky' }, tabOpt, tabRec);
      syncMode();
    }
  }

  render(root, h('div', { class: `calc${displayRow ? ' p-calc-inline' : ''}` }, modeTabs, classicPane, recalcPane));
  if (drawClassic) drawClassic();
}
