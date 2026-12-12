import assert from "node:assert/strict";
import { pendingReports, sendReport, dismissReport } from "./operator_reports.js";

const disk = new Map();
globalThis.localStorage = { getItem: (k) => disk.get(k), setItem: (k, v) => disk.set(k, v) };
const report = { key: "same-key", episode_since: 10.25, reason: "iný zápas", attempt_id: "old" };
const successor = { ...report, episode_since: 20, attempt_id: "new" };
const lost = async (path, body) => {
  assert.equal(path, "/api/arb/incorrect-match");
  assert.deepEqual(pendingReports().find(t => t.attempt_id === body.attempt_id), body);
  throw new TypeError("lost response");
};
await assert.rejects(sendReport(report, lost), /lost response/);
await assert.rejects(sendReport(successor, lost), /lost response/);
const reload = await import("./operator_reports.js?reload");
assert.deepEqual(reload.pendingReports(), [report, successor]);
await assert.rejects(reload.sendReport(report, async (_, body) => {
  assert.deepEqual(body, report);
  throw Object.assign(new Error("partial"), { status: 503, body: { report_id: "r1" } });
}), /partial/);
const old = pendingReports().find(t => t.attempt_id === "old");
assert.deepEqual(old, { ...report, report_id: "r1" });
await sendReport(old, async (_, body) => { assert.deepEqual(body, old); return { ok: true }; });
assert.deepEqual(pendingReports(), [successor]);
dismissReport(successor);
assert.deepEqual(pendingReports(), []);
await assert.rejects(sendReport(report, async () => { throw { status: 400, body: { error: "episode_mismatch" } }; }));
assert.deepEqual(pendingReports(), []);
localStorage.setItem = () => { throw new Error("quota"); };
await assert.rejects(sendReport(report, lost), /quota/);
console.log("operator_reports: OK");
