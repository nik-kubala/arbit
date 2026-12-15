// Jeden regulátor na zdroj. Prístupové zákazy patria ďalej bráne/denial store, nie učeniu tempa.
const BUCKETS = [25, 50, 100, 175, 250, 350, 500, 750, 1000, 1500, 2500, 5000, 10000, 20000, 40000, 60000];
const number = (v, fallback) => Number.isFinite(Number(v)) && v !== null && v !== '' ? Number(v) : fallback;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
export const rateDisabled = (cfg, site) => number(cfg[`${site}_hard_max_rps`], 1) <= 0;
const round = n => Math.round(n * 1000) / 1000;
function addSample(hist, ms) {
  const i = BUCKETS.findIndex(x => x >= ms);
  hist[i < 0 ? BUCKETS.length - 1 : i]++;
}
function quantile(hist, n, p) {
  if (!n) return null;
  let target = Math.ceil(n * p);
  for (let i = 0; i < hist.length; i++) if ((target -= hist[i]) <= 0) return BUCKETS[i];
  return null;
}
const REASONS = new Set(['transient_errors', 'retry_after', 'latency', 'healthy_recovery', 'freshness_pressure', 'access_restricted']);
const cleanHistory = v => Array.isArray(v) ? v.slice(-8).filter(a => a && REASONS.has(a.reason) &&
  [a.at, a.from, a.to, a.ceiling].every(Number.isFinite)).map(({at, from, to, ceiling, reason}) => ({at, from, to, ceiling, reason})) : [];
export const statusOf = s => s === 0 || (s >= 500 && s < 600) ? 'transient' : 'other';
export const restrictedStatus = s => s === 401 || s === 403 || s === 407 || s === 429 || s === 'challenge';

export function retryAfter(raw, now) {
  if (typeof raw !== 'string' || !raw.trim()) return 0;
  const v = /^\d+$/.test(raw.trim()) ? Number(raw) : Date.parse(raw) / 1000 - now;
  return Number.isFinite(v) ? Math.max(0, Math.ceil(v)) : 0;
}

export class AdaptiveRate {
  constructor(d, site, legacyRps, margin = 1, hardLimit = legacyRps, endGap = false, legacyFloor = 0.05) {
    this.d = d;
    this.margin = margin;
    this.endGap = endGap;
    const cfg = d.cfg || {}, get = (key, fallback) => number(cfg[`${site}_${key}`], fallback);
    const saved = (d.load && d.load()) || {}, s = saved.adaptive_rate || {};
    this.hard = clamp(get('hard_max_rps', legacyRps), 0, hardLimit);
    this.initial = clamp(get('initial_rps', legacyRps), Math.min(0.05, this.hard), this.hard);
    this.floor = Math.min(this.hard, Math.max(0.05, this.initial / 4));
    const initialCeiling = clamp(get('adaptive_ceiling_rps', this.initial), this.initial, this.hard);
    this.ceiling = clamp(number(s.ceiling, initialCeiling), this.initial, this.hard);
    const legacyCap = clamp(number(saved.cap, this.initial), Math.min(legacyFloor, this.ceiling), this.ceiling);
    this.current = clamp(number(s.current, legacyCap), this.floor, this.ceiling);
    this.windowSec = clamp(get('rate_window_sec', 900), 60, 3600);
    this.backoff = Math.max(0, number(s.backoff, 0));
    this.strikes = clamp(number(s.strikes, 0), 0, 8);
    this.baseline = clamp(number(s.baseline, 0), 0, BUCKETS.at(-1));
    this.adjustments = cleanHistory(s.adjustments);
    // Naučený strop z explicitného aplikačného limitu zdroja (rateLimited): rast tempa ho neprekročí.
    this.limit = s.limit === null || s.limit === undefined ? null : clamp(number(s.limit, this.hard), this.floor, this.hard);
    this.limitAt = number(s.limitAt, 0);
    this.lastChange = Math.min(d.now(), number(s.lastChange, 0));
    this.last = -Infinity;
    this.seq = Promise.resolve();
    this.streak = this.pressureWindows = 0;
    this.lastWindow = null;
    this.reset(d.now());
  }
  reset(now) {
    this.since = Math.max(now, this.backoff);
    this.n = this.ok = this.transient = this.pressure = this.discovery = this.refresh = 0;
    this.latencies = [];
    this.waitHist = BUCKETS.map(() => 0);
    this.timed = this.waitCount = 0;
  }
  paused() { return !this.hard || this.d.now() < this.backoff; }
  // Pozadie vlastnej stránky (jej vlastné fetch/WS časovače) čerpá ten istý rozpočet: efektívne tempo
  // vlastných požiadaviek je current − background. Rozpočet zjedený pozadím = žiadne vlastné požiadavky,
  // kým sa pozadie neukončí (zavretie karty) alebo nezníži; zákaz sa preveruje pravidelne.
  setBackground(rps) { this.background = Math.max(0, Number(rps) || 0); }
  effective() { return Math.max(0, this.current - (this.background || 0)); }
  async pace(isOff) {
    // Počas čakania sa tempo aj zákaz môže zmeniť, napr. pri súbežnej odpovedi.
    const permit = this.seq.then(async () => {
      while (!isOff() && !this.paused()) {
        const eff = this.effective();
        if (eff <= 1e-9) { await this.d.sleep(5000); continue; }
        const wait = this.margin / eff - (this.d.now() - this.last);
        if (wait <= 1e-6) { this.last = this.d.now(); return true; }
        await this.d.sleep(Math.min(60_000, Math.ceil(wait * 1000)));
      }
      return false;
    });
    this.seq = permit.catch(() => {});
    return permit;
  }
  // Pri CDP prideľuje permit až prehliadač; stena okolo evaluateAsync nie je latencia zdroja.
  useTransportTiming() { this.transportTimed = true; }
  recordTransportTiming(queueWaitMs, requestLatencyMs) {
    if (!this.transportTimed || !Number.isFinite(requestLatencyMs) || requestLatencyMs < 0) return;
    this.latencies.push(requestLatencyMs);
    this.timed++;
    if (Number.isFinite(queueWaitMs) && queueWaitMs >= 0) {
      addSample(this.waitHist, queueWaitMs);
      this.waitCount++;
    }
  }
  latencyExceeded(p95) {
    return this.baseline && p95 > Math.max(this.baseline * 1.8, this.baseline + 150);
  }
  learnLatency(p95) {
    this.baseline = this.baseline ? 0.8 * this.baseline + 0.2 * p95 : p95;
  }
  observe(startedAt, outcome, kind, demand = false, retry = 0) {
    if (outcome === 'no_request') return;
    const now = this.d.now();
    if (this.endGap) this.last = now;
    this.n++;
    if (kind === 'discovery') this.discovery++;
    else if (kind === 'refresh') this.refresh++;
    if (demand) this.pressure++;
    if (outcome === 'ok') {
      this.ok++;
      if (!this.transportTimed && Number.isFinite(startedAt)) {
        this.latencies.push(Math.max(0, (now - startedAt) * 1000));
        this.timed++;
      }
    }
    if (outcome === 'transient') { this.streak++; this.transient++; }
    else this.streak = 0;
    if (outcome === 'restricted') { this.pressureWindows = 0; return; }
    if (this.paused()) {
      // Súbežná odpoveď môže predĺžiť pauzu, nie znovu znížiť tempo.
      if (outcome === 'transient' && now + retry > this.backoff) {
        this.backoff = now + retry;
        this.save();
        this.reset(this.backoff);
      }
      return;
    }
    if (outcome === 'transient' && (retry > 0 || this.streak >= 3)) {
      this.lastWindow = this.stats(now);
      this.brake(now, retry > 0 ? 'retry_after' : 'transient_errors', retry);
    } else if (now - this.since >= this.windowSec) {
      const m = this.lastWindow = this.stats(now);
      const timingReady = !this.transportTimed || this.timed >= 20;
      if (this.n >= 20 && this.transient / this.n >= 0.05) this.brake(now, 'transient_errors');
      else if (timingReady && this.n >= 20 && this.latencyExceeded(m.latency_ms.p95)) {
        // Na minime sa tempo už nezníži. Uč sa aj tu, len ak všetko uspelo v rámci rozpočtu p95.
        if (this.current === this.floor && this.ok === this.n && m.latency_ms.p95 * this.current <= 1000)
          this.learnLatency(m.latency_ms.p95, true);
        this.brake(now, 'latency');
      } else if (timingReady && this.n >= 20 && m.latency_ms.p95 !== null && m.success_rate >= 0.98) {
        this.learnLatency(m.latency_ms.p95, false);
        this.strikes = 0;
        // Naučený limit sa uvoľňuje pomaly: +5 % za každé 2 h bez nového limitu.
        if (this.limit !== null && now - this.limitAt >= 7200) { this.limit = Math.min(this.hard, this.limit * 1.05); this.limitAt = now; }
        const busy = m.utilization >= 0.8 && this.pressure / this.n >= 0.5;
        this.pressureWindows = busy ? this.pressureWindows + 1 : 0;
        if (busy && now - this.lastChange >= this.windowSec && this.current < Math.min(this.initial, this.top()))
          this.change(now, Math.min(this.initial, this.up()), this.ceiling, 'healthy_recovery');
        else if (this.pressureWindows >= 2 && now - this.lastChange >= this.windowSec && this.current < this.top()) {
          const next = this.up();
          this.change(now, next, Math.max(this.ceiling, next), 'freshness_pressure');
        } else this.save();
      } else this.pressureWindows = 0;
      if (!this.paused()) this.reset(now);
    }
  }
  top() { return this.limit === null ? this.hard : Math.min(this.hard, this.limit); }
  up() { return Math.min(this.top(), this.current * 1.15, this.current + 0.5); }
  // Explicitný aplikačný limit zdroja (napr. 429 API_RATE_LIMIT_REACHED): brzda s pauzou podľa Retry-After
  // a naučený strop 90 % tempa, pri ktorom limit prišiel – rast tempa ho potom znovu neprekročí.
  rateLimited(startedAt, kind, retry) {
    const now = this.d.now();
    this.observe(startedAt, 'restricted', kind);
    if (this.paused()) {
      // Súbežná odpoveď 429 počas už aktívnej pauzy môže pauzu len predĺžiť, nikdy nie opakovane rezať tempo/limit.
      const until = now + (Number(retry) || 0);
      if (until > this.backoff) {
        this.backoff = until;
        this.save();
        this.reset(this.backoff);
      }
      return;
    }
    // 0,9: Tipsport 7. 12. – 429 pri 0,76 aj 0,704, čisto 0,661–0,671; 0,8 vracalo tempo ~9 h pod čistú úroveň.
    this.limit = Math.max(this.floor, this.current * 0.9);
    this.limitAt = now;
    this.lastWindow = this.stats(now);
    this.brake(now, 'retry_after', retry);   // spoločný slovník dôvodov (Inspector iné nezobrazí)
  }
  brake(now, reason, retry = 0) {
    this.strikes = Math.min(8, this.strikes + 1);
    this.backoff = now + Math.max(retry, Math.min(300, 5 * 2 ** (this.strikes - 1)));
    this.pressureWindows = this.streak = 0;
    const next = Math.max(this.floor, this.current * 0.75);
    this.change(now, next, Math.max(this.initial, Math.min(this.ceiling, next)), reason);
    this.reset(this.backoff);
  }
  change(now, next, ceiling, reason, extra) {
    this.adjustments.push({at: now, from: this.current, to: next, ceiling, reason});
    if (this.adjustments.length > 8) this.adjustments.shift();
    this.current = next;
    this.ceiling = ceiling;
    this.lastChange = now;
    this.pressureWindows = 0;
    this.save(extra);
  }
  save(extra = {}) {
    if (this.d.save) this.d.save({...extra, adaptive_rate: {current: this.current, ceiling: this.ceiling, backoff: this.backoff,
      strikes: this.strikes, baseline: this.baseline, adjustments: this.adjustments.slice(), lastChange: this.lastChange,
      ...(this.limit === null ? {} : {limit: this.limit, limitAt: this.limitAt})}});
  }
  restrict(startedAt, kind, cap, until) {
    this.observe(startedAt, 'restricted', kind);
    const now = this.d.now(), next = clamp(cap, this.floor, this.current);
    this.lastWindow = this.stats(now);
    this.change(now, next, this.ceiling, 'access_restricted', {cap: next, blockedUntil: until});
    this.reset(until);
  }
  stats(now) {
    const samples = this.latencies.sort((a, b) => a - b);
    const latency = {p50: samples[Math.ceil(this.timed * 0.5) - 1] ?? null,
      p95: samples[Math.ceil(this.timed * 0.95) - 1] ?? null};
    const observed = this.n / Math.max(1, now - this.since);
    return {sample_count: this.n, sample_sec: Math.max(0, now - this.since), observed_rps: round(observed),
      utilization: this.current ? round(Math.min(1, observed * this.margin / this.current)) : null, success_rate: this.n ? this.ok / this.n : null,
      error_rate: this.n ? 1 - this.ok / this.n : null, latency_ms: latency,
      request_latency_ms: {...latency, count: this.timed},
      queue_wait_ms: {p50: quantile(this.waitHist, this.waitCount, 0.5), p95: quantile(this.waitHist, this.waitCount, 0.95), count: this.waitCount},
      allocation: {discovery: this.discovery, refresh: this.refresh}};
  }
  snapshot(workload = null) {
    const now = this.d.now();
    const sample = this.lastWindow && now - this.since < this.windowSec && this.n < 20 ? this.lastWindow : this.stats(now);
    return {...sample, initial_rps: this.initial, current_rps: this.current, adaptive_ceiling_rps: this.ceiling,
      hard_max_rps: this.hard, ...(this.limit === null ? {} : {learned_limit_rps: this.limit}), backoff_until: now < this.backoff ? this.backoff : null, last_adjustment: this.adjustments.at(-1) || null,
      background_rps: this.background || 0, effective_rps: round(this.effective()),
      adjustments: this.adjustments.slice(), workload};
  }
}
