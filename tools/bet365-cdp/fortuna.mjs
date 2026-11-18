// Samostatný zberač Fortuny (prematch) – rovnaké verejné dáta a rovnaký tvar odosielania ako rozšírenie (extension/inject.js, roundFortuna).
// Požiadavky vykoná OTVORENÁ STRÁNKA ifortuna.sk (fetch na api.ifortuna.sk, ako to robí web), plánuje ich tento program.
// Zásady ako pri Niké: len čítanie ponuky, žiadne prihlásenie, tempo so stropom, pri 403/429 zber 30 min stojí a strop klesne na 75 %.
import {NikeCollector} from './nike.mjs';
export const FORTUNA_ORIGIN = 'https://www.ifortuna.sk';
export const FORTUNA_HOME = FORTUNA_ORIGIN + '/';
export const API = 'https://api.ifortuna.sk/offer';
// futbal, tenis, volejbal, hokej: [šport, najviac strán, sťahovať detail (góly, handicap…)]
export const SPORTS = [['ufo:sprt:00', 10, true], ['ufo:sprt:0x', 5, false], ['ufo:sprt:0m', 3, true], ['ufo:sprt:0w', 3, true]];
const KEEP = ['Výsledok zápasu', 'Výsledok zápasu - dvojtip', 'Počet gólov', 'Počet gólov v 1. polčase', 'Handicap', 'Víťaz zápasu', 'Každý z tímov dá gól', 'Počet setov', 'Výsledok 1. polčasu', 'Víťaz 1. setu', 'Počet bodov v zápase'];
// 11. 11. 2026: aj výsledok 1. polčasu a „<tím> počet gólov“ (góly jedného tímu za celý zápas) – z detailu, ktorý sa už sťahuje (zhodné so serverom, _fortuna_keep)
const keep = m => { const n = ((m && (m.marketTypeName || m.name)) || '').trim(); return KEEP.some(k => n.startsWith(k)) || (n.endsWith(' počet gólov') && !n.includes('polčas')); };
export const matchesPath = (sid, page) => `/structure/api/v1_0/sport/${sid}/matches?timeFilter=all&pageSize=200&page=${page}`;
export const overviewPath = ids => `/markets/api/v1_0/fixtures/markets/overview?fixtureIds=${encodeURIComponent(ids.join(','))}`;
export const detailPath = id => `/markets/api/v1_0/fixture/${encodeURIComponent(id)}/markets`;

// Orezanie na trhy, ktoré server porovnáva (zhodné s inject.js; zoznam zápasov ide celý).
export function trimFortuna(path, d) {
  if (/\/fixture\/[^/?]+\/markets/.test(path) && Array.isArray(d)) return d.filter(keep);
  if (/fixtures\/markets\/overview/.test(path) && d && typeof d === 'object') { const r = {}; for (const k in d) r[k] = (d[k] || []).filter(keep); return r; }
  return d;
}
export const fetchExpression = path => `(async () => { try {
  if (!/(^|\\.)ifortuna\\.sk$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(API + path)}, {headers: {Accept: 'application/json'}, signal: AbortSignal.timeout(20000)});
  if (!r.ok) return JSON.stringify({s: r.status});
  const t = await r.text();
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

export class FortunaCollector extends NikeCollector {
  get site() { return 'fortuna'; }
  get label() { return 'Fortuna'; }
  get origin() { return FORTUNA_ORIGIN; }
  expr(path) { return fetchExpression(path); }
  full(path) { return API + path; }
  trim(path, data) { return trimFortuna(path, data); }
  detailPath(id) { return detailPath(id); }
  opts(c) { return {rps: c.fortuna_rps, roundSec: c.fortuna_round_sec, hours: c.fortuna_hours || 168}; }
  constructor(d) { super(d); this.fx = []; this.at = {}; }
  every(name, sec) { const n = this.d.now(); if (n - (this.at[name] || 0) < sec) return false; this.at[name] = n; return true; }
  async matches() {          // zoznam zápasov (bez kurzov): raz za minútu
    const nowMs = this.d.now() * 1000, lim = nowMs + this.hours * 3600e3, fx = [];
    let ok = false;
    for (const [sid, pages, det] of SPORTS) {
      for (let page = 0; page < pages; page++) {
        const d = await this.get(matchesPath(sid, page));
        if (!d) break;
        ok = true; this.stat.lists++;
        for (const f of d.fixtures || []) if (f.kind === 'PREMATCH' && f.startDatetime > nowMs && f.startDatetime <= lim) fx.push({id: String(f.id), s: f.startDatetime, det});
        if (!(d.pagingInfo || {}).hasNext) break;      // 1. strana môže byť bez zápasov v okne (dlhodobé) – končiť až keď ďalšia nie je
      }
    }
    if (ok) { this.fx = fx; this.stat.events = fx.length; }
  }
  async overview(list) {
    const chunks = [];
    for (let i = 0; i < list.length; i += 60) chunks.push(list.slice(i, i + 60).map(f => f.id));
    await this.pool(chunks, async ids => { if (await this.get(overviewPath(ids))) this.stat.lists++; }, this.K);
  }
  async some(list, sec, max) {      // detaily: najdlhšie neobnovené prvé
    const todo = list.filter(f => this.due(f.id, sec)).slice(0, max);
    await this.pool(todo, f => { if (this.due(f.id, sec)) return this.detail(f.id); }, this.K);
  }
  async round() {
    this.stat.roundAt = this.d.now();
    try {
      if (this.every('matches', 60)) await this.matches();
      const nowMs = this.d.now() * 1000, near = nowMs + 32 * 3600e3, soon = nowMs + 24 * 3600e3;
      const fx = this.fx.filter(f => f.s > nowMs), by = new Map(fx.map(f => [f.id, f]));
      if (this.every('overview', this.roundSec - 0.5)) await this.overview(fx.filter(f => f.s <= near));       // hlavné trhy blízkych zápasov
      // hľadané (spárované) zápasy: prvých 60 každých 30 s, ostatné po 60 s
      const goal = i => i < 60 ? 30 : 60, n = this.d.now();
      const want = this.wanted().filter(id => by.has(id) && by.get(id).s <= near).map((id, i) => [id, n - (this.lastDetail.get(id) || 0), i])
        .filter(([id, , i]) => this.due(id, goal(i))).sort((a, b) => b[1] / goal(b[2]) - a[1] / goal(a[2]) || a[2] - b[2]).slice(0, 60);
      await this.pool(want, ([id, , i]) => { if (this.due(id, goal(i))) return this.detail(id); }, this.K);
      // všetky trhy aj pre ostatné zápasy do 24 h (futbal, hokej, volejbal): každý raz za 2 min, najbližšie prvé, najviac 150 za kolo
      await this.some(fx.filter(f => f.det && f.s <= soon).sort((a, b) => a.s - b.s), 120, 150);
      // vzdialené zápasy: hlavné trhy raz za 5 min, detaily po 20 za kolo
      if (this.every('far', 300)) await this.overview(fx.filter(f => f.s > near));
      await this.some(fx.filter(f => f.det && f.s > near).sort((a, b) => (this.lastDetail.get(a.id) || 0) - (this.lastDetail.get(b.id) || 0) || a.s - b.s), 300, 20);
    } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.roundEnd = this.d.now(); this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
  }
}
