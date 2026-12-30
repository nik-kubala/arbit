// Offline mountCatalogue: zmena stávkovky musí vyčistiť facety športu aj súťaže
// v tom istom kroku ako DOM selecty. Mock <select> sa správa ako prehliadač:
// výber prežije len kým existuje jeho option, po prestavaní možností sa vyberie
// prvý option a hodnota, ktorú žiadny option nemá, sa nezapíše.
import assert from "node:assert/strict";
import { test } from "node:test";
import { mountCatalogue } from "./catalogue.js";

class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.style = {}; this.attrs = {}; this.on = {};
    this._value = ""; this.hidden = false; this._text = undefined;
  }
  // Po každej zmene potomkov select drží len existujúcu možnosť, inak prvú.
  _reselect() {
    if (this.tag !== "select") return;
    const values = this.children.filter((c) => c instanceof Element).map((o) => o.value);
    if (!values.includes(this._value)) this._value = values[0] ?? "";
  }
  get value() { return this._value; }
  set value(v) {
    const s = String(v ?? "");
    this._value = this.tag === "select" && !this.children.some((c) => c instanceof Element && c.value === s) ? "" : s;
  }
  append(...kids) { this.children.push(...kids); this._reselect(); }
  replaceChildren(...kids) { this.children = kids; this._reselect(); }
  removeChild(kid) { this.children.splice(this.children.indexOf(kid), 1); this._reselect(); return kid; }
  get firstChild() { return this.children[0]; }
  get selectedIndex() { return this.children.findIndex((c) => c instanceof Element && c.value === this._value); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "value" && this.tag === "option") this._value = String(v); }
  addEventListener(ev, fn) { this.on[ev] = fn; }
  querySelectorAll(tag) { return this.children.flatMap((c) => c instanceof Element
    ? [...(c.tag === tag ? [c] : []), ...c.querySelectorAll(tag)] : []); }
  get textContent() { return this._text ?? this.children.map((c) => (c instanceof Element ? c.textContent : String(c?.text ?? ""))).join(""); }
  set textContent(v) { this._text = String(v); this.children = []; }
  remove() { this.removed = true; }
}

globalThis.Node = Element;
globalThis.document = { createElement: (tag) => new Element(tag), createTextNode: (s) => ({ text: String(s), nodeType: 3 }) };

// football aj Liga sú v oboch stromoch; Synottip ich má tiež, ale nikdy spolu.
const ev = (id, sport, comp) => ({ id, src: "prematch", name: `Ev ${id}`, sport, comp });
const TREES = {
  FortunaSK: { events: [ev("f1", "football", "Liga"), ev("f2", "tennis", "Pohár")] },
  NikeSK: { events: [ev("n1", "football", "Liga"), ev("n2", "tennis", "Pohár")] },
  Tipos: { events: [ev("t1", "tennis", "Pohár")] },
  Synottip: { events: [ev("s1", "football", "Open"), ev("s2", "hockey", "Liga")] },
};

const flush = () => new Promise((resolve) => setImmediate(resolve));
const ids = (root) => root.querySelectorAll("div").filter((n) => "data-cat-row" in n.attrs)
  .map((n) => n.attrs["data-fid"]).sort();

function setup() {
  const root = new Element("main"), calls = [];
  const fetchGet = (path) => {
    calls.push(path);
    if (path.startsWith("/api/odds?")) return Promise.resolve({ events: [] });
    return Promise.resolve(TREES[path.slice(path.indexOf("bk=") + 3)]);
  };
  mountCatalogue(root, { operator: true, bookmaker: "FortunaSK", fetchGet });
  const find = (tag, key) => root.querySelectorAll(tag).find((n) => `data-cat-${key}` in n.attrs);
  const h = {
    book: find("select", "book"), sport: find("select", "sport"), comp: find("select", "comp"),
    refresh: find("button", "refresh"),
    count: () => find("p", "count").textContent,
    empty: () => /Žiadny zápas v katalógu/.test(find("div", "tree").textContent),
    rows: () => ids(root),
    values: (sel) => sel.children.map((o) => o.value),
    trees: () => calls.filter((p) => p.startsWith("/api/tree?")),
    pick(sel, value) { sel.value = value; sel.on.change(); },
    async switchTo(bk) { h.book.value = bk; h.book.on.change(); await flush(); await flush(); },
    async reload() { h.refresh.on.click(); await flush(); await flush(); },
  };
  return h;
}

test("zmena stávkovky vyčistí šport, ktorý má aj cieľová stávkovka", async () => {
  const h = setup();
  await flush();
  h.pick(h.sport, "football");
  assert.deepEqual(h.rows(), ["f1"]);
  await h.switchTo("NikeSK");
  assert.equal(h.sport.value, "");
  assert.deepEqual(h.rows(), ["n1", "n2"]);
  assert.equal(h.count(), "Zápasy: 2 z 2");
  assert.deepEqual(h.trees(), ["/api/tree?bk=FortunaSK", "/api/tree?bk=NikeSK"]);
});

test("zmena stávkovky vyčistí súťaž, ktorú má aj cieľová stávkovka", async () => {
  const h = setup();
  await flush();
  h.pick(h.comp, "Liga");
  assert.deepEqual(h.rows(), ["f1"]);
  await h.switchTo("NikeSK");
  assert.equal(h.comp.value, "");
  assert.deepEqual(h.rows(), ["n1", "n2"]);
});

test("chýbajúca kombinácia šport+súťaž nezobrazí prázdny katalóg", async () => {
  const h = setup();
  await flush();
  h.pick(h.sport, "football");
  h.pick(h.comp, "Liga");
  assert.deepEqual(h.rows(), ["f1"]);
  await h.switchTo("Synottip");
  assert.equal(h.sport.value, "");
  assert.equal(h.comp.value, "");
  assert.deepEqual(h.rows(), ["s1", "s2"]);
  assert.equal(h.empty(), false);
});

test("Obnoviť na tej istej stávkovke výber zachová", async () => {
  const h = setup();
  await flush();
  h.pick(h.sport, "football");
  await h.reload();
  assert.equal(h.sport.value, "football");
  assert.deepEqual(h.rows(), ["f1"]);
  assert.equal(h.count(), "Zápasy: 1 z 2");
});

test("možnosti facetov po zmene opisujú len nový strom", async () => {
  const h = setup();
  await flush();
  h.pick(h.sport, "football");
  await h.switchTo("Synottip");
  assert.deepEqual(h.values(h.sport), ["", "football", "hockey"]);
  assert.deepEqual(h.values(h.comp), ["", "Liga", "Open"]);
});
