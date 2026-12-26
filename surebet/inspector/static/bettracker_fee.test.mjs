// Node testy: poplatok F v zápise platby a v potvrdení pôvodného tiketu.
// Spustenie: node --test surebet/inspector/static/bettracker_fee.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

const source = readFileSync(new URL("./bettracker.js", import.meta.url), "utf8");

class Element {
  constructor(value = "", dataset = {}) {
    Object.assign(this, { value, dataset, attrs: {}, handlers: {}, focused: 0, hidden: false, textContent: "", innerHTML: "" });
  }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  focus() { this.focused += 1; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

function load() {
  const byId = {}, bySelector = {}, sent = [], posts = [];
  const document = {
    getElementById: (id) => byId[id] ?? null,
    querySelector: (selector) => bySelector[selector] ??= new Element(),
    querySelectorAll: () => [],
    addEventListener() {},
    body: new Element(),
  };
  const context = createContext({
    document, posts, location: { hash: "", pathname: "/", search: "" }, history: {}, console, Intl, URLSearchParams,
    setTimeout, clearTimeout, setInterval() {}, clearInterval() {}, CSS: { escape: String },
    addEventListener() {}, fetch: async (...args) => { posts.push(args); throw new Error("sieť je v teste zakázaná"); },
  });
  context.window = context;
  runInContext(source + "\n;globalThis.__state = S;", context);
  // Hranica testu: všetko pred odoslaním príkazu je skutočný kód formulára.
  context.sendCommand = async (action, data) => { sent.push([action, structuredClone(data)]); return null; };
  context.dt = () => 1_800_000_000_000_000;
  context.readEvidence = () => ({ type: "account_history", ref: "SYNTH", at_us: 1 });
  context.__state.accounts.set("acc", { id: "acc", book: "tipos", alias: "test", currency: "EUR", scale: 2 });
  return { context, byId, bySelector, sent, posts, banner: () => bySelector["#banner"].textContent };
}

async function submitCredit(fee) {
  const app = load();
  app.context.__state.op = { id: "op1", tickets: [{ id: "t1", account: "acc" }] };
  for (const [id, value] of Object.entries({ seq: "5", cost: "18", gross: "20", fee })) {
    app.byId[`cred-${id}-t1`] = new Element(value);
  }
  const form = new Element("", { form: "credit", ticket: "t1", op: "op1" });
  await app.context.onTicketForm({ preventDefault() {}, target: form });
  return { ...app, fields: [app.byId["cred-fee-t1"]] };
}

async function submitLegacy(fees) {
  const app = load();
  const form = new Element("", { form: "legacy_confirm", ticket: "t1" });
  const cells = { fee: fees.map((fee) => new Element(fee)) };
  cells.cost = fees.map((_, idx) => Object.assign(new Element("18", { lgcCost: String(idx) }), { closest: () => form }));
  cells.gross = fees.map(() => new Element("20"));
  cells.dec = fees.map(() => new Element("1"));
  form.querySelector = (selector) => {
    const [, name, idx] = selector.match(/^\[data-lgc-(\w+)="(\d+)"\]$/);
    return cells[name][Number(idx)];
  };
  const slot = new Element();
  slot.querySelectorAll = (selector) => selector === "[data-form='legacy_confirm']" ? [form]
    : selector === "[data-lgc-cost]" ? cells.cost : [];
  app.bySelector["#legacy-slot"] = slot;
  for (const [id, value] of Object.entries({ ext: "EXT", minor: "18", odds: "2" })) {
    app.byId[`lg-${id}-t1`] = new Element(value);
  }
  app.context.renderLegacyForms([{ id: "t1", account: "acc", version: 1, op_version: 1 }]);
  await form.handlers.submit({ preventDefault() {} });
  return { ...app, fields: cells.fee };
}

const INVALID = ["abc", "1,2,3", "0,505", "-1", "1 €"];

function assertBlocked({ sent, posts, fields, banner }, badIndexes, label) {
  assert.deepEqual(sent, [], `${label}: príkaz sa nesmie odoslať`);
  assert.deepEqual(posts, [], `${label}: žiadny POST`);
  assert.match(banner(), /[Pp]oplat/, label);
  fields.forEach((field, idx) =>
    assert.equal(field.attrs["aria-invalid"], badIndexes.includes(idx) ? "true" : undefined, `${label}: pole ${idx}`));
  assert.equal(fields[badIndexes[0]].focused, 1, `${label}: fokus na prvom chybnom poli`);
}

test("platba: neplatný poplatok zastaví zápis a označí pole", async () => {
  for (const fee of INVALID) assertBlocked(await submitCredit(fee), [0], fee);
});

test("platba: prázdny poplatok a výslovná nula sú 0, platná suma ostáva presná", async () => {
  for (const [fee, minor] of [["", 0], ["  ", 0], ["0", 0], ["0,00", 0], ["1,25", 125]]) {
    const { sent, fields } = await submitCredit(fee);
    assert.equal(sent.length, 1, fee);
    assert.equal(sent[0][0], "credit");
    assert.equal(sent[0][1].fee_minor, minor, fee);
    assert.equal(fields[0].attrs["aria-invalid"], undefined);
  }
});

test("pôvodný tiket: jeden neplatný riadok zastaví celé odoslanie", async () => {
  for (const fee of INVALID) assertBlocked(await submitLegacy(["0", fee, "1,25"]), [1], fee);
  assertBlocked(await submitLegacy(["x", "0", "y"]), [0, 2], "dva chybné riadky");
});

test("pôvodný tiket: prázdny, nulový a platný poplatok prejdú spolu", async () => {
  const { sent } = await submitLegacy(["", "0", "1,25"]);
  assert.equal(sent.length, 1);
  assert.equal(sent[0][0], "legacy_confirm");
  assert.deepEqual(sent[0][1].credits.map((credit) => credit.fee_minor), [0, 0, 125]);
});
