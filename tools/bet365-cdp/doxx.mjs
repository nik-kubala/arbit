// Samostatný zberač DOXXbetu (prematch) – rovnaké verejné dáta a tvar odosielania ako rozšírenie (extension/inject.js, roundDoxx).
// Požiadavky vykoná OTVORENÁ STRÁNKA doxxbet.sk, plánuje ich tento program. DOXXbet je citlivý: 8. 11. 2026 blokoval (403) už pri ~1,9 požiadavky/s,
// preto predvolene 1,2/s (strop 1,5/s cez doxx_rps), vždy len jedna požiadavka naraz, pri 403/429 zber 30 min stojí a tempo klesne na 75 % (najmenej 0,5/s).
// Beží oddelene od zberu DOXXbetu v rozšírení (spolu by to bolo nad stropom).
import {NikeCollector} from './nike.mjs';
export const DOXX_ORIGIN = 'https://www.doxxbet.sk';
export const DOXX_HOME = DOXX_ORIGIN + '/sk/sportove-tipovanie-online';
const SPORTS = new Set([1, 4, 5, 23]);          // futbal, hokej, tenis, volejbal (BetradarSportID)
const DETAIL_TYPES = new Set(['uf:16', 'uf:18', 'uf:29', 'uf:68', 'uf:11', 'uf:60', 'uf:19', 'uf:20', 'uf:202', 'uf:238']);      // 11. 11. 2026: + bez remízy, 1. polčas výsledok, góly domácich / hostí (zhodné so serverom, _DOXX_DETAIL)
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
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', retry: r.headers.get('Retry-After')});
  if (!r.ok) return JSON.stringify({s: r.status, retry: r.headers.get('Retry-After')});
  const t = await r.text();
  return t.length > 12e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`; };

export class DoxxCollector extends NikeCollector {
  get site() { return 'doxxbet'; }
  get label() { return 'DOXXbet'; }
  get origin() { return DOXX_ORIGIN; }
  get rateKey() { return 'doxx'; }
  get maxRps() { return 1.5; }           // 11. 11. 2026 (používateľ, voľná ruka): strop 1,5; predvolené ostáva 1,2 (doxx_rps)
  get minCap() { return 0.5; }
  // Rozdelenie stropu 1,2/s (11. 11. 2026): zoznamy dnes+zajtra každých 15 s (1X2 všetkých zápasov), horúce zápasy (blízko surebetu) každých 15 s
  // – najviac `hotLimit` (štvrtina stropu, pri 1,2/s päť zápasov) –, prvých 15 hľadaných po 45 s, ďalších 45 po 4 min, ostatné po 6 min
  // (pri plnom zozname sa všetko okrem horúcich úmerne natiahne). Všetko ide jedným radom (next), žiadne súbežné slučky.
  get hotSec() { return 15; }
  goal(i) { return i < 15 ? 45 : i < 60 ? 240 : 360; }      // ostatné pod 10 min: server staršie záznamy (INGEST_MAX_AGE_MIN) nepoužije
  get K() { return 1; }                              // nikdy dve požiadavky naraz
  expr(r) { return fetchExpression(r); }
  full(r) { return DOXX_ORIGIN + JSON.parse(r).p; }
  isRefresh(r) { return JSON.parse(r).p === '/offer/GetOfferEventDetail'; }
  validResponse(r, data) {
    const {p, b} = JSON.parse(r);
    return !!(data?.EventChanceTypes && typeof data.EventChanceTypes === 'object' && data.Odds && typeof data.Odds === 'object' &&
      (p === '/offer/GetOfferList' || Number(data.Event?.EventID) === b.eventId));
  }
  body(r) { return JSON.parse(r).b; }
  trim(r, data) { return trimDoxx(data); }
  detailPath(id) { return detailReq(id); }
  opts(c) { return {rps: c.doxx_rps || 1.2, roundSec: c.doxx_round_sec || 15, hours: c.doxx_hours}; }
  // Horúce zápasy zo plánu: najviac toľko, koľko sa pri danom tempe stihne za `hotSec` (štvrtina
  // stropu). Bez stropu si 60 horúcich vezme celý rad a ostatné zápasy prepadnú cez MAX_AGE:
  // simulácia 467 zápasov pri 1,2/s dala 25 % čerstvých (p90 medzera 2109 s), so stropom 78 %
  // (p90 825 s). Ostatné "horúce" idy idú ďalej bežným cieľom podľa poradia v pláne.
  get hotLimit() { return Math.max(2, Math.round(this.rate * this.hotSec / 4)); }
  constructor(d) { super(d); this.listAtBy = {}; }
  workload() {
    const hot = new Set(this.hot().slice(0, this.hotLimit));
    let pending = hot.size, overdue = 0;
    for (const id of hot) if (this.due(id, this.hotSec)) overdue++;
    this.wanted().forEach((id, i) => { if (!hot.has(id)) { pending++; if (this.due(id, this.goal(i))) overdue++; } });
    this.refreshPressure = overdue > 0;
    return {pending, overdue};
  }
  pressure() { return !!this.refreshPressure; }
  // Jeden rad práce namiesto súbežných slučiek: vždy sa vyberie to, čo najviac mešká voči svojmu cieľu (vek / cieľový interval).
  next() {
    const n = this.d.now(), jobs = [];
    const lists = ['TD', 'TM'];
    if (this.hours > 48) { const d2 = new Date(n * 1000); d2.setHours(0, 0, 0, 0); d2.setDate(d2.getDate() + 2); lists.push(ymd(d2)); }
    lists.forEach((date, k) => { const goal = k < 2 ? this.roundSec : 300, age = n - (this.listAtBy[date] || 0); if (age >= goal) jobs.push([age / goal + 1, 'list', date]); });   // +1: splatný zoznam má prednosť
    const hot = new Set(this.hot().slice(0, this.hotLimit));
    for (const id of hot) if (this.due(id, this.hotSec)) jobs.push([1 + Math.min(50, (n - (this.lastDetail.get(id) || 0)) / this.hotSec), 'detail', id]);   // +1: horúce majú prednosť ako zoznamy
    this.wanted().forEach((id, i) => { if (!hot.has(id) && this.due(id, this.goal(i))) jobs.push([Math.min(50, (n - (this.lastDetail.get(id) || 0)) / this.goal(i)), 'detail', id]); });
    jobs.sort((a, b) => b[0] - a[0]);
    return jobs[0] || null;
  }
  async round() {            // jedno kolo = najviac ~10 s práce, po jednej požiadavke
    this.stat.roundAt = this.d.now();
    try {
      for (let k = 0; k < 12 && !this.blocked(); k++) {
        const job = this.next();
        if (!job) break;
        if (job[1] === 'list') {
          this.listAtBy[job[2]] = this.d.now();
          const d = await this.get(listReq(job[2]));
          if (d) { this.stat.lists++; if (job[2] === 'TD' || job[2] === 'TM') { const cts = d.EventChanceTypes; this.counts = this.counts || {}; this.counts[job[2]] = new Set((Array.isArray(cts) ? cts : Object.values(cts || {})).map(c => c && c.EventID)).size; this.stat.events = Object.values(this.counts).reduce((a, b) => a + b, 0); } }
        } else await this.detail(job[2]);
      }
    } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.roundEnd = this.d.now(); this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
  }
  async hotOnce() {}         // horúce zápasy sú súčasťou radu vyššie
  async run(stopped) {       // ako základná slučka, len bez sekundovej pauzy medzi kolami, keď je čo robiť
    let stateAt = 0;
    for (;;) {
      if (stopped()) return 'stopped';
      if (this.wrongHost >= 3 || (this.pageFail || 0) >= 8) return 'page';
      const n = this.d.now();
      if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: this.origin + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
      if (this.blocked() || !this.next()) await this.d.sleep(500); else await this.round();
    }
  }
}
