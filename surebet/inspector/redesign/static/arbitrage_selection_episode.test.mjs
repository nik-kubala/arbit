// Node UI test výberu epizódy v detaile Arbitráže: vybraný detail drží epizódu príležitosti
// (`key` + `first_seen`), takže nová epizóda tej istej row key po expirovanej medzere nesmie
// ticho prepísať to, čo operátor otvoril — musí ju pomenovať a prechod nechať na klik.
// Pokrýva aj novosť ponuky náhrady (oneskorený časovač, refilter, klik), priamu obnovu bez medzery,
// odstránenie len hlásenej epizódy, fokus vo vklade a filter, ktorý novú ponuku skryje.
// Bez prehliadača, siete a zápisu: mini-DOM a fake hodiny poháňajú REÁLNY mount() z arbitrage.js
// nad REÁLNYMI readCurrent()/readOperatorCurrent() (current_model.js).
// Spustenie: node --test surebet/inspector/redesign/static/arbitrage_selection_episode.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

const T0 = 1_800_000_000;
const POLL_SEC = 5;
const KEY = `ver:["inst-A","h2h",[["Fortuna","fx-1","mkt-1","sel-1"],["Tipsport","fx-2","mkt-2","sel-2"]]]`;
const F1 = T0 - 100;          // epizóda A: nájdená pred začiatkom merania
const F2 = T0 + 40;           // epizóda B: tá istá row key, nový first_seen po medzere
const F2_DIRECT = T0 + 25;    // epizóda B': tá istá row key, nový first_seen bez medzery
const HOME = "Novak A";
const AWAY = "Rival B";
const START = new Date((T0 + 3600) * 1000).toISOString();   // zápas začína hodinu po T0
const PRICES_A = ["2.00", "2.10"];
const PRICES_B = ["2.05", "2.15"];
const OFFSETS = [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60];

// ---------------------------------------------------------------- mini-DOM
class NodeBase {
  constructor(nodeType) { this.nodeType = nodeType; this.childNodes = []; this.parentNode = null; }
  get firstChild() { return this.childNodes[0] || null; }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  appendChild(node) {
    if (!(node instanceof NodeBase)) throw new TypeError("appendChild: not a Node");
    if (node.parentNode) node.parentNode.removeChild(node);
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }
  append(...kids) { for (const k of kids) this.appendChild(typeof k === "string" ? new TextNode(k) : k); }
  removeChild(node) {
    const i = this.childNodes.indexOf(node);
    if (i >= 0) { this.childNodes.splice(i, 1); node.parentNode = null; }
    return node;
  }
  replaceChildren(...kids) { this.childNodes = []; this.append(...kids); }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.childNodes = []; if (v !== "" && v != null) this.appendChild(new TextNode(String(v))); }
  addEventListener(type, fn) { (this._ev ||= new Map()).set(type, [...(this._ev.get(type) || []), fn]); }
  removeEventListener(type, fn) { if (this._ev) this._ev.set(type, (this._ev.get(type) || []).filter((f) => f !== fn)); }
  dispatch(type, ev = {}) { for (const fn of (this._ev?.get(type) || [])) fn({ type, target: this, currentTarget: this, ...ev }); }
}

class TextNode extends NodeBase {
  constructor(text) { super(3); this._text = String(text); }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
}

const parseCompound = (part) => {
  const out = { tag: null, id: null, cls: [], attrs: [] };
  const re = /([.#]?)([A-Za-z0-9_-]+)|\[([^\]]+)\]/g;
  let m;
  while ((m = re.exec(part))) {
    if (m[3] != null) {
      const am = /^([A-Za-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?$/.exec(m[3].trim());
      if (am) out.attrs.push({ name: am[1], value: am[2] ?? am[3] ?? am[4] ?? null });
    } else if (m[1] === ".") out.cls.push(m[2]);
    else if (m[1] === "#") out.id = m[2];
    else out.tag = m[2].toLowerCase();
  }
  return out;
};

class Element extends NodeBase {
  constructor(tag, ns = null) {
    super(1);
    this.localName = String(tag);
    this.namespaceURI = ns;
    this._attrs = new Map();
    this._cl = [];
    this.dataset = {};
    this.style = { setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; } };
    this.scrollTop = 0;
    this.selectionStart = 0;
    this.selectionEnd = 0;
  }
  get tagName() { return this.localName.toUpperCase(); }
  get id() { return this._attrs.get("id") || ""; }
  set id(v) { this.setAttribute("id", v); }
  get className() { return this._cl.join(" "); }
  set className(v) { this._cl = String(v ?? "").split(/\s+/).filter(Boolean); this._attrs.set("class", this.className); }
  get classList() {
    const self = this;
    return {
      add: (...xs) => { for (const x of xs) if (!self._cl.includes(x)) self._cl.push(x); },
      remove: (...xs) => { self._cl = self._cl.filter((c) => !xs.includes(c)); },
      contains: (x) => self._cl.includes(x),
      toggle: (x, force) => {
        const on = force === undefined ? !self._cl.includes(x) : !!force;
        if (on && !self._cl.includes(x)) self._cl.push(x);
        if (!on) self._cl = self._cl.filter((c) => c !== x);
        return on;
      },
      get length() { return self._cl.length; },
    };
  }
  setAttribute(k, v) {
    const s = String(v);
    if (k === "class") { this._cl = s.split(/\s+/).filter(Boolean); this._attrs.set("class", s); return; }
    this._attrs.set(k, s);
  }
  getAttribute(k) { return this._attrs.has(k) ? this._attrs.get(k) : null; }
  hasAttribute(k) { return this._attrs.has(k); }
  removeAttribute(k) { this._attrs.delete(k); if (k === "class") this._cl = []; }
  toggleAttribute(k, force) {
    const on = force === undefined ? !this._attrs.has(k) : !!force;
    if (on) this.setAttribute(k, ""); else this.removeAttribute(k);
    return on;
  }
  get hidden() { return this._attrs.has("hidden"); }
  set hidden(v) { if (v) this.setAttribute("hidden", ""); else this.removeAttribute("hidden"); }
  get disabled() { return this._attrs.has("disabled"); }
  set disabled(v) { if (v) this.setAttribute("disabled", ""); else this.removeAttribute("disabled"); }
  get value() { return this._attrs.get("value") ?? ""; }
  set value(v) { this._attrs.set("value", String(v ?? "")); }
  get title() { return this._attrs.get("title") || ""; }
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
  select() { this.selectionStart = 0; this.selectionEnd = this.value.length; }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  matches(sel) {
    const parts = String(sel).trim().split(/\s+/);
    return this._matchesCompound(parseCompound(parts[parts.length - 1]));
  }
  _matchesCompound(c) {
    if (c.tag && this.tagName.toLowerCase() !== c.tag) return false;
    if (c.id && this.id !== c.id) return false;
    if (!c.cls.every((x) => this._cl.includes(x))) return false;
    return (c.attrs || []).every((a) => this._attrs.has(a.name)
      && (a.value == null || this._attrs.get(a.name) === a.value));
  }
  _descendants(out) {
    for (const k of this.childNodes) if (k.nodeType === 1) { out.push(k); k._descendants(out); }
    return out;
  }
  querySelectorAll(sel) {
    const parts = String(sel).trim().split(/\s+/).map(parseCompound);
    return this._descendants([]).filter((el) => {
      if (!el._matchesCompound(parts[parts.length - 1])) return false;
      let i = parts.length - 2;
      for (let p = el.parentNode; p && i >= 0; p = p.parentNode) {
        if (p.nodeType === 1 && p._matchesCompound(parts[i])) i--;
      }
      return i < 0;
    });
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const createDocument = () => {
  const doc = {
    nodeType: 9, hidden: false, activeElement: null,
    createElement: (tag) => { const e = new Element(tag); e.ownerDocument = doc; return e; },
    createElementNS: (ns, tag) => { const e = new Element(tag, ns); e.ownerDocument = doc; return e; },
    createTextNode: (t) => new TextNode(t),
    getElementById: (id) => doc.body.querySelector(`#${id}`),
    addEventListener: (type, fn) => doc._el.addEventListener(type, fn),
    removeEventListener: (type, fn) => doc._el.removeEventListener(type, fn),
    dispatch: (type, ev = {}) => doc._el.dispatch(type, ev),
    _el: new NodeBase(9),
    replaceChildren: (...k) => doc.body.replaceChildren(...k),
  };
  doc.body = doc.createElement("body");
  return doc;
};

// ---------------------------------------------------------------- fake hodiny
const RealDate = Date;
const realSetImmediate = setImmediate;
// Pôvodné globály sa vracajú v dispose(), aby po testoch ostal proces čistý.
const REAL_GLOBALS = {
  document: globalThis.document, window: globalThis.window, Node: globalThis.Node, Element: globalThis.Element,
  localStorage: globalThis.localStorage, sessionStorage: globalThis.sessionStorage, location: globalThis.location,
  setTimeout: globalThis.setTimeout, setInterval: globalThis.setInterval,
  clearTimeout: globalThis.clearTimeout, clearInterval: globalThis.clearInterval, Date: globalThis.Date,
};

function installEnv(nowSec) {
  const doc = createDocument();
  const storage = () => {
    const m = new Map();
    return {
      getItem: (k) => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => m.set(k, String(v)),
      removeItem: (k) => m.delete(k),
      clear: () => m.clear(),
      get length() { return m.size; },
    };
  };
  const win = {
    _el: new NodeBase(9),
    addEventListener(t, fn) { win._el.addEventListener(t, fn); },
    removeEventListener(t, fn) { win._el.removeEventListener(t, fn); },
    dispatch(t, ev = {}) { win._el.dispatch(t, ev); },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    location: { hash: "" },
    open() { return null; },
  };

  let nowMs = nowSec * 1000;
  const timers = new Map();
  let seq = 0;
  const norm = (ms) => { const n = Number(ms); return Number.isFinite(n) && n > 0 ? n : 0; };

  globalThis.document = doc;
  globalThis.window = win;
  globalThis.Node = NodeBase;
  globalThis.Element = Element;
  globalThis.localStorage = storage();
  globalThis.sessionStorage = storage();
  globalThis.location = win.location;
  globalThis.setTimeout = (fn, ms) => { const id = ++seq; timers.set(id, { at: nowMs + norm(ms), fn, every: null }); return id; };
  globalThis.setInterval = (fn, ms) => { const id = ++seq; timers.set(id, { at: nowMs + norm(ms), fn, every: norm(ms) || 1 }); return id; };
  globalThis.clearTimeout = (id) => { timers.delete(id); };
  globalThis.clearInterval = (id) => { timers.delete(id); };
  globalThis.Date = class extends RealDate {
    constructor(...a) { if (a.length === 0) super(nowMs); else super(...a); }
    static now() { return nowMs; }
  };

  const clock = {
    nowSec: () => nowMs / 1000,
    // Posun hodín bez doručenia časovačov = oneskorený (throttlovaný) timer v prehliadači.
    jump(sec) { nowMs = Math.round(nowMs + sec * 1000); return clock.nowSec(); },
    advance(sec) {
      const target = nowMs + Math.round(sec * 1000);
      for (let guard = 0; guard < 10000; guard++) {
        let due = null;
        for (const [id, t] of timers) if (t.at <= target && (!due || t.at < due.t.at)) due = { id, t };
        if (!due) break;
        nowMs = Math.max(nowMs, due.t.at);
        if (due.t.every) due.t.at = nowMs + due.t.every;
        else timers.delete(due.id);
        due.t.fn();
      }
      nowMs = target;
      return clock.nowSec();
    },
  };
  // Moduly sa importujú raz; mikrotrašky dobehnú pred ďalším krokom hodín.
  const flush = async (n = 10) => { for (let i = 0; i < n; i++) await new Promise((r) => realSetImmediate(r)); };
  const restore = () => { Object.assign(globalThis, REAL_GLOBALS); };
  return { document: doc, window: win, clock, flush, restore };
}

// ---------------------------------------------------------------- reálne moduly (import až po inštalácii DOM)
const loadReal = async () => ({
  core: await import("./core.js"),
  arb: await import("./arbitrage.js"),
});

// ---------------------------------------------------------------- vstupy: dve epizódy tej istej row key
const leg = (bookmaker, source, price, asOf, outcome, fixture, market_id, selection_id) => ({
  bookmaker, source, price, stake: 50, updated: asOf, expires: asOf + 25, outcome,
  fixture, market_id, selection_id, trace: `${source}|${market_id}|${selection_id}`,
  selection_name: outcome === "home" ? "Domáci" : "Hostia", market_name: "Víťaz zápasu",
  native_event: { home: HOME, away: AWAY, competition: "ATP Finals", start_at: T0 + 3600 },
});

// Verejná publikovaná snímka: obal, ktorý readCurrent() prijme (source/as_of/expires_at/count).
const publicEnvelope = (asOf, firstSeen, prices) => ({
  source: "scanner.prematch", as_of: asOf, expires_at: asOf + 30, state: "available", count: 1,
  opportunities: [{
    key: KEY, live: false, klass: "confirmed", settlement: "verified", identity_verified: true,
    profit: firstSeen === F1 ? 4.2 : 5.0, expires_at: asOf + 25, first_seen: firstSeen,
    sport: "tennis", league: "ATP Finals", home: HOME, away: AWAY, start: START,
    market: "h2h", label: "Víťaz zápasu", payout_basis: "market_outcomes",
    legs: [leg("Fortuna", "fortuna", prices[0], asOf, "home", "fx-1", "mkt-1", "sel-1"),
      leg("Tipsport", "tipsport", prices[1], asOf, "away", "fx-2", "mkt-2", "sel-2")],
  }],
});
const unavailableEnvelope = (asOf) => ({
  source: "scanner.prematch", as_of: asOf, expires_at: asOf + 30, state: "unavailable",
});

const operatorRow = (asOf, firstSeen, prices) => ({
  state: "active", lane: "A", key: KEY, first_seen: firstSeen, active_since: firstSeen, profit: firstSeen === F1 ? 4.2 : 5.0,
  market: "h2h", label: "Víťaz zápasu", live: false,
  identity_verified: true, identity_valid_until: asOf + 20,
  actionable: true, actionable_until: asOf + 25, settlement_status: "compatible",
  event: { sport: "tennis", league: "ATP Finals", home: HOME, away: AWAY, start: START },
  legs: [
    { bookmaker: "Fortuna", price: prices[0], outcome: "home", selection_name: "Domáci", fixture: "fx-1", market_id: "mkt-1", selection_id: "sel-1", quote_age_sec: 3 },
    { bookmaker: "Tipsport", price: prices[1], outcome: "away", selection_name: "Hostia", fixture: "fx-2", market_id: "mkt-2", selection_id: "sel-2", quote_age_sec: 4 },
  ],
});

// Sekvencia: A do T0+20 → medzera (zanikla) → B od T0+40 → B zanikla od T0+60.
const feedFor = (operator) => (off) => {
  const asOf = T0 + off;
  const empty = operator ? { now: asOf, running: true, opportunities: [] } : unavailableEnvelope(asOf);
  const withRow = (firstSeen, prices) => (operator
    ? { now: asOf, running: true, opportunities: [operatorRow(asOf, firstSeen, prices)] }
    : publicEnvelope(asOf, firstSeen, prices));
  if (off <= 20) return withRow(F1, [2.0, 2.1]);
  if (off < 40) return empty;
  if (off < 60) return withRow(F2, [2.05, 2.15]);
  return empty;
};

// Priama obnova tej istej row key: nová epizóda hneď v ďalšej snímke, bez medzery.
const feedDirect = (off) => {
  const asOf = T0 + off;
  return off <= 20 ? publicEnvelope(asOf, F1, [2.0, 2.1]) : publicEnvelope(asOf, F2_DIRECT, [2.05, 2.15]);
};

// Mock režim (`/api/app/arb`): riadky idú do UI priamo, bez readCurrent().
const mockRow = (firstSeen, prices) => ({
  key: KEY, first_seen: firstSeen, active_since: firstSeen, profit: firstSeen === F1 ? 4.2 : 5.0,
  actionable: true, identity_verified: true, settlement_status: "compatible", live: false,
  market: "h2h", label: "Víťaz zápasu", payout_basis: "market_outcomes",
  expires_at: T0 + 3600,
  event: { sport: "tennis", league: "ATP Finals", home: HOME, away: AWAY, start: T0 + 3600, live: false },
  legs: [
    { book: "fortuna", bookmaker: "Fortuna", price: prices[0], outcome: "home", selection_name: "Domáci", quote_age_sec: 3,
      market_name: "Víťaz zápasu", native_event: { home: HOME, away: AWAY, competition: "ATP Finals", start_at: T0 + 3600 } },
    { book: "tipsport", bookmaker: "Tipsport", price: prices[1], outcome: "away", selection_name: "Hostia", quote_age_sec: 4,
      market_name: "Víťaz zápasu", native_event: { home: HOME, away: AWAY, competition: "ATP Finals", start_at: T0 + 3600 } },
  ],
});
const feedMock = (off) => {
  const asOf = T0 + off;
  return { now: asOf, opportunities: [off <= 20 ? mockRow(F1, [2.0, 2.1]) : mockRow(F2, [2.05, 2.15])] };
};

// ---------------------------------------------------------------- jeden reálny mount()
async function mountView({ operator = false, mock = false, feed = null, deferPost = false } = {}) {
  const env = installEnv(T0);
  const { core, arb } = await loadReal();
  core.shared.set({ meta: { mode: mock ? "mock" : "production" } });
  const net = { writes: [], opens: 0, paths: [], resolvePost: null };
  const source = feed || (mock ? feedMock : feedFor(operator));
  const dataPath = mock ? "/api/app/arb" : operator ? "/api/arb" : "/api/app/current";
  core.api.get = async (path) => {
    const off = Math.round(env.clock.nowSec() - T0);
    net.paths.push(path);
    if (path === dataPath) {
      if (!mock && !OFFSETS.includes(off)) throw new Error(`feed: neočakávaný offset ${off}`);
      return source(off);
    }
    if (path === "/api/arb/pending") return { pending: [], now: env.clock.nowSec() };
    if (path === "/api/app/balances") return { balances: {} };
    if (path === "/api/app/bets") return { bets: [] };
    throw new Error(`neočakázaná API cesta: ${path}`);
  };
  for (const m of ["post", "put", "del"]) {
    core.api[m] = async (p) => { net.writes.push(`${m.toUpperCase()} ${p}`); throw new Error("offline: zápis zakázaný"); };
  }
  if (deferPost) {
    core.api.post = (p) => { net.writes.push(`POST ${p}`); return new Promise((res) => { net.resolvePost = () => res({}); }); };
  }
  env.window.open = () => { net.opens += 1; return null; };

  const root = env.document.createElement("div");
  env.document.body.append(root);
  const view = arb.mount(root, { shared: core.shared, operator });
  await env.flush();

  const rows = () => (root.querySelector(".arb-current")?.querySelectorAll(".arb-row") || []).map((el) => ({
    key: el.getAttribute("data-key"),
    selected: el.getAttribute("aria-selected") === "true",
    age: el.querySelector(".c-age")?.textContent ?? null,
    odds: el.querySelectorAll(".c-odd").map((o) => o.textContent),
  }));
  const detail = () => {
    const d = root.querySelector(".arb-detail");
    const scroll = d?.querySelector(".det-scroll");
    const banners = (scroll?.children || []).filter((c) => c.classList?.contains("banner"));
    const note = d?.querySelector("[data-episode-switch]") || null;
    const add = d?.querySelector(".add-btn");
    return {
      odds: (d?.querySelectorAll(".leg-odds") || []).map((e) => e.textContent),
      pills: (d?.querySelectorAll(".det-badges .pill") || []).map((e) => e.textContent),
      banners: banners.map((b) => ({ cls: b.className, text: b.textContent })),
      episodeSwitch: note?.getAttribute("data-episode-switch") ?? null,
      noteText: note?.textContent ?? null,
      addDisabled: add ? !!add.disabled : null,
      count: root.querySelector("#arb-count")?.textContent ?? null,
    };
  };
  return {
    rows, detail,
    steps: async (n) => { for (let i = 0; i < n; i++) { env.clock.advance(POLL_SEC); await env.flush(); } },
    // Posun hodín bez doručenia časovačov: oneskorený timer, na ktorý reaguje až prekres.
    jump: async (sec) => { env.clock.jump(sec); await env.flush(); },
    clickRow: (key) => {
      const b = (root.querySelector(".arb-current")?.querySelectorAll(".arb-row") || [])
        .find((el) => el.getAttribute("data-key") === key);
      if (b) b.dispatch("click");
      return !!b;
    },
    clickEpisodeSwitch: () => {
      const b = root.querySelector("[data-episode-switch] .det-episode-go");
      if (b) b.dispatch("click");
      return !!b;
    },
    // Prekres cez filter (refilter): zapíše ROI filter a vyvolá jeho oninput.
    setRoiFilter: (value) => {
      const input = (root.querySelectorAll(".arb-filters input") || [])
        .find((el) => el.getAttribute("aria-label") === "ROI od (%)");
      if (!input) return false;
      input.value = value;
      input.dispatch("input");
      return true;
    },
    focusFirstStake: () => {
      const input = root.querySelector(".arb-detail .stake-in");
      if (input) input.focus();
      return !!input;
    },
    focusedStake: () => {
      const el = env.document.activeElement;
      const detail = root.querySelector(".arb-detail");
      return !!el && !!detail?.contains(el) && el.classList.contains("stake-in");
    },
    openReport: () => {
      const b = root.querySelector(".det-report .linklike");
      if (b) b.dispatch("click");
      return !!b;
    },
    sendReport: () => {
      const b = env.document.body.querySelector(".modal .btn.danger");
      if (b) b.dispatch("click");
      return !!b;
    },
    resolvePost: async () => { net.resolvePost?.(); await env.flush(); },
    writes: () => net.writes.slice(),
    opens: () => net.opens,
    dispose: () => { view.unmount(); env.document.body.replaceChildren(); env.restore(); },
  };
}

const episodeOf = (firstSeen) => `${KEY}:${firstSeen}`;

// ---------------------------------------------------------------- testy
test("verejná snímka: nová epizóda tej istej key neprepíše vybraný detail a je pomenovaná", async () => {
  const v = await mountView();
  try {
    assert.equal(v.rows().length, 1, "snímka v T0 má jeden riadok");
    assert.equal(v.rows()[0].key, KEY, "row key je kľúč príležitosti");
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail zobrazuje vybranú epizódu A");
    assert.equal(v.detail().episodeSwitch, null, "čerstvá epizóda bez oznámenia nemá čo hlásiť");

    await v.steps(8);   // T0+40: tá istá key, nový first_seen
    const d = v.detail();
    assert.deepEqual(d.odds, PRICES_A, "vybraný detail drží epizódu A, nie novú B");
    assert.equal(d.episodeSwitch, episodeOf(F2), "nová epizóda je pomenovaná svojou identitou");
    assert.match(d.noteText, /znova objavila/, "oznámenie hovorí, že sa príležitosť znova objavila");
    assert.equal(/kľúč/.test(d.noteText), false, "oznámenie nepoužíva interný pojem kľúča");
    assert.equal(/kurz/.test(d.noteText), false, "oznámenie netvrdí nič o zámene kurzov");
    assert.deepEqual(v.rows()[0].odds, ["2.05", "2.15"], "zoznam ukazuje novú epizódu s jej kurzami");
    assert.equal(v.rows()[0].selected, false, "nová epizóda nie je ticho vybraná");
    assert.deepEqual(d.pills, ["Zanikla"], "vybraná epizóda A je zaniknutá");
    assert.equal(d.addDisabled, true, "zo zaniknutej epizódy sa nedá pridať do BetTrackera");
    assert.deepEqual(v.writes(), [], "žiadny zápis");
    assert.equal(v.opens(), 0, "žiadne window.open");

    await v.steps(4);   // T0+60: nová epizóda zanikla
    assert.deepEqual(v.detail().odds, PRICES_A, "historická snímka vybranej epizódy ostáva dostupná");
    assert.equal(v.detail().episodeSwitch, null, "bez živej novej epizódy oznámenie zmizne");
  } finally { v.dispose(); }
});

test("prechod na novú epizódu je len na explicitný klik", async () => {
  const v = await mountView();
  try {
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    await v.steps(8);
    assert.equal(v.clickEpisodeSwitch(), true, "oznámenie ponúka prechod na novú epizódu");
    const d = v.detail();
    assert.deepEqual(d.odds, PRICES_B, "po kliku detail zobrazuje novú epizódu B");
    assert.equal(d.episodeSwitch, null, "oznámenie po prechode zmizne");
    assert.deepEqual(d.pills, ["Použiteľná"], "nová epizóda je použiteľná");
    assert.equal(v.rows()[0].selected, true, "výber sa presunul na novú epizódu");
    assert.deepEqual(v.writes(), [], "prechod nič nezapisuje");
  } finally { v.dispose(); }
});

test("operátorská snímka /api/arb: vybraný detail tiež drží epizódu a novú pomenuje", async () => {
  const v = await mountView({ operator: true });
  try {
    assert.equal(v.rows().length, 1, "operátorská snímka v T0 má jeden overený riadok");
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail zobrazuje epizódu A");
    await v.steps(8);
    assert.deepEqual(v.detail().odds, PRICES_A, "detail drží epizódu A aj po čerství novej B");
    assert.equal(v.detail().episodeSwitch, episodeOf(F2), "nová epizóda je pomenovaná");
    assert.equal(v.rows()[0].selected, false, "nová epizóda nie je ticho vybraná");
    assert.deepEqual(v.writes(), [], "žiadny zápis");
  } finally { v.dispose(); }
});

test("kontrola: bez ručného výberu automatika sleduje aktuálnu epizódu", async () => {
  const v = await mountView();
  try {
    assert.deepEqual(v.detail().odds, PRICES_A, "automatika vybrala epizódu A");
    await v.steps(8);
    assert.deepEqual(v.detail().odds, PRICES_B, "bez ručného výberu detail sleduje novú epizódu");
    assert.equal(v.detail().episodeSwitch, null, "automatický prechod nie je nová epizóda k otvorenému výberu");
    assert.equal(v.rows()[0].selected, true, "vybraný je riadok novej epizódy");
  } finally { v.dispose(); }
});

test("kontrola: opakovaná snímka s tou istou epizódou nemení výber ani nehlási novú epizódu", async () => {
  const v = await mountView();
  try {
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    await v.steps(4);   // T0+20: stále tá istá epizóda A
    assert.deepEqual(v.detail().odds, PRICES_A, "kurzy vybranej epizódy sa nezmenili");
    assert.equal(v.detail().episodeSwitch, null, "žiadne oznámenie o novej epizóde");
    assert.equal(v.rows()[0].selected, true, "riadok zostáva vybraný");
    assert.equal(v.detail().count, "1 príležitostí", "počítadlo ostáva konzistentné");
  } finally { v.dispose(); }
});

// ---------------------------------------------------------------- novosť ponuky náhrady
test("oneskorený časovač a refilter neponúknu už expirovanú novú ponuku", async () => {
  const v = await mountView();
  try {
    v.clickRow(KEY);
    await v.steps(8);   // T0+40: nová ponuka tej istej key je v zozname
    assert.equal(v.detail().episodeSwitch, episodeOf(F2), "čerstvá nová ponuka sa ponúka");
    await v.jump(26);   // T0+66: riadok novej ponuky expiroval, obal snímky ešte platí
    assert.equal(v.setRoiFilter("0,5"), true, "refilter prekreslí bez doručenia časovačov");
    assert.equal(v.detail().episodeSwitch, null, "expirovaný riadok sa nesmie ponúknuť");
    await v.jump(5);    // T0+71: expiruje aj obal snímky
    v.setRoiFilter("0,6");
    assert.equal(v.detail().episodeSwitch, null, "po expirácii obalu sa nič neponúka");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail ostáva na pôvodnom výbere");
    assert.deepEqual(v.writes(), [], "žiadny zápis");
  } finally { v.dispose(); }
});

test("klik na už expirovanú novú ponuku detail neprepne", async () => {
  const v = await mountView();
  try {
    v.clickRow(KEY);
    await v.steps(8);
    assert.equal(v.detail().episodeSwitch, episodeOf(F2), "ponuka je vykreslená");
    await v.jump(40);   // T0+80: riadok aj obal expirovali, časovač ešte nedorazil
    assert.equal(v.clickEpisodeSwitch(), true, "tlačidlo z DOM zmizne až pri ďalšom prekrese");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail ostáva na pôvodnom výbere");
    assert.deepEqual(v.detail().pills, ["Zanikla"], "pôvodný výber je stále zaniknutý");
    assert.equal(v.rows()[0].selected, false, "nič sa ticho nevybralo");
    assert.deepEqual(v.writes(), [], "žiadny zápis");
    assert.equal(v.opens(), 0, "žiadne window.open");
  } finally { v.dispose(); }
});

test("priama obnova tej istej key bez medzery detail neprepne a novú ponuku pomenuje", async () => {
  const v = await mountView({ feed: feedDirect });
  try {
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail zobrazuje vybraný výber");
    await v.steps(5);   // T0+25: tá istá key hneď s novým first_seen, bez medzery
    assert.deepEqual(v.detail().odds, PRICES_A, "detail ostáva na vybranom výbere");
    assert.equal(v.detail().episodeSwitch, episodeOf(F2_DIRECT), "nová ponuka je pomenovaná");
    assert.deepEqual(v.rows()[0].odds, ["2.05", "2.15"], "zoznam ukazuje novú ponuku");
  } finally { v.dispose(); }
});

test("hlásenie nesprávnej zhody odstráni len hlásenú epizódu, nie novšiu", async () => {
  const v = await mountView({ mock: true, deferPost: true });
  try {
    assert.equal(v.rows().length, 1, "mock snímka má jeden riadok");
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    assert.equal(v.openReport(), true, "hlásenie sa dá otvoriť");
    assert.equal(v.sendReport(), true, "odoslanie hlásenia");
    await v.steps(8);   // počas POSTu príde novšia epizóda tej istej key
    await v.resolvePost();
    assert.equal(v.rows().length, 1, "novšia epizóda ostáva v zozname");
    assert.deepEqual(v.rows()[0].odds, ["2.05", "2.15"], "v zozname je novšia epizóda");
    assert.deepEqual(v.detail().odds, PRICES_B, "detail ukazuje novšiu epizódu, nie prázdno");
  } finally { v.dispose(); }
});

// ---------------------------------------------------------------- fokus a filter
test("fokus v poli vkladu prežije obnovu tej istej key", async () => {
  const v = await mountView();
  try {
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    assert.equal(v.focusFirstStake(), true, "fokus v prvom poli vkladu");
    await v.steps(8);   // T0+40: nová ponuka tej istej key
    assert.deepEqual(v.detail().odds, PRICES_A, "detail drží vybraný výber");
    assert.equal(v.focusedStake(), true, "fokus ostal v poli vkladu detailu");
  } finally { v.dispose(); }
});

test("filter, ktorý novú ponuku skryje, nič neponúka a výber nemení", async () => {
  const v = await mountView();
  try {
    assert.equal(v.clickRow(KEY), true, "operátor vybral riadok");
    await v.steps(8);
    assert.equal(v.detail().episodeSwitch, episodeOf(F2), "bez filtra sa nová ponuka ponúka");
    assert.equal(v.setRoiFilter("6"), true, "ROI od 6 % skryje novú ponuku s 5 %");
    assert.equal(v.detail().episodeSwitch, null, "skrytá nová ponuka sa neponúka");
    assert.deepEqual(v.detail().odds, PRICES_A, "detail ostáva na pôvodnom výbere");
  } finally { v.dispose(); }
});
