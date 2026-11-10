// node extension/test-fill.mjs – doplňanie starých kurzov: Chrome obnovuje zápasy zo zoznamu `*_fill`, čerstvé PS vynechá.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
const source = await fs.readFile(new URL('./inject.js', import.meta.url), 'utf8');
function tab(site, host) {
  let now = 1_000_000; const calls = [], listeners = [];
  const window = { fetch: async (url, init) => { calls.push({ url: String(url), body: init && init.body, at: now });
      return { status: 200, ok: true, json: async () => ({}), clone: () => ({ text: async () => '{}' }) }; },
    addEventListener: (t, fn) => { if (t === 'message') listeners.push(fn); }, postMessage: () => {}, WebSocket: class {} };
  const ctx = { window, URL, location: { hostname: host, origin: 'https://' + host, href: 'https://' + host + '/' },
    XMLHttpRequest: class { open() {} send() {} }, Date: class extends Date { static now() { return now; } },
    localStorage: { getItem: () => null, setItem: () => {} }, setInterval: () => {}, setTimeout: () => {} };
  vm.runInNewContext(source.replace(/\}\)\(\);\s*$/, 'window.test={wake};})();'), ctx);
  const msg = (data) => { for (const fn of listeners) fn({ source: window, data }); };
  const advance = async (ms) => { for (let t = 0; t < ms; t += 1000) { now += 1000; window.test.wake(); for (let i = 0; i < 80; i++) await Promise.resolve(); } };
  return { calls, msg, advance };
}
// DOXXbet: detail len pre zápasy zo zoznamu doxxbet_fill, nie pre čerstvé; po fill_sec znova
{
  const t = tab('doxxbet', 'www.doxxbet.sk');
  t.msg({ __surebetCfg: { collect: true, rps: 3, roundSec: 120 } });
  for (let i = 0; i < 4; i++) {      // server posiela plán každých ~15 s (po 30 s bez plánu sa doplňanie zastaví)
    t.msg({ __surebetHybrid: { enabled: true, doxxbet_fill: ['101', '102'], doxxbet_fresh: ['103'], fill_sec: 20 } });
    await t.advance(10_000);
  }
  const ids = t.calls.filter((c) => c.url.includes('GetOfferEventDetail')).map((c) => JSON.parse(c.body).eventId);
  assert.ok(ids.includes(101) && ids.includes(102), 'doplňané zápasy sa obnovujú: ' + ids);
  assert.ok(!ids.includes(103), 'čerstvé PS sa nesťahuje');
  assert.ok(ids.filter((x) => x === 101).length >= 2, 'obnova sa opakuje po fill_sec');
}
// Fortuna: rovnaké pravidlo, iné pole
{
  const t = tab('fortuna', 'www.ifortuna.sk');
  t.msg({ __surebetCfg: { collect: true, rps: 5, roundSec: 120 } });
  t.msg({ __surebetHybrid: { enabled: true, fortuna_fill: ['ufo:mtch:a'], doxxbet_fill: ['ufo:mtch:zle'], fill_sec: 20 } });
  await t.advance(30_000);
  const d = t.calls.filter((c) => c.url.includes('/fixture/')).map((c) => decodeURIComponent(c.url));
  assert.ok(d.some((u) => u.includes('ufo:mtch:a')), 'Fortuna doplňa svoj zoznam');
  assert.ok(!d.some((u) => u.includes('zle')), 'cudzí zoznam sa nepoužije');
}
// Bez hybridu (alebo po výpadku plánu 30 s) sa nič navyše nesťahuje
{
  const t = tab('doxxbet', 'www.doxxbet.sk');
  t.msg({ __surebetCfg: { collect: true, rps: 3, roundSec: 120 } });
  t.msg({ __surebetHybrid: { enabled: false, doxxbet_fill: ['201'] } });
  await t.advance(20_000);
  assert.ok(!t.calls.some((c) => c.body && String(c.body).includes('201')), 'bez hybridu žiadne doplňanie');
}
console.log('OK: doplňanie starých kurzov (Fortuna, DOXXbet).');
