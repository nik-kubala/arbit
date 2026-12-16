// Node testy: čistá matematika executions.js (bez DOM).
// Spustenie: node --test execution.node-test.mjs  (z tohto adresára)
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'execution.js'), 'utf8');
new Function(src)();
const {calc} = globalThis.SurebetExecution;
const POLICY = {leg_limit: 15, daily_limit: 4, daily_cap: 0, start: '08:00', end: '22:00', spacing: 0, two_only: true, stake: 25};
const cap = calc.capsWhole(POLICY);
const floor = x => Math.floor(x + 1e-6);

test('parseCents: floor na centy, čiarka aj bodka', () => {
  assert.equal(calc.parseCents('4,13'), 413);
  assert.equal(calc.parseCents('4.139'), 413, 'nie 414');
  assert.equal(calc.parseCents('4,999'), 499);
  assert.equal(calc.parseCents('abc'), null);
  assert.equal(calc.parseCents(''), null);
  assert.equal(calc.wholeEuros(413), 4);
  assert.equal(calc.wholeEuros(1500), 15);
});

test('capsWhole: limity v celých eurách (floor), 0 = vypnutý, celkom min(stake,daily_cap)', () => {
  assert.deepEqual(cap, {legCapEuros: 15, totalCapCents: 2500, totalCapEuros: 25});
  assert.equal(calc.capsWhole({...POLICY, leg_limit: 4.13}).legCapEuros, 4);
  assert.equal(calc.capsWhole({...POLICY, stake: 4.99}).totalCapEuros, 4);
  assert.equal(calc.capsWhole({...POLICY, daily_cap: 20}).totalCapCents, 2000);
  assert.deepEqual(calc.capsWhole({}), {legCapEuros: Infinity, totalCapCents: Infinity, totalCapEuros: Infinity});
});

test('bestCounterpart: floor/ceil kandidáti, víťaz maximalizuje worst net', () => {
  const b = calc.bestCounterpart(413, 2.0, 1.9, cap);
  const exact = 4.13 * 2.0 / 1.9;
  const cands = [Math.floor(exact), Math.ceil(exact), 1, 20]; // 20 = min(15, floor((2500-413)/100)=20)
  const expected = cands.map(e => ({e, w: Math.min(floor(413 * 1 - e * 100), floor(e * 100 * 0.9 - 413))}))
    .sort((a, b2) => b2.w - a.w)[0].e;
  assert.equal(b.stakeEuros, expected);
  // presná rovnováha 4,34 -> ceil 5 má lepší worst (min(413-500, 450-413)=-87) než floor 4 (min(13, -53)=-53)? floor vyhráva
  assert.equal(b.stakeEuros, 4);
  assert.equal(b.worstNetCents, Math.min(13, -53));
});

test('bestCounterpart: stropy a nemožnosť', () => {
  assert.equal(calc.bestCounterpart(1000, 3.0, 1.5, cap).stakeEuros, 15, 'presne 20 nad legCapom 15 -> 15');
  assert.equal(calc.bestCounterpart(2400, 2.0, 2.0, cap).stakeEuros, 1, 'zostáva 1 € pod totalCapom');
  assert.deepEqual(calc.bestCounterpart(0, 2.0, 2.0, cap), {stakeEuros: 0, worstNetCents: null});
  assert.equal(calc.bestCounterpart(1000, 1.0, 2.0, cap).stakeEuros, 0);
});

test('fitFixed: prijatých 4,13 zostáva 4,13 aj nad limitom; partner celé euro', () => {
  const capSmall = calc.capsWhole({...POLICY, leg_limit: 2, stake: 3});
  const s = calc.fitFixed(0, 413, [2.0, 1.9], capSmall);
  assert.equal(s[0], 413, 'fixná suma nedotknutá');
  assert.ok(s[1] % 100 === 0 && s[1] / 100 <= 2, 'partner celé euro v leg limite');
  // bez miesta pod totalCapom partner 0 — fixná stále 413
  const s2 = calc.fitFixed(0, 413, [2.0, 1.9], calc.capsWhole({...POLICY, stake: 4}));
  assert.equal(s2[0], 413);
  assert.equal(s2[1], 0);
});

test('fitSuggested: obe celé eurá, anchor ≤ floor stropov, partner optimalizovaný', () => {
  const s = calc.fitSuggested(0, 15, [2.0, 2.0], cap);
  assert.deepEqual(s, [1500, 1000]);
  assert.ok(s.every(v => v % 100 === 0));
});

test('fitSuggested: editovateľný CAP 4.13 sa stane 4 €', () => {
  const cap413 = calc.capsWhole({...POLICY, leg_limit: 4.13, stake: 25});
  assert.equal(cap413.legCapEuros, 4);
  const s = calc.fitSuggested(0, calc.clampWhole(413, cap), [2.0, 2.0], cap413);
  assert.ok(s[0] <= 400 && s[1] <= 400);
});

test('worstNetCents: konzervatívny, floornutý na centy', () => {
  assert.equal(calc.worstNetCents(1000, 2.0, 1000, 2.0), 0);
  assert.equal(calc.worstNetCents(413, 2.0, 400, 1.9), Math.min(floor(413 - 400), floor(360 - 413)));
  assert.equal(calc.worstNetCents(1000, 1.0, 1000, 2.0), null);
});

test('parsePrice: čiarka, neplatné hodnoty', () => {
  assert.equal(calc.parsePrice('2,10'), 2.1);
  assert.equal(calc.parsePrice('2.10'), 2.1);
  assert.equal(calc.parsePrice('1,00'), null);
  assert.equal(calc.parsePrice('abc'), null);
  assert.equal(calc.parsePrice(''), null);
});

test('fitSuggested: anchor sa zníži, ak by inak partner nedal kladný worst; nikdy nad a', () => {
  const s = calc.fitSuggested(0, 15, [1.9, 2.1], cap);
  assert.ok(s[0] <= 1500 && s[1] <= 1500);
  assert.ok(s.every(v => v % 100 === 0));
});

test('exact BigInt floor: žiadny falošný zisk ani suboptimálny minimax cez 1e-6 epsilon', () => {
  // 100 * (2.009999995 - 1) - 100 = 0.9999995 centa -> presný floor je 0, nie +1
  assert.equal(calc.worstNetCents(100, 2.009999995, 100, 2.009999995), 0);
  // 100 * (1.999999995 - 1) - 100 = -0.0000005 centa -> presný floor je -1, nie 0
  assert.equal(calc.worstNetCents(100, 1.999999995, 100, 2.0), -1);
  // Pri 1 € @ 3.01 a partnerovi @ 2.009999995: e=1 má presný worst 0, jediný ziskový je e=2 (+1 cent)
  const best = calc.bestCounterpart(100, 3.01, 2.009999995, cap);
  assert.deepEqual(best, {stakeEuros: 2, worstNetCents: 1});
});

test('capsWhole a fitSuggested: vedecký zápis, desatinná čiarka a celé eurá kotvy', () => {
  assert.equal(calc.capsWhole({...POLICY, leg_limit: 1e-7}).legCapEuros, 0);
  assert.deepEqual(calc.capsWhole({leg_limit: '4,13', stake: '25,00'}),
    {legCapEuros: 4, totalCapCents: 2500, totalCapEuros: 25});
  const sFrac = calc.fitSuggested(0, 4.9, [2.1, 2.1], cap);
  assert.deepEqual(sFrac, [400, 400]);
  assert.deepEqual(calc.fitSuggested(0, NaN, [2.1, 2.1], cap), [0, 0]);
});

test('evaluatePairRisk: Stake × Synottip default warn vs opt-in block & per-pair overrides', () => {
  assert.equal(calc.canonicalPair('synottip', 'stake'), 'Stake × Synottip');
  assert.equal(calc.canonicalBookmaker('NikéSK'), 'NikeSK');
  assert.equal(calc.canonicalPair('NikéSK', 'Stake'), 'NikeSK × Stake');
  assert.equal(calc.isDoubleNoOnlineStorno(['Stake', 'Synottip']), true);
  assert.equal(calc.isDoubleNoOnlineStorno(['FortunaSK', 'Synottip']), false);
  assert.equal(calc.isDoubleNoOnlineStorno(['NikéSK', 'Stake']), false);

  const defEval = calc.evaluatePairRisk(['Stake', 'Synottip'], { ...POLICY, double_no_storno_action: 'warn' });
  assert.equal(defEval.blocks.length, 0);
  assert.equal(defEval.warnings.length, 1);
  assert.equal(defEval.warnings[0].field, 'policy_pair_double_no_storno_warn');
  assert.ok(!/kalibrovan|30-dňová simulácia/i.test(defEval.warnings[0].message), 'active card risk warning must not embed simulation disclaimer');

  const blkEval = calc.evaluatePairRisk(['Stake', 'Synottip'], { ...POLICY, double_no_storno_action: 'block' });
  assert.equal(blkEval.blocks.length, 1);
  assert.equal(blkEval.blocks[0].field, 'policy_pair_double_no_storno_block');
  assert.equal(blkEval.warnings.length, 0);
  assert.ok(!/kalibrovan|30-dňová simulácia/i.test(blkEval.blocks[0].message), 'active card block warning must not embed simulation disclaimer');

  const allowOv = calc.evaluatePairRisk(['Stake', 'Synottip'], {
    ...POLICY, double_no_storno_action: 'block', pair_risk_overrides: { 'Stake × Synottip': 'allow' },
  });
  assert.equal(allowOv.blocks.length, 0);
  assert.equal(allowOv.warnings.length, 0);

  const explicitBlk = calc.evaluatePairRisk(['FortunaSK', 'Tipos'], {
    ...POLICY, blocked_pairs: ['FortunaSK × Tipos'],
  });
  assert.equal(explicitBlk.blocks.length, 1);
  assert.equal(explicitBlk.blocks[0].field, 'policy_pair_blocked');
});

test('evaluateLatencyCutoff: 10s soft / 15s hard warnings, passive bypass, clean formatting & zero simulation copy', () => {
  assert.equal(calc.evaluateLatencyCutoff(5, POLICY).level, 'ok');
  assert.equal(calc.evaluateLatencyCutoff(10, POLICY).level, 'ok');

  const soft = calc.evaluateLatencyCutoff(11.5, POLICY);
  assert.equal(soft.level, 'soft_warn');
  assert.equal(soft.warning.field, 'policy_latency_soft_warn');
  assert.ok(!/kalibrovan|simuláci|11\.5|zvýšený vek\/latencia/i.test(soft.warning.message), soft.warning.message);
  assert.ok(soft.warning.message.includes('12 s'), soft.warning.message);

  const hard = calc.evaluateLatencyCutoff(16.2, POLICY);
  assert.equal(hard.level, 'hard_warn');
  assert.equal(hard.warning.field, 'policy_latency_hard_warn');
  assert.ok(!/kalibrovan|simuláci|16\.2|kritický vek\/latencia/i.test(hard.warning.message), hard.warning.message);
  assert.ok(hard.warning.message.includes('16 s > 15 s'), hard.warning.message);

  // Passive catalog quotes (e.g. 150.34 s) MUST NOT trigger reaction-window warnings
  const passive = calc.evaluateLatencyCutoff(150.34, POLICY, { confirmed: false });
  assert.equal(passive.level, 'passive');
  assert.equal(passive.warning, null);
  const passivePhase = calc.evaluateLatencyCutoff(150.34, POLICY, { phase: 'passive_catalog' });
  assert.equal(passivePhase.level, 'passive');
  assert.equal(passivePhase.warning, null);

  const custom = calc.evaluateLatencyCutoff(8.0, { ...POLICY, latency_warn_soft_sec: 6, latency_warn_hard_sec: 12 });
  assert.equal(custom.level, 'soft_warn');

  const disabled = calc.evaluateLatencyCutoff(30.0, { ...POLICY, latency_warn_soft_sec: 0, latency_warn_hard_sec: 0 });
  assert.equal(disabled.level, 'ok');

  // AG-REVIEW P1-1/P1-3/P2-1: explicit confirmed/expired opts with null/clock-ahead age MUST fail closed to hard_warn
  const expNull = calc.evaluateLatencyCutoff(null, POLICY, { confirmed: true, phase: 'expired', expired: true });
  assert.equal(expNull.level, 'hard_warn');
  assert.equal(expNull.warning.field, 'policy_latency_hard_warn');

  const confNull = calc.evaluateLatencyCutoff(null, POLICY, { confirmed: true });
  assert.equal(confNull.level, 'hard_warn');
  assert.equal(confNull.warning.field, 'policy_latency_hard_warn');

  // Bare 2-arg null stays back-compatible 'ok'
  assert.equal(calc.evaluateLatencyCutoff(null, POLICY).level, 'ok');

  // Early expire at 5 s never claims 5 s > 15 s; boundary 15.01 s never claims 15 s > 15 s
  const early5 = calc.evaluateLatencyCutoff(5, POLICY, { confirmed: true, expired: true, publishMaxAgeSec: 30 });
  assert.equal(early5.level, 'hard_warn');
  assert.ok(early5.warning.message.includes('(5 s)') && !early5.warning.message.includes('> 15 s'), early5.warning.message);

  const b15 = calc.evaluateLatencyCutoff(15.01, POLICY, { confirmed: true, publishMaxAgeSec: 30 });
  assert.equal(b15.level, 'hard_warn');
  assert.ok(!b15.warning.message.includes('15 s > 15 s'), b15.warning.message);

  const b10 = calc.evaluateLatencyCutoff(10.2, POLICY, { confirmed: true, publishMaxAgeSec: 30 });
  assert.equal(b10.level, 'soft_warn');
  assert.ok(!b10.warning.message.includes('pred 10 s'), b10.warning.message);
});
