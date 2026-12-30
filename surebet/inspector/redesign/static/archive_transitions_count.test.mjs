// Offline regresné testy počtu prechodov na karte epizódy v Archíve (`archive.js`).
// Kontrakt: zdieľaný objekt epizódy nesie posledný počet prechodov z najnovšej požiadavky na tú
// istú epizódu — staršia (oneskorená) odpoveď ho nesmie vrátiť na nižšiu hodnotu, ani keď je
// otvorených viac inštancií modalu naraz.
// Spustenie: node --test surebet/inspector/redesign/static/archive_transitions_count.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { mountArchive } from "./archive.js";

// ------------------------------------------------------------------ minimálny DOM pre Node
// Zámerne lokálna kópia harnessu (rovnaký tvar ako v archive_modal.test.mjs): test musí bežať
// samostatne cez `node --test <súbor>` bez zásahu do susedných testovacích súborov.

// ------------------------------------------------------------------ minimálny DOM pre Node
class FakeNode {
  constructor(doc) { this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; }
  get firstChild() { return this.childNodes[0] || null; }
  get isConnected() {
    let n = this;
    while (n.parentNode) n = n.parentNode;
    return n === this.ownerDocument.body || n === this.ownerDocument.documentElement;
  }
  appendChild(node) { return this.append(node); }
  append(...items) {
    for (const item of items) {
      const node = item instanceof FakeNode ? item : new FakeText(this.ownerDocument, String(item));
      node.remove();
      node.parentNode = this;
      this.childNodes.push(node);
    }
    return this;
  }
  removeChild(node) {
    const i = this.childNodes.indexOf(node);
    if (i >= 0) { this.childNodes.splice(i, 1); node.parentNode = null; }
    return node;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  replaceChildren(...items) { for (const child of this.childNodes.slice()) this.removeChild(child); this.append(...items); }
}

class FakeText extends FakeNode {
  constructor(doc, text) { super(doc); this.nodeValue = String(text); }
  get textContent() { return this.nodeValue; }
}

class FakeElement extends FakeNode {
  constructor(doc, tag) {
    super(doc);
    this.tagName = String(tag).toUpperCase();
    this.attrs = new Map();
    this.classes = new Set();
    this.listeners = new Map();
    this.dataset = {};
    this.style = { setProperty() {} };
    this.hidden = false;
    this.value = "";
  }
  get className() { return [...this.classes].join(" "); }
  set className(v) { this.classes = new Set(String(v ?? "").split(/\s+/).filter(Boolean)); }
  get classList() {
    const self = this;
    return {
      add: (...c) => { c.forEach((x) => self.classes.add(x)); },
      remove: (...c) => { c.forEach((x) => self.classes.delete(x)); },
      contains: (c) => self.classes.has(c),
      toggle: (c, force) => {
        const on = force === undefined ? !self.classes.has(c) : Boolean(force);
        if (on) self.classes.add(c); else self.classes.delete(c);
        return on;
      },
    };
  }
  setAttribute(k, v) { const val = String(v); this.attrs.set(k, val); if (k === "class") this.className = val; }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  removeAttribute(k) { this.attrs.delete(k); }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) { this.replaceChildren(new FakeText(this.ownerDocument, String(v))); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  listenerCount(type) { return this.listeners.get(type)?.size || 0; }
  dispatch(type, event = {}) {
    for (const fn of [...(this.listeners.get(type) || [])]) fn({ type, target: this, preventDefault() {}, ...event });
  }
  focus() { this.ownerDocument.activeElement = this; }
  querySelector(sel) { for (const el of walk(this)) if (matches(el, sel)) return el; return null; }
  querySelectorAll(sel) { return [...walk(this)].filter((el) => matches(el, sel)); }
}

class FakeDocument extends FakeElement {
  constructor() {
    super(null, "#document");
    this.ownerDocument = this;
    this.documentElement = new FakeElement(this, "html");
    this.body = new FakeElement(this, "body");
    this.documentElement.append(this.body);
    this.activeElement = this.body;
  }
  createElement(tag) { return new FakeElement(this, tag); }
  createElementNS(_ns, tag) { return new FakeElement(this, tag); }
  createTextNode(text) { return new FakeText(this, text); }
  getElementById() { return null; }
  querySelector(sel) { return this.documentElement.querySelector(sel); }
  querySelectorAll(sel) { return this.documentElement.querySelectorAll(sel); }
}

function* walk(root) {
  for (const child of root.childNodes) {
    if (child instanceof FakeElement) { yield child; yield* walk(child); }
  }
}

function matches(el, sel) {
  if (sel.startsWith(".")) return el.classes.has(sel.slice(1));
  const attr = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(sel);
  if (attr) return el.attrs.has(attr[1]) && (attr[2] === undefined || el.attrs.get(attr[1]) === attr[2]);
  return el.tagName === String(sel).toUpperCase();
}

function installDom() {
  globalThis.document = new FakeDocument();
  globalThis.Node = FakeNode;
  return globalThis.document;
}


// ------------------------------------------------------------------ API nahrádzka s odloženými odpoveďami
const jsonResponse = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
const deferred = () => {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
};

function httpStub() {
  const calls = [];
  const routes = [];
  globalThis.fetch = (url) => {
    const path = String(url);
    calls.push(path);
    const route = routes.find((r) => path.startsWith(r.prefix));
    if (!route) return Promise.resolve(jsonResponse({ enabled: true }));
    route.n += 1;
    return Promise.resolve(route.handler(path, route.n));
  };
  return { calls, route: (prefix, handler) => routes.push({ prefix, handler, n: 0 }) };
}

// ------------------------------------------------------------------ fixtures (syntetické, redigované)
const TRANSITIONS_COUNT_IN_SNAPSHOT = 3;
const episode = (over = {}) => ({
  id: 902, key: "ver:test", group_key: "gk-1",
  event: { home: "Domáci", away: "Hostia" }, sport: "football",
  state: "active", live: false, profit: 2.4, since: 1_700_000_000, last_seen: 1_700_003_000,
  transitions_count: TRANSITIONS_COUNT_IN_SNAPSHOT, identity_verified: true, publication_verified: false,
  legs: [
    { bookmaker: "FortunaSK", selection_name: "1", outcome: "1", market_name: "1X2", price: 2.1, stake: 10, updated: 1_700_000_100 },
    { bookmaker: "NikeSK", selection_name: "2", outcome: "2", market_name: "1X2", price: 2.05, stake: 10.5, updated: 1_700_000_200 },
  ],
  ...over,
});
const browseRow = (ep) => ({
  group_key: ep.group_key, label: "Domáci – Hostia", episodes_total: 25, state: "active", sport: "football",
  since: ep.since, last_seen: ep.last_seen, best_profit: 2.4, profit: 2.4,
  legs: [{ bookmaker: "FortunaSK", outcome: "1", price: 2.1, market_name: "1X2" }],
});
const transitionsPage = (total, count = 1, nextCursor = null) => ({
  transitions: Array.from({ length: count }, (_, i) => ({
    at: 1_700_000_500 + i, kind: "profit_changed", state: "active", profit: 2.4, reason: "test",
  })),
  transitions_total: total,
  next_cursor: nextCursor,
});

// ------------------------------------------------------------------ pomocníci
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const overlays = (doc) => doc.querySelectorAll(".modal-back");
function card(doc) {
  const el = doc.querySelectorAll(".ax-ep")[0];
  assert.ok(el, "karta epizódy sa nevykreslila");
  return el;
}
function cardCount(doc) {
  const meta = card(doc).querySelector(".ax-ep-meta");
  const found = meta ? /prechody: (\d+)/.exec(meta.textContent) : null;
  return found ? Number(found[1]) : null;
}
function clickLabel(scope, label) {
  const el = [...walk(scope)].find((n) => n.tagName === "BUTTON"
    && (n.textContent.includes(label) || n.getAttribute("aria-label") === label));
  assert.ok(el, `tlačidlo „${label}“ sa nenašlo`);
  el.dispatch("click");
  return el;
}

/**
 * Mount Archívu → skupina s jednou AKTÍVNOU epizódou #902 (snímka hovorí 3 prechody) →
 * karty detailu. `/episode` odpovede sú odložené a test ich doručuje v zvolenom poradí.
 */
async function bootActiveEpisode() {
  const ep = episode();
  const doc = installDom();
  const pending = [];
  const http = httpStub();
  http.route("/api/arb/history/browse", () => jsonResponse({
    enabled: true, as_of: 1_700_004_000, total: 1, rows: [browseRow(ep)],
  }));
  // Prvá strana detailu nesie práve #902; „Načítať ďalšie epizódy“ je len prekreslenie kariet.
  http.route("/api/arb/history/group", (path, n) => jsonResponse(n === 1
    ? { episodes: [ep], total: 25, next_cursor: ["gep", 2, 25], group_key: "gk-1" }
    : { episodes: [episode({ id: 903, transitions_count: 1 })], total: 25, next_cursor: null, group_key: "gk-1" }));
  http.route("/api/arb/history/episode", () => {
    const next = deferred();
    pending.push(next);
    return next.promise;
  });
  const main = doc.createElement("main");
  doc.body.append(main);
  const root = doc.createElement("div");
  main.append(root);
  const unmount = mountArchive(root);
  await tick();
  const row = root.querySelector(".ref-row");
  assert.ok(row, "skupina sa nevykreslila");
  row.dispatch("click");
  await tick();
  await tick();
  /** Prekreslenie kariet detailu tou istou cestou ako používateľ (stránkovanie epizód). */
  const repaint = async () => {
    clickLabel(root, "Načítať ďalšie epizódy");
    await tick();
    await tick();
  };
  return { doc, ep, http, main, root, unmount, pending, repaint };
}

// ------------------------------------------------------------------ RED: poradie odpovedí na tú istú epizódu
test("C1 dve živé inštancie modalu: staršia odpoveď nesmie vrátiť kartu z 7 na 5", async () => {
  const { doc, ep, pending, repaint } = await bootActiveEpisode();
  assert.equal(cardCount(doc), TRANSITIONS_COUNT_IN_SNAPSHOT, "karta pred odpoveďou nesie počet zo snímky");

  // Dvojité otvorenie toho istého modalu (napr. Enter na stále fokusovanom tlačidle): obe inštancie žijú.
  clickLabel(card(doc), "Prechody epizódy");
  clickLabel(card(doc), "Prechody epizódy");
  assert.equal(overlays(doc).length, 2, "otvorené sú dve inštancie modalu");

  pending[1].resolve(jsonResponse(transitionsPage(7)));
  await tick();
  pending[0].resolve(jsonResponse(transitionsPage(5)));
  await tick();

  assert.equal(ep.transitions_count, 7, "staršia z dvoch živých inštancií nesmie prepísať 7 na 5");
  await repaint();
  assert.equal(cardCount(doc), 7, "karta po prekreslení nesmie ukázať 5");
});

// ------------------------------------------------------------------ zelené kontroly (držia aj pred opravou)
test("C2 zatvorený modal: oneskorená staršia odpoveď nesmie prepísať novší počet", async () => {
  const { doc, ep, pending, repaint } = await bootActiveEpisode();
  clickLabel(card(doc), "Prechody epizódy");
  clickLabel(overlays(doc)[0], "Zavrieť");
  clickLabel(card(doc), "Prechody epizódy");
  pending[1].resolve(jsonResponse(transitionsPage(7)));
  await tick();
  clickLabel(overlays(doc)[0], "Zavrieť");
  pending[0].resolve(jsonResponse(transitionsPage(5)));
  await tick();

  assert.equal(ep.transitions_count, 7, "odpoveď zavretého modalu nesmie prepísať 7 na 5");
  await repaint();
  assert.equal(cardCount(doc), 7, "karta po prekreslení: 7");
  assert.equal(overlays(doc).length, 0, "po zavretí nezostane overlay");
});

test("C3 rast v jednom modale: každá stránka zapíše svoj najnovší total", async () => {
  const { doc, ep, pending, repaint } = await bootActiveEpisode();
  clickLabel(card(doc), "Prechody epizódy");
  pending[0].resolve(jsonResponse(transitionsPage(5, 1, ["t", 2])));
  await tick();
  assert.equal(ep.transitions_count, 5, "prvá strana zapíše 5");

  clickLabel(overlays(doc)[0], "Načítať ďalšie prechody");
  await tick();
  pending[1].resolve(jsonResponse(transitionsPage(7, 2)));
  await tick();
  assert.equal(ep.transitions_count, 7, "druhá strana zapíše 7");
  await repaint();
  assert.equal(cardCount(doc), 7, "karta po prekreslení: 7");
});

test("C4 chybová odpoveď počet nemení, úspešné opakovanie áno", async () => {
  const { doc, ep, pending } = await bootActiveEpisode();
  clickLabel(card(doc), "Prechody epizódy");
  pending[0].resolve(jsonResponse({ error: "archive_unavailable" }, 503));
  await tick();
  assert.equal(ep.transitions_count, TRANSITIONS_COUNT_IN_SNAPSHOT, "chybová odpoveď počet nemení");

  clickLabel(overlays(doc)[0], "Skúsiť znova");
  await tick();
  pending[1].resolve(jsonResponse(transitionsPage(7)));
  await tick();
  assert.equal(ep.transitions_count, 7, "úspešné opakovanie zapíše 7");
});

test("C5 odpoveď pre inú epizódu nezasiahne počítadlo #902", async () => {
  const { doc, ep, pending, repaint } = await bootActiveEpisode();
  await repaint();
  const second = doc.querySelectorAll(".ax-ep")[1];
  assert.ok(second, "druhá karta epizódy sa nevykreslila");
  clickLabel(second, "Prechody epizódy");
  pending[0].resolve(jsonResponse(transitionsPage(9)));
  await tick();
  assert.equal(ep.transitions_count, TRANSITIONS_COUNT_IN_SNAPSHOT, "počítadlo inej epizódy ostáva na snímke");
});
