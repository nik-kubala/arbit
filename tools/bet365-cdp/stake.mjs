// Samostatný zberač Stake (prematch) – verejná ponuka stake.com, NEPRIHLÁSENÁ karta v okne automatu (13. 11. 2026).
// Stránka má GraphQL (POST /_api/v1/graphql); každú požiadavku vykoná otvorená karta stake.com (fetch v jej kontexte), plánuje ich tento program.
// Zásady: len čítanie ponuky, žiadne prihlásenie, VŽDY len jedna požiadavka naraz, tempo predvolene 2/s (strop 5/s, "stake_rps" v config.json),
// pri 401/403/407/429 (aj pri ochrannej stránke namiesto JSON) zber na 30 min stojí a tempo klesne na 75 %. Zistí sa len to, čo ponúkajú aj slovenské stávkovky:
//   1. ľahký zoznam: všetky turnaje športu -> zápasy turnaja (mená a časy, bez kurzov) – raz za ~5 min
//   2. plné kurzy: turnaje z plánu (wanted.stake) každých ~20 s; ostatné objavené turnaje vlastnou rotáciou
//      (najstaršie prvé, `stake_full_batch` turnajov za okno `stake_all_sec`) – plán je len priorita, nie podmienka
// Pri stránkovaní `fixtureList(limit: 50, offset: N)` ide na server každá stránka s `page`/`more`/`pass`, aby brána
// spojila celý prechod turnaja; panel (bez plánu brány) dostane presne dnešný tvar: jedna požiadavka, bez `offset`.
// Na server ide už skrátený JSON (tvar popisuje surebet/providers/stake.py), takže zmena čítania trhov nevyžaduje novú verziu programu.
import {siteOff, looksHtml, gatewayPlan} from './plan.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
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
// Stránkovaný variant pre bránu (panel `offset` neposiela, aby zostal tvar požiadavky ako doteraz).
export const PAGE = 50;                 // `fixtureList(limit: 50)` – plná stránka = možno ďalšia
export const Q_LIGHT_P = `query L($sport:String!,$category:String!,$tournament:String!,$offset:Int!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50, offset: $offset){ slug data{ __typename ... on SportFixtureDataMatch { startTime teams{ name qualifier } } } } } }`;
export const Q_FULL_P = `query T($sport:String!,$category:String!,$tournament:String!,$offset:Int!,$groups:[String!]!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50, offset: $offset){ slug data{ __typename ... on SportFixtureDataMatch { startTime teams{ name qualifier } } } group: groups(groups:$groups){ name templates(includeEmpty:false){ extId markets{ extId specifiers status outcomes{ extId odds active } } } } } } }`;

export const fetchExpression = (query, variables) => `(async () => { try {
  if (!/(^|\\.)stake\\.com$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch('/_api/v1/graphql', {method: 'POST', credentials: 'include', signal: AbortSignal.timeout(20000),
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: ${JSON.stringify(JSON.stringify({query, variables}))}});
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', retry: r.headers.get('Retry-After')});
  if (!r.ok) return JSON.stringify({s: r.status, retry: r.headers.get('Retry-After')});
  const t = await r.text();
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// Tvar, ktorý čaká server: {slug, start (ms), h, a, m: [[šablóna, špecifikátory, [[výber, kurz], …]], …]}
// extId je väčšinou číslo; nečíselné (živý test 25. 11.: Number() → NaN → JSON null) ostáva textom.
const extId = v => (v !== null && v !== '' && Number.isFinite(Number(v)) ? Number(v) : String(v));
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
        const id = extId(t.extId);
        if (keep && !keep.has(id)) continue;
        for (const k of t.markets || []) {
          // trh musí byť otvorený a mať všetky výbery aktívne (inak sa nepoužije)
          if (k.status !== 'active' || !(k.outcomes || []).length || (k.outcomes || []).some(o => !o.active || !(Number(o.odds) > 1))) continue;
          m.push([id, String(k.specifiers || ''), k.outcomes.map(o => [extId(o.extId), Number(o.odds)])]);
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
    const legacy = Math.min(5, Math.max(0.2, Number(c.stake_rps) || 2));
    this.adaptive = new AdaptiveRate(d, 'stake', legacy, 1, 5);
    this.discSec = Math.max(120, Number(c.stake_disc_sec) || 300);        // ako často znova prejsť turnaje športu
    this.lightSec = Math.max(120, Number(c.stake_light_sec) || 300);      // ako často obnoviť ľahký zoznam jedného turnaja
    this.fullSec = Math.max(8, Number(c.stake_full_sec) || 20);           // ako často obnoviť kurzové turnaje z plánu
    this.allSec = Math.max(120, Number(c.stake_all_sec) || 600);          // ako často obnoviť ostatné turnaje (rotácia)
    this.batch = Math.min(200, Math.max(1, Number(c.stake_full_batch) || 12));  // turnajov za jedno okno `allSec`
    this.maxPages = Math.min(20, Math.max(1, Number(c.stake_pages) || 4));      // strán `fixtureList` na prechod
    this.sports = (Array.isArray(c.stake_sports) ? c.stake_sports : SPORTS).filter(x => SPORTS.includes(x));
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.tours = new Map(); this.discAt = new Map(); this.lightAt = new Map(); this.fullAt = new Map();
    this.capped = new Set();                      // športy, ktorých zoznam turnajov bol na strope dotazu (možné odrezanie)
    this.allAt = 0; this.allCount = 0;            // okno autonómnej rotácie: začiatok a počet obnovených turnajov
    this.fair = false;                            // posledný job bol prioritný (striedanie s katalógom)
    this.fairLow = false;                         // posledný job nižšej triedy bol ľahký zoznam (striedanie s rotáciou)
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', lists: 0, details: 0, fixtures: 0};
    this.wrongHost = 0; this.pageFail = 0; this.last = 0;
  }
  get rate() { return this.adaptive.current; }
  blocked() { return this.adaptive.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, 'stake'); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  get gateway() { return gatewayPlan(this.d.plan && this.d.plan()); }   // brána = stránkovanie s `page`/`more`/`pass`
  get auto() { return this.gateway || this.collectAll; }                // autonómna rotácia plných kurzov mimo plánu
  get events() { return this.stat.fixtures; }
  get roundSec() { return this.fullSec; }
  async gql(query, variables) {           // jedna požiadavka; volá sa len z jednej slučky, takže nikdy nebežia dve naraz
    if (!await this.adaptive.pace(() => this.blocked()) || this.blocked()) return null;
    const started = this.d.now(), kind = variables.groups ? 'refresh' : 'discovery';
    const observe = (outcome, retry = 0) => this.adaptive.observe(started, outcome, kind, outcome === 'ok' && this.overdue(), retry);
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(query, variables))); }
    catch (e) { if (e?.code !== 'CDP_NOT_SENT') observe('transient'); this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.last; this.stat.lastStatus = -1; this.pageFail++; return null; }
    this.last = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    const retry = retryAfter(r.retry, this.last);
    let j = null;
    if (r.s === 200) {
      try { j = JSON.parse(r.t); }
      catch (_) { if (looksHtml(r.t)) r.s = 'challenge'; }
    }
    if (restrictedStatus(r.s)) {
      this.blockedUntil = this.last + Math.max(1800, retry);
      this.adaptive.restrict(started, kind, Math.max(0.2, this.rate * 0.75), this.blockedUntil);
      await this.d.upload({url: STAKE_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      return null;
    }
    if (r.s !== 200) { observe(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.last; if (r.s === 0) this.pageFail++; return null; }
    if (this.blocked()) return null;
    if (j?.errors || !Array.isArray(query === Q_DISCOVER ? j?.data?.slugSport?.categoryList : j?.data?.slugTournament?.fixtureList)) {
      observe('invalid'); this.stat.fail++; this.stat.lastFail = this.last; this.stat.err = 'GraphQL: neúplné dáta'; return null;
    }
    observe('ok'); this.stat.ok++; this.stat.lastOk = this.last; this.pageFail = 0; this.stat.err = '';
    return j.data;
  }
  async discover(sport) {
    this.discAt.set(sport, this.d.now());
    const data = await this.gql(Q_DISCOVER, {sport});
    if (!data) return;
    const cats = (data.slugSport && data.slugSport.categoryList) || [];
    // Discovery sa nestránkuje (`categoryList(limit: 200)`, `tournamentList(limit: 100)`), takže plný
    // zoznam môže byť odrezaný. Odrezanie sa nedá overiť, len priznať: turnaje nad strop sa neobjavia
    // a nikto iný to neuvidí – preto aspoň stav (`disc_capped`) a jedna hláška do logu.
    let capHit = cats.length >= 200;
    const list = [];
    for (const c of cats) {
      if ((c.tournamentList || []).length >= 100) capHit = true;
      for (const t of c.tournamentList || [])
        if (SLUG.test(c.slug || '') && SLUG.test(t.slug || '') && t.fixtureCount > 0) list.push(c.slug + '/' + t.slug);
    }
    this.tours.set(sport, list);
    if (capHit) {
      if (!this.capped.has(sport))
        this.d.say && this.d.say('Stake: zoznam turnajov športu ' + sport + ' je na strope dotazu (200 kategórií /'
          + ' 100 turnajov) – časť ponuky sa neobjaví, discovery sa nestránkuje.');
      this.capped.add(sport);
    } else this.capped.delete(sport);
    this.stat.lists++;
  }
  async light(sport, path) { return this.pass(sport, path, true); }
  async full(sport, path) { return this.pass(sport, path, false); }
  // Jeden prechod nad `fixtureList` turnaja. Panel (bez plánu brány): jedna požiadavka, dnešný tvar odovzdávky.
  // Brána: `offset` po stránkach, každá stránka s `page`/`more`/`pass`, aby vedela spojiť len celý prechod
  // (a nič nemazala, kým niektorá stránka chýba). `more` = stránka bola plná (limit 50) – aj na strope strán,
  // takže prechod ukončený stropom sa nikdy nespojí a nič nemaže (priznaná diera, nie odrezaná snímka).
  async pass(sport, path, light) {
    const key = sport + '|' + path;
    const [category, tournament] = path.split('/');
    const n0 = this.d.now();
    (light ? this.lightAt : this.fullAt).set(key, n0);
    const gw = this.gateway, pages = gw ? this.maxPages : 1, pass = Math.round(n0 * 1000);
    // Prvá stránka vždy overeným dotazom bez `offset` (argument `offset` pri `slugTournament.fixtureList` naživo
    // nie je doložený – archív ho dokladá len pri `slugSport…tournamentList`); ak by ho schéma odmietla, zlyhajú
    // len ďalšie stránky (prechod sa nespojí, nič sa nemaže), prvých 50 zápasov ostane zbierané ako doteraz.
    const queryOf = i => gw && i > 0 ? (light ? Q_LIGHT_P : Q_FULL_P) : (light ? Q_LIGHT : Q_FULL);
    let n = 0, whole = false;      // `whole` = prechod skončil kratšou/prázdnou stránkou, teda prešiel celý turnaj
    for (let i = 0; i < pages; i++) {
      const data = await this.gql(queryOf(i), {sport, category, tournament, ...(gw && i > 0 ? {offset: i * PAGE} : {}),
        ...(light ? {} : {groups: GROUPS[sport]})});
      if (!data || !data.slugTournament) return i > 0;         // `gql` už nastavil stat.err; ďalšia stránka chýba = diera
      // `rows` = surový počet riadkov `fixtureList`; server podľa neho pozná, či odpoveď nebola odrezaná.
      // Chýbajúci (null) alebo neplatný `fixtureList` nie je prázdny turnaj: so `rows: 0` by server jeho kurzy zmazal
      // -> taká odpoveď sa neposiela (fail closed), snaha sa zopakuje v ďalšom kole.
      const list = data.slugTournament.fixtureList;
      if (!Array.isArray(list)) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'GraphQL: chýba fixtureList turnaja'; return false; }
      const fx = fixtures(data.slugTournament, sport, light, this.collectAll);
      n += fx.length;
      await this.d.upload({url: STAKE_ORIGIN + '/_api/v1/graphql', body: key + (light ? '|l' : '|f'),
        data: {sport, path, light, rows: list.length, fx, ...(gw ? {page: i, more: list.length >= PAGE, pass} : {})},
        captured_at: this.d.now()});
      if (list.length < PAGE) { whole = true; break; }
    }
    if (!light) {
      this.stat.details++; this.stat.fixtures = n;
      // Plný dotaz nesie ten istý `fixtureList` (rovnaký výber polí) ako ľahký, takže celý prechod je aj
      // obnovou katalógu turnaja – bez tohto by sa ten istý zoznam čítal dvakrát (každých 20 s a 300 s)
      // a pri 169 turnajoch by ľahké zoznamy zjedli celé tempo a rotácia by sa nedostala na rad.
      if (whole) this.lightAt.set(key, n0);
    }
    return true;
  }
  wanted() {       // turnaje z plánu servera: "šport|kategória/turnaj"
    const p = this.d.plan() || {}, w = p.wanted && p.wanted.stake;
    return Array.isArray(w) ? w.map(String).filter(x => /^[a-z0-9-]+\|[a-z0-9-]+\/[a-z0-9-]+$/.test(x)) : [];
  }
  next() {
    const n = this.d.now();
    // okno rotácie je časové (nezávisí od toho, čo práve beží): `stake_full_batch` obnov za `stake_all_sec`
    if (this.auto && n - this.allAt >= this.allSec) { this.allAt = n; this.allCount = 0; }
    const full = this.dueFull(n), low = this.dueLow(n);
    // Priorita nesmie vyhladovať katalóg a rotáciu: keď je splatné oboje, poradie sa strieda, takže
    // splatná nižšia trieda dostane každú druhú požiadavku. Tempo (počet požiadaviek) sa nemení.
    // Príznaky striedania (`fair`, `fairLow`) sa prepínajú **len pre vybraný job**: `dueLow` je čistý
    // výber a zahodený kandidát (vyhrala priorita) ním nesmie pohnúť – inak sa striedanie posúva naprázdno
    // a jedna trieda nižšej úrovne (ľahké zoznamy vs rotácia) dostane celé okno.
    if (full && (!low || !this.fair)) { this.fair = !!low; return full; }
    if (low) {
      this.fair = false;
      if (low[0] !== 'disc') this.fairLow = low[0] === 'light';    // rotácia je `['full', …, true]`
      return low;
    }
    return full;
  }
  dueFull(n) {
    // 1. plné kurzy z plánu (priorita servera: najviac meškajúci voči cieľu).
    // Turnaj vypnutého športu (`stake_sports`) sa preskakuje ešte pred výberom: inak by najviac meškajúci
    // vypnutý turnaj vyhral a splatný turnaj povoleného športu by sa v tomto kole neobnovil vôbec.
    let pick = null, top = 0;
    for (const key of this.wanted()) {
      const [s, p] = key.split('|');
      if (!this.sports.includes(s)) continue;
      const late = (n - (this.fullAt.get(key) || 0)) / this.fullSec;
      if (late >= 1 && late > top) { top = late; pick = [s, p]; }
    }
    return pick && ['full', pick[0], pick[1]];
  }
  dueLow(n) {
    // 2. prehľad turnajov športu
    for (const s of this.sports) if (n - (this.discAt.get(s) || 0) >= this.discSec) return ['disc', s];
    const light = this.dueLight(n), rot = this.dueRotation(n);
    // Rotácia sa strieda s ľahkými zoznamami: pri 169 turnajoch a tempe 1/s je ľahký zoznam splatný stále,
    // takže bez striedania sa rotácia nespustí nikdy (turnaje mimo plánu by nedostali kurzy).
    // Strop `batch` za `allSec` drží cenu striedania: rotácia uberie najviac ten strop, potom ide rad ľahký zoznam.
    // Výber je čistý (bez prepínania `fairLow`) – ten prepína až `next()`, keď job naozaj vyberie.
    return light && (!rot || !this.fairLow) ? light : rot || light;
  }
  dueLight(n) {
    // 3. ľahký zoznam turnaja, ktorý najdlhšie čaká
    let lp = null, lt = 0;
    for (const s of this.sports) for (const p of this.tours.get(s) || []) {
      const age = n - (this.lightAt.get(s + '|' + p) || 0);
      if (age >= this.lightSec && age > lt) { lt = age; lp = [s, p]; }
    }
    return lp ? ['light', lp[0], lp[1]] : null;
  }
  dueRotation(n) {
    // 4. autonómna rotácia: ostatné objavené turnaje, najstaršie prvé, najviac `batch` za okno `allSec`.
    // Turnaje z plánu sa vynechávajú – tie číta priorita každých `fullSec`; bez toho by rotácia minula
    // celý strop na ne a turnaje bez iného zdroja ceny (plán ich nemá) by nedostali kurzy nikdy.
    if (!this.auto || this.allCount >= this.batch) return null;
    const planned = new Set(this.wanted());
    let bp = null, bt = 0;
    for (const s of this.sports) for (const p of this.tours.get(s) || []) {
      const key = s + '|' + p;
      if (planned.has(key)) continue;
      const age = n - (this.fullAt.get(key) || 0);
      if (age >= this.allSec && age > bt) { bt = age; bp = [s, p]; }
    }
    return bp ? ['full', bp[0], bp[1], true] : null;
  }
  overdue() {
    const n = this.d.now();
    return !!(this.dueFull(n) || this.dueRotation(n));
  }
  workload() {
    const n = this.d.now(), planned = new Set(this.wanted());
    let pending = 0, overdue = 0;
    for (const key of planned) if (this.sports.includes(key.split('|')[0])) {
      pending++; if (n - (this.fullAt.get(key) ?? -Infinity) >= this.fullSec) overdue++;
    }
    if (this.auto) for (const [sport, paths] of this.tours) for (const path of paths) {
      const key = sport + '|' + path;
      if (planned.has(key)) continue;
      pending++; if (n - (this.fullAt.get(key) ?? -Infinity) >= this.allSec) overdue++;
    }
    return {pending, overdue};
  }
  async step() {
    const job = this.next();
    if (!job) return false;
    try {
      if (job[0] === 'full') { if (job[3]) this.allCount++; await this.full(job[1], job[2]); }
      else if (job[0] === 'disc') await this.discover(job[1]);
      else await this.light(job[1], job[2]);
    } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.rounds++;
    return true;
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: 'stake', tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      adaptive_rate: this.adaptive.snapshot(this.workload()),
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.wanted().length, hot: 0, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: true, ok: s.ok, fail: s.fail, timeout: s.timeout,
      all_auto: this.auto ? 1 : 0, all_batch: this.allCount, all_sec: this.allSec, tours: [...this.tours.values()].reduce((k, v) => k + v.length, 0),
      disc_capped: [...this.capped].join(','),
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
