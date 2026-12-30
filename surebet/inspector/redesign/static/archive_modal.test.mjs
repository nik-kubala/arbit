// Offline regresné testy životného cyklu modálu epizódy v Archíve.
// Reálny archive.js/core.js nad falošným DOM, odložené (deferred) API odpovede, žiadna sieť.
// Spustenie: node --test surebet/inspector/redesign/static/archive_modal.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { mountArchive } from "./archive.js";
import { openModal } from "./core.js";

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
    return Promise.resolve(route.handler(path, calls.filter((c) => c === path).length));
  };
  return { calls, route: (prefix, handler) => routes.push({ prefix, handler }) };
}

// ------------------------------------------------------------------ fixtures (syntetické, redigované)
const makeEpisode = () => ({
  id: 901,
  event: { home: "Domáci", away: "Hostia" },
  sport: "football", state: "ended", live: false,
  profit: 2.4, since: 1_700_000_000, ended_at: 1_700_003_600,
  transitions_count: 3, identity_verified: true, publication_verified: false,
  legs: [
    { bookmaker: "FortunaSK", selection_name: "1", outcome: "1", market_name: "1X2", price: 2.1, stake: 10, updated: 1_700_000_100 },
    { bookmaker: "NikeSK", selection_name: "2", outcome: "2", market_name: "1X2", price: 2.05, stake: 10.5, updated: 1_700_000_200 },
  ],
});
const transitionsPage = (total, count = 1) => ({
  transitions: Array.from({ length: count }, (_, i) => ({
    at: 1_700_000_500 + i, kind: "profit_changed", state: "ended", profit: 2.4, reason: "test",
  })),
  transitions_total: total,
  next_cursor: null,
});

// ------------------------------------------------------------------ pomocníci
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const overlays = (doc) => doc.querySelectorAll(".modal-back");
const bodies = (doc) => doc.querySelectorAll(".modal-body");
const keydowns = (doc) => doc.listenerCount("keydown");
const episodesRequested = (http) => http.calls.filter((p) => p.startsWith("/api/arb/history/episode")).length;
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

/** Mount Archívu v režime „Nedávne epizódy“ (jedna karta #901 s prechody: 3). */
async function bootRecent({ episode, doc: existing } = {}) {
  const ep = makeEpisode();
  const doc = existing || installDom();
  globalThis.Node = FakeNode;
  const http = httpStub();
  http.route("/api/arb/history/browse", () => jsonResponse({ enabled: true, rows: [], total: 0, as_of: 1_700_004_000 }));
  http.route("/api/arb/history/recent", () => jsonResponse({ enabled: true, rows: [ep], total: 1 }));
  http.route("/api/arb/history/episode", episode || (() => jsonResponse(transitionsPage(7))));
  const main = doc.createElement("main");
  doc.body.append(main);
  const root = doc.createElement("div");
  main.append(root);
  const unmount = mountArchive(root);
  await tick();
  clickLabel(root, "Nedávne epizódy");
  await tick();
  assert.equal(cardCount(doc), 3, "karta pred odpoveďou ukazuje pôvodné prechody: 3");
  return { doc, ep, http, main, root, unmount };
}

/** Odchod z routy presne ako app.js: unmount starej stránky + nové <main> bez panelu Archívu. */
function routeAway({ main, unmount }) {
  unmount();
  main.replaceChildren();
  main.append(main.ownerDocument.createElement("div"));
}

// ------------------------------------------------------------------ RED: životný cyklus pri odchode z routy
test("R1 odchod z routy nesmie nechať overlay ani keydown listener", async () => {
  const pending = deferred();
  const { doc, main, unmount } = await bootRecent({ episode: () => pending.promise });
  clickLabel(card(doc), "Prechody epizódy");
  assert.equal(overlays(doc).length, 1, "modal sa otvoril");
  assert.equal(keydowns(doc), 1, "otvorený modal drží práve jeden keydown listener");

  routeAway({ main, unmount });
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0],
    "po odchode z Archívu nesmie zostať overlay ani keydown listener modalu");

  pending.resolve(jsonResponse(transitionsPage(5)));
  await tick();
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0],
    "oneskorená odpoveď nesmie vzkriesiť modal ani listener po odchode z routy");
});

test("R2 odpoveď po odchode z routy nesmie prekresliť odpojený modal", async () => {
  const pending = deferred();
  const { doc, ep, main, unmount } = await bootRecent({ episode: () => pending.promise });
  clickLabel(card(doc), "Prechody epizódy");
  const bodyEl = bodies(doc)[0];
  const before = bodyEl.textContent;

  routeAway({ main, unmount });
  pending.resolve(jsonResponse(transitionsPage(5)));
  await tick();

  assert.equal(ep.transitions_count, 3, "odpoveď po odchode z routy nesmie prepísať počet prechodov epizódy");
  assert.equal(bodyEl.textContent, before, "odpojené telo zavretého modalu sa nesmie prekresliť");
  assert.equal(bodies(doc).length, 0, "v dokumente nesmie zostať telo modalu");
});

test("R3 zavretý modal nesmie prepísať novší počet prechodov", async () => {
  const older = deferred();
  const newer = deferred();
  let calls = 0;
  const { doc, ep, http, root } = await bootRecent({ episode: () => (++calls === 1 ? older.promise : newer.promise) });

  clickLabel(card(doc), "Prechody epizódy");
  const closedBody = bodies(doc)[0];
  const closedText = closedBody.textContent;
  clickLabel(overlays(doc)[0], "Zavrieť");
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0], "explicitné zavretie odstráni overlay aj listener");

  clickLabel(card(doc), "Prechody epizódy");
  assert.equal(overlays(doc).length, 1, "znovuotvorená epizóda má práve jeden modal");

  newer.resolve(jsonResponse(transitionsPage(7)));
  await tick();
  assert.match(bodies(doc)[0].textContent, /Prechody \(1 z 7\)/, "novšia odpoveď vykreslí nový počet");
  assert.equal(ep.transitions_count, 7, "novšia odpoveď zapíše počet prechodov");

  older.resolve(jsonResponse(transitionsPage(5)));
  await tick();
  assert.equal(ep.transitions_count, 7, "odpoveď zavretého modalu nesmie prepísať novší počet prechodov");
  assert.equal(closedBody.textContent, closedText, "zavretý modal sa nesmie prekresliť oneskorenou odpoveďou");

  clickLabel(root, "Skupiny");
  clickLabel(root, "Nedávne epizódy");
  await tick();
  assert.equal(cardCount(doc), 7, "karta rodiča po prekreslení ukazuje najnovší počet prechodov");
  assert.equal(episodesRequested(http), 2, "prekreslenie rodiča nevyžiadalo ďalšiu požiadavku na epizódu");
});

// ------------------------------------------------------------------ zelené kontroly (nezávislé od opravy)
test("G1 zdravá cesta: odpoveď, Escape, čisté zavretie", async () => {
  const { doc, ep, http } = await bootRecent();
  clickLabel(card(doc), "Prechody epizódy");
  await tick();
  assert.equal(episodesRequested(http), 1, "otvorenie pošle práve jednu požiadavku na epizódu");
  assert.match(bodies(doc)[0].textContent, /Prechody \(1 z 7\)/, "hlavička ukazuje počet z odpovede");
  assert.equal(ep.transitions_count, 7, "otvorený modal zapíše počet prechodov");

  doc.dispatch("keydown", { key: "Escape" });
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0], "Escape zavrie modal a odregistruje listener");
});

test("G2 viac inštancií: odpoveď staršej nezasiahne novšiu", async () => {
  const firstPending = deferred();
  const first = await bootRecent({ episode: () => firstPending.promise });
  clickLabel(card(first.doc), "Prechody epizódy");
  routeAway(first);

  const second = await bootRecent({ episode: () => jsonResponse(transitionsPage(4)) });
  clickLabel(card(second.doc), "Prechody epizódy");
  firstPending.resolve(jsonResponse(transitionsPage(9)));
  await tick();

  assert.equal(overlays(second.doc).length, 1, "modal novšej inštancie ostáva otvorený");
  assert.equal(keydowns(second.doc), 1, "novšia inštancia má práve jeden keydown listener");
  assert.match(bodies(second.doc)[0].textContent, /Prechody \(1 z 4\)/, "odpoveď staršej inštancie nezasiahne novšiu");
  assert.equal(second.ep.transitions_count, 4, "počet prechodov novšej inštancie pochádza z jej odpovede");
});

test("G3 chybová odpoveď a opakovanie v otvorenom modale", async () => {
  let calls = 0;
  const { doc, ep } = await bootRecent({
    episode: () => (++calls === 1 ? jsonResponse({ error: "archive_unavailable" }, 503) : jsonResponse(transitionsPage(7))),
  });
  clickLabel(card(doc), "Prechody epizódy");
  await tick();
  const bodyEl = bodies(doc)[0];
  assert.match(bodyEl.textContent, /Skúsiť znova/, "chyba ponúkne opakovanie");
  assert.equal(ep.transitions_count, 3, "chybová odpoveď nemení počet prechodov");

  clickLabel(bodyEl, "Skúsiť znova");
  await tick();
  assert.match(bodies(doc)[0].textContent, /Prechody \(1 z 7\)/, "opakovanie vykreslí prechody");
  assert.equal(overlays(doc).length, 1, "opakovanie nevytvorí druhý modal");
  assert.equal(keydowns(doc), 1, "opakovanie nezaregistruje druhý keydown listener");
  assert.equal(ep.transitions_count, 7, "úspešné opakovanie zapíše počet prechodov");
});

test("G4 kontrakt openModal sa nemení", async () => {
  const doc = installDom();
  const first = openModal({ title: "Prvý", body: "text" });
  assert.equal(overlays(doc).length, 1, "openModal pripojí overlay do document.body");
  assert.equal(first.body.textContent, "text", "openModal vracia telo modalu");
  assert.equal(typeof first.close, "function", "openModal vracia close()");
  assert.equal(keydowns(doc), 1, "openModal registruje jeden keydown listener");

  const second = openModal({ title: "Druhý", body: "iný" });
  assert.equal(overlays(doc).length, 2, "druhý modal je nezávislý");
  first.close();
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [1, 1], "zavretie prvého nechá druhý nedotknutý");
  assert.equal(second.box.isConnected, true, "druhý modal ostáva pripojený");
  second.close();
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0], "close() odstráni overlay aj listener");
});

// ------------------------------------------------------------------ kontrola rozsahu opravy (zelená až po oprave)
test("G5 unmount zavrie iba modály vlastnené archívom", async () => {
  const doc = installDom();
  const foreign = openModal({ title: "Cudzí modal", body: "text" });
  const { main, unmount } = await bootRecent({ doc, episode: () => jsonResponse(transitionsPage(7)) });
  clickLabel(card(doc), "Prechody epizódy");
  await tick();
  assert.equal(overlays(doc).length, 2, "cudzí aj archívny modal sú otvorené");

  routeAway({ main, unmount });
  assert.equal(overlays(doc).length, 1, "unmount zavrie iba archívny modal");
  assert.equal(keydowns(doc), 1, "keydown listener cudzieho modalu ostáva");
  assert.equal(foreign.box.isConnected, true, "cudzí modal ostáva pripojený");

  foreign.close();
  assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0], "close() cudzieho modalu funguje ako predtým");
});

test("G6 opakované mounty nezanechajú overlay ani listener", async () => {
  const doc = installDom();
  for (let cycle = 1; cycle <= 3; cycle += 1) {
    const mounted = await bootRecent({ doc });
    clickLabel(card(doc), "Prechody epizódy");
    await tick();
    assert.equal(overlays(doc).length, 1, `cyklus ${cycle}: otvorený je práve jeden modal`);
    routeAway(mounted);
    assert.deepEqual([overlays(doc).length, keydowns(doc)], [0, 0],
      `cyklus ${cycle}: po odchode z routy nezostane overlay ani keydown listener`);
  }
});
