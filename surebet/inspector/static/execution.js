// Shared manual calculation; only the ticket holder can mark a leg accepted.
'use strict';
(() => {
  let uid = 0;
  const elem = (doc, tag, text, css) => {
    const n = doc.createElement(tag);
    if (text != null) n.textContent = text;
    if (css) n.style.cssText = css;
    return n;
  };

  // --- čistá matematika (testovateľná bez DOM) ------------------------------
  function parseCents(value) { // '4,13'/'4.139' -> 413 (floor na centy)
    if (value == null || typeof value === 'boolean') return null;
    if (typeof value === 'number') {
      if (!Number.isFinite(value) || value < 0) return null;
      const [n, d] = toRat(value);
      return Number(floorDiv(n * 100n, d));
    }
    const s = String(value).trim().replace(/\s+/g, '');
    const m = /^(\d+)(?:[.,](\d*))?$/.exec(s);
    if (m) return Number(m[1]) * 100 + Number(((m[2] || '') + '00').slice(0, 2));
    if (/^\d+(?:[.,]\d+)?[eE][+-]?\d+$/.test(s)) {
      const [n, d] = toRat(s);
      return n >= 0n ? Number(floorDiv(n * 100n, d)) : null;
    }
    return null;
  }
  function parsePrice(value) {
    const s = String(value ?? '').trim().replace(/\s+/g, '').replace(',', '.');
    const p = /^\d+(?:\.\d+)?$/.test(s) ? Number(s) : NaN;
    return Number.isFinite(p) && p > 1 ? p : null;
  }
  // Presná racionálna aritmetika nad BigInt (žiadny float epsilon).
  function toRat(value) {
    const s = String(value).trim().replace(',', '.');
    if (/[eE]/.test(s)) {
      const [m, eStr] = s.split(/[eE]/);
      const e = parseInt(eStr, 10);
      const neg = m.startsWith('-');
      const body = neg || m.startsWith('+') ? m.slice(1) : m;
      const [ip, fp = ''] = body.split('.');
      let num = BigInt((ip || '0') + fp);
      if (neg) num = -num;
      const sc = fp.length - e;
      return sc >= 0 ? [num, 10n ** BigInt(sc)] : [num * (10n ** BigInt(-sc)), 1n];
    }
    const neg = s.startsWith('-');
    const body = neg || s.startsWith('+') ? s.slice(1) : s;
    const [ip, fp = ''] = body.split('.');
    let num = BigInt((ip || '0') + fp);
    if (neg) num = -num;
    return [num, 10n ** BigInt(fp.length)];
  }
  function floorDiv(a, b) {
    if (b < 0n) { a = -a; b = -b; }
    const q = a / b, r = a % b;
    return r !== 0n && a < 0n ? q - 1n : q;
  }
  function ceilDiv(a, b) {
    if (b < 0n) { a = -a; b = -b; }
    const q = a / b, r = a % b;
    return r !== 0n && a > 0n ? q + 1n : q;
  }
  const absBig = x => (x < 0n ? -x : x);
  const wholeEuros = cents => Math.floor(cents / 100); // 413 -> 4
  const validPrice = p => Number.isFinite(p) && p > 1;
  function fmtEUR(cents) {
    const a = Math.abs(Math.round(cents));
    return `${cents < 0 ? '-' : ''}${Math.floor(a / 100)},${String(a % 100).padStart(2, '0')} €`;
  }
  const fmtCentsInput = c => `${Math.floor(c / 100)},${String(Math.round(c) % 100).padStart(2, '0')}`;
  const fmtPrice = p => validPrice(p) ? String(p).replace('.', ',') : '';
  // Limity policy v celých eurách (0/vynechané = vypnuté); celkom min(stake, daily_cap).
  function capsWhole(policy) {
    const p = policy || {};
    const cents = v => {
      if (v == null || v === '' || typeof v === 'boolean') return null;
      const num = typeof v === 'string' ? Number(v.trim().replace(/\s+/g, '').replace(',', '.')) : Number(v);
      return Number.isFinite(num) && num > 0 ? parseCents(v) : null;
    };
    const leg = cents(p.leg_limit), s = cents(p.stake), d = cents(p.daily_cap);
    const total = s == null ? d : d == null ? s : Math.min(s, d);
    return {
      legCapEuros: leg == null ? Infinity : wholeEuros(leg),
      totalCapCents: total == null ? Infinity : total,
      totalCapEuros: total == null ? Infinity : wholeEuros(total),
    };
  }
  function scenarioNets(s1, p1, s2, p2) {
    if (![s1, s2].every(v => Number.isFinite(v) && v > 0) || !validPrice(p1) || !validPrice(p2)) return null;
    const [sn1, sd1] = toRat(s1), [pn1, pd1] = toRat(p1);
    const [sn2, sd2] = toRat(s2), [pn2, pd2] = toRat(p2);
    const n1 = floorDiv(sn1 * (pn1 - pd1) * sd2 - sn2 * sd1 * pd1, sd1 * pd1 * sd2);
    const n2 = floorDiv(sn2 * (pn2 - pd2) * sd1 - sn1 * sd2 * pd2, sd2 * pd2 * sd1);
    return [Number(n1), Number(n2)];
  }
  const worstNetCents = (s1, p1, s2, p2) => {
    const n = scenarioNets(s1, p1, s2, p2);
    return n ? Math.min(n[0], n[1]) : null;
  };
  // Najlepšie celé euro partnera k zakotvenej sume: kandidáti floor/ceil
  // presnej rovnováhy + hranice, ohraničené limitmi; víťaz = max worst net.
  function bestCounterpart(anchorCents, anchorPrice, counterPrice, cap) {
    let maxE = cap.legCapEuros;
    if (Number.isFinite(cap.totalCapCents)) maxE = Math.min(maxE, wholeEuros(cap.totalCapCents - anchorCents));
    if (!(maxE >= 1) || !validPrice(anchorPrice) || !validPrice(counterPrice) || !(anchorCents > 0)) {
      return {stakeEuros: 0, worstNetCents: null};
    }
    const [an, ad] = toRat(anchorCents), [p1n, p1d] = toRat(anchorPrice), [p2n, p2d] = toRat(counterPrice);
    const exNum = an * p1n * p2d, exDen = 100n * ad * p1d * p2n;
    const clampCand = b => {
      if (b <= 1n) return 1;
      if (Number.isFinite(maxE) && b >= BigInt(maxE)) return maxE;
      return Number(b);
    };
    const rawCands = [clampCand(floorDiv(exNum, exDen)), clampCand(ceilDiv(exNum, exDen)), 1];
    if (Number.isFinite(maxE)) rawCands.push(maxE);
    const cands = [...new Set(rawCands)];
    let best = null;
    for (const e of cands) {
      const nets = scenarioNets(anchorCents, anchorPrice, e * 100, counterPrice);
      const w = Math.min(nets[0], nets[1]);
      const dist = absBig(BigInt(e) * exDen - exNum);
      if (!best || w > best.worstNetCents || (w === best.worstNetCents && dist < best.dist)) {
        best = {stakeEuros: e, worstNetCents: w, dist};
      }
    }
    return best ? {stakeEuros: best.stakeEuros, worstNetCents: best.worstNetCents} : {stakeEuros: 0, worstNetCents: null};
  }
  const clampWhole = (cents, cap) => Math.min(cap.legCapEuros, cents == null ? 0 : wholeEuros(cents));
  // The manually entered leg anchors the hedge; never optimize it away.
  function fitSuggested(anchorIdx, anchorEuros, prices, cap) {
    const other = 1 - anchorIdx;
    const room = Number.isFinite(cap.totalCapEuros) ? cap.totalCapEuros - 1 : Infinity;
    const rawAnchor = Number.isFinite(anchorEuros) ? Math.floor(anchorEuros) : 0;
    const a = Math.max(0, Math.min(rawAnchor, cap.legCapEuros, room));
    const stakes = [0, 0];
    stakes[anchorIdx] = a * 100;
    if (!(a >= 1) || !prices.every(validPrice)) return stakes;
    // Only the opposite leg can be resized automatically.
    stakes[other] = bestCounterpart(a * 100, prices[anchorIdx], prices[other], cap).stakeEuros * 100;
    return stakes;
  }
  // Fixná noha: suma v centoch nedotknutá (aj nad limitom), partner celé euro.
  function fitFixed(fixedIdx, fixedCents, prices, cap) {
    const stakes = [0, 0];
    stakes[fixedIdx] = fixedCents;
    stakes[1 - fixedIdx] = bestCounterpart(fixedCents, prices[fixedIdx], prices[1 - fixedIdx], cap).stakeEuros * 100;
    return stakes;
  }
  const STORNO_ONLINE = {
    FortunaSK: true, NikeSK: true, Tipos: true, TipsportSK: true, MonacoBetSK: true,
    Synottip: false, Stake: false,
  };
  const BOOK_ALIASES = {
    fortuna: 'FortunaSK', fortunask: 'FortunaSK',
    nike: 'NikeSK', 'niké': 'NikeSK', nikesk: 'NikeSK',
    tipos: 'Tipos', etipos: 'Tipos',
    tipsport: 'TipsportSK', tipsportsk: 'TipsportSK',
    monacobet: 'MonacoBetSK', monacobetsk: 'MonacoBetSK',
    synottip: 'Synottip', synot: 'Synottip', synottipsk: 'Synottip',
    stake: 'Stake', stakecom: 'Stake', 'stake.com': 'Stake',
  };
  function canonicalBookmaker(name) {
    const s = String(name ?? '').trim();
    if (!s) return '';
    const folded = s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    return BOOK_ALIASES[folded] || s;
  }
  function canonicalPair(a, b) {
    const ca = canonicalBookmaker(a), cb = canonicalBookmaker(b);
    if (!ca || !cb || ca === cb) return '';
    return [ca, cb].sort((x, y) => x.localeCompare(y)).join(' × ');
  }
  function normalizePair(pair) {
    const parts = String(pair ?? '').trim().split(/\s*(?:×|\||\/)\s*|\s+[xX]\s+/).map(s => s.trim()).filter(Boolean);
    return parts.length === 2 ? canonicalPair(parts[0], parts[1]) : '';
  }
  function isDoubleNoOnlineStorno(books) {
    const uniq = [...new Set((Array.isArray(books) ? books : []).map(b => canonicalBookmaker(typeof b === 'object' && b ? b.bookmaker : b)).filter(Boolean))];
    if (uniq.length < 2) return false;
    return uniq.filter(bk => STORNO_ONLINE[bk] !== true).length >= 2;
  }
  function evaluatePairRisk(books, policy) {
    const uniq = [...new Set((Array.isArray(books) ? books : []).map(b => canonicalBookmaker(typeof b === 'object' && b ? b.bookmaker : b)).filter(Boolean))].sort((x, y) => x.localeCompare(y));
    if (uniq.length < 2) return {blocks: [], warnings: []};
    const p = policy || {};
    const globalAction = p.double_no_storno_action === 'block' ? 'block' : 'warn';
    const blockedSet = new Set((Array.isArray(p.blocked_pairs) ? p.blocked_pairs : []).map(normalizePair).filter(Boolean));
    const overrides = {};
    if (p.pair_risk_overrides && typeof p.pair_risk_overrides === 'object') {
      for (const [rawPair, rawAct] of Object.entries(p.pair_risk_overrides)) {
        const key = normalizePair(rawPair);
        if (key && (rawAct === 'warn' || rawAct === 'block' || rawAct === 'allow')) overrides[key] = rawAct;
      }
    }
    const blocks = [], warnings = [];
    for (let i = 0; i < uniq.length; i++) {
      for (let j = i + 1; j < uniq.length; j++) {
        const a = uniq[i], b = uniq[j], pair = canonicalPair(a, b);
        const isDbl = isDoubleNoOnlineStorno([a, b]);
        const inBlocked = blockedSet.has(pair);
        const ov = overrides[pair];
        const riskDetail = pair === 'Stake × Synottip'
          ? 'obe stávkovky bez online storna — zvýšené riziko nehedgovanej expozície (podrobnosti v Analytika → Shadow simulácia)'
          : 'obe stávkovky bez online storna pri zlyhaní 2. nohy (podrobnosti v Analytika → Shadow simulácia)';
        if (inBlocked || ov === 'block') {
          const isDblBlock = isDbl && globalAction === 'block' && !ov;
          blocks.push({
            field: isDblBlock ? 'policy_pair_double_no_storno_block' : 'policy_pair_blocked',
            severity: 'block', pair, books: [a, b], double_no_online_storno: isDbl,
            message: isDbl ? `Blokovaný pár ${pair} (${riskDetail}).`
              : `Pár ${pair} je blokovaný v pravidlách exekúcie.`,
          });
          continue;
        }
        if (ov === 'allow') continue;
        if (ov === 'warn') {
          warnings.push({
            field: isDbl ? 'policy_pair_double_no_storno_warn' : 'policy_pair_warn',
            severity: 'warn', pair, books: [a, b], double_no_online_storno: isDbl,
            message: isDbl ? `Rizikový pár ${pair} (${riskDetail}).`
              : `Upozornenie pre pár ${pair} podľa pravidla pair_risk_overrides.`,
          });
          continue;
        }
        if (isDbl) {
          if (globalAction === 'block') {
            blocks.push({
              field: 'policy_pair_double_no_storno_block', severity: 'block', pair, books: [a, b],
              double_no_online_storno: true,
              message: `Blokovaný pár ${pair} (${riskDetail}).`,
            });
          } else {
            warnings.push({
              field: 'policy_pair_double_no_storno_warn', severity: 'warn', pair, books: [a, b],
              double_no_online_storno: true,
              message: `Rizikový pár ${pair} (${riskDetail}).`,
            });
          }
        }
      }
    }
    return {blocks, warnings};
  }
  function formatAgeFallback(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return '–';
    const total = Math.max(0, Math.floor(sec + 0.5));
    if (total < 60) return `${total} s`;
    if (total < 3600) {
      const m = Math.floor(total / 60), s = total % 60;
      return s > 0 ? `${m} m ${s} s` : `${m} m`;
    }
    if (total < 86400) {
      const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60);
      return m > 0 ? `${h} h ${m} m` : `${h} h`;
    }
    const d = Math.floor(total / 86400), h = Math.floor((total % 86400) / 3600);
    return h > 0 ? `${d} d ${h} h` : `${d} d`;
  }
  function evaluateLatencyCutoff(ageSec, policy, opts) {
    const hasOpts = Boolean(opts && typeof opts === 'object');
    const o = hasOpts ? opts : {};
    if (
      o.confirmed === false
      || o.passive === true
      || o.phase === 'passive_catalog'
      || o.phase === 'revalidation_pending'
      || o.ageKind === 'passive'
      || o.ageKind === 'catalog'
    ) {
      return {level: 'passive', warning: null};
    }
    const explicitWindow = hasOpts && (
      o.expired === true
      || o.phase === 'expired'
      || o.confirmed === true
      || o.phase === 'confirmed_window'
      || o.phase === 'estimated_window'
    );
    const validAge = typeof ageSec === 'number' && Number.isFinite(ageSec) && ageSec >= 0;
    if (!validAge && !explicitWindow) return {level: 'ok', warning: null};
    if (globalThis.SurebetFreshness && typeof globalThis.SurebetFreshness.evaluateReactionWindow === 'function') {
      const rw = globalThis.SurebetFreshness.evaluateReactionWindow(validAge ? ageSec : null, policy, {
        ...o,
        expired: o.expired === true || o.phase === 'expired',
      });
      return {level: rw.level, warning: rw.warning};
    }
    const p = policy || {};
    const numOr = (v, d) => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : d);
    const soft = numOr(p.latency_warn_soft_sec, 10);
    const hard = numOr(p.latency_warn_hard_sec, 15);
    const pubMax = o.publishMaxAgeSec !== undefined ? numOr(o.publishMaxAgeSec, 0) : 0;
    const effHard = (hard > 0 && pubMax > 0) ? Math.min(hard, pubMax) : (hard > 0 ? hard : pubMax);
    const isExp = o.expired === true || o.phase === 'expired' || !validAge
      || (hard > 0 && ageSec > hard) || (pubMax > 0 && ageSec > pubMax);
    if (isExp) {
      const ageLabel = validAge ? formatAgeFallback(ageSec) : null;
      const exceedsHard = validAge && effHard > 0 && ageSec > effHard;
      const roundedGt = exceedsHard && Math.floor(ageSec + 0.5) > effHard;
      const paren = roundedGt && ageLabel ? `${ageLabel} > ${effHard} s`
        : exceedsHard ? `> ${effHard} s`
        : validAge && ageLabel ? ageLabel
        : effHard > 0 ? `> ${effHard} s` : null;
      return {
        level: 'hard_warn',
        warning: {
          field: 'policy_latency_hard_warn', severity: 'hard_warn',
          age_sec: validAge ? Math.round(ageSec * 100) / 100 : null, age_label: ageLabel, threshold_sec: effHard,
          message: paren
            ? `Potvrdenie vypršalo (${paren}) — nutná nová kontrola kurzu pred podaním.`
            : 'Potvrdenie vypršalo — nutná nová kontrola kurzu pred podaním.',
        },
      };
    }
    const rounded = Math.round(ageSec * 100) / 100;
    const ageLabel = formatAgeFallback(ageSec);
    if (soft > 0 && ageSec > soft) {
      const roundedGtSoft = Math.floor(ageSec + 0.5) > soft;
      return {
        level: 'soft_warn',
        warning: {
          field: 'policy_latency_soft_warn', severity: 'warn', age_sec: rounded, age_label: ageLabel, threshold_sec: soft,
          message: roundedGtSoft
            ? `Potvrdené pred ${ageLabel} · spomaľuje sa (> ${soft} s) — sledujte zmenu kurzu alebo znova overte.`
            : `Potvrdené · spomaľuje sa (> ${soft} s) — sledujte zmenu kurzu alebo znova overte.`,
        },
      };
    }
    return {level: 'ok', warning: null};
  }
  const calc = {parseCents, parsePrice, wholeEuros, validPrice, fmtEUR, fmtPrice, capsWhole,
    scenarioNets, worstNetCents, bestCounterpart, clampWhole, fitSuggested, fitFixed,
    canonicalBookmaker, canonicalPair, normalizePair, isDoubleNoOnlineStorno,
    evaluatePairRisk, evaluateLatencyCutoff};

  function mount(container, legs, policy) {
    if (!container) throw new Error('SurebetExecution.mount: chýba container');
    const doc = container.ownerDocument || document;
    const cap = capsWhole(policy);
    const myUid = ++uid;
    let allowed = false;
    const root = elem(doc, 'section', null, 'box-sizing:border-box;width:min(280px,100%);font:12px/1.4 system-ui;color:#17233b;background:#fff;border:1px solid #8591aa;border-radius:8px;padding:8px 10px');
    root.setAttribute('aria-label', 'Kontrola stávok — dve nohy');
    container.append(root);
    if (!Array.isArray(legs) || legs.length !== 2) {
      root.append(elem(doc, 'div', 'Kalkulačka podporuje práve 2 nohy.', 'color:#971b16;font-weight:600'));
      return {update() {}, allow() {}, snapshot: () => ({valid: false, allowed: false, worstNetCents: null, scenarioNetsCents: null, legs: []})};
    }
    const state = legs.map((l, i) => ({
      bookmaker: String(l.bookmaker ?? ''), price: Number(l.price),
      order: Number(l.order) > 0 ? Math.trunc(Number(l.order)) : i + 1,
      storno: String(l.storno ?? ''), initialCents: parseCents(l.stake) ?? 0,
      // Fixné len explicitne — desatinný navrhovaný vklad fixný nie je.
      fixed: l.fixed === true || l.accepted === true || l.mode === 'accepted',
    }));
    const stakes = state.map(s => s.fixed ? s.initialCents : clampWhole(s.initialCents, cap) * 100);
    const prices = () => state.map(s => s.price);
    if (prices().every(validPrice)) {
      if (state[0].fixed && state[1].fixed) { /* obe nedotknuté */ }
      else if (state[0].fixed || state[1].fixed) {
        const fi = state[0].fixed ? 0 : 1;
        stakes[1 - fi] = bestCounterpart(stakes[fi], state[fi].price, state[1 - fi].price, cap).stakeEuros * 100;
      } else stakes.splice(0, 2, ...fitSuggested(0, stakes[0] / 100, prices(), cap));
    }
    const isOverCapFixed = () => stakes[0] + stakes[1] > cap.totalCapCents ||
      stakes.some(cents => cents > cap.legCapEuros * 100);
    let anchor = 0;
    function rebalance() {
      const fixed = state.findIndex(s => s.fixed);
      const i = fixed < 0 ? anchor : fixed, j = 1 - i;
      if (!state[j].fixed && prices().every(validPrice)) {
        stakes[j] = bestCounterpart(stakes[i], state[i].price, state[j].price, cap).stakeEuros * 100;
      }
    }

    const modeLabel = elem(doc, 'label', 'Už prijaté: ', 'display:block;margin-bottom:6px');
    const modeSel = elem(doc, 'select', null, 'max-width:150px');
    modeSel.setAttribute('id', `sb-exec-mode-${myUid}`);
    modeSel.setAttribute('aria-label', 'Ktorá noha je už prijatá');
    for (const [v, t] of [['none', 'Žiadna noha'], ['0', '1. noha'], ['1', '2. noha'], ['both', 'Obidve nohy']]) {
      const o = elem(doc, 'option', t); o.value = v; modeSel.append(o);
    }
    modeSel.value = state[0].fixed && state[1].fixed ? 'both' : state[0].fixed ? '0' : state[1].fixed ? '1' : 'none';
    modeLabel.append(modeSel);
    root.append(elem(doc, 'h2', 'Kontrola stávok', 'font-size:13px;margin:0 0 6px'), modeLabel);
    modeSel.addEventListener('change', () => {
      // Zachovať aktuálne (editované) sumy — nikdy reset na počiatočné.
      state[0].fixed = modeSel.value === 'both' || modeSel.value === '0';
      state[1].fixed = modeSel.value === 'both' || modeSel.value === '1';
      for (let i = 0; i < 2; i++) {
        if (state[i].fixed) continue;
        const room = Number.isFinite(cap.totalCapCents) ? wholeEuros(cap.totalCapCents - stakes[1 - i]) : Infinity;
        stakes[i] = Math.max(0, Math.min(clampWhole(stakes[i], cap), room)) * 100;
      }
      rebalance();
      render(-1);
    });

    const rows = state.map((s, i) => {
      const row = elem(doc, 'div', null, 'border-top:1px solid #d5dbe8;padding:6px 0');
      const title = elem(doc, 'div', `#${s.order} · ${s.bookmaker} · kurz `, 'font-weight:650;overflow-wrap:anywhere');
      const priceInput = elem(doc, 'input', null, 'width:62px;padding:2px 4px');
      priceInput.value = fmtPrice(s.price);
      priceInput.setAttribute('type', 'text');
      priceInput.setAttribute('inputmode', 'decimal');
      priceInput.setAttribute('autocomplete', 'off');
      priceInput.setAttribute('aria-label', `Kurz — noha ${s.order}, ${s.bookmaker}`);
      title.append(priceInput);
      row.append(title);
      if (s.storno) row.append(elem(doc, 'div', `Storno: ${s.storno}`, 'color:#435575;font-size:11px;overflow-wrap:anywhere'));
      const stakeId = `sb-exec-${myUid}-${i}`;
      const lab = elem(doc, 'label', 'Vklad (€): ', 'display:block;margin-top:2px;font-size:11px');
      lab.setAttribute('for', stakeId);
      const input = elem(doc, 'input', null, 'width:84px;padding:3px 5px;margin-top:1px');
      input.setAttribute('id', stakeId);
      input.setAttribute('type', 'text');
      input.setAttribute('inputmode', 'decimal');
      input.setAttribute('autocomplete', 'off');
      lab.append(input);
      const noteEl = elem(doc, 'div', '', 'font-size:11px;color:#435575');
      row.append(lab, noteEl);
      root.append(row);
      input.addEventListener('input', () => onStakeInput(i));
      input.addEventListener('change', () => render(-1));
      priceInput.addEventListener('input', () => {
        state[i].price = parsePrice(priceInput.value);
        rebalance();
        render(-1);
      });
      priceInput.addEventListener('change', () => render(-1));
      return {input, priceInput, noteEl, lab};
    });
    const result = elem(doc, 'div', '', 'margin-top:6px;padding:6px;background:#eef2f8');
    const worstEl = elem(doc, 'div', '', 'font-weight:700');
    const netsEl = elem(doc, 'div', '', 'font-size:11px;color:#435575;margin-top:2px');
    const verdictEl = elem(doc, 'div', '', 'margin-top:2px;font-weight:650');
    const policyNoteEl = elem(doc, 'div', '', 'font-size:11px;margin-top:3px');
    const limEl = elem(doc, 'div', '', 'font-size:11px;color:#435575;margin-top:2px');
    result.append(worstEl, netsEl, verdictEl, policyNoteEl, limEl);
    root.append(result);
    root.append(elem(doc, 'p', 'Model dvoch opačných výsledkov bez poplatku, vratky a remízy navyše. Over oba tikety, pravidlá a denný limit.',
      'font-size:11px;color:#435575;margin:6px 0 0'));
    let ageSec = null;
    let ageOpts = null;
    const pairEval = () => evaluatePairRisk(state.map(s => s.bookmaker), policy);

    function onStakeInput(i) {
      const raw = rows[i].input.value.trim();
      const cents = /^\d+(?:[.,]\d{0,2})?$/.test(raw) ? parseCents(raw) : 0;
      const amount = Number.isSafeInteger(cents) ? cents : 0;
      stakes[i] = state[i].fixed ? amount : wholeEuros(amount) * 100;
      anchor = i;
      if (!state[1-i].fixed) rebalance();
      render(i);
    }
    function render(focusedIdx) {
      state.forEach((s, i) => {
        if (root.getRootNode().activeElement !== rows[i].priceInput) rows[i].priceInput.value = fmtPrice(s.price);
        if (i !== focusedIdx)
          rows[i].input.value = s.fixed ? fmtCentsInput(stakes[i]) : (stakes[i] > 0 ? String(stakes[i] / 100) : '');
        rows[i].lab.firstChild.textContent = s.fixed ? 'Prijaté (€): ' : 'Vklad / strop (€): ';
        rows[i].input.setAttribute('aria-label', `${s.fixed ? 'Prijaté' : 'Vklad alebo strop'} v eurách — noha ${s.order}, ${s.bookmaker}`);
        rows[i].noteEl.textContent = s.fixed
          ? (isOverCapFixed() && stakes[i] > cap.legCapEuros * 100 || s.fixed && stakes[i] > cap.totalCapCents
              ? 'Prijaté nad limitom — ponechané v plnej sume.' : 'Prijaté — zadajte skutočnú sumu.')
          : (stakes[i] <= 0 ? 'Zadajte kladný vklad.' : `Počítam s ${fmtEUR(stakes[i])}.`);
        rows[i].noteEl.style.color = isOverCapFixed() ? '#971b16' : '#435575';
      });
      const nets = scenarioNets(stakes[0], state[0].price, stakes[1], state[1].price);
      const w = nets ? Math.min(nets[0], nets[1]) : null;
      worstEl.textContent = w == null ? 'Najhorší čistý výsledok: —' : `Najhorší čistý výsledok: ${fmtEUR(w)}`;
      netsEl.textContent = nets
        ? `Ak vyhrá #${state[0].order}: ${fmtEUR(nets[0])} · ak vyhrá #${state[1].order}: ${fmtEUR(nets[1])}` : '';
      const pr = pairEval();
      const lat = evaluateLatencyCutoff(ageSec, policy, ageOpts);
      const pairBlocked = pr.blocks.length > 0;
      const stornoIdx = state.findIndex(s => s.fixed);
      if (state.every(s => s.fixed)) {
        verdictEl.textContent = 'Oba tikety prijaté — skontroluj oba doklady. Neruš iba jednu nohu.';
        verdictEl.style.color = '#435575';
      } else if (pairBlocked) {
        verdictEl.textContent = 'Blokované pravidlom rizika páru — nepodávať';
        verdictEl.style.color = '#971b16';
      } else if (w == null || w <= 0 || isOverCapFixed()) {
        verdictEl.textContent = stornoIdx < 0 ? 'Zrušiť — nepodávať' : `Nepokračovať / overiť storno ${stornoIdx+1}. nohy`;
        verdictEl.style.color = '#971b16';
      } else if (!allowed) {
        verdictEl.textContent = 'Len prepočet — over oba tikety a pravidlá';
        verdictEl.style.color = '#435575';
      } else {
        verdictEl.textContent = 'Pokračovať (stále surebet)';
        verdictEl.style.color = '#065a3a';
      }
      const notes = [...pr.blocks, ...pr.warnings, ...(lat.warning ? [lat.warning] : [])];
      policyNoteEl.textContent = notes.map(n => n.message).join(' ');
      policyNoteEl.style.color = pairBlocked || lat.level === 'hard_warn' ? '#971b16' : '#7a4f01';
      const lim = [];
      if (Number.isFinite(cap.legCapEuros)) lim.push(`noha ≤ ${cap.legCapEuros} €`);
      if (Number.isFinite(cap.totalCapEuros)) lim.push(`spolu ≤ ${cap.totalCapEuros} €`);
      limEl.textContent = lim.length ? `${isOverCapFixed() ? 'Prekročený limit' : 'Limity'}: ${lim.join(' · ')}` : '';
    }
    // A changed quote must not resize an already accepted leg.
    function update(index, price) {
      const i = Number(index), p = Number(price);
      if (!Number.isInteger(i) || i < 0 || i > 1 || !validPrice(p) || state[i].fixed) return;
      state[i].price = p;
      rebalance();
      render(-1);
    }
    function allow(value) { if (allowed !== Boolean(value)) { allowed = Boolean(value); render(-1); } }
    function setAge(sec, opts) {
      const next = (typeof sec === 'number' && Number.isFinite(sec) && sec >= 0) ? sec : null;
      const nextOpts = opts && typeof opts === 'object' ? {...opts} : null;
      const optsChanged = JSON.stringify(ageOpts) !== JSON.stringify(nextOpts);
      if (ageSec !== next || optsChanged) { ageSec = next; ageOpts = nextOpts; render(-1); }
    }
    function snapshot() {
      const nets = scenarioNets(stakes[0], state[0].price, stakes[1], state[1].price);
      const pr = pairEval(), lat = evaluateLatencyCutoff(ageSec, policy, ageOpts);
      return {
        valid: stakes.every(v => v > 0) && state.every(s => validPrice(s.price)),
        allowed: allowed && !pr.blocks.length, overCapFixed: isOverCapFixed(),
        pairBlocks: pr.blocks, pairWarnings: pr.warnings, latencyWarning: lat.warning,
        worstNetCents: nets ? Math.min(nets[0], nets[1]) : null,
        scenarioNetsCents: nets, stakesCents: stakes.slice(), fixed: state.map(s => s.fixed),
        legs: state.map((s, i) => ({order: s.order, bookmaker: s.bookmaker, price: s.price, stakeCents: stakes[i], fixed: s.fixed})),
      };
    }
    render(-1);
    return {update, allow, setAge, snapshot};
  }
  globalThis.SurebetExecution = {mount, calc};
})();
