"use strict";
// Inšpektor kurzov – klient bez buildu. Stav drží server (inšpektor); prehliadač si pamätá len ohraničený
// výrez kanála zmien (FEED_MAX) a práve otvorený zápas. Časy sú unix sekundy servera (S.off = posun hodín).

const FEED_MAX = 1500;            // záznamov kanála v pamäti prehliadača (staršie: „Načítať staršie“)
const FEED_HARD_MAX = 5000;       // strop aj po ručnom načítaní staršej histórie
const TREE_GROUP_LIMIT = 200;     // zápasov na súťaž, kým používateľ nerozbalí viac
const SEARCH_LIMIT = 300;

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const enc = encodeURIComponent;
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
const norm = (s) => String(s ?? "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
// diagnostické odkazy: iba http(s); javascript:, data: a podobné sa nikdy nevykreslia
const httpUrl = (u) => { try { const x = new URL(String(u ?? ""), location.href); return /^https?:$/.test(x.protocol) ? x.href : null; } catch { return null; } };

const ARB_CONF_PREF = "surebet.inspector.arb.min-confidence";
const UI_THEME_PREF = "surebet.ui.theme";
function readThemePref() {
  try {
    const v = localStorage.getItem(UI_THEME_PREF);
    if (v === "dark" || v === "light") return v;
  } catch { /* Inspector funguje aj bez úložiska prehliadača. */ }
  return "";
}
function effectiveTheme(pref = readThemePref()) {
  if (pref === "dark" || pref === "light") return pref;
  try {
    return window.matchMedia?.("(prefers-color-scheme: light)")?.matches ? "light" : "dark";
  } catch {
    return "dark";
  }
}
function syncThemeButton(mode = effectiveTheme()) {
  const btn = $("#theme-toggle");
  if (!btn) return;
  const isLight = mode === "light";
  const nextLabel = isLight ? "Tmavý" : "Svetlý";
  const actionTitle = isLight ? "Prepnúť na tmavý režim" : "Prepnúť na svetlý režim";
  const icon = isLight
    ? '<svg class="theme-toggle-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
    : '<svg class="theme-toggle-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
  btn.innerHTML = `${icon}<span class="theme-toggle-label">${nextLabel}</span>`;
  btn.setAttribute?.("aria-pressed", isLight ? "true" : "false");
  btn.setAttribute?.("aria-label", actionTitle);
  btn.setAttribute?.("title", actionTitle);
}
function applyTheme(pref) {
  if (pref === "dark" || pref === "light") {
    document.documentElement?.setAttribute?.("data-theme", pref);
  } else {
    document.documentElement?.removeAttribute?.("data-theme");
  }
  syncThemeButton(effectiveTheme(pref));
}
function toggleTheme() {
  const next = effectiveTheme() === "light" ? "dark" : "light";
  try { localStorage.setItem(UI_THEME_PREF, next); } catch { /* iba preferencia */ }
  applyTheme(next);
  return next;
}
function initTheme() {
  applyTheme(readThemePref());
  const btn = $("#theme-toggle");
  if (btn && typeof btn.addEventListener === "function") {
    btn.addEventListener("click", () => toggleTheme());
  }
  try {
    const mq = window.matchMedia?.("(prefers-color-scheme: light)");
    mq?.addEventListener?.("change", () => {
      if (!readThemePref()) syncThemeButton(effectiveTheme(""));
    });
  } catch { /* voliteľné */ }
}
function arbConfidencePreference() {
  try {
    const v = localStorage.getItem(ARB_CONF_PREF);
    if (v !== null && /^(?:100|\d{1,2})$/.test(v)) return v;
  } catch { /* Inspector funguje aj bez úložiska prehliadača. */ }
  return "0";
}
function rememberArbConfidence(v) {
  try { localStorage.setItem(ARB_CONF_PREF, v); } catch { /* iba preferencia */ }
}

// Compact pending incorrect-match tokens: {key, report_id|null, episode_since,
// attempt_id, reason, label, since}. NO native_events/opp snapshot — server
// journal is the evidence once a row exists. Token (incl. the operator's
// reason) is persisted BEFORE the first fetch (incl. reload / lost response
// before any journal row exists): episode_since binds every retry to the
// exact episode the operator saw, so a key-only retry can never ban a successor.
// report_id fills in from the first response that carries it; retries send
// report_id when known, else (key, episode_since) — server replays that exact
// journal row or rejects with no effects. Multiple tokens per key (different
// episodes/attempts) coexist; no slicing. The same report_id reached via
// different attempts is ONE report — such tokens merge and are removed together.
// Removed only on HTTP 200 complete, on 404 where the server proved no row
// for that exact report/episode, or on terminal 400 episode_mismatch (server
// refused before effects; a successor episode was never touched — see
// handlers). 409 refused-before-effects keeps only its own token.
// If localStorage is unavailable (blocked/quota), tokens live only in page
// memory; the banner says so honestly and never claims durable storage.
const IM_PENDING_KEY = "surebet.inspector.arb.incorrect-match-pending";
// Storage state machine (distinguishes failed READ from failed WRITE):
// - imDiskKnown=true: last read parsed from storage; imMemTokens mirrors it
//   (identical to disk while imDiskDirty=false).
// - A failed read NEVER erases stored tokens: load falls back to memory and
//   the next save retries the write; once a write succeeds the disk is
//   authoritative again. A failed write marks dirty — memory stays the
//   source of truth and the banner says volatile, never durable.
// - A successful read after dirty memory MERGES: disk tokens not deleted in
//   memory rejoin (identity = key+episode+attempt/report), so a temporary
//   read failure can neither resurrect deleted tokens (memory removals are
//   applied to the disk set) nor silently erase previously stored ones
//   (tokens only known to disk are kept — the operator can dismiss them).
let imMemTokens = [];        // in-page copy — source of truth while dirty/unreadable
let imDiskKnown = false;     // true after one successful read or write
let imDiskDirty = false;     // memory diverges from disk (failed write / unreadable)
const imStorageVolatile = () => imDiskDirty;
function imTokenStoredText() {
  return imDiskDirty
    ? "token zostáva len v pamäti stránky (po obnovení stránky sa stratí)"
    : "token zostáva uložený";
}
function imEpisodeOf(o) {
  const v = o?.active_since ?? o?.first_seen;
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : null;
}
function imOppFor(key) {
  return (S.arb?.opportunities || []).find(x => x.key === key)
      || (S.arb?.lanes?.B?.opportunities || []).find(x => x.key === key) || null;
}
function imSanitizeToken(x) {
  return x && typeof x.key === "string" && x.key ? {
    key: x.key,
    report_id: typeof x.report_id === "string" && x.report_id ? x.report_id : null,
    episode_since: Number.isFinite(+x.episode_since) && +x.episode_since > 0 ? +x.episode_since : null,
    attempt_id: typeof x.attempt_id === "string" && x.attempt_id ? x.attempt_id : null,
    reason: typeof x.reason === "string" ? x.reason : "",
    label: typeof x.label === "string" ? x.label.slice(0, 120) : "",
    since: +x.since || 0 } : null;
}
function imDedupeTokens(list) {
  const out = [];
  for (let i = list.length - 1; i >= 0; i--) {
    if (!out.some(t => imSameToken(t, list[i]))) out.push(list[i]);
  }
  return out.reverse();
}
function imPendingLoad() {
  let raw;
  try { raw = localStorage.getItem(IM_PENDING_KEY); }
  catch {
    // Failed READ: never erase disk state or memory — serve memory, mark
    // dirty so messaging stays honest and the next save retries the write.
    imDiskDirty = true;
    return imMemTokens.slice();
  }
  let disk = [];
  try {
    const v = JSON.parse(raw || "[]");
    if (!Array.isArray(v)) throw new Error("pending tokens not an array");
    disk = v.map(imSanitizeToken).filter(Boolean);
  } catch {
    // Corrupt stored value: keep memory (never silently erase it), dirty.
    imDiskDirty = true;
    return imMemTokens.slice();
  }
  disk = imDedupeTokens(disk);
  if (imDiskDirty) {
    // Read recovered after dirty memory: merge. Disk-only tokens rejoin,
    // memory deletions win (a deleted disk token must not resurrect).
    const merged = imMemTokens.slice();
    for (const t of disk) {
      if (!merged.some(m => imSameToken(m, t))) merged.push(t);
    }
    imMemTokens = imDedupeTokens(merged);
  } else {
    imMemTokens = disk;
  }
  imDiskKnown = true;
  // A successful READ only proves the disk is readable — it does NOT prove
  // the failed write landed. Clear dirty only when memory === disk;
  // otherwise stay dirty (volatile wording) until a save succeeds.
  imDiskDirty = JSON.stringify(imMemTokens) !== JSON.stringify(disk);
  return imMemTokens.slice();
}
function imPendingSave(list) {
  imMemTokens = list.slice();
  try {
    localStorage.setItem(IM_PENDING_KEY, JSON.stringify(list));
    imDiskKnown = true; imDiskDirty = false;
  } catch {
    // Failed WRITE (vs failed read): memory stays source of truth, dirty.
    imDiskDirty = true;
  }
}
function imTokenId(tok) { return tok.attempt_id || tok.report_id || (tok.key + "|" + (tok.episode_since || "")); }
function imSameToken(x, y) {
  // Distinct non-null report_ids are different reports — never merge them
  // via the episode fallback below.
  if (x.report_id && y.report_id && x.report_id !== y.report_id) return false;
  if (x.report_id && y.report_id) return true;
  // Same key + same episode identifies the token when at most one side
  // carries a report_id — even if both sides carry different attempt_ids
  // (a retry after reload mints a fresh attempt for the same episode).
  if (x.key === y.key && !!x.episode_since && x.episode_since === y.episode_since) return true;
  if (x.attempt_id && y.attempt_id) return x.attempt_id === y.attempt_id;
  return false;
}
function imPendingUpsert(tok) {
  const list = imPendingLoad().filter(x => !imSameToken(x, tok));
  list.push(tok); imPendingSave(list); return list;
}
function imPendingRemove(tokOrId, key) {
  let list;
  if (tokOrId && typeof tokOrId === "object") list = imPendingLoad().filter(x => !imSameToken(x, tokOrId));
  else if (typeof tokOrId === "string" && tokOrId) list = imPendingLoad().filter(x => x.attempt_id !== tokOrId && x.report_id !== tokOrId);
  else list = imPendingLoad().filter(x => x.key !== key);
  imPendingSave(list); return list;
}
const imPending = () => imPendingLoad();

const S = {
  off: 0, books: [], endpoints: [], configured: [], booksLoaded: false,
  route: { view: "", bk: null, src: null, fid: null },
  tree: null, treeVer: null, treeBk: null,
  nav: { q: "", mode: "all", removed: true, open: new Set(), limits: {}, init: false },
  feed: [], feedBk: null, feedEpoch: null, lastQ: 0, feedCap: FEED_MAX, unseen: 0, paused: false, oldestDone: false, floor: 1, behind: false,
  feeds: {},                          // uložený kanál a filtre ostatných stávkoviek (prepnutie karty ich nemaže)
  ff: { sport: "", mode: "all", group: "", onlyEv: false },
  es: null,
  ev: null, evKey: null, evMissing: false, prices: new Map(), evOld: [], evOldDone: false,
  mk: { q: "", f: "all", closed: new Set() }, lower: "hist", raw: null,
  right: "detail", diag: null,
  arb: null, arbReq: 0, arbMsg: "", arbNotice: "",
  af: { mode: "all", min: "", conf: arbConfidencePreference(), sort: "profit", onlyRealizable: false },
  hist: { groups: [], q: "", state: "terminated", endKind: "all", sport: "", bookmaker: "", min: "", live: "all", limit: 20,
    hasMore: false, truncated: false, loading: false, loadingMore: false, req: 0, epoch: 0,
    err: null, moreErr: null, loaded: false, nextCursor: null, tailCursor: null, headCursor: null, revCursor: null, total: null, lastDeltaAt: 0, deltaReq: 0, deltaInFlight: false },
  srv: null, ingest: false, odds: { bk: null, q: "", list: null, total: 0, res: null, resMissing: false },
  quality: { win: 60, sort: { key: "bookmaker", dir: 1 }, data: null, model: null,
    hist: null, histErr: null, histFor: null, histAt: 0, histLoading: false, histInflight: false,
    histLegacy: false, err: null, inflight: false },
  analytics: { tab: "scorecard", loading: false, shadowSource: "auto", data: {}, errors: {}, req: 0 },
  policyPresets: null,
  policyDraft: { blockedPairs: [], overrides: {}, presetId: null, initialized: false },
  telegramV2: {
    loaded: false, loading: false, saving: false, unavailable: false, configured: null,
    config: null, defaults: null, telemetry: null, statusText: "", statusCls: "",
  },
  pane: "nav",
  kbdSelectedKey: null,
};
const now = () => Date.now() / 1000 + S.off;

// ------------------------------------------------------------------ formátovanie

const SPORTS = { soccer: "Futbal", icehockey: "Hokej", tennis: "Tenis", basketball: "Basketbal", handball: "Hádzaná",
  volleyball: "Volejbal", esports: "E-šport", tabletennis: "Stolný tenis", baseball: "Baseball", americanfootball: "Am. futbal",
  mma: "MMA", boxing: "Box", darts: "Šípky", snooker: "Snooker", rugby: "Rugby", cricket: "Kriket", futsal: "Futsal" };
const sportName = (sp, raw) => (sp && SPORTS[sp]) || sp || (raw ? `${raw} (nemapovaný)` : "Neznámy šport");
const STATUS = { open: "aktívny", suspended: "pozastavený", closed: "uzavretý" };
const FAMILIES = { winner: "Víťaz / 1X2", double_chance: "Dvojitá šanca", draw_no_bet: "Stávka bez remízy",
  totals: "Počty (viac/menej)", handicap: "Handicap", btts: "Oba tímy skórujú" };
const WHY = {
  unclassified: "Bez overeného významu (Semantics) – trh sa len zbiera, do arbitráže nejde",
  engine_unsupported: "Význam je opísaný, ale scanner takýto trh neporovnáva",
  duplicate_key: "Viac trhov zápasu má ten istý kľúč scannera – vyradené pre nejednoznačnosť",
  market_suspended: "Trh pozastavil zdroj",
  market_closed: "Trh uzavrel zdroj",
  stale: "Kurz je starší ako max_age (odvodené z času potvrdenia, nie hlásenie zdroja)",
  clock_ahead: "Čas potvrdenia je v budúcnosti – hodiny zberača nesedia",
  no_offered_selection: "Žiadny výber nemá ponúkaný kurz s rolou",
};
const FIXTURE_WHY = { started: "zápas už začal (PREMATCH kurzy sa po začiatku nepoužijú)", sport_unmapped: "šport nie je namapovaný na šport scannera",
  no_participants: "chýbajú účastníci", no_start: "chýba čas začiatku", fixture_suspended: "zápas pozastavený zdrojom",
  fixture_closed: "zápas uzavretý zdrojom" };
const BOOK_STATE = { ok: "všetky zdroje použiteľné", partial: "časť zdrojov nepoužiteľná", degraded: "žiadny zdroj nie je použiteľný",
  unreachable: "export zberača je nedostupný", waiting: "zapnutá, čaká sa na prvé dáta zo zberača" };

// [popis, trieda farby, skupina filtra]
const K = {
  price_up: ["Kurz ↑", "up", "price"], price_down: ["Kurz ↓", "down", "price"],
  price_offered: ["Kurz ponúknutý", "new", "price"], price_withdrawn: ["Kurz stiahnutý", "gone", "price"],
  market_new: ["Nový trh", "new", "market"], market_removed: ["Trh odstránený", "gone", "market"],
  market_suspended: ["Trh pozastavený", "lock", "market"], market_closed: ["Trh uzavretý", "gone", "market"],
  market_reopened: ["Trh obnovený", "src", "market"], market_status: ["Stav trhu", "info", "market"],
  market_redefined: ["Zmena významu", "lock", "market"],
  sel_new: ["Nový výber", "new", "market"], sel_removed: ["Výber odstránený", "gone", "market"],
  sel_status: ["Stav výberu", "lock", "market"], sel_redefined: ["Výber zmenený", "info", "market"],
  event_new: ["Nový zápas", "new", "event"], event_removed: ["Zápas odstránený", "gone", "event"],
  event_status: ["Stav zápasu", "info", "event"], event_live: ["Prechod do LIVE", "bad", "event"],
  event_score: ["Skóre", "info", "event"], event_start: ["Zmena začiatku", "info", "event"],
  src_snapshot: ["Snímka zdroja", "src", "src"], src_resync: ["Resynchronizácia", "src", "src"],
  src_gap: ["Medzera v dávkach", "bad", "src"], src_error: ["Chyba čítania", "bad", "src"],
  src_unreachable: ["Export nedostupný", "bad", "src"], src_reachable: ["Export dostupný", "src", "src"],
  src_usable: ["Zdroj použiteľný", "src", "src"], src_unusable: ["Zdroj nepoužiteľný", "bad", "src"],
  src_forgotten: ["Prúd zabudnutý", "gone", "src"],
  client: ["Klient", "bad", "src"],
};

function ago(sec) {
  if (globalThis.SurebetFreshness && typeof globalThis.SurebetFreshness.formatAge === "function") {
    return globalThis.SurebetFreshness.formatAge(sec);
  }
  if (!isFinite(sec) || sec < 0) return "–";
  const total = Math.max(0, Math.floor(sec + 0.5));
  if (total < 60) return `${total} s`;
  if (total < 3600) {
    const m = Math.floor(total / 60), s = total % 60;
    return s > 0 ? `${m} m ${s} s` : `${m} m`;
  }
  if (total < 86400) {
    const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60);
    return m > 0 ? `${h} h ${m} m` : `${h} h`;
  }
  const d = Math.floor(total / 86400), h = Math.floor((total % 86400) / 3600);
  return h > 0 ? `${d} d ${h} h` : `${d} d`;
}
const agoEl = (ts, prefix = "pred ") => (ts ? `${prefix}<span data-ago="${ts}">${ago(now() - ts)}</span>` : "–");
const pad = (n) => String(n).padStart(2, "0");
function fmtT(ts, ms = false) {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${ms ? "." + Math.floor((ts % 1) * 10) : ""}`;
}
function fmtDate(ts) {
  if (!ts) return "–";
  const d = new Date(ts * 1000), t = new Date();
  const day = d.toDateString() === t.toDateString() ? "dnes" : `${d.getDate()}.${d.getMonth() + 1}.`;
  return `${day} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
const fmtFull = (ts) => (ts ? new Date(ts * 1000).toLocaleString("sk-SK") : "–");
function price(p) {
  if (p === null || p === undefined || p === "") return "—";
  if (typeof p !== "number") return esc(p);
  return Math.abs(p * 100 - Math.round(p * 100)) > 1e-6 ? p.toFixed(3) : p.toFixed(2);
}
const fmtVal = (v) => (typeof v === "number" ? price(v) : STATUS[v] || (v === null || v === undefined ? "—" : String(v)));
function semText(s) {
  if (!s) return "—";
  const bits = [`${FAMILIES[s.family] || s.family} (${s.way}-cestný)`, s.period, s.scope];
  if (s.unit) bits.push(s.unit);
  if (s.line !== null && s.line !== undefined) bits.push(`čiara ${s.line}`);
  if (s.side) bits.push(`tím ${s.side}`);
  return bits.join(" · ");
}

const I = {
  search: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
  ext: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>',
  lock: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>',
  car: '<svg class="car" width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5l9 7-9 7z"/></svg>',
  up: '<svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 4l9 14H3z"/></svg>',
  down: '<svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 20 3 6h18z"/></svg>',
  bolt: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
  pause: '<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>',
  play: '<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4l13 8-13 8z"/></svg>',
  warn: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3 2 21h20z"/><path d="M12 10v5M12 18v.5"/></svg>',
};

// ------------------------------------------------------------------ API

async function api(path, signal) {
  const r = await fetch(path, { cache: "no-store", signal });
  if (!r.ok) {
    const err = new Error(`${r.status} ${path}`);
    err.status = r.status;
    throw err;
  }
  return r.json();
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  return { status: r.status, data: await r.json() };
}

// ------------------------------------------------------------------ smerovanie

function parseHash() {
  const p = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  if (p[0] === "analytics") return { view: "analytics", bk: p[1] || null, src: null, fid: null };
  if (p[0] === "bandwidth") return { view: "quality", bk: null, src: null, fid: null };
  if (p[0] === "arb" || p[0] === "bettracker" || p[0] === "servers" || p[0] === "books" || p[0] === "ops" || p[0] === "quality" || p[0] === "review" || p[0] === "proxy") return { view: p[0], bk: null, src: null, fid: null };
  if (p[0] === "odds") return { view: "odds", bk: p[1] || null, src: null, fid: p.slice(2).join("/") || null };
  if (p[0] === "b" && p[1]) return { view: "b", bk: p[1], src: p[2] || null, fid: p.slice(3).join("/") || null };
  return { view: "", bk: null, src: null, fid: null };
}
const go = (bk, src, fid) => { location.hash = `#/b/${enc(bk)}` + (src && fid ? `/${enc(src)}/${fid.split("/").map(enc).join("/")}` : ""); };

function onRoute() {
  const r = parseHash();
  if (!r.view) {
    if (!S.booksLoaded) return;
    if (S.books.length || S.ingest) return location.replace("#/arb");
    S.route = r;
    closeStream();
    renderTabs();
    return renderEmpty();
  }
  const prev = S.route;
  S.route = r;
  renderTabs();
  if (r.view === "bettracker" || r.view === "servers" || r.view === "books" || r.view === "odds" || r.view === "ops" || r.view === "quality" || r.view === "analytics" || r.view === "review" || r.view === "proxy") {
    closeStream();
    if (r.view === "bettracker") renderBetTrackerView();
    else if (r.view === "servers") { if (prev.view !== "servers" || !$("#srvlist")) renderServersShell(); loadServers(); }
    else if (r.view === "books") renderBooksView();
    else if (r.view === "ops") renderOpsView();
    else if (r.view === "quality") renderQualityView();
    else if (r.view === "analytics") renderAnalyticsPage(r.bk);
    else if (r.view === "review") {
      $("#app").innerHTML = `<div class="ws">${adminSubnavHtml("review")}<div id="review-host" class="ws-host"></div></div>`;
      const host = $("#review-host");
      if (host && typeof window.mountReviewView === "function") window.mountReviewView(host);
      else if (typeof window.renderReviewView === "function") window.renderReviewView();
    } else if (r.view === "proxy") {
      $("#app").innerHTML = `<div class="ws">${adminSubnavHtml("proxy")}<div id="proxy-host" class="ws-host"></div></div>`;
      const host = $("#proxy-host");
      if (typeof window.renderProxyView === "function") window.renderProxyView(host || undefined);
    } else {
      if (!r.bk && S.books.length) return location.replace(`#/odds/${enc(S.books[0].bookmaker)}`);
      if (prev.view !== "odds" || prev.bk !== r.bk || !$("#oddslist")) renderOddsShell();
      if (prev.fid !== r.fid) { S.odds.res = null; S.odds.resMissing = false; }
      loadOdds();
    }
    return;
  }
  if (r.view === "arb") {
    closeStream();
    renderArbShell();
    loadArb(true);
    if (!S.hist.loaded && !S.hist.loading) loadHist(true);
    return;
  }
  if (prev.view !== "b" || prev.bk !== r.bk || !$(".ws") || !$("#tree")) {
    buildWorkspace(r.bk);
  }
  if (prev.fid !== r.fid || prev.src !== r.src || prev.bk !== r.bk) {
    S.ev = null; S.raw = null; S.evMissing = false; S.mk.closed = new Set(); S.evOld = []; S.evOldDone = false;
    if (S.right !== "detail") { S.right = "detail"; renderWsBar(); }
    renderRightShell();
    if (r.fid) {
      loadEvent();
      if (window.innerWidth <= 1180) setPane("detail");
    }
    markSelected();
  }
}

// ------------------------------------------------------------------ stávkovky (záložky)

async function loadBooks() {
  try {
    const d = await api("/api/books");
    S.off = d.now - Date.now() / 1000;
    S.books = d.books; S.endpoints = d.endpoints; S.configured = d.configured; S.ingest = !!d.ingest;
    const first = !S.booksLoaded;
    S.booksLoaded = true;
    renderTabs();
    if (S.route.view !== "b") setConn("live", "inšpektor dostupný");   // kanál zmien má len pracovná plocha
    if (first || !S.route.view) onRoute();
    else if (S.route.view === "b") renderWsBar();
    else if (S.route.view === "arb" && !S.arb) renderArbBody();
    else if (S.route.view === "books") renderBooksView();
    else if (S.route.view === "odds") syncOddsBookSelect();
    if (S.route.view === "" && !S.books.length) renderEmpty();
  } catch (e) {
    setConn("bad", "inšpektor nedostupný");
  }
}

function bookState(b) { return b ? b.state : "waiting"; }

const SOURCES_VIEWS = new Set(["books", "odds", "quality", "servers", "b"]);
const ADMIN_VIEWS = new Set(["ops", "proxy", "review"]);

function isBetTrackerEnabled() {
  try { return document.querySelector('meta[name="surebet-bettracker"]')?.content === "enabled"; }
  catch { return false; }
}

function sourcesSubnavBooksHtml() {
  if (!S.books.length) return "";
  return S.books.map((b) => {
    const on = S.route.view === "b" && S.route.bk === b.bookmaker;
    const tip = `${b.bookmaker} – ${BOOK_STATE[b.state] || b.state}${b.enabled ? "" : " (objavená v exporte, nie je v BOOKMAKERS)"}`;
    return `<a class="sub-bk${on ? " on" : ""}" href="#/b/${enc(b.bookmaker)}" data-bk="${esc(b.bookmaker)}" title="${esc(tip)}">
      <i class="dot ${esc(b.state)}"></i><span>${esc(b.name)}</span><span class="cnt">${b.fixtures}</span></a>`;
  }).join("");
}

function syncSourcesSubnavBooks() {
  if (!SOURCES_VIEWS.has(S.route.view)) return;
  const el = $("#ws-subnav-books");
  if (!el) return;
  const html = sourcesSubnavBooksHtml();
  if (el.innerHTML !== html) el.innerHTML = html;
  const sep = $("#ws-subnav-sep");
  if (sep) sep.className = html ? "ws-subnav-sep" : "ws-subnav-sep hidden";
}

function sourcesSubnavHtml(active) {
  const oddsBk = S.odds.bk || S.route.bk || (S.books[0] || {}).bookmaker || "";
  const links = [
    ["books", "#/books", "Stávkovky"],
    ["odds", oddsBk ? `#/odds/${enc(oddsBk)}` : "#/odds", "Kurzy"],
    ["quality", "#/quality", "Kvalita zberu"],
    ["servers", "#/servers", "Servery"],
  ].map(([k, href, label]) =>
    `<a class="sub-link${active === k ? " on" : ""}" href="${href}" data-view="${k}"${active === k ? ' aria-current="page"' : ""}>${label}</a>`
  ).join("");
  const booksHtml = sourcesSubnavBooksHtml();
  return `<nav class="ws-subnav" aria-label="Podsekcie Zdroje">
    <div class="ws-subnav-links">${links}</div>
    <span class="ws-subnav-sep${booksHtml ? "" : " hidden"}" id="ws-subnav-sep" aria-hidden="true"></span>
    <div class="ws-subnav-books" id="ws-subnav-books">${booksHtml}</div>
  </nav>`;
}

function adminSubnavHtml(active) {
  const links = [
    ["ops", "#/ops", "Prevádzka"],
    ["proxy", "#/proxy", "Proxy"],
    ["review", "#/review", "Identita &amp; Review"],
  ].map(([k, href, label]) =>
    `<a class="sub-link${active === k ? " on" : ""}" href="${href}" data-view="${k}"${active === k ? ' aria-current="page"' : ""}>${label}</a>`
  ).join("");
  return `<nav class="ws-subnav" aria-label="Podsekcie Správa"><div class="ws-subnav-links">${links}</div></nav>`;
}

function renderTabs() {
  const el = $("#tabs");
  if (!el) return;
  const v = S.route.view;
  const onArb = v === "arb";
  const onBt = v === "bettracker";
  const onAn = v === "analytics";
  const onSrc = SOURCES_VIEWS.has(v);
  const onAdm = ADMIN_VIEWS.has(v);
  const html = [
    `<button type="button" class="tab arb${onArb ? " on" : ""}" role="tab" aria-selected="${onArb}" data-arb="1" data-view="arb">${I.bolt}<span>Arbitráž</span></button>`,
    `<button type="button" class="tab${onBt ? " on" : ""}" role="tab" aria-selected="${onBt}" data-view="bettracker"><span>BetTracker</span></button>`,
    `<button type="button" class="tab${onAn ? " on" : ""}" role="tab" aria-selected="${onAn}" data-view="analytics"><span>Analytika</span></button>`,
    `<button type="button" class="tab${onSrc ? " on" : ""}" role="tab" aria-selected="${onSrc}" data-view="books"><span>Zdroje</span>${S.books.length ? `<span class="cnt">${S.books.length}</span>` : ""}</button>`,
    `<button type="button" class="tab${onAdm ? " on" : ""}" role="tab" aria-selected="${onAdm}" data-view="ops"><span>Správa</span></button>`,
  ].join("");
  if (el.innerHTML !== html) el.innerHTML = html;
  syncSourcesSubnavBooks();
}
$("#tabs").addEventListener("click", (e) => {
  const t = e.target.closest(".tab");
  if (!t || t.matches?.("a[href]")) return;
  if (t.dataset?.arb || t.dataset?.view === "arb") location.hash = "#/arb";
  else if (t.dataset?.view === "odds") location.hash = `#/odds/${enc(S.odds.bk || (S.books[0] || {}).bookmaker || "")}`;
  else if (t.dataset?.view) location.hash = `#/${t.dataset.view}`;
  else if (t.dataset?.bk) go(t.dataset.bk);
});

function renderBetTrackerView() {
  const btEnabled = isBetTrackerEnabled();
  $("#app").innerHTML = `<div class="arb"><div class="arb-in">
    <div class="card">
      <div class="bt-launch-hero">
        <div>
          <h2>BetTracker Pro — ručná evidencia a kontrola bankrollu</h2>
          <p class="note">Samostatné chránené pracovisko pre evidenciu tiketov, zostatkov, výpisov a dennej expozície. Inšpektor kurzov nikdy nenačítava ani nezobrazuje súkromné účty, zostatky ani realizované P/L.</p>
          <div class="bt-launch-pills">
            <span class="tag ok">Režim MANUAL · ručná evidencia</span>
            <span class="tag">Automatické podávanie: vypnuté</span>
            ${btEnabled
              ? '<span class="tag ok">BetTracker dostupný na tomto pôvode</span>'
              : '<span class="tag warn">Vyžaduje operátorský pôvod (--bettracker-db)</span>'}
          </div>
        </div>
        <div class="bt-launch-actions">
          <a class="btn primary" href="/operator/bettracker/">Otvoriť BetTracker Pro</a>
          <a class="btn" href="#/arb">Späť na Arbitráž</a>
        </div>
      </div>
    </div>
    <div class="bt-launch-grid">
      <div class="card">
        <h3>Izolácia súkromných zostatkov</h3>
        <p class="note">Aby sa citlivé finančné dáta nikdy nedostali do verejnej plochy Inšpektora ani do webového úložiska prehliadača:</p>
        <ul class="bt-check-list">
          <li>Všetky zostatky, účty, tikety a výkazy sú prístupné výhradne na <code>/operator/bettracker/</code> po odomknutí kľúčom operátora.</li>
          <li>BetTracker nepoužíva <code>localStorage</code> ani <code>sessionStorage</code>; po uzamknutí alebo opustení karty sa DOM okamžite vyčistí.</li>
          <li>Prenos ponuky z karty Arbitráž (<code>Skontrolovať vklady</code>) posiela iba verejnú ponuku ako nedôveryhodný návrh — nič sa automaticky nepodáva ani nezapisuje.</li>
        </ul>
      </div>
      <div class="card">
        <h3>Kontrolný zoznam dennej zálohy</h3>
        <p class="note">Pred otvorením novej expozície skontroluj stav zálohovania priamo v hlavičke a v Centre pripravenosti BetTrackera:</p>
        <ul class="bt-check-list">
          <li>Over zelený štítok <code>Záloha: overená</code> a poradové číslo <code>seq</code> v hornej lište BetTrackera.</li>
          <li>Skontroluj, či na serveri beží časovač <code>surebet-server-bettracker-backup.timer</code> bez chýb.</li>
          <li>Ak je záloha neoverená alebo chýba, spusti <code>surebet-bettracker-backup backup</code> a potvrď integritu príkazom <code>surebet-bettracker-backup verify-latest</code>.</li>
          <li>Nikdy nekopíruj živú SQLite databázu ručne bez uzatvorenia <code>-wal</code> / <code>-shm</code> — používaj výhradne overený backup skript.</li>
        </ul>
      </div>
    </div>
  </div></div>`;
}

function renderEmpty() {
  const eps = S.endpoints.map((e) => `<tr><td class="mono">${esc(e.url)}</td><td>${esc(e.origin)}</td><td>${e.reachable === true ? '<span class="up">dostupný</span>' : e.reachable === false ? `<span class="down">nedostupný</span> <span class="muted">${esc(e.error || "")}</span>` : "čaká sa"}</td></tr>`).join("");
  $("#app").innerHTML = `<div class="empty">
    <h2>Žiadna stávkovka nie je aktívna</h2>
    <p>Inšpektor zobrazuje len stávkovky zapnuté v <span class="mono">BOOKMAKERS</span> a zdroje, ktoré hlási pripojený export
    <span class="mono">/odds/v1</span>. Sám nič nezbiera ani nesťahuje zo stávkoviek.</p>
    <p class="muted">BOOKMAKERS: <span class="mono">${esc(S.configured.join(", ") || "(prázdne)")}</span></p>
    ${eps ? `<table><tr><th>Export</th><th>Pôvod</th><th>Stav</th></tr>${eps}</table>` : "<p>Nie je nastavený žiadny export.</p>"}
    <pre>BOOKMAKERS=fortuna INGEST_SERVE=1 python -m surebet.main      # scanner + export na :8770
python -m surebet.inspector --export http://127.0.0.1:8771    # ďalší zberač
python -m surebet.inspector.devsource                          # lokálne testovacie dáta</pre>
    <p class="muted">Návod: docs/odds-inspector.md</p></div>`;
}

// ------------------------------------------------------------------ prehľady: servery, stávkovky, zjednotené kurzy

const SRV_STATE = { online: ["online", "ok"], degraded: ["čiastočne", "partial"], stale: ["mlčí", "partial"], offline: ["offline", "unreachable"],
  error: ["chyba", "degraded"], waiting: ["čaká na pripojenie", "waiting"] };
const FAM_ORIGIN = { registry: "registry/arbitrage.BOOK_FAMILY", cli: "--family", producers_file: "dashboard_producers.json" };
const OFFERING = { unknown: "neznáma (zdroj nehlási pokrytie)", incomplete: "zdroj hlási neúplné objavovanie",
  unverified: "zdroj hlási úplnosť, chýbajú deklarované počty", matches_declared: "zhoda s rozsahom, ktorý zdroj sám deklaroval" };
const RES_WHY = { no_available_stream: "žiadny prúd nie je dostupný", identity_conflict: "prúdy sa nezhodujú v identite zápasu",
  live_elsewhere: "zápas je LIVE v inom (nedostupnom) prúde – PREMATCH kurzy sa nepoužijú", semantics_conflict: "rovnaké ID trhu, iný význam",
  selection_conflict: "rovnaké ID výberu, iná rola", withdrawn_in_newer: "iný prúd trh stiahol neskôr, než bola táto kópia potvrdená" };
const bytes = (n) => (n > 1048576 ? `${(n / 1048576).toFixed(1)} MiB` : n > 1024 ? `${(n / 1024).toFixed(0)} KiB` : `${n || 0} B`);

function familyText(b) {
  const f = b.family_info;
  if (!f) return b.family !== b.bookmaker ? ` · rodina ${esc(b.family)}` : "";
  if (f.problem === "conflict") return " · rodina: konflikt (mimo arbitráže)";
  if (f.problem === "unknown") return " · rodina neoverená (mimo arbitráže)";
  return f.family !== b.bookmaker ? ` · rodina ${esc(f.family)}` : "";
}

function renderServersShell() {
  $("#app").innerHTML = `<div class="ws">${sourcesSubnavHtml("servers")}<div class="arb"><div class="arb-in"><div id="srvhead"></div><div id="srvlist" class="stack"><div class="feed-foot">Načítavam…</div></div></div></div></div>`;
}
async function loadServers() {
  if (S.route.view !== "servers") return;
  try {
    const d = await api("/api/servers");
    if (d.now) S.off = d.now - Date.now() / 1000;
    S.srv = d;
    renderServers();
  } catch (e) {
    const el = $("#srvlist"); if (el) el.innerHTML = `<div class="banner bad">Servery sa nepodarilo načítať: ${esc(e.message)}</div>`;
  }
}
function renderServers() {
  const d = S.srv, el = $("#srvlist");
  if (!d || !el) return;
  if (d.ingest === false) {
    $("#srvhead").innerHTML = "";
    el.innerHTML = `<div class="card note">Príjem dávok zo serverov je vypnutý (<span class="mono">--no-ingest</span>). Zobrazujú sa len exporty z <span class="mono">--export</span>.</div>`;
    return;
  }
  $("#srvhead").innerHTML = `<div class="card"><h3>Servery so zberačmi</h3><p class="note" style="margin:0">Pripojenie servera (posledná obálka, bye, beh) je oddelené od platnosti kurzov:
    kurzy prúdu platia len kým platí jeho vlastná epocha/seq a TTL. Konfigurácia: <span class="mono">${esc(d.producers_file)}</span></p>
    ${d.producers_error ? `<div class="banner bad" style="margin-top:8px">${I.warn}<div>Súbor producentov je neplatný, používa sa posledná platná verzia: ${esc(d.producers_error)}</div></div>` : ""}</div>`;
  if (!d.servers.length) {
    el.innerHTML = `<div class="card note">Žiadny producent nie je registrovaný. <pre class="codebox">python -m surebet.inspector producers add server-a --bookmakers fortuna</pre></div>`;
    return;
  }
  el.innerHTML = d.servers.map((r) => {
    const [label, dot] = SRV_STATE[r.state] || [r.state, "waiting"];
    const streams = (r.streams || []).map((s) => `<tr><td><b>${esc(s.bookmaker)}</b></td><td class="mono">${esc(s.source)}</td>
      <td>${s.available ? '<span class="tag ok">dostupný</span>' : '<span class="tag bad">nedostupný</span>'}${s.current_run ? "" : ' <span class="tag stale">starší beh</span>'}
        <div class="dim">${esc(s.why.join(" · "))}</div></td>
      <td class="num mono">${s.fixtures}${s.live ? ` <span class="dim">(${s.live} LIVE)</span>` : ""}</td>
      <td class="mono">${esc((s.epoch || "–").slice(0, 10))} · ${s.seq ?? "–"}</td>
      <td class="mono">${esc(s.last_status || "–")}${s.last_detail ? `<div class="dim">${esc(s.last_detail)}</div>` : ""}</td>
      <td class="mono">${s.last_batch ? agoEl(s.last_batch, "") : "–"}</td>
      <td><a href="#/b/${enc(s.bookmaker)}">inšpektor</a> · <a href="#/odds/${enc(s.bookmaker)}">kurzy</a></td></tr>`).join("");
    return `<div class="card srv"><div class="srv-h"><i class="dot ${dot}"></i><b>${esc(r.server)}</b>${r.instance ? ` <span class="mono dim">/ ${esc(r.instance)}</span>` : ""}
        <span class="tag">${esc(label)}</span>${r.bye ? '<span class="tag stale">ukončil sa (bye)</span>' : ""}<span class="spacer"></span>
        <span class="note">priorita ${esc(r.priority ?? 0)} · povolené: <span class="mono">${esc((r.allowed || []).join(", ") || "–")}</span></span></div>
      <div class="kv">
        <div><span>Posledná obálka</span><b>${r.last_seen ? agoEl(r.last_seen, "") : "–"}</b></div>
        <div><span>Beh (run)</span><b>${esc(r.run || "–")}</b></div>
        <div><span>Agent</span><b>${esc(r.agent || "–")}</b></div>
        <div><span>Adresa</span><b>${esc(r.addr || "–")}</b></div>
        <div><span>Obálky / dávky</span><b>${r.envelopes ?? 0} / ${r.batches ?? 0}</b></div>
        <div><span>Prijaté</span><b>${bytes(r.bytes)}</b></div>
        <div><span>Konflikty inštancie</span><b>${r.conflicts ?? 0}</b></div>
        <div><span>Deklarované rodiny</span><b>${esc(Object.entries(r.families || {}).map(([k, v]) => `${k}=${v}`).join(", ") || "–")}</b></div>
      </div>
      ${r.reasons && r.reasons.length ? `<div class="why">${esc(r.reasons.join(" · "))}</div>` : ""}
      ${r.problems && r.problems.length ? `<div class="banner warn" style="margin-top:8px">${I.warn}<div>${r.problems.map(esc).join("<br>")}</div></div>` : ""}
      ${streams ? `<div class="an-scroll" style="margin-top:8px"><table class="tbl"><tr><th>Stávkovka</th><th>Zdroj</th><th>Dostupnosť</th><th class="num">Zápasy</th><th>Epocha · seq</th><th>Posledná dávka</th><th>Vek</th><th></th></tr>${streams}</table></div>` : ""}
    </div>`;
  }).join("");
}

async function loadOps() {
  if (S.route.view !== "ops") return;
  const id = ++OPS.requestId, started = Date.now() / 1000;
  try {
    const d = await api("/api/ops");
    if (S.route.view !== "ops" || id < OPS.applied) return;
    OPS.applied = id;
    const h = d.host?.host;
    if (opsNum(d.now) > 0) OPS.offset = Math.max(OPS.offset, d.now - started);
    const sample = opsGuardSample(h?.memory?.guard, h?.at, 45);
    if (!sample || h.at < OPS.latestHost || (d.now != null && (!Number.isFinite(d.now) || h.at > d.now))) {
      opsRevoke(opsNow());
    } else {
      OPS.latestHost = h.at;
      if (!opsReady(sample) && h.at > OPS.deniedAt) opsRevoke(h.at);
    }
    S.opsData = d;
    wireOpsControls();
    renderOpsBody(d);
    loadCollection();
  } catch (e) {
    if (S.route.view !== "ops" || id < OPS.applied) return;
    OPS.applied = id;
    opsRevoke(opsNow());
    const el = $("#opsbody"); if (el) el.innerHTML = `<div class="banner bad">Prevádzku sa nepodarilo načítať: ${esc(e.message)}</div>`;
  }
}
function renderOpsView() {
  if (S.route.view !== "ops") return;
  if (!$("#opsbody")) $("#app").innerHTML = `<div class="ws">${adminSubnavHtml("ops")}<div class="arb"><div class="arb-in"><div id="opsbody" class="stack"><div class="feed-foot">Načítavam...</div></div></div></div></div>`;
  loadOps();
}
const TELEGRAM_GATE_SK = {
  alerts_disabled: "Upozornenia vypnuté",
  quiet_hours: "Tiché hodiny",
  two_leg_only: "Len 2 nohy",
  pair_blocked: "Blokovaný pár",
  daily_limit: "Denný limit",
  window_too_short: "Krátke okno (TTL)",
};

function renderOpsTelegramCard(tg) {
  if (!tg || typeof tg !== "object") {
    return `<div class="card" id="ops-telegram-card"><div class="ops-tg-head"><h3>Telegram v2 (notifikácie &amp; súhrny)</h3><a class="btn btn-sm" href="#/arb">Nastaviť v Arbitráži</a></div><p class="note" style="margin:0">Telegram nekonfigurovaný</p></div>`;
  }
  const safeNum = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);
  const rej = tg.gate_rejections && typeof tg.gate_rejections === "object" ? Object.entries(tg.gate_rejections) : [];
  const rejChips = rej.length
    ? rej.map(([k, v]) => {
        const val = typeof v === "object" && v !== null ? tgSafeText(v) : (v ?? 0);
        return `<span class="tag ${Number(v) > 0 ? "warn" : "stale"}">${esc(TELEGRAM_GATE_SK[k] || k)}: <b class="mono">${esc(val)}</b></span>`;
      }).join("")
    : '<span class="note">Žiadne odmietnutia bránami.</span>';
  const lastDigest = tg.last_digest_at != null && Number.isFinite(Number(tg.last_digest_at))
    ? esc(fmtFull(Number(tg.last_digest_at)))
    : "–";
  return `<div class="card" id="ops-telegram-card">
    <div class="ops-tg-head"><h3>Telegram v2 (notifikácie &amp; súhrny)</h3><a class="btn btn-sm" href="#/arb">Nastaviť v Arbitráži</a></div>
    <div class="bw-tiles ops-tg-tiles">
      <div class="bw-tile"><span>Pokusy</span><b>${esc(safeNum(tg.attempted))}</b></div>
      <div class="bw-tile"><span>Úspešné</span><b class="up">${esc(safeNum(tg.successes))}</b></div>
      <div class="bw-tile"><span>HTTP chyby</span><b class="${safeNum(tg.http_errors) > 0 ? "down" : ""}">${esc(safeNum(tg.http_errors))}</b></div>
      <div class="bw-tile"><span>Chyby</span><b class="${safeNum(tg.errors) > 0 ? "down" : ""}">${esc(safeNum(tg.errors))}</b></div>
      <div class="bw-tile"><span>Cooldown</span><b class="mono">${esc(safeNum(tg.cooldown))}</b></div>
      <div class="bw-tile"><span>Posledný súhrn</span><b class="mono ops-tg-ts">${lastDigest}</b></div>
    </div>
    <div class="ops-tg-gates"><span class="note">Odmietnutia bránami:</span>${rejChips}</div>
  </div>`;
}

function queueDebt(w) {
  if (w.overlap_overdue != null) {
    const priority = `prekryvy po lehote ${w.overlap_overdue}`;
    return w.fx_overdue != null
      ? `${priority} · sólo ${w.solo_expired} · po štarte ${w.started_expired} · spolu expirované ${w.fx_overdue} · turnaje po lehote ${w.overdue}`
      : `${priority} z ${w.overlap} · sólo splatné ${w.solo_due} · podľa horizontu ${w.overdue} z ${w.pending}`;
  }
  return w.pending != null || w.overdue != null ? `${w.pending ?? "–"} čaká · ${w.overdue ?? "–"} po lehote`
    : `${w.demand ?? "–"} dopyt · ${w.requests ?? "–"} požiadaviek`;
}

function renderOpsBody(d) {
  const el = $("#opsbody");
  if (!d || !el) return;
  const host = d.host || {};
  const h = host.host || {};
  const collectionGuard = opsCollectionGuard();
  const hostGuard = opsGuardSample(h.memory?.guard, h.at, 45);
  const memoryGuard = collectionGuard || (hostGuard?.guard.approved === true && h.at <= OPS.deniedAt ? null : hostGuard);
  if (!opsConfirmValid(collectionGuard)) OPS.confirmKey = null;
  // Expire the displayed guard even if the next request never completes.
  OPS.guardUntil = memoryGuard?.until;
  const units = Object.entries(h.units || {}).map(([n, u]) => `<div><span>${esc(n)}</span><b>${esc(u.active || "")} ${esc(u.sub || "")} · ${esc(u.cpu_pct ?? "–")} % · ${esc(u.memory_mb ?? "–")} MB · ${esc(u.cpu_seconds ?? "")} s</b></div>`).join("");
  // h = telo surebet-host-status/1; samotný host je h.host. null = stav sa nedá zistiť (nie 0 MB!)
  const disks = ((h.host && h.host.disks) || []).map((x) => x.free_mb == null
    ? `<div><span>${esc(x.path)}</span><b class="down">neznáme${x.error ? ` (${esc(x.error)})` : ""}</b></div>`
    : `<div><span>${esc(x.path)}</span><b>voľných ${esc(x.free_mb)} / ${esc(x.total_mb)} MB (${esc(x.used_pct)} %)</b></div>`).join("");
  const collectors = (d.collectors || []).map((c) => {
    const rej = Object.entries(c.rejected || {}).map(([k, v]) => `${esc(k)}: ${esc(v)}`).join(", ");
    const cs = c.collector_state || {};
    const csLine = Object.entries(cs).slice(0, 6).map(([k, v]) => `${esc(k)}=${esc(v)}`).join(", ");
    let authLine = "";
    if (c.site === "synottip" && Array.isArray(cs.auth401?.times)) {
      const a = cs.auth401, last = a.last, t = now();
      const count = a.times.filter(v => Number.isFinite(v) && v > t - 300).length;
      const phase401 = a.storage_error ? "STOP: neuložený stav" : a.stopped ? "STOP po 10× 401" : c.state !== "enabled" ? c.state
        : a.paused_until > t ? "pauza Retry-After" : cs.blocked_for > 0 ? "dočasná pauza"
        : c.source?.usable ? "zbiera" : "bez potvrdeného zberu";
      authLine = `<div>${esc(phase401)} · HTTP 401 za 5 min: ${count}; do prahu ${Math.max(0, 10-count)}</div>`;
      if (last) authLine += `<div class="dim">auth_required · ${esc(last.operation)} · ${esc(last.endpoint)} · kategória ${esc(last.category ?? "–")} · Skip/Top ${esc(last.skip ?? "–")}/${esc(last.top ?? "–")} · ${Number.isFinite(last.at) ? esc(fmtT(last.at)) : "–"}</div>`;
    }
    const phase = c.lifecycle?.phase;
    const stop = phase === "incomplete" ? `<div class="down">STOP neúplný: ${esc(c.lifecycle.detail || "zdroje neboli uvoľnené")}</div>`
      : c.state === "disabled" ? `<div class="dim">${phase === "stopped" ? "Vlastník potvrdil STOP" : "STOP bez potvrdenia vlastníka"}</div>` : "";
    return `<tr><td class="mono">${esc(c.name || "")}</td><td>${esc(c.site || c.automat || "")}${c.parent ? `<div class="dim">kanál ${esc(c.parent)}</div>` : ""}</td>
      <td><b>${esc(c.state || (c.reachable ? "dostupný" : c.reachable === false ? "nedostupný" : "–"))}</b>${c.reason ? `<div class="dim">${esc(c.reason)}</div>` : ""}${stop}${c.error ? `<div class="down">${esc(c.error)}</div>` : ""}</td>
      <td class="mono">${c.last_accept_at ? agoEl(c.last_accept_at, "") : (c.last_upload_at ? agoEl(c.last_upload_at, "") : "–")}</td>
      <td class="num mono">${esc(c.accepted ?? c.uploads ?? "–")}<div class="dim">${esc(c.items ?? "")}</div></td>
      <td class="mono">${rej || csLine || "–"}${authLine}</td></tr>`;
  }).join("");
  const srcRows = Object.values(d.modes || {}).filter((m) => m.source).map((m) => `<tr><td><b>${esc(m.bookmaker)}</b></td>
    <td class="mono">${esc(m.source)}</td>
    <td>${m.ingesting ? '<span class="tag ok">ingesting</span>' : '<span class="tag bad">neingestuje</span>'}${m.available ? '<span class="tag ok">dostupný</span>' : '<span class="tag bad">nedostupný</span>'}${(m.reasons || []).length ? `<div class="dim">${esc(m.reasons.join(" · "))}</div>` : ""}</td>
    <td class="num mono">${esc(m.fixtures ?? 0)}<div class="dim">${esc(m.prematch ?? 0)} PRE · ${esc(m.live ?? 0)} LIVE · pre arbitráž ${esc(m.eligible ?? 0)}</div></td>
    <td class="num mono">${esc(m.markets ?? 0)}<div class="dim">výberov ${esc(m.selections ?? 0)}</div></td>
    <td class="mono">${m.last_batch ? agoEl(m.last_batch, "") : "–"}<div class="dim">${m.market_confirmed_at ? agoEl(m.market_confirmed_at, "") : "–"}</div></td>
    <td class="num mono">${m.odds_freshness ? [m.odds_freshness.age_lt_30, m.odds_freshness.age_lt_120, m.odds_freshness.age_lt_600, m.odds_freshness.age_gte_600].map(esc).join(" / ") : "–"}
    <div class="dim">${m.odds_freshness ? `${esc(m.odds_freshness.expired)} exp. · ${esc(m.odds_freshness.unknown)} bez času` : ""}</div></td></tr>`).join("");
  const conf = (d.conflicts || []).map((c) => `<div><b>${esc(c.kind)}</b> · ${esc(c.bookmaker)} · <span class="mono">${esc(c.conflict || c.mode || "")}</span> <span class="dim">${esc(c.duplicate_export || c.owner_export || (c.sources || []).join(", "))}</span></div>`).join("");
  const counts = (d.ingestion && d.ingestion.per_source && Object.values(d.ingestion.per_source).map((p) => `<tr><td><b>${esc(p.bookmaker)}</b></td><td class="mono">${esc(p.source)}</td><td class="mono">${esc((p.sports || []).join(", "))}</td><td class="num mono">${esc(p.fixtures)} z. · ${esc(p.markets)} trhov · ${esc(p.selections)} výberov</td><td class="mono">odmietnuté: ${esc(p.rejected_batches)}/${esc(p.rejected_fixtures)}/${esc(p.rejected_markets)}</td><td class="mono">${p.last_batch ? agoEl(p.last_batch, "") : "–"}</td></tr>`).join("")) || "";
  const apps = (d.ops || []).map((o) => `<div><span>${esc(o.name)}</span><b>${o.reachable ? '<span class="up">dostupný</span>' : o.reachable === false ? `<span class="down">nedostupný</span> ${esc(o.error || "")}` : "–"}</b></div>`).join("");
  const states = Object.entries(d.bookmaker_states || {}).map(([key, b]) =>
    `<div><span>${esc(key)} · ${esc(b.bookmaker)}</span><b>${esc(({disabled: "vypnutý", blocked: "blokovaný", stopped: "zastavený", unavailable: "nedostupný", healthy: "zdravý"})[b.state] || b.state)}${b.access_state ? ` · ${esc(b.access_state)}` : ""}</b></div>`).join("");
  const pct = (v) => (typeof v === "number" ? `${Math.round(v * 100)} %` : "–");
  const nf = (v, d = 2) => (typeof v === "number" ? String(Math.round(v * 10 ** d) / 10 ** d) : "–");
  const rateRows = ((d.rates && d.rates.entries) || []).map((r) => {
    const lat = r.latency_ms || {}, alloc = r.allocation || {}, wl = r.workload || {};
    const recent = (r.adjustments || []).slice(-4).map((a) => esc(a.reason || "?")).join(", ");
    const last = r.last_adjustment ? `${fmtT(r.last_adjustment.at)} ${esc(r.last_adjustment.reason || "")}` : "–";
    return `<tr><td><b>${esc(r.bookmaker || "–")}</b><div class="dim">${esc(r.producer || "–")} · ${esc(r.transport)}${r.auxiliary ? ` · kanál ${esc(r.parent || "")}` : ""}${r.path ? ` · ${esc(r.path)}` : ""}</div></td>
      <td>${r.mode === "passive" ? '<span class="tag">pasívne</span>' : '<span class="tag ok">adaptívne</span>'}</td>
      <td class="num mono">${nf(r.current_rps)} / ${nf(r.initial_rps)} / ${nf(r.adaptive_ceiling_rps)} / ${nf(r.hard_max_rps)}<div class="dim">teraz / štart / adaptívny strop / tvrdý strop · merané ${nf(r.observed_rps)}/s</div></td>
      <td class="num mono">${pct(r.utilization)}<div class="dim">${pct(r.success_rate)} ok · ${pct(r.error_rate)} chyby</div></td>
      <td class="num mono">${nf(lat.p50, 0)} / ${nf(lat.p95, 0)} ms</td>
      <td class="num mono">${esc(alloc.discovery ?? "–")} / ${esc(alloc.refresh ?? "–")}<div class="dim">${esc(queueDebt(wl))}</div></td>
      <td class="mono">${r.backoff_until ? `⛔ do ${fmtT(r.backoff_until)}` : "—"}<div class="dim">${last}${recent ? ` · ${recent}` : ""}</div></td>
      <td class="mono">${r.stale ? '<span class="tag stale">stale</span>' : '<span class="dim">čerstvé</span>'}<div class="dim">${r.observed_at ? agoEl(r.observed_at, "") : "bez času"}</div></td></tr>`;
  }).join("");
  const fr = (d.rates && d.rates.freshness) || {};
  const freshLine = fr.total == null ? "" : `<p class="note">Hlásenia tempa: ${esc(fr.total)} · ${esc(fr.fresh ?? 0)} fresh · ${esc(fr.stale ?? 0)} stale · ${esc(fr.unknown ?? 0)} bez času (stale po ${esc(fr.stale_after ?? "–")} s). Vek: ${(fr.buckets || []).map((b) => `${esc(b.lt != null ? `<${b.lt}` : `≥${b.gte}`)} s: ${esc(b.n)}`).join(" · ")}${d.rates && d.rates.truncated ? " · zoznam je skrátený" : ""}</p>`;
  el.innerHTML = `${states ? `<div class="card"><h3>Stav stávkoviek</h3>${states}</div>` : ""}<div class="card"><h3 style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">Prevádzka (statusové endpointy --ops)<span class="spacer"></span><a class="btn" href="#/quality">Kvalita zberu</a></h3>${apps || '<p class="note">Žiadny --ops endpoint nakonfigurovaný.</p>'}
    ${d.ops && d.ops.length ? `<div class="an-scroll" style="margin-top:8px"><table class="tbl"><tr><th>Endpoint</th><th>Stránka/automat</th><th>Stav</th><th>Posledný upload/accept</th><th class="num">Prijaté</th><th>Odmietnuté / stav</th></tr>${collectors || '<tr><td colspan="6" class="dim">brána nehlási žiadne stránky/automaty</td></tr>'}</table></div>` : ""}</div>
    <div class="card"><h3>Zdroje (príjem kurzov)</h3><div class="an-scroll"><table class="tbl"><tr><th>Stávkovka</th><th>Zdroj</th><th>Ingesting?</th><th class="num">Zápasy</th><th class="num">Trhy</th><th>Príjem dávky<br><span class="dim">kurz potvrdený</span></th><th class="num">Vek otvorených trhov<br>&lt;30 / 30–119 / 120–599 / ≥600 s</th></tr>${srcRows || '<tr><td colspan="7" class="dim">žiadny zdroj</td></tr>'}</table></div>
    ${counts ? `<div class="an-scroll" style="margin-top:8px"><table class="tbl"><tr><th>Stávkovka</th><th>Zdroj</th><th>Športy</th><th class="num">Zápasy · trhy · výbery</th><th>Odmietnuté dávky/zápasy/trhy</th><th>Posledná dávka</th></tr>${counts}</table></div>` : ""}</div>
    <div class="card"><h3>Tempo zberu (adaptívne / pasívne)</h3><p class="note">Údaje pochádzajú z hlásení zberačov; pasívny režim nemá učenie tempa, preto sú adaptívne polia N/A. Stale = hlásenie staršie než ${esc((d.rates && d.rates.freshness && d.rates.freshness.stale_after) ?? "–")} s.</p>
    ${freshLine}
    <div class="an-scroll"><table class="tbl"><tr><th>Stávkovka / producent</th><th>Režim</th><th class="num">Tempo /s</th><th class="num">Vyťaženie</th><th class="num">Latencia</th><th class="num">Objav/obnova · front</th><th>Backoff · dôvody</th><th>Stav hlásenia</th></tr>${rateRows || '<tr><td colspan="8" class="dim">zberače nehlásia tempo</td></tr>'}</table></div></div>
    <div class="card"><h3>Konflikty producentov</h3>${conf || '<p class="note">Žiadny duplicate_producer ani multiple_producers.</p>'}</div>
    ${renderOpsTelegramCard(d.telegram)}
    <div class="card"><h3>Host (--host-status)</h3>${host.error ? `<div class="banner bad">${esc(host.error)}</div>` : h.host ? `<div class="kv"><div><span>Hostname</span><b>${esc(h.host.hostname || "")}</b></div><div><span>CPU</span><b>${esc(h.host.cpu_count ?? "–")} · load ${esc((h.host.load || []).join(", "))}</b></div><div><span>RAM</span><b>voľných ${esc(h.host.mem_available_mb ?? "–")} / ${esc(h.host.mem_total_mb ?? "–")} MB</b></div>${disks}</div>${units}` : '<p class="note">--host-status nenakonfigurovaný.</p>'}${(h.alerts || []).length ? `<div class="banner warn">${esc(h.alerts.join(" · "))}</div>` : ""}</div>
    ${collHtml(d, collectionGuard)}
    ${memCardHtml(h.memory, memoryGuard)}`;
  wireOpsControls();
}

/* Ovládanie zberu (/api/collection) + podrobné merania pamäte hosta.
   Panel beží len na loopbacku (dosah cez autentifikovaný SSH tunel); broker
   overuje peer proces Inspectora cez SO_PEERCRED, heslo sa ne zadáva.
   POST nesie presné kľúče {action,confirm:true} (+source len start/stop/review,
   +incident/evidence len review) a hlavičku X-Surebet-Operator: 1.
   Úspech = HTTP 200 {ok,message}; stav sa po akcii vždy znovu načíta, nikdy optimisticky. */
const OPS_SOURCES = ["fortuna", "tipos", "nike", "synottip", "stake", "tipsport", "monacobet"];
const OPS_BOOK = { fortuna: "FortunaSK", tipos: "Tipos", nike: "NikeSK", synottip: "Synottip", stake: "Stake", tipsport: "TipsportSK", monacobet: "MonacoBetSK" };
const OPS = {
  data: null, err: null, errStatus: null, fetchedAt: 0, inflight: false, pending: null,
  confirmKey: null, reviewFor: null, evidence: {}, incident: {}, msg: "", ok: true,
  requestId: 0, applied: 0, collectionId: 0, postId: 0, revoked: -1, deniedAt: 0, latestHost: 0, offset: -Infinity };
const opsNum = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
function opsTime(v) {
  if (v == null || v === "") return "–";
  if (typeof v === "number" && Number.isFinite(v)) return fmtFull(v);
  const t = Date.parse(String(v));
  return Number.isNaN(t) ? esc(v) : fmtFull(t / 1000);
}
const opsAgo = (v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? agoEl(v, "") : esc(opsTime(v)));
function opsActionLabel(act, src) {
  return { start_all: "Spustenie všetkých zdrojov", stop_all: "Zastavenie všetkých zdrojov",
    start: `Spustenie zdroja ${src || ""}`, recover: `Obnova zdroja ${src || ""}`,
    stop: `Zastavenie zdroja ${src || ""}`, review: `Review zdroja ${src || ""}` }[act] || act;
}
const OPS_KIND = { upstream: "upstream odmietnutie hlásené zberačom", upstream_pause: "dočasná pauza zberača",
  local_marker: "zastaraný miestny záznam automatu", config: "zákaz v centrálnej konfigurácii", unknown: "neznámy stav ochrany" };
const OPS_VERIFY = { verified: '<span class="tag ok">obnova overená</span>',
  pending: '<span class="tag warn">obnova: čaká na inicializáciu a novú dávku</span>',
  failed: '<span class="tag bad">obnova zlyhala – nové odmietnutie</span>' };
function opsAllowed(act) {
  if (!OPS.data) return false;
  if (Array.isArray(OPS.data.allowed_actions)) return OPS.data.allowed_actions.includes(act);
  return true; // server zatiaľ allowed_actions neposiela – akcie odvodíme z kontraktu/stavu
}
const OPS_FRESH_SEC = 20;
const opsNow = () => Math.max(now(), Date.now() / 1000 + OPS.offset);
const opsReady = sample => sample?.guard?.state === "active" && sample.guard.approved === true;
function opsRevoke(at) {
  // Keep the rejection after its display expires. Only a later broker GET
  // can grant actions; a newer host sample can update the memory card alone.
  OPS.deniedAt = Math.max(OPS.deniedAt, at);
  OPS.revoked = OPS.requestId;
  if (!opsConfirmValid(null)) OPS.confirmKey = null;
}
function opsGuardSample(guard, at, maxAge) {
  const t = opsNow();
  if (!guard || !(opsNum(at) > 0 && at <= t && t - at <= maxAge)) return null;
  return { guard, at, until: at + maxAge };
}
function opsCollectionGuard() {
  if (OPS.err || (OPS.collectionId <= OPS.revoked && OPS.data?.guard?.approved === true)) return null;
  return opsGuardSample(OPS.data?.guard, OPS.fetchedAt, OPS_FRESH_SEC);
}
function opsCanStart(action, src, sample) {
  if (!opsReady(sample) || !opsAllowed(action)) return false;
  const sources = OPS.data.sources;
  if (action === "start_all") return Object.values(sources).some(s => s?.enabled && !s.restriction);
  const row = sources[src];
  if (action === "recover") return !!row?.restriction?.incident && row.recovery?.allowed === true;
  return row?.enabled === true && !row.restriction && row.running === false;
}
function opsConfirmValid(sample) {
  const c = OPS.confirmKey;
  if (!c || !["start", "start_all", "recover"].includes(c.action)) return true;
  return opsCanStart(c.action, c.source, sample) &&
    (c.action !== "recover" || c.incident === OPS.data.sources[c.source].restriction.incident);
}
function opsGuardHtml(sample) {
  const g = sample?.guard;
  const labels = { active: "Beží", inactive: "Vypnutá", failed: "Chyba", activating: "Štartuje" };
  const state = typeof g?.state === "string" && Object.hasOwn(labels, g.state) ? labels[g.state] : "Neznámy";
  const approved = g?.approved === true ? "áno" : g?.approved === false ? "nie" : "neznáme";
  const stop = opsNum(g?.last_stop_at);
  return `<b>Guard:</b> ${state} · schválený: ${approved} · posledný STOP: ${stop > 0 && stop <= sample.at ? esc(fmtFull(stop)) : "neznámy"}`;
}
function opsStaleText() {
  if (!OPS.data) return "";
  const age = Math.max(0, Math.ceil(opsNow() - OPS.fetchedAt));
  return age > OPS_FRESH_SEC ? ` <span class="warn">Údaje môžu byť zastarané (posledný úspešný dotaz pred ${age} s).</span>` : "";
}
function opsConfirmHtml() {
  const c = OPS.confirmKey;
  if (!c) return "";
  const texts = {
    start_all: "Naozaj spustiť všetky zdroje zberu?", stop_all: "Naozaj zastaviť všetky zdroje zberu?",
    start: `Naozaj spustiť zdroj ${c.source}?`, stop: `Naozaj zastaviť zdroj ${c.source}?`,
    review: `Odoslať review pre ${c.source}? Zaznamená sa len dokumentovaný dôkaz + incident do auditu — marker sa neodstráni a site sa nereštartuje.`,
    recover: `Spustiť obnovu ${c.source}? Server použije surebetctl resume (nová generácia brány / archivácia ACCESS-STOP) a zdroj spustí. Ak upstream znovu odmietne, vznikne nový incident.`,
  };
  const dis = OPS.pending ? " disabled" : "";
  return `<div class="banner warn" style="margin-top:8px" role="alertdialog"><div><b>${esc(opsActionLabel(c.action, c.source))}:</b> ${esc(texts[c.action] || "Potvrdiť akciu?")}</div><div class="ops-glob"><button class="btn danger" type="button" data-opsconfirm${dis}>Potvrdiť</button><button class="btn" type="button" data-opscancel${dis}>Zrušiť</button></div></div>`;
}
function collHtml(d, sample = opsCollectionGuard()) {
  const stale = opsStaleText();
  const retry = `<p class="note">Obnovenie po STOP guardu: cez SSH \`surebetctl collection on\` (po diagnostike príčiny). <button class="btn" type="button" data-opsretry>Obnoviť stav</button></p>`;
  let body = "";
  if (OPS.errStatus === 404) {
    body = `<div class="banner warn">Endpoint <span class="mono">/api/collection</span> nie je na tomto serveri dostupný (HTTP 404) – ovládanie zberu nie je zapnuté, žiadne akcie sa neponúkajú.${stale}</div>`;
  } else if (OPS.errStatus === 403) {
    body = `<div class="banner bad">Prístup zamietnutý (HTTP 403) – broker očakáva proces Inspectora (uid surebet-server).${stale}</div>${retry}`;
  } else if (OPS.data) {
    const srcs = OPS.data.sources && typeof OPS.data.sources === "object" ? OPS.data.sources : {};
    const keys = [...OPS_SOURCES.filter((k) => srcs[k]), ...Object.keys(srcs).filter((k) => !OPS_SOURCES.includes(k))];
    const dis = OPS.pending ? " disabled" : "";
    const rows = keys.map((src) => {
      const s = srcs[src] && typeof srcs[src] === "object" ? srcs[src] : {};
      const h = s.health && typeof s.health === "object" ? s.health : {};
      const r = s.restriction && typeof s.restriction === "object" ? s.restriction : null;
      const rec = s.recovery && typeof s.recovery === "object" ? s.recovery : null;
      const restr = !r ? '<span class="dim">—</span>'
        : `<b>${esc(r.state || "obmedzenie")}</b>${r.reason ? ` · ${esc(r.reason)}` : ""}`
          + `<div class="dim">${esc(OPS_KIND[r.kind] || r.kind || "")}${rec && rec.repeated ? " · opakované po obnove" : ""}</div>`
          + `<div class="dim">${r.since != null ? `od ${esc(opsTime(r.since))}` : ""}${r.until != null ? ` · do ${esc(opsTime(r.until))}` : ""}${r.by ? ` · ${esc(r.by)}` : ""}${r.incident ? ` · incident ${esc(r.incident)}` : ""}</div>`;
      const canReview = !!(r && r.recovery === "review");
      let review = "";
      if (OPS.reviewFor === src && r) {
        const ev = OPS.evidence[src] || "";
        const blockers = rec && Array.isArray(rec.blockers) ? rec.blockers : [];
        review = `<div style="margin-top:8px"><div class="ops-ev-form">`
          + `<div class="note"><b>Incident ${esc(r.incident || "")}</b>: ${esc(r.reason || r.state || "")} (${esc(OPS_KIND[r.kind] || r.kind || "")})${r.since != null ? `, od ${esc(opsTime(r.since))}` : ""}.</div>`
          + `<div class="note">Review: ${rec && rec.reviewed ? '<span class="tag ok">zaznamenané</span>' : '<span class="tag warn">chýba</span>'}</div>`
          + (blockers.length ? `<div class="banner warn"><div><b>Obnovu blokuje:</b><ul>${blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div></div>` : "")
          + (canReview && !(rec && rec.reviewed) ? `<label class="field">Incident (viazané na obmedzenie)<input type="text" data-opsincident="${esc(src)}" maxlength="200" placeholder="incident z obmedzenia"></label>`
          + `<label class="field">Zistená príčina a dôkaz (povinné, 12–500 znakov)<textarea rows="4" maxlength="500" data-opsevidence="${esc(src)}" placeholder="Čo si skontroloval, kedy a s akým výsledkom…"></textarea></label>`
          + `<div class="note"><span data-ev-count>${ev.trim().length} / 500 znakov (min. 12)</span> · Review len zapíše dôkaz do auditu; marker ostáva.</div>` : "")
          + `<div class="ops-glob">`
          + (canReview && !(rec && rec.reviewed) ? `<button class="btn" type="button" data-opsact="review-submit" data-src="${esc(src)}"${dis}>Odoslať review…</button>` : "")
          + (opsCanStart("recover", src, sample) ? `<button class="btn danger" type="button" data-opsact="recover" data-src="${esc(src)}"${dis}>Pokus o obnovu…</button>` : "")
          + `<button class="btn" type="button" data-opsact="review-close"${dis}>Zavrieť</button></div></div></div>`;
      }
      const run = s.running == null ? "–" : (s.running ? '<span class="tag ok">beží</span>' : '<span class="tag bad">nebeží</span>');
      const en = s.enabled == null ? "–" : (s.enabled ? '<span class="tag ok">zapnutý</span>' : '<span class="tag">vypnutý</span>');
      const acts = [];
      if (opsCanStart("start", src, sample)) acts.push(`<button class="btn" type="button" data-opsact="start" data-src="${esc(src)}"${dis}>Spustiť</button>`);
      if (opsAllowed("stop") && s.running !== false) acts.push(`<button class="btn danger" type="button" data-opsact="stop" data-src="${esc(src)}"${dis}>Zastaviť</button>`);
      if (r) acts.push(`<button class="btn" type="button" data-opsact="review-open" data-src="${esc(src)}"${dis}>Obnova…</button>`);
      const verify = rec && rec.verification ? `<div>${OPS_VERIFY[rec.verification] || esc(rec.verification)}</div>` : "";
      return `<tr><td><b>${esc(s.bookmaker || OPS_BOOK[src] || src)}</b><div class="dim mono">${esc(src)}${s.generation != null ? ` · generation ${esc(s.generation)}` : ""}${s.grant === true ? " · grant ok" : s.grant === false ? ' · <span class="warn">bez grantu</span>' : ""}</div></td>`
        + `<td><span class="mono dim">${esc(s.unit_state || "")}</span><div>${run} ${en}${s.paused ? ` <span class="tag warn">pauza operátorom</span>` : ""}</div></td>`
        + `<td>${h.ingesting && !(rec && rec.verification === "pending") ? '<span class="tag ok">ingesting</span>' : '<span class="tag bad">neingestuje</span>'}${verify}${h.reason ? `<div class="dim">${esc(h.reason)}</div>` : ""}${h.state ? `<div class="dim">${esc(h.state)}</div>` : ""}<div>kurz potvrdený ${opsAgo(h.market_confirmed_at)}</div><div class="dim">dávka prijatá ${opsAgo(h.last_batch ?? h.last_at)}</div></td>`
        + `<td>${restr}</td>`
        + `<td><span class="ops-glob">${acts.join("") || '<span class="dim">–</span>'}</span>${review}</td></tr>`;
    }).join("");
    const audit = (Array.isArray(OPS.data.audit) ? OPS.data.audit : []).slice(0, 8).map((a) => {
      if (!a || typeof a !== "object") return "";
      return `<tr><td class="mono">${esc(opsTime(a.at))}</td><td>${esc(a.actor || "")}</td><td class="mono">${esc(a.action || "")}</td><td>${esc(a.source || "")}</td><td>${esc(a.result == null ? "" : String(a.result))}</td></tr>`;
    }).join("");
    const glob = [];
    if (opsCanStart("start_all", null, sample)) glob.push(`<button class="btn primary" type="button" data-opsact="start_all"${dis}>Spustiť dostupné zdroje</button>`);
    if (opsAllowed("stop_all")) glob.push(`<button class="btn danger" type="button" data-opsact="stop_all"${dis}>Zastaviť všetko</button>`);
    body = `${OPS.err ? `<div class="banner warn" style="margin-top:8px">${esc(OPS.err)}</div>` : ""}`
      + `<div class="ops-guard">${opsGuardHtml(sample)}</div>${stale}`
      + (OPS.data.other_browser_sites?.length && keys.every(k => srcs[k].unit_state !== "active" || k === "fortuna" || k === "tipos")
        ? `<div class="banner warn">Studený štart prehliadačových zdrojov je blokovaný: spoločný automat má aj stránky mimo panela (${esc(OPS.data.other_browser_sites.join(", "))}).</div>` : "")
      + `${OPS.msg && !OPS.pending ? `<div class="banner ${OPS.ok ? "info" : "bad"}" style="margin-top:8px" role="status"><div>${esc(OPS.msg)}</div></div>` : ""}`
      + `${OPS.pending ? `<div class="banner info" style="margin-top:8px" role="status">Prebieha: <b>${esc(OPS.pending)}</b> — čakám na potvrdený stav zo servera (bez optimistickej zmeny zobrazenia).</div>` : ""}`
      + `${glob.length ? `<div class="ops-glob">${glob.join("")}</div>` : ""}`
      + opsConfirmHtml()
      + `<div class="ops-scroll" tabindex="0" role="region" aria-label="Stav stávkoviek"><table class="tbl"><tr><th>Zdroj</th><th>Jednotka</th><th>Zdravie</th><th>Obmedzenie</th><th>Akcie</th></tr>${rows || '<tr><td colspan="5" class="dim">žiadny zdroj</td></tr>'}</table></div>`
      + `<p class="note">Obnovenie po STOP guardu: cez SSH \`surebetctl collection on\` (po diagnostike príčiny).</p>`
      + (audit ? `<h4>Posledné záznamy auditu</h4><div class="ops-scroll" tabindex="0" role="region" aria-label="Audit"><table class="tbl"><tr><th>Kedy</th><th>Operátor</th><th>Akcia</th><th>Zdroj</th><th>Výsledok</th></tr>${audit}</table></div>` : "");
  } else if (OPS.err) {
    body = `<div class="banner bad" role="alert">Stav zberu sa nepodarilo načítať${OPS.errStatus ? ` (HTTP ${esc(OPS.errStatus)})` : ""}: ${esc(OPS.err)}${stale}</div>${retry}`;
  } else {
    body = `<p class="note">Stav zberu sa načítava…</p>${retry}`;
  }
  return `<div class="card"><h3>Ovládanie PREMATCH zberu</h3>
    <p class="note">Zastavenie zberu nemení konfiguráciu zdrojov ani stav ACCESS-STOP.</p>
    ${body}</div>`;
}
async function loadCollection() {
  if (S.route.view !== "ops" || OPS.inflight || OPS.pending) return;
  OPS.inflight = true;
  // The broker has no sample timestamp. Receipt time would renew a stalled GET.
  const id = ++OPS.requestId, started = opsNow();
  try {
    const r = await fetch("/api/collection", { method: "GET", cache: "no-store" });
    let data = null;
    try { data = await r.json(); } catch { data = null; }
    if (S.route.view !== "ops" || (id < OPS.postId && r.status !== 401 && r.status !== 403)) return;
    if (r.status === 200 && data && typeof data === "object" && data.sources && typeof data.sources === "object") {
      if (!opsConfirmValid(opsCollectionGuard())) OPS.confirmKey = null;
      OPS.data = data; OPS.err = null; OPS.errStatus = null; OPS.fetchedAt = started; OPS.collectionId = id;
      if (!opsReady(data)) opsRevoke(opsNow());
    } else if (r.status === 401 || r.status === 403) {
      OPS.data = null; OPS.confirmKey = null; OPS.reviewFor = null;
      OPS.err = "Prístup zamietnutý — broker očakáva proces Inspectora (uid surebet-server)."; OPS.errStatus = 403;
    } else if (r.status === 404) {
      OPS.data = null; OPS.errStatus = 404; OPS.err = "not_configured";
    } else {
      OPS.err = (data && (data.message || data.error)) || `HTTP ${r.status}`; OPS.errStatus = r.status;
    }
  } catch (e) {
    if (S.route.view === "ops" && id > OPS.postId) { OPS.err = e.message || String(e); OPS.errStatus = null; }
  } finally {
    OPS.inflight = false;
    if (OPS.err) opsRevoke(opsNow());
    if (S.route.view === "ops") renderOpsBody(S.opsData || {});
  }
}
async function opsPost(body, label) {
  if (OPS.pending) return;
  OPS.postId = ++OPS.requestId;
  opsRevoke(opsNow());
  OPS.pending = label; OPS.msg = ""; OPS.ok = true; OPS.confirmKey = null;
  if (S.route.view === "ops") renderOpsBody(S.opsData || {});
  let status = 0, data = null;
  try {
    const headers = { "Content-Type": "application/json", "X-Surebet-Operator": "1" };
    const r = await fetch("/api/collection", { method: "POST", cache: "no-store", headers, body: JSON.stringify(body) });
    status = r.status;
    try { data = await r.json(); } catch { data = null; }
  } catch (e) {
    OPS.pending = null;
    OPS.msg = `Akcia ${label} zlyhala: ${e.message || String(e)}`;
    OPS.ok = false;
    if (S.route.view === "ops") renderOpsBody(S.opsData || {});
    return;
  }
  OPS.pending = null;
  const okRes = status === 200 && !!data && data.ok === true;
  OPS.ok = okRes;
  OPS.msg = okRes ? (data.message || `Akcia ${label} bola potvrdená serverom.`)
    : (status === 403 ? "Prístup zamietnutý (403) — broker očakáva proces Inspectora (uid surebet-server)."
      : (data && (data.message || data.error)) || `Akcia ${label} bola odmietnutá (${status}).`);
  if (status === 403) { OPS.data = null; OPS.errStatus = 403; OPS.err = "forbidden"; OPS.msg = ""; }
  if (okRes && body.action === "review") {
    OPS.evidence[body.source] = "";
    if (OPS.reviewFor === body.source) OPS.reviewFor = null;
    OPS.incident[body.source] = "";
  }
  if (S.route.view === "ops") renderOpsBody(S.opsData || {});
  await loadCollection(); // čerstvý pozorovaný stav, nikdy optimistická zmena
}
function opsSubmitAction() {
  const c = OPS.confirmKey;
  if (!c || OPS.pending) return;
  if (!opsConfirmValid(opsCollectionGuard())) {
    OPS.confirmKey = null;
    renderOpsBody(S.opsData || {});
    return;
  }
  const body = { action: c.action, confirm: true };
  if (c.source) body.source = c.source;
  if (c.action === "review") {
    const ev = (OPS.evidence[c.source] || "").trim();
    if (ev.length < 12 || ev.length > 500) {
      OPS.msg = `Dôkaz pre review musí mať 12–500 znakov (teraz ${ev.length}).`;
      OPS.ok = false; renderOpsBody(S.opsData || {}); return;
    }
    const restr = OPS.data && OPS.data.sources && OPS.data.sources[c.source] && OPS.data.sources[c.source].restriction;
    const inc = (OPS.incident[c.source] || "").trim() || (restr && restr.incident) || "";
    if (!inc) { OPS.msg = "Review vyžaduje incident viazaný na obmedzenie tohto zdroja."; OPS.ok = false; renderOpsBody(S.opsData || {}); return; }
    body.incident = inc;
    body.evidence = ev;
  }
  if (c.action === "recover") {
    const restr = OPS.data && OPS.data.sources && OPS.data.sources[c.source] && OPS.data.sources[c.source].restriction;
    if (!restr || !restr.incident) { OPS.msg = "Obnova vyžaduje aktívny incident tohto zdroja."; OPS.ok = false; renderOpsBody(S.opsData || {}); return; }
    body.incident = restr.incident;
  }
  opsPost(body, opsActionLabel(c.action, c.source));
}
function wireOpsControls() {
  const el = $("#opsbody");
  if (!el || el._opsWired) return;
  el._opsWired = true;
  el.addEventListener("input", (e) => {
    const t = e.target;
    if (!t) return;
    const ds = t.dataset || {};
    if (ds.opsevidence != null) {
      OPS.evidence[ds.opsevidence] = t.value;
      const wrap = t.closest && t.closest(".ops-ev-form");
      const cnt = wrap && wrap.querySelector("[data-ev-count]");
      if (cnt) cnt.textContent = `${t.value.trim().length} / 500 znakov (min. 12)`;
    } else if (ds.opsincident != null) {
      OPS.incident[ds.opsincident] = t.value;
    }
  });
  el.addEventListener("click", (e) => {
    const closest = (s2) => (e.target && e.target.closest ? e.target.closest(s2) : null);
    const actBtn = closest("[data-opsact]");
    if (actBtn) {
      if (OPS.pending || actBtn.disabled) return;
      const act = actBtn.dataset.opsact, src = actBtn.dataset.src || null;
      if (act === "review-open") {
        OPS.reviewFor = OPS.reviewFor === src ? null : src;
        if (OPS.reviewFor && OPS.incident[src] == null) {
          const r = OPS.data && OPS.data.sources && OPS.data.sources[src] && OPS.data.sources[src].restriction;
          OPS.incident[src] = (r && r.incident) || "";
        }
        renderOpsBody(S.opsData || {});
        return;
      }
      if (act === "review-close") { OPS.reviewFor = null; renderOpsBody(S.opsData || {}); return; }
      if (act === "review-submit") {
        OPS.confirmKey = { action: "review", source: src };
        OPS.msg = ""; OPS.ok = true;
        renderOpsBody(S.opsData || {});
        return;
      }
      const global = act === "start_all" || act === "stop_all";
      OPS.confirmKey = { action: act, source: global ? null : src };
      if (act === "recover") OPS.confirmKey.incident = OPS.data?.sources?.[src]?.restriction?.incident;
      OPS.msg = ""; OPS.ok = true;
      renderOpsBody(S.opsData || {});
      return;
    }
    if (closest("[data-opscancel]")) {
      if (OPS.pending) return;
      OPS.confirmKey = null;
      renderOpsBody(S.opsData || {});
      return;
    }
    if (closest("[data-opsconfirm]")) { opsSubmitAction(); return; }
    if (closest("[data-opsretry]")) loadCollection();
  });
}
function memNumText(v, unit = "", d = 1) {
  const n = opsNum(v);
  return n == null ? "neznáme" : `${qnum(n, d).replace(/\u00a0/g, " ")}${unit ? " " + unit : ""}`;
}
function memCardHtml(mem, sample = opsCollectionGuard()) {
  if (!mem || typeof mem !== "object") {
    return `<div class="card"><h3>Pamäť hosta a procesy</h3><p class="note">Podrobné merania pamäte hosta (RSS/PSS procesov, história dostupnosti, rast jednotiek, PSI, swap, veľkosti DB) tu server neposiela – zobrazuje sa len aktuálny stav z karty Host vyššie.</p></div>`;
  }
  const procRows = (Array.isArray(mem.processes) ? mem.processes : []).map((p) => {
    if (!p || typeof p !== "object") return "";
    return `<tr><td class="mono">${esc(p.unit || "–")}${p.name ? `<div class="dim">${esc(p.name)}${p.pid != null ? ` · PID ${esc(p.pid)}` : ""}</div>` : (p.pid != null ? `<div class="dim">PID ${esc(p.pid)}</div>` : "")}</td><td class="num mono">${memNumText(p.rss_mb, "MB")}</td><td class="num mono">${memNumText(p.pss_mb, "MB")}</td></tr>`;
  }).join("");
  const samples = Array.isArray(mem.samples) ? mem.samples : [];
  const histRows = samples.map((r) => {
    const units = Object.entries(r.units || {}).map(([k, v]) => `${k}: ${memNumText(v, "MiB")}`).join(" · ");
    const at = opsNum(r.at) != null ? fmtFull(r.at) : "–";
    return `<tr><td class="mono">${esc(at)}</td><td class="num mono">${memNumText(r.available_mb, "MB")}</td><td class="mono">${esc(units)}</td></tr>`;
  }).join("");
  const growthRows = (Array.isArray(mem.growth) ? mem.growth : []).map((r) => {
    if (!r || typeof r !== "object") return "";
    const delta = r.to_mb - r.from_mb;
    return `<tr><td class="mono">${esc(r.unit)} <span class="dim">· PID ${esc(r.pid)}</span></td><td class="num mono">+${qnum(delta, 1)} MiB</td><td class="num mono">od ${esc(fmtFull(r.since))}</td><td><span class="tag stale">rastie</span></td></tr>`;
  }).join("");
  const psiText = (p) => p ? `some ${memNumText(p.some, "%", 2)} · full ${memNumText(p.full, "%", 2)}` : "neznáme";
  const sw = mem.swap && typeof mem.swap === "object" ? mem.swap : null;
  const swapText = sw ? `in ${esc(sw.in_pages ?? "neznáme")} · out ${esc(sw.out_pages ?? "neznáme")} stránok${opsNum(sw.interval_s) != null ? ` · interval +${esc(sw.interval_in_pages ?? "–")} in / +${esc(sw.interval_out_pages ?? "–")} out za ${esc(qnum(opsNum(sw.interval_s), 0))} s` : ""}` : "neznáme";
  const sizeRows = (Array.isArray(mem.sizes) ? mem.sizes : []).map((s) => {
    if (!s || typeof s !== "object") return "";
    const b = opsNum(s.bytes);
    return `<tr><td class="mono">${esc(s.label)}</td><td class="num mono">${b == null ? "neznáme" : esc(bytes(b) + " (" + qnum(b, 0) + " B)")}</td></tr>`;
  }).join("");
  const procAt = opsNum(mem.processes_at) != null ? fmtFull(mem.processes_at) : "–";
  const guardHtml = `<p class="ops-guard">${opsGuardHtml(sample)}</p>`;
  const first = samples[0], last = samples.at(-1);
  const trendHtml = samples.length >= 2 ? `<p class="note">Dostupná RAM v okne ${esc(fmtFull(first.at))} – ${esc(fmtFull(last.at))}: <b>${memNumText(first.available_mb, "MiB")}</b> → <b>${memNumText(last.available_mb, "MiB")}</b> · ${samples.length} vzoriek.</p>` : "";
  return `<div class="card ops-card"><h3>Pamäť hosta a procesy</h3>
    <div class="kv"><div><span>Vzorka procesov</span><b>${esc(procAt)}${mem.processes_truncated ? " · neúplná" : ""}</b></div><div><span>PSI CPU (10 s)</span><b>${psiText(mem.psi?.cpu)}</b></div><div><span>PSI pamäte (10 s)</span><b>${psiText(mem.psi?.memory)}</b></div><div><span>Swap aktivita</span><b>${swapText}</b></div><div><span>Dostupná RAM</span><b>${memNumText(mem.available_mb, "MiB")}</b></div></div>${guardHtml}${trendHtml}
    <div class="an-scroll" style="margin-top:10px"><table class="tbl"><tr><th>Jednotka / proces</th><th class="num">RSS</th><th class="num">PSS</th></tr>${procRows || '<tr><td colspan="3" class="dim">procesy nie sú dostupné</td></tr>'}</table></div>
    <h3 style="margin-top:14px">Dostupná pamäť – história</h3><div class="an-scroll"><table class="tbl"><tr><th>Čas</th><th class="num">Dostupné</th><th>Jednotky MB</th></tr>${histRows || '<tr><td colspan="3" class="dim">história nie je dostupná</td></tr>'}</table></div>
    <h3 style="margin-top:14px">Rast pamäte jednotiek</h3><p class="note">Rast RSS/PSS sám osebe nie je dôkaz úniku pamäte („leak“) – môže ísť o cache, fronty či záťaž. Slúži len ako upozornenie na ďalšiu kontrolu.</p><div class="an-scroll"><table class="tbl"><tr><th>Jednotka</th><th class="num">Δ za obdobie</th><th class="num">Obdobie</th><th>Signál</th></tr>${growthRows || '<tr><td colspan="4" class="dim">rast nie je dostupný</td></tr>'}</table></div>
    <h3 style="margin-top:14px">Veľkosti DB/súborov</h3><div class="an-scroll"><table class="tbl"><tr><th>Súbor</th><th class="num">Veľkosť</th></tr>${sizeRows || '<tr><td colspan="2" class="dim">veľkosti nie sú dostupné</td></tr>'}</table></div></div>`;
}

// ------------------------------------------------------------------ kvalita zberu

const Q_WINDOWS = [[15, "15 min"], [60, "1 h"], [360, "6 h"], [1440, "24 h"]];
const Q_PALETTE = ["#5b9cff", "#2fcf74", "#f2b33d", "#e5484d", "#38bdf8", "#c084fc",
  "#f97316", "#22d3ee", "#a3e635", "#fb7185", "#818cf8", "#facc15"];
const Q_BANDS = [["age_lt_30", "<30"], ["age_lt_120", "30–119"], ["age_lt_600", "120–599"], ["age_gte_600", "≥600"]];
const Q_PROC = { ingest_ms_avg: ["spracovanie dávky", "ms"], backpressure_sec: ["spätný tlak", "s"],
  sample_ms: ["vzorka", "ms"], sample_cpu_ms: ["CPU vzorky", "ms"] };

const qn = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const qv = (o, k) => (o && typeof o === "object" ? qn(o[k]) : null);
const qt = (o, k) => (o && typeof o === "object" && o[k] != null && o[k] !== "" ? String(o[k]) : null);
const qnum = (v, d = 0) => (v == null ? "–" : v.toLocaleString("sk-SK", { maximumFractionDigits: d }));
const qpct = (v) => (v == null ? "–" : `${Math.round(v * 10) / 10} %`);
const qage = (v) => (v == null ? "–" : `${Math.round(v * 10) / 10} s`);
const qbytes = (v) => (v == null ? "–" : bytes(v));
const qUnknown = '<span class="dim">neznáme</span>';
const qAny = (...vals) => vals.some((v) => v != null);

// riadok kvality: stávkovka + zdroj + fáza; rovnaká stávkovka môže mať viac riadkov (bez deduplikácie)
const qRowKey = (r) => `${r && r.bookmaker != null ? r.bookmaker : "–"}/${r && r.source != null ? r.source : "–"}/${r && r.mode != null ? r.mode : ""}`;
const qRowLabel = (r) => {
  const bk = (r && r.bookmaker) || "–";
  const src = r && r.source != null ? ` · ${r.source}` : "";
  const mode = r && r.mode != null && r.mode !== "" ? ` (${r.mode})` : "";
  return `${bk}${src}${mode}`;
};

// fallback bez d.quality: mód zdroja + príjem + tempo + zberač; nedostupné polia ostávajú null (žiadny odhad)
const Q_TERMINAL = new Set(["denied", "rate_limited", "auth_required", "blocked", "disabled", "off", "stopped"]);
const qPhase = (source) => (source === "prematch" || source === "live" ? source : null);

// starý /api/ops: natívne tempo má source fortuna/tipos + path s fázou, prehliadačové source prematch
// a producenta nike/stake. Zhoda musí byť jediná, inak tempo radšej nepriradíme.
function qRateFor(m, rates, collectors) {
  const cands = rates.filter((r) => r.bookmaker === m.bookmaker);
  if (!cands.length) return null;
  const phase = qPhase(m.source);
  if (phase) {
    const native = cands.filter((r) => (r.transport === "native" || (!r.transport && r.path))
      && String(r.path || "").split(".").includes(phase));
    if (native.length === 1) return native[0];
  }
  const site = collectors.find((c) => c && !c.aux && c.bookmaker === m.bookmaker
    && c.site && c.source?.name === m.source);
  if (site) {
    const browser = cands.filter((r) => r.transport !== "native" && r.transport !== "passive"
      && r.producer === site.site && (r.source === m.source || (site.name && r.source === site.name)));
    if (browser.length === 1) return browser[0];
  }
  const passive = cands.filter((r) => r.transport === "passive" && r.source === m.source);
  return passive.length === 1 ? passive[0] : null;
}

function qualityFallback(d) {
  const modes = Object.values((d && d.modes) || {}).filter((m) => m && m.source);
  const rates = ((d && Array.isArray(d.rates) ? d.rates : (d && d.rates && d.rates.entries)) || [])
    .filter((r) => r && typeof r === "object");
  const knownBooks = [...new Set([...(d && d.bookmakers) || [], ...modes.map((m) => m.bookmaker), ...rates.map((r) => r.bookmaker)])];
  // starší tvar: "sites" = [site, state, reason]; bookmaker sa dopĺňa len jednoznačnou zhodou mena
  const collectors = (Array.isArray(d && d.collectors) && d.collectors.length ? d.collectors
    : Array.isArray(d && d.sites) ? d.sites.map((x) => {
      const [site, state, reason] = Array.isArray(x) ? x : [];
      const hits = knownBooks.filter((b) => norm(b) === norm(site) || norm(b).includes(norm(site)) || norm(site).includes(norm(b)));
      return { site, state, reason, bookmaker: hits.length === 1 ? hits[0] : null, reachable: state === "enabled" };
    }) : []).filter((c) => c && typeof c === "object");
  const per = (d && d.ingestion && d.ingestion.per_source) || {};
  const rows = [], seen = new Set();
  const push = (row) => { const k = `${row.bookmaker}/${row.source}`; if (seen.has(k)) return; seen.add(k); rows.push(row); };
  for (const m of modes) {
    const ing = per[`${m.bookmaker}/${m.source}`] || null;
    const rate = qRateFor(m, rates, collectors);
    const site = collectors.find((c) => !c.aux && c.bookmaker === m.bookmaker && c.source?.name === m.source);
    const of = m.odds_freshness || null;
    let freshness = null;
    if (of) {
      const bands = {};
      for (const [k] of Q_BANDS) bands[k] = qn(of[k]);
      const measured = Q_BANDS.reduce((n, [k]) => n + (bands[k] || 0), 0);
      const expired = qn(of.expired), unknown = qn(of.unknown);
      const fresh = measured && expired != null ? measured - expired : null;
      freshness = { fixture: null, selection: null, market: {
        p50: null, p90: null, p95: null, p99: null, max: null, fresh: fresh, expired: expired, unknown: unknown,
        fresh_pct: fresh != null && measured ? 100 * fresh / measured : null,
        expired_pct: expired != null && measured ? 100 * expired / measured : null, bands } };
    }
    // terminálny stav zberača má prednosť pred „unusable“ módom (403/429/401 sa nesmie skryť)
    const terminal = site && Q_TERMINAL.has(site.state) ? site : null;
    push({
      bookmaker: m.bookmaker, source: m.source, mode: qPhase(m.source), state: terminal ? terminal.state : m.state ?? null,
      stale: terminal ? true : rate ? rate.stale === true : null, reason: (terminal && terminal.reason) || (m.reasons || []).join(" · ") || null,
      rate,
      coverage: (ing || m.fixtures != null) ? { received: qn((ing || m).fixtures), markets: qn((ing || m).markets),
        selections: qn((ing || m).selections), sports: ing && Array.isArray(ing.sports) ? ing.sports.length : null,
        competitions: null, discovered: null, complete: null, partial: null, unknown: null, first_pending: null,
        refresh_pending: null, overdue: null, discovery_complete: null, catalogue_at: null, cycle_at: null, complete_pct: null } : null,
      freshness, throughput: null, efficiency: null, _fallback: true,
      _ing: ing, _lastBatch: (ing && ing.last_batch) || m.last_batch || null,
    });
  }
  // zberač bez módu: zachovaj terminálny stav, ale nezakladaj duplicitný riadok k existujúcemu zdroju
  for (const c of collectors) {
    if (c.aux) continue;
    const src = c.source && typeof c.source === "object" ? c.source : null;
    const source = (src && src.name) || c.site || null;
    if (!c.bookmaker || !source) continue;
    const key = `${c.bookmaker}/${source}`;
    if (seen.has(key)) continue;
    push({
      bookmaker: c.bookmaker, source, mode: qPhase(source),
      state: c.state ?? (src && src.state) ?? null,
      stale: c.reachable === false ? true : null, reason: c.reason || null, rate: null,
      coverage: src ? { received: qn(src.fixtures), markets: qn(src.markets),
        selections: qn(src.selections), sports: null, competitions: null, discovered: null, complete: null,
        partial: null, unknown: null, first_pending: null, refresh_pending: null, overdue: null,
        discovery_complete: null, catalogue_at: null, cycle_at: null, complete_pct: null } : null,
      freshness: null, throughput: null, efficiency: null, _fallback: true, _lastBatch: c.last_accept_at || null,
    });
  }
  return rows;
}

function qualityModel(d) {
  const q = d && d.quality;
  const has = !!(q && Array.isArray(q.rows));
  const rows = has ? q.rows.filter((r) => r && typeof r === "object") : qualityFallback(d);
  return { at: qn(q && q.at) ?? qn(d && d.now), rows, resources: (q && q.resources) || null,
    history: (q && q.history) || null, derived: !has, error: qt(q, "error") };
}

async function loadQuality() {
  if (S.route.view !== "quality" || S.quality.inflight) return;
  S.quality.inflight = true;
  try {
    const d = await api("/api/ops");
    if (S.route.view !== "quality") return;
    S.quality.data = d;
    S.quality.err = null;
    if (d && d.quality) {
      S.quality.histLegacy = false;
      renderQuality();
      loadQualityHistory(false);
      bwLoad();
    } else {
      // starší server bez d.quality nemá ani /api/quality/history – 404 sa neposiela vôbec
      S.quality.histLegacy = true;
      S.quality.hist = null;
      S.quality.histErr = null;
      S.quality.histFor = null;
      renderQuality();
    }
  } catch (e) {
    if (S.route.view !== "quality") return;
    S.quality.err = e.message;
    renderQuality();
  } finally {
    S.quality.inflight = false;
  }
}

async function loadQualityHistory(force = false) {
  if (S.route.view !== "quality" || S.quality.histInflight || S.quality.histLegacy) return;
  const win = S.quality.win;
  if (!force && S.quality.histFor === win && Date.now() - S.quality.histAt < 20000) return;
  S.quality.histInflight = true;
  S.quality.histLoading = true;
  if (force) renderQuality();
  try {
    const h = await api(`/api/quality/history?minutes=${win}`);
    if (S.route.view !== "quality" || S.quality.win !== win) return;
    S.quality.hist = h;
    S.quality.histErr = null;
  } catch (e) {
    if (S.route.view !== "quality" || S.quality.win !== win) return;
    S.quality.hist = null;
    S.quality.histErr = e.message;
    if (e.status === 404) {
      // starší server bez endpointu: neskúšaj znova pri každom pollu
      S.quality.histLegacy = true;
    }
  } finally {
    S.quality.histInflight = false;
    if (S.route.view === "quality" && S.quality.win === win) {
      S.quality.histFor = win;
      S.quality.histAt = Date.now();
      S.quality.histLoading = false;
      renderQuality();
    }
  }
}

function renderQualityView() {
  if (S.route.view !== "quality") return;
  if (!$("#qbody")) {
    $("#app").innerHTML = `<div class="ws">${sourcesSubnavHtml("quality")}<div class="arb"><div class="arb-in stack" id="qbody">
      <div class="card"><h3>Kvalita zberu</h3><div id="qhead" class="note">Načítavam…</div></div>
      <div class="card card-flush"><div class="an-scroll" id="qov"><div class="feed-foot">Načítavam…</div></div></div>
      <div class="card"><h3>Zdroje a prostredie</h3><div id="qres"></div></div>
      <div class="card"><h3 style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">História kvality
        <span class="seg" id="qwin"></span><span class="note" style="margin-left:auto">15 min – 24 h · medzery sa nespájajú</span></h3>
        <div id="qhist"></div></div>
      ${bwSection()}
    </div></div></div>`;
    $("#qbody").addEventListener("click", (e) => {
      const th = e.target.closest("[data-qsort]");
      if (th) {
        const key = th.dataset.qsort;
        const col = Q_COLS.find((c) => c.key === key);
        if (!col) return;
        if (S.quality.sort.key === key) S.quality.sort.dir *= -1;
        else S.quality.sort = { key, dir: col.text ? 1 : -1 };
        renderQuality();
        return;
      }
      const win = e.target.closest("[data-qwin]");
      if (win) {
        const v = +win.dataset.qwin;
        if (!Q_WINDOWS.some(([x]) => x === v) || v === S.quality.win) return;
        S.quality.win = v;
        S.quality.hist = null;
        S.quality.histErr = null;
        S.quality.histFor = null;
        if (S.quality.data && S.quality.data.quality) S.quality.histLegacy = false;
        renderQuality();
        loadQualityHistory(true);
      }
    });
  }
  renderQuality();
  bwMount();
  bwRender();
  loadQuality();
  bwLoad();
}

function renderQuality() {
  if (S.route.view !== "quality" || !$("#qbody")) return;
  const winEl = $("#qwin");
  if (winEl) winEl.innerHTML = Q_WINDOWS.map(([v, l]) =>
    `<button type="button" data-qwin="${v}" class="${S.quality.win === v ? "on" : ""}">${l}</button>`).join("");
  const d = S.quality.data;
  if (!d) {
    $("#qhead").innerHTML = S.quality.err
      ? `<div class="banner bad">Prevádzku sa nepodarilo načítať: ${esc(S.quality.err)}</div>`
      : '<div class="feed-foot">Načítavam…</div>';
    $("#qov").innerHTML = '<div class="feed-foot">Načítavam…</div>';
    $("#qres").innerHTML = '<div class="feed-foot">Načítavam…</div>';
    renderQualityHistory({});
    return;
  }
  const m = qualityModel(d);
  S.quality.model = m;
  const src = m.derived ? '<span class="tag stale">odvodené</span> <span class="dim">(bez d.quality)</span>'
    : '<span class="tag ok">d.quality</span>';
  $("#qhead").innerHTML = `${S.quality.err ? `<div class="banner bad">Obnovenie zlyhalo: ${esc(S.quality.err)}; zobrazená posledná vzorka.</div>` : ""}
    <div class="note">Vzorka <b>${esc(fmtFull(m.at))}</b>${m.at ? ` · ${agoEl(m.at, "pred ")}` : ""} · zdroj ${src} · riadkov ${qnum(m.rows.length)}</div>
    ${m.derived ? `<div class="banner warn" style="margin-top:6px">${I.warn}<div><b>Odvodený prehľad.</b> /api/ops neposkytuje <span class="mono">d.quality</span>
      (alebo ešte nemá prvú vzorku): stav a čerstvosť sú z módov zdrojov, počty z príjmu, tempo z hlásení zberačov, prostredie z <span class="mono">--host-status</span>.
      Polia, ktoré tam nie sú, ostávajú „–“; nič sa neodhaduje.</div></div>` : ""}
    ${m.error ? `<div class="banner bad" style="margin-top:6px">${esc(m.error)}</div>` : ""}
    <p class="note" style="margin:6px 0 0">Čerstvosť je vek v sekundách (p50/p90/p95/p99/max), pásma &lt;30 / 30–119 / 120–599 / ≥600 s.
    Priepustnosť sú udalosti za minútu tak, ako ich normalizoval server. Percentá sú 0–100; „–“ znamená, že zdroj pole neposkytol.</p>`;
  renderQualityOverview(m);
  renderQualityResources(d, m);
  renderQualityHistory(m);
}

const Q_COLS = [
  { key: "bookmaker", label: "Stávkovka", text: true, get: (r) => r.bookmaker ?? "",
    cell: (r) => `<b>${esc(r.bookmaker ?? "–")}</b>${r._fallback ? ' <span class="tag stale">odvodené</span>' : ""}` },
  { key: "source", label: "Zdroj", text: true, get: (r) => r.source ?? "",
    cell: (r) => `<span class="mono">${esc(r.source ?? "–")}</span>` },
  { key: "mode", label: "Fáza", text: true, get: (r) => r.mode ?? "",
    cell: (r) => (r.mode == null || r.mode === "" ? '<span class="dim">–</span>' : `<span class="mono">${esc(r.mode)}</span>`) },
  { key: "state", label: "Stav", text: true, get: (r) => r.state ?? "",
    cell: (r) => {
      const st = r.state == null ? '<span class="dim">–</span>' : `<span class="mono">${esc(r.state)}</span>`;
      const stale = r.stale === true ? ' <span class="tag stale">stale</span>'
        : r.stale === false ? ' <span class="dim">čerstvé</span>' : ' <span class="dim">stav –</span>';
      return st + stale + (r.reason ? `<div class="dim">${esc(r.reason)}</div>` : "");
    } },
  { key: "tempo", label: "Tempo /s", get: (r) => qn((r.rate || {}).current_rps),
    cell: (r) => {
      const rt = r.rate;
      if (!rt || typeof rt !== "object") return '<span class="dim">–</span>';
      const passive = rt.mode === "passive";
      const pct01 = (v) => (v == null ? "–" : `${Math.round(v * 1000) / 10} %`);
      const lat = rt.latency_ms && typeof rt.latency_ms === "object" ? rt.latency_ms : {};
      const alloc = rt.allocation && typeof rt.allocation === "object" ? rt.allocation : null;
      const wl = rt.workload && typeof rt.workload === "object" ? rt.workload : null;
      const lines = [`<span class="mono">${qnum(qn(rt.current_rps), 2)} / ${qnum(qn(rt.observed_rps), 2)} /s</span>
        <span class="dim">teraz / merané</span>${rt.stale ? ' <span class="tag stale">stale</span>' : ""}`];
      lines.push(passive
        ? '<span class="dim">režim pasívne · adaptívne polia N/A</span>'
        : `<span class="dim">štart ${qnum(qn(rt.initial_rps), 2)} · strop ${qnum(qn(rt.adaptive_ceiling_rps), 2)} · tvrdý ${qnum(qn(rt.hard_max_rps), 2)}
          · vyťaženie ${pct01(qn(rt.utilization))} · úspech ${pct01(qn(rt.success_rate))} · chyby ${pct01(qn(rt.error_rate))}</span>`);
      if (!passive && (qn(lat.p50) != null || qn(lat.p95) != null))
        lines.push(`<span class="dim">latencia ${qnum(qn(lat.p50), 0)}/${qnum(qn(lat.p95), 0)} ms</span>`);
      const allocBits = alloc ? `objav ${qnum(qn(alloc.discovery))} · obnova ${qnum(qn(alloc.refresh))}` : "";
      const wlBits = wl ? esc(queueDebt(wl)) : "";
      if (allocBits || wlBits) lines.push(`<span class="dim">${[allocBits, wlBits].filter(Boolean).join(" · ")}</span>`);
      if (rt.backoff_until) lines.push(`<span class="dim">⛔ backoff do ${esc(fmtT(qn(rt.backoff_until)))}</span>`);
      const changes = Array.isArray(rt.adjustments) ? rt.adjustments : [];
      if (changes.length) lines.push(`<details data-q-details="${esc(qRowKey(r))}"><summary>Úpravy tempa (${changes.length})</summary>${changes.map((a) =>
        `<div class="dim">${esc(fmtT(qn(a.at)))} · ${qnum(qn(a.from), 2)} → ${qnum(qn(a.to), 2)}/s · ${esc(a.reason ?? "–")}</div>`
      ).join("")}</details>`);
      return lines.join("");
    } },
  { key: "coverage", label: "Pokrytie", get: (r) => qv(r.coverage, "complete_pct"),
    cell: (r) => {
      const c = r.coverage;
      if (!c || typeof c !== "object") return '<span class="dim">–</span>';
      const cp = qv(c, "complete_pct"), disc = qv(c, "discovered"), recv = qv(c, "received");
      const comp = qv(c, "complete"), part = qv(c, "partial"), unk = qv(c, "unknown");
      const fp = qv(c, "first_pending"), rp = qv(c, "refresh_pending"), od = qv(c, "overdue");
      const dc = c.discovery_complete, done = qv(c, "discovery_done"), total = qv(c, "discovery_total");
      const cat = qn(c.catalogue_at), cyc = qn(c.cycle_at);
      const sp = qv(c, "sports"), co = qv(c, "competitions"), mk = qv(c, "markets"), se = qv(c, "selections");
      const lines = [`<span class="mono">${qpct(cp)}</span> · objavené ${qnum(disc)} · prijaté ${qnum(recv)}`];
      if (qAny(comp, part, unk)) lines.push(`úplné ${qnum(comp)} · čiastočné ${qnum(part)} · neznáme ${qnum(unk)}`);
      if (qAny(fp, rp, od)) lines.push(`čaká prvé ${qnum(fp)} · obnova ${qnum(rp)} · po lehote ${qnum(od)}${c.overdue_unit ? ` ${esc(c.overdue_unit)}` : ""}`);
      if (qAny(dc, done, total)) lines.push(`objavovanie ${dc === true ? "úplné" : dc === false ? "neúplné" : "–"}${qAny(done, total) ? ` ${qnum(done)}/${qnum(total)}` : ""}`);
      if (qAny(cat, cyc)) lines.push(`katalóg ${cat ? `${esc(fmtT(cat))} · ${agoEl(cat, "")}` : "–"} · cyklus ${cyc ? `${esc(fmtT(cyc))} · ${agoEl(cyc, "")}` : "–"}`);
      if (qAny(sp, co, mk, se)) lines.push(`športy ${qnum(sp)} · súťaže ${qnum(co)} · trhy ${qnum(mk)} · výbery ${qnum(se)}`);
      if (r._ing && qAny(qn(r._ing.rejected_batches), qn(r._ing.rejected_fixtures), qn(r._ing.rejected_markets)))
        lines.push(`<span class="dim">odmietnuté dávky/zápasy/trhy ${qnum(qn(r._ing.rejected_batches))}/${qnum(qn(r._ing.rejected_fixtures))}/${qnum(qn(r._ing.rejected_markets))}</span>`);
      return lines.map((x) => `<div>${x}</div>`).join("");
    } },
  { key: "freshness", label: "Čerstvosť (vek v s)", get: (r) => qv((r.freshness || {}).selection, "p95"),
    cell: (r) => {
      const f = r.freshness;
      if (!f || typeof f !== "object") return '<span class="dim">–</span>';
      const line = (label, x) => (x && typeof x === "object"
        ? `<div><b>${label}</b> <span class="mono">${qage(qn(x.p50))}/${qage(qn(x.p90))}/${qage(qn(x.p95))}/${qage(qn(x.p99))}/${qage(qn(x.max))}</span>
            <span class="dim">čerstvé ${qnum(qn(x.fresh))} · expir. ${qnum(qn(x.expired))} · bez času ${qnum(qn(x.unknown))} · ${qpct(qn(x.fresh_pct))}/${qpct(qn(x.expired_pct))}</span>
            ${x.bands ? `<div class="dim">pásma ${Q_BANDS.map(([k, l]) => `${esc(l)}: ${qnum(qv(x.bands, k))}`).join(" · ")}</div>` : ""}</div>`
        : "");
      return line("výber", f.selection) + line("trh", f.market) + line("zápas", f.fixture);
    } },
  { key: "throughput", label: "Priepustnosť / min", get: (r) => {
      const t = r.throughput || {};
      for (const k of ["60", "5", "1"]) if (t[k] && typeof t[k] === "object") return qn(t[k].price);
      return null;
    },
    cell: (r) => {
      const t = r.throughput;
      if (!t || typeof t !== "object") return `<span class="dim">–</span>${r._lastBatch ? `<div class="dim">posledná dávka ${agoEl(r._lastBatch, "")}</div>` : ""}`;
      const out = ["1", "5", "60"].filter((k) => t[k] && typeof t[k] === "object").map((k) => {
        const x = t[k];
        return `<div><b class="mono">${k} min</b> <span class="mono">obnovy ${qnum(qn(x.refreshed), 1)} · zmeny ${qnum(qn(x.price), 1)} · nezmen. ${qnum(qn(x.unchanged), 1)} · nové E/M/V ${qnum(qn(x.event_new), 1)}/${qnum(qn(x.market_new), 1)}/${qnum(qn(x.selection_new), 1)}</span>
          <div class="dim">odstr. M/V ${qnum(qn(x.market_removed), 1)}/${qnum(qn(x.selection_removed), 1)} · pozast. M/V ${qnum(qn(x.market_suspended), 1)}/${qnum(qn(x.selection_suspended), 1)} · potvrdené ${qnum(qn(x.confirmed_selections), 1)}</div></div>`;
      }).join("");
      return out || '<span class="dim">–</span>';
    } },
  { key: "efficiency", label: "Efektivita / požiadavku", get: (r) => qv(r.efficiency, "selections_per_request"),
    cell: (r) => {
      const e = r.efficiency;
      if (!e || typeof e !== "object") return '<span class="dim">–</span>';
      return `<span class="mono">výbery ${qnum(qn(e.selections_per_request), 2)} · zmeny ${qnum(qn(e.changes_per_request), 2)} · obnovy ${qnum(qn(e.refreshes_per_request), 2)}</span>
        <div class="dim">${qbytes(qn(e.bytes_per_request))} / požiadavku</div>`;
    } },
];

function renderQualityOverview(m) {
  const el = $("#qov");
  if (!el) return;
  if (!m.rows.length) {
    el.innerHTML = '<div class="feed-foot">Žiadne riadky kvality (zdroje zatiaľ nehlásia).</div>';
    return;
  }
  const openDetails = new Set();
  if (typeof el.querySelectorAll === "function") {
    for (const d of el.querySelectorAll("details[open]")) {
      const k = d.getAttribute?.("data-q-details") ?? d.dataset?.qDetails;
      if (k) openDetails.add(k);
    }
  }
  const prevScrollLeft = el.scrollLeft || 0;
  const rows = m.rows.slice();
  const sort = S.quality.sort;
  const col = Q_COLS.find((c) => c.key === sort.key) || Q_COLS[0];
  rows.sort((a, b) => {
    let av = col.get(a), bv = col.get(b);
    if (av == null && bv == null) av = bv = 0;
    else if (av == null) return 1;
    else if (bv == null) return -1;
    const cmp = typeof av === "number" && typeof bv === "number" ? av - bv : String(av).localeCompare(String(bv), "sk");
    if (cmp) return cmp * sort.dir;
    return String(a.bookmaker ?? "").localeCompare(String(b.bookmaker ?? ""), "sk")
      || String(a.source ?? "").localeCompare(String(b.source ?? ""), "sk")
      || String(a.mode ?? "").localeCompare(String(b.mode ?? ""), "sk");
  });
  const head = Q_COLS.map((c) => `<th class="${c.text ? "" : "num"}"><button type="button" class="q-sort-btn" data-qsort="${c.key}">${esc(c.label)}${sort.key === c.key ? (sort.dir < 0 ? " ▼" : " ▲") : ""}</button></th>`).join("");
  const body = rows.map((r) => `<tr>${Q_COLS.map((c) => `<td>${c.cell(r)}</td>`).join("")}</tr>`).join("");
  const html = `<table class="tbl" style="min-width:1180px"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
  if (el.innerHTML !== html) {
    el.innerHTML = html;
    if (openDetails.size && typeof el.querySelectorAll === "function") {
      for (const d of el.querySelectorAll("details[data-q-details]")) {
        const k = d.getAttribute?.("data-q-details") ?? d.dataset?.qDetails;
        if (k && openDetails.has(k)) d.open = true;
      }
    }
    if (prevScrollLeft) el.scrollLeft = prevScrollLeft;
  }
}

// fallback z --host-status, keď d.quality.resources chýba: host bez meraní = null, nie 0
function qualityHostFallback(d) {
  const body = d && d.host && d.host.host;
  if (!body) return null;
  const hi = (body.host && typeof body.host === "object") ? body.host : {};
  return {
    host: {
      configured: true, source: "host-status", error: (d.host && d.host.error) || null,
      hostname: hi.hostname ?? null, cpu_count: qn(hi.cpu_count), load: Array.isArray(hi.load) ? hi.load : null,
      mem_total_mb: qn(hi.mem_total_mb), mem_available_mb: qn(hi.mem_available_mb),
      memory_total_mb: qn(hi.mem_total_mb), memory_mb: null, memory_peak_mb: null,
      swap_used_mb: qn(hi.swap_used_mb), swap_mb: qn(hi.swap_used_mb),
      disks: Array.isArray(hi.disks) ? hi.disks : null, alerts: Array.isArray(body.alerts) ? body.alerts : null,
      cpu_pct: null, cpu_psi: null, memory_psi: null, network_rx_bps: null, network_tx_bps: null, psi: null, net: null,
    },
    units: body.units && typeof body.units === "object" ? body.units : null,
    history: null, processing: null,
  };
}

function qUnits(res) {
  const units = res && res.units;
  if (Array.isArray(units)) return units.map((u) => (u && typeof u === "object" ? { ...u } : { name: String(u) }));
  if (units && typeof units === "object") return Object.entries(units).map(([name, u]) => ({ name, ...(u || {}) }));
  return [];
}

function qPairs(obj) {
  if (!obj || typeof obj !== "object") return '<span class="dim">–</span>';
  const bits = [];
  for (const [k, v] of Object.entries(obj)) {
    if (v !== null && typeof v === "object") continue;
    const meta = Q_PROC[k];
    const label = meta ? `${meta[0]} (${meta[1]})` : k;
    const val = v == null ? qUnknown : typeof v === "number" ? qnum(v, 2) : esc(v);
    bits.push(`<span class="mono">${esc(label)}</span>=${val}`);
  }
  return bits.join(" · ") || '<span class="dim">(bez skalárov)</span>';
}

function qPsiText(p) {
  if (p == null) return qUnknown;
  if (typeof p === "number") return `${qnum(p, 1)} %`;
  if (typeof p !== "object") return qUnknown;
  const some = p.some && typeof p.some === "object" ? p.some : p;
  const a10 = qn(some.avg10), a60 = qn(some.avg60);
  if (a10 == null && a60 == null) return qUnknown;
  return `${qnum(a10, 2)} % / ${qnum(a60, 2)} % <span class="dim">(10/60 s)</span>`;
}

function renderQualityResources(d, m) {
  const el = $("#qres");
  if (!el) return;
  const res = (m.resources && typeof m.resources === "object") ? m.resources : qualityHostFallback(d);
  if (!res) {
    el.innerHTML = '<p class="note">Prostredie nie je dostupné: <span class="mono">d.quality.resources</span> chýba a <span class="mono">--host-status</span> nie je nakonfigurovaný.</p>';
    return;
  }
  const host = res.host && typeof res.host === "object" ? res.host : {};
  const memTotal = qn(host.memory_total_mb) ?? qn(host.mem_total_mb);
  let memUsed = qn(host.memory_mb);
  if (memUsed == null && memTotal != null && qn(host.mem_available_mb) != null) memUsed = Math.max(0, memTotal - host.mem_available_mb);
  const peak = qn(host.memory_peak_mb);
  const swap = qn(host.swap_mb) ?? qn(host.swap_used_mb);
  const rx = qn(host.network_rx_bps) ?? qn(host.net && host.net.rx_bytes_per_s);
  const tx = qn(host.network_tx_bps) ?? qn(host.net && host.net.tx_bytes_per_s);
  const load = Array.isArray(host.load) ? host.load.map((v) => qnum(qn(v), 2)).join(", ") : null;
  const kvc = (label, html) => `<div><span>${esc(label)}</span><b>${html}</b></div>`;
  const kv = [
    kvc("Hostname", esc(host.hostname || "–")),
    kvc("CPU", qn(host.cpu_pct) != null ? `${qnum(qn(host.cpu_pct), 1)} %` : qUnknown
      + (qn(host.cpu_count) != null ? ` <span class="dim">· ${qnum(qn(host.cpu_count))} jadier${load ? `, load ${esc(load)}` : ""}</span>` : "")),
    kvc("PSI CPU", qPsiText(host.cpu_psi ?? (host.psi && host.psi.cpu))),
    kvc("PSI pamäť", qPsiText(host.memory_psi ?? (host.psi && host.psi.memory))),
    kvc("RAM", memUsed != null && memTotal != null
      ? `${qnum(memUsed, 1)} / ${qnum(memTotal, 1)} MB${qn(host.mem_used_pct) != null ? ` <span class="dim">(${qnum(qn(host.mem_used_pct), 1)} %)</span>` : ""}`
      : memTotal != null ? `celkom ${qnum(memTotal, 1)} MB <span class="dim">(použité neznáme)</span>` : qUnknown),
    kvc("RAM špička", peak != null ? `${qnum(peak, 1)} MB` : qUnknown),
    kvc("Swap", swap != null ? `${qnum(swap, 1)} MB${qn(host.swap_used_pct) != null ? ` <span class="dim">(${qnum(qn(host.swap_used_pct), 1)} %)</span>` : ""}` : qUnknown),
    kvc("Sieť ↓/↑", rx != null || tx != null ? `${qbytes(rx)}/s · ${qbytes(tx)}/s` : qUnknown),
    kvc("Zdroj prostredia", esc(host.source || "–") + (qn(host.age) != null ? ` <span class="dim">· ${ago(qn(host.age))}</span>` : "")),
  ].join("");
  const disks = Array.isArray(host.disks) && host.disks.length
    ? `<div class="an-scroll" style="margin-top:10px"><table class="tbl"><tr><th>Disk</th><th>Voľné</th><th>Celkom</th><th class="num">Použité</th></tr>${host.disks.map((x) => {
      if (!x || typeof x !== "object") return "";
      return `<tr><td class="mono">${esc(x.path ?? "–")}</td><td class="mono">${x.free_mb == null ? qUnknown : `${qnum(qn(x.free_mb), 1)} MB`}</td>
        <td class="mono">${x.total_mb == null ? qUnknown : `${qnum(qn(x.total_mb), 1)} MB`}</td>
        <td class="num mono">${x.used_pct == null ? qUnknown : `${qnum(qn(x.used_pct), 1)} %`}${x.error ? ` <span class="down">${esc(x.error)}</span>` : ""}</td></tr>`;
    }).join("")}</table></div>` : "";
  const units = qUnits(res);
  const shared = (u) => {
    if (u.shared === true) return true;
    const raw = String(u.label ?? u.name ?? "").replace(/^surebet-server-/, "").split(/[.@]/)[0].toLowerCase();
    return ["shared", "browser", "gateway", "inspector", "scanner"].includes(raw);
  };
  const unitsTable = units.length
    ? `<div class="an-scroll" style="margin-top:12px"><table class="tbl"><tr><th>Jednotka / zdieľané</th><th>Stav</th><th class="num">CPU</th><th class="num">Pamäť</th><th class="num">Špička / limit</th><th class="num">CPU čas</th><th class="num">Úlohy</th><th>Reštarty</th><th>Zdroje</th></tr>${units.map((u) => {
      const srcs = Array.isArray(u.sources) ? u.sources : Array.isArray(u.bookmakers) ? u.bookmakers : null;
      return `<tr><td class="mono">${esc(u.label ?? u.name ?? "–")}${shared(u) ? ' <span class="tag rs">zdieľané</span>' : ""}${u.name && u.label && u.name !== u.label ? `<div class="dim">${esc(u.name)}</div>` : ""}</td>
        <td>${esc(u.active ?? "–")} ${u.sub ? `<span class="dim">${esc(u.sub)}</span>` : ""}</td>
        <td class="num mono">${qn(u.cpu_pct) != null ? `${qnum(qn(u.cpu_pct), 1)} %` : "–"}</td>
        <td class="num mono">${qn(u.memory_mb) != null ? `${qnum(qn(u.memory_mb), 1)} MB` : "–"}</td>
        <td class="num mono">${qn(u.memory_peak_mb) != null ? `${qnum(qn(u.memory_peak_mb), 1)}` : "–"} / ${qn(u.memory_max_mb) != null ? qnum(qn(u.memory_max_mb), 1) : "–"} MB</td>
        <td class="num mono">${qn(u.cpu_seconds) != null ? `${qnum(qn(u.cpu_seconds), 1)} s` : "–"}</td>
        <td class="num mono">${qnum(qn(u.tasks))}</td>
        <td class="mono">${qnum(qn(u.restarts))}</td>
        <td class="dim">${srcs && srcs.length ? esc(srcs.join(", ")) : "–"}</td></tr>`;
    }).join("")}</table></div>`
    : '<p class="note" style="margin-top:10px">Jednotky hosta nie sú dostupné.</p>';
  let histTable = "";
  if (res.history && typeof res.history === "object") {
    const entries = Array.isArray(res.history) ? res.history.map((v, i) => [String(i), v]) : Object.entries(res.history);
    const rows = entries.filter(([, v]) => v && typeof v === "object")
      .map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td>${qPairs(v)}</td></tr>`).join("");
    if (rows) histTable = `<div class="col-title" style="margin-top:12px">História (per stávkovka)</div>
      <div class="an-scroll"><table class="tbl"><tr><th>Kanál</th><th>Polia</th></tr>${rows}</table></div>`;
  }
  let procTable = "";
  if (res.processing && typeof res.processing === "object") {
    const nested = Object.values(res.processing).some((v) => v && typeof v === "object");
    const entries = nested ? Object.entries(res.processing).filter(([, v]) => v && typeof v === "object") : [["spolu", res.processing]];
    const rows = entries.map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td>${qPairs(v)}</td></tr>`).join("");
    if (rows) procTable = `<div class="col-title" style="margin-top:12px">Spracovanie</div>
      <div class="an-scroll"><table class="tbl"><tr><th>Kanál / fáza</th><th>Polia</th></tr>${rows}</table></div>`;
  }
  const alerts = Array.isArray(host.alerts) && host.alerts.length
    ? `<div class="banner warn" style="margin-top:10px">${esc(host.alerts.join(" · "))}</div>` : "";
  const error = host.error ? `<div class="banner bad" style="margin-top:10px">${esc(host.error)}</div>` : "";
  el.innerHTML = `${error}${alerts}<div class="kv">${kv}</div>${disks}${unitsTable}${histTable}${procTable}`;
}

function qChart(title, series, opts = {}) {
  series = (series || []).filter((s) => s && Array.isArray(s.points) && s.points.some((p) => typeof p[1] === "number"));
  if (!series.length) return "";
  const times = [...new Set(series.flatMap((s) => s.points.map((p) => p[0])))].filter((t) => typeof t === "number").sort((a, b) => a - b);
  if (!times.length) return "";
  const end = times[times.length - 1];
  const started = qn(opts.startedAt);
  const start = Math.max(started == null ? times[0] : started, end - (opts.window || 60) * 60);
  const span = end - start || 1;
  const vals = series.flatMap((s) => s.points.map((p) => p[1])).filter((v) => typeof v === "number");
  const dataMax = vals.length ? Math.max(...vals) : 0;
  const ymax = opts.max != null ? opts.max : dataMax > 0 ? dataMax * 1.1 : 1;
  const W = 720, H = opts.height || 140, L = 48, R = 8, T = 8, B = 18;
  const x = (t) => L + (t - start) / span * (W - L - R);
  const y = (v) => T + (1 - Math.min(v, ymax) / ymax) * (H - T - B);
  const deltas = times.slice(1).map((t, i) => t - times[i]).filter((d) => d > 0).sort((a, b) => a - b);
  const med = deltas.length ? deltas[Math.floor(deltas.length / 2)] : 0;
  const gapLimit = opts.gapLimit ?? Math.max(med * 2.5, 30);
  const paths = series.map((s, i) => {
    const color = Q_PALETTE[i % Q_PALETTE.length];
    let d = "", pen = false, last = null;
    for (const [t, v] of s.points) {
      if (typeof v !== "number" || !Number.isFinite(v)) { pen = false; last = null; continue; }
      if (last != null && t - last > gapLimit) pen = false;
      d += `${pen ? "L" : "M"}${x(t).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
      last = t;
    }
    return d ? `<path d="${d}" fill="none" stroke="${color}" stroke-width="1.7" stroke-linejoin="round"/>` : "";
  }).join("");
  const dots = vals.length <= 800 ? series.map((s, i) => s.points.filter((p) => typeof p[1] === "number")
    .map(([t, v]) => `<circle cx="${x(t).toFixed(1)}" cy="${y(v).toFixed(1)}" r="1.6" fill="${Q_PALETTE[i % Q_PALETTE.length]}"/>`).join("")).join("") : "";
  const ticks = [0, 0.5, 1].map((f) => {
    const v = ymax * f;
    return `<line x1="${L}" x2="${W - R}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="#222a37" stroke-width="1"/>
      <text x="${L - 4}" y="${(y(v) + 3).toFixed(1)}" text-anchor="end" fill="#5d6676" font-size="9" font-family="ui-monospace,monospace">${esc(opts.fmt ? opts.fmt(v) : qnum(v, 1))}</text>`;
  }).join("");
  const legend = series.map((s, i) =>
    `<span><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${Q_PALETTE[i % Q_PALETTE.length]};margin-right:4px"></i>${esc(s.name)}</span>`).join("");
  return `<div style="min-width:0"><div class="col-title">${esc(title)}</div>
    <div style="display:flex;flex-wrap:wrap;gap:2px 10px;font-size:10.5px;color:var(--muted);margin:2px 0">${legend}</div>
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="${esc(title)}">
      ${ticks}${paths}${dots}
      <text x="${L}" y="${H - 4}" fill="#5d6676" font-size="9" font-family="ui-monospace,monospace">${esc(fmtT(start))}</text>
      <text x="${W - R}" y="${H - 4}" text-anchor="end" fill="#5d6676" font-size="9" font-family="ui-monospace,monospace">${esc(fmtT(end))}</text>
    </svg></div>`;
}

function renderQualityHistory(m) {
  const el = $("#qhist");
  if (!el) return;
  const win = S.quality.win;
  let hist = S.quality.hist;
  let note = "";
  if ((!hist || !Array.isArray(hist.points) || !hist.points.length) && m && m.history && Array.isArray(m.history.points)) {
    hist = m.history;
    note = `<div class="banner warn">História z <span class="mono">/api/quality/history</span> nie je dostupná${S.quality.histErr ? ` (${esc(S.quality.histErr)})` : ""}; zobrazená história z <span class="mono">d.quality</span> v /api/ops.</div>`;
  }
  if (!hist) {
    if (S.quality.histLoading) el.innerHTML = '<div class="feed-foot">Načítavam históriu…</div>';
    else if (S.quality.histLegacy) el.innerHTML = `<p class="note">História kvality nie je dostupná: ${S.quality.data && S.quality.data.quality
      ? '<span class="mono">/api/quality/history</span> neodpovedá (404).'
      : 'tento server neposkytuje <span class="mono">/api/quality/history</span> ani <span class="mono">d.quality</span> (staršia verzia inšpektora).'}
      Aktuálny prehľad je odvodený z <span class="mono">/api/ops</span>.</p>`;
    else if (S.quality.histErr) el.innerHTML = `<div class="banner warn">Históriu kvality sa nepodarilo načítať: ${esc(S.quality.histErr)}</div>`;
    else el.innerHTML = '<p class="note">História kvality nie je dostupná.</p>';
    return;
  }
  const pts = (Array.isArray(hist.points) ? hist.points : [])
    .filter((p) => p && typeof p.at === "number").sort((a, b) => a.at - b.at);
  if (!pts.length) {
    el.innerHTML = `${note}<p class="note">História pre okno ${win} min je prázdna (server ešte nemá vzorky).</p>`;
    return;
  }
  const ats = pts.map((p) => p.at);
  const deltas = ats.slice(1).map((t, i) => t - ats[i]).filter((d) => d > 0).sort((a, b) => a - b);
  const step = qn(hist.step_sec) || (deltas.length ? deltas[Math.floor(deltas.length / 2)] : 0);
  const gapLimit = Math.max(step * 1.5, 30);
  const gaps = deltas.filter((d) => d > gapLimit).length;
  const last = ats[ats.length - 1];
  const indexed = pts.map((p) => {
    const map = new Map();
    for (const r of (Array.isArray(p.rows) ? p.rows : [])) {
      const k = qRowKey(r);
      if (!map.has(k)) map.set(k, r);
    }
    return { at: p.at, map };
  });
  const series = (pick) => {
    const names = new Map();
    for (const p of pts) for (const r of (Array.isArray(p.rows) ? p.rows : [])) {
      const k = qRowKey(r);
      if (!names.has(k)) names.set(k, qRowLabel(r));
    }
    return [...names.keys()].map((k) => ({ name: names.get(k), points: indexed.map((x) => {
      const row = x.map.get(k);
      return [x.at, row ? pick(row) : null];
    }) })).filter((s) => s.points.some((p) => typeof p[1] === "number"));
  };
  const charts = [
    qChart("Tempo – pozorované požiadavky/s", series((r) => qn(r.observed_rps)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("Konfigurované tempo – aktuálne RPS", series((r) => qn(r.current_rps)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("Pokrytie – úplné %", series((r) => qn(r.complete_pct)), { window: win, gapLimit, startedAt: hist.started_at, max: 100, fmt: (v) => `${qnum(v, 0)} %` }),
    qChart("Expirované kurzy %", series((r) => qn(r.expired_pct)), { window: win, gapLimit, startedAt: hist.started_at, max: 100, fmt: (v) => `${qnum(v, 0)} %` }),
    qChart("Čerstvosť výberov p50 (s)", series((r) => qn(r.p50)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("Čerstvosť výberov p95 (s)", series((r) => qn(r.p95)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("Zmeny ceny / min", series((r) => qn(r.changes)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("Fronta – po lehote", series((r) => qn(r.overdue)), { window: win, gapLimit, startedAt: hist.started_at }),
    qChart("CPU hosta %", [{ name: "CPU", points: pts.map((p) => [p.at, qn(p.resources && p.resources.cpu_pct)]) }],
      { window: win, gapLimit, startedAt: hist.started_at, max: 100, fmt: (v) => `${qnum(v, 0)} %` }),
    qChart("Pamäť hosta (MB)", [{ name: "RAM", points: pts.map((p) => [p.at, qn(p.resources && p.resources.memory_mb)]) }],
      { window: win, gapLimit, startedAt: hist.started_at }),
  ].filter(Boolean);
  const samples = qn(hist.samples), expected = qn(hist.expected);
  const coverage = qAny(samples, expected)
    ? ` · vzorky ${qnum(samples)}/${qnum(expected)}${samples != null && expected != null && expected >= samples ? ` (chýba ${qnum(expected - samples)})` : ""}`
    : "";
  const head = `<p class="note" style="margin:0 0 8px">${pts.length} bodov · ${gaps
    ? `<b class="warn">${gaps} medzier v histórii</b> (najdlhšia ${ago(Math.max(...deltas))})` : "bez medzier"}
    · krok ${esc(qnum(step))} s${coverage} · od ${esc(fmtFull(hist.started_at))} · posledná ${esc(fmtFull(last))}.
    Čiary sa cez medzery nespájajú; chýbajúca hodnota prerušuje sériu.</p>`;
  el.innerHTML = `${note}${head}${charts.length
    ? `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px">${charts.join("")}</div>`
    : '<p class="note">História neobsahuje merateľné hodnoty pre tento výber.</p>'}`;
}

function renderBooksView() {
  if (S.route.view !== "books") return;
  if (!$("#booklist")) $("#app").innerHTML = `<div class="ws">${sourcesSubnavHtml("books")}<div class="arb"><div class="arb-in"><div class="card"><h3>Stávkovky</h3><p class="note" style="margin:0">
    <b>Prijaté</b> = čo dashboard naozaj má (zjednotené cez všetky prúdy). <b>Úplnosť ponuky stávkovky sa neoveruje</b>: pri prúde je len zhoda s rozsahom,
    ktorý sám deklaroval. Rodina pre arbitráž platí len z registra, <span class="mono">--family</span> alebo súboru producentov; deklarácia servera sa len zobrazuje.</p></div>
    <div class="card card-flush"><div class="an-scroll" id="booklist-wrap"><table class="tbl" id="booklist"></table></div></div></div></div></div>`;
  const el = $("#booklist");
  if (!el) return;
  const wrap = $("#booklist-wrap");
  const prevScrollLeft = wrap ? wrap.scrollLeft : 0;
  const openDetails = new Set();
  if (typeof el.querySelectorAll === "function") {
    for (const d of el.querySelectorAll("details[open]")) {
      const k = d.getAttribute?.("data-bk-details") ?? d.dataset?.bkDetails;
      if (k) openDetails.add(k);
    }
  }
  const rows = S.books.map((b) => {
    const c = b.coverage || {}, f = b.family_info || {};
    const claims = Object.entries(f.claims || {}).map(([k, v]) => `${v} (${FAM_ORIGIN[k] || k})`).join(", ");
    const fam = f.problem ? `<span class="tag bad">${f.problem === "conflict" ? "konflikt" : "neoverená"}</span>` : `<b>${esc(f.family || b.family)}</b>`;
    const srcs = b.sources.map((s) => `<div><i class="dot ${s.available ? "ok" : "partial"}"></i> <span class="mono">${esc(s.source)}</span>
      <span class="dim">${s.kind === "push" ? "push" : "pull"} · ${s.fixtures} z. · ${esc(OFFERING[s.offering.state] || s.offering.state)}</span></div>`).join("");
    return `<tr><td><a href="#/b/${enc(b.bookmaker)}"><b>${esc(b.name)}</b></a><div class="dim mono">${esc(b.bookmaker)}</div></td>
      <td><i class="dot ${esc(b.state)}"></i> ${esc(BOOK_STATE[b.state] || b.state)}</td>
      <td>${fam}<div class="dim">${esc(claims || "bez autoritatívneho zdroja")}</div>${f.declared && Object.keys(f.declared).length ? `<div class="dim">deklarované: ${esc(Object.entries(f.declared).map(([k, v]) => `${k}: ${v}`).join(", "))}</div>` : ""}${f.declared_mismatch && f.declared_mismatch.length ? '<div class="down">deklarácia servera nesúhlasí</div>' : ""}</td>
      <td>${srcs || '<span class="dim">žiadny prúd</span>'}</td>
      <td class="num mono">${c.fixtures ?? 0}<div class="dim">${c.live ?? 0} LIVE · ${c.prematch ?? 0} PRE</div></td>
      <td class="num mono">${c.markets ?? 0}<div class="dim">z iných prúdov ${c.markets_from_other_streams ?? 0}</div></td>
      <td class="num mono">${(c.excluded_fixtures ?? 0)} / ${(c.markets_excluded ?? 0)}<div class="dim">viac prúdov ${c.multi_stream ?? 0}</div></td>
      <td><a class="btn" href="#/odds/${enc(b.bookmaker)}">Kurzy</a></td></tr>`;
  }).join("");
  const html = `<tr><th>Stávkovka</th><th>Stav</th><th>Rodina (arbitráž)</th><th>Prúdy · rozsah zdroja</th><th class="num">Zápasy</th><th class="num">Trhy</th><th class="num">Vyradené z./trhy</th><th></th></tr>${rows ||
    '<tr><td colspan="8" class="note">Žiadna stávkovka – pripojte server alebo export.</td></tr>'}`;
  if (el.innerHTML !== html) {
    el.innerHTML = html;
    if (openDetails.size && typeof el.querySelectorAll === "function") {
      for (const d of el.querySelectorAll("details[data-bk-details]")) {
        const k = d.getAttribute?.("data-bk-details") ?? d.dataset?.bkDetails;
        if (k && openDetails.has(k)) d.open = true;
      }
    }
    if (wrap && prevScrollLeft) wrap.scrollLeft = prevScrollLeft;
  }
}

function syncOddsBookSelect() {
  const sel = $("#oddsbk");
  if (!sel) return;
  const bk = S.route.bk;
  const opts = (bk ? "" : "<option>–</option>")
    + S.books.map((b) => `<option value="${esc(b.bookmaker)}"${b.bookmaker === bk ? " selected" : ""}>${esc(b.name)}</option>`).join("");
  if (sel.innerHTML !== opts) sel.innerHTML = opts;
}

function renderOddsShell() {
  const bk = S.route.bk;
  if (S.odds.bk !== bk) S.odds = { bk, q: "", list: null, total: 0, res: null, resMissing: false };
  const opts = S.books.map((b) => `<option value="${esc(b.bookmaker)}"${b.bookmaker === bk ? " selected" : ""}>${esc(b.name)}</option>`).join("");
  $("#app").innerHTML = `<section class="ws">${sourcesSubnavHtml("odds")}<div class="ws-bar"><h1>Zjednotené kurzy</h1>
      <select class="sel" id="oddsbk">${bk ? "" : "<option>–</option>"}${opts}</select>
      ${bk ? `<span class="chip mono">${esc(bk)}</span>` : ""}
      <label class="search" style="max-width:340px">${I.search}<input id="oddsq" placeholder="Hľadať zápas, tím, súťaž, ID…" autocomplete="off"></label>
      <span class="muted" id="oddscount"></span><span class="spacer"></span>
      <span class="note">trh vyberá najčerstvejší dostupný prúd; priorita servera rozhoduje len pri rovnakom čase</span></div>
    <div class="cols odds"><aside class="col"><div class="scroll"><div id="oddslist"><div class="feed-foot">Načítavam…</div></div></div></aside>
      <section class="col"><div class="scroll"><div id="oddsres" class="detail-body"></div></div></section></div></section>`;
  $("#oddsq").value = S.odds.q;
  $("#oddsbk").addEventListener("change", (e) => { location.hash = `#/odds/${enc(e.target.value)}`; });
  let t = null;
  $("#oddsq").addEventListener("input", (e) => { S.odds.q = e.target.value; clearTimeout(t); t = setTimeout(loadOdds, 250); });
  $("#oddslist").addEventListener("click", (e) => {
    const r = e.target.closest("[data-fid]");
    if (r) location.hash = `#/odds/${enc(S.odds.bk)}/${r.dataset.fid.split("/").map(enc).join("/")}`;
  });
  renderOddsRes();
}
async function loadOdds() {
  const r = S.route;
  if (r.view !== "odds" || !r.bk) { const el = $("#oddslist"); if (el) el.innerHTML = '<div class="feed-foot">Vyberte stávkovku.</div>'; return; }
  try {
    const [l, d] = await Promise.all([api(`/api/odds?bk=${enc(r.bk)}&q=${enc(S.odds.q)}&limit=500`),
      r.fid ? api(`/api/resolution?bk=${enc(r.bk)}&fid=${enc(r.fid)}`).catch((e) => (e.status === 404 ? null : Promise.reject(e))) : null]);
    if (S.route.view !== "odds" || S.route.bk !== r.bk) return;
    S.off = l.now - Date.now() / 1000;
    S.odds.list = l.events; S.odds.total = l.total;
    S.odds.res = d; S.odds.resMissing = !!r.fid && !d;
    renderOddsList(); renderOddsRes();
  } catch (e) {
    const el = $("#oddslist"); if (el) el.innerHTML = `<div class="banner bad">Kurzy sa nepodarilo načítať: ${esc(e.message)}</div>`;
  }
}
function renderOddsList() {
  const el = $("#oddslist");
  if (!el || !S.odds.list) return;
  $("#oddscount").textContent = `${S.odds.list.length} z ${S.odds.total}`;
  const html = S.odds.list.map((x) => `<div class="ev${x.id === S.route.fid ? " on" : ""}" data-fid="${esc(x.id)}" style="padding-left:10px">
    <div class="ev-t">${x.live ? '<span class="live-b">LIVE</span>' : esc(fmtDate(x.start))}</div>
    <div style="min-width:0"><div class="ev-n">${esc(x.name || `${x.home} – ${x.away}`)}</div><div class="ev-s">${esc(sportName(x.sport))} · ${esc(x.comp || "")}</div></div>
    <div class="ev-r"><span>${x.markets} trhov</span><span>${x.streams.length > 1 ? `${x.available_streams}/${x.streams.length} prúdov` : ""}${x.reason ? ` <span class="tag bad">${esc(x.reason)}</span>` : ""}</span></div></div>`).join("")
    || '<div class="feed-foot">Žiadny zápas.</div>';
  if (el.innerHTML !== html) el.innerHTML = html;
}
function renderOddsRes() {
  const el = $("#oddsres");
  if (!el) return;
  const d = S.odds.res;
  if (!S.route.fid) { el.innerHTML = '<div class="note">Vyberte zápas. Detail ukáže, z ktorého servera pochádza každý trh a prečo boli iné kópie vyradené.</div>'; return; }
  if (S.odds.resMissing) { el.innerHTML = '<div class="banner warn">Zápas už v žiadnom prúde nie je.</div>'; return; }
  if (!d) { el.innerHTML = '<div class="feed-foot">Načítavam…</div>'; return; }
  const multi = d.carriers.length > 1;
  const carriers = d.carriers.map((c) => `<tr><td class="mono">${c.stream === d.header ? "<b>" : ""}${esc(c.stream)}${c.stream === d.header ? "</b> <span class=\"tag rs\">hlavička</span>" : ""}</td>
    <td>${c.available ? '<span class="tag ok">dostupný</span>' : `<span class="tag bad">nedostupný</span><div class="dim">${esc(c.why.join(" · "))}</div>`}</td>
    <td>${c.live ? '<span class="live-b">LIVE</span>' : "PRE"}</td><td class="mono">${c.confirmed_at ? agoEl(c.confirmed_at, "") : "–"}</td>
    <td class="num mono">${c.markets}${c.complete ? "" : ' <span class="dim">(neúplný)</span>'}</td><td class="num mono">${c.priority}</td>
    <td><a href="#/b/${enc(d.bookmaker)}/${enc(c.stream)}/${d.id.split("/").map(enc).join("/")}">inšpektor</a></td></tr>`).join("");
  const markets = d.markets.map((m) => `<div class="mk"><div class="mk-h"><span class="name">${esc(m.name)}</span>
      ${m.key ? `<span class="tag ok">${esc(m.key)}</span>` : `<span class="tag stale" title="${esc(m.detail || "")}">${esc(WHY[m.why] ? m.why : m.why || "")}</span>`}
      ${multi ? `<span class="tag${m.stream === d.header ? "" : " rs"}" title="kópie: ${esc(m.copies.join(", "))}">${esc(m.stream)}</span>` : ""}
      <span class="ages">${m.confirmed_at ? agoEl(m.confirmed_at, "potvrdené ") : ""}</span></div>
      <div class="sels">${m.selections.map((x) => `<div class="sel${x.status !== "open" ? " locked" : ""}"><span class="sn">${esc(x.name)}</span><span class="role">${esc(x.role || "")}</span>
        <span class="pr">${x.status !== "open" ? `${I.lock}${esc(STATUS[x.status] || x.status)}` : price(x.price)}</span></div>`).join("")}</div></div>`).join("");
  const excl = d.excluded_markets.map((m) => `<tr><td class="mono">${esc(m.id)}</td><td>${esc(RES_WHY[m.reason] || m.reason)}<div class="dim">${esc(m.detail || "")}</div></td>
    <td class="mono">${esc((m.copies || []).join(", "))}</td></tr>`).join("");
  el.innerHTML = `<div class="hero"><h2>${d.live ? '<span class="live-b">LIVE</span> ' : ""}${esc((d.carriers[0] || {}).name || d.id)}</h2>
      <div class="meta"><span class="mono">${esc(d.bookmaker)} · ${esc(d.id)}</span>${d.header ? `<span>hlavička z <b class="mono">${esc(d.header)}</b></span>` : ""}</div></div>
    ${d.reason ? `<div class="banner bad">${I.warn}<div><b>${esc(RES_WHY[d.reason] || d.reason)}</b> – zápas sa do arbitráže nepoužije.<div class="dim">${esc(d.detail || "")}</div></div></div>` : ""}
    ${d.fixture_rejection ? `<div class="banner warn">${I.warn}<div>${esc(FIXTURE_WHY[d.fixture_rejection] || d.fixture_rejection)}</div></div>` : ""}
    <div><div class="col-title">Prúdy so zápasom</div><div class="an-scroll"><table class="tbl"><tr><th>Prúd (server/inštancia/zdroj)</th><th>Dostupnosť</th><th></th><th>Potvrdené</th><th class="num">Trhy</th><th class="num">Priorita</th><th></th></tr>${carriers}</table></div></div>
    ${excl ? `<div><div class="col-title">Vyradené trhy</div><div class="an-scroll"><table class="tbl"><tr><th>Trh</th><th>Dôvod</th><th>Kópie</th></tr>${excl}</table></div></div>` : ""}
    <div><div class="col-title">Zjednotené trhy (${d.markets.length})</div><div class="grp open"><div class="grp-b" style="border:0">${markets || '<div class="mk note">žiadny trh</div>'}</div></div></div>`;
}

// ------------------------------------------------------------------ pracovná plocha stávkovky

function buildWorkspace(bk) {
  closeStream();
  if (S.feedBk && S.feedBk !== bk) {
    S.feeds[S.feedBk] = { feed: S.feed, epoch: S.feedEpoch, lastQ: S.lastQ, cap: S.feedCap, oldestDone: S.oldestDone, floor: S.floor, ff: S.ff, nav: S.nav, behind: S.behind };
  }
  const c = S.feeds[bk];
  delete S.feeds[bk];
  S.tree = null; S.treeVer = null; S.treeBk = bk;
  S.nav = c ? c.nav : { q: "", mode: "all", removed: true, open: new Set(), limits: {}, init: false };
  S.feed = c ? c.feed : []; S.feedBk = bk; S.feedEpoch = c ? c.epoch : null; S.lastQ = c ? c.lastQ : 0; S.unseen = 0; S.behind = c ? c.behind : false;
  S.feedCap = c ? c.cap : FEED_MAX; S.oldestDone = c ? c.oldestDone : false; S.floor = c ? c.floor : 1;
  S.ff = c ? c.ff : { sport: "", mode: "all", group: "", onlyEv: false };
  S.diag = null; domQ = []; domFull = false;
  $("#app").innerHTML = `<section class="ws">
    ${sourcesSubnavHtml("b")}
    <div class="ws-bar" id="wsbar"></div>
    <div class="cols" id="cols" data-pane="${S.pane}">
      <aside class="col nav">
        <div class="col-head">
          <div class="row"><span class="col-title">Športy a zápasy</span><span class="spacer"></span><span id="navcount" class="muted mono"></span></div>
          <label class="search">${I.search}<input id="navq" placeholder="Hľadať zápas, tím, súťaž, ID…" autocomplete="off"></label>
          <div class="row">
            <div class="seg" id="navmode"><button data-v="all" class="on">Všetko</button><button data-v="prematch">PREMATCH</button><button data-v="live">LIVE</button></div>
            <label class="chk"><input type="checkbox" id="navrem" checked> odstránené</label>
          </div>
        </div>
        <div class="scroll" id="navscroll"><div class="tree" id="tree"><div class="feed-foot">Načítavam zápasy…</div></div></div>
      </aside>
      <section class="col feed">
        <div class="col-head">
          <div class="row"><span class="col-title">Zmeny v reálnom čase</span><span class="spacer"></span>
            <span id="feedrate" class="muted mono"></span>
            <button class="btn" id="feedpause" title="Pozastaviť vykresľovanie (záznamy sa ďalej prijímajú)">${I.pause}Pauza</button></div>
          <div class="row">
            <div class="seg" id="feedmode"><button data-v="all" class="on">Všetko</button><button data-v="prematch">PRE</button><button data-v="live">LIVE</button></div>
            <select class="sel" id="feedgroup" title="Typ zmeny"><option value="">Všetky typy</option><option value="price">Kurzy</option>
              <option value="market">Trhy a výbery</option><option value="event">Zápasy</option><option value="src">Zdroj a spojenie</option></select>
            <select class="sel" id="feedsport" title="Šport"><option value="">Všetky športy</option></select>
            <label class="chk"><input type="checkbox" id="feedev"> len vybraný zápas</label>
          </div>
        </div>
        <div class="scroll" id="feedscroll"><div class="feed-list" id="feed"></div>
          <div class="feed-foot"><button class="btn" id="feedolder">Načítať staršie</button></div></div>
      </section>
      <section class="col detail"><div class="scroll" id="detailscroll"><div id="right"></div></div></section>
    </div></section>`;
  wireWorkspace();
  // obnovené filtre karty: ovládacie prvky musia ukazovať uložený stav
  $("#navq").value = S.nav.q; segSet($("#navmode"), S.nav.mode); $("#navrem").checked = S.nav.removed;
  segSet($("#feedmode"), S.ff.mode); $("#feedgroup").value = S.ff.group; $("#feedev").checked = S.ff.onlyEv;
  renderWsBar();
  renderRightShell();
  loadTree(true);
  startFeed();
}

function renderWsBar() {
  const el = $("#wsbar");
  if (!el) return;
  const b = S.books.find((x) => x.bookmaker === S.route.bk);
  if (!b) {
    el.innerHTML = `<h1>${esc(S.route.bk)}</h1><span class="chip bad">stávkovka nie je zapnutá ani ju nehlási žiadny export</span>`;
    return;
  }
  const srcs = b.sources.map((s) => {
    const cls = s.available ? "ok" : s.reachable === false ? "bad" : "warn";
    const who = s.kind === "push" ? `server ${s.server} · inštancia ${s.instance} · zdroj ${s.native}` : (s.endpoint ? `export ${s.endpoint}` : "");
    const tip = [`stav: ${s.state}`, ...s.reasons, `epocha ${s.epoch || "–"} · seq ${s.seq ?? "–"}`, who].filter(Boolean).join("\n");
    return `<span class="chip ${cls}" title="${esc(tip)}"><i class="dot ${s.available ? "ok" : cls === "bad" ? "unreachable" : "partial"}"></i><b>${esc(s.source)}</b>
      ${s.fixtures} zápasov${s.live ? ` · ${s.live} LIVE` : ""} · ${s.available ? "dostupný" : esc(s.usable ? (s.reasons[s.reasons.length - 1] || "nedostupný") : s.state)}${s.age !== null ? ` · dávka pred ${ago(s.age)}` : ""}</span>`;
  }).join("");
  const right = S.right;
  el.innerHTML = `<h1>${esc(b.name)}</h1>
    <span class="chip${b.family_info && b.family_info.problem ? " bad" : ""}" title="Identita v scanneri / rodina stávkovky">${esc(b.bookmaker)}${familyText(b)}</span>
    <a class="chip" href="#/odds/${enc(b.bookmaker)}" title="Zjednotený pohľad cez všetky servery">zjednotené kurzy</a>
    <span class="chip ${b.enabled ? "" : "warn"}">${b.enabled ? `zapnutá (BOOKMAKERS: ${esc(b.key)})` : "objavená v exporte"}</span>
    ${srcs || `<span class="chip warn"><i class="dot waiting"></i>${esc(BOOK_STATE[b.state] || b.state)}</span>`}
    ${b.endpoint_error ? `<span class="chip bad" title="${esc(b.endpoint_error)}">export: ${esc(b.endpoint_error.slice(0, 60))}</span>` : ""}
    <span class="spacer"></span>
    <div class="seg mswitch" id="mswitch"><button data-v="nav" class="${S.pane === "nav" ? "on" : ""}">Zápasy</button><button data-v="feed" class="${S.pane === "feed" ? "on" : ""}">Zmeny</button><button data-v="detail" class="${S.pane === "detail" ? "on" : ""}">Detail</button></div>
    <div class="seg" id="rightmode"><button data-v="detail" class="${right === "detail" ? "on" : ""}">Zápas</button><button data-v="diag" class="${right === "diag" ? "on" : ""}">Diagnostika</button></div>`;
}

function setPane(p) {
  S.pane = p;
  const c = $("#cols");
  if (c) { c.dataset.pane = p; c.classList.toggle("show-feed", p === "feed"); }
  $$("#mswitch button").forEach((b) => b.classList.toggle("on", b.dataset.v === p));
}

function segSet(seg, v) { $$("button", seg).forEach((b) => b.classList.toggle("on", b.dataset.v === v)); }

function wireWorkspace() {
  $("#wsbar").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.parentElement.id === "mswitch") setPane(b.dataset.v);
    if (b.parentElement.id === "rightmode") {
      S.right = b.dataset.v;
      segSet(b.parentElement, S.right);
      if (window.innerWidth <= 1180) setPane("detail");
      renderRightShell();
      if (S.right === "diag") loadDiag(); else if (S.route.fid) loadEvent();
    }
  });
  let qT;
  $("#navq").addEventListener("input", (e) => { clearTimeout(qT); qT = setTimeout(() => { S.nav.q = e.target.value.trim(); renderTree(); }, 120); });
  $("#navmode").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.nav.mode = b.dataset.v; segSet(e.currentTarget, S.nav.mode); renderTree(); });
  $("#navrem").addEventListener("change", (e) => { S.nav.removed = e.target.checked; renderTree(); });
  $("#tree").addEventListener("click", (e) => {
    const ev = e.target.closest(".ev");
    if (ev) return go(S.route.bk, ev.dataset.src, ev.dataset.fid);
    const more = e.target.closest("[data-more]");
    if (more) { S.nav.limits[more.dataset.more] = (S.nav.limits[more.dataset.more] || TREE_GROUP_LIMIT) + 500; return renderTree(); }
    const th = e.target.closest(".th");
    if (th) { const k = th.dataset.k; S.nav.open.has(k) ? S.nav.open.delete(k) : S.nav.open.add(k); renderTree(); }
  });
  $("#feedmode").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.ff.mode = b.dataset.v; segSet(e.currentTarget, S.ff.mode); feedFilterChanged(); });
  $("#feedgroup").addEventListener("change", (e) => { S.ff.group = e.target.value; feedFilterChanged(); });
  $("#feedsport").addEventListener("change", (e) => { S.ff.sport = e.target.value; feedFilterChanged(); });
  $("#feedev").addEventListener("change", (e) => { S.ff.onlyEv = e.target.checked; feedFilterChanged(); });
  $("#feedpause").addEventListener("click", () => {
    S.paused = !S.paused;
    $("#feedpause").innerHTML = S.paused ? `${I.play}Pokračovať` : `${I.pause}Pauza`;
    if (!S.paused) backToLive();
  });
  $("#feedolder").addEventListener("click", loadOlder);
  $("#feed").addEventListener("click", (e) => {
    const r = e.target.closest(".fe[data-f]");
    if (r) go(r.dataset.b, r.dataset.s, r.dataset.f);
  });
  $("#feedscroll").addEventListener("scroll", (e) => { if (e.target.scrollTop < 8 && (S.unseen || S.behind) && !S.paused) backToLive(); });
}

// ------------------------------------------------------------------ strom zápasov

async function loadTree(force = false) {
  const bk = S.route.bk;
  if (!bk || S.route.view !== "b") return;
  try {
    const d = await api(`/api/tree?bk=${enc(bk)}${!force && S.treeVer !== null ? `&version=${S.treeVer}` : ""}`);
    if (bk !== S.route.bk) return;
    if (d.same) return;
    S.tree = d.events; S.treeVer = d.version;
    if (!S.nav.init && S.tree.length) {
      S.nav.init = true;
      const sports = new Set(S.tree.map(sportKey));
      if (S.tree.length <= 80) sports.forEach((s) => S.nav.open.add("S:" + s));
      else S.nav.open.add("S:" + sportKey(S.tree[0]));
    }
    renderTree();
    fillSportFilter();
  } catch (e) {
    if ($("#tree") && !S.tree) $("#tree").innerHTML = `<div class="feed-foot">Strom sa nepodarilo načítať (${esc(e.message)}).</div>`;
  }
}
let treeTimer = null;
function scheduleTree() { if (!treeTimer) treeTimer = setTimeout(() => { treeTimer = null; loadTree(); }, 1000); }

const sportKey = (e) => e.sport || "raw:" + e.sport_raw;
function evPass(e) {
  if (S.nav.mode === "live" && !e.live) return false;
  if (S.nav.mode === "prematch" && e.live) return false;
  if (!S.nav.removed && e.removed) return false;
  return true;
}
function evOrder(a, b) {
  return (!!a.removed - !!b.removed) || (b.live - a.live) || ((a.start || 9e12) - (b.start || 9e12)) || a.name.localeCompare(b.name);
}

function evRow(e, ctx) {
  const on = S.route.fid === e.id && S.route.src === e.src;
  const n = now();
  const t = e.live ? '<span class="live-b">LIVE</span>' : e.start ? `${fmtDate(e.start).replace(" ", "<br>")}` : "–";
  const sub = ctx ? `${esc(sportName(e.sport, e.sport_raw))} · ${esc(e.comp)}`
    : e.live ? `${esc(e.score || "")}${e.clock ? ` · ${esc(e.clock)}` : ""}${e.status !== "open" ? ` · ${STATUS[e.status] || e.status}` : ""}`
    : `${e.status !== "open" ? `${STATUS[e.status] || e.status} · ` : ""}${e.start ? fmtFull(e.start) : "bez začiatku"}`;
  const isNew = e.new && n - e.new < 120;
  return `<div class="ev${on ? " on" : ""}${e.removed ? " removed" : ""}" data-src="${esc(e.src)}" data-fid="${esc(e.id)}" title="${esc(`${e.name}\nID ${e.id} · zdroj ${e.src}`)}">
    <span class="ev-t">${t}</span>
    <div style="min-width:0"><div class="ev-n">${esc(e.name)}</div><div class="ev-s">${sub || "&nbsp;"}</div></div>
    <div class="ev-r"><span>${e.markets} tr.</span><span>${isNew ? `<span class="tag new" data-until="${e.new + 120}">NOVÝ</span>` : e.removed ? '<span class="tag gone">odstr.</span>' : `<span class="dim">${esc(e.src)}</span>`}</span></div></div>`;
}

function renderTree() {
  const el = $("#tree");
  if (!el || !S.tree) return;
  const list = S.tree.filter(evPass);
  $("#navcount").textContent = `${list.filter((e) => !e.removed).length} zápasov`;
  if (!S.tree.length) {
    el.innerHTML = `<div class="feed-foot">Zdroj zatiaľ nehlási žiadne zápasy.</div>`;
    return;
  }
  const q = norm(S.nav.q);
  if (q) {
    const hits = list.filter((e) => norm(`${e.name} ${e.home || ""} ${e.away || ""} ${e.comp} ${e.id} ${e.sport_raw} ${sportName(e.sport, e.sport_raw)}`).includes(q)).sort(evOrder);
    el.innerHTML = hits.length
      ? hits.slice(0, SEARCH_LIMIT).map((e) => evRow(e, true)).join("") + (hits.length > SEARCH_LIMIT ? `<div class="feed-foot">a ďalších ${hits.length - SEARCH_LIMIT} – spresni hľadanie</div>` : "")
      : `<div class="feed-foot">Nič sa nenašlo pre „${esc(S.nav.q)}“.</div>`;
    return;
  }
  const sports = new Map();
  for (const e of list) {
    const sk = sportKey(e);
    let sp = sports.get(sk);
    if (!sp) sports.set(sk, (sp = { name: sportName(e.sport, e.sport_raw), comps: new Map(), n: 0, live: 0 }));
    sp.n++; sp.live += e.live && !e.removed ? 1 : 0;
    const ck = e.comp || "(bez súťaže)";
    if (!sp.comps.has(ck)) sp.comps.set(ck, []);
    sp.comps.get(ck).push(e);
  }
  const sel = S.tree.find((e) => e.id === S.route.fid && e.src === S.route.src);
  if (sel) { S.nav.open.add("S:" + sportKey(sel)); S.nav.open.add(`C:${sportKey(sel)}|${sel.comp || "(bez súťaže)"}`); }
  const out = [];
  for (const [sk, sp] of [...sports.entries()].sort((a, b) => b[1].n - a[1].n)) {
    const so = S.nav.open.has("S:" + sk);
    out.push(`<div class="tg"><div class="th${so ? " open" : ""}" data-k="S:${esc(sk)}">${I.car}${esc(sp.name)}<span class="n">${sp.live ? `<span class="lv">${sp.live} LIVE</span>` : ""}${sp.n}</span></div>`);
    if (so) {
      for (const [ck, evs] of [...sp.comps.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
        const key = `C:${sk}|${ck}`;
        const co = S.nav.open.has(key) || sp.comps.size === 1;
        const live = evs.filter((e) => e.live && !e.removed).length;
        out.push(`<div class="th comp${co ? " open" : ""}" data-k="${esc(key)}">${I.car}${esc(ck)}<span class="n">${live ? `<span class="lv">${live} LIVE</span>` : ""}${evs.length}</span></div>`);
        if (co) {
          const lim = S.nav.limits[key] || TREE_GROUP_LIMIT;
          evs.sort(evOrder);
          out.push(evs.slice(0, lim).map((e) => evRow(e, false)).join(""));
          if (evs.length > lim) out.push(`<div class="more"><button data-more="${esc(key)}">Zobraziť ďalších ${Math.min(500, evs.length - lim)} z ${evs.length - lim}</button></div>`);
        }
      }
    }
    out.push("</div>");
  }
  el.innerHTML = out.join("") || `<div class="feed-foot">Filter neponecháva žiadny zápas.</div>`;
}

function markSelected() {
  $$("#tree .ev.on").forEach((x) => x.classList.remove("on"));
  if (S.route.fid) $$("#tree .ev").forEach((x) => { if (x.dataset.fid === S.route.fid && x.dataset.src === S.route.src) x.classList.add("on"); });
  if (S.tree) renderTree();
  if (S.ff.onlyEv) renderFeed();
  else $$("#feed .fe[data-f]").forEach((x) => x.classList.toggle("sel", x.dataset.f === S.route.fid && x.dataset.s === S.route.src));
}

function fillSportFilter() {
  const sel = $("#feedsport");
  if (!sel || !S.tree) return;
  const sports = [...new Set(S.tree.map((e) => e.sport || e.sport_raw))].sort();
  const html = `<option value="">Všetky športy</option>` + sports.map((s) => `<option value="${esc(s)}"${s === S.ff.sport ? " selected" : ""}>${esc(sportName(s, s))}</option>`).join("");
  if (sel.dataset.h !== html) { sel.innerHTML = html; sel.dataset.h = html; }
}

// ------------------------------------------------------------------ kanál zmien

const RESTART_GAP = "Po reštarte môžu v histórii chýbať zmeny.";

function closeStream() { if (S.es) { S.es.close(); S.es = null; } }

async function startFeed() {
  const bk = S.route.bk;
  if (S.feedEpoch) {
    // návrat na kartu: kanál pokračuje od posledného prijatého záznamu, server doplní zmeškané
    S.behind ? backToLive() : renderFeed();
    openStream(bk, S.lastQ);
    return;
  }
  try {
    const d = await api(`/api/feed?bk=${enc(bk)}&limit=300`);
    if (bk !== S.route.bk) return;
    S.feedEpoch = d.epoch;
    S.feed = d.entries;                              // od najnovších
    S.lastQ = d.seq;
    S.floor = d.entries.length ? d.entries[d.entries.length - 1].q : d.seq + 1;
    renderFeed();
    openStream(bk, d.seq);
  } catch (e) {
    setConn("bad", "kanál nedostupný");
    setTimeout(() => { if (S.route.bk === bk && !S.es) startFeed(); }, 3000);
  }
}

function openStream(bk, after) {
  closeStream();
  const es = new EventSource(`/api/stream?bk=${enc(bk)}&epoch=${enc(S.feedEpoch || "")}&after=${after}`);
  S.es = es;
  es.addEventListener("hello", (m) => {
    if (S.es !== es) return;
    const d = JSON.parse(m.data);
    setConn("live", "živý kanál");
    if (d.epoch && d.epoch !== S.feedEpoch) {
      // Po páde alebo zmene súboru neplatia staré poradové čísla.
      if (S.feedEpoch) sysEntry("História má novú epochu. Niektoré zmeny môžu chýbať. Kanál sa načítal odznova.");
      S.feedEpoch = d.epoch;
      S.lastQ = d.after;
      S.feed = S.feed.filter((x) => x.k === "client");
      S.floor = d.after + 1; S.oldestDone = false;
      openStream(bk, d.after);  // ďalšia automatická obnova musí použiť URL s novou epochou
      api(`/api/feed?bk=${enc(bk)}&before=${d.after + 1}&limit=300`).then((f) => {
        if (f.epoch !== S.feedEpoch || bk !== S.route.bk) return;
        S.feed = S.feed.concat(f.entries);
        if (f.entries.length) S.floor = f.entries[f.entries.length - 1].q;
        renderFeed();
      });
      loadTree(true);
      if (S.route.fid) loadEvent();
    }
  });
  es.addEventListener("entries", (m) => {
    if (S.es === es) onEntries(JSON.parse(m.data));
  });
  es.addEventListener("gap", (m) => {
    if (S.es !== es) return;
    const d = JSON.parse(m.data);
    const restart = d.reason === "unclean_restart";
    if (restart && d.oldest === d.after + 1) return sysEntry(RESTART_GAP);
    // prehliadač bol pozadu: kanál preskočí na novšie záznamy; staršie zobrazené by za dierou klamali o súvislosti
    S.feed = S.feed.filter((x) => x.k === "client" || x.q >= d.oldest);
    S.lastQ = Math.max(S.lastQ, d.oldest - 1);
    S.floor = d.oldest; S.oldestDone = false;
    sysEntry(`Kanál preskočil záznamy #${d.after + 1} – #${d.oldest - 1}. ${restart ? RESTART_GAP + " " : ""}Dostupné záznamy nájdete cez „Načítať staršie“.`);
    loadTree(true);
    if (S.route.fid) loadEvent();
  });
  es.onerror = () => { if (S.es === es) setConn("wait", "obnovuje spojenie…"); };
}

function sysEntry(msg) {
  S.feed.unshift({ q: 0, t: now(), k: "client", b: S.route.bk, s: "", x: msg });
  renderFeed();
}

const rateWin = [];
function onEntries(rows) {
  const fresh = rows.filter((r) => r.q > S.lastQ);
  if (!fresh.length) return;
  S.lastQ = fresh[fresh.length - 1].q;
  let touchEv = false, touchTree = false;
  const t = now();
  for (const r of fresh) {
    rateWin.push(t);
    if (r.f && r.f === S.route.fid && r.s === S.route.src) touchEv = true;
    if (r.k.startsWith("event_") || r.k.startsWith("src_") || r.k === "market_new" || r.k === "market_removed") touchTree = true;
  }
  if (touchEv) scheduleEvent();
  if (touchTree) scheduleTree();
  if (S.right === "diag" && fresh.some((r) => r.k.startsWith("src_"))) scheduleDiag();
  const sc = $("#feedscroll");
  if (S.paused || (sc && sc.scrollTop > 8)) {
    // používateľ číta staršie záznamy: zoznam sa nemení (inak by živý tok odrezal práve načítané staršie);
    // po návrate hore sa načíta najnovšia strana z histórie servera
    S.behind = true;
    S.unseen += fresh.filter(feedPass).length;
    showPill();
    return;
  }
  fresh.reverse();
  S.feed = fresh.concat(S.feed);
  if (S.feed.length > S.feedCap) {
    S.feed.length = S.feedCap;
    const real = S.feed.filter((e) => e.q > 0);
    if (real.length) S.floor = Math.max(S.floor, real[real.length - 1].q);
    S.oldestDone = false;
  }
  queueFeed(fresh);
}

// vysoký LIVE tok: DOM sa mení najviac raz za snímku; pri veľkom náskoku (skrytá karta) jedno úplné vykreslenie
let domQ = [], domFull = false, domFrame = 0;
function queueFeed(fresh) {
  if (!domFull) { domQ = fresh.concat(domQ); if (domQ.length > S.feedCap) { domFull = true; domQ = []; } }
  if (!domFrame) domFrame = requestAnimationFrame(() => {
    const full = domFull, q = domQ;
    domFrame = 0; domQ = []; domFull = false;
    full ? renderFeed() : prependFeed(q);
  });
}

function feedPass(e) {
  const f = S.ff;
  const sys = e.k.startsWith("src_") || e.k === "client";
  if (f.group && (K[e.k] || [])[2] !== f.group) return false;
  if (sys) return !f.onlyEv;
  if (f.mode === "live" && !e.l) return false;
  if (f.mode === "prematch" && e.l) return false;
  if (f.sport && e.sp !== f.sport) return false;
  if (f.onlyEv && !(e.f === S.route.fid && e.s === S.route.src)) return false;
  return true;
}

function feRow(e) {
  const [label, cls] = K[e.k] || [e.k, "info"];
  const gap = e.gap_after ? `<span class="tag rs">${RESTART_GAP}</span>` : "";
  const tip = `#${e.q} · prijaté inšpektorom ${fmtFull(e.t)}${e.ot ? `\npozorované zberačom ${fmtFull(e.ot)}` : ""}${e.st ? `\nčas zdroja ${fmtFull(e.st)}` : ""}`;
  if (e.k.startsWith("src_") || e.k === "client") {
    return `<div class="fe sys${cls === "bad" ? " bad" : ""}" title="${esc(tip)}"><span class="fe-t">${fmtT(e.t, true)}</span>
      <div class="fe-main"><span class="fe-k k-${cls}" style="display:inline-flex"><i></i>${label}</span>
      ${gap}${e.s ? `<span class="tag">${esc(e.s)}</span>` : ""} ${esc(e.x || "")}</div></div>`;
  }
  let val = "";
  if (e.k === "price_up" || e.k === "price_down") {
    const d = e.n - e.o;
    val = ` <span class="num">${price(e.o)}</span> → <b class="num ${cls}">${price(e.n)}</b> <span class="num ${cls}">${d > 0 ? "+" : ""}${d.toFixed(2)}</span>`;
  } else if ("o" in e || "n" in e) {
    val = ` ${"o" in e ? `<span class="num">${esc(fmtVal(e.o))}</span> → ` : ""}<b class="num">${esc(fmtVal(e.n))}</b>`;
  }
  const mk = [e.mn, e.sn].filter(Boolean).map(esc).join(" › ");
  const sel = e.f === S.route.fid && e.s === S.route.src ? " sel" : "";
  return `<div class="fe${sel}" data-b="${esc(e.b)}" data-s="${esc(e.s)}" data-f="${esc(e.f)}" title="${esc(tip)}">
    <span class="fe-t">${fmtT(e.t, true)}</span>
    <span class="fe-k k-${cls}"><i></i>${label}</span>
    <div class="fe-main"><div class="fe-ev">${gap}${e.l ? '<span class="live-b">LIVE</span> ' : ""}${esc(e.e || e.f)}
      <span class="ctx">· ${esc(sportName(e.sp, e.sp))}${e.c ? ` · ${esc(e.c)}` : ""}${e.rs ? ' · <span class="tag rs" title="Zmena zistená porovnaním po resynchronizácii – medzikroky nie sú známe">resync</span>' : ""}</span></div>
      <div class="fe-mk">${mk || ""}${val}${e.x ? ` <span class="dim">${esc(e.x)}</span>` : ""}</div></div></div>`;
}

function renderFeed() {
  const el = $("#feed");
  if (!el) return;
  S.unseen = 0;
  hidePill();
  domQ = []; domFull = false;          // S.feed už obsahuje všetko čakajúce
  const rows = S.feed.filter(feedPass);
  el.innerHTML = rows.length ? rows.map(feRow).join("")
    : `<div class="feed-foot">${S.feed.length ? "Filter neponecháva žiadnu zmenu." : "Zatiaľ žiadne zmeny. Kanál zobrazí každú novú zmenu kurzu, trhu, zápasu alebo zdroja."}</div>`;
  const older = $("#feedolder");
  if (older) older.disabled = S.oldestDone || S.feed.length >= FEED_HARD_MAX;
}

function prependFeed(fresh) {
  const el = $("#feed");
  if (!el) return;
  const rows = fresh.filter(feedPass);
  if (!rows.length) return;
  if (!el.querySelector(".fe")) return renderFeed();
  el.insertAdjacentHTML("afterbegin", rows.map(feRow).join(""));
  while (el.childElementCount > S.feedCap) el.lastElementChild.remove();
}

function showPill() {
  let p = $("#feedpill");
  if (!S.unseen) return;
  if (!p) {
    p = document.createElement("button");
    p.id = "feedpill"; p.className = "fe-pill";
    p.addEventListener("click", () => { $("#feedscroll").scrollTop = 0; if (S.paused) $("#feedpause").click(); else backToLive(); });
    $("#feedscroll").prepend(p);
  }
  p.textContent = `${S.unseen} ${S.paused ? "nových počas pauzy" : "nových zmien"} ↑`;
}
function hidePill() { const p = $("#feedpill"); if (p) p.remove(); }

// návrat k živému toku po pauze/čítaní starších: najnovšia strana z histórie (zmeškané sú tam, nie v pamäti prehliadača)
async function backToLive() {
  if (!S.behind) return renderFeed();
  const bk = S.route.bk, epoch = S.feedEpoch;
  S.behind = false;
  const d = await api(`/api/feed?bk=${enc(bk)}&limit=300`);
  if (d.epoch !== epoch || epoch !== S.feedEpoch || bk !== S.route.bk) return;
  S.feed = S.feed.filter((e) => e.k === "client").concat(d.entries);
  S.lastQ = Math.max(S.lastQ, d.seq);
  S.floor = d.entries.length ? d.entries[d.entries.length - 1].q : d.seq + 1;
  S.feedCap = FEED_MAX; S.oldestDone = false;
  const b = $("#feedolder");
  if (b) b.textContent = "Načítať staršie";
  renderFeed();
}

// filtre kanála v tvare /api/feed (zdrojové záznamy nemajú šport ani LIVE, server ich pri týchto filtroch vynechá)
function feedQuery() {
  const f = S.ff, p = [];
  if (f.group) p.push("kinds=" + Object.keys(K).filter((k) => K[k][2] === f.group).join(","));
  if (f.mode !== "all") p.push("live=" + (f.mode === "live" ? 1 : 0));
  if (f.sport) p.push("sp=" + enc(f.sport));
  if (f.onlyEv && S.route.fid) p.push(`fid=${enc(S.route.fid)}&src=${enc(S.route.src)}`);
  return p.join("&");
}

// záznamy pod S.floor boli načítané s filtrom: pri inom filtri by v zozname chýbali ostatné typy
function feedFilterChanged() {
  S.feed = S.feed.filter((e) => e.q === 0 || e.q >= S.floor);
  S.oldestDone = false;
  const b = $("#feedolder");
  if (b) b.textContent = "Načítať staršie";
  renderFeed();
}

async function loadOlder() {
  const bk = S.route.bk, filt = feedQuery();
  const real = S.feed.filter((e) => e.q > 0);
  const before = real.length ? Math.min(real[real.length - 1].q, S.floor) : S.floor;
  const d = await api(`/api/feed?bk=${enc(bk)}&before=${before}&limit=300${filt ? "&" + filt : ""}`);
  if (d.epoch !== S.feedEpoch || bk !== S.route.bk) return;
  if (!d.entries.length) { S.oldestDone = true; $("#feedolder").textContent = filt ? "Staršie záznamy s týmto filtrom server nemá" : "Staršie záznamy server nemá"; }
  S.feedCap = Math.min(FEED_HARD_MAX, Math.max(S.feedCap, S.feed.length + d.entries.length));
  S.feed = S.feed.concat(d.entries).slice(0, S.feedCap);
  if (!filt && d.entries.length) S.floor = d.entries[d.entries.length - 1].q;
  renderFeed();
}

// ------------------------------------------------------------------ detail zápasu

function renderRightShell() {
  const el = $("#right");
  if (!el) return;
  if (S.right === "diag") {
    el.innerHTML = `<div class="detail-body" id="diag"><div class="feed-foot">Načítavam diagnostiku…</div></div>`;
    return;
  }
  if (!S.route.fid) {
    el.innerHTML = `<div class="empty"><h2>Vyber zápas</h2><p>Klikni na zápas v strome vľavo alebo na ľubovoľnú zmenu v kanáli.
      Detail ukáže všetky trhy a kurzy, ich pohyb, vek, stav a prečo (ne)idú do arbitráže.</p></div>`;
    return;
  }
  el.innerHTML = `<div class="detail-body">
    <div id="evhead"><div class="feed-foot">Načítavam zápas…</div></div>
    <div class="mk-tools hidden" id="mktools">
      <label class="search">${I.search}<input id="mkq" placeholder="Hľadať trh, výber, typ, ID…" autocomplete="off" value="${esc(S.mk.q)}"></label>
      <div class="seg" id="mkf"></div>
      <button class="btn" id="mkall" title="Rozbaliť / zbaliť skupiny">±</button>
    </div>
    <div id="mkgroups"></div>
    <div id="lower" class="hidden">
      <div class="subtabs" id="lowtabs"></div>
      <div id="lowbody" style="padding-top:8px"></div>
    </div></div>`;
  let qT;
  $("#mkq").addEventListener("input", (e) => { clearTimeout(qT); qT = setTimeout(() => { S.mk.q = e.target.value.trim(); renderMarkets(); }, 120); });
  $("#mkf").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.mk.f = b.dataset.v; renderMarkets(); });
  $("#mkall").addEventListener("click", () => {
    const keys = $$("#mkgroups .grp").map((g) => g.dataset.g);
    const allClosed = keys.every((k) => S.mk.closed.has(k));
    S.mk.closed = allClosed ? new Set() : new Set(keys);
    renderMarkets();
  });
  $("#mkgroups").addEventListener("click", (e) => {
    const h = e.target.closest(".grp-h");
    if (!h) return;
    const g = h.parentElement.dataset.g;
    S.mk.closed.has(g) ? S.mk.closed.delete(g) : S.mk.closed.add(g);
    h.parentElement.classList.toggle("open");
  });
  $("#lowtabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.lower = b.dataset.v; renderLower(); });
  $("#lowbody").addEventListener("click", (e) => { if (e.target.closest("#evolder")) loadEvOlder(); });
  $("#evhead").addEventListener("click", (e) => {
    const a = e.target.closest("[data-go]");
    if (a) go(S.route.bk, a.dataset.go, S.route.fid);
  });
}

let evTimer = null, evLast = 0, evBusy = false;
function scheduleEvent() {
  if (evTimer) return;
  const wait = Math.max(250, 800 - (Date.now() - evLast));
  evTimer = setTimeout(() => { evTimer = null; loadEvent(); }, wait);
}
async function loadEvent() {
  const { bk, src, fid } = S.route;
  if (!fid || S.right !== "detail" || evBusy) return;
  evBusy = true; evLast = Date.now();
  try {
    const d = await api(`/api/event?bk=${enc(bk)}&src=${enc(src)}&fid=${enc(fid)}`);
    if (fid !== S.route.fid || src !== S.route.src) return;
    S.off = d.now - Date.now() / 1000;
    S.ev = d; S.evMissing = false;
    renderEvent();
  } catch (e) {
    if (e.status === 404 && fid === S.route.fid) {
      S.evMissing = true;
      $("#evhead").innerHTML = `<div class="banner warn">${I.warn}<div>Zápas <span class="mono">${esc(fid)}</span> (zdroj ${esc(src)}) inšpektor nepozná:
        zdroj ho odstránil pred viac než 30 min, zberač bol reštartovaný, alebo odkaz patrí inému behu.</div></div>`;
      $("#mktools").classList.add("hidden"); $("#mkgroups").innerHTML = ""; $("#lower").classList.add("hidden");
    }
  } finally { evBusy = false; }
}

function linkBlock(l) {
  if (l.url && l.kind === "source") return `<a class="btn primary" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${I.ext}Otvoriť u stávkovky</a><span class="note">${esc(l.note)}</span>`;
  if (l.url) return `<a class="btn" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${I.ext}Hlavná stránka stávkovky</a><span class="note">${esc(l.note)}</span>`;
  return `<button class="btn" disabled>${I.ext}Odkaz nie je k dispozícii</button><span class="note">${esc(l.note)}</span>`;
}

function renderEvent() {
  const d = S.ev;
  if (!d) return;
  const n = now();
  const ss = d.source_state;
  const banners = [];
  if (d.removed_at) banners.push(`<div class="banner bad">${I.warn}<div>Zdroj zápas odstránil ${agoEl(d.removed_at)}${d.removed_why ? ` (${esc(d.removed_why)})` : ""}. Zobrazený je posledný známy stav – kurzy nie sú aktívne.</div></div>`);
  if (ss && !ss.usable) banners.push(`<div class="banner bad">${I.warn}<div>Zdroj <b>${esc(d.source)}</b> je nepoužiteľný (${esc(ss.state)}${ss.reasons.length ? ": " + esc(ss.reasons.join("; ")) : ""}). Kurzy nie sú potvrdené a do arbitráže nejdú.</div></div>`);
  if (!ss && !d.removed_at) banners.push(`<div class="banner warn">${I.warn}<div>Store inšpektora zdroj momentálne nepozná (resynchronizácia alebo reštart zberača).</div></div>`);
  if (d.fixture_rejection && !d.removed_at) banners.push(`<div class="banner warn">${I.warn}<div>Zápas nejde do arbitráže: ${esc(FIXTURE_WHY[d.fixture_rejection] || d.fixture_rejection)}.</div></div>`);
  const also = d.also_in.length ? `<span class="note">Aj v zdroji: ${d.also_in.map((s) => `<a href="javascript:void 0" data-go="${esc(s)}">${esc(s)}</a>`).join(", ")}</span>` : "";
  $("#evhead").innerHTML = `<div class="hero">
      <div class="meta">${d.live ? '<span class="live-b">LIVE</span>' : '<span class="tag">PREMATCH</span>'}
        <span>${esc(sportName(d.sport, d.sport_raw))}</span><span>·</span><span>${esc(d.competition || "bez súťaže")}</span>
        ${d.status !== "open" ? `<span class="tag lock">zápas ${esc(STATUS[d.status] || d.status)}</span>` : ""}
        ${d.first_seen && n - d.first_seen < d.new_sec ? `<span class="tag new" data-until="${d.first_seen + d.new_sec}">NOVÝ</span>` : ""}</div>
      <h2>${esc(d.home && d.away ? `${d.home} – ${d.away}` : d.name)}</h2>
      <div class="meta">${d.score ? `<span class="score">${esc(d.score)}</span>` : ""}${d.clock ? `<span class="mono">${esc(d.clock)}</span>` : ""}
        <span>začiatok ${esc(fmtFull(d.start))}</span></div>
      <div class="acts">${linkBlock(d.link)}${also}</div></div>
    ${banners.join("")}
    <div class="kv">
      <div><span>Stávkovka</span><b>${esc(d.bookmaker)}</b></div>
      <div><span>Zdroj</span><b>${esc(d.source)}</b></div>
      <div><span>ID zápasu</span><b>${esc(d.id)}</b></div>
      <div><span>Súťaž ID</span><b>${esc(d.competition_id || "–")}</b></div>
      <div><span>Šport zdroja</span><b>${esc(d.sport_raw)}</b></div>
      <div><span>Potvrdené zberačom</span><b>${agoEl(d.confirmed_at)} · max ${esc(d.max_age)}s</b></div>
      <div><span>Obsah pozorovaný</span><b>${d.observed_at ? agoEl(d.observed_at) : "–"}</b></div>
      <div><span>Čas zdroja</span><b>${d.source_ts ? esc(fmtFull(d.source_ts)) : "zdroj neuvádza"}</b></div>
      <div><span>Prijaté inšpektorom</span><b>${agoEl(d.received_at)}</b></div>
      <div><span>Trhy</span><b>${d.markets.length}${d.declared_markets !== null ? ` / ${d.declared_markets} hlásených` : ""}${d.complete ? "" : " · len prehľad"}</b></div>
    </div>`;
  $("#mktools").classList.remove("hidden");
  $("#lower").classList.remove("hidden");
  renderMarkets();
  renderLower();
}

function mkState(m, n) {
  return {
    locked: m.status !== "open",
    stale: n > m.expires,
    isNew: m.new_at && n - m.new_at < S.ev.new_sec,
    arb: !!m.key,
  };
}

const MK_FILTERS = [["all", "Všetky"], ["arb", "Do arbitráže"], ["out", "Vyradené"], ["lock", "Pozastavené"], ["new", "Nové"], ["gone", "Odstránené"]];

function renderMarkets() {
  const d = S.ev;
  if (!d) return;
  const n = now();
  const q = norm(S.mk.q);
  const match = (m) => !q || norm(`${m.name} ${m.type_id || ""} ${m.id} ${m.key || ""} ${(m.selections || []).map((s) => s.name).join(" ")}`).includes(q);
  const counts = { all: d.markets.length, arb: 0, out: 0, lock: 0, new: 0, gone: d.gone.length };
  for (const m of d.markets) {
    const st = mkState(m, n);
    counts[st.arb ? "arb" : "out"]++;
    if (st.locked) counts.lock++;
    if (st.isNew) counts.new++;
  }
  $("#mkf").innerHTML = MK_FILTERS.map(([v, l]) => `<button data-v="${v}" class="${S.mk.f === v ? "on" : ""}">${l} <span class="dim">${counts[v]}</span></button>`).join("");
  const pass = (m) => {
    const st = mkState(m, n);
    return match(m) && (S.mk.f === "all" || (S.mk.f === "arb" && st.arb) || (S.mk.f === "out" && !st.arb) || (S.mk.f === "lock" && st.locked) || (S.mk.f === "new" && st.isNew));
  };
  const groups = new Map();
  if (S.mk.f !== "gone") {
    for (const m of d.markets) {
      if (!pass(m)) continue;
      const g = m.semantics ? m.semantics.family : "_none";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(m);
    }
  }
  const out = [];
  const order = [...groups.keys()].sort((a, b) => (a === "_none") - (b === "_none") || Object.keys(FAMILIES).indexOf(a) - Object.keys(FAMILIES).indexOf(b));
  for (const g of order) {
    const ms = groups.get(g);
    const title = g === "_none" ? "Bez overeného významu (len zber)" : FAMILIES[g] || g;
    out.push(grp(g, title, ms.length, ms.map((m) => marketCard(m, n)).join("")));
  }
  const gone = d.gone.filter(match);
  if ((S.mk.f === "all" || S.mk.f === "gone") && gone.length) {
    out.push(grp("_gone", "Odstránené trhy (posledných 30 min)", gone.length, gone.map((m) => goneCard(m)).join("")));
  }
  $("#mkgroups").innerHTML = out.join("") || `<div class="feed-foot">${d.markets.length ? "Filter neponecháva žiadny trh." : "Zápas nemá žiadne trhy."}</div>`;
  // ceny na porovnanie pri ďalšom vykreslení (blik pri zmene)
  const key = `${d.source}|${d.id}`;
  const prev = S.prices.get(key) || new Map();
  const cur = new Map();
  for (const m of d.markets) for (const s of m.selections) cur.set(`${m.id}|${s.id}`, s.price);
  if (S.prices.has(key)) {
    for (const el of $$("#mkgroups .sel[data-k]")) {
      const p0 = prev.get(el.dataset.k), p1 = cur.get(el.dataset.k);
      if (p0 && p1 && p0 !== p1) el.classList.add(p1 > p0 ? "flash-up" : "flash-down");
    }
  }
  S.prices = new Map([[key, cur]]);
}

function grp(g, title, n, body) {
  const open = !S.mk.closed.has(g);
  return `<div class="grp${open ? " open" : ""}" data-g="${esc(g)}"><div class="grp-h">${I.car}${esc(title)}<span class="n">${n}</span></div><div class="grp-b">${body}</div></div>`;
}
// zbalená skupina: telo skryté cez CSS triedu
document.head.insertAdjacentHTML("beforeend", "<style>.grp:not(.open) .grp-b{display:none}</style>");

function marketCard(m, n) {
  const st = mkState(m, n);
  const tags = [];
  if (m.status === "suspended") tags.push(`<span class="tag lock" title="Stav hlásený zdrojom">${I.lock} pozastavený (zdroj)</span>`);
  else if (m.status === "closed") tags.push(`<span class="tag gone" title="Stav hlásený zdrojom">uzavretý (zdroj)</span>`);
  if (st.isNew) tags.push(`<span class="tag new" data-until="${m.new_at + S.ev.new_sec}" title="Prvýkrát pozorovaný ${fmtFull(m.new_at)}">NOVÝ</span>`);
  tags.push(`<span class="tag stale stale-only" title="Odvodené: od potvrdenia uplynulo viac než max_age (${m.max_age}s). Nie je to hlásenie zdroja.">neaktuálny (odvodené)</span>`);
  if (m.status_change && n - m.status_change.at < 600) {
    tags.push(`<span class="tag ${m.status === "open" ? "ok" : "lock"}" title="${esc(fmtFull(m.status_change.at))}">${esc(STATUS[m.status_change.from] || m.status_change.from)} → ${esc(STATUS[m.status] || m.status)} ${agoEl(m.status_change.at, "")}</span>`);
  }
  tags.push(m.key ? `<span class="tag ok" title="Kľúč trhu scannera">arbitráž: ${esc(m.key)}</span>`
    : `<span class="tag bad" title="${esc(WHY[m.why] || m.why || "")}">mimo arbitráže: ${esc(m.why || "—")}</span>`);
  const sels = m.selections.map((s) => selTile(m, s, n)).join("") + m.removed_selections.map((s) =>
    `<div class="sel removed" title="Výber odstránený ${esc(fmtFull(s.removed_at))}"><span class="sn">${esc(s.name)}</span><span class="pr">${price(s.price)}</span><span class="ag">odstránený ${agoEl(s.removed_at, "pred ")}</span></div>`).join("");
  const why = m.why ? `<div class="why">${esc(WHY[m.why] || m.why)}${m.detail ? ` – <b>${esc(m.detail)}</b>` : ""}${m.note ? ` · poznámka adaptéra: ${esc(m.note)}` : ""}</div>`
    : m.note ? `<div class="why">poznámka adaptéra: ${esc(m.note)}</div>` : "";
  return `<div class="mk${st.stale ? " stale" : ""}" data-exp="${m.expires}">
    <div class="mk-h"><span class="name">${esc(m.name)}</span>${tags.join("")}
      <span class="ages"><span title="Posledná zmena obsahu trhu (pozorované zberačom)">zmena ${agoEl(m.observed_at)}</span><span title="Posledné potvrdenie platnosti zberačom">potvrdené ${agoEl(m.confirmed_at)}</span></span></div>
    <div class="sels">${sels}</div>${why}</div>`;
}

function selTile(m, s, n) {
  const locked = m.status !== "open" || s.status !== "open";
  const mv = s.move;
  const cls = ["sel"];
  let body;
  if (locked) {
    cls.push("locked");
    const lbl = m.status === "suspended" ? "Pozastavené" : m.status === "closed" ? "Uzavreté" : s.status === "suspended" ? "Zamknuté" : "Uzavreté";
    body = `<span class="pr">${I.lock}${lbl}</span><span class="ag">posledný kurz ${price(s.price)} – neplatí</span>`;
  } else if (s.price === null) {
    body = `<span class="pr dim">—</span><span class="ag">zdroj kurz neponúka</span>`;
  } else {
    body = `<span class="pr">${price(s.price)}</span>`;
    if (mv) {
      const up = mv[1] > mv[0];
      cls.push(up ? "up" : "down");
      if (n - mv[2] > 120) cls.push("old");
      body += `<span class="mv ${up ? "up" : "down"}">${up ? I.up : I.down}${price(mv[0])} → ${price(mv[1])} (${up ? "+" : ""}${(mv[1] - mv[0]).toFixed(2)})</span>
        <span class="ag">zmena ${agoEl(mv[2])}</span>`;
    } else {
      body += `<span class="ag" title="Predchádzajúci kurz nie je známy – inšpektor nezaznamenal zmenu od začiatku sledovania">bez zaznamenanej zmeny</span>`;
    }
  }
  const isNew = s.new_at && n - s.new_at < S.ev.new_sec && !(m.new_at && Math.abs(m.new_at - s.new_at) < 1);
  return `<div class="${cls.join(" ")}" data-k="${esc(m.id + "|" + s.id)}" title="${esc(`${s.name}\nID výberu ${s.id}${s.role ? ` · rola ${s.role}` : ""} · stav ${s.status}`)}">
    <span class="sn">${esc(s.name)}</span>${s.role ? `<span class="role">${esc(s.role)}</span>` : ""}${body}
    ${isNew ? `<span class="tag new newb" data-until="${s.new_at + S.ev.new_sec}">NOVÝ</span>` : ""}</div>`;
}

function goneCard(m) {
  return `<div class="mk removed"><div class="mk-h"><span class="name">${esc(m.name)}</span><span class="tag gone">odstránený</span>
    <span class="ages"><span>odstránený ${agoEl(m.removed_at)}</span></span></div>
    <div class="sels">${m.selections.map((s) => `<div class="sel removed"><span class="sn">${esc(s.name)}</span><span class="pr">${price(s.price)}</span><span class="ag">posledný známy stav</span></div>`).join("")}</div>
    <div class="why">Posledný známy stav pred odstránením – nie je to aktívny kurz. ID ${esc(m.id)}${m.type_id ? ` · typ ${esc(m.type_id)}` : ""}</div></div>`;
}

const EV_HIST = 200;                // najnovších zmien zápasu v detaile (hub.event); staršie na požiadanie
// detail sa obnovuje pri každej zmene: ručne načítané staršie zmeny sa držia zvlášť a pripájajú pod najnovšie
function evHistory(d) {
  const low = d.history.length ? d.history[d.history.length - 1].q : Infinity;
  return d.history.concat(S.evOld.filter((e) => e.q < low));
}
async function loadEvOlder() {
  const { bk, src, fid } = S.route, rows = evHistory(S.ev);
  if (!rows.length) return;
  const d = await api(`/api/feed?bk=${enc(bk)}&fid=${enc(fid)}&src=${enc(src)}&before=${rows[rows.length - 1].q}&limit=${EV_HIST}`);
  if (fid !== S.route.fid || src !== S.route.src) return;
  S.evOld = S.evOld.concat(d.entries);
  if (d.entries.length < EV_HIST) S.evOldDone = true;
  renderLower();
}

const LOWER = [["hist", "Zmeny zápasu"], ["norm", "Normalizácia a arbitráž"], ["ids", "Identita a časy"], ["raw", "Kontrakt (surové)"]];
function renderLower() {
  const d = S.ev;
  if (!d) return;
  $("#lowtabs").innerHTML = LOWER.map(([v, l]) => `<button data-v="${v}" class="${S.lower === v ? "on" : ""}">${l}</button>`).join("");
  const el = $("#lowbody");
  if (S.lower === "hist") {
    const rows = evHistory(d);
    const more = S.evOldDone ? `<div class="feed-foot">Staršie zmeny zápasu server nemá.</div>`
      : rows.length >= EV_HIST ? `<div class="feed-foot"><button class="btn" id="evolder">Načítať staršie zmeny zápasu</button></div>` : "";
    el.innerHTML = rows.length ? `<div class="feed-list">${rows.map(feRow).join("")}</div>${more}`
      : `<div class="feed-foot">V histórii inšpektora sa na zápase nič nezmenilo (prvý stav zo snímky sa nepočíta ako zmena).</div>`;
  } else if (S.lower === "norm") {
    el.innerHTML = `<p class="note">Tri vrstvy: <b>pôvodný trh</b> (ako ho pomenoval zdroj) → <b>normalizovaný význam</b> (Semantics z adaptéra) →
      <b>kľúč a kurzy pre arbitráž</b> (rozhodnutie <span class="mono">bridge.describe</span> v tejto chvíli). Prítomnosť trhu neznamená, že jeho cena a pravidlá vyhodnotenia boli nezávisle overené.</p>
      <table class="tbl"><tr><th>Pôvodný trh</th><th>Normalizovaný význam</th><th>Výbery → roly</th><th>Arbitráž</th></tr>
      ${d.markets.map((m) => `<tr><td>${esc(m.name)}<div class="dim mono">${esc(m.id)}${m.type_id ? ` · ${esc(m.type_id)}` : ""}</div></td>
        <td>${esc(semText(m.semantics))}${m.note ? `<div class="dim">${esc(m.note)}</div>` : ""}</td>
        <td>${m.selections.map((s) => `${esc(s.name)} → <span class="mono">${esc(s.role || "bez roly")}</span>`).join("<br>")}</td>
        <td>${m.key ? `<span class="tag ok">${esc(m.key)}</span><div class="mono">${m.selections.filter((s) => s.offered && s.role).map((s) => `${esc(s.role)} @ ${price(s.price)}`).join("<br>")}</div>`
          : `<span class="tag bad">${esc(m.why || "—")}</span><div class="dim">${esc(WHY[m.why] || "")}${m.detail ? ` – ${esc(m.detail)}` : ""}</div>`}</td></tr>`).join("")}</table>`;
  } else if (S.lower === "ids") {
    el.innerHTML = `<table class="tbl"><tr><th>Trh</th><th>Prenos</th><th>Pozorované</th><th>Čas zdroja</th><th>Potvrdené</th><th class="num">max_age</th><th>Platí do</th></tr>
      ${d.markets.map((m) => `<tr><td>${esc(m.name)}<div class="dim mono">${esc(m.id)}</div></td><td>${esc(m.transport || "–")}</td>
        <td class="mono">${fmtT(m.observed_at, true)}</td><td class="mono">${m.source_ts ? fmtT(m.source_ts, true) : "–"}</td>
        <td class="mono">${fmtT(m.confirmed_at, true)}</td><td class="num mono">${esc(m.max_age)}</td><td class="mono">${fmtT(m.expires)}</td></tr>`).join("")}</table>
      <p class="note">Pozorované = kedy zberač prijal tento obsah; čas zdroja = čas zmeny podľa stávkovky (ak ho uvádza); potvrdené = posledné potvrdenie, že stav platí.
      „Neaktuálny“ je odvodený stav (potvrdené + max_age &lt; teraz), nie hlásenie stávkovky.</p>`;
  } else {
    el.innerHTML = `<p class="note">Zápas presne tak, ako ho zberač poslal v kontrakte <span class="mono">surebet-odds/1</span> (natívne polia v <span class="mono">extra</span>).
      Pôvodné odpovede stávkovky inšpektor nevidí – tie má len adaptér.</p><pre class="json" id="rawjson">Načítavam…</pre>`;
    const { bk, src, fid } = S.route;
    api(`/api/raw?bk=${enc(bk)}&src=${enc(src)}&fid=${enc(fid)}`).then((r) => { const p = $("#rawjson"); if (p) p.textContent = JSON.stringify(r, null, 2); })
      .catch((e) => { const p = $("#rawjson"); if (p) p.textContent = `Nepodarilo sa načítať: ${e.message}`; });
  }
}

// ------------------------------------------------------------------ diagnostika

let diagTimer = null;
function scheduleDiag() { if (!diagTimer) diagTimer = setTimeout(() => { diagTimer = null; loadDiag(); }, 1500); }
async function loadDiag() {
  if (S.right !== "diag" || S.route.view !== "b") return;
  const bk = S.route.bk;
  try {
    const d = await api(`/api/diag?bk=${enc(bk)}`);
    if (bk === S.route.bk && S.right === "diag") { S.diag = d; renderDiag(); }
  } catch (e) {
    const el = $("#diag"); if (el) el.innerHTML = `<div class="banner bad">Diagnostika zlyhala: ${esc(e.message)}</div>`;
  }
}
const stat = (label, v, cls = "") => `<div class="stat ${cls}"><span>${esc(label)}</span><b>${esc(v ?? "–")}</b></div>`;
const counter = (obj, limit = 15) => {
  const rows = Object.entries(obj || {}).sort((a, b) => b[1] - a[1]);
  return rows.length ? `<table class="tbl">${rows.slice(0, limit).map(([k, v]) => `<tr><td>${esc(WHY[k] ? `${k} – ${WHY[k]}` : FIXTURE_WHY[k] ? `${k} – ${FIXTURE_WHY[k]}` : k)}</td><td class="num mono">${v}</td></tr>`).join("")}${rows.length > limit ? `<tr><td class="dim">… ďalších ${rows.length - limit}</td><td></td></tr>` : ""}</table>` : '<span class="dim">žiadne</span>';
};
function renderDiag() {
  const el = $("#diag");
  const d = S.diag;
  if (!el || !d) return;
  const src = d.sources.map((s) => {
    const c = s.collected || {};
    const mk = s.markets || {};
    return `<div class="card"><h3>${esc(s.source)} <span class="tag ${s.usable ? "ok" : "bad"}">${s.usable ? "použiteľný" : esc(s.state)}</span>
      <span class="dim mono" style="font-weight:400;font-size:11px">epocha ${esc(s.epoch)} · seq ${esc(s.seq)}</span></h3>
      ${s.reasons.length ? `<div class="banner bad" style="margin-bottom:8px">${esc(s.reasons.join("; "))}</div>` : ""}
      <div class="dgrid">${stat("Zápasy", c.fixtures)}${stat("LIVE", c.live)}${stat("Trhy", c.markets)}${stat("Výbery", c.selections)}${stat("S kurzom", c.offered)}
        ${stat("S významom", s.classified_markets)}${stat("Bez významu", mk.unclassified, mk.unclassified ? "warn" : "")}${stat("Pozastavené", mk.suspended, mk.suspended ? "warn" : "")}
        ${stat("Uzavreté", mk.closed)}${stat("Neaktuálne", mk.stale, mk.stale ? "bad" : "")}${stat("Odstránené (30 min)", mk.removed_recent)}
        ${stat("Neúplné zápasy", s.partial_fixtures, s.partial_fixtures ? "warn" : "")}${stat("Expirované", s.expired, s.expired ? "bad" : "")}
        ${stat("Potvrdenie medián", s.confirmed_age ? `${s.confirmed_age.median}s` : "–")}${stat("Potvrdenie max", s.confirmed_age ? `${s.confirmed_age.max}s` : "–")}
        ${stat("Duplicitné zápasy", s.duplicate_fixture_count, s.duplicate_fixture_count ? "bad" : "")}
        ${stat("Snímky / resync", `${s.transport.snapshots || 0} / ${s.transport.resyncs || 0}`)}${stat("Medzery", s.transport.gaps || 0, s.transport.gaps ? "bad" : "")}
        ${stat("Delty", s.transport.deltas || 0)}${stat("Nedostupnosť", s.transport.unreachable || 0, s.transport.unreachable ? "warn" : "")}</div>
      ${s.declared ? `<p class="note">Zdroj hlási rozsah: ${esc(JSON.stringify(s.declared))}${s.pending ? ` · čaká: ${esc(JSON.stringify(s.pending))}` : ""}${s.discovery_complete === null ? "" : ` · objavovanie ${s.discovery_complete ? "úplné" : "neúplné"}`}</p>` : ""}
      ${s.problems.length ? `<p><b>Problémy pokrytia</b></p><ul class="plain">${s.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      ${s.duplicate_fixtures.length ? `<p><b>Možné duplicitné zápasy</b> (rovnaký šport, názov a začiatok s rôznym ID)</p><ul class="plain">${s.duplicate_fixtures.map((x) => `<li>${esc(x.key)} – <span class="mono">${esc(x.ids.join(", "))}</span></li>`).join("")}</ul>` : ""}
      ${s.rejects.length ? `<p><b>Odmietnuté dávky / zápasy</b></p><table class="tbl">${s.rejects.map((r) => `<tr><td class="mono">${fmtT(r[0])}</td><td>${esc(r[1])}</td><td>${esc(r[2])}</td></tr>`).join("")}</table>` : ""}
    </div>`;
  }).join("");
  const rep = (r, title) => `<div class="card"><h3>${title} – čo ide do arbitráže</h3>
    <div class="dgrid">${stat("Zápasy", r.fixtures)}${stat("Exportované", r.events)}${stat("Trhy", r.markets)}${stat("Exportované trhy", r.markets_exported)}${stat("Kurzy", r.quotes)}</div>
    <p><b>Vyradené zápasy</b></p>${counter(r.fixture_rejections)}<p><b>Vyradené trhy</b></p>${counter(r.market_rejections)}
    <p><b>Neklasifikované typy trhov</b> (typ | názov | poznámka)</p>${counter(r.unclassified)}
    <p><b>Význam známy, scanner neporovnáva</b></p>${counter(r.unsupported)}
    ${Object.keys(r.unmapped_sports || {}).length ? `<p><b>Nemapované športy</b></p>${counter(r.unmapped_sports)}` : ""}</div>`;
  const r = d.resources, h = r && r.history;
  // retencia: platí limit, ktorý nastane skôr; odhad podľa limitu MB len pri meranej rýchlosti
  const days = h && h.retain_days > 0 ? h.retain_days : null, mbDays = h && h.retain_mb > 0 ? h.mb_limit_days : null;
  const eff = h && (days === null && mbDays === null ? (h.retain_mb > 0 ? "do zaplnenia limitu MB (rýchlosť zatiaľ nemeraná)" : "bez limitu")
    : mbDays !== null && (days === null || mbDays < days) ? `≈ ${mbDays} dní (limit ${h.retain_mb} MB pri ${h.rate_per_sec} zmien/s – skôr ako ${days ?? "∞"} dní)`
    : `${days} dní${h.retain_mb > 0 ? ` (limit ${h.retain_mb} MB vystačí${mbDays !== null ? ` ≈ ${mbDays} dní` : ""})` : ""}`);
  const res = r ? `<div class="card"><h3>Prúd a história tejto stávkovky <span class="dim mono" style="font-weight:400;font-size:11px">${esc(h.path)}</span></h3>
    <div class="dgrid">${stat("Dávky", r.batches)}${stat("Zápasy v dávkach", r.fixtures_in)}${stat("Prijaté MB", (r.bytes_in / 1048576).toFixed(1))}${stat("Spracovanie dávky", r.ingest_ms_avg === null ? "–" : `${r.ingest_ms_avg} ms`)}
      ${stat("Spätný tlak", `${r.backpressure_sec} s`, r.backpressure_sec ? "warn" : "")}${stat("Sledované zápasy", r.tracked_fixtures)}${stat("Záznamy v histórii", h.rows)}${stat("Disk MB", (h.bytes / 1048576).toFixed(1))}
      ${stat("Čaká na zápis", h.pending, h.pending > 10000 ? "warn" : "")}${stat("Zápis dávky", h.flush_ms === null ? "–" : `${h.flush_ms} ms`)}${stat("Zmazané retenciou", h.deleted)}${stat("Z toho limitom MB", h.deleted_by_mb, h.deleted_by_mb ? "warn" : "")}
      ${stat("B na záznam", h.bytes_per_row ?? "–")}${stat("Kompresia JSON", h.json_ratio ? `${h.json_ratio}×` : "–")}${stat("Voľný disk MB", h.disk_free_mb ?? "–", h.paused ? "bad" : "")}${stat("Chýbajúce záznamy", h.missing, h.missing ? "bad" : "")}${stat("RAM procesu (špička)", `${r.process_rss_peak_mb} MB`)}</div>
    ${h.paused ? `<div class="banner bad">${I.warn}<div>Zápis histórie je pozastavený: na disku je menej ako ${h.min_free_mb} MB voľných. Nič sa nemaže; zmeny nad ${h.dropped} sa nezapísali a v histórii sú označené ako medzera.</div></div>` : ""}
    ${h.errors ? `<p class="note">Chyby zápisu: ${h.errors}${h.last_error ? ` – ${esc(h.last_error)}` : ""}</p>` : ""}
    <p class="note">Záznamy #${h.first_q ?? "–"} – #${h.last_q ?? "–"}${h.first_t ? ` od ${fmtFull(h.first_t)}` : ""} · retencia ${eff}${h.mb_cut_age_h !== null && h.mb_cut_age_h !== undefined ? ` · limit MB už mazal, história siaha ${h.mb_cut_age_h} h dozadu` : ""}${h.restored_q ? ` · do #${h.restored_q} z predošlého behu inšpektora` : ""}</p></div>` : "";
  el.innerHTML = `<div class="banner info">${I.warn}<div>Diagnostika opisuje, čo inšpektor <b>prijal a ako to klasifikoval</b>. Nie je to nezávislý dôkaz správnosti kurzov –
      cenu over porovnaním so stránkou stávkovky (tlačidlo v detaile zápasu) alebo s nezávislým záznamom.</div></div>
    ${src || '<div class="feed-foot">Store zatiaľ nepozná žiadny zdroj tejto stávkovky.</div>'}${res}
    ${rep(d.reports.prematch, "PREMATCH")}${rep(d.reports.live, "LIVE")}
    <div class="card"><h3>Udalosti prenosu</h3>${d.transport.length ? `<div class="feed-list">${d.transport.map(feRow).join("")}</div>` : '<span class="dim">žiadne</span>'}</div>`;
}

// ------------------------------------------------------------------ analytika & policy presets

const POLICY_BOOKS = ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK", "Synottip", "Stake"];
const POLICY_PRESET_FALLBACK = {
  presets: [
    {
      id: "default",
      label: "Predvolený (R16 základ)",
      description: "Pôvodné pravidlá vlastníka R16: max. 4 tikety/deň, bez rozostupu, varovanie pri pároch bez online storna.",
      evidence_note: "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): 40,6 naplnených/30d, očak. čisté ROI +1,93 %, očak. P/L +14,58 €, max DD 28,95 €, nehedgovaná expozícia 6,67 %. Predvolený vklad 25 € sa nemení.",
      rules: { leg_limit: 15, daily_limit: 4, daily_cap: 0, start: "08:00", end: "22:00", spacing: 0, two_only: true, double_no_storno_action: "warn", blocked_pairs: [], pair_risk_overrides: {}, latency_warn_soft_sec: 10, latency_warn_hard_sec: 15 },
    },
    {
      id: "conservative",
      label: "Konzervatívny",
      description: "4 tikety/deň, 15 min rozostup, blokovanie párov bez online storna vrátane Stake × Synottip.",
      evidence_note: "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): d=4 + 15 min rozostup dosiahol +16,07 € očak. P/L, max DD 13,16 €; Stake × Synottip vykazoval -2,70 % očak. ROI v R16 a 28,6–50,0 % nehedgovanú expozíciu.",
      rules: { leg_limit: 15, daily_limit: 4, daily_cap: 0, start: "08:00", end: "22:00", spacing: 15, two_only: true, double_no_storno_action: "block", blocked_pairs: ["Stake × Synottip"], pair_risk_overrides: {}, latency_warn_soft_sec: 10, latency_warn_hard_sec: 15 },
    },
    {
      id: "balanced",
      label: "Vyvážený",
      description: "8 tiketov/deň so 45 min rozostupom proti zhlukom tiketov; varovanie pri pároch bez online storna.",
      evidence_note: "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): d=8 + 45 min rozostup dosiahol +32,78 € očak. P/L, 4,91 % nehedgovaných a max DD 21,81 €.",
      rules: { leg_limit: 15, daily_limit: 8, daily_cap: 0, start: "08:00", end: "22:00", spacing: 45, two_only: true, double_no_storno_action: "warn", blocked_pairs: [], pair_risk_overrides: {}, latency_warn_soft_sec: 10, latency_warn_hard_sec: 15 },
    },
  ],
  double_no_storno_pairs: ["Stake × Synottip"],
};

function analyticsEndpoint(tab) {
  if (tab === "scorecard") return "/api/analytics/scorecard";
  if (tab === "prioritizer") return "/api/analytics/market-prioritizer";
  if (tab === "shadow") return `/api/analytics/shadow-report?source=${enc(S.analytics.shadowSource || "auto")}`;
  return "/api/arb-analytics";
}

function mountAnalyticsTarget() {
  const el = $("#analytics-page-body") || $("#analytics-body");
  if (!el || typeof window.renderAnalyticsHub !== "function") return;
  window.renderAnalyticsHub(el, S.analytics, {
    onTab(nextTab) {
      S.analytics.tab = nextTab;
      if (S.route.view === "analytics") {
        const want = `#/analytics/${nextTab}`;
        if (location.hash !== want) history.replaceState(null, "", want);
      }
      if (!S.analytics.data[nextTab]) loadAnalyticsTab(nextTab);
      else mountAnalyticsTarget();
    },
    onReload(tab) {
      loadAnalyticsTab(tab, true);
    },
    onShadowSource(src) {
      S.analytics.shadowSource = src;
      loadAnalyticsTab("shadow", true);
    },
  });
}

async function loadAnalyticsTab(tab, force = false) {
  const targetTab = ["scorecard", "prioritizer", "shadow", "history"].includes(tab) ? tab : "scorecard";
  S.analytics.tab = targetTab;
  if (!force && S.analytics.data[targetTab]) {
    mountAnalyticsTarget();
    return;
  }
  const reqId = ++S.analytics.req;
  S.analytics.loading = true;
  delete S.analytics.errors[targetTab];
  mountAnalyticsTarget();
  try {
    const data = await api(analyticsEndpoint(targetTab));
    if (reqId !== S.analytics.req) return;
    S.analytics.data[targetTab] = data;
  } catch (e) {
    if (reqId !== S.analytics.req) return;
    S.analytics.errors[targetTab] = e?.status === 403
      ? "Analytika je dostupná len na autorizovanom pôvode operátora (HTTP 403)."
      : `Analytické dáta sa nepodarilo načítať: ${e?.message || e}`;
  } finally {
    if (reqId === S.analytics.req) {
      S.analytics.loading = false;
      mountAnalyticsTarget();
    }
  }
}

function renderAnalyticsPage(subTab) {
  const validTab = ["scorecard", "prioritizer", "shadow", "history"].includes(subTab) ? subTab : "scorecard";
  S.analytics.tab = validTab;
  if (!$("#analytics-page-body")) {
    $("#app").innerHTML = `<div class="arb"><div class="arb-in">
      <div class="an-page-head">
        <div>
          <h2>Analytika stávkoviek, trhov a simulácie</h2>
          <p class="note">Všetky pohľady sú striktne len na čítanie (<code>mode=ro</code>, bez vedľajších efektov na <code>/api/arb</code> a bez zmeny vkladov či pravidiel).</p>
        </div>
        <a class="btn" href="#/arb">Pravidlá a arbitráž</a>
      </div>
      <div id="analytics-page-body"></div>
    </div></div>`;
  }
  loadAnalyticsTab(validTab);
}

async function ensurePolicyPresets() {
  if (S.policyPresets) return S.policyPresets;
  if (S.policyPresetsPromise) return S.policyPresetsPromise;
  S.policyPresetsPromise = (async () => {
    try {
      S.policyPresets = await api("/api/execution-policy/presets");
    } catch {
      S.policyPresets = POLICY_PRESET_FALLBACK;
    } finally {
      S.policyPresetsPromise = null;
    }
    return S.policyPresets;
  })();
  return S.policyPresetsPromise;
}

function renderPolicyPairChips(form) {
  const box = form.querySelector("[data-pair-chips]");
  if (!box) return;
  box.textContent = "";
  const blocked = S.policyDraft.blockedPairs || [];
  const overrides = S.policyDraft.overrides || {};
  const stakeSynotChk = form.querySelector('input[name="_block_stake_synottip"]');
  if (stakeSynotChk) stakeSynotChk.checked = blocked.includes("Stake × Synottip");

  const items = [];
  for (const pair of blocked) items.push({ kind: "blocked", pair, action: "block" });
  for (const [pair, action] of Object.entries(overrides)) {
    if (action === "block" && blocked.includes(pair)) continue;
    items.push({ kind: "override", pair, action });
  }
  if (!items.length) {
    const empty = document.createElement("span");
    empty.className = "dim";
    empty.textContent = "Žiadne vlastné pravidlá párov — platí globálne nastavenie vyššie.";
    box.appendChild(empty);
    return;
  }
  for (const item of items) {
    const chip = document.createElement("span");
    chip.className = `chip ${item.action === "block" ? "bad" : item.action === "warn" ? "warn" : "ok"}`;
    const b = document.createElement("b");
    b.textContent = item.pair;
    const act = document.createElement("span");
    act.textContent = item.action === "block" ? "blokovať" : item.action === "warn" ? "upozorniť" : "povoliť";
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "pol-chip-rm";
    rm.setAttribute("aria-label", `Odstrániť pravidlo pre ${item.pair}`);
    rm.textContent = "×";
    rm.onclick = () => {
      form.dataset.userEdited = "1";
      if (item.kind === "blocked") {
        S.policyDraft.blockedPairs = (S.policyDraft.blockedPairs || []).filter((p) => p !== item.pair);
      } else {
        delete S.policyDraft.overrides[item.pair];
      }
      renderPolicyPairChips(form);
    };
    chip.append(b, act, rm);
    box.appendChild(chip);
  }
}

function applyPolicyDraftToForm(form, rules, presetMeta) {
  form.dataset.userEdited = "1";
  const setVal = (name, val) => {
    const el = form.querySelector(`[name="${name}"]`);
    if (!el) return;
    if (el.type === "checkbox") el.checked = Boolean(val);
    else el.value = val == null ? "" : String(val);
  };
  for (const k of ["leg_limit", "daily_cap", "daily_limit", "spacing", "start", "end", "two_only",
    "double_no_storno_action", "latency_warn_soft_sec", "latency_warn_hard_sec"]) {
    if (rules[k] !== undefined) setVal(k, rules[k]);
  }
  S.policyDraft.blockedPairs = Array.isArray(rules.blocked_pairs) ? [...rules.blocked_pairs] : [];
  S.policyDraft.overrides = rules.pair_risk_overrides && typeof rules.pair_risk_overrides === "object"
    ? { ...rules.pair_risk_overrides } : {};
  S.policyDraft.presetId = presetMeta ? presetMeta.id : null;
  renderPolicyPairChips(form);
  form.querySelectorAll("[data-preset-id]").forEach((btn) => {
    btn.classList.toggle("on", Boolean(presetMeta && btn.dataset.presetId === presetMeta.id));
  });
  const note = form.querySelector("[data-preset-note]");
  if (note) {
    note.textContent = presetMeta
      ? `${presetMeta.label}: ${presetMeta.description} ${presetMeta.evidence_note || ""} (Všetky polia ostávajú editovateľné; spoločný vklad 25 € sa automaticky nemení — zmeny sa uložia až kliknutím na Uložiť.)`
      : "Predvolené limity a spoločný vklad sa automaticky nemenia. Zvoľ profil ako východisko alebo uprav ľubovoľné pole ručne.";
  }
}

function buildRulesForm(form, exec) {
  const presetsData = S.policyPresets || POLICY_PRESET_FALLBACK;
  const presets = Array.isArray(presetsData.presets) ? presetsData.presets : POLICY_PRESET_FALLBACK.presets;
  const softSec = exec.latency_warn_soft_sec ?? 10;
  const hardSec = exec.latency_warn_hard_sec ?? 15;
  const dblAction = exec.double_no_storno_action === "block" ? "block" : "warn";
  S.policyDraft.blockedPairs = Array.isArray(exec.blocked_pairs) ? [...exec.blocked_pairs] : [];
  S.policyDraft.overrides = exec.pair_risk_overrides && typeof exec.pair_risk_overrides === "object"
    ? { ...exec.pair_risk_overrides } : {};
  S.policyDraft.initialized = true;

  const coreLabels = [
    ["leg_limit", "Max. na nohu €", "number", 0, 0.01],
    ["daily_cap", "Denne €", "number", 0, 0.01],
    ["daily_limit", "Denne tiketov", "number", 1, 1],
    ["spacing", "Odstup (min)", "number", 0, 1],
    ["start", "Od", "time", null, null],
    ["end", "Do", "time", null, null],
  ];
  const bookOpts = POLICY_BOOKS.map((bk) => `<option value="${esc(bk)}">${esc(bk)}</option>`).join("");

  form.innerHTML = `
    <div class="pol-block">
      <div class="pol-block-head"><b>Profily pravidiel (opt-in predvoľby)</b>
        <span class="dim">Kliknutie len predvyplní editovateľný formulár; vklad 25 € ani uložené pravidlá sa nezmenia bez uloženia.</span></div>
      <div class="pol-presets">
        ${presets.map((p) => `<button type="button" class="btn pol-preset-btn" data-preset-id="${esc(p.id)}">${esc(p.label)}</button>`).join("")}
      </div>
      <p class="note" data-preset-note>Predvolené limity a spoločný vklad sa automaticky nemenia. Zvoľ profil ako východisko alebo uprav ľubovoľné pole ručne.</p>
    </div>

    <div class="pol-block">
      <div class="pol-block-head"><b>Základné limity R16</b></div>
      <div class="ctl">
        ${coreLabels.map(([k, label, type, min, step]) =>
          `<label class="field">${label}<input required name="${k}" value="${esc(exec[k])}" type="${type}"${min !== null ? ` min="${min}"` : ""}${step !== null ? ` step="${step}"` : ""}></label>`
        ).join("")}
        <label class="chk"><input name="two_only" type="checkbox" ${exec.two_only ? "checked" : ""}> Iba dve nohy</label>
      </div>
    </div>

    <div class="pol-block">
      <div class="pol-block-head"><b>Prahové upozornenia latencie a veku kurzu</b>
        <span class="dim">Kalibrovaná 30-dňová simulácia (nie garancia live zisku): cieľ ≤5 s, zachytenie ROI &lt;50 % nad 10 s, break-even ~19 s.</span></div>
      <div class="ctl">
        <label class="field">Mäkké upozornenie (s)<input required name="latency_warn_soft_sec" type="number" min="0" max="300" step="0.5" value="${esc(softSec)}"></label>
        <label class="field">Tvrdé upozornenie (s)<input required name="latency_warn_hard_sec" type="number" min="0" max="600" step="0.5" value="${esc(hardSec)}"></label>
        <span class="note">0 vypína príslušné upozornenie; tvrdý prah musí byť ≥ mäkkému prahu.</span>
      </div>
    </div>

    <div class="pol-block">
      <div class="pol-block-head"><b>Kontrola rizikových párov bez online storna</b></div>
      <div class="banner warn pol-risk-note">${I.warn}<div><b>Pár Stake × Synottip (a páry 2× bez online storna):</b> v kalibrovanej 30-dňovej simulácii (nie garancia live zisku) vykazoval zápornú očakávanú EV (-2,70 % / -0,15 € v R16) a 28,6–50,0 % nehedgovanú expozíciu. Predvolene len upozorňuje; blokovanie je voliteľné (opt-in).</div></div>
      <div class="ctl pol-row">
        <label class="field">Páry bez online storna na oboch stranách
          <select class="sel pol-sel" name="double_no_storno_action">
            <option value="warn"${dblAction === "warn" ? " selected" : ""}>Upozorniť (predvolené)</option>
            <option value="block"${dblAction === "block" ? " selected" : ""}>Blokovať (opt-in)</option>
          </select>
        </label>
        <label class="chk"><input type="checkbox" name="_block_stake_synottip"${S.policyDraft.blockedPairs.includes("Stake × Synottip") ? " checked" : ""}> Blokovať pár Stake × Synottip</label>
      </div>
      <div class="ctl pol-row">
        <label class="field">Stávkovka A<select class="sel" data-pair-a>${bookOpts}</select></label>
        <label class="field">Stávkovka B<select class="sel" data-pair-b>${bookOpts}</select></label>
        <label class="field">Akcia páru<select class="sel" data-pair-act>
          <option value="block">Blokovať (block)</option>
          <option value="warn">Upozorniť (warn)</option>
          <option value="allow">Povoliť výnimku (allow)</option>
        </select></label>
        <button type="button" class="btn" data-add-pair>Pridať pravidlo páru</button>
      </div>
      <div class="fams pol-pair-chips" data-pair-chips></div>
    </div>

    <div class="pol-actions">
      <button type="submit" class="btn primary" data-save-rules>Uložiť aj vklad a spustiť hľadanie</button>
    </div>`;

  const selA = form.querySelector("[data-pair-a]");
  const selB = form.querySelector("[data-pair-b]");
  if (selA && selB) { selA.value = "Stake"; selB.value = "Synottip"; }
  renderPolicyPairChips(form);

  form.querySelectorAll("[data-preset-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const found = presets.find((p) => p.id === btn.dataset.presetId);
      if (found && found.rules) applyPolicyDraftToForm(form, found.rules, found);
    });
  });
  const quickStakeSynot = form.querySelector('input[name="_block_stake_synottip"]');
  if (quickStakeSynot) {
    quickStakeSynot.addEventListener("change", () => {
      form.dataset.userEdited = "1";
      const pair = "Stake × Synottip";
      if (quickStakeSynot.checked) {
        if (!S.policyDraft.blockedPairs.includes(pair)) S.policyDraft.blockedPairs.push(pair);
        S.policyDraft.blockedPairs.sort();
      } else {
        S.policyDraft.blockedPairs = S.policyDraft.blockedPairs.filter((p) => p !== pair);
      }
      renderPolicyPairChips(form);
    });
  }
  const addBtn = form.querySelector("[data-add-pair]");
  if (addBtn) {
    addBtn.addEventListener("click", () => {
      form.dataset.userEdited = "1";
      const a = form.querySelector("[data-pair-a]")?.value;
      const b = form.querySelector("[data-pair-b]")?.value;
      const act = form.querySelector("[data-pair-act]")?.value || "warn";
      if (!a || !b || a === b) return;
      const pair = window.SurebetExecution?.calc?.canonicalPair
        ? window.SurebetExecution.calc.canonicalPair(a, b)
        : [a, b].sort().join(" × ");
      if (act === "block") {
        if (!S.policyDraft.blockedPairs.includes(pair)) S.policyDraft.blockedPairs.push(pair);
        S.policyDraft.blockedPairs.sort();
        delete S.policyDraft.overrides[pair];
      } else {
        S.policyDraft.blockedPairs = S.policyDraft.blockedPairs.filter((p) => p !== pair);
        S.policyDraft.overrides[pair] = act;
      }
      renderPolicyPairChips(form);
    });
  }
}

function collectExecutionFromForm(form) {
  const num = (name) => {
    const el = form.querySelector(`[name="${name}"]`);
    return el ? el.valueAsNumber : 0;
  };
  const str = (name) => {
    const el = form.querySelector(`[name="${name}"]`);
    return el ? el.value : "";
  };
  const chk = (name) => Boolean(form.querySelector(`[name="${name}"]`)?.checked);
  return {
    leg_limit: num("leg_limit"),
    daily_cap: num("daily_cap"),
    daily_limit: num("daily_limit"),
    spacing: num("spacing"),
    start: str("start"),
    end: str("end"),
    two_only: chk("two_only"),
    double_no_storno_action: str("double_no_storno_action") === "block" ? "block" : "warn",
    blocked_pairs: [...(S.policyDraft.blockedPairs || [])],
    pair_risk_overrides: { ...(S.policyDraft.overrides || {}) },
    latency_warn_soft_sec: num("latency_warn_soft_sec"),
    latency_warn_hard_sec: num("latency_warn_hard_sec"),
  };
}

// ------------------------------------------------------------------ Smart Telegram v2 (striktne lazy fetch)

const TELEGRAM_V2_DEFAULTS = {
  alerts_enabled: true,
  quiet_hours_enabled: true,
  active_hours_start: "08:00",
  active_hours_end: "22:00",
  two_leg_only: true,
  block_high_risk_pairs: true,
  blocked_pairs: ["Stake × Synottip"],
  enforce_daily_limit: true,
  min_ttl_sec: 5.0,
  return_dedup_cooldown_sec: 3600,
  roi_jump_delta_pct: 3.0,
  manual_review: true,
  digest_enabled: true,
  digest_morning_enabled: true,
  digest_morning_time: "08:05",
  digest_evening_enabled: true,
  digest_evening_time: "21:55",
};

function tgV2EffectiveConfig() {
  return {
    ...TELEGRAM_V2_DEFAULTS,
    ...(S.telegramV2.defaults || {}),
    ...(S.telegramV2.config || {}),
  };
}

function tgSafeText(val) {
  if (val == null) return "";
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  if (typeof val === "object") {
    if (typeof val.message === "string" && val.message) return val.message;
    if (typeof val.error === "string" && val.error) return val.error;
    try { return JSON.stringify(val); } catch { return ""; }
  }
  return "";
}

function formatTelegramDigestSchedule(schedule) {
  if (typeof schedule === "string") {
    const s = schedule.trim();
    return s || "–";
  }
  if (!schedule || typeof schedule !== "object" || Array.isArray(schedule)) return "–";
  const slots = [];
  const morning = typeof schedule.morning === "string" ? schedule.morning.trim() : "";
  const evening = typeof schedule.evening === "string" ? schedule.evening.trim() : "";
  if (schedule.morning_enabled !== false && morning) slots.push(`ráno ${morning}`);
  if (schedule.evening_enabled !== false && evening) slots.push(`večer ${evening}`);
  const base = slots.length ? slots.join(" · ") : "vypnuté";
  const tz = typeof schedule.timezone === "string" ? schedule.timezone.trim() : "";
  return tz ? `${base} (${tz})` : base;
}

function renderTelegramV2Body() {
  const host = $("#telegram-v2-body");
  if (!host) return;
  const st = S.telegramV2;
  const cfg = tgV2EffectiveConfig();
  const pairsText = Array.isArray(cfg.blocked_pairs) ? cfg.blocked_pairs.join(", ") : "";
  const dig = st.telemetry?.digest && typeof st.telemetry.digest === "object" ? st.telemetry.digest : null;
  const digSchedule = dig ? formatTelegramDigestSchedule(dig.schedule) : "–";
  const digSent = dig && Number.isFinite(Number(dig.sent_count)) ? Number(dig.sent_count) : 0;
  const digFailed = dig && Number.isFinite(Number(dig.failed_count)) ? Number(dig.failed_count) : 0;
  const digLastAt = dig && dig.last_digest_at != null && Number.isFinite(Number(dig.last_digest_at))
    ? esc(fmtFull(Number(dig.last_digest_at))) : "–";
  const digNextAt = dig && dig.next_digest_at != null && Number.isFinite(Number(dig.next_digest_at))
    ? esc(fmtFull(Number(dig.next_digest_at))) : "–";
  const digLastSlot = dig ? tgSafeText(dig.last_digest_slot) : "";
  const digNextSlot = dig ? tgSafeText(dig.next_digest_slot) : "";
  const digLastError = dig ? tgSafeText(dig.last_error) : "";
  const digHtml = dig ? `<div class="pol-block tg-digest-meta">
      <div class="pol-block-head"><b>Stav súhrnov (digest)</b></div>
      <div class="note mono">Plán: ${esc(digSchedule)}${dig.enabled === false ? " (súhrny vypnuté)" : ""} · odoslané: ${esc(digSent)} · zlyhané: ${esc(digFailed)} · posledný: ${digLastAt}${digLastSlot ? ` (${esc(digLastSlot)})` : ""} · ďalší: ${digNextAt}${digNextSlot ? ` (${esc(digNextSlot)})` : ""}${digLastError ? ` · chyba: ${esc(digLastError)}` : ""}</div>
    </div>` : "";
  const cfgBadge = st.configured === true
    ? '<span class="tag ok">Telegram nakonfigurovaný</span>'
    : st.configured === false
      ? '<span class="tag stale">Telegram nekonfigurovaný (env)</span>'
      : st.unavailable
        ? '<span class="tag warn">API neaktívne (404)</span>'
        : '<span class="tag stale">Nenačítané</span>';

  host.innerHTML = `<form class="pol-form tg-v2-form" id="telegram-v2-form">
    <div class="tg-v2-top">
      ${cfgBadge}
      <span class="note">Token a chat_id sú výhradne v premenných prostredia servera (nikdy sa neposielajú cez UI).</span>
      <span class="spacer"></span>
      <button type="button" class="btn btn-sm" id="tg-v2-refresh" ${st.loading ? "disabled" : ""}>${st.loading ? "Načítavam…" : "Obnoviť z API"}</button>
    </div>
    ${st.statusText ? `<div class="banner ${st.statusCls || "info"}" id="tg-v2-status" role="status">${esc(st.statusText)}</div>` : '<div id="tg-v2-status"></div>'}
    <div class="tg-v2-grid">
      <div class="pol-block">
        <div class="pol-block-head"><b>Upozornenia &amp; tiché hodiny (Europe/Bratislava)</b></div>
        <div class="tg-v2-checks">
          <label class="chk"><input type="checkbox" name="alerts_enabled" ${cfg.alerts_enabled ? "checked" : ""}> Upozornenia zapnuté</label>
          <label class="chk"><input type="checkbox" name="quiet_hours_enabled" ${cfg.quiet_hours_enabled ? "checked" : ""}> Tiché hodiny aktívne</label>
          <label class="chk"><input type="checkbox" name="manual_review" ${cfg.manual_review ? "checked" : ""}> Povoliť ručnú kontrolu (manual review)</label>
        </div>
        <div class="ctl pol-row">
          <label class="field">Aktívne od<input type="time" name="active_hours_start" value="${esc(cfg.active_hours_start)}" required></label>
          <label class="field">Aktívne do<input type="time" name="active_hours_end" value="${esc(cfg.active_hours_end)}" required></label>
        </div>
      </div>

      <div class="pol-block">
        <div class="pol-block-head"><b>Brány kvality &amp; deduplikácia</b></div>
        <div class="tg-v2-checks">
          <label class="chk"><input type="checkbox" name="two_leg_only" ${cfg.two_leg_only ? "checked" : ""}> Iba 2 nohy</label>
          <label class="chk"><input type="checkbox" name="block_high_risk_pairs" ${cfg.block_high_risk_pairs ? "checked" : ""}> Blokovať rizikové páry (2× bez online storna)</label>
          <label class="chk"><input type="checkbox" name="enforce_daily_limit" ${cfg.enforce_daily_limit ? "checked" : ""}> Vynútiť denný limit</label>
        </div>
        <div class="ctl pol-row">
          <label class="field">Min. TTL (s)<input type="number" name="min_ttl_sec" min="0" max="60" step="0.5" value="${esc(cfg.min_ttl_sec)}"></label>
          <label class="field">Cooldown návratu (s)<input type="number" name="return_dedup_cooldown_sec" min="0" max="86400" step="1" value="${esc(cfg.return_dedup_cooldown_sec)}"></label>
          <label class="field">Skok ROI (%)<input type="number" name="roi_jump_delta_pct" min="0" max="50" step="0.5" value="${esc(cfg.roi_jump_delta_pct)}"></label>
        </div>
        <div class="ctl pol-row">
          <label class="field tg-v2-wide">Blokované páry (oddelené čiarkou)<input type="text" name="blocked_pairs" value="${esc(pairsText)}" placeholder="Stake × Synottip"></label>
        </div>
      </div>

      <div class="pol-block">
        <div class="pol-block-head"><b>Denné súhrny (digest)</b></div>
        <div class="tg-v2-checks">
          <label class="chk"><input type="checkbox" name="digest_enabled" ${cfg.digest_enabled ? "checked" : ""}> Súhrny zapnuté</label>
          <label class="chk"><input type="checkbox" name="digest_morning_enabled" ${cfg.digest_morning_enabled ? "checked" : ""}> Ranný súhrn</label>
          <label class="chk"><input type="checkbox" name="digest_evening_enabled" ${cfg.digest_evening_enabled ? "checked" : ""}> Večerný súhrn</label>
        </div>
        <div class="ctl pol-row">
          <label class="field">Ranný čas<input type="time" name="digest_morning_time" value="${esc(cfg.digest_morning_time)}" required></label>
          <label class="field">Večerný čas<input type="time" name="digest_evening_time" value="${esc(cfg.digest_evening_time)}" required></label>
        </div>
      </div>
    </div>
    ${digHtml}
    <div class="pol-actions">
      <button type="submit" class="btn primary" id="tg-v2-save" ${st.saving || st.unavailable ? "disabled" : ""}>${st.saving ? "Ukladám…" : "Uložiť nastavenia Telegram v2"}</button>
      <span class="note">Uloženie okamžite aplikuje pravidlá bez odoslania živej správy.</span>
    </div>
  </form>`;

  const refBtn = host.querySelector?.("#tg-v2-refresh");
  if (refBtn && typeof refBtn.addEventListener === "function") {
    refBtn.addEventListener("click", () => loadTelegramV2Config(true));
  }
  const form = host.querySelector?.("#telegram-v2-form");
  if (form && typeof form.addEventListener === "function") {
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      saveTelegramV2Config(form);
    });
  }
}

async function loadTelegramV2Config(force = false) {
  const st = S.telegramV2;
  if (st.loading || (st.loaded && !force)) return;
  st.loading = true;
  st.statusText = "";
  st.statusCls = "";
  renderTelegramV2Body();
  try {
    const res = await fetch("/api/telegram/config", { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (res.status === 404) {
      st.unavailable = true;
      st.loaded = true;
      st.configured = null;
      st.statusCls = "warn";
      st.statusText = "Telegram v2 API zatiaľ nie je aktívne na tomto serveri";
    } else if (!res.ok) {
      st.statusCls = "bad";
      st.statusText = `Chyba načítania (HTTP ${res.status}): ${data.detail || data.error || "neznáma chyba"}`;
    } else {
      st.unavailable = false;
      st.loaded = true;
      st.configured = typeof data.configured === "boolean" ? data.configured : null;
      if (data.defaults && typeof data.defaults === "object") st.defaults = data.defaults;
      if (data.config && typeof data.config === "object") st.config = data.config;
      st.telemetry = data.telemetry || null;
      st.statusText = "";
      st.statusCls = "";
    }
  } catch (err) {
    st.statusCls = "bad";
    st.statusText = `Konfiguráciu Telegramu sa nepodarilo načítať: ${err?.message || "chyba siete"}`;
  } finally {
    st.loading = false;
    renderTelegramV2Body();
  }
}

function collectTelegramV2FromForm(form) {
  const chk = (name) => Boolean(form.querySelector(`[name="${name}"]`)?.checked);
  const str = (name) => String(form.querySelector(`[name="${name}"]`)?.value ?? "").trim();
  const num = (name, fallback) => {
    const raw = form.querySelector(`[name="${name}"]`)?.value;
    const v = Number(raw);
    return Number.isFinite(v) ? v : fallback;
  };
  const pairsRaw = str("blocked_pairs");
  const blocked_pairs = pairsRaw ? pairsRaw.split(",").map((s) => s.trim()).filter(Boolean) : [];
  return {
    alerts_enabled: chk("alerts_enabled"),
    quiet_hours_enabled: chk("quiet_hours_enabled"),
    active_hours_start: str("active_hours_start") || TELEGRAM_V2_DEFAULTS.active_hours_start,
    active_hours_end: str("active_hours_end") || TELEGRAM_V2_DEFAULTS.active_hours_end,
    two_leg_only: chk("two_leg_only"),
    block_high_risk_pairs: chk("block_high_risk_pairs"),
    blocked_pairs,
    enforce_daily_limit: chk("enforce_daily_limit"),
    min_ttl_sec: num("min_ttl_sec", TELEGRAM_V2_DEFAULTS.min_ttl_sec),
    return_dedup_cooldown_sec: Math.round(num("return_dedup_cooldown_sec", TELEGRAM_V2_DEFAULTS.return_dedup_cooldown_sec)),
    roi_jump_delta_pct: num("roi_jump_delta_pct", TELEGRAM_V2_DEFAULTS.roi_jump_delta_pct),
    manual_review: chk("manual_review"),
    digest_enabled: chk("digest_enabled"),
    digest_morning_enabled: chk("digest_morning_enabled"),
    digest_morning_time: str("digest_morning_time") || TELEGRAM_V2_DEFAULTS.digest_morning_time,
    digest_evening_enabled: chk("digest_evening_enabled"),
    digest_evening_time: str("digest_evening_time") || TELEGRAM_V2_DEFAULTS.digest_evening_time,
  };
}

async function saveTelegramV2Config(form) {
  const st = S.telegramV2;
  if (st.saving) return;
  const payload = collectTelegramV2FromForm(form);
  if (payload.quiet_hours_enabled && payload.active_hours_start === payload.active_hours_end) {
    st.statusCls = "bad";
    st.statusText = "Aktívne hodiny: čas začiatku a konca sa nesmú zhodovať.";
    renderTelegramV2Body();
    return;
  }
  if (payload.digest_enabled && payload.digest_morning_enabled && payload.digest_evening_enabled
      && payload.digest_morning_time === payload.digest_evening_time) {
    st.statusCls = "bad";
    st.statusText = "Súhrny: ranný a večerný čas sa nesmú zhodovať.";
    renderTelegramV2Body();
    return;
  }
  if (payload.min_ttl_sec < 0 || payload.min_ttl_sec > 60
      || payload.return_dedup_cooldown_sec < 0 || payload.return_dedup_cooldown_sec > 86400
      || payload.roi_jump_delta_pct < 0 || payload.roi_jump_delta_pct > 50) {
    st.statusCls = "bad";
    st.statusText = "Skontrolujte číselné rozsahy (TTL 0–60 s, cooldown 0–86400 s, skok ROI 0–50 %).";
    renderTelegramV2Body();
    return;
  }
  st.saving = true;
  st.config = payload;
  st.statusText = "";
  st.statusCls = "";
  renderTelegramV2Body();
  try {
    const res = await fetch("/api/telegram/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 404) {
      st.unavailable = true;
      st.statusCls = "warn";
      st.statusText = "Telegram v2 API zatiaľ nie je aktívne na tomto serveri";
    } else if (!res.ok || data.ok === false) {
      st.statusCls = "bad";
      st.statusText = `Uloženie zlyhalo (HTTP ${res.status}): ${data.detail || data.error || "neplatné dáta"}`;
    } else {
      st.unavailable = false;
      st.loaded = true;
      if (typeof data.configured === "boolean") st.configured = data.configured;
      if (data.config && typeof data.config === "object") st.config = data.config;
      if (data.defaults && typeof data.defaults === "object") st.defaults = data.defaults;
      if (data.telemetry) st.telemetry = data.telemetry;
      st.statusCls = "ok";
      st.statusText = "Nastavenia Telegram v2 uložené (bez odoslania živej správy).";
    }
  } catch (err) {
    st.statusCls = "bad";
    st.statusText = `Uloženie sa nepodarilo odoslať: ${err?.message || "chyba siete"}`;
  } finally {
    st.saving = false;
    renderTelegramV2Body();
  }
}

// ------------------------------------------------------------------ arbitráž

// Jedna stabilná príležitosť = skupina epizód s rovnakým kľúčom. Aktívne epizódy žijú v stave
// /api/arb; história (vrátane zaniknutých epizód) príde z /api/arb/history. Nikdy sa nemieša:
// zaniknutá epizóda sa nikdy nerenderuje ako akčná a nemá tlačidlá ani odkazy na stávky.
function renderArbShell() {
  $("#app").innerHTML = `<div class="arb"><div class="arb-in arb-workspace">
    <div class="card arb-cmd" id="arbctl"><div class="feed-foot">Načítavam…</div></div>
    <div class="arb-drawers" id="arb-drawers">
      <details class="card arb-drawer" id="rules-panel" hidden><summary class="arb-drawer-sum">Pravidlá &amp; limity R16</summary>
        <form class="pol-form" id="plan-rules"></form>
        <p class="note">Čas Bratislavy. Nula vypína finančný limit, odstup alebo prah latencie. Každý prijatý tiket sa počíta zvlášť. Na dvojicu potrebuješ dve voľné miesta. Pri zamknutom BetTrackeri skontroluj čerpanie a expozíciu ručne.</p>
      </details>
      <details class="card arb-drawer" id="telegram-v2-panel"><summary class="arb-drawer-sum">Telegram v2 &amp; tiché hodiny</summary>
        <div id="telegram-v2-body"></div>
      </details>
      <details class="card arb-drawer" id="profile-tools"><summary class="arb-drawer-sum"><span>Chrome &amp; pomocník</span><span id="arb-helper-inline" class="chip"></span></summary>
        <div class="arb-tools-body">
          <div class="ctl">
            <label class="field">Profil Chrome<select id="profile-book">
              <option value="FortunaSK">Fortuna</option><option value="NikeSK">Niké</option>
              <option>Tipos</option><option value="Synottip">SYNOTtip</option>
              <option>Stake</option><option value="TipsportSK">Tipsport</option>
              <option value="MonacoBetSK">MonacoBet</option>
            </select></label>
            <button type="button" class="btn" data-tool="profile">Otvoriť profil</button>
            <button type="button" class="btn" data-tool="preview">Test HUD (ukážka)</button>
            <button type="button" class="btn" id="open-support-matrix">Matica podpory &amp; telemetria</button>
            <span class="note" role="status">Prihlásenie je ručné. Ukážka nepoužíva účet ani živé kurzy.</span>
          </div>
          <div class="arb-optin-stack">
            <div class="arb-optin-item">
              <label class="chk" title="Klikne IBA pri 100 % prázdnom tikete, max 1 klik, nikdy nevkladá vklad a nikdy nepodáva tiket.">
                <input type="checkbox" id="arb-optin-empty-slip" data-optin-empty-slip disabled>
                <span>Prázdny tiket v profile (opt-in, predvolene vypnuté): klikne IBA pri 100 % prázdnom tikete, max 1 klik, nikdy nevkladá vklad a nikdy nepodáva tiket.</span>
              </label>
              <span class="tag stale" data-optin-empty-slip-status>pomocník nepodporuje / stráž prázdneho tiketu vypnutá</span>
            </div>
            <div class="arb-optin-item">
              <label class="chk" title="Vpíše len celé eurá do poľa vkladu IBA na overenom prázdnom/jednonohovom tikete a nikdy nepodáva tiket.">
                <input type="checkbox" id="arb-optin-stake-input" data-optin-stake-input disabled>
                <span>Predvyplnenie poľa vkladu (<code>prefill_stake_input</code>, predvolene vypnuté): vpíše len celé eurá na overenom prázdnom tikete a nikdy nepodáva tiket.</span>
              </label>
              <span class="tag stale" data-optin-stake-input-status>pomocník nepodporuje / stráž vkladu vypnutá</span>
            </div>
          </div>
        </div>
      </details>
      <details class="card arb-drawer" id="arb-analytics-panel"><summary class="arb-drawer-sum">Analytika príležitostí</summary>
        <div class="ctl an-arb-actions">
          <button type="button" class="btn" id="load-analytics">Načítať analytiku (len na čítanie)</button>
          <a class="btn" href="#/analytics">Otvoriť celú sekciu Analytika</a>
        </div>
        <div id="analytics-body"></div>
      </details>
    </div>
    <div class="card" id="manual-calc" hidden></div>
    <div class="card arb-filters-card" id="arbfilters">
      <div class="ctl arb-flt-bar" id="arbflt">
        <div class="seg" id="afmode"><button data-v="all">Všetko</button><button data-v="prematch">PREMATCH</button><button data-v="live">LIVE</button></div>
        <label class="field arb-fld-sm">Min. %<input id="afmin" type="number" step="0.1" min="0" value="${esc(S.af.min)}" placeholder="0"></label>
        <label class="field arb-fld-conf" title="Skóre dôkazov 0–100, nie pravdepodobnosť. Filter mení iba zobrazenie.">Istota %
          <span class="conf-ctl"><input id="afconf" type="number" step="1" min="0" max="100" value="${esc(S.af.conf)}" placeholder="0">
          <input id="afconfr" type="range" min="0" max="100" step="1" value="${esc(S.af.conf === "" ? "0" : S.af.conf)}" aria-label="Minimálna istota párovania"></span></label>
        <label class="field arb-fld-sort">Zoradiť<select class="sel" id="afsort"><option value="profit">podľa zisku</option><option value="conf">podľa istoty párovania</option><option value="fresh">podľa čerstvosti</option><option value="new">najnovšie</option></select></label>
        <label class="chk" id="afrealizable-wrap" title="Zobrazí iba príležitosti, ktoré prešli matematickou platnosťou, overením aj technickou realizovateľnosťou."><input type="checkbox" id="afrealizable" ${S.af.onlyRealizable ? "checked" : ""}> Iba realizovateľné</label>
        <span class="spacer"></span><span class="muted mono arb-flt-cnt" id="afcount"></span>
      </div>
    </div>
    <div class="arb-sec-head"><h3>Aktívne príležitosti</h3></div>
    <div id="arblist" class="arb-list"></div>
    <div class="arb-sec-head arb-sec-hist"><h3>História príležitostí</h3></div>
    <div class="card hist-filters" id="histfilters">
      <div class="ctl">
        <label class="field">Hľadať v histórii<input id="hfq" type="search" value="${esc(S.hist.q)}" placeholder="zápas, liga, stávkovka, trh…"></label>
        <label class="field">Stav epizód<select class="sel" id="hfstate"><option value="terminated">Ukončené (bez aktívnych)</option><option value="all">Všetky epizódy</option><option value="active">Len aktívne</option><option value="invalid">Zaniknuté</option><option value="interrupted">Prerušené</option></select></label>
        <label class="field">Dôvod konca<select class="sel" id="hfend"><option value="all">Všetky konce</option><option value="expired">Expirované</option><option value="ended">Ukončené</option><option value="rejected">Zamietnuté</option><option value="active">Aktívne</option><option value="interrupted">Prerušené</option></select></label>
        <label class="field">Šport<input id="hfsport" type="text" value="${esc(S.hist.sport)}" placeholder="napr. soccer"></label>
        <label class="field">Stávkovka<input id="hfbook" type="text" value="${esc(S.hist.bookmaker)}" placeholder="napr. Fortuna"></label>
        <label class="field">Min. zisk % (história)<input id="hfmin" type="number" step="0.1" min="0" value="${esc(S.hist.min)}" placeholder="0"></label>
        <label class="field">Fáza<select class="sel" id="hflive"><option value="all">Všetky fázy</option><option value="prematch">PREMATCH</option><option value="live">LIVE</option></select></label>
        <button class="btn primary" id="hfapply">Použiť filtre</button>
        <button class="btn" id="hfclear">Vymazať filtre histórie</button>
      </div>
      <p class="note" style="margin:6px 0 0">V histórii môžete hodnotiť pravidlá aj zhodu zápasu. Hodnotenie nemení pravidlá ani aktívne príležitosti.</p>
    </div>
    <div id="histbody"><div class="card"><div class="feed-foot">Načítavam históriu…</div></div></div>
  </div></div>`;
  segSet($("#afmode"), S.af.mode); $("#afsort").value = S.af.sort;
  $("#hfstate").value = S.hist.state; $("#hfend").value = S.hist.endKind || "all"; $("#hflive").value = S.hist.live;
  renderTelegramV2Body();
  $("#telegram-v2-panel")?.addEventListener?.("toggle", (ev) => {
    if (ev.currentTarget?.open && !S.telegramV2.loaded) loadTelegramV2Config(false);
  });
  $('#load-analytics').onclick = async function () {
    this.disabled = true;
    try { await loadAnalyticsTab('history', true); }
    finally { this.disabled = false; }
  };
  $('#plan-rules').onsubmit = async function (event) {
    event.preventDefault();
    const execution = collectExecutionFromForm(this);
    const stake = Number($('#arbstake').value);
    if (!(stake >= 1)) return $('#arbstake').focus();
    const btn = this.querySelector('[data-save-rules]') || this.querySelector('button[type="submit"]');
    if (btn) btn.disabled = true;
    try {
      const r = await post('/api/arb/start', {min_profit:$('#arbmin').value, stake, execution});
      if (!r.data?.ok) throw Error(r.data?.error || r.data?.message || 'Chyba uloženia');
      S.arb = r.data.state;
      ++S.arbReq;
      S.arbNotice = 'Pravidlá uložené. Hľadanie beží s aktuálnym vkladom.'; S.arbMsg = '';
    } catch (e) { S.arbMsg = e.message; S.arbNotice = ''; }
    finally { if (btn) btn.disabled = false; renderArbBody(); }
  };
  $('#arblist').addEventListener('click', event => {
    const prepBtn = event.target.closest('[data-open-prep]');
    if (prepBtn) {
      globalThis.PrepPanel?.openPrepPanel?.(prepBtn.dataset.openPrep, { opener: prepBtn });
      return;
    }
    const button = event.target.closest('[data-calc]');
    if (!button) return;
    const row = S.arb.opportunities.find(o => o.key === button.dataset.calc);
    if (!row || !S.arb.execution) return;
    const panel = $('#manual-calc');
    panel.hidden = false;
    panel._openerEl = button;
    panel._openerKey = row.key;
    panel.innerHTML = `<button type="button" class="btn" data-manual-calc-close>Zavrieť prepočet</button> ${esc(row.legs[0].event_name || row.market || '')}`;
    const closeBtn = panel.querySelector('button');
    closeBtn.onclick = () => closeManualCalc();
    const ordered = o => Assisted.ordered(o.legs.map(l => ({...l, ...allocLegFor(oppAllocation(o), l)})));
    const legs = ordered(row), policy = JSON.stringify(S.arb.execution);
    const calc = SurebetExecution.mount(panel, legs, S.arb.execution);
    const episode = imEpisodeOf(row);
    panel.refresh = (a,n) => {
      const current = a.opportunities?.find(o => o.key === row.key && episode !== null &&
        imEpisodeOf(o) === episode && o.state === 'active' && !o.live);
      const ok = current && !S.arbPollErr && policy === JSON.stringify(a.execution);
      if (ok) ordered(current).forEach((l,i) => {
        if (legs[i].price !== l.price) { calc.update(i,l.price); legs[i].price = l.price; }
      });
      const prCalc = window.SurebetExecution?.calc?.evaluatePairRisk
        ? window.SurebetExecution.calc.evaluatePairRisk(legs, a.execution)
        : { blocks: [], warnings: [] };
      const calcFresh = current ? oppFreshnessOf(current, a.execution, n) : null;
      if (typeof calc.setAge === 'function') {
        if (calcFresh && calcFresh.reaction_window_applicable) {
          calc.setAge(calcFresh.confirmed_age_sec, {
            confirmed: true,
            phase: calcFresh.phase,
            estimated: calcFresh.phase === 'estimated_window',
            publishMaxAgeSec: calcFresh.publish_max_age_sec,
            expired: calcFresh.phase === 'expired' || calcFresh.reaction_zone === 'expired',
          });
        } else {
          calc.setAge(null, { confirmed: false, phase: calcFresh ? calcFresh.phase : 'passive_catalog' });
        }
      }
      calc.allow(ok && a.running && actionLive(current,n) && !current.identity_provisional && current.identity_verified &&
        current.legs.every(l => Number.isFinite(l.native_start) && l.native_start > n) &&
        current.revalidation?.status === 'confirmed' && current.allocation?.valid &&
        current.identity_valid_until > n && current.settlement === 'verified' && current.allocation?.guarantee_safe &&
        !prCalc.blocks.length && !legs.some(l => l.bookmaker === 'Stake') && Assisted.hours(a.execution,n));
    };
    panel.refresh(S.arb,now());
    panel.scrollIntoView?.({block:'center'});
    focusSafe(closeBtn);
  });
  $("#profile-tools").addEventListener("click", async e => {
    const button = e.target.closest("button[data-tool]");
    if (!button || button.disabled) return;
    const bar = e.currentTarget, status = bar.querySelector('[role="status"]');
    const tool = button.dataset.tool;
    const payload = tool === "profile" ? {bookmaker: $("#profile-book").value} : {};
    bar.querySelectorAll("button, select").forEach(el => el.disabled = true);
    status.textContent = "Otváram Chrome…";
    try {
      const {data} = await post(`http://127.0.0.1:18791/${tool}`, payload);
      status.textContent = data.message;
    } catch {
      status.textContent = "Skontroluj Chrome a lokálneho pomocníka (tools/prefill.py).";
    } finally {
      bar.querySelectorAll("button, select").forEach(el => el.disabled = false);
    }
  });
  const applyActive = () => renderArbList();
  $("#afmode").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.af.mode = b.dataset.v; segSet(e.currentTarget, b.dataset.v); applyActive(); });
  let afDeb = null;
  $("#afmin").addEventListener("input", (e) => { S.af.min = e.target.value; clearTimeout(afDeb); afDeb = setTimeout(applyActive, 150); });
  $("#afconf").addEventListener("input", (e) => {
    if (!e.target.value || !Number.isFinite(e.target.valueAsNumber)) return;
    const v = String(Math.min(100, Math.max(0, Math.round(e.target.valueAsNumber))));
    S.af.conf = v; $("#afconfr").value = v; rememberArbConfidence(v); applyActive();
  });
  $("#afconf").addEventListener("change", (e) => { e.target.value = S.af.conf; });
  $("#afconfr").addEventListener("input", (e) => {
    S.af.conf = String(Math.min(100, Math.max(0, Math.round(parseFloat(e.target.value) || 0))));
    $("#afconf").value = S.af.conf; rememberArbConfidence(S.af.conf); applyActive();
  });
  $("#afsort").addEventListener("change", (e) => { S.af.sort = e.target.value; applyActive(); });
  $("#afrealizable")?.addEventListener("change", (e) => { S.af.onlyRealizable = Boolean(e.target.checked); applyActive(); });
  $("#open-support-matrix")?.addEventListener("click", (e) => globalThis.PrepPanel?.openSupportModal?.("matrix", { opener: e.currentTarget }));
  $("#arb-optin-empty-slip")?.addEventListener("change", (e) => globalThis.PrepPanel?.setAllowEmptySlipPref?.(Boolean(e.target.checked)));
  $("#arb-optin-stake-input")?.addEventListener("change", (e) => globalThis.PrepPanel?.setAllowStakeInputPrefillPref?.(Boolean(e.target.checked)));
  globalThis.PrepPanel?.paintHelperBadge?.();
  $("#arbctl").addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b || b.disabled) return;
    const act = b.dataset.act;
    b.disabled = true;
    const restore = () => { b.disabled = false; };
    try {
      if (act === "start") {
        const r = await post("/api/arb/start", { min_profit: $("#arbmin").value, stake: $("#arbstake").value });
        if (r.data && r.data.state) { S.arb = r.data.state; ++S.arbReq; }
        if (!r.data || r.data.ok !== true) { S.arbNotice = ""; S.arbMsg = (r.data && (r.data.message || r.data.error)) || `HTTP ${r.status}`; }
        else { S.arbMsg = ""; S.arbNotice = "Hľadanie spustené."; }
      } else if (act === "stop") {
        const r = await post("/api/arb/stop");
        if (r.data && r.data.state) { S.arb = r.data.state; ++S.arbReq; }
        if (!r.data || r.data.ok !== true) { S.arbNotice = ""; S.arbMsg = (r.data && (r.data.message || r.data.error)) || `HTTP ${r.status}`; }
        else { S.arbMsg = ""; S.arbNotice = "Hľadanie zastavené – zobrazené príležitosti už nie sú čerstvé."; }
      }
    } catch (err) {
      { S.arbNotice = ""; S.arbMsg = `Akciu sa nepodarilo vykonať: ${err.message}`; }
    } finally { restore(); renderArbBody(); }
  });
  const histReload = () => { resetHistPage(); loadHist(true); };
  $("#hfapply").addEventListener("click", () => {
    S.hist.q = $("#hfq").value; S.hist.state = $("#hfstate").value; S.hist.endKind = $("#hfend").value;
    S.hist.sport = $("#hfsport").value.trim();
    S.hist.bookmaker = $("#hfbook").value.trim(); S.hist.min = $("#hfmin").value; S.hist.live = $("#hflive").value;
    histReload();
  });
  $("#hfclear").addEventListener("click", () => {
    Object.assign(S.hist, { q: "", state: "terminated", endKind: "all", sport: "", bookmaker: "", min: "", live: "all" });
    $("#hfq").value = ""; $("#hfstate").value = "terminated"; $("#hfend").value = "all"; $("#hfsport").value = ""; $("#hfbook").value = ""; $("#hfmin").value = ""; $("#hflive").value = "all";
    histReload();
  });
  $("#histbody").addEventListener("click", (e) => {
    const more = e.target.closest("button[data-histmore]");
    if (more && !more.disabled) loadHistMore();
  });
  if (S.arb) renderArbBody();
  if (S.hist.loaded || S.hist.loading) renderArbHistory();
}


let arbPolling = 0;
async function loadArb(force = false) {
  if (S.route.view !== "arb" || (arbPolling && !force)) return;
  const req = ++S.arbReq;
  arbPolling = req;
  try {
    const d = await api("/api/arb", AbortSignal.timeout(15000));
    if (req !== S.arbReq || S.route.view !== "arb") return;
    S.off = d.now - Date.now() / 1000;
    S.arb = d;
    if (S.arbPollErr) { S.arbPollErr = false; if (S.arbMsg && S.arbMsg.startsWith("Aktualizácia zlyhala")) S.arbMsg = ""; }
    renderArbBody();
    pollHistDelta();
  } catch (e) {
    if (req !== S.arbReq) return;
    const had = !!S.arb;
    if (!had) {
      if ($("#arblist")) $("#arblist").replaceChildren();
      const el = $("#arbctl");
      if (el) el.innerHTML = `<div class="banner bad">Stav arbitráže sa nepodarilo načítať: ${esc(e.message)}</div>`;
    } else {
      S.arbPollErr = true;
      S.arbNotice = "";
      S.arbMsg = `Aktualizácia zlyhala, zobrazujem posledný stav: ${e.message}`;
      if (S.route.view === "arb") renderArbBody();
    }
  } finally {
    if (arbPolling === req) arbPolling = 0;
  }
}
function imLabelFor(key) {
  const ev = imOppFor(key)?.event || {};
  return (ev.home || key) + (ev.away ? " – " + ev.away : "");
}
function imBodyFor(tok) {
  const body = { key: tok.key };
  if (tok.report_id) body.report_id = tok.report_id;
  if (tok.episode_since) body.episode_since = tok.episode_since;
  if (tok.attempt_id) body.attempt_id = tok.attempt_id;
  if (tok.reason) body.reason = tok.reason;
  return body;
}
function imPendingBanner() {
  const list = imPending();
  if (!list.length) return "";
  const rows = list.map(t => `<div style="margin-top:6px">${I.warn}<div><b>Čakajúce hlásenie nesprávnej zhody:</b> ${esc(t.label || t.key)}
    <span class="mono">${esc(t.report_id || t.attempt_id || t.key)}</span>
    <button class="btn" data-im-retry="${esc(t.report_id || "")}" data-im-key="${esc(t.key)}" data-im-episode="${esc(t.episode_since || "")}" data-im-attempt="${esc(t.attempt_id || "")}" title="Znova poslať hlásenie z journalu pre presnú epizódu (idempotentné)">Skúsiť znova</button>
    <button class="btn" data-im-dismiss="${esc(t.report_id || t.attempt_id || "")}" data-im-key="${esc(t.key)}" data-im-episode="${esc(t.episode_since || "")}" data-im-attempt="${esc(t.attempt_id || "")}" title="Odstrániť len tento lokálny token bez potvrdenia na serveri">Zrušiť lokálne</button>
    <span class="note">${esc(imTokenStoredText())}${t.reason ? ` · „${esc(t.reason)}"` : ""}</span></div></div>`).join("");
  return `<div class="banner warn" style="margin-top:8px" data-im-pending>${rows}</div>`;
}
async function imRetryToken(tokIn, btn) {
  const orig = btn?.textContent || "";
  if (btn) { btn.disabled = true; btn.textContent = "Posielam…"; }
  const tok = { key: tokIn.key, report_id: tokIn.report_id || null,
                episode_since: tokIn.episode_since || null, attempt_id: tokIn.attempt_id || null,
                reason: tokIn.reason || "", label: tokIn.label || imLabelFor(tokIn.key), since: tokIn.since || Date.now() / 1000 };
  try {
    const res = await post("/api/arb/incorrect-match", imBodyFor(tok));
    const d = res.data || {};
    if (res.status === 200 && d.ok === true) {
      if (d.report_id) tok.report_id = d.report_id;
      imPendingRemove(tok, tok.key);
      S.arbMsg = ""; S.arbNotice = "Čakajúce hlásenie dokončené (rovnaké review_id).";
    } else if (res.status === 400 && (d.error === "episode_mismatch" || d.error === "episode_since" || d.error === "key_required")) {
      // Terminal validation (server ValueError→400): refused BEFORE effects
      // for this exact episode — a successor was never touched, remove only
      // this token. Other 400s fall through and keep the token.
      imPendingRemove(tok, tok.key);
      S.arbNotice = ""; S.arbMsg = `Hlásenie pre túto epizódu bolo odmietnuté (HTTP 400: ${d.error}) — server odmietol pred akýmkoľvek efektom, lokálny token odstránený. Nástupca nebol dotknutý.`;
    } else if (res.status === 404 && (d.error === "report_not_found" || d.error === "opportunity_not_found")) {
      imPendingRemove(tok, tok.key);
      S.arbNotice = ""; S.arbMsg = `Hlásenie pre túto epizódu sa nenašlo (HTTP 404: ${d.error}) — lokálny token odstránený. Nástupca nebol dotknutý.`;
    } else if (res.status === 409) {
      if (d.report_id) tok.report_id = d.report_id;
      imPendingUpsert(tok);
      S.arbNotice = ""; S.arbMsg = `Hlásenie pozastavené archívnou bránou (HTTP 409): ${d.error || "archive_blocked"} — ${imTokenStoredText()}, skúste znova po obnovení zápisu.`;
    } else {
      const parts = [];
      if (d.override_error) parts.push(`ban: ${d.override_error}`);
      if (d.archive_error) parts.push(`archív: ${d.archive_error}`);
      if (d.review_error) parts.push(`review: ${d.review_error}`);
      if (d.report_id) tok.report_id = d.report_id;
      if (d.episode_since) tok.episode_since = d.episode_since;
      imPendingUpsert(tok);
      S.arbNotice = ""; S.arbMsg = `Hlásenie stále čaká (HTTP ${res.status}): ${d.error || parts.join("; ") || "neznáma chyba"}`;
    }
  } catch (err) {
    imPendingUpsert(tok);
    S.arbNotice = ""; S.arbMsg = `Opakovanie sa nepodarilo odoslať: ${err.message} — ${imTokenStoredText()}.`;
  } finally {
    if (btn?.isConnected) { btn.disabled = false; btn.textContent = orig; }
    renderArbBody();
  }
}


function renderArbBody() {
  const a = S.arb, el = $("#arbctl");
  if (!a || !el) return;
  tickedExpiredProofs.clear();
  const form = $('#plan-rules');
  if (form && a.execution && !form.childElementCount) {
    buildRulesForm(form, a.execution);
    $('#rules-panel').hidden = false;
    if (!S.policyPresets) {
      ensurePolicyPresets().then(() => {
        if (form.isConnected && S.arb?.execution && !form.dataset.userEdited) {
          buildRulesForm(form, S.arb.execution);
        }
      });
    }
    form.addEventListener("input", () => { form.dataset.userEdited = "1"; }, { once: true });
  }
  const el2 = a.eligibility || { ok: false, families: {}, excluded: [], reason: "" };
  const fams = Object.entries(el2.families || {});
  const canStart = el2.ok && !a.running;
  const keepInputs = document.activeElement && ["arbmin", "arbstake"].includes(document.activeElement.id);
  if (keepInputs) { renderArbStatus(); renderArbList(); return; }
  const minv = $("#arbmin") ? $("#arbmin").value : (a.params.min_profit ?? "");
  const stakev = $("#arbstake") ? $("#arbstake").value : (a.execution?.stake ?? a.params.stake ?? "");
  el.innerHTML = `<div class="arb-cmd-top">
      <div class="arb-cmd-info">
        <div class="arb-cmd-title-row">
          <h3>Ručné hľadanie</h3>
          <div class="fams arb-cmd-fams">${fams.length ? fams.map(([f, bks]) => `<span class="chip ok"><i class="dot ok"></i><b>${esc(f)}</b>${bks.length > 1 || bks[0] !== f ? ` ${esc(bks.join(", "))}` : ""}</span>`).join("") : '<span class="chip bad">žiadna použiteľná stávkovka</span>'}
            ${(el2.excluded || []).map((x) => `<span class="chip bad" title="${esc(JSON.stringify(x.claims || {}))}"><b>${esc(x.bookmaker)}</b> mimo: ${esc(x.reason)}</span>`).join("")}</div>
        </div>
        <div id="arbstatus" class="arb-status-inline"></div>
      </div>
      <div class="ctl arb-cmd-inputs">
        <label class="field arb-fld-sm">Min. zisk %<input id="arbmin" type="number" step="0.1" value="${esc(minv)}" placeholder="${esc(a.config.min_profit)}" title="Predvolené: ${esc(a.config.min_profit)} % / LIVE ${esc(a.config.live_min_profit)} %"></label>
        <label class="field arb-fld-sm">Vklad spolu<input id="arbstake" type="number" step="1" min="1" value="${esc(stakev)}" placeholder="${esc(a.config.stake)}"></label>
        <button class="btn primary" data-act="start" ${canStart ? "" : "disabled"} title="${esc(canStart ? "Spustiť hľadanie" : a.running ? "Hľadanie už beží" : el2.reason || "")}">${I.play}Spustiť</button>
        <button class="btn danger" data-act="stop" ${a.running ? "" : "disabled"}>${I.pause}Zastaviť</button>
      </div>
    </div>
    ${!el2.ok ? `<div class="banner warn arb-cmd-alert">${I.warn}<div>${esc(el2.reason || "Hľadanie nie je povolené.")}</div></div>` : ""}
    ${S.arbMsg ? `<div class="banner bad arb-cmd-alert">${esc(S.arbMsg)}</div>` : ""}
    ${S.arbNotice ? `<div class="banner info arb-cmd-alert">${esc(S.arbNotice)}</div>` : ""}
    ${imPendingBanner()}`;
  renderArbStatus();
  renderArbList();
}

function renderArbStatus() {
  const a = S.arb, el = $("#arbstatus");
  if (!el) return;
  const c = a.counts || {};
  el.innerHTML = a.running
    ? `<div class="arb-run-pill"><span class="conn live"><i></i></span><span>Beží od ${esc(fmtT(a.started_at))} · ${a.runs} behov · posledný ${agoEl(a.last_run)} · PREMATCH <b>${c.prematch ?? 0}</b>, LIVE <b>${c.live ?? 0}</b></span></div>`
    : a.runs ? `<div class="banner warn arb-cmd-alert">${I.warn}<div>Hľadanie je zastavené ${agoEl(a.stopped_at)} – zobrazené výsledky sa už neaktualizujú (posledný beh ${esc(fmtT(a.last_run))}).</div></div>`
    : `<div class="note">Hľadanie ešte nebolo spustené. Stávku vždy potvrdzujete sami.</div>`;
  if (a.error) el.innerHTML += `<div class="banner bad arb-cmd-alert">Chyba behu: ${esc(a.error)}</div>`;
  const archive = a.archive_writer;
  if (archive && archive.status !== "ok") {
    const failed = archive.status === "failed";
    const message = archive.ram_pending > 0 ? "Časť histórie je iba v pamäti. Nereštartujte Inspector. Po obnovení zápisu môžete znova spustiť hľadanie."
      : archive.quarantined > 0 ? `Nečitateľné zápisy zostali v karanténe na kontrolu: ${archive.quarantined}.`
      : failed ? "Históriu nemožno bezpečne uložiť. Skontrolujte úložisko Inspectora."
      : "História mešká. Čakajúce zápisy sa po obnovení úložiska prenesú automaticky.";
    el.innerHTML += `<div class="banner ${failed ? "bad" : "warn"} arb-cmd-alert" role="status">${esc(message)}${Number.isInteger(archive.pending) ? ` Čaká: ${archive.pending}.` : ""}</div>`;
  }
}
// RoundedStakes: allocation_presentation(...) -> worst_payout/profit_pct/profit_eur/states/guarantee_safe.
// ExactVerification Lane.view: confirmed+guarantee_safe -> opp.allocation (+ legs quote_age_sec);
// inak preliminary_allocation = rovnaký tvar z kandidátnych cien, preliminary:true, NIKDY akčná.
// Jediný tvar výstupu (bez fallbackov): confirmed alokácia, alebo preliminary, alebo nič.
function isEstimatedRv(o) { return !!(o && o.revalidation && o.revalidation.status === "estimated"); }
function estimatedRvAllocs(o, alloc) {
  // Repriced (odhadnuté) vklady smie UI ukázať len ako podmienené: preliminary
  // alokácia pri presnej zhode nôh (stávkovka/zápas/trh/výber/cena) zobrazeného
  // riadku. Server presnú zhodu už vynucuje (Lane.view); UI ju kontroluje znova,
  // lebo inak by stará odhadnutá alokácia po zmene ceny vyzerala aktuálne.
  if (!isEstimatedRv(o) || !alloc || alloc.valid !== true || alloc.preliminary !== true
      || alloc.guarantee_safe === true || (alloc.payout_basis || "") === "legs_only"
      || !Array.isArray(alloc.legs) || !Array.isArray(o.legs)) return false;
  if (alloc.legs.length !== o.legs.length) return false;
  return o.legs.every((leg) => alloc.legs.some((x) =>
    String(x.bookmaker) === String(leg.bookmaker)
    && String(x.fixture ?? x.fixture_id ?? "") === String(leg.fixture ?? leg.fixture_id ?? "")
    && String(x.market_id) === String(leg.market_id)
    && String(x.selection_id) === String(leg.selection_id)
    && (+x.price) === (+leg.price)));
}
function oppAllocation(o) {
  if (!o) return null;
  if ("allocation" in o) return o.allocation || o.preliminary_allocation || null;
  const rv = o.revalidation || {};
  if (rv.status === "confirmed") return rv.allocation || null;
  return o.preliminary_allocation || null;
}
function isGenuineLiveAlloc(o, alloc) {
  // Lane genuine LIVE: view.allocation pripravená serverom len pri proved+actionable
  // (active + identity_verified + settlement verified, guarantee_safe z aktuálnych cien).
  // Revalidácia sa nevyžaduje; tlačidlo Overiť sa pre LIVE nikdy nevykreslí.
  return !!(o && o.live && o.allocation && alloc === o.allocation && alloc && alloc.guarantee_safe === true && alloc.valid === true);
}
function actionableUntilOf(o) {
  const v = o && o.actionable_until;
  return (v != null && Number.isFinite(+v)) ? +v : null;
}
function actionLive(o, n) {
  // Server-projected actionable rows MUST carry a future actionable_until;
  // null/missing/expired = reject even if identity proof is still valid.
  if (!o || o.actionable !== true) return false;
  const au = actionableUntilOf(o);
  return au !== null && au > n;
}
function isPrelimAlloc(o, alloc) {
  return !!alloc && alloc.preliminary === true;
}
function legMatches(x, leg) {
  if (!x || !leg) return false;
  if (!x.bookmaker || !leg.bookmaker || String(x.bookmaker) !== String(leg.bookmaker)) return false;
  const xf = x.fixture_id ?? x.fixture ?? "";
  const lf = leg.fixture ?? "";
  if (!xf || !lf || String(xf) !== String(lf)) return false;
  if (x.market_id != null && leg.market_id != null && String(x.market_id) !== String(leg.market_id)) return false;
  if (x.selection_id != null && leg.selection_id != null) return String(x.selection_id) === String(leg.selection_id);
  if (x.outcome != null && leg.outcome != null && x.selection_id == null) return String(x.outcome) === String(leg.outcome);
  return false;
}
function allocLegFor(alloc, leg) {
  if (!alloc || !Array.isArray(alloc.legs)) return null;
  return alloc.legs.find((x) => legMatches(x, leg)) || null;
}
const numOrNull = (v) => (typeof v === "number" && Number.isFinite(v) ? v
  : (typeof v === "string" && v.trim() !== "" && Number.isFinite(+v) ? +v : null));
function allocNumbers(alloc, o) {
  if (!alloc || alloc.valid !== true) return null;
  const legs = Array.isArray(alloc.legs) ? alloc.legs : [];
  if (!legs.length) return null;
  const total = numOrNull(alloc.total_stake);
  const worstPayout = numOrNull(alloc.worst_payout);
  const worstProfit = numOrNull(alloc.profit_eur) !== null ? numOrNull(alloc.profit_eur)
    : (worstPayout !== null && total) ? worstPayout - total : null;
  const roi = numOrNull(alloc.profit_pct) !== null ? numOrNull(alloc.profit_pct)
    : (worstProfit !== null && total) ? worstProfit / total * 100 : null;
  return { total, legs, states: Array.isArray(alloc.states) ? alloc.states : null,
    valid: alloc.valid === true,
    worstPayout, worstProfit, roi,
    theoreticalPct: numOrNull(alloc.theoretical_profit_pct),
    deltaPct: numOrNull(alloc.delta_pct),
    guaranteed: alloc.guarantee_safe === true,
    preliminary: alloc.preliminary === true,
    basis: alloc.payout_basis || null,
    constraints: Array.isArray(alloc.constraints) ? alloc.constraints : [],
    uncertainty: Array.isArray(alloc.uncertainty) ? alloc.uncertainty : [],
    notes: alloc.notes || alloc.note || "" };
}
const fmtN2 = (v, d = 2) => (v === null || v === undefined || !Number.isFinite(+v)) ? "–" : (+v).toFixed(d);
const fmtMoney = (v) => (v === null || v === undefined || !Number.isFinite(+v)) ? "–" : `${(+v).toFixed(2)} €`;
// Dynamický vek kurzu: vždy now − confirmed_at/updated (nikdy zmrazený quote_age_sec).
// `data-quote-ts` nechá tick() prepočítať text každú sekundu bez rerenderu karty.
function quoteAgeHtml(ts, n) {
  if (ts == null || !Number.isFinite(+ts)) return "–";
  const t = +ts;
  return `<span data-quote-ts="${t}">${ago(Math.max(0, n - t))}</span> <span class="dim">(${esc(fmtT(t))})</span>`;
}
function legQuoteTs(l, rl, al) {
  const c = [rl && rl.confirmed_at, al && al.confirmed_at, l && l.confirmed_at,
    rl && rl.quote_updated_at, al && al.quote_updated_at,
    l && l.quote_updated_at, l && l.updated].find((v) => v != null && Number.isFinite(+v));
  return c == null ? null : +c;
}
const _FALLBACK_CLOCK_AHEAD_SEC = 5;
function _fallbackAge(ts, n) {
  const t = numOrNull(ts);
  if (t === null || t <= 0) return null;
  const raw = n - t;
  if (raw < -_FALLBACK_CLOCK_AHEAD_SEC) return null;
  return Math.max(0, raw);
}
function _fallbackEffectiveHard(hard, pubMax) {
  if (hard > 0 && pubMax > 0) return Math.min(hard, pubMax);
  return hard > 0 ? hard : pubMax;
}
function _fallbackEffectiveUntil(o, isConf, isEst) {
  const ds = [];
  const iv = numOrNull(o && o.identity_valid_until); if (iv !== null && iv > 0) ds.push(iv);
  const au = numOrNull(o && o.actionable_until); if (isConf && au !== null && au > 0) ds.push(au);
  const mu = numOrNull(o && o.manual_review_until); if (isEst && mu !== null && mu > 0) ds.push(mu);
  return ds.length ? Math.min(...ds) : null;
}
function _fallbackExpiredCopy(age, effHard) {
  const lbl = age !== null ? ago(age) : null;
  const exceeds = age !== null && effHard > 0 && age > effHard;
  const roundedGt = exceeds && Math.floor(age + 0.5) > effHard;
  if (roundedGt && lbl) {
    return {
      status_sk: `Potvrdenie vypršalo (> ${effHard} s) — nutná nová kontrola`,
      badge_sk: `Potvrdenie vypršalo (${lbl} > ${effHard} s) — nutná nová kontrola`,
      banner_sk: `Potvrdenie vypršalo (${lbl} > ${effHard} s) — nutná nová kontrola kurzu pred podaním.`,
    };
  }
  if (exceeds) {
    const txt = `Potvrdenie vypršalo (> ${effHard} s) — nutná nová kontrola`;
    return { status_sk: txt, badge_sk: txt, banner_sk: `Potvrdenie vypršalo (> ${effHard} s) — nutná nová kontrola kurzu pred podaním.` };
  }
  if (age !== null && lbl) {
    const txt = `Potvrdenie vypršalo (${lbl}) — nutná nová kontrola`;
    return { status_sk: txt, badge_sk: txt, banner_sk: `Potvrdenie vypršalo (${lbl}) — nutná nová kontrola kurzu pred podaním.` };
  }
  const txt = effHard > 0 ? `Potvrdenie vypršalo (> ${effHard} s) — nutná nová kontrola` : "Potvrdenie vypršalo — nutná nová kontrola";
  return { status_sk: txt, badge_sk: txt, banner_sk: effHard > 0 ? `Potvrdenie vypršalo (> ${effHard} s) — nutná nová kontrola kurzu pred podaním.` : "Potvrdenie vypršalo — nutná nová kontrola kurzu pred podaním." };
}
function oppFreshnessOf(o, policy, n) {
  if (globalThis.SurebetFreshness && typeof globalThis.SurebetFreshness.classifyOpportunityFreshness === "function") {
    return globalThis.SurebetFreshness.classifyOpportunityFreshness(o, policy, n);
  }
  const isLive = Boolean(o && o.live);
  const rv = (o && o.revalidation) || {};
  const rvStatus = rv.status || "detected";
  const soft = numOrNull(policy?.latency_warn_soft_sec) ?? 10;
  const hard = numOrNull(policy?.latency_warn_hard_sec) ?? 15;
  const pubMax = numOrNull(o?.actionable_window?.policy_max_age_sec)
    ?? ((o && (o.high_roi_review || Number(o.profit) >= 10)) ? 15 : 30);
  const effHard = _fallbackEffectiveHard(hard, pubMax);
  const passiveTs = (o && Array.isArray(o.legs) ? o.legs.map((l) => numOrNull(l && l.updated)).filter((v) => v !== null && v > 0) : []);
  const oldestPassive = passiveTs.length ? Math.min(...passiveTs) : null;
  const passiveAge = oldestPassive !== null ? _fallbackAge(oldestPassive, n) : null;
  if (isLive) {
    return { phase: "live", reaction_zone: "live", tone: "info", tag_class: "rs", reaction_window_applicable: false,
      quotes_revalidated: false, confirmed_at: null, confirmed_age_sec: null, passive_oldest_updated_at: oldestPassive,
      passive_age_sec: passiveAge, candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft,
      reaction_hard_sec: hard, effective_hard_sec: effHard, effective_until: null,
      badge_sk: "LIVE", status_sk: "LIVE kurz", banner_sk: null, tooltip_sk: "LIVE príležitosť.", tick_ts: oldestPassive, legs: [] };
  }
  if (rvStatus === "invalidated") {
    return { phase: "invalidated", reaction_zone: "invalidated", tone: "bad", tag_class: "bad", reaction_window_applicable: false,
      quotes_revalidated: false, confirmed_at: null, confirmed_age_sec: null, passive_oldest_updated_at: oldestPassive,
      passive_age_sec: passiveAge, candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft,
      reaction_hard_sec: hard, effective_hard_sec: effHard, effective_until: null,
      badge_sk: "Zneplatnené", status_sk: "Overenie kurzu zlyhalo", banner_sk: null, tooltip_sk: "Revalidácia neprešla.", tick_ts: null, legs: [] };
  }
  if (rvStatus === "refreshing") {
    const lbl = passiveAge !== null ? ago(passiveAge) : null;
    return { phase: "revalidation_pending", reaction_zone: "waiting", tone: "info", tag_class: "rs", reaction_window_applicable: false,
      quotes_revalidated: false, confirmed_at: null, confirmed_age_sec: null, passive_oldest_updated_at: oldestPassive,
      passive_age_sec: passiveAge, candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft,
      reaction_hard_sec: hard, effective_hard_sec: effHard, effective_until: null,
      badge_sk: lbl ? `Overuje sa… · ponuka ${lbl}` : "Overuje sa kurz…", status_sk: "Overuje sa kurz…", banner_sk: null,
      tooltip_sk: "Prebieha kontrola kurzov u stávkoviek.", tick_ts: oldestPassive, legs: [] };
  }
  const isConf = rvStatus === "confirmed";
  const isEst = rvStatus === "estimated" && (rv.quotes_fresh === true || numOrNull(o.confirmed_at) !== null || (Array.isArray(rv.legs) && rv.legs.some((x) => numOrNull(x && x.confirmed_at) !== null)));
  if (isConf || isEst) {
    const rvLegs = Array.isArray(rv.legs) ? rv.legs : [];
    const legList = Array.isArray(o.legs) ? o.legs : [];
    const legCats = legList.map((l) => {
      const rl = rvLegs.find((x) => legMatches(x, l)) || null;
      return numOrNull(l?.confirmed_at) ?? numOrNull(rl?.confirmed_at);
    });
    const legAges = legCats.map((ts) => _fallbackAge(ts, n));
    const anyLegBad = legList.length > 0 && legAges.some((a) => a === null);
    let confAt = null, confAge = null;
    if (!anyLegBad) {
      if (legList.length > 0) {
        confAt = Math.min(...legCats);
        confAge = Math.max(...legAges);
      } else {
        confAt = numOrNull(o.confirmed_at);
        confAge = _fallbackAge(confAt, n);
      }
    }
    const effUntil = _fallbackEffectiveUntil(o, isConf, isEst);
    const deadlineExp = (effUntil !== null && effUntil <= n) || (o.state != null && o.state !== "active");
    const overPub = confAge !== null && pubMax > 0 && confAge > pubMax;
    const overHard = confAge !== null && hard > 0 && confAge > hard;
    if (deadlineExp || anyLegBad || confAge === null || overPub || overHard) {
      const copy = _fallbackExpiredCopy(confAge, effHard);
      const hardOnly = !deadlineExp && !anyLegBad && confAge !== null && !overPub && overHard;
      const phase = hardOnly ? (isEst ? "estimated_window" : "confirmed_window") : "expired";
      return { phase, reaction_zone: "expired", tone: "bad", tag_class: "bad", reaction_window_applicable: true,
        quotes_revalidated: phase === "confirmed_window" || phase === "estimated_window",
        confirmed_at: confAt, confirmed_age_sec: confAge, passive_oldest_updated_at: oldestPassive, passive_age_sec: passiveAge,
        candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft, reaction_hard_sec: hard,
        effective_hard_sec: effHard, effective_until: effUntil,
        badge_sk: copy.badge_sk, status_sk: copy.status_sk, banner_sk: copy.banner_sk,
        tooltip_sk: `Reakčné okno potvrdeného kurzu vypršalo${effHard > 0 ? ` (limit ${effHard} s)` : ""}. Pred podaním spustite „Overiť kurzy“.`,
        tick_ts: confAt, legs: [] };
    }
    const lbl = ago(confAge);
    const phase = isEst ? "estimated_window" : "confirmed_window";
    if (soft > 0 && confAge > soft) {
      const showAge = Math.floor(confAge + 0.5) > soft;
      const badge = showAge
        ? (isEst ? `Overené pred ${lbl} · spomaľuje sa (bez garancie)` : `Potvrdené pred ${lbl} · spomaľuje sa`)
        : (isEst ? `Overené · spomaľuje sa (> ${soft} s, bez garancie)` : `Potvrdené · spomaľuje sa (> ${soft} s)`);
      const banner = showAge
        ? (isEst ? `Overené pred ${lbl} · spomaľuje sa (> ${soft} s, bez garancie) — sledujte zmenu kurzu alebo znova overte.` : `Potvrdené pred ${lbl} · spomaľuje sa (> ${soft} s) — sledujte zmenu kurzu alebo znova overte.`)
        : (isEst ? `Overené · spomaľuje sa (> ${soft} s, bez garancie) — sledujte zmenu kurzu alebo znova overte.` : `Potvrdené · spomaľuje sa (> ${soft} s) — sledujte zmenu kurzu alebo znova overte.`);
      return { phase, reaction_zone: "elevated", tone: "warn", tag_class: "warn", reaction_window_applicable: true,
        quotes_revalidated: true, confirmed_at: confAt, confirmed_age_sec: confAge, passive_oldest_updated_at: oldestPassive,
        passive_age_sec: passiveAge, candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft,
        reaction_hard_sec: hard, effective_hard_sec: effHard, effective_until: effUntil,
        badge_sk: badge, status_sk: badge, banner_sk: banner,
        tooltip_sk: `Vek potvrdeného kurzu presiahol ${soft} s.`, tick_ts: confAt, legs: [] };
    }
    const okTxt = isEst ? `Overené pred ${lbl} · bez garancie` : `Potvrdené pred ${lbl} · reakčné okno OK`;
    return { phase, reaction_zone: "optimal", tone: "ok", tag_class: "ok", reaction_window_applicable: true,
      quotes_revalidated: true, confirmed_at: confAt, confirmed_age_sec: confAge, passive_oldest_updated_at: oldestPassive,
      passive_age_sec: passiveAge, candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft,
      reaction_hard_sec: hard, effective_hard_sec: effHard, effective_until: effUntil,
      badge_sk: okTxt, status_sk: okTxt, banner_sk: null, tooltip_sk: "Čerstvo potvrdený kurz.", tick_ts: confAt, legs: [] };
  }
  const pLbl = passiveAge !== null ? ago(passiveAge) : null;
  const overTtl = passiveAge !== null && passiveAge > 300;
  const showPassiveAge = overTtl && Math.floor(passiveAge + 0.5) > 300;
  return { phase: "passive_catalog", reaction_zone: "waiting", tone: overTtl ? "warn" : "neutral", tag_class: overTtl ? "warn" : "stale",
    reaction_window_applicable: false, quotes_revalidated: false, confirmed_at: null, confirmed_age_sec: null,
    passive_oldest_updated_at: oldestPassive, passive_age_sec: passiveAge,
    candidate_ttl_sec: 300, publish_max_age_sec: pubMax, reaction_soft_sec: soft, reaction_hard_sec: hard,
    effective_hard_sec: effHard, effective_until: null,
    badge_sk: overTtl ? (showPassiveAge ? `Starší kurz v ponuke · ${pLbl}` : "Starší kurz v ponuke (> 5 m)") : (pLbl ? `Čaká na potvrdenie · vek v ponuke ${pLbl}` : "Čaká na potvrdenie"),
    status_sk: overTtl ? "Starší kurz v ponuke" : "Čaká na potvrdenie",
    banner_sk: overTtl ? "Starší kurz v ponuke (> 5 m) — pred stávkou overte kurzy." : null,
    tooltip_sk: "Pasívny vek kurzu v ponuke — čaká na potvrdenie.", tick_ts: oldestPassive, legs: [] };
}
function legFreshnessOf(l, o, rl, al, policy, n) {
  if (globalThis.SurebetFreshness && typeof globalThis.SurebetFreshness.classifyLegFreshness === "function") {
    return globalThis.SurebetFreshness.classifyLegFreshness(l, o, rl, al, policy, n);
  }
  const rvStatus = o?.revalidation?.status || "detected";
  const soft = numOrNull(policy?.latency_warn_soft_sec) ?? 10;
  const hard = numOrNull(policy?.latency_warn_hard_sec) ?? 15;
  const pubMax = numOrNull(o?.actionable_window?.policy_max_age_sec) ?? ((o && (o.high_roi_review || Number(o.profit) >= 10)) ? 15 : 30);
  const confTs = (rvStatus !== "refreshing" && rvStatus !== "invalidated")
    ? (numOrNull(l?.confirmed_at) ?? numOrNull(rl?.confirmed_at) ?? numOrNull(al?.confirmed_at)) : null;
  const bookShort = String(l?.bookmaker || "–");
  if (confTs !== null) {
    const isEst = rvStatus === "estimated";
    const confAge = _fallbackAge(confTs, n);
    const effUntil = _fallbackEffectiveUntil(o, !isEst, isEst);
    const exp = confAge === null || (effUntil !== null && effUntil <= n) || (pubMax > 0 && confAge > pubMax) || (hard > 0 && confAge > hard);
    const lbl = confAge !== null ? ago(confAge) : null;
    const tone = exp ? "bad" : (soft > 0 && confAge > soft ? "warn" : "ok");
    const zone = exp ? "expired" : (soft > 0 && confAge > soft ? "elevated" : "optimal");
    const verb = exp ? "vypršalo" : (isEst ? "overené" : "potvrdené");
    return { bookmaker: bookShort, book_short: bookShort, phase: exp && (confAge === null || (pubMax > 0 && confAge > pubMax) || (effUntil !== null && effUntil <= n)) ? "stale" : (isEst ? "estimated" : "confirmed"),
      tone, reaction_zone: zone, short_badge_sk: lbl ? `${bookShort} · ${verb} ${lbl}` : `${bookShort} · ${verb}`,
      cell_label_sk: lbl ? `${verb} ${lbl}` : verb, tooltip_sk: `${bookShort}: ${verb}${lbl ? ` ${lbl}` : ""}.`,
      tick_ts: confTs, tick_phase: isEst ? "estimated" : "confirmed", effective_until: effUntil };
  }
  const ts = numOrNull(l?.updated) ?? legQuoteTs(l, rl, al);
  const age = _fallbackAge(ts, n);
  const lbl = age !== null ? ago(age) : "–";
  return { bookmaker: bookShort, book_short: bookShort, phase: "passive_catalog", tone: age !== null && age > 300 ? "warn" : "neutral",
    reaction_zone: "waiting", short_badge_sk: `${bookShort} · ponuka ${lbl}`, cell_label_sk: `ponuka ${lbl}`,
    tooltip_sk: `${bookShort}: pasívny vek v ponuke (${lbl}).`, tick_ts: ts, tick_phase: "passive_catalog", effective_until: null };
}
function legAgeCellHtml(lf, fallbackTs, fresh, n) {
  if (lf && lf.phase === "invalidated") {
    return `<span class="leg-fresh-pill bad" data-fresh-zone="invalidated" title="${esc(lf.tooltip_sk || "")}">${esc(lf.cell_label_sk || "zneplatnené")}</span>`;
  }
  const ts = lf && lf.tick_ts != null && Number.isFinite(+lf.tick_ts) ? +lf.tick_ts : fallbackTs;
  if (ts == null || !Number.isFinite(+ts)) {
    return lf && lf.cell_label_sk && lf.cell_label_sk !== "–"
      ? `<span class="leg-fresh-pill ${esc(lf.tone || "neutral")}" data-fresh-zone="${esc(lf.reaction_zone || "")}" title="${esc(lf.tooltip_sk || "")}">${esc(lf.cell_label_sk)}</span>`
      : "–";
  }
  const t = +ts;
  const ageVal = _fallbackAge(t, n);
  const ageTxt = ageVal !== null ? ago(ageVal) : "–";
  const phase = lf ? lf.phase : "passive_catalog";
  const effUntil = lf && lf.effective_until != null ? lf.effective_until : (fresh.effective_until ?? "");
  const prefix = phase === "confirmed"
    ? (lf.reaction_zone === "expired" ? "vypršalo " : "potvrdené ")
    : phase === "estimated"
      ? (lf.reaction_zone === "expired" ? "vypršalo " : "overené ")
      : phase === "stale" ? "vypršalo "
      : phase === "revalidation_pending" ? "overuje sa · "
      : phase === "live" ? "LIVE "
      : "ponuka ";
  return `<span class="leg-age-cell"><span class="leg-fresh-pill ${esc(lf?.tone || "neutral")}" data-leg-cell-pill data-leg-book="${esc(lf?.bookmaker || "")}" data-leg-fresh-phase="${esc(phase)}" data-fresh-zone="${esc(lf?.reaction_zone || "")}" data-leg-fresh-ts="${t}" data-fresh-soft="${esc(fresh.reaction_soft_sec)}" data-fresh-hard="${esc(fresh.reaction_hard_sec)}" data-fresh-ttl="${esc(fresh.candidate_ttl_sec)}" data-fresh-pubmax="${esc(fresh.publish_max_age_sec)}" data-fresh-until="${effUntil !== null && effUntil !== "" ? esc(effUntil) : ""}" title="${esc(lf?.tooltip_sk || "")}"><span data-leg-cell-prefix>${esc(prefix)}</span><span data-quote-ts="${t}">${ageTxt}</span></span> <span class="dim">(${esc(fmtT(t))})</span></span>`;
}



// 100 = aktuálne overený resolver; po identity_valid_until sa 100 nesmie zobrazovať ani filtrovať
// do ďalšieho dotazu – rovnaká brána ako pri akčnosti (proofLive).
function arbScore(o, a, n) {
  const raw = o.match_confidence && Number.isFinite(o.match_confidence.score) ? o.match_confidence.score : null;
  if (raw !== 100) return raw;
  const proofLive = a.running && o.state === "active" && o.identity_verified && o.identity_valid_until > n;
  return proofLive ? 100 : null;
}

function arbFiltered(opps, a, n) {
  const min = parseFloat(S.af.min);
  const cmin = Number(S.af.conf);
  const list = (opps || []).filter((o) => {
    if (o.state !== "active") return false;   // aktívny zoznam nikdy nemieša zaniknuté epizódy
    if (a.execution?.two_only && o.legs?.length > 2) return false;
    if ((S.af.mode === "live") !== !!o.live && S.af.mode !== "all") return false;
    if (!isNaN(min) && o.profit < min) return false;
    if (S.af.onlyRealizable) {
      const okReal = typeof PrepPanel !== "undefined" ? PrepPanel.isRealizableLive(o, a, n) : Boolean(o.realizable && actionLive(o, n));
      if (!okReal) return false;
    }
    const sc = arbScore(o, a, n);
    return sc !== null ? sc >= cmin : cmin === 0;
  });
  const freshness = (o) => Math.min(...(o.legs || []).map((l) => l.updated || 0));
  if (S.af.sort === "profit") list.sort((x, y) => y.profit - x.profit);
  else if (S.af.sort === "conf") list.sort((x, y) => (arbScore(y, a, n) ?? -1) - (arbScore(x, a, n) ?? -1) || y.profit - x.profit);
  else if (S.af.sort === "fresh") list.sort((x, y) => freshness(y) - freshness(x));
  else list.sort((x, y) => (y.first_seen || 0) - (x.first_seen || 0));
  return list;
}

function manualReady(o, n) {
  return !o.live && o.state === "active" && o.manual_review_until > n && o.revalidation?.quotes_fresh === true
    && estimatedRvAllocs(o, o.preliminary_allocation);
}
function proofBadges(o, verified) {
  const tiers = o.settlement_tiers || {};
  const blocked = o.settlement === "incompatible" || o.settlement_status === "incompatible" || tiers.completed === "incompatible";
  const completed = tiers.completed === "verified";
  const exception = !o.live && !blocked && completed && o.settlement_warning
    ? `<span class="tag warn">⚠️ ${esc(o.settlement_warning)}</span>` : "";
  const postponed = tiers.postponement === "verified";
  const rules = blocked ? "Nekompatibilné pravidlá · nepoužiť" : completed
    ? "✅ Pravidlá dohraného zápasu zhodné" : "⚠️ Neoverené pravidlá dohraného zápasu";
  const delay = postponed ? "✅ Odklad a prerušenie: zhodné pravidlá"
    : tiers.postponement === "different" ? "⚠️ Rozdiel pri odložení alebo prerušení zápasu"
    : "⚠️ Odklad a prerušenie: neoverené pravidlá";
  return `<span class="tag ${blocked ? "bad" : completed ? "ok" : "warn"}" title="${esc(o.settlement_warning_reason || "")}">${rules}</span>
    ${exception}
    <span class="tag ${postponed ? "ok" : "warn"}">${delay}</span>
    <span class="tag ${verified ? "ok" : "warn"}">${verified ? "✅ Overená identita" : "⚠️ Diagnostický zápas — skontroluj tímy a výkop"}</span>`;
}
const feedbackLabels = { compatible:"Kompatibilné pravidlá", incompatible:"Nekompatibilné pravidlá",
  correct_match:"Správny zápas", wrong_match:"Zlý zápas" };
const votes = new Map();
function feedbackControls(id) {
  const key = JSON.stringify(id);
  const saved = votes.get(key) || {};
  return `<div class="opp-f" data-feedback="${esc(key)}">${["rules", "match"].map((dim, i) =>
    Object.entries(feedbackLabels).slice(2*i, 2*i+2).map(([v, label]) =>
      `<button class="btn" data-vote="${v}" data-dimension="${dim}" aria-pressed="${saved[dim]?.decision === v}">${label}</button>`).join("")).join("")}
    <button class="btn" data-note title="Pridať poznámku k najbližšiemu hodnoteniu">Poznámka</button>
    <span class="tag" data-saved>${esc(savedLabels(saved))}</span></div>`;
}
function savedLabels(saved) {
  const names = [saved.rules, saved.match].filter(Boolean).map(r => feedbackLabels[r.decision]);
  return names.length ? `Uložené: ${names.join(" · ")}` : "";
}
function rememberVote(row) {
  const ids = [{key:row.key, episode_since:row.episode_since}];
  if (row.episode_id) ids.push({episode_id:row.episode_id});
  for (const id of ids) {
    const k = JSON.stringify(id), saved = votes.get(k) || {};
    for (const dim of ["rules", "match"]) {
      const v = row.dimension === dim ? row : row[dim];
      if (v && (!saved[dim] || saved[dim].id < v.id)) saved[dim] = v;
    }
    votes.set(k, saved);
  }
}
function paintVotes() {
  for (const box of $$('[data-feedback]')) {
    const saved = votes.get(box.dataset.feedback);
    if (!saved) continue;
    const lbl = savedLabels(saved);
    const savedEl = box.querySelector('[data-saved]');
    if (savedEl) savedEl.textContent = lbl;
    const sumTag = box.closest?.("details.opp-fb-d")?.querySelector?.("[data-saved-summary]");
    if (sumTag) sumTag.textContent = lbl;
    for (const b of box.querySelectorAll('[data-vote]')) b.setAttribute('aria-pressed', String(saved[b.dataset.dimension]?.decision === b.dataset.vote));
  }
}
async function loadVotes(el) {
  const missing = Array.from(el.querySelectorAll?.('[data-feedback]') || [], b => b.dataset.feedback).filter(k => !votes.has(k));
  try {
    while (missing.length) {
      const q = new URLSearchParams();
      const batch = missing.splice(0, 20);
      for (const k of batch) {
        const id = JSON.parse(k);
        if (id.episode_id) q.append('episode_id', id.episode_id);
        else { q.append('key', id.key); q.append('since', id.episode_since); }
      }
      const result = await api('/api/arb/feedback?' + q);
      if (!result.enabled) return;
      for (const k of batch) if (!votes.has(k)) votes.set(k, {});
      for (const row of result.feedback) rememberVote(row);
    }
    paintVotes();
  } catch { /* Dočasne nedostupná história hodnotení neblokuje kurzy. */ }
}
let feedbackNote = null;
function pairLegs(o) {
  return o.legs.map(x => [x.bookmaker, x.source, x.fixture, x.market_id, x.selection_id, x.outcome, x.price,
    x.event_name, x.market_name, x.selection_name, x.native_start, x.native_competition]);
}
function captureArbFocus(container) {
  try {
    const ae = document.activeElement;
    if (!ae || ae === document.body || !container?.contains?.(ae)) return null;
    const oppEl = ae.closest?.(".opp");
    const oppKey = oppEl?.dataset?.oppKey || oppEl?.getAttribute?.("data-opp-key") || "";
    if (!oppKey) return null;
    const det = ae.closest?.("details[data-panel]");
    const tr = ae.closest?.("tr[data-leg-idx]");
    return {
      oppKey,
      tag: String(ae.tagName || "").toLowerCase(),
      panel: det?.dataset?.panel || det?.getAttribute?.("data-panel") || "",
      legIdx: tr?.dataset?.legIdx ?? tr?.getAttribute?.("data-leg-idx") ?? "",
      openPrep: ae.getAttribute?.("data-open-prep"),
      calc: ae.getAttribute?.("data-calc"),
      reval: ae.getAttribute?.("data-reval-opp"),
      incorrect: ae.getAttribute?.("data-incorrect-match"),
      vote: ae.getAttribute?.("data-vote"),
      dim: ae.getAttribute?.("data-dimension"),
      note: ae.hasAttribute?.("data-note") ? true : false,
      pair: ae.hasAttribute?.("data-pair") ? true : false,
      hud: ae.hasAttribute?.("data-hud") ? true : false,
      slip: ae.hasAttribute?.("data-slip") ? true : false,
      attempt: ae.getAttribute?.("data-attempt"),
      href: ae.getAttribute?.("href"),
    };
  } catch {
    return null;
  }
}

function restoreArbFocus(container, spec) {
  if (!spec || !container) return;
  try {
    const cards = Array.from(container.querySelectorAll?.(".opp") || []);
    const card = cards.find((c) => (c.dataset?.oppKey || c.getAttribute?.("data-opp-key")) === spec.oppKey);
    if (!card) return;
    let target = null;
    if (spec.tag === "summary" && spec.panel) {
      target = card.querySelector?.(`details[data-panel="${spec.panel}"] > summary`) || card.querySelector?.(`details[data-panel="${spec.panel}"] summary`);
    } else if (spec.openPrep != null) {
      target = card.querySelector?.("[data-open-prep]");
    } else if (spec.calc != null) {
      target = card.querySelector?.("[data-calc]");
    } else if (spec.reval != null) {
      target = card.querySelector?.("[data-reval-opp]");
    } else if (spec.incorrect != null) {
      target = card.querySelector?.("[data-incorrect-match]");
    } else if (spec.pair) {
      target = card.querySelector?.("[data-pair]");
    } else if (spec.vote && spec.dim) {
      target = card.querySelector?.(`[data-vote="${spec.vote}"][data-dimension="${spec.dim}"]`);
    } else if (spec.note) {
      target = card.querySelector?.("[data-note]");
    } else if (spec.legIdx !== "") {
      const row = card.querySelector?.(`tr[data-leg-idx="${spec.legIdx}"]`);
      if (row) {
        if (spec.hud) target = row.querySelector?.("button[data-hud]");
        else if (spec.slip) target = row.querySelector?.("button[data-slip]:not([data-hud])") || row.querySelector?.("button[data-slip]");
        else if (spec.attempt) target = row.querySelector?.(`button[data-attempt="${spec.attempt}"]`);
        else if (spec.href) target = Array.from(row.querySelectorAll?.("a") || []).find((a) => a.getAttribute?.("href") === spec.href) || null;
      }
    } else if (spec.href) {
      target = Array.from(card.querySelectorAll?.("a") || []).find((a) => a.getAttribute?.("href") === spec.href) || null;
    }
    if (target && typeof target.focus === "function") {
      try { target.focus({ preventScroll: true }); }
      catch { target.focus(); }
    }
  } catch { /* Node VM safe */ }
}

function renderArbList() {
  const a = S.arb, el = $("#arblist");
  if (!a || !el) return;
  const n = now();
  const opened = new Set($$("#arblist details.conf-d[open]").map(d => `${d.closest?.(".opp")?.dataset?.oppKey || ""}\0${d.dataset?.panel || "conf"}`));
  const focusSpec = captureArbFocus(el);
  const allActive = (a.opportunities || []).filter((o) => o.state === "active");
  const list = arbFiltered(a.opportunities, a, n);
  const pend = S.af.onlyRealizable ? [] : arbPendingFiltered(a.pending).filter(o => !a.execution?.two_only || !(o.legs?.length > 2));
  $('#manual-calc')?.refresh?.(a,n);
  globalThis.PrepPanel?.syncFromArb?.(a, n);
  const cnt = $("#afcount");
  const ready = [], waiting = [], detected = [];
  for (const o of list) {
    const confirmed = o.revalidation?.status === "confirmed" && actionLive(o, n)
      && o.identity_verified && o.identity_valid_until > n && o.settlement === "verified" && o.allocation?.guarantee_safe;
    if (a.running && (confirmed || manualReady(o, n))) ready.push(o);
    else if (a.running && o.revalidation?.status === "refreshing") waiting.push(o);
    else detected.push(o);
  }
  const realCount = a.feasibility_summary && Number.isFinite(Number(a.feasibility_summary.realizable_count))
    ? ` · realizovateľné ${Number(a.feasibility_summary.realizable_count)}` : "";
  if (cnt) cnt.textContent = `${list.length}/${allActive.length}${realCount} · ${pend.length} Scanner`;
  const cards = rows => rows.map(o => oppCard(o, a, n, opened)).join("");
  const parts = [
    `<h4 class="arb-group-h">Potvrdené a ručne kontrolovateľné aktívne príležitosti (${ready.length})</h4>`,
    cards(ready) || '<div class="card note arb-empty-note">Žiadne čerstvo preverené kurzy pre zvolené filtre.</div>',
  ];
  if (waiting.length) {
    parts.push(`<h4 class="arb-group-h">Čaká na revalidáciu (${waiting.length})</h4>`, cards(waiting));
  }
  if (detected.length || pend.length) {
    parts.push(`<h4 class="arb-group-h">Zachytené kandidáty (${detected.length + pend.length})</h4>`, cards(detected), pend.map(p => pendingCard(p, n)).join(""));
  }
  el.innerHTML = parts.join("");
  applyKbdSelectedCard({ scroll: false });
  restoreArbFocus(el, focusSpec);
  loadVotes(el);
}

// Kandidáti Scannera (server: `pending`): kurzy nôh sú práve v ponuke, ale Inspector ich neoveril.
// Neakčné: bez vkladov a revalidácie, iba samostatná kontrola ponuky.
function arbPendingFiltered(rows) {
  if (S.af.mode === "live") return [];
  const min = parseFloat(S.af.min);
  // Kandidáti zo Scannera nemajú skóre.
  // neoverené párovanie nesú výslovne ako tag na karte
  const list = (rows || []).filter((p) => isNaN(min) || (p.profit ?? -Infinity) >= min);
  const fresh = (p) => Math.min(...(p.legs || []).map((l) => l.confirmed_at || 0));
  const by = { profit: (p) => p.profit || 0, fresh, new: (p) => p.since || 0 }[S.af.sort] || ((p) => p.profit || 0);
  return list.sort((x, y) => by(y) - by(x));
}
function pendingCard(p, n) {
  const ev = p.event || {};
  const title = `${esc(ev.home || "?")} – ${esc(ev.away || "?")}`;
  const legs = (p.legs || []).map((l) => `<tr><td>${esc(l.outcome || "")}</td><td><b>${esc(l.bookmaker || "")}</b></td>`
    + `<td class="mono">${l.price != null ? fmtN2(+l.price) : "–"}</td><td class="dim">kurz v ponuke ${l.confirmed_at ? `pred ${ago(Math.max(0, n - l.confirmed_at))}` : "–"}</td>`
    + `<td>${attemptActions(l, ev, "Neoverené: zhoda zápasu alebo pravidlá vyhodnotenia nemusia sedieť.", null, p.live)}</td></tr>`).join("");
  return `<div class="opp pending" data-pending-key="${esc(p.group_key || p.key || "")}">
    <div class="opp-h"><span class="pct">${p.profit != null ? `${fmtN2(+p.profit)} %` : "–"}</span>
      <div style="flex:1;min-width:220px"><div class="t">${title}</div>
        <div class="s">${esc(ev.sport || "")}${ev.league ? ` · ${esc(ev.league)}` : ""} · trh <b>${esc(p.label || p.market || "")}</b>${ev.start ? ` · začiatok ${esc(fmtFull(+ev.start))}` : ""}</div></div>
      <span class="tag warn">Scanner · bez overenia kurzov</span>${proofBadges(p, p.identity_verified && p.identity_valid_until > n)}</div>
    <table class="tbl arb-legs reference"><thead><tr><th>Výsledok</th><th>Stávkovka</th><th>Kurz</th><th>Čerstvosť</th><th>Akcia</th></tr></thead><tbody>${legs}</tbody></table>
    <div class="opp-f">aktívne od ${esc(fmtFull(+p.since))} · zdroj Scanner · nie je to overená ani akčná arbitráž</div></div>`;
}


const eventSites = {
  FortunaSK: ["Fortuna", /^https:\/\/www\.ifortuna\.sk\/stavkovanie\/(?:[a-z0-9-]+\/){3}[a-z0-9-]+\?filter=all&tab=offer$/],
  NikeSK: ["Niké", /^https:\/\/www\.nike\.sk\/tipovanie\/zapas\/([1-9]\d*)$/],
  Tipos: ["Tipos", /^https:\/\/tipkurz\.etipos\.sk\/zapas\/([1-9]\d*)cxx\d+$/],
  Synottip: ["SYNOTtip", /^https:\/\/sport\.synottip\.sk\/zapas\/([1-9]\d*)cxx\d+$/],
  Stake: ["Stake", /^https:\/\/stake\.com\/sports\/(?:[a-z0-9_-]+\/){3}[a-z0-9_-]+$/],
  TipsportSK: ["Tipsport", /^https:\/\/www\.tipsport\.sk\/kurzy\/zapas\/[a-z0-9-]+\/([1-9]\d*)$/],
  MonacoBetSK: ["MonacoBet", /^https:\/\/kurzy\.monacobet\.sk\/kurzy$/],
};
function validSlip(l, dl) {
  if (dl.capabilities?.prefill_betslip !== true || !dl.betslip_url) return false;
  if (l.bookmaker === "FortunaSK") {
    const opt = /^ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+$/.exec(l.selection_id);
    return opt && l.fixture === `ufo:mtch:${opt[1]}` && l.market_id === `ufo:mkt:${opt[1]}-${opt[2]}`
      && dl.betslip_url === `${dl.event_url}&productSelections=PREMATCH-${encodeURIComponent(l.selection_id)}`;
  }
  return l.bookmaker === "NikeSK" && [l.fixture, l.market_id, l.selection_id].every(
    id => typeof id === "string" && /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id)))
    && dl.betslip_url === `${dl.event_url}?betId=${l.market_id}&selectionCode=${l.selection_id}`;
}
function guestPick(l, url) {
  const teams = l.event_name?.split(" - ");
  if (!l.selection_name || teams?.length !== 2 || !teams.every(Boolean) || teams[0] === teams[1]) return false;
  if (l.bookmaker === "TipsportSK") {
    return [l.market_id, l.selection_id].every(id => /^[1-9]\d*$/.test(id))
      && (l.type_id !== "WINNER_WHOLE_MATCH" || ["1", "0", "2", "10", "02"].includes(l.selection_name));
  }
  if (l.bookmaker !== "Stake" || l.market_id !== `${l.fixture}:mkt${l.type_id}` ||
      !url.split("/").at(-1).startsWith(`${l.native_start * 1000}-`)) return false;
  if (l.type_id === "412") return l.market_name === "Total (Incl. Overtime and Penalties)"
    && /^(Over|Under) \d+(\.\d+)?$/.test(l.selection_name)
    && l.selection_id === (l.selection_name.startsWith("Over ") ? "12" : "13");
  if (l.type_id === "406" && l.market_name === "Winner (Incl. Overtime and Penalties)")
    return ({"4":teams[0], "5":teams[1]})[l.selection_id] === l.selection_name;
  return l.type_id === "1" && l.market_name === "1x2"
    && ({"1":teams[0], "2":"Draw", "3":teams[1]})[l.selection_id] === l.selection_name;
}
function eventAction(l, o, index, n) {
  const dl = l.deep_link;
  const site = Object.hasOwn(eventSites, l.bookmaker) && eventSites[l.bookmaker];
  if (!site || !dl || dl.schema !== "surebet-deeplink/1" || dl.bookmaker !== l.bookmaker
      || !l.fixture || dl.native_event_id !== l.fixture || !l.market_id || dl.native_market_id !== l.market_id
      || !l.selection_id || dl.native_selection_id !== l.selection_id
      || dl.limitations?.includes("unverified_or_not_actionable")) {
    return null;
  }
  const route = typeof dl.event_url === "string" ? site[1].exec(dl.event_url) : null;
  const hasEventUrl = Boolean(route && (!route[1] || route[1] === l.fixture) && dl.capabilities?.event_link === true);
  const monacoPortalNoEventLink = l.bookmaker === "MonacoBetSK"
    && dl.event_url == null
    && dl.capabilities?.event_link !== true;
  if (!hasEventUrl && !monacoPortalNoEventLink) {
    return null;
  }
  const pick = `${site[0]} · ${l.event_name || l.fixture} · ${l.market_name || l.market_id} › ${l.selection_name || l.selection_id}`;
  const label = esc(`Otvoriť ${pick} (nová karta)`);
  const event = hasEventUrl
    ? `<a class="btn event-action" href="${esc(dl.event_url)}" target="_blank" rel="noopener noreferrer" aria-label="${label}" title="${label}">${I.ext} Otvoriť zápas</a>`
    : "";
  if (!Number.isFinite(l.native_start) || l.native_start <= n) return event || null;
  const matrixPick = typeof PrepPanel !== "undefined" && typeof PrepPanel.supportsMatrixPick === "function"
    ? PrepPanel.supportsMatrixPick(l, o, dl.event_url) : null;
  const nativePick = matrixPick !== null
    ? (["Tipos", "Synottip"].includes(l.bookmaker) && matrixPick)
    : (["Tipos", "Synottip"].includes(l.bookmaker) && o.event?.sport === "soccer"
      && l.type_id === "19" && l.market_name === "Zápas" && (["1","X","2"].includes(l.selection_name)
        || (l.bookmaker === "Synottip" && l.selection_name === "0" && l.outcome === "draw"))
      && l.native_competition && [l.market_id, l.selection_id].every(id => /^[1-9]\d*$/.test(id)));
  const guestOk = matrixPick !== null
    ? (["TipsportSK", "Stake", "MonacoBetSK"].includes(l.bookmaker) && matrixPick)
    : guestPick(l, dl.event_url);
  const episode = imEpisodeOf(o);
  if (!episode || (!nativePick && !guestOk && !validSlip(l, dl))) return event || null;
  // Po potvrdení dostane lokálny Chrome iba identitu, nie importnú URL z DOM.
  const request = { key: o.key, episode, index, until: Math.min(o.actionable_until, o.identity_valid_until, l.native_start),
    legs: pairLegs(o) };
  const attrs = `data-slip="${esc(JSON.stringify(request))}" data-pick="${esc(pick)} · ${price(l.price)}"`;
  return `<div class="leg-actions">${event ? `${event}\n    ` : ""}<button type="button" class="btn event-action" ${attrs} data-hud aria-label="Ručná kontrola: ${esc(pick)}">Kontrola v profile</button>
    <button type="button" class="btn event-action" ${attrs} aria-label="Predvyplniť tiket: ${esc(pick)}">Predvyplniť ako hosť</button></div>`;
}

function attemptActions(l, ev, warning, link, live) {
  const {bookmaker, source, fixture, market_id, selection_id, outcome, price, event_name,
    market_name, selection_name, type_id, native_start, native_competition} = l;
  const leg = {bookmaker, source, fixture, market_id, selection_id, outcome, price, event_name,
    market_name, selection_name, type_id, native_start, native_competition};
  const title = [bookmaker, event_name || [ev.home, ev.away].filter(Boolean).join(" – "),
    l.betLabel || [market_name, selection_name || outcome].filter(Boolean).join(" › ")].filter(Boolean).join(" · ");
  const payload = {leg, live: !!live, title, warning};
  return `<div class="leg-actions" data-reference="${esc(JSON.stringify(payload))}">
    ${link || `<button type="button" class="btn event-action" data-attempt="open">${live ? "Otvoriť ponuku" : "Otvoriť zápas"}</button>`}
    <button type="button" class="btn event-action" data-attempt="pick">Skúsiť predvyplniť tiket</button></div>`;
}

function attemptResult(original, result) {
  const yes = x => x === true ? "áno" : x === false ? "nie" : "nepotvrdené";
  const odds = x => Number.isFinite(x) ? x.toFixed(2) : "nezistený";
  const changed = Number.isFinite(original) && Number.isFinite(result.price) && original !== result.price;
  return [result.message, `${changed ? "Kurz sa zmenil. " : ""}Inspector → stávkovka: ${odds(original)} → ${odds(result.price)}`,
    `Zhoda zápasu: ${yes(result.event)} · trhu: ${yes(result.market)} · výberu: ${yes(result.selection)}`,
    `Pridané na tiket: ${yes(result.added)}`, "Pôvodný výpočet nie je zárukou zisku. Skontroluj tiket. Stávka nebola podaná."].join("\n");
}

function oppCard(o, a, n, opened) {
  const ev = o.event || {};
  const stale = !a.running && o.state === "active";
  const verified = a.running && o.state === "active" && o.identity_verified && o.identity_valid_until > n;
  const prov = !!o.identity_provisional;
  const isLive = !!o.live;
  const rv = o.revalidation || { status: "detected" };
  const rvStatus = rv.status || "detected";
  const alloc = oppAllocation(o);
  const nums = allocNumbers(alloc, o);
  const genuineLive = isGenuineLiveAlloc(o, alloc);
  const settStatusEarly = o.settlement_status || (o.settlement === "verified" ? "compatible" : o.settlement === "incompatible" ? "incompatible" : "unknown");
  const expiredEarly = !(o.state === "active" && verified) && (o.state !== "active" || rvStatus === "invalidated" || (o.identity_valid_until && o.identity_valid_until <= n));
  const actionUntil = actionableUntilOf(o);
  const actionExpired = o.actionable === true && !(actionUntil !== null && actionUntil > n);
  const prelimBlocked = o.state !== "active" || !a.running || expiredEarly || actionExpired || rvStatus === "invalidated" || settStatusEarly === "incompatible";
  const estimated = rvStatus === "estimated";
  const manual = a.running && manualReady(o, n);
  const estimatedAlloc = manual || (o.manual_review_until === undefined && estimated && estimatedRvAllocs(o, alloc));
  const prelim = !genuineLive && !prelimBlocked && isPrelimAlloc(o, alloc) && !!nums && o.allocation !== alloc && (!estimated || estimatedAlloc);
  const guaranteedAlloc = ((rvStatus === "confirmed" || genuineLive) && !!nums && nums.guaranteed);
  const confirmedUnguaranteed = (rvStatus === "confirmed" && o.actionable === true && actionLive(o, n) && !!nums && !nums.guaranteed && !prelimBlocked);
  const actionable = verified && o.actionable && !prov && guaranteedAlloc && nums.valid && actionLive(o, n);
  const showStakes = actionable || prelim || confirmedUnguaranteed;
  const mcf = o.match_confidence;
  const rawScore = mcf && Number.isFinite(mcf.score) ? mcf.score : null;
  const demoted = rawScore === 100 && !verified;
  const score = demoted ? null : rawScore;
  const confCls = score === null ? "unknown" : score >= 100 ? "ok" : score >= 80 ? "warn" : "bad";
  const confTitle = score === null
    ? (demoted ? "Skóre 100 % bolo stiahnuté: platnosť overenia zápasu vypršala (obnoví sa až ďalším potvrdením)."
      : "Server neposlal skóre istoty – riadok nie je aktuálne overený.")
    : `Istota párovania ${score} %: 100 % = aktuálne overený resolver, 0–99 = diagnostické dôkazy. Nevyjadruje čerstvosť ani povolenie stávky.`;
  const pairs = mcf && Array.isArray(mcf.pairs) ? mcf.pairs : [];
  const pairRow = (p) => {
    const sup = (p.support || []).map((x) => `<span class="tag ok">${esc(x)}</span>`).join("");
    const miss = (p.missing || []).map((x) => `<span class="tag bad">${esc(x)}</span>`).join("");
    const k = Number(p.kickoff_seconds);
    return `<tr><td class="mono">${esc(p.a)}</td><td class="mono">${esc(p.b)}</td>
      <td class="num mono">${esc(p.score === 100 && !verified ? "–" : (p.score ?? "–"))}</td>
      <td>${p.orientation === "swapped" ? "domáci/hostia prehodené" : "rovnaké poradie"}</td>
      <td class="num mono">${esc(p.home ?? "–")}</td><td class="num mono">${esc(p.away ?? "–")}</td>
      <td class="num mono">${Number.isFinite(k) ? `${k > 0 ? "+" : ""}${esc(k)} s` : "–"}</td>
      <td>${sup || '<span class="dim">–</span>'}</td><td>${miss || '<span class="dim">–</span>'}</td></tr>`;
  };
  const rvLegs = Array.isArray(rv.legs) ? rv.legs : [];
  const rvLegFor = (l, i) => rvLegs.find((x) => legMatches(x, l)) || null;
  const expiredCard = actionExpired || (!(o.state === "active" && verified) && (o.state !== "active" || rvStatus === "invalidated" || (o.identity_valid_until && o.identity_valid_until <= n)));
  const rvTag = expiredCard
      ? `<span class="tag bad" title="Platnosť vypršala alebo bola zneplatnená – bez akcie, len záznam.">expirovaná${rvStatus === "invalidated" && rv.reason ? ` · ${esc(rv.reason)}` : ""}</span>`
      : isLive
        ? (rvStatus === "confirmed" ? (actionLive(o, n) ? `<span class="tag ok" title="Manuálne overenie pre LIVE sa neponúka; stav nižšie je posledné potvrdenie servera.">potvrdená</span>` : `<span class="tag stale" title="Akčná platnosť vypršala alebo chýba – bez akcií.">potvrdenie zamietnuté</span>`) : rvStatus === "invalidated" ? `<span class="tag bad" title="Revalidácia neprešla: ${esc(rv.reason || "invalidated")}">zneplatnená</span>` : "")
        : estimated
          ? `<span class="tag warn" title="Odhad z čerstvých cien bez potvrdenia garancie – zisk je odhad, nie potvrdený.">${estimatedAlloc ? "odhad · podmienené" : "odhad"}${rv.estimated_profit != null ? ` (${Number(rv.estimated_profit).toFixed(2)} % odhad)` : ""}</span>`
        : rvStatus === "confirmed"
        ? (actionLive(o, n) ? `<span class="tag ok" title="Čerstvo overené kurzy (${esc(rv.reason || "confirmed")})">potvrdená${rv.confirmed_profit != null ? ` (${Number(rv.confirmed_profit).toFixed(2)} %)` : ""}</span>` : `<span class="tag stale" title="Server nepotvrdil akčnosť (dôkaz zamietnutý) – bez garancie a bez akcií.">potvrdenie zamietnuté</span>`)
        : rvStatus === "refreshing"
          ? `<span class="tag warn" title="Prebieha prioritné overenie kurzov u stávkoviek">overuje sa…</span>`
          : rvStatus === "invalidated"
            ? `<span class="tag bad" title="Revalidácia neprešla: ${esc(rv.reason || "invalidated")}">zneplatnená${rv.reason ? ` (${esc(rv.reason)})` : ""}</span>`
            : `<span class="tag stale" title="Príležitosť zistená, čaká na potvrdenie kurzov">detekovaná</span>`;
  const settStatus = o.settlement_status || (o.settlement === "verified" ? "compatible" : o.settlement === "incompatible" ? "incompatible" : "unknown");
  const settBanner = proofBadges(o, verified);
  const displayProfit = ((guaranteedAlloc || confirmedUnguaranteed) && nums.roi !== null) ? nums.roi
    : (guaranteedAlloc && rv.confirmed_profit != null ? rv.confirmed_profit : (prelim && nums.roi !== null ? nums.roi : o.profit));
  const ROUND_LABEL = { as_allocated: "bez prepočtu zaokrúhlenia", cents_recomputed: "prepočítané na centy", step_rounding_recomputed: "zaokrúhlené na krok vkladu" };
  const prelimNote = manual ? `<span class="tag warn">Ručná kontrola · bez garancie</span>` : prelim ? `<span class="tag stale" title="${estimated ? "Odhadnuté vklady z čerstvých (repriced) cien – nie sú potvrdené revalidáciou ani kryté garanciou. Pred stávkou over kurzy." : "Podmienená allokácia z aktuálnych kandidátnych cien. Nie je potvrdená revalidáciou – pred stávkou over kurzy. Bez garancie."}">${estimated ? "odhadnuté vklady · bez garancie" : "podmienené vklady · bez garancie"}</span>` : "";
  const allocSummary = showStakes && nums ? `<div class="alloc-line">
      <span>${prelim ? (estimated ? "odhadnutý vklad spolu" : "podmienený vklad spolu") : "vklad spolu"} <b>${fmtMoney(nums.total)}</b></span>
      <span>najhoršia výplata <b>${fmtMoney(nums.worstPayout)}</b></span>
      <span>zisk <b>${fmtMoney(nums.worstProfit)}</b> (ROI ${fmtN2(nums.roi)} %)</span>
      ${nums.theoreticalPct !== null ? `<span>teoreticky ${fmtN2(nums.theoreticalPct)} %</span>` : ""}
      ${nums.deltaPct !== null ? `<span title="Rozdiel po zaokrúhlení voči teoretickému zisku">delta ${fmtN2(nums.deltaPct)} %</span>` : ""}
      ${alloc.rounding_note ? `<span class="dim">${esc(ROUND_LABEL[alloc.rounding_note] || alloc.rounding_note)}</span>` : ""}
      ${nums.guaranteed && actionable ? '<span class="tag ok" title="Všetky stavy kryjú vklad aj minimálny zisk; predpokladá platné kurzy v čase stávky.">zisk krytý vo všetkých stavoch</span>' : prelim ? prelimNote : '<span class="tag warn" title="Podmienky garancie nie sú splnené – pozri obmedzenia.">bez garancie</span>'}
      ${nums.constraints && nums.constraints.length ? `<span class="dim">obmedzenia: ${esc([].concat(nums.constraints).join(", "))}</span>` : ""}
      ${nums.uncertainty && nums.uncertainty.length ? `<span class="dim">neistota: ${esc([].concat(nums.uncertainty).join(", "))}</span>` : ""}
    </div>` : "";
  const statesTable = showStakes && nums && Array.isArray(nums.states) && nums.states.length
    ? `<details class="conf-d" data-panel="states"${opened && opened.has(`${o.key}\0states`) ? " open" : ""}><summary>Výplaty podľa výsledkov (${nums.states.length})</summary>
      <table class="tbl"><tr><th>Výsledok</th><th class="num">Výplata</th><th class="num">Zisk €</th><th class="num">Zisk %</th></tr>
      ${nums.states.map((s) => `<tr><td class="mono">${esc(s.state)}</td><td class="num mono">${fmtMoney(s.payout)}</td><td class="num mono">${fmtMoney(s.profit_eur)}</td><td class="num mono">${fmtN2(s.profit_pct)} %</td></tr>`).join("")}</table></details>` : "";
  const canNavigate = actionable && o.actionable === true && o.identity_verified === true
    && !isLive && !o.pending_recheck && settStatus === "compatible" && !nums.preliminary;
  let hasEventLink = false;
  const rawLegs = o.legs || [];
  const techOrder = !isLive && settStatus !== "incompatible"
    && Array.isArray(o.feasibility?.technical?.storno_order)
    && o.feasibility.technical.storno_order.length === rawLegs.length
    ? o.feasibility.technical.storno_order : null;
  const assistedOrder = !isLive && settStatus !== "incompatible" && typeof Assisted !== "undefined" && rawLegs.length
    ? Assisted.ordered(rawLegs) : null;
  let legEntries = rawLegs.map((l, idx) => ({ l, idx, order: null }));
  if (techOrder) {
    legEntries = techOrder.map((so, pos) => {
      const origIdx = Number.isInteger(so.leg_index) && rawLegs[so.leg_index] ? so.leg_index : pos;
      return { l: rawLegs[origIdx] || rawLegs[pos], idx: origIdx, order: Number(so.order) || (pos + 1) };
    }).filter((e) => e.l);
  } else if (assistedOrder && assistedOrder.length === rawLegs.length) {
    legEntries = assistedOrder.map((al) => ({ l: rawLegs[al.index], idx: al.index, order: al.order })).filter((e) => e.l);
  }
  const fresh = oppFreshnessOf(o, a.execution, n);
  const legFreshItems = [];
  const legRows = legEntries.map(({ l, idx: i, order }) => {
    const al = allocLegFor(alloc, l);
    const rl = rvLegFor(l, i);
    const legPriceEarly = (al && al.price != null ? al.price : l.price);
    const stake = showStakes && al ? numOrNull(al.stake) : null;
    const payout = showStakes && al ? (numOrNull(al.payout) !== null ? numOrNull(al.payout) : (stake !== null && numOrNull(legPriceEarly) !== null ? Math.round(stake * numOrNull(legPriceEarly) * 100) / 100 : null)) : null;
    const link = canNavigate && eventAction(l, o, i, n);
    if (link && link.includes("<a ")) hasEventLink = true;
    const warning = (actionUntil && actionUntil <= n) || o.state === "expired" ? "Pôvodný kurz už nie je aktuálny."
      : canNavigate ? "Tento pokus neoveruje ostatné kurzy." : "Neoverené: zápas, pravidlá alebo kurz nemusia sedieť.";
    const legAction = attemptActions({...l, price:legPriceEarly}, ev, [warning, o.reason || o.revalidation?.reason].filter(Boolean).join(" "), link, isLive);
    const legPrice = legPriceEarly;
    const lf = legFreshnessOf(l, o, rl, al, a.execution, n);
    legFreshItems.push(lf);
    const age = legAgeCellHtml(lf, legQuoteTs(l, rl, al), fresh, n);
    const ordBadge = order ? `<span class="leg-ord leg-ord-${order === 1 ? "1" : "2"}" title="Storno poradie: ${order}. noha">${order}.</span> ` : "";
    return `<tr data-leg-idx="${i}"><td class="mono">${ordBadge}${esc(l.outcome)}</td><td><b>${esc(l.bookmaker)}</b></td>
      <td>${l.fixture ? `<a href="#/b/${enc(l.bookmaker)}/${enc(l.source)}/${enc(l.fixture)}">${esc(l.market_name || "?")} › ${esc(l.selection_name || "?")}</a>` : esc(l.selection_name || l.outcome || "?")}</td>
      <td class="num mono"><b>${price(legPrice)}</b></td>
      <td class="num mono"><b class="leg-stake">${stake !== null ? fmtMoney(stake) : "–"}</b>${prelim && stake !== null ? ' <span class="dim">*</span>' : ""}</td>
      <td class="num mono">${payout !== null ? fmtMoney(payout) : "–"}</td>
      <td class="mono">${age}</td><td>${legAction}</td></tr>`;
  }).join("");
  const prelimFoot = prelim ? `<div class="note opp-prelim-foot">* ${manual ? "Kurzy preverené. Over zápas, pravidlá a výšku vkladu. Bez garancie." : estimated ? "Odhadnutý vklad – vypočítaný z čerstvých (repriced) kurzov pri presnej zhode nôh, nepotvrdený revalidáciou. Bez garancie." : "Podmienený vklad – vypočítaný z aktuálnych kurzov, nepotvrdený revalidáciou. Bez garancie."}</div>` : "";
  const pairRisk = !isLive && a.execution && window.SurebetExecution?.calc?.evaluatePairRisk
    ? window.SurebetExecution.calc.evaluatePairRisk(o.legs || [], a.execution)
    : { blocks: [], warnings: [] };
  const freshBannerHtml = (!isLive && fresh.banner_sk)
    ? `<div class="banner ${fresh.tone === "bad" ? "bad" : "warn"}" data-fresh-banner>${I.warn}<div>${esc(fresh.banner_sk)}</div></div>`
    : "";
  const hasPolicyAlerts = Boolean(pairRisk.blocks.length || pairRisk.warnings.length || freshBannerHtml);
  const policySignalsHtml = !isLive
    ? `<div class="pol-opp-alerts" data-fresh-alerts-for="${esc(o.key)}"${hasPolicyAlerts ? "" : " hidden"}>${pairRisk.blocks.map((b) => `<div class="banner bad">${I.warn}<div><b>Blokované pravidlom:</b> ${esc(b.message)}</div></div>`).join("")}${pairRisk.warnings.map((w) => `<div class="banner warn">${I.warn}<div>${esc(w.message)}</div></div>`).join("")}<div data-fresh-banner-slot>${freshBannerHtml}</div></div>`
    : "";
  const freshUntil = fresh.effective_until != null ? Number(fresh.effective_until) : (actionUntil !== null ? Number(actionUntil) : null);
  const freshPillHtml = (!isLive && fresh.phase !== "invalidated")
    ? `<span class="tag ${esc(fresh.tag_class)}" data-fresh-pill data-opp-fresh-key="${esc(o.key)}" data-fresh-phase="${esc(fresh.phase)}" data-fresh-zone="${esc(fresh.reaction_zone || "")}" data-fresh-ts="${fresh.tick_ts ?? ""}" data-fresh-soft="${esc(fresh.reaction_soft_sec)}" data-fresh-hard="${esc(fresh.reaction_hard_sec)}" data-fresh-ttl="${esc(fresh.candidate_ttl_sec)}" data-fresh-pubmax="${esc(fresh.publish_max_age_sec)}" data-fresh-est="${fresh.phase === "estimated_window" || estimated ? "1" : "0"}" data-fresh-until="${freshUntil !== null ? freshUntil : ""}" title="${esc(fresh.tooltip_sk)}">${esc(fresh.badge_sk)}</span>`
    : "";
  const freshStripHtml = (!isLive && legFreshItems.length)
    ? `<div class="opp-fresh-strip" data-opp-fresh-strip><span class="opp-fresh-label">Čerstvosť nôh:</span>${legFreshItems.map((lf) => {
        const legUntil = lf.effective_until != null ? Number(lf.effective_until) : freshUntil;
        return `<span class="leg-fresh-pill ${esc(lf.tone || "neutral")}" data-leg-fresh-pill data-leg-book="${esc(lf.bookmaker)}" data-leg-fresh-phase="${esc(lf.phase)}" data-fresh-zone="${esc(lf.reaction_zone || "")}" data-leg-fresh-ts="${lf.tick_ts ?? ""}" data-fresh-soft="${esc(fresh.reaction_soft_sec)}" data-fresh-hard="${esc(fresh.reaction_hard_sec)}" data-fresh-ttl="${esc(fresh.candidate_ttl_sec)}" data-fresh-pubmax="${esc(fresh.publish_max_age_sec)}" data-fresh-until="${legUntil !== null ? legUntil : ""}" title="${esc(lf.tooltip_sk)}">${esc(lf.short_badge_sk)}</span>`;
      }).join("")}</div>`
    : "";
  const showStornoBar = !isLive && o.state === "active" && a.execution && a.running && !S.arbPollErr && !expiredCard && settStatus !== "incompatible" && !!assistedOrder;
  const stornoBarHtml = showStornoBar
    ? `<div class="opp-storno-bar">
        <div class="opp-storno-steps">${assistedOrder.map((l, idx) => `${idx > 0 ? '<span class="storno-arrow" aria-hidden="true">→</span>' : ""}<span class="storno-step"><span class="leg-ord leg-ord-${l.order === 1 ? "1" : "2"}">${l.order}.</span> <b>${esc(l.bookmaker)} · ${esc(l.instruction)}</b></span>`).join("")}</div>
        ${Assisted.hours(a.execution, n) ? "" : '<span class="tag bad">Mimo hodín podávania — nepodávať.</span>'}
        ${showStakes && rawLegs.length === 2 && rawLegs[0].bookmaker !== rawLegs[1].bookmaker ? `<button type="button" class="btn btn-sm" data-calc="${esc(o.key)}">Prepočítať celé eurá</button>` : ""}
      </div>`
    : "";
  const stornoLegalHtml = showStornoBar
    ? `<details class="conf-d opp-storno-legal" data-panel="storno"${opened && opened.has(`${o.key}\0storno`) ? " open" : ""}><summary>Podmienky storna</summary>
        <div class="opp-storno-legal-body">${assistedOrder.map((l) => `<div><b>${esc(l.bookmaker)} (${l.order}.):</b> ${esc(l.storno)}</div>`).join("")}</div></details>`
    : "";
  const confDetailsHtml = mcf
    ? `<details class="conf-d" data-panel="conf"${opened && (opened.has(`${o.key}\0conf`) || opened.has(o.key)) ? " open" : ""}><summary>istota párovania <b class="mono">${score === null ? "–" : esc(score)} %</b> · ${pairs.length} ${pairs.length === 1 ? "dvojica dôkazov" : "dvojíc dôkazov"}${prov ? " · diagnostické" : ""}</summary>
        <p class="note" style="margin:4px 0 6px">100 % = aktuálne overená identita zápasu. Nižšie skóre je iba diagnostické hodnotenie dôkazov, nie nameraná pravdepodobnosť, čerstvosť kurzu ani povolenie stávky.</p>
        ${pairs.length && !demoted ? `<table class="tbl"><tr><th>Natívny zápas A</th><th>Natívny zápas B</th><th class="num">Skóre</th><th>Orientácia</th><th class="num">Domáci</th><th class="num">Hostia</th><th class="num">Výkop</th><th>Dôkazy</th><th>Chýba</th></tr>${pairs.map(pairRow).join("")}</table>` : '<span class="dim">Žiadna aktuálna dvojica dôkazov.</span>'}</details>`
    : "";
  const fbId = !isLive && imEpisodeOf(o) ? { key: o.key, episode_since: imEpisodeOf(o) } : null;
  const fbSavedLbl = fbId ? savedLabels(votes.get(JSON.stringify(fbId)) || {}) : "";
  const feedbackDetailsHtml = fbId
    ? `<details class="conf-d opp-fb-d" data-panel="feedback"${opened && opened.has(`${o.key}\0feedback`) ? " open" : ""}><summary>Hodnotenie pravidiel a zhody${fbSavedLbl ? ` <span class="tag" data-saved-summary>${esc(fbSavedLbl)}</span>` : ' <span class="tag" data-saved-summary></span>'}</summary>${feedbackControls(fbId)}</details>`
    : "";
  const detailsStripHtml = (statesTable || confDetailsHtml || stornoLegalHtml || feedbackDetailsHtml)
    ? `<div class="opp-details-strip">${statesTable}${confDetailsHtml}${stornoLegalHtml}${feedbackDetailsHtml}</div>`
    : "";
  const proofUntil = manual ? o.manual_review_until : actionable ? Math.min(Number(o.identity_valid_until), actionUntil) : (verified ? Number(o.identity_valid_until) : null);
  const liveProofUntil = proofUntil !== null && Number.isFinite(proofUntil) && proofUntil > n ? Number(proofUntil) : null;
  return `<div class="opp ${o.state}" data-opp-key="${esc(o.key)}" ${liveProofUntil !== null ? `data-proof-until="${liveProofUntil}" data-action-until="${actionUntil !== null ? Number(actionUntil) : ""}"` : ""}>
      <div class="opp-h">
        <span class="pct">${fmtN2(displayProfit)} %</span>
        <div class="opp-head-main">
          <div class="opp-title-line">
            <span class="t">${o.live ? '<span class="live-b">LIVE</span> ' : ""}${esc(ev.home)} – ${esc(ev.away)}</span>
            ${typeof PrepPanel !== "undefined" ? PrepPanel.renderReturnBadge(o, n) : ""}
          </div>
          <div class="s">${esc(sportName(ev.sport))} · ${esc(ev.league)} · ${o.live ? esc(ev.score || "") : esc(fmtFull(ev.start))} · trh <b>${esc(o.label)}</b>${o.live ? ' · <span class="dim">LIVE – manuálne overenie sa neponúka</span>' : ""}</div>
        </div>
        <div class="opp-head-tags">
          ${manual ? '<span class="tag warn">Kurzy preverené · iba ručná kontrola</span>' : rvTag}
          ${freshPillHtml}
          ${pairRisk.blocks.length ? '<span class="tag bad">pár blokovaný pravidlom</span>' : pairRisk.warnings.length ? '<span class="tag warn">rizikový pár · bez online storna</span>' : ""}
          ${stale ? '<span class="tag stale">hľadanie zastavené</span>' : ""}
          ${prov ? `<span class="tag warn" title="Diagnostický riadok – pár nie je potvrdený overeným resolverom.">diagnostické</span>` : ""}
          ${o.high_roi_review ? `<span class="tag warn" title="ROI ≥ 20 %: automaticky zaradené do Review Queue s vynútenou revalidáciou.">ROI ≥ 20 % · review</span>` : ""}
          ${o.anomalies && o.anomalies.has_anomaly ? `<span class="tag warn" title="Cenová anomália vyžaduje čerstvé overenie: ${esc((o.anomalies.reasons || []).join(", "))}">${o.pending_recheck && !manual && !actionable ? "čaká na re-check" : "cenová anomália"}</span>` : ""}
          <span class="conf ${confCls}" title="${esc(confTitle)}">zhoda zápasu <b>${score === null ? "–" : esc(score)}</b> %</span>
        </div>
      </div>
      ${typeof PrepPanel !== "undefined" ? PrepPanel.renderActionableWindow(o, a, n) + PrepPanel.renderFeasibilityStrip(o, a, n) : ""}
      <div class="opp-proof-bar">${settBanner}</div>
      ${freshStripHtml}
      ${stornoBarHtml}
      ${allocSummary}
      ${policySignalsHtml}
      <table class="tbl arb-legs"><thead><tr><th>Výsledok</th><th>Stávkovka</th><th>Trh › výber</th><th class="num">Kurz</th><th class="num">Vklad</th><th class="num">Výplata</th><th>Vek kurzu</th><th>Akcia</th></tr></thead><tbody>${legRows}</tbody></table>${prelimFoot}
      ${hasEventLink ? '<div class="note event-note">„Otvoriť“ zobrazí iba zápas. Pred podaním skontroluj výber, kurz a vklad aj po prihlásení.</div>' : ""}
      <div class="opp-f">
        ${!isLive && o.state === "active" && typeof PrepPanel !== "undefined" ? `<button type="button" class="btn primary" data-open-prep="${esc(o.key)}" title="Otvoriť jednotný panel prípravy arbitráže pre všetky nohy">Pripraviť arbitráž</button>` : ""}
        ${!isLive && (manual || actionable) && o.legs.length === 2 && imEpisodeOf(o) ? `<button type="button" class="btn" data-pair="${esc(JSON.stringify({mode:"MANUAL",key:o.key,episode:imEpisodeOf(o),until:proofUntil,legs:pairLegs(o)}))}" title="Iba okná s kontrolnými kartami, bez zmeny tiketu a bez podania">Otvoriť obe nohy naraz</button>` : ""}
        ${(!isLive && actionable && (() => { try { return document.querySelector('meta[name="surebet-bettracker"]')?.content === "enabled"; } catch { return false; } })()) ? `<a class="btn btn-accent-ghost" href="/operator/bettracker/#bt=${enc(JSON.stringify({ key: o.key, inspector_since: imEpisodeOf(o) ?? o.first_seen ?? null, legs: (o.legs || []).map((x) => [x.bookmaker, x.source, x.fixture, x.market_id, x.selection_id, x.outcome, x.price, x.event_name, x.market_name, x.selection_name, x.native_start, x.native_competition]) }))}" title="Prenesie verejnú ponuku ako nedôveryhodný návrh do BetTrackera. Nič sa ešte nevyhodnotí ani nezapíše.">Skontrolovať vklady</a>` : ""}
        ${isLive ? "" : `<button type="button" class="btn" data-reval-opp="${esc(o.key)}" ${rvStatus === "refreshing" ? "disabled" : ""} title="Okamžite vyžiadať čerstvé potvrdenie kurzov dotknutých trhov">Overiť kurzy</button>`}
        ${rv.completed_at ? `<span class="dim opp-rv-meta">${rvStatus === "invalidated" ? "overenie zlyhalo" : estimated ? "odhad z" : rvStatus === "confirmed" ? "overené" : "pokus o overenie"} ${esc(fmtFull(+rv.completed_at))}${rv.timings?.total_ms != null ? ` · ${fmtN2(rv.timings.total_ms,0)} ms` : ""}</span>` : (rv.timings?.total_ms != null ? `<span class="dim opp-rv-meta">Front ${fmtN2(rv.timings.queue_wait_ms,0)} ms · zberače ${fmtN2(rv.timings.collector_roundtrip_ms,0)} ms · spolu ${fmtN2(rv.timings.total_ms,0)} ms</span>` : "")}
        <span class="spacer"></span>
        <button type="button" class="btn btn-ghost" data-incorrect-match="${esc(o.key)}" title="Nahlásiť chybnú zhodu zápasu do Review Queue a zabrániť opätovnému spárovaniu">Blokovať chybné párovanie…</button>
      </div>
      ${detailsStripHtml}
    </div>`;
}
// ------------------------------------------------------------------ história epizód (len na čítanie)
// Skupina = stabilná príležitosť (group_key). Epizódy sa nikdy nemiešajú s aktívnym stavom:
// historická epizóda nemá akčné tlačidlá ani odkazy na stávky, aj keď bola kedysi potvrdená.
function resetHistPage() {
  S.hist.req += 1; S.hist.epoch += 1; S.hist.deltaReq = (S.hist.deltaReq || 0) + 1; S.hist.deltaInFlight = false;
  Object.assign(S.hist, { groups: [], nextCursor: null, tailCursor: null, headCursor: null, revCursor: null,
    hasMore: false, truncated: false, loaded: false, err: null, moreErr: null, total: null,
    loading: false, loadingMore: false, lastDeltaAt: 0 });
}
const histKeyOf = (g) => (g && (g.group_key || g.key)) || null;
function histFiltersKey(h) {
  return [h.q || "", h.state || "all", h.endKind || "all", h.sport || "", h.bookmaker || "",
    h.min || "", h.live || "all", h.limit || 20].join("|");
}
function histQuery(mode, snap) {
  const h = snap || S.hist, p = new URLSearchParams();
  if (h.q) p.set("q", h.q);
  if (h.state && h.state !== "all") p.set("state", h.state);
  if (h.endKind && h.endKind !== "all") p.set("end_kind", h.endKind);
  if (h.sport) p.set("sport", h.sport);
  if (h.bookmaker) p.set("bookmaker", h.bookmaker);
  const min = parseFloat(h.min); if (!isNaN(min)) p.set("min_profit", String(min));
  if (h.live && h.live !== "all") p.set("live", h.live === "live" ? "1" : "0");
  p.set("limit", String(h.limit || 20));
  p.set("compact", "1");
  if (mode === "older") {
    if (h._cursor) p.set("cursor", h._cursor);
    else if (!snap && h.nextCursor) p.set("cursor", h.nextCursor);
  } else if (mode === "delta" && h._revCursor) p.set("rev_cursor", h._revCursor);
  return p.toString();
}
function histSnapshot(mode) {
  const h = S.hist;
  return { q: h.q, state: h.state, endKind: h.endKind, sport: h.sport, bookmaker: h.bookmaker,
    min: h.min, live: h.live, limit: h.limit || 20,
    _cursor: mode === "older" ? h.nextCursor : null,
    _revCursor: mode === "delta" ? h.revCursor : null,
    _fk: histFiltersKey(h), _epoch: h.epoch, _req: h.req };
}
function histScroller(el) {
  return (el && typeof el.closest === "function" && el.closest(".arb")) || null;
}
function histScrollAnchor() {
  const el = $("#histbody"); if (!el || typeof el.querySelectorAll !== "function") return null;
  const scroller = histScroller(el);
  const topEdge = scroller && typeof scroller.getBoundingClientRect === "function"
    ? scroller.getBoundingClientRect().top : 0;
  // Používateľ nad históriou (scroller na vrchu / feed pod zlomom): nekotvi.
  if (scroller && !(scroller.scrollTop > 0)) return null;
  if (!scroller && typeof window !== "undefined" && !(window.scrollY > 0)) return null;
  const anchors = [];
  for (const c of el.querySelectorAll("[data-group-key]")) {
    const r = typeof c.getBoundingClientRect === "function" ? c.getBoundingClientRect() : null;
    if (r && r.bottom > topEdge) anchors.push({ key: histKeyOf({ group_key: c.getAttribute && c.getAttribute("data-group-key") }), top: r.top });
  }
  return anchors.length ? anchors : null;
}
function histRestoreScroll(anchor) {
  if (!anchor || !(anchor.length || anchor.key)) return;
  const el = $("#histbody"); if (!el || typeof el.querySelectorAll !== "function") return;
  const list = Array.isArray(anchor) ? anchor : [anchor];
  const scroller = histScroller(el);
  for (const a of list) {
    if (!a || !a.key) continue;
    for (const c of el.querySelectorAll("[data-group-key]")) {
      if (!(c.getAttribute && c.getAttribute("data-group-key") === a.key)) continue;
      const r = typeof c.getBoundingClientRect === "function" ? c.getBoundingClientRect() : null;
      if (!r) break;
      if (scroller) scroller.scrollTop += r.top - a.top;
      else if (typeof window !== "undefined" && typeof window.scrollBy === "function") window.scrollBy(0, r.top - a.top);
      else if (typeof c.scrollIntoView === "function") c.scrollIntoView();
      return;
    }
  }
}
let histRenderQueued = false;
function histRenderSoon() {
  if (histRenderQueued) return; histRenderQueued = true;
  const flush = () => { histRenderQueued = false; if (S.route.view === "arb") renderArbHistory(); };
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(flush); else flush();
}
function histSortKeyOf(g) {
  const v = g && g.sort_key;
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}
function histSortGroups(list) {
  // Backend poradie je discovery sort_key DESC, group_key ASC. Sortuj len keď
  // ho riadky nesú; inak zachovaj poradie strán (staršie fixtúry/testy).
  if (!list.some((g) => histSortKeyOf(g) != null)) return list;
  return list.slice().sort((a, b) => {
    const ka = histSortKeyOf(a), kb = histSortKeyOf(b);
    if (ka != null && kb != null && ka !== kb) return kb - ka;
    if (ka != null && kb == null) return -1;
    if (ka == null && kb != null) return 1;
    const ka2 = String(histKeyOf(a) || ""), kb2 = String(histKeyOf(b) || "");
    return ka2 < kb2 ? -1 : ka2 > kb2 ? 1 : 0;
  });
}
function histTailBoundary() {
  // Skutočný tail key poslednej načítanej strany (opaque [disc, group_key]),
  // nikdy odvodený zo živých riadkov: removed hranicu nemenia.
  const h = S.hist;
  if (!h.hasMore || !h.tailCursor) return null;
  try {
    const c = JSON.parse(h.tailCursor);
    if (Array.isArray(c) && typeof c[0] === "number" && typeof c[1] === "string")
      return { disc: c[0], key: c[1] };
  } catch { /* opaque kurzor staršej strany */ }
  return null;
}
function histAboveBoundary(row, boundary) {
  if (!boundary) return true;
  const sk = histSortKeyOf(row);
  if (sk == null) return true; // bez sort_key nevieme porovnávať: zachovaj vloženie
  if (sk !== boundary.disc) return sk > boundary.disc;
  // Rovnaké disc: loaded prefix je presný komplement SQL kurzora
  // (disc < tail OR disc = tail AND key > tail patrí staršej strane),
  // takže samotný tail riadok (<=) patrí do načítaného intervalu.
  return String(histKeyOf(row) || "") <= boundary.key;
}
function histUpsertDelta(rows, removed) {
  const h = S.hist;
  const drop = new Set((removed || []).map(String));
  let changed = false, membership = false;
  if (drop.size) {
    const before = h.groups.length;
    h.groups = h.groups.filter((g) => !drop.has(String(histKeyOf(g))));
    if (h.groups.length !== before) { changed = true; membership = true; }
  }
  const boundary = histTailBoundary();
  const idx = new Map(h.groups.map((g, i) => [String(histKeyOf(g)), i]));
  for (const row of rows || []) {
    const k = histKeyOf(row); if (!k) continue;
    const ks = String(k);
    if (idx.has(ks)) { h.groups[idx.get(ks)] = row; changed = true; }
    else if (histAboveBoundary(row, boundary)) {
      idx.set(ks, h.groups.length); h.groups.push(row); changed = true; membership = true;
    }
    // Pod hranicou: skupina ešte nie je v loaded intervale; vloží ju Load More
    // strana, inak by delta nafukovala zoznam pri každom obyčajnom update.
  }
  if (changed) h.groups = histSortGroups(h.groups);
  // total po delta zmene radšej schovaj než hádaj (odstránené kľúče nemusia
  // zodpovedať skutočne zahodeným skupinám); ďalšia initial/older strana ho vráti.
  if (membership) h.total = null;
  return changed;
}
function histAdoptPage(d, append) {
  const h = S.hist, rows = Array.isArray(d.rows) ? d.rows : [];
  if (append) {
    const seen = new Set(h.groups.map((x) => String(histKeyOf(x))));
    h.groups = h.groups.concat(rows.filter((x) => { const k = histKeyOf(x); return k && !seen.has(String(k)); }));
    h.groups = histSortGroups(h.groups);
  } else {
    h.groups = histSortGroups(rows.slice());
    // Watermark len z inicializačnej strany: staršia strana nesmie preskočiť
    // príchody medzi initial a append ani regresovať po konkurenčnej delte.
    if (d.head_cursor != null) h.headCursor = d.head_cursor;
    if (d.rev_cursor != null) h.revCursor = d.rev_cursor;
  }
  if (d.total != null) h.total = d.total;
  h.nextCursor = d.next_cursor || null;
  h.hasMore = !!d.next_cursor;
  // Tail hranica = posledný riadok strany, ktorá práve prišla (next_cursor je
  // presne tento pár); bez next_cursor je interval úplný a hranica sa ruší.
  h.tailCursor = h.hasMore ? h.nextCursor : null;
  h.truncated = false; h.err = null; h.moreErr = null; h.loaded = true;
}
function histStale(snap) {
  if (S.route.view !== "arb" || snap._epoch !== S.hist.epoch || snap._fk !== histFiltersKey(S.hist)) return true;
  return snap._dreq != null ? snap._dreq !== (S.hist.deltaReq || 0) : snap._req !== S.hist.req;
}
async function loadHist(reset = false, append = false) {
  if (S.route.view !== "arb") return;
  const mode = reset ? "initial" : append ? "older" : "initial";
  if (mode === "older" && (S.hist.loading || S.hist.loadingMore)) return;
  if (mode === "initial" && S.hist.loading && !reset) return;
  S.hist.deltaReq = (S.hist.deltaReq || 0) + 1; S.hist.deltaInFlight = false; // page load ruší in-flight deltu
  const req = ++S.hist.req;
  const snap = histSnapshot(mode); snap._req = req;
  if (mode === "initial") { S.hist.loading = true; S.hist.loadingMore = false; S.hist.moreErr = null; }
  else S.hist.loadingMore = true;
  renderArbHistory();
  try {
    const d = await api(`/api/arb/history?${histQuery(mode, snap)}`);
    if (histStale(snap)) return;
    if (!d.enabled) {
      S.hist.groups = []; S.hist.err = "História nie je povolená na tomto serveri."; S.hist.moreErr = null;
      S.hist.loaded = true; S.hist.hasMore = false; S.hist.nextCursor = null; S.hist.tailCursor = null;
      S.hist.revCursor = d.rev_cursor != null ? d.rev_cursor : null; return;
    }
    histAdoptPage(d, mode === "older");
  } catch (e) {
    if (histStale(snap)) return;
    if (e && e.status === 400 && (mode === "older" || mode === "delta")) {
      resetHistPage(); return loadHist(true);
    }
    if (mode === "older") S.hist.moreErr = e.message;
    else if (mode === "initial") { S.hist.err = e.message; S.hist.loaded = false; }
    else S.hist.err = e.message;
  } finally {
    const own = snap._epoch === S.hist.epoch && snap._req === S.hist.req;
    if (own) { S.hist.loading = false; S.hist.loadingMore = false; }
    if (own && S.route.view === "arb" && !histStale(snap)) {
      const anchor = mode === "initial" ? null : histScrollAnchor();
      renderArbHistory(); histRestoreScroll(anchor);
    }
  }
}
function loadHistMore() {
  const h = S.hist;
  if (S.route.view !== "arb" || h.loading || h.loadingMore || !h.loaded || !h.hasMore) return;
  if (!h.nextCursor) { h.hasMore = false; renderArbHistory(); return; }
  return loadHist(false, true);
}
async function pollHistDelta() {
  const h = S.hist;
  if (S.route.view !== "arb" || !h.loaded || h.loading || h.loadingMore || h.deltaInFlight
    || !h.revCursor || typeof document === "undefined" || document.hidden) return;
  const tnow = Date.now();
  if (h.lastDeltaAt && tnow - h.lastDeltaAt < 4000) return;
  h.lastDeltaAt = tnow;
  const startEpoch = h.epoch, startFk = histFiltersKey(h);
  const req = (h.deltaReq = (h.deltaReq || 0) + 1);
  h.deltaInFlight = true;
  let batches = 0, changed = false;
  const staleNow = () => histStale({ _epoch: startEpoch, _dreq: req, _fk: startFk });
  try {
    while (batches < 50) {
      if (staleNow() || h.loading || h.loadingMore || (typeof document !== "undefined" && document.hidden)) break;
      const snap = histSnapshot("delta"); snap._req = req; snap._dreq = req;
      snap._epoch = startEpoch; snap._fk = startFk;
      snap._revCursor = h.revCursor;
      const d = await api(`/api/arb/history?${histQuery("delta", snap)}`);
      if (staleNow()) return;
      if (h.loading || h.loadingMore || (typeof document !== "undefined" && document.hidden)) break;
      if (!d.enabled) break;
      if (d.reset) { resetHistPage(); return loadHist(true); }
      const rows = Array.isArray(d.rows) ? d.rows : [];
      const removed = Array.isArray(d.removed) ? d.removed : [];
      if (histUpsertDelta(rows, removed)) changed = true;
      if (d.total != null) h.total = d.total;
      if (d.rev_cursor != null) h.revCursor = d.rev_cursor;
      batches += 1;
      if (!d.truncated) break;
      if (d.rev_cursor == null || d.rev_cursor === snap._revCursor) break;
    }
  } catch (e) {
    if (staleNow()) return;
    if (e && e.status === 400) { resetHistPage(); return loadHist(true); }
    return;
  } finally {
    if (req === (h.deltaReq || 0)) h.deltaInFlight = false;
    if (!staleNow() && S.route.view === "arb" && changed) {
      const anchor = histScrollAnchor();
      renderArbHistory(); histRestoreScroll(anchor);
    }
  }
}
// Kompaktná read-only karta jednej historickej/prípadne aktívnej príležitosti.
// Východiskom je skupinový riadok z GET /api/arb/history, v kompaktnom režime
// s jedinou (najnovšou) epizódou a súhrnnými first/latest snapshotmi ({event,
// legs:[{outcome,bookmaker,price,stake}], market, label, live}). € ekonomiku
// nesie serverom odvodené `economics` ({basis,total_stake,
// expected_profit_eur,worst_payout,profit_pct,preliminary,guarantee_safe,
// payout_basis}|null) z reálnej perzistovanej alokácie; karta ju nikdy
// neodvodzuje z percenta. Pri zamietnutí sa zachová dôvod. Otvorenie ponuky
// a pokus o výber sú oddelené od overenia aj od zápisu histórie.
function histLatestEp(g) {
  const eps = g && Array.isArray(g.episodes) ? g.episodes.filter(Boolean) : [];
  if (!eps.length) return null;
  return eps.reduce((best, ep) => {
    const bt = (best && (best.last_seen ?? best.since ?? best.started)) || 0;
    const et = ep.last_seen ?? ep.since ?? ep.started ?? 0;
    return !best || et > bt || (String(et) === String(bt) && (ep.id || 0) > (best.id || 0)) ? ep : best;
  }, null);
}
function histCardData(g) {
  const row = g || {};
  const ep = histLatestEp(row);
  const latest = (ep && ep.latest) || {};
  const first = (ep && ep.first) || {};
  // Noha: aktuálny (latest) snapshot; fallback na prvý len keď latest nohy nemá.
  const legs = Array.isArray(latest.legs) && latest.legs.length ? latest.legs
    : Array.isArray(first.legs) && first.legs.length ? first.legs
    : Array.isArray(row.legs) ? row.legs : [];
  const ev = row.event || latest.event || first.event || ep?.event || {};
  const home = ev.home ?? row.home ?? "";
  const away = ev.away ?? row.away ?? "";
  const league = ev.league ?? row.league ?? "";
  const sport = ev.sport || row.sport || ep?.sport || latest.sport || first.sport || "";
  const live = row.live ?? latest.live ?? first.live ?? ep?.live ?? ev.live;
  const market = row.label || latest.label || first.label || row.market || latest.market || first.market || ep?.market || "";
  // Status len z kanonických polí servera. Historický „aktívny“ nie je dnešná akčná príležitosť —
  // zelená len pri overenej identite+publikácii, inak neutrálny štítok.
  const HIST_END_SK = { expired: "Expirované", ended: "Ukončené", rejected: "Zamietnuté" };
  const endKind = row.end_kind ?? ep?.end_kind ?? null;
  const statRaw = row.state || ep?.state || null;
  const identityVerified = row.identity_verified ?? ep?.identity_verified ?? null;
  const publicationVerified = row.publication_verified ?? ep?.publication_verified ?? null;
  const histVerified = identityVerified === true && publicationVerified === true;
  const statusKey = row.active === true || statRaw === "active" ? "active"
    : statRaw === "interrupted" ? "interrupted"
    : HIST_END_SK[endKind] ? endKind
    : statRaw ? "ended" : "unknown";
  const status = statusKey === "active" ? (histVerified ? "Aktívne (overené)" : "Aktívne (neoverené)")
    : statusKey === "interrupted" ? "Prerušené"
    : statusKey === "unknown" ? "Neznámy stav"
    : HIST_END_SK[statusKey];
  // Jediný zdroj € aj ROI percenta: server `economics` (epizóda → skupina)
  // z compact API. Žiadny lokálny alokačný fallback, žiadne percento × suma.
  // Economics nesie vlastnú sadu nôh; karta ju ukáže len keď presne sedí
  // s list-nohami (bookmaker+outcome+cena+vklad, 1:1) — inak sa € aj ROI
  // z ekonomiky vynechajú (ROI ostáva percentuálny zisk riadku).
  const econRaw = (ep && ep.economics) || row.economics || null;
  const shownLegs = legs.map((leg) => {
    const mn = leg.market_name || "", sn = leg.selection_name || "";
    return {
      ...leg,
      outcome: leg.outcome ?? "",
      betLabel: leg.bet_label || ([mn, sn].filter(Boolean).join(" › ") || (leg.outcome != null ? String(leg.outcome) : "")),
      bookmaker: leg.bookmaker ?? "",
      price: leg.price,
      stake: numOrNull(leg.stake),
    };
  });
  // Stale/konfliktný payload nesmie ukázať € ani „kryté": economics z
  // epizódy, ktorej skupina/riadok hlási neplatnú identitu (v akomkoľvek
  // stave, aj active), zneplatnenú revalidáciu alebo nekompatibilné
  // vyhodnotenie, sa zahodí aj keď server ešte starú sadu čísel poslal.
  // Rejected nikdy nesmie niesť „kryté" (identity chýba/True/False) —
  // guarantee_safe sa na karte potlačí, podmienená € ostáva len s
  // explicitným preliminary labelom. Server _saved_economics je primárna
  // brána; karta je druhý, fail-closed poistka. Platná archivovaná
  // epizóda (vrátane expirovanej s overenou identitou) ostáva nedotknutá.
  // Surové pozorované ROI a vklady nôh sa nepotláčajú.
  const rvStatus = (ep && ep.revalidation && ep.revalidation.status) || null;
  const econStale = identityVerified === false
    || rvStatus === "invalidated"
    || statusKey === "rejected" && identityVerified === false
    || (ep && ep.settlement_status === "incompatible")
    || (row && row.settlement_status === "incompatible")
    || (ep && ep.settlement === "incompatible")
    || (row && row.settlement === "incompatible");
  const econAligned = (() => {
    if (!econRaw || econStale) return false;
    const el2 = Array.isArray(econRaw.legs) ? econRaw.legs : null;
    if (!el2 || el2.length !== shownLegs.length) return false;
    const used = new Set();
    return shownLegs.every((l) => {
      const i = el2.findIndex((x, xi) => !used.has(xi) && x
        && String(x.bookmaker ?? "") === String(l.bookmaker ?? "")
        && String(x.outcome ?? "") === String(l.outcome ?? "")
        && numOrNull(x.price) === numOrNull(l.price)
        && numOrNull(x.stake) === l.stake);
      if (i < 0) return false;
      used.add(i);
      return true;
    });
  })();
  const econ = econAligned ? econRaw : null;
  const roi = numOrNull(econ && econ.profit_pct) ?? numOrNull(row.profit) ?? numOrNull(ep?.profit);
  const allStakes = shownLegs.length > 0 && shownLegs.every((l) => l.stake !== null);
  // Zamietnuté/neoverené detection vklady sa nesčítavajú ako aktuálne €.
  const qualifyStakes = statusKey === "rejected" || !histVerified;
  const totalStake = numOrNull(econ && econ.total_stake)
    ?? (!qualifyStakes && allStakes ? shownLegs.reduce((s, l) => s + l.stake, 0) : null);
  const expectedProfit = numOrNull(econ && econ.expected_profit_eur);
  // Rejected nikdy „kryté" (identity chýba/True/False) — prípadná
  // podmienená € ostáva len ako preliminary; stale payload bez
  // preliminary príznaku na rejected karte € vôbec neukazuje.
  const econPrelim = !!(econ && (econ.preliminary === true || statusKey === "rejected"));
  const econGuaranteed = !!(econ && econ.guarantee_safe === true && !econPrelim
    && statusKey !== "rejected");
  const whenRaw = row.last_seen ?? ep?.last_seen ?? row.ended_at ?? ep?.ended_at ?? null;
  const when = (typeof whenRaw === "number" && Number.isFinite(whenRaw) ? whenRaw : null);
  return { home, away, league, sport, live: live === true || live === 1 || live === "1", market,
    status, statusKey, roi, legs: shownLegs, totalStake, expectedProfit, econPrelim, econGuaranteed, qualifyStakes, when };
}
function histCardHtml(g) {
  const d = histCardData(g);
  const title = (d.home || d.away) ? `${esc(d.home || "?")} – ${esc(d.away || "?")}` : "Neznámy zápas";
  const subParts = [esc(sportName(d.sport))];
  if (d.league) subParts.push(esc(d.league));
  if (d.market) subParts.push(`trh <b>${esc(d.market)}</b>`);
  const sub = subParts.join(" · ");
  const ep = histLatestEp(g);
  const reason = ep?.reason || ep?.end_cause || g.reason || g.end_cause || "";
  const legRows = d.legs.length
    ? `<table class="tbl arb-legs reference"><tr><th>Stávka</th><th>Stávkovka</th><th class="num">Kurz</th><th class="num">Vklad</th></tr>${d.legs.map(l =>
      `<tr><td>${esc(l.betLabel || l.outcome || "?")}</td><td><b>${esc(l.bookmaker || "?")}</b></td><td class="num mono">${price(l.price)}</td><td class="num mono">${fmtMoney(l.stake)}</td></tr>`).join("")}</table>`
    : '<div class="note">Bez zaznamenaných nôh.</div>';
  const money = [
    d.totalStake !== null ? `<span>${d.qualifyStakes ? "vklad spolu (vtedy) " : "vklad spolu "}<b>${fmtMoney(d.totalStake)}</b></span>` : "",
    d.expectedProfit !== null ? `<span>${d.econPrelim ? "podmienený zisk" : "očakávaný zisk"} <b>${fmtMoney(d.expectedProfit)}</b></span>` : "",
    d.econGuaranteed ? `<span class="tag ok" title="Všetky stavy kryjú vklad aj minimálny zisk.">kryté</span>`
      : (d.expectedProfit !== null && d.econPrelim ? `<span class="tag stale" title="Podmienená ekonomika z uložených vkladov/kurzov – bez garancie.">*</span>` : ""),
  ].filter(Boolean).join("");
  const statusCls = d.statusKey === "active" && d.status.includes("(overené)") ? "ok"
    : d.statusKey === "interrupted" ? "warn" : "stale";
  return `<div class="opp histgroup" data-group-key="${esc((g && (g.group_key || g.key)) || "")}">
    <div class="opp-h"><span class="pct">${d.roi !== null ? `${fmtN2(d.roi)} %` : "–"}</span>
      <div style="flex:1;min-width:220px"><div class="t">${d.live ? '<span class="live-b">LIVE</span> ' : ""}${title}</div>
        <div class="s">${sub}</div></div>
      <span class="tag ${statusCls}">${esc(d.status)} · archív</span>
      ${typeof PrepPanel !== "undefined" ? PrepPanel.renderReturnBadge(g, now(), { compact: true, onlyWhenPresent: true }) : ""}
      ${proofBadges(ep?.latest || {}, ep?.latest?.identity_verified ?? ep?.identity_verified)}
      ${reason && d.statusKey === "rejected" ? `<span class="tag warn">${esc(reason)}</span>` : ""}
      ${d.when != null ? `<span class="dim">${esc(fmtFull(d.when))}</span>` : ""}
    </div>
    ${money ? `<div class="alloc-line">${money}</div>` : ""}
    <div style="padding:0 14px 10px">${legRows}</div>
    ${!d.live && ep?.id && (ep.lane === "A" || ep.lane === "scanner") ? feedbackControls({episode_id:ep.id}) : ""}
  </div>`;
}
// Jediný volací tvar: bez argumentov číta S.hist → #histbody (head + karty +
// Load More data-histmore). Volá ho výhradne loading vrstva.
function renderArbHistory() {
  const el = $("#histbody");
  if (!el) return "";
  const h = S.hist;
  const list = Array.isArray(h.groups) ? h.groups : [];
  if (h.loading && !list.length) {
    el.innerHTML = '<div class="card"><div class="feed-foot">Načítavam históriu…</div></div>';
    return el.innerHTML;
  }
  if (h.err) {
    el.innerHTML = `<div class="card"><div class="banner bad">${esc(h.err)}</div><p class="note">Server históriu nevrátil – aktívne príležitosti vyššie tým nie sú dotknuté.</p></div>`;
    return el.innerHTML;
  }
  if (!h.loaded) {
    el.innerHTML = '<div class="card note">Históriu načítaj tlačidlom „Načítať históriu“ – filtre ju zúžia na serveri.</div>';
    return el.innerHTML;
  }
  const busy = !!(h.loading || h.loadingMore);
  const moreErr = h.moreErr ? `<div class="banner bad" style="margin-top:6px">${esc(h.moreErr)}</div>` : "";
  const more = (h.hasMore || moreErr) ? `<div class="feed-foot">${h.hasMore ? `<button class="btn" data-histmore ${busy ? "disabled" : ""}>${busy ? "Načítavam…" : "Načítať staršie príležitosti"}</button>` : ""}${moreErr}</div>` : "";
  if (!list.length) {
    el.innerHTML = more
      ? `<div class="card note">História pre zvolené filtre je prázdna.</div>` + more
      : '<div class="card note">História pre zvolené filtre je prázdna.</div>';
    return el.innerHTML;
  }
  const total = h.total != null ? h.total : null;
  const head = `<p class="note" style="margin:0 0 8px">Zobrazených <b>${list.length}</b>${total != null ? ` z ${total}` : ""} príležitostí · história${h.truncated ? ' · <span class="warn">zoznam na serveri skrátený</span>' : ""}</p>`;
  const body = list.map(histCardHtml).join("");
  el.innerHTML = head + `<div style="display:flex;flex-direction:column;gap:10px">${body}</div>` + more;
  loadVotes(el);
  return el.innerHTML;
}


// ------------------------------------------------------------------ hodiny a obnovy

function setConn(cls, text) {
  const el = $("#conn");
  el.className = `conn ${cls}`;
  el.querySelector("span").textContent = text;
}

// Aj pri uspatom časovači rozhoduje o kliku aktuálny deadline, nie posledné vykreslenie.
function checkEventExpiry(e) {
  const link = e.target.closest?.("#arblist a.event-action");
  if (!link) return;
  const row = link.closest("[data-proof-until]");
  if (!(+row?.dataset.proofUntil > now())) { e.preventDefault(); renderArbList(); }
}
for (const type of ["click", "auxclick", "contextmenu"]) document.addEventListener(type, checkEventExpiry, true);
let slipBusy = false;
document.addEventListener("click", async e => {
  const vote = e.target.closest?.("[data-vote],[data-note]");
  if (vote) {
    const key = vote.closest('[data-feedback]').dataset.feedback;
    if (!vote.dataset.vote) {
      const note = prompt("Poznámka k najbližšiemu hodnoteniu tejto karty (do 500 znakov)", feedbackNote?.key === key ? feedbackNote.note : "");
      if (note?.length > 500) return alert("Najviac 500 znakov.");
      if (note !== null) feedbackNote = {key, note};
      return;
    }
    vote.disabled = true;
    try {
      const {data} = await post('/api/arb/feedback', {...JSON.parse(key), dimension:vote.dataset.dimension,
        decision:vote.dataset.vote, note:feedbackNote?.key === key ? feedbackNote.note : ""});
      if (!data.ok) return alert("Hodnotenie sa neuložilo. Obnov kartu.");
      if (feedbackNote?.key === key) feedbackNote = null;
      rememberVote(data.feedback);
      rememberVote({...data.feedback, ...JSON.parse(key)});
      paintVotes();
    } catch { alert("Uloženie sa nepodarilo potvrdiť. Obnov stránku."); }
    finally { vote.disabled = false; }
    return;
  }
  const pair = e.target.closest?.("#arblist [data-pair]");
  if (pair) {
    const request = JSON.parse(pair.dataset.pair);
    if (!(request.until > now())) return renderArbList();
    if (slipBusy) return alert("Prebieha iná kontrola.");
    slipBusy = true;
    pair.disabled = true;
    const t0 = Date.now();
    const pairBooks = (request.legs || []).map((x) => x && x[0]).filter(Boolean);
    const pairPayload = {
      ...request,
      allow_profile_empty_slip_click: globalThis.PrepPanel?.allowProfileEmptySlipClick?.(pairBooks) ?? false,
    };
    if (globalThis.PrepPanel?.allowStakeInputPrefill?.(pairBooks) === true) {
      pairPayload.prefill_stake_input = true;
    }
    try {
      const {status, data} = await post("http://127.0.0.1:18791/hud-pair", pairPayload);
      if (typeof PrepPanel !== "undefined") {
        PrepPanel.logTelemetry({
          event_kind: "hud_pair",
          bookmaker: pairBooks[0] || "",
          opportunity_key: request.key,
          episode_since: request.episode,
          duration_ms: Date.now() - t0,
          outcome: status === 200 ? "ok" : "failed",
          failure_reason: status === 200 ? null : (data?.error || `http_${status}`),
        });
      }
      alert(data.message || data.error || "Skontroluj otvorené okná a oba kurzy.");
    } catch {
      if (typeof PrepPanel !== "undefined") {
        PrepPanel.logTelemetry({
          event_kind: "hud_pair",
          bookmaker: pairBooks[0] || "",
          opportunity_key: request.key,
          episode_since: request.episode,
          duration_ms: Date.now() - t0,
          outcome: "unreachable",
          failure_reason: "helper_unreachable",
        });
      }
      alert("Výsledok neznámy. Skontroluj okná a lokálny pomocník.");
    }
    finally { slipBusy = false; pair.disabled = false; }
    return;
  }
  const attempt = e.target.closest?.("button[data-attempt]");
  if (attempt) {
    if (slipBusy) return alert("Prebieha kontrola iného tiketu.");
    const {leg, live, title, warning} = JSON.parse(attempt.closest("[data-reference]").dataset.reference);
    const pick = attempt.dataset.attempt === "pick";
    const operation = live ? "Pri LIVE sa otvorí iba ponuka na ručné vyhľadanie. Výber sa nepridá."
      : pick ? "Do prázdneho tiketu možno pridať presne ten istý výber aj pri zmenenom kurze. Bez podania."
      : "Iba otvorenie zápasu alebo ponuky.";
    if (!confirm(`${title} · Inspector ${price(leg.price)}\n\n${warning}\nTento pokus nepotvrdí arbitráž. ${operation}\n\n${attempt.textContent}?`)) return;
    slipBusy = true;
    const label = attempt.textContent;
    attempt.disabled = true;
    attempt.textContent = "Kontrolujem…";
    const t0 = Date.now();
    try {
      const {status, data} = await post("http://127.0.0.1:18791/attempt", {leg, live, pick});
      if (typeof PrepPanel !== "undefined") {
        const obs = Number.isFinite(Number(data?.price)) ? Number(data.price) : null;
        const exp = Number.isFinite(Number(leg?.price)) ? Number(leg.price) : null;
        PrepPanel.logTelemetry({
          event_kind: "attempt",
          bookmaker: leg?.bookmaker || "",
          market_family: PrepPanel.normalizeMarketFamily(null, leg?.market_name),
          duration_ms: Date.now() - t0,
          expected_odds: exp,
          observed_odds: obs,
          odds_changed: obs !== null && exp !== null ? Math.abs(obs - exp) > 1e-4 : false,
          outcome: status === 200 ? (data?.added === true ? "added" : "ok") : "failed",
          failure_reason: status === 200 ? null : (data?.error || `http_${status}`),
        });
      }
      alert(`${title}\n${attemptResult(leg.price, data)}`);
    } catch {
      if (typeof PrepPanel !== "undefined") {
        PrepPanel.logTelemetry({
          event_kind: "attempt",
          bookmaker: leg?.bookmaker || "",
          market_family: PrepPanel.normalizeMarketFamily(null, leg?.market_name),
          duration_ms: Date.now() - t0,
          expected_odds: Number.isFinite(Number(leg?.price)) ? Number(leg.price) : null,
          outcome: "unreachable",
          failure_reason: "helper_unreachable",
        });
      }
      alert("Výsledok nie je známy. Skontroluj okno a lokálny pomocník (python3 tools/prefill.py).");
    } finally {
      attempt.textContent = label;
      attempt.disabled = false;
      slipBusy = false;
    }
    return;
  }
  const slip = e.target.closest?.("#arblist button[data-slip]");
  if (slip) {
    const row = slip.closest("[data-proof-until]");
    if (!(+row?.dataset.proofUntil > now())) return renderArbList();
    const hud = slip.dataset.hud !== undefined;
    const note = hud ? 'Otvoriť zápas a kontrolnú kartu v samostatnom trvalom profile? Výber aj podanie sú ručné. Existujúci tiket sa nezmení.'
      : 'Po overení kurzov sa otvorí samostatné hosťovské okno s prázdnym tiketom. Skontroluj výber aj kurz. Stávku tým nepodáš. Predvyplniť tiket?';
    if (slipBusy || !confirm(`${slip.dataset.pick}\n\n${note}`)) return;
    if (!slip.isConnected || !(+row.dataset.proofUntil > now())) return renderArbList();
    slipBusy = true;
    slip.disabled = true;
    slip.textContent = "Overujem…";
    const t0 = Date.now();
    const slipReq = JSON.parse(slip.dataset.slip);
    const slipBook = slipReq?.legs?.[slipReq.index]?.[0] || "";
    const reqBody = hud
      ? { ...slipReq, allow_profile_empty_slip_click: globalThis.PrepPanel?.allowProfileEmptySlipClick?.(slipBook) ?? false }
      : { ...slipReq };
    if (globalThis.PrepPanel?.allowStakeInputPrefill?.(slipBook) === true) {
      reqBody.prefill_stake_input = true;
    }
    try {
      const {status, data} = await post(`http://127.0.0.1:18791/${hud ? "hud" : "prefill"}`, reqBody);
      const stStr = typeof data?.status === "string" ? data.status.toLowerCase() : "";
      const helperOk = status === 200 && data?.ok !== false && (!stStr || stStr === "launched" || stStr === "ok");
      if (typeof PrepPanel !== "undefined") {
        PrepPanel.logTelemetry({
          event_kind: hud ? "hud" : "prefill",
          bookmaker: slipBook,
          opportunity_key: slipReq?.key,
          episode_since: slipReq?.episode,
          duration_ms: Date.now() - t0,
          outcome: helperOk ? "ok" : "failed",
          failure_reason: helperOk ? null : (data?.error || data?.status || `http_${status}`),
        });
      }
      S.arbNotice = helperOk ? (data?.message || "") : "";
      S.arbMsg = helperOk ? "" : (data?.message || data?.error || `Chyba HTTP ${status}`);
    } catch {
      if (typeof PrepPanel !== "undefined") {
        PrepPanel.logTelemetry({
          event_kind: hud ? "hud" : "prefill",
          bookmaker: slipBook,
          opportunity_key: slipReq?.key,
          episode_since: slipReq?.episode,
          duration_ms: Date.now() - t0,
          outcome: "unreachable",
          failure_reason: "helper_unreachable",
        });
      }
      S.arbNotice = "";
      S.arbMsg = "Tiket sa nepodarilo overiť. Skontroluj otvorené okná a lokálny pomocník (python3 tools/prefill.py).";
    } finally {
      slipBusy = false;
      renderArbBody();
    }
    return;
  }
  const revalBtn = e.target.closest?.("[data-reval-opp]");
  if (revalBtn) {
    const key = revalBtn.getAttribute("data-reval-opp");
    const origText = revalBtn.textContent;
    revalBtn.disabled = true;
    revalBtn.textContent = "Overuje sa…";
    try {
      const res = await post("/api/arb/revalidate", { key, force: true });
      const d = res.data || {};
      if (res.status === 200 && d.state) {
        S.arb = d.state; ++S.arbReq;
        const rv = d.revalidation || {};
        if (rv.status === "confirmed") { S.arbMsg = ""; S.arbNotice = "Kurzy potvrdené – zobrazená alokácia je z čerstvých cien."; }
        else if (rv.status === "estimated") { S.arbMsg = ""; S.arbNotice = "Odhad z čerstvých cien bez potvrdenia garancie – zisk a prípadné vklady sú len podmienené, nie potvrdené."; }
        else if (rv.status === "invalidated") { S.arbNotice = ""; S.arbMsg = `Revalidácia neprešla (${rv.reason || "invalidated"}) – príležitosť je zneplatnená.`; }
        else { S.arbMsg = ""; S.arbNotice = `Revalidácia: ${rv.status || "hotovo"}.`; }
        renderArbBody();
      } else {
        { S.arbNotice = ""; S.arbMsg = `Overenie zlyhalo (HTTP ${res.status}): ${d.error || d.message || "neznáma chyba"}`; }
        renderArbBody();
      }
    } catch (err) {
      { S.arbNotice = ""; S.arbMsg = `Overenie sa nepodarilo odoslať: ${err.message}`; }
      renderArbBody();
    } finally {
      revalBtn.disabled = false;
      if (revalBtn.isConnected) revalBtn.textContent = origText;
    }
    return;
  }
  const imRetryBtn = e.target.closest?.("[data-im-retry]");
  if (imRetryBtn) {
    // Re-read the stored token (carries reason) instead of rebuilding a lossy
    // copy from button attributes — the button cannot carry the reason.
    const btnTok = { key: imRetryBtn.getAttribute("data-im-key"),
                     report_id: imRetryBtn.getAttribute("data-im-retry") || null,
                     episode_since: imRetryBtn.getAttribute("data-im-episode") ? +imRetryBtn.getAttribute("data-im-episode") : null,
                     attempt_id: imRetryBtn.getAttribute("data-im-attempt") || null };
    const stored = imPending().find(t => imSameToken(t, btnTok)) || null;
    const tok = stored || { ...btnTok, reason: "", label: imLabelFor(btnTok.key), since: Date.now() / 1000 };
    if (!tok.report_id && !tok.episode_since && !tok.attempt_id) {
      S.arbNotice = ""; S.arbMsg = "Token bez report_id, epizódy ani attempt_id sa nedá bezpečne opakovať — naked-key retry je zakázaný (mohol by zasiahnuť nástupcu).";
      renderArbBody(); return;
    }
    await imRetryToken(tok, imRetryBtn); return;
  }
  const imDismissBtn = e.target.closest?.("[data-im-dismiss]");
  if (imDismissBtn) {
    if (!window.confirm("Odstrániť len tento lokálny pending token? Server journal sa tým nemení a hlásenie môže zostať nedokončené.")) return;
    // Exact token (incl. attempt/episode), never a bare key/id sweep that
    // could take a sibling token with the same key.
    const btnTok = { key: imDismissBtn.getAttribute("data-im-key"),
                     report_id: imDismissBtn.getAttribute("data-im-dismiss") || null,
                     episode_since: imDismissBtn.getAttribute("data-im-episode") ? +imDismissBtn.getAttribute("data-im-episode") : null,
                     attempt_id: imDismissBtn.getAttribute("data-im-attempt") || null };
    imPendingRemove(btnTok, btnTok.key);
    renderArbBody(); return;
  }
  const badBtn = e.target.closest?.("[data-incorrect-match]");
  if (badBtn) {
    const key = badBtn.getAttribute("data-incorrect-match");
    const opp = imOppFor(key);
    const episodeSince = imEpisodeOf(opp);
    if (!episodeSince) {
      S.arbNotice = ""; S.arbMsg = "Epizódu tejto karty nemožno overiť (chýba active_since) — hlásenie nebolo odoslané, aby sa retry nemohol viazať na nástupcu.";
      renderArbBody(); return;
    }
    const reasonRaw = window.prompt("Voliteľný dôvod pre Incorrect match (prípad sa uloží do Review Queue a zablokuje opätovné spárovanie):", "");
    if (reasonRaw === null) return;
    const reason = reasonRaw || "";
    const origText = badBtn.textContent;
    const label = imLabelFor(key);
    // Token BEFORE first fetch (incl. reason — a lost first response before
    // any journal row must not lose the operator's reason): survives reload;
    // binds key+episode+attempt.
    const tok = { key, report_id: null, episode_since: episodeSince,
                  attempt_id: "imtry_" + Math.random().toString(36).slice(2) + Date.now().toString(36),
                  reason, label, since: Date.now() / 1000 };
    imPendingUpsert(tok);
    const storedNote = () => imTokenStoredText();
    badBtn.disabled = true;
    badBtn.textContent = "Nahlasujem…";
    const keep = () => imPendingUpsert(tok);
    const clearTok = () => imPendingRemove(tok, key);
    const sendIncorrect = () => post("/api/arb/incorrect-match", imBodyFor(tok));
    const adopt = (d) => { if (d.report_id) tok.report_id = d.report_id; if (d.episode_since) tok.episode_since = d.episode_since; };
    // One outcome table for every send (first + immediate retry): terminal
    // outcomes (200 complete, 404 row absent, 400 episode_mismatch refused
    // before effects) remove only this token and never touch a successor;
    // 409/archive gate and retryable partials keep it for "Skúsiť znova".
    const applyResult = (res, d) => {
      if (res.status === 400 && (d.error === "episode_mismatch" || d.error === "episode_since" || d.error === "key_required")) {
        // Terminal validation (server ValueError→400): refused BEFORE effects
        // for this exact episode — successor untouched, remove only this token.
        clearTok();
        { S.arbNotice = ""; S.arbMsg = `Hlásenie pre túto epizódu bolo odmietnuté (HTTP 400: ${d.error}) — server odmietol pred akýmkoľvek efektom, lokálny token odstránený. Nástupca nebol dotknutý.`; }
        renderArbBody();
        return "terminal-400";
      }
      if (res.status === 200 && d.ok === true && d.status === "complete") {
        clearTok();
        { S.arbMsg = ""; S.arbNotice = d.replayed ? "Nahlásenie opakovane potvrdené (rovnaké review_id)." : "Nesprávna zhoda nahlásená."; }
        if (badBtn.isConnected) badBtn.remove();
        renderArbBody(); loadArb(true);
        return "complete";
      }
      if (res.status === 404) {
        // Contract: report_not_found (explicit id) or episode-bound miss
        // (no journal row for this episode, live mismatch/gone) proved no
        // insert for THIS episode. Remove only this token.
        clearTok();
        { S.arbNotice = ""; S.arbMsg = `Hlásenie pre túto epizódu nenájdené (HTTP 404: ${d.error || "not_found"}) — token odstránený, nástupca nedotknutý.`; }
        renderArbBody();
        return "gone-404";
      }
      if (res.status === 409) {
        keep();
        { S.arbNotice = ""; S.arbMsg = `Nahlásenie pozastavené archívnou bránou (HTTP 409): ${d.error || "archive_blocked"} — ${storedNote()} (journal mohol vzniknúť), skúste tlačidlo „Skúsiť znova“ hore po obnovení zápisu.`; }
        renderArbBody();
        return "blocked-409";
      }
      if (d.retryable || res.status === 503 || res.status === 502) {
        keep();
        return "retryable";
      }
      if (res.status === 200 && d.state) {
        clearTok();
        S.arb = d.state; ++S.arbReq; { S.arbMsg = ""; S.arbNotice = "Nesprávna zhoda nahlásená."; } renderArbBody();
        return "complete";
      }
      keep();
      const parts = [];
      if (d.override_error) parts.push(`ban: ${d.override_error}`);
      if (d.archive_error) parts.push(`archív: ${d.archive_error}`);
      if (d.review_error) parts.push(`review: ${d.review_error}`);
      { S.arbNotice = ""; S.arbMsg = `Nahlásenie zlyhalo (HTTP ${res.status}): ${d.error || d.message || parts.join("; ") || "neznáma chyba"}`; }
      renderArbBody();
      return "failed";
    };
    try {
      let res = await sendIncorrect();
      let d = res.data || {};
      adopt(d);
      const outcome = applyResult(res, d);
      if (outcome === "retryable") {
        keep();
        if (window.confirm(`Hlásenie je čiastočné (HTTP ${res.status}: ${d.error || d.review_error || d.archive_error || d.override_error || "retryable"}). Token (epizóda ${tok.episode_since}) je uložený pred odoslaním — ${storedNote()} — a tlačidlo „Skúsiť znova“ zostane dostupné ${imStorageVolatile() ? "kým je otvorená táto stránka" : "aj po obnovení/prune karty"}. Chcete skúsiť znova hneď?`)) {
          res = await sendIncorrect();
          d = res.data || {};
          adopt(d);
          if (applyResult(res, d) === "retryable") {
            keep();
            { S.arbNotice = ""; S.arbMsg = `Hlásenie stále čaká — použite tlačidlo „Skúsiť znova“ v bani hore (HTTP ${res.status}).`; }
            renderArbBody();
          }
        } else {
          { S.arbNotice = ""; S.arbMsg = `Hlásenie je uložené a čaká — tlačidlo „Skúsiť znova“ je v bani hore ${imStorageVolatile() ? ` (${storedNote()})` : `aj po obnovení stránky/prune karty (${storedNote()})`}.`; }
          renderArbBody();
        }
      }
    } catch (err) {
      keep();
      { S.arbNotice = ""; S.arbMsg = `Nahlásenie sa nepodarilo odoslať: ${err.message} — token (pred odoslaním) ${storedNote()}, skúste tlačidlo „Skúsiť znova“ hore.`; }
      renderArbBody();
    } finally {
      if (badBtn.isConnected) { badBtn.disabled = false; if (badBtn.textContent === "Nahlasujem…") badBtn.textContent = origText; }
    }
  }
}, true);
const tickedExpiredProofs = new Set();
function updateFreshnessOnTick(n) {
  const sf = globalThis.SurebetFreshness;
  if (!sf || typeof sf.evaluateReactionWindow !== "function") return;
  const attr = (el, k) => (el.getAttribute ? el.getAttribute(k) : null);
  const setAttr = (el, k, v) => { if (el.setAttribute) el.setAttribute(k, String(v)); };
  const ahead = sf.DEFAULT_CLOCK_AHEAD_SEC ?? 5;
  const safeAge = (ts) => {
    const raw = n - ts;
    return raw < -ahead ? null : Math.max(0, raw);
  };
  for (const pill of $$("[data-fresh-pill]")) {
    const phase = attr(pill, "data-fresh-phase") || "";
    const tsRaw = attr(pill, "data-fresh-ts");
    const ts = tsRaw !== null && tsRaw !== "" && Number.isFinite(+tsRaw) ? +tsRaw : null;
    const untilRaw = attr(pill, "data-fresh-until");
    const until = untilRaw !== null && untilRaw !== "" && Number.isFinite(+untilRaw) ? +untilRaw : null;
    if (ts === null && until === null) continue;
    const soft = Number(attr(pill, "data-fresh-soft") || 10);
    const hard = Number(attr(pill, "data-fresh-hard") || 15);
    const ttl = Number(attr(pill, "data-fresh-ttl") || 300);
    const pubMax = Number(attr(pill, "data-fresh-pubmax") || 30);
    const est = attr(pill, "data-fresh-est") === "1";
    const effHard = typeof sf.effectiveHardLimit === "function" ? sf.effectiveHardLimit(hard, pubMax) : (hard > 0 && pubMax > 0 ? Math.min(hard, pubMax) : (hard || pubMax));
    const age = ts !== null ? safeAge(ts) : null;
    const ageLbl = age !== null ? sf.formatAge(age) : null;
    let badge = null, tagCls = null, banner = null, tone = null, nextPhase = phase, nextZone = null, tip = null;
    if (phase === "confirmed_window" || phase === "estimated_window" || phase === "expired") {
      const deadlineExp = until !== null && until <= n;
      const pubExp = age !== null && pubMax > 0 && age > pubMax;
      const exp = phase === "expired" || deadlineExp || pubExp || age === null;
      const rw = sf.evaluateReactionWindow(age, { latency_warn_soft_sec: soft, latency_warn_hard_sec: hard }, {
        publishMaxAgeSec: pubMax, estimated: est, expired: exp,
      });
      badge = rw.badge_sk;
      tone = rw.tone;
      tagCls = sf.toneToTagClass(rw.tone);
      banner = rw.banner_sk;
      nextZone = rw.zone;
      nextPhase = (phase === "expired" || deadlineExp || pubExp || age === null) ? "expired" : phase;
      tip = rw.zone === "expired"
        ? `Reakčné okno potvrdeného kurzu vypršalo${effHard > 0 ? ` (limit ${sf.formatThreshold(effHard)})` : ""}. Pred podaním spustite „Overiť kurzy“.`
        : rw.zone === "elevated"
          ? `Vek potvrdeného kurzu presiahol ${sf.formatThreshold(soft)} — odporúčame rýchle podanie alebo opätovné overenie.`
          : `Vek potvrdeného kurzu od revalidácie (optimálne reakčné okno ≤ ${sf.formatThreshold(soft)}).`;
    } else if (phase === "revalidation_pending" && ageLbl) {
      badge = `Overuje sa… · ponuka ${ageLbl}`;
      tone = "info";
      tagCls = "rs";
      nextZone = "waiting";
      tip = `Prebieha prioritná kontrola kurzov u stávkoviek. Pasívny vek v ponuke: ${ageLbl}.`;
    } else if (phase === "passive_catalog" && age !== null) {
      const overTtl = ttl > 0 && age > ttl;
      const ttlLbl = sf.formatThreshold(ttl);
      const showPassiveAge = overTtl && Math.floor(age + 0.5) > ttl;
      badge = overTtl ? (showPassiveAge ? `Starší kurz v ponuke · ${ageLbl}` : `Starší kurz v ponuke (> ${ttlLbl})`) : `Čaká na potvrdenie · vek v ponuke ${ageLbl}`;
      tone = overTtl ? "warn" : "neutral";
      tagCls = overTtl ? "warn" : "stale";
      nextZone = "waiting";
      banner = overTtl ? `Starší kurz v ponuke (> ${ttlLbl}) — pred stávkou overte kurzy.` : null;
      tip = overTtl
        ? `Pasívny kurz v ponuke presiahol kandidátny limit ${ttlLbl}. Pred stávkou je nutné overenie kurzov.`
        : `Vek kurzu v pasívnej ponuke (kandidátny limit ${ttlLbl}). Reakčné okno (≤ ${sf.formatThreshold(soft)} / > ${sf.formatThreshold(effHard)}) začína plynúť až po potvrdení kurzov.`;
    }
    if (badge !== null) {
      pill.textContent = badge;
      pill.className = `tag ${tagCls}`;
      if (nextPhase) setAttr(pill, "data-fresh-phase", nextPhase);
      if (nextZone) setAttr(pill, "data-fresh-zone", nextZone);
      if (tip) setAttr(pill, "title", tip);
      const card = pill.closest ? pill.closest(".opp") : null;
      const alertsBox = card && card.querySelector ? card.querySelector("[data-fresh-alerts-for]") : null;
      const slot = alertsBox && alertsBox.querySelector ? alertsBox.querySelector("[data-fresh-banner-slot]") : null;
      if (slot) {
        const nextBanner = banner ? `<div class="banner ${tone === "bad" ? "bad" : "warn"}" data-fresh-banner>${I.warn}<div>${esc(banner)}</div></div>` : "";
        if (slot.innerHTML !== nextBanner) slot.innerHTML = nextBanner;
        if (alertsBox) {
          const hasOther = Boolean(alertsBox.querySelector && alertsBox.querySelector(".banner:not([data-fresh-banner])"));
          alertsBox.hidden = !(banner || hasOther);
        }
      }
    }
  }
  for (const lp of $$("[data-leg-fresh-pill]")) {
    const phase = attr(lp, "data-leg-fresh-phase") || "";
    const tsRaw = attr(lp, "data-leg-fresh-ts");
    const ts = tsRaw !== null && tsRaw !== "" && Number.isFinite(+tsRaw) ? +tsRaw : null;
    const untilRaw = attr(lp, "data-fresh-until");
    const until = untilRaw !== null && untilRaw !== "" && Number.isFinite(+untilRaw) ? +untilRaw : null;
    if (ts === null && until === null) continue;
    const book = sf.bookShortName(attr(lp, "data-leg-book") || "");
    const soft = Number(attr(lp, "data-fresh-soft") || 10);
    const hard = Number(attr(lp, "data-fresh-hard") || 15);
    const ttl = Number(attr(lp, "data-fresh-ttl") || 300);
    const pubMax = Number(attr(lp, "data-fresh-pubmax") || 30);
    const effHard = typeof sf.effectiveHardLimit === "function" ? sf.effectiveHardLimit(hard, pubMax) : (hard > 0 && pubMax > 0 ? Math.min(hard, pubMax) : (hard || pubMax));
    const age = ts !== null ? safeAge(ts) : null;
    const ageLbl = age !== null ? sf.formatAge(age) : null;
    if (phase === "confirmed" || phase === "estimated" || phase === "stale") {
      const deadlineExp = until !== null && until <= n;
      const pubExp = age !== null && pubMax > 0 && age > pubMax;
      const isExp = phase === "stale" || deadlineExp || pubExp || age === null;
      const rw = sf.evaluateReactionWindow(age, { latency_warn_soft_sec: soft, latency_warn_hard_sec: hard }, {
        publishMaxAgeSec: pubMax, estimated: phase === "estimated", expired: isExp,
      });
      const verb = rw.zone === "expired" ? "vypršalo" : (phase === "estimated" ? "overené" : "potvrdené");
      lp.textContent = ageLbl ? `${book} · ${verb} ${ageLbl}` : `${book} · ${verb}`;
      lp.className = `leg-fresh-pill ${rw.tone}`;
      setAttr(lp, "data-fresh-zone", rw.zone);
      if (isExp) setAttr(lp, "data-leg-fresh-phase", "stale");
      const tip = rw.zone === "expired"
        ? `${book}: potvrdenie kurzu vypršalo${ageLbl ? ` (${ageLbl})` : ""}${effHard > 0 ? ` (limit ${sf.formatThreshold(effHard)})` : ""} — pred podaním znova overte.`
        : rw.zone === "elevated"
          ? `${book}: kurz ${verb} pred ${ageLbl} — reakčné okno sa spomaľuje (> ${sf.formatThreshold(soft)}).`
          : `${book}: kurz ${verb}${ageLbl ? ` pred ${ageLbl}` : ""} (reakčné okno OK).`;
      setAttr(lp, "title", tip);
    } else if (phase === "revalidation_pending" && ageLbl) {
      lp.textContent = `${book} · overuje sa (${ageLbl})`;
      lp.className = "leg-fresh-pill info";
      setAttr(lp, "data-fresh-zone", "waiting");
    } else if (phase === "passive_catalog" && age !== null) {
      const overTtl = ttl > 0 && age > ttl;
      lp.textContent = `${book} · ponuka ${ageLbl}`;
      lp.className = `leg-fresh-pill ${overTtl ? "warn" : "neutral"}`;
      setAttr(lp, "data-fresh-zone", "waiting");
    }
  }
  for (const cp of $$("[data-leg-cell-pill]")) {
    const phase = attr(cp, "data-leg-fresh-phase") || "";
    const tsRaw = attr(cp, "data-leg-fresh-ts");
    const ts = tsRaw !== null && tsRaw !== "" && Number.isFinite(+tsRaw) ? +tsRaw : null;
    const untilRaw = attr(cp, "data-fresh-until");
    const until = untilRaw !== null && untilRaw !== "" && Number.isFinite(+untilRaw) ? +untilRaw : null;
    if (ts === null && until === null) continue;
    const book = sf.bookShortName(attr(cp, "data-leg-book") || "");
    const soft = Number(attr(cp, "data-fresh-soft") || 10);
    const hard = Number(attr(cp, "data-fresh-hard") || 15);
    const ttl = Number(attr(cp, "data-fresh-ttl") || 300);
    const pubMax = Number(attr(cp, "data-fresh-pubmax") || 30);
    const effHard = typeof sf.effectiveHardLimit === "function" ? sf.effectiveHardLimit(hard, pubMax) : (hard > 0 && pubMax > 0 ? Math.min(hard, pubMax) : (hard || pubMax));
    const age = ts !== null ? safeAge(ts) : null;
    const ageLbl = age !== null ? sf.formatAge(age) : null;
    if (phase === "confirmed" || phase === "estimated" || phase === "stale") {
      const deadlineExp = until !== null && until <= n;
      const pubExp = age !== null && pubMax > 0 && age > pubMax;
      const isExp = phase === "stale" || deadlineExp || pubExp || age === null;
      const rw = sf.evaluateReactionWindow(age, { latency_warn_soft_sec: soft, latency_warn_hard_sec: hard }, {
        publishMaxAgeSec: pubMax, estimated: phase === "estimated", expired: isExp,
      });
      cp.className = `leg-fresh-pill ${rw.tone}`;
      setAttr(cp, "data-fresh-zone", rw.zone);
      if (isExp) setAttr(cp, "data-leg-fresh-phase", "stale");
      const pEl = cp.querySelector ? cp.querySelector("[data-leg-cell-prefix]") : null;
      const verb = rw.zone === "expired" ? "vypršalo" : (phase === "estimated" ? "overené" : "potvrdené");
      if (pEl) pEl.textContent = `${verb} `;
      const qEl = cp.querySelector ? cp.querySelector("[data-quote-ts]") : null;
      if (qEl && age === null) qEl.textContent = "–";
      const tip = rw.zone === "expired"
        ? `${book}: potvrdenie kurzu vypršalo${ageLbl ? ` (${ageLbl})` : ""}${effHard > 0 ? ` (limit ${sf.formatThreshold(effHard)})` : ""} — pred podaním znova overte.`
        : rw.zone === "elevated"
          ? `${book}: kurz ${verb} pred ${ageLbl} — reakčné okno sa spomaľuje (> ${sf.formatThreshold(soft)}).`
          : `${book}: kurz ${verb}${ageLbl ? ` pred ${ageLbl}` : ""} (reakčné okno OK).`;
      setAttr(cp, "title", tip);
    } else if (phase === "passive_catalog" && age !== null) {
      const overTtl = ttl > 0 && age > ttl;
      cp.className = `leg-fresh-pill ${overTtl ? "warn" : "neutral"}`;
      setAttr(cp, "data-fresh-zone", "waiting");
    }
  }
}
function tick() {
  const n = now();
  if (S.route.view === "ops" && OPS.guardUntil && opsNow() > OPS.guardUntil) renderOpsBody(S.opsData);
  if (S.arb) $('#manual-calc')?.refresh?.(S.arb,n);
  const expiredProofs = $$("[data-proof-until]").filter((el) => {
    const pu = +(el.dataset?.proofUntil ?? el.getAttribute?.("data-proof-until"));
    if (!Number.isFinite(pu) || pu > n) return false;
    const sig = `${el.dataset?.oppKey || el.getAttribute?.("data-opp-key") || ""}|${pu}`;
    if (tickedExpiredProofs.has(sig)) return false;
    tickedExpiredProofs.add(sig);
    return true;
  });
  if (expiredProofs.length) renderArbList();
  globalThis.PrepPanel?.tick?.(n);
  for (const el of $$("[data-ago]")) el.textContent = ago(n - +el.dataset.ago);
  for (const el of $$("[data-quote-ts]")) el.textContent = ago(Math.max(0, n - +el.dataset.quoteTs)); // dynamický vek: now − confirmed_at / updated
  updateFreshnessOnTick(n);
  for (const el of $$("[data-until]")) if (n > +el.dataset.until) el.remove();
  for (const el of $$("[data-exp]")) el.classList.toggle("stale", n > +el.dataset.exp);
  for (const el of $$("[data-left]")) {
    const l = +el.dataset.left - n;
    el.textContent = l > 0 ? `ešte ${ago(l)}` : "expirované";
    el.classList.toggle("down", l <= 0);
  }
  $("#clock").textContent = new Date(n * 1000).toLocaleTimeString("sk-SK");
  while (rateWin.length && rateWin[0] < n - 60) rateWin.shift();
  const r = $("#feedrate");
  if (r) r.textContent = `${rateWin.length}/min`;
}

// ------------------------------------------------------------------ klávesové skratky, fokus & prístupnosť

function prefersReducedMotion() {
  try { return Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches); }
  catch { return false; }
}

function focusSafe(el) {
  if (!el || typeof el.focus !== "function") return;
  try { el.focus({ preventScroll: true }); }
  catch { try { el.focus(); } catch { /* Node VM safe */ } }
}

function getFocusableIn(container) {
  if (!container || typeof container.querySelectorAll !== "function") return [];
  return Array.from(container.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]")).filter((el) => {
    if (!el || el.disabled || el.hidden) return false;
    if (el.getAttribute?.("tabindex") === "-1") return false;
    if (el.getAttribute?.("aria-hidden") === "true") return false;
    if (el.closest?.("[hidden], .hidden")) return false;
    if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return false;
    return true;
  });
}

function trapDialogTab(e, dialogEl) {
  if (!e || e.key !== "Tab" || !dialogEl) return;
  const focusables = getFocusableIn(dialogEl);
  if (!focusables.length) {
    e.preventDefault?.();
    return;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = typeof document !== "undefined" ? (document.activeElement || null) : null;
  const inDlg = Boolean(active && (typeof dialogEl.contains === "function" ? dialogEl.contains(active) : focusables.includes(active)));
  if (e.shiftKey) {
    if (!inDlg || active === first) {
      e.preventDefault?.();
      focusSafe(last);
    }
  } else if (!inDlg || active === last) {
    e.preventDefault?.();
    focusSafe(first);
  }
}

function isEditableTarget(el) {
  if (!el) return false;
  const tag = String(el.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (el.isContentEditable === true) return true;
  const ce = el.getAttribute?.("contenteditable");
  if (ce !== null && ce !== undefined && String(ce).toLowerCase() !== "false") return true;
  const anc = el.closest?.("input, textarea, select, [contenteditable]");
  if (anc) {
    const aTag = String(anc.tagName || "").toUpperCase();
    if (aTag === "INPUT" || aTag === "TEXTAREA" || aTag === "SELECT") return true;
    const ace = anc.getAttribute?.("contenteditable");
    if (ace !== null && ace !== undefined && String(ace).toLowerCase() !== "false") return true;
  }
  return false;
}

function arbCardKey(card) {
  if (!card) return "";
  return card.dataset?.oppKey || card.getAttribute?.("data-opp-key")
    || card.dataset?.pendingKey || card.getAttribute?.("data-pending-key") || "";
}

function applyKbdSelectedCard(opts = {}) {
  try {
    const cards = $$("#arblist .opp");
    let matched = null;
    for (const c of cards) {
      const hit = Boolean(S.kbdSelectedKey && arbCardKey(c) === S.kbdSelectedKey);
      c.classList?.toggle?.("is-kbd-selected", hit);
      if (hit) {
        c.setAttribute?.("data-kbd-selected", "1");
        matched = c;
      } else {
        c.removeAttribute?.("data-kbd-selected");
      }
    }
    if (matched && opts.scroll) {
      try {
        matched.scrollIntoView?.({ block: "nearest", behavior: prefersReducedMotion() ? "auto" : "smooth" });
      } catch {
        matched.scrollIntoView?.();
      }
    }
    return matched;
  } catch {
    return null;
  }
}

function isManualCalcOpen() {
  const panel = $("#manual-calc");
  return Boolean(panel && !panel.hidden);
}

function closeManualCalc() {
  const panel = $("#manual-calc");
  if (!panel || panel.hidden) return false;
  const openerEl = panel._openerEl || null;
  const openerKey = panel._openerKey || null;
  panel._openerEl = null;
  panel._openerKey = null;
  panel.hidden = true;
  panel.refresh = null;
  panel.replaceChildren?.();
  if (openerEl && openerEl.isConnected !== false && typeof openerEl.focus === "function") {
    focusSafe(openerEl);
  } else if (openerKey) {
    const card = $$("#arblist .opp").find((c) => arbCardKey(c) === openerKey);
    focusSafe(card?.querySelector?.("[data-calc]"));
  }
  return true;
}

let shortcutsModalOpen = false;
let shortcutsOpenerEl = null;

function ensureShortcutsModalEl() {
  let el = $("#shortcuts-modal");
  if (!el && typeof document !== "undefined" && document.body?.appendChild) {
    el = document.createElement("div");
    el.id = "shortcuts-modal";
    el.setAttribute?.("role", "dialog");
    el.setAttribute?.("aria-modal", "true");
    el.setAttribute?.("aria-labelledby", "shortcuts-modal-title");
    el.className = "pp-overlay shortcuts-overlay hidden";
    document.body.appendChild(el);
  }
  return el;
}

function openShortcutsModal(opener) {
  const el = ensureShortcutsModalEl();
  if (!el) return;
  shortcutsOpenerEl = opener || (typeof document !== "undefined" ? document.activeElement : null) || $("#shortcuts-help-btn") || null;
  shortcutsModalOpen = true;
  el.className = "pp-overlay shortcuts-overlay";
  el.setAttribute?.("role", "dialog");
  el.setAttribute?.("aria-modal", "true");
  el.setAttribute?.("aria-labelledby", "shortcuts-modal-title");
  el.innerHTML = `<div class="pp-backdrop" data-shortcuts-close></div>
    <div class="shortcuts-dialog">
      <div class="pp-head">
        <div class="pp-head-main">
          <h2 id="shortcuts-modal-title">Klávesové skratky</h2>
          <div class="s muted">Rýchle ovládanie pracovnej stanice · neaktívne vo vstupných poliach</div>
        </div>
        <button type="button" class="btn" id="shortcuts-close-btn" data-shortcuts-close aria-label="Zavrieť prehľad skratiek">Zavrieť</button>
      </div>
      <div class="pp-body">
        <div class="an-scroll">
          <table class="tbl shortcuts-tbl">
            <thead><tr><th>Kláves</th><th>Akcia</th></tr></thead>
            <tbody>
              <tr><td><kbd>?</kbd></td><td>Otvoriť alebo zavrieť prehľad klávesových skratiek</td></tr>
              <tr><td><kbd>1</kbd> – <kbd>5</kbd></td><td>Prepnúť sekciu (<kbd>1</kbd> Arbitráž, <kbd>2</kbd> BetTracker, <kbd>3</kbd> Analytika, <kbd>4</kbd> Zdroje, <kbd>5</kbd> Správa)</td></tr>
              <tr><td><kbd>/</kbd></td><td>Fokus na aktívny filter alebo vyhľadávanie</td></tr>
              <tr><td><kbd>f</kbd></td><td>Prepnúť filter „Iba realizovateľné“ na Arbitráži</td></tr>
              <tr><td><kbd>j</kbd> / <kbd>k</kbd></td><td>Posunúť výber karty príležitosti nadol / nahor</td></tr>
              <tr><td><kbd>p</kbd></td><td>Otvoriť panel prípravy arbitráže pre vybranú (alebo prvú) kartu</td></tr>
              <tr><td><kbd>r</kbd></td><td>Spustiť revalidáciu („Overiť kurzy“) pre vybranú kartu</td></tr>
              <tr><td><kbd>t</kbd></td><td>Prepnúť tmavý / svetlý režim</td></tr>
              <tr><td><kbd>Esc</kbd></td><td>Zavrieť vrchný dialóg alebo panel a vrátiť fokus</td></tr>
            </tbody>
          </table>
        </div>
        <p class="note">Všetky jednoklávesové skratky sú automaticky blokované pri písaní do textových polí a pri podržaní Ctrl / Cmd / Alt. Kláves <kbd>Esc</kbd> funguje vždy.</p>
      </div>
    </div>`;
  el.querySelectorAll?.("[data-shortcuts-close]")?.forEach?.((btn) => {
    btn.addEventListener?.("click", () => closeShortcutsModal());
  });
  $("#shortcuts-help-btn")?.setAttribute?.("aria-expanded", "true");
  focusSafe(el.querySelector?.("#shortcuts-close-btn") || getFocusableIn(el)[0]);
}

function closeShortcutsModal() {
  if (!shortcutsModalOpen) return false;
  shortcutsModalOpen = false;
  const openerEl = shortcutsOpenerEl;
  shortcutsOpenerEl = null;
  const el = $("#shortcuts-modal");
  if (el) {
    el.className = "pp-overlay shortcuts-overlay hidden";
    el.innerHTML = "";
  }
  $("#shortcuts-help-btn")?.setAttribute?.("aria-expanded", "false");
  if (openerEl && openerEl.isConnected !== false && typeof openerEl.focus === "function") {
    focusSafe(openerEl);
  } else {
    focusSafe($("#shortcuts-help-btn"));
  }
  return true;
}

function toggleShortcutsModal(opener) {
  if (shortcutsModalOpen) closeShortcutsModal();
  else openShortcutsModal(opener);
}

function focusActiveFilterInput() {
  if (S.route.view === "arb" || $("#afmin")) {
    const afmin = $("#afmin");
    if (afmin && !afmin.disabled && !afmin.hidden) {
      focusSafe(afmin);
      afmin.select?.();
      return true;
    }
  }
  const appEl = $("#app");
  if (!appEl || typeof appEl.querySelectorAll !== "function") return false;
  const candidates = Array.from(appEl.querySelectorAll('input[type="search"], .search input, input[type="text"], input[type="number"], select'));
  const target = candidates.find((el) => {
    if (!el || el.disabled || el.hidden) return false;
    if (el.closest?.("[hidden], .hidden")) return false;
    const det = el.closest?.("details");
    if (det && !det.open) return false;
    if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return false;
    return true;
  });
  if (target) {
    focusSafe(target);
    target.select?.();
    return true;
  }
  return false;
}

const WORKSPACE_SHORTCUTS = {
  "1": "#/arb",
  "2": "#/bettracker",
  "3": "#/analytics",
  "4": "#/books",
  "5": "#/ops",
};

function handleInspectorKeydown(e) {
  if (!e) return;
  const key = e.key;

  // Focus trap v modáli klávesových skratiek
  if (key === "Tab" && shortcutsModalOpen) {
    const ov = $("#shortcuts-modal");
    const dlg = ov?.querySelector?.(".shortcuts-dialog");
    const trapRoot = (dlg && getFocusableIn(dlg).length) ? dlg : ov;
    if (trapRoot) trapDialogTab(e, trapRoot);
    return;
  }

  // Escape funguje vždy (aj zo vstupného poľa vnútri modálu/panela) podľa priority vrchného okna
  if (key === "Escape") {
    if (e.defaultPrevented || e._surebetHandled) return;
    if (shortcutsModalOpen) {
      e._surebetHandled = true;
      e.preventDefault?.();
      closeShortcutsModal();
      return;
    }
    if (globalThis.PrepPanel?._state?.modal?.open) {
      e._surebetHandled = true;
      e.preventDefault?.();
      globalThis.PrepPanel.closeSupportModal?.();
      return;
    }
    if (globalThis.PrepPanel?._state?.prep?.open) {
      e._surebetHandled = true;
      e.preventDefault?.();
      globalThis.PrepPanel.closePrepPanel?.();
      return;
    }
    if (isManualCalcOpen()) {
      e._surebetHandled = true;
      e.preventDefault?.();
      closeManualCalc();
      return;
    }
    return;
  }

  // Prísna ochrana vstupných polí a systémových modifikátorov
  if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
  const activeEl = typeof document !== "undefined" ? (document.activeElement || null) : null;
  if (isEditableTarget(e.target) || isEditableTarget(activeEl)) return;

  // ? prepína prehľad klávesových skratiek (Shift+? je na klávesnici bežné)
  if (key === "?") {
    e.preventDefault?.();
    toggleShortcutsModal(activeEl || $("#shortcuts-help-btn"));
    return;
  }

  // Ak je otvorený ľubovoľný modál/panel, neprepúšťaj pracoviskové skratky pod neho
  if (shortcutsModalOpen || globalThis.PrepPanel?._state?.modal?.open || globalThis.PrepPanel?._state?.prep?.open) {
    return;
  }

  if (e.shiftKey) return;

  if (Object.prototype.hasOwnProperty.call(WORKSPACE_SHORTCUTS, key)) {
    e.preventDefault?.();
    if (typeof location !== "undefined") location.hash = WORKSPACE_SHORTCUTS[key];
    return;
  }

  if (key === "/") {
    if (focusActiveFilterInput()) e.preventDefault?.();
    return;
  }

  if (key === "t") {
    e.preventDefault?.();
    toggleTheme();
    return;
  }

  if (key === "f") {
    const chk = $("#afrealizable");
    if (chk && !chk.disabled) {
      e.preventDefault?.();
      chk.checked = !chk.checked;
      S.af.onlyRealizable = Boolean(chk.checked);
      renderArbList();
    }
    return;
  }

  if (key === "j" || key === "k") {
    const cards = $$("#arblist .opp");
    if (!cards.length) return;
    e.preventDefault?.();
    const curIdx = S.kbdSelectedKey ? cards.findIndex((c) => arbCardKey(c) === S.kbdSelectedKey) : -1;
    const nextIdx = key === "j"
      ? (curIdx < 0 ? 0 : Math.min(curIdx + 1, cards.length - 1))
      : (curIdx < 0 ? cards.length - 1 : Math.max(curIdx - 1, 0));
    S.kbdSelectedKey = arbCardKey(cards[nextIdx]);
    applyKbdSelectedCard({ scroll: true });
    return;
  }

  if (key === "p") {
    const cards = $$("#arblist .opp");
    if (!cards.length) return;
    const selected = S.kbdSelectedKey ? cards.find((c) => arbCardKey(c) === S.kbdSelectedKey) : null;
    const targetCard = selected || cards.find((c) => c.querySelector?.("[data-open-prep]")) || cards[0];
    const prepBtn = targetCard?.querySelector?.("[data-open-prep]") || null;
    if (prepBtn) {
      e.preventDefault?.();
      const oppKey = prepBtn.dataset?.openPrep || prepBtn.getAttribute?.("data-open-prep");
      globalThis.PrepPanel?.openPrepPanel?.(oppKey, { opener: prepBtn });
    }
    return;
  }

  if (key === "r") {
    if (!S.kbdSelectedKey) return;
    const selected = $$("#arblist .opp").find((c) => arbCardKey(c) === S.kbdSelectedKey);
    const revalBtn = selected?.querySelector?.("[data-reval-opp]") || null;
    if (revalBtn && !revalBtn.disabled) {
      e.preventDefault?.();
      if (typeof revalBtn.click === "function") revalBtn.click();
      else revalBtn.dispatch?.("click");
    }
  }
}

function initKeyboardShortcuts() {
  if (typeof document === "undefined") return;
  const helpBtn = $("#shortcuts-help-btn");
  if (helpBtn && !helpBtn._kbdBound && typeof helpBtn.addEventListener === "function") {
    helpBtn._kbdBound = true;
    helpBtn.addEventListener("click", () => toggleShortcutsModal(helpBtn));
  }
  if (!document._inspectorKbdBound && typeof document.addEventListener === "function") {
    document._inspectorKbdBound = true;
    document.addEventListener("keydown", handleInspectorKeydown);
  }
}

window.addEventListener("hashchange", onRoute);
setInterval(tick, 1000);
setInterval(loadBooks, 3000);
setInterval(() => { if (S.route.view === "b") loadTree(); }, 5000);
// potvrdenia (confirmed_at) neprichádzajú v kanáli zmien – detail sa preto obnoví aj periodicky
setInterval(() => { if (S.route.view === "b" && S.route.fid && S.right === "detail" && !document.hidden) loadEvent(); }, 5000);
setInterval(() => { if (S.route.view === "b" && S.right === "diag" && !document.hidden) loadDiag(); }, 5000);
setInterval(() => { if (S.route.view === "arb" && !document.hidden) loadArb(); }, 2000);
setInterval(() => { if (S.route.view === "servers" && !document.hidden) loadServers(); }, 2000);
setInterval(() => { if (S.route.view === "odds" && !document.hidden) loadOdds(); }, 3000);
setInterval(() => { if (S.route.view === "ops" && !document.hidden) loadOps(); }, 5000);
setInterval(() => { if (S.route.view === "quality" && !document.hidden) loadQuality(); }, 60000);
globalThis.__InspectorUI = { now, getArb: () => S.arb, oppAllocation, allocLegFor, actionLive, imEpisodeOf, pairLegs, eventSites };
globalThis.__InspectorShortcuts = {
  open: openShortcutsModal,
  close: closeShortcutsModal,
  toggle: toggleShortcutsModal,
  isOpen: () => shortcutsModalOpen,
  handleKeydown: handleInspectorKeydown,
  closeManualCalc,
};
initTheme();
initKeyboardShortcuts();
globalThis.PrepPanel?.init?.();
loadBooks();
