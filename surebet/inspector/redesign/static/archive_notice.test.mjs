// Offline Node regresia pre Archív (archive.js, mountArchive) s falošným DOM a falošným fetchom.
// Chyba: obnova snímky (410) spustí loadFirst() s hlásením „Zobrazuje sa prvá strana novej snímky“;
// keď náhradná prvá strana zlyhá (503), hlásenie o úspechu ostane vedľa chyby a nuly skupín.
// Spustenie: node --test surebet/inspector/redesign/static/archive_notice.test.mjs
import { describe, it, afterEach } from "node:test";
import assert from "node:assert/strict";

// ------------------------------------------------------------------ minimálny DOM mock pre Node
class FNode {
  constructor(tag) {
    this.tagName = String(tag || "").toUpperCase();
    this.parentNode = null;
    this.childNodes = [];
    this.attrs = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.style = { setProperty(k, v) { this[k] = String(v); } };
    this._className = "";
    this._hidden = false;
    this._text = "";
  }
  get className() { return this._className; }
  set className(v) { this._className = String(v); }
  get classList() {
    const self = this;
    const list = () => self._className.split(/\s+/).filter(Boolean);
    const write = (arr) => { self._className = arr.join(" "); };
    return {
      add(...c) { const a = list(); for (const x of c) if (!a.includes(x)) a.push(x); write(a); },
      remove(...c) { write(list().filter((x) => !c.includes(x))); },
      contains(c) { return list().includes(c); },
      toggle(c, force) {
        const has = list().includes(c);
        const want = force === undefined ? !has : Boolean(force);
        if (want && !has) this.add(c);
        else if (!want && has) this.remove(c);
        return want;
      },
    };
  }
  get hidden() { return this._hidden; }
  set hidden(v) { this._hidden = Boolean(v); if (this._hidden) this.attrs.set("hidden", ""); else this.attrs.delete("hidden"); }
  get firstChild() { return this.childNodes[0] || null; }
  get textContent() {
    return this.childNodes.length ? this.childNodes.map((c) => c.textContent).join("") : this._text;
  }
  set textContent(v) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    this._text = String(v);
  }
  append(...items) {
    for (const item of items) {
      if (item == null || item === false) continue;
      const node = item instanceof FNode ? item : new FText(item);
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
    return this;
  }
  appendChild(node) { return this.append(node); }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) { this.childNodes.splice(idx, 1); child.parentNode = null; }
    return child;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  setAttribute(k, v) {
    const val = String(v);
    if (k === "class") this._className = val;
    if (k === "hidden") this._hidden = true;
    if (k === "value") this.value = val;
    this.attrs.set(k, val);
  }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  removeAttribute(k) { this.attrs.delete(k); if (k === "hidden") this._hidden = false; }
  hasAttribute(k) { return this.attrs.has(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  }
  dispatch(type, event = {}) {
    for (const fn of [...(this.listeners.get(type) || [])]) fn({ type, target: this, ...event });
  }
  click() { this.dispatch("click"); }
  focus() {}
  blur() {}
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) { return descendants(this).filter((n) => matches(n, sel)); }
}

class FText extends FNode {
  constructor(text) { super("#text"); this._text = String(text); }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
}

function childrenOf(node) {
  return node.childNodes ? node.childNodes.filter((c) => c instanceof FNode) : [];
}
function descendants(node, out = []) {
  for (const c of childrenOf(node)) { out.push(c); descendants(c, out); }
  return out;
}
function matches(el, sel) {
  const s = String(sel).trim();
  if (s.startsWith(".")) return el.classList.contains(s.slice(1));
  const attrOnly = /^\[([\w-]+)\]$/.exec(s);
  if (attrOnly) {
    const name = attrOnly[1];
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      return el.dataset[key] !== undefined || el.attrs.has(name);
    }
    return el.attrs.has(name);
  }
  const attrEq = /^\[([\w-]+)="([^"]*)"\]$/.exec(s);
  if (attrEq) {
    const [, name, want] = attrEq;
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      return String(el.dataset[key]) === want;
    }
    return el.getAttribute(name) === want;
  }
  return el.tagName === s.toUpperCase();
}

const documentMock = {
  body: new FNode("body"),
  createElement: (tag) => new FNode(tag),
  createTextNode: (text) => new FText(text),
  createElementNS: (_ns, tag) => new FNode(tag),
  getElementById: () => null,
  addEventListener() {},
  removeEventListener() {},
};

globalThis.Node = FNode;
globalThis.document = documentMock;

const { mountArchive } = await import("./archive.js");

// ------------------------------------------------------------------ falošné API (fetch) a fixture
const respond = (status, body) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

/** Krok požiadavky: pole odpovedí sa míňa po poradí, posledná sa opakuje (odhalí fetch slučku). */
function installApi(steps) {
  const calls = [];
  globalThis.fetch = async (url) => {
    calls.push(String(url));
    const step = steps[Math.min(calls.length - 1, steps.length - 1)];
    return typeof step === "function" ? step(String(url), calls.length) : step;
  };
  return calls;
}

const row = (key, extra = {}) => ({
  group_key: key,
  key,
  label: `Skupina ${key}`,
  profit: 2.4,
  state: "ended",
  sport: "football",
  since: 1000,
  ended_at: 1600,
  active: false,
  market: "1X2",
  event: { home: `Domáci ${key}`, away: `Hostia ${key}`, sport: "football", start: 1900 },
  legs: [
    { bookmaker: "FortunaSK", selection_name: "1", price: 2.1, stake: 5 },
    { bookmaker: "NikeSK", selection_name: "X", price: 3.4, stake: 5 },
  ],
  ...extra,
});

const page = (rows, { total = rows.length, asOf = 1000, next = null, enabled = true } = {}) => ({
  enabled, rows, total, as_of: asOf, next_cursor: next, sports: { football: rows.length },
});

const episode = (id) => ({
  id,
  key: `skupina-${id}`,
  state: "ended",
  profit: 1.8,
  sport: "football",
  since: 1000,
  last_seen: 1500,
  ended_at: 1600,
  end_kind: "ended",
  event: { home: "Domáci", away: "Hostia", sport: "football", start: 1900 },
  legs: [{ bookmaker: "FortunaSK", selection_name: "1", price: 2.1 }],
});

// ------------------------------------------------------------------ pomocníci nad mock DOM
const settle = async (ticks = 8) => {
  for (let i = 0; i < ticks; i += 1) await new Promise((r) => setTimeout(r, 0));
};
const nodesWithClass = (root, cls) => descendants(root).filter((n) => n.classList.contains(cls));
const buttonsWithText = (root, text) =>
  descendants(root).filter((n) => n.tagName === "BUTTON" && n.textContent.includes(text));
const textDump = (root) => root.textContent.replace(/\s+/g, " ").trim();

let unmount = null;
function mount() {
  const root = new FNode("div");
  root.className = "view";
  unmount = mountArchive(root);
  return root;
}
function clickLoadMore(root) {
  const btn = descendants(root).find((n) => n.tagName === "BUTTON" && n.dataset.axMore !== undefined);
  assert.ok(btn, "tlačidlo „Načítať ďalšie skupiny“ musí byť v zozname");
  btn.click();
}
function notices(root) { return nodesWithClass(root, "ax-notice"); }
function badBanners(root) { return nodesWithClass(root, "banner").filter((n) => n.classList.contains("bad")); }

afterEach(() => {
  if (unmount) { unmount(); unmount = null; }
  globalThis.document.body.textContent = "";
});

describe("Archív: hlásenie o obnove snímky nesmie prežiť zlyhané načítanie prvej strany", () => {
  it("po 410 a zlyhanej náhradnej prvej strane (503) nezostane hlásenie o zobrazenej prvej strane", async () => {
    const calls = installApi([
      respond(200, page([row("a"), row("b")], { total: 5, asOf: 1000, next: "snap1.cursor2" })),
      respond(410, { error: "snapshot_expired" }),
      respond(503, { error: "archive_unavailable" }),
    ]);
    const root = mount();
    await settle();

    clickLoadMore(root);
    await settle();

    // Náhradná prvá strana sa nenačítala: žiadny riadok, viditeľná chyba 503.
    assert.equal(nodesWithClass(root, "arb-row").length, 0, "po zlyhaní nesmie zostať riadok skupiny");
    assert.equal(badBanners(root).length, 1, "chybová hláška 503 musí zostať viditeľná");
    assert.match(textDump(root), /nedostupný/, "chybová hláška musí hovoriť o nedostupnosti");

    // Hlásenie „Zobrazuje sa prvá strana novej snímky“ tvrdí úspech, ktorý nenastal.
    assert.equal(
      notices(root).length,
      0,
      `po zlyhaní obnovy snímky nesmie zostať hlásenie o prvej strane: ${notices(root).map((n) => n.textContent).join(" | ")}`,
    );
    assert.equal(calls.length, 3, "žiadna ďalšia požiadavka po zlyhaní");
  });

  it("410 s úspešnou obnovou snímky zobrazí novú prvú stranu aj hlásenie o obnove", async () => {
    installApi([
      respond(200, page([row("a")], { total: 5, asOf: 1000, next: "snap1.cursor2" })),
      respond(410, { error: "snapshot_expired" }),
      respond(200, page([row("novy")], { total: 1, asOf: 2000 })),
    ]);
    const root = mount();
    await settle();

    clickLoadMore(root);
    await settle();

    assert.equal(nodesWithClass(root, "arb-row").length, 1, "prvá strana novej snímky musí mať riadok");
    assert.match(textDump(root), /novy/, "zobrazí sa riadok z novej snímky");
    assert.equal(badBanners(root).length, 0, "úspešná obnova nesmie ukázať chybu");
    const shown = notices(root);
    assert.equal(shown.length, 1, "úspešná obnova snímky si hlásenie ponechá");
    assert.match(shown[0].textContent, /Zobrazuje sa prvá strana novej snímky/);
  });

  it("zlyhané načítanie prvej strany ponúka viditeľné tlačidlo „Skúsiť znova“", async () => {
    installApi([
      respond(200, page([row("a")], { total: 5, asOf: 1000, next: "snap1.cursor2" })),
      respond(410, { error: "snapshot_expired" }),
      respond(503, { error: "archive_unavailable" }),
    ]);
    const root = mount();
    await settle();

    clickLoadMore(root);
    await settle();

    assert.equal(buttonsWithText(root, "Skúsiť znova").length, 1, "chyba musí ponúknuť opakovanie");
  });

  it("neskoršie obnovenie po chybe zobrazí riadky a odstráni chybovú hlášku", async () => {
    const calls = installApi([
      respond(200, page([row("a")], { total: 5, asOf: 1000, next: "snap1.cursor2" })),
      respond(410, { error: "snapshot_expired" }),
      respond(503, { error: "archive_unavailable" }),
      respond(200, page([row("ozdraveny")], { total: 2, asOf: 3000 })),
    ]);
    const root = mount();
    await settle();

    clickLoadMore(root);
    await settle();
    assert.equal(badBanners(root).length, 1);

    buttonsWithText(root, "Skúsiť znova")[0].click();
    await settle();

    assert.equal(calls.length, 4, "opakovanie pošle práve jednu požiadavku");
    assert.equal(badBanners(root).length, 0, "po úspešnom opakovaní chyba zmizne");
    assert.equal(nodesWithClass(root, "arb-row").length, 1);
    assert.match(textDump(root), /ozdraveny/);
  });

  it("po zlyhaní nevzniká slučka požiadaviek", async () => {
    const calls = installApi([
      respond(200, page([row("a")], { total: 5, asOf: 1000, next: "snap1.cursor2" })),
      respond(410, { error: "snapshot_expired" }),
      respond(503, { error: "archive_unavailable" }),
    ]);
    const root = mount();
    await settle();

    clickLoadMore(root);
    await settle();
    const afterFailure = calls.length;
    await settle(12);
    await new Promise((r) => setTimeout(r, 20));

    assert.equal(afterFailure, 3, "410 a zlyhaná prvá strana sú práve tri požiadavky");
    assert.equal(calls.length, afterFailure, "po chybe sa už nič neodosiela automaticky");
  });

  it("prechod do režimu Nedávne epizódy nepreberá hlásenie skupín", async () => {
    installApi([
      respond(200, page([row("a")], { total: 5, asOf: 1000 })),
      respond(200, { enabled: true, rows: [episode(7)], total: 1, next_cursor: null }),
    ]);
    const root = mount();
    await settle();

    buttonsWithText(root, "Nedávne epizódy")[0].click();
    await settle();

    assert.equal(badBanners(root).length, 0, "režim Nedávne bez chyby");
    assert.equal(notices(root).length, 0, "hlásenie o prvej strane patrí len režimu skupín");
    assert.match(textDump(root), /#7/, "zobrazí sa epizóda z Nedávnych");
  });
});
