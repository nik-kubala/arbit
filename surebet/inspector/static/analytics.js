// Analytika arbitráže: samostatný modul (načítava sa pred app.js); parent ho
// zapája do tabu a volá renderAnalytics / renderScorecard / renderMarketPrioritizer
// / renderShadowReport / renderAnalyticsHub s JSON z read-only endpointov.
// Text-safe: všetky externé hodnoty (stávkovky, páry, príčiny, názvy trhov) idú
// výlučne cez textContent; chýbajúce vzorky zobrazujeme ako „–“, nikdy ako 0.
"use strict";

const AN_PCT = (v, d = 2) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: d, maximumFractionDigits: d }) + " %");
const AN_NUM = (v) => (v == null || !isFinite(+v) ? "–" : Math.round(+v).toLocaleString("sk-SK"));
const AN_DEC = (v, d = 1) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: d, maximumFractionDigits: d }));
const AN_SEC = (v, d = 1) => (v == null || !isFinite(+v) ? "–" : AN_DEC(v, d) + " s");
const AN_EUR = (v) => (v == null || !isFinite(+v) ? "–"
  : ((+v) > 0 ? "+" : "") + (+v).toLocaleString("sk-SK", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " €");
const AN_EUR_PLAIN = (v) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " €");
const AN_SHARE = (v) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + " %");
const AN_RATIO_PCT = (v) => (v == null || !isFinite(+v) ? "–" : AN_SHARE((+v) * 100));
const AN_DELTA = (v) => (v == null || !isFinite(+v) ? "–"
  : ((+v) > 0 ? "+" : "") + (+v).toLocaleString("sk-SK", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " %");

const AN_END_KIND = { expired: "Expirovala", ended: "Ukončená", rejected: "Zamietnutá" };
const AN_REVAL = { confirmed: "Potvrdená", estimated: "Odhad", invalidated: "Zneplatnená",
  detected: "Zaznamenaná", refreshing: "Preveruje sa" };
const AN_CAUSE = { quote_stale: "stale kurz", revalidation_stale: "revalidácia stale",
  revalidation_timeout: "timeout revalidácie", price_moved_unprofitable: "cena sa pohla pod zisk",
  scan_combination_absent: "v skene už nie je", operator_incorrect_match: "nesprávny zápas",
  identity_expired: "expirovaná identita", native_stale: "stale natívny kurz",
  native_unavailable: "natívny kurz nedostupný", profit_dropped: "zisk klesol pod prah",
  price_changed: "zmena ceny" };
const AN_CUTOFF_ZONE = {
  target: ["cieľ ≤5 s", "ok"],
  watch: ["pozor 5–10 s", "neutral"],
  soft_warn: ["mäkký prah ≥10 s", "warn"],
  hard_warn: ["tvrdý prah ≥15 s", "bad"],
};
const AN_MISSING_EVIDENCE = {
  overtime_rule: "predĺženie",
  void_push_rule: "void/push",
  unit_definition: "jednotka",
  period_boundary: "hranica periódy",
  retirement_rule: "skreč/odstúpenie",
  settlement_rulebook: "herný plán",
  rulebook_coverage: "pokrytie herných plánov",
  official_stats_source: "zdroj oficiálnych štatistík",
  player_participation_rule: "štart hráča",
  native_semantics_mapping: "natívne mapovanie významu",
  settlement_profile_evidence: "dôkaz profilu vyhodnotenia",
  cross_bookmaker_approval: "schválenie medzi stávkovkami",
  postponement: "pravidlo odkladu zápasu",
};
function anMissingLabel(raw) {
  const s = anTxt(raw);
  if (AN_MISSING_EVIDENCE[s]) return AN_MISSING_EVIDENCE[s];
  if (s.startsWith("rulebook_missing:")) return `herný plán (${s.slice("rulebook_missing:".length)})`;
  if (s.startsWith("risk:")) {
    const key = s.slice("risk:".length);
    return `riziko: ${AN_MISSING_EVIDENCE[key] || key}`;
  }
  return s;
}
const anTxt = (v) => String(v == null ? "" : v);

const AN_ERGONOMICS_CSS = `
.an-panel { --an-ink: var(--ink, var(--text, #eef2f7)); --an-ink2: var(--ink2, #b8c4d6); --an-panel: var(--panel, #131924); --an-panel2: var(--panel2, #192130); --an-panel3: var(--panel3, var(--raise, #1e283a)); --an-line: var(--line, #273244); --an-line2: var(--line-strong, var(--line2, #36455d)); --an-accent: var(--accent, #4f9cff); --an-ok: var(--ok, var(--up, #34d399)); --an-warn: var(--warn, #fbbf24); --an-bad: var(--bad, var(--down, #f87171)); }
.an-panel .dim, .an-panel .muted { color: var(--an-ink2); }
.an-panel .dim { font-size: 11.5px; line-height: 1.35; }
.an-panel .bw-tiles.an-tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin: 8px 0 10px; }
.an-panel .bw-tile.an-kpi-tile { background: var(--an-panel2); border: 1px solid var(--an-line); border-radius: 8px; padding: 8px 10px; min-width: 0; }
.an-panel .an-tile-label { display: block; font-size: 11.5px; font-weight: 550; color: var(--an-ink2); text-transform: none; letter-spacing: 0; line-height: 1.3; }
.an-panel .an-tile-val { display: block; font-family: var(--font-mono, var(--mono)); font-variant-numeric: tabular-nums; font-size: 17px; font-weight: 650; color: var(--an-ink); margin: 3px 0 2px; line-height: 1.25; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.an-panel .an-tile-sub { display: block; font-size: 11.5px; color: var(--an-ink2); line-height: 1.35; }
.an-panel .an-tile-badge { margin-top: 5px; }
.an-panel .an-tile-badge .an-badge { display: inline-flex; text-transform: none; letter-spacing: 0; font-size: 11px; }
.an-panel select.sel.an-filter-sel { display: inline-block; min-height: 32px; height: 32px; padding: 4px 8px; background: var(--an-panel2); border: 1px solid var(--an-line2); border-radius: 7px; color: var(--an-ink); }
.an-panel .an-sec { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--an-line); }
.an-panel .an-sec h4 { margin: 0 0 6px; font-size: 13px; font-weight: 650; color: var(--an-ink); text-transform: none; letter-spacing: 0; }
.an-panel .an-mini-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--an-line); }
.an-panel .an-mini-grid > .an-sec { margin-top: 0; padding-top: 0; border-top: 0; min-width: 0; }
.an-panel .an-scroll { position: relative; width: 100%; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; border-radius: 6px; }
.an-panel .an-tbl th { text-transform: none; letter-spacing: 0; font-size: 11.5px; font-weight: 600; color: var(--an-ink2); background: var(--an-panel2); padding: 6px 8px; border-bottom: 1px solid var(--an-line2); white-space: nowrap; position: static; }
.an-panel .an-tbl td { padding: 6px 8px; border-bottom: 1px solid var(--an-line); color: var(--an-ink); font-variant-numeric: tabular-nums; line-height: 1.35; }
.an-panel .an-tbl.an-sticky-col th:first-child:not([colspan]),
.an-panel .an-tbl.an-sticky-col td:first-child:not([colspan]) { position: sticky; left: 0; z-index: 2; background-color: var(--an-panel); box-shadow: 1px 0 0 var(--an-line); }
.an-panel .an-tbl.an-sticky-col th:first-child:not([colspan]) { z-index: 3; background-color: var(--an-panel2); }
.an-panel .an-row-lown td { background-color: rgba(251, 191, 36, .06); }
.an-panel .an-row-lown td:first-child { background-color: var(--an-panel); background-image: linear-gradient(rgba(251, 191, 36, .09), rgba(251, 191, 36, .09)); border-left: 3px solid var(--an-warn); }
.an-panel .an-row-risk td { background-color: rgba(248, 113, 113, .08); }
.an-panel .an-row-risk td:first-child { background-color: var(--an-panel); background-image: linear-gradient(rgba(248, 113, 113, .11), rgba(248, 113, 113, .11)); border-left: 3px solid var(--an-bad); }
.an-panel .an-row-key td { background-color: rgba(79, 156, 255, .07); }
.an-panel .an-row-key td:first-child { background-color: var(--an-panel); background-image: linear-gradient(rgba(79, 156, 255, .10), rgba(79, 156, 255, .10)); border-left: 3px solid var(--an-accent); }
.an-panel .an-badge { text-transform: none; letter-spacing: 0; font-size: 11px; line-height: 1.35; padding: 1px 7px; }
.an-panel .an-badge.warn { border-color: var(--warn-border, rgba(251, 191, 36, .55)); color: var(--warn-ink, var(--an-warn)); background: var(--warn-bg, rgba(251, 191, 36, .11)); }
.an-panel .an-badge.bad { border-color: var(--bad-border, rgba(248, 113, 113, .58)); color: var(--bad-ink, var(--an-bad)); background: var(--bad-bg, rgba(248, 113, 113, .12)); }
.an-panel .an-badge.ok { border-color: var(--ok-border, rgba(52, 211, 153, .5)); color: var(--ok-ink, var(--an-ok)); background: var(--ok-bg, rgba(52, 211, 153, .10)); }
.an-panel .an-badge.info { border-color: var(--accent-border, rgba(79, 156, 255, .5)); color: var(--accent-ink, var(--an-accent)); background: var(--accent-bg, rgba(79, 156, 255, .11)); }
.an-panel .an-badge.neutral { border-color: var(--an-line2); color: var(--an-ink2); background: var(--an-panel2); }
.an-panel .an-next-step { max-width: 250px; min-width: 170px; font-size: 11.5px; color: var(--an-ink2); line-height: 1.35; }
.an-shadow-panel .an-sim-disclaimer { margin: 6px 0 8px; padding: 7px 10px; font-size: 12px; line-height: 1.4; }
.an-shadow-panel .an-sec { margin-top: 9px; padding-top: 8px; }
.an-shadow-panel .an-sec h4 { margin-bottom: 5px; font-size: 12.5px; }
.an-shadow-panel .an-tbl th, .an-shadow-panel .an-tbl td { padding: 4px 7px; font-size: 11.5px; line-height: 1.28; }
.an-shadow-panel .an-tbl td.num { white-space: nowrap; }
.an-subnav { gap: 4px; padding-bottom: 8px; }
.an-subtab { min-height: 32px; }
:root[data-theme="light"] .an-panel .an-badge.warn { color: var(--warn-ink, #92400e); background: var(--warn-bg, rgba(180, 83, 9, .10)); border-color: var(--warn-border, rgba(180, 83, 9, .42)); }
:root[data-theme="light"] .an-panel .an-badge.bad { color: var(--bad-ink, #b91c1c); background: var(--bad-bg, rgba(185, 28, 28, .09)); border-color: var(--bad-border, rgba(185, 28, 28, .40)); }
:root[data-theme="light"] .an-panel .an-badge.ok { color: var(--ok-ink, #047857); background: var(--ok-bg, rgba(4, 120, 87, .09)); border-color: var(--ok-border, rgba(4, 120, 87, .38)); }
:root[data-theme="light"] .an-panel .an-badge.info { color: var(--accent-ink, #1d4ed8); background: var(--accent-bg, rgba(29, 78, 216, .09)); border-color: var(--accent-border, rgba(29, 78, 216, .35)); }
@media (max-width: 900px) {
  .an-panel .bw-tiles.an-tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; }
  .an-panel .an-mini-grid { grid-template-columns: 1fr; gap: 8px; }
}
@media (max-width: 640px) {
  .an-panel .bw-tile.an-kpi-tile { padding: 7px 8px; }
  .an-panel .an-tile-val { font-size: 15px; }
  .an-panel .an-tile-sub { font-size: 11px; }
  .an-panel .an-tbl th, .an-panel .an-tbl td { padding: 5px 6px; font-size: 11px; }
  .an-shadow-panel .an-tbl th, .an-shadow-panel .an-tbl td { padding: 4px 5px; font-size: 11px; }
  .an-subnav { gap: 4px; }
  .an-subtab { padding: 5px 9px; font-size: 12px; }
  .an-head-row { gap: 6px 8px; margin-bottom: 8px; }
}
`;

function anEnsureStyles() {
  if (typeof document === "undefined" || !document.head || typeof document.getElementById !== "function") return;
  if (document.getElementById("an-ergonomics-css")) return;
  const st = document.createElement("style");
  st.setAttribute("id", "an-ergonomics-css");
  st.textContent = AN_ERGONOMICS_CSS;
  document.head.appendChild(st);
}

function anEl(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}

function anAttr(el, k, v) {
  if (el && typeof el.setAttribute === "function") el.setAttribute(k, String(v));
  return el;
}

function anBadge(text, tone = "") {
  return anEl("span", `an-badge${tone ? " " + tone : ""}`, text);
}

function anLowNBadge(n, threshold) {
  if (n != null && isFinite(+n)) {
    const num = Number(n);
    const thr = threshold != null && isFinite(+threshold) ? Number(threshold) : null;
    if (thr != null && num < thr) {
      return anBadge(`Malá vzorka (n=${AN_NUM(num)} < ${AN_NUM(thr)})`, "warn");
    }
    return anBadge("Malá vzorka (nízky počet)", "warn");
  }
  return anBadge("Malá vzorka", "warn");
}

function anTile(mk, label, value, sub, badge) {
  const tile = mk("div", "bw-tile an-kpi-tile");
  tile.appendChild(mk("div", "an-tile-label", label));
  tile.appendChild(mk("b", "an-tile-val", value));
  if (sub) tile.appendChild(mk("small", "an-tile-sub", sub));
  if (badge) {
    const row = mk("div", "an-tile-badge");
    row.appendChild(badge);
    tile.appendChild(row);
  }
  return tile;
}

function anCell(content, isNum) {
  const td = document.createElement("td");
  if (isNum) td.className = "num";
  if (content && typeof content === "object" && content.tagName) {
    td.appendChild(content);
  } else if (Array.isArray(content)) {
    for (const part of content) {
      if (part == null || part === "") continue;
      if (typeof part === "object" && part.tagName) td.appendChild(part);
      else td.appendChild(anEl("span", null, String(part)));
    }
  } else {
    td.textContent = content == null || content === "" ? "–" : String(content);
  }
  return td;
}

function anTable(headers, rows, opts = {}) {
  const wrap = anEl("div", "an-scroll");
  const t = document.createElement("table");
  const sticky = opts.stickyFirst !== undefined ? opts.stickyFirst : headers.length >= 4;
  t.className = "tbl an-tbl" + (sticky ? " an-sticky-col" : "") + (opts.tableClass ? " " + opts.tableClass : "");
  const thead = document.createElement("thead");
  const tr = document.createElement("tr");
  for (const [label, num] of headers) {
    const th = document.createElement("th");
    if (num) th.className = "num";
    th.textContent = label;
    tr.appendChild(th);
  }
  thead.appendChild(tr);
  t.appendChild(thead);
  const tbody = document.createElement("tbody");
  if (!rows.length) {
    const r = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = headers.length;
    td.textContent = opts.emptyText || "Žiadne vzorky.";
    r.appendChild(td);
    tbody.appendChild(r);
  }
  for (const rowSpec of rows) {
    const isSpec = rowSpec && !Array.isArray(rowSpec) && Array.isArray(rowSpec.cells);
    const cells = isSpec ? rowSpec.cells : rowSpec;
    const r = document.createElement("tr");
    if (isSpec && rowSpec.cls) r.className = rowSpec.cls;
    cells.forEach((c, i) => {
      const numCol = headers[i] ? Boolean(headers[i][1]) : Boolean(i);
      r.appendChild(anCell(c, numCol));
    });
    tbody.appendChild(r);
  }
  t.appendChild(tbody);
  wrap.appendChild(t);
  return wrap;
}

function anTopCauses(map, maxItems = 3) {
  if (!map || typeof map !== "object") return "–";
  const entries = Object.entries(map).filter(([, v]) => Number(v) > 0).slice(0, maxItems);
  if (!entries.length) return "–";
  return entries.map(([k, v]) => `${AN_CAUSE[k] || k} (${AN_NUM(v)})`).join(" · ");
}

// ------------------------------------------------------------------ 0. Existujúca história (/api/arb-analytics)
// Text-safe: všetky cudzie hodnoty (stávkovky, páry, príčiny) idú cez textContent.
function renderAnalytics(container, data) {
  if (!container) return;
  anEnsureStyles();
  container.textContent = "";
  const wrap = document.createElement("div");
  wrap.className = "card an-panel";
  const mk = anEl;
  const head = mk("h3", null, "Analytika arbitráže");
  wrap.appendChild(head);

  if (!data || data.available !== true) {
    wrap.appendChild(mk("div", "feed-foot",
      "História arbitráže nie je k dispozícii (chýba databáza alebo tabuľka epizód)."));
    container.appendChild(wrap);
    return;
  }

  const roi = data.roi || {};
  const tileBox = mk("div", "bw-tiles an-tiles");
  for (const [label, value, sub] of [
    ["Epizódy spolu", AN_NUM(data.episodes_total), "produkcia A + scanner, prematch"],
    ["Priemerné ROI (raw)", AN_PCT(roi.avg_pct), `vzorka n=${AN_NUM(roi.n)} epizód s ROI`],
    ["Priemerné ROI (potvrdené)", AN_PCT((data.raw_vs_confirmed || {}).confirmed?.avg_pct),
     `vzorka n=${AN_NUM((data.raw_vs_confirmed || {}).confirmed?.n)} revalidácií`],
    ["Najlepšie ROI (best)", AN_PCT(roi.avg_best_pct), `priemer najlepších, n=${AN_NUM(roi.avg_best_n)}`],
  ]) tileBox.appendChild(anTile(mk, label, value, sub));
  wrap.appendChild(tileBox);

  const ex = data.excluded || {};
  const prod = Object.entries(data.by_producer || {}).map(([k, v]) => `${anTxt(k)} ${AN_NUM(v)}`).join(" · ");
  const note = mk("p", "muted",
    `Producenti: ${prod || "–"}. Vyňaté: tieň B ${AN_NUM(ex.shadow_B)} · LIVE ${AN_NUM(ex.live)} · iné dráhy ${AN_NUM(ex.other_lane)}.`
    + ` Chýbajúce ROI: ${AN_NUM(data.missing?.profit)} · stávkovky: ${AN_NUM(data.missing?.books)}.`
    + " Priemery počítajú len produkčné prematch epizódy s číslom; prázdna vzorka je „–“, nie 0 %.");
  wrap.appendChild(note);

  const table = (title, headers, rows) => {
    const box = mk("div", "an-sec");
    box.appendChild(mk("h4", null, title));
    box.appendChild(anTable(headers, rows));
    return box;
  };

  const pairs = Array.isArray(data.pairs) ? data.pairs : [];
  wrap.appendChild(table("Dvojice podľa počtu epizód (presne dve stávkovky)",
    [["Pár", 0], ["Epizód", 1], ["n (ROI)", 1], ["Priemerné ROI", 1]],
    pairs.map((p) => [anTxt(p.pair), AN_NUM(p.episodes), AN_NUM(p.n), AN_PCT(p.avg_roi_pct)])));
  if (data.pairs_most || data.pairs_least) {
    const pm = mk("p", "muted",
      `Najčastejšia: ${anTxt(data.pairs_most?.pair)} (${AN_NUM(data.pairs_most?.episodes)}). `
      + `Najmenej častá: ${anTxt(data.pairs_least?.pair)} (${AN_NUM(data.pairs_least?.episodes)}).`);
    wrap.appendChild(pm);
  }

  const books = Array.isArray(data.books) ? data.books : [];
  wrap.appendChild(table("Výskyt stávkoviek",
    [["Stávkovka", 0], ["Epizód", 1], ["Podiel", 1], ["n (ROI)", 1], ["Priemerné ROI", 1]],
    books.map((b) => [anTxt(b.bookmaker), AN_NUM(b.episodes), AN_SHARE(b.share_pct), AN_NUM(b.n), AN_PCT(b.avg_roi_pct)])));

  const rv = data.revalidation || {};
  const endRows = Object.entries(data.end_kinds || {}).map(([k, v]) =>
    [AN_END_KIND[k] || anTxt(k), AN_NUM(v)]);
  const causeRows = Object.entries(data.end_causes || {}).map(([k, v]) =>
    [AN_CAUSE[k] || anTxt(k), AN_NUM(v)]);
  const rvRows = Object.entries(rv.latest_status || {}).map(([k, v]) =>
    [AN_REVAL[k] || anTxt(k), AN_NUM(v)]);
  const miniGrid = mk("div", "an-mini-grid");
  miniGrid.appendChild(table("Ako epizódy skončili (exspirácia verzus ukončenie)",
    [["Druh konca", 0], ["Epizód", 1]], endRows));
  miniGrid.appendChild(table("Príčiny konca",
    [["Príčina", 0], ["Epizód", 1]], causeRows));
  miniGrid.appendChild(table("Revalidácia — posledný stav epizódy",
    [["Stav", 0], ["Epizód", 1]], rvRows));
  wrap.appendChild(miniGrid);
  const rvNote = mk("p", "muted", `Epizódy s revalidáciou: ${AN_NUM(rv.episodes_with_any)}.`);
  wrap.appendChild(rvNote);

  const rc = data.raw_vs_confirmed || {};
  const paired = rc.paired || {};
  wrap.appendChild(table("Raw ROI verzus potvrdené ROI",
    [["Skupina", 0], ["n", 1], ["Priemerné ROI", 1], ["Rozdiel (potvrdené − raw)", 1]],
    [["Surové (raw)", AN_NUM(rc.raw?.n), AN_PCT(rc.raw?.avg_pct), "–"],
     ["Potvrdené revalidáciou", AN_NUM(rc.confirmed?.n), AN_PCT(rc.confirmed?.avg_pct), "–"],
     ["Párové porovnanie", AN_NUM(paired.n), AN_PCT(paired.avg_confirmed_pct), AN_DELTA(paired.avg_delta_pct)]]));
  const sd = mk("p", "muted",
    `Signed rozdiel revalidácie (všetky stavy, so znamienkom): n=${AN_NUM(rv.signed_delta?.n)}, priemer ${AN_DELTA(rv.signed_delta?.avg_pct)}. `
    + "Záporná hodnota znamená pokles ROI po revalidácii — bez záruky.");
  wrap.appendChild(sd);

  container.appendChild(wrap);
}

// ------------------------------------------------------------------ 1. Bookmaker Practical Scorecard (Idea #11)
function renderScorecard(container, data, opts = {}) {
  if (!container) return;
  anEnsureStyles();
  container.textContent = "";
  const wrap = anEl("div", "card an-panel");
  const headRow = anEl("div", "an-head-row");
  headRow.appendChild(anEl("h3", null, "Scorecard praktického výkonu stávkoviek"));

  const bt = (data && data.bettracker) || {};
  const btTone = bt.included ? "ok" : bt.status === "locked" ? "warn" : "neutral";
  const btText = bt.included
    ? "BetTracker: odomknutý (realizované metriky zahrnuté)"
    : bt.status === "locked"
      ? "BetTracker: zamknutý (len história, realizované skryté)"
      : "BetTracker: nepripojený (len história)";
  headRow.appendChild(anBadge(btText, btTone));
  wrap.appendChild(headRow);

  if (!data || data.available !== true) {
    wrap.appendChild(anEl("div", "feed-foot",
      "Scorecard nie je k dispozícii — databáza histórie arbitráže chýba alebo je prázdna (režim iba na čítanie)."));
    container.appendChild(wrap);
    return;
  }

  const thr = Number(data.low_sample_threshold || 20);
  const sum = data.summary || {};
  const tiles = anEl("div", "bw-tiles an-tiles");
  tiles.appendChild(anTile(anEl, "Unikátne príležitosti", AN_NUM(sum.unique_opportunities),
    `epizódy ${AN_NUM(sum.episodes_total)}`,
    sum.low_sample_warning ? anLowNBadge(sum.unique_opportunities, thr) : null));
  tiles.appendChild(anTile(anEl, "Overené príležitosti", AN_NUM(sum.verified_opportunities),
    `konverzia ${AN_PCT(sum.verification_rate_pct, 1)} (n=${AN_NUM(sum.verification_n)})`));
  tiles.appendChild(anTile(anEl, "Prah nízkej vzorky", `n < ${AN_NUM(thr)}`,
    "každá miera nesie vlastné n"));
  const ex = data.excluded || {};
  tiles.appendChild(anTile(anEl, "Vyňaté z agregátov",
    AN_NUM((ex.shadow_B || 0) + (ex.live || 0) + (ex.other_lane || 0)),
    `tieň B ${AN_NUM(ex.shadow_B)} · LIVE ${AN_NUM(ex.live)} · iné ${AN_NUM(ex.other_lane)}`));
  wrap.appendChild(tiles);

  if (sum.low_sample_warning) {
    const warn = anEl("div", "banner warn an-banner");
    warn.appendChild(anEl("div", null,
      `Upozornenie na malú vzorku: celkovo ${AN_NUM(sum.unique_opportunities)} unikátnych príležitostí (prah n=${AN_NUM(thr)}). Miery a percentily pri malom n majú vysoký rozptyl.`));
    wrap.appendChild(warn);
  }

  wrap.appendChild(anEl("p", "muted",
    `Rozsah: ${anTxt(data.scope || "prematch produkcia")}. Prázdne vzorky sú zobrazené ako „–“, nikdy ako 0.`));

  const books = Array.isArray(data.bookmakers) ? data.bookmakers : [];
  const showRealized = Boolean(bt.included);
  const bookHeaders = [
    ["Stávkovka", 0],
    ["Unikátne / Overené", 1],
    ["Konverzia", 1],
    ["Revalidácia OK", 1],
    ["Latencia p50 / p95", 1],
    ["Kill zmenou ceny", 1],
    ["Uzamknutie (med / priem)", 1],
    ["Expirácia · Ukončenie", 0],
  ];
  if (showRealized) bookHeaders.push(["Realizované (BetTracker)", 1]);

  const bookRows = books.map((b) => {
    const rv = b.revalidation || {};
    const pk = b.price_change_kill || {};
    const exp = b.expiry_breakdown || {};
    const lk = b.lock_in_time || {};
    const nameCell = anEl("div", "an-cell-stack");
    const topLine = anEl("div", "an-cell-title");
    topLine.appendChild(anEl("b", null, anTxt(b.bookmaker)));
    if (b.low_sample_warning) topLine.appendChild(anLowNBadge(b.sample_size, thr));
    nameCell.appendChild(topLine);
    nameCell.appendChild(anEl("span", "dim", `n=${AN_NUM(b.sample_size)} unik. · ${AN_NUM(b.episodes)} epiz.`));

    const rvCell = anEl("div", "an-cell-stack num");
    rvCell.appendChild(anEl("div", "mono an-nowrap", `${AN_PCT(rv.success_rate_pct, 1)} (${AN_NUM(rv.confirmed)}/${AN_NUM(rv.n)})`));
    if (rv.low_sample_warning) rvCell.appendChild(anBadge(`nízke n=${AN_NUM(rv.n)}`, "warn"));

    const latCell = anEl("div", "an-cell-stack num");
    latCell.appendChild(anEl("div", "mono an-nowrap", `${AN_SEC(rv.latency_p50_sec, 2)} / ${AN_SEC(rv.latency_p95_sec, 2)}`));
    latCell.appendChild(anEl("span", "dim", `n=${AN_NUM(rv.latency_n)}`));

    const killCell = anEl("div", "an-cell-stack num");
    killCell.appendChild(anEl("div", "mono an-nowrap", `${AN_PCT(pk.rate_pct, 1)} (${AN_NUM(pk.kills)}/${AN_NUM(pk.n)})`));
    const killReasons = anTopCauses(pk.reasons, 2);
    if (killReasons !== "–") killCell.appendChild(anEl("span", "dim", killReasons));

    const lockCell = anEl("div", "an-cell-stack num");
    lockCell.appendChild(anEl("div", "mono an-nowrap", `${AN_SEC(lk.median_sec, 1)} / ${AN_SEC(lk.avg_sec, 1)}`));
    lockCell.appendChild(anEl("span", "dim", `n=${AN_NUM(lk.n)}`));

    const expCell = anEl("div", "an-cell-stack");
    const kinds = Object.entries(exp.by_end_kind || {})
      .map(([k, v]) => `${AN_END_KIND[k] || k} ${AN_NUM(v)}`).join(" · ") || "–";
    expCell.appendChild(anEl("div", null, `${kinds} (n=${AN_NUM(exp.n)})`));
    const causes = anTopCauses(exp.by_end_cause, 2);
    if (causes !== "–") expCell.appendChild(anEl("span", "dim", causes));

    const cells = [
      nameCell,
      anEl("span", "mono an-nowrap", `${AN_NUM(b.unique_opportunities)} / ${AN_NUM(b.verified_opportunities)}`),
      anEl("span", "mono an-nowrap", `${AN_PCT(b.verification_rate_pct, 1)} (n=${AN_NUM(b.verification_n)})`),
      rvCell,
      latCell,
      killCell,
      lockCell,
      expCell,
    ];
    if (showRealized) {
      const rl = b.realized;
      if (rl && typeof rl === "object") {
        const rlCell = anEl("div", "an-cell-stack num");
        rlCell.appendChild(anEl("div", "mono", `${AN_EUR(rl.pnl_eur)} · ${AN_PCT(rl.roi_pct, 2)}`));
        rlCell.appendChild(anEl("span", "dim", `n=${AN_NUM(rl.n)} · prijaté ${AN_NUM(rl.accepted)} · zam. ${AN_NUM(rl.rejected)}`));
        if (rl.low_sample_warning) rlCell.appendChild(anBadge(`nízke n=${AN_NUM(rl.n)}`, "warn"));
        cells.push(rlCell);
      } else {
        cells.push("–");
      }
    }
    return { cls: b.low_sample_warning ? "an-row-lown" : "", cells };
  });

  const sec1 = anEl("div", "an-sec");
  sec1.appendChild(anEl("h4", null, "Prehľad podľa stávkovky"));
  sec1.appendChild(anTable(bookHeaders, bookRows, { emptyText: "Žiadne produkčné prematch epizódy." }));
  wrap.appendChild(sec1);

  // Per-(bookmaker, market_family) breakdown with optional bookmaker filter
  const famRowsAll = Array.isArray(data.by_bookmaker_market_family) ? data.by_bookmaker_market_family : [];
  const sec2 = anEl("div", "an-sec");
  const famHead = anEl("div", "an-head-row");
  famHead.appendChild(anEl("h4", null, "Rozpis podľa stávkovky a rodiny trhu"));

  const famBody = anEl("div", null);
  const renderFamTable = (filterBook) => {
    famBody.textContent = "";
    const filtered = filterBook
      ? famRowsAll.filter((r) => anTxt(r.bookmaker) === filterBook)
      : famRowsAll;
    const rows = filtered.map((r) => {
      const rv = r.revalidation || {};
      const pk = r.price_change_kill || {};
      const lk = r.lock_in_time || {};
      const bkEl = anEl("div", "an-cell-title");
      bkEl.appendChild(anEl("b", null, anTxt(r.bookmaker)));
      if (r.low_sample_warning) bkEl.appendChild(anLowNBadge(r.sample_size, thr));
      return {
        cls: r.low_sample_warning ? "an-row-lown" : "",
        cells: [
          bkEl,
          anEl("span", "mono", anTxt(r.market_family)),
          AN_NUM(r.sample_size),
          `${AN_NUM(r.verified_opportunities)} (${AN_PCT(r.verification_rate_pct, 1)})`,
          `${AN_PCT(rv.success_rate_pct, 1)} (n=${AN_NUM(rv.n)})`,
          `${AN_SEC(rv.latency_p50_sec, 2)} / ${AN_SEC(rv.latency_p95_sec, 2)}`,
          `${AN_PCT(pk.rate_pct, 1)} (n=${AN_NUM(pk.n)})`,
          `${AN_SEC(lk.median_sec, 1)} (n=${AN_NUM(lk.n)})`,
        ],
      };
    });
    famBody.appendChild(anTable([
      ["Stávkovka", 0], ["Rodina trhu", 0], ["n", 1], ["Overené", 1],
      ["Revalidácia OK", 1], ["Latencia p50 / p95", 1], ["Zmena ceny", 1], ["Uzamknutie med", 1],
    ], rows, { emptyText: "Žiadne rodiny trhov pre zvolený filter." }));
  };

  const uniqueBooks = [...new Set(famRowsAll.map((r) => anTxt(r.bookmaker)).filter(Boolean))].sort();
  if (uniqueBooks.length > 1) {
    const sel = anEl("select", "sel an-filter-sel");
    anAttr(sel, "aria-label", "Filtrovať podľa stávkovky");
    anAttr(sel, "data-scorecard-filter", "1");
    const optAll = anEl("option", null, "Všetky stávkovky");
    optAll.value = "";
    sel.appendChild(optAll);
    for (const bk of uniqueBooks) {
      const o = anEl("option", null, bk);
      o.value = bk;
      sel.appendChild(o);
    }
    if (opts.filterBook) sel.value = opts.filterBook;
    if (typeof sel.addEventListener === "function") {
      sel.addEventListener("change", () => renderFamTable(sel.value));
    }
    famHead.appendChild(sel);
  }
  sec2.appendChild(famHead);
  renderFamTable(opts.filterBook || "");
  sec2.appendChild(famBody);
  wrap.appendChild(sec2);

  container.appendChild(wrap);
}

// ------------------------------------------------------------------ 2. Unclassified Market Value Prioritizer (Idea #13)
function renderMarketPrioritizer(container, data) {
  if (!container) return;
  anEnsureStyles();
  container.textContent = "";
  const wrap = anEl("div", "card an-panel");

  const headRow = anEl("div", "an-head-row");
  headRow.appendChild(anEl("h3", null, "Prioritizácia neklasifikovaných trhov (engineering backlog)"));
  headRow.appendChild(anBadge("Collect all, classify few · mimo arbitráže", "info"));
  wrap.appendChild(headRow);

  const policyBanner = anEl("div", "banner info an-banner");
  anAttr(policyBanner, "role", "note");
  const policyBody = anEl("div", null);
  policyBody.appendChild(anEl("b", null, "Zásada „Collect all, classify few“ — len na čítanie (arbitrage_eligible: false). "));
  policyBody.appendChild(anEl("span", null,
    anTxt(data?.policy_note || "Neklasifikované trhy sa zbierajú do backlogu a nikdy sa automaticky nepropagujú do výpočtu ani publikácie arbitráže.")));
  policyBanner.appendChild(policyBody);
  wrap.appendChild(policyBanner);

  if (!data || data.available !== true) {
    wrap.appendChild(anEl("div", "feed-foot",
      "Prioritizácia neklasifikovaných trhov nie je k dispozícii (chýbajú snímky zdrojov v Hube)."));
    container.appendChild(wrap);
    return;
  }

  const thr = Number(data.low_sample_threshold || 10);
  const sum = data.summary || {};
  const scanned = Array.isArray(sum.bookmakers_scanned) ? sum.bookmakers_scanned : [];
  const tiles = anEl("div", "bw-tiles an-tiles");
  tiles.appendChild(anTile(anEl, "Kandidátske rodiny", AN_NUM(sum.total_candidates),
    `viac-stávkovkové: ${AN_NUM(sum.multi_book_candidates)}`));
  tiles.appendChild(anTile(anEl, "Pozorovania (surové)", AN_NUM(sum.total_unclassified_observations),
    "len Semantics = None"));
  tiles.appendChild(anTile(anEl, "Skenované stávkovky", AN_NUM(scanned.length),
    scanned.join(", ") || "–"));
  tiles.appendChild(anTile(anEl, "Prah nízkej vzorky", `n < ${AN_NUM(thr)}`,
    "nezávislé prekryté zápasy"));
  wrap.appendChild(tiles);

  const w = data.scoring_weights || {};
  const weightLine = [
    ["Prekrytie", w.overlap],
    ["Stávkovky", w.bookmaker_count],
    ["Čerstvosť", w.freshness],
    ["Identita", w.identity],
    ["Prefill", w.prefill],
  ].filter(([, val]) => val != null).map(([lbl, val]) => `${lbl} ${AN_RATIO_PCT(val)}`).join(" · ");
  if (weightLine) {
    wrap.appendChild(anEl("p", "muted", `Váhy transparentného skóre priority: ${weightLine}.`));
  }

  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  const rows = candidates.map((c) => {
    const fresh = c.freshness || {};
    const sett = c.settlement_evidence || {};
    const idn = c.event_identity || {};
    const pref = c.prefill_support || {};
    const brk = c.score_breakdown || {};

    const famCell = anEl("div", "an-cell-stack");
    const titleLine = anEl("div", "an-cell-title");
    titleLine.appendChild(anEl("b", null, anTxt(c.display_label || c.market_family_key)));
    titleLine.appendChild(anBadge("mimo arbitráže", "neutral"));
    if (c.low_sample_warning) titleLine.appendChild(anLowNBadge(c.sample_size, thr));
    famCell.appendChild(titleLine);
    const rawSample = Array.isArray(c.raw_labels) ? c.raw_labels.slice(0, 3).join(" · ") : "";
    const sportsStr = Array.isArray(c.sports) ? c.sports.join(", ") : "";
    famCell.appendChild(anEl("span", "dim mono",
      `${anTxt(c.market_family_key)}${sportsStr ? ` · ${sportsStr}` : ""}${rawSample ? ` · ${rawSample}` : ""}`));

    const scoreCell = anEl("div", "an-cell-stack num");
    scoreCell.appendChild(anEl("b", "mono", AN_DEC(c.priority_score, 1)));
    const bar = anEl("div", "an-meter");
    const fill = anEl("i", null);
    const pctWidth = Math.max(2, Math.min(100, Number(c.priority_score) || 0));
    if (fill.style) fill.style.width = `${pctWidth}%`;
    bar.appendChild(fill);
    scoreCell.appendChild(bar);
    scoreCell.appendChild(anEl("span", "dim mono",
      `O ${AN_DEC(brk.overlap, 1)} · B ${AN_DEC(brk.bookmaker_count, 1)} · F ${AN_DEC(brk.freshness, 1)} · I ${AN_DEC(brk.identity, 1)} · P ${AN_DEC(brk.prefill, 1)}`));

    const booksCell = anEl("div", "an-cell-stack");
    booksCell.appendChild(anEl("div", "mono", `${AN_NUM(c.bookmaker_count)}×`));
    booksCell.appendChild(anEl("span", "dim", Array.isArray(c.bookmakers) ? c.bookmakers.join(", ") : "–"));

    const freshCell = anEl("div", "an-cell-stack num");
    freshCell.appendChild(anEl("div", "mono", AN_RATIO_PCT(fresh.fresh_ratio)));
    freshCell.appendChild(anEl("span", "dim", `med ${AN_SEC(fresh.median_age_sec, 1)} · n=${AN_NUM(fresh.n)}`));

    const settCell = anEl("div", "an-cell-stack");
    const missingItems = Array.isArray(sett.missing_items)
      ? sett.missing_items.map(anMissingLabel)
      : [];
    settCell.appendChild(anBadge(anTxt(sett.status || "missing"), "warn"));
    settCell.appendChild(anEl("span", "dim",
      (missingItems.length ? `chýba: ${missingItems.join(", ")}` : "chýba dôkaz vyhodnotenia")
      + (Number(sett.review_queue_items) > 0 ? ` · RQ ${AN_NUM(sett.review_queue_items)}` : "")));

    const idCell = anEl("div", "an-cell-stack num");
    idCell.appendChild(anEl("div", "mono", AN_RATIO_PCT(idn.verified_ratio)));
    idCell.appendChild(anEl("span", "dim",
      `over. ${AN_NUM(idn.verified_events)} · nejed. ${AN_NUM(idn.ambiguous_events)} · nesp. ${AN_NUM(idn.unmatched_events)}`));

    const prefCell = anEl("div", "an-cell-stack num");
    prefCell.appendChild(anEl("div", "mono", AN_RATIO_PCT(pref.coverage_ratio)));
    const unsup = Array.isArray(pref.unsupported_bookmakers) && pref.unsupported_bookmakers.length
      ? `bez prefillu: ${pref.unsupported_bookmakers.join(", ")}`
      : "všetky podporované";
    prefCell.appendChild(anEl("span", "dim", unsup));

    return {
      cls: c.low_sample_warning ? "an-row-lown" : "",
      cells: [
        `#${AN_NUM(c.rank)}`,
        famCell,
        scoreCell,
        `${AN_NUM(c.overlap_events)} (n=${AN_NUM(c.sample_size)})`,
        booksCell,
        freshCell,
        settCell,
        idCell,
        prefCell,
        anEl("div", "an-next-step", anTxt(c.next_step || "–")),
      ],
    };
  });

  wrap.appendChild(anTable([
    ["#", 1], ["Rodina trhu (surová)", 0], ["Skóre priority", 1], ["Prekrytie", 1],
    ["Stávkovky", 0], ["Čerstvosť", 1], ["Dôkazy vyhodnotenia", 0],
    ["Identita zápasu", 1], ["Prefill", 1], ["Ďalší krok", 0],
  ], rows, { emptyText: "Žiadne neklasifikované trhy v aktuálnych snímkach." }));

  container.appendChild(wrap);
}

// ------------------------------------------------------------------ 3. Read-Only Shadow-Simulation Report View (Idea #12)
function renderShadowReport(container, data, opts = {}) {
  if (!container) return;
  anEnsureStyles();
  container.textContent = "";
  const wrap = anEl("div", "card an-panel an-shadow-panel");

  const headRow = anEl("div", "an-head-row");
  headRow.appendChild(anEl("h3", null, "Shadow-simulácia exekučnej politiky (offline, len na čítanie)"));
  const srcKind = data?.source_kind || "unavailable";
  const srcLabel = srcKind === "snapshot_replay"
    ? "Zdroj: anonymizovaný snapshot replay (mode=ro)"
    : srcKind === "report_file"
      ? "Zdroj: predpočítaný offline report"
      : "Zdroj: nedostupný";
  headRow.appendChild(anBadge(srcLabel, srcKind === "unavailable" ? "neutral" : "info"));
  if (typeof opts.onSwitchSource === "function") {
    const actions = anEl("div", "an-head-actions");
    const btnFile = anEl("button", "btn", "Načítať súbor reportu");
    btnFile.type = "button";
    anAttr(btnFile, "data-shadow-source", "file");
    const btnSnap = anEl("button", "btn", "Spustiť snapshot replay (mode=ro)");
    btnSnap.type = "button";
    anAttr(btnSnap, "data-shadow-source", "snapshot");
    if (opts.loading) { btnFile.disabled = true; btnSnap.disabled = true; }
    if (typeof btnFile.addEventListener === "function") {
      btnFile.addEventListener("click", () => opts.onSwitchSource("file"));
      btnSnap.addEventListener("click", () => opts.onSwitchSource("snapshot"));
    }
    actions.appendChild(btnFile);
    actions.appendChild(btnSnap);
    headRow.appendChild(actions);
  }
  wrap.appendChild(headRow);

  // Prominent calibrated simulation disclaimer banner — ALWAYS rendered
  const disc = anEl("div", "banner warn an-sim-disclaimer");
  anAttr(disc, "role", "note");
  anAttr(disc, "data-testid", "shadow-disclaimer");
  const discBody = anEl("div", null);
  discBody.appendChild(anEl("b", null, "Kalibrovaná offline simulácia — nie záruka živého zisku. "));
  discBody.appendChild(anEl("span", null,
    anTxt(data?.calibrated_simulation_disclaimer || "Výsledky sú kalibrovanou offline simuláciou a nezaručujú prijatie tiketov ani živý zisk.")));
  disc.appendChild(discBody);
  wrap.appendChild(disc);

  if (!data || data.available !== true) {
    wrap.appendChild(anEl("div", "feed-foot",
      "Shadow-simulačný report nie je k dispozícii (chýba JSON report alebo použiteľné prematch epizódy v histórii)."));
    container.appendChild(wrap);
    return;
  }

  const meta = data.metadata || {};
  const thr = Number(meta.low_sample_threshold || 20);
  const be = meta.breakeven_latency_sec || {};
  const bp = meta.baseline_policy || {};
  const tiles = anEl("div", "bw-tiles an-tiles");
  tiles.appendChild(anTile(anEl, "Vzorka simulácie", `n=${AN_NUM(meta.sample_size)}`,
    `${AN_NUM(meta.horizon_days)} dní · ${AN_NUM(meta.seed_count)} seedov`,
    meta.low_sample_warning ? anLowNBadge(meta.sample_size, thr) : null));
  tiles.appendChild(anTile(anEl, "Break-even latencia",
    `${AN_SEC(be.r16, 1)} / ${AN_SEC(be.unconstrained, 2)}`,
    "R16 (4/deň) / neobmedzené (0 % očak. ROI)"));
  tiles.appendChild(anTile(anEl, "Základ R16",
    `${AN_EUR_PLAIN(bp.stake ?? bp.stake_eur)} / ${AN_EUR_PLAIN(bp.leg_limit ?? bp.leg_limit_eur)}`,
    `limit ${AN_NUM(bp.daily_limit)}/deň · ${anTxt(bp.start || "08:00")}–${anTxt(bp.end || "22:00")}`));
  tiles.appendChild(anTile(anEl, "Anonymizácia",
    data.anonymized ? "Anonymizované" : "–",
    meta.generated_at ? `vygenerované ${anTxt(meta.generated_at)}` : "offline reprodukcia"));
  wrap.appendChild(tiles);

  if (meta.low_sample_warning && meta.low_sample_message) {
    const lw = anEl("div", "banner warn an-banner");
    lw.appendChild(anEl("div", null, anTxt(meta.low_sample_message)));
    wrap.appendChild(lw);
  }

  // 1. Reaction latency sweep (2s / 5s / 10s / 15s + extra points)
  const latRows = (Array.isArray(data.latency_sweep) ? data.latency_sweep : []).map((r) => {
    const zone = AN_CUTOFF_ZONE[r.cutoff_zone] || [anTxt(r.cutoff_zone || "–"), "neutral"];
    const keyPoint = [2, 5, 10, 15].includes(Number(r.latency_sec));
    const latEl = anEl("div", "an-cell-title");
    latEl.appendChild(anEl("b", "mono", AN_SEC(r.latency_sec, 0)));
    if (r.low_sample_warning) latEl.appendChild(anLowNBadge(r.n, thr));
    const roiEl = anEl("span", `mono ${Number(r.expected_net_roi_pct) < 0 ? "down" : Number(r.expected_net_roi_pct) > 0 ? "up" : ""}`,
      AN_PCT(r.expected_net_roi_pct, 2));
    const plEl = anEl("span", `mono ${Number(r.expected_pl_eur) < 0 ? "down" : Number(r.expected_pl_eur) > 0 ? "up" : ""}`,
      AN_EUR(r.expected_pl_eur));
    return {
      cls: `${keyPoint ? "an-row-key" : ""} ${r.cutoff_zone === "hard_warn" ? "an-row-risk" : ""}`.trim(),
      cells: [
        latEl,
        anBadge(zone[0], zone[1]),
        AN_NUM(r.n),
        AN_DEC(r.filled_per_run, 1),
        AN_PCT(r.fill_rate_pct, 1),
        AN_PCT(r.nominal_roi_pct, 2),
        roiEl,
        AN_DEC(r.roi_capture, 3),
        plEl,
        AN_PCT(r.unhedged_pct, 2),
        AN_EUR_PLAIN(r.max_drawdown_eur),
      ],
    };
  });
  const secLat = anEl("div", "an-sec");
  secLat.appendChild(anEl("h4", null, "1. Citlivosť na latenciu reakcie (kľúčové body 2 s / 5 s / 10 s / 15 s)"));
  secLat.appendChild(anTable([
    ["Latencia", 0], ["Prahová zóna", 0], ["n", 1], ["Naplnené/beh", 1], ["Fill rate", 1],
    ["Nom. ROI", 1], ["Očak. čisté ROI", 1], ["Zachytenie", 1], ["Očak. P/L", 1], ["Nehedgované", 1], ["Max DD", 1],
  ], latRows));
  wrap.appendChild(secLat);

  // 2. Storno ordering impact
  const stornoRows = (Array.isArray(data.storno_ordering) ? data.storno_ordering : []).map((r) => {
    const lbl = anEl("div", "an-cell-title");
    lbl.appendChild(anEl("b", null, anTxt(r.label || r.mode)));
    if (r.low_sample_warning) lbl.appendChild(anLowNBadge(r.n, thr));
    return {
      cls: r.mode === "storno_first" ? "an-row-key" : "",
      cells: [
        lbl,
        AN_NUM(r.n),
        AN_DEC(r.filled_per_run, 1),
        AN_PCT(r.expected_net_roi_pct, 2),
        AN_EUR(r.expected_pl_eur),
        AN_PCT(r.storno_trigger_pct, 1),
        AN_PCT(r.storno_ok_pct, 1),
        AN_PCT(r.phone_storno_pct, 1),
        AN_PCT(r.unhedged_pct, 2),
        AN_EUR_PLAIN(r.max_drawdown_eur),
      ],
    };
  });
  const secStorno = anEl("div", "an-sec");
  secStorno.appendChild(anEl("h4", null, "2. Dopad poradia storna (assisted.js storno-first verzus naivné poradie)"));
  secStorno.appendChild(anTable([
    ["Režim poradia", 0], ["n", 1], ["Naplnené/beh", 1], ["Očak. čisté ROI", 1], ["Očak. P/L", 1],
    ["Storno spustené", 1], ["Storno OK", 1], ["Telefónne storno", 1], ["Nehedgované", 1], ["Max DD", 1],
  ], stornoRows));
  wrap.appendChild(secStorno);

  // 3. Daily cap & spacing sensitivity
  const capRows = (Array.isArray(data.cap_spacing_sensitivity) ? data.cap_spacing_sensitivity : []).map((r) => {
    const isHighlight = (r.daily_limit === 4 && (r.spacing_min === 0 || r.spacing_min === 15))
      || (r.daily_limit === 8 && r.spacing_min === 45);
    const lbl = anEl("div", "an-cell-title");
    lbl.appendChild(anEl("b", null, anTxt(r.label || r.profile)));
    if (r.daily_limit === 8 && r.spacing_min === 45) lbl.appendChild(anBadge("Vyvážený", "ok"));
    else if (r.daily_limit === 4 && r.spacing_min === 15) lbl.appendChild(anBadge("Konzervatívny", "info"));
    if (r.low_sample_warning) lbl.appendChild(anLowNBadge(r.n, thr));
    return {
      cls: isHighlight ? "an-row-key" : "",
      cells: [
        lbl,
        `${AN_NUM(r.daily_limit)}/deň`,
        `${AN_NUM(r.spacing_min)} min`,
        AN_NUM(r.n),
        AN_DEC(r.filled_per_run, 1),
        AN_EUR_PLAIN(r.turnover_eur),
        AN_PCT(r.expected_net_roi_pct, 2),
        AN_EUR(r.expected_pl_eur),
        AN_PCT(r.unhedged_pct, 2),
        AN_EUR_PLAIN(r.max_drawdown_eur),
      ],
    };
  });
  const secCap = anEl("div", "an-sec");
  secCap.appendChild(anEl("h4", null, "3. Citlivosť denného limitu a rozostupu (Konzervatívny 4/deň · Vyvážený 8/deň + 45 min)"));
  secCap.appendChild(anTable([
    ["Profil", 0], ["Denný limit", 1], ["Rozostup", 1], ["n", 1], ["Naplnené/beh", 1],
    ["Obrat", 1], ["Očak. čisté ROI", 1], ["Očak. P/L", 1], ["Nehedgované", 1], ["Max DD", 1],
  ], capRows));
  wrap.appendChild(secCap);

  // 4. Pair-level realizable P/L & unhedged exposure
  const pairRows = (Array.isArray(data.pair_realizable_pl) ? data.pair_realizable_pl : []).map((r) => {
    const isDbl = Boolean(r.double_no_online_storno);
    const pairEl = anEl("div", "an-cell-title");
    pairEl.appendChild(anEl("b", null, anTxt(r.pair)));
    if (r.low_sample_warning) pairEl.appendChild(anLowNBadge(r.n, thr));
    const riskBadge = isDbl
      ? anBadge("2× bez online storna", "bad")
      : r.risk_flag === "single_no_online_storno"
        ? anBadge("1× bez online storna", "warn")
        : anBadge("online storno", "ok");
    const expPl = anEl("span", `mono ${Number(r.expected_pl_eur) < 0 ? "down" : Number(r.expected_pl_eur) > 0 ? "up" : ""}`,
      AN_EUR(r.expected_pl_eur));
    const expRoi = anEl("span", `mono ${Number(r.expected_net_roi_pct) < 0 ? "down" : Number(r.expected_net_roi_pct) > 0 ? "up" : ""}`,
      AN_PCT(r.expected_net_roi_pct, 2));
    return {
      cls: isDbl ? "an-row-risk" : r.low_sample_warning ? "an-row-lown" : "",
      cells: [
        pairEl,
        riskBadge,
        AN_NUM(r.n),
        AN_DEC(r.detected_per_run, 1),
        AN_DEC(r.filled_per_run, 1),
        AN_PCT(r.nominal_roi_pct, 2),
        expRoi,
        expPl,
        AN_EUR(r.realized_pl_eur),
        AN_DEC(r.roi_capture, 3),
        AN_PCT(r.unhedged_pct, 2),
      ],
    };
  });
  const secPair = anEl("div", "an-sec");
  secPair.appendChild(anEl("h4", null, "4. Realizovateľný P/L a nehedgovaná expozícia podľa párov"));
  secPair.appendChild(anTable([
    ["Pár stávkoviek", 0], ["Storno riziko", 0], ["n", 1], ["Detekované/beh", 1], ["Naplnené/beh", 1],
    ["Nom. ROI", 1], ["Očak. čisté ROI", 1], ["Očak. P/L", 1], ["Real. P/L", 1], ["Zachytenie", 1], ["Nehedgované", 1],
  ], pairRows));
  wrap.appendChild(secPair);

  container.appendChild(wrap);
}

// ------------------------------------------------------------------ 4. Zjednotený Analytics Hub (4 pohľady)
const AN_TABS = [
  ["scorecard", "Scorecard stávkoviek"],
  ["prioritizer", "Prioritizácia trhov"],
  ["shadow", "Shadow simulácia"],
  ["history", "Prehľad histórie"],
];

function renderAnalyticsHub(container, state, callbacks = {}) {
  if (!container) return;
  anEnsureStyles();
  container.textContent = "";
  const active = AN_TABS.some(([k]) => k === state?.tab) ? state.tab : "scorecard";
  const shell = anEl("div", "an-hub");

  const nav = anEl("div", "an-subnav");
  anAttr(nav, "role", "tablist");
  anAttr(nav, "aria-label", "Analytické pohľady");
  for (const [key, label] of AN_TABS) {
    const btn = anEl("button", `an-subtab${active === key ? " on" : ""}`, label);
    btn.type = "button";
    anAttr(btn, "role", "tab");
    anAttr(btn, "aria-selected", active === key ? "true" : "false");
    anAttr(btn, "data-an-tab", key);
    if (typeof btn.addEventListener === "function" && typeof callbacks.onTab === "function") {
      btn.addEventListener("click", () => callbacks.onTab(key));
    }
    nav.appendChild(btn);
  }
  const spacer = anEl("span", "spacer");
  nav.appendChild(spacer);
  if (typeof callbacks.onReload === "function") {
    const rel = anEl("button", "btn", state?.loading ? "Načítavam…" : "Obnoviť dáta");
    rel.type = "button";
    rel.disabled = Boolean(state?.loading);
    anAttr(rel, "data-an-reload", "1");
    if (typeof rel.addEventListener === "function") {
      rel.addEventListener("click", () => callbacks.onReload(active));
    }
    nav.appendChild(rel);
  }
  shell.appendChild(nav);

  const body = anEl("div", "an-hub-body");
  anAttr(body, "data-an-view", active);
  const err = state?.errors?.[active];
  if (state?.loading && !state?.data?.[active]) {
    body.appendChild(anEl("div", "card feed-foot", "Načítavam analytické dáta (len na čítanie)…"));
  } else if (err) {
    const box = anEl("div", "banner bad");
    box.appendChild(anEl("div", null, anTxt(err)));
    body.appendChild(box);
  } else {
    const payload = state?.data?.[active] || null;
    if (active === "scorecard") renderScorecard(body, payload);
    else if (active === "prioritizer") renderMarketPrioritizer(body, payload);
    else if (active === "shadow") renderShadowReport(body, payload, {
      loading: Boolean(state?.loading),
      onSwitchSource: callbacks.onShadowSource,
    });
    else renderAnalytics(body, payload);
  }
  shell.appendChild(body);
  container.appendChild(shell);
}

if (typeof window !== "undefined") {
  window.renderAnalytics = renderAnalytics;
  window.renderScorecard = renderScorecard;
  window.renderMarketPrioritizer = renderMarketPrioritizer;
  window.renderShadowReport = renderShadowReport;
  window.renderAnalyticsHub = renderAnalyticsHub;
}
