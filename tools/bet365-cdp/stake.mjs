// Samostatný zberač Stake (prematch) – verejná ponuka stake.com, NEPRIHLÁSENÁ karta v okne automatu (13. 11. 2026).
// Stránka má GraphQL (POST /_api/v1/graphql); každú požiadavku vykoná otvorená karta stake.com (fetch v jej kontexte), plánuje ich tento program.
// Zásady: len čítanie ponuky, žiadne prihlásenie, VŽDY len jedna požiadavka naraz, tempo predvolene 2/s (strop 5/s, "stake_rps" v config.json),
// pri 401/403/407/429 (aj pri ochrannej stránke namiesto JSON) zber na 30 min stojí a tempo klesne na 75 %. Zistí sa len to, čo ponúkajú aj slovenské stávkovky:
//   1. ľahký zoznam: všetky turnaje športu -> zápasy turnaja (mená a časy, bez kurzov) – raz za ~5 min
//   2. plné kurzy: len turnaje, ktoré server označí v pláne (wanted.stake) – každých ~20 s
// Na server ide už skrátený JSON (tvar popisuje surebet/providers/stake.py), takže zmena čítania trhov nevyžaduje novú verziu programu.
import {siteOff, looksHtml, reportChallenge} from './plan.mjs';
export const STAKE_ORIGIN = 'https://stake.com';
export const STAKE_HOME = STAKE_ORIGIN + '/sports/home';
export const SPORTS = ['soccer', 'ice-hockey', 'tennis', 'volleyball'];
// Skupiny trhov na čítanie a čísla šablón trhov (rovnaké ako WANTED_TPL v stake.py; ostatné sa neposielajú)
export const GROUPS = {soccer: ['main', 'goals', '1st2ndhalfmarkets'], 'ice-hockey': ['main', 'goals'], tennis: ['main', 'sets'], volleyball: ['main', 'sets']};
export const KEEP = {soccer: [1, 10, 11, 29, 18, 16, 19, 20, 60, 68], 'ice-hockey': [406, 1, 412, 410], tennis: [186, 202], volleyball: [186, 202, 314, 188, 238]};
const SLUG = /^[a-z0-9-]{1,120}$/;

export const Q_DISCOVER = `query D($sport:String!){ slugSport(sport:$sport){ categoryList(type: active, limit: 200){ slug tournamentList(type: active, limit: 100){ slug fixtureCount(type: active) } } } }`;
export const Q_LIGHT = `query L($sport:String!,$category:String!,$tournament:String!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50){ slug data{ __typename ... on SportFixtureDataMatch { startTime teams{ name qualifier } } } } } }`;
export const Q_FULL = `query T($sport:String!,$category:String!,$tournament:String!,$groups:[String!]!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50){ slug data{ __typename ... on SportFixtureDataMatch { startTime teams{ name qualifier } } } group: groups(groups:$groups){ name templates(includeEmpty:false){ extId markets{ extId specifiers status outcomes{ extId odds active } } } } } } }`;

export const fetchExpression = (query, variables) => `(async () => { try {
  if (!/(^|\\.)stake\\.com$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch('/_api/v1/graphql', {method: 'POST', credentials: 'include', signal: AbortSignal.timeout(20000),
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: ${JSON.stringify(JSON.stringify({query, variables}))}});
  const t = await r.text();
  if (!r.ok) return JSON.stringify({s: r.status});
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// Tvar, ktorý čaká server: {slug, start (ms), h, a, m: [[šablóna, špecifikátory, [[výber, kurz], …]], …]}
export function fixtures(tour, sport, light, all = false) {
  const keep = all ? null : new Set(KEEP[sport] || []);        // collect_all: bez zoznamu trhov, ktoré sa majú poslať
  const out = [];
  for (const f of (tour && tour.fixtureList) || []) {
    const d = f && f.data;
    if (!f || !SLUG.test(f.slug || '') || !d || d.__typename !== 'SportFixtureDataMatch') continue;
    const st = Date.parse(d.startTime);
    const h = (d.teams || []).find(t => t.qualifier === 'home'), a = (d.teams || []).find(t => t.qualifier === 'away');
    if (!Number.isFinite(st) || !h || !a || !h.name || !a.name) continue;
    const m = [];
    if (!light) {
      for (const g of f.group || []) for (const t of g.templates || []) {
        const id = Number(t.extId);
        if (keep && !keep.has(id)) continue;
        for (const k of t.markets || []) {
          // trh musí byť otvorený a mať všetky výbery aktívne (inak sa nepoužije)
          if (k.status !== 'active' || !(k.outcomes || []).length || (k.outcomes || []).some(o => !o.active || !(Number(o.odds) > 1))) continue;
          m.push([id, String(k.specifiers || ''), k.outcomes.map(o => [Number(o.extId), Number(o.odds)])]);
        }
      }
    }
    out.push({slug: f.slug, start: st, h: h.name, a: a.name, m});
  }
  return out;
}

export class StakeCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    const c = d.cfg || {};
    this.rpsMax = Math.min(5, Math.max(0.2, Number(c.stake_rps) || 2));
    this.discSec = Math.max(120, Number(c.stake_disc_sec) || 300);        // ako často znova prejsť turnaje športu
    this.lightSec = Math.max(120, Number(c.stake_light_sec) || 300);      // ako často obnoviť ľahký zoznam jedného turnaja
    this.fullSec = Math.max(8, Number(c.stake_full_sec) || 20);           // ako často obnoviť kurzy vybraného turnaja
    this.sports = (Array.isArray(c.stake_sports) ? c.stake_sports : SPORTS).filter(x => SPORTS.includes(x));
    const st = (d.load && d.load()) || {};
    this.cap = Math.min(this.rpsMax, Math.max(0.2, Number(st.cap) || this.rpsMax));
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.lastStart = 0; this.tours = new Map(); this.discAt = new Map(); this.lightAt = new Map(); this.fullAt = new Map();
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', lists: 0, details: 0, fixtures: 0};
    this.wrongHost = 0; this.pageFail = 0; this.last = 0;
  }
  get rate() { return Math.min(this.cap, this.rpsMax); }
  blocked() { return this.d.now() < this.blockedUntil || siteOff(this.d, 'stake'); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  get events() { return this.stat.fixtures; }
  get roundSec() { return this.fullSec; }
  async gql(query, variables) {           // jedna požiadavka; volá sa len z jednej slučky, takže nikdy nebežia dve naraz
    if (this.blocked()) return null;
    const w = 1 / this.rate - (this.d.now() - this.lastStart);
    if (w > 0) await this.d.sleep(w * 1000);
    if (this.blocked()) return null;          // zákaz mohol prísť počas čakania (miestny blok, plán)
    this.lastStart = this.d.now();
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(query, variables))); }
    catch (e) { this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail++; return null; }
    this.last = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === 401 || r.s === 403 || r.s === 407 || r.s === 429) {
      this.blockedUntil = this.d.now() + 30 * 60;
      this.cap = Math.max(0.2, this.rate * 0.75);
      this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil});
      await this.d.upload({url: STAKE_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      this.d.say && this.d.say('Stake: HTTP ' + r.s + ' – zber 30 min stojí, potom tempo ' + this.cap.toFixed(2) + '/s');
      return null;
    }
    if (r.s !== 200) { this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail++; return null; }
    let j;
    try { j = JSON.parse(r.t); }
    catch (_) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'odpoveď nie je JSON'; if (looksHtml(r.t)) await reportChallenge(this.d, STAKE_ORIGIN); return null; }
    if (!j || !j.data || j.errors) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'GraphQL: ' + String(j && j.errors && j.errors[0] && j.errors[0].message || 'bez dát').slice(0, 60); return null; }
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0; this.stat.err = '';
    return j.data;
  }
  async discover(sport) {
    this.discAt.set(sport, this.d.now());
    const data = await this.gql(Q_DISCOVER, {sport});
    if (!data) return;
    const list = [];
    for (const c of (data.slugSport && data.slugSport.categoryList) || []) for (const t of c.tournamentList || [])
      if (SLUG.test(c.slug || '') && SLUG.test(t.slug || '') && t.fixtureCount > 0) list.push(c.slug + '/' + t.slug);
    this.tours.set(sport, list);
    this.stat.lists++;
  }
  async light(sport, path) {
    const key = sport + '|' + path;
    this.lightAt.set(key, this.d.now());
    const [category, tournament] = path.split('/');
    const data = await this.gql(Q_LIGHT, {sport, category, tournament});
    const fx = data && data.slugTournament ? fixtures(data.slugTournament, sport, true) : null;
    if (!fx) return;
    // `rows` = surový počet riadkov `fixtureList`; server podľa neho pozná, či odpoveď nebola odrezaná.
    // Chýbajúci (null) alebo neplatný `fixtureList` nie je prázdny turnaj: so `rows: 0` by server jeho kurzy zmazal
    // -> taká odpoveď sa neposiela (fail closed), snaha sa zopakuje v ďalšom kole.
    if (!Array.isArray(data.slugTournament.fixtureList)) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'GraphQL: chýba fixtureList turnaja'; return; }
    const rows = data.slugTournament.fixtureList.length;
    await this.d.upload({url: STAKE_ORIGIN + '/_api/v1/graphql', body: key + '|l', data: {sport, path, light: true, rows, fx}, captured_at: this.d.now()});
  }
  async full(sport, path) {
    const key = sport + '|' + path;
    this.fullAt.set(key, this.d.now());
    const [category, tournament] = path.split('/');
    const data = await this.gql(Q_FULL, {sport, category, tournament, groups: GROUPS[sport]});
    const fx = data && data.slugTournament ? fixtures(data.slugTournament, sport, false, this.collectAll) : null;
    if (!fx) return;
    // Chýbajúci / neplatný `fixtureList` nie je prázdny turnaj (server by podľa `rows: 0` zmazal jeho kurzy).
    if (!Array.isArray(data.slugTournament.fixtureList)) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'GraphQL: chýba fixtureList turnaja'; return; }
    this.stat.details++; this.stat.fixtures = fx.length;
    const rows = data.slugTournament.fixtureList.length;
    await this.d.upload({url: STAKE_ORIGIN + '/_api/v1/graphql', body: key + '|f', data: {sport, path, light: false, rows, fx}, captured_at: this.d.now()});
  }
  wanted() {       // turnaje z plánu servera: "šport|kategória/turnaj"
    const p = this.d.plan() || {}, w = p.wanted && p.wanted.stake;
    return Array.isArray(w) ? w.map(String).filter(x => /^[a-z0-9-]+\|[a-z0-9-]+\/[a-z0-9-]+$/.test(x)) : [];
  }
  next() {
    const n = this.d.now();
    // 1. plné kurzy vybraných turnajov (najviac meškajúci voči cieľu)
    let pick = null, top = 0;
    for (const key of this.wanted()) {
      const late = (n - (this.fullAt.get(key) || 0)) / this.fullSec;
      if (late >= 1 && late > top) { top = late; pick = key; }
    }
    if (pick) { const [s, p] = pick.split('|'); if (this.sports.includes(s)) return ['full', s, p]; }
    // 2. prehľad turnajov športu
    for (const s of this.sports) if (n - (this.discAt.get(s) || 0) >= this.discSec) return ['disc', s];
    // 3. ľahký zoznam turnaja, ktorý najdlhšie čaká
    let lp = null, lt = 0;
    for (const s of this.sports) for (const p of this.tours.get(s) || []) {
      const age = n - (this.lightAt.get(s + '|' + p) || 0);
      if (age >= this.lightSec && age > lt) { lt = age; lp = [s, p]; }
    }
    return lp ? ['light', lp[0], lp[1]] : null;
  }
  async step() {
    const job = this.next();
    if (!job) return false;
    try {
      if (job[0] === 'full') await this.full(job[1], job[2]);
      else if (job[0] === 'disc') await this.discover(job[1]);
      else await this.light(job[1], job[2]);
    } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.rounds++;
    return true;
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: 'stake', tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.wanted().length, hot: 0, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: true, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || ''};
  }
  async run(stopped) {
    let stateAt = 0;
    for (;;) {
      if (stopped()) return 'stopped';
      if (this.wrongHost >= 3 || this.pageFail >= 8) return 'page';
      const n = this.d.now();
      if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: STAKE_ORIGIN + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
      if (this.blocked() || !(await this.step())) await this.d.sleep(500);
    }
  }
}
