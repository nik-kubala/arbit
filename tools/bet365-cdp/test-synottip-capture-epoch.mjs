// Offline: produkčný plánovač → list/detail → FIFO → gzip. Nahradené sú len externé vstupy a výstupy.
import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {setImmediate as nextTurn} from 'node:timers/promises';
import {gunzipSync} from 'node:zlib';
import {createPlanGate} from './plan.mjs';
import {createSiteQueueRouter} from './queue.mjs';
import {TiposCollector, SITES} from './tipos.mjs';

const A = 'aaaaaaaaaaaa', B = 'bbbbbbbbbbbb', C = 'cccccccccccc';
// Syntetický malý protobuf: jeden zápas 42, detail 7, výber 1.
const field = (n, bytes) => [8 * n + 2, bytes.length, ...bytes];
const event = [8, 42, ...field(6, field(3, field(6, [8, 7, ...field(4, field(1, [49]))])))];
const tree = field(1, field(1, field(5, event)));
const list = Buffer.from([...field(1, tree), 24, 1]).toString('base64');
const detail = Buffer.from(field(1, field(1, tree))).toString('base64');

function world(cfg = {}, catalogue) {
  const w = {t: 1000, attempts: [], requests: [], status: 200};
  const now = () => w.t;
  const gate = createPlanGate({now, requirePlan: true});
  w.install = (generation, epoch, disabled = false) => {
    const plan = {at: now(), disabled: disabled ? ['synottip'] : [], sites: disabled ? [] : ['synottip'],
      generation: {synottip: generation}, capture_epoch: {synottip: epoch}, wanted: {synottip: ['42']}};
    assert.ok(gate.apply(plan));
    w.plan = plan;
  };
  w.install(0, A);
  w.router = createSiteQueueRouter({now, asyncGzip: false, api: async (_path, init) => {
    const {items} = JSON.parse(gunzipSync(init.body));
    w.attempts.push(items);
    return {ok: w.status === 200, status: w.status,
      json: async () => w.reply ?? {ok: true, accepted: items.length, rejected_indices: []}};
  }});
  w.col = new TiposCollector({
    now, site: SITES.synottip, networkPaced: true, cfg: {synottip_sports: [28], synottip_details: true, ...cfg},
    plan: () => w.plan, off: site => gate.off(site), load: () => ({catAt: now(), catalogue}),
    uploadQueue: w.router.get('synottip'),
    upload: (item, opts) => opts?.waitForReceipt ? w.router.receipt(item) : w.router.enqueue(item),
    evalAsync: async expr => {
      const isList = expr.includes('GetWebStandardEvents');
      w.requests.push(isList ? 'list' : 'detail');
      await w.hold;
      return JSON.stringify({s: 200, t: JSON.stringify({Result: 1, ReturnValue: isList ? list : detail})});
    },
  });
  // Bez relácie, prihlasovania alebo prehliadača; get(), _issue(), spracovanie aj upload sú pôvodné.
  w.col._bootstrap = async () => ({lang: 17});
  return w;
}

const stamps = items => items.map(i => [i.generation, i.capture_epoch, i.captured_at]);

test('zoznam: zmena generácie počas letu, dvojité vrátenie do FIFO a nový detail po reštarte', async () => {
  const w = world();
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  w.status = 500;
  const pending = w.col.step();
  await nextTurn();
  assert.deepEqual(w.requests, ['list']);
  w.t = 1001;
  w.install(0, A, true);
  assert.equal(await w.col.step(), false);
  w.install(1, B);
  w.t = 1002;
  release();
  assert.equal(await pending, true);
  await nextTurn();
  assert.equal(w.router.siteSummary('synottip').queue, 1);
  w.t = 1003;
  await w.router.flush('synottip');
  w.install(1, C);
  w.status = 200;
  w.t = 1004;
  assert.equal(await w.col.step(), true);
  await nextTurn();
  assert.deepEqual(w.requests, ['list', 'detail']);
  assert.deepEqual(w.attempts.map(batch => batch.length), [1, 1, 2]);
  assert.deepEqual(w.attempts[1], w.attempts[0]);
  assert.deepEqual(w.attempts[2][0], w.attempts[0][0]);
  assert.equal(w.router.siteSummary('synottip').queue, 0);
  assert.deepEqual(stamps(w.attempts[2]), [[0, A, 1002], [1, C, 1004]]);
});

test('detail: spoločný let, plán zmenený až počas požiadavky, čas odpovede pred retry', async () => {
  const w = world();
  w.install(1, B);
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  w.status = 500;
  const first = w.col.detail('42'), joiner = w.col.detail('42');
  await nextTurn();
  assert.deepEqual(w.requests, ['detail']);
  w.t = 1001;
  w.install(1, C);
  w.t = 1002;
  release();
  await Promise.all([first, joiner]);
  await nextTurn();
  w.t = 1008;
  w.status = 200;
  await w.router.flush('synottip');
  assert.deepEqual(w.attempts.map(batch => batch.length), [1, 1]);
  assert.deepEqual(w.attempts[1], w.attempts[0]);
  assert.deepEqual(stamps(w.attempts[1]), [[1, B, 1002]]);
});

test('rovnaké EventID po výmene zdroja sa nesmie pripojiť k starému letu', async () => {
  const w = world();
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  const old = w.col.detail('42');
  await nextTurn();
  w.t = 1001;
  w.install(0, B);
  w.hold = null;
  const fresh = w.col.detail('42');
  await nextTurn();
  release();
  await Promise.all([old, fresh]);
  await nextTurn();
  assert.deepEqual(w.requests, ['detail', 'detail']);
  assert.deepEqual(stamps(w.attempts.flat()).filter(([, epoch]) => epoch === B), [[0, B, 1001]]);
});

test('pri zhodnom čase odpovede musí brána rozlíšiť starý a nový detail', async () => {
  const w = world();
  w.install(1, B);
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  const old = w.col.detail('42');
  await nextTurn();
  w.t = 1001;
  w.install(1, C);
  w.t = 1002;
  release();
  await old;
  await nextTurn();
  const fresh = await w.col.detail('42', {waitForReceipt: true});
  assert.equal(fresh?.contents?.eventId, 42);
  assert.equal(fresh.receiptConfirmed, true);
  assert.deepEqual(w.attempts.map(batch => batch.length), [1, 1]);
  const [delayed, current] = w.attempts.flat();
  assert.equal(delayed.captured_at, current.captured_at);
  assert.ok(JSON.stringify(delayed) !== JSON.stringify(current), 'brána dostala bajtovo rovnaké položky');
  assert.deepEqual(stamps([delayed, current]), [[1, B, 1002], [1, C, 1002]]);
});

test('neúplný alebo neplatný plán nespustí žiadnu dátovú požiadavku', async () => {
  const w = world();
  for (const [generation, epoch] of [[undefined, A], [null, A], [false, A], ['0', A], [-1, A], [1.5, A],
    [0, undefined], [0, null], [0, true], [0, ''], [0, 'bad']]) {
    w.install(generation, epoch);
    await w.col.list(28);
    await w.col.detail('42');
  }
  assert.deepEqual(w.requests, []);
  w.install(0, B);
  await w.col.detail('42');
  assert.deepEqual(stamps(w.attempts.flat()), [[0, B, 1000]]);
});

test('zmena plánu počas bootstrapu zruší starú prácu pred odoslaním', async () => {
  const w = world();
  const ready = w.col._bootstrap;
  w.col._bootstrap = async () => {
    w.install(1, B);
    return ready();
  };
  await w.col.detail('42');
  assert.deepEqual(w.requests, []);
  await w.col.detail('42');
  assert.deepEqual(stamps(w.attempts.flat()), [[1, B, 1000]]);
});

test('oneskorená stránka po zmene plánu nezačne pokračovanie s novou značkou', async () => {
  const w = world();
  w.col.pageSize = 1;
  const evaluate = w.col.d.evalAsync;
  w.col.d.evalAsync = async expr => {
    const r = JSON.parse(await evaluate(expr));
    const page = Buffer.from([...field(1, tree), 24, 2]).toString('base64');
    r.t = JSON.stringify({Result: 1, ReturnValue: page});
    w.install(1, B);
    return JSON.stringify(r);
  };
  await w.col.step();
  assert.deepEqual(w.requests, ['list']);
  assert.deepEqual(stamps(w.attempts.flat()), [[0, A, 1000]]);
});

test('ďalší plán s tou istou dvojicou zachová spoločný detail a pôvodný čas pred uploadom', async () => {
  const w = world();
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  const upload = w.col.d.upload;
  w.col.d.upload = (item, opts) => { w.t += 7; return upload(item, opts); };
  const first = w.col.detail('42');
  await nextTurn();
  w.t = 1001;
  w.install(0, A);
  const second = w.col.detail('42');
  release();
  const results = await Promise.all([first, second]);
  assert.deepEqual(w.requests, ['detail']);
  assert.deepEqual(results.map(r => r?.at), [1001, 1001]);
  assert.deepEqual(stamps(w.attempts.flat()), [[0, A, 1001]]);
});

test('zmena obsahu plánu počas letu spätne neoznačí prijatú odpoveď', async () => {
  const w = world();
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  const pending = w.col.detail('42');
  await nextTurn();
  w.plan.generation.synottip = 1;
  w.plan.capture_epoch.synottip = B;
  release();
  assert.equal(await pending, null);
  assert.deepEqual(stamps(w.attempts.flat()), [[0, A, 1000]]);
  await w.col.detail('42');
  assert.deepEqual(stamps(w.attempts.flat()), [[0, A, 1000], [1, B, 1000]]);
});

test('prvé hlásenie oznamuje čakanie na plán, po obnove generácie 0 ho ďalšie zruší', async () => {
  const w = world();
  delete w.plan.generation;
  delete w.plan.capture_epoch;
  const sleeps = [];
  w.col.d.sleep = async ms => {
    sleeps.push(ms);
    w.t += 20;
    w.install(0, B);
  };
  await w.col.run(() => sleeps.length > 1 || w.requests.length > 0);
  await nextTurn();
  const items = w.attempts.flat();
  const states = items.filter(i => i.url.endsWith('/__surebet_state')).map(i => i.data);
  assert.deepEqual(states.map(s => s.waiting_for_current_plan), [true, false]);
  assert.deepEqual(states.map(s => [s.err, s.requests, s.last_ok]), [['', 0, -1], ['', 0, -1]]);
  assert.deepEqual(sleeps, [500]);
  assert.deepEqual(w.requests, ['list']);
  assert.deepEqual(stamps(items.slice(2)), [[0, B, 1020]]);
});

test('čakanie pri neplatnej dvojici nezmení chybu, počítadlá ani rozpracovaný detail', async () => {
  const w = world();
  let release;
  w.hold = new Promise(resolve => { release = resolve; });
  const pending = w.col.detail('42');
  await nextTurn();
  const job = w.col.detailInflight.get('42');
  assert.ok(job);
  w.col.stat.err = 'chyba spracovania';
  const before = {...w.col.stat};
  for (const [generation, epoch] of [[undefined, A], ['0', A], [-1, A], [0, undefined], [0, 'bad']]) {
    w.install(generation, epoch);
    assert.equal(await w.col.step(), false);
    const waiting = w.col.state();
    assert.equal(waiting.waiting_for_current_plan, true);
    assert.equal(waiting.err, before.err);
  }
  w.install(1, B);
  const state = w.col.state();
  assert.equal(state.waiting_for_current_plan, false);
  assert.equal(state.err, before.err);
  assert.deepEqual(w.col.stat, before);
  assert.equal(w.col.detailInflight.get('42'), job);
  assert.deepEqual(w.requests, ['detail']);
  assert.deepEqual(w.attempts, []);
  release();
  assert.equal(await pending, null);
  assert.deepEqual(stamps(w.attempts.flat()), [[0, A, 1000]]);
});

test('čakanie na plán nemá prednosť pred STOP, blokovaním ani vypnutím zdroja', () => {
  const w = world();
  w.install(0, undefined);
  w.col.stat.err = 'auth_required: HTTP 401';
  w.col.d.auth401 = {stopped: true, snapshot: () => ({stopped: true})};
  const stopped = w.col.state();
  assert.equal(stopped.waiting_for_current_plan, false);
  assert.deepEqual(stopped.auth401, {stopped: true});
  assert.equal(stopped.err, 'auth_required: HTTP 401');
  delete w.col.d.auth401;
  w.col.blockedUntil = w.t + 420;
  const paused = w.col.state();
  assert.equal(paused.blocked_for, 420);
  assert.equal(paused.waiting_for_current_plan, false);
  w.t += 420;
  w.install(0, undefined, true);
  assert.equal(w.col.state().waiting_for_current_plan, false);
});

test('Tipos nehlási čakanie na plán SYNOTtip', () => {
  const col = new TiposCollector({site: SITES.tipos, now: () => 1000, plan: () => ({})});
  assert.equal('waiting_for_current_plan' in col.state(), false);
});

test('posledné plné pokusy iba v lokálnom rozpočte SYNOTtip', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'sy-full-'));
  const env = process.env;
  t.after(() => { process.env = env; rmSync(dir, {recursive: true, force: true}); });
  process.env = {PHASE_B_LIVE_EXECUTION: '0', live_enabled: '0',
    SUREBET_MAIN_NO_AUTOSTART: '1', SUREBET_DATA_DIR: dir, SUREBET_CONFIG: join(dir, 'config.json'),
    SUREBET_SERVER: 'https://offline.invalid', SUREBET_TOKEN: 'offline'};
  const {sampleBudget} = await import('./main.mjs');
  process.env = env;
  const sample = w => sampleBudget('synottip', {connected: true, collector: w.col}, () => w.t).full_attempts;
  const unknown = {confirmed: 0, unfinished: 0, unknown: 1, untracked: 0};
  const confirmed = {confirmed: 1, unfinished: 0, unknown: 0, untracked: 0};
  const unfinished = {confirmed: 0, unfinished: 1, unknown: 0, untracked: 0};
  const ack = (w, pass) => { w.plan.full_pass = {synottip: {28: pass}}; };
  const passOf = w => String(JSON.parse(w.attempts.at(-1).at(-1).body).pass);

  // Počet je pole 3 (varint). Chýbajúci strom aj poškodená stránka vracajú z pageEvents() rovnaké -1.
  const pb = (...bytes) => Buffer.from(bytes).toString('base64');
  const one = (id, total) => pb(...field(1, field(1, field(1, field(5, [8, id])))), 24, total);
  for (const f2 of [false, true]) {
    const config = {synottip_f2_sports: f2 ? [28] : []};
    for (const [label, rv, valid] of [
      ['výslovná nula bez stromu', 'GAA=', true],
      ['nula s ponukou typov', pb(...field(2, [8, 19]), 24, 0), true],
      ['nula s prázdnym stromom', 'CgAYAA==', true],
      ['prázdny strom bez počtu', pb(10, 0), false],
      ['nečitateľná stránka', pb(128), false],
      ['poškodený strom pri nule', pb(10, 1, 128, 24, 0), false],
      ['poškodený koniec po nule', pb(24, 0, 128), false],
      ['poškodená ponuka typov', pb(18, 1, 128, 24, 0), false],
      ['neplatná base64', 'GAA!=', false],
      ['nekánonická base64', 'GAB=', false],
      ['počet s nesprávnym typom', pb(10, 0, 29, 0, 0, 0, 0), false],
      ['rozporné počty', pb(10, 0, 24, 0, 24, 1), false],
      ['zápas pri nule', one(42, 0), false],
      ['kratšia stránka než deklarovaný počet', one(42, 2), false],
    ]) await t.test(`${f2 ? 's F2' : 'bez F2'}: ${label} pred a po presnom ACK`, async () => {
      const w = world(config);
      w.col.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, ReturnValue: rv})});
      assert.equal(await w.col.list(28), rv);
      await nextTurn();
      assert.equal(w.attempts.length, 1);
      assert.deepEqual(sample(w), valid ? unknown : unfinished);
      ack(w, passOf(w));
      assert.deepEqual(sample(w), valid ? confirmed : unfinished);
      if (f2 && rv === 'GAA=') {
        assert.equal(w.col.state().f2[28].last_full_at, 0);
        assert.equal(w.col.state().f2[28].ack, false);
      }
    });

    await t.test(`${f2 ? 's F2' : 'bez F2'}: bez obsahu stránky chýba dôkaz aj pri zhode času`, async () => {
      const w = world(config);
      w.col.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 2})});
      assert.equal(await w.col.list(28), null);
      assert.deepEqual(sample(w), unfinished);
      ack(w, String(w.t * 1000));
      assert.deepEqual(sample(w), unfinished);
      assert.equal(w.attempts.length, 0);
    });

    await t.test(`${f2 ? 's F2' : 'bez F2'}: zmena počtu ani nula na ďalšej strane neuzavrú pokus`, async () => {
      for (const last of [one(43, 2), 'GAA=']) {
        const w = world({...config, synottip_page_size: 1});
        const pages = [one(42, 3), last];
        w.col.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, ReturnValue: pages.shift()})});
        assert.equal(await w.col.list(28), last);
        await nextTurn();
        assert.equal(w.attempts.flat().length, 2);
        assert.deepEqual(sample(w), unfinished);
        ack(w, passOf(w));
        assert.deepEqual(sample(w), unfinished);
      }
    });
  }

  await t.test('po zmene GameIds má ďalší prerušený pokus rovnaký pôvodný stav aj plán', async () => {
    const w = world({synottip_f2_sports: [28]});
    const rv = Buffer.from([...Buffer.from(list, 'base64'), ...field(2, [8, 99])]).toString('base64');
    w.col.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, ReturnValue: rv})});
    await w.col.list(28);
    await nextTurn();
    ack(w, passOf(w));
    w.t++;
    const before = structuredClone([w.col.state(), w.plan]);
    assert.ok(before[0].games[28].includes(99));
    assert.equal(before[0].f2[28].last_full_at, 0);
    const first = sample(w);
    w.col.d.paused = () => true;
    assert.equal(await w.col.list(28), null);
    assert.deepEqual([w.col.state(), w.plan], before);
    assert.equal(w.attempts.length, 1);
    assert.deepEqual(first, confirmed);
    assert.deepEqual(sample(w), unfinished);
  });

  await t.test('úspech HTTP, aplikačné odmietnutie aj výpadok bez ACK ostávajú neznáme', async () => {
    for (const mode of ['ok', 'reject', 'offline']) {
      const w = world({synottip_f2_sports: [28]});
      if (mode === 'reject') w.reply = {ok: true, accepted: 0, rejected_indices: [0]};
      if (mode === 'offline') w.status = 500;
      await w.col.list(28);
      await nextTurn();
      assert.equal(w.col.state().f2[28].last_full_at, 1000);
      assert.equal(w.router.siteSummary('synottip').queue, Number(mode === 'offline'));
      assert.deepEqual(sample(w), unknown);
      assert.equal('full_attempts' in w.col.state(), false);
      assert.equal('full_attempts' in sampleBudget('tipos', {connected: true, collector: w.col}), false);
      assert.equal(sampleBudget('synottip', {connected: false, collector: w.col}).full_attempts, null);
    }
  });

  await t.test('iba presný neskorý full_pass v tej istej generácii a epoche', async () => {
    const w = world();
    await w.col.list(28);
    await nextTurn();
    const pass = passOf(w);
    w.plan.filtered_pass = {synottip: {28: [pass, 'filtered']}};
    w.plan.full_pass = {synottip: {31: pass}};
    assert.deepEqual(sample(w), unknown);
    for (const value of [undefined, +pass, [pass], 'foreign', `0${pass}`]) {
      ack(w, value);
      assert.deepEqual(sample(w), unknown);
    }
    ack(w, pass);
    assert.deepEqual(sample(w), confirmed);
    w.t++;
    await w.col.list(28);
    await nextTurn();
    assert.deepEqual(sample(w), unknown);
    const current = passOf(w);
    for (const [generation, epoch] of [[1, A], [0, B], [0, undefined]]) {
      w.install(generation, epoch);
      ack(w, current);
      assert.equal(sample(w), null);
    }
    w.install(0, B);
    await w.col.detail('42');
    ack(w, current);
    assert.deepEqual(sample(w), {confirmed: 0, unfinished: 0, unknown: 0, untracked: 1});
  });

  await t.test('rovnaký čas pokusu ani už prítomný ACK nie sú nový dôkaz', async () => {
    const w = world();
    ack(w, String(w.t * 1000));
    await w.col.list(28);
    assert.deepEqual(sample(w), unknown);
    delete w.plan.full_pass;
    await w.col.list(28);
    await nextTurn();
    ack(w, passOf(w));
    assert.deepEqual(sample(w), unknown);
    const early = world();
    const evaluate = early.col.d.evalAsync;
    early.col.d.evalAsync = expr => {
      ack(early, String(early.t * 1000));
      return evaluate(expr);
    };
    await early.col.list(28);
    assert.deepEqual(sample(early), unknown);
  });

  await t.test('staré potvrdenie neprežije prerušenie na prvej ani druhej strane', async () => {
    for (const failAt of [0, 1]) {
      const w = world({synottip_f2_sports: [28], synottip_page_size: 1});
      await w.col.list(28);
      await nextTurn();
      ack(w, passOf(w));
      assert.equal(w.col.state().f2[28].ack, true);
      w.t++;
      let page = 0;
      w.col.d.evalAsync = async () => ++page > failAt ? '{"s":500}' : JSON.stringify({s: 200,
        t: JSON.stringify({Result: 1, ReturnValue: Buffer.from([...field(1, tree), 24, 2]).toString('base64')})});
      assert.equal(await w.col.list(28), null);
      assert.equal(page, failAt + 1);
      assert.equal(w.col.state().f2[28].last_full_at, 0);
      assert.deepEqual(sample(w), unfinished);
      ack(w, String(w.t * 1000));
      assert.deepEqual(sample(w), unfinished);
    }
  });

  await t.test('pauza, oneskorený výsledok starej generácie, stop a reštart', async () => {
    const w = world();
    let release;
    w.hold = new Promise(resolve => { release = resolve; });
    const old = w.col.list(28);
    await nextTurn();
    assert.deepEqual(sample(w), unfinished);
    w.install(1, B);
    w.hold = null;
    w.col.d.paused = () => true;
    await w.col.list(28);
    release();
    await old;
    assert.deepEqual(w.requests, ['list']);
    assert.deepEqual(sample(w), unfinished);
    w.col.stop();
    assert.equal(sample(w), null);
    w.col = new TiposCollector(w.col.d);
    assert.equal(sample(w), null);
  });

  await t.test('filter spotrebuje f2Last, výsledok posledného plného pokusu ostáva', async () => {
    const w = world({synottip_f2_sports: [28], synottip_details: false});
    for (let i = 0; i < 20; i++) w.col.limiter.observe(w.t - 0.1, 'ok', 'discovery');
    await w.col.list(28);
    await nextTurn();
    ack(w, passOf(w));
    w.t += 12;
    await w.col.list(28);
    assert.equal(w.col.state().f2[28].attempts, 1);
    assert.equal(w.col.state().f2[28].ack, false);
    assert.deepEqual(sample(w), confirmed);
  });

  await t.test('katalóg nad rámec F2, vyradenie, limit a pevný výstup bez obsahu plánu', async () => {
    for (const n of [24, 70]) {
      const sports = Array.from({length: n}, (_, i) => i + 1);
      const w = world({synottip_sports: sports, synottip_f2_sports: sports.slice(0, 21)}, sports);
      w.plan.full_pass = {synottip: {999: 'foreign'}};
      for (const id of sports) {
        await w.col.list(id);
        await nextTurn();
        w.plan.full_pass.synottip[id] = passOf(w);
      }
      assert.equal(Object.keys(w.col.state().f2).length, 21);
      assert.deepEqual(sample(w), {confirmed: Math.min(n, 64), unfinished: 0, unknown: 0, untracked: Math.max(n - 64, 0)});
      // V novom katalógu je jediná kategória mimo filtra; plán ešte obsahuje staré ACK.
      const sport = [...field(1, field(1, [...Buffer.from('24')])), ...field(4, [])];
      w.col.get = async () => Buffer.from(field(1, field(1, sport))).toString('base64');
      await w.col.catalogue();
      assert.deepEqual(w.col.state().f2, {});
      assert.deepEqual(sample(w), confirmed);
    }
  });

  await t.test('zdieľaná schéma: sanitizovaná stránka Tiposu s 15 z 15 zápasov, bez F2', async () => {
    const file = new URL('../../surebet/bookmakers/tipos/fixtures/events_42.json.gz', import.meta.url);
    const rv = JSON.parse(gunzipSync(readFileSync(file))).response.ReturnValue;
    const w = world({synottip_sports: [42]}, [42]);
    w.col.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, ReturnValue: rv})});
    await w.col.list(42);
    await nextTurn();
    assert.equal(w.col.events, 15);
    assert.deepEqual(sample(w), unknown);
    w.plan.full_pass = {synottip: {42: passOf(w)}};
    assert.deepEqual(sample(w), confirmed);
  });
});
