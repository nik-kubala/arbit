// Druhý kanál k Tipsportu: chance.sk patrí tej istej skupine a má TIE ISTÉ čísla zápasov aj kurzy. Overené 12. 11. 2026:
// zoznam futbalu 701 z 701 zápasov s rovnakými piatimi kurzami, detail Anglicko – Chorvátsko 112 zo 112 kurzov vrátane čísel výberov.
// Neprihlásená karta chance.sk v okne automatu sťahuje časť DETAILOV spárovaných zápasov, aby ich Tipsport (strop 1/s) stíhal
// obnovovať častejšie. Zoznamy, overenia tipov a zápasy blízko surebetu ostávajú na Tipsporte.
// Opatrné tempo (predvolene 1 za 3 s, technický strop 1/s); trvalý zákaz via „chance“ nezastaví Tipsport.
// Keď stojí primárny Tipsport, pomocný kanál ho nenahrádza.
// Odpoveď sa posiela na server pod adresou Tipsportu (rovnaké číslo zápasu, rovnaký tvar dát) – server netreba meniť.
import {detailPath, trimDetail, fetchExpression, TIPSPORT_ORIGIN} from './tipsport.mjs';
import {siteOff, looksHtml} from './plan.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';

export const CHANCE_ORIGIN = 'https://www.chance.sk';
export const CHANCE_HOME = CHANCE_ORIGIN + '/kurzy';

export class ChanceCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted, primary() -> zberač Tipsportu | null, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    const c = d.cfg || {};
    const legacy = Math.min(1, Math.max(0.1, Number(c.chance_rps) || 1 / 3));
    this.adaptive = new AdaptiveRate(d, 'chance', legacy, 1, 1, true);
    this.from = Number.isFinite(Number(c.chance_from)) && c.chance_from !== null && c.chance_from !== undefined ? Math.max(0, Math.floor(Number(c.chance_from))) : 15;
    this.goal = Math.max(60, Number(c.chance_goal_sec) || 120);
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.last = 0; this.lastDetail = new Map(); this.attempt = new Map();
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, born: d.now(), err: '', details: 0, mismatch: 0};
    this.failStreak = 0; this.wrongHost = 0; this.pageFail = 0; this.stopped = false;
  }
  get rate() { return this.adaptive.current; }
  blocked() { return this.adaptive.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, 'chance'); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  primaryDown() { const p = this.d.primary && this.d.primary(); return !p || p.blocked(); }
  // Ktoré zápasy patria tomuto kanálu: nepárne čísla zápasov od (from + 1). miesta v zozname spárovaných (prvé miesta sú najbližšie
  // k surebetu a ostávajú na Tipsporte). Podľa čísla zápasu, aby sa delenie nemenilo pri každej zmene poradia.
  mine(id, i) { return i >= this.from && Number(String(id).slice(-1)) % 2 === 1; }
  // Pracuje tento kanál práve teraz? Ak nie, Tipsport si jeho zápasy berie späť.
  healthy() { return !this.stopped && !this.blocked() && !this.primaryDown() && this.failStreak < 3 && this.wrongHost < 3; }
  takes(id, i) { return this.healthy() && this.mine(id, i); }
  ids(kind) {
    const p = this.d.plan() || {};
    if (kind === 'hot' && !(Number.isFinite(p.at) && this.d.now() - p.at < 60)) return [];
    const w = p[kind];
    return Array.isArray(w && w.tipsport) ? [...new Set(w.tipsport.map(String))].filter(x => /^\d+$/.test(x)) : [];
  }
  due(id) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= this.goal && n - (this.attempt.get(id) || 0) >= 30; }
  workload() {
    const hot = new Set(this.ids('hot')), want = this.ids('wanted').filter(id => !hot.has(id));
    let pick = null, oldest = Infinity, pending = 0, overdue = 0;
    want.forEach((id, i) => {
      if (!this.mine(id, i)) return;
      pending++;
      if (!this.due(id)) return;
      overdue++;
      const t = this.lastDetail.get(id) || 0;
      if (t < oldest) { oldest = t; pick = id; }
    });
    return {pick, pending, overdue};
  }
  next() { return this.workload().pick; }
  async detail(id) {       // jedna požiadavka; volá sa len z jednej slučky, takže nikdy nebežia dve naraz
    id = String(id);
    if (!await this.adaptive.pace(() => !this.healthy()) || !this.healthy()) return null;
    const started = this.d.now(), observe = (outcome, retry = 0) =>
      this.adaptive.observe(started, outcome, 'refresh', !!this.refreshPressure, retry);
    this.attempt.set(id, started);
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(detailPath(id), null, 'chance.sk'))); }
    catch (e) { if (e?.code !== 'CDP_NOT_SENT') observe('transient'); this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.last; this.stat.lastStatus = -1; this.pageFail++; this.failStreak++; return null; }
    this.last = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    const retry = retryAfter(r.retry, this.last);
    let data;
    if (r.s === 200) {
      try { data = JSON.parse(r.t); }
      catch (_) { if (looksHtml(r.t)) r.s = 'challenge'; }
    }
    if (restrictedStatus(r.s)) {
      this.blockedUntil = this.last + Math.max(1800, retry);
      this.adaptive.restrict(started, 'refresh', Math.max(0.1, this.rate * 0.75), this.blockedUntil);
      await this.d.upload({url: TIPSPORT_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}, via: 'chance'});
      this.d.say?.(`Chance: ${r.s === 'challenge' ? 'overenie' : 'HTTP ' + r.s} – zber zastavený.`);
      return null;
    }
    if (r.s !== 200) { observe(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.last; this.failStreak++; if (r.s === 0) this.pageFail++; return null; }
    if (!this.healthy()) return null;
    this.pageFail = 0;
    // poistka: odpoveď musí byť o tom istom zápase, inak sa na server neposiela
    if (!data || !data.match || String(data.match.id) !== id) { observe('invalid'); this.stat.mismatch++; this.stat.fail++; this.stat.lastFail = this.last; this.failStreak++; return null; }
    observe('ok');
    this.failStreak = 0; this.stat.ok++; this.stat.lastOk = this.d.now(); this.stat.details++;
    this.lastDetail.set(id, this.d.now());
    await this.d.upload({url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/' + id, body: null, data: this.collectAll ? data : trimDetail(data), via: 'chance', captured_at: this.d.now()});
    return data;
  }
  async step() {
    if (!this.healthy()) return false;
    const {pick: id, overdue} = this.workload();
    this.refreshPressure = overdue > 1;
    if (!id) return false;
    try { await this.detail(id); } catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
    return true;
  }
  state() {
    const {pending, overdue} = this.workload();
    return {site: 'chance', rps: this.rate, blocked_for: Math.max(0, this.blockedUntil - this.d.now()),
      adaptive_rate: this.adaptive.snapshot({pending, overdue})};
  }
  async run(stopped) {
    let stateAt = 0;
    for (;;) {
      if (stopped()) { this.stopped = true; return 'stopped'; }
      if (this.wrongHost >= 3 || this.pageFail >= 8) { this.stopped = true; return 'page'; }
      // po troch chybách za sebou minútu počkať a skúsiť znova (medzitým všetko berie Tipsport)
      if (this.failStreak >= 3 && this.d.now() - this.stat.lastFail >= 60) this.failStreak = 2;
      const n = this.d.now();
      if (n - stateAt >= 20) {
        stateAt = n;
        try { await this.d.upload({url: CHANCE_ORIGIN + '/__surebet_state', body: null, data: this.state()}); } catch (_) {}
      }
      if (!(await this.step())) await this.d.sleep(500);
    }
  }
}
