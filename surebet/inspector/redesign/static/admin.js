// Administrácia: Prehľad · Prevádzka · Stávkovky · Kvalita · Diagnostika.
// Vlastná navigácia (ľavý rail / horná lišta na mobile); shellu patrí len „Späť do aplikácie".
// Dáta len GET: /api/books, /api/ops, /api/host, /api/servers, /api/quality/history, /api/bandwidth.
import { h, api, fmt, isNum, bookBadge, bookInfo, BOOK_ORDER, ico, btn, toast, emptyState, skeleton, render, clear } from "./core.js";
import { mountFeedBrowser } from "./feed_browser.js";
import { qualityTable, qualityTrends, bandwidthDetail } from "./quality_detail.js";
import { lineChart, barChart, sparkline } from "./charts.js";
import {
  bKey, bookStatus, qualityOf, normQuality, lastQualityPoint, seriesFor, resourceSeries, bookReasons,
  overallVerdict, bookModes, bandwidthBooks, unitRows, hostInfo,
  ingestionRows, collectorRows, rateRows, diagText, formatSince, unitStateLabel,
  durableMemoryInfo, durableUnitSeries, durableAvailableSeries, durableUnitNames, reserveLabel,
} from "./admin_model.js";

const PAGES = [
  ["prehlad", "Prehľad", "home"],
  ["prevadzka", "Prevádzka", "server"],
  ["stavkovky", "Stávkovky", "ticket"],
  ["kvalita", "Kvalita", "chart"],
  ["diagnostika", "Diagnostika", "search"],
  ["katalog", "Katalóg zápasov", "search"],
  ["kanal", "Kanál zmien", "chart"],
];
let reviewScript;
function loadReview() {
  if (window.mountReviewView) return Promise.resolve();
  return reviewScript ??= new Promise((resolve, reject) => {
    const script = h("script", { src: "/api/review/ui.js" });
    script.onload = resolve;
    script.onerror = () => { script.remove(); reviewScript = null; reject(new Error("Review Queue nie je dostupná.")); };
    document.head.append(script);
  });
}
const COL = { fortuna: "var(--c1)", nike: "var(--c2)", tipos: "var(--c3)", synottip: "var(--c4)", stake: "var(--c5)", tipsport: "var(--c6)" };
const num = (v, d = 0) => fmt.dec(v, d);
const stPill = (level) => {
  const map = { ok: ["pill ok", "V poriadku"], warn: ["pill warn", "Pozor"], bad: ["pill bad", "Problém"], off: ["pill", "Vypnutá"], unknown: ["pill", "Bez údajov"] };
  const [cls, txt] = map[level] || map.unknown;
  return h("span", { class: cls }, txt);
};
const dot = (level) => h("span", { class: `dot ${level === "bad" ? "bad" : level === "warn" ? "warn" : level === "ok" ? "ok" : ""}` });
const kb = (mb) => !isNum(mb) ? "–" : mb >= 1024 ? `${num(mb / 1024, 1)} GB` : `${num(mb, 0)} MB`;
const timeOf = (ts) => isNum(ts) ? fmt.time(ts) : "–";
const agoOf = (ts, now) => isNum(ts) && isNum(now) ? fmt.ago(Math.max(0, now - ts)) : "–";

function stat(label, value, sub = "") {
  return h("div", { class: "ad-stat" },
    h("div", { class: "ad-stat-l" }, label),
    h("div", { class: "ad-stat-v num" }, value),
    sub ? h("div", { class: "ad-stat-s muted" }, sub) : null);
}
function kvRow(pairs) {
  const dl = h("dl", { class: "kv ad-kv" });
  for (const [k, v] of pairs) {
    if (v == null || v === "" || v === "–") continue;
    dl.append(h("dt", k), h("dd", { class: "num" }, v));
  }
  return dl;
}
function gauge(pct, color) {
  const v = isNum(pct) ? Math.max(0, Math.min(100, pct)) : 0;
  const bar = h("div", { class: "ad-gauge" },
    h("div", { class: "ad-gauge-fill", style: { width: `${v}%`, background: color || (v > 85 ? "var(--error)" : v > 65 ? "var(--warning)" : "var(--success)") } }));
  return bar;
}

// ------------------------------------------------------------------ zdroj dát
class Feed {
  constructor(onChange) {
    this.data = {}; this.errors = {}; this.loadedAt = null; this.busy = false;
    this.onChange = onChange; this.unmounted = false;
    this.qualityMinutes = 60; this.bwRange = "6h"; this.durableRange = "6h";
    this.sort = 0; this.direction = 1; this.metric = "net"; this.hidden = new Set();
    this.expanded = new Set();
  }
  async load() {
    if (this.busy || this.unmounted) return;
    this.busy = true;
    const minutes = this.qualityMinutes, range = this.bwRange;
    const jobs = [
      ["books", "/api/books"], ["ops", "/api/ops"], ["host", "/api/host"],
      ["servers", "/api/servers"],
      ["quality", `/api/quality/history?minutes=${this.qualityMinutes}`],
      ["bw", `/api/bandwidth?range=${this.bwRange}`],
    ];
    const settled = await Promise.allSettled(jobs.map(async ([key, path]) => [key, await api.get(path)]));
    if (this.unmounted) return;
    if (minutes !== this.qualityMinutes || range !== this.bwRange) {
      this.busy = false;
      return this.load();
    }
    let anyOk = false;
    settled.forEach((r, i) => {
      const key = jobs[i][0];
      if (r.status === "fulfilled") { this.data[key] = r.value[1]; delete this.errors[key]; anyOk = true; }
      else this.errors[key] = r.reason;
    });
    if (anyOk) this.loadedAt = Date.now() / 1000;
    this.busy = false;
    this.onChange();
  }
}

// ------------------------------------------------------------------ stránky
function headerBlock(ctx, feed, title, sub) {
  const meta = ctx.shared?.get?.()?.meta || null;
  const mode = meta?.mode === "mock" ? "Ukážkové dáta" : meta?.mode === "production" ? "Produkcia · archív/admin len čítanie" : meta?.mode === "upstream" ? "Produkcia · len čítanie" : "Dáta";
  const errCount = Object.keys(feed.errors).length;
  return h("div", { class: "ad-head" },
    h("div", null,
      h("h1", title),
      h("p", { class: "muted" }, sub)),
    h("div", { class: "ad-head-meta" },
      h("span", { class: `pill ${meta?.mode === "mock" ? "warn" : "ok"}` }, mode),
      feed.loadedAt ? h("span", { class: "muted num" }, `Načítané ${fmt.time(feed.loadedAt)}`) : null,
      errCount ? h("span", { class: "pill bad" }, `Chýbajú ${errCount} zdroje údajov`) : null,
      btn("Obnoviť", { icon: "refresh", cls: "ghost sm", onClick: () => feed.load() })));
}

function errorBanner(feed) {
  const keys = Object.keys(feed.errors);
  if (!keys.length) return null;
  const names = { books: "stávkovky", ops: "prevádzka", host: "host", servers: "servery", quality: "kvalita", bw: "prenosy" };
  const parts = keys.map((k) => `${names[k] || k} (${feed.errors[k]?.status ? `HTTP ${feed.errors[k].status}` : "sieť"})`);
  return h("div", { class: "banner bad ad-banner", role: "alert" },
    ico("warn", { size: 18 }),
    h("div", null,
      h("b", "Časť údajov sa nepodarilo načítať: "),
      String(parts.join(", ")),
      h("div", { class: "ad-banner-sub" }, "Zobrazujem posledné úspešne načítané hodnoty. Skúste Obnoviť.")));
}

// Studený štart bez jedinej odpovede: nie je čo zobraziť, ale nesmie to zostať na skeletonoch.
function coldStartError(feed) {
  return h("div", { class: "banner bad ad-banner", role: "alert" },
    ico("warn", { size: 18 }),
    h("div", null,
      h("b", "Údaje sa nepodarilo načítať: "),
      "žiadny zdroj nevrátil údaje.",
      h("div", { class: "ad-banner-sub" }, "Predchádzajúce hodnoty nie sú k dispozícii."),
      btn("Obnoviť", { icon: "refresh", cls: "ghost sm", onClick: () => feed.load() })));
}

function verdictCard(data) {
  const v = overallVerdict(data);
  const iconName = v.level === "ok" ? "check" : v.level === "warn" ? "warn" : "x";
  const reasons = [...v.problems.map((t) => ({ t, bad: true })), ...v.warnings.map((t) => ({ t, bad: false }))];
  return h("section", { class: `card ad-verdict ad-verdict-${v.level}` },
    h("div", { class: "ad-verdict-ic" }, ico(iconName, { size: 26 })),
    h("div", { class: "ad-verdict-body" },
      h("h2", v.level === "ok" ? "Všetko v poriadku" : v.level === "warn" ? "Pozor – niečo nie je v poriadku" : "Problém – produkcia nie je úplne zdravá"),
      reasons.length
        ? h("ul", { class: "ad-verdict-list" }, reasons.slice(0, 8).map((r) => h("li", { class: r.bad ? "neg" : "warn" }, r.t)))
        : h("p", { class: "muted" }, "Všetky sledované stávkovky a služby hlásia použiteľné dáta.")));
}

function bookCard(book, ops, qualityPoints) {
  let st = bookStatus(book);
  const q = normQuality(qualityOf(ops?.quality, book.bookmaker)) || lastQualityPoint(qualityPoints, book.key);
  // Použiteľný zdroj s extrémnou exspiräciou nie je „v poriadku“ – aspoň Pozor.
  st = downgraded(st, q);
  const reasons = bookReasons(book);
  const sparkVals = [];
  const pts = seriesFor(qualityPoints, book.key, "expired_pct");
  for (const [, v] of pts.slice(-30)) sparkVals.push(isNum(v) ? v : null);
  const mode = bookModes(ops, book)[0];
  const freshness = mode?.odds_freshness;
  const seriesRow = book.sources?.[0];
  return h("article", { class: `card ad-book ad-book-${st.level}` },
    h("div", { class: "ad-book-top" },
      bookBadge(book.key || book.bookmaker, { size: "md" }),
      h("span", { class: "ad-book-state" }, dot(st.level), stPill(st.level))),
    reasons.length ? h("div", { class: "ad-book-reason warn" }, reasons[0]) : null,
    h("div", { class: "ad-book-stats" },
      stat("Zápasov", fmt.num(book.fixtures)),
      stat("Vek výberov p50", isNum(q?.p50) ? fmt.age(q.p50) : "–"),
      stat("Vek výberov p95", isNum(q?.p95) ? fmt.age(q.p95) : "–"),
      stat("Expirované", isNum(q?.expired_pct) ? fmt.pct(q.expired_pct, 1) : "–"),
      stat("Požiadavky", isNum(q?.observed_rps) && q.observed_rps > 0 ? `${num(q.observed_rps, 2)} req/s` : "–",
        isNum(q?.current_rps) ? `limit ${num(q.current_rps, 2)}` : "")),
    h("div", { class: "ad-book-spark" },
      h("span", { class: "muted" }, "% expirovaných – posledné body"),
      sparkVals.some(isNum) ? sparkline(sparkVals, { width: 160, height: 34, color: bookInfo(book.key).accent }) : h("span", { class: "muted" }, "bez série")),
    freshness ? h("div", { class: "ad-book-foot muted" },
      `Trhy: ${fmt.num(book.coverage?.markets ?? mode?.markets)} · čerstvé <30 s: ${fmt.num(freshness.age_lt_30)} · expirované: ${fmt.num(freshness.expired)}`) : null,
    seriesRow?.endpoint ? h("div", { class: "ad-book-foot muted" }, `Endpoint ${seriesRow.endpoint}`) : null);
}

function svcMini(ops, name) {
  const o = (ops?.ops || []).find((x) => x.name === name);
  if (!o) return h("div", { class: "ad-svc" }, h("b", name), h("span", { class: "muted" }, "bez údajov"));
  const ok = o.reachable === true;
  const now = ops?.now;
  return h("div", { class: "ad-svc" },
    h("span", { class: "ad-svc-name" }, dot(ok ? "ok" : "bad"), h("b", name)),
    h("span", { class: `pill ${ok ? "ok" : "bad"}` }, ok ? "Dostupná" : "Nedostupná"),
    h("span", { class: "muted num" }, o.last_ok ? `posledný kontakt ${agoOf(o.last_ok, now)}` : ""),
    o.error ? h("span", { class: "neg" }, String(o.error).slice(0, 120)) : null);
}

function pagePrehlad(ctx, feed) {
  const d = feed.data;
  const books = Array.isArray(d.books?.books) ? d.books.books : [];
  const ordered = [...books].sort((a, b) => BOOK_ORDER.indexOf(bKey(a.bookmaker)) - BOOK_ORDER.indexOf(bKey(b.bookmaker)));
  const hinfo = hostInfo(d.host);
  const res = resourceSeries(d.quality?.points || [], "cpu_pct");
  const memPts = resourceSeries(d.quality?.points || [], "memory_mb");
  const cpuNow = res.length ? res[res.length - 1][1] : null;
  const host = hinfo;
  const memUsedPct = host.mem_used_pct;
  const el = h("div", { class: "ad-page" },
    headerBlock(ctx, feed, "Prehľad", "Celkový stav produkcie, šesť stávkoviek a hostiteľský stroj."),
    errorBanner(feed),
    verdictCard(d),
    h("div", { class: "ad-grid-books" }, ordered.length ? ordered.map((b) => bookCard(b, d.ops, d.quality?.points || [])) : emptyState("Zatiaľ bez stávkoviek", "Údaje o stávkovkách sa nepodarilo načítať.", "ticket")),
    h("div", { class: "ad-grid-2" },
      h("section", { class: "card card-pad" },
        h("h3", "Služby"), h("p", { class: "sub" }, "Gateway, Fortuna a Tipos kolektory"),
        h("div", { class: "ad-svc-list" }, svcMini(d.ops, "gateway"), svcMini(d.ops, "fortuna"), svcMini(d.ops, "tipos"))),
      h("section", { class: "card card-pad" },
        h("h3", "Hostiteľský stroj"),
        h("p", { class: "sub" }, host.hostname ? `${host.hostname} · ${host.cpu_count ?? "–"} jadier` : "Údaje hosta nie sú dostupné"),
        h("div", { class: "ad-host-row" },
          stat("CPU", cpuNow != null ? `${num(cpuNow, 1)} %` : "–", host.load.length ? `load ${host.load.map((x) => num(x, 2)).join(" · ")}` : ""),
          gauge(cpuNow)),
        h("div", { class: "ad-host-row" },
          stat("RAM", isNum(memUsedPct) ? `${num(memUsedPct, 1)} %` : "–", `${kb(host.mem_available_mb)} voľných z ${kb(host.mem_total_mb)}`),
          gauge(memUsedPct)),
        res.length ? h("div", { class: "ad-chartbox" }, lineChart([
          { name: "CPU %", color: "var(--c1)", points: res },
          { name: "RAM MB", color: "var(--c4)", points: memPts.map(([t, v]) => [t, v / 1024]) },
        ], { height: 150, yFmt: (v) => `${num(v, 0)}`, xFmt: (t) => fmt.time(t), label: "CPU a RAM hosta" })) : null,
        host.alerts.length ? h("div", { class: "banner warn ad-inline-banner" }, ico("warn", { size: 16 }), h("span", host.alerts.join(" · "))) : null,
        host.error ? h("div", { class: "banner bad ad-inline-banner" }, ico("x", { size: 16 }), h("span", host.error)) : null)));
  return el;
}

function chartCard(title, sub, chartEl) {
  return h("section", { class: "card card-pad ad-chart-card" },
    h("h3", title), sub ? h("p", { class: "sub" }, sub) : null,
    h("div", { class: "ad-chartbox" }, chartEl));
}

function pagePrevadzka(ctx, feed) {
  const d = feed.data;
  const hinfo = hostInfo(d.host);
  const units = unitRows(d.host);
  const alerts = hinfo.alerts;
  const rates = rateRows(d.ops);
  const ing = ingestionRows(d.ops);
  const points = d.quality?.points || [];
  const cpuSeries = resourceSeries(points, "cpu_pct");
  const memSeries = resourceSeries(points, "memory_mb").map(([t, v]) => [t, v / 1024]);
  const changesSeries = BOOK_ORDER.map((k) => ({ name: bookInfo(k).name, color: COL[k], points: seriesFor(points, k, "changes") }))
    .filter((s) => s.points.some(([, v]) => isNum(v)));
  const rpsSeries = BOOK_ORDER.map((k) => ({ name: bookInfo(k).name, color: COL[k], points: seriesFor(points, k, "observed_rps") }))
    .filter((s) => s.points.some(([, v]) => isNum(v)));
  const bw = bandwidthBooks(d.bw);
  const totalBytes = bw.reduce((a, b) => a + (b.bytes_mb || 0), 0);
  const totalReq = bw.reduce((a, b) => a + (b.requests || 0), 0);
  const failedCollectors = collectorRows(d.ops).filter((c) => !c.reachable || /fail|blocked|denied/i.test(`${c.state || ""} ${c.reason || ""} ${c.error || ""}`));
  const bars = bw.map((b) => ({ label: bookInfo(b.key || b.bookmaker).name, value: b.bytes_mb ?? 0, color: COL[b.key] || "var(--c1)" }));
  // Trvalá RAM história (durable storage monitora) – headroom nad guard prahom
  const durable = durableMemoryInfo(d.host);
  const durableRange = feed.durableRange || "6h";
  const durableAvail = durableAvailableSeries(durable.ranges, durableRange);
  const durableNames = durableUnitNames(durable.ranges, durableRange);
  const DURABLE_COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"];
  const durableUnitSeriesList = durableNames.slice(0, 6).map((name, i) => ({
    name: name.replace(/^surebet-server-/, "").replace(/\.service$/, ""),
    color: DURABLE_COLORS[i % DURABLE_COLORS.length],
    points: durableUnitSeries(durable.ranges, durableRange, name),
  })).filter((s) => s.points.length > 0);
  const reserveInfo = reserveLabel(durable.reserve);
  const RANGE_LABELS = { "1h": "1 h", "6h": "6 h", "24h": "24 h" };

  const unitRowsEls = units.map((u) => {
    const bad = u.active === "failed";
    return h("div", { class: "ad-unit" },
      h("div", { class: "ad-unit-name" }, dot(bad ? "bad" : u.active === "active" ? "ok" : "warn"), h("b", u.label), h("span", { class: "muted" }, unitStateLabel(u))),
      h("div", { class: "ad-unit-meta num" },
        isNum(u.restarts) ? stat("Reštarty", fmt.num(u.restarts)) : null,
        isNum(u.memory_mb) ? stat("Pamäť", kb(u.memory_mb), isNum(u.memory_peak_mb) ? `max ${kb(u.memory_peak_mb)}` : "") : null,
        isNum(u.cpu_pct) ? stat("CPU", `${num(u.cpu_pct, 1)} %`) : null),
      u.since ? h("div", { class: "muted" }, `od ${formatSince(u.since)}`) : null);
  });

  return h("div", { class: "ad-page" },
    headerBlock(ctx, feed, "Prevádzka", "Služby, host, aktivita ingestie a prenos dát."),
    errorBanner(feed),
    alerts.length ? h("div", { class: "banner warn" }, ico("warn", { size: 18 }), h("span", alerts.join(" · "))) : null,
    h("div", { class: "ad-grid-2" },
      h("section", { class: "card card-pad" },
        h("h3", "Služby na hostovi"),
        h("p", { class: "sub" }, "surebet-server-* – stav, reštarty, pamäť a CPU"),
        units.length ? h("div", { class: "ad-units" }, ...unitRowsEls) : emptyState("Bez služieb", "Monitor hosta nevrátil jednotky.", "server")),
      h("section", { class: "card card-pad" },
        h("h3", "Host"),
        kvRow([
          ["Názov hostiteľa", hinfo.hostname || "–"],
          ["Jadrá CPU", hinfo.cpu_count != null ? fmt.num(hinfo.cpu_count) : "–"],
          ["Load (1/5/15 min)", hinfo.load.length ? hinfo.load.map((v) => num(v, 2)).join(" · ") : "–"],
          ["RAM voľná / celkom", `${kb(hinfo.mem_available_mb)} / ${kb(hinfo.mem_total_mb)}`],
          ["Swap použitý", kb(hinfo.swap_used_mb)],
          ["Posledný vzorok", hinfo.at ? `${fmt.dateTime(hinfo.at)}` : "–"],
        ]),
        hinfo.disks.length ? h("div", { class: "ad-disks" }, hinfo.disks.map((dk) =>
          h("div", { class: "ad-disk" },
            h("div", null, h("b", dk.path || "disk"), h("span", { class: "muted num" }, ` ${kb(dk.free_mb)} voľných z ${kb(dk.total_mb)} (${num(dk.used_pct, 1)} % použitých)`)),
            gauge(dk.used_pct)))) : null,
        failedCollectors.length ? h("div", { class: "ad-fails" },
          h("h4", "Zlyhania kolektorov"), failedCollectors.map((c) =>
            h("div", { class: "ad-fail-row" }, dot("bad"), h("b", c.bookmaker || c.site || c.name), h("span", { class: "muted" }, c.reason || c.error || c.state || "")))) : null)),
    h("div", { class: "ad-grid-2" },
      chartCard("Aktivita ingestie – zmeny kurzov za minútu", "Počet zmien cien podľa stávkovky (quality história).",
        changesSeries.length ? lineChart(changesSeries, { height: 220, yFmt: (v) => fmt.num(v), xFmt: (t) => fmt.time(t), zero: true, label: "Zmeny kurzov" }) : emptyState("Bez údajov", "Séria zmien nie je dostupná.", "activity")),
      chartCard("Požiadavky za sekundu", "Skutočne pozorovaný tok na stávkovku.",
        rpsSeries.length ? lineChart(rpsSeries, { height: 220, yFmt: (v) => num(v, 2), xFmt: (t) => fmt.time(t), zero: true, label: "Požiadavky za sekundu" }) : emptyState("Bez údajov", "Séria požiadaviek nie je dostupná.", "activity"))),
    h("div", { class: "ad-grid-2" },
      chartCard("Záťaž hosta – CPU a RAM", "Posledné vzorky z quality histórie.",
        cpuSeries.length ? lineChart([
          { name: "CPU %", color: "var(--c1)", points: cpuSeries },
          { name: "RAM GB", color: "var(--c4)", points: memSeries },
        ], { height: 200, yFmt: (v) => num(v, 0), xFmt: (t) => fmt.time(t), label: "CPU a RAM" }) : emptyState("Bez údajov", "História hosta nie je dostupná.", "server")),
      h("section", { class: "card card-pad" },
        h("h3", "Prenos dát podľa stávkovky"),
        h("p", { class: "sub" }, `Rozsah ${d.bw?.range || "6h"} · spolu ${num(totalBytes, 1)} MB · ${fmt.num(totalReq)} požiadaviek`),
        bars.some((b) => b.value > 0) ? barChart(bars, { height: 200, yFmt: (v) => `${num(v, 0)} MB`, label: "Prenos dát" })
          : emptyState("Bez prenosu", "V tomto rozsahu neprešli žiadne dáta.", "swap"))),
    durable.available ? h("section", { class: "card card-pad" },
      h("div", { class: "ad-quality-bar" },
        h("h3", { style: { margin: 0 } }, "História RAM"),
        h("div", { class: "ad-ranges", role: "group", "aria-label": "Rozsah RAM histórie" },
          [["1h", "1 h"], ["6h", "6 h"], ["24h", "24 h"]].map(([key, label]) =>
            h("button", {
              type: "button", class: `chip ${durableRange === key ? "on" : ""}`,
              onclick: () => { feed.durableRange = key; feed.onChange(); },
            }, label))),
        reserveInfo ? stPill(reserveInfo.level) : null),
      h("p", { class: "sub" },
        durable.reserve && isNum(durable.reserve.headroom_mb)
          ? `Rezerva do zastavenia zberu ${kb(durable.reserve.headroom_mb)} · voľných ${kb(durable.reserve.available_mb)} (prah ${kb(durable.reserve.baseline_mb)})${durable.reserve.trend === "falling" ? " · klesá" : durable.reserve.trend === "rising" ? " · stúpa" : ""}${durable.reserve.stale ? " · staré dáta" : ""}`
          : durable.oldest_at
            ? `Dáta od ${fmt.dateTime(durable.oldest_at)} · rozsah ${RANGE_LABELS[durableRange] || durableRange}`
            : "Zatiaľ bez historických dát."),
      durable.growth.length ? h("div", { class: "banner warn ad-inline-banner" },
        ico("warn", { size: 16 }),
        h("span", durable.growth.map((g) =>
          `${g.unit}: rast ${kb(g.from_mb)} → ${kb(g.to_mb)}`).join(" · "))) : null,
      (durableAvail.length || durableUnitSeriesList.length) ? h("div", { class: "ad-chartbox" },
        lineChart([
          ...(durableAvail.length ? [{ name: "Voľná RAM", color: "var(--success)", points: durableAvail }] : []),
          ...durableUnitSeriesList,
        ], { height: 200, yFmt: (v) => kb(v), xFmt: (t) => fmt.time(t), label: `RAM – ${RANGE_LABELS[durableRange] || durableRange}` }))
        : emptyState("Bez údajov", "Pre tento rozsah nie sú dáta.", "server")) : null,
    h("section", { class: "card card-pad" },
      h("h3", "Ingestia na zdroj"),
      ing.length ? h("div", { class: "ad-ing-list" }, ing.map((r) =>
        h("div", { class: "ad-ing-row" },
          bookBadge(r.bookmaker || r.id, { size: "sm" }),
          h("span", { class: "muted" }, r.source || ""),
          h("span", { class: "num" }, `${fmt.num(r.fixtures)} zápasov · ${fmt.num(r.markets)} trhov`),
          r.rejected_batches ? h("span", { class: "pill warn" }, `${fmt.num(r.rejected_batches)} odmietnutých dávok`) : h("span", { class: "pill ok" }, "bez odmietnutí"),
          isNum(r.last_batch) ? h("span", { class: "muted num" }, `posledná dávka ${agoOf(r.last_batch, d.ops?.now)}`) : null))) : emptyState("Bez ingestie", "Ops nevrátilo per_source ingestiu.", "database"),
      h("div", { class: "ad-rates" },
        h("h4", "Rýchlosti kolektorov"),
        rates.length ? h("div", { class: "ad-rate-list" }, rates.map((r) =>
          h("div", { class: "ad-rate-row" },
            bookBadge(r.bookmaker, { size: "sm" }),
            h("span", { class: "num" }, isNum(r.observed_rps) ? `${num(r.observed_rps, 2)} req/s` : "– req/s"),
            h("span", { class: "muted num" }, isNum(r.current_rps) ? `limit ${num(r.current_rps, 2)}` : ""),
            r.transport ? h("span", { class: "muted" }, r.transport) : null))) : h("p", { class: "muted" }, "Bez rate údajov."))));
}

function detailSection(title, el, open = false) {
  const det = h("details", { class: "ad-details", open },
    h("summary", title), h("div", { class: "ad-details-body" }, el));
  return det;
}

function downgraded(st, q) {
  return st.level === "ok" && isNum(q?.expired_pct) && q.expired_pct > 50
    ? { level: "warn", label: "Obmedzená" } : st;
}

function pageStavkovky(ctx, feed) {
  const d = feed.data;
  const books = Array.isArray(d.books?.books) ? d.books.books : [];
  const ordered = [...books].sort((a, b) => BOOK_ORDER.indexOf(bKey(a.bookmaker)) - BOOK_ORDER.indexOf(bKey(b.bookmaker)));
  const bwByKey = Object.fromEntries(bandwidthBooks(d.bw).map((b) => [b.key || b.bookmaker, b]));
  const rates = Object.fromEntries(rateRows(d.ops).map((r) => [r.key || r.bookmaker, r]));
  const cards = ordered.map((book) => {
    const st = downgraded(bookStatus(book),
      normQuality(qualityOf(d.ops?.quality, book.bookmaker)) || lastQualityPoint(d.quality?.points || [], book.key));
    const q = normQuality(qualityOf(d.ops?.quality, book.bookmaker)) || lastQualityPoint(d.quality?.points || [], book.key);
    const reasons = bookReasons(book);
    const modes = bookModes(d.ops, book);
    const mode = modes[0];
    const fresh = mode?.odds_freshness;
    const cov = book.coverage || {};
    const bw = bwByKey[book.key || book.bookmaker];
    const rate = rates[book.key || book.bookmaker];
    const src0 = book.sources?.[0];
    const tech = kvRow([
      ["Endpoint", src0?.endpoint || book.endpoint || "–"],
      ["Zdroj", src0?.source || "–"],
      ["Druh", src0?.kind || "–"],
      ["Natívny režim", src0?.native || "–"],
      ["Vek zdroja", isNum(src0?.age) ? `${num(src0.age, 2)} s` : "–"],
      ["Sekvencia feedu", book.feed?.seq != null ? fmt.num(book.feed.seq) : "–"],
      ["Epocha feedu", book.feed?.epoch || "–"],
      ["Dostupný", src0 ? (src0.available ? "áno" : "nie") : "–"],
      ["Použiteľný", book.usable ? "áno" : "nie"],
      ["Režimy", modes.map((m) => m.id).join(", ") || "–"],
    ]);
    return h("article", { class: `card ad-detail-card ad-book-${st.level}` },
      h("div", { class: "ad-detail-head" },
        bookBadge(book.key || book.bookmaker, { size: "lg" }),
        h("div", null,
          h("h3", book.bookmaker),
          h("div", { class: "muted" }, [book.site && /[./]/.test(String(book.site)) ? `Stránka ${book.site}` : "", book.enabled === false ? "Vypnutá" : "Zapnutá"].filter(Boolean).join(" · ")))),
      h("div", { class: "ad-detail-state" }, dot(st.level), stPill(st.level),
        h("span", { class: "muted" }, book.state === "ok" ? "Zdroj hlási v poriadku." : book.state === "degraded" ? "Zdroj je obmedzený." : book.state === "stopped" ? "Zdroj je zastavený." : String(book.state || ""))),
      reasons.length ? h("div", { class: "banner warn ad-inline-banner" }, ico("warn", { size: 16 }), h("span", reasons.join(" · "))) : null,
      h("div", { class: "ad-book-stats" },
        stat("Zápasov", fmt.num(book.fixtures)),
        stat("Trhov", fmt.num(cov.markets || mode?.markets)),
        stat("Vek výberov p50 / p95", `${isNum(q?.p50) ? fmt.age(q.p50) : "–"} / ${isNum(q?.p95) ? fmt.age(q.p95) : "–"}`),
        stat("Expirované", isNum(q?.expired_pct) ? fmt.pct(q.expired_pct, 1) : "–"),
        stat("Požiadavky", isNum(rate?.observed_rps ?? q?.observed_rps) && (rate?.observed_rps ?? q.observed_rps) > 0 ? `${num(rate?.observed_rps ?? q.observed_rps, 2)} req/s` : "–"),
        stat("Prenos", bw ? `${num(bw.bytes_mb, 1)} MB` : "–", bw?.requests != null ? `${fmt.num(bw.requests)} požiadaviek` : "")),
      fresh ? h("div", { class: "ad-fresh-bands muted" },
        `Kurzy podľa veku: <30 s ${fmt.num(fresh.age_lt_30)} · <120 s ${fmt.num(fresh.age_lt_120)} · <600 s ${fmt.num(fresh.age_lt_600)} · ≥600 s ${fmt.num(fresh.age_gte_600)} · expirované ${fmt.num(fresh.expired)}`) : null,
      modes.length ? h("div", { class: "ad-modes" }, h("h4", "Zdroje a režimy"),
        h("div", { class: "ad-modes-list" }, modes.map((m) => {
          const usable = m.usable === true;
          return h("div", { class: "ad-mode-row" },
            h("b", m.id || "?"),
            h("span", { class: `pill ${usable ? "ok" : m.usable === false ? "bad" : ""}` }, usable ? "použiteľný" : m.usable === false ? "nepoužiteľný" : "bez stavu"),
            isNum(m.fixtures) ? h("span", { class: "muted num" }, `${fmt.num(m.fixtures)} zápasov`) : null,
            (m.reasons?.length ? h("span", { class: "warn" }, m.reasons.join(" · ")) : null));
        }))) : h("p", { class: "muted" }, "Bez detailu zdrojov."),
      detailSection("Technické detaily", tech));
  });
  return h("div", { class: "ad-page" },
    headerBlock(ctx, feed, "Stávkovky", "Detail každej stávkovky – stav, zdroje, pokrytie a dôvody nepoužiteľnosti."),
    errorBanner(feed),
    cards.length ? h("div", { class: "ad-grid-detail" }, ...cards) : emptyState("Zatiaľ bez stávkoviek", "Údaje o stávkovkách sa nepodarilo načítať.", "ticket"));
}

function pageKvalita(ctx, feed) {
  const d = feed.data;
  const points = d.quality?.points || [];
  const ranges = [[15, "15 min"], [60, "1 h"], [360, "6 h"], [1440, "24 h"]];
  const picker = h("div", { class: "ad-ranges", role: "group", "aria-label": "Rozsah histórie" },
    ranges.map(([m, label]) => h("button", {
      type: "button", class: `chip ${feed.qualityMinutes === m ? "on" : ""}`,
      onclick: () => { feed.qualityMinutes = m; delete d.quality; feed.onChange(); feed.load(); },
    }, label)));
  const last = points.length ? points[points.length - 1] : null;
  const rows = last?.rows || [];
  const bookBy = Object.fromEntries((Array.isArray(d.books?.books) ? d.books.books : []).map((b) => [bKey(b.bookmaker), b]));
  const cards = BOOK_ORDER.map((key) => {
    const row = rows.find((r) => bKey(r.bookmaker) === key);
    const expiredSeries = seriesFor(points, key, "expired_pct");
    const effExpired = row?.expired_pct;
    const bookLevel = bookBy[key] ? bookStatus(bookBy[key]).level : "unknown";
    const info = bookInfo(key);
    return h("section", { class: "card card-pad ad-qcard" },
      h("div", { class: "ad-qcard-head" },
        bookBadge(key, { size: "md" }),
        stPill(effExpired == null ? bookLevel : effExpired > 25 ? "bad" : effExpired > 8 ? "warn" : "ok")),
      h("div", { class: "ad-book-stats" },
        stat("p50", isNum(row?.p50) ? fmt.age(row.p50) : "–"),
        stat("p95", isNum(row?.p95) ? fmt.age(row.p95) : "–"),
        stat("Expirované", isNum(effExpired) ? fmt.pct(effExpired, 1) : "–"),
        stat("Kompletné", isNum(row?.complete_pct) ? fmt.pct(row.complete_pct, 1) : "–"),
        stat("Zmeny/min", isNum(row?.changes) ? fmt.num(row.changes) : "–"),
        stat("Po meškaní", isNum(row?.overdue) ? fmt.num(row.overdue) : "–")),
      expiredSeries.some(([, v]) => isNum(v))
        ? h("div", { class: "ad-chartbox" }, lineChart([
          { name: "% expirovaných", color: info.accent, points: expiredSeries, gapLimit: d.quality.step_sec * 1.5 },
        ], { height: 150, yFmt: (v) => `${num(v, 1)} %`, xFmt: fmt.time, zero: true, label: `% expirovaných – ${info.name}` }))
        : h("p", { class: "muted" }, "Bez série – zdroj nevykazuje použiteľné dáta."));
  });
  return h("div", { class: "ad-page" },
    headerBlock(ctx, feed, "Kvalita", "Čerstvosť a expirácia kurzov v čase podľa stávkovky."),
    errorBanner(feed),
    qualityTable(feed),
    h("div", { class: "ad-quality-bar" }, picker,
      h("span", { class: "muted num" }, points.length ? `${points.length} bodov · krok ${fmt.num(d.quality?.step_sec)} s` : "bez bodov")),
    h("div", { class: "ad-grid-q" }, ...cards),
    qualityTrends(feed),
    bandwidthDetail(feed));
}

function jsonBlock(title, data, note = "") {
  const text = diagText(title, data);
  const pre = h("pre", { class: "ad-json" }, text.split("\n").slice(1).join("\n") || "null");
  return h("div", { class: "ad-json-block" },
    h("div", { class: "ad-json-head" },
      h("b", title),
      note ? h("span", { class: "muted" }, note) : null,
      btn("Kopírovať", { icon: "copy", cls: "ghost sm", onClick: async () => {
        try { await navigator.clipboard.writeText(text); toast("Skopírované", "ok"); }
        catch { toast("Kopírovanie nepodporované", "warn"); }
      }})),
    h("div", { class: "ad-json-scroll" }, pre));
}

async function pageDiagnostika(ctx, feed) {
  const live = ctx.operator || ["upstream", "production"].includes(ctx.shared?.get?.()?.meta?.mode);
  const d = feed.data;
  let reviewEl;
  try {
    const review = await api.get(live ? "/api/review/queue" : "/api/app/review");
    const items = live ? review?.proposals : review?.items;
    if (!Array.isArray(items)) throw new Error("review_queue_unavailable");
    reviewEl = h("div", null,
      live && review.stats ? h("p", { class: "sub" },
        `Na kontrolu: ${fmt.num(review.stats.pending)} · Archív po začiatku: ${fmt.num(review.stats.archived)} · Bez času: ${fmt.num(review.stats.undated)}`) : null,
      items.length ? h("div", { class: "ad-review-list" }, items.slice(0, 50).map((it) =>
        h("div", { class: "ad-review-row" },
          h("b", live ? `${it.bookmaker} · ${it.category}` : it.label || it.id || "?"),
          h("span", { class: "muted" }, [it.sport, live ? it.competition : it.home && it.away ? `${it.home} – ${it.away}` : "", it.reason].filter(Boolean).join(" · ")),
          h("span", { class: "muted num" }, isNum(live ? it.created_at : it.ts) ? fmt.dateTime(live ? it.created_at : it.ts) : ""),
          h("span", { class: "muted" }, live ? it.status : `${(it.legs || []).length} nohy`)))) : h("p", { class: "muted" }, "Review Queue je prázdna."));
  } catch {
    reviewEl = h("p", { class: "muted" }, "Review Queue nie je dostupná.");
  }
  const sections = [
    ["Súhrn prevádzky (ops)", { now: d.ops?.now, ops: d.ops?.ops, collectors: collectorRows(d.ops), conflicts: d.ops?.conflicts, rates: rateRows(d.ops) }],
    ["Stavy stávkoviek (ops)", d.ops?.bookmaker_states],
    ["Režimy (ops.modes)", d.ops?.modes],
    ["Ingestia (ops.ingestion)", d.ops?.ingestion],
    ["Kvalita – posledné riadky", d.ops?.quality?.rows],
    ["Servery", d.servers],
    ["Knihy (books)", d.books],
  ];
  return h("div", { class: "ad-page" },
    headerBlock(ctx, feed, "Diagnostika", "Surové stavy pre odborný pohľad. Normálna prevádzka ich nepotrebuje."),
    errorBanner(feed),
    ctx.operator ? h("a", { href: "#/admin/review" }, "Review Queue · export a import XLSX") : h("section", { class: "card card-pad" },
      h("h3", "Pôvodné rozhranie Inspectora"),
      h("p", { class: "muted" }, "Na export a import XLSX otvorte stránku Review v pôvodnom Inspectore cez svoje obvyklé pripojenie. Tento náhľad import nesprostredkuje.")),
    h("section", { class: "card card-pad" },
      h("h3", "Review Queue"), h("p", { class: "sub" }, live ? "Návrhy na kontrolu identity zápasov, klasifikácie trhov a podozrivých kurzov." : "Príležitosti označené ako „Toto nie je arbitráž“."),
      reviewEl),
    h("div", { class: "ad-diag-list" },
      sections.map(([title, data]) => detailSection(title, jsonBlock(title, data)))));
}

// ------------------------------------------------------------------ mount
export async function mount(root, ctx) {
  root.replaceChildren();
  const wrap = h("div", { class: "ad-shell" });
  const nav = h("nav", { class: "ad-nav", "aria-label": "Administrácia" });
  const body = h("div", { class: "ad-body" });
  wrap.append(nav, body);
  root.append(wrap);

  let feed = null;
  let timer = null;
  let unmounted = false;

  function renderNav() {
    const page = ctx.route?.page || "prehlad";
    clear(nav);
    nav.append(h("div", { class: "ad-nav-title" }, "Administrácia"));
    const pages = ctx.operator ? [...PAGES, ["review", "Review Queue", "list"], ["proxy", "Proxy", "gear"],
      ["zber", "Ovládanie zberu", "server"], ["porovnanie", "Porovnanie A/B", "chart"]] : PAGES;
    for (const [id, label, ic] of pages) {
      nav.append(h("a", { href: `#/admin/${id}`, class: page === id ? "on" : "", "aria-current": page === id ? "page" : null }, ico(ic, { size: 17 }), label));
    }

  }

  function renderBody() {
    if (unmounted) return;
    const page = ctx.route?.page || "prehlad";
    clear(body);
    if (!feed.data.books && !feed.data.ops && !feed.loadedAt) {
      // Bez dát: skeleton len kým nič neprišlo, po dokončenom úplnom zlyhaní upozornenie.
      const failed = Object.keys(feed.errors).length > 0;
      body.append(h("div", { class: "ad-page" },
        h("h1", "Administrácia"),
        failed ? coldStartError(feed) : skeleton(4)));
      return;
    }
    try {
      if (page === "prevadzka") body.append(pagePrevadzka(ctx, feed));
      else if (page === "stavkovky") body.append(pageStavkovky(ctx, feed));
      else if (page === "kvalita") body.append(pageKvalita(ctx, feed));
      else if (page === "diagnostika") {
        body.append(h("div", { class: "ad-page" }, h("p", { class: "muted" }, "Načítavam diagnostiku…")));
        pageDiagnostika(ctx, feed).then((el) => { if (!unmounted) render(body, el); });
      } else body.append(pagePrehlad(ctx, feed));
    } catch (e) {
      console.error(e);
      body.append(emptyState("Stránku sa nepodarilo zobraziť", String(e?.message || e), "warn"));
    }
  }

  renderNav();
  if (ctx.operator && ctx.route?.page === "review") {
    const host = h("section", { class: "ad-page" });
    body.append(host);
    await loadReview();
    return { unmount: window.mountReviewView(host) };
  }
  if (ctx.operator && ctx.route?.page === "proxy") {
    const { mountOperatorProxy } = await import("./operator_proxy.js");
    return { unmount: mountOperatorProxy(body, { operator: true }) };
  }
  if (ctx.operator && ctx.route?.page === "zber") {
    const { mountOperatorCollection } = await import("./operator_collection.js");
    return { unmount: mountOperatorCollection(body, { operator: true }) };
  }
  if (ctx.operator && ctx.route?.page === "porovnanie") {
    const { mountOperatorArb } = await import("./operator_arb.js");
    return { unmount: mountOperatorArb(body, { operator: true }) };
  }
  if (ctx.route?.page === "katalog") {
    const { mountCatalogue } = await import("./catalogue.js");
    return { unmount: mountCatalogue(body, { operator: ctx.operator }) };
  }
  if (ctx.route?.page === "kanal") return mountFeedBrowser(body, { operator: ctx.operator });
  feed = new Feed(() => { if (!unmounted) { renderNav(); renderBody(); } });
  renderBody();
  feed.load();
  timer = setInterval(() => { if (!unmounted) feed.load(); }, 30_000);

  return {
    unmount() {
      unmounted = true;
      if (feed) feed.unmounted = true;
      clearInterval(timer);
    },
  };
}
