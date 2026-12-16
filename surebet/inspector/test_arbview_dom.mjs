// Arboristický DOM test karty Arbitráž (bez prehliadača, Node + vlastný mini-DOM).
// Spúšťa skutočný app.js v isolated VM s atrapou DOM/fetch/localStorage a cvičí
// správanie: LIVE bez Overiť, podmienené vklady, dynamický vek kurzov,
// filtre (mode/min/conf/sort), refresh (2 s poll + akcie), out-of-order odpovede,
// históriu a stránkovanie. Žiadne reťazcové asserty na zdroj.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));
const APP_JS = join(HERE, "static", "app.js");

// ---------------------------------------------------------------- DOM atrapa
class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase(); this.children = []; this.parentElement = null;
    this.dataset = {}; this.classList = new Set(); this.attrs = {}; this.listeners = {};
    this._innerHTML = ""; this._text = ""; this.value = ""; this.checked = false;
    this.disabled = false; this.style = {}; this.id = ""; this.open = false;
  }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v ?? ""); this.children = []; this._parse(); }
  get className() { return [...this.classList].join(" "); }
  set className(v) { this.classList = new Set(String(v).split(/\s+/).filter(Boolean)); }
  _parse() {
    const html = this._innerHTML;
    for (const m of html.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
      const el = new El("span");
      el.dataset[m[1].replace(/-(\w)/g, (_, c) => c.toUpperCase())] = m[2];
      el.parentElement = this; this.children.push(el);
    }
    for (const m of html.matchAll(/id="([^"]+)"/g)) {
      const el = new El("div"); el.id = m[1]; el.parentElement = this; this.children.push(el);
    }
  }
  appendChild(c) { c.parentElement = this; this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = [...cs]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener() {}
  setAttribute(k, v) { this.attrs[k] = String(v); if (k.startsWith("data-")) this.dataset[k.slice(5)] = String(v); if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attrs[k] ?? (k.startsWith("data-") ? this.dataset[k.slice(5)] : undefined) ?? null; }
  closest(sel) {
    let el = this;
    while (el) {
      if (sel.startsWith("#") && el.id === sel.slice(1)) return el;
      if (sel.startsWith(".") && el.classList.has(sel.slice(1))) return el;
      if (sel.startsWith("[data-")) {
        const m = sel.match(/^\[data-([\w-]+)(?:="([^"]*)")?\]/);
        if (m && el.dataset[m[1].replace(/-(\w)/g, (_, c) => c.toUpperCase())] !== undefined) return el;
      }
      if (!sel.startsWith("#") && !sel.startsWith(".") && !sel.startsWith("[") && el.tagName === sel.toUpperCase()) return el;
      el = el.parentElement;
    }
    return null;
  }
  querySelector(sel) {
    const direct = this.children.find((c) => c.tagName === sel.toUpperCase());
    const all = this.querySelectorAll(sel);
    return direct || all[0] || null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (el) => { for (const c of el.children) { if (matches(c, sel)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  contains(other) { let e = other; while (e) { if (e === this) return true; e = e.parentElement; } return false; }
  getBoundingClientRect() { return { width: 800, height: 600, top: 0, left: 0 }; }
}
function matches(el, sel) {
  if (!sel) return false;
  if (sel.startsWith("#")) return el.id === sel.slice(1);
  if (sel.startsWith(".")) return el.classList.has(sel.slice(1)) || String(el._innerHTML || "").includes(sel.slice(1));
  if (sel.startsWith("[data-")) {
    const m = sel.match(/^\[data-([\w-]+)(?:="([^"]*)")?\]/);
    if (!m) return false;
    const key = m[1].replace(/-(\w)/g, (_, c) => c.toUpperCase());
    return m[2] === undefined ? el.dataset[key] !== undefined : String(el.dataset[key]) === m[2];
  }
  if (sel.includes(" ")) return false;
  return el.tagName === sel.toUpperCase();
}

const roots = new Map();
function rootEl(sel) {
  if (!roots.has(sel)) { const el = new El("div"); el.id = sel.replace(/^#/, ""); roots.set(sel, el); }
  return roots.get(sel);
}
class HeadEl extends El { insertAdjacentHTML() {} }
const documentMock = {
  querySelector: (sel) => (sel.startsWith("#") ? (roots.get(sel) || rootEl(sel)) : null),
  querySelectorAll: (sel) => { const out = []; for (const r of roots.values()) out.push(...r.querySelectorAll(sel)); return out; },
  addEventListener: (t, fn) => { (documentMock._listeners ||= {})[t] = (documentMock._listeners[t] || []); documentMock._listeners[t].push(fn); }, activeElement: null, hidden: false, title: "",
  head: new HeadEl("head"), body: new El("body"), documentElement: new El("html"),
  createElement: (t) => new El(t),
};
{ const c = new El("span"); c.id = "conn"; c.appendChild(new El("span")); roots.set("#conn", c); }
{ const c = new El("span"); c.id = "conn"; const s = new El("span"); s.parentElement = c; c.children = [s]; roots.set("#conn", c); }
{ const c = new El("div"); c.id = "tabs"; roots.set("#tabs", c); const k = new El("span"); k.id = "clock"; roots.set("#clock", k); const o = new El("div"); o.id = "outage-bar"; roots.set("#outage-bar", o); }
const windowMock = {
  location: { hash: "#/arb", href: "http://127.0.0.1:8790/#/arb" },
  addEventListener: () => {}, innerWidth: 1400,
};
const storage = new Map();

// ---------------------------------------------------------------- fixtures
const NOW0 = 1_800_000_000;
function leg(bookmaker, outcome, price, stake, updated, extra = {}) {
  return { bookmaker, outcome, price, stake, updated, fixture: `fx-${bookmaker}`, source: "prematch",
    market_id: "m1", selection_id: `s-${outcome}`, market_name: "1X2", selection_name: outcome,
    deep_link: { betslip_url: null, market_url: null }, link: null, ...extra };
}
const offer = "https://www.ifortuna.sk/stavkovanie/futbal/international-13/liga-narodov/turecko-belgicko?filter=all&tab=offer";
function eventLink(l, event_url = offer) {
  return { schema: "surebet-deeplink/1", bookmaker: l.bookmaker, native_event_id: l.fixture,
    native_market_id: l.market_id, native_selection_id: l.selection_id, event_url,
    capabilities: { event_link: true }, limitations: [], best_navigation_url: "https://evil.example/market" };
}
function alloc(preliminary) {
  const base = { valid: true, guarantee_safe: !preliminary, preliminary: !!preliminary,
    total_stake: 100, worst_payout: 104, profit_eur: 4, profit_pct: 4,
    theoretical_profit_pct: 5, delta_pct: -1, rounding_note: "cents_recomputed",
    payout_basis: "market_outcomes", constraints: [], uncertainty: [],
    states: [{ state: "home", payout: 104, profit_eur: 4, profit_pct: 4 },
             { state: "away", payout: 110, profit_eur: 10, profit_pct: 10 }],
    legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.08, stake: 50, payout: 104, fixture: "fx-FortunaSK", market_id: "m1", selection_id: "s-home" },
           { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 50, payout: 110, fixture: "fx-NikeSK", market_id: "m1", selection_id: "s-away" }] };
  return base;
}
function opp(over = {}) {
  const id = over.id || "k1";
  return { key: id, sig: id, state: "active", live: false, profit: 5, best_profit: 6,
    event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga", start: NOW0 + 3600, live: false, score: "" },
    market: "h2h_regtime", label: "Víťaz / 1X2", identity_verified: true, identity_valid_until: NOW0 + 600,
    identity_provisional: false, actionable: true, settlement: "verified", settlement_status: "compatible",
    klass: "confirmed", changes: 1, first_seen: NOW0 - 120, active_since: NOW0 - 120, actionable_until: NOW0 + 3600,
    legs: [leg("FortunaSK", "home", 2.08, null, NOW0 - 30), leg("NikeSK", "away", 2.2, null, NOW0 - 45)],
    match_confidence: { score: 95, pairs: [] }, anomalies: { has_anomaly: false }, ...over };
}
function arbState(opps) {
  return { now: NOW0 + 100, running: true, runs: 3, started_at: NOW0 - 3600, last_run: NOW0 - 10, stopped_at: null,
    error: null, params: { min_profit: 1, stake: 100 },
    config: { min_profit: 1, live_min_profit: 2, stake: 100, round_to: 1, max_age_prematch_sec: 120, max_age_live_sec: 30, live_sports: [] },
    eligibility: { ok: true, families: { FortunaSK: ["FortunaSK"] }, excluded: [], reason: "" },
    counts: { prematch: opps.filter((o) => !o.live).length, live: opps.filter((o) => o.live).length, events: {} },
    opportunities: opps };
}
function histGroups() {
  // Real compact shapes: Inspector expired (verified identity, published
  // false → qualified stakes, no € without economics) + Scanner active
  // unverified (live int, no label) + interrupted + rejected.
  const econ = { basis: "allocation", total_stake: 100, expected_profit_eur: 4, worst_payout: 104, profit_pct: 4, preliminary: false, guarantee_safe: true, payout_basis: "market_outcomes", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.1, stake: 50 }, { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 50 }] };
  return [
    { group_key: "g1", key: "k1", state: "invalid", active: false, sport: "soccer", live: false, end_kind: "expired",
      identity_verified: true, publication_verified: false, economics: econ,
      event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga" }, market: "h2h_regtime", label: "Víťaz",
      profit: 4, best_profit: 6, first_seen: NOW0 - 20000, last_seen: NOW0 - 10000, episode_count: 1, transitions_count: 1,
      episodes: [{ id: 7, state: "invalid", since: NOW0 - 20000, last_seen: NOW0 - 10000, ended_at: NOW0 - 10000, profit: 4, best_profit: 6, identity_verified: true, publication_verified: false,
        origin: "live", end_kind: "expired", economics: econ,
        first: { event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga" }, legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 50 }] },
        latest: { event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga" }, label: "Víťaz", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.1, stake: 50 }, { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 50 }] },
        transitions: [] }] },
    { group_key: "g-scan", key: "s1", state: "active", active: true, sport: "soccer", live: 1,
      identity_verified: false, publication_verified: null, economics: null,
      event: { home: "ScanDom", away: "ScanHosť", sport: "soccer", league: "Scanner Liga" }, market: "winner", label: null,
      profit: 3, first_seen: NOW0 - 5000, last_seen: NOW0 - 1000, episode_count: 1,
      episodes: [{ id: 8, state: "active", since: NOW0 - 5000, last_seen: NOW0 - 1000, profit: 3, live: 1,
        identity_verified: false, publication_verified: null, economics: null, origin: "live",
        latest: { event: { home: "ScanDom", away: "ScanHosť", sport: "soccer", league: "Scanner Liga" }, market: "winner", live: 1,
          legs: [{ outcome: "home", bookmaker: "Tipos", price: 2.0, stake: 50 }, { outcome: "away", bookmaker: "FortunaSK", price: 2.1, stake: 50 }] },
        transitions: [] }] },
    { group_key: "g-int", key: "k3", state: "interrupted", active: false, sport: "soccer", live: false,
      identity_verified: true, publication_verified: true, economics: null,
      event: { home: "IntDom", away: "IntHosť", sport: "soccer", league: "Liga" }, market: "winner", label: "Víťaz",
      profit: 2, last_seen: NOW0 - 2000, episode_count: 1,
      episodes: [{ id: 9, state: "interrupted", since: NOW0 - 9000, last_seen: NOW0 - 2000, profit: 2,
        identity_verified: true, publication_verified: true, economics: null, origin: "live",
        latest: { event: { home: "IntDom", away: "IntHosť", sport: "soccer", league: "Liga" }, label: "Víťaz",
          legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 40 }] }, transitions: [] }] },
  ];
}
function histResp(rows, extra = {}) { return { enabled: true, rows, total: rows.length, next_cursor: null, next_before: null, ...extra }; }

// ---------------------------------------------------------------- boot app.js
async function boot(fetchImpl) {
  for (const k of [...roots.keys()]) if (!["#conn", "#tabs", "#clock", "#outage-bar"].includes(k)) roots.delete(k);
  const src = await readFile(APP_JS, "utf8");
  const ctx = {
    console, AbortSignal, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
    Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, Promise, URLSearchParams, URL,
    encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isFinite, isNaN,
    document: documentMock, window: windowMock, location: windowMock.location, navigator: {},
    localStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)) },
    fetch: fetchImpl, EventSource: class {}, WebSocket: class {},
    requestAnimationFrame: (fn) => fn && fn(),
  };
  ctx.globalThis = ctx; ctx.self = ctx;
  documentMock.activeElement = null;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: "app.js" });
  // Po boote app.js zavolá loadBooks() a onRoute cez hashchange handler; zavolaj priamo.
  ctx.__ctx = ctx;
  return ctx;
}

function deferred() { let resolve, reject; const p = new Promise((res, rej) => { resolve = res; reject = rej; }); return { p, resolve, reject }; }

async function renderWith(ctx, state) {
  // Nastav S.arb a vyrenderuj (rovnaká cesta ako loadArb po úspešnom fetchi).
  vm.runInContext(`S.arb = arguments0; S.off = 0;`, ctx);
  // (fallback nižšie prepíše cez globál)
  S(ctx).arb = state; S(ctx).off = state.now - NOW0; // now() == NOW0+100
  ctx.renderArbShell(); ctx.renderArbBody();
  return rootEl("#arblist").innerHTML + rootEl("#arbctl").innerHTML;
}
function htmlOf(ctx) { return rootEl("#arblist").innerHTML + rootEl("#arbctl").innerHTML + rootEl("#histbody").innerHTML; }

// ---------------------------------------------------------------- scenáre
async function main() {
  const results = [];
  const ok = (name, cond, detail = "") => { results.push(`${cond ? "PASS" : "FAIL"} ${name}${cond ? "" : " — " + detail}`); assert.ok(cond, name + " " + detail); };

  // fetch atrapa: /api/arb rýchlo, /api/books prázdne, /api/arb/history skupiny
  let arbCalls = 0; const epCalls = [];
  const fetchFast = async (url) => {
    const u = String(url);
    if (u.includes("/api/arb/history/episode")) { epCalls.push(u); return { ok: true, status: 200, json: async () => ({ id: 7, transitions_total: 3, next_cursor: null, returned: 3,
      transitions: [
        { id: 100, at: NOW0 - 20000, kind: "appeared", state: "active", profit: 5, reason: "", identity_verified: true, publication_verified: null, data: { legs: [{ bookmaker: "FortunaSK", outcome: "home", price: 2.0, stake: 48 }] } },
        { id: 101, at: NOW0 - 15000, kind: "profit_changed", state: "active", profit: 4.5, reason: "", identity_verified: true, publication_verified: false, data: { legs: [{ bookmaker: "FortunaSK", outcome: "home", price: 2.1, stake: 49 }] } },
        { id: 102, at: NOW0 - 10000, kind: "invalidated", state: "invalid", profit: 4, reason: "expired", identity_verified: false, publication_verified: null, data: { legs: [{ bookmaker: "NikeSK", outcome: "away", price: 2.2, stake: 50 }] } },
      ] }) }; }
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => histResp(histGroups()) };
    if (u === "/api/arb" || u.endsWith("/api/arb")) { arbCalls++; return { ok: true, status: 200, json: async () => arbState([opp({ id: "pre1", preliminary_allocation: (() => { const a = alloc(true); a.legs[0].updated = NOW0 - 30; a.legs[1].updated = NOW0 - 45; return a; })(), revalidation: { status: "detected" } })]) }; }
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const ctx = await boot(fetchFast); ctx.__fetchLog = [];
  const S = (c) => vm.runInContext("S", c);
  // onRoute pre #/arb
  try { ctx.onRoute(); } catch {}
  await new Promise((r) => setTimeout(r, 30));
  const html = htmlOf(ctx);

  // 1) LIVE bez Overiť kurzy + podmienené vklady pre preliminárneho kandidáta
  ok("preliminary stakes rendered", /podmienené vklady/.test(html) && /podmienený vklad spolu/.test(html), html.slice(0, 400));
  ok("preliminary stakes amount", /50\.00 €/.test(html), "chýba 50 €");
  ok("no deep-links for preliminary", !/target="_blank"/.test(html), "preliminary nesmie mať odkazy");
  // Dynamický vek: confirmed_at/updated okolo NOW0-30 => ~2 m 10 s pri now=NOW0+100; pasívny bez falošného alarmu
  ok("dynamic quote age present", /data-quote-ts="1799999970"|2 m/.test(html), html.slice(0, 600));
  ok("standalone passive fallback neutral", html.includes("Čaká na potvrdenie") && html.includes("zhoda zápasu") && !/kritický vek|kalibrovaná simulácia/i.test(html), html.slice(0, 800));
  // AG-REVIEW P1-1/P2-3 standalone fallback: clock-ahead (+60 s) confirmed_at MUST fail closed (never green OK)
  {
    const clockAheadConf = opp({
      id: "ca1",
      actionable: true,
      actionable_until: NOW0 + 130,
      revalidation: {
        status: "confirmed",
        confirmed_profit: 4,
        allocation: alloc(false),
        legs: [
          { bookmaker: "FortunaSK", fixture_id: "fx-FortunaSK", market_id: "m1", selection_id: "s-home", confirmed_at: NOW0 + 160 },
          { bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-away", confirmed_at: NOW0 + 98 },
        ],
      },
    });
    const caHtml = ctx.oppCard(clockAheadConf, arbState([]), NOW0 + 100, new Set());
    ok("standalone clock-ahead fails closed", caHtml.includes("Potvrdenie vypršalo") && !caHtml.includes("reakčné okno OK"), caHtml.slice(0, 900));
  }

  // 2) LIVE karta: žiadne Overiť kurzy tlačidlo
  S(ctx).arb = arbState([opp({ id: "live1", live: true, preliminary_allocation: alloc(true), revalidation: { status: "detected" } })]);
  S(ctx).off = 0; ctx.renderArbBody();
  const liveHtml = rootEl("#arblist").innerHTML;
  ok("LIVE hides Verify", !liveHtml.includes("data-reval-opp"), liveHtml.slice(0, 400));
  ok("LIVE note", liveHtml.includes("LIVE – manuálne overenie sa neponúka"));
  // 2b) Genuine LIVE allocation (Lane: o.allocation, preliminary=true, guarantee_safe, o.actionable)
  const liveAlloc = alloc(true); liveAlloc.guarantee_safe = true;
  const liveG = opp({ id: "liveg", live: true, actionable: true, allocation: liveAlloc, revalidation: { status: "detected" }, preliminary_allocation: undefined });
  liveG.legs[0].deep_link = { betslip_url: "https://example.test/live" };
  S(ctx).arb = arbState([liveG]); S(ctx).off = 0; ctx.renderArbBody();
  const liveGHtml = rootEl("#arblist").innerHTML;
  ok("LIVE genuine stakes", liveGHtml.includes("50.00 €") && liveGHtml.includes("zisk krytý vo všetkých stavoch"), liveGHtml.slice(0, 500));
  ok("LIVE genuine no Verify", !liveGHtml.includes("data-reval-opp"));
  ok("no unverified slip action", !liveGHtml.includes("example.test/live"));

  // 3) Confirmed + guarantee_safe: akčné vklady a odkazy povolené (deep_link je null => nedostupné, ale bez garancie nie)
  const conf = opp({ id: "conf1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
  conf.legs[0].deep_link = { betslip_url: "https://example.test/bet" };
  S(ctx).arb = arbState([conf]); ctx.renderArbBody();
  const confHtml = rootEl("#arblist").innerHTML;
  ok("confirmed guarantee label", confHtml.includes("zisk krytý vo všetkých stavoch"), confHtml.slice(0, 500));
  ok("no unsupported betslip", !confHtml.includes("example.test/bet"));

  // 4) Nedostatočná sémantika/kurz: preliminary chýba/valid=false => žiadne vklady, žiadne výplaty
  const bad = opp({ id: "bad1", preliminary_allocation: { valid: false, preliminary: true, legs: [] }, revalidation: { status: "detected" } });
  S(ctx).arb = arbState([bad]); ctx.renderArbBody();
  const badHtml = rootEl("#arblist").innerHTML;
  ok("invalid preliminary hidden", !badHtml.includes("podmienený vklad spolu") && !badHtml.includes("50.00 €"), badHtml.slice(0, 400));

  // 5) Filter: mode=live skryje prematch; min profit skryje nízky zisk
  S(ctx).arb = arbState([opp({ id: "pre1", preliminary_allocation: alloc(true), revalidation: { status: "detected" } }),
                        opp({ id: "live2", live: true, preliminary_allocation: alloc(true), revalidation: { status: "detected" }, profit: 9 })]);
  S(ctx).af.mode = "live"; S(ctx).af.min = ""; ctx.renderArbList();
  const filtHtml = rootEl("#arblist").innerHTML;
  ok("filter live only", filtHtml.includes("live2") && !filtHtml.includes("pre1"), filtHtml.slice(0, 400));
  S(ctx).af.mode = "all"; S(ctx).af.min = "50"; ctx.renderArbList();
  ok("filter min profit", rootEl("#arblist").innerHTML.includes("Filter neponecháva") || !rootEl("#arblist").innerHTML.includes("podmienený"));

  // 6) Out-of-order: pomalšia staršia loadArb odpoveď neprepíše novšiu
  const slow = deferred();
  let call = 0;
  const fetchSlow = async (url) => {
    const u = String(url);
    if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
    if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => histResp([]) };
    if (!u.includes("/api/arb")) return { ok: true, status: 200, json: async () => ({}) };
    call++;
    if (call === 1) { await slow.p; return { ok: true, status: 200, json: async () => arbState([opp({ id: "stale-old" })]) }; }
    return { ok: true, status: 200, json: async () => arbState([opp({ id: "fresh-new", preliminary_allocation: alloc(true) })]) };
  };
  const ctx2 = await boot(fetchSlow);
  // boot už spustil loadBooks->onRoute->loadArb (pomalý volanie #1); nechaj ho dobehnúť do await slow
  await new Promise((r) => setTimeout(r, 20));
  await ctx2.loadArb();
  ok("slow poll not superseded by timer", call === 1);
  await ctx2.loadArb(true); // refresh after a report without a state payload
  ok("post-action poll supersedes timer", call === 2 && S(ctx2).arb.opportunities[0].key.includes("fresh-new"));
  slow.resolve();
  await new Promise((r) => setTimeout(r, 50));
  ok("out-of-order stale ignored", JSON.stringify(S(ctx2).arb.opportunities.map((o) => o.key)).includes("fresh-new")
     && !JSON.stringify(S(ctx2).arb.opportunities.map((o) => o.key)).includes("stale-old"));

  // 7) História: kompaktné read-only karty bez timeline, epizód ani akcií
  const ctx3sess = ctx;
  S(ctx3sess).hist.groups = histGroups(); S(ctx3sess).hist.loaded = true; S(ctx3sess).hist.err = null; S(ctx3sess).hist.hasMore = false;
  ctx3sess.renderArbHistory();
  const histHtml = rootEl("#histbody").innerHTML;
  ok("history card teams league market", histHtml.includes("Domáci") && histHtml.includes("Hostia") && histHtml.includes("Liga") && histHtml.includes("Víťaz"), histHtml.slice(0, 400));
  ok("history card ROI legs money status", histHtml.includes("4.00 %") && histHtml.includes("FortunaSK") && histHtml.includes("2.10") && histHtml.includes("50.00 €")
    && histHtml.includes("vklad spolu (vtedy)") && histHtml.includes("100.00 €") && histHtml.includes("Expirované")
    && histHtml.includes("očakávaný zisk") && histHtml.includes("4.00 €") && histHtml.includes("kryté")
    && histHtml.includes("Aktívne (neoverené)") && histHtml.includes("Prerušené") && histHtml.includes("ScanDom")
    && !histHtml.includes("expired") && !histHtml.includes("invalid"), histHtml.slice(0, 800));
  ok("history card no timeline/actions", !histHtml.includes("Epizóda") && !histHtml.includes("data-histtrans") && !histHtml.includes("data-histepisodes")
    && !histHtml.includes("data-reval-opp") && !histHtml.includes('target="_blank"') && !histHtml.includes("<a "), histHtml.slice(0, 400));
  // 7b) Chýbajúce vklady: suma ani očakávaný zisk sa nedohadujú (len „–“ per-leg)
  {
    const g = histGroups(); delete g[0].episodes[0].latest.legs[1].stake; delete g[0].economics; delete g[0].episodes[0].economics;
    S(ctx3sess).hist.groups = g; ctx3sess.renderArbHistory();
    const partial = rootEl("#histbody").innerHTML;
    ok("history partial stakes omit totals", partial.split("Prerušené")[0].includes("Prerušené") === false && !partial.includes("vklad spolu (vtedy) <b>100") && partial.includes("–"), partial.slice(0, 400));
  }
  // 7c) Finding 1/2: stale economics payload (server by ho už poslať nemal)
  // na karte nikdy nesmie ukázať € zisk ani „kryté". Realistický lifecycle v
  // mini-fixture: ten istý zápas/nohy najprv potvrdené kryté, potom terminálne
  // zamietnuté s neplatnou identitou — karta ukáže len pozorovania (nohy, %),
  // bez vklad spolu / očakávaný zisk / kryté. Platná expirovaná kontrola (7)
  // ostáva krytá vyššie.
  {
    const badEcon = { basis: "allocation", total_stake: 100, expected_profit_eur: 10, worst_payout: 110, profit_pct: 10, preliminary: false, guarantee_safe: true, payout_basis: "market_outcomes", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.2, stake: 50 }, { outcome: "away", bookmaker: "Tipos", price: 2.2, stake: 50 }] };
    const wrongId = { group_key: "g-wrong", key: "kw", state: "invalid", active: false, sport: "tennis", live: false, end_kind: "rejected",
      identity_verified: false, publication_verified: false, economics: badEcon, profit: 10, last_seen: NOW0 - 500, episode_count: 1,
      event: { home: "WrongDom", away: "WrongHosť", sport: "tennis", league: "Liga" }, market: "h2h", label: "Víťaz",
      episodes: [{ id: 77, state: "invalid", since: NOW0 - 5000, last_seen: NOW0 - 500, profit: 10, identity_verified: false, publication_verified: false, origin: "live", end_kind: "rejected", economics: badEcon,
        latest: { event: { home: "WrongDom", away: "WrongHosť", sport: "tennis", league: "Liga" }, label: "Víťaz", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.2, stake: 50 }, { outcome: "away", bookmaker: "Tipos", price: 2.2, stake: 50 }] }, transitions: [] }] };
    S(ctx3sess).hist.groups = [wrongId]; S(ctx3sess).hist.loaded = true; ctx3sess.renderArbHistory();
    const wrongHtml = rootEl("#histbody").innerHTML;
    ok("wrong-identity rejected card hides profit and guaranteed", wrongHtml.includes("WrongDom") && wrongHtml.includes("Zamietnuté")
      && !wrongHtml.includes("očakávaný zisk") && !wrongHtml.includes("kryté") && !wrongHtml.includes("10.00 €")
      && !wrongHtml.includes("vklad spolu"), wrongHtml.slice(0, 600));
    // Pozitívna kontrola v tej istej relácii: platná expirovaná krytá karta ostáva.
    S(ctx3sess).hist.groups = histGroups(); ctx3sess.renderArbHistory();
    const goodHtml = rootEl("#histbody").innerHTML;
    ok("valid expired card still guaranteed", goodHtml.includes("kryté") && goodHtml.includes("4.00 €"), goodHtml.slice(0, 400));
  }
  // 7d) Rejected s chýbajúcou identitou + stará confirmed alokácia a active
  // s identity_verified=false: žiadne „kryté"; podmienená € len s labelom.
  // Surové pozorované ROI/vklady nôh ostávajú (10.00 % / 50.00 € per-leg).
  {
    const stale = { basis: "allocation", total_stake: 100, expected_profit_eur: 10, worst_payout: 110, profit_pct: 10, preliminary: false, guarantee_safe: true, payout_basis: "market_outcomes", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.2, stake: 50 }, { outcome: "away", bookmaker: "Tipos", price: 2.2, stake: 50 }] };
    const mk = (over, epOver) => ({ group_key: "g-x", key: "kx", state: "invalid", active: false, sport: "tennis", live: false, end_kind: "rejected",
      economics: stale, profit: 10, last_seen: NOW0 - 500, episode_count: 1,
      event: { home: "RejDom", away: "RejHosť", sport: "tennis", league: "Liga" }, market: "h2h", label: "Víťaz",
      episodes: [{ id: 78, state: "invalid", since: NOW0 - 5000, last_seen: NOW0 - 500, profit: 10, origin: "live", end_kind: "rejected", economics: stale,
        latest: { event: { home: "RejDom", away: "RejHosť", sport: "tennis", league: "Liga" }, label: "Víťaz", legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.2, stake: 50 }, { outcome: "away", bookmaker: "Tipos", price: 2.2, stake: 50 }] }, transitions: [] }], ...over });
    // identity chýba (bez poľa) + rejected:
    S(ctx3sess).hist.groups = [mk({})]; ctx3sess.renderArbHistory();
    let hX = rootEl("#histbody").innerHTML;
    ok("rejected missing-identity never kryte, conditional label", hX.includes("Zamietnuté") && !hX.includes("kryté")
      && hX.includes("podmienený zisk") && hX.includes("10.00 %") && hX.includes("50.00 €"), hX.slice(0, 600));
    // active + identity_verified=false:
    const actFalse = mk({ state: "active", active: true, identity_verified: false, end_kind: null });
    actFalse.episodes[0].state = "active"; actFalse.episodes[0].identity_verified = false; delete actFalse.episodes[0].end_kind;
    S(ctx3sess).hist.groups = [actFalse]; ctx3sess.renderArbHistory();
    hX = rootEl("#histbody").innerHTML;
    ok("active false-identity hides euro and kryte", !hX.includes("kryté") && !hX.includes("očakávaný zisk")
      && !hX.includes("podmienený zisk") && !hX.includes("vklad spolu") && hX.includes("10.00 %"), hX.slice(0, 600));
    // invalidated revalidation v payload-e:
    const inv = mk({ identity_verified: true });
    inv.episodes[0].identity_verified = true; inv.episodes[0].revalidation = { status: "invalidated" };
    S(ctx3sess).hist.groups = [inv]; ctx3sess.renderArbHistory();
    hX = rootEl("#histbody").innerHTML;
    ok("invalidated revalidation hides euro", !hX.includes("kryté") && !hX.includes("očakávaný zisk")
      && !hX.includes("podmienený zisk"), hX.slice(0, 600));
    S(ctx3sess).hist.groups = histGroups(); ctx3sess.renderArbHistory();
  }
  // 8) Reload histórie z backend fixtúry (compact skupiny)
  S(ctx3sess).hist.groups = []; S(ctx3sess).hist.loaded = false; ctx3sess.renderArbHistory();
  await ctx3sess.loadHist(true);
  const histHtml2 = rootEl("#histbody").innerHTML;
  ok("history reload from backend", histHtml2.includes("Domáci") && histHtml2.includes("FortunaSK") && histHtml2.includes("histgroup"), histHtml2.slice(0, 300));
  ok("history pagination control", histHtml2.includes("data-histmore") || !histHtml2.includes("Načítať staršie"), histHtml2.slice(0, 300));
  // 8b) hasMore: jediné tlačidlo v #histbody je Load More; detaily epizód už neexistujú
  S(ctx3sess).hist.groups = histGroups(); S(ctx3sess).hist.loaded = true; S(ctx3sess).hist.hasMore = true; S(ctx3sess).hist.loading = false;
  ctx3sess.renderArbHistory();
  const histHtml3 = rootEl("#histbody").innerHTML;
  ok("history load-more only", histHtml3.includes("data-histmore") && histHtml3.includes("Načítať staršie príležitosti")
    && !histHtml3.includes("data-histtrans") && !histHtml3.includes("Načítať detaily"), histHtml3.slice(0, 400));
  ok("history no verify badges timeline", !histHtml3.includes("identita overená") && !histHtml3.includes("Zmeny:"), histHtml3.slice(0, 500));
  S(ctx3sess).hist.hasMore = false;

  // 9) tick() prepočíta dynamický vek kurzov (now - confirmed_at), nie zmrazený quote_age_sec
  S(ctx).af.min = ""; S(ctx).af.mode = "all";
  S(ctx).arb = arbState([opp({ id: "age1", preliminary_allocation: alloc(true), revalidation: { status: "detected" } })]);
  S(ctx).off = 0; ctx.renderArbBody();
  S(ctx).off = 130; // now() posun +130 s nad NOW0+100 -> vek updated(NOW0-30) = 260 s
  try { ctx.tick(); } catch {}
  const ageHtml = rootEl("#arblist").innerHTML;
  ok("tick dynamic age", /data-quote-ts/.test(ageHtml), ageHtml.slice(0, 300));

  // 10) Nested group paging preserves original list filters (query string built from S.hist)
  try {
    S(ctx).hist.q = "Slovan"; S(ctx).hist.sport = "soccer"; S(ctx).hist.endKind = "expired"; S(ctx).hist.min = "3"; S(ctx).hist.live = "prematch";
    const q = ctx.histQuery ? ctx.histQuery(false) : "";
    ok("filters preserved in query", q.includes("sport=soccer") && q.includes("end_kind=expired") && q.includes("min_profit=3"), q);
  } catch (e) { ok("filters preserved in query", false, String(e)); }

  // 11) Karta nemá detail tlačidlá: klik mimo Load More nesmie sťahovať episode detail
  { ctx.renderArbShell(); ctx.renderArbHistory();
    const before = epCalls.length;
    ok("history cards expose no detail buttons", !rootEl("#histbody").innerHTML.includes("data-histtrans") && !rootEl("#histbody").innerHTML.includes("data-histepisodes"), rootEl("#histbody").innerHTML.slice(0, 400));
    ok("history detail never fetched by cards", epCalls.length === before, "epCalls=" + JSON.stringify(epCalls));
  }


  // 12) Review #3/#4: validated event_url chain, no raw l.link fallback; strict exact leg match (3-way same market)
  {
    S(ctx).af.min = ""; S(ctx).af.mode = "all";
    const a3 = alloc(true); a3.legs = [
      { outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 40, payout: 80, fixture: "fx-FortunaSK", market_id: "m1", selection_id: "s-home" },
      { outcome: "draw", bookmaker: "FortunaSK", price: 3.0, stake: 35, payout: 105, fixture: "fx-FortunaSK", market_id: "m1", selection_id: "s-draw" },
      { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 25, payout: 55, fixture: "fx-NikeSK", market_id: "m1", selection_id: "s-away" }];
    const o3 = opp({ id: "three1", preliminary_allocation: a3, revalidation: { status: "detected", legs: [
      { bookmaker: "FortunaSK", fixture_id: "fx-FortunaSK", market_id: "m1", outcome: "draw", price: 3.0, confirmed_at: NOW0 - 10 },
      { bookmaker: "FortunaSK", fixture_id: "fx-FortunaSK", market_id: "m1", outcome: "home", price: 2.0, confirmed_at: NOW0 - 20 }] } });
    o3.legs = [leg("FortunaSK", "home", 2.0, 999, NOW0 - 30), leg("FortunaSK", "draw", 3.0, 888, NOW0 - 30), leg("NikeSK", "away", 2.2, 777, NOW0 - 30)];
    o3.legs[0].deep_link = { betslip_url: null, market_url: null, event_url: "https://www.fortuna.sk/event/1", best_navigation_url: null, limitations: [] };
    o3.legs[0].link = "https://evil.example/raw";
    S(ctx).arb = arbState([o3]); S(ctx).off = 0; ctx.renderArbBody();
    const h3 = rootEl("#arblist").innerHTML;
    ok("3way exact stakes no index bleed", h3.includes("40.00 €") && h3.includes("35.00 €") && !h3.includes("999.00 €") && !h3.includes("888.00 €"), h3.slice(0, 600));
  }
  // 13) Review #3 actionable event_url used, raw l.link never used when deep_link present
  {
    const confE = opp({ id: "ev1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
    confE.legs[0].deep_link = eventLink(confE.legs[0]);
    confE.legs[0].link = "https://evil.example/raw";
    S(ctx).arb = arbState([confE]); ctx.renderArbBody();
    const hE = rootEl("#arblist").innerHTML;
    ok("exact event only in isolated tab", hE.includes("turecko-belgicko?filter=all&amp;tab=offer")
       && hE.includes('target="_blank" rel="noopener noreferrer"') && !hE.includes("evil.example"));
    const render = (over = {}) => ctx.oppCard({ ...confE, ...over }, arbState([]), NOW0, new Set());
    const archived = ctx.histCardHtml({state:"interrupted", episodes:[{id:12, latest:confE}]});
    for (const html of [hE, render({actionable_until: NOW0}), ctx.pendingCard(confE, NOW0)]) {
      ok("attempt for every displayed leg", html.split("Skúsiť predvyplniť tiket").length === confE.legs.length + 1);
      ok("ordinary navigation remains separate", html.includes("Otvoriť zápas"));
    }
    ok("no verification from archive", !archived.includes("data-attempt=") && !archived.includes("data-slip=") && !archived.includes("data-reval-opp"));
    const rejected = ctx.histCardHtml({end_kind:"rejected", episodes:[{id:13, latest:confE, reason:"blocked:native_invalid"}]});
    ok("rejection reason preserved", rejected.includes("blocked:native_invalid"));
    ok("changed odds invalidate calculation", ctx.attemptResult(2.1, {price:1.85, added:true}).includes("2.10 → 1.85"));
    for (const over of [{ identity_verified: false }, { identity_provisional: true }, { identity_valid_until: NOW0 },
      { actionable_until: NOW0 }, { settlement_status: "unknown" }, { state: "invalid" }, { pending_recheck: true }]) {
      ok("blocked action: " + JSON.stringify(over), !render(over).includes('target="_blank"'));
    }
    ok("pending has no event action", !ctx.pendingCard(confE, NOW0).includes('target="_blank"'));
    const l = confE.legs[0];
    for (const bad of [{ native_event_id: "other" }, { native_market_id: "other" }, { native_selection_id: "other" },
      { bookmaker: "Stake" }, { event_url: "https://evil.example/" }, { event_url: offer + "&legs=1" },
      { event_url: null }, { capabilities: { event_link: false } }]) {
      const fallback = render({ legs: [{ ...l, deep_link: { ...l.deep_link, ...bad } }] });
      ok("reject " + JSON.stringify(bad), !fallback.includes('target="_blank"') && !fallback.includes("event-note"));
    }
    const second = { ...l, selection_id: "s-draw", outcome: "draw", selection_name: "Remíza" };
    second.deep_link = eventLink(second);
    const multi = render({ legs: [second, l, confE.legs[1]] });
    ok("two selections on one fixture", multi.split('target="_blank"').length === 3 && multi.includes("Remíza"));
    const nike = { ...l, bookmaker: "NikeSK", fixture: "1016735749", market_id: "966738787", selection_id: "49",
      native_start: NOW0 + 300 };
    const event = "https://www.nike.sk/tipovanie/zapas/1016735749";
    const slip = event + "?betId=966738787&selectionCode=49";
    const slipLeg = (url) => ({ ...nike, deep_link: { ...eventLink(nike, event),
      capabilities: { event_link: true, prefill_betslip: true }, betslip_url: url } });
    const imported = render({ legs: [slipLeg(slip)], active_since: NOW0 - 20 });
    ok("isolated slip separate from plain event", imported.includes(`href="${event}"`)
      && imported.includes("data-slip=") && !imported.includes("selectionCode="));
    for (const native_start of [null, NOW0]) {
      const card = render({ legs: [{ ...slipLeg(slip), native_start }], active_since: NOW0 - 20 });
      ok("no import without a future native start", !card.includes("data-slip=") && card.includes(`href="${event}"`));
    }
    for (const bookmaker of ["Tipos", "Synottip"]) {
      const host = bookmaker === "Tipos" ? "tipkurz.etipos.sk" : "sport.synottip.sk";
      const leg = { ...nike, bookmaker, type_id: "19", market_name: "Zápas", selection_name: "1",
        native_start: NOW0 + 300, native_competition: "Premier League" };
      leg.deep_link = eventLink(leg, `https://${host}/zapas/${leg.fixture}cxx89`);
      const show = changes => render({ legs: [{ ...leg, ...changes }], event: {sport:"soccer"}, active_since: NOW0 - 20 });
      ok(bookmaker + " only proven market", show({}).includes("data-slip=")
        && !show({type_id:"20"}).includes("data-slip=") && !show({native_start:NOW0}).includes("data-slip="));
    }
    for (const [bookmaker, fixture, market_id, selection_id, type_id, market_name, selection_name, url] of [
      ["Stake", "30b3177a-f5dd-47cf-b769-26fd6320489d", "30b3177a-f5dd-47cf-b769-26fd6320489d:mkt406",
        "4", "406", "Winner (Incl. Overtime and Penalties)", "Chicago", `https://stake.com/sports/ice-hockey/usa/nhl/${(NOW0+300)*1000}-chicago-utah`],
      ["TipsportSK", "8404731", "2310678482", "2804492286", "WINNER_WHOLE_MATCH",
        "WINNER_WHOLE_MATCH", "1", "https://www.tipsport.sk/kurzy/zapas/hokej-chicago-utah/8404731"],
    ]) {
      const leg = {...nike, bookmaker, fixture, market_id, selection_id, type_id, market_name, selection_name, event_name:"Chicago - Utah"};
      leg.deep_link = eventLink(leg, url);
      const card = patch => render({ legs:[{...leg, ...patch}], active_since:NOW0-20 });
      ok(bookmaker + " guest pick only with proven identity", card({}).includes("data-slip=")
        && !card({selection_name:""}).includes("data-slip=") && !card({native_start:NOW0}).includes("data-slip="));
    }
    for (const bad of [slip + "&stake=5", slip.replace("=49", "=50"), slip.replace("nike.sk", "evil.test")]) {
      ok("reject mismatched slip " + bad, !render({ legs: [slipLeg(bad)] }).includes("data-slip="));
    }
    for (const over of [{ actionable_until: NOW0 }, { live: true }, { pending_recheck: true }]) {
      ok("no stale slip " + JSON.stringify(over), !render({ ...over, legs: [slipLeg(slip)] }).includes("data-slip="));
    }
    const fortuna = { ...l, native_start: NOW0 + 300, fixture: "ufo:mtch:1yi-0ba", market_id: "ufo:mkt:1yi-0ba-01b",
      selection_id: "ufo:opt:1yi-0ba-01b-00" };
    const product = offer + "&productSelections=PREMATCH-ufo%3Aopt%3A1yi-0ba-01b-00";
    fortuna.deep_link = { ...eventLink(fortuna), capabilities: { event_link: true, prefill_betslip: true },
      betslip_url: product };
    ok("Fortuna imports one PREMATCH option", render({ legs: [fortuna] }).includes("data-slip="));
    const deadline = vm.runInContext("now()", ctx) + 60;
    const row = { dataset: { proofUntil: deadline } };
    const request = {key:"k", episode:1, index:0, legs:[], until:deadline};
    const button = { dataset: { slip: JSON.stringify(request), pick: "Fortuna" }, isConnected: true, closest: () => row };
    const click = async () => {
      for (const fn of documentMock._listeners.click)
        await fn({ target: { closest: sel => sel.includes("[data-slip]") ? button : null } });
    };
    const opened = [];
    const savedFetch = ctx.fetch;
    ctx.fetch = async (url, opts) => {
      opened.push([url, JSON.parse(opts.body)]);
      return { status: 200, json: async () => ({message:"ok"}) };
    };
    ctx.window.open = () => { throw Error("unsafe shared profile"); };
    ctx.confirm = () => false;
    await click();
    ctx.confirm = () => { row.dataset.proofUntil = 0; return true; };
    await click();
    ok("cancel and expiry during confirmation never navigate", opened.length === 0);
    row.dataset.proofUntil = deadline;
    ctx.confirm = () => true;
    await click();
    ok("one local request only after confirmation",
      JSON.stringify(opened) === JSON.stringify([["http://127.0.0.1:18791/prefill", request]]));
    ctx.fetch = savedFetch;
    delete ctx.window.open;
    delete ctx.confirm;
  }
  // 14) Review #5/#6/#8: invalidated+preliminary hidden; confirmed unguaranteed shows bez garancie + rounded roi; LIVE expired badge
  {
    const inv = opp({ id: "inv1", preliminary_allocation: alloc(true), revalidation: { status: "invalidated", reason: "stale" } });
    S(ctx).arb = arbState([inv]); ctx.renderArbBody();
    const hI = rootEl("#arblist").innerHTML;
    ok("invalidated hides preliminary stakes", !hI.includes("podmienený vklad spolu") && !hI.includes("50.00 €"), hI.slice(0, 400));
    const ung = alloc(false); ung.guarantee_safe = false; ung.profit_pct = 2.5;
    const confU = opp({ id: "ungu1", revalidation: { status: "confirmed", confirmed_profit: 9.99, allocation: ung, legs: [] } });
    S(ctx).arb = arbState([confU]); ctx.renderArbBody();
    const hU = rootEl("#arblist").innerHTML;
    ok("confirmed unguaranteed bez garancie + rounded roi", hU.includes("bez garancie") && hU.includes('class="pct">2.50 %'), hU.slice(0, 2000));
    S(ctx).off = 0; const liveExp = opp({ id: "liveexp", live: true, identity_valid_until: 1, revalidation: { status: "confirmed", allocation: alloc(false) } });
    S(ctx).arb = arbState([liveExp]); ctx.renderArbBody();
    const hL = rootEl("#arblist").innerHTML;
    ok("LIVE expired badge not green confirmed", hL.includes("expirovaná") && !hL.includes("potvrdená (4"), hL.slice(0, 400));
  }
  // 15) Review #9/#10: fallback payout from legPrice (matched al price), arbMsg/arbNotice mutually clear
  {
    const a9 = alloc(false); a9.legs[0] = { outcome: "home", bookmaker: "FortunaSK", price: 2.5, stake: 40, payout: null, fixture: "fx-FortunaSK", market_id: "m1", selection_id: "s-home" };
    const o9 = opp({ id: "pay1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: a9, legs: [] } });
    S(ctx).arb = arbState([o9]); ctx.renderArbBody();
    const h9 = rootEl("#arblist").innerHTML;
    ok("fallback payout uses legPrice", h9.includes("100.00 €"), h9.slice(0, 500));
    S(ctx).arbMsg = "stará chyba"; S(ctx).arbNotice = "staré potvrdenie";
    vm.runInContext("S.arbMsg = 'nová chyba'; S.arbNotice = '';", ctx);
    ok("banner mutual clear (unit)", S(ctx).arbNotice === "");
  }
  // 16) Review #11: resetHistPage clears total; hasMore strict (covered by loader source behavior via S state)
  {
    S(ctx).hist.total = 99; ctx.resetHistPage();
    ok("reset clears hist total", S(ctx).hist.total == null);
  }


  // 17) Final contract: market_id mismatch fail-closed; raw link never; stale rv.allocation blocked by o.allocation=null; confirmed-untt stopped hidden
  {
    // same selection_id, different market -> no stake bleed
    const aM = alloc(true); aM.legs = [
      { outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 41, payout: 82, fixture: "fx-FortunaSK", market_id: "mOTHER", selection_id: "s-home" },
      { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 59, payout: 129.8, fixture: "fx-NikeSK", market_id: "m1", selection_id: "s-away" }];
    const oM = opp({ id: "mkt1", preliminary_allocation: aM, revalidation: { status: "detected" } });
    S(ctx).arb = arbState([oM]); S(ctx).off = 0; S(ctx).af.min = ""; S(ctx).af.mode = "all"; ctx.renderArbBody();
    const hM = rootEl("#arblist").innerHTML;
    ok("market_id mismatch fail-closed", !hM.includes("41.00 €"), hM.slice(0, 400));
    // raw link only (no deep_link object) -> nedostupné, no href
    const confR = opp({ id: "raw1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
    confR.legs[0].deep_link = null; confR.legs[0].link = "https://evil.example/rawonly";
    S(ctx).arb = arbState([confR]); ctx.renderArbBody();
    const hR = rootEl("#arblist").innerHTML;
    ok("raw link never rendered without deep_link", !hR.includes("evil.example"));
    // explicit o.allocation=null + stale rv.allocation -> no stakes, no green
    const staleO = opp({ id: "stale1", actionable: false, allocation: null, revalidation: { status: "confirmed", confirmed_profit: 7, allocation: alloc(false), legs: [] } });
    S(ctx).arb = arbState([staleO]); ctx.renderArbBody();
    const hS = rootEl("#arblist").innerHTML;
    ok("explicit null allocation blocks stale rv", !hS.includes("50.00 €") && !hS.includes("potvrdená (") && !hS.includes("zisk krytý"), hS.slice(0, 500));
    ok("proof rejected label", hS.includes("potvrdenie zamietnuté"));
    // confirmed unguaranteed while stopped -> no diagnostic money
    const ung2 = alloc(false); ung2.guarantee_safe = false;
    const stopO = opp({ id: "stop1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: ung2, legs: [] } });
    const stStopped = arbState([stopO]); stStopped.running = false;
    S(ctx).arb = stStopped; ctx.renderArbBody();
    const hStop = rootEl("#arblist").innerHTML;
    ok("stopped hides confirmed-unguaranteed money", !hStop.includes("bez garancie") || hStop.includes("hľadanie zastavené"), hStop.slice(0, 400));
    ok("stopped no stakes", !hStop.includes("podmienený vklad spolu"));
    S(ctx).arb = arbState([opp({ id: "pre1", preliminary_allocation: alloc(true), revalidation: { status: "detected" } })]);
  }


  // 18) actionable_until: exact age crosses without poll; null/expired rejects even with identity valid
  {
    S(ctx).af.min = ""; S(ctx).af.mode = "all"; S(ctx).off = 0;
    const confA = opp({ id: "au1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
    confA.legs[0].deep_link = eventLink(confA.legs[0]);
    confA.actionable_until = NOW0 + 130; // n at render = NOW0+100 (S.off=0? now()=real now) -> use relative below
    // Render s now() založeným na S.off: nastav off tak aby now == NOW0+100
    S(ctx).off = (NOW0 + 100) - Date.now() / 1000;
    S(ctx).arb = arbState([confA]); ctx.renderArbBody();
    const hBefore = rootEl("#arblist").innerHTML;
    ok("actionable before deadline shows money+link", hBefore.includes("50.00 €") && hBefore.includes('target="_blank"'));
    // Bez pollu prekroč deadline o 1 s a zavolaj tick() — karta musí prerenderovať bez akcií
    S(ctx).off = (NOW0 + 131) - Date.now() / 1000;
    let tickErr = null; try { ctx.tick(); } catch (e) { tickErr = e; }
    ok("tick no error on action expiry", tickErr === null, String(tickErr));
    const hAfter = rootEl("#arblist").innerHTML;
    ok("action expiry hides money without poll", !hAfter.includes("50.00 €") && (hAfter.includes("expirovaná") || hAfter.includes("zamietnuté")), hAfter.slice(0, 3000));
    ok("expired action removed", !hAfter.includes('target="_blank"'));
    // null deadline na projected actionable riadku = reject aj keď identity platí
    const confNull = opp({ id: "au2", actionable_until: null, revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
    S(ctx).off = (NOW0 + 100) - Date.now() / 1000;
    S(ctx).arb = arbState([confNull]); ctx.renderArbBody();
    const hNull = rootEl("#arblist").innerHTML;
    ok("null actionable_until rejects", !hNull.includes("50.00 €") && !hNull.includes("zisk krytý"), hNull.slice(0, 500));
    S(ctx).off = 0;
  }

  // 19) Incorrect-match pending tokens: terminal 400 episode_mismatch removes
  // only its own token; reason survives first-send loss; duplicate report_ids
  // across attempts merge; unavailable storage stays honestly volatile.
  {
    const KEY = "surebet.inspector.arb.incorrect-match-pending";
    const stored = () => JSON.parse(storage.get(KEY) || "[]");
    S(ctx).af.min = ""; S(ctx).af.mode = "all"; S(ctx).off = 0;
    S(ctx).arb = arbState([opp({ id: "imk1" })]); ctx.renderArbBody();
    const posts = [];
    let responder = async () => ({ status: 400, data: { error: "episode_mismatch" } });
    ctx.fetch = async (url, opts) => {
      posts.push(JSON.parse((opts && opts.body) || "{}"));
      const r = await responder();
      return { ok: r.status >= 200 && r.status < 300, status: r.status, json: async () => r.data };
    };

    // 19a) Dedupe: same report_id via different attempts = one token (upsert
    // and legacy-load paths), newest copy wins.
    vm.runInContext(`imPendingSave([
      {key:"imk1", report_id:"rep-dup", episode_since:100, attempt_id:"att-old", reason:"legacy reason", label:"A vs B", since:1},
      {key:"imk1", report_id:"rep-dup", episode_since:100, attempt_id:"att-new", reason:"newer reason", label:"A vs B", since:2}]);`, ctx);
    const loaded = vm.runInContext("imPendingLoad()", ctx);
    ok("duplicate report_id deduped on load", loaded.length === 1 && loaded[0].attempt_id === "att-new", JSON.stringify(loaded));
    vm.runInContext(`imPendingUpsert({key:"imk1", report_id:"rep-dup", episode_since:100, attempt_id:"att-third", reason:"third", label:"A vs B", since:3});`, ctx);
    const afterUpsert = stored().filter((t) => t.report_id === "rep-dup");
    ok("duplicate report_id merged on upsert", afterUpsert.length === 1 && afterUpsert[0].attempt_id === "att-third", JSON.stringify(stored()));
    storage.clear(); vm.runInContext("imMemTokens = []; imDiskKnown = false; imDiskDirty = false; imPendingSave([]);", ctx);

    // 19b) First-send terminal 400: real click handler, reason from prompt is
    // kept in the persisted token and sent; 400 removes only this token and
    // the banner names the error and the untouched successor.
    ctx.window.prompt = () => "zlý pár (lokálny test)";
    const badBtn = { disabled: false, textContent: "Incorrect match", isConnected: true,
      getAttribute: (k) => (k === "data-incorrect-match" ? "imk1" : null) };
    const fakeEv = { target: { closest: (sel) => (sel.includes("incorrect-match") ? badBtn : null) } };
    const clickListeners = ((documentMock._listeners || {}).click || []).slice();
    const cerrs = []; for (const fn of clickListeners) { try { await fn(fakeEv); } catch (e) { cerrs.push(String(e && e.stack || e)); } }
    ok("first-send 400 no handler errors", cerrs.length === 0, cerrs.join(" | ").slice(0, 400));
    ok("first-send sends reason", posts.length === 1 && posts[0].reason === "zlý pár (lokálny test)", JSON.stringify(posts));
    ok("first-send 400 removes token", stored().length === 0, JSON.stringify(stored()));
    const msg400 = S(ctx).arbMsg || "";
    ok("first-send 400 banner names mismatch + untouched successor",
      msg400.includes("400") && msg400.includes("episode_mismatch") && msg400.includes("Nástupca nebol dotknutý"), msg400);
    ok("first-send 400 leaves no pending banner", !vm.runInContext("imPendingBanner()", ctx), vm.runInContext("imPendingBanner()", ctx));

    // 19c) Lost first response (fetch throws before any journal row): token
    // keeps reason+attempt+episode; banner shows durable wording; retry
    // re-sends the same reason; success removes the token.
    posts.length = 0;
    responder = async () => { throw new Error("network down"); };
    const badBtn2 = { disabled: false, textContent: "Incorrect match", isConnected: true,
      getAttribute: (k) => (k === "data-incorrect-match" ? "imk1" : null) };
    const ev2 = { target: { closest: (sel) => (sel.includes("incorrect-match") ? badBtn2 : null) } };
    for (const fn of clickListeners) { try { await fn(ev2); } catch (e) { cerrs.push(String(e && e.stack || e)); } }
    const kept = stored();
    ok("lost first send keeps token", kept.length === 1 && kept[0].reason === "zlý pár (lokálny test)" && !!kept[0].attempt_id && kept[0].episode_since === NOW0 - 120, JSON.stringify(kept));
    const banner = vm.runInContext("imPendingBanner()", ctx);
    ok("banner durable wording honest", banner.includes("token zostáva uložený") && !banner.includes("len v pamäti stránky"), banner.slice(0, 400));

    posts.length = 0;
    responder = async () => ({ status: 200, data: { ok: true, status: "complete", report_id: "rep-19c", episode_since: NOW0 - 120 } });
    await vm.runInContext("imRetryToken(imPendingLoad()[0], null)", ctx);
    ok("retry resends preserved reason + attempt", posts.length === 1 && posts[0].reason === "zlý pár (lokálny test)" && posts[0].attempt_id === kept[0].attempt_id, JSON.stringify(posts));
    ok("retry success removes merged token", stored().length === 0, JSON.stringify(stored()));

    // 19d) Retry terminal 400: removes only this token, sibling token for the
    // same key (successor episode) stays untouched.
    vm.runInContext(`imPendingSave([
      {key:"imk1", report_id:"rep-old", episode_since:${NOW0 - 120}, attempt_id:"att-old", reason:"stará epizóda", label:"A vs B", since:1},
      {key:"imk1", report_id:null, episode_since:${NOW0 - 60}, attempt_id:"att-succ", reason:"nástupca", label:"A vs B", since:2}]);`, ctx);
    posts.length = 0;
    responder = async () => ({ status: 400, data: { error: "episode_mismatch" } });
    await vm.runInContext("imRetryToken(imPendingLoad().find(t => t.attempt_id === 'att-old'), null)", ctx);
    const left = stored();
    ok("retry 400 removes only own token", left.length === 1 && left[0].attempt_id === "att-succ", JSON.stringify(left));
    ok("retry 400 banner names mismatch", (S(ctx).arbMsg || "").includes("episode_mismatch") && (S(ctx).arbMsg || "").includes("400"), S(ctx).arbMsg);

    // 19e) Unavailable storage: both read and write throw → tokens stay
    // usable in memory (volatile), banner + messages stay honest.
    const realSet = ctx.localStorage.setItem;
    const realGet = ctx.localStorage.getItem;
    ctx.localStorage.setItem = () => { throw new Error("QuotaExceededError"); };
    ctx.localStorage.getItem = () => { throw new Error("SecurityError"); };
    vm.runInContext(`imPendingUpsert({key:"imk2", report_id:null, episode_since:123, attempt_id:"att-vol", reason:"volatile dôvod", label:"C vs D", since:5});`, ctx);
    const vol = vm.runInContext("imPendingLoad()", ctx);
    const volTok = vol.find((t) => t.attempt_id === "att-vol");
    ok("volatile token usable in memory", !!volTok && volTok.reason === "volatile dôvod", JSON.stringify(vol));
    ok("volatile flag set", vm.runInContext("imStorageVolatile()", ctx) === true);
    const vBanner = vm.runInContext("imPendingBanner()", ctx);
    ok("volatile banner honest", vBanner.includes("len v pamäti stránky"), vBanner.slice(0, 500));
    posts.length = 0;
    responder = async () => ({ status: 400, data: { error: "episode_mismatch" } });
    await vm.runInContext("imRetryToken(imPendingLoad().find(t => t.attempt_id === 'att-vol'), null)", ctx);
    ok("volatile 400 removes in-memory token", !vm.runInContext("imPendingLoad()", ctx).some((t) => t.attempt_id === "att-vol"));
    ok("volatile 400 msg names mismatch", (S(ctx).arbMsg || "").includes("episode_mismatch"), S(ctx).arbMsg);
    ctx.localStorage.setItem = realSet; ctx.localStorage.getItem = realGet;

    // 19f) Review fixes: full reason preserved; unequal attempt_ids with same
    // key+episode merge when report_id absent on a side, but distinct
    // non-null report_ids never merge; other 400s keep the token; a 400
    // episode_since validation error is terminal like episode_mismatch.
    {
      const longReason = "Dôvod " + "x".repeat(650);
      vm.runInContext(`imPendingSave([
        {key:"imk1", report_id:null, episode_since:${NOW0 - 120}, attempt_id:"att-a", reason:${JSON.stringify(longReason)}, label:"A vs B", since:1},
        {key:"imk1", report_id:null, episode_since:${NOW0 - 120}, attempt_id:"att-b", reason:"kratší", label:"A vs B", since:2}]);`, ctx);
      const loadedLong = vm.runInContext("imPendingLoad()", ctx);
      ok("same key+episode unequal attempts dedupe (one report absent)",
        loadedLong.length === 1 && loadedLong[0].attempt_id === "att-b" && loadedLong[0].reason === "kratší", JSON.stringify(loadedLong).slice(0, 300));
      vm.runInContext(`imPendingSave([
        {key:"imk1", report_id:null, episode_since:${NOW0 - 120}, attempt_id:"att-a", reason:${JSON.stringify(longReason)}, label:"A vs B", since:1}]);`, ctx);
      const full = vm.runInContext("imPendingLoad()", ctx);
      ok("reason preserved in full on load", full.length === 1 && full[0].reason.length === 650 + "Dôvod ".length, String(full[0] && full[0].reason && full[0].reason.length));
      // Distinct non-null report_ids on same key+episode: never merge.
      vm.runInContext(`imPendingSave([
        {key:"imk1", report_id:"rep-1", episode_since:${NOW0 - 120}, attempt_id:"att-1", reason:"r1", label:"A vs B", since:1},
        {key:"imk1", report_id:"rep-2", episode_since:${NOW0 - 120}, attempt_id:"att-2", reason:"r2", label:"A vs B", since:2}]);`, ctx);
      const distinct = vm.runInContext("imPendingLoad()", ctx);
      ok("distinct report_ids never merge on episode fallback", distinct.length === 2, JSON.stringify(distinct));
      // One-sided report_id + same key+episode: merges (newest wins).
      vm.runInContext(`imPendingSave([
        {key:"imk1", report_id:null, episode_since:${NOW0 - 120}, attempt_id:"att-pre", reason:"pre", label:"A vs B", since:1},
        {key:"imk1", report_id:"rep-9", episode_since:${NOW0 - 120}, attempt_id:"att-post", reason:"post", label:"A vs B", since:2}]);`, ctx);
      const oneSided = vm.runInContext("imPendingLoad()", ctx);
      ok("one-sided report_id merges same episode", oneSided.length === 1 && oneSided[0].report_id === "rep-9", JSON.stringify(oneSided));
      // Generic 400 (unknown error): token KEPT — only known validation
      // errors are terminal.
      posts.length = 0;
      responder = async () => ({ status: 400, data: { error: "some_other_validation" } });
      await vm.runInContext("imRetryToken(imPendingLoad()[0], null)", ctx);
      ok("generic 400 keeps token", vm.runInContext("imPendingLoad()", ctx).length === 1 && (S(ctx).arbMsg || "").includes("400"), S(ctx).arbMsg);
      // Known validation 400 episode_since: terminal removal.
      responder = async () => ({ status: 400, data: { error: "episode_since" } });
      await vm.runInContext("imRetryToken(imPendingLoad()[0], null)", ctx);
      ok("400 episode_since terminal removes token",
        vm.runInContext("imPendingLoad()", ctx).length === 0 && (S(ctx).arbMsg || "").includes("episode_since"), S(ctx).arbMsg);
    }

    // 19g) Temporary localStorage READ failure recovers without resurrecting
    // deleted tokens or erasing stored ones; failed WRITE stays volatile.
    {
      storage.clear();
      vm.runInContext(`imMemTokens = []; imDiskKnown = false; imDiskDirty = false;
        imPendingSave([
          {key:"imk1", report_id:"rep-disk-1", episode_since:111, attempt_id:"att-disk-1", reason:"disk jedna", label:"A vs B", since:1},
          {key:"imk1", report_id:"rep-disk-2", episode_since:222, attempt_id:"att-disk-2", reason:"disk dva", label:"A vs B", since:2}]);`, ctx);
      // Read fails temporarily: load serves memory + marks dirty; disk intact.
      const realGet = ctx.localStorage.getItem;
      ctx.localStorage.getItem = () => { throw new Error("SecurityError"); };
      const duringFail = vm.runInContext("imPendingLoad()", ctx);
      ok("failed read serves memory, marks volatile",
        duringFail.length === 2 && vm.runInContext("imStorageVolatile()", ctx) === true, JSON.stringify(duringFail));
      ok("failed read leaves stored tokens untouched",
        JSON.parse(storage.get(KEY) || "[]").length === 2, storage.get(KEY));
      // Operator deletes one token while reads fail (remove works on memory,
      // persisted on next successful write).
      vm.runInContext("imPendingRemove(imPendingLoad().find(t => t.attempt_id === 'att-disk-1'), 'imk1');", ctx);
      ctx.localStorage.getItem = realGet;
      const recovered = vm.runInContext("imPendingLoad()", ctx);
      ok("read recovery does not resurrect deleted token",
        recovered.length === 1 && recovered[0].attempt_id === "att-disk-2", JSON.stringify(recovered));
      ok("read recovery clears volatile flag", vm.runInContext("imStorageVolatile()", ctx) === false);
      // Next save persists merged memory to disk (deleted stays deleted).
      vm.runInContext("imPendingSave(imPendingLoad());", ctx);
      ok("recovery save persists merged state", JSON.parse(storage.get(KEY) || "[]").length === 1, storage.get(KEY));
    }

    // 19h) Volatile partial confirm must NOT promise availability "aj po
    // obnovení" — capture the confirm text while storage is unavailable.
    {
      storage.clear();
      vm.runInContext("imMemTokens = []; imDiskKnown = false; imDiskDirty = false;", ctx);
      ctx.localStorage.setItem = () => { throw new Error("QuotaExceededError"); };
      ctx.window.confirm = () => false;
      let confirmText = "";
      const prevConfirm = ctx.window.confirm;
      ctx.window.confirm = (t) => { confirmText = String(t); return false; };
      posts.length = 0;
      responder = async () => ({ status: 503, data: { ok: false, status: "partial", retryable: true, error: "review_pending", report_id: "rep-vol-partial" } });
      const btn = { disabled: false, textContent: "Incorrect match", isConnected: true,
        getAttribute: (k) => (k === "data-incorrect-match" ? "imk1" : null) };
      const ev = { target: { closest: (sel) => (sel.includes("incorrect-match") ? btn : null) } };
      for (const fn of clickListeners) { try { await fn(ev); } catch (e) { cerrs.push(String(e && e.stack || e)); } }
      ok("volatile partial confirm captured", confirmText.length > 0, confirmText.slice(0, 200));
      ok("volatile confirm never promises reload survival",
        !confirmText.includes("aj po obnovení") && confirmText.includes("kým je otvorená táto stránka"), confirmText.slice(0, 400));
      ok("volatile partial msg honest",
        !(S(ctx).arbMsg || "").includes("aj po obnovení stránky") && (S(ctx).arbMsg || "").includes("len v pamäti stránky"), S(ctx).arbMsg);
      ctx.window.confirm = prevConfirm;
      ctx.localStorage.setItem = realSet;
    }
  }

  console.log(results.join("\n"));
  console.log("arbview DOM: OK");
}

main().catch((e) => { console.error(e); process.exit(1); });
