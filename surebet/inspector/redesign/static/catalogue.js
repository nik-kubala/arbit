// Katalóg zápasov (admin): PLNÝ natívny strom z GET /api/tree?bk=<wire meno>
// (hub.tree – bez podmieneného GET/cache, vrátane odstránených a zápasov bez
// nedávnej zmeny) + operátorsky zjednotený pohľad z GET /api/odds?bk&q&limit
// (hub.odds). Výber zo zjednoteného zoznamu načíta GET /api/resolution?bk&fid
// (kontrakt EventParity v event_diag.js: `resolutionPath`, GET-only, bez
// filtrovania vyradených položiek) a natívnu diagnostiku cez
// renderEventDiagnostic({bookmaker, source, fixtureId, operator, get}).
// Operátorské prepínače (PREMATCH/LIVE/odstránené, šport, súťaž) a zjednotený
// pohľad sú viditeľné len s operátorskou schopnosťou (`operator` z app.js
// meta); neoperátorský náhľad ukáže len natívny katalóg ako predtým.
// Natívny detail a resolution preview majú oddelené kontajnery aj sekvencie
// načítania – zlyhanie jedného nikdy neshodí druhý.
import { api, btn, bookInfo, fmt, h, render, sportInfo } from "./core.js";
import { renderEventDiagnostic, resolutionPath } from "./event_diag.js";
import { FEED_BOOKS } from "./feed_browser.js";

const enc = encodeURIComponent;
export const CATALOGUE_PAGE = 50; // riadkov na stranu v jednej súťaži (ako klasika)
const MODES = ["all", "prematch", "live"];

export function cataloguePath(bookmaker) {
  if (!FEED_BOOKS.includes(bookmaker)) throw new TypeError("Unknown bookmaker");
  return `/api/tree?bk=${enc(bookmaker)}`;
}

/** GET /api/odds – q ako v klasike, limit clamp 1..5000 (server, hub.odds). */
export function oddsPath(bookmaker, { q = "", limit = 500 } = {}) {
  if (!FEED_BOOKS.includes(bookmaker)) throw new TypeError("Unknown bookmaker");
  const raw = Number(limit);
  const lim = Number.isFinite(raw) ? Math.max(1, Math.min(5000, Math.trunc(raw))) : 500;
  return `/api/odds?bk=${enc(bookmaker)}&q=${enc(String(q ?? ""))}&limit=${lim}`;
}

// Kľúč športu pre zoskupenie aj facet filtre: normalizovaný, inak surový názov.
export const sportKeyOf = (row) => String(row?.sport || row?.sport_raw || "");
const compOf = (row) => String(row?.comp || "");
const nameOf = (row) => row?.name || [row?.home, row?.away].filter(Boolean).join(" – ") || String(row?.id ?? "");

function assertCatalogue(data) {
  if (!Array.isArray(data?.events)) throw new TypeError("Missing catalogue events");
  for (const row of data.events) {
    if (typeof row?.src !== "string" || !row.src || typeof row.id !== "string" || !row.id)
      throw new TypeError("Missing catalogue event identity");
  }
  return data.events;
}

/**
 * Natívne riadky stromu po hľadaní a operátorských filtroch.
 * filters: {mode: all|prematch|live, removed: bool (default true = aj odstránené),
 *           sport: sportKeyOf, comp: názov súťaže}
 */
export function catalogueRows(data, search = "", filters = {}) {
  const events = assertCatalogue(data);
  const mode = filters?.mode ?? "all";
  if (!MODES.includes(mode)) throw new TypeError("Unknown catalogue mode");
  const includeRemoved = filters?.removed !== false;
  const sport = filters?.sport ? String(filters.sport) : "";
  const comp = filters?.comp ? String(filters.comp) : "";
  const query = String(search ?? "").trim().toLocaleLowerCase("sk");
  return events.filter((row) => {
    if (mode === "live" && !row.live) return false;
    if (mode === "prematch" && row.live) return false;
    if (!includeRemoved && row.removed != null) return false;
    if (sport && sportKeyOf(row) !== sport) return false;
    if (comp && compOf(row) !== comp) return false;
    return !query || [row.name, row.home, row.away, row.comp, row.sport, row.sport_raw,
      sportInfo(sportKeyOf(row)).label, row.id]
      .some((value) => typeof value === "string" && value.toLocaleLowerCase("sk").includes(query));
  });
}

/** Jedinečné hodnoty facety ("sport" = sportKeyOf, "comp" = comp); prázdne von. */
export function facetValues(rows, field) {
  const key = field === "sport" ? sportKeyOf : field === "comp" ? compOf : null;
  if (!key) throw new TypeError("Unknown catalogue facet");
  return [...new Set((rows || []).map((r) => key(r)).filter(Boolean))].sort();
}

// Poradie riadkov ako klasika: odstránené posledné, LIVE prvé, potom štart, názov.
const evOrder = (a, b) => ((a.removed != null) - (b.removed != null)) || ((b.live ? 1 : 0) - (a.live ? 1 : 0)) ||
  ((a.start ?? Infinity) - (b.start ?? Infinity)) || nameOf(a).localeCompare(nameOf(b), "sk");

/** Zoskupenie šport → súťaž; športy zoradené podľa počtu (počítadlá LIVE bez odstránených). */
export function groupCatalogue(rows) {
  const sports = new Map();
  for (const row of rows || []) {
    const sk = sportKeyOf(row);
    let sp = sports.get(sk);
    if (!sp) sports.set(sk, (sp = { sportKey: sk, name: sportInfo(sk).label, count: 0, liveCount: 0, comps: new Map() }));
    sp.count++;
    if (row.live && row.removed == null) sp.liveCount++;
    const ck = compOf(row) || "(bez súťaže)";
    if (!sp.comps.has(ck)) sp.comps.set(ck, []);
    sp.comps.get(ck).push(row);
  }
  return [...sports.values()]
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, "sk"))
    .map((sp) => ({
      ...sp,
      comps: [...sp.comps.entries()]
        .sort((a, b) => a[0].localeCompare(b[0], "sk"))
        .map(([comp, rs]) => ({ comp, rows: [...rs].sort(evOrder) })),
    }));
}

function assertOdds(data) {
  if (!Array.isArray(data?.events)) throw new TypeError("Missing odds events");
  return data.events;
}

const num = (v) => (Number.isFinite(+v) ? +v : 0);

/**
 * Normalizované riadky GET /api/odds (hub.odds). `excluded` = server udáva
 * dôvod vyradenia zápasu – riadok OSTÁVA v prehľade aj v resolution výbere.
 */
export function oddsRows(data) {
  return assertOdds(data).map((row) => {
    const id = row?.id ?? row?.fixture_id;
    if (typeof id !== "string" || !id) throw new TypeError("Missing odds event identity");
    const streams = Array.isArray(row.streams) ? row.streams.map(String) : [];
    return {
      ...row, id,
      name: nameOf(row), home: row.home || "", away: row.away || "",
      sport: row.sport || "", sportRaw: row.sport_raw || "",
      comp: row.comp ?? row.competition ?? "", start: row.start ?? null,
      live: !!row.live, score: row.score || "", clock: row.clock || "",
      header: row.header || "", reason: row.reason || null,
      markets: num(row.markets), excludedMarkets: num(row.excluded_markets),
      streams, streamsTotal: streams.length, streamsAvailable: num(row.available_streams),
      excluded: !!row.reason,
    };
  });
}

export function oddsEventSelection(row, bookmaker = "") {
  const source = row?.header || row?.streams?.[0];
  if (!bookmaker || !source || !row.id) return null;
  return { bookmaker, source, fixtureId: row.id };
}

/** Čistý tvar resolution odpovede pre preview (nosiče + trhy + VYRADENÉ trhy). */
export function resolutionPreview(res) {
  if (!res || typeof res !== "object") return null;
  return {
    now: res.now ?? null, bookmaker: res.bookmaker || "", id: res.id || "",
    live: !!res.live, header: res.header || "", reason: res.reason || null,
    detail: res.detail || "", fixtureRejection: res.fixture_rejection || null,
    carriers: (res.carriers || []).map((c) => ({
      stream: c.stream || "", available: !!c.available, why: [...(c.why || [])],
      priority: c.priority ?? null, live: !!c.live, confirmedAt: c.confirmed_at ?? null,
      complete: !!c.complete, markets: num(c.markets), name: c.name || "",
    })),
    markets: (res.markets || []).map((m) => ({
      id: m.id || "", name: m.name || "", status: m.status || "", key: m.key ?? null,
      why: m.why || null, detail: m.detail || "", stream: m.stream || "",
      copies: [...(m.copies || [])], confirmedAt: m.confirmed_at ?? null,
      selections: (m.selections || []).map((s) => ({
        id: s.id || "", name: s.name || "", role: s.role || "",
        price: s.price ?? null, status: s.status || "", offered: !!s.offered,
      })),
    })),
    excluded: (res.excluded_markets || []).map((x) => ({
      id: x.id || "", reason: x.reason || "", detail: x.detail == null ? "" : String(x.detail),
      stream: x.stream || "", copies: [...(x.copies || [])],
    })),
  };
}

const priceText = (v) => (v == null || !Number.isFinite(+v) ? "–" : (+v).toFixed(2));

export function mountCatalogue(root, {
  fetchGet = (path) => api.get(path), bookmaker = FEED_BOOKS[0], operator = false,
  renderDiagnostic = renderEventDiagnostic,
} = {}) {
  const filters = { mode: "all", removed: true, sport: "", comp: "" };
  const book = h("select", { class: "select", "aria-label": "Stávkovka", "data-cat-book": "" },
    FEED_BOOKS.map((key) => h("option", { value: key }, bookInfo(key).name)));
  book.value = FEED_BOOKS.includes(bookmaker) ? bookmaker : FEED_BOOKS[0];
  const search = h("input", { class: "input", type: "search", "aria-label": "Hľadať zápas", placeholder: "Zápas, súťaž, šport alebo ID", "data-cat-search": "" });
  const modeBtns = MODES.map((m) => h("button", {
    class: `btn${filters.mode === m ? " primary" : ""}`, type: "button", "data-mode": m,
    "aria-pressed": filters.mode === m ? "true" : "false",
    onclick: (e) => {
      for (const b of modeBtns) { b.classList.toggle("primary", b === e.currentTarget); b.setAttribute("aria-pressed", String(b === e.currentTarget)); }
      filters.mode = m; resetPaging(); paint();
    },
  }, m === "all" ? "Všetko" : m === "prematch" ? "PREMATCH" : "LIVE"));
  const modeGroup = h("span", { class: "ax-foot", role: "group", "aria-label": "Režim zápasu", "data-cat-mode": "" }, ...modeBtns);
  const removedChk = h("input", { type: "checkbox", checked: true, "data-cat-removed": "" });
  const removedWrap = h("label", null, removedChk, " odstránené");
  const sportSel = h("select", { class: "select", "aria-label": "Šport", "data-cat-sport": "" });
  const compSel = h("select", { class: "select", "aria-label": "Súťaž", "data-cat-comp": "" });
  const refresh = btn("Obnoviť", { onClick: () => load() });
  refresh.setAttribute("data-cat-refresh", "");
  // Operátorské prepínače/facet filtre: neoperátorský náhľad ich nikdy nevidí.
  const operatorControls = h("span", { class: "ax-foot", "data-cat-operator-controls": "", hidden: operator ? null : true },
    modeGroup, removedWrap, sportSel, compSel);
  const count = h("p", { class: "muted", role: "status", "data-cat-count": "" });
  const tree = h("div", { "data-cat-tree": "" });
  const detail = h("div", { hidden: true, "data-cat-detail": "" });

  // --- zjednotený pohľad (len operátor) ------------------------------------
  const oddsSearch = h("input", { class: "input", type: "search", "aria-label": "Hľadať v zjednotených kurzoch", placeholder: "Zápas, tím, súťaž, ID…", "data-odds-search": "" });
  const oddsCount = h("span", { class: "muted", "data-odds-count": "" });
  const oddsList = h("div", { "data-odds-list": "" });
  for (const list of [tree, oddsList]) {
    list.style.maxHeight = "45vh";
    list.style.overflow = "auto";
  }
  const resolution = h("div", { hidden: true, "data-resolution": "" });
  const oddsSection = h("section", { "data-odds": "", hidden: operator ? null : true },
    h("h3", "Zjednotené kurzy"),
    h("p", { class: "muted" }, "Vyberte zápas a zobrazíte pôvod kurzov aj dôvody vyradenia trhov."),
    h("div", { class: "ax-foot" }, oddsSearch, oddsCount),
    oddsList, resolution);

  const view = h("section", { class: "card card-pad", "data-catalogue": "" }, h("h2", "Katalóg zápasov"),
    h("p", { class: "muted" }, "Zápasy evidované Inšpektorom vrátane zápasov bez nedávnej zmeny."),
    h("div", { class: "ax-foot" }, book, search, operatorControls, refresh),
    count, tree, oddsSection, detail);
  root.replaceChildren(view);

  let seq = 0, selected = 0, oddsSeq = 0, resSeq = 0;
  let catalogue = null;
  let facetsReady = false;
  const compLimits = new Map(); // "sport|comp" -> zobrazených riadkov
  const openSports = new Set(); // zbalené športy (default: ≤80 zápasov otvorené všetky)

  function resetPaging() { compLimits.clear(); }
  function syncFacetSelects() {
    // Možnosti patria celému stromu. Zmena výberu obnoví aj atribút selected;
    // pri písaní a stránkovaní necháme nezmenené možnosti v DOM.
    if (facetsReady && sportSel.selectedIndex >= 0 && compSel.selectedIndex >= 0 &&
        sportSel.value === filters.sport && compSel.value === filters.comp) return;
    facetsReady = false;
    const rows = catalogue?.events || [];
    for (const [sel, field] of [[sportSel, "sport"], [compSel, "comp"]]) {
      const cur = sel.value, values = facetValues(rows, field);
      if (cur && !values.includes(cur)) sel.value = "";
      const wanted = values.indexOf(sel.value);
      render(sel, h("option", { value: "" }, field === "sport" ? "Všetky športy" : "Všetky súťaže"),
        values.map((v, i) => h("option", { value: v, selected: i === wanted ? true : null }, field === "sport" ? sportInfo(v).label : v)));
      sel.value = cur && values.includes(cur) ? cur : "";
    }
    filters.sport = sportSel.value; filters.comp = compSel.value;
    facetsReady = true;
  }

  function paint() {
    if (!catalogue) return;
    syncFacetSelects();
    const rows = catalogueRows(catalogue, search.value, filters);
    const removedN = rows.filter((r) => r.removed != null).length;
    count.textContent = rows.length
      ? `Zápasy: ${rows.length} z ${catalogue.events.length}${removedN ? ` · odstránené: ${removedN}` : ""}`
      : "Žiadne zápasy pre tento výber.";
    if (!rows.length) { render(tree, h("p", { class: "muted", role: "status" }, "Žiadny zápas v katalógu.")); return; }
    const groups = groupCatalogue(rows);
    render(tree, ...groups.map((sp) => {
      const open = openSports.has(sp.sportKey);
      const lim = compLimits.get(sp.sportKey) || CATALOGUE_PAGE;
      const head = h("button", {
        class: "btn ghost", type: "button", "data-cat-sport-group": "", "data-sport": sp.sportKey,
        "aria-expanded": String(open),
        onclick: () => { openSports.has(sp.sportKey) ? openSports.delete(sp.sportKey) : openSports.add(sp.sportKey); paint(); },
      }, `${open ? "▾" : "▸"} ${sp.name}`, h("span", { class: "muted" },
        ` ${sp.count}${sp.liveCount ? ` · ${sp.liveCount} LIVE` : ""}`));
      if (!open) return h("div", null, head);
      return h("div", null, head, ...sp.comps.map((cp) => {
        const key = `${sp.sportKey}|${cp.comp}`;
        const shown = cp.rows.slice(0, compLimits.get(key) || lim);
        return h("div", { "data-cat-comp-group": "", "data-sport": sp.sportKey, "data-comp": cp.comp },
          h("h4", null, cp.comp, h("span", { class: "muted" }, ` (${cp.rows.length})`)),
          ...shown.map((row) => nativeRow(row)),
          cp.rows.length > shown.length
            ? btn(`Zobraziť ďalších ${Math.min(CATALOGUE_PAGE, cp.rows.length - shown.length)} z ${cp.rows.length - shown.length}`, { onClick: () => { compLimits.set(key, (compLimits.get(key) || lim) + CATALOGUE_PAGE); paint(); } })
            : null);
      }));
    }));
    // „Ďalších“ tlačidlá nesú data-cat-more pre QA (btn() atribút neberie).
    for (const b of tree.querySelectorAll("button")) if (/Zobraziť ďalších/.test(b.textContent || "")) b.setAttribute("data-cat-more", "");
  }

  function nativeRow(row) {
    const meta = [row.comp, sportInfo(sportKeyOf(row)).label, row.start ? fmt.dateTime(row.start) : null,
      row.live ? "LIVE" : null, row.removed != null ? "Odstránený z ponuky" : null,
      row.score, row.clock, row.status && row.status !== "open" ? row.status : null, row.src]
      .filter(Boolean).join(" · ");
    const b = btn(nameOf(row), { onClick: () => openNative(row) });
    b.setAttribute("data-cat-open", "");
    return h("div", { class: "card card-pad", "data-cat-row": "", "data-src": row.src, "data-fid": row.id,
      "data-live": row.live ? "true" : "false", "data-removed": row.removed != null ? "true" : "false" },
      b, h("p", { class: "muted small" }, meta));
  }

  function closeDetail() { selected++; detail.hidden = true; render(detail); }
  function closeResolution() { resSeq++; resolution.hidden = true; render(resolution); }

  async function openDiagnostic(selection, retry) {
    const request = ++selected;
    const result = h("div", { role: "status" }, "Načítavam detail…");
    detail.hidden = false;
    render(detail, btn("Zavrieť detail", { onClick: closeDetail }), result);
    detail.querySelector("button")?.focus();
    try {
      const content = await renderDiagnostic({ ...selection, operator, get: fetchGet, onRetry: retry });
      if (request === selected) render(result, content);
    } catch {
      if (request === selected) render(result,
        h("p", { class: "banner bad", role: "alert" }, "Detail zápasu sa nepodarilo zobraziť."),
        btn("Skúsiť znova", { onClick: retry }));
    }
  }
  function openNative(row) {
    closeResolution();
    openDiagnostic({ bookmaker: book.value, source: row.src, fixtureId: row.id }, () => openNative(row));
  }

  function oddsRowEl(row) {
    const b = btn(nameOf(row), { onClick: () => selectOdds(row) });
    b.setAttribute("data-odds-open", "");
    const meta = [
      row.live ? "LIVE" : row.start ? fmt.dateTime(row.start) : "bez začiatku",
      sportInfo(row.sport || row.sportRaw).label, row.comp,
      `${row.markets} trhov${row.excludedMarkets ? ` · ${row.excludedMarkets} vyradených` : ""}`,
      row.streamsTotal > 1 ? `${row.streamsAvailable}/${row.streamsTotal} prúdov` : null,
      row.reason ? `vyradený: ${row.reason}` : null,
    ].filter(Boolean).join(" · ");
    return h("div", { class: "card card-pad", "data-odds-row": "", "data-fid": row.id,
      "data-live": row.live ? "true" : "false", "data-excluded": row.excluded ? "true" : "false" },
      b,
      row.excluded ? h("span", { class: "pill bad" }, "vyradený") : null,
      h("p", { class: "muted small" }, meta));
  }

  function paintResolution(p) {
    function inspectStream(source) {
      openDiagnostic({ bookmaker: p.bookmaker, source, fixtureId: p.id, skipResolution: true }, () => inspectStream(source));
    }
    const carriers = p.carriers.length
      ? h("table", { class: "tbl", "data-resolution-carriers": "" },
          h("tr", null, h("th", "Prúd (server/inštancia/zdroj)"), h("th", "Dostupnosť"), h("th", "Režim"),
            h("th", "Potvrdené"), h("th", "Trhy"), h("th", "Priorita")),
          ...p.carriers.map((c) => h("tr", null,
            h("td", c.stream ? btn(c.stream, { onClick: () => inspectStream(c.stream) }) : "–",
              c.stream === p.header ? h("span", { class: "pill info" }, "hlavička") : null),
            h("td", c.available ? h("span", { class: "pill ok" }, "dostupný") : h("span", { class: "pill bad" }, "nedostupný"),
              c.why.length ? h("div", { class: "muted small" }, c.why.join(" · ")) : null),
            h("td", c.live ? "LIVE" : "PRE"),
            h("td", c.confirmedAt != null ? fmt.dateTime(c.confirmedAt) : "–"),
            h("td", `${c.markets}${c.complete ? "" : " (neúplný)"}`),
            h("td", c.priority == null ? "–" : String(c.priority)))))
      : h("p", { class: "muted", "data-resolution-carriers": "" }, "Žiadne nosiče.");
    const markets = p.markets.length
      ? h("div", { "data-resolution-markets": "" }, ...p.markets.map((m) => h("div", { class: "card card-pad" },
          h("b", m.name), " ",
          m.key ? h("span", { class: "pill ok" }, m.key) : h("span", { class: "pill warn" }, m.why || "mimo arbitráže"),
          h("div", { class: "muted small" }, [
            m.id, m.stream, m.detail, m.copies.length > 1 ? `kópie: ${m.copies.join(", ")}` : "",
            m.confirmedAt != null ? `potvrdené ${fmt.dateTime(m.confirmedAt)}` : "",
          ].filter(Boolean).join(" · ")),
          h("div", null, ...m.selections.map((s) =>
            h("div", { class: "muted" }, `${s.name} · ID ${s.id}${s.role ? ` → ${s.role}` : ""} · ${s.offered && s.status === "open" ? priceText(s.price) : "neponúkané"} (${s.status})`))))))
      : h("p", { class: "muted", "data-resolution-markets": "" }, "Žiadne zložené trhy.");
    const excluded = p.excluded.length
      ? h("table", { class: "tbl", "data-resolution-excluded": "" },
          h("tr", null, h("th", "Trh"), h("th", "Dôvod"), h("th", "Kópie")),
          ...p.excluded.map((x) => h("tr", null,
            h("td", x.id), h("td", x.reason, x.detail ? h("div", { class: "muted small" }, x.detail) : null),
            h("td", (x.copies.length ? x.copies.join(", ") : x.stream) || "–"))))
      : null;
    render(resolution,
      h("h3", `Rozlíšenie zápasu ${p.id}`),
      h("dl", { class: "kv" },
        h("dt", "Stávkovka · ID"), h("dd", `${p.bookmaker || book.value} · ${p.id}`),
        h("dt", "Hlavička"), h("dd", p.header || "–"),
        h("dt", "Dôvod"), h("dd", p.reason || "–"),
        h("dt", "Detail"), h("dd", p.detail || "–"),
        h("dt", "Vyradenie zápasu"), h("dd", p.fixtureRejection || "–")),
      p.reason ? h("p", { class: "banner bad", role: "alert" }, `Zápas sa do arbitráže nepoužije: ${p.reason}${p.detail ? ` – ${p.detail}` : ""}`) : null,
      h("h4", "Prúdy so zápasom"), carriers,
      excluded ? h("h4", `Vyradené trhy (${p.excluded.length})`) : null, excluded,
      h("h4", `Zjednotené trhy (${p.markets.length})`), markets);
  }

  async function selectOdds(row) {
    closeDetail();
    const request = ++resSeq;
    resolution.hidden = false;
    render(resolution, h("p", { role: "status" }, "Načítavam rozlíšenie…"));
    // Natívna diagnostika beží nezávisle od resolution (aj pre vyradený zápas).
    const selection = oddsEventSelection(row, book.value);
    if (selection) openDiagnostic({ ...selection, skipResolution: true }, () => selectOdds(row));
    else render(detail, h("p", { class: "banner warn", role: "alert" },
      "Zdroj zápasu nie je z evidencie zjednoteného zápasu známy – natívnu diagnostiku nie je možné otvoriť."));
    detail.hidden = false;
    try {
      const data = await fetchGet(resolutionPath(book.value, row.id));
      if (request !== resSeq) return;
      const p = resolutionPreview(data);
      if (!p) throw new TypeError("Missing resolution");
      paintResolution(p);
    } catch (e) {
      if (request !== resSeq) return;
      const missing = e?.status === 404;
      let retryBtn = null;
      if (!missing) { retryBtn = btn("Skúsiť znova", { onClick: () => selectOdds(row) }); retryBtn.setAttribute("data-resolution-retry", ""); }
      render(resolution,
        h("p", { class: `banner ${missing ? "warn" : "bad"}`, role: "alert" },
          missing ? "Zápas už v žiadnom prúde nie je." : `Rozlíšenie sa nepodarilo načítať: ${e?.message || "chyba siete"}`),
        retryBtn);
    }
  }

  async function loadOdds() {
    if (!operator) return;
    const request = ++oddsSeq;
    oddsCount.textContent = "";
    render(oddsList, h("p", { role: "status" }, "Načítavam zjednotené kurzy…"));
    try {
      const data = await fetchGet(oddsPath(book.value, { q: oddsSearch.value }));
      if (request !== oddsSeq) return;
      const rows = oddsRows(data);
      oddsCount.textContent = typeof data.total === "number" ? `${rows.length} z ${data.total}` : `${rows.length}`;
      render(oddsList, ...(rows.length ? rows.map(oddsRowEl)
        : [h("p", { class: "muted", role: "status" }, "Žiadny zápas v zjednotených kurzoch.")]));
    } catch (e) {
      if (request !== oddsSeq) return;
      const retry = btn("Skúsiť znova", { onClick: () => loadOdds() });
      retry.setAttribute("data-odds-retry", "");
      render(oddsList,
        h("p", { class: "banner bad", role: "alert" }, `Kurzy sa nepodarilo načítať: ${e?.message || "chyba siete"}`), retry);
    }
  }

  async function load() {
    const request = ++seq;
    closeDetail(); closeResolution();
    clearTimeout(oddsTimer);
    loadOdds();
    catalogue = null;
    resetPaging(); openSports.clear();
    render(tree, h("p", { role: "status" }, "Načítavam katalóg…"));
    count.textContent = "";
    try {
      const data = await fetchGet(cataloguePath(book.value));
      assertCatalogue(data);
      if (request !== seq) return;
      catalogue = data;
      facetsReady = false;
      // Rovnaká inicializácia ako klasika: ≤80 zápasov otvorí všetky športy.
      const sports = [...new Set(data.events.map(sportKeyOf))];
      (data.events.length <= 80 ? sports : sports.slice(0, 1)).forEach((s) => openSports.add(s));
      paint();
    } catch (e) {
      if (request !== seq) return;
      const retry = btn("Skúsiť znova", { onClick: () => load() });
      retry.setAttribute("data-cat-retry", "");
      render(tree,
        h("p", { class: "banner bad", role: "alert" }, `Katalóg sa nepodarilo načítať: ${e?.message || "chyba siete"}`), retry);
    }
  }

  // Zmena stávkovky zruší oba facety; vyčistiť treba aj DOM selecty, inak ich
  // syncFacetSelects() obnoví z predošlého stromu ako zdroj pravdy.
  book.addEventListener("change", () => {
    filters.sport = ""; filters.comp = ""; sportSel.value = ""; compSel.value = "";
    load();
  });
  search.addEventListener("input", () => { resetPaging(); paint(); });
  removedChk.addEventListener("change", () => { filters.removed = removedChk.checked; resetPaging(); paint(); });
  for (const sel of [sportSel, compSel]) {
    sel.addEventListener("change", () => { resetPaging(); paint(); });
  }
  let oddsTimer = null;
  oddsSearch.addEventListener("input", () => { clearTimeout(oddsTimer); oddsTimer = setTimeout(loadOdds, 250); });
  load();
  return () => { clearTimeout(oddsTimer); seq++; oddsSeq++; closeDetail(); closeResolution(); view.remove(); };
}
