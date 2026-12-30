// node surebet/inspector/redesign/static/arbitrage_model.test.mjs
import assert from "node:assert/strict";
import { applyFilters, sortRows, pickInitial, warnings, settlementLabel, parseEur, DEFAULT_FILTERS, sportCounts } from "./arbitrage_model.js";

const NOW = 1_800_000_000;
const row = (key, o = {}) => ({
  key, profit: 1, actionable: true, identity_verified: true, settlement_status: "compatible", market: "h2h",
  event: { sport: "football", start: NOW + 3600 }, active_since: NOW - 100, max_age: 120,
  legs: [{ book: "fortuna", bookmaker: "Fortuna", quote_age_sec: 5 }, { book: "tipos", bookmaker: "Tipos", quote_age_sec: 8 }], ...o,
});
const rows = [
  row("a", { profit: 1.5 }),
  row("b", { profit: 3, actionable: false, identity_verified: false, active_since: NOW - 900 }),
  row("c", { profit: 2.2, event: { sport: "tennis", start: NOW + 86400 * 3 }, legs: [{ book: "stake" }, { book: "nike" }].map((l) => ({ ...l, quote_age_sec: 1 })) }),
  row("d", { profit: -0.3 }),
];
const f = (o) => ({ ...DEFAULT_FILTERS, ...o });
const keys = (xs) => xs.map((r) => r.key).join("");

// bookmaker filter: riadok prejde len ak sú zapnuté VŠETKY jeho stávkovky
assert.equal(keys(applyFilters(rows, f({ offBooks: ["tipos"] }), NOW)), "c");
assert.equal(keys(applyFilters(rows, f({ sports: ["tennis"] }), NOW)), "c");
// ROI od/do vrátane záporného
assert.equal(keys(applyFilters(rows, f({ roiMin: "2" }), NOW)), "bc");
assert.equal(keys(applyFilters(rows, f({ roiMax: "1.5" }), NOW)), "ad");
// čas začiatku
assert.equal(keys(applyFilters(rows, f({ start: "24h" }), NOW)), "abd");
// zoradenie, remízy sa lámu ROI-om
assert.equal(keys(sortRows(rows, "roi", NOW)), "bcad");
assert.equal(keys(sortRows(rows, "newest", NOW)), "cadb");
assert.equal(keys(sortRows(rows, "longest", NOW)), "bcad");
// automatický výber: najvyššie ROI medzi použiteľnými (b má vyššie ROI, ale nie je použiteľná)
assert.equal(pickInitial(rows).key, "c");
assert.equal(pickInitial([rows[1]]).key, "b");
assert.equal(pickInitial([]), null);
assert.deepEqual(sportCounts(rows), [["football", 3], ["tennis", 1]]);

// varovania: neoverená zhoda, zastaraný kurz, rozdielne názvy – nikdy ticho
const w = warnings(row("x", { actionable: false, identity_verified: false,
  legs: [{ book: "fortuna", bookmaker: "Fortuna", quote_age_sec: 400, name_similarity: { home: 60, away: 90 } }, { book: "tipos", bookmaker: "Tipos", quote_age_sec: 3 }] }), NOW).map((x) => x.id);
for (const id of ["identity", "names", "stale"]) assert.ok(w.includes(id), id);
assert.deepEqual(warnings(rows[0], NOW), []);

const tennis = row("tennis", {
  event: { sport: "tennis" }, live: false, settlement: "verified",
  settlement_tiers: { completed: "verified", postponement: "unverified" },
  settlement_warning: "Skreč a nenastúpenie", settlement_warning_reason: "minimálne trvanie",
});
const exception = warnings(tennis, NOW).find(x => x.id === "settlement");
assert.equal(exception?.level, "warn");
assert.match(exception.text, /Skreč.*minimálne trvanie/);
assert.match(settlementLabel(tennis), /riadne dohranie.*skreč/i);
assert.equal(settlementLabel(rows[0]), "Zhodné pravidlá");
const conflict = { ...tennis, settlement_status: "incompatible" };
assert.equal(warnings(conflict, NOW).find(x => x.id === "settlement").level, "bad");
assert.equal(settlementLabel(conflict), "Nezhodné");
assert.deepEqual(warnings({ ...tennis, live: true }, NOW).map(x => x.id), ["live"]);

// zadanie sumy
assert.equal(parseEur("12,5"), 12.5);
assert.equal(parseEur(" 1 000.25 "), 1000.25);
for (const bad of ["", "abc", "-5", "1.234", "1,2,3"]) assert.ok(Number.isNaN(parseEur(bad)), bad);

console.log("arbitrage_model: OK");
