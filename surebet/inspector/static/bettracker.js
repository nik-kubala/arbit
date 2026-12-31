"use strict";
/* BetTracker MANUAL – klient. Sieť: len relatívne /api/bettracker/v2/* (s kľúčom vlastníka
   len v pamäti karty) a jedno explicitné volanie lokálneho pomocníka 127.0.0.1:18791/prefill.
   Žiadne ukladanie kľúča, žiadny iný pôvod, žiadne externé zdroje. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const V2 = "/api/bettracker/v2";
const HELPER = "http://127.0.0.1:18791/prefill";
const FIELDS = ["bookmaker", "source", "fixture", "market_id", "selection_id", "outcome", "price",
  "event_name", "market_name", "selection_name", "native_start", "native_competition"];
const BOOK_KEY_LABEL = { fortuna: "FortunaSK", nike: "NikeSK", tipos: "Tipos", synottip: "SYNOTtip", stake: "Stake", tipsport: "TipsportSK", monacobet: "MonacoBetSK" };
const BOOKS = Object.keys(BOOK_KEY_LABEL); // backend BOOK_KEYS hodnoty; labely len na zobrazenie
const BOOK_LABEL_TO_KEY = Object.fromEntries(Object.entries(BOOK_KEY_LABEL).map(([k, v]) => [v, k]));
function bookKeyOf(displayOrKey) {
  if (!displayOrKey) return "";
  if (Object.hasOwn(BOOK_KEY_LABEL, displayOrKey)) return displayOrKey;
  return BOOK_LABEL_TO_KEY[displayOrKey] || String(displayOrKey).toLowerCase();
}
function bookLabel(key) { return BOOK_KEY_LABEL[key] || key || ""; }
const TZ = "Europe/Bratislava";
const SAFE_MAX = 9007199254740991n;

const hudDemo = location.hash === "#hud-demo";
const S = {
  renderSeq: 0,
  key: null, view: "overview", overview: null, accounts: new Map(), reconcileResults: new Map(),
  op: null, opId: null, ticket: null, audit: null, report: null, daily: null, dailyError: null, policyWarnings: null, policyBlocks: null,
  versions: { control: 0, op: null, ticket: null, accounts: {} },
  pendingSelect: hudDemo ? null : readFragmentIntake(), prefillPair: null,
  pollTimer: null, idleTimer: null, pollStale: false, generation: 0, busy: false,
  pro: {
    readiness: null, actions: null, bankroll: null, bankrollQuery: { currency: "", from: "", to: "" },
    reportAttribution: null, opAttribution: null,
    auditQuery: { op: "", ticket: "", account: "", book: "", kind: "", from: "", to: "", q: "", limit: 50, offset: 0 },
    auditTotal: null,
    stmtFile: null, stmtPreview: null, stmtFilter: "all", stmtSelections: {}, stmtResult: null, stmtBusy: false,
  },
};

/* ---------- fragment z Classic/HUD karty: len návrh, hneď zmazať ---------- */
function readFragmentIntake() {
  try {
    let frag = location.hash || "";
    if (!frag || frag === "#") return null;
    frag = frag.replace(/^#\/?/, "");
    if (history.replaceState) history.replaceState(null, "", location.pathname + location.search);
    if (frag.startsWith("bt=")) frag = frag.slice(3);
    const obj = JSON.parse(decodeURIComponent(frag));
    if (!obj || typeof obj.key !== "string" || !Array.isArray(obj.legs) || !obj.legs.length) return { invalid: true };
    const legs = obj.legs.map((l) => {
      if (Array.isArray(l)) return l;
      if (l && typeof l === "object") return FIELDS.map((f) => l[f] ?? null);
      return null;
    }).filter((l) => Array.isArray(l) && l.length === FIELDS.length);
    if (!legs.length) return { invalid: true };
    const since = obj.inspector_since ?? obj.active_since ?? obj.episode;
    // HUD: index je 0-based; neplatný/mimo rozsahu ignorujeme (Classic index neposiela).
    const index = Number.isInteger(obj.index) && obj.index >= 0 && obj.index < legs.length ? obj.index : null;
    return { key: obj.key, inspector_since: Number.isFinite(+since) && +since > 0 ? +since : null, legs, index };
  } catch { return { invalid: true }; }
}
function hudLeg(p) { return p && Number.isInteger(p.index) && p.legs && p.legs[p.index] ? p.legs[p.index] : null; }
function hudStale(p) { return !p || p.invalid || p.inspector_since == null; }
function legText(l, i) {
  const name = l[9] || l[5] || ("noha " + (i + 1));
  return `${l[0] || "?"} · ${l[7] || ""} › ${l[8] || ""} › ${name}${typeof l[6] === "number" ? " @ " + l[6] : ""}`;
}

/* ---------- formátovanie a parsovanie (presné celé čísla) ---------- */
const moneyFmtCache = new Map();
function fmtMinor(minor, currency, scale) {
  if (!Number.isSafeInteger(minor)) return "—";
  const cur = (currency || "EUR").toUpperCase();
  const sc = Number.isInteger(scale) ? scale : 2;
  const cacheKey = cur + "/" + sc;
  if (!moneyFmtCache.has(cacheKey)) {
    try {
      moneyFmtCache.set(cacheKey, new Intl.NumberFormat("sk-SK", {
        style: "currency", currency: cur, minimumFractionDigits: sc, maximumFractionDigits: sc }));
    } catch { moneyFmtCache.set(cacheKey, null); }
  }
  const f = moneyFmtCache.get(cacheKey);
  const val = minor / (10 ** sc);
  return f ? f.format(val) : `${val.toFixed(sc)} ${cur}`;
}
function parseMinor(str, scale, { signed = false } = {}) {
  if (typeof str !== "string") return null;
  let s = str.trim().replace(/\s/g, "").replace(",", ".");
  let neg = false;
  if (s.startsWith("-")) { if (!signed) return null; neg = true; s = s.slice(1); }
  if (!/^\d+(\.\d+)?$/.test(s)) return null;
  const [ip, fp = ""] = s.split(".");
  if (fp.length > scale) return null;
  const digits = ip.replace(/^0+(?=\d)/, "") + fp.padEnd(scale, "0");
  let v;
  try { v = BigInt(digits || "0"); } catch { return null; }
  if (v > SAFE_MAX) return null;
  const n = Number(v);
  return neg ? -n : n;
}
// Prázdny nepovinný poplatok je 0. Neplatný text ostáva null a označí pole.
function readFee(input, scale) {
  const raw = (input?.value || "").trim();
  const fee = raw ? parseMinor(raw, scale) : 0;
  if (fee == null) input.setAttribute("aria-invalid", "true");
  else input?.removeAttribute("aria-invalid");
  return fee;
}
function rejectFee(input) {
  input.focus();
  banner("Poplatok F nie je platná suma. Oprav ho alebo nechaj pole prázdne.", "bad");
}
function canonOdds(str) {
  if (typeof str !== "string") return null;
  const s0 = str.trim().replace(",", ".");
  if (!/^\d+(\.\d+)?$/.test(s0)) return null;
  const [ip0, fp0 = ""] = s0.split(".");
  const ip = ip0.replace(/^0+(?=\d)/, "");
  const fp = fp0.replace(/0+$/, "");
  const out = fp ? `${ip}.${fp}` : ip;
  const gt1 = (+ip > 1) || (ip === "1" && fp.length > 0);
  return gt1 ? out : null;
}
function fmtOdds(o) { return o == null ? "—" : String(o); }
function fmtUs(us) {
  if (!Number.isSafeInteger(us)) return "—";
  const d = new Date(us / 1000);
  try {
    const parts = new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "longOffset" }).formatToParts(d);
    const g = (t) => (parts.find((pp) => pp.type === t) || {}).value || "";
    return `${g("day")}.${g("month")}.${g("year")} ${g("hour")}:${g("minute")}:${g("second")} (${g("timeZoneName") || TZ})`;
  } catch {
    // Fallback VŽDY v Europe/Bratislava cez formát s explicitnými poľami (nie localeString bez TZ).
    try {
      const parts = new Intl.DateTimeFormat("en-GB", {
        timeZone: TZ, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit" }).formatToParts(d);
      const g = (t) => (parts.find((pp) => pp.type === t) || {}).value || "";
      return `${g("day")}.${g("month")}.${g("year")} ${g("hour")}:${g("minute")}:${g("second")} (${TZ})`;
    } catch { return d.toISOString(); }
  }
}
function localInputValue(us) {
  const d = us ? new Date(us / 1000) : new Date();
  // Polia priamo v Europe/Bratislava (nie lokálna TZ prehliadača), bez desatinnej čiastky.
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: TZ, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit" }).formatToParts(d);
    const g = (t) => (parts.find((pp) => pp.type === t) || {}).value || "";
    return `${g("year")}-${g("month")}-${g("day")}T${g("hour")}:${g("minute")}:${g("second")}`;
  } catch {
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }
}
function usFromLocal(str, { offsetMinutes = null } = {}) {
  // §15.3: neexistujúce ani nejednoznačné lokálne časy sa NESMÚ potichu posunúť.
  // Vstup bez offsetu: interpretuj ako Europe/Bratislava a odmietni medzeru (jar) aj
  // opakovanú hodinu (jeseň). S offsetom (select v formulároch) použi presne ten offset.
  if (!str || typeof str !== "string") return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?$/.exec(str.trim());
  if (!m) return null;
  const [, Y, Mo, D, H, Mi, Se] = m;
  const wallAsUtc = Date.UTC(Number(Y), Number(Mo) - 1, Number(D), Number(H), Number(Mi), Number(Se || 0));
  if (!Number.isFinite(wallAsUtc)) return null;
  const expected = `${Y}-${Mo}-${D}T${H}:${Mi}:${Se || "00"}`;
  const offsets = offsetMinutes == null ? [120, 60] : [offsetMinutes];
  const candidates = offsets.map(off => wallAsUtc - off * 60000)
    .filter(ms => localInputValue(ms * 1000) === expected);
  if (candidates.length !== 1) return null;
  const ms = candidates[0];
  const us = ms * 1000;
  return Number.isSafeInteger(us) ? us : null;
}
function offsetChoiceHtml(id, label) {
  return `<div class="field"><label for="${id}">${label}</label><select id="${id}" name="${id}">
    <option value="">Europe/Bratislava (jednoznačné časy)</option>
    <option value="120">+02:00 (CEST)</option>
    <option value="60">+01:00 (CET)</option></select>
    <span class="hint">Pri opakovanej hodine 02:00–02:59 v októbri vyber offset; neexistujúci čas v marci formulár odmietne.</span></div>`;
}
function dt(id) {
  const offset = document.getElementById(id + "-offset")?.value;
  return usFromLocal(document.getElementById(id)?.value, { offsetMinutes: offset ? Number(offset) : null });
}
// Ani nepovinný vyplnený čas nesmie pri nejednoznačnosti ticho zmiznúť.
document.addEventListener("submit", e => {
  for (const field of e.target.querySelectorAll('input[type="datetime-local"]')) {
    if (field.value && !field.closest("[hidden]") && dt(field.id) === null) {
      e.preventDefault();
      e.stopPropagation();
      field.focus();
      banner("Neplatný čas v Bratislave. Pri opakovanej hodine vyber +02:00 alebo +01:00.", "bad");
      return;
    }
  }
}, true);
function countdown(untilUs) {
  if (!Number.isSafeInteger(untilUs)) return "";
  const left = Math.floor((untilUs - Date.now() * 1000) / 1e6);
  if (left <= 0) return "platnosť vypršala";
  const m = Math.floor(left / 60), s = left % 60;
  return m > 0 ? `platí ešte ${m} min ${s} s` : `platí ešte ${s} s`;
}
function deadline(us) {
  return `<span data-until="${us}">${countdown(us)}</span>`;
}
function clearIntent() {
  if ($("#banner").dataset.intent) banner("");
}
function announce(msg) { const el = $("#live"); if (el) el.textContent = msg; }
function banner(msg, cls = "") {
  const b = $("#banner"); if (!b) return;
  delete b.dataset.intent;
  if (!msg) { b.hidden = true; b.textContent = ""; announce(""); return; }
  b.hidden = false; b.className = "banner " + cls; b.textContent = msg; announce(msg);
}

/* ---------- sieť: presné relatívne v2 URL, kľúč len v Authorization ---------- */
let _locking = false;
function handle403() { if (S.key && !_locking) { _locking = true; try { lock("Oprávnenie bolo odmietnuté. Zadaj kľúč znova."); } finally { _locking = false; } } }
async function apiGet(path, { query = {}, timeoutMs = 10000 } = {}) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
  const url = V2 + path + (qs.toString() ? "?" + qs.toString() : "");
  const generation = S.generation;
  const ctl = new AbortController();
  const to = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url, {
      method: "GET", cache: "no-store", redirect: "error", credentials: "omit",
      headers: { "Authorization": "Bearer " + S.key, "Accept": "application/json" }, signal: ctl.signal });
    let data = null;
    try { data = await r.json(); } catch { /* ne-JSON odpoveď */ }
    if (!S.key || generation !== S.generation) throw new Error("Zamknuté");
    if (r.status === 401 || r.status === 403) handle403();
    if (!r.ok) { const e = new Error((data && (data.error || data.message)) || ("HTTP " + r.status)); e.status = r.status; e.data = data; throw e; }
    return data;
  } finally { clearTimeout(to); }
}
async function apiPost(path, body, { timeoutMs = 30000 } = {}) {
  const generation = S.generation;
  const ctl = new AbortController();
  const to = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(V2 + path, {
      method: "POST", cache: "no-store", redirect: "error", credentials: "omit",
      headers: { "Authorization": "Bearer " + S.key, "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(body), signal: ctl.signal });
    let data = null;
    try { data = await r.json(); } catch { /* */ }
    if (!S.key || generation !== S.generation) throw new Error("Zamknuté");
    if (r.status === 401 || r.status === 403) handle403();
    return { status: r.status, data };
  } finally { clearTimeout(to); }
}
function uuidv4() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = new Uint8Array(16); crypto.getRandomValues(b);
  b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
  const h = [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/* ---------- verzie / expected ---------- */
function noteVersions(v) {
  if (!v || typeof v !== "object") return;
  // Presná odpoveď servera: versions={control:int, op?, ticket?, accounts:{id:int}}
  if (Number.isSafeInteger(v.control)) S.versions.control = v.control;
  if (Number.isSafeInteger(v.op)) S.versions.op = v.op;
  if (Number.isSafeInteger(v.ticket)) S.versions.ticket = v.ticket;
  const accs = v.accounts && typeof v.accounts === "object" ? v.accounts : null;
  if (accs) for (const [id, ver] of Object.entries(accs)) {
    if (Number.isSafeInteger(ver)) S.versions.accounts[id] = ver;
    else if (Array.isArray(ver) && Number.isSafeInteger(ver[1])) S.versions.accounts[id] = ver[1];
  }
}
function expectedFor(action, data = {}, override = null) {
  const exp = { control: S.versions.control };
  const accounts = {};
  const addAcct = (id) => {
    if (typeof id !== "string" || !id) return;
    const a = S.accounts.get(id);
    const ver = S.versions.accounts[id] ?? (a && Number.isSafeInteger(a.version) ? a.version : undefined);
    if (Number.isSafeInteger(ver)) accounts[id] = ver;
  };
  const addTicketAcct = (tid) => {
    if (!tid) return;
    if (S.op) { const t = (S.op.tickets || []).find((x) => String(x.id) === String(tid)); if (t && t.account) addAcct(t.account); }
    if (S.ticket && String(S.ticket.id) === String(tid) && S.ticket.account) addAcct(S.ticket.account);
  };
  const addOpAccts = (opId) => {
    if (!opId) return;
    if (S.op && String(S.op.id) === String(opId)) {
      for (const t of (S.op.tickets || [])) if (t.account) addAcct(t.account);
      for (const plan of (S.op.plans || [])) for (const id of ((plan.rules && plan.rules.accounts) || [])) addAcct(id);
    }
  };
  if (["account"].includes(action)) { /* nový objekt: žiadna verzia konta */ }
  else if (data.account) addAcct(data.account);
  if (Array.isArray(data.accounts)) data.accounts.forEach(addAcct);
  if (Array.isArray(data.checks)) data.checks.forEach((c) => { if (c && c.account) addAcct(c.account); addTicketAcct(c && c.ticket); });
  let opId = data.op || null;
  let tkId = data.ticket || null;
  // správy bez op/ticket v data: resolve_review a correct odvodia cieľ na serveri z review/target_seq
  if (action === "resolve_review" && data.review) {
    const r = S.op && (S.op.reviews || []).find((x) => String(x.id) === String(data.review));
    const found = r || (S.overview && (S.overview.alerts || []).find((x) => String(x.id) === String(data.review)));
    if (found) { opId = opId || found.op; tkId = tkId || found.ticket; if (found.account) addAcct(found.account); }
  }
  if (action === "correct" && Number.isSafeInteger(data.target_seq)) {
    const ev = S.audit && (S.audit.items || []).find((x) => Number(x.seq) === data.target_seq);
    if (ev) { opId = opId || ev.op; tkId = tkId || ev.ticket; if (ev.account) addAcct(ev.account); }
    if (S.ticket && tkId && String(S.ticket.id) === String(tkId)) { opId = opId || S.ticket.op; addAcct(S.ticket.account); }
  }
  if (tkId) addTicketAcct(tkId);
  if (opId) addOpAccts(opId);
  if (data.parent && !opId && !data.op) addAcct(data.account);
  if (action === "legacy_confirm" || action === "legacy_exclude") {
    if (tkId) addTicketAcct(tkId);
    if (S.ticket && tkId && String(S.ticket.id) === String(tkId)) { opId = opId || S.ticket.op; }
    if (!opId && S.op && S.op.tickets) { const t = S.op.tickets.find((x) => String(x.id) === String(tkId)); if (t) opId = t.op; }
  }
  if (!Object.keys(accounts).length && typeof data.account === "string" && data.account) addAcct(data.account);
  if (opId && String(opId) === String(S.opId || (S.op && S.op.id) || "")) {
    const ver = S.versions.op ?? (S.op && Number.isSafeInteger(S.op.version) ? S.op.version : undefined);
    if (Number.isSafeInteger(ver)) exp.op = ver;
  }
  if (tkId) {
    let ver = S.versions.ticket;
    if (S.op) { const t = (S.op.tickets || []).find((x) => String(x.id) === String(tkId)); if (t && Number.isSafeInteger(t.version)) ver = t.version; }
    if (S.ticket && String(S.ticket.id) === String(tkId) && Number.isSafeInteger(S.ticket.version)) ver = S.ticket.version;
    if (Number.isSafeInteger(ver)) exp.ticket = ver;
  }
  if (override && typeof override === "object") {
    if (Number.isSafeInteger(override.op)) exp.op = override.op;
    if (Number.isSafeInteger(override.ticket)) exp.ticket = override.ticket;
    // accounts z override sa zlúčia (Receipts posiela accounts:[ids] cez sendCommand options.accounts -> data.accounts
    // alebo priamo override.accounts ako pole id; verzie sa berú z options.accounts verzií vyššie)
    if (Array.isArray(override.accounts)) override.accounts.forEach(addAcct);
    if (override.accounts && typeof override.accounts === "object" && !Array.isArray(override.accounts)) {
      for (const [id, ver] of Object.entries(override.accounts)) if (Number.isSafeInteger(ver)) accounts[id] = ver;
    }
  }
  if (Object.keys(accounts).length) exp.accounts = accounts;
  return exp;
}

/* ---------- potvrdenie (samostatné pre každý finančný krok) ---------- */
let confirmResolve = null;
let confirmOpenerEl = null;
function btScrollBehavior() {
  try {
    if (typeof window !== "undefined" && typeof window.matchMedia === "function"
        && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return "auto";
  } catch { /* ignore */ }
  return "smooth";
}
function btFocusableIn(container) {
  if (!container || typeof container.querySelectorAll !== "function") return [];
  const raw = Array.from(container.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]"));
  return raw.filter((el) => {
    if (!el || el.disabled || el.hidden) return false;
    if (typeof el.getAttribute === "function") {
      if (el.getAttribute("tabindex") === "-1") return false;
      if (el.getAttribute("aria-hidden") === "true") return false;
    }
    if (typeof el.closest === "function" && el.closest("[hidden]")) return false;
    if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return false;
    return true;
  });
}
function btTrapConfirmTab(e) {
  const ov = $("#confirm-overlay");
  if (!ov || ov.hidden || e.key !== "Tab") return;
  const box = $(".confirm-box", ov) || ov;
  const focusables = btFocusableIn(box);
  if (!focusables.length) {
    if (typeof e.preventDefault === "function") e.preventDefault();
    return;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = typeof document !== "undefined" ? (document.activeElement || null) : null;
  const inBox = Boolean(active && (typeof box.contains === "function" ? box.contains(active) : focusables.includes(active)));
  if (e.shiftKey) {
    if (!inBox || active === first) {
      if (typeof e.preventDefault === "function") e.preventDefault();
      if (typeof last.focus === "function") last.focus();
    }
  } else if (!inBox || active === last) {
    if (typeof e.preventDefault === "function") e.preventDefault();
    if (typeof first.focus === "function") first.focus();
  }
}
function refreshConfirmOk() {
  const ok = $("#confirm-ok"), chk = $("#confirm-check");
  if (!ok || !chk) return;
  const extraOk = !S._confirmExtraValid || S._confirmExtraValid();
  ok.disabled = !chk.checked || !extraOk;
}
function askConfirm(title, bodyHtml, { extraValid = null } = {}) {
  if (confirmResolve) return Promise.resolve(false); // druhý klik počas otvoreného dialógu nikdy neprepíše prvý Promise
  return new Promise((resolve) => {
    confirmResolve = resolve;
    confirmOpenerEl = typeof document !== "undefined" ? (document.activeElement || null) : null;
    S._confirmExtraValid = extraValid;
    $("#confirm-title").textContent = title;
    $("#confirm-body").innerHTML = bodyHtml;
    const chk = $("#confirm-check"); chk.checked = false;
    const body = $("#confirm-body");
    body.querySelectorAll("input, textarea, select").forEach((el) => el.addEventListener("input", refreshConfirmOk));
    refreshConfirmOk();
    $("#confirm-overlay").hidden = false;
    const first = body.querySelector("input, textarea"); (first || chk).focus();
  });
}
function closeConfirm(ok, { restoreFocus = true } = {}) {
  S._confirmExtraValid = null;
  $("#confirm-overlay").hidden = true;
  const opener = confirmOpenerEl;
  confirmOpenerEl = null;
  const r = confirmResolve; confirmResolve = null;
  if (r) r(ok);
  if (restoreFocus && S.key && opener && opener.isConnected !== false && typeof opener.focus === "function") {
    try { opener.focus(); } catch { /* ignore */ }
  }
  // Wipe modal contents až po synchronnom čítaní volajúcim (applyExtra číta inputy po resolve).
  setTimeout(() => {
    const body = $("#confirm-body"), title = $("#confirm-title");
    if (body) body.innerHTML = "";
    if (title) title.textContent = "";
  }, 0);
}
$("#confirm-check").addEventListener("change", refreshConfirmOk);
$("#confirm-ok").addEventListener("click", () => closeConfirm(true));
$("#confirm-cancel").addEventListener("click", () => closeConfirm(false));
$("#confirm-overlay").addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    e._btConfirmHandled = true;
    if (typeof e.preventDefault === "function") e.preventDefault();
    closeConfirm(false);
  } else if (e.key === "Tab") {
    e._btConfirmHandled = true;
    btTrapConfirmTab(e);
  }
});

function kvHtml(rows) {
  return `<dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>`;
}
function looksSensitive(v) { return /:\/\/|www\.|bearer\s|authorization|cookie|token|password|sessionid/i.test(String(v || "")) || /\b[0-9a-fA-F]{64}\b/.test(String(v || "")); }
function errText(e) {
  const d = e && e.data;
  if (d && Array.isArray(d.reasons) && d.reasons.length) {
    return (d.error || "Zapísanie zlyhalo") + ": " + d.reasons.map((r) => {
      if (typeof r === "string") return r;
      const pol = POLICY_TEXT[r.field] || POLICY_TEXT[r.code];
      if (pol) return pol;
      return `${r.account || r.leg || ""} ${r.field || ""} vyžaduje ${r.required ?? "?"} (zostáva ${r.remaining ?? "?"})`;
    }).join("; ");
  }
  return (d && (d.error || d.message)) || (e && e.message) || "Zapísanie zlyhalo";
}

function showUnknownRetry(payload) {
  const b = $("#banner"); if (!b) return;
  b.hidden = false;
  b.innerHTML = `Odpoveď sa stratila — výsledok nie je známy. <button type="button" class="btn" id="unknown-retry-btn" data-action="unknown-retry">Skontrolovať / zopakovať s rovnakým ID (${esc(payload.request_id)})</button> <button type="button" class="btn" id="unknown-dismiss-btn" data-action="unknown-dismiss">Zavrieť (ID zostáva uložené)</button>`;
  announce(b.textContent);
}
function hideUnknownRetry() { const x = $("#unknown-retry-btn"); if (x) { const b = $("#banner"); if (b) b.hidden = true; } }
const AUTHORITY_ACTIONS = new Set(["select","quote","reserve","prepare","ready","continuation","intent"]);
async function sendCommand(action, data, { title, summaryRows, accounts, expectedOverride = null, extraHtml = "", extraValid = null, applyExtra = null, untilUs = null } = {}) {
  const optsUntilUs = untilUs;
  if (!S.key || S.busy) return null;
  if (S.view === "operation" && S.compareBlocked && action !== "stop") return showCompare();
  if (S.pollStale && AUTHORITY_ACTIONS.has(action)) return banner("Pred pokračovaním obnov stav operácie.", "bad");
  const generation = S.generation;
  const viewSeq = S.view === "tickets" ? S.renderSeq : null;
  clearIntent();
  S.busy = true;
  // #1: expected sa SNÍMKA pred potvrdením — presne verzie ukázané v dialógu (applyExtra nesmie meniť expected identity;
  // pri stop/resume applyExtra nastaví len reason, expected ostáva správny).
  const snapshotExpected = expectedFor(action, { ...data, accounts: accounts || data.accounts }, expectedOverride);
  let confirmedOk = false;
  try {
    const bodyHtml = kvHtml(summaryRows || [["Akcia", esc(action)]]) + extraHtml +
      `<p class="hint">Po potvrdení sa zapíše len kniha BetTrackera. Stávkovke sa nič neodošle.</p>`;
    confirmedOk = await askConfirm(title || "Potvrdiť zápis", bodyHtml, { extraValid });
  } finally { if (!confirmedOk) S.busy = false; }
  if (!confirmedOk) { announce("Zrušené bez zápisu."); return null; }
  if (applyExtra) data = applyExtra(data);
  const request_id = uuidv4();
  const payload = { request_id, action, confirmed: true, expected: snapshotExpected, data };
  let res = null, netErr = null;
  // intent timeout capped to proof deadline when caller supplies untilUs
  let postOpts = {};
  if (Number.isSafeInteger(optsUntilUs)) { const leftMs = Math.floor((optsUntilUs - Date.now() * 1000) / 1000); if (leftMs <= 0) { S.busy = false; banner("Platnosť dôkazu vypršala — pokyn sa neodošle. Vyžiadaj nový dôkaz.", "bad"); return null; } postOpts.timeoutMs = Math.min(30000, leftMs); }
  try { res = await apiPost("/command", payload, postOpts); } catch (e) { netErr = e; }
  if (generation !== S.generation) return null;
  S.busy = false;
  const page = viewSeq === S.renderSeq && ticketPages.get($("#ticket-filters"));
  if (page && (!res || res.status === 200 || res.status === 409)) page.pending = null;
  if (res && res.status === 200 && res.data) {
    legacyRecorded(action, viewSeq);
    noteVersions(res.data.versions);
    if (AUTHORITY_ACTIONS.has(action)) notePolicy(policyOf(res.data, null));
    announce("Zapísané.");
    return res.data;
  }
  if (res && res.status === 409 && res.data && res.data.error === "stale_version") {
    await staleVersion(action, data.ticket, viewSeq);
    return null;
  }
  if (res && res.status === 401 || res && res.status === 403) { lock("Oprávnenie bolo odmietnuté. Zadaj kľúč znova."); return null; }
  if (netErr || !res) {
    S.lastUnknown = { request_id, action, payload, untilUs: optsUntilUs };
    banner("Odpoveď sa stratila — výsledok zápisu nie je známy. NIKDY neposielaj nové ID. Použi tlačidlo nižšie (rovnaké ID) alebo najprv skontroluj stav príkazu.", "bad");
    showUnknownRetry(payload);
    try {
      const saved = await apiGet("/command", { query: { request_id } });
      if (saved && (saved.request_id === request_id || saved.duplicate !== undefined || saved.state)) {
        legacyRecorded(action, viewSeq);
        S.lastUnknown = null; hideUnknownRetry();
        noteVersions(saved.versions);
        if (AUTHORITY_ACTIONS.has(action)) {
          // Stratená odpoveď autorizačného gesta: NIKDY nevracaj saved volajúcemu (žiadne go-ahead).
          // Obnov stav a vráť null — bezpečný opätovný krok vyžaduje nové potvrdenie.
          banner("Odpoveď sa stratila, ale príkaz je zapísaný. Obnovujem aktuálny stav — žiadne automatické pokračovanie (treba nové potvrdenie, ak je krok stále povolený).", "ok");
          await reloadPreservingDraft();
          return null;
        }
        banner("Príkaz bol zapísaný (načítané zo záznamu príkazu). Obnovujem aktuálny stav.", "ok");
        await reloadPreservingDraft();
        return saved;
      }
    } catch { /* príkaz sa nenačítal – necháme varovanie a retry ovládanie */ }
    return null;
  }
  S.lastUnknown = null; hideUnknownRetry();
  if (AUTHORITY_ACTIONS.has(action) && res.data) {
    const p = policyOf({ reasons: res.data.reasons, detail: res.data.detail }, null);
    if (p && p.blocks.length) { notePolicy(p); await reloadPreservingDraft(); return null; }
  }
  const e = new Error(errText({ data: res.data })); e.status = res.status; e.data = res.data;
  banner("Zapísanie zlyhalo: " + errText(e), "bad");
  return null;
}

/* ---------- draft zachovanie pri stale/reload ---------- */
async function staleVersion(action, ticket, viewSeq) {
  const notice = "Verzia sa medzitým zmenila. Nič sa nezapísalo. ";
  if (viewSeq !== (S.view === "tickets" ? S.renderSeq : null)) {
    banner(notice + "Pred ďalším potvrdením skontroluj aktuálny stav.", "bad");
    return;
  }
  if (S.view === "tickets") {
    const legacy = action === "legacy_confirm" || action === "legacy_exclude";
    banner(notice + (legacy
      ? "Ak je tiket stále na overenie, načítaj jeho stranu, skontroluj vstup podľa aktuálnych údajov a znova ho potvrď."
      : "Skontroluj obnovené údaje a rozpracované vstupy pred ďalším potvrdením."), "bad");
    // Vždy prenes zhodné viditeľné polia. Na ďalšiu stranu čaká iba odmietnutý legacy formulár.
    await reloadPreservingDraft(legacy ? { ticket, action } : {});
    return;
  }
  banner("Verzia sa medzitým zmenila (iná karta alebo skutočnosť). Nič sa nezapísalo. Údaje sa načítajú znova; tvoj rozpracovaný vstup sa zachová, skontroluj ho a odošli znova.", "bad");
  await reloadPreservingDraft();
}

function captureDraft() {
  const draft = {};
  $$("#view [data-edited]").forEach((el) => {
    if (el.closest("#legacy-slot")) return; // Samotné ID na overenie identity tiketu nestačí.
    if (el.id && el.type !== "password") draft[el.id] = el.type === "checkbox" ? el.checked : el.value;
  });
  return draft;
}
function restoreDraft(draft) {
  for (const [id, v] of Object.entries(draft || {})) {
    const el = document.getElementById(id); if (!el) continue;
    if (el.type === "checkbox") el.checked = !!v; else if (el.value !== v) el.value = v;
    el.dataset.edited = "1";
  }
}
async function reloadPreservingDraft(ticketConflict = null) {
  const draft = captureDraft();
  const generation = S.generation, seq = S.renderSeq + 1, view = S.view;
  await renderView(true, ticketConflict);
  if (S.key && generation === S.generation && seq === S.renderSeq && view === S.view) restoreDraft(draft);
}

/* ---------- zamknutie / odomknutie ---------- */
function wipeFinancialState() {
  S.generation++;
  discardTicketPage();
  stopPolling();
  clearTimeout(S.idleTimer); S.idleTimer = null;
  S.pollInFlight = false; S.pollStale = false;
  S.overview = null; S.accounts = new Map(); S.reconcileResults.clear();
  S.op = null; S.opId = null; S.ticket = null; S.audit = null; S.report = null; S.daily = null; S.dailyError = null; S.policyWarnings = null; S.policyBlocks = null;
  S.versions = { control: 0, op: null, ticket: null, accounts: {} };
  S.prefillPair = null; S.pendingSelect = null;
  S.ticketItems = null; S.ticketCursor = null; S.ticketAsOf = null;
  S.opsItems = null; S.opsCursor = null; S.opsAsOf = null;
  S.auditItems = null; S.auditCursor = null; S.auditAsOf = null;
  S.reportQuery = null; S.busy = false;
  S.lastUnknown = null; S.compareBlocked = false; S.pollStale = false;
  resetProState();
  const v = $("#view"); if (v) v.innerHTML = "";
  const b = $("#banner"); if (b) { b.hidden = true; b.textContent = ""; }
  confirmOpenerEl = null;
  const ov = $("#confirm-overlay"); if (ov && !ov.hidden) closeConfirm(false, { restoreFocus: false });
  const cb = $("#confirm-body"); if (cb) cb.innerHTML = "";
  const ct = $("#confirm-title"); if (ct) ct.textContent = "";
  const lv = $("#live"); if (lv) lv.textContent = "";
  const nm = $("#mainnav"); if (nm) $$("#mainnav [data-view]").forEach((x) => x.removeAttribute("aria-current"));
}
function lock(msg) {
  S.key = null;
  wipeFinancialState();
  $("#key-input").value = "";
  $("#appshell").hidden = true; $("#lockscreen").hidden = false;
  $("#stop-btn").disabled = true; $("#lock-btn").disabled = true;
  $("#stop-badge").textContent = "STOP: zamknuté";
  const bmb = $("#backup-meta-badge");
  if (bmb) { bmb.hidden = true; bmb.textContent = ""; bmb.className = "tag bt-meta-pill"; }
  banner("");
  const le = $("#lock-error");
  if (msg) { le.hidden = false; le.textContent = msg; } else le.hidden = true;
  $("#key-input").focus();
}
function armIdle() {
  clearTimeout(S.idleTimer);
  S.idleTimer = setTimeout(() => lock("Relácia sa po 10 minútach nečinnosti zamkla. Zadaj kľúč znova."), 10 * 60 * 1000);
}
["pointerdown", "keydown"].forEach((t) => document.addEventListener(t, () => { if (S.key) armIdle(); }, { passive: true }));
if (!hudDemo) window.addEventListener("pagehide", () => lock());
$("#lock-btn").addEventListener("click", () => lock("Zamknuté."));

$("#unlock-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = $("#key-input");
  const candidate = input.value.trim().toLowerCase();
  input.value = "";
  if (!/^[0-9a-f]{64}$/.test(candidate)) {
    const le = $("#lock-error"); le.hidden = false; le.textContent = "Kľúč musí mať presne 64 hex znakov."; return;
  }
  S.key = candidate;
  try {
    await loadOverview();
  } catch (err) {
    S.key = null;
    const le = $("#lock-error"); le.hidden = false;
    le.textContent = err.status === 401 || err.status === 403
      ? "Kľúč bol odmietnutý." : "BetTracker sa nepodarilo odomknúť: " + err.message;
    return;
  }
  $("#lockscreen").hidden = true; $("#appshell").hidden = false;
  $("#lock-btn").disabled = false;
  armIdle();
  await renderView(true);
  announce("Odomknuté.");
});

/* ---------- overview ---------- */
async function loadOverview(ticketSeq = null) {
  const ov = await apiGet("/overview");
  if (ticketSeq !== null && (ticketSeq !== S.renderSeq || S.view !== "tickets")) return;
  S.overview = ov;
  if (Number.isSafeInteger(ov.control)) S.versions.control = ov.control;
  S.accounts = new Map();
  for (const a of ov.accounts || []) {
    S.accounts.set(a.id, a);
    if (Number.isSafeInteger(a.version)) S.versions.accounts[a.id] = a.version;
  }
  const stopped = !!ov.stopped;
  const badge = $("#stop-badge");
  badge.textContent = stopped ? "STOP: BetTracker je zastavený" : "Evidencia beží";
  badge.className = "tag " + (stopped ? "badge-stopped" : "ok");
  $("#stop-btn").disabled = !S.key;
  $("#stop-btn").textContent = stopped ? "Obnoviť BetTracker" : "Zastaviť BetTracker (STOP)";
  $("#stop-btn").dataset.action = stopped ? "resume" : "stop";
  updateBackupHeaderBadge(ov);
  return ov;
}
function canFinancial() { return !!S.key && S.overview && !S.overview.stopped; }
const OP_LIFECYCLE_ACTIONS = new Set(["select", "quote", "reserve", "prepare", "prepared", "prepare_failed", "ready", "continuation", "intent", "submitted", "accept", "reject", "unknown", "not_submitted", "decision", "credit", "resolve_review", "close"]);
function actionAllowed(action) {
  // Op-lifecycle gating platí LEN na operation viewe (S.view==="operation"). Mimo neho nikdy.
  if (S.view === "operation" && S.op && Array.isArray(S.op.allowed_actions) && OP_LIFECYCLE_ACTIONS.has(action)) {
    return S.op.allowed_actions.includes(action);
  }
  if (action === "stop") return true;
  if (S.overview && S.overview.stopped) {
    return ["accept", "reject", "unknown", "submitted", "decision", "credit", "cash", "reconcile", "adjust", "account_status", "policy", "correct", "resolve_review", "record_external", "not_submitted", "legacy_confirm", "legacy_exclude", "resume"].includes(action);
  }
  return true;
}
function disAttr(action) { return actionAllowed(action) ? "" : "disabled"; }

/* ---------- malé komponenty formulárov ---------- */
function acctOf(id) { return S.accounts.get(id) || null; }
function acctLabel(id) { const a = acctOf(id); return a ? `${a.book} · ${a.alias} (${a.currency})` : String(id || "—"); }
function moneyGroup(id, label, scaleHint, { required = true, value = "" } = {}) {
  return `<div class="field"><label for="${id}">${label} <span class="dim">(v mene účtu${scaleHint ? ", " + esc(scaleHint) : ""})</span></label>
    <input id="${id}" name="${id}" type="text" inputmode="decimal" autocomplete="off" ${required ? "required" : ""} value="${esc(value)}"
      aria-describedby="${id}-hint"><span class="hint" id="${id}-hint">Napr. 47,60 — presne, bez zaokrúhlenia navyše.</span></div>`;
}
function evidenceFields(prefix, { types, defaultType, required = true } = {}) {
  const opts = (types || [["operator_receipt", "Doklad tiketu (číslo/reference)"], ["account_history", "História účtu"],
    ["support", "Potvrdenie podpory"], ["operator_attestation", "Vlastné zistenie obsluhy"], ["account_statement", "Výpis účtu"], ["helper_observation", "Pozorovanie pomocníka"], ["legacy", "Legacy doklad"]])
    .map(([v, t]) => `<option value="${v}"${v === defaultType ? " selected" : ""}>${t}</option>`).join("");
  return `<div class="field"><label for="${prefix}-type">Druh dokladu</label>
      <select id="${prefix}-type" name="${prefix}-type">${opts}</select></div>
    <div class="field"><label for="${prefix}-ref">Referencia dokladu ${required ? "" : "(nepovinné)"}</label>
      <input id="${prefix}-ref" name="${prefix}-ref" type="text" autocomplete="off" ${required ? "required" : ""} maxlength="200"
        aria-describedby="${prefix}-ref-hint"><span class="hint" id="${prefix}-ref-hint">Číslo tiketu/podania, ktoré doklad spája s týmto tiketom.</span></div>
    ${datetimeField(prefix + "-at", "Čas dokladu")}
    <div class="field"><label for="${prefix}-sha">SHA-256 dokladu (nepovinné)</label>
      <input id="${prefix}-sha" name="${prefix}-sha" type="text" autocomplete="off" pattern="[0-9a-fA-F]{64}" maxlength="64"></div>`;
}
function readEvidence(prefix) {
  const type = $("#" + prefix + "-type")?.value;
  const reference = ($("#" + prefix + "-ref")?.value || "").trim();
  const at_us = dt(prefix + "-at");
  const sha = ($("#" + prefix + "-sha")?.value || "").trim().toLowerCase();
  const ev = { type, reference, at_us };
  if (sha) ev.sha256 = sha;
  return ev;
}
function evSummary(ev) { return ev ? `${esc(ev.type || "?")} · ref. ${esc(ev.reference || "—")} · ${esc(fmtUs(ev.at_us))}` : "—"; }
function datetimeField(id, label, { optional = false } = {}) {
  const val = optional ? "" : localInputValue();
  return `<div class="field"><label for="${id}">${label}</label><input id="${id}" name="${id}" type="datetime-local" step="1" value="${val}" ${optional ? 'data-optional="1"' : ""}></div>
    ${offsetChoiceHtml(id + "-offset", "Posun pri opakovanej hodine")}`;
}
function accountSelect(id, label, { preselect = "", anyBook = true } = {}) {
  const opts = [...S.accounts.values()]
    .filter((a) => anyBook || !preselect)
    .map((a) => `<option value="${esc(a.id)}"${String(a.id) === String(preselect) ? " selected" : ""}>${esc(acctLabel(a.id))}${a.status && a.status !== "active" ? " — " + esc(a.status) : ""}</option>`).join("");
  return `<div class="field"><label for="${id}">${label}</label><select id="${id}" name="${id}" data-account-version>${opts || '<option value="">(žiadne konto)</option>'}</select></div>`;
}
function bookSelect(id, label, preselect = "") {
  return `<div class="field"><label for="${id}">${label}</label><select id="${id}" name="${id}">${BOOKS.map((k) => `<option value="${esc(k)}"${k === preselect ? " selected" : ""}>${esc(bookLabel(k))}</option>`).join("")}<option value="">Iná…</option></select></div>`;
}

/* ---------- AUTO blokátory a zdravie účtu (§9–10: pomocník UI, nie garancia) ---------- */
function autoBlockers() {
  const out = ["Každú stávku podávaš ručne. Pomocník iba otvorí výber.",
    "Po prijatí nepočítame s právom na storno. Vratku zapíš až podľa dokladu."];
  const labels = {no_provider_permit: "chýba súhlas poskytovateľa", no_idempotency: "nie je zaručená ochrana pred dvojitým podaním",
    no_receipt_lookup: "nie je zaručené spätné dohľadanie dokladu"};
  for (const a of S.accounts.values()) {
    const bl = [];
    for (const code of a.auto_blockers || []) if (code !== "manual_only") bl.push(labels[code] || code);
    if (a.rules && a.rules.payout_verified !== true) bl.push("neoverené vyplácanie (payout_verified)");
    if (a.status && a.status !== "active") bl.push("stav účtu: " + a.status);
    if (Array.isArray(a.reasons) && a.reasons.length) bl.push(a.reasons.map((r) => typeof r === "string" ? r : `${r.field || "?"}: vyžaduje ${r.required ?? "?"} (zostáva ${r.remaining ?? "?"})`).join(", "));
    if (a.health && a.health.blocked) bl.push("riziko limitu zisku (gubbing) blokuje účet");
    if (a.health && a.health.needs_review) bl.push("riziko limitu zisku (gubbing) vyžaduje revíziu");
    if (a.cancellation === "unconfirmed") bl.push("storno nepotvrdené");
    if (bl.length) out.push(`${acctLabel(a.id)}: ${bl.join("; ")}.`);
  }
  return out;
}
function healthHtml(a) {
  const h = a.health;
  if (!h) return `<span class="dim">bez vyhodnotenia limitu zisku (gubbing)</span>`;
  const bits = [];
  const label = h.semantic_label || "Riziko limitu zisku / obmedzenia (gubbing) — sleduje kladný zisk, nie stratu bankrollu";
  bits.push(`<span class="tag ${h.triggered ? "warn" : "rs"}">${esc(label)}</span>`);
  const money = n => fmtMinor(n, a.currency, a.scale);
  for (const w of [...(h.weeks || []), h.month].filter(Boolean)) {
    const active = w.active_us == null ? "nemerané" : `${(w.active_us / 3.6e9).toFixed(1)} h`;
    bits.push(`<b>${w === h.month ? "Mesiac" : "Týždeň"} od ${fmtUs(w.from).slice(0,10)}</b> · obrat ${money(w.turnover)}, P/L ${money(w.pnl)}, ROI ${w.roi_bp == null ? "—" : (w.roi_bp / 100).toFixed(2) + " %"}` +
      `<br>Vzorka ${w.samples}: prijaté ${w.accepted}, zamietnuté ${w.rejected}, neisté ${w.unknown}. Aktívne: ${active}. Zmeny pravidiel: ${w.policy_changes}, stavu: ${w.status_changes}.${w.triggered ? " <b>Dosiahnutý prah zisku (gubbing).</b>" : ""}`);
  }
  if (h.action) bits.push(`akcia pri prahu zisku: ${esc(h.action)}`);
  if (h.triggered) bits.push("prah kladného zisku (riziko limitovania) spustený");
  if (h.needs_review) bits.push("vyžaduje revíziu limitu zisku");
  if (h.blocked) bits.push("účet blokovaný do vyjasnenia limitu zisku");
  return bits.length ? bits.join("<br>") : `<span class="dim">bez údajov</span>`;
}
function balanceAgeWarn(a) {
  const maxS = a.rules && a.rules.max_balance_age_s;
  if (!Number.isSafeInteger(maxS) || !Number.isSafeInteger(a.reconciled_us)) return "";
  const nowUs = (S.overview && Number.isSafeInteger(S.overview.as_of_us)) ? S.overview.as_of_us : Date.now() * 1000;
  const ageS = Math.round((nowUs - a.reconciled_us) / 1e6);
  return ageS > maxS ? ` <span class="tag bad" title="Zostatok je starší než max_balance_age_s — nový plán sa nepovolí.">výpis starý ${Math.round(ageS / 3600)} h</span>` : "";
}

/* ---------- pohľady ---------- */
const viewEl = () => $("#view");

/* ---------- denný prehľad a policy (Ledger /daily + detail.policy) ---------- */
function policyOf(r, o) {
  const detail = r?.detail || o?.detail || {};
  const blocks = (r?.reasons || []).filter(x => x && /^(policy_|same_direction_)/.test(x.field || x.code || x)).map(policyItem);
  const warnings = [
    ...(detail.policy_warnings || []),
    ...((o?.plans || []).flatMap(p => (p?.rules?.policy_warnings || []))),
  ].map(policyItem).filter(Boolean);
  const seen = new Set();
  const uniqWarnings = warnings.filter(w => { const k = w.field + ":" + w.ticket; if (seen.has(k)) return false; seen.add(k); return true; });
  return blocks.length || uniqWarnings.length ? { blocks, warnings: uniqWarnings } : null;
}
function policyItem(x) {
  if (!x) return null;
  if (typeof x === "string") return { field: x, code: x, ticket: "", message: "" };
  const field = String(x.field || x.code || "");
  return field ? {
    field,
    code: String(x.code || x.field || ""),
    ticket: String(x.ticket || x.account || x.op || x.pair || ""),
    message: typeof x.message === "string" ? x.message : "",
  } : null;
}
const POLICY_TEXT = {
  policy_two_only: "Povolené sú len dvojnohé operácie.",
  policy_leg_limit: "Prekročený maximálny vklad na jednu nohu.",
  policy_total_stake: "Prekročený celkový vklad príležitosti.",
  policy_stake_unknown: "Vklad nemožno overiť v eurách.",
  same_direction_disjoint_books: "Rovnaký zápas v inej kancelárii — over súbeh smerov.",
  policy_hours: "Mimo povolených hodín (okno start–end).",
  policy_daily_limit: "Pre všetky nohy nezostáva dosť tiketov v dennom limite.",
  policy_daily_cap: "Prekročený denný obrat.",
  policy_spacing: "Príliš skoro po poslednej asistovanej operácii (odstup).",
  same_direction_opposite: "Blokované: opačný smer na tej istej udalosti.",
  same_direction_unknown: "Smer sa nedá overiť (neznámy) — skontroluj smer ručne pred ďalšou expozíciou.",
  policy_pair_double_no_storno_warn: "Rizikový pár bez online storna na oboch stranách (zvýšené riziko nehedgovanej expozície).",
  policy_pair_double_no_storno_block: "Blokované: pár bez online storna na oboch stranách (opt-in blok v pravidlách).",
  policy_pair_blocked: "Blokované: pár je na zozname blokovaných párov.",
  policy_pair_warn: "Upozornenie na rizikový pár podľa pravidiel exekúcie.",
  policy_latency_soft_warn: "Potvrdený kurz sa spomaľuje (> 10 s) — sledujte zmenu kurzu alebo znova overte.",
  policy_latency_hard_warn: "Potvrdenie vypršalo (> 15 s) — nutná nová kontrola kurzu pred podaním.",
};
function policyText(p) { return p.message || POLICY_TEXT[p.field] || POLICY_TEXT[p.code] || p.field || p.code || "Policy"; }
function notePolicy(p) {
  if (!p) { clearPolicy(); return; }
  S.policyWarnings = p.warnings && p.warnings.length ? p.warnings : null;
  S.policyBlocks = p.blocks && p.blocks.length ? p.blocks : null;
}
function clearPolicy() { S.policyWarnings = null; S.policyBlocks = null; }
function policyHtml() {
  const w = S.policyWarnings || [], b = S.policyBlocks || [];
  if (!w.length && !b.length) return "";
  return `${b.length ? `<section class="card policy-alerts" role="alert"><h2>Blokované pravidlom</h2><ul>${b.map((p) => `<li>${esc(policyText(p))} <span class="mono dim">${esc(p.field)}</span></li>`).join("")}</ul></section>` : ""}`
    + `${w.length ? `<section class="card policy-alerts warn-card" role="alert"><h2>Upozornenia</h2><ul>${w.map((p) => `<li>${esc(policyText(p))}${p.ticket ? " (" + esc(p.ticket) + ")" : ""} <span class="mono dim">${esc(p.field)}</span></li>`).join("")}</ul></section>` : ""}`;
}
async function loadDaily() {
  try {
    const d = await apiGet("/daily");
    if (!S.key) return null;
    S.daily = d; S.dailyError = null;
    return d;
  } catch (e) {
    if (!S.key) return null;
    S.daily = null; S.dailyError = e && e.status === 503 ? "Denný prehľad nie je teraz dostupný (503)." : "Denný prehľad sa nepodarilo načítať: " + ((e && e.message) || e);
    return null;
  }
}
function eurFmt(v) { return v == null ? "—" : (Math.round(+v * 100) / 100).toLocaleString("sk-SK", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " €"; }
function eurMajorMinor(minor, scale) { return scale == null || minor == null ? null : minor / (10 ** scale); }
function dailyHtml() {
  if (S.dailyError) return `<section class="card daily-card" role="alert"><h2>Dnes</h2><p class="warn">${esc(S.dailyError)}</p></section>`;
  const d = S.daily;
  if (!d) return `<section class="card daily-card"><h2>Dnes</h2><p class="muted">Denný prehľad sa načítava…</p></section>`;
  const byCur = d.totals_by_currency || [];
  const eurRow = byCur.find((t) => String(t.currency || "").toUpperCase() === "EUR") || null;
  const rowFor = (t) => {
    const sc = t.scale ?? 2;
    const money = (n) => fmtMinor(n, t.currency, sc);
    const pct = t.roi_pct == null ? "—" : esc(t.roi_pct) + " %";
    return `<tr><td class="mono">${esc(t.currency)}</td><td class="num mono">${money(t.pnl_minor)}</td><td class="num mono">${pct}</td>
      <td class="num mono">${money(t.turnover_minor)}</td><td class="num mono">${money(t.net_turnover)}</td>
      <td class="num mono">${t.avg_stake_minor == null ? "—" : money(t.avg_stake_minor)}</td>
      <td class="num mono">${esc(t.accepted ?? "—")}</td><td class="num mono">${esc(t.rejected ?? "—")}</td><td class="num">${esc(t.cancelled_count ?? "—")}</td>
      <td class="num mono">${esc(t.unknown_count ?? "—")} (${money(t.unknown_volume_minor)})</td>
      <td class="num mono">${esc(t.open_count ?? "—")}</td><td class="num mono">${money(t.active_exposure_minor ?? t.open_stake_minor)}</td></tr>`;
  };
  const pv = d.placed_vs_limit || {};
  const limit = pv.limit == null ? "bez limitu" : String(pv.limit);
  const placed = pv.count == null ? "—" : `${pv.count}/${limit}`;
  const until = d.to_us ? deadline(d.to_us) : "";
  const pol = d.policy || {};
  const capVal = pol.daily_cap != null ? pol.daily_cap : ((pol.daily_cap_minor != null && eurRow) ? eurMajorMinor(pol.daily_cap_minor, eurRow.scale ?? 2) : null);
  const cap = capVal == null || +capVal === 0 ? "vypnutý" : eurFmt(capVal);
  const stakeVal = pol.stake != null ? pol.stake : pol.stake_eur;
  const unknown = Number(d.same_direction_unknown_count || 0) > 0
    ? `<p class="warn" role="alert"><span class="tag warn">smer neznámy</span> ${esc(d.same_direction_unknown_count)}× — smer sa nedá overiť, skontroluj ho ručne.</p>` : "";
  const rows = byCur.map(rowFor).join("");
  const eurLine = eurRow ? `<div class="daily-hero"><span>P/L dnes <b>${fmtMinor(eurRow.pnl_minor, "EUR", eurRow.scale ?? 2)}</b></span><span>ROI <b>${eurRow.roi_pct == null ? "—" : esc(eurRow.roi_pct) + " %"}</b></span><span>Obrat <b class="mono">${fmtMinor(eurRow.turnover_minor, "EUR", eurRow.scale ?? 2)}</b></span></div>` : `<p class="muted">Žiadne EUR riadky na dnes.</p>`;
  const dblAct = pol.double_no_storno_action === "block" ? "blokovať (opt-in)" : "upozorniť";
  const blkCount = Array.isArray(pol.blocked_pairs) ? pol.blocked_pairs.length : 0;
  const softSec = pol.latency_warn_soft_sec ?? 10;
  const hardSec = pol.latency_warn_hard_sec ?? 15;
  const riskLine = `<p class="hint">Riziko párov 2× bez online storna: ${esc(dblAct)}${blkCount ? ` · blokovaných párov ${esc(blkCount)}` : ""} · latencia varovanie &gt;${esc(softSec)} s / kritické &gt;${esc(hardSec)} s${pol.spacing ? ` · odstup ${esc(pol.spacing)} min` : ""}</p>`;
  return `<section class="card daily-card" aria-labelledby="daily-h">
    <div class="bt-head-row"><h2 id="daily-h">Dnes — ${esc(d.date || "")}</h2>
      <span class="hint">Deň ${esc(d.timezone || TZ)} · platné do ${until} · k seq ${esc(d.as_of_seq ?? "—")} · denná záloha ${d.backup_verified ? "overená" : "chýba/neoverená"}${d.stopped ? " · <span class=\"warn\">STOP</span>" : ""}</span></div>
    ${eurLine}
    <div class="daily-policy-box">
      <p>Očakávané ROI podľa najhoršieho výsledku schválených EUR plánov: <b>${d.expected_roi_pct == null ? '—' : esc(d.expected_roi_pct)+' %'}</b> (n=${esc(d.expected_n ?? 0)}). Realizované ROI je z vyúčtovaných vkladov.</p>
      <p>Prijaté tikety <b>${esc(placed)}</b>${pv.exceeded ? ' · <span class="tag bad">vyčerpané</span>' : ""} · denný strop ${esc(cap)} · vklad <b>${stakeVal == null ? "—" : esc(eurFmt(stakeVal))}</b> · na nohu <b>${pol.leg_limit ? esc(eurFmt(pol.leg_limit)) : "bez limitu"}</b> · len dvojnohé ${pol.two_only ? "áno" : "nie"} · hodiny <span class="mono">${esc(pol.start || "—")}–${esc(pol.end || "—")}</span></p>
      ${riskLine}
    </div>
    ${unknown}
    ${rows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Mena</th><th class="num">P/L</th><th class="num">ROI</th><th class="num">Obrat hrubý</th><th class="num">Obrat čistý</th><th class="num">Priem. vklad</th><th class="num">Prijaté</th><th class="num">Zamietnuté</th><th class="num">Storná</th><th class="num">Neznáme</th><th class="num">Otvorené</th><th class="num">Otvorená expozícia</th></tr>${rows}</table></div>` : ""}
    <p class="hint">Limity meníš v Classicu (Arbitráž → vklad / serverové nastavenia), nie tu. Položky v tabuľke sú za zvolený deň; otvorená expozícia je aktuálny stav.</p>
    <div class="row"><a class="btn sm" href="/classic#/arb">Nastavenia limitu v Classicu…</a> <button type="button" class="btn sm" data-action="refresh-overview">Načítať znova</button></div>
  </section>`;
}
async function renderView(force = false, ticketConflict = null) {
  if (!S.key) return;
  const mySeq = ++S.renderSeq;
  const v0 = S.view;
  const page = ticketPages.get($("#ticket-filters"));
  if (v0 !== "tickets") discardTicketPage();
  else if (page) {
    if (page.pending) banner("Tikety sa načítavajú od začiatku." + cancelPendingTicket(page), "bad");
    page.overviewSeq = mySeq;
    if (ticketConflict && $("#legacy-slot")) $("#legacy-slot").inert = true;
  }
  clearIntent();
  stopPolling();
  try { await loadOverview(v0 === "tickets" ? mySeq : null); } catch (e) {
    if (e.status === 401 || e.status === 403) return lock("Oprávnenie bolo odmietnuté. Zadaj kľúč znova.");
    if (mySeq !== S.renderSeq || !S.key || S.view !== v0) return;
    if (v0 !== "tickets" || !page) throw e;
    return ticketRefreshFailed(page, mySeq, ticketConflict);
  }
  if (mySeq !== S.renderSeq || !S.key || S.view !== v0) return;
  if (page) page.overviewSeq = null;
  const v = S.view;
  $$("#mainnav [data-view]").forEach((b) => {
    const on = b.dataset.view === v || (v === "operation" && b.dataset.view === "operations");
    if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  if (v !== "operation") { S.compareBlocked = S.pollStale = false; S.prefillPair = S.op = null; S.opId = null; S.versions.op = null; S.versions.ticket = null; S.pro.opAttribution = null; clearPolicy(); }
  if (v === "overview") {
    clearPolicy();
    await Promise.all([loadDaily(), loadReadiness(), loadActions(), loadBankroll({ silent: true })]);
    if (mySeq !== S.renderSeq || !S.key || S.view !== "overview") return;
  }

  if (v === "overview") await renderOverview();
  else if (v === "bankroll") await renderBankroll();
  else if (v === "accounts") renderAccounts();
  else if (v === "statements") renderStatements();
  else if (v === "operations") await renderOperations();
  else if (v === "operation" && S.opId) { await Promise.all([loadOperation(S.opId), loadOpAttribution(S.opId)]); renderOperationDetail(); }
  else if (v === "tickets") await renderTickets(false, mySeq, ticketConflict);
  else if (v === "report") await renderReport();
  else if (v === "audit") await renderAuditPro();
  if (S.view === "operation") startPolling();
}

function renderOverview() {
  const ov = S.overview;
  const acctRows = [...S.accounts.values()].map((a) => `<tr>
    <td><b>${esc(a.book)}</b> · ${esc(a.alias)}</td><td class="mono">${esc(a.currency)} (mierka ${esc(a.scale)})</td>
    <td class="num mono">${fmtMinor(a.cash, a.currency, a.scale)}</td>
    <td class="num mono">${fmtMinor(a.held, a.currency, a.scale)}</td>
    <td class="num mono">${fmtMinor(a.open_cost, a.currency, a.scale)}</td>
    <td class="num mono">${fmtMinor(a.available, a.currency, a.scale)}</td>
    <td class="num mono">${fmtMinor(a.max_minor, a.currency, a.scale)}</td>
    <td>${esc(a.status || "?")}${balanceAgeWarn(a)}</td>
    <td>${a.reconciled_us ? fmtUs(a.reconciled_us) : "—"}</td></tr>`).join("");
  const totals = (ov.totals_by_currency || []).map((t) =>
    `<h3>${esc(t.currency)}</h3><dl class="balances">${[["Hotovosť", t.cash], ["Viazané", t.held],
      ["Otvorené vklady", t.open_cost], ["Dostupné", t.available], ["Kapitál", t.capital]]
      .map(([label, amount]) => `<dt>${label}</dt><dd class="num">${fmtMinor(amount, t.currency, t.scale)}</dd>`).join("")}</dl>`).join("");
  const intake = S.pendingSelect && !S.pendingSelect.invalid ? intakeHtml() : S.pendingSelect && S.pendingSelect.invalid
    ? `<section class="card" role="alert"><h2>Neplatný podklad z Classicu</h2><p>Fragment v adrese sa nepodarilo rozpoznať ako verejnú ponuku. Otvorený je prehľad; nič sa nevyhodnocovalo.</p></section>` : "";
  viewEl().innerHTML = `
    ${intake}
    ${policyHtml()}
    ${actionCenterHtml(ov)}
    ${readinessCenterHtml(ov)}
    ${bankrollSummaryStripHtml()}
    <div class="ov-duo-grid">
      ${dailyHtml()}
      <div class="ov-side-stack">
        <section class="card"><h2>Kapitál podľa meny</h2>
          ${totals || `<p class="muted">Zatiaľ žiadne kontá.</p>`}
          <p class="hint">Stav k seq ${esc(ov.last_seq ?? "—")} · ${ov.as_of_us ? fmtUs(ov.as_of_us) : ""}</p></section>
        <section class="card"><h2>Ručné podanie</h2>
          <ul class="ov-blockers">${autoBlockers().map((b) => `<li>${esc(b)}</li>`).join("")}</ul></section>
      </div>
    </div>
    <section class="card"><h2>Kontá – peniaze a limity</h2>
      ${acctRows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Konto</th><th>Mena</th><th class="num">C hotovosť</th><th class="num">H viazané</th><th class="num">O otvorené</th><th class="num">Dostupné</th><th class="num">Možné nové</th><th>Stav</th><th>Výpis</th></tr>${acctRows}</table></div>` : `<p class="muted">Žiadne konto. Založ ho v „Kontá a pravidlá“.</p>`}
    </section>
    <section class="card" id="external-slot" hidden><h2>Externý tiket mimo workflow</h2><div id="external-form-slot"></div></section>
    <section class="card" id="resume-slot" hidden><h2>Obnoviť BetTracker</h2>
      <form class="fin" id="form-resume"><div class="field"><label for="resume-reason">Dôvod obnovenia (povinný)</label>
      <textarea id="resume-reason" required maxlength="500"></textarea></div>
      <div class="row"><button type="submit" class="btn primary" ${disAttr("resume")}>Obnoviť sledovaním oprávnenia</button></div>
      <p class="hint">Obnova vyžaduje aktuálnu verziu a nové potvrdenie. Stránky stávkoviek obnovení neovplyvní.</p></form></section>`;
  const resumeForm = $("#form-resume");
  if (resumeForm) resumeForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const reason = $("#resume-reason").value.trim(); if (!reason) return;
    const r = await sendCommand("resume", { reason }, { title: "Obnoviť BetTracker", summaryRows: [["Akcia", "resume"], ["Dôvod", esc(reason)]] });
    if (r) { banner("BetTracker obnovený.", "ok"); await renderView(true); }
  });
  $$("#view [data-goto-accounts]").forEach((el) => el.addEventListener("click", (e) => {
    e.preventDefault();
    S.view = "accounts";
    renderView(true);
  }));
}

function intakeLegsOk(p) {
  if (!p || p.invalid || !hudLeg(p) && p.index != null) return false;
  if (!Array.isArray(p.legs) || p.legs.length < 2 || p.legs.length > 4) return false;
  return p.legs.every((l) => Array.isArray(l) && l.length === 12 && (typeof l[6] === "number" && l[6] > 1));
}
function intakeHtml() {
  const p = S.pendingSelect;
  const evNames = [...new Set(p.legs.map((l) => l[7]).filter(Boolean))];
  const books = [...new Set(p.legs.map((l) => l[0]).filter(Boolean))];
  const leg = hudLeg(p);
  const rows = p.legs.map((l, i) => `<tr${i === p.index ? ' aria-current="true" class="hud-selected-row"' : ""}><td>${i + 1}</td><td>${esc(legText(l, i))}</td><td>${i === p.index ? '<span class="tag rs">vybraná noha</span>' : ""}</td></tr>`).join("");
  const stale = hudStale(p);
  const selected = leg ? `<section class="card" aria-labelledby="hud-h"><h2 id="hud-h">Vybraná noha z HUD (${p.index + 1}/${p.legs.length})</h2>
    <p><b>${esc(legText(leg, p.index))}</b></p>
    ${stale ? `<p class="warn" role="alert">Podklad je starý alebo bez času epizódy Inspectora — ber ho len ako neoverený kontext, nie ako aktuálnu overenú ponuku. Nič z neho sa automaticky nepodáva ani nezapisuje.</p>` : ""}
    <p class="muted">Nohy: ${esc(books.join(", "))} · ${p.legs.length} nohy.</p>
    <div class="tbl-wrap"><table class="tbl"><tr><th>#</th><th>Noha</th><th></th></tr>${rows}</table></div>
    <div class="row"><button type="button" class="btn primary" data-action="hud-open-external" ${stale ? "disabled" : ""}>Zaevidovať vybranú nohu ručne…</button>
    <button type="button" class="btn" data-action="intake-dismiss">Zavrieť bez vyhodnotenia</button></div>
    <p class="hint">Otvorí len formulár manuálnej evidencie s predvyplnenými nefinančnými údajmi vybranej nohy. Prijatá suma ani prijatý kurz sa z podkladu nepreberajú; nič sa nezapíše bez tvojho potvrdenia.</p></section>` : "";
  return `${selected}<section class="card" aria-labelledby="intake-h"><h2 id="intake-h">Podklad z Classic karty (návrh, nedôveryhodný)</h2>
    <p>Rozpoznaná udalosť: <b>${esc(evNames.join(" · ") || p.key)}</b> · stávkovky: ${esc(books.join(", "))} · ${p.legs.length} nohy.</p>
    <p class="muted">Samotné otvorenie stránky nič nevyhodnocuje a nezapisuje. Až tlačidlo „Vyhodnotiť“ pošle návrh na server.${stale && !leg ? " Podklad nemá platný čas epizódy — vyhodnotenie je vypnuté." : ""}</p>
    <div class="row"><button type="button" class="btn primary" data-action="intake-evaluate" ${intakeLegsOk(S.pendingSelect) && !stale ? "" : "disabled"}>Vyhodnotiť</button>
    <button type="button" class="btn" data-action="intake-dismiss">Zavrieť bez vyhodnotenia</button></div></section>`;
}

function reconcileBannerHtml(a, rec) {
  if (!rec) return "";
  const sc = Number.isInteger(a.scale) ? a.scale : 2;
  return `<div class="banner ${rec.difference_minor ? "warn" : "ok"}" role="status">
    <b>Porovnanie zapísané.</b> Výpis ${fmtMinor(rec.statement_minor, a.currency, sc)} · evidovaná C ${fmtMinor(rec.bookC, a.currency, sc)} ·
    rozdiel ${rec.difference_minor != null ? fmtMinor(rec.difference_minor, a.currency, sc) : "—"} ·
    review <span class="mono">${esc(rec.rev || "—")}</span>${rec.rev ? ` · <button type="button" class="btn" data-action="adj-prefill" data-account="${esc(a.id)}" data-review="${esc(rec.rev)}" data-difference="${esc(rec.difference_minor ?? "")}">Vyplniť opravu</button>` : ""}</div>`;
}
function applyReconcileUi(a, rec) {
  if (!a || !rec) return;
  const acctId = a.id;
  const sc = Number.isInteger(a.scale) ? a.scale : 2;
  const slot = document.querySelector(`[data-reconcile-slot="${CSS.escape(acctId)}"]`);
  if (slot) slot.innerHTML = reconcileBannerHtml(a, rec);
  if (rec.rev) {
    const adj = document.getElementById("adj-review-" + acctId);
    if (adj) adj.value = String(rec.rev);
    const df = document.getElementById("adj-diff-" + acctId);
    if (df && rec.difference_minor != null) df.value = String(rec.difference_minor / (10 ** sc));
  }
  const pf = slot && slot.querySelector('[data-action="adj-prefill"]');
  if (pf) pf.addEventListener("click", () => {
    const rEl = document.getElementById("adj-review-" + acctId);
    const dEl = document.getElementById("adj-diff-" + acctId);
    if (rEl) rEl.value = pf.dataset.review || "";
    if (dEl && pf.dataset.difference !== undefined && pf.dataset.difference !== "") {
      dEl.value = String(Number(pf.dataset.difference) / (10 ** sc));
    }
    const det = rEl && rEl.closest("details");
    if (det) det.open = true;
    if (rEl) rEl.focus();
  });
}

function renderAccounts() {
  const ovAlerts = (S.overview && S.overview.alerts) || [];
  const alertsFor = (accId) => ovAlerts.filter((x) => x && String(x.account) === String(accId) && !x.op && !x.ticket);
  const reviewRows = (a) => {
    const rows = alertsFor(a.id).filter((x) => x.id && x.reason && !x.resolved_seq);
    if (!rows.length) return "";
    return `<div class="alert-list"><h3>Otvorené revízie konta</h3><div class="tbl-wrap"><table class="tbl">
      <tr><th>Dôvod</th><th class="mono">Review ID</th><th>Otvorené / vek</th><th>Do</th><th></th></tr>
      ${rows.map((x) => `<tr><td>${esc(x.reason)}</td><td class="mono">${esc(x.id)}</td>
        <td>${x.opened_seq != null ? "seq " + esc(x.opened_seq) : "—"} ${reviewAgeBadge(x, S.overview?.as_of_us)}</td>
        <td>${x.due_us ? fmtUs(x.due_us) : "—"}</td>
        <td><button type="button" class="btn" data-action="resolve-review-acct" data-review="${esc(x.id)}" data-account="${esc(a.id)}" ${disAttr("resolve_review")}>Vyriešiť…</button></td></tr>`).join("")}
    </table></div><div data-resolve-slot="${esc(a.id)}"></div></div>`;
  };
  const cards = [...S.accounts.values()].map((a) => `
  <section class="card" data-account-card="${esc(a.id)}">
    <h2>${esc(a.book)} · ${esc(a.alias)} <span class="tag ${a.status === "active" ? "ok" : "warn"}">${esc(a.status || "?")}</span>
      ${a.rules && a.rules.payout_verified === true ? '<span class="tag ok">vyplácanie overené</span>' : '<span class="tag bad">vyplácanie neoverené</span>'}${balanceAgeWarn(a)}</h2>
    <dl class="kv acct-kv">
      <dt>C hotovosť</dt><dd class="mono">${fmtMinor(a.cash, a.currency, a.scale)}</dd>
      <dt>H viazané</dt><dd class="mono">${fmtMinor(a.held, a.currency, a.scale)}${Object.entries(a.held_by_kind).map(([k,v]) => `<br>${esc(k)}: ${fmtMinor(v, a.currency, a.scale)}`).join("")}</dd>
      <dt>Obrat deň / týždeň</dt><dd>${fmtMinor(a.turnover_day,a.currency,a.scale)} / ${fmtMinor(a.turnover_week,a.currency,a.scale)}</dd>
      ${a.rules ? `<dt>Minimum + rezerva</dt><dd>${fmtMinor(a.rules.cash_floor,a.currency,a.scale)} + ${fmtMinor(a.rules.reserve_buffer,a.currency,a.scale)}</dd>` : ""}
      <dt>Zostáva po rezerváciách</dt><dd>${a.limits.map(l => {
        const name = {turnover_day:"Obrat dnes", turnover_week:"Obrat tento týždeň", budget_day:"Denný rozpočet", budget_week:"Týždenný rozpočet", stake_max:"Jeden tiket", available_after_floor:"Nad rezervou", exposure_max:"Otvorené riziko"}[l.field];
        return `${esc(name || l.field)}: ${fmtMinor(l.remaining,a.currency,a.scale)}${l.binding ? " (viažuci limit)" : ""}`;
      }).join("<br>") || "—"}</dd>
      <dt>O otvorené</dt><dd class="mono">${fmtMinor(a.open_cost, a.currency, a.scale)}</dd>
      <dt>Dostupné</dt><dd class="mono">${fmtMinor(a.available, a.currency, a.scale)}</dd>
      <dt>Možné nové maximum</dt><dd class="mono">${fmtMinor(a.max_minor, a.currency, a.scale)}</dd>
      <dt>Viažuci limit / obmedzenia</dt><dd>${esc(((a.reasons || []).map((r) => typeof r === "string" ? r : `${r.field}: vyžaduje ${r.required ?? "—"} (zostáva ${r.remaining ?? "—"})`)).join("; ") || "—")}</dd>
      <dt>Riziko limitu zisku (gubbing)</dt><dd>${healthHtml(a)}</dd>
      <dt>Výpis porovnaný</dt><dd>${a.reconciled_us ? fmtUs(a.reconciled_us) : "nikdy"}</dd>
      <dt>Rev pravidiel / verzia</dt><dd class="mono">${esc(a.rev ?? "—")} / ${esc(a.version ?? "—")}</dd>
    </dl>
    ${reviewRows(a)}
    <div data-reconcile-slot="${esc(a.id)}" aria-live="polite"></div>
    <details><summary>Hotovosť: vklad / výber / otvorenie</summary>
      <form class="fin" data-form="cash" data-account="${esc(a.id)}">
        <div class="field"><label for="cash-kind-${esc(a.id)}">Druh pohybu</label>
          <select id="cash-kind-${esc(a.id)}" name="kind"><option value="opening">Otvorenie účtu (počiatočný zostatok)</option><option value="deposit">Vklad</option><option value="withdrawal">Výber</option></select></div>
        ${moneyGroup("cash-amount-" + a.id, "Suma", a.currency)}
        ${datetimeField("cash-at-" + a.id, "Čas pohybu")}
        ${evidenceFields("cash-ev-" + a.id)}
        <div class="row"><button type="submit" class="btn primary" ${disAttr("cash")}>Zapísať pohyb</button></div>
      </form></details>
    <details${S.reconcileResults.get(a.id)?.rev ? " open" : ""}><summary>Porovnanie s výpisom (reconcile) a prípadná oprava</summary>
      <form class="fin" data-form="reconcile" data-account="${esc(a.id)}">
        ${moneyGroup("rec-stmt-" + a.id, "Zostatok podľa výpisu", a.currency + ", záporný povolený", { })}
        ${datetimeField("rec-at-" + a.id, "Čas, ku ktorému výpis platí")}
        <div class="field"><label for="rec-reason-${esc(a.id)}">Poznámka k porovnaniu</label><input id="rec-reason-${esc(a.id)}" type="text" maxlength="300"></div>
        ${evidenceFields("rec-ev-" + a.id)}
        <div class="row"><button type="submit" class="btn primary" ${disAttr("reconcile")}>Porovnať s C k danému času</button></div>
        <p class="hint">Porovnáva sa evidovaná hotovosť C k času výpisu, nie C−H. Prípadný rozdiel sa najprv ukáže ako návrh.</p>
      </form>
      <form class="fin" data-form="adjust" data-account="${esc(a.id)}">
        <div class="field"><label for="adj-review-${esc(a.id)}">ID revízie z porovnania (review)</label><input id="adj-review-${esc(a.id)}" type="text" autocomplete="off" maxlength="80"></div>
        ${moneyGroup("adj-diff-" + a.id, "Rozdiel na zaúčtovanie", a.currency + ", môže byť záporný")}
        <div class="field"><label for="adj-reason-${esc(a.id)}">Dôvod nehernej zmeny</label><input id="adj-reason-${esc(a.id)}" type="text" required maxlength="300"></div>
        ${evidenceFields("adj-ev-" + a.id)}
        <div class="row"><button type="submit" class="btn" ${disAttr("adjust")}>Zaúčtovať doložený rozdiel</button></div>
        <p class="hint">Len ak je vylúčený chýbajúci tiket. Kým chýba fakty, rozdiel sa nezaúčtováva.</p>
      </form></details>
    <details><summary>Pravidlá účtu (nová revízia)</summary>
      <form class="fin" data-form="policy" data-account="${esc(a.id)}">${rulesFormHtml(a)}</form></details>
    <details><summary>Stav účtu</summary>
      <form class="fin" data-form="account_status" data-account="${esc(a.id)}">
        <div class="field"><label for="st-sel-${esc(a.id)}">Nový stav</label>
          <select id="st-sel-${esc(a.id)}"><option value="active">aktívny</option><option value="paused">pozastavený</option><option value="restricted">obmedzený (len s doloženým dôvodom)</option><option value="reconcile">treba zosúladiť</option><option value="closed">uzavretý</option></select></div>
        <div class="field"><label for="st-reason-${esc(a.id)}">Dôvod</label><input id="st-reason-${esc(a.id)}" type="text" required maxlength="300"></div>
        ${evidenceFields("st-ev-" + a.id)}
        <div class="row"><button type="submit" class="btn" ${disAttr("account_status")}>Zapísať stav</button></div>
      </form></details>
  </section>`).join("");
  viewEl().innerHTML = `
    <section class="card"><h2>Nové konto</h2>
      <form class="fin" id="form-account">
        <div class="row2">${bookSelect("acc-book", "Stávkovka")}
        <div class="field"><label for="acc-alias">Pseudonym konta</label><input id="acc-alias" required maxlength="60" autocomplete="off">
          <span class="hint">Len tvoja značka účtu, nie číslo účtu ani prihlasovacie údaje.</span></div></div>
        <div class="row2">
          <div class="field"><label for="acc-currency">Mena (3 písmená)</label><input id="acc-currency" value="EUR" required maxlength="3" pattern="[A-Za-z]{3}"></div>
          <div class="field"><label for="acc-scale">Mierka meny (desatinné miesta)</label><input id="acc-scale" type="number" min="0" max="8" step="1" value="2" required></div>
        </div>
        <div class="row"><button type="submit" class="btn primary" ${disAttr("account")}>Založiť konto</button></div>
      </form></section>
    ${cards || '<section class="card"><p class="muted">Zatiaľ žiadne konto.</p></section>'}`;

  $("#form-account").addEventListener("submit", async (e) => {
    e.preventDefault();
    let book = $("#acc-book").value;
    if (!book) { banner("Vyber stávkovku alebo zadaj inú hodnotu do poľa nižšie.", "bad"); return; }
    const alias = $("#acc-alias").value.trim();
    const currency = $("#acc-currency").value.trim().toUpperCase();
    const scale = Number($("#acc-scale").value);
    if (!alias || !/^[A-Z]{3}$/.test(currency) || !Number.isInteger(scale) || scale < 0 || scale > 8) return;
    const r = await sendCommand("account", { book, alias, currency, scale }, {
      title: "Založiť konto", summaryRows: [["Stávkovka", esc(book)], ["Pseudonym", esc(alias)], ["Mena/mierka", currency + " / " + scale]] });
    if (r) { await renderView(true); }
  });

  $$("#view [data-form]").forEach((form) => form.addEventListener("submit", onAccountForm));
  for (const a of S.accounts.values()) applyReconcileUi(a, S.reconcileResults.get(a.id));
  $$("#view [data-action='resolve-review-acct']").forEach((btn) => btn.addEventListener("click", () => {
    const accId = btn.dataset.account;
    const revId = btn.dataset.review;
    const slot = document.querySelector(`[data-resolve-slot="${CSS.escape(accId)}"]`);
    if (!slot) return;
    slot.innerHTML = `<form class="fin" data-resolve-form="${esc(accId)}">
      <div class="field"><label>Dôvod vyriešenia review <span class="mono">${esc(revId)}</span></label>
        <input type="text" required maxlength="300" name="reason"></div>
      ${evidenceFields("rsv-" + accId)}
      <div class="row"><button type="submit" class="btn primary" ${disAttr("resolve_review")}>Vyriešiť revíziu</button></div></form>`;
    slot.querySelector("form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const reason = slot.querySelector('[name="reason"]').value.trim();
      const evd = readEvidence("rsv-" + accId);
      if (!reason) return;
      const r = await sendCommand("resolve_review", { review: revId, reason, evidence: evd }, {
        title: "Vyriešiť revíziu účtu",
        summaryRows: [["Review", esc(revId)], ["Konto", esc(acctLabel(accId))], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]] });
      if (r) {
        if (S.reconcileResults.get(accId)?.rev === revId) S.reconcileResults.delete(accId);
        await renderView(true);
      }
    });
  }));
}

const RULE_FIELDS = [
  ["turnover_day", "Denný obrat najviac", "minor", "Suma prijatých vkladov za deň (vrátane dnešných)."],
  ["turnover_week", "Týždenný obrat najviac", "minor", "Samostatný týždenný strop prijatého obratu, oddelený od budget_week."],
  ["stake_min", "Minimálny vklad", "minor", ""],
  ["stake_max", "Maximálny vklad", "minor", ""],
  ["step", "Krok vkladu (povinný)", "minor", "Vklady len ako násobky tohto kroku."],
  ["preferred_step", "Uprednostnený krok (mäkký)", "minor", "Len návrh alokácie, nie tvrdý limit."],
  ["exposure_max", "Otvorené riziko najviac (O+H)", "minor", ""],
  ["budget_day", "Rozpočet straty za deň", "minor", "Limit vrátane ešte možných strát, nie obrat."],
  ["budget_week", "Rozpočet straty za týždeň", "minor", ""],
  ["cash_floor", "Minimálna hotovosť", "minor", "Pod túto sumu sa nesmie siahnuť."],
  ["reserve_buffer", "Rezerva navyše", "minor", "Ďalšia rezerva nad cash_floor."],
  ["op_bankroll_bp", "Podiel operácie z bankrollu (bp)", "bp", "100 bp = 1 %. Rozsah 0–10000."],
  ["partial_loss_max", "Max. strata pri jedinej podanej nohe", "minor", "Hraničné pravidlo pre poradie §8."],
  ["odds_min", "Minimálny kurz", "odds", ""],
  ["odds_max", "Maximálny kurz", "odds", ""],
  ["max_balance_age_s", "Max. vek zostatku (sekundy)", "int", "Starší výpis zakazuje nový plán."],
  ["min_roi_bp", "Minimálne ROI (bp)", "bp", "100 bp = 1 %."],
  ["health_weeks", "Okno limitu zisku / gubbing (týždne, 1–52)", "weeks", "Počet ukončených týždňov (1–52) pre sledovanie kladného zisku (riziko obmedzenia účtu)."],
  ["profit_threshold", "Prah kladného zisku (riziko limitovania / gubbing)", "minor", "Sleduje kladný zisk na účte (gubbing riziko) — nie je to strata bankrollu."],
];
function weeksLabel(n) { return n === 1 ? "1 týždeň" : (n >= 2 && n <= 4 ? `${n} týždne` : `${n} týždňov`); }
function rulesFormHtml(a) {
  const r = a.rules || {};
  const sc = Number.isInteger(a.scale) ? a.scale : 2;
  const fields = RULE_FIELDS.map(([k, label, kind, hint]) => {
    const v = r[k];
    let val = "";
    if (kind === "minor" && Number.isSafeInteger(v)) val = String(v / (10 ** sc));
    else if (v != null) val = String(v);
    const input = kind === "weeks"
      ? `<select id="rule-${k}-${esc(a.id)}" name="${k}">${Array.from({ length: 52 }, (_, idx) => { const n = idx + 1; return `<option value="${n}"${String(v) === String(n) ? " selected" : ""}>${weeksLabel(n)}</option>`; }).join("")}</select>`
      : kind === "odds"
        ? `<input id="rule-${k}-${esc(a.id)}" name="${k}" type="text" inputmode="decimal" value="${esc(val)}" autocomplete="off">`
        : `<input id="rule-${k}-${esc(a.id)}" name="${k}" type="text" inputmode="decimal" value="${esc(val)}" autocomplete="off">`;
    return `<div class="field"><label for="rule-${k}-${esc(a.id)}">${label}</label>${input}${hint ? `<span class="hint">${esc(hint)}</span>` : ""}</div>`;
  }).join("");
  const ha = r.health_action || "report";
  return `${fields}
    <div class="field"><label for="rule-health_action-${esc(a.id)}">Akcia pri prekročení prahu zisku (gubbing)</label>
      <select id="rule-health_action-${esc(a.id)}" name="health_action">
        ${["report", "review", "pause"].map((o) => `<option value="${o}"${o === ha ? " selected" : ""}>${o === "report" ? "len výkaz" : o === "review" ? "otvoriť revíziu" : "pozastaviť účet"}</option>`).join("")}
      </select></div>
    <label class="check"><input type="checkbox" id="rule-payout_verified-${esc(a.id)}" name="payout_verified" ${r.payout_verified === true ? "checked" : ""}>
      Vyplácanie je overené: hotovosť bez skrytých poplatkov a potvrdené minimum (floor) — potvrdenie v dialógu nižšie.</label>
    <div class="row"><button type="submit" class="btn primary" ${disAttr("policy")}>Ukázať náhľad pred/po a zapísať pravidlá</button></div>
    <p class="hint">Nová revízia okamžite blokuje neodsúhlasené ďalšie kroky; rozbehnuté tikety nemení. Nulový finančný strop zakazuje použitie konta.</p>`;
}
function readRules(a, form) {
  const sc = Number.isInteger(a.scale) ? a.scale : 2;
  const rules = {};
  const diff = [];
  const old = a.rules || {};
  for (const [k, label, kind] of RULE_FIELDS) {
    const el = form.querySelector(`[name="${k}"]`);
    const raw = el ? el.value.trim() : "";
    if (!raw) { banner(`Chýba povinné pravidlo: ${label}.`, "bad"); return null; }
    let v;
    if (kind === "minor") { v = parseMinor(raw, sc); if (v == null) { banner(`Neplatná suma: ${label}.`, "bad"); return null; } }
    else if (kind === "odds") { v = canonOdds(raw); if (v == null) { banner(`Neplatný kurz: ${label} (desatinný reťazec, napr. 1,85).`, "bad"); return null; } }
    else if (kind === "weeks") { v = Number(raw); if (!Number.isInteger(v) || v < 1 || v > 52) { banner("Okno limitu zisku (gubbing) musí byť celé číslo 1 až 52 týždňov.", "bad"); return null; } }
    else { v = Number(raw); if (!/^\d+$/.test(raw)) { banner(`Musí byť celé číslo: ${label}.`, "bad"); return null; } }
    rules[k] = v;
    if (String(old[k] ?? "") !== String(v)) diff.push([label, `<span class="diff-old">${esc(old[k] ?? "—")}</span> → <span class="diff-new">${esc(v)}</span>`]);
  }
  rules.health_action = form.querySelector('[name="health_action"]').value;
  rules.payout_verified = form.querySelector('[name="payout_verified"]').checked;
  if (String(old.health_action ?? "") !== rules.health_action) diff.push(["Akcia pri prekročení prahu zisku (gubbing)", `<span class="diff-old">${esc(old.health_action ?? "—")}</span> → <span class="diff-new">${esc(rules.health_action)}</span>`]);
  if (!!old.payout_verified !== rules.payout_verified) diff.push(["Vyplácanie overené", `<span class="diff-old">${esc(old.payout_verified ?? "—")}</span> → <span class="diff-new">${esc(rules.payout_verified)}</span>`]);
  return { rules, diff };
}

async function onAccountForm(e) {
  e.preventDefault();
  const form = e.target;
  const kind = form.dataset.form;
  const acctId = form.dataset.account;
  const a = acctOf(acctId); if (!a) return;
  const sc = Number.isInteger(a.scale) ? a.scale : 2;
  const money = (id) => parseMinor(document.getElementById(id)?.value || "", sc, { signed: true });
  if (kind === "cash") {
    const amount_minor = money("cash-amount-" + acctId);
    const effective_us = dt("cash-at-" + acctId);
    if (!effective_us) return banner("Zadaj čas pohybu.", "bad");
    const evd = readEvidence("cash-ev-" + acctId);
    if (amount_minor == null || amount_minor <= 0) return banner("Suma musí byť kladná; smer určuje druh pohybu.", "bad");
    if (!evd.at_us) return banner("Zadaj platný čas dokladu.", "bad");
    const k = document.getElementById("cash-kind-" + acctId).value;
    const r = await sendCommand("cash", { account: acctId, kind: k, amount_minor, effective_us, evidence: evd }, {
      title: "Zapísať pohyb hotovosti", summaryRows: [[acctLabel(acctId), esc(k)], ["Suma", fmtMinor(amount_minor, a.currency, sc)], ["Čas pohybu", fmtUs(effective_us)], ["Doklad", evSummary(evd)]] });
    if (r) await renderView(true);
  } else if (kind === "reconcile") {
    const statement_minor = money("rec-stmt-" + acctId);
    const observed_us = dt("rec-at-" + acctId);
    const reason = document.getElementById("rec-reason-" + acctId).value.trim();
    const evd = readEvidence("rec-ev-" + acctId);
    if (statement_minor == null || !observed_us) return banner("Zadaj sumu výpisu a čas pozorovania.", "bad");
    const diffC = Number.isSafeInteger(a.cash) ? statement_minor - a.cash : null;
    const r = await sendCommand("reconcile", { account: acctId, statement_minor, observed_us, reason, evidence: evd }, {
      title: "Porovnať výpis s C", summaryRows: [["Konto", esc(acctLabel(acctId))], ["Výpis", fmtMinor(statement_minor, a.currency, sc)],
        ["Evidovaná C (dnes)", fmtMinor(a.cash, a.currency, sc)],
        ["Rozdiel voči dnešnej C (orientačne)", diffC != null ? fmtMinor(diffC, a.currency, sc) : "—"],
        ["Čas výpisu", fmtUs(observed_us)], ["Doklad", evSummary(evd)]] });
    if (r) {
      const d = r.detail || {};
      const rev = d.review || (r.summary && r.summary.review);
      const bookC = Number.isSafeInteger(d.book_minor) ? d.book_minor
        : (Number.isSafeInteger(statement_minor) && Number.isSafeInteger(d.difference_minor)
          ? statement_minor - d.difference_minor : a.cash);
      const difference_minor = Number.isSafeInteger(d.difference_minor) ? d.difference_minor : diffC;
      const rec = { statement_minor, bookC, difference_minor, rev };
      S.reconcileResults.set(acctId, rec);
      applyReconcileUi(a, rec);
      banner("Porovnanie zapísané. Po porovnaní nastav konto statusom „aktívny“, ak je všetko v poriadku.", "ok");
      await renderView(true);
    }
  } else if (kind === "adjust") {
    const difference_minor = money("adj-diff-" + acctId);
    const review = document.getElementById("adj-review-" + acctId).value.trim();
    const reason = document.getElementById("adj-reason-" + acctId).value.trim();
    const evd = readEvidence("adj-ev-" + acctId);
    if (difference_minor == null || !review || !reason) return banner("Zadaj review, rozdiel a dôvod.", "bad");
    const r = await sendCommand("adjust", { account: acctId, difference_minor, review, reason, evidence: evd }, {
      title: "Zaúčtovať rozdiel výpisu", summaryRows: [["Konto", esc(acctLabel(acctId))], ["Rozdiel", fmtMinor(difference_minor, a.currency, sc)], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]] });
    if (r) { S.reconcileResults.delete(acctId); await renderView(true); }
  } else if (kind === "policy") {
    const got = readRules(a, form); if (!got) return;
    const rows = [["Konto", esc(acctLabel(acctId))], ...got.diff];
    if (!got.diff.length) rows.push(["Zmeny", "žiadne – pravidlá sú rovnaké"]);
    const r = await sendCommand("policy", { account: acctId, rules: got.rules }, { title: "Nová revízia pravidiel (náhľad pred/po)", summaryRows: rows });
    if (r) await renderView(true);
  } else if (kind === "account_status") {
    const status = document.getElementById("st-sel-" + acctId).value;
    const reason = document.getElementById("st-reason-" + acctId).value.trim();
    const evd = readEvidence("st-ev-" + acctId);
    if (!reason) return banner("Zadaj dôvod zmeny stavu.", "bad");
    const r = await sendCommand("account_status", { account: acctId, status, reason, evidence: evd }, {
      title: "Zapísať stav účtu", summaryRows: [["Konto", esc(acctLabel(acctId))], ["Nový stav", esc(status)], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]] });
    if (r) await renderView(true);
  }
}

/* ---------- operácie ---------- */
async function fetchOperations(query = {}) {
  const d = await apiGet("/operations", { query: { limit: 50, ...query } });
  return d;
}
async function renderOperations(more = false) {
  banner("");
  const fState = $("#o-state")?.value, fSport = $("#o-sport")?.value, fBook = $("#o-book")?.value, fFrom = $("#o-from")?.value, fTo = $("#o-to")?.value;
  const q = {};
  if (fState) q.state = fState; if (fSport) q.sport = fSport; if (fBook) q.book = fBook;
  if (fFrom) q.from = fFrom; if (fTo) q.to = fTo;
  if (more && S.opsCursor) q.cursor = S.opsCursor;
  if (!more) { S.opsCursor = null; S.opsAsOf = null; }
  if (S.opsAsOf != null) q.as_of_seq = S.opsAsOf;
  let items = [], nextCursor = null;
  try {
    const d = await fetchOperations(q);
    items = d.items || []; nextCursor = d.next_cursor || null;
    if (S.opsAsOf == null && d.as_of_seq != null) S.opsAsOf = d.as_of_seq;
    S.opsCursor = nextCursor;
    S.opsItems = more ? [...(S.opsItems || []), ...items] : items;
  } catch (e) { banner("Operácie sa nepodarilo načítať: " + e.message, "bad"); items = S.opsItems || []; }
  const rows = (S.opsItems || items).map((o) => `<tr class="clickable" tabindex="0" data-open-op="${esc(o.id)}">
    <td class="mono">${esc(o.id)}</td><td>${esc(o.state || "?")}</td>
    <td>${esc(o.snapshot?.home || "")} – ${esc(o.snapshot?.away || "")}<div class="dim">${esc(o.snapshot?.sport || "")} · ${esc(o.snapshot?.canonical_market || "")}</div></td>
    <td>${o.created_us ? fmtUs(o.created_us) : "—"}</td></tr>`).join("");
  viewEl().innerHTML = `<section class="card"><h2>Operácie</h2>
    <form class="filters" id="ops-filters">
      <div class="field"><label for="o-state">Stav</label><input id="o-state" maxlength="40" value="${esc(fState || "")}"></div>
      <div class="field"><label for="o-sport">Šport</label><input id="o-sport" maxlength="40" value="${esc(fSport || "")}"></div>
      <div class="field"><label for="o-book">Stávkovka</label><select id="o-book"><option value="">všetky</option>${BOOKS.map((kk) => `<option value="${esc(kk)}"${kk === fBook ? " selected" : ""}>${esc(bookLabel(kk))}</option>`).join("")}</select></div>
      <div class="field"><label for="o-from">Od (dátum)</label><input id="o-from" type="date" value="${esc(fFrom || "")}"></div>
      <div class="field"><label for="o-to">Do (bez)</label><input id="o-to" type="date" value="${esc(fTo || "")}"></div>
      <button type="submit" class="btn primary">Filtrovať</button>
    </form>
    ${rows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>ID</th><th>Stav</th><th>Udalosť</th><th>Vytvorené</th></tr>${rows}</table></div>`
      : `<p class="muted">Žiadne operácie. Novú otvoríš z karty v Classicu tlačidlom „Skontrolovať vklady“.</p>`}
    <p class="hint">K seq ${esc(S.opsAsOf ?? "—")}</p>
    <div class="row"><button type="button" class="btn" data-action="refresh-operations">Načítať znova</button>
    ${nextCursor ? `<button type="button" class="btn" data-action="ops-more">Načítať ďalšie operácie</button>` : ""}</div></section>`;
  const of = $("#ops-filters"); if (of) of.addEventListener("submit", (e) => { e.preventDefault(); renderOperations(false); });
}

async function fetchOperation(id) {
  const d = await apiGet("/operations", { query: { id } });
  const item = (d.items || [])[0] || d.operation || null;
  if (!item) throw new Error("Operácia sa nenašla.");
  return item;
}
async function loadOperation(id) {
  if (S.opId && S.opId !== id) clearPolicy();
  const item = await fetchOperation(id);
  if (!S.key) throw new Error("Zamknuté"); // neskorá odpoveď po zamknutí nikdy nenapíše stav
  S.pollStale = S.compareBlocked = false;
  S.op = item; S.opId = id;
  notePolicy(policyOf(null, item));
  S.versions.op = Number.isSafeInteger(item.version) ? item.version : S.versions.op;
  return item;
}
function stopPolling() {
  clearInterval(S.pollTimer);
  clearInterval(S.countdownTimer);
}
function updateDeadlines() {
  for (const el of $$("#view [data-until]")) el.textContent = countdown(Number(el.dataset.until));
  const until = Number($("#banner").dataset.intent);
  if (until && until <= Date.now() * 1000) banner("Pokyn vypršal. Nepodávaj znova, skontroluj účet.", "bad");
}
function startPolling() {
  stopPolling();
  S.pollTimer = setInterval(pollOperation, 5000);
  S.countdownTimer = setInterval(updateDeadlines, 1000);
}
if (!hudDemo) document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { updateDeadlines(); pollOperation(); }
});
for (const event of ["input", "change"]) {
  document.addEventListener(event, e => {
    if (e.target.matches("#view input, #view select, #view textarea")) e.target.dataset.edited = "1";
  });
}
async function pollOperation() {
  if (document.hidden || !S.key || S.view !== "operation" || !S.opId || S.pollInFlight || S.busy) return;
  const current = S.op;
  S.pollInFlight = true;
  try {
    const fetched = await fetchOperation(current.id);
    if (!S.key || current !== S.op || S.view !== "operation" || S.busy) return;
    S.pollStale = false;
    if (fetched.version === current.version) return;
    if ($("#view [data-edited]") || !$("#confirm-overlay").hidden) {
      S.compareBlocked = true;
      showCompare();
      return;
    }
    S.op = fetched;
    S.versions.op = fetched.version;
    renderOperationDetail();
  } catch (e) {
    if (!S.key || current !== S.op || S.view !== "operation") return;
    S.pollStale = true;
    banner("Stav nemožno overiť. Pred ďalším pokynom obnov údaje.", "bad");
  } finally { S.pollInFlight = false; }
}
function showCompare() {
  banner("Operácia sa zmenila. Pred zápisom porovnaj vstup s novým stavom.", "bad");
  $("#banner").insertAdjacentHTML("beforeend", ` <button type="button" class="btn" data-action="op-compare-refresh">Porovnať a obnoviť aktuálny stav</button>`);
}
function legLabel(l, i) {
  const s = (S.op && S.op.snapshot) || {};
  const legs = (s.legs || []);
  const x = legs[i] || l || {};
  return `${x.bookmaker || "?"} · ${x.event_name || x.selection_name || x.outcome || ("noha " + (i + 1))} · ${x.market_name || ""} › ${x.selection_name || x.outcome || ""}`;
}
function planStake(plan, i) {
  const al = plan.allocation || {};
  if (Array.isArray(al.stakes_minor)) return al.stakes_minor[i];
  if (Array.isArray(al.legs)) return al.legs[i] && (al.legs[i].stake_minor ?? al.legs[i].planned_minor);
  if (Array.isArray(al)) return al[i];
  return null;
}
function hasSubmissionConflict(tid) {
  return tid && (S.overview?.alerts?.some(a => a.ticket_id === tid && a.submission_conflict) ||
    S.op?.tickets?.some(t => t.id === tid && t.submission_conflict));
}
const submissionWarning = `<p class="bad" role="alert">Stav tiketu nesúhlasí s účtovným denníkom. Porovnaj audit s dokladmi a odovzdaj rozpor na účtovnú kontrolu. Tiket nepodávaj znova.</p>`;

function renderOperationDetail(restore = false) {
  clearIntent();
  const o = S.op; if (!o) return;
  const snap = o.snapshot || {};
  const legs = snap.legs?.length ? snap.legs : o.tickets.map(t => t.native);
  const plans = o.plans || [];
  const tickets = o.tickets || [];
  const blocked = new Set(tickets.filter(t => t.submission_conflict).map(t => t.id));
  const reviews = o.reviews || [];
  const allowed = o.allowed_actions || [];
  const ticketByOrdinal = new Map(tickets.map((t) => [Number(t.ordinal), t])); // presné riadky tickets + attempts/hold/decisions z views.tickets

  const planCards = plans.map((p) => {
    const v = p.allocation, firstOrder = v.orders[0];
    const orders = ((p.allocation && p.allocation.orders) || []).map((od) => {
      const seq = od.order || od.sequence || [];
      return `<li>${seq.map(i => esc(legs[i].bookmaker)).join(" → ")}: straty pri nedokončení po jednotlivých krokoch ${od.prefix_losses_minor.map(eur).join(" / ")};
        najväčšia strata ${eur(od.max_partial_loss_minor)} (rozdiel ${eur(od.max_partial_loss_minor - firstOrder.max_partial_loss_minor)}).
        ${od.score == null ? "Čas do verdiktu: bez merania." : `Vážené riziko: ${esc(od.score)} cent·µs.`}</li>`;
    }).join("");
    const stakes = legs.map((l, i) => {
      const st = planStake(p, i);
      const acctId = p.rules && p.rules.accounts && p.rules.accounts[i];
      const a = acctOf(acctId);
      return `<tr><td>${esc(legLabel(l, i))}</td><td>${acctId ? esc(acctLabel(acctId)) : "—"}</td>
        <td class="num mono">${st != null && a ? fmtMinor(st, a.currency, a.scale) : (st != null ? esc(st) : "—")}</td>
        <td class="mono">${esc(l.price ?? l.actual_price ?? "—")}</td></tr>`;
    }).join("");
    return `<section class="card"><h3>Variant ${esc(p.rev)} · ${eur(v.total_minor)}</h3>
      <p>Minimum pri dokončení <b>${eur(v.worst_minor)}</b> · ROI ${(Number(v.roi_bp)/100).toFixed(4)} %.
        Len prvý tiket: možná strata ${eur(firstOrder.prefix_losses_minor[0])}. Pri jednostrannom void minimum ${eur(firstOrder.void_worst_minor)}.</p>
      <p>Poradie: ${p.sequence.map(i => esc(legs[i].bookmaker)).join(" → ")}. Kroky: ${v.grids.map(eur).join(" / ")}. Strop ${eur(p.rules.cap_minor)} (${p.rules.binding === "budget" ? "rozpočet" : "kapitál"}).</p>
      <div class="tbl-wrap"><table class="tbl"><tr><th>Noha</th><th>Konto</th><th class="num">Plánovaný vklad</th><th>Kurz (plán)</th></tr>${stakes}</table></div>
      <details><summary>Poradia a riziká · 30 dní</summary><ul>${orders}</ul>
        <p>Maximálny vklad na trhu nepoznáme. Limit účtu nezaručuje prijatie.</p>
        ${(p.rules.history || []).map((s, i) => {
          const time = us => us == null ? "nemerané" : `${(us / 1e6).toFixed(2)} s`;
          return `<p><b>${esc(legs[i].bookmaker)}</b> · voľný limit ${eur(s.free_limit_minor)}. Prípravy ${s.prepared}/${s.preparations}, p95 ${time(s.prep_p95_us)}. Pokusy ${s.attempts}, zamietnuté alebo neznáme ${s.failure_rate == null ? "—" : (100*s.failure_rate).toFixed(1)+" %"}, zmeny ceny ${s.price_changes ?? "nemerané"}. Čas do verdiktu p95 ${time(s.p95_verdict_us)} (${s.verdict_samples} meraní).</p>`;
        }).join("")}</details>
      <div class="row"><label class="check"><input type="radio" name="plan-rev" value="${esc(p.rev)}" data-consent="${esc(p.consent_hash || "")}" ${p.rev === o.approved_plan ? "checked" : ""}>
        Vybrať variant ${esc(p.rev)}${p.rev === o.approved_plan ? " (schválený)" : ""}</label></div>
      ${p.consent_hash ? "" : '<p class="hint">Server k tomuto variantu neposlal consent_hash — rezervácia je zablokovaná.</p>'}
    </section>`;
  }).join("");

  const ticketSections = legs.map((l, i) => {
    const t = ticketByOrdinal.get(i) || tickets[i] || null;
    return ticketSectionHtml(l, i, t, o);
  }).join("");

  const reviewHtml = reviews.filter(r => !r.resolved_seq).map(r => `
    <section class="card" data-review="${esc(r.id)}"><h3>Revízia: ${esc(r.reason)} ${reviewAgeBadge(r, S.overview?.as_of_us)}</h3>
      ${r.resolution_blocked || blocked.has(r.ticket) || !allowed.includes("resolve_review")
        ? '<p class="warn">Túto revíziu zatiaľ nemožno uzavrieť.</p>' : `
      <form class="fin" data-form="resolve_review" data-review="${esc(r.id)}">
        <div class="field"><label for="rr-reason-${esc(r.id)}">Ako si to zistil / čo s tým</label><input id="rr-reason-${esc(r.id)}" type="text" required maxlength="400"></div>
        ${evidenceFields("rr-ev-" + r.id)}
        <div class="row"><button type="submit" class="btn" ${disAttr("resolve_review")} data-action="resolve-review" data-review="${esc(r.id)}">Vyriešiť revíziu (nenahrádza verdikt)</button></div>
      </form>`}</section>`).join("");

  const cont = o.continuation; // dict {continuation_hash, until_us, version, accepted, remaining, scenarios, next_ticket} alebo null
  const contHtml = cont ? `<section class="card"><h2>Pokračovanie z prijatého</h2>
    <p>${deadline(cont.until_us)}</p>
    <p>Ďalšia noha: <b>${esc(cont.next_ticket || "—")}</b></p>
    ${kvHtml(riskRows(cont))}
  </section>` : "";

  viewEl().innerHTML = `
  ${policyHtml()}
  <section class="next-step" aria-labelledby="op-next"><h2 id="op-next">Operácia ${esc(o.id)}</h2>
    <dl class="kv"><dt>Stav</dt><dd><b>${esc(o.state || "?")}</b></dd>
    <dt>Udalosť</dt><dd>${esc(snap.home || "")} – ${esc(snap.away || "")} · ${esc(snap.sport || "")} · ${esc(snap.canonical_market || "")}</dd>
    <dt>Povolené kroky</dt><dd>${allowed.length ? allowed.map((a) => `<span class="tag">${esc(a)}</span>`).join(" ") : "—"}</dd>
    ${exposureHtml(o)}</dl>
    ${blocked.size ? submissionWarning : nextStepHint(o)}
    <div class="row">
      <button type="button" class="btn" data-action="refresh-operation">Načítať znova</button>
      ${allowed.includes("continuation") ? `<button type="button" class="btn primary" data-action="continuation" ${disAttr("continuation")}>Prepočítať z prijatého tiketu</button>` : ""}
      <button type="button" class="btn" data-action="open-audit-op" data-op="${esc(o.id)}">Audit operácie</button>
      <button type="button" class="btn danger" data-action="close-op" ${disAttr("close")} data-op="${esc(o.id)}">Uzavrieť operáciu</button>
    </div></section>

  ${allowed.includes("quote") ? `<section class="card"><h2>Skontrolovať vklady</h2>
    <form class="fin" id="form-quote">
      <p class="hint">Pre každú nohu vyber konto; nepripravené konto ukáže dôvod a nedá sa vybrať na novú expozíciu.</p>
      ${legs.map((l, i) => {
        const cands = [...S.accounts.values()].filter((a) => bookKeyOf(a.book) === bookKeyOf(l.bookmaker) || !l.bookmaker);
        const list = cands;
        const opts = list.map((a) => {
          const bad = [];
          if (a.status && a.status !== "active") bad.push(a.status);
          if (a.rules && a.rules.payout_verified !== true) bad.push("neoverené vyplácanie");
          if (Array.isArray(a.reasons) && a.reasons.length) bad.push(a.reasons.map((r) => typeof r === "string" ? r : `${r.field}: ${r.required} / zostáva ${r.remaining}`).join(", "));
          return `<option value="${esc(a.id)}" ${bad.length ? "disabled" : ""}>${esc(acctLabel(a.id))}${bad.length ? " — nedostupné: " + esc(bad.join("; ")) : ""}</option>`;
        }).join("");
        return `<div class="field"><label for="q-acct-${i}">${esc(legLabel(l, i))} — konto</label>
          <select id="q-acct-${i}" name="acct-${i}" data-leg-account>${list.length === 1 ? "" : '<option value="">Vyber konto</option>'}${opts}</select></div>
        <div class="field"><label for="q-stake-${i}">Vklad nohy ${i + 1} (nepovinné prepísanie)</label>
          <input id="q-stake-${i}" name="stake-${i}" type="text" inputmode="decimal" autocomplete="off" placeholder="prázdne = nechá server">
          <span class="hint">V mene zvoleného konta. Zvyčajne nechaj prázdne – server navrhne všetky varianty.</span></div>`;
      }).join("")}
      ${moneyGroup("q-budget", "Celkový rozpočet operácie", "EUR")}
      <div class="field"><label for="q-order">Poradie (nepovinné)</label>
        <select id="q-order" name="order"><option value="">podľa rizika a dostupných meraní</option>
        ${orderOptions(legs.length)}</select></div>
      <div class="row"><button type="submit" class="btn primary" ${disAttr("quote")} data-action="quote">Skontrolovať vklady</button></div>
      <p class="hint">Výber variantu nie je záväzok. Záväzok je až samostatné potvrdenie rezervácie nižšie.</p>
    </form></section>

  <div class="grid">${planCards || '<section class="card"><p class="muted">Zatiaľ žiadny variant. Spusť „Skontrolovať vklady“.</p></section>'}</div>

  <section class="card" id="reserve-slot"><h2>Rezervovať zvolený variant</h2>
    ${plans.length ? `<p>Zvolený variant vyššie sa rezervuje samostatným potvrdením (sumy, kontá a poradie sa ukážu v dialógu).</p>
    <div class="row"><button type="button" class="btn primary" data-action="reserve" ${disAttr("reserve")}>Rezervovať podľa zvoleného variantu</button></div>`
      : `<p class="muted">Najprv vyber variant.</p>`}</section>` : ""}

  ${blocked.size ? "" : contHtml}
  ${operationAttributionHtml(o, S.pro.opAttribution)}
  ${o.approved_plan ? `<details><summary>Schválený plán a pôvodné riziká</summary>${planCards}</details>` : ""}
  ${blocked.size ? "" : recoverySimulatorHtml(o)}
  ${ticketSections}
  ${reviewHtml}
  ${blocked.size ? "" : `<section class="card"><h2>Externý tiket pripojený k operácii</h2><div id="external-form-slot"></div>
    <div class="row"><button type="button" class="btn" data-action="open-external-op" data-op="${esc(o.id)}">Zaevidovať externý tiket k tejto operácii</button></div></section>`}
  `;
  bindOperationForms(o);
}

function orderOptions(n) {
  if (!n || n > 4) return "";
  const perms = [];
  const gen = (prefix, rest) => { if (!rest.length) { perms.push([...prefix]); return; } rest.forEach((x, i) => gen([...prefix, x], rest.filter((_, j) => j !== i))); };
  gen([], [...Array(n).keys()]);
  return perms.map((p) => `<option value="${p.join(",")}">${p.map((i) => i + 1).join(" → ")}</option>`).join("");
}
function nextStepHint(o) {
  const t = (o.tickets || []);
  const firstOpen = t.find((x) => ["planned", "preparing", "prepared", "awaiting_manual", "intent_recorded", "attempted", "unknown"].includes(x.submission || x.state || ""));
  if (t.some(x => ["unknown", "intent_recorded", "attempted"].includes(x.submission))) return `<p class="warn">Neopakuj pokus. Skontroluj históriu účtu a zaeviduj skutočný výsledok.</p>`;
  if (o.revoked || o.reviews?.length) return `<p class="warn">Pokračovanie je zablokované. Over tikety a zostatky. Samotné uzavretie kontroly neobnoví súhlas.</p>`;
  if (o.continuation) return `<p>Skontroluj nový výpočet a osobitne potvrď riziko ďalšej nohy.</p>`;
  if (o.allowed_actions.includes("continuation")) return `<p>Najprv prepočítaj riziko z dokladu. Ďalší krok vyžaduje samostatný súhlas.</p>`;
  if (o.origin !== "scanner" || t.length && !firstOpen) return `<p>Zaznamenaj výsledok a každú platbu podľa dokladu.</p>`;
  if (o.allowed_actions.includes("intent")) return `<p>Skontroluj najbližší tiket a potvrď zámer pre jednu nohu.</p>`;
  if (o.allowed_actions.includes("ready")) return `<p>Over totožnosť, kurz a sumu všetkých pripravených riadkov.</p>`;
  if (firstOpen) return `<p>Priprav ďalší výber a skontroluj riadok. Zatiaľ nič nepodávaj.</p>`;
  if ((o.plans || []).length && !t.length) return `<p><b>Ďalší krok:</b> vyber variant a potvrď rezerváciu.</p>`;
  if (!(o.plans || []).length) return `<p><b>Ďalší krok:</b> „Skontrolovať vklady“ vyššie.</p>`;
  return `<p>Postupuj podľa povolených krokov vyššie.</p>`;
}

function ticketSectionHtml(l, i, t, o) {
  const tid = t ? t.id : "";
  const sub = t ? (t.submission || t.state || "?") : "nezaložený";
  const res = t ? (t.result || "none") : "—";
  if (t?.submission_conflict) return `<section class="card" data-ticket-card="${esc(tid)}">
    <h2>Noha ${i + 1}: ${esc(legLabel(l, i))}</h2>
    <p><span class="tag bad">Účtovný rozpor</span> ${esc(sub)} · ${esc(res)}</p>
    <button type="button" class="btn" data-action="open-audit-ticket" data-ticket="${esc(tid)}">História (audit)</button></section>`;
  const a = t ? acctOf(t.account) : null;
  const cur = a ? a.currency : "EUR", sc = a ? (a.scale ?? 2) : 2;
  const plannedMinor = t ? (t.planned_minor ?? t.planned_stake_minor) : null;
  const decisions = (t && t.decisions) || [];
  const uncredited = decisions.filter((d) => !d.credited);
  const isNext = (() => {
    if (!t) return false;
    if (o.tickets.some((x) => x.submission === "preparing")) return sub === "preparing";
    const ticksByOrdinal = new Map((o.tickets || []).map((x) => [Number(x.ordinal), x]));
    if (o.continuation && o.continuation.next_ticket) return String(t.id) === String(o.continuation.next_ticket);
    const approved = (o.plans || []).find((pp) => pp.rev === o.approved_plan) || null;
    const seq = (approved && (approved.sequence || (approved.allocation && approved.allocation.orders && approved.allocation.orders[0] && (approved.allocation.orders[0].order || approved.allocation.orders[0].sequence)))) || null;
    const order = Array.isArray(seq) && seq.length ? seq : (o.tickets || []).map((x) => Number(x.ordinal));
    for (const idx of order) {
      const cand = ticksByOrdinal.get(Number(idx));
      if (!cand) continue;
      const st = cand.submission || cand.state || "";
      if (st === "prepared") continue;
      if (!["accepted", "rejected", "not_submitted"].includes(st)) return String(cand.id) === String(t.id);
    }
    return false;
  })();
  const pair = S.prefillPair;
  const current = t && pair?.ticket === tid && validPair(pair, o);
  const prepHtml = t && o.origin === "scanner" && ["planned", "preparing"].includes(sub) ? `
    <details ${isNext ? "open" : ""}><summary>Príprava nohy ${i + 1} (len príprava, nie podanie)</summary>
      <form class="fin" data-form="prepare" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <div class="field"><label for="prep-method-${esc(tid)}">Spôsob prípravy</label>
          <select id="prep-method-${esc(tid)}"><option value="guest">Hosťovský riadok cez pomocníka (bez prihlásenia)</option><option value="manual">Ručne v mojom prehliadači bez CDP</option></select></div>
        <div class="row"><button type="submit" class="btn" ${disAttr("prepare")} data-action="prepare" data-ticket="${esc(tid)}" data-op="${esc(o.id)}" ${sub === "planned" && (o.allowed_actions || []).includes("prepare") ? "" : "disabled"}>Pripraviť výber</button></div>
        <p class="hint">Pomocník beží v samostatnom súkromnom hosťovskom profile — nikdy nedostane prístup k tvojmu účtu ani tvojmu profilu a nedotýka sa tvojho prihláseného tiketu. Hosťovský riadok nie je prihlásený tiket; sumu v prihlásenom účte vyplníš sám. Samotné otvorenie hosťovského výberu nič nezmení na tvojom účte.</p>
      </form>
      <div class="row"><button type="button" class="btn" data-action="helper-open" data-ticket="${esc(tid)}" ${current && pair.prefill && !pair.used ? "" : "disabled"}>Otvoriť hosťovský výber pomocníkom (jednorazovo)</button></div>
      <form class="fin" data-form="prepared" data-ticket="${esc(tid)}" data-op="${esc(o.id)}" ${((o.allowed_actions || []).includes("prepared") && (t.submission === "preparing")) ? "" : "hidden"}>
        <div class="field"><label for="prep-odds-${esc(tid)}">Kurz, ktorý si videl na tikete</label>
          <input id="prep-odds-${esc(tid)}" type="text" inputmode="decimal" autocomplete="off" placeholder="napr. 2,20"></div>
        <div class="field"><label for="prep-id-${esc(tid)}">prepare_id z prípravy</label>
          <input id="prep-id-${esc(tid)}" type="text" autocomplete="off" maxlength="80" value="${esc(t.prepare_id || (S.prefillPair && S.prefillPair.ticket === tid ? S.prefillPair.prepare_id : ""))}"></div>
        <label class="check"><input type="checkbox" id="prep-checked-${esc(tid)}"> Výber som skontroloval: správny účet, udalosť, obdobie/čiara, voľba, kurz, mena, suma a tiket neobsahuje nič iné.</label>
        <div class="row"><button type="submit" class="btn" ${current && pair.checked ? "" : "disabled"} data-action="prepared" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Potvrdzujem kontrolu riadku</button></div>
      </form>
      <form class="fin" data-form="prepare_failed" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <div class="field"><label for="pf-reason-${esc(tid)}">Prečo príprava zlyhala</label><input id="pf-reason-${esc(tid)}" type="text" required maxlength="300"></div>
        <div class="field"><label for="pf-id-${esc(tid)}">prepare_id</label><input id="pf-id-${esc(tid)}" type="text" autocomplete="off" maxlength="80" value="${esc(t.prepare_id || (S.prefillPair && S.prefillPair.ticket === tid ? S.prefillPair.prepare_id : ""))}"></div>
        <div class="row"><button type="submit" class="btn danger" ${disAttr("prepare_failed")} data-action="prepare-failed">Príprava zlyhala</button></div>
      </form></details>` : "";

  const readyChecks = (o.tickets || []).filter((x) => (x.submission || x.state) === "prepared").map((x) => {
    const xa = acctOf(x.account);
    return `<tr><td>${esc(x.id)}</td><td>${x.account ? esc(acctLabel(x.account)) : "—"}</td>
      <td><input id="ready-odds-${esc(x.id)}" type="text" inputmode="decimal" value="${esc(x.planned_odds || "")}" aria-label="Kurz tiketu ${esc(x.id)}"></td>
      <td><input id="ready-stake-${esc(x.id)}" type="text" inputmode="decimal" value="${xa && x.planned_minor != null ? String(x.planned_minor / (10 ** (xa.scale ?? 2))) : ""}" aria-label="Čiastka tiketu ${esc(x.id)}"></td>
      <td><input type="checkbox" id="ready-id-${esc(x.id)}" aria-label="Identita skontrolovaná ${esc(x.id)}"></td></tr>`;
  }).join("");

  const verdictVisible = t && t.legacy_status !== "unreviewed" && ["intent_recorded", "attempted", "unknown"].includes(sub);
  const showNotSubmittedStandalone = t && !verdictVisible && t.hold_minor > 0 && o.allowed_actions.includes("not_submitted");
  const verdictHtml = verdictVisible ? `
    <details open><summary>Verdikt po pokuse – zaznamenaj skutočnosť (nie „Hotovo“)</summary>
      <form class="fin" data-form="accept" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <h3>Zaznamenať prijatie</h3>
        <div class="field"><label for="acc-ext-${esc(tid)}">Externé ID tiketu (povinné)</label><input id="acc-ext-${esc(tid)}" type="text" required maxlength="120"></div>
        ${moneyGroup("acc-minor-" + tid, "Skutočne prijatá suma", cur)}
        <div class="field"><label for="acc-odds-${esc(tid)}">Skutočný prijatý kurz</label><input id="acc-odds-${esc(tid)}" type="text" inputmode="decimal" required placeholder="napr. 2,20"></div>
        ${datetimeField("acc-at-" + tid, "Čas prijatia")}
        ${datetimeField("acc-sub-" + tid, "Čas podania (ak sa líši, nepovinné)", { optional: true })}
        ${moneyGroup("acc-att-" + tid, "Pokúšaná suma, ak iná (nepovinné)", cur, { required: false })}
        ${evidenceFields("acc-ev-" + tid)}
        <div class="row"><button type="submit" class="btn primary" ${disAttr("accept")} data-action="accept" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Zaznamenať prijatie</button></div>
      </form>
      <form class="fin" data-form="reject" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <h3>Odmietnuté</h3>
        <div class="field"><label for="rej-reason-${esc(tid)}">Dôvod odmietnutia podľa dokladu</label><input id="rej-reason-${esc(tid)}" type="text" required maxlength="400"></div>
        ${datetimeField("rej-at-" + tid, "Čas odmietnutia")}
        ${moneyGroup("rej-att-" + tid, "Pokúšaná suma, ak iná (nepovinné)", cur, { required: false })}
        ${evidenceFields("rej-ev-" + tid)}
        <div class="row"><button type="submit" class="btn danger" ${disAttr("reject")} data-action="reject" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Zapísať odmietnutie</button></div>
      </form>
      <form class="fin" data-form="unknown" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <h3>Výsledok nepoznám</h3>
        <p class="hint">Najprv skontroluj históriu účtu alebo podporu. Nepokračuj ďalšou nohou a neklikaj na stávkovke znova.</p>
        <div class="field"><label for="unk-reason-${esc(tid)}">Čo chýba / čo si zistil</label><input id="unk-reason-${esc(tid)}" type="text" required maxlength="400"></div>
        ${datetimeField("unk-at-" + tid, "Čas neistoty")}
        ${moneyGroup("unk-upper-" + tid, "Horná hranica sumy, ak je známa (nepovinné)", cur, { required: false })}
        ${moneyGroup("unk-att-" + tid, "Pokúšaná suma, ak iná (nepovinné)", cur, { required: false })}
        <div class="field"><label for="unk-obs-${esc(tid)}">Pozorované externé ID (dostupná časť dokladu, nie verdikt)</label><input id="unk-obs-${esc(tid)}" type="text" maxlength="120"></div>
        <div class="field"><label for="unk-obsodds-${esc(tid)}">Pozorovaný kurz (nepovinné)</label><input id="unk-obsodds-${esc(tid)}" type="text" inputmode="decimal"></div>
        <div class="field"><label for="unk-obsminor-${esc(tid)}">Pozorovaná prijatá suma (nepovinné, nie verdikt)</label><input id="unk-obsminor-${esc(tid)}" type="text" inputmode="decimal"></div>
        ${evidenceFields("unk-ev-" + tid, { defaultType: "operator_attestation" })}
        <div class="row"><button type="submit" class="btn" ${disAttr("unknown")} data-action="unknown" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Zapísať neistotu</button></div>
      </form>
      <form class="fin" data-form="not_submitted" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <h3>Nepodané</h3>
        <div class="field"><label for="ns-reason-${esc(tid)}">Dôvod nepodania</label><input id="ns-reason-${esc(tid)}" type="text" required maxlength="400"></div>
        ${datetimeField("ns-at-" + tid, "Čas")}
        ${evidenceFields("ns-ev-" + tid)}
        <div class="row"><button type="submit" class="btn" ${disAttr("not_submitted")} data-action="not-submitted">Zapísať nepodané</button></div>
      </form></details>` : "";

  return `<section class="card" data-ticket-card="${esc(tid || i)}" aria-labelledby="tk-h-${i}">
    <h2 id="tk-h-${i}">Noha ${i + 1}: ${esc(legLabel(l, i))}</h2>
    <p class="hint">${esc(receiptChecks[bookKeyOf(l.bookmaker)])} Storno nepotvrdené.</p>
    <dl class="kv">
      <dt>Plán</dt><dd>${t && plannedMinor != null ? fmtMinor(plannedMinor, cur, sc) : "—"} @ ${esc(t ? (t.planned_odds || "—") : "—")} ${t && t.account ? "· " + esc(acctLabel(t.account)) : ""}</dd>
      <dt>Skutočnosť</dt><dd>${t && t.accepted_minor != null ? fmtMinor(t.accepted_minor, cur, sc) + " @ " + esc(t.accepted_odds || "?") + " · " + esc(t.external_id || "") : "—"}</dd>
      <dt>Podanie / výsledok</dt><dd><span class="tag">${esc(sub)}</span> <span class="tag">${esc(res)}</span>
        ${t && t.upper_minor != null ? `<span class="tag warn">horná hranica ${fmtMinor(t.upper_minor, cur, sc)}</span>` : ""}
        ${t && t.pending_cost_minor ? `<span class="tag warn">čaká platba ${fmtMinor(t.pending_cost_minor, cur, sc)}</span>` : ""}</dd>
      <dt>Vyrovnanie</dt><dd>${t && t.pnl != null ? fmtMinor(t.pnl, cur, sc) : "—"}${t && t.open_minor != null ? " · otvorené " + fmtMinor(t.open_minor, cur, sc) : ""}</dd>
    </dl>
    ${t && isNext ? `<p><span class="tag rs">bližší povolený krok</span></p>` : ""}
    ${prepHtml}
    ${(o.tickets || []).some((x) => (x.submission || x.state) === "prepared") && i === 0 ? `<details><summary>„Všetky skontrolované“ (ready)</summary>
      <form class="fin" id="form-ready">
        <table class="tbl"><tr><th>Tiket</th><th>Konto</th><th>Kurz na tikete</th><th>Čiastka na tikete</th><th>Identita OK</th></tr>${readyChecks}</table>
        <div class="row"><button type="submit" class="btn primary" ${disAttr("ready")} data-action="ready">Všetky skontrolované</button></div>
        <p class="hint">Každý riadok musí mať kurz a čiastku presne podľa plánu a zakliknutú identitu. Samostatné potvrdenie v dialógu.</p>
      </form></details>` : ""}
    ${t && (t.submission || t.state) === "awaiting_manual" && isNext && (o.allowed_actions || []).includes("intent") ? intentFormHtml(t, o, cur, sc) : ""}
    ${t && (t.submission || t.state) === "intent_recorded" ? `<p class="hint">Pokyn platí do ${t.intent_until_us ? fmtUs(t.intent_until_us) + " (" + deadline(t.intent_until_us) + ")" : "—"}. Obnovený záznam nie je výzva na kliknutie. Pri neistote skontroluj účet.</p>
      <form class="fin" data-form="submitted" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        ${datetimeField("sub-at-" + tid, "Skutočný čas tvojho kliku")}
        <div class="row"><button type="submit" class="btn" ${disAttr("submitted")} data-action="submitted" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Zaznamenať klik (submitted)</button></div>
      </form>` : ""}
    ${verdictHtml}
    ${showNotSubmittedStandalone ? `<details ${isNext ? "open" : ""}><summary>Uvoľniť držbu — nepodané (not_submitted)</summary>
      <form class="fin" data-form="not_submitted" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">
        <p class="hint">Tiket má držbu ${t.hold_minor != null ? fmtMinor(t.hold_minor, cur, sc) : ""}. Nepodané ju uvoľní až po tomto zápise s dôkazom.</p>
        <div class="field"><label for="ns2-reason-${esc(tid)}">Dôvod nepodania</label><input id="ns2-reason-${esc(tid)}" type="text" required maxlength="400"></div>
        ${datetimeField("ns2-at-" + tid, "Čas")}
        ${evidenceFields("ns2-ev-" + tid)}
        <div class="row"><button type="submit" class="btn" data-action="not-submitted-standalone" data-ticket="${esc(tid)}" data-op="${esc(o.id)}">Zapísať nepodané a uvoľniť držbu</button></div>
      </form></details>` : ""}
    ${t ? decisionCreditHtml(t, cur, sc, uncredited) : ""}
    ${t ? correctHtml(t) : ""}
  </section>`;
}

function intentFormHtml(t, o, cur, sc) {
  const cont = o.continuation;
  const afterFirst = (o.tickets || []).some((x) => (x.submission || x.state) === "accepted");
  return `<details open><summary>Idem podať ručne (intent) — len najbližšia noha</summary>
    <form class="fin" data-form="intent" data-ticket="${esc(t.id)}" data-op="${esc(o.id)}">
      ${moneyGroup("int-minor-" + t.id, "Deklarovaná čiastka na tikete (musí sedieť s plánom)", cur, { value: t.planned_minor != null ? String(t.planned_minor / (10 ** sc)) : "" })}
      <div class="field"><label for="int-odds-${esc(t.id)}">Deklarovaný kurz na tikete</label>
        <input id="int-odds-${esc(t.id)}" type="text" inputmode="decimal" value="${esc(t.planned_odds || "")}" required></div>
      <div class="field"><label for="int-consent-${esc(t.id)}">consent_hash schváleného variantu</label>
        <input id="int-consent-${esc(t.id)}" type="text" value="${esc((o.plans || []).find((p) => p.rev === o.approved_plan)?.consent_hash || "")}" required maxlength="128"></div>
      ${afterFirst ? `<div class="field"><label for="int-cont-${esc(t.id)}">continuation_hash (po prvom prijatí povinný)</label>
        <input id="int-cont-${esc(t.id)}" type="text" value="${esc(cont?.continuation_hash || "")}" required maxlength="128"></div>` : ""}
      <div class="row"><button type="submit" class="btn primary" ${disAttr("intent")} data-action="intent" data-ticket="${esc(t.id)}" data-op="${esc(o.id)}">
        Idem podať ručne: ${esc(legLabel(null, t.ordinal ?? 0))}${t.planned_minor != null ? ", " + fmtMinor(t.planned_minor, cur, sc) : ""}</button></div>
      <p class="hint">Zápis intent nie je odoslanie. Po potvrdenom zápise klikneš ty na stránke stávkovky, len do zobrazeného času.</p>
    </form></details>`;
}

function decisionCreditHtml(t, cur, sc, uncredited) {
  const decOpts = uncredited.map((d) => `<option value="${esc(d.seq)}">seq ${esc(d.seq)} · ${esc(d.result || "")} · ${d.cost_minor != null ? fmtMinor(d.cost_minor, cur, sc) : ""}</option>`).join("");
  return `<details><summary>Výsledok udalosti a platba (decision / credit)</summary>
    <form class="fin" data-form="decision" data-ticket="${esc(t.id)}" data-op="${esc(t.op)}">
      <div class="field"><label for="dec-result-${esc(t.id)}">Výsledok</label>
        <select id="dec-result-${esc(t.id)}"><option value="won">výherný</option><option value="lost">prehrávajúci</option><option value="cancelled">zrušený tiket (doklad)</option><option value="void">void (kurz 1)</option><option value="refunded">vratka</option><option value="cash_out">odkup / cash-out</option></select></div>
      ${moneyGroup("dec-cost-" + t.id, "Čiastka istiny K pre túto časť", cur)}
      ${datetimeField("dec-at-" + t.id, "Čas rozhodnutia")}
      <label class="check"><input type="checkbox" id="dec-reopen-${esc(t.id)}"> Ide o zmenu už zúčtovanej časti (reopens)</label>
      <div class="field"><label for="dec-reopens-${esc(t.id)}">Pôvodné seq kreditu (reopens_seq, len pri zmene)</label><input id="dec-reopens-${esc(t.id)}" type="number" min="1" step="1"></div>
      ${moneyGroup("dec-debit-" + t.id, "Spätne odpísaná suma (len pri zmene, aj 0)", cur, { required: false })}
      ${datetimeField("dec-debit-at-" + t.id, "Čas odpísania (len pri zmene)", { optional: true })}
      ${evidenceFields("dec-ev-" + t.id)}
      <div class="row"><button type="submit" class="btn" ${disAttr("decision")} data-action="decision" data-ticket="${esc(t.id)}">Zapísať rozhodnutie</button></div>
    </form>
    <form class="fin" data-form="credit" data-ticket="${esc(t.id)}" data-op="${esc(t.op)}">
      <div class="field"><label for="cred-seq-${esc(t.id)}">Rozhodnutie bez kreditu</label>
        <select id="cred-seq-${esc(t.id)}" required>${decOpts || '<option value="">(žiadne necredito­vané rozhodnutie)</option>'}</select></div>
      ${moneyGroup("cred-cost-" + t.id, "Istina K tejto platby", cur)}
      ${moneyGroup("cred-gross-" + t.id, "Hrubá vyplatená suma P (vrátane vracanej istiny)", cur)}
      ${moneyGroup("cred-fee-" + t.id, "Poplatok F", cur, { required: false, value: "0" })}
      ${datetimeField("cred-at-" + t.id, "Čas pripísania")}
      ${evidenceFields("cred-ev-" + t.id)}
      <div class="row"><button type="submit" class="btn" ${disAttr("credit")} data-action="credit" data-ticket="${esc(t.id)}">Zapísať platbu</button></div>
      <p class="hint">Jedna účtovaná časť na rozhodnutie; ďalšia časť = nové rozhodnutie (K sa sčítava, súčet ≤ S).</p>
    </form></details>`;
}

let correctSeq = 0;
function correctHtml(t) {
  const n = ++correctSeq;
  return `<details><summary>Opraviť záznam tiketu (correct) — s náhľadom rozdielu</summary>
    <form class="fin" data-form="correct" data-ticket="${esc(t.id)}" data-op="${esc(t.op || "")}">
      <div class="field"><label for="corr-seq-${n}">Seq udalosti na opravu</label><input id="corr-seq-${n}" type="number" min="1" step="1" required></div>
      <div class="field"><label for="corr-kind-${n}">Druh opravených dát</label>
        <select id="corr-kind-${n}"><option value="accept">prijatie</option><option value="reject">odmietnutie</option><option value="not_submitted">nepodané</option><option value="unknown">neistota</option><option value="submitted">pokus</option><option value="decision">rozhodnutie</option><option value="credit">platba</option><option value="cash">hotovosť</option><option value="adjust">úprava výpisu</option><option value="record_external">externé prijatie</option><option value="legacy_confirm">legacy potvrdenie</option></select></div>
      <div class="field"><label for="corr-reason-${n}">Dôvod opravy</label><input id="corr-reason-${n}" type="text" required maxlength="400"></div>
      ${correctReplacementFields(n, t)}
      ${evidenceFields("corr-ev-" + n)}
      <div class="row"><button type="submit" class="btn" ${disAttr("correct")} data-action="correct">Zobraziť rozdiel a opraviť</button></div>
      <p class="hint">Žiadne mazanie: zobrazí sa predošlá aj opravená hodnota a oba časy. Pôvodná udalosť ostáva, oprava ju ruší novou účinnou udalosťou. Náhrada musí byť úplná podľa druhu (vrátane op/ticket a pre credit decision_seq).</p>
    </form></details>`;
}
function correctReplacementFields(n, t) {
  return `<div data-corr-fields="${n}">
    <p class="hint">Vyplň <b>úplné</b> opravené dáta príslušného druhu (flat tvar ako bežný príkaz; pre credit je decision_seq povinný).</p>
    <div class="field"><label for="corr-ext-${n}">Externé ID (accept)</label><input id="corr-ext-${n}" type="text" maxlength="120"></div>
    <div class="row2">
      <div class="field"><label for="corr-minor-${n}">Hlavná suma v mene účtu tiketu/konta</label><input id="corr-minor-${n}" type="text" inputmode="decimal"></div>
      <div class="field"><label for="corr-odds-${n}">Kurz (accept)</label><input id="corr-odds-${n}" type="text" inputmode="decimal"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="corr-result-${n}">Výsledok (decision)</label>
        <select id="corr-result-${n}"><option value="">—</option><option value="won">výherný</option><option value="lost">prehrávajúci</option><option value="cancelled">zrušený</option><option value="void">void</option><option value="refunded">vratka</option><option value="cash_out">odkup</option></select></div>
      <div class="field"><label for="corr-kindcash-${n}">Druh hotovostného pohybu (cash)</label>
        <select id="corr-kindcash-${n}"><option value="">—</option><option value="opening">otvorenie</option><option value="deposit">vklad</option><option value="withdrawal">výber</option></select></div>
    </div>
    <div class="row2">
      <div class="field"><label for="corr-gross-${n}">Hrubá suma P (credit)</label><input id="corr-gross-${n}" type="text" inputmode="decimal"></div>
      <div class="field"><label for="corr-fee-${n}">Poplatok F (credit)</label><input id="corr-fee-${n}" type="text" inputmode="decimal"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="corr-diff-${n}">Rozdiel (adjust, môže byť záporný)</label><input id="corr-diff-${n}" type="text" inputmode="decimal"></div>
      <div class="field"><label for="corr-review-${n}">Review ID (adjust)</label><input id="corr-review-${n}" type="text" maxlength="80"></div>
    </div>
    <div class="field"><label for="corr-reasonfield-${n}">Dôvod (reject / unknown / not_submitted / adjust)</label><input id="corr-reasonfield-${n}" type="text" maxlength="400"></div>
    <div class="field"><label for="corr-decseq-${n}">Seq rozhodnutia (credit, POVINNÉ pre úplnú náhradu)</label><input id="corr-decseq-${n}" type="number" min="1" step="1"></div>
    <div class="field"><label for="corr-upper-${n}">Horná hranica (unknown)</label><input id="corr-upper-${n}" type="text" inputmode="decimal"></div>
    ${datetimeField("corr-at-" + n, "Čas účinnej opravenej udalosti (accepted/decided/credited/effective podľa druhu)")}
    ${datetimeField("corr-sub-" + n, "Čas podania (accept/submitted, nepovinné)", { optional: true })}
  </div>`;
}
function correctReplacement(n, t, evd = null) {
  const kindEl = document.querySelector('[id="corr-kind-' + n + '"]');
  let kind = kindEl ? kindEl.value : "";
  const a = t && t.account ? acctOf(t.account) : null;
  const sc = a ? (a.scale ?? 2) : 2;
  const at_us = dt("corr-at-" + n);
  const sub_us = dt("corr-sub-" + n);
  const $v = (id) => (document.getElementById(id)?.value || "").trim();
  const minor = parseMinor($v("corr-minor-" + n), sc);
  const odds = canonOdds($v("corr-odds-" + n));
  const rep = {};
  // record_external/legacy_confirm prijatie = flat accept (Main preflight mapuje na accept)
  const flatAccept = (kind === "accept" || kind === "record_external" || kind === "legacy_confirm");
  if (flatAccept) {
    rep.op = t.op; rep.ticket = t.id;
    const ext = $v("corr-ext-" + n); if (ext) rep.external_id = ext;
    if (minor != null) rep.accepted_minor = minor;
    if (odds) rep.accepted_odds = odds;
    if (at_us) rep.accepted_us = at_us;
    if (sub_us) rep.submitted_us = sub_us;
    if (evd) rep.evidence = evd;
  } else if (kind === "reject" || kind === "not_submitted" || kind === "unknown") {
    rep.op = t.op; rep.ticket = t.id;
    const reason = $v("corr-reasonfield-" + n); if (reason) rep.reason = reason;
    if (at_us) rep.effective_us = at_us;
    if (kind === "unknown") {
      const up = parseMinor($v("corr-upper-" + n), sc); if (up != null) rep.upper_minor = up;
      if (minor != null) rep.attempted_minor = minor;
    }
    if (kind === "reject" && minor != null) rep.attempted_minor = minor;
    if (evd) rep.evidence = evd;
  } else if (kind === "submitted") {
    rep.op = t.op; rep.ticket = t.id;
    if (at_us) rep.submitted_us = at_us;
    if (minor != null) rep.attempted_minor = minor;
  } else if (kind === "decision") {
    rep.op = t.op; rep.ticket = t.id;
    const res = $v("corr-result-" + n); if (res) rep.result = res;
    if (minor != null) rep.cost_minor = minor;
    if (at_us) rep.decided_us = at_us;
    if (evd) rep.evidence = evd;
  } else if (kind === "credit") {
    rep.op = t.op; rep.ticket = t.id;
    if (minor != null) rep.cost_minor = minor;
    const g = parseMinor($v("corr-gross-" + n), sc); if (g != null) rep.gross_minor = g;
    const f = parseMinor($v("corr-fee-" + n), sc); if (f != null) rep.fee_minor = f;
    if (at_us) rep.credited_us = at_us;
    const dsRaw = $v("corr-decseq-" + n);
    if (/^\d+$/.test(dsRaw)) rep.decision_seq = Number(dsRaw);
    if (evd) rep.evidence = evd;
  } else if (kind === "cash") {
    if (t.account) rep.account = t.account;
    const kc = $v("corr-kindcash-" + n); if (kc) rep.kind = kc;
    if (minor != null) rep.amount_minor = minor;
    if (at_us) rep.effective_us = at_us;
    if (evd) rep.evidence = evd;
  } else if (kind === "adjust") {
    if (t.account) rep.account = t.account;
    const diff = parseMinor($v("corr-diff-" + n), sc, { signed: true }); if (diff != null) rep.difference_minor = diff;
    const rv = $v("corr-review-" + n); if (rv) rep.review = rv;
    const reason = $v("corr-reasonfield-" + n); if (reason) rep.reason = reason;
    // adjust NEMA effective_us
    if (evd) rep.evidence = evd;
  }
  return { kind, rep };
}
function guardCorrectReplacement(kind, rep) {
  if (!rep || !Object.keys(rep).length) return "Oprava je prázdna — vyplň opravené dáta.";
  const flatAccept = (kind === "accept" || kind === "record_external" || kind === "legacy_confirm");
  if (flatAccept && (!rep.external_id || rep.accepted_minor == null || !rep.accepted_odds || !rep.accepted_us || !rep.op || !rep.ticket)) return "Oprava prijatia musí mať externé ID, sumu, kurz, čas prijatia, op aj ticket (úplná flat náhrada).";
  if ((kind === "reject" || kind === "unknown" || kind === "not_submitted") && (!rep.reason || !rep.effective_us || !rep.op || !rep.ticket)) return "Oprava musí mať dôvod, čas účinku, op aj ticket.";
  if (kind === "decision" && (!rep.result || rep.cost_minor == null || !rep.decided_us || !rep.op || !rep.ticket)) return "Oprava rozhodnutia musí mať výsledok, K, čas, op aj ticket.";
  if (kind === "credit" && (rep.cost_minor == null || rep.gross_minor == null || rep.fee_minor == null || !rep.credited_us || !rep.decision_seq || !rep.op || !rep.ticket)) return "Oprava platby musí mať K, P, F, čas pripísania, decision_seq, op aj ticket (úplná náhrada).";
  if (kind === "submitted" && (!rep.submitted_us || !rep.op || !rep.ticket)) return "Oprava pokusu musí mať čas podania, op aj ticket.";
  if (kind === "cash" && (!rep.kind || rep.amount_minor == null || !rep.effective_us || !rep.account)) return "Oprava hotovosti musí mať druh, sumu, čas a konto.";
  if (kind === "adjust" && (rep.difference_minor == null || !rep.review || !rep.reason || !rep.account)) return "Oprava úpravy musí mať rozdiel, review, dôvod a konto (bez effective_us).";
  return "";
}

const receiptChecks = {
  fortuna: "V časti Tikety skontroluj ID a konečný stav elektronického tiketu.",
  nike: "Na správnom konte otvor detail podaného tiketu. Počkaj na konečný verdikt, nie stav čakania.",
  tipos: "Porovnaj číslo a stav e-tiketu v hráčskom účte. Po zrušení over aj samostatný kredit.",
  synottip: "Skontroluj históriu alebo potvrdenie podpory s číslom. Dostupné pravidlá storna si odporujú.",
  stake: "Over kód prijatej transakcie, peňaženku, menu a jurisdikciu. Zásah poskytovateľa nie je tvojím právom storna.",
  tipsport: "Over číslo prijatého slovenského internetového tiketu. Označený výber nie je prijatie."
};
function eur(n) { return fmtMinor(n, "EUR", 2); }
function riskRows(cont) {
  const s = cont.scenarios;
  return [...cont.accepted.map(t => ["Prijaté · " + t.external_id, `${eur(t.accepted_minor)} @ ${esc(t.accepted_odds)}`]),
    ...cont.remaining.map(t => ["Zostáva · " + t.native.bookmaker, `${eur(t.planned_minor)} @ ${esc(t.planned_odds)}`]),
    ["Pri dokončení", `${eur(s.worst_minor)} až ${eur(s.best_minor)}`],
    ["Ak nepokračuješ", `${eur(s.incomplete_worst_minor)} až ${eur(s.incomplete_best_minor)}`],
    ["Minimum po jednostrannom void pri dokončení", eur(s.partial.void_worst_minor)]];
}
function exposureHtml(o) {
  const e = o.exposure;
  if (!e) return "";
  const a = acctOf(o.tickets[0].account);
  const fmt = n => fmtMinor(n, a?.currency, a?.scale);
  const range = r => `${fmt(r.worst_minor)} až ${fmt(r.best_minor)}`;
  const unknown = o.tickets.some(t => t.submission === "unknown");
  return `<dt>Ak nepokračuješ</dt><dd><b>${e.unbounded ? esc(e.note) : range(e)}</b>
    ${unknown ? `<p>Neznámy výsledok: skontroluj históriu alebo podporu. Nepodávaj znova. Držba ${fmt(e.hold_minor)}. Bez ďalšieho prijatia je minimum ${fmt(e.known_worst_minor)}.</p>` : ""}
    <details><summary>Výsledky podľa výberu</summary>${e.scenarios.map(r => `<p>${esc(r.outcome)}: ${range(r)}</p>`).join("")}
    Minimum pri jednostrannom void: ${fmt(e.void_worst_minor)}. Realizované: ${fmt(e.realized_minor)}.</details></dd>`;
}
function recoverySimulatorHtml(o) {
  const accepted = o.tickets.filter(t => t.submission === "accepted" && t.open_minor > 0);
  if (!accepted.length) return "";
  const plan = o.plans.find(p => p.rev === o.approved_plan);
  const rem = o.tickets.filter(t => t.submission !== "accepted");
  const canSimulate = plan && rem.length && rem.every(t => ["awaiting_manual", "not_submitted", "rejected"].includes(t.submission)) &&
    o.tickets.every(t => t.submission !== "accepted" || t.open_minor === t.accepted_minor);
  return `<section class="card"><h2>Otvorená pozícia</h2>
    <p>Pri neistote nepodávaj znova. Over u poskytovateľa stav tej istej referencie, čas, sumu, menu a aktuálne podmienky. Storno nie je potvrdený nárok. Riziko sa nemení, kým nemáš doklad. Plná pripísaná vratka bez poplatku dáva na danom tikete nulu.</p>
    <details><summary>Simulovať odkup${canSimulate ? " a dokončenie" : ""} bez zápisu</summary>
    ${accepted.map((t, i) => {
      const a = acctOf(t.account);
      return `<label>${esc(t.native.bookmaker)} · ${esc(t.external_id)} · otvorené ${fmtMinor(t.open_minor,a?.currency,a?.scale)} @ ${esc(t.accepted_odds)}.
        Ponúknutý odkup otvorenej časti pred poplatkom (ak existuje)
        <input id="sim-cashout${i || ""}" inputmode="decimal"></label>`;
    }).join("")}
    ${canSimulate ? `<p>Čo ak by sa zvyšné výbery prijali? Rozpočtový strop ${eur(plan.rules.cap_minor)}. Toto nie je pokyn ani nové overenie.</p>
      ${rem.map((t,i) => `<p>${esc(t.native.bookmaker)} · ${esc(t.native.outcome)}</p>
        <label>Kurz <input id="sim-odds-rem-${i}" maxlength="24" inputmode="decimal" value="${esc(t.planned_odds)}"></label>
        <label>Vklad v EUR <input id="sim-stake-rem-${i}" inputmode="decimal" value="${t.planned_minor / 100}"></label>`).join("")}` : ""}
    <button class="btn" type="button" data-action="sim-run">Spočítať scenáre</button>
    <div id="sim-out" aria-live="polite"></div></details></section>`;
}
function runSimulator() {
  const o = S.op, e = o.exposure, out = $("#sim-out");
  const first = acctOf(o.tickets[0].account);
  const lines = [`Ak nepokračuješ: ${e.unbounded ? esc(e.note) : [e.worst_minor, e.best_minor].map(n => fmtMinor(n, first?.currency, first?.scale)).join(" až ")}.`];
  const simulateLegs = !!$("#sim-odds-rem-0");
  let i = 0, j = 0, total = 0;
  const payouts = [];
  for (const t of o.tickets) {
    let stake = t.accepted_minor, odds = t.accepted_odds;
    if (t.submission === "accepted") {
      if (!t.open_minor) continue;
      const raw = $("#sim-cashout" + (i++ || "")).value.trim();
      if (raw) {
        const a = acctOf(t.account), offer = parseMinor(raw, a?.scale ?? 2);
        if (offer == null) { out.textContent = "Neplatná suma odkupu."; return; }
        lines.push(`Odkup ${esc(t.external_id)} pred poplatkom: ${fmtMinor(offer - t.open_minor, a?.currency, a?.scale)}. Ostatné tikety ostávajú otvorené.`);
      }
    } else {
      if (!simulateLegs) continue;
      odds = canonOdds($("#sim-odds-rem-" + j).value);
      stake = parseMinor($("#sim-stake-rem-" + j++).value, 2);
    }
    if (!simulateLegs) continue;
    if (!odds || !stake) { out.textContent = "Zadaj kurz nad 1 a kladný vklad s najviac dvoma desatinnými miestami."; return; }
    const [whole, frac = ""] = odds.split(".");
    const gross = BigInt(stake) * BigInt(whole + frac) / (10n ** BigInt(frac.length));
    total += stake;
    if (gross > SAFE_MAX || !Number.isSafeInteger(total)) { out.textContent = "Suma je príliš vysoká."; return; }
    payouts.push(Number(gross));
  }
  if (payouts.length) {
    const plan = o.plans.find(p => p.rev === o.approved_plan);
    const min = Math.min(...payouts) - total;
    const blocked = total > plan.rules.cap_minor || min < 1 || BigInt(min) * 10000n < BigInt(total) * BigInt(plan.rules.threshold_bp);
    lines.push(`Pri dokončení: vklad ${eur(total)}, výsledok ${eur(min)} až ${eur(Math.max(...payouts) - total)}. ` +
      (blocked ? "Nezodpovedá stropu alebo prahu – neprípustné." : "Ostatné limity a aktuálne kurzy neboli overené."));
  }
  out.innerHTML = lines.map(x => `<p>${x}</p>`).join("");
}

function bindOperationForms(o) {
  const quoteForm = $("#form-quote");
  if (quoteForm) quoteForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const accounts = [], stakes = [];
    let bad = null;
    (o.snapshot?.legs || []).forEach((l, i) => {
      const acctId = $("#q-acct-" + i)?.value || "";
      accounts.push(acctId);
      const a = acctOf(acctId);
      const raw = ($("#q-stake-" + i)?.value || "").trim();
      if (raw && a) { const v = parseMinor(raw, a.scale ?? 2); if (v == null || v <= 0) bad = "Neplatný vklad pri nohe " + (i + 1); else stakes.push(v); }
      else stakes.push(undefined);
    });
    if (bad) return banner(bad, "bad");
    if (accounts.some((x) => !x)) return banner("Vyber konto pre každú nohu.", "bad");
    const first = acctOf(accounts[0]);
    const budget_minor = parseMinor($("#q-budget")?.value || "", first ? (first.scale ?? 2) : 2);
    if (budget_minor == null || budget_minor <= 0) return banner("Zadaj kladný celkový rozpočet.", "bad");
    const data = { op: o.id, accounts, budget_minor };
    if (stakes.some((s2) => s2 !== undefined)) {
      if (stakes.some((s2) => s2 === undefined)) return banner("Prepísanie vkladov musí vyplniť všetky nohy (alebo nechaj všetky prázdne).", "bad");
      data.stakes_minor = stakes;
    }
    const ordRaw = $("#q-order")?.value || "";
    if (ordRaw) data.order = ordRaw.split(",").map(Number);
    const rows = [["Rozpočet", fmtMinor(budget_minor, first?.currency, first?.scale)],
      ...accounts.map((id, i) => [`Noha ${i + 1}`, esc(acctLabel(id))])];
    const r = await sendCommand("quote", data, { title: "Skontrolovať vklady (quote)", summaryRows: rows, accounts });
    if (r) { await loadOperation(o.id); renderOperationDetail(); }
  });

  const readyForm = $("#form-ready");
  if (readyForm) readyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const prepared = (o.tickets || []).filter((x) => (x.submission || x.state) === "prepared");
    const checks = [];
    for (const x of prepared) {
      const a = acctOf(x.account);
      const odds = canonOdds($("#ready-odds-" + x.id)?.value || "");
      const stake = parseMinor($("#ready-stake-" + x.id)?.value || "", a ? (a.scale ?? 2) : 2);
      const ident = $("#ready-id-" + x.id)?.checked;
      if (!odds || stake == null || stake <= 0 || !ident) return banner(`Radok tiketu ${x.id}: treba kurz, čiastku a zakliknutú identitu presne podľa plánu.`, "bad");
      checks.push({ ticket: x.id, account: x.account, odds, stake_minor: stake, identity_checked: true });
    }
    const plan = (o.plans || []).find((p) => p.rev === o.approved_plan);
    if (!plan || !plan.consent_hash) return banner("Chýba consent_hash schváleného variantu.", "bad");
    const r = await sendCommand("ready", { op: o.id, consent_hash: plan.consent_hash, checks }, {
      title: "Všetky skontrolované (ready)", summaryRows: checks.map((c) => [c.ticket, `${esc(acctLabel(c.account))} · ${fmtMinor(c.stake_minor, (acctOf(c.account) || {}).currency, (acctOf(c.account) || {}).scale)} @ ${esc(c.odds)}`]),
      accounts: checks.map((c) => c.account) });
    if (r) { await loadOperation(o.id); renderOperationDetail(); }
  });

  $$("#view [data-form]").forEach((form) => {
    if (["prepare", "prepared", "prepare_failed", "accept", "reject", "unknown", "not_submitted", "intent", "submitted", "decision", "credit", "correct", "resolve_review"].includes(form.dataset.form)) {
      form.addEventListener("submit", onTicketForm);
    }
  });
}

async function afterOpCommand(opId) {
  try { await loadOperation(opId); renderOperationDetail(); }
  catch { await reloadPreservingDraft(); }
}

async function onTicketForm(e) {
  e.preventDefault();
  const form = e.target, kind = form.dataset.form;
  const tid = form.dataset.ticket || "";
  const oid = form.dataset.op || S.opId || "";
  const t = (S.op?.tickets || []).find((x) => String(x.id) === String(tid)) || null;
  const a = t ? acctOf(t.account) : null;
  const sc = a ? (a.scale ?? 2) : 2, cur = a ? a.currency : "EUR";
  const money = (id, signed = false) => parseMinor(document.getElementById(id)?.value || "", sc, { signed });
  const txt = (id) => (document.getElementById(id)?.value || "").trim();

  if (kind === "prepare") {
    const method = document.getElementById("prep-method-" + tid).value;
    const r = await sendCommand("prepare", { op: oid, ticket: tid, method }, {
      title: "Pripraviť výber", summaryRows: [["Tiket", esc(tid)], ["Metóda", method === "guest" ? "hosťovský riadok" : "ručne bez CDP"]], accounts: t?.account ? [t.account] : [] });
    if (r && !r.duplicate) {
      S.prefillPair = {ticket: tid, prepare_id: r.request_id, version: r.versions.op,
        prefill: r.detail.prefill, checked: method === "manual", used: false};
      await afterOpCommand(oid);
      if (method === "guest") banner("Otvor hosťovský výber a skontroluj riadok.", "ok");
    }
  } else if (kind === "prepared") {
    const odds = canonOdds(txt("prep-odds-" + tid));
    if (!odds) return banner("Zadaj kurz z tiketu ako desatinný reťazec (napr. 2,20).", "bad");
    if (!document.getElementById("prep-checked-" + tid).checked) return banner("Zaklikni kontrolu riadku.", "bad");
    const pid = txt("prep-id-" + tid) || (t && t.prepare_id) || (S.prefillPair && S.prefillPair.ticket === tid ? S.prefillPair.prepare_id : "");
    const pair = S.prefillPair;
    if (!pid || !pair?.checked || pair.ticket !== tid || pid !== pair.prepare_id || !validPair(pair, S.op))
      return banner("Príprava nie je potvrdená alebo už neplatí. Nepokračuj.", "bad");
    const r = await sendCommand("prepared", { op: oid, ticket: tid, prepare_id: pid, observed_odds: odds, selection_checked: true }, {
      title: "Potvrdiť kontrolu riadku", summaryRows: [["Tiket", esc(tid)], ["Kurz na tikete", esc(odds)], ["Kontrola", "účet, udalosť, čiara, voľba, kurz, mena, suma; tiket bez iného obsahu"]], accounts: t?.account ? [t.account] : [] });
    if (r) { S.prefillPair = null; await afterOpCommand(oid); }
  } else if (kind === "prepare_failed") {
    const pid = txt("pf-id-" + tid) || (t && t.prepare_id) || (S.prefillPair && S.prefillPair.ticket === tid ? S.prefillPair.prepare_id : "");
    const reason = txt("pf-reason-" + tid);
    if (!pid || !reason) return banner("Zadaj prepare_id a dôvod.", "bad");
    const r = await sendCommand("prepare_failed", { op: oid, ticket: tid, prepare_id: pid, reason }, {
      title: "Príprava zlyhala", summaryRows: [["Tiket", esc(tid)], ["Dôvod", esc(reason)]] });
    if (r) { S.prefillPair = null; await afterOpCommand(oid); }
  } else if (kind === "intent") {
    const declared_minor = money("int-minor-" + tid);
    const declared_odds = canonOdds(txt("int-odds-" + tid));
    const consent_hash = txt("int-consent-" + tid);
    if (declared_minor == null || declared_minor <= 0) return banner("Deklarovaná čiastka musí byť kladná a presná.", "bad");
    if (!declared_odds) return banner("Deklarovaný kurz musí byť desatinný reťazec > 1 (napr. 2,20 → 2.2).", "bad");
    if (!consent_hash) return banner("Chýba consent_hash.", "bad");
    const data = { op: oid, ticket: tid, consent_hash, declared_minor, declared_odds };
    const afterFirst = (S.op?.tickets || []).some((x) => (x.submission || x.state) === "accepted");
    if (afterFirst) {
      const ch = txt("int-cont-" + tid);
      if (!ch) return banner("Po prvom prijatí je povinný continuation_hash z najnovšieho prepočtu.", "bad");
      data.continuation_hash = ch;
    }
    const intentUntilUs = (S.op && S.op.continuation && Number.isSafeInteger(S.op.continuation.until_us)) ? S.op.continuation.until_us
      : (t && Number.isSafeInteger(t.deadline_us) ? t.deadline_us : null);
    const r = await sendCommand("intent", data, {
      title: afterFirst ? "Súhlasím s novým rizikom – idem podať ručne" : "Idem podať ručne", summaryRows: [["Tiket", esc(tid)], ["Čiastka", fmtMinor(declared_minor, cur, sc)], ["Kurz", esc(declared_odds)],
        ...(data.continuation_hash ? riskRows(S.op.continuation) : [])], accounts: t?.account ? [t.account] : [], untilUs: intentUntilUs });
    if (r && !r.duplicate) {
      try {
        const fresh = await loadOperation(oid);
        if (S.view !== "operation" || S.opId !== oid) return;
        renderOperationDetail();
        if (document.hidden) return;
        const ft = fresh.tickets.find(x => x.id === tid);
        if (fresh.version === r.versions.op && !fresh.revoked && ft?.submission === "intent_recorded" &&
            ft.intent_until_us === r.detail.until_us && ft.intent_until_us > Date.now() * 1000) {
          banner("Intent je zapísaný. Len tento tiket: " + acctLabel(ft.account) + ", " +
            fmtMinor(ft.planned_minor, cur, sc) + " @ " + ft.planned_odds + ". Platnosť do " +
            fmtUs(ft.intent_until_us) + ". BetTracker nič nepodáva. Klik neopakuj.", "ok");
          $("#banner").dataset.intent = String(ft.intent_until_us);
        } else banner("Pokyn už neplatí. Skontroluj stav operácie.", "bad");
      } catch { banner("Stav pokynu sa nepodarilo overiť. Neklikaj podľa starého pokynu. Skontroluj stav operácie.", "bad"); }
    }
  } else if (kind === "submitted") {
    const submitted_us = dt("sub-at-" + tid);
    if (!submitted_us) return banner("Zadaj čas kliku.", "bad");
    const r = await sendCommand("submitted", { op: oid, ticket: tid, submitted_us }, {
      title: "Zaznamenať klik", summaryRows: [["Tiket", esc(tid)], ["Čas kliku", fmtUs(submitted_us)]], accounts: t?.account ? [t.account] : [] });
    if (r) await afterOpCommand(oid);
  } else if (kind === "accept") {
    const external_id = txt("acc-ext-" + tid);
    const accepted_minor = money("acc-minor-" + tid);
    const accepted_odds = canonOdds(txt("acc-odds-" + tid));
    const accepted_us = dt("acc-at-" + tid);
    const evd = readEvidence("acc-ev-" + tid);
    if (!external_id) return banner("Externé ID tiketu je povinné.", "bad");
    if (accepted_minor == null || accepted_minor <= 0) return banner("Prijatá suma musí byť kladná.", "bad");
    if (!accepted_odds) return banner("Prijatý kurz musí byť desatinný reťazec > 1.", "bad");
    if (!accepted_us || !evd.reference) return banner("Zadaj čas prijatia a referenciu dokladu.", "bad");
    const data = { op: oid, ticket: tid, external_id, accepted_minor, accepted_odds, accepted_us, evidence: evd };
    const subUs = dt("acc-sub-" + tid); if (subUs) data.submitted_us = subUs;
    const att = money("acc-att-" + tid); if (att != null) data.attempted_minor = att;
    const r = await sendCommand("accept", data, {
      title: "Zaznamenať prijatie", summaryRows: [["Tiket", esc(tid)], ["Externé ID", esc(external_id)], ["Prijaté", fmtMinor(accepted_minor, cur, sc) + " @ " + esc(accepted_odds)],
        ["Čas prijatia", fmtUs(accepted_us)], ["Doklad", evSummary(evd)]], accounts: t?.account ? [t.account] : [] });
    if (r) await afterOpCommand(oid);
  } else if (kind === "reject" || kind === "unknown" || kind === "not_submitted") {
    const pfx = kind === "not_submitted" && document.getElementById("ns2-reason-" + tid) && !document.getElementById("ns-reason-" + tid) ? "ns2" : (kind === "reject" ? "rej" : kind === "unknown" ? "unk" : "ns");
    const reason = txt(pfx + "-reason-" + tid);
    const effective_us = dt(pfx + "-at-" + tid);
    const evd = readEvidence(pfx + "-ev-" + tid);
    if (!reason || !effective_us) return banner("Zadaj dôvod a čas.", "bad");
    const data = { op: oid, ticket: tid, reason, effective_us, evidence: evd };
    if (kind === "unknown") {
      const upper = money("unk-upper-" + tid); if (upper != null) data.upper_minor = upper;
      const att = money("unk-att-" + tid); if (att != null) data.attempted_minor = att;
      const obs = txt("unk-obs-" + tid);
      const obsOdds = canonOdds(txt("unk-obsodds-" + tid));
      if (obs || obsOdds) {
        const o = {};
        if (obs) o.external_id = obs;
        if (obsOdds) o.accepted_odds = obsOdds;
        const om = parseMinor(txt("unk-obsminor-" + tid), sc);
        if (om != null) o.accepted_minor = om;
        if (Object.keys(o).length) data.observed = o;
      }
    }
    if (kind === "reject") { const att = money("rej-att-" + tid); if (att != null) data.attempted_minor = att; }
    const titles = { reject: "Zapísať odmietnutie", unknown: "Zapísať neistotu", not_submitted: "Zapísať nepodané" };
    const r = await sendCommand(kind, data, {
      title: titles[kind], summaryRows: [["Tiket", esc(tid)], ["Dôvod", esc(reason)], ["Čas", fmtUs(effective_us)], ["Doklad", evSummary(evd)],
        ...(data.upper_minor != null ? [["Horná hranica", fmtMinor(data.upper_minor, cur, sc)]] : [])], accounts: t?.account ? [t.account] : [] });
    if (r) await afterOpCommand(oid);
  } else if (kind === "decision") {
    const result = document.getElementById("dec-result-" + tid).value;
    const cost_minor = money("dec-cost-" + tid);
    const decided_us = dt("dec-at-" + tid);
    const evd = readEvidence("dec-ev-" + tid);
    if (cost_minor == null || cost_minor < 0 || !decided_us) return banner("Zadaj čiastku K a čas rozhodnutia.", "bad");
    const data = { op: oid, ticket: tid, result, decided_us, cost_minor, evidence: evd };
    if (document.getElementById("dec-reopen-" + tid).checked) {
      const rs = Number(document.getElementById("dec-reopens-" + tid).value);
      if (!Number.isSafeInteger(rs) || rs <= 0) return banner("Pri zmene zadaj pôvodné seq kreditu.", "bad");
      const debit = money("dec-debit-" + tid); const debitUs = dt("dec-debit-at-" + tid);
      if (debit == null || !debitUs) return banner("Pri zmene zadaj odpísanú sumu (aj 0) a čas odpísania.", "bad");
      data.reopens_seq = rs; data.debit_minor = debit; data.debited_us = debitUs;
    }
    const r = await sendCommand("decision", data, {
      title: "Zapísať rozhodnutie", summaryRows: [["Tiket", esc(tid)], ["Výsledok", esc(result)], ["K", fmtMinor(cost_minor, cur, sc)], ["Čas", fmtUs(decided_us)], ["Doklad", evSummary(evd)]], accounts: t?.account ? [t.account] : [] });
    if (r) await afterOpCommand(oid);
  } else if (kind === "credit") {
    const decision_seq = Number(document.getElementById("cred-seq-" + tid)?.value);
    const cost_minor = money("cred-cost-" + tid);
    const gross_minor = money("cred-gross-" + tid);
    const feeInput = document.getElementById("cred-fee-" + tid);
    const fee_minor = readFee(feeInput, sc);
    const credited_us = dt("cred-at-" + tid);
    const evd = readEvidence("cred-ev-" + tid);
    if (!Number.isSafeInteger(decision_seq) || decision_seq <= 0) return banner("Vyber rozhodnutie.", "bad");
    if (fee_minor == null) return rejectFee(feeInput);
    if (cost_minor == null || gross_minor == null || !credited_us) return banner("Vyplň K, P a čas pripísania.", "bad");
    const r = await sendCommand("credit", { op: oid, ticket: tid, decision_seq, cost_minor, gross_minor, fee_minor, credited_us, evidence: evd }, {
      title: "Zapísať platbu", summaryRows: [["Tiket", esc(tid)], ["Rozhodnutie seq", String(decision_seq)], ["K / P / F", `${fmtMinor(cost_minor, cur, sc)} / ${fmtMinor(gross_minor, cur, sc)} / ${fmtMinor(fee_minor, cur, sc)}`],
        ["Pripísané", fmtUs(credited_us)], ["Doklad", evSummary(evd)]], accounts: t?.account ? [t.account] : [] });
    if (r) await afterOpCommand(oid);
  } else if (kind === "correct") {
    const seqEl = form.querySelector("[id^='corr-seq-']");
    const suffix = seqEl.id.replace("corr-seq-", "");
    const target_seq = Number(seqEl.value);
    const reason = txt("corr-reason-" + suffix);
    const evd = readEvidence("corr-ev-" + suffix);
    if (!Number.isSafeInteger(target_seq) || target_seq <= 0 || !reason) return banner("Zadaj seq udalosti a dôvod opravy.", "bad");
    // čerstvý audit podľa tiketu/operácie (GET len op/ticket,limit,cursor,as_of_seq)
    let ev = (S.auditItems || []).find((x) => Number(x.seq) === target_seq)
      || (S.audit?.items || []).find((x) => Number(x.seq) === target_seq);
    let oldHtml = "—";
    try {
      const aud = await apiGet("/audit", { query: { ...(tid ? { ticket: tid } : oid ? { op: oid } : {}), limit: 200 } });
      const found = (aud.items || []).find((x) => Number(x.seq) === target_seq);
      if (found) { ev = found; S.auditItems = S.auditItems || []; if (!S.auditItems.some((x) => Number(x.seq) === target_seq)) S.auditItems.push(found); }
    } catch { /* audit nedostupný — použijeme načítané */ }
    if (ev) oldHtml = `<pre class="codebox">${esc(JSON.stringify(ev.data || {}, null, 1))}\ndruh: ${esc(ev.kind || "")} · účinné ${fmtUs(ev.effective_us)}</pre>`;
    const ctx = t || (ev ? { id: ev.ticket, op: ev.op, account: ev.account } : null);
    if (!ctx || !ctx.id) return banner("Chýba kontext tiketu pre opravu.", "bad");
    // credit: decision_seq povinný v úplnej náhrade; ak chýba v poli, doplň z pôvodného eventu
    const { kind: ckind, rep } = correctReplacement(suffix, ctx, evd);
    if (ckind === "credit" && rep.decision_seq == null && ev) {
      const ds = ev.data && ev.data.decision_seq;
      if (Number.isSafeInteger(ds)) rep.decision_seq = ds;
    }
    const guard2 = guardCorrectReplacement(ckind, rep);
    if (guard2) return banner(guard2, "bad");
    const newHtml = `<pre class="codebox">${esc(JSON.stringify(rep, null, 1))}</pre>`;
    // Screens: expectedOverride s cieľovými verziami (fetch detailu tiketu/operácie)
    let expOverride = null, expAccounts = ctx.account ? [ctx.account] : [];
    try {
      let tv = null, ov = null;
      if (ctx.id) { const d2 = await apiGet("/tickets", { query: { id: ctx.id } }); const tt = (d2.items || [])[0] || d2.ticket; if (tt && Number.isSafeInteger(tt.version)) tv = tt.version; if (tt && tt.op) ctx.op = tt.op; }
      if (ctx.op) { const d3 = await apiGet("/operations", { query: { id: ctx.op } }); const oo = (d3.items || [])[0]; if (oo && Number.isSafeInteger(oo.version)) ov = oo.version; }
      expOverride = {};
      if (ov != null) expOverride.op = ov;
      if (tv != null) expOverride.ticket = tv;
      if (!Object.keys(expOverride).length) expOverride = null;
    } catch { /* verzie ostávajú z detailu */ }
    const opts = { title: `Oprava udalosti seq ${target_seq} (${ckind})`,
      summaryRows: [["Pôvodné", oldHtml], ["Opravené", newHtml], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
      accounts: expAccounts };
    opts.expectedOverride = expOverride;
    const r = await sendCommand("correct", { target_seq, reason, replacement: rep, evidence: evd }, opts);
    if (r) await afterOpCommand(oid || ctx.op);
  } else if (kind === "resolve_review") {
    const review = form.dataset.review;
    const reason = txt("rr-reason-" + review);
    const evd = readEvidence("rr-ev-" + review);
    if (!reason) return banner("Zadaj dôvod vyriešenia.", "bad");
    const r = await sendCommand("resolve_review", { review, reason, evidence: evd }, {
      title: "Vyriešiť revíziu", summaryRows: [["Revízia", esc(review)], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]] });
    if (r) await afterOpCommand(oid);
  }
}

/* ---------- externý tiket ---------- */
function externalFormHtml({ opId = "", ticketId = "", leg = null } = {}) {
  const bookKey = leg ? bookKeyOf(leg[0]) : "";
  const accts = leg ? [...S.accounts.values()].filter((a) => bookKeyOf(a.book) === bookKey) : [];
  const onlyAcct = accts.length === 1 ? accts[0].id : "";
  // HUD posiela natívny názov udalosti, ale outcome patrí k poradiu Inspectora.
  // Bez event.home/away nechaj všetky tri polia na obsluhu.
  const startVal = leg && Number.isFinite(+leg[10]) && +leg[10] > 0 ? localInputValue(+leg[10] * 1000000) : "";
  const v = (x) => esc(x ?? "");
  return `<form class="fin" id="form-external">
    ${leg ? `<p class="hint" role="status">Z HUD: <b>${v(leg[0])} · ${v(leg[7])} › ${v(leg[8])} › ${v(leg[9]) || "výber bez názvu"}</b>. Skontroluj konto a spôsob pripojenia. Prijatú sumu a kurz doplň podľa dokladu. Bez potvrdenia sa nič nezapíše.</p>` : ""}
    ${accountSelect("ext-account", "Konto", { preselect: onlyAcct })}
    <div class="field"><label for="ext-mode">Pripojiť</label>
      <select id="ext-mode">
        <option value="standalone">samostatne (nová operácia)</option>
        <option value="parent">k existujúcej operácii ako rodič (parent)</option>
        <option value="op" ${opId ? "selected" : ""}>k existujúcej nohe (op + ticket)</option>
      </select>
      <span class="hint">Server odmietne súčasne parent aj op. Pre „op+ticket“ musia natívne údaje sadnúť na cieľovú nohu. Ak už máš operáciu pre túto príležitosť, zvoľ jej režim namiesto samostatného zápisu.</span></div>
    <div class="field"><label for="ext-parent">Rodičovská operácia (parent, len v móde rodič)</label><input id="ext-parent" type="text" maxlength="80" autocomplete="off"></div>
    <div class="row2">
      <div class="field"><label for="ext-op">Operácia (len mód op+ticket)</label><input id="ext-op" type="text" value="${esc(opId)}" maxlength="80"></div>
      <div class="field"><label for="ext-ticket">Cieľový tiket (len s operáciou)</label><input id="ext-ticket" type="text" value="${esc(ticketId)}" maxlength="80"></div>
    </div>
    <h3>Snímka zápasu</h3>
    ${leg ? `<p class="hint">Stávkovka môže uvádzať účastníkov v opačnom poradí. Ručne doplň obe mená a výsledok v poradí z Inspectora. Pri pripojení k existujúcej nohe použi poradie danej operácie.</p>` : ""}
    <div class="row2">
      <div class="field"><label for="ext-sport">Šport</label><input id="ext-sport" type="text" maxlength="40"></div>
      <div class="field"><label for="ext-market">Kanonický trh</label><input id="ext-market" type="text" maxlength="80"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-home">Domáci</label><input id="ext-home" type="text" autocomplete="off" maxlength="120" required></div>
      <div class="field"><label for="ext-away">Hostia</label><input id="ext-away" type="text" autocomplete="off" maxlength="120" required></div>
    </div>
    ${datetimeField("ext-start", "Štart zápasu (nepovinné, sekundy)", { optional: true }).replace('value=""', `value="${esc(startVal)}"`)}
    <h3>Údaje z tiketu stávkovky</h3>
    ${bookSelect("ext-book", "Stávkovka", bookKey)}
    <div class="field"><label for="ext-outcome">Výsledok/výber (outcome)</label><input id="ext-outcome" type="text" autocomplete="off" maxlength="120" required>
      <span class="hint">„home“ označuje domácich, „away“ hostí podľa mien v snímke zápasu.</span></div>
    <div class="field"><label for="ext-desc">Popis tiketu</label><input id="ext-desc" type="text" value="${v(leg?.[9])}" maxlength="300"></div>
    <div class="row2">
      <div class="field"><label for="ext-fid">Natívne ID zápasu (nepovinné)</label><input id="ext-fid" type="text" value="${v(leg?.[2])}" maxlength="80"></div>
      <div class="field"><label for="ext-mid">Natívne ID trhu (nepovinné)</label><input id="ext-mid" type="text" value="${v(leg?.[3])}" maxlength="80"></div>
    </div>
    <div class="field"><label for="ext-sid">Natívne ID výberu (nepovinné)</label><input id="ext-sid" type="text" value="${v(leg?.[4])}" maxlength="80">
      <span class="hint">Bez natívnych ID sa záznam označí ako identity_unverified.</span></div>
    <div class="row2">
      <div class="field"><label for="ext-source">Zdroj (source, nepovinné)</label><input id="ext-source" type="text" value="${v(leg?.[1])}" maxlength="80"></div>
      <div class="field"><label for="ext-trace">Trace (nepovinné)</label><input id="ext-trace" type="text" maxlength="120"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-evname">Názov udalosti (event_name)</label><input id="ext-evname" type="text" value="${v(leg?.[7])}" maxlength="200"></div>
      <div class="field"><label for="ext-mname">Názov trhu (market_name)</label><input id="ext-mname" type="text" value="${v(leg?.[8])}" maxlength="200"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-sname">Názov výberu (selection_name)</label><input id="ext-sname" type="text" value="${v(leg?.[9])}" maxlength="200"></div>
      <div class="field"><label for="ext-period">Obdobie (period)</label><input id="ext-period" type="text" maxlength="80"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-unit">Jednotka (unit)</label><input id="ext-unit" type="text" maxlength="40"></div>
      <div class="field"><label for="ext-line">Čiara (line)</label><input id="ext-line" type="text" maxlength="40"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-orient">Orientácia (orientation)</label><input id="ext-orient" type="text" maxlength="80"></div>
      <div class="field"><label for="ext-cond">Podmienky (conditions)</label><input id="ext-cond" type="text" maxlength="300"></div>
    </div>
    <div class="row2">
      <div class="field"><label for="ext-comp">Súťaž (competition, snapshot)</label><input id="ext-comp" type="text" value="${v(leg?.[11])}" maxlength="200"></div>
      <div class="field"><label for="ext-evid">ID udalosti (event_id, snapshot)</label><input id="ext-evid" type="text" maxlength="80"></div>
      <p class="hint">Otvorený tiket bez ID udalosti alebo trhu blokuje ďalšie návrhy vkladov. Bez týchto údajov sa nedá overiť celkový limit pre zápas a trh.</p>
    </div>
    <div class="field"><label for="ext-sub">Skutočnosť</label>
      <select id="ext-sub"><option value="accepted">prijatý</option><option value="rejected">odmietnutý</option><option value="unknown">nepoznám / neistý</option></select></div>
    <div id="ext-accepted-fields">
      <div class="field"><label for="ext-extid">Externé ID tiketu</label><input id="ext-extid" type="text" maxlength="120"></div>
      <div class="field"><label for="ext-minor">Prijatá suma (v mene konta)</label><input id="ext-minor" type="text" inputmode="decimal"></div>
      <div class="field"><label for="ext-odds">Prijatý kurz</label><input id="ext-odds" type="text" inputmode="decimal"></div>
      ${datetimeField("ext-acc-at", "Čas prijatia")}
    </div>
    <div id="ext-other-fields" hidden>
      <div class="field"><label for="ext-reason">Dôvod (odmietnutie / neistota)</label><input id="ext-reason" type="text" maxlength="400"></div>
      ${datetimeField("ext-eff-at", "Čas účinku")}
      <div class="field"><label for="ext-upper">Horná hranica sumy (neistota)</label><input id="ext-upper" type="text" inputmode="decimal">
        <span class="hint">Bez hornej hranice sa celé konto zablokuje pre nové použitie.</span></div>
    </div>
    ${evidenceFields("ext-ev")}
    <div class="row"><button type="submit" class="btn primary" ${disAttr("record_external")} data-action="record-external">Zapísať externý tiket</button></div>
  </form>`;
}
function bindExternalForm(opts = {}) {
  const slot = $("#external-form-slot"); if (!slot) return;
  slot.innerHTML = externalFormHtml(opts);
  $("#ext-sub").addEventListener("change", (e) => {
    const acc = e.target.value === "accepted";
    $("#ext-accepted-fields").hidden = !acc; $("#ext-other-fields").hidden = acc;
  });
  $("#form-external").addEventListener("submit", async (e) => {
    e.preventDefault();
    const account = $("#ext-account").value;
    const a = acctOf(account); if (!a) return banner("Vyber konto.", "bad");
    const sc = a.scale ?? 2;
    const submission = $("#ext-sub").value;
    const bookKey = $("#ext-book").value; if (!bookKey) return banner("Vyber stávkovku.", "bad");
    if (a.book !== bookKey) return banner("Stávkovka sa nezhoduje s kontom.", "bad");
    const hasNative = ["ext-fid", "ext-mid", "ext-sid"].some((id) => document.getElementById(id).value.trim());
    const native = { bookmaker: bookKey, outcome: $("#ext-outcome").value.trim(), description: $("#ext-desc").value.trim() };
    const putNative = (key, id) => { const v = document.getElementById(id)?.value.trim(); if (v) native[key] = v; };
    putNative("source", "ext-source"); putNative("fixture", "ext-fid"); putNative("market_id", "ext-mid");
    putNative("selection_id", "ext-sid"); putNative("trace", "ext-trace"); putNative("market_name", "ext-mname");
    putNative("event_name", "ext-evname"); putNative("selection_name", "ext-sname"); putNative("period", "ext-period");
    putNative("unit", "ext-unit"); putNative("line", "ext-line"); putNative("orientation", "ext-orient"); putNative("conditions", "ext-cond");
    const snapshot = { sport: $("#ext-sport").value.trim(), home: $("#ext-home").value.trim(), away: $("#ext-away").value.trim(), canonical_market: $("#ext-market").value.trim() };
    const startUs = dt("ext-start"); if (startUs) snapshot.start = startUs / 1e6;
    const comp = $("#ext-comp").value.trim(); if (comp) snapshot.competition = comp;
    const evid = $("#ext-evid").value.trim(); if (evid) snapshot.event_id = evid;
    const evd = readEvidence("ext-ev");
    const details = { evidence: evd };
    if (submission === "accepted") {
      details.external_id = $("#ext-extid").value.trim();
      details.accepted_minor = parseMinor($("#ext-minor").value || "", sc);
      details.accepted_odds = canonOdds($("#ext-odds").value || "");
      details.accepted_us = dt("ext-acc-at");
      if (!details.external_id || details.accepted_minor == null || details.accepted_minor <= 0 || !details.accepted_odds || !details.accepted_us) return banner("Pri prijatí vyplň externé ID, sumu, kurz a čas.", "bad");
    } else {
      details.reason = $("#ext-reason").value.trim();
      details.effective_us = dt("ext-eff-at");
      if (!details.reason || !details.effective_us) return banner("Zadaj dôvod a čas účinku.", "bad");
      if (submission === "unknown") { const u = parseMinor($("#ext-upper").value || "", sc); if (u != null) details.upper_minor = u; }
    }
    const data = { account, snapshot, native, submission, details };
    const mode = $("#ext-mode").value;
    const opId = $("#ext-op").value.trim(); const tkId = $("#ext-ticket").value.trim();
    const parentId = $("#ext-parent").value.trim();
    if (mode === "parent") {
      if (!parentId) return banner("V móde rodič zadaj parent operáciu.", "bad");
      if (opId || tkId) return banner("Mód rodič nesmie mať súčasne op/ticket — vyber jeden spôsob pripojenia.", "bad");
      data.parent = parentId;
    } else if (mode === "op") {
      if (!opId || !tkId) return banner("V móde op+ticket vyplň obe polia op aj ticket.", "bad");
      data.op = opId; data.ticket = tkId;
    }
    const r = await sendCommand("record_external", data, {
      title: "Zaevidovať externý tiket", summaryRows: [["Konto", esc(acctLabel(account))], ["Skutočnosť", esc(submission)],
        ["Domáci", esc(snapshot.home)], ["Hostia", esc(snapshot.away)], ["Výsledok", esc(native.outcome)],
        ["Tiket", `${esc(native.bookmaker)} · ${esc(native.description)}`],
        ["Pripojenie", mode === "parent" ? "parent " + esc(parentId) : mode === "op" ? "op+ticket " + esc(opId) + "/" + esc(tkId) : "samostatne"],
        ["Identita", hasNative ? "natívne ID zadané" : "identity_unverified (bez natívnych ID)"], ["Doklad", evSummary(evd)]],
      accounts: [account] });
    if (r) { banner("Externý tiket zapísaný.", "ok"); if (S.view === "operation" && S.opId) await afterOpCommand(S.opId); else await renderView(true); }
  });
}

/* ---------- tikety ---------- */
// Životnosť je viazaná na konkrétny formulár filtrov v DOM. Mimo zobrazenej
// strany môže čakať iba jeden formulár, ktorý dostal stale_version.
const ticketPages = new WeakMap();

function discardTicketPage() {
  const filters = $("#ticket-filters"), page = ticketPages.get(filters);
  if (page) page.pending = null;
  ticketPages.delete(filters);
}

function legacyRecorded(action, viewSeq) {
  if (S.view !== "tickets" || viewSeq !== S.renderSeq ||
      (action !== "legacy_confirm" && action !== "legacy_exclude")) return;
  // Úspech je definitívny aj vtedy, keď následný GET zlyhá.
  const slot = $("#legacy-slot"), more = $("[data-action='tickets-more']");
  if (slot) slot.innerHTML = "";
  if (more) more.disabled = true;
  S.ticketCursor = null;
}

function cancelPendingTicket(page) {
  if (!page.pending) return "";
  page.pending = null;
  return " Čakajúci vstup bol zrušený.";
}

function ticketRefreshFailed(page, seq, conflict, retryPage = false) {
  Object.assign(page, { seq, overviewSeq: null, loading: false });
  const slot = $("#legacy-slot");
  if (!conflict && !page.blocked && !slot?.inert) {
    const note = retryPage && page.pending
      ? " Rozpracovaný vstup čaká. Znova zvoľ „Načítať ďalšie tikety“."
      : cancelPendingTicket(page);
    return banner("Tikety sa nepodarilo obnoviť. Zobrazené údaje sú pôvodné." + note, "bad");
  }
  // Po odmietnutí nesmie starý formulár odoslať ďalší príkaz. Hodnoty ostanú na skopírovanie.
  page.pending = null;
  page.blocked = true;
  if (slot) {
    slot.inert = false;
    slot.dataset.stale = "1";
    for (const action of ["legacy_confirm", "legacy_exclude"]) {
      for (const form of $$(`[data-form='${action}']`, slot)) {
        for (const el of form.elements) {
          if (["text", "number", "datetime-local"].includes(el.type)) el.readOnly = true;
          else el.disabled = true;
        }
      }
    }
  }
  banner((conflict?.rejection || "Nič sa nezapísalo.") + " Aktuálne údaje sa nepodarilo načítať. Pôvodné vstupy sú len na čítanie. Pred opätovným otvorením Tiketov si ich skopíruj.", "bad");
}

function legacyIdentity(t, action) {
  if (!t?.id || !t.op || !acctOf(t.account) || t.legacy_status !== "unreviewed" ||
      typeof t.id !== "string" || typeof t.op !== "string" || typeof t.account !== "string" ||
      !["unknown", "legacy_unverified"].includes(t.submission) || !actionAllowed(action) ||
      (t.allowed_actions !== undefined && (!Array.isArray(t.allowed_actions) || !t.allowed_actions.includes(action))) ||
      !Number.isSafeInteger(t.version) || !Number.isSafeInteger(t.op_version) ||
      !Array.isArray(t.decisions) || t.decisions.length || t.result !== "none") return null;
  return JSON.stringify([t.id, action, t.op, t.account, t.book, t.submission]);
}

function legacyForms(items) {
  const slot = $("#legacy-slot");
  if (!slot) return [];
  const tickets = new Map();
  for (const t of items) {
    const id = String(t.id);
    tickets.set(id, tickets.has(id) ? null : t);
  }
  const forms = [], ids = new Set(), duplicates = new Set();
  for (const action of ["legacy_confirm", "legacy_exclude"]) {
    for (const form of $$(`[data-form='${action}']`, slot)) {
      for (const el of form.elements) {
        if (el.id && ids.has(el.id)) duplicates.add(el.id);
        ids.add(el.id);
      }
      const ticket = form.dataset.ticket, key = legacyIdentity(tickets.get(ticket), action);
      if (!key || (S.ticket?.id === ticket && legacyIdentity(S.ticket, action) !== key)) continue;
      forms.push({ form, key, ticket, action });
    }
  }
  return forms.filter(({ form }) => !Array.from(form.elements).some(el => duplicates.has(el.id)));
}

function captureLegacyEdits(items) {
  const edits = new Map();
  for (const { form, key, ticket, action } of legacyForms(items)) {
    const fields = [];
    Array.from(form.elements).forEach((el, index) => {
      if (el.dataset.edited && ["text", "number", "datetime-local", "select-one"].includes(el.type)) {
        fields.push({ index, id: el.id, type: el.type, value: el.value });
      }
    });
    if (fields.length) edits.set(key, { key, ticket, action, fields,
      decisions: form.querySelectorAll("[data-lgd-result]").length,
      credits: form.querySelectorAll("[data-lgc-cost]").length });
  }
  return edits;
}

function ticketFilters() {
  const q = {};
  for (const name of ["account", "book", "basis", "credit", "from", "to", "state", "result", "sport"]) {
    const value = $("#f-" + name)?.value;
    if (value) q[name === "credit" ? "credit_pending" : name] = value;
  }
  return q;
}

// Server viaže kurzor iba na čas a ID. Filter a snímku preto over aj po návrate GET.
function sameTicketPage(page, filter) {
  return page === ticketPages.get($("#ticket-filters")) && page.generation === S.generation &&
    page.seq === S.renderSeq && page.filter === filter && page.cursor === S.ticketCursor &&
    !!page.cursor && Number.isSafeInteger(page.asOf) && page.asOf === S.ticketAsOf;
}

function rejectTicketPage(page) {
  page.loading = false;
  banner("Filter alebo snímka tiketov sa zmenili. Použi „Filtrovať“ na načítanie prvej strany." + cancelPendingTicket(page), "bad");
}

async function renderTickets(more = false, seq = null, ticketConflict = null) {
  if (!S.key || S.view !== "tickets") return;
  const previous = ticketPages.get($("#ticket-filters"));
  // Prebiehajúca obnova prečíta aktuálne filtre až po prijatí verzií konta a control.
  if (seq === null && previous?.overviewSeq === S.renderSeq) return;
  if (seq === null && previous?.blocked) return renderView(true);
  if (seq === null) seq = more ? S.renderSeq : ++S.renderSeq;
  const generation = S.generation;
  const current = () => S.key && S.view === "tickets" && generation === S.generation && seq === S.renderSeq;
  const q = ticketFilters();
  const filter = JSON.stringify(q);
  if (more) {
    if (!previous || previous.seq !== seq || (!S.ticketCursor && !previous.pending)) return;
    if (previous.loading) {
      if (previous.pending) banner("Strana sa už načítava." + cancelPendingTicket(previous), "bad");
      return;
    }
    if (!sameTicketPage(previous, filter)) return rejectTicketPage(previous);
    previous.loading = true;
    q.cursor = previous.cursor;
    q.as_of_seq = previous.asOf;
  } else if (previous?.pending) {
    banner("Tikety sa načítavajú od začiatku." + cancelPendingTicket(previous), "bad");
  }
  let d;
  try {
    d = await apiGet("/tickets", { query: { limit: 50, ...q } });
    if (!Array.isArray(d?.items) || d.items.some(t => !t?.id) ||
        ((more || ticketConflict) && (!Number.isSafeInteger(d.as_of_seq) || d.as_of_seq < 0)) ||
        (d.next_cursor != null && (typeof d.next_cursor !== "string" || !d.next_cursor || d.next_cursor === q.cursor))) {
      throw new Error("Neplatná strana tiketov.");
    }
  } catch (e) {
    if (!current()) return;
    // Iba výpadok spojenia. HTTP odmietnutie ani chybná odpoveď nepotvrdzujú platnosť strany.
    const retryPage = more && d === undefined && !e.status && sameTicketPage(previous, JSON.stringify(ticketFilters()));
    if (previous) return ticketRefreshFailed(previous, seq, ticketConflict, retryPage);
    banner("Tikety sa nepodarilo načítať: " + e.message, "bad");
    return;
  }
  if (!current()) return;
  if (more && (!sameTicketPage(previous, JSON.stringify(ticketFilters())) || d.as_of_seq !== previous.asOf)) {
    return rejectTicketPage(previous);
  }
  if (ticketConflict && previous &&
      ((ticketConflict.rejection && previous.filter !== filter) || filter !== JSON.stringify(ticketFilters()))) {
    return ticketRefreshFailed(previous, seq, ticketConflict);
  }
  let edits = new Map(), pending = null;
  if (previous && !previous.blocked && previous.filter === filter && (ticketConflict || more)) {
    // Čítaj až tesne pred výmenou DOM, vrátane úprav počas čakania na GET.
    edits = captureLegacyEdits(S.ticketItems || []);
    pending = ticketConflict
      ? [...edits.values()].find(e => e.ticket === ticketConflict.ticket && e.action === ticketConflict.action)
      : previous.pending;
    if (pending) edits.set(pending.key, pending);
  }
  discardTicketPage();
  const items = d.items, nextCursor = d.next_cursor || null;
  if (!more || S.ticketAsOf == null) S.ticketAsOf = d.as_of_seq ?? null;
  S.ticketCursor = nextCursor;
  S.ticketItems = more ? [...(S.ticketItems || []), ...items] : items;
  const { account: fAcct, book: fBook, basis: fBasis, credit_pending: fCredit, from: fFrom,
    to: fTo, state: fState, result: fResult, sport: fSport } = q;
  const opts = (sel, pairs) => pairs.map(([v, t]) => `<option value="${v}"${v === sel ? " selected" : ""}>${t}</option>`).join("");
  const rows = (S.ticketItems || items).map((t) => {
    const a = acctOf(t.account);
    const cur = a ? a.currency : "EUR", sc = a ? (a.scale ?? 2) : 2;
    const rejNote = t.submission === "rejected"
      ? `<div class="dim">${esc(t.reject_reason || "odmietnuté")}${t.attempted_minor != null ? " · pokus " + fmtMinor(t.attempted_minor, cur, sc) : ""}${t.declared_odds ? " @ " + esc(t.declared_odds) : ""}${t.rejected_us ? " · " + fmtUs(t.rejected_us).slice(0, 16) : ""}</div>` : "";
    const openRevCount = (t.reviews || []).filter((r) => !r.resolved_seq).length;
    const revTag = openRevCount ? ` <span class="tag warn">${openRevCount}× revízia</span>` : "";
    return `<tr class="clickable" tabindex="0" data-open-ticket="${esc(t.id)}">
      <td class="mono">${esc(t.id)}</td><td>${esc((a && acctLabel(t.account)) || t.book || t.account || "—")}</td>
      <td><span class="tag">${esc(t.submission || t.state || "?")}</span> <span class="tag">${esc(t.result || "none")}</span>${revTag}${rejNote}</td>
      <td class="num mono">${t.accepted_minor != null && a ? fmtMinor(t.accepted_minor, a.currency, a.scale) : (t.submission === "rejected" && t.attempted_minor != null && a ? fmtMinor(t.attempted_minor, a.currency, a.scale) : "—")}</td>
      <td class="num mono">${t.open_minor != null && a ? fmtMinor(t.open_minor, a.currency, a.scale) : "—"}</td>
      <td class="num mono">${(t.pnl_minor ?? t.pnl) != null && a ? fmtMinor(t.pnl_minor ?? t.pnl, a.currency, a.scale) : "—"}</td>
      <td>${t.op ? `<a href="#" data-open-op="${esc(t.op)}">operácia</a>` : "—"}</td></tr>`;
  }).join("");
  const allTicketItems = S.ticketItems || items;
  const legacyTickets = allTicketItems.filter(t => t.legacy_status === "unreviewed" && !hasSubmissionConflict(t.id));
  const isRejectedMode = fBasis === "rejected" || fState === "rejected";
  viewEl().innerHTML = `
  <section class="card"><div class="bt-head-row"><h2>Tikety${isRejectedMode ? " — odmietnuté (drilldown)" : ""}</h2>
      <div class="bt-pills"><button type="button" class="btn sm${isRejectedMode ? " primary" : ""}" data-action="tickets-rejected">Odmietnuté tikety</button>
      ${isRejectedMode ? `<button type="button" class="btn sm" data-action="tickets-all">Všetky tikety</button>` : ""}</div></div>
    <form class="filters" id="ticket-filters">
      <div class="field"><label for="f-account">Konto</label><select id="f-account"><option value="">všetky</option>${[...S.accounts.keys()].map((id) => `<option value="${esc(id)}"${id === fAcct ? " selected" : ""}>${esc(acctLabel(id))}</option>`).join("")}</select></div>
      <div class="field"><label for="f-book">Stávkovka</label><select id="f-book">${opts(fBook, [["", "všetky"], ...BOOKS.map((kk) => [kk, bookLabel(kk)])])}</select></div>
      <div class="field"><label for="f-basis">Základ</label><select id="f-basis">${opts(fBasis, [["", "všetko"], ["accepted", "prijaté"], ["rejected", "odmietnuté"], ["decision", "s rozhodnutím"], ["credited", "s platbou"]])}</select></div>
      <div class="field"><label for="f-credit">Platba</label><select id="f-credit">${opts(fCredit, [["", "všetko"], ["1", "čaká platba"], ["0", "bez čakajúcej"]])}</select></div>
      <div class="field"><label for="f-state">Podanie</label><select id="f-state"><option value="">všetko</option>${["planned","preparing","prepared","awaiting_manual","intent_recorded","attempted","unknown","accepted","rejected","not_submitted"].map((v2) => `<option value="${v2}"${v2 === fState ? " selected" : ""}>${v2}</option>`).join("")}</select></div>
      <div class="field"><label for="f-result">Výsledok</label><select id="f-result"><option value="">všetko</option>${["none","open","won","lost","cancelled","void","refunded","cash_out"].map((v2) => `<option value="${v2}"${v2 === fResult ? " selected" : ""}>${v2}</option>`).join("")}</select></div>
      <div class="field"><label for="f-sport">Šport</label><input id="f-sport" maxlength="40" value="${esc(fSport || "")}"></div>
      <div class="field"><label for="f-from">Od (dátum)</label><input id="f-from" type="date" value="${esc(fFrom || "")}"></div>
      <div class="field"><label for="f-to">Do (bez, dátum)</label><input id="f-to" type="date" value="${esc(fTo || "")}"></div>
      <button type="submit" class="btn primary">Filtrovať</button>
    </form>
    ${rows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Tiket</th><th>Konto</th><th>Podanie / výsledok</th><th class="num">${isRejectedMode ? "Pokus / Prijaté" : "Prijaté"}</th><th class="num">Otvorené</th><th class="num">P/L</th><th>Pôvod</th></tr>${rows}</table></div>`
      : `<p class="muted">Podľa filtra nič.</p>`}
    <p class="hint">K seq ${esc(S.ticketAsOf ?? "—")}${S.ticketCursor ? "" : " · toto je prvá strana"}</p>
    <div class="row"><button type="button" class="btn" data-action="open-external-tickets">Zaevidovať externý tiket</button>
    ${nextCursor ? `<button type="button" class="btn" data-action="tickets-more">Načítať ďalšie tikety</button>` : ""}</div>
    <section id="external-slot" hidden><h3>Externý tiket</h3><div id="external-form-slot"></div></section>
  </section>
  <section class="card" id="ticket-detail-slot"><h2>Detail tiketu</h2><p class="muted">Klikni na riadok.</p></section>
  ${legacyTickets.length ? `<section class="card"><h2>Tikety na overenie po migrácii</h2><div id="legacy-slot"></div></section>` : ""}`;
  const filters = $("#ticket-filters");
  const page = { seq, generation, filter, cursor: nextCursor, asOf: S.ticketAsOf, pending: null };
  if (pending && nextCursor && Number.isSafeInteger(page.asOf) && !allTicketItems.some(t => String(t.id) === pending.ticket)) {
    page.pending = pending;
  }
  ticketPages.set(filters, page);
  for (const event of ["input", "change"]) {
    filters.addEventListener(event, () => {
      if (page.pending) banner("Filter sa zmenil." + cancelPendingTicket(page), "bad");
    });
  }
  filters.addEventListener("submit", (e) => { e.preventDefault(); renderTickets(); });
  if (legacyTickets.length) renderLegacyForms(legacyTickets, edits);
  if (pending && more) {
    if (page.pending) banner("Rozpracovaný vstup čaká. Načítaj ďalšiu stranu.");
    else if (edits.has(pending.key)) banner("Čakajúci vstup bol zrušený. Zhodný tiket na overenie sa nenašiel.", "bad");
    else banner("Rozpracovaný vstup bol obnovený. Skontroluj aktuálne údaje a znova ho potvrď.");
  }
  edits.clear();
}

function renderLegacyForms(legacyTickets, edits = null) {
  const slot = $("#legacy-slot"); if (!slot) return;
  slot.innerHTML = legacyTickets.map((t) => `
    <details><summary>${esc(acctLabel(t.account))} · tiket ${esc(t.id)} — potvrdiť alebo vylúčiť</summary>
      <form class="fin" data-form="legacy_confirm" data-ticket="${esc(t.id)}">
        <h3>Potvrdiť skutočnosť (legacy_confirm)</h3>
        <div class="field"><label for="lg-ext-${esc(t.id)}">Externé ID</label><input id="lg-ext-${esc(t.id)}" type="text" maxlength="120"></div>
        <div class="field"><label for="lg-minor-${esc(t.id)}">Prijatá suma (v mene konta)</label><input id="lg-minor-${esc(t.id)}" type="text" inputmode="decimal"></div>
        <div class="field"><label for="lg-odds-${esc(t.id)}">Prijatý kurz</label><input id="lg-odds-${esc(t.id)}" type="text" inputmode="decimal"></div>
        ${datetimeField("lg-acc-at-" + t.id, "Čas prijatia")}
        <h4>Rozhodnutia</h4><div data-lg-decisions="${esc(t.id)}"></div>
        <div class="row"><button type="button" class="btn" data-action="lg-add-decision" data-ticket="${esc(t.id)}">Pridať rozhodnutie</button></div>
        <h4>Platby</h4><div data-lg-credits="${esc(t.id)}"></div>
        <div class="row"><button type="button" class="btn" data-action="lg-add-credit" data-ticket="${esc(t.id)}">Pridať platbu</button></div>
        ${evidenceFields("lg-ev-" + t.id)}
        <div class="row"><button type="submit" class="btn primary" ${disAttr("legacy_confirm")} data-action="legacy-confirm" data-ticket="${esc(t.id)}">Potvrdiť legacy tiket</button></div>
      </form>
      <form class="fin" data-form="legacy_exclude" data-ticket="${esc(t.id)}">
        <div class="field"><label for="lx-reason-${esc(t.id)}">Dôvod vylúčenia</label><input id="lx-reason-${esc(t.id)}" type="text" required maxlength="400"></div>
        ${evidenceFields("lx-ev-" + t.id)}
        <div class="row"><button type="submit" class="btn danger" ${disAttr("legacy_exclude")} data-action="legacy-exclude" data-ticket="${esc(t.id)}">Vylúčiť legacy tiket</button></div>
      </form></details>`).join("");
  function addRow(form, action) {
    const tid = form.dataset.ticket;
    if (action === "lg-add-decision") {
      const box = form.querySelector("[data-lg-decisions]");
      const idx = box.querySelectorAll("[data-lgd-result]").length;
      box.insertAdjacentHTML("beforeend", `<div class="row2">
        <div class="field"><label>Výsledok rozhodnutia ${idx + 1}</label><select data-lgd-result="${idx}"><option value="won">výherný</option><option value="lost">prehrávajúci</option><option value="void">void</option><option value="refunded">vratka</option></select></div>
        <div class="field"><label>K rozhodnutia ${idx + 1} (v mene konta)</label><input data-lgd-cost="${idx}" type="text" inputmode="decimal"></div></div>
        ${datetimeField("lgd-at-" + tid + "-" + idx, "Čas rozhodnutia " + (idx + 1))}
        ${evidenceFields("lgd-ev-" + tid + "-" + idx)}`);
    }
    if (action === "lg-add-credit") {
      const box = form.querySelector("[data-lg-credits]");
      const idx = box.querySelectorAll("[data-lgc-cost]").length;
      box.insertAdjacentHTML("beforeend", `<div class="row2">
        <div class="field"><label>Číslo rozhodnutia pre platbu ${idx + 1}<input data-lgc-dec="${idx}" type="number" min="1" step="1" required value="1"></label></div>
        <div class="field"><label>K platby ${idx + 1}</label><input data-lgc-cost="${idx}" type="text" inputmode="decimal"></div></div>
        <div class="row2">
        <div class="field"><label>Hrubá suma P ${idx + 1}</label><input data-lgc-gross="${idx}" type="text" inputmode="decimal"></div>
        <div class="field"><label>Poplatok F ${idx + 1}</label><input data-lgc-fee="${idx}" type="text" inputmode="decimal" value="0"></div></div>
        ${datetimeField("lgc-at-" + tid + "-" + idx, "Čas pripísania " + (idx + 1))}
        ${evidenceFields("lgc-ev-" + tid + "-" + idx)}`);
    }
  }
  slot.addEventListener("click", (e) => {
    const button = e.target.closest("[data-action]");
    if (button?.form) addRow(button.form, button.dataset.action);
  });
  if (edits?.size) {
    for (const { form, key } of legacyForms(S.ticketItems)) {
      const edit = edits.get(key);
      if (!edit) continue;
      for (let i = 0; i < edit.decisions; i++) addRow(form, "lg-add-decision");
      for (let i = 0; i < edit.credits; i++) addRow(form, "lg-add-credit");
      // Rovnaká šablóna a počet riadkov určujú aj pozície polí bez ID.
      for (const { index, id, type, value } of edit.fields) {
        const el = form.elements[index];
        if (!el || el.id !== id || el.type !== type) continue;
        el.value = value;
        el.dataset.edited = "1";
      }
      edits.delete(key);
    }
  }
  slot.querySelectorAll("[data-form='legacy_confirm']").forEach((form) => form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (slot.inert || slot.dataset.stale || slot !== $("#legacy-slot")) return;
    const tid = form.dataset.ticket;
    const t = legacyTickets.find((x) => String(x.id) === String(tid));
    const a = t ? acctOf(t.account) : null; const sc = a ? (a.scale ?? 2) : 2;
    const evd = readEvidence("lg-ev-" + tid);
    const accept = {};
    const ext = document.getElementById("lg-ext-" + tid).value.trim();
    if (ext) accept.external_id = ext;
    const minor = parseMinor(document.getElementById("lg-minor-" + tid).value || "", sc);
    if (minor != null) accept.accepted_minor = minor;
    const odds = canonOdds(document.getElementById("lg-odds-" + tid).value || "");
    if (odds) accept.accepted_odds = odds;
    const accUs = dt("lg-acc-at-" + tid);
    if (accUs) accept.accepted_us = accUs;
    accept.evidence = evd;
    const decisions = []; const credits = []; const badFees = [];
    slot.querySelectorAll(`[data-lgd-result]`).forEach((sel) => {
      const tid2 = sel.closest("[data-form='legacy_confirm']").dataset.ticket;
      if (tid2 !== tid) return;
      const idx = sel.dataset.lgdResult;
      decisions.push({ result: sel.value, cost_minor: parseMinor(form.querySelector(`[data-lgd-cost="${idx}"]`).value || "", sc),
        decided_us: dt("lgd-at-" + tid + "-" + idx), evidence: readEvidence("lgd-ev-" + tid + "-" + idx) });
    });
    slot.querySelectorAll(`[data-lgc-cost]`).forEach((inp) => {
      const f2 = inp.closest("[data-form='legacy_confirm']");
      if (!f2 || f2.dataset.ticket !== tid) return;
      const idx = inp.dataset.lgcCost;
      const feeInput = form.querySelector(`[data-lgc-fee="${idx}"]`);
      const fee_minor = readFee(feeInput, sc);
      if (fee_minor == null) badFees.push(feeInput);
      credits.push({ decision_index: Number(form.querySelector(`[data-lgc-dec="${idx}"]`).value) - 1,
        cost_minor: parseMinor(inp.value || "", sc), gross_minor: parseMinor(form.querySelector(`[data-lgc-gross="${idx}"]`).value || "", sc),
        fee_minor,
        credited_us: dt("lgc-at-" + tid + "-" + idx), evidence: readEvidence("lgc-ev-" + tid + "-" + idx) });
    });
    if (badFees.length) return rejectFee(badFees[0]);
    const r = await sendCommand("legacy_confirm", { ticket: tid, accept, decisions, credits }, {
      title: "Potvrdiť pôvodný tiket", summaryRows: [["Tiket", esc(tid)], ["Prijatie", esc(ext)],
        ["Vklad a kurz", `${fmtMinor(minor, a.currency, sc)} @ ${esc(odds)}`],
        ["Rozhodnutia a platby", `<pre class="codebox">${esc(JSON.stringify({decisions, credits}, null, 1))}</pre>`], ["Doklad", evSummary(evd)]],
      accounts: [t.account], expectedOverride: {op: t.op_version, ticket: t.version} });
    if (r) await renderTickets();
  }));
  slot.querySelectorAll("[data-form='legacy_exclude']").forEach((form) => form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (slot.inert || slot.dataset.stale || slot !== $("#legacy-slot")) return;
    const tid = form.dataset.ticket;
    const reason = document.getElementById("lx-reason-" + tid).value.trim();
    const evd = readEvidence("lx-ev-" + tid);
    const tRow = legacyTickets.find((t) => t.id === tid);
    const r = await sendCommand("legacy_exclude", { ticket: tid, reason, evidence: evd }, {
      title: "Vylúčiť legacy tiket", summaryRows: [["Tiket", esc(tid)], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
      accounts: [tRow.account], expectedOverride: {op: tRow.op_version, ticket: tRow.version} });
    if (r) await renderTickets();
  }));
}

async function showTicketDetail(tid) {
  const slot = $("#ticket-detail-slot"); if (!slot) return;
  try {
    const d = await apiGet("/tickets", { query: { id: tid } });
    const t = (d.items || [])[0] || d.ticket;
    if (!t) { slot.innerHTML = "<h2>Detail tiketu</h2><p class='muted'>Nenašiel sa.</p>"; return; }
    const blocked = hasSubmissionConflict(t.id);
    if (Number.isSafeInteger(t.version)) S.versions.ticket = t.version;
    S.ticket = t;
    if (t.op) S.opId = t.op;
    const a = acctOf(t.account); const cur = a ? a.currency : "EUR", sc = a ? (a.scale ?? 2) : 2;
    const decs = (t.decisions || []).map((x) => `<tr><td class="mono">${esc(x.seq)}</td><td>${esc(x.result || "")}</td>
      <td class="num mono">${x.cost_minor != null ? fmtMinor(x.cost_minor, cur, sc) : "—"}</td><td>${x.credited ? '<span class="tag ok">kredito­vané</span>' : '<span class="tag warn">čaká platba</span>'}</td></tr>`).join("");
    const openRevs = (t.reviews || []).filter((r) => !r.resolved_seq);
    const rejDetail = t.submission === "rejected"
      ? `<dt>Odmietnutie</dt><dd><span class="tag bad">odmietnuté</span> ${esc(t.reject_reason || "bez dôvodu")} · pokus ${t.attempted_minor != null ? fmtMinor(t.attempted_minor, cur, sc) : (t.declared_minor != null ? fmtMinor(t.declared_minor, cur, sc) : "—")} @ ${esc(t.declared_odds || t.planned_odds || "—")} · ${t.rejected_us ? fmtUs(t.rejected_us) : "—"}</dd>` : "";
    const revDetail = openRevs.length
      ? `<dt>Otvorené revízie</dt><dd>${openRevs.map((r) => `<span class="mono">${esc(r.id)}</span> ${esc(r.reason)} ${reviewAgeBadge(r, S.overview?.as_of_us)}`).join("<br>")}</dd>` : "";
    slot.innerHTML = `<h2>Detail tiketu ${esc(t.id)}</h2>
      <dl class="kv"><dt>Podanie / výsledok</dt><dd><span class="tag">${esc(t.submission || "?")}</span> <span class="tag">${esc(t.result || "none")}</span></dd>
      <dt>Pôvodná operácia</dt><dd>${t.op ? `<a href="#" data-open-op="${esc(t.op)}">${esc(t.op)}</a>` : "—"}</dd>
      <dt>Stávkovka / konto</dt><dd>${esc(t.book ? bookLabel(t.book) : (a ? bookLabel(a.book) : "—"))} · ${esc(a ? acctLabel(t.account) : (t.account || "—"))}</dd>
      <dt>Doklad</dt><dd>${esc(t.external_id || "—")}${t.evidence ? " · " + evSummary(t.evidence) : ""}</dd>
      <dt>Plán / skutočnosť</dt><dd>${t.planned_minor != null ? fmtMinor(t.planned_minor, cur, sc) + " @ " + esc(t.planned_odds || "?") : "—"} → ${t.accepted_minor != null ? fmtMinor(t.accepted_minor, cur, sc) + " @ " + esc(t.accepted_odds || "?") : "—"}</dd>
      ${rejDetail}${revDetail}
      <dt>Otvorené / P/L</dt><dd class="mono">${t.open_minor != null ? fmtMinor(t.open_minor, cur, sc) : "—"} / ${t.pnl != null ? fmtMinor(t.pnl, cur, sc) : "—"}</dd></dl>
      ${decs ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Seq</th><th>Výsledok</th><th class="num">K</th><th>Platba</th></tr>${decs}</table></div>` : ""}
      <div class="row"><button type="button" class="btn" data-action="open-audit-ticket" data-ticket="${esc(t.id)}">História (audit)</button>
      ${blocked ? "" : '<button type="button" class="btn" data-action="scroll-correct">Opraviť záznam (v audite)</button>'}</div>
      ${blocked ? submissionWarning : `<div id="ticket-correct-slot">${correctHtml(t)}</div>`}`;
    const cf = slot.querySelector("[data-form='correct']");
    if (cf) {
      cf.dataset.op = t.op || "";
      cf.addEventListener("submit", async (e) => {
        e.preventDefault();
        S.ticket = t;
        const seqEl = cf.querySelector("[id^='corr-seq-']");
        const suffix = seqEl.id.replace("corr-seq-", "");
        const target_seq = Number(seqEl.value);
        const reason = (document.getElementById("corr-reason-" + suffix).value || "").trim();
        const evd = readEvidence("corr-ev-" + suffix);
        if (!Number.isSafeInteger(target_seq) || !reason) return banner("Zadaj seq a dôvod opravy.", "bad");
        let ev = (S.auditItems || []).find((x) => Number(x.seq) === target_seq);
        let oldHtml = "—";
        try {
          const aud = await apiGet("/audit", { query: { ticket: t.id, limit: 200 } });
          const found = (aud.items || []).find((x) => Number(x.seq) === target_seq);
          if (found) { ev = found; S.auditItems = S.auditItems || []; if (!S.auditItems.some((x) => Number(x.seq) === target_seq)) S.auditItems.push(found); }
        } catch { /* použijeme načítané */ }
        if (ev) oldHtml = `<pre class="codebox">${esc(JSON.stringify(ev.data || {}, null, 1))}</pre>`;
        const { kind: ckind, rep } = correctReplacement(suffix, t, evd);
        if (ckind === "credit" && rep.decision_seq == null && ev) {
          const ds = ev.data && ev.data.decision_seq;
          if (Number.isSafeInteger(ds)) rep.decision_seq = ds;
        }
        const guard = guardCorrectReplacement(ckind, rep);
        if (guard) return banner(guard, "bad");
        let expOverride = null;
        try {
          let tv = Number.isSafeInteger(t.version) ? t.version : null, ov = null;
          const d2 = await apiGet("/tickets", { query: { id: t.id } });
          const tt = (d2.items || [])[0] || d2.ticket;
          if (tt && Number.isSafeInteger(tt.version)) tv = tt.version;
          if (t.op) { const d3 = await apiGet("/operations", { query: { id: t.op } }); const oo = (d3.items || [])[0]; if (oo && Number.isSafeInteger(oo.version)) ov = oo.version; }
          expOverride = {};
          if (ov != null) expOverride.op = ov;
          if (tv != null) expOverride.ticket = tv;
          if (!Object.keys(expOverride).length) expOverride = null;
        } catch { /* */ }
        const r = await sendCommand("correct", { target_seq, reason, replacement: rep, evidence: evd }, {
          title: `Oprava udalosti seq ${target_seq} (${ckind})`,
          summaryRows: [["Pôvodné", oldHtml], ["Opravené", `<pre class="codebox">${esc(JSON.stringify(rep, null, 1))}</pre>`], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
          accounts: t.account ? [t.account] : [], expectedOverride: expOverride });
        if (r) showTicketDetail(t.id);
      });
    }
  } catch (e) { slot.innerHTML = `<h2>Detail tiketu</h2><p class="err">Načítanie zlyhalo: ${esc(e.message)}</p>`; }
}

/* ---------- výkazy ---------- */
async function renderReport() {
  const saved = S.reportQuery || {};
  const firstOfMonth = localInputValue().slice(0, 7) + "-01";
  const period = saved.period || "month";
  const weeks = period === "week" && saved.weeks ? String(saved.weeks) : "";
  const from = weeks ? "" : (saved.from || firstOfMonth);
  const q = { period };
  if (weeks) {
    q.weeks = weeks;
  } else {
    q.from = from;
    if (saved.to) q.to = saved.to;
  }
  if (saved.account) q.account = saved.account;
  if (saved.book) q.book = saved.book;
  if (saved.currency) q.currency = saved.currency;
  let rep = null;
  try {
    rep = await apiGet("/report", { query: q });
    S.report = rep;
    S.reportQuery = { period, weeks, from: weeks ? "" : (q.from || ""), to: weeks ? "" : (q.to || ""), account: q.account || "", book: q.book || "", currency: q.currency || "" };
  } catch (e) { banner("Výkaz sa nepodarilo načítať: " + e.message, "bad"); }
  await loadReportAttribution(rep, q);
  const buckets = (rep && rep.buckets) || [];
  const pct = (v) => v == null ? "—" : esc(v) + " %";
  const grandTotals = ((rep && rep.totals_by_currency) || []).map((t) => `<tr>
    <td class="mono">${esc(t.currency)}</td><td class="num mono">${fmtMinor(t.cash, t.currency, t.scale)}</td>
    <td class="num mono">${fmtMinor(t.capital, t.currency, t.scale)}</td>
    <td class="num mono">${fmtMinor(t.gross_turnover ?? t.turnover, t.currency, t.scale)}</td>
    <td class="num mono">${fmtMinor(t.net_turnover, t.currency, t.scale)}</td>
    <td class="num mono">${fmtMinor(t.settled_cost, t.currency, t.scale)}</td>
    <td class="num mono">${fmtMinor(t.pnl, t.currency, t.scale)}</td>
    <td class="num mono">${pct(t.roi)}</td><td class="num mono">${esc(t.accepted ?? "—")}</td><td class="num mono">${esc(t.rejected ?? "—")}</td></tr>`).join("");
  const bucketTotals = (b) => {
    const byCur = new Map();
    for (const a of b.accounts || []) {
      const key = `${a.currency || ""}/${a.scale ?? ""}`;
      const t = byCur.get(key) || { currency: a.currency, scale: a.scale, cash: 0, capital: 0,
        gross_turnover: 0, net_turnover: 0, settled_cost: 0, pnl: 0, accepted: 0, rejected: 0 };
      t.cash += a.cash || 0; t.capital += a.capital || 0;
      t.gross_turnover += a.gross_turnover ?? a.turnover ?? 0;
      t.net_turnover += a.net_turnover ?? 0;
      t.settled_cost += a.settled_cost || 0; t.pnl += a.pnl || 0;
      t.accepted += a.accepted || 0; t.rejected += a.rejected || 0;
      byCur.set(key, t);
    }
    return [...byCur.values()].map((t) => {
      const roi = t.settled_cost ? (t.pnl / t.settled_cost * 100).toFixed(2) : null;
      return `<tr><td class="mono">${esc(t.currency)}</td><td class="num mono">${fmtMinor(t.cash, t.currency, t.scale)}</td>
      <td class="num mono">${fmtMinor(t.capital, t.currency, t.scale)}</td>
      <td class="num mono">${fmtMinor(t.gross_turnover, t.currency, t.scale)}</td>
      <td class="num mono">${fmtMinor(t.net_turnover, t.currency, t.scale)}</td>
      <td class="num mono">${fmtMinor(t.settled_cost, t.currency, t.scale)}</td>
      <td class="num mono">${fmtMinor(t.pnl, t.currency, t.scale)}</td>
      <td class="num mono">${roi == null ? "—" : roi + " %"}</td>
      <td class="num mono">${esc(t.accepted)}</td><td class="num mono">${esc(t.rejected)}</td></tr>`;
    }).join("");
  };
  const bucketCard = (b) => {
    const totals = bucketTotals(b);
    const accts = b.accounts.map(a => {
      const money = n => fmtMinor(n, a.currency, a.scale);
      const drill = (basis, n) => `<button type="button" class="btn" data-action="report-drill" data-basis="${basis}" data-from="${esc(b.from)}" data-to="${esc(b.to)}" data-account="${esc(a.account)}">${money(n)}</button>`;
      const rejDrill = `<button type="button" class="btn sm" data-action="report-drill" data-basis="rejected" data-from="${esc(b.from)}" data-to="${esc(b.to)}" data-account="${esc(a.account)}">odmietnuté ${esc(a.rejected)} (${money(a.rejected_volume_minor)})</button>`;
      return `<tr><td>${esc(acctLabel(a.account))}</td><td>${esc(a.currency)}</td>
        <td class="num">${money(a.cash)}</td><td class="num">${money(a.capital)}</td>
        <td class="num">${drill("accepted", a.gross_turnover)}</td><td class="num">${money(a.net_turnover)}</td>
        <td class="num">${drill("credited", a.settled_cost)}</td><td class="num">${drill("credited", a.pnl)}</td>
        <td class="num">${pct(a.roi)}</td><td>Čisté vklady a úpravy: ${money(a.net_deposits_minor)}</td></tr>
        <tr><td colspan="10">Priemer ${money(a.avg_stake_minor)} · poplatky ${money(a.fees_minor)} · ${rejDrill} · neznáme ${a.unknown_count} (${money(a.unknown_volume_minor)})<br>
        Vratky ${a.refunds_count} (${money(a.refunds_cost_minor)}) · storná ${a.cancelled_count} (${money(a.cancelled_cost_minor)}) · void ${a.voids_count} (${money(a.voids_cost_minor)}) · odkupy ${a.cashouts_count} (${money(a.cashout_gross_minor)})</td></tr>`;
    }).join("");
    return `<section class="card"><h3>${esc(b.from)} → ${esc(b.to)}</h3>
      <div class="tbl-wrap"><table class="tbl"><tr><th>Mena</th><th class="num">Hotovosť</th><th class="num">Kapitál</th><th class="num">Obrat hrubý</th><th class="num">Obrat čistý</th><th class="num">Vyrovnaná istina</th><th class="num">P/L</th><th class="num">ROI</th><th class="num">Prijaté</th><th class="num">Odmietnuté</th></tr>${totals || '<tr><td colspan="10">—</td></tr>'}</table></div>
      ${accts ? `<details><summary>Kontá v tomto období</summary><div class="tbl-wrap"><table class="tbl"><tr><th>Konto</th><th>Mena</th><th class="num">Hotovosť</th><th class="num">Kapitál</th><th class="num">Obrat hrubý</th><th class="num">Obrat čistý</th><th class="num">Vyrovnaná istina</th><th class="num">P/L</th><th class="num">ROI</th><th></th></tr>${accts}</table></div></details>` : ""}
      <div data-drill-slot></div></section>`;
  };
  const weekOpts = `<option value="">vlastný rozsah dátumov</option>` + Array.from({ length: 52 }, (_, idx) => {
    const n = idx + 1;
    return `<option value="${n}"${weeks === String(n) ? " selected" : ""}>posledných ${weeksLabel(n)}</option>`;
  }).join("");
  viewEl().innerHTML = `
  <section class="card"><h2>Výkazy</h2>
    <form class="filters" id="report-filters">
      <div class="field"><label for="r-period">Obdobie</label><select id="r-period">
        ${[["day", "Deň"], ["week", "Týždeň"], ["month", "Mesiac"]].map(([v, t]) => `<option value="${v}"${v === period ? " selected" : ""}>${t}</option>`).join("")}</select></div>
      <div class="field"><label for="r-weeks">Týždenný prehľad (1–52)</label><select id="r-weeks" ${period === "week" ? "" : "disabled"}>${weekOpts}</select></div>
      <div class="field"><label for="r-from">Od vrátane</label><input id="r-from" type="date" value="${esc(from)}"></div>
      <div class="field"><label for="r-to">Do bez (nepovinné)</label><input id="r-to" type="date" value="${esc(saved.to || "")}"></div>
      <div class="field"><label for="r-account">Konto</label><select id="r-account"><option value="">všetky</option>${[...S.accounts.keys()].map((id) => `<option value="${esc(id)}"${id === saved.account ? " selected" : ""}>${esc(acctLabel(id))}</option>`).join("")}</select></div>
      <div class="field"><label for="r-book">Stávkovka</label><select id="r-book"><option value="">všetky</option>${BOOKS.map((b) => `<option value="${esc(b)}"${b === saved.book ? " selected" : ""}>${esc(bookLabel(b))}</option>`).join("")}</select></div>
      <div class="field"><label for="r-currency">Mena</label><input id="r-currency" maxlength="3" value="${esc(saved.currency || "")}"></div>
      <button type="submit" class="btn primary">Zobraziť</button>
    </form>
    <p class="hint">Časové pásmo: ${esc(rep?.timezone || TZ)} · k seq ${esc(rep?.as_of_seq ?? "—")}${rep?.incomplete ? ' · <span class="warn">obdobie nie je úplné</span>' : ""}.
    Bez dátumov sa berie aktuálny lokálny mesiac (alebo zvolený počet 1–52 ukončených týždňov). Rozvoj kapitálu je oddelený od čistých vkladov/výberov; vklady nie sú P/L.</p>
  </section>
  ${grandTotals ? `<section class="card"><h3>Súhrn za celé zvolené obdobie (podľa meny)</h3>
    <div class="tbl-wrap"><table class="tbl"><tr><th>Mena</th><th class="num">Hotovosť</th><th class="num">Kapitál</th><th class="num">Obrat hrubý</th><th class="num">Obrat čistý</th><th class="num">Vyrovnaná istina</th><th class="num">P/L</th><th class="num">ROI</th><th class="num">Prijaté</th><th class="num">Odmietnuté</th></tr>${grandTotals}</table></div></section>` : ""}
  ${reportAttributionHtml()}
  ${buckets.map(bucketCard).join("") || '<section class="card"><p class="muted">Žiadne dáta pre zvolené filtre.</p></section>'}
  <section class="card"><h3>Technický audit výkazu</h3><details><summary>Detaily (as_of_seq, verzie)</summary>
    <pre class="codebox">${esc(JSON.stringify({ as_of_seq: rep?.as_of_seq ?? null, timezone: rep?.timezone ?? null, incomplete: rep?.incomplete ?? null }, null, 1))}</pre></details></section>`;
  const pSel = $("#r-period"), wSel = $("#r-weeks");
  if (pSel && wSel) {
    pSel.addEventListener("change", () => {
      const isW = pSel.value === "week";
      wSel.disabled = !isW;
      if (!isW) wSel.value = "";
    });
    wSel.addEventListener("change", () => {
      if (wSel.value) { const fEl = $("#r-from"), tEl = $("#r-to"); if (fEl) fEl.value = ""; if (tEl) tEl.value = ""; }
    });
  }
  $("#report-filters").addEventListener("submit", (e) => {
    e.preventDefault();
    const pVal = $("#r-period").value;
    const wVal = pVal === "week" ? ($("#r-weeks")?.value || "") : "";
    S.reportQuery = { period: pVal, weeks: wVal, from: wVal ? "" : $("#r-from").value, to: wVal ? "" : $("#r-to").value, account: $("#r-account").value, book: $("#r-book").value, currency: $("#r-currency").value.trim().toUpperCase() };
    renderReport();
  });
}
async function reportDrilldown(btn) {
  const card = btn.closest("section.card");
  const slot = card && card.querySelector("[data-drill-slot]");
  if (!slot) return;
  const {basis, account, from, to} = btn.dataset;
  const pin = S.report.as_of_seq;
  const a = acctOf(account);
  const money = n => fmtMinor(n, a?.currency || "EUR", a?.scale ?? 2);
  const q = {from, to, account, basis, limit: 100, as_of_seq: pin};
  const request = uuidv4();
  slot.dataset.request = request;
  try {
    const rows = [];
    do {
      const d = await apiGet("/tickets", {query: q});
      if (slot.dataset.request !== request || !slot.isConnected || S.report?.as_of_seq !== pin) return;
      for (const t of d.items || []) {
        if (basis === "rejected") {
          const stake = t.attempted_minor ?? t.declared_minor ?? t.planned_minor;
          const odds = t.declared_odds || t.planned_odds || "—";
          rows.push(`<tr><td class="mono"><a href="#" data-open-ticket="${esc(t.id)}">${esc(t.id)}</a></td>
            <td>${esc(bookLabel(t.book || a?.book || ""))}</td>
            <td class="num mono">${stake != null ? money(stake) : "—"}</td>
            <td class="mono">${esc(odds)}</td>
            <td>${esc(t.reject_reason || "—")}</td>
            <td>${t.rejected_us ? fmtUs(t.rejected_us) : "—"}</td>
            <td>${t.op ? `<a href="#" data-open-op="${esc(t.op)}">${esc(t.op)}</a>` : "—"}</td></tr>`);
        } else {
          rows.push(`<tr><td><a href="#" data-open-ticket="${esc(t.id)}">${esc(t.id)}</a></td>
            <td>${esc(t.submission)} / ${esc(t.result)}</td>
            ${basis === "accepted" ? `<td class="num mono">${money(t.period_turnover_minor)}</td>` : `<td class="num mono">${money(t.period_settled_minor)}</td><td class="num mono">${money(t.period_pnl_minor)}</td>`}</tr>`);
        }
      }
      q.cursor = d.next_cursor;
    } while (q.cursor);
    const hdr = basis === "rejected"
      ? "<tr><th>Tiket</th><th>Stávkovka</th><th class=\"num\">Pokus / Plán</th><th>Kurz</th><th>Dôvod odmietnutia</th><th>Čas odmietnutia</th><th>Operácia</th></tr>"
      : `<tr><th>Tiket</th><th>Stav</th>${basis === "accepted" ? "<th class=\"num\">Prijaté</th>" : "<th class=\"num\">Istina</th><th class=\"num\">P/L</th>"}</tr>`;
    slot.innerHTML = `<h3>${esc(acctLabel(account))}: ${esc(from)} → ${esc(to)}${basis === "rejected" ? " · odmietnuté tikety" : ""} · k seq ${pin}</h3>
      ${rows.length ? `<div class="tbl-wrap"><table class="tbl">${hdr}${rows.join("")}</table></div>` : `<p class="muted">Žiadne tikety v tomto období.</p>`}`;
  } catch (e) { slot.innerHTML = `<p class="err">Detail sa nenačítal: ${esc(e.message)}</p>`; }
}

/* ---------- audit ---------- */
async function renderAudit(prefill = {}) {
  const more = !!prefill.more;
  const opId = prefill.op ?? $("#a-op")?.value ?? "";
  const tkId = prefill.ticket ?? $("#a-ticket")?.value ?? "";
  const aAcct = prefill.account ?? $("#a-account")?.value ?? "";
  const aKind = prefill.kind ?? $("#a-kind")?.value ?? "";
  let items = null, audErr = null, nextCursor = null;
  const q = {};
  if (opId) q.op = opId; if (tkId) q.ticket = tkId;
  if (aAcct) q.account = aAcct; if (aKind) q.kind = aKind;
  if (more && S.auditCursor) q.cursor = S.auditCursor;
  if (!more) { S.auditCursor = null; S.auditAsOf = null; S.auditItems = null; }
  if (S.auditAsOf != null) q.as_of_seq = S.auditAsOf;
  if (opId || tkId || aAcct || aKind) {
    try {
      const d = await apiGet("/audit", { query: { limit: 50, ...q } });
      const page = d.items || [];
      nextCursor = d.next_cursor || null;
      if (S.auditAsOf == null && d.as_of_seq != null) S.auditAsOf = d.as_of_seq;
      S.auditCursor = nextCursor;
      S.auditItems = more ? [...(S.auditItems || []), ...page] : page;
      items = S.auditItems; S.audit = d;
    }
    catch (e) { audErr = e.message; items = S.auditItems; }
  }
  const rows = (items || []).map((ev) => `<tr><td class="mono">${esc(ev.seq)}</td><td>${esc(ev.kind || "")}</td>
    <td>${ev.effective_us ? fmtUs(ev.effective_us) : "—"}<div class="dim">zapísané ${ev.recorded_us ? fmtUs(ev.recorded_us) : ""}</div></td>
    <td>${esc(ev.actor || "")}</td>
    <td><details><summary>ukázať</summary><pre class="codebox">${esc(JSON.stringify(ev.data || {}, null, 1))}</pre>
    ${ev.evidence ? `<div class="hint">Doklad: ${evSummary(ev.evidence)}</div>` : ""}</details></td>
    <td>${hasSubmissionConflict(ev.ticket) ? "Účtovný rozpor" : `<button type="button" class="btn" data-action="audit-correct" data-seq="${esc(ev.seq)}">Opraviť záznam</button>`}</td></tr>`).join("");
  viewEl().innerHTML = `
  <section class="card"><h2>Audit (nemenný denník)</h2>
    <form class="filters" id="audit-filters">
      <div class="field"><label for="a-op">Operácia</label><input id="a-op" value="${esc(opId)}" maxlength="80"></div>
      <div class="field"><label for="a-ticket">Tiket</label><input id="a-ticket" value="${esc(tkId)}" maxlength="80"></div>
      <div class="field"><label for="a-account">Konto</label><select id="a-account"><option value="">všetky</option>${[...S.accounts.keys()].map((id) => `<option value="${esc(id)}"${id === aAcct ? " selected" : ""}>${esc(acctLabel(id))}</option>`).join("")}</select></div>
      <div class="field"><label for="a-kind">Druh udalosti</label><input id="a-kind" value="${esc(aKind)}" maxlength="40"></div>
      <button type="submit" class="btn primary">Načítať</button>
    </form>
    ${audErr ? `<p class="err">Audit sa nenačítal: ${esc(audErr)}</p>` : ""}
    <p class="hint">K seq ${esc(S.auditAsOf ?? "—")} (stránkovanie drží rovnaký as_of_seq).</p>
    ${items ? `<table class="tbl"><tr><th>Seq</th><th>Druh</th><th>Časy</th><th>Aktér</th><th>Dáta a doklad</th><th></th></tr>${rows || '<tr><td colspan="6">Žiadne udalosti.</td></tr>'}</table>` : `<p class="muted">Zadaj operáciu, tiket, konto alebo druh.</p>`}
    ${nextCursor ? `<div class="row"><button type="button" class="btn" data-action="audit-more">Načítať ďalšie udalosti</button></div>` : ""}
    <div id="audit-correct-slot"></div>
  </section>`;
  $("#audit-filters").addEventListener("submit", (e) => { e.preventDefault(); renderAudit({ op: $("#a-op").value.trim(), ticket: $("#a-ticket").value.trim(), account: $("#a-account").value, kind: $("#a-kind").value.trim(), more: false }); });
}

/* ---------- pomocník: jedno volanie na explicitné kliknutie ---------- */
function validPair(pair, op) {
  const t = op?.tickets.find(x => x.id === pair.ticket);
  return S.key && S.prefillPair === pair && S.opId === op?.id && !op.revoked &&
    op.version === pair.version && t?.submission === "preparing" && t.prepare_id === pair.prepare_id &&
    t.deadline_us > Date.now() * 1000 && op.allowed_actions.includes("prepared");
}
async function helperOpen(ticketId) {
  const pair = S.prefillPair;
  if (!pair?.prefill || pair.ticket !== ticketId || pair.used || !validPair(pair, S.op)) return;
  pair.used = true;
  const button = $(`[data-action="helper-open"][data-ticket="${CSS.escape(ticketId)}"]`);
  if (button) button.disabled = true;
  const failed = reason => {
    if (S.key && pair === S.prefillPair) banner(reason + " Nepokračuj. Skontroluj stav a zaznamenaj zlyhanie prípravy.", "bad");
  };
  try {
    if (!validPair(pair, await fetchOperation(S.opId))) return failed("Príprava už neplatí.");
    const left = Math.floor(pair.prefill.until * 1000 - Date.now());
    if (!(left > 0)) return failed("Platnosť prípravy vypršala.");
    const r = await fetch(HELPER, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(pair.prefill),
      credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(Math.min(left, 60000)) });
    if (r.status !== 200 || (await r.json()).added !== true) return failed(`Pomocník nepotvrdil výber (HTTP ${r.status}).`);
    if (!validPair(pair, await fetchOperation(S.opId))) return failed("Stav sa zmenil alebo dôkaz vypršal.");
    pair.checked = true;
    const confirm = $(`[data-action="prepared"][data-ticket="${CSS.escape(ticketId)}"]`);
    if (confirm) confirm.disabled = false;
    banner("Výber je na hosťovskom tikete. Pred potvrdením skontroluj riadok.", "ok");
  } catch { failed("Odpoveď chýba alebo sa nedá overiť."); }
}

/* ========== BetTracker Pro (Features 1–6) ========== */
function freshProState() {
  return {
    readiness: null, actions: null, bankroll: null, bankrollQuery: { currency: "", from: "", to: "" },
    reportAttribution: null, opAttribution: null,
    auditQuery: { op: "", ticket: "", account: "", book: "", kind: "", from: "", to: "", q: "", limit: 50, offset: 0 },
    auditTotal: null,
    stmtFile: null, stmtPreview: null, stmtFilter: "all", stmtSelections: {}, stmtResult: null, stmtBusy: false,
  };
}
function resetProState() {
  S.pro = freshProState();
  const bmb = $("#backup-meta-badge");
  if (bmb) { bmb.hidden = true; bmb.textContent = ""; bmb.className = "tag bt-meta-pill"; }
}
async function apiGetOptional(path, opts = {}) {
  try { return await apiGet(path, opts); }
  catch (e) {
    if (e && (e.status === 404 || e.status === 405)) return null;
    if (!S.key || (e && (e.status === 401 || e.status === 403))) return null;
    return null;
  }
}
function fmtDuration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return "—";
  const s = Math.max(0, Math.round(Number(seconds)));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60), rm = m % 60;
  if (h < 24) return rm ? `${h} h ${rm} min` : `${h} h`;
  const d = Math.floor(h / 24), rh = h % 24;
  return rh ? `${d} d ${rh} h` : `${d} d`;
}
function fmtBytes(bytes) {
  if (bytes == null || !Number.isFinite(Number(bytes))) return "—";
  const b = Number(bytes);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KiB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MiB`;
}
function fmtPctVal(pct, bps) {
  if (pct != null && pct !== "") return `${esc(pct)} %`;
  if (bps != null && Number.isFinite(Number(bps))) return `${(Number(bps) / 100).toFixed(2)} %`;
  return "—";
}
function signedMoneyHtml(minor, cur, sc) {
  if (!Number.isSafeInteger(minor)) return `<span class="dim">—</span>`;
  const cls = minor > 0 ? "up" : minor < 0 ? "down" : "dim";
  const prefix = minor > 0 ? "+" : "";
  return `<span class="mono ${cls}">${prefix}${fmtMinor(minor, cur, sc)}</span>`;
}
function reviewAgeBadge(r, nowUs = null) {
  if (!r) return "";
  let age = Number.isFinite(Number(r.age_seconds)) ? Number(r.age_seconds) : null;
  if (age == null && Number.isSafeInteger(r.opened_us)) {
    const ref = Number.isSafeInteger(nowUs) ? nowUs : Date.now() * 1000;
    age = Math.max(0, Math.round((ref - r.opened_us) / 1e6));
  }
  if (r.overdue) return `<span class="tag bad" title="Otvorená revízia je po termíne">po termíne${age != null ? " · " + esc(fmtDuration(age)) : ""}</span>`;
  if (age == null) return "";
  const cls = age >= 86400 ? "warn" : "";
  return `<span class="tag ${cls}" title="Vek otvorenej revízie">vek ${esc(fmtDuration(age))}</span>`;
}
function arrayBufferToBase64(buf) {
  const bytes = new Uint8Array(buf);
  const chunk = 0x8000;
  let bin = "";
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

/* --- Feature 1: Centrum pripravenosti (Readiness Center) & Header Backup Metadata --- */
function updateBackupHeaderBadge(ov = S.overview, readiness = S.pro.readiness) {
  const el = $("#backup-meta-badge");
  if (!el) return;
  if (!S.key || !ov) { el.hidden = true; el.textContent = ""; return; }
  const b = (readiness && readiness.backup) || ov.backup_meta || null;
  const verified = b ? !!b.verified : !!ov.backup_verified;
  const seq = b && (b.last_seq ?? b.seq) != null ? (b.last_seq ?? b.seq) : ov.last_seq;
  const age = b && b.age_seconds != null ? fmtDuration(b.age_seconds) : null;
  const size = b && b.size_bytes != null ? fmtBytes(b.size_bytes) : null;
  el.hidden = false;
  el.className = "tag bt-meta-pill " + (verified ? "ok" : "bad");
  el.textContent = verified
    ? `Záloha: overená${seq != null ? " · seq " + seq : ""}${age ? " · " + age : ""}`
    : "Záloha: chýba/neoverená";
  const tipParts = [
    verified ? "Denná záloha overená (immutable obnova)" : "Denná záloha chýba alebo nie je overená",
    b && b.latest_filename ? `Súbor: ${b.latest_filename}` : "",
    seq != null ? `Seq: ${seq}` : "",
    size ? `Veľkosť: ${size}` : "",
    b && b.sha256_prefix ? `SHA-256: ${b.sha256_prefix}…` : "",
    "Kliknutím otvoríš Centrum pripravenosti.",
  ].filter(Boolean);
  el.title = tipParts.join(" · ");
}
async function loadReadiness() {
  const d = await apiGetOptional("/readiness");
  if (!S.key) return null;
  S.pro.readiness = d;
  updateBackupHeaderBadge(S.overview, d);
  return d;
}
function readinessCenterHtml(ov) {
  const rd = S.pro.readiness;
  const backup = (rd && rd.backup) || (ov && ov.backup_meta) || {
    configured: !!(ov && ov.backup_verified), backup_dir_ok: !!(ov && ov.backup_verified),
    verified: !!(ov && ov.backup_verified), latest_filename: null, verified_at_us: null,
    age_seconds: null, last_seq: ov?.last_seq ?? null, size_bytes: null, sha256_prefix: null,
    verify_status: ov?.backup_verified ? "verified" : "unverified", verify_error: null,
    verified_count: null, max_age_hours: 36, remediation: [],
  };
  const stopped = rd ? !!rd.stopped : !!ov?.stopped;
  const restorePending = rd ? !!rd.restore_pending : !!ov?.restore_pending;
  const newExpAllowed = rd ? !!rd.new_exposure_allowed : (!stopped && !restorePending && !!backup.verified);
  const modeLabel = rd?.mode_label || (stopped ? "STOPPED" : backup.verified ? "MANUAL_BACKUP_VERIFIED" : "MANUAL_FACTS_ONLY");
  const modeText = {
    MANUAL_BACKUP_VERIFIED: "MANUAL · záloha overená",
    MANUAL_FACTS_ONLY: "MANUAL · len evidencia faktov (bez novej expozície)",
    STOPPED: "STOPPED · BetTracker zastavený",
  }[modeLabel] || modeLabel;
  const panelCls = stopped ? "is-stopped" : newExpAllowed ? "is-ready" : "is-blocked";
  const modeTagCls = stopped ? "bad" : newExpAllowed ? "ok" : "warn";
  const checks = (rd && Array.isArray(rd.checks)) ? rd.checks : [
    {
      id: "backup", ok: !!backup.verified, severity: backup.verified ? "ok" : "critical",
      title: "Denná záloha a kontrola obnovy",
      detail: backup.verified ? `Overená záloha k seq ${backup.last_seq ?? "—"}.` : "Chýba platná overená záloha — nová expozícia je zablokovaná.",
      remediation: backup.verified ? "" : "Spusť overenú zálohu (--bettracker-backups) bez zníženia bezpečnostných požiadaviek.",
      target_view: "overview",
    },
    {
      id: "restore", ok: !restorePending, severity: restorePending ? "warn" : "ok",
      title: "Stav po obnove",
      detail: restorePending ? "Čaká na porovnanie všetkých kont po obnove." : "Žiadna čakajúca obnova.",
      remediation: restorePending ? "Porovnaj zostatky v Kontách a pravidlách." : "",
      target_view: "accounts",
    },
  ];
  const acctsRd = (rd && Array.isArray(rd.accounts_readiness)) ? rd.accounts_readiness : [...S.accounts.values()].map((a) => {
    const maxS = a.rules && a.rules.max_balance_age_s;
    const ageS = Number.isSafeInteger(a.reconciled_us) && Number.isSafeInteger(ov?.as_of_us)
      ? Math.max(0, Math.round((ov.as_of_us - a.reconciled_us) / 1e6)) : null;
    const fresh = Number.isSafeInteger(maxS) && ageS != null ? ageS <= maxS : false;
    return {
      account: a.id, book: a.book, alias: a.alias, currency: a.currency, scale: a.scale,
      status: a.status, eligible: !!a.eligible, statement_fresh: fresh,
      reconciled_us: a.reconciled_us, balance_age_seconds: ageS, max_balance_age_s: maxS,
      payout_verified: !!(a.rules && a.rules.payout_verified === true),
      has_policy: !!a.rules, open_reviews: 0, unknown_tickets: 0, blockers: [],
    };
  });
  const remSteps = (rd && Array.isArray(rd.remediation_steps)) ? rd.remediation_steps : [];
  const viewBtn = (targetView, label) => targetView
    ? `<button type="button" class="btn sm" data-goto-view="${esc(targetView)}">${esc(label || "Otvoriť")}</button>` : "";
  const viewNames = { accounts: "Kontá a pravidlá", statements: "Import výpisov", bankroll: "Bankroll a drawdown", operations: "Operácie", tickets: "Tikety", ticket: "Tikety", audit: "Audit", report: "Výkazy", overview: "Prehľad", readiness: "Centrum pripravenosti", actions: "Centrum akcií" };

  const checksHtml = checks.map((c) => {
    const itemCls = c.ok ? "" : (c.severity === "critical" || c.severity === "bad" ? " is-critical" : " is-fail");
    return `
    <li class="rd-item${itemCls}">
      <span class="rd-dot ${c.ok ? "ok" : esc(c.severity || "warn")}" aria-hidden="true"></span>
      <div class="rd-item-body">
        <div class="rd-item-title">${esc(c.title || c.id || "Kontrola")}</div>
        <div class="rd-item-detail">${esc(c.detail || "")}</div>
        ${!c.ok && (c.remediation || c.target_view) ? `<div class="rd-remedy"><span class="hint">${esc(c.remediation || "")}</span>${c.target_view ? viewBtn(c.target_view, viewNames[c.target_view] || "Prejsť") : ""}</div>` : ""}
      </div>
    </li>`;
  }).join("");

  const acctRows = acctsRd.map((a) => {
    const freshTag = a.statement_fresh
      ? `<span class="tag ok">aktuálny${a.balance_age_seconds != null ? " (" + esc(fmtDuration(a.balance_age_seconds)) + ")" : ""}</span>`
      : `<span class="tag bad">${a.reconciled_us ? "starý (" + esc(fmtDuration(a.balance_age_seconds)) + ")" : "neporovnaný"}</span>`;
    const payTag = a.payout_verified
      ? `<span class="tag ok">overené</span>`
      : `<span class="tag bad">neoverené</span>`;
    const blockers = (a.blockers || []).map((bl) => esc(bl.label || bl.code || "")).filter(Boolean).join("; ");
    return `<tr>
      <td><b>${esc(bookLabel(a.book))}</b> · ${esc(a.alias || "")}</td>
      <td><span class="tag ${a.status === "active" ? "ok" : "warn"}">${esc(a.status || "?")}</span></td>
      <td>${freshTag}${a.max_balance_age_s ? `<div class="dim">limit ${esc(fmtDuration(a.max_balance_age_s))}</div>` : ""}</td>
      <td>${payTag}${!a.has_policy ? ' <span class="tag bad">bez pravidiel</span>' : ""}</td>
      <td class="mono">${esc(a.open_reviews ?? 0)} / ${esc(a.unknown_tickets ?? 0)}</td>
      <td>${a.eligible ? '<span class="tag ok">pripravené</span>' : `<span class="tag warn">blokované</span>${blockers ? `<div class="dim">${blockers}</div>` : ""}`}</td>
      <td><button type="button" class="btn sm" data-goto-view="accounts">Kontá</button> <button type="button" class="btn sm" data-goto-view="statements">Výpis</button></td>
    </tr>`;
  }).join("");

  const remHtml = remSteps.length ? `<div class="rd-box"><h3>Konkrétne kroky nápravy</h3><ul class="rd-list">${remSteps.map((s) => `
    <li class="rd-item"><span class="rd-dot warn" aria-hidden="true"></span>
      <div class="rd-item-body"><div class="rd-item-title">${esc(s.title || s.code || "Krok")}</div>
        <div class="rd-item-detail">${esc(s.action_text || "")}</div>
        ${s.target_view ? `<div class="rd-remedy">${viewBtn(s.target_view, viewNames[s.target_view] || "Otvoriť")}</div>` : ""}
      </div></li>`).join("")}</ul></div>` : "";

  const backupSeq = backup.last_seq ?? backup.seq ?? "—";
  const backupAtUs = backup.verified_at_us ?? backup.timestamp_us ?? null;
  const backupRem = (backup.remediation || []).filter(Boolean).map((r) => {
    if (typeof r === "string") return `<li>${esc(r)}</li>`;
    const title = r.title || r.code || "Náprava";
    const detail = r.detail || r.action_text || "";
    const cmd = r.command ? ` <span class="mono">${esc(r.command)}</span>` : "";
    return `<li><b>${esc(title)}</b>${detail ? ": " + esc(detail) : ""}${cmd}</li>`;
  });
  return `<section class="card readiness-panel ${panelCls}" id="readiness-center" aria-labelledby="rd-h">
    <div class="bt-head-row">
      <h2 id="rd-h">Centrum pripravenosti</h2>
      <div class="bt-pills">
        <span class="tag ${modeTagCls}">${esc(modeText)}</span>
        <span class="tag ${newExpAllowed ? "ok" : "bad"}">${newExpAllowed ? "Nová expozícia povolená" : "Nová expozícia blokovaná"}</span>
        <span class="tag rs">Automatické podávanie: VYPNUTÉ</span>
      </div>
    </div>
    <p class="hint">Kontrolná verzia ${esc(ov?.control ?? "—")} · k seq ${esc(rd?.as_of_seq ?? ov?.last_seq ?? "—")} · ${ov?.as_of_us ? fmtUs(ov.as_of_us) : ""}. Bez overenej dennej zálohy sa povoľuje len evidencia známych faktov; bezpečnostné požiadavky záloh sa nikdy neznižujú.</p>
    <div class="rd-grid">
      <div class="rd-box">
        <h3>Overená denná záloha</h3>
        <dl class="kv">
          <dt>Stav zálohy</dt><dd>${backup.verified ? '<span class="tag ok">overená</span>' : '<span class="tag bad">chýba / neoverená</span>'} <span class="mono dim">${esc(backup.verify_status || "")}</span></dd>
          <dt>Posledný súbor</dt><dd class="mono">${esc(backup.latest_filename || backup.latest_verified_backup || "—")}</dd>
          <dt>Čas overenia / vek</dt><dd>${backupAtUs ? fmtUs(backupAtUs) : "—"}${backup.age_seconds != null ? " · " + esc(fmtDuration(backup.age_seconds)) : ""}${backup.max_age_hours ? ` <span class="dim">(max ${esc(backup.max_age_hours)} h)</span>` : ""}</dd>
          <dt>Seq / veľkosť</dt><dd class="mono">seq ${esc(backupSeq)} · ${esc(fmtBytes(backup.size_bytes))}</dd>
          <dt>SHA-256 / počet</dt><dd class="mono">${esc(backup.sha256_prefix || "—")}${backup.verified_count != null ? ` · overených ${esc(backup.verified_count)}×` : ""}</dd>
          ${backup.verify_error ? `<dt>Chyba overenia</dt><dd class="err">${esc(backup.verify_error)}</dd>` : ""}
        </dl>
        ${backupRem.length ? `<div class="bt-callout warn"><b>Náprava zálohy:</b><ul>${backupRem.join("")}</ul></div>` : ""}
      </div>
      <div class="rd-box">
        <h3>Kontroly pripravenosti</h3>
        <ul class="rd-list">${checksHtml}</ul>
      </div>
      ${remHtml}
    </div>
    ${acctRows ? `<details${acctsRd.some((a) => !a.eligible) ? " open" : ""}><summary>Čerstvosť výpisov a pravidlá vyplácania kont (${acctsRd.filter((a) => a.eligible).length}/${acctsRd.length} pripravených)</summary>
      <div class="tbl-wrap"><table class="tbl"><tr><th>Konto</th><th>Stav</th><th>Čerstvosť výpisu</th><th>Vyplácanie</th><th class="mono">Revízie / Neisté</th><th>Spôsobilosť</th><th>Akcia</th></tr>${acctRows}</table></div></details>` : ""}
  </section>`;
}

/* --- Feature 3: Unfinished & Uncertain Operations Action Center --- */
const ACTION_CAT_LABEL = {
  unknown_submission: "Neisté podanie",
  partial_leg_fill: "Čiastočné vyplnenie",
  settled_unpaid: "Vyhodnotené bez platby",
  stale_balance: "Zastaraný zostatok",
  open_review: "Otvorená revízia",
  in_progress_submission: "Rozpracované podanie",
  restore_pending: "Čakajúca obnova",
  backup_required: "Záloha chýba",
};
async function loadActions() {
  const d = await apiGetOptional("/actions");
  if (!S.key) return null;
  S.pro.actions = d;
  return d;
}
function actionCenterHtml(ov) {
  const actData = S.pro.actions;
  const rawItems = actData && Array.isArray(actData.items) ? actData.items : (ov.alerts || []).map((a, idx) => {
    const acc = a.account ? acctOf(a.account) : null;
    const riskMinor = Number.isSafeInteger(a.amount_at_risk_minor) ? a.amount_at_risk_minor
      : Number.isSafeInteger(a.pending_cost_minor) ? a.pending_cost_minor
      : Number.isSafeInteger(a.risk_minor) ? a.risk_minor
      : Number.isSafeInteger(a.cost_minor) ? a.cost_minor
      : Number.isSafeInteger(a.amount_minor) ? a.amount_minor : null;
    const cat = a.category || (a.state === "submission_unknown" || a.reason === "unknown" ? "unknown_submission"
      : a.reason === "credit_pending" ? "settled_unpaid"
      : a.state === "partially_submitted" ? "partial_leg_fill"
      : a.reason === "backup_required" ? "backup_required" : "open_review");
    return {
      id: a.id || `al-${idx}`, category: cat,
      severity: a.severity || (cat === "unknown_submission" || cat === "backup_required" ? "critical" : "high"),
      title: a.title || a.reason || a.kind || "Vyžaduje kontrolu",
      reason: a.reason || a.kind || "",
      op_id: a.op_id || a.op || null, ticket_id: a.ticket_id || a.ticket || null,
      account_id: a.account_id || a.account || null, review_id: a.review_id || a.id || null,
      book: a.book || (acc ? acc.book : null),
      currency: a.currency || (acc ? acc.currency : "EUR"), scale: a.scale ?? (acc ? acc.scale : 2),
      amount_at_risk_minor: riskMinor,
      elapsed_wait_seconds: a.elapsed_wait_seconds ?? a.age_seconds ?? null,
      opened_us: a.opened_us ?? null, due_us: a.due_us ?? null, overdue: !!a.overdue,
      exact_next_manual_check: a.exact_next_manual_check || a.missing || a.detail || a.reason || "Skontroluj doklad a stav v účte stávkovky ručne.",
      target_view: a.target_view || (a.op ? "operation" : a.ticket ? "tickets" : a.account ? "accounts" : "overview"),
      auto_retry_allowed: false,
    };
  });
  const counts = (actData && actData.counts) || {
    total: rawItems.length,
    critical: rawItems.filter((x) => x.severity === "critical").length,
    unknown_submission: rawItems.filter((x) => x.category === "unknown_submission").length,
    partial_leg_fill: rawItems.filter((x) => x.category === "partial_leg_fill").length,
    settled_unpaid: rawItems.filter((x) => x.category === "settled_unpaid").length,
    stale_balance: rawItems.filter((x) => x.category === "stale_balance").length,
    open_review: rawItems.filter((x) => x.category === "open_review").length,
  };
  const hasUncertain = rawItems.some((x) => x.category === "unknown_submission" || x.auto_retry_allowed === false);
  const sevCls = (s) => s === "critical" ? "bad" : s === "high" ? "warn" : "rs";
  const sevLabel = (s) => s === "critical" ? "kritické" : s === "high" ? "vysoké" : "stredné";

  const rows = rawItems.map((it) => {
    const acc = it.account_id ? acctOf(it.account_id) : null;
    const cur = it.currency || (acc ? acc.currency : "EUR");
    const sc = Number.isInteger(it.scale) ? it.scale : (acc ? acc.scale : 2);
    const whereBits = [];
    if (it.op_id) whereBits.push(`Operácia <span class="mono">${esc(it.op_id)}</span>`);
    if (it.ticket_id) whereBits.push(`Tiket <span class="mono">${esc(it.ticket_id)}</span>`);
    if (it.account_id) whereBits.push(esc(acctLabel(it.account_id)));
    else if (it.book) whereBits.push(esc(bookLabel(it.book)));
    const where = whereBits.join("<br>") || "Systém";
    const riskTxt = Number.isSafeInteger(it.amount_at_risk_minor) ? fmtMinor(it.amount_at_risk_minor, cur, sc) : "—";
    const waitTxt = it.elapsed_wait_seconds != null ? fmtDuration(it.elapsed_wait_seconds) : "—";
    const ageTag = it.overdue ? ` <span class="tag bad">po termíne</span>` : "";
    let actionLink = "";
    if (it.op_id) actionLink = `<a class="btn sm" href="#" data-open-op="${esc(it.op_id)}">Skontrolovať doklad</a>`;
    else if (it.ticket_id) actionLink = `<a class="btn sm" href="#" data-open-ticket="${esc(it.ticket_id)}">Skontrolovať doklad</a>`;
    else if (it.account_id || it.target_view === "accounts") actionLink = `<a class="btn sm" href="#" data-goto-accounts="${esc(it.account_id || "")}">Kontá a pravidlá</a>`;
    else if (it.target_view === "statements") actionLink = `<button type="button" class="btn sm" data-goto-view="statements">Import výpisov</button>`;
    else if (it.target_view === "ticket") actionLink = `<button type="button" class="btn sm" data-goto-view="tickets">Tikety</button>`;
    else if (it.category === "backup_required" || it.category === "restore_pending" || it.target_view === "readiness") actionLink = `<button type="button" class="btn sm" data-action="scroll-readiness">Centrum pripravenosti</button>`;
    return `<tr data-action-category="${esc(it.category || "")}">
      <td><span class="tag ${sevCls(it.severity)}">${esc(sevLabel(it.severity))}</span>
        <div class="dim">${esc(ACTION_CAT_LABEL[it.category] || it.category || "úloha")}</div>
        <div><b>${esc(it.title || it.reason || "Kontrola")}</b></div></td>
      <td>${where}</td>
      <td class="num mono">${riskTxt}</td>
      <td class="mono">${esc(waitTxt)}${ageTag}</td>
      <td class="action-cell-step">${esc(it.exact_next_manual_check || "—")}
        ${it.category === "unknown_submission" ? '<div class="dim">Bez auto-retry — over najprv históriu stávkovky.</div>' : ""}</td>
      <td>${actionLink}</td>
    </tr>`;
  }).join("");

  const summaryPills = [
    counts.critical ? `<span class="tag bad">kritické: ${esc(counts.critical)}</span>` : "",
    counts.unknown_submission ? `<span class="tag bad">neisté podania: ${esc(counts.unknown_submission)}</span>` : "",
    counts.partial_leg_fill ? `<span class="tag warn">čiastočné nohy: ${esc(counts.partial_leg_fill)}</span>` : "",
    counts.settled_unpaid ? `<span class="tag warn">nevyplatené: ${esc(counts.settled_unpaid)}</span>` : "",
    counts.stale_balance ? `<span class="tag warn">zastaraný zostatok: ${esc(counts.stale_balance)}</span>` : "",
    counts.open_review ? `<span class="tag rs">revízie: ${esc(counts.open_review)}</span>` : "",
  ].filter(Boolean).join(" ");

  if (!rawItems.length) {
    return `<section class="next-step is-clear" id="action-center" aria-labelledby="ov-next">
      <div class="bt-head-row">
        <div><h2 id="ov-next">Žiadne čakajúce úlohy</h2>
          <span class="ov-clear-meta">Všetky operácie, platby a zostatky sú v poriadku.</span></div>
        <div class="ov-clear-acts"><button type="button" class="btn sm" data-action="refresh-overview">Načítať znova</button>
          <button type="button" class="btn sm primary" data-action="open-external">Zaevidovať externý tiket</button>
          ${ov.stopped ? `<button type="button" class="btn sm" data-action="resume-open">Obnoviť BetTracker…</button>` : ""}</div>
      </div>
    </section>`;
  }

  return `<section class="next-step" id="action-center" aria-labelledby="ov-next">
    <div class="bt-head-row">
      <h2 id="ov-next">Najprv vyrieš toto (${rawItems.length})</h2>
      ${summaryPills ? `<div class="bt-pills">${summaryPills}</div>` : ""}
    </div>
    ${hasUncertain ? `<div class="no-retry-note" role="note">Bez automatického opakovania (auto-retry vypnutý) — pri neistých alebo nedokončených stávkach vždy over skutočný stav ručne u stávkovky.</div>` : ""}
    <div class="tbl-wrap"><table class="tbl"><tr><th>Priorita / Problém</th><th>Kde</th><th class="num">Suma v riziku</th><th>Čaká už</th><th>Ďalší ručný krok</th><th></th></tr>${rows}</table></div>
    <div class="row"><button type="button" class="btn sm" data-action="refresh-overview">Načítať znova</button>
    <button type="button" class="btn sm primary" data-action="open-external">Zaevidovať externý tiket</button>
    ${ov.stopped ? `<button type="button" class="btn sm" data-action="resume-open">Obnoviť BetTracker…</button>` : ""}</div>
  </section>`;
}

/* --- Feature 2: Bankroll & True Drawdown Control Panel --- */
async function loadBankroll({ query = null, silent = false } = {}) {
  const bq = query || S.pro.bankrollQuery || {};
  const q = {};
  if (bq.currency) q.currency = bq.currency;
  if (bq.from) q.from = bq.from;
  if (bq.to) q.to = bq.to;
  const d = silent ? await apiGetOptional("/bankroll", { query: q }) : await apiGet("/bankroll", { query: q });
  if (!S.key) return null;
  S.pro.bankroll = d;
  return d;
}
function bankrollSummaryStripHtml() {
  const b = S.pro.bankroll;
  if (!b || !Array.isArray(b.by_currency) || !b.by_currency.length) return "";
  const cur = b.by_currency.find((x) => x.currency === "EUR") || b.by_currency[0];
  const m = (n) => fmtMinor(n, cur.currency, cur.scale);
  const ddCls = (cur.current_drawdown_minor || 0) > 0 ? "is-bad" : "is-ok";
  const expCls = cur.exposure_bounded === false ? "is-bad" : (cur.worst_case_open_exposure_minor > 0 ? "is-warn" : "is-ok");
  return `<section class="card" id="bankroll-summary-strip" aria-labelledby="bk-strip-h">
    <div class="bt-head-row">
      <h2 id="bk-strip-h">Bankroll a skutočný drawdown (${esc(cur.currency)})</h2>
      <button type="button" class="btn sm" data-goto-view="bankroll">Otvoriť Bankroll a drawdown</button>
    </div>
    <div class="bt-kpis bt-kpis-5">
      <div class="bt-kpi is-info"><div class="bt-kpi-label">Dostupný zostatok</div><div class="bt-kpi-val">${m(cur.available_minor)}</div><div class="bt-kpi-sub">Hotovosť ${m(cur.cash_minor)} · držby ${m(cur.held_minor)}</div></div>
      <div class="bt-kpi"><div class="bt-kpi-label">Viazané v otvorených stávkach</div><div class="bt-kpi-val">${m(cur.locked_open_bets_minor)}</div><div class="bt-kpi-sub">Kapitál ${m(cur.capital_minor)}</div></div>
      <div class="bt-kpi ${expCls}"><div class="bt-kpi-label">Najhoršia otvorená expozícia</div><div class="bt-kpi-val">${cur.exposure_bounded === false && cur.worst_case_open_exposure_minor == null ? '<span class="tag bad">neohraničená</span>' : m(cur.worst_case_open_exposure_minor)}</div><div class="bt-kpi-sub">${cur.exposure_bounded === false ? '<span class="tag bad">neohraničená</span>' : "ohraničená"}</div></div>
      <div class="bt-kpi ${ddCls}"><div class="bt-kpi-label">Aktuálny / Max. drawdown</div><div class="bt-kpi-val">${m(cur.current_drawdown_minor)} / ${m(cur.max_drawdown_minor)}</div><div class="bt-kpi-sub">Čisté herné equity ${m(cur.betting_equity_minor)} (očistené od vkladov/výberov)</div></div>
      <div class="bt-kpi"><div class="bt-kpi-label">Zostávajúci rozpočet straty</div><div class="bt-kpi-val">${m(cur.remaining_loss_budget_day_minor)}</div><div class="bt-kpi-sub">Deň · týždeň ${m(cur.remaining_loss_budget_week_minor)}</div></div>
    </div>
  </section>`;
}
async function renderBankroll() {
  const bq = S.pro.bankrollQuery || { currency: "", from: "", to: "" };
  let err = null;
  try { await loadBankroll({ query: bq, silent: false }); }
  catch (e) { err = e.message; }
  if (!S.key) return;
  const b = S.pro.bankroll;
  const byCur = (b && b.by_currency) || [];
  const bookConc = (b && b.bookmaker_concentration) || [];
  const matchConc = (b && b.match_concentration) || [];
  const unlock = (b && b.unlock_schedule) || [];
  const gubbing = (b && b.profit_limit_risk) || [];

  const curPanels = byCur.map((c) => {
    const m = (n) => fmtMinor(n, c.currency, c.scale);
    const ddPctCur = fmtPctVal(c.current_drawdown_pct, c.current_drawdown_bps);
    const ddPctMax = fmtPctVal(c.max_drawdown_pct, c.max_drawdown_bps);
    const curveRows = (c.equity_curve || []).slice(-12).reverse().map((pt) => `<tr>
      <td>${pt.at_us ? fmtUs(pt.at_us) : "—"}</td>
      <td class="mono">${esc(pt.seq ?? "—")}</td>
      <td class="num">${signedMoneyHtml(pt.betting_equity_minor, c.currency, c.scale)}</td>
      <td class="num mono ${pt.drawdown_minor > 0 ? "down" : "dim"}">${m(pt.drawdown_minor)}</td>
    </tr>`).join("");
    return `<section class="card" data-bankroll-currency="${esc(c.currency)}">
      <div class="bt-head-row"><h3>Skutočná strata a drawdown — ${esc(c.currency)}</h3>
        <span class="tag ${c.exposure_bounded === false ? "bad" : "ok"}">${c.exposure_bounded === false ? "Expozícia neohraničená (neisté tikety)" : "Otvorená expozícia ohraničená"}</span></div>
      <div class="bt-kpis">
        <div class="bt-kpi is-info"><div class="bt-kpi-label">Dostupný zostatok</div><div class="bt-kpi-val">${m(c.available_minor)}</div><div class="bt-kpi-sub">Hotovosť ${m(c.cash_minor)} · držby ${m(c.held_minor)}</div></div>
        <div class="bt-kpi"><div class="bt-kpi-label">Kapitál v otvorených stávkach</div><div class="bt-kpi-val">${m(c.locked_open_bets_minor)}</div><div class="bt-kpi-sub">Celkový kapitál ${m(c.capital_minor)}</div></div>
        <div class="bt-kpi ${c.exposure_bounded === false ? "is-bad" : (c.worst_case_open_exposure_minor > 0 ? "is-warn" : "is-ok")}"><div class="bt-kpi-label">Najhoršia otvorená expozícia</div><div class="bt-kpi-val">${c.exposure_bounded === false && c.worst_case_open_exposure_minor == null ? '<span class="tag bad">neohraničená</span>' : m(c.worst_case_open_exposure_minor)}</div><div class="bt-kpi-sub">Vrátane ohraničených neistých a jednostranného void</div></div>
        <div class="bt-kpi ${(c.remaining_loss_budget_day_minor <= 0 || c.remaining_loss_budget_week_minor <= 0) ? "is-warn" : "is-ok"}"><div class="bt-kpi-label">Zostávajúci rozpočet straty</div><div class="bt-kpi-val">${m(c.remaining_loss_budget_day_minor)}</div><div class="bt-kpi-sub">Dnes · týždeň ${m(c.remaining_loss_budget_week_minor)}</div></div>
        <div class="bt-kpi ${(c.current_drawdown_minor || 0) > 0 ? "is-bad" : "is-ok"}"><div class="bt-kpi-label">Aktuálny drawdown</div><div class="bt-kpi-val">${m(c.current_drawdown_minor)}</div><div class="bt-kpi-sub">${ddPctCur} od vrcholu ${m(c.peak_betting_equity_minor)}</div></div>
        <div class="bt-kpi ${(c.max_drawdown_minor || 0) > 0 ? "is-bad" : "is-ok"}"><div class="bt-kpi-label">Maximálny drawdown</div><div class="bt-kpi-val">${m(c.max_drawdown_minor)}</div><div class="bt-kpi-sub">${ddPctMax}${c.max_drawdown_peak_us && c.max_drawdown_trough_us ? ` · ${fmtUs(c.max_drawdown_peak_us).slice(0, 10)} → ${fmtUs(c.max_drawdown_trough_us).slice(0, 10)}` : ""}</div></div>
      </div>
      <div class="rd-grid">
        <div class="rd-box"><h3>Čisté herné výsledky (bez vkladov/výberov)</h3>
          <dl class="kv">
            <dt>Realizovaný herný P/L</dt><dd>${signedMoneyHtml(c.realized_betting_pnl_minor, c.currency, c.scale)}</dd>
            <dt>Spätné odpisy (reopen debits)</dt><dd class="mono">${m(c.reopen_debits_minor)}</dd>
            <dt>Herné equity</dt><dd>${signedMoneyHtml(c.betting_equity_minor, c.currency, c.scale)}</dd>
            <dt>Vrchol herného equity</dt><dd class="mono">${m(c.peak_betting_equity_minor)}</dd>
          </dl></div>
        <div class="rd-box"><h3>Oddelené peňažné toky vlastníka (nie sú P/L)</h3>
          <dl class="kv">
            <dt>Otvorenie účtov</dt><dd class="mono">${m(c.opening_minor)}</dd>
            <dt>Vklady / Výbery</dt><dd class="mono">${m(c.deposits_minor)} / ${m(c.withdrawals_minor)}</dd>
            <dt>Prevody / Úpravy výpisu</dt><dd class="mono">${m(c.transfers_minor)} / ${m(c.adjustments_minor)}</dd>
            <dt>Čisté peňažné toky spolu</dt><dd class="mono"><b>${m(c.net_cashflows_minor)}</b></dd>
          </dl></div>
      </div>
      ${curveRows ? `<details><summary>Vývoj herného equity a drawdownu (posledných ${Math.min(12, c.equity_curve.length)} bodov)</summary>
        <div class="tbl-wrap"><table class="tbl"><tr><th>Čas</th><th>Seq</th><th class="num">Herné equity</th><th class="num">Drawdown</th></tr>${curveRows}</table></div></details>` : ""}
    </section>`;
  }).join("");

  const bookRows = bookConc.map((r) => {
    const pct = Number.isFinite(Number(r.share_bps)) ? Math.max(0, Math.min(100, Number(r.share_bps) / 100)) : 0;
    const mCls = pct >= 50 ? "bad" : pct >= 35 ? "warn" : "";
    return `<tr><td><b>${esc(bookLabel(r.book))}</b></td><td class="mono">${esc(r.currency)}</td>
      <td class="num mono">${fmtMinor(r.capital_minor, r.currency, r.scale)}</td>
      <td class="num mono">${fmtMinor(r.locked_minor, r.currency, r.scale)}</td>
      <td class="num mono">${fmtMinor(r.available_minor, r.currency, r.scale)}</td>
      <td class="num mono">${fmtPctVal(null, r.share_bps)}</td>
      <td><progress class="bt-meter ${mCls}" value="${pct.toFixed(1)}" max="100"></progress></td></tr>`;
  }).join("");

  const matchRows = matchConc.map((r) => {
    const pct = Number.isFinite(Number(r.share_bps)) ? Math.max(0, Math.min(100, Number(r.share_bps) / 100)) : 0;
    const mCls = r.bounded === false || pct >= 30 ? "bad" : pct >= 15 ? "warn" : "";
    const ops = (r.op_ids || []).map((id) => `<a href="#" data-open-op="${esc(id)}">${esc(id)}</a>`).join(", ") || "—";
    return `<tr><td><b>${esc(r.label || r.match_key)}</b><div class="dim">${esc(r.sport || "")}</div></td>
      <td>${r.start_us ? fmtUs(r.start_us) : "—"}</td>
      <td class="num mono">${fmtMinor(r.locked_minor, r.currency, r.scale)}</td>
      <td class="num mono">${fmtMinor(r.worst_case_loss_minor, r.currency, r.scale)}${r.bounded === false ? ' <span class="tag bad">neohraničené</span>' : ""}</td>
      <td class="num mono">${fmtPctVal(null, r.share_bps)}</td>
      <td><progress class="bt-meter ${mCls}" value="${pct.toFixed(1)}" max="100"></progress></td>
      <td class="mono">${ops}</td></tr>`;
  }).join("");

  const unlockRows = unlock.map((u) => {
    const ops = (u.op_ids || []).map((id) => `<a href="#" data-open-op="${esc(id)}">${esc(id)}</a>`).join(", ") || "—";
    return `<tr><td><b>${esc(u.label || u.window)}</b></td>
      <td>${u.earliest_start_us ? fmtUs(u.earliest_start_us) : "—"}</td>
      <td class="num mono">${esc(u.ticket_count ?? 0)}</td>
      <td class="num mono">${fmtMinor(u.locked_minor, u.currency, u.scale)}</td>
      <td class="mono">${ops}</td></tr>`;
  }).join("");

  const gubRows = gubbing.map((g) => `<tr>
    <td><b>${esc(bookLabel(g.book))}</b> · ${esc(g.alias || "")}</td>
    <td class="num mono">${fmtMinor(g.profit_threshold_minor, g.currency, g.scale)}</td>
    <td class="mono">${g.health_weeks ? esc(weeksLabel(g.health_weeks)) : "—"}</td>
    <td>${esc(g.action || "—")}</td>
    <td>${g.blocked ? '<span class="tag bad">blokovaný</span>' : g.needs_review ? '<span class="tag warn">vyžaduje revíziu</span>' : g.triggered ? '<span class="tag warn">prah zisku dosiahnutý</span>' : '<span class="tag ok">pod prahom</span>'}</td>
    <td><button type="button" class="btn sm" data-goto-view="accounts">Pravidlá účtu</button></td>
  </tr>`).join("");

  viewEl().innerHTML = `
  <section class="card"><h2>Bankroll a skutočný drawdown</h2>
    <div class="bt-callout info"><b>Oddelenie strát od pohybov vlastníka:</b> Skutočná strata a drawdown sa počítajú výlučne z herného výsledku (očistené od vkladov, výberov, prevodov a úprav). Výber peňazí vlastníkom sa nikdy nepočíta ako strata.</div>
    <form class="filters" id="bankroll-filters">
      <div class="field"><label for="bk-currency">Mena (nepovinné)</label><input id="bk-currency" maxlength="3" value="${esc(bq.currency || "")}" placeholder="EUR"></div>
      <div class="field"><label for="bk-from">Od (dátum)</label><input id="bk-from" type="date" value="${esc(bq.from || "")}"></div>
      <div class="field"><label for="bk-to">Do (bez, dátum)</label><input id="bk-to" type="date" value="${esc(bq.to || "")}"></div>
      <button type="submit" class="btn primary">Obnoviť</button>
    </form>
    ${err ? `<p class="err">Bankroll sa nepodarilo načítať: ${esc(err)}</p>` : ""}
    <p class="hint">Časové pásmo: ${esc(b?.timezone || TZ)} · k seq ${esc(b?.as_of_seq ?? "—")} · ${b?.as_of_us ? fmtUs(b.as_of_us) : ""}</p>
  </section>
  ${curPanels || '<section class="card"><p class="muted">Zatiaľ žiadne bankroll dáta.</p></section>'}
  <div class="grid">
    <section class="card"><h3>Koncentrácia podľa stávkovky</h3>
      ${bookRows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Stávkovka</th><th>Mena</th><th class="num">Kapitál</th><th class="num">Viazané</th><th class="num">Dostupné</th><th class="num">Podiel</th><th>Vizuálne</th></tr>${bookRows}</table></div>` : `<p class="muted">Žiadna koncentrácia podľa stávkovky.</p>`}</section>
    <section class="card"><h3>Harmonogram uvoľnenia kapitálu</h3>
      ${unlockRows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Okno vyhodnotenia</th><th>Najskorší štart</th><th class="num">Tikety</th><th class="num">Viazaný kapitál</th><th>Operácie</th></tr>${unlockRows}</table></div>` : `<p class="muted">Žiadny otvorený kapitál čakajúci na uvoľnenie.</p>`}</section>
  </div>
  <section class="card"><h3>Koncentrácia podľa zápasu</h3>
    ${matchRows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Zápas</th><th>Štart</th><th class="num">Viazané</th><th class="num">Najhoršia strata</th><th class="num">Podiel</th><th>Vizuálne</th><th>Operácie</th></tr>${matchRows}</table></div>` : `<p class="muted">Žiadna otvorená expozícia na konkrétny zápas.</p>`}</section>
  <section class="card gubbing-card" id="gubbing-risk-panel">
    <div class="bt-head-row"><h3>Riziko limitu zisku / obmedzenia účtu (gubbing)</h3><span class="tag warn">Kladný zisk — nie strata bankrollu</span></div>
    <p class="hint">Toto pravidlo sleduje vysoký kladný zisk na jednotlivých kontách ako signál rizika limitovania zo strany stávkovky (gubbing). Pravidlo ostáva zachované; nejde o drawdown ani hernú stratu.</p>
    ${gubRows ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Konto</th><th class="num">Prah zisku</th><th>Okno</th><th>Akcia</th><th>Stav</th><th></th></tr>${gubRows}</table></div>` : `<p class="muted">Žiadne kontá s nastaveným prahom zisku.</p>`}
  </section>`;

  const bf = $("#bankroll-filters");
  if (bf) bf.addEventListener("submit", (e) => {
    e.preventDefault();
    S.pro.bankrollQuery = {
      currency: $("#bk-currency").value.trim().toUpperCase(),
      from: $("#bk-from").value,
      to: $("#bk-to").value,
    };
    renderBankroll();
  });
}

/* --- Feature 4: Expected vs. Realized Arbitrage P/L Attribution --- */
const ATTR_BUCKETS = [
  ["odds_drift", "Posun kurzu"],
  ["rounding", "Zaokrúhlenie vkladov"],
  ["fees_deductions", "Poplatky a zrážky"],
  ["capped_reduced_stake", "Obmedzený / znížený vklad"],
  ["partial_execution", "Čiastočná realizácia"],
  ["refund_void", "Vratka / void / storno"],
  ["settlement_variance", "Rozdiel vyhodnotenia"],
  ["unexplained_variance", "Nevysvetlený rozdiel"],
];
async function loadReportAttribution(rep, q = {}) {
  const aq = {};
  if (rep && rep.from) aq.from = rep.from;
  else if (q.from) aq.from = q.from;
  if (rep && rep.to) aq.to = rep.to;
  else if (q.to) aq.to = q.to;
  if (q.account) aq.account = q.account;
  if (q.book) aq.book = q.book;
  if (rep && rep.as_of_seq != null) aq.as_of_seq = rep.as_of_seq;
  const d = await apiGetOptional("/attribution", { query: aq });
  if (!S.key) return null;
  S.pro.reportAttribution = d;
  return d;
}
async function loadOpAttribution(opId) {
  if (!opId) { S.pro.opAttribution = null; return null; }
  const d = await apiGetOptional("/attribution", { query: { op: opId } });
  if (!S.key) return null;
  const item = (d && Array.isArray(d.items) && d.items.find((x) => x.op_id === opId)) || (d && d.items && d.items[0]) || null;
  S.pro.opAttribution = item;
  return item;
}
function attributionBucketsHtml(buckets, cur, sc) {
  if (!buckets || typeof buckets !== "object") return `<p class="muted">Rozpad odchýlky nie je k dispozícii pre nevyrovnanú operáciu.</p>`;
  return `<div class="attr-buckets">${ATTR_BUCKETS.map(([k, label]) => `
    <div class="attr-bucket"><span class="attr-bucket-name">${esc(label)}</span>
      <span class="attr-bucket-val">${signedMoneyHtml(buckets[k], cur, sc)}</span></div>`).join("")}</div>`;
}
function isOpSettledSafe(item, opObj = null) {
  if (!item || item.status !== "settled" || !Number.isSafeInteger(item.final_pnl_minor)) return false;
  if (opObj && Array.isArray(opObj.tickets)) {
    const anyOpen = opObj.tickets.some((t) =>
      !["accepted", "rejected", "not_submitted"].includes(t.submission)
      || (t.open_minor || 0) > 0 || (t.hold_minor || 0) > 0 || (t.pending_cost_minor || 0) > 0);
    if (anyOpen) return false;
  }
  return true;
}
function operationAttributionHtml(o, attr) {
  if (!attr) return "";
  const cur = attr.currency || "EUR", sc = Number.isInteger(attr.scale) ? attr.scale : 2;
  const settled = isOpSettledSafe(attr, o);
  if (!settled) {
    return `<section class="card attr-unsettled" id="op-attribution" aria-labelledby="op-attr-h">
      <div class="bt-head-row"><h2 id="op-attr-h">Atribúcia P/L operácie</h2><span class="tag warn">Nevyrovnané — konečný P/L sa nezobrazuje</span></div>
      <div class="attr-flow">
        <div class="attr-stage"><div class="bt-kpi-label">1. Očakávaný zisk pri detekcii</div><div class="bt-kpi-val">${signedMoneyHtml(attr.detection_expected_profit_minor, cur, sc)}</div><div class="bt-kpi-sub">${attr.detection_profit_pct != null ? esc(attr.detection_profit_pct) + " %" : "—"}</div></div>
        <div class="attr-arrow" aria-hidden="true">→</div>
        <div class="attr-stage"><div class="bt-kpi-label">2. Očakávaný zisk pri schválení plánu</div><div class="bt-kpi-val">${signedMoneyHtml(attr.plan_expected_profit_minor, cur, sc)}</div><div class="bt-kpi-sub">Plánovaný vklad ${fmtMinor(attr.plan_stake_minor, cur, sc)}</div></div>
        <div class="attr-arrow" aria-hidden="true">→</div>
        <div class="attr-stage"><div class="bt-kpi-label">3. Skutočný čistý P/L</div><div class="bt-kpi-val"><span class="tag warn">Nevyrovnané</span></div><div class="bt-kpi-sub">Konečný P/L sa zobrazí až po vyhodnotení a pripísaní všetkých nôh.</div></div>
      </div>
    </section>`;
  }
  return `<section class="card" id="op-attribution" aria-labelledby="op-attr-h">
    <div class="bt-head-row"><h2 id="op-attr-h">Atribúcia P/L operácie (očakávaný vs. realizovaný)</h2><span class="tag ok">Vyrovnané</span></div>
    <div class="attr-flow">
      <div class="attr-stage"><div class="bt-kpi-label">1. Očakávaný zisk pri detekcii</div><div class="bt-kpi-val">${signedMoneyHtml(attr.detection_expected_profit_minor, cur, sc)}</div><div class="bt-kpi-sub">${attr.detection_profit_pct != null ? esc(attr.detection_profit_pct) + " %" : "—"}</div></div>
      <div class="attr-arrow" aria-hidden="true">→</div>
      <div class="attr-stage"><div class="bt-kpi-label">2. Očakávaný zisk pri schválení plánu</div><div class="bt-kpi-val">${signedMoneyHtml(attr.plan_expected_profit_minor, cur, sc)}</div><div class="bt-kpi-sub">Rozdiel od detekcie ${signedMoneyHtml(attr.delta_detection_to_plan_minor, cur, sc)}</div></div>
      <div class="attr-arrow" aria-hidden="true">→</div>
      <div class="attr-stage"><div class="bt-kpi-label">3. Skutočný vyrovnaný čistý P/L</div><div class="bt-kpi-val">${signedMoneyHtml(attr.final_pnl_minor, cur, sc)}</div><div class="bt-kpi-sub">Rozdiel od plánu ${signedMoneyHtml(attr.delta_plan_to_actual_minor, cur, sc)}</div></div>
    </div>
    <h3>Rozpad odchýlky (plán → skutočnosť)</h3>
    ${attributionBucketsHtml(attr.buckets, cur, sc)}
  </section>`;
}
function reportAttributionHtml() {
  const attr = S.pro.reportAttribution;
  if (!attr) return "";
  const sums = attr.summary_by_currency || [];
  const items = attr.items || [];
  if (!sums.length && !items.length) return "";
  const sumBlocks = sums.map((s) => {
    const cur = s.currency || "EUR", sc = Number.isInteger(s.scale) ? s.scale : 2;
    return `<div class="rd-box">
      <div class="bt-head-row"><h3>Súhrn atribúcie (${esc(cur)})</h3>
        <div class="bt-pills"><span class="tag ok">vyrovnané: ${esc(s.settled_ops_count ?? 0)}</span>
        ${s.unsettled_ops_count ? `<span class="tag warn">nevyrovnané (vylúčené z konečného P/L): ${esc(s.unsettled_ops_count)}</span>` : ""}</div></div>
      <div class="attr-flow">
        <div class="attr-stage"><div class="bt-kpi-label">Detekcia (očak. zisk)</div><div class="bt-kpi-val">${signedMoneyHtml(s.detection_expected_profit_minor, cur, sc)}</div></div>
        <div class="attr-arrow" aria-hidden="true">→</div>
        <div class="attr-stage"><div class="bt-kpi-label">Schválenie plánu (očak. zisk)</div><div class="bt-kpi-val">${signedMoneyHtml(s.plan_expected_profit_minor, cur, sc)}</div></div>
        <div class="attr-arrow" aria-hidden="true">→</div>
        <div class="attr-stage"><div class="bt-kpi-label">Skutočný čistý P/L</div><div class="bt-kpi-val">${signedMoneyHtml(s.actual_realized_pnl_minor, cur, sc)}</div><div class="bt-kpi-sub">Odchýlka od plánu ${signedMoneyHtml(s.total_delta_vs_plan_minor, cur, sc)} · od detekcie ${signedMoneyHtml(s.total_delta_vs_detection_minor, cur, sc)}</div></div>
      </div>
      ${attributionBucketsHtml(s.buckets, cur, sc)}
    </div>`;
  }).join("");
  const itemRows = items.map((it) => {
    const cur = it.currency || "EUR", sc = Number.isInteger(it.scale) ? it.scale : 2;
    const settled = isOpSettledSafe(it);
    const bDetail = settled && it.buckets
      ? `<details><summary>rozpad</summary>${ATTR_BUCKETS.filter(([k]) => it.buckets[k]).map(([k, lbl]) => `<div>${esc(lbl)}: ${signedMoneyHtml(it.buckets[k], cur, sc)}</div>`).join("") || '<span class="dim">bez odchýlky</span>'}</details>`
      : `<span class="dim">čaká na vyrovnanie</span>`;
    return `<tr data-attr-op="${esc(it.op_id)}" data-attr-status="${settled ? "settled" : "unsettled"}">
      <td class="mono"><a href="#" data-open-op="${esc(it.op_id)}">${esc(it.op_id)}</a></td>
      <td>${esc(it.event_label || "—")}<div class="dim">${esc(it.sport || "")}${it.market ? " · " + esc(it.market) : ""}</div></td>
      <td>${settled ? '<span class="tag ok">vyrovnané</span>' : '<span class="tag warn">nevyrovnané</span>'}</td>
      <td class="num">${signedMoneyHtml(it.detection_expected_profit_minor, cur, sc)}</td>
      <td class="num">${signedMoneyHtml(it.plan_expected_profit_minor, cur, sc)}</td>
      <td class="num">${settled ? signedMoneyHtml(it.final_pnl_minor, cur, sc) : '<span class="tag warn">nevyrovnané</span>'}</td>
      <td class="num">${settled ? signedMoneyHtml(it.delta_plan_to_actual_minor, cur, sc) : '<span class="dim">—</span>'}</td>
      <td>${bDetail}</td>
    </tr>`;
  }).join("");
  return `<section class="card" id="report-attribution" aria-labelledby="rep-attr-h">
    <h2 id="rep-attr-h">Atribúcia arbitrážneho P/L (očakávaný vs. realizovaný)</h2>
    <p class="hint">Porovnáva očakávaný zisk pri detekcii → pri schválení plánu → skutočný vyrovnaný čistý P/L. Nevyrovnané operácie nikdy nezobrazujú konečný P/L.</p>
    ${sumBlocks}
    ${itemRows ? `<details open><summary>Operácie v atribúcii (${items.length})</summary>
      <div class="tbl-wrap"><table class="tbl"><tr><th>Operácia</th><th>Udalosť</th><th>Stav</th><th class="num">Detekcia očak.</th><th class="num">Plán očak.</th><th class="num">Skutočný P/L</th><th class="num">Rozdiel vs plán</th><th>Rozpad</th></tr>${itemRows}</table></div></details>` : ""}
  </section>`;
}

/* --- Feature 5: Offline Bookmaker Statement CSV/XLSX Import & Reconciliation Preview --- */
const STMT_CLASS_META = {
  exact_match: { label: "Presná zhoda", tag: "ok", rowCls: "stmt-row-exact" },
  discrepancy: { label: "Rozdiel polí", tag: "bad", rowCls: "stmt-row-discrepancy" },
  ambiguous: { label: "Nejednoznačné (ručný výber)", tag: "warn", rowCls: "stmt-row-ambiguous" },
  unmatched_statement: { label: "Len vo výpise", tag: "rs", rowCls: "stmt-row-unmatched" },
  unmatched_ledger: { label: "Len v knihe", tag: "rs", rowCls: "stmt-row-unmatched" },
  balance_only_row: { label: "Len zostatok (informačné)", tag: "", rowCls: "stmt-row-balance" },
};
function defaultStmtSelection(row) {
  const cls = row.classification;
  if (cls === "balance_only_row") {
    return { action: "ignore", ticket_id: null, note: "" };
  }
  if (cls === "exact_match") {
    const lm = row.ledger_match || {};
    const tid = lm.ticket_id || lm.id || null;
    const isAccepted = !lm.submission || lm.submission === "accepted";
    const stmtExt = row.statement && (row.statement.external_ticket_id || row.statement.ticket_id);
    const ledExt = lm.external_ticket_id || lm.external_id;
    const needsExt = !ledExt && !!stmtExt && isAccepted;
    return { action: needsExt && tid ? "attach_external_id" : "acknowledge_match", ticket_id: tid, note: "" };
  }
  if (cls === "discrepancy") {
    const lm = row.ledger_match || {};
    return { action: "flag_review", ticket_id: lm.ticket_id || lm.id || null, note: "" };
  }
  if (cls === "ambiguous") {
    // Nikdy nepredvyberaj zhodu — operátor musí vedome vybrať kandidáta a akciu.
    return { action: "ignore", ticket_id: null, note: "" };
  }
  return { action: "ignore", ticket_id: null, note: "" };
}
function initStmtSelections(preview) {
  const map = {};
  for (const r of (preview && preview.rows) || []) map[r.row_id] = defaultStmtSelection(r);
  S.pro.stmtSelections = map;
}
function fmtStmtSide(obj, cur, sc) {
  if (!obj) return "—";
  const parts = [];
  const ext = obj.external_ticket_id || obj.ticket_id || obj.external_id;
  if (ext) parts.push(`<span class="mono">${esc(ext)}</span>`);
  if (obj.stake_minor != null) parts.push(`vklad ${fmtMinor(obj.stake_minor, cur, sc)}`);
  if (obj.payout_minor != null) parts.push(`výplata ${fmtMinor(obj.payout_minor, cur, sc)}`);
  if (obj.amount_minor != null && obj.stake_minor == null && obj.payout_minor == null) parts.push(`suma ${fmtMinor(obj.amount_minor, cur, sc)}`);
  if (obj.fee_minor != null && obj.fee_minor !== 0) parts.push(`poplatok ${fmtMinor(obj.fee_minor, cur, sc)}`);
  if (obj.odds != null) parts.push(`@ ${esc(obj.odds)}`);
  if (obj.status) parts.push(`<span class="tag">${esc(obj.status)}</span>`);
  if (obj.balance_minor != null) parts.push(`zostatok ${fmtMinor(obj.balance_minor, cur, sc)}`);
  const ts = obj.timestamp_iso || obj.timestamp || (Number.isSafeInteger(obj.timestamp_us) ? fmtUs(obj.timestamp_us) : (Number.isSafeInteger(obj.at_us) ? fmtUs(obj.at_us) : ""));
  if (ts) parts.push(`<span class="dim">${esc(ts)}</span>`);
  if (obj.event) parts.push(`<div class="dim">${esc(obj.event)}</div>`);
  return parts.join(" · ") || "—";
}
function renderStatements() {
  const prev = S.pro.stmtPreview;
  const fMeta = S.pro.stmtFile;
  const filt = S.pro.stmtFilter || "all";
  const res = S.pro.stmtResult;
  const selBook = (fMeta && fMeta.bookmaker) || BOOKS[0];
  const selAcct = (fMeta && fMeta.account) || "";
  const selCur = (fMeta && fMeta.currency) || "EUR";

  let previewHtml = "";
  if (prev) {
    const cur = prev.currency || selCur || "EUR";
    const sc = Number.isInteger(prev.scale) ? prev.scale : 2;
    const sum = prev.summary || {};
    const allRows = prev.rows || [];
    const shownRows = filt === "all" ? allRows : allRows.filter((r) => r.classification === filt);
    const chips = [
      ["all", `Všetky (${allRows.length})`],
      ["exact_match", `Presná zhoda (${sum.exact_match ?? 0})`],
      ["discrepancy", `Rozdiely (${sum.discrepancy ?? 0})`],
      ["ambiguous", `Nejednoznačné (${sum.ambiguous ?? 0})`],
      ["unmatched_statement", `Len vo výpise (${sum.unmatched_statement ?? 0})`],
      ["balance_only_row", `Len zostatok (${sum.balance_only_row ?? 0})`],
    ].map(([k, lbl]) => `<button type="button" class="chip${filt === k ? " active" : ""}" data-action="stmt-filter" data-filter="${esc(k)}">${esc(lbl)}</button>`).join("");

    const warningsHtml = (prev.parse_warnings || []).length
      ? `<div class="bt-callout warn"><b>Upozornenia parsera (${prev.parse_warnings.length}):</b><ul>${prev.parse_warnings.map((w) => `<li>${esc(typeof w === "string" ? w : JSON.stringify(w))}</li>`).join("")}</ul></div>` : "";

    const rowHtml = shownRows.map((r) => {
      const meta = STMT_CLASS_META[r.classification] || { label: r.classification, tag: "", rowCls: "" };
      const sel = S.pro.stmtSelections[r.row_id] || defaultStmtSelection(r);
      const isBalanceOnly = r.classification === "balance_only_row" || r.can_infer_acceptance === false && r.classification === "balance_only_row";
      const isAmbig = r.classification === "ambiguous";
      const lm = r.ledger_match || null;
      const fmtDiffVal = (field, val) => {
        if (val == null) return "—";
        if (typeof field === "string" && field.endsWith("_minor") && Number.isSafeInteger(val)) return fmtMinor(val, cur, sc);
        if (typeof field === "string" && field.endsWith("_us") && Number.isSafeInteger(val)) return fmtUs(val);
        return esc(val);
      };
      const diffsHtml = (r.diffs || []).length
        ? `<ul class="stmt-diffs">${r.diffs.map((d) => `<li><b>${esc(d.field)}:</b> výpis <span class="mono">${fmtDiffVal(d.field, d.statement)}</span> ≠ kniha <span class="mono">${fmtDiffVal(d.field, d.ledger)}</span>${d.note ? " — " + esc(d.note) : ""}</li>`).join("")}</ul>` : "";
      const cands = Array.isArray(r.candidates) ? r.candidates : [];
      const candSelect = isAmbig
        ? `<div class="field"><label>Vyber kandidáta tiketu (povinné pre párovanie)</label>
            <select class="stmt-sel" data-stmt-cand="${esc(r.row_id)}"><option value="">— nevybraný tiket —</option>${cands.map((c) => {
              const cid = c.ticket_id || c.id || "";
              const cExt = c.external_ticket_id || c.external_id || "";
              const cStake = c.stake_minor ?? c.accepted_minor;
              const lbl = `${cid}${cExt ? " · " + cExt : ""}${cStake != null ? " · " + fmtMinor(cStake, cur, sc) : ""}${c.submission ? " · " + c.submission : ""}`;
              return `<option value="${esc(cid)}"${sel.ticket_id === cid ? " selected" : ""}>${esc(lbl)}</option>`;
            }).join("")}</select></div>` : "";
      let actionCtrl = "";
      if (isBalanceOnly) {
        actionCtrl = `<span class="tag">Len informačné</span><div class="dim">Zostatok nikdy nepotvrdzuje prijatie tiketu (can_infer_acceptance=false).</div>`;
      } else {
        const stmtHasExt = !!(r.statement && (r.statement.external_ticket_id || r.statement.ticket_id));
        const lmAccepted = !lm || !lm.submission || lm.submission === "accepted";
        const anyAcceptedCand = !isAmbig || cands.some((c) => !c.submission || c.submission === "accepted");
        const allowAttach = stmtHasExt && ((!!lm && lmAccepted) || (isAmbig && anyAcceptedCand));
        const allowAck = r.classification === "exact_match" || isAmbig;
        const opts = [
          ["ignore", "Ignorovať (bez zápisu)"],
          ...(allowAck ? [["acknowledge_match", "Potvrdiť zhodu"]] : []),
          ...(allowAttach ? [["attach_external_id", "Pripojiť externé ID tiketu"]] : []),
          ["flag_review", "Otvoriť revíziu nesúladu"],
        ].map(([v, l]) => `<option value="${v}"${sel.action === v ? " selected" : ""}>${l}</option>`).join("");
        actionCtrl = `<select class="stmt-sel" data-stmt-act="${esc(r.row_id)}">${opts}</select>${candSelect}
          <input class="stmt-note-in" type="text" maxlength="200" placeholder="Poznámka (nepovinné)" data-stmt-note="${esc(r.row_id)}" value="${esc(sel.note || "")}">`;
      }
      const lmExt = lm && (lm.external_ticket_id || lm.external_id);
      const lmStake = lm ? (lm.stake_minor ?? lm.accepted_minor) : null;
      const lmStatus = lm && (lm.canonical_status || lm.status || lm.submission);
      const matchCell = lm
        ? `<div><span class="mono">${esc(lm.ticket_id || lm.id || "—")}</span>${lmExt ? " · ext " + esc(lmExt) : ""}${lmStake != null ? " · " + fmtMinor(lmStake, cur, sc) : ""}${lmStatus ? ` <span class="tag">${esc(lmStatus)}</span>` : ""}</div>${diffsHtml}`
        : isAmbig
          ? `<div class="warn">${cands.length} kandidáti — vyžaduje ručné potvrdenie</div>${diffsHtml}`
          : `<span class="dim">${esc(r.note || (isBalanceOnly ? "Len snímka zostatku — bez párovania tiketu" : "Bez protistrany v knihe"))}</span>`;
      return `<tr class="${meta.rowCls}" data-stmt-row="${esc(r.row_id)}" data-stmt-class="${esc(r.classification)}">
        <td class="mono">${esc(r.row_number ?? "—")}</td>
        <td><span class="tag ${meta.tag}">${esc(meta.label)}</span>${r.row_kind ? `<div class="dim">${esc(r.row_kind)}</div>` : ""}${r.match_rule ? `<div class="dim">${esc(r.match_rule)}</div>` : ""}</td>
        <td>${fmtStmtSide(r.statement, cur, sc)}</td>
        <td>${matchCell}</td>
        <td>${actionCtrl}</td>
      </tr>`;
    }).join("");

    const unmatchedLedger = (prev.unmatched_ledger_tickets || []).map((t) => {
      const uStake = t.stake_minor ?? t.accepted_minor;
      const uTs = t.timestamp_us ?? t.accepted_us;
      return `<tr>
      <td class="mono"><a href="#" data-open-ticket="${esc(t.ticket_id || t.id)}">${esc(t.ticket_id || t.id)}</a></td>
      <td class="mono">${esc(t.external_ticket_id || t.external_id || "—")}</td>
      <td class="num mono">${uStake != null ? fmtMinor(uStake, cur, sc) : "—"}</td>
      <td>${esc(t.submission || "")} / ${esc(t.result || t.canonical_status || "")}</td>
      <td>${uTs ? fmtUs(uTs) : "—"}</td>
    </tr>`;
    }).join("");

    previewHtml = `<section class="card" id="stmt-preview-card" aria-labelledby="stmt-prev-h">
      <div class="bt-head-row"><h2 id="stmt-prev-h">Náhľad párovania výpisu: ${esc(prev.filename || "")}</h2>
        <span class="mono dim">preview_id ${esc(prev.preview_id || "—")} · ${esc(prev.row_count ?? allRows.length)} riadkov</span></div>
      ${warningsHtml}
      <div class="chip-bar" role="group" aria-label="Filter klasifikácie riadkov">${chips}</div>
      <div class="tbl-wrap"><table class="tbl"><tr><th>#</th><th>Klasifikácia</th><th>Riadok výpisu</th><th>Kniha / Rozdiely</th><th>Ručná akcia pri potvrdení</th></tr>
        ${rowHtml || '<tr><td colspan="5">Žiadne riadky pre zvolený filter.</td></tr>'}</table></div>
      ${unmatchedLedger ? `<details><summary>Tikety v knihe mimo výpisu (${prev.unmatched_ledger_tickets.length})</summary>
        <div class="tbl-wrap"><table class="tbl"><tr><th>Tiket</th><th>Externé ID</th><th class="num">Vklad</th><th>Stav</th><th>Čas prijatia</th></tr>${unmatchedLedger}</table></div></details>` : ""}
      <div class="row">
        <button type="button" class="btn primary" data-action="stmt-confirm" ${S.pro.stmtBusy ? "disabled" : ""}>Potvrdiť vybrané akcie z náhľadu…</button>
        <button type="button" class="btn" data-action="stmt-clear">Zrušiť náhľad</button>
      </div>
      <p class="hint">Potvrdenie zapisuje iba tebou vybrané zmeny (pripojenie externého ID, revízia nesúladu, potvrdenie zhody). Nikdy nevytvára falošné prijatie tiketu zo zmeny zostatku.</p>
    </section>`;
  }

  const resHtml = res ? `<section class="card" id="stmt-confirm-result" role="status">
    <h3>Potvrdenie výpisu zapísané</h3>
    <p><span class="tag ok">${res.duplicate ? "duplicitná odpoveď (idempotentná)" : "zapísané"}</span> · k seq <span class="mono">${esc(res.last_seq ?? "—")}</span> · preview <span class="mono">${esc(res.preview_id || "")}</span></p>
    <dl class="kv">
      <dt>Pripojené externé ID</dt><dd class="mono">${esc(res.applied?.attached_external_ids ?? 0)}</dd>
      <dt>Otvorené revízie</dt><dd class="mono">${esc(res.applied?.reviews_opened ?? 0)}</dd>
      <dt>Potvrdené zhody</dt><dd class="mono">${esc(res.applied?.acknowledged ?? 0)}</dd>
      <dt>Ignorované riadky</dt><dd class="mono">${esc(res.applied?.ignored ?? 0)}</dd>
    </dl>
  </section>` : "";

  viewEl().innerHTML = `
  <section class="card" aria-labelledby="stmt-h">
    <h2 id="stmt-h">Import výpisov stávkoviek (CSV / XLSX — offline)</h2>
    <div class="bt-callout info"><b>100 % offline spracovanie:</b> Nahraj lokálne stiahnutý výpis <code>.csv</code> alebo <code>.xlsx</code>. BetTracker nikdy neposiela požiadavky na stávkovku, neprihlasuje sa a nikdy neodvodzuje prijatie tiketu iba zo zmeny zostatku.</div>
    <form class="fin" id="form-stmt-upload">
      <div class="row2">
        ${bookSelect("stmt-book", "Stávkovka", selBook)}
        <div class="field"><label for="stmt-account">Konto (nepovinné)</label>
          <select id="stmt-account"><option value="">podľa stávkovky</option>${[...S.accounts.values()].map((a) => `<option value="${esc(a.id)}"${a.id === selAcct ? " selected" : ""}>${esc(acctLabel(a.id))}</option>`).join("")}</select></div>
      </div>
      <div class="row2">
        <div class="field"><label for="stmt-currency">Mena výpisu</label><input id="stmt-currency" value="${esc(selCur)}" maxlength="3" pattern="[A-Za-z]{3}" required></div>
        <div class="field stmt-drop"><label for="stmt-file">Súbor výpisu (.csv alebo .xlsx, max 3,5 MiB)</label>
          <input id="stmt-file" type="file" accept=".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"></div>
      </div>
      <div class="row"><button type="submit" class="btn primary" id="stmt-preview-btn" ${S.pro.stmtBusy ? "disabled" : ""}>Načítať náhľad párovania</button></div>
    </form>
  </section>
  ${resHtml}
  ${previewHtml}`;
  bindStatementsView();
}
function bindStatementsView() {
  const form = $("#form-stmt-upload");
  if (form) form.addEventListener("submit", onStatementPreviewSubmit);
  $$("#view [data-stmt-act]").forEach((sel) => sel.addEventListener("change", () => {
    const rid = sel.dataset.stmtAct;
    S.pro.stmtSelections[rid] = { ...(S.pro.stmtSelections[rid] || {}), action: sel.value };
  }));
  $$("#view [data-stmt-cand]").forEach((sel) => sel.addEventListener("change", () => {
    const rid = sel.dataset.stmtCand;
    S.pro.stmtSelections[rid] = { ...(S.pro.stmtSelections[rid] || {}), ticket_id: sel.value || null };
  }));
  $$("#view [data-stmt-note]").forEach((inp) => inp.addEventListener("input", () => {
    const rid = inp.dataset.stmtNote;
    S.pro.stmtSelections[rid] = { ...(S.pro.stmtSelections[rid] || {}), note: inp.value };
  }));
}
async function onStatementPreviewSubmit(e) {
  e.preventDefault();
  if (!S.key || S.pro.stmtBusy) return;
  const bookmaker = $("#stmt-book")?.value || "";
  const account = $("#stmt-account")?.value || null;
  const currency = ($("#stmt-currency")?.value || "EUR").trim().toUpperCase();
  const fileEl = $("#stmt-file");
  const file = fileEl && fileEl.files && fileEl.files[0];
  if (!bookmaker) return banner("Vyber stávkovku.", "bad");
  if (!/^[A-Z]{3}$/.test(currency)) return banner("Zadaj platný 3-písmenový kód meny.", "bad");
  if (!file) return banner("Vyber lokálny súbor .csv alebo .xlsx.", "bad");
  const lower = (file.name || "").toLowerCase();
  if (!lower.endsWith(".csv") && !lower.endsWith(".xlsx")) return banner("Podporované sú iba súbory .csv a .xlsx.", "bad");
  if (file.size > 3.5 * 1024 * 1024) return banner("Súbor je príliš veľký (max 3,5 MiB).", "bad");
  S.pro.stmtBusy = true;
  renderStatements();
  try {
    const buf = await file.arrayBuffer();
    const content_base64 = arrayBufferToBase64(buf);
    const payload = { bookmaker, account: account || null, filename: file.name, content_base64, currency };
    const r = await apiPost("/statements/preview", payload, { timeoutMs: 30000 });
    if (!S.key) return;
    if (r.status !== 200 || !r.data) {
      banner("Náhľad výpisu zlyhal: " + ((r.data && (r.data.error || r.data.message)) || ("HTTP " + r.status)), "bad");
      return;
    }
    S.pro.stmtFile = payload;
    S.pro.stmtPreview = r.data;
    S.pro.stmtFilter = "all";
    S.pro.stmtResult = null;
    initStmtSelections(r.data);
    banner(`Náhľad pripravený (${r.data.row_count ?? (r.data.rows || []).length} riadkov). Skontroluj rozdiely a nejednoznačné riadky pred potvrdením.`, "ok");
  } catch (err) {
    banner("Náhľad výpisu sa nepodarilo načítať: " + err.message, "bad");
  } finally {
    S.pro.stmtBusy = false;
    if (S.key && S.view === "statements") renderStatements();
  }
}
async function onStatementConfirmClick() {
  const prev = S.pro.stmtPreview;
  const fMeta = S.pro.stmtFile;
  if (!S.key || !prev || !fMeta || S.pro.stmtBusy) return;
  const selections = [];
  const counts = { attach_external_id: 0, flag_review: 0, acknowledge_match: 0, ignore: 0 };
  for (const row of prev.rows || []) {
    const isBalance = row.classification === "balance_only_row";
    const sel = isBalance ? { action: "ignore", ticket_id: null, note: "" } : (S.pro.stmtSelections[row.row_id] || defaultStmtSelection(row));
    const action = sel.action || "ignore";
    const ticket_id = sel.ticket_id || (row.ledger_match && (row.ledger_match.ticket_id || row.ledger_match.id)) || null;
    if (row.classification === "ambiguous" && (action === "attach_external_id" || action === "acknowledge_match") && !sel.ticket_id) {
      return banner(`Nejednoznačný riadok #${row.row_number}: vyber konkrétneho kandidáta tiketu alebo nechaj „Ignorovať“.`, "bad");
    }
    if (action === "attach_external_id") {
      const cand = row.classification === "ambiguous"
        ? (row.candidates || []).find((c) => (c.ticket_id || c.id) === sel.ticket_id)
        : row.ledger_match;
      if (cand && cand.submission && cand.submission !== "accepted") {
        return banner(`Riadok #${row.row_number}: externé ID možno pripojiť len k prijatému tiketu (stav ${cand.submission}). Najprv potvrď prijatie štandardným dokladom alebo otvor revíziu.`, "bad");
      }
    }
    counts[action] = (counts[action] || 0) + 1;
    selections.push({ row_id: row.row_id, action, ticket_id: action === "ignore" ? null : ticket_id, note: (sel.note || "").trim() });
  }
  const confirmCur = fMeta.currency || prev.currency || "EUR";
  const ok = await askConfirm("Potvrdiť párovanie výpisu", kvHtml([
    ["Súbor", esc(prev.filename || "")],
    ["Stávkovka", esc(bookLabel(fMeta.bookmaker))],
    ["Mena", esc(confirmCur)],
    ["preview_id", `<span class="mono">${esc(prev.preview_id || "")}</span>`],
    ["Pripojiť externé ID", String(counts.attach_external_id)],
    ["Otvoriť revíziu", String(counts.flag_review)],
    ["Potvrdiť zhodu", String(counts.acknowledge_match)],
    ["Ignorovať / informačné", String(counts.ignore)],
  ]) + `<p class="hint">Zápis upraví len potvrdené referencie a revízie v knihe BetTrackera. Nikdy nevytvorí falošné prijatie tiketu zo zostatku.</p>`);
  if (!ok || !S.key) return;
  S.pro.stmtBusy = true;
  renderStatements();
  try {
    const body = {
      request_id: uuidv4(), confirmed: true, preview_id: prev.preview_id,
      bookmaker: fMeta.bookmaker, account: fMeta.account || null,
      currency: confirmCur,
      filename: fMeta.filename, content_base64: fMeta.content_base64,
      selections,
    };
    const r = await apiPost("/statements/confirm", body, { timeoutMs: 30000 });
    if (!S.key) return;
    if (r.status !== 200 || !r.data) {
      banner("Potvrdenie výpisu zlyhalo: " + ((r.data && (r.data.error || r.data.message)) || ("HTTP " + r.status)), "bad");
      return;
    }
    S.pro.stmtResult = r.data;
    S.pro.stmtPreview = null;
    S.pro.stmtFile = null;
    S.pro.stmtSelections = {};
    await loadOverview();
    banner("Párovanie výpisu bolo potvrdené a zapísané.", "ok");
  } catch (err) {
    banner("Potvrdenie výpisu zlyhalo: " + err.message, "bad");
  } finally {
    S.pro.stmtBusy = false;
    if (S.key && S.view === "statements") renderStatements();
  }
}

/* --- Feature 6: Server-side Audit Filters View --- */
async function renderAuditPro(prefill = {}) {
  const more = !!prefill.more;
  const aq = S.pro.auditQuery || { op: "", ticket: "", account: "", book: "", kind: "", from: "", to: "", q: "", limit: 50, offset: 0 };
  const hasExplicit = (k) => Object.hasOwn(prefill, k) && prefill[k] !== undefined;
  const opId = hasExplicit("op") ? prefill.op : ($("#a-op") ? $("#a-op").value.trim() : aq.op || "");
  const tkId = hasExplicit("ticket") ? prefill.ticket : ($("#a-ticket") ? $("#a-ticket").value.trim() : aq.ticket || "");
  const aAcct = hasExplicit("account") ? prefill.account : ($("#a-account") ? $("#a-account").value : aq.account || "");
  const aBook = hasExplicit("book") ? prefill.book : ($("#a-book") ? $("#a-book").value : aq.book || "");
  const aKind = hasExplicit("kind") ? prefill.kind : ($("#a-kind") ? $("#a-kind").value.trim() : aq.kind || "");
  const aFrom = hasExplicit("from") ? prefill.from : ($("#a-from") ? $("#a-from").value : aq.from || "");
  const aTo = hasExplicit("to") ? prefill.to : ($("#a-to") ? $("#a-to").value : aq.to || "");
  const aText = hasExplicit("q") ? prefill.q : ($("#a-q") ? $("#a-q").value.trim() : aq.q || "");
  const aLimit = Number(hasExplicit("limit") ? prefill.limit : ($("#a-limit") ? $("#a-limit").value : aq.limit || 50)) || 50;
  const aOffset = more ? 0 : Math.max(0, Number(hasExplicit("offset") ? prefill.offset : 0) || 0);
  S.pro.auditQuery = { op: opId, ticket: tkId, account: aAcct, book: aBook, kind: aKind, from: aFrom, to: aTo, q: aText, limit: aLimit, offset: aOffset };

  let items = null, audErr = null, nextCursor = null;
  const q = { limit: aLimit };
  if (opId) q.op = opId;
  if (tkId) q.ticket = tkId;
  if (aAcct) q.account = aAcct;
  if (aBook) q.book = aBook;
  if (aKind) q.kind = aKind;
  if (aFrom) q.from = aFrom;
  if (aTo) q.to = aTo;
  if (aText) q.q = aText;
  if (more && S.auditCursor) q.cursor = S.auditCursor;
  else if (aOffset > 0) q.offset = aOffset;
  if (!more && aOffset === 0) { S.auditCursor = null; S.auditAsOf = null; S.auditItems = null; S.pro.auditTotal = null; }
  if (S.auditAsOf != null) q.as_of_seq = S.auditAsOf;
  try {
    const d = await apiGet("/audit", { query: q });
    const page = d.items || [];
    nextCursor = d.next_cursor || null;
    if (S.auditAsOf == null && d.as_of_seq != null) S.auditAsOf = d.as_of_seq;
    S.auditCursor = nextCursor;
    if (Number.isSafeInteger(d.total)) S.pro.auditTotal = d.total;
    S.auditItems = more ? [...(S.auditItems || []), ...page] : page;
    items = S.auditItems; S.audit = d;
  } catch (e) { audErr = e.message; items = S.auditItems; }
  const total = S.pro.auditTotal;
  const hasPrev = !more && aOffset > 0;
  const hasNextOffset = !more && Number.isSafeInteger(total) && (aOffset + (items ? items.length : 0)) < total;
  const rangeNote = Number.isSafeInteger(total)
    ? ` · zobrazené ${items && items.length ? (aOffset + 1) + "–" + (aOffset + items.length) : "0"} z ${total}`
    : (items ? ` · zobrazené ${items.length}` : "");
  const rows = (items || []).map((ev) => `<tr><td class="mono">${esc(ev.seq)}</td><td><span class="tag">${esc(ev.kind || "")}</span></td>
    <td>${ev.effective_us ? fmtUs(ev.effective_us) : "—"}<div class="dim">zapísané ${ev.recorded_us ? fmtUs(ev.recorded_us) : ""}</div></td>
    <td>${esc(ev.actor || "")}${ev.account ? `<div class="dim">${esc(acctLabel(ev.account))}</div>` : ""}</td>
    <td><details><summary>ukázať</summary><pre class="codebox">${esc(JSON.stringify(ev.data || {}, null, 1))}</pre>
    ${ev.evidence ? `<div class="hint">Doklad: ${evSummary(ev.evidence)}</div>` : ""}</details></td>
    <td>${hasSubmissionConflict(ev.ticket) ? "Účtovný rozpor" : `<button type="button" class="btn sm" data-action="audit-correct" data-seq="${esc(ev.seq)}">Opraviť záznam</button>`}</td></tr>`).join("");
  viewEl().innerHTML = `
  <section class="card"><h2>Audit (nemenný denník)</h2>
    <form class="filters" id="audit-filters">
      <div class="field"><label for="a-op">Operácia</label><input id="a-op" value="${esc(opId)}" maxlength="80"></div>
      <div class="field"><label for="a-ticket">Tiket</label><input id="a-ticket" value="${esc(tkId)}" maxlength="80"></div>
      <div class="field"><label for="a-account">Konto</label><select id="a-account"><option value="">všetky</option>${[...S.accounts.keys()].map((id) => `<option value="${esc(id)}"${id === aAcct ? " selected" : ""}>${esc(acctLabel(id))}</option>`).join("")}</select></div>
      <div class="field"><label for="a-book">Stávkovka</label><select id="a-book"><option value="">všetky</option>${BOOKS.map((kk) => `<option value="${esc(kk)}"${kk === aBook ? " selected" : ""}>${esc(bookLabel(kk))}</option>`).join("")}</select></div>
      <div class="field"><label for="a-kind">Druh udalosti</label><input id="a-kind" value="${esc(aKind)}" maxlength="40" placeholder="napr. accept, credit, adjust"></div>
      <div class="field"><label for="a-from">Od (dátum)</label><input id="a-from" type="date" value="${esc(aFrom)}"></div>
      <div class="field"><label for="a-to">Do (bez, dátum)</label><input id="a-to" type="date" value="${esc(aTo)}"></div>
      <div class="field"><label for="a-q">Hľadať text</label><input id="a-q" value="${esc(aText)}" maxlength="120" placeholder="ID, dôvod, referencia…"></div>
      <div class="field"><label for="a-limit">Na stranu</label><select id="a-limit">${[25, 50, 100, 200].map((n) => `<option value="${n}"${n === aLimit ? " selected" : ""}>${n}</option>`).join("")}</select></div>
      <button type="submit" class="btn primary">Načítať</button>
    </form>
    ${audErr ? `<p class="err">Audit sa nenačítal: ${esc(audErr)}</p>` : ""}
    <p class="hint">Serverové filtrovanie · k seq ${esc(S.auditAsOf ?? "—")}${esc(rangeNote)}.</p>
    ${items ? `<div class="tbl-wrap"><table class="tbl"><tr><th>Seq</th><th>Druh</th><th>Časy</th><th>Aktér / Konto</th><th>Dáta a doklad</th><th></th></tr>${rows || '<tr><td colspan="6">Žiadne udalosti pre zvolené filtre.</td></tr>'}</table></div>` : `<p class="muted">Načítavam udalosti…</p>`}
    <div class="audit-pager">
      ${hasPrev ? `<button type="button" class="btn" data-action="audit-prev">← Predchádzajúca strana</button>` : ""}
      ${hasNextOffset ? `<button type="button" class="btn" data-action="audit-next">Ďalšia strana →</button>` : ""}
      ${nextCursor && !hasNextOffset ? `<button type="button" class="btn" data-action="audit-more">Načítať ďalšie udalosti</button>` : ""}
    </div>
    <div id="audit-correct-slot"></div>
  </section>`;
  $("#audit-filters").addEventListener("submit", (e) => {
    e.preventDefault();
    renderAuditPro({
      op: $("#a-op").value.trim(), ticket: $("#a-ticket").value.trim(),
      account: $("#a-account").value, book: $("#a-book").value,
      kind: $("#a-kind").value.trim(), from: $("#a-from").value,
      to: $("#a-to").value, q: $("#a-q").value.trim(),
      limit: Number($("#a-limit").value) || 50, offset: 0, more: false,
    });
  });
}

/* ---------- navigácia a globálne akcie ---------- */
function goView(v, params = {}) {
  const scrollTarget = v === "readiness" ? "#readiness-center" : (v === "actions" ? "#action-center" : null);
  const mapped = (v === "readiness" || v === "actions") ? "overview" : (v === "ticket" ? "tickets" : v);
  S.view = mapped;
  if (mapped !== "operation" && !params.op) { S.op = null; S.opId = null; S.versions.op = null; S.versions.ticket = null; }
  if (params.op) { S.opId = params.op; }
  renderView(true).then(() => {
    if (scrollTarget) { const el = $(scrollTarget); if (el) el.scrollIntoView({ behavior: btScrollBehavior(), block: "start" }); }
  });
}
document.addEventListener("click", async (e) => {
  const nav = e.target.closest("#mainnav [data-view]");
  if (nav) { e.preventDefault(); goView(nav.dataset.view); return; }
  const openOp = e.target.closest("[data-open-op]");
  if (openOp) {
    e.preventDefault();
    try { await Promise.all([loadOperation(openOp.dataset.openOp), loadOpAttribution(openOp.dataset.openOp)]); S.view = "operation"; renderOperationDetail(); startPolling(); }
    catch (err) { banner("Operáciu sa nepodarilo načítať: " + err.message, "bad"); }
    return;
  }
  const gotoView = e.target.closest("[data-goto-view]");
  if (gotoView) {
    e.preventDefault();
    goView(gotoView.dataset.gotoView);
    return;
  }
  const openTk = e.target.closest("a[data-open-ticket], tr[data-open-ticket]");
  if (openTk) {
    e.preventDefault();
    if (S.view !== "tickets") { S.view = "tickets"; await renderView(); }
    await showTicketDetail(openTk.dataset.openTicket);
    const slot = $("#ticket-detail-slot"); if (slot) slot.scrollIntoView({ behavior: btScrollBehavior(), block: "start" });
    return;
  }
  const btn = e.target.closest("[data-action]");
  if (!btn || btn.disabled) return;
  const act = btn.dataset.action;
  if (act === "refresh-overview" || act === "refresh-operations" || act === "refresh-operation") {
    if (act === "refresh-operation" && S.opId) { await loadOperation(S.opId); renderOperationDetail(); }
    else await renderView(true);
  } else if (act === "intake-dismiss") { S.pendingSelect = null; renderOverview(); }
  else if (act === "intake-evaluate") {
    const p = S.pendingSelect; if (!p || p.invalid || hudStale(p) || !intakeLegsOk(p)) return banner("Podklad nie je platný na vyhodnotenie (2–4 nohy po 12 polí, kurz > 1, platný čas epizódy).", "bad");
    const data = { key: p.key, legs: p.legs };
    if (p.inspector_since != null) data.inspector_since = p.inspector_since;
    const r = await sendCommand("select", data, {
      title: "Vyhodnotiť podklad z Classicu (select)",
      summaryRows: [["Kľúč", esc(p.key)], ["Nohy", String(p.legs.length)], ["Stávkovky", esc([...new Set(p.legs.map((l) => l[0]))].join(", "))]] });
    if (r) {
      const opId = (r.detail && (r.detail.op || r.detail.id)) || r.op || (r.summary && r.summary.op);
      S.pendingSelect = null;
      if (opId) { try { await loadOperation(opId); S.view = "operation"; renderOperationDetail(); startPolling(); return; } catch { /* */ } }
      await renderView(true);
    }
  } else if (act === "hud-open-external") {
    const p = S.pendingSelect; const leg = hudLeg(p);
    if (!leg || hudStale(p)) return banner("Vybraná noha nie je platný aktuálny podklad. Otvorený je len prehľad; nič sa nezapisuje.", "bad");
    const slot = $("#external-slot"); if (slot) { slot.hidden = false; bindExternalForm({ leg }); slot.scrollIntoView({ behavior: btScrollBehavior() }); }
    const first = $("#ext-account"); if (first) first.focus();
  } else if (act === "open-external" || act === "open-external-tickets") {
    const slot = $("#external-slot"); if (slot) { slot.hidden = false; bindExternalForm(); slot.scrollIntoView({ behavior: btScrollBehavior() }); }
  } else if (act === "open-external-op") {
    const slot = $("#external-form-slot");
    if (slot) { bindExternalForm({ opId: btn.dataset.op || "" }); slot.scrollIntoView({ behavior: btScrollBehavior() }); }
  } else if (act === "resume-open") {
    const slot = $("#resume-slot"); if (slot) { slot.hidden = false; slot.scrollIntoView({ behavior: btScrollBehavior() }); }
  } else if (act === "continuation") {
    const r = await sendCommand("continuation", { op: S.opId }, {
      title: "Prepočítať z prijatého tiketu (continuation)",
      summaryRows: [["Operácia", esc(S.opId || "")], ["Poznámka", "Prepočet nevydáva pokyn. Ďalší krok až po novom samostatnom potvrdení."]] });
    if (r) { await loadOperation(S.opId); renderOperationDetail(); }
  } else if (act === "reserve") {
    const sel = document.querySelector("input[name='plan-rev']:checked");
    if (!sel) return banner("Vyber variant.", "bad");
    const consent = sel.dataset.consent;
    if (!consent) return banner("Vybraný variant nemá consent_hash — rezervácia je zablokovaná.", "bad");
    const rev = Number(sel.value);
    const plan = (S.op?.plans || []).find((p) => Number(p.rev) === rev);
    const accts = (plan && plan.rules && plan.rules.accounts) || [];
    const legs = S.op?.snapshot?.legs || [];
    const rows = [["Variant rev", String(rev)], ...legs.map((l, i) => {
      const st = plan ? planStake(plan, i) : null; const a = acctOf(accts[i]);
      return [`Noha ${i + 1} (${esc(legLabel(l, i))})`, `${accts[i] ? esc(acctLabel(accts[i])) : "—"} · ${st != null && a ? fmtMinor(st, a.currency, a.scale) : "—"}`];
    }), ["Poradie", plan.sequence.map(i => esc(legs[i].bookmaker)).join(" → ")],
      ["Najväčšia strata pri nedokončení", eur(plan.scenarios.partial.max_partial_loss_minor)],
      ["Minimum pri dokončení", eur(plan.scenarios.worst_minor)]];
    const r = await sendCommand("reserve", { op: S.opId, rev, consent_hash: consent }, {
      title: "Rezervovať variant (reserve)", summaryRows: rows, accounts: accts });
    if (r) await afterOpCommand(S.opId);
  } else if (act === "close-op") {
    const opId = btn.dataset.op;
    const r = await sendCommand("close", { op: opId }, {
      title: "Uzavrieť operáciu", summaryRows: [["Operácia", esc(opId)], ["Poznámka", "Uzavretie nemení evidované skutočnosti na tiketoch."]] });
    if (r) { S.view = "operations"; await renderView(true); }
  } else if (act === "helper-open") {
    await helperOpen(btn.dataset.ticket);
  } else if (act === "sim-run") { runSimulator(); }
  else if (act === "report-drill") { await reportDrilldown(btn); }
  else if (act === "op-compare-refresh") {
    const draft = captureDraft();
    try { await loadOverview(); await loadOperation(S.opId); renderOperationDetail(true); restoreDraft(draft); banner("Aktuálny stav je obnovený. Skontroluj rozpracovaný vstup voči novému stavu pred odoslaním.", "ok"); }
    catch (e) { banner("Obnovenie zlyhalo: " + e.message, "bad"); }
  } else if (act === "unknown-retry") {
    const u = S.lastUnknown; if (!u || !S.key || S.busy) return;
    const generation = S.generation, viewSeq = S.view === "tickets" ? S.renderSeq : null;
    if (AUTHORITY_ACTIONS.has(u.action)) {
      banner("Tento príkaz je autorizačné gesto (" + u.action + ") — nikdy sa neopakuje automaticky. Stav sa len overí a aktuálny stav sa obnoví; ďalší krok vyžaduje nové potvrdenie.", "bad");
      try { const saved2 = await apiGet("/command", { query: { request_id: u.request_id } }); if (saved2) noteVersions(saved2.versions); } catch {}
      S.lastUnknown = null; hideUnknownRetry();
      await reloadPreservingDraft(); return;
    }
    let getStatus = null, saved = null;
    try { saved = await apiGet("/command", { query: { request_id: u.request_id } }); getStatus = 200; } catch (e) { getStatus = e.status || 0; }
    if (!S.key || S.generation !== generation || u !== S.lastUnknown || S.busy) return;
    if (getStatus === 200 && saved && (saved.request_id === u.request_id || saved.duplicate !== undefined || saved.state)) {
      legacyRecorded(u.action, viewSeq);
      S.lastUnknown = null; hideUnknownRetry(); noteVersions(saved.versions);
      banner("Príkaz je zapísaný (stav príkazu). Obnovujem aktuálny stav.", "ok");
      await reloadPreservingDraft(); return;
    }
    if (getStatus !== 404) { banner("Stav príkazu sa nepodarilo overiť (HTTP " + getStatus + "). Nič sa neodošle. ID zostáva uložené.", "bad"); return; }
    if (S.compareBlocked) { banner("Najprv porovnaj nový stav operácie. Nič sa neodošle.", "bad"); return; }
    if (u.payload && u.untilUs && Number.isSafeInteger(u.untilUs) && Math.floor((u.untilUs - Date.now() * 1000) / 1000) <= 0) { banner("Platnosť dôkazu vypršala. Nič sa neodošle.", "bad"); return; }
    banner("Stav príkazu: nenájdený (404). Odošle sa rovnaké ID a telo (len účtovný fakt), ak ešte neprebehlo…", "");
    S.busy = true;
    try {
      const rr = await apiPost("/command", u.payload);
      if (S.generation !== generation) return;
      if (rr.status === 200 && rr.data) {
        legacyRecorded(u.action, viewSeq);
        S.lastUnknown = null; hideUnknownRetry(); noteVersions(rr.data.versions);
        banner("Zapísané (rovnaké ID). Obnovujem aktuálny stav.", "ok");
        await reloadPreservingDraft();
      }
      else if (rr.status === 409 && rr.data?.error === "stale_version") {
        S.lastUnknown = null; hideUnknownRetry();
        await staleVersion(u.action, u.payload.data.ticket, viewSeq);
      }
      else if (rr.status === 409 || rr.status === 422) {
        const rejection = "Opakované odoslanie bolo odmietnuté (" + (rr.data?.error || rr.status) + "). Skontroluj aktuálny stav.";
        banner(rejection, "bad");
        if (viewSeq !== null && S.lastUnknown === u) S.lastUnknown = null;
        if (viewSeq === (S.view === "tickets" ? S.renderSeq : null)) {
          // Prenes iba zhodné viditeľné polia. Na ďalšiu stranu čaká výlučne stale_version.
          await reloadPreservingDraft(viewSeq === null ? null : { rejection });
        }
      }
      else banner("Stav stále neznámy (" + rr.status + "). ID zostáva uložené; nepokračuj novým ID.", "bad");
    } catch { if (S.generation === generation) banner("Sieť stále nedostupná. ID zostáva uložené; nepokračuj novým ID.", "bad"); }
    if (S.generation === generation) S.busy = false;
  } else if (act === "unknown-dismiss") { hideUnknownRetry(); }
  else if (act === "tickets-more") { await renderTickets(true); }
  else if (act === "tickets-rejected") {
    const bEl = $("#f-basis"), sEl = $("#f-state");
    if (bEl) bEl.value = "rejected";
    if (sEl) sEl.value = "";
    await renderTickets(false);
  }
  else if (act === "tickets-all") {
    const bEl = $("#f-basis"), sEl = $("#f-state");
    if (bEl) bEl.value = "";
    if (sEl) sEl.value = "";
    await renderTickets(false);
  }
  else if (act === "ops-more") { await renderOperations(true); }
  else if (act === "audit-more") { await renderAuditPro({ more: true }); }
  else if (act === "audit-prev") {
    const aq = S.pro.auditQuery || { limit: 50, offset: 0 };
    await renderAuditPro({ ...aq, offset: Math.max(0, (aq.offset || 0) - (aq.limit || 50)), more: false });
  }
  else if (act === "audit-next") {
    const aq = S.pro.auditQuery || { limit: 50, offset: 0 };
    await renderAuditPro({ ...aq, offset: (aq.offset || 0) + (aq.limit || 50), more: false });
  }
  else if (act === "scroll-readiness") {
    if (S.view !== "overview") { S.view = "overview"; await renderView(true); }
    const rd = $("#readiness-center"); if (rd) rd.scrollIntoView({ behavior: btScrollBehavior(), block: "start" });
  }
  else if (act === "stmt-filter") {
    S.pro.stmtFilter = btn.dataset.filter || "all";
    renderStatements();
  }
  else if (act === "stmt-clear") {
    S.pro.stmtPreview = null; S.pro.stmtFile = null; S.pro.stmtSelections = {}; S.pro.stmtFilter = "all";
    renderStatements();
  }
  else if (act === "stmt-confirm") { await onStatementConfirmClick(); }
  else if (act === "open-audit-op") { S.view = "audit"; renderAuditPro({ op: btn.dataset.op }); }
  else if (act === "open-audit-ticket") { S.view = "audit"; renderAuditPro({ ticket: btn.dataset.ticket }); }
  else if (act === "audit-correct") {
    const seq = btn.dataset.seq;
    const slot = $("#audit-correct-slot");
    if (slot) {
      slot.innerHTML = `<section class="card"><h3>Oprava udalosti seq ${esc(seq)}</h3>
        <p class="hint">Zadaj dôvod a úplné opravené dáta podľa druhu (flat tvar; pre credit je decision_seq povinný).</p>
        <form class="fin" id="form-audit-correct">
          <div class="field"><label for="ac-reason">Dôvod opravy</label><input id="ac-reason" type="text" required maxlength="400"></div>
          <div class="field"><label for="ac-kind">Druh opravených dát</label>
            <select id="ac-kind"><option value="accept">prijatie</option><option value="reject">odmietnutie</option><option value="not_submitted">nepodané</option><option value="unknown">neistota</option><option value="submitted">pokus</option><option value="decision">rozhodnutie</option><option value="credit">platba</option><option value="cash">hotovosť</option><option value="adjust">úprava výpisu</option><option value="record_external">externé prijatie</option><option value="legacy_confirm">legacy potvrdenie</option></select></div>
          <div class="field"><label for="ac-reasonfield">Dôvod v opravených dátach (reject / unknown / adjust)</label><input id="ac-reasonfield" type="text" maxlength="400"></div>
          <div class="field"><label for="ac-kindcash">Druh hotovosti (cash)</label><select id="ac-kindcash"><option value="">—</option><option value="opening">otvorenie</option><option value="deposit">vklad</option><option value="withdrawal">výber</option></select></div>
          <div class="field"><label for="ac-review">Review ID (adjust)</label><input id="ac-review" type="text" maxlength="80"></div>
          <div class="field"><label for="ac-extid">Externé ID (accept)</label><input id="ac-extid" type="text" maxlength="120"></div>
          <div class="field"><label for="ac-diff">Rozdiel úpravy (adjust, môže byť záporný)</label><input id="ac-diff" type="text" inputmode="decimal"></div>
          <div class="field"><label for="ac-decseq">Seq rozhodnutia (credit, povinné)</label><input id="ac-decseq" type="number" min="1" step="1"></div>
          <div class="field"><label for="ac-minor">Hlavná suma (v mene účtu tiketu/konta)</label><input id="ac-minor" type="text" inputmode="decimal"></div>
          <div class="field"><label for="ac-gross">Hrubá suma P (credit)</label><input id="ac-gross" type="text" inputmode="decimal"></div>
          <div class="field"><label for="ac-fee">Poplatok F (credit)</label><input id="ac-fee" type="text" inputmode="decimal"></div>
          <div class="field"><label for="ac-odds">Kurz</label><input id="ac-odds" type="text" inputmode="decimal"></div>
          <div class="field"><label for="ac-result">Výsledok (rozhodnutia)</label>
            <select id="ac-result"><option value="">—</option><option value="won">výherný</option><option value="lost">prehrávajúci</option><option value="cancelled">zrušený</option><option value="void">void</option><option value="refunded">vratka</option><option value="cash_out">odkup</option></select></div>
          ${datetimeField("ac-at", "Čas účinnej opravy")}
          ${evidenceFields("ac-ev")}
          <div class="row"><button type="submit" class="btn primary" ${disAttr("correct")}>Zobraziť rozdiel a opraviť</button></div>
        </form></section>`;
      $("#form-audit-correct").addEventListener("submit", async (ev2) => {
        ev2.preventDefault();
        const kind = $("#ac-kind").value;
        const reason = $("#ac-reason").value.trim();
        const evd = readEvidence("ac-ev");
        const at_us = dt("ac-at");
        const rep = {};
        const ev0src = (S.auditItems || []).find((x) => Number(x.seq) === Number(seq))
          || (S.audit?.items || []).find((x) => Number(x.seq) === Number(seq));
        if (!ev0src) return banner("Pôvodná udalosť nie je načítaná — načítaj audit znova.", "bad");
        const acctId = ev0src.account || null;
        const a0 = acctId ? acctOf(acctId) : null;
        const sc0 = a0 ? (a0.scale ?? 2) : 2;
        const minor = parseMinor($("#ac-minor").value || "", sc0);
        const flatAccept = (kind === "accept" || kind === "record_external" || kind === "legacy_confirm");
        if (flatAccept) {
          if (ev0src.op) rep.op = ev0src.op;
          if (ev0src.ticket) rep.ticket = ev0src.ticket;
          const ext = (document.getElementById("ac-extid")?.value || "").trim();
          if (ext) rep.external_id = ext;
          else if (ev0src.data && ev0src.data.external_id) rep.external_id = ev0src.data.external_id;
          if (minor != null) rep.accepted_minor = minor;
          else if (ev0src.data && ev0src.data.accepted_minor != null) rep.accepted_minor = ev0src.data.accepted_minor;
          const o2 = canonOdds($("#ac-odds").value || "") || (ev0src.data && ev0src.data.accepted_odds) || "";
          if (o2) rep.accepted_odds = o2;
          if (at_us) rep.accepted_us = at_us;
          else if (ev0src.data && ev0src.data.accepted_us) rep.accepted_us = ev0src.data.accepted_us;
          if (evd) rep.evidence = evd;
        }
        else if (kind === "decision") {
          if (ev0src.op) rep.op = ev0src.op;
          if (ev0src.ticket) rep.ticket = ev0src.ticket;
          const res = $("#ac-result").value; if (res) rep.result = res;
          if (minor != null) rep.cost_minor = minor;
          if (at_us) rep.decided_us = at_us;
          if (evd) rep.evidence = evd;
        }
        else if (kind === "credit") {
          if (ev0src.op) rep.op = ev0src.op;
          if (ev0src.ticket) rep.ticket = ev0src.ticket;
          if (minor != null) rep.cost_minor = minor;
          const g2 = parseMinor((document.getElementById("ac-gross")?.value || ""), sc0); if (g2 != null) rep.gross_minor = g2;
          const f2 = parseMinor((document.getElementById("ac-fee")?.value || ""), sc0); if (f2 != null) rep.fee_minor = f2;
          if (at_us) rep.credited_us = at_us;
          const dsRaw = (document.getElementById("ac-decseq")?.value || "").trim();
          if (/^\d+$/.test(dsRaw)) rep.decision_seq = Number(dsRaw);
          else if (ev0src.data && Number.isSafeInteger(ev0src.data.decision_seq)) rep.decision_seq = ev0src.data.decision_seq;
          if (evd) rep.evidence = evd;
        }
        else if (kind === "submitted") {
          if (ev0src.op) rep.op = ev0src.op;
          if (ev0src.ticket) rep.ticket = ev0src.ticket;
          if (at_us) rep.submitted_us = at_us; if (minor != null) rep.attempted_minor = minor;
        }
        else if (kind === "cash") {
          if (acctId) rep.account = acctId;
          const kc = $("#ac-kindcash").value; if (kc) rep.kind = kc;
          if (minor != null) rep.amount_minor = minor; if (at_us) rep.effective_us = at_us;
          if (evd) rep.evidence = evd;
        }
        else if (kind === "adjust") {
          if (acctId) rep.account = acctId;
          const diff = parseMinor((document.getElementById("ac-diff")?.value || ""), sc0, { signed: true });
          if (diff != null) rep.difference_minor = diff;
          const rv = $("#ac-review").value.trim(); if (rv) rep.review = rv;
          const rf = $("#ac-reasonfield").value.trim(); if (rf) rep.reason = rf;
          if (evd) rep.evidence = evd;
        }
        else {
          if (ev0src.op) rep.op = ev0src.op;
          if (ev0src.ticket) rep.ticket = ev0src.ticket;
          const rf = $("#ac-reasonfield").value.trim(); if (rf) rep.reason = rf;
          if (at_us) rep.effective_us = at_us; if (minor != null) rep.attempted_minor = minor;
          if (evd) rep.evidence = evd;
        }
        const guardA = guardCorrectReplacement(kind, rep);
        if (guardA) return banner(guardA, "bad");
        const oldHtml = `<pre class="codebox">${esc(JSON.stringify(ev0src.data || {}, null, 1))}</pre>`;
        let expOverride = null;
        try {
          let tv = null, ov = null;
          if (ev0src.ticket) { const d2 = await apiGet("/tickets", { query: { id: ev0src.ticket } }); const tt = (d2.items || [])[0] || d2.ticket; if (tt && Number.isSafeInteger(tt.version)) tv = tt.version; }
          if (ev0src.op) { const d3 = await apiGet("/operations", { query: { id: ev0src.op } }); const oo = (d3.items || [])[0]; if (oo && Number.isSafeInteger(oo.version)) ov = oo.version; }
          expOverride = {};
          if (ov != null) expOverride.op = ov;
          if (tv != null) expOverride.ticket = tv;
          if (!Object.keys(expOverride).length) expOverride = null;
        } catch { }
        const r = await sendCommand("correct", { target_seq: Number(seq), reason, replacement: rep, evidence: evd }, {
          title: `Oprava udalosti seq ${seq} (${kind})`,
          summaryRows: [["Pôvodné", oldHtml], ["Opravené", `<pre class="codebox">${esc(JSON.stringify(rep, null, 1))}</pre>`], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
          accounts: acctId ? [acctId] : [], expectedOverride: expOverride });
        if (r) renderAuditPro({ op: $("#a-op")?.value || "", ticket: $("#a-ticket")?.value || "" });
      });
      slot.scrollIntoView({ behavior: btScrollBehavior() });
    }
  }
});

document.addEventListener("keydown", (e) => {
  const ov = $("#confirm-overlay");
  if (ov && !ov.hidden && !e._btConfirmHandled) {
    if (e.key === "Escape") {
      if (typeof e.preventDefault === "function") e.preventDefault();
      closeConfirm(false);
      return;
    }
    if (e.key === "Tab") {
      btTrapConfirmTab(e);
      return;
    }
  }
  if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches("tr[data-open-op], tr[data-open-ticket]")) {
    e.preventDefault(); e.target.click();
  }
});

/* ---------- prepínač témy (len v pamäti karty, ZERO web storage) ---------- */
function btEffectiveTheme() {
  const root = typeof document !== "undefined" ? document.documentElement : null;
  const explicit = root && root.dataset ? root.dataset.theme : "";
  if (explicit === "dark" || explicit === "light") return explicit;
  const prefersLight = typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-color-scheme: light)").matches;
  return prefersLight ? "light" : "dark";
}
function syncBtThemeBtn() {
  const btn = $("#bt-theme-toggle");
  if (!btn) return;
  const cur = btEffectiveTheme();
  const isLight = cur === "light";
  btn.textContent = isLight ? "☾ Tmavý" : "☀ Svetlý";
  btn.setAttribute("aria-pressed", isLight ? "true" : "false");
  btn.setAttribute("aria-label", isLight ? "Prepnúť na tmavý režim" : "Prepnúť na svetlý režim");
}
const btThemeBtn = $("#bt-theme-toggle");
if (btThemeBtn) {
  btThemeBtn.addEventListener("click", () => {
    const next = btEffectiveTheme() === "light" ? "dark" : "light";
    if (document.documentElement && document.documentElement.dataset) {
      document.documentElement.dataset.theme = next;
    }
    syncBtThemeBtn();
  });
  syncBtThemeBtn();
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    const mq = window.matchMedia("(prefers-color-scheme: light)");
    if (mq && typeof mq.addEventListener === "function") mq.addEventListener("change", syncBtThemeBtn);
  }
}

/* ---------- STOP a záloha v hlavičke ---------- */
$("#backup-meta-badge").addEventListener("click", async () => {
  if (!S.key) return;
  if (S.view !== "overview") { S.view = "overview"; await renderView(true); }
  const rd = $("#readiness-center");
  if (rd) rd.scrollIntoView({ behavior: btScrollBehavior(), block: "start" });
});
$("#stop-btn").addEventListener("click", async () => {
  if (!S.key) return;
  const act = $("#stop-btn").dataset.action || "stop";
  if (act === "stop") {
    const r = await sendCommand("stop", {}, {
      title: "Zastaviť BetTracker (STOP)",
      summaryRows: [["Akcia", "STOP"], ["Účinok", "Zneplatní čakajúque pokyny; držby a riziko ostávajú. Stránka stávkovky ostáva nezávislá."]],
      extraHtml: `<div class="field"><label for="stop-reason">Dôvod zastavenia (povinný)</label><input id="stop-reason" type="text" maxlength="400" autocomplete="off"></div>`,
      extraValid: () => { const v = (document.getElementById("stop-reason")?.value || "").trim(); return !!v && !looksSensitive(v); },
      applyExtra: (d) => { d.reason = (document.getElementById("stop-reason")?.value || "").trim(); return d; } });
    if (r) { banner("BetTracker je zastavený. Skutočnosti (prijatia, výpisy) môžeš stále evidovať.", "bad"); await renderView(true); }
  } else {
    S.view = "overview"; await renderView(true);
    const slot = $("#resume-slot"); if (slot) { slot.hidden = false; slot.scrollIntoView({ behavior: btScrollBehavior() }); }
  }
});

/* ---------- štart ---------- */
if (S.pendingSelect && S.pendingSelect.invalid) {
  const note = $("#intake-note");
  note.hidden = false;
  note.innerHTML = `<p role="alert">Podklad z Classic karty sa nepodaril rozpoznať, nič sa nevyhodnocovalo. Po odomknutí sa otvorí prehľad s vysvetlením.</p>`;
}
if (hudDemo) {
  // No unlock, account lookup or submit handler in the local HUD walkthrough.
  const leg = ["Tipos", "prematch", "", "", "", "home", null, "Modrí - Bieli", "Víťaz", "Modrí"];
  document.body.innerHTML = `<main class="card"><a href="/#/arb">← Arbitráže</a>
    <h1>BetTracker · ukážka ručného záznamu</h1>
    <p>Vymyslený zápas. Formulár je len na čítanie, nič sa neuloží.</p>
    <fieldset disabled>${externalFormHtml({leg})}</fieldset></main>`;
} else {
  $("#key-input").focus();
}
