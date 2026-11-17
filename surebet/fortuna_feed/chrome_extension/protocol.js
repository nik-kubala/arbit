// Čistá logika rozšírenia (bez chrome API): pozitívne allowlisty, SockJS/STOMP projekcia,
// ohraničená fronta, ACK validácia a adaptívne tempo. Testuje ju offline selftest.mjs.
const TARGET_KINDS = ["entry", "sport", "category", "tournament"];

const SEGMENT_RE = /^[A-Za-z0-9_-]+$/;
// Obrana do hĺbky nad spoločnou pozitívnou politikou: účty, tikety a platby sa nesmú čítať ani
// keby mali tvar verejnej SEO cesty (zakázané aj po presmerovaní).
const FORBIDDEN_SEGMENTS = new Set(["login", "logout", "prihlasenie", "odhlasenie", "registracia", "registration",
  "account", "ucet", "deposit", "vklad", "withdrawal", "vyber", "bet", "bets", "tiket", "casino", "livecasino",
  "auth", "oauth", "session", "profil", "tikety", "kupon", "kupony", "stavka", "stavky", "kasa", "platba",
  "platby", "prenos", "null", "undefined", "statistiky"]);
const FIXTURE_RE = /^[A-Za-z0-9:_.-]{1,120}$/;
const QUERY_VALUES = { tab: ["matches", "offer"], filter: ["all", "live"] };
const TOPIC_EXACT = new Set([
  "/topic/offer/sk/fixtures",
  "/topic/offer/sk/sports",
  "/topic/offer/sk/tournaments",
  "/topic/offer/sk/categories",
  "/topic/offer/v2/sk/miniscoreboard",
]);
const TOPIC_PREFIXES = [
  "/topic/offer/sk/market.",
  "/topic/offer/sk/sport/",
  "/topic/offer/sk/fixtures/",
  "/topic/offer/sk/tournaments/",
  "/topic/offer/sk/categories/",
  "/topic/offer/v2/sk/scoreboard.",
];
const TOPIC_CHARS = /^[A-Za-z0-9._:/+-]+$/;
const STRUCTURE_PREFIX = "/offer/structure/api/v1_0/";
const DETAIL_RE = /^\/offer\/markets\/api\/v1_0\/fixture\/([^/]{1,140})\/markets$/;
const OVERVIEW_PATH = "/offer/markets/api/v1_0/fixtures/markets/overview";

// ------------------------------------------------------------------ malé pomôcky
function bytesOf(text) {
  return new TextEncoder().encode(typeof text === "string" ? text : String(text ?? "")).length;
}

export function jsonBytes(value) {
  try {
    const text = JSON.stringify(value);
    return text === undefined ? 4 : bytesOf(text);
  } catch (error) {
    return Number.MAX_SAFE_INTEGER;
  }
}

export function clampNumber(value, low, high) {
  return Math.min(high, Math.max(low, value));
}

// ------------------------------------------------------------------ URL politika
// Presná kópia pozitívnej politiky kontroléra (browser_source.public_url): žiadne účty,
// API, session query ani hlbšie cesty; výsledok je kanonická URL alebo null.
export function publicPageUrl(value, origins) {
  if (typeof value !== "string" || !value || value.length > 1500) return null;
  let parts;
  try {
    parts = new URL(value);
  } catch (error) {
    return null;
  }
  if (parts.protocol !== "http:" && parts.protocol !== "https:") return null;
  if (!Array.isArray(origins) || !origins.includes(parts.origin)) return null;
  if (parts.hash || parts.username || parts.password) return null;
  if (parts.pathname.includes("%") || parts.pathname.includes("\\")) return null;
  const path = parts.pathname || "/";
  const segments = path === "/" ? [] : path.replace(/^\/+/, "").replace(/\/+$/, "").split("/");
  if (segments.length && (segments[0] !== "stavkovanie" || segments.length > 5)) return null;
  for (const segment of segments) {
    if (!SEGMENT_RE.test(segment)) return null;
    if (FORBIDDEN_SEGMENTS.has(segment.toLowerCase())) return null;
  }
  const pairs = [];
  for (const [key, val] of parts.searchParams) pairs.push([key, val]);
  const keys = new Set(pairs.map((pair) => pair[0]));
  if (keys.size !== pairs.length) return null;
  for (const [key, val] of pairs) {
    const allowed = QUERY_VALUES[key];
    if (!allowed || !allowed.includes(val)) return null;
  }
  pairs.sort((left, right) => (left[0] < right[0] ? -1 : left[0] > right[0] ? 1 : 0));
  const query = pairs.map(([key, val]) => `${encodeURIComponent(key)}=${encodeURIComponent(val)}`).join("&");
  return `${parts.origin}${path}${query ? `?${query}` : ""}`;
}

export function pagePath(value) {
  try {
    const parts = new URL(value);
    return parts.pathname || "/";
  } catch (error) {
    return null;
  }
}

// Vlastníctvo sa overuje na presnej aktuálnej URL: rovnaký origin aj cesta (query sa môže
// zmeniť kanonizáciou stránky). Cudzia alebo zakázaná URL = karta už nie je naša.
export function sameOwnedTarget(current, expected, origins) {
  const left = publicPageUrl(current, origins);
  const right = publicPageUrl(expected, origins);
  if (!left || !right) return false;
  const leftParts = new URL(left);
  const rightParts = new URL(right);
  return leftParts.origin === rightParts.origin && leftParts.pathname === rightParts.pathname;
}

// Cieľ z control pollu: iba presné verejné cesty, známe druhy, bez vymyslených route.
export function normalizeTarget(value, origins) {
  if (!value || typeof value !== "object") return null;
  const url = publicPageUrl(value.url, origins);
  if (!url) return null;
  const kind = value.kind;
  if (typeof kind !== "string" || !TARGET_KINDS.includes(kind)) return null;
  let id = value.id;
  if (typeof id !== "string" || !id || id.length > 200) id = `link:${url}`;
  const target = { id, url, kind, live: value.live === true };
  return target;
}

export function normalizeTargets(values, origins) {
  const targets = [];
  let rejected = 0;
  if (!Array.isArray(values)) return { targets, rejected };
  for (const value of values) {
    const target = normalizeTarget(value, origins);
    if (target) targets.push(target);
    else rejected += 1;
  }
  return { targets, rejected };
}

export function retryAfterSeconds(headers) {
  const entry = Object.entries(headers || {}).find(([key]) => key.toLowerCase() === "retry-after");
  const value = entry ? String(entry[1]).trim() : "";
  return /^\d{1,6}$/.test(value) ? Number(value) : null;
}

export function normalizeCollectorPlan(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const topics = [], fetch = [];
  const seenTopics = new Set(), seenFetch = new Set();
  for (const topic of Array.isArray(value.topics) ? value.topics : []) {
    if (typeof topic !== "string" || !publicDestination(topic) || seenTopics.has(topic)) continue;
    seenTopics.add(topic);
    topics.push(topic);
    if (topics.length >= 2100) break;
  }
  for (const fid of Array.isArray(value.fetch) ? value.fetch : []) {
    if (typeof fid !== "string" || !FIXTURE_RE.test(fid) || seenFetch.has(fid)) continue;
    seenFetch.add(fid);
    fetch.push(fid);
    if (fetch.length >= 600) break;
  }
  return { topics, topicsSig: topics.join("\n"), fetch };
}

// Verejné REST rodiny, ktoré sa smú čítať (telo bez skrátenia). Všetko ostatné na /offer/* sa ignoruje.
export function restPathOf(value, apiOrigins) {
  if (typeof value !== "string" || !value || value.length > 1500) return null;
  let parts;
  try {
    parts = new URL(value);
  } catch (error) {
    return null;
  }
  if (parts.protocol !== "http:" && parts.protocol !== "https:") return null;
  if (!Array.isArray(apiOrigins) || !apiOrigins.includes(parts.origin)) return null;
  const path = parts.pathname;
  if (path.startsWith(STRUCTURE_PREFIX)) {
    const tail = path.slice(STRUCTURE_PREFIX.length);
    if (!tail || tail.length > 200 || !/^[A-Za-z0-9/_:.-]+$/.test(tail)) return null;
    return { path, family: "structure", fixture_id: null, fixture_ids: [] };
  }
  const detail = DETAIL_RE.exec(path);
  if (detail) {
    const fixtureId = detail[1];
    if (!FIXTURE_RE.test(fixtureId)) return null;
    return { path, family: "detail", fixture_id: fixtureId, fixture_ids: [] };
  }
  if (path === OVERVIEW_PATH) {
    const ids = [];
    for (const raw of parts.searchParams.getAll("fixtureIds")) {
      for (const piece of String(raw).split(",")) {
        const id = piece.trim();
        if (FIXTURE_RE.test(id) && !ids.includes(id)) ids.push(id);
      }
    }
    return { path, family: "overview", fixture_id: null, fixture_ids: ids.slice(0, 200) };
  }
  return null;
}

// Href z read-only čítačky: znova pozitívna politika, bez duplicít, ohraničené.
export function filterHrefs(values, origins, limit = 200) {
  const out = [];
  if (!Array.isArray(values)) return out;
  for (const value of values) {
    const url = publicPageUrl(value, origins);
    if (!url || out.includes(url)) continue;
    out.push(url);
    if (out.length >= limit) break;
  }
  return out;
}

// ------------------------------------------------------------------ SockJS / STOMP
export function parseSockjs(data) {
  if (typeof data !== "string" || !data) return { kind: "?", items: [] };
  const flag = data[0];
  if (flag === "o" || flag === "h") return { kind: flag, items: [] };
  if (flag === "m") return { kind: "m", items: [data.slice(1)] };
  if (flag !== "a" && flag !== "c") return { kind: "?", items: [] };
  let parsed;
  try {
    parsed = JSON.parse(data.slice(1));
  } catch (error) {
    return { kind: "?", items: [] };
  }
  if (flag === "a") {
    if (!Array.isArray(parsed) || !parsed.every((item) => typeof item === "string")) return { kind: "?", items: [] };
    return { kind: "a", items: parsed };
  }
  if (Array.isArray(parsed) && parsed.length === 2) {
    const code = Number(parsed[0]);
    return { kind: "c", items: [], closeCode: Number.isFinite(code) ? code : null };
  }
  return { kind: "?", items: [] };
}

// Rozdelí text na STOMP rámce; NUL oddeľovač ostáva mimo vrátených častí (rovnaká bajtová podoba).
export function splitStompFrames(text) {
  const chunks = [];
  if (typeof text !== "string" || !text) return chunks;
  let index = 0;
  while (index < text.length) {
    const end = text.indexOf("\u0000", index);
    if (end < 0) {
      chunks.push(text.slice(index));
      break;
    }
    chunks.push(text.slice(index, end));
    index = end + 1;
  }
  return chunks;
}

function unescapeHeader(value) {
  let out = "";
  let index = 0;
  while (index < value.length) {
    const char = value[index];
    if (char !== "\\") {
      out += char;
      index += 1;
      continue;
    }
    const next = value[index + 1];
    if (next === "c") out += ":";
    else if (next === "n") out += "\n";
    else if (next === "r") out += "\r";
    else if (next === "\\") out += "\\";
    else out += next === undefined ? "\\" : `\\${next}`;
    index += 2;
  }
  return out;
}

// Jedna časť SockJS poľa -> príkaz a bezpečne použiteľné hlavičky (bez tela).
export function readStompFrame(chunk) {
  if (typeof chunk !== "string" || !chunk) return null;
  const stripped = chunk.replace(/^[\r\n]+/, "");
  if (!stripped) return { command: "", headers: {}, heartbeat: true };
  const separator = stripped.indexOf("\n\n");
  if (separator < 0) return { command: null, headers: {}, malformed: true };
  const lines = stripped.slice(0, separator).split("\n");
  const command = lines[0].trim();
  if (!command) return { command: null, headers: {}, malformed: true };
  const headers = {};
  for (let index = 1; index < lines.length; index += 1) {
    const line = lines[index].replace(/\r$/, "");
    if (!line) break;
    const colon = line.indexOf(":");
    if (colon < 0) continue;
    const key = unescapeHeader(line.slice(0, colon));
    if (key in headers) continue;
    headers[key] = unescapeHeader(line.slice(colon + 1));
  }
  return { command, headers, heartbeat: false };
}

// Verejné offer topicy doložené v zachytených dátach; nič používateľské sa neprojektuje.
export function publicDestination(destination) {
  if (typeof destination !== "string" || !destination || destination.length > 200) return false;
  if (!TOPIC_CHARS.test(destination)) return false;
  if (destination.includes("//") || destination.endsWith("/") || destination.includes("..")) return false;
  if (TOPIC_EXACT.has(destination)) return true;
  return TOPIC_PREFIXES.some((prefix) => destination.startsWith(prefix) && destination.length > prefix.length);
}

// Sanitizované rámy -> SockJS správa v tvare, ktorý číta existujúci Python parser.
export function buildSockjsPayload(frames) {
  return `a${JSON.stringify(frames.map((frame) => `${frame}\u0000`))}`;
}

// Rovnaké kategórie citlivých polí ako reference.py; čistí sa už pri JSON.parse, pred frontou.
// Neznáme verejné polia ani trhy sa nefiltrujú. Reviver nevyžaduje druhú kópiu veľkého detailu.
const PRIVATE_JSON_KEYS = new Set([
  "cookie", "cookies", "setcookie", "setcookies", "authorization", "auth", "proxyauthorization",
  "token", "tokens", "accesstoken", "refreshtoken", "idtoken", "bearertoken", "authtoken", "apitoken",
  "jsessionid", "sessionid", "session", "sid", "password", "passwd", "pwd", "secret", "clientsecret",
  "apikey", "apikeyid", "xapikey", "csrftoken", "csrf", "xsrf", "jwt", "signature", "sig",
  "credential", "credentials", "privatekey", "username", "user", "email", "phone", "telegramtoken",
  "webhook", "webhooktoken", "chatid", "requestheaders", "login", "passcode",
]);

function privateJsonKey(key) {
  return PRIVATE_JSON_KEYS.has(key.toLowerCase().replace(/[^a-z0-9]/g, ""));
}

export function parsePublicJson(text, { allowCount = false } = {}) {
  const parsed = JSON.parse(text, (key, value) => {
    if (privateJsonKey(key)) return undefined;
    if (typeof value !== "string") return value;
    if (/^(?:https?|wss?):\/\//i.test(value)) {
      try {
        const url = new URL(value);
        url.username = "";
        url.password = "";
        for (const name of [...url.searchParams.keys()]) {
          if (privateJsonKey(name) || name === "key" || name === "code") url.searchParams.set(name, "[REMOVED]");
        }
        value = url.href;
      } catch (_) {
        // Aj neplatná URL prejde nižšie textovou redakciou; neodosiela sa žiadna výnimka.
      }
    }
    return value.replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}/gi, "[REMOVED]")
      .replace(/\beyJ[A-Za-z0-9_-]{3,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b/g, "[REMOVED]")
      .replace(/\b(token|access_token|refresh_token|id_token|api_key|apikey|password|secret|authorization|cookie|sessionid|jsessionid)=([^\s&;,"']+)/gi, "$1=[REMOVED]");
  });
  if (allowCount && Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
  if (parsed === null || typeof parsed !== "object") throw new Error("public_json_type");
  return parsed;
}

// Verejné hlavičky STOMP MESSAGE, ktoré smie rozšírenie poslať ďalej: routing a typ verejného
// topicu. Session, autorizácia, cookies ani akékoľvek iné hlavičky sa nikdy neposielajú.
const MESSAGE_HEADERS = ["destination", "message-id", "subscription", "content-type"];

function escapeHeader(value) {
  return String(value).replace(/\\/g, "\\\\").replace(/:/g, "\\c").replace(/\n/g, "\\n").replace(/\r/g, "\\r");
}

// Surový STOMP MESSAGE rám -> sanitizovaný rám pre existujúci parser, alebo null.
// Hlavičky sa prevezmú iba z allowlistu; telo musí byť JSON objekt/pole (nie voľný text ani
// skalár), takže sa cez lokálne HTTP nemôže preniesť nič, čo parser nevie spracovať ako dáta.
export function sanitizeStompMessage(frame) {
  const info = readStompFrame(frame);
  if (!info || info.command !== "MESSAGE") return null;
  const stripped = frame.replace(/^[\r\n]+/, "");
  const separator = stripped.indexOf("\n\n");
  if (separator < 0) return null;
  let parsed;
  try {
    parsed = parsePublicJson(stripped.slice(separator + 2));
  } catch (error) {
    return null;
  }
  if (parsed === null || typeof parsed !== "object") return null;
  const lines = [];
  for (const key of MESSAGE_HEADERS) {
    const value = info.headers[key];
    if (typeof value === "string" && value) lines.push(`${escapeHeader(key)}:${escapeHeader(value)}`);
  }
  return `MESSAGE\n${lines.join("\n")}\n\n${JSON.stringify(parsed)}`;
}

export function classifyTransportError(errorText) {
  const text = String(errorText || "");
  if (/ERR_BLOCKED_BY_RESPONSE|ERR_BLOCKED_BY_ADMINISTRATOR/i.test(text)) return { code: "challenge", denied: true };
  if (/ERR_BLOCKED_BY_CLIENT/i.test(text)) return { code: "denied", denied: true };
  if (/ERR_ABORTED|ERR_CANCELED|cancel/i.test(text)) return { code: "aborted", denied: false };
  if (/TIMED_OUT|ERR_TIMEOUT/i.test(text)) return { code: "timeout", denied: false };
  if (/ERR_TOO_MANY_REDIRECTS/i.test(text)) return { code: "redirected", denied: false };
  if (/ERR_CONNECTION|ERR_NETWORK|ERR_INTERNET|ERR_NAME_NOT_RESOLVED|ERR_ADDRESS/i.test(text)) return { code: "offline", denied: false };
  return { code: "failed", denied: false };
}

export function classifyFrameError(message) {
  const text = String(message || "");
  const match = /(\d{3})/.exec(text);
  const status = match ? Number(match[1]) : null;
  if (status === 403 || status === 429) return { code: "forbidden", status, denied: true };
  if (/forbidden|unauthor|blocked|challenge|refus/i.test(text)) return { code: "forbidden", status, denied: true };
  return { code: "ws_frame_error", status, denied: false };
}

// ------------------------------------------------------------------ fronta a ACK
export class MessageQueue {
  constructor({ maxMessages, maxBytes }) {
    this.maxMessages = maxMessages;
    this.maxBytes = maxBytes;
    this.entries = [];
    this.bytes = 0;
  }

  get size() {
    return this.entries.length;
  }

  push(message) {
    const size = jsonBytes(message);
    this.entries.push({ message, size });
    this.bytes += size;
    let dropped = null;
    while (this.entries.length > this.maxMessages || this.bytes > this.maxBytes) {
      const old = this.entries.shift();
      if (!old) break;
      this.bytes -= old.size;
      if (!dropped) dropped = { count: 0, bytes: 0, first_seq: old.message.seq, last_seq: old.message.seq };
      dropped.count += 1;
      dropped.bytes += old.size;
      dropped.first_seq = Math.min(dropped.first_seq, old.message.seq);
      dropped.last_seq = Math.max(dropped.last_seq, old.message.seq);
    }
    return dropped;
  }

  take({ maxMessages, maxBytes }) {
    const messages = [];
    let bytes = 0;
    for (const entry of this.entries) {
      if (messages.length) {
        if (messages.length >= maxMessages) break;
        if (bytes + entry.size > maxBytes) break;
      }
      messages.push(entry.message);
      bytes += entry.size;
      if (messages.length >= maxMessages) break;
    }
    return { messages, bytes };
  }

  ackUpTo(seq) {
    let removed = 0;
    while (this.entries.length && this.entries[0].message.seq <= seq) {
      const entry = this.entries.shift();
      this.bytes -= entry.size;
      removed += 1;
    }
    return removed;
  }

  clear() {
    const count = this.entries.length;
    const bytes = this.bytes;
    this.entries = [];
    this.bytes = 0;
    return { count, bytes };
  }
}

// ACK musí sedieť na presnú identitu zdroja a na súvislý prefix dávky. Stav 'ok' je normálny beh;
// 'invalidated' je povolený len pre posledný detached práve ukončeného zdroja, 'gap' je vždy strata.
export function validateAck(value, expect) {
  if (!value || typeof value !== "object") return { ok: false, code: "empty" };
  if (value.protocol !== 2) return { ok: false, code: "protocol" };
  if (value.receiver_epoch !== expect.receiver_epoch) return { ok: false, code: "epoch" };
  if (value.client_instance !== expect.client_instance) return { ok: false, code: "client" };
  if (value.run_id !== expect.run_id) return { ok: false, code: "run" };
  if (value.tab_id !== expect.tab_id) return { ok: false, code: "tab" };
  if (value.generation !== expect.generation) return { ok: false, code: "generation" };
  if (!Number.isInteger(value.ack)) return { ok: false, code: "ack" };
  if (value.ack < expect.first_seq - 1 || value.ack > expect.last_seq) return { ok: false, code: "range" };
  return {
    ok: true,
    ack: value.ack,
    status: typeof value.status === "string" ? value.status : "ok",
    reason: typeof value.reason === "string" ? value.reason.slice(0, 80) : null,
  };
}

// Očakávané ukončenie zdroja (rotácia/Stop karty) smie skončiť stavom 'invalidated' pre dávku,
// ktorej posledný rám je detached toho istého zdroja; nič iné sa nesmie tváriť ako úspech a nesmie
// zhodiť zdravý zber. 'gap' je vždy strata.
export function ackAllowsRetire(messages, status) {
  if (status === "ok") return true;
  if (status !== "invalidated") return false;
  const last = messages[messages.length - 1];
  return Boolean(last) && last.type === "detached";
}

// ------------------------------------------------------------------ nastavenia
const DEFAULT_SETTINGS = {
  adaptive: true,
  initial_tabs: 2,
  max_tabs: 8,
  min_navigation_sec: 2,
  detail_timeout_sec: 45,
  cycle_sec: 1800,
  http_stop_threshold: 0,
};

const NUMBER_RANGES = {
  min_navigation_sec: [0.25, 60],
  detail_timeout_sec: [5, 300],
  cycle_sec: [5, 86400],
  http_stop_threshold: [0, 1000000],
};

const INTEGER_NAMES = ["initial_tabs", "max_tabs", "http_stop_threshold"];

// Obrana do hĺbky: rozšírenie si nastavenia oreže samo, aj keby prišli mimo rozsahu.
export function clampSettings(value) {
  const out = { ...DEFAULT_SETTINGS };
  if (value && typeof value === "object") {
    if (typeof value.adaptive === "boolean") out.adaptive = value.adaptive;
    for (const name of ["initial_tabs", "max_tabs"]) {
      const number = value[name];
      if (Number.isInteger(number)) out[name] = clampNumber(number, 1, 32);
    }
    for (const [name, [low, high]] of Object.entries(NUMBER_RANGES)) {
      const raw = value[name];
      if (typeof raw !== "number" || !Number.isFinite(raw)) continue;
      out[name] = INTEGER_NAMES.includes(name) ? clampNumber(Math.trunc(raw), low, high) : clampNumber(raw, low, high);
    }
  }
  if (out.initial_tabs > out.max_tabs) out.initial_tabs = out.max_tabs;
  return out;
}

// ------------------------------------------------------------------ inventár cieľov
export function mergeInventory(inventory, incoming) {
  const added = [];
  const changed = [];
  const seen = new Set();
  for (const target of incoming) {
    seen.add(target.id);
    const existing = inventory.get(target.id);
    if (!existing) {
      inventory.set(target.id, { target, status: "pending" });
      added.push(target);
      continue;
    }
    if (existing.target.url !== target.url || existing.target.kind !== target.kind
        || existing.target.live !== target.live) {
      existing.target = target;
      if (existing.status === "done" || existing.status === "failed") existing.status = "pending";
      changed.push(target);
    }
  }
  const removed = [];
  for (const id of [...inventory.keys()]) {
    if (seen.has(id)) continue;
    inventory.delete(id);
    removed.push(id);
  }
  return { added, changed, removed };
}

// Reštart service workera/Chrome nikdy neobnoví beh: vrátené karty sa smú len overene zavrieť,
// nikdy sa znovu neprevzajú (žiadny reattach, žiadny replay Start).
export function restorePlan(record) {
  if (!record || typeof record !== "object") return { action: "idle", tabs: [] };
  const phase = record.phase;
  if (phase !== "starting" && phase !== "running" && phase !== "stopping") return { action: "idle", tabs: [] };
  const tabs = [];
  if (Array.isArray(record.tabs)) {
    for (const item of record.tabs) {
      if (!item || !Number.isInteger(item.tabId)) continue;
      tabs.push({ tabId: item.tabId, expectedUrl: typeof item.expectedUrl === "string" ? item.expectedUrl : "",
                  kind: item.kind ?? null, fixture_id: item.fixture_id ?? null });
    }
  }
  return { action: "stand_down", reason: "worker_restart", reown: false,
           runId: typeof record.runId === "string" ? record.runId : null,
           commandId: typeof record.commandId === "string" ? record.commandId : null, tabs };
}

// ------------------------------------------------------------------ adaptívne tempo
// Zdravé okno = 60 s bez timeoutu a bez pomalej odpovede, aspoň jedno dokončenie na kartu
// a reálny backlog (čakajúce navigácie vrátane katalógových). Zníženie: 2 timeouts alebo
// 4 chyby (timeout/pomalé) bez rýchleho dokončenia medzi nimi.
export class AdaptivePolicy {
  constructor(settings, { windowSec = 60, reduceTimeouts = 2, reduceFaults = 4 } = {}) {
    this.settings = settings;
    this.windowSec = windowSec;
    this.reduceTimeouts = reduceTimeouts;
    this.reduceFaults = reduceFaults;
    this.targetTabs = clampNumber(settings.initial_tabs, 1, 32);
    this.outcomes = [];
    this.lastChangeAt = 0;
    this.rampCount = 0;
    this.reduceCount = 0;
    this.lastReason = null;
    this.totalTimeouts = 0;
    this.totalSlow = 0;
    this.totalCompletions = 0;
  }

  record({ at, kind }) {
    this.outcomes.push({ at: Number(at) || 0, kind });
    if (kind === "timeout") this.totalTimeouts += 1;
    else if (kind === "slow") this.totalSlow += 1;
    else this.totalCompletions += 1;
    if (this.outcomes.length > 600) this.outcomes.splice(0, this.outcomes.length - 600);
  }

  window(now) {
    const since = now - this.windowSec;
    return this.outcomes.filter((item) => item.at >= since);
  }

  sinceChange(now) {
    return this.outcomes.filter((item) => item.at > this.lastChangeAt);
  }

  decide(now, { queueSize = 0 } = {}) {
    const limit = this.settings.max_tabs;
    const recent = this.sinceChange(now);
    const timeouts = recent.filter((item) => item.kind === "timeout").length;
    const faults = recent.filter((item) => item.kind !== "fast").length;
    if (this.settings.adaptive && this.targetTabs > 1
        && (timeouts >= this.reduceTimeouts || faults >= this.reduceFaults)) {
      this.targetTabs -= 1;
      this.reduceCount += 1;
      this.lastReason = timeouts >= this.reduceTimeouts ? "timeouts" : "faults";
      this.lastChangeAt = now;
      return { targetTabs: this.targetTabs, change: "reduce", reason: this.lastReason };
    }
    const sample = this.window(now);
    const windowTimeouts = sample.filter((item) => item.kind === "timeout").length;
    const windowSlow = sample.filter((item) => item.kind === "slow").length;
    const completions = sample.filter((item) => item.kind === "fast" || item.kind === "slow").length;
    const healthy = !windowTimeouts && !windowSlow && completions >= this.targetTabs && queueSize >= this.targetTabs;
    if (this.settings.adaptive && healthy && this.targetTabs < limit && now - this.lastChangeAt >= this.windowSec) {
      this.targetTabs += 1;
      this.rampCount += 1;
      this.lastReason = "healthy_backlog";
      this.lastChangeAt = now;
      return { targetTabs: this.targetTabs, change: "ramp", reason: this.lastReason };
    }
    return { targetTabs: this.targetTabs, change: null, reason: null };
  }

  stats(now) {
    const sample = this.window(now);
    return {
      target_tabs: this.targetTabs,
      ramp_count: this.rampCount,
      reduce_count: this.reduceCount,
      last_adaptive_reason: this.lastReason,
      timeouts: this.totalTimeouts,
      slow_loads: this.totalSlow,
      completions_window: sample.filter((item) => item.kind === "fast" || item.kind === "slow").length,
    };
  }
}
