// Deterministický replay CDP bez prehliadača. requestId je lokálne pre danú reláciu.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {EventEmitter} from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {ResourceLedger} from './resource-ledger.mjs';
import {createMeter} from './traffic.mjs';

function fixture() {
  const meter = createMeter({site: 'fixture', now: () => 1});
  const tab = (s = new EventEmitter()) => {
    meter.attach(s);
    return (event, data = {}, sid) => s.emit('Network.' + event, {requestId: 'q', ...data}, sid);
  };
  return {meter, tab};
}

function start(send, {type = 'Fetch', headers = {}, status = 200, ...response} = {}) {
  send('requestWillBeSent', {type, request: {url: 'https://fixture.invalid/data'}});
  send('responseReceived', {response: {encodedDataLength: 100, status, headers, ...response}});
}

test('HTTP window counts each paired page response once, independent of finish, retries and cache', () => {
  let t = 100;
  const meter = createMeter({site: 'fixture', now: () => t});
  const s = new EventEmitter(), second = new EventEmitter();
  meter.attach(s);
  meter.attach(s);
  meter.attach(second);
  const send = (tab, id, sid) => (event, data) => tab.emit(`Network.${event}`, {requestId: id, ...data}, sid);
  const one = send(s, 'one');
  start(one, {status: 403});
  one('responseReceived', {response: {status: 403}});
  one('loadingFailed');
  one('loadingFinished');
  start(send(s, 'other', 'child'), {status: 429});
  start(send(s, 'cached'), {status: 403, fromDiskCache: true});
  start(send(s, 'worker'), {status: 429, fromServiceWorker: true});
  send(s, 'orphan')('responseReceived', {response: {status: 403}});
  start(send(s, 'invalid'), {status: '429'});
  t = 105;
  start(send(second, 'one'), {status: 429});
  start(send(s, 'ok'), {status: 200});
  assert.equal(typeof meter.httpWindow, 'function');
  const expected = {pid: process.pid, since: 100, at: 105, responses: 3, http_403: 1, http_429: 1};
  assert.deepEqual(meter.httpWindow(), expected);
  assert.deepEqual(meter.httpWindow(), expected);
  t = 161;
  assert.deepEqual(meter.httpWindow(), {...expected, since: 101, at: 161, responses: 2, http_403: 0});
  t = 166;
  assert.equal(meter.httpWindow(), null);
});

test('HTTP recovers after a clock rollback ages out but rejects future responses', () => {
  let t = 100;
  const meter = createMeter({site: 'fixture', now: () => t});
  const s = new EventEmitter();
  meter.attach(s);
  const send = (event, data) => s.emit(`Network.${event}`, {requestId: String(t), ...data});
  t = 90;
  start(send, {status: 403});
  t = 150;
  start(send, {status: 200});
  assert.equal(meter.httpWindow(), null); // rollback still within the inclusive 60 s interval
  t = 151;
  assert.deepEqual(meter.httpWindow(), {pid: process.pid, since: 100, at: 151, responses: 1,
    http_403: 0, http_429: 0});
  t = 152;
  start(send, {status: 429});
  t = 151;
  assert.equal(meter.httpWindow(), null);
  t = 153;
  assert.equal(meter.httpWindow().http_429, 1);
});

test('both local status writers replace a private snapshot without changing an open reader', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdp-status-'));
  t.after(() => fs.rmSync(dir, {recursive: true, force: true}));
  const config = path.join(dir, 'config.json'), file = path.join(dir, 'status.json');
  fs.writeFileSync(config, JSON.stringify({sites: []}));
  // Empty site list, no network, one synchronous status tick in an isolated automat.
  const script = `
    globalThis.fetch = async () => ({ok: false});
    globalThis.setTimeout = () => {};
    globalThis.setInterval = (fn, ms) => { if (ms === 30000) fn(); };
    process.env.SUREBET_TOKEN = crypto.randomUUID();
    await import('./main.mjs');
    await new Promise(setImmediate);
  `;
  for (const waiting of [false, true]) {
    fs.writeFileSync(file, '{"old":true}');
    const fd = fs.openSync(file, 'r');
    try {
      execFileSync(process.execPath, ['--input-type=module', '-e', script], {
        cwd: import.meta.dirname, timeout: 5000, stdio: 'ignore',
        env: {SUREBET_SERVER: 'https://fixture.invalid', SUREBET_CONFIG: config, SUREBET_DATA_DIR: dir,
          SUREBET_REQUIRE_PLAN: waiting ? '1' : '0'},
      });
      const current = JSON.parse(fs.readFileSync(file, 'utf8'));
      assert.equal(typeof current.at, 'number');
      if (waiting) assert.equal(current.plan_valid, false);
      else assert.deepEqual(current.http_windows, {});
      assert.equal(JSON.parse(fs.readFileSync(fd, 'utf8')).old, true);
      if (process.platform !== 'win32') assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    } finally { fs.closeSync(fd); }
  }
});

test('HTTP overflow never turns an evicted 403 into a measured zero', () => {
  let t = 100;
  const meter = createMeter({site: 'fixture', now: () => t});
  const s = new EventEmitter();
  meter.attach(s);
  for (let i = 0; i <= 8192; i++) {
    const send = (event, data) => s.emit(`Network.${event}`, {requestId: String(i), ...data});
    start(send, {status: i ? 200 : 403});
    send('loadingFinished');
    t = 101;
  }
  t = 160;
  assert.equal(meter.httpWindow(), null);
  t++;
  assert.deepEqual(meter.httpWindow(), {pid: process.pid, since: 101, at: 161, responses: 8192,
    http_403: 0, http_429: 0});
});

for (const [name, headers, chunks, wire, decoded] of [
  ['identity, chýbajúce wire bajty', {'Content-Length': '10000'}, [[3000, 0]], 3000, 3000],
  ['identity, čiastočné wire bajty', {}, [[20, 20], [10, 0]], 30, 30],
  ['oneskorená súhrnná dĺžka', {}, [[20, 0], [10, 30]], 30, 30],
  ['chunked s réžiou', {'Transfer-Encoding': 'chunked'}, [[20, 26]], 26, 20],
  ['gzip, nesmie sa pripočítať dekódovaná veľkosť', {'cOnTeNt-EnCoDiNg': 'gzip'}, [[3000, 40], [500, 0]], 40, 3500],
  ['gzip, záporná dĺžka nezníži predošlý kus', {'Content-Encoding': 'gzip'}, [[10, 4], [-1, 2], [2, -1]], 6, 12],
  ['nečíselná a nekonečná dĺžka', {}, [[10, 4], ['5', Infinity]], 10, 10],
  ['br bez známej wire dĺžky', {'content-encoding': 'br'}, [[200, 0]], 0, 200],
  ['iba hlavičky', {'Content-Length': '10000'}, [], 0, 0],
]) {
  test(`prerušená odpoveď: ${name}`, () => {
    const {meter, tab} = fixture(), send = tab();
    start(send, {headers, type: 'Document', status: 503});
    for (const [dataLength, encodedDataLength] of chunks) send('dataReceived', {dataLength, encodedDataLength});
    send('loadingFailed', {canceled: true});
    const snap = meter.snapshot();
    for (const c of [snap.c, snap.endpoints['page fixture.invalid']]) {
      assert.equal(c.failed, 1);
      assert.equal(c.failed_rx, 100 + wire);
      assert.equal(c.rx, 100 + wire);
      assert.equal(c.page_rx, 100 + wire);
      assert.equal(c.body_wire ?? 0, wire);
      assert.equal(c.body ?? 0, decoded);
    }
  });
}

test('dokončená 404 so zápornou dĺžkou nezníži už prijaté bajty', () => {
  const {meter, tab} = fixture(), send = tab();
  start(send, {type: 'Document'});
  send('loadingFinished', {encodedDataLength: 100});
  start(send, {type: 'Document', status: 404});
  send('loadingFinished', {encodedDataLength: -1});
  const snap = meter.snapshot();
  for (const c of [snap.c, snap.endpoints['page fixture.invalid']]) {
    assert.equal(c.rx, 100);
    assert.equal(c.page_rx, 100);
    assert.equal(c.failed, 1);
    assert.equal(c.failed_rx ?? 0, 0);
  }
});

test('prerušený gzip bez známej sieťovej dĺžky zachová len dekódované telo', () => {
  const {meter, tab} = fixture(), send = tab();
  start(send, {encodedDataLength: 0, headers: {'Content-Encoding': 'gzip'}});
  send('dataReceived', {dataLength: 10, encodedDataLength: -1});
  send('loadingFailed');
  const snap = meter.snapshot();
  for (const c of [snap.c, snap.endpoints['api fixture.invalid']]) {
    assert.equal(c.rx ?? 0, 0);
    assert.equal(c.failed_rx ?? 0, 0);
    assert.equal(c.body_wire ?? 0, 0);
    assert.equal(c.body, 10);
  }
});

test('interný prenos zachová aj zlomkový podiel bez záporných prírastkov', () => {
  const {meter} = fixture();
  meter.internal(1, 20, 7.5);
  meter.internal(0, -1, -1);
  assert.deepEqual(meter.snapshot().c, {internal_items: 1, internal_bytes: 20, internal_wire: 7.5});
});

for (const first of ['loadingFailed', 'loadingFinished']) {
  test(`${first} uzatvorí požiadavku práve raz`, () => {
    const {meter, tab} = fixture(), send = tab();
    start(send);
    send('dataReceived', {dataLength: 11, encodedDataLength: 0});
    send(first, {encodedDataLength: 120});
    const before = meter.snapshot();
    send('loadingFailed');
    send('dataReceived', {dataLength: 999, encodedDataLength: 999});
    send('loadingFinished', {encodedDataLength: 999});
    assert.deepEqual(meter.snapshot(), before);
    const failed = first === 'loadingFailed';
    assert.equal(before.c.failed ?? 0, failed ? 1 : 0);
    assert.equal(before.c.rx, failed ? 111 : 120);
    assert.equal(before.c.body_wire, failed ? 11 : 20);
    assert.equal(before.c.body, 11);
    assert.equal(before.c.page_rx, undefined);
  });
}

test('prerušenie pred odpoveďou a dáta z cache nevytvoria prenos', () => {
  const {meter, tab} = fixture(), send = tab();
  send('requestWillBeSent', {request: {url: 'https://fixture.invalid/a'}});
  send('loadingFailed');
  start(send, {fromDiskCache: true, encodedDataLength: 0});
  send('dataReceived', {dataLength: 500, encodedDataLength: 0});
  send('loadingFailed');
  const {c} = meter.snapshot();
  assert.equal(c.failed, 2);
  assert.equal(c.rx ?? 0, 0);
  assert.equal(c.body ?? 0, 0);
});

test('záporná dĺžka presmerovania neodčíta bajty pred prerušením cieľovej odpovede', () => {
  const {meter, tab} = fixture(), send = tab();
  send('requestWillBeSent', {type: 'Document', request: {url: 'https://first.invalid/'}});
  send('requestWillBeSent', {type: 'Document', request: {url: 'https://second.invalid/'},
    redirectResponse: {status: 302, encodedDataLength: 40}});
  send('requestWillBeSent', {type: 'Document', request: {url: 'https://final.invalid/'},
    redirectResponse: {status: 302, encodedDataLength: -1}});
  send('responseReceived', {response: {status: 200, encodedDataLength: 100}});
  send('dataReceived', {dataLength: 7, encodedDataLength: 0});
  send('loadingFailed', {canceled: true});
  const {c, endpoints} = meter.snapshot();
  assert.equal(c.rx, 147);
  assert.equal(c.page_rx, 147);
  assert.equal(c.failed_rx, 107);
  assert.equal(endpoints['page first.invalid'].rx, 40);
  assert.equal(endpoints['page second.invalid'].rx ?? 0, 0);
  assert.equal(endpoints['page second.invalid'].page_rx ?? 0, 0);
  assert.equal(endpoints['page final.invalid'].failed_rx, 107);
});

test('rovnaké ID v dvoch kartách a plochej child relácii nezmieša odpovede', () => {
  const {meter, tab} = fixture(), a = tab(), b = tab();
  start(a);
  start(b, {type: 'Document'});
  a('dataReceived', {dataLength: 30, encodedDataLength: 30});
  a('loadingFailed', {}, 'worker');
  a('loadingFinished', {encodedDataLength: 130});
  b('dataReceived', {dataLength: 5, encodedDataLength: 0});
  b('loadingFailed');
  const {c} = meter.snapshot();
  assert.equal(c.failed, 1);
  assert.equal(c.rx, 235);
  assert.equal(c.page_rx, 105);
  assert.equal(c.failed_rx, 105);
});

test('HTTP bez platného requestId nevytvorí požiadavku ani nepriradí cudzie bajty', () => {
  const {meter, tab} = fixture(), send = tab();
  start(send);
  const before = meter.snapshot();
  for (const requestId of [undefined, null, '', '  ', 1]) {
    send('requestWillBeSent', {requestId, request: {url: 'https://other.invalid/'}});
    send('dataReceived', {requestId, dataLength: 10, encodedDataLength: 10});
    send('loadingFinished', {requestId, encodedDataLength: 40});
  }
  assert.deepEqual(meter.snapshot(), before);
  send('loadingFinished', {encodedDataLength: 100});
  assert.equal(meter.snapshot().c.rx, 100);
});

test('WebSocket bez requestId sa nemeria, ale ResourceLedger stále zastaví zber', async () => {
  const s = new EventEmitter();
  s.send = async method => method === 'Page.getFrameTree' ? {frameTree: {frame: {id: 'main'}}} : {};
  const {meter, tab} = fixture();
  tab(s);
  const ledger = await new ResourceLedger().attach(s);
  assert.equal(ledger.ready, true);
  s.emit('Network.webSocketCreated', {url: 'wss://unknown.invalid/'});
  s.emit('Network.webSocketFrameReceived', {response: {opcode: 1, payloadData: 'abc'}});
  assert.equal(ledger.incomplete, 'uncontrolled_websocket');
  assert.equal(ledger.ws.frames_rx, 1);
  assert.deepEqual(meter.snapshot().c, {});
});

test('WebSocket s vlastným ID v child relácii nevytvorí prenos karty', () => {
  const {meter, tab} = fixture(), send = tab();
  send('webSocketCreated', {requestId: 'other', url: 'wss://worker.invalid/'}, 'worker');
  send('webSocketFrameReceived', {requestId: 'other', response: {opcode: 1, payloadData: 'abc'}}, 'worker');
  send('webSocketFrameSent', {requestId: 'other', response: {opcode: 1, payloadData: 'ok'}}, 'worker');
  assert.deepEqual(meter.snapshot().c, {});
});

test('zatvorenie WebSocketu karty neovplyvní rovnaké ID druhej karty', () => {
  const {meter, tab} = fixture(), a = tab(), b = tab();
  a('webSocketCreated', {url: 'wss://first.invalid/'}, null);
  b('webSocketCreated', {url: 'wss://second.invalid/'}, null);
  a('webSocketFrameReceived', {response: {opcode: 1, payloadData: 'abc'}}, null);
  a('webSocketClosed', {}, null);
  a('webSocketFrameSent', {response: {opcode: 1, payloadData: 'late'}}, null);
  b('webSocketFrameSent', {response: {opcode: 1, payloadData: 'ok'}}, null);
  const {c, endpoints} = meter.snapshot();
  assert.deepEqual(c, {ws_rx: 5, ws_tx: 8, ws_frames: 2});
  assert.deepEqual(endpoints, {
    'ws first.invalid': {ws_rx: 5, ws_frames: 1},
    'ws second.invalid': {ws_tx: 8, ws_frames: 1},
  });
});

for (const [event, data] of [
  ['webSocketCreated', {url: 'wss://worker.invalid/'}],
  ['webSocketFrameReceived', {response: {opcode: 1, payloadData: 'worker'}}],
  ['webSocketFrameSent', {response: {opcode: 1, payloadData: 'worker'}}],
  ['webSocketClosed', {}],
]) {
  test(`child relácia s rovnakým ID neovplyvní WebSocket karty: ${event}`, () => {
    const {meter, tab} = fixture(), send = tab();
    send('webSocketCreated', {url: 'wss://page.invalid/'});
    send(event, data, 'worker');
    send('webSocketFrameReceived', {response: {opcode: 1, payloadData: 'abc'}});
    send('webSocketFrameSent', {response: {opcode: 1, payloadData: 'ok'}});
    const {c, endpoints} = meter.snapshot();
    assert.deepEqual(c, {ws_rx: 5, ws_tx: 8, ws_frames: 2});
    assert.deepEqual(endpoints, {'ws page.invalid': c});
  });
}
