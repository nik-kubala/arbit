// Archív: historické skupiny arbitráží (/api/arb/history/browse), nedávne epizódy (/recent),
// detail skupiny (/group?stable=1) a epizódy (/episode). Iba čítanie — žiadne odkazy ani akcie
// na vklad; `active` tu znamená otvorenú epizódu v archíve, nie aktuálnu ponuku.
// API: mountArchive(root) → unmount(). Štýly: archive.css (triedy ax-*), ostatné z core/app.css.
import { h, api, ApiError, fmt, isNum, ico, btn, referenceBookBadge as bookBadge, bookInfo, sportInfo, emptyState, skeleton, openModal, render, clear } from "./core.js";
import { rowCells, rowBadge } from "./row_ui.js";
import {
  DEFAULT_FILTERS, SORTS, STATES, LIMITS, NATIVE_BOOKS, parseProfit, browseUrl, recentUrl,
  groupUrl, episodeUrl, facetList, stateLabel, statePill, kindLabel, endKindLabel,
  durationSec, legUpdatedAt, outcomeLabel, marketText, eventTitle, legsOf, eventOf,
} from "./archive_model.js";

const num = (v, d = 2) => (isNum(v) ? String(Math.round(v * 10 ** d) / 10 ** d) : "–");

export function mountArchive(root) {
  const S = {
    mode: "browse",
    filters: { ...DEFAULT_FILTERS, sports: [], excludeBooks: [] },
    rows: [], total: 0, nextCursor: null, asOf: null, sports: {},
    loading: true, loadingMore: false, seq: 0,
    err: null, notice: null, enabled: null,
    recent: { rows: [], total: 0, nextCursor: null, loading: false, loadingMore: false, err: null, loaded: false },
    detail: null,   // {groupKey, row, episodes, total, nextCursor, loading, loadingMore, err}
  };
  let alive = true;
  // Modály epizód otvorené týmto mountom; unmount ich musí zavrieť, inak overlay prežije odchod z routy.
  const episodeDialogs = new Set();
  // Poradie požiadaviek na prechody je spoločné pre celý mount, nie per modal: zdieľaný objekt
  // epizódy smie prevziať počet len z najnovšej požiadavky, takže oneskorená staršia odpoveď
  // nevráti kartu na nižší počet (7 → 5).
  const episodeLoadSeq = new WeakMap();
  const isDefault = (f) => !f.q.trim() && !f.sports.length && !f.excludeBooks.length && !f.minProfit && !f.maxProfit
    && f.live === "all" && f.endKind === "all" && !f.bookmaker
    && f.state === DEFAULT_FILTERS.state && f.sort === DEFAULT_FILTERS.sort;
  const resetFilters = () => {
    S.filters = { ...DEFAULT_FILTERS, sports: [], excludeBooks: [] };
  };

  // ------------------------------------------------------------------------------------------ kostra
  const filtersEl = h("div", { class: "ax-filters card" });
  const sportsEl = h("div", { class: "ax-sports" });
  const booksEl = h("div", { class: "ax-books" });
  const minIn = h("input", { class: "input", id: "axMin", type: "text", inputmode: "decimal", placeholder: "napr. 2,5" });
  const maxIn = h("input", { class: "input", id: "axMax", type: "text", inputmode: "decimal", placeholder: "napr. 10" });
  const searchIn = h("input", { class: "input", type: "search", maxlength: 160, placeholder: "Zápas alebo súťaž" });
  const profitErrEl = h("div", { class: "ax-profit-err", hidden: true });
  const stateSel = h("select", { class: "select", id: "axState", "aria-label": "Stav" },
    [...STATES, ["invalid", "Ukončené epizódy"], ["interrupted", "Prerušené"]].map(([v, l]) => h("option", { value: v }, l)));
  const sortSel = h("select", { class: "select", id: "axSort", "aria-label": "Zoradiť" },
    SORTS.map(([v, l]) => h("option", { value: v }, l)));
  const limitSel = h("select", { class: "select", id: "axLimit", "aria-label": "Počet na stranu" },
    LIMITS.map((v) => h("option", { value: String(v) }, fmt.num(v))));
  const extraFilters = [
    ["live", "Režim", [["all", "Všetky"], ["prematch", "Pred zápasom"], ["live", "Naživo"]]],
    ["endKind", "Výsledok epizódy", [["all", "Všetky"], ["expired", "Expirovala"], ["ended", "Ukončená"],
      ["rejected", "Zamietnutá"], ["active", "Otvorená"], ["interrupted", "Prerušená"]]],
    ["bookmaker", "Obsahuje stávkovku", [["", "Všetky"], ...NATIVE_BOOKS.map(([key, native]) => [native, bookInfo(key).name])]],
  ].map(([key, label, options]) => {
    const select = h("select", { class: "select", "aria-label": label },
      options.map(([value, name]) => h("option", { value }, name)));
    select.onchange = () => { S.filters[key] = select.value; loadFirst(); };
    return { key, select, field: h("label", { class: "field" }, h("span", { class: "lbl" }, label), select) };
  });
  const footEl = h("div", { class: "ax-foot" });
  const filterToggle = h("button", { class: "btn small ax-filter-toggle", type: "button", "aria-expanded": "false", "aria-controls": "ax-filter-fields" });
  const filterFields = h("div", { class: "ax-filter-fields", id: "ax-filter-fields" },
    h("div", { class: "field" }, h("span", { class: "lbl" }, "Športy"), sportsEl),
    h("div", { class: "field" }, h("span", { class: "lbl" }, "Vylúčiť stávkovky"),
      h("div", { class: "ax-hint" }, "Skryje skupiny, ktorých niektorá noha patrí vylúčenej stávkovke."), booksEl),
    h("label", { class: "field" }, h("span", { class: "lbl" }, "Hľadať v archíve"), searchIn),
    h("div", { class: "ax-row2" },
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Min. ROI %"), minIn),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Max. ROI %"), maxIn),
      extraFilters.map(({ field }) => field),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Stav"), stateSel),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Zoradiť"), sortSel),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Na stranu"), limitSel)),
    profitErrEl, footEl);
  function setFiltersOpen(open) {
    filterToggle.setAttribute("aria-expanded", String(open));
    filtersEl.classList.toggle("ax-filters-open", open);
  }
  filterToggle.addEventListener("click", () => setFiltersOpen(filterToggle.getAttribute("aria-expanded") !== "true"));
  filtersEl.append(filterToggle, filterFields);

  const headEl = h("div", { class: "ax-head" });
  const listEl = h("div", { class: "ax-list" });
  const detailEl = h("section", { class: "ax-detail card", "aria-label": "Detail skupiny" });
  const root2 = h("div", { class: "ax page fill" },
    headEl,
    h("div", { class: "ax-grid" },
      h("div", { class: "ax-left" }, filtersEl, listEl),
      detailEl));
  root.append(root2);

  // ------------------------------------------------------------------------------------------ filtre
  let filterTimer;
  function profitError() {
    const lo = parseProfit(S.filters.minProfit), hi = parseProfit(S.filters.maxProfit);
    if (Number.isNaN(lo) || Number.isNaN(hi)) return "Zadajte číselné ROI v percentách (napr. 2,5).";
    if (lo !== null && hi !== null && lo > hi) return "Minimálne ROI nesmie presiahnuť maximálne.";
    return null;
  }
  [minIn, maxIn, searchIn].forEach((inp) => inp.addEventListener("input", () => {
    clearTimeout(filterTimer);
    S.filters[inp === searchIn ? "q" : inp === minIn ? "minProfit" : "maxProfit"] = inp.value;
    const err = profitError();
    profitErrEl.hidden = !err; profitErrEl.textContent = err || "";
    invalidateBrowse();
    paintHead(); paintFoot(); paintList();
    if (!err) filterTimer = setTimeout(() => { if (alive) loadFirst(); }, 350);
  }));
  stateSel.addEventListener("change", () => { S.filters.state = stateSel.value; loadFirst(); });
  sortSel.addEventListener("change", () => { S.filters.sort = sortSel.value; loadFirst(); });
  limitSel.addEventListener("change", () => { S.filters.limit = Number(limitSel.value) || 20; loadFirst(); });

  function paintSports() {
    const sel = new Set(S.filters.sports);
    const facets = facetList(S.sports, sel);
    clear(sportsEl);
    if (!facets.length) { sportsEl.append(h("span", { class: "muted small" }, "Zatiaľ bez športov.")); return; }
    facets.forEach(({ key, count, selected }) => {
      const b = h("button", {
        class: `chip ax-chip ${selected ? "on" : ""}`, type: "button", "aria-pressed": String(selected),
        title: `Šport: ${key}`,
        onclick: () => {
          S.filters.sports = selected ? S.filters.sports.filter((x) => x !== key) : [...S.filters.sports, key];
          paintSports(); paintFoot(); loadFirst();
        },
      }, ico(sportInfo(key).icon, { size: 14 }), sportInfo(key).label,
        h("span", { class: "chip-n num" }, fmt.num(count)));
      sportsEl.append(b);
    });
  }
  function paintBooks() {
    clear(booksEl);
    NATIVE_BOOKS.forEach(([key, native]) => {
      const excluded = S.filters.excludeBooks.includes(key);
      const b = h("button", {
        class: `chip ax-chip ax-bookchip ${excluded ? "on" : ""}`, type: "button",
        "aria-pressed": String(excluded), title: `${bookInfo(key).name} (${native}): ${excluded ? "vylúčená z výsledku" : "zahrnutá"}`,
        onclick: () => {
          S.filters.excludeBooks = excluded
            ? S.filters.excludeBooks.filter((x) => x !== key) : [...S.filters.excludeBooks, key];
          paintBooks(); paintFoot(); loadFirst();
        },
      }, bookBadge(key, { size: "md" }));
      booksEl.append(b);
    });
  }
  function paintFoot() {
    filterToggle.textContent = isDefault(S.filters) && S.filters.limit === DEFAULT_FILTERS.limit
      ? "Filtre archívu" : "Filtre archívu · upravené";
    clear(footEl);
    footEl.append(
      isDefault(S.filters)
        ? h("span", { class: "muted small" }, "Predvolene: skupiny bez aktívnej epizódy.")
        : btn("Zrušiť filtre", { icon: "x", cls: "ghost sm", onClick: () => { resetFilters(); paintFilters(); loadFirst(); } }),
      h("span", { class: "spacer" }),
      h("span", { class: "muted small" }, S.mode === "recent" ? "Filter platí len pre skupiny." : ""));
  }
  function paintFilters() {
    minIn.value = S.filters.minProfit; maxIn.value = S.filters.maxProfit;
    searchIn.value = S.filters.q;
    stateSel.value = S.filters.state; sortSel.value = S.filters.sort;
    for (const { key, select } of extraFilters) select.value = S.filters[key];
    limitSel.value = String(S.filters.limit || 20);
    const err = profitError(); profitErrEl.hidden = !err; profitErrEl.textContent = err || "";
    paintSports(); paintBooks(); paintFoot();
  }

  // ------------------------------------------------------------------------------------------ hlavička
  function paintHead() {
    clear(headEl);
    const modeBtn = (mode, label, ic) => h("button", {
      class: S.mode === mode ? "on" : "", type: "button", "aria-pressed": String(S.mode === mode),
      onclick: () => { if (S.mode !== mode) { S.mode = mode; root2.classList.remove("ax-open"); S.detail = null; paintDetail(); paintHead(); paintList(); if (mode === "recent" && !S.recent.loaded) loadRecent(); } },
    }, ico(ic, { size: 14 }), label);
    headEl.append(
      h("div", { class: "ax-title" },
        h("h1", ico("database", { size: 20 }), " Archív"),
        h("p", { class: "muted" }, "História skupín arbitráží — iba na čítanie. Otvorená epizóda v archíve nie je aktuálna ponuka a kurzy sa tu neoverujú ani nevkladajú.")),
      h("div", { class: "ax-seg", role: "group", "aria-label": "Zdroj zoznamu" },
        modeBtn("browse", "Skupiny", "list"), modeBtn("recent", "Nedávne epizódy", "clock")),
      h("div", { class: "ax-headmeta" },
        S.mode === "browse" && isNum(S.total) ? h("span", { class: "chip" }, "skupín: ", h("b", { class: "num" }, fmt.num(S.total))) : null,
        S.mode === "browse" && isNum(S.asOf) ? h("span", { class: "chip", title: "Čas zmrazenej snímky prvej strany" }, "snímka k ", h("b", fmt.dateTime(S.asOf))) : null,
        S.mode === "recent" && isNum(S.recent.total) ? h("span", { class: "chip" }, "epizód: ", h("b", { class: "num" }, fmt.num(S.recent.total))) : null));
    if (S.notice) headEl.append(h("div", { class: "banner warn ax-notice" }, ico("warn", { size: 16 }), h("div", S.notice)));
    filtersEl.hidden = S.mode !== "browse";
  }

  // ------------------------------------------------------------------------------------------ malé prvky
  const statePillEl = (state) => state
    ? h("span", { class: `pill ${statePill(state)}`, title: "Stav epizódy v archíve" }, stateLabel(state)) : null;
  const verChip = (label, v) => v === true
    ? h("span", { class: "pill ok" }, ico("check", { size: 12 }), `${label} overené`)
    : v === false ? h("span", { class: "pill warn" }, ico("warn", { size: 12 }), `${label} neoverené`) : null;

  function legsMini(legs) {
    if (!legs?.length) return h("div", { class: "muted small" }, "Bez zaznamenaných nôh.");
    return h("div", { class: "ax-legs" }, legs.map((l) => h("div", { class: "ax-leg" },
      bookBadge(l.bookmaker || "?", { size: "sm" }),
      h("span", { class: "ax-leg-sel" }, outcomeLabel(l)),
      h("span", { class: "ax-leg-price num" }, fmt.odds(l.price)),
      isNum(l.stake) ? h("span", { class: "muted num" }, fmt.eur(l.stake)) : null)));
  }
  function legsTable(legs) {
    if (!legs?.length) return h("div", { class: "muted small" }, "Bez zaznamenaných nôh.");
    return h("table", { class: "tbl compact" },
      h("thead", h("tr", h("th", "Výber"), h("th", "Stávkovka"), h("th", "Trh"), h("th", { class: "r" }, "Kurz"), h("th", { class: "r" }, "Vklad"), h("th", "Aktualizované"))),
      h("tbody", legs.map((l) => {
        const upd = legUpdatedAt(l);
        return h("tr",
          h("td", h("b", outcomeLabel(l)), l.outcome && l.selection_name ? h("span", { class: "muted" }, ` (${l.outcome})`) : null),
          h("td", bookBadge(l.bookmaker || "?", { size: "sm" })),
          h("td", { class: "muted" }, l.market_name || l.market || "–"),
          h("td", { class: "r num" }, fmt.odds(l.price)),
          h("td", { class: "r num" }, isNum(l.stake) ? fmt.eur(l.stake) : "–"),
          h("td", { class: "num muted" }, upd ? fmt.dateTime(upd) : "–"));
      })));
  }

  const focusFilters = () => {
    setFiltersOpen(true);
    minIn.focus();
  };

  function errBanner(e, onRetry, onNarrow) {
    const code = (e && e.body && e.body.error) || "";
    if (e && e.status === 503) return h("div", { class: "banner bad" }, ico("warn", { size: 16 }),
      h("div", h("b", "Archív je momentálne nedostupný (503 archive_unavailable)."),
        h("div", "Výsledok sa nezobrazuje ako nula nájdených skupín.")),
      btn("Skúsiť znova", { icon: "refresh", cls: "sm", onClick: onRetry }));
    if (e && e.status === 413) return h("div", { class: "banner warn" }, ico("warn", { size: 16 }),
      h("div", h("b", "Príliš široký filter (413 snapshot_too_large)."),
        h("div", onNarrow
          ? "Výsledok sa nezmestí do zmrazenej snímky archívu. Zúžte filtre; nový dotaz sa odošle až po zmene filtra."
          : "Výsledok sa nezmestí do zmrazenej snímky archívu — nejde o úplný ani prázdny výsledok.")),
      onNarrow ? btn("Zúžiť filtre", { cls: "sm", onClick: onNarrow }) : null);
    if (e && e.status === 400) return h("div", { class: "banner bad" }, ico("warn", { size: 16 }),
      h("div", h("b", "Server zamietol požiadavku (400)."), h("div", { class: "mono" }, code || "neplatné parametre")),
      btn("Skúsiť znova", { icon: "refresh", cls: "sm", onClick: onRetry }));
    return h("div", { class: "banner bad" }, ico("warn", { size: 16 }),
      h("div", h("b", "Archív sa nepodarilo načítať."), h("div", { class: "muted" }, String((e && e.message) || e || ""))),
      btn("Skúsiť znova", { icon: "refresh", cls: "sm", onClick: onRetry }));
  }

  // ------------------------------------------------------------------------------------------ browse
  function browseRowEl(row) {
    const ev = eventOf(row);
    const dur = durationSec(row, S.asOf);
    return h("button", {
      class: `arb-row ref-row ${S.detail?.groupKey === row.group_key ? "sel" : ""}`, type: "button",
      "aria-label": `Detail skupiny ${eventTitle(ev, row.label || row.key)}`,
      onclick: () => openGroup(row),
    },
      rowCells({ ...row, event: { ...ev, sport: ev.sport || row.sport, home: ev.home || eventTitle(ev, row.label || row.key) },
        legs: legsOf(row).map((leg) => ({ ...leg, book: leg.bookmaker })) }, {
        now: S.asOf, ageText: dur === null ? "—" : fmt.age(dur), ageTitle: "Trvanie zaznamenanej skupiny",
        badges: [rowBadge("História", "warn"), statePillEl(row.state)], market: marketText(row) || row.sport || "",
        roiTitle: "Historické ROI, nie aktuálny kurz",
      }));
  }

  function applyPage(d, first) {
    S.enabled = d.enabled !== false;
    if (!S.enabled) { S.rows = []; S.total = 0; S.nextCursor = null; return; }
    if (first) {
      S.rows = d.rows || []; S.asOf = isNum(d.as_of) ? d.as_of : null;
    } else {
      S.rows = [...S.rows, ...(d.rows || [])];
    }
    S.total = isNum(d.total) ? d.total : S.rows.length;
    S.nextCursor = d.next_cursor || null;
    if (d.sports && typeof d.sports === "object") S.sports = d.sports;
    S.err = null;
  }
  function invalidateBrowse() {
    S.seq++;
    S.rows = []; S.total = null; S.nextCursor = null; S.asOf = null; S.enabled = null;
    S.loading = !profitError(); S.loadingMore = false; S.err = null; S.notice = null;
    if (S.detail) closeDetail();
  }
  async function loadFirst(notice = null) {
    clearTimeout(filterTimer);
    if (profitError()) return;
    invalidateBrowse();
    const seq = S.seq;
    S.loading = true; S.loadingMore = false; S.err = null; S.notice = notice;
    paintHead(); paintList();
    try {
      const d = await api.get(browseUrl(S.filters));
      if (!alive || seq !== S.seq) return;
      applyPage(d, true);
    } catch (e) {
      if (!alive || seq !== S.seq) return;
      S.err = e;
      // Prvá strana sa nenačítala: hlásenie o obnove snímky by tvrdilo stav, ktorý neplatí.
      S.notice = null;
    } finally {
      if (alive && seq === S.seq) S.loading = false;
    }
    if (!alive || seq !== S.seq) return;
    paintHead(); paintSports(); paintFoot(); paintList();
  }
  async function loadMore() {
    if (!S.nextCursor || S.loading || S.loadingMore) return;
    const seq = S.seq, cursor = S.nextCursor;
    S.loadingMore = true; paintList();
    try {
      const d = await api.get(browseUrl(S.filters, cursor));
      if (!alive || seq !== S.seq) return;
      if (d.enabled === false || d.as_of !== S.asOf || d.total !== S.total ||
          (d.next_cursor && d.next_cursor.split(".")[0] !== cursor.split(".")[0])) {
        loadFirst("Archív sa obnovil. Zobrazuje sa prvá strana novej snímky.");
        return;
      }
      applyPage(d, false);
    } catch (e) {
      if (!alive || seq !== S.seq) return;
      if (e instanceof ApiError && e.status === 410) {
        // Snímka expirovala: od prvej strany, staré strany sa s novou nemiešajú.
        loadFirst("Platnosť snímky archívu uplynula. Zobrazuje sa prvá strana novej snímky.");
        return;
      }
      S.err = e;
      if (e instanceof ApiError && e.status === 413) S.nextCursor = null;
    } finally {
      if (alive && seq === S.seq) S.loadingMore = false;
    }
    if (!alive || seq !== S.seq) return;
    paintHead(); paintList();
    listEl.querySelector("[data-ax-more]")?.focus({ preventScroll: true });
  }

  // ------------------------------------------------------------------------------------------ recent
  async function loadRecent(more = false) {
    const R = S.recent;
    if (R.loading || R.loadingMore || (more && !R.nextCursor)) return;
    R.loading = !more; R.loadingMore = more; R.err = null;
    if (S.mode === "recent") paintList();
    try {
      const d = await api.get(recentUrl(more ? R.nextCursor : null, 20));
      if (!alive) return;
      R.enabled = d.enabled !== false;
      R.rows = more ? [...R.rows, ...(d.rows || [])] : (d.rows || []);
      R.total = isNum(d.total) ? d.total : R.rows.length;
      R.nextCursor = d.next_cursor || null;
      R.loaded = true; R.err = null;
    } catch (e) {
      if (!alive) return;
      if (more && e instanceof ApiError && e.status === 400) {
        R.rows = []; R.nextCursor = null; R.loaded = false;
        // Po finally obnov len raz (ďalšia požiadavka je bez kurzora).
        queueMicrotask(() => { if (alive) loadRecent(); });
        return;
      }
      R.err = e;
    } finally {
      if (!alive) return;
      if (more) R.loadingMore = false; else R.loading = false;
    }
    if (!alive) return;
    paintHead(); paintList();
  }

  // ------------------------------------------------------------------------------------------ epizódy (detail skupiny + recent)
  function episodeCard(ep, { fromRecent = false } = {}) {
    const ev = eventOf(ep);
    const endBits = [];
    if (ep.end_kind) endBits.push(endKindLabel(ep.end_kind));
    if (ep.end_cause) endBits.push(String(ep.end_cause));
    if (ep.reason) endBits.push(String(ep.reason));
    return h("div", { class: "ax-ep card" },
      h("div", { class: "ax-ep-top" },
        h("span", { class: "mono muted" }, `#${ep.id}`),
        statePillEl(ep.state),
        h("span", { class: "ax-ep-roi num" }, fmt.roi(ep.profit)),
        isNum(ep.best_profit) && ep.best_profit !== ep.profit
          ? h("span", { class: "muted small" }, `najlepšie ${fmt.roi(ep.best_profit)}`) : null,
        h("span", { class: "spacer" }),
        verChip("Identita", ep.identity_verified), verChip("Publikácia", ep.publication_verified)),
      h("div", { class: "ax-ep-title" }, eventTitle(ev, ep.key)),
      h("div", { class: "ax-ep-meta muted" },
        ico(sportInfo(ep.sport).icon, { size: 13 }), ` ${sportInfo(ep.sport).label}`,
        isNum(ep.since) ? ` · začiatok ${fmt.dateTime(ep.since)}` : "",
        isNum(ep.last_seen) ? ` · posledný záznam ${fmt.dateTime(ep.last_seen)}` : "",
        isNum(ep.ended_at) ? ` · koniec ${fmt.dateTime(ep.ended_at)}` : "",
        isNum(ep.transitions_count) ? ` · prechody: ${fmt.num(ep.transitions_count)}` : ""),
      endBits.length ? h("div", { class: "ax-ep-end" }, endBits.join(" · ")) : null,
      legsMini(legsOf(ep)),
      h("div", { class: "ax-ep-act" },
        btn("Detail skupiny", { icon: "list", cls: "sm ghost", onClick: () => openGroup(ep) }),
        btn("Prechody epizódy", { icon: "activity", cls: "sm", onClick: () => openEpisode(ep) })));
  }

  // ------------------------------------------------------------------------------------------ detail skupiny
  async function loadGroup(first = true) {
    const D = S.detail;
    if (!D) return;
    const seq = (D.seq = (D.seq || 0) + 1);
    if (first) { D.loading = true; D.err = null; }
    else { if (!D.nextCursor || D.loadingMore) return; D.loadingMore = true; }
    paintDetail();
    try {
      const d = await api.get(groupUrl(D.groupKey, first ? null : D.nextCursor, 20));
      if (!alive || !S.detail || S.detail !== D || seq !== D.seq) return;
      D.episodes = first ? (d.episodes || []) : [...D.episodes, ...(d.episodes || [])];
      D.total = isNum(d.total) ? d.total : D.episodes.length;
      D.nextCursor = d.next_cursor || null;
      D.err = null;
    } catch (e) {
      if (!alive || !S.detail || S.detail !== D || seq !== D.seq) return;
      D.err = e;
    } finally {
      if (alive && S.detail === D && seq === D.seq) { D.loading = false; D.loadingMore = false; }
    }
    if (!alive || !S.detail || S.detail !== D || seq !== D.seq) return;
    paintDetail(); paintList();
  }
  function openGroup(rowOrEp) {
    const groupKey = rowOrEp.group_key;
    if (!groupKey) return;
    S.mode = "browse";
    S.detail = {
      groupKey, row: rowOrEp, episodes: [], total: 0, nextCursor: null,
      loading: true, loadingMore: false, err: null, seq: 0,
    };
    root2.classList.add("ax-open");
    paintHead(); paintList(); paintDetail();
    loadGroup(true);
  }
  function closeDetail() {
    S.detail = null;
    root2.classList.remove("ax-open");
    paintDetail(); paintList();
  }
  function paintDetail() {
    clear(detailEl);
    const D = S.detail;
    if (!D) {
      detailEl.append(emptyState("Detail skupiny", "Vyberte skupinu zo zoznamu — zobrazia sa jej epizódy od najnovšej.", "search"));
      return;
    }
    const rep = D.episodes[0] || D.row || {};
    const ev = eventOf(rep);
    const anyActive = D.episodes.some((e) => e.state === "active")
      || (D.row && D.row.state === "active");
    const head = h("div", { class: "ax-det-head" },
      btn("Späť na zoznam", { icon: "left", cls: "ghost sm ax-back", onClick: closeDetail }),
      h("div", { class: "ax-det-title" },
        h("h2", eventTitle(ev, D.row?.label || D.groupKey)),
        h("div", { class: "muted small" }, marketText(rep) || marketText(D.row) || ""),
        h("div", { class: "ax-chips" },
          statePillEl(rep.state), verChip("Identita", rep.identity_verified), verChip("Publikácia", rep.publication_verified))),
      h("div", { class: "ax-det-roi" },
        h("b", { class: "num" }, fmt.roi(isNum(D.row?.profit) ? D.row.profit : rep.profit)),
        h("span", "ROI")));
    const meta = h("dl", { class: "kv ax-kv" },
      h("dt", "Skupina (group_key)"), h("dd", { class: "mono ax-gk" }, D.groupKey),
      D.row?.key ? [h("dt", "Kľúč"), h("dd", { class: "mono" }, String(D.row.key))] : null,
      isNum(D.row?.since) ? [h("dt", "Prvý výskyt skupiny"), h("dd", fmt.dateTime(D.row.since))] : null,
      isNum(D.row?.last_seen) ? [h("dt", "Posledný záznam skupiny"), h("dd", fmt.dateTime(D.row.last_seen))] : null,
      isNum(D.row?.best_profit) ? [h("dt", "Najlepšie ROI skupiny"), h("dd", { class: "num" }, fmt.roi(D.row.best_profit))] : null,
      [h("dt", "Epizód"), h("dd", { class: "num" }, D.loading ? "…" : fmt.num(D.total))]);
    const bodyKids = [
      head, meta,
      anyActive ? h("div", { class: "banner info" }, ico("info", { size: 16 }),
        h("div", "Otvorená epizóda v archíve je záznam z histórie — nie je to aktuálna ponuka a kurzy sa tu neoverujú.")) : null,
    ];
    if (D.loading && !D.episodes.length) {
      bodyKids.push(skeleton(4));
    } else if (D.err && !D.episodes.length) {
      bodyKids.push(errBanner(D.err, () => loadGroup(true)));
    } else if (!D.episodes.length) {
      bodyKids.push(h("div", { class: "muted" }, "Skupina nemá žiadne epizódy."));
    } else {
      bodyKids.push(h("div", { class: "ax-eps" }, D.episodes.map((ep) => episodeCard(ep))));
      if (D.err) bodyKids.push(errBanner(D.err, () => loadGroup(false)));
      if (D.nextCursor) {
        bodyKids.push(h("div", { class: "ax-foot" },
          btn("Načítať ďalšie epizódy", { icon: "down", cls: "primary", disabled: D.loadingMore, onClick: () => loadGroup(false) }),
          h("span", { class: "muted small" }, `zobrazené ${fmt.num(D.episodes.length)} z ${fmt.num(D.total)}`)));
      } else {
        bodyKids.push(h("div", { class: "muted small ax-end" }, `Zobrazených ${fmt.num(D.episodes.length)} z ${fmt.num(D.total)} epizód.`));
      }
    }
    detailEl.append(h("div", { class: "ax-det-scroll" }, bodyKids));
  }

  // ------------------------------------------------------------------------------------------ epizóda (modal)
  function openEpisode(ep) {
    const bodyEl = h("div", { class: "ax-episode" }, skeleton(3));
    const st = { transitions: [], nextCursor: null, total: null, err: null, loading: true, seq: 0, closed: false };
    const modal = openModal({
      title: `Epizóda #${ep.id} — prechody`, body: bodyEl, wide: true,
      onClose: () => { st.closed = true; episodeDialogs.delete(modal); },
    });
    episodeDialogs.add(modal);
    // Zavretý (alebo odmontovaný) modal už nesmie kresliť ani prepisovať dáta epizódy.
    const stale = () => !alive || st.closed;
    const renderBody = () => {
      clear(bodyEl);
      const ev = eventOf(ep);
      const legs = legsOf(ep);
      const kids = [
        h("div", { class: "ax-ep-title" }, eventTitle(ev, ep.key)),
        h("dl", { class: "kv ax-kv" },
          h("dt", "Stav"), h("dd", stateLabel(ep.state)),
          isNum(ep.since) ? [h("dt", "Začiatok"), h("dd", fmt.dateTime(ep.since))] : null,
          isNum(ep.ended_at) ? [h("dt", "Koniec"), h("dd", fmt.dateTime(ep.ended_at))] : null,
          isNum(ep.profit) ? [h("dt", "ROI (posledný záznam)"), h("dd", { class: "num" }, fmt.roi(ep.profit))] : null,
          ep.end_kind ? [h("dt", "Ukončenie"), h("dd", `${endKindLabel(ep.end_kind)}${ep.end_cause ? ` (${ep.end_cause})` : ""}`)] : null,
          ep.reason ? [h("dt", "Dôvod"), h("dd", String(ep.reason))] : null,
          [h("dt", "Šport / fáza"), h("dd", `${sportInfo(ep.sport).label}${ep.live === true ? " · LIVE" : ep.live === false ? " · PREMATCH" : ""}`)]),
        h("div", { class: "ax-chips" }, statePillEl(ep.state), verChip("Identita", ep.identity_verified), verChip("Publikácia", ep.publication_verified)),
        h("h4", { class: "ax-sec" }, "Nohy (posledný záznam)"),
        legsTable(legs),
        h("div", { class: "muted small" }, "Časy nôh pochádzajú výlučne z poľa updated konkrétnej nohy — ak chýba, nezobrazuje sa."),
        h("h4", { class: "ax-sec" }, `Prechody${isNum(st.total) ? ` (${fmt.num(st.transitions.length)} z ${fmt.num(st.total)})` : ""}`),
      ];
      if (st.loading && !st.transitions.length) kids.push(skeleton(4));
      else if (st.err && !st.transitions.length) kids.push(errBanner(st.err, () => loadPage(true)));
      else if (!st.transitions.length) kids.push(h("div", { class: "muted" }, "Bez zaznamenaných prechodov."));
      else {
        kids.push(h("table", { class: "tbl compact" },
          h("thead", h("tr", h("th", "Čas"), h("th", "Druh"), h("th", "Stav"), h("th", { class: "r" }, "ROI"), h("th", "Dôvod"), h("th", "Revalidácia"))),
          h("tbody", st.transitions.map((t) => {
            const rv = t.revalidation;
            return h("tr",
              h("td", { class: "num" }, isNum(t.at) ? fmt.dateTime(t.at) : "–"),
              h("td", kindLabel(t.kind)),
              h("td", stateLabel(t.state)),
              h("td", { class: "r num" }, fmt.roi(t.profit)),
              h("td", { class: "muted" }, t.reason || t.end_cause || (t.end_kind ? endKindLabel(t.end_kind) : "") || "–"),
              h("td", { class: "muted" }, rv ? `${rv.status || "–"}${isNum(rv.confirmed_profit) ? ` · ${fmt.roi(rv.confirmed_profit)}` : ""}` : "–"));
          }))));
        if (st.err) kids.push(errBanner(st.err, () => loadPage(false)));
        if (st.nextCursor) kids.push(h("div", { class: "ax-foot" },
          btn("Načítať ďalšie prechody", { icon: "down", cls: "sm", disabled: st.loading, onClick: () => loadPage(false) })));
      }
      render(bodyEl, kids);
    };
    async function loadPage(first) {
      const seq = ++st.seq;
      const epSeq = (episodeLoadSeq.get(ep) || 0) + 1;
      episodeLoadSeq.set(ep, epSeq);
      st.loading = true; st.err = null;
      if (!first) renderBody();
      try {
        const d = await api.get(episodeUrl(ep.id, first ? null : st.nextCursor, 100));
        if (stale() || seq !== st.seq) return;
        st.transitions = first ? (d.transitions || []) : [...st.transitions, ...(d.transitions || [])];
        st.nextCursor = d.next_cursor || null;
        st.total = isNum(d.transitions_total) ? d.transitions_total : st.transitions.length;
        // Počet prechodov preberá iba najnovšia požiadavka na tú istú epizódu — oneskorená
        // staršia odpoveď ho nesmie prepísať nižšou hodnotou.
        if (epSeq === episodeLoadSeq.get(ep)) ep.transitions_count = st.total;
      } catch (e) {
        if (stale() || seq !== st.seq) return;
        st.err = e;
      } finally {
        if (!stale() && seq === st.seq) st.loading = false;
      }
      if (stale() || seq !== st.seq) return;
      renderBody();
    }
    renderBody();
    loadPage(true);
  }

  // ------------------------------------------------------------------------------------------ zoznam
  function paintList() {
    clear(listEl);
    if (S.mode === "recent") {
      const R = S.recent;
      if (R.enabled === false) {
        listEl.append(emptyState("Archív nie je zapnutý", "História arbitráží nie je v tomto behu dostupná.", "database"));
        return;
      }
      if (R.loading && !R.rows.length) { listEl.append(skeleton(5)); return; }
      if (R.err && !R.rows.length) { listEl.append(errBanner(R.err, () => loadRecent(false))); return; }
      if (!R.rows.length) {
        listEl.append(R.loaded || R.err
          ? emptyState("Žiadne nedávno ukončené epizódy", "Archív zatiaľ neobsahuje ukončené epizódy.", "clock")
          : skeleton(5));
        return;
      }
      listEl.append(h("div", { class: "muted small ax-note" },
        "Feed ukazuje epizódy podľa ukončenia — jedna skupina sa môže opakovať. Nie je to vstup na rezerváciu vkladu."));
      R.rows.forEach((ep) => listEl.append(episodeCard(ep, { fromRecent: true })));
      if (R.err) listEl.append(errBanner(R.err, () => loadRecent(true)));
      if (R.nextCursor) {
        listEl.append(h("div", { class: "ax-foot" },
          btn("Načítať ďalšie epizódy", { icon: "down", cls: "primary", disabled: R.loadingMore, onClick: () => loadRecent(true) }),
          h("span", { class: "muted small" }, `zobrazené ${fmt.num(R.rows.length)} z ${fmt.num(R.total)}`)));
      }
      return;
    }
    // browse
    if (profitError()) return;
    if (S.loading) { listEl.append(skeleton(6)); return; }
    if (S.err && !S.rows.length) { listEl.append(errBanner(S.err, () => loadFirst(), focusFilters)); return; }
    if (S.enabled === false) {
      listEl.append(emptyState("Archív nie je zapnutý", "História arbitráží nie je v tomto behu dostupná.", "database"));
      return;
    }
    if (!S.rows.length && !S.loading) {
      const defaults = isDefault(S.filters);
      listEl.append(defaults
        ? emptyState("Žiadne skupiny bez aktívnej epizódy", "Pre celú históriu vyberte v poli Stav možnosť Všetky stavy.", "search")
        : emptyState("Žiadne skupiny nevyhovujú filtrom", "Rozšírte filtre (ROI, šport, stav) alebo ich zrušte.", "search"));
      if (!defaults) {
        listEl.append(h("div", { class: "ax-foot" },
          btn("Zrušiť filtre", { icon: "x", onClick: () => { resetFilters(); paintFilters(); loadFirst(); } })));
      }
      return;
    }
    if (S.err) listEl.append(errBanner(S.err, () => loadFirst(), focusFilters));
    S.rows.forEach((row) => listEl.append(browseRowEl(row)));
    if (S.nextCursor) {
      const more = btn(S.loadingMore ? "Načítavam…" : "Načítať ďalšie skupiny",
        { icon: "down", cls: "primary", disabled: S.loadingMore, onClick: loadMore });
      more.dataset.axMore = "1";
      listEl.append(h("div", { class: "ax-foot" }, more,
        h("span", { class: "muted small" }, `zobrazené ${fmt.num(S.rows.length)} z ${fmt.num(S.total)}`)));
    } else if (S.total > 0) {
      listEl.append(h("div", { class: "ax-end muted small" }, `Koniec zoznamu — všetkých ${fmt.num(S.total)} skupín (snímka k ${isNum(S.asOf) ? fmt.dateTime(S.asOf) : "–"}).`));
    }
  }

  // ------------------------------------------------------------------------------------------ štart
  paintFilters();
  paintHead();
  paintDetail();
  paintList();
  loadFirst();

  return () => {
    alive = false;
    clearTimeout(filterTimer);
    S.seq++;
    for (const m of episodeDialogs) m.close();
    clear(root);
  };
}
