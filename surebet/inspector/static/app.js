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
function arbConfidencePreference() {
  try {
    const v = localStorage.getItem(ARB_CONF_PREF);
    if (v !== null && /^(?:100|\d{1,2})$/.test(v)) return v;
  } catch { /* Inspector funguje aj bez úložiska prehliadača. */ }
  return "80";
}
function rememberArbConfidence(v) {
  try { localStorage.setItem(ARB_CONF_PREF, v); } catch { /* iba preferencia */ }
}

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
  arb: null, af: { state: "active", mode: "all", min: "", conf: arbConfidencePreference(), sort: "profit" },
  ab: { dirty: { A: false, B: false }, msg: "", hist: null, histLane: "A", runs: null, explain: null },
  srv: null, ingest: false, odds: { bk: null, q: "", list: null, total: 0, res: null, resMissing: false },
  quality: { win: 60, sort: { key: "bookmaker", dir: 1 }, data: null, model: null,
    hist: null, histErr: null, histFor: null, histAt: 0, histLoading: false, histInflight: false,
    histLegacy: false, err: null, inflight: false },
  pane: "nav",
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
  if (!isFinite(sec)) return "–";
  sec = Math.max(0, sec);
  if (sec < 60) return `${Math.floor(sec)}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${String(Math.floor(sec % 60)).padStart(2, "0")}s`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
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

async function api(path) {
  const r = await fetch(path, { cache: "no-store" });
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
  if (p[0] === "arb" || p[0] === "servers" || p[0] === "books" || p[0] === "ops" || p[0] === "quality" || p[0] === "review" || p[0] === "proxy") return { view: p[0], bk: null, src: null, fid: null };
  if (p[0] === "odds") return { view: "odds", bk: p[1] || null, src: null, fid: p.slice(2).join("/") || null };
  if (p[0] === "b" && p[1]) return { view: "b", bk: p[1], src: p[2] || null, fid: p.slice(3).join("/") || null };
  return { view: "", bk: null, src: null, fid: null };
}
const go = (bk, src, fid) => { location.hash = `#/b/${enc(bk)}` + (src && fid ? `/${enc(src)}/${fid.split("/").map(enc).join("/")}` : ""); };

function onRoute() {
  const r = parseHash();
  if (!r.view) {
    if (!S.booksLoaded) return;
    if (S.books.length || S.ingest) return location.replace("#/books");
    S.route = r;
    closeStream();
    renderTabs();
    return renderEmpty();
  }
  const prev = S.route;
  S.route = r;
  renderTabs();
  if (r.view === "servers" || r.view === "books" || r.view === "odds" || r.view === "ops" || r.view === "quality" || r.view === "review" || r.view === "proxy") {
    closeStream();
    if (r.view === "servers") { if (prev.view !== "servers" || !$("#srvlist")) renderServersShell(); loadServers(); }
    else if (r.view === "books") renderBooksView();
    else if (r.view === "ops") renderOpsView();
    else if (r.view === "quality") renderQualityView();
    else if (r.view === "review") { if (typeof window.renderReviewView === "function") window.renderReviewView(); }
    else if (r.view === "proxy") { if (typeof window.renderProxyView === "function") window.renderProxyView(); }
    else {
      if (prev.fid !== r.fid) { S.odds.res = null; S.odds.resMissing = false; }
      loadOdds();
    }
    return;
  }
  if (r.view === "arb") {
    closeStream();
    renderArbShell();
    loadArb();
    return;
  }
  if (prev.view !== "b" || prev.bk !== r.bk || !$(".ws")) {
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
    if (S.route.view === "" && !S.books.length) renderEmpty();
  } catch (e) {
    setConn("bad", "inšpektor nedostupný");
  }
}

function bookState(b) { return b ? b.state : "waiting"; }

function renderTabs() {
  const el = $("#tabs");
  const v = S.route.view;
  const fixed = [["servers", "Servery"], ["books", "Stávkovky"], ["odds", "Kurzy"], ["ops", "Prevádzka"], ["quality", "Kvalita zberu"], ["review", "Identita & Review"], ["proxy", "Proxy"]]
    .map(([k, t]) => `<button class="tab fixed${v === k ? " on" : ""}" role="tab" data-view="${k}">${t}</button>`).join("");
  const html = fixed + S.books.map((b) => {
    const on = S.route.view === "b" && S.route.bk === b.bookmaker;
    const tip = `${b.bookmaker} – ${BOOK_STATE[b.state] || b.state}${b.enabled ? "" : " (objavená v exporte, nie je v BOOKMAKERS)"}`;
    return `<button class="tab${on ? " on" : ""}" role="tab" data-bk="${esc(b.bookmaker)}" title="${esc(tip)}">
      <i class="dot ${esc(b.state)}"></i>${esc(b.name)}<span class="cnt">${b.fixtures}</span></button>`;
  }).join("") + `<button class="tab arb${S.route.view === "arb" ? " on" : ""}" role="tab" data-arb="1">${I.bolt}Arbitráž</button>`;
  if (el.innerHTML !== html) el.innerHTML = html;
}
$("#tabs").addEventListener("click", (e) => {
  const t = e.target.closest(".tab");
  if (!t) return;
  if (t.dataset.arb) location.hash = "#/arb";
  else if (t.dataset.view === "odds") location.hash = `#/odds/${enc(S.odds.bk || (S.books[0] || {}).bookmaker || "")}`;
  else if (t.dataset.view) location.hash = `#/${t.dataset.view}`;
  else go(t.dataset.bk);
});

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
  $("#app").innerHTML = `<div class="arb"><div class="arb-in"><div id="srvhead"></div><div id="srvlist" class="stack"><div class="feed-foot">Načítavam…</div></div></div></div>`;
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
      ${streams ? `<table class="tbl" style="margin-top:8px"><tr><th>Stávkovka</th><th>Zdroj</th><th>Dostupnosť</th><th class="num">Zápasy</th><th>Epocha · seq</th><th>Posledná dávka</th><th>Vek</th><th></th></tr>${streams}</table>` : ""}
    </div>`;
  }).join("");
}

async function loadOps() {
  if (S.route.view !== "ops") return;
  try {
    const d = await api("/api/ops");
    renderOpsBody(d);
  } catch (e) {
    const el = $("#opsbody"); if (el) el.innerHTML = `<div class="banner bad">Prevádzku sa nepodarilo načítať: ${esc(e.message)}</div>`;
  }
}
function renderOpsView() {
  if (S.route.view !== "ops") return;
  if (!$("#opsbody")) $("#app").innerHTML = `<div class="arb"><div class="arb-in"><div id="opsbody" class="stack"><div class="feed-foot">Načítavam...</div></div></div></div>`;
  loadOps();
}
function renderOpsBody(d) {
  const el = $("#opsbody");
  if (!d || !el) return;
  const host = d.host || {};
  const h = host.host || {};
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
    <td class="mono">${m.last_batch ? agoEl(m.last_batch, "") : "–"}</td>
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
      <td class="num mono">${esc(alloc.discovery ?? "–")} / ${esc(alloc.refresh ?? "–")}<div class="dim">${wl.pending != null || wl.overdue != null ? `${esc(wl.pending ?? "–")} čaká · ${esc(wl.overdue ?? "–")} po lehote` : `${esc(wl.demand ?? "–")} dopyt · ${esc(wl.requests ?? "–")} požiadaviek`}</div></td>
      <td class="mono">${r.backoff_until ? `⛔ do ${fmtT(r.backoff_until)}` : "—"}<div class="dim">${last}${recent ? ` · ${recent}` : ""}</div></td>
      <td class="mono">${r.stale ? '<span class="tag stale">stale</span>' : '<span class="dim">čerstvé</span>'}<div class="dim">${r.observed_at ? agoEl(r.observed_at, "") : "bez času"}</div></td></tr>`;
  }).join("");
  const fr = (d.rates && d.rates.freshness) || {};
  const freshLine = fr.total == null ? "" : `<p class="note">Hlásenia tempa: ${esc(fr.total)} · ${esc(fr.fresh ?? 0)} fresh · ${esc(fr.stale ?? 0)} stale · ${esc(fr.unknown ?? 0)} bez času (stale po ${esc(fr.stale_after ?? "–")} s). Vek: ${(fr.buckets || []).map((b) => `${esc(b.lt != null ? `<${b.lt}` : `≥${b.gte}`)} s: ${esc(b.n)}`).join(" · ")}${d.rates && d.rates.truncated ? " · zoznam je skrátený" : ""}</p>`;
  el.innerHTML = `${states ? `<div class="card"><h3>Stav stávkoviek</h3>${states}</div>` : ""}<div class="card"><h3 style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">Prevádzka (statusové endpointy --ops)<span class="spacer"></span><a class="btn" href="#/quality">Kvalita zberu</a></h3>${apps || '<p class="note">Žiadny --ops endpoint nakonfigurovaný.</p>'}
    ${d.ops && d.ops.length ? `<table class="tbl" style="margin-top:8px"><tr><th>Endpoint</th><th>Stránka/automat</th><th>Stav</th><th>Posledný upload/accept</th><th class="num">Prijaté</th><th>Odmietnuté / stav</th></tr>${collectors || '<tr><td colspan="6" class="dim">brána nehlási žiadne stránky/automaty</td></tr>'}</table>` : ""}</div>
    <div class="card"><h3>Zdroje (príjem kurzov)</h3><table class="tbl"><tr><th>Stávkovka</th><th>Zdroj</th><th>Ingesting?</th><th class="num">Zápasy</th><th class="num">Trhy</th><th>Posledná dávka</th><th class="num">Vek otvorených trhov<br>&lt;30 / 30–119 / 120–599 / ≥600 s</th></tr>${srcRows || '<tr><td colspan="7" class="dim">žiadny zdroj</td></tr>'}</table>
    ${counts ? `<table class="tbl" style="margin-top:8px"><tr><th>Stávkovka</th><th>Zdroj</th><th>Športy</th><th class="num">Zápasy · trhy · výbery</th><th>Odmietnuté dávky/zápasy/trhy</th><th>Posledná dávka</th></tr>${counts}</table>` : ""}</div>
    <div class="card"><h3>Tempo zberu (adaptívne / pasívne)</h3><p class="note">Údaje pochádzajú z hlásení zberačov; pasívny režim nemá učenie tempa, preto sú adaptívne polia N/A. Stale = hlásenie staršie než ${esc((d.rates && d.rates.freshness && d.rates.freshness.stale_after) ?? "–")} s.</p>
    ${freshLine}
    <table class="tbl"><tr><th>Stávkovka / producent</th><th>Režim</th><th class="num">Tempo /s</th><th class="num">Vyťaženie</th><th class="num">Latencia</th><th class="num">Objav/obnova · front</th><th>Backoff · dôvody</th><th>Stav hlásenia</th></tr>${rateRows || '<tr><td colspan="8" class="dim">zberače nehlásia tempo</td></tr>'}</table></div>
    <div class="card"><h3>Konflikty producentov</h3>${conf || '<p class="note">Žiadny duplicate_producer ani multiple_producers.</p>'}</div>
    <div class="card"><h3>Host (--host-status)</h3>${host.error ? `<div class="banner bad">${esc(host.error)}</div>` : h.host ? `<div class="kv"><div><span>Hostname</span><b>${esc(h.host.hostname || "")}</b></div><div><span>CPU</span><b>${esc(h.host.cpu_count ?? "–")} · load ${esc((h.host.load || []).join(", "))}</b></div><div><span>RAM</span><b>voľných ${esc(h.host.mem_available_mb ?? "–")} / ${esc(h.host.mem_total_mb ?? "–")} MB</b></div>${disks}</div>${units}` : '<p class="note">--host-status nenakonfigurovaný.</p>'}${(h.alerts || []).length ? `<div class="banner warn">${esc(h.alerts.join(" · "))}</div>` : ""}</div>`;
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
    $("#app").innerHTML = `<div class="arb"><div class="arb-in stack" id="qbody">
      <div class="card"><h3>Kvalita zberu</h3><div id="qhead" class="note">Načítavam…</div></div>
      <div class="card" style="padding:0"><div style="overflow-x:auto" id="qov"><div class="feed-foot">Načítavam…</div></div></div>
      <div class="card"><h3>Zdroje a prostredie</h3><div id="qres"></div></div>
      <div class="card"><h3 style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">História kvality
        <span class="seg" id="qwin"></span><span class="note" style="margin-left:auto">15 min – 24 h · medzery sa nespájajú</span></h3>
        <div id="qhist"></div></div>
      ${bwSection()}
    </div></div>`;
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
      const wlBits = wl ? `front ${qnum(qn(wl.pending))} čaká · ${qnum(qn(wl.overdue))} po lehote` : "";
      if (allocBits || wlBits) lines.push(`<span class="dim">${[allocBits, wlBits].filter(Boolean).join(" · ")}</span>`);
      if (rt.backoff_until) lines.push(`<span class="dim">⛔ backoff do ${esc(fmtT(qn(rt.backoff_until)))}</span>`);
      const changes = Array.isArray(rt.adjustments) ? rt.adjustments : [];
      if (changes.length) lines.push(`<details><summary>Úpravy tempa (${changes.length})</summary>${changes.map((a) =>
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
  const head = Q_COLS.map((c) => `<th class="${c.text ? "" : "num"}"><button type="button" data-qsort="${c.key}"
    style="background:none;border:0;color:inherit;font:inherit;padding:0;cursor:pointer">${esc(c.label)}${sort.key === c.key ? (sort.dir < 0 ? " ▼" : " ▲") : ""}</button></th>`).join("");
  const body = rows.map((r) => `<tr>${Q_COLS.map((c) => `<td>${c.cell(r)}</td>`).join("")}</tr>`).join("");
  el.innerHTML = `<table class="tbl" style="min-width:1180px"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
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
    ? `<table class="tbl" style="margin-top:10px"><tr><th>Disk</th><th>Voľné</th><th>Celkom</th><th class="num">Použité</th></tr>${host.disks.map((x) => {
      if (!x || typeof x !== "object") return "";
      return `<tr><td class="mono">${esc(x.path ?? "–")}</td><td class="mono">${x.free_mb == null ? qUnknown : `${qnum(qn(x.free_mb), 1)} MB`}</td>
        <td class="mono">${x.total_mb == null ? qUnknown : `${qnum(qn(x.total_mb), 1)} MB`}</td>
        <td class="num mono">${x.used_pct == null ? qUnknown : `${qnum(qn(x.used_pct), 1)} %`}${x.error ? ` <span class="down">${esc(x.error)}</span>` : ""}</td></tr>`;
    }).join("")}</table>` : "";
  const units = qUnits(res);
  const shared = (u) => {
    if (u.shared === true) return true;
    const raw = String(u.label ?? u.name ?? "").replace(/^surebet-server-/, "").split(/[.@]/)[0].toLowerCase();
    return ["shared", "browser", "gateway", "inspector", "scanner"].includes(raw);
  };
  const unitsTable = units.length
    ? `<table class="tbl" style="margin-top:12px"><tr><th>Jednotka / zdieľané</th><th>Stav</th><th class="num">CPU</th><th class="num">Pamäť</th><th class="num">Špička / limit</th><th class="num">CPU čas</th><th class="num">Úlohy</th><th>Reštarty</th><th>Zdroje</th></tr>${units.map((u) => {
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
    }).join("")}</table>`
    : '<p class="note" style="margin-top:10px">Jednotky hosta nie sú dostupné.</p>';
  let histTable = "";
  if (res.history && typeof res.history === "object") {
    const entries = Array.isArray(res.history) ? res.history.map((v, i) => [String(i), v]) : Object.entries(res.history);
    const rows = entries.filter(([, v]) => v && typeof v === "object")
      .map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td>${qPairs(v)}</td></tr>`).join("");
    if (rows) histTable = `<div class="col-title" style="margin-top:12px">História (per stávkovka)</div>
      <table class="tbl"><tr><th>Kanál</th><th>Polia</th></tr>${rows}</table>`;
  }
  let procTable = "";
  if (res.processing && typeof res.processing === "object") {
    const nested = Object.values(res.processing).some((v) => v && typeof v === "object");
    const entries = nested ? Object.entries(res.processing).filter(([, v]) => v && typeof v === "object") : [["spolu", res.processing]];
    const rows = entries.map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td>${qPairs(v)}</td></tr>`).join("");
    if (rows) procTable = `<div class="col-title" style="margin-top:12px">Spracovanie</div>
      <table class="tbl"><tr><th>Kanál / fáza</th><th>Polia</th></tr>${rows}</table>`;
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
  if (!$("#booklist")) $("#app").innerHTML = `<div class="arb"><div class="arb-in"><div class="card"><h3>Stávkovky</h3><p class="note" style="margin:0">
    <b>Prijaté</b> = čo dashboard naozaj má (zjednotené cez všetky prúdy). <b>Úplnosť ponuky stávkovky sa neoveruje</b>: pri prúde je len zhoda s rozsahom,
    ktorý sám deklaroval. Rodina pre arbitráž platí len z registra, <span class="mono">--family</span> alebo súboru producentov; deklarácia servera sa len zobrazuje.</p></div>
    <div class="card" style="padding:0"><table class="tbl" id="booklist"></table></div></div></div>`;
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
  const el = $("#booklist");
  if (el.innerHTML !== html) el.innerHTML = html;
}

function renderOddsShell() {
  const bk = S.route.bk;
  if (S.odds.bk !== bk) S.odds = { bk, q: "", list: null, total: 0, res: null, resMissing: false };
  const opts = S.books.map((b) => `<option value="${esc(b.bookmaker)}"${b.bookmaker === bk ? " selected" : ""}>${esc(b.name)}</option>`).join("");
  $("#app").innerHTML = `<section class="ws"><div class="ws-bar"><h1>Zjednotené kurzy</h1>
      <select class="sel" id="oddsbk">${bk ? "" : "<option>–</option>"}${opts}</select>
      <label class="search" style="max-width:340px">${I.search}<input id="oddsq" placeholder="Hľadať zápas, tím, súťaž, ID…" autocomplete="off"></label>
      <span class="muted" id="oddscount"></span><span class="spacer"></span>
      <span class="note">trh vyberá najčerstejší dostupný prúd; priorita servera rozhoduje len pri rovnakom čase</span></div>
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
    <div><div class="col-title">Prúdy so zápasom</div><table class="tbl"><tr><th>Prúd (server/inštancia/zdroj)</th><th>Dostupnosť</th><th></th><th>Potvrdené</th><th class="num">Trhy</th><th class="num">Priorita</th><th></th></tr>${carriers}</table></div>
    ${excl ? `<div><div class="col-title">Vyradené trhy</div><table class="tbl"><tr><th>Trh</th><th>Dôvod</th><th>Kópie</th></tr>${excl}</table></div>` : ""}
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
    const d = JSON.parse(m.data);
    setConn("live", "živý kanál");
    if (d.epoch && d.epoch !== S.feedEpoch) {
      // iná história (zmazaný alebo iný adresár histórie): seq starých záznamov neplatia, kanál sa načíta znova
      if (S.feedEpoch) sysEntry("História inšpektora pre túto stávkovku je iná než pri poslednom načítaní (zmazaná alebo iný adresár histórie) – kanál sa načítal odznova.");
      S.feedEpoch = d.epoch;
      S.lastQ = d.after;
      S.feed = S.feed.filter((x) => x.k === "client");
      S.floor = d.after + 1; S.oldestDone = false;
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
  es.addEventListener("entries", (m) => onEntries(JSON.parse(m.data)));
  es.addEventListener("gap", (m) => {
    const d = JSON.parse(m.data);
    // prehliadač bol pozadu: kanál preskočí na novšie záznamy; staršie zobrazené by za dierou klamali o súvislosti
    S.feed = S.feed.filter((x) => x.k === "client" || x.q >= d.oldest);
    S.lastQ = Math.max(S.lastQ, d.oldest - 1);
    S.floor = d.oldest; S.oldestDone = false;
    sysEntry(`Kanál preskočil záznamy #${d.after + 1} – #${d.oldest - 1} (prehliadač bol pozadu alebo odpojený). Ak ich retencia ešte nezmazala, sú v histórii – „Načítať staršie“. Aktuálny stav zápasov je správny.`);
    loadTree(true);
    if (S.route.fid) loadEvent();
  });
  es.onerror = () => setConn("wait", "obnovuje spojenie…");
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
  const tip = `#${e.q} · prijaté inšpektorom ${fmtFull(e.t)}${e.ot ? `\npozorované zberačom ${fmtFull(e.ot)}` : ""}${e.st ? `\nčas zdroja ${fmtFull(e.st)}` : ""}`;
  if (e.k.startsWith("src_") || e.k === "client") {
    return `<div class="fe sys${cls === "bad" ? " bad" : ""}" title="${esc(tip)}"><span class="fe-t">${fmtT(e.t, true)}</span>
      <div class="fe-main"><span class="fe-k k-${cls}" style="display:inline-flex"><i></i>${label}</span>
      ${e.s ? `<span class="tag">${esc(e.s)}</span>` : ""} ${esc(e.x || "")}</div></div>`;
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
    <div class="fe-main"><div class="fe-ev">${e.l ? '<span class="live-b">LIVE</span> ' : ""}${esc(e.e || e.f)}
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

// ------------------------------------------------------------------ arbitráž

function renderArbShell() {
  $("#app").innerHTML = `<div class="arb"><div class="arb-in">
    <div class="card" id="arbctl"><div class="feed-foot">Načítavam…</div></div>
    <div class="card" id="arbab"><div id="abhead"></div><div id="abstats"></div></div>
    <div class="ctl" id="arbflt">
      <div class="seg" id="afstate"><button data-v="active">Platné</button><button data-v="invalid">Zaniknuté</button><button data-v="all">Všetky</button></div>
      <div class="seg" id="afmode"><button data-v="all">Všetko</button><button data-v="prematch">PREMATCH</button><button data-v="live">LIVE</button></div>
      <label class="field">Min. marža %<input id="afmin" type="number" step="0.1" min="0" value="${esc(S.af.min)}" placeholder="0"></label>
      <label class="field" title="Skóre dôkazov 0–100, nie pravdepodobnosť. Filter mení iba zobrazenie.">Minimálna istota párovania (%)
        <span class="conf-ctl"><input id="afconf" type="number" step="1" min="0" max="100" value="${esc(S.af.conf)}" placeholder="80">
        <input id="afconfr" type="range" min="0" max="100" step="1" value="${esc(S.af.conf === "" ? "0" : S.af.conf)}" aria-label="Minimálna istota párovania"></span></label>
      <label class="field">Zoradiť<select class="sel" id="afsort"><option value="profit">podľa marže</option><option value="conf">podľa istoty párovania</option><option value="fresh">podľa čerstvosti</option><option value="new">najnovšie</option></select></label>
      <span class="spacer"></span><span class="muted" id="afcount"></span>
    </div>
    <div id="arblist" style="display:flex;flex-direction:column;gap:10px"></div></div></div>`;
  segSet($("#afstate"), S.af.state); segSet($("#afmode"), S.af.mode); $("#afsort").value = S.af.sort;
  $("#afstate").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.af.state = b.dataset.v; segSet(e.currentTarget, b.dataset.v); renderArbList(); });
  $("#afmode").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; S.af.mode = b.dataset.v; segSet(e.currentTarget, b.dataset.v); renderArbList(); });
  $("#afmin").addEventListener("input", (e) => { S.af.min = e.target.value; renderArbList(); });
  $("#afconf").addEventListener("input", (e) => {
    if (!e.target.value || !Number.isFinite(e.target.valueAsNumber)) return;
    const v = String(Math.min(100, Math.max(0, Math.round(e.target.valueAsNumber))));
    S.af.conf = v;
    $("#afconfr").value = v;
    rememberArbConfidence(v);
    renderArbList();
  });
  $("#afconf").addEventListener("change", (e) => { e.target.value = S.af.conf; });
  $("#afconfr").addEventListener("input", (e) => {
    S.af.conf = String(Math.min(100, Math.max(0, Math.round(parseFloat(e.target.value) || 0))));
    $("#afconf").value = S.af.conf;
    rememberArbConfidence(S.af.conf);
    renderArbList();
  });
  $("#afsort").addEventListener("change", (e) => { S.af.sort = e.target.value; renderArbList(); });
  $("#arbctl").addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b || b.disabled) return;
    b.disabled = true;
    if (b.dataset.act === "start") {
      const r = await post("/api/arb/start", { min_profit: $("#arbmin").value, stake: $("#arbstake").value });
      S.arb = r.data.state || S.arb;
      if (!r.data.ok) S.arbMsg = r.data.message || r.data.error;
      else S.arbMsg = "";
    } else {
      const r = await post("/api/arb/stop");
      S.arb = r.data.state;
    }
    renderArbBody();
  });
  const ab = $("#arbab");
  ab.addEventListener("input", (e) => { const ed = e.target.closest("[data-editor]"); if (ed) S.ab.dirty[ed.dataset.editor] = true; });
  ab.addEventListener("change", (e) => {
    const sel = e.target.closest("select[data-preset]");
    if (!sel || !sel.value) return;
    const lane = sel.dataset.preset, p = S.arb.profiles.presets[sel.value];
    const ed = $(`[data-editor="${lane}"]`);
    ed.querySelector("[data-name]").value = p.name;
    for (const [k, v] of Object.entries(p.params)) {
      const f = ed.querySelector(`[data-param="${k}"]`);
      if (f && !f.disabled) { if (f.type === "checkbox") f.checked = v; else f.value = v; }
    }
    S.ab.dirty[lane] = true;
  });
  ab.addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-ab]");
    if (!b || b.disabled) return;
    const act = b.dataset.ab, lane = b.dataset.lane;
    const done = (r, ok) => { if (r.data && r.data.state) S.arb = r.data.state; S.ab.msg = ok ? "" : (r.data.error || r.data.message || ((r.data.check || {}).reasons || []).join("; ") || `HTTP ${r.status}`); };
    b.disabled = true;
    try {
      if (act === "toggle") {
        const on = !S.arb.profiles.state.compare.enabled;
        if (on && !confirm("Zapnúť tieňový výpočet B? Beží v procese Inspectora po produkčnom výpočte A a spotrebuje CPU (strop nižšie). Pri tlaku na zdroje sa sám pozastaví.")) return;
        const r = await post("/api/arb/compare", { enabled: on }); done(r, r.status === 200);
      } else if (act === "share") {
        const r = await post("/api/arb/compare", { max_cpu_share: Number($("#abshare").value) / 100 }); done(r, r.status === 200);
      } else if (act === "save") {
        const ed = $(`[data-editor="${lane}"]`), params = {};
        for (const f of ed.querySelectorAll("[data-param]")) params[f.dataset.param] = f.type === "checkbox" ? f.checked : Number(f.value);
        if (lane === "A" && !confirm("Zmeniť produkčný profil A? Mení len Inspector-only (diagnostickú) vrstvu; overenú vrstvu scannera mení iba povýšenie B.")) return;
        const r = await post("/api/arb/profile", { lane, name: ed.querySelector("[data-name]").value, params, preset: ed.querySelector("select[data-preset]").value || null });
        done(r, r.status === 200);
        if (r.status === 200) S.ab.dirty[lane] = false;
      } else if (act === "reset") {
        S.ab.dirty[lane] = false;
      } else if (act === "promote") {
        const chk = await api("/api/arb/promote");
        if (!chk.ok) { S.ab.msg = "B sa nedá povýšiť: " + chk.reasons.join("; "); }
        else if (confirm("Povýšiť profil B na produkciu? Scanner prevezme jeho overenú vrstvu bez reštartu; B dostane doterajšiu produkciu.")) {
          const r = await post("/api/arb/promote", {}); done(r, r.status === 200);
        }
      } else if (act === "rollback") {
        if (confirm("Vrátiť produkčný profil A pred poslednú zmenu?")) { const r = await post("/api/arb/rollback", {}); done(r, r.status === 200); }
      } else if (act === "clear") {
        const lanes = lane === "AB" ? ["A", "B"] : [lane];
        if (confirm(`Vymazať históriu príležitostí ${lanes.join(" a ")}? Aktívne príležitosti ani výpočet sa nezmenia, štatistiky behov ostávajú.`)) {
          const r = await post("/api/arb/history/clear", { lanes }); done(r, r.status === 200);
          S.ab.hist = null;
        }
      } else if (act === "hist") {
        S.ab.histLane = $("#abhlane").value;
        S.ab.hist = (await api(`/api/arb/history?lane=${S.ab.histLane}&limit=50`)).rows;
      } else if (act === "runs") {
        S.ab.runs = (await api("/api/arb/runs?limit=10")).runs;
      } else if (act === "explain") {
        const q = b.dataset.kind === "match" ? `kind=match&a=${enc(b.dataset.a)}&b=${enc(b.dataset.b)}` : `kind=opp&sig=${enc(b.dataset.sig)}`;
        try { S.ab.explain = await api(`/api/arb/explain?${q}`); } catch (err) { S.ab.explain = { error: err.message }; }
      }
    } finally {
      b.disabled = false;
      renderAB(true);
      renderArbList();
    }
  });
  if (S.arb) renderArbBody();
}

async function loadArb() {
  if (S.route.view !== "arb") return;
  try {
    const d = await api("/api/arb");
    S.off = d.now - Date.now() / 1000;
    S.arb = d;
    renderArbBody();
  } catch (e) {
    S.arb = null;
    if ($("#arblist")) $("#arblist").replaceChildren();
    const el = $("#arbctl"); if (el) el.innerHTML = `<div class="banner bad">Stav arbitráže sa nepodarilo načítať: ${esc(e.message)}</div>`;
  }
}

function renderArbBody() {
  const a = S.arb, el = $("#arbctl");
  if (!a || !el) return;
  const el2 = a.eligibility;
  const fams = Object.entries(el2.families);
  const canStart = el2.ok && !a.running;
  const keepInputs = document.activeElement && ["arbmin", "arbstake"].includes(document.activeElement.id);
  if (keepInputs) { renderArbStatus(); renderArbList(); return; }
  const minv = $("#arbmin") ? $("#arbmin").value : (a.params.min_profit ?? "");
  const stakev = $("#arbstake") ? $("#arbstake").value : (a.params.stake ?? "");
  el.innerHTML = `<div style="display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start">
      <div style="flex:1;min-width:280px"><h3>Ručné hľadanie arbitráží</h3>
        <p class="note" style="margin:0">Overené príležitosti prechádzajú publikačnou bránou; neoverené sú len diagnostické. Istota párovania je skóre dôkazov, nie nameraná pravdepodobnosť. Tá istá rodina stávkovky sa nepočíta proti sebe. Inspector nič neodosiela.</p>
        <div class="fams">${fams.length ? fams.map(([f, bks]) => `<span class="chip ok"><i class="dot ok"></i><b>${esc(f)}</b>${bks.length > 1 || bks[0] !== f ? ` ${esc(bks.join(", "))}` : ""}</span>`).join("") : '<span class="chip bad">žiadna použiteľná stávkovka</span>'}</div>
        ${(el2.excluded || []).length ? `<div class="fams">${el2.excluded.map((x) => `<span class="chip bad" title="${esc(JSON.stringify(x.claims || {}))}"><b>${esc(x.bookmaker)}</b> mimo arbitráže: ${esc(x.reason)}</span>`).join("")}</div>` : ""}
        ${!el2.ok ? `<div class="banner warn" style="margin-top:8px">${I.warn}<div>${esc(el2.reason)}</div></div>` : ""}
        ${S.arbMsg ? `<div class="banner bad" style="margin-top:8px">${esc(S.arbMsg)}</div>` : ""}
      </div>
      <div class="ctl">
        <label class="field">Min. zisk %<input id="arbmin" type="number" step="0.1" value="${esc(minv)}" placeholder="${esc(a.config.min_profit)} / LIVE ${esc(a.config.live_min_profit)}"></label>
        <label class="field">Vklad spolu<input id="arbstake" type="number" step="1" min="1" value="${esc(stakev)}" placeholder="${esc(a.config.stake)}"></label>
        <button class="btn primary" data-act="start" ${canStart ? "" : "disabled"} title="${esc(canStart ? "Spustiť hľadanie" : a.running ? "Hľadanie už beží" : el2.reason || "")}">${I.play}Spustiť hľadanie</button>
        <button class="btn danger" data-act="stop" ${a.running ? "" : "disabled"}>${I.pause}Zastaviť</button>
      </div></div>
    <div id="arbstatus" style="margin-top:10px"></div>`;
  renderArbStatus();
  renderArbList();
}

function renderArbStatus() {
  const a = S.arb, el = $("#arbstatus");
  if (!el) return;
  const c = a.counts || {};
  const ev = Object.entries(c.events || {}).map(([k, v]) => `${esc(k)}: ${v}`).join(" · ");
  el.innerHTML = a.running
    ? `<div class="banner info"><span class="conn live"><i></i></span><div>Beží od ${esc(fmtT(a.started_at))} · ${a.runs} behov · posledný ${agoEl(a.last_run)}
        · nájdené PREMATCH ${c.prematch ?? 0}, LIVE ${c.live ?? 0}${ev ? `<div class="dim">zápasy v exporte: ${ev}</div>` : ""}
        <div class="dim">limity: PREMATCH min ${esc(a.params.min_profit ?? a.config.min_profit)} %, vek ${esc(a.config.max_age_prematch_sec ?? "bez limitu")}; LIVE min ${esc(a.params.min_profit ?? a.config.live_min_profit)} %, vek ${esc(a.config.max_age_live_sec ?? "bez limitu")} s, športy ${esc(a.config.live_sports.join(", ") || "všetky")}</div></div></div>`
    : a.runs ? `<div class="banner warn">${I.warn}<div>Hľadanie je zastavené ${agoEl(a.stopped_at)} – zobrazené výsledky sa už neaktualizujú (posledný beh ${esc(fmtT(a.last_run))}).</div></div>`
    : `<div class="note">Hľadanie ešte nebolo spustené.</div>`;
  const diag = c.diagnostic || c.diagnostics || {};
  const dph = (ph, label) => {
    const x = diag[ph];
    if (!x) return "";
    const bits = [`porovnaní ${esc(x.comparisons ?? 0)}`, `dvojíc ${esc(x.pairs ?? 0)}`, `skupín ${esc(x.groups ?? 0)}`];
    if (x.ambiguous) bits.push(`nejednoznačné ${esc(x.ambiguous)}`);
    if (x.rejected) {
      const why = [[x.vetoed, "rozsudok iný zápas"], [x.blocked, "iná hlavička"], [x.conflict, "konflikt kotvy/inštancie"]]
        .filter(([n]) => n).map(([n, t]) => `${t} ${esc(n)}`).join(", ");
      bits.push(`zamietnuté ${esc(x.rejected)}${why ? ` (${why})` : ""}`);
    }
    if (x.candidates !== undefined) bits.push(`ziskových kandidátov ${esc(x.candidates)}`);
    if (x.stamp_changed) bits.push(`vyradené pre zmenu hlavičiek počas behu ${esc(x.stamp_changed)}`);
    if (x.native_invalid) bits.push(`vyradené pre neplatnú natívnu cenu ${esc(x.native_invalid)}`);
    if (x.opportunities !== undefined) bits.push(`príležitostí ${esc(x.opportunities)}`);
    if (x.registry_available === false) bits.push("dôkazový register nedostupný");
    return `${label}: ${bits.join(" · ")}${x.truncated ? ' <span class="tag warn">zoznam skrátený</span>' : ""}`;
  };
  const dtxt = [dph("prematch", "PREMATCH"), dph("live", "LIVE")].filter(Boolean).join("<br>");
  if (dtxt) el.innerHTML += `<div class="note" style="margin-top:6px">Diagnostika párovania – ${dtxt}</div>`;
  if (a.error) el.innerHTML += `<div class="banner bad" style="margin-top:6px">Chyba behu: ${esc(a.error)}</div>`;
  renderAB(false);
}

// ------------------------------------------------------------------ porovnanie profilov A/B

const AB_REJECT = { below_threshold: "pod prahom istoty profilu", stamp_changed: "zmena hlavičiek počas výpočtu",
  native_invalid: "natívna cena už neplatí" };
const AB_INVALID = { price_change: "zmena kurzu", source_unavailable: "zdroj nedostupný", removed: "zápas zmizol",
  went_live: "prechod do LIVE", market_removed: "trh odstránený", market_status: "trh pozastavený/uzavretý",
  selection: "výber nedostupný", expired: "kurz expiroval", too_old: "kurz starší než limit", family: "rodina",
  evidence_changed: "zmena dôkazov", native_leg: "natívna noha neplatí", below_min_or_rematch: "marža pod minimom / iné párovanie",
  profile_change: "zmena profilu", shadow_paused: "tieň pozastavený", error: "chyba výpočtu", other: "iné" };
const fmtN = (v, d = 2) => (v === null || v === undefined || !Number.isFinite(+v)) ? "–" : (+v).toFixed(d);
const fmtPct = (v) => (v === null || v === undefined) ? "–" : `${(100 * v).toFixed(1)} %`;

function abEditor(lane, prof, schema, presets, enabled) {
  const fields = Object.entries(schema).map(([k, s]) => {
    const locked = lane === "A" && s.layer === "verified";
    const v = prof.params[k];
    const tip = `${s.label}${s.layer === "verified" ? " – overená vrstva: mení publikáciu scannera" : " – len Inspector"}${locked ? ". V produkcii sa mení iba povýšením overeného B." : ""}`;
    const input = s.min === null
      ? `<input type="checkbox" data-param="${k}" ${v ? "checked" : ""} ${locked ? "disabled" : ""}>`
      : `<input type="number" data-param="${k}" min="${s.min}" max="${s.max}" step="1" value="${esc(v)}" ${locked ? "disabled" : ""} style="width:80px">`;
    return `<label class="abf${s.layer === "verified" ? " ver" : ""}" title="${esc(tip)}">${input}<span>${esc(s.label)}</span><span class="mono dim">${esc(k)}</span></label>`;
  }).join("");
  return `<div data-editor="${lane}">
    <div class="ctl" style="margin:6px 0"><label class="field">Názov<input data-name value="${esc(prof.name)}" maxlength="80"></label>
      <label class="field">Predvoľba<select class="sel" data-preset="${lane}"><option value="">(vlastné)</option>${Object.entries(presets).map(([k, p]) => `<option value="${k}" ${prof.preset === k ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select></label></div>
    <div class="abfields">${fields}</div>
    <div class="ctl" style="margin-top:6px"><button class="btn primary" data-ab="save" data-lane="${lane}" ${lane === "B" && !enabled ? 'title="Profil B sa uloží aj pri vypnutom porovnaní; počíta sa až po zapnutí."' : ""}>Uložiť ${lane}</button>
      ${S.ab.dirty[lane] ? `<button class="btn" data-ab="reset" data-lane="${lane}">Zahodiť úpravy</button><span class="tag warn">neuložené úpravy</span>` : ""}</div></div>`;
}

function abStatsTable(cmp, lanes) {
  const L = ["A", "B"].filter((k) => lanes && lanes[k]);
  const row = (label, f, title = "") => `<tr><th title="${esc(title)}">${label}</th>${L.map((k) => `<td class="num mono">${f(lanes[k], k)}</td>`).join("")}</tr>`;
  const DIAG = { rejected: "zamietnuté skupiny", vetoed: "· rozsudok iný zápas", blocked: "· iná/blokovaná hlavička", conflict: "· konflikt kotvy/inštancie", ambiguous: "nejednoznačné", truncated: "skrátený predvýber" };
  const name = (k, names) => names[k] || (k.includes(":") && DIAG[k.split(":")[1]] ? `${k.split(":")[0].toUpperCase()} ${DIAG[k.split(":")[1]]}` : k.startsWith("blocked:") ? `overená brána: ${k.slice(8)}` : k);
  const top = (obj, names) => Object.entries(obj || {}).slice(0, 6).map(([k, v]) => `<div>${esc(name(k, names))} <b>${v}</b></div>`).join("") || "–";
  const lab = (x, scope, cls) => { const v = x.labels[scope][cls]; return `${v.tp}/${v.fp}${v.precision !== null ? ` · ${fmtPct(v.precision)}` : ""}`; };
  return `<table class="tbl abstats"><tr><th></th>${L.map((k) => `<th class="num">${k === "A" ? "A · produkcia" : "B · tieň"}</th>`).join("")}</tr>
    ${row("Spracované vstupy", (x) => `${x.inputs}${x.coverage !== null && x.coverage !== undefined ? ` (${fmtPct(x.coverage)})` : ""}`, "B len zo vstupov, ktoré pustila stráž; podiel z vstupov A")}
    ${row("Posledná revízia vstupu", (x) => x.last_seq ?? "–")}
    ${row("Oneskorenie (posledné / max)", (x) => `${fmtN(x.lag.last, 1)} / ${fmtN(x.lag.max, 1)} s`, "od snímky vstupu po hotový výsledok dráhy")}
    ${row("Trvanie výpočtu p50 / p95", (x) => `${fmtN(x.seconds.p50)} / ${fmtN(x.seconds.p95)} s`)}
    ${row("CPU (posledné / podiel jadra)", (x) => `${fmtN(x.cpu.last)} s / ${fmtPct(x.cpu.share)}`, "thread_time výpočtu dráhy; podiel = CPU dráhy / čas behu")}
    ${row("Zmena RSS počas výpočtu (p95)", (x) => `${fmtN(x.rss_delta_mb.p95, 1)} MB`, "približné: pamäť celého procesu pred a po výpočte dráhy")}
    ${row("Stav", (x, k) => x.error ? `<span class="down">chyba: ${esc(x.error)}</span>` : k === "B" && S.arb.guard && S.arb.guard.paused ? `<span class="warn">pozastavený</span>` : '<span class="up">v poriadku</span>')}
    ${row("Kandidátske páry (posúdené)", (x) => x.last.candidates ?? "–", "hrany grafu kandidátov na poslednom vstupe")}
    ${row("Overené / neoverené páry", (x) => `${x.last.verified_pairs ?? "–"} / ${x.last.unverified_pairs ?? "–"}`, "posledný vstup; neoverené = diagnostické nad prahom profilu")}
    ${row("Aktívni kandidáti arbitráže", (x) => `${x.last.active ?? "–"} <span class="dim">(nájdené ${x.last.found ?? "–"})</span>`)}
    ${row("Rozlíšené príležitosti spolu", (x) => `${x.distinct.all}${x.distinct.truncated ? "+" : ""}`)}
    ${row("· overené / diagnostické", (x) => `${x.distinct.verified} / ${x.distinct.diagnostic}`)}
    ${row("Životnosť p50 / p90 / max", (x) => `${fmtN(x.lifetimes.p50, 0)} / ${fmtN(x.lifetimes.p90, 0)} / ${fmtN(x.lifetimes.max, 0)} s`, "ukončené výskyty; prerušené pauzou/zmenou profilu sa nepočítajú")}
    ${row("· ukončené / prerušené", (x) => `${x.lifetimes.closed} / ${x.lifetimes.censored}`)}
    ${row("Štítky overené TP/FP · presnosť", (x) => lab(x, "all", "verified"), "súčet cez spoločné vstupy (mikropriemer); štítok = rovnaké Betradar ID; FortunaSK–Tipos môže byť aj kotvou overenej cesty")}
    ${row("Štítky neoverené TP/FP · presnosť", (x) => lab(x, "all", "diagnostic"), "súčet cez spoločné vstupy (mikropriemer)")}
    ${row("Úplnosť (všetky / nezávislé)", (x) => `${fmtPct(x.labels.all.all.recall)} / ${fmtPct(x.labels.independent.all.recall)}`, "mikropriemer cez spoločné vstupy; nezávislé = páry s NikeSK alebo Synottip (ich ID nie sú kotvy)")}
    ${row("Rozlíšené chybné páry", (x) => `${x.labels.false_distinct ?? 0}`, "rôzne páry so štítkami rôznych zápasov – detail v API (labels.false_pairs)")}
    ${row("Zamietnutia (súhrn)", (x) => `<div class="abtop">${top(x.rejections, AB_REJECT)}</div>`)}
    ${row("Zánik príležitostí", (x) => `<div class="abtop">${top(x.invalidations, AB_INVALID)}</div>`)}
  </table>`;
}

function abItems(cmp) {
  const it = cmp.items || { opps: [], matches: [] };
  const label = (c) => esc((cmp.cause_labels || {})[c] || c);
  const st = (x) => !x ? "–" : x.class ? `${esc(x.class === "verified" ? "overený" : "neoverený")} ${x.score ?? ""}` : x.stage ? esc(AB_REJECT[x.stage] || x.stage) : esc(x.why || "–");
  const rowsO = it.opps.map((x) => `<tr><td><span class="tag warn">len ${x.only}</span></td><td class="mono" style="max-width:420px;overflow-wrap:anywhere">${esc(x.sig)}</td>
    <td>${st(x.A)}</td><td>${st(x.B)}</td><td>${x.causes.map((c) => `<span class="tag">${label(c)}</span>`).join("")}</td>
    <td><button class="btn" data-ab="explain" data-kind="opp" data-sig="${esc(x.sig)}">Vysvetliť</button></td></tr>`).join("");
  const rowsM = it.matches.map((x) => `<tr><td><span class="tag warn">len ${x.only}</span></td><td class="mono">${esc(x.pair[0])}<br>${esc(x.pair[1])}</td>
    <td>${st(x.A)}</td><td>${st(x.B)}</td><td>${x.causes.map((c) => `<span class="tag">${label(c)}</span>`).join("")}</td>
    <td><button class="btn" data-ab="explain" data-kind="match" data-a="${esc(x.pair[0])}" data-b="${esc(x.pair[1])}">Vysvetliť</button></td></tr>`).join("");
  const head = `<tr><th></th><th>Príležitosť / pár</th><th>A</th><th>B</th><th>Príčina (pravidlo)</th><th></th></tr>`;
  return `<details class="conf-d" ${S.ab.openItems ? "open" : ""} data-items><summary>Konkrétne rozdiely posledného spoločného vstupu (${it.opps.length} príležitostí, ${it.matches.length} párov)</summary>
    ${it.opps.length ? `<h4>Príležitosti</h4><table class="tbl">${head}${rowsO}</table>` : '<div class="note">Žiadny rozdiel v príležitostiach.</div>'}
    ${it.matches.length ? `<h4>Páry zápasov</h4><table class="tbl">${head}${rowsM}</table>` : '<div class="note">Žiadny rozdiel v pároch.</div>'}</details>`;
}

function renderAB(force) {
  const a = S.arb, head = $("#abhead"), stats = $("#abstats");
  if (!a || !head || !a.profiles) return;
  const ps = a.profiles.state, cmpOn = ps.compare.enabled;
  const focused = document.activeElement && head.contains(document.activeElement);
  if (force || (!focused && !S.ab.dirty.A && !S.ab.dirty.B)) {
    const sc = a.profiles.scanner;
    const scChip = sc === null ? '<span class="chip warn" title="MATCH_PROFILES_FILE nie je nastavený">scanner: profil nezdieľaný</span>'
      : sc.ok ? `<span class="chip ok"><i class="dot ok"></i>scanner používa produkciu v${esc(sc.ack.production_version)} (revízia ${esc(sc.ack.revision)})</span>`
      : `<span class="chip bad" title="${esc(sc.reason)}">scanner: ${esc(sc.reason)}</span>`;
    head.innerHTML = `<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-start">
      <div style="flex:1;min-width:280px"><h3>Porovnanie profilov párovania A/B</h3>
        <p class="note" style="margin:0">A = produkčný profil (ten istý číta scanner). B = tieňový experiment: počíta sa len v Inspectore z rovnakého vstupu a v rovnakom okamihu kontroly, nikdy nepublikuje ani nemení register identít. Vyšší počet príležitostí neznamená presnejšie párovanie – rozhodujú štítky a vysvetlené rozdiely.</p>
        <div class="fams">${scChip}<span class="chip">súbor ${esc(a.profiles.path || "len v pamäti")} · revízia ${ps.revision}</span>
          <span class="chip ${cmpOn ? "ok" : ""}">${cmpOn ? (a.profiles.shadow_running ? "porovnanie beží" : "porovnanie zapnuté – spustite hľadanie") : "porovnanie vypnuté"}</span></div>
        ${a.profiles.error ? `<div class="banner bad" style="margin-top:6px">${I.warn}<div>${esc(a.profiles.error)}</div></div>` : ""}
        ${S.ab.msg ? `<div class="banner bad" style="margin-top:6px">${esc(S.ab.msg)}</div>` : ""}</div>
      <div class="ctl">
        <button class="btn ${cmpOn ? "danger" : "primary"}" data-ab="toggle">${cmpOn ? "Vypnúť porovnanie" : "Zapnúť porovnanie"}</button>
        <label class="field" title="Strop CPU tieňa v podiele jedného jadra (okno 5 min)">Max. CPU tieňa %<input id="abshare" type="number" min="5" max="100" step="5" value="${Math.round(100 * ps.compare.max_cpu_share)}" style="width:70px"></label>
        <button class="btn" data-ab="share">Uložiť strop</button>
        <button class="btn" data-ab="promote" title="Overí spôsobilosť B (spoločné vstupy, chyby, pokrytie, štítky, scanner) a po potvrdení ho povýši">Povýšiť B na produkciu</button>
        <button class="btn" data-ab="rollback" ${ps.history.length ? "" : "disabled"}>Spätný krok produkcie</button>
      </div></div>
      <div class="abgrid" style="margin-top:8px">
        <div class="abcol"><h3>A · produkcia <span class="dim">${esc(ps.production.name)} v${ps.production.version} · ${esc(ps.production.digest)}</span></h3>${abEditor("A", ps.production, a.profiles.params, a.profiles.presets, cmpOn)}</div>
        <div class="abcol"><h3>B · tieň <span class="dim">${esc(ps.shadow.name)} v${ps.shadow.version} · ${esc(ps.shadow.digest)}</span></h3>${abEditor("B", ps.shadow, a.profiles.params, a.profiles.presets, cmpOn)}</div></div>`;
  }
  const view = a.comparison, g = a.guard || {};
  let html = "";
  if (view && view.lanes) {
    const cmp = view.comparison;
    const lb = view.lanes.B;
    if (lb && lb.coverage !== null && lb.coverage < 1) html += `<div class="banner warn" style="margin-top:8px">${I.warn}<div>B spracoval ${lb.inputs} z ${view.lanes.A.inputs} vstupov (${fmtPct(lb.coverage)}). Porovnanie rozdielov a štítkov je len na ${cmp ? cmp.common_inputs : 0} spoločných vstupoch; súčty dráh nižšie nie sú navzájom porovnateľné.</div></div>`;
    if (g.paused && cmpOn) html += `<div class="banner warn" style="margin-top:6px">${I.warn}<div>Tieň je pozastavený: ${esc(g.paused)}</div></div>`;
    html += `<div class="note" style="margin-top:8px">Beh <span class="mono">${esc(view.id)}</span> od ${esc(fmtT(view.started))}${view.ended ? ` do ${esc(fmtT(view.ended))}` : ""} · revízia konfigurácie ${esc(view.config_revision)}</div>`;
    html += abStatsTable(cmp, view.lanes);
    if (cmp) {
      const sp = (x) => `oba <b>${x.both}</b> · len A <b>${x.only_a}</b> · len B <b>${x.only_b}</b>${x.truncated ? " (skrátené)" : ""}`;
      const causes = (k) => Object.entries((cmp.causes || {})[k] || {}).map(([c, n]) => `<span class="tag">${esc((cmp.cause_labels || {})[c] || c)} ${n}</span>`).join("") || '<span class="dim">–</span>';
      const pi = cmp.per_input || {};
      const avg = (x) => x ? `oba <b>${x.both}</b> · len A <b>${x.only_a}</b> · len B <b>${x.only_b}</b>` : "–";
      html += `<div class="note" style="margin-top:6px">Spoločné vstupy <b>${cmp.common_inputs}</b> (posledný ${esc(cmp.last_common_seq ?? "–")})
        <div>Priemer na spoločný vstup – príležitosti: ${avg(pi.opps)} · páry zápasov: ${avg(pi.matches)}</div>
        <div title="Zjednotenie za celý beh: pár/príležitosť, ktorú dráha našla aspoň raz. Pri nestabilnom profile je vyššie ako priemer na vstup.">Rozlíšené za beh – príležitosti: ${sp(cmp.opportunities)} · páry zápasov: ${sp(cmp.matches)}</div>
        <div>Príčiny rozdielov príležitostí: ${causes("opps")}</div><div>Príčiny rozdielov párov (vzorka): ${causes("matches")}</div>
        ${Object.keys(cmp.skipped || {}).length ? `<div>Vynechané vstupy tieňa: ${Object.entries(cmp.skipped).map(([k, n]) => `${esc({ pause: "pauza", budget: "rozpočet CPU", error: "chyba" }[k] || k)} ${n}`).join(" · ")}</div>` : ""}</div>`;
      if ((cmp.gaps || []).length) html += `<details class="conf-d"><summary>Medzery tieňa (${cmp.gaps.length}${cmp.gaps_dropped ? ` + ${cmp.gaps_dropped} staršie` : ""})</summary><table class="tbl"><tr><th>Vstupy</th><th>Od</th><th>Do</th><th>Dôvod</th></tr>
        ${cmp.gaps.slice(-20).reverse().map((x) => `<tr><td class="mono">${x.from_seq}–${x.to_seq} (${x.inputs})</td><td>${esc(fmtT(x.from_at))}</td><td>${esc(fmtT(x.to_at))}</td><td>${esc(x.reason)}</td></tr>`).join("")}</table></details>`;
      html += abItems(cmp);
    }
  } else {
    html += `<div class="note" style="margin-top:8px">Štatistiky behu sa zobrazia po spustení hľadania.</div>`;
  }
  if (S.ab.explain) {
    const x = S.ab.explain;
    html += `<div class="card" style="margin-top:8px"><h4>Vysvetlenie rozdielu${x.seq ? ` (vstup ${x.seq})` : ""}</h4>${x.error ? `<div class="banner bad">${esc(x.error)}</div>` : `
      <div>Príčiny: ${(x.causes || []).map((c) => `<span class="tag">${esc(((view && view.comparison) ? view.comparison.cause_labels : {})[c] || c)}</span>`).join("")}</div>
      ${x.params ? `<div class="dim">Rozdielne parametre: ${Object.entries(x.params).map(([k, v]) => `${esc(k)}: A=${esc(v[0])}, B=${esc(v[1])}`).join(" · ")}</div>` : ""}
      <pre class="mono" style="white-space:pre-wrap;max-height:320px;overflow:auto">${esc(JSON.stringify(x, null, 1))}</pre>`}</div>`;
  }
  const hs = a.history;
  html += `<div class="ctl" style="margin-top:10px">
    <span class="muted">História príležitostí${hs ? `: A ${hs.rows.A || 0}, B ${hs.rows.B || 0} záznamov · ${fmtN((hs.bytes_on_disk || 0) / 1048576, 1)} MB · behov ${hs.runs}${hs.skipped ? ` · nezapísané ${hs.skipped}` : ""}` : " vypnutá"}</span>
    <span class="spacer"></span>
    <label class="field">Dráha<select class="sel" id="abhlane"><option value="A" ${S.ab.histLane === "A" ? "selected" : ""}>A</option><option value="B" ${S.ab.histLane === "B" ? "selected" : ""}>B</option></select></label>
    <button class="btn" data-ab="hist" ${hs ? "" : "disabled"}>Zobraziť históriu</button><button class="btn" data-ab="runs" ${hs ? "" : "disabled"}>Behy porovnania</button>
    <button class="btn danger" data-ab="clear" data-lane="A" ${hs ? "" : "disabled"}>Vymazať históriu A</button>
    <button class="btn danger" data-ab="clear" data-lane="B" ${hs ? "" : "disabled"}>Vymazať históriu B</button>
    <button class="btn danger" data-ab="clear" data-lane="AB" ${hs ? "" : "disabled"}>Vymazať obe</button></div>`;
  if (S.ab.hist) html += `<table class="tbl"><tr><th>Dráha</th><th>Od</th><th>Do</th><th>Stav</th><th class="num">Zisk %</th><th>Profil</th><th class="num">Vstup</th><th>Zápas / trh</th><th>Dôvod konca</th></tr>
    ${S.ab.hist.map((r) => `<tr><td>${esc(r.lane)}</td><td>${esc(fmtT(r.active_since))}</td><td>${r.invalid_at ? esc(fmtT(r.invalid_at)) : "aktívna"}</td><td>${esc(r.state)}${r.censored ? " (prerušená)" : ""}</td>
      <td class="num mono">${fmtN(r.profit)}</td><td>${esc((r.meta.profile || {}).name || "")} v${esc((r.meta.profile || {}).version ?? "")}<div class="dim mono">rev ${esc(r.meta.config_revision ?? "")}</div></td>
      <td class="num mono">${esc(r.meta.input.seq ?? "")}<div class="dim">${esc(r.meta.input.digest ?? "")}</div></td>
      <td>${esc(r.event.home)} – ${esc(r.event.away)}<div class="dim">${esc(r.label)}</div></td><td>${esc(r.reason || "")}</td></tr>`).join("") || '<tr><td colspan="9" class="dim">prázdna</td></tr>'}</table>`;
  if (S.ab.runs) html += `<table class="tbl"><tr><th>Beh</th><th>Od – do</th><th>Profily</th><th class="num">Vstupy A / B</th><th class="num">Spoločné</th><th>Príležitosti oba / len A / len B</th><th>Presnosť overené A / B</th></tr>
    ${S.ab.runs.map((r) => { const c = r.comparison; const la = r.lanes.A || {}, lb = r.lanes.B; return `<tr><td class="mono">${esc(r.id)}</td><td>${esc(fmtT(r.started))} – ${r.ended ? esc(fmtT(r.ended)) : "beží"}</td>
      <td>A ${esc(r.profiles.A.name)} v${r.profiles.A.version}${r.profiles.B ? `<br>B ${esc(r.profiles.B.name)} v${r.profiles.B.version}` : ""}</td>
      <td class="num mono">${la.inputs ?? "–"} / ${lb ? lb.inputs : "–"}</td><td class="num mono">${c ? c.common_inputs : "–"}</td>
      <td class="mono">${c ? `${c.opportunities.both} / ${c.opportunities.only_a} / ${c.opportunities.only_b}` : "–"}</td>
      <td class="mono">${la.labels ? fmtPct(la.labels.all.verified.precision) : "–"} / ${lb && lb.labels ? fmtPct(lb.labels.all.verified.precision) : "–"}</td></tr>`; }).join("")}</table>`;
  const open = stats.querySelector("details[data-items]");
  if (open) S.ab.openItems = open.open;
  stats.innerHTML = html;
}

// 100 = aktuálne overený resolver; po identity_valid_until sa 100 nesmie zobrazovať ani filtrovať
// do ďalšieho dotazu – rovnaká brána ako pri akčnosti (proofLive).
function arbScore(o, a, n) {
  const raw = o.match_confidence && Number.isFinite(o.match_confidence.score) ? o.match_confidence.score : null;
  if (raw !== 100) return raw;
  const proofLive = a.running && o.state === "active" && o.identity_verified && o.identity_valid_until > n;
  return proofLive ? 100 : null;
}

// Rovnaký filter a zoradenie pre obe dráhy A/B (spravodlivé porovnanie).
function arbFiltered(opps, a, n) {
  const min = parseFloat(S.af.min);
  const cmin = Number(S.af.conf);
  const list = opps.filter((o) => (S.af.state === "all" || o.state === S.af.state)
    && (S.af.mode === "all" || (S.af.mode === "live") === o.live) && (isNaN(min) || o.profit >= min)
    && (arbScore(o, a, n) !== null ? arbScore(o, a, n) >= cmin : cmin === 0));
  const freshness = (o) => Math.min(...o.legs.map((l) => l.updated || 0));
  if (S.af.sort === "profit") list.sort((x, y) => (x.state !== "active") - (y.state !== "active") || y.profit - x.profit);
  else if (S.af.sort === "conf") list.sort((x, y) => (x.state !== "active") - (y.state !== "active")
    || (arbScore(y, a, n) ?? -1) - (arbScore(x, a, n) ?? -1) || y.profit - x.profit);
  else if (S.af.sort === "fresh") list.sort((x, y) => freshness(y) - freshness(x));
  else list.sort((x, y) => y.first_seen - x.first_seen);
  return list;
}

function renderArbList() {
  const a = S.arb, el = $("#arblist");
  if (!a || !el) return;
  const n = now();
  const opened = new Set($$("#arblist details.conf-d[open]").map(d => d.closest(".opp").dataset.oppKey));
  const empty = (opps) => `<div class="card note">${a.runs ? (opps.length ? "Filter neponecháva žiadnu príležitosť." : "Žiadna platná arbitráž medzi použiteľnými zdrojmi.") : "Po spustení sa tu zobrazia nájdené príležitosti."}</div>`;
  const listA = arbFiltered(a.opportunities, a, n);
  const laneB = a.lanes && a.lanes.B;
  if (!laneB) {
    $("#afcount").textContent = `${listA.length} z ${a.opportunities.length}`;
    el.innerHTML = listA.length ? listA.map((o) => oppCard(o, a, n, opened, "")).join("") : empty(a.opportunities);
    return;
  }
  const oppsB = laneB.opportunities || [];
  const listB = arbFiltered(oppsB, a, n);
  // zhoda podľa presných natívnych nôh (sig), nie podľa kľúča skupiny – po rovnakých filtroch
  const sigA = new Set(listA.filter((o) => o.state === "active").map((o) => o.sig));
  const sigB = new Set(listB.filter((o) => o.state === "active").map((o) => o.sig));
  const mark = (o, other, side) => o.state !== "active" ? "" : other.has(o.sig)
    ? '<span class="tag ok" title="Rovnaké natívne nohy našla aj druhá dráha (po rovnakých filtroch).">oba profily</span>'
    : `<span class="tag warn" title="Druhá dráha túto kombináciu po rovnakých filtroch nemá – vysvetlenie v tabuľke rozdielov.">len ${side}</span>`;
  const both = [...sigA].filter((s) => sigB.has(s)).length;
  $("#afcount").textContent = `A ${listA.length} z ${a.opportunities.length} · B ${listB.length} z ${oppsB.length} · aktívne oba ${both}, len A ${sigA.size - both}, len B ${sigB.size - both}`;
  const col = (title, list, all, other, side) => `<div class="abcol"><h3>${title}</h3>${list.length
    ? list.map((o) => oppCard(o, a, n, opened, mark(o, other, side))).join("") : empty(all)}</div>`;
  el.innerHTML = `<div class="abgrid">${col(`A · produkcia <span class="dim">${esc(a.lanes.A.profile.name)} v${a.lanes.A.profile.version}</span>`, listA, a.opportunities, sigB, "A")}
    ${col(`B · tieň <span class="dim">${esc(laneB.profile.name)} v${laneB.profile.version}</span>`, listB, oppsB, sigA, "B")}</div>`;
}

function oppCard(o, a, n, opened, laneTag) {
    const ev = o.event;
    const stale = !a.running && o.state === "active";
    const verified = a.running && o.state === "active" && o.identity_verified && o.identity_valid_until > n;
    const prov = !!o.identity_provisional;
    const actionable = verified && o.actionable && !prov;
    const mcf = o.match_confidence;
    const rawScore = mcf && Number.isFinite(mcf.score) ? mcf.score : null;
    const demoted = rawScore === 100 && !verified;      // vypršaná overenosť: 100 sa nezobrazuje do ďalšieho dotazu
    const score = demoted ? null : rawScore;
    const confCls = score === null ? "unknown" : score >= 100 ? "ok" : score >= 80 ? "warn" : "bad";
    const confTitle = score === null
      ? (demoted ? "Skóre 100 % bolo stiahnuté: platnosť overenia zápasu vypršala (obnoví sa až ďalším potvrdením)."
        : "Server neposlal skóre istoty – riadok nie je aktuálne overený (napr. pôvodne overený pár stratil platnosť).")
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
    const rv = o.revalidation || { status: "detected" };
    const rvStatus = rv.status || "detected";
    const rvTag = rvStatus === "confirmed"
      ? `<span class="tag ok" title="Čerstvo overené kurzy (${esc(rv.reason || "confirmed")})">potvrdená${rv.confirmed_profit != null ? ` (${Number(rv.confirmed_profit).toFixed(2)} %)` : ""}</span>`
      : rvStatus === "refreshing"
        ? `<span class="tag warn" title="Prebieha prioritné overenie kurzov u stávkoviek">overuje sa…</span>`
        : rvStatus === "invalidated"
          ? `<span class="tag bad" title="Revalidácia neprešla: ${esc(rv.reason || "invalidated")}">zneplatnená${rv.reason ? ` (${esc(rv.reason)})` : ""}</span>`
          : `<span class="tag stale" title="Príležitosť zistená, čaká na potvrdenie kurzov">detekovaná</span>`;
    const settStatus = o.settlement_status || (o.settlement === "verified" ? "compatible" : o.settlement === "incompatible" ? "incompatible" : "unknown");
    const settBanner = settStatus === "unknown"
      ? `<div class="banner warn" style="margin:0 14px 8px">${I.warn}<div><b>Potentially incompatible settlement rules</b>${o.settlement_warning_reason ? ` — ${esc(o.settlement_warning_reason)}` : ""}</div></div>`
      : settStatus === "incompatible"
        ? `<div class="banner bad" style="margin:0 14px 8px">${I.warn}<div><b>Confirmed incompatible settlement rules</b> (neakčná)${o.settlement_warning_reason ? ` — ${esc(o.settlement_warning_reason)}` : ""}</div></div>`
        : "";
    return `<div class="opp ${o.state}" data-opp-key="${esc(o.key)}" ${verified ? `data-proof-until="${Number(o.identity_valid_until)}"` : ""}>
      <div class="opp-h"><span class="pct">${o.profit.toFixed(2)} %</span>${laneTag}
        <div style="flex:1;min-width:220px"><div class="t">${o.live ? '<span class="live-b">LIVE</span> ' : ""}${esc(ev.home)} – ${esc(ev.away)}</div>
          <div class="s">${esc(sportName(ev.sport))} · ${esc(ev.league)} · ${o.live ? esc(ev.score || "") : esc(fmtFull(ev.start))} · trh <b>${esc(o.label)}</b> <span class="mono dim">${esc(o.market)}</span></div></div>
        ${rvTag}
        <span class="tag ${verified ? "ok" : "stale"}" title="Overenie identity je nezávislé od vyhodnotenia a čerstvosti kurzov.">${verified ? "zhoda zápasu overená" : "zhoda zápasu neoverená"}</span>
        ${o.state !== "active" ? `<span class="tag bad">zanikla ${agoEl(o.invalid_at, "pred ")}</span>` : stale ? '<span class="tag stale">hľadanie zastavené</span>' : ""}
        ${prov ? `<span class="tag warn" title="Diagnostický riadok – pár nie je potvrdený overeným resolverom.">diagnostické</span>` : ""}
        ${o.high_roi_review ? `<span class="tag warn" title="ROI ≥ 20 %: automaticky zaradené do Review Queue s vynútenou revalidáciou.">ROI ≥ 20 % · review</span>` : ""}
        ${o.anomalies && o.anomalies.has_anomaly ? `<span class="tag warn" title="Cenová anomália vyžaduje čerstvé overenie: ${esc((o.anomalies.reason_codes || []).join(", "))}">${o.pending_recheck ? "čaká na re-check" : "cenová anomália"}</span>` : ""}
        <span class="note">nájdená ${agoEl(o.first_seen)} · max ${o.best_profit.toFixed(2)} %</span>
        <span class="conf ${confCls}" title="${esc(confTitle)}">istota <b>${score === null ? "–" : esc(score)}</b> %</span></div>
      ${settBanner}
      ${o.state !== "active" ? `<div class="banner bad" style="margin:0 14px 8px">${I.warn}<div>${esc(o.reason || "")}</div></div>` : ""}
      <table class="tbl"><tr><th>Výsledok</th><th>Stávkovka</th><th>Trh › výber (pôvodný názov)</th><th class="num">Kurz</th><th class="num">Vklad</th><th>Vek kurzu</th><th>Platnosť</th><th>Akcia</th></tr>
      ${o.legs.map((l) => {
        const eventLink = l.event_link ? httpUrl(l.event_link) : null;
        const dl = l.deep_link || null;
        const dlUrl = (actionable && rawDlUrl) ? httpUrl(rawDlUrl) : null;
        const dlLabel = dl && dl.betslip_url ? "Tiket" : dl && dl.market_url ? "Trh" : "Zápas";
        const dlLim = (dl && Array.isArray(dl.limitations) && dl.limitations.length) ? dl.limitations.join(", ") : "deep_link_unavailable";
        const legAction = !actionable
          ? "–"
          : dlUrl
            ? `<a class="btn" href="${esc(dlUrl)}" target="_blank" rel="noopener noreferrer" title="Overený deep-link (${esc(dlLabel)}): len navigácia, bez automatickej stávky.">${I.ext} ${dlLabel}</a>`
            : (l.link && httpUrl(l.link)
              ? `<a class="btn" href="${esc(l.link)}" target="_blank" rel="noopener noreferrer">${I.ext}</a>`
              : `<span class="dim" title="${esc(dlLim)}">nedostupné</span>`);
        return `<tr><td class="mono">${esc(l.outcome)}</td><td><b>${esc(l.bookmaker)}</b>${l.family !== l.bookmaker ? `<div class="dim">${esc(l.family)}</div>` : ""}</td>
        <td>${l.fixture ? `<a href="#/b/${enc(l.bookmaker)}/${enc(l.source)}/${enc(l.fixture)}">${esc(l.market_name || "?")} › ${esc(l.selection_name || "?")}</a>` : "?"}
          <div class="dim mono">${esc(l.trace || "")}${l.fixture ? ` · zápas ${esc(l.fixture)}` : ""}${eventLink ? ` · <a class="diag-link" href="${esc(eventLink)}" target="_blank" rel="noopener noreferrer nofollow" title="Diagnostický odkaz na natívnu udalosť stávkovky – nie je to stávkový tiket ani vklad.">${I.ext} natívna udalosť</a>` : ""}</div></td>
        <td class="num mono"><b>${price(l.price)}</b></td><td class="num mono">${actionable ? esc(l.stake) : "–"}</td>
        <td class="mono">${agoEl(l.updated, "")}</td><td class="mono">${l.expires ? `<span data-left="${l.expires}"></span>` : "–"}</td>
        <td>${legAction}</td></tr>`;
      }).join("")}</table>
      ${mcf ? `<details class="conf-d"${opened.has(o.key) ? " open" : ""}><summary>istota párovania <b class="mono">${score === null ? "–" : esc(score)} %</b> · ${pairs.length} ${pairs.length === 1 ? "dvojica dôkazov" : "dvojíc dôkazov"}${prov ? " · diagnostické" : ""}</summary>
        <p class="note" style="margin:4px 0 6px">100 % = aktuálne overená identita zápasu. Nižšie skóre je iba diagnostické hodnotenie dôkazov, nie nameraná pravdepodobnosť, čerstvosť kurzu ani povolenie stávky. Rozhoduje najslabšia dvojica vybraných nôh; hodnotenie Domáci/Hostia je v poradí zápasu A.</p>
        ${pairs.length && !demoted ? `<table class="tbl"><tr><th>Natívny zápas A</th><th>Natívny zápas B</th><th class="num">Skóre</th><th>Orientácia</th><th class="num" title="Sila zhody domáceho účastníka (0–100)">Domáci</th><th class="num" title="Sila zhody hosťujúceho účastníka (0–100)">Hostia</th><th class="num" title="Rozdiel časov výkopu">Výkop</th><th>Dôkazy</th><th>Chýba</th></tr>${pairs.map(pairRow).join("")}</table>` : '<span class="dim">Žiadna aktuálna dvojica dôkazov.</span>'}</details>` : ""}
      <div class="opp-f"><span class="tag ok">rovnaký kľúč scannera: ${esc(o.equivalence.engine_key)}</span>
        <span>obdobie/rozsah: <span class="mono">${esc(o.equivalence.period_scope.join(", ") || "–")}</span></span>
        <span>${o.equivalence.verified ? "všetky nohy majú význam z pravidiel semantics.py" : '<span class="down">niektorá noha bez dohľadaného významu</span>'}</span>
        <span class="tag ${settStatus === "compatible" ? "ok" : settStatus === "incompatible" ? "bad" : "warn"}">${settStatus === "compatible" ? "vyhodnotenie overené" : settStatus === "incompatible" ? "vyhodnotenie nekompatibilné" : "vyhodnotenie neoverené"}</span>
        <span>${actionable ? `vklad ${esc(o.stake)} · ` : ""}zmien marže ${o.changes}</span>
        <span class="spacer"></span>
        <button class="btn" data-reval-opp="${esc(o.key)}" title="Okamžite vyžiadať čerstvé potvrdenie kurzov dotknutých trhov">Overiť kurzy</button>
        <button class="btn" data-incorrect-match="${esc(o.key)}" title="Nahlásiť chybnú zhodu zápasu do Review Queue a zabrániť opätovnému spárovaniu">Incorrect match</button></div></div>`;
}

// ------------------------------------------------------------------ hodiny a obnovy

function setConn(cls, text) {
  const el = $("#conn");
  el.className = `conn ${cls}`;
  el.querySelector("span").textContent = text;
}

// Aj pri uspatom časovači rozhoduje o kliku aktuálny deadline, nie posledné vykreslenie.
document.addEventListener("click", async e => {
  const row = e.target.closest?.("#arblist a.btn[target='_blank']")?.closest("[data-proof-until]");
  if (row && !(+row.dataset.proofUntil > now())) { e.preventDefault(); renderArbList(); return; }
  const revalBtn = e.target.closest?.("[data-reval-opp]");
  if (revalBtn) {
    const key = revalBtn.getAttribute("data-reval-opp");
    revalBtn.disabled = true;
    revalBtn.textContent = "Overuje sa…";
    try {
      const res = await post("/api/arb/revalidate", { key, force: true });
      if (res.data && res.data.state) { S.arb = res.data.state; renderArbBody(); }
    } finally {
      revalBtn.disabled = false;
    }
    return;
  }
  const badBtn = e.target.closest?.("[data-incorrect-match]");
  if (badBtn) {
    const key = badBtn.getAttribute("data-incorrect-match");
    const reason = window.prompt("Voliteľný dôvod pre Incorrect match (prípad sa uloží do Review Queue a zablokuje opätovné spárovanie):", "") || "";
    badBtn.disabled = true;
    try {
      const res = await post("/api/arb/incorrect-match", { key, reason });
      if (res.data && res.data.state) { S.arb = res.data.state; renderArbBody(); }
    } finally {
      badBtn.disabled = false;
    }
  }
}, true);
function tick() {
  const n = now();
  if ($$("[data-proof-until]").some(el => +el.dataset.proofUntil <= n)) renderArbList();
  for (const el of $$("[data-ago]")) el.textContent = ago(n - +el.dataset.ago);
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
loadBooks();
