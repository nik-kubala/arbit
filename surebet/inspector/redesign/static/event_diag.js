// Read-only diagnostika jedného zápasu pre redesign admin (classic parita §2166-2449).
// Dáta: GET /api/event?bk&src&fid, GET /api/resolution?bk&fid, GET /api/diag?bk,
// GET /api/feed?bk&fid&src&before (staršie zmeny), GET /api/raw?bk&src&fid (len operátor).
// Resolution sa načítava nezávisle od event: zobrazí sa aj pre vyradený/404 zápas.
// Žiadne POST, žiadna navigácia u stávkovky z payload `link`; jediný odklad je
// validovaný operátorský odkaz (validEventUrl + presná zhoda bk/src/fid).
// /api/raw (plný asdict vrátane extra) sa nikdy nenačítava automaticky ani v preview:
// len explicitný klik operátora (operator===true, same-origin http(s), presné trio)
// a výstup ide ako text – žiadne odkazy. @includeNative je samostatná filtrovaná
// projekcia z /api/event payloadu (sanitizeExtra), nie /api/raw.
// Všetok text zo zdroja ide cez h() ako textový uzol – žiadne innerHTML.
import { h, api, fmt, isNum, btn, ico, bookKey } from "./core.js";
import { validEventUrl } from "./current_model.js";

const enc = encodeURIComponent;
export const eventPath = (bk, src, fid) =>
  `/api/event?bk=${enc(bk)}&src=${enc(src)}&fid=${enc(fid)}`;
export const resolutionPath = (bk, fid) =>
  `/api/resolution?bk=${enc(bk)}&fid=${enc(fid)}`;
export const diagPath = (bk) => `/api/diag?bk=${enc(bk)}`;
export const rawPath = (bk, src, fid) =>
  `/api/raw?bk=${enc(bk)}&src=${enc(src)}&fid=${enc(fid)}`;
export const EV_HIST = 200;
export const feedPath = (bk, src, fid, before, limit = EV_HIST) =>
  `/api/feed?bk=${enc(bk)}&fid=${enc(fid)}&src=${enc(src)}&before=${enc(before)}&limit=${enc(limit)}`;


/** Server capability z meta tagu (produkčné UI): content presne "enabled". Injektovateľné cez metaOperator v testoch/preview. */
export function metaOperatorEnabled(doc) {
  const d = doc ?? (typeof document !== "undefined" ? document : null);
  if (!d || typeof d.querySelector !== "function") return false;
  return d.querySelector('meta[name="surebet-operator"]')?.content === "enabled";
}

/**
 * /api/raw len operátor: operator===true + server meta enabled (ak sa kontroluje)
 * + same-origin http(s) + neprázdne presné trio. metaOperator=null = skontroluj meta
 * v reálnom dokumente; explicitné true/false má prednosť (testy, injektovaný kontext).
 */
export function rawAllowed({ operator, metaOperator, inspectorOrigin, bookmaker, source, fixtureId } = {}, locationLike) {
  const loc = locationLike ?? (typeof location !== "undefined" ? location : null);
  if (operator !== true || !loc || !["http:", "https:"].includes(loc.protocol)) return false;
  if (inspectorOrigin !== loc.origin) return false;
  if ((metaOperator ?? metaOperatorEnabled()) !== true) return false;
  return [bookmaker, source, fixtureId].every((v) => typeof v === "string" && v.trim());
}

/** hub.raw vracia asdict(fx): bookmaker/source/id nesie, keď sú prítomné – vtedy musia presne sedieť. */
export function validateRawIdentity(data, bookmaker, source, fixtureId) {
  if (!data || typeof data !== "object") return { ok: false };
  const has = (k) => data[k] !== undefined && data[k] !== null && data[k] !== "";
  if (has("bookmaker") && String(data.bookmaker) !== bookmaker) return { ok: false, field: "bookmaker" };
  if (has("source") && String(data.source) !== source) return { ok: false, field: "source" };
  if (has("id") && String(data.id) !== fixtureId) return { ok: false, field: "id" };
  return { ok: true };
}

export async function loadRawEvent({ bookmaker, source, fixtureId, operator = false, metaOperator, inspectorOrigin, locationLike, documentLike, get = (p) => api.get(p) } = {}) {
  const meta = documentLike !== undefined ? metaOperatorEnabled(documentLike) : metaOperator;
  if (!rawAllowed({ operator, metaOperator: meta, inspectorOrigin, bookmaker, source, fixtureId }, locationLike))
    throw new Error("Surový kontrakt je dostupný len operátorovi same-origin.");
  const data = await get(rawPath(bookmaker, source, fixtureId));
  const v = validateRawIdentity(data, bookmaker, source, fixtureId);
  if (!v.ok) throw new Error(`Surový kontrakt nesedí identita (${v.field || "id"}).`);
  return data;
}

export async function loadOlderHistory({ bookmaker, source, fixtureId, before, get = (p) => api.get(p) } = {}) {
  const d = await get(feedPath(bookmaker, source, fixtureId, before));
  return Array.isArray(d?.entries) ? d.entries : [];
}

/** Zlúčenie stránok histórie podľa q bez duplikátov (novšie + staršie). */
export function mergeOlderHistory(current, older) {
  const seen = new Set(), out = [];
  for (const e of [...(current || []), ...(older || [])]) {
    const key = e && isNum(e.q) ? `q:${e.q}` : JSON.stringify(e);
    if (!seen.has(key)) { seen.add(key); out.push(e); }
  }
  return out;
}

/** 404 z legacy servera = zápas inšpektor nepozná (nie chyba panela). */
export const isUnknownEvent = (e) => !!e && e.status === 404;

// ------------------------------------------------------------------ natívna projekcia
const FORBIDDEN_KEY = /(cookie|token|session|auth|password|passwd|secret|bearer|jsession|set-cookie|header)/i;
const URL_VALUE = /^(https?:)?\/\//i;
const MAX_KEYS = 40, MAX_DEPTH = 3, MAX_STR = 300;

function sanitizeValue(v, depth, dropped) {
  if (depth > MAX_DEPTH) return "…";
  if (v == null || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v))) return v;
  if (typeof v === "string") {
    if (URL_VALUE.test(v.trim())) { dropped.push("<url>"); return "<odstránené: url>"; }
    return v.length > MAX_STR ? v.slice(0, MAX_STR) + "…" : v;
  }
  if (Array.isArray(v)) return v.slice(0, 40).map((x) => sanitizeValue(x, depth + 1, dropped));
  if (typeof v === "object") {
    const out = {};
    let n = 0;
    for (const [k, val] of Object.entries(v)) {
      if (n >= MAX_KEYS) { dropped.push(k); continue; }
      if (FORBIDDEN_KEY.test(k) || k.toLowerCase() === "url" || k.toLowerCase().endsWith("_url")) {
        dropped.push(k); continue;
      }
      out[k] = sanitizeValue(val, depth + 1, dropped); n++;
    }
    return out;
  }
  return String(v);
}

/** Bezpečná kópia natívneho `extra` – bez URL, cookie/token/session/auth polí. */
export function sanitizeExtra(extra) {
  const dropped = [];
  const safe = extra && typeof extra === "object" && !Array.isArray(extra)
    ? sanitizeValue(extra, 0, dropped) : {};
  return { safe, dropped };
}

/** Projekcia z /api/event payloadu (link ignorujeme úplne). */
export function nativeProjection(ev) {
  if (!ev || typeof ev !== "object") return null;
  const fx = sanitizeExtra(ev.extra ?? {});
  const proj = (o) => sanitizeExtra(o ?? {});
  return {
    fixture: fx.safe, fixtureDropped: fx.dropped,
    markets: (ev.markets || []).map((m) => {
      const mx = proj(m.extra);
      return {
        id: m.id, name: m.name, type_id: m.type_id, status: m.status,
        extra: mx.safe, dropped: mx.dropped,
        selections: (m.selections || []).map((s) => {
          const sx = proj(s.extra);
          return { id: s.id, name: s.name, role: s.role, status: s.status, extra: sx.safe, dropped: sx.dropped };
        }),
      };
    }),
  };
}

// ------------------------------------------------------------------ zhrnutia (čisté funkcie)
const agoText = (ts, now) => (isNum(ts) && isNum(now) ? fmt.ago(Math.max(0, now - ts)) : "–");
const timeText = (ts) => (isNum(ts) ? fmt.dateTime(ts) : "–");
const dash = (v) => (v == null || v === "" ? "–" : String(v));

// Classic parity mapy (app.js:201-216,433-435,2279) – rovnaké texty, žiadne dáta navyše.
export const STATUS_TEXT = { open: "aktívny", suspended: "pozastavený", closed: "uzavretý" };
export const FAMILIES = { winner: "Víťaz / 1X2", double_chance: "Dvojitá šanca", draw_no_bet: "Stávka bez remízy",
  totals: "Počty (viac/menej)", handicap: "Handicap", btts: "Oba tímy skórujú" };
export const WHY_TEXT = {
  unclassified: "Bez overeného významu (Semantics) – trh sa len zbiera, do arbitráže nejde",
  engine_unsupported: "Význam je opísaný, ale scanner takýto trh neporovnáva",
  duplicate_key: "Viac trhov zápasu má ten istý kľúč scannera – vyradené pre nejednoznačnosť",
  market_suspended: "Trh pozastavil zdroj", market_closed: "Trh uzavrel zdroj",
  stale: "Kurz je starší ako max_age (odvodené z času potvrdenia, nie hlásenie zdroja)",
  clock_ahead: "Čas potvrdenia je v budúcnosti – hodiny zberača nesedia",
  no_offered_selection: "Žiadny výber nemá ponúkaný kurz s rolou",
};
export const FIXTURE_WHY_TEXT = { started: "zápas už začal (PREMATCH kurzy sa po začiatku nepoužijú)", sport_unmapped: "šport nie je namapovaný na šport scannera",
  no_participants: "chýbajú účastníci", no_start: "chýba čas začiatku", fixture_suspended: "zápas pozastavený zdrojom",
  fixture_closed: "zápas uzavretý zdrojom" };
export const RES_WHY_TEXT = { no_available_stream: "žiadny prúd nie je dostupný", identity_conflict: "prúdy sa nezhodujú v identite zápasu",
  live_elsewhere: "zápas je LIVE v inom (nedostupnom) prúde – PREMATCH kurzy sa nepoužijú", semantics_conflict: "rovnaké ID trhu, iný význam",
  selection_conflict: "rovnaké ID výberu, iná rola", withdrawn_in_newer: "iný prúd trh stiahol neskôr, než bola táto kópia potvrdená" };
export const MK_FILTERS = [["all", "Všetky"], ["arb", "Do arbitráže"], ["out", "Vyradené"], ["lock", "Pozastavené"], ["new", "Nové"], ["gone", "Odstránené"]];

export const normalizeQuery = (s) =>
  String(s ?? "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim().replace(/\s+/g, " ");

/** Classic match rozšírené o ID výberu (na žiadosť): názov trhu + type_id + ID trhu + key + názvy aj ID výberov. */
export function marketMatches(m, q) {
  const nq = normalizeQuery(q);
  if (!nq || !m) return true;
  const selText = (m.selections || []).map((s) => `${s.name ?? ""} ${s.id ?? ""}`).join(" ");
  const hay = normalizeQuery(`${m.name ?? ""} ${m.type_id || ""} ${m.id ?? ""} ${m.key || ""} ${selText}`);
  return hay.includes(nq);
}
const mkIsNew = (m, now, newSec) => isNum(m?.new_at) && isNum(now) && isNum(newSec) && now - m.new_at < newSec;

export function marketCounts(markets, gone, now, newSec) {
  const counts = { all: (markets || []).length, arb: 0, out: 0, lock: 0, new: 0, gone: (gone || []).length };
  for (const m of markets || []) {
    if (m.key) counts.arb++; else counts.out++;
    if (m.status !== "open") counts.lock++;
    if (mkIsNew(m, now, newSec)) counts.new++;
  }
  return counts;
}

/** Vráti viditeľné trhy podľa q+f; `all` navyše pripája gone, ostatné filtre len aktívne (classic 2299-2318). */
export function filterMarkets(markets, gone, { q = "", f = "all", now, newSec } = {}) {
  const active = (markets || []).filter((m) => {
    if (!marketMatches(m, q)) return false;
    if (f === "arb") return !!m.key;
    if (f === "out") return !m.key;
    if (f === "lock") return m.status !== "open";
    if (f === "new") return mkIsNew(m, now, newSec);
    if (f === "gone") return false;
    return true;
  });
  const goneHit = (f === "all" || f === "gone") ? (gone || []).filter((m) => marketMatches(m, q)) : [];
  return [...active, ...goneHit.map((m) => ({ ...m, __gone: true }))];
}

export function semanticsText(s) {
  if (!s) return "—";
  const bits = [`${FAMILIES[s.family] || s.family} (${s.way}-cestný)`, s.period, s.scope];
  if (s.unit) bits.push(s.unit);
  if (s.line != null) bits.push(`čiara ${s.line}`);
  if (s.side) bits.push(`tím ${s.side}`);
  return bits.filter(Boolean).join(" · ");
}

export function eventSummary(ev) {
  if (!ev) return null;
  const now = ev.now;
  const banners = [];
  if (ev.removed_at) banners.push({ kind: "bad", text: `Zdroj zápas odstránil ${agoText(ev.removed_at, now)}${ev.removed_why ? ` (${ev.removed_why})` : ""}. Zobrazený je posledný známy stav – kurzy nie sú aktívne.` });
  const ss = ev.source_state;
  if (ss && !ss.usable) banners.push({ kind: "bad", text: `Zdroj ${dash(ev.source)} je nepoužiteľný (${dash(ss.state)}${(ss.reasons || []).length ? ": " + ss.reasons.join("; ") : ""}). Kurzy nie sú potvrdené a do arbitráže nejdú.` });
  if (!ss && !ev.removed_at) banners.push({ kind: "warn", text: "Store inšpektora zdroj momentálne nepozná (resynchronizácia alebo reštart zberača)." });
  if (ev.fixture_rejection && !ev.removed_at) banners.push({ kind: "warn", text: `Zápas nejde do arbitráže: ${ev.fixture_rejection}.` });
  const markets = (ev.markets || []).map((m) => ({
    id: m.id, name: m.name, status: m.status, type_id: m.type_id,
    key: m.key, why: m.why, detail: m.detail, note: m.note,
    stale: isNum(m.expires) && isNum(now) && now > m.expires,
    locked: m.status !== "open",
    confirmed_at: m.confirmed_at ?? null, observed_at: m.observed_at ?? null,
    source_ts: m.source_ts ?? null, expires: m.expires ?? null, max_age: m.max_age ?? null,
    transport: m.transport ?? null, new_at: m.new_at ?? null,
    semantics: m.semantics ?? null, status_change: m.status_change ?? null,
    selections: (m.selections || []).map((s) => ({
      id: s.id, name: s.name, role: s.role, price: s.price, status: s.status, offered: s.offered,
      move: Array.isArray(s.move) ? s.move : null, new_at: s.new_at ?? null,
    })),
    removedSelections: (m.removed_selections || []).map((s) => ({
      id: s.id, name: s.name, price: s.price, removed_at: s.removed_at ?? null,
    })),
  }));
  const gone = (ev.gone || []).map((m) => ({
    id: m.id, name: m.name, type_id: m.type_id, status: m.status, removed_at: m.removed_at ?? null,
    selections: (m.selections || []).map((s) => ({ id: s.id, name: s.name, price: s.price, status: s.status })),
  }));
  return {
    now, banners,
    kv: [
      ["Stávkovka", dash(ev.bookmaker)], ["Zdroj", dash(ev.source)], ["ID zápasu", dash(ev.id)],
      ["Šport", `${dash(ev.sport)}${ev.sport_raw && ev.sport_raw !== ev.sport ? ` (${ev.sport_raw})` : ""}`],
      ["Súťaž", `${dash(ev.competition)}${ev.competition_id ? ` · ${ev.competition_id}` : ""}`],
      ["Začiatok", timeText(ev.start)], ["Stav", `${ev.live ? "LIVE" : "PREMATCH"} · ${dash(ev.status)}`],
      ["Skóre / hodiny", `${dash(ev.score)}${ev.clock ? ` · ${ev.clock}` : ""}`],
      ["Potvrdené zberačom", `${agoText(ev.confirmed_at, now)} · max ${dash(ev.max_age)} s`],
      ["Platí do", timeText(isNum(ev.confirmed_at) && isNum(ev.max_age) ? ev.confirmed_at + ev.max_age : null)],
      ["Čas zdroja", ev.source_ts ? timeText(ev.source_ts) : "zdroj neuvádza"],
      ["Prijaté inšpektorom", agoText(ev.received_at, now)],
      ["Trhy", `${markets.length}${ev.declared_markets != null ? ` / ${ev.declared_markets} hlásených` : ""}${ev.complete ? "" : " · len prehľad"}`],
      ...(ev.also_in?.length ? [["Aj v zdroji", ev.also_in.join(", ")]] : []),
    ],
    markets, gone, goneCount: gone.length, newSec: ev.new_sec ?? null,
    history: historyRows(ev.history || []),
  };
}

/** Feed položky hub.event.history: {q,t,k,e,b,s,f,mn,sn,o,n,x,ot,st,l}. Všetko text. */
export function historyRows(entries) {
  return (entries || []).map((e) => ({
    q: e.q, t: e.t, k: e.k, event: e.e || e.f, live: !!e.l,
    market: e.mn, selection: e.sn, from: e.o ?? null, to: e.n ?? null, note: e.x || "",
  }));
}

export function resolutionSummary(res) {
  if (!res) return null;
  return {
    now: res.now,
    kv: [
      ["Hlavička (stream)", dash(res.header)],
      ["Dôvod", dash(res.reason)], ["Detail", dash(res.detail)],
      ["Vyradenie zápasu", dash(res.fixture_rejection)],
    ],
    carriers: (res.carriers || []).map((c) => ({
      stream: c.stream, available: c.available, priority: c.priority,
      live: c.live, confirmed: agoText(c.confirmed_at, res.now), complete: c.complete,
      markets: c.markets, name: c.name, sport: c.sport, start: timeText(c.start), why: (c.why || []).join("; "),
    })),
    markets: (res.markets || []).map((m) => ({
      id: m.id, name: m.name, status: m.status, key: m.key, why: m.why, detail: m.detail,
      stream: m.stream, copies: (m.copies || []).join(", "), confirmed: agoText(m.confirmed_at, res.now),
      selections: (m.selections || []).map((s) => ({ id: s.id, name: s.name, role: s.role, price: s.price, status: s.status, offered: s.offered })),
    })),
    excluded: (res.excluded_markets || []).map((x) => ({
      id: x.id, reason: x.reason, stream: x.stream,
      copies: Array.isArray(x.copies) ? x.copies.map(String) : (x.stream ? [String(x.stream)] : []),
      detail: x.detail == null ? "" : String(x.detail),
    })),
  };
}

export function diagSummary(diag) {
  if (!diag) return null;
  const rep = (r) => r ? {
    fixtures: r.fixtures, events: r.events, markets: r.markets,
    exported: r.markets_exported, quotes: r.quotes,
    fixtureRejections: r.fixture_rejections || {}, marketRejections: r.market_rejections || {},
  } : null;
  return {
    now: diag.now,
    sources: (diag.sources || []).map((s) => {
      const c = s.collected || {}, mk = s.markets || {}, tr = s.transport || {};
      return {
        source: s.source, usable: s.usable, state: s.state, reasons: (s.reasons || []).join("; "),
        epoch: s.epoch, seq: s.seq,
        fixtures: c.fixtures, live: c.live, markets: c.markets, selections: c.selections, offered: c.offered,
        classified: s.classified_markets, unclassified: mk.unclassified, suspended: mk.suspended,
        closed: mk.closed, stale: mk.stale, removedRecent: mk.removed_recent,
        duplicates: s.duplicate_fixture_count, problems: (s.problems || []).join("; "),
        transport: tr,
      };
    }),
    reports: { prematch: rep(diag.reports?.prematch), live: rep(diag.reports?.live) },
    transportEvents: historyRows(diag.transport || []),
    resources: diag.resources || null,
  };
}

// ------------------------------------------------------------------ načítanie (GET only, injektovateľné pre testy)
async function settle(fn) {
  try { return { data: await fn(), error: null }; }
  catch (e) { return { data: null, error: e }; }
}

/**
 * Načíta event + resolution + diag paralelne; zlyhanie jednej časti neshodí ostatné.
 * 404 pri event/resolution => data null + unknown flag (sémantika legacy servera).
 */
export async function loadEventDiagnostic({ bookmaker, source, fixtureId, skipResolution = false, get = (p) => api.get(p) } = {}) {
  const [ev, res, dg] = await Promise.all([
    settle(() => get(eventPath(bookmaker, source, fixtureId))),
    skipResolution ? Promise.resolve({ data: null, error: null }) : settle(() => get(resolutionPath(bookmaker, fixtureId))),
    settle(() => get(diagPath(bookmaker))),
  ]);
  return {
    event: ev.data, eventUnknown: isUnknownEvent(ev.error), eventError: ev.error,
    resolution: res.data, resolutionUnknown: isUnknownEvent(res.error), resolutionError: res.error,
    diag: dg.data, diagError: dg.error,
  };
}

// ------------------------------------------------------------------ render (len textové uzly)
function kvTable(rows) {
  const dl = h("dl", { class: "kv" });
  for (const [k, v] of rows) dl.append(h("dt", k), h("dd", v));
  return dl;
}
function banner(kind, text) {
  return h("div", { class: `banner ${kind}`, role: "alert" }, ico("warn", { size: 16 }), h("span", text));
}
function jsonPre(data) {
  let text = "null";
  try { text = JSON.stringify(data ?? null, null, 2); } catch { text = "null"; }
  return h("div", { class: "ad-json-scroll" }, h("pre", { class: "ad-json" }, text));
}
function section(title, ...kids) {
  return h("section", { class: "card card-pad" }, h("h3", title), ...kids);
}
function priceText(v) { return isNum(v) ? fmt.odds(v) : "–"; }

function marketsTable(markets) {
  if (!markets.length) return h("p", { class: "muted" }, "Žiadne trhy.");
  const rows = markets.map((m) => h("tr", null,
    h("td", m.name || "–", h("div", { class: "muted" }, `${dash(m.id)}${m.type_id ? ` · ${m.type_id}` : ""} · ${dash(m.status)}${m.stale ? " · neaktuálny" : ""}`)),
    h("td", m.key ? `arbitráž: ${m.key}` : `mimo arbitráže${m.why ? `: ${m.why}` : ""}${m.detail ? ` – ${m.detail}` : ""}${m.note ? ` · ${m.note}` : ""}`),
    h("td", ...(m.selections || []).map((s) =>
      h("div", { "data-ev-selection": "", "data-selection-id": s.id ?? "" }, `${dash(s.name)}${s.role ? ` → ${s.role}` : ""} @ ${priceText(s.price)} (${dash(s.status)}) · ID ${dash(s.id)}`)))));
  return h("table", { class: "tbl" },
    h("tr", null, h("th", "Trh"), h("th", "Rozhodnutie"), h("th", "Výbery")), ...rows);
}

function marketCard(m, { now, newSec, gone = false } = {}) {
  const isNew = mkIsNew(m, now, newSec);
  const sep = () => h("span", { class: "muted", "aria-hidden": "true" }, " · ");
  const sel = (s) => h("div", { class: `card card-pad${s.status && s.status !== "open" ? " locked" : ""}`,
      "data-ev-selection": "", "data-selection-id": s.id ?? "", title: `ID výberu ${dash(s.id)}${s.role ? ` · rola ${s.role}` : ""}` },
    h("span", { class: "sn" }, dash(s.name)), sep(),
    s.role ? h("span", { class: "role" }, String(s.role)) : null, s.role ? sep() : null,
    h("span", { class: "pr" }, priceText(s.price)), sep(),
    h("span", { class: "muted" }, `ID ${dash(s.id)} · ${dash(STATUS_TEXT[s.status] || s.status)}`),
    Array.isArray(s.move) && s.move.length >= 3 ? h("span", null, sep(), h("span", { class: "muted" },
      `zmena ${priceText(s.move[0])} → ${priceText(s.move[1])} · ${agoText(s.move[2], now)}`)) : null);
  const why = m.key ? `arbitráž: ${m.key}`
    : `mimo arbitráže: ${dash(m.why)}${WHY_TEXT[m.why] ? ` – ${WHY_TEXT[m.why]}` : ""}${m.detail ? ` – ${m.detail}` : ""}`;
  return h("div", { class: `card card-pad${m.stale ? " stale" : ""}${gone ? " removed" : ""}`, "data-ev-market-card": "",
      "data-market-id": m.id ?? "", "data-market-type": m.type_id ?? "" },
    h("div", { class: "ax-foot" },
      h("span", { class: "name" }, dash(m.name)), sep(),
      h("span", { class: "pill" }, gone ? "odstránený" : dash(m.status)), sep(),
      m.stale ? h("span", { class: "pill bad" }, "neaktuálny (odvodené)") : null, m.stale ? sep() : null,
      isNew ? h("span", { class: "pill ok" }, "NOVÝ") : null, isNew ? sep() : null,
      h("span", { class: "muted" }, `ID ${dash(m.id)}${m.type_id ? ` · typ ${m.type_id}` : ""}`), sep(),
      h("span", { class: "ages muted" }, `zmena ${m.observed_at ? agoText(m.observed_at, now) : "–"}`), sep(),
      h("span", { class: "ages muted" }, `potvrdené ${m.confirmed_at ? agoText(m.confirmed_at, now) : "–"}`)),
    h("div", { class: "muted" }, why, m.note ? ` · poznámka adaptéra: ${m.note}` : ""),
    h("div", { class: "ax-foot" }, ...(m.selections || []).map(sel),
      ...((m.removedSelections || []).map((s) => h("div", { class: "card card-pad removed", "data-ev-selection": "", "data-selection-id": s.id ?? "" },
        h("span", { class: "sn" }, dash(s.name)), sep(), h("span", { class: "pr" }, priceText(s.price)), sep(),
        h("span", { class: "muted" }, `odstránený ${s.removed_at ? agoText(s.removed_at, now) : "–"}`), sep(),
        h("span", { class: "muted" }, `ID ${dash(s.id)}`))))));
}

function normTable(markets) {
  if (!markets.length) return h("p", { class: "muted" }, "Žiadne trhy.");
  return h("table", { class: "tbl", "data-ev-norm": "" },
    h("tr", null, h("th", "Pôvodný trh"), h("th", "Normalizovaný význam"), h("th", "Výbery → roly"), h("th", "Arbitráž")),
    ...markets.map((m) => h("tr", null,
      h("td", dash(m.name), h("div", { class: "muted" }, `${dash(m.id)}${m.type_id ? ` · ${m.type_id}` : ""}`)),
      h("td", semanticsText(m.semantics), m.note ? h("div", { class: "muted" }, String(m.note)) : null),
      h("td", ...(m.selections || []).map((s) => h("div", { "data-ev-selection": "", "data-selection-id": s.id ?? "" },
        `${dash(s.name)} → ${dash(s.role || "bez roly")} · ID ${dash(s.id)}`))),
      h("td", m.key ? `arbitráž: ${m.key}` : `mimo arbitráže: ${dash(m.why)}${WHY_TEXT[m.why] ? ` – ${WHY_TEXT[m.why]}` : ""}${m.detail ? ` – ${m.detail}` : ""}`))));
}

function identityTable(markets, now) {
  if (!markets.length) return h("p", { class: "muted" }, "Žiadne trhy.");
  return h("table", { class: "tbl", "data-ev-identity": "" },
    h("tr", null, h("th", "Trh"), h("th", "Prenos"), h("th", "Pozorované"), h("th", "Čas zdroja"), h("th", "Potvrdené"), h("th", "max_age"), h("th", "Platí do")),
    ...markets.map((m) => h("tr", null,
      h("td", dash(m.name), h("div", { class: "muted" }, dash(m.id))),
      h("td", dash(m.transport)), h("td", timeText(m.observed_at)),
      h("td", isNum(m.source_ts) ? timeText(m.source_ts) : "–"), h("td", timeText(m.confirmed_at)),
      h("td", dash(m.max_age)), h("td", timeText(m.expires)))));
}

function historyList(rows) {
  if (!rows.length) return h("p", { class: "muted" }, "V histórii inšpektora sa na zápase nič nezmenilo.");
  return h("div", null, ...rows.map((e) => {
    const parts = [timeText(e.t), e.k, e.event,
      [e.market, e.selection].filter(Boolean).join(" › ")].filter(Boolean).join(" · ");
    const val = (e.from != null || e.to != null)
      ? `${e.from != null ? priceText(e.from) : ""} → ${priceText(e.to)}` : "";
    return h("div", { class: "muted" }, `#${dash(e.q)} ${parts}${val ? ` · ${val}` : ""}${e.note ? ` · ${e.note}` : ""}`);
  }));
}

function marketSection(ev) {
  const nowSec = isNum(ev.now) ? ev.now : null;
  const newSec = isNum(ev.newSec) ? ev.newSec : 300;
  const state = { q: "", f: "all" };
  const list = h("div", { "data-ev-markets": "" });
  const bar = h("div", { class: "ax-foot", "data-ev-market-filters": "" });
  const paintBar = () => {
    const c = marketCounts(ev.markets, ev.gone, nowSec, newSec);
    bar.replaceChildren(...MK_FILTERS.map(([v, label]) => {
      const b = btn(`${label} ${c[v] ?? 0}`, { cls: state.f === v ? "primary" : "ghost", onClick: () => { state.f = v; paintBar(); paint(); } });
      b.dataset.evMarketFilter = v;
      return b;
    }));
  };
  const paint = () => {
    const visible = filterMarkets(ev.markets, ev.gone, { q: state.q, f: state.f, now: nowSec, newSec });
    list.replaceChildren(...(visible.length
      ? visible.map((m) => marketCard(m, { now: nowSec, newSec, gone: !!m.__gone }))
      : [h("p", { class: "muted" }, ev.markets.length || ev.gone.length ? "Filter neponecháva žiadny trh." : "Zápas nemá žiadne trhy.")]));
  };
  const search = h("input", { class: "input", type: "search", "data-ev-market-search": "",
    "aria-label": "Hľadať trh, výber, typ, ID", placeholder: "Hľadať trh, výber, typ, ID…",
    oninput: (e) => { state.q = e.target.value; paint(); } });
  paintBar(); paint();
  return section(`Trhy (${ev.markets.length})${ev.goneCount ? ` · odstránených: ${ev.goneCount}` : ""}`,
    h("div", { class: "ax-foot" }, search, bar), list);
}

function historySection({ loaded, bookmaker, source, fixtureId, get }) {
  const base = Array.isArray(loaded.event?.history) ? loaded.event.history : [];
  let older = [], done = false, busy = false, error = null;
  const host = h("div", { "data-ev-history": "" });
  const paint = () => {
    const merged = mergeOlderHistory(base, older);
    const rows = historyRows(merged);
    const lastQ = merged.length ? merged[merged.length - 1].q : null;
    const kids = [historyList(rows)];
    if (error) kids.push(h("div", { class: "banner warn", role: "alert", "data-ev-history-error": "" },
      `Staršie zmeny sa nepodarilo načítať: ${error.message || "chyba siete"}`));
    if (done && !error) kids.push(h("p", { class: "muted" }, "Staršie zmeny zápasu server nemá."));
    else if (merged.length >= EV_HIST && isNum(lastQ)) kids.push(h("div", { "data-ev-older-history": "", class: "ax-foot" },
      btn(error ? "Skúsiť znova" : "Načítať staršie zmeny zápasu", { cls: error ? "btn" : "ghost", disabled: busy, onClick: async () => {
        busy = true; error = null; paint();
        try {
          const page = await loadOlderHistory({ bookmaker, source, fixtureId, before: lastQ, get });
          older = mergeOlderHistory(older, page);
          if (page.length < EV_HIST) done = true;
        } catch (e) { error = e; }
        busy = false; paint();
      } })));
    host.replaceChildren(...kids);
  };
  paint();
  return section("Zmeny zápasu", host);
}

/**
 * Hlavný vstup pre admin.js (hook si drží Main):
 *   renderEventDiagnostic({ bookmaker, source, fixtureId, includeNative?, onRetry?, get? })
 *   -> Promise<HTMLElement>  (mapuje na existujúce .card/.banner/.kv/.tbl/.ad-json triedy)
 * includeNative=false (default): natívny extra sa ani nenačíta ani nevykreslí.
 */
export async function renderEventDiagnostic({ bookmaker, source, fixtureId, includeNative = false, operator = false, skipResolution = false, metaOperator, inspectorOrigin, locationLike, documentLike, onRetry = null, get } = {}) {
  const root = h("div", { class: "ad-diag-list" });
  if (!bookmaker || !source || !fixtureId) {
    root.append(banner("warn", "Chýba stávkovka, zdroj alebo ID zápasu – diagnostiku nie je možné načítať."));
    return root;
  }
  root.append(h("p", { class: "muted" }, "Načítavam diagnostiku zápasu…"));
  const loaded = await loadEventDiagnostic({ bookmaker, source, fixtureId, skipResolution, get });
  const kids = [];

  if (loaded.eventUnknown) {
    kids.push(h("div", { class: "banner warn", role: "alert" },
      ico("warn", { size: 16 }),
      h("span", `Zápas ${fixtureId} (zdroj ${source}) inšpektor nepozná: zdroj ho odstránil pred viac než 30 min, zberač bol reštartovaný, alebo odkaz patrí inému behu.`)));
  } else if (loaded.eventError) {
    kids.push(banner("bad", `Detail zápasu sa nenačítal: ${loaded.eventError.message || "chyba siete"}`));
  }
  const ev = eventSummary(loaded.event);
  if (ev) {
    for (const b of ev.banners) kids.push(banner(b.kind, b.text));
    const rawEv = loaded.event;
    const url = operator === true && rawEv.bookmaker === bookmaker && rawEv.source === source && rawEv.id === fixtureId
      && !rawEv.removed_at && validEventUrl(rawEv.event_url, bookKey(bookmaker)) ? rawEv.event_url : null;
    kids.push(section("Zápas", kvTable(ev.kv),
      h("div", { "data-ev-validated-link": url ? "" : undefined },
        url ? h("a", { class: "btn", href: url, target: "_blank", rel: "noopener noreferrer" }, "Otvoriť zápas u stávkovky") : null)));
    kids.push(marketSection(ev));
    kids.push(section("Normalizácia a arbitráž", normTable(ev.markets)));
    kids.push(section("Identita a časy", identityTable(ev.markets, ev.now)));
    kids.push(historySection({ ev, loaded, bookmaker, source, fixtureId, get }));
    if (includeNative) {
      const proj = nativeProjection(loaded.event);
      kids.push(section("Natívna projekcia (opt-in, filtrovaná)", jsonPre(proj)));
    }
    const meta = documentLike !== undefined ? metaOperatorEnabled(documentLike) : metaOperator;
    const origin = inspectorOrigin ?? (typeof location !== "undefined" ? location.origin : undefined);
    if (rawAllowed({ operator, metaOperator: meta, inspectorOrigin: origin, bookmaker, source, fixtureId }, locationLike)) {
      const pre = h("pre", { class: "ad-json", "data-ev-raw-json": "" }, "Nenačítané – kliknite na tlačidlo.");
      kids.push(section("Kontrakt (surové)",
        h("p", { class: "muted" }, "Zápas presne tak, ako ho zberač poslal v kontrakte surebet-odds/1. Načítava sa len na explicitný klik operátora."),
        btn("Načítať surový kontrakt", { icon: "refresh", cls: "ghost", onClick: async () => {
          try {
            const data = await loadRawEvent({ bookmaker, source, fixtureId, operator, metaOperator: meta, inspectorOrigin: origin, locationLike, get });
            pre.textContent = JSON.stringify(data ?? null, null, 2);
          } catch (e) { pre.textContent = `Nepodarilo sa načítať: ${e.message || "chyba siete"}`; }
        } }),
        h("div", { class: "ad-json-scroll", "data-ev-raw-load": "" }, pre)));
    }
  }

  const res = resolutionSummary(loaded.resolution);
  if (res) {
    kids.push(section("Ako vznikol zjednotený zápas",
      kvTable(res.kv),
      h("p", { class: "muted" }, `Nosiče: ${res.carriers.length}`),
      res.carriers.length ? h("table", { class: "tbl" },
        h("tr", null, h("th", "Stream"), h("th", "Dostupný"), h("th", "Trhy"), h("th", "Potvrdené"), h("th", "Zápas")),
        ...res.carriers.map((c) => h("tr", null,
          h("td", dash(c.stream)), h("td", c.available ? "áno" : "nie"), h("td", dash(c.markets)),
          h("td", dash(c.confirmed)), h("td", dash(c.name)),
          ))) : null,
      h("div", { "data-ev-resolution": "" },
        res.markets.length ? marketsTable(res.markets.map((m) => ({ ...m, stale: false }))) : h("p", { class: "muted" }, "Žiadne zložené trhy."),
        res.excluded.length ? h("div", { "data-ev-excluded": "" },
          h("b", `Vyradené trhy (${res.excluded.length})`),
          ...res.excluded.map((x) => h("div", { class: "muted" },
            `${dash(x.id)} · ${dash(RES_WHY_TEXT[x.reason] || x.reason)}${x.copies?.length ? ` · kópie ${x.copies.join(", ")}` : x.stream ? ` · ${x.stream}` : ""}${x.detail ? ` · ${x.detail}` : ""}`))) : null)));
  } else if (loaded.resolutionError && !loaded.resolutionUnknown) {
    kids.push(banner("warn", `Rozlíšenie zápasu sa nenačítalo: ${loaded.resolutionError.message || "chyba siete"}`));
  }

  const dg = diagSummary(loaded.diag);
  if (dg) {
    kids.push(section("Diagnostika stávkovky",
      dg.sources.length ? dg.sources.map((s) => h("div", null,
        h("b", `${dash(s.source)} `),
        h("span", { class: `pill ${s.usable ? "ok" : "bad"}` }, s.usable ? "použiteľný" : dash(s.state || "nepoužiteľný")),
        kvTable([
          ["Epocha / seq", `${dash(s.epoch)} / ${dash(s.seq)}`],
          ["Zbierané", `${dash(s.fixtures)} zápasov · ${dash(s.live)} LIVE · ${dash(s.markets)} trhov · ${dash(s.selections)} výberov (${dash(s.offered)} s kurzom)`],
          ["Bez významu / pozastavené / uzavreté", `${dash(s.unclassified)} / ${dash(s.suspended)} / ${dash(s.closed)}`],
          ["Neaktuálne / odstránené (30 min)", `${dash(s.stale)} / ${dash(s.removedRecent)}`],
          ...(s.duplicates ? [["Duplicitné zápasy", String(s.duplicates)]] : []),
          ...(s.reasons ? [["Dôvody", s.reasons]] : []),
          ...(s.problems ? [["Problémy pokrytia", s.problems]] : []),
        ]))) : h("p", { class: "muted" }, "Store zatiaľ nepozná žiadny zdroj tejto stávkovky."),
      dg.transportEvents.length ? sectionSub("Udalosti prenosu", historyList(dg.transportEvents)) : null));
  } else if (loaded.diagError) {
    kids.push(banner("bad", `Diagnostika stávkovky sa nenačítala: ${loaded.diagError.message || "chyba siete"}`));
  }

  if ((loaded.eventError && !loaded.eventUnknown) || loaded.diagError) {
    kids.push(onRetry
      ? btn("Skúsiť znova", { icon: "refresh", cls: "ghost", onClick: onRetry })
      : h("p", { class: "muted" }, "Obnovte stránku pre nový pokus."));
  }
  root.replaceChildren(...kids);
  return root;
}
function sectionSub(title, el) { return h("div", null, h("b", title), el); }
