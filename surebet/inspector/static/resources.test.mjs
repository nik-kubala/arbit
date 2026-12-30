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

const collection = approved => ({ guard: { ...guard, approved }, sources: {
  demo: { enabled: true, running: false },
  held: { restriction: { incident: "one" }, recovery: { allowed: true } },
} });
const ops = (stamp, approved, now = stamp) => ({
  now, host: { host: { at: stamp, memory: { guard: { ...guard, approved } } } },
});

function dashboard() {
  let time = at;
  const body = new EventTarget(), calls = [], writes = [];
  const document = Object.assign(new EventTarget(), {
    head: { insertAdjacentHTML() {} }, querySelectorAll: () => [],
    querySelector: s => s === "#opsbody" ? body : ["#tabs", "#clock"].includes(s) ? new EventTarget() : null,
  });
  const ctx = runInNewContext(`${app}\n({ OPS, S, loadOps, tick, opsSubmitAction, renderOpsBody })`, {
    document, window: new EventTarget(), setInterval() {},
    Date: class extends Date { static now() { return time * 1000; } },
    fetch(path, { method = "GET" } = {}) {
      if (method !== "GET") writes.push(method);
      return new Promise(resolve => {
        if (path === "/api/books" || method !== "GET") return;
        calls.push({ path, async reply(data, status = 200) {
          resolve({ status, ok: status === 200, json: async () => data });
          await new Promise(done => setImmediate(done));
        } });
      });
    },
  });
  ctx.S.route.view = "ops";
  return { ...ctx, calls, writes, html: () => body.innerHTML,
    advance(seconds, tick = true) { time += seconds; if (tick) ctx.tick(); },
    blocked() {
      assert.ok(!/schválený: áno|data-opsact="(?:start|recover)|data-opsconfirm/.test(body.innerHTML));
      assert.ok(body.innerHTML.includes('data-opsact="stop_all"'));
    } };
}

test("a newer collection denial outlives its display window for the older host", async () => {
  const x = dashboard();
  x.loadOps();
  await x.calls[0].reply(ops(at - 5, true, at));
  await x.calls[1].reply(collection(false));
  assert.equal(x.html().split("schválený: nie").length - 1, 2);
  x.advance(21);
  x.blocked();
  x.loadOps();
  await x.calls[2].reply(ops(at - 5, true, at + 21));
  x.blocked();
  await x.calls[3].reply(collection(true));
  assert.ok(x.html().includes('data-opsact="start"'));
});

test("only the newer completed ops request can trigger a collection read", async () => {
  const x = dashboard();
  x.loadOps();
  x.advance(5);
  x.loadOps();
  await x.calls[1].reply(ops(at + 5, false));
  await x.calls[0].reply(ops(at, true));
  assert.equal(x.S.opsData.host.host.at, at + 5);
  assert.equal(x.calls.filter(c => c.path === "/api/collection").length, 1);
  assert.ok(!x.html().includes("schválený: áno"));
});

test("a later poll with a regressed host stamp cannot replace a denial", async () => {
  const x = dashboard();
  x.loadOps();
  await x.calls[0].reply(ops(at, false));
  x.advance(5);
  x.loadOps();
  await x.calls[2].reply(ops(at - 1, true, at + 5));
  assert.ok(!x.html().includes("schválený: áno"));
});

test("host lifetime uses server timestamps and includes response latency", async () => {
  const x = dashboard();
  x.loadOps();
  x.advance(2);
  await x.calls[0].reply(ops(at, true, at + 44));
  assert.ok(!x.html().includes("schválený: áno"));
});

test("the collection age limit applies even without a competing denial", async () => {
  const x = dashboard();
  x.loadOps();
  await x.calls[0].reply(ops(at, true));
  x.advance(21);
  await x.calls[1].reply(collection(true));
  assert.ok(!x.html().includes('data-opsact="start'));
  assert.equal(x.html().split("schválený: áno").length - 1, 1);
});

for (const seconds of [5, 21]) {
  test(`collection GET delayed ${seconds}s cannot supersede newer negative evidence`, async () => {
    const x = dashboard();
    x.loadOps();
    await x.calls[0].reply(ops(at, true));
    x.advance(5);
    x.loadOps();
    await x.calls[2].reply(ops(at + 5, false));
    x.advance(seconds - 5);
    await x.calls[1].reply(collection(true));
    x.blocked();
  });
}

test("503 or unavailable host invalidates cached approval and pending recovery", async () => {
  for (const host of [ops(at + 5, true), ops(at + 5, false), { now: at + 5, host: { host: null } }]) {
    const x = dashboard();
    x.loadOps();
    await x.calls[0].reply(ops(at, true));
    await x.calls[1].reply(collection(true));
    x.OPS.reviewFor = "held";
    x.OPS.confirmKey = { action: "recover", source: "held", incident: "one" };
    x.renderOpsBody(x.S.opsData);
    assert.ok(x.html().includes('data-opsact="recover"') && x.html().includes("data-opsconfirm"));
    x.advance(5);
    x.loadOps();
    await x.calls[2].reply(host);
    if (!host.host.host?.memory.guard.approved) x.blocked();
    await x.calls[3].reply({}, 503);
    x.blocked();
  }
});

test("pending starts and recovery recheck age before the next timer tick", async () => {
  const x = dashboard();
  x.loadOps();
  await x.calls[0].reply(ops(at, true));
  await x.calls[1].reply(collection(true));
  x.advance(20);
  assert.ok(x.html().includes('data-opsact="start"'));
  x.advance(0.01, false);
  for (const action of ["start", "start_all", "recover"]) {
    x.OPS.confirmKey = { action, source: action === "recover" ? "held" : "demo", incident: "one" };
    x.opsSubmitAction();
    assert.equal(x.writes.length, 0);
  }
});

test("a fresh reply cannot carry a confirmation across an expired approval", async () => {
  const x = dashboard();
  x.loadOps();
  await x.calls[0].reply(ops(at, true));
  await x.calls[1].reply(collection(true));
  x.OPS.confirmKey = { action: "start", source: "demo" };
  x.advance(5);
  x.loadOps();
  await x.calls[2].reply(ops(at + 5, true));
  assert.ok(x.html().includes("data-opsconfirm"));
  x.advance(16, false);
  await x.calls[3].reply(collection(true));
  assert.ok(x.html().includes('data-opsact="start"'));
  assert.ok(!x.html().includes("data-opsconfirm"));
});

test("later denial beats a pending GET even if the earlier ops call was slow", async () => {
  const x = dashboard();
  x.loadOps();
  x.advance(4);
  await x.calls[0].reply(ops(at, true, at + 4));
  x.advance(1);
  x.loadOps();
  await x.calls[2].reply(ops(at + 5, false));
  await x.calls[1].reply(collection(true));
  x.blocked();
});
