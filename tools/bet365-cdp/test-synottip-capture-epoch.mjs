// Offline: produkčný plánovač → list/detail → FIFO → gzip. Nahradené sú len externé vstupy a výstupy.
import assert from 'node:assert/strict';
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

function world() {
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
      json: async () => ({ok: true, accepted: items.length, rejected_indices: []})};
  }});
  w.col = new TiposCollector({
    now, site: SITES.synottip, networkPaced: true, cfg: {synottip_sports: [28], synottip_details: true},
    plan: () => w.plan, off: site => gate.off(site), load: () => ({catAt: now()}),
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
