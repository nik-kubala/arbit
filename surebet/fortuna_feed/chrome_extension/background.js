// Vlastné karty: navigačné karty iba hľadajú zápasy, zberová karta (role collector)
// si sama vyžiada kurzy (jeden STOMP WebSocket + REST detaily) podľa plánu z Pythonu.
import { CONFIG, LIMITS } from "./config.js";
import { TargetCapture, WORKER_ATTACH, resumeWorker } from "./targets.js";
import { RatePacer, collectorSlots } from "./pacer.js";
import { collectorStep } from "./collector.js";
import {
  AdaptivePolicy,
  MessageQueue,
  ackAllowsRetire,
  clampSettings,
  filterHrefs,
  mergeInventory,
  normalizeCollectorPlan,
  normalizeTargets,
  pagePath,
  publicPageUrl,
  restorePlan,
  sameOwnedTarget,
  validateAck,
} from "./protocol.js";

const INSTANCE = crypto.randomUUID();
const VERSION = chrome.runtime.getManifest().version;
const CONTROL_PATH = "/api/browser/control";
const INGEST_PATH = "/api/browser/ingest";
const LOOPBACK_RE = /^http:\/\/(?:127\.0\.0\.1|localhost):\d{2,5}$/;
const WS_PREFIX_RE = /^wss?:\/\/[A-Za-z0-9.:[\]-]{1,120}\/[A-Za-z0-9._/-]{0,60}$/;
const PAGE_TARGET_KINDS = new Set(["entry", "sport", "category", "tournament"]);
const DENIAL_REASONS = new Set(["denied_403", "denied", "challenge", "ws_refused", "stomp_error"]);
const CAPTURE_LOSS_REASONS = new Set(["queue_overflow", "capture_gap", "capture_invalidated"]);
const NON_REPORTING_REASONS = new Set(["controller_stop", "controller_idle", "controller_changed", "controller_restart",
  "receiver_epoch_changed", "receiver_auth_failed", "receiver_unreachable"]);
const LATENCY_SAMPLES = 1000;
const DETAIL_PATH_RE = /^\/offer\/markets\/api\/v1_0\/fixture\/([^/]+)\/markets$/;

let config = CONFIG;
let store = { token: "", receiverUrl: "", lastCommandId: "", lastRunId: "", denied: null, testConfig: null };
let run = null;
let inventory = new Map();
let targetsRevision = null;
let localState = "UNPAIRED";
let stopReason = null;
let lastError = null;
let lastControl = null;
let connection = { ok: false, failures: 0, authFailed: false, errorCode: null, lastControlAt: null, lastIngestAt: null };
let flush = { running: false, timer: null, failures: 0, once: false, pausedSince: null };
let timers = { poll: null, tick: null };

// ------------------------------------------------------------------ pomôcky
const nowSeconds = () => Date.now() / 1000;
const short = (value, limit = 60) => (typeof value === "string" ? value.slice(0, limit) : null);

async function safeGetTab(tabId) {
  try {
    return await chrome.tabs.get(tabId);
  } catch (error) {
    return null;
  }
}

async function closeTab(tabId) {
  try {
    await chrome.tabs.remove(tabId);
  } catch (error) {
    // karta už bola zavretá
  }
}

async function detachDebugger(tabId) {
  try {
    await chrome.debugger.detach({ tabId });
  } catch (error) {
    // nebolo pripojené
  }
}

function safeOrigin(value) {
  if (typeof value !== "string" || !value || value.length > 200) return null;
  try {
    const parts = new URL(value);
    if (parts.protocol !== "http:" && parts.protocol !== "https:") return null;
    if (parts.origin !== value && `${parts.origin}/` !== value) return null;
    return parts.origin;
  } catch (error) {
    return null;
  }
}

function safeWsPrefix(value) {
  if (typeof value !== "string" || !value || value.length > 200) return null;
  let normalized = value;
  if (value.startsWith("http://")) normalized = `ws://${value.slice(7)}`;
  else if (value.startsWith("https://")) normalized = `wss://${value.slice(8)}`;
  return WS_PREFIX_RE.test(normalized) ? normalized : null;
}

// Test override (chrome.storage.local {testConfig}) aj temp kópia config.js; produkciu nemení.
function applyOverride(base, override) {
  const merged = { ...base, pageOrigins: [...base.pageOrigins], apiOrigins: [...base.apiOrigins], wsPrefixes: [...base.wsPrefixes] };
  if (!override || typeof override !== "object") return merged;
  for (const key of ["pageOrigins", "apiOrigins"]) {
    if (!Array.isArray(override[key])) continue;
    const values = override[key].map(safeOrigin).filter(Boolean);
    if (values.length) merged[key] = values;
  }
  if (Array.isArray(override.wsPrefixes)) {
    const values = override.wsPrefixes.map(safeWsPrefix).filter(Boolean);
    if (values.length) merged.wsPrefixes = values;
  }
  if (typeof override.receiverUrl === "string" && LOOPBACK_RE.test(override.receiverUrl)) merged.receiverUrl = override.receiverUrl;
  return merged;
}

async function loadConfig() {
  const local = await chrome.storage.local.get(["testConfig"]);
  store.testConfig = local.testConfig && typeof local.testConfig === "object" ? local.testConfig : null;
  config = applyOverride(CONFIG, store.testConfig);
}

async function loadStore() {
  const local = await chrome.storage.local.get(["token", "receiverUrl", "lastCommandId", "lastRunId", "denied"]);
  store.token = typeof local.token === "string" ? local.token : "";
  store.receiverUrl = typeof local.receiverUrl === "string" && LOOPBACK_RE.test(local.receiverUrl) ? local.receiverUrl : "";
  store.lastCommandId = typeof local.lastCommandId === "string" ? local.lastCommandId : "";
  store.lastRunId = typeof local.lastRunId === "string" ? local.lastRunId : "";
  store.denied = local.denied && typeof local.denied === "object" ? local.denied : null;
}

async function persistStore() {
  await chrome.storage.local.set({
    token: store.token,
    receiverUrl: store.receiverUrl,
    lastCommandId: store.lastCommandId,
    lastRunId: store.lastRunId,
    denied: store.denied,
  });
}

const receiverBase = () => (store.receiverUrl || config.receiverUrl).replace(/\/+$/, "");

// ------------------------------------------------------------------ štart / reštart
const bootstrap = (async () => {
  await loadConfig();
  await loadStore();
  const session = await chrome.storage.session.get(["activeRun"]);
  const plan = restorePlan(session.activeRun);
  if (plan.action === "stand_down") {
    await standDown(plan);   // localState ostáva ERROR, kým server nevyžiada nový explicitný Start
  } else {
    localState = store.token ? (store.denied ? "ERROR" : "READY") : "UNPAIRED";
  }
  schedulePoll(0);
})();

// Reštart service workera/Chrome nikdy neobnoví beh: karty len overene zavrieme a čakáme na nový Start.
async function standDown(plan) {
  localState = "ERROR";
  stopReason = plan.reason || "worker_restart";
  for (const item of plan.tabs) {
    const tab = await safeGetTab(item.tabId);
    if (!tab) continue;
    const url = tab.pendingUrl || tab.url || "";
    if (url === "about:blank" || sameOwnedTarget(url, item.expectedUrl, config.pageOrigins)) {
      await detachDebugger(item.tabId);
      await closeTab(item.tabId);
    }
  }
  if (plan.runId) store.lastRunId = plan.runId;
  if (plan.commandId) store.lastCommandId = plan.commandId;
  await persistStore();
  await chrome.storage.session.remove(["activeRun"]);
}

function sessionRecord() {
  if (!run) return null;
  return {
    runId: run.runId,
    commandId: run.commandId,
    epoch: run.epoch,
    phase: run.phase,
    startedAt: run.startedAt,
    settings: { ...run.settings },
    tabs: [...run.tabs.values()].map((tab) => ({
      tabId: tab.tabId,
      expectedUrl: tab.expectedUrl,
      kind: tab.target ? tab.target.kind : null,
    })),
  };
}

async function persistSession() {
  const record = sessionRecord();
  if (record) await chrome.storage.session.set({ activeRun: record });
  else await chrome.storage.session.remove(["activeRun"]);
}

// ------------------------------------------------------------------ control poll
function schedulePoll(delay = null) {
  clearTimeout(timers.poll);
  if (!store.token) {
    timers.poll = null;
    return;
  }
  const wait = delay === null ? pollDelay() : delay;
  timers.poll = setTimeout(() => {
    timers.poll = null;
    void pollControl();
  }, Math.max(250, wait));
}

function pollDelay() {
  if (run) return LIMITS.pollActiveMs;
  if (connection.authFailed || connection.failures > 2) return LIMITS.pollBackoffMs;
  return LIMITS.pollIdleMs;
}

async function pollControl() {
  await bootstrap;
  if (!store.token) return;
  const revision = targetsRevision === null ? "" : String(targetsRevision);
  const reason = stopReason ? short(stopReason, 40) : "";
  // Identita behu/štartu patrí k stavu: server podľa Zhody run+command rozlíši aktuálny beh
  // od zastaraného hlásenia a nechá nový explicitný Start po reštarte workera.
  const runId = run ? run.runId : store.lastRunId;
  const commandId = run ? run.commandId : store.lastCommandId;
  const url = `${receiverBase()}${CONTROL_PATH}?targets_revision=${encodeURIComponent(revision)}&state=${encodeURIComponent(localState)}&reason=${encodeURIComponent(reason)}&run_id=${encodeURIComponent(runId || "")}&command_id=${encodeURIComponent(commandId || "")}`;
  let response;
  try {
    // Extension GET s host permission nemá Origin; POST zachová presné párovanie pôvodu aj tokenu.
    response = await fetch(url, { method: "POST", headers: { "X-Fortuna-Token": store.token }, cache: "no-store", signal: AbortSignal.timeout(8000) });
  } catch (error) {
    markControlFailure("network");
    schedulePoll();
    return;
  }
  if (response.status === 401 || response.status === 403) {
    markControlFailure(`http_${response.status}`, true);
    schedulePoll();
    return;
  }
  if (!response.ok) {
    markControlFailure(`http_${response.status}`);
    schedulePoll();
    return;
  }
  const value = await response.json().catch(() => null);
  if (!value || typeof value !== "object") {
    markControlFailure("invalid");
    schedulePoll();
    return;
  }
  connection.ok = true;
  connection.failures = 0;
  connection.authFailed = false;
  connection.errorCode = null;
  connection.lastControlAt = nowSeconds();
  lastControl = {
    action: typeof value.action === "string" ? value.action : "idle",
    command_id: short(String(value.command_id ?? ""), 40),
    run_id: short(typeof value.run_id === "string" ? value.run_id : "", 40),
    targets_revision: value.targets_revision ?? null,
    at: connection.lastControlAt,
  };
  await handleControl(value);
  schedulePoll();
}

function markControlFailure(code, auth = false) {
  connection.ok = false;
  connection.failures += 1;
  connection.errorCode = code;
  if (auth) connection.authFailed = true;
  if (run) pauseRun(code);
}

function pauseRun(reason) {
  if (!run || run.paused) return;
  run.paused = true;
  run.pausedReason = reason;
  flush.pausedSince = nowSeconds();
  localState = "PAUSED";
  void emitScheduler(true);
}

function resumeRun() {
  if (!run || !run.paused) return;
  run.paused = false;
  run.pausedReason = null;
  flush.pausedSince = null;
  localState = "RUNNING";
  void emitScheduler(true);
}

async function handleControl(value) {
  const epoch = typeof value.receiver_epoch === "string" ? value.receiver_epoch : "";
  const action = typeof value.action === "string" ? value.action : "idle";
  const commandId = short(String(value.command_id ?? ""), 80) || "";
  const runId = typeof value.run_id === "string" ? value.run_id : null;
  if (run && epoch && epoch !== run.epoch) {
    await stopRun("receiver_epoch_changed", { closeTabs: true, report: false });
    return;
  }
  if (run && runId && runId !== run.runId) {
    await stopRun("controller_changed", { closeTabs: true, report: false });
    return;
  }
  if (action === "start") {
    if (!commandId || !runId) return;
    // Ten istý aktívny beh: server môže poslať novšiu autoritatívnu množinu cieľov (napr. keď
    // prvý zoznam obsahoval iba homepage). Prijme sa bez reštartu a bez replay guardu nižšie.
    if (run && run.commandId === commandId) {
      if (value.collector !== undefined) {
        const plan = normalizeCollectorPlan(value.collector);
        if (plan) run.collector.plan = plan;
      }
      const nextRevision = Number.isInteger(value.targets_revision) ? value.targets_revision : null;
      if (Array.isArray(value.targets) && nextRevision !== null && nextRevision !== targetsRevision) {
        targetsRevision = nextRevision;
        adoptTargets(value.targets);
        void ensureTabs();
        await emitScheduler(true);
        await persistSession();
      }
      return;
    }
    if (commandId === store.lastCommandId) return;   // replay ani opakovaný Start sa nikdy nezopakuje
    if (run) await stopRun("controller_restart", { closeTabs: true, report: false });
    await startRun({ runId, commandId, epoch, settings: value.settings, targets: value.targets, revision: value.targets_revision });
    return;
  }
  if (action === "stop") {
    if (run) await stopRun("controller_stop", { closeTabs: true, report: false });
    if (commandId) {
      store.lastCommandId = commandId;
      await persistStore();
    }
    return;
  }
  if (run) await stopRun("controller_idle", { closeTabs: true, report: false });
}

async function startRun({ runId, commandId, epoch, settings, targets, revision }) {
  const resolved = clampSettings(settings);
  run = {
    runId,
    commandId,
    epoch,
    settings: resolved,
    phase: "starting",
    stopRequested: null,
    tabs: new Map(),
    retiring: [],
    liveQueue: [],
    prematchQueue: [],
    queuedIds: new Set(),
    notices: {},
    offsite: 0,
    completed: 0,
    failed: 0,
    rejectedTargets: 0,
    cycles: 0,
    structure: 0,
    details: 0,
    delivered: 0,
    httpErrors: 0,
    httpErrorCodes: {},
    expectedRest404: 0,
    httpObserved: 0,
    latencyMs: null,
    latencySamples: [],
    startedAt: nowSeconds(),
    lastStatsAt: 0,
    lastSessionAt: 0,
    idleSince: 0,
    liveStreak: 0,
    attachFailures: 0,
    deniedAt: null,
    paused: false,
    pausedReason: null,
    collector: { nextCreateAt: 0, stepping: false, failures: 0,
      plan: { topics: [], topicsSig: "", fetch: [] }, recent: new Map(), pending: new Map(),
      result: null, fetches: 0, fetchErrors: 0 },
    pacer: new RatePacer(),
    throttles: 0,
    policy: new AdaptivePolicy(resolved, { windowSec: LIMITS.rampWindowSec, reduceTimeouts: LIMITS.reduceTimeouts, reduceFaults: LIMITS.reduceFaults }),
  };
  inventory = new Map();
  targetsRevision = Array.isArray(targets) && Number.isInteger(revision) ? revision : null;
  store.lastCommandId = commandId;
  store.lastRunId = runId;
  store.denied = null;
  stopReason = null;
  lastError = null;
  localState = "STARTING";
  await persistStore();
  await persistSession();
  adoptTargets(targets);
  run.phase = "running";
  localState = "RUNNING";
  await ensureTabs();
  ensureTick();
  await emitScheduler(true);
  await persistSession();
  schedulePoll(0);
}

// ------------------------------------------------------------------ vlastníctvo kariet
function makeTab(tabId, role = "nav") {
  return {
    tabId,
    role,
    generation: 0,
    capture: null,
    target: null,
    expectedUrl: "about:blank",
    redirectedTo: null,
    state: "allocating",
    navStartedAt: 0,
    lastNavAt: 0,
    deadline: 0,
    docLoadedAt: 0,
    outcomeAt: 0,
    structureCount: 0,
    lastStructureAt: 0,
    anchorScheduled: 0,
    seenHrefs: new Set(),
    retired: false,
    source: {
      seq: 0,
      generation: 0,
      path: "/",
      retiring: false,
      queue: new MessageQueue({ maxMessages: LIMITS.maxQueueMessages, maxBytes: LIMITS.maxQueueBytes }),
    },
  };
}

function activeTabCount() {
  if (!run) return 0;
  let count = 0;
  for (const tab of run.tabs.values()) if (tab.role === "nav" && tab.state !== "closing") count += 1;
  return count;
}

function firstActiveTab() {
  if (!run) return null;
  for (const tab of run.tabs.values()) if (tab.state !== "closing") return tab;
  return run.retiring.length ? run.retiring[0] : null;
}

function pickIdleTab() {
  if (!run) return null;
  let candidate = null;
  for (const tab of run.tabs.values()) {
    if (tab.role !== "nav" || tab.state !== "idle") continue;
    if (!candidate || tab.lastNavAt < candidate.lastNavAt) candidate = tab;
  }
  return candidate;
}

async function ensureTabs() {
  const active = run;
  if (!active || active.phase !== "running" || active.paused || active.ensuringTabs) return;
  active.ensuringTabs = true;
  try {
    const desired = Math.max(LIMITS.hardMinTabs, Math.min(active.policy.targetTabs, active.settings.max_tabs));
    let owned = activeTabCount();
    while (owned < desired && run === active && active.phase === "running") {
      const tab = await createOwnedTab();
      if (!tab) break;
      owned += 1;
    }
    while (owned > desired && run === active) {
      const tab = pickIdleTab();
      if (!tab) break;
      await closeOwnedTab(tab, "reduce", true);
      owned -= 1;
    }
  } finally {
    active.ensuringTabs = false;
  }
}

// Nová karta vždy: about:blank -> attach -> Network.enable -> (až potom) navigácia na cieľ.
async function createOwnedTab(role = "nav") {
  const active = run;
  if (!run) return null;
  let created;
  try {
    created = await chrome.tabs.create({ url: "about:blank", active: false });
  } catch (error) {
    run.attachFailures += 1;
    await stopRun("tab_create_failed", { closeTabs: true, report: true });
    return null;
  }
  const tabId = created && created.id;
  if (!Number.isInteger(tabId)) {
    await stopRun("tab_create_failed", { closeTabs: true, report: true });
    return null;
  }
  if (run !== active || active.phase !== "running") {
    const current = await safeGetTab(tabId);
    if (current && (current.pendingUrl || current.url) === "about:blank") await closeTab(tabId);
    return null;
  }
  const tab = makeTab(tabId, role);
  run.tabs.set(tabId, tab);
  try {
    try {
      await chrome.debugger.attach({ tabId }, "1.3");
    } catch (error) {
      if (!/already attached/i.test(String(error && error.message ? error.message : error))) throw error;
    }
    await chrome.debugger.sendCommand({ tabId }, "Network.enable", { maxTotalBufferSize: 64000000, maxResourceBufferSize: 8000000 });
    await chrome.debugger.sendCommand({ tabId }, "Target.setAutoAttach", WORKER_ATTACH);
    if (role === "collector") {
      try { await chrome.tabs.update(tabId, { autoDiscardable: false }); } catch (error) {}
    }
  } catch (error) {
    active.tabs.delete(tabId);
    await detachDebugger(tabId);
    const current = await safeGetTab(tabId);
    if (current && (current.pendingUrl || current.url) === "about:blank") await closeTab(tabId);
    if (run === active && active.phase === "running") {
      active.attachFailures += 1;
      if (active.attachFailures >= 3) await stopRun("debugger_unavailable", { closeTabs: true, report: true });
    }
    return null;
  }
  if (run !== active || active.phase !== "running" || tab.retired) {
    await detachDebugger(tabId);
    return null;
  }
  run.attachFailures = 0;
  enqueue(tab, { type: "attached", at: nowSeconds(), path: tab.source.path });
  void persistSession();
  return tab;
}

function collectorTab() {
  if (!run) return null;
  for (const tab of run.tabs.values()) {
    if (tab.role === "collector" && tab.state !== "closing") return tab;
  }
  return null;
}

async function ensureCollector(now) {
  if (!run || run.phase !== "running") return;
  const active = run;
  const collector = active.collector;
  let tab = collectorTab();
  if ((!tab || tab.state === "allocating" || tab.state === "idle") &&
      (active.paused || active.pacer.pausedUntil > now)) return;
  if (!tab) {
    if (now < collector.nextCreateAt) return;
    collector.nextCreateAt = now + LIMITS.collectorRetrySec;
    tab = await createOwnedTab("collector");
    if (!tab || run !== active) return;
    collector.pending.clear();
    collector.result = null;
  }
  if (tab.state === "allocating" || tab.state === "idle") {
    await beginNavigation(tab, { id: "collector:home", url: `${config.pageOrigins[0]}/`, kind: "collector", live: false });
  } else if (tab.state === "navigating") {
    if (tab.docLoadedAt) {
      tab.state = "collecting";
      collector.result = null;
      collector.failures = 0;
    } else if (now > tab.deadline) await closeOwnedTab(tab, "collector_timeout", true);
  }
  if (tab.state === "collecting" && !collector.stepping) void stepCollector(tab);
}

async function stepCollector(tab) {
  const active = run;
  if (!active) return;
  const collector = active.collector;
  collector.stepping = true;
  try {
    const now = nowSeconds();
    for (const [fid, at] of collector.recent) if (now - at > 60) collector.recent.delete(fid);
    for (const [fid, at] of collector.pending) {
      if (now - at > LIMITS.collectorPendingSec) collector.pending.delete(fid);
    }
    const hold = active.paused || active.pacer.pausedUntil > now;
    const slots = Math.min(16 - (collector.result ? collector.result.inflight : 0), collectorSlots({
      queueBytes: tab.source.queue.bytes, queueSize: tab.source.queue.size, pending: collector.pending.size,
      budgetBytes: LIMITS.collectorQueueBudgetBytes, reserveBytes: LIMITS.detailMaxBytes,
      maxMessages: LIMITS.collectorQueueMessages,
    }));
    const plan = collector.plan;
    const demand = plan.fetch.filter(fid => !collector.pending.has(fid) &&
      !(now - (collector.recent.get(fid) ?? -Infinity) < LIMITS.collectorRecentSec));
    const n = hold ? 0 : active.pacer.take(now, Math.min(demand.length, slots));
    const fetch = demand.slice(0, n);
    for (const fid of fetch) {
      collector.recent.set(fid, now);
      collector.pending.set(fid, now);
    }
    const command = { wsUrlBase: config.wsPrefixes[0], apiBase: config.apiOrigins[0], hold,
      topics: collector.result && collector.result.topicsSig === plan.topicsSig ? null : plan.topics,
      topicsSig: plan.topicsSig, fetch };
    const [injection] = await chrome.scripting.executeScript({
      target: { tabId: tab.tabId, allFrames: false }, func: collectorStep, args: [command],
    });
    if (run !== active || tab.state !== "collecting") return;
    const result = injection && injection.result;
    if (!result || typeof result !== "object") throw new Error("collector_result");
    collector.result = result;
    collector.failures = 0;
    for (const outcome of result.outcomes) {
      active.pacer.observe(nowSeconds(), outcome);
      collector.fetches++;
      if (outcome.error || outcome.status !== 200) collector.fetchErrors++;
    }
  } catch (error) {
    if (run === active && ++collector.failures >= LIMITS.collectorStepFailures) {
      collector.failures = 0;
      await closeOwnedTab(tab, "collector_failed", true);
    }
  } finally {
    collector.stepping = false;
  }
}

async function verifyOwned(tab) {
  if (!run || tab.retired) return false;
  if (run.tabs.get(tab.tabId) !== tab) return false;
  const current = await safeGetTab(tab.tabId);
  if (!current) return false;
  const url = current.pendingUrl || current.url || "";
  if (!url || url === "about:blank") return true;
  // Vlastníctvo = karta je na našej očakávanej ceste; hocijaká iná verejná URL je cudzia navigácia.
  return sameOwnedTarget(url, tab.expectedUrl, config.pageOrigins);
}

function retireCapture(tab) {
  if (!tab.capture) return;
  if (run) run.httpObserved += tab.capture.httpRequests;
  tab.capture.retire();
  tab.capture = null;
}

async function beginNavigation(tab, target) {
  if (!run || run.phase !== "running" || run.paused || run.pacer.pausedUntil > nowSeconds()) return false;
  if (!(await verifyOwned(tab))) {
    await retireTab(tab, "ownership_lost");
    notice(run, "ownership_lost", {});
    return false;
  }
  if (!run || run.phase !== "running" || run.paused || run.pacer.pausedUntil > nowSeconds()) return false;
  // Seq začína na 1 pre každú (client, run, tab, generation); nová generácia sa smie začať len
  // vtedy, keď predošlá už nemá neodoslané správy, inak by sa staré rámy poslali pod novou identitou.
  if (tab.source.queue.size) {
    scheduleFlush();
    return false;
  }
  const url = publicPageUrl(target.url, config.pageOrigins) || target.url;
  const generation = tab.generation + 1;
  tab.generation = generation;
  tab.source.generation = generation;
  tab.source.seq = 0;
  tab.source.path = pagePath(url) || "/";
  tab.target = target;
  tab.expectedUrl = url;
  tab.redirectedTo = null;
  tab.state = "navigating";
  tab.navStartedAt = nowSeconds();
  tab.lastNavAt = tab.navStartedAt;
  tab.deadline = tab.navStartedAt + run.settings.detail_timeout_sec;
  tab.docLoadedAt = 0;
  tab.outcomeAt = 0;
  tab.structureCount = 0;
  tab.lastStructureAt = 0;
  tab.anchorScheduled = 0;
  tab.seenHrefs = new Set();
  retireCapture(tab);
  let capture = null;
  capture = new TargetCapture({
    tabId: tab.tabId,
    generation,
    path: tab.source.path,
    config,
    clock: nowSeconds,
    emit: (message) => emitCapture(tab, capture, message),
    notice: (code, fields) => captureNotice(tab, capture, code, fields),
    denial: (info) => onDenial(tab, capture, info),
    throttle: (info) => onThrottle(tab, capture, info),
    sendCommand: (target, method, params) => chrome.debugger.sendCommand(target, method, params),
    detachDebugger: (target) => chrome.debugger.detach(target),
    documentLoaded: (info) => onDocumentLoaded(tab, capture, info),
    mainRedirect: (url) => onMainRedirect(tab, capture, url),
  });
  tab.capture = capture;
  enqueue(tab, { type: "attached", at: nowSeconds(), path: tab.source.path });
  try {
    await chrome.tabs.update(tab.tabId, { url, active: false });
  } catch (error) {
    await retireTab(tab, "tab_closed");
    return false;
  }
  scheduleAnchorRead(tab);
  return true;
}

async function closeOwnedTab(tab, reason, doClose) {
  if (tab.retired) return;
  tab.state = "closing";
  tab.retired = true;
  if (run) {
    run.tabs.delete(tab.tabId);
    run.retiring.push(tab);
  }
  retireCapture(tab);
  if (tab.role === "collector") {
    try {
      await chrome.scripting.executeScript({
        target: { tabId: tab.tabId, allFrames: false }, func: collectorStep, args: [{ stop: true }],
      });
    } catch (error) {} // Zničený dokument už nemá vlastné spojenia.
  }
  if (doClose) {
    const current = await safeGetTab(tab.tabId);
    if (current) {
      const url = current.pendingUrl || current.url || "";
      if (url === "about:blank" || sameOwnedTarget(url, tab.expectedUrl, config.pageOrigins)) {
        await detachDebugger(tab.tabId);
        await closeTab(tab.tabId);
      } else {
        // Karta už nepatrí nám (používateľ ju prevzal): nezatvárame ju, len sa prestaneme starať.
        if (run) notice(run, "close_skipped_foreign", {});
        await detachDebugger(tab.tabId);
      }
    }
  } else {
    await detachDebugger(tab.tabId);
  }
  enqueue(tab, { type: "detached", at: nowSeconds(), reason: short(reason, 40) || "closed" });
  tab.source.retiring = true;
  void persistSession();
  scheduleFlush();
}

async function retireTab(tab, reason) {
  await closeOwnedTab(tab, reason, false);
}

async function rejectNavigation(tab, code) {
  if (!run) return;
  if (tab.target) {
    const entry = inventory.get(tab.target.id);
    if (entry) entry.status = "skipped";
    run.queuedIds.delete(tab.target.id);
    run.failed += 1;
  }
  run.offsite += 1;
  notice(run, code);
  await closeOwnedTab(tab, code, true);
}

// ------------------------------------------------------------------ CDP príjem
function emitCapture(tab, capture, message) {
  if (!run || tab.capture !== capture || tab.retired) return;
  if (message.type === "rest") {
    if (typeof message.request_started_at === "number" && typeof message.request_finished_at === "number") {
      const latency = Math.max(0, message.request_finished_at - message.request_started_at) * 1000;
      run.latencyMs = Math.round(latency);
      run.latencySamples.push(latency);
      if (run.latencySamples.length > LATENCY_SAMPLES) run.latencySamples.shift();
    }
    if (typeof message.url_path === "string" && message.url_path.startsWith("/offer/structure/")) {
      tab.structureCount += 1;
      tab.lastStructureAt = nowSeconds();
      run.structure += 1;
    }
    if (DETAIL_PATH_RE.test(message.url_path || "")) run.details += 1;
  } else if (message.type === "rest_error") {
    const expected404 = message.status === 404 &&
      /^\/offer\/structure\/api\/v1_0\/(?:live\/)?(?:sport\/[^/]+\/(?:races|tournaments)|tournament\/[^/]+(?:\/matches)?|category\/[^/]+)$/.test(message.url_path || "");
    if (expected404) run.expectedRest404 += 1;
    else {
      run.httpErrors += 1;
      const key = `${message.status || "transport"}:${message.code || "unknown"}`;
      run.httpErrorCodes[key] = (run.httpErrorCodes[key] || 0) + 1;
    }
  }
  enqueue(tab, message);
  if (run && tab.role === "collector" && (message.type === "rest" || message.type === "rest_error")) {
    const match = DETAIL_PATH_RE.exec(message.url_path || "");
    if (match) {
      run.collector.pending.delete(match[1]);
      // Uvoľnený slot doplniť hneď: 1 s tick by zber obmedzil na ~5 detailov/s (rezerva 8 MB/slot).
      if (run.phase === "running" && tab.state === "collecting" && !run.collector.stepping) void stepCollector(tab);
    }
  }
}


function captureNotice(tab, capture, code, fields) {
  if (!run || tab.capture !== capture) return;
  notice(run, code, fields);
}

function onDocumentLoaded(tab, capture, info) {
  // onUpdated môže po presmerovaní zmeniť source.path skôr než CDP oznámi načítanie pôvodnej požiadavky.
  if (!run || tab.capture !== capture || tab.docLoadedAt || info.code ||
      (info.status !== 200 && info.status !== 304) || info.url_path !== capture.options.path) return;
  tab.docLoadedAt = info.at;
  scheduleAnchorRead(tab);
}

// Presmerovanie našej vlastnej hlavnej (Document) požiadavky na inú verejnú cestu: zapamätá sa
// cieľová cesta, aby ju onUpdated mohol prijať ako našu (nie hocijakú verejnú URL používateľa).
function onMainRedirect(tab, capture, url) {
  if (!run || tab.capture !== capture || tab.retired) return;
  if (tab.state !== "navigating") return;
  const canonical = publicPageUrl(url, config.pageOrigins);
  if (canonical && !sameOwnedTarget(canonical, tab.expectedUrl, config.pageOrigins)) {
    tab.redirectedTo = canonical;
  }
}

function onDenial(tab, capture, info) {
  if (!run || tab.capture !== capture) return;
  const reason = info.local === "ws_refused" ? "ws_refused"
    : info.local === "stomp_error" ? "stomp_error"
    : String(info.local).startsWith("blocked") ? "challenge"
    : info.status === 403 ? "denied_403"
    : "denied";
  if (!run.deniedAt) {
    run.deniedAt = nowSeconds();
    enqueue(tab, { type: "capture_error", at: run.deniedAt, code: info.code, status: typeof info.status === "number" ? info.status : null,
                   url_path: info.path || null, local_code: short(info.local, 40) });
  }
  // Odmietnutie je lokálne nevratné: zastaví sa okamžite, aj keby receiver neodpovedal.
  void stopRun(reason, { closeTabs: true, report: true });
}

function onThrottle(tab, capture, info) {
  if (!run || tab.capture !== capture) return;
  run.throttles += 1;
  run.pacer.throttle(nowSeconds(), info.retry_after);
}


// ------------------------------------------------------------------ read-only čítačka odkazov
function collectAnchors(limit) {
  const out = [];
  const seen = new Set();
  for (const anchor of document.querySelectorAll("a[href]")) {
    const value = anchor.href;
    if (typeof value !== "string" || !value || value.length > 1500) continue;
    if (seen.has(value)) continue;
    seen.add(value);
    out.push(value);
    if (out.length >= limit) break;
  }
  return out;
}

function scheduleAnchorRead(tab) {
  if (!run || tab.retired) return;
  if (tab.anchorScheduled === tab.generation) return;
  tab.anchorScheduled = tab.generation;
  for (const delay of LIMITS.anchorPassesMs) {
    setTimeout(() => {
      void readAnchors(tab, tab.generation);
    }, delay);
  }
}

async function readAnchors(tab, generation) {
  if (!run || tab.retired || tab.generation !== generation) return;
  const capture = tab.capture;
  if (!capture || capture.stale) return;
  const current = await safeGetTab(tab.tabId);
  const url = current ? current.url || "" : "";
  if (!url || !publicPageUrl(url, config.pageOrigins)) return;
  let result;
  try {
    result = await chrome.scripting.executeScript({
      target: { tabId: tab.tabId, allFrames: false },
      func: collectAnchors,
      args: [LIMITS.maxLinksPerPass],
    });
  } catch (error) {
    return;   // napr. odobrané host permission: čítačka sa preskočí a zber pokračuje
  }
  const values = Array.isArray(result) && result.length ? result[0].result : null;
  const hrefs = filterHrefs(values, config.pageOrigins, LIMITS.maxLinksPerPass);
  if (!hrefs.length) return;
  const fresh = [];
  for (const href of hrefs) {
    if (tab.seenHrefs.has(href)) continue;
    tab.seenHrefs.add(href);
    fresh.push(href);
  }
  if (!fresh.length || !run || tab.retired || tab.generation !== generation) return;
  for (let index = 0; index < fresh.length; index += LIMITS.maxLinksPerMessage) {
    enqueue(tab, { type: "links", at: nowSeconds(), hrefs: fresh.slice(index, index + LIMITS.maxLinksPerMessage) });
  }
}

// ------------------------------------------------------------------ fronta a ingest
function enqueue(tab, message) {
  if (!run || !tab || (tab.retired && message.type !== "detached")) return;
  const full = { seq: ++tab.source.seq, ...message };
  const dropped = tab.source.queue.push(full);
  if (dropped) {
    // Zahodenie najstarších neodoslaných správ = medzera v seq: kontinuita je stratená.
    tab.source.queue.push({ seq: ++tab.source.seq, type: "overflow", at: nowSeconds(), code: "queue_overflow",
                            count: dropped.count, dropped_count: dropped.count, dropped_bytes: dropped.bytes,
                            first_seq: dropped.first_seq, last_seq: dropped.last_seq });
    if (!run.captureLoss) {
      run.captureLoss = { reason: "queue_overflow", at: nowSeconds(), count: dropped.count };
      void stopRun("queue_overflow", { closeTabs: true, report: true });
    }
  }
  scheduleFlush();
}

// Lokálne diagnostické poznámky (policy dropy, vlastníctvo, cykly): idú do telemetrie a popupu,
// nie ako capture_error – z toho by receiver zneplatnil kontinuitu celého zdroja.
function notice(runRef, code) {
  if (!runRef || runRef !== run) return;
  runRef.notices[code] = (runRef.notices[code] || 0) + 1;
}

function scheduleFlush(delay = 0) {
  if (flush.timer !== null) {
    // Bežiaci odklad (backoff) ani retry po zlyhaniach sa nezahadzuje novými dátami.
    if (delay > 0 || flush.failures > 0) return;
    clearTimeout(flush.timer);
  }
  const wait = delay > 0 ? delay : flush.failures > 0 ? flushDelay() : 0;
  flush.timer = setTimeout(() => {
    flush.timer = null;
    void flushLoop();
  }, Math.max(0, wait));
}

function flushDelay() {
  return Math.min(30000, 1000 * 2 ** Math.min(6, flush.failures));
}

function pendingSources() {
  const list = [];
  if (!run) return list;
  for (const tab of run.tabs.values()) if (tab.source.queue.size) list.push(tab);
  for (const tab of run.retiring) if (tab.source.queue.size) list.push(tab);
  return list;
}

async function flushLoop() {
  if (flush.running) return;
  await bootstrap;
  if (!run) return;
  flush.running = true;
  try {
    for (;;) {
      const list = pendingSources();
      if (!list.length) break;
      let blocked = false;
      for (const tab of list) {
        const ok = await flushSource(tab);
        if (!ok) {
          blocked = true;
          break;
        }
      }
      if (blocked) {
        scheduleFlush(flushDelay());
        break;
      }
    }
    if (run) {
      for (const tab of [...run.retiring]) {
        if (!tab.source.queue.size) {
          const index = run.retiring.indexOf(tab);
          if (index >= 0) run.retiring.splice(index, 1);
        }
      }
    }
  } finally {
    flush.running = false;
  }
}

function ingestFailed(code) {
  flush.failures += 1;
  lastError = code;
  connection.errorCode = code;
  if (run) pauseRun(code);
  return false;
}

async function flushSource(tab) {
  const source = tab.source;
  while (run && source.queue.size) {
    const batch = source.queue.take({ maxMessages: LIMITS.maxBatchMessages, maxBytes: LIMITS.maxBatchBytes });
    if (!batch.messages.length) break;
    const first = batch.messages[0].seq;
    const last = batch.messages[batch.messages.length - 1].seq;
    const expect = { receiver_epoch: run.epoch, client_instance: INSTANCE, run_id: run.runId, tab_id: tab.tabId,
                     generation: source.generation, first_seq: first, last_seq: last };
    const envelope = {
      protocol: 2,
      receiver_epoch: run.epoch,
      client: { instance_id: INSTANCE },
      run_id: run.runId,
      source: { tab_id: tab.tabId, generation: source.generation, path: source.path },
      messages: batch.messages,
    };
    let response;
    try {
      response = await fetch(`${receiverBase()}${INGEST_PATH}`, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Fortuna-Token": store.token },
        body: JSON.stringify(envelope),
        signal: AbortSignal.timeout(8000),
      });
    } catch (error) {
      return ingestFailed("network");
    }
    if ((response.status === 401 || response.status === 403) && run && run.phase !== "stopping") {
      ingestFailed(`http_${response.status}`);
      await stopRun("receiver_auth_failed", { closeTabs: true, report: false });
      return false;
    }
    if (!response.ok) {
      // Záverečný jednorazový report po Stop môže skončiť 409 (beh už nie je aktívny) – je to v poriadku.
      if (run && run.phase === "stopping") return true;
      return ingestFailed(`http_${response.status}`);
    }
    const value = await response.json().catch(() => null);
    const check = validateAck(value, expect);
    if (!check.ok) {
      if (check.code === "epoch") {
        await stopRun("receiver_epoch_changed", { closeTabs: true, report: false });
        return false;
      }
      return ingestFailed(`ack_${check.code}`);
    }
    if (check.ack < first) return ingestFailed("ack_stalled");
    const reason = typeof check.reason === "string" ? check.reason : null;
    const ownRetire = tab.retired === true || source.retiring === true;
    // 'invalidated' je očakávané len pri vlastnom ukončení zdroja (dávka končí detached) alebo pri prvej
    // dávke novej generácie (seq 1), keď receiver len uzavrel predošlú generáciu toho istého tabu.
    const expected = check.status === "ok"
      || (ownRetire && ackAllowsRetire(batch.messages, check.status))
      || (check.status === "invalidated" && first === 1 && (reason === "new_generation" || reason === "detached"));
    if (!expected) {
      lastError = `ack_${check.status}${reason ? `_${reason}` : ""}`;
      if (run) run.paused = true;
      await stopRun(check.status === "gap" ? "capture_gap" : "capture_invalidated", { closeTabs: true, report: false });
      return false;
    }
    source.queue.ackUpTo(check.ack);
    flush.failures = 0;
    connection.lastIngestAt = nowSeconds();
    if (run) {
      run.delivered += batch.messages.filter((message) => message.seq <= check.ack).length;
      if (run.paused && !run.captureLoss) resumeRun();
    }
    if (flush.once) break;
  }
  return true;
}

async function flushOnce() {
  if (!run) return;
  flush.once = true;
  try {
    for (const tab of pendingSources()) {
      if (!run) break;
      try {
        await flushSource(tab);
      } catch (error) {
        // jednorazový pokus: ďalšie opakovanie po termine už neexistuje
      }
    }
  } finally {
    flush.once = false;
  }
}

// ------------------------------------------------------------------ adaptívny scheduler
function ensureTick() {
  if (!run || timers.tick !== null) return;
  timers.tick = setTimeout(() => {
    void tickOnce();
  }, LIMITS.tickMs);
}

async function tickOnce() {
  timers.tick = null;
  try {
    await tick();
  } catch (error) {
    if (run) notice(run, "tick_exception", {});
  }
  if (run) ensureTick();
}

async function tick() {
  if (!run || run.phase !== "running") return;
  const now = nowSeconds();
  run.policy.decide(now, { queueSize: run.liveQueue.length + run.prematchQueue.length });
  // Strata vlastníctva aj oneskorené zníženie poolu sa riešia každý tick, nie až pri zmene politiky.
  await ensureTabs();
  await ensureCollector(now);
  if (!run || run.phase !== "running") return;
  const threshold = run.settings.http_stop_threshold;
  if (threshold > 0 && observedHttpRequests() >= threshold) {
    await stopRun("http_threshold", { closeTabs: true, report: true });
    return;
  }
  if (run.paused && flush.pausedSince && now - flush.pausedSince > LIMITS.pauseMaxSec) {
    await stopRun("receiver_unreachable", { closeTabs: true, report: false });
    return;
  }
  for (const tab of [...run.tabs.values()]) {
    if (!run || run.phase !== "running") return;
    if (tab.role === "collector" || tab.state === "closing") continue;
    await advanceTab(tab, now);
  }
  if (!run) return;
  await cycleIfIdle(now);
  if (!run) return;
  await emitScheduler(false);
  if (run && now - run.lastSessionAt >= LIMITS.statsMs / 1000) {
    run.lastSessionAt = now;
    await persistSession();
  }
}

function observedHttpRequests() {
  if (!run) return 0;
  let total = run.httpObserved;
  for (const tab of run.tabs.values()) if (tab.capture && !tab.capture.stale) total += tab.capture.httpRequests;
  for (const tab of run.retiring) if (tab.capture && !tab.capture.stale) total += tab.capture.httpRequests;
  return total;
}

function isPageTarget(target) {
  return Boolean(target) && PAGE_TARGET_KINDS.has(target.kind);
}

async function advanceTab(tab, now) {
  if (!run || tab.retired) return;
  if (tab.state === "navigating") {
    if (isPageTarget(tab.target) && tab.docLoadedAt && tab.structureCount > 0 &&
        now - tab.lastStructureAt >= 2 && now - tab.docLoadedAt >= 4.5) {
      recordOutcome(tab, "captured", now);
      finishTarget(tab, "done");
      return;
    }
    if (now >= tab.deadline) {
      const code = "page_timeout";
      recordOutcome(tab, "timeout", now);
      // Chýbajúci capture jedného cieľa je neúplnosť, nie strata kontinuity zdroja: capture_gap je
      // v jadre terminálny pre celý beh, preto sa bežný timeout vykazuje ako rest_error.
      enqueue(tab, { type: "rest_error", at: now, url_path: tab.target ? pagePath(tab.target.url) : null,
                     request_id: null, status: null, code });
      notice(run, code);
      finishTarget(tab, "failed");
    }
    return;
  }
  if (tab.state === "idle" || tab.state === "allocating") {
    if (run.phase !== "running" || run.paused || run.pacer.pausedUntil > now) return;
    if (now - tab.lastNavAt < run.settings.min_navigation_sec) return;
    if (tab.source.queue.size) {
      // Nová generácia smie začať až po doručení predošlej (seq začína na 1 pre každú generáciu).
      scheduleFlush();
      return;
    }
    const target = pickTarget();
    if (!target) return;
    const started = await beginNavigation(tab, target);
    if (!started && run) {
      run.queuedIds.delete(target.id);
      requeueTarget(target);
    }
  }
}

function recordOutcome(tab, kind, at) {
  if (!run || tab.outcomeAt) return;
  tab.outcomeAt = at;
  const elapsed = Math.max(0, at - tab.navStartedAt);
  const slowAfter = Math.max(2, run.settings.detail_timeout_sec / 2);
  run.policy.record({ at, kind: kind === "timeout" ? "timeout" : elapsed > slowAfter ? "slow" : "fast" });
}

function finishTarget(tab, status) {
  if (!run || !tab.target) return;
  const entry = inventory.get(tab.target.id);
  if (entry && entry.status !== "skipped") entry.status = status;
  run.queuedIds.delete(tab.target.id);
  if (status === "done") run.completed += 1;
  else run.failed += 1;
  tab.state = "idle";
  tab.lastNavAt = nowSeconds();
  tab.outcomeAt = 0;
}

function nextQueuedTarget() {
  if (!run) return null;
  const live = run.liveQueue.length;
  const prematch = run.prematchQueue.length;
  if (!live && !prematch) return null;
  if (live && (!prematch || run.liveStreak < 2)) {
    run.liveStreak += 1;
    return run.liveQueue.shift();
  }
  run.liveStreak = 0;
  return run.prematchQueue.shift();
}

function pickTarget() {
  return run ? nextQueuedTarget() : null;
}

function requeueTarget(target) {
  if (!run) return;
  if (run.queuedIds.has(target.id)) {
    const replace = (queue) => {
      const index = queue.findIndex((item) => item.id === target.id);
      if (index >= 0) queue[index] = target;
    };
    replace(run.liveQueue);
    replace(run.prematchQueue);
    return;
  }
  run.queuedIds.add(target.id);
  if (target.live) run.liveQueue.push(target);
  else run.prematchQueue.push(target);
}

function adoptTargets(values) {
  if (!run || !Array.isArray(values)) return 0;
  const { targets, rejected } = normalizeTargets(values, config.pageOrigins);
  const result = mergeInventory(inventory, targets);
  for (const target of [...result.added, ...result.changed]) requeueTarget(target);
  if (result.removed.length) {
    const removed = new Set(result.removed);
    run.liveQueue = run.liveQueue.filter((target) => !removed.has(target.id));
    run.prematchQueue = run.prematchQueue.filter((target) => !removed.has(target.id));
    for (const id of result.removed) run.queuedIds.delete(id);
  }
  if (rejected) {
    run.rejectedTargets += rejected;
    notice(run, "target_rejected", { count: rejected });
  }
  return targets.length;
}

async function cycleIfIdle(now) {
  if (!run) return;
  const busy = [...run.tabs.values()].some((tab) => tab.role === "nav" && tab.state === "navigating");
  if (busy || run.liveQueue.length || run.prematchQueue.length) {
    run.idleSince = 0;
    return;
  }
  if (!run.idleSince) {
    run.idleSince = now;
    return;
  }
  if (now - run.idleSince < run.settings.cycle_sec) return;
  run.idleSince = 0;
  run.cycles += 1;
  const assigned = new Set();
  for (const tab of run.tabs.values()) {
    // Iba karta, ktorá cieľ práve spracúva, blokuje opätovné zaradenie; posledný cieľ nečinnej karty nie.
    if (tab.role !== "nav" || tab.state !== "navigating") continue;
    if (tab.target) assigned.add(tab.target.id);
  }
  let requeued = 0;
  for (const entry of inventory.values()) {
    if (entry.status === "skipped" || assigned.has(entry.target.id)) continue;
    entry.status = "pending";
    requeueTarget(entry.target);
    requeued += 1;
  }
  await emitScheduler(true);
  if (!requeued) notice(run, "cycle_empty", {});
}

// ------------------------------------------------------------------ telemetria
function percentile(values, quantile) {
  if (!values.length) return null;
  if (values.length === 1) return values[0];
  const position = (values.length - 1) * (quantile / 100);
  const low = Math.floor(position);
  const high = Math.ceil(position);
  if (low === high) return values[low];
  return values[low] + (values[high] - values[low]) * (position - low);
}

function latencyPercentiles(samples) {
  if (!samples.length) return null;
  const sorted = [...samples].sort((left, right) => left - right);
  const value = (quantile) => Math.round(percentile(sorted, quantile));
  return { p50: value(50), p95: value(95), p99: value(99) };
}

function buildStats(active, { terminal = null } = {}) {
  const now = nowSeconds();
  const policy = active.policy.stats(now);
  let inFlight = 0;
  let connected = 0;
  let workers = 0;
  let owned = 0;
  let activeTabs = 0;
  for (const tab of active.tabs.values()) {
    if (tab.state === "closing") continue;
    if (tab.role === "nav") {
      owned += 1;
      if (tab.state === "navigating") activeTabs += 1;
    }
    if (tab.capture && !tab.capture.stale) {
      const pending = tab.capture.pending();
      inFlight += pending.inFlight;
      connected += pending.connected;
      workers += pending.workers;
    }
  }
  const elapsed = Math.max(1, now - active.startedAt);
  const collector = active.collector;
  const tab = collectorTab();
  const result = collector.result;
  return {
    active_tabs: activeTabs,
    target_tabs: policy.target_tabs,
    effective_tabs: owned,
    queue_size: active.liveQueue.length + active.prematchQueue.length,
    inventory_size: inventory.size,
    completed: active.completed,
    failed: active.failed,
    targets_rejected: active.rejectedTargets,
    offsite_navigations: active.offsite,
    notes: { ...active.notices },
    cycles: active.cycles,
    http_requests: observedHttpRequests(),
    http_errors: active.httpErrors,
    http_errors_by_code: { ...active.httpErrorCodes },
    expected_rest_404: active.expectedRest404,
    requests_per_sec: Math.round((observedHttpRequests() / elapsed) * 100) / 100,
    latency_ms: active.latencyMs,
    latency_percentiles_ms: latencyPercentiles(active.latencySamples),
    structure_captures: active.structure,
    detail_captures: active.details,
    ...active.pacer.stats(now),
    throttles: active.throttles,
    collector_state: tab ? tab.state : "none",
    collector_ws: result ? result.ws : null,
    collector_subscriptions: result ? result.subscriptions : null,
    collector_desired: result ? result.desired : null,
    collector_inflight: result ? result.inflight : null,
    collector_connects: result ? result.connects : null,
    collector_pending: collector.pending.size,
    collector_queue_bytes: tab ? tab.source.queue.bytes : null,
    collector_fetches: collector.fetches,
    collector_fetch_errors: collector.fetchErrors,
    collector_plan_fetch: collector.plan.fetch.length,
    sockets_connected: connected,
    workers_attached: workers,
    ramp_count: policy.ramp_count,
    reduce_count: policy.reduce_count,
    last_adaptive_reason: policy.last_adaptive_reason,
    timeouts: policy.timeouts,
    slow_loads: policy.slow_loads,
    completions_window: policy.completions_window,
    delivered_messages: active.delivered,
    paused: active.paused === true,
    denied: Boolean(active.deniedAt) || Boolean(terminal && (DENIAL_REASONS.has(terminal) || CAPTURE_LOSS_REASONS.has(terminal))),
    inflight: inFlight,
    overshoot: terminal ? inFlight : 0,
    phase: terminal ? "stopped" : active.paused ? "paused" : "running",
    terminal_reason: terminal,
  };
}

function ownedTabsPayload(active) {
  const list = [];
  for (const tab of active.tabs.values()) {
    if (tab.state === "closing") continue;
    const item = { tab_id: tab.tabId, path: tab.source.path, kind: tab.target ? tab.target.kind : null };
    list.push(item);
    if (list.length >= 33) break;
  }
  return list;
}

async function emitScheduler(force = false) {
  if (!run) return;
  const now = nowSeconds();
  if (!force && now - run.lastStatsAt < LIMITS.statsMs / 1000) return;
  run.lastStatsAt = now;
  const carrier = firstActiveTab();
  if (!carrier) return;
  enqueue(carrier, { type: "scheduler", at: now, stats: buildStats(run), owned_tabs: ownedTabsPayload(run) });
}

// ------------------------------------------------------------------ Stop
function terminalStateFor(reason) {
  if (reason === "controller_stop" || reason === "controller_idle" || reason === "user_stop") return "STOPPED";
  return "ERROR";
}

async function stopRun(reason, { closeTabs = true, report = null } = {}) {
  if (!run || run.stopRequested) return;
  const active = run;
  active.stopRequested = reason;
  active.phase = "stopping";
  stopReason = reason;
  localState = terminalStateFor(reason);
  if (timers.tick !== null) {
    clearTimeout(timers.tick);
    timers.tick = null;
  }
  const shouldReport = report === null ? !NON_REPORTING_REASONS.has(reason) : report;
  const carrier = firstActiveTab();
  if (shouldReport && carrier) {
    enqueue(carrier, { type: "scheduler", at: nowSeconds(), stats: buildStats(active, { terminal: reason }), owned_tabs: ownedTabsPayload(active) });
  }
  for (const tab of [...active.tabs.values()]) await closeOwnedTab(tab, reason, closeTabs);
  if (shouldReport) await flushOnce();
  for (const tab of [...active.tabs.values(), ...active.retiring]) tab.source.queue.clear();
  run = null;
  flush.pausedSince = null;
  if (CAPTURE_LOSS_REASONS.has(reason) || DENIAL_REASONS.has(reason)) {
    store.denied = { reason, at: nowSeconds(), runId: active.runId, commandId: active.commandId };
  }
  store.lastRunId = active.runId;
  await persistStore();
  await chrome.storage.session.remove(["activeRun"]);
  connection.errorCode = null;
  schedulePoll(0);
}

// ------------------------------------------------------------------ popup a test hook
function overrideSummary() {
  if (!store.testConfig) return null;
  return {
    pageOrigins: Array.isArray(store.testConfig.pageOrigins) ? store.testConfig.pageOrigins.slice(0, 4) : [],
    apiOrigins: Array.isArray(store.testConfig.apiOrigins) ? store.testConfig.apiOrigins.slice(0, 4) : [],
    wsPrefixes: Array.isArray(store.testConfig.wsPrefixes) ? store.testConfig.wsPrefixes.slice(0, 4) : [],
    receiverUrl: typeof store.testConfig.receiverUrl === "string" ? store.testConfig.receiverUrl : null,
  };
}

function popupState() {
  return {
    version: VERSION,
    extension_id: chrome.runtime.id,
    paired: Boolean(store.token),
    receiver_url: receiverBase(),
    override: overrideSummary(),
    state: localState,
    denied: store.denied ? { reason: short(store.denied.reason, 40), at: typeof store.denied.at === "number" ? store.denied.at : null } : null,
    connection: {
      ok: connection.ok,
      failures: connection.failures,
      auth_failed: connection.authFailed,
      error: short(connection.errorCode, 40),
      last_control_at: connection.lastControlAt,
      last_ingest_at: connection.lastIngestAt,
    },
    control: lastControl,
    run: run ? { run_id: short(run.runId, 16), command_id: short(run.commandId, 16), phase: run.phase,
                 paused: run.paused, paused_reason: short(run.pausedReason, 40), epoch: short(run.epoch, 8) } : null,
    stats: run ? buildStats(run) : null,
    settings: run ? { ...run.settings } : null,
    tabs: run ? [...run.tabs.values()].filter((tab) => tab.state !== "closing").slice(0, 33).map((tab) => ({
      tab_id: tab.tabId, path: tab.source.path, kind: tab.target ? tab.target.kind : null, state: tab.state,
    })) : [],
    inventory: inventory.size,
    targets_revision: targetsRevision,
    last_error: short(lastError, 60),
    stop_reason: short(stopReason, 60),
  };
}

async function handleMessage(message) {
  if (message.type === "popup_state") return popupState();
  if (message.type === "popup_save") {
    const token = typeof message.token === "string" ? message.token.trim().slice(0, 400) : "";
    const receiverUrl = typeof message.receiverUrl === "string" ? message.receiverUrl.trim().replace(/\/+$/, "") : "";
    if (receiverUrl && !LOOPBACK_RE.test(receiverUrl)) return { ok: false, error: "receiver_url" };
    if (message.clear_token === true) store.token = "";
    else if (token) store.token = token;   // prázdne pole znamená „token nechať tak“
    store.receiverUrl = receiverUrl;
    connection.failures = 0;
    connection.authFailed = false;
    connection.errorCode = null;
    if (!run) localState = store.token ? (store.denied ? "ERROR" : "READY") : "UNPAIRED";
    await persistStore();
    schedulePoll(0);
    return { ok: true };
  }
  if (message.type === "popup_stop") {
    if (run) await stopRun("user_stop", { closeTabs: true, report: true });
    return { ok: true };
  }
  if (message.type === "popup_clear_test_config") {
    await chrome.storage.local.remove(["testConfig"]);
    await loadConfig();
    return { ok: true };
  }
  if (message.type === "popup_open_dashboard") {
    try {
      await chrome.tabs.create({ url: `${receiverBase()}/` });
    } catch (error) {
      return { ok: false };
    }
    return { ok: true };
  }
  return { ok: false, error: "unknown" };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;
  if (!sender || sender.id !== chrome.runtime.id) return false;
  void bootstrap
    .then(() => handleMessage(message))
    .then((value) => sendResponse(value))
    .catch(() => sendResponse({ ok: false, error: "error" }));
  return true;
});

// E2E hook: rovnaké hranice ako popup (iba kontexty vlastného rozšírenia).
globalThis.fortunaTestHook = {
  state: () => popupState(),
  clearOverride: async () => {
    await chrome.storage.local.remove(["testConfig"]);
    await loadConfig();
    return popupState();
  },
};

// ------------------------------------------------------------------ Chrome udalosti
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || !("testConfig" in changes)) return;
  store.testConfig = changes.testConfig.newValue && typeof changes.testConfig.newValue === "object" ? changes.testConfig.newValue : null;
  void loadConfig();
});

chrome.debugger.onEvent.addListener((debuggee, method, params) => {
  const tab = run ? run.tabs.get(debuggee.tabId) : null;
  if (!tab || tab.retired || !tab.capture) {
    // Oneskorené pripojenie po Stop nesmie ponechať natívny worker pozastavený.
    if (method === "Target.attachedToTarget" && params && params.waitingForDebugger) {
      void resumeWorker(
        (target, command, args) => chrome.debugger.sendCommand(target, command, args),
        (target) => {
          const current = run ? run.tabs.get(debuggee.tabId) : null;
          if (!current || current.retired || !current.capture) return chrome.debugger.detach(target);
        }, debuggee, params.sessionId,
      );
    }
    return;
  }
  void tab.capture.handleEvent(debuggee, method, params);
});

chrome.debugger.onDetach.addListener((debuggee, reason) => {
  const tab = run ? run.tabs.get(debuggee.tabId) : null;
  if (!tab || tab.retired) return;
  if (reason === "canceled_by_user") {
    void stopRun("debugger_canceled", { closeTabs: true, report: true });
    return;
  }
  void retireTab(tab, "debugger_detached");
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (!run) return;
  const ourTab = run.tabs.get(tabId);
  if (!ourTab || ourTab.retired) return;
  const url = info.url || (tab ? tab.pendingUrl || tab.url : "") || "";
  if (!url || url === "about:blank") return;
  const allowed = publicPageUrl(url, config.pageOrigins);
  if (info.status === "loading") {
    if (ourTab.state === "navigating" && sameOwnedTarget(url, ourTab.expectedUrl, config.pageOrigins)) {
      scheduleAnchorRead(ourTab);
      return;
    }
    if (ourTab.state === "navigating" && ourTab.redirectedTo
        && sameOwnedTarget(url, ourTab.redirectedTo, config.pageOrigins)) {
      // Prijme sa iba presmerovanie pozorované z našej vlastnej hlavnej požiadavky; iná verejná
      // cesta (napr. používateľova navigácia) sa neadoptuje, ale kartu vzdáme.
      ourTab.expectedUrl = ourTab.redirectedTo;
      ourTab.source.path = pagePath(ourTab.redirectedTo) || ourTab.source.path;
      scheduleAnchorRead(ourTab);
      return;
    }
    if (ourTab.state === "navigating") {
      void rejectNavigation(ourTab, "navigation_offsite");
      return;
    }
    void retireTab(ourTab, "ownership_lost");
    notice(run, "ownership_lost", {});
    return;
  }
  if (allowed && sameOwnedTarget(allowed, ourTab.expectedUrl, config.pageOrigins)) {
    ourTab.source.path = pagePath(allowed) || ourTab.source.path;
    scheduleAnchorRead(ourTab);
    return;
  }
  // Aj SPA zmena bez status=loading odovzdáva inú cestu používateľovi; neprijímame ju ako kanonizáciu.
  void retireTab(ourTab, "ownership_lost");
  notice(run, "ownership_lost", {});
});

chrome.tabs.onRemoved.addListener((tabId) => {
  const ourTab = run ? run.tabs.get(tabId) : null;
  if (!ourTab || ourTab.retired) return;
  void retireTab(ourTab, "tab_closed");
});

chrome.alarms.create("fortuna-check", { periodInMinutes: LIMITS.alarmMinutes });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name !== "fortuna-check") return;
  void bootstrap.then(() => {
    if (!run) {
      schedulePoll(0);
      return;
    }
    scheduleFlush();
    ensureTick();
  });
});

chrome.runtime.onStartup.addListener(() => {
  void bootstrap.then(() => schedulePoll(0));
});

chrome.runtime.onInstalled.addListener(() => {
  void bootstrap.then(() => schedulePoll(0));
});
