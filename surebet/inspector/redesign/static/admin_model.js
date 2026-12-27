// Čisté transformácie admin dát (testovateľné v node bez DOM).
// Všetky funkcie znášajú chýbajúce/null polia – produkcia ich často nemá.

export const BOOKS6 = ["fortuna", "nike", "tipos", "synottip", "stake", "tipsport"];
const ALIAS = {
  fortunask: "fortuna", fortuna: "fortuna", nikesk: "nike", nike: "nike", tipos: "tipos",
  etipos: "tipos", synottip: "synottip", stake: "stake", tipsportsk: "tipsport", tipsport: "tipsport",
};
export const bKey = (name) => {
  const k = String(name ?? "").toLowerCase().replace(/[^a-z]/g, "");
  return ALIAS[k] || null;
};
export const isNum = (v) => typeof v === "number" && Number.isFinite(v);

/** Stav stávkovky z /api/books: ok | warn | bad | off | unknown + slovenský popis. */
export function bookStatus(book) {
  if (!book) return { level: "unknown", label: "Neznámy stav" };
  if (book.enabled === false) return { level: "off", label: "Vypnutá" };
  const usable = book.usable === true;
  const state = String(book.state ?? "").toLowerCase();
  if (usable && (state === "" || state === "ok" || state === "healthy"))
    return { level: "ok", label: "V poriadku" };
  if (state === "stopped" || state === "disabled" || state === "blocked")
    return { level: "bad", label: "Zastavená" };
  if (!usable && (state === "degraded" || state === "unusable" || state === "blocked"))
    return { level: "warn", label: "Obmedzená" };
  if (usable) return { level: "warn", label: "Obmedzená" };
  return { level: "unknown", label: "Neznámy stav" };
}

/** Jedna položka quality riadka podľa bookmaker mena (preferuje prematch). */
export function qualityOf(quality, bookmaker) {
  const rows = quality?.rows;
  if (!Array.isArray(rows)) return null;
  const key = bKey(bookmaker);
  const mine = rows.filter((r) => (key && bKey(r?.bookmaker) === key) || r?.bookmaker === bookmaker);
  if (!mine.length) return null;
  return mine.find((r) => /prematch/i.test(String(r?.source ?? ""))) || mine[0];
}

/** Posledný quality riadok pre stávkovku z histórie bodov. */
export function lastQualityPoint(points, key) {
  if (!key || !Array.isArray(points) || !points.length) return null;
  for (let i = points.length - 1; i >= 0; i--) {
    const rows = points[i]?.rows || [];
    const row = rows.find((r) => bKey(r?.bookmaker) === key);
    if (row) return row;
  }
  return null;
}

/** Normalizuje quality riadok (plochý z histórie aj bohatý z ops.quality) na jednotný tvar. */
export function normQuality(row) {
  if (!row) return null;
  const fm = row.freshness?.selection || {};
  const rate = row.rate || {};
  return {
    ...row,
    p50: isNum(row.p50) ? row.p50 : isNum(fm.p50) ? fm.p50 : null,
    p95: isNum(row.p95) ? row.p95 : isNum(fm.p95) ? fm.p95 : null,
    expired_pct: isNum(row.expired_pct) ? row.expired_pct : isNum(fm.expired_pct) ? fm.expired_pct : null,
    complete_pct: isNum(row.complete_pct) ? row.complete_pct : isNum(row.coverage?.complete_pct) ? row.coverage.complete_pct : null,
    observed_rps: isNum(row.observed_rps) ? row.observed_rps : isNum(rate.observed_rps) ? rate.observed_rps : null,
    current_rps: isNum(row.current_rps) ? row.current_rps : isNum(rate.current_rps) ? rate.current_rps : null,
    overdue: isNum(row.overdue) ? row.overdue : isNum(row.coverage?.overdue) ? row.coverage.overdue : null,
  };
}

/** Séria [[t, v], …] pre jednu stávkovku a metriku z quality histórie. */
export function seriesFor(points, key, field) {
  if (!Array.isArray(points)) return [];
  const out = [];
  for (const p of points) {
    const row = (p?.rows || []).find((r) => bKey(r?.bookmaker) === key);
    const v = row?.[field];
    if (isNum(p?.at) && isNum(v)) out.push([p.at, v]);
    else if (isNum(p?.at)) out.push([p.at, null]);
  }
  return out;
}

/** resources séria [[t, cpu_pct], …] / memory_mb. */
export function resourceSeries(points, field) {
  if (!Array.isArray(points)) return [];
  const out = [];
  for (const p of points) {
    const v = p?.resources?.[field];
    if (isNum(p?.at) && isNum(v)) out.push([p.at, v]);
  }
  return out;
}

/** Dôvody nepoužiteľnosti zo všetkých zdrojov stávkovky. */
export function bookReasons(book) {
  const reasons = [];
  for (const s of book?.sources || []) {
    for (const r of s?.reasons || []) if (r && !reasons.includes(r)) reasons.push(String(r));
  }
  if (book?.endpoint_error && !reasons.includes(book.endpoint_error)) reasons.push(String(book.endpoint_error));
  return reasons;
}

/** Služby z hostu ako pole riadkov (názov bez prefixu surebet-server-). */
export function unitRows(host) {
  const units = host?.host?.units || host?.units || {};
  return Object.entries(units).map(([name, u]) => ({
    name,
    label: name.replace(/^surebet-server-/, "").replace(/\.service$/, "").replace(/\.timer$/, ""),
    active: u?.active ?? null, sub: u?.sub ?? null, restarts: isNum(u?.restarts) ? u.restarts : null,
    memory_mb: isNum(u?.memory_mb) ? u.memory_mb : null,
    memory_peak_mb: isNum(u?.memory_peak_mb) ? u.memory_peak_mb : null,
    memory_max_mb: isNum(u?.memory_max_mb) ? u.memory_max_mb : null,
    cpu_pct: isNum(u?.cpu_pct) ? u.cpu_pct : null,
    since: u?.since ?? null, main_pid: isNum(u?.main_pid) ? u.main_pid : null,
    tasks: isNum(u?.tasks) ? u.tasks : null,
  })).sort((a, b) => a.label.localeCompare(b.label, "sk"));
}

/** systemd "since" (angl. skratky) -> slovenský formát, napr. "st 9. 12. 2026 15:55:47". */
export function formatSince(v) {
  if (!v) return null;
  const mm = String(v).match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})/);
  if (!mm) return String(v);
  const d = new Date(+mm[1], +mm[2] - 1, +mm[3], +mm[4], +mm[5], +mm[6]);
  if (Number.isNaN(d.getTime())) return String(v);
  const days = ["ne", "po", "ut", "st", "št", "pi", "so"];
  const pad = (n) => String(n).padStart(2, "0");
  return `${days[d.getDay()]} ${d.getDate()}. ${d.getMonth() + 1}. ${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** Slovenský popis systemd stavu jednotky. */
export function unitStateLabel(u) {
  const a = { active: "aktívna", inactive: "neaktívna", failed: "zlyhaná", activating: "štartuje", deactivating: "zastavuje" }[u?.active] || u?.active || "?";
  const sub = { running: "beží", waiting: "čaká", dead: "mŕtva", failed: "zlyhala", exited: "ukončená" }[u?.sub] || u?.sub || "";
  return sub ? `${a} · ${sub}` : a;
}

/** Host detail (hostname, cpu, load, ram, swap, disky, alerty). */
export function hostInfo(host) {
  const inner = host?.host?.host || host?.host || {};
  const total = isNum(inner.mem_total_mb) ? inner.mem_total_mb : null;
  const avail = isNum(inner.mem_available_mb) ? inner.mem_available_mb : null;
  const usedPct = total && isNum(avail) ? Math.round((1 - avail / total) * 1000) / 10 : null;
  return {
    configured: host?.configured !== false,
    hostname: inner.hostname || null,
    cpu_count: isNum(inner.cpu_count) ? inner.cpu_count : null,
    load: Array.isArray(inner.load) ? inner.load.filter(isNum) : [],
    mem_total_mb: total, mem_available_mb: avail, mem_used_pct: usedPct,
    swap_used_mb: isNum(inner.swap_used_mb) ? inner.swap_used_mb : null,
    disks: Array.isArray(inner.disks) ? inner.disks : [],
    alerts: Array.isArray(host?.host?.alerts) ? host.host.alerts.map(String)
      : Array.isArray(host?.alerts) ? host.alerts.map(String) : [],
    error: host?.error || null,
    at: isNum(host?.host?.at) ? host.host.at : null,
  };
}

/** Trvalá 14-dňová RAM história z host monitora (memory.durable).
 *  Vráti ohraničené preagregované rozsahy, reserve headroom a growth warningy.
 *  Žiadne raw machine fields – len agregované MB série a slovenské popisy. */
export function durableMemoryInfo(host) {
  const mem = host?.host?.memory || host?.memory || {};
  const d = mem?.durable;
  if (!d || typeof d !== "object" || d.available !== true) {
    return { available: false, ranges: {}, reserve: null, growth: [],
             oldest_at: null, newest_at: null };
  }
  const ranges = {};
  for (const key of ["1h", "6h", "24h"]) {
    const pts = d.ranges?.[key];
    if (!Array.isArray(pts)) { ranges[key] = []; continue; }
    ranges[key] = pts.filter((p) => p && isNum(p.at)).map((p) => {
      const units = {};
      if (p.units_mb && typeof p.units_mb === "object") {
        for (const [k, v] of Object.entries(p.units_mb)) {
          if (isNum(v)) units[k] = v;
        }
      }
      return { at: p.at,
               available_mb: isNum(p.available_mb) ? p.available_mb : null,
               units_mb: units };
    });
  }
  const reserve = d.reserve && typeof d.reserve === "object"
    ? { level: ["ok", "warn", "critical"].includes(d.reserve.level) ? d.reserve.level : "unknown",
        headroom_mb: isNum(d.reserve.headroom_mb) ? d.reserve.headroom_mb : null,
        available_mb: isNum(d.reserve.available_mb) ? d.reserve.available_mb : null,
        baseline_mb: isNum(d.reserve.baseline_mb) ? d.reserve.baseline_mb : null,
        trend: ["stable", "falling", "rising"].includes(d.reserve.trend) ? d.reserve.trend : null,
        at: isNum(d.reserve.at) ? d.reserve.at : null,
        stale: d.reserve.stale === true }
    : null;
  const growth = Array.isArray(d.growth)
    ? d.growth.filter((g) => g && typeof g.unit === "string").map((g) => ({
        unit: String(g.unit).replace(/^surebet-server-/, "").replace(/\.service$/, ""),
        from_mb: isNum(g.from_mb) ? g.from_mb : null,
        to_mb: isNum(g.to_mb) ? g.to_mb : null,
        since: isNum(g.since) ? g.since : null,
      }))
    : [];
  return {
    available: true,
    ranges,
    reserve,
    growth,
    oldest_at: isNum(d.oldest_at) ? d.oldest_at : null,
    newest_at: isNum(d.newest_at) ? d.newest_at : null,
  };
}

/** Séria [[t, mb], …] pre jednu službu z durable ranges. */
export function durableUnitSeries(ranges, rangeKey, unitName) {
  const pts = ranges?.[rangeKey];
  if (!Array.isArray(pts)) return [];
  const out = [];
  for (const p of pts) {
    const v = p?.units_mb?.[unitName];
    if (isNum(p?.at) && isNum(v)) out.push([p.at, v]);
  }
  return out;
}

/** Séria [[t, mb], …] pre MemAvailable z durable ranges. */
export function durableAvailableSeries(ranges, rangeKey) {
  const pts = ranges?.[rangeKey];
  if (!Array.isArray(pts)) return [];
  const out = [];
  for (const p of pts) {
    if (isNum(p?.at) && isNum(p?.available_mb)) out.push([p.at, p.available_mb]);
  }
  return out;
}

/** Zoradené názvy služieb pre durable graf: Inspector+Scanner prvú, potom abecedne. */
export function durableUnitNames(ranges, rangeKey) {
  const pts = ranges?.[rangeKey];
  if (!Array.isArray(pts)) return [];
  const names = new Set();
  for (const p of pts) {
    for (const k of Object.keys(p?.units_mb || {})) names.add(k);
  }
  const PRIORITY = ["surebet-server-inspector.service", "surebet-server-scanner.service"];
  const prio = PRIORITY.filter((n) => names.has(n));
  const rest = [...names].filter((n) => !PRIORITY.includes(n)).sort();
  return [...prio, ...rest];
}

/** Slovenský popis reserve levelu (rezerva do zastavenia zberu guardom). */
export function reserveLabel(reserve) {
  if (!reserve) return { level: "unknown", text: "Bez údajov" };
  if (reserve.stale) return { level: "unknown", text: "Rezerva – staré dáta" };
  const map = {
    ok: { level: "ok", text: "Rezerva do zastavenia zberu v poriadku" },
    warn: { level: "warn", text: "Malá rezerva do zastavenia zberu" },
    critical: { level: "bad", text: "Pod prahom zastavenia zberu" },
    unknown: { level: "unknown", text: "Rezerva neznáma" },
  };
  const base = map[reserve.level] || map.unknown;
  if (reserve.trend === "falling" && reserve.level === "ok") {
    return { level: "warn", text: "Rezerva do zastavenia zberu klesá" };
  }
  return base;
}

/** Celkový verdikt produkcie z books + ops + host. */
export function overallVerdict({ books, ops, host } = {}) {
  const problems = [], warnings = [];
  const blist = Array.isArray(books?.books) ? books.books : [];
  for (const b of blist) {
    const st = bookStatus(b);
    const name = b?.bookmaker || b?.key || "?";
    const reasons = bookReasons(b);
    if (st.level === "bad")
      problems.push(`${name}: zastavená${reasons.length ? ` – ${reasons[0]}` : ""}`);
    else if (st.level === "warn")
      warnings.push(`${name}: obmedzená${reasons.length ? ` – ${reasons[0]}` : ""}`);
    else if (st.level === "off")
      warnings.push(`${name}: vypnutá`);
  }
  const h = hostInfo(host);
  if (h.error) problems.push(`Host: ${h.error}`);
  for (const a of h.alerts) {
    if (/failed/i.test(a)) problems.push(a);
    else warnings.push(a);
  }
  const units = unitRows(host);
  for (const u of units) {
    // alert z hosta už failed jednotku pomenúva – nepridávaj duplicitu
    const named = h.alerts.some((a) => a.includes(u.name) || a.includes(u.label));
    if (u.active === "failed") { if (!named) problems.push(`${u.label}: služba failed`); }
    else if (isNum(u.restarts) && u.restarts > 0) warnings.push(`${u.label}: ${u.restarts} reštartov`);
  }
  for (const o of ops?.ops || []) {
    if (o && o.reachable === false) problems.push(`${o.name || "?"}: nedostupná (${o.error || "bez chyby"})`);
  }
  if (problems.length) return { level: "bad", title: "Problém", problems, warnings };
  if (warnings.length) return { level: "warn", title: "Pozor", problems, warnings };
  return { level: "ok", title: "Všetko v poriadku", problems, warnings };
}

/** Zoznam zdrojov/režimov stávkovky z ops.modes + books.sources (pre detail). */
export function bookModes(ops, book) {
  const out = [];
  const modes = ops?.modes || {};
  const name = book?.bookmaker;
  for (const [k, v] of Object.entries(modes)) {
    if (v?.bookmaker === name || k.startsWith(`${name}/`))
      out.push({ id: k, ...v });
  }
  for (const s of book?.sources || []) {
    const id = `${name}/${s?.source ?? ""}`;
    if (!out.some((m) => m.id === id)) out.push({ id, source: s?.source, native: s?.native, ...s });
  }
  const rank = (m) => (/prematch/i.test(String(m.id || "")) ? 0 : 1);
  out.sort((a, b) => rank(a) - rank(b) || String(a.id).localeCompare(String(b.id), "sk"));
  return out;
}

/** Bandwidth totals na stávkovku (MB, požiadavky, zlyhania, stav). */
export function bandwidthBooks(bw) {
  const books = Array.isArray(bw?.books) ? bw.books : [];
  return books.map((b) => {
    const tot = b?.totals || {};
    const bytes = isNum(tot.rx) || isNum(tot.ws_rx) ? (tot.rx || 0) + (tot.ws_rx || 0) : null;
    return {
      bookmaker: b?.bookmaker || "?", key: bKey(b?.bookmaker),
      bytes_mb: isNum(bytes) ? bytes / 1e6 : null,
      body_mb: isNum(tot.body) ? tot.body / 1e6 : null,
      selections: isNum(b.selections) ? b.selections : null,
      requests: isNum(tot.requests) ? tot.requests : null,
      failed: isNum(tot.failed) ? tot.failed : null,
      rate_bps: isNum(b?.rate) ? b.rate : null,
      coverage: isNum(b?.coverage) ? b.coverage : null,
      fixtures: isNum(b?.fixtures) ? b.fixtures : null,
      markets: isNum(b?.markets) ? b.markets : null,
      states: Array.isArray(b?.states) ? b.states : [],
      methods: Array.isArray(b?.methods) ? b.methods : [],
    };
  }).sort((a, b) => (b.bytes_mb ?? -1) - (a.bytes_mb ?? -1));
}

/** MB za uzavretý interval. Chýbajúce meranie nie je nula. */
export function bandwidthSeries(bw, bookmaker, metric = "net") {
  const series = Array.isArray(bw?.series) ? bw.series : [];
  const out = [];
  for (const p of series) {
    const b = p?.books?.[bookmaker];
    if (!isNum(p?.t) || p.dur < bw.step - 1) continue;
    out.push([p.t, isNum(b?.[metric]) ? b[metric] / 1e6 : null]);
  }
  return out;
}

/** Ingestia na zdroj (ops.ingestion.per_source) ako pole. */
export function ingestionRows(ops) {
  const ps = ops?.ingestion?.per_source || {};
  return Object.entries(ps).map(([id, v]) => ({
    id, bookmaker: v?.bookmaker, source: v?.source,
    fixtures: isNum(v?.fixtures) ? v.fixtures : null,
    markets: isNum(v?.markets) ? v.markets : null,
    selections: isNum(v?.selections) ? v.selections : null,
    rejected_batches: isNum(v?.rejected_batches) ? v.rejected_batches : null,
    rejected_fixtures: isNum(v?.rejected_fixtures) ? v.rejected_fixtures : null,
    rejected_markets: isNum(v?.rejected_markets) ? v.rejected_markets : null,
    last_batch: isNum(v?.last_batch) ? v.last_batch : null,
    sports: Array.isArray(v?.sports) ? v.sports : [],
  })).sort((a, b) => String(a.id).localeCompare(String(b.id), "sk"));
}

/** Kolektory z ops (len riadky s menom/rolou/site). */
export function collectorRows(ops) {
  const list = Array.isArray(ops?.collectors) ? ops.collectors : [];
  return list.filter((c) => c && (c.name || c.site)).map((c) => ({
    name: c.name || "?", site: c.site || null, bookmaker: c.bookmaker || null,
    role: c.role || c.automat || null,
    reachable: c.reachable === true,
    error: c.error || null,
    state: c.state || null, reason: c.reason || null,
    uploads: isNum(c.uploads) ? c.uploads : null,
    items: isNum(c.items) ? c.items : null,
    accepted: isNum(c.accepted) ? c.accepted : null,
    last_ok: isNum(c.last_ok) ? c.last_ok : null,
    last_upload_at: isNum(c.last_upload_at) ? c.last_upload_at : null,
    version: c.version || null,
  }));
}

/** Rate záznamy z ops.rates.entries. */
export function rateRows(ops) {
  const entries = Array.isArray(ops?.rates?.entries) ? ops.rates.entries : [];
  return entries.map((e) => ({
    bookmaker: e?.bookmaker || "?", key: bKey(e?.bookmaker),
    producer: e?.producer || null, transport: e?.transport || null, source: e?.source || null,
    mode: e?.mode || null,
    observed_rps: isNum(e?.observed_rps) ? e.observed_rps : null,
    current_rps: isNum(e?.current_rps) ? e.current_rps : null,
    success_rate: isNum(e?.success_rate) ? e.success_rate : null,
    error_rate: isNum(e?.error_rate) ? e.error_rate : null,
    stale: e?.stale === true,
    latency_p50: isNum(e?.latency_ms?.p50) ? e.latency_ms.p50 : null,
  }));
}

/** Kompaktný text pre kopírovanie diagnostiky. */
export function diagText(title, data) {
  try {
    return `${title}\n${JSON.stringify(data ?? null, null, 2)}`;
  } catch {
    return title;
  }
}
