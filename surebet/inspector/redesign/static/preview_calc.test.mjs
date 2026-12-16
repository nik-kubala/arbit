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

import { CALC_BOOKS, DEFAULT_EXECUTION_POLICY, calculator, recalcExecutionPlan } from './preview_calc.js';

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
  const doc = {
    createElement: tag => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: txt => new FakeText(txt),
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
