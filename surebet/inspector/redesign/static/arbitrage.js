// Arbitráž: vľavo filtre + zoznam, vpravo detail vybranej príležitosti (vklady, zostatky, Kurzy inde, Detaily).
// Nikdy nesadzuje: „Pridať do BetTrackera“ iba založí evidenčný záznam (POST /api/app/bets).
import { h, api, ApiError, shared, fmt, isNum, timeFmt, ico, btn, referenceBookBadge as bookBadge, bookKey, bookInfo, sportInfo, emptyState, skeleton, toast, openModal, render, clear } from "./core.js";
import { rowCells, rowBadge } from "./row_ui.js";
import { suggest, linkedStakes, evaluate, supports, toCents, fromCents, validPrices, TIER_LABEL } from "./optimizer.js";
import {
  SORTS, START_OPTIONS, DEFAULT_FILTERS, applyFilters, sortRows, pickInitial, sportCounts, marketTitle, warnings, minSimilarity,
  duration, parseEur, eurText,
} from "./arbitrage_model.js";
import { readCurrent, readOperatorCurrent, selectionLabel } from "./current_model.js";
import { pendingReports, sendReport, dismissReport } from "./operator_reports.js";

const FILTER_KEY = "sb.arb.filters.v1";
const BUDGET_KEY = "sb.arb.budget.v1";
const PENDING_PREFIX = "sb.arb.pending-reservation.v1.";
const BUDGETS = [50, 100, 200, 500];
const POLL_MS = 5000;
const NARROW = window.matchMedia("(max-width: 940px)");

const loadJson = (k, d) => { try { return { ...d, ...JSON.parse(localStorage.getItem(k) || "{}") }; } catch { return d; } };
const rid = () => (crypto.randomUUID ? crypto.randomUUID() : `r${Date.now()}${Math.random().toString(16).slice(2)}`);

export function mount(root, ctx) {
  const mode = ctx.shared.get().meta?.mode;
  const mock = mode === "mock";
  const operator = ctx.operator === true;
  const withCandidates = operator || mode === "production" || mode === "upstream";
  const writable = !operator && (mock || mode === "tracker" || mode === "production");
  const pendingKey = PENDING_PREFIX + mode;
  let pending = null;
  if (writable) {
    try {
      const saved = sessionStorage.getItem(pendingKey);
      if (saved && JSON.parse(saved)?.opportunity?.key) pending = saved;
    } catch { /* browser blocks storage or no valid local intent */ }
  }
  const episodeOf = (r) => `${r.key}:${r.first_seen}`;
  const S = {
    rows: [], envelope: null, currentState: null, now: Date.now() / 1000, loading: true, error: null,
    candidates: [], candidatesState: "loading",
    preliminary: [],
    filters: loadJson(FILTER_KEY, DEFAULT_FILTERS),
    selected: null,          // epizóda vybranej príležitosti (key:first_seen)
    picked: false,           // používateľ vybral ručne → automatika už nemení výber
    snapshots: new Map(),    // posledný známy riadok vybraných epizód (aj po zániku príležitosti)
    stakes: new Map(),       // episode → {eur:[text], anchor, sug, budget}
    open: { alt: false, details: false },
    mobileDetail: false,
    tracked: new Set(),      // kľúče už evidované v BetTrackeri
    busy: false,
  };
  let alive = true, timer = null, expiryTimer = null, fetching = false, fetchingCandidates = false;
  const balances = () => shared.get().balances || {};
  const avail = (book) => balances()[book]?.available_eur;

  // ------------------------------------------------------------------------------------------ kostra
  const listEl = h("div", { class: "arb-list" });
  const currentEl = h("div", { class: "arb-current", role: "listbox", "aria-label": "Zoznam príležitostí" });
  const candidatesEl = h("section", { class: "arb-candidates", "aria-labelledby": "arb-candidates-title" });
  const preliminaryEl = h("section", { class: "arb-candidates", hidden: true });
  listEl.append(currentEl);
  if (operator) listEl.append(preliminaryEl);
  if (withCandidates) listEl.append(candidatesEl);
  const filtersEl = h("div", { class: "arb-filters" });
  const publicationEl = h("p", { class: "arb-publication muted small", hidden: true });
  const detailEl = h("section", { class: "arb-detail card", "aria-label": "Detail príležitosti" });
  const pendingEl = h("div", { class: "arb-reservation", hidden: true });
  const root2 = h("div", { class: "arb page fill" },
    pendingEl,
    h("div", { class: "arb-grid" },
      h("section", { class: "arb-left" }, filtersEl, publicationEl, listEl),
      detailEl));
  root.append(root2);

  // ------------------------------------------------------------------------------------------ dáta
  const unsub = shared.subscribe((s) => { if (alive && s.balances) paintCalcOnly(); });

  function applyCurrent() {
    S.now = Date.now() / 1000;
    const { state, rows } = readCurrent(S.envelope, S.now);
    S.currentState = state;
    S.rows = rows;
    scheduleExpiry();
  }

  function scheduleExpiry() {
    clearTimeout(expiryTimer);
    if (S.currentState === "unavailable") return;
    const expiry = Math.min(S.envelope.expires_at, ...S.rows.map((r) => r.expires_at),
      ...S.preliminary.filter(r => r.identity_verified).map(r => r.identity_valid_until));
    expiryTimer = setTimeout(onClock, Math.max(1, Math.ceil(expiry * 1000 - Date.now())));
  }

  function onClock() {
    if (!alive || mock || S.loading) return;
    S.now = Date.now() / 1000;
    if (S.currentState === "unavailable") return;
    const before = S.rows.length;
    const stale = S.envelope.expires_at <= S.now;
    S.rows = stale ? [] : S.rows.filter((r) => r.expires_at > S.now);
    if (stale) S.preliminary = [];
    let changed = stale || before !== S.rows.length;
    for (const r of S.preliminary) {
      if (r.identity_verified && r.identity_valid_until <= S.now) {
        r.identity_verified = false;
        changed = true;
      }
    }
    if (stale || (S.currentState === "available" && !S.rows.length && !S.preliminary.length)) S.currentState = "unavailable";
    scheduleExpiry();
    if (changed) repaint();
  }

  function repaint(initial = false) {
    if (detailEl.contains(document.activeElement) && !current() && ended()) S.picked = true;
    syncSelection();
    paintFilters(initial);
    const asOf = S.envelope?.as_of;
    publicationEl.hidden = mock || !isNum(asOf) || S.currentState === "unavailable";
    publicationEl.textContent = publicationEl.hidden ? ""
      : `Posledný sken: ${fmt.dateTime(asOf)} · Platí k času skenu, bez opätovného overenia kurzov.`;
    paintList();
    const active = document.activeElement;
    const stakeIndex = ui.legs?.findIndex((l) => l.input === active) ?? -1;
    const position = stakeIndex < 0 ? null : [active.selectionStart, active.selectionEnd];
    const scroller = detailEl.querySelector(".det-scroll");
    const scroll = scroller?.scrollTop ?? 0;
    const same = ui.row && shown() && episodeOf(ui.row) === episodeOf(shown());
    paintDetail();
    if (same) {
      const next = detailEl.querySelector(".det-scroll");
      if (next) next.scrollTop = scroll;
      const input = ui.legs?.[stakeIndex]?.input;
      if (input && position) { input.focus({ preventScroll: true }); input.setSelectionRange(...position); }
    }
    applyMobile();
  }
  async function loadArb(initial = false) {
    if (fetching) return;
    fetching = true;
    try {
      const requestedAt = Date.now() / 1000;
      const d = await api.get(operator ? "/api/arb" : mock ? "/api/app/arb" : "/api/app/current");
      if (!alive) return;
      if (mock) {
        S.rows = d.opportunities || [];
        S.now = d.now ?? Date.now() / 1000;
      } else if (operator) {
        S.now = Date.now() / 1000;
        const view = readOperatorCurrent(d, requestedAt, S.now);
        S.envelope = { expires_at: view.expires_at };
        S.rows = view.rows;
        S.preliminary = view.preliminary || [];
        S.currentState = view.state;
        scheduleExpiry();
      } else {
        S.envelope = d;
        applyCurrent();
      }
      S.error = null;
      for (const r of S.rows) { const ep = episodeOf(r); if (S.snapshots.has(ep) || ep === S.selected) S.snapshots.set(ep, r); }
      // Posledný známy riadok sa drží len pre vybranú epizódu; ostatné záznamy už nemajú riadok v ponuke.
      const liveEpisodes = new Set(S.rows.map(episodeOf));
      for (const ep of S.snapshots.keys()) if (ep !== S.selected && !liveEpisodes.has(ep)) S.snapshots.delete(ep);
      refreshStaleSuggestions();
    } catch (e) {
      if (!alive) return;
      S.error = e;
      if (!mock) { S.envelope = null; S.preliminary = []; applyCurrent(); }
    } finally {
      fetching = false;
      S.loading = false;
    }
    if (alive) repaint(initial);
  }

  async function loadCandidates() {
    if (!withCandidates || fetchingCandidates) return;
    fetchingCandidates = true;
    try {
      const { pending, now } = await api.get("/api/arb/pending");
      if (!alive) return;
      if (!Array.isArray(pending) || !isNum(now)) throw new Error("invalid pending response");
      // Iba údaje na zobrazenie; príznaky publikácie, akcie ani URL sa sem neprenášajú.
      S.candidates = pending.flatMap((r) => {
        if (r?.live !== false || r.event?.live === true || !r.event?.sport || !Array.isArray(r.legs)) return [];
        const legs = r.legs.map((l) => ({
          book: bookKey(l?.bookmaker), selection_name: selectionLabel(l?.outcome, r.market), price: l?.price,
          quote_age_sec: isNum(l?.confirmed_at) ? Math.max(0, now - l.confirmed_at) : null,
        }));
        if (legs.length < 2 || legs.some((l) => !l.book || !isNum(l.price) || l.price <= 1)) return [];
        return [{ key: r.key, event: r.event, legs, profit: r.profit, active_since: r.since, market: r.market, label: r.label,
          settlement: r.settlement, identity_verified: r.identity_verified === true }];
      });
      S.candidatesState = "available";
    } catch {
      if (!alive) return;
      S.candidates = [];
      S.candidatesState = "unavailable";
    } finally { fetchingCandidates = false; }
    if (alive) { paintFilters(false); paintCandidates(); }
  }

  async function loadMoney() {
    if (!writable) return;
    try {
      const [bal, bets] = await Promise.all([api.get("/api/app/balances"), api.get("/api/app/bets")]);
      if (!alive) return;
      S.tracked = new Set((bets.bets || []).filter((b) => b.status !== "cancelled" && b.opportunity).map((b) => episodeOf(b.opportunity)));
      shared.set({ balances: bal.balances, bets: bets.bets });
    } catch { /* zostatky sú voliteľné: bez nich sa kontrola zostatku nezobrazí */ }
  }

  // ------------------------------------------------------------------------------------------ výber
  const score = (r) => {
    const n = r.match_confidence?.score;
    return isNum(n) && (n !== 100 || (r.identity_verified && r.identity_valid_until > S.now)) ? n : null;
  };
  const inMode = (r) => !operator || !S.filters.mode || S.filters.mode === "all" ||
    (S.filters.mode === "live" ? r.live === true : r.live !== true);
  const filtered = (rows, pending = false) => {
    const f = S.filters;
    const view = applyFilters(rows, f, S.now).filter((r) =>
      inMode(r) &&
      (!operator || pending || !f.confidence || (score(r) ?? -1) >= Number(f.confidence.replace(",", "."))));
    const ordered = sortRows(view, f.sort === "confidence" ? "roi" : f.sort, S.now);
    return operator && !pending && f.sort === "confidence"
      ? ordered.sort((a, b) => (score(b) ?? -1) - (score(a) ?? -1)) : ordered;
  };
  const visible = () => filtered(S.rows);
  // Riadok platí len s platným obalom snímky; oneskorený časovač nesmie ponúknuť už expirovaný riadok.
  const fresh = (r) => mock || Math.min(r.expires_at, S.envelope?.expires_at) > Date.now() / 1000;
  const current = () => (S.selected ? S.rows.find((r) => episodeOf(r) === S.selected && fresh(r)) || null : null);
  const ended = () => !!S.selected && !current() && S.snapshots.has(S.selected);
  const shown = () => current() || (S.selected ? S.snapshots.get(S.selected) : null);
  // Nová epizóda tej istej row key sa nesmie prevziať ticho: výber je viazaný na epizódu
  // a prechod na novšiu ponúka až pomenované oznámenie v detaile.
  const successor = () => {
    const r = shown();
    if (!r || !ended()) return null;
    return visible().find((x) => x.key === r.key && x.first_seen !== r.first_seen && fresh(x)) || null;
  };

  function syncSelection() {
    const vis = visible();
    if (!S.picked || (!current() && !ended())) {
      const best = pickInitial(vis.length ? vis : []);
      const bestEp = best ? episodeOf(best) : null;
      if (!S.picked) { if (bestEp && bestEp !== S.selected) { S.selected = bestEp; S.snapshots.set(bestEp, best); } else if (!bestEp) S.selected = null; }
      else if (!current()) { S.picked = false; S.selected = bestEp; if (best) S.snapshots.set(bestEp, best); }
    }
  }

  function select(row) {
    S.selected = row ? episodeOf(row) : null;
    S.picked = !!row;
    if (row) S.snapshots.set(S.selected, row);
    S.mobileDetail = true;
    paintList();
    paintDetail();
    applyMobile();
  }

  // Klik na ponuku je samostatná akcia: riadok musí v tom čase platiť a mať ponúknutú identitu.
  function selectSuccessor(episode) {
    const row = S.rows.find((x) => episodeOf(x) === episode && fresh(x));
    if (row) select(row);
  }

  // ------------------------------------------------------------------------------------------ filtre
  const saveFilters = () => localStorage.setItem(FILTER_KEY, JSON.stringify(S.filters));
  const refilter = () => { saveFilters(); syncSelection(); paintFilters(false); paintList(); paintDetail(); };

  function paintFilters(initial) {
    const f = S.filters;
    const off = new Set(f.offBooks);
    const books = h("div", { class: "flt-books", role: "group", "aria-label": "Stávkovky" },
      ["fortuna", "nike", "tipos", "synottip", "stake", "tipsport"].map((k) => {
        const on = !off.has(k);
        const b = h("button", {
          class: `flt-book ${on ? "on" : ""}`, type: "button", "aria-pressed": String(on), title: `${bookInfo(k).name}: ${on ? "zapnuté" : "vypnuté"}`,
          onclick: () => { f.offBooks = on ? [...f.offBooks, k] : f.offBooks.filter((x) => x !== k); refilter(); },
        }, bookBadge(k, { size: "md" }));
        b.style.setProperty("--bk-accent", bookInfo(k).accent);
        return b;
      }));
    const counts = sportCounts([...S.rows, ...S.preliminary, ...S.candidates].filter(inMode));
    const sports = h("div", { class: "flt-sports", role: "group", "aria-label": "Športy" },
      h("button", { class: `chip ${f.sports.length ? "" : "on"}`, type: "button", onclick: () => { f.sports = []; refilter(); } }, "Všetky"),
      counts.map(([sp, n]) => {
        const on = f.sports.includes(sp), si = sportInfo(sp);
        return h("button", {
          class: `chip ${on ? "on" : ""}`, type: "button", "aria-pressed": String(on),
          onclick: () => { f.sports = on ? f.sports.filter((x) => x !== sp) : [...f.sports, sp]; refilter(); },
        }, ico(si.icon, { size: 15 }), si.label, h("span", { class: "chip-n" }, n));
      }));
    const num = (key, label, ph) => h("label", { class: "field flt-roi" }, h("span", { class: "lbl" }, label),
      h("input", {
        class: "input num", inputmode: "decimal", placeholder: ph, value: f[key], "aria-label": label,
        oninput: (e) => { f[key] = e.target.value; saveFilters(); syncSelection(); paintList(); paintDetail(); updateCount(); },
      }));
    const startSel = h("select", { class: "select", "aria-label": "Začiatok zápasu", onchange: (e) => { f.start = e.target.value; refilter(); } },
      START_OPTIONS.map((o) => h("option", { value: o.key, selected: f.start === o.key }, o.label)));
    const sortSel = h("select", { class: "select", "aria-label": "Zoradenie", onchange: (e) => { f.sort = e.target.value; refilter(); } },
      [...SORTS, ...(operator ? [{ key: "confidence", label: "Najvyššia istota párovania" }] : [])]
        .map((o) => h("option", { value: o.key, selected: f.sort === o.key }, o.label)));
    const active = JSON.stringify(f) !== JSON.stringify(DEFAULT_FILTERS);
    const keep = document.activeElement;
    const focusedRoi = filtersEl.contains(keep) && keep.tagName === "INPUT";
    if (focusedRoi && !initial) { updateCount(); return; }   // nesmie sa prebudovať pole, v ktorom sa práve píše
    render(filtersEl,
      books,
      sports,
      h("div", { class: "flt-row" },
        num("roiMin", "ROI od (%)", "napr. 0,5"),
        num("roiMax", "ROI do (%)", "napr. 5"),
        h("label", { class: "field flt-start" }, h("span", { class: "lbl" }, "Začiatok zápasu"), startSel),
        h("label", { class: "field flt-sort" }, h("span", { class: "lbl" }, "Zoradiť"), sortSel)),
      operator ? h("div", { class: "flt-row" },
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Režim"),
          h("select", { class: "select", "aria-label": "Režim", onchange: (e) => { f.mode = e.target.value; refilter(); } },
            [["all", "Všetky"], ["prematch", "Pred zápasom"], ["live", "Naživo (LIVE)"]].map(([value, label]) =>
              h("option", { value, selected: (f.mode || "all") === value }, label)))),
        num("confidence", "Min. istota párovania (%)", "0–100")) : null,
      f.start === "custom" ? h("div", { class: "flt-row" },
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Od"), h("input", { class: "input", type: "datetime-local", value: f.from, onchange: (e) => { f.from = e.target.value; refilter(); } })),
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Do"), h("input", { class: "input", type: "datetime-local", value: f.to, onchange: (e) => { f.to = e.target.value; refilter(); } }))) : null,
      h("div", { class: "flt-foot" },
        h("span", { class: "muted", id: "arb-count" }),
        active ? h("button", { class: "btn ghost sm", type: "button", onclick: () => { S.filters = { ...DEFAULT_FILTERS }; refilter(); } }, ico("x", { size: 14 }), "Zrušiť filtre") : null));
    updateCount();
  }

  function updateCount() {
    const el = filtersEl.querySelector("#arb-count");
    if (!el) return;
    const n = visible().length, all = S.rows.length;
    el.textContent = S.loading ? "Načítavam…" : !mock && S.currentState === "unavailable" ? "Údaje nie sú dostupné" :
      operator ? `Overené: ${n} z ${all} · Predbežné: ${filtered(S.preliminary).length} z ${S.preliminary.length}` :
      n === all ? `${all} príležitostí` : `${n} z ${all} príležitostí`;
  }

  // ------------------------------------------------------------------------------------------ zoznam

  function rowEl(r, timeOf) {
    const sel = episodeOf(r) === S.selected;
    const flags = warnings(r, S.now).filter((x) => x.level !== "info");
    const badges = [
      r.live && rowBadge("LIVE", "bad"),
      flags.length > 0 && rowBadge("Pozor", "warn", flags.map((x) => x.text).join("\n")),
      S.tracked.has(episodeOf(r)) && rowBadge("V trackeri", "ok"),
    ].filter(Boolean);
    return h("button", { class: `arb-row ref-row ${sel ? "sel" : ""}`, type: "button", role: "option", "aria-selected": String(sel), "data-key": r.key, onclick: () => select(r) },
      rowCells(r, { now: S.now, ageText: fmt.age(duration(r, S.now)), ageTitle: "Čas od nájdenia príležitosti",
        badges, market: marketTitle(r), roiCls: r.actionable === false ? "prelim" : "",
        roiTitle: r.actionable === false ? "Predbežné ROI – nejde o zaručený zisk" : "ROI z aktuálnych kurzov", timeFmt: timeOf }));
  }

  function paintList() {
    const top = listEl.scrollTop;
    paintCandidates();
    if (operator) {
      const prelim = S.envelope?.expires_at > Date.now() / 1000 ? filtered(S.preliminary) : [];
      preliminaryEl.hidden = !prelim.length;
      render(preliminaryEl, h("h2", "Aktuálne · Predbežné"), prelim.map((r) =>
        h("article", { class: "arb-row ref-row candidate-row" }, rowCells(r, {
          now: S.now, ageText: fmt.age(duration(r, S.now)), ageTitle: "Čas od nájdenia",
          badges: [rowBadge("Predbežné · Neoverené", "warn"), ...(r.warning ? [rowBadge(r.warning, "warn")] : [])],
          market: marketTitle(r), roiCls: "prelim", roiTitle: "Predbežné ROI – nejde o zaručený zisk",
        }))));
    }
    if (S.loading) return render(currentEl, skeleton(6));
    if (S.error && !S.rows.length) {
      return render(currentEl, emptyState("Nepodarilo sa načítať príležitosti", S.error instanceof ApiError ? (S.error.body?.message || `Chyba servera (${S.error.status})`) : "Server neodpovedá.", "warn"),
        h("div", { class: "empty-act" }, btn("Skúsiť znova", { icon: "refresh", onClick: () => { S.loading = true; paintList(); loadArb(); } })));
    }
    if (!mock && S.currentState === "unavailable") {
      return render(currentEl, emptyState("Aktuálne údaje nie sú dostupné", "Chýbajú platné údaje. Zoznam sa obnovuje sám.", "warn"));
    }
    const vis = visible();
    if (!S.rows.length) return render(currentEl, emptyState("Zatiaľ žiadne overené príležitosti", "Zoznam sa obnovuje sám.", "search"));
    if (!vis.length) {
      return render(currentEl, emptyState("Filtre nezodpovedajú žiadnej príležitosti", `V ponuke je ${S.rows.length} príležitostí, ale žiadna nevyhovuje zvoleným filtrom.`, "filter"),
        h("div", { class: "empty-act" }, btn("Zrušiť filtre", { icon: "x", onClick: () => { S.filters = { ...DEFAULT_FILTERS }; refilter(); } })));
    }
    const timeOf = timeFmt();   // jeden časový formátovač na celý prekres zoznamu
    render(currentEl, vis.map((r) => rowEl(r, timeOf)));
    listEl.scrollTop = top;
    updateCount();
  }

  function paintCandidates() {
    if (!withCandidates) return;
    candidatesEl.hidden = operator && S.filters.mode === "live";
    if (candidatesEl.hidden) return;
    const rows = filtered(S.candidates, true);
    const status = S.candidatesState;
    const note = status === "loading" ? "Načítavam kandidátov…" : status === "unavailable" ? "Údaje o kandidátoch nie sú dostupné."
      : S.candidates.length ? "Žiadny kandidát nevyhovuje filtrom." : "Žiadni čakajúci kandidáti.";
    render(candidatesEl,
      h("h2", { id: "arb-candidates-title" }, `Čaká na overenie Inspectorom${status === "available" ? ` (${rows.length})` : ""}`),
      rows.length ? rows.map((r) => h("article", { class: "arb-row ref-row candidate-row" },
        rowCells(r, { now: S.now, ageText: fmt.age(duration(r, S.now)), ageTitle: "Čas od nájdenia kandidáta",
          badges: [rowBadge("Neoverené", "warn"),
            ...(r.settlement !== "verified" ? [rowBadge("potenciálne nekompatibilné pravidlá vyhodnotenia", "warn")] : []),
            ...(!r.identity_verified ? [rowBadge("párovanie zápasu neoverené", "warn")] : [])],
          market: marketTitle(r),
          roiCls: "prelim", roiTitle: "Predbežné ROI – nejde o zaručený zisk" })))
        : h("p", { class: "muted small candidate-note" }, note));
  }

  // ------------------------------------------------------------------------------------------ vklady a výpočet
  const pricesOf = (r) => r.legs.map((l) => l.price);
  const balancesOf = (r) => r.legs.map((l) => { const a = avail(l.book); return isNum(a) ? a : null; });
  const basisOf = (r) => (r.allocation || r.preliminary_allocation)?.payout_basis ?? r.payout_basis; // produkčný Lane.view() ho nesie v allocation
  const optimizable = (r) => supports(basisOf(r)) && validPrices(pricesOf(r));

  function stakeState(r) {
    const episode = episodeOf(r);
    let st = S.stakes.get(episode);
    if (!st) {
      st = { eur: r.legs.map(() => ""), anchor: null, sug: null, budget: Number(localStorage.getItem(BUDGET_KEY)) || 100, sig: pricesOf(r).join() };
      S.stakes.set(episode, st);
      if (optimizable(r)) applyBudget(r, st, st.budget);
    }
    return st;
  }

  // Po zmene kurzov sa návrhy prepočítajú, inak by riadok návrhu tvrdil čísla zo starých kurzov
  function refreshStaleSuggestions() {
    for (const r of S.rows) {
      const st = S.stakes.get(episodeOf(r));
      const sig = pricesOf(r).join();
      if (!st || st.sig === sig) continue;
      st.sig = sig;
      if (!optimizable(r)) continue;
      if (st.anchor != null) onStakeInput(r, st, st.anchor, st.eur[st.anchor]);
      else if (st.budget) applyBudget(r, st, st.budget);
    }
  }

  function applyBudget(r, st, budget) {
    const sug = suggest({ prices: pricesOf(r), budgetEur: budget, balancesEur: balancesOf(r) });
    st.sug = sug; st.anchor = null; st.budget = budget;
    if (sug.ranked?.length) st.eur = sug.ranked[0].stakes.map((c) => eurText(fromCents(c)));
  }


  function onStakeInput(r, st, i, text) {
    st.eur[i] = text;
    st.budget = null;
    const v = parseEur(text);
    if (optimizable(r) && Number.isFinite(v) && v >= 1) {
      const res = linkedStakes(pricesOf(r), i, v, balancesOf(r));
      if (!res.error && res.keepAnchor) {
        st.anchor = i; st.sug = res;
        st.eur = res.keepAnchor.stakes.map((c, j) => (j === i ? text : eurText(fromCents(c))));
      }
    } else { st.sug = null; }
  }

  function calc(r, st) {
    const nums = st.eur.map(parseEur);
    const valid = nums.every((n) => Number.isFinite(n) && n > 0);
    if (!valid) return { valid: false, nums };
    const ev = evaluate(pricesOf(r), nums.map(toCents));
    return { valid: true, nums, ev, perLeg: ev.stakes.map((s, i) => ({ stake: s, payout: ev.payouts[i], profit: ev.payouts[i] - ev.total })) };
  }

  // ------------------------------------------------------------------------------------------ detail
  let ui = {};   // odkazy na prvky detailu, ktoré sa prekresľujú pri zmene vkladov

  // append() kontajnera preskakuje null a rozbaľuje polia (natívny Element.append by vypísal "null")
  const box = (cls) => {
    const d = h("div", { class: cls }), native = d.append.bind(d);
    d.append = (...k) => k.flat(Infinity).forEach((x) => { if (x != null && x !== false) native(x); });
    return d;
  };

  function paintDetail() {
    ui = {};
    const r = shown();
    ui.row = r;
    detailEl.classList.toggle("has-sel", !!r);
    if (S.loading) return render(detailEl, h("div", { class: "det-pad" }, skeleton(3, "tall")));
    if (!r) {
      return render(detailEl, emptyState(S.rows.length ? "Vyber príležitosť" : S.currentState === "unavailable" ? "Údaje nie sú dostupné" : "Žiadne overené príležitosti",
        "Tu sa zobrazí detail overenej príležitosti s vkladmi a kurzami.", "trend"));
    }
    const st = stakeState(r);
    const gone = ended();
    const next = successor();
    const w = warnings(r, S.now);
    const si = sportInfo(r.event.sport);

    ui.legs = r.legs.map((l, i) => legCard(r, st, l, i));
    ui.sum = box("det-sum");
    ui.sug = box("det-sug");
    ui.add = box("det-add");
    ui.alt = box("det-panel");
    ui.det = box("det-panel");

    detailEl.toggleAttribute("data-prelim", r.actionable === false);
    render(detailEl,
      h("div", { class: "det-scroll" },
        h("button", { class: "btn ghost sm det-back", type: "button", onclick: () => { S.mobileDetail = false; applyMobile(); } }, ico("left", { size: 16 }), "Späť na zoznam"),
        h("header", { class: "det-head" },
          h("div", { class: `det-roi num ${r.actionable === false ? "prelim" : r.profit > 0 ? "pos" : "neg"}` }, h("b", fmt.roi(r.profit)), h("span", r.actionable === false ? "PREDBEŽNÉ" : "ROI")),
          h("div", { class: "det-title" },
            h("h2", `${r.event.home} – ${r.event.away}`),
            h("div", { class: "det-meta muted" }, ico(si.icon, { size: 15 }), si.label, " · ", r.event.league, " · ", h("span", { class: "num" }, `${fmt.dayLabel(r.event.start, S.now)} ${fmt.time(r.event.start)}`)),
            h("div", { class: "det-market" }, marketTitle(r))),
          h("div", { class: "det-badges" },
            gone ? h("span", { class: "pill bad" }, "Zanikla") : r.actionable ? h("span", { class: "pill ok" }, "Použiteľná") : h("span", { class: "pill warn" }, "Predbežná"),
            r.revalidation?.status === "confirmed" ? h("span", { class: "pill ok", title: "Kurzy overené kontrolou" }, ico("shield", { size: 12 }), "Overené") : null)),
        gone ? h("div", { class: "banner bad" }, ico("warn", { size: 18 }), h("div", "Táto príležitosť už nie je v ponuke. Zobrazený je jej posledný známy stav; nedá sa pridať do BetTrackera.")) : null,
        next ? h("div", { class: "banner info det-episode", "data-episode-switch": episodeOf(next) }, ico("swap", { size: 18 }),
          h("div", h("b", "Príležitosť sa znova objavila v ponuke"),
            h("p", "Zobrazený je pôvodný výber s pôvodnými sumami; nič sa neprepne samo. Novú ponuku otvoríš tlačidlom."),
            h("button", { class: "btn sm det-episode-go", type: "button", onclick: () => selectSuccessor(episodeOf(next)) }, "Zobraziť novú ponuku"))) : null,
        w.length ? h("div", { class: "det-warns" }, w.map((x) => h("div", { class: `banner ${x.level === "bad" ? "bad" : x.level === "info" ? "info" : "warn"}` }, ico(x.level === "info" ? "info" : "warn", { size: 18 }), h("div", x.text)))) : null,
        h("div", { class: "det-legs" }, ui.legs.map((x) => x.el)),
        h("div", { class: "det-link-hint muted" }, ico("link", { size: 14 }), "Sumy sú prepojené: zmeň vklad pri ktorejkoľvek stávkovke a ostatné sa dopočítajú tak, aby výplata vyšla rovnako."),
        ui.sum,
        ui.sug,
        ui.add,
        h("div", { class: "det-actions" },
          h("button", { class: `btn ${S.open.alt ? "on" : ""}`, type: "button", "aria-expanded": String(S.open.alt), onclick: () => { S.open.alt = !S.open.alt; paintPanels(r); } }, ico("swap", { size: 16 }), "Kurzy inde"),
          h("button", { class: `btn ${S.open.details ? "on" : ""}`, type: "button", "aria-expanded": String(S.open.details), onclick: () => { S.open.details = !S.open.details; paintPanels(r); } }, ico("list", { size: 16 }), "Detaily")),
        ui.alt, ui.det,
        (mock || (operator && r.active_since > 0)) ? h("div", { class: "det-report" },
          h("button", { class: "linklike", type: "button", disabled: gone, onclick: () => reportIncorrect(r) }, ico("flag", { size: 14 }), "Toto nie je arbitráž")) : null));
    paintCalc();
    paintPanels(r);
  }

  function legCard(r, st, l, i) {
    const b = bookInfo(l.book);
    const ne = l.native_event || {};
    const url = ended() ? null : l.deep_link?.event_url || null;
    const input = h("input", {
      class: "input stake-in num", inputmode: "decimal", autocomplete: "off", "aria-label": `Vklad u ${b.name}`, value: st.eur[i], placeholder: "0",
      oninput: (e) => { onStakeInput(r, st, i, e.target.value); paintCalcOnly(); },
    });
    const money = { payout: h("dd", { class: "num" }), profit: h("dd", { class: "num" }), need: h("dd", { class: "num" }) };
    const bal = balanceEditor(l);
    const warn = h("div", { class: "leg-bal-warn", hidden: true });
    const el = h("article", { class: "leg", style: { "--bk-accent": b.accent } },
      h("header", { class: "leg-head" }, bookBadge(l.book, { size: "lg" }), h("div", { class: "leg-odds num", title: "Kurz" }, fmt.odds(l.price))),
      h("div", { class: "leg-names" },
        h("div", { class: "leg-event" }, l.event_name || "Pôvodný názov zápasu neuvedený"),
        h("div", { class: "leg-comp muted", title: "Súťaž presne ako u stávkovky" }, ne.competition || "Súťaž neuvedená"),
        ne.start_at ? h("div", { class: "leg-start muted num" }, `Začiatok ${fmt.dayLabel(ne.start_at, S.now)} ${fmt.time(ne.start_at)}`) : null),
      h("div", { class: "leg-market" },
        h("div", { class: "lbl" }, "Trh"), h("div", { title: "Trh presne ako u stávkovky" }, l.market_name || "–"),
        h("div", { class: "lbl" }, "Výber"), h("div", { class: "leg-sel" }, (mock ? l.selection_name : l.native_selection_name) || "Pôvodný výber neuvedený")),
      h("div", { class: "field leg-stake" }, h("label", { class: "lbl" }, "Vklad"), h("div", { class: "stake-wrap" }, input, h("span", { class: "stake-eur" }, "€"))),
      h("dl", { class: "leg-money" },
        h("dt", "Dostupné"), h("dd", { class: "bal-cell" }, bal),
        h("dt", "Potrebné"), money.need,
        h("dt", "Výhra"), money.payout,
        h("dt", "Zisk"), money.profit),
      warn,
      h("div", { class: "leg-links" },
        h("button", {
          class: "btn sm leg-open", type: "button", disabled: !url, title: url ? "Otvoriť zápas na stránke stávkovky (nový tab)" : l.deep_link?.limitations?.includes("unverified_or_not_actionable") ? "Odkaz sa sprístupní až po overení príležitosti" : "Zdroj nedodal presný odkaz na zápas – odkaz nevymýšľame",
          onclick: () => { if (current() === r) window.open(url, "_blank", "noopener,noreferrer"); },
        }, ico("external", { size: 14 }), url ? `Otvoriť ${b.name}` : "Odkaz nie je k dispozícii"),
        h("button", {
          class: "icon-btn", type: "button", disabled: !url, title: "Kopírovať odkaz", "aria-label": "Kopírovať odkaz",
          onclick: async () => {
            if (current() !== r) return;
            try { await navigator.clipboard.writeText(new URL(url, location.href).href); toast("Odkaz skopírovaný", "ok", 1800); }
            catch { toast("Kopírovanie nie je dostupné", "warn"); }
          },
        }, ico("copy", { size: 15 }))));
    return { el, input, money, warn, bal };
  }

  /** Dostupný zostatok s ručnou úpravou (zostatky sa vedú lokálne, žiadne prihlásenie k účtom). */
  function balanceEditor(l) {
    const wrap = h("span", { class: "bal-edit" });
    const show = () => {
      const a = avail(l.book);
      render(wrap,
        h("span", { class: "num" }, isNum(a) ? fmt.eur(a) : "nezadané"),
        writable ? h("button", { class: "icon-btn tiny", type: "button", title: `Upraviť dostupný zostatok u ${bookInfo(l.book).name}`, "aria-label": "Upraviť zostatok", onclick: edit }, ico("edit", { size: 13 })) : null);
    };
    const edit = () => {
      const a = avail(l.book);
      const inp = h("input", { class: "input tiny-in num", inputmode: "decimal", value: isNum(a) ? eurText(a) : "", "aria-label": "Dostupný zostatok" });
      const save = async () => {
        const v = parseEur(inp.value);
        if (!Number.isFinite(v)) { toast("Zadaj nezáporné číslo, napr. 120 alebo 85,50", "warn"); return; }
        try {
          const res = await api.put(`/api/app/balances/${l.book}`, { available_eur: v });
          show();
          shared.set({ balances: res.balances });
          toast(`Zostatok ${bookInfo(l.book).name}: ${fmt.eur(v)}`, "ok", 2200);
        } catch (e) { toast(e.body?.message || "Zostatok sa nepodarilo uložiť", "error"); show(); }
      };
      inp.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); if (e.key === "Escape") show(); });
      render(wrap, inp, h("button", { class: "icon-btn tiny ok", type: "button", "aria-label": "Uložiť", onclick: save }, ico("check", { size: 13 })),
        h("button", { class: "icon-btn tiny", type: "button", "aria-label": "Zrušiť", onclick: show }, ico("x", { size: 13 })));
      inp.focus(); inp.select();
    };
    show();
    wrap._show = show;
    return wrap;
  }

  // Prekreslí iba časti závislé od vkladov (vstupné polia ostávajú, aby sa nestratil kurzor).
  function paintCalcOnly() { if (ui.sum) paintCalc(); }

  function paintCalc() {
    const r = shown();
    if (!r || !ui.sum || episodeOf(r) !== episodeOf(ui.row) || r.legs.length !== ui.legs.length) return;
    const st = stakeState(r);
    const c = calc(r, st);
    const bals = balancesOf(r);
    let short = false;
    r.legs.forEach((l, i) => {
      const L = ui.legs[i];
      if (document.activeElement !== L.input) L.input.value = st.eur[i];
      if (!L.bal.querySelector("input")) L.bal._show();
      const stake = c.valid ? c.ev.stakes[i] / 100 : parseEur(st.eur[i]);
      const need = Number.isFinite(stake) ? stake : null;
      L.money.need.textContent = need != null ? fmt.eur(need) : "–";
      L.money.payout.textContent = c.valid ? fmt.eur(c.perLeg[i].payout / 100) : "–";
      L.money.profit.textContent = c.valid ? fmt.eur(c.perLeg[i].profit / 100, { sign: true }) : "–";
      L.money.profit.className = `num ${c.valid ? (c.perLeg[i].profit > 0 ? "pos" : c.perLeg[i].profit < 0 ? "neg" : "") : ""}`;
      const a = bals[i];
      const over = a != null && need != null && need > a + 1e-9;
      if (over) short = true;
      L.input.classList.toggle("bad", over);
      L.warn.hidden = !over;
      L.warn.replaceChildren(...(over ? [ico("warn", { size: 14 }), `Nedostatok na účte: chýba ${fmt.eur(need - a)}.`] : []));
      L.money.need.classList.toggle("neg", over);
    });

    // súhrn
    const opt = optimizable(r);
    clear(ui.sum);
    if (!opt) {
      ui.sum.append(h("div", { class: "banner info" }, ico("info", { size: 18 }), h("div", "Pri tomto type trhu sa výplata nerovná vklad × kurz (napr. vrátenie stávky pri remíze), preto vklady neoptimalizujeme v prehliadači. Použi sumy z výpočtového jadra:")));
      const al = r.allocation || r.preliminary_allocation;
      if (al?.legs) ui.sum.append(h("table", { class: "tbl compact" }, h("tbody", al.legs.map((x) => h("tr", h("td", x.bookmaker), h("td", { class: "r num" }, fmt.eur(x.stake)), h("td", { class: "r num" }, `→ ${fmt.eur(x.payout)}`)))))); 
    } else if (!c.valid) {
      ui.sum.append(h("div", { class: "sum-empty muted" }, "Zadaj vklad pri jednej stávkovke alebo vyber rozpočet – ostatné sa dopočíta."));
    } else {
      const ev = c.ev, prof = ev.profitable, pre = ended() || r.actionable === false;
      const tone = (good) => (pre ? "" : good ? "pos" : "neg");
      ui.sum.append(
        h("div", { class: `sum-grid ${pre ? "prelim" : prof ? "ok" : "bad"}` },
          stat("Celkový vklad", fmt.eur(ev.total / 100)),
          stat(pre ? "Predbežná výplata" : "Zaručená výplata", fmt.eur(ev.worst / 100)),
          stat(pre ? "Predbežný zisk" : "Čistý zisk", fmt.eur(ev.profit / 100, { sign: true }), tone(prof)),
          stat(pre ? "Predbežné ROI" : "Skutočné ROI", ev.roi == null ? "–" : `${ev.roi.toFixed(2)}%`, tone(prof))),
        h("div", { class: "sum-states" }, ev.payouts.map((p, i) => h("div", { class: "sum-state" },
          h("span", { class: "muted" }, `Ak vyhrá: `), h("b", r.legs[i].selection_name || r.legs[i].outcome),
          h("span", { class: "num" }, ` ${fmt.eur(p / 100)}`),
          h("span", { class: `num ${p - ev.total > 0 ? "pos" : "neg"}` }, ` (${fmt.eur((p - ev.total) / 100, { sign: true })})`)))),
        !prof ? h("div", { class: "banner bad" }, ico("warn", { size: 18 }), h("div", ev.profit === 0 ? "Pri týchto sumách je zaručený zisk nulový – nejde o arbitráž." : "Pri týchto sumách je zaručený výsledok stratový – nejde o arbitráž. Vyber niektorý z návrhov nižšie.")) : null,
        short ? h("div", { class: "banner warn" }, ico("warn", { size: 18 }), h("div", "Niektorý vklad presahuje dostupný zostatok. Uprav zostatok (ceruzka pri „Dostupné“) alebo vyber sumy, ktoré sa zmestia.")) : null);
    }

    paintSuggest(r, st, c);
    paintAdd(r, c, short);
  }

  const stat = (label, value, cls = "") => h("div", { class: "stat" }, h("div", { class: "lbl" }, label), h("div", { class: `stat-v num ${cls}` }, value));

  function paintSuggest(r, st, c) {
    clear(ui.sug);
    if (!optimizable(r)) return;
    const chips = h("div", { class: "budget-chips", role: "group", "aria-label": "Rýchly rozpočet" },
      h("span", { class: "lbl" }, "Rozpočet"),
      BUDGETS.map((b) => h("button", {
        class: `chip ${st.budget === b ? "on" : ""}`, type: "button",
        onclick: () => { localStorage.setItem(BUDGET_KEY, String(b)); applyBudget(r, st, b); paintCalc(); },
      }, `${b} €`)));
    const res = st.sug;
    ui.sug.append(chips);
    if (!res || res.error || !res.ranked?.length) return;
    const curKey = c.valid ? c.ev.stakes.join(",") : "";
    ui.sug.append(
      h("div", { class: "sug-head" }, h("h4", "Návrhy súm"),
        h("span", { class: "muted" }, st.anchor != null ? `Pri tvojom vklade ${st.eur[st.anchor]} €` : `Pre rozpočet ${st.budget} €`),
        h("span", { class: "muted sug-theory", title: "Najlepšie možné ROI pri úplne presných (nezaokrúhlených) vkladoch" }, `Teoretické ROI ${res.theoreticalRoi.toFixed(2)}%`)),
      h("div", { class: "sug-list" }, res.ranked.map((s, idx) => {
        const active = s.stakes.join(",") === curKey;
        const roi = s.roi == null ? "–" : `${s.roi.toFixed(2)}%`;
        return h("button", { class: `sug ${active ? "on" : ""} ${s.profitable ? "" : "bad"}`, type: "button", "aria-pressed": String(active),
          onclick: () => { st.eur = s.stakes.map((x) => eurText(fromCents(x))); st.anchor = null; paintCalc(); } },
          h("div", { class: "sug-stakes num" }, s.stakes.map((x, i) => h("span", { class: s.overBalance[i] ? "neg" : "" }, `${eurText(fromCents(x))} €`))),
          h("div", { class: "sug-nums" },
            h("span", { class: "muted" }, `vklad ${fmt.eur(s.total / 100)}`),
            h("span", { class: "muted" }, `min. výplata ${fmt.eur(s.worst / 100)}`),
            h("b", { class: `num ${s.profitable ? "pos" : "neg"}` }, `${fmt.eur(s.profit / 100, { sign: true })} · ${roi}`)),
          h("div", { class: "sug-tags" },
            idx === 0 ? h("span", { class: "pill info" }, r.actionable === false ? "Predbežný" : "Najlepší") : null,
            h("span", { class: "pill" }, TIER_LABEL[s.tier]),
            !s.profitable ? h("span", { class: "pill bad" }, "Nie je arbitráž") : null,
            s.anchorKept === false && st.anchor != null ? h("span", { class: "pill warn", title: "Návrh mení aj tvoj zadaný vklad" }, "mení tvoj vklad") : null,
            !s.fitsBalance ? h("span", { class: "pill bad" }, "presahuje zostatok") : null));
      })));
  }

  function paintAdd(r, c, short) {
    clear(ui.add);
    if (!writable) return;
    const tracked = S.tracked.has(episodeOf(r));
    const reasons = [];
    if (ended()) reasons.push("príležitosť zanikla");
    else if (!r.actionable) reasons.push("príležitosť nie je overená ako použiteľná");
    if (!optimizable(r)) reasons.push("výpočet pre tento trh nie je v prehliadači podporený");
    else if (!c.valid) reasons.push("zadaj vklady");
    else if (!c.ev.profitable) reasons.push("pri týchto sumách nie je zaručený zisk");
    if (short && !mock) reasons.push("nedostatočný zostatok");
    const ok = !reasons.length && !tracked && !pending;
    const btnEl = h("button", { class: "btn primary block add-btn", type: "button", disabled: !ok || S.busy, onclick: () => addToTracker(r, c, short) },
      ico(tracked ? "check" : "plus", { size: 18 }), tracked ? "Už je v BetTrackeri" : "Pridať do BetTrackera");
    ui.add.append(btnEl,
      h("div", { class: "add-note muted" }, ico("shield", { size: 13 }),
        tracked ? h("span", "Záznam už existuje. ", h("a", { href: "#/bettracker" }, "Otvoriť BetTracker")) :
          reasons.length ? `Nedostupné: ${reasons.join("; ")}.` : pending ? "Najprv over výsledok predchádzajúceho zápisu." : "Iba založí evidenčný záznam a rezervuje sumy na zostatkoch. Nič sa nesadzuje."));
  }

  function paintPending() {
    if (operator) return paintReports();
    pendingEl.hidden = !pending;
    if (!pending) { clear(pendingEl); return; }
    const { opportunity } = JSON.parse(pending);
    render(pendingEl, h("div", { class: "banner warn" }, ico("warn", { size: 18 }),
      h("div", h("b", S.busy ? "Overujem zápis…" : "Výsledok zápisu nie je potvrdený."),
        h("p", `${opportunity.home} – ${opportunity.away}. Opakovanie odošle pôvodné vklady bez novej rezervácie, ak záznam už vznikol.`),
        h("button", { class: "btn", type: "button", disabled: S.busy, onclick: submitPending }, "Zopakovať pôvodný zápis"))));
  }

  function addToTracker(r, c, short, allowOverdraw = false) {
    if (!writable || S.busy || pending || current() !== r || !r.actionable || (!mock && short)) return;
    if (short && !allowOverdraw) {
      const m = openModal({
        title: "Vklad presahuje zostatok",
        body: h("p", "Niektorý vklad je vyšší než ručne zadaný dostupný zostatok. Záznam sa dá založiť aj tak (zostatok pôjde do mínusu), alebo si najprv uprav zostatky."),
        actions: [btn("Zrušiť", { onClick: () => m.close() }), btn("Pridať aj tak", { cls: "primary", onClick: () => { m.close(); addToTracker(r, c, short, true); } })],
      });
      return;
    }
    const stakes = c.ev.stakes.map((x) => x / 100);
    const body = {
      client_request_id: rid(), allow_overdraw: allowOverdraw, stakes_eur: stakes,
      calc: { basis: "market_outcomes", payouts_eur: c.ev.payouts.map((x) => x / 100), total_eur: c.ev.total / 100, worst_eur: c.ev.worst / 100, profit_eur: c.ev.profit / 100, roi_pct: c.ev.roi },
      opportunity: {
        key: r.key, episode: r.first_seen, market: r.scannerRow?.market ?? r.market, label: marketTitle(r), sport: r.event.sport, league: r.event.league, home: r.event.home, away: r.event.away,
        start: r.scannerRow?.start ?? r.event.start, first_seen: r.first_seen, profit_pct: r.profit, identity_verified: r.identity_verified, settlement_status: r.settlement_status,
        legs: r.legs.map((l) => ({
          bookmaker: l.bookmaker, family: l.family, book: l.book, outcome: l.outcome, price: l.price, event_name: l.event_name,
          home: l.native_event?.home, away: l.native_event?.away, competition: l.native_event?.competition, start_at: l.native_event?.start_at,
          market_name: l.market_name, selection_name: mock ? l.selection_name : l.native_selection_name, url: l.deep_link?.event_url || null,
        })),
        raw: r.scannerRow ?? r,
      },
    };
    const serialized = JSON.stringify(body);
    try { sessionStorage.setItem(pendingKey, serialized); }
    catch { toast("Prehliadač nedovolil uložiť požiadavku na bezpečné zopakovanie. Zápis sa neodoslal.", "error"); return; }
    pending = serialized;
    submitPending();
  }

  async function submitPending() {
    if (!writable || S.busy || !pending) return;
    const body = JSON.parse(pending);
    S.busy = true; paintPending(); paintCalc();
    const clearPending = () => { sessionStorage.removeItem(pendingKey); pending = null; };
    const showSaved = (bet, duplicate) => {
      S.tracked.add(episodeOf(bet.opportunity));
      toast(`${duplicate ? "Záznam už existuje" : "Pridané do BetTrackera"} · vklad ${fmt.eur(bet.total_stake_eur)}, očakávaný zisk ${fmt.eur(bet.expected_profit_eur)}.`, "ok");
      loadMoney();
    };
    try {
      const res = await api.post("/api/app/bets", body);
      if (!res?.bet?.id || !res.bet.opportunity || res.bet.client_request_id !== body.client_request_id) throw new Error("Nepotvrdená odpoveď");
      clearPending();
      if (res.balances) shared.set({ balances: res.balances });
      showSaved(res.bet, res.duplicate);
    } catch (e) {
      const code = e.body?.error;
      const rejected = new Set(["idempotency_conflict", "already_tracked", "opportunity_changed", "not_actionable",
        "invalid_payload", "invalid_json", "unsupported_payout_basis", "not_profitable", "insufficient_balance", "read_only", "origin", "host"]);
      if (e instanceof ApiError && e.status >= 400 && e.status < 500 && rejected.has(code)) {
        clearPending();
        if (code === "already_tracked" && e.body.bet?.opportunity) showSaved(e.body.bet, true);
        else toast(e.body.message || "Záznam nebol vytvorený.", "error");
      } else {
        toast("Výsledok zápisu nepoznáme. Zopakuj pôvodný zápis.", "warn");
      }
    } finally { S.busy = false; if (alive) { paintPending(); paintCalc(); } }
  }

  // ------------------------------------------------------------------------------------------ Kurzy inde + Detaily
  function paintPanels(r) {
    if (!ui.alt) return;
    detailEl.querySelectorAll(".det-actions .btn").forEach((b, i) => b.classList.toggle("on", i === 0 ? S.open.alt : S.open.details));
    ui.alt.hidden = !S.open.alt; ui.det.hidden = !S.open.details;
    if (S.open.alt) paintAlternatives(r);
    if (S.open.details) paintDetails(r);
  }

  function paintAlternatives(r) {
    const alts = r.alternatives;
    clear(ui.alt);
    ui.alt.append(h("h4", "Kurzy inde"));
    if (!alts?.length) return ui.alt.append(h("p", { class: "muted" }, "Pre tento trh nie sú k dispozícii porovnateľné kurzy od iných stávkových kancelárií."));
    ui.alt.append(h("p", { class: "muted small" }, "Rovnaký trh a výber u ďalších stávkových kancelárií. Porovnateľné trhy majú potvrdený rovnaký význam; neisté mapovanie ber len ako orientačné."));
    for (const a of alts) {
      const leg = r.legs[a.leg];
      const comp = a.rows.filter((x) => x.compat === "compatible"), unc = a.rows.filter((x) => x.compat !== "compatible");
      const line = (x, cur) => h("tr", { class: x.compat === "compatible" ? "" : "unc" },
        h("td", bookBadge(x.book, { size: "sm" })),
        h("td", h("div", x.market_name || "–"), h("div", { class: "muted small" }, x.selection_name || ""), x.note ? h("div", { class: "small warn" }, x.note) : null),
        h("td", { class: `r num ${cur ? "" : x.price > leg.price ? "pos" : ""}` }, h("b", fmt.odds(x.price))),
        h("td", { class: "r muted num small" }, fmt.age(x.age_sec)),
        h("td", { class: "r" }, x.compat === "compatible" ? h("span", { class: "pill ok" }, "Porovnateľné") : h("span", { class: "pill warn" }, "Neisté")));
      ui.alt.append(h("div", { class: "alt-group" },
        h("div", { class: "alt-title" }, h("span", { class: "lbl" }, `Výsledok ${a.leg + 1}`), h("b", leg.selection_name || a.outcome), h("span", { class: "muted" }, `· teraz u ${leg.bookmaker} ${fmt.odds(leg.price)}`)),
        h("table", { class: "tbl compact" }, h("thead", h("tr", h("th", "Stávkovka"), h("th", "Trh / výber"), h("th", { class: "r" }, "Kurz"), h("th", { class: "r" }, "Overené"), h("th", { class: "r" }, "Zhoda"))),
          h("tbody", [...comp, ...unc].map((x) => line(x, false))))));
    }
  }

  function paintDetails(r) {
    clear(ui.det);
    const sim = minSimilarity(r);
    const pathOf = (l) => l.path?.join(" › ") || "–";
    const row = (k, v) => [h("dt", k), h("dd", v)];
    ui.det.append(h("h4", "Detaily"), h("dl", { class: "kv det-kv" },
      row("Nájdená", `${fmt.dateTime(r.first_seen)} (${fmt.ago(duration(r, S.now))})`),
      row("Kurzy overené", isNum(r.last_check) ? fmt.ago(S.now - r.last_check) : "–"),
      row("Počet kontrol", fmt.num(r.checks)),
      row("Šport a súťaž", `${sportInfo(r.event.sport).label} · ${r.event.league}`),
      row("Začiatok", h("div", r.legs.map((l) => h("div", `${l.bookmaker}: ${l.native_event?.start_at ? fmt.dateTime(l.native_event.start_at) : "–"}`)))),
      row("Zhoda názvov", h("div", r.legs.map((l) => h("div", `${l.bookmaker}: ${isNum(l.name_similarity?.home) ? `${Math.round(l.name_similarity.home)} % / ${Math.round(l.name_similarity.away)} %` : "–"}`)), sim != null ? h("div", { class: "muted small" }, `najnižšia ${Math.round(sim)} %`) : null)),
      row("Overené ID zápasu", h("div", r.legs.map((l) => h("div", { class: "id-row" }, `${l.bookmaker}: `, h("code", l.fixture ?? "–"), " ", r.identity_verified ? h("span", { class: "pill ok" }, "overené") : h("span", { class: "pill warn" }, "neoverené"))))),
      row("Cesta v ponuke", h("div", r.legs.map((l) => h("div", `${l.bookmaker}: ${pathOf(l)}`)))),
      row("Identita zápasu", r.identity_verified ? "Overená" : r.identity_provisional ? "Predbežná" : "Neoverená"),
      row("Vyhodnotenie trhu", { compatible: "Zhodné pravidlá", unknown: "Nepotvrdené", incompatible: "Nezhodné" }[r.settlement_status] || r.settlement_status || "–"),
      row("Kontrola kurzov", { confirmed: "Potvrdené", estimated: "Odhad", invalidated: "Zneplatnené" }[r.revalidation?.status] || "–"),
      row("Kľúč príležitosti", h("code", r.key))));
  }

  // ------------------------------------------------------------------------------------------ nahlásenie
  let reporting = false;
  function paintReports() {
    try {
      const tokens = pendingReports();
      pendingEl.hidden = !tokens.length;
      render(pendingEl, tokens.map(t => h("div", { class: "banner warn", "data-im-pending": "" },
        h("div", h("b", "Čakajúce hlásenie nesprávnej zhody"),
          h("p", `${t.key} · ${fmt.dateTime(t.episode_since)} · ${t.report_id || t.attempt_id} · ${t.reason}`),
          btn("Skúsiť znova", { disabled: reporting, onClick: () => submitReport(t) }),
          btn("Zrušiť lokálne", { disabled: reporting, onClick: () => {
            if (reporting) return;
            try { dismissReport(t); paintReports(); }
            catch { toast("Hlásenie sa nepodarilo odstrániť z úložiska.", "error"); }
          } })))));
    } catch {
      pendingEl.hidden = false;
      render(pendingEl, h("div", { class: "banner warn" }, "Uložené hlásenia sa nedajú načítať."));
    }
  }

  async function submitReport(token) {
    if (reporting) return;
    reporting = true;
    try {
      const result = sendReport(token, api.post);
      paintReports();
      await result;
      if (!alive) return;
      toast("Odoslané do Review Queue", "ok");
      S.rows = S.rows.filter(r => r.key !== token.key || r.active_since !== token.episode_since);
      for (const [episode, row] of S.snapshots) if (row.key === token.key && row.active_since === token.episode_since) S.snapshots.delete(episode);
      repaint();
    } catch (e) {
      if (alive) toast(`Odoslanie zlyhalo: ${e.body?.error || e.message || "bez potvrdenia"}`, "error");
    } finally {
      reporting = false;
      if (alive) paintReports();
    }
  }

  function reportIncorrect(r) {
    const attempt_id = rid();
    let sending = false;
    const reason = h("textarea", { class: "input", rows: 3, placeholder: "Čo je zlé? (voliteľné) – napr. iný zápas, iný trh, iné pravidlá vyhodnotenia", maxlength: 500 });
    const m = openModal({
      title: "Toto nie je arbitráž",
      body: h("div", { class: "report" },
        h("p", `${r.event.home} – ${r.event.away} · ${marketTitle(r)}`),
        h("div", { class: "banner warn" }, ico("warn", { size: 18 }), h("div", "Príležitosť sa ukončí ako nesprávna zhoda a odošle do Review Queue aj s dôkazmi (kurzy, názvy, ID, cesty v ponuke). Nič sa nemaže a pravidlá párovania sa nemenia.")),
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Dôvod"), reason)),
      actions: [btn("Zrušiť", { onClick: () => m.close() }), btn("Odoslať na kontrolu", {
        cls: "danger", icon: "flag", onClick: async () => {
          if (sending) return;
          sending = true;
          try {
            if (operator) {
              const prior = pendingReports().find(t => t.key === r.key && t.episode_since === r.active_since);
              m.close();
              if (prior || reporting) {
                paintReports();
                return toast("Najprv dokončite čakajúce hlásenie.", "warn");
              }
              return submitReport({ key: r.key, reason: reason.value.trim(), episode_since: r.active_since, attempt_id });
            }
            await api.post("/api/app/review/incorrect", { key: r.key, reason: reason.value.trim(), episode: r.active_since, snapshot: r });
            m.close();
            toast("Odoslané do Review Queue", "ok");
            S.picked = false; S.snapshots.delete(episodeOf(r));
            S.rows = S.rows.filter((x) => episodeOf(x) !== episodeOf(r));
            S.selected = null; syncSelection(); paintFilters(false); paintList(); paintDetail();
          } catch (e) { toast(e.body?.message || "Odoslanie zlyhalo", "error"); }
          finally { sending = false; }
        },
      })],
    });
  }

  // ------------------------------------------------------------------------------------------ mobil
  function applyMobile() {
    root2.classList.toggle("show-detail", S.mobileDetail && !!shown());
  }
  const onMq = () => applyMobile();
  NARROW.addEventListener("change", onMq);

  // ------------------------------------------------------------------------------------------ štart
  paintFilters(true);
  paintList();
  paintDetail();
  paintPending();
  loadArb(true);
  loadCandidates();
  loadMoney();
  const refresh = () => { loadArb(); loadCandidates(); };
  const onVisible = () => { if (!document.hidden) { onClock(); refresh(); } };
  document.addEventListener("visibilitychange", onVisible);
  window.addEventListener("focus", onClock);
  timer = setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);

  return {
    unmount() {
      alive = false; clearInterval(timer); clearTimeout(expiryTimer); unsub(); NARROW.removeEventListener("change", onMq);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", onClock);
    },
  };
}
