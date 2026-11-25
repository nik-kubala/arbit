// Samostatný zberač Tipsportu (prematch) – verejná ponuka tipsport.sk, NEPRIHLÁSENÁ karta v okne automatu.
// Každú požiadavku vykoná otvorená stránka tipsport.sk (fetch v jej kontexte), plánuje ich tento program.
// Zásady: len čítanie ponuky, žiadne prihlásenie, VŽDY len jedna požiadavka naraz a najviac 1 za sekundu
// (10. 11. 2026: pri 2/s Tipsport blokoval), pri 401/403/407/429 (a pri overovacej stránke) zber na 30 min stojí a tempo klesne na 75 %.
//   zoznam športu: POST /rest/offer/v2/offer?limit=1000 -> všetky zápasy športu s 1 / 10 / 0 / 02 / 2 v jednej odpovedi
//   detail zápasu: GET /rest/offer/v3/matches/ID -> góly, handicap, oba tímy… (len overenie tipu a spárované zápasy)
//   bulk pohľady (len brána/collect_all): POST /rest/offer/v3/offer?limit=3000 -> jeden trh pre všetky zápasy a športy
import {siteOff, looksHtml, reportChallenge, gatewayPlan} from './plan.mjs';
export const TIPSPORT_ORIGIN = 'https://www.tipsport.sk';
export const TIPSPORT_HOME = TIPSPORT_ORIGIN + '/kurzy';
export const SPORTS = {16: 'futbal', 43: 'tenis', 23: 'hokej', 47: 'volejbal'};
export const LIST_PATH = '/rest/offer/v2/offer?limit=1000';
export const BULK_PATH = '/rest/offer/v3/offer?limit=3000';
// Pohľady z archívneho zberača (jeden pohľad = jeden trh všetkých zápasov): názvy `matchView` overené
// v jeho `BULK_VIEWS`. Konfigurácia ich môže prepísať (`tipsport_bulk_views`); prázdny zoznam bulk vypne.
export const DEFAULT_BULK_VIEWS = ['ASIAN_TOTAL_25', 'DRAW_NO_BET', 'BOTH_SHOOT_GOALS_1', 'WINNER_FIRST_GAME_PART',
  'WINNER_FINAL_DECISION', 'ASIAN_HANDICAP_MOST_BALANCED_15', 'ASIAN_HANDICAP_MOST_BALANCED',
  'ASIAN_TOTAL_MOST_BALANCED_WHOLE_MATCH', 'TOTAL_PARTICIPANT', 'ASIAN_TOTAL_15', 'ASIAN_TOTAL_35', 'ASIAN_TOTAL_45',
  'ASIAN_TOTAL_55', 'TOTAL_NUMBER_OF_SETS_25', 'ASIAN_HANDICAP_MOST_BALANCED_25', 'ASIAN_TOTAL_15_FIRST_GAME_PART',
  'ASIAN_TOTAL_05_FIRST_GAME_PART', 'ASIAN_TOTAL_MOST_BALANCED_FIRST_GAME_PART', 'TOTAL_PARTICIPANT_TENNIS',
  'ASIAN_TOTAL_65', 'ASIAN_TOTAL_75', 'ASIAN_HANDICAP_MOST_BALANCED_ALL', 'ASIAN_TOTAL_10_FIRST_GAME_PART',
  'ASIAN_TOTAL_25_FIRST_GAME_PART', 'ASIAN_TOTAL_TOTAL_CORNER_85', 'ASIAN_TOTAL_TOTAL_CORNER_95',
  'ASIAN_TOTAL_TOTAL_CORNER_105', 'ASIAN_TOTAL_TOTAL_CORNER_35_FIRST_GAME_PART',
  'ASIAN_TOTAL_TOTAL_CORNER_45_FIRST_GAME_PART', 'ASIAN_TOTAL_TOTAL_CORNER_55_FIRST_GAME_PART',
  'TOTAL_YELLOW_CARDS_35', 'TOTAL_YELLOW_CARDS_45', 'TOTAL_YELLOW_CARDS_55', 'TOTAL_YELLOW_CARDS_05_FIRST_GAME_PART',
  'TOTAL_YELLOW_CARDS_15_FIRST_GAME_PART', 'TOTAL_YELLOW_CARDS_25_FIRST_GAME_PART', 'EXACT_RESULT_SETS',
  'ADVANCEMENT', 'GOAL_SCORERS', 'TOTAL_PLAYER', 'TOTAL_INTERVAL_PLAYER', 'TOTAL_ASSIST_PLAYER',
  'TOTAL_PLAYER_POINTS'];
export const listBody = id => ({results: false, highlightAnyTime: false, limit: 1000, order: 'DATESTART', type: 'SUPERSPORT', id: Number(id), matchViewFilters: [], withLive: false});
// Jeden pohľad pre všetky športy naraz; `filterByDate:false` a `results:false` sú z tela archívneho zberača.
export const bulkBody = (view, sports) => ({filterByDate: false, results: false, limit: 3000,
  matchViewFilters: sports.map(id => ({matchView: view, id: {superSportId: Number(id)}}))});
export const detailPath = id => `/rest/offer/v3/matches/${encodeURIComponent(id)}?fromResults=false`;
const KEEP = new Set(['Výsledok zápasu', 'Víťaz zápasu', 'Počet gólov v zápase', 'Počet gólov v 1. polčase', 'Handicap v zápase', 'Každý tím dá v zápase',
  'Výsledok zápasu bez remízy', 'Výsledok 1. polčasu', 'Počet gólov tímu v zápase', 'Víťaz 1. setu']);      // 11. 11. 2026: ďalšie trhy z toho istého detailu (zhodné so serverom, _TIPSPORT_KEEP)

// Orezanie zoznamu: len prvá záložka (Zápas) a polia, ktoré server číta (zhodné s _trim_tipsport_list na serveri).
export function trimList(d) {
  if (!d || !Array.isArray(d.offerSuperSports)) return d;
  return {offerSuperSports: d.offerSuperSports.map(ss => ({id: ss.id, name: ss.name, matchesTotalCount: ss.matchesTotalCount,
    tabs: [{offerCompetitionAnnuals: ((((ss.tabs || [])[0] || {}).offerCompetitionAnnuals) || []).map(ca => ({name: ca.name, oppHeaders: ca.oppHeaders,
      matches: (ca.matches || []).map(m => ({id: m.id, url: m.url, dateClosed: m.dateClosed, inLive: m.inLive, participantHome: m.participantHome,
        participantVisiting: m.participantVisiting,
        oppRows: [{oppsTab: ((((m.oppRows || [])[0] || {}).oppsTab) || []).map(o => o ? {label: o.label, odd: o.odd, bettingEnabled: o.bettingEnabled} : null)}]}))}))}]}))};
}
export function trimDetail(d) {      // zhodné s extension/inject.js
  if (!d || !d.match) return d;
  return {match: {id: d.match.id, nameFull: d.match.nameFull, dateClosed: d.match.dateClosed,
    eventTables: (d.match.eventTables || []).filter(t => KEEP.has((t.name || '').trim()))}};
}
export const countMatches = d => ((d && d.offerSuperSports) || []).reduce((n, ss) => n + ((ss.tabs[0] || {}).offerCompetitionAnnuals || []).reduce((k, ca) => k + (ca.matches || []).length, 0), 0);

// Bulk odpoveď: server potrebuje ID bunky (natívna identita trhu aj výberu), hlavičky stĺpcov a meno pohľadu.
// Ostatné polia sa zahadzujú (zhodné s `_bulk_markets` v `surebet/bookmakers/tipsport/cdp_source.py`).
export function trimBulk(d) {
  if (!d || !Array.isArray(d.offerSuperSports)) return d;
  const cells = m => (m.oppRows || []).map(row => ({name: row.name, participant: row.participant,
    oppsTab: (row.oppsTab || []).map(o => o ? {id: o.id, eventId: o.eventId, type: o.type, label: o.label, odd: o.odd,
      bettingEnabled: o.bettingEnabled} : null)}));
  const annuals = node => (node.offerCompetitionAnnuals || []).map(ca => ({oppHeaders: ca.oppHeaders,
    matches: (ca.matches || []).map(m => ({id: m.id, url: m.url, dateClosed: m.dateClosed, participantHome: m.participantHome,
      participantVisiting: m.participantVisiting, oppRows: cells(m)}))}));
  return {offerSuperSports: d.offerSuperSports.map(ss => ({id: ss.id, name: ss.name, tabs: (ss.tabs || []).map(t => ({
    matchView: t.matchView, offerCompetitionAnnuals: annuals(t),
    subTabs: (t.subTabs || []).map(st => ({matchView: st.matchView, offerCompetitionAnnuals: annuals(st)}))}))}))};
}

// host = stránka, v ktorej sa požiadavka smie vykonať (tipsport.sk; pre druhý kanál chance.sk – chance.mjs)
// maxLen: strop odpovede; bulk pohľad nesie tisíce zápasov, preto má vlastný (vyšší) strop.
export const fetchExpression = (path, body, host = 'tipsport.sk', maxLen = 6e6) => `(async () => { try {
  if (!/(^|\\.)${host.replace(/\./g, '\\.')}$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', signal: AbortSignal.timeout(20000)${body ? `, method: 'POST', headers: {'Content-Type': 'application/json'}, body: ${JSON.stringify(JSON.stringify(body))}` : ''}});
  if (!r.ok) return JSON.stringify({s: r.status});
  const t = await r.text();
  return t.length > ${maxLen} ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

export class TipsportCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted, verify() -> /api/ingest-verify, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    const c = d.cfg || {};
    this.rpsMax = Math.min(1, Math.max(0.2, Number(c.tipsport_rps) || 1));          // pevný strop 1/s
    this.listSec = Math.max(15, Number(c.tipsport_list_sec) || 30);
    this.bulkSec = Math.max(15, Number(c.tipsport_bulk_sec) || 120);                 // ako často sa má pohľad obnoviť
    this.bulkViews = Array.isArray(c.tipsport_bulk_views) ? c.tipsport_bulk_views.map(String).filter(Boolean)
      : DEFAULT_BULK_VIEWS;                                                          // prázdny zoznam bulk vypne
    this.sports = (Array.isArray(c.tipsport_sports) ? c.tipsport_sports : Object.keys(SPORTS)).map(Number).filter(x => SPORTS[x]);
    const st = (d.load && d.load()) || {};
    this.cap = Math.min(this.rpsMax, Math.max(0.2, Number(st.cap) || this.rpsMax));
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.last = 0; this.listAt = new Map(); this.lastDetail = new Map(); this.attempt = new Map(); this.verified = new Map();
    this.bulkAt = new Map();
    this.counts = {};
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', lists: 0, details: 0, verifies: 0, bulks: 0};
    this.wrongHost = 0; this.pageFail = 0;
  }
  get rate() { return Math.min(this.cap, this.rpsMax); }
  blocked() { return this.d.now() < this.blockedUntil || siteOff(this.d, 'tipsport'); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  // Bulk len pre bránu (plán so `disabled`) alebo `collect_all`; starý panel sa správa presne ako doteraz.
  bulkMode() { return this.bulkViews.length > 0 && (gatewayPlan(this.d.plan && this.d.plan()) || this.collectAll); }
  get events() { return Object.values(this.counts).reduce((a, b) => a + b, 0); }
  async get(path, body, maxLen) {       // jedna požiadavka; volá sa len z jednej slučky, takže nikdy nebežia dve naraz
    if (this.blocked()) return null;
    const w = 1.05 / this.rate - (this.d.now() - this.last);
    if (w > 0) await this.d.sleep(w * 1000);
    if (this.blocked()) return null;          // zákaz mohol prísť počas čakania (miestny blok, plán)
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(path, body, 'tipsport.sk', maxLen))); }
    catch (e) { this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail++; return null; }
    this.last = this.d.now();                 // medzera sa ráta od KONCA požiadavky
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === 401 || r.s === 403 || r.s === 407 || r.s === 429) {
      this.blockedUntil = this.d.now() + 30 * 60;
      this.cap = Math.max(0.2, this.rate * 0.75);
      this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil});
      await this.d.upload({url: TIPSPORT_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      this.d.say && this.d.say('Tipsport: HTTP ' + r.s + ' – zber 30 min stojí, potom tempo ' + this.cap.toFixed(2) + '/s');
      return null;
    }
    // posledný nečakaný kód ostane v `err` (živý test 25. 11.: 342 chýb pred 429 bez známeho kódu)
    if (r.s !== 200) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'HTTP ' + r.s; if (r.s === 0) this.pageFail++; return null; }
    let data;
    try { data = JSON.parse(r.t); }
    catch (_) { this.stat.fail++; if (looksHtml(r.t)) await reportChallenge(this.d, TIPSPORT_ORIGIN); return null; }
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0;
    return data;
  }
  async list(id) {
    this.listAt.set(id, this.d.now());
    const body = listBody(id), data = await this.get(LIST_PATH, body);
    if (!data || !Array.isArray(data.offerSuperSports)) return null;
    const trimmed = trimList(data);
    this.counts[id] = countMatches(trimmed); this.stat.lists++;
    // body = čo sme sa pýtali (šport) – server podľa neho rozlišuje súbory jednotlivých športov
    await this.d.upload({url: TIPSPORT_ORIGIN + LIST_PATH, body: JSON.stringify({type: body.type, id: body.id}), data: this.collectAll ? data : trimmed, captured_at: this.d.now()});
    return trimmed;
  }
  async detail(id) {
    id = String(id);
    this.attempt.set(id, this.d.now());
    const data = await this.get(detailPath(id));
    if (!data || !data.match) return null;
    this.lastDetail.set(id, this.d.now()); this.stat.details++;
    await this.d.upload({url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/' + id, body: null, data: this.collectAll ? data : trimDetail(data), captured_at: this.d.now()});
    return data;
  }
  async bulk(view) {                    // jeden pohľad = jeden trh všetkých zápasov všetkých športov
    this.bulkAt.set(view, this.d.now());
    const body = bulkBody(view, this.sports);
    const data = await this.get(BULK_PATH, body, 4e7);
    if (!data || !Array.isArray(data.offerSuperSports)) return null;
    this.stat.bulks++;
    const sent = this.collectAll ? data : trimBulk(data);
    await this.d.upload({url: TIPSPORT_ORIGIN + BULK_PATH, body: JSON.stringify({matchView: view, sports: this.sports}), data: sent, captured_at: this.d.now()});
    return data;
  }
  ids(kind) {
    const p = this.d.plan() || {};
    if (kind === 'hot' && !(Number.isFinite(p.at) && this.d.now() - p.at < 60)) return [];
    const w = p[kind];
    return Array.isArray(w && w.tipsport) ? [...new Set(w.tipsport.map(String))].filter(x => /^\d+$/.test(x)) : [];
  }
  due(id, sec) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= 5; }
  // Čo je teraz najdôležitejšie: 1. overenie tipu pred odoslaním, 2. zoznam športu, 3. bulk pohľady (brána/collect_all),
  // 4. zápasy blízko surebetu, 5. ostatné spárované zápasy.
  next() {
    const n = this.d.now();
    const v = (this.d.verify && this.d.verify()) || {};
    for (const [mid, t] of (Array.isArray(v.tipsport) ? v.tipsport : [])) {
      const id = String(mid);
      if (/^\d+$/.test(id) && this.verified.get(id) !== t) { this.verified.set(id, t); return ['verify', id]; }
    }
    let best = null;
    for (const id of this.sports) { const age = n - (this.listAt.get(id) || 0); if (age >= this.listSec && (!best || age > best[1])) best = [id, age]; }
    if (best) return ['list', best[0]];
    // Bulk pohľady: jeden trh všetkých zápasov; poradie pod zoznamami a nad rutinnými detailmi.
    if (this.bulkMode()) for (const view of this.bulkViews) if (n - (this.bulkAt.get(view) || 0) >= this.bulkSec) return ['bulk', view];
    // 11. 11. 2026: tempo 1/s nestačí na všetko, preto pevné poradie (nie pomerné delenie – to natiahlo všetko nad 10 min, čo server už nepoužije):
    // horúce (blízko surebetu) každých 30 s -> prvých 15 hľadaných po 60 s -> ďalších 45 po 5 min -> ostatné len z voľného času (najstaršie prvé).
    // Tip pred odoslaním má aj tak vlastné čerstvé overenie (vyššie).
    const hot = this.ids('hot'), hs = new Set(hot);
    for (const id of hot) if (this.due(id, 30)) return ['detail', id];
    // Druhý kanál (chance.mjs, tie isté zápasy a kurzy): zápasy, ktoré si práve berie, tu vynecháme. Keď druhý kanál nebeží
    // alebo stojí, neberie nič a všetko ostáva tu (ako doteraz). Overenia tipov, zoznamy a horúce zápasy idú vždy odtiaľto.
    const pa = this.d.partner && this.d.partner();
    const want = this.ids('wanted').filter(id => !hs.has(id)).map((id, i) => (pa && pa.takes(id, i) ? null : id)), age = id => n - (this.lastDetail.get(id) || 0);
    for (const [from, to, goal] of [[0, 15, 60], [15, 60, 300], [60, Infinity, 540]]) {
      const todo = want.slice(from, to).filter(id => id && this.due(id, goal)).sort((a, b) => age(b) - age(a));
      if (todo.length) return ['detail', todo[0]];
    }
    return null;
  }
  async step() {
    const job = this.next();
    if (!job) return false;
    try {
      if (job[0] === 'list') await this.list(job[1]);
      else if (job[0] === 'bulk') await this.bulk(job[1]);
      else { const ok = await this.detail(job[1]); if (job[0] === 'verify' && ok) this.stat.verifies++; }
    } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt, this.verified]) while (m.size > 5000) m.delete(m.keys().next().value);
    return true;
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: 'tipsport', tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.ids('wanted').length, hot: this.ids('hot').length, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: true, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || ''};
  }
  async run(stopped) {
    let stateAt = 0;
    for (;;) {
      if (stopped()) return 'stopped';
      if (this.wrongHost >= 3 || this.pageFail >= 8) return 'page';
      const n = this.d.now();
      if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: TIPSPORT_ORIGIN + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
      if (this.blocked() || !(await this.step())) await this.d.sleep(500);
    }
  }
}
