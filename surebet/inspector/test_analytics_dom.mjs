// DOM testy analytiky (Node + mini-DOM): historia, scorecard stávkoviek (#11),
// prioritizácia neklasifikovaných trhov (#13), shadow-simulácia (#12) a hub;
// všetko cez textContent (XSS-safe), prázdne vzorky ako „–“, poctivé n + low-N.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));

class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.className = "";
    this._text = "";
    this.colSpan = 0;
    this.style = {};
    this.attrs = {};
    this.listeners = {};
    this.value = "";
    this.disabled = false;
  }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
}

const sandbox = { document: { createElement: (t) => new El(t) }, console };
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(await readFile(join(HERE, "static", "analytics.js"), "utf8"), sandbox);
assert.equal(typeof sandbox.renderAnalytics, "function");
assert.equal(typeof sandbox.renderScorecard, "function");
assert.equal(typeof sandbox.renderMarketPrioritizer, "function");
assert.equal(typeof sandbox.renderShadowReport, "function");
assert.equal(typeof sandbox.renderAnalyticsHub, "function");

const evil = '<img src=x onerror="alert(1)">';

// 1. Existing history analytics (backwards-compatible)
const data = {
  available: true, episodes_total: 5, by_state: { invalid: 4, active: 1 },
  by_producer: { inspector: 4, scanner: 1 },
  excluded: { shadow_B: 1, live: 2, other_lane: 0 },
  roi: { n: 5, avg_pct: 4.64, avg_first_pct: 4.4, avg_first_n: 5, avg_best_pct: 5, avg_best_n: 5, median_pct: 4.2 },
  pairs: [{ pair: `${evil} × Stake`, episodes: 1, n: 1, avg_roi_pct: 10 }],
  pairs_most: { pair: `${evil} × Stake`, episodes: 1, n: 1, avg_roi_pct: 10 },
  pairs_least: null,
  books: [{ bookmaker: evil, episodes: 1, share_pct: 20, n: 1, avg_roi_pct: 10 }],
  end_kinds: { expired: 1 }, end_causes: { quote_stale: 1 },
  revalidation: { episodes_with_any: 1, latest_status: { confirmed: 1 }, ever: { confirmed: 1 },
    confirmed: { n: 1, avg_pct: 3.9 }, signed_delta: { n: 3, avg_pct: -1.4333 } },
  raw_vs_confirmed: { raw: { n: 5, avg_pct: 4.64 }, confirmed: { n: 1, avg_pct: 3.9 },
    paired: { n: 1, avg_raw_pct: 4.2, avg_confirmed_pct: 3.9, avg_delta_pct: -0.3 } },
  missing: { profit: 0, books: 0, first_profit: 0, best: 0 },
};

const root = new El("div");
sandbox.renderAnalytics(root, data);
const text = root.textContent;
assert.ok(text.includes("Analytika arbitráže"), text);
assert.ok(text.includes("4,64 %"), text);
assert.ok(text.includes("n=5"), text);
assert.ok(text.includes(evil), "nazov ako text");
assert.ok(text.includes("tieň B 1"), text);
assert.ok(text.includes("Signed rozdiel"), text);
assert.ok(text.includes("−1,43 %") || text.includes("-1,43 %"), text);
assert.ok(!text.includes("undefined"), text);

const root2 = new El("div");
sandbox.renderAnalytics(root2, { available: false, episodes_total: 0 });
assert.ok(root2.textContent.includes("nie je k dispozícii"), root2.textContent);

// 2. Bookmaker Practical Performance Scorecard (#11)
const scRoot = new El("div");
sandbox.renderScorecard(scRoot, {
  available: true,
  scope: "prematch production (lane A+scanner, nie B/LIVE)",
  low_sample_threshold: 20,
  episodes_total: 12,
  excluded: { shadow_B: 2, live: 1, other_lane: 0 },
  bettracker: { included: false, status: "locked" },
  summary: { unique_opportunities: 9, episodes_total: 12, verified_opportunities: 5,
    verification_rate_pct: 55.56, verification_n: 9, low_sample_warning: true },
  bookmakers: [{
    bookmaker: "FortunaSK", unique_opportunities: 9, episodes: 12, verified_opportunities: 5,
    verification_rate_pct: 55.56, verification_n: 9,
    revalidation: { n: 8, confirmed: 5, success_rate_pct: 62.5, latency_n: 7, latency_p50_sec: 1.45,
      latency_p95_sec: 4.9, low_sample_warning: true },
    price_change_kill: { n: 10, kills: 3, rate_pct: 30.0, reasons: { price_moved_unprofitable: 3 }, low_sample_warning: true },
    expiry_breakdown: { n: 10, by_end_kind: { expired: 6, ended: 4 }, by_end_cause: { quote_stale: 6 } },
    lock_in_time: { n: 10, avg_sec: 14.2, median_sec: 11.0, low_sample_warning: true },
    realized: null, sample_size: 9, low_sample_warning: true,
  }],
  by_bookmaker_market_family: [{
    bookmaker: "FortunaSK", market_family: "totals", unique_opportunities: 4, episodes: 5,
    verified_opportunities: 2, verification_rate_pct: 50.0, verification_n: 4,
    revalidation: { n: 4, confirmed: 2, success_rate_pct: 50.0, latency_n: 4, latency_p50_sec: 1.2, latency_p95_sec: 3.8, low_sample_warning: true },
    price_change_kill: { n: 4, kills: 1, rate_pct: 25.0, reasons: {}, low_sample_warning: true },
    lock_in_time: { n: 4, avg_sec: 12.0, median_sec: 10.5, low_sample_warning: true },
    sample_size: 4, low_sample_warning: true,
  }],
});
const scText = scRoot.textContent;
assert.ok(scText.includes("Scorecard praktického výkonu stávkoviek"), scText);
assert.ok(scText.includes("BetTracker: zamknutý"), scText);
assert.ok(scText.includes("Malá vzorka"), scText);
assert.ok(scText.includes("FortunaSK"), scText);
assert.ok(scText.includes("totals"), scText);
assert.ok(scText.includes("n=9"), scText);
assert.ok(!scText.includes("undefined"), scText);

// 3. Unclassified Market Value Prioritizer (#13)
const mpRoot = new El("div");
sandbox.renderMarketPrioritizer(mpRoot, {
  available: true,
  generated_at: 1765795200,
  policy: "collect_all_classify_few",
  policy_note: "Collect all, classify few — read-only backlog.",
  arbitrage_eligible: false,
  low_sample_threshold: 10,
  summary: { total_candidates: 1, multi_book_candidates: 1, total_unclassified_observations: 12,
    bookmakers_scanned: ["FortunaSK", "NikeSK"] },
  scoring_weights: { overlap: 0.35, bookmaker_count: 0.2, freshness: 0.15, identity: 0.15, prefill: 0.15 },
  candidates: [{
    rank: 1, market_family_key: "soccer:corners_total", display_label: `Rohy ${evil}`,
    raw_labels: ["Počet rohov", "Total Corners"], sports: ["soccer"],
    overlap_events: 4, bookmaker_count: 2, bookmakers: ["FortunaSK", "NikeSK"],
    observation_count: 12, sample_size: 4, low_sample_warning: true,
    freshness: { n: 12, fresh_ratio: 0.9167, median_age_sec: 8.5, fresh_threshold_sec: 30 },
    settlement_evidence: { status: "missing", missing_items: ["overtime_rule", "void_push_rule"], review_queue_items: 1 },
    event_identity: { verified_events: 3, ambiguous_events: 1, unmatched_events: 0, verified_ratio: 0.75 },
    prefill_support: { supported_bookmakers: ["FortunaSK", "NikeSK"], unsupported_bookmakers: [], coverage_ratio: 1.0 },
    priority_score: 68.4,
    score_breakdown: { overlap: 12.0, bookmaker_count: 14.0, freshness: 13.8, identity: 13.6, prefill: 15.0 },
    next_step: "Audit overtime and void/push settlement rules.",
    arbitrage_eligible: false,
    policy_note: "Never promoted to arbitrage.",
  }],
});
const mpText = mpRoot.textContent;
assert.ok(mpText.includes("Collect all, classify few"), mpText);
assert.ok(mpText.includes("arbitrage_eligible: false"), mpText);
assert.ok(mpText.includes("mimo arbitráže"), mpText);
assert.ok(mpText.includes("Malá vzorka"), mpText);
assert.ok(mpText.includes(evil), "raw label rendered as textContent");
assert.ok(mpText.includes("predĺženie"), mpText);
assert.ok(!mpText.includes("undefined"), mpText);

// 4. Read-Only Shadow-Simulation Report View (#12)
const srRoot = new El("div");
sandbox.renderShadowReport(srRoot, {
  available: true,
  source_kind: "report_file",
  calibrated_simulation_disclaimer: "CALIBRATED OFFLINE SIMULATION — NOT A LIVE FINANCIAL GUARANTEE.",
  is_simulated: true,
  anonymized: true,
  metadata: {
    generated_at: "2026-12-15T20:00:00Z", horizon_days: 30, seeds: [1, 2], seed_count: 2,
    baseline_policy: { stake: 25, leg_limit: 15, daily_limit: 4, spacing: 0, start: "08:00", end: "22:00", two_only: true },
    sample_size: 1421, low_sample_warning: false, low_sample_threshold: 20,
    breakeven_latency_sec: { r16: 19.0, unconstrained: 18.74 },
  },
  latency_sweep: [
    { latency_sec: 2, cutoff_zone: "target", n: 80, filled_per_run: 47.4, fill_rate_pct: 63.0, nominal_roi_pct: 2.92, expected_net_roi_pct: 2.76, roi_capture: 0.942, expected_pl_eur: 22.19, unhedged_pct: 2.9, max_drawdown_eur: 14.0, low_sample_warning: false },
    { latency_sec: 5, cutoff_zone: "target", n: 80, filled_per_run: 40.6, fill_rate_pct: 50.4, nominal_roi_pct: 2.79, expected_net_roi_pct: 1.93, roi_capture: 0.693, expected_pl_eur: 14.58, unhedged_pct: 6.67, max_drawdown_eur: 28.95, low_sample_warning: false },
    { latency_sec: 10, cutoff_zone: "soft_warn", n: 80, filled_per_run: 33.2, fill_rate_pct: 35.6, nominal_roi_pct: 2.95, expected_net_roi_pct: 1.34, roi_capture: 0.455, expected_pl_eur: 8.4, unhedged_pct: 8.98, max_drawdown_eur: 14.9, low_sample_warning: false },
    { latency_sec: 15, cutoff_zone: "hard_warn", n: 80, filled_per_run: 29.0, fill_rate_pct: 27.5, nominal_roi_pct: 3.0, expected_net_roi_pct: 0.78, roi_capture: 0.255, expected_pl_eur: 4.5, unhedged_pct: 12.1, max_drawdown_eur: 26.4, low_sample_warning: false },
  ],
  storno_ordering: [
    { mode: "storno_first", label: "Storno-first (assisted.js)", n: 80, filled_per_run: 40.6, expected_net_roi_pct: 1.93, expected_pl_eur: 14.58, storno_trigger_pct: 35.6, storno_ok_pct: 81.2, phone_storno_pct: 0.9, unhedged_pct: 6.67, max_drawdown_eur: 28.95, low_sample_warning: false },
  ],
  cap_spacing_sensitivity: [
    { profile: "conservative_4_day_15m", label: "Conservative (4/day, 15m spacing)", daily_limit: 4, spacing_min: 15, n: 80, filled_per_run: 40.0, turnover_eur: 740.0, expected_net_roi_pct: 2.15, expected_pl_eur: 16.07, max_drawdown_eur: 13.16, unhedged_pct: 5.5, low_sample_warning: false },
    { profile: "balanced_8_day_45m", label: "Balanced (8/day, 45m spacing)", daily_limit: 8, spacing_min: 45, n: 170, filled_per_run: 89.2, turnover_eur: 1517.0, expected_net_roi_pct: 2.16, expected_pl_eur: 32.78, max_drawdown_eur: 21.81, unhedged_pct: 4.91, low_sample_warning: false },
  ],
  pair_realizable_pl: [
    { pair: "NikeSK × Tipos", bookmakers: ["NikeSK", "Tipos"], double_no_online_storno: false, risk_flag: null, n: 144, detected_per_run: 143.6, filled_per_run: 2.4, nominal_roi_pct: 3.08, expected_net_roi_pct: 2.56, expected_pl_eur: 0.81, realized_pl_eur: 0.54, roi_capture: 0.832, unhedged_pct: 10.0, low_sample_warning: true },
    { pair: "Stake × Synottip", bookmakers: ["Stake", "Synottip"], double_no_online_storno: true, risk_flag: "double_no_online_storno", n: 13, detected_per_run: 12.8, filled_per_run: 0.2, nominal_roi_pct: 2.01, expected_net_roi_pct: -2.7, expected_pl_eur: -0.15, realized_pl_eur: -1.96, roi_capture: -1.343, unhedged_pct: 50.0, low_sample_warning: true },
  ],
});
const srText = srRoot.textContent;
assert.ok(srText.includes("Kalibrovaná offline simulácia — nie záruka živého zisku"), srText);
assert.ok(srText.includes("CALIBRATED OFFLINE SIMULATION"), srText);
assert.ok(srText.includes("mäkký prah ≥10 s"), srText);
assert.ok(srText.includes("tvrdý prah ≥15 s"), srText);
assert.ok(srText.includes("Stake × Synottip"), srText);
assert.ok(srText.includes("2× bez online storna"), srText);
assert.ok(srText.includes("Vyvážený"), srText);
assert.ok(srText.includes("Konzervatívny"), srText);
assert.ok(srText.includes("Malá vzorka (nízky počet)"), srText);
assert.ok(!srText.includes("n=144 < 20"), "never emit mathematically false inequality");
assert.ok(!srText.includes("undefined"), srText);

// Unavailable shadow report STILL shows simulation disclaimer
const srEmpty = new El("div");
sandbox.renderShadowReport(srEmpty, { available: false, source_kind: "unavailable" });
assert.ok(srEmpty.textContent.includes("Kalibrovaná offline simulácia"), srEmpty.textContent);
assert.ok(srEmpty.textContent.includes("nie je k dispozícii"), srEmpty.textContent);

// 5. Hub wrapper renders all 4 sub-tabs
const hubRoot = new El("div");
sandbox.renderAnalyticsHub(hubRoot, { tab: "scorecard", data: { scorecard: { available: false } }, errors: {} }, {});
const hubText = hubRoot.textContent;
assert.ok(hubText.includes("Scorecard stávkoviek"), hubText);
assert.ok(hubText.includes("Prioritizácia trhov"), hubText);
assert.ok(hubText.includes("Shadow simulácia"), hubText);
assert.ok(hubText.includes("Prehľad histórie"), hubText);

console.log("analytics dom: OK");
