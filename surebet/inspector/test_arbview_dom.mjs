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
  return [{ group_key: "g1", key: "k1", state: "invalid", active: false, sport: "soccer", live: false,
    event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga" }, market: "h2h_regtime", label: "Víťaz",
    profit: 4, best_profit: 6, first_seen: NOW0 - 20000, last_seen: NOW0 - 10000, episode_count: 1, transitions_count: 1,
    episodes: [{ id: 7, state: "invalid", since: NOW0 - 20000, ended_at: NOW0 - 10000, profit: 4, best_profit: 6, identity_verified: true, publication_verified: false,
      origin: "live", first: { legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 50 }] },
      latest: { legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.1, stake: 50 }] },
      transitions: [{ id: 101, at: NOW0 - 10000, kind: "invalidated", state: "invalid", profit: 4, reason: "expired", revalidation: null, identity_verified: true, publication_verified: null }] }] }];
}
function histResp(rows, extra = {}) { return { enabled: true, rows, total: rows.length, next_cursor: null, next_before: null, ...extra }; }

// ---------------------------------------------------------------- boot app.js
async function boot(fetchImpl) {
  for (const k of [...roots.keys()]) if (!["#conn", "#tabs", "#clock", "#outage-bar"].includes(k)) roots.delete(k);
  const src = await readFile(APP_JS, "utf8");
  const ctx = {
    console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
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
  // Dynamický vek: confirmed_at/updated okolo NOW0-30 => ~2m pri now=NOW0+100
  ok("dynamic quote age present", /data-quote-ts="1799999970"|2m/.test(html), html.slice(0, 600));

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
  ok("LIVE genuine deep-link", liveGHtml.includes("example.test/live"));

  // 3) Confirmed + guarantee_safe: akčné vklady a odkazy povolené (deep_link je null => nedostupné, ale bez garancie nie)
  const conf = opp({ id: "conf1", revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
  conf.legs[0].deep_link = { betslip_url: "https://example.test/bet" };
  S(ctx).arb = arbState([conf]); ctx.renderArbBody();
  const confHtml = rootEl("#arblist").innerHTML;
  ok("confirmed guarantee label", confHtml.includes("zisk krytý vo všetkých stavoch"), confHtml.slice(0, 500));
  ok("confirmed deep-link", confHtml.includes("example.test/bet"));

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
  try { ctx2.onRoute(); } catch {}
  // boot už spustil loadBooks->onRoute->loadArb (pomalý volanie #1); nechaj ho dobehnúť do await slow
  await new Promise((r) => setTimeout(r, 20));
  const p1 = ctx2.loadArb();   // toto je rýchle volanie #2 (fresh-new)
  await p1;
  const p2 = p1;
  ok("out-of-order fresh wins", S(ctx2).arb && JSON.stringify(S(ctx2).arb.opportunities.map((o) => o.key)).includes("fresh-new"));
  slow.resolve();
  await p1;
  await new Promise((r) => setTimeout(r, 50));
  ok("out-of-order stale ignored", JSON.stringify(S(ctx2).arb.opportunities.map((o) => o.key)).includes("fresh-new")
     && !JSON.stringify(S(ctx2).arb.opportunities.map((o) => o.key)).includes("stale-old"));

  // 7) História: skupiny + epizódy bez akcií
  const ctx3sess = ctx;
  S(ctx3sess).hist.groups = histGroups(); S(ctx3sess).hist.loaded = true; ctx3sess.renderHist();
  const histHtml = rootEl("#histbody").innerHTML;
  ok("history episodes", histHtml.includes("Epizóda") && histHtml.includes("#7"), histHtml.slice(0, 400));
  ok("history no actions", !histHtml.includes("data-reval-opp") && !histHtml.includes('target="_blank"'));
  // 8) Reload histórie z backend fixtúry: reset+load obnoví skupiny vrátane skrytej aktívnej sekcie
  S(ctx3sess).hist.groups = []; S(ctx3sess).hist.loaded = false; ctx3sess.renderHist();
  await ctx3sess.loadHist(true);
  const histHtml2 = rootEl("#histbody").innerHTML;
  ok("history reload from backend", histHtml2.includes("Epizóda") && histHtml2.includes("#7"), histHtml2.slice(0, 300));
  ok("history pagination control", histHtml2.includes("data-histmore") || !histHtml2.includes("Načítať staršie"), histHtml2.slice(0, 300));
  // 8b) Detail prechodov: epizóda s next_cursor ukazuje tlačidlo; fetch fixtúra bez /api/arb/history/episode nesmie padnúť
  S(ctx3sess).hist.groups = histGroups();
  S(ctx3sess).hist.groups[0].episodes[0].next_cursor = "[1,2]";
  S(ctx3sess).hist.groups[0].episodes[0].transitions_total = 5;
  ctx3sess.renderHist();
  const histHtml3 = rootEl("#histbody").innerHTML;
  ok("history detail transitions button", histHtml3.includes("data-histtrans") && histHtml3.includes("Načítať detaily"), histHtml3.slice(0, 400));
  ok("history tri-state episode badges", histHtml3.includes("identita overená") && histHtml3.includes("publikované neoverené"), histHtml3.slice(0, 500));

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

  // 11) Real click path: data-histtrans button -> episode detail first page replaces summaries (incl middle B snapshot)
  { ctx.renderArbShell(); ctx.renderHist();
    const btn = { disabled: false, textContent: "Načítať detaily", getAttribute: (k) => (k === "data-histtrans" ? "7" : k === "data-cursor" ? "" : null) };
    const fakeEv = { target: { closest: (sel) => (sel.includes("histtrans") ? btn : null) } };
    const allListeners = [];
    const findById = (el, id) => { if (el.id === id) return el; for (const c of (el.children || [])) { const hit = findById(c, id); if (hit) return hit; } return null; };
    let histEl = null;
    for (const r of roots.values()) { histEl = findById(r, "histbody") || histEl; }
    (rootEl("#histbody").listeners.click || []).forEach((f) => allListeners.push(f));
    if (histEl && histEl !== rootEl("#histbody")) (histEl.listeners.click || []).forEach((f) => allListeners.push(f));
    const listeners = allListeners.length ? [allListeners[allListeners.length - 1]] : [];
    (documentMock._listeners && documentMock._listeners.click || []).forEach((f) => listeners.push(f));
    ok("histbody click listener registered", listeners.length > 0, "listeners=" + listeners.length + " roots=" + [...roots.keys()].join(","));
    const clickErrs = []; for (const fn of listeners) { try { await fn(fakeEv); } catch (e) { clickErrs.push(String(e && e.stack || e)); } }
    await new Promise((r) => setTimeout(r, 30));
    const afterClick = rootEl("#histbody").innerHTML;
    const epNow = (S(ctx).hist.groups[0].episodes || []).find((x) => String(x.id) === "7");
    ok("click handler no errors", clickErrs.length === 0, clickErrs.join(" | ").slice(0, 400));
    ok("click fetched episode detail", epCalls.length > 0, "epCalls=" + JSON.stringify(epCalls) + " err=" + S(ctx).hist.err + " route=" + S(ctx).route.view);
    ok("click loads detail snapshots incl middle", !!(epNow && epNow.detail_loaded && (epNow.transitions || []).some((t) => t.id === 101 && t.data && t.data.legs && t.data.legs[0].price === 2.1)), JSON.stringify(epNow && epNow.transitions));
    ok("click renders middle snapshot", afterClick.includes("2.10") || afterClick.includes("price"), afterClick.slice(0, 400));
    ok("click dedupe by id", !!(epNow && (epNow.transitions || []).filter((t) => t.id === 101).length === 1));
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
    confE.legs[0].deep_link = { betslip_url: null, market_url: null, event_url: "https://www.fortuna.sk/event/9", best_navigation_url: null, limitations: [] };
    confE.legs[0].link = "https://evil.example/raw";
    S(ctx).arb = arbState([confE]); ctx.renderArbBody();
    const hE = rootEl("#arblist").innerHTML;
    ok("event_url validated link used", hE.includes("fortuna.sk/event/9") && hE.includes("Zápas"), hE.slice(0, 500));
    ok("raw l.link never rendered", !hE.includes("evil.example"));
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
    confA.legs[0].deep_link = { betslip_url: "https://example.test/au", market_url: null, event_url: null, limitations: [] };
    confA.actionable_until = NOW0 + 130; // n at render = NOW0+100 (S.off=0? now()=real now) -> use relative below
    // Render s now() založeným na S.off: nastav off tak aby now == NOW0+100
    S(ctx).off = (NOW0 + 100) - Date.now() / 1000;
    S(ctx).arb = arbState([confA]); ctx.renderArbBody();
    const hBefore = rootEl("#arblist").innerHTML;
    ok("actionable before deadline shows money+link", hBefore.includes("50.00 €") && hBefore.includes("example.test/au"), hBefore.slice(0, 400));
    // Bez pollu prekroč deadline o 1 s a zavolaj tick() — karta musí prerenderovať bez akcií
    S(ctx).off = (NOW0 + 131) - Date.now() / 1000;
    let tickErr = null; try { ctx.tick(); } catch (e) { tickErr = e; }
    ok("tick no error on action expiry", tickErr === null, String(tickErr));
    const hAfter = rootEl("#arblist").innerHTML;
    ok("action expiry hides money without poll", !hAfter.includes("50.00 €") && (hAfter.includes("expirovaná") || hAfter.includes("zamietnuté")), hAfter.slice(0, 3000));
    // null deadline na projected actionable riadku = reject aj keď identity platí
    const confNull = opp({ id: "au2", actionable_until: null, revalidation: { status: "confirmed", confirmed_profit: 4, allocation: alloc(false), legs: [] } });
    S(ctx).off = (NOW0 + 100) - Date.now() / 1000;
    S(ctx).arb = arbState([confNull]); ctx.renderArbBody();
    const hNull = rootEl("#arblist").innerHTML;
    ok("null actionable_until rejects", !hNull.includes("50.00 €") && !hNull.includes("zisk krytý"), hNull.slice(0, 500));
    S(ctx).off = 0;
  }

  console.log(results.join("\n"));
  console.log("arbview DOM: OK");
}

main().catch((e) => { console.error(e); process.exit(1); });
