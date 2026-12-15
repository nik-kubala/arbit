// DOM test jednotného panelu prípravy, 3-úrovňovej realizovateľnosti, okna platnosti,
// návratov príležitostí, matice podpory, pasívneho stavu pomocníka a telemetrie.
// Spúšťa skutočné static/{execution,assisted,prep_panel,app}.js v Node VM bez buildu.
import assert from "node:assert/strict";
import { test } from "node:test";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));
const STATIC = join(HERE, "static");

// Minimalistický DOM strom s podporou classList.toggle, atribútov, inputov a eventov.
class ClassList {
  constructor(el) { this._el = el; this._set = new Set(); }
  add(...xs) { xs.forEach((x) => x && this._set.add(x)); }
  remove(...xs) { xs.forEach((x) => this._set.delete(x)); }
  contains(x) { return this._set.has(x); }
  has(x) { return this._set.has(x); }
  toggle(x, force) {
    if (force === undefined) {
      if (this._set.has(x)) { this._set.delete(x); return false; }
      this._set.add(x); return true;
    }
    if (force) { this._set.add(x); return true; }
    this._set.delete(x); return false;
  }
  toString() { return [...this._set].join(" "); }
}

function parseAttrs(str) {
  const attrs = {};
  const re = /([\w:-]+)(?:="([^"]*)")?/g;
  let m;
  while ((m = re.exec(str))) {
    attrs[m[1]] = m[2] !== undefined ? m[2] : "";
  }
  return attrs;
}

class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.classList = new ClassList(this);
    this.attrs = {};
    this.listeners = {};
    this._innerHTML = "";
    this._text = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.style = {};
    this.id = "";
    this.open = false;
    this.isConnected = true;
  }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; this._innerHTML = this._text; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) {
    this._innerHTML = String(v ?? "");
    this._text = "";
    this.children = [];
    this._parseHtml(this._innerHTML);
  }
  get className() { return this.classList.toString(); }
  set className(v) {
    this.classList = new ClassList(this);
    for (const c of String(v || "").split(/\s+/).filter(Boolean)) this.classList.add(c);
  }
  _parseHtml(html) {
    // Jednoduchý extraktor elementov s id/data-*/input/button/select/span pre querySelector a eventy.
    const tagRe = /<(form|input|button|select|option|a|span|div|section|article|label|table|tbody|thead|tr|td|th|details|summary|h1|h2|h3|h4|p|i|b)\b([^>]*)>/gi;
    let m;
    while ((m = tagRe.exec(html))) {
      const tag = m[1].toLowerCase();
      const rawAttrs = m[2] || "";
      const attrs = parseAttrs(rawAttrs);
      const child = new El(tag);
      for (const [k, val] of Object.entries(attrs)) {
        child.setAttribute(k, val);
      }
      if ("checked" in attrs) child.checked = true;
      if ("disabled" in attrs) child.disabled = true;
      if ("value" in attrs) child.value = attrs.value;
      if ("selected" in attrs) child.selected = true;
      child.parentElement = this;
      this.children.push(child);
    }
  }
  appendChild(c) { c.parentElement = this; this.children.push(c); return c; }
  append(...cs) { for (const c of cs) if (c && typeof c === "object") this.appendChild(c); }
  replaceChildren(...cs) { this.children = []; for (const c of cs) this.appendChild(c); }
  remove() {
    if (this.parentElement) {
      this.parentElement.children = this.parentElement.children.filter((x) => x !== this);
    }
    this.isConnected = false;
  }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener() {}
  dispatch(type, extra = {}) {
    const ev = { type, target: this, currentTarget: this, preventDefault() {}, ...extra };
    for (const fn of (this.listeners[type] || [])) fn(ev);
    let p = this.parentElement;
    while (p) {
      for (const fn of (p.listeners[type] || [])) fn({ ...ev, currentTarget: p });
      p = p.parentElement;
    }
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) {
    if (k in this.attrs) return this.attrs[k];
    if (k === "id" && this.id) return this.id;
    return null;
  }
  hasAttribute(k) { return k in this.attrs; }
  closest(sel) {
    let el = this;
    while (el) {
      if (matches(el, sel)) return el;
      el = el.parentElement;
    }
    return null;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const c of node.children) {
        if (matches(c, sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  getBoundingClientRect() { return { width: 800, height: 600, top: 0, left: 0 }; }
  scrollIntoView() {}
}

function matchesSingle(el, sel) {
  if (!sel || !el) return false;
  let rest = sel.trim();
  const tagM = /^([a-z0-9]+)/i.exec(rest);
  if (tagM) {
    if (el.tagName !== tagM[1].toUpperCase()) return false;
    rest = rest.slice(tagM[0].length);
  }
  while (rest.length) {
    if (rest.startsWith("#")) {
      const m = /^#([\w-]+)/.exec(rest);
      if (!m || el.id !== m[1]) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.startsWith(".")) {
      const m = /^\.([\w-]+)/.exec(rest);
      if (!m || !el.classList.contains(m[1])) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.startsWith("[")) {
      const m = /^\[([\w-]+)(?:="([^"]*)")?\]/.exec(rest);
      if (!m) return false;
      const val = el.getAttribute(m[1]);
      if (val === null) return false;
      if (m[2] !== undefined && val !== m[2]) return false;
      rest = rest.slice(m[0].length);
    } else {
      return false;
    }
  }
  return true;
}

function matches(el, sel) {
  if (!sel) return false;
  return sel.split(",").some((part) => {
    const parts = part.trim().split(/\s+/);
    if (!matchesSingle(el, parts[parts.length - 1])) return false;
    if (parts.length === 1) return true;
    let anc = el.parentElement;
    for (let i = parts.length - 2; i >= 0; i--) {
      while (anc && !matchesSingle(anc, parts[i])) anc = anc.parentElement;
      if (!anc) return false;
      anc = anc.parentElement;
    }
    return true;
  });
}

const NOW0 = 1_800_000_000;

function sampleMatrix() {
  return {
    schema: "surebet-prefill-support/1",
    version: "2026-12-15.1",
    helper_min_version: "1.0.0",
    bookmakers: ["FortunaSK", "NikeSK", "Tipos", "Synottip", "TipsportSK", "Stake"],
    market_families: ["1X2/Moneyline", "Double Chance", "Draw No Bet", "Handicap", "Totals", "BTTS"],
    profile_empty_slip_click_default: false,
    entries: [
      { bookmaker: "FortunaSK", sport: "*", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "UFO IDs" },
      { bookmaker: "NikeSK", sport: "*", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "betId/selectionCode" },
      { bookmaker: "Tipos", sport: "basketball", market_family: "Totals", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "Basketbal Totals" },
      { bookmaker: "Synottip", sport: "soccer", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "Zápas 1X2" },
      { bookmaker: "TipsportSK", sport: "*", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "Host search" },
      { bookmaker: "TipsportSK", sport: "*", market_family: "Totals", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "Totals" },
      { bookmaker: "Stake", sport: "basketball", market_family: "Totals", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, last_verified: "2026-12-15", version: "2026-12-15.1", notes: "Stake Totals" },
    ],
  };
}

function makeOpp(over = {}) {
  const id = over.key || "opp-real-1";
  return {
    key: id,
    group_key: over.group_key || `grp-${id}`,
    sig: id,
    state: "active",
    live: false,
    profit: 4.2,
    best_profit: 4.5,
    realizable: true,
    event: { home: "Slovan", away: "Trnava", sport: "soccer", league: "Niké Liga", start: NOW0 + 3600, live: false },
    market: "h2h_regtime",
    label: "Víťaz / 1X2",
    identity_verified: true,
    identity_provisional: false,
    identity_valid_until: NOW0 + 300,
    actionable: true,
    actionable_until: NOW0 + 125,
    settlement: "verified",
    settlement_status: "compatible",
    active_since: NOW0 - 60,
    first_seen: NOW0 - 60,
    allocation: {
      valid: true, guarantee_safe: true, preliminary: false,
      total_stake: 100, worst_payout: 104, profit_eur: 4, profit_pct: 4,
      legs: [
        { outcome: "home", bookmaker: "FortunaSK", price: 2.08, stake: 50, payout: 104, fixture: "ufo:mtch:1aa-2bb", market_id: "ufo:mkt:1aa-2bb-01", selection_id: "ufo:opt:1aa-2bb-01-00" },
        { outcome: "away", bookmaker: "NikeSK", price: 2.20, stake: 50, payout: 110, fixture: "1016735749", market_id: "966738787", selection_id: "49" },
      ],
    },
    revalidation: { status: "confirmed", confirmed_profit: 4.0, legs: [] },
    legs: [
      {
        bookmaker: "FortunaSK", source: "prematch", fixture: "ufo:mtch:1aa-2bb",
        market_id: "ufo:mkt:1aa-2bb-01", selection_id: "ufo:opt:1aa-2bb-01-00",
        outcome: "home", price: 2.08, updated: NOW0 + 95,
        event_name: "Slovan - Trnava", market_name: "1X2", selection_name: "1",
        native_start: NOW0 + 3600,
        deep_link: {
          schema: "surebet-deeplink/1", bookmaker: "FortunaSK",
          native_event_id: "ufo:mtch:1aa-2bb", native_market_id: "ufo:mkt:1aa-2bb-01",
          native_selection_id: "ufo:opt:1aa-2bb-01-00",
          event_url: "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/slovan-trnava?filter=all&tab=offer",
          betslip_url: "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/slovan-trnava?filter=all&tab=offer&productSelections=PREMATCH-ufo%3Aopt%3A1aa-2bb-01-00",
          capabilities: { event_link: true, prefill_betslip: true }, limitations: [],
        },
      },
      {
        bookmaker: "NikeSK", source: "prematch", fixture: "1016735749",
        market_id: "966738787", selection_id: "49",
        outcome: "away", price: 2.20, updated: NOW0 + 96,
        event_name: "Slovan - Trnava", market_name: "1X2", selection_name: "2",
        native_start: NOW0 + 3600,
        deep_link: {
          schema: "surebet-deeplink/1", bookmaker: "NikeSK",
          native_event_id: "1016735749", native_market_id: "966738787",
          native_selection_id: "49",
          event_url: "https://www.nike.sk/tipovanie/zapas/1016735749",
          betslip_url: "https://www.nike.sk/tipovanie/zapas/1016735749?betId=966738787&selectionCode=49",
          capabilities: { event_link: true, prefill_betslip: true }, limitations: [],
        },
      },
    ],
    feasibility: {
      math: { valid: true, status: "valid", odds_valid: true, roi_pct: 4.0, coverage_verified: true, blockers: [] },
      verification: {
        valid: true, status: "verified", identity_verified: true, settlement_compatible: true,
        quotes_confirmed: true, quotes_fresh: true, policy_max_age_sec: 30,
        valid_until: NOW0 + 125, remaining_sec: 25, blockers: [],
      },
      technical: {
        valid: true, status: "realizable", distinct_bookmakers: true, is_prematch: true,
        support_summary: { level: "full", matrix_version: "2026-12-15.1", all_open: true, all_prefill: true, all_hud_verify: true },
        legs_support: [
          { bookmaker: "FortunaSK", sport: "soccer", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, supported_level: "full", last_verified: "2026-12-15" },
          { bookmaker: "NikeSK", sport: "soccer", market_family: "1X2/Moneyline", open: true, prefill: true, verify: true, hud_verify: true, profile_empty_slip_click: false, supported_level: "full", last_verified: "2026-12-15" },
        ],
        storno_order: [
          { order: 1, leg_index: 0, bookmaker: "FortunaSK", outcome: "home", price: 2.08, storno_online: "verified", storno_minutes: 10, instruction: "1. najprv — podmienené online storno", storno_conditions: "Do 10 min od prijatia" },
          { order: 2, leg_index: 1, bookmaker: "NikeSK", outcome: "away", price: 2.20, storno_online: "verified", storno_minutes: 5, instruction: "2. až po prijatí 1. nohy — podmienené online storno", storno_conditions: "Do 5 min od uzavretia" },
        ],
        blockers: [], warnings: [],
      },
      realizable: true, tier_summary: "realizable", blocking_tier: null, blockers: [],
    },
    actionable_window: {
      valid_until: NOW0 + 125,
      remaining_confirmation_sec: 25,
      policy_max_age_sec: 30,
      candidate_ttl_sec: 300,
      fresh_enough_sec: 15,
      median_prep_sec: null,
      sample_count: 2,
      min_samples_required: 5,
      insufficient_samples: true,
      window_vs_prep_margin_sec: null,
      likely_enough_time: null,
      ttl_extended: false,
    },
    return_info: {
      group_key: `grp-${id}`,
      is_returning: false,
      occurrence_count: 1,
      return_count: 0,
      first_seen_at: NOW0 - 60,
      last_seen_at: NOW0 + 100,
      first_seen_ago_sec: 160,
      peak_roi_pct: 4.2,
      verified_occurrence_count: 1,
      total_valid_verification_sec: 20,
      dominant_end_cause: null,
      dominant_end_cause_count: 0,
      dominant_end_kind: null,
    },
    match_confidence: { score: 100, pairs: [] },
    ...over,
  };
}

async function bootFull(fetchHandler, opts = {}) {
  const pageHref = opts.href || "http://127.0.0.1:18790/#/arb";
  const pageOrigin = new URL(pageHref).origin;
  const body = new El("body");
  const header = new El("header");
  const badge = new El("button"); badge.id = "helper-health-badge"; header.appendChild(badge);
  const conn = new El("span"); conn.id = "conn"; conn.appendChild(new El("span")); header.appendChild(conn);
  const tabs = new El("nav"); tabs.id = "tabs"; header.appendChild(tabs);
  const clock = new El("span"); clock.id = "clock"; header.appendChild(clock);
  const outage = new El("div"); outage.id = "outage-bar";
  const main = new El("main"); main.id = "app";
  body.append(header, outage, main);

  const docListeners = {};
  const documentMock = {
    body,
    head: { insertAdjacentHTML() {} },
    documentElement: new El("html"),
    activeElement: null,
    hidden: false,
    title: "",
    createElement: (t) => new El(t),
    querySelector: (sel) => body.querySelector(sel),
    querySelectorAll: (sel) => body.querySelectorAll(sel),
    addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
    _listeners: docListeners,
  };

  const storage = new Map();
  const consoleErrors = [];
  const customConsole = {
    log: () => {},
    info: () => {},
    warn: (...a) => consoleErrors.push(["warn", ...a]),
    error: (...a) => consoleErrors.push(["error", ...a]),
  };
  const windowMock = {
    location: { hash: "#/arb", href: pageHref, origin: pageOrigin },
    addEventListener: () => {},
    innerWidth: 1440,
    confirm: () => true,
    alert: () => {},
  };

  const ctx = {
    console: customConsole,
    AbortSignal,
    setTimeout, clearTimeout,
    setInterval: () => 0, clearInterval: () => {},
    Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, Promise, RegExp, URLSearchParams, URL,
    encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isFinite, isNaN,
    document: documentMock,
    window: windowMock,
    location: windowMock.location,
    navigator: {},
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    fetch: fetchHandler,
    EventSource: class {},
    WebSocket: class {},
    requestAnimationFrame: (fn) => fn && fn(),
    confirm: () => true,
    alert: () => {},
  };
  ctx.globalThis = ctx;
  ctx.self = ctx;
  if (opts.helperOrigin) ctx.SUREBET_HELPER_ORIGIN = opts.helperOrigin;
  vm.createContext(ctx);

  for (const fname of ["execution.js", "assisted.js", "prep_panel.js", "app.js"]) {
    const src = await readFile(join(STATIC, fname), "utf8");
    vm.runInContext(src, ctx, { filename: fname });
  }
  return { ctx, body, documentMock, consoleErrors, storage };
}

const EMPTY_ARB = {
  now: NOW0 + 100, running: true, runs: 1, started_at: NOW0, last_run: NOW0 + 99,
  params: { min_profit: 1, stake: 100 },
  config: { min_profit: 1, live_min_profit: 2, stake: 100 },
  execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
  eligibility: { ok: true, families: {}, excluded: [] },
  counts: { prematch: 0, live: 0 },
  opportunities: [],
};

test("Features 1-3: 3-tier feasibility, realizable filter, TTL expiry, actionable window & smart returns", async () => {
  const requests = [];
  const { ctx, body, consoleErrors } = await bootFull(async (url) => {
    const u = String(url);
    requests.push(u);
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/status")) throw new Error("connection refused");
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({}) };
  });

  await new Promise((r) => setTimeout(r, 20));
  assert.equal(consoleErrors.length, 0, "unreachable helper /status must produce zero console errors");
  assert.ok(!requests.some((u) => u.includes("bettracker")), "never fetch private BetTracker balances");

  const realizableOpp = makeOpp({ key: "real-1" });
  const returningBlockedOpp = makeOpp({
    key: "ret-blocked-1",
    realizable: false,
    actionable: false,
    revalidation: { status: "detected", legs: [] },
    feasibility: {
      math: { valid: true, status: "valid", roi_pct: 3.5, blockers: [] },
      verification: { valid: false, status: "unverified", policy_max_age_sec: 30, valid_until: null, blockers: ["quotes_unconfirmed"] },
      technical: { valid: true, status: "realizable", distinct_bookmakers: true, support_summary: { level: "open_only" }, blockers: [] },
      realizable: false, tier_summary: "verification_blocked", blocking_tier: "verification", blockers: ["quotes_unconfirmed"],
    },
    actionable_window: {
      valid_until: NOW0 + 125,
      remaining_confirmation_sec: 25,
      policy_max_age_sec: 30,
      median_prep_sec: 14.5,
      sample_count: 12,
      min_samples_required: 5,
      insufficient_samples: false,
      window_vs_prep_margin_sec: 10.5,
      likely_enough_time: true,
      ttl_extended: false,
    },
    return_info: {
      group_key: "grp-ret-1",
      is_returning: true,
      occurrence_count: 8,
      return_count: 7,
      first_seen_at: NOW0 + 100 - 2280,
      first_seen_ago_sec: 2280,
      peak_roi_pct: 4.2,
      verified_occurrence_count: 5,
      total_valid_verification_sec: 95,
      dominant_end_cause: "quote_stale",
      dominant_end_cause_count: 4,
      dominant_end_kind: "expired",
    },
  });

  const arbPayload = {
    now: NOW0 + 100,
    running: true,
    runs: 5,
    started_at: NOW0 - 300,
    last_run: NOW0 + 99,
    params: { min_profit: 1, stake: 100 },
    config: { min_profit: 1, live_min_profit: 2, stake: 100 },
    execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
    eligibility: { ok: true, families: { FortunaSK: ["FortunaSK"], NikeSK: ["NikeSK"] }, excluded: [] },
    counts: { prematch: 2, live: 0 },
    feasibility_summary: { total: 2, realizable_count: 1 },
    prep_stats: { sample_count: 2, min_samples_required: 5, insufficient_samples: true, median_prep_sec: null, label_sk: "Nedostatok meraní" },
    opportunities: [realizableOpp, returningBlockedOpp],
    pending: [{ group_key: "p1", key: "p1", profit: 5, since: NOW0, event: { home: "PendA", away: "PendB", sport: "soccer" }, legs: [] }],
  };

  vm.runInContext("S.off = (1800000100) - Date.now()/1000;", ctx);
  vm.runInContext("S.arb = globalThis.__arb;", Object.assign(ctx, { __arb: arbPayload }));
  ctx.renderArbShell();
  ctx.renderArbBody();

  const html = body.querySelector("#arblist").innerHTML;
  // Feature 1: 3 distinct tiers present
  assert.ok(html.includes("1. Matematická platnosť"));
  assert.ok(html.includes("2. Overenie"));
  assert.ok(html.includes("3. Technická realizovateľnosť"));
  assert.ok(html.includes("Matematicky platná"));
  assert.ok(html.includes("Technicky realizovateľná"));
  assert.ok(html.includes("Pripraviť arbitráž"));

  // Feature 2: Nedostatok meraní vs real measured median prep time
  assert.ok(html.includes("Nedostatok meraní"), "must display Nedostatok meraní when sample count < 5");
  assert.ok(html.includes("vzorka n=2/5"));
  assert.ok(html.includes("14,5 s"), "must display real measured median prep time when sample >= 5");
  assert.ok(html.includes("(n=12)"));
  assert.ok(html.includes("rezerva +10,5 s"));

  // Feature 3: Fresh vs Smart Return badges
  assert.ok(html.includes('data-return-state="fresh"') && html.includes("Nová"));
  assert.ok(html.includes("Návrat č. 7 · prvýkrát pred 38 min · najlepšie ROI 4,20 %"));
  assert.ok(html.includes("overených výskytov: 5"));
  assert.ok(html.includes("zastaralý kurz (4×)"));

  // Feature 1 filter: "Zobraziť iba realizovateľné"
  const filterChk = body.querySelector("#afrealizable");
  assert.ok(filterChk, "realizable filter checkbox must exist");
  filterChk.checked = true;
  filterChk.dispatch("change");
  const filtHtml = body.querySelector("#arblist").innerHTML;
  assert.ok(filtHtml.includes("real-1"), "realizable opp remains visible");
  assert.ok(!filtHtml.includes("ret-blocked-1"), "blocked opp filtered out");
  assert.ok(!filtHtml.includes("PendA"), "unverified pending scanner candidate filtered out");

  // Zero TTL loosening: advance clock past valid_until (NOW0+125) -> filtered out live!
  vm.runInContext("S.off = (1800000130) - Date.now()/1000;", ctx);
  ctx.renderArbList();
  const expiredHtml = body.querySelector("#arblist").innerHTML;
  assert.ok(!expiredHtml.includes("real-1"), "expired opp must NOT stay realizable after TTL");

  // History card smart return badge never leaks raw English 'expired' or 'invalid'
  const histCard = ctx.histCardHtml({
    group_key: "g-ret",
    state: "invalid",
    end_kind: "expired",
    return_info: { is_returning: true, return_count: 3, first_seen_ago_sec: 600, peak_roi_pct: 3.1, dominant_end_cause: "expired", dominant_end_kind: "expired" },
    episodes: [{ id: 1, state: "invalid", end_kind: "expired", latest: { event: { home: "A", away: "B", sport: "soccer" }, legs: [] } }],
  });
  assert.ok(histCard.includes("Návrat č. 3"));
  assert.ok(!histCard.includes("expired") && !histCard.includes("invalid"), "history card must never leak raw English expired/invalid");
});

test("Feature 4: Unified multi-leg prep panel, R16 whole-euro calc, /attempt separation, Pripravený tiket vs Prijatá stávka", async () => {
  const posted = [];
  const { ctx, body, consoleErrors } = await bootFull(async (url, opts) => {
    const u = String(url);
    const bodyObj = opts?.body ? JSON.parse(opts.body) : null;
    if (opts?.method === "POST") posted.push([u, bodyObj]);
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/status")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          status: "ok", ok: true, passive: true, version: "1.0.0",
          support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false, state: "idle",
          open_guest_windows: 0, open_guest_window_warning: false, active_books: [],
          profile_empty_slip_click_supported: false, empty_slip_guard: false,
        }),
      };
    }
    if (u.includes("/api/arb/prep/start")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, prep_id: "prep-101", prep_started_at: NOW0 + 100 }) };
    }
    if (u.includes("/api/arb/prep/finish")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, prep_id: "prep-101", status: bodyObj.status,
          prep_duration_sec: 12.4, counted_as_sample: bodyObj.status === "prepared" && bodyObj.verified_prep === true,
          prep_stats: { sample_count: 5, min_samples_required: 5, insufficient_samples: false, median_prep_sec: 12.4 },
        }),
      };
    }
    if (u.includes("18791/attempt")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, price: 1.98, added: false, message: "Zistený nižší kurz 1.98" }) };
    }
    if (u.includes("/api/prefill/telemetry")) {
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({}) };
  });

  await new Promise((r) => setTimeout(r, 20));
  const opp = makeOpp({ key: "prep-opp-1" });
  vm.runInContext("S.off = (1800000100) - Date.now()/1000;", ctx);
  vm.runInContext("S.arb = globalThis.__arb;", Object.assign(ctx, {
    __arb: {
      now: NOW0 + 100, running: true, runs: 1, params: { stake: 100 }, config: { stake: 100 },
      execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
      opportunities: [opp],
    },
  }));

  await ctx.PrepPanel.openPrepPanel("prep-opp-1");
  // Must have fired /api/arb/prep/start
  assert.ok(posted.some(([u, b]) => u === "/api/arb/prep/start" && b.source === "prep_panel" && b.key === "prep-opp-1"));

  const overlay = body.querySelector("#prep-panel-overlay");
  const fullOverlayHtml = () => overlay.innerHTML + (overlay.querySelector("#pp-calc-slot")?.innerHTML || "") + (overlay.querySelector("#pp-lifecycle-slot")?.innerHTML || "");
  assert.ok(fullOverlayHtml().includes("1. noha · najprv"));
  assert.ok(fullOverlayHtml().includes("2. noha · po prijatí 1. nohy"));
  assert.ok(fullOverlayHtml().includes("Kalkulačka vkladov R16 (celé eurá)"));
  assert.ok(fullOverlayHtml().includes("Pripravený tiket"));
  assert.ok(fullOverlayHtml().includes("Prijatá stávka"));

  // Prepared button MUST start disabled before checkboxes are checked
  assert.equal(overlay.querySelector("#pp-mark-prepared").disabled, true);
  assert.equal(overlay.querySelector("#pp-mark-accepted").disabled, true);

  // Run /attempt on leg 0: must log attempt telemetry, update live odds to 1.98, and NEVER fire prep/finish
  const attemptBtn = overlay.querySelector('button[data-pp-action="attempt"][data-pp-leg-idx="0"]');
  attemptBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(posted.some(([u]) => u.endsWith("/attempt")));
  assert.ok(posted.some(([u, b]) => u === "/api/prefill/telemetry" && b.event_kind === "attempt" && b.odds_changed === true && b.observed_odds === 1.98));
  assert.ok(!posted.some(([u]) => u === "/api/arb/prep/finish"), "/attempt MUST NEVER fire prep/finish");
  assert.ok(overlay.innerHTML.includes("Kurz klesol"), "drift warning must appear when live odds drop");
  assert.ok(overlay.innerHTML.includes("nepočíta sa ako overená príprava"));

  // Check all 3 checkboxes on BOTH legs
  for (const chk of overlay.querySelectorAll("input[data-pp-chk]")) {
    chk.checked = true;
    chk.dispatch("change");
  }
  const prepBtn = overlay.querySelector("#pp-mark-prepared");
  assert.equal(prepBtn.disabled, false, "Pripravený tiket enabled once all leg checks are done");
  // Prijatá stávka MUST STILL BE DISABLED!
  assert.equal(overlay.querySelector("#pp-mark-accepted").disabled, true, "Prijatá stávka remains strictly separated & disabled");

  // Mark as "Pripravený tiket"
  prepBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(posted.some(([u, b]) => u === "/api/arb/prep/finish" && b.status === "prepared" && b.verified_prep === true && b.source === "prep_panel" && b.prep_id === "prep-101"));
  assert.ok(posted.some(([u, b]) => u === "/api/prefill/telemetry" && b.event_kind === "prep_verified"));
  assert.ok(fullOverlayHtml().includes("stávka ešte nie je prijatá"));

  // Now explicitly confirm manual placement for "Prijatá stávka"
  const accChk = overlay.querySelector("#pp-accepted-confirm");
  accChk.checked = true;
  accChk.dispatch("change");
  const accBtn = overlay.querySelector("#pp-mark-accepted");
  assert.equal(accBtn.disabled, false);
  accBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(posted.some(([u, b]) => u === "/api/arb/prep/finish" && b.status === "accepted" && b.verified_prep === false && b.prep_id === "prep-101"));

  // Telemetry sanitizer strips secrets & unknown fields
  const clean = ctx.PrepPanel.sanitizeTelemetryPayload({
    event_kind: "attempt",
    bookmaker: "FortunaSK",
    cookie: "secret=1",
    authorization: "Bearer xyz",
    failure_reason: "https://user:pass@proxy.local/secret",
    outcome: "ok",
    extra_unknown: "nope",
  });
  assert.deepEqual({ ...clean }, { event_kind: "attempt", bookmaker: "FortunaSK", outcome: "ok" });

  // R16 whole-euro calculator live stake edit inside prep panel
  const stake0 = overlay.querySelector('input[data-pp-stake="0"]');
  assert.ok(stake0, "R16 stake input for leg 0 exists");
  stake0.value = "40";
  stake0.dispatch("input");
  const calcHtml = overlay.querySelector("#pp-calc-slot").innerHTML;
  assert.ok(calcHtml.includes("40,00 €"), "R16 calculator reflects updated whole-euro stake");

  // tick() updates countdown dynamically without throwing or extending TTL
  vm.runInContext("S.off = (1800000126) - Date.now()/1000;", ctx);
  ctx.tick();
  const cdEl = overlay.querySelector("[data-pp-countdown]");
  assert.ok(cdEl && cdEl.textContent.includes("Expirované"), "tick() marks expired confirmation validity without extending TTL");

  // Verify zero BetTracker balance requests anywhere
  assert.ok(!posted.some(([u]) => u.includes("bettracker")));
  assert.equal(consoleErrors.length, 0);
});

test("Feature 5 & #13 coordination: helper health states, opt-in empty-slip guard, matrix-driven eventAction", async () => {
  let helperMode = "ok";
  const helperPosts = [];
  const { ctx, body, consoleErrors } = await bootFull(async (url, opts) => {
    const u = String(url);
    if (opts?.method === "POST") helperPosts.push([u, JSON.parse(opts.body)]);
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/api/prefill/telemetry")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, schema: "surebet-prefill-telemetry/1",
          summary: { total: 2, attempt_count: 1, verified_prep_count: 1, odds_changed_count: 1, failure_count: 0 },
          entries: [{ ts: NOW0, event_kind: "attempt", bookmaker: "FortunaSK", sport: "soccer", market_family: "1X2/Moneyline", duration_ms: 420, expected_odds: 2.1, observed_odds: 2.0, odds_changed: true, outcome: "ok", helper_version: "1.0.0" }],
        }),
      };
    }
    if (u.includes("/status")) {
      if (helperMode === "offline") throw new Error("ECONNREFUSED");
      if (helperMode === "guest_warn") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false, open_guest_windows: 2, open_guest_window_warning: true, profile_empty_slip_click_supported: false, empty_slip_guard: false }) };
      }
      if (helperMode === "mismatch") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2025-01-01.0", chrome_ready: true, busy: false, open_guest_windows: 0, open_guest_window_warning: false }) };
      }
      if (helperMode === "optin_map") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false, open_guest_windows: 0, open_guest_window_warning: false, profile_empty_slip_click_supported: { FortunaSK: true, NikeSK: false }, empty_slip_guard: true }) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false, open_guest_windows: 0, open_guest_window_warning: false, profile_empty_slip_click_supported: false, empty_slip_guard: false }) };
    }
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({ ok: true, message: "ok" }) };
  });

  await new Promise((r) => setTimeout(r, 20));
  const badge = body.querySelector("#helper-health-badge");
  assert.ok(badge.innerHTML.includes("Pomocník v1.0.0 · voľný"));

  // Guest window warning
  helperMode = "guest_warn";
  await ctx.PrepPanel.pollHelperStatus({ force: true });
  assert.ok(badge.innerHTML.includes("hosť. okná: 2"));

  // Matrix version mismatch
  helperMode = "mismatch";
  await ctx.PrepPanel.pollHelperStatus({ force: true });
  assert.ok(badge.innerHTML.includes("nesúlad verzie"));

  // Offline graceful fallback
  helperMode = "offline";
  await ctx.PrepPanel.pollHelperStatus({ force: true });
  assert.ok(badge.innerHTML.includes("Pomocník: nedostupný"));

  // Opt-in empty-slip guard (default OFF; per-bookmaker map support)
  helperMode = "optin_map";
  await ctx.PrepPanel.pollHelperStatus({ force: true });
  assert.equal(ctx.PrepPanel.allowProfileEmptySlipClick("FortunaSK"), false, "default MUST be false");
  ctx.PrepPanel.setAllowEmptySlipPref(true);
  assert.equal(ctx.PrepPanel.allowProfileEmptySlipClick("FortunaSK"), true);
  assert.equal(ctx.PrepPanel.allowProfileEmptySlipClick("NikeSK"), false);
  assert.equal(ctx.PrepPanel.allowProfileEmptySlipClick(["FortunaSK", "NikeSK"]), false);

  // Open Support Matrix & Telemetry modal
  ctx.PrepPanel.openSupportModal("matrix");
  await new Promise((r) => setTimeout(r, 20));
  const smHtml = body.querySelector("#sm-body").innerHTML;
  assert.ok(smHtml.includes("2026-12-15.1"));
  assert.ok(smHtml.includes("Fortuna"));
  assert.ok(smHtml.includes("klikne IBA pri 100 % prázdnom tikete, max 1 klik, nikdy nevkladá vklad a nikdy nepodáva tiket."));

  // Switch to telemetry tab
  body.querySelector('[data-sm-tab="telemetry"]').dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const telHtml = body.querySelector("#sm-body").innerHTML;
  assert.ok(telHtml.includes("Pokusy (/attempt)"));
  assert.ok(telHtml.includes("nepočítajú sa do príprav"));

  // Verify /hud and /hud-pair pass allow_profile_empty_slip_click while /prefill does NOT
  const opp = makeOpp({ key: "hud-optin-opp" });
  vm.runInContext("S.off = (1800000100) - Date.now()/1000;", ctx);
  vm.runInContext("S.arb = globalThis.__arb;", Object.assign(ctx, {
    __arb: {
      now: NOW0 + 100, running: true, runs: 1, params: { stake: 100 }, config: { stake: 100 },
      execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
      opportunities: [opp],
    },
  }));
  await ctx.PrepPanel.openPrepPanel("hud-optin-opp");
  const ov = body.querySelector("#prep-panel-overlay");
  // Leg 0 is FortunaSK (supported in optin_map + pref true -> true!)
  ov.querySelector('button[data-pp-action="hud"][data-pp-leg-idx="0"]').dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const hudPost = helperPosts.find(([u]) => u.endsWith("/hud"));
  assert.ok(hudPost && hudPost[1].allow_profile_empty_slip_click === true, "/hud passes allow_profile_empty_slip_click=true for FortunaSK");
  // Pair is FortunaSK + NikeSK (NikeSK=false in optin_map -> false!)
  ov.querySelector("#pp-hud-pair").dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const pairPost = helperPosts.find(([u]) => u.endsWith("/hud-pair"));
  assert.ok(pairPost && pairPost[1].allow_profile_empty_slip_click === false, "/hud-pair passes allow_profile_empty_slip_click=false when NikeSK unsupported");
  // /prefill NEVER sends allow_profile_empty_slip_click
  ov.querySelector('button[data-pp-action="prefill"][data-pp-leg-idx="0"]').dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const prefillPost = helperPosts.find(([u]) => u.endsWith("/prefill"));
  assert.ok(prefillPost && !("allow_profile_empty_slip_click" in prefillPost[1]), "/prefill NEVER includes allow_profile_empty_slip_click");

  // #13(b) Matrix-driven eventAction(): Tipos basketball Totals, TipsportSK 10/02, Stake mkt88000016
  const tiposLeg = {
    bookmaker: "Tipos", source: "prematch", fixture: "778899", market_id: "112233", selection_id: "445566",
    outcome: "over", price: 2.05, type_id: "88", market_name: "Počet bodov", selection_name: "Viac 150.5",
    native_start: NOW0 + 3600, native_competition: "NBA",
    deep_link: {
      schema: "surebet-deeplink/1", bookmaker: "Tipos", native_event_id: "778899",
      native_market_id: "112233", native_selection_id: "445566",
      event_url: "https://tipkurz.etipos.sk/zapas/778899cxx12",
      capabilities: { event_link: true }, limitations: [],
    },
  };
  const tiposAct = ctx.eventAction(tiposLeg, { key: "k", active_since: NOW0, actionable_until: NOW0 + 200, identity_valid_until: NOW0 + 200, event: { sport: "basketball" }, market: "totals_ft", legs: [tiposLeg] }, 0, NOW0);
  assert.ok(tiposAct && tiposAct.includes("data-slip="), "Tipos basketball Totals enabled by loaded matrix");

  const tipsportLeg = {
    bookmaker: "TipsportSK", source: "prematch", fixture: "8404731", market_id: "2310678482", selection_id: "2804492286",
    outcome: "10", price: 1.85, type_id: "WINNER_WHOLE_MATCH", market_name: "WINNER_WHOLE_MATCH", selection_name: "10",
    event_name: "Chicago - Utah", native_start: NOW0 + 3600,
    deep_link: {
      schema: "surebet-deeplink/1", bookmaker: "TipsportSK", native_event_id: "8404731",
      native_market_id: "2310678482", native_selection_id: "2804492286",
      event_url: "https://www.tipsport.sk/kurzy/zapas/hokej-chicago-utah/8404731",
      capabilities: { event_link: true }, limitations: [],
    },
  };
  const tipsportAct = ctx.eventAction(tipsportLeg, { key: "k2", active_since: NOW0, actionable_until: NOW0 + 200, identity_valid_until: NOW0 + 200, event: { sport: "icehockey" }, market: "h2h", legs: [tipsportLeg] }, 0, NOW0);
  assert.ok(tipsportAct && tipsportAct.includes("data-slip="), "TipsportSK 10 selection permitted");

  const stakeFid = "30b3177a-f5dd-47cf-b769-26fd6320489d";
  const stakeLeg = {
    bookmaker: "Stake", source: "prematch", fixture: stakeFid, market_id: `${stakeFid}:mkt88000016`, selection_id: "12",
    outcome: "over", price: 2.1, type_id: "412", market_name: "Total Points", selection_name: "Over 215.5",
    event_name: "Lakers - Celtics", native_start: NOW0 + 300,
    deep_link: {
      schema: "surebet-deeplink/1", bookmaker: "Stake", native_event_id: stakeFid,
      native_market_id: `${stakeFid}:mkt88000016`, native_selection_id: "12",
      event_url: `https://stake.com/sports/basketball/usa/nba/${(NOW0 + 300) * 1000}-lakers-celtics`,
      capabilities: { event_link: true }, limitations: [],
    },
  };
  const stakeAct = ctx.eventAction(stakeLeg, { key: "k3", active_since: NOW0, actionable_until: NOW0 + 200, identity_valid_until: NOW0 + 200, event: { sport: "basketball" }, market: "totals_ft", legs: [stakeLeg] }, 0, NOW0);
  assert.ok(stakeAct && stakeAct.includes("data-slip="), "Stake mkt88000016 Totals permitted by loaded matrix");

  assert.equal(consoleErrors.length, 0);
});

test("Audit regressions: period/Slovak market families, R16 un-accept clamp, fail-closed hud-pair deadline, validated event_url", async () => {
  const helperPosts = [];
  const { ctx, body, consoleErrors } = await bootFull(async (url, opts) => {
    const u = String(url);
    if (opts?.method === "POST") helperPosts.push([u, JSON.parse(opts.body)]);
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/status")) return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false }) };
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  });
  await new Promise((r) => setTimeout(r, 20));

  // 1) Period prefixes & Slovak names in normalizeMarketFamily()
  const nm = ctx.PrepPanel.normalizeMarketFamily;
  assert.equal(nm("rt_h2h", "Výsledok zápasu"), "1X2/Moneyline");
  assert.equal(nm("1h_ah_-0.5", ""), "Handicap");
  assert.equal(nm("q1_totals_45.5", "Počet bodov"), "Totals");
  assert.equal(nm("", "Dvojtip"), "Double Chance");
  assert.equal(nm("", "Stávka bez remízy"), "Draw No Bet");
  assert.equal(nm("", "Oba tímy dajú gól"), "BTTS");
  assert.equal(nm("", "Ázijský hendikep"), "Handicap");
  assert.equal(nm("p1_winner", "Víťaz zápasu"), "1X2/Moneyline");

  // Period-prefixed market works in supportsMatrixPick
  const tiposPer = {
    bookmaker: "Tipos", source: "prematch", fixture: "778899", market_id: "112233", selection_id: "445566",
    selection_name: "Viac 80.5", market_name: "Počet bodov 1. polčas", native_competition: "NBA",
  };
  assert.equal(ctx.PrepPanel.supportsMatrixPick(tiposPer, { event: { sport: "basketball" }, market: "1h_totals_80.5" }, ""), true);

  // 2) R16 whole-euro clamping when toggling accepted leg off
  const opp = makeOpp({ key: "reg-r16" });
  // 4) Unvalidated/evil event_url must NEVER be rendered in Prep Panel <a href>
  opp.legs[0].deep_link.event_url = "javascript:alert(1)";
  opp.legs[1].deep_link.event_url = "https://evil.example/tipovanie/zapas/1016735749";
  vm.runInContext("S.off = (1800000100) - Date.now()/1000;", ctx);
  vm.runInContext("S.arb = globalThis.__arb;", Object.assign(ctx, {
    __arb: {
      now: NOW0 + 100, running: true, runs: 1, params: { stake: 100 }, config: { stake: 100 },
      execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
      opportunities: [opp],
    },
  }));
  await ctx.PrepPanel.openPrepPanel("reg-r16");
  const ov = body.querySelector("#prep-panel-overlay");
  assert.ok(!ov.innerHTML.includes("javascript:alert"), "javascript: URL must be rejected");
  assert.ok(!ov.innerHTML.includes("evil.example"), "foreign-host URL must be rejected");

  // Switch leg 0 to accepted -> set fractional 4,13 -> switch back to "none" -> must clamp to 400 cents (4,00 €)
  const modeSel = ov.querySelector("#pp-calc-mode");
  modeSel.value = "0";
  modeSel.dispatch("change");
  const stake0 = ov.querySelector('input[data-pp-stake="0"]');
  stake0.value = "4,13";
  stake0.dispatch("input");
  assert.equal(ctx.PrepPanel._state.prep.legs[0].stakeCents, 413);
  const modeSel2 = ov.querySelector("#pp-calc-mode");
  modeSel2.value = "none";
  modeSel2.dispatch("change");
  assert.equal(ctx.PrepPanel._state.prep.legs[0].stakeCents, 400, "non-accepted leg must be clamped back to whole euros (400 cents)");
  const calcHtml = ov.querySelector("#pp-calc-slot").innerHTML;
  assert.ok(calcHtml.includes("4,00 €") && !calcHtml.includes("4,13 €"), "calculator note & math must not retain fractional 4,13 €");

  // 3) Fail-closed hud-pair when valid_until is null (never invent n + 15)
  const noDeadlineOpp = makeOpp({
    key: "no-deadline",
    actionable_until: null,
    identity_valid_until: null,
    actionable_window: { valid_until: null, policy_max_age_sec: 30, insufficient_samples: true, sample_count: 0, min_samples_required: 5 },
    feasibility: {
      math: { valid: true, status: "valid", blockers: [] },
      verification: { valid: true, status: "verified", valid_until: null, policy_max_age_sec: 30, blockers: [] },
      technical: { valid: true, status: "realizable", distinct_bookmakers: true, blockers: [] },
      realizable: true,
    },
  });
  vm.runInContext("S.arb = globalThis.__arb;", Object.assign(ctx, {
    __arb: {
      now: NOW0 + 100, running: true, runs: 1, params: { stake: 100 }, config: { stake: 100 },
      execution: { stake: 100, leg_limit: 80, daily_cap: 500, start: "00:00", end: "23:59" },
      opportunities: [noDeadlineOpp],
    },
  }));
  await ctx.PrepPanel.openPrepPanel("no-deadline");
  const beforePosts = helperPosts.filter(([u]) => u.endsWith("/hud-pair")).length;
  ov.querySelector("#pp-hud-pair").dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const afterPosts = helperPosts.filter(([u]) => u.endsWith("/hud-pair")).length;
  assert.equal(afterPosts, beforePosts, "hud-pair MUST fail closed when valid_until is null (never fabricate n + 15)");
  assert.ok(ov.innerHTML.includes("Chýba platný termín potvrdenia"));

  // 5) Unconfirmed opp with identity_valid_until = now + 3600 MUST render "Čaká na potvrdenie" and NEVER "Zostáva"
  const unconfirmedIdVerified = makeOpp({
    key: "unconf-id-ok",
    realizable: false,
    actionable: false,
    actionable_until: null,
    identity_verified: true,
    identity_valid_until: NOW0 + 3700,
    revalidation: { status: "detected", legs: [] },
    feasibility: {
      math: { valid: true, status: "valid", blockers: [] },
      verification: { valid: false, status: "unverified", identity_verified: true, quotes_confirmed: false, valid_until: null, policy_max_age_sec: 30, blockers: ["quotes_unconfirmed"] },
      technical: { valid: true, status: "realizable", distinct_bookmakers: true, blockers: [] },
      realizable: false,
    },
    actionable_window: {
      valid_until: null,
      remaining_confirmation_sec: null,
      policy_max_age_sec: 30,
      sample_count: 0,
      min_samples_required: 5,
      insufficient_samples: true,
      median_prep_sec: null,
      ttl_extended: false,
    },
  });
  const awHtml = ctx.PrepPanel.renderActionableWindow(unconfirmedIdVerified, EMPTY_ARB, NOW0 + 100);
  assert.ok(awHtml.includes("Čaká na potvrdenie (limit 30 s)"), "unconfirmed opp must render Čaká na potvrdenie");
  assert.ok(!awHtml.includes("Zostáva"), "unconfirmed opp must NEVER render Zostáva countdown from identity_valid_until");
  assert.equal(consoleErrors.length, 0);
});

test("Origin gate (#32): non-18790 origins emit zero background /status fetches; 18790 & SUREBET_HELPER_ORIGIN auto-poll", async () => {
  const statusUrls = [];
  const { ctx, body, consoleErrors } = await bootFull(async (url) => {
    const u = String(url);
    if (u.includes("/status")) {
      statusUrls.push(u);
      return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false }) };
    }
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/api/prefill/telemetry")) return { ok: true, status: 200, json: async () => ({ ok: true, entries: [], summary: {} }) };
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }, { href: "http://127.0.0.1:54321/#/arb" });

  await new Promise((r) => setTimeout(r, 20));
  assert.equal(ctx.PrepPanel.helperAutoPollAllowed(), false);
  assert.equal(statusUrls.length, 0, "init() on non-18790 origin must NOT fetch /status");
  assert.ok(body.querySelector("#helper-health-badge").innerHTML.includes("Pomocník: nedostupný"));

  // tick(), openPrepPanel(), and openSupportModal() must also emit zero automatic /status fetches
  ctx.tick();
  await ctx.PrepPanel.openPrepPanel(makeOpp({ key: "ephemeral-opp" }));
  ctx.PrepPanel.openSupportModal("matrix");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(statusUrls.length, 0, "tick/openPrepPanel/openSupportModal on non-18790 origin must NOT auto-fetch /status");

  // Explicit manual Refresh (pollHelperStatus({ force: true })) still works on demand
  await ctx.PrepPanel.pollHelperStatus({ force: true });
  assert.equal(statusUrls.length, 1, "explicit manual pollHelperStatus({force:true}) still works");
  assert.equal(consoleErrors.length, 0);

  // Explicit SUREBET_HELPER_ORIGIN enables auto-polling even on ephemeral port
  const overrideUrls = [];
  const res2 = await bootFull(async (url) => {
    const u = String(url);
    if (u.includes("/status")) {
      overrideUrls.push(u);
      return { ok: true, status: 200, json: async () => ({ status: "ok", ok: true, version: "1.0.0", support_matrix_version: "2026-12-15.1", chrome_ready: true, busy: false }) };
    }
    if (u.includes("/api/prefill/support-matrix")) return { ok: true, status: 200, json: async () => sampleMatrix() };
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0 }) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) return { ok: true, status: 200, json: async () => EMPTY_ARB };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }, { href: "http://127.0.0.1:54321/#/arb", helperOrigin: "http://127.0.0.1:18791" });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(res2.ctx.PrepPanel.helperAutoPollAllowed(), true);
  assert.equal(overrideUrls.length, 1, "SUREBET_HELPER_ORIGIN enables auto-poll on init()");
  assert.equal(res2.consoleErrors.length, 0);
});
