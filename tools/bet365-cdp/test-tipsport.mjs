// Verejný offline vstup pre Tipsport. Žiadny transport tohto testu neotvorí Chrome ani sieť.
import assert from 'node:assert/strict';
import {TipsportCollector} from './tipsport.mjs';
import './test-tipsport-gateway.mjs';
import './test-tipsport-plan.mjs';
import './test-tipsport-schedule.mjs';
import './test-tipsport-exact.mjs';

let at = 1000, attempts = 0;
const markers = [];
let saved = {};
const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
  off: () => false, load: () => saved, save: patch => Object.assign(saved, patch), cfg: {},
  bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
  evalAsync: async () => { attempts++; return JSON.stringify({s: 429, retry: '3600'}); },
  upload: async item => markers.push(item)};
const col = new TipsportCollector(d);
await col.runDiscovery();
await col.runDetail('8424987');
assert.equal(attempts, 1, 'po odmietnutí nesmie iná vrstva skúsiť ďalší dopyt');
assert.equal(markers.length, 1);
assert.equal(markers[0].data.status, 429);
assert.ok(col.blockedUntil >= 4600, 'požiadavka nesmie skrátiť Retry-After');
assert.deepEqual(saved.last_denial, {received_at: at, operation: 'discovery', method: 'POST',
  path: '/rest/offer/v2/offer', status: 429, retry_after_sec: 3600});
assert.ok(new TipsportCollector(d).blocked(), 'diagnostika nesmie po reštarte odblokovať zdroj');
console.log('Tipsport: vrstvy zdieľajú zákaz aj rozpočet.');

// Presmerovanie API endpointu (údržba/odchod z REST) je dôkaz odmietnutia, nie transientná chyba –
// nesmie sa opakovať ako bežná výpadková požiadavka (precedens Tipos 302 → offline.etipos.sk).
{
  let at2 = 2000;
  const markers2 = [];
  const saved2 = {};
  const d2 = {now: () => at2, sleep: async ms => { at2 += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => saved2, save: patch => Object.assign(saved2, patch), cfg: {},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
    evalAsync: async () => JSON.stringify({s: 'redirect'}),
    upload: async item => markers2.push(item)};
  const col2 = new TipsportCollector(d2);
  const r = await col2.runDiscovery();
  assert.equal(r.outcome, 'denied', 'presmerovanie = odmietnutie prístupu');
  assert.equal(markers2.length, 1);
  assert.equal(markers2[0].data.status, 'redirect');
  assert.equal(saved2.last_denial.status, 'redirect');
  assert.equal(saved2.last_denial.retry_after_sec, null, 'bez Retry-After hlavičky sa nič nedopočítava');
  assert.ok(col2.blocked(), 'po presmerovaní zber nestojí na mieste ani neopakuje dopyt');
  console.log('Tipsport: presmerovanie REST endpointu je odmietnutie, nie sieťová chyba.');
}
