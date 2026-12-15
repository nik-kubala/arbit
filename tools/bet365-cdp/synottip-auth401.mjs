// Len pre odpoveď vlastného fetchu SYNOTtip. Gateway, replay ani plán nie sú vstupom počítadla.
import fs from 'node:fs';
import path from 'node:path';
import {apiPath, INIT_API} from './tipos.mjs';

const WINDOW = 300, LIMIT = 10;
export const initial401State = () => ({version: 1, events: [], pauseUntil: 0, last: null, stopped: false});
const list = 'GetWebStandardEvents', detail = 'GetWebStandardEventExt';
const uuid = /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i;
const isUuid = s => typeof s === 'string' && uuid.test(s);
const integer = n => Number.isSafeInteger(n) && n >= 0;
const time = t => Number.isFinite(t) && t >= 0;
const opName = ep => ep === INIT_API ? 'GetLiveInitData' : ep;
const validScope = s => typeof s === 'string' && /^(?:GetWebStandardEvents:\d{1,10}|GetWebStandardEventExt:\d{1,16}|GetWebStandardCategories|GetLiveInitData)$/.test(s);
export function deniedScope(ep, body) {
  const op = typeof ep === 'string' ? opName(ep) : '';
  const scope = op === list ? `${op}:${body?.CategoryID}` : op === detail ? `${op}:${body?.EventID}` : op;
  if (!validScope(scope)) throw new Error('Neznámy rozsah požiadavky SYNOTtip');
  return scope;
}

function check(s) {
  if (s?.version !== 1 || typeof s.stopped !== 'boolean' || !time(s.pauseUntil) || !Array.isArray(s.events)
      || !s.events.every(e => Array.isArray(e) && e.length === 4 && isUuid(e[0]) && time(e[1]) && validScope(e[2]) && time(e[3]))
      || new Set(s.events.map(e => e[0].toLowerCase())).size !== s.events.length
      || (s.last === null ? s.stopped || s.events.length !== 0 || s.pauseUntil !== 0 :
        !s.last || typeof s.last !== 'object' || Array.isArray(s.last)
        || !time(s.last.at) || !['GetLiveInitData', 'GetWebStandardCategories', list, detail].includes(s.last.operation)
        || s.last.endpoint !== apiPath(s.last.operation === 'GetLiveInitData' ? INIT_API : s.last.operation)
        || ![s.last.category,s.last.skip,s.last.top].every(v => v === null || integer(v))
        || ![null,'full','F2'].includes(s.last.mode) || !integer(s.last.game_ids)
        || Object.keys(s.last).some(k => !['at','endpoint','operation','category','skip','top','mode','game_ids'].includes(k)))
      || (s.events.length >= LIMIT && !s.stopped)) throw new Error('Neplatný stav synottip-auth401 – zber nepovolený');
  return s;
}

export class SynottipAuth401 {
  // Jeden zapisovač na zdroj: inštancia patrí slučke zdroja, nie karte ani čakateľovi na detail.
  constructor(file, now) {
    this.file = file; this.now = now;
    // Chýbajúci súbor pri reštarte nie je dôkaz prvého nasadenia. Prázdny stav zakladá operátor raz, bez prepísania.
    this.s = check(JSON.parse(fs.readFileSync(file, 'utf8')));
  }
  get stopped() { return this.s.stopped || this.storageError === true; }
  get paused() { return this.now() < this.s.pauseUntil; }
  held(ep, body) {
    const key = deniedScope(ep, body), n = this.now();
    return this.s.events.some(e => e[2] === key && e[3] > n);
  }
  scope(ep, body) { return deniedScope(ep, body); }
  snapshot() {
    const cutoff = this.now() - WINDOW;
    const times = this.s.events.map(e => e[1]).filter(t => t > cutoff);
    const {stopped, last, pauseUntil} = this.s;
    return {times, count: times.length, remaining: Math.max(0, LIMIT - times.length), stopped, last,
      storage_error: this.storageError === true, paused_until: this.paused ? pauseUntil : null};
  }
  record(obs, retry, cadence = 15) {
    if (!obs || typeof obs !== 'object') throw new Error('Neplatný pôvod pozorovania SYNOTtip 401');
    const {id, at, status, scope, operation, category, skip, top, mode, game_ids} = obs;
    const n = this.now();
    if (status !== 401 || !isUuid(id) || !time(at) || at > n || !time(retry)
        || !time(cadence) || !validScope(scope) || scope.split(':')[0] !== operation) throw new Error('Neplatný pôvod pozorovania SYNOTtip 401');
    const idNorm = id.toLowerCase();
    if (this.s.events.some(e => e[0].toLowerCase() === idNorm) && at > n - WINDOW) return 'duplicate';
    if (at <= n - WINDOW) return 'expired';
    const events = this.s.events.filter(e => e[1] > n - WINDOW);
    events.push([idNorm, at, scope, at + Math.min(WINDOW, cadence)]);
    const stop = !this.stopped && events.length >= LIMIT;
    const last = {at, operation, endpoint: apiPath(operation === 'GetLiveInitData' ? INIT_API : operation),
      category: integer(category) ? category : null, skip: integer(skip) ? skip : null, top: integer(top) ? top : null,
      mode: ['full','F2'].includes(mode) ? mode : null, game_ids: integer(game_ids) ? game_ids : 0};
    const s = {...this.s, events,
      stopped: this.stopped || stop, pauseUntil: Math.max(this.s.pauseUntil, at + retry),
      last: !this.s.last || this.s.last.at <= at ? last : this.s.last};
    // Potvrdenie až po fsync dát, rename aj fsync adresára. Chybný zápis nesmie viesť k ďalšiemu fetchu.
    const tmp = `${this.file}.${process.pid}.tmp`;
    try {
      const out = fs.openSync(tmp, 'w', 0o600);
      try { fs.writeFileSync(out, JSON.stringify(s)); fs.fsyncSync(out); } finally { fs.closeSync(out); }
      fs.renameSync(tmp, this.file);
      const fd = fs.openSync(path.dirname(this.file), 'r');
      try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
    } catch (e) { this.storageError = true; throw e; }
    this.s = s;
    return stop ? 'stop' : 'observe';
  }
}
