// Node test čistej logiky admin.pdf Spustenie: node static/admin_model.test.mjs
import assert from "node:assert/strict";
import {
  bKey, bookStatus, qualityOf, normQuality, seriesFor, overallVerdict, bandwidthBooks,
  bandwidthSeries, unitRows, hostInfo, ingestionRows, collectorRows, rateRows, bookModes, formatSince, unitStateLabel,
} from "./admin_model.js";

assert.equal(bKey("FortunaSK"), "fortuna");
assert.equal(bKey("NikeSK"), "nike");
assert.equal(bKey("Tipos"), "tipos");
assert.equal(bKey("Synottip"), "synottip");
assert.equal(bKey("TipsportSK"), "tipsport");
assert.equal(bKey(null), null);

assert.deepEqual(bookStatus({ enabled: true, usable: true, state: "ok" }), { level: "ok", label: "V poriadku" });
assert.equal(bookStatus({ enabled: true, usable: false, state: "stopped" }).level, "bad");
assert.equal(bookStatus({ enabled: true, usable: false, state: "degraded" }).level, "warn");
assert.equal(bookStatus({ enabled: false, usable: false, state: "ok" }).level, "off");
assert.equal(bookStatus(null).level, "unknown");
assert.equal(bookStatus({}).level, "unknown");

const points = [
  { at: 100, resources: { cpu_pct: 40, memory_mb: 1000 }, rows: [
    { bookmaker: "FortunaSK", source: "prematch", p50: 100, expired_pct: 5 },
    { bookmaker: "Tipos", source: "prematch", p50: null },
  ]},
  { at: 160, resources: { cpu_pct: 55 }, rows: [
    { bookmaker: "FortunaSK", source: "prematch", p50: 120, expired_pct: null },
    { bookmaker: "Tipos", source: "prematch", p50: null },
  ]},
];
assert.equal(qualityOf(points[0], "FortunaSK").p50, 100);
assert.equal(qualityOf({ rows: [] }, "FortunaSK"), null);
assert.equal(qualityOf(null, "FortunaSK"), null);
const ages = { selection: { p95: 71, expired_pct: 28 }, market: { p95: 4, expired_pct: 0 } };
assert.equal(normQuality({ freshness: ages }).p95, 71);
assert.equal(normQuality({ freshness: ages }).expired_pct, 28);
assert.equal(normQuality({ freshness: { market: ages.market } }).p95, null);
assert.equal(qualityOf({ rows: [{ bookmaker: "DemoA" }] }, "DemoB"), null);
assert.deepEqual(seriesFor(points, "fortuna", "p50"), [[100, 100], [160, 120]]);
assert.deepEqual(seriesFor(points, "tipos", "p50"), [[100, null], [160, null]]);
assert.deepEqual(seriesFor(null, "fortuna", "p50"), []);

const verdictBad = overallVerdict({
  books: { books: [
    { bookmaker: "Tipos", enabled: true, usable: false, state: "stopped", sources: [{ reasons: ["STOP"] }] },
    { bookmaker: "FortunaSK", enabled: true, usable: true, state: "ok", sources: [] },
  ]},
  ops: { ops: [{ name: "gateway", reachable: true }] },
  host: { host: { units: { "surebet-server-gateway.service": { active: "active", sub: "running", restarts: 0 } }, alerts: [] } },
});
assert.equal(verdictBad.level, "bad");
assert.match(verdictBad.title, /Problém/);
assert.ok(verdictBad.problems.some((p) => p.includes("Tipos")));

const verdictWarn = overallVerdict({
  books: { books: [{ bookmaker: "Synottip", enabled: true, usable: false, state: "degraded", sources: [{ reasons: ["redirect"] }] }] },
  ops: {}, host: { host: { units: {}, alerts: [] } },
});
assert.equal(verdictWarn.level, "warn");

const verdictOk = overallVerdict({ books: { books: [] }, ops: {}, host: {} });
assert.equal(verdictOk.level, "ok");
assert.equal(verdictOk.title, "Všetko v poriadku");

const bw = {
  step: 300,
  books: [{ bookmaker: "FortunaSK", totals: { rx: 2e6, ws_rx: 4e6, tx: 1e6, body_wire: 1e6, body: 9e6, requests: 100, failed: 2 }, rate: 3000, coverage: 1, fixtures: 10, markets: 100, states: ["active"] }],
  series: [{ t: 100, dur: 300, books: { FortunaSK: { net: 6e6, body: 9e6, tx: 1e6 } } },
    { t: 400, dur: 300, books: {} }, { t: 700, dur: 30, books: { FortunaSK: { net: 100 } } }],
};
const bb = bandwidthBooks(bw);
assert.equal(bb.length, 1);
assert.equal(bb[0].bytes_mb, 6);
assert.equal(bb[0].body_mb, 9);
assert.equal(bb[0].failed, 2);
assert.deepEqual(bandwidthSeries(bw, "FortunaSK"), [[100, 6], [400, null]]);
assert.deepEqual(bandwidthSeries(bw, "FortunaSK", "body"), [[100, 9], [400, null]]);

const host = { configured: true, host: { host: { hostname: "h", cpu_count: 4, load: [1, 2], mem_total_mb: 1000, mem_available_mb: 250, disks: [] },
  units: { "surebet-server-gateway.service": { active: "active", sub: "running", restarts: 1, memory_mb: 100, cpu_pct: 5 } }, alerts: ["x"] } };
assert.equal(hostInfo(host).mem_used_pct, 75);
assert.equal(unitRows(host)[0].label, "gateway");
assert.equal(unitRows(null).length, 0);

const ops = {
  modes: { "FortunaSK/prematch": { bookmaker: "FortunaSK", source: "prematch", usable: true } },
  ingestion: { per_source: { "FortunaSK/prematch": { bookmaker: "FortunaSK", source: "prematch", fixtures: 5, markets: 10, selections: 20, rejected_batches: 0 } } },
  collectors: [{ name: "gateway", reachable: true, uploads: 3, items: 9 }],
  rates: { entries: [{ bookmaker: "FortunaSK", observed_rps: 2, current_rps: 3, success_rate: 1 }] },
};
assert.equal(bookModes(ops, { bookmaker: "FortunaSK", sources: [] }).length, 1);
assert.equal(ingestionRows(ops)[0].fixtures, 5);
assert.equal(collectorRows(ops)[0].uploads, 3);
assert.equal(rateRows(ops)[0].observed_rps, 2);
assert.deepEqual(collectorRows(null), []);
assert.deepEqual(rateRows({}), []);

assert.equal(formatSince("Wed 2026-12-09 15:55:47 CET"), "st 9. 12. 2026 15:55:47");
assert.equal(formatSince(null), null);
assert.equal(formatSince("hotovo"), "hotovo");
assert.equal(unitStateLabel({ active: "active", sub: "running" }), "aktívna · beží");
assert.equal(unitStateLabel({ active: "failed", sub: "failed" }), "zlyhaná · zlyhala");

console.log("admin_model.test.mjs OK");
