// Bez Chrome, API kľúčov a sieťových požiadaviek: node extension/tests.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';

// Kompresiu poskytuje Chrome; tu overujeme iba riadenie uploadu.
class Blob { constructor(parts) { this.parts = parts; } stream() { return { pipeThrough: () => this.parts }; } }
class CompressionStream {}
class Response { constructor(parts) { this.parts = parts; } async arrayBuffer() { return this.parts; } }

const injectSource = await fs.readFile(new URL('./inject.js', import.meta.url), 'utf8');
const backgroundSource = await fs.readFile(new URL('./background.js', import.meta.url), 'utf8');
const settle = async () => { for (let i = 0; i < 80; i++) await Promise.resolve(); };

function collector(site = 'nike', respond = async () => ({})) {
  let now = 1_000_000;
  const listeners = [], calls = [], storage = new Map();
  const window = {
    fetch: async (url, init) => {
      calls.push({ url, at: now });
      const data = await respond(url, init);
      const status = data?.status || 200;
      return { status, ok: status === 200, json: async () => data,
        clone: () => ({ text: async () => JSON.stringify(data) }) };
    },
    addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); },
    postMessage: () => {}, WebSocket: class {},
  };
  const context = vm.createContext({ window, URL, Blob,
    location: { hostname: `${site}.sk`, origin: `https://${site}.sk`, href: `https://${site}.sk/` },
    XMLHttpRequest: class { open() {} send() {} },
    localStorage: { getItem: (k) => storage.get(k), setItem: (k, v) => storage.set(k, v) },
    Date: class extends Date { constructor(...args) { super(...(args.length ? args : [now])); } static now() { return now; } },
    setTimeout: () => {}, setInterval: () => {},
  });
  vm.runInContext(injectSource.replace(/\}\)\(\);\s*$/, `
    window.test = { details, detailDue, fetchDetail, roundFortuna, getJ, wake,
      setWanted: (ids) => WANTED = ids, setHot: (ids) => HOT = ids,
      setConfig: (cfg) => Object.assign(CFG, cfg) };
  })();`), context);
  return { ...window.test, calls,
    advance: async (ms) => { now += ms; window.test.wake(); await settle(); },
  };
}

// Celá Niké slučka: pri roundSec=120 sa prioritný detail obnoví už po 20 s (10. 11.: bolo 30 s).
const nike = collector();
nike.setWanted(['match']);
for (let i = 0; i < 60; i++) await nike.advance(1000);
const nikeDetails = nike.calls.filter((c) => c.url.includes('/extended/'));
assert.ok(nikeDetails.length >= 2);
assert.ok(nikeDetails[1].at - nikeDetails[0].at >= 20000);
assert.ok(nikeDetails[1].at - nikeDetails[0].at <= 22000);
const lists = nike.calls.filter((c) => c.url.includes('/search/'));
assert.ok(lists.length > 0);
assert.equal(new Set(lists.map((c) => c.url)).size, lists.length,
  'rýchlejšia slučka nesmie opakovať zoznam pred roundSec');

// Rozbehnutý detail sa zdieľa; čerstvosť vzniká až po úspešnej odpovedi.
const shared = collector('tipsport');
let resolveDetail, count = 0;
const pending = () => { count++; return new Promise((r) => resolveDetail = r); };
const one = shared.fetchDetail('x', pending);
const two = shared.fetchDetail('x', pending);
assert.equal(one, two);
await settle();
assert.equal(count, 1);
assert.equal(shared.detailDue('x', 0), false);
await shared.advance(20000);
resolveDetail({});
await one;
assert.equal(shared.detailDue('x', 30000), false);
await shared.advance(30000);
assert.equal(shared.detailDue('x', 30000), true);

// Chyba nepovažuje kurz za čerstvý; krátka pauza bráni nekonečným retry.
await shared.fetchDetail('failed', async () => null);
assert.equal(shared.detailDue('failed', 30000), false);
await shared.advance(5000);
assert.equal(shared.detailDue('failed', 30000), true);
await assert.rejects(shared.fetchDetail('throw', async () => { throw Error('offline'); }));
await shared.advance(5000);
assert.equal(shared.detailDue('throw', 30000), true);

// Fortuna detail v bežnom aj doplnkovom výbere: iba jeden request.
const fortuna = collector('tipsport', async (url) => url.includes('/sport/ufo:sprt:00/')
  ? { fixtures: [{ id: 'fixture', startDatetime: 4_600_000, kind: 'PREMATCH' }] }
  : {});
fortuna.setConfig({ rps: 10 });
fortuna.setWanted(['fixture']);
async function drive(h, task) {
  let done = false;
  task.finally(() => done = true);
  for (let i = 0; i < 1000 && !done; i++) await h.advance(100);
  assert.ok(done, 'požiadavky sa musia dokončiť');
  await task;
}
await drive(fortuna, fortuna.roundFortuna());
await drive(fortuna, fortuna.roundFortuna());
assert.equal(fortuna.calls.filter((c) => c.url.includes('/fixture/fixture/markets')).length, 1);
assert.equal(fortuna.calls.filter((c) => c.url.includes('/markets/overview')).length, 1);
assert.equal(fortuna.detailDue('fixture', 120000), false);

// Po 403 sa ani požiadavka už čakajúca v pace fronte nesmie odoslať.
const blocked = collector('tipsport', async () => ({ status: 403 }));
const blockedOne = blocked.getJ('/first'), blockedTwo = blocked.getJ('/second');
await settle();
await blocked.advance(2000);
await Promise.all([blockedOne, blockedTwo]);
assert.equal(blocked.calls.length, 1);

// Tipsport: otvorená karta sama nespustí plošný zber.
const tipsport = collector('tipsport');
await tipsport.advance(180000);
assert.equal(tipsport.calls.length, 0);

// Upload: zámok platí aj počas asynchrónneho čítania nastavení.
let getCount = 0, releaseStorage;
const intervals = [], uploads = [];
const chrome = {
  storage: { local: {
    get: async () => { getCount++; return { server: 'https://scanner.test', token: 'test' }; },
    set: () => {},
  } },
  tabs: { sendMessage: async () => {}, query: async () => [] },
  runtime: { onMessage: { addListener: (fn) => chrome.receive = fn },
    onInstalled: { addListener: () => {} }, getURL: (f) => f },
};
const bg = vm.createContext({ chrome, setTimeout: () => {}, setInterval: () => {}, Blob, Response, CompressionStream,
  fetch: async (url) => {
    if (url.endsWith('/api/ingest')) { uploads.push(url); return { ok: true }; }
    if (url.endsWith('/api/ingest-wanted')) return { ok: false };
    throw Error('local asset unavailable');
  },
  setInterval: (fn, ms) => intervals.push({ fn, ms }),
});
chrome.storage.session={get:async()=>({}),set:async()=>{}};
bg.self=bg;
const runnerSource=await fs.readFile(new URL('./bet365-runner.js',import.meta.url),'utf8');
bg.importScripts=()=>vm.runInContext(runnerSource,bg);
vm.runInContext(backgroundSource + '\nglobalThis.test = { flush, stats, queued: () => queue.length };', bg);
await settle();
chrome.storage.local.get = () => {
  getCount++;
  return new Promise((r) => releaseStorage = r);
};
getCount = 0;
chrome.receive({ type: 'capture', url: 'https://nike.sk/test', data: {} }, {}, () => {});
const firstFlush = bg.test.flush();
await bg.test.flush();
assert.equal(getCount, 1);
releaseStorage({ server: 'https://scanner.test', token: 'test' });
await firstFlush;
assert.equal(uploads.length, 1);
assert.equal(bg.test.queued(), 0);
assert.ok(intervals.some(({ fn, ms }) => fn === bg.test.flush && ms === 250));

// Tipsport odpoveď spustí upload bez čakania na interval.
chrome.storage.local.get = async () => ({ server: 'https://scanner.test', token: 'test' });
chrome.receive({ type: 'capture', url: 'https://tipsport.sk/rest/offer/v3/matches/123', data: {} }, {}, () => {});
// Počkáme aj na kompresiu, ktorá používa asynchrónny stream.
for (let i = 0; i < 100 && bg.test.stats.sent < 2; i++)
  await new Promise((r) => setTimeout(r, 5));
assert.equal(bg.test.stats.sent, 2);
console.log('OK: plánovanie 30 s, intervaly zoznamov, zdieľanie detailov, retry, 403, Tipsport a upload.');
