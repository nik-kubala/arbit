// Surebet – Tipsport LIVE: pasívne čítanie siete otvorenej karty Tipsportu cez chrome.debugger (CDP Network).
//
// Posiela LEN lokálnemu receiveru (127.0.0.1):
//   - telá 3 REST odpovedí ponuky: in-play/entities, in-play/event-groups/odds, event-groups/matches,
//   - textové Socket.IO rámce udalostí LE, LMEG a LEDC,
//   - stav karty a spojenia bez obsahu (otvorené/zatvorené, ping, pingInterval/pingTimeout, namespace LE*/LMEG*).
// Nikdy neposiela hlavičky, cookies, tokeny, sid, telá požiadaviek, iné udalosti (tikety, notifikácie,
// session namespace) ani nič iné. Nemení požiadavky, neprihlasuje, nestavia; sendCommand používa len
// Network.enable a Network.getResponseBody. Obnovenie karty len na tlačidlo alebo pri zapnutom auto-resyncu.
import { CONFIG } from "./config.js";

const VERSION = chrome.runtime.getManifest().version;
const INSTANCE = crypto.randomUUID();          // nová inštancia = receiver vie, že mohol prísť o správy
const MAX_QUEUE = 3000;                        // neodoslané správy, keď receiver nebeží
const MAX_BATCH = 200;
const HEARTBEAT_MS = 5000;
const RESYNC_AFTER_MS = CONFIG.resyncAfterMs;
const RESYNC_MIN_GAP_MS = CONFIG.resyncMinGapMs;
const RESYNC_MAX_ATTEMPTS = 5;                 // potom už len ručne

const REST_ENDPOINTS = [
  [/^\/rest\/offer\/v1\/live\/in-play\/entities$/, "entities"],
  [/^\/rest\/offer\/v1\/live\/in-play\/event-groups\/odds$/, "odds"],
  [/^\/rest\/offer\/v1\/live\/event-groups\/matches$/, "catalog"],
];
const FORWARD_EVENTS = new Set(["LE", "LMEG", "LEDC"]);
const LIVE_NAMESPACE = /^(LE|LMEG)[A-Za-z]*$/;
const EVENT_FRAME = /^42(?:\/([^,]*),)?\d*\["([^"\\]+)"/;

const state = {
  settings: { enabled: true, autoResync: CONFIG.autoResyncDefault, receiverUrl: CONFIG.receiverUrl },
  tabId: null,
  path: null,
  requests: new Map(),       // requestId -> endpoint; REST odpoveď čaká na telo
  sockets: new Set(),        // requestId WebSocketov Tipsportu otvorených po pripojení debuggera
  seq: 0,
  queue: [],
  sending: false,
  retryTimer: null,
  receiver: null,            // posledná odpoveď receivera
  receiverError: null,
  lastError: null,
  dropped: 0,
  needSince: null,
  lastReload: 0,
  resyncAttempts: 0,
  counters: { rest: 0, frames: 0, forwarded: 0, filtered: 0 },
};
let attaching = false;

const ready = chrome.storage.local.get(["enabled", "autoResync", "receiverUrl"]).then((stored) => {
  for (const [k, v] of Object.entries(stored)) if (v !== undefined) state.settings[k] = v;
});

const now = () => Date.now() / 1000;
const isTipsport = (url) => typeof url === "string" && url.startsWith(CONFIG.origin + "/");

function pathOf(url) {
  try { return new URL(url).pathname; } catch { return null; }
}

function endpointOf(url) {
  let u;
  try { u = new URL(url); } catch { return null; }
  if (u.origin !== CONFIG.origin) return null;
  for (const [re, name] of REST_ENDPOINTS) if (re.test(u.pathname)) return name;
  return null;
}

function decodeBody({ body, base64Encoded }) {
  if (!base64Encoded) return body;
  const bin = atob(body);
  return new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0)));
}

// ------------------------------------------------------------------ odosielanie receiveru
function enqueue(type, fields = {}, at = now()) {
  state.queue.push({ seq: ++state.seq, type, at, ...fields });
  if (state.queue.length > MAX_QUEUE) {
    // receiver dlho nebeží: najstaršie zahodiť; receiver uvidí medzeru v seq a označí stav ako stale
    state.dropped += state.queue.length - MAX_QUEUE;
    state.queue.splice(0, state.queue.length - MAX_QUEUE);
  }
  flush();
}

async function flush() {
  if (state.sending || !state.queue.length) return;
  state.sending = true;
  const batch = state.queue.slice(0, MAX_BATCH);
  let ok = false;
  try {
    const resp = await fetch(state.settings.receiverUrl + "/ingest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ protocol: 1, client: { instance: INSTANCE, version: VERSION }, messages: batch }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    const ack = typeof data.ack === "number" ? data.ack : batch[batch.length - 1].seq;
    state.queue = state.queue.filter((m) => m.seq > ack);
    state.receiver = { ...data, at: now() };
    state.receiverError = null;
    ok = true;
    considerResync(data);
  } catch (e) {
    state.receiverError = String(e.message || e);
    if (!state.retryTimer) state.retryTimer = setTimeout(() => { state.retryTimer = null; flush(); }, 2000);
  } finally {
    state.sending = false;
  }
  if (ok && state.queue.length) flush();
}

function considerResync(data) {
  if (!data.need_snapshot || state.tabId === null) {
    state.needSince = null;
    if (data.status === "CONNECTED") state.resyncAttempts = 0;
    return;
  }
  const t = Date.now();
  state.needSince ??= t;
  if (!state.settings.autoResync || t - state.needSince < RESYNC_AFTER_MS
      || t - state.lastReload < RESYNC_MIN_GAP_MS || state.resyncAttempts >= RESYNC_MAX_ATTEMPTS) return;
  state.lastReload = t;
  state.resyncAttempts += 1;
  state.needSince = null;
  enqueue("resync_reload", { attempt: state.resyncAttempts });
  chrome.tabs.reload(state.tabId);
}

setInterval(() => {
  if (state.receiverError && state.queue.length) return;   // receiver nebeží; kontakt obnoví prvá dávka
  enqueue("heartbeat", { attached: state.tabId !== null, tab_id: state.tabId, path: state.path,
                         socket_open: state.sockets.size > 0, queue: state.queue.length, dropped: state.dropped });
}, HEARTBEAT_MS);

// ------------------------------------------------------------------ pripojenie ku karte
async function ensureAttached() {
  await ready;
  if (!state.settings.enabled) {
    if (state.tabId !== null) await detach("vypnuté v rozšírení");
    return;
  }
  if (state.tabId !== null || attaching) return;
  const tabs = await chrome.tabs.query({ url: CONFIG.origin + "/*" });
  if (!tabs.length) return;
  const tab = tabs.find((t) => t.active) || tabs[0];
  await attach(tab.id, tab.url);
}

async function attach(tabId, url) {
  if (attaching) return;
  attaching = true;
  try {
    try {
      await chrome.debugger.attach({ tabId }, "1.3");
    } catch (e) {
      // po reštarte service workera môže relácia tohto rozšírenia pretrvávať; inak koniec
      if (!/already attached/i.test(String(e.message || e))) throw e;
    }
    state.tabId = tabId;
    state.path = pathOf(url);
    state.requests.clear();
    state.sockets.clear();
    await chrome.debugger.sendCommand({ tabId }, "Network.enable",
                                      { maxTotalBufferSize: 100_000_000, maxResourceBufferSize: 20_000_000 });
    state.lastError = null;
    enqueue("attached", { tab_id: tabId, path: state.path });
  } catch (e) {
    state.lastError = `pripojenie ku karte: ${e.message || e}`;
    if (state.tabId === tabId) state.tabId = null;
  } finally {
    attaching = false;
  }
}

async function detach(reason) {
  const tabId = state.tabId;
  if (tabId === null) return;
  state.tabId = null;
  state.sockets.clear();
  state.requests.clear();
  try { await chrome.debugger.detach({ tabId }); } catch { /* už odpojené */ }
  enqueue("detached", { tab_id: tabId, reason });
}

chrome.debugger.onDetach.addListener((source, reason) => {
  if (source.tabId !== state.tabId) return;
  const tabId = state.tabId;
  state.tabId = null;
  state.sockets.clear();
  state.requests.clear();
  enqueue("detached", { tab_id: tabId, reason });
  if (reason === "canceled_by_user") {
    chrome.storage.local.set({ enabled: false });   // používateľ zrušil ladenie – zapne sa znova v popupe
  } else {
    setTimeout(ensureAttached, 1000);
  }
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (tabId === state.tabId && info.url && !isTipsport(info.url)) {
    detach("karta opustila Tipsport").then(ensureAttached);
  } else if (tabId === state.tabId && info.url) {
    state.path = pathOf(info.url);                          // navigácia v rámci SPA (bez načítania dokumentu)
    enqueue("navigated", { path: state.path });
  } else if (state.tabId === null && isTipsport(tab.url)) {
    ensureAttached();
  }
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  for (const [k, { newValue }] of Object.entries(changes)) if (k in state.settings) state.settings[k] = newValue;
  if ("enabled" in changes) ensureAttached();
});

chrome.alarms.create("tipsport-check", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "tipsport-check") { ensureAttached(); flush(); }
});
chrome.runtime.onStartup.addListener(ensureAttached);
chrome.runtime.onInstalled.addListener(ensureAttached);

// ------------------------------------------------------------------ CDP Network udalosti
chrome.debugger.onEvent.addListener((source, method, params) => {
  if (source.tabId !== state.tabId) return;
  try {
    if (method === "Network.responseReceived") onResponse(params);
    else if (method === "Network.loadingFinished") onLoaded(params);
    else if (method === "Network.loadingFailed") onFailed(params);
    else if (method === "Network.webSocketCreated") onSocket(params);
    else if (method === "Network.webSocketClosed") onSocketClosed(params);
    else if (method === "Network.webSocketFrameReceived") onFrame(params);
    else if (method === "Network.webSocketFrameSent") onFrameSent(params);
    else if (method === "Network.webSocketFrameError") onFrameError(params);
  } catch (e) {
    state.lastError = `${method}: ${e.message || e}`;
  }
});

function onResponse({ requestId, type, response }) {
  if (type === "Document") {
    if (isTipsport(response.url)) {
      state.path = pathOf(response.url);
      enqueue("page_load", { path: state.path, status: response.status });
    }
    return;
  }
  const endpoint = endpointOf(response.url);
  if (!endpoint) return;
  if (response.status !== 200) {
    enqueue("rest", { endpoint, status: response.status });   // napr. 403 – bez tela
    return;
  }
  state.requests.set(requestId, endpoint);
}

async function onLoaded({ requestId }) {
  const endpoint = state.requests.get(requestId);
  if (!endpoint) return;
  state.requests.delete(requestId);
  const tabId = state.tabId;
  const at = now();
  try {
    const result = await chrome.debugger.sendCommand({ tabId }, "Network.getResponseBody", { requestId });
    const body = JSON.parse(decodeBody(result));
    state.counters.rest += 1;
    enqueue("rest", { endpoint, status: 200, body }, at);
  } catch (e) {
    enqueue("rest", { endpoint, status: 200, error: `telo odpovede nedostupné: ${e.message || e}` }, at);
  }
}

function onFailed({ requestId, errorText, canceled }) {
  const endpoint = state.requests.get(requestId);
  if (!endpoint) return;
  state.requests.delete(requestId);
  enqueue("rest", { endpoint, status: null, error: canceled ? "zrušené" : errorText });
}

function onSocket({ requestId, url }) {
  if (!url.startsWith(CONFIG.wsPrefix)) return;
  state.sockets.add(requestId);
  enqueue("ws_open", { socket: requestId });
}

function onSocketClosed({ requestId }) {
  if (state.sockets.delete(requestId)) enqueue("ws_closed", { socket: requestId });
}

function onFrameError({ requestId, errorMessage }) {
  if (state.sockets.has(requestId)) enqueue("ws_error", { socket: requestId, error: errorMessage });
}

function onFrameSent({ requestId, response }) {
  if (!state.sockets.has(requestId) || response.opcode !== 1) return;
  // Len odhlásenie live namespace; žiadne odchádzajúce aplikačné dáta ani telo rámca.
  const m = /^41\/([^,]+),/.exec(response.payloadData);
  if (m && LIVE_NAMESPACE.test(m[1])) {
    enqueue("ws_ns_closed", { socket: requestId, namespace: m[1], direction: "sent" });
  }
}

function onFrame({ requestId, response }) {
  if (!state.sockets.has(requestId) || response.opcode !== 1) return;
  const frame = response.payloadData;
  const socket = requestId;
  state.counters.frames += 1;
  if (frame === "2") {                                     // Engine.IO ping servera
    enqueue("ws_ping", { socket });
  } else if (frame.startsWith("0{")) {                      // Engine.IO handshake – sid sa neposiela
    const h = JSON.parse(frame.slice(1));
    enqueue("ws_handshake", { socket, ping_interval: h.pingInterval, ping_timeout: h.pingTimeout });
  } else if (/^4[014]\//.test(frame)) {                     // Socket.IO connect / disconnect / connect_error
    const namespace = frame.slice(3).split(/[,[{]/, 1)[0];
    if (LIVE_NAMESPACE.test(namespace)) {
      enqueue(frame[1] === "0" ? "ws_ns" : "ws_ns_closed", { socket, namespace, error: frame[1] === "4" });
    }
  } else if (/^4[56]/.test(frame)) {                        // nepodporované Socket.IO binary event/ack
    const header = /^4[56]\d*-(?:\/([^,]*),)?/.exec(frame);
    const event = /^4[56]\d*-(?:\/[^,]*,)?\d*\["([^"\\]+)"/.exec(frame);
    if ((header && LIVE_NAMESPACE.test(header[1] || "")) || (event && FORWARD_EVENTS.has(event[1]))) {
      enqueue("frame_error", { socket, error: "binárna live Socket.IO udalosť nie je podporovaná" });
    } else {
      state.counters.filtered += 1;
    }
  } else {
    const m = EVENT_FRAME.exec(frame);
    if (m && FORWARD_EVENTS.has(m[2])) {
      state.counters.forwarded += 1;
      enqueue("ws_event", { socket, frame });
    } else {
      state.counters.filtered += 1;                         // iné udalosti sa zahodia bez obsahu
    }
  }
}

// ------------------------------------------------------------------ popup
chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg?.type === "state") {
    reply({ version: VERSION, instance: INSTANCE, settings: state.settings, tabId: state.tabId, path: state.path,
            sockets: state.sockets.size, queue: state.queue.length, dropped: state.dropped,
            receiver: state.receiver, receiverError: state.receiverError, lastError: state.lastError,
            counters: state.counters, resyncAttempts: state.resyncAttempts });
    return false;
  }
  if (msg?.type === "reload") {
    if (state.tabId !== null) chrome.tabs.reload(state.tabId);
    reply({ ok: state.tabId !== null });
    return false;
  }
  if (msg?.type === "watch_active") {
    (async () => {
      const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
      if (!tab || !isTipsport(tab.url)) return reply({ ok: false, error: "aktívna karta nie je Tipsport" });
      if (state.tabId !== tab.id) {
        await detach("prepnuté na inú kartu");
        await attach(tab.id, tab.url);
      }
      reply({ ok: state.tabId === tab.id, error: state.lastError });
    })();
    return true;
  }
  return false;
});

ensureAttached();
