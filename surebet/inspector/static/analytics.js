// Analytika arbitráže: samostatný modul (načítava sa pred app.js); parent ho
// zapája do tabu a volá renderAnalytics(container, data) s JSON z endpointu
// (kontrakt: viď arb_analytics.analytics — same tvar ako /api/arb-analytics).
// Hodnoty sú percentá ROI; chýbajúce vzorky zobrazujeme ako „–", nikdy ako 0.
"use strict";

const AN_PCT = (v, d = 2) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: d, maximumFractionDigits: d }) + " %");
const AN_NUM = (v) => (v == null || !isFinite(+v) ? "–" : Math.round(+v).toLocaleString("sk-SK"));
const AN_SHARE = (v) => (v == null || !isFinite(+v) ? "–"
  : (+v).toLocaleString("sk-SK", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + " %");
const AN_DELTA = (v) => (v == null || !isFinite(+v) ? "–"
  : ((+v) > 0 ? "+" : "") + (+v).toLocaleString("sk-SK", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " %");

const AN_END_KIND = { expired: "Expirovala", ended: "Ukončená", rejected: "Zamietnutá" };
const AN_REVAL = { confirmed: "Potvrdená", estimated: "Odhad", invalidated: "Zneplatnená",
  detected: "Zaznamenaná", refreshing: "Preveruje sa" };
const AN_CAUSE = { quote_stale: "stale kurz", revalidation_stale: "revalidácia stale",
  revalidation_timeout: "timeout revalidácie", price_moved_unprofitable: "cena sa pohla pod zisk",
  scan_combination_absent: "v skene už nie je", operator_incorrect_match: "nesprávny zápas",
  identity_expired: "expirovaná identita", native_stale: "stale natívny kurz",
  native_unavailable: "natívny kurz nedostupný" };
const anTxt = (v) => String(v == null ? "" : v);

function anTable(headers, rows) {
  const t = document.createElement("table");
  t.className = "tbl";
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
    td.textContent = "Žiadne vzorky.";
    r.appendChild(td); tbody.appendChild(r);
  }
  for (const row of rows) {
    const r = document.createElement("tr");
    row.forEach((c, i) => {
      const td = document.createElement("td");
      if (i) td.className = "num";
      td.textContent = c == null || c === "" ? "–" : String(c);
      r.appendChild(td);
    });
    tbody.appendChild(r);
  }
  t.appendChild(tbody);
  return t;
}

function anTile(mk, label, value, sub) {
  const tile = mk("div", "bw-tile");
  tile.appendChild(mk("span", null, label));
  tile.appendChild(mk("b", null, value));
  tile.appendChild(mk("small", null, sub || ""));
  return tile;
}

// Text-safe: všetky cudzie hodnoty (stávkovky, páry, príčiny) idú cez textContent.
function renderAnalytics(container, data) {
  if (!container) return;
  container.textContent = "";
  const wrap = document.createElement("div");
  wrap.className = "card";
  const mk = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  const head = mk("h3", null, "Analytika arbitráže");
  wrap.appendChild(head);

  if (!data || data.available !== true) {
    wrap.appendChild(mk("div", "feed-foot",
      "História arbitráže nie je k dispozícii (chýba databáza alebo tabuľka epizód)."));
    container.appendChild(wrap);
    return;
  }

  const roi = data.roi || {};
  const tileBox = mk("div", "bw-tiles");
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
    const box = mk("div");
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
  wrap.appendChild(table("Ako epizódy skončili (exspirácia verzus ukončenie)",
    [["Druh konca", 0], ["Epizód", 1]], endRows));
  wrap.appendChild(table("Príčiny konca",
    [["Príčina", 0], ["Epizód", 1]], causeRows));
  wrap.appendChild(table("Revalidácia — posledný stav epizódy",
    [["Stav", 0], ["Epizód", 1]], rvRows));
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

if (typeof window !== "undefined") window.renderAnalytics = renderAnalytics;
