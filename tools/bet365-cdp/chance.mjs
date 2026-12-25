// Samostatný zberač Chance (prematch) – druhý kanál platformy Tipsport: chance.sk nesie bajtovo identické
// odpovede ako tipsport.sk (overené naživo 25. 12. 2026: 1043/1043 ID zápasov v zozname, 923/923 buniek
// v párovom detaile – surebet/bookmakers/chance/VERIFICATION.md). Požiadavky vykoná OTVORENÁ STRÁNKA
// https://www.chance.sk/kurzy (fetch v jej kontexte, serverová relácia z /kurzy), plánuje ich tento program.
// Zásady: len čítanie verejnej ponuky, žiadne prihlásenie, žiadne obchádzanie blokád ani challenge.
// Tempo: zdieľaný AdaptiveRate so stropmi z konfigurácie (centrálna bookmakers.json premietnutá do
// chance_* kľúčov cez siteCfg, legacy chance_rps); bez nastaveného stropu permit nič nepustí (fail closed).
// Pri 401/403/407/429/redirect/challenge zber STOJÍ 30 min a hlási sa bráne (/__surebet_blocked);
// Cloudflare challenge (cf-mitigated) sa na detaile objavuje intermitentne – neobchádza sa.
// Vrstvy: zoznam POST /rest/offer/v2/offer?limit=3000 (stránkovanie `page` pri pagination.nextPage),
// detail GET /rest/offer/v3/matches/<id>?fromResults=false pre wanted/hot z plánu brány.
// Prevody na kontrakt surebet-odds/1 robí surebet/bookmakers/chance/cdp_source.py na strane brány.
import {AdaptiveRate} from './adaptive-rate.mjs';

export const CHANCE_ORIGIN = 'https://www.chance.sk';
export const CHANCE_HOME = CHANCE_ORIGIN + '/kurzy';
export const LIST_PATH = '/rest/offer/v2/offer?limit=3000';
export const listBody = ({limit = 3000, page = 1} = {}) => {
  const b = {results: false, highlightAnyTime: false, limit, order: 'DATESTART', matchViewFilters: [], withLive: false};
  if (page > 1) b.page = page;
  return b;
};
export const detailPath = id => `/rest/offer/v3/matches/${encodeURIComponent(id)}?fromResults=false`;

// host = stránka, v ktorej sa požiadavka smie vykonať (chance.sk). Žiadne hlavičky identity sa nepridávajú –
// je to obyčajný fetch stránky, ktorej reláciu spravuje prehliadač. Pri odmietnutí sa vracia len bezpečná
// diagnostika: status, Retry-After a cf-mitigated challenge.
export const fetchExpression = (path, body) => `(async () => { try {
  if (location.origin !== ${JSON.stringify(CHANCE_ORIGIN)}) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(25000)${body ? `, method: 'POST', headers: {'Content-Type': 'application/json'}, body: ${JSON.stringify(JSON.stringify(body))}` : ''}});
  if (r.type === 'opaqueredirect') return JSON.stringify({s: 'redirect'});
  const diag = {retry: r.headers.get('Retry-After')};
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', ...diag});
  if (!r.ok) return JSON.stringify({s: r.status, ...diag});
  const t = await r.text();
  return t.length > 8e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

const BLOCK_SEC = 30 * 60;        // pri odmietnutí zber stojí 30 min (rovnako ako tipsport/doxxbet)
const PAGE_SAFETY_LIMIT = 500;    // strop stránok jedného discovery passu
const RESPONSE_CAP = 8e6;         // strop tela odpovede (zoznam ~1,7 MB)

export class ChanceCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan(), say(...), cfg, load(), save(obj),
  //     off(), paused(), networkPaced, api?}
  constructor(d) {
    this.d = d;
    this.site = 'chance';
    // echo pre main.mjs: tempo rieši sieťový permit karty cez this.adaptive – kolektor nepaceuje dvakrát
    this.networkPaced = d.networkPaced === true;
    const c = d.cfg || {};
    this.roundSec = Math.max(15, Number(c.chance_round_sec) || 60);
    // Strop: centrálna položka (bookmakers_central z siteCfg) má prednosť; legacy chance_rps inak.
    // Predvolené 1/3/s je historicky overené tempo chance.sk (legacy kanál 12. 11. 2026); centrála môže len
    // znížiť (effective_ceiling_rps) – technický strop technical_max_rps.
    const central = c.bookmakers_central && typeof c.bookmakers_central === 'object' ? c.bookmakers_central : null;
    let hard;
    if (central) {
      const eff = Number(central.effective_ceiling_rps), tech = Number(central.technical_max_rps);
      hard = Math.min(Number.isFinite(tech) && tech > 0 ? tech : 10, Number.isFinite(eff) && eff > 0 ? eff : 0);
    } else {
      const legacy = Number(c.chance_rps);
      hard = Number.isFinite(legacy) && legacy > 0 ? legacy : 1 / 3;
    }
    this.hard = hard;
    this.adaptive = new AdaptiveRate(d, 'chance', hard > 0 ? hard : 1e-9, 1, hard > 0 ? hard : 1e-9);
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.lastListAt = 0;
    this.lastDetail = new Map(); this.attempt = new Map();
    this.stat = {ok: 0, fail: 0, timeout: 0, requests: 0, lists: 0, details: 0, lastStatus: 0,
      lastOk: 0, lastFail: 0, born: d.now(), err: ''};
    this.wrongHost = 0; this.pageFail = 0; this.failStreak = 0;
    this.disposed = false;
    this.admitted = 0;
  }
  get rate() { return this.adaptive.current; }
  blocked() { return this.d.now() < this.blockedUntil; }
  configured() { return this.hard > 1e-9; }
  wanted() { const w = (this.d.plan() || {}).wanted; return Array.isArray(w && w[this.site]) ? [...new Set(w[this.site].map(String))] : []; }
  hot() { const p = this.d.plan() || {}; const fresh = Number.isFinite(p.at) && this.d.now() - p.at < 60; const h = p.hot; return fresh && Array.isArray(h && h[this.site]) ? [...new Set(h[this.site].map(String))] : []; }
  due(id, goalSec) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= goalSec && n - (this.attempt.get(id) || 0) >= 30; }

  // Jedna požiadavka cez kartu; pacuje ju sieťový permit (main.mjs) cez this.adaptive – tu sa nečaká.
  async fetch(path, body) {
    const started = this.d.now();
    this.stat.requests++; this.admitted++;
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(path, body))); }
    catch (e) { this.stat.timeout++; this.stat.lastFail = this.d.now(); this.pageFail++; this.failStreak++; return null; }
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === 'challenge' || r.s === 'redirect' || r.s === 401 || r.s === 403 || r.s === 407 || r.s === 429) {
      this.blockedUntil = this.d.now() + BLOCK_SEC;
      this.d.save && this.d.save({blockedUntil: this.blockedUntil});
      try {
        await this.d.upload({url: CHANCE_ORIGIN + '/__surebet_blocked', body: null,
          data: {status: String(r.s), retry: r.retry || null}, captured_at: this.d.now()});
      } catch (_) {}
      this.d.say && this.d.say('Chance: HTTP ' + r.s + ' – zber 30 min stojí (challenge/blok sa neobchádza)');
      return null;
    }
    if (r.s !== 200) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.failStreak++; if (r.s === 0) this.pageFail++; return null; }
    let data;
    try { data = JSON.parse(r.t); } catch (_) { this.stat.fail++; this.stat.lastFail = this.d.now(); this.failStreak++; return null; }
    this.pageFail = 0; this.failStreak = 0; this.stat.ok++; this.stat.lastOk = this.d.now();
    return {data, started};
  }

  async upload(path, body, data, started) {
    await this.d.upload({url: CHANCE_ORIGIN + path, body: body || null, data,
      captured_at: this.d.now(), started_at: started});
  }

  // Jeden discovery pass: stránky 1..N, kým pagination.nextPage nie je true (strop PAGE_SAFETY_LIMIT).
  async discovery() {
    for (let page = 1; page <= PAGE_SAFETY_LIMIT; page++) {
      if (this.blocked() || this.d.off()) return;
      const body = listBody({page});
      const r = await this.fetch(LIST_PATH, body);
      if (!r) return;
      await this.upload(LIST_PATH, body, r.data, r.started);
      this.stat.lists++;
      this.lastListAt = this.d.now();
      const pg = r.data && r.data.pagination;
      if (!pg || pg.nextPage !== true) return;       // koniec zoznamu
    }
  }

  // Najdlhšie neobnovený detail z wanted/hot; hot (blízko surebetu) má kratší cieľ a prednosť.
  nextDetail() {
    const hot = new Set(this.hot());
    const ids = [...hot, ...this.wanted().filter(id => !hot.has(id))];
    let pick = null, oldest = Infinity;
    ids.forEach((id, i) => {
      const goal = hot.has(id) ? 15 : (i < 15 ? 45 : i < 60 ? 240 : 360);
      if (!this.due(id, goal)) return;
      const t = this.lastDetail.get(id) || 0;
      if (t < oldest) { oldest = t; pick = id; }
    });
    return pick;
  }

  async detail(id) {
    this.attempt.set(id, this.d.now());
    const path = detailPath(id);
    const r = await this.fetch(path, null);
    if (!r) return;
    const m = r.data && r.data.match;
    if (!m || String(m.id) !== String(id)) {         // poistka: odpoveď musí byť o tom istom zápase
      this.stat.fail++; this.stat.lastFail = this.d.now(); this.failStreak++;
      return;
    }
    this.lastDetail.set(id, this.d.now());
    this.stat.details++;
    await this.upload(path, null, r.data, r.started);
  }

  state() {
    return {site: this.site, rate: this.rate, hard: this.hard, blockedUntil: this.blockedUntil || null,
      configured: this.configured(), stat: this.stat, details: this.lastDetail.size};
  }

  async run(stopped) {
    let stateAt = 0;
    for (;;) {
      if (stopped()) { this.disposed = true; return 'stopped'; }
      if (this.wrongHost >= 3 || this.pageFail >= 8) { this.disposed = true; return 'page'; }
      const n = this.d.now();
      if (n - stateAt >= 20) {
        stateAt = n;
        try { await this.d.upload({url: CHANCE_ORIGIN + '/__surebet_state', body: null, data: this.state(), captured_at: n}); } catch (_) {}
      }
      if (!this.configured()) { await this.d.sleep(5000); continue; }   // bez stropu sa nepýta vôbec (fail closed)
      if (this.blocked() || this.d.off() || (this.d.paused && this.d.paused())) { await this.d.sleep(500); continue; }
      if (n - this.lastListAt >= this.roundSec) { await this.discovery(); continue; }
      const id = this.nextDetail();
      if (id) { await this.detail(id); continue; }
      if (this.failStreak >= 3) { await this.d.sleep(60_000); this.failStreak = 0; continue; }
      await this.d.sleep(500);
    }
  }
}
