// node extension/test-doxx-far.mjs – DOXXbet: zoznam po zajtrajšku (dátum yyyy-mm-dd), raz za 5 min, len pri dlhom horizonte.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
const source = await fs.readFile(new URL('./inject.js', import.meta.url), 'utf8');
function tab(cfg) {
  let now = Date.UTC(2026, 10, 10, 12, 0, 0); const calls = [], listeners = [];
  const window = { fetch: async (url, init) => { calls.push({ url: String(url), body: init && init.body, at: now });
      return { status: 200, ok: true, json: async () => ({}), clone: () => ({ text: async () => '{}' }) }; },
    addEventListener: (t, fn) => { if (t === 'message') listeners.push(fn); }, postMessage: () => {}, WebSocket: class {} };
  const ctx = { window, URL, location: { hostname: 'www.doxxbet.sk', origin: 'https://www.doxxbet.sk', href: 'https://www.doxxbet.sk/' },
    XMLHttpRequest: class { open() {} send() {} }, Date: class extends Date { constructor(...a) { super(...(a.length ? a : [now])); } static now() { return now; } },
    localStorage: { getItem: () => null, setItem: () => {} }, setInterval: () => {}, setTimeout: () => {} };
  vm.runInNewContext(source.replace(/\}\)\(\);\s*$/, 'window.test={wake};})();'), ctx);
  for (const fn of listeners) fn({ source: window, data: { __surebetCfg: cfg } });
  const advance = async (ms) => { for (let t = 0; t < ms; t += 1000) { now += 1000; window.test.wake(); for (let i = 0; i < 80; i++) await Promise.resolve(); } };
  return { calls, advance };
}
const lists = (t) => t.calls.filter((c) => c.url.includes('GetOfferList')).map((c) => JSON.parse(c.body).date);
{
  const t = tab({ collect: true, rps: 3, roundSec: 120, hours: 32, fortunaHours: 168 });
  await t.advance(30_000);
  const d = lists(t);
  assert.ok(d.includes('TD') && d.includes('TM'), 'TD a TM ostávajú: ' + d);
  assert.ok(d.some((x) => /^\d{4}-\d\d-\d\d$/.test(x) && x !== 'TD'), 'zoznam po zajtrajšku s dátumom: ' + d);
  assert.equal(d.filter((x) => /^\d{4}-/.test(x)).length, 1, 'len raz za 5 min');
  await t.advance(330_000);
  assert.equal(lists(t).filter((x) => /^\d{4}-/.test(x)).length, 2, 'po 5 min znova');
}
{
  const t = tab({ collect: true, rps: 3, roundSec: 120, hours: 32, fortunaHours: 0 });
  await t.advance(30_000);
  assert.ok(!lists(t).some((x) => /^\d{4}-/.test(x)), 'bez dlhého horizontu sa vzdialený zoznam nesťahuje');
}
console.log('OK: DOXXbet zoznam po zajtrajšku.');
