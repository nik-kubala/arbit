// node --test surebet/inspector/redesign/static/preview_arb.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

// Minimal deterministic DOM & storage shim for Node testing (zero external deps)
class FakeNode {
  constructor(nodeType = 1) {
    this.nodeType = nodeType;
    this.parentNode = null;
    this.childNodes = [];
    this.isConnected = true;
  }
  get firstChild() { return this.childNodes[0] || null; }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  append(...items) {
    for (const item of items) {
      if (item == null) continue;
      if (item instanceof FakeNode) this.appendChild(item);
      else this.appendChild(new FakeText(String(item)));
    }
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }
}

class FakeText extends FakeNode {
  constructor(text) {
    super(3);
    this.textContent = String(text);
  }
}

class FakeElement extends FakeNode {
  constructor(tag) {
    super(1);
    this.tagName = String(tag).toUpperCase();
    this.attributes = new Map();
    this.dataset = {};
    this.style = {
      setProperty: (k, v) => { this.style[k] = v; },
    };
    this.listeners = new Map();
    this.className = '';
    this.title = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
  }
  setAttribute(k, v) {
    const val = String(v);
    this.attributes.set(k, val);
    if (k === 'class') this.className = val;
    else if (k === 'title') this.title = val;
    else if (k === 'value') this.value = val;
    else if (k === 'checked') this.checked = val !== 'false';
    else if (k === 'disabled') this.disabled = val !== 'false';
    else if (k === 'hidden') this.hidden = val !== 'false';
    else if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = val;
    }
  }
  getAttribute(k) {
    if (k === 'class') return this.className;
    if (k === 'title') return this.title;
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (camel in this.dataset) return String(this.dataset[camel]);
    }
    return this.attributes.get(k) ?? null;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    const list = this.listeners.get(ev.type) || [];
    for (const fn of list) fn(ev);
  }
  click() {
    this.dispatchEvent({ type: 'click', preventDefault() {}, currentTarget: this });
  }
  get textContent() {
    return this.childNodes.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this.childNodes = [];
    if (v !== '' && v != null) this.appendChild(new FakeText(String(v)));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (el) => {
      for (const ch of el.children) {
        if (matchesSimple(ch, sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function matchesSimple(el, sel) {
  if (sel.startsWith('.')) return el.className.split(/\s+/).includes(sel.slice(1));
  if (sel.startsWith('[')) {
    const m = /^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(sel);
    if (!m) return false;
    const [, attr, val] = m;
    const actual = el.getAttribute(attr);
    return val === undefined ? actual !== null : actual === val;
  }
  return el.tagName.toLowerCase() === sel.toLowerCase();
}

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    clear: () => { map.clear(); },
  };
}

globalThis.Node = FakeNode;
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: (t) => new FakeText(t),
  getElementById: () => null,
  activeElement: null,
  body: new FakeElement('body'),
};

const mod = await import('./preview_arb.js');
const {
  CANONICAL_BOOKS,
  DEFAULT_POLICY,
  EMPTY_SLIP_PREF_KEY,
  STAKE_INPUT_PREF_KEY,
  buildPairLegs,
  classifyFreshness,
  classifySettlement,
  createHelperController,
  createPolicyController,
  filterArbRows,
  formatAgeSk,
  getReturnCount,
  legStornoTag,
  normalizeArbPayload,
  orderLegsForStorno,
  renderArbDetailBlocks,
  renderArbRowChips,
  renderFreshnessBadge,
  renderReturnBadge,
  renderSettlementBadge,
  renderStornoOrderStrip,
} = mod;

const T = 1_800_000_000;

function sampleLeg(bookmaker, extra = {}) {
  return {
    bookmaker,
    source: 'prematch',
    fixture: `fx_${bookmaker}`,
    market_id: `mkt_${bookmaker}`,
    selection_id: `sel_${bookmaker}`,
    outcome: extra.outcome || 'home',
    price: extra.price ?? 2.1,
    updated: extra.updated ?? (T - 150.34),
    event_name: extra.event_name ?? 'Slovan Bratislava - Spartak Trnava',
    market_name: extra.market_name ?? 'Víťaz zápasu',
    selection_name: extra.selection_name ?? 'Domáci',
    native_start: extra.native_start ?? (T + 7200),
    native_competition: extra.native_competition ?? 'Niké liga',
    ...extra,
  };
}

function sampleRow(extra = {}) {
  return {
    key: extra.key || 'arb_1',
    profit: extra.profit ?? 3.45,
    market: 'h2h',
    label: 'Víťaz zápasu',
    state: 'active',
    live: false,
    realizable: true,
    actionable: true,
    first_seen: T - 200,
    active_since: T - 180,
    deadline: T + 25,
    event: { sport: 'football', league: 'Niké liga', home: 'Slovan', away: 'Trnava', start: T + 7200, live: false },
    legs: [
      sampleLeg('FortunaSK', { outcome: 'home', price: 2.15 }),
      sampleLeg('MonacoBetSK', { outcome: 'away', price: 2.02, selection_name: 'Hostia' }),
    ],
    ...extra,
  };
}

// =========================================================================
// 1. Freshness formatting, all 7 phases, and SurebetFreshness delegation
// =========================================================================

test('formatAgeSk produces clean rounded Slovak durations with zero raw floats', () => {
  assert.equal(formatAgeSk(0), '0 s');
  assert.equal(formatAgeSk(4.2), '4 s');
  assert.equal(formatAgeSk(12.4), '12 s');
  assert.equal(formatAgeSk(59.6), '1 m');
  assert.equal(formatAgeSk(150.34), '2 m 30 s');
  assert.equal(formatAgeSk(300), '5 m');
  assert.equal(formatAgeSk(3660), '1 h 1 m');
  assert.equal(formatAgeSk(86400), '1 d');
  assert.equal(formatAgeSk(90000), '1 d 1 h');
  assert.equal(formatAgeSk(null), '–');
  assert.equal(formatAgeSk(-5), '–');
  assert.equal(formatAgeSk(NaN), '–');
  assert.ok(!formatAgeSk(150.34).includes('150.34'));
  assert.ok(!formatAgeSk(150.34).includes('.'));
});

test('classifyFreshness covers all 7 phases with zero 150.34 float and zero kalibrovaná simulácia', () => {
  delete globalThis.SurebetFreshness;

  // 1) passive_catalog <= 300s (150.34s passive age MUST stay neutral, NO red >15s alarm!)
  const passiveRow = sampleRow({
    actionable: false,
    revalidation: { status: 'detected' },
    legs: [
      sampleLeg('FortunaSK', { updated: T - 150.34 }),
      sampleLeg('NikeSK', { outcome: 'away', updated: T - 42.1 }),
    ],
  });
  const fPassive = classifyFreshness(passiveRow, null, T);
  assert.equal(fPassive.phase, 'passive_catalog');
  assert.equal(fPassive.reactionZone, 'waiting');
  assert.equal(fPassive.tone, 'neutral');
  assert.equal(fPassive.badge, 'Čaká na potvrdenie · vek v ponuke 2 m 30 s');
  assert.equal(fPassive.banner, null);
  assert.ok(!fPassive.badge.includes('150.34'));
  assert.ok(!fPassive.badge.toLowerCase().includes('kalibrovaná simulácia'));

  // passive_catalog > 300s TTL -> amber warn matching AG-LATENCY-UX parity
  const stalePassive = sampleRow({
    actionable: false,
    revalidation: { status: 'detected' },
    legs: [
      sampleLeg('FortunaSK', { updated: T - 365 }),
      sampleLeg('NikeSK', { outcome: 'away', updated: T - 20 }),
    ],
  });
  const fPassiveTtl = classifyFreshness(stalePassive, null, T);
  assert.equal(fPassiveTtl.phase, 'passive_catalog');
  assert.equal(fPassiveTtl.tone, 'warn');
  assert.equal(fPassiveTtl.badge, 'Starší kurz v ponuke · 6 m 5 s');
  assert.equal(fPassiveTtl.banner, 'Starší kurz v ponuke (> 5 m) — pred stávkou overte kurzy.');

  // 2) revalidation_pending
  const pendingRow = sampleRow({
    actionable: false,
    revalidation: { status: 'refreshing' },
    legs: [
      sampleLeg('FortunaSK', { updated: T - 150.34 }),
      sampleLeg('Tipos', { outcome: 'away', updated: T - 60 }),
    ],
  });
  const fPending = classifyFreshness(pendingRow, null, T);
  assert.equal(fPending.phase, 'revalidation_pending');
  assert.equal(fPending.reactionZone, 'waiting');
  assert.equal(fPending.tone, 'info');
  assert.equal(fPending.badge, 'Overuje sa… · ponuka 2 m 30 s');
  assert.equal(fPending.banner, null);

  // 3) confirmed_window <= 10s (optimal) — even if passive leg.updated is 150.34s old!
  const confirmedOk = sampleRow({
    confirmed_at: T - 4,
    revalidation: { status: 'confirmed', completed_at: T - 4 },
    legs: [
      sampleLeg('FortunaSK', { updated: T - 150.34 }),
      sampleLeg('MonacoBetSK', { outcome: 'away', updated: T - 110 }),
    ],
  });
  const fOk = classifyFreshness(confirmedOk, null, T);
  assert.equal(fOk.phase, 'confirmed_window');
  assert.equal(fOk.reactionZone, 'optimal');
  assert.equal(fOk.tone, 'ok');
  assert.equal(fOk.badge, 'Potvrdené pred 4 s · reakčné okno OK');
  assert.equal(fOk.banner, null);
  assert.equal(fOk.confirmedAgeSec, 4);

  // 4) confirmed_window 10-15s (elevated)
  const confirmedWarn = sampleRow({
    confirmed_at: T - 12,
    revalidation: { status: 'confirmed', completed_at: T - 12 },
  });
  const fWarn = classifyFreshness(confirmedWarn, null, T);
  assert.equal(fWarn.phase, 'confirmed_window');
  assert.equal(fWarn.reactionZone, 'elevated');
  assert.equal(fWarn.tone, 'warn');
  assert.equal(fWarn.badge, 'Potvrdené pred 12 s · spomaľuje sa');
  assert.equal(fWarn.banner, 'Potvrdené pred 12 s · spomaľuje sa (> 10 s) — sledujte zmenu kurzu alebo znova overte.');

  // 5) expired (> 15s post-confirmation)
  const confirmedExp = sampleRow({
    confirmed_at: T - 18,
    revalidation: { status: 'confirmed', completed_at: T - 18 },
  });
  const fExp = classifyFreshness(confirmedExp, null, T);
  assert.equal(fExp.phase, 'expired');
  assert.equal(fExp.reactionZone, 'expired');
  assert.equal(fExp.tone, 'bad');
  assert.equal(fExp.badge, 'Potvrdenie vypršalo (> 15 s) — nutná nová kontrola');
  assert.equal(fExp.banner, 'Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola kurzu pred podaním.');

  // 5b) expired with age <= hard_sec (e.g. valid_until passed at 8 s): MUST NOT emit "8 s > 15 s"!
  const earlyExp = sampleRow({
    confirmed_at: T - 8,
    actionable: true,
    actionable_until: T - 1,
    revalidation: { status: 'confirmed', completed_at: T - 8 },
  });
  const fEarlyExp = classifyFreshness(earlyExp, null, T);
  assert.equal(fEarlyExp.phase, 'expired');
  assert.equal(fEarlyExp.reactionZone, 'expired');
  assert.equal(fEarlyExp.tone, 'bad');
  assert.equal(fEarlyExp.badge, 'Potvrdenie vypršalo (8 s) — nutná nová kontrola');
  assert.equal(fEarlyExp.banner, 'Potvrdenie vypršalo (8 s) — nutná nová kontrola kurzu pred podaním.');
  assert.ok(!fEarlyExp.badge.includes('> 15 s'));
  assert.ok(!fEarlyExp.banner.includes('> 15 s'));

  // 6) estimated_window (guarantee_verified === false) across optimal, elevated, expired
  const estOk = sampleRow({
    confirmed_at: T - 4,
    guarantee_verified: false,
    revalidation: { status: 'estimated', completed_at: T - 4 },
  });
  const fEstOk = classifyFreshness(estOk, null, T);
  assert.equal(fEstOk.phase, 'estimated_window');
  assert.equal(fEstOk.reactionZone, 'optimal');
  assert.equal(fEstOk.tone, 'warn');
  assert.ok(fEstOk.badge.includes('bez garancie'));
  assert.equal(fEstOk.banner, null);

  const estWarn = sampleRow({
    confirmed_at: T - 12,
    guarantee_verified: false,
    revalidation: { status: 'estimated', completed_at: T - 12 },
  });
  const fEstWarn = classifyFreshness(estWarn, null, T);
  assert.equal(fEstWarn.phase, 'estimated_window');
  assert.equal(fEstWarn.reactionZone, 'elevated');
  assert.equal(fEstWarn.tone, 'warn');
  assert.ok(fEstWarn.badge.includes('bez garancie'));
  assert.ok(fEstWarn.banner && fEstWarn.banner.includes('bez garancie'));

  const estExp = sampleRow({
    confirmed_at: T - 18,
    guarantee_verified: false,
    revalidation: { status: 'estimated', completed_at: T - 18 },
  });
  const fEstExp = classifyFreshness(estExp, null, T);
  assert.equal(fEstExp.phase, 'expired');
  assert.equal(fEstExp.tone, 'bad');
  assert.ok(fEstExp.badge.includes('bez garancie'));

  // 7) invalidated
  const invRow = sampleRow({ revalidation: { status: 'invalidated' } });
  const fInv = classifyFreshness(invRow, null, T);
  assert.equal(fInv.phase, 'invalidated');
  assert.equal(fInv.reactionZone, 'invalidated');
  assert.equal(fInv.tone, 'bad');
  assert.equal(fInv.badge, 'Neplatné — kurz sa zmenil');
  assert.ok(fInv.banner && fInv.banner.includes('zneplatnená'));

  // 8) live phase
  const liveRow = sampleRow({ live: true });
  const fLive = classifyFreshness(liveRow, null, T);
  assert.equal(fLive.phase, 'live');
  assert.equal(fLive.reactionZone, 'live');
  assert.equal(fLive.tone, 'warn');

  // Verify none of the active badges or banners ever mention "kalibrovaná simulácia"
  for (const res of [fPassive, fPassiveTtl, fPending, fOk, fWarn, fExp, fEstOk, fEstWarn, fEstExp, fInv]) {
    assert.ok(!res.badge.toLowerCase().includes('kalibrovaná simulácia'));
    assert.ok(!(res.banner || '').toLowerCase().includes('kalibrovaná simulácia'));
  }

  // DOM renderer check
  const rendered = renderFreshnessBadge(passiveRow, null, T);
  assert.equal(rendered.badgeEl.getAttribute('data-freshness-phase'), 'passive_catalog');
  assert.ok(rendered.badgeEl.className.includes('p-tone-neutral'));
  assert.ok(!rendered.badgeEl.textContent.includes('150.34'));
  assert.equal(rendered.bannerEl, null);

  const renderedWarn = renderFreshnessBadge(confirmedWarn, null, T);
  assert.ok(renderedWarn.bannerEl);
  assert.ok(renderedWarn.bannerEl.textContent.includes('> 10 s'));
});

test('classifyFreshness reads R20 row.freshness directly and delegates to globalThis.SurebetFreshness', () => {
  const r20Row = sampleRow({
    freshness: {
      schema_version: 1,
      phase: 'confirmed_window',
      reaction_zone: 'optimal',
      severity: 'ok',
      badge_sk: 'Potvrdené pred 3 s · reakčné okno OK',
      banner_sk: null,
      passive_age_sec: 148.9,
      confirmed_age_sec: 3.1,
      legs: [{ bookmaker: 'FortunaSK', confirmed_age_sec: 3.1 }],
    },
  });
  const direct = classifyFreshness(r20Row, null, T);
  assert.equal(direct.phase, 'confirmed_window');
  assert.equal(direct.reactionZone, 'optimal');
  assert.equal(direct.tone, 'ok');
  assert.equal(direct.badge, 'Potvrdené pred 3 s · reakčné okno OK');
  assert.equal(direct.banner, null);
  assert.equal(direct.passiveAgeSec, 148.9);
  assert.equal(direct.confirmedAgeSec, 3.1);
  assert.equal(direct.legs.length, 1);

  let calledWith = null;
  const rawArbObj = { key: 'raw_key', legs: r20Row.legs };
  globalThis.SurebetFreshness = {
    classifyOpportunityFreshness(opp, policy, nowSec) {
      calledWith = { opp, policy, nowSec };
      return {
        phase: 'confirmed_window',
        reaction_zone: 'elevated',
        severity: 'warn',
        badge_sk: 'Potvrdené pred 11 s · spomaľuje sa',
        banner_sk: 'Potvrdené pred 11 s · spomaľuje sa (> 10 s) — sledujte zmenu kurzu alebo znova overte.',
        passive_age_sec: 95,
        confirmed_age_sec: 11,
        legs: [{ bookmaker: 'FortunaSK', phase: 'confirmed_window' }],
      };
    },
  };
  try {
    const out = classifyFreshness({ ...r20Row, rawArb: rawArbObj }, { latency_warn_soft_sec: 10 }, T);
    assert.equal(calledWith.opp, rawArbObj);
    assert.equal(calledWith.nowSec, T);
    assert.equal(out.phase, 'confirmed_window');
    assert.equal(out.reactionZone, 'elevated');
    assert.equal(out.tone, 'warn');
    assert.equal(out.badge, 'Potvrdené pred 11 s · spomaľuje sa');
    assert.ok(out.banner.includes('> 10 s'));
    assert.equal(out.confirmedAgeSec, 11);
  } finally {
    delete globalThis.SurebetFreshness;
  }
});

test('delegates cleanly to real SurebetFreshness when available on disk or in sibling git commit', () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const diskPath = join(here, '../../static/freshness.js');
  let freshnessSrc = null;
  if (existsSync(diskPath)) {
    freshnessSrc = readFileSync(diskPath, 'utf8');
  } else {
    try {
      freshnessSrc = execFileSync(
        'git',
        ['show', '5ec781b96bb1:surebet/inspector/static/freshness.js'],
        { cwd: here, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] },
      );
    } catch {
      freshnessSrc = null;
    }
  }
  if (!freshnessSrc) return;

  const ctx = { globalThis: {} };
  ctx.globalThis = ctx;
  vm.runInNewContext(freshnessSrc, ctx);
  assert.equal(typeof ctx.SurebetFreshness?.classifyOpportunityFreshness, 'function');
  globalThis.SurebetFreshness = ctx.SurebetFreshness;
  try {
    // Passive 150.34s -> neutral, zero raw float, zero kalibrovaná simulácia
    const passiveRes = classifyFreshness(sampleRow({
      actionable: false,
      revalidation: { status: 'detected' },
      legs: [sampleLeg('FortunaSK', { updated: T - 150.34 }), sampleLeg('NikeSK', { outcome: 'away', updated: T - 20 })],
    }), null, T);
    assert.equal(passiveRes.phase, 'passive_catalog');
    assert.equal(passiveRes.tone, 'neutral');
    assert.equal(passiveRes.badge, 'Čaká na potvrdenie · vek v ponuke 2 m 30 s');
    assert.equal(passiveRes.banner, null);
    assert.ok(!passiveRes.badge.includes('150.34'));

    // Passive >300s -> warn "Starší kurz v ponuke"
    const stalePassiveRes = classifyFreshness(sampleRow({
      actionable: false,
      revalidation: { status: 'detected' },
      legs: [sampleLeg('FortunaSK', { updated: T - 365 }), sampleLeg('NikeSK', { outcome: 'away', updated: T - 20 })],
    }), null, T);
    assert.equal(stalePassiveRes.phase, 'passive_catalog');
    assert.equal(stalePassiveRes.tone, 'warn');
    assert.equal(stalePassiveRes.badge, 'Starší kurz v ponuke · 6 m 5 s');

    // Confirmed 4s, 12s, 18s
    const c4 = classifyFreshness(sampleRow({
      confirmed_at: T - 4,
      revalidation: { status: 'confirmed', completed_at: T - 4 },
    }), null, T);
    assert.equal(c4.phase, 'confirmed_window');
    assert.equal(c4.reactionZone, 'optimal');
    assert.equal(c4.tone, 'ok');

    const c12 = classifyFreshness(sampleRow({
      confirmed_at: T - 12,
      revalidation: { status: 'confirmed', completed_at: T - 12 },
    }), null, T);
    assert.equal(c12.phase, 'confirmed_window');
    assert.equal(c12.reactionZone, 'elevated');
    assert.equal(c12.tone, 'warn');
    assert.ok(c12.banner && c12.banner.includes('> 10 s'));

    const c18 = classifyFreshness(sampleRow({
      confirmed_at: T - 18,
      revalidation: { status: 'confirmed', completed_at: T - 18 },
    }), null, T);
    assert.equal(c18.reactionZone, 'expired');
    assert.equal(c18.tone, 'bad');
    assert.ok(c18.banner && c18.banner.includes('18 s > 15 s'));

    // Expired early at 8s -> gated inequality (no "8 s > 15 s")
    const exp8 = classifyFreshness(sampleRow({
      confirmed_at: T - 8,
      actionable: true,
      actionable_until: T - 1,
      revalidation: { status: 'confirmed', completed_at: T - 8 },
    }), null, T);
    assert.equal(exp8.phase, 'expired');
    assert.equal(exp8.tone, 'bad');
    assert.ok(!exp8.banner.includes('8 s > 15 s'));
  } finally {
    delete globalThis.SurebetFreshness;
  }
});

// =========================================================================
// 2. Storno leg order across all 7 bookmakers including MonacoBetSK
// =========================================================================

test('orderLegsForStorno enforces canonical rank across all 7 books, Assisted.ordered & backend storno_order', () => {
  // All 7 books in reverse order -> must sort FortunaSK(1), NikeSK(2), Tipos(3), MonacoBetSK(4a), TipsportSK(4b), Synottip(5), Stake(6)
  const all7Row = sampleRow({
    legs: [
      sampleLeg('Stake'),
      sampleLeg('Synottip'),
      sampleLeg('TipsportSK'),
      sampleLeg('MonacoBetSK'),
      sampleLeg('Tipos'),
      sampleLeg('NikeSK'),
      sampleLeg('FortunaSK'),
    ],
  });
  const ordered = orderLegsForStorno(all7Row);
  assert.deepEqual(
    ordered.map((x) => x.bookmaker),
    ['FortunaSK', 'NikeSK', 'Tipos', 'MonacoBetSK', 'TipsportSK', 'Synottip', 'Stake'],
  );
  assert.equal(ordered[0].shortLabel, '1. podať prvú (storno 10m)');
  assert.equal(ordered[1].shortLabel, '2. po prijatí');
  assert.equal(ordered[6].jurisdictionBlocked, true);

  // Pair labels for each first-leg tier
  assert.equal(
    orderLegsForStorno(sampleRow({ legs: [sampleLeg('Synottip'), sampleLeg('NikeSK')] }))[0].shortLabel,
    '1. podať prvú (storno 5m)',
  );
  assert.equal(
    orderLegsForStorno(sampleRow({ legs: [sampleLeg('MonacoBetSK'), sampleLeg('Tipos')] }))[0].shortLabel,
    '1. podať prvú (storno 1m)',
  );
  assert.equal(
    orderLegsForStorno(sampleRow({ legs: [sampleLeg('Synottip'), sampleLeg('MonacoBetSK')] }))[0].shortLabel,
    '1. podať prvú (online storno)',
  );
  assert.equal(
    orderLegsForStorno(sampleRow({ legs: [sampleLeg('Synottip'), sampleLeg('Stake')] }))[0].shortLabel,
    '1. podať (bez online storna)',
  );

  // Backend storno_order precedence
  const backendOrderedRow = sampleRow({
    legs: [sampleLeg('Tipos'), sampleLeg('FortunaSK')],
    feasibility: {
      technical: {
        storno_order: [
          { order: 1, leg_index: 1, bookmaker: 'FortunaSK', storno_online: 'verified', storno_minutes: 10, storno_rank: 1 },
          { order: 2, leg_index: 0, bookmaker: 'Tipos', storno_online: 'verified', storno_minutes: 1, storno_rank: 3 },
        ],
      },
    },
  });
  const fromBackend = orderLegsForStorno(backendOrderedRow);
  assert.equal(fromBackend[0].bookmaker, 'FortunaSK');
  assert.equal(fromBackend[0].legIndex, 1);
  assert.equal(fromBackend[1].bookmaker, 'Tipos');
  assert.equal(fromBackend[1].legIndex, 0);

  // Delegation to real surebet/inspector/static/assisted.js
  const here = dirname(fileURLToPath(import.meta.url));
  const assistedSrc = readFileSync(join(here, '../../static/assisted.js'), 'utf8');
  const ctx = { globalThis: {} };
  ctx.globalThis = ctx;
  vm.runInNewContext(assistedSrc, ctx);
  globalThis.Assisted = ctx.Assisted;
  try {
    const viaAssisted = orderLegsForStorno(sampleRow({ legs: [sampleLeg('TipsportSK'), sampleLeg('MonacoBetSK')] }));
    assert.deepEqual(viaAssisted.map((x) => x.bookmaker), ['MonacoBetSK', 'TipsportSK']);
    assert.equal(viaAssisted[0].shortLabel, '1. podať prvú (online storno)');
    assert.equal(viaAssisted[1].shortLabel, '2. po prijatí');
  } finally {
    delete globalThis.Assisted;
  }

  // DOM helpers
  const strip = renderStornoOrderStrip(backendOrderedRow);
  assert.ok(strip);
  assert.ok(strip.textContent.includes('1. podať prvú (storno 10m)'));
  assert.ok(strip.textContent.includes('2. po prijatí'));
  const tag0 = legStornoTag(backendOrderedRow, 0);
  const tag1 = legStornoTag(backendOrderedRow, 1);
  assert.equal(tag1.textContent, '1. podať prvú (storno 10m)');
  assert.equal(tag0.textContent, '2. po prijatí');
});

// =========================================================================
// 3. Two-tier settlement & return badge
// =========================================================================

test('classifySettlement and renderSettlementBadge handle all two-tier states honestly', () => {
  const diffRow = sampleRow({
    settlement: 'unverified',
    settlement_tiers: { completed: 'verified', postponement: 'different' },
  });
  const diff = classifySettlement(diffRow);
  assert.equal(diff.status, 'postponement_different');
  assert.equal(diff.tone, 'warn');
  assert.equal(diff.label, 'Odloženie: odlišné pravidlá');
  assert.ok(diff.tooltip.includes('Fortuna D+1'));
  assert.ok(diff.tooltip.includes('Tipos D+2'));
  assert.ok(diff.tooltip.includes('Niké 24h'));
  assert.ok(diff.tooltip.includes('Tipsport & MonacoBet 12h'));
  assert.ok(diff.tooltip.includes('Stake 48h'));

  const inc = classifySettlement(sampleRow({ settlement: 'incompatible', settlement_tiers: { completed: 'incompatible', postponement: 'different' } }));
  assert.equal(inc.status, 'incompatible');
  assert.equal(inc.tone, 'bad');
  assert.equal(inc.label, 'Nekompatibilné vyhodnotenie');

  const ok = classifySettlement(sampleRow({ settlement: 'verified', settlement_tiers: { completed: 'verified', postponement: 'verified' } }));
  assert.equal(ok.status, 'verified');
  assert.equal(ok.tone, 'ok');
  assert.equal(ok.label, 'Pravidlá overené');

  // Completed verified but postponement unverified MUST NOT show verified ok!
  const partial = classifySettlement(sampleRow({ settlement: 'unverified', settlement_tiers: { completed: 'verified', postponement: 'unverified' } }));
  assert.equal(partial.status, 'unverified');
  assert.equal(partial.tone, 'neutral');
  assert.equal(partial.label, 'Pravidlá neoverené');

  const badgeEl = renderSettlementBadge(diffRow);
  assert.ok(badgeEl.className.includes('p-tone-warn'));
  assert.ok(badgeEl.textContent.includes('Odloženie: odlišné pravidlá'));
});

test('getReturnCount and renderReturnBadge return null for brand-new and pill for returning rows', () => {
  assert.equal(getReturnCount(sampleRow()), 0);
  assert.equal(renderReturnBadge(sampleRow()), null);
  assert.equal(renderReturnBadge(sampleRow({ return_info: { is_returning: false, return_count: 0, occurrence_count: 1 } })), null);

  const returning = sampleRow({
    return_info: {
      is_returning: true,
      return_count: 3,
      occurrence_count: 4,
      peak_roi_pct: 4.82,
      first_seen_ago_sec: 420,
      verified_occurrence_count: 2,
    },
  });
  assert.equal(getReturnCount(returning), 3);
  const elCompact = renderReturnBadge(returning, { compact: true });
  assert.ok(elCompact);
  assert.equal(elCompact.textContent, 'Návrat č. 3');
  const elFull = renderReturnBadge(returning);
  assert.ok(elFull.textContent.includes('Návrat č. 3'));
  assert.ok(elFull.title.includes('prvýkrát pred 7 m'));

  const isRetOnly = sampleRow({ is_returning: true });
  assert.equal(getReturnCount(isRetOnly), 1);
  assert.ok(renderReturnBadge(isRetOnly).textContent.includes('Návrat č. 1'));
});

// =========================================================================
// 4. Live /api/arb normalization & 2-leg / realizable filters
// =========================================================================

test('normalizeArbPayload preserves all 7/7 bookmakers including MonacoBetSK (event_url: null) and skips live', () => {
  const payload = {
    now: T,
    running: true,
    opportunities: [
      {
        key: 'opp_monaco',
        profit: 2.9,
        market: 'h2h',
        label: 'Víťaz zápasu',
        state: 'active',
        live: false,
        realizable: true,
        actionable: true,
        actionable_until: T + 20,
        identity_valid_until: T + 600,
        first_seen: T - 90,
        event: { sport: 'icehockey', league: 'Tipos Extraliga', home: 'Košice', away: 'Zvolen', start: T + 3600 },
        allocation: { legs: [{ bookmaker: 'FortunaSK', stake: 12 }, { bookmaker: 'MonacoBetSK', stake: 13 }] },
        settlement_tiers: { completed: 'verified', postponement: 'different' },
        return_info: { is_returning: true, return_count: 2 },
        legs: [
          sampleLeg('FortunaSK', { outcome: 'home', price: 2.1 }),
          sampleLeg('MonacoBetSK', {
            outcome: 'away',
            price: 2.04,
            deep_link: {
              schema: 'surebet-deeplink/1',
              bookmaker: 'MonacoBetSK',
              native_event_id: 'fx_MonacoBetSK',
              native_market_id: 'mkt_MonacoBetSK',
              native_selection_id: 'sel_MonacoBetSK',
              event_url: null,
              capabilities: { event_link: false },
              limitations: ['iframe_portal_only'],
            },
          }),
        ],
      },
      {
        key: 'opp_live_skip',
        profit: 6.1,
        market: 'h2h',
        state: 'active',
        live: true,
        event: { sport: 'tennis', home: 'A', away: 'B', start: T - 600, live: true },
        legs: [sampleLeg('FortunaSK'), sampleLeg('NikeSK', { outcome: 'away' })],
      },
      {
        key: 'opp_3leg_stake',
        profit: 1.8,
        market: '1x2',
        state: 'active',
        live: false,
        realizable: false,
        event: { sport: 'football', home: 'X', away: 'Y', start: T + 7200 },
        legs: [
          sampleLeg('Tipos', { outcome: 'home', price: 3.2 }),
          sampleLeg('Synottip', { outcome: 'draw', price: 3.3 }),
          sampleLeg('Stake', { outcome: 'away', price: 3.1 }),
        ],
      },
    ],
    pending: [
      {
        key: 'opp_monaco', // duplicate key -> must be deduplicated
        profit: 2.9,
        market: 'h2h',
        live: false,
        event: { sport: 'icehockey', home: 'Košice', away: 'Zvolen', start: T + 3600 },
        legs: [sampleLeg('FortunaSK'), sampleLeg('MonacoBetSK', { outcome: 'away' })],
      },
      {
        key: 'pend_tipsport',
        profit: 1.5,
        market: 'h2h',
        live: false,
        event: { sport: 'tennis', home: 'P1', away: 'P2', start: T + 5400 },
        legs: [sampleLeg('NikeSK', { outcome: 'home' }), sampleLeg('TipsportSK', { outcome: 'away' })],
      },
    ],
  };

  const rows = normalizeArbPayload(payload, T);
  assert.equal(rows.length, 3);
  assert.deepEqual(rows.map((r) => r.key), ['opp_monaco', 'opp_3leg_stake', 'pend_tipsport']);

  // All 7/7 bookmakers preserved across normalized rows
  const seenBooks = new Set(rows.flatMap((r) => r.legs.map((l) => l.bookmaker)));
  for (const bk of CANONICAL_BOOKS) assert.ok(seenBooks.has(bk), `missing ${bk}`);

  const monacoRow = rows[0];
  assert.equal(monacoRow.legs[1].bookmaker, 'MonacoBetSK');
  assert.equal(monacoRow.legs[1].deep_link.event_url, null);
  assert.equal(monacoRow.legs[0].stake, 12);
  assert.equal(monacoRow.legs[1].stake, 13);
  assert.equal(monacoRow.rawArb.key, 'opp_monaco');
  assert.equal(monacoRow.deadline, T + 20);
  assert.equal(monacoRow.settlement_tiers.postponement, 'different');
  assert.equal(monacoRow.return_info.return_count, 2);

  // Filters: 2-leg only
  const twoLeg = filterArbRows(rows, { twoLegOnly: true }, T);
  assert.deepEqual(twoLeg.map((r) => r.key), ['opp_monaco', 'pend_tipsport']);

  // Filters: realizableOnly excludes 3-leg/Stake/non-realizable and pending state
  const realizable = filterArbRows(rows, { twoLegOnly: true, realizableOnly: true }, T);
  assert.deepEqual(realizable.map((r) => r.key), ['opp_monaco']);

  // Expired deadline excluded by realizableOnly
  assert.deepEqual(filterArbRows(rows, { realizableOnly: true }, T + 25), []);

  // Jurisdiction-blocked Stake leg excluded even if realizable flag wasn't explicitly false
  const stakeRow = sampleRow({
    key: 'stake_block',
    realizable: true,
    legs: [sampleLeg('FortunaSK'), sampleLeg('Stake', { outcome: 'away' })],
  });
  assert.deepEqual(filterArbRows([stakeRow], { realizableOnly: true }, T), []);
});

// =========================================================================
// 5. Unified Quick Prefill (12-tuple 7/7 books) + Helper Controller gating
// =========================================================================

test('buildPairLegs emits exact 12-tuples for all 7/7 bookmakers', () => {
  const row = sampleRow({
    legs: CANONICAL_BOOKS.map((bk, idx) => sampleLeg(bk, {
      price: 2.0 + idx * 0.1,
      native_start: T + 3600 + idx,
      native_competition: `Liga ${bk}`,
    })),
  });
  const tuples = buildPairLegs(row);
  assert.equal(tuples.length, 7);
  for (let i = 0; i < CANONICAL_BOOKS.length; i += 1) {
    const bk = CANONICAL_BOOKS[i];
    const t = tuples[i];
    assert.equal(t.length, 12);
    assert.deepEqual(t, [
      bk,
      'prematch',
      `fx_${bk}`,
      `mkt_${bk}`,
      `sel_${bk}`,
      'home',
      2.0 + i * 0.1,
      'Slovan Bratislava - Spartak Trnava',
      'Víťaz zápasu',
      'Domáci',
      T + 3600 + i,
      `Liga ${bk}`,
    ]);
  }
});

test('createHelperController handles silent offline polling, strict opt-in gating, and hud/hud-pair calls', async () => {
  const storage = makeMemoryStorage();
  const posts = [];
  let helperResponse = { ok: false, reachable: false, status: 'offline' };

  const helper = createHelperController({
    storage,
    now: () => T,
    fetchJson: async (url, opts) => {
      if (opts?.method === 'POST') {
        posts.push({ url, body: opts.body });
        return { ok: true, message: 'OK' };
      }
      if (helperResponse instanceof Error) throw helperResponse;
      return helperResponse;
    },
  });

  // Defaults are strictly opt-in false
  assert.deepEqual(helper.getPrefs(), { allowEmptySlip: false, prefillStake: false });
  assert.equal(helper.canEmptySlip('FortunaSK'), false);
  assert.equal(helper.canStakePrefill('FortunaSK'), false);

  // Silent offline polling
  const stOffline = await helper.poll({ schedule: false });
  assert.equal(stOffline.checked, true);
  assert.equal(stOffline.reachable, false);

  // Even when prefs are enabled, offline helper MUST keep gates false
  helper.setPrefs({ allowEmptySlip: true, prefillStake: true });
  assert.equal(storage.getItem(EMPTY_SLIP_PREF_KEY), '1');
  assert.equal(storage.getItem(STAKE_INPUT_PREF_KEY), '1');
  assert.equal(helper.canEmptySlip('FortunaSK'), false);
  assert.equal(helper.canStakePrefill('FortunaSK'), false);

  // Online helper WITHOUT guards still blocks
  helperResponse = {
    ok: true,
    reachable: true,
    version: '1.0.0',
    empty_slip_guard: false,
    stake_input_guard: false,
    profile_empty_slip_click_supported: { FortunaSK: true, MonacoBetSK: true },
    stake_input_prefill_supported: { FortunaSK: true, MonacoBetSK: true },
  };
  await helper.poll({ schedule: false });
  assert.equal(helper.getStatus().reachable, true);
  assert.equal(helper.canEmptySlip('FortunaSK'), false);
  assert.equal(helper.canStakePrefill('FortunaSK'), false);

  // Online helper WITH guards and per-book support
  helperResponse = {
    ok: true,
    reachable: true,
    version: '1.0.0',
    chrome_ready: true,
    empty_slip_guard: true,
    stake_input_guard: true,
    profile_empty_slip_click_supported: { FortunaSK: true, MonacoBetSK: true, Stake: false },
    stake_input_prefill_supported: { FortunaSK: true, MonacoBetSK: false },
  };
  const pill = helper.renderStatusPill();
  await helper.poll({ schedule: false });
  assert.ok(pill.className.includes('p-tone-ok'));
  assert.ok(pill.textContent.includes('v1.0.0'));

  assert.equal(helper.canEmptySlip('FortunaSK'), true);
  assert.equal(helper.canEmptySlip(['FortunaSK', 'MonacoBetSK']), true);
  assert.equal(helper.canEmptySlip(['FortunaSK', 'Stake']), false);
  assert.equal(helper.canStakePrefill('FortunaSK'), true);
  assert.equal(helper.canStakePrefill('MonacoBetSK'), false);
  assert.equal(helper.canStakePrefill(['FortunaSK', 'MonacoBetSK']), false);

  // prefillPair sends POST /api/helper/hud-pair with exact gated flags
  const row = sampleRow({ deadline: T + 30 });
  const pairRes = await helper.prefillPair(row);
  assert.equal(pairRes.ok, true);
  assert.equal(posts[0].url, '/api/helper/hud-pair');
  assert.equal(posts[0].body.mode, 'MANUAL');
  assert.equal(posts[0].body.legs.length, 2);
  assert.equal(posts[0].body.legs[0].length, 12);
  assert.equal(posts[0].body.allow_profile_empty_slip_click, true);
  assert.equal('prefill_stake_input' in posts[0].body, false); // MonacoBetSK stake prefill false -> pair gated off!

  // prefillLeg for FortunaSK enables prefill_stake_input
  const legRes = await helper.prefillLeg(row, 0);
  assert.equal(legRes.ok, true);
  assert.equal(posts[1].url, '/api/helper/hud');
  assert.equal(posts[1].body.index, 0);
  assert.equal(posts[1].body.allow_profile_empty_slip_click, true);
  assert.equal(posts[1].body.prefill_stake_input, true);

  // Expired row blocked cleanly before posting
  const expRes = await helper.prefillPair(sampleRow({ deadline: T - 1 }));
  assert.equal(expRes.ok, false);
  assert.equal(expRes.error, 'confirmation_expired');
  assert.equal(posts.length, 2);

  // Network throw handled silently without crash
  helperResponse = new Error('ECONNREFUSED');
  const stErr = await helper.poll({ schedule: false });
  assert.equal(stErr.reachable, false);
  assert.ok(pill.textContent.includes('offline'));

  helper.stop();
});

// =========================================================================
// 6. Policy controller payload preservation & UI detail/row renderers
// =========================================================================

test('createPolicyController preserves unknown/existing keys and keeps stake top-level on save', async () => {
  assert.deepEqual(DEFAULT_POLICY, {
    stake: 25,
    leg_limit: 15,
    daily_limit: 4,
    start: '08:00',
    end: '22:00',
    two_only: true,
  });

  const sent = [];
  let savedCbCount = 0;
  const ctrl = createPolicyController({
    fetchJson: async (url) => {
      assert.equal(url, '/api/execution-policy/presets');
      return {
        presets: [
          { id: 'conservative', label: 'Konzervatívny', rules: { leg_limit: 10, daily_limit: 3, start: '09:00', end: '21:00' } },
        ],
      };
    },
    postJson: async (url, body) => {
      sent.push({ url, body });
      return { ok: true, message: 'Spustené.' };
    },
    onSaved: () => { savedCbCount += 1; },
  });

  ctrl.syncFromArb({
    params: { stake: 25 },
    execution: {
      leg_limit: 15,
      daily_limit: 4,
      daily_cap: 120,
      start: '08:00',
      end: '22:00',
      spacing: 10,
      two_only: true,
      double_no_storno_action: 'block',
      blocked_pairs: ['Stake × Synottip'],
      pair_risk_overrides: { 'FortunaSK × Tipos': 'allow' },
      latency_warn_soft_sec: 10,
      latency_warn_hard_sec: 15,
      future_custom_key: 'preserve-me',
    },
  });

  const presets = await ctrl.loadPresets();
  assert.equal(presets.presets.length, 1);

  const res = await ctrl.save({ stake: 35, leg_limit: 20, daily_limit: 6, start: '09:00', end: '21:30' });
  assert.equal(res.ok, true);
  assert.equal(savedCbCount, 1);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].url, '/api/arb/start');
  assert.equal(sent[0].body.stake, 35);
  assert.equal('stake' in sent[0].body.execution, false);
  assert.deepEqual(sent[0].body.execution, {
    leg_limit: 20,
    daily_limit: 6,
    daily_cap: 120,
    start: '09:00',
    end: '21:30',
    spacing: 10,
    two_only: true,
    double_no_storno_action: 'block',
    blocked_pairs: ['Stake × Synottip'],
    pair_risk_overrides: { 'FortunaSK × Tipos': 'allow' },
    latency_warn_soft_sec: 10,
    latency_warn_hard_sec: 15,
    future_custom_key: 'preserve-me',
  });

  // Validation guards
  const badHours = await ctrl.save({ start: '10:00', end: '10:00' });
  assert.equal(badHours.ok, false);
  assert.equal(badHours.error, 'validation');

  const badStake = await ctrl.save({ stake: 0 });
  assert.equal(badStake.ok, false);

  // Panel DOM contains opt-in labels, wires toggles & form submit, and has ZERO operator clutter
  const helperStorage = makeMemoryStorage();
  const helper = createHelperController({
    storage: helperStorage,
    now: () => T,
    fetchJson: async () => ({ ok: false, reachable: false, status: 'offline' }),
  });
  const panel = ctrl.renderPanel({ helper, hidden: false });
  assert.ok(panel.className.includes('p-policy-panel'));
  assert.ok(panel.textContent.includes('Prázdny tiket v profile (opt-in)'));
  assert.ok(panel.textContent.includes('Predvyplnenie vkladu (opt-in)'));
  const checkboxes = panel.querySelectorAll('input').filter((el) => el.getAttribute('type') === 'checkbox');
  assert.equal(checkboxes.length, 2);
  checkboxes[0].checked = true;
  checkboxes[0].dispatchEvent({ type: 'change' });
  assert.equal(helper.getPrefs().allowEmptySlip, true);
  assert.equal(helperStorage.getItem(EMPTY_SLIP_PREF_KEY), '1');
  helper.stop();
  for (const forbidden of ['Kvalita zberu', 'Prevádzka', 'Identita', 'Revízia']) {
    assert.ok(!panel.textContent.includes(forbidden), `operator clutter leaked: ${forbidden}`);
  }
});

test('renderArbRowChips and renderArbDetailBlocks render valid, accessible DOM without operator clutter', () => {
  const storage = makeMemoryStorage();
  const helper = createHelperController({
    storage,
    now: () => T,
    fetchJson: async () => ({ ok: false, reachable: false, status: 'offline' }),
  });

  const row = sampleRow({
    confirmed_at: T - 12,
    revalidation: { status: 'confirmed', completed_at: T - 12 },
    settlement: 'unverified',
    settlement_tiers: { completed: 'verified', postponement: 'different' },
    return_info: { is_returning: true, return_count: 2, peak_roi_pct: 4.1 },
  });

  // Row chips: strictly inline phrasing tags safe inside <button class="offer">
  const chips = renderArbRowChips(row, null, T);
  assert.ok(chips);
  assert.equal(chips.tagName, 'SPAN');
  const disallowedInsideButton = ['BUTTON', 'A', 'DIV', 'INPUT', 'SELECT'];
  const walkCheck = (node) => {
    assert.ok(!disallowedInsideButton.includes(node.tagName), `invalid tag inside button: ${node.tagName}`);
    for (const ch of node.children) walkCheck(ch);
  };
  walkCheck(chips);
  assert.ok(chips.textContent.includes('Potvrdené 12 s'));
  assert.ok(chips.textContent.includes('Odloženie: odlišné pravidlá'));
  assert.ok(chips.textContent.includes('Návrat č. 2'));

  // Detail blocks
  const blocks = renderArbDetailBlocks(row, { helper, nowSec: T });
  assert.ok(blocks.summaryBadges);
  assert.ok(blocks.stornoBar);
  assert.ok(blocks.prefillBar);
  assert.ok(blocks.summaryBadges.textContent.includes('Potvrdené pred 12 s · spomaľuje sa'));
  assert.ok(blocks.summaryBadges.textContent.includes('Odloženie: odlišné pravidlá'));
  assert.ok(blocks.summaryBadges.textContent.includes('Návrat č. 2'));
  assert.ok(blocks.stornoBar.textContent.includes('1. podať prvú (storno 10m)'));
  assert.ok(blocks.prefillBar.textContent.includes('Predvyplniť pár'));
  assert.ok(blocks.prefillBar.textContent.includes('1. Fortuna'));
  assert.ok(blocks.prefillBar.textContent.includes('2. MonacoBet'));

  // Ended archive row omits prefillBar
  const endedBlocks = renderArbDetailBlocks(sampleRow({ ended: T - 30 }), { helper, nowSec: T });
  assert.equal(endedBlocks.prefillBar, null);

  helper.stop();
});
