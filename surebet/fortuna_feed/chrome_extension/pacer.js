// AIMD bez horného stropu; súbeh a pamäť rezervuje fronta v backgrounde.
export class RatePacer {
  constructor({ initialRate = 2, minRate = 0.2, windowSec = 30 } = {}) {
    this.rate = initialRate;
    this.minRate = minRate;
    this.windowSec = windowSec;
    this.tokens = 1;
    this.lastAt = null;
    this.pausedUntil = 0;
    this.windowStart = null;
    this.started = 0;
    this.faults = 0;
    this.samples = [];
    this.baselineMs = null;
    this.increases = 0;
    this.decreases = 0;
    this.halvings = 0;
  }

  roll(now) {
    if (this.windowStart === null) { this.windowStart = now; return; }
    if (now < this.pausedUntil || now - this.windowStart < this.windowSec) return;
    let p50 = null;
    if (this.samples.length >= 10) {
      this.samples.sort((a, b) => a - b);
      const mid = Math.floor(this.samples.length / 2);
      p50 = this.samples.length % 2 ? this.samples[mid] : (this.samples[mid - 1] + this.samples[mid]) / 2;
    }
    const slow = p50 !== null && this.baselineMs !== null && p50 > Math.max(2 * this.baselineMs, 1000);
    if (this.faults >= 2 || slow) {
      this.rate = Math.max(this.minRate, this.rate * 0.7);
      this.decreases++;
    } else if (this.started >= 0.9 * this.rate * this.windowSec) {
      this.rate += Math.max(0.5, this.rate * 0.1);
      this.increases++;
    }
    if (p50 !== null && !slow) this.baselineMs = this.baselineMs === null ? p50 : Math.min(this.baselineMs, p50);
    this.windowStart = now;
    this.started = 0;
    this.faults = 0;
    this.samples = [];
  }

  take(now, demand) {
    this.roll(now);
    if (this.lastAt !== null && now > this.lastAt) {
      // Dve sekundy plus zvyšný token zabránia orezaniu zlomku pri oneskorenom ticku.
      this.tokens = Math.min(Math.max(1, this.rate * 2 + 1), this.tokens + (now - this.lastAt) * this.rate);
    }
    this.lastAt = now;
    if (now < this.pausedUntil) return 0;
    const n = Math.max(0, Math.min(demand, Math.floor(this.tokens)));
    this.tokens -= n;
    this.started += n;
    return n;
  }

  observe(now, { status, ms, error }) {
    if (status === 429) return;
    if (error || status >= 500) this.faults++;
    if (status === 200 && typeof ms === "number" && Number.isFinite(ms)) this.samples.push(ms);
  }

  throttle(now, retryAfter) {
    const pause = Math.min(900, Math.max(5, Number.isFinite(retryAfter) ? retryAfter : 60));
    if (now >= this.pausedUntil) {
      this.rate = Math.max(this.minRate, this.rate * 0.5);
      this.halvings++;
    }
    this.pausedUntil = Math.max(this.pausedUntil, now + pause);
    this.tokens = 0;
    this.windowStart = this.pausedUntil;
    this.started = 0;
    this.faults = 0;
    this.samples = [];
  }

  stats(now) {
    return { collector_rate: Math.round(this.rate * 100) / 100,
      throttle_paused_until: now < this.pausedUntil ? this.pausedUntil : null,
      collector_baseline_ms: this.baselineMs, collector_rate_increases: this.increases,
      collector_rate_decreases: this.decreases };
  }
}

export function collectorSlots({ queueBytes, queueSize, pending, budgetBytes, reserveBytes, maxMessages }) {
  if (queueSize + pending >= maxMessages) return 0;
  return Math.max(0, Math.floor((budgetBytes - queueBytes - pending * reserveBytes) / reserveBytes));
}
