// Offline regresné testy formátovania veku v redesign UI (`core.js` → `fmt.age`, `fmt.ago`).
// Kontrakt: sekundový bucket má rozsah `< 60 s`, takže nesmie vypísať „60 s“; zaokrúhľuje sa
// najprv na celé sekundy a až potom sa vyberá jednotka — rovnako ako kanonický
// `SurebetFreshness.formatAge` (`59,6 s` → minúty).
// Spustenie: node --test surebet/inspector/redesign/static/core_age.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fmt } from "./core.js";

const require = createRequire(import.meta.url);
const canonical = require("../../static/freshness.js");

/** Jednotka, v ktorej je text vyjadrený — jediné miesto, kde sa dá overiť, že text neopustil svoj rozsah. */
function unitOf(text) {
  if (text.includes(" d ")) return "day";
  if (text.includes(" h")) return "hour";
  if (text.endsWith(" min")) return "min";
  if (text.endsWith(" s")) return "sec";
  return "?";
}

test("A1 sekundový bucket nikdy nevypíše 60 s ani viac", () => {
  const outOfRange = [];
  for (let i = 0; i < 600; i += 1) {
    const sec = i / 10;
    const text = fmt.age(sec);
    const value = Number(/(\d+) s$/.exec(text)?.[1]);
    if (Number.isFinite(value) && value >= 60) outOfRange.push({ sec, text });
  }
  assert.deepEqual(outOfRange, [], "sekundový bucket musí ostať pod 60 s");
});

test("A2 hranica 59,5–59,99 s prejde do minút, nie na „60 s“", () => {
  for (const sec of [59.5, 59.6, 59.9, 59.99]) {
    const text = fmt.age(sec);
    assert.equal(text, "1 min", `${sec} s musí byť v minútovom bucketi`);
    assert.equal(unitOf(text), "min", `${sec} s nesmie ostať v sekundovej jednotke`);
  }
});

test("A3 rovnaká jednotka ako kanonický SurebetFreshness.formatAge na hranici", () => {
  assert.equal(canonical.formatAge(59.6), "1 m", "kanonický formátovač je na hranici minútový");
  assert.equal(canonical.formatAge(59.4), "59 s", "kanonický formátovač pod hranicou: sekundy");
  for (const sec of [59.5, 59.6, 59.99]) {
    assert.equal(unitOf(fmt.age(sec)), "min", `redesign ${sec} s musí byť v minútach ako kanonický formátovač`);
  }
  assert.equal(unitOf(fmt.age(59.4)), "sec", "pod hranicou ostávajú sekundy");
});

test("A4 presné hranice bucketov po zaokrúhlení", () => {
  assert.deepEqual(
    [0, 0.5, 10.5, 30, 59, 59.4].map((s) => fmt.age(s)),
    ["0 s", "1 s", "11 s", "30 s", "59 s", "59 s"]);
  assert.deepEqual([60, 61, 119.4, 119.5, 120].map((s) => fmt.age(s)),
    ["1 min", "1 min", "1 min", "2 min", "2 min"]);
  assert.deepEqual([3599, 3599.5, 3600, 3660, 3719.5].map((s) => fmt.age(s)),
    ["59 min", "1 h", "1 h", "1 h 1 min", "1 h 2 min"]);
  assert.deepEqual([86399, 86399.5, 86400, 90000].map((s) => fmt.age(s)),
    ["23 h 59 min", "1 d 0 h", "1 d 0 h", "1 d 1 h"]);
});

test("A5 neplatné a záporné vstupy vrátia pomlčku", () => {
  for (const v of [null, undefined, NaN, Infinity, -Infinity, -1, -0.4, "60", {}]) {
    assert.equal(fmt.age(v), "–", `fmt.age(${String(v)}) musí byť „–“`);
  }
});

test("A6 fmt.ago dedí opravenú hranicu", () => {
  assert.equal(fmt.ago(59.6), "pred 1 min", "pred 59,6 s musí byť minútový label");
  assert.equal(fmt.ago(59.4), "pred 59 s", "pred 59,4 s ostáva v sekundách");
});
