// Administrácia pri studenom štarte: úplné zlyhanie všetkých šiestich zdrojov
// (sieť alebo 5xx) nesmie nechať štyri loadovacie skelety navždy a nesmie zmiznúť
// bez upozornenia. Syntetický DOM + riadené odpovede, žiadna sieť.
// Spustenie: node surebet/inspector/redesign/static/admin_cold_start.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

// ------------------------------------------------------------------ syntetický DOM
class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tag = tag;
    this.childNodes = [];
    this.attrs = {};
    this.className = "";
    this.style = { setProperty() {} };
    this.dataset = {};
    this.hidden = false;
  }
  get firstChild() { return this.childNodes[0] ?? null; }
  get classList() {
    const self = this;
    return {
      add: (c) => { self.className = `${self.className} ${c}`.trim(); },
      contains: (c) => self.classes().includes(c),
    };
  }
  classes() { return `${this.className} ${this.attrs.class ?? ""}`.trim().split(/\s+/).filter(Boolean); }
  append(...nodes) { for (const n of nodes.flat(Infinity)) this.childNodes.push(n); }
  appendChild(node) { this.childNodes.push(node); return node; }
  removeChild(node) { const i = this.childNodes.indexOf(node); if (i >= 0) this.childNodes.splice(i, 1); return node; }
  replaceChildren(...nodes) { this.childNodes = nodes.flat(Infinity); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  remove() { this.childNodes = []; }
  get text() { return this.childNodes.map((n) => (typeof n === "string" ? n : n.text ?? "")).join(""); }
}

const descendants = (el, out = []) => {
  for (const n of el.childNodes) if (n instanceof Element) { out.push(n); descendants(n, out); }
  return out;
};
const byClass = (el, cls) => descendants(el).filter((n) => n.classes().includes(cls));
const byTag = (el, tag) => descendants(el).filter((n) => n.tag === tag);
const byRole = (el, role) => descendants(el).filter((n) => n.attrs.role === role);
const textOf = (el) => el.text.replace(/\s+/g, " ").trim();

// ------------------------------------------------------------------ zdroje a odpovede
const PATHS = ["/api/books", "/api/ops", "/api/host", "/api/servers", "/api/quality/history", "/api/bandwidth"];
const pathOf = (url) => String(url).split("?")[0];

const HEALTHY = {
  "/api/books": { books: [{ bookmaker: "FortunaSK", fixtures: 12, usable: true, state: "ok", sources: [{ source: "prematch", endpoint: "local", ok: true }], coverage: { markets: 42 } }] },
  "/api/ops": { now: 1798761600, ops: [{ name: "gateway", reachable: true, last_ok: 1798761500 }], bookmaker_states: [], modes: {}, ingestion: { rows: [] }, quality: { rows: [] }, conflicts: [], rates: [] },
  "/api/host": { hostname: "synthetic-host", cpu_count: 4, load: [0.2, 0.3, 0.4], mem_available_mb: 900, mem_total_mb: 2000, swap_used_mb: 0, alerts: [], disks: [], units: {}, at: 1798761600 },
  "/api/servers": { servers: [] },
  "/api/quality/history": { points: [] },
  "/api/bandwidth": { range: "6h", books: [] },
};
const ok = (body) => ({ status: 200, body });
const http = (status) => ({ status, body: null });
const NETWORK = "network";
const healthyPlan = () => Object.fromEntries(PATHS.map((p) => [p, ok(HEALTHY[p])]));
const failAllPlan = (kind = NETWORK) => Object.fromEntries(PATHS.map((p) => [p, kind === NETWORK ? NETWORK : http(kind)]));
const onlyPlan = (path) => ({ ...failAllPlan(), [path]: ok(HEALTHY[path]) });

const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

/** Namontuje reálnu Administráciu (`mount` z admin.js) nad riadenými odpoveďami fetchu. */
async function admin(t, plan) {
  const root = new Element("main");
  const gates = [];
  let poll = null;
  let pollCleared = false;
  const saved = {
    Node: globalThis.Node, document: globalThis.document, window: globalThis.window,
    setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval, fetch: globalThis.fetch,
  };
  globalThis.Node = Element;
  globalThis.document = {
    createElement: (tag) => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    createTextNode: (s) => { const e = new Element("#text"); e.childNodes = [String(s)]; return e; },
    head: new Element("head"),
    body: new Element("body"),
    getElementById: () => null,
    addEventListener() {}, removeEventListener() {},
  };
  globalThis.window = {};
  globalThis.setInterval = (fn) => { poll = fn; return fn; };
  globalThis.clearInterval = () => { poll = null; pollCleared = true; };
  globalThis.fetch = (url) => new Promise((resolve, reject) => { gates.push({ path: pathOf(url), resolve, reject }); });

  const { mount } = await import("./admin.js");
  const view = await mount(root, {
    route: { area: "admin", page: "prehlad" },
    shared: { get: () => ({ meta: { mode: "mock" } }) },
    operator: false,
  });

  const x = {
    root, gates,
    get skeletons() { return byClass(root, "skeleton").length; },
    get alerts() { return byRole(root, "alert"); },
    get text() { return textOf(root); },
    /** Vydá čakajúce požiadavky podľa plánu a nechá render dobehnúť. */
    async flush(spec) {
      const batch = gates.splice(0);
      for (const g of batch) {
        const r = spec[g.path];
        if (r === NETWORK) g.reject(new TypeError("fetch failed"));
        else g.resolve({ ok: r.status < 400, status: r.status, json: async () => r.body });
      }
      await settle();
      return batch.length;
    },
    retry() {
      const button = byTag(root, "button").find((n) => textOf(n) === "Obnoviť");
      if (button) button.dispatchEvent(new Event("click"));
      return !!button;
    },
    tick() { poll?.(); },
  };
  t.after(() => {
    view?.unmount?.();
    Object.assign(globalThis, saved);
    assert.equal(pollCleared, true, "interval refresh must be cleared on unmount");
    assert.equal(poll, null);
  });
  return x;
}

// ------------------------------------------------------------------ kontroly a regresia
test("initial cold start without any response shows the loading skeletons", async (t) => {
  const x = await admin(t, () => failAllPlan());
  assert.equal(x.gates.length, 6);
  assert.equal(x.skeletons, 4);
  assert.equal(x.alerts.length, 0);
  assert.match(x.text, /Administrácia/);
});

for (const kind of [NETWORK, 503]) {
  test(`completed full failure without prior data (${kind}) reports the failure and stops the skeletons`, async (t) => {
    const x = await admin(t, () => failAllPlan(kind));
    await x.flush(failAllPlan(kind));
    assert.equal(x.gates.length, 0);
    t.diagnostic(`full failure (${kind}) without data: skeletons=${x.skeletons} alerts=${x.alerts.length} text="${x.text.slice(0, 120)}"`);
    // RED 1: štyri skelety nesmú pokračovať po dokončenom zlyhaní.
    assert.equal(x.skeletons, 0);
    // RED 2: operátor musí dostať práve jedno slovenské upozornenie.
    assert.equal(x.alerts.length, 1);
    const text = textOf(x.alerts[0]);
    assert.match(text, /Údaje sa nepodarilo načítať/);
    assert.match(text, /Predchádzajúce hodnoty nie sú k dispozícii/);
    for (const raw of ["HTTP", "503", "ApiError", "/api/", "TypeError", "fetch failed"])
      assert.ok(!text.includes(raw), `raw error detail must not reach the operator: ${raw}`);
  });
}

test("a healthy load renders the overview without any alert", async (t) => {
  const x = await admin(t, healthyPlan);
  await x.flush(healthyPlan());
  assert.equal(x.alerts.length, 0);
  assert.equal(x.skeletons, 0);
  assert.match(x.text, /Prehľad/);
  assert.match(x.text, /Fortuna/);
});

test("a partial response keeps the existing partial banner, not the cold-start alert", async (t) => {
  const x = await admin(t, () => onlyPlan("/api/host"));
  await x.flush(onlyPlan("/api/host"));
  assert.equal(x.alerts.length, 1);
  const text = textOf(x.alerts[0]);
  assert.match(text, /Časť údajov sa nepodarilo načítať/);
  assert.ok(!text.includes("Predchádzajúce hodnoty nie sú k dispozícii"));
  assert.equal(x.skeletons, 0);
});

test("a full failure with cached data still shows the last values and the partial banner", async (t) => {
  let failing = false;
  const plan = () => (failing ? failAllPlan() : healthyPlan());
  const x = await admin(t, plan);
  await x.flush(healthyPlan());
  failing = true;
  x.tick();
  await x.flush(failAllPlan());
  assert.equal(x.alerts.length, 1);
  const text = textOf(x.alerts[0]);
  assert.match(text, /Časť údajov sa nepodarilo načítať/);
  assert.match(text, /Zobrazujem posledné úspešne načítané hodnoty/);
  assert.ok(!text.includes("Predchádzajúce hodnoty nie sú k dispozícii"));
  assert.match(x.text, /Fortuna/);
});

test("a healthy retry clears the cold-start alert", async (t) => {
  let failing = true;
  const plan = () => (failing ? failAllPlan() : healthyPlan());
  const x = await admin(t, plan);
  await x.flush(failAllPlan());
  t.diagnostic(`retry path before retry: skeletons=${x.skeletons} alerts=${x.alerts.length} text="${x.text.slice(0, 120)}"`);
  assert.equal(x.alerts.length, 1);
  assert.equal(x.retry(), true);
  assert.equal(x.gates.length, 6);
  failing = false;
  await x.flush(healthyPlan());
  assert.equal(x.alerts.length, 0);
  assert.equal(x.skeletons, 0);
  assert.match(x.text, /Prehľad/);
});

console.log("admin_cold_start.test.mjs OK");
