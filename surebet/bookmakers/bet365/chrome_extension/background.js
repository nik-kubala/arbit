"use strict";

const ENDPOINT = "http://127.0.0.1:8771/ingest";
const PROTOCOL = "bet365-capture/1";
const MAX_QUEUE_BYTES = 6 * 1024 * 1024;
const MAX_DATA = 1000000;
const tabs = new Map();
const instance = crypto.randomUUID();
const encoder = new TextEncoder();
const privateField = /(?:^|[;|])(?:authorization|cookie|set-cookie|sid|session|token|access_token)=/i;
const metadata = new Set(["P_CONFIG", "PV_CHARTS", "P-ENDP", "PVG_CONFIG_1", "PVG_IPPG", "EMPTY"]);
let client, sequence = 0, queue = [], queuedBytes = 0, sending = false, pending = null;
// Automatický režim pre server: operátor ho raz zapne v popupe (prežije reštart profilu) a rozšírenie
// samo pripája pasívny zber ku každej karte s allowedPage() adresou. Odmietnutie prístupu sa ukladá
// trvalo, kým ho operátor v popupe nezruší – auto režim sa po 401/403/429/blocked znova nepripája.
let auto = false, autoBlock = {};
const attaching = new Set();      // karty, ktorých pripájanie práve beží (súbeh onCreated/onUpdated)
const skip = new Map();           // karta -> dôvod, prečo ju auto režim teraz nepripája (len do zmeny adresy)
const off = new Set();            // karty, ktoré operátor ručne vypol; auto režim ich do zatvorenia karty nekontroluje
const ready = chrome.storage.local.get(["client", "auto", "autoBlock", "off"]).then(async saved => {
  client = saved.client || crypto.randomUUID();
  if (!saved.client) await chrome.storage.local.set({client});
  auto = saved.auto === true;
  autoBlock = saved.autoBlock && typeof saved.autoBlock === "object" ? saved.autoBlock : {};
  // Ručne vypnuté karty musia prežiť reštart service workera, inak by ich auto režim hneď zapol späť.
  for (const id of Array.isArray(saved.off) ? saved.off : []) if (Number.isInteger(id)) off.add(id);
  if (auto) sweep();
});

function badge(tabId, text, title) {
  chrome.action.setBadgeText({tabId, text}).catch(() => {});
  chrome.action.setBadgeBackgroundColor({tabId, color: text === "ON" ? "#16794a" : "#a42727"}).catch(() => {});
  chrome.action.setTitle({tabId, title}).catch(() => {});
}

function push(state, type, fields = {}) {
  const message = {seq: ++sequence, at: Date.now() / 1000, tab: state.id,
    generation: state.generation, type, ...fields};
  const bytes = encoder.encode(JSON.stringify(message)).length;
  queue.push({message, bytes});
  queuedBytes += bytes;
}

function gap(state) {
  push(state, "gap");
  badge(state.id, "!", "Bet365: strata zberu; obnovte kartu pre nové snímky");
}

function emit(state, type, fields = {}) {
  if (fields.data && fields.data.length > MAX_DATA) {
    gap(state);
    return;
  }
  push(state, type, fields);
  if (queue.length + (pending?.batch.length || 0) > 1000 || queuedBytes + (pending?.size || 0) > MAX_QUEUE_BYTES) {
    queue = [];
    queuedBytes = 0;
    for (const current of tabs.values()) gap(current);
  }
}

async function flush() {
  await ready;
  if (sending || (!pending && !queue.length)) return;
  sending = true;
  if (!pending) {
    let count = 0, size = 0;
    while (count < queue.length && count < 64 && (!count || size + queue[count].bytes <= 512000)) {
      size += queue[count++].bytes;
    }
    pending = {batch: queue.splice(0, count), size};
    queuedBytes -= size;
  }
  const messages = pending.batch.map(item => item.message);
  try {
    const response = await fetch(ENDPOINT, {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({protocol: PROTOCOL, client, instance, messages}), signal: AbortSignal.timeout(5000)});
    if (response.status >= 400 && response.status < 500) {
      for (const state of [...tabs.values()]) await stop(state, "Receiver odmietol dávku; obnovte rozšírenie a zber");
      queue = [];
      queuedBytes = 0;
      pending = null;
      return;
    }
    if (!response.ok) throw new Error("receiver unavailable");
    const reply = await response.json();
    if (reply.ack !== messages[messages.length - 1].seq || reply.instance !== instance) throw new Error("invalid ACK");
    pending = null;
  } catch {
    // Stratený ACK: rovnaká dávka musí zostať nemenná aj pri príchode ďalších správ.
  } finally {
    sending = false;
  }
}

function allowedPage(url) {
  try {
    const parsed = new URL(url);
    return (parsed.protocol === "https:" && parsed.hostname === "www.bet365.com") ||
      (parsed.protocol === "http:" && parsed.hostname === "127.0.0.1" && parsed.pathname.startsWith("/bet365-mock"));
  } catch { return false; }
}

function allowedNetwork(state, url, socket = false) {
  try {
    const parsed = new URL(url);
    if (state.mock) return parsed.hostname === "127.0.0.1" && parsed.port === state.port &&
      parsed.pathname.startsWith("/bet365-mock/") && (socket ? parsed.protocol === "ws:" : parsed.protocol === "http:");
    return socket ? parsed.protocol === "wss:" && /^premws-[a-z0-9-]+\.365lpodds\.com$/.test(parsed.hostname) && parsed.pathname === "/zap/" :
      parsed.protocol === "https:" && parsed.hostname === "www.bet365.com" && parsed.pathname.includes("contentapi/");
  } catch { return false; }
}

function navigate(state) {
  state.generation++;
  state.requests.clear();
  for (const socket of state.sockets.values()) { socket.known.clear(); socket.seen = false; }
  emit(state, "navigation");
  for (const socket of state.sockets.values()) emit(state, "socket_open", {socket: socket.id});
}

async function detach(tabId) {
  try { await chrome.debugger.detach({tabId}); } catch { /* vlastný debugger už mohol skončiť */ }
}

async function stop(state, title = "Bet365: pasívny zber je vypnutý", blocked = false) {
  tabs.delete(state.id);
  emit(state, blocked ? "blocked" : "stop");
  if (blocked && (auto || state.auto)) {
    // Odmietnutie prístupu platí do ručného vypnutia/zapnutia auto režimu. Bez tohto by každá
    // recyklovaná karta skúsila debugger znova a server by zbieral prázdno.
    // Blokácia musí platiť skôr, než sa čokoľvek čaká: `onUpdated`/`onCreated` môžu počas
    // odpojenia pripojiť kartu znova a `attach` by ju nechal bežať.
    autoBlock = {at: Date.now() / 1000, tab: state.id};
    skip.clear();
    try { await chrome.storage.local.set({autoBlock}); } catch { /* storage môže byť nedostupné */ }
  }
  await detach(state.id);
  badge(state.id, blocked ? "!" : "", title);
}

async function saveOff() {
  try { await chrome.storage.local.set({off: [...off]}); } catch { /* storage môže byť nedostupné */ }
}

function vetoed(tabId) {
  return !auto || autoBlock.at || off.has(tabId);   // auto režim kartu práve nechce
}

async function attach(tab, byAuto = false) {
  const parsed = new URL(tab.url);
  const state = {id: tab.id, url: tab.url, mock: parsed.hostname === "127.0.0.1", port: parsed.port,
    generation: 1, requests: new Map(), sockets: new Map(), auto: byAuto};
  try {
    await chrome.debugger.attach({tabId: tab.id}, "1.3");
  } catch {
    return false;                                   // DevTools alebo iný debugger už kartu drží
  }
  if (byAuto && vetoed(tab.id)) {                   // medzitým sa zber zablokoval alebo vypol
    await detach(tab.id);
    return false;
  }
  tabs.set(tab.id, state);
  emit(state, "start");
  try {
    await chrome.debugger.sendCommand({tabId: tab.id}, "Network.enable",
      {maxResourceBufferSize: 4 * 1024 * 1024, maxTotalBufferSize: 16 * 1024 * 1024});
  } catch {
    // Offset sa nepodaril (napr. dočasne obsadený debugger) – nesmie to vyzerať ako blokácia
    // od Bet365, inak by auto režim prestal fungovať do ručného zásahu.
    if (tabs.get(tab.id) === state) await stop(state, "Bet365: debugger sa nepodarilo pripraviť");
    return false;
  }
  if (byAuto && vetoed(tab.id)) {                   // blokácia prišla počas `Network.enable`
    if (tabs.get(tab.id) === state) await stop(state, "Bet365: auto režim sa medzitým zmenil");
    return false;                                   // inak už `stop` beží a debugger odpojí sám
  }
  badge(tab.id, "ON", byAuto ? "Bet365: automatický pasívny zber" : "Bet365: pasívny zber; raz obnovte kartu pre úvodné snímky");
  await flush();
  return true;
}

async function autoAttach(tabId, url) {
  if (vetoed(tabId) || tabs.has(tabId) || attaching.has(tabId)) return;
  if (!allowedPage(url)) return;
  if (skip.get(tabId) === url) return;
  skip.delete(tabId);
  attaching.add(tabId);
  try {
    if (!await attach({id: tabId, url}, true)) skip.set(tabId, url);   // skús znova až pri zmene adresy
  } finally {
    attaching.delete(tabId);
  }
}

async function sweep() {
  // Pri štarte service workera pripoj už otvorené karty; volá sa z `ready`, preto naň NEČAKÁ.
  if (!auto || autoBlock.at) return;
  let found = [];
  try { found = await chrome.tabs.query({}); } catch { return; }
  for (const tab of found) await autoAttach(tab.id, tab.url || tab.pendingUrl);
}

async function setAuto(value) {
  await ready;
  auto = value === true;
  autoBlock = {};                        // ručné prepnutie auto režimu zruší aj blokáciu
  skip.clear();
  off.clear();                           // a aj ručné vypnutia kariet – operátor práve rozhodol globálne
  try { await chrome.storage.local.set({auto, autoBlock, off: []}); } catch { /* … */ }
  if (!auto) {
    for (const state of [...tabs.values()]) if (state.auto) await stop(state, "Bet365: auto režim vypnutý");
    return;
  }
  sweep();
}

async function toggle(tab) {
  await ready;
  const existing = tabs.get(tab.id);
  if (existing) {
    // Operátor kartu práve vypol – auto režim ju nesmie hneď zapnúť späť. Rešpektujeme to do
    // zatvorenia karty (nová karta pri recyklácii sa zapne normálne). `off` musí platiť skôr,
    // než sa čokoľvek čaká, inak ju `onUpdated` počas odpojenia pripojí znova.
    off.add(tab.id);
    await saveOff();
    await stop(existing);
    await flush();
    return;
  }
  if (!allowedPage(tab.url)) {
    badge(tab.id, "!", "Zber povoľte len na verejnej Bet365 karte");
    return;
  }
  if (off.delete(tab.id)) await saveOff();
  skip.delete(tab.id);
  if (await attach(tab)) return;
  badge(tab.id, "!", "Bet365: zavrite DevTools alebo iný debugger a skúste znova");
}

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id || !sender.url?.startsWith(chrome.runtime.getURL("popup.html"))) return;
  if (message.type === "list") {
    ready.then(() => chrome.tabs.query({})).then(found => reply({auto, blocked: Boolean(autoBlock.at),
      tabs: found.filter(tab => allowedPage(tab.url)).map(tab =>
      ({id: tab.id, title: tab.title || "Bet365", capturing: tabs.has(tab.id), auto: tabs.get(tab.id)?.auto === true}))}));
    return true;
  }
  if (message.type === "auto") {
    setAuto(message.value === true).then(() => reply({auto, blocked: Boolean(autoBlock.at)}))
      .catch(() => reply({error: "Nastavenie auto režimu zlyhalo."}));
    return true;
  }
  if (message.type === "toggle" && Number.isInteger(message.tabId)) {
    chrome.tabs.get(message.tabId).then(tab => toggle(tab)).then(() =>
      reply({capturing: tabs.has(message.tabId)})).catch(() => reply({error: "Karta alebo debugger nie je dostupný."}));
    return true;
  }
});

chrome.tabs.onUpdated.addListener((tabId, change) => {
  const state = tabs.get(tabId);
  if (!state) {
    // Nová karta automatu: pripájame už pri `loading`, aby sme stihli úvodné snímky po navigácii.
    // `autoAttach` sám porovná adresu s `skip`, takže po externom odpojení nevznikne slučka.
    const url = change.url || change.pendingUrl;
    if (url) autoAttach(tabId, url);
    return;
  }
  if (!change.url || state.url === change.url) return;
  if (!allowedPage(change.url)) { stop(state); return; }
  state.url = change.url;
  navigate(state);
});
chrome.tabs.onCreated.addListener(tab => {
  const url = tab.url || tab.pendingUrl;
  if (url) autoAttach(tab.id, url);
});
chrome.tabs.onRemoved.addListener(tabId => {
  skip.delete(tabId);
  if (off.delete(tabId)) saveOff();
  attaching.delete(tabId);
  const state = tabs.get(tabId);
  if (state) stop(state);
});
chrome.debugger.onDetach.addListener(source => {
  const state = tabs.get(source.tabId);
  if (!state) return;
  tabs.delete(source.tabId);
  emit(state, "stop");
  badge(state.id, "!", "Bet365: debugger bol odpojený; staré kurzy sa nepoužijú");
  // Auto režim sa nesmie pripájať v slučke: tú istú adresu skúsi znova až po jej zmene.
  if (state.auto) skip.set(source.tabId, state.url);
});

function publicFrame(state, socket, data) {
  const accepted = [];
  for (const message of data.split("\x08")) {
    if (!message) continue;
    if (/^(?:100|101)(?:\b|$)/.test(message)) {
      if (socket.seen) gap(state);
      continue;
    }
    if (!["\x14", "\x15"].includes(message[0]) || !message.includes("\x01")) {
      if (socket.seen) gap(state);
      continue;
    }
    const split = message.indexOf("\x01"), target = message.slice(1, split), body = message.slice(split + 1);
    if (/^[AS]_/.test(target) || metadata.has(target)) continue;
    if (privateField.test(body) || /eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\./.test(body)) { gap(state); continue; }
    const operation = body.slice(0, 2);
    if (!["F|", "U|", "I|", "D|"].includes(operation)) { gap(state); continue; }
    const known = target.split("/").some(part => socket.known.has(part));
    const full = operation === "F|" && (/^PM[0-9]+-[0-9]+$/.test(target) || /\|(?:EV|MA|PA);/.test(body));
    if (target !== "__time" && !known && !full && !/(?:^|;)OD=/.test(body)) continue;
    if (operation === "F|" || operation === "I|") {
      for (const match of body.matchAll(/(?:^|;)IT=([^;|]+)/g)) socket.known.add(match[1]);
      socket.known.add(target);
      if (socket.known.size > 50000) { socket.known.clear(); gap(state); continue; }
    }
    if (target !== "__time") socket.seen = true;
    accepted.push(message);
  }
  if (accepted.length) emit(state, "ws", {socket: socket.id, data: accepted.join("\x08")});
}

chrome.debugger.onEvent.addListener(async (source, method, params) => {
  const state = tabs.get(source.tabId);
  if (!state) return;
  if (method === "Network.requestWillBeSent") {
    if (params.type === "Document" && allowedPage(params.request.url) &&
        (new URL(params.request.url).pathname === "/" || state.mock && new URL(params.request.url).pathname === "/bet365-mock/")) navigate(state);
    if (allowedNetwork(state, params.request.url) && Number.isFinite(params.wallTime)) {
      if (state.requests.size >= 128) { state.requests.clear(); gap(state); }
      state.requests.set(params.requestId, {path: new URL(params.request.url).pathname,
        request_at: params.wallTime, generation: state.generation, status: null});
    }
  } else if (method === "Network.responseReceived") {
    const request = state.requests.get(params.requestId);
    if (!request) return;
    request.status = params.response.status;
    if ([401, 403, 429].includes(request.status)) await stop(state, "Bet365: odmietnutý prístup; zber zastavený bez ďalších pokusov", true);
  } else if (method === "Network.loadingFinished") {
    const request = state.requests.get(params.requestId);
    if (!request) return;
    state.requests.delete(params.requestId);
    if (request.status !== 200 || request.generation !== state.generation) return;
    const at = Date.now() / 1000;
    try {
      const result = await chrome.debugger.sendCommand({tabId: state.id}, "Network.getResponseBody", {requestId: params.requestId});
      if (tabs.get(state.id) !== state || request.generation !== state.generation) return;
      if (result.body.length > 4 * MAX_DATA) { gap(state); return; }
      const data = result.base64Encoded ? new TextDecoder().decode(Uint8Array.from(atob(result.body), c => c.charCodeAt(0))) : result.body;
      if (data.startsWith("F|")) emit(state, "http", {path: request.path, request_at: request.request_at, data, at});
      else if (/(?:coupon|partial|markets|upcomingmatches)$/.test(request.path) && data.trim()) gap(state);
    } catch { gap(state); }
  } else if (method === "Network.loadingFailed") {
    if (state.requests.delete(params.requestId)) gap(state);
  } else if (method === "Network.webSocketCreated" && allowedNetwork(state, params.url, true)) {
    const socket = {id: params.requestId, known: new Set(), seen: false};
    state.sockets.set(socket.id, socket);
    emit(state, "socket_open", {socket: socket.id});
  } else if (method === "Network.webSocketHandshakeResponseReceived") {
    if (state.sockets.has(params.requestId) && [401, 403, 429].includes(params.response.status)) await stop(state, "Bet365: odmietnutý WebSocket; zber zastavený", true);
  } else if (method === "Network.webSocketFrameReceived") {
    const socket = state.sockets.get(params.requestId);
    if (socket) {
      if (params.response.opcode !== 1) gap(state);
      else publicFrame(state, socket, params.response.payloadData);
    }
  } else if (["Network.webSocketClosed", "Network.webSocketFrameError"].includes(method)) {
    if (state.sockets.delete(params.requestId)) emit(state, method.endsWith("Closed") ? "socket_closed" : "socket_error", {socket: params.requestId});
  }
});

setInterval(flush, 1000);
setInterval(() => { for (const state of tabs.values()) emit(state, "contact"); }, 5000);
chrome.alarms.create("flush", {periodInMinutes: 0.5});
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === "flush") flush(); });
