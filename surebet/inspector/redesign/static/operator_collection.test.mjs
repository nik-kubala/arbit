// Node test logiky operator_collection a syntetického DOM bez siete. Spustenie:
//   node surebet/inspector/redesign/static/operator_collection.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { fmt } from "./core.js";
import {
  actionAllowed,
  actionLabel,
  buildCollectionBody,
  COLLECTION_SOURCES,
  collectionSourceKeys,
  confirmText,
  globalActionFlags,
  guardReady,
  mountOperatorCollection,
  otherBrowserBlocked,
  sourceActionFlags,
} from "./operator_collection.js";

const guardOn = { state: "active", approved: true };
const guardOff = { state: "failed", approved: false };

// 1) poradie zdrojov: klasické poradie, neznáme zdroje na konci v poradí servera
assert.deepEqual(
  collectionSourceKeys({ tipsport: {}, fortuna: {}, extra: {}, nike: {} }),
  ["fortuna", "nike", "tipsport", "extra"]);
assert.deepEqual(collectionSourceKeys(null), []);
assert.deepEqual(collectionSourceKeys({}), []);
assert.deepEqual(COLLECTION_SOURCES, ["fortuna", "tipos", "nike", "synottip", "stake", "tipsport"]);

// 2) guard readiness a allowed_actions
assert.equal(guardReady({ guard: guardOn }), true);
assert.equal(guardReady({ guard: guardOff }), false);
assert.equal(guardReady({ guard: { state: "active", approved: false } }), false);
assert.equal(guardReady(null), false);
assert.equal(actionAllowed({ allowed_actions: ["start"] }, "start"), true);
assert.equal(actionAllowed({ allowed_actions: ["start"] }, "stop"), false);
assert.equal(actionAllowed({}, "stop"), true); // server zatiaľ neposiela → kontrakt/stav
assert.equal(actionAllowed(null, "start"), false);

// 3) flagy akcií per zdroj
const base = {
  guard: guardOn,
  sources: {
    fortuna: { enabled: true, running: false, restriction: null },
    nike: { enabled: true, running: true, restriction: null },
    tipos: { enabled: false, running: false, restriction: null },
    stake: { enabled: true, running: false, restriction: { kind: "upstream", incident: "inc-1" } },
  },
};
assert.deepEqual(sourceActionFlags(base, "fortuna"), { start: true, stop: false, reviewOpen: false });
assert.deepEqual(sourceActionFlags(base, "nike"), { start: false, stop: true, reviewOpen: false });
assert.deepEqual(sourceActionFlags(base, "tipos"), { start: false, stop: false, reviewOpen: false });
assert.deepEqual(sourceActionFlags(base, "stake"), { start: false, stop: false, reviewOpen: true });
assert.deepEqual(sourceActionFlags(base, "missing"), { start: false, stop: false, reviewOpen: false });
// Bez guardu sa štart neponúka, zastavenie áno (klasika).
assert.equal(sourceActionFlags({ ...base, guard: guardOff }, "fortuna").start, false);
assert.equal(sourceActionFlags({ ...base, guard: guardOff }, "nike").stop, true);
// running === null (neznámy) → stop sa ponúka, štart nie (rovnako ako klasika).
assert.equal(sourceActionFlags(
  { guard: guardOn, sources: { fortuna: { enabled: true, running: null } } }, "fortuna").stop, true);
assert.equal(sourceActionFlags(
  { guard: guardOn, sources: { fortuna: { enabled: true, running: null } } }, "fortuna").start, false);

// 4) globálne akcie
assert.deepEqual(globalActionFlags(base), { start_all: true, stop_all: true });
assert.equal(globalActionFlags({ ...base, guard: guardOff }).start_all, false);
assert.equal(globalActionFlags({
  guard: guardOn,
  sources: { fortuna: { enabled: true, restriction: { incident: "x" } } },
}).start_all, false);
assert.equal(globalActionFlags({ ...base, allowed_actions: ["start"] }).stop_all, false);

// 5) cold-start blok prehliadačových zdrojov (rovnaká podmienka ako klasika)
assert.equal(otherBrowserBlocked({
  other_browser_sites: ["other"],
  sources: { fortuna: { unit_state: "inactive" }, stake: { unit_state: "inactive" } },
}), true);
assert.equal(otherBrowserBlocked({
  other_browser_sites: ["other"],
  sources: { fortuna: { unit_state: "inactive" }, stake: { unit_state: "active" } },
}), false);
assert.equal(otherBrowserBlocked({ sources: { fortuna: { unit_state: "inactive" } } }), false);

// 6) popisky a potvrdzovací text (verbatim z klasiky)
assert.equal(actionLabel("start", "fortuna"), "Spustenie zdroja fortuna");
assert.equal(actionLabel("start_all"), "Spustenie všetkých zdrojov");
assert.equal(actionLabel("recover", "nike"), "Obnova zdroja nike");
assert.match(confirmText({ action: "stop_all" }), /všetky zdroje/);
assert.match(confirmText({ action: "review", source: "tipos" }), /marker sa neodstráni/);
assert.match(confirmText({ action: "recover", source: "tipos" }), /surebetctl resume/);

// 7) presné telo POST-u: kľúče podľa brokera, nič navyše
assert.deepEqual(buildCollectionBody({ action: "start", source: "fortuna" }).body,
  { action: "start", source: "fortuna", confirm: true });
assert.deepEqual(buildCollectionBody({ action: "stop_all", source: null }).body,
  { action: "stop_all", confirm: true });
assert.deepEqual(
  buildCollectionBody({ action: "review", source: "nike", incident: "inc-9" },
    { evidence: "  skontrolované cez SSH, prístup OK  ", incident: "inc-9", restriction: { incident: "inc-9" } }).body,
  { action: "review", source: "nike", confirm: true, incident: "inc-9", evidence: "skontrolované cez SSH, prístup OK" });
// incident sa doplní z obmedzenia, keď ho operátor nezmenil (klasika).
assert.deepEqual(
  buildCollectionBody({ action: "review", source: "stake", incident: "inc-7" },
    { evidence: "dôkaz s dĺžkou nad dvanásť", restriction: { incident: "inc-7" } }).body.incident,
  "inc-7");

// 8) validácie review/recover ako v klasike
assert.match(buildCollectionBody({ action: "review", source: "nike" },
  { evidence: "krátke", incident: "i" }).error, /12–500/);
assert.match(buildCollectionBody({ action: "review", source: "nike" },
  { evidence: "dosť dlhý dôkaz tu", incident: "" }).error, /incident/);
assert.match(buildCollectionBody({ action: "recover", source: "nike" }, {}).error, /incident/);
assert.deepEqual(
  buildCollectionBody({ action: "recover", source: "nike", incident: "inc-3" },
    { restriction: { incident: "inc-3" } }).body,
  { action: "recover", source: "nike", confirm: true, incident: "inc-3" });

// Obnova stavu medzi otvorením a potvrdením nesmie prehodiť súhlas na iný incident.
for (const action of ["recover", "review"]) {
  const pending = { action, source: "nike", incident: "old" };
  for (const restriction of [null, { incident: "new" }]) {
    const result = buildCollectionBody(pending, { restriction, evidence: "Overené pre pôvodný incident" });
    assert.ok(result.error && !result.body);
  }
}

console.log("operator_collection.test.mjs OK");

class Element extends EventTarget {
  constructor(tag) {
    super();
    Object.assign(this, { tag, childNodes: [], style: { setProperty() {} } });
  }
  append(...nodes) { this.childNodes.push(...nodes); }
  appendChild(node) { this.append(node); }
  replaceChildren(...nodes) { this.childNodes = nodes; }
  setAttribute() {}
  remove() { this.replaceChildren(); }
  get text() { return this.childNodes.map(n => n.text ?? n).join(""); }
  button(label) {
    if (this.tag === "button" && this.text === label) return this;
    return this.childNodes.map(n => n.button?.(label)).find(Boolean);
  }
  click() { this.dispatchEvent(new Event("click")); }
}

const epoch = 1798761600;
const body = { ...base, guard: { ...guardOn, last_stop_reason: "private_marker", last_stop_at: epoch - 60 },
  sources: { ...base.sources, stake: { ...base.sources.stake, recovery: { allowed: true } } } };

function panel(t) {
  const root = new Element("main"), gets = [], writes = [], timers = new Map();
  let time = epoch * 1000, poll;
  const replacements = {
    Node: Element, location: { protocol: "https:", origin: "https://synthetic.invalid" },
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: s => s },
    setInterval(fn) { poll = fn; return fn; }, clearInterval() { poll = null; },
    setTimeout(fn, delay) { timers.set(fn, time + delay); return fn; }, clearTimeout(fn) { timers.delete(fn); },
  };
  const original = Object.fromEntries(Object.keys(replacements).map(k => [k, globalThis[k]]));
  Object.assign(globalThis, replacements);
  const now = Date.now;
  Date.now = () => time;
  const close = mountOperatorCollection(root, { operator: true, fetchImpl: (_, opts) => new Promise(resolve => {
    if (opts.method !== "GET") { writes.push(opts.method); return; }
    gets.push(async (data = body, status = 200) => {
      resolve({ status, json: async () => data });
      await new Promise(done => setImmediate(done));
    });
  }) });
  t.after(() => {
    close();
    Date.now = now;
    Object.assign(globalThis, original);
    assert.equal(timers.size, 0);
    assert.equal(writes.length, 0);
  });
  return { root, gets, poll, advance(ms, run = true) {
    time += ms;
    if (run) for (const [fn, at] of timers) if (at <= time) { timers.delete(fn); fn(); }
  } };
}

test("STOP uses only a numeric historical time and known state labels", async t => {
  const x = panel(t);
  await x.gets[0]();
  assert.ok(x.root.text.includes("STOP " + fmt.dateTime(epoch - 60)));
  assert.ok(!x.root.text.includes("private_marker"));
  for (const last_stop_at of ["private_marker", epoch + 1, 0, -1]) {
    x.poll();
    await x.gets.at(-1)({ ...body, guard: { state: "private_marker", last_stop_at } });
    assert.ok(!x.root.text.includes("private_marker"));
    assert.ok(x.root.text.includes("STOP neznámy"));
  }
});

test("expiry during a stalled refresh removes starts, recovery and confirmation, keeping STOP", async t => {
  const x = panel(t);
  await x.gets[0]();
  x.root.button("Obnova…").click();
  x.root.button("Pokus o obnovu…").click();
  x.advance(5000);
  x.poll();
  x.advance(15000);
  assert.ok(x.root.button("Potvrdiť") && x.root.button("Spustiť") && x.root.button("Spustiť dostupné zdroje"));
  x.advance(1);
  assert.ok(!x.root.text.includes("schválený: áno"));
  for (const label of ["Spustiť", "Spustiť dostupné zdroje", "Pokus o obnovu…", "Potvrdiť"])
    assert.ok(!x.root.button(label));
  assert.ok(x.root.button("Zastaviť všetko") && x.root.button("Zastaviť"));
});

test("delayed GET cannot reset the lifetime at receipt", async t => {
  const x = panel(t);
  x.advance(21000);
  await x.gets[0]();
  assert.ok(!x.root.button("Spustiť") && !x.root.text.includes("schválený: áno"));
});

test("confirmation rechecks time even before a delayed timer can run", async t => {
  const x = panel(t);
  await x.gets[0]();
  x.root.button("Spustiť dostupné zdroje").click();
  x.advance(21000, false);
  x.root.button("Potvrdiť").click();
  assert.ok(!x.root.button("Potvrdiť"));
});

test("a fresh poll after a gap requires a new confirmation", async t => {
  const x = panel(t);
  await x.gets[0]();
  x.root.button("Spustiť").click();
  x.advance(5000);
  x.poll();
  x.advance(16000, false);
  await x.gets[1]();
  assert.ok(x.root.button("Spustiť") && !x.root.button("Potvrdiť"));
});

for (const status of [200, 503, 403]) {
  test(`refresh removes outstanding start after denial or unavailability (${status})`, async t => {
    const x = panel(t);
    await x.gets[0]();
    x.root.button("Spustiť").click();
    assert.ok(x.root.button("Potvrdiť"));
    x.poll();
    await x.gets[1]({ ...body, guard: guardOff }, status);
    assert.ok(!x.root.button("Potvrdiť") && !x.root.button("Spustiť"));
    assert.equal(!!x.root.button("Zastaviť všetko"), status !== 403);
    x.poll();
    await x.gets[2]();
    assert.ok(x.root.button("Spustiť") && !x.root.button("Potvrdiť"));
  });
}
