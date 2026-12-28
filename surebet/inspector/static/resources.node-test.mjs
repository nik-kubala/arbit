// Classic: exercise both guard summaries with a synthetic clock, no network or browser.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const app = readFileSync(new URL("./app.js", import.meta.url), "utf8");
const at = 1_798_761_600;
const guard = { state: "active", approved: true, last_stop_reason: "private_marker", last_stop_at: at - 90 };

function render({ collection, fetchedAt = at, host, hostAt = at, elapsed = 0 }) {
  let time = at;
  const body = new EventTarget();
  const document = Object.assign(new EventTarget(), {
    head: { insertAdjacentHTML() {} },
    querySelector: s => s === "#opsbody" ? body : ["#tabs", "#clock"].includes(s) ? new EventTarget() : null,
    querySelectorAll: () => [],
  });
  const { OPS, S, renderOpsBody, tick } = runInNewContext(`${app}\n({ OPS, S, renderOpsBody, tick })`, {
    document, window: new EventTarget(), setInterval() {}, fetch: () => new Promise(() => {}),
    Date: class extends Date { static now() { return time * 1000; } },
  });
  S.route.view = "ops";
  OPS.fetchedAt = fetchedAt;
  OPS.data = collection && { guard: collection, sources: { demo: { enabled: true, running: false } } };
  S.opsData = { host: { host: { at: hostAt, memory: { guard: host } } } };
  renderOpsBody(S.opsData);
  if (elapsed) {
    time += elapsed;
    tick();
  }
  return body.innerHTML;
}

test("Classic collection and memory show the STOP time without its journal reason", () => {
  const html = render({ collection: guard });
  assert.equal(html.split("schválený: áno").length - 1, 2);
  assert.equal(html.split(new Date((at - 90) * 1000).toLocaleString("sk-SK")).length - 1, 2);
  assert.ok(html.includes('data-opsact="start"'));
  assert.ok(!html.includes("private_marker"));
});

test("Classic memory fallback only renders validated guard fields", () => {
  const html = render({ host: { ...guard, state: "failed", approved: false } });
  assert.ok(html.includes("schválený: nie"));
  assert.ok(!html.includes("private_marker"));
  const invalid = render({ collection: { state: "private_marker", approved: 1, last_stop_at: "private_marker" } });
  assert.ok(!invalid.includes("private_marker") && !invalid.includes("schválený: áno"));
});

test("Classic cannot present an expired collection response as approval", () => {
  for (const fetchedAt of [at - 21, at + 1]) {
    const html = render({ collection: guard, fetchedAt });
    assert.ok(!html.includes("schválený: áno"));
    assert.ok(!html.includes('data-opsact="start'));
    assert.ok(html.includes('data-opsact="stop_all"'));
  }
});

test("Classic memory fallback needs a current host sample", () => {
  for (const hostAt of [at - 46, at + 1, null]) {
    const html = render({ host: guard, hostAt });
    assert.ok(!html.includes("schválený: áno"));
  }
  assert.ok(render({ host: guard, hostAt: at - 45 }).includes("schválený: áno"));
});

test("Classic expires approval even when the next refresh stalls", () => {
  assert.ok(!render({ collection: guard, elapsed: 21 }).includes("schválený: áno"));
  assert.ok(!render({ host: guard, elapsed: 46 }).includes("schválený: áno"));
});
