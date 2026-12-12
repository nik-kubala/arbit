import { h, fmt, isNum } from "./core.js";
import { lineChart } from "./charts.js";
import { bandwidthBooks, bandwidthSeries } from "./admin_model.js";

const color = i => `var(--c${i % 6 + 1})`;
const note = text => h("p", { class: "muted" }, text);
const card = (title, ...children) => h("section", { class: "card card-pad", style: { minWidth: "0" } }, h("h3", title), ...children);
const table = (heads, rows) => h("div", { style: { overflowX: "auto" } }, h("table", { class: "tbl compact" },
  h("thead", h("tr", heads.map(x => h("th", x)))),
  h("tbody", rows.map(row => h("tr", row.map(v => h("td", null, v ?? "–")))))));

function detail(feed, label, content) {
  const el = h("details", { class: "ad-details", open: feed.expanded.has(label) },
    h("summary", label), h("div", { class: "ad-details-body" }, content));
  el.ontoggle = () => {
    if (!el.isConnected) return;
    if (el.open) feed.expanded.add(label); else feed.expanded.delete(label);
  };
  return el;
}
const raw = data => h("div", { class: "ad-json-scroll" }, h("pre", { class: "ad-json" }, JSON.stringify(data, null, 2)));
const cols = [
  ["Stávkovka", r => r.bookmaker], ["Zdroj", r => r.source], ["Fáza", r => r.mode], ["Stav", r => r.state],
  ["Tempo /s", r => r.rate?.current_rps], ["Pokrytie %", r => r.coverage?.complete_pct],
  ["Vek výberov p95 (s)", r => r.freshness?.selection?.p95],
  ["Zmeny/min", r => r.throughput?.[1]?.price], ["Výbery/pož.", r => r.efficiency?.selections_per_request],
];

export function qualityTable(feed) {
  const ops = feed.data.ops, q = ops?.quality;
  const rows = [...(q?.rows || [])];
  const get = cols[feed.sort][1];
  rows.sort((a, b) => {
    const x = get(a), y = get(b);
    if (x == null || y == null) return Number(x == null) - Number(y == null);
    return feed.direction * (isNum(x) ? x - y : String(x).localeCompare(String(y), "sk"));
  });
  const heads = cols.map(([name], i) => h("button", { type: "button", class: "btn ghost sm", onclick: () => {
    feed.direction = feed.sort === i ? -feed.direction : i < 4 ? 1 : -1;
    feed.sort = i;
    feed.onChange();
  } }, name, feed.sort === i ? (feed.direction > 0 ? " ↑" : " ↓") : ""));
  return card("Zdroje a prostredie", note(`Stav k ${fmt.dateTime(q?.at)} · tempo nastavené / merané`),
    rows.length ? table(heads, rows.map(r => [r.bookmaker, r.source, r.mode,
      [r.state, r.stale ? "neaktuálne" : "", r.reason].filter(Boolean).join(" · "),
      `${fmt.dec(r.rate?.current_rps)} / ${fmt.dec(r.rate?.observed_rps)}`,
      ...cols.slice(5).map(([, value]) => fmt.dec(value(r)))])) : note("Zdroje nehlásia kvalitu."),
    rows.map(r => detail(feed, `${r.bookmaker} / ${r.source} · ${r.mode}`, [
      table(["Vek (s)", "p50", "p90", "p95", "p99", "Max", "Čerstvé", "Expirované", "Bez času"],
        [["selection", "Výbery"], ["market", "Trhy"], ["fixture", "Zápasy"]].map(([key, name]) => {
          const f = r.freshness?.[key];
          return [name, ...["p50", "p90", "p95", "p99", "max"].map(k => fmt.dec(f?.[k])),
            ...["fresh", "expired", "unknown"].map(k => fmt.num(f?.[k]))];
        })),
      note("Tempo, zmeny limitov, pokrytie, vekové pásma, priepustnosť za 1/5/60 min a efektivita"),
      raw({ ...r, ingestion: ops.ingestion?.per_source?.[`${r.bookmaker}/${r.source}`] }),
    ])), detail(feed, "Hostiteľ, služby a zápis histórie", raw(q?.resources ?? feed.data.host)));
}

const metrics = [
  ["expired_pct", "Expirované výbery (%)"], ["p95", "Vek výberov p95 (s)"],
  ["observed_rps", "Merané požiadavky/s"], ["current_rps", "Nastavené požiadavky/s"],
  ["complete_pct", "Pokrytie (%)"], ["p50", "Vek výberov p50 (s)"],
  ["changes", "Zmeny cien/min"], ["overdue", "Po lehote"], ["cpu_pct", "CPU hostiteľa (%)"], ["memory_mb", "Pamäť hostiteľa (MB)"],
];
const source = r => `${r.bookmaker} / ${r.source} · ${r.mode}`;
export function qualityTrends(feed) {
  const history = feed.data.quality, points = history?.points || [];
  const sources = [...new Set(points.flatMap(p => (p.rows || []).map(source)))].sort();
  const charts = metrics.map(([key, title]) => {
    const host = key === "cpu_pct" || key === "memory_mb";
    const lines = (host ? ["Hostiteľ"] : sources).map((name, i) => ({
      name, color: color(i), gapLimit: history?.step_sec * 1.5,
      points: points.map(p => [p.at, (host ? p.resources : p.rows?.find(r => source(r) === name))?.[key]]),
    }));
    return card(title, lineChart(lines, { label: title, zero: true, xFmt: fmt.time, yFmt: v => fmt.dec(v, 1) }));
  });
  return h("div", null, note(`Začiatok merania: ${fmt.dateTime(history?.started_at)} · medzera znamená chýbajúce údaje.`),
    h("div", { class: "ad-quality-bar" }, sources.map((name, i) => h("span", { style: { color: color(i) } }, name))),
    h("div", { class: "ad-grid-2" }, charts.slice(0, 2)),
    detail(feed, "Tempo, pokrytie, zmeny, front a zdroje hostiteľa", h("div", { class: "ad-grid-2" }, charts.slice(2))));
}

function choice(label, active, onclick) {
  return h("button", { type: "button", class: `chip ${active ? "on" : ""}`, "aria-pressed": String(active), onclick }, label);
}
export function bandwidthDetail(feed) {
  const d = feed.data.bw, books = bandwidthBooks(d), net = feed.metric === "net";
  const value = b => net ? b.bytes_mb : b.body_mb;
  const total = books.reduce((sum, b) => sum + (value(b) || 0), 0);
  const names = books.map(b => b.bookmaker).sort();
  const unmeasured = (feed.data.books?.books || []).filter(b => !names.includes(b.bookmaker));
  const series = names.map((name, i) => ({ name, color: color(i), gapLimit: d.step * 1.5,
    points: bandwidthSeries(d, name, feed.metric) })).filter(s => !feed.hidden.has(s.name));
  const sum = k => (d?.books || []).reduce((n, b) => n + (b.totals?.[k] || 0), 0);
  const endpoints = (d?.sources || []).flatMap(s => Object.entries(s.endpoints || {}).map(([path, v]) =>
    [s.bookmaker, path, fmt.num((v.rx || 0) + (v.ws_rx || 0)), fmt.num(v.requests), fmt.num(v.failed), fmt.dateTime(s.epoch_since)]));
  const top = books.filter(b => value(b) > 0).sort((a, b) => value(b) - value(a))[0];
  const rates = books.map(b => b.rate_bps).filter(isNum);
  return card("Prenos dát",
    h("div", { class: "ad-quality-bar" }, ["1h", "6h", "24h", "7d", "30d"].map(range => choice(range, feed.bwRange === range, () => {
      feed.bwRange = range; delete feed.data.bw; feed.onChange(); feed.load();
    })), ["net", "body"].map(m => choice(m === "net" ? "Sieť" : "Dekomprimované", m === feed.metric, () => {
      feed.metric = m; feed.onChange();
    }))),
    note(net ? "Prijaté cez HTTP a WebSocket bez réžie TLS/TCP." : "Rozbalené telá HTTP, nie sieťový prenos."),
    books.length ? [note(d.monitoring_since ? `Od ${fmt.dateTime(d.monitoring_since)}${d.monitoring_since > d.start ? " · neúplné obdobie" : ""}` : "Začiatok merania nie je známy."),
      h("b", `${fmt.dec(total)} MB · ${fmt.num(sum("requests"))} požiadaviek`),
      note(`Najväčší odber: ${top?.bookmaker || "–"} · sieť za posledných 5 min: ${fmt.num(rates.length ? rates.reduce((a, b) => a + b) : null)} B/s`),
      note(`Na požiadavku: ${fmt.num((net ? sum("rx") : sum("body")) / sum("requests"))} B · kompresia: ${fmt.dec(sum("body") / sum("body_wire"))} × · odoslané (odhad): ${fmt.dec((sum("tx") + sum("ws_tx")) / 1e6)} MB`),
      table(["Stávkovka", "MB", "Podiel", "MB/h", "MB/h na 1 000 výberov", "Výbery", "Sieť B/s", "Merané", "Stav"], books.map(b => {
        const v = value(b), hours = b.coverage * d.span / 3600;
        const rate = hours && v != null ? v / hours : null;
        return [b.bookmaker, fmt.dec(v), fmt.pct(v == null ? null : 100 * v / total, 1), fmt.dec(rate),
          fmt.dec(rate == null ? null : rate * 1000 / b.selections), fmt.num(b.selections), fmt.num(b.rate_bps),
          fmt.pct(b.coverage == null ? null : b.coverage * 100, 1),
          !b.coverage && !v ? "bez meraní" : b.states.join(", ")];
      })),
      h("div", { class: "ad-quality-bar" }, names.map((name, i) => choice(h("span", { style: { color: color(i) } }, name), !feed.hidden.has(name), () => {
        if (!feed.hidden.delete(name)) feed.hidden.add(name);
        feed.onChange();
      }))),
      note(`MB za ${fmt.age(d.step)} · posledný neuzavretý interval je len v súčte. Medzera nie je nulový prenos.`),
      lineChart(series, { label: "Prenos dát v MB", zero: true, xFmt: d.span >= 86400 ? fmt.dateTime : fmt.time, yFmt: v => fmt.dec(v, 2) }),
      detail(feed, "Podrobnosti podľa zdroja a metódy", raw({ sources: d.sources, methods: d.methods, cost: d.cost })),
      detail(feed, "Endpointy od štartu zberača", table(["Stávkovka", "Endpoint", "Prijaté B", "Požiadavky", "Zlyhania", "Od"], endpoints)),
    ] : note(!d && feed.busy ? "Načítavam prenos…" : "Za obdobie nie je žiadne meranie."),
    unmeasured.length ? note(`Prenos nehlásia: ${unmeasured.map(b => b.bookmaker).join(", ")}`) : null);
}
