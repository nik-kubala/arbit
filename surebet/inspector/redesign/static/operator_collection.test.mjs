// Node test čistej logiky operator_collection (bez DOM/siete). Spustenie:
//   node surebet/inspector/redesign/static/operator_collection.test.mjs
import assert from "node:assert/strict";
import {
  actionAllowed,
  actionLabel,
  buildCollectionBody,
  COLLECTION_SOURCES,
  collectionSourceKeys,
  confirmText,
  globalActionFlags,
  guardReady,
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
