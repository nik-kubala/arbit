// Read-only diagnostika jedného zápasu pre redesign admin.
// Dáta: GET /api/event?bk&src&fid, GET /api/resolution?bk&fid, GET /api/diag?bk
// (legacy Inspector API, hub.event / hub.resolution / hub.diag; server.py vracia
// 404 {"error":"unknown_event"}, keď zápas neexistuje).
// Vstup z UI nie je povolený: žiadne POST, žiadna navigácia u stávkovky, žiadny
// odkaz z `link` payloadu sa nevykresľuje. Surový /api/raw sa zámerne nepoužíva:
// hub.raw je plný asdict vrátane arbitrárnych `extra`; natívna projekcia je tu
// opt-in (includeNative) a filtrovaná sanitizeExtra aj na klientovi (backend
// projekcia je stále vyžadovaná – klient len bráni nehode).
// Všetok text zo zdroja ide cez h() ako textový uzol – žiadne innerHTML.
import { h, api, fmt, isNum, btn, ico, bookKey } from "./core.js";
import { validEventUrl } from "./current_model.js";

const enc = encodeURIComponent;
export const eventPath = (bk, src, fid) =>
  `/api/event?bk=${enc(bk)}&src=${enc(src)}&fid=${enc(fid)}`;
export const resolutionPath = (bk, fid) =>
  `/api/resolution?bk=${enc(bk)}&fid=${enc(fid)}`;
export const diagPath = (bk) => `/api/diag?bk=${enc(bk)}`;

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
    selections: (m.selections || []).map((s) => ({
      id: s.id, name: s.name, role: s.role, price: s.price, status: s.status, offered: s.offered,
      move: Array.isArray(s.move) ? s.move : null,
    })),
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
    markets, goneCount: (ev.gone || []).length,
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
export async function loadEventDiagnostic({ bookmaker, source, fixtureId, get = (p) => api.get(p) } = {}) {
  const [ev, res, dg] = await Promise.all([
    settle(() => get(eventPath(bookmaker, source, fixtureId))),
    settle(() => get(resolutionPath(bookmaker, fixtureId))),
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
      h("div", `${dash(s.name)}${s.role ? ` → ${s.role}` : ""} @ ${priceText(s.price)} (${dash(s.status)})`)))));
  return h("table", { class: "tbl" },
    h("tr", null, h("th", "Trh"), h("th", "Rozhodnutie"), h("th", "Výbery")), ...rows);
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

/**
 * Hlavný vstup pre admin.js (hook si drží Main):
 *   renderEventDiagnostic({ bookmaker, source, fixtureId, includeNative?, onRetry?, get? })
 *   -> Promise<HTMLElement>  (mapuje na existujúce .card/.banner/.kv/.tbl/.ad-json triedy)
 * includeNative=false (default): natívny extra sa ani nenačíta ani nevykreslí.
 */
export async function renderEventDiagnostic({ bookmaker, source, fixtureId, includeNative = false, operator = false, onRetry = null, get } = {}) {
  const root = h("div", { class: "ad-diag-list" });
  if (!bookmaker || !source || !fixtureId) {
    root.append(banner("warn", "Chýba stávkovka, zdroj alebo ID zápasu – diagnostiku nie je možné načítať."));
    return root;
  }
  root.append(h("p", { class: "muted" }, "Načítavam diagnostiku zápasu…"));
  const loaded = await loadEventDiagnostic({ bookmaker, source, fixtureId, get });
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
    const raw = loaded.event;
    const url = operator && raw.bookmaker === bookmaker && raw.source === source && raw.id === fixtureId
      && !raw.removed_at && validEventUrl(raw.event_url, bookKey(bookmaker)) ? raw.event_url : null;
    kids.push(section("Zápas", kvTable(ev.kv),
      url ? h("a", { class: "btn", href: url, target: "_blank", rel: "noopener noreferrer" }, "Otvoriť zápas u stávkovky") : null));
    kids.push(section(`Trhy (${ev.markets.length})${ev.goneCount ? ` · odstránených: ${ev.goneCount}` : ""}`,
      marketsTable(ev.markets)));
    kids.push(section("Zmeny zápasu", historyList(ev.history)));
    if (includeNative) {
      const proj = nativeProjection(loaded.event);
      kids.push(section("Natívna projekcia (opt-in, filtrovaná)", jsonPre(proj)));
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
      res.markets.length ? marketsTable(res.markets.map((m) => ({ ...m, stale: false }))) : h("p", { class: "muted" }, "Žiadne zložené trhy."),
      res.excluded.length ? h("div", null,
        h("b", `Vyradené trhy (${res.excluded.length})`),
        ...res.excluded.map((x) => h("div", { class: "muted" }, `${dash(x.id)} · ${dash(x.reason)}${x.stream ? ` · ${x.stream}` : ""}${x.detail ? ` · ${x.detail}` : ""}`))) : null));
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
