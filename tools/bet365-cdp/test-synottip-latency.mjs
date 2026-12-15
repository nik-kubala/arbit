// Bez siete. Okno CDP -> TiposCollector -> AdaptiveRate vrátane súbežných detailov.
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {API, SITES, TiposCollector, listBody} from './tipos.mjs';
import {wireTransportTiming} from './transport-timing.mjs';

function world(site = SITES.synottip, saved = {}) {
  let t = 10000, state = {adaptive_rate: {baseline: 621, current: 0.75, ceiling: 1, strikes: 7, limit: 0.9, limitAt: t}, ...saved};
  const col = new TiposCollector({site, networkPaced: true, now: () => t, load: () => state,
    save: patch => { state = {...state, ...patch}; }});
  const session = new EventEmitter(), rate = col.limiter;
  wireTransportTiming({session, col});
  function window(samples, lastOutcome = 'ok') {
    const start = Math.max(t, rate.backoff);
    for (const [requestId, [cat]] of samples.entries()) {
      const url = site.origin + API + (cat === 'detail' ? 'GetWebStandardEventExt' : 'GetWebStandardEvents');
      const postData = cat === 'detail' ? '{"EventID":10}' : cat ? JSON.stringify(listBody(cat, 0, 32, true, 0, 100, false)) : undefined;
      session.emit('Network.requestWillBeSent', {requestId: String(requestId), type: 'Fetch', timestamp: start,
        request: {method: 'POST', url, postData}});
    }
    for (let i = samples.length - 1; i >= 0; i--) {
      t = start + 900 * (samples.length - i) / samples.length;
      const timing = {requestTime: start + 60, sendStart: 0, receiveHeadersEnd: samples[i][1]};
      session.emit('Network.responseReceived', {requestId: String(i), response: {status: 200, timing}});
      rate.observe(start, i ? 'ok' : lastOutcome, 'discovery');
    }
    return rate.backoff - t;
  }
  return {window, rate, state: () => state};
}
const pages = (n, cat, latency) => Array.from({length: n}, () => [cat, latency]);
const normal = [...pages(20, 28, 1500), ...pages(60, 31, 120), ...pages(20, 'detail', 95)];
const w = world();
w.window(normal);
assert.equal(w.rate.paused(), false, 'healthy football must not trip the mixed baseline');
assert.equal(w.rate.lastWindow.request_latency_ms.p95, 1500, 'raw RTT, not a normalized score');
assert.equal(w.rate.lastWindow.queue_wait_ms.p95, 60000);
assert.equal(w.rate.top(), 0.9);
const saved = w.state();
const restarted = world(SITES.synottip, saved);
assert.equal(restarted.rate.baseline, saved.adaptive_rate.baseline);
assert.equal(restarted.rate.top(), 0.9);
assert.equal(restarted.window([...pages(20, 28, 3300), ...pages(480, 31, 90)]), 5, 'minority football slowdown');
assert.deepEqual(restarted.state().synottip_latency, saved.synottip_latency, 'no learning from a braked window');
for (const [cat, ms] of [[28, 3100], [31, 450], ['detail', 1500], [null, 1800]]) {
  assert.equal(world().window(pages(25, cat, ms)), 300, `slow ${cat}`);
}
assert.equal(world().window([...pages(95, 28, 1450), ...pages(5, 31, 500)]), 300, 'minority light slowdown');
assert.equal(world().window([...pages(18, 31, 100), [28, 3200], ['detail', 1700]]), 300, 'mixed tail');
const sparse = world();
sparse.window([...pages(99, 31, 100), [28, 5000]]);
assert.equal(sparse.rate.paused(), false, 'one outlier is not sustained pressure');
const learning = world();
learning.window(pages(25, 31, 220));
assert.equal(world().window(pages(25, 31, 285)), 300);
const learned = world(SITES.synottip, learning.state());
learned.window(pages(25, 31, 285));
assert.equal(learned.rate.paused(), false, 'healthy class EWMA survives restart');
// Aj po reštarte sa na minime smie preučiť iba čisté a zvládnuteľné okno.
for (const [cat, ms] of [[31, 285], [28, 2800]]) {
  const floor = () => world(SITES.synottip, {adaptive_rate: {baseline: 621, current: 0.25, strikes: 7}});
  const r = floor();
  assert.equal(r.window(pages(225, cat, ms)), 300);
  const resumed = world(SITES.synottip, r.state());
  resumed.window(pages(225, cat, ms));
  assert.equal(resumed.rate.paused(), false, `floor recovery for ${cat}`);
  const failed = floor();
  assert.equal(failed.window(pages(225, cat, ms), 'invalid'), 300);
  assert.equal(failed.window(pages(225, cat, ms)), 300, 'no floor learning with an invalid envelope');
}
const overBudget = world(SITES.synottip, {adaptive_rate: {baseline: 621, current: 0.25, strikes: 7}});
assert.equal(overBudget.window([...pages(20, 28, 5000), ...pages(405, 31, 100)]), 300);
assert.equal(overBudget.window(pages(225, 28, 2800)), 300, 'own tail above floor budget must not be learned');
for (const status of [429, 403, 'redirect', 503, 0]) {
  const sent = [], terminal = ![503, 0].includes(status);
  const col = new TiposCollector({site: SITES.synottip, now: () => 10000, networkPaced: true,
    evalAsync: async () => JSON.stringify({s: status, retry: status === 429 ? '3600' : null}),
    upload: async item => sent.push(item)});
  wireTransportTiming({session: new EventEmitter(), col});
  for (let i = 0; i < (terminal ? 1 : 3); i++) await col._issue('GetWebStandardEvents', {CategoryID: '28'}, 'discovery', true);
  if (terminal) {
    assert.equal(col.blockedUntil, status === 429 ? 13600 : 11800);
    assert.equal(sent[0].data.status, status);
  } else {
    assert.equal(col.limiter.backoff, 10005);
    assert.equal(col.limiter.adjustments.at(-1).reason, 'transient_errors');
  }
}
assert.equal(world(SITES.tipos).window(normal), 300, 'Tipos keeps global p95');
// Regresia: neznáma/null trieda v recordTransportTiming ani null request v latencyClass nesmie zhodiť proces.
{
  const wBad = world();
  assert.equal(wBad.rate.latencyClass(null), undefined);
  for (const k of [null, undefined, 'bogus', '__proto__', 'constructor']) {
    wBad.rate.recordTransportTiming(5, 100, k);
  }
  assert.ok(Number.isFinite(wBad.rate.current));
}
// Regresia: nízkovzorková menšinová trieda (5 % = 5 vzoriek/okno) nesmie vyhladovať ani uviaznuť v 5-min slučke na zdravých 200.
{
  const wStarve = world(SITES.synottip, {adaptive_rate: {baseline: 621, current: 0.25, strikes: 7}});
  let pause300Streak = 0;
  for (let i = 0; i < 16; i++) {
    const pause = wStarve.window([...pages(95, 28, 1500), ...pages(5, 31, 280)]);
    if (pause >= 299) pause300Streak++;
    else pause300Streak = 0;
  }
  assert.equal(pause300Streak, 0, 'menšinová trieda lists (5 %) sa musí na minime preučiť cez medziočnovú akumuláciu');
  const wDrift = world(SITES.synottip, {adaptive_rate: {baseline: 621, current: 0.75, strikes: 0}});
  for (let i = 0; i < 16; i++) {
    const fbMs = Math.min(2800, 1500 + i * 90);
    wDrift.window([...pages(5, 28, fbMs), ...pages(95, 31, 120)]);
  }
  assert.equal(wDrift.rate.paused(), false, 'pozvoľný rast 5 % futbalu pri zdravých 200 nesmie uviaznuť v pauze');
}
console.log('SYNOTtip: class latency, interleaving, state, mixed stress and Tipos isolation OK');
