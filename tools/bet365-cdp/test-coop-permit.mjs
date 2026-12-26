// Offline: iba dočasný lokálny UNIX socket. Spustenie: node --test test-coop-permit.mjs
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {mkdtempSync, rmSync} from 'node:fs';
import {createServer} from 'node:net';
import {tmpdir} from 'node:os';
import {join, relative} from 'node:path';
import {afterEach, test} from 'node:test';
import {createBudgetPermit} from './browser-budget.mjs';
import {ResourceLedger} from './resource-ledger.mjs';
import {StakeCollector, trimFixture} from './stake.mjs';
import {TipsportCollector} from './tipsport.mjs';
import {NikeCollector} from './nike.mjs';
import {TiposCollector} from './tipos.mjs';
import * as budgetApi from './browser-budget.mjs';

const original = process.env.SUREBET_COOP_SOCKET;
afterEach(() => {
  if (original === undefined) delete process.env.SUREBET_COOP_SOCKET;
  else process.env.SUREBET_COOP_SOCKET = original;
});

test('Stake: only observed, active outcomes carry the cooperative request start', () => {
  const row = {group: [{templates: [{markets: [{extId: 7, outcomes: [
    {extId: 1, active: true, odds: 2.1, coop_observed_at: 300},
    {extId: 2, active: false, odds: 2.2}, {extId: 3, active: true, odds: null},
  ]}]}]}]};
  const stamps = fx => fx.group[0].templates[0].markets[0].outcomes.map(o => o.coop_observed_at);
  assert.deepEqual(stamps(trimFixture(row)), [undefined, undefined, undefined]);
  assert.deepEqual(stamps(trimFixture(row, {requestAt: 123.5})), [123.5, undefined, undefined]);
});

async function fixture(t, reply = socket => socket.end('ok\n')) {
  const dir = mkdtempSync(join(tmpdir(), 'coop-'));
  const path = join(dir, 's');
  const requests = [], sockets = new Set();
  const server = createServer(socket => {
    sockets.add(socket);
    socket.once('close', () => sockets.delete(socket));
    socket.on('error', () => socket.destroy());
    let request = '';
    socket.on('data', chunk => {
      request += chunk.toString('latin1');
      if (request.includes('\n')) {
        requests.push(request);
        reply(socket);
      }
    });
  });
  t.after(async () => {
    for (const socket of sockets) socket.destroy();
    await new Promise(resolve => server.close(resolve));
    rmSync(dir, {recursive: true, force: true});
  });
  await once(server.listen(path), 'listening');
  process.env.SUREBET_COOP_SOCKET = path;
  return {path, requests};
}

function budget(site, {pace = async () => true, lost = () => false, blocked = () => false} = {}) {
  const col = {adaptive: {pace}, admitted: 0, blocked};
  const ledger = new ResourceLedger();
  ledger.ready = true;
  return {
    permit: createBudgetPermit({site, col, lost, ledger}),
    counts: () => [col.admitted, ledger.http.granted],
  };
}

function simulated(site, response, {throwOnReject = false, overlap = false} = {}) {
  let time = 100, permit;
  const sent = [], learned = [];
  const bookConfig = {effective_ceiling_rps: 1, initial_rps: 1};
  const d = {now: () => time, sleep: async () => {}, upload: async () => true, plan: () => ({}),
    cfg: {bookmakers_central: bookConfig}, bookConfig, networkPaced: true,
    evalAsync: async () => {
      const ok = await permit();
      if (ok) sent.push(time);
      if (overlap && await permit()) sent.push(time);
      time += .1;
      if (!ok && throwOnReject) throw Error('aborted');
      const frame = ok ? response : {s: 0};
      return site === 'tipsport' || site === 'nike' ? frame : JSON.stringify(frame);
    }};
  const Collector = {tipsport: TipsportCollector, stake: StakeCollector, nike: NikeCollector, tipos: TiposCollector}[site];
  const col = new Collector(d);
  const rate = col.adaptive || col.limiter;
  rate.pace = async () => { time += .4; return true; };
  rate.observe = (at, outcome) => learned.push(outcome);
  permit = createBudgetPermit({site, col, lost: () => false});
  const request = {
    tipsport: () => col.fetchRaw('/offline', {}, 'discovery', 100, col.ops.discovery),
    nike: () => col.get('/offline'),
    stake: () => col.gql('offline', {}, 'refresh'),
    tipos: () => col._bootstrap(),
  }[site];
  return {col, sent, learned, request};
}

for (const site of ['tipsport', 'stake', 'nike', 'tipos']) {
  test(`${site}: rejected cooperative send is not a provider failure`, async t => {
    let granted = false;
    await fixture(t, socket => socket.end(granted ? 'ok\n' : ''));
    for (const throwOnReject of [false, true]) {
      granted = false;
      const {col, request, sent, learned} = simulated(site, {s: 0}, {throwOnReject});
      const result = await request();
      if (site === 'tipsport') assert.equal(result.outcome, 'no_request');
      assert.deepEqual(learned, []);
      assert.equal(col.stat.requests + col.stat.fail + col.stat.timeout + (col.pageFail ?? 0), 0);
      assert.deepEqual(sent, []);
      granted = true;
      await request();
      assert.equal(sent.length, 1);
      assert.equal(learned.length, 1);
      assert.equal(col.pageFail, 1);
    }
  });
}

test('Tipsport: response carries the first possible paid send after network pacing', async t => {
  await fixture(t);
  const {request, sent} = simulated('tipsport', {s: 200, t: '{}'}, {overlap: true});
  const result = await request();
  assert.equal(result.outcome, 'ok');
  assert.equal(result.startedAt, sent[0]);
  assert.ok(sent[0] > 100 && sent[1] > sent[0]);
});

test('Tipsport: without cooperation the original evaluation time is unchanged', async () => {
  delete process.env.SUREBET_COOP_SOCKET;
  const {request, sent} = simulated('tipsport', {s: 200, t: '{}'});
  const result = await request();
  assert.equal(result.outcome, 'ok');
  assert.equal(result.startedAt, 100);
  assert.ok(sent[0] > result.startedAt);
});

test('Stake: active detail cells carry the paid request start, never completion', async t => {
  await fixture(t);
  const row = {id: '1', slug: 'fixture', status: 'active', data: {__typename: 'SportFixtureDataMatch'},
    group: [{templates: [{extId: '4', markets: [{extId: '2', status: 'active',
      outcomes: [{extId: '7', active: true, odds: 2.1}]}]}]}]};
  const {col, sent} = simulated('stake', {s: 200, t: JSON.stringify({data: {slugFixture: row}})});
  let payload;
  col.d.upload = async item => { payload = item; return true; };
  await col.execDetail({id: row.id, slug: row.slug, key: 'soccer|cup/round'});
  assert.equal(payload.started_at, sent[0]);
  assert.equal(payload.data.fx[0].group[0].templates[0].markets[0].outcomes[0].coop_observed_at, sent[0]);
  assert.ok(payload.captured_at > payload.started_at);
});

test('Stake: a refused fast detail cannot put a fixture on failure cooldown', async t => {
  let granted = false;
  await fixture(t, socket => socket.end(granted ? 'ok\n' : ''));
  const {col, sent} = simulated('stake', {s: 0}, {throwOnReject: true});
  const fx = {key: 'soccer|cup/round', slug: 'fixture'};
  col.fxIndex.set('1', fx);
  let task;
  col.pickJob = () => task ? null : {kind: 'detail', id: '1'};
  col.submit = (_key, _layer, _priority, run) => { task = run; };
  await col.schedule();
  await task();
  assert.deepEqual(sent, []);
  assert.equal(fx.fastFailAt, undefined);
  granted = true;
  await task();
  assert.equal(sent.length, 1);
  assert.equal(fx.fastFailAt, col.d.now());
});

test('Stake: an unsent page cannot penalize a tournament or report an empty discovery', async t => {
  let granted = false;
  await fixture(t, socket => socket.end(granted ? 'ok\n' : ''));
  const {col, sent} = simulated('stake', {s: 0});
  const key = 'soccer|cup/round';
  const tour = {sport: 'soccer', category: 'cup', tournament: 'round', passFail: 1, pageYield: 8};
  col.tours.set(key, tour);
  const last = col.lastProbe;
  await col.probeSports();
  await col.discover('soccer');
  await col.pass(key);
  assert.deepEqual(sent, []);
  assert.deepEqual([col.lastProbe, col.gaps.has('discover_empty:soccer'), tour.passFail, tour.pageYield],
    [last, false, 1, 8]);
  granted = true;
  await col.probeSports();
  await col.discover('soccer');
  await col.pass(key);
  assert.equal(sent.length, 3);
  assert.ok(col.lastProbe && col.gaps.has('discover_empty:soccer'));
  assert.equal(tour.passFail, 2);
});

test('Nike: refused catalogue remains due without starting a fallback pass', async t => {
  await fixture(t, socket => socket.end());
  const {col, sent} = simulated('nike', {s: 0}, {throwOnReject: true});
  await col.round();
  assert.deepEqual(sent, []);
  assert.deepEqual([col.menuAt, col.listAt, col.passCount, col.stat.cut], [0, 0, 0, 0]);
});

test('Nike: refused page retains its cursor and detail stays due; a sent failure still counts', async t => {
  let granted = false;
  await fixture(t, socket => socket.end(granted ? 'ok\n' : ''));
  const {col, sent} = simulated('nike', {s: 0});
  const pass = col.pass = col.newPass(['sport']);
  col.attempt.set('1', 42);
  await col.lists();
  await col.detail('1');
  assert.deepEqual(sent, []);
  assert.deepEqual([pass.cursor, col.stat.cut, col.dateFallbackUntil.size, col.attempt.get('1')], [0, 0, 0, 42]);
  granted = true;
  await col.lists();
  await col.detail('1');
  assert.deepEqual([pass.cursor, col.stat.cut, col.dateFallbackUntil.size], [1, 1, 1]);
  assert.ok(col.attempt.get('1') > 42);
  assert.equal(sent.length, 2);
});

test('Tipsport: genuine 429 respects a long Retry-After', async t => {
  await fixture(t);
  const {request, col} = simulated('tipsport', {s: 429, retry: '600'});
  const result = await request();
  assert.ok(col.blockedUntil >= result.capturedAt + 600);
});

test('Tipsport: overlapping local refusal never hides a real denial', async t => {
  let count = 0;
  await fixture(t, socket => socket.end(++count === 1 ? 'ok\n' : ''));
  const {request, col} = simulated('tipsport', {s: 403}, {overlap: true});
  assert.equal((await request()).outcome, 'denied');
  assert.ok(col.blocked());
});

test('Standby: navigation checks readiness without spending a permit', async t => {
  let granted = false;
  const {requests} = await fixture(t, socket => socket.end(granted ? 'ok\n' : ''));
  assert.equal(await budgetApi.coopReady('tipsport'), false);
  granted = true;
  assert.equal(await budgetApi.coopReady('tipsport'), true);
  assert.deepEqual(requests, ['ready tipsport\n', 'ready tipsport\n']);
  delete process.env.SUREBET_COOP_SOCKET;
  assert.equal(await budgetApi.coopReady('nike'), true);
});

test('Lost lease during navigation never masks a document failure or an admitted request', async t => {
  await fixture(t, socket => socket.end());
  const {col, request} = simulated('tipsport', {s: 0});
  await request();
  const ledger = {ready: true, documentOK: false};
  assert.equal(budgetApi.coopBootRefused(col, ledger), true);
  assert.equal(budgetApi.coopBootRefused(col, {...ledger, incomplete: 'main_document_status:403'}), false);
  assert.equal(budgetApi.coopBootRefused({...col, admitted: 1}, ledger), false);
});

test('unset socket keeps local pacing and accounting without a site', async () => {
  delete process.env.SUREBET_COOP_SOCKET;
  const grants = [true, false];
  const {permit, counts} = budget(undefined, {pace: async () => grants.shift()});
  assert.equal(await permit(), true);
  assert.equal(await permit(), false);
  assert.deepEqual(counts(), [1, 1]);
});

test('each request needs its own canonical permit, including Tipsport', async t => {
  const {requests} = await fixture(t, socket => {
    socket.write('o');
    setImmediate(() => socket.end('k\n'));
  });
  const {permit, counts} = budget('tipsport');
  assert.equal(await permit(), true);
  assert.equal(await permit(), true);
  assert.deepEqual(counts(), [2, 2]);
  assert.equal(await budget('doxx').permit(), true);
  assert.deepEqual(requests, ['permit tipsport\n', 'permit tipsport\n', 'permit doxxbet\n']);
});

test('failed pace or loss during pace spends no supervisor permit', async t => {
  const {requests} = await fixture(t);
  assert.equal(await budget('nike', {pace: async () => false}).permit(), false);
  let lost = false;
  const {permit} = budget('nike', {lost: () => lost, pace: async () => { lost = true; return true; }});
  assert.equal(await permit(), false);
  assert.deepEqual(requests, []);
});

test('unsupported, malformed or missing site never reaches the socket', async t => {
  const {requests} = await fixture(t);
  for (const site of [undefined, '', 'unknown', 'Tipsport', 'tipsport\n', 'a'.repeat(33), ['nike']]) {
    assert.equal(await budget(site).permit(), false);
  }
  assert.deepEqual(requests, []);
});

test('empty, relative or unavailable socket never falls back to local admission', async t => {
  const {path, requests} = await fixture(t);
  for (const value of ['', relative(process.cwd(), path), path + '.missing']) {
    process.env.SUREBET_COOP_SOCKET = value;
    const {permit, counts} = budget('tipsport');
    assert.equal(await permit(), false);
    assert.deepEqual(counts(), [0, 0]);
  }
  assert.deepEqual(requests, []);
});

for (const [name, reply] of [
  ['explicit denial', socket => socket.end('no\n')],
  ['closed socket', socket => socket.destroy()],
  ['truncated reply', socket => socket.end('ok')],
  ['malformed bytes', socket => socket.end(Buffer.from([0xef, 0x6b, 0x0a]))],
  ['oversized reply', socket => socket.end('ok\n' + 'x'.repeat(4096))],
  ['trailing data', socket => { socket.write('ok\n'); setImmediate(() => socket.end('x')); }],
  ['missing EOF', socket => socket.write('ok\n')],
  ['silent supervisor', () => {}],
  ['partial replies cannot extend the total deadline', socket => {
    socket.write('o');
    const part = setTimeout(() => socket.write('k'), 95);
    const end = setTimeout(() => socket.end('\n'), 190);
    socket.once('close', () => { clearTimeout(part); clearTimeout(end); });
  }],
]) {
  test(`deny without counting: ${name}`, {timeout: 1500}, async t => {
    const {requests} = await fixture(t, reply);
    const {permit, counts} = budget('tipsport');
    assert.equal(await permit(), false);
    assert.deepEqual(counts(), [0, 0]);
    assert.deepEqual(requests, ['permit tipsport\n']);
  });
}

for (const reason of ['lost', 'STOP']) {
  test(`recheck ${reason} while awaiting the supervisor`, async t => {
    let stopped = false;
    const {requests} = await fixture(t, socket => { stopped = true; socket.end('ok\n'); });
    const {permit, counts} = budget('tipsport', {
      lost: () => stopped && reason === 'lost',
      blocked: () => stopped && reason === 'STOP',
    });
    assert.equal(await permit(), false);
    assert.deepEqual(counts(), [0, 0]);
    assert.deepEqual(requests, ['permit tipsport\n']);
  });
}
