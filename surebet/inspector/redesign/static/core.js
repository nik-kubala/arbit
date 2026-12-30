// Spoločné jadro: stávkovky (značky), športy, formáty, DOM pomocník, API klient, modál, toast.
import { icon } from "./icons.js";

// ---------------------------------------------------------------------------------------------- stávkovky
// Farby sú odhad podľa verejných popisov značiek (Fortuna žltá, Niké oranžová, Tipos červená/modrá, SYNOTtip červená/žltá,
// Tipsport modrá/oranžová, Stake tmavá/zelená). Logá NIE SÚ v repozitári a nevymýšľame ich: ak existuje
// static/logos/<kľúč>.svg|png (server to hlási v /api/app/meta), zobrazí sa; inak textová značka vo farbe stávkovky.
export const BOOKS = {
  fortuna: { key: "fortuna", name: "Fortuna", bg: "#FFD400", ink: "#14120a", accent: "#FFD400", word: "FORTUNA", weight: 800, track: ".06em" },
  nike: { key: "nike", name: "Niké", bg: "#FF7A00", ink: "#ffffff", accent: "#FF8F26", word: "niké", weight: 800, italic: true },
  tipos: { key: "tipos", name: "Tipos", bg: "#D3202B", ink: "#ffffff", accent: "#F0525B", word: "TIPOS", weight: 800, track: ".05em" },
  synottip: { key: "synottip", name: "SYNOTtip", bg: "#C8101E", ink: "#FFD21A", accent: "#FF4B57", word: "SYNOTtip", weight: 800 },
  stake: { key: "stake", name: "Stake", bg: "#0F212E", ink: "#00E701", accent: "#1FD65F", word: "STAKE", weight: 800, track: ".08em", ring: "#00E70155" },
  tipsport: { key: "tipsport", name: "Tipsport", bg: "#1C5FB0", ink: "#ffffff", accent: "#4E9BEA", word: "Tipsport", weight: 700, italic: true },
  monacobet: { key: "monacobet", name: "MonacoBet", bg: "#1E1420", ink: "#F5C451", accent: "#F5C451", word: "MONACO", weight: 800, track: ".03em", ring: "#F5C45155" },
};
export const BOOK_ORDER = ["fortuna", "nike", "tipos", "synottip", "stake", "tipsport", "monacobet"];
const ALIASES = {
  fortunask: "fortuna", fortuna: "fortuna", nikesk: "nike", nike: "nike", tipos: "tipos", etipos: "tipos",
  synottip: "synottip", stake: "stake", tipsportsk: "tipsport", tipsportcz: "tipsport", tipsport: "tipsport",
  monacobet: "monacobet", monacobetsk: "monacobet", "monacobet.sk": "monacobet",
};
export function bookKey(name) {
  const k = String(name ?? "").toLowerCase().replace(/[^a-z]/g, "");
  return ALIASES[k] || null;
}
export const bookInfo = (nameOrKey) => BOOKS[bookKey(nameOrKey)] || {
  key: null, name: String(nameOrKey ?? "?"), bg: "#3a3d46", ink: "#e8e9ed", accent: "#9aa0ad", word: String(nameOrKey ?? "?"), weight: 700,
};

let LOGOS = new Set();
export const setLogos = (keys) => { LOGOS = new Set(keys || []); };
const REFERENCE_LOGOS = new Set(["fortuna", "nike", "tipos", "synottip", "tipsport"]);
export const referenceBookBadge = (name, options) => bookBadge(name, { ...options, reference: true });

/** Značka stávkovky: skutočné logo, ak je k dispozícii, inak textová značka vo farbe stávkovky. */
export function bookBadge(nameOrKey, { size = "md", tag = "span", reference = false } = {}) {
  const b = bookInfo(nameOrKey);
  const el = h(tag, { class: `bk-badge bk-${size}`, title: b.name, "data-book": b.key || "" });
  el.style.setProperty("--bk-bg", b.bg);
  el.style.setProperty("--bk-ink", b.ink);
  if (b.ring) el.style.setProperty("--bk-ring", b.ring);
  if (reference ? REFERENCE_LOGOS.has(b.key) : LOGOS.has(b.key)) {
    el.classList.add("has-logo");
    const src = reference ? `./static/ref/logos/${b.key}.png` : `./static/logos/${b.key}.svg`;
    el.append(h("img", { src, alt: b.name, draggable: "false" }));
  } else {
    const w = h("span", { class: "bk-word" }, b.word);
    w.style.fontWeight = b.weight || 700;
    if (b.italic) w.style.fontStyle = "italic";
    if (b.track) w.style.letterSpacing = b.track;
    el.append(w);
  }
  return el;
}

// ---------------------------------------------------------------------------------------------- športy
export const SPORTS = {
  football: { label: "Futbal", icon: "football" }, soccer: { label: "Futbal", icon: "football" },
  hockey: { label: "Hokej", icon: "hockey" }, "ice-hockey": { label: "Hokej", icon: "hockey" },
  icehockey: { label: "Hokej", icon: "hockey" }, ice_hockey: { label: "Hokej", icon: "hockey" },
  tennis: { label: "Tenis", icon: "tennis" }, "table-tennis": { label: "Stolný tenis", icon: "tennis" },
  tabletennis: { label: "Stolný tenis", icon: "tennis" },
  basketball: { label: "Basketbal", icon: "basketball" }, volleyball: { label: "Volejbal", icon: "volleyball" },
  handball: { label: "Hádzaná", icon: "handball" },
};
export const sportInfo = (k) => SPORTS[String(k ?? "").toLowerCase()] ||
  { label: k ? String(k)[0].toUpperCase() + String(k).slice(1) : "Iný", icon: "other" };

// ---------------------------------------------------------------------------------------------- formáty
const nf = (min, max) => new Intl.NumberFormat("sk-SK", { minimumFractionDigits: min, maximumFractionDigits: max });
const NF2 = nf(2, 2);
const NF0 = nf(0, 0);
export const isNum = (v) => typeof v === "number" && Number.isFinite(v);
// Formátovač „HH:MM“ pre jeden synchronný prekres zoznamu: vytvorí sa raz namiesto raz na riadok.
// Žiadna trvalá cache – nový prekres = nový formátovač, takže zmena časovej zóny sa prejaví hneď.
const TIME_OPTS = { hour: "2-digit", minute: "2-digit" };
export const timeFmt = () => {
  const f = new Intl.DateTimeFormat("sk-SK", TIME_OPTS);
  // Mimo rozsah Date (`|ms| > 8.64e15`) `format()` hádže RangeError; `fmt.time` vtedy vracia „Invalid Date“.
  return (ts) => {
    if (!isNum(ts)) return "–";
    const d = new Date(ts * 1000);
    return Number.isFinite(d.getTime()) ? f.format(d) : "Invalid Date";
  };
};
export const fmt = {
  eur: (v, { sign = false } = {}) => !isNum(v) ? "–" : `${sign && v > 0 ? "+" : ""}${NF2.format(Math.abs(v) < 0.005 ? 0 : v).replace("−", "-")} €`,
  num: (v) => !isNum(v) ? "–" : NF0.format(v),
  dec: (v, d = 2) => !isNum(v) ? "–" : nf(d, d).format(v),
  odds: (v) => (isNum(v) ? v.toFixed(2) : "–"),   // bodka ako v predlohe
  roi: (v, d = 2) => !isNum(v) ? "–" : `${v.toFixed(d)}%`,          // pri zozname s bodkou ako v predlohe
  pct: (v, d = 2) => !isNum(v) ? "–" : `${nf(d, d).format(v)} %`,
  age(sec) {
    if (!isNum(sec) || sec < 0) return "–";
    // Najprv zaokrúhli na celé sekundy, až potom bucketuje — rovnaké pravidlo ako kanonický
    // `SurebetFreshness.formatAge`, takže sekundový bucket nikdy nevypíše „60 s“ (59,6 s → „1 min“).
    const s = Math.round(sec);
    if (s < 60) return `${s} s`;
    if (s < 3600) return `${Math.floor(s / 60)} min`;
    if (s < 86400) { const m = Math.floor((s % 3600) / 60); return `${Math.floor(s / 3600)} h${m ? ` ${m} min` : ""}`; }
    return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
  },
  ago: (sec) => (isNum(sec) ? `pred ${fmt.age(sec)}` : "–"),
  time: (ts) => (isNum(ts) ? new Date(ts * 1000).toLocaleTimeString("sk-SK", TIME_OPTS) : "–"),
  dateTime: (ts) => {
    if (!isNum(ts)) return "–";
    const d = new Date(ts * 1000);
    return `${["ne", "po", "ut", "st", "št", "pi", "so"][d.getDay()]} ${d.getDate()}. ${d.getMonth() + 1}. ${fmt.time(ts)}`;
  },
  // „DNES 18:00“ / „ZAJTRA“ / „13. 12.“
  dayLabel(ts, now = Date.now() / 1000) {
    const d = new Date(ts * 1000), n = new Date(now * 1000);
    const day0 = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const diff = Math.round((day0(d) - day0(n)) / 86400000);
    if (diff === 0) return "DNES";
    if (diff === 1) return "ZAJTRA";
    return `${d.getDate()}. ${d.getMonth() + 1}.`;
  },
};


// ---------------------------------------------------------------------------------------------- DOM
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  if (attrs && (typeof attrs !== "object" || attrs instanceof Node || Array.isArray(attrs))) { kids.unshift(attrs); attrs = null; }
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  append(el, kids);
  return el;
}
export function append(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k == null || k === false) continue;
    el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}
export const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };
export const render = (el, ...kids) => append(clear(el), kids);
export const svgEl = (tag, attrs = {}) => {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  return e;
};
export const ico = icon;
export const btn = (label, { icon: ic, cls = "", onClick, title, disabled, type = "button" } = {}) =>
  h("button", { class: `btn ${cls}`.trim(), type, title, disabled: !!disabled, onclick: onClick }, ic ? icon(ic, { size: 16 }) : null, label ? h("span", label) : null);
export const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

// ---------------------------------------------------------------------------------------------- API
export class ApiError extends Error {
  constructor(status, body, path) { super(`${path}: ${status}`); this.status = status; this.body = body; this.path = path; }
}
async function call(method, path, body) {
  const r = await fetch(path, {
    method, cache: "no-store",
    headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch { /* prázdna alebo nie JSON */ }
  if (!r.ok) throw new ApiError(r.status, data, path);
  return data;
}
export const api = {
  get: (p) => call("GET", p),
  post: (p, b = {}) => call("POST", p, b),
  put: (p, b = {}) => call("PUT", p, b),
  del: (p) => call("DELETE", p),
};

// ---------------------------------------------------------------------------------------------- stav a udalosti
export function createStore(initial) {
  let s = initial; const subs = new Set();
  return {
    get: () => s,
    set(patch) { s = { ...s, ...(typeof patch === "function" ? patch(s) : patch) }; subs.forEach((f) => f(s)); },
    subscribe(f) { subs.add(f); return () => subs.delete(f); },
  };
}

// ---------------------------------------------------------------------------------------------- toast a modál
export function toast(msg, kind = "info", ms = 3800) {
  let box = document.getElementById("toasts");
  if (!box) { box = h("div", { id: "toasts", "aria-live": "polite" }); document.body.append(box); }
  const t = h("div", { class: `toast ${kind}` }, msg);
  box.append(t);
  setTimeout(() => t.remove(), ms);
}

/** Modálne okno. Vráti {close, body}. `actions` = pole prvkov (tlačidiel) v pätičke. */
export function openModal({ title, body, actions = [], wide = false, onClose }) {
  const back = h("div", { class: "modal-back" });
  const close = () => { back.remove(); document.removeEventListener("keydown", onKey); onClose && onClose(); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  const box = h("div", { class: `modal ${wide ? "wide" : ""}`, role: "dialog", "aria-modal": "true", "aria-label": title },
    h("header", h("h3", title), h("button", { class: "icon-btn", type: "button", "aria-label": "Zavrieť", onclick: close }, icon("x", { size: 18 }))),
    h("div", { class: "modal-body" }, body),
    actions.length ? h("footer", actions) : null);
  back.append(box);
  back.addEventListener("mousedown", (e) => { if (e.target === back) close(); });
  document.addEventListener("keydown", onKey);
  document.body.append(back);
  return { close, body: box.querySelector(".modal-body"), box };
}

export const emptyState = (title, text, ic = "search") =>
  h("div", { class: "empty" }, h("div", { class: "empty-ic" }, icon(ic, { size: 28 })), h("h3", title), text ? h("p", text) : null);
export const skeleton = (n = 3, cls = "") => h("div", { class: `skeleton-list ${cls}` }, Array.from({ length: n }, () => h("div", { class: "skeleton" })));

// ---------------------------------------------------------------------------------------------- smerovanie
// #/arbitraz, #/bettracker, #/admin/<stránka>
export const ROUTES = ["arbitraz", "bettracker", "admin"];
export const ADMIN_PAGES = ["prehlad", "prevadzka", "stavkovky", "kvalita", "diagnostika", "katalog", "kanal", "review", "proxy", "zber", "porovnanie"];
export function parseRoute(hash = location.hash) {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const area = ROUTES.includes(parts[0]) ? parts[0] : "arbitraz";
  const page = area === "admin" ? (ADMIN_PAGES.includes(parts[1]) ? parts[1] : "prehlad")
    : area === "arbitraz" && parts[1] === "archiv" ? "archiv" : null;
  return { area, page };
}
export const go = (path) => { location.hash = `#/${path}`; };

// Zdieľaný súhrn zostatkov pre všetky stránky (plní ho aplikácia pri štarte a po zmenách)
export const shared = createStore({ meta: null, balances: null, bets: null, offline: false });
