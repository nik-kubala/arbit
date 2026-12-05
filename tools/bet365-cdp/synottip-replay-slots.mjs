// Offline: časové sloty skutočného AdaptiveRate bez prehliadača, siete alebo zápisu stavu.
import {readFileSync} from 'node:fs';
import {AdaptiveRate} from './adaptive-rate.mjs';

const cfg = JSON.parse(readFileSync(new URL('../../deploy/automat/prematch.json', import.meta.url)));
let now = 0;
const d = {cfg, now: () => now, sleep: async ms => { now += ms / 1000; }, load: () => ({adaptive_rate: {current: 0.6}})};
const rate = new AdaptiveRate(d, 'synottip', cfg.synottip_rps, 1, 1);
const slots = [];
for (let i = 0; i < 30; i++) {
  if (!await rate.pace(() => false)) break;
  slots.push(now);
  rate.observe(now, 'ok', 'refresh');
}
console.log(JSON.stringify({desired: cfg.synottip_hard_max_rps, initial: rate.initial, hard: rate.hard, current: rate.current, slots}));
