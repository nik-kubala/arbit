// Surebet – Tipsport LIVE + PRE-MATCH: pasívne čítanie siete otvorených kariet Tipsportu.
// Každá sledovaná karta má vlastnú generáciu (stúpa pri pripojení a každej zmene cesty), vlastnú
// sekvenciu správ a frontu; dávka pre receiver nesie vždy práve jednu generáciu protokolu 2.
// Režim "live" (/live…): telá 3 REST odpovedí ponuky a textové Socket.IO rámce LE, LMEG a LEDC + riadenie.
// Režim "prematch" (/kurzy…): telá 4 športových REST odpovedí (sports, top, offer, detail); detail zápasu
// (aj jeho podpohľad, napr. /co-sa-tipuje) len po explicitnom výbere karty. Nikdy sa neposielajú hlavičky,
// cookies, tokeny, sid, telá požiadaviek, športové štatistiky, tikety ani neznáme udalosti/rámce. Obnovenie
// karty na tlačidlo alebo pri zapnutom auto-resyncu (iba LIVE). Výnimka: explicitne spustený
// jednorazový 15-minútový test jedného PRE-MATCH alebo LIVE odkazu spravuje iba vlastné natívne karty.
// Voliteľný merací režim kapacity (predvolene vypnutý, samostatný kanál /ingest-measure): posiela len
// mená namespaces, JOIN_ROOM (meno miestnosti) a počty rámcov; obsahy UO/LM rámcov len pre explicitne
// vybrané testovacie zápasy. Meranie nikdy neovplyvňuje potvrdený LIVE stav ani bežný zber.
import { CONFIG } from "./config.js";
import { AutoMatchTest } from "./auto_measure.js";

const VERSION = chrome.runtime.getManifest().version;
const INSTANCE = crypto.randomUUID();          // nová inštancia = receiver vie, že mohol prísť o správy
const MAX_QUEUE = 3000;                        // neodoslané správy, keď receiver nebeží
const MAX_BATCH = 200;
const HEARTBEAT_MS = 5000;
const RESYNC_AFTER_MS = CONFIG.resyncAfterMs;
const RESYNC_MIN_GAP_MS = CONFIG.resyncMinGapMs;
const RESYNC_MAX_ATTEMPTS = 5;                 // potom už len ručne
const MEASURE_MAX_EVENTS = 12;                 // koľko názvov udalostí na namespace
const MEASURE_MAX_TEST_MATCHES = 5;            // koľko testovacích zápasov sa meria súčasne
const LIVE_DETAIL_PAGE = /^\/live\/zapas\/[^/]+\/(\d+)(?:\/[^?]*)?$/;
const LM_PATCH_REQUEST = /^\/rest\/offer\/v3\/live\/matches\/(\d+)\/patches$/;

const LIVE_REST = [
  [/^\/rest\/offer\/v1\/live\/in-play\/entities$/, "entities"],
  [/^\/rest\/offer\/v1\/live\/in-play\/event-groups\/odds$/, "odds"],
  [/^\/rest\/offer\/v1\/live\/event-groups\/matches$/, "catalog"],
];
const PREMATCH_REST = [
  [/^\/rest\/offer\/v6\/sports$/, "sports"],
  [/^\/rest\/offer\/v1\/matches\/top$/, "top"],
  [/^\/rest\/offer\/v2\/offer$/, "offer"],
  [/^\/rest\/offer\/v3\/matches\/\d+$/, "detail"],
];
const FORWARD_EVENTS = new Set(["LE", "LMEG", "LEDC"]);
const LIVE_NAMESPACE = /^(LE|LMEG)[A-Za-z]*$/;
const EVENT_FRAME = /^42(?:\/([^,]*),)?\d*\["([^"\\]+)"/;
const DETAIL_PAGE = /^\/kurzy\/zapas\/[^/]+\/(\d+)(?:\/[^?]*)?$/;   // vrátane podpohľadov, napr. /co-sa-tipuje
const DETAIL_REQUEST = /^\/rest\/offer\/v3\/matches\/(\d+)$/;

const settings = { enabled: true, autoResync: CONFIG.autoResyncDefault, receiverUrl: CONFIG.receiverUrl,
                   measure: CONFIG.measureDefault };
const sources = new Map();       // tabId -> sledovaná karta/generácia
const retiring = new Set();      // zdroje po detached: len doodoslať frontu, potom zahodiť
const genCounter = new Map();    // tabId -> najvyššia použitá generácia (prežije aj zatvorenie zdroja)
const blockedTabs = new Set();   // používateľ zrušil ladenie – znova len cez explicitné Sledovať
let selected = {};               // tabId -> vybraná cesta detailu (chrome.storage.session)
let testMatches = {};            // výslovne vybrané LIVE alebo PRE-MATCH meracie zápasy
let sportSource = null;          // používateľom zvolená PRE-MATCH športová karta
let liveOverviewSource = null;   // používateľom zvolená LIVE prehľadová karta pre ručný LMJPID test
let globalSending = false;
let globalRetryTimer = null;
let receiverError = null;
let lastError = null;
let autoTest = null;

const ready = Promise.all([
  chrome.storage.local.get(["enabled", "autoResync", "receiverUrl", "measure"]),
  chrome.storage.session.get(["selected", "blocked", "testMatches", "sportSource", "liveOverviewSource"]),
]).then(([local, session]) => {
  for (const [k, v] of Object.entries(local)) if (v !== undefined) settings[k] = v;
  if (session && typeof session.selected === "object" && session.selected) selected = session.selected;
  if (session && typeof session.testMatches === "object" && session.testMatches) testMatches = session.testMatches;
  if (session && session.sportSource && Number.isInteger(session.sportSource.tab_id)) sportSource = session.sportSource;
  if (session && session.liveOverviewSource && Number.isInteger(session.liveOverviewSource.tab_id)) {
    liveOverviewSource = session.liveOverviewSource;
  }
  if (session && Array.isArray(session.blocked)) for (const tab of session.blocked) blockedTabs.add(tab);
});

const now = () => Date.now() / 1000;
const isTipsport = (url) => typeof url === "string" && url.startsWith(CONFIG.origin + "/");

function pathOf(url) {
  try { return new URL(url).pathname; } catch { return null; }
}

function modeForPath(path) {
  if (typeof path !== "string") return null;
  if (path === "/live" || path.startsWith("/live/")) return "live";
  if (path === "/kurzy" || path.startsWith("/kurzy/")) return "prematch";
  return null;
}

function detailIdOf(path) {
  const m = DETAIL_PAGE.exec(path || "");
  return m ? m[1] : null;
}

function endpointFor(url, mode) {
  let u;
  try { u = new URL(url); } catch { return null; }
  if (u.origin !== CONFIG.origin) return null;
  const list = mode === "live" ? LIVE_REST : PREMATCH_REST;
  for (const [re, name] of list) if (re.test(u.pathname)) return name;
  return null;
}

// Detailová odpoveď patrí len vybranému zápasu karty; cudzie detaily (súvisiaci obsah stránky) sa zahodia.
function detailMatches(source, url) {
  let u;
  try { u = new URL(url); } catch { return false; }
  const m = DETAIL_REQUEST.exec(u.pathname);
  return m !== null && m[1] === detailIdOf(source.path);
}

// Telo odpovede sa smie čítať len vtedy, keď finálna adresa zodpovedá pôvodne pozorovanej požiadavke.
function sameTarget(entry, url) {
  let u;
  try { u = new URL(url); } catch { return false; }
  return u.origin === CONFIG.origin && u.pathname === entry.requestPath;
}

function nextGeneration(tabId) {
  const gen = (genCounter.get(tabId) || 0) + 1;
  genCounter.set(tabId, gen);
  return gen;
}

function persistSelected() {
  chrome.storage.session.set({ selected }).catch(() => {});
}

function persistBlocked() {
  chrome.storage.session.set({ blocked: [...blockedTabs] }).catch(() => {});
}

function persistTestMatches() {
  chrome.storage.session.set({ testMatches }).catch(() => {});
}

const measureOn = () => settings.measure === true;

function liveDetailIdOf(path) {
  const m = LIVE_DETAIL_PAGE.exec(path || "");
  return m ? m[1] : null;
}

function namespaceOfFrame(frame) {
  if (frame.startsWith("42/") || frame.startsWith("40/") || frame.startsWith("41/") || frame.startsWith("44/")) {
    const m = /^4[0124]\/([^,]*)/.exec(frame);
    const namespace = m ? (m[1] || "/") : null;
    if (!namespace || namespace === "/") return namespace;
    if (/^(?:LE[A-Za-z]*|LMEG[A-Za-z]*|(?:MID|LMSID|LMJPID)\d+[A-Za-z]*|F_MATCH\d+|B)$/.test(namespace)) {
      return namespace;
    }
    // Session identitu ani neznáme názvy neposielaj; zachovaj iba agregované počty.
    return namespace.startsWith("S") ? "Sredacted" : "other";
  }
  if (frame.startsWith("42")) return "/";
  return null;
}

function eventOfFrame(frame) {
  if (!frame.startsWith("42")) return null;
  const start = frame.indexOf("[");
  if (start < 0) return null;
  try {
    const payload = JSON.parse(frame.slice(start));
    return Array.isArray(payload) && typeof payload[0] === "string" ? payload[0] : null;
  } catch { return null; }
}

function matchIdOfNamespace(namespace) {
  const m = /^(?:(?:MID|LMSID|LMJPID)(\d+)[A-Za-z]*|F_MATCH(\d+))$/.exec(namespace || "");
  return m ? (m[1] || m[2]) : null;
}

// Mená a počty pre všetky namespaces; tela rámcov sa nečítajú (event = len názov udalosti).
function bumpNamespace(source, namespace, direction, event) {
  if (!measureOn()) return;
  const m = source.measure;
  let entry = m.ns.get(namespace);
  if (!entry) {
    entry = { rx: 0, tx: 0, events: new Map(), connects: 0, last: now() };
    m.ns.set(namespace, entry);
  }
  if (direction === "rx") { entry.rx += 1; m.frames.rx += 1; } else { entry.tx += 1; m.frames.tx += 1; }
  entry.last = now();
  if (direction === "rx" && event && /^(LE|LMEG|MID|LMSID|LMJPID|F_MATCH)/.test(namespace)) {
    entry.events.set(event, (entry.events.get(event) || 0) + 1);
    m.events.set(event, (m.events.get(event) || 0) + 1);
  }
}

// Kumulatívny súčet pre heartbeat; všetky pozorované verejné namespaces, max. 12 mien udalostí na namespace.
function measureSnapshot(source) {
  const m = source.measure;
  const namespaces = {};
  const names = [...m.ns.keys()].sort();
  for (const name of names) {
    const entry = m.ns.get(name);
    const events = {};
    for (const [event, count] of [...entry.events.entries()].sort((a, b) => b[1] - a[1]).slice(0, MEASURE_MAX_EVENTS)) {
      events[event] = count;
    }
    namespaces[name] = { rx: entry.rx, tx: entry.tx, events, last: entry.last };
  }
  const joins = {};
  for (const [name, entry] of m.joins) joins[name] = { event: entry.event, room: entry.room, count: entry.count, last: entry.last };
  const test = {};
  for (const [id, entry] of m.test) test[id] = { uo: entry.uo, lm: entry.lm, uo_last: entry.uo_last, lm_last: entry.lm_last };
  return { active: measureOn(), ns: namespaces, joins, ws: { ...m.ws }, http: { ...m.http },
           frames: { ...m.frames }, events: Object.fromEntries([...m.events.entries()]),
           uo: m.uo, lm: m.lm, uo_last: m.uo_last, lm_last: m.lm_last, test,
           namespaces_total: names.length };
}

// Testovací zápas: tela UO/LM sa posielajú len pre explicitne vybrané matchId.
function testEntryFor(source, matchId) {
  let entry = source.measure.test.get(matchId);
  if (!entry) {
    entry = { uo: 0, lm: 0, uo_last: null, lm_last: null };
    source.measure.test.set(matchId, entry);
  }
  return entry;
}

function prematchTest(matchId) {
  const test = testMatches[matchId];
  return test && test.kind === "prematch" ? test : null;
}

function liveTest(matchId) {
  const test = testMatches[matchId];
  return test && test.kind === "live" && test.experiment_id ? test : null;
}

// Anotácie životného cyklu LIVE experimentu idú cez stále otvorený vlastný hlavný prehľad.
function liveMarker(test, type, fields = {}, at = now()) {
  const source = sources.get(test.overview_tab_id);
  if (!source || source.mode !== "live") return false;
  enqueueMeasure(source, type, { experiment_id: test.experiment_id, match_id: test.match_id, ...fields }, at);
  return true;
}

function pauseLiveExperiments(reason, tabId = null) {
  for (const test of Object.values(testMatches)) {
    if (!test.experiment_id || test.kind !== "live") continue;
    if (test.phase === "complete" || test.phase === "paused") continue;
    if (tabId !== null && tabId !== test.overview_tab_id && tabId !== test.detail_tab_id
        && !(test.control_tabs || []).includes(tabId)) continue;
    liveMarker(test, "live_pause", { reason });
    test.phase = "paused";
    test.reason = reason;
  }
  persistTestMatches();
}

// Kontrolný detail (vlastný alebo cudzí) sa eviduje; otvorenie pred koncom intervalu beh zneplatní.
function noteLiveDetail(tabId, url) {
  if (!measureOn()) return;
  const test = liveTest(liveDetailIdOf(pathOf(url)));
  if (!test || tabId === test.detail_tab_id || test.phase === "paused" || test.phase === "complete") return;
  test.control_tabs ??= [];
  if (test.control_tabs.includes(tabId)) return;
  test.control_tabs.push(tabId);
  liveMarker(test, "live_detail_open", { detail_tab_id: tabId });
  if (!test.end_at) {
    test.phase = "invalid";
    test.reason = "kontrolný detail otvorený pred ukončením intervalu";
  }
  persistTestMatches();
}

// Plná natívna LM odpoveď vybraného zápasu; ručné LIVE testy naďalej idú cez rest_measure.
function captureLiveDetail(source, entry, status, body = null, error = null, at = now()) {
  if (!measureOn() || entry.endpoint !== "lm") return false;
  const test = liveTest(entry.matchId);
  if (!test || test.phase === "paused") return false;
  enqueueMeasure(source, "live_snapshot", { experiment_id: test.experiment_id, match_id: test.match_id,
    request_path: entry.requestPath, started_at: entry.startedAt, status,
    ...(body === null ? {} : { body }), ...(error === null ? {} : { error }) }, at);
  if (status === 200 && body !== null) {
    if (source.tabId === test.detail_tab_id && !test.closed_at) {
      test.snapshot_at = at;
      test.phase = "detail_open";
    } else if (test.end_at && source.tabId !== test.detail_tab_id) {
      test.phase = "complete";
    }
    persistTestMatches();
  }
  return true;
}

function registerLiveTest(overview, detailTabId, path, experimentId, captureFromNavigation = false, mechanism = "mid_uo") {
  const matchId = liveDetailIdOf(path);
  const detail = sources.get(detailTabId);
  const test = { kind: "live", mechanism, path, match_id: Number(matchId), added_at: now(),
    experiment_id: experimentId, overview_tab_id: overview.tabId, overview_path: overview.path,
    overview_generation: overview.generation, detail_tab_id: detailTabId,
    detail_path: detail ? detail.path : null, detail_generation: detail ? detail.generation : null,
    phase: "await_baseline", control_tabs: [] };
  testMatches[matchId] = test;
  liveMarker(test, "live_start", { overview_tab_id: overview.tabId, overview_path: overview.path,
    overview_generation: overview.generation, detail_tab_id: detailTabId,
    detail_path: test.detail_path, detail_generation: test.detail_generation,
    mechanism, overview_capture_from_navigation: captureFromNavigation });
  persistTestMatches();
  return test;
}

function endLiveTest(test) {
  const overview = sources.get(test.overview_tab_id);
  if (!measureOn() || test.phase !== "overview_only" || !overview
      || overview.generation !== test.overview_generation) return false;
  test.end_at = now();
  liveMarker(test, "live_window_end", { measure_dropped: overview.mdropped }, test.end_at);
  test.phase = "await_final";
  persistTestMatches();
  return true;
}

function measuredDetail(path) {
  const test = prematchTest(detailIdOf(path));
  return measureOn() && test && test.phase !== "paused";
}

// Anotácie životného cyklu idú cez stále otvorenú športovú kartu, nie cez zatvorený detail.
function prematchMarker(test, type, fields = {}, at = now()) {
  const source = sources.get(test.sport_tab_id);
  if (!source || source.mode !== "prematch") return false;
  enqueueMeasure(source, type, { experiment_id: test.experiment_id, match_id: test.match_id, ...fields }, at);
  return true;
}

function pausePrematchTests(reason, tabId = null) {
  for (const test of Object.values(testMatches)) {
    if (test.kind !== "prematch" || test.phase === "complete" || test.phase === "paused") continue;
    if (tabId !== null && tabId !== test.sport_tab_id && tabId !== test.detail_tab_id
        && !(test.control_tabs || []).includes(tabId)) continue;
    prematchMarker(test, "pm_pause", { reason });
    test.phase = "paused";
    test.reason = reason;
  }
  persistTestMatches();
}

function notePrematchDetail(tabId, url) {
  if (!measureOn()) return;
  const test = prematchTest(detailIdOf(pathOf(url)));
  if (!test || tabId === test.detail_tab_id || test.phase === "paused" || test.phase === "complete") return;
  test.control_tabs ??= [];
  if (test.control_tabs.includes(tabId)) return;
  test.control_tabs.push(tabId);
  prematchMarker(test, "pm_detail_open", { detail_tab_id: tabId });
  if (!test.end_at) {
    test.phase = "invalid";
    test.reason = "kontrolný detail otvorený pred ukončením intervalu";
  }
  persistTestMatches();
}

function capturePrematchDetail(source, entry, status, body = null, error = null, at = now()) {
  if (!measureOn() || entry.endpoint !== "detail") return;
  const matched = DETAIL_REQUEST.exec(entry.requestPath);
  const test = matched && prematchTest(matched[1]);
  if (!test || test.phase === "paused") return;
  enqueueMeasure(source, "pm_snapshot", { experiment_id: test.experiment_id, match_id: test.match_id,
    request_path: entry.requestPath, started_at: entry.startedAt, status,
    ...(body === null ? {} : { body }), ...(error === null ? {} : { error }) }, at);
  if (status === 200 && body !== null) {
    if (source.tabId === test.detail_tab_id && !test.closed_at) {
      test.snapshot_at = at;
      test.phase = "detail_open";
    } else if (test.end_at && source.tabId !== test.detail_tab_id) {
      test.phase = "complete";
    }
    persistTestMatches();
  }
}

function registerPrematchTest(sport, detailTabId, path, experimentId = crypto.randomUUID(), captureFromNavigation = false) {
  const matchId = detailIdOf(path);
  const test = { kind: "prematch", path, match_id: Number(matchId), added_at: now(),
    experiment_id: experimentId, sport_tab_id: sport.tabId, sport_path: sport.path,
    sport_generation: sport.generation, detail_tab_id: detailTabId, phase: "await_baseline", control_tabs: [] };
  testMatches[matchId] = test;
  prematchMarker(test, "pm_start", { sport_tab_id: sport.tabId, sport_path: sport.path,
    sport_generation: sport.generation, detail_tab_id: detailTabId,
    sport_capture_from_navigation: captureFromNavigation });
  selected[detailTabId] = path;
  blockedTabs.delete(detailTabId);
  persistSelected();
  persistBlocked();
  persistTestMatches();
  return test;
}

function endPrematchTest(test) {
  const sport = sources.get(test.sport_tab_id);
  if (!measureOn() || test.phase !== "sport_only" || !sport || sport.generation !== test.sport_generation) return false;
  test.end_at = now();
  prematchMarker(test, "pm_window_end", { measure_dropped: sport.mdropped }, test.end_at);
  test.phase = "await_final";
  persistTestMatches();
  return true;
}

function decodeBody({ body, base64Encoded }) {
  if (!base64Encoded) return body;
  const bin = atob(body);
  return new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0)));
}

// ------------------------------------------------------------------ odosielanie receiveru
function enqueue(source, type, fields = {}, at = now()) {
  source.queue.push({ seq: ++source.seq, type, at, ...fields });
  if (source.queue.length > MAX_QUEUE) {
    // receiver dlho nebeží: najstaršie zahodiť; receiver uvidí medzeru v seq a označí stav ako stale
    source.dropped += source.queue.length - MAX_QUEUE;
    source.queue.splice(0, source.queue.length - MAX_QUEUE);
  }
  scheduleFlush();
}

// Meranie ide samostatným kanálom a vlastnou frontou; jeho strata nikdy nezmení LIVE stav.
function enqueueMeasure(source, type, fields = {}, at = now()) {
  if (!measureOn()) return;
  source.mqueue.push({ seq: ++source.mseq, type, at, ...fields });
  if (source.mqueue.length > MAX_QUEUE) {
    source.mdropped += source.mqueue.length - MAX_QUEUE;
    source.mqueue.splice(0, source.mqueue.length - MAX_QUEUE);
  }
  scheduleFlush();
}

function dropMeasureQueue(source) {
  source.mdropped += source.mqueue.length;
  source.mqueue = [];
}

function pendingSources() {
  const list = [];
  for (const src of retiring) if (src.queue.length || src.mqueue.length) list.push(src);
  for (const src of sources.values()) if (src.queue.length || src.mqueue.length) list.push(src);
  return list;
}

function scheduleFlush() {
  if (globalSending) return;
  globalSending = true;
  flushLoop();
}

async function flushLoop() {
  try {
    for (;;) {
      const list = pendingSources();
      if (!list.length) break;
      let progressed = false;
      for (const src of list) {
        if (await flushSource(src)) progressed = true;
        else break;                                  // receiver nebeží – počkať, neskúšať ostatné naprázdno
      }
      if (!progressed) { scheduleRetry(); break; }
    }
  } finally {
    globalSending = false;
  }
}

function scheduleRetry() {
  if (globalRetryTimer) return;
  globalRetryTimer = setTimeout(() => { globalRetryTimer = null; scheduleFlush(); }, 2000);
}

async function flushSource(source) {
  // Najprv registrácia zdroja, potom zachytené meranie, až nakoniec jeho odstránenie.
  // Drží sa iba fronta dát, nikdy socket zatvorenej PRE-MATCH karty.
  const closing = source.mode === "prematch" ? source.queue.findIndex((m) => m.type === "detached") : -1;
  const prefix = closing < 0 ? MAX_BATCH : Math.min(closing, MAX_BATCH);
  if (prefix && source.queue.length && !(await flushBatch(source, "queue", "/ingest", prefix))) return false;
  if (source.mqueue.length && !(await flushBatch(source, "mqueue", "/ingest-measure"))) return false;
  if (closing >= 0 && !source.mqueue.length && source.queue[0]?.type === "detached") {
    return flushBatch(source, "queue", "/ingest");
  }
  return true;
}

async function flushBatch(source, key, endpoint, count = MAX_BATCH) {
  const batch = source[key].slice(0, count);
  if (!batch.length) return true;
  const submitted = source.generation;              // dávka patrí tejto generácii; odpoveď sa viaže na ňu
  try {
    const resp = await fetch(settings.receiverUrl + endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ protocol: 2, client: { instance: INSTANCE, version: VERSION },
                             source: { tab_id: source.tabId, generation: submitted,
                                       path: source.path, mode: source.mode },
                             messages: batch }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    const ack = typeof data.ack === "number" ? data.ack : batch[batch.length - 1].seq;
    source[key] = source[key].filter((m) => m.seq > ack);   // potvrdené sa už neposiela (aj po zmene generácie)
    if (endpoint === "/ingest" && source.generation === submitted) {   // stará odpoveď nesmie meniť novú generáciu
      source.lastResponse = { ...data, at: now() };
      receiverError = null;
      considerResync(source, data);
    }
    return true;
  } catch (e) {
    receiverError = String((e && e.message) || e);
    autoTest?.failure(source.tabId, `Receiver neprijal zachytené dáta: ${receiverError}`);
    return false;
  } finally {
    if (retiring.has(source) && !source.queue.length && !source.mqueue.length) retiring.delete(source);
  }
}

function considerResync(source, data) {
  if (source.mode !== "live" || sources.get(source.tabId) !== source) return;
  if (autoTest?.ownsTab(source.tabId)) return;         // vlastné karty testu sa nikdy neobnovujú
  if (!data.need_snapshot) {
    source.needSince = null;
    if (data.status === "CONNECTED") source.resyncAttempts = 0;
    return;
  }
  const t = Date.now();
  source.needSince ??= t;
  if (!settings.autoResync || t - source.needSince < RESYNC_AFTER_MS
      || t - source.lastReload < RESYNC_MIN_GAP_MS || source.resyncAttempts >= RESYNC_MAX_ATTEMPTS) return;
  source.lastReload = t;
  source.resyncAttempts += 1;
  source.needSince = null;
  enqueue(source, "resync_reload", { attempt: source.resyncAttempts });
  chrome.tabs.reload(source.tabId).catch(() => {});   // karta medzitým mohla zmiznúť
}

// ------------------------------------------------------------------ pripojenie ku kartám
async function attach(tabId, url) {
  const path = pathOf(url);
  const mode = modeForPath(path);
  if (!mode || sources.has(tabId) || blockedTabs.has(tabId)) return false;
  if (detailIdOf(path) && detailIdOf(selected[tabId] || "") !== detailIdOf(path) && !measuredDetail(path)) return false;
  const source = { tabId, generation: nextGeneration(tabId), path, mode, requests: new Map(),
                   sockets: new Set(), seq: 0, queue: [], dropped: 0, needSince: null, lastReload: 0,
                   resyncAttempts: 0, counters: { rest: 0, frames: 0, forwarded: 0, filtered: 0 },
                   lastResponse: null, readingBodies: 0,
                   msockets: new Set(), mqueue: [], mseq: 0, mdropped: 0, wsRequests: new Map(),
                   measure: { ns: new Map(), joins: new Map(), events: new Map(),
                              ws: { open: 0, closed: 0, errors: 0, refused: 0 },
                              http: { "403": 0, "429": 0, "4xx": 0, "5xx": 0 },
                              frames: { rx: 0, tx: 0 }, uo: 0, lm: 0, uo_last: null, lm_last: null,
                              test: new Map() } };
  sources.set(tabId, source);
  try {
    try {
      await chrome.debugger.attach({ tabId }, "1.3");
    } catch (e) {
      // po reštarte service workera môže relácia tohto rozšírenia pretrvávať; inak koniec
      if (!/already attached/i.test(String((e && e.message) || e))) throw e;
    }
    await chrome.debugger.sendCommand({ tabId }, "Network.enable",
                                      { maxTotalBufferSize: 100_000_000, maxResourceBufferSize: 20_000_000 });
    lastError = null;
  } catch (e) {
    if (sources.get(tabId) === source) sources.delete(tabId);   // medzitým mohol vzniknúť nový zdroj
    lastError = `pripojenie ku karte: ${(e && e.message) || e}`;
    return false;
  }
  if (sources.get(tabId) !== source) return false;   // zdroj medzitým zatvorený/nahradený – neaktivovať ho
  enqueue(source, "attached", { path: source.path });
  if (measureOn()) enqueueMeasure(source, "measure_start", { version: VERSION });
  return true;
}

// Zatvorenie zdroja platí len pre danú kartu; ostatné bežia ďalej. Detached sa doodosiela starou generáciou.
function closeSource(tabId, reason, detachApi = true) {
  const source = sources.get(tabId);
  if (!source) return;
  sources.delete(tabId);
  delete selected[tabId];
  persistSelected();
  source.requests.clear();
  source.sockets.clear();
  source.reloadCapture = null;   // zatvorený zdroj už provenienciu nezachováva
  retiring.add(source);
  enqueue(source, "detached", { tab_id: tabId, reason });   // zdroj je už v retiring, flush ho vidí
  if (detachApi) chrome.debugger.detach({ tabId }).catch(() => {});
}

function startGeneration(source, path, keepSockets) {
  const mode = modeForPath(path);
  const detailId = detailIdOf(path);
  if (!mode || (detailId !== null && detailId !== detailIdOf(selected[source.tabId] || "") && !measuredDetail(path))) {
    // navigácia na nesledovanú stránku alebo nevybraný detail: zdroj končí, výber sa ruší
    closeSource(source.tabId, detailId !== null ? "detail nie je vybraný" : "stránka sa nesleduje");
    return;
  }
  // stará generácia sa zahadzuje aj s neodoslanou frontou; dobehnuté odpovede už nesmú preniknúť
  source.dropped += source.queue.length;
  source.queue = [];
  dropMeasureQueue(source);
  source.requests.clear();
  source.wsRequests.clear();
  const sockets = keepSockets ? [...source.sockets] : [];   // SPA: fyzické spojenie žije aj po zmene cesty
  source.sockets.clear();
  const measureSockets = keepSockets ? [...source.msockets] : [];
  source.msockets.clear();
  for (const id of sockets) source.sockets.add(id);
  for (const id of measureSockets) source.msockets.add(id);
  source.generation = nextGeneration(source.tabId);
  source.path = path;
  source.mode = mode;
  source.needSince = null;
  source.reloadCapture = null;   // nová generácia/stránka: stará proveniencia zachytenia neplatí
  enqueue(source, "attached", { path });
  if (measureOn()) enqueueMeasure(source, "measure_start", { version: VERSION });
  if (mode === "live") {
    for (const id of sockets) enqueue(source, "ws_open", { socket: id });   // receiver si spojenie znovu zaregistruje
  }
}

function noteTabUrl(tabId, url, fromDocument = false) {
  if (autoTest?.preparing(tabId, url)) return;   // iba vlastná prázdna karta pred zapnutím Network
  if (isTipsport(url)) { notePrematchDetail(tabId, url); noteLiveDetail(tabId, url); }
  if (!isTipsport(url)) {
    closeSource(tabId, "karta opustila Tipsport");
    return;
  }
  const path = pathOf(url);
  const source = sources.get(tabId);
  if (!source) {
    maybeAttach(tabId, url);
    return;
  }
  if (path !== source.path) {
    pausePrematchTests("športová karta zmenila stránku", tabId);
    pauseLiveExperiments("karta LIVE experimentu zmenila stránku", tabId);
    const detailId = detailIdOf(path);
    if (detailId !== null && detailId === detailIdOf(selected[tabId] || "")) {
      selected[tabId] = path;        // ten istý zápas v inom podpohľade: výber sa prenáša
    } else {
      delete selected[tabId];        // iný zápas alebo odchod z detailu: výber sa ruší
    }
    persistSelected();
    startGeneration(source, path, !fromDocument);   // SPA: fyzické WS žijú ďalej; nový dokument nie
  } else if (fromDocument) {
    if (source.reloadCapture && !source.reloadCapture.proven
        && source.reloadCapture.generation === source.generation
        && source.reloadCapture.path === path) {
      source.reloadCapture.proven = true;   // natívna navigácia tejto karty prebehla až po značke zachytenia
    }
    for (const test of Object.values(testMatches)) {
      if (test.kind === "prematch" && test.sport_tab_id === tabId && test.closed_at && !test.end_at) {
        pausePrematchTests("športová karta bola obnovená", tabId);
        break;
      }
      if (test.kind === "live" && test.experiment_id && test.overview_tab_id === tabId
          && test.closed_at && !test.end_at) {
        pauseLiveExperiments("hlavný prehľad LIVE experimentu bol obnovený", tabId);
        break;
      }
    }
    source.requests.clear();         // reload: telo starého dokumentu aj jeho spojenia sú preč
    source.sockets.clear();
  }
}

async function maybeAttach(tabId, url) {
  if (!settings.enabled || sources.has(tabId) || blockedTabs.has(tabId)) return;
  await ready;
  if (!settings.enabled || sources.has(tabId) || blockedTabs.has(tabId)) return;
  await attach(tabId, url);
}

async function ensureAttached() {
  await ready;
  if (!settings.enabled) return;
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ url: CONFIG.origin + "/*" });
  } catch { return; }
  for (const tab of tabs) {
    if (tab.id === undefined || !tab.url) continue;
    if (sources.has(tab.id)) noteTabUrl(tab.id, tab.url);
    else await maybeAttach(tab.id, tab.url);
  }
}

chrome.debugger.onDetach.addListener((debuggee, reason) => {
  const source = sources.get(debuggee.tabId);
  if (!source) return;                                   // vlastné odpojenie alebo neznáma karta
  closeSource(debuggee.tabId, `ladenie ukončené (${reason})`, false);
  if (reason === "canceled_by_user") {
    blockedTabs.add(debuggee.tabId);                     // používateľ zrušil lištu – znova len cez Sledovať
    persistBlocked();                                    // a prežije aj reštart service workera
  } else {
    setTimeout(ensureAttached, 1000);
  }
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  const url = info.url || tab.url;
  if (url) noteTabUrl(tabId, url);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  for (const test of Object.values(testMatches)) {
    if (test.kind === "live") {
      if (!test.experiment_id) continue;
      if (test.overview_tab_id === tabId) {
        pauseLiveExperiments("hlavný prehľad LIVE experimentu bol zatvorený", tabId);
      }
      if (test.detail_tab_id === tabId && !test.closed_at && test.phase !== "paused") {
        test.closed_at = now();
        const detailSource = sources.get(tabId);
        liveMarker(test, "live_detail_closed", { detail_tab_id: tabId,
          ...(detailSource ? { measure_dropped: detailSource.mdropped } : {}) }, test.closed_at);
        test.phase = test.snapshot_at ? "overview_only" : "invalid";
      }
      continue;
    }
    if (test.sport_tab_id === tabId) pausePrematchTests("športová karta bola zatvorená", tabId);
    if (test.detail_tab_id === tabId && !test.closed_at && test.phase !== "paused") {
      test.closed_at = now();
      prematchMarker(test, "pm_detail_closed", { detail_tab_id: tabId }, test.closed_at);
      test.phase = test.snapshot_at ? "sport_only" : "invalid";
    }
  }
  persistTestMatches();
  closeSource(tabId, "karta zatvorená", false);
  if (blockedTabs.delete(tabId)) persistBlocked();
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  const wasMeasure = settings.measure;
  if ("measure" in changes && changes.measure.newValue !== true) autoTest?.measurementDisabled();
  if (("measure" in changes && changes.measure.newValue !== true)
      || ("enabled" in changes && changes.enabled.newValue !== true)) {
    pausePrematchTests("meranie alebo sledovanie bolo vypnuté");
    pauseLiveExperiments("meranie alebo sledovanie bolo vypnuté");
  }
  for (const [k, { newValue }] of Object.entries(changes)) if (k in settings) settings[k] = newValue;
  if ("measure" in changes && settings.measure !== wasMeasure) {
    for (const src of sources.values()) {
      if (settings.measure) {
        for (const id of src.sockets) src.msockets.add(id);   // aj existujúce PRE-MATCH sockety; bez zmeny odberov
        enqueueMeasure(src, "measure_start", { version: VERSION });
      } else {
        src.mqueue.push({ seq: ++src.mseq, type: "measure_stop", at: now(), version: VERSION });
        if (src.mode === "prematch" && detailIdOf(src.path) && !selected[src.tabId]) {
          closeSource(src.tabId, "ukončené meranie detailu");
        }
        scheduleFlush();
      }
    }
  }
  if ("enabled" in changes) {
    if (settings.enabled) ensureAttached();
    else for (const tabId of [...sources.keys()]) closeSource(tabId, "vypnuté v rozšírení");
  }
});

chrome.alarms.create("tipsport-check", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "tipsport-check") { ensureAttached(); scheduleFlush(); }
});
chrome.runtime.onStartup.addListener(ensureAttached);
chrome.runtime.onInstalled.addListener(ensureAttached);

// ------------------------------------------------------------------ CDP Network udalosti
chrome.debugger.onEvent.addListener((debuggee, method, params) => {
  const source = sources.get(debuggee.tabId);
  if (!source) return;
  try {
    if (method === "Network.requestWillBeSent") onRequest(source, params);
    else if (method === "Network.responseReceived") onResponse(source, params);
    else if (method === "Network.loadingFinished") onLoaded(source, params);
    else if (method === "Network.loadingFailed") onFailed(source, params);
    else if (method === "Network.webSocketCreated") onSocket(source, params);
    else if (method === "Network.webSocketHandshakeResponseReceived") onWsHandshakeResponse(source, params);
    else if (method === "Network.webSocketClosed") onSocketClosed(source, params);
    else if (method === "Network.webSocketFrameReceived") onFrame(source, params);
    else if (method === "Network.webSocketFrameSent") onFrameSent(source, params);
    else if (method === "Network.webSocketFrameError") onFrameError(source, params);
  } catch (e) {
    lastError = `${method}: ${(e && e.message) || e}`;
  }
});

// requestWillBeSent: len URL a čas pozorovania; postData ani hlavičky sa nikdy nečítajú.
function onRequest(source, { requestId, request, redirectResponse }) {
  const url = request && request.url;
  if (!source.requests.has(requestId) && measureOn() && typeof url === "string") {
    measureRequest(source, requestId, url);
  }
  const endpoint = endpointFor(url, source.mode);
  const entry = source.requests.get(requestId);
  if (redirectResponse !== undefined) {
    // pokračovanie presmerovania zdieľa requestId; bez pôvodného záznamu tej istej generácie sa neukladá
    if (!entry || entry.gen !== source.generation || !endpoint) {
      source.requests.delete(requestId);
      source.counters.filtered += 1;
      return;
    }
  }
  if (!endpoint) return;
  if (endpoint === "detail" && !detailMatches(source, url)) {
    source.requests.delete(requestId);
    source.counters.filtered += 1;
    return;
  }
  if (entry && entry.gen === source.generation) {
    entry.endpoint = endpoint;                       // pokračovanie: gen aj startedAt zostávajú pôvodné
    try { entry.requestPath = new URL(url).pathname; } catch { source.requests.delete(requestId); return; }
    return;
  }
  storeRequest(source, requestId, url, endpoint);
}

function storeRequest(source, requestId, url, endpoint) {
  let pathname = null;
  try { pathname = new URL(url).pathname; } catch { return; }
  source.requests.set(requestId, { gen: source.generation, endpoint, requestPath: pathname, startedAt: now() });
}

// Meranie: sleduj iba adresy socket.io (pre odmietnuté pripojenie) a LM detail vybraného zápasu.
function measureRequest(source, requestId, url) {
  if (url.startsWith(CONFIG.wsPrefix)) {
    source.wsRequests.set(requestId, url);
    return;
  }
  let parsed;
  try { parsed = new URL(url); } catch { return; }
  if (parsed.origin !== CONFIG.origin) return;
  const lm = LM_PATCH_REQUEST.exec(parsed.pathname);
  if (lm && source.mode === "live" && testMatches[lm[1]] && !prematchTest(lm[1])) {
    source.requests.set(requestId, { gen: source.generation, endpoint: "lm",
                                     requestPath: parsed.pathname, startedAt: now(),
                                     matchId: Number(lm[1]) });
  }
}

// HTTP chyby: počítajú sa všetky Tipsport /rest/ odpovede ≥ 400; detail (cesta) len pre nesledované.
function measureHttpStatus(source, response, countOnly = false) {
  if (!measureOn() || !response || typeof response.status !== "number" || response.status < 400) return;
  let parsed;
  try { parsed = new URL(response.url); } catch { return; }
  if (parsed.origin !== CONFIG.origin || !parsed.pathname.startsWith("/rest/")) return;
  const status = response.status;
  const bucket = status === 403 ? "403" : status === 429 ? "429" : status < 500 ? "4xx" : "5xx";
  source.measure.http[bucket] += 1;
  if (!countOnly) enqueueMeasure(source, "rest_status", { request_path: parsed.pathname, status });
  if (status === 401 || status === 403 || status === 429) {
    pausePrematchTests(`prístup obmedzený: HTTP ${status}`, source.tabId);
    pauseLiveExperiments(`prístup obmedzený: HTTP ${status}`, source.tabId);
  }
}

function onResponse(source, { requestId, type, response }) {
  if (response && isTipsport(response.url)) {
    autoTest?.http(source.tabId, response, type === "Document" || source.requests.has(requestId));
  }
  if (type === "Document") {
    if (response && isTipsport(response.url)) {
      noteTabUrl(source.tabId, response.url, true);
      const current = sources.get(source.tabId);
      if (current) enqueue(current, "page_load", { path: current.path, status: response.status });
    }
    return;
  }
  const entry = source.requests.get(requestId);
  if (!entry) {
    // odpoveď bez pozorovanej požiadavky (začala pred pripojením debuggera alebo ju zrušila navigácia):
    // nepriraďovať jej aktuálnu generáciu ani čas – radšej ju zahodiť, ako preznačiť pôvod; meranie
    // z nej berie len HTTP chybu konkrétneho endpointu bez tela.
    measureHttpStatus(source, response);
    source.counters.filtered += 1;
    return;
  }
  if (entry.gen !== source.generation) {                 // odpoveď starej generácie
    source.requests.delete(requestId);
    return;
  }
  if (entry.endpoint === "lm") {                          // meraný LM detail vybraného zápasu
    if (!response || response.status !== 200) {
      if (!captureLiveDetail(source, entry, response ? response.status : null, null,
                             response ? null : "bez odpovede")) {
        enqueueMeasure(source, "rest_measure", { endpoint: "lm", match_id: entry.matchId,
          request_path: entry.requestPath, started_at: entry.startedAt,
          status: response ? response.status : null, error: response ? null : "bez odpovede" });
      }
      source.requests.delete(requestId);
      return;
    }
    return;                                              // 200: telo sa číta v onLoaded
  }
  if (!response) {
    capturePrematchDetail(source, entry, null, null, "bez odpovede");
    source.requests.delete(requestId);
    enqueue(source, "rest", { endpoint: entry.endpoint, request_path: entry.requestPath,
                              started_at: entry.startedAt, status: null, error: "bez odpovede" });
    return;
  }
  if (!sameTarget(entry, response.url)) {                // presmerovanie na iný cieľ – telo sa nečíta
    source.requests.delete(requestId);
    source.counters.filtered += 1;
    return;
  }
  if (response.status >= 300 && response.status < 400) { // presmerovanie – telo patrí ďalšiemu requestId
    source.requests.delete(requestId);
    return;
  }
  if (response.status !== 200) {
    capturePrematchDetail(source, entry, response.status);
    measureHttpStatus(source, response, true);           // sledovaný endpoint hlási chybu aj v LIVE kanáli
    source.requests.delete(requestId);
    enqueue(source, "rest", { endpoint: entry.endpoint, request_path: entry.requestPath,
                              started_at: entry.startedAt, status: response.status });
    return;
  }
  // 200: záznam zostáva v mape, telo sa číta v onLoaded
}

async function onLoaded(source, { requestId }) {
  const entry = source.requests.get(requestId);
  if (!entry) return;
  source.requests.delete(requestId);
  if (entry.gen !== source.generation || sources.get(source.tabId) !== source) return;
  const at = now();
  const tabId = source.tabId;
  source.readingBodies += 1;
  try {
    const result = await chrome.debugger.sendCommand({ tabId }, "Network.getResponseBody", { requestId });
    const current = sources.get(tabId);
    if (!current || current.generation !== entry.gen) return;   // medzitým navigácia/odpojenie – zahodiť
    const body = JSON.parse(decodeBody(result));
    if (entry.endpoint === "lm") {
      current.measure.lm += 1;
      current.measure.lm_last = at;
      const test = testEntryFor(current, String(entry.matchId));
      test.lm += 1;
      test.lm_last = at;
      if (!captureLiveDetail(current, entry, 200, body, null, at)) {
        enqueueMeasure(current, "rest_measure", { endpoint: "lm", match_id: entry.matchId,
          request_path: entry.requestPath, started_at: entry.startedAt, status: 200, body });
      }
      return;
    }
    autoTest?.rest(current, entry, body);
    capturePrematchDetail(current, entry, 200, body, null, at);
    current.counters.rest += 1;
    enqueue(current, "rest", { endpoint: entry.endpoint, request_path: entry.requestPath,
                               started_at: entry.startedAt, status: 200, body }, at);
  } catch (e) {
    const current = sources.get(tabId);
    if (!current || current.generation !== entry.gen) return;
    if (entry.endpoint === "lm") {
      if (!captureLiveDetail(current, entry, 200, null,
                             `telo odpovede nedostupné: ${(e && e.message) || e}`)) {
        enqueueMeasure(current, "rest_measure", { endpoint: "lm", match_id: entry.matchId,
          request_path: entry.requestPath, started_at: entry.startedAt, status: 200,
          error: `telo odpovede nedostupné: ${(e && e.message) || e}` });
      }
      return;
    }
    capturePrematchDetail(current, entry, 200, null, "telo odpovede nedostupné");
    enqueue(current, "rest", { endpoint: entry.endpoint, request_path: entry.requestPath,
                               started_at: entry.startedAt, status: 200,
                               error: `telo odpovede nedostupné: ${(e && e.message) || e}` });
  } finally {
    source.readingBodies -= 1;
  }
}

function onFailed(source, { requestId, errorText, canceled }) {
  const entry = source.requests.get(requestId);
  if (!entry) {
    const url = source.wsRequests.get(requestId);
    if (url !== undefined) {
      source.wsRequests.delete(requestId);
      if (measureOn()) {                                     // mapa obsahuje len pokusy natívneho Socket.IO
        source.measure.ws.refused += 1;
        enqueueMeasure(source, "ws_refused", { request_path: "/socket.io/", error: canceled ? "zrušené" : errorText });
        pausePrematchTests("odmietnuté pripojenie WebSocketu", source.tabId);
        pauseLiveExperiments("odmietnuté pripojenie WebSocketu", source.tabId);
        autoTest?.failure(source.tabId, "Natívne WebSocket spojenie bolo odmietnuté.");
      }
    }
    return;
  }
  source.requests.delete(requestId);
  if (entry.gen !== source.generation) return;
  if (entry.endpoint === "lm") {
    if (!captureLiveDetail(source, entry, null, null, canceled ? "zrušené" : errorText)) {
      enqueueMeasure(source, "rest_measure", { endpoint: "lm", match_id: entry.matchId,
        request_path: entry.requestPath, started_at: entry.startedAt, status: null,
        error: canceled ? "zrušené" : errorText });
    }
    return;
  }
  capturePrematchDetail(source, entry, null, null, canceled ? "zrušené" : errorText);
  enqueue(source, "rest", { endpoint: entry.endpoint, request_path: entry.requestPath,
                            started_at: entry.startedAt, status: null,
                            error: canceled ? "zrušené" : errorText });
}


// Odmietnutý upgrade má odpoveď ≥ 400; pri 101 sa záznam čistí (spojenie preberá onSocket).
function onWsHandshakeResponse(source, { requestId, response }) {
  if (!measureOn() || !response || typeof response.status !== "number") return;
  const url = source.wsRequests.get(requestId);
  if (url === undefined) return;
  source.wsRequests.delete(requestId);
  if (response.status >= 400) {
    source.measure.ws.refused += 1;
    enqueueMeasure(source, "ws_refused", { request_path: "/socket.io/", error: `HTTP ${response.status}` });
    pausePrematchTests(`odmietnuté pripojenie WebSocketu: HTTP ${response.status}`, source.tabId);
    pauseLiveExperiments(`odmietnuté pripojenie WebSocketu: HTTP ${response.status}`, source.tabId);
    autoTest?.failure(source.tabId, `Natívne WebSocket spojenie bolo odmietnuté (HTTP ${response.status}).`);
  }
}

// WebSockety sa merajú vždy (mená/počty) a v LIVE režime aj prenášajú rámce; telá sa nemerajú.
function onSocket(source, { requestId, url }) {
  if (!url.startsWith(CONFIG.wsPrefix)) return;
  source.sockets.add(requestId);                  // fyzické ID eviduj aj pri vypnutom meraní
  if (measureOn()) {
    source.wsRequests.set(requestId, "/socket.io/");  // Created je pokus, nie potvrdenie upgradu
    source.msockets.add(requestId);
    source.measure.ws.open += 1;
    if (source.mode === "prematch") enqueueMeasure(source, "pm_socket", { socket: requestId, state: "open" });
    else enqueueMeasure(source, "live_socket", { socket: requestId, state: "open" });
  }
  if (source.mode !== "live") return;
  enqueue(source, "ws_open", { socket: requestId });
}

function onSocketClosed(source, { requestId }) {
  const wasOpen = source.sockets.delete(requestId);
  if (wasOpen && source.mode === "live") enqueue(source, "ws_closed", { socket: requestId });
  if (source.msockets.delete(requestId) && measureOn()) {
    source.measure.ws.closed += 1;
    if (source.mode === "prematch") enqueueMeasure(source, "pm_socket", { socket: requestId, state: "closed" });
    else enqueueMeasure(source, "live_socket", { socket: requestId, state: "closed" });
    if (Object.values(testMatches).some((test) => test.kind === "prematch" && test.sport_tab_id === source.tabId)) {
      pausePrematchTests("WebSocket športovej karty bol zatvorený", source.tabId);
    }
    if (Object.values(testMatches).some((test) => test.kind === "live" && test.experiment_id
        && test.overview_tab_id === source.tabId)) {
      pauseLiveExperiments("WebSocket vlastného hlavného prehľadu LIVE experimentu bol zatvorený", source.tabId);
    }
  }
}

function onFrameError(source, { requestId, errorMessage }) {
  const refused = typeof errorMessage === "string" && /WebSocket handshake|Unexpected response code/i.test(errorMessage);
  if (refused && measureOn() && source.wsRequests.has(requestId)) {
    source.wsRequests.delete(requestId);
    source.measure.ws.refused += 1;
    const code = /response code:\s*(\d{3})/i.exec(errorMessage);
    enqueueMeasure(source, "ws_refused", { request_path: "/socket.io/",
      error: code ? `HTTP ${code[1]}` : "odmietnutý WebSocket handshake" });
    pausePrematchTests("odmietnuté pripojenie WebSocketu", source.tabId);
    pauseLiveExperiments("odmietnuté pripojenie WebSocketu", source.tabId);
    autoTest?.failure(source.tabId, "Natívne WebSocket spojenie bolo odmietnuté.");
  }
  if (measureOn() && source.msockets.has(requestId)) {
    source.measure.ws.errors += 1;
    if (source.mode === "prematch") enqueueMeasure(source, "pm_socket", { socket: requestId, state: "error" });
    else enqueueMeasure(source, "live_socket", { socket: requestId, state: "error" });
    if (Object.values(testMatches).some((test) => test.kind === "prematch" && test.sport_tab_id === source.tabId)) {
      pausePrematchTests("chyba WebSocketu športovej karty", source.tabId);
    }
  }
  if (source.mode !== "live" || !source.sockets.has(requestId)) return;
  enqueue(source, "ws_error", { socket: requestId, error: errorMessage });
}

function onFrameSent(source, { requestId, response }) {
  const measureSocket = measureOn() && source.msockets.has(requestId);
  const liveSocket = source.mode === "live" && source.sockets.has(requestId);
  if (!liveSocket && !measureSocket) return;
  if (response.opcode !== 1) return;
  if (measureSocket) measureOutgoing(source, requestId, response.payloadData);
  if (!liveSocket) return;
  // Len odhlásenie live namespace; žiadne odchádzajúce aplikačné dáta ani telo rámca.
  const m = /^41\/([^,]+),/.exec(response.payloadData);
  if (m && LIVE_NAMESPACE.test(m[1])) {
    enqueue(source, "ws_ns_closed", { socket: requestId, namespace: m[1], direction: "sent" });
  }
}

// Meranie odchádzajúcich rámcov: len názvy namespace a udalostí; pri JOIN_ROOM iba meno miestnosti.
function measureOutgoing(source, socket, frame) {
  const namespace = namespaceOfFrame(frame);
  const event = eventOfFrame(frame);
  if (namespace) bumpNamespace(source, namespace, "tx", event);
  if (frame.startsWith("40/") || frame.startsWith("41/")) {
    enqueueMeasure(source, "ns_seen", { namespace: namespace || "/", direction: "sent",
                                        kind: frame.startsWith("40/") ? "connect" : "disconnect", socket });
    return;
  }
  if ((event === "JOIN_ROOM" || event === "LEAVE_ROOM") && matchIdOfNamespace(namespace)) {
    let room = null;
    try {
      const payload = JSON.parse(frame.slice(frame.indexOf("[")));
      if (Array.isArray(payload) && payload[1] && typeof payload[1] === "object"
          && typeof payload[1].room === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(payload[1].room)) {
        room = payload[1].room;
      }
    } catch { room = null; }
    let entry = source.measure.joins.get(namespace);
    if (!entry) { entry = { event, room, count: 0, last: now() }; source.measure.joins.set(namespace, entry); }
    entry.event = event;
    if (room !== null) entry.room = room;
    entry.count += 1;
    entry.last = now();
    enqueueMeasure(source, "ns_join", { namespace, event, room, socket });
  }
}

function onFrame(source, { requestId, response }) {
  if (response.opcode !== 1) return;
  const measureSocket = measureOn() && source.msockets.has(requestId);
  const liveSocket = source.mode === "live" && source.sockets.has(requestId);
  if (!liveSocket) {
    if (measureSocket) measureIncoming(source, requestId, response.payloadData);
    return;
  }
  const frame = response.payloadData;
  const socket = requestId;
  source.counters.frames += 1;
  if (measureSocket) measureIncoming(source, requestId, frame);
  if (frame === "2") {                                     // Engine.IO ping servera
    enqueue(source, "ws_ping", { socket });
  } else if (frame.startsWith("0{")) {                      // Engine.IO handshake – sid sa neposiela
    try {
      const h = JSON.parse(frame.slice(1));
      enqueue(source, "ws_handshake", { socket, ping_interval: h.pingInterval, ping_timeout: h.pingTimeout });
    } catch { source.counters.filtered += 1; }
  } else if (/^4[014]\//.test(frame)) {                     // Socket.IO connect / disconnect / connect_error
    const namespace = frame.slice(3).split(/[,[{]/, 1)[0];
    if (LIVE_NAMESPACE.test(namespace)) {
      enqueue(source, frame[1] === "0" ? "ws_ns" : "ws_ns_closed", { socket, namespace, error: frame[1] === "4" });
    }
  } else if (/^4[56]/.test(frame)) {                        // nepodporované Socket.IO binary event/ack
    const header = /^4[56]\d*-(?:\/([^,]*),)?/.exec(frame);
    const event = /^4[56]\d*-(?:\/[^,]*,)?\d*\["([^"\\]+)"/.exec(frame);
    if ((header && LIVE_NAMESPACE.test(header[1] || "")) || (event && FORWARD_EVENTS.has(event[1]))) {
      enqueue(source, "frame_error", { socket, error: "binárna live Socket.IO udalosť nie je podporovaná" });
    } else {
      source.counters.filtered += 1;
    }
  } else {
    const m = EVENT_FRAME.exec(frame);
    if (m && FORWARD_EVENTS.has(m[2])) {
      source.counters.forwarded += 1;
      enqueue(source, "ws_event", { socket, frame });
    } else {
      source.counters.filtered += 1;                         // iné udalosti sa zahodia bez obsahu
    }
  }
}

// Meranie prichádzajúcich rámcov: len mená namespaces a udalostí; tela len pre testovacie zápasy.
function measureIncoming(source, socket, frame) {
  source.wsRequests.delete(socket);            // prvý rámec znamená úspešný upgrade – záznam už netreba
  if (source.mode === "prematch") {
    if (frame === "2") enqueueMeasure(source, "pm_socket", { socket, state: "ping" });
    else if (frame.startsWith("0{")) {
      try {
        const handshake = JSON.parse(frame.slice(1));
        if (Number.isFinite(handshake.pingInterval) && handshake.pingInterval > 0
            && Number.isFinite(handshake.pingTimeout) && handshake.pingTimeout > 0) {
          enqueueMeasure(source, "pm_socket", { socket, state: "handshake",
            ping_interval: handshake.pingInterval, ping_timeout: handshake.pingTimeout });
        }
      } catch { /* Neúplný rám nie je dôkaz platného Engine.IO handshake. */ }
    }
  } else if (frame === "2") {
    enqueueMeasure(source, "live_socket", { socket, state: "ping" });
  } else if (frame.startsWith("0{")) {
    try {
      const handshake = JSON.parse(frame.slice(1));
      if (Number.isFinite(handshake.pingInterval) && handshake.pingInterval > 0
          && Number.isFinite(handshake.pingTimeout) && handshake.pingTimeout > 0) {
        enqueueMeasure(source, "live_socket", { socket, state: "handshake",
          ping_interval: handshake.pingInterval, ping_timeout: handshake.pingTimeout });
      }
    } catch { /* Neúplný rám nie je dôkaz platného Engine.IO handshake. */ }
  }
  const namespace = namespaceOfFrame(frame);
  const event = eventOfFrame(frame);
  if (namespace) bumpNamespace(source, namespace, "rx", event);
  if (frame.startsWith("40/") || frame.startsWith("41/") || frame.startsWith("44/")) {
    enqueueMeasure(source, "ns_seen", { namespace, direction: "received",
                                        kind: frame.startsWith("40/") ? "connect" : "disconnect", socket });
  }
  if (!event || !namespace) return;
  const matchId = matchIdOfNamespace(namespace);
  const prematch = prematchTest(matchId);
  if (prematch) {
    if (prematch.phase !== "paused" && event === "UO" && /^MID\d+[A-Za-z]*$/.test(namespace)) {
      enqueueMeasure(source, "pm_uo", { experiment_id: prematch.experiment_id, match_id: Number(matchId),
        namespace, socket, frame });
      source.measure.uo += 1;
      source.measure.uo_last = now();
    }
    return;
  }
  const live = liveTest(matchId);
  if (live) {
    if (live.phase !== "paused" && event === "UO" && /^MID[0-9]+[A-Za-z]*$/.test(namespace)) {
      enqueueMeasure(source, "live_uo", { experiment_id: live.experiment_id, match_id: Number(matchId),
        namespace, socket, frame });
      source.measure.uo += 1;
      source.measure.uo_last = now();
    }
    // Telo LMJPID LM rámca sa zachytáva aj keď existuje LIVE test (dnes tu vetva končila);
    // obsahy ostávajú obmedzené na vybraný zápas a udalosti UO/LM.
    if (live.phase !== "paused" && event === "LM" && /^LMJPID[0-9]+[A-Za-z]*$/.test(namespace)) {
      enqueueMeasure(source, "ws_test", { namespace, match_id: Number(matchId), event, socket, frame });
    }
    return;
  }
  if (matchId && testMatches[matchId] && (event === "UO" || event === "LM")) {
    enqueueMeasure(source, "ws_test", { namespace, match_id: Number(matchId), event, socket, frame });
    if (event === "UO") {
      const entry = testEntryFor(source, matchId);
      entry.uo += 1;
      entry.uo_last = now();
      source.measure.uo += 1;
      source.measure.uo_last = now();
    }
  }
}

// ------------------------------------------------------------------ srdcový tep a popup
setInterval(() => {
  for (const src of sources.values()) {
    if (receiverError && src.queue.length >= MAX_QUEUE) continue;   // receiver nebeží – nezahlcovať frontu
    const heartbeat = { attached: true, tab_id: src.tabId, path: src.path, mode: src.mode,
                        socket_open: src.sockets.size + src.msockets.size > 0, queue: src.queue.length,
                        dropped: src.dropped };
    if (measureOn()) heartbeat.measure = measureSnapshot(src);
    enqueue(src, "heartbeat", heartbeat);
  }
}, HEARTBEAT_MS);

function describeSources() {
  return [...sources.values()].map((s) => ({ tabId: s.tabId, generation: s.generation, path: s.path,
    mode: s.mode, queue: s.queue.length, dropped: s.dropped, sockets: s.sockets.size,
    resyncAttempts: s.resyncAttempts, selected: selected[s.tabId] || null, lastResponse: s.lastResponse,
    mqueue: s.mqueue.length, mdropped: s.mdropped,
    measure: { namespaces: s.measure.ns.size, joins: s.measure.joins.size, uo: s.measure.uo, lm: s.measure.lm } }));
}

function totalCounters() {
  const total = { rest: 0, frames: 0, forwarded: 0, filtered: 0 };
  const add = (s) => { for (const k of Object.keys(total)) total[k] += s.counters[k]; };
  sources.forEach(add);
  retiring.forEach(add);
  return total;
}

async function resolveActiveTipsportTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    return tab && tab.id !== undefined && isTipsport(tab.url) ? tab : null;
  } catch { return null; }
}

// Podpora receivera pre nové meranie sa overuje ešte pred založením LMJPID experimentu.
async function receiverFeatures() {
  try {
    const resp = await fetch(settings.receiverUrl.replace(/\/$/, "") + "/status",
                             { signal: AbortSignal.timeout(5000) });
    if (!resp.ok) return null;
    const data = await resp.json();
    return data && typeof data === "object" ? (data.features || {}) : null;
  } catch { return null; }
}

async function activeInfo() {
  const tab = await resolveActiveTipsportTab();
  if (!tab) return null;
  const path = pathOf(tab.url);
  const mode = modeForPath(path);
  const detailId = detailIdOf(path);
  const liveDetailId = liveDetailIdOf(path);
  const kind = !mode ? "other" : mode === "live" ? (liveDetailId ? "live-detail" : "live")
    : (detailId ? "detail" : "list");
  return { id: tab.id, path, kind, mode, watched: sources.has(tab.id), selected: selected[tab.id] || null,
           testMatch: testMatches[detailId || liveDetailId] ? (detailId || liveDetailId) : null };
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (!msg || typeof msg.type !== "string") return false;
  if (msg.type === "auto_test_start" || msg.type === "auto_test_cancel") {
    (async () => {
      const run = msg.type === "auto_test_start" ? await autoTest.start(msg.url) : await autoTest.cancel();
      reply({ ok: true, run });
    })().catch((error) => reply({ ok: false, error: String(error.message || error) }));
    return true;
  }
  if (msg.type === "state") {
    (async () => {
      await ready;
      await autoTest.ready;
      const measureQueue = [...sources.values()].reduce((sum, s) => sum + s.mqueue.length, 0);
      const measureDropped = [...sources.values()].reduce((sum, s) => sum + s.mdropped, 0);
      reply({ version: VERSION, instance: INSTANCE, settings, sources: describeSources(),
              retiring: retiring.size, active: await activeInfo(), receiverError, lastError,
              counters: totalCounters(), testMatches, sportSource, liveOverviewSource,
              measureQueue, measureDropped, autoTest: autoTest.snapshot() });
    })();
    return true;
  }
  if (msg.type === "measure_bind_sport") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      const source = tab && sources.get(tab.id);
      if (!measureOn() || !source) {
        return reply({ ok: false, error: "zapni meranie a vyber sledovanú kartu (PRE-MATCH šport alebo LIVE prehľad)" });
      }
      if (source.mode === "prematch") {
        if (detailIdOf(source.path)) {
          return reply({ ok: false, error: "na PRE-MATCH karte zvoľ zoznam/športovú kartu, nie detail" });
        }
        sportSource = { tab_id: source.tabId, path: source.path, generation: source.generation };
        await chrome.storage.session.set({ sportSource });
        return reply({ ok: true, kind: "prematch", sportSource });
      }
      if (liveDetailIdOf(source.path)) {
        return reply({ ok: false, error: "na LIVE karte zvoľ hlavný prehľad, nie detail zápasu" });
      }
      liveOverviewSource = { tab_id: source.tabId, path: source.path, generation: source.generation };
      await chrome.storage.session.set({ liveOverviewSource });
      reply({ ok: true, kind: "live", liveOverviewSource });
    })();
    return true;
  }
  if (msg.type === "measure_end_interval") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      let ended = 0;
      if (tab && measureOn()) for (const test of Object.values(testMatches)) {
        if (test.kind === "prematch" && test.sport_tab_id === tab.id && test.phase === "sport_only") {
          if (endPrematchTest(test)) ended += 1;
        } else if (test.kind === "live" && test.mechanism === "lmjpid"
                   && test.overview_tab_id === tab.id && test.phase === "overview_only") {
          if (endLiveTest(test)) ended += 1;
        }
      }
      persistTestMatches();
      reply({ ok: ended > 0, ended, error: ended ? null : "na tejto karte nie je otvorený testovací interval" });
    })();
    return true;
  }
  if (msg.type === "measure_add_test") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      if (!tab) return reply({ ok: false, error: "aktívna karta nie je Tipsport" });
      const path = pathOf(tab.url);
      const matchId = detailIdOf(path) || liveDetailIdOf(path);
      if (!measureOn() || !matchId) return reply({ ok: false, error: "zapni meranie a otvor detail /kurzy/zapas/… alebo /live/zapas/…" });
      const automatic = autoTest.snapshot();
      if (testMatches[matchId]?.experiment_id
          && testMatches[matchId].experiment_id === automatic.experiment_id) {
        return reply({ ok: false, error: "tento zápas práve meria vlastný automatický test" });
      }
      if (!(matchId in testMatches) && Object.keys(testMatches).length >= MEASURE_MAX_TEST_MATCHES) {
        return reply({ ok: false, error: `naraz sa meria najviac ${MEASURE_MAX_TEST_MATCHES} testovacích zápasov` });
      }
      if (detailIdOf(path)) {
        const sport = sportSource && sources.get(sportSource.tab_id);
        if (!sport || sport.mode !== "prematch" || detailIdOf(sport.path)) {
          return reply({ ok: false, error: "najprv na športovej karte klikni „Zvoliť kartu pre test (šport / LIVE prehľad)“" });
        }
        const capture = sport.reloadCapture?.proven === true
          && sport.reloadCapture.generation === sport.generation
          && sport.reloadCapture.path === sport.path;
        registerPrematchTest(sport, tab.id, path, crypto.randomUUID(), capture);
        if (!sources.has(tab.id) && !(await attach(tab.id, tab.url))) {
          pausePrematchTests("detail sa nepodarilo pripojiť", tab.id);
          return reply({ ok: false, error: lastError || "detail sa nepodarilo pripojiť" });
        }
      } else {
        if (liveOverviewSource) {
          const overview = sources.get(liveOverviewSource.tab_id);
          if (!overview || overview.mode !== "live" || liveDetailIdOf(overview.path)
              || overview.generation !== liveOverviewSource.generation
              || overview.path !== liveOverviewSource.path || overview.tabId === tab.id) {
            return reply({ ok: false, error: "viazaný LIVE prehľad sa medzitým zmenil alebo zmizol; "
              + "zvoľ ho znova cez „Zvoliť kartu pre test“" });
          }
          const features = await receiverFeatures();
          if (!features) {
            return reply({ ok: false, error: "Receiver neodpovedá; LMJPID meranie potrebuje bežiaci receiver." });
          }
          if (features.live_lmjpid_evidence_version !== 1) {
            return reply({ ok: false, error: "Receiver je zastaraný (chýba LMJPID meranie). Aktualizuj ho a reštartuj." });
          }
          blockedTabs.delete(tab.id);   // explicitné pridanie testu je opt-in aj pre túto kartu
          persistBlocked();
          if (!sources.has(tab.id) && !(await attach(tab.id, tab.url))) {
            return reply({ ok: false, error: lastError || "detail sa nepodarilo pripojiť" });
          }
          const detail = sources.get(tab.id);
          if (!detail) return reply({ ok: false, error: "detail sa nepodarilo pripojiť" });
          const capture = overview.reloadCapture?.proven === true
            && overview.reloadCapture.generation === overview.generation
            && overview.reloadCapture.path === overview.path;
          const experiment_id = crypto.randomUUID();
          registerLiveTest(overview, tab.id, path, experiment_id, capture, "lmjpid");
          return reply({ ok: true, matchId, mechanism: "lmjpid", experiment_id });
        }
        testMatches[matchId] = { kind: "live", path, added_at: now() };
      }
      persistTestMatches();
      reply({ ok: true, matchId });
    })();
    return true;
  }
  if (msg.type === "measure_experiment_report") {
    (async () => {
      const experimentId = typeof msg.experiment_id === "string" ? msg.experiment_id : null;
      const test = experimentId ? Object.values(testMatches).find((item) => item.experiment_id === experimentId
        && (item.kind === "prematch" || (item.kind === "live" && item.mechanism === "lmjpid"))) : null;
      if (!test) return reply({ ok: false, error: "Experiment sa nenašiel medzi testovacími zápasmi." });
      if (!["complete", "paused", "invalid"].includes(test.phase)) {
        return reply({ ok: false, error: "Report sa ukladá až po ukončení intervalu a kontrolnej snímke "
          + "(alebo pri diagnostickom prerušení)." });
      }
      try {
        const resp = await fetch(settings.receiverUrl.replace(/\/$/, "")
          + `/${test.kind}/experiments/${encodeURIComponent(test.experiment_id)}/save`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ client: { instance: INSTANCE } }), signal: AbortSignal.timeout(15000),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) return reply({ ok: false, error: data.error || `HTTP ${resp.status}` });
        const url = new URL(data.report_url, settings.receiverUrl);
        if (url.origin !== new URL(settings.receiverUrl).origin) {
          return reply({ ok: false, error: "Neplatná adresa lokálneho reportu." });
        }
        reply({ ok: true, report_url: url.href, files: data.files });
      } catch (error) {
        reply({ ok: false, error: String((error && error.message) || error) });
      }
    })();
    return true;
  }
  if (msg.type === "measure_clear_tests") {
    pausePrematchTests("výber testovacích zápasov bol zrušený");
    testMatches = {};
    persistTestMatches();
    reply({ ok: true });
    return true;
  }
  if (msg.type === "reload") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      const source = tab && sources.get(tab.id);
      if (!tab || !source) return reply({ ok: false, error: "aktívna karta sa nesleduje" });
      // Ručný LMJPID test: obnovenie pôvodného meraného detailu pred kontrolnou snímkou sa najprv označí.
      const detailTest = measureOn() ? liveTest(liveDetailIdOf(source.path)) : null;
      if (detailTest && detailTest.mechanism === "lmjpid" && detailTest.phase === "detail_open"
          && tab.id === detailTest.detail_tab_id && source.generation === detailTest.detail_generation
          && source.path === detailTest.detail_path) {
        liveMarker(detailTest, "live_lm_control", { detail_tab_id: tab.id,
          detail_generation: source.generation, detail_path: source.path, measure_dropped: source.mdropped });
      }
      // Pred novou navigáciou viazaného prehľadu sa dôkaz najprv zneplatní.
      if (measureOn() && ((source.mode === "live" && !liveDetailIdOf(source.path))
          || (source.mode === "prematch" && !detailIdOf(source.path)))) {
        if (source.mode === "live") enqueueMeasure(source, "live_socket", { socket: null, state: "capture_start" });
        source.reloadCapture = { at: now(), generation: source.generation, path: source.path, proven: false };
      }
      try {
        await chrome.tabs.reload(tab.id);
        reply({ ok: true });
      } catch (error) {
        if (source.reloadCapture && !source.reloadCapture.proven) source.reloadCapture = null;
        reply({ ok: false, error: "kartu sa nepodarilo obnoviť" });
      }
    })();
    return true;
  }
  if (msg.type === "watch_active") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      if (!tab) return reply({ ok: false, error: "aktívna karta nie je Tipsport" });
      blockedTabs.delete(tab.id);
      persistBlocked();
      const url = tab.url;
      const path = pathOf(url);
      const previous = sources.get(tab.id);
      if (previous && previous.path !== path) closeSource(tab.id, "karta medzitým zmenila cestu");
      if (detailIdOf(path)) {                                // explicitný výber detailu
        selected[tab.id] = path;
        persistSelected();
      }
      if (!sources.has(tab.id)) {
        const attached = await attach(tab.id, url);
        return reply({ ok: attached, error: attached ? lastError : (lastError || "kartu sa nepodarilo sledovať") });
      }
      reply({ ok: sources.has(tab.id), error: lastError });
    })();
    return true;
  }
  if (msg.type === "unwatch_active") {
    (async () => {
      const tab = await resolveActiveTipsportTab();
      if (!tab || !sources.has(tab.id)) return reply({ ok: false, error: "aktívna karta sa nesleduje" });
      blockedTabs.add(tab.id);                             // explicitný opt-out: auto-watch ju už znova nechytí
      persistBlocked();
      closeSource(tab.id, "zrušené sledovanie v popupe");
      reply({ ok: true });
    })();
    return true;
  }
  return false;
});

autoTest = new AutoMatchTest({
  config: CONFIG, instance: INSTANCE, ready, now, settings, sources, retiring, attach,
  maxTests: MEASURE_MAX_TEST_MATCHES,
  get tests() { return testMatches; },
  get selected() { return selected; },
  persistSelected, persistTests: persistTestMatches,
  pause(reason, tabId) { pausePrematchTests(reason, tabId); pauseLiveExperiments(reason, tabId); },
  end(test) { return test.kind === "live" ? endLiveTest(test) : endPrematchTest(test); },
  register(run) {
    const sport = sources.get(run.sport_tab_id);
    const owned = run.owned.find((tab) => tab.id === run.sport_tab_id);
    const completeNavigation = owned?.capture_from_navigation === true
      && owned.capture_generation === sport.generation;
    registerPrematchTest(sport, run.detail_tab_id, sources.get(run.detail_tab_id).path,
      run.experiment_id, completeNavigation);
  },
  registerLive(run) {
    const overview = sources.get(run.overview_tab_id);
    const owned = run.owned.find((tab) => tab.id === run.overview_tab_id);
    const completeNavigation = owned?.capture_from_navigation === true
      && owned.capture_generation === overview.generation;
    registerLiveTest(overview, run.detail_tab_id, sources.get(run.detail_tab_id).path,
      run.experiment_id, completeNavigation);
  },
});

ensureAttached();
