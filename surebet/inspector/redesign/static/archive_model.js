// Čistá logika stránky Archív (bez DOM): parametre /api/arb/history/browse + recent,
// popisy stavov/kindov, facet športov. Kontrakt: docs/odds-inspector.md (browse/recent/group/episode).
// Test: archive_model.test.mjs

export const SORTS = [
  ["roi", "Najvyššie ROI"],
  ["newest", "Najnovšie skupiny"],
  ["longest", "Najdlhšie trvanie"],
  ["shortest", "Najkratšie trvanie"],
  ["start", "Začiatok zápasu"],
];

export const STATES = [
  ["all", "Všetky stavy"],
  ["active", "Otvorené epizódy"],
  ["ended", "Ukončené (bez aktívnej)"],
];

export const LIMITS = [20, 50, 100];

// Natívne identifikátory stávkoviek pre filter exclude_books (server porovnáva presne
// s legs[].bookmaker; príklady z kontraktu: FortunaSK,NikeSK).
export const NATIVE_BOOKS = [
  ["fortuna", "FortunaSK"],
  ["nike", "NikeSK"],
  ["tipos", "Tipos"],
  ["synottip", "Synottip"],
  ["stake", "Stake"],
  ["tipsport", "TipsportSK"],
  ["monacobet", "MonacoBetSK"],
];
export const nativeBookId = (keyName) => (NATIVE_BOOKS.find(([k]) => k === keyName) || [])[1] || keyName;

export const DEFAULT_FILTERS = {
  q: "",
  sports: [],        // vybrané športy (kľúče facetov zo servera)
  excludeBooks: [],  // core kľúče stávkoviek na vylúčenie
  minProfit: "",     // text ROI % (rozlišuje bodku/čiarku pred odoslaním)
  maxProfit: "",
  state: "ended",    // /browse: skupina bez aktívnej epizódy, vrátane prerušených
  live: "all", endKind: "all", bookmaker: "",
  sort: "roi",
  limit: 20,
};

/** Zadanie ROI %: prázdne → null, nečíselné → NaN, inak číslo (čiarka aj bodka). */
export function parseProfit(text) {
  const t = String(text ?? "").trim().replace(/\s/g, "");
  if (t === "") return null;
  const v = Number(t.replace(",", "."));
  return Number.isFinite(v) ? v : NaN;
}

/** Parametre pre GET /browse. cursor sa posiela bez úpravy spolu s rovnakými filtrami. */
export function browseParams(f, cursor = null) {
  const p = {};
  if (f.q?.trim()) p.q = f.q.trim();
  const sports = [...(f.sports || [])].filter(Boolean).sort();
  if (sports.length) p.sports = sports.join(",");
  const books = [...(f.excludeBooks || [])].map(nativeBookId).filter(Boolean).sort();
  if (books.length) p.exclude_books = books.join(",");
  const min = parseProfit(f.minProfit), max = parseProfit(f.maxProfit);
  if (min !== null && !Number.isNaN(min)) p.min_profit = String(min);
  if (max !== null && !Number.isNaN(max)) p.max_profit = String(max);
  if (f.state && f.state !== "all") p.state = f.state;
  else p.state = "all";
  if (f.live && f.live !== "all") p.live = f.live;
  if (f.endKind && f.endKind !== "all") p.end_kind = f.endKind;
  if (f.bookmaker) p.bookmaker = f.bookmaker;
  if (f.sort) p.sort = f.sort;
  p.limit = String(f.limit || 20);
  if (cursor) p.cursor = cursor;
  return p;
}

export const browseUrl = (f, cursor = null) =>
  `/api/arb/history/browse?${new URLSearchParams(browseParams(f, cursor))}`;

export const recentUrl = (cursor = null, limit = 20) => {
  const p = new URLSearchParams({ limit: String(limit || 20) });
  if (cursor) p.set("cursor", cursor);
  return `/api/arb/history/recent?${p}`;
};

// group detail: prvá strana VŽDY ?stable=1 (gep kurzor nesie režim ďalej bez parametra).
export const groupUrl = (groupKey, cursor = null, limit = 20) => {
  const p = new URLSearchParams({ group_key: String(groupKey), limit: String(limit || 20) });
  if (cursor) p.set("cursor", cursor);
  else p.set("stable", "1");
  return `/api/arb/history/group?${p}`;
};

export const episodeUrl = (id, beforeCursor = null, limit = 100) => {
  const p = new URLSearchParams({ id: String(id), limit: String(limit || 100) });
  if (beforeCursor) p.set("before_cursor", beforeCursor);
  return `/api/arb/history/episode?${p}`;
};

/** Facety športov z odpovede /browse (počty za všetky skupiny bez športového filtra).
 *  Zoradené zostupne podľa počtu; vybraný šport, ktorý server nevrátil, ukážeme s nulou. */
export function facetList(sportsObj, selected) {
  const sel = selected instanceof Set ? selected : new Set(selected || []);
  const out = Object.entries(sportsObj || {})
    .filter(([, n]) => Number.isFinite(n))
    .map(([key, count]) => ({ key, count, selected: sel.has(key) }));
  for (const key of sel) if (!out.some((x) => x.key === key)) out.push({ key, count: 0, selected: true });
  out.sort((a, b) => b.count - a.count || String(a.key).localeCompare(String(b.key), "sk"));
  return out;
}

// ---- popisy (archívny stav ≠ aktuálna ponuka; `active` = otvorená epizóda) ----
export const stateLabel = (state) => ({
  active: "Otvorená epizóda",
  interrupted: "Prerušená",
  invalid: "Ukončená",
  ended: "Ukončená",
}[state] || (state ? String(state) : "Neznámy stav"));

export const statePill = (state) => ({
  active: "warn",        // otvorená v archíve, nie actionable
  interrupted: "bad",
  invalid: "", ended: "",
}[state] ?? "");

export const kindLabel = (kind) => ({
  appeared: "Vznikla",
  imported: "Importovaná",
  profit_changed: "Zmena zisku",
  legs_changed: "Zmena nôh",
  state_changed: "Zmena stavu",
  revalidated: "Revalidácia",
  invalidated: "Ukončená",
  interrupted: "Prerušená",
}[kind] || (kind ? String(kind) : "–"));

export const endKindLabel = (kind) => ({
  expired: "Expirácia kurzov",
  ended: "Ukončená",
  rejected: "Zamietnutá",
  interrupted: "Prerušená",
}[kind] || (kind ? String(kind) : ""));

/** Trvanie skupiny v sekundách: otvorená do as_of prvej strany, ukončená do ended_at. */
export function durationSec(row, asOf) {
  const start = row?.since, end = row?.active ? asOf : row?.ended_at;
  return Number.isFinite(start) && Number.isFinite(end) && end >= start ? end - start : null;
}

/** Čas nohy: iba vlastné leg.updated; nikdy ho nenahrádzame časom epizódy ani zobrazenia. */
export const legUpdatedAt = (leg) => (leg && Number.isFinite(leg.updated) ? leg.updated : null);

export const outcomeLabel = (leg) =>
  (leg && (leg.selection_name || leg.outcome)) || "?";

export function marketText(rec) {
  const m = rec?.market;
  if (typeof m === "string" && m) return rec?.label || m;
  const name = m && typeof m === "object" ? (m.name || m.label || m.market || "") : "";
  return rec?.label || name || "";
}

export const eventTitle = (event, fallback = "") => {
  const home = event?.home, away = event?.away;
  if (home && away) return `${home} – ${away}`;
  return event?.name || event?.event_name || fallback || "";
};

/** Legs reprezentanta/epizódy: latest summary, inak prvý snapshot. */
export function legsOf(rec) {
  const legs = rec?.latest?.legs || rec?.legs || rec?.episodes?.[0]?.latest?.legs;
  return Array.isArray(legs) ? legs : [];
}

export const eventOf = (rec) =>
  (rec?.event && typeof rec.event === "object" ? rec.event : null)
  || (rec?.latest?.event && typeof rec.latest.event === "object" ? rec.latest.event : null)
  || (rec?.first?.event && typeof rec.first.event === "object" ? rec.first.event : null)
  || {};
