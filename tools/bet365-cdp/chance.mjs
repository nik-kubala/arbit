// Samostatný zberač ChanceSK (prematch) – druhý kanál platformy Tipsport: rovnaká štruktúra ponuky
// ako tipsport.sk (vzorka z 25. 12. 2026: 1043/1043 ID zápasov v zozname, 923/923 buniek
// v párovom detaile – surebet/bookmakers/chance/VERIFICATION.md). Požiadavky vykoná OTVORENÁ STRÁNKA
// https://www.chance.sk/kurzy (fetch v jej kontexte, serverová relácia z /kurzy), plánuje ich tento program.
// Zásady: len čítanie verejnej ponuky, žiadne prihlásenie, žiadne obchádzanie blokád ani challenge.
//
// Rozpočet (fail closed): tempo existuje LEN ako explicitná dvojica platných stropov z centrálnej
// konfigurácie (bookmakers.json → siteCfg `bookmakers_central`: `effective_ceiling_rps` AJ
// `technical_max_rps` musia byť kladné čísla; hard = min(z nich)). Žiadny legacy `chance_rps`, žiadny
// predvolený 1/3/s ani skrytý technický fallback 10 – bez platného rozpočtu kolektor nevykoná žiadnu
// požiadavku a main.mjs ani neotvorí kartu. Výsledok každej vlastnej požiadavky ide do
// `AdaptiveRate.observe` (učenie tempa); `admitted` počíta výhradne sieťový permit
// (createBudgetPermit), kolektor ho neinkrementuje (žiadne dvojité počítanie).
//
// Odmietnutie (401/403/407/429/redirect/challenge – vrátane HTTP 200 s HTML telom namiesto JSON, čo je
// Cloudflare challenge): lokálny STOP s rešpektovaným Retry-After (aj nad 30 min; strop 24 h je
// MAX_RETRY_AFTER v adaptive-rate.mjs) + hlásenie bráne (/__surebet_blocked); trvalý zákaz vlastní brána.
// Challenge sa neobchádza. Do stavu/telemetrie sa ukladajú len bezpečné diagnostiky (status, Retry-After,
// cesta bez query) – nikdy raw výnimky ani telo payloadu.
//
// Zlyhaný discovery (transport, 503/5xx, malformovaný JSON, chybná štruktúra) sa NEOPAKUJE v tesnej
// slučke: pred ďalším dispatchom platí backoff (`listRetryAt`, rastúci s failStreak) a adaptívna pauza
// (observe('transient', retry) brzdí AdaptiveRate). `lastListAt`/`lastDetail` sa aktualizujú len po
// úspechu – žiadna falošná čerstvosť po zlyhaní.
//
// Vrstvy: zoznam POST /rest/offer/v2/offer?limit=3000 (stránkovanie `page` pri pagination.nextPage),
// detail GET /rest/offer/v3/matches/<id>?fromResults=false pre wanted/hot z plánu brány. Cieľ obnovy
// hot je primeraný aktuálnemu tempu; pri súbežnom dopyte sa po troch hot obslúži jeden wanted.
// Stupne wanted sa počítajú podľa indexu vo wanted. Prevody na kontrakt surebet-odds/1
// robí surebet/bookmakers/chance/cdp_source.py na strane brány.
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
import {looksHtml} from './plan.mjs';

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
// diagnostika: status, Retry-After a cf-mitigated challenge; raw výnimky sa neprenášajú.
export const fetchExpression = (path, body) => `(async () => { try {
  if (location.origin !== ${JSON.stringify(CHANCE_ORIGIN)}) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(25000)${body ? `, method: 'POST', headers: {'Content-Type': 'application/json'}, body: ${JSON.stringify(JSON.stringify(body))}` : ''}});
  if (r.type === 'opaqueredirect') return JSON.stringify({s: 'redirect'});
  const diag = {retry: r.headers.get('Retry-After')};
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', ...diag});
  if (!r.ok) return JSON.stringify({s: r.status, ...diag});
  const t = await r.text();
  return t.length > 8e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0}); } })()`;

const PAGE_SAFETY_LIMIT = 500;    // strop stránok jedného discovery passu
const DENY_FLOOR_SEC = 1800;      // lokálny STOP pri odmietnutí je najmenej 30 min; Retry-After ho predĺži

export class ChanceCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan(), say(...), cfg, load(), save(obj),
  //     off(), paused(), networkPaced}
  constructor(d) {
    this.d = d;
    this.site = 'chance';
    // echo pre main.mjs: tempo rieši sieťový permit karty cez this.adaptive – kolektor nepaceuje dvakrát
    this.networkPaced = d.networkPaced === true;
    const c = d.cfg || {};
    this.roundSec = Math.max(15, Number(c.chance_round_sec) || 60);
    // Fail closed: rozpočet len z explicitnej centrálnej položky (main.mjs bez neho kartu ani neotvorí).
    // Oba stropy musia byť platné kladné čísla – žiadny legacy fallback ani predvolené tempo.
    const central = c.bookmakers_central && typeof c.bookmakers_central === 'object' ? c.bookmakers_central : null;
    const eff = central ? Number(central.effective_ceiling_rps) : NaN;
    const tech = central ? Number(central.technical_max_rps) : NaN;
    const hard = central && Number.isFinite(eff) && eff > 0 && Number.isFinite(tech) && tech > 0
      ? Math.min(tech, eff) : 0;
    const initRaw = central ? Number(central.initial_rps) : NaN;
    const initial = hard > 0 && Number.isFinite(initRaw) && initRaw > 0 ? Math.min(hard, initRaw) : hard;
    this.hard = hard;
    this.adaptive = new AdaptiveRate(d, 'chance', initial, 1, hard);
    const st = (d.load && d.load()) || {};
    this.deniedUntil = Number(st.blockedUntil) || 0;
    this.lastListAt = 0;
    this.listRetryAt = 0;          // backoff pred ďalším dispatchom discovery po zlyhaní
    this.hotStreak = 0;
    this.lastDetail = new Map(); this.attempt = new Map();
    this.stat = {ok: 0, fail: 0, timeout: 0, requests: 0, lists: 0, details: 0, lastStatus: 0,
      lastOk: 0, lastFail: 0, born: d.now(), err: ''};
    this.wrongHost = 0; this.pageFail = 0; this.failStreak = 0;
    this.disposed = false;
  }
  get rate() { return this.adaptive.current; }
  get blockedUntil() { return Math.max(this.deniedUntil, this.adaptive.backoff); }
  blocked() { return this.d.now() < this.blockedUntil; }
  configured() { return this.hard > 0; }
  wanted() { const w = (this.d.plan() || {}).wanted; return Array.isArray(w && w[this.site]) ? [...new Set(w[this.site].map(String))] : []; }
  hot() { const p = this.d.plan() || {}; const fresh = Number.isFinite(p.at) && this.d.now() - p.at < 60; const h = p.hot; return fresh && Array.isArray(h && h[this.site]) ? [...new Set(h[this.site].map(String))] : []; }
  due(id, goalSec) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= goalSec && n - (this.attempt.get(id) || 0) >= 30; }

  // Jedna požiadavka cez kartu; pacuje ju sieťový permit (main.mjs) cez this.adaptive – tu sa nečaká.
  // Vracia {data, started, captured} len pri úspechu so validnou štruktúrou, inak null.
  // kind: 'discovery' (zoznam) | 'refresh' (detail); expectId: poistka ID pri detaile.
  async fetch(path, body, kind, expectId = null) {
    const started = this.d.now();
    this.stat.requests++;          // vlastné požiadavky; `admitted` počíta výhradne sieťový permit
    const observe = (outcome, retry = 0) => this.adaptive.observe(started, outcome, kind, false, retry);
    const fail = (err, outcome = null, retry = 0) => {
      if (outcome) observe(outcome, retry);
      this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = err; this.failStreak++;
      return null;
    };
    let r;
    try {
      r = JSON.parse(await this.d.evalAsync(fetchExpression(path, body)));
      if (!r || typeof r !== 'object' || !(Number.isInteger(r.s) || r.s === 'redirect' || r.s === 'challenge')) {
        throw new Error('envelope');
      }
    } catch (_) {
      // Neplatná obálka CDP – nie dôkaz o stave stránky; zrušený permit počas pauzy sa nepočíta.
      if (this.adaptive.paused() || this.blocked()) return null;
      this.stat.timeout++; this.pageFail++;
      return fail('cdp_envelope', 'transient');
    }
    const captured = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === -3) return fail('response_too_big', 'invalid');
    const retry = retryAfter(r.retry, captured);
    let data = null;
    if (r.s === 200) {
      try { data = JSON.parse(r.t); } catch (_) {
        if (looksHtml(r.t)) r.s = 'challenge';       // HTTP 200 s HTML telom = challenge, nie dáta
        else return fail('invalid_json', 'invalid');
      }
    }
    if (r.s === 'challenge' || r.s === 'redirect' || restrictedStatus(r.s)) {
      // Odmietnutie: lokálny STOP (najmenej 30 min, Retry-After aj nad 30 min) + hlásenie bráne.
      this.deniedUntil = Math.max(this.deniedUntil, captured + Math.max(DENY_FLOOR_SEC, retry));
      if (r.s === 429) this.adaptive.rateLimited(started, kind, Math.max(60, retry));
      else this.adaptive.restrict(started, kind, Math.max(0.2, this.rate * 0.75), this.deniedUntil);
      // Len bezpečná diagnostika vedľa zákazu – nie telo, query ani raw výnimky z payloadu.
      this.d.save && this.d.save({blockedUntil: this.deniedUntil, last_denial: {
        received_at: captured, operation: kind, path: String(path).split('?')[0],
        status: String(r.s), retry_after_sec: r.retry ? retry : null}});
      try {
        await this.d.upload({url: CHANCE_ORIGIN + '/__surebet_blocked', body: null,
          data: {status: String(r.s), until: this.deniedUntil * 1000}, captured_at: captured});
      } catch (_) {}
      this.d.say && this.d.say('Chance: HTTP ' + r.s + ' – zber stojí (challenge/blok sa neobchádza)');
      return fail('HTTP ' + r.s);
    }
    if (r.s !== 200) {
      if (r.s === 0) this.pageFail++;
      return fail('HTTP ' + r.s, statusOf(r.s), retry);   // 0/5xx = transient -> adaptívna brzda
    }
    // Štruktúra: discovery musí niesť offerSuperSports + pagination; detail match so zhodným ID.
    if (kind === 'discovery') {
      if (!data || typeof data !== 'object' || !Array.isArray(data.offerSuperSports)
          || !data.pagination || typeof data.pagination !== 'object') {
        return fail('bad_structure', 'invalid');
      }
    } else if (!data || typeof data !== 'object' || !data.match || typeof data.match !== 'object'
        || (expectId !== null && String(data.match.id) !== String(expectId))) {
      return fail('bad_structure', 'invalid');
    }
    observe('ok');
    this.stat.ok++; this.stat.lastOk = captured; this.pageFail = 0; this.failStreak = 0;
    return {data, started, captured};
  }

  async upload(path, body, data, started) {
    await this.d.upload({url: CHANCE_ORIGIN + path, body: body || null, data,
      captured_at: this.d.now(), started_at: started});
  }

  // Jeden discovery pass: stránky 1..N, kým pagination.nextPage nie je true (strop PAGE_SAFETY_LIMIT).
  async discovery(stopped = () => false) {
    if (this.d.now() < this.listRetryAt) return;   // backoff pred dispatchom (nie tesná slučka)
    for (let page = 1; page <= PAGE_SAFETY_LIMIT; page++) {
      if (stopped() || this.blocked() || this.d.off()) return;
      const body = listBody({page});
      const r = await this.fetch(LIST_PATH, body, 'discovery');
      if (!r) { this._scheduleListRetry(); return; }
      await this.upload(LIST_PATH, body, r.data, r.started);
      this.stat.lists++;
      this.lastListAt = this.d.now();               // len po úspechu – žiadna falošná čerstvosť
      if (r.data.pagination.nextPage !== true) return;       // koniec zoznamu
    }
  }

  _scheduleListRetry() {
    // Zlyhaný discovery (503/malformed JSON/chybná štruktúra/transport) sa neopakuje hneď:
    // ďalší pokus až po pauze rastúcej s failStreak (60 s až 300 s).
    const pause = Math.min(300, 60 * 2 ** Math.min(Math.max(0, this.failStreak - 1), 2));
    this.listRetryAt = Math.max(this.listRetryAt, this.d.now() + pause);
  }

  // Najstarší splatný detail v každej skupine zvlášť. Spoločné poradie by pri veľkej
  // ponuke uprednostnilo všetky prvé stiahnutia pred každou ďalšou obnovou hot.
  nextDetail() {
    const hot = new Set(this.hot());
    const wanted = this.wanted().filter(id => !hot.has(id));
    // Cieľ hot primeraný aktuálnemu tempu: dopyt hot (počet / cieľ) nepresiahne ponuku – inak by
    // pri nízkom tempe hot (pevných 15 s je nedosiahnuteľných) trvalo vytláčal wanted mimo top 60 hot.
    const hotGoal = Math.max(15, Math.ceil(hot.size / Math.max(this.rate, 0.05)) + 5);
    const oldest = (ids, goal) => {
      let pick = null, oldestAt = Infinity, i = 0;
      for (const id of ids) {
        if (!this.due(id, goal(i++))) continue;
        // Neúspešný pokus posunie poradie, nikdy čas potvrdenia ceny.
        const at = Math.max(this.lastDetail.get(id) || 0, this.attempt.get(id) || 0);
        if (at < oldestAt) { oldestAt = at; pick = id; }
      }
      return pick;
    };
    const priority = oldest(hot, () => hotGoal);
    if (priority === null || this.hotStreak >= 3) {
      const regular = oldest(wanted, i => i < 15 ? 45 : i < 60 ? 240 : 360);
      if (regular !== null) { this.hotStreak = 0; return regular; }
    }
    if (priority !== null) this.hotStreak = Math.min(3, this.hotStreak + 1);
    return priority;
  }

  async detail(id) {
    this.attempt.set(id, this.d.now());
    const path = detailPath(id);
    const r = await this.fetch(path, null, 'refresh', id);
    if (!r) return;
    this.lastDetail.set(id, this.d.now());          // len po úspechu
    this.stat.details++;
    await this.upload(path, null, r.data, r.started);
  }

  state() {
    return {site: this.site, rate: this.rate, hard: this.hard, blockedUntil: this.blockedUntil || null,
      configured: this.configured(), stat: this.stat, details: this.lastDetail.size};
  }

  async run(stopped) {
    let stateAt = 0, backoffUntil = 0;
    for (;;) {
      if (stopped()) { this.disposed = true; return 'stopped'; }
      if (this.wrongHost >= 3 || this.pageFail >= 8) { this.disposed = true; return 'page'; }
      const n = this.d.now();
      if (n - stateAt >= 20) {
        stateAt = n;
        try { await this.d.upload({url: CHANCE_ORIGIN + '/__surebet_state', body: null, data: this.state(), captured_at: n}); } catch (_) {}
        if (stopped()) { this.disposed = true; return 'stopped'; }
      }
      if (!this.configured()) { await this.d.sleep(5000); continue; }   // bez rozpočtu ani fetch (fail closed)
      if (this.blocked() || this.d.off() || (this.d.paused && this.d.paused()) || this.adaptive.paused()) {
        await this.d.sleep(500); continue;
      }
      // Backoff PRED dispatchom: pri opakovaných zlyhaniach sa najprv čaká, až potom sa čokoľvek
      // odošle – discovery-due vetva nesmie preskočiť kontrolu failStreak (review P2).
      if (this.failStreak >= 3) {
        if (!backoffUntil) backoffUntil = n + 60;
        if (n < backoffUntil) {
          await this.d.sleep(Math.min(500, Math.ceil((backoffUntil - n) * 1000)));
          continue;
        }
        backoffUntil = 0;
        this.failStreak = 0;
        this.listRetryAt = Math.max(this.listRetryAt, this.d.now() + 60);
        continue;
      }
      if (n - this.lastListAt >= this.roundSec && n >= this.listRetryAt && !this.adaptive.paused()) {
        await this.discovery(stopped); continue;
      }
      const id = this.nextDetail();
      if (id) { await this.detail(id); continue; }
      await this.d.sleep(500);
    }
  }
}
