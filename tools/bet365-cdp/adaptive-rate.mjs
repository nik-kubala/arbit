// Jeden regulátor na zdroj. Prístupové zákazy patria ďalej bráne/denial store, nie učeniu tempa.
const BUCKETS = [25, 50, 100, 175, 250, 350, 500, 750, 1000, 1500, 2500, 5000, 10000, 20000, 40000, 60000];
const MAX_RETRY_AFTER = 86400;
const MAX_CLASSES = 32;
const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype']);
const number = (v, fallback) => {
  if (typeof v === 'number') return Number.isFinite(v) ? v : fallback;
  if (typeof v === 'string') {
    const s = v.trim();
    if (!s) return fallback;
    const n = Number(s);
    return Number.isFinite(n) ? n : fallback;
  }
  return fallback;
};
const sanitizeRetry = v => {
  if (v === Infinity) return MAX_RETRY_AFTER;
  const n = number(v, 0);
  return n > 0 ? Math.min(MAX_RETRY_AFTER, n) : 0;
};
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
export const rateDisabled = (cfg, site) => number(cfg && cfg[`${site}_hard_max_rps`], 1) <= 0;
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
  if (typeof raw !== 'string') return 0;
  const trimmed = raw.trim();
  if (!trimmed) return 0;
  let v;
  if (/^\d+$/.test(trimmed)) v = Number(trimmed);
  else if (/[a-z]/i.test(trimmed)) {
    const nowSec = number(now, NaN);
    v = Number.isFinite(nowSec) ? Date.parse(trimmed) / 1000 - nowSec : NaN;
  } else return 0;
  if (!Number.isFinite(v)) return v === Infinity ? MAX_RETRY_AFTER : 0;
  return Math.min(MAX_RETRY_AFTER, Math.max(0, Math.ceil(v)));
}

export class AdaptiveRate {
  constructor(d, site, legacyRps, margin = 1, hardLimit = legacyRps, endGap = false, legacyFloor = 0.05) {
    this.d = d;
    const safeMargin = number(margin, 1);
    this.margin = safeMargin > 0 ? safeMargin : 1;
    this.endGap = Boolean(endGap);
    const now = Math.max(0, number(d.now && d.now(), 0));
    const safeLegacy = Math.max(0, number(legacyRps, 1));
    const safeHardLimit = Math.max(0, number(hardLimit, safeLegacy));
    const safeLegacyFloor = Math.max(0, number(legacyFloor, 0.05));
    const cfg = d.cfg && typeof d.cfg === 'object' ? d.cfg : {}, get = (key, fallback) => number(cfg[`${site}_${key}`], fallback);
    const rawSaved = d.load && d.load();
    const saved = rawSaved && typeof rawSaved === 'object' && !Array.isArray(rawSaved) ? rawSaved : {};
    const s = saved.adaptive_rate && typeof saved.adaptive_rate === 'object' && !Array.isArray(saved.adaptive_rate) ? saved.adaptive_rate : {};
    this.hard = clamp(get('hard_max_rps', safeLegacy), 0, safeHardLimit);
    this.initial = clamp(get('initial_rps', safeLegacy), Math.min(0.05, this.hard), this.hard);
    this.floor = Math.min(this.hard, Math.max(0.05, this.initial / 4));
    const rawWorking = get('working_ceiling_rps', NaN);
    this.workingCeiling = Number.isFinite(rawWorking) && rawWorking > 0
      ? clamp(rawWorking, this.initial, this.hard)
      : this.hard;
    const initialCeiling = clamp(get('adaptive_ceiling_rps', this.initial), this.initial, this.workingCeiling);
    this.windowSec = clamp(get('rate_window_sec', 900), 60, 3600);
    this.rampFactor = clamp(get('ramp_factor', 1.15), 1.05, 1.5);
    this.rampAdd = clamp(get('ramp_add', 0.5), 0.1, 2.0);
    this.rampWindows = Math.floor(clamp(get('ramp_windows', 2), 1, 4));
    this.limitRelaxSec = clamp(get('limit_relax_sec', 7200), 300, 86400);
    this.limitRelaxFactor = clamp(get('limit_relax_factor', 1.05), 1.01, 1.5);
    const rawLimitStale = get('limit_stale_sec', 0);
    this.limitStaleSec = rawLimitStale > 0 ? clamp(rawLimitStale, 3600, 604800) : 0;
    this.latencyMult = clamp(get('latency_mult', 1.8), 1.2, 5.0);
    this.latencyAddMs = clamp(get('latency_add_ms', 150), 50, 2000);
    this.backoff = clamp(number(s.backoff, 0), 0, now + MAX_RETRY_AFTER);
    this.strikes = Math.floor(clamp(number(s.strikes, 0), 0, 8));
    this.baseline = clamp(number(s.baseline, 0), 0, BUCKETS.at(-1));
    this.adjustments = cleanHistory(s.adjustments);
    // Naučený strop z explicitného aplikačného limitu zdroja (rateLimited): rast tempa ho neprekročí.
    const rawLimit = number(s.limit, NaN);
    this.limit = Number.isFinite(rawLimit) && rawLimit > 0 ? clamp(rawLimit, this.floor, this.hard) : null;
    this.limitAt = clamp(number(s.limitAt, 0), 0, now);
    this.lastChange = clamp(number(s.lastChange, 0), 0, now);
    // Skutočný čas posledného 429 limitu (oddelený od limitAt, ktorý posúva +5 %/2 h uvoľnenie):
    // berie sa najnovší dôkaz z limitSetAt, saved.rate_limits a retry_after v adjustments; bez nich limitAt.
    const rawLimitSetAt = number(s.limitSetAt, NaN);
    const evidenceTimes = [];
    if (Number.isFinite(rawLimitSetAt) && rawLimitSetAt > 0) evidenceTimes.push(clamp(rawLimitSetAt, 0, now));
    if (Array.isArray(saved.rate_limits)) {
      for (const rt of saved.rate_limits) if (Number.isFinite(rt) && rt > 0) evidenceTimes.push(clamp(rt, 0, now));
    }
    for (const a of this.adjustments) {
      if (a.reason === 'retry_after' && a.at > 0) evidenceTimes.push(clamp(a.at, 0, now));
    }
    this.limitSetAt = this.limit === null ? 0 : (evidenceTimes.length ? Math.max(...evidenceTimes) : this.limitAt);
    // Zastaraný perzistovaný nízky limit/strop uvoľni LEN keď nebeží žiadny zákaz, pauza, strikes
    // ani nedávny 429 (fail-closed: čerstvé chybové obmedzenie sa na reštarte nikdy neresetuje).
    const blockedActive = number(saved.blockedUntil, 0) > now;
    const backoffActive = this.backoff > now;
    const recentRateLimit = Array.isArray(saved.rate_limits)
      && saved.rate_limits.some(t => Number.isFinite(t) && t <= now + 60 && now - t < 3600);
    const BRAKE_REASONS = new Set(['transient_errors', 'retry_after', 'latency', 'access_restricted']);
    let lastBrakeAt = 0;
    for (const a of this.adjustments) if (BRAKE_REASONS.has(a.reason) && a.at > lastBrakeAt) lastBrakeAt = clamp(a.at, 0, now);
    const recentBrake = lastBrakeAt > 0 && now - lastBrakeAt < this.windowSec;
    const recentCooldown = blockedActive || backoffActive || this.strikes > 0 || recentRateLimit;
    if (!recentCooldown && this.limitStaleSec > 0 && this.limit !== null && now - this.limitSetAt >= this.limitStaleSec) {
      this.limit = null;
      this.limitAt = 0;
      this.limitSetAt = 0;
    }
    const maxCeiling = Math.min(this.hard, this.workingCeiling);
    const savedCeiling = number(s.ceiling, NaN);
    const topBound = this.top();
    const staleCeiling = !recentCooldown && !recentBrake && this.limitStaleSec > 0 && Number.isFinite(savedCeiling)
      && savedCeiling < initialCeiling && (this.limit === null || this.limit > savedCeiling);
    this.ceiling = staleCeiling
      ? clamp(Math.min(initialCeiling, topBound), this.initial, maxCeiling)
      : clamp(number(s.ceiling, initialCeiling), this.initial, maxCeiling);
    const legacyCap = clamp(number(saved.cap, this.initial), Math.min(safeLegacyFloor, this.ceiling), this.ceiling);
    const rawCurrent = number(s.current, legacyCap);
    const staleLowCurrent = !recentCooldown && !recentBrake && this.limitStaleSec > 0
      && rawCurrent < this.initial && (lastBrakeAt === 0 ? now - this.lastChange >= this.limitRelaxSec : now - lastBrakeAt >= this.limitRelaxSec);
    this.current = clamp(staleLowCurrent ? Math.min(this.initial, topBound) : rawCurrent, this.floor, this.ceiling);
    this.classBaselines = new Map();
    if (s.classBaselines && typeof s.classBaselines === 'object' && !Array.isArray(s.classBaselines)) {
      for (const [k, v] of Object.entries(s.classBaselines)) {
        if (this.classBaselines.size >= MAX_CLASSES || FORBIDDEN_KEYS.has(k) || !k) continue;
        const ms = number(v, NaN);
        if (Number.isFinite(ms) && ms > 0 && ms <= BUCKETS.at(-1)) this.classBaselines.set(k, ms);
      }
    }
    this.classPending = new Map();
    this._clock = now;
    this.last = -Infinity;
    this.seq = Promise.resolve();
    this.streak = this.pressureWindows = 0;
    this.lastWindow = null;
    this.reset(now);
  }
  _now() {
    const raw = this.d.now();
    const now = Number.isFinite(raw) ? raw : this._clock;
    if (now < this._clock) {
      const back = this._clock - now;
      if (this.backoff > 0) this.backoff = Math.max(0, this.backoff - back);
      if (Number.isFinite(this.last) && this.last > now) this.last -= back;
      if (this.since > now) this.since = Math.max(0, this.since - back);
      if (this.lastChange > now) this.lastChange = Math.max(0, this.lastChange - back);
      if (this.limitAt > now) this.limitAt = Math.max(0, this.limitAt - back);
      if (this.limitSetAt > now) this.limitSetAt = Math.max(0, this.limitSetAt - back);
    }
    this._clock = now;
    return now;
  }
  reset(now) {
    const t = Number.isFinite(now) ? now : this._clock;
    this.since = Math.max(t, this.backoff);
    this.n = this.ok = this.transient = this.pressure = this.discovery = this.refresh = 0;
    this.latencies = [];
    this.classSamples = new Map();
    this.unclassifiedSamples = [];
    this.waitHist = BUCKETS.map(() => 0);
    this.timed = this.waitCount = 0;
  }
  paused() { return !this.hard || this._now() < this.backoff; }
  // Pozadie vlastnej stránky (jej vlastné fetch/WS časovače) čerpá ten istý rozpočet: efektívne tempo
  // vlastných požiadaviek je current − background. Rozpočet zjedený pozadím = žiadne vlastné požiadavky,
  // kým sa pozadie neukončí (zavretie karty) alebo nezníži; zákaz sa preveruje pravidelne.
  setBackground(rps) {
    if (rps === Infinity) { this.background = Infinity; return; }
    this.background = Math.max(0, number(rps, 0));
  }
  effective() { return Math.max(0, this.current - (this.background || 0)); }
  async pace(isOff) {
    // Počas čakania sa tempo aj zákaz môže zmeniť, napr. pri súbežnej odpovedi.
    const permit = this.seq.then(async () => {
      while (!isOff() && !this.paused()) {
        const eff = this.effective();
        if (!Number.isFinite(eff) || eff <= 1e-9) { await this.d.sleep(5000); continue; }
        const now = this._now();
        const wait = this.margin / eff - (now - this.last);
        if (!Number.isFinite(wait) || wait <= 1e-6) { this.last = now; return true; }
        await this.d.sleep(Math.min(60_000, Math.ceil(wait * 1000)));
      }
      return false;
    });
    this.seq = permit.catch(() => {});
    return permit;
  }
  _recordClass(key, ms) {
    if (typeof key !== 'string' || !key || FORBIDDEN_KEYS.has(key)) return false;
    let arr = this.classSamples.get(key);
    if (!arr) {
      if (this.classSamples.size >= MAX_CLASSES) return false;
      arr = [];
      this.classSamples.set(key, arr);
    }
    arr.push(ms);
    return true;
  }
  // Pri CDP prideľuje permit až prehliadač; stena okolo evaluateAsync nie je latencia zdroja.
  useTransportTiming() { this.transportTimed = true; }
  recordTransportTiming(queueWaitMs, requestLatencyMs, latencyClass = null) {
    if (!this.transportTimed || !Number.isFinite(requestLatencyMs) || requestLatencyMs < 0) return;
    this.latencies.push(requestLatencyMs);
    this.timed++;
    if (!this._recordClass(latencyClass, requestLatencyMs)) {
      this.unclassifiedSamples.push(requestLatencyMs);
    }
    if (Number.isFinite(queueWaitMs) && queueWaitMs >= 0) {
      addSample(this.waitHist, queueWaitMs);
      this.waitCount++;
    }
  }
  latencyExceeded(p95) {
    const mult = this.latencyMult, add = this.latencyAddMs;
    if (this.classSamples.size === 0) {
      return Boolean(this.baseline && Number.isFinite(p95) && p95 > Math.max(this.baseline * mult, this.baseline + add));
    }
    const singleFallback = this.classSamples.size === 1 && this.classBaselines.size === 0 && this.unclassifiedSamples.length === 0;
    let slow = 0, checked = 0;
    for (const [key, values] of this.classSamples) {
      const base = this.classBaselines.get(key) ?? (singleFallback ? this.baseline : 0);
      if (!values.length || !base) continue;
      const threshold = Math.max(mult * base, base + add);
      let over = 0;
      for (const ms of values) if (ms > threshold) over++;
      if (over >= 2 && over * 20 > values.length) return true;
      slow += over;
      checked += values.length;
    }
    if (this.unclassifiedSamples.length && this.baseline) {
      const threshold = Math.max(mult * this.baseline, this.baseline + add);
      for (const ms of this.unclassifiedSamples) if (ms > threshold) slow++;
      checked += this.unclassifiedSamples.length;
    }
    return checked > 0 && slow * 20 > checked;
  }
  learnLatency(p95, braked = false) {
    if (Number.isFinite(p95) && p95 >= 0) {
      const capped = Math.min(p95, BUCKETS.at(-1));
      if (!braked || capped * this.current <= 1000) {
        this.baseline = this.baseline ? 0.8 * this.baseline + 0.2 * capped : capped;
      }
    }
    for (const [key, values] of this.classSamples) {
      if (!values.length) continue;
      if (values.length >= 20) {
        const tail = Math.min(BUCKETS.at(-1), values.slice().sort((a, b) => a - b)[Math.ceil(0.95 * values.length) - 1]);
        if (!braked || tail * this.current <= 1000) {
          const prev = this.classBaselines.get(key);
          this.classBaselines.set(key, prev ? 0.8 * prev + 0.2 * tail : tail);
          this.classPending.delete(key);
        }
      } else {
        const batchTail = Math.min(BUCKETS.at(-1), values.slice().sort((a, b) => a - b)[Math.ceil(0.95 * values.length) - 1]);
        if (braked && batchTail * this.current > 1000) continue;
        let pend = this.classPending.get(key);
        if (!pend) {
          if (this.classPending.size >= MAX_CLASSES) continue;
          pend = [];
          this.classPending.set(key, pend);
        }
        pend.push(...values);
        if (pend.length >= 20) {
          const tail = Math.min(BUCKETS.at(-1), pend.slice().sort((a, b) => a - b)[Math.ceil(0.95 * pend.length) - 1]);
          if (!braked || tail * this.current <= 1000) {
            const prev = this.classBaselines.get(key);
            this.classBaselines.set(key, prev ? 0.8 * prev + 0.2 * tail : tail);
          }
          this.classPending.delete(key);
        }
      }
    }
  }
  observe(startedAt, outcome, kind, demand = false, retry = 0) {
    if (outcome === 'no_request') return;
    const now = this._now();
    const r = sanitizeRetry(retry);
    if (this.endGap) this.last = now;
    this.n++;
    if (kind === 'discovery') this.discovery++;
    else if (kind === 'refresh') this.refresh++;
    if (demand) this.pressure++;
    if (outcome === 'ok') {
      this.ok++;
      if (!this.transportTimed && Number.isFinite(startedAt)) {
        const ms = Math.max(0, (now - startedAt) * 1000);
        this.latencies.push(ms);
        this.timed++;
        if (!this._recordClass(kind, ms)) this.unclassifiedSamples.push(ms);
      }
    }
    if (outcome === 'transient') { this.streak++; this.transient++; }
    else this.streak = 0;
    if (outcome === 'restricted') { this.pressureWindows = 0; return; }
    if (this.paused()) {
      // Súbežná odpoveď môže predĺžiť pauzu, nie znovu znížiť tempo.
      if (outcome === 'transient' && now + r > this.backoff) {
        this.backoff = now + r;
        this.save();
        this.reset(this.backoff);
      }
      return;
    }
    if (outcome === 'transient' && (r > 0 || this.streak >= 3)) {
      this.lastWindow = this.stats(now);
      this.brake(now, r > 0 ? 'retry_after' : 'transient_errors', r);
    } else if (now - this.since >= this.windowSec) {
      const m = this.lastWindow = this.stats(now);
      const timingReady = !this.transportTimed || this.timed >= 20;
      if (this.n >= 20 && this.transient / this.n >= 0.05) this.brake(now, 'transient_errors');
      else if (timingReady && this.n >= 20 && this.latencyExceeded(m.latency_ms.p95)) {
        // Na minime sa tempo už nezníži. Uč sa aj tu, len ak všetko uspelo v rámci rozpočtu p95.
        if (this.current === this.floor && this.ok === this.n)
          this.learnLatency(m.latency_ms.p95, true);
        this.brake(now, 'latency');
      } else if (timingReady && this.n >= 20 && m.latency_ms.p95 !== null && m.success_rate >= 0.98) {
        this.learnLatency(m.latency_ms.p95, false);
        this.strikes = 0;
        // Naučený limit sa uvoľňuje len pri zdravých oknách bez nového limitu.
        if (this.limit !== null && now - this.limitAt >= this.limitRelaxSec) {
          const nextLimit = Math.min(this.hard, this.limit * this.limitRelaxFactor);
          if (this.limitStaleSec > 0 && nextLimit >= Math.min(this.hard, this.workingCeiling) - 1e-9) {
            this.limit = null;
            this.limitAt = 0;
            this.limitSetAt = 0;
          } else {
            this.limit = nextLimit;
            this.limitAt = now;
          }
        }
        const busy = m.utilization >= 0.8 && this.pressure / this.n >= 0.5;
        this.pressureWindows = busy ? this.pressureWindows + 1 : 0;
        if (busy && now - this.lastChange >= this.windowSec && this.current < Math.min(this.initial, this.top()) - 1e-9) {
          const next = Math.min(this.initial, this.up());
          this.change(now, next, Math.max(this.ceiling, next), 'healthy_recovery');
        } else if (this.pressureWindows >= this.rampWindows && now - this.lastChange >= this.windowSec && this.current < this.top() - 1e-9) {
          const next = this.up();
          this.change(now, next, Math.max(this.ceiling, next), 'freshness_pressure');
        } else this.save();
      } else this.pressureWindows = 0;
      if (!this.paused()) this.reset(now);
    }
  }
  top() {
    const cap = Math.min(this.hard, this.workingCeiling);
    return this.limit === null ? cap : Math.min(cap, this.limit);
  }
  up() { return Math.min(this.top(), this.current * this.rampFactor, this.current + this.rampAdd); }
  // Explicitný aplikačný limit zdroja (napr. 429 API_RATE_LIMIT_REACHED): brzda s pauzou podľa Retry-After
  // a naučený strop 90 % tempa, pri ktorom limit prišiel – rast tempa ho potom znovu neprekročí.
  rateLimited(startedAt, kind, retry) {
    const now = this._now();
    const r = sanitizeRetry(retry);
    this.observe(startedAt, 'restricted', kind);
    if (this.paused()) {
      // Súbežná odpoveď 429 počas už aktívnej pauzy môže pauzu len predĺžiť, nikdy nie opakovane rezať tempo/limit.
      const until = now + r;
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
    this.limitSetAt = now;
    this.lastWindow = this.stats(now);
    this.brake(now, 'retry_after', r);   // spoločný slovník dôvodov (Inspector iné nezobrazí)
  }
  brake(now, reason, retry = 0) {
    const t = Number.isFinite(now) ? now : this._now();
    const r = sanitizeRetry(retry);
    this.strikes = Math.min(8, this.strikes + 1);
    this.backoff = t + Math.max(r, Math.min(300, 5 * 2 ** (this.strikes - 1)));
    this.pressureWindows = this.streak = 0;
    const next = Math.max(this.floor, this.current * 0.75);
    this.change(t, next, Math.max(this.initial, Math.min(this.ceiling, next)), reason);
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
    if (this.d.save) {
      const classBaselines = this.classBaselines.size ? Object.fromEntries(this.classBaselines) : null;
      this.d.save({...extra, adaptive_rate: {current: this.current, ceiling: this.ceiling, backoff: this.backoff,
        strikes: this.strikes, baseline: this.baseline, adjustments: this.adjustments.slice(), lastChange: this.lastChange,
        ...(classBaselines ? {classBaselines} : {}),
        ...(this.limit === null ? {} : {limit: this.limit, limitAt: this.limitAt, limitSetAt: this.limitSetAt})}});
    }
  }
  restrict(startedAt, kind, cap, until) {
    this.observe(startedAt, 'restricted', kind);
    const now = this._now();
    const safeCap = number(cap, this.floor);
    const next = clamp(safeCap, this.floor, this.current);
    const safeUntil = Number.isFinite(Number(until)) ? Math.max(now, Number(until)) : now;
    this.lastWindow = this.stats(now);
    this.change(now, next, this.ceiling, 'access_restricted', {cap: next, blockedUntil: safeUntil});
    this.reset(safeUntil);
  }
  stats(now) {
    const samples = this.latencies.sort((a, b) => a - b);
    const latency = {p50: samples[Math.ceil(this.timed * 0.5) - 1] ?? null,
      p95: samples[Math.ceil(this.timed * 0.95) - 1] ?? null};
    const observed = this.n / Math.max(1, now - this.since);
    return {sample_count: this.n, sample_sec: Math.max(0, now - this.since), observed_rps: round(observed),
      utilization: this.current ? round(Math.min(1, Math.max(0, observed * this.margin / this.current))) : null, success_rate: this.n ? this.ok / this.n : null,
      error_rate: this.n ? 1 - this.ok / this.n : null, latency_ms: latency,
      request_latency_ms: {...latency, count: this.timed},
      queue_wait_ms: {p50: quantile(this.waitHist, this.waitCount, 0.5), p95: quantile(this.waitHist, this.waitCount, 0.95), count: this.waitCount},
      allocation: {discovery: this.discovery, refresh: this.refresh}};
  }
  snapshot(workload = null) {
    const now = this._now();
    const sample = this.lastWindow && now - this.since < this.windowSec && this.n < 20 ? this.lastWindow : this.stats(now);
    return {...sample, initial_rps: this.initial, current_rps: this.current, adaptive_ceiling_rps: this.ceiling,
      hard_max_rps: this.hard, ...(this.limit === null ? {} : {learned_limit_rps: this.limit}), backoff_until: now < this.backoff ? this.backoff : null, last_adjustment: this.adjustments.at(-1) || null,
      background_rps: this.background || 0, effective_rps: round(this.effective()),
      adjustments: this.adjustments.slice(), workload};
  }
}
