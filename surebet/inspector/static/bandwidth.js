// Kvalita zberu → Prenos dát. Samostatný modul (načítava sa pred app.js); používa pomocníkov app.js
// ($, esc, api, fmtT, fmtFull, agoEl, Q_PALETTE, S) až pri volaní. Hodnoty sú priamo zo /api/bandwidth.
"use strict";

const BW_RANGES = [["1h", "1 h"], ["6h", "6 h"], ["24h", "24 h"], ["7d", "7 dní"], ["30d", "30 dní"]];
const BW_METRICS = {
  net: { label: "Sieť", title: "prijaté zo siete (HTTP hlavičky + telá pred dekompresiou + WebSocket)",
    get: (t) => (t.rx || 0) + (t.ws_rx || 0) },
  body: { label: "Dekomprimované", title: "dekomprimované telá HTTP odpovedí (bez hlavičiek a WebSocketu, nie je to sieťový prenos)",
    get: (t) => t.body || 0 },
};
const BW_STATE = { active: ["aktívny", "ok"], paused: ["pozastavený", "stale"], stopped: ["zastavený", "bad"],
  missing: ["chýba hlásenie", "stale"] };
// Stav zberača v bráne, keď prenos nehlási (záložka sa neotvorila alebo zberač stojí).
const BW_GW_STATE = { disabled: "zberač vypnutý", silent: "zberač nebeží", denied: "prístup odmietnutý",
  rate_limited: "zastavený po HTTP 429", auth_required: "vyžaduje prihlásenie", challenge: "výzva proti botom" };
const BW = { range: "24h", metric: "net", hidden: new Set(), data: null, err: null, at: 0, inflight: false, for: null };

const BW_ERGONOMICS_CSS = `
#bwcard { --bw-ink: var(--ink, var(--text, #eef2f7)); --bw-ink2: var(--ink2, #b8c4d6); --bw-panel: var(--panel, #131924); --bw-panel2: var(--panel2, #192130); --bw-line: var(--line, #273244); --bw-line2: var(--line-strong, var(--line2, #36455d)); }
#bwcard .dim, #bwcard .note { color: var(--bw-ink2); }
#bwcard .bw-tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 8px; margin: 10px 0 12px; }
#bwcard .bw-tile.bw-kpi-tile { background: var(--bw-panel2); border: 1px solid var(--bw-line); border-radius: 8px; padding: 8px 10px; min-width: 0; }
#bwcard .bw-tile-label { display: block; color: var(--bw-ink2); font-size: 11.5px; font-weight: 550; text-transform: none; letter-spacing: 0; line-height: 1.3; }
#bwcard .bw-tile-val { display: block; font-family: var(--font-mono, var(--mono)); font-variant-numeric: tabular-nums; font-size: 17px; font-weight: 650; color: var(--bw-ink); margin: 3px 0 2px; line-height: 1.25; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#bwcard .bw-tile-sub { display: block; color: var(--bw-ink2); font-size: 11px; line-height: 1.35; }
#bwcard .bw-sec-title { margin: 12px 0 6px; font-size: 13px; font-weight: 650; color: var(--bw-ink); text-transform: none; letter-spacing: 0; }
#bwcard .bw-bars { width: 100%; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; }
#bwcard .bw-row { display: grid; grid-template-columns: 112px minmax(100px, 1fr) 78px 56px 82px 104px 68px minmax(150px, 1fr); gap: 8px; align-items: center; font-size: 12px; padding: 4px 0; min-width: 740px; border-bottom: 1px solid var(--bw-line); font-variant-numeric: tabular-nums; }
#bwcard .bw-row.bw-th { color: var(--bw-ink2); font-size: 11.5px; font-weight: 600; border-bottom: 1px solid var(--bw-line2); padding-bottom: 5px; }
#bwcard .bw-row:last-child { border-bottom: 0; }
#bwcard .bw-row > .bw-book { position: sticky; left: 0; z-index: 2; background: var(--bw-panel); padding-right: 6px; }
#bwcard .bw-axis { fill: var(--bw-ink2); font-size: 9.5px; font-family: var(--font-mono, var(--mono)); }
#bwcard .bw-grid { stroke: var(--bw-line); }
#bwcard .bw-pre { fill: var(--bw-panel2); opacity: .65; }
#bwcard .bw-chip { min-height: 26px; padding: 2px 8px; border-color: var(--bw-line2); background: var(--bw-panel2); color: var(--bw-ink); }
#bwcard .bw-chip.off { color: var(--bw-ink2); background: transparent; opacity: .7; }
#bwcard .bw-scroll { position: relative; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; }
#bwcard .bw-sticky-tbl th { text-transform: none; letter-spacing: 0; font-size: 11.5px; color: var(--bw-ink2); background: var(--bw-panel2); position: static; white-space: nowrap; }
#bwcard .bw-sticky-tbl th:first-child:not([colspan]),
#bwcard .bw-sticky-tbl td:first-child:not([colspan]) { position: sticky; left: 0; z-index: 2; background: var(--bw-panel); box-shadow: 1px 0 0 var(--bw-line); }
#bwcard .bw-sticky-tbl th:first-child:not([colspan]) { z-index: 3; background: var(--bw-panel2); }
@media (max-width: 680px) {
  #bwcard .bw-head { gap: 6px 8px; }
  #bwcard .bw-head .seg:first-of-type { margin-left: 0; }
  #bwcard .bw-tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; }
  #bwcard .bw-tile.bw-kpi-tile { padding: 7px 8px; }
  #bwcard .bw-tile-val { font-size: 15px; }
  #bwcard .bw-bars { overflow-x: visible; }
  #bwcard .bw-row.bw-th { display: none; }
  #bwcard .bw-row {
    min-width: 0; width: 100%;
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 4px 8px;
    padding: 8px 10px; margin-bottom: 6px;
    background: var(--bw-panel2); border: 1px solid var(--bw-line); border-radius: 8px;
  }
  #bwcard .bw-row > .bw-book { position: static; background: transparent; padding-right: 0; grid-column: 1 / 3; font-size: 12.5px; }
  #bwcard .bw-row > .bw-vol { grid-column: 3 / 4; text-align: right; font-weight: 600; }
  #bwcard .bw-row > .bw-bar { grid-column: 1 / -1; height: 8px; margin: 2px 0; }
  #bwcard .bw-row > .bw-share,
  #bwcard .bw-row > .bw-avg,
  #bwcard .bw-row > .bw-per1k,
  #bwcard .bw-row > .bw-sels { text-align: left; font-size: 11px; }
  #bwcard .bw-row > [data-lbl]::before { content: attr(data-lbl) " "; color: var(--bw-ink2); font-family: var(--font-sans, sans-serif); font-size: 10.5px; }
  #bwcard .bw-row > .bw-tags { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 4px; }
  #bwcard .bw-row > .bw-tags:empty { display: none; }
}
`;

function bwEnsureStyles() {
  if (typeof document === "undefined" || !document.head || typeof document.getElementById !== "function") return;
  if (document.getElementById("bw-ergonomics-css")) return;
  const st = document.createElement("style");
  st.id = "bw-ergonomics-css";
  st.textContent = BW_ERGONOMICS_CSS;
  document.head.appendChild(st);
}

const bwF = (v, d) => v.toLocaleString("sk-SK", { minimumFractionDigits: d, maximumFractionDigits: d });
const bwB = (n) => {
  if (n == null || !Number.isFinite(n)) return "–";
  const a = Math.abs(n);
  return a >= 1e9 ? `${bwF(n / 1e9, 2)} GB` : a >= 1e6 ? `${bwF(n / 1e6, 1)} MB`
    : a >= 1e3 ? `${bwF(n / 1e3, 0)} kB` : `${Math.round(n)} B`;
};
// Popis časovej osi: do 24 h hodiny, inak dátum (pri 24 h aj dátum, lebo os prechádza polnocou).
const bwTick = (t, span) => {
  const d = new Date(t * 1000);
  const hm = d.toLocaleTimeString("sk-SK", { hour: "2-digit", minute: "2-digit" });
  const day = `${d.getDate()}. ${d.getMonth() + 1}.`;
  return span > 86400 ? day : span === 86400 ? `${day} ${hm}` : hm;
};
const bwRate = (n) => (n == null ? "–" : `${bwB(n)}/s`);
const bwN = (n) => (n == null ? "–" : Math.round(n).toLocaleString("sk-SK"));
const bwPct = (v) => (v == null ? "–" : `${bwF(v * 100, 1)} %`);
const bwUnit = (max) => (max >= 1e9 ? [1e9, "GB"] : max >= 1e6 ? [1e6, "MB"] : max >= 1e3 ? [1e3, "kB"] : [1, "B"]);

function bwSection() {
  return `<div class="card" id="bwcard"><h3 class="bw-head">Prenos dát
    <span class="seg" id="bwrange" aria-label="Obdobie"></span><span class="seg" id="bwmetric" aria-label="Meranie"></span></h3>
    <div id="bwbody"><div class="feed-foot">Načítavam…</div></div></div>`;
}

function bwMount() {
  bwEnsureStyles();
  const card = $("#bwcard");
  if (!card || card.dataset.bound) return;
  card.dataset.bound = "1";
  card.addEventListener("click", (e) => {
    const r = e.target.closest("[data-bwrange]");
    if (r && r.dataset.bwrange !== BW.range && BW_RANGES.some(([v]) => v === r.dataset.bwrange)) {
      BW.range = r.dataset.bwrange;
      BW.data = null;
      bwRender();
      bwLoad(true);
      return;
    }
    const m = e.target.closest("[data-bwmetric]");
    if (m && BW_METRICS[m.dataset.bwmetric]) {
      BW.metric = m.dataset.bwmetric;
      bwRender();
      return;
    }
    const b = e.target.closest("[data-bwbook]");
    if (b) {
      const k = b.dataset.bwbook;
      if (BW.hidden.has(k)) BW.hidden.delete(k); else BW.hidden.add(k);
      bwRender();
    }
  });
}

async function bwLoad(force = false) {
  if (S.route.view !== "quality" || BW.inflight) return;
  if (!force && BW.for === BW.range && Date.now() - BW.at < 30000) return;
  const range = BW.range;
  BW.inflight = true;
  try {
    const d = await api(`/api/bandwidth?range=${range}`);
    if (BW.range !== range) return;
    BW.data = d;
    BW.err = null;
  } catch (e) {
    if (BW.range !== range) return;
    BW.err = e.status === 404 ? "Server ešte nemá meranie prenosu (/api/bandwidth)." : e.message;
  } finally {
    BW.inflight = false;
    if (BW.range === range) { BW.for = range; BW.at = Date.now(); }
    bwRender();
  }
}

// Farba podľa abecedného poradia všetkých známych stávkoviek: pri zmene obdobia sa nemení.
function bwColors(d) {
  const names = [...new Set([...(d.books || []).map((b) => b.bookmaker), ...((S.quality.data || {}).bookmakers || [])])].sort();
  return Object.fromEntries(names.map((n, i) => [n, Q_PALETTE[i % Q_PALETTE.length]]));
}

function bwBookState(b) {
  const st = b.states || [];
  if (st.length && st.every((s) => s === "missing")) return "missing";
  if (st.includes("active")) return "active";
  return st.includes("paused") ? "paused" : st.includes("stopped") ? "stopped" : "missing";
}

function bwRender() {
  bwEnsureStyles();
  if (!$("#bwcard")) return;
  $("#bwrange").innerHTML = BW_RANGES.map(([v, l]) =>
    `<button type="button" data-bwrange="${v}" class="${BW.range === v ? "on" : ""}">${l}</button>`).join("");
  $("#bwmetric").innerHTML = Object.entries(BW_METRICS).map(([k, m]) =>
    `<button type="button" data-bwmetric="${k}" class="${BW.metric === k ? "on" : ""}" title="${esc(m.title)}">${m.label}</button>`).join("");
  const el = $("#bwbody");
  const d = BW.data;
  if (!d) {
    el.innerHTML = BW.err ? `<div class="banner bad">${esc(BW.err)}</div>` : '<div class="feed-foot">Načítavam…</div>';
    return;
  }
  const metric = BW_METRICS[BW.metric];
  const colors = bwColors(d);
  const books = [...(d.books || [])].sort((a, c) => metric.get(c.totals || {}) - metric.get(a.totals || {}));
  const known = new Set(books.map((b) => b.bookmaker));
  const unmeasured = ((S.quality.data || {}).bookmakers || []).filter((b) => !known.has(b));
  const sum = (k) => books.reduce((n, b) => n + ((b.totals || {})[k] || 0), 0);
  const total = books.reduce((n, b) => n + metric.get(b.totals || {}), 0);
  const top = books.map((b) => [b.bookmaker, metric.get(b.totals || {})]).sort((a, c) => c[1] - a[1])[0];
  const rate = books.reduce((n, b) => (b.rate == null ? n : (n || 0) + b.rate), null);
  const req = sum("requests");
  const wire = sum("body_wire"), body = sum("body");
  const since = d.monitoring_since;
  const partial = since == null || since > d.start;
  const head = `${BW.err ? `<div class="banner bad">Obnovenie zlyhalo: ${esc(BW.err)}; zobrazené posledné údaje.</div>` : ""}
    <div class="note">${since ? `Meranie od <b>${esc(fmtFull(since))}</b>` : "Meranie ešte nemá prvé hlásenie."}
    ${partial && since ? ` · <span class="tag stale">obdobie začína pred meraním</span> staršie údaje neexistujú a nedopočítavajú sa` : ""}
    · ${esc(metric.title)} · 1 MB = 1 000 000 B</div>`;
  const tiles = `<div class="bw-tiles">
    ${bwTile(`Stiahnuté (${BW_RANGES.find(([v]) => v === BW.range)[1]})`, bwB(total), BW.metric === "net" ? "sieť, bez TLS/TCP réžie" : "dekomprimované telá, nie sieť")}
    ${bwTile("Aktuálna rýchlosť", bwRate(rate), "sieť, posledných 5 min")}
    ${bwTile("Najväčší odber", top && top[1] > 0 ? esc(top[0]) : "–", top && total > 0 ? `${bwPct(top[1] / total)} z obdobia` : "")}
    ${bwTile("Priemer na požiadavku", req ? bwB((BW.metric === "net" ? sum("rx") : body) / req) : "–", `${bwN(req)} požiadaviek`)}
    ${bwTile("Kompresia tiel", wire > 0 ? `${bwF(body / wire, 1)} ×` : "–", wire > 0 ? `${bwB(wire)} sieť → ${bwB(body)} rozbalené` : "nemerateľné")}
    ${bwTile("Odoslané (odhad)", bwB(sum("tx") + sum("ws_tx")), "požiadavky bez TLS")}
  </div>`;
  const open = [...el.querySelectorAll("details.bw-more")].map((x) => x.open);    // obnova nezatvorí rozbalené
  el.innerHTML = head + tiles + bwBars(d, books, metric, colors, unmeasured) + bwSeries(d, metric, colors) + bwDetails(d);
  el.querySelectorAll("details.bw-more").forEach((x, i) => { x.open = !!open[i]; });
}

function bwTile(label, value, sub) {
  return `<div class="bw-tile bw-kpi-tile"><div class="bw-tile-label">${esc(label)}</div><b class="bw-tile-val">${value}</b><small class="bw-tile-sub">${esc(sub || "")}</small></div>`;
}

function bwBars(d, books, metric, colors, unmeasured) {
  const vals = books.map((b) => metric.get(b.totals || {}));
  const max = Math.max(0, ...vals);
  const total = vals.reduce((a, b) => a + b, 0);
  const rows = books.map((b, i) => {
    const v = vals[i];
    const st = bwBookState(b);
    const [stl, stc] = BW_STATE[st];
    const hours = (b.coverage || 0) * d.span / 3600;
    const perHour = hours > 0 ? v / hours : null;
    const sel = b.selections || 0;
    const tags = [st !== "active" ? `<span class="tag ${stc}">${stl}</span>` : "",
      b.coverage < 0.95 && v > 0 ? `<span class="tag stale" title="podiel obdobia s meraním">merané ${bwPct(b.coverage)}</span>` : "",
      !b.totals || (v === 0 && b.coverage === 0) ? '<span class="tag stale">bez meraní v období</span>'
        : v === 0 && st === "active" ? '<span class="tag">nulový prenos</span>' : ""].join("");
    return `<div class="bw-row"><b class="bw-book">${esc(b.bookmaker)}</b>
      <div class="bw-bar"><i style="width:${max > 0 ? (v / max * 100).toFixed(2) : 0}%;background:${colors[b.bookmaker]}"></i></div>
      <span class="num bw-vol">${bwB(v)}</span><span class="num dim bw-share" data-lbl="Podiel">${total > 0 ? bwPct(v / total) : "–"}</span>
      <span class="num bw-avg" data-lbl="Priemer" title="priemer za merané hodiny">${perHour == null ? "–" : `${bwB(perHour)}/h`}</span>
      <span class="num bw-per1k" data-lbl="Na 1k" title="za hodinu na 1 000 výberov v Inspectore">${perHour != null && sel ? `${bwB(perHour / sel * 1000)}/h` : "–"}</span>
      <span class="num dim bw-sels" data-lbl="Výbery">${sel ? bwN(sel) : "–"}</span><span class="bw-tags">${tags}</span></div>`;
  }).join("");
  const coll = (S.quality.data || {}).collectors || [];
  const none = unmeasured.map((b) => {
    const c = coll.find((x) => x && !x.aux && x.bookmaker === b);
    const st = c && c.state ? (BW_GW_STATE[c.state] || `zberač: ${c.state}`) : "";
    return `<div class="bw-row"><b class="bw-book">${esc(b)}</b><div class="bw-bar"></div><span class="num dim bw-vol">–</span>
      <span class="bw-share"></span><span class="bw-avg"></span><span class="bw-per1k"></span><span class="bw-sels"></span><span class="bw-tags"><span class="tag stale">prenos nehlási</span>${st ? ` <span class="tag">${esc(st)}</span>` : ""}</span></div>`;
  }).join("");
  return `<h4 class="bw-sec-title">Podľa stávkovky · ${esc(BW_METRICS[BW.metric].label.toLowerCase())}</h4>
    <div class="bw-bars"><div class="bw-row bw-th"><span class="bw-book">Stávkovka</span><span></span><span class="num">Objem</span><span class="num">Podiel</span>
      <span class="num">Priemer</span><span class="num">Na 1 000 výberov</span><span class="num">Výbery</span><span>Stav</span></div>
    ${rows || '<div class="feed-foot">Za obdobie nie je žiadne meranie.</div>'}${none}</div>`;
}

function bwSeries(d, metric, colors) {
  const series = d.series || [];
  const names = (d.books || []).map((b) => b.bookmaker);
  const key = BW.metric === "net" ? "net" : "body";
  const shown = names.filter((n) => !BW.hidden.has(n));
  const W = 720, H = 190, L = 54, R = 10, T = 10, B = 20;
  const t0 = d.start, t1 = d.start + d.span;
  const x = (t) => L + (t - t0) / (t1 - t0) * (W - L - R);
  const step = d.step;
  // Prebiehajúci posledný interval by vyzeral ako prepad; v grafe sa nekreslí, v súčtoch je.
  const done = series.filter((p) => p.dur >= step - 1);
  let max = 0;
  for (const p of done) for (const n of shown) { const v = ((p.books || {})[n] || {})[key]; if (v > max) max = v; }
  const [div, unit] = bwUnit(max);
  const ymax = max > 0 ? max * 1.1 : 1;
  const y = (v) => T + (1 - v / ymax) * (H - T - B);
  const many = series.length * shown.length > 600;
  const lines = shown.map((n) => {
    let path = "", dash = "", prev = null, marks = "";
    for (const p of done) {
      const b = (p.books || {})[n];
      if (!b) { prev = null; continue; }            // chýba meranie: medzera, nie nula
      const cx = x(p.t + step / 2).toFixed(1), cy = y(b[key]).toFixed(1);
      const off = b.st > 0;                         // pozastavený/zastavený zberač: prerušovaná čiara
      if (prev && (off || prev.off)) dash += `M${prev.pt}L${cx},${cy}`;
      else path += `${prev ? "L" : "M"}${cx},${cy}`;
      if (prev && prev.off && !off) path += `M${cx},${cy}`;
      prev = { pt: `${cx},${cy}`, off };
      const incomplete = b.cov < 0.95 || b.flags;
      const why = [b.flags & 1 ? "reštart zberača" : "", b.flags & 2 ? "rozložené medzi hlásenia" : "",
        b.cov < 0.95 ? `merané ${bwPct(b.cov)}` : ""].filter(Boolean).join(", ");
      if (incomplete || !many) {
        marks += `<circle cx="${cx}" cy="${cy}" r="${incomplete ? 2.6 : 1.6}" ${incomplete ? `fill="var(--panel)" stroke="${colors[n]}"` : `fill="${colors[n]}"`}>
          <title>${esc(`${n} · ${fmtT(p.t)} · ${bwB(b[key])}${why ? ` · ${why}` : ""}`)}</title></circle>`;
      }
    }
    return `<path d="${path}" fill="none" stroke="${colors[n]}" stroke-width="1.7" stroke-linejoin="round"/>
      ${dash ? `<path d="${dash}" fill="none" stroke="${colors[n]}" stroke-width="1.4" stroke-dasharray="4 3" opacity=".7"/>` : ""}${marks}`;
  }).join("");
  const ticks = [0, 0.5, 1].map((f) => `<line x1="${L}" x2="${W - R}" y1="${y(ymax * f).toFixed(1)}" y2="${y(ymax * f).toFixed(1)}" class="bw-grid"/>
    <text x="${L - 4}" y="${(y(ymax * f) + 3).toFixed(1)}" text-anchor="end" class="bw-axis">${(ymax * f / div).toLocaleString("sk-SK", { maximumFractionDigits: 1 })} ${unit}</text>`).join("");
  const since = d.monitoring_since;
  const pre = since == null ? `<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" class="bw-pre"/>`
    : since > t0 ? `<rect x="${L}" y="${T}" width="${(x(Math.min(since, t1)) - L).toFixed(1)}" height="${H - T - B}" class="bw-pre"/>
      ${x(Math.min(since, t1)) - L >= 90 ? `<text x="${(x(Math.min(since, t1)) - 4).toFixed(1)}" y="${T + 11}" text-anchor="end" class="bw-axis">pred meraním</text>` : ""}` : "";
  const legend = names.map((n) => `<button type="button" data-bwbook="${esc(n)}" class="bw-chip ${BW.hidden.has(n) ? "off" : ""}"
      aria-pressed="${!BW.hidden.has(n)}"><i style="background:${colors[n]}"></i>${esc(n)}</button>`).join("");
  const stepLabel = step >= 3600 ? `${step / 3600} h` : `${step / 60} min`;
  return `<h4 class="bw-sec-title">Priebeh · objem za ${esc(stepLabel)}</h4>
    <div class="bw-legend">${legend || '<span class="note">Žiadna stávkovka nemá meranie.</span>'}</div>
    <svg viewBox="0 0 ${W} ${H}" class="bw-chart" role="img" aria-label="Prenos dát v čase">
      ${pre}${ticks}${lines}
      ${[0, 0.25, 0.5, 0.75, 1].map((f, i) => `<text x="${(L + f * (W - L - R)).toFixed(1)}" y="${H - 5}" text-anchor="${i === 0 ? "start" : i === 4 ? "end" : "middle"}"
        class="bw-axis">${esc(bwTick(t0 + f * (t1 - t0), d.span))}</text>`).join("")}
    </svg>
    <p class="note">Medzera = bez hlásenia zberača (nie nula). Prerušovaná čiara = zberač pozastavený alebo zastavený. Prázdny bod = neúplné meranie: reštart zberača
      (prenos od posledného hlásenia po reštart chýba), objem rozložený medzi vzdialené hlásenia alebo len časť intervalu s meraním.
      Prebiehajúci posledný interval sa nekreslí, v súčtoch je.</p>`;
}

function bwDetails(d) {
  const T = (s) => s.totals || {};
  const rows = (d.sources || []).map((s) => {
    const t = T(s);
    const [stl, stc] = BW_STATE[s.state] || [s.state || "?", "stale"];
    return `<tr><td><b>${esc(s.bookmaker || "–")}</b><div class="mono dim">${esc(s.id)}</div></td>
      <td class="mono">${esc(s.method || "–")}</td><td><span class="tag ${stc}">${esc(stl)}</span><div class="dim">${s.last_at ? agoEl(s.last_at) : ""}</div></td>
      <td class="num">${bwB(t.rx)}</td><td class="num">${bwB(t.tx)}</td>
      <td class="num">${t.body_wire ? `${bwB(t.body_wire)} → ${bwB(t.body)}` : "–"}</td>
      <td class="num">${bwN(t.requests)}</td><td class="num">${t.failed ? `${bwN(t.failed)} · ${bwB(t.failed_rx)}` : bwN(t.failed)}</td>
      <td class="num">${t.unread ? bwB(t.unread) : "–"}${t.unmeasured ? ` · ${bwN(t.unmeasured)} nemerané` : ""}</td>
      <td class="num">${t.ws_frames ? `${bwB(t.ws_rx)} / ${bwB(t.ws_tx)} · ${bwN(t.ws_frames)}` : "–"}</td>
      <td class="num">${t.page_requests ? `${bwB(t.page_rx)} · ${bwN(t.page_requests)}` : "–"}</td>
      <td class="num">${t.internal_items ? `${bwB(t.internal_wire)} · ${bwN(t.internal_items)}` : "–"}</td>
      <td class="num">${bwPct(s.coverage)}</td></tr>`;
  }).join("");
  const eps = (d.sources || []).flatMap((s) => Object.entries(s.endpoints || {}).map(([k, v]) => [s, k, v]))
    .sort((a, b) => ((b[2].rx || 0) + (b[2].ws_rx || 0)) - ((a[2].rx || 0) + (a[2].ws_rx || 0))).slice(0, 80)
    .map(([s, k, v]) => `<tr><td>${esc(s.bookmaker || "–")}</td><td class="mono">${esc(k)}</td><td class="num">${bwB((v.rx || 0) + (v.ws_rx || 0))}</td>
      <td class="num">${v.body_wire ? `${bwB(v.body_wire)} → ${bwB(v.body)}` : "–"}</td><td class="num">${bwN(v.requests)}</td>
      <td class="num">${bwN(v.failed)}</td><td class="dim">${s.epoch_since ? `od ${esc(fmtFull(s.epoch_since))}` : ""}</td></tr>`).join("");
  const methods = Object.entries(d.methods || {}).map(([k, v]) => `<li><span class="mono">${esc(k)}</span>: ${esc(v)}</li>`).join("");
  const cost = d.cost || {};
  return `<details class="bw-more"><summary>Podrobnosti podľa zdroja (obdobie ${esc(BW.range)})</summary><div class="bw-scroll">
      <table class="tbl bw-sticky-tbl"><tr><th>Zdroj</th><th>Metóda</th><th>Stav</th><th class="num">Prijaté</th><th class="num">Odoslané (odhad)</th>
      <th class="num">Telo sieť → dekompr.</th><th class="num">Požiadavky</th><th class="num">Zlyhané · bajty</th><th class="num">Neprečítané</th>
      <th class="num">WebSocket prij./odosl. · rámce</th><th class="num">Stránka (súčasť prijatých)</th><th class="num">Interné → brána · položky</th>
      <th class="num">Merané</th></tr>${rows || '<tr><td colspan="13" class="dim">žiadny zdroj</td></tr>'}</table></div>
      <ul class="note bw-methods">${methods}<li>Interné = automat → brána (gzip POST), nie je to prenos zo stávkovky a nepripočítava sa k nemu.
        „Neprečítané“ = deklarovaná dĺžka tiel chybových odpovedí, ktoré zberač nečíta (spojenie sa zatvorí).
        Zápis histórie poslednej vzorky: ${cost.cpu_ms == null ? "–" : `CPU ${bwF(cost.cpu_ms, 1)} ms`}${cost.ms == null ? "" : `, trvanie ${bwF(cost.ms, 1)} ms (vrátane čakania na disk a ostatné vlákna)`}, zdrojov ${bwN(cost.sources)}.</li></ul></details>
    <details class="bw-more"><summary>Endpointy od štartu procesu zberača</summary><div class="bw-scroll">
      <table class="tbl bw-sticky-tbl"><tr><th>Stávkovka</th><th>Endpoint</th><th class="num">Prijaté</th><th class="num">Telo sieť → dekompr.</th>
      <th class="num">Požiadavky</th><th class="num">Zlyhané</th><th>Počítadlá</th></tr>${eps || '<tr><td colspan="7" class="dim">žiadne</td></tr>'}</table></div></details>`;
}
