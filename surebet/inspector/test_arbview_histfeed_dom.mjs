// Deterministické regresie feed vrstvy histórie (HistoryFeed): autoload 20, Load More,
// rev-delta (upsert/remove/continuation), race/filter snapshot, 400-reset, scroll anchor.
// Spúšťa skutočný app.js v isolated VM s vlastnou mini-DOM atrapou; žiadne zdieľané testy.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));
const APP_JS = join(HERE, "static", "app.js");

class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase(); this.children = []; this.parentElement = null;
    this.dataset = {}; this.classList = new Set(); this.attrs = {}; this.listeners = {};
    this._innerHTML = ""; this._text = ""; this.value = ""; this.checked = false;
    this.disabled = false; this.style = {}; this.id = ""; this.open = false; this._rect = null;
  }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v ?? ""); this.children = []; this._parse(); }
  get className() { return [...this.classList].join(" "); }
  set className(v) { this.classList = new Set(String(v).split(/\s+/).filter(Boolean)); }
  _parse() {
    for (const m of this._innerHTML.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
      const el = new El("span");
      el.dataset[m[1].replace(/-(\w)/g, (_, c) => c.toUpperCase())] = m[2];
      el.parentElement = this; this.children.push(el);
    }
    for (const m of this._innerHTML.matchAll(/id="([^"]+)"/g)) {
      const el = new El("div"); el.id = m[1]; el.parentElement = this; this.children.push(el);
    }
  }
  appendChild(c) { c.parentElement = this; this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = [...cs]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener() {}
  setAttribute(k, v) { this.attrs[k] = String(v); if (k.startsWith("data-")) this.dataset[k.slice(5)] = String(v); if (k === "id") this.id = String(v); }
  getAttribute(k) { if (k in this.attrs) return this.attrs[k]; if (k.startsWith("data-")) { const camel = k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase()); return this.dataset[camel] ?? this.dataset[k.slice(5)] ?? null; } return this.dataset[k] ?? null; }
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
  querySelectorAll(sel) {
    const out = []; const walk = (el) => { for (const c of el.children) { if (matches(c, sel)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  contains(other) { let e = other; while (e) { if (e === this) return true; e = e.parentElement; } return false; }
  getBoundingClientRect() { return this._rect || { width: 800, height: 600, top: 0, left: 0, bottom: 600 }; }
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
function rootEl(sel) { if (!roots.has(sel)) { const el = new El("div"); el.id = sel.replace(/^#/, ""); roots.set(sel, el); } return roots.get(sel); }
class HeadEl extends El { insertAdjacentHTML() {} }
const scrollByCalls = [];
const documentMock = {
  querySelector: (sel) => (sel.startsWith("#") ? (roots.get(sel) || rootEl(sel)) : null),
  querySelectorAll: (sel) => { const out = []; for (const r of roots.values()) out.push(...r.querySelectorAll(sel)); return out; },
  addEventListener: (t, fn) => { (documentMock._listeners ||= {})[t] = (documentMock._listeners[t] || []); documentMock._listeners[t].push(fn); },
  activeElement: null, hidden: false, title: "", head: new HeadEl("head"), body: new El("body"), documentElement: new El("html"),
  createElement: (t) => new El(t),
};
{ const c = new El("span"); c.id = "conn"; c.appendChild(new El("span")); roots.set("#conn", c); }
{ const c = new El("div"); c.id = "tabs"; roots.set("#tabs", c); const k = new El("span"); k.id = "clock"; roots.set("#clock", k); const o = new El("div"); o.id = "outage-bar"; roots.set("#outage-bar", o); }
const arbScroller = new El("div");
arbScroller.classList.add("arb"); arbScroller.scrollTop = 500;
arbScroller._rect = { top: 80, bottom: 900, left: 0, width: 800, height: 820 };
const windowMock = {
  location: { hash: "#/arb", href: "http://127.0.0.1:8790/#/arb" },
  addEventListener: () => {}, innerWidth: 1400, scrollY: 0,
  scrollBy: (x, y) => { scrollByCalls.push([x, y]); },
};
const storage = new Map();
const NOW0 = 1_800_000_000;

function grp(k, over = {}) {
  const m = /^g(\d+)$/.exec(k);
  const sk = m ? Number(m[1]) * 100 : 100;
  return {
    group_key: k, key: k, sort_key: sk, state: "invalid", active: false, sport: "soccer", live: false,
    event: { home: "H-" + k, away: "A-" + k, sport: "soccer", league: "Liga" },
    market: "h2h_regtime", label: "Víťaz", profit: 4, best_profit: 6,
    first_seen: NOW0 - 20000, last_seen: NOW0 - 10000, episodes_total: 1, episode_count: 1, transitions_count: 1,
    episodes: [{ id: 7, state: "invalid", since: NOW0 - 20000, ended_at: NOW0 - 10000, profit: 4, best_profit: 6,
      identity_verified: true, publication_verified: false, origin: "live",
      first: { legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.0, stake: 50 }] },
      latest: { legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.1, stake: 50 }] }, transitions: [] }],
    ...over,
  };
}
const resp = (json, status = 200) => ({ ok: status < 300, status, json: async () => json });
const histPage = (rows, extra = {}) => ({ enabled: true, rows, total: rows.length, next_cursor: null, next_before: null, head_cursor: null, rev_cursor: "REV1", removed: [], ...extra });
const arbState = () => ({ now: NOW0 + 100, running: false, runs: 0, started_at: null, last_run: null, stopped_at: null, error: null,
  params: { min_profit: 1, stake: 100 }, config: { min_profit: 1, live_min_profit: 2, stake: 100 },
  eligibility: { ok: false, families: {}, excluded: [], reason: "test" }, counts: { prematch: 0, live: 0, events: {} }, opportunities: [] });
function deferred() { let resolve, reject; const p = new Promise((res, rej) => { resolve = res; reject = rej; }); return { p, resolve, reject }; }

async function boot(handler) {
  for (const k of [...roots.keys()]) if (!["#conn", "#tabs", "#clock", "#outage-bar"].includes(k)) roots.delete(k);
  scrollByCalls.length = 0;
  const calls = [];
  const fetchImpl = async (url) => { const u = String(url); calls.push(u); return handler(u); };
  const src = await readFile(APP_JS, "utf8");
  const ctx = {
    console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
    Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, Promise, URLSearchParams, URL,
    encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isFinite, isNaN,
    document: documentMock, window: windowMock, location: windowMock.location, navigator: {},
    localStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)) },
    fetch: fetchImpl, EventSource: class {}, WebSocket: class {}, requestAnimationFrame: (fn) => fn && fn(),
  };
  ctx.globalThis = ctx; ctx.self = ctx;
  documentMock.activeElement = null; documentMock.hidden = false;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: "app.js" });
  return { ctx, calls, S: () => vm.runInContext("S", ctx) };
}
const tick = () => new Promise((r) => setTimeout(r, 10));
const keys = (S) => S.hist.groups.map((g) => g.group_key || g.key);

async function main() {
  const results = [];
  const ok = (name, cond, detail = "") => { results.push(`${cond ? "PASS" : "FAIL"} ${name}${cond ? "" : " — " + detail}`); assert.ok(cond, name + " " + detail); };

  // EventSource pri ďalšom odpojení znovu použije pôvodnú URL vrátane epochy.
  {
    const { ctx, S } = await boot(async () => resp({ books: [], entries: [], epoch: "next" }));
    ctx.EventSource = class {
      constructor(url) { this.url = url; }
      addEventListener(name, fn) { this[name] = fn; }
      close() { this.closed = true; }
    };
    ctx.loadTree = ctx.renderFeed = () => {};
    Object.assign(S(), { route: { bk: "BookA" }, feedEpoch: "old", lastQ: 5 });
    ctx.openStream("BookA", 5);
    const old = S().es;
    old.hello({ data: JSON.stringify({ epoch: "next", after: 2, seq: 2 }) });
    const current = S().es;
    ok("SSE reconnect uses new epoch and cursor", old.closed && current.url === "/api/stream?bk=BookA&epoch=next&after=2");
    current.hello({ data: JSON.stringify({ epoch: "next", after: 2, seq: 3 }) });
    ok("SSE clean restart preserves subscription", S().es === current && !current.closed && S().lastQ === 2);
    let received = 0;
    ctx.onEntries = rows => { received += rows.length; };
    const batch = { data: JSON.stringify([{ q: 3, k: "src_error" }]) };
    const feed = S().feed;
    old.entries(batch);
    old.gap({ data: JSON.stringify({ after: 5, oldest: 10 }) });
    old.onerror();
    old.hello({ data: JSON.stringify({ epoch: "stale", after: 9, seq: 9 }) });
    ok("SSE ignores stale entries, gap, error and hello", !received && S().feed === feed && S().lastQ === 2 &&
      S().es === current && rootEl("#conn").classList.has("live"));
    current.gap({ data: JSON.stringify({ after: 2, oldest: 3, reason: "unclean_restart" }) });
    ok("SSE crash gap has no invented range", S().lastQ === 2 && S().feed[0].x.includes("reštarte") && !S().feed[0].x.includes("#"));
    current.entries(batch);
    ok("SSE accepts current entries once", received === 1);
    current.gap({ data: JSON.stringify({ after: 3, oldest: 7 }) });
    ok("SSE known gap still shows range", S().lastQ === 6 && S().feed[0].x.includes("#4 – #6"));
    current.gap({ data: JSON.stringify({ after: 6, oldest: 9, reason: "unclean_restart" }) });
    ok("SSE catch-up across restart shows both warnings", S().lastQ === 8 &&
      S().feed[0].x.includes("#7 – #8") && S().feed[0].x.includes("reštarte"));
    ok("Historical feed marks the restart", ctx.feRow({ q: 2, k: "src_error", t: NOW0, gap_after: true }).includes("reštarte"));
    ctx.closeStream();
  }

  // ---------------------------------------------------------- autoload + Load More
  {
    let histCalls = 0;
    const { ctx, calls, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        histCalls++;
        if (u.includes("rev_cursor=")) return resp({ enabled: true, rows: [], removed: [], total: null, next_cursor: null, rev_cursor: "REV1" });
        if (u.includes("&cursor=")) return resp(histPage([grp("g3"), grp("g2"), grp("g4")], { next_cursor: null, rev_cursor: "REV1" }));
        return resp(histPage([grp("g5"), grp("g4")], { total: 4, next_cursor: "[9,\"g4\"]", rev_cursor: "REV1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    ctx.onRoute(); await tick(); await tick();
    const S1 = S();
    ok("autoload limit=20 compact", calls.some((c) => c.includes("/api/arb/history") && c.includes("limit=20") && c.includes("compact=1")), calls.join(" | "));
    ok("autoload groups+rev", keys(S1).join(",") === "g5,g4" && S1.hist.revCursor === "REV1" && S1.hist.hasMore, JSON.stringify(keys(S1)));
    const before = histCalls;
    ctx.onRoute(); await tick();
    ok("re-entry no refetch", histCalls === before, `${histCalls} vs ${before}`);
    await ctx.loadHistMore(); await tick();
    ok("loadmore appends dedupe", keys(S1).join(",") === "g5,g4,g3,g2", JSON.stringify(keys(S1)));
    ok("loadmore cursor used", calls.some((c) => c.includes("cursor=")), calls.join(" | "));
    ok("loadmore ends hasMore", S1.hist.hasMore === false);
    const n = histCalls; await ctx.loadHistMore(); await tick();
    ok("loadmore exhausted no fetch", histCalls === n);
    // filter params snapshot
    S1.hist.sport = "soccer"; S1.hist.q = "Slovan"; S1.hist.live = "prematch";
    const q = ctx.histQuery("initial", ctx.histSnapshot("initial"));
    ok("query filters+compact", q.includes("sport=soccer") && q.includes("q=Slovan") && q.includes("live=0") && q.includes("compact=1") && q.includes("limit=20"), q);
  }

  // ---------------------------------------------------------- delta: upsert/remove/empty
  {
    const { ctx, calls, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=REV1")) return resp({ enabled: true, rows: [grp("g9"), grp("g5", { profit: 9 })], removed: ["g4"], total: null, next_cursor: null, rev_cursor: "REV2" });
        if (u.includes("rev_cursor=REV2")) return resp({ enabled: true, rows: [], removed: [], total: null, next_cursor: null, rev_cursor: "REV2" });
        return resp(histPage([grp("g5"), grp("g4")], { total: 2, rev_cursor: "REV1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    ok("delta setup (auto-poll may already apply)", keys(S1).join(",") === "g5,g4" || keys(S1).join(",") === "g9,g5", JSON.stringify(keys(S1)));
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta();
    ok("delta prepend+replace+remove", keys(S1).join(",") === "g9,g5" && S1.hist.groups[1].profit === 9, JSON.stringify(keys(S1)));
    ok("delta rev advanced total hidden", S1.hist.revCursor === "REV2" && S1.hist.total === null, `${S1.hist.revCursor}/${S1.hist.total}`);
    ok("delta sent rev_cursor", calls.some((c) => c.includes("rev_cursor=REV1")), calls.join(" | "));
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta(); // empty poll echoes REV2
    ok("empty delta stable", keys(S1).join(",") === "g9,g5" && S1.hist.revCursor === "REV2");
  }

  // ---------------------------------------------------------- burst continuation (no page-1 reload)
  {
    const { ctx, calls, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=REV1")) return resp({ enabled: true, rows: [grp("g8")], removed: [], total: null, next_cursor: null, rev_cursor: "REV2", truncated: true });
        if (u.includes("rev_cursor=REV2")) return resp({ enabled: true, rows: [grp("g7")], removed: [], total: null, next_cursor: null, rev_cursor: "REV3" });
        if (u.includes("rev_cursor=REV3")) return resp({ enabled: true, rows: [], removed: [], total: null, next_cursor: null, rev_cursor: "REV3" });
        if (u.includes("&cursor=")) return resp(histPage([grp("g0")], { rev_cursor: "REV1" }));
        return resp(histPage([grp("g6"), grp("g1")], { total: 4, next_cursor: "[1,\"g1\"]", rev_cursor: "REV1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    await ctx.loadHistMore(); await tick();
    ok("burst setup tail loaded", ["g6,g1,g0", "g8,g7,g6,g1,g0"].includes(keys(S1).join(",")), JSON.stringify(keys(S1)));
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta();
    ok("burst drained both batches", keys(S1).join(",") === "g8,g7,g6,g1,g0", JSON.stringify(keys(S1)));
    ok("burst rev tail", S1.hist.revCursor === "REV3");
    ok("burst kept older tail", keys(S1).includes("g0"));
  }

  // ---------------------------------------------------------- race: slow stale initial loses
  {
    const slow = deferred();
    let histN = 0;
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        histN++;
        if (histN === 1) { await slow.p; return resp(histPage([grp("stale")], { rev_cursor: "REV1" })); }
        return resp(histPage([grp("fresh")], { rev_cursor: "REV5" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    const pOld = ctx.loadHist(true);
    await tick();
    const pNew = ctx.loadHist(true);
    await pNew;
    ok("race fresh wins first", keys(S1).join(",") === "fresh", JSON.stringify(keys(S1)));
    slow.resolve(); await pOld; await tick();
    ok("race stale ignored", keys(S1).join(",") === "fresh" && S1.hist.revCursor === "REV5", JSON.stringify(keys(S1)));
  }

  // ---------------------------------------------------------- 400 rev_cursor -> reset to page 1
  {
    let revCalls = 0;
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=")) { revCalls++; return resp({ error: "rev_cursor" }, 400); }
        return resp(histPage([grp("g1")], { rev_cursor: "REV9" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    ok("400 setup", keys(S1).join(",") === "g1" && S1.hist.revCursor === "REV9");
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta(); await tick(); await tick();
    ok("400 delta resets to initial", revCalls >= 1 && keys(S1).join(",") === "g1" && S1.hist.revCursor === "REV9",
      `revCalls=${revCalls} keys=${JSON.stringify(keys(S1))} rev=${S1.hist.revCursor}`);
  }
  // ---------------------------------------------------------- reset:true (clear gen bump) + older-page watermark guard
  {
    const { ctx, calls, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=GEN1")) return resp({ enabled: true, rows: [], removed: [], reset: true, total: null, next_cursor: null, rev_cursor: "GEN2" });
        if (u.includes("&cursor=")) return resp(histPage([grp("g0")], { rev_cursor: "GEN1", next_cursor: null }));
        return resp(histPage([grp("g2"), grp("g1")], { total: 3, next_cursor: "[1,\"g1\"]", rev_cursor: "GEN1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    // auto-poll may already have consumed the reset; either way initial reload must land clean
    ok("reset setup", keys(S1).join(",") === "g2,g1" || keys(S1).length === 0, JSON.stringify(keys(S1)));
    S1.hist.lastDeltaAt = 0; S1.hist.revCursor = "GEN1"; S1.hist.groups = [grp("g2"), grp("g1")]; S1.hist.loaded = true;
    await ctx.pollHistDelta(); await tick(); await tick();
    ok("reset reloads initial (state dropped)", keys(S1).join(",") === "g2,g1", JSON.stringify(keys(S1)));
    // older page must not regress watermark
    S1.hist.lastDeltaAt = Date.now();
    await ctx.loadHistMore(); await tick();
    ok("older page keeps watermark", S1.hist.revCursor === "GEN1" && keys(S1).join(",") === "g2,g1,g0",
      `rev=${S1.hist.revCursor} keys=${JSON.stringify(keys(S1))}`);
  }
  // ---------------------------------------------------------- tail boundary: old group from below cursor
  {
    // Loaded interval: g50,g40 (tail cursor [4000,"g40"]). Delta prináša:
    //  - g60 (nová skupina nad hranicou) → vložiť aj bez Load More
    //  - g10 (stará skupina spod hranice, vstúpila do filtra) → NEvkladať
    //  - g40 update → nahradiť na mieste (update existujúcej)
    // Potom sa tail odstráni cez removed; hranica ostáva z tailCursor, nie z riadkov.
    // Load More potom prinesie g10 presne raz, v sort poradí, bez duplikátov.
    const { ctx, calls, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=R1")) return resp({ enabled: true, rows: [grp("g60"), grp("g10"), grp("g40", { profit: 42 })], removed: [], total: null, next_cursor: null, rev_cursor: "R2" });
        if (u.includes("rev_cursor=R2")) return resp({ enabled: true, rows: [], removed: ["g40"], total: null, next_cursor: null, rev_cursor: "R3" });
        if (u.includes("&cursor=")) return resp(histPage([grp("g10"), grp("g5")], { next_cursor: null, rev_cursor: "R1" }));
        return resp(histPage([grp("g50"), grp("g40")], { total: 6, next_cursor: "[4000,\"g40\"]", rev_cursor: "R1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    S1.hist.groups = [grp("g50"), grp("g40")]; S1.hist.loaded = true; S1.hist.hasMore = true;
    S1.hist.nextCursor = "[4000,\"g40\"]"; S1.hist.tailCursor = "[4000,\"g40\"]"; S1.hist.revCursor = "R1";
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta();
    ok("boundary inserts above only", keys(S1).join(",") === "g60,g50,g40", JSON.stringify(keys(S1)));
    ok("boundary updates loaded in place", S1.hist.groups.find((g) => g.group_key === "g40").profit === 42);
    ok("boundary no growth below", !keys(S1).includes("g10") && S1.hist.groups.length === 3);
    S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta(); // R2 -> removed g40
    ok("removed tail row drops row", !keys(S1).includes("g40"), JSON.stringify(keys(S1)));
    ok("boundary survives removed tail", S1.hist.tailCursor === "[4000,\"g40\"]");
    S1.hist.lastDeltaAt = 0;
    S1.hist.revCursor = "R2";
    ctx.histUpsertDelta([grp("g55"), grp("g10", { profit: 43 })], []);
    ok("after tail removed: above inserts, below excluded", keys(S1).join(",") === "g60,g55,g50", JSON.stringify(keys(S1)));
    await ctx.loadHistMore(); await tick();
    ok("loadmore brings below-boundary once sorted", keys(S1).join(",") === "g60,g55,g50,g10,g5", JSON.stringify(keys(S1)));
    ok("no duplicates after append", new Set(keys(S1)).size === keys(S1).length);
    ctx.histUpsertDelta([grp("g10", { profit: 44 })], []);
    ok("loaded old group updates in place", keys(S1).join(",") === "g60,g55,g50,g10,g5" && S1.hist.groups.find((g) => g.group_key === "g10").profit === 44, JSON.stringify(keys(S1)));
    S1.hist.groups = [grp("g50")]; S1.hist.hasMore = true; S1.hist.tailCursor = "[4000,\"g40\"]"; S1.hist.nextCursor = "[4000,\"g40\"]";
    ctx.histUpsertDelta([grp("g20", { profit: 50 })], []);
    ok("ordinary update below boundary no growth", keys(S1).join(",") === "g50", JSON.stringify(keys(S1)));
  }

  // ---------------------------------------------------------- scroll anchor restore
  {
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) return resp(histPage([grp("g5"), grp("g4")], { rev_cursor: "REV1" }));
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    const hb = rootEl("#histbody");
    hb.parentElement = arbScroller; arbScroller.children = [hb]; arbScroller.scrollTop = 500;
    const cards1 = hb.querySelectorAll("[data-group-key]");
    ok("anchor cards parsed", cards1.length >= 2, String(cards1.length));
    if (cards1.length >= 2) { cards1[0]._rect = { top: -700, bottom: -100, left: 0, width: 800, height: 600 }; cards1[1]._rect = { top: -40, bottom: 560, left: 0, width: 800, height: 600 }; }
    const anchor = ctx.histScrollAnchor();
    ok("anchor picks visible card", Array.isArray(anchor) && anchor[0] && anchor[0].key === "g4" && anchor[0].top === -40, JSON.stringify(anchor));
    ctx.renderArbHistory();
    const cards2 = hb.querySelectorAll("[data-group-key]");
    const target = cards2.find((c) => c.getAttribute("data-group-key") === "g4");
    if (target) target._rect = { top: 30, bottom: 630, left: 0, width: 800, height: 600 };
    arbScroller.scrollTop = 500;
    ctx.histRestoreScroll(anchor);
    ok("anchor restores arb scroller", arbScroller.scrollTop === 570, `scrollTop=${arbScroller.scrollTop}`);
  }
  // ---------------------------------------------------------- review 1: tab exit clears loading flags
  {
    const slow = deferred();
    let n = 0;
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) { n++; if (n === 1) { await slow.p; } return resp(histPage([grp("g1")], { rev_cursor: "R1" })); }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    const p = ctx.loadHist(true);
    await tick();
    ok("tab-exit loading set", S1.hist.loading === true);
    S1.route.view = "books";
    slow.resolve(); await p; await tick();
    ok("tab-exit clears loading", S1.hist.loading === false && S1.hist.loadingMore === false, `loading=${S1.hist.loading} more=${S1.hist.loadingMore}`);
    S1.route.view = "arb";
    await ctx.loadHist(true); await tick();
    ok("tab-exit re-entry loads", keys(S1).join(",") === "g1", JSON.stringify(keys(S1)));
  }

  // ---------------------------------------------------------- review 2: stale poll 400 must not reset new filter
  {
    const slow = deferred();
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=R1")) { await slow.p; return resp({ error: "rev_cursor" }, 400); }
        if (u.includes("q=new")) return resp(histPage([grp("n1")], { rev_cursor: "R9" }));
        return resp(histPage([grp("o1")], { rev_cursor: "R1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    S1.hist.lastDeltaAt = 0;
    const pp = ctx.pollHistDelta();
    await tick();
    S1.hist.q = "new";
    ctx.resetHistPage(); S1.hist.q = "new";
    const lp = ctx.loadHist(true);
    await lp; await tick();
    const afterNew = keys(S1).join(",");
    slow.resolve(); await pp; await tick();
    ok("stale poll 400 ignored (new filter intact)", keys(S1).join(",") === afterNew && afterNew === "n1", JSON.stringify(keys(S1)));
  }

  // ---------------------------------------------------------- review 3 (serialized): older fetch je čerstvejší než delta; odstránenie dobehne ďalším pollom
  {
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("&cursor=")) return resp(histPage([grp("g30"), grp("g20")], { next_cursor: null, rev_cursor: "R1" }));
        if (u.includes("rev_cursor=R1")) return resp({ enabled: true, rows: [], removed: ["g30"], total: null, next_cursor: null, rev_cursor: "R2" });
        return resp(histPage([grp("g50"), grp("g40")], { total: 4, next_cursor: "[4000,\"g40\"]", rev_cursor: "R1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    await ctx.loadHistMore(); await tick();
    ok("serialized older appends", keys(S1).join(",") === "g50,g40,g30,g20", JSON.stringify(keys(S1)));
    S1.hist.revCursor = "R1"; S1.hist.lastDeltaAt = 0;
    await ctx.pollHistDelta();
    ok("next poll drops removed (no blacklist needed)", keys(S1).join(",") === "g50,g40,g20", JSON.stringify(keys(S1)));
    const slowDelta = deferred();
    const b2 = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("rev_cursor=R1")) { await slowDelta.p; return resp({ enabled: true, rows: [grp("g99")], removed: [], total: null, next_cursor: null, rev_cursor: "R2" }); }
        if (u.includes("&cursor=")) return resp(histPage([grp("g30")], { next_cursor: null, rev_cursor: "R2" }));
        return resp(histPage([grp("g50"), grp("g40")], { total: 3, next_cursor: "[4000,\"g40\"]", rev_cursor: "R1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S2 = b2.S();
    b2.ctx.onRoute(); await tick(); await tick();
    S2.hist.lastDeltaAt = 0;
    const dp = b2.ctx.pollHistDelta();
    await tick();
    ok("delta in flight during older", S2.hist.deltaInFlight === true);
    await b2.ctx.loadHistMore(); await tick();
    ok("loadHist clears deltaInFlight on cancel", S2.hist.deltaInFlight === false, `inFlight=${S2.hist.deltaInFlight}`);
    slowDelta.resolve(); await dp; await tick();
    S2.hist.lastDeltaAt = 0;
    await b2.ctx.pollHistDelta();
    ok("polls not deadlocked after cancel", S2.hist.deltaInFlight === false && keys(S2).includes("g99"), JSON.stringify(keys(S2)));
  }

  // ---------------------------------------------------------- review 4: older error preserves pages, initial error retryable
  {
    let failOlder = true, failInitial = false;
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) {
        if (u.includes("&cursor=") && failOlder) return resp({ error: "boom" }, 500);
        if (failInitial && !u.includes("cursor=") && !u.includes("rev_cursor=")) return resp({ error: "boom" }, 500);
        if (u.includes("&cursor=")) return resp(histPage([grp("g1")], { next_cursor: null, rev_cursor: "R1" }));
        return resp(histPage([grp("g2")], { total: 2, next_cursor: "[200,\"g2\"]", rev_cursor: "R1" }));
      }
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    await ctx.loadHistMore(); await tick();
    ok("older error keeps pages + moreErr", keys(S1).join(",") === "g2" && !!S1.hist.moreErr && !S1.hist.err, `${JSON.stringify(keys(S1))} err=${S1.hist.err} more=${S1.hist.moreErr}`);
    failOlder = false; failInitial = true;
    ctx.resetHistPage();
    await ctx.loadHist(true); await tick();
    ok("initial error leaves loaded=false (retry on re-entry)", S1.hist.loaded === false && !!S1.hist.err, `loaded=${S1.hist.loaded}`);
  }

  // ---------------------------------------------------------- review 5: anchor null above feed + tiebreak
  {
    const { ctx, S } = await boot(async (u) => {
      if (u.includes("/api/books")) return resp({ now: NOW0 + 100, books: [], ingest: false });
      if (u.includes("/api/arb/history")) return resp(histPage([grp("g5"), grp("g4")], { rev_cursor: "R1" }));
      if (u.includes("/api/arb")) return resp(arbState());
      return resp({});
    });
    const S1 = S();
    ctx.onRoute(); await tick(); await tick();
    const hb = rootEl("#histbody");
    hb.parentElement = arbScroller; arbScroller.children = [hb]; arbScroller.scrollTop = 0;
    const cards = hb.querySelectorAll("[data-group-key]");
    if (cards[0]) cards[0]._rect = { top: 120, bottom: 720, left: 0, width: 800, height: 600 };
    ok("anchor null when above feed (scroller top)", ctx.histScrollAnchor() === null);
    arbScroller.scrollTop = 500;
    ok("anchor picks card when scrolled in", Array.isArray(ctx.histScrollAnchor()));
    S1.hist.groups = [grp("g40")]; S1.hist.hasMore = true; S1.hist.tailCursor = "[4000,\"g40\"]";
    const above = ctx.histAboveBoundary({ group_key: "g39", sort_key: 4000 }, { disc: 4000, key: "g40" });
    const equal = ctx.histAboveBoundary({ group_key: "g40", sort_key: 4000 }, { disc: 4000, key: "g40" });
    const below = ctx.histAboveBoundary({ group_key: "g41", sort_key: 4000 }, { disc: 4000, key: "g40" });
    ok("tiebreak <= exact complement of SQL cursor", above === true && equal === true && below === false, `${above}/${equal}/${below}`);
  }

  for (const r of results) console.log(r);
  console.log(`HISTFEED ${results.every((r) => r.startsWith("PASS")) ? "OK" : "FAILED"} (${results.length} checks)`);
}

main().catch((e) => { console.error(e); process.exit(1); });
