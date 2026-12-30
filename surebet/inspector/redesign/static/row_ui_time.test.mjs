// Node test času v riadku zoznamu: časový formátovač vzniká raz na synchronný prekres, nie raz na riadok.
// Deterministické: pevné epochy, orákulum s explicitnou zónou, žiadne meranie času, žiadna sieť, žiadny prehliadač.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fmt, timeFmt } from "./core.js";
import { rowCells } from "./row_ui.js";

// ---------------------------------------------------------------- mini-DOM (len pre rowCells)
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase(); this.nodeType = 1; this.childNodes = []; this.parentNode = null;
    this.className = ""; this._attrs = new Map(); this.dataset = {};
    const attrs = this._attrs;
    this.style = { setProperty: (k, v) => attrs.set(k, String(v)), getPropertyValue: (k) => attrs.get(k) || "" };
    this.classList = { add: (...cs) => { this.className = [this.className, ...cs].join(" ").trim(); } };
  }
  append(...kids) {
    for (const k of kids.flat(Infinity)) {
      if (k == null || k === false) continue;
      if (k instanceof El) this.childNodes.push(k); else this.childNodes.push(String(k));
    }
  }
  setAttribute(k, v) { this._attrs.set(String(k), String(v)); if (k === "class") this.className = String(v); }
  appendChild(n) { this.append(n); return n; }
  addEventListener() {}
  get textContent() { return this.childNodes.map((c) => (c instanceof El ? c.textContent : c)).join(""); }
  spans(cls, out = []) {
    if (String(this.className).split(/\s+/).includes(cls)) out.push(this);
    for (const c of this.childNodes) if (c instanceof El) c.spans(cls, out);
    return out;
  }
}
globalThis.Node = El;
globalThis.document = { createElement: (t) => new El(t), createElementNS: (_n, t) => new El(t), createTextNode: (s) => String(s) };

// ---------------------------------------------------------------- počítadlo konštrukcií
const RealDTF = Intl.DateTimeFormat;
let built = 0, calls = 0;
Intl.DateTimeFormat = class extends RealDTF { constructor(...a) { super(...a); built += 1; } };
const realTlts = Date.prototype.toLocaleTimeString;
Date.prototype.toLocaleTimeString = function (...a) { calls += 1; return realTlts.apply(this, a); };
const counts = () => ({ built, calls, total: built + calls });
const reset = () => { built = 0; calls = 0; };

// ---------------------------------------------------------------- fixture a prekres
const OPTS = { now: 1_790_000_000, ageText: "3 min", ageTitle: "Čas od nájdenia", badges: [], market: "Víťaz zápasu" };
const leg = (book, price, outcome) => ({ book, price, outcome, selection_name: outcome === "home" ? "Domáci" : "Hostia" });
const row = (start, i = 0) => ({
  key: `k${i}`, profit: 2.5,
  event: { start, sport: "football", home: `Domáci ${i}`, away: `Hostia ${i}`, league: "Liga" },
  legs: [leg("fortuna", 2.1, "home"), leg("tipsport", 2.2, "away")],
});
// Rovnaké poradie ako `paintList()` v arbitrage.js: jeden formátovač na celý synchronný render zoznamu.
const paint = (rows) => {
  const timeOf = timeFmt();
  return rows.map((r) => rowCells(r, { ...OPTS, timeFmt: timeOf }));
};
const shownTime = (cell) => cell[1].spans("c-when")[1].textContent;
const oracle = (ts) => new RealDTF("sk-SK", { hour: "2-digit", minute: "2-digit",
  timeZone: new RealDTF().resolvedOptions().timeZone }).format(new Date(ts * 1000));

// Stabilný okamih, jarná diera a jesenný fold 2026, zima, leto.
const EPOCHS = [1_790_000_000, 1_774_744_200, 1_774_748_000, 1_793_165_400, 1_793_169_000, 1_795_000_000];

test("formátovač vzniká raz na prekres, nie na riadok", () => {
  reset();
  const timeOf = timeFmt();
  assert.equal(counts().total, 1, "jeden formátovač na prekres");
  for (const n of [50, 200]) {
    reset();
    const cells = Array.from({ length: n }, (_, i) => row(EPOCHS[i % EPOCHS.length], i))
      .map((r) => rowCells(r, { ...OPTS, timeFmt: timeOf }));
    assert.equal(counts().total, 0, `žiadna konštrukcia pre ${n} riadkov`);
    assert.equal(cells.length, n);
  }
});

test("fmt.time mimo prekresu konštruuje (žiadna trvalá cache)", () => {
  reset();
  for (const ts of EPOCHS.slice(0, 3)) fmt.time(ts);
  assert.equal(counts().total, 3);
});

test("rendered čas sedí s orákulom v aktuálnej zóne, vrátane DST hrán", () => {
  const cells = paint(EPOCHS.map((ts, i) => row(ts, i)));
  assert.deepEqual(cells.map(shownTime), EPOCHS.map(oracle));
  for (const ts of EPOCHS) assert.equal(timeFmt()(ts), fmt.time(ts), `parita pre ${ts}`);
});

// |ts*1000| mimo rozsah Date (±8.64e15) alebo nekonečný súčin: `Intl.DateTimeFormat.format()` hádže
// RangeError, kým baseline `fmt.time` (toLocaleTimeString) vracia presne „Invalid Date“. Riadok zoznamu
// sa musí vykresliť s baseline textom, nie zhodiť celý prekres v `paintList()`.
test("konečný čas mimo rozsah Date drží baseline „Invalid Date“ a nehádže", () => {
  const beyond = [1e13, -1e13, 8.64e12 + 1, -(8.64e12 + 1), 1e308, -1e308, Number.MAX_VALUE, -Number.MAX_VALUE];
  // Hranica rozsahu Date je ešte platná – assertion má zuby.
  assert.notEqual(timeFmt()(8.64e12), "Invalid Date", "hranica 8.64e12 zostáva platná");
  for (const ts of beyond) {
    assert.equal(fmt.time(ts), "Invalid Date", `baseline fmt.time pre ${ts}`);
    assert.equal(timeFmt()(ts), fmt.time(ts), `timeFmt parita s baseline pre ${ts}`);
    const cell = rowCells(row(ts), { ...OPTS, timeFmt: timeFmt() });
    assert.equal(cell[1].spans("c-when")[1].textContent, "Invalid Date", `vykreslený riadok pre ${ts}`);
  }
});

test("fallback neplatných vstupov zostáva „–“ a prázdny čas riadku", () => {
  const invalids = [null, undefined, NaN, Infinity, -Infinity, "1780000000", {}, [], true];
  for (const v of invalids) {
    assert.equal(timeFmt()(v), "–");
    assert.equal(fmt.time(v), "–");
    const cell = rowCells(row(v), { ...OPTS, timeFmt: timeFmt() });
    assert.equal(cell[1].spans("c-when")[0].textContent, "—");
    assert.equal(cell[1].spans("c-when")[1].textContent, "");
  }
});
