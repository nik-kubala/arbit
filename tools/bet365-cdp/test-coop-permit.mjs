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
import {trimFixture} from './stake.mjs';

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
