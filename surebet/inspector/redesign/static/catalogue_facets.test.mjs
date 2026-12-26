// Offline mountCatalogue: sledujeme uzly možností a výsledky po udalostiach.
import assert from "node:assert/strict";
import { test } from "node:test";
import { mountCatalogue } from "./catalogue.js";

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.value = ""; this.attrs = {}; this.on = {}; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  removeChild(kid) { this.children.splice(this.children.indexOf(kid), 1); }
  get firstChild() { return this.children[0]; }
  get selectedIndex() { return this.children.findIndex(c => c.value === this.value); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "value") this.value = v; }
  addEventListener(ev, fn) { this.on[ev] = fn; }
  querySelectorAll(tag) { return this.children.flatMap(c => c instanceof Element
    ? [...(c.tag === tag ? [c] : []), ...c.querySelectorAll(tag)] : []); }
}
globalThis.Node = Element;
globalThis.document = { createElement: tag => new Element(tag), createTextNode: s => s };

const a = { id: "1", src: "prematch", name: "Žilina", sport: "football", comp: "Liga" };
const b = { id: "2", src: "prematch", name: "Iný", sport: "tennis", comp: "Pohár" };
const values = sel => sel.children.map(o => o.value);
const defaults = sel => sel.children.filter(o => "selected" in o.attrs).map(o => o.value);

function setup() {
  const root = new Element("main"), pending = [];
  mountCatalogue(root, { operator: true, fetchGet: path => path.startsWith("/api/odds?")
    ? Promise.resolve({ events: [] }) : new Promise(resolve => pending.push(resolve)) });
  const find = (tag, key) => root.querySelectorAll(tag).find(n => `data-cat-${key}` in n.attrs);
  return {
    pending, sport: find("select", "sport"), comp: find("select", "comp"),
    refresh: find("button", "refresh").on.click,
    search(text) { const i = find("input", "search"); i.value = text; i.on.input(); },
    ids: () => root.querySelectorAll("div").filter(n => "data-cat-row" in n.attrs).map(n => n.attrs["data-fid"]),
  };
}

test("typing filters rows without replacing either set of options", async () => {
  const { pending, sport, comp, search, ids } = setup();
  pending.shift()({ events: [a, b] });
  await Promise.resolve();
  assert.deepEqual(values(sport), ["", "football", "tennis"]);
  assert.deepEqual(values(comp), ["", "Liga", "Pohár"]);
  const before = [...sport.children, ...comp.children];
  search("ŽIL");
  assert.deepEqual(ids(), ["1"]);
  search("xyz");
  assert.deepEqual(ids(), []);
  const after = [...sport.children, ...comp.children];
  assert.equal(after.length, before.length);
  assert.ok(after.every((o, i) => o === before[i]));

  comp.value = "Pohár";
  comp.on.change();
  search("");
  assert.deepEqual(ids(), ["2"]);
  assert.deepEqual(defaults(comp), ["Pohár"]);
  comp.value = ""; // Zmena bez udalosti change musí platiť pri nasledujúcom prekreslení.
  sport.value = "football";
  search("Žilina");
  assert.deepEqual(defaults(comp), []);
  assert.deepEqual(defaults(sport), ["football"]);
  assert.deepEqual(ids(), ["1"]);
});

test("each accepted tree refreshes the options; a late response cannot restore them", async () => {
  const { pending, sport, comp, refresh, ids } = setup();
  pending.shift()({ events: [a, b] });
  await Promise.resolve();
  comp.value = "Liga";
  comp.on.change();
  const old = refresh(), latest = refresh();
  const [late, current] = pending.splice(0);
  current({ events: [a, { ...b, comp: "Open" }] });
  await latest;
  late({ events: [b] });
  await old;
  assert.deepEqual(values(comp), ["", "Liga", "Open"]);
  assert.equal(comp.value, "Liga");
  assert.deepEqual(ids(), ["1"]);
  const empty = refresh();
  pending.shift()({ events: [] });
  await empty;
  assert.deepEqual(values(sport), [""]);
  assert.deepEqual(values(comp), [""]);
  assert.equal(comp.value, "");
  assert.deepEqual(ids(), []);
});
