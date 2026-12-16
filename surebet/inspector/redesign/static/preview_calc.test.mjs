// Node testy: Tab 3 (Kalkulačka) — R16 BigInt prepočet + DOM spätná kompatibilita.
// Spustenie: node --test surebet/inspector/redesign/static/preview_calc.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

// Načítať reálny surebet/inspector/static/execution.js (bez úprav) do globalThis
const here = dirname(fileURLToPath(import.meta.url));
const execSrc = readFileSync(join(here, '../../static/execution.js'), 'utf8');
new Function(execSrc)();
const realCalc = globalThis.SurebetExecution?.calc;
assert.ok(realCalc, 'SurebetExecution.calc musí byť načítaný');

import {
  CALC_BOOKS,
  DEFAULT_EXECUTION_POLICY,
  MAX_STAKE_CENTS,
  MAX_STAKE_EUR,
  calculator,
  recalcExecutionPlan,
  remapStakesToOrigOrder,
} from './preview_calc.js';

// ---------------------------------------------------------------------------
// 1) Čistá BigInt matematika cez recalcExecutionPlan + reálny execution.js
// ---------------------------------------------------------------------------

test('Tipos znížený limit 20 € -> 4 € (kurzy 2.15 & 2.05): celé eurá, BigInt nets, Pokračovať', () => {
  const res = recalcExecutionPlan({
    legs: [
      { bookmaker: 'Tipos', price: 2.15, stornoMinutes: 1, stornoOnline: true },
      { bookmaker: 'FortunaSK', price: 2.05, stornoMinutes: 10, stornoOnline: true },
    ],
    policy: { stake: 25, leg_limit: 15, daily_cap: 0 },
    anchorIndex: 0,
    leg1Mode: 'cap',
    anchorStakeInput: '4',
    livePrices: [2.15, 2.05],
  });

  assert.equal(res.valid, true);
  assert.equal(res.error, null);
  assert.deepEqual(res.stakesCents, [400, 400]);
  assert.equal(res.pairedWholeEuros, 4);
  assert.equal(res.totalCents, 800);
  assert.deepEqual(res.scenarioNetsCents, [60, 20]);
  assert.equal(res.worstNetCents, 20);
  assert.equal(res.roiPct, 2.5);
  assert.equal(res.overCapFixed, false);
  assert.deepEqual(res.pairBlocks, []);
  assert.deepEqual(res.pairWarnings, []);
  assert.equal(res.verdict, 'continue');
  assert.equal(res.verdictTone, 'ok');
  assert.equal(res.verdictLabel, 'Pokračovať');
  assert.match(res.verdictDetail, /Podajte 2\. nohu za 4 €/);
  assert.match(res.verdictDetail, /\+0,20 €/);
});

test('Tipos limit 4 € pri asymetrických kurzoch (2.40 & 1.85): partner 5 € celé eurá', () => {
  const res = recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.4 }, { bookmaker: 'NikeSK', price: 1.85 }],
    policy: DEFAULT_EXECUTION_POLICY,
    leg1Mode: 'cap',
    anchorStakeInput: 4,
    livePrices: ['2,40', '1,85'],
  });
  assert.equal(res.valid, true);
  assert.deepEqual(res.stakesCents, [400, 500]);
  assert.equal(res.pairedWholeEuros, 5);
  assert.equal(res.totalCents, 900);
  assert.deepEqual(res.scenarioNetsCents, [60, 25]);
  assert.equal(res.worstNetCents, 25);
  assert.equal(res.verdict, 'continue');
  assert.equal(res.verdictLabel, 'Pokračovať');
});

test('cap režim nad leg_limit (20 € pri leg_limit 15 €): kotva orezaná na 15 €, nie overCapFixed', () => {
  const res = recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
    policy: { stake: 25, leg_limit: 15, daily_cap: 0 },
    leg1Mode: 'cap',
    anchorStakeInput: '20',
    livePrices: [2.15, 2.05],
  });
  assert.equal(res.valid, true);
  assert.equal(res.stakesCents[0], 1500);
  assert.equal(res.stakesCents[1], 1000);
  assert.equal(res.anchorClamped, true);
  assert.equal(res.overCapFixed, false);
  // 1500 * 1.15 - 1000 = +725; 1000 * 1.05 - 1500 = -450 -> nepodávať
  assert.deepEqual(res.scenarioNetsCents, [725, -450]);
  assert.equal(res.verdict, 'cancel_none');
  assert.equal(res.verdictLabel, 'Nepodávať');
});

test('Prijatý vklad 4.13 € (čiarka aj bodka): 1. noha presne 413 centov, 2. noha celé eurá, Pokračovať', () => {
  for (const inputVal of ['4,13', '4.13', 4.13, '4.139']) {
    const res = recalcExecutionPlan({
      legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
      policy: { stake: 25, leg_limit: 15, daily_cap: 0 },
      anchorIndex: 0,
      leg1Mode: 'accepted',
      anchorStakeInput: inputVal,
      livePrices: [2.15, 2.05],
    });
    assert.equal(res.valid, true);
    assert.deepEqual(res.stakesCents, [413, 400], `vstup ${inputVal}`);
    assert.equal(res.pairedWholeEuros, 4);
    assert.equal(res.totalCents, 813);
    assert.deepEqual(res.scenarioNetsCents, [74, 7]);
    assert.equal(res.worstNetCents, 7);
    assert.equal(res.overCapFixed, false);
    assert.equal(res.verdict, 'continue');
    assert.equal(res.verdictTone, 'ok');
    assert.equal(res.verdictLabel, 'Pokračovať');
    assert.match(res.verdictDetail, /Podajte 2\. nohu za 4 € · min\. zisk \+0,07 €/);
  }
});

test('Pokles live kurzu na 2. nohe po prijatí 4,13 €: BigInt strata -> Stornovať 1. nohu', () => {
  const res = recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
    policy: { stake: 25, leg_limit: 15, daily_cap: 0 },
    anchorIndex: 0,
    leg1Mode: 'accepted',
    anchorStakeInput: '4,13',
    livePrices: [2.15, 1.95],
  });
  assert.equal(res.valid, true);
  assert.deepEqual(res.stakesCents, [413, 500]);
  assert.equal(res.pairedWholeEuros, 5);
  assert.deepEqual(res.scenarioNetsCents, [-26, 62]);
  assert.equal(res.worstNetCents, -26);
  assert.equal(res.overCapFixed, false);
  assert.equal(res.verdict, 'cancel_first');
  assert.equal(res.verdictTone, 'bad');
  assert.equal(res.verdictLabel, 'Stornovať 1. nohu');
  assert.match(res.verdictDetail, /-0,26 €/);
  assert.match(res.verdictDetail, /stornujte 1\. nohu/i);
});

test('Prijatý vklad nad leg_limit (overCapFixed): aj pri ziskových kurzoch -> Stornovať 1. nohu', () => {
  const res = recalcExecutionPlan({
    legs: [{ bookmaker: 'FortunaSK', price: 2.1 }, { bookmaker: 'TipsportSK', price: 3.2 }],
    policy: { stake: 25, leg_limit: 15, daily_cap: 0 },
    anchorIndex: 0,
    leg1Mode: 'accepted',
    anchorStakeInput: '16,50',
    livePrices: [2.1, 3.2],
  });
  assert.equal(res.valid, true);
  assert.equal(res.stakesCents[0], 1650, 'prijatý vklad ostáva nedotknutý');
  assert.equal(res.stakesCents[1], 800, 'partner celé eurá pod celkovým limitom');
  assert.equal(res.pairedWholeEuros, 8);
  assert.equal(res.overCapFixed, true);
  assert.deepEqual(res.scenarioNetsCents, [1015, 110]);
  assert.equal(res.worstNetCents, 110, 'najhorší čistý výsledok je kladný, no limit bol prekročený');
  assert.equal(res.verdict, 'cancel_first');
  assert.equal(res.verdictTone, 'bad');
  assert.equal(res.verdictLabel, 'Stornovať 1. nohu');
  assert.match(res.verdictDetail, /16,50 €/);

  // Prijatý vklad nad celkový limit stake=25 (pre 2. nohu nezostáva miesto)
  const overTotal = recalcExecutionPlan({
    legs: [{ bookmaker: 'FortunaSK', price: 2.2 }, { bookmaker: 'Tipos', price: 2.2 }],
    policy: { stake: 25, leg_limit: 0, daily_cap: 0 },
    leg1Mode: 'accepted',
    anchorStakeInput: '26',
    livePrices: [2.2, 2.2],
  });
  assert.equal(overTotal.valid, true);
  assert.deepEqual(overTotal.stakesCents, [2600, 0]);
  assert.equal(overTotal.pairedWholeEuros, 0);
  assert.equal(overTotal.overCapFixed, true);
  assert.equal(overTotal.verdict, 'cancel_first');
  assert.equal(overTotal.verdictLabel, 'Stornovať 1. nohu');
});

test('Rizikový pár bez online storna (Synottip × Stake): block vs warn + MonacoBetSK podpora', () => {
  const blocked = recalcExecutionPlan({
    legs: [{ bookmaker: 'Synottip', price: 2.15 }, { bookmaker: 'Stake', price: 2.15 }],
    policy: { stake: 25, leg_limit: 15, double_no_storno_action: 'block' },
    leg1Mode: 'cap',
    anchorStakeInput: '4',
    livePrices: [2.15, 2.15],
  });
  assert.equal(blocked.valid, true);
  assert.equal(blocked.pairBlocks.length, 1);
  assert.equal(blocked.pairBlocks[0].field, 'policy_pair_double_no_storno_block');
  assert.equal(blocked.verdict, 'blocked');
  assert.equal(blocked.verdictTone, 'bad');
  assert.equal(blocked.verdictLabel, 'Blokované pravidlom páru');

  const warned = recalcExecutionPlan({
    legs: [{ bookmaker: 'Synottip', price: 2.15 }, { bookmaker: 'Stake', price: 2.15 }],
    policy: { stake: 25, leg_limit: 15, double_no_storno_action: 'warn' },
    leg1Mode: 'cap',
    anchorStakeInput: '4',
    livePrices: [2.15, 2.15],
  });
  assert.equal(warned.valid, true);
  assert.equal(warned.pairBlocks.length, 0);
  assert.equal(warned.pairWarnings.length, 1);
  assert.equal(warned.verdict, 'continue');
  assert.equal(warned.verdictTone, 'warn');
  assert.equal(warned.verdictLabel, 'Pokračovať');

  // MonacoBetSK × FortunaSK bez blokov a varovaní; explicit blocked_pairs funguje
  const monacoOk = recalcExecutionPlan({
    legs: [{ bookmaker: 'MonacoBetSK', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
    policy: DEFAULT_EXECUTION_POLICY,
    leg1Mode: 'cap',
    anchorStakeInput: '4',
    livePrices: [2.15, 2.05],
  });
  assert.equal(monacoOk.verdict, 'continue');
  assert.equal(monacoOk.verdictTone, 'ok');
  assert.equal(monacoOk.pairBlocks.length, 0);
  assert.equal(monacoOk.pairWarnings.length, 0);

  const monacoBlocked = recalcExecutionPlan({
    legs: [{ bookmaker: 'MonacoBetSK', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
    policy: { ...DEFAULT_EXECUTION_POLICY, blocked_pairs: ['FortunaSK × MonacoBetSK'] },
    leg1Mode: 'cap',
    anchorStakeInput: '4',
    livePrices: [2.15, 2.05],
  });
  assert.equal(monacoBlocked.verdict, 'blocked');
  assert.equal(monacoBlocked.verdictLabel, 'Blokované pravidlom páru');
});

test('Presná BigInt aritmetika bez float epsilon a anchorIndex=1', () => {
  // 100 * (2.009999995 - 1) - 100 = 0.9999995 centa -> presný floor je 0, nie +1 -> Nepodávať
  const zeroFloor = recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.009999995 }, { bookmaker: 'FortunaSK', price: 2.009999995 }],
    policy: DEFAULT_EXECUTION_POLICY,
    leg1Mode: 'cap',
    anchorStakeInput: '1',
    livePrices: [2.009999995, 2.009999995],
  });
  assert.equal(zeroFloor.worstNetCents, 0);
  assert.equal(zeroFloor.verdict, 'cancel_none');
  assert.equal(zeroFloor.verdictTone, 'warn');
  assert.equal(zeroFloor.verdictLabel, 'Nepodávať');

  // anchorIndex = 1 (2. noha prijatá 4,13 € @ 2.15, 1. noha @ 2.05)
  const anchor1 = recalcExecutionPlan({
    legs: [{ bookmaker: 'FortunaSK', price: 2.05 }, { bookmaker: 'Tipos', price: 2.15 }],
    policy: DEFAULT_EXECUTION_POLICY,
    anchorIndex: 1,
    leg1Mode: 'accepted',
    anchorStakeInput: '4,13',
    livePrices: [2.05, 2.15],
  });
  assert.deepEqual(anchor1.stakesCents, [400, 413]);
  assert.equal(anchor1.pairedWholeEuros, 4);
  assert.deepEqual(anchor1.scenarioNetsCents, [7, 74]);
  assert.equal(anchor1.worstNetCents, 7);
  assert.equal(anchor1.verdict, 'continue');
});

test('Neplatné vstupy a chýbajúci calcApi zlyhajú čisto bez pádu', () => {
  assert.equal(recalcExecutionPlan({ legs: [] }, realCalc).valid, false);
  assert.equal(recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 1.0 }, { bookmaker: 'FortunaSK', price: 2.1 }],
    anchorStakeInput: '4',
  }, realCalc).valid, false);
  assert.equal(recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.1 }, { bookmaker: 'FortunaSK', price: 2.1 }],
    leg1Mode: 'cap',
    anchorStakeInput: '0,50',
  }, realCalc).valid, false);
  assert.equal(recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.1 }, { bookmaker: 'FortunaSK', price: 2.1 }],
    leg1Mode: 'cap',
    anchorStakeInput: '4',
  }, null).valid, false);
});

// ---------------------------------------------------------------------------
// 2) DOM testy pre calculator(root, row, trackerEnabled, opts)
// ---------------------------------------------------------------------------

function makeMiniDom() {
  class FakeNode {
    constructor() {
      this.children = [];
      this.parentNode = null;
    }
    get firstChild() { return this.children[0] || null; }
    get childElementCount() { return this.children.filter(c => c instanceof FakeElement).length; }
    append(...nodes) {
      for (const n of nodes) {
        if (n == null) continue;
        const node = n instanceof FakeNode ? n : new FakeText(String(n));
        node.parentNode = this;
        this.children.push(node);
      }
    }
    appendChild(n) { this.append(n); return n; }
    removeChild(n) {
      const i = this.children.indexOf(n);
      if (i >= 0) { this.children.splice(i, 1); n.parentNode = null; }
      return n;
    }
    remove() {
      if (this.parentNode) this.parentNode.removeChild(this);
    }
    get textContent() { return this.children.map(c => c.textContent).join(''); }
    set textContent(v) { this.children = v === '' || v == null ? [] : [new FakeText(String(v))]; }
  }
  class FakeText extends FakeNode {
    constructor(text) { super(); this._text = text; }
    get textContent() { return this._text; }
    set textContent(v) { this._text = String(v); }
  }
  class FakeElement extends FakeNode {
    constructor(tag) {
      super();
      this.tagName = tag.toUpperCase();
      this.attrs = new Map();
      this.style = { setProperty() {} };
      this.dataset = {};
      this.listeners = new Map();
      this._value = '';
      this.checked = false;
      this.disabled = false;
      this.hidden = false;
      this.placeholder = '';
      this.step = '';
    }
    get className() { return this.attrs.get('class') || ''; }
    set className(v) { this.attrs.set('class', String(v || '')); }
    get classList() {
      const el = this;
      const list = () => new Set(el.className.split(/\s+/).filter(Boolean));
      const write = s => { el.className = [...s].join(' '); };
      return {
        contains: c => list().has(c),
        add: c => { const s = list(); s.add(c); write(s); },
        remove: c => { const s = list(); s.delete(c); write(s); },
        toggle: (c, force) => {
          const s = list();
          const on = force !== undefined ? Boolean(force) : !s.has(c);
          if (on) s.add(c); else s.delete(c);
          write(s);
          return on;
        },
      };
    }
    get value() { return this._value; }
    set value(v) { this._value = v == null ? '' : String(v); }
    get valueAsNumber() {
      const s = this._value.trim().replace(',', '.');
      return s === '' ? NaN : Number(s);
    }
    get validity() {
      if (this.attrs.get('type') === 'number') {
        const n = this.valueAsNumber;
        const min = this.attrs.has('min') ? Number(this.attrs.get('min')) : -Infinity;
        const max = this.attrs.has('max') ? Number(this.attrs.get('max')) : Infinity;
        return { valid: Number.isFinite(n) && n >= min && n <= max };
      }
      return { valid: true };
    }
    setAttribute(k, v) {
      const val = String(v);
      this.attrs.set(k, val);
      if (k === 'value') this._value = val;
      if (k === 'checked') this.checked = true;
      if (k === 'disabled') this.disabled = true;
      if (k === 'placeholder') this.placeholder = val;
    }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
    removeAttribute(k) { this.attrs.delete(k); }
    addEventListener(ev, fn) {
      if (!this.listeners.has(ev)) this.listeners.set(ev, []);
      this.listeners.get(ev).push(fn);
    }
    dispatch(ev) {
      const prop = this['on' + ev];
      if (typeof prop === 'function') prop({ target: this, currentTarget: this });
      for (const fn of this.listeners.get(ev) || []) fn({ target: this, currentTarget: this });
    }
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.children) if (c instanceof FakeElement) c.findAll(pred, out);
      return out;
    }
    find(pred) { return this.findAll(pred)[0] || null; }
  }
  const body = new FakeElement('body');
  const doc = {
    body,
    createElement: tag => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: txt => new FakeText(txt),
    getElementById: id => body.find(el => el.getAttribute('id') === id),
  };
  return { Node: FakeNode, document: doc };
}

function withMiniDom(fn) {
  const prevNode = globalThis.Node;
  const prevDoc = globalThis.document;
  const dom = makeMiniDom();
  globalThis.Node = dom.Node;
  globalThis.document = dom.document;
  try {
    return fn(dom.document);
  } finally {
    globalThis.Node = prevNode;
    globalThis.document = prevDoc;
  }
}

async function withMiniDomAsync(fn) {
  const prevNode = globalThis.Node;
  const prevDoc = globalThis.document;
  const dom = makeMiniDom();
  globalThis.Node = dom.Node;
  globalThis.document = dom.document;
  try {
    return await fn(dom.document);
  } finally {
    globalThis.Node = prevNode;
    globalThis.document = prevDoc;
  }
}

test('calculator() standalone (1 arg): zachováva klasický režim, prepína do Limit / zmena kurzu a počíta live', () => {
  withMiniDom(doc => {
    const root = doc.createElement('section');
    calculator(root);

    // .segments mode switcher existuje s oboma kartami
    const tabs = root.find(el => el.classList.contains('p-calc-tabs'));
    assert.ok(tabs && tabs.classList.contains('segments'));
    const tabOpt = tabs.find(el => el.dataset.mode === 'optimizer');
    const tabRec = tabs.find(el => el.dataset.mode === 'recalc');
    assert.equal(tabOpt.textContent, 'Rozdelenie vkladu');
    assert.equal(tabRec.textContent, 'Limit / zmena kurzu');
    assert.equal(tabOpt.getAttribute('aria-current'), 'true');
    assert.equal(tabRec.getAttribute('aria-current'), null);

    const optPane = root.find(el => el.classList.contains('p-calc-optimizer'));
    const recPane = root.find(el => el.classList.contains('p-calc-recalc'));
    assert.equal(optPane.hidden, false);
    assert.equal(recPane.hidden, true);

    // V standalone režime nikdy nie je tlačidlo BetTrackera
    assert.equal(root.find(el => el.tagName === 'BUTTON' && el.textContent.includes('BetTrackera')), null);

    // Klasický optimalizátor spočítal výsledok pre predvolený rozpočet 100 €
    const classicResult = optPane.find(el => el.classList.contains('result'));
    assert.match(classicResult.textContent, /Min\. zisk/);

    // Prepnutie na "Limit / zmena kurzu"
    tabRec.dispatch('click');
    assert.equal(optPane.hidden, true);
    assert.equal(recPane.hidden, false);
    assert.equal(tabRec.getAttribute('aria-current'), 'true');

    // Všetkých 7 stávkoviek vrátane MonacoBetSK v selektore
    const book0 = recPane.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 1. nohy');
    const bookIds = book0.findAll(el => el.tagName === 'OPTION').map(o => o.value);
    assert.equal(bookIds.length, 7);
    assert.ok(bookIds.includes('MonacoBetSK'));
    assert.deepEqual(bookIds, CALC_BOOKS.map(b => b.id));

    // Standalone rýchle príklady prítomné + kliknutie na "Prijaté 4,13 €"
    const chipAccepted = recPane.find(el => el.dataset.example === 'accepted-exact');
    assert.ok(chipAccepted);
    chipAccepted.dispatch('click');

    let verdictEl = recPane.find(el => el.classList.contains('p-calc-verdict'));
    assert.equal(verdictEl.dataset.verdict, 'continue');
    assert.ok(verdictEl.classList.contains('p-tone-ok'));
    assert.match(verdictEl.textContent, /Pokračovať/);
    assert.match(verdictEl.textContent, /2\. noha: 4 €/);
    assert.match(verdictEl.textContent, /\+0,07 €/);

    // Pokles kurzu na 2. nohe na 1,95 -> okamžite "Stornovať 1. nohu" (.p-tone-bad)
    const price1 = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 2. nohy');
    price1.value = '1,95';
    price1.dispatch('input');
    verdictEl = recPane.find(el => el.classList.contains('p-calc-verdict'));
    assert.equal(verdictEl.dataset.verdict, 'cancel_first');
    assert.ok(verdictEl.classList.contains('p-tone-bad'));
    assert.match(verdictEl.textContent, /Stornovať 1\. nohu/);
    assert.match(verdictEl.textContent, /-0,26 €/);

    // Standalone editačné polia limitov (Celkom max / Noha max)
    const legCapInput = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Maximálny vklad na nohu (€)');
    assert.ok(legCapInput);
    legCapInput.value = '3';
    legCapInput.dispatch('input');
    verdictEl = recPane.find(el => el.classList.contains('p-calc-verdict'));
    assert.equal(verdictEl.dataset.verdict, 'cancel_first');
    assert.match(verdictEl.textContent, /prekračuje nastavený limit/);
  });
});

test('calculator() inline 2-leg vs 3-leg row + opts.initialMode', () => {
  withMiniDom(doc => {
    const row2 = {
      deadline: Date.now() / 1000 + 300,
      payout_basis: 'market_outcomes',
      scannerRow: { key: 'k1', first_seen: 1, market: 'h2h', start: 2, legs: [] },
      legs: [
        { bookmaker: 'MonacoBetSK', outcome: 'home', selection_name: 'Domáci', price: 2.15, stake: 10 },
        { bookmaker: 'FortunaSK', outcome: 'away', selection_name: 'Hostia', price: 2.05, stake: 10 },
      ],
    };
    const root2 = doc.createElement('div');
    calculator(root2, row2, true, { policy: { stake: 25, leg_limit: 15 }, initialMode: 'recalc' });

    const calcWrap = root2.find(el => el.classList.contains('calc'));
    assert.ok(calcWrap.classList.contains('p-calc-inline'));
    const optPane = root2.find(el => el.classList.contains('p-calc-optimizer'));
    const recPane = root2.find(el => el.classList.contains('p-calc-recalc'));
    assert.equal(optPane.hidden, true);
    assert.equal(recPane.hidden, false);

    // Inline 2-leg má BetTracker tlačidlo v klasickom režime, nie v prepočte, a nemá standalone čipy
    assert.ok(optPane.find(el => el.tagName === 'BUTTON' && el.textContent.includes('BetTrackera')));
    assert.equal(recPane.find(el => el.tagName === 'BUTTON' && el.textContent.includes('BetTrackera')), null);
    assert.equal(recPane.find(el => el.classList.contains('p-calc-chips')), null);

    // Predvyplnené stávkovky vrátane MonacoBetSK a kompaktný riadok limitov
    const book0 = recPane.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 1. nohy');
    assert.equal(book0.value, 'MonacoBetSK');
    const policyStrip = recPane.find(el => el.classList.contains('p-calc-policy'));
    assert.match(policyStrip.textContent, /Celkom max 25 € · Noha max 15 €/);

    // 3-leg live riadok nezobrazí 2-nohý prepočet
    const row3 = {
      ...row2,
      legs: [
        ...row2.legs,
        { bookmaker: 'Tipos', outcome: 'draw', selection_name: 'Remíza', price: 3.4, stake: 6 },
      ],
    };
    const root3 = doc.createElement('div');
    calculator(root3, row3, true);
    assert.equal(root3.find(el => el.classList.contains('p-calc-tabs')), null);
    assert.equal(root3.find(el => el.classList.contains('p-calc-recalc')), null);
    assert.ok(root3.find(el => el.classList.contains('p-calc-optimizer')));

    // Fail-closed: 2-leg riadok bez overenej payout_basis ('market_outcomes') NIKDY nezobrazí klasický optimizer ani prepínač
    const rowUnsupported = {
      deadline: Date.now() / 1000 + 300,
      payout_basis: null,
      legs: [
        { bookmaker: 'MonacoBetSK', outcome: 'home', selection_name: 'Domáci', price: 2.15, stake: null },
        { bookmaker: 'FortunaSK', outcome: 'away', selection_name: 'Hostia', price: 2.05, stake: null },
      ],
    };
    const rootUnsup = doc.createElement('div');
    calculator(rootUnsup, rowUnsupported, false, { policy: { stake: 25, leg_limit: 15 }, initialMode: 'recalc' });
    assert.equal(rootUnsup.find(el => el.classList.contains('p-calc-tabs')), null);
    assert.equal(rootUnsup.find(el => el.classList.contains('p-calc-optimizer')), null);
    assert.ok(rootUnsup.find(el => el.classList.contains('p-calc-recalc')));

    // Podporovaný riadok bez predpočítaných vkladov (stake: null) použije policy.stake a hneď dopočíta vklady (nie 0 €)
    const rowUnallocated = {
      deadline: Date.now() / 1000 + 300,
      payout_basis: 'market_outcomes',
      legs: [
        { bookmaker: 'Tipos', outcome: 'home', selection_name: 'Domáci', price: 2.15, stake: null },
        { bookmaker: 'FortunaSK', outcome: 'away', selection_name: 'Hostia', price: 2.05, stake: null },
      ],
    };
    const rootUnalloc = doc.createElement('div');
    calculator(rootUnalloc, rowUnallocated, false, { policy: { stake: 40, leg_limit: 25 } });
    const unallocOpt = rootUnalloc.find(el => el.classList.contains('p-calc-optimizer'));
    const budgetInput = unallocOpt.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Celkový vklad v eurách');
    assert.equal(budgetInput.value, '40');
    assert.match(unallocOpt.find(el => el.classList.contains('result')).textContent, /Min\. zisk/);
  });
});

// ---------------------------------------------------------------------------
// 3) P1-9: Extrémne vklady, kurzy, limity a vedecký zápis (0 výnimiek, 0 Infinity/NaN)
// ---------------------------------------------------------------------------

function assertNoInfinityOrNaN(obj, label) {
  const fields = [obj?.error, obj?.verdictLabel, obj?.verdictDetail];
  for (const s of fields) {
    if (typeof s === 'string') {
      assert.doesNotMatch(s, /Infinity|NaN/, `${label}: text nesmie obsahovať Infinity/NaN (${s})`);
    }
  }
  const serialized = JSON.stringify(obj);
  assert.doesNotMatch(serialized, /Infinity|NaN/, `${label}: JSON nesmie obsahovať Infinity/NaN`);
}

test('P1-9: recalcExecutionPlan odmieta extrémne vklady, vedecký zápis, Infinity/NaN bez výnimky', () => {
  assert.equal(MAX_STAKE_EUR, 1_000_000);
  assert.equal(MAX_STAKE_CENTS, 100_000_000);

  const extremeStakes = [
    '1e309',
    '1e500000000',
    '1E5',
    '1000000.01',
    '1000000,01',
    1000000.01,
    '99999999999999999999',
    'Infinity',
    '-Infinity',
    'NaN',
    Infinity,
    -Infinity,
    NaN,
    1e25,
    -5,
  ];

  let parseCentsCalls = 0;
  const spyCalc = {
    ...realCalc,
    parseCents(v) {
      parseCentsCalls += 1;
      return realCalc.parseCents(v);
    },
  };

  for (const leg1Mode of ['cap', 'accepted']) {
    for (const badStake of extremeStakes) {
      parseCentsCalls = 0;
      const res = recalcExecutionPlan({
        legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
        policy: { stake: 0, leg_limit: 0, daily_cap: 0 },
        anchorIndex: 0,
        leg1Mode,
        anchorStakeInput: badStake,
        livePrices: [2.15, 2.05],
      }, spyCalc);
      assert.equal(res.valid, false, `mode=${leg1Mode}, stake=${String(badStake)} musí byť neplatný`);
      assert.ok(typeof res.error === 'string' && res.error.length > 0, `mode=${leg1Mode}, stake=${String(badStake)} musí mať chybu`);
      assert.equal(parseCentsCalls, 0, `calcApi.parseCents nesmie byť zavolané pre ${String(badStake)}`);
      assertNoInfinityOrNaN(res, `stake=${String(badStake)}`);
    }
  }

  // Horná hranica 1 000 000 € musí prejsť presne a bezpečne (žiadne Infinity/NaN)
  const maxOk = recalcExecutionPlan({
    legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
    policy: { stake: 0, leg_limit: 0, daily_cap: 0 },
    leg1Mode: 'accepted',
    anchorStakeInput: '1000000,00',
    livePrices: [2.15, 2.05],
  }, realCalc);
  assert.equal(maxOk.valid, true);
  assert.equal(maxOk.stakesCents[0], MAX_STAKE_CENTS);
  assert.ok(Number.isSafeInteger(maxOk.totalCents));
  assert.ok(Number.isSafeInteger(maxOk.worstNetCents));
  assertNoInfinityOrNaN(maxOk, 'max boundary 1000000');

  // Extrémne kurzy (livePrices aj legs[].price)
  const extremePrices = ['1e309', '1e500000000', '100000.01', 100000.01, '99999999999999999999', 'Infinity', Infinity, NaN];
  for (const badPrice of extremePrices) {
    const resLive = recalcExecutionPlan({
      legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
      policy: DEFAULT_EXECUTION_POLICY,
      leg1Mode: 'cap',
      anchorStakeInput: '4',
      livePrices: [badPrice, 2.05],
    }, realCalc);
    assert.equal(resLive.valid, false, `livePrice=${String(badPrice)} musí byť neplatný`);
    assertNoInfinityOrNaN(resLive, `livePrice=${String(badPrice)}`);

    const resLeg = recalcExecutionPlan({
      legs: [{ bookmaker: 'Tipos', price: badPrice }, { bookmaker: 'FortunaSK', price: 2.05 }],
      policy: DEFAULT_EXECUTION_POLICY,
      leg1Mode: 'cap',
      anchorStakeInput: '4',
    }, realCalc);
    assert.equal(resLeg.valid, false, `legPrice=${String(badPrice)} musí byť neplatný`);
    assertNoInfinityOrNaN(resLeg, `legPrice=${String(badPrice)}`);
  }

  // Extrémne limity policy (stake, leg_limit, daily_cap)
  for (const capField of ['stake', 'leg_limit', 'daily_cap']) {
    for (const badCap of ['1e309', '1e500000000', '1000000.01', '99999999999999999999', Infinity, NaN, -10]) {
      const resCap = recalcExecutionPlan({
        legs: [{ bookmaker: 'Tipos', price: 2.15 }, { bookmaker: 'FortunaSK', price: 2.05 }],
        policy: { stake: 25, leg_limit: 15, daily_cap: 0, [capField]: badCap },
        leg1Mode: 'cap',
        anchorStakeInput: '4',
        livePrices: [2.15, 2.05],
      }, realCalc);
      assert.equal(resCap.valid, false, `policy.${capField}=${String(badCap)} musí byť neplatný`);
      assertNoInfinityOrNaN(resCap, `policy.${capField}=${String(badCap)}`);
    }
  }
});

test('P1-9 DOM: živé oninput s "1e309", "1e500000000", "99999999999999999999" zobrazí chybu bez pádu a Infinity/NaN', () => {
  withMiniDom(doc => {
    const root = doc.createElement('section');
    calculator(root);

    const tabRec = root.find(el => el.dataset.mode === 'recalc');
    const optPane = root.find(el => el.classList.contains('p-calc-optimizer'));
    const recPane = root.find(el => el.classList.contains('p-calc-recalc'));
    tabRec.dispatch('click');

    const modeAcc = recPane.find(el => el.dataset.legMode === 'accepted');
    const modeCap = recPane.find(el => el.dataset.legMode === 'cap');
    const price0 = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 1. nohy');
    const price1 = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 2. nohy');
    const totalCapInput = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Celkový maximálny vklad (€)');
    const legCapInput = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Maximálny vklad na nohu (€)');
    const partnerVal = recPane.find(el => el.classList.contains('p-calc-paired-val'));

    const findStake0 = () => recPane.find(
      el => el.tagName === 'INPUT' && /1\. nohy \(€\)/.test(el.getAttribute('aria-label') || ''),
    );

    const extremeInputs = ['1e309', '1e500000000', '99999999999999999999', '1000000.01', 'Infinity'];

    // Recalc stake0 v oboch režimoch (cap aj accepted)
    for (const btnMode of [modeCap, modeAcc]) {
      btnMode.dispatch('click');
      const stake0 = findStake0();
      for (const bad of extremeInputs) {
        assert.doesNotThrow(() => {
          stake0.value = bad;
          stake0.dispatch('input');
        });
        const verdictEl = recPane.find(el => el.classList.contains('p-calc-verdict'));
        assert.equal(verdictEl.dataset.verdict, 'invalid', `stake0=${bad} musí vrátiť invalid`);
        assert.equal(partnerVal.textContent, '–');
        assert.doesNotMatch(recPane.textContent, /Infinity|NaN/, `DOM nesmie obsahovať Infinity/NaN pre ${bad}`);
      }
      // Obnoviť platný vklad
      stake0.value = '4';
      stake0.dispatch('input');
    }

    // Recalc extrémne kurzy
    for (const bad of ['1e309', '1e500000000', '99999999999999999999']) {
      assert.doesNotThrow(() => {
        price0.value = bad;
        price0.dispatch('input');
      });
      assert.equal(recPane.find(el => el.classList.contains('p-calc-verdict')).dataset.verdict, 'invalid');
      assert.doesNotMatch(recPane.textContent, /Infinity|NaN/);
    }
    price0.value = '2,15';
    price0.dispatch('input');
    price1.value = '1e309';
    price1.dispatch('input');
    assert.equal(recPane.find(el => el.classList.contains('p-calc-verdict')).dataset.verdict, 'invalid');
    assert.doesNotMatch(recPane.textContent, /Infinity|NaN/);
    price1.value = '2,05';
    price1.dispatch('input');

    // Recalc extrémne limity (Celkom max / Noha max)
    for (const capEl of [totalCapInput, legCapInput]) {
      for (const bad of ['1e309', '1e500000000', '99999999999999999999', '1000000.01']) {
        assert.doesNotThrow(() => {
          capEl.value = bad;
          capEl.dispatch('input');
        });
        assert.equal(recPane.find(el => el.classList.contains('p-calc-verdict')).dataset.verdict, 'invalid');
        assert.doesNotMatch(recPane.textContent, /Infinity|NaN/);
      }
    }
    totalCapInput.value = '25';
    legCapInput.value = '15';
    legCapInput.dispatch('input');
    assert.equal(recPane.find(el => el.classList.contains('p-calc-verdict')).dataset.verdict, 'continue');

    // Klasický optimizer: extrémny rozpočet a vklad
    const budget = optPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Celkový vklad v eurách');
    const stake1 = optPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Vklad 1');
    const odds1 = optPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 1');
    for (const bad of ['1e309', '1e500000000', '99999999999999999999', '1000000.01']) {
      assert.doesNotThrow(() => {
        budget.value = bad;
        budget.dispatch('input');
      });
      assert.doesNotMatch(optPane.textContent, /Infinity|NaN/);
      assert.match(optPane.find(el => el.classList.contains('result')).textContent, /1 000 000 €/);
    }
    budget.value = '100';
    budget.dispatch('input');
    for (const bad of ['1e309', '1e500000000', '1000000.01']) {
      assert.doesNotThrow(() => {
        stake1.value = bad;
        stake1.dispatch('input');
      });
      assert.doesNotMatch(optPane.textContent, /Infinity|NaN/);
    }
    odds1.value = '1e309';
    odds1.dispatch('input');
    assert.doesNotMatch(optPane.textContent, /Infinity|NaN/);
  });
});

// ---------------------------------------------------------------------------
// 4) P1-7: Zosúladenie poradia nôh inline kalkulačky so Storno poradím + origIndices
// ---------------------------------------------------------------------------

test('P1-7: inline 2-leg kalkulačka v Storno poradí [Fortuna, MonacoBet] zosúladí obe záložky aj origIndices', async () => {
  // Jednotkový test remapStakesToOrigOrder
  assert.deepEqual(remapStakesToOrigOrder([1280, 1220], [1, 0]), [1220, 1280]);
  assert.deepEqual(remapStakesToOrigOrder([100, 200, 300], [2, 0, 1]), [200, 300, 100]);
  assert.deepEqual(remapStakesToOrigOrder([1280, 1220], null), [1280, 1220]);

  await withMiniDomAsync(async doc => {
    const monacoLeg = {
      bookmaker: 'MonacoBetSK',
      outcome: 'home',
      selection_name: 'HC Košice',
      price: 2.05,
      stake: 12.2,
    };
    const fortunaLeg = {
      bookmaker: 'FortunaSK',
      outcome: 'away',
      selection_name: 'HC Slovan Bratislava',
      price: 2.15,
      stake: 12.8,
    };
    const scannerRow = {
      key: 'arb:mb-fortuna',
      first_seen: 1700000000,
      market: 'h2h',
      start: 1700003600,
      legs: [monacoLeg, fortunaLeg], // pôvodné poradie zo scannera: [0]=MonacoBet, [1]=Fortuna
    };

    // Scenár A: preview.js odovzdá storno-zoradený pohľad riadku [Fortuna, MonacoBet] + origIndices: [1, 0]
    const stornoRow = {
      deadline: Date.now() / 1000 + 600,
      payout_basis: 'market_outcomes',
      scannerRow,
      legs: [fortunaLeg, monacoLeg],
    };
    const rootA = doc.createElement('div');
    calculator(rootA, stornoRow, true, {
      policy: { stake: 25, leg_limit: 15 },
      origIndices: [1, 0],
      initialMode: 'optimizer',
    });

    // 1) Klasický optimizer: 1. riadok = Fortuna (HC Slovan Bratislava, 12.8 €), 2. riadok = MonacoBet (HC Košice, 12.2 €)
    const optPane = rootA.find(el => el.classList.contains('p-calc-optimizer'));
    const calcRows = optPane.findAll(el => el.classList.contains('calc-row') && !el.classList.contains('muted'));
    assert.equal(calcRows.length, 2);
    assert.equal(calcRows[0].dataset.bookmaker, 'FortunaSK');
    assert.equal(calcRows[0].dataset.legIndex, '0');
    assert.equal(calcRows[0].dataset.origLegIndex, '1');
    assert.match(calcRows[0].textContent, /HC Slovan Bratislava/);
    assert.equal(calcRows[0].find(el => el.tagName === 'INPUT').value, '12.8');

    assert.equal(calcRows[1].dataset.bookmaker, 'MonacoBetSK');
    assert.equal(calcRows[1].dataset.legIndex, '1');
    assert.equal(calcRows[1].dataset.origLegIndex, '0');
    assert.match(calcRows[1].textContent, /HC Košice/);
    assert.equal(calcRows[1].find(el => el.tagName === 'INPUT').value, '12.2');

    // 2) "Limit / zmena kurzu" (recalcPane): 1. noha = Fortuna (storno 10 min), 2. noha = MonacoBet
    const recPane = rootA.find(el => el.classList.contains('p-calc-recalc'));
    const book0 = recPane.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 1. nohy');
    const book1 = recPane.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 2. nohy');
    const price0 = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 1. nohy');
    const price1 = recPane.find(el => el.tagName === 'INPUT' && el.getAttribute('aria-label') === 'Kurz 2. nohy');
    const stake0 = recPane.find(el => el.tagName === 'INPUT' && /1\. nohy \(€\)/.test(el.getAttribute('aria-label') || ''));
    const legAnchor = recPane.find(el => el.classList.contains('p-calc-leg-anchor'));
    const legPartner = recPane.find(el => el.classList.contains('p-calc-leg-partner'));

    assert.equal(book0.value, 'FortunaSK');
    assert.equal(price0.value, '2,15');
    assert.equal(stake0.value, '12');
    assert.match(legAnchor.textContent, /HC Slovan Bratislava/);
    assert.match(legAnchor.textContent, /Fortuna: online storno 10 min/);

    assert.equal(book1.value, 'MonacoBetSK');
    assert.equal(price1.value, '2,05');
    assert.match(legPartner.textContent, /HC Košice/);
    assert.match(legPartner.textContent, /MonacoBet: online storno/);

    const scenarios = recPane.find(el => el.classList.contains('p-calc-scenarios'));
    assert.match(scenarios.textContent, /1\. noha \(Fortuna\).*2\. noha \(MonacoBet\)/);

    // 3) Overiť mapovanie origIndices pri odoslaní record() na /api/app/bets
    const saveBtn = optPane.find(el => el.tagName === 'BUTTON' && el.textContent.includes('BetTrackera'));
    assert.ok(saveBtn && !saveBtn.disabled);

    const posted = [];
    const prevFetch = globalThis.fetch;
    const prevLocation = globalThis.location;
    const prevSetTimeout = globalThis.setTimeout;
    globalThis.location = { hash: '' };
    globalThis.setTimeout = (fn, _ms) => { fn(); return 0; };
    globalThis.fetch = async (url, init) => {
      const body = JSON.parse(init.body);
      posted.push({ url, body });
      return {
        ok: true,
        status: 200,
        json: async () => ({ bet: { client_request_id: body.client_request_id }, balances: {} }),
      };
    };
    try {
      saveBtn.dispatch('click');
      await new Promise(resolve => queueMicrotask(resolve));
      await new Promise(resolve => queueMicrotask(resolve));
    } finally {
      globalThis.fetch = prevFetch;
      globalThis.location = prevLocation;
      globalThis.setTimeout = prevSetTimeout;
    }

    assert.equal(posted.length, 1);
    assert.equal(posted[0].url, '/api/app/bets');
    // Pôvodné scannerRow.legs = [MonacoBet (12.2 € @ 2.05 = 25.01 €), Fortuna (12.8 € @ 2.15 = 27.52 €)]
    assert.deepEqual(posted[0].body.stakes_eur, [12.2, 12.8]);
    assert.deepEqual(posted[0].body.calc.payouts_eur, [25.01, 27.52]);

    // Scenár B: pôvodný neusporiadaný row + opts.orderedLegs z orderLegsForStorno(row)
    const rawRow = {
      deadline: Date.now() / 1000 + 600,
      payout_basis: 'market_outcomes',
      scannerRow,
      legs: [monacoLeg, fortunaLeg],
    };
    const rootB = doc.createElement('div');
    calculator(rootB, rawRow, false, {
      policy: { stake: 25, leg_limit: 15 },
      orderedLegs: [
        { order: 1, legIndex: 1, leg: fortunaLeg },
        { order: 2, legIndex: 0, leg: monacoLeg },
      ],
      initialMode: 'recalc',
    });

    const optRowsB = rootB.find(el => el.classList.contains('p-calc-optimizer'))
      .findAll(el => el.classList.contains('calc-row') && !el.classList.contains('muted'));
    assert.equal(optRowsB[0].dataset.bookmaker, 'FortunaSK');
    assert.equal(optRowsB[0].dataset.origLegIndex, '1');
    assert.equal(optRowsB[1].dataset.bookmaker, 'MonacoBetSK');
    assert.equal(optRowsB[1].dataset.origLegIndex, '0');

    const recPaneB = rootB.find(el => el.classList.contains('p-calc-recalc'));
    assert.equal(recPaneB.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 1. nohy').value, 'FortunaSK');
    assert.equal(recPaneB.find(el => el.tagName === 'SELECT' && el.getAttribute('aria-label') === 'Stávkovka 2. nohy').value, 'MonacoBetSK');
  });
});
