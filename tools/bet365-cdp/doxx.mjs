// Samostatný zberač DOXXbetu (prematch) – rovnaké verejné dáta a tvar odosielania ako rozšírenie (extension/inject.js, roundDoxx).
// Požiadavky vykoná OTVORENÁ STRÁNKA doxxbet.sk, plánuje ich tento program. DOXXbet je citlivý: 8. 11. 2026 blokoval (403) už pri ~1,9 požiadavky/s,
// preto PEVNÝ strop 1,2/s, vždy len jedna požiadavka naraz, pri 403/429 zber 30 min STOJÍ a tempo klesne na 75 % (najmenej 0,5/s).
// Nesmie bežať súčasne so zberom DOXXbetu v rozšírení na tej istej adrese (spolu by to bolo nad stropom).
import {NikeCollector} from './nike.mjs';
export const DOXX_ORIGIN = 'https://www.doxxbet.sk';
export const DOXX_HOME = DOXX_ORIGIN + '/sk/sportove-tipovanie-online';
const SPORTS = new Set([1, 4, 5, 23]);          // futbal, hokej, tenis, volejbal (BetradarSportID)
const DETAIL_TYPES = new Set(['uf:16', 'uf:18', 'uf:29', 'uf:68']);
const CT_F = ['EventID', 'EventName', 'EventDate', 'BetradarSportID', 'EventChanceTypeID', 'ChanceTypeID', 'ChanceTypeName', 'EventChanceTypeStatus', 'LiveBetting', 'ParamLimit'];
const OD_F = ['EventChanceTypeID', 'TipType', 'OddsRate', 'Status'];
const pick = (o, keys) => { const r = {}; for (const k of keys) if (o && o[k] !== undefined) r[k] = o[k]; return r; };
const req = (path, body) => JSON.stringify({p: path, b: body});         // jedna požiadavka ako text (základná trieda pracuje s „cestou“)
export const listReq = date => req('/offer/GetOfferList', {sportEvent: -1, sport: -1, region: -1, leaugeCup: -1, live: 0, date, top: 0});
export const detailReq = id => req('/offer/GetOfferEventDetail', {eventId: Number(id)});
const ymd = d => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');

export function trimDoxx(d) {       // zhodné s inject.js
  if (!d || !d.EventChanceTypes) return d;
  const detail = !!(d.Event && typeof d.Event === 'object');
  let cts = Array.isArray(d.EventChanceTypes) ? d.EventChanceTypes : Object.values(d.EventChanceTypes);
  cts = cts.filter(c => c && (detail ? (c.ChanceTypeName === 'Výsledok' || DETAIL_TYPES.has(c.ChanceTypeID)) : (SPORTS.has(c.BetradarSportID) && c.ChanceTypeName === 'Výsledok'))).map(c => pick(c, CT_F));
  const ids = new Set(cts.map(c => c.EventChanceTypeID));
  const odds = (Array.isArray(d.Odds) ? d.Odds : Object.values(d.Odds || {})).filter(o => o && ids.has(o.EventChanceTypeID)).map(o => pick(o, OD_F));
  return detail ? {Event: {EventID: d.Event.EventID}, EventChanceTypes: cts, Odds: odds} : {EventChanceTypes: cts, Odds: odds};
}
export const fetchExpression = r => { const {p, b} = JSON.parse(r); return `(async () => { try {
  if (!/(^|\\.)doxxbet\\.sk$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(p)}, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: ${JSON.stringify(JSON.stringify(b))}, credentials: 'include', signal: AbortSignal.timeout(25000)});
  if (!r.ok) return JSON.stringify({s: r.status});
  const t = await r.text();
  return t.length > 12e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`; };

export class DoxxCollector extends NikeCollector {
  get site() { return 'doxxbet'; }
  get label() { return 'DOXXbet'; }
  get origin() { return DOXX_ORIGIN; }
  get maxRps() { return 1.2; }
  get minCap() { return 0.5; }
  get hotSec() { return 10; }
  get nearSec() { return 30; }
  get K() { return 1; }                              // nikdy dve požiadavky naraz
  expr(r) { return fetchExpression(r); }
  full(r) { return DOXX_ORIGIN + JSON.parse(r).p; }
  body(r) { return JSON.parse(r).b; }
  trim(r, data) { return trimDoxx(data); }
  detailPath(id) { return detailReq(id); }
  opts(c) { return {rps: c.doxx_rps || 1.2, roundSec: c.doxx_round_sec || 30, hours: c.doxx_hours}; }
  constructor(d) { super(d); this.farAt = 0; this.lock = Promise.resolve(); }
  get(r) {                                           // zámok: ďalšia požiadavka začne až po odpovedi predošlej
    const run = this.lock.then(() => super.get(r));
    this.lock = run.catch(() => {});
    return run;
  }
  async lists() {
    let events = 0;
    const count = d => new Set((d && d.EventChanceTypes || []).map(c => c.EventID)).size;
    for (const date of ['TD', 'TM']) { const d = await this.get(listReq(date)); if (d) { this.stat.lists++; events += count(d); } }
    // zoznam po zajtrajšku: jedna požiadavka raz za 5 min, len pri horizonte nad 48 h
    if (this.hours > 48 && this.d.now() - this.farAt >= 300) {
      this.farAt = this.d.now();
      const d2 = new Date(this.d.now() * 1000); d2.setHours(0, 0, 0, 0); d2.setDate(d2.getDate() + 2);
      if (await this.get(listReq(ymd(d2)))) this.stat.lists++;
    }
    this.stat.events = events;
  }
}
