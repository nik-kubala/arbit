// Deterministický replay udalostí CDP bez prehliadača. Každý requestId patrí jednej karte.
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import test from 'node:test';
import {createMeter} from './traffic.mjs';

function fixture() {
  const meter = createMeter({site: 'fixture', now: () => 1});
  const tab = () => {
    const s = new EventEmitter();
    meter.attach(s);
    return (event, data = {}, sid) => s.emit('Network.' + event, {requestId: 'q', ...data}, sid);
  };
  return {meter, tab};
}

function start(send, {type = 'Fetch', headers = {}, status = 200, ...response} = {}) {
  send('requestWillBeSent', {type, request: {url: 'https://fixture.invalid/data'}});
  send('responseReceived', {response: {encodedDataLength: 100, status, headers, ...response}});
}

for (const [name, headers, chunks, wire, decoded] of [
  ['identity, chýbajúce wire bajty', {'Content-Length': '10000'}, [[3000, 0]], 3000, 3000],
  ['identity, čiastočné wire bajty', {}, [[20, 20], [10, 0]], 30, 30],
  ['oneskorená súhrnná dĺžka', {}, [[20, 0], [10, 30]], 30, 30],
  ['chunked s réžiou', {'Transfer-Encoding': 'chunked'}, [[20, 26]], 26, 20],
  ['gzip, nesmie sa pripočítať dekódovaná veľkosť', {'cOnTeNt-EnCoDiNg': 'gzip'}, [[3000, 40], [500, 0]], 40, 3500],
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
