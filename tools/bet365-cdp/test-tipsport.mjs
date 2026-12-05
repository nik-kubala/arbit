// Verejný offline vstup pre Tipsport. Žiadny transport tohto testu neotvorí Chrome ani sieť.
import assert from 'node:assert/strict';
import {TipsportCollector} from './tipsport.mjs';
import './test-tipsport-gateway.mjs';
import './test-tipsport-plan.mjs';
import './test-tipsport-schedule.mjs';
import './test-tipsport-exact.mjs';

let at = 1000, attempts = 0;
const markers = [];
const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
  off: () => false, load: () => ({}), save() {}, cfg: {},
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
console.log('Tipsport: vrstvy zdieľajú zákaz aj rozpočet.');
