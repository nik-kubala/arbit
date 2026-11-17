// Offline behavior scénare rozšírenia (bez Chrome a bez siete): node selftest.mjs
// Pokrývajú presne to, čo vlastní rozšírenie: pozitívnu URL/topic politiku, sanitizáciu
// pred frontou, bounded frontu, ACK identitu, adaptívne tempo, vlastníctvo kariet a reštart.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";

import {
  AdaptivePolicy, MessageQueue, ackAllowsRetire, buildSockjsPayload, clampSettings, classifyFrameError,
  classifyTransportError, filterHrefs, jsonBytes, mergeInventory, normalizeTargets, pagePath, parseSockjs,
  publicDestination, publicPageUrl, readStompFrame, restPathOf, restorePlan, sameOwnedTarget,
  sanitizeStompMessage, splitStompFrames, validateAck,
} from "./protocol.js";
import { SourceCapture } from "./capture.js";

const ORIGIN = "https://www.ifortuna.sk";
const API = "https://api.ifortuna.sk";
const WS = "wss://ws-offer.ifortuna.sk/stomp/";
const CONFIG = { pageOrigins: [ORIGIN], apiOrigins: [API, ORIGIN], wsPrefixes: [WS] };
const NUL = "\u0000";

const pending = [];
function test(name, fn) {
  pending.push({ name, fn });
}

// ------------------------------------------------------------------ 1. URL politika
test("1a. publicPageUrl prijme iba presné verejné cesty a kanonizuje query", () => {
  assert.equal(publicPageUrl(`${ORIGIN}/`, [ORIGIN]), `${ORIGIN}/`);
  assert.equal(publicPageUrl(`${ORIGIN}/stavkovanie/hokej?tab=matches&filter=all`, [ORIGIN]),
    `${ORIGIN}/stavkovanie/hokej?filter=all&tab=matches`);
  assert.equal(publicPageUrl(`${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`, [ORIGIN]),
    `${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`);
  assert.equal(publicPageUrl(`${ORIGIN}/stavkovanie/hokej?tab=offer&filter=live`, [ORIGIN]),
    `${ORIGIN}/stavkovanie/hokej?filter=live&tab=offer`);
});

test("1b. publicPageUrl odmietne účty, API, session query, duplicity aj hlboké cesty", () => {
  for (const value of [
    `${ORIGIN}/ucet/prihlasenie`,
    `${ORIGIN}/stavkovanie/hokej?session=abc`,
    `${ORIGIN}/stavkovanie/hokej?tab=matches&tab=offer`,
    `${ORIGIN}/stavkovanie/hokej#fragment`,
    `https://user:pw@www.ifortuna.sk/stavkovanie`,
    `${ORIGIN}/stavkovanie/a/b/c/d/e`,
    `${ORIGIN}/stavkovanie/hokej%2Fzly`,
    `${API}/offer/structure/api/v1_0/sports`,
    "https://example.com/stavkovanie",
    "not-a-url",
  ]) {
    assert.equal(publicPageUrl(value, [ORIGIN]), null, value);
  }
});

// ------------------------------------------------------------------ 2. REST rodiny
test("2. restPathOf zachytáva structure, detail aj overview s fixture ids", () => {
  assert.deepEqual(restPathOf(`${API}/offer/structure/api/v1_0/sports?timeFilter=all`, CONFIG.apiOrigins),
    { path: "/offer/structure/api/v1_0/sports", family: "structure", fixture_id: null, fixture_ids: [] });
  assert.equal(restPathOf(`${API}/offer/structure/api/v1_0/live/tournament/ufo:tour:1/matches`, CONFIG.apiOrigins).family,
    "structure");
  const detail = restPathOf(`${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1xn-0bo/markets`, CONFIG.apiOrigins);
  assert.equal(detail.family, "detail");
  assert.equal(detail.fixture_id, "ufo:mtch:1xn-0bo");
  const overview = restPathOf(`${API}/offer/markets/api/v1_0/fixtures/markets/overview?fixtureIds=a,b%2Cc`, CONFIG.apiOrigins);
  assert.equal(overview.family, "overview");
  assert.deepEqual(overview.fixture_ids, ["a", "b", "c"]);
  for (const value of [`${API}/offer/icon/api/v1_0/icons/x`, `${API}/offer/cms-client/configuration/native_homepage_config`,
                       `${API}/offer/seo/api/v1_0/sport/hokej/id`, "https://example.com/offer/structure/api/v1_0/sports"]) {
    assert.equal(restPathOf(value, CONFIG.apiOrigins), null, value);
  }
});

// ------------------------------------------------------------------ 3. ciele a inventár
test("3a. navigácia prijme zoznamy, nikdy detail zápasu", () => {
  const values = [
    { id: "entry:home", url: `${ORIGIN}/`, kind: "entry", live: false },
    { id: "sport:hokej", url: `${ORIGIN}/stavkovanie/hokej?tab=matches&filter=all`, kind: "sport", live: false },
    { id: "sport:futbal", url: `${ORIGIN}/stavkovanie/futbal?tab=matches&filter=all`, kind: "sport", live: false },
    { id: "link:cat", url: `${ORIGIN}/stavkovanie/hokej/usa-2`, kind: "category", live: false },
    { id: "link:tour", url: `${ORIGIN}/stavkovanie/hokej/usa-2/nhl`, kind: "tournament", live: false },
    { id: "detail:1", url: `${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`, kind: "detail", fixture_id: "ufo:mtch:1", live: false },
    { id: "detail:live", url: `${ORIGIN}/stavkovanie/hokej/medzinarodne-9/azijska-liga/x?tab=offer&filter=live`, kind: "detail", fixture_id: "ufo:mtch:2", live: true },
    { id: "bad:kind", url: `${ORIGIN}/stavkovanie/hokej`, kind: "scoreboard", live: false },
    { id: "bad:foreign", url: "https://example.com/stavkovanie/hokej", kind: "sport", live: false },
    { id: "bad:api", url: `${API}/offer/structure/api/v1_0/sports`, kind: "sport", live: false },
    { id: "bad:login", url: `${ORIGIN}/ucet/prihlasenie`, kind: "entry", live: false },
    { id: "bad:detail", url: `${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`, kind: "detail", live: false },
    { id: "bad:null", url: `${ORIGIN}/stavkovanie/null/null`, kind: "category", live: false },
    { id: "bad:undefined", url: `${ORIGIN}/stavkovanie/hokej/undefined`, kind: "category", live: false },
    { id: "bad:statistics", url: `${ORIGIN}/stavkovanie/statistiky`, kind: "sport", live: false },
  ];
  const { targets, rejected } = normalizeTargets(values, CONFIG.pageOrigins);
  assert.equal(targets.length, 5);
  assert.equal(rejected, 10);
  assert.equal(targets.filter((item) => item.kind === "sport").length, 2);
});

test("3b. inventár pridá, zmení a odstráni ciele", () => {
  const inventory = new Map();
  const first = normalizeTargets([
    { id: "link:tour", url: `${ORIGIN}/stavkovanie/hokej/usa-2/nhl`, kind: "tournament", live: false },
    { id: "sport:hokej", url: `${ORIGIN}/stavkovanie/hokej?tab=matches&filter=all`, kind: "sport", live: false },
  ], CONFIG.pageOrigins).targets;
  let result = mergeInventory(inventory, first);
  assert.equal(result.added.length, 2);
  assert.equal(inventory.size, 2);
  inventory.get("link:tour").status = "done";
  const changed = normalizeTargets([
    { id: "link:tour", url: `${ORIGIN}/stavkovanie/hokej/usa-2/nhl?tab=matches&filter=live`, kind: "tournament", live: true },
  ], CONFIG.pageOrigins).targets;
  result = mergeInventory(inventory, changed);
  assert.equal(result.changed.length, 1);
  assert.equal(inventory.get("link:tour").status, "pending");
  // Cieľ chýbajúci v novom (autoritatívnom) zozname sa odstráni v tom istom zlúčení.
  assert.deepEqual(result.removed, ["sport:hokej"]);
  assert.equal(inventory.size, 1);
  result = mergeInventory(inventory, changed);
  assert.equal(result.changed.length, 0);
  assert.deepEqual(result.removed, []);
  assert.equal(inventory.size, 1);
});

// ------------------------------------------------------------------ 4. hrefs čítačky
test("4. filterHrefs pustí iba verejné odkazy, zahodí účty a session", () => {
  const hrefs = [
    `${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`,
    `${ORIGIN}/stavkovanie/futbal?tab=matches&filter=all`,
    `${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`,
    `${ORIGIN}/ucet/prihlasenie`,
    `${ORIGIN}/stavkovanie/hokej?session=abc`,
    `https://example.com/stavkovanie/hokej`,
    `${ORIGIN}/stavkovanie/hokej/tiket/123`,
    "javascript:void(0)",
  ];
  const out = filterHrefs(hrefs, CONFIG.pageOrigins, 10);
  assert.deepEqual(out, [`${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`, `${ORIGIN}/stavkovanie/futbal?filter=all&tab=matches`]);
  assert.equal(filterHrefs([`${ORIGIN}/stavkovanie/a`, `${ORIGIN}/stavkovanie/b`], CONFIG.pageOrigins, 1).length, 1);
});

// ------------------------------------------------------------------ 5. vlastníctvo karty
test("5. vlastníctvo sa viaže na rovnaký origin a cestu, nie na cudziu URL", () => {
  assert.equal(sameOwnedTarget(`${ORIGIN}/stavkovanie/hokej?tab=matches`, `${ORIGIN}/stavkovanie/hokej`, CONFIG.pageOrigins), true);
  assert.equal(sameOwnedTarget(`${ORIGIN}/stavkovanie/hokej/usa-2/nhl/demo`, `${ORIGIN}/stavkovanie/hokej`, CONFIG.pageOrigins), false);
  assert.equal(sameOwnedTarget("https://example.com/stavkovanie/hokej", `${ORIGIN}/stavkovanie/hokej`, CONFIG.pageOrigins), false);
  assert.equal(sameOwnedTarget("about:blank", `${ORIGIN}/stavkovanie/hokej`, CONFIG.pageOrigins), false);
});

// ------------------------------------------------------------------ 6. nastavenia
test("6. clampSettings drží rozsah 1..32 a nemení nulu na default", () => {
  const out = clampSettings({ initial_tabs: 99, max_tabs: 4, http_stop_threshold: 0,
                              detail_timeout_sec: 1, cycle_sec: 1e9, adaptive: false, nezname: 5 });
  assert.equal(out.initial_tabs, 4);
  assert.equal(out.max_tabs, 4);
  assert.equal(out.http_stop_threshold, 0);
  assert.equal(out.detail_timeout_sec, 5);
  assert.equal(out.cycle_sec, 86400);
  assert.equal(out.adaptive, false);
  assert.equal(out.min_navigation_sec, 2);
  assert.equal(out.nezname, undefined);
});

// ------------------------------------------------------------------ 7. adaptívne tempo
test("7a. zdravé okno s katalógovým backlogom pridá kartu najviac raz za 60 s", () => {
  const policy = new AdaptivePolicy(clampSettings({ initial_tabs: 2, max_tabs: 4 }), { windowSec: 60 });
  for (const at of [10, 20]) policy.record({ at, kind: "fast" });
  assert.equal(policy.decide(30, { queueSize: 12 }).change, null);
  const ramp = policy.decide(61, { queueSize: 12 });
  assert.equal(ramp.change, "ramp");
  assert.equal(ramp.reason, "healthy_backlog");
  assert.equal(policy.targetTabs, 3);
  assert.equal(policy.rampCount, 1);
  policy.record({ at: 62, kind: "fast" });
  policy.record({ at: 63, kind: "fast" });
  policy.record({ at: 64, kind: "fast" });
  assert.equal(policy.decide(100, { queueSize: 12 }).change, null);
  assert.equal(policy.decide(122, { queueSize: 12 }).change, "ramp");
  assert.equal(policy.targetTabs, 4);
  assert.equal(policy.decide(200, { queueSize: 12 }).change, null);
  assert.equal(policy.targetTabs, 4);
});

test("7b. dva timeouts alebo štyri pomalé navigácie znížia súbeh, nikdy pod 1", () => {
  const policy = new AdaptivePolicy(clampSettings({ initial_tabs: 3, max_tabs: 8 }), { windowSec: 60 });
  policy.record({ at: 10, kind: "timeout" });
  assert.equal(policy.decide(11, { queueSize: 5 }).change, null);
  policy.record({ at: 12, kind: "timeout" });
  const reduce = policy.decide(13, { queueSize: 5 });
  assert.equal(reduce.change, "reduce");
  assert.equal(reduce.reason, "timeouts");
  assert.equal(policy.targetTabs, 2);
  assert.equal(policy.reduceCount, 1);
  for (const at of [20, 21, 22, 23]) policy.record({ at, kind: "slow" });
  const second = policy.decide(24, { queueSize: 5 });
  assert.equal(second.reason, "faults");
  assert.equal(policy.targetTabs, 1);
  for (const at of [30, 31, 32, 33]) policy.record({ at, kind: "timeout" });
  assert.equal(policy.decide(34, { queueSize: 5 }).change, null);
  assert.equal(policy.targetTabs, 1);
  assert.equal(policy.stats(40).target_tabs, 1);
  assert.equal(policy.stats(40).ramp_count, 0);
});

test("7c. pomalé okno nepridá kartu, hoci má backlog", () => {
  const policy = new AdaptivePolicy(clampSettings({ initial_tabs: 2, max_tabs: 8 }), { windowSec: 60 });
  policy.record({ at: 10, kind: "fast" });
  policy.record({ at: 11, kind: "slow" });
  policy.record({ at: 20, kind: "fast" });
  assert.equal(policy.decide(70, { queueSize: 30 }).change, null);
  assert.equal(policy.targetTabs, 2);
});

// ------------------------------------------------------------------ 8. bounded fronta
test("8a. fronta je ohraničená počtom aj bajtmi a hlási, čo zahodila", () => {
  const queue = new MessageQueue({ maxMessages: 3, maxBytes: 1000 });
  for (let seq = 1; seq <= 3; seq += 1) assert.equal(queue.push({ seq, type: "rest", at: seq, body: "x" }), null);
  const dropped = queue.push({ seq: 4, type: "rest", at: 4, body: "x" });
  assert.equal(dropped.count, 1);
  assert.equal(dropped.first_seq, 1);
  assert.equal(dropped.last_seq, 1);
  assert.deepEqual(queue.entries.map((entry) => entry.message.seq), [2, 3, 4]);
  const big = new MessageQueue({ maxMessages: 5, maxBytes: 200 });
  const info = big.push({ seq: 1, type: "rest", at: 1, body: "y".repeat(400) });
  assert.equal(info.count, 1);
  assert.equal(big.size, 0);
  const oversized = new MessageQueue({ maxMessages: 5, maxBytes: 10 });
  oversized.push({ seq: 1, type: "rest", at: 1, body: "z".repeat(50) });
  assert.equal(oversized.take({ maxMessages: 5, maxBytes: 10 }).messages.length, 0);
});

test("8b. take rešpektuje limity a ACK ruší iba potvrdený prefix", () => {
  const queue = new MessageQueue({ maxMessages: 100, maxBytes: 100000 });
  for (let seq = 1; seq <= 5; seq += 1) queue.push({ seq, type: "rest", at: seq, body: "a".repeat(50) });
  const batch = queue.take({ maxMessages: 2, maxBytes: 100000 });
  assert.deepEqual(batch.messages.map((message) => message.seq), [1, 2]);
  assert.equal(queue.ackUpTo(1), 1);
  assert.deepEqual(queue.entries.map((entry) => entry.message.seq), [2, 3, 4, 5]);
  assert.equal(queue.clear().count, 4);
  assert.equal(queue.size, 0);
  assert.ok(jsonBytes({ a: 1 }) > 0);
});

// ------------------------------------------------------------------ 9. ACK identita
test("9. ACK musí sedieť na plnú identitu a nesmie ticho prejsť cez medzeru", () => {
  const expect = { receiver_epoch: "e1", client_instance: "c1", run_id: "r1", tab_id: 7, generation: 3, first_seq: 5, last_seq: 9 };
  const base = { protocol: 2, receiver_epoch: "e1", client_instance: "c1", run_id: "r1", tab_id: 7, generation: 3, ack: 7, status: "ok", revision: 4 };
  assert.deepEqual(validateAck(base, expect), { ok: true, ack: 7, status: "ok", reason: null });
  const mismatches = [
    [{ ...base, receiver_epoch: "e2" }, "epoch"],
    [{ ...base, client_instance: "c2" }, "client"],
    [{ ...base, run_id: "r2" }, "run"],
    [{ ...base, tab_id: 8 }, "tab"],
    [{ ...base, generation: 4 }, "generation"],
    [{ ...base, protocol: 1 }, "protocol"],
    [{ ...base, ack: 7.5 }, "ack"],
    [{ ...base, ack: 3 }, "range"],
    [{ ...base, ack: 10 }, "range"],
  ];
  for (const [value, code] of mismatches) assert.equal(validateAck(value, expect).code, code, code);
  // Kontrakt dovoľuje potvrdený prefix od first_seq-1 (nič z dávky) po last_seq; pod tým je strata.
  assert.deepEqual(validateAck({ ...base, ack: 4 }, expect), { ok: true, ack: 4, status: "ok", reason: null });
  assert.deepEqual(validateAck({ ...base, ack: 9 }, expect), { ok: true, ack: 9, status: "ok", reason: null });
  const gap = validateAck({ ...base, status: "gap", reason: "missing seq" }, expect);
  assert.equal(gap.ok, true);
  assert.equal(gap.status, "gap");
  const messages = [{ seq: 5, type: "rest" }, { seq: 6, type: "rest" }];
  assert.equal(ackAllowsRetire(messages, "gap"), false);
  assert.equal(ackAllowsRetire(messages, "invalidated"), false);
  const closing = [{ seq: 5, type: "rest" }, { seq: 6, type: "detached" }];
  assert.equal(ackAllowsRetire(closing, "invalidated"), true);
  assert.equal(ackAllowsRetire(closing, "ok"), true);
});

// ------------------------------------------------------------------ 10-12. capture
test("10. oneskorené telo si drží pôvodný začiatok, koniec aj identitu", async () => {
  const { capture, state } = makeCapture();
  const detail = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url: detail }, wallTime: 1000.5, timestamp: 500.5 });
  capture.handleEvent("Network.responseReceived", { requestId: "r1", type: "XHR", response: { url: detail, status: 200 }, timestamp: 500.7 });
  capture.handleEvent("Network.loadingFinished", { requestId: "r1", timestamp: 501 });
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r2", type: "XHR", request: { url: detail }, wallTime: 1001.5, timestamp: 501.5 });
  capture.handleEvent("Network.responseReceived", { requestId: "r2", type: "XHR", response: { url: detail, status: 200 }, timestamp: 501.7 });
  capture.handleEvent("Network.loadingFinished", { requestId: "r2", timestamp: 502 });
  await state.settle("r2", JSON.stringify([{ id: "m2" }]));
  state.now = 1010;
  await state.settle("r1", JSON.stringify([{ id: "m1", outcomes: [{ id: "o1", odds: 1.5 }], unknown_market_field: { a: 1 } }]));
  const rest = state.emitted.filter((message) => message.type === "rest");
  assert.deepEqual(rest.map((message) => message.request_id), ["r2", "r1"]);
  assert.equal(rest[1].request_started_at, 1000.5);
  assert.equal(rest[1].request_finished_at, 1001);
  assert.equal(rest[1].at, 1010);
  assert.deepEqual(rest[1].body, [{ id: "m1", outcomes: [{ id: "o1", odds: 1.5 }], unknown_market_field: { a: 1 } }]);
  assert.equal(rest[0].request_started_at, 1001.5);
  assert.equal(rest[0].request_finished_at, 1002);
});

test("11a. overview si nesie iba verejné fixture ids z query", async () => {
  const { capture, state } = makeCapture();
  const url = `${API}/offer/markets/api/v1_0/fixtures/markets/overview?fixtureIds=ufo:mtch:1,ufo:mtch:2&lang=sk`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url }, wallTime: 10, timestamp: 5 });
  capture.handleEvent("Network.responseReceived", { requestId: "r1", type: "XHR", response: { url, status: 200 }, timestamp: 5.2 });
  capture.handleEvent("Network.loadingFinished", { requestId: "r1", timestamp: 5.5 });
  await state.settle("r1", JSON.stringify([{ id: "ufo:mtch:1" }]));
  assert.deepEqual(state.emitted[0].fixture_ids, ["ufo:mtch:1", "ufo:mtch:2"]);
  assert.equal(state.emitted[0].url_path, "/offer/markets/api/v1_0/fixtures/markets/overview");
});

test("11b. HTTP chyby, odmietnutia a presmerovania sa vykazujú bez surového textu", () => {
  const { capture, state } = makeCapture();
  const detail = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url: detail }, wallTime: 5, timestamp: 1 });
  capture.handleEvent("Network.responseReceived", { requestId: "r1", type: "XHR",
    response: { url: detail, status: 429, headers: { "Retry-After": "7" } }, timestamp: 1.2 });
  assert.deepEqual(state.throttles[0], { status: 429, path: "/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets",
    local: "http_status", retry_after: 7 });
  assert.equal(state.denials.length, 0);
  assert.equal(state.emitted.at(-1).type, "rest_error");
  assert.equal(state.emitted.at(-1).status, 429);
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r2", type: "XHR", request: { url: detail }, wallTime: 6, timestamp: 2 });
  capture.handleEvent("Network.responseReceived", { requestId: "r2", type: "XHR", response: { url: detail, status: 404 }, timestamp: 2.2 });
  assert.equal(state.emitted.at(-1).code, "http_error");
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r3", type: "Document", request: { url: `${ORIGIN}/` }, wallTime: 7, timestamp: 3 });
  capture.handleEvent("Network.loadingFailed", { requestId: "r3", type: "Document", errorText: "net::ERR_BLOCKED_BY_RESPONSE", timestamp: 3.5 });
  assert.equal(state.denials.at(-1).code, "challenge");
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r4", type: "XHR", request: { url: detail }, wallTime: 8, timestamp: 4 });
  capture.handleEvent("Network.loadingFailed", { requestId: "r4", type: "XHR", errorText: "net::ERR_ABORTED", canceled: true, timestamp: 4.5 });
  assert.equal(state.emitted.at(-1).code, "aborted");
  assert.equal(state.denials.length, 1);
  for (const message of state.emitted) assert.equal("error" in message, false);
});

test("11c. telo sa nedoručí po vyradení zdroja ani sa nečíta mimo povolených rodín", async () => {
  const { capture, state } = makeCapture();
  const detail = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
  const other = `${API}/offer/icon/api/v1_0/icons/offer-sport/ufo:sprt:00`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url: detail }, wallTime: 5, timestamp: 1 });
  capture.handleEvent("Network.responseReceived", { requestId: "r1", type: "XHR", response: { url: detail, status: 200 }, timestamp: 1.2 });
  capture.handleEvent("Network.loadingFinished", { requestId: "r1", timestamp: 1.5 });
  capture.handleEvent("Network.requestWillBeSent", { requestId: "i1", type: "Image", request: { url: other }, wallTime: 5.1, timestamp: 1.1 });
  assert.equal(state.pending.length, 1);
  capture.retire();
  await state.settle("r1", JSON.stringify([{ id: "m1" }]));
  assert.deepEqual(state.emitted.filter((message) => message.type === "rest"), []);
});

test("11d. presmerovanie mimo povolených rodín sa číta ako bezpečná výnimka", () => {
  const { capture, state } = makeCapture();
  const detail = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url: detail }, wallTime: 5, timestamp: 1 });
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url: `${ORIGIN}/ucet/prihlasenie` },
    wallTime: 5.1, timestamp: 1.1, redirectResponse: { status: 302 } });
  const redirect = state.emitted.at(-1);
  assert.equal(redirect.type, "rest_error");
  assert.equal(redirect.code, "redirected");
  assert.equal(redirect.status, 302);
  assert.equal(state.emitted.some((message) => message.type === "rest"), false);
});

test("11e. REST telo zahodí vnorené credentials pred frontou a zachová neznáme verejné trhy", async () => {
  const { capture, state } = makeCapture();
  const url = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
  capture.handleEvent("Network.requestWillBeSent", { requestId: "r1", type: "XHR", request: { url }, wallTime: 10, timestamp: 5 });
  capture.handleEvent("Network.responseReceived", { requestId: "r1", response: { url, status: 200 }, timestamp: 5.1 });
  capture.handleEvent("Network.loadingFinished", { requestId: "r1", timestamp: 5.2 });
  const body = [{ id: "m1", marketTypeId: "unknown-type", accessToken: "REST-SECRET",
    extra: { "Set-Cookie": "COOKIE-SECRET", values: [{ session_id: "SESSION-SECRET", line: 0.5 }] },
    referenceUrl: "https://user:URL-SECRET@www.ifortuna.sk/?access_token=QUERY-SECRET&fixtureId=1",
    outcomes: [{ id: "o1", name: "Domáci", odds: 2.10, "X-Api-Key": "KEY-SECRET" }] }];
  await state.settle("r1", JSON.stringify(body));
  const forwarded = state.emitted.find((message) => message.type === "rest").body;
  assert.equal(JSON.stringify(forwarded).includes("-SECRET"), false);
  assert.equal(forwarded[0].marketTypeId, "unknown-type");
  assert.deepEqual(forwarded[0].extra.values, [{ line: 0.5 }]);
  assert.deepEqual(forwarded[0].outcomes, [{ id: "o1", name: "Domáci", odds: 2.10 }]);
  assert.equal(new URL(forwarded[0].referenceUrl).searchParams.get("fixtureId"), "1");
});

test("11f. fixtures/count je číslo, iné skaláre ani detailné trhy sa neuvoľnia", async () => {
  for (const [path, body, accepted] of [
    ["/structure/api/v1_0/fixtures/count", "760", true],
    ["/structure/api/v1_0/fixtures/count", "0", true],
    ["/structure/api/v1_0/fixtures/count", "-1", false],
    ["/structure/api/v1_0/fixtures/count", "1.5", false],
    ["/structure/api/v1_0/fixtures/count", "true", false],
    ["/structure/api/v1_0/fixtures/count", '"760"', false],
    ["/markets/api/v1_0/fixture/ufo:mtch:1/markets", "760", false],
  ]) {
    const { capture, state } = makeCapture();
    const url = `${API}/offer${path}`;
    capture.handleEvent("Network.requestWillBeSent", { requestId: "n", type: "Fetch", request: { url }, wallTime: 10, timestamp: 5 });
    capture.handleEvent("Network.responseReceived", { requestId: "n", response: { url, status: 200 }, timestamp: 5.1 });
    capture.handleEvent("Network.loadingFinished", { requestId: "n", timestamp: 5.2 });
    await state.settle("n", body);
    assert.equal(state.emitted[0].type, accepted ? "rest" : "rest_error", `${path}: ${body}`);
    if (accepted) assert.equal(state.emitted[0].body, Number(body));
    else assert.equal(state.emitted[0].code, "body_invalid");
  }
});

test("11g. worker a stránka oddelia rovnaké requestId, telá, sockety aj zánik", async () => {
  const { TargetCapture } = await import("./targets.js");
  const emitted = [], reads = [], commands = [];
  const group = new TargetCapture({
    tabId: 7, generation: 3, config: CONFIG, emit: (m) => emitted.push(m),
    notice: () => {}, denial: () => {}, clock: () => 1000,
    sendCommand: async (target, method) => {
      commands.push({ target, method });
      if (method === "Network.getResponseBody") {
        reads.push(target.sessionId || "page");
        return { body: JSON.stringify([{ id: target.sessionId || "page" }]) };
      }
      return {};
    },
  });
  const page = { tabId: 7 }, worker = { tabId: 7, sessionId: "child" };
  await group.handleEvent(page, "Target.attachedToTarget", {
    sessionId: "child", targetInfo: { type: "worker" }, waitingForDebugger: true,
  });
  for (const target of [page, worker]) {
    const url = `${API}/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets`;
    group.handleEvent(target, "Network.requestWillBeSent", { requestId: "same", type: "Fetch", request: { url }, wallTime: 10, timestamp: 5 });
    group.handleEvent(target, "Network.responseReceived", { requestId: "same", response: { url, status: 200 } });
    group.handleEvent(target, "Network.loadingFinished", { requestId: "same", timestamp: 6 });
    group.handleEvent(target, "Network.webSocketCreated", { requestId: "socket", url: `${WS}000/x/websocket` });
    group.handleEvent(target, "Network.webSocketFrameReceived", { requestId: "socket", response: {
      opcode: 1, payloadData: `a${JSON.stringify([stompFrame("CONNECTED")])}`,
    } });
  }
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(reads, ["page", "child"]);
  const rest = emitted.filter((m) => m.type === "rest");
  assert.deepEqual(rest.map((m) => m.body[0].id), ["page", "child"]);
  assert.notEqual(rest[0].request_id, rest[1].request_id);
  const sockets = emitted.filter((m) => m.type === "ws_open").map((m) => m.socket);
  assert.notEqual(sockets[0], sockets[1]);
  assert.equal(group.pending().connected, 2);
  group.handleEvent(page, "Target.detachedFromTarget", { sessionId: "child" });
  assert.deepEqual(emitted.filter((m) => m.type === "ws_closed").map((m) => m.socket), [sockets[1]]);
  assert.equal(group.pending().connected, 1);
  const count = emitted.length;
  group.handleEvent(worker, "Network.webSocketCreated", { requestId: "late", url: `${WS}000/late/websocket` });
  group.retire();
  group.handleEvent(page, "Network.webSocketCreated", { requestId: "late", url: `${WS}000/late/websocket` });
  assert.equal(emitted.length, count);
  assert.ok(commands.some((c) => c.target.sessionId === "child" && c.method === "Runtime.runIfWaitingForDebugger"));
});

test("11h. pozastavený worker sa uvoľní aj po chybe zachytávania alebo zániku generácie", async () => {
  const { TargetCapture, resumeWorker } = await import("./targets.js");
  for (const failure of ["Network.enable", "Runtime.runIfWaitingForDebugger", "retired"]) {
    const emitted = [], commands = [];
    const group = new TargetCapture({
      tabId: 7, generation: 3, config: CONFIG, clock: () => 1000,
      emit: (m) => emitted.push(m), notice: () => {}, denial: () => {},
      sendCommand: async (_target, method) => {
        commands.push(method);
        if (method === failure) throw new Error("sensitive session token");
        return {};
      },
    });
    if (failure === "retired") group.retire();
    await group.handleEvent({ tabId: 7 }, "Target.attachedToTarget", {
      sessionId: "child", targetInfo: { type: "worker" }, waitingForDebugger: true,
    });
    assert.equal(commands.filter((m) => m === "Runtime.runIfWaitingForDebugger").length, 1);
    assert.equal(commands.includes("Target.detachFromTarget"), failure === "Runtime.runIfWaitingForDebugger");
    assert.equal(group.pending().workers, 0);
    assert.deepEqual(emitted.map((m) => m.code), failure === "retired" ? [] :
      [failure === "Network.enable" ? "worker_capture_failed" : "worker_resume_failed"]);
    assert.ok(!JSON.stringify(emitted).includes("sensitive"));
  }
  // Ak sa nedá uvoľniť konkrétna relácia, odpoj celý debugger vlastnej karty.
  const commands = [], detached = [];
  const resumed = await resumeWorker(async (target, method, params) => {
    commands.push({ target, method, params });
    throw new Error("closed or unavailable session");
  }, async (target) => detached.push(target), { tabId: 7, sessionId: "parent" }, "child");
  assert.equal(resumed, false);
  assert.deepEqual(commands.map((c) => [c.target, c.method]), [
    [{ tabId: 7, sessionId: "child" }, "Runtime.runIfWaitingForDebugger"],
    [{ tabId: 7, sessionId: "parent" }, "Target.detachFromTarget"],
  ]);
  assert.deepEqual(commands[1].params, { sessionId: "child" });
  assert.deepEqual(detached, [{ tabId: 7 }]);
  let staleGroup;
  const staleDetached = [];
  staleGroup = new TargetCapture({
    tabId: 7, generation: 3, config: CONFIG, clock: () => 1000,
    emit: () => {}, notice: () => {}, denial: () => {},
    sendCommand: async (_target, method) => {
      if (method === "Network.enable") { staleGroup.retire(); return {}; }
      throw new Error("old worker session no longer exists");
    },
    detachDebugger: async (target) => staleDetached.push(target),
  });
  await staleGroup.handleEvent({ tabId: 7 }, "Target.attachedToTarget", {
    sessionId: "old-child", targetInfo: { type: "worker" }, waitingForDebugger: true,
  });
  assert.deepEqual(staleDetached, [], "Starý worker nesmie odpojiť debugger novej navigácie.");
  const failedDetached = [];
  const failedGroup = new TargetCapture({
    tabId: 7, generation: 3, config: CONFIG, clock: () => 1000,
    emit: () => {}, notice: () => {}, denial: () => {},
    sendCommand: async () => { throw new Error("debugger command unavailable"); },
    detachDebugger: async (target) => failedDetached.push(target),
  });
  await failedGroup.handleEvent({ tabId: 7 }, "Target.attachedToTarget", {
    sessionId: "paused-child", targetInfo: { type: "worker" }, waitingForDebugger: true,
  });
  assert.deepEqual(failedDetached, [{ tabId: 7 }], "Aktuálny neobnoviteľný worker musí uvoľniť debugger.");
  assert.equal(failedGroup.pending().workers, 0);
});

// ------------------------------------------------------------------ 12. SockJS/STOMP
function stompFrame(command, headers = {}, body = "") {
  const lines = Object.entries(headers).map(([key, value]) => `${key}:${value}`).join("\n");
  return `${command}\n${lines}\n\n${body}${NUL}`;
}

function makeSocketHarness() {
  const { capture, state } = makeCapture();
  capture.handleEvent("Network.webSocketCreated", { requestId: "w1", url: `${WS}123/abcdef/websocket` });
  return { capture, state, socket: "s3.w1" };
}

test("12a. CONNECT/CONNECTED sa nikdy neposielajú, MESSAGE a heartbeat áno", () => {
  const { capture, state, socket } = makeSocketHarness();
  assert.deepEqual(state.emitted[0], { type: "ws_open", at: 1000, socket });
  capture.handleEvent("Network.webSocketFrameSent", { requestId: "w1", response: { opcode: 1,
    payloadData: JSON.stringify([stompFrame("CONNECT", { "accept-version": "1.2", authorization: "Bearer SECRET-TOKEN", login: "tajny" })]) } });
  assert.equal(state.emitted.length, 1);
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1", response: { opcode: 1,
    payloadData: `a${JSON.stringify([stompFrame("CONNECTED", { version: "1.2", session: "SECRET-SESSION", "heart-beat": "10000,10000" })])}` } });
  assert.deepEqual(state.emitted.at(-1), { type: "ws_connected", at: 1000, socket });
  const body = JSON.stringify({ id: "ufo:mtch:1", markets: [{ id: "m1", outcomes: [{ id: "o1", odds: 1.5 }] }] });
  const message = stompFrame("MESSAGE", { destination: "/topic/offer/sk/market.ufo:mtch:1", "message-id": "3", subscription: "sub-0",
    authorization: "Bearer MSG-SECRET", session: "MSG-SESSION", cookie: "sid=SECRET" }, body);
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1", response: { opcode: 1, payloadData: `a${JSON.stringify([message])}` } });
  const frame = state.emitted.at(-1);
  assert.equal(frame.type, "ws_frame");
  assert.equal(frame.direction, "received");
  const forwarded = JSON.parse(frame.data.slice(1));
  assert.equal(forwarded.length, 1);
  assert.ok(forwarded[0].endsWith(NUL));
  // Hlavičky sa preberajú iba z verejného allowlistu (session/autorizácia/cookies sa zahodia);
  // hodnoty sú STOMP 1.2 escapované, preto sa rám číta späť cez readStompFrame.
  const rebuilt = readStompFrame(forwarded[0]);
  assert.equal(rebuilt.command, "MESSAGE");
  assert.deepEqual(Object.keys(rebuilt.headers).sort(), ["destination", "message-id", "subscription"]);
  assert.equal(rebuilt.headers.destination, "/topic/offer/sk/market.ufo:mtch:1");
  assert.deepEqual(JSON.parse(forwarded[0].split("\n\n")[1].replace(NUL, "")), JSON.parse(body));
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1", response: { opcode: 1, payloadData: "h" } });
  assert.deepEqual(state.emitted.at(-1), { type: "ws_heartbeat", at: 1000, socket });
  const serialized = JSON.stringify(state.emitted);
  for (const secret of ["SECRET-TOKEN", "SECRET-SESSION", "authorization", "Bearer", "tajny", "MSG-SECRET", "MSG-SESSION", "sid="]) {
    assert.equal(serialized.includes(secret), false, secret);
  }
});

test("12b. neznámy topic, cudzí príkaz a ERROR nemôžu prepašovať dáta", () => {
  const { capture, state, socket } = makeSocketHarness();
  const received = (frames) => capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1",
    response: { opcode: 1, payloadData: `a${JSON.stringify(frames)}` } });
  received([stompFrame("CONNECTED", { version: "1.2" })]);
  received([stompFrame("MESSAGE", { destination: "/topic/offer/sk/user/tickets/1" }, JSON.stringify({ ticket: "TAJNE" }))]);
  assert.equal(state.emitted.some((message) => message.type === "ws_frame"), false);
  assert.equal(state.notices.at(-1).code, "stomp_destination_denied");
  received([stompFrame("RECEIPT", { "receipt-id": "8" })]);
  assert.equal(state.notices.at(-1).code, "receipt_ignored");
  received([stompFrame("ERROR", { message: "zle" }, "TAJNE")]);
  assert.equal(state.denials.at(-1).local, "stomp_error");
  capture.handleEvent("Network.webSocketFrameSent", { requestId: "w1", response: { opcode: 1,
    payloadData: JSON.stringify([stompFrame("SEND", { destination: "/app/tiket" }, "TAJNE")]) } });
  assert.equal(state.notices.at(-1).code, "sent_frame_dropped");
  // Nerozpoznatelny ram ukonci iba tento socket: capture_error s jeho identitou a ws_closed.
  received(["nie je json"]);
  assert.equal(state.emitted.at(-2).type, "capture_error");
  assert.equal(state.emitted.at(-2).code, "stomp_malformed");
  assert.equal(state.emitted.at(-2).socket, socket);
  assert.equal(state.emitted.at(-1).type, "ws_closed");
  const afterFailure = state.emitted.length;
  received([stompFrame("MESSAGE", { destination: "/topic/offer/sk/market.ufo:mtch:1" }, "{}")]);
  assert.equal(state.emitted.length, afterFailure);
  assert.equal(JSON.stringify(state.emitted).includes("TAJNE"), false);
  assert.equal(state.denials.length, 1);
});

test("12d. nerozpoznany SockJS ram ukonci iba svoj socket a nelatchuje beh", () => {
  const { capture, state } = makeSocketHarness();
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1", response: { opcode: 1, payloadData: "?nezmysel" } });
  assert.equal(state.emitted.at(-2).code, "sockjs_unknown");
  assert.equal(state.emitted.at(-1).type, "ws_closed");
  assert.equal(state.denials.length, 0);
});

test("12c. SUBSCRIBE/UNSUBSCRIBE sa projektujú s id, odmietnutie pred CONNECTED sa latchuje", () => {
  const { capture, state, socket } = makeSocketHarness();
  capture.handleEvent("Network.webSocketFrameSent", { requestId: "w1", response: { opcode: 1,
    payloadData: JSON.stringify([stompFrame("SUBSCRIBE", { id: "sub-0", destination: "/topic/offer/sk/market.ufo:mtch:1" })]) } });
  assert.deepEqual(state.emitted.at(-1),
    { type: "ws_subscribe", at: 1000, socket, subscription_id: "sub-0", destination: "/topic/offer/sk/market.ufo:mtch:1" });
  capture.handleEvent("Network.webSocketFrameSent", { requestId: "w1", response: { opcode: 1,
    payloadData: JSON.stringify([stompFrame("UNSUBSCRIBE", { id: "sub-0" })]) } });
  assert.deepEqual(state.emitted.at(-1), { type: "ws_unsubscribe", at: 1000, socket, subscription_id: "sub-0" });
  capture.handleEvent("Network.webSocketFrameSent", { requestId: "w1", response: { opcode: 1,
    payloadData: JSON.stringify([stompFrame("UNSUBSCRIBE", { id: "neznamy" })]) } });
  assert.equal(state.notices.at(-1).code, "unsubscribe_unknown");
  capture.handleEvent("Network.webSocketClosed", { requestId: "w1" });
  assert.equal(state.denials.at(-1).local, "ws_refused");
  const healthy = makeSocketHarness();
  healthy.capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1",
    response: { opcode: 1, payloadData: `a${JSON.stringify([stompFrame("CONNECTED", { version: "1.2" })])}` } });
  healthy.capture.handleEvent("Network.webSocketClosed", { requestId: "w1" });
  assert.equal(healthy.state.denials.length, 0);
  assert.deepEqual(healthy.state.emitted.at(-1), { type: "ws_closed", at: 1000, socket: "s3.w1", code: null });
  healthy.capture.handleEvent("Network.webSocketFrameError", { requestId: "w1", errorMessage: "WebSocket handshake: Unexpected response code: 403" });
  assert.equal(healthy.state.denials.length, 1);
  assert.equal(healthy.state.emitted.at(-1).status, 403);
});

test("12e. sanitizácia MESSAGE: iba verejné hlavičky a JSON objekt/pole prejdú ďalej", () => {
  const ok = sanitizeStompMessage("MESSAGE\ndestination:/topic/offer/sk/market.x\nsession:S\nmessage-id:m1\n\n{\"a\":1}");
  assert.equal(ok.split("\n\n")[0], "MESSAGE\ndestination:/topic/offer/sk/market.x\nmessage-id:m1");
  assert.deepEqual(JSON.parse(ok.split("\n\n")[1]), { a: 1 });
  // Voľný text aj skalárne JSON telo (možný token) sa nesmú poslať ďalej.
  assert.equal(sanitizeStompMessage("MESSAGE\ndestination:/topic/offer/sk/market.x\n\n\"TAJNE\""), null);
  assert.equal(sanitizeStompMessage("MESSAGE\ndestination:/topic/offer/sk/market.x\n\nnie je json"), null);
  assert.equal(sanitizeStompMessage("CONNECTED\nversion:1.2\n\n"), null);
});

test("12f. chyba rámu na spojenom sockete = strata kontinuity (capture_error + ws_closed)", () => {
  const { capture, state, socket } = makeSocketHarness();
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1",
    response: { opcode: 1, payloadData: `a${JSON.stringify([stompFrame("CONNECTED", { version: "1.2" })])}` } });
  assert.equal(state.emitted.at(-1).type, "ws_connected");
  capture.handleEvent("Network.webSocketFrameError", { requestId: "w1", errorMessage: "websocket error" });
  assert.deepEqual(state.emitted.at(-2), { type: "capture_error", at: 1000, code: "ws_frame_error", socket });
  assert.deepEqual(state.emitted.at(-1), { type: "ws_closed", at: 1000, socket, code: null });
  assert.equal(state.denials.length, 0);
});

test("12g. presmerovanie našej hlavnej Document požiadavky sa vykáže cez mainRedirect", () => {
  const redirects = [];
  const state = { now: 1000, emitted: [] };
  const capture = new SourceCapture({
    tabId: 7, generation: 3, path: "/", config: CONFIG, clock: () => state.now,
    emit: (message) => state.emitted.push(message), notice: () => {}, denial: () => {},
    readBody: () => new Promise(() => {}), mainRedirect: (url) => redirects.push(url),
  });
  capture.handleEvent("Network.requestWillBeSent", { requestId: "d1", type: "Document", request: { url: `${ORIGIN}/` }, wallTime: 1, timestamp: 1 });
  capture.handleEvent("Network.requestWillBeSent", { requestId: "d1", type: "Document", request: { url: `${ORIGIN}/stavkovanie/hokej` }, wallTime: 1.2, timestamp: 1.2, redirectResponse: { status: 302 } });
  assert.deepEqual(redirects, [`${ORIGIN}/stavkovanie/hokej`]);
  capture.handleEvent("Network.requestWillBeSent", { requestId: "d1", type: "Document", request: { url: `${ORIGIN}/iny` }, wallTime: 1.4, timestamp: 1.4 });
  assert.deepEqual(redirects, [`${ORIGIN}/stavkovanie/hokej`]);
});

test("12h. MESSAGE JSON odstráni credentials aj z tela pred transportom", () => {
  const { capture, state } = makeSocketHarness();
  const body = { operation: "UPDATE", id: "m1", refresh_token: "WS-SECRET",
    outcomes: [{ id: "o1", odds: 2.10, auth: { token: "NESTED-SECRET" } }] };
  const message = stompFrame("MESSAGE", { destination: "/topic/offer/sk/market.ufo:mtch:1" }, JSON.stringify(body));
  capture.handleEvent("Network.webSocketFrameReceived", { requestId: "w1", response: {
    opcode: 1, payloadData: `a${JSON.stringify([message])}`,
  } });
  const forwarded = state.emitted.find((item) => item.type === "ws_frame");
  assert.equal(forwarded.data.includes("-SECRET"), false);
  const frame = JSON.parse(forwarded.data.slice(1))[0].replace(NUL, "");
  assert.deepEqual(JSON.parse(frame.split("\n\n")[1]), {
    operation: "UPDATE", id: "m1", outcomes: [{ id: "o1", odds: 2.10 }],
  });
});

// ------------------------------------------------------------------ 13. reštart a klasifikácia
test("13a. reštart nikdy neobnoví beh, len overene zavrie vlastné karty", () => {
  const running = { runId: "r1", commandId: "c1", phase: "running", tabs: [{ tabId: 4, expectedUrl: `${ORIGIN}/stavkovanie/hokej`, kind: "sport" }] };
  const plan = restorePlan(running);
  assert.equal(plan.action, "stand_down");
  assert.equal(plan.reown, false);
  assert.equal(plan.tabs.length, 1);
  assert.equal(plan.tabs[0].tabId, 4);
  assert.equal(restorePlan({ phase: "stopped" }).action, "idle");
  assert.equal(restorePlan(null).action, "idle");
  assert.equal(restorePlan({ phase: "starting", tabs: [{}] }).tabs.length, 0);
});

test("13b. transportné kódy sú ohraničené a bez textu servera", () => {
  assert.deepEqual(classifyTransportError("net::ERR_BLOCKED_BY_RESPONSE"), { code: "challenge", denied: true });
  assert.deepEqual(classifyTransportError("net::ERR_ABORTED"), { code: "aborted", denied: false });
  assert.deepEqual(classifyTransportError("net::ERR_CONNECTION_RESET"), { code: "offline", denied: false });
  assert.deepEqual(classifyTransportError("net::ERR_WHATEVER"), { code: "failed", denied: false });
  assert.deepEqual(classifyFrameError("WebSocket handshake: Unexpected response code: 429"),
    { code: "forbidden", status: 429, denied: true });
  assert.deepEqual(classifyFrameError("websocket error"), { code: "ws_frame_error", status: null, denied: false });
  assert.equal(publicDestination("/topic/offer/sk/market.ufo:mtch:1"), true);
  assert.equal(publicDestination("/topic/offer/sk/sport/ufo:sprt:35/overview-markets"), true);
  assert.equal(publicDestination("/topic/offer/v2/sk/miniscoreboard"), true);
  assert.equal(publicDestination("/topic/offer/v2/sk/scoreboard.ufo:mtch:1"), true);
  assert.equal(publicDestination("/topic/offer/sk/user/tickets/1"), false);
  assert.equal(publicDestination("/topic/offer/sk/sport//admin"), false);
  assert.equal(publicDestination("/topic/offer/sk/sport/"), false);
  assert.equal(publicDestination("/topic/offer/sk/../sekret"), false);
  assert.equal(publicDestination("/user/queue/reply"), false);
  assert.equal(publicDestination(`/topic/offer/sk/market.x\nuser`), false);
});

// ------------------------------------------------------------------ harness
function makeCapture({ now = 1000, config = CONFIG } = {}) {
  const state = { now, emitted: [], denials: [], throttles: [], notices: [], docs: [], pending: [] };
  const capture = new SourceCapture({
    tabId: 7,
    generation: 3,
    path: "/stavkovanie/hokej",
    config,
    clock: () => state.now,
    emit: (message) => state.emitted.push(message),
    notice: (code, fields) => state.notices.push({ code, ...fields }),
    denial: (info) => state.denials.push(info),
    throttle: (info) => state.throttles.push(info),
    documentLoaded: (info) => state.docs.push(info),
    readBody: (requestId) => new Promise((resolve, reject) => state.pending.push({ requestId, resolve, reject })),
  });
  state.settle = async (requestId, body) => {
    const item = state.pending.find((entry) => entry.requestId === requestId);
    assert.ok(item, `žiadne čítanie tela pre ${requestId}`);
    state.pending = state.pending.filter((entry) => entry !== item);
    item.resolve(body);
    await new Promise((resolve) => setTimeout(resolve, 0));
  };
  return { capture, state };
}

test("12i. handshake 429 brzdí bez ws_refused, 403 zostáva terminálne", () => {
  for (const status of [429, 403]) {
    const { capture, state } = makeSocketHarness();
    capture.handleEvent("Network.webSocketFrameError", { requestId: "w1",
      errorMessage: `WebSocket handshake: Unexpected response code: ${status}` });
    if (status === 429) {
      assert.equal(state.emitted.find(m => m.type === "ws_error").code, "throttled");
      assert.equal(state.throttles[0].local, "ws_handshake");
      assert.equal(state.denials.length, 0);
    } else assert.equal(state.denials[0].code, "forbidden");
  }
});

test("12j. zatvorené sockety nevyčerpajú limit reconnectov", () => {
  const { capture, state } = makeCapture();
  for (let i = 0; i < 25; i++) {
    const requestId = `w${i}`;
    capture.handleEvent("Network.webSocketCreated", { requestId, url: `${WS}000/s${i}/websocket` });
    capture.handleEvent("Network.webSocketClosed", { requestId });
  }
  assert.equal(state.emitted.filter(m => m.type === "ws_open").length, 25);
});

test("14. plán zberu validuje verejné topics a fixture ids bez straty poradia", async () => {
  const { retryAfterSeconds, normalizeCollectorPlan } = await import("./protocol.js");
  assert.equal(typeof normalizeCollectorPlan, "function");
  assert.equal(retryAfterSeconds({ "retry-after": " 12 " }), 12);
  assert.equal(retryAfterSeconds({ "Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT" }), null);
  assert.equal(retryAfterSeconds({}), null);
  assert.equal(normalizeCollectorPlan(null), null);
  const topics = ["/topic/offer/sk/fixtures", "/topic/offer/sk/market.ufo:mtch:1"];
  assert.deepEqual(normalizeCollectorPlan({ topics: [topics[0], "/user/private", topics[1], topics[0]],
    fetch: ["ufo:mtch:1", "bad/id", "ufo:mtch:2", "ufo:mtch:1"] }),
  { topics, topicsSig: topics.join("\n"), fetch: ["ufo:mtch:1", "ufo:mtch:2"] });
});

test("15a. pacer rastie iba pri práci, znižuje pri chybách a latencii", async () => {
  const { RatePacer } = await import("./pacer.js");
  const busy = new RatePacer();
  for (let t = 0; t <= 31; t++) busy.take(t, 100);
  assert.equal(busy.rate, 2.5);
  const idle = new RatePacer();
  idle.take(0, 0); idle.take(31, 0);
  assert.equal(idle.rate, 2);
  busy.observe(32, { error: "network" });
  busy.observe(33, { status: 503 });
  busy.roll(61);
  assert.equal(busy.rate, 1.75);
  const slow = new RatePacer();
  slow.roll(0);
  for (let i = 0; i < 10; i++) slow.observe(1, { status: 200, ms: 100 });
  slow.roll(30);
  assert.equal(slow.baselineMs, 100);
  for (let i = 0; i < 10; i++) slow.observe(31, { status: 200, ms: 1500 });
  slow.roll(60);
  assert.equal(slow.rate, 1.4);
  assert.equal(slow.baselineMs, 100);
});

test("15d. plný dopyt prejde cez viac zlomkových AIMD okien", async () => {
  const { RatePacer } = await import("./pacer.js");
  const busy = new RatePacer();
  for (let t = 0; t <= 300; t++) busy.take(t, 100);
  assert.ok(busy.rate > 4, `tempo sa zaseklo na ${busy.rate}`);
  assert.ok(busy.increases >= 3);
});

test("15e. zlomok ani oneskorený tick nestrácajú tempo v minútovom okne", async () => {
  const { RatePacer } = await import("./pacer.js");
  for (const tick of [1, 1.7]) {
    const pacer = new RatePacer({ initialRate: 2.5, windowSec: 10000 });
    pacer.take(0, 100);
    let started = 0;
    for (let i = 1; i * tick < 60; i++) started += pacer.take(i * tick, 100);
    started += pacer.take(60, 100);
    assert.ok(Math.abs(started - 150) <= 1, `${tick}s tick vydal ${started} namiesto 150`);
  }
});

test("15b. 429 raz zníži rýchlosť za pauzu, ďalšia 429 pauzu predĺži", async () => {
  const { RatePacer } = await import("./pacer.js");
  const p = new RatePacer();
  p.throttle(10, 7);
  assert.equal(p.rate, 1);
  assert.equal(p.take(16, 10), 0);
  p.throttle(16, 7);
  assert.equal(p.rate, 1);
  assert.equal(p.pausedUntil, 23);
  assert.ok(p.take(23, 10) > 0);
  for (let t = 30; t < 100; t += 10) p.throttle(t, 5);
  assert.equal(p.rate, 0.2);
  assert.equal(p.stats(99).throttle_paused_until, null);
});

test("15c. rezervácie aj súčasné dokončenie detailov neprekročia rozpočet", async () => {
  const { collectorSlots } = await import("./pacer.js");
  const base = { queueBytes: 0, queueSize: 0, pending: 0,
    budgetBytes: 48e6, reserveBytes: 8e6, maxMessages: 10000 };
  for (const [change, expected] of [
    [{}, 6], [{ pending: 6 }, 0], [{ queueBytes: 40e6 }, 1],
    [{ queueBytes: 41e6 }, 0], [{ queueSize: 9999, pending: 1 }, 0],
  ]) assert.equal(collectorSlots({ ...base, ...change }), expected);
  const q = { ...base };
  for (let i = 0; i < 20; i++) {
    q.pending += collectorSlots(q);
    q.queueBytes += q.pending * 8e6;
    q.queueSize += q.pending;
    q.pending = 0;
    assert.ok(q.queueBytes <= 48e6);
    q.queueBytes = Math.max(0, q.queueBytes - 8e6);
    q.queueSize = Math.max(0, q.queueSize - 1);
  }
});

test("16. serializovaný zberač spravuje STOMP, REST, timeout a reconnect", async () => {
  const { collectorStep } = await import("./collector.js");
  // executeScript serializuje iba telo: žiadna modulová closure nesmie byť potrebná.
  const step = (0, eval)(`(${collectorStep.toString()})`);
  const saved = { WebSocket: globalThis.WebSocket, fetch: globalThis.fetch, now: Date.now };
  let now = 100000;
  const sockets = [], requests = [];
  class FakeWS {
    constructor(url) { this.url = url; this.readyState = 1; this.sent = []; sockets.push(this); }
    send(text) { this.sent.push(JSON.parse(text)[0]); }
  }
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  try {
    Date.now = () => now;
    globalThis.WebSocket = FakeWS;
    globalThis.fetch = (url, options) => new Promise((resolve, reject) => {
      requests.push({ url, options, resolve, reject });
      options.signal.addEventListener("abort", () => reject(new Error("aborted")));
    });
    delete globalThis.__fortunaCollector;
    const topics = ["/topic/offer/sk/fixtures", "/topic/offer/sk/market.ufo:mtch:1"];
    const cmd = { wsUrlBase: "ws://x/stomp/", apiBase: "http://api", topics,
      topicsSig: topics.join("\n"), fetch: [], hold: true };
    step(cmd);
    assert.equal(sockets.length, 0);
    assert.equal(requests.length, 0);
    cmd.hold = false;
    step(cmd);
    const ws = sockets[0];
    assert.match(ws.url, /^ws:\/\/x\/stomp\/\d{3}\/[a-z0-9]{8}\/websocket$/);
    ws.onmessage({ data: "o" });
    assert.equal(ws.sent[0], `CONNECT\naccept-version:1.2\nheart-beat:10000,10000\n\n${NUL}`);
    ws.onmessage({ data: 'a["CONNECTED\\nversion:1.2\\n\\n\\u0000"]' });
    const connected = step(cmd);
    assert.equal(connected.subscriptions, 2);
    assert.equal(ws.sent[1], `SUBSCRIBE\nid:sb-1\ndestination:/topic/offer/sk/fixtures\n\n${NUL}`);
    assert.equal(ws.sent[2], `SUBSCRIBE\nid:sb-2\ndestination:/topic/offer/sk/market.ufo\\cmtch\\c1\n\n${NUL}`);
    step({ ...cmd, topics: [topics[1]] });
    assert.equal(ws.sent[3], `UNSUBSCRIBE\nid:sb-1\n\n${NUL}`);
    now += 8000;
    step({ ...cmd, topics: null });
    assert.equal(ws.sent.at(-1), "\n");
    const detail = { ...cmd, topics: null, fetch: ["ufo:mtch:1"] };
    step(detail); step(detail);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "http://api/offer/markets/api/v1_0/fixture/ufo:mtch:1/markets");
    assert.equal(requests[0].options.credentials, "omit");
    assert.equal(requests[0].options.cache, "no-store");
    assert.deepEqual(requests[0].options.headers, { Accept: "application/json" });
    now += 125;
    let consumed = false;
    requests[0].resolve({ status: 200, arrayBuffer: async () => { consumed = true; return new ArrayBuffer(0); } });
    await settle();
    assert.equal(consumed, true);
    assert.deepEqual(step({ ...cmd, topics: null }).outcomes,
      [{ fid: "ufo:mtch:1", status: 200, ms: 125, error: null }]);
    step(detail);
    now += 30001;
    step({ ...cmd, topics: null });
    await settle();
    assert.equal(step({ ...cmd, topics: null }).outcomes[0].error, "timeout");
    ws.onclose();
    step({ ...cmd, topics: null });
    assert.equal(sockets.length, 1);
    now += 4999; step({ ...cmd, topics: null });
    assert.equal(sockets.length, 1);
    now++; step({ ...cmd, topics: null });
    assert.equal(sockets.length, 2);
    const ownSocket = sockets.at(-1);
    ownSocket.close = () => { ownSocket.closed = true; };
    step(detail);
    const request = requests.at(-1);
    assert.equal(step({ stop: true }).ws, "stopped");
    assert.equal(ownSocket.closed, true);
    assert.equal(request.options.signal.aborted, true);
    await settle();
    const requestCount = requests.length;
    assert.equal(step(cmd).ws, "stopped");
    assert.equal(sockets.length, 2);
    assert.equal(requests.length, requestCount);
  } finally {
    Object.assign(globalThis, { WebSocket: saved.WebSocket, fetch: saved.fetch });
    Date.now = saved.now;
    delete globalThis.__fortunaCollector;
  }
});

test("17. pomalé chybové telá držia skutočný limit 16 fetchov až do dokončenia", async () => {
  const { collectorStep } = await import("./collector.js");
  const step = (0, eval)(`(${collectorStep.toString()})`);
  const saved = globalThis.fetch;
  const requests = [];
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  try {
    delete globalThis.__fortunaCollector;
    globalThis.fetch = (url, options) => {
      const request = { url };
      requests.push(request);
      return Promise.resolve({ status: 503, arrayBuffer: () => new Promise((resolve, reject) => {
        request.finish = resolve;
        options.signal.addEventListener("abort", () => reject(new Error("aborted")));
      }) });
    };
    const command = { topics: [], topicsSig: "", hold: false, apiBase: "http://api", fetch: [] };
    for (let batch = 0; batch < 4; batch++) {
      step({ ...command, fetch: Array.from({ length: 6 }, (_, n) => `ufo:mtch:${batch * 6 + n}`) });
      await settle();
    }
    assert.equal(requests.length, 16);
    assert.equal(step(command).inflight, 16);
    requests[0].finish(new ArrayBuffer(0));
    await settle();
    const result = step({ ...command, fetch: ["ufo:mtch:next"] });
    assert.equal(result.inflight, 16);
    assert.equal(requests.length, 17);
    assert.equal(result.outcomes[0].status, 503);
    await settle();
  } finally {
    for (const request of globalThis.__fortunaCollector.inflight.values()) request.controller.abort();
    await settle();
    globalThis.fetch = saved;
    delete globalThis.__fortunaCollector;
  }
});

test("18. očakávané štruktúrne 404 nezvyšujú httpErrors, ostatné chyby áno", async () => {
  const event = { addListener() {} };
  const context = vm.createContext({
    ...await import("./protocol.js"), ...await import("./config.js"),
    crypto, setTimeout: () => 1, clearTimeout() {},
    chrome: {
      runtime: { getManifest: () => ({ version: "test" }), onMessage: event, onStartup: event, onInstalled: event },
      storage: { local: { get: () => new Promise(() => {}) }, onChanged: event },
      debugger: { onEvent: event, onDetach: event },
      tabs: { onUpdated: event, onRemoved: event },
      alarms: { create() {}, onAlarm: event },
    },
  });
  const source = await readFile(new URL("./background.js", import.meta.url), "utf8");
  vm.runInContext(source.replace(/^import[\s\S]*?from "[^"]+";\n/gm, ""), context);
  vm.runInContext(`
    run = { httpErrors: 0, expectedRest404: 0, httpErrorCodes: {} };
    const capture = {};
    const tab = { capture, source: { seq: 0, queue: new MessageQueue({ maxMessages: 100, maxBytes: 1000000 }) } };
  `, context);
  const emit = (path, status = 404) => vm.runInContext(
    `emitCapture(tab, capture, { type: "rest_error", status: ${status}, code: "http_error",
      url_path: ${JSON.stringify("/offer/structure/api/v1_0/" + path)} });`, context);
  for (const prefix of ["", "live/"]) {
    for (const path of ["sport/id/races", "tournament/id/matches", "tournament/id",
                        "category/id", "sport/id/tournaments"]) emit(prefix + path);
  }
  assert.equal(vm.runInContext("run.expectedRest404", context), 10);
  assert.equal(vm.runInContext("run.httpErrors", context), 0);
  for (const path of ["live/sports", "codebook/timeFilters", "tournament/id/matches/extra"]) emit(path);
  emit("tournament/id", 500);
  vm.runInContext(`emitCapture(tab, capture, { type: "rest_error", status: 404,
    url_path: "/offer/markets/api/v1_0/fixture/id/markets" });`, context);
  assert.equal(vm.runInContext("run.httpErrors", context), 5);
});

test("19. uvoľnený slot zberu sa doplní hneď po zachytení detailu, bez súbežného kroku", async () => {
  const event = { addListener() {} };
  const steps = [];
  const context = vm.createContext({
    ...await import("./protocol.js"), ...await import("./config.js"), ...await import("./pacer.js"),
    collectorStep() {}, crypto, setTimeout: () => 1, clearTimeout() {},
    chrome: {
      runtime: { getManifest: () => ({ version: "test" }), onMessage: event, onStartup: event, onInstalled: event },
      storage: { local: { get: () => new Promise(() => {}) }, onChanged: event },
      debugger: { onEvent: event, onDetach: event },
      tabs: { onUpdated: event, onRemoved: event },
      alarms: { create() {}, onAlarm: event },
      scripting: { executeScript: async ({ args }) => {
        steps.push([...args[0].fetch]);
        return [{ result: { inflight: 0, outcomes: [], topicsSig: "" } }];
      } },
    },
  });
  const source = await readFile(new URL("./background.js", import.meta.url), "utf8");
  vm.runInContext(source.replace(/^import[\s\S]*?from "[^"]+";\n/gm, ""), context);
  vm.runInContext(`
    const sent = nowSeconds();
    run = { phase: "running", paused: false, details: 0, pacer: new RatePacer({ initialRate: 10 }),
      collector: { pending: new Map([["ufo:mtch:a", sent]]), recent: new Map([["ufo:mtch:a", sent]]),
        stepping: false, plan: { fetch: ["ufo:mtch:a", "ufo:mtch:b", "ufo:mtch:c"], topics: [], topicsSig: "" },
        result: null, failures: 0, fetches: 0, fetchErrors: 0 } };
    const capture = {};
    const tab = { role: "collector", state: "collecting", tabId: 7, capture,
      source: { seq: 0, queue: new MessageQueue({ maxMessages: 100, maxBytes: 1000000 }) } };
    const detail = (fid) => emitCapture(tab, capture, { type: "rest", status: 200,
      url_path: "/offer/markets/api/v1_0/fixture/" + fid + "/markets" });
  `, context);
  vm.runInContext(`detail("ufo:mtch:a")`, context);
  assert.deepEqual(steps, [["ufo:mtch:b"]], "uvoľnený slot musí čakať najviac na zachytenie, nie na 1 s tick");
  vm.runInContext(`detail("ufo:mtch:b")`, context);
  assert.equal(steps.length, 1, "počas bežiaceho kroku sa nesmie spustiť ďalší");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(vm.runInContext("run.collector.stepping", context), false);
});

test("20. dokument dokončí navigáciu aj pri presmerovaní, iframe ani opakovaný load ju nepredĺžia", async () => {
  for (const canonicalFirst of [false, true]) {
    const event = { addListener() {} };
    const context = vm.createContext({
      ...await import("./protocol.js"), ...await import("./config.js"), canonicalFirst,
      crypto, setTimeout: () => 1, clearTimeout() {},
      chrome: {
        runtime: { getManifest: () => ({ version: "test" }), onMessage: event, onStartup: event, onInstalled: event },
        storage: { local: { get: () => new Promise(() => {}) }, onChanged: event },
        debugger: { onEvent: event, onDetach: event },
        tabs: { onUpdated: event, onRemoved: event },
        alarms: { create() {}, onAlarm: event },
      },
    });
    const source = await readFile(new URL("./background.js", import.meta.url), "utf8");
    vm.runInContext(source.replace(/^import[\s\S]*?from "[^"]+";\n/gm, ""), context);
    vm.runInContext(`
      run = { settings: { detail_timeout_sec: 25 }, policy: { record() {} },
        queuedIds: new Set(["league"]), completed: 0, failed: 0 };
      const capture = { options: { path: "/stavkovanie/hokej" } };
      const tab = { capture, generation: 1, navStartedAt: 100, docLoadedAt: 0, structureCount: 1,
        lastStructureAt: 100, deadline: 125, state: "navigating",
        target: { id: "league", kind: "tournament", url: "https://www.ifortuna.sk/stavkovanie/hokej" },
        source: { path: canonicalFirst ? "/stavkovanie/hokej/kanonicky" : "/stavkovanie/hokej", seq: 0,
          queue: new MessageQueue({ maxMessages: 100, maxBytes: 1000000 }) } };
      inventory.set("league", { status: "active" });
      onDocumentLoaded(tab, capture, { at: 100, status: 500, url_path: "/stavkovanie/hokej" });
    `, context);
    assert.equal(vm.runInContext("tab.docLoadedAt", context), 0, "chyba dokumentu nie je úspešné načítanie");
    vm.runInContext(`
      onDocumentLoaded(tab, capture, { at: 100, status: 200, url_path: "/stavkovanie/hokej" });
      tab.source.path = "/stavkovanie/hokej/kanonicky";
      onDocumentLoaded(tab, capture, { at: 124, status: 200, url_path: "/widget" });
      onDocumentLoaded(tab, capture, { at: 124, status: 200, url_path: "/stavkovanie/hokej" });
    `, context);
    assert.equal(vm.runInContext("tab.docLoadedAt", context), 100, `CDP load po zmene cesty: ${canonicalFirst}`);
    await vm.runInContext("advanceTab(tab, 125)", context);
    assert.equal(vm.runInContext("run.completed", context), 1, `kanonická cesta pred CDP load: ${canonicalFirst}`);
    assert.equal(vm.runInContext("run.failed", context), 0);
    assert.equal(vm.runInContext("tab.source.queue.size", context), 0);
  }
});

test("21. HTTP chyba dokumentu sa nesmie označiť ako úspešný load", () => {
  const { capture, state } = makeCapture();
  capture.handleEvent("Network.requestWillBeSent", { requestId: "doc", type: "Document",
    request: { url: ORIGIN + "/" }, wallTime: 1000, timestamp: 5 });
  capture.handleEvent("Network.responseReceived", { requestId: "doc",
    response: { url: ORIGIN + "/", status: 500 }, timestamp: 5.1 });
  capture.handleEvent("Network.loadingFinished", { requestId: "doc", timestamp: 5.2 });
  assert.equal(state.docs[0].status, 500);
});

// ------------------------------------------------------------------ runner
let failures = 0;
let index = 0;
for (const item of pending) {
  index += 1;
  try {
    const result = item.fn();
    if (result && typeof result.then === "function") await result;
    process.stdout.write(`ok ${index} – ${item.name}\n`);
  } catch (error) {
    failures += 1;
    process.stdout.write(`FAIL ${index} – ${item.name}\n    ${error && error.stack ? error.stack.split("\n").slice(0, 3).join("\n    ") : error}\n`);
  }
}
process.stdout.write(failures ? `\n${failures} z ${pending.length} scénarov zlyhalo\n` : `\nOK: ${pending.length} behavior scénarov\n`);
if (failures) process.exitCode = 1;
