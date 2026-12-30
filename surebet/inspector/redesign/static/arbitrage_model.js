// Čistá logika stránky Arbitráž (bez DOM): filtrovanie celého datasetu, triedenie, popisy trhov, varovania. Test: arbitrage_model.test.mjs
export const SORTS = [
  { key: "roi", label: "Najvyššie ROI" },
  { key: "newest", label: "Najnovšie nájdené" },
  { key: "longest", label: "Najdlhšie trvajúce" },
  { key: "shortest", label: "Najkratšie trvajúce" },
  { key: "start", label: "Najskorší začiatok zápasu" },
  { key: "fresh", label: "Najčerstvejšie kurzy" },
];
export const START_OPTIONS = [
  { key: "any", label: "Kedykoľvek" },
  { key: "today", label: "Dnes" },
  { key: "3h", label: "Najbližšie 3 hodiny", sec: 3 * 3600 },
  { key: "6h", label: "Najbližších 6 hodín", sec: 6 * 3600 },
  { key: "24h", label: "Najbližších 24 hodín", sec: 24 * 3600 },
  { key: "48h", label: "Najbližších 48 hodín", sec: 48 * 3600 },
  { key: "custom", label: "Vlastný rozsah…" },
];
export const DEFAULT_FILTERS = { offBooks: [], sports: [], roiMin: "", roiMax: "", start: "any", from: "", to: "", sort: "roi" };

const UNIT = { football: "gólov", hockey: "gólov", handball: "gólov", basketball: "bodov", volleyball: "bodov", "table-tennis": "bodov", tennis: "gemov" };
const LIVE_TO = (v) => (v === "" || v == null ? null : Number(String(v).replace(",", ".")));

export const rowBooks = (row) => row.legs.map((l) => l.book);
export const rowStart = (row) => row.event?.start ?? null;
export const rowRoi = (row) => (Number.isFinite(row.profit) ? row.profit : null);
export const duration = (row, now) => now - (row.active_since ?? row.first_seen ?? now);
export const freshest = (row) => Math.max(...row.legs.map((l) => l.quote_age_sec ?? Infinity));

function endOfToday(now) {
  const d = new Date(now * 1000);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).getTime() / 1000;
}

/** Filtre sa uplatňujú na celý dataset (nie na vykreslené riadky). Riadok prejde len ak sú povolené VŠETKY jeho stávkovky. */
export function applyFilters(rows, f, now) {
  const off = new Set(f.offBooks || []);
  const sports = new Set(f.sports || []);
  const min = LIVE_TO(f.roiMin), max = LIVE_TO(f.roiMax);
  const opt = START_OPTIONS.find((o) => o.key === f.start);
  const from = f.from ? new Date(f.from).getTime() / 1000 : null;
  const to = f.to ? new Date(f.to).getTime() / 1000 : null;
  return rows.filter((r) => {
    if (rowBooks(r).some((b) => off.has(b))) return false;
    if (sports.size && !sports.has(r.event.sport)) return false;
    const roi = rowRoi(r);
    if (min != null && Number.isFinite(min) && !(roi != null && roi >= min)) return false;
    if (max != null && Number.isFinite(max) && !(roi != null && roi <= max)) return false;
    const s = rowStart(r);
    if (f.start === "today" && !(s != null && s >= now && s < endOfToday(now))) return false;
    if (opt?.sec && !(s != null && s >= now && s <= now + opt.sec)) return false;
    if (f.start === "custom") {
      if (from != null && !(s != null && s >= from)) return false;
      if (to != null && !(s != null && s <= to)) return false;
    }
    return true;
  });
}

export function sortRows(rows, key, now) {
  const by = {
    roi: (a, b) => (rowRoi(b) ?? -Infinity) - (rowRoi(a) ?? -Infinity),
    newest: (a, b) => (b.active_since ?? 0) - (a.active_since ?? 0),
    longest: (a, b) => duration(b, now) - duration(a, now),
    shortest: (a, b) => duration(a, now) - duration(b, now),
    start: (a, b) => (rowStart(a) ?? Infinity) - (rowStart(b) ?? Infinity),
    fresh: (a, b) => freshest(a) - freshest(b),
  }[key] || (() => 0);
  return rows.slice().sort((a, b) => by(a, b) || (rowRoi(b) ?? -Infinity) - (rowRoi(a) ?? -Infinity) || String(a.key).localeCompare(b.key));
}

/** Prvá voľba: najvyššie ROI medzi použiteľnými (actionable); ak žiadna nie je, najvyššie ROI vôbec. */
export function pickInitial(rows) {
  const best = (xs) => xs.reduce((m, r) => (m == null || (rowRoi(r) ?? -Infinity) > (rowRoi(m) ?? -Infinity) ? r : m), null);
  return best(rows.filter((r) => r.actionable)) || best(rows);
}

export function sportCounts(rows) {
  const m = new Map();
  for (const r of rows) m.set(r.event.sport, (m.get(r.event.sport) || 0) + 1);
  return [...m].sort((a, b) => b[1] - a[1]);
}

/** Popis trhu v súhrnnom (normalizovanom) tvare pre zoznam. Detail ukazuje presné názvy stávkoviek. */
export function marketTitle(row) {
  const m = String(row.market || "");
  const sp = row.event?.sport;
  const t = m.match(/^totals_(-?[\d.]+)$/);
  if (t) return `Počet ${UNIT[sp] || "bodov"} ${t[1]}`;
  if (m === "h2h") return sp === "football" || sp === "hockey" || sp === "handball" ? "Výsledok zápasu" : "Víťaz zápasu";
  if (m === "btts") return "Obaja dajú gól";
  if (m === "dnb") return "Remíza – stávka sa vracia";
  if (m === "dc") return "Dvojitá šanca";
  if (m === "h2h_regtime") return "Výsledok v základnom čase";
  const eh = m.match(/^eh_(-?[\d.]+)$/);
  if (eh) return `Handicap ${eh[1]}`;
  return row.label || m;
}

const same = (a, b) => String(a ?? "").trim().toLowerCase() === String(b ?? "").trim().toLowerCase();

export function minSimilarity(row) {
  const v = row.legs.flatMap((l) => [l.name_similarity?.home, l.name_similarity?.away]).filter(Number.isFinite);
  return v.length ? Math.min(...v) : null;
}

const settlementConflict = row => row.settlement_status === "incompatible"
  || row.settlement === "incompatible" || row.settlement_tiers?.completed === "incompatible";

export function settlementLabel(row) {
  if (settlementConflict(row)) return "Nezhodné";
  if (row.settlement_status === "unknown") return "Nepotvrdené";
  if (row.settlement_status !== "compatible") return row.settlement_status || "–";
  return !row.live && row.settlement_warning
    ? `Riadne dohranie: zhodné pravidlá. ${row.settlement_warning}` : "Zhodné pravidlá";
}

/** Varovania pre detail: iba relevantné, stručné. level: bad (blokuje/nebezpečné), warn, info. */
export function warnings(row, now) {
  const out = [];
  const maxAge = row.max_age ?? 120;
  if (row.actionable === false || row.identity_verified === false) {
    out.push({ id: "identity", level: "bad", text: "Zhoda zápasu nie je overená – príležitosť zatiaľ nie je použiteľná na stávku. Ukázané sumy sú len predbežné." });
  } else if (row.identity_provisional) {
    out.push({ id: "identity", level: "warn", text: "Zhoda zápasu je zatiaľ predbežná." });
  }
  if (settlementConflict(row)) {
    out.push({ id: "settlement", level: "bad", text: "Pravidlá vyhodnotenia trhu sa u stávkoviek nezhodujú." });
  } else if (!row.live && row.settlement_status === "compatible" && row.settlement_warning) {
    const text = [row.settlement_warning, row.settlement_warning_reason].filter(Boolean).join(". ");
    out.push({ id: "settlement", level: "warn", text });
  } else if (row.settlement_status && row.settlement_status !== "compatible") {
    out.push({ id: "settlement", level: "warn", text: "Pravidlá vyhodnotenia trhu nie sú dostatočne potvrdené (90 min vs. predĺženie, vrátenie stávky)." });
  }
  const sim = minSimilarity(row);
  if (sim != null && sim < 80) out.push({ id: "names", level: "warn", text: `Názvy tímov sa líšia viac ako zvyčajne (zhoda ${Math.round(sim)} %). Skontroluj, že ide o ten istý zápas.` });
  const comps = row.legs.map((l) => l.native_event?.competition).filter(Boolean);
  if (comps.length > 1 && comps.some((c) => !same(c, comps[0]))) out.push({ id: "competition", level: "warn", text: "Súťaž sa u stávkoviek volá inak – mapovanie súťaže je neisté." });
  const starts = row.legs.map((l) => l.native_event?.start_at).filter(Number.isFinite);
  if (starts.length > 1 && Math.max(...starts) - Math.min(...starts) > 600) out.push({ id: "start", level: "warn", text: "Stávkovky uvádzajú rozdielny čas začiatku zápasu." });
  const stale = row.legs.filter((l) => (l.quote_age_sec ?? 0) > maxAge);
  if (stale.length) out.push({ id: "stale", level: "bad", text: `Zastaraný kurz: ${stale.map((l) => `${l.bookmaker} (${Math.round(l.quote_age_sec)} s)`).join(", ")}. Pred stávkou ho over na stránke stávkovky.` });
  if (row.revalidation?.status === "invalidated") out.push({ id: "reval", level: "bad", text: "Kontrola kurzov príležitosť zneplatnila." });
  if (row.high_roi_review) out.push({ id: "high", level: "warn", text: "Neobvykle vysoké ROI – skontroluj ručne, či ide o rovnaký trh." });
  if (row.live) out.push({ id: "live", level: "info", text: "Zápas už prebieha." });
  return out;
}

/** Povolené číslo zo zadania (čiarka aj bodka). Vráti NaN pre prázdne/neplatné. */
export function parseEur(text) {
  const s = String(text ?? "").trim().replace(/\s/g, "").replace(",", ".");
  if (!/^\d+(\.\d{0,2})?$/.test(s)) return NaN;
  return Number(s);
}

export const eurText = (v) => (Number.isInteger(v) ? String(v) : v.toFixed(2).replace(".", ","));
