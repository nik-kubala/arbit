// Test stability zberača (bez Chrome a siete): node extension/test-stability.mjs
// Hľadá situácie, keď sa zber "sám zastaví" alebo sa karta nereloaduje.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';

class Blob { constructor(parts) { this.parts = parts; } stream() { return { pipeThrough: () => this.parts }; } }
const injectSource = await fs.readFile(new URL('./inject.js', import.meta.url), 'utf8');
const contentSource = await fs.readFile(new URL('./content.js', import.meta.url), 'utf8');
const settle = async () => { for (let i = 0; i < 80; i++) await Promise.resolve(); };
let failed = 0;
const test = async (name, fn) => {
  try { await fn(); console.log('OK   ', name); }
  catch (e) { failed++; console.log('FAIL ', name, '\n      ', String(e.message).split('\n')[0]); }
};

// Jedna "karta stávkovky". storage = localStorage stránky (prežije reload karty), clock = spoločný čas.
function tab(site, respond, storage = new Map(), clock = { now: 1_000_000 }) {
  const listeners = [], calls = [], posted = [];
  const window = {
    fetch: async (url, init) => {
      calls.push({ url, at: clock.now });
      const data = await respond(url, init, calls.length);
      const status = data?.status || 200;
      return { status, ok: status === 200, json: async () => data, clone: () => ({ text: async () => JSON.stringify(data) }) };
    },
    addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); },
    postMessage: (m) => posted.push(m), WebSocket: class {},
  };
  const context = vm.createContext({ window, URL, Blob,
    location: { hostname: `${site}.sk`, origin: `https://${site}.sk`, href: `https://${site}.sk/` },
    XMLHttpRequest: class { open() {} send() {} },
    localStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v) },
    Date: class extends Date { constructor(...a) { super(...(a.length ? a : [clock.now])); } static now() { return clock.now; } },
    setTimeout: () => {}, setInterval: () => {},
  });
  vm.runInContext(injectSource.replace(/\}\)\(\);\s*$/, `
    window.test = { wake, setWanted: (ids) => WANTED = ids, setHot: (ids) => HOT = ids };
  })();`), context);
  return { calls, posted, storage, clock, setWanted: window.test.setWanted, setHot: window.test.setHot,
    advance: async (ms, step = 1000) => { for (let t = 0; t < ms; t += step) { clock.now += step; window.test.wake(); await settle(); } } };
}
const detailCalls = (t) => t.calls.filter((c) => c.url.includes('/extended/'));

// 1) Požiadavka, na ktorú stávkovka nikdy neodpovie (zaseknuté spojenie), nesmie zastaviť celý zber.
await test('zaseknutá požiadavka nezastaví zber', async () => {
  let hung = false;
  const t = tab('nike', (url) => {
    if (url.includes('/extended/') && !hung) { hung = true; return new Promise(() => {}); }
    return {};
  });
  t.setWanted(['match']);
  await t.advance(300_000);
  assert.ok(detailCalls(t).length >= 3, `po 5 min len ${detailCalls(t).length} detailov (zber visí na zaseknutej požiadavke)`);
});

// 2) Zaseknutý detail horúceho zápasu sa nesmie nikdy "zablokovať" (detailPending).
await test('horúci zápas sa po zaseknutí znova obnoví', async () => {
  let hung = false;
  const t = tab('nike', (url) => {
    if (url.includes('/extended/') && !hung) { hung = true; return new Promise(() => {}); }
    return {};
  });
  t.setHot(['hot1']);
  await t.advance(120_000);
  assert.ok(detailCalls(t).length >= 3, `horúci zápas: len ${detailCalls(t).length} požiadaviek za 2 min`);
});

// 3) Po 403/429 má zber stáť 30 min AJ keď sa karta medzitým obnoví (reload resetuje premenné stránky).
await test('blokovanie 403 prežije reload karty', async () => {
  const storage = new Map(), clock = { now: 1_000_000 };
  const a = tab('doxxbet', (url) => (url.includes('GetOfferList') ? { status: 403 } : {}), storage, clock);
  a.setWanted(['1']);
  await a.advance(30_000);
  assert.ok(a.posted.some((m) => m.url && m.url.includes('__surebet_blocked')), 'blokovanie sa nenahlásilo');
  await a.advance(10 * 60_000);                       // po 10 min sa karta obnoví (F5)
  const b = tab('doxxbet', () => ({}), storage, clock);
  b.setWanted(['1']);
  await b.advance(60_000);
  assert.equal(b.calls.length, 0, `po reloade karty išlo ${b.calls.length} požiadaviek napriek blokovaniu (30 min)`);
});

// 4) Po uplynutí 30 min zber pokračuje.
await test('po 30 min blokovania zber pokračuje', async () => {
  const storage = new Map(), clock = { now: 1_000_000 };
  let once = true;
  const a = tab('doxxbet', (url) => (url.includes('GetOfferList') && once ? (once = false, { status: 429 }) : {}), storage, clock);
  await a.advance(30_000);
  await a.advance(31 * 60_000, 5000);
  const b = tab('doxxbet', () => ({}), storage, clock);
  await b.advance(60_000);
  assert.ok(b.calls.length > 0, 'zber sa po 30 min nerozbehol');
});

// 5) Reload karty (content.js): časovanie a zamerané karty.
function contentRun({ reloadSec, collect, visible, focus, readyState = 'complete', bodyText = '' }) {
  const timers = []; let reloads = 0; const msgListeners = [];
  const context = vm.createContext({
    window: { addEventListener: () => {}, postMessage: () => {} },
    chrome: { runtime: { sendMessage: () => {}, onMessage: { addListener: (fn) => { msgListeners.push(fn); } } },
      storage: { onChanged: { addListener: () => {} }, local: { get: async () => ({ reloadSec, collect }) } } },
    document: { visibilityState: visible ? 'visible' : 'hidden', hasFocus: () => focus, readyState, body: { innerText: bodyText } },
    location: { hostname: 'www.ifortuna.sk', reload: () => { reloads++; } },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, setInterval: () => {}, performance: { timeOrigin: 1000 },
  });
  vm.runInContext(contentSource, context);
  return { timers, reloads: () => reloads, settle, status: () => { let r; for (const fn of msgListeners) fn({ type: 'refresh-status' }, {}, (x) => { r = x; }); return r; } };
}
// 10. 11. 2026: obnovu kariet riadi budík v background.js (časovač v uspatej karte nebol spoľahlivý); content.js sa už sám
// nereloaduje a len odpovedá na „refresh-status“. (Logika budíka v background.js nemá samostatný test.)
await test('content.js sa sám nereloaduje (obnovu riadi budík na pozadí)', async () => {
  const c = contentRun({ reloadSec: 5, collect: true, visible: false, focus: false });
  await c.settle();
  assert.ok(!c.timers.some((x) => x.ms === 900_000), 'časovač 15 min v content.js nemá byť: ' + c.timers.map((x) => x.ms).join(','));
  assert.equal(c.reloads(), 0);
});
await test('refresh-status: karta v popredí je „focused“, odmietnutie/overenie je „blocked“', async () => {
  const fg = contentRun({ reloadSec: 5, collect: true, visible: true, focus: true });
  await fg.settle();
  assert.equal(fg.status().focused, true);
  assert.equal(fg.status().blocked, false);
  const bg = contentRun({ reloadSec: 5, collect: true, visible: false, focus: false, bodyText: 'Please verify you are human (captcha)' });
  await bg.settle();
  assert.equal(bg.status().focused, false);
  assert.equal(bg.status().blocked, true);
});

console.log(failed ? `\n${failed} test(ov) zlyhalo` : '\nVšetko prešlo');
process.exit(failed ? 1 : 0);
